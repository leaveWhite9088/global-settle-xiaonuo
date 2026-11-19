# -*- coding: utf-8 -*-
"""客观分独立缓存与双指纹防篡改核验模块（xiaonuo-v2.0 · objective_cache.py）。

核心安全与缓存契约：
1. 客观分与盲评分物理分离存储：
   - 官方已定稿客观分独立存储于 `leaderboard/objective-cache/<run_name>.json`（同时同步只读副本至 `runs/<run_name>/评分.json`），
     严禁混入任何 D 层盲评字段（D/D1/D2/D3）；
   - 盲评打分独立存储于中心追加日志 `leaderboard/reviews.jsonl`，绝不缓存盲评结果。
2. 双指纹防篡改缓存校验：
   - `scoring_sha256`：当前评分配置（`configs/benchmark.json`）与全部客观评分脚本的联合 SHA-256；
   - `deliverable_sha256`：该局冻结交付物（终局 `workspace/`、历史轮次 `snapshots/round*` 及冻结计时元数据）的联合 SHA-256；
   - `objective_digest`：对核心 A/B/C 得分明细与上述两项指纹计算的防篡改完整性摘要。
3. 复用与失效策略：
   - 仅当官方缓存存在、完整性摘要合法、`scored_at >= end_iso`（晚于打包冻结点），且 `scoring_sha256` 与 `deliverable_sha256`
     均与当前实测一致时，直接复用已定稿客观分；
   - 新增运行、评分标准/脚本更新或交付物变动时自动失效重算；若检测到人为涂改已定稿分值则直接拦截报错。
"""
from __future__ import annotations

from pathlib import Path
import datetime
import hashlib
import json

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent

TASK_CONTRACT_FILES = (
    "tools/next_round.py",
    "src/sandbox_template/TASK.md",
    "src/sandbox_template/CONTRACT.md",
    "src/stages/round2/TASK_ROUND2.md",
    "src/stages/round2/CONTRACT_ROUND2.md",
    "src/stages/round3/TASK_ROUND3.md",
    "src/stages/round3/CONTRACT_ROUND3.md",
)

SCORING_FINGERPRINT_FILES = (
    "configs/benchmark.json",
    "src/scoring/metrics.py",
    "src/scoring/workload.py",
    "src/scoring/score_run.py",
    "src/scoring/objective_cache.py",
)

FORBIDDEN_BLIND_KEYS = frozenset({
    "D",
    "D1",
    "D2",
    "D3",
    "D_detail",
    "D_review",
    "judge_count",
    "judge_reviews",
})

CORE_SCORE_KEYS = (
    "version",
    "not_implemented",
    "service_healthy",
    "A_outcome",
    "A_detail",
    "B_efficiency",
    "B_detail",
    "C_quality",
    "C_detail",
    "C_levels",
    "total_objective_70",
    "t0_source",
    "endToEndSeconds",
    "b2_reliable",
)

SKIP_WORKSPACE_DIRS = {"__pycache__", ".pytest_cache", ".git", ".mypy_cache"}
SKIP_WORKSPACE_SUFFIXES = {
    ".db", ".db-wal", ".db-shm", ".db-journal",
    ".sqlite", ".sqlite3", ".pyc", ".pyo", ".log", ".tmp",
}


def parse_iso_epoch(iso_str: str | None) -> float | None:
    if not iso_str or not isinstance(iso_str, str):
        return None
    try:
        return datetime.datetime.fromisoformat(iso_str.strip().replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


def compute_files_sha256(root: Path, rel_paths: tuple[str, ...]) -> str:
    """对一组仓库相对路径文件计算归一化换行后的联合 SHA-256。"""
    h = hashlib.sha256()
    for rel in rel_paths:
        p = root / rel
        h.update(rel.encode("utf-8") + b"\0")
        if p.exists():
            norm = p.read_bytes().replace(b"\r\n", b"\n")
            h.update(hashlib.sha256(norm).digest())
        else:
            h.update(b"MISSING")
    return h.hexdigest()


def compute_scoring_sha256(root: Path = ROOT) -> str:
    """计算当前评分配置与客观评分脚本的整体指纹哈希。"""
    return compute_files_sha256(root, SCORING_FINGERPRINT_FILES)


def compute_task_commit(root: Path = ROOT) -> str:
    """计算题目与阶段契约文件的整体哈希。"""
    return compute_files_sha256(root, TASK_CONTRACT_FILES)


def compute_workspace_sha256(workspace_dir: Path) -> str:
    """对沙盒源码与说明文档计算确定性哈希（忽略数据库与缓存日志）。"""
    h = hashlib.sha256()
    files = []
    for p in workspace_dir.rglob("*"):
        if not p.is_file():
            continue
        if any(part in SKIP_WORKSPACE_DIRS for part in p.relative_to(workspace_dir).parts):
            continue
        if p.suffix.lower() in SKIP_WORKSPACE_SUFFIXES:
            continue
        files.append(p)
    for p in sorted(files, key=lambda x: x.relative_to(workspace_dir).as_posix()):
        rel = p.relative_to(workspace_dir).as_posix()
        norm = p.read_bytes().replace(b"\r\n", b"\n")
        h.update(rel.encode("utf-8") + b"\0" + hashlib.sha256(norm).digest() + b"\n")
    return h.hexdigest()


def verify_frozen_deliverable(run_dir: Path, proto: dict) -> tuple[bool, str]:
    """核验某局运行是否已完成打包冻结且终局代码与各轮历史快照均未被篡改。"""
    timing = proto.get("timing") or {}
    if proto.get("status") != "packed" and not timing.get("end_iso"):
        return False, "该运行尚未执行 judge_pack.py 冻结交付物与结束计时 t1"

    ws_dir = run_dir / "workspace"
    if not ws_dir.is_dir():
        return False, "缺少 workspace/ 目录"

    frozen_sha = proto.get("code_sha256")
    if not frozen_sha:
        return False, "protocol.json 缺少冻结代码哈希 code_sha256"

    actual_sha = compute_workspace_sha256(ws_dir)
    if actual_sha != frozen_sha:
        return False, f"code_sha256 不匹配（选手在冻结 t1 后改动了沙盒代码：期望 {frozen_sha[:12]}，实际 {actual_sha[:12]}）"

    snaps = proto.get("round_snapshots") or {}
    for rk, meta in sorted(snaps.items()):
        expected = (meta or {}).get("sha256") or (meta or {}).get("code_sha256")
        if not expected:
            continue
        rel = (meta or {}).get("snapshot_rel") or f"snapshots/{rk}"
        sdir = run_dir / rel
        if not sdir.is_dir():
            return False, f"缺少已登记的历史轮次快照目录 {rel}"
        actual_snap = compute_workspace_sha256(sdir)
        if actual_snap != expected:
            return False, f"历史轮次快照 {rel} 哈希被篡改（期望 {expected[:12]}，实际 {actual_snap[:12]}）"

    return True, ""


def compute_deliverable_sha256(
    run_dir: Path,
    proto: dict | None = None,
    entry_file: str = "app.py",
) -> tuple[str, dict]:
    """根据磁盘实测的终局沙盒、三轮历史快照与冻结计时参数计算该局交付物整体指纹。"""
    proto = proto or {}
    ws_dir = run_dir / "workspace"
    if ws_dir.is_dir():
        code_sha = compute_workspace_sha256(ws_dir)
        round_hashes: dict[str, str] = {}
        snaps_root = run_dir / "snapshots"
        snap_names = set((proto.get("round_snapshots") or {}).keys()) | {"round1", "round2", "round3"}
        for rk in sorted(snap_names):
            sdir = snaps_root / rk
            if sdir.is_dir() and any(p.is_file() for p in sdir.rglob("*")):
                round_hashes[rk] = compute_workspace_sha256(sdir)
        has_s1 = ((snaps_root / "round1") / entry_file).exists()
        has_s2 = ((snaps_root / "round2") / entry_file).exists()
        missing_round_snapshots = bool((run_dir / "protocol.json").exists() and not (has_s1 and has_s2))
    else:
        code_sha = compute_workspace_sha256(run_dir)
        round_hashes = {}
        missing_round_snapshots = False

    timing = dict(proto.get("timing") or {})
    e2e_sec = timing.get("endToEndSeconds")
    if e2e_sec is None and timing.get("t0_iso") and timing.get("end_iso"):
        t0_ep = parse_iso_epoch(timing.get("t0_iso"))
        t1_ep = parse_iso_epoch(timing.get("end_iso"))
        if t0_ep is not None and t1_ep is not None:
            e2e_sec = max(0.0, round(t1_ep - t0_ep, 2))
    if isinstance(e2e_sec, (int, float)):
        e2e_sec = round(float(e2e_sec), 2)

    detail = {
        "code_sha256": code_sha,
        "round_snapshots_sha256": round_hashes,
        "missing_round_snapshots": missing_round_snapshots,
        "timing": {
            "t0_iso": timing.get("t0_iso"),
            "end_iso": timing.get("end_iso"),
            "endToEndSeconds": e2e_sec,
            "t0_source": timing.get("t0_source", "unknown"),
        },
    }
    canonical = json.dumps(detail, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest(), detail


def compute_objective_digest(scores: dict, scoring_sha256: str, deliverable_sha256: str) -> str:
    """对客观分核心字段与两项校验指纹计算防篡改摘要。"""
    core = {k: scores.get(k) for k in CORE_SCORE_KEYS}
    payload = {
        "scoring_sha256": scoring_sha256,
        "deliverable_sha256": deliverable_sha256,
        "core": core,
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def stamp_objective_scores(
    scores: dict,
    *,
    scoring_sha256: str,
    deliverable_sha256: str,
    deliverable_detail: dict,
    official_finalized: bool,
    scored_at: str,
) -> dict:
    """为客观评分结果注入双校验指纹与防篡改摘要，并确保绝不混入盲评字段。"""
    out = {k: v for k, v in scores.items() if k not in FORBIDDEN_BLIND_KEYS}
    digest = compute_objective_digest(out, scoring_sha256, deliverable_sha256)
    out["official_finalized"] = bool(official_finalized)
    out["scored_at"] = scored_at
    out["scoring_sha256"] = scoring_sha256
    out["deliverable_sha256"] = deliverable_sha256
    out["fingerprints"] = {
        "scoring_sha256": scoring_sha256,
        "deliverable_sha256": deliverable_sha256,
        "code_sha256": deliverable_detail.get("code_sha256"),
        "round_snapshots_sha256": deliverable_detail.get("round_snapshots_sha256") or {},
    }
    out["objective_digest"] = digest
    return out


def verify_objective_record(scores: dict, proto: dict | None = None) -> tuple[bool, str]:
    """独立校验单份已定稿客观分记录的字段隔离性、算术一致性、时间戳顺序与防篡改摘要。"""
    if not isinstance(scores, dict):
        return False, "客观分内容不是合法 JSON 对象"

    mixed_blind = sorted(FORBIDDEN_BLIND_KEYS.intersection(scores.keys()))
    if mixed_blind:
        return False, f"客观分文件违规混入盲评字段：{mixed_blind}"

    if not scores.get("official_finalized"):
        return False, "非官方定稿客观分记录（official_finalized != true）"

    scoring_sha = scores.get("scoring_sha256")
    deliverable_sha = scores.get("deliverable_sha256")
    digest = scores.get("objective_digest")
    scored_at = scores.get("scored_at")
    if not all(isinstance(x, str) and x.strip() for x in (scoring_sha, deliverable_sha, digest, scored_at)):
        return False, "缺少校验指纹或摘要字段（scoring_sha256 / deliverable_sha256 / objective_digest / scored_at）"

    expected_digest = compute_objective_digest(scores, scoring_sha, deliverable_sha)
    if digest != expected_digest:
        return False, "客观分防篡改摘要（objective_digest）不匹配，疑似人为修改了得分或指纹"

    try:
        a_val = float(scores.get("A_outcome") or 0.0)
        b_val = float(scores.get("B_efficiency") or 0.0)
        c_val = float(scores.get("C_quality") or 0.0)
        tot_val = float(scores.get("total_objective_70") or 0.0)
    except (TypeError, ValueError):
        return False, "客观分数值字段非法"

    if abs(round(a_val + b_val + c_val, 2) - round(tot_val, 2)) > 0.01:
        return False, "客观分分项之和与 total_objective_70 不一致"

    if proto:
        end_iso = (proto.get("timing") or {}).get("end_iso")
        end_ep = parse_iso_epoch(end_iso)
        scored_ep = parse_iso_epoch(scored_at)
        if end_ep is not None:
            if scored_ep is None:
                return False, "客观分 scored_at 时间格式非法"
            # 允许同秒级落盘（scored_ep + 1.0 >= end_ep），拦截选手交卷前预生成的伪造分数
            if scored_ep + 1.0 < end_ep:
                return False, f"客观分生成时间（{scored_at}）早于选手打包冻结点（{end_iso}），属违规预生成得分"

    return True, ""


def write_objective_cache_file(cache_file: Path, *, run_name: str, model_id: str, scores: dict) -> None:
    """将已定稿客观分写入独立于选手目录的官方缓存文件。"""
    cache_file.parent.mkdir(parents=True, exist_ok=True)
    cache_payload = {
        "schema_version": 1,
        "run_name": run_name,
        "model_id": model_id,
        "cached_at": scores.get("scored_at"),
        "scoring_sha256": scores.get("scoring_sha256"),
        "deliverable_sha256": scores.get("deliverable_sha256"),
        "objective_digest": scores.get("objective_digest"),
        "scores": scores,
    }
    tmp_path = cache_file.with_suffix(cache_file.suffix + ".tmp")
    tmp_path.write_text(json.dumps(cache_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp_path.replace(cache_file)


def inspect_objective_cache(
    run_dir: Path,
    proto: dict,
    cache_file: Path,
    *,
    expected_scoring_sha: str,
    expected_deliverable_sha: str,
) -> tuple[str, dict | str]:
    """检查某局是否可安全复用已定稿客观分缓存。

    返回值 `(status, detail)`：
      - `("hit", scores_dict)`：两项指纹与完整性摘要全部通过，直接复用客观分；
      - `("miss", reason_str)`：新增运行、旧版无指纹记录、评分配置/脚本变更或交付物变更，需重跑客观评测；
      - `("tampered", error_str)`：检测到人为篡改得分文件或违规混入盲评数据，必须阻断报错。
    """
    run_score_path = run_dir / "评分.json"
    run_sc = None
    if run_score_path.exists():
        try:
            run_sc = json.loads(run_score_path.read_text(encoding="utf-8"))
        except Exception as e:
            return "tampered", f"运行目录 评分.json 损坏无法解析：{e}"
        if isinstance(run_sc, dict) and (
            run_sc.get("official_finalized")
            or "objective_digest" in run_sc
            or "scoring_sha256" in run_sc
            or FORBIDDEN_BLIND_KEYS.intersection(run_sc.keys())
        ):
            ok, err = verify_objective_record(run_sc, proto=proto)
            if not ok:
                return "tampered", f"运行目录 评分.json 校验未通过：{err}"

    if not cache_file.exists():
        return "miss", "首次客观评测（尚无官方客观分缓存）"

    try:
        cache_obj = json.loads(cache_file.read_text(encoding="utf-8"))
    except Exception as e:
        return "tampered", f"官方客观分缓存文件损坏无法解析（{cache_file.name}）：{e}"

    scores = (cache_obj or {}).get("scores")
    ok, err = verify_objective_record(scores, proto=proto)
    if not ok:
        return "tampered", f"官方客观分缓存（{cache_file.name}）校验未通过：{err}"

    if (
        cache_obj.get("scoring_sha256") != scores.get("scoring_sha256")
        or cache_obj.get("deliverable_sha256") != scores.get("deliverable_sha256")
        or cache_obj.get("objective_digest") != scores.get("objective_digest")
    ):
        return "tampered", f"官方客观分缓存（{cache_file.name}）外层指纹与内层摘要不一致"

    if isinstance(run_sc, dict) and run_sc.get("official_finalized"):
        if (
            run_sc.get("scoring_sha256") == scores.get("scoring_sha256")
            and run_sc.get("deliverable_sha256") == scores.get("deliverable_sha256")
            and run_sc.get("objective_digest") != scores.get("objective_digest")
        ):
            return "tampered", "运行目录 评分.json 与官方客观分缓存摘要不一致（疑似篡改运行目录得分）"

    if scores.get("scoring_sha256") != expected_scoring_sha:
        return "miss", "评分配置或客观评分脚本已更新（scoring_sha256 变更）"

    if scores.get("deliverable_sha256") != expected_deliverable_sha:
        return "miss", "该局冻结交付物或计时快照已更新（deliverable_sha256 变更）"

    # 若运行目录缺失副本或仍为旧版无指纹文件，自动回填同步已核验的官方客观分副本
    if not isinstance(run_sc, dict) or run_sc.get("objective_digest") != scores.get("objective_digest"):
        run_score_path.write_text(json.dumps(scores, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    return "hit", scores
