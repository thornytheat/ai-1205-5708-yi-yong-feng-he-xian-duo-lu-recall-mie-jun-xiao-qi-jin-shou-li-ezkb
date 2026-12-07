# 架构与核心设计 · 医用缝合线多路召回与灭菌效期禁售联动引擎 (`surgical_suture_recall`)

- **运行栈**：Python 3.11 标准库（CLI + HTTP JSON API + SQLite WAL）
- **核心机制**：融合 USP 规格词法归一、分字段 BM25+ 稀疏召回、12 维组织张力半衰期致密向量召回、IPS/SNIPS 曝光位置纠偏与 Z-Score/RRF 融合，联动环氧乙烷（EtO）灭菌半开区间效期闸门与 SQLite WAL 乐观锁策略传播。
- **业务场景**：医院耗材科与消毒供应中心（CSSD）在临床科室申领缝合线时，实时生成位置纠偏后的可采缝线清单与召回批号/失活禁售清单。

## 子系统与模块边界

| 子系统 | 核心职责 | 核心源码 | 单元测试 |
| --- | --- | --- | --- |
| `缝线规格词法归一` | 解析 USP 线径、中英聚合物别名、针型针长及张力天数 | `src/surgical_suture_recall/suture_spec_lexer/usp_tokenizer.py` `src/surgical_suture_recall/suture_spec_lexer/contracts.py` `src/surgical_suture_recall/suture_spec_lexer/service.py` | `tests/test_suture_spec_lexer.py` |
| `针型规格稀疏召回` | 执行分字段 BM25+ 倒排检索并验证策略哈希缓存 | `src/surgical_suture_recall/needle_bm25_recall/sparse_matcher.py` `src/surgical_suture_recall/needle_bm25_recall/contracts.py` `src/surgical_suture_recall/needle_bm25_recall/service.py` | `tests/test_needle_bm25_recall.py` |
| `组织张力向量召回` | 基于 12 维生物力学向量与指数张力衰减曲线计算致密召回 | `src/surgical_suture_recall/tissue_vector_recall/tensile_ann.py` `src/surgical_suture_recall/tissue_vector_recall/contracts.py` `src/surgical_suture_recall/tissue_vector_recall/service.py` | `tests/test_tissue_vector_recall.py` |
| `EtO 灭菌禁售闸门` | 核验批号效期区间、BI 召回、EtO 残留及多规则优先级冲突 | `src/surgical_suture_recall/eto_sterile_ban_gate/sterile_guard.py` `src/surgical_suture_recall/eto_sterile_ban_gate/contracts.py` `src/surgical_suture_recall/eto_sterile_ban_gate/service.py` | `tests/test_eto_sterile_ban_gate.py` |
| `位置纠偏融合校准` | 执行 Z-Score+RRF 融合、IPS 位置纠偏、禁售剥离与稳定概率校准 | `src/surgical_suture_recall/suture_ips_calibrator/ips_fusion.py` `src/surgical_suture_recall/suture_ips_calibrator/contracts.py` `src/surgical_suture_recall/suture_ips_calibrator/service.py` | `tests/test_suture_ips_calibrator.py` |
| `灭菌策略版本存储` | 乐观锁提交 EtO 策略新版本并向 M4/M5/M2 广播缓存失效 | `src/surgical_suture_recall/sterile_policy_store/sterile_wal.py` `src/surgical_suture_recall/sterile_policy_store/contracts.py` `src/surgical_suture_recall/sterile_policy_store/service.py` | `tests/test_sterile_policy_store.py` |
| `召回评估与审计账本` | 安全计算 NDCG/Recall@k 并落盘可采单与禁售单审计台账 | `src/surgical_suture_recall/suture_recall_audit/recall_ledger.py` `src/surgical_suture_recall/suture_recall_audit/contracts.py` `src/surgical_suture_recall/suture_recall_audit/service.py` | `tests/test_suture_recall_audit.py` |

## 关键工程约束与不变量

| 约束编号 | 边界场景与工程实现 | 实现位置 | 回归测试 |
| --- | --- | --- | --- |
| INV-01 | BI 召回、包装异常与科室限用规则同时命中同一批号：按 `(-priority, rule_id)` 确定性裁决并保留全量候选冲突轨迹 | `src/surgical_suture_recall/eto_sterile_ban_gate/sterile_guard.py:242` | `tests/test_eto_sterile_ban_gate.py::TestEtOSterileBanGate::test_rule_priority_order_invariance` |
| INV-02 | 灭菌批号恰好在 `expires_at` 边界时刻或相邻批号衔接时刻被查询：严格使用半开区间 `[sterile_at, effective_expires_at)` 判定 | `src/surgical_suture_recall/eto_sterile_ban_gate/sterile_guard.py:34` | `tests/test_eto_sterile_ban_gate.py::TestEtOSterileBanGate::test_half_open_sterile_expiry_boundary` |
| INV-03 | 同批号/材质/科室作用域内两条策略生效区间存在时间交集：对 `[effective_from, effective_to)` 做区间扫描并输出 `WindowOverlapWarning` | `src/surgical_suture_recall/sterile_policy_store/sterile_wal.py:25` | `tests/test_sterile_policy_store.py::TestSterilePolicyStore::test_overlapping_effective_windows_detected_and_adjacent_allowed` |
| INV-04 | 并发提交携带过期 `expected_version` 的旧策略覆盖已生效新策略：SQLite WAL 事务内校验 `expected_version` 并抛出 `STALE_POLICY_VERSION` | `src/surgical_suture_recall/sterile_policy_store/sterile_wal.py:83` | `tests/test_sterile_policy_store.py::TestSterilePolicyStore::test_stale_version_rejected_without_overwrite` |
| INV-05 | 融合或致密向量层输入含 `±500` 极端 Logits 差：先减去最大值 `max(x/tau)` 再归约 `LogSumExp`，对齐 Decimal 参考基线 | `src/surgical_suture_recall/tissue_vector_recall/tensile_ann.py:49` | `tests/test_tissue_vector_recall.py::TestTissueVectorRecall::test_extreme_logits_logsumexp_vs_decimal` |
| INV-06 | 全部匹配批次被禁售或无库存规格导致 `relevant_skus` 为空集：显式标注 `EMPTY_RELEVANT_SET` 并分别汇总有效查询与空集查询 | `src/surgical_suture_recall/suture_recall_audit/recall_ledger.py:27` | `tests/test_suture_recall_audit.py::TestSutureRecallAudit::test_empty_relevant_set_safe_ndcg_recall` |
| INV-07 | BM25 与致密向量量纲悬殊且首屏高频批号垄断目录曝光：Welford Z-Score + RRF 尺度不变融合结合 IPS/SNIPS 曝光纠偏 | `src/surgical_suture_recall/suture_ips_calibrator/ips_fusion.py:112` | `tests/test_suture_ips_calibrator.py::TestSutureIPSCalibrator::test_scale_invariance_and_ips_tail_recall` |
| INV-08 | 上游 EtO 召回策略发布新版本后下游仍复用旧缓存命中结果：以 `(policy_version, policy_hash)` 作缓存键并在发布时主动清空下游缓存 | `src/surgical_suture_recall/needle_bm25_recall/sparse_matcher.py:80` | `tests/test_needle_bm25_recall.py::TestNeedleBM25Recall::test_policy_hash_cache_invalidation` |
| INV-09 | 迟到阳性报告批号抄写不全：精确命中批号必追回，前缀相近批号立即召回隔离（不等核齐停发），已核实无关批号排除出追回范围（不耽误手术备线） | `src/surgical_suture_recall/suture_recall_audit/positive_recall.py:58` | `tests/test_late_positive_recall.py::TestLatePositiveRecall::test_scope_adjudication_prefix_suspects_and_verified_unrelated` |
| INV-10 | 报告倒填生效日：在签发事务内追溯生效以来已发的可采回执并写入追回单，原回执不可变仍可查 | `src/surgical_suture_recall/suture_recall_audit/positive_recall.py:282` | `tests/test_late_positive_recall.py::TestLatePositiveRecall::test_backfilled_effective_date_traces_receipts_and_keeps_originals` |
| INV-11 | 阳性隔离生效时并发推荐不得再列隔离批号为可采：隔离代际（generation）纳入闸门判定缓存键，提交即失效旧判定 | `src/surgical_suture_recall/eto_sterile_ban_gate/sterile_guard.py:165` | `tests/test_late_positive_recall.py::TestLatePositiveRecall::test_concurrent_recommendations_never_list_isolated_lot` |
| INV-12 | 同一阳性报告重试/重发不得新增追回单：`report_id` 幂等锚点 + 单事务提交，重试回放原追回单 | `src/surgical_suture_recall/suture_recall_audit/positive_recall.py:132` | `tests/test_late_positive_recall.py::TestLatePositiveRecall::test_retry_same_report_does_not_create_new_recall_order` |
