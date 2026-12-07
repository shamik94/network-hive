"""Pydantic models: the LLM extraction schema and API request/response bodies.

Every extracted fact carries `Evidence`: the page it came from, a verbatim snippet of
that page (<= 200 chars) and a confidence. Anything not stated on the site is null or
an empty list; the model is told never to guess.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

Confidence = Literal["high", "medium", "low"]
Category = Literal["infra", "agents", "devtools", "vertical_ai", "data", "genai_apps", "other"]
PricingModel = Literal["seat", "usage", "tiered", "enterprise_only", "unknown"]
Period = Literal["month", "year", "one_time", "other"]

EntityType = Literal["company", "person", "product", "investor", "location", "customer_org"]
RelType = Literal[
    "founded_by", "works_at", "sells_to", "invested_in", "located_in", "partners_with", "offers"
]
Origin = Literal["ai", "manual"]

CONFIDENCE_RANK: dict[str, int] = {"low": 0, "medium": 1, "high": 2}


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Evidence(_Strict):
    source_url: str = Field(description="One of the crawled page URLs, exactly as given.")
    evidence_snippet: str = Field(
        max_length=200, description="Verbatim quote (<=200 chars) from that page."
    )
    confidence: Confidence


class Sourced[T](Evidence):
    value: T


class Company(_Strict):
    name: Sourced[str]
    domain: str | None = Field(default=None, description="Leave null; set by the system.")
    one_liner: Sourced[str] | None = None
    category: Sourced[Category] | None = None
    stage: Sourced[str] | None = Field(default=None, description="Only if explicitly stated.")
    founded_year: Sourced[int] | None = None


class CustomerOrg(Evidence):
    name: str


class Customers(_Strict):
    orgs: list[CustomerOrg] = Field(
        default_factory=list, description="Named customer organisations (logos, case studies)."
    )
    segment: Sourced[str] | None = None


class ListPrice(_Strict):
    amount: float
    currency: str = Field(pattern=r"^[A-Z]{3}$", description="ISO 4217, e.g. EUR")
    period: Period


class Pricing(_Strict):
    model: Sourced[PricingModel] | None = None
    free_tier: Sourced[bool] | None = None
    lowest_paid_price: Sourced[ListPrice] | None = Field(
        default=None, description="Published list price only; never a contract price."
    )
    pricing_url: str | None = None


class Place(_Strict):
    hq_city: Sourced[str] | None = None
    address: Sourced[str] | None = Field(default=None, description="Prefer the imprint page.")
    other_offices: list[Sourced[str]] = Field(default_factory=list)
    markets_served: list[Sourced[str]] = Field(default_factory=list)


class Person(Evidence):
    name: str
    role: str
    is_founder: bool


class Investor(Evidence):
    name: str


class Partner(Evidence):
    name: str
    kind: Literal["integration", "distribution", "other"]


class Product(Evidence):
    name: str
    description: str | None = None


class Extraction(_Strict):
    company: Company
    users: list[Sourced[str]] = Field(
        default_factory=list, description="Who uses the product day to day."
    )
    customers: Customers = Field(default_factory=Customers)
    buyer: Sourced[str] | None = Field(
        default=None, description="Role that typically buys, only if inferable from the site."
    )
    pricing: Pricing = Field(default_factory=Pricing)
    place: Place = Field(default_factory=Place)
    people: list[Person] = Field(
        default_factory=list, description="Founders and execs from the team/about page only."
    )
    investors: list[Investor] = Field(default_factory=list)
    partners: list[Partner] = Field(default_factory=list)
    products: list[Product] = Field(default_factory=list)


# ---- crawl output ----------------------------------------------------------------------

PageType = Literal["home", "pricing", "customers", "about", "imprint", "careers"]


class Page(_Strict):
    url: str
    page_type: PageType
    text: str


# ---- API bodies ------------------------------------------------------------------------


class IngestRequest(BaseModel):
    url: str


class BatchIngestRequest(BaseModel):
    urls: list[str] = Field(min_length=1)


class FactPatch(BaseModel):
    value: Any
    source_url: str | None = None
    evidence_snippet: str | None = Field(default=None, max_length=200)
    confidence: Confidence = "high"
