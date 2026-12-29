"""Parts preview contracts on the real scorer, a private ledger, and the shipped fixtures."""

import hashlib
import json
from collections import Counter

import pytest
from fastapi.testclient import TestClient

from app.domains.parts.config import DATA_DIR, PartsIntelligenceConfig as Config
from app.domains.parts.scorer import PartsScorer
from app.main import app


def seed_one(runtime, order, key):
    score = runtime.score(key, dict(reference={"reference_id": key}, category=order["category"],
                                    entity_id=order["supplier_id"], factors=order["factors"]))
    runtime.verify(dict(receipt_id=score["receipt_id"], evidence_id=f"evidence-{key}",
                        observed_at="2026-12-29T10:00:00+00:00", executed_action=order["ground_truth"],
                        outcome_quality=.95))


@pytest.fixture(scope="module")
def seeded(tmp_path_factory):
    path = tmp_path_factory.mktemp("previews") / "parts.db"
    runtime = PartsScorer(path)
    for order in json.loads((DATA_DIR / "parts_orders.json").read_text())["orders"]:
        seed_one(runtime, order, order["order_id"])
    return path


@pytest.fixture
def client(monkeypatch, seeded):
    monkeypatch.setenv("PARTS_DB_PATH", str(seeded))
    with TestClient(app, raise_server_exceptions=True) as session:
        yield session


def read(client, suffix, **params):
    result = client.get("/api/parts/" + suffix, params=params)
    assert result.status_code == 200, result.text
    return result.json()


def test_dashboard_categories(client, seeded, tmp_path, monkeypatch):
    before = hashlib.sha256(seeded.read_bytes()).digest()
    dash = read(client, "preview/dashboard")
    assert [c["name"] for c in dash["categories"]] == list(Config.categories)
    assert dash["total_scored"] == dash["total_verified"] == 30
    assert dash["gates_open"] == 1 and dash["gates_total"] == 6 and dash["inventory_at_cost"] == 47000
    assert [c["verified"] for c in dash["categories"]] == [20, 2, 2, 2, 2, 2]
    assert dash["categories"][0]["accuracy"] == .95 and len(dash["flagged_orders"]) == 1
    assert dash["flagged_orders"][0]["verdict"] == "OVERRIDE"
    paths = ["preview/" + p for p in ("dashboard", "orders", "suppliers", "inventory", "evidence", "performance")]
    for path in paths + ["entity/national-pdc"]:
        read(client, path)
    assert hashlib.sha256(seeded.read_bytes()).digest() == before
    blank = tmp_path / "absent.db"
    monkeypatch.setenv("PARTS_DB_PATH", str(blank))
    assert read(client, "preview/dashboard")["total_scored"] == 0
    assert read(client, "preview/performance")["jev"]["delta_pp"] is None
    assert not blank.exists()
    blank.touch()
    assert read(client, "preview/performance")["rolling_accuracy"] == [] and blank.stat().st_size == 0


def test_orders_enrichment(client, tmp_path, monkeypatch):
    view = read(client, "preview/orders")
    assert view["total"] == len(view["orders"]) == len(view["catalog"]) == 30
    assert all(o["scored_action"] and o["receipt_id"] and o["truth"] and o["confidence"] for o in view["orders"])
    assert all(o["quotes"] and o["factors"] and o["part"]["category"] == o["category"] for o in view["orders"])
    assert all(q["price"] == q["unit_cost"] and "fill_rate" in q for o in view["orders"] for q in o["quotes"])
    warranty = [q for o in view["orders"] if o["customer_type"] == "warranty" for q in o["quotes"]
                if "Warranty requires OEM" in q["review_reasons"]]
    assert warranty and all(not q["eligible"] for q in warranty)
    pending = [q for o in view["orders"] for q in o["quotes"] if q.get("fitment_status") == "pending"]
    assert pending and all(not q["eligible"] for q in pending)
    assert any(q["eligible"] for o in view["orders"] for q in o["quotes"])
    path = tmp_path / "partial.db"
    monkeypatch.setenv("PARTS_DB_PATH", str(path))
    runtime = PartsScorer(path)
    o = view["orders"][0]
    runtime.score("arbitrary-issue-key", dict(reference={"reference_id": o["order_id"]}, factors=o["factors"],
                                               category=o["category"], entity_id=o["supplier_id"]))
    partial = read(client, "preview/orders")["orders"]
    assert partial[0]["seed_status"] == "issued" and partial[0]["truth"] is None
    assert all(r["seed_status"] == "pending" and r["scored_action"] is None for r in partial[1:])
    assert all("ground_truth" not in r for r in partial)
    assert all(r["seed_evidence"] is None for r in partial[1:])
    result = runtime.verify(partial[0]["seed_evidence"])
    assert result["receipt_id"] == partial[0]["receipt_id"]


def test_suppliers_entity_offset(client, tmp_path, monkeypatch):
    data = read(client, "preview/suppliers")
    profiles = {s["name"]: s for s in data["suppliers"]}
    assert data["total"] == len(profiles) == 12
    assert all(s["entity_count"] == s["orders_scored"] for s in profiles.values())
    assert profiles["New Local"]["entity_offset"] == profiles["New Local"]["entity_count"] == 0
    assert profiles["Copperline"]["trend"] == "declining" and "fixture" in profiles["Copperline"]["trend_source"]
    group = data["group_context"]
    assert (group["donor_stores"], group["donor_observations"], group["group_fill_rate"],
            group["group_quality_return"]) == (7, 45, .94, .028)
    path = tmp_path / "quality.db"
    monkeypatch.setenv("PARTS_DB_PATH", str(path))
    runtime = PartsScorer(path)
    for i in range(10):
        body = dict(reference={"reference_id": str(i)}, category="body", entity_id="supplier-metro-express",
                    factors=dict.fromkeys(Config.factors, .4))
        score = runtime.score(str(i), body)
        runtime.verify(dict(receipt_id=score["receipt_id"], evidence_id=str(i), executed_action="order",
                            observed_at="2026-12-29T10:00:00+00:00", outcome_quality=.4 if i<5 else .9))
    profile = next(s for s in read(client, "preview/suppliers")["suppliers"] if s["name"] == "Metro Express")
    assert profile["trend"] == "improving" and profile["entity_count"] == 10


def test_inventory_reconciliation(client):
    data = read(client, "preview/inventory")
    a, cores = data["aging"], data["cores"]
    assert (a["total_items"], a["total_cost"]) == (340, 47000)
    assert sum(b["items"] for b in a["buckets"]) == 340
    assert sum(b["cost"] for b in a["buckets"]) == pytest.approx(47000)
    assert sum(v["items"] for v in a["disposition_summary"].values()) == 340
    assert [v["expected_recovery"] for v in a["disposition_summary"].values()] == [17000, 7600, 0, 10000]
    assert cores["outstanding"] + cores["manifested"] + cores["credited"] == 23
    assert cores["total_deposit"] == cores["by_status"]["outstanding"]["exposure"] == 2760
    assert all(c["recovery_likelihood"] == (c["credited"]+1)/(c["resolved"]+2) for c in cores["items"])
    assert any(c["recovery_likelihood"] == .8 for c in cores["items"])
    page = read(client, "preview/inventory", aging_offset=20, aging_limit=5, core_offset=3, core_limit=2)
    assert page["aging"]["items"] == a["items"][20:25] and page["aging"]["total_cost"] == 47000
    assert page["cores"]["items"] == cores["items"][3:5] and page["cores"]["total_deposit"] == 2760


def test_evidence_gates(client):
    e = read(client, "preview/evidence")
    assert len(e["gates"]) == 6 and len(e["recent_decisions"]) == 20
    assert [g["verified"] for g in e["gates"]] == [20, 2, 2, 2, 2, 2]
    assert [g["status"] for g in e["gates"]] == ["OPEN"] + ["CLOSED"] * 5
    assert e["gates"][0]["q"] == .95 and e["gates"][0]["learned_updates"] == 1
    assert all(g["progress"] == pytest.approx(g["signal"]/g["threshold"]) for g in e["gates"])
    assert set(e["factor_contribution"]) == set(Config.factors) and max(e["factor_contribution"].values()) > 0
    receipt = e["recent_decisions"][-1]
    assert read(client, "preview/evidence", receipt_id=receipt["receipt_id"])["recent_decisions"] == [receipt]


def test_performance_jev(client, tmp_path, monkeypatch):
    p = read(client, "preview/performance")
    j = p["jev"]
    assert j["paired"] == j["scored"] == 30
    assert j["learned_correct"] == j["cold_correct"] == 29 and j["delta_pp"] == 0
    assert len(p["rolling_accuracy"]) == 30
    assert p["rolling_accuracy"][18]["rolling_20"] is None
    assert p["rolling_accuracy"][19]["rolling_20"] == .95
    assert [(c["after_decision"], c["gates_open"]) for c in p["gate_checkpoints"]] == [(7, 0), (20, 1), (30, 1)]
    econ = p["economics"]
    assert econ["recurring_5_stores"] == 75381.84 and econ["one_time_inventory_opportunity"] == 114476.40
    assert read(client, "preview/performance", landed_cost_improvement_pct=".01")["economics"]["recurring_5_stores"] == 41038.92

    zero = read(client, "preview/performance", eligible_spend_pct=0, backfill_pct=0)["economics"]
    assert zero["recurring_5_stores"] == 0

    # Independent controlled cohort: repeat a verified hold near the review
    # boundary, then issue a held-out order after the hold centroid has moved.
    path = tmp_path / "post-gate.db"
    monkeypatch.setenv("PARTS_DB_PATH", str(path))
    runtime = PartsScorer(path)
    cfg = Config()
    hold, review = [cfg.bootstrap_centroids[0, cfg.get_action_index(a)] for a in ("hold", "review")]
    for i in range(28):
        fraction = .46 if i < 27 else .51
        factors = dict(zip(cfg.factors, (hold + fraction*(review-hold)).tolist()))
        # A new supplier keeps entity offsets neutral in this centroid comparison.
        seed_one(runtime, dict(category="brakes", supplier_id=f"supplier-{i}",
                               factors=factors, ground_truth="hold"), str(i))
    learned = read(client, "preview/performance")["jev"]
    assert (learned["learned_correct"], learned["cold_correct"]) == (28, 27)
    assert learned["delta_pp"] == pytest.approx(100/28)


def test_entity_read(client):
    e = read(client, "entity/national-pdc")
    canonical = read(client, "entity/supplier-national-pdc")
    assert canonical == e and e["entity_count"] == len(e["quality_observations"]) > 0
    assert e["profile"]["margin_pct"] == .42 and e["profile"]["fill_rate"] == .99 and e["comparable_group"]["donor_count"] == 0
    orders = read(client, "preview/orders")["orders"]
    matching = [o for o in orders if o["supplier_id"] == e["supplier_id"]]
    residual = sum(1-.95-o["factors"]["quality_return"] for o in matching)
    assert e["entity_offset"] == pytest.approx(residual/(len(matching)+5))
    assert read(client, "entity/new-local")["entity_count"] == 0
    assert client.get("/api/parts/entity/unknown").status_code == 404


def test_invoice_isolation(client, preview_graph, monkeypatch):
    # Use the request-time reader for the graph seeded by this test.
    monkeypatch.setattr(app.state, "materializer", None)
    invoice = client.get("/api/s2p/preview/queue")
    assert invoice.status_code == 200 and invoice.json()["invoices"]
    assert all("invoice_id" in i for i in invoice.json()["invoices"])
    orders = read(client, "preview/orders")["orders"]
    assert all("invoice_id" not in o and o["order_id"].startswith("PO-") for o in orders)
    assert Counter(o["category"] for o in orders)["brakes"] == 20
