"""Seed the live S2P backend (port 8002) with 30 parts orders."""
import requests, json, os, uuid

DATA_DIR = os.environ.get("CLAUDE_S2P", os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
ORDERS_FILE = os.path.join(DATA_DIR, "data", "parts_orders.json")

data = json.load(open(ORDERS_FILE))
orders = data["orders"]
API = "http://localhost:8002"

print(f"Seeding {len(orders)} orders against {API}...")

scored = verified = errors = 0

for order in orders:
    oid = order["order_id"]
    idem_key = str(uuid.uuid4())
    payload = {
        "reference": {"reference_id": oid},
        "category": order["category"],
        "factors": order["factors"],
        "entity_id": order.get("supplier_id", f"supplier-{oid}"),
    }
    headers = {"Idempotency-Key": idem_key}
    try:
        r = requests.post(f"{API}/api/parts/score", json=payload, headers=headers, timeout=10)
        r.raise_for_status()
        receipt = r.json()
        scored += 1

        truth = order.get("ground_truth", receipt["action"])
        verify_payload = {
            "receipt_id": receipt["receipt_id"],
            "evidence_id": f"ev-{oid}",
            "executed_action": truth,
            "observed_at": "2026-12-29T06:00:00+00:00",
        }
        rv = requests.post(f"{API}/api/parts/verify", json=verify_payload, timeout=10)
        rv.raise_for_status()
        verified += 1

        match = "ok" if receipt["action"] == truth else "MISMATCH"
        print(f"  {oid}: scored={receipt['action']}, truth={truth} [{match}]")
    except Exception as e:
        errors += 1
        # Show response body for debugging
        body = ""
        if hasattr(e, 'response') and e.response is not None:
            body = e.response.text[:200]
        print(f"  {oid}: ERROR - {e} {body}")

print(f"\nDone: {scored} scored, {verified} verified, {errors} errors")
