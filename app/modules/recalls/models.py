from datetime import date, datetime

from sqlalchemy import (
    Boolean,
    Computed,
    Date,
    DateTime,
    Float,
    Index,
    Integer,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, TSVECTOR
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base
from app.modules.recalls.entities import Entity

# The raw searchable text — product/reason/company concatenated. Shared base for both the
# full-text tsvector and the trigram substring column below; kept identical to the migration.
_SEARCH_TEXT_EXPR = (
    "coalesce(product_description, '') || ' ' || "
    "coalesce(reason_text, '') || ' ' || "
    "coalesce(company_name, '')"
)
# Searchable text for full-text search — kept identical to the migration's generated column.
_SEARCH_EXPR = f"to_tsvector('english', {_SEARCH_TEXT_EXPR})"
# Lowercased copy for trigram (pg_trgm) substring/ILIKE search — catches partial UPCs, codes, and
# word fragments that tsvector's whole-lexeme matching misses. Matches migration ...add_recall_trgm.
_SEARCH_TEXT_LOWER_EXPR = f"lower({_SEARCH_TEXT_EXPR})"


class Recall(Base):
    __tablename__ = "recalls"
    # GIN indexes for the entity filter (jsonb @>) and full-text search. Declared here (not only in
    # their migrations) so autogenerate sees them and never proposes dropping them.
    __table_args__ = (
        Index("ix_recalls_entities", "entities", postgresql_using="gin"),
        Index("ix_recalls_search", "search_vector", postgresql_using="gin"),
    )

    source: Mapped[str] = mapped_column(Text, primary_key=True, server_default="fda")
    country: Mapped[str] = mapped_column(Text, server_default="us", index=True)
    recall_number: Mapped[str] = mapped_column(Text, primary_key=True)
    source_url: Mapped[str | None] = mapped_column(Text)
    event_id: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str | None] = mapped_column(Text)
    classification: Mapped[str | None] = mapped_column(Text)
    product_description: Mapped[str] = mapped_column(Text)
    reason_text: Mapped[str] = mapped_column(Text)
    company_name: Mapped[str | None] = mapped_column(Text)
    state: Mapped[str | None] = mapped_column(Text)
    # Affected-state codes for the map / state filter. FDA = [recalling-firm state]; FSIS = the
    # (often multiple) distribution states. `state` keeps the single display value.
    # none_as_null so a Python None is stored as SQL NULL, not a JSON 'null' scalar (which would
    # break jsonb_array_elements_text in the by-state aggregation).
    states: Mapped[list[str] | None] = mapped_column(JSONB(none_as_null=True))
    # EU/RASFF geography (NULL for every other source). RASFF is ingested as one EU-wide country,
    # so the member-state detail rides in these: the notifying member state (ISO alpha-2), and the
    # origin / distribution country code lists — distribution_countries is the EU analog of
    # `states` for the map. Same none_as_null contract as `states` (see above).
    notifying_country: Mapped[str | None] = mapped_column(Text)
    origin_countries: Mapped[list[str] | None] = mapped_column(JSONB(none_as_null=True))
    distribution_countries: Mapped[list[str] | None] = mapped_column(JSONB(none_as_null=True))
    distribution_pattern: Mapped[str | None] = mapped_column(Text)
    recall_initiation_date: Mapped[date | None] = mapped_column(Date)
    # Indexed: report_date backs the default ordering + `since` filter + monthly stats; category
    # backs the category filter + per-category stats. See migration ...add_recall_indexes.
    report_date: Mapped[date | None] = mapped_column(Date, index=True)
    category: Mapped[str] = mapped_column(Text, index=True)
    category_confidence: Mapped[float] = mapped_column(Float)
    # Composite 0–100 severity (severity.py) + its band. Indexed: severity_score backs the
    # `sort=severity` ordering and the `minSeverity` filter. New rows get both at ingest; the
    # server defaults only seed pre-existing rows until scripts/backfill_severity.py runs.
    severity_score: Mapped[float] = mapped_column(Float, index=True, server_default=text("0"))
    severity_label: Mapped[str] = mapped_column(Text, server_default=text("'low'"))
    # Embedding-cluster theme assigned by scripts/build_analytics.py (recall_topics.id). Indexed
    # for the `topic` filter. NULL until the analytics build runs (and for rows with no usable
    # text or too far from every theme centroid).
    topic_id: Mapped[int | None] = mapped_column(Integer, index=True)
    # Event cluster from build_events.py (recall_events.id) — the incident this recall belongs to.
    # Distinct from `event_id` (FDA's raw field). Indexed for the `event` filter; NULL until the
    # events build runs and for recalls that join no multi-recall cluster.
    event_cluster_id: Mapped[int | None] = mapped_column(Integer, index=True)
    # Cross-country class prediction from scripts/build_predictions.py — a binary Class-I-vs-not
    # guess ("Class I" / "not Class I") for recalls from countries with no native class system
    # (UK, ZA, EU), with its confidence. NULL for US/CA (they carry a real `classification`) and
    # until the predictions build runs. Derived, so its write must not bump updated_at (like
    # topic_id).
    predicted_class: Mapped[str | None] = mapped_column(Text)
    predicted_class_confidence: Mapped[float | None] = mapped_column(Float)
    # Novelty from scripts/build_analytics.py — how unlike its nearest neighbours a recall is
    # (1 − mean top-k neighbour cosine, missing slots floored at 0), in embedding space. Indexed
    # for `sort=novelty`. An isolated recall scores as most novel; NULL only when the corpus is too
    # small to compare, and until the analytics build runs. Derived.
    novelty_score: Mapped[float | None] = mapped_column(Float, index=True)
    # Allergens / pathogens / hazards / contaminants extracted from reason_text (gazetteer match)
    # as [{type, value}]. GIN-indexed for the `@>` entity filter (the by-entity aggregation unnests,
    # so it can't use the index).
    entities: Mapped[list[Entity]] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    # Full-text search over product/reason/company — generated tsvector, GIN-indexed (deferred so
    # the list query doesn't load it). Expression matches migration ...add_recall_search.
    search_vector: Mapped[str | None] = mapped_column(
        TSVECTOR, Computed(_SEARCH_EXPR, persisted=True), deferred=True
    )
    # Lowercased searchable text for substring/ILIKE search — generated (deferred so the list
    # query doesn't load it). Expression matches the migration. Deliberately unindexed: its
    # pg_trgm GIN index outweighed the text it indexed ~6:1 on disk, so search probes the indexed
    # tsvector first and seq-scans this column only when full-text finds too little
    # (service._needs_substring_search).
    search_text: Mapped[str | None] = mapped_column(
        Text, Computed(_SEARCH_TEXT_LOWER_EXPR, persisted=True), deferred=True
    )
    raw: Mapped[dict] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    # onupdate bumps this on every write (ingest upsert, reclassify, the severity/entity backfills),
    # so it's a reliable "the corpus changed" signal scripts/build_stats.py uses to decide when the
    # materialized stats are stale. (onupdate is applied at flush, not DDL, so no migration.)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class IngestRun(Base):
    __tablename__ = "ingest_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    source: Mapped[str] = mapped_column(Text)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    fetched_count: Mapped[int] = mapped_column(Integer, default=0)
    upserted_count: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(Text)
    error_text: Mapped[str | None] = mapped_column(Text)


# Derived analytics, materialized offline by scripts/build_analytics.py from the shared text
# embeddings. Served as cheap indexed reads — no model is ever loaded at request time.
class RecallTopic(Base):
    __tablename__ = "recall_topics"

    # Surrogate id assigned by the rebuild across every country's topic set, so recalls.topic_id
    # stays a single int. `country` scopes the theme list — themes are computed per country.
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    country: Mapped[str] = mapped_column(Text, index=True, server_default="us")
    # Stable, human-readable key derived from the terms (e.g. "listeria-deli-meat"), unique within a
    # country. The API filters by this instead of `id` so a bookmarked theme survives a rebuild.
    slug: Mapped[str] = mapped_column(Text, index=True, server_default="")
    label: Mapped[str] = mapped_column(Text)
    top_terms: Mapped[list[str]] = mapped_column(JSONB)
    size: Mapped[int] = mapped_column(Integer)


class RecallNeighbor(Base):
    __tablename__ = "recall_neighbors"

    # The recall whose neighbors these are (FK-ish to recalls' composite PK), its rank-ordered
    # nearest neighbors by cosine similarity in embedding space. Top-K rows per recall.
    source: Mapped[str] = mapped_column(Text, primary_key=True)
    recall_number: Mapped[str] = mapped_column(Text, primary_key=True)
    rank: Mapped[int] = mapped_column(Integer, primary_key=True)
    neighbor_source: Mapped[str] = mapped_column(Text)
    neighbor_number: Mapped[str] = mapped_column(Text)
    score: Mapped[float] = mapped_column(Float)


# Recall clusters ("events"/"outbreaks"), materialized offline by scripts/build_events.py from the
# similarity graph (recall_neighbors) + shared pathogens within a time window. Cheap indexed reads.
class RecallEvent(Base):
    __tablename__ = "recall_events"

    # Surrogate id assigned across every country's clusters, so recalls.event_cluster_id stays one
    # int. `country` scopes the list — clustering runs per country.
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    country: Mapped[str] = mapped_column(Text, index=True, server_default="us")
    # Stable, readable per-country key (e.g. "listeria-2026-03") — the API filters by it so a
    # bookmarked outbreak survives a rebuild, like recall_topics.slug.
    slug: Mapped[str] = mapped_column(Text, index=True, server_default="")
    label: Mapped[str] = mapped_column(Text)
    # The high-signal subset (multi-recall, pathogen-driven, cross-company/time-concentrated); other
    # clusters are plain events (e.g. one firm's multi-product cascade).
    is_outbreak: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    dominant_entity: Mapped[str | None] = mapped_column(Text)
    recall_count: Mapped[int] = mapped_column(Integer)
    company_count: Mapped[int] = mapped_column(Integer)
    state_count: Mapped[int] = mapped_column(Integer)
    first_date: Mapped[date | None] = mapped_column(Date)
    last_date: Mapped[date | None] = mapped_column(Date)
    severity_max: Mapped[float] = mapped_column(Float, server_default=text("0"))


class RecallAnalyticsBuild(Base):
    __tablename__ = "recall_analytics_builds"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    built_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


# Operator-watch state, not recall data: every NRCS statement scripts/check_nrcs.py has already
# seen (and, past a source's first run, emailed the operator about). The NRCS publishes SA recall
# statements only on its own site, which no feed covers, so the watcher polls its API and notifies;
# a human decides what joins the curated seed list (seed_za.py). Insert-only — the unique
# constraint is the dedupe, in at table creation per CLAUDE.md.
class NrcsWatchItem(Base):
    __tablename__ = "nrcs_watch_items"
    __table_args__ = (
        UniqueConstraint("source", "item_key", name="uq_nrcs_watch_items_source_key"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    # Which NRCS container the item came from ("wp_posts" / "wp_media"; older
    # rows say "news" / "media_release", from the site's SharePoint days) — item ids
    # are only unique within a container, hence the composite uniqueness with item_key.
    source: Mapped[str] = mapped_column(Text, nullable=False)
    item_key: Mapped[str] = mapped_column(Text, nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    release_date: Mapped[date | None] = mapped_column(Date)
    url: Mapped[str | None] = mapped_column(Text)
    first_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


# The whole /recalls/stats payload, materialized per country by scripts/build_stats.py after each
# ingest. get_stats reads this row instead of recomputing ~8 aggregations + the anomaly scan + the
# forecast on every request; it falls back to a live compute when a row is absent (see service.py).
class RecallStatsCache(Base):
    __tablename__ = "recall_stats"

    # One row per scope ("us" / "uk") — the country values the dashboard requests. The serialized
    # RecallStats lives in `payload`; `computed_at` lets a build decide whether it's stale.
    country: Mapped[str] = mapped_column(Text, primary_key=True)
    payload: Mapped[dict] = mapped_column(JSONB)
    computed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
