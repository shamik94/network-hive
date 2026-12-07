"""LLM extraction: all crawled pages of one company -> one validated `Extraction`.

`call_llm` is the only provider-specific code; swap it to change providers.
After validation every fact's evidence is checked against the crawled text, and facts
whose snippet is not actually on the cited page are dropped ("never guess").
"""

from __future__ import annotations

import json
import logging
import os
import re
import unicodedata
from functools import cache
from typing import Any

from pydantic import BaseModel, ValidationError

from app.models import Evidence, Extraction, Page

log = logging.getLogger(__name__)

DEFAULT_MODEL = "claude-sonnet-5-5"
PEOPLE_PAGE_TYPES = {"about"}


class ExtractionError(Exception):
    pass


# ---- provider wrapper ----------------------------------------------------------------


@cache
def _anthropic_client() -> Any:
    import anthropic

    return anthropic.Anthropic()  # reads ANTHROPIC_API_KEY


def call_llm(system: str, user: str, json_schema: dict[str, Any]) -> str:
    """Send one prompt and return JSON text that follows `json_schema`.

    This is the only function that knows about the LLM provider. The schema is
    included in the prompt instead of `output_config.format`: the full Pydantic
    schema is large enough for constrained decoding to hit Anthropic's compiled
    grammar limit, while local Pydantic validation still enforces correctness.
    """
    client = _anthropic_client()
    kwargs: dict[str, Any] = {}
    fallback = os.environ.get("LLM_FALLBACKS", "default").strip()
    if fallback:
        # Server-side fallback to another model if the primary declines the request.
        kwargs = {"betas": ["server-side-fallback-2026-07-01"], "fallbacks": fallback}
    schema_text = json.dumps(json_schema, separators=(",", ":"), ensure_ascii=False)
    resp = client.beta.messages.create(
        model=os.environ.get("LLM_MODEL", DEFAULT_MODEL),
        max_tokens=16000,
        system=system,
        messages=[
            {
                "role": "user",
                "content": (
                    f"{user}\n\nReturn only valid JSON that conforms to this JSON Schema. "
                    f"Do not wrap it in Markdown.\n{schema_text}"
                ),
            }
        ],
        **kwargs,
    )
    if resp.stop_reason in ("refusal", "max_tokens"):
        raise ExtractionError(f"LLM stopped early: {resp.stop_reason}")
    text = "".join(b.text for b in resp.content if b.type == "text")
    if not text:
        raise ExtractionError("LLM returned no text")
    return text


# ---- prompt --------------------------------------------------------------------------

SYSTEM_PROMPT = """\
You extract structured facts about one startup from the text of its own website.

Rules:
- Use only what the pages say. If a fact is not stated, use null (or an empty list).
  Do not guess, and do not use outside knowledge about the company.
- Every fact needs source_url (exactly one of the page URLs given), evidence_snippet
  (a verbatim quote of at most 200 characters copied from that page, which supports the
  fact) and confidence:
  high = stated explicitly; medium = clearly implied; low = weakly implied.
- category is your classification of the product (infra, agents, devtools, vertical_ai,
  data, genai_apps, other); its evidence is the sentence that describes the product.
- customers.orgs: organisations named as customers, including logos shown as
  "[img: Name]" under headings such as "Trusted by" or "Our customers", and case studies.
  Do not list integrations, investors or press mentions as customers.
- people: founders and executives listed on the team/about page only.
- buyer: the role that typically buys, only if the site makes it inferable.
- pricing: lowest_paid_price is the cheapest published paid list price
  (amount, ISO 4217 currency, period). Free plans set free_tier, not a price.
  pricing_url is the pricing page URL if one was given.
- place: prefer the imprint (Impressum) for the address.
- partners: named integration or distribution partners.
- products: named products or product lines the company sells.
- Leave company.domain null.
"""


def build_prompt(domain: str, pages: list[Page]) -> str:
    parts = [f"Company website: {domain}\n"]
    for p in pages:
        parts.append(f"=== PAGE url={p.url} type={p.page_type} ===\n{p.text}\n")
    parts.append("Return the extraction as JSON.")
    return "\n".join(parts)


# ---- evidence check ------------------------------------------------------------------

_PUNCT = str.maketrans({"’": "'", "‘": "'", "“": '"', "”": '"', "–": "-", "—": "-", " ": " "})


def _norm_text(s: str) -> str:
    s = unicodedata.normalize("NFKC", s).translate(_PUNCT).casefold()
    return re.sub(r"\s+", " ", s).strip()


def _norm_url(u: str) -> str:
    return u.strip().rstrip("/").lower()


def snippet_in_text(snippet: str, text: str) -> bool:
    """True if the snippet (allowing '...' elisions) occurs in the text."""
    norm = _norm_text(text)
    pieces = [p.strip() for p in re.split(r"\.\.\.|…", _norm_text(snippet)) if p.strip()]
    return bool(pieces) and all(p in norm for p in pieces)


class _Verifier:
    def __init__(self, pages: list[Page]) -> None:
        self.pages = {_norm_url(p.url): p for p in pages}
        self.dropped: list[str] = []

    def ok(self, ev: Evidence, path: str) -> bool:
        page = self.pages.get(_norm_url(ev.source_url))
        if page is None:
            self.dropped.append(f"{path}: unknown source_url {ev.source_url}")
            return False
        if not snippet_in_text(ev.evidence_snippet, page.text):
            self.dropped.append(f"{path}: snippet not found on {ev.source_url}")
            return False
        return True

    def walk(self, obj: Any, path: str) -> Any:
        """Returns obj with unsupported facts removed (None for a field, skipped in a list)."""
        if isinstance(obj, Evidence) and not self.ok(obj, path):
            return None
        if isinstance(obj, list):
            kept = [self.walk(x, f"{path}[{i}]") for i, x in enumerate(obj)]
            return [x for x in kept if x is not None]
        if isinstance(obj, BaseModel):
            updates = {
                name: self.walk(getattr(obj, name), f"{path}.{name}" if path else name)
                for name in type(obj).model_fields
            }
            return obj.model_copy(update=updates)
        return obj


def verify_evidence(ex: Extraction, pages: list[Page], domain: str) -> tuple[Extraction, list[str]]:
    v = _Verifier(pages)
    name = ex.company.name
    checked: Extraction = v.walk(ex, "")
    company = checked.company
    if company.name is None:  # required: keep it, but flag it
        company = company.model_copy(update={"name": name.model_copy(update={"confidence": "low"})})
    company = company.model_copy(update={"domain": domain})

    people_pages = {_norm_url(p.url) for p in pages if p.page_type in PEOPLE_PAGE_TYPES}
    people = []
    for person in checked.people:
        if _norm_url(person.source_url) in people_pages:
            people.append(person)
        else:
            v.dropped.append(f"people: {person.name} not from a team/about page")

    pricing = checked.pricing
    if pricing.pricing_url and _norm_url(pricing.pricing_url) not in v.pages:
        pricing = pricing.model_copy(update={"pricing_url": None})

    final = checked.model_copy(update={"company": company, "people": people, "pricing": pricing})
    return Extraction.model_validate(final.model_dump()), v.dropped


# ---- main entry point ----------------------------------------------------------------


def extract(domain: str, pages: list[Page]) -> tuple[Extraction, list[str]]:
    """One LLM call for all pages; one retry if the output fails validation.

    Returns the verified extraction and a list of dropped (unsupported) facts.
    """
    if not pages:
        raise ExtractionError("no pages to extract from")
    schema = Extraction.model_json_schema()
    prompt = build_prompt(domain, pages)
    raw = call_llm(SYSTEM_PROMPT, prompt, schema)
    try:
        ex = Extraction.model_validate_json(raw)
    except ValidationError as err:
        log.warning("extraction for %s failed validation, retrying: %s", domain, err)
        retry_prompt = (
            f"{prompt}\n\nYour previous answer was:\n{raw}\n\n"
            f"It failed validation with these errors:\n{_errors(err)}\n"
            "Return a corrected JSON object."
        )
        raw = call_llm(SYSTEM_PROMPT, retry_prompt, schema)
        try:
            ex = Extraction.model_validate_json(raw)
        except ValidationError as err2:
            raise ExtractionError(f"invalid LLM output after retry: {_errors(err2)}") from err2
    return verify_evidence(ex, pages, domain)


def _errors(err: ValidationError) -> str:
    return json.dumps([{"loc": e["loc"], "msg": e["msg"]} for e in err.errors()][:20], default=str)
