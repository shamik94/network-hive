from app import store
from app.models import Extraction, FactPatch

URL = "https://acme.ai/"


def ev(snippet="Acme", conf="high", url=URL):
    return {"source_url": url, "evidence_snippet": snippet, "confidence": conf}


def sample(**over) -> Extraction:
    data = {
        "company": {
            "name": {**ev(), "value": "Acme AI"},
            "category": {**ev(), "value": "agents"},
        },
        "users": [{**ev(), "value": "Support agents"}],
        "customers": {"orgs": [{**ev(), "name": "Siemens AG"}, {**ev(), "name": "BVG"}]},
        "pricing": {
            "lowest_paid_price": {
                **ev("from €29/month"),
                "value": {"amount": 29, "currency": "EUR", "period": "month"},
            }
        },
        "place": {"hq_city": {**ev(), "value": "Berlin"}},
        "people": [{**ev(), "name": "Jane Doe", "role": "CEO", "is_founder": True}],
        "investors": [{**ev(), "name": "Point Nine Capital"}],
        "partners": [{**ev(), "name": "Salesforce", "kind": "integration"}],
    }
    data.update(over)
    return Extraction.model_validate(data)


def counts(conn):
    q = lambda t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]  # noqa: E731
    return q("entities"), q("relationships"), q("facts")


def test_init_is_idempotent_and_pragmas_set(conn):
    store.init_db(conn)
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1


def test_norm_name_strips_legal_suffixes_and_punctuation():
    assert store.norm_name("Siemens AG") == "siemens"
    assert store.norm_name("ACME Robotics GmbH.") == "acme robotics"
    assert store.norm_name("Müller & Söhne GmbH & Co. KG") == "muller sohne"
    assert store.norm_name("AG") == "ag"  # a bare suffix is kept, not emptied


def test_store_builds_graph(conn):
    cid = store.store_extraction(conn, sample(), "acme.ai")
    ent = store.get_entity(conn, cid)
    rel_types = sorted(r["type"] for r in ent["relationships"])
    assert rel_types == [
        "founded_by", "invested_in", "located_in", "partners_with",
        "sells_to", "sells_to", "works_at",
    ]  # fmt: skip
    price = next(f for f in ent["facts"] if f["field"] == "pricing.list_price")
    assert price["value"] == {"amount": 29.0, "currency": "EUR", "period": "month"}
    assert price["evidence_snippet"] == "from €29/month"


def test_reingest_creates_no_duplicates(conn):
    store.store_extraction(conn, sample(), "acme.ai")
    before = counts(conn)
    store.store_extraction(conn, sample(), "acme.ai")
    assert counts(conn) == before


def test_customer_orgs_dedupe_by_normalised_name_across_companies(conn):
    store.store_extraction(conn, sample(), "acme.ai")
    other = sample(
        company={"name": {**ev(), "value": "Beta"}},
        customers={"orgs": [{**ev(), "name": "SIEMENS"}]},
        people=[],
    )
    store.store_extraction(conn, other, "beta.ai")
    orgs = conn.execute("SELECT name FROM entities WHERE type='customer_org'").fetchall()
    assert sorted(r[0] for r in orgs) == ["BVG", "Siemens AG"]


def test_people_dedupe_by_name_and_company(conn):
    store.store_extraction(conn, sample(), "acme.ai")
    store.store_extraction(
        conn,
        sample(people=[{**ev(), "name": "  jane  DOE", "role": "CEO", "is_founder": True}]),
        "acme.ai",
    )
    assert conn.execute("SELECT COUNT(*) FROM entities WHERE type='person'").fetchone()[0] == 1
    # Same name at another company is a different person entity.
    store.store_extraction(conn, sample(company={"name": {**ev(), "value": "B"}}), "b.ai")
    assert conn.execute("SELECT COUNT(*) FROM entities WHERE type='person'").fetchone()[0] == 2


def test_companies_dedupe_by_domain(conn):
    a = store.store_extraction(conn, sample(), "acme.ai")
    b = store.store_extraction(conn, sample(company={"name": {**ev(), "value": "Acme"}}), "acme.ai")
    assert a == b
    assert store.get_entity(conn, a)["name"] == "Acme"


def test_manual_fact_survives_reingest(conn):
    cid = store.store_extraction(conn, sample(), "acme.ai")
    fact = next(f for f in store.get_entity(conn, cid)["facts"] if f["field"] == "users")
    patched = store.patch_fact(conn, fact["id"], FactPatch(value="Ops teams"))
    assert patched["origin"] == "manual" and patched["verified"] is True
    store.store_extraction(conn, sample(), "acme.ai")
    users = [f for f in store.get_entity(conn, cid)["facts"] if f["field"] == "users"]
    assert [u["value"] for u in users] == ["Ops teams"]


def test_stale_ai_facts_replaced(conn):
    cid = store.store_extraction(conn, sample(), "acme.ai")
    store.store_extraction(conn, sample(users=[{**ev(), "value": "Developers"}]), "acme.ai")
    users = [f["value"] for f in store.get_entity(conn, cid)["facts"] if f["field"] == "users"]
    assert users == ["Developers"]


def test_graph_filters(conn):
    store.store_extraction(conn, sample(), "acme.ai")
    g = store.graph(conn)
    assert len(g["edges"]) == 7
    assert {n["data"]["type"] for n in g["nodes"]} >= {"company", "person", "investor"}
    only = store.graph(conn, rel_type="sells_to")
    assert {e["data"]["type"] for e in only["edges"]} == {"sells_to"}
    assert store.graph(conn, category="infra")["edges"] == []
    assert len(store.graph(conn, category="agents")["edges"]) == 7
    low = sample(investors=[{**ev(conf="low"), "name": "Angel X"}])
    store.store_extraction(conn, low, "acme.ai")
    names = {n["data"]["label"] for n in store.graph(conn, min_confidence="medium")["nodes"]}
    assert "Angel X" not in names
