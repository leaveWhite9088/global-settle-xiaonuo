# leaderboard/ — 排行榜、运行台账与盲评中心目录

本目录承载全流程的匿名盲评交接、运行记录追踪与最终榜单合成：

| 路径 | 角色可见性 | 说明 |
| --- | --- | --- |
| `scores.md` | 汇总后公开 | 由 `finalize.py` 自动合成的 `xiaonuo-v2.0` 大榜与各模型压测/盲评明细表 |
| `verdicts/<模型>.json` | 汇总后公开 | 每个规范模型 ID 的完整结构化裁决留档（均值、极差半宽、批次明细） |
| `blind/<pack_id>/` | **评委盲评阶段唯一输入** | 由 `judge_pack.py` 生成的脱敏纯思想匿名包（含 `EVOLUTION.md`，绝不含模型名与客观分） |
| `blind-maps/*.json` | **仅出榜阶段读取** | 匿名包 `pack_id`/`case_id` 到真实模型与运行目录的私有映射（盲评阶段严禁读取） |
| `reviews.jsonl` | **评委盲评只写不读** | 由 `judge_submit.py` 加锁原子追加的中心评审日志 |
| `runs_log.jsonl` | 仅出榜与审计阶段可见 | 记录每次 `start`、`advance_round`、`pack`、`finalize` 生命周期事件的运行台账 |
| `finalize.py` | 盲评全部完成后执行 | 一键挂载三轮快照压测定稿客观分并合成总榜的快捷入口 |
| `归档v1.0/` | 历史存档 | `xiaonuo-v1.0`（单轮 12 接口基线）的 5 模型历史成绩单与裁决档案 |
