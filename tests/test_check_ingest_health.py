from datetime import UTC, datetime, timedelta

from scripts.check_ingest_health import SOURCES, STALE_AFTER, stale_sources

NOW = datetime(2026, 12, 24, 9, tzinfo=UTC)


def test_recent_successes_are_healthy_even_after_a_few_flaky_days():
    last_ok = dict.fromkeys(SOURCES, NOW - timedelta(days=4))
    assert stale_sources(last_ok, NOW) == []


def test_a_source_down_for_longer_is_named():
    last_ok = dict.fromkeys(SOURCES, NOW)
    last_ok["rasff_eu"] = NOW - STALE_AFTER - timedelta(minutes=1)
    (problem,) = stale_sources(last_ok, NOW)
    assert problem.startswith("rasff_eu")


def test_a_source_that_never_succeeded_is_named():
    last_ok = dict.fromkeys(SOURCES, NOW)
    del last_ok["ncc_za"]
    assert stale_sources(last_ok, NOW) == ["ncc_za: no successful ingest on record"]
