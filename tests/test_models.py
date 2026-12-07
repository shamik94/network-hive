import pytest
from pydantic import ValidationError

from app.models import Extraction, ListPrice

EV = {
    "source_url": "https://acme.ai/",
    "evidence_snippet": "Acme builds agents",
    "confidence": "high",
}


def minimal() -> dict:
    return {"company": {"name": {**EV, "value": "Acme"}}}


def test_minimal_extraction_validates_with_defaults():
    ex = Extraction.model_validate(minimal())
    assert ex.company.name.value == "Acme"
    assert ex.people == [] and ex.pricing.model is None and ex.buyer is None


def test_full_extraction_validates():
    data = minimal()
    data["company"]["category"] = {**EV, "value": "agents"}
    data["pricing"] = {
        "model": {**EV, "value": "seat"},
        "free_tier": {**EV, "value": True},
        "lowest_paid_price": {**EV, "value": {"amount": 29, "currency": "EUR", "period": "month"}},
    }
    data["people"] = [{**EV, "name": "Jane Doe", "role": "CEO", "is_founder": True}]
    ex = Extraction.model_validate(data)
    assert ex.pricing.lowest_paid_price.value.amount == 29
    assert ex.people[0].is_founder


@pytest.mark.parametrize(
    "patch",
    [
        {"company": {"name": {**EV, "value": "Acme", "confidence": "certain"}}},
        {"company": {"name": {**EV, "value": "Acme", "evidence_snippet": "x" * 201}}},
        {"company": {"name": {**EV, "value": "Acme"}, "category": {**EV, "value": "robots"}}},
        {"company": {"name": {**EV, "value": "Acme"}}, "unexpected": 1},
        {"company": {"name": {"value": "Acme"}}},  # evidence missing
    ],
)
def test_invalid_extractions_rejected(patch):
    with pytest.raises(ValidationError):
        Extraction.model_validate(patch)


def test_currency_must_be_iso():
    with pytest.raises(ValidationError):
        ListPrice(amount=10, currency="euro", period="month")
