# 赛制协议与信任域规范 · global-settle-xiaonuo v1.0

> 本文档面向**评委、出榜汇总方与基准维护人员**，完整定义同仓闭环工作流、两角色隔离边界、网关契约与四大会计铁律。被测模型选手仅允许阅读 `AGENTS.md §0–§1` 与其专属沙盒内的 `TASK.md` / `CONTRACT.md`。

---

## 1. 两个信任域与同仓衔接流转

评测在同一仓库中由**被测试者**与**评委**两个角色直接衔接，按严格时序推进：

1. **被测试者开局（`tools/start_run.py`）**：
   - 记录起点时间 `t0`（支持外部 `--t0` 或进程当前时间），计算核心评测脚本的联合哈希 `env_commit` 写入 `runs/<名>/protocol.json`；
   - 将 `src/sandbox_template/` 复制释放到 `runs/<名>/workspace/`，并在 `leaderboard/runs_log.jsonl` 登记开局事件。
2. **被测试者开发与打包交接（`src/scoring/judge_pack.py`）**：
   - 选手仅在 `runs/<名>/workspace/` 内完成 Python 服务开发、通过公开连通性冒烟 `smoke_public.py`、填写 `DECISIONS.md` 与 `token_usage.json`；
   - 运行 `judge_pack.py` 冻结结束时钟 `t1`（`end_iso`），锁定此时沙盒全部源码与文档的 `code_sha256` 哈希（防止冻结计时后继续偷改代码刷 B2 时间分）；
   - 自动抹除模型名、运行目录名、本机路径特征，生成纯思想匿名包 `leaderboard/blind/<pack_id>/` 与私有映射 `leaderboard/blind-maps/<规范模型ID>.<pack_id>.blind-map.json`，随后将匿名包路径交接给评委。
   - **铁律**：此阶段绝不运行三波压测，盲评包内绝不含客观分、耗时或测试结果。
3. **评委独立盲评（`src/scoring/judge_submit.py`）**：
   - 评委仅接触 `leaderboard/blind/<pack_id>/`；
   - 围绕 D1（商业判断 11）、D2（规则演进 10）、D3（代码品味与文档诚实度 9）独立打分，逐条核验 `DECISIONS.md` 的 5 条核心声明与源码一致性，将评分原子追加至 `leaderboard/reviews.jsonl`（不回显他人分数）。
4. **评委收官压测与出榜（`leaderboard/finalize.py`）**：
   - 盲评全部提交完毕后，运行隔离与时间审计并执行 `leaderboard/finalize.py`；
   - 校验 `env_commit` 与 `code_sha256` 完整性；
   - 现场逐个拉起选手沙盒进程，执行三波确定性标准压测（`score_run.py`）算出定稿客观分 `A + B + C = 70`；
   - 聚合中心日志 `D = 30`，生成 `leaderboard/scores.md` 与 `leaderboard/verdicts/<模型>.json`，并执行时间重叠审计。

---

## 2. 网关通信外壳协议概览

详见沙盒模板 `src/sandbox_template/CONTRACT.md`：
- **启动约定**：`python app.py --host 127.0.0.1 --port <PORT> --db <DB_PATH>`，仅依赖 Python 3.12 标准库，持久化落盘至 `<DB_PATH>`。
- **管理接口**：`GET /health`（含 `db_queries_total` 计数）、`POST /admin/reset`。
- **配置与组织接口**：`POST /api/v1/orgs/upsert`、`POST /api/v1/rules/publish`、`POST /api/v1/fx-rates/upsert`。
- **交易与对账接口**：`POST /api/v1/events/order`、`POST /api/v1/events/refund`、`POST /api/v1/disputes`、`POST /api/v1/withdrawals`、`POST /api/v1/reconciliation/bank-statements`。
- **账期与跨期重算接口**：`POST /api/v1/periods/close`、`POST /api/v1/rebates/recalculate`。
- **审计查询与快照导出接口**：`GET /api/v1/accounts/<id>/balance`、`GET /api/v1/orders/<id>/explain`、`GET /api/v1/orgs/<id>/ledger`、`GET /api/v1/audit/snapshot`（均支持 `?as_of=<ISO>` 历史知晓时点查询与 `X-Actor-Id` 上下级权限控制）。
- **故障注入约定**：支持请求头 `X-Fault-After-Writes: <N>` 与 `X-Fault-Inject: <STAGE>`，用于在事务中途验证数据库回滚原子性。

---

## 3. 四大会计与工程铁律

1. **分账守恒铁律**：任意订单与任意账本分录中，`merchant + platform + agent + rider + tax` 五方变动之和必须精确等于顾客实付现金变动（定点数十进制字符串，匹配币种小数位数，零二进制浮点误差）；订单经单次或多次部分退款累计退满 100% 后（含退骑手费场景），五方净额必须严格归零。
2. **历史不可变与差额追溯铁律**：一旦账期通过 `/periods/close` 封存，该账期原始分录禁止被篡改或删除；后续跨月退款、动态回溯改费率及年度返点重算必须向开放账期写入独立 `REFUND` / `ADJUSTMENT` 差额分录，且传入历史 `as_of` 时点必须精确还原当时的账面认知。
3. **并发安全与乱序幂等铁律**：跨渠道重复推送、逆向事件（部分退款、全额取消、银行打款回单）早于正向事件到达时不得报错或算重算漏，事件齐备后最终账目必须与正序执行一致；高并发提现争抢下 `available_balance` 绝不允许出现负数。
4. **事务原子干净铁律**：多步分账、批量银行流水对账或跨期返点重算中途发生异常中断时，数据库必须完整回滚至请求前状态，不留半截脏账，且去除异常后重试可正常恢复入账。
