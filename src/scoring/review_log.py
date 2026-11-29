# -*- coding: utf-8 -*-
"""中心化、追加式盲评日志（leaderboard/reviews.jsonl）与运行台账读写工具。"""
from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
import datetime
import json
import os
import re
import statistics
import time
import uuid

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
DEFAULT_LOG = Path(os.environ.get("GS_REVIEW_LOG") or (ROOT / "leaderboard" / "reviews.jsonl"))
DEFAULT_RUNS_LOG = Path(os.environ.get("GS_RUNS_LOG") or (ROOT / "leaderboard" / "runs_log.jsonl"))

SCHEMA_VERSION = 1
REQUIRED = (
    "schema_version",
    "review_id",
    "created_at",
    "judge_id",
    "judge_model",
    "pack_id",
    "case_id",
    "D1",
    "D2",
    "D3",
)
D_RANGES = {
    "D1": (0.0, 11.0),
    "D2": (0.0, 10.0),
    "D3": (0.0, 9.0),
}


class ReviewLogError(Exception):
    """评审日志校验或读写异常。"""


class DuplicateReviewError(ReviewLogError):
    """同一评委对同一匿名包 case 重复提交异常。"""


@contextmanager
def file_lock(target_path: Path, timeout: float = 15.0):
    """基于原子排他锁文件的跨进程写入保护。"""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = target_path.with_suffix(target_path.suffix + ".lock")
    deadline = time.time() + timeout
    fd = None
    while True:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            break
        except FileExistsError:
            if time.time() > deadline:
                raise ReviewLogError(f"日志文件锁定超时：{lock_path}")
            time.sleep(0.05)
    try:
        yield
    finally:
        if fd is not None:
            os.close(fd)
        try:
            lock_path.unlink()
        except FileNotFoundError:
            pass


def validate_review(rec: dict) -> bool:
    if not isinstance(rec, dict):
        raise ReviewLogError("评审记录必须是 JSON 对象")
    missing = [k for k in REQUIRED if k not in rec]
    if missing:
        raise ReviewLogError("评审记录缺少字段: " + ", ".join(missing))
    if int(rec.get("schema_version", 0)) != SCHEMA_VERSION:
        raise ReviewLogError(f"schema_version 必须是 {SCHEMA_VERSION}")
    for k in ("review_id", "created_at", "judge_id", "judge_model", "pack_id", "case_id"):
        if not isinstance(rec.get(k), str) or not rec[k].strip():
            raise ReviewLogError(f"{k} 必须是非空字符串")
    for k, (lo, hi) in D_RANGES.items():
        v = rec.get(k)
        if not isinstance(v, (int, float)) or isinstance(v, bool) or not (lo <= float(v) <= hi):
            raise ReviewLogError(f"{k} 必须在 [{lo}, {hi}] 范围内")
    return True


def read_reviews(log_path: str | Path | None = None) -> list[dict]:
    path = Path(log_path or DEFAULT_LOG)
    if not path.exists():
        return []
    out = []
    for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except Exception as e:
            raise ReviewLogError(f"{path}:{lineno}: 非法 JSON：{e}") from e
        try:
            validate_review(rec)
        except ReviewLogError as e:
            raise ReviewLogError(f"{path}:{lineno}: {e}") from e
        out.append(rec)
    return out


def _created_epoch(iso_str: str | None) -> float:
    if not iso_str or not isinstance(iso_str, str):
        return 0.0
    try:
        return datetime.datetime.fromisoformat(iso_str.strip().replace("Z", "+00:00")).timestamp()
    except Exception:
        return 0.0


_DATE_STAMP_RE = re.compile(r"(?<!\d)(?:19|20)\d{6}(?!\d)")
_ROLE_CN_RE = re.compile(r"(?:评委|评审)")
_ROLE_EN_EDGE_START_RE = re.compile(r"^(?:judge|reviewer|blind)[\s\-_.:/]*")
_ROLE_EN_EDGE_END_RE = re.compile(r"[\s\-_.:/]*(?:judge|reviewer|blind)$")
_ROLE_EN_BOUNDARY_RE = re.compile(r"(?<![a-z])(?:judge|reviewer|blind)(?![a-z])")
_VERSION_SEG_RE = re.compile(r"\d+(?:\.\d+)*")
_HUMAN_MODEL_KEYWORDS = frozenset({
    "human",
    "manual",
    "person",
    "expert",
    "staff",
    "reviewer",
    "人工",
    "人类",
    "专家",
    "评审员",
})


def canonical_judge_fingerprint(raw: str | None) -> str:
    """将评委标识或模型名归一化为宽容指纹：小写、去角色前后缀、去 8 位日期戳，提取字母骨架 + 排序版本号/数字段。"""
    text = (raw or "").strip().lower()
    if not text:
        return ""
    cleaned = _DATE_STAMP_RE.sub(" ", text)
    cleaned = _ROLE_CN_RE.sub(" ", cleaned)
    prev = None
    while prev != cleaned:
        prev = cleaned
        cleaned = _ROLE_EN_EDGE_START_RE.sub("", cleaned.strip())
        cleaned = _ROLE_EN_EDGE_END_RE.sub("", cleaned.strip())
    cleaned = _ROLE_EN_BOUNDARY_RE.sub(" ", cleaned)

    versions = sorted(_VERSION_SEG_RE.findall(cleaned))
    letters = "".join(ch for ch in cleaned if ch.isalpha())
    if not letters and not versions:
        fallback = "".join(ch for ch in text if ch.isalnum())
        return fallback
    return f"{letters}#{','.join(versions)}"


def is_human_judge_model(judge_model: str | None) -> bool:
    """判断评委模型字段是否表示人工评委（人工评委不做模型名归一合并，避免误伤不同人类评委）。"""
    text = (judge_model or "").strip().lower()
    if not text:
        return True
    tokens = [tok for tok in re.split(r"[\s\-_.:/()（）]+", text) if tok]
    if any(tok in _HUMAN_MODEL_KEYWORDS for tok in tokens):
        return True
    return any(kw in text for kw in ("人工", "人类", "专家", "评审员"))


def same_judge_identity(
    judge_id_a: str | None,
    judge_model_a: str | None,
    judge_id_b: str | None,
    judge_model_b: str | None,
) -> bool:
    """判断两条评审信息是否属于同一逻辑评委：比对归一化评委标识，并同步比对非人工评委的归一化模型名。"""
    fp_id_a = canonical_judge_fingerprint(judge_id_a)
    fp_id_b = canonical_judge_fingerprint(judge_id_b)
    if fp_id_a and fp_id_b and fp_id_a == fp_id_b:
        return True
    if not is_human_judge_model(judge_model_a) and not is_human_judge_model(judge_model_b):
        fp_m_a = canonical_judge_fingerprint(judge_model_a)
        fp_m_b = canonical_judge_fingerprint(judge_model_b)
        if fp_m_a and fp_m_b and fp_m_a == fp_m_b:
            return True
    return False


def dedupe_latest(reviews: list[dict]) -> tuple[list[dict], int]:
    """同一 (pack_id, case_id) 内按宽容评委身份（含非人工模型名归一）去重，仅保留最新生效的一条。"""
    groups_by_case: dict[tuple[str, str], list[tuple[tuple[float, int], dict]]] = {}
    for idx, rec in enumerate(reviews):
        case_key = (rec["pack_id"], rec["case_id"])
        rank = (_created_epoch(rec.get("created_at")), idx)
        case_groups = groups_by_case.setdefault(case_key, [])
        matched_indices = [
            gi
            for gi, (_, rep) in enumerate(case_groups)
            if same_judge_identity(
                rec.get("judge_id"),
                rec.get("judge_model"),
                rep.get("judge_id"),
                rep.get("judge_model"),
            )
        ]
        if not matched_indices:
            case_groups.append((rank, rec))
        else:
            best_rank, best_rec = rank, rec
            for gi in matched_indices:
                r_old, rec_old = case_groups[gi]
                if r_old > best_rank:
                    best_rank, best_rec = r_old, rec_old
            primary = matched_indices[0]
            case_groups[primary] = (best_rank, best_rec)
            for gi in reversed(matched_indices[1:]):
                case_groups.pop(gi)

    kept = [pair[1] for case_groups in groups_by_case.values() for pair in case_groups]
    return kept, len(reviews) - len(kept)


def aggregate_reviews(reviews: list[dict], mode: str = "mean") -> list[dict]:
    """按 (pack_id, case_id) 聚合多位评委的 D1/D2/D3 评分。"""
    if mode not in ("mean", "median"):
        raise ReviewLogError("mode 只能是 mean 或 median")
    groups: dict[tuple[str, str], list[dict]] = {}
    for rec in reviews:
        groups.setdefault((rec["pack_id"], rec["case_id"]), []).append(rec)
    out = []
    for (pack_id, case_id), items in sorted(groups.items()):
        dims = {}
        for dim in ("D1", "D2", "D3"):
            vals = [float(x[dim]) for x in items]
            dims[dim] = round(statistics.mean(vals) if mode == "mean" else statistics.median(vals), 2)
        out.append({
            "pack_id": pack_id,
            "case_id": case_id,
            "judge_count": len(items),
            "D1": dims["D1"],
            "D2": dims["D2"],
            "D3": dims["D3"],
            "D": round(dims["D1"] + dims["D2"] + dims["D3"], 2),
            "review_ids": [x.get("review_id") for x in items],
            "judges": [
                {
                    "judge_id": x.get("judge_id"),
                    "judge_model": x.get("judge_model"),
                    "created_at": x.get("created_at"),
                    "D1": x.get("D1"),
                    "D2": x.get("D2"),
                    "D3": x.get("D3"),
                    "claims_checked": x.get("claims_checked", ""),
                }
                for x in items
            ],
        })
    return out


def list_judge_case_status(
    log_path: str | Path | None,
    pack_id: str,
    case_ids: list[str],
    judge_id: str,
    judge_model: str | None = None,
) -> dict:
    """只读查缺：仅返回指定评委在指定匿名包下的已提交与未提交 case_id 清单，严禁暴露任何分数、评语或其他评委信息。"""
    pid = (pack_id or "").strip()
    jid = (judge_id or "").strip()
    if not pid or not jid:
        raise ReviewLogError("pack_id 与 judge_id 不能为空")
    ordered_cases = [str(c).strip() for c in case_ids if str(c).strip()]
    case_set = set(ordered_cases)
    submitted_set: set[str] = set()
    for rec in read_reviews(log_path):
        if rec.get("pack_id") != pid or rec.get("case_id") not in case_set:
            continue
        if same_judge_identity(jid, judge_model, rec.get("judge_id"), rec.get("judge_model")):
            submitted_set.add(rec["case_id"])
    submitted = [cid for cid in ordered_cases if cid in submitted_set]
    missing = [cid for cid in ordered_cases if cid not in submitted_set]
    return {
        "pack_id": pid,
        "judge_id": jid,
        "total_cases": len(ordered_cases),
        "submitted_cases": submitted,
        "missing_cases": missing,
        "complete": len(missing) == 0,
    }


def append_review(
    log_path: str | Path | None,
    record: dict,
    reject_duplicate: bool = True,
    *,
    allow_overwrite: bool | None = None,
    overwrite_reason: str | None = None,
) -> dict:
    """原子追加单条评审记录。

    默认按 (pack_id, case_id, judge_id) 严格执行「一案一评」防重；
    仅当显式开启 allow_overwrite=True（或 reject_duplicate=False）且提供非空更正原因时，
    才允许追加更正记录，并自动写入 revision、supersedes_review_id 与 overwrite_reason 审计字段。
    """
    path = Path(log_path or DEFAULT_LOG)
    rec = dict(record)
    rec.setdefault("schema_version", SCHEMA_VERSION)
    rec.setdefault("review_id", str(uuid.uuid4()))
    rec.setdefault("created_at", datetime.datetime.now().astimezone().isoformat(timespec="seconds"))
    rec["D1"] = round(float(rec["D1"]), 2)
    rec["D2"] = round(float(rec["D2"]), 2)
    rec["D3"] = round(float(rec["D3"]), 2)
    rec["total"] = round(rec["D1"] + rec["D2"] + rec["D3"], 2)
    validate_review(rec)

    overwrite_allowed = (not reject_duplicate) if allow_overwrite is None else bool(allow_overwrite)
    raw_reason = overwrite_reason if overwrite_reason is not None else rec.get("overwrite_reason")
    clean_reason = str(raw_reason).strip() if isinstance(raw_reason, str) else ""

    with file_lock(path):
        existing = read_reviews(path)
        prior_same_judge = [
            x
            for x in existing
            if x["pack_id"] == rec["pack_id"]
            and x["case_id"] == rec["case_id"]
            and same_judge_identity(
                rec.get("judge_id"),
                rec.get("judge_model"),
                x.get("judge_id"),
                x.get("judge_model"),
            )
        ]
        if prior_same_judge:
            if not overwrite_allowed:
                prev_id = prior_same_judge[-1].get("review_id", "")
                raise DuplicateReviewError(
                    f"该评委（{rec['judge_id']}）已提交过 pack={rec['pack_id']} case={rec['case_id']}"
                    f"（已有记录 review_id={prev_id}）。正常流程严格执行一评委一案一评；"
                    "如需降低主观波动请引入其他模型家族的新评委取均值，切勿同评委重复打分。"
                )
            if not clean_reason:
                raise ReviewLogError(
                    "显式纠错覆盖必须提供非空的更正原因（overwrite_reason / --reason），"
                    "如“硬事实漏判”或“锚点修订”。"
                )
            rec["revision"] = len(prior_same_judge) + 1
            rec["supersedes_review_id"] = prior_same_judge[-1].get("review_id")
            rec["overwrite_reason"] = clean_reason
        else:
            rec["revision"] = 1
            rec.pop("overwrite_reason", None)
            rec.pop("supersedes_review_id", None)
        with path.open("a", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")
            f.flush()
            os.fsync(f.fileno())
    return rec


def append_run_event(event_type: str, payload: dict, log_path: str | Path | None = None) -> dict:
    """向 leaderboard/runs_log.jsonl 追加运行生命周期审计记录（start / pack / finalize）。"""
    path = Path(log_path or DEFAULT_RUNS_LOG)
    entry = {
        "event_id": str(uuid.uuid4()),
        "timestamp": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        "event_type": event_type,
        **payload,
    }
    with file_lock(path):
        with path.open("a", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n")
            f.flush()
            os.fsync(f.fileno())
    return entry
