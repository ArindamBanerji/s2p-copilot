import json
from collections import Counter
from decimal import Decimal

import numpy as np

from app.domains.parts.config import DATA_DIR, PartsIntelligenceConfig
from app.domains.s2p.config import S2PDomainConfig


def fixture(name):
    return json.loads((DATA_DIR / f"parts_{name}.json").read_text(encoding="utf-8"), parse_float=Decimal)


def test_parts_config_dimensions():
    cfg = PartsIntelligenceConfig()
    assert cfg.shape.tensor_shape == (6, 4, 5)
    assert cfg.bootstrap_centroids.size == 120
    assert np.isfinite(cfg.bootstrap_centroids).all()
    assert cfg.get_calibration_profile().penalty_ratio == 4
    assert S2PDomainConfig.get_profile_centroids().shape == (5, 5, 8)


def test_parts_fixtures_valid():
    cfg = PartsIntelligenceConfig()
    suppliers = fixture("suppliers")
    ids = {s["supplier_id"] for s in suppliers}
    assert len(ids) == len(suppliers) == 12
    assert all({"fill_rate", "lead_days", "quality_return_rate", "type", "name"} <= s.keys() for s in suppliers)
    manifest = fixture("orders")
    catalog = {s["part_number"]: s for s in manifest["catalog"]}
    orders = manifest["orders"]
    assert len(catalog) == len({o["order_id"] for o in orders}) == len(orders) == 30
    assert Counter(o["category"] for o in orders) == dict.fromkeys(cfg.categories, 2) | {"brakes": 20}
    for order in orders:
        assert catalog[order["part"]]["category"] == order["category"]
        assert order["supplier_id"] in ids and order["ground_truth"] in cfg.actions
        assert set(order["factors"]) == set(cfg.factors)
        assert all(0 <= v <= 1 for v in order["factors"].values())
        quotes = order["quotes"]
        assert len({q["supplier_id"] for q in quotes}) == len(quotes) in (2, 3)
        assert all(q["supplier_id"] in ids and q["quoted_at"].endswith("Z") for q in quotes)
        if order["ground_truth"] == "order":
            assert order["factors"]["fill_rate"] < Decimal("0.1")
            assert order["factors"]["quality_return"] < Decimal("0.3")
        if order["ground_truth"] == "alternate":
            assert order["incumbent_history"]["first_shipment_fill"] < Decimal("0.9")
            assert order["incumbent_history"]["mature_quality_return_rate"] >= Decimal("0.06")
            assert any(q["supplier_id"] != order["supplier_id"] for q in quotes)
    inventory = fixture("inventory")
    assert len({i["part_number"] for i in inventory}) == len(inventory) == 340
    assert all(i["quantity"] * i["cost_each"] == i["total_cost"] > 0 for i in inventory)
    assert sum(i["total_cost"] for i in inventory) == 47000
    cores = fixture("cores")
    assert len({c["core_id"] for c in cores}) == len(cores) == 23
    assert all(c["status"] == "outstanding" and c["deposit_amount"] == 120 for c in cores)
    assert sum(c["deposit_amount"] for c in cores) == 2760
