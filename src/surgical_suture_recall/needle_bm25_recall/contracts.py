"""Public contracts for field-weighted BM25+ sparse suture & needle recall."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class BM25Config:
    """BM25+ hyperparameters and per-field boost weights."""

    k1: float = 1.5
    b: float = 0.72
    delta: float = 0.5
    cache_capacity: int = 256
    field_weights: dict[str, float] = field(
        default_factory=lambda: {
            "usp_gauge": 3.0,
            "material_family": 2.6,
            "needle_geometry": 2.2,
            "clinical_indication": 1.4,
            "sku_code": 2.8,
        }
    )


@dataclass(frozen=True)
class BM25Hit:
    """Single sparse recall candidate with per-field BM25+ score attribution."""

    sku_id: str
    lot_no: str
    raw_score: float
    matched_fields: tuple[str, ...]
    matched_terms: tuple[str, ...]
    exact_spec_bonus: float


@dataclass(frozen=True)
class BM25RecallResult:
    """Sparse recall batch output with cache provenance and policy binding."""

    query_signature: str
    policy_version: int
    policy_hash: str
    cache_status: str
    hits: tuple[BM25Hit, ...]


@dataclass(frozen=True)
class BM25CacheStats:
    """Cache hit/miss/eviction counters for policy-hash invalidation auditing."""

    active_policy_version: int
    active_policy_hash: str
    cached_entries: int
    hits: int
    misses: int
    policy_invalidations: int
