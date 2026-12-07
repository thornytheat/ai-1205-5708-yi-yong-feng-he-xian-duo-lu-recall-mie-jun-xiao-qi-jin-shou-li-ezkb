> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 医用缝合线多路召回与灭菌效期禁售联动引擎 (`surgical_suture_recall`)

医院耗材科可吸收缝线规格检索与环氧乙烷（EtO）灭菌效期台账多路召回引擎，纯 Python 3.11 标准库实现（零第三方依赖），输出位置纠偏后的多路可采缝线单与召回批号/失活禁售单。

## 核心架构

7 个物理隔离的功能子包（严格有向无环依赖，经 `contracts.py` 与 `service.py` 衔接）：

1. `suture_spec_lexer`：USP 线径（`4-0`..`1`）与 EP 公制换算、中英文缝线材质别名归一（PGLA/Vicryl、PGA、PDS、Monocryl、Nylon、Polypropylene、Silk）、针弧/针尖/针长解析及可吸收意图冲突检测。
2. `needle_bm25_recall`：分字段加权 BM25+ 倒排检索与策略哈希绑定 LRU 缓存。
3. `tissue_vector_recall`：12 维组织相容性生物力学向量与一阶指数张力半衰期衰减曲线匹配，配合数值稳定 `LogSumExp` 温度缩放。
4. `eto_sterile_ban_gate`：EtO 灭菌效期半开区间 `[sterile_at, expires_at)` 校验、生物指示剂（BI）阳性召回、EtO 残留超限拦截与多规则优先级裁决。
5. `suture_ips_calibrator`：Welford Z-Score 标准化 + RRF 秩融合 + 逆倾向加权（IPS/SNIPS）曝光位置纠偏与禁售批次隔离。
6. `sterile_policy_store`：SQLite WAL 事务版本表、`expected_version` 乐观锁更新、生效窗口重叠检测与跨模块缓存失效广播。
7. `suture_recall_audit`：空正样本安全 `NDCG@k` / `Recall@k` / `BanLeakageRate` 评测、双清单生成、SQLite 审计台账落盘，以及迟到 BI 阳性报告的追回范围裁定、批号隔离与仓库追回单签发（`report_id` 幂等）。

## 快速运行

```bash
# 运行全部单元测试（零第三方依赖）
PYTHONPATH=src python3 -m unittest discover -s tests -v

# 运行端到端常规演示与策略 v2 跨模块传播
PYTHONPATH=src python3 -m surgical_suture_recall.cli demo

# 运行边界/重叠/陈旧版本/空正样本/极端 Logits 退化验证
PYTHONPATH=src python3 -m surgical_suture_recall.cli degraded

# 启动标准库 HTTP API 服务（宿主机端口 18608 -> 容器 8000）
docker compose up --build
```

## HTTP API 路由

- `GET /healthz`：服务存活与当前生效 EtO 策略版本指纹
- `GET /routes`：完整路由清单
- `POST /api/v1/suture/lex`：临床缝线规格词法解析
- `POST /api/v1/suture/recall/bm25`：稀疏 BM25+ 召回
- `POST /api/v1/suture/recall/tissue`：致密组织张力向量召回
- `POST /api/v1/suture/gate/evaluate`：EtO 批号效期与禁售闸门核验
- `POST /api/v1/suture/rank/calibrate`：多路融合与 IPS 曝光位置纠偏
- `GET /api/v1/suture/policy` & `POST /api/v1/suture/policy/publish`：策略读取与乐观锁发布
- `POST /api/v1/suture/audit/evaluate` & `GET /api/v1/suture/audit/ledger`：离线评测与审计台账
- `POST /api/v1/suture/recall/positive-report` & `GET /api/v1/suture/recall/orders`：迟到阳性报告接入（裁定追回范围、批号隔离、倒填生效日回执追溯）与仓库追回单查询
- `POST /api/v1/suture/recommend`：端到端生成可采缝线单与召回禁售单
