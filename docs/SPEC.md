# 商业租约条款检索与修订失效核证引擎契约规范 (`SPEC.md`)

## 1. 系统边界与数据流

系统面向商业综合体租约法务问询，输入为租户身份、楼宇标识、核查时间点（UTC ISO-8601）与多轮法务问题，输出为带精确字符偏移引文与防篡改哈希的 `CounselReceipt` 核证单。所有跨模块状态通过 `src/lease_rag_broker/core/lease_store.py` 管理的 SQLite WAL 数据库持久化传播。

```text
[CLI / HTTP API]
       │
       ▼
M7 counsel_ledger (编排与核证台账)
  ├─ 1. M1 section_slicer      ──▶ 原文字符级 [char_start, char_end) 分块与金额抽取
  ├─ 2. M2 dialogue_anchor     ──▶ 多轮条款/版本/主题指代改写 + OOD 初筛
  ├─ 3. M3 tenant_isolator     ──▶ 行级租户/楼宇/单元隔离裁剪 + acl_digest
  ├─ 4. M4 amendment_expiry    ──▶ 半开时间窗 [start, end) + 重叠检测 + amendment_digest
  ├─ 5. M5 cross_reranker      ──▶ 摘要缓存查验 + BM25/语义稀疏 RRF+分位数融合
  └─ 6. M6 evidence_binder     ──▶ 温度缩放概率校准 + 逐句偏移核验 + 显式拒答门控
```

## 2. SQLite WAL 表结构

| 表名 | 主键 | 核心字段与语义 |
| --- | --- | --- |
| `lease_agreements` | `lease_id` | 租约归属 `tenant_id`, `building_id`, `suite_no`, `title` |
| `amendment_editions` | `edition_id` | 主合同/补充协议正文 `raw_text`, `effective_start`, `effective_end`, `status`, 乐观锁 `version`, `supersedes_id`, `content_sha256`, `conflict_flag` |
| `tenant_acl_grants` | `tenant_id` | 授权范围 `allowed_buildings_json`, `allowed_suites_json`, `allowed_lease_ids_json`, 乐观锁 `version`, `policy_digest` |
| `amendment_tombstones` | `tombstone_id` | 修订失效审计墓碑：`edition_id`, `previous_version`, `new_version`, `superseded_by`, `reason`, `expired_at` |
| `retrieval_cache` | `query_slot_key` | 缓存槽与版本摘要键 `cache_digest_key`, `acl_digest`, `amendment_digest`, `config_digest`, `invalidated`, `payload_json` |
| `counsel_receipts` | `trace_id` | 多跳核证单：`session_id`, `tenant_id`, `as_of`, `cache_status`, `refused`, `refusal_code`, `receipt_hash`, `payload_json`（只追加、不改写） |
| `version_handover_receipts` | `swap_id` | 原子换版交接回执：`old_edition_id`, `new_edition_id`, `switch_at`, `receipt_hash`, `payload_json`（新旧租金/违约金/生效日并列、未重述字段沿用旧值） |
| `ledger_adjudications` | `adjudication_id` | 台账改判/保持报告：`swap_id`, `scanned_count`, `affected_count`, `changed_count`, `maintained_count`, `report_hash`, `report_json`（逐条 `AdjudicationItem`） |

## 3. 空态码、拒答码与错误码契约

| 分类 | 编码 | 触发条件 |
| --- | --- | --- |
| 隔离空态码 | `EMPTY_TENANT_SCOPE` | 租户无授权记录、授权列表为空或请求的楼宇不在授权范围 |
| 生效窗空态码 | `NO_ACTIVE_AMENDMENT_EDITION` | 查询时间点 `as_of` 不落入任何在效主合同或补充协议的 `[start, end)` |
| 检索空态码 | `EMPTY_CORPUS` / `NO_RETRIEVAL_HIT` | 隔离与生效窗过滤后语料为空，或所有候选的词法与语义得分均低于阈值 |
| 显式拒答码 | `REFUSE_TENANT_FORBIDDEN` | 租户/楼宇授权缺失导致零可用条款 |
| 显式拒答码 | `REFUSE_OOD_LEGAL_SCOPE` | 问题涉及刑事责任、逃税、加密资产等超出商业租约条款依据的法律领域 |
| 显式拒答码 | `REFUSE_NO_ACTIVE_EDITION` | 查询时间点无处于生效期的合同版本 |
| 显式拒答码 | `REFUSE_INSUFFICIENT_EVIDENCE` | 校准后支撑概率不足、跨租户探查命中、句级重叠不足或字符偏移校验失败 |
| 并发冲突码 | `OPTIMISTIC_LOCK_CONFLICT` | HTTP 409 / CLI 退出码 2：提交的 `expected_version` 与数据库当前 `version` 不一致 |
| 换版入库冲突码 | `EDITION_INGEST_CONFLICT` | HTTP 409 / CLI 退出码 3：原子换版或严格入库的候选版本校验失败，响应体 `conflicts[]` 给出结构化原因；子码见下表 |

`EDITION_INGEST_CONFLICT` 的 `conflicts[].code` 子码：

| 子码 | 触发条件 |
| --- | --- |
| `OVERLAP_WINDOW` | 候选半开生效窗与同租约**其他在效补充协议**重叠（紧邻边界 `e1 == s2` 不算重叠）；原子换版时被指定替换的旧版不计入冲突 |
| `EDITION_ALREADY_DEPRECATED` | 候选 `edition_id` 在库中已是 `superseded`/`expired`/`revoked` 状态，废弃版本号不得重复入库 |
| `CANDIDATE_DEPRECATED` | 候选载荷自身 `status` 为废弃态 |
| `DUPLICATE_ACTIVE_EDITION_ID` | 候选版本号与在效版本重复，或与被替换旧版同号（旧版只能墓碑保留，不得原地覆盖） |
| `INVALID_EFFECTIVE_WINDOW` | 时间戳不可解析或 `effective_start >= effective_end` |
| `UNKNOWN_LEASE` / `OLD_EDITION_NOT_FOUND` / `LEASE_ID_MISMATCH` / `MISSING_REQUIRED_FIELD` | 租约/旧版不存在、租约不一致或必填字段缺失 |

> 策略分流：旧的两步入库路径（`POST /api/leases/ingest` + `POST /api/amendments/expire`）保持「重叠只打标 `conflict_flag` 不拦截」的 TRAP-25 语义；新增的严格入库与原子换版路径对上述冲突一律拒绝且不产生任何写入。

## 4. HTTP API 路由契约

服务默认监听容器 `0.0.0.0:8000`（`compose.yaml` 映射宿主机 `18220:8000`），所有端点通过 `dispatch_request` 统一路由并返回 UTF-8 JSON：

- `GET /healthz`：返回服务状态、SQLite `journal_mode`、已加载条款版本数量与 UTC 时间戳。
- `GET /routes`：返回全部已注册诊断与业务 API 路由清单。
- `POST /api/ask`：输入 `tenant_id`, `building_id`, `as_of`, `question` 及可选 `history`, `session_id`, `turn_id`, `top_k`，返回完整 `CounselReceipt`。
- `POST /api/leases/ingest`：写入或更新租约与补充协议版本，并实时返回该租约的生效窗重叠冲突清单（重叠只打标不拦截）。
- `POST /api/leases/ingest-strict`：严格入库；候选与在效补充协议窗口重叠或版本已废弃时返回 HTTP 409 `EDITION_INGEST_CONFLICT` 及冲突明细，不写入。
- `POST /api/amendments/expire`：按 `expected_version` 乐观锁作废/替代补充协议并失效相关检索缓存；版本冲突返回 HTTP 409。
- `POST /api/amendments/replace`（别名 `/api/editions/replace`、`/api/version-swap/replace`）：原子换版。请求体为 `AtomicReplaceRequest` 扁平信封或 `version_swap_pack.json` 的 `replace_request` 包络；先校验后在单事务内将旧版置 `superseded`（版本 +1、窗口右端裁剪到新版生效日、写墓碑、**不删除行**）并插入新版、失效缓存、落交接回执。校验失败返回 409 且旧版保持生效；`adjudicate=true`（HTTP 默认）时同步生成台账改判/保持报告。
- `POST /api/acl/update`：按 `expected_version` 乐观锁更新租户楼宇/单元/租约授权并刷新 `policy_digest`；版本冲突返回 HTTP 409。
- `GET /api/ledger`：支持 `tenant_id` 与 `limit` 查询参数，返回 `summary` 聚合统计与 `receipts` 列表。
- `GET /api/ledger/<trace_id>`：返回单条核证单及 `integrity_verified` SHA-256 防篡改校验结果。
- `GET /api/handover`（可选 `lease_id`）/ `GET /api/handover/<swap_id>`：列出/查询换版交接回执。
- `GET /api/adjudications`（可选 `lease_id`）/ `GET /api/adjudications/<adjudication_id>`：列出/查询台账改判保持报告。

## 5. 原子换版与交接回执契约（M8 `version_swap`）

**两步旧流程的保留语义**：`expire-amendment`（作废旧版）与 `leases/ingest`（新版入库）之间存在版本空窗；空窗内 `resolve_version_phase` 返回 `master_fallback`，检索流水线自然保留同租约 `edition_type=master_lease` 且处于半开窗内的主租约条款，核证单新增 `master_fallback_edition_ids` 与第 4 跳 `version_gap/master_fallback` 指标。重叠版本在该宽松路径下仅写 `conflict_flag` 并输出冲突明细，不阻断检索。

**原子替换不变量**（`VersionSwapService.replace_atomically` → `LeaseStore.replace_edition_atomic` 单事务）：

1. 校验全部通过后才开启写事务；任一冲突抛 `EditionConflictError`，库内无任何变化，旧版仍为 `active` 且版本/窗口不变。
2. 同一租约在切换时点 `switch_at = new_edition.effective_start` 经 `[start, end)` 判定后只有一个在效补充协议版本；旧版窗口右端被裁剪为新版起点，整点不重不漏（TRAP-23 边界语义）。
3. 旧版行永不 `DELETE`：状态置 `superseded`、`version+1`、写 `amendment_tombstones`，可审计可重放。
4. 乐观锁 `expected_old_version` 不匹配抛 `OptimisticLockError`（HTTP 409 `OPTIMISTIC_LOCK_CONFLICT` / CLI 退出码 2）。

**交接回执 `HandoverReceipt`** 并列三个法定维度的新旧值：`rent`（月租金金额/币种/原文 token）、`penalty`（违约金：剩余租期月租金比例或固定金额）、`effective_date`（生效窗起止），并附带 `notice_period_days`、`deposit_months` 对照。术语由全角感知抽取器在原始字符串上匹配（保留精确引文）；新版未重述某字段（抽取无命中且无 `handover_overrides`）时 `carried_over=true`、`new_value` 沿用旧值、`changed=false`，并在 `summary` 中注明「新版未重述，沿用旧值」。回执带 `receipt_hash`（SHA-256 截断 32）并持久化于 `version_handover_receipts`。

## 6. 历史回执台账重估策略（TRAP-58）

全量重演历史回执会以当前版本状态重算过去时点的结论，等于改写旧核证；只重估人工挑选的部分又可能漏掉回执中其他失效引文。本系统的取舍是**原始核证单不可变 + 全量扫描影响面 + 受影响回执完整重跑 + 台账逐条登记**：

- `counsel_receipts` 行只追加，`receipt_hash` 持续可验，换版不回写旧单。
- `adjudicate_swap` 扫描该租户全部回执，影响面取**全部 `citations[*].edition_id`**（不仅首条）与 `active/excluded_edition_ids` 对失效版本集 `{old_edition_id}` 的交集。
- 引用了失效版本的回执记 `disposition=changed / verdict=CHANGED`（改判）：以原 `question/as_of` 经完整 M1..M6 流水线重估，生成新的核证单 `superseding_trace_id` 与新首引版本，附 `conclusion_carried` 数值一致性标记。
- 未引用失效版本（含仅在版本清单中提及）的回执记 `disposition=maintained / verdict=MAINTAINED`（保持）并写明理由。
- 汇总报告 `LedgerAdjudicationReport`（`scanned/affected/changed/maintained` 计数与逐条 `AdjudicationItem`、`report_hash`、策略说明）写入 `ledger_adjudications`，可经 `GET /api/adjudications` 与 CLI/台账查询审计。

## 7. 策略配置 (`configs/lease_policy.json`)

策略文件控制分块长度上限、多轮历史窗口、BM25 参数 (`k1`, `b`)、RRF/分位数融合权重、默认温度系数、ECE 分桶数与拒答支持概率阈值；策略文件整体哈希作为 `config_digest` 纳入检索缓存键，配置变更自动触发重算。
