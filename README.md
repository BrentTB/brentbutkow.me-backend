# brentbutkow.me-backend

[![API status](https://img.shields.io/uptimerobot/status/m803392574-4c73f9eb6ba6700e79132c3e)](https://stats.uptimerobot.com/OrnjJNCLvf)

General-purpose backend for [brentbutkow.me](https://brentbutkow.me). Modular — each feature is a
self-contained package under `app/modules/`. First module: **Recall Radar**, a multi-country
food-recall API that ingests [openFDA](https://open.fda.gov/apis/food/enforcement/) and USDA FSIS
(US), UK [FSA](https://data.food.gov.uk/food-alerts/), South Africa (NCC + curated seed), Canada
([CFIA](https://recalls-rappels.canada.ca/en) food recalls), and the EU
([RASFF](https://webgate.ec.europa.eu/rasff-window/screen/list), via the official DG SANTE data-lake
API), categorises it, and serves it to the site.

**Stack:** FastAPI · SQLAlchemy 2.0 + Postgres · Pydantic v2 · pytest + ruff. Python is snake_case
throughout; the API emits **camelCase JSON** via Pydantic aliases.

## Layout

```
app/
  config.py        env settings (pydantic-settings)
  db.py            engine + session dependency + Base
  auth.py          bearer dependency
  main.py          FastAPI app, CORS, rate limit, create_all on boot
  modules/recalls/ schemas · models · openfda · fsis · fsa_uk (fetch+normalize+validate) · categorize · classifier (gazetteer-backed, no model) · class_predictor (cross-country class, model/) · entities · severity · anomalies · embeddings · analytics (embedding themes + similarity + novelty) · service · router
  modules/contact/ schemas · models · service · router — visitor messages (rate-limited, bot-flagged)
  modules/nullspace/ schemas · models · service · router — Null Space game leaderboard (rate-limited, server-side score plausibility checks)
  modules/rooms/   constants (statuses · outcomes · the shared CHECK/index SQL) · schemas · models · validators (per-game legality + who-won judges) · service · router — turn-based multiplayer rooms, game-agnostic
scripts/           per-source ingest + ingest_all · backfill + backfill_all (detects what's needed) · reclassify
tests/             categorize · openfda · routes · contact (TestClient, no DB) · service (Postgres integration)
```

## API

| Method | Path | Notes |
|---|---|---|
| GET | `/health` | liveness (no DB hit) |
| GET | `/recalls?limit&offset&country&category&classification&source&state&affectedCountry&company&entity&severity&minSeverity&topic&event&since&until&search&sort` | paginated list → `{ items, total }`; `sort` ∈ `recency` (default) · `severity` · `novelty` (most unusual first) |
| GET | `/recalls/stats?country` | `{ total, byCategory, byMonth, byClassification, bySeverity, byState, byAffectedCountry, byCompany, bySource, byEntity, anomalies, forecast, lastIngestAt }` |
| GET | `/recalls/trend?country&group&category&classification&source&state&affectedCountry&company&entity&severity&minSeverity&topic&event&since&until&search` | monthly counts, optionally grouped by `category` · `source` · `severity` · `classification` → `{ group, buckets }` |
| GET | `/recalls/companies?country&q` | distinct company names matching `q`, ranked by recall count → `string[]` (feeds the filter type-ahead) |
| GET | `/recalls/topics?country` | per-country themes (k-means clusters over neural text embeddings), largest first → `TopicOut[]` |
| GET | `/recalls/{source}/{recallNumber}/similar?limit` | recalls most similar by reason/product text (precomputed cosine neighbours) → `SimilarRecall[]` |
| GET | `/recalls/events?country&outbreaksOnly` | recall clusters — recalls grouped into one incident (shared pathogen within a time window, or same FDA event); outbreaks first → `EventOut[]` |
| POST | `/recalls/ingest/fda` | **bearer-only** — fetches openFDA, upserts, records an ingest run |
| POST | `/recalls/ingest/fsis` | **bearer-only** — fetches USDA FSIS, upserts, records an ingest run |
| POST | `/recalls/ingest/uk` | **bearer-only** — fetches UK FSA, upserts, records an ingest run |
| POST | `/recalls/ingest/ncc` | **bearer-only** — crawls the South Africa NCC notices, keeps food recalls, upserts |
| POST | `/recalls/ingest/seed` | **bearer-only** — upserts the curated SA seed recalls (Woolworths/Shoprite/NRCS) |
| POST | `/recalls/ingest/cfia` | **bearer-only** — fetches Health Canada's open data, keeps CFIA food recalls, upserts |
| POST | `/recalls/ingest/rasff` | **bearer-only** — fetches recent EU RASFF alerts (official DG SANTE API), enriches with national links, upserts |
| POST | `/contact` | **public**, 5/min per IP — stores a visitor message; honeypot + time-trap flag bots as `isBot` |
| GET | `/contact` | **bearer-only** — stored messages, newest first |
| POST | `/nullspace/score` | **public**, 10/min per IP — submit a game score; implausible runs are accepted but hidden from the board |
| GET | `/nullspace/leaderboard?version&limit` | **public** — top scores, highest first; optional `version` scope, `limit` 1–200 |
| POST | `/rooms` | **public**, 20/min + 100/hour per IP — opens a room for a game and claims seat 0 (which owns the room) → `RoomCredentials` with the seat token |
| POST | `/rooms/matchmake` | **public**, 20/min + 100/hour per IP — joins the longest-waiting open room for the same game (matching board size too, except games in `MATCH_ANY_SIZE_GAMES` like Othello, which match across sizes), or opens one and waits |
| POST | `/rooms/{code}/join` | **public**, 20/min per IP — claims the room's open seat; 409 while a game is running or when both seats are taken |
| POST | `/rooms/{code}/leave` | **public**, 30/min per IP — frees the caller's seat; walking out mid-game forfeits it to the other player |
| POST | `/rooms/{code}/start` | **public**, 30/min per IP — **owner only**, clears the board and begins play; needs both players present |
| POST | `/rooms/{code}/settings` | **public**, 30/min per IP — **owner only**, between games; a **full replacement** of `firstSeat` + `isOpen` + `moveLimitSeconds` (partial body → 422), plus an optional `cellCount` (only a game whose board size can change sends it; when it differs it resets the board) |
| POST | `/rooms/{code}/profile` | **public**, 60/min per IP — changes the caller's own seat name and colour |
| GET | `/rooms/{code}` | **public**, 240/min per IP — the polled room state; send `X-Seat-Token` so the read doubles as your heartbeat |
| POST | `/rooms/{code}/move` | **public**, 120/min per IP — appends a move under a row lock; resubmitting the applied move returns state rather than an error |
| POST | `/rooms/{code}/aim` | **public**, 120/min per IP — records a move you have aimed but not committed, so if your clock runs out this turn the server plays it instead of forfeiting; same checks as a move short of ending the turn |

`category` ∈ `allergen · pathogen · foreignMaterial · mislabeling · contaminant · other`.
`classification` ∈ `Class I · Class II · Class III · Public Health Alert` (US, and CA's Class 1–3
fold onto Class I–III) · `Product Recall · Allergy Alert · Food Alert for Action` (UK).
`country` ∈ `us · uk · za · ca · eu`; `source` ∈ `fda · usda · uk · ncc · woolworths · shoprite · nrcs · cfia · rasff`.
`state` matches any affected state; `affectedCountry` (ISO alpha-2, EU/RASFF rows) matches recalls
the country notified or received distribution of; `search` is Postgres full-text over product/reason/company;
`entity` filters to recalls naming a specific allergen/pathogen/hazard/contaminant by its exact
canonical value (e.g. `Listeria`, `peanuts` — the values returned in `byEntity`). Each recall also
carries a `severityScore` (0–100) and `severityLabel` ∈ `low · moderate · high · severe · critical` — a
transparent composite of classification, cause, the named-hazard tier (a lethal pathogen or a
high-risk allergen weighs more than a low-risk one), reported harm in the recall text, and US
geographic breadth, on one scale that puts US classes and UK alert types side by side and lets both
countries span the full range (see `app/modules/recalls/severity.py`). Content modifiers lift the
score with diminishing returns, so heavy profiles spread out near the top instead of saturating at
100 — it rates the **assessed hazard**, not the realised outcome (recall notices carry no reliable
casualty counts). `severity` filters to one band, `minSeverity` to recalls at or above a score,
`sort=severity` orders by it (ties broken toward larger outbreaks, then recency), and `bySeverity`
breaks the corpus down by band. `topic` scopes to a theme by its **stable slug** (e.g.
`listeria-deli-meat`, from `/recalls/topics`) so a bookmarked theme survives an analytics rebuild,
where the surrogate id would not; each recall also carries its `topicId`. `/recalls/topics?country`
lists that country's themes (clustering runs per country) and `/recalls/{source}/{recallNumber}/similar` returns a recall's nearest neighbours
— both materialised offline by `scripts/build_analytics.py` from shared Model2Vec text embeddings
(k-means themes labelled by TF-IDF terms + cosine similarity; see `app/modules/recalls/analytics.py`
and `app/modules/recalls/embeddings.py`). `event` likewise scopes to an
**event/outbreak cluster** by its stable slug and each recall carries its `eventClusterId`;
`/recalls/events?country` lists a country's clusters — recalls grouped into one incident by a shared
pathogen within a time window or the same FDA event, with the multi-recall pathogen-driven ones
flagged as outbreaks — materialised by `scripts/build_events.py` (connected components over the
similarity graph; see `app/modules/recalls/events.py`). Each recall also carries a `noveltyScore`
in [0, 1] — how unlike its nearest neighbours it is in embedding space (1 − mean top-k neighbour
cosine, missing slots floored at 0, materialised alongside the neighbours); `sort=novelty` surfaces
the "unusual recalls" feed, with the most isolated recalls scoring highest (null only when the
corpus is too small to compare). And recalls from countries with no native class
ladder (UK, ZA, EU) carry a `predictedClass` (`"Class I"` = serious, or `"not Class I"`) +
`predictedClassConfidence` — a Model2Vec-embedding + logistic-regression model trained on the
countries that do (US FDA + CA CFIA, Class II/III collapsed) and applied to the ones that don't,
materialised by `scripts/build_predictions.py` (see `app/modules/recalls/class_predictor.py` and its
model card). The task is binary on purpose — Class-I-vs-rest is where the signal is; II vs III turns
on facts the notice doesn't state. A `Class I` prediction also **lifts that recall's `severityScore`**
(scaled by confidence, bounded so it modulates rather than anchors), so severity reads on one scale
across all four countries. It is a **prediction, not a regulator's ruling** — cross-country transfer
is imperfect (the card reports the honest train-US/test-CA accuracy), so it always rides with its
confidence. `stats.anomalies` flags months that *already* broke from their recent baseline (robust
z-score, **detect never predict**); `stats.forecast`
looks the other way — a short-horizon projection of overall monthly volume with a typical-error band,
from a self-built multiplicative seasonal model (a 12-month seasonal index + linear trend fit in log
space, pure numpy; empty when history is too short). `scripts/anomaly_methodology.py` and
`scripts/forecast_methodology.py` validate both offline against statsmodels (STL · Holt-Winters) under
the `ml` extra. The whole `/recalls/stats` payload (these aggregations + anomalies + forecast) is
**materialised per country** by `scripts/build_stats.py` after each ingest — the request path reads
one row instead of recomputing it, with a live fallback when a row is absent.

`/rooms/*` is a **game-agnostic turn-based transport**, used by the site's 4x4x4 tic-tac-toe and
Othello (played on a configurable square board). A room
is named by a 6-character code drawn from `ABCDEFGHJKMNPQRSTUVWXYZ23456789` (no I/L/O/0/1, so a code
read aloud has one spelling), holds two seats, and lives `ROOM_TTL_SECONDS` from its last activity.
A seat's proof is a token returned once on create/join and stored only as a sha256 — the polled
`GET /rooms/{code}` never includes it. `status` ∈ `waiting · active · finished · abandoned`;
`outcome` ∈ `win · draw · timeout · forfeit`. The transport enforces the seat token, whose turn it
is, and that the client is on the current version (a stale `expectedVersion` is a retriable 409);
what makes a move *legal* and *who won* are per-game hooks in `app/modules/rooms/validators.py`, and
for a game with a registered judge — `tic-tac-toe` and `othello` — the result is the server's own
reading of the move list, not the client's claim. A game with a registered judge also constrains its
board size (`GAME_BOARDS`): a size that judge could not read is a 422, never a room whose result
falls back to the client's word. Reads settle the game as a side effect: a turn past its
`turnEndsAt` becomes a `timeout`, and an opponent quiet past `ROOM_FORFEIT_TIMEOUT_SECONDS` a
`forfeit`, so nobody has to be online for the right answer to be there when either side asks.
Presence (`ROOM_PRESENCE_TIMEOUT_SECONDS`) is the much shorter display signal that greys out a name
and never ends a game.

Public reads are rate-limited to 60/min per IP by default; endpoints that set their own are listed
in the table above (`POST /contact` 5/min, `POST /nullspace/score` 10/min, and the `/rooms/*` routes
from 20/min up to 240/min for polling). Interactive docs at `/docs`.

## Local development

Two ways to run it locally — an isolated virtualenv, or Docker Compose (app + Postgres).

### Virtualenv (isolated)

This project runs in its **own `.venv`**, separate from any global/other Python environments. Always
install and run through that venv — never your system `pip`/`python`.

```bash
python3.11 -m venv .venv
source .venv/bin/activate          # or prefix commands with .venv/bin/
pip install --upgrade pip -c constraints.txt
pip install -e ".[dev]" -c constraints.txt --build-constraint constraints.txt

op inject -i .env.tpl -o .env --force   # generate .env from 1Password (see "Secrets" below)

# DATABASE_URL points at a local Postgres by default; create that database, then:
alembic upgrade head                         # create / update tables (migrations)
uvicorn app.main:app --reload --port 3000   # http://localhost:3000/health  +  /docs
python -m scripts.ingest_fda                 # pull the latest openFDA recalls into the DB
python -m scripts.ingest_fsis                # pull USDA FSIS recalls + alerts (via curl_cffi)
python -m scripts.ingest_uk                  # pull UK FSA food alerts (via curl_cffi)
python -m scripts.ingest_ncc                 # pull South Africa NCC recall notices (via curl_cffi)
python -m scripts.ingest_seed                # upsert the curated SA seed recalls (Woolworths/Shoprite/NRCS)
python -m scripts.check_nrcs                 # email the operator any new NRCS statements (notify-only, via its WordPress API)
python -m scripts.check_ingest_health        # fail if a source hasn't ingested successfully for days (last job of the daily workflow)
python -m scripts.ingest_cfia                # pull Canada CFIA food recalls (Health Canada open data)
python -m scripts.ingest_rasff               # pull recent EU RASFF alerts (official DG SANTE data-lake API)
python -m scripts.ingest_all                 # run all source ingests, then rebuild analytics + events + stats
python -m scripts.backfill_fda               # one-time: seed full openFDA history (~26k records)
python -m scripts.seed_rasff                 # one-time: seed full EU RASFF history (2020+), no enrichment
python -m scripts.backfill_rasff_enrichment  # one-time: attach national-authority links to seeded RASFF recalls
python -m scripts.backfill_severity          # one-time: seed severity over existing recalls (after migrating)
python -m scripts.backfill_entities          # one-time: seed entities over existing recalls (after migrating)
python -m scripts.backfill_all               # run the still-needed backfills above (--all forces · --check previews)
python -m scripts.train_classifier           # train the category model (UNUSED: the app classifies with
                                             # categorize.label_category, not this artifact)
python -m scripts.reclassify                 # re-run category + entities + severity over stored recalls
python -m scripts.build_analytics            # rebuild themes + similar-recall neighbours (after ingest)
python -m scripts.build_stats                # re-materialise the /recalls/stats payload per country
RELEASE_SINCE=36h RELEASE_COUNTRIES=us python -m scripts.release_suppressed
                                             # preview a batch the dispatcher's backfill guard held
                                             # (RELEASE_APPLY=true sends it; own GitHub workflow:
                                             # "Release suppressed digests")

pytest                              # tests (no DB needed)
ruff check . && ruff format .       # lint + format
mypy app scripts                    # typecheck
git config core.hooksPath .githooks # one-time: gate commits on ruff + mypy + pytest (auto-formats & re-stages)
```

Schema is managed by **Alembic**: `alembic upgrade head` creates/updates the tables. After changing a
model, generate a migration with `alembic revision --autogenerate -m "describe change"`, review it, and
commit it. (Docker and deploys run `alembic upgrade head` automatically on start.)

**Running scripts against the live DB:** trigger **Actions → Run script on live DB** in GitHub
(manual only — pick the `scripts.*` module from the dropdown) so you don't have to run them from your
laptop. It reads the live Neon connection string from 1Password (via the `OP_SERVICE_ACCOUNT_TOKEN`
repo secret — see [Secrets](#secrets--managed-in-1password)); the daily automated ingest stays in the
separate `Daily recall ingest` workflow.

> **USDA FSIS ingest:** FSIS sits behind Akamai, which 403s plain Python HTTP clients by TLS
> fingerprint. The ingest uses `curl_cffi` (browser-impersonating TLS), so it works from any host —
> the deploy and the daily job included. No proxy needed.

### Dependency versions

`constraints.txt` locks every package, including `pip` and the build backend. CI, the daily jobs, the
Docker image and local installs all use it, so they get the same versions and nothing changes until
that file does. It is generated from `pyproject.toml` and `constraints.in` (the pins that must be
bumped by hand, with the reasons), so don't edit it directly.

To update everything on purpose:

```bash
.venv/bin/uv pip compile pyproject.toml constraints.in --all-extras --universal --python-version 3.11 -o constraints.txt --upgrade
```

Then rerun the two `pip install` lines above, run the four checks, and commit the result. After adding
or removing a dependency, run the same command without `--upgrade`: it leaves the other versions
alone. A test fails if a dependency isn't in `constraints.txt`.

### Docker (app + Postgres)

Runs the whole stack in one command — reads config from your `.env`, but points the app at a bundled
Postgres (`DATABASE_URL` is overridden to the internal `db` service), so it's self-contained:

```bash
op inject -i .env.tpl -o .env --force   # generate .env from 1Password (first time + after vault changes)
docker compose up --build   # http://localhost:3000/health  +  /docs
docker compose exec api python -m scripts.ingest_all # latest recalls (all sources)
docker compose exec api python -m scripts.backfill_fda # one-time: full history (~26k)
docker compose down         # stop (add -v to also wipe the DB)
```

The Compose file uses the project name `website-backend`, so the stack is consistently addressed as `website-backend-api-1` and `website-backend-db-1`.

## Secrets — managed in 1Password

The **1Password `Developer` vault is the single source of truth** for every secret, across all three
places they're consumed. You never hand-edit a local `.env` or set env vars in the Render dashboard —
edit the value in 1Password once, and each consumer picks it up:

| Where | How it resolves | What it needs |
|---|---|---|
| **Local dev** | `op inject -i .env.tpl -o .env --force` regenerates the gitignored `.env` from [`.env.tpl`](.env.tpl) | 1Password CLI signed in (desktop-app integration) |
| **GitHub Actions** | [`1password/load-secrets-action`](https://github.com/1Password/load-secrets-action) resolves `op://` refs per job | `OP_SERVICE_ACCOUNT_TOKEN` repo secret |
| **Render** | `op run --env-file=.env.render.tpl` resolves refs at container start (see [`Dockerfile`](Dockerfile)) | `OP_SERVICE_ACCOUNT_TOKEN` env var |

**One-time setup:**

- **Local:** `brew install 1password-cli`, then enable *Settings → Developer → "Integrate with 1Password
  CLI"* in the desktop app. Re-run the `op inject` command above whenever a vault value changes.
- **CI + Render:** create a 1Password **service account** scoped read-only to the `Developer` vault, then
  set its token as the `OP_SERVICE_ACCOUNT_TOKEN` GitHub repo secret **and** Render env var. Render's
  `PORT` stays auto-injected — it's intentionally not in `.env.render.tpl`.

The templates ([`.env.tpl`](.env.tpl) local, [`.env.render.tpl`](.env.render.tpl) production) hold only
`op://Developer/...` references — no secret values — so they're committed. `.env.example` documents
each variable; the table below is the canonical list.

## Environment

A blank value counts as unset: `SETTING=` (or whitespace) falls back to the default in the table
below, so a `.env.tpl` line whose 1Password field is empty is safe. Required vars are the exception
— blanking one is the same as omitting it, and the app refuses to start.

| Var | Required | Notes |
|---|---|---|
| `DATABASE_URL` | ✅ | Postgres connection string. `postgresql://` or `postgres://` both work — the app normalizes to the psycopg driver. |
| `INGEST_BEARER_TOKEN` | ✅ | Guards the `POST /recalls/ingest/*` endpoints. Generate with `openssl rand -hex 32`. |
| `ALLOWED_ORIGIN` | – | CORS origin(s), comma-separated. Defaults to `http://localhost:5173`. |
| `ALLOWED_ORIGIN_REGEX` | – | Optional regex matched in addition to `ALLOWED_ORIGIN`, for origins whose subdomain changes per deploy (e.g. Vercel previews). Anchor it to your own scope — never a blanket `*.vercel.app`. |
| `PORT` | – | Server port. Defaults to `3000`. |
| `TRUSTED_PROXY_HOPS` | – | Reverse-proxy hops in front of the app, so per-IP rate limiting reads the real client from `X-Forwarded-For`. `0` (default) for local/Docker; set `1` behind Render. |
| `ROOM_TTL_SECONDS` | – | How long a multiplayer room lives from its last activity, in seconds. Defaults to `86400` (24h). Expiry is checked on read; expired rooms are pruned on the next create. Also caps `moveLimitSeconds` — a turn deadline may not outlive its room. |
| `ROOM_PRESENCE_TIMEOUT_SECONDS` | – | How long a seat may go without reading the room before the opponent is shown as away, in seconds. Defaults to `20`. A display signal only — it never ends a game. |
| `ROOM_FORFEIT_TIMEOUT_SECONDS` | – | How long a seat may go quiet before a game in progress is forfeited to the player still there, in seconds. Defaults to `300`. Deliberately far wider than the presence window: a background tab polls about once a minute. |

## License

[MIT](LICENSE) © Brent Butkow
