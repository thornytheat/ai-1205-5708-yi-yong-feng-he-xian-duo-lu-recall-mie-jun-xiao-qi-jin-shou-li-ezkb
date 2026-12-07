"""Public contracts for offline retrieval evaluation and procurement/ban audit ledger."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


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


@dataclass(frozen=True)
class LatePositiveReport:
    """Late-arriving BI positive report with a possibly incompletely transcribed lot number."""

    report_id: str
    lot_fragment: str
    effective_from: str
    reported_at: str
    verified_unrelated_lot_nos: tuple[str, ...] = ()
    note: str = ""

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> LatePositiveReport:
        """Parse a late positive report payload; effective_from defaults to reported_at."""
        reported_at = str(raw.get("reported_at") or "").strip()
        effective_from = str(raw.get("effective_from") or "").strip()
        return cls(
            report_id=str(raw["report_id"]).strip(),
            lot_fragment=str(raw.get("lot_no") or raw.get("lot_fragment") or "").strip(),
            effective_from=effective_from or reported_at,
            reported_at=reported_at,
            verified_unrelated_lot_nos=tuple(
                str(v).strip() for v in raw.get("verified_unrelated_lot_nos", ()) if str(v).strip()
            ),
            note=str(raw.get("note", "")),
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize the report into a JSON-compatible dictionary."""
        return {
            "report_id": self.report_id,
            "lot_no": self.lot_fragment,
            "effective_from": self.effective_from,
            "reported_at": self.reported_at,
            "verified_unrelated_lot_nos": list(self.verified_unrelated_lot_nos),
            "note": self.note,
        }


@dataclass(frozen=True)
class RecallOrderLot:
    """One adjudicated catalog lot line on a recall order."""

    lot_no: str
    sku_ids: tuple[str, ...]
    scope_kind: str
    disposition: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize the adjudicated lot line."""
        return {
            "lot_no": self.lot_no,
            "sku_ids": list(self.sku_ids),
            "scope_kind": self.scope_kind,
            "disposition": self.disposition,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> RecallOrderLot:
        """Deserialize an adjudicated lot line."""
        return cls(
            lot_no=str(raw["lot_no"]),
            sku_ids=tuple(str(s) for s in raw.get("sku_ids", ())),
            scope_kind=str(raw["scope_kind"]),
            disposition=str(raw["disposition"]),
        )


@dataclass(frozen=True)
class RecalledReceipt:
    """A previously issued procurement receipt traced back by a back-filled effective date."""

    entry_id: str
    query_id: str
    department: str
    created_at: str
    matched_lot_nos: tuple[str, ...]
    matched_sku_ids: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        """Serialize the traced receipt reference."""
        return {
            "entry_id": self.entry_id,
            "query_id": self.query_id,
            "department": self.department,
            "created_at": self.created_at,
            "matched_lot_nos": list(self.matched_lot_nos),
            "matched_sku_ids": list(self.matched_sku_ids),
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> RecalledReceipt:
        """Deserialize a traced receipt reference."""
        return cls(
            entry_id=str(raw["entry_id"]),
            query_id=str(raw.get("query_id", "")),
            department=str(raw.get("department", "")),
            created_at=str(raw.get("created_at", "")),
            matched_lot_nos=tuple(str(v) for v in raw.get("matched_lot_nos", ())),
            matched_sku_ids=tuple(str(v) for v in raw.get("matched_sku_ids", ())),
        )


@dataclass(frozen=True)
class RecallOrder:
    """Warehouse recall order adjudicated from a late positive report (idempotent per report)."""

    order_id: str
    report_id: str
    effective_from: str
    created_at: str
    adjudicated_lots: tuple[RecallOrderLot, ...]
    recalled_receipts: tuple[RecalledReceipt, ...]
    idempotent_replay: bool = False
    diagnostics: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Serialize the recall order into a JSON-compatible dictionary."""
        return {
            "order_id": self.order_id,
            "report_id": self.report_id,
            "effective_from": self.effective_from,
            "created_at": self.created_at,
            "adjudicated_lots": [lot.to_dict() for lot in self.adjudicated_lots],
            "recalled_receipts": [rec.to_dict() for rec in self.recalled_receipts],
            "idempotent_replay": self.idempotent_replay,
            "diagnostics": dict(self.diagnostics),
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> RecallOrder:
        """Deserialize a persisted recall order payload."""
        return cls(
            order_id=str(raw["order_id"]),
            report_id=str(raw["report_id"]),
            effective_from=str(raw["effective_from"]),
            created_at=str(raw["created_at"]),
            adjudicated_lots=tuple(
                RecallOrderLot.from_dict(item) for item in raw.get("adjudicated_lots", ())
            ),
            recalled_receipts=tuple(
                RecalledReceipt.from_dict(item) for item in raw.get("recalled_receipts", ())
            ),
            idempotent_replay=bool(raw.get("idempotent_replay", False)),
            diagnostics=dict(raw.get("diagnostics", {})),
        )
