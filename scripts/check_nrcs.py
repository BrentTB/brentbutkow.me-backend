"""NRCS statement watcher — email the operator when the NRCS publishes something new.

South Africa's NRCS is the recall gap no feed or alert covers: its statements reach neither the NCC
feed nor any API we ingest. The curated SA list (app/modules/recalls/seed_za.py) is maintained by
hand, so the missing piece is *hearing about* new NRCS statements. This script polls the site's
WordPress REST API — posts, plus the media library, since statements are often published only as a
PDF — and emails the operator what it hasn't seen before. The library is mostly tender paperwork, so
a file is emailed only when its title looks recall-related; every post is. Notify-only: it never
writes to `recalls`; a human decides what joins the curated list.

(The site was SharePoint until a mid-2026 rebuild. Those endpoints now 404.)

Mass-send safety (CLAUDE.md): the first sight of a source seeds its current backlog silently —
"first run" is a normal production state and the historical backlog must never become email lines.
Past first run, new items are recorded as seen only after the notification email is handed to
Resend, so a disabled or failed send leaves them unseen to resurface next run rather than drop
silently.

Failure handling: the site vanishes for hours at a time, so an *unreachable* source skips this run
without failing the job (its items are still new tomorrow). A *broken* one — endpoint gone, or a
certificate that won't verify — never heals by waiting, so it fails the job once everything
reachable has been processed. Both once happened together and were reported as a skipped run for
weeks. A Resend failure also propagates and fails the job.

Run: `python -m scripts.check_nrcs` (daily via .github/workflows/ingest.yml; the first manual or
scheduled run just seeds the backlog).
"""

from __future__ import annotations

import html
import logging
import re
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any, TypedDict

import certifi
import resend
from curl_cffi import requests as curl_requests
from resend.exceptions import ResendError
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.db import SessionLocal
from app.modules.recalls.models import NrcsWatchItem
from app.modules.recalls.normalize import strip_html

# Importing the email module also configures resend.api_key from settings (or logs that email is
# disabled) — the same setup path the dispatcher relies on.
from app.subscriptions.email import RETRY_DELAYS, email_disabled, is_permanent_failure

logger = logging.getLogger(__name__)

_BASE = "https://www.nrcs.org.za"
_POSTS_ENDPOINT = f"{_BASE}/wp-json/wp/v2/posts"
_MEDIA_ENDPOINT = f"{_BASE}/wp-json/wp/v2/media"
_PAGE = 100  # WordPress caps per_page at 100
_MAX_PAGES = 20  # runaway guard; the media library is ~2 pages

# The server omits its intermediate certificate, so the chain can't be built from the standard roots
# alone. This is that public intermediate (Sectigo DV R36, valid to 2036); it chains to a root
# certifi already trusts, so verification stays fully on.
_INTERMEDIATE_CA = Path(__file__).with_name("nrcs_intermediate_ca.pem")

SOURCE_POSTS = "wp_posts"
SOURCE_MEDIA = "wp_media"

_FETCH_ATTEMPTS = 4
_FETCH_RETRY_SLEEP_SECONDS = 5

# Cap on the items *listed* in one email — everything is still recorded and counted in the subject.
# Only reachable if the NRCS bulk re-imports its content (new ids); normal volume is ~1-2/month.
_EMAIL_MAX_ITEMS = 30

# Recall-shaped titles: a highlight on posts (which are always emailed), the filter on media files.
_RECALL_HINT = re.compile(
    r"recall|withdraw|unsafe|contaminat|listeri|salmonell|aflatoxin|botul|food safety",
    re.IGNORECASE,
)


class WatchItem(TypedDict):
    source: str
    item_key: str
    title: str
    release_date: date | None
    url: str | None


class WatchFetchError(RuntimeError):
    """The NRCS API stayed unreachable across every retry — skip this source this run."""


class WatchBrokenError(WatchFetchError):
    """The API answered in a way waiting won't fix (endpoint gone, bad certificate)."""


# ---------------------------------------------------------------------------
# Fetch + parse
# ---------------------------------------------------------------------------


@lru_cache(maxsize=1)
def _ca_bundle() -> str:
    """Path to a CA bundle of the standard roots plus the intermediate the NRCS server omits."""
    with tempfile.NamedTemporaryFile("w", suffix=".pem", delete=False) as bundle:
        bundle.write(Path(certifi.where()).read_text() + "\n" + _INTERMEDIATE_CA.read_text())
    return bundle.name


def _is_broken(exc: Exception) -> bool:
    if isinstance(exc, curl_requests.exceptions.CertificateVerifyError):
        return True
    response = getattr(exc, "response", None)
    return getattr(response, "status_code", None) in (404, 410)


def _get_page(url: str, params: dict[str, str]) -> tuple[list[dict[str, Any]], int]:
    """GET one page of a WordPress collection: (items, total pages), retrying transient failures.

    Empty 200 bodies, HTML error pages (which json() rejects), transport errors and non-2xx all
    retry. Only the failure *class* is reported — never str(exc), which embeds the request URL
    (CLAUDE.md).
    """
    last_error = "no attempt made"
    broken = False
    for attempt in range(_FETCH_ATTEMPTS):
        if attempt:
            time.sleep(_FETCH_RETRY_SLEEP_SECONDS)
        broken = False
        try:
            response = curl_requests.get(
                url,
                params=params,
                headers={"Accept": "application/json"},
                impersonate="chrome",
                timeout=45,
                verify=_ca_bundle(),  # type: ignore[arg-type]  # a CA path works; the stub says bool
            )
            response.raise_for_status()
            if not response.content:
                last_error = "empty 200 body"
                continue
            payload = response.json()
        except (curl_requests.exceptions.RequestException, ValueError) as exc:
            last_error = type(exc).__name__
            broken = _is_broken(exc)
            continue
        if not isinstance(payload, list):
            last_error = "non-list JSON payload"
            continue
        return payload, int(response.headers.get("X-WP-TotalPages") or 1)
    error = WatchBrokenError if broken else WatchFetchError
    raise error(f"gave up after {_FETCH_ATTEMPTS} attempts (last: {last_error})")


def _get_all(url: str, fields: str) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    page, total_pages = 1, 1
    while page <= min(total_pages, _MAX_PAGES):
        batch, total_pages = _get_page(
            url, {"per_page": str(_PAGE), "page": str(page), "_fields": fields}
        )
        items.extend(batch)
        page += 1
    return items


def parse_wp_items(source: str, items: list[dict[str, Any]]) -> list[WatchItem]:
    parsed: list[WatchItem] = []
    for item in items:
        item_id = item.get("id")
        if item_id is None:
            continue
        parsed.append(
            {
                "source": source,
                "item_key": str(item_id),
                "title": strip_html((item.get("title") or {}).get("rendered")) or "(untitled)",
                "release_date": _parse_date(item.get("date")),
                # A file links straight to the document; a post links to its page.
                "url": item.get("source_url") or item.get("link"),
            }
        )
    return parsed


def _parse_date(value: Any) -> date | None:
    # WordPress dates arrive as "2026-12-10T09:30:35"; only the
    # date part matters here, and a malformed value must not sink the whole item.
    if not isinstance(value, str) or not value:
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def fetch_posts() -> list[WatchItem]:
    return parse_wp_items(SOURCE_POSTS, _get_all(_POSTS_ENDPOINT, "id,date,title,link"))


def fetch_media() -> list[WatchItem]:
    return parse_wp_items(SOURCE_MEDIA, _get_all(_MEDIA_ENDPOINT, "id,date,title,source_url"))


_FETCHERS: tuple[tuple[str, Callable[[], list[WatchItem]]], ...] = (
    (SOURCE_POSTS, fetch_posts),
    (SOURCE_MEDIA, fetch_media),
)


# ---------------------------------------------------------------------------
# Diff plan
# ---------------------------------------------------------------------------


def is_recall_related(title: str) -> bool:
    return bool(_RECALL_HINT.search(title))


@dataclass
class Plan:
    seed: list[WatchItem]  # record silently: a source's first-run backlog, or an unrelated file
    notify: list[WatchItem]  # genuinely new past first run — email, then record


def plan_updates(existing: dict[str, set[str]], fetched: list[WatchItem]) -> Plan:
    """Split fetched items into silent first-run seeds and email-worthy news.

    First run is judged per source: seeding one container's history must not suppress (or spam)
    the other — same per-scope principle as the dispatch backfill guard (CLAUDE.md).
    """
    seed: list[WatchItem] = []
    notify: list[WatchItem] = []
    seen_this_run: set[tuple[str, str]] = set()
    for item in fetched:
        pair = (item["source"], item["item_key"])
        if pair in seen_this_run:  # defensive: a duplicate in one payload must not double-insert
            continue
        seen_this_run.add(pair)
        if item["item_key"] in existing.get(item["source"], set()):
            continue
        unrelated_file = item["source"] == SOURCE_MEDIA and not is_recall_related(item["title"])
        if existing.get(item["source"]) and not unrelated_file:
            notify.append(item)
        else:
            seed.append(item)
    notify.sort(key=lambda item: item["release_date"] or date.min, reverse=True)
    return Plan(seed=seed, notify=notify)


def load_existing_keys(session: Session) -> dict[str, set[str]]:
    existing: dict[str, set[str]] = {}
    for source, item_key in session.execute(select(NrcsWatchItem.source, NrcsWatchItem.item_key)):
        existing.setdefault(source, set()).add(item_key)
    return existing


def _insert_items(session: Session, items: list[WatchItem]) -> None:
    session.add_all(
        NrcsWatchItem(
            source=item["source"],
            item_key=item["item_key"],
            title=item["title"],
            release_date=item["release_date"],
            url=item["url"],
        )
        for item in items
    )


# ---------------------------------------------------------------------------
# Email
# ---------------------------------------------------------------------------


def _send_with_retry(params: resend.Emails.SendParams) -> None:
    """Sync twin of app.subscriptions.email.send_with_retry (async is for the request path; this
    script is synchronous). Same policy: permanent 4xx raises immediately, 429/5xx retries."""
    last_exc: ResendError | None = None
    for delay in (None, *RETRY_DELAYS):
        if delay is not None:
            time.sleep(delay)
        try:
            resend.Emails.send(params)
            return
        except ResendError as exc:
            if is_permanent_failure(exc):
                raise
            last_exc = exc
    assert last_exc is not None  # always set when the retry loop exhausts
    raise last_exc


def send_watch_email(items: list[WatchItem]) -> None:
    operator_email = (settings.operator_email or "").strip()
    if not operator_email:
        # process() gates on this before calling; failing loudly beats silently "sending" nowhere.
        raise RuntimeError("operator_email is not configured")
    recall_count = sum(1 for item in items if is_recall_related(item["title"]))
    today = datetime.now(UTC).date().isoformat()
    subject = f"NRCS watch: {len(items)} new statement(s), {recall_count} recall-related — {today}"
    _send_with_retry(
        {
            "from": settings.resend_from_address,
            "to": [operator_email],
            "subject": subject,
            "html": _watch_html(items),
        }
    )


def _watch_html(items: list[WatchItem]) -> str:
    shown = items[:_EMAIL_MAX_ITEMS]
    rows = "".join(_item_row(item) for item in shown)
    overflow = len(items) - len(shown)
    overflow_note = ""
    if overflow:
        overflow_note = (
            f'<p style="margin:12px 0 0 0;font-size:13px;color:#888888;">'
            f"&hellip;and {overflow} more (all recorded; likely a bulk re-import on the NRCS "
            f"site rather than {overflow} real statements).</p>"
        )
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
</head>
<body style="margin:0;padding:0;background:#f5f5f5;font-family:Arial,Helvetica,sans-serif;">
  <table width="100%" cellpadding="0" cellspacing="0" style="background:#f5f5f5;padding:32px 0;">
    <tr>
      <td align="center">
        <table width="600" cellpadding="0" cellspacing="0"
               style="background:#ffffff;border-radius:6px;overflow:hidden;
                      max-width:600px;width:100%;">
          <tr>
            <td style="background:#1a1a2e;padding:24px 32px;">
              <span style="color:#ffffff;font-size:20px;font-weight:bold;">
                Recall Radar &mdash; NRCS watch
              </span>
            </td>
          </tr>
          <tr>
            <td style="padding:24px 32px;">
              <p style="margin:0 0 16px 0;font-size:14px;color:#444444;line-height:1.6;">
                New statements on the NRCS site since the last check. If one is a food recall,
                add it to the curated SA list (app/modules/recalls/seed_za.py) by hand.
              </p>
              {rows}
              {overflow_note}
            </td>
          </tr>
          <tr>
            <td style="background:#f9f9f9;padding:20px 32px;border-top:1px solid #e8e8e8;">
              <p style="margin:0;font-size:12px;color:#aaaaaa;line-height:1.5;">
                Watching the NRCS site's posts and recall-related files via its WordPress API.
                Notify-only &mdash; nothing is ingested automatically.
              </p>
            </td>
          </tr>
        </table>
      </td>
    </tr>
  </table>
</body>
</html>"""


def _item_row(item: WatchItem) -> str:
    # Title and URL are external-feed values — escape both before interpolation.
    title = html.escape(item["title"], quote=True)
    when = item["release_date"].isoformat() if item["release_date"] else "date unknown"
    badge = ""
    if is_recall_related(item["title"]):
        badge = '<strong style="color:#c0392b;">[recall?]</strong>&nbsp;'
    link = ""
    if item["url"]:
        url = html.escape(item["url"], quote=True)
        link = (
            f'<br><a href="{url}" style="color:#1a1a2e;font-size:12px;'
            f'text-decoration:underline;">{url}</a>'
        )
    return (
        f'<div style="padding:10px 0;border-bottom:1px solid #f0f0f0;font-size:14px;'
        f'color:#333333;">'
        f"{badge}<strong>{title}</strong> &middot; {when}{link}"
        f"</div>"
    )


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


def process(
    session: Session,
    fetched: list[WatchItem],
    send_email: Callable[[list[WatchItem]], None] = send_watch_email,
) -> dict[str, Any]:
    """Diff fetched items against the seen table; email the new ones, then record them.

    Every return path carries the same summary keys (CLAUDE.md). Order matters: the email goes out
    *before* the notify items are recorded, so a send failure leaves them unseen to resurface next
    run — a crash after the send can at worst repeat an email, never lose one.
    """
    plan = plan_updates(load_existing_keys(session), fetched)
    summary: dict[str, Any] = {
        "fetched": len(fetched),
        "seeded": len(plan.seed),
        "notified": 0,
        "held": 0,
        "email_sent": False,
    }
    if plan.notify and (email_disabled() or not (settings.operator_email or "").strip()):
        # No way to notify — record only the silent seeds and hold the new items back unseen, so
        # they surface (rather than vanish) once email is configured again.
        logger.warning(
            "NRCS watch: %d new statement(s) held — email disabled or operator_email unset.",
            len(plan.notify),
        )
        summary["held"] = len(plan.notify)
        _insert_items(session, plan.seed)
        session.commit()
        return summary
    if plan.notify:
        send_email(plan.notify)
        summary["notified"] = len(plan.notify)
        summary["email_sent"] = True
    _insert_items(session, plan.seed + plan.notify)
    session.commit()
    return summary


def main() -> None:
    fetched: list[WatchItem] = []
    skipped: list[str] = []
    broken: list[str] = []
    for source, fetcher in _FETCHERS:
        try:
            fetched.extend(fetcher())
        except WatchBrokenError as exc:
            broken.append(f"{source} ({exc})")
        except WatchFetchError as exc:
            # The NRCS site disappears for hours at a time — an unreachable source skips this run
            # rather than failing the job; its items are still new next run.
            skipped.append(source)
            logger.warning("NRCS %s unreachable, skipping this run: %s", source, exc)
    if fetched:
        _process_and_report(fetched, skipped)
    elif skipped:
        print(f"NRCS watch: site unreachable ({', '.join(skipped)} skipped); nothing checked.")
    if broken:
        raise SystemExit(f"NRCS watch is broken and needs a code fix: {'; '.join(broken)}")


def _process_and_report(fetched: list[WatchItem], skipped: list[str]) -> None:
    session = SessionLocal()
    try:
        summary = process(session, fetched)
    finally:
        session.close()

    skipped_part = f" ({', '.join(skipped)} unreachable, skipped)" if skipped else ""
    print(
        f"NRCS watch: {summary['fetched']} item(s) fetched{skipped_part}, "
        f"{summary['seeded']} seeded silently, {summary['notified']} emailed, "
        f"{summary['held']} held (email unavailable)."
    )


if __name__ == "__main__":
    main()
