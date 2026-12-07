"""SQLite storage: schema, idempotent upserts, dedupe and graph queries.

Dedupe works through `entities.dedupe_key` (UNIQUE):
  company       company:<domain>          (partners without a domain: company:name:<norm>)
  person        person:<lower name>|<company id>
  customer_org  org:<norm>
  investor      investor:<norm>
  location      loc:<lower city>
  product       product:<company id>:<norm>
Relationships are unique on (source_id, type, target_id).

Manual or verified data is never overwritten by a re-ingest.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import unicodedata
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.models import CONFIDENCE_RANK, EntityType, Evidence, Extraction, FactPatch, RelType

SCHEMA = """
CREATE TABLE IF NOT EXISTS entities (
    id          INTEGER PRIMARY KEY,
    type        TEXT NOT NULL CHECK (type IN
                  ('company','person','product','investor','location','customer_org')),
    name        TEXT NOT NULL,
    domain      TEXT,
    dedupe_key  TEXT NOT NULL UNIQUE,
    attrs_json  TEXT NOT NULL DEFAULT '{}',
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS entities_type ON entities(type);

CREATE TABLE IF NOT EXISTS relationships (
    id               INTEGER PRIMARY KEY,
    source_id        INTEGER NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
    type             TEXT NOT NULL CHECK (type IN ('founded_by','works_at','sells_to',
                       'invested_in','located_in','partners_with','offers')),
    target_id        INTEGER NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
    evidence_url     TEXT,
    evidence_snippet TEXT,
    confidence       TEXT CHECK (confidence IN ('high','medium','low')),
    origin           TEXT NOT NULL DEFAULT 'ai' CHECK (origin IN ('ai','manual')),
    verified         INTEGER NOT NULL DEFAULT 0,
    valid_from       TEXT,
    last_verified_at TEXT,
    UNIQUE (source_id, type, target_id)
);
CREATE INDEX IF NOT EXISTS rel_target ON relationships(target_id);

CREATE TABLE IF NOT EXISTS facts (
    id               INTEGER PRIMARY KEY,
    entity_id        INTEGER NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
    field            TEXT NOT NULL,
    value_json       TEXT NOT NULL,
    source_url       TEXT,
    evidence_snippet TEXT,
    confidence       TEXT CHECK (confidence IN ('high','medium','low')),
    origin           TEXT NOT NULL DEFAULT 'ai' CHECK (origin IN ('ai','manual')),
    verified         INTEGER NOT NULL DEFAULT 0,
    extracted_at     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS facts_entity_field ON facts(entity_id, field);
"""

LEGAL_SUFFIXES = {
    "gmbh", "ag", "se", "kg", "ug", "ohg", "gbr", "ev", "inc", "incorporated", "ltd",
    "limited", "llc", "plc", "corp", "corporation", "co", "sa", "sas", "sarl", "bv", "nv",
    "oy", "ab", "as", "aps", "spa", "srl", "kgaa", "haftungsbeschrankt", "mbh",
}  # fmt: skip


def db_path() -> str:
    return os.environ.get("DB_PATH", "data/hive.db")


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def connect(path: str | None = None) -> sqlite3.Connection:
    path = path or db_path()
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=5.0, check_same_thread=False, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.rollback()
        raise
    else:
        conn.commit()


# ---- normalisation -------------------------------------------------------------------


def _ascii_fold(s: str) -> str:
    s = s.replace("ß", "ss")
    return unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()


def norm_name(name: str) -> str:
    """Normalise an organisation name: 'ACME Robotics GmbH.' -> 'acme robotics'."""
    words = re.sub(r"[^a-z0-9]+", " ", _ascii_fold(name).casefold()).split()
    while len(words) > 1 and words[-1] in LEGAL_SUFFIXES:
        words.pop()
    return " ".join(words)


def norm_person(name: str) -> str:
    return " ".join(name.casefold().split())


def company_key(domain: str) -> str:
    return f"company:{domain.lower()}"


def person_key(name: str, company_id: int) -> str:
    return f"person:{norm_person(name)}|{company_id}"


def org_key(name: str) -> str:
    return f"org:{norm_name(name)}"


def investor_key(name: str) -> str:
    return f"investor:{norm_name(name)}"


def location_key(city: str) -> str:
    return f"loc:{' '.join(_ascii_fold(city).casefold().split())}"


def product_key(name: str, company_id: int) -> str:
    return f"product:{company_id}:{norm_name(name)}"


# ---- writes --------------------------------------------------------------------------


def upsert_entity(
    conn: sqlite3.Connection,
    type_: EntityType,
    name: str,
    key: str,
    domain: str | None = None,
    attrs: dict[str, Any] | None = None,
    update_name: bool = False,
) -> int:
    """Insert or update an entity by dedupe_key; returns its id. attrs are merged."""
    ts = now()
    row = conn.execute("SELECT id, attrs_json FROM entities WHERE dedupe_key=?", (key,)).fetchone()
    if row is None:
        cur = conn.execute(
            "INSERT INTO entities(type,name,domain,dedupe_key,attrs_json,created_at,updated_at)"
            " VALUES (?,?,?,?,?,?,?)",
            (type_, name, domain, key, json.dumps(attrs or {}), ts, ts),
        )
        return int(cur.lastrowid or 0)
    merged = {**json.loads(row["attrs_json"]), **(attrs or {})}
    conn.execute(
        "UPDATE entities SET attrs_json=?, updated_at=?,"
        " domain=COALESCE(?, domain), name=CASE WHEN ? THEN ? ELSE name END WHERE id=?",
        (json.dumps(merged), ts, domain, update_name, name, row["id"]),
    )
    return int(row["id"])


def upsert_relationship(
    conn: sqlite3.Connection,
    source_id: int,
    type_: RelType,
    target_id: int,
    ev: Evidence | None = None,
    origin: str = "ai",
) -> int:
    ts = now()
    url, snippet, conf = (ev.source_url, ev.evidence_snippet, ev.confidence) if ev else (None,) * 3
    row = conn.execute(
        "SELECT id, origin, verified FROM relationships"
        " WHERE source_id=? AND type=? AND target_id=?",
        (source_id, type_, target_id),
    ).fetchone()
    if row is None:
        cur = conn.execute(
            "INSERT INTO relationships(source_id,type,target_id,evidence_url,evidence_snippet,"
            "confidence,origin,verified,valid_from,last_verified_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (source_id, type_, target_id, url, snippet, conf, origin, int(origin == "manual"),
             ts, ts),
        )  # fmt: skip
        return int(cur.lastrowid or 0)
    if row["origin"] == "manual" or row["verified"]:
        conn.execute("UPDATE relationships SET last_verified_at=? WHERE id=?", (ts, row["id"]))
    else:
        conn.execute(
            "UPDATE relationships SET evidence_url=?, evidence_snippet=?, confidence=?,"
            " last_verified_at=? WHERE id=?",
            (url, snippet, conf, ts, row["id"]),
        )
    return int(row["id"])


class _FactWriter:
    """Writes AI facts for one entity, replacing its previous AI facts field by field.

    Fields that already hold a manual or verified fact are left alone.
    """

    def __init__(self, conn: sqlite3.Connection, entity_id: int) -> None:
        self.conn = conn
        self.entity_id = entity_id
        self.protected = {
            r["field"]
            for r in conn.execute(
                "SELECT DISTINCT field FROM facts"
                " WHERE entity_id=? AND (origin='manual' OR verified)",
                (entity_id,),
            )
        }
        self.cleared: set[str] = set()

    def add(self, field: str, value: Any, ev: Evidence | None) -> None:
        if field in self.protected:
            return
        if field not in self.cleared:
            self.conn.execute(
                "DELETE FROM facts WHERE entity_id=? AND field=? AND origin='ai' AND NOT verified",
                (self.entity_id, field),
            )
            self.cleared.add(field)
        self.conn.execute(
            "INSERT INTO facts(entity_id,field,value_json,source_url,evidence_snippet,confidence,"
            "origin,verified,extracted_at) VALUES (?,?,?,?,?,?,'ai',0,?)",
            (
                self.entity_id,
                field,
                json.dumps(value),
                ev.source_url if ev else None,
                ev.evidence_snippet if ev else None,
                ev.confidence if ev else None,
                now(),
            ),
        )


def store_extraction(conn: sqlite3.Connection, ex: Extraction, domain: str) -> int:
    """Persist one extraction as entities, relationships and facts. Returns the company id."""
    c = ex.company
    with transaction(conn):
        attrs: dict[str, Any] = {}
        if c.category:
            attrs["category"] = c.category.value
        if c.one_liner:
            attrs["one_liner"] = c.one_liner.value
        if ex.place.hq_city:
            attrs["hq_city"] = ex.place.hq_city.value
        if ex.pricing.pricing_url:
            attrs["pricing_url"] = ex.pricing.pricing_url
        cid = upsert_entity(
            conn, "company", c.name.value, company_key(domain), domain, attrs, update_name=True
        )

        facts = _FactWriter(conn, cid)
        facts.add("company.name", c.name.value, c.name)
        for fname, item in [
            ("company.one_liner", c.one_liner),
            ("company.category", c.category),
            ("company.stage", c.stage),
            ("company.founded_year", c.founded_year),
            ("customers.segment", ex.customers.segment),
            ("buyer", ex.buyer),
            ("pricing.model", ex.pricing.model),
            ("pricing.free_tier", ex.pricing.free_tier),
            ("place.hq_city", ex.place.hq_city),
            ("place.address", ex.place.address),
        ]:
            if item is not None:
                facts.add(fname, item.value, item)
        if ex.pricing.lowest_paid_price is not None:
            p = ex.pricing.lowest_paid_price
            # Published list price only. Never a negotiated contract price.
            facts.add("pricing.list_price", p.value.model_dump(), p)
        for u in ex.users:
            facts.add("users", u.value, u)
        for m in ex.place.markets_served:
            facts.add("place.markets_served", m.value, m)

        for person in ex.people:
            pid = upsert_entity(
                conn,
                "person",
                person.name,
                person_key(person.name, cid),
                attrs={"role": person.role},
            )
            upsert_relationship(conn, pid, "works_at", cid, person)
            if person.is_founder:
                upsert_relationship(conn, cid, "founded_by", pid, person)

        for org in ex.customers.orgs:
            if not norm_name(org.name):
                continue
            oid = upsert_entity(conn, "customer_org", org.name, org_key(org.name))
            upsert_relationship(conn, cid, "sells_to", oid, org)

        for inv in ex.investors:
            iid = upsert_entity(conn, "investor", inv.name, investor_key(inv.name))
            upsert_relationship(conn, iid, "invested_in", cid, inv)

        for partner in ex.partners:
            key = f"company:name:{norm_name(partner.name)}"
            existing = conn.execute(
                "SELECT id FROM entities WHERE type='company' AND lower(name)=lower(?)",
                (partner.name,),
            ).fetchone()
            pid = (
                int(existing["id"])
                if existing
                else upsert_entity(conn, "company", partner.name, key, attrs={"partner": True})
            )
            if pid != cid:
                upsert_relationship(conn, cid, "partners_with", pid, partner)

        for prod in ex.products:
            prid = upsert_entity(
                conn,
                "product",
                prod.name,
                product_key(prod.name, cid),
                attrs={"description": prod.description} if prod.description else None,
            )
            upsert_relationship(conn, cid, "offers", prid, prod)

        if ex.place.hq_city:
            hq = ex.place.hq_city
            lid = upsert_entity(conn, "location", hq.value, location_key(hq.value))
            upsert_relationship(conn, cid, "located_in", lid, hq)
        for office in ex.place.other_offices:
            lid = upsert_entity(conn, "location", office.value, location_key(office.value))
            upsert_relationship(conn, cid, "located_in", lid, office)
    return cid


def patch_fact(conn: sqlite3.Connection, fact_id: int, patch: FactPatch) -> dict | None:
    """Manual correction: replaces the value and marks the fact manual + verified."""
    with transaction(conn):
        row = conn.execute("SELECT * FROM facts WHERE id=?", (fact_id,)).fetchone()
        if row is None:
            return None
        conn.execute(
            "UPDATE facts SET value_json=?, source_url=COALESCE(?, source_url),"
            " evidence_snippet=COALESCE(?, evidence_snippet), confidence=?, origin='manual',"
            " verified=1, extracted_at=? WHERE id=?",
            (
                json.dumps(patch.value),
                patch.source_url,
                patch.evidence_snippet,
                patch.confidence,
                now(),
                fact_id,
            ),
        )
    return _fact(conn.execute("SELECT * FROM facts WHERE id=?", (fact_id,)).fetchone())


# ---- reads ---------------------------------------------------------------------------


def _entity(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    d["attrs"] = json.loads(d.pop("attrs_json"))
    d.pop("dedupe_key", None)
    return d


def _fact(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    d["value"] = json.loads(d.pop("value_json"))
    d["verified"] = bool(d["verified"])
    return d


def get_entity(conn: sqlite3.Connection, entity_id: int) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM entities WHERE id=?", (entity_id,)).fetchone()
    if row is None:
        return None
    out = _entity(row)
    out["facts"] = [
        _fact(r)
        for r in conn.execute(
            "SELECT * FROM facts WHERE entity_id=? ORDER BY field, id", (entity_id,)
        )
    ]
    rels = conn.execute(
        """
        SELECT r.*, CASE WHEN r.source_id=:id THEN 'out' ELSE 'in' END AS direction,
               o.id AS other_id, o.name AS other_name, o.type AS other_type
        FROM relationships r
        JOIN entities o ON o.id = CASE WHEN r.source_id=:id THEN r.target_id ELSE r.source_id END
        WHERE r.source_id=:id OR r.target_id=:id
        ORDER BY r.type, o.name
        """,
        {"id": entity_id},
    ).fetchall()
    out["relationships"] = [{**dict(r), "verified": bool(r["verified"])} for r in rels]
    return out


def find_company_by_domain(conn: sqlite3.Connection, domain: str) -> int | None:
    row = conn.execute(
        "SELECT id FROM entities WHERE dedupe_key=?", (company_key(domain),)
    ).fetchone()
    return int(row["id"]) if row else None


def graph(
    conn: sqlite3.Connection,
    category: str | None = None,
    rel_type: str | None = None,
    min_confidence: str | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Return {nodes, edges} in Cytoscape's elements format.

    category keeps companies of that category and everything directly linked to them.
    rel_type and min_confidence filter edges; nodes left without edges are dropped,
    except companies.
    """
    entities = {r["id"]: _entity(r) for r in conn.execute("SELECT * FROM entities")}
    edges = [dict(r) for r in conn.execute("SELECT * FROM relationships")]

    if rel_type:
        edges = [e for e in edges if e["type"] == rel_type]
    if min_confidence in CONFIDENCE_RANK:
        floor = CONFIDENCE_RANK[min_confidence]
        edges = [
            e
            for e in edges
            if e["verified"] or CONFIDENCE_RANK.get(e["confidence"] or "low", 0) >= floor
        ]
    if category:
        anchors = {
            i
            for i, e in entities.items()
            if e["type"] == "company" and e["attrs"].get("category") == category
        }
        edges = [e for e in edges if e["source_id"] in anchors or e["target_id"] in anchors]
        keep = anchors | {e["source_id"] for e in edges} | {e["target_id"] for e in edges}
    else:
        keep = {e["source_id"] for e in edges} | {e["target_id"] for e in edges}
        keep |= {
            i
            for i, e in entities.items()
            if e["type"] == "company" and not e["attrs"].get("partner")
        }

    degree: dict[int, int] = {}
    for e in edges:
        degree[e["source_id"]] = degree.get(e["source_id"], 0) + 1
        degree[e["target_id"]] = degree.get(e["target_id"], 0) + 1

    nodes = [
        {
            "data": {
                "id": f"n{i}",
                "entity_id": i,
                "label": entities[i]["name"],
                "type": entities[i]["type"],
                "category": entities[i]["attrs"].get("category"),
                "degree": degree.get(i, 0),
            }
        }
        for i in sorted(keep)
        if i in entities
    ]
    cy_edges = [
        {
            "data": {
                "id": f"e{e['id']}",
                "source": f"n{e['source_id']}",
                "target": f"n{e['target_id']}",
                "type": e["type"],
                "confidence": e["confidence"],
                "verified": bool(e["verified"]),
                "origin": e["origin"],
                "evidence_url": e["evidence_url"],
                "evidence_snippet": e["evidence_snippet"],
            }
        }
        for e in edges
    ]
    return {"nodes": nodes, "edges": cy_edges}
