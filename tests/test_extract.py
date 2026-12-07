import json
from pathlib import Path

import pytest

from app import extract
from app.models import Page

FIX = Path(__file__).parent / "fixtures" / "acme"
LLM_JSON = (FIX / "llm_response.json").read_text()

PAGES = [
    Page(url="https://acme.ai/", page_type="home",
         text="Acme AI builds AI agents. [img: Siemens] Backed by Point Nine Capital."),
    Page(url="https://acme.ai/team", page_type="about", text="Jane Doe – Co-founder & CEO"),
    Page(url="https://acme.ai/impressum", page_type="imprint",
         text="Acme AI GmbH Geschäftsführer: Jane Doe"),
]  # fmt: skip

EV = {"source_url": "https://acme.ai/", "confidence": "high"}


def small(**over) -> str:
    data = {
        "company": {"name": {**EV, "value": "Acme AI", "evidence_snippet": "Acme AI builds"}},
        "investors": [
            {**EV, "name": "Point Nine Capital", "evidence_snippet": "by Point Nine Capital"},
            {**EV, "name": "Sequoia", "evidence_snippet": "Backed by Sequoia"},
        ],
        "people": [
            {"name": "Jane Doe", "role": "CEO", "is_founder": True, "confidence": "high",
             "source_url": "https://acme.ai/team/", "evidence_snippet": "Jane Doe - Co-founder"},
            {"name": "Jane Doe", "role": "MD", "is_founder": False, "confidence": "high",
             "source_url": "https://acme.ai/impressum", "evidence_snippet": "Jane Doe"},
        ],
        "customers": {"orgs": [{**EV, "name": "Siemens", "evidence_snippet": "[img: Siemens]"}]},
        "pricing": {"pricing_url": "https://acme.ai/made-up-pricing"},
    }  # fmt: skip
    data.update(over)
    return json.dumps(data)


def test_snippet_matching_tolerates_whitespace_case_quotes_and_elisions():
    text = "We’re  Acme.\nWe build   AI agents – fast. Backed by Point Nine."
    assert extract.snippet_in_text("we're acme. we build ai agents - fast", text)
    assert extract.snippet_in_text("We build AI agents ... Point Nine", text)
    assert not extract.snippet_in_text("Backed by Sequoia", text)
    assert not extract.snippet_in_text("...", text)


def test_unsupported_facts_dropped(monkeypatch):
    monkeypatch.setattr(extract, "call_llm", lambda *a: small())
    ex, dropped = extract.extract("acme.ai", PAGES)
    assert ex.company.domain == "acme.ai"
    assert [i.name for i in ex.investors] == ["Point Nine Capital"]
    # Person from the imprint is dropped; the team-page one is kept (trailing slash ok).
    assert [(p.name, p.role) for p in ex.people] == [("Jane Doe", "CEO")]
    assert [c.name for c in ex.customers.orgs] == ["Siemens"]
    assert ex.pricing.pricing_url is None
    assert any("Sequoia" in d or "investors[1]" in d for d in dropped)


def test_retry_once_on_invalid_output(monkeypatch):
    calls: list[str] = []

    def fake(system, user, schema):
        calls.append(user)
        return '{"company": {}}' if len(calls) == 1 else small()

    monkeypatch.setattr(extract, "call_llm", fake)
    ex, _ = extract.extract("acme.ai", PAGES)
    assert ex.company.name.value == "Acme AI"
    assert len(calls) == 2 and "failed validation" in calls[1]


def test_gives_up_after_second_invalid_output(monkeypatch):
    calls: list[int] = []

    def fake(*a):
        calls.append(1)
        return "not json"

    monkeypatch.setattr(extract, "call_llm", fake)
    with pytest.raises(extract.ExtractionError):
        extract.extract("acme.ai", PAGES)
    assert len(calls) == 2


def test_prompt_contains_all_pages_and_schema_is_api_compatible():
    prompt = extract.build_prompt("acme.ai", PAGES)
    assert all(f"url={p.url}" in prompt for p in PAGES)
    import anthropic

    schema = anthropic.transform_schema(extract.Extraction.model_json_schema())

    def keys(o):
        if isinstance(o, dict):
            for k, v in o.items():
                yield k
                yield from keys(v)
        elif isinstance(o, list):
            for v in o:
                yield from keys(v)

    assert not {"maxLength", "pattern", "minLength"} & set(keys(schema))


def test_fixture_llm_response_is_valid():
    extract.Extraction.model_validate_json(LLM_JSON)
