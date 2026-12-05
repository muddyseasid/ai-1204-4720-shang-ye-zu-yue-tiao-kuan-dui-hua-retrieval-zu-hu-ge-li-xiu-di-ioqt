# 工程深度与陷阱映射清单

- 领域：AI/ML - 搜索与推荐
- 规模：精简
- 形态：纯后端（CLI + 标准库 HTTP API，无 Web 前端）
- 包名：`lease_rag_broker`
- 核心业务对象：商业地产租约法务问询 -> 租户隔离条款检索与修订失效核证答复
- 持久化介质：SQLite WAL（`src/lease_rag_broker/core/lease_store.py`）

## 功能模块

| 编号 | 模块名称 | 业务职责 | 核心源码 | 独立测试 |
| --- | --- | --- | --- | --- |
| M1 | `section_slicer` | 商业租约正文与补充协议条款结构化分块，兼容全角金额与中英条款号并保留原文字符级 `[start, end)` 偏移 | `src/lease_rag_broker/section_slicer/contracts.py`, `src/lease_rag_broker/section_slicer/clause_parser.py`, `src/lease_rag_broker/section_slicer/service.py` | `tests/test_section_slicer.py` |
| M2 | `dialogue_anchor` | 法务多轮追问的条款号、补充协议版本与租金/免租期主题指代锚定改写及越界法律问题初筛 | `src/lease_rag_broker/dialogue_anchor/contracts.py`, `src/lease_rag_broker/dialogue_anchor/coref_rewriter.py`, `src/lease_rag_broker/dialogue_anchor/service.py` | `tests/test_dialogue_anchor.py` |
| M3 | `tenant_isolator` | 多租户商业综合体行级租户/楼宇/单元隔离前置裁剪、跨租户探查识别、乐观锁 ACL 更新与零条款空态保护 | `src/lease_rag_broker/tenant_isolator/contracts.py`, `src/lease_rag_broker/tenant_isolator/acl_gate.py`, `src/lease_rag_broker/tenant_isolator/service.py` | `tests/test_tenant_isolator.py` |
| M4 | `amendment_expiry` | 补充协议半开生效期 `[start, end)` 校验、同租约重叠窗口检测标冲突、乐观锁失效墓碑写入与缓存摘要计算 | `src/lease_rag_broker/amendment_expiry/contracts.py`, `src/lease_rag_broker/amendment_expiry/window_ledger.py`, `src/lease_rag_broker/amendment_expiry/service.py` | `tests/test_amendment_expiry.py` |
| M5 | `cross_reranker` | BM25 词法与法务语义稀疏向量混合召回、正数倍缩放不变 RRF/分位数融合重排与摘要感知缓存命中/失效重算 | `src/lease_rag_broker/cross_reranker/contracts.py`, `src/lease_rag_broker/cross_reranker/hybrid_fusion.py`, `src/lease_rag_broker/cross_reranker/service.py` | `tests/test_cross_reranker.py` |
| M6 | `evidence_binder` | 温度缩放概率校准（NLL 寻优降低 ECE）、逐句原文字符偏移绑定核验与越权/越界/低支撑度显式拒答 | `src/lease_rag_broker/evidence_binder/contracts.py`, `src/lease_rag_broker/evidence_binder/calibrator.py`, `src/lease_rag_broker/evidence_binder/service.py` | `tests/test_evidence_binder.py` |
| M7 | `counsel_ledger` | 六跳法务检索全流程编排、防篡改 SHA-256 核证单落库与台账聚合校验 | `src/lease_rag_broker/counsel_ledger/contracts.py`, `src/lease_rag_broker/counsel_ledger/trace_auditor.py`, `src/lease_rag_broker/counsel_ledger/service.py` | `tests/test_counsel_ledger.py` |
| M8 | `version_swap` | 两步换版收口为原子替换（校验先于写入、失败回滚旧版保持生效、旧版墓碑不删除、单点有效版本）、重叠/已废弃入库严格拒绝并给出冲突明细、新旧租金/违约金/生效日并列交接回执与未重述沿用、历史回执全量扫描后的改判/保持台账 | `src/lease_rag_broker/version_swap/contracts.py`, `terms_extract.py`, `handover.py`, `adjudication.py`, `service.py` | `tests/test_version_swap.py` |

## 陷阱登记

| 陷阱编号 | 业务与算法场景 | 工程处理机制 | 处理位置 | 测试 |
| --- | --- | --- | --- | --- |
| TRAP-23 | 商业租约及补充协议换约边界精确切分（半开时间窗） | 严格采用 `[effective_start, effective_end)` 判定 `start <= as_of < end`，换约整点不重不漏且到期整点自动排除 | `src/lease_rag_broker/amendment_expiry/window_ledger.py` | `tests/test_amendment_expiry.py::TestAmendmentExpiry::test_trap23_half_open_boundary_switchover_no_overlap_no_gap` |
| TRAP-25 | 同一租约多份补充协议生效时间窗重叠检测与冲突标记 | 按租约聚合所有在效补充协议，检查 `max(s1, s2) < min(e1, e2)`（紧邻边界不算重叠），写回 SQLite `conflict_flag` 并输出冲突明细 | `src/lease_rag_broker/amendment_expiry/window_ledger.py`, `src/lease_rag_broker/amendment_expiry/service.py` | `tests/test_amendment_expiry.py::TestAmendmentExpiry::test_trap25_overlapping_amendments_detected_and_flagged` |
| TRAP-26 | 修订失效写入与租户隔离授权更新并发覆盖防护 | 在 SQLite `UPDATE ... WHERE version = ?` 实施乐观锁校验，版本失配抛出 `OptimisticLockError`（HTTP 409 / CLI 退出码 2） | `src/lease_rag_broker/core/lease_store.py`, `src/lease_rag_broker/amendment_expiry/service.py`, `src/lease_rag_broker/tenant_isolator/service.py` | `tests/test_amendment_expiry.py::TestAmendmentExpiry::test_trap26_optimistic_lock_amendment_expiry_rejects_stale_version`, `tests/test_tenant_isolator.py::TestTenantIsolator::test_trap26_optimistic_lock_acl_update_and_stale_version_rejection` |
| TRAP-43 | 租户隔离裁剪后零可用条款、无命中问询与空验证集防 0/0 崩溃 | 隔离层、重排层与校准器统一使用零除安全辅助函数，无 NaN 输出并返回 `EMPTY_TENANT_SCOPE` / `EMPTY_CORPUS` / `NO_RETRIEVAL_HIT` 显式空态码 | `src/lease_rag_broker/tenant_isolator/acl_gate.py`, `src/lease_rag_broker/cross_reranker/service.py`, `src/lease_rag_broker/evidence_binder/calibrator.py` | `tests/test_tenant_isolator.py::TestTenantIsolator::test_trap43_dormant_tenant_zero_accessible_chunks_safe_empty_code`, `tests/test_cross_reranker.py::TestCrossReranker::test_trap43_empty_corpus_returns_explicit_empty_code_no_nan` |
| TRAP-44 | 未校准条款支撑度温度缩放降低 ECE 与无依据/OOD 显式拒答 | 通过网格+黄金分割寻优拟合温度参数 $T>0$ 降低 ECE 与 NLL；低于概率/重叠阈值、越权探查或 OOD 法律问题返回显式拒答码 | `src/lease_rag_broker/evidence_binder/calibrator.py`, `src/lease_rag_broker/evidence_binder/service.py` | `tests/test_evidence_binder.py::TestEvidenceBinder::test_trap44_temperature_scaling_reduces_ece_on_validation_set`, `tests/test_evidence_binder.py::TestEvidenceBinder::test_trap44_ood_and_cross_tenant_probe_explicit_refusal` |
| TRAP-45 | 全角金额符号与中英条款号混排文档精确字符级 Offset 切片还原 | 在未做 NFKC 归一化的原始字符串上直接计算 `[char_start, char_end)` 切片与句级偏移，仅在独立索引字段做归一化，确保 `raw[s:e] == quote` 严格成立 | `src/lease_rag_broker/section_slicer/clause_parser.py`, `src/lease_rag_broker/evidence_binder/service.py` | `tests/test_section_slicer.py::TestSectionSlicer::test_trap45_fullwidth_currency_and_bilingual_clause_offsets`, `tests/test_evidence_binder.py::TestEvidenceBinder::test_trap45_sentence_offset_verified_against_raw_fullwidth_source` |
| TRAP-50 | BM25 词法分与语义余弦分异构尺度融合（正数倍缩放不变） | 摒弃原始分值线性相加，采用平均秩 RRF 与经验分位数融合，任意正数常数倍放大单路分数均不改变候选排序与融合分 | `src/lease_rag_broker/cross_reranker/hybrid_fusion.py`, `src/lease_rag_broker/cross_reranker/service.py` | `tests/test_cross_reranker.py::TestCrossReranker::test_trap50_positive_constant_scaling_invariance`, `tests/test_cross_reranker.py::TestCrossReranker::test_trap50_anti_naive_linear_sum_counterexample` |
| TRAP-54 | 补充协议失效或租户隔离权限哈希变更后拒绝陈旧检索缓存 | 缓存键绑定 `tenant_id + building_id + acl_digest + amendment_digest + config_digest`，任一修订失效或 ACL 变更同时更新摘要并标脏缓存行，读取时返回 `stale_rejected_recomputed` | `src/lease_rag_broker/core/lease_store.py`, `src/lease_rag_broker/amendment_expiry/window_ledger.py`, `src/lease_rag_broker/cross_reranker/service.py` | `tests/test_amendment_expiry.py::TestAmendmentExpiry::test_trap54_cache_digest_mutates_and_invalidates_after_expiry`, `tests/test_counsel_ledger.py::TestCounselLedger::test_trap54_amendment_expiry_propagates_to_reject_stale_cache` |
| TRAP-55 | 两步换版（先作废旧版、后入库新版）中间态查询无版本可依，且两步非原子会出现「新版校验失败但旧版已作废」 | 保留两步路径并在空窗显式判定 `master_fallback`（退回同租约 `master_lease` 半开窗条款，回执带 `master_fallback_edition_ids` 与第 4 跳指标）；新增 `replace_edition` 原子收口：先跑全部校验，再由 `LeaseStore.replace_edition_atomic` 单事务完成旧版 `superseded`+版本递增+窗口右端裁剪到新版起点+墓碑+新版插入+缓存失效；校验失败抛 `EditionConflictError` 且零写入，旧版保持 active/v1；旧版行永不 DELETE | `src/lease_rag_broker/version_swap/service.py`, `src/lease_rag_broker/core/lease_store.py`, `src/lease_rag_broker/amendment_expiry/service.py` | `tests/test_version_swap.py::TestAtomicVersionReplacement::test_trap55_atomic_swap_retires_old_inserts_new_in_one_commit`, `...::test_trap55_validation_failure_keeps_old_edition_effective`, `tests/test_version_swap.py::TestTwoStepMasterFallback::test_gap_between_expire_and_ingest_falls_back_to_master_lease` |
| TRAP-56 | 重叠版本与已废弃版本号通过严格入口入库会破坏「同一租约任一时点一个有效版本」不变量；而宽松两步入库又必须保留 TRAP-25 只打标不拦 | `VersionSwapService.validate_candidate` 输出结构化 `ConflictDetail`（`OVERLAP_WINDOW` 带重叠区间与对方版本、`EDITION_ALREADY_DEPRECATED`、`CANDIDATE_DEPRECATED`、同号/窗口非法/租约不符等）；严格入库与原子换版遇冲突即拒绝（HTTP 409 `EDITION_INGEST_CONFLICT` / CLI 退出码 3）。原子换版比对重叠时排除被指定替换的旧版（其在同事务退役并裁剪窗口），但不排除第三方在效版本；旧 `/api/leases/ingest` 宽松路径行为不变 | `src/lease_rag_broker/version_swap/service.py`, `src/lease_rag_broker/version_swap/contracts.py`, `src/lease_rag_broker/server.py`, `src/lease_rag_broker/cli.py` | `tests/test_version_swap.py::TestStrictIngestConflictRejection::test_trap56_overlapping_and_deprecated_ingest_rejected_with_conflict_details`, `...::test_legacy_two_step_ingest_still_flags_overlap_without_blocking`, `...::TestVersionSwapHttpAndCli::test_http_strict_ingest_conflict_returns_409_with_details` |
| TRAP-57 | 交接回执必须并列新旧租金、违约金与生效日，且新版常只重述部分条款（如 R2 只改违约金/通知期/保证金，未提租金），漏抽会把旧租金结论凭空改掉 | 全角感知术语抽取器在原始串上匹配租金（上下文打分排除物业费/保证金金额）、违约金比例/固定额、通知期「由 X 缩短为 Y」取变更目标值、保证金月数；新文本无命中且无显式覆盖时 `carried_over=True` 逐值沿用旧值并在摘要注明；回执三主维度 `rent/penalty/effective_date` 并列 `old_value/new_value/changed`，带 SHA-256 哈希落 `version_handover_receipts` | `src/lease_rag_broker/version_swap/terms_extract.py`, `src/lease_rag_broker/version_swap/handover.py` | `tests/test_version_swap.py::TestAtomicVersionReplacement::test_trap57_handover_lists_old_new_rent_penalty_effective_dates_and_carries`, `...::test_sparse_new_edition_carries_every_unrestated_term` |
| TRAP-58 | 换版后全量重演历史核证单会以当前状态改写旧结论（旧版全局 superseded 后，过去时点的正确结论也会落到主租约）；只重估受影响回执又可能漏掉同单内其他失效引文 | 原始 `counsel_receipts` 只追加、哈希持续可验；`adjudicate_swap` 全量扫描台账，影响面取每张回执**全部 citations** 与版本清单对失效集的交集；引用失效版的回执经完整 M1..M6 流水线以原问题/时点重估并登记 `changed/CHANGED`（附 `superseding_trace_id` 与新首引），其余登记 `maintained/MAINTAINED` 及理由；汇总报告哈希落 `ledger_adjudications`，取舍策略写入 `policy_note` 与 docs/SPEC §6 | `src/lease_rag_broker/version_swap/adjudication.py`, `src/lease_rag_broker/counsel_ledger/service.py`, `src/lease_rag_broker/core/lease_store.py` | `tests/test_version_swap.py::TestLedgerAdjudication::test_historical_receipts_are_adjudicated_changed_and_maintained`, `...::TestVersionSwapHttpAndCli::test_handover_and_adjudication_survive_sqlite_reopen` |

## 依赖拓扑（DAG）

```text
core/lease_store.py
  ├── M1 section_slicer (无跨模块依赖)
  ├── M2 dialogue_anchor (无跨模块依赖)
  ├── M3 tenant_isolator -> M1.contracts
  ├── M4 amendment_expiry -> M1.contracts
  ├── M5 cross_reranker -> M1.contracts, M4.contracts
  ├── M6 evidence_binder -> M5.contracts
  ├── M8 version_swap -> core, M1.clause_parser (术语抽取)；窗口数学按需惰性复用 M4.window_ledger
  └── M7 counsel_ledger -> M1..M6 公开门面 (__init__.py / contracts.py / service.py)
                         └── 组合 M8 VersionSwapService 并编排台账改判重估
```

> M8 的公共符号同时从 `lease_rag_broker.amendment_expiry` 与 `lease_rag_broker.counsel_ledger` 再导出，便于按 M4/M7 入口调用；`version_swap` 包在模块导入期不反向依赖 M4，避免环。
