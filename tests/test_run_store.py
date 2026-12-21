"""
Run history persistence: save/get round-trip, entered/left/stayed diffs,
and the params_hash that ignores presentation-only fields.
"""

from app.schemas.requests import ScreenerRequest
from app.schemas.responses import ScreenerResponse
from app.services import run_store
from tests.conftest import make_stock


def _request(**kwargs):
    kwargs.setdefault("symbols", ["AAA", "BBB", "CCC"])
    kwargs.setdefault("volatility_threshold", 2.0)
    return ScreenerRequest(**kwargs)


def _response(request, matches):
    return ScreenerResponse(
        total_scanned=len(request.symbols or []),
        total_matched=len(matches),
        returned_count=len(matches),
        total_errors=0,
        failed_symbols=[],
        parameters=request,
        stocks=matches,
    )


def _save(request, matches, source="api", schedule_id=None):
    return run_store.save_run(
        request=request,
        all_matches=matches,
        response=_response(request, matches),
        source=source,
        schedule_id=schedule_id,
        started_at="2026-06-09T12:00:00+00:00",
        duration_s=1.5,
    )


class TestParamsHash:
    def test_presentation_fields_do_not_change_identity(self):
        base = _request()
        presentation_variant = _request(
            sort_by="atr_pct",
            sort_order="asc",
            limit=5,
            offset=2,
            include_daily_detail=False,
        )
        assert run_store.params_hash(base) == run_store.params_hash(presentation_variant)

    def test_screen_parameters_do_change_identity(self):
        assert run_store.params_hash(_request()) != run_store.params_hash(
            _request(volatility_threshold=3.0)
        )


class TestSaveAndGet:
    def test_save_get_roundtrip(self):
        request = _request()
        matches = [make_stock("BBB", atr_pct=None), make_stock("AAA", last_close=42.5)]
        run_id = _save(request, matches, source="api")

        runs = run_store.get_runs()
        assert len(runs) == 1
        summary = runs[0]
        assert summary["id"] == run_id
        assert summary["source"] == "api"
        assert summary["schedule_id"] is None
        assert summary["total_scanned"] == 3
        assert summary["total_matched"] == 2
        assert summary["total_errors"] == 0
        assert summary["params_hash"] == run_store.params_hash(request)

        detail = run_store.get_run(run_id)
        assert detail["parameters"] == request.model_dump(mode="json")
        assert [r["symbol"] for r in detail["results"]] == ["AAA", "BBB"]
        by_symbol = {r["symbol"]: r for r in detail["results"]}
        assert by_symbol["AAA"]["last_close"] == 42.5
        assert by_symbol["BBB"]["atr_pct"] is None

    def test_newest_first_ordering(self):
        first = _save(_request(), [make_stock("AAA")])
        second = _save(_request(), [make_stock("BBB")])
        assert [r["id"] for r in run_store.get_runs()] == [second, first]

    def test_unknown_run_id(self):
        assert run_store.get_run(9999) is None
        assert run_store.diff_run(9999) is None


class TestDiff:
    def test_entered_left_stayed_against_same_hash_lineage(self):
        request = _request()
        run1 = _save(request, [make_stock("AAA"), make_stock("BBB")])

        # An interleaved run with DIFFERENT screen params must be skipped
        # when looking for the comparison baseline.
        _save(_request(volatility_threshold=5.0), [make_stock("ZZZ")])

        # Presentation-only differences keep the same lineage.
        run2 = _save(
            _request(limit=10, sort_order="asc"),
            [make_stock("BBB"), make_stock("CCC")],
        )

        diff = run_store.diff_run(run2)
        assert diff["run_id"] == run2
        assert diff["compared_to_run_id"] == run1
        assert [r["symbol"] for r in diff["entered"]] == ["CCC"]
        assert diff["left"] == ["AAA"]
        assert diff["stayed"] == ["BBB"]

    def test_first_run_has_no_baseline(self):
        run1 = _save(_request(), [make_stock("AAA"), make_stock("BBB")])
        diff = run_store.diff_run(run1)

        assert diff["compared_to_run_id"] is None
        assert sorted(r["symbol"] for r in diff["entered"]) == ["AAA", "BBB"]
        assert diff["left"] == []
        assert diff["stayed"] == []
