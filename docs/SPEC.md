# 技术规格与数据契约（SPEC）

## 1. 模块依赖 DAG 与只读容器兜底

```text
suture_spec_lexer ──▶ needle_bm25_recall ──┐
        │                                  ├──▶ suture_ips_calibrator ──▶ suture_recall_audit
        └──────────▶ tissue_vector_recall ─┤                                      ▲
                                           │                                      │
sterile_policy_store ──▶ eto_sterile_ban_gate ────────────────────────────────────┘
```

- 兄弟子包之间仅通过 `__init__.py`、`contracts.py`、`service.py` 交互。
- 当挂载目录为只读（如 `/work:ro`）时，`core/sterile_db.py` 通过探针文件自动降级到 `SUTURE_STATE_DIR` 或系统临时目录 `/tmp/surgical_suture_recall`，保障 SQLite WAL 与原子 JSON 快照正常写入。

## 2. 规格词法与双通道召回数学定义

### 2.1 USP-EP 线径映射

| USP 规格 | `10-0` | `9-0` | `8-0` | `7-0` | `6-0` | `5-0` | `4-0` | `3-0` | `2-0` | `0` | `1` | `2` |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 公制 EP | `0.2` | `0.3` | `0.4` | `0.5` | `0.7` | `1.0` | `1.5` | `2.0` | `3.0` | `3.5` | `4.0` | `5.0` |

### 2.2 分字段 BM25+

对每个字段 $f \in \{\text{usp\_gauge}, \text{material\_family}, \text{needle\_geometry}, \text{clinical\_indication}, \text{sku\_code}\}$：

$$
S_{\text{BM25+}}(q, d) = \sum_{f} w_f \sum_{t \in q_f} \text{IDF}_f(t) \cdot \left(\frac{\text{tf}_{t,d,f}(k_1 + 1)}{\text{tf}_{t,d,f} + k_1(1 - b + b\frac{dl_{d,f}}{\text{avgdl}_f})} + \delta\right) + B_{\text{exact}}(q, d)
$$

其中 $k_1 = 1.5, b = 0.72, \delta = 0.5$。查询缓存键为 `(index_digest, policy_version, policy_hash, canonical_signature, top_k)`。

### 2.3 12 维生物力学向量与张力衰减曲线

一阶张力保持率公式：$R(t; t_{1/2}) = \exp\left(-\ln 2 \cdot \frac{t}{t_{1/2}}\right)$。

致密通道原始 Logit：

$$
L_{\text{dense}}(q, d) = 0.58 \cdot \cos(\mathbf{v}_q, \mathbf{v}_d) + 0.42 \cdot \max\left(0, 1 - \left|R(t_q; t_{1/2, d}) - 0.5\right|\right) - \mathbb{1}[\text{abs\_mismatch}] \cdot 0.65
$$

温度缩放 $\tau$ 下通过稳定 `LogSumExp` 计算归一化亲和度：

$$
\text{LSE}_\tau(\mathbf{x}) = m + \ln \sum_{i} \exp\left(\frac{x_i}{\tau} - m\right), \quad m = \max_i \frac{x_i}{\tau}
$$

数值容限：相对 80 位精度 `decimal.Decimal` 参考实现，在 `[-500, +500]` 极端 Logits 下绝对误差 `< 1e-6`。

## 3. 异构多路融合与 IPS 位置纠偏

1. **Welford Z-Score 标准化**：单趟在线均值方差归约，零方差分支（$\sigma^2 \le 10^{-18}$）安全返回 `0.0`。
2. **RRF 秩融合**：$\text{RRF}(d) = (k_{\text{rrf}} + 1)\left(\frac{0.52}{k_{\text{rrf}} + r_{\text{bm25}}(d)} + \frac{0.48}{k_{\text{rrf}} + r_{\text{dense}}(d)}\right)$。乘以任意正常数缩放单路原始分时，Z-Score 与秩次均严格不变，从而最终排序保持尺度不变性。
3. **IPS 位置纠偏**：位置曝光倾向 $p_{\text{pos}}(r) = \max\left(p_{\min}, \frac{1}{1 + \alpha \ln r}\right)$，裁剪逆倾向权重 $w_r = \min(w_{\max}, 1 / p_{\text{pos}}(r))$，采用自归一化 SNIPS 加权历史点击转化先验提升目录尾部高质量缝线召回。

## 4. 灭菌效期半开区间、冲突裁决与乐观锁

- **批号效期区间**：严格采用左闭右开 `[sterile_at, min(expires_at, sterile_at + shelf_life_days))`。在 `check_ts == expires_at` 时刻精确判定为 `LOT_EXPIRED_BOUNDARY`。
- **多规则优先级排序**：按 `(-priority, rule_id)` 升序裁决，保证任意打乱规则输入顺序输出结果一致：
  - `BI_FAILURE_RECALL` (100) > `ETO_RESIDUAL_OVERLIMIT` (90) > `LOT_EXPIRED_BOUNDARY` (85) > `PACKAGING_BREACH_HOLD` (70) > `DEPT_ALLOCATION_BLOCK` (50)。
- **窗口重叠检测**：相同 `(lot_no, material_family, department)` 作用域内若存在 $\max(s_1, s_2) < \min(e_1, e_2)$，发出 `WindowOverlapWarning`。
- **SQLite WAL 乐观锁**：`policy_versions` 更新校验 `expected_version == actual_version`，陈旧版本拒绝写入并抛出 `STALE_POLICY_VERSION`（HTTP 409）。
- **空正样本评测安全语义**：`relevant_skus` 为空时直接返回 `status_code = EMPTY_RELEVANT_SET`、`ndcg_at_k = 0.0`、`recall_at_k = 0.0`，并在批次汇总中独立统计 `valid_query_count` 与 `empty_relevant_count`。
