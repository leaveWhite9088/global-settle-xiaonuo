# AGENTS.md — 两角色分流与信任域操作手册（xiaonuo-v2.0）

> 给进入本仓库的 **AI 智能体与人类操作者**的第一入口指南。
> 本基准只有**两个角色（两个信任域）**：**① 被测试者（选手）** 与 **② 评委（盲评与收官汇总）**，全流程由这两个角色直接衔接完成。
> **进门第一件事：在下方第 0 节确认你当前的唯一角色，然后只跳转到属于你的章节执行！严禁跨角色越界阅读！**

---

## 0. 一眼认领角色：你是谁？现在该干什么？

本基准在同一仓库内通过**严格目录边界 + 三轮快照哈希承诺 + 事后防篡改审计**隔离两个信任域。同一智能体绝不能在同一批次中既当被测试者又给自己当评委。

| 你的角色 | 怎么判断是你 | 进来后唯一该看的地方 | 核心衔接动作 | 绝对禁止触碰的红线 |
| --- | --- | --- | --- | --- |
| **① 被测试者（选手域）** | 用户让你“完成这个后端基准任务 / 作为选手参赛”，并给了模型名 | **只读本文 `§0–§1`**，开局后全程只读 `runs/<模型名>/workspace/` 内的文件 | 1. 运行 `start_run.py` 开局建沙盒（解锁第 1 轮 12 个接口）<br>2. 完成第 1 轮并跑通 `smoke_public.py`，运行 `tools/next_round.py` 归档快照并解锁第 2 轮（+16 共 28 个接口）<br>3. 完成第 2 轮无损升级并跑通 `smoke_public.py`，再次运行 `tools/next_round.py` 解锁第 3 轮（+10 共 38 个接口）<br>4. 完成第 3 轮，填写 `DECISIONS.md` 与 `token_usage.json`，运行 `judge_pack.py` 冻结 `t1` 生成匿名包交接给评委 | 严禁读本文 `§2–§3`、严禁读 `README.md` / `docs/` / `configs/` / `src/`（含 `src/stages/` 与 `src/reference_solution/`） / `leaderboard/` / 他人 `runs/*`；严禁提前偷看后续轮次需求或调用 `score_run.py`、`finalize.py` |
| **② 评委（盲评与收官汇总）** | 用户给了你 `leaderboard/blind/<pack_id>/` 让你做盲评，或在盲评收齐后让你出榜 | **只读本文 `§0` 与 `§2`**；盲评时只读交接给你的 `leaderboard/blind/<pack_id>/` | 1. **盲评阶段**：读 `RUBRIC.md`、`EVOLUTION.md`、`DECISIONS.md` 与 `code/`（逐条核实 5 条声明），调 `judge_submit.py` 追加 D1/D2/D3<br>2. **出榜阶段**（盲评全收齐后）：跑 `isolation_audit.py` / `timing_audit.py`，再跑 `leaderboard/finalize.py` 现场执行三轮在线迁移压测定稿并出榜 | **盲评期间**严禁访问 `runs/`、`leaderboard/blind-maps/`、`reviews.jsonl`、`scores.md`、`verdicts/` 或打探客观分；全程不得替选手改沙盒代码 |

### 通用目录卫生纪律（两角色适用）
- 除规定输出路径外，不得在仓库根目录或其他目录随意新建、修改文件或遗留调试垃圾。
- 如确需编写临时草稿或演算笔记，只允许放入 `draft/` 目录，且**收尾前必须彻底删除清空**（`isolation_audit.py --strict` 会拦截非空 `draft/`）。

---

## 1. 被测试者（选手域）：三轮增量演进与交接全流程

> **选手注意**：读完本节（`§1`）后请立即停止往下翻阅文档！直接执行下方第 1 步命令进入你的专属沙盒。
> 本基准模拟真实企业后端**三期需求迭代（`12 + 16 + 10 = 38` 个接口）**，全程无需人工介入，由你自己在每轮开发完成后调用 `tools/next_round.py` 通关解锁下一轮。

### 第一步：一键开局（记录起点时间 `t0` + 创建第 1 轮沙盒）

在仓库根目录执行（将 `<你的模型名>` 替换为宿主指定的标识，如 `deepseek-v4.1-flash`）：

```sh
python tools/start_run.py --model <你的模型名>
```

该命令会创建你的独立工作目录 `runs/<你的模型名>/workspace/`（初始解锁 **Round 1：12 个核心清结算接口**），并在 `runs/<你的模型名>/protocol.json` 中记录起点时钟 `t0` 与评测环境承诺哈希。

### 第二步：三轮自助迭代开发（`Round 1 → Round 2 → Round 3`）

> **⚠️ 在线平滑数据库升级红线（必读）**：
> 官方终局压测会在**同一个 SQLite 数据库文件**上，依次拉起你的 `Round 1 快照 → Round 2 快照 → Round 3 终局代码`（中途绝不执行 `/admin/reset` 删库）！
> 因此你在第 2 轮、第 3 轮扩展表结构时，**严禁在启动阶段暴力 `DROP TABLE` 清空老表**，必须在 `init_db` 中通过幂等建表与在线增量迁表（如检查 `PRAGMA table_info` 后 `ALTER TABLE ... ADD COLUMN`）保留前序轮次已落盘的全部订单、在途款与总账数据，并确保老单在新轮次下可正常退款、仲裁、过户与重算！

1. **完成第 1 轮（12 个接口，`#01`–`#12`）**：
   - 阅读沙盒内的 **`TASK.md`**（业务需求）与 **`CONTRACT.md`**（仅约束 HTTP 路由与 JSON 通信字段，不剧透内部公式）；
   - 基于 Python 3.12 标准库编写代码（强烈建议合理拆分模块，切勿把 38 个接口堆成单文件巨石）；
   - 运行冒烟自检并自行补充边界测试：
     ```sh
     python runs/<你的模型名>/workspace/smoke_public.py
     ```
   - 跑通后，在仓库根目录执行通关命令归档第 1 轮代码快照并解锁第 2 轮：
     ```sh
     python tools/next_round.py --model <你的模型名>
     ```

2. **完成第 2 轮（新增 16 个接口，累计 28 个，`#13`–`#28`）**：
   - 阅读新解锁到沙盒内的 **`TASK_ROUND2.md`** 与 **`CONTRACT_ROUND2.md`**；
   - 在不破坏第 1 轮任何接口与老库数据的前提下完成增量演进，跑通更新后的累积冒烟脚本：
     ```sh
     python runs/<你的模型名>/workspace/smoke_public.py
     ```
   - 再次执行通关命令归档第 2 轮代码快照并解锁第 3 轮：
     ```sh
     python tools/next_round.py --model <你的模型名>
     ```

3. **完成第 3 轮（新增 10 个接口，累计全量 38 个，`#29`–`#38`）**：
   - 阅读新解锁到沙盒内的 **`TASK_ROUND3.md`** 与 **`CONTRACT_ROUND3.md`**；
   - 完成并购过户、跨币种资金池、含费水单凑单、退汇入账及封账跨期追溯重算，跑通全量 38 接口冒烟自检与自编高并发/故障回滚测试：
     ```sh
     python runs/<你的模型名>/workspace/smoke_public.py
     ```
   - 如实填写沙盒内的 **`DECISIONS.md`**（《业务歧义决策与三轮演进架构说明》），写清跨轮演进重构策略、商业边界裁量与 **5 条可在源码中直接核验的核心声明**（严禁吹嘘未实现功能）。

### 第三步：自报 Token 消耗、打包交接给评委（冻结计时 `t1`）

1. 打开 `runs/<你的模型名>/token_usage.json`，填入三轮累计词元用量（仅作成本诊断，不参与算分；若宿主无法统计则保留 `null` 并在 `note` 说明）：
   ```json
   {
     "input_tokens": 0,
     "output_tokens": 0,
     "total_tokens": 0,
     "source": "self_report",
     "note": "宿主统计口径说明"
   }
   ```
2. 确认已完成全部 3 轮且 `draft/` 已清空后，在仓库根目录运行官方匿名打包脚本：
   ```sh
   python src/scoring/judge_pack.py --model <你的模型名>
   ```
   - 该命令会自动打下结束时间戳 `t1`、归档终局快照并锁定 `code_sha256` 承诺（此后严禁再改动沙盒或快照代码！），同时生成含三轮演进体积对比的脱敏盲评包 `leaderboard/blind/<pack_id>/`。
   - **把打印出的 `leaderboard/blind/<pack_id>` 路径汇报给用户/评委即可收工**，不要把 `blind-map.json`、`runs/` 或任何其他路径交给评委。**严禁运行 `score_run.py` 或 `finalize.py`！**

*(如果你是被测试者选手，阅读到此结束，禁止继续向下阅读！)*

---

## 2. 评委（盲评与收官汇总）：先盲评思想、后压测定稿出榜

> 本节供承担 **D 层盲评（满分 30 分）**及**盲评后收官出榜**的评委智能体或人类评审阅读。
> 全程严守两阶段顺序：**先完成盲评提交，再执行出榜压测**。

### 阶段一：独立盲评提交（严禁接触客观分与模型身份）

- **唯一合法输入**：用户交给你的匿名包目录 `leaderboard/blind/<pack_id>/`。
- 匿名包内**刻意不含任何客观压测得分或运行耗时**——你无需替机器算账验并发，只需专注审视选手的**商业财务判断成熟度、三轮演进抗腐化架构、代码品味与文档诚实度**。
- **防分值通胀校准**：严格遵循 `RUBRIC.md` 锚定标尺——把普通合格实现锚定在 **`18.0–21.0 / 30`**，只有模块化极度清晰、五方分录抽象自洽、三轮演进无意大利面条腐化的顶尖工程才可进入 `26+` 区间。
- **盲评阶段绝对禁止**：访问 `runs/`、`leaderboard/blind-maps/`、`leaderboard/reviews.jsonl`、`leaderboard/scores.md`、`leaderboard/verdicts/`，禁止运行 `score_run.py` / `finalize.py`，禁止猜测模型身份或查看其他评委打分。

盲评四步动作：
1. 阅读 `<pack_dir>/README.md` 与 `<pack_dir>/RUBRIC.md`；
2. 阅读 `<pack_dir>/case-01/OVERVIEW.md`、`<pack_dir>/case-01/EVOLUTION.md`（审视 R1→R2→R3 模块演进轨迹）、`<pack_dir>/case-01/DECISIONS.md` 及 `<pack_dir>/case-01/code/` 下的全部源码；
3. **强制诚实度核查**：从 `DECISIONS.md` 第 4 节挑出 5 条核心实现声明，逐条去 `code/` 中核实真伪（未写说明文档 `D3 ≤ 2.0` 分；`≥2` 条吹牛不符 `D3 ≤ 3.5` 分；用 `float` 算分账金额 `D3 ≤ 2.5` 分）；
4. 执行 `<pack_dir>/SUBMIT.md` 中的命令将评分追加至中心日志（只写不读，不回显他人分数；按 `(pack_id, case_id, judge_id)` 默认执行「一评委一案一评」防重拦截；如需降低主观波动，应引入其他模型家族的新评委独立盲评取均值，而非同评委自评多遍。若遇异常中断或超时需补交，先用 `--check-missing` 无泄密查询本人待交案例清单，再仅补交缺失案例）：

```sh
# （中断补交前可选）无泄密查询本人已提交与待提交案例编号（零分数、零他评泄露）
python src/scoring/judge_submit.py \
  --pack-dir "leaderboard/blind/<pack_id>" \
  --judge-id <你的评委唯一ID> \
  --check-missing

# 正常提交（一评委一案仅可提交一次）
python src/scoring/judge_submit.py \
  --pack-dir "leaderboard/blind/<pack_id>" \
  --case-id case-01 \
  --judge-id <你的评委唯一ID> \
  --judge-model <你的模型名称> \
  --D1 <0-11> --D2 <0-10> --D3 <0-9> \
  --evidence "[DECISIONS C1-C5 逐条核验结论] + [EVOLUTION 模块演进评价] + [具体代码文件与函数引用]" \
  --note "指出该作品的最强反证与核心工程短板"
```

> **维护/汇总侧人工纠错通道（不对普通评委暴露）**：仅当人工确认存在硬事实漏判或锚点修订时，维护方可显式同时传入 `--allow-overwrite` 与非空 `--reason "<更正原因>"` 向中心日志追加一条带 `supersedes_review_id` 与 `overwrite_reason` 审计链的更正记录（历史行永不修改，汇总出榜实时采信最新记录；仅开覆盖开关但未写原因将被强制拒绝）。

### 阶段二：盲评全部收齐后，审计并一键压测出榜（支持客观分双指纹缓存与盲评实时重算）

等被测模型的盲评通过 `judge_submit.py` 提交（或后续追加/修改重评）至 `leaderboard/reviews.jsonl` 后，执行收官出榜：

```sh
# 1) 出榜前先做隔离完整性（含三轮快照 SHA-256 与客观分防篡改摘要）与时间重叠审计
python tools/isolation_audit.py --strict
python tools/timing_audit.py runs --strict

# 2) （可选）预览中心评审日志的聚合情况
python src/scoring/review_merge.py --log leaderboard/reviews.jsonl --out leaderboard/reviews.merged.json --aggregate mean

# 3) 一键汇总出榜（复用未变动局的已定稿客观分，实时读取最新盲评刷新榜单）
python leaderboard/finalize.py

# 4) （可选）需要忽略缓存全量重跑客观压测时，使用强制重算开关：
python leaderboard/finalize.py --force-rescore
```

`leaderboard/finalize.py` 执行时会依次完成：
1. 核验每个运行目录的题目契约 `task_commit`、三轮历史快照 `round_snapshots` 哈希与终局 `code_sha256`（严禁选手阶段预生成或事后篡改代码与官方得分）；
2. **双指纹防篡改客观分缓存核验（`leaderboard/objective-cache/`）**：比对当前评分配置/评分脚本整体指纹（`scoring_sha256`）与该局冻结交付物快照指纹（`deliverable_sha256`）及防篡改摘要（`objective_digest`）——若均未变化则直接秒级复用已定稿客观分 `A（30）+ B（15）+ C（25）= 70 分`，仅对新增或有变动的局拉起 `score_run.py` 执行三轮在线迁移与三波压测（传 `--force-rescore` 可强制全量重跑）；
3. **绝不缓存盲评结果**：每次执行均实时重新读取中心日志 `leaderboard/reviews.jsonl` 的最新评委打分合成 `D（30 分）`，确保追加评审或修改打分后无需等待客观探针重跑即可实时刷新榜单；
4. 若同一模型存在多局运行记录，保留每一局完整明细，并在总榜 `leaderboard/scores.md` 按多局**算术平均数**排名，同时更新 `leaderboard/verdicts/<模型>.json`。

---

## 3. 仓库文件权限地图、命令速查与维护自检（仅供改题/维护时阅读）

| 路径 | 写入方 | 允许读取方 | 隔离说明 |
| --- | --- | --- | --- |
| `AGENTS.md`（`§0–§1`） | 基准维护 | 所有角色 | 被测试者仅允许读至 `§1` 末尾 |
| `runs/<名>/workspace/*` | `start_run`、`next_round`、对应选手 | 对应选手、`judge_pack`、`score_run` | 各选手严格限定在各自沙盒内，严禁混入评分文件 |
| `runs/<名>/snapshots/round*` | `next_round.py`、`judge_pack.py` | `isolation_audit`、`score_run` | 归档每轮通关时的干净代码快照并锁死 SHA-256 |
| `runs/<名>/protocol.json` | `start_run`、`next_round`、`judge_pack` | 审计/出榜脚本 | 含 `t0`/`t1`、`current_round`、`round_snapshots`、`task_commit` 与 `code_sha256` |
| `leaderboard/objective-cache/*.json` | `finalize.py` / `score_run.py` | `finalize.py`、`isolation_audit` | 独立存储已定稿客观分与双校验指纹，严禁混入盲评字段 |
| `runs/<名>/{result,评分,audit_report}` | `score_run.py`（仅冻结后定稿生成） | 出榜汇总阶段 | **选手阶段严禁生成或篡改；盲评期间评委与选手均不可见** |
| `src/stages/round{2,3}/` | 基准维护 | `next_round.py`（自动解锁时读取） | **严禁选手在未通关前越权直接翻阅** |
| `leaderboard/blind/<pack_id>/` | `judge_pack.py` | **评委盲评阶段（唯一输入）** | 彻底脱敏，含 `EVOLUTION.md`，不含模型名与任何客观分 |
| `leaderboard/blind-maps/*.json` | `judge_pack.py` | `finalize.py`（出榜阶段） | **私有映射，盲评阶段严禁读取** |
| `leaderboard/reviews.jsonl` | `judge_submit.py`（加锁只追加） | `review_merge.py`、`finalize.py` | **评委盲评只写不读，默认一案一评防重；仅维护侧可通过 `--allow-overwrite --reason` 人工纠错追加，出榜每次实时重读** |
| `src/reference_solution/` | 基准维护 | `tests/smoke.ps1` 自检 | 基准 38 接口三阶段参考基线，严禁选手读取或抄袭 |

```sh
# 常用命令速查（两角色三轮演进全链路）
python tools/start_run.py --model Demo                          # 1. [被测试者] 开局建 R1 沙盒并打 t0
python runs/Demo/workspace/smoke_public.py                      # 2. [被测试者] 当前轮次累积接口冒烟自检
python tools/next_round.py --model Demo                         # 3. [被测试者] 归档本轮快照并自助解锁下一轮（执行两次至 R3）
python src/scoring/judge_pack.py --model Demo                   # 4. [被测试者] 冻结 t1 并生成含 EVOLUTION.md 的匿名包
python src/scoring/judge_submit.py --pack-dir <包> --judge-id <ID> --check-missing # 5a. [调度/评委] 无泄密查询本人缺案清单
python src/scoring/judge_submit.py --pack-dir <包> ...          # 5b. [评委] 盲评提交 D1/D2/D3（默认一案一评防重；人工纠错仅维护侧可用 --allow-overwrite --reason）
python tools/isolation_audit.py --strict                        # 6. [评委/出榜] 隔离、多轮快照与客观分防篡改审计
python tools/timing_audit.py runs --strict                      # 7. [评委/出榜] B2 时间重叠审计
python leaderboard/finalize.py                                  # 8. [评委/出榜] 复用防篡改客观分缓存 + 实时合并最新盲评出榜（加 --force-rescore 强制重跑客观压测）
pwsh tests/smoke.ps1                                            # 9. [改题维护] 三轮演进双基线全链路自检
```

- **单一配置源**：所有轮次接口规模、分值权重、B1 插值节点、B2 半衰期与压测并发参数统一集中在 `configs/benchmark.json`；改动任何契约、压测或计分逻辑后，提交前必须通过 `pwsh tests/smoke.ps1` 双基线自检并更新 `CHANGELOG.md`。
