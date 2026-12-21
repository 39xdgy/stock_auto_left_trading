"""
HTTP surface checks through the FastAPI TestClient (httpx, no network):
panel, feature-flag round-trip, the 422 error envelope, a watchlist
screen end-to-end on faked yfinance, and the auth flag.
"""

from app.core.config import settings
from app.services.feature_flags import DEFAULT_FLAGS
from tests.conftest import make_hourly_df


def test_panel_is_served(client):
    response = client.get("/panel")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert "<html" in response.text.lower()


class TestFeaturesAPI:
    def test_get_put_roundtrip(self, client):
        response = client.get("/api/v1/features")
        assert response.status_code == 200
        body = response.json()
        assert body["flags"] == DEFAULT_FLAGS
        assert set(body["descriptions"]) == set(DEFAULT_FLAGS)
        for key in (
            "api_key_configured",
            "alert_webhook_configured",
            "scheduler_available",
            "market_calendar_available",
        ):
            assert isinstance(body[key], bool)

        response = client.put("/api/v1/features", json={"flags": {"alerts": True}})
        assert response.status_code == 200
        assert response.json()["flags"]["alerts"] is True

        # The toggle sticks on a subsequent read.
        assert client.get("/api/v1/features").json()["flags"]["alerts"] is True

    def test_unknown_flag_is_a_400_with_envelope(self, client):
        response = client.put("/api/v1/features", json={"flags": {"bogus": True}})
        assert response.status_code == 400
        body = response.json()
        assert "bogus" in body["detail"]
        assert body["error"]["code"] == 400


def test_invalid_screen_body_returns_422_envelope(client):
    response = client.post(
        "/api/v1/screener/screen", json={"volatility_threshold": 100}
    )
    assert response.status_code == 422

    body = response.json()
    # Legacy-compatible "detail" list plus the structured envelope.
    assert isinstance(body["detail"], list)
    assert body["error"]["code"] == 422
    assert body["error"]["message"] == "Request validation failed"
    assert body["error"]["request_id"]
    assert response.headers.get("X-Request-ID") == body["error"]["request_id"]


def test_watchlist_screen_end_to_end(client, fake_yf, freeze_now, flags):
    flags(bulk_fetch=False, market_calendar=False)
    fake_yf.frames["AAPL"] = make_hourly_df(4)

    response = client.post(
        "/api/v1/screener/screen",
        json={
            "symbols": ["AAPL"],
            "volatility_threshold": 2.0,
            "lookback_days": 3,
            "min_avg_daily_volume": 0,
        },
    )
    assert response.status_code == 200

    body = response.json()
    assert body["total_scanned"] == 1
    assert body["total_matched"] == 1
    assert body["returned_count"] == 1
    assert body["total_errors"] == 0

    stock = body["stocks"][0]
    assert stock["symbol"] == "AAPL"
    assert stock["last_close"] == 100.0
    assert stock["data_as_of"].startswith("2024-03-08")
    assert len(stock["daily_volatility"]) == 3

    # run_history is on by default: the run was persisted and is fetchable.
    run_id = body["run_id"]
    assert isinstance(run_id, int)
    detail = client.get(f"/api/v1/runs/{run_id}")
    assert detail.status_code == 200
    assert [r["symbol"] for r in detail.json()["results"]] == ["AAPL"]
    diff = client.get(f"/api/v1/runs/{run_id}/diff")
    assert diff.status_code == 200
    assert diff.json()["compared_to_run_id"] is None


class TestAuthFlag:
    def test_auth_on_requires_matching_key(self, client, flags, monkeypatch):
        flags(auth=True)
        monkeypatch.setattr(settings, "api_key", "test-key-123")

        response = client.get("/api/v1/features")
        assert response.status_code == 401
        assert response.json()["error"]["code"] == 401

        response = client.get(
            "/api/v1/features", headers={"X-API-Key": "wrong-key"}
        )
        assert response.status_code == 401

        response = client.get(
            "/api/v1/features", headers={"X-API-Key": "test-key-123"}
        )
        assert response.status_code == 200

        # Open endpoints stay open with auth enforced.
        assert client.get("/health").status_code == 200
        assert client.get("/").status_code == 200

    def test_auth_off_allows_everything(self, client, flags, monkeypatch):
        flags(auth=False)
        monkeypatch.setattr(settings, "api_key", "test-key-123")
        assert client.get("/api/v1/features").status_code == 200
