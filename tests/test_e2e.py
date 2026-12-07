"""End to end: saved HTML fixture site + mocked LLM -> API -> SQLite -> graph."""

import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import api, extract
from tests.sitemock import mock_client

LLM_JSON = (Path(__file__).parent / "fixtures" / "acme" / "llm_response.json").read_text()


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "hive.db"))
    prompts: list[str] = []

    def fake_llm(system, user, schema):
        prompts.append(user)
        return LLM_JSON

    monkeypatch.setattr(extract, "call_llm", fake_llm)
    requested: list[str] = []
    api.app.state.crawl_client = mock_client(requested)
    api.app.state.crawl_delay = 0
    with TestClient(api.app) as c:
        c.prompts = prompts
        c.requested = requested
        yield c
    api.app.state.crawl_client = None
    api.app.state.crawl_delay = 1.0


def counts(client):
    g = client.get("/graph").json()
    return len(g["nodes"]), len(g["edges"])


def test_ingest_builds_connected_company_node(client):
    r = client.post("/ingest", json={"url": "https://www.acme.ai"})
    assert r.status_code == 200, r.text
    company = r.json()
    assert company["type"] == "company" and company["domain"] == "acme.ai"
    assert company["name"] == "Acme AI"

    # One LLM call with every crawled page in the prompt.
    assert len(client.prompts) == 1
    for page in company["crawled_pages"]:
        assert f"url={page['url']}" in client.prompts[0]

    rels = {(r["type"], r["other_name"]) for r in company["relationships"]}
    assert {("founded_by", "Jane Doe"), ("founded_by", "Max Mustermann")} <= rels
    assert ("works_at", "Erika Musterfrau") in rels
    assert {("sells_to", "Siemens"), ("sells_to", "BVG"), ("sells_to", "Zalando")} <= rels
    assert {("invested_in", "Point Nine Capital"), ("invested_in", "Cherry Ventures")} <= rels
    assert {("located_in", "Berlin"), ("located_in", "Munich")} <= rels
    assert ("partners_with", "Salesforce") in rels

    # The made-up investor and the imprint-only "person" were dropped.
    assert ("invested_in", "Sequoia Capital") not in rels
    assert any("investors[2]" in d for d in company["dropped_facts"])

    # Every relationship and fact has a source and an evidence snippet.
    assert all(r["evidence_url"] and r["evidence_snippet"] for r in company["relationships"])
    fields = {f["field"]: f for f in company["facts"]}
    assert fields["pricing.list_price"]["value"] == {
        "amount": 49.0,
        "currency": "EUR",
        "period": "month",
    }
    assert fields["pricing.list_price"]["source_url"] == "https://acme.ai/pricing"
    assert fields["buyer"]["confidence"] == "medium"

    g = client.get("/graph").json()
    node = next(n for n in g["nodes"] if n["data"]["entity_id"] == company["id"])
    assert node["data"]["category"] == "agents" and node["data"]["degree"] >= 10


def test_ingest_twice_creates_no_duplicates(client):
    first = client.post("/ingest", json={"url": "acme.ai"}).json()
    before = counts(client)
    second = client.post("/ingest", json={"url": "https://acme.ai/pricing"}).json()
    assert second["id"] == first["id"]
    assert counts(client) == before
    assert len(second["facts"]) == len(first["facts"])


def test_patch_fact_is_manual_and_survives_reingest(client):
    company = client.post("/ingest", json={"url": "acme.ai"}).json()
    fact = next(f for f in company["facts"] if f["field"] == "buyer")
    r = client.patch(f"/fact/{fact['id']}", json={"value": "COO"})
    assert r.status_code == 200
    assert r.json()["origin"] == "manual" and r.json()["verified"] is True
    again = client.post("/ingest", json={"url": "acme.ai"}).json()
    buyers = [f["value"] for f in again["facts"] if f["field"] == "buyer"]
    assert buyers == ["COO"]
    assert client.patch("/fact/999999", json={"value": 1}).status_code == 404


def test_graph_filters_via_api(client):
    client.post("/ingest", json={"url": "acme.ai"})
    g = client.get("/graph", params={"rel_type": "invested_in"}).json()
    assert {e["data"]["type"] for e in g["edges"]} == {"invested_in"}
    assert client.get("/graph", params={"category": "infra"}).json()["edges"] == []
    assert client.get("/graph", params={"rel_type": "bogus"}).status_code == 422


def test_batch_ingest(client):
    r = client.post("/ingest/batch", json={"urls": ["acme.ai", "www.acme.ai", "nosuchsite.test"]})
    assert r.status_code == 202
    job_id = r.json()["job_id"]
    for _ in range(100):
        job = client.get(f"/ingest/batch/{job_id}").json()
        if job["status"] == "finished":
            break
        time.sleep(0.05)
    assert job["status"] == "finished"
    assert job["done"] == 2 and job["failed"] == 1
    ids = {r.get("entity_id") for r in job["results"] if "entity_id" in r}
    assert len(ids) == 1  # both acme URLs resolve to the same company


def test_unreachable_site_returns_422(client):
    r = client.post("/ingest", json={"url": "nosuchsite.test"})
    assert r.status_code == 422


def test_entity_404_and_index(client):
    assert client.get("/entity/12345").status_code == 404
    r = client.get("/")
    assert r.status_code == 200 and "cytoscape" in r.text.lower()
