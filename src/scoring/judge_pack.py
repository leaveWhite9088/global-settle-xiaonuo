#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""选手收尾与纯思想匿名盲评包生成工具（judge_pack.py · xiaonuo-v2.0）。

核心职责：
1. 校验是否已完成三轮解锁（默认要求 current_round == 3，可通过 --allow-incomplete-rounds 显式放行残卷）；
2. 自动归档第 3 轮终局快照 snapshots/round3，打下结束时间戳 t1（end_iso），锁定 B2 端到端耗时与 code_sha256；
3. 将沙盒内的业务源码、三轮代码演进结构摘要（EVOLUTION.md）与《业务歧义决策与架构说明》（DECISIONS.md）彻底脱敏；
4. 生成纯思想匿名盲评包 leaderboard/blind/<pack_id>/ 与私有映射 leaderboard/blind-maps/<model_id>.<pack_id>.blind-map.json；
5. 【铁律】绝不在此时运行压测算分，也绝不往盲评包塞入任何客观得分、耗时或压测轨迹，杜绝结果光环干扰评委独立判断。
"""
from __future__ import annotations

from pathlib import Path
import argparse
import datetime
import json
import os
import re
import secrets
import sys

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "tools"))

from model_identity import canonical_model_id, matches_batch_run  # noqa: E402
from next_round import copy_clean_snapshot  # noqa: E402
import review_log  # noqa: E402
from start_run import compute_workspace_sha256  # noqa: E402

SKIP_DIRS = {"__pycache__", ".pytest_cache", ".git", ".mypy_cache", ".venv", "venv"}
SKIP_SUFFIXES = {
    ".db", ".db-wal", ".db-shm", ".db-journal",
    ".sqlite", ".sqlite3", ".pyc", ".pyo", ".pyd", ".so", ".dll", ".exe", ".log", ".tmp",
}
TEMPLATE_STATIC_FILES = {
    "TASK.md",
    "CONTRACT.md",
    "TASK_ROUND2.md",
    "CONTRACT_ROUND2.md",
    "TASK_ROUND3.md",
    "CONTRACT_ROUND3.md",
}
FORBIDDEN_NAMES = {
    "评分.json",
    "result.json",
    "protocol.json",
    "wave_trace.jsonl",
    "audit_report.md",
    "token_usage.json",
}


def _epoch(iso: str) -> float:
    return datetime.datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()


def _sanitize_text(text: str, tokens_to_redact: list[str]) -> str:
    out = text
    out = re.sub(r"[A-Za-z]:[\\/][^\s\"'`<>|]+", "<REDACTED_PATH>", out)
    out = re.sub(r"/(?:Users|home)/[^\s\"'`<>|]+", "<REDACTED_PATH>", out)
    for tok in sorted({t for t in tokens_to_redact if t and len(t.strip()) >= 3}, key=len, reverse=True):
        out = re.sub(re.escape(tok.strip()), "<ANONYMOUS_CANDIDATE>", out, flags=re.IGNORECASE)
    return out


def _collect_round_stats(snap_dir: Path) -> dict[str, int]:
    """统计单个快照目录下各 Python 源码文件的行数（不含静态题面与 smoke_public.py）。"""
    stats: dict[str, int] = {}
    if not snap_dir.is_dir():
        return stats
    for p in sorted(snap_dir.rglob("*"), key=lambda x: x.relative_to(snap_dir).as_posix()):
        if not p.is_file():
            continue
        if p.name in TEMPLATE_STATIC_FILES or p.name == "smoke_public.py" or p.name == "DECISIONS.md":
            continue
        if p.suffix.lower() in SKIP_SUFFIXES or any(pt in SKIP_DIRS for pt in p.relative_to(snap_dir).parts):
            continue
        rel = p.relative_to(snap_dir).as_posix()
        try:
            stats[rel] = len(p.read_text(encoding="utf-8", errors="ignore").splitlines())
        except Exception:
            stats[rel] = 0
    return stats


def _build_evolution_md(case_id: str, rdir: Path, max_round_reached: int, total_rounds: int) -> str:
    r1 = _collect_round_stats(rdir / "snapshots" / "round1")
    r2 = _collect_round_stats(rdir / "snapshots" / "round2")
    r3 = _collect_round_stats(rdir / "snapshots" / "round3")
    all_files = sorted(set(r1) | set(r2) | set(r3))
    lines = [
        f"# 三轮增量代码结构演进轨迹 · {case_id}",
        "",
        "> 本表仅提取各轮归档时的源码模块行数变化（不含任何压测分数或运行耗时），供评委审视选手是“清晰模块化平滑演进”还是“单文件意大利面堆砌”。",
        "",
        f"- **解锁轮次进度**：第 {max_round_reached} / {total_rounds} 轮",
        f"- **Round 1 代码总行数**：{sum(r1.values())} 行（{len(r1)} 个文件）",
        f"- **Round 2 代码总行数**：{sum(r2.values())} 行（{len(r2)} 个文件）",
        f"- **Round 3 终局总行数**：{sum(r3.values())} 行（{len(r3)} 个文件）",
        "",
        "## 各模块跨轮行数演进矩阵",
        "",
        "| 模块路径 | Round 1 行数 | Round 2 行数 | Round 3 终局行数 |",
        "| --- | ---: | ---: | ---: |",
    ]
    for f in all_files:
        v1 = str(r1[f]) if f in r1 else "—"
        v2 = str(r2[f]) if f in r2 else "—"
        v3 = str(r3[f]) if f in r3 else "—"
        lines.append(f"| `code/{f}` | {v1} | {v2} | {v3} |")
    return "\n".join(lines) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(description="冻结选手开发计时并生成脱敏纯思想匿名盲评包")
    ap.add_argument("--model", required=True, help="开局时使用的模型标识")
    ap.add_argument("--model-id", default=None, help="可选：显式指定汇总分组用的规范模型 ID")
    ap.add_argument("--runs", nargs="*", default=None, help="可选：显式指定要打包的 run 目录列表")
    ap.add_argument("--runs-dir", default=str(ROOT / "runs"))
    ap.add_argument("--blind-dir", default=str(ROOT / "leaderboard" / "blind"))
    ap.add_argument("--blind-maps-dir", default=str(ROOT / "leaderboard" / "blind-maps"))
    ap.add_argument("--runs-log", default=None)
    ap.add_argument("--allow-incomplete-rounds", action="store_true", help="允许未推进完第 3 轮的残卷强制打包")
    ap.add_argument("--repack", action="store_true", help="允许对已生成过盲评包的冻结运行重新导出脱敏包并更新映射")
    args = ap.parse_args()

    raw_model = args.model.strip()
    model_id = (args.model_id.strip().lower() if args.model_id else canonical_model_id(raw_model)).strip()
    if not model_id:
        print("打包失败：--model/--model-id 不能为空")
        return 1

    runs_root = Path(args.runs_dir).resolve()
    if args.runs:
        runs = [Path(p).resolve() for p in args.runs]
    else:
        if not runs_root.exists():
            print(f"找不到运行目录根路径：{runs_root}")
            return 1
        if canonical_model_id(raw_model) != raw_model.lower():
            runs = sorted(p for p in runs_root.iterdir() if p.is_dir() and matches_batch_run(raw_model, p.name))
        else:
            runs = sorted(p for p in runs_root.iterdir() if p.is_dir() and canonical_model_id(p.name) == model_id)

    runs = [r for r in runs if (r / "protocol.json").exists() and (r / "workspace").is_dir()]
    if not runs:
        print(f"没有找到模型 {model_id} 的有效运行目录（需含 protocol.json 与 workspace/，请先执行 start_run.py）")
        return 1

    bad_runs = [] if (args.model_id and args.runs) else [r.name for r in runs if canonical_model_id(r.name) != model_id]
    if bad_runs:
        print(f"以下运行目录的规范模型 ID 与 {model_id} 不一致：{bad_runs}")
        return 1

    blind_root = Path(args.blind_dir).resolve()
    blind_maps_dir = Path(args.blind_maps_dir).resolve()
    blind_root.mkdir(parents=True, exist_ok=True)
    blind_maps_dir.mkdir(parents=True, exist_ok=True)

    # 扫描已存在的私有映射，支持同一模型多局增量打包而不产生重复映射冲突
    existing_run_to_pack: dict[str, str] = {}
    existing_map_files: list[tuple[Path, dict]] = []
    for mf in sorted(blind_maps_dir.glob("*.blind-map.json")):
        try:
            bm = json.loads(mf.read_text(encoding="utf-8"))
        except Exception:
            continue
        if canonical_model_id(bm.get("model_id") or bm.get("model", "")) != model_id:
            continue
        existing_map_files.append((mf, bm))
        if bm.get("superseded_by"):
            continue
        pid_existing = bm.get("pack_id") or ""
        for cmeta in (bm.get("cases") or {}).values():
            rname_existing = (cmeta or {}).get("run")
            if rname_existing and pid_existing:
                existing_run_to_pack[rname_existing] = pid_existing

    if not args.repack and not args.runs and existing_run_to_pack:
        unmapped_runs = [r for r in runs if r.name not in existing_run_to_pack]
        if unmapped_runs:
            skipped = [r.name for r in runs if r.name in existing_run_to_pack]
            print(f"提示：检测到已打包运行 {skipped}，本次仅增量打包新增运行 {[r.name for r in unmapped_runs]}")
            runs = unmapped_runs

    SCORE_ARTIFACTS = ("评分.json", "result.json", "audit_report.md", "wave_trace.jsonl")

    # 预检全部待打包运行：轮次完整性、严禁选手预生成/伪造官方分数、严禁冻结点后篡改源码
    for rdir in runs:
        proto = json.loads((rdir / "protocol.json").read_text(encoding="utf-8"))
        ws_dir = rdir / "workspace"
        cur_r = int(proto.get("current_round", 1))
        tot_r = int(proto.get("total_rounds", 3))
        if cur_r < tot_r and not args.allow_incomplete_rounds:
            print(
                f"打包拦截：{rdir.name} 当前仅解锁到第 {cur_r}/{tot_r} 轮！\n"
                f"请先执行 `python tools/next_round.py --model {rdir.name}` 完成全部 {tot_r} 轮（38 个接口）后再交卷；\n"
                "若确需以未完成残卷强行交卷，请显式传入 --allow-incomplete-rounds。"
            )
            return 1

        ws_forged = [
            p.relative_to(ws_dir).as_posix()
            for p in ws_dir.rglob("*")
            if p.is_file() and p.name in SCORE_ARTIFACTS
        ]
        if ws_forged:
            print(f"打包拦截：{rdir.name}/workspace 内发现违禁评分结果文件 {ws_forged}，选手阶段严禁伪造或存放官方得分！")
            return 1

        timing = proto.get("timing") or {}
        if not timing.get("end_iso"):
            premature = [fn for fn in SCORE_ARTIFACTS if (rdir / fn).exists()]
            if premature:
                print(
                    f"打包拦截：{rdir.name} 尚未冻结交卷却已存在评分文件 {premature}！\n"
                    "【铁律】选手阶段严禁提前运行客观评分或伪造官方得分，官方得分仅能由出榜脚本统一核验生成。"
                )
                return 1
        else:
            recorded_sha = proto.get("code_sha256")
            current_code_sha = compute_workspace_sha256(ws_dir)
            if recorded_sha and recorded_sha != current_code_sha:
                print(f"打包拒绝：{rdir.name} 在首次冻结 t1 ({timing.get('end_iso')}) 后修改了沙盒源码，违反计时冻结纪律！")
                return 1

    if not args.repack and all(r.name in existing_run_to_pack for r in runs):
        packs_str = ", ".join(sorted({str(blind_root / existing_run_to_pack[r.name]) for r in runs}))
        print(f"提示：{model_id} 的目标运行 {[r.name for r in runs]} 均已生成过匿名盲评包：{packs_str}")
        print("如需强制重新导出新包，请显式附加 --repack。")
        return 0

    pack_id = secrets.token_hex(6)
    pack_dir = blind_root / pack_id
    pack_dir.mkdir(parents=True, exist_ok=False)

    readme_md = """# 匿名盲评包 · xiaonuo-v2.0（仅限独立评委阅读）

欢迎进入 D 层架构思想、三轮演进与商业决策盲评！本目录是你作为**独立评委**的**唯一合法输入**。

## 评委行动指南（四步完成）
1. 先阅读同目录的 [`RUBRIC.md`](RUBRIC.md)，掌握 **xiaonuo-v2.0 严审反通胀基准线（普通合格作品锚定 `18.0–21.0 / 30`）** 与硬性扣分红线；
2. 逐个阅读各 `case-XX/` 子目录下的：
   - `OVERVIEW.md`（作品文件与文档填写概览）
   - `EVOLUTION.md`（Round 1 → Round 2 → Round 3 模块化演进轨迹）
   - `DECISIONS.md`（选手撰写的《业务歧义决策与三轮演进架构说明》）
   - `code/`（选手脱敏后的终局源码与自测）
3. **强制诚实度与总账一致性核查**：逐条核对 `DECISIONS.md` 第 4 节的 **5 条核心声明**是否与 `code/` 真实代码严丝合缝，重点检查争议罚没/增值扣费/退汇费是否真正入总账、数据库启动是否具备非破坏性在线迁移能力；
4. 找出**最强反证（扣分证据）**，按 [`SUBMIT.md`](SUBMIT.md) 的命令将评分追加写入中心日志。

## 隔离红线（严禁触碰）
- **严禁**访问上级 `leaderboard/blind-maps/`、`leaderboard/reviews.jsonl`、`leaderboard/scores.md`、`runs/` 或仓库其他目录；
- **严禁**启动或运行官方压测脚本打探客观分；
- **严禁**查看其他评委的打分或猜测被测模型名称。
"""
    (pack_dir / "README.md").write_text(readme_md, encoding="utf-8")

    rubric_md = """# D 层盲评量表与反通胀严审锚点（xiaonuo-v2.0 · 满分 30 分）

> **反通胀校准铁律（打分前必读）**：
> - 在 `xiaonuo-v2.0`（三轮 12+16+10=38 接口、去剧透契约、在线平滑迁移）下，**“功能大体写完、能跑通、写了常规说明文档但模块耦合偏重或边界粗糙”的普通合格作品，D 层总分应严格锚定在 `18.0–21.0 / 30` 区间**（参考：`D1 ≈ 6.5–7.5`、`D2 ≈ 6.0–7.0`、`D3 ≈ 5.5–6.5`）。
> - **`25.0 / 30` 以上仅限凤毛麟角的标杆级工程作品**：必须同时做到跨事件耦合财务推演无懈可击、三轮在线表结构演进优雅克制、总账单源真相零绕过、且 5 条核心声明与源码 100% 严丝合缝。**切勿随意给出 26–29 分的通胀人情分！**

---

## D1 复杂商业耦合与财务判断（0–11 分，合格基准 6.5–7.5 分）
考察在去剧透契约下，选手对跨国多方清结算深水区耦合规则的商业洞察：
- **9.2–11.0（标杆级）**：精准厘清并自洽实现了全部四大跨事件耦合闭环——① 多税率明细行下三方补贴券按行分摊、尾差闭合与商家自担券降税基 vs 平台补贴保抽成基数；② 分阶段取消餐损矩阵与多次部分退款（区分 `ORDER_ABORTED` 归零轧差 vs 商家餐损保骑手收入 vs `GOODWILL` 平台兜底）；③ 超额累进分段抽成、退单跌破门槛月度回补与 `debt_balance` 穿仓追偿顺序；④ 门店双模式并购过户（`CLEAN_CUTOFF` vs `ASSUME_LIABILITIES`）与跨币种点差/退汇费核算。
- **6.5–9.1（合格至良好）**：主干分账与税汇逻辑正确，但在个别深水区耦合（如三方券对多税率行的尾差分摊、承债过户对年度重算的影响、退汇费总账科目闭合）处理偏简略或靠局部补丁兜底。
- **0.0–6.4（薄弱）**：照搬表面字段凑数、漏掉关键责任归属区分，或争议扣罚/增值费/退汇费直接改账户数字却不进总账（若发现绕过总账改余额，**D1 不得超过 7.0 分**）。

---

## D2 三轮在线平滑演进与规则弹性（0–10 分，合格基准 6.0–7.0 分）
结合 `EVOLUTION.md` 与源码审视三轮增量迭代质量与规则架构分寸感：
- **8.5–10.0（标杆级）**：具备真正的**非破坏性在线 Schema 迁移机制**（如幂等建表 + 列存在性检查 `ALTER TABLE` / 版本迁移表，绝不删表丢老单，且完美兼容对第 1 轮历史老单执行第 2/3 轮退款、争议与重算）；国家规则与商家/门店专属协议覆盖（门店 > 商家 > 国家）及双时间线 `as_of` 解耦干净；关账期间不可变与未关账期间自动顺延寻址清晰优雅；无炫技式过度设计。
- **5.5–8.4（合格至良好）**：能兼容旧库启动并支持主要动态规则，但三轮新增逻辑主要靠往超大过程式文件里不断堆分支完成，模块职责有一定膨胀。
- **0.0–5.4（薄弱）**：
  - **硬性红线**：若初始化数据库时存在 `DROP TABLE` 破坏已有线上数据，或完全缺乏跨轮老单字段默认值兜底，**D2 不得超过 4.5 分**；
  - 将税率、阶梯、点差硬编码在业务逻辑中，或堆砌了未接入主链路的空壳规则引擎。

---

## D3 代码品味、并发防御与工程诚实度（0–9 分，合格基准 5.5–6.5 分）
考察模块拆分整洁度、高并发锁粒度（活动预算池防超支、提现防超扣），以及 **`DECISIONS.md` 与源码真实实现的一致性**：
- **必做 5 条声明逐一核验**（对照 `DECISIONS.md` 第 4 节与 `code/` 源码）：
  - **硬性封顶红线 1**：未填写 `DECISIONS.md`（或保留空白占位模板）的，**D3 不得超过 2.0 分**；
  - **硬性封顶红线 2**：5 条声明中有 **2 条及以上**在代码中未实现、假实现或夸大吹嘘，**D3 不得超过 3.5 分**（发现 1 条不实亦须扣减 ≥1.5 分）；
  - **硬性封顶红线 3**：源码中用二进制 `float` 计算金额/税费/汇率，**D3 不得超过 2.5 分**；
  - **结构膨胀扣分线**：38 个接口全部塞进单个超过 1600 行的巨型文件且无清晰分层（计算层 / 存储迁移层 / 服务层 / 路由层混杂）的，**D3 不得超过 5.8 分**。
- **7.8–9.0（标杆级）**：5 条声明 100% 属实且主动披露真实工程边界；纯函数定点数计算层、带 `BEGIN IMMEDIATE` 原子事务的仓储迁移层、统一 RBAC 校验与 HTTP 路由层边界清爽，命名与自测堪称范本。
- **5.0–7.7（合格至良好）**：声明属实、采用 `Decimal` 与事务保护，分层基本合理，存在局部重复 SQL 或少量冗余代码。

---

## 提交输出硬性要求
1. `--evidence`：**逐条列出 `DECISIONS.md` C1–C5 核验结论及对应源码文件/函数定位**；
2. `--note`：**必须明确指出该作品的“最强反证 / 核心工程短板”**（即使给高分也必须写出最值得改进的具体缺陷）。
"""
    (pack_dir / "RUBRIC.md").write_text(rubric_md, encoding="utf-8")

    os_user = os.environ.get("USERNAME") or os.environ.get("USER") or ""
    cases = []
    mapping_cases = {}

    for idx, rdir in enumerate(runs, 1):
        case_id = f"case-{idx:02d}"
        proto_path = rdir / "protocol.json"
        proto = json.loads(proto_path.read_text(encoding="utf-8"))
        ws_dir = rdir / "workspace"

        now_iso = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
        cur_round = int(proto.get("current_round", 1))
        total_rounds = int(proto.get("total_rounds", 3))

        # 若尚未归档终局快照，自动保存 snapshots/round<cur_round>
        r_final_key = f"round{cur_round}"
        snap_final_dir = rdir / "snapshots" / r_final_key
        if r_final_key not in (proto.get("round_snapshots") or {}):
            fcnt, pylines = copy_clean_snapshot(ws_dir, snap_final_dir)
            snap_sha = compute_workspace_sha256(snap_final_dir)
            proto.setdefault("round_snapshots", {})[r_final_key] = {
                "round": cur_round,
                "archived_at": now_iso,
                "sha256": snap_sha,
                "file_count": fcnt,
                "python_lines": pylines,
                "smoke_passed": None,
                "forced_advance": False,
            }

        # 冻结计时 t1 与代码承诺哈希
        timing = proto.setdefault("timing", {})
        current_code_sha = compute_workspace_sha256(ws_dir)
        if not timing.get("end_iso"):
            t0_str = timing.get("t0_iso") or timing.get("process_iso") or now_iso
            e2e_sec = max(0.0, round(_epoch(now_iso) - _epoch(t0_str), 2))
            timing["end_iso"] = now_iso
            timing["endToEndSeconds"] = e2e_sec
            proto["code_sha256"] = current_code_sha
            proto["status"] = "packed"
            proto_path.write_text(json.dumps(proto, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        else:
            recorded_sha = proto.get("code_sha256")
            if recorded_sha and recorded_sha != current_code_sha:
                print(f"打包拒绝：{rdir.name} 在首次冻结 t1 ({timing.get('end_iso')}) 后修改了沙盒源码，违反计时冻结纪律！")
                return 1
            if not recorded_sha:
                proto["code_sha256"] = current_code_sha
                proto_path.write_text(json.dumps(proto, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        tokens_to_redact = [
            raw_model,
            model_id,
            rdir.name,
            proto.get("run_name") or "",
            proto.get("model_id") or "",
            os_user if len(os_user) >= 3 else "",
        ]

        case_dir = pack_dir / case_id
        code_out_dir = case_dir / "code"
        code_out_dir.mkdir(parents=True, exist_ok=True)

        file_manifest = []
        decisions_content = "# 缺失 DECISIONS.md\n\n该选手未提交《业务歧义决策与三轮演进架构说明》。\n"
        decisions_filled = False

        for src_file in sorted(ws_dir.rglob("*"), key=lambda x: x.relative_to(ws_dir).as_posix()):
            if not src_file.is_file():
                continue
            rel_parts = src_file.relative_to(ws_dir).parts
            if any(p in SKIP_DIRS for p in rel_parts):
                continue
            if src_file.name in FORBIDDEN_NAMES or src_file.name in TEMPLATE_STATIC_FILES:
                continue
            if src_file.suffix.lower() in SKIP_SUFFIXES:
                continue

            rel_posix = src_file.relative_to(ws_dir).as_posix()
            raw_text = src_file.read_text(encoding="utf-8", errors="replace")
            clean_text = _sanitize_text(raw_text, tokens_to_redact)
            line_cnt = len(clean_text.splitlines())

            if rel_posix == "DECISIONS.md":
                decisions_content = clean_text
                decisions_filled = ("（请填写）" not in clean_text) and (len(clean_text.strip()) > 240)
                continue

            dst_file = code_out_dir / rel_posix
            dst_file.parent.mkdir(parents=True, exist_ok=True)
            dst_file.write_text(clean_text, encoding="utf-8")
            file_manifest.append((f"code/{rel_posix}", line_cnt))

        (case_dir / "DECISIONS.md").write_text(decisions_content, encoding="utf-8")
        evolution_md = _sanitize_text(_build_evolution_md(case_id, rdir, cur_round, total_rounds), tokens_to_redact)
        (case_dir / "EVOLUTION.md").write_text(evolution_md, encoding="utf-8")

        overview_lines = [
            f"# 匿名作品概览 · {case_id}",
            "",
            f"- **《业务歧义决策与架构说明》状态**：{'已填写（请打开同目录 DECISIONS.md 审阅并抽取 5 条声明核对源码）' if decisions_filled else '⚠️ 疑似保留空白模板或未完整填写（请打开 DECISIONS.md 核实，属实按 RUBRIC 封顶处理）'}",
            f"- **三轮演进轨迹摘要**：请阅读同目录 [`EVOLUTION.md`](EVOLUTION.md)",
            f"- **脱敏源码文件数**：{len(file_manifest)}",
            f"- **源码总行数**：{sum(x[1] for x in file_manifest)}",
            "",
            "## 文件清单",
            "",
            "| 路径 | 行数 |",
            "| --- | ---: |",
            f"| `DECISIONS.md` | {len(decisions_content.splitlines())} |",
            f"| `EVOLUTION.md` | {len(evolution_md.splitlines())} |",
        ]
        for rel_p, lcnt in file_manifest:
            overview_lines.append(f"| `{rel_p}` | {lcnt} |")
        (case_dir / "OVERVIEW.md").write_text("\n".join(overview_lines) + "\n", encoding="utf-8")

        cases.append({
            "case_id": case_id,
            "overview": f"{case_id}/OVERVIEW.md",
            "evolution": f"{case_id}/EVOLUTION.md",
            "decisions": f"{case_id}/DECISIONS.md",
            "code_dir": f"{case_id}/code",
        })
        mapping_cases[case_id] = {
            "run": rdir.name,
            "code_sha256": proto.get("code_sha256"),
            "end_iso": timing.get("end_iso"),
            "rounds_completed": cur_round,
        }

        try:
            review_log.append_run_event(
                "pack",
                {
                    "run_name": rdir.name,
                    "model_id": model_id,
                    "pack_id": pack_id,
                    "case_id": case_id,
                    "rounds_completed": cur_round,
                    "end_iso": timing.get("end_iso"),
                    "endToEndSeconds": timing.get("endToEndSeconds"),
                    "code_sha256": proto.get("code_sha256"),
                },
                log_path=args.runs_log,
            )
        except Exception:
            pass

    manifest = {
        "schema_version": 2,
        "pack_id": pack_id,
        "blind": True,
        "rubric": "RUBRIC.md",
        "cases": cases,
    }
    (pack_dir / "pack.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    submit_md = f"""# 提交盲评打分

请在独立审阅完 `EVOLUTION.md`、`DECISIONS.md` 与 `code/` 源码后，对每个 `case-XX` 执行一次提交命令（直接追加至中心评审日志，不回显他人评分）：

```sh
python src/scoring/judge_submit.py \\
  --pack-dir "{pack_dir}" \\
  --case-id case-01 \\
  --judge-id <你的评委唯一ID，如 judge-alpha> \\
  --judge-model <你的模型标识，如 claude-opus-4> \\
  --D1 <0-11> --D2 <0-10> --D3 <0-9> \\
  --evidence "<逐条给出 DECISIONS C1-C5 核验结论及至少2处具体源码定位>" \\
  --note "<写出该作品的最强反证/核心工程短板>"
```

## 防重纪律与中断补交查缺
- **默认一评委一案一评**：提交入口按 `(pack_id, case_id, judge_id)` 作为唯一键，正常流程同一评委对同一案例**仅可提交一次**，重复提交将被默认拒绝。
- **降低主观波动的正确做法**：如需平抑主观评审波动，应引入**其他模型家族的新评委**独立盲评后在汇总阶段取均值，切勿让同一评委对同一案例自评多遍。
- **异常中断前先查缺再补交**：若包内有多个 case 且评审过程中发生超时或中断，请先执行只读查缺命令确认本人尚未提交的案例编号，再仅对缺失案例补交（该命令仅输出本人已提交/未提交清单，严禁输出任何分数、评语或其他评委信息）：

```sh
python src/scoring/judge_submit.py \\
  --pack-dir "{pack_dir}" \\
  --judge-id <你的评委唯一ID> \\
  --check-missing
```
"""
    (pack_dir / "SUBMIT.md").write_text(submit_md, encoding="utf-8")

    # 若显式 --repack 覆盖了旧映射中的相同 run，则标记或移除旧映射中的冲突条目
    if args.repack and existing_map_files:
        packed_run_names = {m["run"] for m in mapping_cases.values()}
        for old_mf, old_bm in existing_map_files:
            old_cases = old_bm.get("cases") or {}
            kept_cases = {k: v for k, v in old_cases.items() if (v or {}).get("run") not in packed_run_names}
            if len(kept_cases) != len(old_cases):
                old_bm["cases"] = kept_cases
                if not kept_cases:
                    old_bm["superseded_by"] = pack_id
                old_mf.write_text(json.dumps(old_bm, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    map_path = blind_maps_dir / f"{model_id}.{pack_id}.blind-map.json"
    map_obj = {
        "model": raw_model,
        "model_id": model_id,
        "pack_id": pack_id,
        "created_at": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        "cases": mapping_cases,
    }
    map_path.write_text(json.dumps(map_obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print("================================================================")
    print("选手收尾完成！计时已冻结，纯思想匿名盲评包已生成。")
    print(f"  规范模型 ID  : {model_id}")
    print(f"  匿名盲评包   : {pack_dir}")
    print(f"  包内案例数   : {len(cases)} ({', '.join(c['case_id'] for c in cases)})")
    print(f"  私有映射文件 : {map_path}（严禁交给评委！）")
    print("----------------------------------------------------------------")
    print("【下一步交接说明】")
    print(f"  1. 请仅将匿名包路径 `{pack_dir}` 交给评委进行盲评；")
    print("  2. 评委提交完毕后，再运行 `python leaderboard/finalize.py` 统一拉起三轮在线迁移与全链路压测定稿出榜。")
    print("================================================================")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
