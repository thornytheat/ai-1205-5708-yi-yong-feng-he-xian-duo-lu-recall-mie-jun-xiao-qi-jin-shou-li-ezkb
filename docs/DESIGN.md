# 系统设计文档 · 医用缝合线多路召回与灭菌效期禁售联动（`surgical_suture_recall`）

## 1. 系统定位与架构概览

- 领域：AI/ML - 搜索与推荐
- 核心机制：融合 USP 规格词法归一、分字段 BM25+ 稀疏召回、12 维组织张力半衰期致密向量召回、IPS/SNIPS 曝光位置纠偏与 Z-Score/RRF 融合，联动环氧乙烷（EtO）灭菌半开区间效期闸门与 SQLite WAL 乐观锁策略传播。
- 使用者与场景：医院耗材科与消毒供应中心（CSSD）在临床科室申领缝合线时，实时生成位置纠偏后的可采缝线清单与召回批号/失活禁售清单。
- **业务对象与输出**：对象：医院耗材科可吸收缝线规格检索与环氧乙烷灭菌效期台账；结果：位置纠偏多路可采缝线单与召回批号/失活禁售单
- **运行与存储基线**：零第三方运行时依赖；持久化采用本地 SQLite WAL 事务与原子 JSON 快照写入，支持只读目录挂载下自动回退临时运行目录。

## 2. 子系统职责与模块边界

各功能子系统采用物理子包隔离，仅通过公开契约（`contracts.py` / `service.py` / `__init__.py`）交互，模块依赖保持严格有向无环图（DAG）。

| 子系统 | 核心职责 | 调用入口 | 关键源码 | 对应测试 |
| --- | --- | --- | --- | --- |
| 缝线规格词法归一 | 解析 USP 线径、中英聚合物别名、针型针长及张力天数 | `POST /api/v1/suture/lex` | `src/surgical_suture_recall/suture_spec_lexer/usp_tokenizer.py` `src/surgical_suture_recall/suture_spec_lexer/contracts.py` `src/surgical_suture_recall/suture_spec_lexer/service.py` | `tests/test_suture_spec_lexer.py` |
| 针型规格稀疏召回 | 执行分字段 BM25+ 倒排检索并验证策略哈希缓存 | `POST /api/v1/suture/recall/bm25` | `src/surgical_suture_recall/needle_bm25_recall/sparse_matcher.py` `src/surgical_suture_recall/needle_bm25_recall/contracts.py` `src/surgical_suture_recall/needle_bm25_recall/service.py` | `tests/test_needle_bm25_recall.py` |
| 组织张力向量召回 | 基于 12 维生物力学向量与指数张力衰减曲线计算致密召回 | `POST /api/v1/suture/recall/tissue` | `src/surgical_suture_recall/tissue_vector_recall/tensile_ann.py` `src/surgical_suture_recall/tissue_vector_recall/contracts.py` `src/surgical_suture_recall/tissue_vector_recall/service.py` | `tests/test_tissue_vector_recall.py` |
| EtO 灭菌禁售闸门 | 核验批号效期区间、BI 召回、EtO 残留及多规则优先级冲突 | `POST /api/v1/suture/gate/evaluate` | `src/surgical_suture_recall/eto_sterile_ban_gate/sterile_guard.py` `src/surgical_suture_recall/eto_sterile_ban_gate/contracts.py` `src/surgical_suture_recall/eto_sterile_ban_gate/service.py` | `tests/test_eto_sterile_ban_gate.py` |
| 位置纠偏融合校准 | 执行 Z-Score+RRF 融合、IPS 位置纠偏、禁售剥离与稳定概率校准 | `POST /api/v1/suture/rank/calibrate` | `src/surgical_suture_recall/suture_ips_calibrator/ips_fusion.py` `src/surgical_suture_recall/suture_ips_calibrator/contracts.py` `src/surgical_suture_recall/suture_ips_calibrator/service.py` | `tests/test_suture_ips_calibrator.py` |
| 灭菌策略版本存储 | 乐观锁提交 EtO 策略新版本并向 M4/M5/M2 广播缓存失效 | `POST /api/v1/suture/policy/publish` | `src/surgical_suture_recall/sterile_policy_store/sterile_wal.py` `src/surgical_suture_recall/sterile_policy_store/contracts.py` `src/surgical_suture_recall/sterile_policy_store/service.py` | `tests/test_sterile_policy_store.py` |
| 召回评估与审计账本 | 安全计算 NDCG/Recall@k 并落盘可采单与禁售单审计台账 | `POST /api/v1/suture/audit/evaluate` | `src/surgical_suture_recall/suture_recall_audit/recall_ledger.py` `src/surgical_suture_recall/suture_recall_audit/contracts.py` `src/surgical_suture_recall/suture_recall_audit/service.py` | `tests/test_suture_recall_audit.py` |

## 3. 边界条件与可靠性设计

下表汇总系统在数值计算、时间窗口、并发版本、数据隔离及状态同步等关键边界上的工程保护策略：

| 边界场景 | 异常风险与背景 | 工程实现方案 | 代码位置 | 验证测试 |
| --- | --- | --- | --- | --- |
| 规则优先级冲突仲裁 | BI 召回、包装异常与科室限用规则同时命中同一批号；直觉处理易导致：按规则列表出现顺序覆盖，调换输入顺序后判决改变 | 按 `(-priority, rule_id)` 确定性裁决并保留全量候选冲突轨迹 | `src/surgical_suture_recall/eto_sterile_ban_gate/sterile_guard.py:242` | `tests/test_eto_sterile_ban_gate.py::TestEtOSterileBanGate::test_rule_priority_order_invariance` |
| 半开时间与数值区间边界 (灭菌批号恰好在 `expires_at` 边界时刻或相邻批号衔接时刻被查询) | 闭区间两端都算有效导致过期批号放行或相邻批号重复计入 | 严格使用半开区间 `[sterile_at, effective_expires_at)` 判定 | `src/surgical_suture_recall/eto_sterile_ban_gate/sterile_guard.py:34` | `tests/test_eto_sterile_ban_gate.py::TestEtOSterileBanGate::test_half_open_sterile_expiry_boundary` |
| 版本生效时间窗重叠控制 | 同批号/材质/科室作用域内两条策略生效区间存在时间交集；直觉处理易导致：静默覆盖或同时生效，无法感知区间重叠冲突 | 对 `[effective_from, effective_to)` 做区间扫描并输出 `WindowOverlapWarning` | `src/surgical_suture_recall/sterile_policy_store/sterile_wal.py:25` | `tests/test_sterile_policy_store.py::TestSterilePolicyStore::test_overlapping_effective_windows_detected_and_adjacent_allowed` |
| 并发更新乐观锁冲突拦截 (并发提交携带过期 `expected_version` 的旧策略覆盖已生效新策略) | 后提交无条件覆写主表，导致召回批号被错误解禁 | SQLite WAL 事务内校验 `expected_version` 并抛出 `STALE_POLICY_VERSION` | `src/surgical_suture_recall/sterile_policy_store/sterile_wal.py:83` | `tests/test_sterile_policy_store.py::TestSterilePolicyStore::test_stale_version_rejected_without_overwrite` |
| 极端得分数值溢出稳定性 | 融合或致密向量层输入含 `±500` 极端 Logits 差；直觉处理易导致：直接 `exp(x)` 上溢 `inf` 或下溢 `0/0` 导致 `NaN` | 先减去最大值 `max(x/tau)` 再归约 `LogSumExp`，对齐 Decimal 参考基线 | `src/surgical_suture_recall/tissue_vector_recall/tensile_ann.py:49` | `tests/test_tissue_vector_recall.py::TestTissueVectorRecall::test_extreme_logits_logsumexp_vs_decimal` |
| 空集与零正样本安全评测 (全部匹配批次被禁售或无库存规格导致 `relevant_skus` 为空集) | 计算 `NDCG/Recall` 时 `0/0` 除零崩溃或误报虚高指标 | 显式标注 `EMPTY_RELEVANT_SET` 并分别汇总有效查询与空集查询 | `src/surgical_suture_recall/suture_recall_audit/recall_ledger.py:27` | `tests/test_suture_recall_audit.py::TestSutureRecallAudit::test_empty_relevant_set_safe_ndcg_recall` |
| 多路异构分数融合与位置纠偏 | BM25 与致密向量量纲悬殊且首屏高频批号垄断目录曝光；直觉处理易导致：原始分直接相加致某路失真，目录尾部高质缝线长期被埋没 | Welford Z-Score + RRF 尺度不变融合结合 IPS/SNIPS 曝光纠偏 | `src/surgical_suture_recall/suture_ips_calibrator/ips_fusion.py:112` | `tests/test_suture_ips_calibrator.py::TestSutureIPSCalibrator::test_scale_invariance_and_ips_tail_recall` |
| 版本与参数变更缓存自动失效 | 上游 EtO 召回策略发布新版本后下游仍复用旧缓存命中结果；直觉处理易导致：静默返回旧版缓存中的已召回批号导致医疗安全隐患 | 以 `(policy_version, policy_hash)` 作缓存键并在发布时主动清空下游缓存 | `src/surgical_suture_recall/needle_bm25_recall/sparse_matcher.py:80` | `tests/test_needle_bm25_recall.py::TestNeedleBM25Recall::test_policy_hash_cache_invalidation` |
| 迟到阳性报告追回范围裁定 | 报告批号抄写不全；等核齐才停发会漏掉正在备货的缝线，把相近批号全追回又会耽误已核实无关批次的手术备线 | 系统裁定：归一化精确命中必追回；前缀相近批号立即召回隔离不停发等待；已核实无关批号排除出追回范围；过短片段禁用前缀扩展防误伤 | `src/surgical_suture_recall/suture_recall_audit/positive_recall.py:58` | `tests/test_late_positive_recall.py::TestLatePositiveRecall::test_scope_adjudication_prefix_suspects_and_verified_unrelated` |
| 倒填生效日的回执追溯 | 阳性报告生效日早于到账日，生效以来已签发的可采回执需全部追回，且原始回执不得被篡改 | 签发事务内扫描 `PROCUREMENT_RECOMMENDATION` 台账，按解析后时间戳过滤并记录命中批号；原回执不可变仍可查 | `src/surgical_suture_recall/suture_recall_audit/positive_recall.py:282` | `tests/test_late_positive_recall.py::TestLatePositiveRecall::test_backfilled_effective_date_traces_receipts_and_keeps_originals` |
| 阳性隔离与并发推荐竞态 | 隔离生效瞬间并发推荐仍可能复用旧闸门缓存，把隔离批号列为可采 | 隔离代际（`isolation_meta.generation`）纳入闸门判定缓存键，提交即单调递增使旧判定失效；IPS 校准缓存键含禁售摘要随之失效 | `src/surgical_suture_recall/eto_sterile_ban_gate/sterile_guard.py:165` | `tests/test_late_positive_recall.py::TestLatePositiveRecall::test_concurrent_recommendations_never_list_isolated_lot` |
| 阳性报告重试幂等 | 同一报告网络重试/重复上报不得重复签发追回单、重复隔离 | `report_id` 主键幂等锚点，`BEGIN IMMEDIATE` 单事务内查重 + 写入 + 代际递增，冲突时回放已存追回单 | `src/surgical_suture_recall/suture_recall_audit/positive_recall.py:132` | `tests/test_late_positive_recall.py::TestLatePositiveRecall::test_retry_same_report_does_not_create_new_recall_order` |

## 4. 核心不变式与一致性约束

- 数值精度不变量：`LogSumExp` 与 Softmax 在 `±500` 极端输入下相对 80 位 `decimal.Decimal` 参考基线最大绝对误差 `< 1e-6`。
- 尺度不变性与禁售零泄露不变量：任意正倍数缩放 BM25 原始分后最终融合排序完全一致；所有被 EtO 闸门判禁的 SKU 绝不进入 `eligible_procurement_list`（`max_ban_leakage_rate == 0.0`）。
- 跨模块传播不变量：`sterile_policy_store` 发布新策略版本后，同步使 `eto_sterile_ban_gate`、`suture_ips_calibrator`、`needle_bm25_recall` 缓存失效并写入 `suture_recall_audit` 台账。
- 阳性隔离零泄露不变量：迟到阳性报告提交生效后，任何新评估的推荐结果不得把隔离批号列入 `eligible_procurement_list`；同一 `report_id` 重试在全库范围内至多存在一张追回单。

## 5. 运行边界与非目标范围

- 当前版本基于本地确定性医院耗材台账与纯 CPU 标准库向量检索，不接入医院实时 HIS/SPD 外部消息总线或 GPU 向量数据库。
