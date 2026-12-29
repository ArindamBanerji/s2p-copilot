"""Parts scoring axes, calibration and immutable bootstrap geometry."""

import json
import os
from pathlib import Path

import numpy as np
from copilot_sdk.scoring.config import DomainShape
from gae import CalibrationProfile


DATA_DIR = Path(__file__).resolve().parents[4] / "data"


def receipt_path() -> Path:
    return Path(os.environ.get("PARTS_DB_PATH", DATA_DIR / "parts_demo.db"))


class PartsIntelligenceConfig:
    domain = name = "parts"
    categories = ("brakes", "filters", "electrical", "body", "fluids", "tires")
    actions = ("order", "review", "alternate", "hold")
    factors = ("price_variance", "lead_time", "fill_rate", "quality_return", "margin_impact")
    n_categories, n_actions, n_factors = len(categories), len(actions), len(factors)
    shape = DomainShape(n_categories, n_actions, n_factors, categories, actions, factors)
    penalty_ratio = 4.0
    temperature = tau = 0.1
    eta_confirm = 0.05
    eta_override = 0.01
    plateau_config = None
    conservation_recent_window = 100
    conservation_recent_q_threshold = penalty_ratio / (1.0 + penalty_ratio)
    verification_floor = 20

    def __init__(self) -> None:
        self.bootstrap_centroids = self.get_profile_centroids()

    @classmethod
    def get_initial_centroids(cls) -> dict:
        data = json.loads((DATA_DIR / "parts_initial_centroids.json").read_text(encoding="utf-8"))
        if set(data) != set(cls.categories) or any(set(row) != set(cls.actions) for row in data.values()):
            raise ValueError("parts centroid labels differ from the domain configuration")
        return data

    @classmethod
    def get_profile_centroids(cls) -> np.ndarray:
        data = cls.get_initial_centroids()
        tensor = np.array([[data[c][a] for a in cls.actions] for c in cls.categories], dtype=float)
        if tensor.shape != cls.shape.tensor_shape or not np.all((tensor >= 0) & (tensor <= 1)):
            raise ValueError("parts centroids must be 6 x 4 x 5 finite unit coordinates")
        return tensor

    @classmethod
    def get_sigma_profile(cls) -> list[float]:
        return [0.15] * cls.n_factors

    @classmethod
    def get_calibration_profile(cls) -> CalibrationProfile:
        return CalibrationProfile(temperature=cls.temperature, learning_rate=cls.eta_confirm,
                                  penalty_ratio=cls.penalty_ratio)

    @classmethod
    def get_categories(cls) -> list[str]:
        return list(cls.categories)

    @classmethod
    def get_actions(cls) -> list[str]:
        return list(cls.actions)

    @classmethod
    def get_factors(cls) -> list[str]:
        return list(cls.factors)

    get_category_index = staticmethod(categories.index)
    get_action_index = staticmethod(actions.index)
    get_factor_index = staticmethod(factors.index)
