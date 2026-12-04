> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 中药饮片炮制别称检索（herb_decoction_query）

面向医院中药房调剂审核员的处方饮片地方俗称查询改写、药典炮制规范修订版管理与配伍禁忌拦截后端系统。仅依赖 Python 3.11 标准库，无需安装第三方包。

## 核心能力

- **处方饮片切分与字符偏移对齐**：识别炮制前缀（如蜜炙、醋炙、酒炙、法制）、括号炮制注记与全半角剂量，支持 Emoji、全角符号与组合变音符混排并保留精确原文 `[char_begin, char_end)` 切片。
- **药典修订版与等价类归并**：使用并查集将地方俗称与药典正名归并为输入顺序无关的等价类并选举规范代表元；对半开生效窗 `[valid_from, valid_until)` 重叠修订版打标 `WINDOW_OVERLAP` 并拒绝激活。
- **炮制工艺展开与缓存治理**：展开前先做有向环检测并报告环路径；缓存键绑定引擎版本、策略摘要与药典修订哈希，上游变动即刻自动失效。
- **多路饮片召回与空集安全**：结合字符 n-gram BM25、炮制适配度与性味归经属性匹配；无命中或全负样本桶返回约定状态 `NO_MATCHING_HERB` 与零除保护指标。
- **配伍禁忌显式优先级裁决**：对十八反、十九畏、妊娠禁用/慎用与炮制减毒注记按显式数值优先级仲裁并输出冲突报告，任意打乱规则加载顺序结果保持不变。
- **异构校准排序与分布外拒识**：以分位数 + RRF 融合消除多路量纲差异并叠加 IPS 位置纠偏；采用温度缩放降低概率校准误差（ECE），并以自由能门限对非药材噪声触发 `OOD_REJECTED`。
- **处方审单追踪账本**：将审方结论绑定到药典修订哈希写入 SQLite WAL，并支持原子临时文件替换生成带 SHA-256 校验封条的 JSON 快照。
- **改方复审与确认复用治理**：改方批次按饮片身份（非行号）匹配旧方逐味召回确认，依据指纹变化的味强制重审并把当次配伍依据记入审单；`submission_id` 幂等重试不新增审单，`source_review_id` 唯一约束保证同一旧版只能接一份后继（TRAP-57）。

## 快速开始

```bash
# 1. 导入饮片库、初始药典修订版与配伍禁忌规则
PYTHONPATH=src python3 -m herb_decoction_query bootstrap

# 2. 审单正常处方
PYTHONPATH=src python3 -m herb_decoction_query screen \
  --prescription "🌿 醋元胡（醋炙）９ｇ、蜜甘草６ｇ、酒军６ｇ" \
  --preferred-method "醋炙"

# 3. 运行脏数据退化探针（窗口重叠、炮制环、OOD 噪声与多规则冲突）
PYTHONPATH=src python3 -m herb_decoction_query probe-dirty

# 4. 提交新药典修订版并查看账本状态与导出原子快照
PYTHONPATH=src python3 -m herb_decoction_query revise-dict \
  --json-file sample_data/pharmacopoeia_rev_dirty.json \
  --key valid_next_revision
PYTHONPATH=src python3 -m herb_decoction_query ledger-inspect --write-snapshot

# 5. 启动纯标准库 HTTP 网关（默认监听 8000，compose 映射至 18321）
PYTHONPATH=src python3 -m herb_decoction_query listen --bind 127.0.0.1 --port 8000
```

### 改方复审（revision re-audit，TRAP-57）

在既有筛查入口上接着审改过的处方。一键场景驱动会审完 `sample_data/ward_prescriptions.jsonl` 旧方、
提交 `sample_data/prescription_revision_batch.json` 中的两份改方、验证中断重试幂等与接链基数约束，
并产出当前版本审单报告：

```bash
/opt/py311/bin/python3 scripts/run_revision_scenario.py
# 产物：var/revision_scenario_report.json、var/revision_audit_report.md、
#       var/snapshots/prescription_audit_snapshot.json（SHA-256 封条）

# 或分步使用批次入口（旧方审单需已在账本中）：
PYTHONPATH=src python3 -m herb_decoction_query revision-batch \
  --json-file sample_data/prescription_revision_batch.json
PYTHONPATH=src python3 -m herb_decoction_query revision-chains

# 或在既有 screen 入口上带接链参数审单份改方；相同 --submission-id 重试不新增审单：
PYTHONPATH=src python3 -m herb_decoction_query screen \
  --prescription "姜夏９ｇ、熟川乌３ｇ、炙甘草６ｇ" \
  --rx-id RX-1002-R1 --patient-flags PREGNANT --preferred-method 法制 \
  --based-on-rx-id RX-1002 --submission-id SUB-RX-1002-R1-20261204 \
  --batch-id BATCH-WARD-20261204-REV-01
```

场景中的两份改方：

- `RX-1002` 旧方 `熟川乌３ｇ、法夏９ｇ、炙甘草６ｇ`（PREGNANT，裁决 BLOCKED：十八反乌头↔半夏 + 妊娠禁用乌头）
  的改方 `姜夏９ｇ、熟川乌３ｇ、炙甘草６ｇ`：调换川乌/半夏两行序位，并把 `法夏（法半夏/法制）`
  改写为 `姜夏（姜半夏/姜炙）`。按行号串用旧确认会让 `姜夏` 错挂旧第 1 行 `熟川乌` 的乌头族确认；
  系统按饮片身份（`base_herb`/规范饮片）匹配，`姜夏` 正确接回旧 `法夏` 的半夏身份，
  因炮制写法与确认饮片依据变化判定 `RECHECKED` 并按新版重新裁决，终局仍为 BLOCKED。
- `RX-1003` 旧方 `生晒参６ｇ、灵脂６ｇ`（十九畏，REVIEW_REQUIRED）的改方
  `生晒参９ｇ、醋灵脂６ｇ`：剂量调整与炮制写法显化不改变人参族/五灵脂族配伍依据，
  两味确认均 `REUSED`（剂量变化仅记为非依据变更）。

规则语义：

- 旧方逐味召回确认持久化于 `herb_confirmations`；新方按身份键一对一匹配，行号仅作溯源。
- 依据指纹（饮片编码/炮制法/族属/孕产风险 + 药典修订哈希/策略摘要/规则集摘要/患者标记）
  未变 → `REUSED`；有变化 → `RECHECKED`，新版完整重跑召回与配伍裁决，
  并把 `old_basis` 与 `current_basis`（当次命中规则 ID/类别/优先级）记入审单 `revision_review`。
- `revision_chains.source_review_id` 唯一：同一旧版审单只能接一份后继，重复接链返回
  `CHAIN_ALREADY_LINKED`（HTTP 409，CLI 退出码 2）。
- `submission_id` 为幂等键，改方中断后原样重试只重放原审单（审单号由提交键确定性派生），
  不新增审单；重启进程后同样幂等。

## 运行测试

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

## HTTP 接口

- `GET /healthz`：存活探针与 SQLite WAL 状态检查
- `GET /routes`：返回已注册接口清单
- `GET /v1/ledger/overview`：查询数据库统计、当前生效药典版本与缓存状态
- `GET /v1/pharmacopoeia/revisions`：列出药典修订历史与重叠冲突标记
- `POST /v1/pharmacopoeia/activate`：提交新药典修订版（窗口重叠返回 HTTP 409）
- `POST /v1/prescriptions/screen`：执行处方饮片解析、改写、召回、配伍审核与校准排序
- `POST /v1/prescriptions/revisions`：提交单份改方（身份沿用/依据重审/接链与幂等）
- `POST /v1/prescriptions/revisions/batch`：同批提交两份或多份改方
- `GET /v1/prescriptions/revisions/chains`：列出改方接链条目与提交账本
- `GET /v1/audit/entries`：按修订版筛选处方审单账本（改方审单含 `revision_review` 逐味依据）
- `POST /v1/audit/snapshot`：原子导出带 SHA-256 封条的 JSON 审计快照
