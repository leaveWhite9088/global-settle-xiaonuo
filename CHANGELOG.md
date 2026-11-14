# CHANGELOG

## xiaonuo-v1.0 (2026-11-14)

- 初始发布《多国清结算 · 后端业务开发基准》（`global-settle-xiaonuo`）。
- 完整保留多国外卖平台与商家清结算的口语化模糊业务需求，构建 Python 标准库“外紧内松”半契约沙盒（`src/sandbox_template/`），固化 12 个核心交易、规则演进、组织权限与审计快照导出接口。
- 实现三波确定性标准压测剧本（`src/scoring/workload.py`），结合明确场景精确数值断言与四大会计铁律（分账守恒、封账不可变与 `as_of` 回溯、并发零超扣与乱序收敛、中途故障原子回滚）。
- 对齐 `A30 + B15 + C25 + D30` 连续线性插值计分与 B 层受 A 层平滑封顶机制（`configs/benchmark.json`、`src/scoring/metrics.py`）。
- 落地全流程同仓三角色隔离闭环：`start_run.py`（开局打点与环境哈希承诺）→ `judge_pack.py`（冻结 `t1`、锁定代码哈希、生成零客观分泄露的纯思想脱敏盲评包）→ `judge_submit.py`（追加式中心评审日志）→ `finalize.py`（现场统一拉起压测定稿客观分并合成总榜），配套 `timing_audit.py`、`isolation_audit.py` 与双基线全链路自检 `tests/smoke.ps1`。
