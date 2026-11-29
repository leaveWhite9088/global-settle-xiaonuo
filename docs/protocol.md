# 赛制协议与信任域规范 · global-settle-xiaonuo v2.0

> 本文档面向**评委、出榜汇总方与基准维护人员**，完整定义同仓两角色闭环工作流、三轮自助演进快照协议、去剧透网关契约与四大会计工程铁律。被测模型选手仅允许阅读 `AGENTS.md §0–§1` 与其专属沙盒内已解锁的 `TASK*.md` / `CONTRACT*.md`。

---

## 1. 两个信任域与三轮演进流转

评测在同一仓库中由**被测试者**与**评委**两个角色直接衔接，按严格时序推进：

1. **被测试者开局（`tools/start_run.py`）**：
   - 记录起点时间 `t0`，计算核心评测脚本与阶段题库的联合哈希 `env_commit` 写入 `runs/<名>/protocol.json`（`schema_version: 2`, `current_round: 1`）；
   - 将第 1 轮模板 `src/sandbox_template/`（12 个接口）释放到 `runs/<名>/workspace/`，并在 `leaderboard/runs_log.jsonl` 登记开局事件。
2. **被测试者两轮自助进阶（`tools/next_round.py`）**：
   - 选手在完成第 1 轮（12 接口）后运行 `tools/next_round.py --model <名>`：工具先执行当前轮次 `smoke_public.py` 门禁自检（若确需软绕过须显式传 `--force-advance` 并留痕），随后将当前干净源码归档至 `runs/<名>/snapshots/round1/` 并计算 SHA-256 写入 `protocol.json → round_snapshots`，最后将 `src/stages/round2/` 解锁进沙盒；
   - 完成第 2 轮（累计 28 接口）后再次运行 `tools/next_round.py --model <名>`，同理归档 `snapshots/round2/` 并解锁 `src/stages/round3/`（累计 38 接口）。
3. **被测试者收官打包交接（`src/scoring/judge_pack.py`）**：
   - 完成全部 3 轮开发、填写 `DECISIONS.md` 与 `token_usage.json` 后，运行 `judge_pack.py` 冻结结束时钟 `t1`（`end_iso`），归档 `snapshots/round3/` 并锁定终局 `code_sha256`；
   - 自动抹除模型名、运行目录名与本机路径特征，对比三轮快照自动生成模块演进体积表 `EVOLUTION.md`，输出纯思想匿名包 `leaderboard/blind/<pack_id>/` 与私有映射 `leaderboard/blind-maps/<规范模型ID>.<pack_id>.blind-map.json`。
   - **铁律**：打包阶段绝不运行官方压测，盲评包内绝不含任何客观分、耗时或测试结果。
4. **评委独立盲评、防重拦截与无泄密查缺（`src/scoring/judge_submit.py`）**：
   - 评委仅接触 `leaderboard/blind/<pack_id>/`；
   - 按防通胀锚定标尺围绕 D1（商业判断 11）、D2（三轮演进架构 10）、D3（代码品味与诚实度 9）独立打分，逐条核验 `DECISIONS.md` 的 5 条声明与源码一致性，将评分原子追加至 `leaderboard/reviews.jsonl`（只写不读）；
   - **默认一案一评防重**：按 `(pack_id, case_id, judge_id)` 作为唯一键，默认拒绝同一评委对已评案例的重复提交（返回退出码 `2`）。若需降低主观评分波动，应引入其他模型家族的新评委独立盲评取均值，而非同评委自评多遍；
   - **无泄密查缺补交**：调度侧在遇到评委异常中断或超时需补交时，先执行 `judge_submit.py --pack-dir <包> --judge-id <ID> --check-missing` 获取该评委已提交与待提交的案例清单（严禁输出任何分数、评语或其他评委信息），再仅对缺失案例派发；
   - **维护侧人工显式纠错通道**：评审日志坚持只追加、不改写历史行；仅当人工确认存在硬事实漏判或锚点修订时，维护侧可同时传入 `--allow-overwrite` 与非空 `--reason "<更正原因>"` 追加一条附带 `supersedes_review_id` 与 `overwrite_reason` 审计链的更正记录（仅开覆盖开关未写原因必须拒绝），该开关不向普通评委指引暴露。
5. **评委收官核验、客观分双指纹缓存与实时合成出榜（`leaderboard/finalize.py`）**：
   - 盲评全部收齐或后续更新后，先运行 `isolation_audit.py --strict` 与 `timing_audit.py runs --strict`，再执行 `leaderboard/finalize.py`；
   - 客观分与盲评分分离存储、独立核验：逐个校验三轮 `round_snapshots` SHA-256、终局 `code_sha256` 与题目契约 `task_commit`（严禁选手阶段预生成或篡改官方得分）；
   - **双指纹客观分防篡改缓存（`leaderboard/objective-cache/`）**：比对当前评分配置/评分脚本整体指纹 `scoring_sha256` 与该局冻结交付物快照指纹 `deliverable_sha256` 及 `objective_digest`；两项指纹均未变动时直接复用已定稿客观分 `A + B + C = 70` 分，仅对新增或发生变动的局拉起 `score_run.py` 重跑（保留 `--force-rescore` 开关供强制全量重算）；
   - **盲评零缓存实时生效**：每次执行均实时重新读取 `leaderboard/reviews.jsonl` 最新评委打分合成 `D = 30` 分，同一模型存在多局运行记录时保留每局详细明细并按多局算术平均数重排更新 `leaderboard/scores.md` 与 `leaderboard/verdicts/<模型>.json`。

---

## 2. 去剧透网关通信外壳概览（38 个业务接口 + 2 个管理接口）

详见 `src/sandbox_template/CONTRACT.md`、`src/stages/round2/CONTRACT_ROUND2.md` 与 `src/stages/round3/CONTRACT_ROUND3.md`：
- **设计原则**：契约文件仅锁死 HTTP 方法、路径、请求头、JSON 键名与状态码枚举，**绝不剧透税基剥离、预算分摊、累进回补、承债过户或五方配平等内部业务算法**。
- **Round 1（`#01`–`#12`）**：组织树注册与查询、骑手档案、国家结算规则发布与查询、门店营业状态管理、正向建单/取消/完单、T+N 在途担保款释放、账户余额查询、订单分账明细解释。
- **Round 2（`#13`–`#28`）**：三方共担营销预算池与领券查询、门店/商家专属费率协议覆盖、月度超额累进分段结算回补、多次售后部分退款、争议开启/仲裁/查询、增值服务扣费、欠款主动追偿（`clawback`）、组织分录查询、骑手账单、商家税票预览。
- **Round 3（`#29`–`#38`）**：外汇牌价录入与含点差折算报价、双模式门店并购过户、多主体跨币种提现申请与查询、银行水单批量含费核销与无单号子集凑单、银行退汇重入账、账期封存锁定、跨期追溯规则重算、总部全量双时间线审计快照导出。
- **故障注入约定**：通过 `db.py` 钩子识别请求头 `X-Fault-After-Writes: <N>`，在第 `N` 次写语句执行后立即抛出模拟 I/O 中断，严格检验多表事务原子回滚。

---

## 3. 四大会计与工程铁律

1. **五方总账分毫守恒与退尽归零铁律**：任意订单及任意总账分录中，`merchant_delta + platform_delta + agent_delta + rider_delta + tax_delta` 必须精确等于 `customer_cash_delta`（十进制字符串定点数，严匹配币种精度位，零浮点伪影）；经单次或多次不整除部分退款累计退满 100% 后，五方净额严格归零。
2. **历史封账不可变与双时间线回溯铁律**：账期一经 `/periods/close` 封存，其历史分录永久只读不可篡改；后续跨月退款、承债过户后老单调账与回溯规则重算必须自动路由至开放账期生成差额调整分录，且任意查询携带 `?as_of=<ISO>` 时必须精确还原该知晓时点的历史账面。
3. **多资金池并发零超扣与全逆序幂等铁律**：营销活动预算池、账户可用余额池与争议冻结池在高并发交叉争抢下严禁超支或扣穿成负可用余额；三阶段逆序到达事件（如先退单→再完单→最后建单；先到银行水单→后提现）必须暂存并在前置事件补齐后自动收敛至正序一致状态，异构篡改载荷须返回 `409`。
4. **在线平滑升级零丢数与事务原子回滚铁律**：Round 2 / Round 3 启动挂载前序轮次 SQLite 数据库时严禁删表丢数，老订单必须无缝支持新轮次退款/争议/过户；任何跨表写链路中途抛错必须 100% 原子回滚至请求前状态且支持干净重试。
