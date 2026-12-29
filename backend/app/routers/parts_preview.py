"""Read-only projections for the Parts Intelligence demo."""

from datetime import datetime, timezone
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query

from app.domains.parts import projections as data
from app.domains.parts.economics import Assumptions, dollars, economics, inventory, stock_cost


router = APIRouter(prefix="/api/parts", tags=["parts-preview"])
Rows = Annotated[list[data.Receipt], Depends(data.read_receipts)]


@router.get("/preview/dashboard")
def dashboard(rows: Rows) -> dict:
    categories = []
    gates = data.live_gates(rows)
    for gate in gates:
        local = [r for r in rows if r.category == gate["category"]]
        verified = [r for r in local if r.truth is not None]
        categories.append(dict(name=gate["category"], scored=len(local), verified=len(verified),
                               accuracy=sum(r.confirmed for r in verified) / len(verified) if verified else None,
                               gate_status=gate["status"]))
    flagged = [data.decision(r) for r in reversed(rows) if r.truth is not None and not r.confirmed][:3]
    return dict(categories=categories, flagged_orders=flagged, total_scored=len(rows),
                total_verified=sum(c["verified"] for c in categories), gates_open=sum(g["status"] == "OPEN" for g in gates),
                gates_total=len(gates), inventory_at_cost=dollars(stock_cost(data.fixture_list("inventory"))),
                inventory_source="fixture", snapshot_time=datetime.now(timezone.utc).isoformat())


@router.get("/preview/orders")
def preview_orders(rows: Rows) -> dict:
    return data.orders(rows)


@router.get("/preview/suppliers")
def suppliers(rows: Rows) -> dict:
    profiles = [data.supplier_view(s, rows) for s in data.fixture_list("suppliers")]
    return dict(suppliers=profiles, total=len(profiles), group_context=data.donor_context(),
                provenance={"profiles": "fixture", "local_metrics": "receipt ledger"})


@router.get("/entity/{supplier_id}")
def entity(supplier_id: str, rows: Rows) -> dict:
    canonical = supplier_id if supplier_id.startswith("supplier-") else f"supplier-{supplier_id}"
    supplier = next((s for s in data.fixture_list("suppliers") if s["supplier_id"] == canonical), None)
    if supplier is None:
        raise HTTPException(404, "Unknown parts supplier")
    view = data.supplier_view(supplier, rows)
    return dict(supplier_id=canonical, entity_count=view["entity_count"], entity_offset=view["entity_offset"],
                offset_scope=view["offset_scope"], by_category=view["by_category"], quality_observations=view["quality_observations"],
                profile={k: view[k] for k in ("fill_rate", "lead_days", "quality_return_rate", "margin_pct")},
                profile_source="fixture", comparable_group=dict(donor_count=0, note="Single-rooftop demo — no cross-store donors"))


@router.get("/preview/inventory")
def preview_inventory(
    aging_offset: Annotated[int, Query(ge=0)] = 0,
    aging_limit: Annotated[int, Query(ge=1, le=1000)] = 1000,
    core_offset: Annotated[int, Query(ge=0)] = 0,
    core_limit: Annotated[int, Query(ge=1, le=1000)] = 1000,
) -> dict:
    result = inventory()
    for section, offset, limit in (("aging", aging_offset, aging_limit), ("cores", core_offset, core_limit)):
        items = result[section]["items"]
        result[section]["items"] = items[offset:offset + limit]
        result[section]["page"] = dict(offset=offset, limit=limit, total=len(items))
    return result


@router.get("/preview/evidence")
def evidence(rows: Rows, category: str | None = None, receipt_id: str | None = None) -> dict:
    gates = []
    for g in data.live_gates(rows):
        threshold = g["theta"]
        gates.append(dict(g, threshold=threshold, progress=g["signal"] / threshold if threshold else None,
                          learned_updates=sum(bool(r.final.get("learned")) for r in rows if r.category == g["category"])))
    selected = [r for r in rows if (category is None or r.category == category)
                and (receipt_id is None or r.receipt_id == receipt_id)]
    return dict(gates=gates, recent_decisions=[data.decision(r) for r in reversed(selected[-20:])],
                factor_contribution=data.factor_contributions(rows),
                factor_basis="Mean absolute adjusted input when its squared-distance margin over runner-up was largest.")


@router.get("/preview/performance")
def performance(rows: Rows, assumptions: Annotated[Assumptions, Query()]) -> dict:
    jev, curve, checkpoints = data.trajectory(rows)
    return dict(jev=jev, rolling_accuracy=curve, economics=economics(assumptions), gate_checkpoints=checkpoints,
                accuracy_basis="Issued and cold actions against the same final executed action, in issuance order.")
