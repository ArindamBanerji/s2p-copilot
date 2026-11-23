"""Contract tests for supplier fixture enrichment and provider projection."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from backend.app.services.supplier_profile_provider import _fixture_value, _profile


FIXTURE_PATH = Path(__file__).resolve().parents[1] / "data" / "s2p_demo_suppliers.json"
OTIF_QUARTERS = {"Q3-2025", "Q4-2025", "Q1-2026", "Q2-2026"}
LEAD_TIME_QUARTERS = {"Q1", "Q2", "Q3", "Q4"}
S2P_CATEGORIES = {
    "price_variance",
    "quantity_mismatch",
    "duplicate_risk",
    "contract_gap",
    "format_compliance",
}
BEHAVIORAL_SCORE_KEYS = {
    "delivery_reliability",
    "pricing_stability",
    "exception_rate",
    "quality_score",
    "payment_responsiveness",
}
ENRICHMENT_FIELDS = {
    "quarterly_otif",
    "lead_time_by_quarter",
    "behavioral_scores",
    "category_exception_rates",
    "monthly_volume",
}


def _suppliers() -> list[dict[str, Any]]:
    value = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    assert isinstance(value, list)
    return value


def _minimal_fixture(field: str, value: Any) -> dict[str, Any]:
    return {
        "supplier_id": "SUP-TEST",
        "name": "Test Supplier",
        "category": "test category",
        "exception_rate": 0.05,
        "otif_score": 0.95,
        "total_invoices": 12,
        "total_exceptions": 1,
        "avg_invoice_amount": 100.0,
        "payment_terms": "Net 30",
        "recent_trend": "stable",
        field: value,
    }


def test_fixture_has_all_enrichment_fields() -> None:
    """Every supplier has complete and correctly typed enrichment data."""
    suppliers = _suppliers()
    assert len(suppliers) == 10
    for supplier in suppliers:
        assert ENRICHMENT_FIELDS <= supplier.keys()
        quarterly_otif = supplier["quarterly_otif"]
        assert isinstance(quarterly_otif, dict) and set(quarterly_otif) == OTIF_QUARTERS
        assert all(isinstance(value, (int, float)) for value in quarterly_otif.values())
        lead_times = supplier["lead_time_by_quarter"]
        assert isinstance(lead_times, dict) and set(lead_times) == LEAD_TIME_QUARTERS
        assert all(isinstance(value, (int, float)) and value > 0 for value in lead_times.values())
        behavior = supplier["behavioral_scores"]
        assert isinstance(behavior, dict) and set(behavior) == BEHAVIORAL_SCORE_KEYS
        assert all(isinstance(value, float) and 0 <= value <= 1 for value in behavior.values())
        category_rates = supplier["category_exception_rates"]
        assert isinstance(category_rates, dict) and set(category_rates) == S2P_CATEGORIES
        assert all(isinstance(value, float) for value in category_rates.values())
        monthly_volume = supplier["monthly_volume"]
        assert isinstance(monthly_volume, list) and len(monthly_volume) == 6
        assert all(isinstance(value, int) and not isinstance(value, bool) and value > 0
                   for value in monthly_volume)


def test_quarterly_otif_consistent_with_otif_score() -> None:
    """The latest fixture quarter remains close to the headline OTIF score."""
    for supplier in _suppliers():
        assert abs(supplier["quarterly_otif"]["Q2-2026"] - supplier["otif_score"]) <= 0.10


def test_lead_time_q4_consistent_with_actual() -> None:
    """The latest quarterly lead time agrees with the existing Q4 actual."""
    for supplier in _suppliers():
        actual = supplier["lead_time"]["actual_q4"]
        q4 = supplier["lead_time_by_quarter"]["Q4"]
        assert abs(q4 - actual) / actual <= 0.20


def test_category_exception_rates_use_s2p_categories() -> None:
    """Each category-rate map covers the five S2P exception categories."""
    for supplier in _suppliers():
        assert set(supplier["category_exception_rates"]) == S2P_CATEGORIES


def test_provider_maps_quarterly_otif() -> None:
    """The provider maps fixture quarterly OTIF to the API field name."""
    value = {"Q1": 0.9, "Q2": 0.85, "Q3": 0.88, "Q4": 0.92}
    assert _fixture_value({"quarterly_otif": value}, "otif_by_quarter") == value


def test_provider_maps_lead_time_by_quarter() -> None:
    """The provider maps the quarterly lead-time fixture field directly."""
    value = {"Q1": 5.0, "Q2": 4.8, "Q3": 5.2, "Q4": 5.1}
    assert _fixture_value({"lead_time_by_quarter": value}, "lead_time_by_quarter") == value


def test_provider_passthrough_behavioral_scores() -> None:
    """Behavioral scores survive profile construction as sample fallback."""
    value = {
        "delivery_reliability": 0.9,
        "pricing_stability": 0.85,
        "exception_rate": 0.8,
        "quality_score": 0.95,
        "payment_responsiveness": 0.88,
    }
    profile = _profile("SUP-TEST", _minimal_fixture("behavioral_scores", value), [])
    assert profile["behavioral_scores"] == value
    assert profile["field_provenance"]["behavioral_scores"] == "sample_fallback"


def test_provider_passthrough_category_exception_rates() -> None:
    """Category exception rates survive profile construction as sample fallback."""
    value = {
        "price_variance": 0.01,
        "quantity_mismatch": 0.01,
        "duplicate_risk": 0.01,
        "contract_gap": 0.01,
        "format_compliance": 0.01,
    }
    profile = _profile("SUP-TEST", _minimal_fixture("category_exception_rates", value), [])
    assert profile["category_exception_rates"] == value
    assert profile["field_provenance"]["category_exception_rates"] == "sample_fallback"


def test_provider_passthrough_monthly_volume() -> None:
    """Monthly volume survives profile construction as sample fallback."""
    value = [10, 12, 11, 13, 12, 14]
    profile = _profile("SUP-TEST", _minimal_fixture("monthly_volume", value), [])
    assert profile["monthly_volume"] == value
    assert profile["field_provenance"]["monthly_volume"] == "sample_fallback"


def test_full_profile_from_real_fixture() -> None:
    """Representative real fixture rows expose all enrichment fields end to end."""
    suppliers = _suppliers()
    for fixture in (suppliers[0], suppliers[len(suppliers) // 2], suppliers[-1]):
        profile = _profile(str(fixture["supplier_id"]), fixture, [])
        assert {
            "otif_by_quarter",
            "lead_time_by_quarter",
            "behavioral_scores",
            "category_exception_rates",
            "monthly_volume",
        } <= profile.keys()
        assert profile["otif_by_quarter"] == fixture["quarterly_otif"]
        assert profile["lead_time_by_quarter"] == fixture["lead_time_by_quarter"]
        assert set(fixture) <= profile.keys()


def test_existing_fields_unchanged() -> None:
    """The established supplier fixture contract remains present and typed."""
    for supplier in _suppliers():
        assert isinstance(supplier["supplier_id"], str)
        assert isinstance(supplier["name"], str)
        assert isinstance(supplier["category"], str)
        assert isinstance(supplier["exception_rate"], (int, float))
        assert isinstance(supplier["otif_score"], (int, float))
        assert isinstance(supplier["total_invoices"], int)
        assert isinstance(supplier["source"], str)
        assert isinstance(supplier["lead_time"], dict)
        assert {"contractual", "actual_q4"} <= supplier["lead_time"].keys()
        assert isinstance(supplier["recent_trend"], str)
        assert isinstance(supplier["provenance"], str)
