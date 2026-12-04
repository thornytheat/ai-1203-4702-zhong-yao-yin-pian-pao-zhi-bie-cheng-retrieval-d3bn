# 处方饮片检索与审方数据契约规范

## 1. 持久化存储模型（SQLite WAL）

`DecoctionVault` 在 `PRAGMA journal_mode=WAL` 下维护六张核心数据表：

- `pharmacopoeia_revisions`：记录药典版本、修订编号、半开生效时间窗 `[valid_from, valid_until)`、生命周期状态（`CURRENT` / `SUPERSEDED` / `REJECTED_OVERLAP`）、冲突标记与内容摘要 `revision_digest`。
- `herb_alias_edges`：保存原始地方俗称到目标饮片的有向边、地域标签与药典编码。
- `herb_canonical_groups`：保存经并查集等价类归并后的成员到规范代表元映射表，确保重启后查询结果稳定。
- `materia_catalog`：医院中药房饮片目录，含炮制方法、性味、归经、配伍族属、孕产风险等级、剂量范围与历史调剂位次。
- `incompatibility_rules`：十八反、十九畏、妊娠禁用/慎用及地方经验注记规则库。
- `prescription_reviews`：处方审单账本，将审方结论、阻断饮片清单与当前生效药典修订哈希及策略摘要绑定落库；改方审单的 `body_json` 内额外携带 `revision_review`（逐味复用判定、`old_basis`/`current_basis` 与当次规则依据）。
- `herb_confirmations`：每份审单逐味条款的检索确认（命中饮片编码、炮制法、族属、多路分数与 `basis_json` 配伍依据指纹），是改方沿用旧方召回结果的身份匹配数据源；确认 ID 由 `(review_id, line_index, clause_term, piece_code)` 确定性派生，重试重录只替换不新增。
- `revision_submissions`：改方提交账本，以 `submission_id` 为主键承载幂等键、请求哈希、来源旧版、状态（`ACCEPTED`/`REJECTED`）与完整结果 JSON；中断后同键重试直接重放存储结果。
- `revision_chains`：改方接链账本，`source_review_id` 唯一（同一旧版审单只能接一份后继）、`submission_id` 与 `successor_review_id` 各自唯一；重复接链写入 `CHAIN_ALREADY_LINKED` 拒绝记录且不产生审单。

## 2. 版本生效与下游传播链路

1. 通过 `PharmacopoeiaRegistry.register_revision` 提交修订版时，先完成等价类归并与半开时间窗重叠检测；存在重叠则写入 `REJECTED_OVERLAP` + `WINDOW_OVERLAP` 而不替换 `CURRENT`。
2. `ProcessingExpander.expand_prescription` 读取现行修订版，检查 `(engine_release, policy_digest, revision_digest)` 水位；任一变化立即清空旧缓存并重新验证无环后展开。
3. `MateriaRetriever` 执行多路倒排与归经属性召回，空命中时返回 `NO_MATCHING_HERB`。
4. `ContraindicationGuard` 对同方饮片对与患者孕产标记执行顺序无关的显式优先级裁决并生成冲突报告。
5. `DosageRanker` 完成分位数/RRF 融合、IPS 位置纠偏、温度缩放校准及自由能 OOD 拒识判定。
6. `PrescriptionAuditLedger` 将最终结果写入 SQLite 并通过临时文件 + `os.replace` 原子导出带 SHA-256 封条的 JSON 快照。

## 3. 状态码与裁决语义

- `APPROVED`：无配伍禁忌与 OOD 拒识，可正常调剂。
- `CAUTION_PASS`：触发妊娠慎用等提示级规则，需医师确认。
- `REVIEW_REQUIRED`：触发十九畏等复核级拦截。
- `BLOCKED`：触发十八反或妊娠禁用等高优先级硬阻断。
- `OOD_REJECTED`：非药材乱码或低覆盖低置信输入触发分布外拒识。
- `WINDOW_OVERLAP`：修订版生效窗重叠被拒，HTTP 网关返回 `409 Conflict`。

## 4. 改方复审与确认复用契约（TRAP-57）

1. 旧方经 `screen` 入口审定时，`PrescriptionAuditLedger.record_review` 在同一事务内把每个有召回命中的条款写成一条 `herb_confirmations`，其 `basis_json` 记录决定配伍裁决的依据指纹：`piece_code/canonical_name/base_herb/processing_method/family_tag/pregnancy_risk` 加 `edition/revision_code/revision_digest/policy_digest/rules_digest/patient_flags`。
2. 改方批次 `POST /v1/prescriptions/revisions/batch`（CLI `revision-batch`，场景驱动 `scripts/run_revision_scenario.py`）逐项处理；每份提交以 `submission_id` 为幂等键，先查 `revision_submissions`，命中即重放 `result_json` 并置 `replayed=true`，不重新筛查、不新增审单。
3. 来源旧版按 `source_review_id` 精确解析或按 `source_rx_id` 取最新审单；随后检查 `revision_chains.source_review_id` 唯一约束与进程内接链锁。已有后继时返回 `CHAIN_ALREADY_LINKED`（单份 HTTP 接口映射 `409`，CLI 退出码 `2`），仅落拒绝提交记录。
4. 新方仍完整执行解析→展开→召回→配伍裁决→排序（安全路径不因复用而跳过）；`build_reuse_plan` 以 `base_herb`（其次规范名/族属+解析基名/原文词）做与行号无关的一对一身份匹配。新行按判定输出：
   - `REUSED`：身份匹配且依据指纹逐字段不变，旧确认继续适用（行序变化不影响）；
   - `RECHECKED`：身份相同但饮片编码/炮制写法/族属或裁决上下文变化，按新版重新召回审查，决策中列出 `basis_changes` 与 `current_basis`（含该味触及的冲突目标、胜出/被覆盖规则）；
   - `NEW`：新方新增、无旧确认；旧确认未被任何新行匹配则列入 `removed_old_clauses`。
5. 接受的改方审单使用由 `submission_id` 确定性派生的 `AUD-` 审单号，`revision_review` 块随 `body_json` 落库并进入原子快照；即使在审单提交后、接链记录前中断，重试重跑同一确定性审单也只 `INSERT OR REPLACE` 同一行。
