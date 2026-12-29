"""Modeled value and fixture inventory reconciliation in decimal USD."""

from decimal import Decimal, ROUND_HALF_UP

from pydantic import BaseModel, Field

from .projections import fixture_document, fixture_list


def dollars(value: Decimal) -> float:
    return float(value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


class Assumptions(BaseModel):
    eligible_spend_pct: Decimal = Field(Decimal(".20"), ge=0, le=1)
    landed_cost_improvement_pct: Decimal = Field(Decimal(".02"), ge=0, le=1)
    stockout_incidents_per_month: int = Field(2, ge=0, le=1000)
    bay_hours_recovered: Decimal = Field(Decimal("1"), ge=0, le=100)
    labor_rate: Decimal = Field(Decimal("186"), ge=0, le=10000)
    backfill_pct: Decimal = Field(Decimal(".50"), ge=0, le=1)
    contribution_pct: Decimal = Field(Decimal(".60"), ge=0, le=1)
    obsolescence_from_pct: Decimal = Field(Decimal(".12"), ge=0, le=1)
    obsolescence_to_pct: Decimal = Field(Decimal(".08"), ge=0, le=1)


def economics(a: Assumptions) -> dict:
    inventory = Decimal("572382")
    procurement = inventory * 6
    supplier = procurement * a.eligible_spend_pct * a.landed_cost_improvement_pct
    stockout = (a.stockout_incidents_per_month * 12 * a.bay_hours_recovered * a.labor_rate
               * a.backfill_pct * a.contribution_pct)
    recurring = supplier + stockout
    return dict(provenance="MODELED", currency="USD", inventory_at_cost=dollars(inventory),
                annual_procurement_6_turns=dollars(procurement), supplier_opportunity_per_store=dollars(supplier),
                stockout_avoidance_per_store=dollars(stockout), recurring_per_store=dollars(recurring),
                recurring_5_stores=dollars(recurring * 5),
                one_time_inventory_opportunity=dollars(inventory * 5 * (a.obsolescence_from_pct - a.obsolescence_to_pct)),
                assumptions={k: float(v) for k, v in a.model_dump().items()})


def stock_cost(items: list[dict]) -> Decimal:
    return sum((Decimal(str(i["total_cost"])) for i in items), Decimal(0))


def inventory() -> dict:
    items = fixture_list("inventory")
    labels = ("180-270 days", "270-365 days", "365+ days", "seasonal hold")
    buckets: dict[str, list[dict]] = {label: [] for label in labels}
    for item in items:
        days = item["days_supply"]
        label = labels[3] if item["seasonal"] else labels[0] if days < 270 else labels[1] if days < 365 else labels[2]
        buckets[label].append(item)
    disposition = {}
    for proposal, label, rate in (("return", "vendor_return", ".85"), ("discount", "discount", ".76"),
                                  ("write_off", "write_off", "0"), ("hold", "seasonal_hold", "1")):
        group = [i for i in items if i["proposal"] == proposal]
        cost = stock_cost(group)
        disposition[label] = dict(items=len(group), cost=dollars(cost), expected_recovery=dollars(cost * Decimal(rate)),
                                  basis="carried inventory value" if proposal == "hold" else "modeled proceeds")
    return dict(provenance="fixture", aging=dict(items=items, total_items=len(items), total_cost=dollars(stock_cost(items)),
                bucket_basis="forward days supply, upper bound exclusive; seasonal items separate",
                buckets=[dict(label=k, items=len(v), cost=dollars(stock_cost(v))) for k, v in buckets.items()],
                disposition_summary=disposition), cores=core_exposure())


def core_exposure() -> dict:
    items = []
    counts = dict.fromkeys(("outstanding", "manifested", "credited"), 0)
    amounts = dict.fromkeys(counts, Decimal(0))
    for core in fixture_list("cores"):
        status = core["status"]
        counts[status] += 1
        amounts[status] += Decimal(str(core["deposit_amount"]))
        matches = [h for h in fixture_document("history")["core_history"]
                   if all(h[k] == core[k] for k in ("supplier_id", "part_number", "status"))
                   and h["minimum_days"] <= core["days_outstanding"]
                   and (h["maximum_days"] is None or core["days_outstanding"] <= h["maximum_days"])]
        resolved = sum(h["resolved"] for h in matches)
        credited = sum(h["credited"] for h in matches)
        items.append(dict(core, deposit=core["deposit_amount"], resolved=resolved, credited=credited,
                          recovery_likelihood=(credited + 1) / (resolved + 2),
                          likelihood_basis="modeled from historical fixture"))
    by_status = {s: {"count": n, "recovered" if s == "credited" else "exposure": dollars(amounts[s])}
                 for s, n in counts.items()}
    return dict(**counts, total_deposit=dollars(sum(amounts.values(), Decimal(0))), items=items, by_status=by_status)
