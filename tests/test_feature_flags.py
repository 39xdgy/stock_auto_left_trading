"""
Feature flag store: defaults, set/persist round-trip, and validation.
Each test gets a fresh flags file + cleared cache via the autouse fixture.
"""

import json

import pytest

from app.core.config import settings
from app.services import feature_flags
from app.services.feature_flags import (
    DEFAULT_FLAGS,
    FLAG_DESCRIPTIONS,
    get_all_flags,
    get_flag,
    set_flags,
)


def test_defaults_without_a_flags_file():
    assert get_all_flags() == DEFAULT_FLAGS
    assert get_flag("bulk_fetch") is True
    assert get_flag("alerts") is False
    assert get_flag("scheduler") is False
    assert get_flag("auth") is False
    assert get_flag("no_such_flag") is False
    assert set(FLAG_DESCRIPTIONS) == set(DEFAULT_FLAGS)


def test_set_flags_updates_and_persists_across_cache_reset():
    updated = set_flags({"alerts": True, "scheduler": True})
    assert updated["alerts"] is True
    assert updated["scheduler"] is True
    assert get_flag("alerts") is True

    # Persisted to settings.feature_flags_file...
    with open(settings.feature_flags_file) as f:
        stored = json.load(f)
    assert stored["alerts"] is True
    assert stored["scheduler"] is True

    # ...and survives a process "restart" (cache cleared, reloaded from disk).
    feature_flags._flags = None
    assert get_flag("alerts") is True
    assert get_flag("bulk_fetch") is True  # untouched flags keep defaults


@pytest.mark.parametrize(
    "updates",
    [
        {"no_such_flag": True},   # unknown key
        {"alerts": "yes"},        # non-boolean value
        {"alerts": 1},            # int is not bool
    ],
)
def test_set_flags_rejects_invalid_updates(updates):
    with pytest.raises(ValueError):
        set_flags(updates)
    # The failed update applied nothing.
    assert get_all_flags() == DEFAULT_FLAGS
