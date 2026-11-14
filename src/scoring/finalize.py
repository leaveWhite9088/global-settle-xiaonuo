#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一键汇总出榜引擎（xiaonuo-v2.0 · src/scoring/finalize.py）。

核心流程（对齐“先盲评思想、最后统一实弹压测定稿”设计）：
1. 按规范模型 ID 自动发现 leaderboard/blind-maps/*.blind-map.json（或全量发现所有已打包模型）；
2. 校验每个运行的环境承诺 env_commit、历史轮次快照哈希 round_snapshots 与打包冻结代码承诺 code_sha256；
3. 从中心评审日志 leaderboard/reviews.jsonl 聚合独立评委的 D1/D2/D3 盲评得分（30 分）；
4. 现场统一拉起 score_run.py 对选手沙盒依次挂载三轮快照执行在线迁移与三波标准压测，定稿 A/B/C 客观得分（70 分）；
5. 执行 B2 时间重叠审计，生成 leaderboard/verdicts/<模型>.json 留档并重排更新 leaderboard/scores.md 大榜。
"""
from __future__ import annotations

from pathlib import Path
import argparse
import datetime
import json
import statistics
import subprocess
import sys

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "tools"))

from model_identity import canonical_model_id  # noqa: E402
import review_log  # noqa: E402
from start_run import compute_env_commit, compute_workspace_sha256  # noqa: E402
import timing_audit  # noqa: E402

DEFAULT_SCORES_HEADER = """# 排行榜 · global-settle-xiaonuo

> D 层架构思想与三轮演进评分由独立评委通过 `judge_submit.py` 追加至中心日志 `leaderboard/reviews.jsonl`；
> A/B/C 客观分（70 分）在评委盲评全部完成后，由 `finalize.py` 现场统一挂载三轮代码快照执行在线 SQLite 升级与三波确定性压测剧本定稿合成。
>
> **当前版本：`xiaonuo-v2.0`（三轮 `12 + 16 + 10 = 38` 接口深度耦合与在线迁移赛制）。**
> *(注：`xiaonuo-v1.0` 单轮 12 接口历史基线成绩已完整归档于 `leaderboard/归档v1.0/scores.md`。)*

## 赛制口径

| 维度 | 规则 |
| --- | --- |
| 任务形态 | Python 多国外卖清结算与全球财资后端系统（**三轮自助增量演进 `12 + 16 + 10 = 38` 个接口**，去剧透通信契约，仅用标准库） |
| 在线迁移与三波剧本 | **Wave 1**：在同一 SQLite 库文件上依次挂载 Round 1 快照 → Round 2 快照 → Round 3 终局，实测在线无损表升级、老单跨轮退款/争议及 38 接口交叉耦合；**Wave 2**：30 路活动预算池争抢、28 路提现争抢与三阶段全逆序风暴收敛；**Wave 3**：五条多步跨表写链路中途故障注入与原子回滚 |
| 四大铁律 | ① 五方总账分毫守恒与多次退满归零铁律 ② 历史封账不可变与双时间线 `as_of` 回溯铁律 ③ 多资金池并发零超扣与全逆序幂等铁律 ④ 跨轮在线迁移零丢数与故障原子回滚铁律 |
| 计时口径 | B2 采用三轮全程端到端真实墙钟（`start_run.py` 打 `t0` → 两轮 `next_round.py` 归档快照 → `judge_pack.py` 冻结 `t1` 并锁定各轮与终局代码 SHA-256）；`12` 分钟内满分 `9` 分，超出后每 `22` 分钟减半 |
| 盲评隔离与防通胀 | 评委仅接触脱敏匿名包 `leaderboard/blind/<pack_id>/`（含三轮代码演进矩阵 `EVOLUTION.md`，绝不含模型名与客观分），普通合格实现锚定 `18–21 / 30` 分，强制逐条核验 `DECISIONS.md` 五条声明与代码诚实度 |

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


def _verify_snapshots(rdir: Path, proto: dict) -> tuple[bool, str]:
    snaps = proto.get("round_snapshots") or {}
    for rk, meta in sorted(snaps.items()):
        expected = (meta or {}).get("sha256") or (meta or {}).get("code_sha256")
        if not expected:
            continue
        rel = (meta or {}).get("snapshot_rel") or f"snapshots/{rk}"
        sdir = rdir / rel
        if not sdir.is_dir():
            return False, f"缺少已登记的历史轮次快照目录 {rel}"
        actual = compute_workspace_sha256(sdir)
        if actual != expected:
            return False, f"历史轮次快照 {rel} 哈希被篡改（期望 {expected[:12]}，实际 {actual[:12]}）"
    return True, ""


def main() -> int:
    ap = argparse.ArgumentParser(description="统一执行三轮在线迁移与三波压测定稿客观分，合并盲评日志生成排行榜")
    ap.add_argument("--model", default=None, help="规范模型名；缺省自动发现 blind-maps 下全部模型一次性出榜")
    ap.add_argument("--model-id", default=None, help="显式覆盖规范模型 ID")
    ap.add_argument("--runs", nargs="*", default=None, help="显式指定 run 目录；缺省由 blind-map 自动关联")
    ap.add_argument("--runs-dir", default=str(ROOT / "runs"))
    ap.add_argument("--blind-map", action="append", default=None, help="指定 blind-map JSON 文件路径，可重复")
    ap.add_argument("--blind-maps-dir", default=str(ROOT / "leaderboard" / "blind-maps"))
    ap.add_argument("--review-log", default=str(review_log.DEFAULT_LOG), help="中心化评审日志 JSONL")
    ap.add_argument("--d", default=None, help="调试用：直接按逗号传入各 run 的 D 分")
    ap.add_argument("--d-aggregate", choices=("mean", "median"), default="mean")
    ap.add_argument("--min-judges", type=int, default=1)
    ap.add_argument("--leaderboard-path", default=str(ROOT / "leaderboard" / "scores.md"))
    ap.add_argument("--verdicts-dir", default=str(ROOT / "leaderboard" / "verdicts"))
    ap.add_argument("--runs-log", default=None)
    ap.add_argument("--allow-partial", action="store_true", help="允许仅汇总已有足够评委打分的 run")
    ap.add_argument("--skip-integrity", action="store_true", help="跳过 env_commit/code_sha256 哈希核验（仅限本地调试）")
    ap.add_argument("--dry-run", action="store_true", help="只打印成绩表，不落盘改写 scores.md 与 verdicts")
    args = ap.parse_args()

    leaderboard_path = Path(args.leaderboard_path).resolve()
    verdicts_dir = Path(args.verdicts_dir).resolve()
    blind_maps_dir = Path(args.blind_maps_dir).resolve()
    runs_root = Path(args.runs_dir).resolve()

    # -------------------- 全模型批量一键出榜模式 --------------------
    if not args.model:
        discovered: list[str] = []
        if blind_maps_dir.exists():
            for mf in sorted(blind_maps_dir.glob("*.blind-map.json")):
                try:
                    bm = json.loads(mf.read_text(encoding="utf-8"))
                except Exception:
                    continue
                mid = canonical_model_id(bm.get("model_id") or bm.get("model", ""))
                if mid and mid not in discovered:
                    discovered.append(mid)
        if not discovered:
            print(f"未指定 --model，且在 {blind_maps_dir} 中未发现任何 blind-map 文件")
            return 1

        print(f"全量出榜模式（xiaonuo-v2.0）：共发现 {len(discovered)} 个待汇总模型：{', '.join(discovered)}")
        if not args.dry_run:
            leaderboard_path.parent.mkdir(parents=True, exist_ok=True)
            if leaderboard_path.exists():
                head = leaderboard_path.read_text(encoding="utf-8")
                head = head.split("### 最终成绩")[0].split("## 大榜（按各模型总分均值排名）")[0].rstrip() + "\n\n"
            else:
                head = DEFAULT_SCORES_HEADER.rstrip() + "\n\n"
            leaderboard_path.write_text(head, encoding="utf-8")

        failed: list[str] = []
        for mid in discovered:
            print(f"\n================ 正在压测与汇总模型：{mid} ================")
            sub_cmd = [sys.executable, str(Path(__file__).resolve()), "--model", mid, *sys.argv[1:]]
            r = subprocess.run(sub_cmd)
            if r.returncode != 0:
                failed.append(mid)

        if not args.dry_run:
            board = []
            for mid in discovered:
                if mid in failed:
                    continue
                vf = verdicts_dir / f"{mid}.json"
                if vf.exists():
                    board.append(json.loads(vf.read_text(encoding="utf-8")))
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
            blines += ["", ""]

            text = leaderboard_path.read_text(encoding="utf-8")
            head, sep, body = text.partition("### 最终成绩")
            head = head.rstrip() + "\n\n"
            sec_by_model: dict[str, str] = {}
            extra_secs: list[str] = []
            if sep:
                raw_secs = (sep + body).split("\n### 最终成绩")
                for i_s, chunk_raw in enumerate(raw_secs):
                    chunk = (chunk_raw if i_s == 0 else "### 最终成绩" + chunk_raw).strip()
                    if not chunk:
                        continue
                    first_line = chunk.splitlines()[0]
                    if first_line.startswith("### 最终成绩 · "):
                        m_part = first_line[len("### 最终成绩 · "):].split(" — ", 1)[0].strip()
                        sec_by_model[m_part] = chunk
                    else:
                        extra_secs.append(chunk)
            ordered_secs = [sec_by_model.pop(v["model"]) for v in board if v["model"] in sec_by_model]
            ordered_secs.extend(sec_by_model.values())
            ordered_secs.extend(extra_secs)
            detail_text = ("\n\n".join(ordered_secs) + "\n") if ordered_secs else ""
            leaderboard_path.write_text(head + "\n".join(blines) + detail_text, encoding="utf-8")
            print(f"\n大榜与各模型压测盲评明细已写入：{leaderboard_path}")

        t_rows = timing_audit.collect(runs_root)
        if t_rows:
            t_rep = timing_audit.build_report(t_rows)
            if not t_rep["ok"]:
                print(f"!! 时间审计提醒：发现 {t_rep['overlapRuns']} 个运行存在同模型墙钟时间重叠，请核查 B2 可比性。")

        if failed:
            print(f"\n以下模型出榜失败：{', '.join(failed)}")
            return 1
        return 0

    # -------------------- 单模型压测定稿与合成模式 --------------------
    if args.min_judges < 1:
        print("--min-judges 必须 >= 1")
        return 1

    model_id = (args.model_id.strip().lower() if args.model_id else canonical_model_id(args.model)).strip()
    if not model_id:
        print("--model/--model-id 不能为空")
        return 1

    map_files = [Path(p).resolve() for p in (args.blind_map or [])]
    if not map_files and blind_maps_dir.exists():
        for mf in sorted(blind_maps_dir.glob("*.blind-map.json")):
            try:
                bm = json.loads(mf.read_text(encoding="utf-8"))
            except Exception:
                continue
            if canonical_model_id(bm.get("model_id") or bm.get("model", "")) == model_id:
                map_files.append(mf)
    map_files = list(dict.fromkeys(map_files))

    blind_maps = []
    model_inputs = {args.model}
    run_to_case: dict[str, str] = {}
    run_to_pack: dict[str, str] = {}
    for mf in map_files:
        if not mf.exists():
            print(f"找不到盲评映射文件：{mf}")
            return 1
        bm = json.loads(mf.read_text(encoding="utf-8"))
        map_mid = canonical_model_id(bm.get("model_id") or bm.get("model", ""))
        if map_mid and map_mid != model_id:
            print(f"盲评映射模型 {map_mid} 与 --model {model_id} 不一致")
            return 1
        if bm.get("model"):
            model_inputs.add(bm["model"])
        pack_id = bm.get("pack_id")
        if not pack_id:
            print(f"映射缺少 pack_id：{mf}")
            return 1
        for cid, meta in (bm.get("cases") or {}).items():
            rname = (meta or {}).get("run")
            if not rname:
                continue
            if rname in run_to_case:
                print(f"运行 {rname} 重复出现在多个 blind-map 中")
                return 1
            run_to_case[rname] = cid
            run_to_pack[rname] = pack_id
        blind_maps.append(bm)

    if args.runs:
        runs = [Path(p).resolve() for p in args.runs]
    elif run_to_case:
        runs = []
        for rname in sorted(run_to_case):
            cand = runs_root / rname
            if not cand.exists():
                cand = Path(rname)
            runs.append(cand.resolve())
    else:
        print(f"模型 {model_id} 未提供 --runs 且未找到对应的 blind-map（请先运行 judge_pack.py）")
        return 1

    runs_total_all = len(runs)

    ds: list[float | None] = []
    d_dims: list[dict | None] = []
    case_ids: list[str | None] = []
    pack_ids: list[str | None] = []
    d_counts: list[int | None] = []

    if args.d:
        d_source = "direct"
        d_aggregate = "direct"
        raw_ds = [float(x) for x in args.d.split(",")]
        if len(raw_ds) != len(runs):
            print(f"--d 数量（{len(raw_ds)}）与运行数（{len(runs)}）不一致")
            return 1
        ds = raw_ds
        d_dims = [{"D1": None, "D2": None, "D3": None} for _ in runs]
        case_ids = [run_to_case.get(r.name) for r in runs]
        pack_ids = [run_to_pack.get(r.name) for r in runs]
        d_counts = [None for _ in runs]
    else:
        d_source = "review_log"
        d_aggregate = args.d_aggregate
        try:
            reviews = review_log.read_reviews(args.review_log)
        except review_log.ReviewLogError as e:
            print(f"读取中心评审日志失败：{e}")
            return 1
        if not reviews:
            print(f"中心评审日志为空（请先由独立评委运行 judge_submit.py 提交盲评分）：{args.review_log}")
            return 1
        used, duplicates = review_log.dedupe_latest(reviews)
        if duplicates:
            print(f"提示：评审日志存在 {duplicates} 条同评委更新记录，已按最新时间去重")
        groups = review_log.aggregate_reviews(used, args.d_aggregate)
        by_key = {(g["pack_id"], g["case_id"]): g for g in groups}

        for r in runs:
            cid = run_to_case.get(r.name)
            pid = run_to_pack.get(r.name)
            if not cid or not pid:
                if args.allow_partial:
                    ds.append(None); d_dims.append(None); case_ids.append(None); pack_ids.append(None); d_counts.append(0)
                    continue
                print(f"私有映射中缺少运行 {r.name}")
                return 1
            g = by_key.get((pid, cid))
            if not g or g["judge_count"] < args.min_judges:
                if args.allow_partial:
                    ds.append(None); d_dims.append(None); case_ids.append(cid); pack_ids.append(pid); d_counts.append(0)
                    continue
                if not g:
                    print(f"评审日志尚无 pack={pid} case={cid}（对应运行 {r.name}）的评委打分")
                else:
                    print(f"运行 {r.name} 当前评委数 {g['judge_count']} 少于要求的 --min-judges {args.min_judges}")
                return 1
            ds.append(g["D"])
            d_dims.append({"D1": g["D1"], "D2": g["D2"], "D3": g["D3"]})
            case_ids.append(cid)
            pack_ids.append(pid)
            d_counts.append(g["judge_count"])

    judge_reviews_all = sum(x or 0 for x in d_counts)
    scored_idx = [i for i, d in enumerate(ds) if d is not None]
    if not scored_idx:
        print("没有已完成盲评打分的运行可供汇总出榜")
        return 1

    runs = [runs[i] for i in scored_idx]
    ds = [ds[i] for i in scored_idx]
    d_dims = [d_dims[i] for i in scored_idx]
    case_ids = [case_ids[i] for i in scored_idx]
    pack_ids = [pack_ids[i] for i in scored_idx]
    d_counts = [d_counts[i] for i in scored_idx]

    current_env = compute_env_commit(ROOT)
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
        env_ok = (proto.get("env_commit") == current_env)
        frozen_sha = proto.get("code_sha256")
        actual_sha = compute_workspace_sha256(ws_dir)
        code_ok = bool(frozen_sha) and (actual_sha == frozen_sha)
        snaps_ok, snap_err = _verify_snapshots(rdir, proto)

        if not args.skip_integrity:
            if not env_ok:
                errors.append(f"{name}: env_commit 不匹配（评测脚本或配置在开局后发生变更）")
                continue
            if not code_ok:
                errors.append(f"{name}: code_sha256 不匹配（选手在冻结 t1 后改动了沙盒代码，成绩作废）")
                continue
            if not snaps_ok:
                errors.append(f"{name}: {snap_err}")
                continue

        # 正式拉起三轮在线迁移与三波确定性压测剧本定稿 A/B/C！
        rr = subprocess.run(
            [sys.executable, str(HERE / "score_run.py"), str(rdir), model_id, "--no-record"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if rr.returncode != 0 or not (rdir / "评分.json").exists():
            tail = (((rr.stdout or "") + "\n" + (rr.stderr or "")).strip())[-500:]
            errors.append(f"{name}: score_run.py 执行失败：{tail}")
            continue

        sc = json.loads((rdir / "评分.json").read_text(encoding="utf-8"))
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

        rows.append({
            "run": name,
            "pack_id": pid,
            "case_id": cid,
            "judge_count": j_cnt,
            "code_commit": (frozen_sha or actual_sha)[:12],
            "integrity_ok": bool(env_ok and code_ok and snaps_ok),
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
        print("汇总出榜终止，存在以下阻断项：")
        for e in errors:
            print("  !! " + e)
        return 1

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
    mWL, _ = _agg(rows, "workloadSec")
    mE2E, _ = _agg(rows, "endToEndMin")

    lines = [
        f"\n### 最终成绩 · {model_id} — {datetime.datetime.now():%Y-%m-%d %H:%M}",
        "",
        "| 运行批次 | 代码承诺 | 压测(秒) | 开发(分) | A业务(30) | B1运行(6) | B2耗时(9) | C1并发(9) | C2幂等(8) | C3回滚(8) | D1判断(11) | D2演进(10) | D3诚实(9) | 评委数 | 总分(100) | 完整性 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for r in rows:
        wl_s = f"{r['workloadSec']:.1f}" if isinstance(r.get("workloadSec"), (int, float)) else "-"
        e2e_s = f"{r['endToEndMin']:.1f}" if isinstance(r.get("endToEndMin"), (int, float)) else "-"
        lines.append(
            f"| {r['run']} | `{r['code_commit']}` | {wl_s} | {e2e_s} "
            f"| {_f2(r['A'])} | {_f2(r['B1'])} | {_f2(r['B2'])} "
            f"| {_f2(r['C1'])} | {_f2(r['C2'])} | {_f2(r['C3'])} "
            f"| {_f2(r['D1'])} | {_f2(r['D2'])} | {_f2(r['D3'])} "
            f"| {r['judge_count'] if r['judge_count'] is not None else '-'} | **{r['total']:.2f}** "
            f"| {'✓' if r['integrity_ok'] else '✗'} |"
        )
    if len(rows) > 1:
        wl_m_s = f"{mWL:.1f}" if isinstance(mWL, (int, float)) else "-"
        e2e_m_s = f"{mE2E:.1f}" if isinstance(mE2E, (int, float)) else "-"
        lines.append(
            f"| **平均** | - | {wl_m_s} | {e2e_m_s} "
            f"| {_f2(mA)} | {_f2(mB1)} | {_f2(mB2)} "
            f"| {_f2(mC1)} | {_f2(mC2)} | {_f2(mC3)} "
            f"| {_f2(mD1)} | {_f2(mD2)} | {_f2(mD3)} | - | **{mT:.2f}** | - |"
        )

    lines += [
        "",
        f"**均值 ± 极差半宽**：A {mA:.2f} ±{rA:.2f}（A1={_f2(mA1)}/7, A2={_f2(mA2)}/11, A3={_f2(mA3)}/8, A4={_f2(mA4)}/4）"
        f"｜B {mB:.2f} ±{rB:.2f}｜C {mC:.2f} ±{rC:.2f}"
        f"｜D {mD:.2f} ±{rD:.2f}｜**总分 {mT:.2f} ±{rT:.2f}**",
        "",
        f"- 模型汇总：共发现运行 {runs_total_all} 次（已出榜 {len(rows)} 次），累计采信评委评审 {judge_reviews_all} 条。",
        f"- 定稿口径：A/B/C 由 `score_run.py` 现场依次挂载三轮快照执行在线升级与三波压测计算，D 来源=`{d_source}`（聚合方式=`{d_aggregate}`）。",
    ]
    section_text = "\n".join(lines)
    print(section_text)

    if args.dry_run:
        print("\n[dry-run] 未改写排行榜与裁决留档文件。")
        return 0

    verdicts_dir.mkdir(parents=True, exist_ok=True)
    verdict_obj = {
        "version": "xiaonuo-v2.0",
        "model": model_id,
        "model_inputs": sorted(model_inputs),
        "finalized_at": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        "blind_pack_ids": sorted({r["pack_id"] for r in rows if r.get("pack_id")}),
        "review_log": str(Path(args.review_log).resolve()),
        "d_source": d_source,
        "d_aggregate": d_aggregate,
        "summary": {
            "runs_total": runs_total_all,
            "runs_scored": len(rows),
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
    verdict_path = verdicts_dir / f"{model_id}.json"
    verdict_path.write_text(json.dumps(verdict_obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    leaderboard_path.parent.mkdir(parents=True, exist_ok=True)
    if not leaderboard_path.exists():
        leaderboard_path.write_text(DEFAULT_SCORES_HEADER + "\n", encoding="utf-8")
    with leaderboard_path.open("a", encoding="utf-8") as f:
        f.write(section_text + "\n")

    try:
        review_log.append_run_event(
            "finalize",
            {"model_id": model_id, "runs_scored": len(rows), "total_mean": mT},
            log_path=args.runs_log,
        )
    except Exception:
        pass

    print(f"\n已写入裁决留档：{verdict_path} 及榜单：{leaderboard_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
