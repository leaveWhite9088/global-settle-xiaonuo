#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""独立评委盲评提交与无泄密查缺入口（judge_submit.py）。

核心纪律：
1. 默认一案一评防重：按 (pack_id, case_id, judge_id) 唯一键默认拒绝重复提交（返回退出码 2）；
2. 显式纠错通道（仅限维护/汇总侧）：仅当同时传入 --allow-overwrite 与非空 --reason 时才追加更正记录，
   并自动写入 revision、supersedes_review_id 与 overwrite_reason 审计链；
3. 无泄密只读查缺：--check-missing 仅输出该评委在当前盲评包下的已提交与待提交 case_id 清单，
   严禁输出任何分数、评语或其他评委的存在与结果。
"""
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


def _load_pack_manifest(pack_dir: Path) -> tuple[str | None, list[str], str | None]:
    manifest_path = pack_dir / "pack.json"
    if not manifest_path.exists():
        return None, [], f"找不到盲评包清单 {manifest_path}"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception as e:
        return None, [], f"读取 pack.json 异常：{e}"
    pack_id = manifest.get("pack_id")
    case_ids = [c.get("case_id") for c in (manifest.get("cases") or []) if c.get("case_id")]
    if not pack_id or not case_ids:
        return None, [], f"pack.json 缺少有效的 pack_id 或 cases（{manifest_path}）"
    return str(pack_id), [str(c) for c in case_ids], None


def main() -> int:
    ap = argparse.ArgumentParser(description="向中心评审日志追加一条匿名包 D 层盲评记录，或无泄密查询本人缺案清单")
    ap.add_argument("--pack-dir", required=True, help="评委拿到的 leaderboard/blind/<pack_id>/ 目录")
    ap.add_argument("--judge-id", required=True, help="评委唯一标识（同一评委跨包保持一致）")
    ap.add_argument("--review-log", default=str(review_log.DEFAULT_LOG))

    # 无泄密只读查缺模式
    ap.add_argument(
        "--check-missing",
        "--missing-cases",
        "--status",
        dest="check_missing",
        action="store_true",
        help="只读查缺模式：仅输出该评委在当前盲评包下的已提交与待提交 case_id 清单（零分数、零他评泄露）",
    )
    ap.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="配合 --check-missing 输出机器可读 JSON",
    )

    # 盲评提交参数（非 --check-missing 时必填）
    ap.add_argument("--case-id", default=None, help="如 case-01")
    ap.add_argument("--judge-model", default=None, help="评委所用模型或姓名")
    ap.add_argument("--D1", type=float, default=None, help="D1 歧义识别与商业判断 (0-11)")
    ap.add_argument("--D2", type=float, default=None, help="D2 规则演进与扩展分寸 (0-10)")
    ap.add_argument("--D3", type=float, default=None, help="D3 代码品味与工程诚实度 (0-9)")
    ap.add_argument("--evidence", default=None, help="至少引用 2 处具体代码/文档证据及 5 条声明核对结果")
    ap.add_argument("--note", default=None, help="必填：最强反证 / 最大工程短板说明")
    ap.add_argument("--claims-checked", default="", help="可选补充：5 条声明核对摘要")

    # 人工纠错覆盖通道（仅限维护/汇总侧使用，不面向普通评委指引暴露）
    ap.add_argument(
        "--allow-overwrite",
        "--update",
        "--supersede",
        "--rejudge",
        dest="allow_overwrite",
        action="store_true",
        help="[仅限维护/汇总侧人工纠错] 显式允许追加更正记录覆盖同一评委旧分，必须同时提供非空 --reason",
    )
    ap.add_argument(
        "--reason",
        "--overwrite-reason",
        dest="reason",
        default="",
        help="[仅限维护/汇总侧人工纠错] 配合 --allow-overwrite 使用，必填非空更正原因（如硬事实漏判、锚点修订）",
    )
    args = ap.parse_args()

    pack_dir = Path(args.pack_dir).resolve()
    pack_id, case_ids, err = _load_pack_manifest(pack_dir)
    if err or not pack_id:
        print(f"操作失败：{err}")
        return 1

    judge_id = args.judge_id.strip()
    if not judge_id:
        print("操作失败：--judge-id 不能为空")
        return 1

    if args.check_missing:
        try:
            status = review_log.list_judge_case_status(
                args.review_log,
                pack_id,
                case_ids,
                judge_id,
                judge_model=args.judge_model,
            )
        except review_log.ReviewLogError as e:
            print("查缺失败：" + str(e))
            return 1
        if args.as_json:
            print(json.dumps(status, ensure_ascii=False, indent=2))
            return 0
        sub_str = ", ".join(status["submitted_cases"]) if status["submitted_cases"] else "（无）"
        miss_str = ", ".join(status["missing_cases"]) if status["missing_cases"] else "（无，已全部提交）"
        print(f"盲评缺案查询（仅限评委 {status['judge_id']} · pack_id={status['pack_id']}）：")
        print(f"  已提交案例 ({len(status['submitted_cases'])}/{status['total_cases']}): {sub_str}")
        print(f"  待提交案例 ({len(status['missing_cases'])}/{status['total_cases']}): {miss_str}")
        print("  （安全确认：只读查缺模式仅返回本人提交状态，未输出任何分数、评语或其他评委信息。）")
        return 0

    missing_flags = [
        flag
        for flag, val in (
            ("--case-id", args.case_id),
            ("--judge-model", args.judge_model),
            ("--D1", args.D1),
            ("--D2", args.D2),
            ("--D3", args.D3),
            ("--evidence", args.evidence),
            ("--note", args.note),
        )
        if val is None
    ]
    if missing_flags:
        print("提交失败：缺少必填参数：" + ", ".join(missing_flags))
        return 1

    case_id = args.case_id.strip()
    if case_id not in case_ids:
        print(f"提交失败：case_id 无效（pack={pack_id}, case={case_id}，可用={case_ids}）")
        return 1
    if len(args.evidence.strip()) < 10:
        print("提交失败：--evidence 过短，请至少引用 2 处具体代码文件与 DECISIONS 声明核验依据。")
        return 1
    if len(args.note.strip()) < 5:
        print("提交失败：--note 不能为空，请写明该作品的“最强反证 / 最大短板”。")
        return 1

    clean_reason = (args.reason or "").strip()
    if args.allow_overwrite and not clean_reason:
        print(
            "提交被拒绝：显式纠错覆盖（--allow-overwrite）必须同时提供非空的 --reason 更正原因"
            "（如“硬事实漏判”或“锚点修订”）。"
        )
        return 1
    if clean_reason and not args.allow_overwrite:
        print("提交失败：--reason 仅可配合 --allow-overwrite 人工纠错模式使用。")
        return 1

    rec = {
        "schema_version": review_log.SCHEMA_VERSION,
        "judge_id": judge_id,
        "judge_model": args.judge_model.strip(),
        "pack_id": pack_id,
        "case_id": case_id,
        "D1": args.D1,
        "D2": args.D2,
        "D3": args.D3,
        "evidence": args.evidence.strip(),
        "note": args.note.strip(),
        "claims_checked": args.claims_checked.strip(),
    }
    try:
        saved = review_log.append_review(
            args.review_log,
            rec,
            allow_overwrite=args.allow_overwrite,
            overwrite_reason=clean_reason if args.allow_overwrite else None,
        )
    except review_log.DuplicateReviewError as e:
        print("提交被拒绝（重复评分拦截）：" + str(e))
        return 2
    except review_log.ReviewLogError as e:
        print("提交失败：" + str(e))
        return 1

    if saved.get("supersedes_review_id"):
        print("盲评人工纠错更正记录提交成功！（历史行保持不变，汇总出榜时实时采信最新记录）")
        print(
            f"  review_id={saved['review_id']}  revision={saved.get('revision')}  "
            f"supersedes={saved['supersedes_review_id']}  pack_id={saved['pack_id']}  case_id={saved['case_id']}"
        )
        print(f"  overwrite_reason={saved.get('overwrite_reason')}")
    else:
        print("盲评评分提交成功！")
        print(f"  review_id={saved['review_id']}  pack_id={saved['pack_id']}  case_id={saved['case_id']}")
    print("  （安全确认：本次提交仅执行追加写入，未读取或回显任何其他评委分数。）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
