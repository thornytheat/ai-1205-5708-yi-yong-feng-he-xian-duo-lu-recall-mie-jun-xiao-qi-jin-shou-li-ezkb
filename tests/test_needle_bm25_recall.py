"""Independent unit tests for M2 needle_bm25_recall."""

from __future__ import annotations

import unittest
from pathlib import Path

from surgical_suture_recall.core import ReasonCode, load_json_file
from surgical_suture_recall.needle_bm25_recall import BM25Config, NeedleBM25Service
from surgical_suture_recall.suture_spec_lexer import SutureSpecLexerService


class TestNeedleBM25Recall(unittest.TestCase):
    """Contract, ranking, and policy-hash cache invalidation tests for M2."""

    def setUp(self) -> None:
        self.lexer = SutureSpecLexerService()
        cat_path = Path(__file__).resolve().parents[1] / "sample_data/suture_catalog.json"
        raw = load_json_file(cat_path)
        self.records = self.lexer.normalize_catalog(raw["items"])
        self.field_map = {r.sku_id: r.sparse_fields for r in self.records}
        self.service = NeedleBM25Service(BM25Config())
        self.service.build_index(self.records, self.field_map, policy_version=1, policy_hash="hash-v1")

    def test_exact_usp_and_needle_match_ranks_top(self) -> None:
        parsed = self.lexer.parse_query("4-0 单乔 3/8弧 反角针 16mm 可吸收")
        res = self.service.recall(
            parsed,
            self.lexer.extract_query_fields(parsed),
            top_k=5,
            policy_version=1,
            policy_hash="hash-v1",
        )
        self.assertGreater(len(res.hits), 0)
        self.assertEqual(res.hits[0].sku_id, "SUT-MONO-40-38RC16-A")
        self.assertIn("usp_gauge", res.hits[0].matched_fields)

    def test_cache_hit_on_identical_policy_and_query(self) -> None:
        parsed = self.lexer.parse_query("2-0 PGLA 1/2弧 圆针 26mm")
        q_fields = self.lexer.extract_query_fields(parsed)
        first = self.service.recall(parsed, q_fields, top_k=5, policy_version=1, policy_hash="hash-v1")
        second = self.service.recall(parsed, q_fields, top_k=5, policy_version=1, policy_hash="hash-v1")
        self.assertEqual(first.cache_status, ReasonCode.CACHE_MISS.value)
        self.assertEqual(second.cache_status, ReasonCode.CACHE_HIT.value)
        self.assertEqual(first.hits, second.hits)

    def test_policy_hash_cache_invalidation(self) -> None:
        """Policy hash or version change automatically rejects stale BM25 cache."""
        parsed = self.lexer.parse_query("2-0 PGLA 1/2弧 圆针 26mm")
        q_fields = self.lexer.extract_query_fields(parsed)
        _ = self.service.recall(parsed, q_fields, top_k=5, policy_version=1, policy_hash="hash-v1")
        self.assertEqual(self.service.cache_stats().cached_entries, 1)

        # Simulated naive stale reuse would return CACHE_HIT;  must miss & invalidate.
        after_hash_change = self.service.recall(
            parsed, q_fields, top_k=5, policy_version=2, policy_hash="hash-v2"
        )
        self.assertEqual(after_hash_change.cache_status, ReasonCode.CACHE_MISS.value)
        self.assertEqual(after_hash_change.policy_version, 2)
        self.assertEqual(after_hash_change.policy_hash, "hash-v2")
        self.assertGreaterEqual(self.service.cache_stats().policy_invalidations, 1)

    def test_explicit_invalidate_for_policy_clears_entries(self) -> None:
        parsed = self.lexer.parse_query("0号 PDS 36mm")
        q_fields = self.lexer.extract_query_fields(parsed)
        _ = self.service.recall(parsed, q_fields, top_k=4, policy_version=1, policy_hash="hash-v1")
        evicted = self.service.invalidate_for_policy(policy_version=2, policy_hash="hash-v2-new")
        self.assertEqual(evicted, 1)
        self.assertEqual(self.service.cache_stats().cached_entries, 0)

    def test_empty_query_returns_empty_hits_cleanly(self) -> None:
        parsed = self.lexer.parse_query("")
        res = self.service.recall(
            parsed,
            self.lexer.extract_query_fields(parsed),
            top_k=5,
            policy_version=1,
            policy_hash="hash-v1",
        )
        self.assertEqual(res.hits, ())

    def test_non_absorbable_query_prefers_polypropylene_over_pgla(self) -> None:
        parsed = self.lexer.parse_query("4-0 普理灵 不可吸收 3/8弧 圆针 13mm")
        res = self.service.recall(
            parsed,
            self.lexer.extract_query_fields(parsed),
            top_k=3,
            policy_version=1,
            policy_hash="hash-v1",
        )
        self.assertEqual(res.hits[0].sku_id, "SUT-PROL-40-38T13-A")


if __name__ == "__main__":
    unittest.main()
