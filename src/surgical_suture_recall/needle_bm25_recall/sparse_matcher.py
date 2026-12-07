"""Field-weighted BM25+ inverted index with policy-hash-keyed LRU cache."""

from __future__ import annotations

import math
from collections import OrderedDict

from surgical_suture_recall.core import ReasonCode, compute_sha256_json
from surgical_suture_recall.needle_bm25_recall.contracts import (
    BM25CacheStats,
    BM25Config,
    BM25Hit,
    BM25RecallResult,
)
from surgical_suture_recall.suture_spec_lexer.contracts import (
    ParsedSutureQuery,
    SutureSpecRecord,
)


class FieldBM25Index:
    """Multi-field BM25+ inverted index with policy-bound cache invalidation."""

    def __init__(self, config: BM25Config | None = None) -> None:
        self._cfg = config or BM25Config()
        self._records: dict[str, SutureSpecRecord] = {}
        self._field_docs: dict[str, dict[str, tuple[str, ...]]] = {}
        self._postings: dict[str, dict[str, dict[str, int]]] = {}
        self._avg_dl: dict[str, float] = {}
        self._doc_lens: dict[str, dict[str, int]] = {}
        self._index_digest: str = ""
        self._active_policy_version: int = 0
        self._active_policy_hash: str = ""
        self._cache: OrderedDict[tuple[str, int, str, str, int], BM25RecallResult] = OrderedDict()
        self._hits_count: int = 0
        self._misses_count: int = 0
        self._policy_invalidations: int = 0

    @property
    def index_digest(self) -> str:
        """Return deterministic digest of indexed catalog specifications."""
        return self._index_digest

    def build(
        self,
        records: list[SutureSpecRecord],
        record_fields: dict[str, dict[str, tuple[str, ...]]],
        policy_version: int,
        policy_hash: str,
    ) -> str:
        """Build inverted posting lists per field and bind initial policy version/hash."""
        self._records = {r.sku_id: r for r in records}
        self._field_docs = dict(record_fields)
        self._postings = {field: {} for field in self._cfg.field_weights}
        self._doc_lens = {field: {} for field in self._cfg.field_weights}
        self._avg_dl = {}

        for field_name in self._cfg.field_weights:
            total_len = 0
            for sku_id, fields in self._field_docs.items():
                tokens = fields.get(field_name, ())
                self._doc_lens[field_name][sku_id] = len(tokens)
                total_len += len(tokens)
                tf_map: dict[str, int] = {}
                for tok in tokens:
                    tf_map[tok] = tf_map.get(tok, 0) + 1
                for tok, tf in tf_map.items():
                    self._postings[field_name].setdefault(tok, {})[sku_id] = tf
            n_docs = max(1, len(self._field_docs))
            self._avg_dl[field_name] = max(1.0, total_len / n_docs)

        self._index_digest = compute_sha256_json(
            sorted((sku, sorted(f.items())) for sku, f in self._field_docs.items())
        )[:20]
        self._active_policy_version = policy_version
        self._active_policy_hash = policy_hash
        self._cache.clear()
        return self._index_digest

    def invalidate_for_policy(self, policy_version: int, policy_hash: str) -> int:
        """Invalidate cached recall results when upstream policy version/hash advances."""
        if policy_version == self._active_policy_version and policy_hash == self._active_policy_hash:
            return 0
        evicted = len(self._cache)
        self._cache.clear()
        self._active_policy_version = policy_version
        self._active_policy_hash = policy_hash
        self._policy_invalidations += 1
        return evicted

    def cache_stats(self) -> BM25CacheStats:
        """Return cache telemetry for diagnostics and tests."""
        return BM25CacheStats(
            active_policy_version=self._active_policy_version,
            active_policy_hash=self._active_policy_hash,
            cached_entries=len(self._cache),
            hits=self._hits_count,
            misses=self._misses_count,
            policy_invalidations=self._policy_invalidations,
        )

    def search(
        self,
        parsed_query: ParsedSutureQuery,
        query_fields: dict[str, tuple[str, ...]],
        top_k: int,
        policy_version: int,
        policy_hash: str,
    ) -> BM25RecallResult:
        """Score catalog SKUs with field-weighted BM25+ using policy-hash-verified cache."""
        if policy_version != self._active_policy_version or policy_hash != self._active_policy_hash:
            self.invalidate_for_policy(policy_version, policy_hash)

        cache_key = (
            self._index_digest,
            policy_version,
            policy_hash,
            parsed_query.canonical_signature,
            top_k,
        )
        cached = self._cache.get(cache_key)
        if cached is not None:
            self._cache.move_to_end(cache_key)
            self._hits_count += 1
            return BM25RecallResult(
                query_signature=cached.query_signature,
                policy_version=cached.policy_version,
                policy_hash=cached.policy_hash,
                cache_status=ReasonCode.CACHE_HIT.value,
                hits=cached.hits,
            )

        self._misses_count += 1
        hits = self._score_all(parsed_query, query_fields, top_k)
        result = BM25RecallResult(
            query_signature=parsed_query.canonical_signature,
            policy_version=policy_version,
            policy_hash=policy_hash,
            cache_status=ReasonCode.CACHE_MISS.value,
            hits=hits,
        )
        self._cache[cache_key] = result
        while len(self._cache) > self._cfg.cache_capacity:
            self._cache.popitem(last=False)
        return result

    def _score_all(
        self,
        parsed_query: ParsedSutureQuery,
        query_fields: dict[str, tuple[str, ...]],
        top_k: int,
    ) -> tuple[BM25Hit, ...]:
        n_docs = len(self._records)
        if n_docs == 0:
            return ()

        scores: dict[str, float] = {}
        matched_fields_map: dict[str, set[str]] = {}
        matched_terms_map: dict[str, set[str]] = {}
        k1 = self._cfg.k1
        b = self._cfg.b
        delta = self._cfg.delta

        for field_name, weight in self._cfg.field_weights.items():
            q_terms = query_fields.get(field_name, ())
            if not q_terms:
                continue
            avg_dl = self._avg_dl.get(field_name, 1.0)
            field_postings = self._postings.get(field_name, {})
            field_doc_lens = self._doc_lens.get(field_name, {})

            for term in q_terms:
                postings = field_postings.get(term)
                if not postings:
                    continue
                df = len(postings)
                idf = math.log(1.0 + (n_docs - df + 0.5) / (df + 0.5))
                for sku_id, tf in postings.items():
                    dl = field_doc_lens.get(sku_id, 1)
                    norm = k1 * (1.0 - b + b * (dl / avg_dl))
                    tf_component = ((tf * (k1 + 1.0)) / (tf + norm)) + delta
                    scores[sku_id] = scores.get(sku_id, 0.0) + weight * idf * tf_component
                    matched_fields_map.setdefault(sku_id, set()).add(field_name)
                    matched_terms_map.setdefault(sku_id, set()).add(term)

        ranked_hits: list[BM25Hit] = []
        for sku_id, record in self._records.items():
            base = scores.get(sku_id, 0.0)
            bonus = self._compute_exact_spec_bonus(parsed_query, record)
            total = base + bonus
            if total <= 0.0:
                continue
            ranked_hits.append(
                BM25Hit(
                    sku_id=sku_id,
                    lot_no=record.lot_no,
                    raw_score=round(total, 6),
                    matched_fields=tuple(sorted(matched_fields_map.get(sku_id, set()))),
                    matched_terms=tuple(sorted(matched_terms_map.get(sku_id, set()))),
                    exact_spec_bonus=round(bonus, 6),
                )
            )

        ranked_hits.sort(key=lambda h: (-h.raw_score, h.sku_id))
        return tuple(ranked_hits[:top_k])

    def _compute_exact_spec_bonus(
        self,
        parsed: ParsedSutureQuery,
        record: SutureSpecRecord,
    ) -> float:
        bonus = 0.0
        if parsed.usp_gauge and parsed.usp_gauge == record.usp_gauge:
            bonus += 2.4
        if parsed.material_family and parsed.material_family == record.material_family:
            bonus += 1.8
        if parsed.needle_curvature and parsed.needle_curvature == record.needle_curvature:
            bonus += 1.0
        if parsed.needle_point and parsed.needle_point == record.needle_point:
            bonus += 1.2
        if parsed.needle_length_mm is not None:
            diff_mm = abs(parsed.needle_length_mm - record.needle_length_mm)
            if diff_mm <= 1.0:
                bonus += 1.2
            elif diff_mm <= 4.0:
                bonus += 0.5
        if parsed.absorbable_intent is not None and parsed.absorbable_intent != record.absorbable:
            bonus -= 3.5
        return max(0.0, bonus)
