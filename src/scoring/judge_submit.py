#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""独立评委盲评提交入口（judge_submit.py）：只校验并追加到中心评审日志，绝不读取或回显其他评委分数。"""
from __future__ import annotations

from pathlib import Path
import argparse
import json
import sys

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import review_log  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description="向中心评审日志追加一条匿名包 D 层盲评记录")
    ap.add_argument("--pack-dir", required=True, help="评委拿到的 leaderboard/blind/<pack_id>/ 目录")
    ap.add_argument("--case-id", required=True, help="如 case-01")
    ap.add_argument("--judge-id", required=True, help="评委唯一标识（同一评委跨包保持一致）")
    ap.add_argument("--judge-model", required=True, help="评委所用模型或姓名")
    ap.add_argument("--D1", type=float, required=True, help="D1 歧义识别与商业判断 (0-11)")
    ap.add_argument("--D2", type=float, required=True, help="D2 规则演进与扩展分寸 (0-10)")
    ap.add_argument("--D3", type=float, required=True, help="D3 代码品味与工程诚实度 (0-9)")
    ap.add_argument("--evidence", required=True, help="至少引用 2 处具体代码/文档证据及 5 条声明核对结果")
    ap.add_argument("--note", required=True, help="必填：最强反证 / 最大工程短板说明")
    ap.add_argument("--claims-checked", default="", help="可选补充：5 条声明核对摘要")
    ap.add_argument("--review-log", default=str(review_log.DEFAULT_LOG))
    ap.add_argument(
        "--update",
        "--supersede",
        "--rejudge",
        dest="update",
        action="store_true",
        help="重评更正模式：追加最新盲评打分以覆盖同一评委对该 case 的历史打分（汇总出榜时实时生效）",
    )
    args = ap.parse_args()

    pack_dir = Path(args.pack_dir).resolve()
    manifest_path = pack_dir / "pack.json"
    if not manifest_path.exists():
        print(f"提交失败：找不到盲评包清单 {manifest_path}")
        return 1
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception as e:
        print(f"提交失败：读取 pack.json 异常：{e}")
        return 1

    pack_id = manifest.get("pack_id")
    case_ids = [c.get("case_id") for c in (manifest.get("cases") or []) if c.get("case_id")]
    if not pack_id or args.case_id not in case_ids:
        print(f"提交失败：pack_id 或 case_id 无效（pack={pack_id}, case={args.case_id}，可用={case_ids}）")
        return 1
    if len(args.evidence.strip()) < 10:
        print("提交失败：--evidence 过短，请至少引用 2 处具体代码文件与 DECISIONS 声明核验依据。")
        return 1
    if len(args.note.strip()) < 5:
        print("提交失败：--note 不能为空，请写明该作品的“最强反证 / 最大短板”。")
        return 1

    rec = {
        "schema_version": review_log.SCHEMA_VERSION,
        "judge_id": args.judge_id.strip(),
        "judge_model": args.judge_model.strip(),
        "pack_id": pack_id,
        "case_id": args.case_id.strip(),
        "D1": args.D1,
        "D2": args.D2,
        "D3": args.D3,
        "evidence": args.evidence.strip(),
        "note": args.note.strip(),
        "claims_checked": args.claims_checked.strip(),
    }
    try:
        saved = review_log.append_review(args.review_log, rec, reject_duplicate=not args.update)
    except review_log.DuplicateReviewError as e:
        print("提交被拒绝：" + str(e))
        return 2
    except review_log.ReviewLogError as e:
        print("提交失败：" + str(e))
        return 1

    if saved.get("supersedes_review_id"):
        print("盲评重评更新提交成功！（汇总出榜时将实时采信最新记录，无需重跑客观压测）")
        print(
            f"  review_id={saved['review_id']}  revision={saved.get('revision')}  "
            f"supersedes={saved['supersedes_review_id']}  pack_id={saved['pack_id']}  case_id={saved['case_id']}"
        )
    else:
        print("盲评评分提交成功！")
        print(f"  review_id={saved['review_id']}  pack_id={saved['pack_id']}  case_id={saved['case_id']}")
    print("  （安全确认：本次提交仅执行追加写入，未读取或回显任何其他评委分数。）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
