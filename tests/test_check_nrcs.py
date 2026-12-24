"""scripts/check_nrcs.py — the NRCS statement watcher.

Fixtures copy REAL WordPress API records fetched live from www.nrcs.org.za on 2026-12-24 (CLAUDE.md:
fixtures from real feed records), trimmed to the fields our `_fields` param requests. The rebuilt
site hasn't published a recall yet, so the two *_RECALL_* records are real ones carrying the title
of a real recall statement from the old site.

The DB-touching paths run on in-memory SQLite — nrcs_watch_items is plain-typed (no JSONB), so
only its table is created and the suite stays database-free by default.
"""

from datetime import date
from pathlib import Path

import certifi
import pytest
from curl_cffi.requests import exceptions as curl_exceptions
from resend.exceptions import ResendError
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.config import settings
from app.modules.recalls.models import NrcsWatchItem
from scripts import check_nrcs
from scripts.check_nrcs import (
    SOURCE_MEDIA,
    SOURCE_POSTS,
    WatchBrokenError,
    WatchFetchError,
    is_recall_related,
    parse_wp_items,
    plan_updates,
    process,
)

NEWS_ORDINARY_ITEM = {
    "id": 546,
    "date": "2026-09-01T08:34:57",
    "title": {"rendered": "MEDIA INTERVIEWS UPDATE"},
    "link": "https://www.nrcs.org.za/media-interviews-update/",
}
NEWS_RECALL_ITEM = {
    "id": 1109,
    "date": "2026-09-24T09:28:30",
    "title": {"rendered": "NRCS orders for National recall of  PILCHARDS tin fish"},
    "link": "https://www.nrcs.org.za/events/",
}
MEDIA_ORDINARY_FILE = {
    "id": 2049,
    "date": "2026-12-23T13:02:17",
    "title": {"rendered": "Tender Submission &#8211; Network and Wifi"},
    "source_url": "https://www.nrcs.org.za/wp-content/uploads/2026/12/Tender-Submission-Network-and-Wifi.pdf",  # noqa: E501
}
MEDIA_RECALL_FILE = {
    "id": 2018,
    "date": "2026-11-30T13:05:41",
    "title": {"rendered": "NRCS calls for a nationwide recall of ECONO CEMENT final statement"},
    "source_url": "https://www.nrcs.org.za/wp-content/uploads/2026/11/VC-9093.pdf",
}


def _items(*records):
    return parse_wp_items(SOURCE_POSTS, [r for r in records if "link" in r]) + (
        parse_wp_items(SOURCE_MEDIA, [r for r in records if "source_url" in r])
    )


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------


def test_parse_maps_a_post():
    (item,) = _items(NEWS_ORDINARY_ITEM)
    assert item == {
        "source": SOURCE_POSTS,
        "item_key": "546",
        "title": "MEDIA INTERVIEWS UPDATE",
        "release_date": date(2026, 9, 1),
        "url": "https://www.nrcs.org.za/media-interviews-update/",
    }


def test_parse_maps_a_file_to_its_document_and_decodes_the_title():
    (item,) = _items(MEDIA_ORDINARY_FILE)
    assert item["source"] == SOURCE_MEDIA
    assert item["title"] == "Tender Submission – Network and Wifi"
    assert item["url"] == MEDIA_ORDINARY_FILE["source_url"]


def test_parse_skips_record_without_id():
    assert parse_wp_items(SOURCE_POSTS, [{"title": {"rendered": "orphan"}}]) == []


def test_is_recall_related_flags_recall_titles_only():
    assert is_recall_related(NEWS_RECALL_ITEM["title"]["rendered"])
    assert is_recall_related(MEDIA_RECALL_FILE["title"]["rendered"])
    assert not is_recall_related(NEWS_ORDINARY_ITEM["title"]["rendered"])


# ---------------------------------------------------------------------------
# Diff plan
# ---------------------------------------------------------------------------


def test_plan_updates_first_run_seeds_silently():
    plan = plan_updates({}, _items(NEWS_RECALL_ITEM, NEWS_ORDINARY_ITEM, MEDIA_RECALL_FILE))
    assert len(plan.seed) == 3
    assert plan.notify == []


def test_plan_updates_new_item_past_first_run_notifies():
    existing = {SOURCE_POSTS: {"546"}, SOURCE_MEDIA: {"2018"}}
    plan = plan_updates(existing, _items(NEWS_RECALL_ITEM, NEWS_ORDINARY_ITEM, MEDIA_RECALL_FILE))
    assert plan.seed == []
    assert [i["item_key"] for i in plan.notify] == ["1109"]


def test_plan_updates_first_run_is_judged_per_source():
    # Posts have history but the media library has never been seen: the media backlog seeds silently
    # while the genuinely new news item still gets emailed — one container's first run must not
    # suppress (or spam) the other.
    existing = {SOURCE_POSTS: {"546"}}
    plan = plan_updates(existing, _items(NEWS_RECALL_ITEM, NEWS_ORDINARY_ITEM, MEDIA_RECALL_FILE))
    assert [i["item_key"] for i in plan.seed] == ["2018"]
    assert [i["item_key"] for i in plan.notify] == ["1109"]


def test_plan_updates_dedupes_repeated_records_in_one_payload():
    existing = {SOURCE_POSTS: {"546"}}
    plan = plan_updates(existing, _items(NEWS_RECALL_ITEM) + _items(NEWS_RECALL_ITEM))
    assert len(plan.notify) == 1


def test_plan_updates_sorts_notifications_newest_first_none_dates_last():
    existing = {SOURCE_MEDIA: {"0"}}
    dated_old = _items(MEDIA_RECALL_FILE)[0]
    dated_new = {**dated_old, "item_key": "52", "release_date": date(2026, 12, 1)}
    undated = {**dated_new, "item_key": "53", "release_date": None}
    plan = plan_updates(existing, [dated_old, undated, dated_new])
    assert [i["item_key"] for i in plan.notify] == ["52", "2018", "53"]


def test_unrelated_files_are_recorded_but_never_emailed():
    # The library is mostly tender paperwork. Recording it still matters: it is what marks the
    # source as past its first run, so the first recall PDF is emailed rather than seeded.
    plan = plan_updates({SOURCE_MEDIA: {"1"}}, _items(MEDIA_ORDINARY_FILE, MEDIA_RECALL_FILE))
    assert [i["item_key"] for i in plan.seed] == ["2049"]
    assert [i["item_key"] for i in plan.notify] == ["2018"]


# ---------------------------------------------------------------------------
# Fetch retry behavior (the site's observed failure shapes)
# ---------------------------------------------------------------------------


class _FakeResponse:
    def __init__(self, content: bytes, json_value=None, *, status_code=200, pages=1):
        self.content = content
        self.status_code = status_code
        self.headers = {"X-WP-TotalPages": str(pages)}
        self._json_value = json_value

    def raise_for_status(self):
        if self.status_code >= 400:
            raise curl_exceptions.HTTPError(f"HTTP {self.status_code}", 0, self)

    def json(self):
        if self._json_value is None:
            raise ValueError("not JSON")
        return self._json_value


def test_get_page_retries_empty_200_then_succeeds(monkeypatch):
    responses = iter(
        [
            _FakeResponse(b""),  # the intermittent empty-200 quirk
            _FakeResponse(b"[]", []),
        ]
    )
    sleeps = []
    monkeypatch.setattr(check_nrcs.curl_requests, "get", lambda *a, **k: next(responses))
    monkeypatch.setattr(check_nrcs.time, "sleep", sleeps.append)

    assert check_nrcs._get_page("https://example.invalid", {}) == ([], 1)
    assert sleeps == [check_nrcs._FETCH_RETRY_SLEEP_SECONDS]


def test_get_page_gives_up_on_persistent_runtime_error_page(monkeypatch):
    # During outages the site has served an HTML error page as a 200, which must exhaust retries and
    # raise, not crash on parse or loop forever.
    calls = []

    def _runtime_error_page(*args, **kwargs):
        calls.append(1)
        return _FakeResponse(b"<!DOCTYPE html><title>Runtime Error</title>")

    monkeypatch.setattr(check_nrcs.curl_requests, "get", _runtime_error_page)
    monkeypatch.setattr(check_nrcs.time, "sleep", lambda _s: None)

    with pytest.raises(WatchFetchError) as raised:
        check_nrcs._get_page("https://example.invalid", {})
    assert not isinstance(raised.value, WatchBrokenError)  # an outage, so only skipped
    assert len(calls) == check_nrcs._FETCH_ATTEMPTS


def test_get_all_follows_every_page(monkeypatch):
    def _get(_url, params, **_kwargs):
        return _FakeResponse(b"[...]", [{"id": int(params["page"])}], pages=2)

    monkeypatch.setattr(check_nrcs.curl_requests, "get", _get)
    assert check_nrcs._get_all("https://example.invalid", "id") == [{"id": 1}, {"id": 2}]


def _raise_certificate_error(*_args, **_kwargs):
    raise curl_exceptions.CertificateVerifyError("unable to get local issuer certificate")


def _endpoint_gone(*_args, **_kwargs):
    return _FakeResponse(b"<!DOCTYPE html>", status_code=404)


@pytest.mark.parametrize("get", [_raise_certificate_error, _endpoint_gone])
def test_a_broken_api_fails_the_job_after_processing_what_was_reachable(monkeypatch, get):
    # Both happened when the site was rebuilt, and were reported as an outage for weeks.
    monkeypatch.setattr(check_nrcs.curl_requests, "get", get)
    monkeypatch.setattr(check_nrcs.time, "sleep", lambda _s: None)
    reachable = _items(MEDIA_RECALL_FILE)
    monkeypatch.setattr(
        check_nrcs,
        "_FETCHERS",
        ((SOURCE_POSTS, check_nrcs.fetch_posts), (SOURCE_MEDIA, lambda: reachable)),
    )
    processed = []
    monkeypatch.setattr(
        check_nrcs, "_process_and_report", lambda items, _s: processed.extend(items)
    )

    with pytest.raises(SystemExit, match=SOURCE_POSTS):
        check_nrcs.main()
    assert processed == reachable


def test_an_outage_skips_the_run_without_failing(monkeypatch):
    def _timeout(*_args, **_kwargs):
        raise curl_exceptions.Timeout("timed out")

    monkeypatch.setattr(check_nrcs.curl_requests, "get", _timeout)
    monkeypatch.setattr(check_nrcs.time, "sleep", lambda _s: None)
    check_nrcs.main()


def test_ca_bundle_adds_the_intermediate_to_the_standard_roots():
    bundle = Path(check_nrcs._ca_bundle()).read_text()
    assert check_nrcs._INTERMEDIATE_CA.read_text() in bundle
    assert Path(certifi.where()).read_text() in bundle


# ---------------------------------------------------------------------------
# process() — diff, email gating, and record-after-send ordering (SQLite)
# ---------------------------------------------------------------------------


@pytest.fixture()
def session():
    engine = create_engine("sqlite://")
    # Only the watcher's table — the other models use Postgres-only types (JSONB/TSVECTOR).
    NrcsWatchItem.__table__.create(engine)
    with Session(engine) as session:
        yield session


def _stored_keys(session):
    return set(session.scalars(select(NrcsWatchItem.item_key)))


def _enable_email(monkeypatch, operator="ops@example.com"):
    monkeypatch.setattr(settings, "resend_api_key", "re_test_key")
    monkeypatch.setattr(settings, "operator_email", operator)


def test_process_first_run_seeds_backlog_without_emailing(session, monkeypatch):
    _enable_email(monkeypatch)
    sent = []

    summary = process(session, _items(NEWS_RECALL_ITEM, MEDIA_RECALL_FILE), send_email=sent.append)

    assert sent == []
    assert summary == {"fetched": 2, "seeded": 2, "notified": 0, "held": 0, "email_sent": False}
    assert _stored_keys(session) == {"1109", "2018"}


def test_process_emails_and_records_only_new_items(session, monkeypatch):
    _enable_email(monkeypatch)
    process(session, _items(NEWS_ORDINARY_ITEM, MEDIA_RECALL_FILE), send_email=lambda _i: None)
    sent = []

    summary = process(
        session,
        _items(NEWS_ORDINARY_ITEM, NEWS_RECALL_ITEM, MEDIA_RECALL_FILE),
        send_email=sent.append,
    )

    assert [i["item_key"] for i in sent[0]] == ["1109"]
    assert summary == {"fetched": 3, "seeded": 0, "notified": 1, "held": 0, "email_sent": True}
    assert _stored_keys(session) == {"546", "1109", "2018"}


def test_process_holds_new_items_unseen_when_email_unavailable(session, monkeypatch):
    _enable_email(monkeypatch)
    process(session, _items(NEWS_ORDINARY_ITEM), send_email=lambda _i: None)
    sent = []

    # operator_email unset → the new item must be held back, NOT recorded, so it resurfaces.
    monkeypatch.setattr(settings, "operator_email", None)
    summary = process(session, _items(NEWS_ORDINARY_ITEM, NEWS_RECALL_ITEM), send_email=sent.append)
    assert sent == []
    assert summary == {"fetched": 2, "seeded": 0, "notified": 0, "held": 1, "email_sent": False}
    assert _stored_keys(session) == {"546"}

    # Email restored → the held item surfaces on the next run.
    monkeypatch.setattr(settings, "operator_email", "ops@example.com")
    summary = process(session, _items(NEWS_ORDINARY_ITEM, NEWS_RECALL_ITEM), send_email=sent.append)
    assert [i["item_key"] for i in sent[0]] == ["1109"]
    assert summary["notified"] == 1
    assert _stored_keys(session) == {"546", "1109"}


def test_process_send_failure_records_nothing_new(session, monkeypatch):
    _enable_email(monkeypatch)
    process(session, _items(NEWS_ORDINARY_ITEM), send_email=lambda _i: None)

    def _boom(_items):
        raise ResendError(code=500, error_type="error", message="HTTP 500", suggested_action="")

    with pytest.raises(ResendError):
        process(session, _items(NEWS_ORDINARY_ITEM, NEWS_RECALL_ITEM), send_email=_boom)
    # The failed notification stays unseen — it must resurface next run, never drop silently.
    assert _stored_keys(session) == {"546"}


# ---------------------------------------------------------------------------
# Resend retry policy (mocks raise the real SDK exception — CLAUDE.md)
# ---------------------------------------------------------------------------


def _resend_error(code: int) -> ResendError:
    return ResendError(code=code, error_type="error", message=f"HTTP {code}", suggested_action="")


def test_send_with_retry_permanent_4xx_raises_immediately(monkeypatch):
    attempts = []

    def _reject(_params):
        attempts.append(1)
        raise _resend_error(422)

    monkeypatch.setattr(check_nrcs.resend.Emails, "send", _reject)
    monkeypatch.setattr(check_nrcs.time, "sleep", lambda _s: pytest.fail("must not sleep"))

    with pytest.raises(ResendError):
        check_nrcs._send_with_retry({})
    assert len(attempts) == 1


def test_send_with_retry_transient_5xx_retries_then_succeeds(monkeypatch):
    outcomes = iter([_resend_error(503), None])
    sleeps = []

    def _flaky(_params):
        outcome = next(outcomes)
        if outcome is not None:
            raise outcome

    monkeypatch.setattr(check_nrcs.resend.Emails, "send", _flaky)
    monkeypatch.setattr(check_nrcs.time, "sleep", sleeps.append)

    check_nrcs._send_with_retry({})
    assert sleeps == [check_nrcs.RETRY_DELAYS[0]]


# ---------------------------------------------------------------------------
# Email rendering
# ---------------------------------------------------------------------------


def test_watch_html_escapes_titles_and_caps_listed_items():
    hostile = {
        "source": SOURCE_POSTS,
        "item_key": "999",
        "title": '<script>alert("x")</script>',
        "release_date": None,
        "url": None,
    }
    many = [dict(hostile, item_key=str(n)) for n in range(check_nrcs._EMAIL_MAX_ITEMS + 5)]

    body = check_nrcs._watch_html([hostile])
    assert "<script>" not in body
    assert "&lt;script&gt;" in body

    capped = check_nrcs._watch_html(many)
    assert "and 5 more" in capped
