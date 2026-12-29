"""Parts inference and its transactional SQLite demo ledger.

The SDK supplies prediction and GAE supplies centroid updates. The ledger commits
the final, entity observation and model checkpoint together, including on retries.
"""

import json
import os
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path
from uuid import uuid4

import numpy as np
from copilot_sdk.config import GraphConfig
from copilot_sdk.config.graph_config import resolve_profile
from copilot_sdk.graph.factory import create_graph_store
from copilot_sdk.scoring.scorer import CompoundingScorer
from gae import ProfileScorer
from gae.calibration import check_conservation, compute_theta_min

from .config import PartsIntelligenceConfig


class PartsConflict(ValueError):
    """An issuance key, receipt or evidence ID already binds another payload."""


_SCHEMA = """
CREATE TABLE IF NOT EXISTS decisions (
    receipt TEXT PRIMARY KEY, issue_key TEXT UNIQUE NOT NULL, request TEXT NOT NULL,
    category TEXT NOT NULL, entity TEXT NOT NULL, action TEXT NOT NULL,
    prior_quality_risk REAL NOT NULL, response TEXT NOT NULL, cold_action TEXT NOT NULL,
    issued_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE INDEX IF NOT EXISTS parts_category ON decisions(category);
CREATE INDEX IF NOT EXISTS parts_entity ON decisions(entity);
CREATE TABLE IF NOT EXISTS finals (
    receipt TEXT PRIMARY KEY REFERENCES decisions(receipt), evidence TEXT UNIQUE NOT NULL,
    request TEXT NOT NULL, confirmed INTEGER NOT NULL, quality REAL, response TEXT
);
CREATE TABLE IF NOT EXISTS model (
    id INTEGER PRIMARY KEY CHECK (id=1), revision INTEGER NOT NULL, checkpoint TEXT NOT NULL
);
"""


def canonical(payload: dict) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)


def category_gate(category: str, issued: int, v: int, correct: int) -> dict:
    alpha = v / issued if issued else 0.0
    q = correct / v if v else None
    theta = compute_theta_min(alpha, v) if v else None
    check = check_conservation(alpha, q, v, theta) if v else None
    # Four units lost on an error, one gained on a correct choice.
    opened = (v >= PartsIntelligenceConfig.verification_floor and check.status == "GREEN"
              and q is not None and q >= PartsIntelligenceConfig.conservation_recent_q_threshold)
    return dict(category=category, verified=v, alpha=alpha, q=q, theta=theta,
                signal=float(check.signal) if check else 0.0, status="OPEN" if opened else "CLOSED")


def build_profile(cfg: PartsIntelligenceConfig) -> ProfileScorer:
    return ProfileScorer(mu=cfg.bootstrap_centroids.copy(), actions=list(cfg.actions),
                         categories=list(cfg.categories), factors=list(cfg.factors),
                         profile=cfg.get_calibration_profile(), eta_override=cfg.eta_override)


class PartsScorer:
    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.config = cfg = PartsIntelligenceConfig()
        profile = build_profile(cfg)
        # Read-only SDK predictions use this isolated adapter. All durable demo
        # state lives in the dedicated SQLite file, including the learned model.
        runtime_profile = resolve_profile(os.environ.get("PARTS_PROFILE") or resolve_profile(domain="s2p"))
        graph_config = GraphConfig.load(cfg.domain, profile=runtime_profile, overrides={"domain": cfg.domain})
        graph = create_graph_store(config=graph_config, decision_id_prefix="PARTS-")
        self.scorer = CompoundingScorer(cfg, profile, graph, profile=runtime_profile)
        self.initial = self.checkpoint()
        with closing(sqlite3.connect(self.path)) as db:
            db.executescript(_SCHEMA)

    @contextmanager
    def transaction(self, *, write=False):
        with closing(sqlite3.connect(self.path, timeout=15)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            with db:
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                yield db

    def checkpoint(self) -> dict:
        profile = self.scorer.gae_scorer
        # The compact GAE checkpoint omits the per-action learning-rate counters.
        return dict(profile.get_checkpoint_state(), counts=profile.counts.copy(),
                    decision_count=profile.decision_count)

    def restore(self, db: sqlite3.Connection) -> int:
        # The SQLite writer reservation serializes both the shared in-process
        # scorer and separate workers. Always restore after a failed transaction.
        row = db.execute("SELECT revision, checkpoint FROM model WHERE id=1").fetchone()
        state = json.loads(row["checkpoint"]) if row else self.initial
        profile = self.scorer.gae_scorer
        profile.restore_checkpoint_state(state)
        profile.counts = np.array(state["counts"], dtype=int, copy=True)
        profile.decision_count = state["decision_count"]
        return row["revision"] if row else 0

    def gate(self, db: sqlite3.Connection, category: str) -> dict:
        counts = db.execute("""
            SELECT COUNT(*) AS issued, COUNT(f.receipt) AS verified, SUM(f.confirmed) AS correct
            FROM (SELECT receipt FROM decisions WHERE category=? ORDER BY rowid DESC LIMIT ?) d
            LEFT JOIN finals f ON f.receipt=d.receipt
        """, (category, self.config.conservation_recent_window)).fetchone()
        return category_gate(category, counts["issued"], counts["verified"], counts["correct"] or 0)

    def gates(self) -> dict:
        with self.transaction() as db:
            return {"categories": [self.gate(db, category) for category in self.config.categories]}

    def health(self) -> dict:
        with self.transaction() as db:
            counts = dict.fromkeys(self.config.categories, 0)
            counts.update(dict(db.execute("SELECT category, COUNT(*) FROM decisions GROUP BY category")))
            return dict(status="ok", scorer="parts", decision_count=sum(counts.values()), category_counts=counts)

    def score(self, key: str, body: dict) -> dict:
        request = canonical(body)
        category, entity = body["category"], body["entity_id"]
        with self.transaction(write=True) as db:
            old = db.execute("SELECT request, response FROM decisions WHERE issue_key=?", (key,)).fetchone()
            if old:
                if old["request"] != request:
                    raise PartsConflict("Idempotency-Key already used for a different score")
                return json.loads(old["response"])
            revision = self.restore(db)
            # outcome_quality is a unit quality signal. Estimate the residual
            # against the raw forecast, shrinking it by five prior observations.
            n, residual = db.execute("""
                SELECT COUNT(*), SUM(1.0 - f.quality - d.prior_quality_risk)
                FROM decisions d JOIN finals f ON f.receipt=d.receipt
                WHERE d.entity=? AND d.category=? AND f.quality IS NOT NULL
            """, (entity, category)).fetchone()
            offset = (residual or 0.0) / (n + 5)
            raw = body["factors"]
            adjusted = dict(raw, quality_return=min(1.0, max(0.0, raw["quality_return"] + offset)))
            prediction = self.scorer.score_read_only(adjusted, category)
            cold = self.scorer.score_with_centroids(self.config.bootstrap_centroids, adjusted, category)
            ranked = sorted(zip(self.config.actions, prediction.probabilities), key=lambda pair: -pair[1])
            response = dict(receipt_id=str(uuid4()), action=prediction.action, confidence=prediction.confidence,
                            ranked=[dict(action=a, probability=p) for a, p in ranked],
                            tier="PROPOSE" if self.gate(db, category)["status"] == "OPEN" else "SHADOW",
                            revision=revision, entity_offset=offset, entity_count=n)
            db.execute("""INSERT INTO decisions
                       (receipt, issue_key, request, category, entity, action, prior_quality_risk, response, cold_action)
                       VALUES (?,?,?,?,?,?,?,?,?)""",
                       (response["receipt_id"], key, request, category, entity, prediction.action,
                        raw["quality_return"], canonical(response), cold.action))
            return response

    def verify(self, body: dict) -> dict:
        request = canonical(body)
        receipt, evidence = body["receipt_id"], body["evidence_id"]
        with self.transaction(write=True) as db:
            decision = db.execute("SELECT * FROM decisions WHERE receipt=?", (receipt,)).fetchone()
            if decision is None:
                raise KeyError(receipt)
            old = db.execute("SELECT request, response FROM finals WHERE receipt=? OR evidence=?",
                             (receipt, evidence)).fetchone()
            if old:
                if old["request"] != request:
                    raise PartsConflict("Receipt or evidence already finalized with different data")
                return json.loads(old["response"])
            action = body["executed_action"]
            confirmed = action == decision["action"]
            db.execute("INSERT INTO finals(receipt,evidence,request,confirmed,quality) VALUES (?,?,?,?,?)",
                       (receipt, evidence, request, confirmed, body.get("outcome_quality")))
            category = decision["category"]
            gate = self.gate(db, category)
            learned = False
            if gate["status"] == "OPEN":
                revision = self.restore(db)
                raw = json.loads(decision["request"])["factors"]
                profile = self.scorer.gae_scorer
                update = profile.update(np.array([raw[f] for f in self.config.factors]),
                                        self.config.get_category_index(category),
                                        self.config.get_action_index(decision["action"]), confirmed,
                                        gt_action_index=self.config.get_action_index(action))
                learned = update.outcome == "applied"
                if learned:
                    state = json.dumps(self.checkpoint(), default=lambda array: array.tolist(), allow_nan=False)
                    db.execute("INSERT OR REPLACE INTO model VALUES (1,?,?)", (revision + 1, state))
            response = dict(receipt_id=receipt, evidence_id=evidence, verdict="CONFIRM" if confirmed else "OVERRIDE",
                            gate=gate, learned=learned)
            db.execute("UPDATE finals SET response=? WHERE receipt=?", (canonical(response), receipt))
            return response
