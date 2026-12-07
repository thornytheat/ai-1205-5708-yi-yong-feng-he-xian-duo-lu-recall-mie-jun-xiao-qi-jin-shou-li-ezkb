"""Public service facade for BM25+ sparse needle & suture specification recall."""

from __future__ import annotations

from surgical_suture_recall.needle_bm25_recall.contracts import (
    BM25CacheStats,
    BM25Config,
    BM25RecallResult,
)
from surgical_suture_recall.needle_bm25_recall.sparse_matcher import FieldBM25Index
from surgical_suture_recall.suture_spec_lexer.contracts import (
    ParsedSutureQuery,
    SutureSpecRecord,
)


class NeedleBM25Service:
    """Manages sparse BM25+ indexing, recall queries, and policy-bound cache invalidation."""

    def __init__(self, config: BM25Config | None = None) -> None:
        self._index = FieldBM25Index(config=config)

    def build_index(
        self,
        records: list[SutureSpecRecord],
        record_fields: dict[str, dict[str, tuple[str, ...]]],
        policy_version: int = 1,
        policy_hash: str = "init",
    ) -> str:
        """Index normalized suture catalog records and bind active policy version/hash."""
        return self._index.build(
            records=records,
            record_fields=record_fields,
            policy_version=policy_version,
            policy_hash=policy_hash,
        )

    def recall(
        self,
        parsed_query: ParsedSutureQuery,
        query_fields: dict[str, tuple[str, ...]],
        top_k: int = 12,
        policy_version: int = 1,
        policy_hash: str = "init",
    ) -> BM25RecallResult:
        """Execute field-weighted BM25+ recall with policy-hash cache validation."""
        return self._index.search(
            parsed_query=parsed_query,
            query_fields=query_fields,
            top_k=top_k,
            policy_version=policy_version,
            policy_hash=policy_hash,
        )

    def invalidate_for_policy(self, policy_version: int, policy_hash: str) -> int:
        """Invalidate cached BM25 query results upon upstream EtO policy change."""
        return self._index.invalidate_for_policy(policy_version, policy_hash)

    def cache_stats(self) -> BM25CacheStats:
        """Expose cache hit/miss/invalidation statistics."""
        return self._index.cache_stats()
