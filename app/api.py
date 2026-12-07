"""FastAPI app: ingest URLs, read entities, serve the graph and the UI."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal

import httpx
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse

from app import crawl, extract, store
from app.models import BatchIngestRequest, FactPatch, IngestRequest, RelType

log = logging.getLogger(__name__)
STATIC = Path(__file__).resolve().parent.parent / "static"
BATCH_CONCURRENCY = 3


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    conn = store.connect()
    store.init_db(conn)
    conn.close()
    app.state.jobs = {}
    app.state.tasks = set()
    app.state.batch_sem = asyncio.Semaphore(BATCH_CONCURRENCY)
    yield
    for t in app.state.tasks:
        t.cancel()


app = FastAPI(title="Network Hive", lifespan=lifespan)
# Tests may set these to inject a mocked HTTP client and skip politeness delays.
app.state.crawl_client = None
app.state.crawl_delay = crawl.DELAY


def with_conn[R](fn: Callable[[sqlite3.Connection], R]) -> R:
    conn = store.connect()
    try:
        return fn(conn)
    finally:
        conn.close()


async def db[R](fn: Callable[[sqlite3.Connection], R]) -> R:
    return await asyncio.to_thread(with_conn, fn)


class IngestError(Exception):
    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


async def ingest_one(url: str) -> dict[str, Any]:
    client: httpx.AsyncClient | None = app.state.crawl_client
    try:
        result = await crawl.crawl(url, client=client, delay=app.state.crawl_delay)
    except crawl.CrawlError as e:
        raise IngestError(422, str(e)) from e
    try:
        extraction, dropped = await asyncio.to_thread(extract.extract, result.domain, result.pages)
    except extract.ExtractionError as e:
        raise IngestError(502, f"extraction failed: {e}") from e
    except Exception as e:  # provider errors (auth, rate limit, network)
        log.exception("LLM call failed for %s", url)
        raise IngestError(502, f"LLM call failed: {type(e).__name__}: {e}") from e

    def save(conn: sqlite3.Connection) -> dict[str, Any] | None:
        cid = store.store_extraction(conn, extraction, result.domain)
        return store.get_entity(conn, cid)

    entity = await db(save)
    assert entity is not None
    entity["crawled_pages"] = [{"url": p.url, "page_type": p.page_type} for p in result.pages]
    entity["dropped_facts"] = dropped
    return entity


@app.post("/ingest")
async def ingest(body: IngestRequest) -> dict[str, Any]:
    try:
        return await ingest_one(body.url)
    except IngestError as e:
        raise HTTPException(e.status, e.detail) from e


@app.post("/ingest/batch", status_code=202)
async def ingest_batch(body: BatchIngestRequest) -> dict[str, Any]:
    job_id = uuid.uuid4().hex[:12]
    urls = list(dict.fromkeys(u.strip() for u in body.urls if u.strip()))
    job: dict[str, Any] = {
        "job_id": job_id,
        "status": "running",
        "total": len(urls),
        "done": 0,
        "failed": 0,
        "results": [],
    }
    app.state.jobs[job_id] = job

    async def one(url: str) -> None:
        async with app.state.batch_sem:
            try:
                entity = await ingest_one(url)
                job["results"].append({"url": url, "entity_id": entity["id"]})
                job["done"] += 1
            except Exception as e:
                detail = e.detail if isinstance(e, IngestError) else repr(e)
                job["results"].append({"url": url, "error": detail})
                job["failed"] += 1

    async def run() -> None:
        await asyncio.gather(*(one(u) for u in urls))
        job["status"] = "finished"

    task = asyncio.create_task(run())
    app.state.tasks.add(task)
    task.add_done_callback(app.state.tasks.discard)
    return {"job_id": job_id, "total": len(urls), "status": "running"}


@app.get("/ingest/batch/{job_id}")
async def batch_status(job_id: str) -> dict[str, Any]:
    job = app.state.jobs.get(job_id)
    if job is None:
        raise HTTPException(404, "unknown job")
    return job


@app.get("/entity/{entity_id}")
async def get_entity(entity_id: int) -> dict[str, Any]:
    entity = await db(lambda c: store.get_entity(c, entity_id))
    if entity is None:
        raise HTTPException(404, "entity not found")
    return entity


@app.get("/graph")
async def get_graph(
    category: str | None = None,
    rel_type: RelType | None = None,
    min_confidence: Literal["low", "medium", "high"] | None = Query(default=None),
) -> dict[str, Any]:
    return await db(lambda c: store.graph(c, category or None, rel_type, min_confidence))


@app.patch("/fact/{fact_id}")
async def patch_fact(fact_id: int, body: FactPatch) -> dict[str, Any]:
    fact = await db(lambda c: store.patch_fact(c, fact_id, body))
    if fact is None:
        raise HTTPException(404, "fact not found")
    return fact


@app.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/", include_in_schema=False)
async def index() -> FileResponse:
    return FileResponse(STATIC / "graph.html")
