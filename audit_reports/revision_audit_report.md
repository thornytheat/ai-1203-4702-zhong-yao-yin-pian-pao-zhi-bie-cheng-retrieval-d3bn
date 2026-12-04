# 改方复审当前版本审单报告

- 批次号：`BATCH-WARD-20261204-REV-01`
- 执行时间（UTC）：2026-12-04T01:09:14Z
- 现行药典：`REV-2025.1`（digest `ac5f97e60b339094…`）
- 旧方审单 4 份；改方审单 2 份
- 批次结果：新接受 2，拒绝 0，重放 0
- 重试后审单总数不变：6 份；接链 2 条

## 一、两份改方审单结论

| 改方提交 | 新 rx_id | 审单号 | 裁决 | 旧版审单 | 沿用/重审 |
|---|---|---|---|---|---|
| SUB-RX-1002-R1-20261204 | RX-1002-R1 | `AUD-300A83B48A402E` | **BLOCKED** | `AUD-9FD83E6F594EDD` | 沿用 2 / 重审 1 / 新增 0 |
| SUB-RX-1003-R2-20261204 | RX-1003-R2 | `AUD-078DC29ED50BF4` | **REVIEW_REQUIRED** | `AUD-78263DAF310A75` | 沿用 2 / 重审 0 / 新增 0 |

## 二、逐味确认适用性与当次配伍依据（TRAP-57 身份匹配）

### SUB-RX-1002-R1-20261204（RX-1002-R1）→ BLOCKED

新版原文：`姜夏９ｇ、熟川乌３ｇ、炙甘草６ｇ`

| 新行号 | 新版饮片（行内词） | 匹配方式 | 旧行号 | 旧方词 | 判定 | 依据变化 | 当次确认饮片 / 族属 | 当次命中规则 |
|---|---|---|---|---|---|---|---|---|
| 0 | 姜夏 | BASE_HERB_IDENTITY | 1 | 法夏 | **RECHECKED** | piece_code: CHP-0301-FBX→CHP-0302-JBX；canonical_name: 法半夏→姜半夏；processing_method: 法制→姜炙 | CHP-0302-JBX 姜半夏（半夏族） | RULE-18F-02, RULE-MIT-01 |
| 1 | 熟川乌 | BASE_HERB_IDENTITY | 0 | 熟川乌 | **REUSED** | 无 | CHP-0401-ZCW 制川乌（乌头族） | RULE-18F-02, RULE-MIT-01, RULE-PREG-01 |
| 2 | 炙甘草 | BASE_HERB_IDENTITY | 2 | 炙甘草 | **REUSED** | 无 | CHP-0101-ZGC 炙甘草（甘草族） | — |

冲突裁决明细：
- `PAIR:乌头族+半夏族` → 终局 `BLOCK`；胜出规则 `RULE-18F-02`（EIGHTEEN_INCOMPATIBLE，优先级 100）；被覆盖：RULE-MIT-01；涉及饮片：CHP-0302-JBX, CHP-0401-ZCW
- `SINGLE:乌头族` → 终局 `BLOCK`；胜出规则 `RULE-PREG-01`（PREGNANCY_FORBIDDEN，优先级 85）；被覆盖：无；涉及饮片：CHP-0401-ZCW

### SUB-RX-1003-R2-20261204（RX-1003-R2）→ REVIEW_REQUIRED

新版原文：`生晒参９ｇ、醋灵脂６ｇ`

| 新行号 | 新版饮片（行内词） | 匹配方式 | 旧行号 | 旧方词 | 判定 | 依据变化 | 当次确认饮片 / 族属 | 当次命中规则 |
|---|---|---|---|---|---|---|---|---|
| 0 | 生晒参 | BASE_HERB_IDENTITY | 0 | 生晒参 | **REUSED** | 无 | CHP-0601-RS 人参（人参族） | RULE-19W-01 |
| 1 | 醋灵脂 | BASE_HERB_IDENTITY | 1 | 灵脂 | **REUSED** | 无 | CHP-0602-WLZ 五灵脂（五灵脂族） | RULE-19W-01 |

冲突裁决明细：
- `PAIR:五灵脂族+人参族` → 终局 `WARN_BLOCK`；胜出规则 `RULE-19W-01`（NINETEEN_FEARS，优先级 70）；被覆盖：无；涉及饮片：CHP-0601-RS, CHP-0602-WLZ

## 三、链约束与幂等验证

- 同一旧版重复接链探针 `SUB-PROBE-CHAIN-CONFLICT-RX1002`：accepted=False，reason=`CHAIN_ALREADY_LINKED`（符合“同一旧版只能接上一份”）。
- 同批次原样重试：batch_replayed=True，replayed_count=2，审单总数未增加。
- 重启 Workflow 后再次重放：batch_replayed=True。
- 接链条目：2 条；快照封条校验：True。

> 本报告由 `scripts/run_revision_scenario.py` 依据 SQLite WAL 账本与原子快照自动生成；
> 每份改方审单的完整 `revision_review`（含逐味 old_basis/current_basis 与规则依据）见
> `var/decoction_vault.sqlite3` 的 `prescription_reviews.body_json` 与
> `var/snapshots/prescription_audit_snapshot.json`。
