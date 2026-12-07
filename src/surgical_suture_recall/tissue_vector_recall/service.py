"""Public service facade for dense tissue profile & tensile retention vector recall."""

from __future__ import annotations

from surgical_suture_recall.suture_spec_lexer.contracts import (
    ParsedSutureQuery,
    SutureSpecRecord,
)
from surgical_suture_recall.tissue_vector_recall.contracts import (
    DenseRecallResult,
    TissueVectorConfig,
)
from surgical_suture_recall.tissue_vector_recall.tensile_ann import (
    TensileVectorIndex,
    stabilized_logsumexp,
    stabilized_softmax,
    tensile_retention_at_day,
)


class TissueVectorService:
    """Manages 12-dim biomechanical indexing and dense tensile-curve recall."""

    def __init__(self, config: TissueVectorConfig | None = None) -> None:
        self._index = TensileVectorIndex(config=config)

    def index_catalog(self, records: list[SutureSpecRecord]) -> int:
        """Encode and index catalog sutures into the 12-dim dense vector space."""
        return self._index.index_records(records)

    def recall(
        self,
        parsed_query: ParsedSutureQuery,
        top_k: int = 12,
        temperature: float | None = None,
    ) -> DenseRecallResult:
        """Retrieve top-K sutures ranked by tissue profile cosine and tensile retention."""
        return self._index.search(parsed_query=parsed_query, top_k=top_k, temperature=temperature)

    def compute_tensile_retention(self, half_life_days: float, day: float) -> float:
        """Compute remaining tensile fraction at healing day for diagnostics."""
        return tensile_retention_at_day(half_life_days=half_life_days, day=day)

    def stable_logsumexp(self, logits: list[float] | tuple[float, ...], temperature: float = 1.0) -> float:
        """Compute numerically stable temperature-scaled LogSumExp."""
        return stabilized_logsumexp(logits=logits, temperature=temperature)

    def stable_softmax(
        self,
        logits: list[float] | tuple[float, ...],
        temperature: float = 1.0,
    ) -> tuple[float, ...]:
        """Compute numerically stable temperature-scaled softmax probabilities."""
        return stabilized_softmax(logits=logits, temperature=temperature)
