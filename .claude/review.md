# Review rules for brentbutkow.me-backend

What the global `cr` skill checks here on top of its own list. How a review runs is in that skill, not
here.

- **Base branch**: `main`
- **Checks**, the ones CI runs, all four every time and again after fixes. mypy is the one most often
  skipped, and has twice found errors only at commit time:
  - `.venv/bin/ruff check .`
  - `.venv/bin/ruff format --check .`
  - `.venv/bin/mypy app scripts`
  - `.venv/bin/pytest -q`
  - `.venv/bin/alembic heads` as well when `alembic/` or a `models.py` changed. It must print exactly
    one head: two means a migration with the wrong parent, which breaks `upgrade head`.
- **Groups**, when a review is split: a feature module in `app/modules/<name>/` with its tests, or a
  feed with its ingest and backfill scripts and fixtures.
- **Hub files**, read last: `app/main.py`, `app/db.py`, `app/config.py`, `app/auth.py`
- **Report**: a 🔒 Security section comes first, always, and says so when nothing was found. A security
  hole, a missing migration, a missing test, or an unguarded mutating endpoint is critical.

Every feed and dispatch bug this repo has shipped reached production and needed a backfill or an
incident fix (#16, #19, #27, #28 in [CLAUDE.md](../CLAUDE.md)). Look for how the change fails.

## Reading

- Read a migration and its model side by side: their types and constraints must match.
- Fixtures are real feed records, copied verbatim. One that is not is a finding: #26's invented
  fixture hid a real bug.
- Before calling something safe, read the mechanism. A `Cache-Control` header is not a server-side
  cache, and a narrow `except` does not isolate a batch from one bad record.

## Security, first (name the exploit or impact)

- **Secrets & config**: no hardcoded tokens, passwords, DB URLs, or API keys in committed code — all
  via `app/config.py` env settings. `.env` must never be committed (only `.env.example`, placeholders).
  A new required setting must also land in `.env.example` + the README deploy notes.
- **Authn / authz**: every mutating or sensitive route (POST/PUT/PATCH/DELETE, ingest, anything
  admin-like) must carry the right guard — `Depends(require_bearer)` for internal/ingest,
  `require_admin` for admin routes (both in `app/auth.py`). Flag any state-changing endpoint
  reachable unauthenticated, and any admin-shaped endpoint carrying only the weaker guard. Token
  comparison stays constant-time (`hmac.compare_digest`) — never `==`.
- **SQL injection**: all DB access through the SQLAlchemy expression API (parameterized). Flag raw SQL
  built with f-strings / `.format` / concatenation into `text()` or `.execute()`. `text()` must use
  bound params (`:name`), never interpolated input.
- **Input validation**: every request body / query / path param is typed and validated via
  Pydantic/FastAPI; pagination bounded (`limit` capped). Untrusted external data (openFDA, RASFF, any
  upstream) is parsed through a Pydantic model before use — never blind `dict` access or `cast`.
- **SSRF / outbound requests**: an httpx/requests call to a URL derived from user input is an SSRF hole.
  Outbound targets must be fixed or allowlisted (feed endpoints are constants) — flag any
  user-controlled host/URL. External-feed values interpolated into URLs get `urllib.parse.quote` per
  path segment — HTML-escaping does not neutralize `/ ? # @`.
- **Mass assignment**: dicts flowing into model construction / `insert().values(**data)` / `setattr`
  must contain only intended, validated fields — never spread raw client input into ORM columns.
- **CORS**: `allow_origins` restricted to known origins from config, not `"*"` — and **never** `"*"`
  together with `allow_credentials=True`.
- **Rate limiting & DoS**: public endpoints are rate-limited (`app/rate_limit.py`); a new public
  endpoint must declare/inherit a limit. Watch unbounded queries (missing `limit`), expensive work,
  or large bodies reachable unauthenticated.
- **Error handling / info leakage**: responses must not leak stack traces, SQL, secrets, or internal
  paths; caught exceptions are logged/stored server-side, not returned verbatim. Never persist raw
  `str(exc)` from HTTP clients — exception strings embed the request URL and whatever it carries.
  No debug/reload in prod.
- **Logging**: no secrets, tokens, full DB URLs, or PII in logs.
- **Transport / DB**: DB connections keep TLS where the provider requires it (e.g. Neon `sslmode=require`).
- **Dependencies**: new/bumped packages in `pyproject.toml` — flag known-vulnerable versions or
  unmaintained/suspicious packages. The pinned sklearn stack (`constraints.in`) must move together
  with a model retrain, never alone.

## Bugs

- **Trace the data flow end-to-end.** For a feed change: raw feed record → parser → `normalize.py`
  helpers → normalized dataclass → upsert in `service.py` → API schema → digest email line. At each
  hop ask: what if this field is `None` / missing / empty string / HTML-encoded / a different date
  format / not UTC? A fix applied at one hop with the same flaw at the next hop is the classic
  shape of this repo's shipped bugs.
- **Walk a real fixture record through the changed code.** Take an actual record from the feed's
  test fixtures and simulate the new logic on it line by line. Then do it again with the record's
  optional fields deleted. This catches more than reading ever does.
- **Edge inventory** — check each one that applies: empty feed / zero rows; a batch containing
  duplicate natural keys; unicode + HTML entities (`&amp;`, smart quotes); date boundaries and
  naive-vs-aware datetimes (everything is UTC); off-by-one in ranges/pagination; the first run /
  empty table state (a normal production state here, not an edge case).
- **Idempotency**: re-running an ingest or backfill must not duplicate or clobber rows — check the
  upsert's conflict target matches the real uniqueness invariant. A missing required identifying
  value must raise `ValueError`, never fall back to `""` (empty composite-PK collision).
- **Transactions & partial failure**: commit/rollback paths, cleanup when a batch fails halfway,
  advisory locks (`pg_advisory_xact_lock`) around select-then-insert races.
- **Async correctness**: no blocking I/O (sync httpx, file reads, model loads) inside `async def`
  request handlers; every awaitable awaited.
- **Exception surface**: enumerate what the code inside each `try` can *actually* raise and check
  the `except` tuple covers it. The classic gap: a well-formed error is caught but a
  malformed-but-2xx payload is not — blind `.get()` chains on an untrusted response raise
  `AttributeError`/`TypeError` when the shape is wrong (a list where a dict was expected), not the
  `KeyError`/`ValueError` the author anticipated, and one uncaught shape error can abort a whole
  batch that claims to be best-effort. And the test mocks raise what the *real* library raises
  (`resend.exceptions.ResendError`, not httpx's; wrong-exception mocks once made retry and bounce
  handling dead code while tests passed).
- **Search/query building**: user search terms have LIKE wildcards (`%`, `_`) escaped before
  `.ilike()`; queries on hot paths are bounded.

## Invariants from bugs that shipped

Each of these encodes a real shipped bug (CLAUDE.md has the sources). When the diff touches the
area, *check* the invariant — don't trust that the author knew it:

- **camelCase wire contract**: any hand-built dict or `model_dump()` in a response/serialization
  path needs `by_alias=True` — plain `model_dump()` emits snake_case even on a `CamelModel`. Grep
  the diff for `model_dump` and hand-built response dicts. Renaming/removing a response key is a
  breaking frontend change — must be called out explicitly, never silent.
- **Normalize at ingestion, once, and sweep siblings**: every text/date/state field a feed provides
  goes through `strip_html` / `parse_iso_date` / `parse_us_state` / `parse_class`
  (app/modules/recalls/normalize.py). When the diff fixes or adds normalization on one field, check
  every sibling field from the same feed for the same flaw (#28). Every identifying field the feed
  offers must be mapped (#27 — CFIA's dropped brand made digest lines meaningless).
- **Derived analytics never bump `updated_at`**: `topic_id` / `event_cluster_id` /
  `predicted_class` / `novelty_score` are materialized offline; any Core UPDATE to `recalls` from a
  build script must set `updated_at` to itself — bumping it makes every rebuild re-run forever.
  The joblib models load **only** in offline scripts; flag any import of `class_predictor` or a
  classifier loader reachable from the request path.
- **Class prediction country rules**: a new country with a native Class I/II/III system joins
  `_TRAIN_COUNTRIES` (scripts/train_class_predictor.py, + retrain and re-commit the joblib); one
  without joins `PREDICT_COUNTRIES` (app/modules/recalls/class_predictor.py). Never predict for a
  country that has a real `classification`.
- **Dispatch / mass-send safety**: the newness cursor is the persistent `DispatchState` row — never
  process-local. Every bulk-send path keeps a cap or date-window guard, **scoped per-country**
  (seeding one country's history must not suppress or flood other countries' digests). All return
  paths of `run_dispatch` — early returns included — return the same summary keys (a consumer
  spreads them). In `.github/workflows/ingest.yml`, dispatch stays the **last** step.
- **Config discipline**: all env access via `Settings` (app/config.py) — flag `os.getenv` at import
  time. Optional string settings need a blank→None `field_validator` (`VAR=` loads as `""`; an
  empty CORS regex once matched everything).
- **New country/source = walk the CLAUDE.md checklist**: enums, `_COUNTRY_SOURCES` (service *and*
  email), admin counts, scripts + workflow step, class-predictor membership, per-country dispatch
  guard, README/tests — **and grep the human-readable values** (`"us, uk"`, `"FDA"`) hiding in
  Query descriptions, docstrings, and email templates outside any diff hunk. Report each missing
  item as its own finding.
- **HEAD support**: health-style endpoints accept HEAD as well as GET (uptime monitors probe HEAD).

## Propagation

Changes in one place that should have rippled elsewhere — confirm each with a grep across `app/`
(+ `scripts/`, `tests/`, `alembic/`):

- **Renames / signature changes**: a function, Pydantic field, SQLAlchemy column, enum member, or
  constant reshaped at its definition but a caller, test, script, or sibling module still uses the
  old name/shape.
- **Route registration**: an endpoint added/changed in a module's `router.py` but not wired in
  `app/main.py` (`include_router`), or a prefix/path/method mismatch, or `response_model` not updated
  to match the returned shape.
- **Schema ↔ model ↔ migration**: a field added/removed on a SQLAlchemy model but the matching
  Pydantic schema (or vice-versa) not updated; a model change with **no Alembic migration**, or a
  migration whose column types/constraints/server defaults don't match the model. Uniqueness and
  validity invariants belong in the migration that creates the table — retrofitting them has cost
  irreversible dedupe migrations. A constant or SQL expression shared by a model and a migration
  (search expressions, state codes) needs a sync test importing both — "kept in sync" comments drift.
- **Enum / discriminator values**: a new `StrEnum` member added but keyword rules, labels, DB-stored
  values, or the frontend contract not updated (search for the values too, as above).
- **camelCase contract**: a new schema field — does it serialize correctly through the alias
  generator (snake_case ↔ camelCase), and does the frontend expect that key?
- **Config / env**: a new `config.py` setting not reflected in `.env.example`, the README, the
  Dockerfile, or the GitHub Actions workflows (ingest cron included).

## Quality

- **Type safety**: full type hints; no unjustified `Any`; validate-don't-cast untrusted data
  (Pydantic); stays mypy-clean.
- **No magic-string unions**: enum-like sets / discriminators are a `StrEnum` (or a const), not bare
  string literals scattered around.
- **Resource hygiene**: DB sessions closed (the `get_session` dependency, or explicit `close()` in
  scripts), httpx clients/responses closed, no leaked connections/files.
- **Tests**: every new route/function/module ships pytest coverage; **every behavior change ships a
  test that fails without the change** — the single most repeated review finding. The test must
  exercise the real function, not a re-implementation of its loop. Feed fixtures are real records
  verbatim. A new endpoint or changed behavior without a test is a must-fix.
- **Conventions**: snake_case Python, camelCase JSON at the API edge via Pydantic aliases;
  feature-per-folder under `app/modules/`; ruff-clean (no bare `except`, specific exceptions, f-strings).
- **Comments**: lean, present-tense, explain _why_ not _what_. No "previously…/no longer…" narration,
  no restating the code.
