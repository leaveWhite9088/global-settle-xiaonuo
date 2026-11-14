# runs/ — 选手运行记录与专属沙盒目录

本目录存放各被测模型的运行沙盒与评测过程记录（已配置 `.gitignore` 不入版本库，仅保留本说明）：

- `runs/<模型名>/protocol.json`：由 `tools/start_run.py` 创建、`judge_pack.py` 冻结更新，记录起点时间 `t0`、结束时间 `t1`、环境承诺哈希 `env_commit` 与代码冻结哈希 `code_sha256`。
- `runs/<模型名>/token_usage.json`：选手收工前自报的词元消耗诊断记录。
- `runs/<模型名>/workspace/`：分配给该选手的唯一隔离 Python 沙盒工作区。
- `runs/<模型名>/{result.json, 评分.json, audit_report.md, wave_trace.jsonl}`：在评委盲评全部完成后，由 `finalize.py` 调用 `score_run.py` 现场执行三波压测生成的客观分明细与逐请求轨迹审计报告。

> **隔离纪律**：被测模型只允许读写自己名下的 `runs/<自己的模型名>/workspace/` 与 `token_usage.json`；独立评委严禁访问整个 `runs/` 目录。
