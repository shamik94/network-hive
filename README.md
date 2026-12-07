# Network Hive: Berlin AI startup map (MVP)

An internal tool. Give it a startup's website. It crawls a few key pages, has an LLM
extract structured facts (company, users, customers, buyer, pricing, place, people,
investors, partners, products) and stores them as a graph of entities and relationships
in SQLite. A web page shows the network.

One Python service, one SQLite file, one container (+ a Litestream backup sidecar).

## Quick start

```bash
cp .env.example .env        # add ANTHROPIC_API_KEY (and S3 settings for backups)
docker compose up -d --build
open http://localhost:8000  # paste a startup URL into the box at the top
```

Without `LITESTREAM_BUCKET` the app runs in local-only mode (no backups). The Litestream
containers log that and exit.

### Bulk ingest

```bash
# edit urls.txt (one URL per line), then:
python scripts/seed.py urls.txt --api http://localhost:8000
```

This calls `POST /ingest/batch` (max 3 sites at a time) and prints progress until the
job finishes. The only dependency it needs is `httpx`.

## Environment variables

| Variable | Default | Purpose |
|---|---|---|
| `ANTHROPIC_API_KEY` | (required) | LLM API key |
| `LLM_MODEL` | `claude-sonnet-5-5` | Model used for extraction |
| `LLM_FALLBACKS` | `default` | Server-side fallback if the model declines a request. Set empty to disable |
| `DB_PATH` | `data/hive.db` (`/data/hive.db` in Docker) | SQLite file |
| `CRAWLER_USER_AGENT` | `NetworkHiveBot/0.1 (...)` | User-Agent sent by the crawler. Add a contact address if you like |
| `LITESTREAM_BUCKET` | (empty = no backups) | S3 bucket |
| `LITESTREAM_PATH` | `network-hive/hive.db` | Key prefix inside the bucket |
| `LITESTREAM_ENDPOINT` | (empty = AWS) | Endpoint for R2 / MinIO / B2 / Hetzner etc. |
| `LITESTREAM_REGION` | `us-east-1` | Bucket region |
| `LITESTREAM_FORCE_PATH_STYLE` | `false` | `true` for most non-AWS S3 services |
| `LITESTREAM_ACCESS_KEY_ID` / `LITESTREAM_SECRET_ACCESS_KEY` | | S3 credentials |
| `APP_PORT` | `8000` | Host port |

## Backups and restore (Litestream)

The `litestream` container streams every change to the bucket (1 s sync interval,
daily snapshots, 7 days retention).

**Automatic restore.** The one-shot `restore` service runs before the app starts. If the
DB volume is empty and a replica exists, it restores the latest state. So recovering from
a lost container, volume or machine is just:

```bash
docker compose down -v      # or: a fresh machine with the same .env
docker compose up -d        # restore runs first, then app + litestream
```

**Point-in-time restore** (e.g. to undo a bad batch):

```bash
docker compose stop app litestream
docker compose run --rm --entrypoint /bin/sh restore -c \
  "rm -f /data/hive.db /data/hive.db-wal /data/hive.db-shm && \
   litestream restore -timestamp 2026-12-01T12:00:00Z /data/hive.db"
docker compose up -d
```

**Inspect what's in the bucket:**

```bash
docker compose run --rm --entrypoint litestream restore generations /data/hive.db
```

## API

| Method | Path | |
|---|---|---|
| `POST` | `/ingest` `{url}` | crawl + extract + store; returns the company entity with facts, relationships, crawled pages and any facts dropped for lack of evidence |
| `POST` | `/ingest/batch` `{urls}` | runs in the background (max 3 concurrent); returns `job_id` |
| `GET` | `/ingest/batch/{job_id}` | job progress (in memory; lost on restart) |
| `GET` | `/entity/{id}` | entity + facts + relationships (both directions) |
| `GET` | `/graph?category=&rel_type=&min_confidence=` | `{nodes, edges}` in Cytoscape format |
| `PATCH` | `/fact/{id}` `{value, source_url?, evidence_snippet?, confidence?}` | manual correction: sets `origin=manual`, `verified=true` |
| `GET` | `/` | the graph UI |

## How it works

**Crawl** (`app/crawl.py`). The URL is normalised to `https://<host>` (scheme, path and
`www.` are stripped). The crawler fetches the homepage, then at most one page each for
pricing, customers/case studies, about/team, Impressum and careers (6 pages max). Links
are matched in English and German. It checks robots.txt, waits 1 s between requests and
uses a 10 s timeout. It never fetches linkedin.com, login-looking URLs, or pages with a
password field. Text comes from `<main>` (plus the footer on home/imprint pages). Image
alt texts are kept as `[img: Name]`, so customer logos survive. Each page is capped at
8,000 characters.

**Extract** (`app/extract.py`). One LLM call per company, with all pages in one prompt.
The output is constrained to the JSON schema of `app.models.Extraction` and validated
with Pydantic, with one retry (including the errors) if it fails. Then every fact's
`evidence_snippet` is checked against the text of its `source_url`. **Facts whose
snippet is not on that page are dropped.** People are kept only if they come from the
team/about page. `call_llm()` is the only provider-specific function, so swapping
providers means editing just that function.

**Store** (`app/store.py`). SQLite in WAL mode with foreign keys on. There are three
tables: `entities`, `relationships` and `facts`. Dedupe goes through a unique
`entities.dedupe_key`:

| type | key |
|---|---|
| company | domain (partners without a domain: normalised name) |
| person | lowercase name + company id |
| customer_org, investor | normalised name (case, punctuation and legal suffixes like GmbH/AG/Inc removed) |
| location | lowercase city |
| product | company id + normalised name |

Relationships are unique on `(source, type, target)`. Re-ingesting a site replaces its
previous AI facts field by field, and refreshes `last_verified_at` on relationships.
Manual or verified facts and relationships are never overwritten.

Pricing is stored as facts on the company (`pricing.model`, `pricing.free_tier`,
`pricing.list_price`). `pricing.list_price` is the published list price, never a
contract price.

Graph mapping:

- company `founded_by` person
- person `works_at` company
- company `sells_to` customer_org
- investor `invested_in` company
- company `located_in` location
- company `partners_with` company
- company `offers` product

Users, buyer, customer segment, address and markets served are facts on the company.

## Development

```bash
uv venv -p 3.12 && uv pip install -e ".[dev]"   # or: python3.12 -m venv .venv && pip install -e ".[dev]"
pytest                    # tests: schema, dedupe, crawl (mocked httpx), end-to-end (fixture + mocked LLM)
ruff check . && ruff format --check .
DB_PATH=data/hive.db uvicorn app.api:app --reload
```

## Not built (on purpose)

Auth, Postgres, a queue, LinkedIn scraping, a headless browser (JavaScript-only sites
will yield little text), scheduled re-crawls, and merging a partner stub into a company
ingested later under its own domain.
