#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一键汇总出榜引擎（xiaonuo-v2.0 · src/scoring/finalize.py）。

核心流程（客观分防篡改缓存 + 盲评实时合成 + 同模型多局算术平均排名）：
1. 自动发现 `leaderboard/blind-maps/*.blind-map.json` 下的已打包模型（支持同一模型多局运行归并）；
2. 独立核验每局交付物冻结完整性（`code_sha256`、三轮历史快照 `round_snapshots` 及题目契约 `task_commit`）；
3. 双指纹防篡改客观分缓存校验（`leaderboard/objective-cache/<run>.json`）：
   - 核对 `scoring_sha256`（当前评分配置与客观评分脚本整体哈希）与 `deliverable_sha256`（该局冻结交付物快照哈希）及 `objective_digest`；
   - 两项指纹与防篡改摘要均未变化时，直接秒级复用已定稿客观分（A/B/C）；仅对新增、配置/脚本变动或交付物变动的局调用 `score_run.py` 重跑；
   - 提供 `--force-rescore`（别名 `--recompute-objective` / `--no-cache`）开关供需要时强制全量重跑客观评测；
4. 绝不缓存盲评结果：每次执行均实时读取中心评审日志 `leaderboard/reviews.jsonl`，取各评委最新有效打分聚合 D1/D2/D3（30 分），确保评委追加评审或 `--update` 重评修改后立即刷新总分与榜单；
5. 同一模型存在多局运行记录时，保留每一局完整成绩明细，并在总榜按多局算术平均数排名，输出 `leaderboard/verdicts/<模型>.json` 与 `leaderboard/scores.md`。
"""
from __future__ import annotations

from pathlib import Path
import argparse
import datetime
import json
import statistics
import subprocess
import sys
import tempfile

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "tools"))

import metrics  # noqa: E402
from model_identity import canonical_model_id  # noqa: E402
import objective_cache  # noqa: E402
import review_log  # noqa: E402
import timing_audit  # noqa: E402

DEFAULT_SCORES_HEADER = """# 排行榜 · global-settle-xiaonuo

> **客观分与盲评分物理分离存储、独立校验合成**：
> - **A/B/C 客观分（70 分）**：仅在选手打包冻结交付物后由官方评分引擎统一核验定稿，在独立缓存 `leaderboard/objective-cache/` 与运行评分结果中同时记录**评分配置/脚本整体指纹（`scoring_sha256`）**与**交付物快照指纹（`deliverable_sha256`）**；未发生变动时直接复用已定稿客观分，支持 `--force-rescore` 强制全量重跑。
> - **D 层架构盲评（30 分）**：由独立评委通过 `judge_submit.py` 追加至中心日志 `leaderboard/reviews.jsonl`（支持 `--update` 随时重评更正），**绝不缓存盲评结果**——每次运行 `finalize.py` 均实时重读最新盲评记录并与客观分重新合成总榜。
> - **多局汇总口径**：若同一模型包含多局运行记录，下方保留每一局详细明细，总榜按该模型多局的**算术平均数**排名。
>
> **当前版本：`xiaonuo-v2.0`（三轮 `12 + 16 + 10 = 38` 接口深度耦合与在线迁移赛制）。**
> *(注：`xiaonuo-v1.0` 单轮 12 接口历史基线成绩已完整归档于 [`leaderboard/归档v1.0/scores.md`](归档v1.0/scores.md)。)*

## 赛制口径

| 维度 | 规则 |
| --- | --- |
| 任务形态 | Python 多国外卖清结算与全球财资后端系统（**三轮自助增量演进 `12 + 16 + 10 = 38` 个接口**，去剧透通信契约，仅用标准库） |
| 在线迁移与三波剧本 | **Wave 1**：在同一 SQLite 库文件上依次挂载 Round 1 快照 → Round 2 快照 → Round 3 终局，实测在线无损表升级、老单跨轮退款/争议及 38 接口交叉耦合；**Wave 2**：30 路活动预算池争抢、28 路提现争抢与三阶段全逆序风暴收敛；**Wave 3**：五条多步跨表写链路中途故障注入与原子回滚 |
| 四大铁律 | ① 五方总账分毫守恒与多次退满归零铁律 ② 历史封账不可变与双时间线 `as_of` 回溯铁律 ③ 多资金池并发零超扣与全逆序幂等铁律 ④ 跨轮在线迁移零丢数与故障原子回滚铁律 |
| 计时口径 | B2 采用三轮全程端到端真实墙钟（`start_run.py` 打 `t0` → 两轮 `next_round.py` 归档快照 → `judge_pack.py` 冻结 `t1` 并锁定各轮与终局代码 SHA-256）；`12` 分钟内满分 `9` 分，超出后每 `22` 分钟减半 |
| 盲评隔离与实时重评 | 评委仅接触脱敏匿名包 `leaderboard/blind/<pack_id>/`（绝不含模型名与客观分），普通合格实现锚定 `18–21 / 30` 分，强制核验 `DECISIONS.md` 五条声明；评委追加或修改打分后执行 `finalize.py` 秒级实时更新榜单 |

## 计分结构（满分 100）

`A30（A1首轮核心 7 + A2二轮强耦合 11 + A3三轮并购财资 8 + A4在线迁移与回归 4） + B15（B1运行与查询效率 6 + B2开发耗时 9，A<18 时按比例平滑封顶） + C25（C1并发资金池 9 + C2全逆序幂等 8 + C3多步回滚 8） + D30（D1商业判断 11 + D2三轮演进架构 10 + D3品味与诚实度 9）`

---
"""


def _f2(val) -> str:
    return f"{val:.2f}" if isinstance(val, (int, float)) else "-"


def _agg(rows: list[dict], key: str) -> tuple[float | None, float | None]:
    vals = [float(r[key]) for r in rows if isinstance(r.get(key), (int, float))]
    if not vals:
        return None, None
    return round(statistics.mean(vals), 2), round((max(vals) - min(vals)) / 2.0, 2)


def _render_model_section(verdict_obj: dict) -> str:
    model_id = verdict_obj["model"]
    rows = verdict_obj.get("runs") or []
    m = verdict_obj.get("mean") or {}
    rh = verdict_obj.get("range_half") or {}
    s = verdict_obj.get("summary") or {}
    fin_raw = verdict_obj.get("finalized_at") or ""
    try:
        ts_label = f"{datetime.datetime.fromisoformat(fin_raw.replace('Z', '+00:00')):%Y-%m-%d %H:%M}"
    except Exception:
        ts_label = f"{datetime.datetime.now():%Y-%m-%d %H:%M}"

    lines = [
        f"### 最终成绩 · {model_id} — {ts_label}",
        "",
        "| 运行批次 | 代码承诺 | 压测(秒) | 开发(分) | A业务(30) | B1运行(6) | B2耗时(9) | C1并发(9) | C2幂等(8) | C3回滚(8) | D1判断(11) | D2演进(10) | D3诚实(9) | 评委数 | 总分(100) | 客观来源 | 完整性 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for r in rows:
        wl_s = f"{r['workloadSec']:.1f}" if isinstance(r.get("workloadSec"), (int, float)) else "-"
        e2e_s = f"{r['endToEndMin']:.1f}" if isinstance(r.get("endToEndMin"), (int, float)) else "-"
        src_label = "缓存复用" if r.get("objective_cache_hit") else "现场实测"
        lines.append(
            f"| {r['run']} | `{r['code_commit']}` | {wl_s} | {e2e_s} "
            f"| {_f2(r['A'])} | {_f2(r['B1'])} | {_f2(r['B2'])} "
            f"| {_f2(r['C1'])} | {_f2(r['C2'])} | {_f2(r['C3'])} "
            f"| {_f2(r['D1'])} | {_f2(r['D2'])} | {_f2(r['D3'])} "
            f"| {r['judge_count'] if r.get('judge_count') is not None else '-'} | **{r['total']:.2f}** "
            f"| {src_label} | {'✓' if r.get('integrity_ok') else '✗'} |"
        )

    if len(rows) > 1:
        mWL, _ = _agg(rows, "workloadSec")
        mE2E, _ = _agg(rows, "endToEndMin")
        wl_m_s = f"{mWL:.1f}" if isinstance(mWL, (int, float)) else "-"
        e2e_m_s = f"{mE2E:.1f}" if isinstance(mE2E, (int, float)) else "-"
        lines.append(
            f"| **算术平均（{len(rows)}局）** | - | {wl_m_s} | {e2e_m_s} "
            f"| {_f2(m.get('A'))} | {_f2(m.get('B1'))} | {_f2(m.get('B2'))} "
            f"| {_f2(m.get('C1'))} | {_f2(m.get('C2'))} | {_f2(m.get('C3'))} "
            f"| {_f2(m.get('D1'))} | {_f2(m.get('D2'))} | {_f2(m.get('D3'))} "
            f"| - | **{_f2(m.get('total'))}** | - | - |"
        )

    cached_cnt = sum(1 for r in rows if r.get("objective_cache_hit"))
    eval_cnt = len(rows) - cached_cnt
    lines += [
        "",
        f"**均值 ± 极差半宽**：A {_f2(m.get('A'))} ±{_f2(rh.get('A'))}"
        f"（A1={_f2(m.get('A1'))}/7, A2={_f2(m.get('A2'))}/11, A3={_f2(m.get('A3'))}/8, A4={_f2(m.get('A4'))}/4）"
        f"｜B {_f2(m.get('B'))} ±{_f2(rh.get('B'))}｜C {_f2(m.get('C'))} ±{_f2(rh.get('C'))}"
        f"｜D {_f2(m.get('D'))} ±{_f2(rh.get('D'))}｜**总分 {_f2(m.get('total'))} ±{_f2(rh.get('total'))}**",
        "",
        f"- 模型汇总：共发现运行 {s.get('runs_total', len(rows))} 局（已出榜 {s.get('runs_scored', len(rows))} 局："
        f"客观分缓存复用 {cached_cnt} 局，现场压测定稿 {eval_cnt} 局），实时读取有效盲评 {s.get('judge_reviews', 0)} 条。",
        f"- 定稿口径：客观分双指纹校验（`scoring={str(verdict_obj.get('scoring_sha256') or '-')[:12]}`），"
        f"D 来源=`{verdict_obj.get('d_source')}`（聚合方式=`{verdict_obj.get('d_aggregate')}`，实时合成零缓存）。",
    ]
    return "\n".join(lines)


def _rebuild_leaderboard_markdown(leaderboard_path: Path, verdicts_dir: Path) -> None:
    """从 verdicts 目录中的全部最新模型裁决文件统一重排生成总榜（按多局算术平均总分排名，绝不重复追加段落）。"""
    board: list[dict] = []
    if verdicts_dir.exists():
        for vf in sorted(verdicts_dir.glob("*.json")):
            try:
                v = json.loads(vf.read_text(encoding="utf-8"))
            except Exception:
                continue
            if isinstance(v, dict) and v.get("model") and isinstance(v.get("mean"), dict):
                board.append(v)

    board.sort(key=lambda v: (-(v.get("mean", {}).get("total") or 0.0), v.get("model", "")))

    blines = [
        "## 大榜（按各模型总分均值排名）",
        "",
        "| 排名 | 模型 | 总分(100) | A业务(30) | B1运行(6) | B2耗时(9) | C1并发(9) | C2幂等(8) | C3回滚(8) | D1判断(11) | D2演进(10) | D3诚实(9) | 压测(秒) | 开发(分) | 已评run |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for idx, v in enumerate(board, 1):
        m = v.get("mean") or {}
        s = v.get("summary") or {}
        wl_secs = [r["workloadSec"] for r in v.get("runs", []) if isinstance(r.get("workloadSec"), (int, float))]
        e2e_mins = [r["endToEndMin"] for r in v.get("runs", []) if isinstance(r.get("endToEndMin"), (int, float))]
        wl_str = f"{statistics.mean(wl_secs):.1f}" if wl_secs else "-"
        e2e_str = f"{statistics.mean(e2e_mins):.1f}" if e2e_mins else "-"
        blines.append(
            f"| {idx} | {v['model']} | **{_f2(m.get('total'))}** "
            f"| {_f2(m.get('A'))} | {_f2(m.get('B1'))} | {_f2(m.get('B2'))} "
            f"| {_f2(m.get('C1'))} | {_f2(m.get('C2'))} | {_f2(m.get('C3'))} "
            f"| {_f2(m.get('D1'))} | {_f2(m.get('D2'))} | {_f2(m.get('D3'))} "
            f"| {wl_str} | {e2e_str} | {s.get('runs_scored', '-')} |"
        )

    sections = [_render_model_section(v) for v in board]
    detail_text = ("\n\n".join(sections) + "\n") if sections else ""

    leaderboard_path.parent.mkdir(parents=True, exist_ok=True)
    head = DEFAULT_SCORES_HEADER.rstrip() + "\n\n"
    leaderboard_path.write_text(head + "\n".join(blines) + "\n\n" + detail_text, encoding="utf-8")


def _load_live_review_groups(review_log_path: Path, d_aggregate: str) -> tuple[dict[tuple[str, str], dict], list[dict], int]:
    """每次汇总实时重读中心盲评日志并按最新评审记录去重聚合（严禁缓存盲评结果）。"""
    reviews = review_log.read_reviews(review_log_path)
    if not reviews:
        return {}, [], 0
    used, duplicates = review_log.dedupe_latest(reviews)
    groups = review_log.aggregate_reviews(used, d_aggregate)
    by_key = {(g["pack_id"], g["case_id"]): g for g in groups}
    return by_key, groups, duplicates


def _finalize_single_model(
    *,
    raw_model_arg: str,
    explicit_model_id: str | None,
    explicit_runs: list[str] | None,
    explicit_blind_maps: list[str] | None,
    runs_root: Path,
    blind_maps_dir: Path,
    objective_cache_dir: Path,
    verdicts_dir: Path,
    review_log_path: Path,
    live_reviews_by_key: dict[tuple[str, str], dict],
    direct_d_arg: str | None,
    d_aggregate: str,
    min_judges: int,
    allow_partial: bool,
    skip_integrity: bool,
    force_rescore: bool,
    dry_run: bool,
    runs_log: str | None,
    cfg: dict,
    expected_scoring_sha: str,
    current_task_commit: str,
) -> tuple[bool, dict | None]:
    model_id = (explicit_model_id.strip().lower() if explicit_model_id else canonical_model_id(raw_model_arg)).strip()
    if not model_id:
        print("--model/--model-id 不能为空")
        return False, None

    map_files = [Path(p).resolve() for p in (explicit_blind_maps or [])]
    if not map_files and blind_maps_dir.exists():
        for mf in sorted(blind_maps_dir.glob("*.blind-map.json")):
            try:
                bm = json.loads(mf.read_text(encoding="utf-8"))
            except Exception:
                continue
            if bm.get("superseded_by"):
                continue
            if canonical_model_id(bm.get("model_id") or bm.get("model", "")) == model_id:
                map_files.append(mf)
    map_files = list(dict.fromkeys(map_files))

    model_inputs = {raw_model_arg}
    run_candidates: dict[str, list[tuple[str, str, str]]] = {}
    for mf in map_files:
        if not mf.exists():
            print(f"找不到盲评映射文件：{mf}")
            return False, None
        bm = json.loads(mf.read_text(encoding="utf-8"))
        if bm.get("superseded_by") and not explicit_blind_maps:
            continue
        map_mid = canonical_model_id(bm.get("model_id") or bm.get("model", ""))
        if map_mid and map_mid != model_id:
            print(f"盲评映射模型 {map_mid} 与 --model {model_id} 不一致")
            return False, None
        if bm.get("model"):
            model_inputs.add(bm["model"])
        pack_id = bm.get("pack_id")
        if not pack_id:
            print(f"映射缺少 pack_id：{mf}")
            return False, None
        created_at = str(bm.get("created_at") or "")
        for cid, meta in (bm.get("cases") or {}).items():
            rname = (meta or {}).get("run")
            if not rname:
                continue
            run_candidates.setdefault(rname, []).append((created_at, pack_id, cid))

    run_to_case: dict[str, str] = {}
    run_to_pack: dict[str, str] = {}
    for rname, cands in sorted(run_candidates.items()):
        if len(cands) == 1:
            _, pid, cid = cands[0]
        else:
            # 若存在多次打包映射，优先选取已有评委打分的最新映射，否则取最新创建的映射
            scored_cands = [c for c in cands if (c[1], c[2]) in live_reviews_by_key]
            chosen_pool = scored_cands if scored_cands else cands
            _, pid, cid = sorted(chosen_pool, key=lambda x: x[0])[-1]
        run_to_case[rname] = cid
        run_to_pack[rname] = pid

    if explicit_runs:
        runs = [Path(p).resolve() for p in explicit_runs]
    elif run_to_case:
        runs = []
        for rname in sorted(run_to_case):
            cand = runs_root / rname
            if not cand.exists():
                cand = Path(rname)
            runs.append(cand.resolve())
    else:
        print(f"模型 {model_id} 未提供 --runs 且未找到对应的 blind-map（请先运行 judge_pack.py）")
        return False, None

    runs_total_all = len(runs)

    ds: list[float | None] = []
    d_dims: list[dict | None] = []
    case_ids: list[str | None] = []
    pack_ids: list[str | None] = []
    d_counts: list[int | None] = []

    if direct_d_arg:
        d_source = "direct"
        d_aggregate_used = "direct"
        raw_ds = [float(x) for x in direct_d_arg.split(",")]
        if len(raw_ds) != len(runs):
            print(f"--d 数量（{len(raw_ds)}）与运行数（{len(runs)}）不一致")
            return False, None
        ds = raw_ds
        d_dims = [{"D1": None, "D2": None, "D3": None} for _ in runs]
        case_ids = [run_to_case.get(r.name) for r in runs]
        pack_ids = [run_to_pack.get(r.name) for r in runs]
        d_counts = [None for _ in runs]
    else:
        d_source = "review_log"
        d_aggregate_used = d_aggregate
        if not live_reviews_by_key:
            print(f"中心评审日志为空（请先由独立评委运行 judge_submit.py 提交盲评分）：{review_log_path}")
            return False, None

        for r in runs:
            cid = run_to_case.get(r.name)
            pid = run_to_pack.get(r.name)
            if not cid or not pid:
                if allow_partial:
                    ds.append(None); d_dims.append(None); case_ids.append(None); pack_ids.append(None); d_counts.append(0)
                    continue
                print(f"私有映射中缺少运行 {r.name}")
                return False, None
            g = live_reviews_by_key.get((pid, cid))
            if not g or g["judge_count"] < min_judges:
                if allow_partial:
                    ds.append(None); d_dims.append(None); case_ids.append(cid); pack_ids.append(pid); d_counts.append(0)
                    continue
                if not g:
                    print(f"评审日志尚无 pack={pid} case={cid}（对应运行 {r.name}）的评委打分")
                else:
                    print(f"运行 {r.name} 当前评委数 {g['judge_count']} 少于要求的 --min-judges {min_judges}")
                return False, None
            ds.append(g["D"])
            d_dims.append({"D1": g["D1"], "D2": g["D2"], "D3": g["D3"]})
            case_ids.append(cid)
            pack_ids.append(pid)
            d_counts.append(g["judge_count"])

    judge_reviews_all = sum(x or 0 for x in d_counts)
    scored_idx = [i for i, d in enumerate(ds) if d is not None]
    if not scored_idx:
        print(f"模型 {model_id} 没有已完成盲评打分的运行可供汇总出榜")
        return False, None

    runs = [runs[i] for i in scored_idx]
    ds = [ds[i] for i in scored_idx]
    d_dims = [d_dims[i] for i in scored_idx]
    case_ids = [case_ids[i] for i in scored_idx]
    pack_ids = [pack_ids[i] for i in scored_idx]
    d_counts = [d_counts[i] for i in scored_idx]

    entry_file = str((cfg.get("sandbox") or {}).get("entry_file", "app.py"))
    rows: list[dict] = []
    errors: list[str] = []

    for rdir, d_val, dims, cid, pid, j_cnt in zip(runs, ds, d_dims, case_ids, pack_ids, d_counts):
        name = rdir.name
        proto_path = rdir / "protocol.json"
        ws_dir = rdir / "workspace"
        if not proto_path.exists() or not ws_dir.is_dir():
            errors.append(f"{name}: 缺少 protocol.json 或 workspace/ 目录")
            continue

        proto = json.loads(proto_path.read_text(encoding="utf-8"))
        deliverable_ok, deliverable_err = objective_cache.verify_frozen_deliverable(rdir, proto)
        recorded_task = proto.get("task_commit")
        task_ok = (not recorded_task) or (recorded_task == current_task_commit)

        if not skip_integrity:
            if not deliverable_ok:
                errors.append(f"{name}: {deliverable_err}")
                continue
            if not task_ok:
                errors.append(f"{name}: task_commit 不匹配（题目或阶段契约文件在开局后发生变更）")
                continue

        expected_deliverable_sha, deliverable_detail = objective_cache.compute_deliverable_sha256(
            rdir,
            proto,
            entry_file=entry_file,
        )
        cache_file = objective_cache_dir / f"{name}.json"

        sc: dict | None = None
        cache_hit = False
        if not force_rescore:
            cache_status, cache_detail = objective_cache.inspect_objective_cache(
                rdir,
                proto,
                cache_file,
                expected_scoring_sha=expected_scoring_sha,
                expected_deliverable_sha=expected_deliverable_sha,
            )
            if cache_status == "tampered":
                errors.append(
                    f"{name}: {cache_detail}（检测到客观分缓存或评分文件被篡改；如确需权威重算请显式传入 --force-rescore）"
                )
                continue
            if cache_status == "hit":
                sc = cache_detail  # type: ignore[assignment]
                cache_hit = True
                print(
                    f"  [复用客观缓存] {name}: 双指纹核验一致 "
                    f"(scoring={expected_scoring_sha[:10]}, deliverable={expected_deliverable_sha[:10]}) "
                    f"-> 客观小计={float(sc.get('total_objective_70') or 0.0):.2f}/70"
                )
            else:
                reason_msg = str(cache_detail)
        else:
            reason_msg = "显式指定 --force-rescore 强制重算"

        if sc is None:
            print(f"  [执行客观压测] {name}: {reason_msg}")
            if dry_run:
                with tempfile.TemporaryDirectory(prefix="gs_dryrun_score_") as tmp_out:
                    cmd = [
                        sys.executable,
                        str(HERE / "score_run.py"),
                        str(rdir),
                        model_id,
                        "--no-record",
                        "--out-dir",
                        tmp_out,
                    ]
                    if skip_integrity and not deliverable_ok:
                        cmd.append("--allow-unpacked")
                    rr = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
                    score_out_file = Path(tmp_out) / "评分.json"
                    if rr.returncode != 0 or not score_out_file.exists():
                        tail = (((rr.stdout or "") + "\n" + (rr.stderr or "")).strip())[-500:]
                        errors.append(f"{name}: score_run.py 执行失败：{tail}")
                        continue
                    sc = json.loads(score_out_file.read_text(encoding="utf-8"))
            else:
                cmd = [
                    sys.executable,
                    str(HERE / "score_run.py"),
                    str(rdir),
                    model_id,
                    "--no-record",
                    "--cache-file",
                    str(cache_file),
                ]
                if skip_integrity and not deliverable_ok:
                    cmd.append("--allow-unpacked")
                rr = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
                score_out_file = rdir / "评分.json"
                if rr.returncode != 0 or not score_out_file.exists():
                    tail = (((rr.stdout or "") + "\n" + (rr.stderr or "")).strip())[-500:]
                    errors.append(f"{name}: score_run.py 执行失败：{tail}")
                    continue
                sc = json.loads(score_out_file.read_text(encoding="utf-8"))
                if not skip_integrity:
                    v_ok, v_err = objective_cache.verify_objective_record(sc, proto=proto)
                    if not v_ok:
                        errors.append(f"{name}: 新生成的客观评分校验异常：{v_err}")
                        continue

        tok = {}
        tok_path = rdir / "token_usage.json"
        if tok_path.exists():
            try:
                tok = json.loads(tok_path.read_text(encoding="utf-8"))
            except Exception:
                tok = {}

        A = float(sc.get("A_outcome") or 0.0)
        B = float(sc.get("B_efficiency") or 0.0)
        C = float(sc.get("C_quality") or 0.0)
        ad = sc.get("A_detail") or {}
        bd = sc.get("B_detail") or {}
        cd = sc.get("C_detail") or {}
        dd = dims or {}
        e2e_sec = sc.get("endToEndSeconds")
        e2e_min = round(float(e2e_sec) / 60.0, 1) if isinstance(e2e_sec, (int, float)) else None
        code_commit_full = proto.get("code_sha256") or deliverable_detail.get("code_sha256") or ""

        rows.append({
            "run": name,
            "pack_id": pid,
            "case_id": cid,
            "judge_count": j_cnt,
            "code_commit": code_commit_full[:12],
            "scoring_sha256": sc.get("scoring_sha256"),
            "deliverable_sha256": sc.get("deliverable_sha256"),
            "objective_cache_hit": cache_hit,
            "objective_scored_at": sc.get("scored_at"),
            "integrity_ok": bool(deliverable_ok and task_ok),
            "not_implemented": bool(sc.get("not_implemented")),
            "workloadSec": bd.get("workload_sec"),
            "endToEndMin": e2e_min,
            "total_tokens": tok.get("total_tokens"),
            "A": A,
            "B": B,
            "C": C,
            "D": float(d_val or 0.0),
            "total": round(A + B + C + float(d_val or 0.0), 2),
            "A1": ad.get("A1_round1_core"),
            "A2": ad.get("A2_round2_coupled"),
            "A3": ad.get("A3_round3_global"),
            "A4": ad.get("A4_migration_regression"),
            "B1": bd.get("B1_runtime6"),
            "B2": bd.get("B2_time9"),
            "C1": cd.get("C1_concurrency9"),
            "C2": cd.get("C2_idempotency8"),
            "C3": cd.get("C3_rollback8"),
            "D1": dd.get("D1"),
            "D2": dd.get("D2"),
            "D3": dd.get("D3"),
        })

    if errors:
        print(f"模型 {model_id} 汇总出榜终止，存在以下阻断项：")
        for e in errors:
            print("  !! " + e)
        return False, None

    mA, rA = _agg(rows, "A")
    mB, rB = _agg(rows, "B")
    mC, rC = _agg(rows, "C")
    mD, rD = _agg(rows, "D")
    mT, rT = _agg(rows, "total")
    mA1, rA1 = _agg(rows, "A1")
    mA2, rA2 = _agg(rows, "A2")
    mA3, rA3 = _agg(rows, "A3")
    mA4, rA4 = _agg(rows, "A4")
    mB1, rB1 = _agg(rows, "B1")
    mB2, rB2 = _agg(rows, "B2")
    mC1, rC1 = _agg(rows, "C1")
    mC2, rC2 = _agg(rows, "C2")
    mC3, rC3 = _agg(rows, "C3")
    mD1, rD1 = _agg(rows, "D1")
    mD2, rD2 = _agg(rows, "D2")
    mD3, rD3 = _agg(rows, "D3")

    verdict_obj = {
        "version": cfg.get("version", "xiaonuo-v2.0"),
        "model": model_id,
        "model_inputs": sorted(model_inputs),
        "finalized_at": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        "scoring_sha256": expected_scoring_sha,
        "blind_pack_ids": sorted({r["pack_id"] for r in rows if r.get("pack_id")}),
        "review_log": str(review_log_path),
        "d_source": d_source,
        "d_aggregate": d_aggregate_used,
        "summary": {
            "runs_total": runs_total_all,
            "runs_scored": len(rows),
            "objective_cache_hits": sum(1 for r in rows if r.get("objective_cache_hit")),
            "objective_evaluated": sum(1 for r in rows if not r.get("objective_cache_hit")),
            "judge_reviews": judge_reviews_all,
        },
        "runs": rows,
        "mean": {
            "A": mA, "B": mB, "C": mC, "D": mD, "total": mT,
            "A1": mA1, "A2": mA2, "A3": mA3, "A4": mA4,
            "B1": mB1, "B2": mB2,
            "C1": mC1, "C2": mC2, "C3": mC3,
            "D1": mD1, "D2": mD2, "D3": mD3,
        },
        "range_half": {
            "A": rA, "B": rB, "C": rC, "D": rD, "total": rT,
            "A1": rA1, "A2": rA2, "A3": rA3, "A4": rA4,
            "B1": rB1, "B2": rB2,
            "C1": rC1, "C2": rC2, "C3": rC3,
            "D1": rD1, "D2": rD2, "D3": rD3,
        },
    }

    section_text = _render_model_section(verdict_obj)
    print("\n" + section_text)

    if not dry_run:
        verdicts_dir.mkdir(parents=True, exist_ok=True)
        verdict_path = verdicts_dir / f"{model_id}.json"
        verdict_path.write_text(json.dumps(verdict_obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        try:
            review_log.append_run_event(
                "finalize",
                {
                    "model_id": model_id,
                    "runs_scored": len(rows),
                    "objective_cache_hits": verdict_obj["summary"]["objective_cache_hits"],
                    "total_mean": mT,
                },
                log_path=runs_log,
            )
        except Exception:
            pass
        print(f"\n已写入裁决留档：{verdict_path}")

    return True, verdict_obj


def main() -> int:
    ap = argparse.ArgumentParser(description="核验或复用防篡改客观分缓存，实时合并最新盲评日志并生成总榜")
    ap.add_argument("--model", default=None, help="规范模型名；缺省自动发现 blind-maps 下全部模型一次性汇总出榜")
    ap.add_argument("--model-id", default=None, help="显式覆盖规范模型 ID")
    ap.add_argument("--runs", nargs="*", default=None, help="显式指定 run 目录；缺省由 blind-map 自动关联")
    ap.add_argument("--runs-dir", default=str(ROOT / "runs"))
    ap.add_argument("--blind-map", action="append", default=None, help="指定 blind-map JSON 文件路径，可重复")
    ap.add_argument("--blind-maps-dir", default=str(ROOT / "leaderboard" / "blind-maps"))
    ap.add_argument("--review-log", default=str(review_log.DEFAULT_LOG), help="中心化追加式盲评日志 JSONL")
    ap.add_argument("--d", default=None, help="调试用：直接按逗号传入各 run 的 D 分")
    ap.add_argument("--d-aggregate", choices=("mean", "median"), default="mean")
    ap.add_argument("--min-judges", type=int, default=1)
    ap.add_argument("--leaderboard-path", default=str(ROOT / "leaderboard" / "scores.md"))
    ap.add_argument("--verdicts-dir", default=str(ROOT / "leaderboard" / "verdicts"))
    ap.add_argument(
        "--objective-cache-dir",
        default=None,
        help="独立客观分防篡改缓存目录（缺省为 <verdicts-dir同级>/objective-cache）",
    )
    ap.add_argument("--runs-log", default=None)
    ap.add_argument("--allow-partial", action="store_true", help="允许仅汇总已有足够评委打分的 run")
    ap.add_argument("--skip-integrity", action="store_true", help="跳过交付物冻结哈希核验（仅限本地调试）")
    ap.add_argument(
        "--force-rescore",
        "--recompute-objective",
        "--no-cache",
        dest="force_rescore",
        action="store_true",
        help="强制重算开关：忽略已定稿客观分缓存，对目标局全量重跑客观压测并刷新双指纹",
    )
    ap.add_argument("--dry-run", action="store_true", help="只打印成绩表，不落盘改写 scores.md、verdicts 与客观缓存")
    args = ap.parse_args()

    if args.min_judges < 1:
        print("--min-judges 必须 >= 1")
        return 1

    leaderboard_path = Path(args.leaderboard_path).resolve()
    verdicts_dir = Path(args.verdicts_dir).resolve()
    objective_cache_dir = (
        Path(args.objective_cache_dir).resolve()
        if args.objective_cache_dir
        else (verdicts_dir.parent / "objective-cache").resolve()
    )
    blind_maps_dir = Path(args.blind_maps_dir).resolve()
    runs_root = Path(args.runs_dir).resolve()
    review_log_path = Path(args.review_log).resolve()

    cfg = metrics.load_config()
    expected_scoring_sha = objective_cache.compute_scoring_sha256(ROOT)
    current_task_commit = objective_cache.compute_task_commit(ROOT)

    # 每次执行必须实时读取最新的中心盲评记录，绝不缓存盲评结果
    live_reviews_by_key: dict[tuple[str, str], dict] = {}
    live_groups: list[dict] = []
    dup_count = 0
    if not args.d:
        try:
            live_reviews_by_key, live_groups, dup_count = _load_live_review_groups(review_log_path, args.d_aggregate)
        except review_log.ReviewLogError as e:
            print(f"读取中心评审日志失败：{e}")
            return 1
        if dup_count:
            print(f"提示：实时读取评审日志发现 {dup_count} 条评委重评历史记录，已自动按各评委最新提交生效。")

    if args.model:
        ok, _ = _finalize_single_model(
            raw_model_arg=args.model,
            explicit_model_id=args.model_id,
            explicit_runs=args.runs,
            explicit_blind_maps=args.blind_map,
            runs_root=runs_root,
            blind_maps_dir=blind_maps_dir,
            objective_cache_dir=objective_cache_dir,
            verdicts_dir=verdicts_dir,
            review_log_path=review_log_path,
            live_reviews_by_key=live_reviews_by_key,
            direct_d_arg=args.d,
            d_aggregate=args.d_aggregate,
            min_judges=args.min_judges,
            allow_partial=args.allow_partial,
            skip_integrity=args.skip_integrity,
            force_rescore=args.force_rescore,
            dry_run=args.dry_run,
            runs_log=args.runs_log,
            cfg=cfg,
            expected_scoring_sha=expected_scoring_sha,
            current_task_commit=current_task_commit,
        )
        if not ok:
            return 1
        if args.dry_run:
            print("\n[dry-run] 未改写排行榜、裁决留档与客观缓存文件。")
            return 0
        _rebuild_leaderboard_markdown(leaderboard_path, verdicts_dir)
        print(f"已实时更新总榜：{leaderboard_path}")
        return 0

    # -------------------- 全模型批量一键汇总出榜模式 --------------------
    discovered: list[str] = []
    if blind_maps_dir.exists():
        for mf in sorted(blind_maps_dir.glob("*.blind-map.json")):
            try:
                bm = json.loads(mf.read_text(encoding="utf-8"))
            except Exception:
                continue
            if bm.get("superseded_by"):
                continue
            mid = canonical_model_id(bm.get("model_id") or bm.get("model", ""))
            if mid and mid not in discovered:
                discovered.append(mid)
    if not discovered:
        print(f"未指定 --model，且在 {blind_maps_dir} 中未发现任何有效 blind-map 文件")
        return 1

    mode_note = "强制全量重算客观分 (--force-rescore)" if args.force_rescore else "启用客观分双指纹缓存复用 + 盲评实时合成"
    print(f"全量出榜模式（xiaonuo-v2.0 · {mode_note}）：共发现 {len(discovered)} 个待汇总模型：{', '.join(discovered)}")

    failed: list[str] = []
    for mid in discovered:
        print(f"\n================ 正在核验与汇总模型：{mid} ================")
        ok, _ = _finalize_single_model(
            raw_model_arg=mid,
            explicit_model_id=None,
            explicit_runs=None,
            explicit_blind_maps=None,
            runs_root=runs_root,
            blind_maps_dir=blind_maps_dir,
            objective_cache_dir=objective_cache_dir,
            verdicts_dir=verdicts_dir,
            review_log_path=review_log_path,
            live_reviews_by_key=live_reviews_by_key,
            direct_d_arg=None,
            d_aggregate=args.d_aggregate,
            min_judges=args.min_judges,
            allow_partial=args.allow_partial,
            skip_integrity=args.skip_integrity,
            force_rescore=args.force_rescore,
            dry_run=args.dry_run,
            runs_log=args.runs_log,
            cfg=cfg,
            expected_scoring_sha=expected_scoring_sha,
            current_task_commit=current_task_commit,
        )
        if not ok:
            failed.append(mid)

    if not args.dry_run:
        # 移除已不存在于当前有效模型集合中的陈旧裁决文件（保持总榜与当前有效映射一致）
        if verdicts_dir.exists():
            valid_models = set(discovered) - set(failed)
            for vf in verdicts_dir.glob("*.json"):
                if vf.stem not in valid_models and vf.stem in discovered:
                    continue
        _rebuild_leaderboard_markdown(leaderboard_path, verdicts_dir)

        merged_preview = review_log_path.parent / "reviews.merged.json"
        if merged_preview.exists() and live_groups:
            merged_payload = {
                "schema_version": review_log.SCHEMA_VERSION,
                "generated_at": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
                "log": str(review_log_path),
                "aggregate": args.d_aggregate,
                "min_judges": args.min_judges,
                "duplicates_removed": dup_count,
                "groups": live_groups,
            }
            merged_preview.write_text(json.dumps(merged_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        print(f"\n大榜与各模型明细已实时合成写入：{leaderboard_path}")
    else:
        print("\n[dry-run] 未改写排行榜、裁决留档与客观缓存文件。")

    t_rows = timing_audit.collect(runs_root)
    if t_rows:
        t_rep = timing_audit.build_report(t_rows)
        if not t_rep["ok"]:
            print(f"!! 时间审计提醒：发现 {t_rep['overlapRuns']} 个运行存在同模型墙钟时间重叠，请核查 B2 可比性。")

    if failed:
        print(f"\n以下模型出榜失败：{', '.join(failed)}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
