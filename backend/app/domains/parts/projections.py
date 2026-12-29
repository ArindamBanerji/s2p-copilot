"""Read a consistent parts receipt history without opening the scorer for writes."""

import json
import sqlite3
from collections import deque
from contextlib import closing
from dataclasses import dataclass
from functools import lru_cache

import numpy as np

from .config import DATA_DIR, PartsIntelligenceConfig as Config, receipt_path
from .scorer import build_profile, category_gate


@lru_cache(maxsize=None)
def fixture_list(name: str) -> list[dict]:
    rows = json.loads((DATA_DIR / f"parts_{name}.json").read_text(encoding="utf-8"))
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ValueError(f"Expected JSON objects in parts_{name}.json")
    return rows


@lru_cache(maxsize=None)
def fixture_document(name: str) -> dict:
    document = json.loads((DATA_DIR / f"parts_{name}.json").read_text(encoding="utf-8"))
    if not isinstance(document, dict):
        raise ValueError(f"Expected a JSON object in parts_{name}.json")
    return document


@dataclass(frozen=True)
class Receipt:
    number: int
    receipt_id: str
    supplier: str
    category: str
    score: dict
    cold: str
    request: dict
    issued_at: str
    final_number: int | None
    evidence: dict
    final: dict

    @property
    def truth(self) -> str | None:
        return self.evidence.get("executed_action")

    @property
    def confirmed(self) -> bool:
        issued_action: str = self.score["action"]
        return issued_action == self.truth


def read_receipts() -> list[Receipt]:
    path = receipt_path()
    if not path.exists():
        return []
    # Pin schema and rows to one snapshot. Never initialize the writer from a GET.
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' LIMIT 1").fetchone():
            return []
        rows = db.execute("""
            SELECT d.rowid, d.receipt, d.entity, d.category, d.response, d.cold_action,
                   d.request, d.issued_at, f.rowid, f.request, f.response
            FROM decisions d LEFT JOIN finals f ON f.receipt=d.receipt ORDER BY d.rowid
        """)
        return [Receipt(num, rid, supplier, cat, json.loads(score), cold, json.loads(req),
                        at, fn, json.loads(ev) if ev else {}, json.loads(final) if final else {})
                for num, rid, supplier, cat, score, cold, req, at, fn, ev, final in rows]


def live_gates(rows: list[Receipt]) -> list[dict]:
    gates = []
    for category in Config.categories:
        window = [r for r in rows if r.category == category][-Config.conservation_recent_window:]
        finals = [r for r in window if r.truth is not None]
        gates.append(category_gate(category, len(window), len(finals), sum(r.confirmed for r in finals)))
    return gates


def decision(r: Receipt) -> dict:
    return dict(decision_num=r.number, receipt_id=r.receipt_id, order_id=r.request["reference"]["reference_id"],
                category=r.category, scored=r.score["action"], cold_action=r.cold, truth=r.truth, verdict=r.final.get("verdict"),
                learned=r.final.get("learned"), timestamp=r.issued_at, observed_at=r.evidence.get("observed_at"),
                evidence_id=r.evidence.get("evidence_id"), revision=r.score["revision"])


def orders(rows: list[Receipt]) -> dict:
    manifest = fixture_document("orders")
    catalog = {p["part_number"]: p for p in manifest["catalog"]}
    vendors = {s["supplier_id"]: s for s in fixture_list("suppliers")}
    latest = {r.request["reference"]["reference_id"]: r for r in rows}
    result = []
    for order in manifest["orders"]:
        r = latest.get(order["order_id"])
        quotes = []
        for quote in order["quotes"]:
            vendor = vendors[quote["supplier_id"]]
            reasons = []
            if order["customer_type"] == "warranty" and vendor["type"] != "OEM":
                reasons.append("Warranty requires OEM")
            if quote.get("fitment_status") == "pending":
                reasons.append("Fitment confirmation pending")
            quotes.append(dict(quote, price=quote["unit_cost"], fill_rate=vendor["fill_rate"],
                               eligible=not reasons, review_reasons=reasons))
        # A fixture ground truth is seed evidence, never an observed verification.
        base = {k: v for k, v in order.items() if k != "ground_truth"}
        seed_evidence = None
        if (r and r.truth is None and r.category == order["category"] and r.supplier == order["supplier_id"]
                and r.request["factors"] == order["factors"]):
            seed_evidence = dict(receipt_id=r.receipt_id, evidence_id=f"seed-{r.receipt_id}",
                                 executed_action=order["ground_truth"], outcome_quality=.95,
                                 observed_at=fixture_document("history")["seed_observed_at"])
        result.append(dict(base, part=catalog[order["part"]], quotes=quotes,
                           factors=r.request["factors"] if r else order["factors"],
                           issued_supplier_id=r.supplier if r else None, issued_category=r.category if r else None,
                           scored_action=r.score["action"] if r else None,
                           receipt_id=r.receipt_id if r else None, confidence=r.score["confidence"] if r else None,
                           truth=r.truth if r else None, verdict=r.final.get("verdict") if r else None,
                           seed_evidence=seed_evidence,
                           seed_status="final" if r and r.truth else "issued" if r else "pending"))
    return dict(orders=result, total=len(result), catalog=manifest["catalog"],
                provenance={"orders": "fixture", "results": "receipt ledger", "seed_evidence": "synthetic fixture"})


def donor_context() -> dict:
    donors = fixture_document("history")["donors"]
    return dict(donor_stores=len(donors), donor_observations=sum(s["observations"] for s in donors),
                group_fill_rate=sum(s["filled_lines"] for s in donors) / sum(s["ordered_lines"] for s in donors),
                group_quality_return=sum(s["returned_units"] for s in donors) / sum(s["mature_units"] for s in donors),
                donors=donors, note="Historical fixture — not live cross-store query")


def memory(observations: list[Receipt]) -> dict:
    residual = sum(1 - r.evidence["outcome_quality"] - r.request["factors"]["quality_return"] for r in observations)
    return dict(entity_count=len(observations), entity_offset=residual / (len(observations) + 5))


def supplier_view(supplier: dict, rows: list[Receipt]) -> dict:
    local = [r for r in rows if r.supplier == supplier["supplier_id"]]
    finals = [r for r in local if r.truth is not None]
    obs = sorted((r for r in finals if r.evidence.get("outcome_quality") is not None),
                 key=lambda r: (r.evidence["observed_at"], r.final_number))
    trend, source = "unknown", "insufficient observations"
    if len(obs) >= 10:
        recent = sum(r.evidence["outcome_quality"] for r in obs[-5:])
        prior = sum(r.evidence["outcome_quality"] for r in obs[-10:-5])
        diff = recent - prior
        trend = "stable" if abs(diff) < 1e-9 else "improving" if diff > 0 else "declining"
        source = "ledger: mean quality, last five versus previous five"
    elif supplier.get("fill_history"):
        prior_fill, recent_fill = supplier["fill_history"]
        diff = recent_fill["filled"] / recent_fill["ordered"] - prior_fill["filled"] / prior_fill["ordered"]
        trend = "declining" if diff < 0 else "improving" if diff > 0 else "stable"
        source = "historical fixture: first-shipment fill"
    margin_history = fixture_document("history")["supplier_margin_history"].get(supplier["supplier_id"])
    margin = None
    if margin_history:
        sales = margin_history["net_sales"]
        margin = (sales - margin_history["cost_of_sales"]) / sales if sales else None
    return dict(supplier, offset_scope="supplier across categories; scoring uses by_category",
                margin_pct=margin, margin_source="historical fixture" if margin_history else "unknown",
                orders_scored=len(local),
                accuracy=sum(r.confirmed for r in finals) / len(finals) if finals else None,
                trend=trend, trend_source=source, **memory(obs),
                by_category={cat: memory([r for r in obs if r.category == cat]) for cat in Config.categories},
                quality_observations=[dict(receipt_id=r.receipt_id, category=r.category,
                                           outcome_quality=r.evidence["outcome_quality"],
                                           timestamp=r.evidence["observed_at"]) for r in obs])


def factor_contributions(rows: list[Receipt]) -> dict:
    # Replay only applied updates on a detached model. The stored issue revision
    # selects the historical centroids even if verification arrived out of order.
    cfg = Config()
    profile = build_profile(cfg)
    updates = sorted((r for r in rows if r.final.get("learned")), key=lambda r: r.final_number or 0)
    revision = 0
    totals = dict.fromkeys(cfg.factors, 0.0)
    counts = dict.fromkeys(cfg.factors, 0)
    for r in rows:
        while revision < r.score["revision"]:
            update = updates[revision]
            vector = np.array([update.request["factors"][f] for f in cfg.factors])
            profile.update(vector, cfg.get_category_index(update.category), cfg.get_action_index(update.score["action"]),
                           update.confirmed, gt_action_index=cfg.get_action_index(update.evidence["executed_action"]))
            revision += 1
        inputs = dict(r.request["factors"])
        inputs["quality_return"] = min(1.0, max(0.0, inputs["quality_return"] + r.score["entity_offset"]))
        vector = np.array([inputs[f] for f in cfg.factors])
        mu = profile.centroids[cfg.get_category_index(r.category)]
        winner, runner = (cfg.get_action_index(a["action"]) for a in r.score["ranked"][:2])
        margin = (vector - mu[runner]) ** 2 - (vector - mu[winner]) ** 2
        key = cfg.factors[int(np.argmax(margin))]
        totals[key] += abs(inputs[key])
        counts[key] += 1
    return {f: totals[f] / counts[f] if counts[f] else 0.0 for f in cfg.factors}


def trajectory(rows: list[Receipt]) -> tuple[dict, list[dict], list[dict]]:
    paired = learned = cold = 0
    recent: deque[bool] = deque(maxlen=20)
    last_fifty: deque[bool] = deque(maxlen=50)
    curve = []
    for r in rows:
        if r.truth is not None:
            paired += 1
            learned += r.confirmed
            cold += r.cold == r.truth
            recent.append(r.confirmed)
            last_fifty.append(r.confirmed)
        curve.append(dict(decision=r.number, timestamp=r.issued_at, verified=paired,
                          rolling_20=sum(recent) / 20 if len(recent) == 20 else None,
                          rolling_50=sum(last_fifty) / len(last_fifty) if last_fifty else None,
                          cumulative=learned / paired if paired else None))
    jev = dict(scored=len(rows), paired=paired, learned_correct=learned, cold_correct=cold,
               learned_accuracy=learned / paired if paired else None, cold_accuracy=cold / paired if paired else None,
               delta_pp=100 * (learned - cold) / paired if paired else None)

    # P0a persists a category gate on each final. Show what was last observed
    # at each verification milestone, distinct from a current all-category read.
    gates = {cat: category_gate(cat, 0, 0, 0) for cat in Config.categories}
    checkpoints = []
    finals = sorted((r for r in rows if r.final), key=lambda r: r.final_number or 0)
    for ordinal, r in enumerate(finals, 1):
        gates[r.category] = r.final["gate"]
        if ordinal in (7, 20, 30):
            checkpoints.append(dict(after_decision=ordinal, after_verification=ordinal, receipt_decision_num=r.number,
                                    gates_open=sum(g["status"] == "OPEN" for g in gates.values()),
                                    categories=list(gates.values()), basis="last verified category snapshots"))
    return jev, curve, checkpoints
