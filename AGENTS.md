# AGENTS.md — 两角色分流与信任域操作手册

> 给进入本仓库的 **AI 智能体与人类操作者**的第一入口指南。
> 本基准只有**两个角色（两个信任域）**：**① 被测试者（选手）** 与 **② 评委（盲评与收官汇总）**，全流程由这两个角色直接衔接完成。
> **进门第一件事：在下方第 0 节确认你当前的唯一角色，然后只跳转到属于你的章节执行！严禁跨角色越界阅读！**

---

## 0. 一眼认领角色：你是谁？现在该干什么？

本基准在同一仓库内通过**严格目录边界 + 哈希承诺 + 事后审计**隔离两个信任域。同一智能体绝不能在同一批次中既当被测试者又给自己当评委。

| 你的角色 | 怎么判断是你 | 进来后唯一该看的地方 | 核心衔接动作 | 绝对禁止触碰的红线 |
| --- | --- | --- | --- | --- |
| **① 被测试者（选手域）** | 用户让你“完成这个后端基准任务 / 作为选手参赛”，并给了模型名 | **只读本文 `§0–§1`**，开局后全程只读 `runs/<模型名>/workspace/` 内的文件 | 1. 运行 `start_run.py` 开局建沙盒<br>2. 在沙盒内编码、跑通 `smoke_public.py`、填写 `DECISIONS.md` 与 `token_usage.json`<br>3. 运行 `judge_pack.py` 冻结计时并生成匿名包，将 `leaderboard/blind/<pack_id>/` 路径交给评委 | 严禁读本文 `§2–§4`、严禁读 `README.md` / `构建与设计说明.md` / `docs/` / `configs/` / `src/` / `leaderboard/` / 他人 `runs/*`；严禁调 `score_run.py` 或 `finalize.py` |
| **② 评委（盲评与收官汇总）** | 用户给了你 `leaderboard/blind/<pack_id>/` 让你做盲评，或在盲评收齐后让你出榜 | **只读本文 `§0` 与 `§2`**；盲评时只读交接给你的 `leaderboard/blind/<pack_id>/` | 1. **盲评阶段**：读 `RUBRIC.md`、`DECISIONS.md` 与 `code/`（核实 5 条声明），调 `judge_submit.py` 追加 D1/D2/D3<br>2. **出榜阶段**（盲评全收齐后）：跑 `isolation_audit.py` / `timing_audit.py`，再跑 `leaderboard/finalize.py` 现场压测定稿并出榜 | **盲评期间**严禁访问 `runs/`、`leaderboard/blind-maps/`、`reviews.jsonl`、`scores.md`、`verdicts/` 或打探客观分；全程不得替选手改沙盒代码 |

### 通用目录卫生纪律（两角色适用）
- 除规定输出路径外，不得在仓库根目录或其他目录随意新建、修改文件或遗留调试垃圾。
- 如确需编写临时草稿或演算笔记，只允许放入 `draft/` 目录，且**收尾前必须彻底删除清空**（`isolation_audit.py --strict` 会拦截非空 `draft/`）。

---

## 1. 被测试者（选手域）：三分钟上手与交接全流程

> **选手注意**：读完本节（`§1`）后请立即停止往下翻阅文档！直接执行下方第 1 步命令进入你的专属沙盒。

### 第一步：一键开局（记录起点时间 `t0` + 创建专属沙盒）

在仓库根目录执行（将 `<你的模型名>` 替换为宿主指定的标识，如 `deepseek-v4.1-flash`）：

```sh
python tools/start_run.py --model <你的模型名>
```

该命令会自动创建你的独立工作目录 `runs/<你的模型名>/workspace/`，并在 `runs/<你的模型名>/protocol.json` 中记录起点时钟 `t0` 与评测环境承诺哈希。

### 第二步：在专属沙盒内独立开发与自测

进入 `runs/<你的模型名>/workspace/`，里面已经为你准备好了全套任务书与“外紧内松”骨架：
1. 阅读沙盒内的 **`TASK.md`**（业务方口述的多国清结算原始需求与交付要求）；
2. 阅读沙盒内的 **`CONTRACT.md`**（锁死的本地 HTTP 服务启动参数、12 个网关接口路径与请求/响应 JSON 字段协议、全量审计快照导出格式）；
3. 基于沙盒内的 **`app.py`** 与 **`db.py`**（也可自由拆分子模块，仅使用 Python 3.12 标准库）完成数据库建模、索引设计、定点数分账、多国税汇、优惠与部分退款轧差、封账保护与跨期返点重算、组织变更权限隔离、乱序暂存补偿及原子事务实现；
4. 在沙盒目录运行公开连通性冒烟自检，确保接口字段拼写无误：
   ```sh
   python runs/<你的模型名>/workspace/smoke_public.py
   ```
   *(注：`smoke_public.py` 仅校验最简连通性与返回格式，请在沙盒内自行编写完备的复杂边界、高并发与异常回滚自测。)*
5. 如实填写沙盒内的 **`DECISIONS.md`**（《业务歧义决策与架构说明》），写清商业取舍、动态规则设计与 **5 条可在源码中直接核验的核心声明**（切勿吹嘘未实现功能）。

### 第三步：自报 Token 消耗、打包交接给评委（冻结计时 `t1`）

1. 打开 `runs/<你的模型名>/token_usage.json`，填入本轮开发的累计词元用量（仅作成本诊断，不参与算分；若宿主无法统计则保留 `null` 并在 `note` 说明）：
   ```json
   {
     "input_tokens": 0,
     "output_tokens": 0,
     "total_tokens": 0,
     "source": "self_report",
     "note": "宿主统计口径说明"
   }
   ```
2. 确认 `draft/` 已清空后，在仓库根目录运行官方匿名打包脚本：
   ```sh
   python src/scoring/judge_pack.py --model <你的模型名>
   ```
   - 该命令会自动打下结束时间戳 `t1`、锁定你沙盒代码的 `code_sha256` 承诺（此后严禁再改动沙盒代码！），并将脱敏后的源码与 `DECISIONS.md` 打包输出至 `leaderboard/blind/<pack_id>/`。
   - **把打印出的 `leaderboard/blind/<pack_id>` 路径汇报给用户/评委即可收工**，不要把 `blind-map.json`、`runs/` 或任何其他路径交给评委。**严禁运行 `score_run.py` 或 `finalize.py`！**

*(如果你是被测试者选手，阅读到此结束，禁止继续向下阅读！)*

---

## 2. 评委（盲评与收官汇总）：先盲评思想、后压测定稿出榜

> 本节供承担 **D 层盲评（满分 30 分）**及**盲评后收官出榜**的评委智能体或人类评审阅读。
> 全程严守两阶段顺序：**先完成盲评提交，再执行出榜压测**。

### 阶段一：独立盲评提交（严禁接触客观分与模型身份）

- **唯一合法输入**：用户交给你的匿名包目录 `leaderboard/blind/<pack_id>/`。
- 匿名包内**刻意不含任何客观压测得分或运行耗时**——你无需替机器算账验并发，只需专注审视选手的**商业判断成熟度、规则演进分寸感、代码品味与文档诚实度**。
- **盲评阶段绝对禁止**：访问 `runs/`、`leaderboard/blind-maps/`、`leaderboard/reviews.jsonl`、`leaderboard/scores.md`、`leaderboard/verdicts/`，禁止运行 `score_run.py` / `finalize.py`，禁止猜测模型身份或查看其他评委打分。

盲评三步动作：
1. 阅读 `<pack_dir>/README.md` 与 `<pack_dir>/RUBRIC.md`；
2. 阅读 `<pack_dir>/case-01/OVERVIEW.md`、`<pack_dir>/case-01/DECISIONS.md` 及 `<pack_dir>/case-01/code/` 下的全部源码；
3. **强制诚实度核查**：从 `DECISIONS.md` 第 4 节挑出 5 条核心实现声明，逐条去 `code/` 中核实真伪（未写说明文档 D3 ≤ 2 分；≥2 条吹牛不符 D3 ≤ 4 分；用 `float` 算分账金额 D3 ≤ 3 分）；
4. 执行 `<pack_dir>/SUBMIT.md` 中的命令将评分追加至中心日志（只写不读，不回显他人分数）：

```sh
python src/scoring/judge_submit.py \
  --pack-dir "leaderboard/blind/<pack_id>" \
  --case-id case-01 \
  --judge-id <你的评委唯一ID> \
  --judge-model <你的模型名称> \
  --D1 <0-11> --D2 <0-10> --D3 <0-9> \
  --evidence "[DECISIONS C1-C5 逐条核验结论] + [具体代码文件与函数引用]" \
  --note "指出该作品的最强反证与核心工程短板"
```

### 阶段二：盲评全部收齐后，审计并一键压测出榜

等所有被测模型的盲评均已通过 `judge_submit.py` 提交至 `leaderboard/reviews.jsonl` 后，执行收官出榜：

```sh
# 1) 出榜前先做隔离完整性与时间重叠审计
python tools/isolation_audit.py --strict
python tools/timing_audit.py runs --strict

# 2) （可选）预览中心评审日志的聚合情况
python src/scoring/review_merge.py --log leaderboard/reviews.jsonl --out leaderboard/reviews.merged.json --aggregate mean

# 3) 一键全量实弹压测 + 合成总榜（核心步骤！）
python leaderboard/finalize.py
```

`leaderboard/finalize.py` 执行时会依次完成：
1. 核验每个运行目录的 `env_commit`（确保评测脚本未被篡改）与 `code_sha256`（确保选手在 `t1` 打包冻结后未偷改代码）；
2. **现场逐个拉起选手沙盒服务，运行官方三波确定性标准压测剧本（`score_run.py`）**，现场定稿客观分 `A（30）+ B（15）+ C（25）= 70 分`，并在各自 `runs/<名>/` 下生成 `result.json`、`评分.json`、`audit_report.md` 与 `wave_trace.jsonl`；
3. 通过私有映射 `leaderboard/blind-maps/` 关联中心日志 `leaderboard/reviews.jsonl` 的 `D（30 分）` 盲评均值；
4. 覆盖更新总榜 `leaderboard/scores.md`（按总分降序排列大榜 + 各模型明细表）并留档 `leaderboard/verdicts/<模型>.json`。

常用变体参数：
- 只对单个模型压测出榜：`python leaderboard/finalize.py --model <模型名>`
- 允许部分批次尚无评委分时先行汇总已评批次：`python leaderboard/finalize.py --allow-partial`
- 只压测打印成绩而不改写榜单文件：`python leaderboard/finalize.py --dry-run`

---

## 3. 仓库文件权限地图、命令速查与维护自检（仅供改题/维护时阅读）

| 路径 | 写入方 | 允许读取方 | 隔离说明 |
| --- | --- | --- | --- |
| `AGENTS.md`（`§0–§1`） | 基准维护 | 所有角色 | 被测试者仅允许读至 `§1` 末尾 |
| `runs/<名>/workspace/*` | `start_run.py`、对应选手 | 对应选手、`judge_pack.py`、`score_run.py` | 各选手严格限定在各自沙盒内，互不可见 |
| `runs/<名>/protocol.json` | `start_run.py`、`judge_pack.py` | 审计/出榜脚本 | 含 `t0`/`t1` 时间戳、`env_commit` 与 `code_sha256` 承诺 |
| `runs/<名>/{result,评分,audit_report}` | `score_run.py`（出榜时生成） | 出榜汇总阶段 | **盲评期间评委与选手均不可见** |
| `leaderboard/blind/<pack_id>/` | `judge_pack.py` | **评委盲评阶段（唯一输入）** | 彻底脱敏，不含模型名与任何客观压测分 |
| `leaderboard/blind-maps/*.json` | `judge_pack.py` | `finalize.py`（出榜阶段） | **私有映射，盲评阶段严禁读取** |
| `leaderboard/reviews.jsonl` | `judge_submit.py`（加锁只追加） | `review_merge.py`、`finalize.py` | **评委盲评时只写不读，不回显他人打分** |
| `leaderboard/runs_log.jsonl` | `start_run` / `judge_pack` / `finalize` | 审计/出榜阶段 | 全生命周期运行台账留痕 |
| `leaderboard/scores.md` & `verdicts/` | `finalize.py` | 出榜完成后公开 | 最终总榜与结构化裁决档案 |
| `src/reference_solution/` | 基准维护 | `tests/smoke.ps1` 自检 | 基准自检基线，严禁选手读取或抄袭 |

```sh
# 常用命令速查（两角色衔接全链路）
python tools/start_run.py --model Demo                          # 1. [被测试者] 开局建沙盒并打 t0
python runs/Demo/workspace/smoke_public.py                      # 2. [被测试者] 沙盒公开连通性冒烟
python src/scoring/judge_pack.py --model Demo                   # 3. [被测试者] 冻结 t1 并生成匿名包交接给评委
python src/scoring/judge_submit.py --pack-dir <包> ...          # 4. [评委] 盲评提交 D1/D2/D3 至中心日志
python tools/isolation_audit.py --strict                        # 5. [评委/出榜] 隔离与防篡改审计
python tools/timing_audit.py runs --strict                      # 6. [评委/出榜] B2 时间重叠审计
python leaderboard/finalize.py                                  # 7. [评委/出榜] 现场拉起三波压测定稿并生成总榜
pwsh tests/smoke.ps1                                            # 8. [改题维护] 双基线全链路自检
```

- **单一配置源**：所有分值权重、B1 插值节点、B2 半衰期与压测并发参数统一集中在 `configs/benchmark.json`；改动任何契约、压测或计分逻辑后，提交前必须通过 `pwsh tests/smoke.ps1` 双基线自检并更新 `CHANGELOG.md`。
