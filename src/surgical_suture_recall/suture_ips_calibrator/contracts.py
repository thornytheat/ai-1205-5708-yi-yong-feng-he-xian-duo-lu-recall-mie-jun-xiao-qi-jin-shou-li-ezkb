"""Public contracts for multi-way fusion, IPS position debiasing, and calibration."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class IPSConfig:
    """Calibration, RRF, Z-score, and IPS exposure propensity hyperparameters."""

    propensity_alpha: float = 0.55
    propensity_min: float = 0.18
    max_ips_weight: float = 5.5
    rrf_k: int = 30
    zscore_weight: float = 0.55
    rrf_weight: float = 0.45
    bm25_channel_weight: float = 0.52
    dense_channel_weight: float = 0.48
    softmax_temperature: float = 0.85
    ips_boost_strength: float = 0.25


@dataclass(frozen=True)
class CalibratedSutureRank:
    """Single position-debiased suture recommendation with full channel attribution."""

    rank: int
    sku_id: str
    lot_no: str
    bm25_raw: float
    bm25_zscore: float
    dense_raw: float
    dense_zscore: float
    rrf_score: float
    exposure_rank: int
    ips_weight: float
    snips_ctr: float
    fused_score: float
    calibrated_probability: float
    is_tail_boosted: bool


@dataclass(frozen=True)
class ExcludedBannedItem:
    """Banned or recalled suture excluded from procurement ranking."""

    sku_id: str
    lot_no: str
    primary_reason_code: str
    reason_detail: str
    pre_gate_fused_score: float


@dataclass(frozen=True)
class CalibrationDiagnostics:
    """Numerical stability, cache status, and debiasing diagnostics."""

    policy_version: int
    policy_hash: str
    cache_status: str
    logsumexp_value: float
    entropy: float
    eligible_count: int
    banned_excluded_count: int
    tail_items_promoted: int


@dataclass(frozen=True)
class CalibrationResult:
    """Complete output of M5 multi-way fusion and IPS position calibration."""

    eligible_ranked: tuple[CalibratedSutureRank, ...]
    excluded_banned: tuple[ExcludedBannedItem, ...]
    diagnostics: CalibrationDiagnostics
