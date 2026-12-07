"""Public service facade for multi-way fusion and IPS position calibration."""

from __future__ import annotations

from surgical_suture_recall.eto_sterile_ban_gate.contracts import BanDecision
from surgical_suture_recall.needle_bm25_recall.contracts import BM25Hit
from surgical_suture_recall.suture_ips_calibrator.contracts import (
    CalibrationResult,
    IPSConfig,
)
from surgical_suture_recall.suture_ips_calibrator.ips_fusion import (
    SutureIPSFusionEngine,
    compute_ips_propensity,
    stable_logsumexp_list,
    stable_softmax_and_entropy,
    welford_zscores,
)
from surgical_suture_recall.suture_spec_lexer.contracts import SutureSpecRecord
from surgical_suture_recall.tissue_vector_recall.contracts import DenseRecallHit


class SutureIPSCalibratorService:
    """Combines sparse+dense recall, applies IPS debiasing, and enforces sterile gate bans."""

    def __init__(self, config: IPSConfig | None = None) -> None:
        self._engine = SutureIPSFusionEngine(config=config)

    def calibrate_and_fuse(
        self,
        query_signature: str,
        records_by_sku: dict[str, SutureSpecRecord],
        bm25_hits: tuple[BM25Hit, ...],
        dense_hits: tuple[DenseRecallHit, ...],
        ban_decisions: dict[str, BanDecision],
        policy_version: int = 1,
        policy_hash: str = "init",
        top_k: int = 8,
    ) -> CalibrationResult:
        """Fuse sparse/dense channels with Z-score+RRF+IPS and partition out banned lots."""
        return self._engine.fuse_and_calibrate(
            query_signature=query_signature,
            records_by_sku=records_by_sku,
            bm25_hits=bm25_hits,
            dense_hits=dense_hits,
            ban_decisions=ban_decisions,
            policy_version=policy_version,
            policy_hash=policy_hash,
            top_k=top_k,
        )

    def invalidate_for_policy(self, policy_version: int, policy_hash: str) -> int:
        """Invalidate calibration cache upon EtO sterile policy updates."""
        return self._engine.invalidate_for_policy(policy_version, policy_hash)

    def logsumexp(self, logits: list[float], temperature: float = 1.0) -> float:
        """Expose stabilized LogSumExp primitive for verification and calibration."""
        return stable_logsumexp_list(logits=logits, temperature=temperature)

    def softmax_with_entropy(
        self,
        logits: list[float],
        temperature: float = 1.0,
    ) -> tuple[float, list[float], float]:
        """Expose stabilized softmax and Shannon entropy."""
        return stable_softmax_and_entropy(logits=logits, temperature=temperature)

    def zscore_normalize(self, values: list[float]) -> list[float]:
        """Expose Welford Z-score normalizer."""
        return welford_zscores(values)

    def propensity_weight(self, exposure_rank: int) -> tuple[float, float]:
        """Compute (propensity, ips_weight) for a catalog exposure rank."""
        return compute_ips_propensity(exposure_rank, self._engine._cfg)

    @property
    def policy_invalidations(self) -> int:
        """Return number of policy-change invalidations observed by this service."""
        return self._engine.policy_invalidations

    @property
    def cached_size(self) -> int:
        """Return number of cached calibration results."""
        return self._engine.cached_size
