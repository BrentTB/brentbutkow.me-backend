from collections.abc import Callable, Iterable
from datetime import UTC, date, datetime
from typing import Any

from sqlalchemy import delete, func, or_, select, tuple_
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session, defer
from sqlalchemy.sql.selectable import Select, TableValuedAlias

from app.modules.recalls.anomalies import detect_anomalies
from app.modules.recalls.cfia_ca import fetch_cfia, normalize_cfia
from app.modules.recalls.forecast import forecast_series
from app.modules.recalls.fsa_uk import fetch_fsa, normalize_fsa
from app.modules.recalls.fsis import fetch_fsis, normalize_fsis
from app.modules.recalls.models import (
    IngestRun,
    Recall,
    RecallEvent,
    RecallNeighbor,
    RecallStatsCache,
    RecallTopic,
)
from app.modules.recalls.ncc_za import fetch_ncc, normalize_ncc
from app.modules.recalls.normalize import NormalizedRecall
from app.modules.recalls.openfda import fetch_enforcement, normalize_recall
from app.modules.recalls.rasff_eu import RASFF_WINDOW_HOST, fetch_rasff, normalize_rasff
from app.modules.recalls.schemas import (
    Anomaly,
    AnomalyMonth,
    AnomalyScope,
    CategoryCount,
    EntityCount,
    EventOut,
    ForecastPoint,
    IngestResult,
    LabelCount,
    MonthCount,
    RecallFacets,
    RecallListResult,
    RecallOut,
    RecallSort,
    RecallSource,
    RecallStats,
    SeverityLabel,
    SimilarRecall,
    TopicOut,
    TrendBucket,
    TrendGroup,
    TrendResult,
)
from app.modules.recalls.seed_za import fetch_seed, normalize_seed

# Rows per upsert statement — keeps a large backfill to a few statements instead of thousands.
_UPSERT_CHUNK = 500

# How many rows to return for the high-cardinality company breakdown.
_TOP_N = 15

# Recalls are identified by (source, recall_number) — the dedupe + upsert conflict key.
_CONFLICT_KEYS = ("source", "recall_number")

# Which ingest sources belong to each country — scopes the "last updated" timestamp and drives the
# per-country stats rebuild loop (rebuild_stats), so a new country must be registered here.
_COUNTRY_SOURCES = {
    "us": ("openfda_food", "usda_fsis"),
    "uk": ("uk_fsa",),
    "za": ("ncc_za", "seed_za"),
    "ca": ("cfia_food",),
    "eu": ("rasff_eu",),
}

# Longest window a windowed source reaches back to recover from an outage (see _catch_up_days).
_MAX_CATCH_UP_DAYS = 120

# Anomaly scan: how many top entities to monitor, how many flags to surface, and the recency window
# we surface them from — current trends matter more than a big spike from a decade ago.
_ANOMALY_TOP_ENTITIES = 20
_ANOMALY_LIMIT = 8
_ANOMALY_RECENT_MONTHS = 24

# Severity bands surface worst-first in the stats breakdown (label is text, so we order it here).
_SEVERITY_RANK = {
    SeverityLabel.critical.value: 0,
    SeverityLabel.severe.value: 1,
    SeverityLabel.high.value: 2,
    SeverityLabel.moderate.value: 3,
    SeverityLabel.low.value: 4,
}


def _continuous_months(months: list[str]) -> list[str]:
    # Fill the calendar between the first and last present month so the anomaly baseline sees
    # zero-recall months instead of treating sparse months as adjacent.
    if not months:
        return []
    year, month = int(months[0][:4]), int(months[0][5:7])
    end = (int(months[-1][:4]), int(months[-1][5:7]))
    out: list[str] = []
    while (year, month) <= end:
        out.append(f"{year:04d}-{month:02d}")
        month += 1
        if month > 12:
            year, month = year + 1, 1
    return out


def _scope_anomaly(
    scope: AnomalyScope, label: str, series: list[tuple[str, int]]
) -> Anomaly | None:
    # One consolidated card per thing: all its flagged months + the window to chart them against.
    points = detect_anomalies(series)
    if not points:
        return None
    window = [MonthCount(month=m, count=c) for m, c in series[-_ANOMALY_RECENT_MONTHS:]]
    months = [
        AnomalyMonth(
            month=point["month"],
            observed=point["observed"],
            baseline=point["baseline"],
            z=point["z"],
        )
        for point in points
    ]
    return Anomaly(scope=scope, label=label, months=months, series=window)


def _surface_anomalies(
    candidates: list[Anomaly], recent_months: set[str], limit: int
) -> list[Anomaly]:
    # Emphasize current trends: keep only each thing's recent flagged months, drop things with none,
    # rank by peak severity (so the slots go to distinct things), then present newest-first.
    surfaced: list[Anomaly] = []
    for candidate in candidates:
        recent = [month for month in candidate.months if month.month in recent_months]
        if recent:
            surfaced.append(candidate.model_copy(update={"months": recent}))
    surfaced.sort(key=lambda a: max(abs(month.z) for month in a.months), reverse=True)
    surfaced = surfaced[:limit]
    surfaced.sort(key=lambda a: max(month.month for month in a.months), reverse=True)
    return surfaced


def _dedupe(rows: Iterable[NormalizedRecall]) -> list[NormalizedRecall]:
    # Keep the last row per identity so a multi-row upsert can't touch the same PK twice.
    return list({(r["source"], r["recall_number"]): r for r in rows}.values())


def _upsert_recalls(session: Session, rows: list[NormalizedRecall]) -> None:
    for start in range(0, len(rows), _UPSERT_CHUNK):
        chunk = rows[start : start + _UPSERT_CHUNK]
        insert_stmt = pg_insert(Recall).values(chunk)
        update_set: dict[str, Any] = {
            key: insert_stmt.excluded[key] for key in chunk[0] if key not in _CONFLICT_KEYS
        }
        # The DB clock, like the ORM onupdate and the build markers status() compares against.
        update_set["updated_at"] = func.now()
        session.execute(
            insert_stmt.on_conflict_do_update(index_elements=list(_CONFLICT_KEYS), set_=update_set)
        )


def _recall_conditions(
    *,
    country: str | None = None,
    source: str | None = None,
    category: str | None = None,
    classification: str | None = None,
    state: str | None = None,
    affected_country: str | None = None,
    company: str | None = None,
    entity: str | None = None,
    min_severity: float | None = None,
    severity: str | None = None,
    topic: str | None = None,
    event: str | None = None,
    since: date | None = None,
    until: date | None = None,
    search: str | None = None,
    search_substring: bool,
) -> list[Any]:
    # The shared filter set behind both the recall list and the trend chart, so the two scope
    # identically. Each arg is optional; an omitted one adds no constraint. `search_substring` has
    # no default on purpose: every caller must decide (via _needs_substring_search) whether search
    # also gets the unindexed substring pass, so a new call site can't silently pick a behavior.
    conditions: list[Any] = []
    if country:
        conditions.append(Recall.country == country)
    if source:
        conditions.append(Recall.source == source)
    if category:
        conditions.append(Recall.category == category)
    if classification:
        conditions.append(Recall.classification == classification)
    if state:
        # `states` is the array of affected states; match if it contains the requested code.
        conditions.append(Recall.states.contains([state]))
    if affected_country and affected_country.strip():
        # The EU analog of `state`: a recall "affects" a country when that country raised the alert
        # or received the product (EU/RASFF rows; both columns are NULL for other sources).
        # Stored codes are uppercase ISO; accept any case from the client — a lowercase "de" must
        # match DE rows, not silently return nothing.
        code = affected_country.strip().upper()
        conditions.append(
            or_(
                Recall.notifying_country == code,
                Recall.distribution_countries.contains([code]),
            )
        )
    if company:
        # Leading-wildcard ILIKE can't use a btree index, so this is a seq scan. The table grows
        # slowly, so it stays cheap for a long time; revisit with a pg_trgm GIN index if it grows.
        conditions.append(Recall.company_name.ilike(f"%{company}%"))
    if entity:
        # `entities` is the array of {type, value}; match if any element has this value (GIN @>).
        conditions.append(Recall.entities.contains([{"value": entity}]))
    if min_severity is not None:
        # Keep recalls at or above a severity floor — backed by the btree index on severity_score.
        conditions.append(Recall.severity_score >= min_severity)
    if severity:
        # Exact severity band: low / moderate / high / severe / critical.
        conditions.append(Recall.severity_label == severity)
    if topic:
        # Resolve the theme slug to its surrogate id(s), scoped to the country when set — slugs are
        # unique per country, so the same theme in another country is a different row.
        topic_ids = select(RecallTopic.id).where(RecallTopic.slug == topic)
        if country:
            topic_ids = topic_ids.where(RecallTopic.country == country)
        conditions.append(Recall.topic_id.in_(topic_ids))
    if event:
        # Same pattern for the event/outbreak cluster slug → its surrogate id(s), country-scoped.
        event_ids = select(RecallEvent.id).where(RecallEvent.slug == event)
        if country:
            event_ids = event_ids.where(RecallEvent.country == country)
        conditions.append(Recall.event_cluster_id.in_(event_ids))
    if since:
        conditions.append(Recall.report_date >= since)
    if until:
        conditions.append(Recall.report_date <= until)
    if search and search.strip():
        term = search.strip()
        # Full-text first: whole-lexeme matching with relevance ranking, backed by the GIN index
        # on search_vector. The substring match (catches partial UPCs, codes, and word fragments
        # tsvector misses, e.g. "882479" inside a 12-digit UPC) lost its trigram GIN index — it
        # outweighed the text it indexed ~6:1 on disk — so it's a seq scan now, OR-ed in only when
        # the caller's probe says full-text alone found too little.
        fts_match = Recall.search_vector.op("@@")(func.websearch_to_tsquery("english", term))
        if search_substring:
            # Escape LIKE metacharacters so a user's literal % or _ matches literally instead of
            # acting as a wildcard (the term is already bound, so this is correctness, not
            # injection safety).
            like_term = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            conditions.append(
                or_(fts_match, Recall.search_text.ilike(f"%{like_term}%", escape="\\"))
            )
        else:
            conditions.append(fts_match)
    return conditions


# Search is two-phase: the indexed full-text match always runs, and the unindexed substring scan
# joins it only when full-text finds fewer rows than this under the request's filters. Low on
# purpose — a word search with even a few hits doesn't need the substring rescue, which exists for
# fragments (partial UPCs, lot codes) full-text can never match, where the probe finds 0.
_SUBSTRING_FALLBACK_MAX_FTS_MATCHES = 5


def _needs_substring_search(session: Session, filters: dict[str, Any]) -> bool:
    """One probe per request: does this search also need the substring scan?

    Counts the indexed full-text matches under the request's FULL filter set. Every consumer of
    the same filters (recall list, facet counts, trend chart, company type-ahead) makes the same
    probe, so they keep describing the same result set — the outcome depends only on the term plus
    the filters, never on pagination or which facet is being counted.
    """
    if not filters.get("search"):
        return False
    stmt = select(func.count()).select_from(Recall)
    for condition in _recall_conditions(**filters, search_substring=False):
        stmt = stmt.where(condition)
    return (session.scalar(stmt) or 0) < _SUBSTRING_FALLBACK_MAX_FTS_MATCHES


def list_recalls(
    session: Session,
    *,
    limit: int,
    offset: int,
    country: str | None = None,
    source: str | None = None,
    category: str | None = None,
    classification: str | None = None,
    state: str | None = None,
    affected_country: str | None = None,
    company: str | None = None,
    entity: str | None = None,
    min_severity: float | None = None,
    severity: str | None = None,
    topic: str | None = None,
    event: str | None = None,
    since: date | None = None,
    until: date | None = None,
    search: str | None = None,
    sort: str | None = None,
) -> RecallListResult:
    # Treat blank/whitespace-only as "no search" so it doesn't build a no-op tsquery + ranking.
    search = search.strip() if search else None

    filters: dict[str, Any] = {
        "country": country,
        "source": source,
        "category": category,
        "classification": classification,
        "state": state,
        "affected_country": affected_country,
        "company": company,
        "entity": entity,
        "min_severity": min_severity,
        "severity": severity,
        "topic": topic,
        "event": event,
        "since": since,
        "until": until,
        "search": search,
    }
    conditions = _recall_conditions(
        **filters, search_substring=_needs_substring_search(session, filters)
    )

    stmt = select(Recall)
    count_stmt = select(func.count()).select_from(Recall)
    for condition in conditions:
        stmt = stmt.where(condition)
        count_stmt = count_stmt.where(condition)

    # Rank by text relevance when searching, then by severity if asked, then most-recent-first so
    # ties always resolve to a stable, sensible order.
    ordering = []
    if search:
        ordering.append(
            func.ts_rank(Recall.search_vector, func.websearch_to_tsquery("english", search)).desc()
        )
    if sort == RecallSort.severity.value:
        # Tie-break equal severity scores by the scale of the outbreak the recall belongs to (its
        # event cluster's recall count) before recency — so a big historic outbreak outranks an
        # isolated recent recall of the same score, instead of "highest severity" collapsing to the
        # newest of everything sharing a score.
        stmt = stmt.outerjoin(RecallEvent, Recall.event_cluster_id == RecallEvent.id)
        ordering.append(Recall.severity_score.desc().nulls_last())
        ordering.append(RecallEvent.recall_count.desc().nulls_last())
    if sort == RecallSort.novelty.value:
        # The "unusual recalls" feed: most novel first. Exclude recalls with no novelty score (too
        # few neighbours to judge) so the feed isn't padded by text-sparse rows rather than letting
        # them sink to the bottom.
        novelty_present = Recall.novelty_score.is_not(None)
        stmt = stmt.where(novelty_present)
        count_stmt = count_stmt.where(novelty_present)
        ordering.append(Recall.novelty_score.desc())
    ordering.append(Recall.report_date.desc().nulls_last())
    rows = session.scalars(stmt.order_by(*ordering).limit(limit).offset(offset)).all()
    total = session.scalar(count_stmt) or 0

    return RecallListResult(items=[RecallOut.model_validate(row) for row in rows], total=total)


def _affected_country_counts(session: Session, conditions: list[Any]) -> list[LabelCount]:
    # "Affected country" = the notifying member state plus every distribution country, per recall
    # (EU/RASFF rows — both columns are NULL for other sources, so this is empty elsewhere). Each
    # recall counts once per code even when the same code notified AND received distribution:
    # UNION (not UNION ALL) of the per-recall (pk, code) pairs dedupes that server-side. The whole
    # aggregation stays in SQL — this sits on the unauthenticated /facets path, so streaming every
    # matching row into Python would hand out CPU/RAM per request on the free tier.
    notifying = select(
        Recall.source.label("src"),
        Recall.recall_number.label("num"),
        Recall.notifying_country.label("code"),
    ).where(Recall.notifying_country.is_not(None), *conditions)
    distribution = select(
        Recall.source.label("src"),
        Recall.recall_number.label("num"),
        func.jsonb_array_elements_text(Recall.distribution_countries).label("code"),
    ).where(func.jsonb_typeof(Recall.distribution_countries) == "array", *conditions)
    pairs = notifying.union(distribution).subquery()
    count = func.count()
    stmt = select(pairs.c.code, count).group_by(pairs.c.code).order_by(count.desc(), pairs.c.code)
    return [LabelCount(label=code, count=n) for code, n in session.execute(stmt)]


def get_facets(
    session: Session,
    *,
    country: str | None = None,
    source: str | None = None,
    category: str | None = None,
    classification: str | None = None,
    state: str | None = None,
    affected_country: str | None = None,
    company: str | None = None,
    entity: str | None = None,
    severity: str | None = None,
    topic: str | None = None,
    event: str | None = None,
    since: date | None = None,
    until: date | None = None,
    search: str | None = None,
) -> RecallFacets:
    """Per-facet option counts for the current filter set.

    Each facet counts recalls grouped by its own column under every active filter *except* that
    facet's own selection — the faceted-search rule, so a chosen value never zeroes out its
    siblings and you can always switch within a facet. Mirrors the `compute_stats` breakdowns but
    filtered, and computed live: the counts change with every filter, so there's nothing to cache.
    """
    search = search.strip() if search else None
    base: dict[str, Any] = {
        "country": country,
        "source": source,
        "category": category,
        "classification": classification,
        "state": state,
        "affected_country": affected_country,
        "company": company,
        "entity": entity,
        "severity": severity,
        "topic": topic,
        "event": event,
        "since": since,
        "until": until,
        "search": search,
    }
    # Probe once against the full filter set, then carry the verdict in `base` so every per-facet
    # spread below scopes search identically to the list the facets sit next to.
    base["search_substring"] = _needs_substring_search(session, base)

    def conditions_except(own: str) -> list[Any]:
        # Every filter except this facet's own — that's what keeps each option's count honest.
        others: dict[str, Any] = {**base, own: None}
        return _recall_conditions(**others)

    def counts(column: Any, own: str, *, not_null: bool = False) -> list[LabelCount]:
        stmt = select(column, func.count())
        if not_null:
            stmt = stmt.where(column.is_not(None))
        for condition in conditions_except(own):
            stmt = stmt.where(condition)
        rows = session.execute(stmt.group_by(column).order_by(func.count().desc(), column)).all()
        return [LabelCount(label=value, count=count) for value, count in rows]

    # State is an array column: unnest so a multi-state recall counts toward each state it touches.
    states_elem = func.jsonb_array_elements_text(Recall.states).table_valued(
        "value", joins_implicitly=True
    )
    state_stmt = (
        select(states_elem.c.value, func.count())
        .select_from(Recall, states_elem)
        .where(func.jsonb_typeof(Recall.states) == "array")
    )
    for condition in conditions_except("state"):
        state_stmt = state_stmt.where(condition)
    state_rows = session.execute(
        state_stmt.group_by(states_elem.c.value).order_by(func.count().desc(), states_elem.c.value)
    ).all()

    # Top firms under the other filters (capped); company is excluded from its own counts.
    company_stmt = select(Recall.company_name, func.count()).where(Recall.company_name.is_not(None))
    for condition in conditions_except("company"):
        company_stmt = company_stmt.where(condition)
    company_rows = session.execute(
        company_stmt.group_by(Recall.company_name)
        .order_by(func.count().desc(), Recall.company_name)
        .limit(_TOP_N)
    ).all()

    # Each (type, value) entity, counted per recall (multi-entity recalls count toward each), with
    # the entity filter excluded so its own leaderboard stays switchable.
    entity_elem = _entities_unnest()
    entity_type = entity_elem.c.value.op("->>")("type")
    entity_value = entity_elem.c.value.op("->>")("value")
    entity_stmt = (
        select(entity_type, entity_value, func.count())
        .select_from(Recall, entity_elem)
        .where(func.jsonb_typeof(Recall.entities) == "array")
    )
    for condition in conditions_except("entity"):
        entity_stmt = entity_stmt.where(condition)
    entity_rows = session.execute(
        entity_stmt.group_by(entity_type, entity_value).order_by(
            func.count().desc(), entity_type, entity_value
        )
    ).all()

    # Recalls per theme / per outbreak cluster, keyed by the surrogate id (as a string) — lets the
    # Themes + Outbreaks lists hide the ones with no match under the current filters. Own dimension
    # excluded, like every other facet.
    def id_counts(column: Any, own: str) -> dict[str, int]:
        stmt = select(column, func.count()).where(column.is_not(None))
        for condition in conditions_except(own):
            stmt = stmt.where(condition)
        return {str(key): count for key, count in session.execute(stmt.group_by(column)).all()}

    return RecallFacets(
        category=counts(Recall.category, "category"),
        classification=counts(Recall.classification, "classification", not_null=True),
        severity=counts(Recall.severity_label, "severity"),
        source=counts(Recall.source, "source"),
        state=[LabelCount(label=value, count=count) for value, count in state_rows],
        affected_country=_affected_country_counts(session, conditions_except("affected_country")),
        # company_name is nullable; the query already drops NULLs, this just tells the type checker.
        company=[
            LabelCount(label=name, count=count) for name, count in company_rows if name is not None
        ],
        entity=[
            EntityCount(type=etype, label=value, count=count) for etype, value, count in entity_rows
        ],
        topic_counts=id_counts(Recall.topic_id, "topic"),
        event_counts=id_counts(Recall.event_cluster_id, "event"),
    )


def _entities_unnest() -> TableValuedAlias:
    # Unnest the JSONB `entities` array-of-objects into one row per element, so a recall touching
    # several entities counts toward each. Caller reads object fields with `.c.value.op("->>")`.
    return func.jsonb_array_elements(Recall.entities).table_valued("value", joins_implicitly=True)


def compute_stats(session: Session, country: str | None = None) -> RecallStats:
    """Compute the full stats payload live from `recalls` — the expensive path.

    Runs ~8 aggregations + the anomaly scan over many series + the forecast. In production this is
    materialized per country (see `rebuild_stats`) and served by `get_stats` as a single row read;
    it is called directly only by the offline rebuild and as `get_stats`'s fallback.
    """

    def scoped(stmt):
        # US and UK are shown separately, so every aggregation is scoped to the chosen country.
        return stmt.where(Recall.country == country) if country else stmt

    # A secondary sort on the label breaks count ties so each leaderboard is ordered the same way
    # run-to-run — the materialized payload then equals a live recompute, and the `limit`ed
    # breakdowns below pick a deterministic top-N instead of an arbitrary one among tied rows.
    by_category = session.execute(
        scoped(
            select(Recall.category, func.count())
            .group_by(Recall.category)
            .order_by(func.count().desc(), Recall.category)
        )
    ).all()

    month = func.to_char(Recall.report_date, "YYYY-MM")
    by_month = session.execute(
        scoped(
            select(month.label("month"), func.count())
            .where(Recall.report_date.is_not(None))
            .group_by(month)
            .order_by(month)
        )
    ).all()

    by_classification = session.execute(
        scoped(
            select(Recall.classification, func.count())
            .where(Recall.classification.is_not(None))
            .group_by(Recall.classification)
            .order_by(Recall.classification)
        )
    ).all()
    # Counts per severity band, ordered worst-first in Python (the label is text, not ordinal).
    by_severity = sorted(
        session.execute(
            scoped(select(Recall.severity_label, func.count()).group_by(Recall.severity_label))
        ).all(),
        key=lambda row: _SEVERITY_RANK.get(row[0], len(_SEVERITY_RANK)),
    )
    # Count each affected state by unnesting the `states` array, so a multi-state FSIS recall
    # counts toward every state it touches. Bounded set (~50) — the leaderboard slices it.
    states_elem = func.jsonb_array_elements_text(Recall.states).table_valued(
        "value", joins_implicitly=True
    )
    by_state = session.execute(
        scoped(
            select(states_elem.c.value, func.count())
            .select_from(Recall, states_elem)
            .where(func.jsonb_typeof(Recall.states) == "array")
            .group_by(states_elem.c.value)
            .order_by(func.count().desc(), states_elem.c.value)
        )
    ).all()
    by_company = session.execute(
        scoped(
            select(Recall.company_name, func.count())
            .where(Recall.company_name.is_not(None))
            .group_by(Recall.company_name)
            .order_by(func.count().desc(), Recall.company_name)
            .limit(_TOP_N)
        )
    ).all()
    # The EU analog of by_state — countries a recall affects (notifying ∪ distribution). Empty for
    # every non-EU scope, since only RASFF rows carry the columns.
    by_affected_country = _affected_country_counts(
        session, [Recall.country == country] if country else []
    )
    by_source = session.execute(
        scoped(
            select(Recall.source, func.count())
            .group_by(Recall.source)
            .order_by(func.count().desc(), Recall.source)
        )
    ).all()
    # Count each (type, value), so a recall touching several allergens counts toward each.
    entity_elem = _entities_unnest()
    entity_type = entity_elem.c.value.op("->>")("type")
    entity_value = entity_elem.c.value.op("->>")("value")
    by_entity = session.execute(
        scoped(
            select(entity_type, entity_value, func.count())
            .select_from(Recall, entity_elem)
            .where(func.jsonb_typeof(Recall.entities) == "array")
            .group_by(entity_type, entity_value)
            .order_by(func.count().desc(), entity_type, entity_value)
        )
    ).all()

    # Anomaly scan: robust z-score over the monthly series for overall volume, each category, and
    # the busiest entities. Cheap on ~29k rows; the highest-|z| flags surface as trend callouts.
    calendar = _continuous_months([m for m, _ in by_month])
    anomalies: list[Anomaly] = []
    forecast: list[ForecastPoint] = []
    if calendar:
        candidates: list[Anomaly] = []

        def _add(scope: AnomalyScope, label: str, counts: list[tuple[str, int]]) -> None:
            found = _scope_anomaly(scope, label, counts)
            if found is not None:
                candidates.append(found)

        overall_counts = {m: c for m, c in by_month}
        overall_series = [(m, overall_counts.get(m, 0)) for m in calendar]
        # Project overall volume forward from the same gap-filled series the anomaly scan reads.
        forecast = [
            ForecastPoint(
                month=point["month"],
                predicted=point["predicted"],
                lower=point["lower"],
                upper=point["upper"],
            )
            for point in forecast_series(overall_series)
        ]
        _add(AnomalyScope.overall, "All recalls", overall_series)

        cat_rows = session.execute(
            scoped(
                select(Recall.category, month.label("month"), func.count())
                .where(Recall.report_date.is_not(None))
                .group_by(Recall.category, month)
            )
        ).all()
        cat_counts: dict[tuple[str, str], int] = {}
        categories: set[str] = set()
        for category, month_label, count in cat_rows:
            cat_counts[(category, month_label)] = count
            categories.add(category)
        for category in categories:
            _add(
                AnomalyScope.category,
                category,
                [(m, cat_counts.get((category, m), 0)) for m in calendar],
            )

        ent_elem = _entities_unnest()
        ent_value = ent_elem.c.value.op("->>")("value")
        ent_rows = session.execute(
            scoped(
                select(ent_value, month.label("month"), func.count())
                .select_from(Recall, ent_elem)
                .where(func.jsonb_typeof(Recall.entities) == "array")
                .where(Recall.report_date.is_not(None))
                .group_by(ent_value, month)
            )
        ).all()
        ent_counts: dict[tuple[str, str], int] = {}
        ent_total: dict[str, int] = {}
        for value, month_label, count in ent_rows:
            ent_counts[(value, month_label)] = count
            ent_total[value] = ent_total.get(value, 0) + count
        for value in sorted(ent_total, key=lambda v: ent_total[v], reverse=True)[
            :_ANOMALY_TOP_ENTITIES
        ]:
            _add(AnomalyScope.entity, value, [(m, ent_counts.get((value, m), 0)) for m in calendar])

        recent_months = set(calendar[-_ANOMALY_RECENT_MONTHS:])
        anomalies = _surface_anomalies(candidates, recent_months, _ANOMALY_LIMIT)

    total = session.scalar(scoped(select(func.count()).select_from(Recall))) or 0

    ingest_stmt = select(IngestRun.finished_at).where(IngestRun.status == "ok")
    if country:
        ingest_stmt = ingest_stmt.where(IngestRun.source.in_(_COUNTRY_SOURCES.get(country, ())))
    last_ingest_at = session.scalar(ingest_stmt.order_by(IngestRun.finished_at.desc()).limit(1))

    return RecallStats(
        total=total,
        by_category=[
            CategoryCount(category=category, count=count) for category, count in by_category
        ],
        by_month=[MonthCount(month=month_label, count=count) for month_label, count in by_month],
        by_classification=[
            LabelCount(label=label, count=count) for label, count in by_classification
        ],
        by_severity=[LabelCount(label=label, count=count) for label, count in by_severity],
        by_state=[LabelCount(label=label, count=count) for label, count in by_state],
        by_affected_country=by_affected_country,
        by_company=[LabelCount(label=label, count=count) for label, count in by_company],
        by_source=[LabelCount(label=label, count=count) for label, count in by_source],
        by_entity=[
            EntityCount(type=etype, label=label, count=count) for etype, label, count in by_entity
        ],
        anomalies=anomalies,
        forecast=forecast,
        last_ingest_at=last_ingest_at,
    )


def get_stats(session: Session, country: str | None = None) -> RecallStats:
    """Return the stats payload, served from the materialized `recall_stats` row when present.

    `rebuild_stats` precomputes a row per dashboard country after each ingest, so the request path
    reads one row instead of recomputing everything `compute_stats` does. Falls back to a live
    `compute_stats` for the country=None ("all") view — which the dashboard never requests, so it
    isn't materialized — and for any country whose row hasn't been built yet (e.g. a freshly
    migrated DB). A missing row therefore degrades to slow, never to an error.
    """
    if country is not None:
        row = session.get(RecallStatsCache, country)
        if row is not None:
            return RecallStats.model_validate(row.payload)
    return compute_stats(session, country)


def rebuild_stats(session: Session) -> dict[str, int]:
    """Materialize the stats payload for each dashboard country into `recall_stats`.

    Compute every payload first, then delete + insert in one transaction, so a failure mid-compute
    never touches the stored rows — the old cache survives untouched and `get_stats` keeps serving
    it. The payload is stored as `model_dump(mode="json")` so datetimes (last_ingest_at) serialize
    into JSONB; `get_stats` reverses it with `model_validate` (CamelModel has populate_by_name, so
    snake-case round-trips).
    """
    # The database's clock, not the app's: build_stats.status compares this to Recall.updated_at,
    # which the server stamps with now(). Mixing clocks let a few ms of app/DB skew hide a change
    # made just after a build. now() is this transaction's start, so any drift errs toward
    # "stale" (an extra rebuild), never toward a missed one.
    now = session.execute(select(func.now())).scalar_one()
    countries = list(_COUNTRY_SOURCES)  # dashboard's per-country scopes: us, uk, za, ca, eu
    payloads = {
        country: compute_stats(session, country).model_dump(mode="json") for country in countries
    }
    session.execute(delete(RecallStatsCache))
    for country in countries:
        session.add(RecallStatsCache(country=country, payload=payloads[country], computed_at=now))
    session.commit()
    return {"countries": len(countries)}


def get_trend(
    session: Session,
    country: str | None = None,
    group: str = "total",
    *,
    category: str | None = None,
    classification: str | None = None,
    state: str | None = None,
    affected_country: str | None = None,
    company: str | None = None,
    source: str | None = None,
    entity: str | None = None,
    min_severity: float | None = None,
    severity: str | None = None,
    topic: str | None = None,
    event: str | None = None,
    since: date | None = None,
    until: date | None = None,
    search: str | None = None,
) -> TrendResult:
    # Monthly counts, optionally split by category / source / severity / classification, scoped by
    # the same filters as the recall list — so the chart and the list always describe the same set
    # (including the same search probe, via _needs_substring_search).
    filters: dict[str, Any] = {
        "country": country,
        "category": category,
        "classification": classification,
        "state": state,
        "affected_country": affected_country,
        "company": company,
        "source": source,
        "entity": entity,
        "min_severity": min_severity,
        "severity": severity,
        "topic": topic,
        "event": event,
        "since": since,
        "until": until,
        "search": search.strip() if search else None,
    }
    where = [
        Recall.report_date.is_not(None),
        *_recall_conditions(**filters, search_substring=_needs_substring_search(session, filters)),
    ]
    month = func.to_char(Recall.report_date, "YYYY-MM")
    dimension = {
        TrendGroup.category.value: Recall.category,
        TrendGroup.source.value: Recall.source,
        TrendGroup.severity.value: Recall.severity_label,
        # classification is nullable — label the unset rows so they form their own segment.
        TrendGroup.classification.value: func.coalesce(Recall.classification, "Unclassified"),
    }.get(group)
    if dimension is not None:
        rows = session.execute(
            select(month.label("month"), dimension, func.count())
            .where(*where)
            .group_by(month, dimension)
            .order_by(month)
        ).all()
        buckets = [TrendBucket(month=m, group=key, count=count) for m, key, count in rows]
    else:
        totals = session.execute(
            select(month.label("month"), func.count()).where(*where).group_by(month).order_by(month)
        ).all()
        buckets = [TrendBucket(month=m, group="total", count=count) for m, count in totals]

    return TrendResult(group=TrendGroup(group), buckets=buckets)


def get_topics(session: Session, country: str | None = None) -> list[TopicOut]:
    # The materialised embedding-cluster themes for a country, largest first; empty ones hidden.
    stmt = select(RecallTopic).where(RecallTopic.size > 0)
    if country:
        stmt = stmt.where(RecallTopic.country == country)
    rows = session.scalars(stmt.order_by(RecallTopic.size.desc())).all()
    return [
        TopicOut(id=row.id, slug=row.slug, label=row.label, top_terms=row.top_terms, size=row.size)
        for row in rows
    ]


def get_events(
    session: Session, country: str | None = None, *, outbreaks_only: bool = False
) -> list[EventOut]:
    # Materialised event/outbreak clusters for a country, outbreaks first then by recall count, so
    # the dashboard headlines the high-signal incidents.
    stmt = select(RecallEvent)
    if country:
        stmt = stmt.where(RecallEvent.country == country)
    if outbreaks_only:
        stmt = stmt.where(RecallEvent.is_outbreak.is_(True))
    rows = session.scalars(
        stmt.order_by(RecallEvent.is_outbreak.desc(), RecallEvent.recall_count.desc())
    ).all()
    return [
        EventOut(
            id=row.id,
            slug=row.slug,
            label=row.label,
            is_outbreak=row.is_outbreak,
            dominant_entity=row.dominant_entity,
            recall_count=row.recall_count,
            company_count=row.company_count,
            state_count=row.state_count,
            first_date=row.first_date,
            last_date=row.last_date,
            severity_max=row.severity_max,
        )
        for row in rows
    ]


def get_recall(session: Session, source: str, recall_number: str) -> RecallOut | None:
    # One recall by its composite PK (source, recall_number) — backs the recall detail page.
    recall = session.get(Recall, (source, recall_number))
    return RecallOut.model_validate(recall) if recall is not None else None


def get_similar(
    session: Session, source: str, recall_number: str, limit: int = 6
) -> list[SimilarRecall]:
    # Precomputed nearest neighbours for one recall, rank-ordered, hydrated to full recalls. The
    # stored set is already capped per recall, so fetch them all (not just `limit`) and trim after
    # dropping deleted ones — limiting the query first could return fewer than `limit` valid rows
    # when a top-ranked neighbour's recall was removed since the build.
    neighbors = session.scalars(
        select(RecallNeighbor)
        .where(RecallNeighbor.source == source, RecallNeighbor.recall_number == recall_number)
        .order_by(RecallNeighbor.rank)
    ).all()
    if not neighbors:
        return []
    # Hydrate every neighbour in one round-trip keyed by the composite PK, then re-attach in rank
    # order. A neighbour can be missing if its recall was deleted since the build — skip those.
    keys = [(n.neighbor_source, n.neighbor_number) for n in neighbors]
    by_key = {
        (recall.source, recall.recall_number): recall
        for recall in session.scalars(
            select(Recall).where(tuple_(Recall.source, Recall.recall_number).in_(keys))
        )
    }
    out: list[SimilarRecall] = []
    for neighbor in neighbors:
        recall = by_key.get((neighbor.neighbor_source, neighbor.neighbor_number))
        if recall is not None:
            out.append(
                SimilarRecall(similarity=neighbor.score, recall=RecallOut.model_validate(recall))
            )
        if len(out) == limit:
            break
    return out


def search_companies(
    session: Session,
    *,
    q: str = "",
    limit: int = 30,
    country: str | None = None,
    source: str | None = None,
    category: str | None = None,
    classification: str | None = None,
    state: str | None = None,
    affected_country: str | None = None,
    entity: str | None = None,
    severity: str | None = None,
    topic: str | None = None,
    event: str | None = None,
    since: date | None = None,
    until: date | None = None,
    search: str | None = None,
) -> list[LabelCount]:
    # Company names matching `q` (case-insensitive substring), each with its recall count under
    # every *other* active filter — company is a facet too, so its own selection is excluded.
    # Ranked by count so the busiest matches lead; the type-ahead reaches any of the thousands of
    # firms, not just the top handful in the stats breakdown.
    stmt = select(Recall.company_name, func.count()).where(Recall.company_name.is_not(None))
    filters: dict[str, Any] = {
        "country": country,
        "source": source,
        "category": category,
        "classification": classification,
        "state": state,
        "affected_country": affected_country,
        "company": None,
        "entity": entity,
        "severity": severity,
        "topic": topic,
        "event": event,
        "since": since,
        "until": until,
        "search": search.strip() if search else None,
    }
    for condition in _recall_conditions(
        **filters, search_substring=_needs_substring_search(session, filters)
    ):
        stmt = stmt.where(condition)
    term = q.strip()
    if term:
        stmt = stmt.where(Recall.company_name.ilike(f"%{term}%"))
    rows = session.execute(
        stmt.group_by(Recall.company_name)
        .order_by(func.count().desc(), Recall.company_name)
        .limit(limit)
    ).all()
    return [LabelCount(label=name, count=count) for name, count in rows if name is not None]


def _run_ingest_job(
    session: Session,
    *,
    source: str,
    fetch: Callable[[], list[Any]],
    normalize: Callable[[Any], NormalizedRecall],
) -> IngestResult:
    run = IngestRun(source=source, status="running")
    session.add(run)
    session.commit()
    try:
        records = fetch()
        rows = _dedupe(normalize(record) for record in records)
        # New = rows whose (source, recall_number) isn't already stored. The upsert touches new and
        # re-seen rows alike, so upserted_count alone is almost always just the fetched total. Look
        # up only this batch's own composite keys, not the whole source, and compare on the full
        # (source, recall_number) so the count holds for a mixed-source job too. Chunk the lookup
        # like the upsert below: a single row-wise IN over a full-history backfill's ~26k keys
        # expands to a deeply nested OR tree that overflows Postgres' max_stack_depth.
        keys = [(row["source"], row["recall_number"]) for row in rows]
        existing: set[tuple[str, str]] = set()
        for start in range(0, len(keys), _UPSERT_CHUNK):
            chunk = keys[start : start + _UPSERT_CHUNK]
            existing.update(
                (src, num)
                for src, num in session.execute(
                    select(Recall.source, Recall.recall_number).where(
                        tuple_(Recall.source, Recall.recall_number).in_(chunk)
                    )
                )
            )
        new_count = sum(1 for row in rows if (row["source"], row["recall_number"]) not in existing)
        _upsert_recalls(session, rows)
        run.finished_at = datetime.now(UTC)
        run.fetched_count = len(records)
        run.upserted_count = len(rows)
        run.status = "ok"
        session.commit()
        return IngestResult(status="ok", fetched=len(records), new=new_count, upserted=len(rows))
    except Exception as exc:
        session.rollback()
        run.status = "error"
        run.finished_at = datetime.now(UTC)
        run.error_text = str(exc)[:2000]
        session.add(run)
        session.commit()
        raise


def run_fda_ingest(session: Session, limit: int = 1000) -> IngestResult:
    return _run_ingest_job(
        session,
        source="openfda_food",
        fetch=lambda: fetch_enforcement(limit),
        normalize=normalize_recall,
    )


def run_fsis_ingest(session: Session) -> IngestResult:
    return _run_ingest_job(session, source="usda_fsis", fetch=fetch_fsis, normalize=normalize_fsis)


def run_uk_ingest(session: Session) -> IngestResult:
    return _run_ingest_job(session, source="uk_fsa", fetch=fetch_fsa, normalize=normalize_fsa)


def run_ncc_ingest(session: Session) -> IngestResult:
    return _run_ingest_job(session, source="ncc_za", fetch=fetch_ncc, normalize=normalize_ncc)


def run_seed_ingest(session: Session) -> IngestResult:
    # Curated SA recalls NCC doesn't carry (Woolworths/Shoprite/NRCS) — see seed_za.py.
    return _run_ingest_job(session, source="seed_za", fetch=fetch_seed, normalize=normalize_seed)


def run_cfia_ingest(session: Session) -> IngestResult:
    # Canada — CFIA food recalls from Health Canada's open-data export (see cfia_ca.py).
    return _run_ingest_job(session, source="cfia_food", fetch=fetch_cfia, normalize=normalize_cfia)


def _catch_up_days(session: Session, source: str, days: int) -> int:
    # A rolling window loses whatever ages out of it while the feed is down (RASFF was dark for
    # eight weeks against a 14-day window). Reach back `days` before the last good run instead,
    # capped so one recovery run stays small enough for the API host.
    last_ok = session.scalar(
        select(func.max(IngestRun.finished_at)).where(
            IngestRun.source == source, IngestRun.status == "ok"
        )
    )
    if last_ok is None:
        return days
    return min(max(days, (datetime.now(UTC) - last_ok).days + days), _MAX_CATCH_UP_DAYS)


def run_rasff_ingest(session: Session, days: int | None = 14, enrich: bool = True) -> IngestResult:
    # EU — RASFF food/feed alerts from the official DG SANTE data-lake API, over a rolling `days`
    # window (None = the full 2020+ history, for the one-off seed), with a best-effort
    # national-URL/action enrichment pass (see rasff_eu.py). The daily window is small, so we
    # enrich every row each run rather than track per-row enrichment state — it keeps a
    # previously-found national URL fresh and self-heals after a transient SPA outage. The history
    # seed passes enrich=False (scripts/backfill_rasff_enrichment.py does that pass separately, so a
    # ~31k-row backfill isn't blocked on ~31k SPA calls in one shot).
    if days is not None:
        days = _catch_up_days(session, "rasff_eu", days)
    return _run_ingest_job(
        session,
        source="rasff_eu",
        fetch=lambda: fetch_rasff(days=days, enrich=enrich),
        normalize=normalize_rasff,
    )


def _rasff_enrichment_stmt() -> Select[Recall]:
    # The scripts/backfill_rasff_enrichment.py work-list: RASFF recalls still on the RASFF Window
    # fallback URL (or with none), i.e. not yet upgraded to a national-authority link. Filters on
    # Recall.source == the RecallSource enum value the normalizer writes ("rasff") — NOT the
    # ingest-job id "rasff_eu" (that lives only in IngestRun.source / _COUNTRY_SOURCES). A backfill
    # that mixed the two matched zero rows. `raw` is deferred so the full-history load stays light.
    return (
        select(Recall)
        .options(defer(Recall.raw))
        .where(
            Recall.source == RecallSource.rasff.value,
            Recall.event_id.is_not(None),
            or_(
                Recall.source_url.is_(None),
                Recall.source_url.contains(RASFF_WINDOW_HOST),
            ),
        )
        .order_by(Recall.recall_number)
    )


def rasff_recalls_needing_enrichment(session: Session) -> list[Recall]:
    """RASFF recalls still lacking a national-authority link (the enrichment backfill work-list)."""
    return list(session.scalars(_rasff_enrichment_stmt()))
