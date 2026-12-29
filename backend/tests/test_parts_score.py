from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.domains.parts.config import PartsIntelligenceConfig
from app.domains.parts.scorer import PartsScorer
from app.main import app
from app.routers.parts import get_parts_scorer, router


@pytest.fixture
def client(tmp_path, monkeypatch):
    runtime = PartsScorer(tmp_path / "parts.sqlite3")
    monkeypatch.setitem(app.dependency_overrides, get_parts_scorer, lambda: runtime)
    return TestClient(app)


def order(category="brakes"):
    return dict(reference={"reference_id": "RO-1"}, category=category, entity_id="supplier-national-pdc",
                factors=dict(price_variance=.1, lead_time=.3, fill_rate=.06, quality_return=.08, margin_impact=.1))


def issue(client, body=None, key=None):
    return client.post("/api/parts/score", json=body or order(), headers={"Idempotency-Key": key or str(uuid4())})


def final(score):
    return dict(receipt_id=score["receipt_id"], evidence_id=str(uuid4()), executed_action=score["action"],
                observed_at="2026-12-29T10:00:00Z", outcome_quality=.8)


def test_parts_score_endpoint(client):
    with ThreadPoolExecutor(2) as pool:
        responses = list(pool.map(lambda _: issue(client, key="same"), range(2)))
    response = responses[0]
    assert response.status_code == 200, response.text
    data = response.json()
    assert data == responses[1].json()
    assert data["receipt_id"] and data["action"] in PartsIntelligenceConfig.actions
    assert data["ranked"][0]["action"] == data["action"] and 0 <= data["confidence"] <= 1
    assert data["entity_count"] == 0 and data["tier"] == "SHADOW"
    assert client.get("/api/parts/health").json()["decision_count"] == 1
    assert issue(client, order("body"), key="same").status_code == 409
    assert client.post("/api/parts/score", json=order()).status_code == 422


def test_parts_verify_endpoint(client):
    evidence = final(issue(client).json())
    evidence["executed_action"] = "hold"
    url = "/api/parts/verify"
    assert client.put(url, json=evidence).status_code == 405
    assert client.post(url, json=evidence | {"observed_at": "2026-12-29T10:00:00"}).status_code == 422
    result = client.post(url, json=evidence).json()
    assert result["verdict"] == "OVERRIDE" and result["gate"]["verified"] == 1 and not result["learned"]
    assert client.post(url, json=evidence).json() == result
    assert client.post(url, json=evidence | {"executed_action": "review"}).status_code == 409
    assert client.post(url, json=evidence | {"receipt_id": "missing"}).status_code == 404


def test_parts_gate_endpoint(client):
    categories = client.get("/api/parts/gate").json()["categories"]
    assert [g["category"] for g in categories] == list(PartsIntelligenceConfig.categories)
    assert all(g["verified"] == g["alpha"] == g["signal"] == 0 and g["q"] is None and
               g["theta"] is None and g["status"] == "CLOSED" for g in categories)
    for i in range(20):
        score = issue(client).json()
        if i == 0:
            cold_ranking = score["ranked"]
        evidence = final(score)
        result = client.post("/api/parts/verify", json=evidence)
        assert result.status_code == 200, result.text
        gate = result.json()["gate"]
        assert gate["verified"] == i + 1 and gate["alpha"] == gate["q"] == 1
        assert result.json()["learned"] == (i == 19)
    assert gate["status"] == "OPEN" and gate["signal"] >= gate["theta"]
    # A fresh supplier has zero entity offset, so a change here comes from learning.
    learned_score = issue(client, order() | {"entity_id": "supplier-new-local"}).json()
    assert learned_score["revision"] == 1 and learned_score["entity_offset"] == 0
    assert learned_score["ranked"] != cold_ranking
    assert all(g["status"] == "CLOSED" for g in client.get("/api/parts/gate").json()["categories"][1:])
    # With a 4:1 penalty, six adverse outcomes drop agreement below break-even.
    for _ in range(6):
        evidence = final(issue(client).json())
        evidence["executed_action"] = "hold" if evidence["executed_action"] != "hold" else "review"
        last = client.post("/api/parts/verify", json=evidence).json()
    assert last["gate"]["q"] < .8 and last["gate"]["status"] == "CLOSED" and not last["learned"]


def test_parts_invoice_isolation(client, isolated_app_graph_state):
    store = app.state.scorer.graph_store
    before = store.count_decisions(domain="s2p")
    evidence = final(issue(client).json())
    assert client.post("/api/parts/verify", json=evidence).status_code == 200
    assert store.count_decisions(domain="s2p") == before
    gate = client.get("/api/parts/gate").json()
    invoice = dict(event_id=str(uuid4()), category="price_variance", amount=100, supplier_id="SUP-001",
                   match_status=.9, amount_variance_ratio=.1, duplicate_score=.1,
                   supplier_exception_history=.1, payment_terms_impact=.4,
                   commodity_index_correlation=.5, tax_regulatory_compliance=.9)
    response = client.post("/api/s2p/score", json=invoice)
    assert response.status_code == 200, response.text
    assert store.count_decisions(domain="s2p") == before + 1
    assert client.get("/api/parts/gate").json() == gate
    assert client.get("/api/parts/health").json()["decision_count"] == 1


def test_parts_scorer_restart(tmp_path):
    def start():
        service = FastAPI()
        service.include_router(router)
        runtime = PartsScorer(tmp_path / "restart.sqlite3")
        service.dependency_overrides[get_parts_scorer] = lambda: runtime
        return TestClient(service)

    with start() as first:
        for i in range(5):
            score = issue(first, key=str(i)).json()
            assert first.post("/api/parts/verify", json=final(score)).status_code == 200
        gates = first.get("/api/parts/gate").json()
    with start() as second:
        assert second.get("/api/parts/health").json()["decision_count"] == 5
        assert second.get("/api/parts/gate").json() == gates
        assert issue(second, key="4").json() == score
        next_score = issue(second).json()
        assert next_score["entity_count"] == 5
        assert next_score["entity_offset"] == pytest.approx((1 - .8 - .08) * 5 / 10)
        for i in range(15):
            evidence = final(next_score if i == 0 else issue(second).json())
            result = second.post("/api/parts/verify", json=evidence).json()
        assert result["learned"] and result["gate"]["status"] == "OPEN"
        trained = issue(second).json()
    with start() as third:
        restored = issue(third).json()
        assert restored["revision"] == trained["revision"] == 1
        assert restored["ranked"] == trained["ranked"]
        assert restored["entity_offset"] == trained["entity_offset"]


def test_parts_category_validation(client):
    assert issue(client, order("engines")).status_code == 422
    bad = order()
    bad["factors"]["unknown_factor"] = bad["factors"].pop("fill_rate")
    assert issue(client, bad).status_code == 422
    for category in PartsIntelligenceConfig.categories:
        response = issue(client, order(category))
        assert response.status_code == 200
    evidence = final(response.json()) | {"executed_action": "approve"}
    assert client.post("/api/parts/verify", json=evidence).status_code == 422
