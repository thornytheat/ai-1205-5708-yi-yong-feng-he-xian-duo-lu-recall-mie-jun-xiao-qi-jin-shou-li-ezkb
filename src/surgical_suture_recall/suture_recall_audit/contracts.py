"""Public contracts for offline retrieval evaluation and procurement/ban audit ledger."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class QueryEvalCase:
    """Single clinical retrieval evaluation case with ground-truth relevant SKUs."""

    query_id: str
    ranked_skus: tuple[str, ...]
    relevant_skus: tuple[str, ...]
    banned_skus: tuple[str, ...] = ()
    k: int = 5


@dataclass(frozen=True)
class QueryEvalMetrics:
    """Per-query IR and sterile-safety metrics with explicit empty-relevant status."""

    query_id: str
    status_code: str
    ndcg_at_k: float
    recall_at_k: float
    mrr: float
    ban_leakage_rate: float
    relevant_count: int
    hit_count: int
    k: int


@dataclass(frozen=True)
class BatchEvalSummary:
    """Aggregated evaluation summary separating valid-ground-truth and empty-relevant queries."""

    total_queries: int
    valid_query_count: int
    empty_relevant_count: int
    macro_valid_ndcg: float
    macro_all_ndcg: float
    macro_valid_recall: float
    macro_mrr: float
    max_ban_leakage_rate: float
    per_query: tuple[QueryEvalMetrics, ...]


@dataclass(frozen=True)
class ProcurementAuditRecord:
    """Dual manifest audit record: eligible procurement list + recalled/expired ban manifest."""

    entry_id: str
    query_id: str
    department: str
    policy_version: int
    policy_hash: str
    eligible_procurement_list: tuple[dict, ...]
    banned_lot_manifest: tuple[dict, ...]
    created_at: str
    diagnostics: dict[str, object] = field(default_factory=dict)
