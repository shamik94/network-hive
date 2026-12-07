<div align="center">

<img src="docs/assets/banner.svg" alt="Network Hive" width="720">

# Every startup fact, with its source.

**Paste a startup's website and get its people, customers, investors, pricing and location as a connected graph, with a quote and link behind every fact.**<br>
One Python service, one SQLite file, one container. Internal tool, no account or hosted service needed.

![Python 3.12](https://img.shields.io/badge/python-3.12-blue.svg)
![FastAPI](https://img.shields.io/badge/api-FastAPI-009688.svg)
![SQLite](https://img.shields.io/badge/db-SQLite%20(WAL)-003b57.svg)
![Backups: Litestream](https://img.shields.io/badge/backups-Litestream-5e43c9.svg)
![Docker Compose](https://img.shields.io/badge/run-docker%20compose-2496ed.svg)

**[Get started](#get-started) · [What it extracts](#what-it-extracts) · [How it works](#how-it-works) · [API](#api) · [Backups](#backups-and-restore) · [Privacy](#privacy) · [FAQ](#faq) · [Development](#development)**

<img src="docs/assets/overview.png" alt="Network Hive graph view showing four startups connected to their founders, customers, investors, partners and locations" width="860">

</div>

## Why

A startup's own website says a lot: who founded it, who pays for it, who backed it and
what it costs. But it's spread across the homepage, pricing page, team page and
Impressum, and copying it into a spreadsheet by hand doesn't scale past a dozen
companies.

Network Hive reads those pages for you, pulls out the facts, and links companies through
the people, customers and investors they share. Every fact keeps the sentence it came
from, so you can check it in one click instead of trusting the model.

## Get started

```sh
cp .env.example .env        # add ANTHROPIC_API_KEY
docker compose up -d --build
open http://localhost:8000
```

Paste a startup URL into the box at the top. A site takes about 20 to 60 seconds. For
backups, also fill in the S3 settings in `.env`. See
[backups and restore](#backups-and-restore).

## What you get

<table>
<tr>
<td width="50%" valign="top">
<b>One graph for the whole ecosystem</b><br>
Companies link to their founders, team, customers, investors, partners and offices.
Shared investors and customers show up as bridges between startups.<br><br>
<img src="docs/assets/overview.png" alt="Graph of startups with founders, customers, investors and locations">
</td>
<td width="50%" valign="top">
<b>Facts with receipts</b><br>
Click any node to see its facts, each with a confidence level, the quoted sentence and a
link to the page it came from.<br><br>
<img src="docs/assets/entity.png" alt="Side panel listing a company's facts with confidence badges, quotes and source links">
</td>
</tr>
<tr>
<td width="50%" valign="top">
<b>Filter down to what matters</b><br>
Filter by category, relationship type and minimum confidence. Click an edge to see the
evidence for that link.<br><br>
<img src="docs/assets/evidence.png" alt="Graph filtered to investments, with the evidence for one investment shown">
</td>
<td width="50%" valign="top">
<b>No guessing</b><br>
The model must quote the page for every fact. If the quote isn't actually on that page,
the fact is dropped, and <code>/ingest</code> tells you what was dropped.<br><br>
<b>Corrections that stick</b><br>
Fix any fact from the panel. It's marked verified, and re-crawling the site never
overwrites it.<br><br>
<b>No duplicates</b><br>
Ingest the same site twice, or two sites that share a customer: companies, people,
customers and investors are matched, not copied.
</td>
</tr>
</table>

## What it extracts

| Fact | Example | Stored as |
| --- | --- | --- |
| **Company** | name, one-liner, category, stage, founded year | a company node + facts |
| **Users** | who uses the product day to day | facts on the company |
| **Customers** | named customers from logos and case studies, plus the segment | `sells_to` → customer org |
| **Buyer** | the role that typically buys, if the site makes it clear | a fact on the company |
| **Pricing** | model (seat, usage, tiered, enterprise only), free tier, lowest list price | facts on the company |
| **Place** | HQ city, address (from the Impressum), other offices, markets | `located_in` → location, plus facts |
| **People** | founders and execs from the team page | `founded_by` and `works_at` |
| **Investors** | named investors, if listed | `invested_in` → company |
| **Partners** | integration and distribution partners | `partners_with` → company |
| **Products** | named products | `offers` → product |

Each fact has a confidence level: **high** (stated outright), **medium** (clearly
implied) or **low** (weakly implied). Prices are published list prices, never contract
prices.

## How it works

```mermaid
flowchart LR
    A[Startup URL] --> B[Crawler<br>up to 6 pages]
    B --> C[LLM<br>one call per company]
    C --> D[Evidence check]
    D --> E[(SQLite<br>entities · relationships · facts)]
    E --> F[API + graph UI<br>localhost:8000]
    E -. Litestream .-> G[(S3 bucket)]
```

1. **Crawl.** Fetches the homepage, then at most one page each for pricing, customers,
   about/team, Impressum and careers, matching links in English and German. It reads
   robots.txt, waits 1 second between requests, and never fetches LinkedIn or login
   pages. Logo images are kept as their alt text, so customer logos count.
2. **Extract.** Sends all pages to the LLM in one prompt. The reply must match a fixed
   schema, with one retry if it doesn't.
3. **Check.** Drops every fact whose quote isn't on the page it cites, and every person
   not found on the team page.
4. **Store.** Writes entities, relationships and facts to SQLite, matching existing
   records instead of duplicating them.

## Configuration

Set these in `.env`. Only `ANTHROPIC_API_KEY` is required.

| Variable | Default | What it does |
| --- | --- | --- |
| `ANTHROPIC_API_KEY` | | Key for the LLM |
| `LLM_MODEL` | `claude-sonnet-5-5` | Model used for extraction |
| `LLM_FALLBACKS` | `default` | Retries on another model if the first declines a request. Set empty to turn off |
| `CRAWLER_USER_AGENT` | `NetworkHiveBot/0.1 (...)` | User-Agent the crawler sends. Add a contact address if you like |
| `APP_PORT` | `8000` | Port for the UI and API |
| `DB_PATH` | `/data/hive.db` | SQLite file inside the container |
| `LITESTREAM_BUCKET` | | S3 bucket for backups. Leave empty to run without backups |
| `LITESTREAM_PATH` | `network-hive/hive.db` | Folder inside the bucket |
| `LITESTREAM_ENDPOINT` | | Leave empty for AWS. Set for R2, MinIO, B2, Hetzner and similar |
| `LITESTREAM_REGION` | `us-east-1` | Bucket region |
| `LITESTREAM_FORCE_PATH_STYLE` | `false` | `true` for most non-AWS S3 services |
| `LITESTREAM_ACCESS_KEY_ID`, `LITESTREAM_SECRET_ACCESS_KEY` | | S3 credentials |

## Bulk ingest

Put one URL per line in `urls.txt`, then:

```sh
python scripts/seed.py urls.txt --api http://localhost:8000
```

It ingests up to 3 sites at a time and prints each result as it finishes. It needs only
`httpx` (`pip install httpx`).

## API

| Method | Path | What it does |
| --- | --- | --- |
| `POST` | `/ingest` `{url}` | Crawl, extract and store one site. Returns the company with its facts, relationships, crawled pages and dropped facts |
| `POST` | `/ingest/batch` `{urls}` | Ingest many sites in the background, 3 at a time. Returns a `job_id` |
| `GET` | `/ingest/batch/{job_id}` | Progress of a batch. Kept in memory, so it's lost on restart |
| `GET` | `/entity/{id}` | One entity with its facts and relationships |
| `GET` | `/graph?category=&rel_type=&min_confidence=` | Nodes and edges in Cytoscape format |
| `PATCH` | `/fact/{id}` `{value, source_url?, evidence_snippet?, confidence?}` | Correct a fact. Marks it manual and verified |
| `GET` | `/` | The graph UI |

## Backups and restore

With `LITESTREAM_BUCKET` set, the `litestream` container copies every change to your
bucket within a second. It keeps daily snapshots for 7 days.

**Restore after losing everything.** Before the app starts, a one-shot `restore`
container checks the database volume. If it's empty and a backup exists, it restores
the latest state. On a new machine with the same `.env`, or after deleting the volume,
just start it again:

```sh
docker compose down -v
docker compose up -d
```

**Go back to a point in time**, for example to undo a bad batch:

```sh
docker compose stop app litestream
docker compose run --rm --entrypoint /bin/sh restore -c \
  "rm -f /data/hive.db /data/hive.db-wal /data/hive.db-shm && \
   litestream restore -timestamp 2026-12-01T12:00:00Z /data/hive.db"
docker compose up -d
```

**See which backups exist:**

```sh
docker compose run --rm --entrypoint litestream restore generations /data/hive.db
```

## Privacy

**What leaves your machine.** The text of the crawled pages goes to Anthropic for
extraction. If you set up backups, the database goes to your own S3 bucket. The UI loads
Cytoscape.js from the jsDelivr CDN. Nothing else is sent anywhere.

**What it crawls.** Public pages on the startup's own site only. It follows robots.txt,
waits between requests, identifies itself with a clear User-Agent, and never fetches
LinkedIn or anything behind a login.

**What it stores.** Only what the startup published about itself: names and roles from
team pages, company addresses from the Impressum, and the quotes that support each fact.

There's no login. Run it on your own machine or a private network, not the open
internet.

## FAQ

<details>
<summary><b>How do I know a fact is right?</b></summary>
<br>
Every fact and link shows the sentence it came from and a link to the page. Facts whose
quote can't be found on that page are dropped before they're stored. Confidence levels
tell you which facts were stated outright and which were inferred.
</details>

<details>
<summary><b>What happens if I ingest the same site again?</b></summary>
<br>
Nothing is duplicated. The company is matched by domain, people by name and company,
and customers and investors by name (ignoring case and endings like GmbH, AG or Inc).
Facts from the earlier crawl are replaced, except ones you've corrected by hand.
</details>

<details>
<summary><b>Why is a site missing information?</b></summary>
<br>
It reads at most 6 pages and doesn't run JavaScript, so sites that load their content
in the browser yield little text. It also only uses what the site actually says. If the
site doesn't list investors, there won't be any.
</details>

<details>
<summary><b>Can I use a different LLM?</b></summary>
<br>
Yes. <code>call_llm()</code> in <code>app/extract.py</code> is the only code that talks
to the provider. Replace it with any function that takes a prompt and a JSON schema and
returns JSON. To change only the Anthropic model, set <code>LLM_MODEL</code>.
</details>

<details>
<summary><b>Does it work without backups?</b></summary>
<br>
Yes. Leave <code>LITESTREAM_BUCKET</code> empty. The data lives on the <code>db</code>
Docker volume, and the backup containers just log that they're off and exit.
</details>

## Development

You need Python 3.12.

```sh
python3.12 -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
pytest                                  # schema, dedupe, crawl, end to end
ruff check . && ruff format --check .
DB_PATH=data/hive.db uvicorn app.api:app --reload
```

The tests need no network or API key. The crawl tests use a mocked HTTP client, and the
end-to-end test runs a saved copy of a website (`tests/fixtures/acme`) with a mocked
LLM.

| Path | What's in it |
| --- | --- |
| `app/crawl.py` | Fetches pages and extracts their text |
| `app/extract.py` | The LLM call, prompt and evidence check |
| `app/store.py` | SQLite schema, matching and graph queries |
| `app/api.py` | The FastAPI app |
| `app/models.py` | The extraction schema |
| `static/graph.html` | The graph UI (Cytoscape.js) |
| `scripts/seed.py` | Bulk ingest from a text file |

## Not built yet

Login, Postgres, a job queue, scheduled re-crawls, a headless browser for
JavaScript-heavy sites, and merging a partner stub into the same company ingested later
under its own domain. LinkedIn scraping is out of scope on purpose.
