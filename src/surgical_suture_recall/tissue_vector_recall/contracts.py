"""Public contracts for dense tissue healing & tensile retention vector recall."""

from __future__ import annotations

from dataclasses import dataclass

TISSUE_FEATURE_NAMES: tuple[str, ...] = (
    "absorbability",
    "monofilament_smoothness",
    "knot_security",
    "tensile_duration_norm",
    "hydrolysis_stability",
    "tissue_reactivity_low",
    "needle_taper_affinity",
    "needle_cutting_affinity",
    "caliber_fineness",
    "needle_length_norm",
    "deep_fascia_fit",
    "subcuticular_cosmetic_fit",
)


@dataclass(frozen=True)
class TissueVectorConfig:
    """Hyperparameters for dense cosine + tensile half-life decay scoring."""

    temperature: float = 0.35
    cosine_weight: float = 0.58
    half_life_weight: float = 0.42
    absorbability_mismatch_penalty: float = 0.65


@dataclass(frozen=True)
class TissueProfileVector:
    """L2-normalized 12-dim biomechanical vector for a suture SKU or query."""

    sku_id: str
    values: tuple[float, ...]
    tensile_half_life_days: float
    absorbable: bool


@dataclass(frozen=True)
class DenseRecallHit:
    """Single dense vector recall candidate with cosine, tensile, and softmax scores."""

    sku_id: str
    lot_no: str
    cosine_similarity: float
    tensile_retention_match: float
    raw_logit: float
    calibrated_affinity: float


@dataclass(frozen=True)
class DenseRecallResult:
    """Dense tissue vector recall output with stabilized LogSumExp diagnostics."""

    query_signature: str
    logsumexp_partition: float
    temperature: float
    hits: tuple[DenseRecallHit, ...]
