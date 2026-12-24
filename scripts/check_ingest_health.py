"""Fail when a recall source hasn't had a successful ingest for several days.

The daily workflow lets each source fail without blocking the rest, so a flaky upstream stays green.
The cost is that a permanently broken feed looks the same as a flaky one: RASFF returned 500 for
eight weeks unnoticed. This runs after everything else and turns the run red once a source has been
failing for longer than a flake lasts.

Run: `python -m scripts.check_ingest_health`
"""

from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select

from app.db import SessionLocal
from app.modules.recalls.models import IngestRun
from app.modules.recalls.service import _COUNTRY_SOURCES

# Sources do miss the odd day, sometimes several in a row (NCC missed four, 2026-10-22 to 25). Runs
# also start up to a day late, so this needs slack beyond whole days.
STALE_AFTER = timedelta(days=5)

SOURCES = sorted({source for sources in _COUNTRY_SOURCES.values() for source in sources})


def stale_sources(last_ok: dict[str, datetime], now: datetime) -> list[str]:
    """One line per source whose last successful ingest is missing or older than STALE_AFTER."""
    problems: list[str] = []
    for source in SOURCES:
        finished = last_ok.get(source)
        if finished is None:
            problems.append(f"{source}: no successful ingest on record")
        elif now - finished > STALE_AFTER:
            problems.append(f"{source}: last succeeded {finished:%Y-%m-%d}")
    return problems


def main() -> None:
    with SessionLocal() as session:
        rows = session.execute(
            select(IngestRun.source, func.max(IngestRun.finished_at))
            .where(IngestRun.status == "ok")
            .group_by(IngestRun.source)
        )
        last_ok = {source: finished for source, finished in rows if finished is not None}
    problems = stale_sources(last_ok, datetime.now(UTC))
    if problems:
        raise SystemExit("Recall sources need attention:\n  " + "\n  ".join(problems))
    print(f"All {len(SOURCES)} recall sources ingested recently.")


if __name__ == "__main__":
    main()
