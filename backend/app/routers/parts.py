"""Dealership parts endpoints, served alongside invoice procurement."""

import os
from datetime import timezone
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal

from copilot_sdk.config import GraphConfigError
from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import AfterValidator, AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, field_validator

from app.domains.parts.config import DATA_DIR, PartsIntelligenceConfig
from app.domains.parts.scorer import PartsConflict, PartsScorer


router = APIRouter(prefix="/api/parts", tags=["parts"])
Identifier = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=250)]
Unit = Annotated[float, Field(ge=0, le=1, allow_inf_nan=False, strict=True)]


def validate_factors(values: dict[str, float]) -> dict[str, float]:
    if set(values) != set(PartsIntelligenceConfig.factors):
        raise ValueError("Expected exactly the five parts factors")
    return values


Factors = Annotated[dict[str, Unit], AfterValidator(validate_factors)]


class PartsModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Reference(PartsModel):
    reference_id: Identifier


class Score(PartsModel):
    reference: Reference
    category: str
    factors: Factors
    entity_id: Identifier

    @field_validator("category")
    @classmethod
    def valid_category(cls, value: str) -> str:
        if value not in PartsIntelligenceConfig.categories:
            raise ValueError(f"Unknown parts category: {value}")
        return value


class Verification(PartsModel):
    receipt_id: Identifier
    evidence_id: Identifier
    executed_action: str
    observed_at: AwareDatetime
    factors: Factors | None = None
    outcome_quality: Unit | None = None

    @field_validator("executed_action")
    @classmethod
    def valid_action(cls, value: str) -> str:
        if value not in PartsIntelligenceConfig.actions:
            raise ValueError(f"Unknown parts action: {value}")
        return value

    @field_validator("observed_at", mode="before")
    @classmethod
    def iso_timestamp(cls, value: object) -> object:
        if not isinstance(value, str) or "T" not in value.upper():
            raise ValueError("Expected an ISO timestamp with timezone")
        return value


class RankedAction(PartsModel):
    action: str
    probability: Unit


class ScoreReceipt(PartsModel):
    receipt_id: str
    action: str
    confidence: Unit
    ranked: list[RankedAction]
    tier: Literal["SHADOW", "PROPOSE"]
    revision: int
    entity_offset: float
    entity_count: int


class CategoryGate(PartsModel):
    category: str
    status: Literal["OPEN", "CLOSED"]
    verified: int
    alpha: Unit
    q: Unit | None
    signal: float
    theta: float | None


class FinalReceipt(PartsModel):
    receipt_id: str
    evidence_id: str
    verdict: Literal["CONFIRM", "OVERRIDE"]
    gate: CategoryGate
    learned: bool


class Gates(PartsModel):
    categories: list[CategoryGate]


class Health(PartsModel):
    status: str
    scorer: str
    decision_count: int
    category_counts: dict[str, int]


@lru_cache(maxsize=1)
def get_parts_scorer() -> PartsScorer:
    try:
        return PartsScorer(Path(os.environ.get("PARTS_DB_PATH", DATA_DIR / "parts_demo.db")))
    except GraphConfigError as exc:
        raise HTTPException(503, "Parts graph configuration unavailable for this profile") from exc


Runtime = Annotated[PartsScorer, Depends(get_parts_scorer)]


@router.post("/score", response_model=ScoreReceipt)
def score(body: Score, runtime: Runtime, key: Annotated[Identifier, Header(alias="Idempotency-Key")]) -> dict:
    try:
        return runtime.score(key, body.model_dump())
    except PartsConflict as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/verify", response_model=FinalReceipt)
def verify(body: Verification, runtime: Runtime) -> dict:
    data = body.model_dump(mode="json")
    data["observed_at"] = body.observed_at.astimezone(timezone.utc).isoformat()
    try:
        return runtime.verify(data)
    except KeyError as exc:
        raise HTTPException(404, "Unknown parts receipt") from exc
    except PartsConflict as exc:
        raise HTTPException(409, str(exc)) from exc


@router.get("/gate", response_model=Gates)
def gate(runtime: Runtime) -> dict:
    return runtime.gates()


@router.get("/health", response_model=Health)
def health(runtime: Runtime) -> dict:
    return runtime.health()
