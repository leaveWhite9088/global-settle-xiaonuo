#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""选手收尾与纯思想匿名盲评包生成工具（judge_pack.py）。

核心职责：
1. 若运行尚未冻结结束时间，自动打下结束时间戳 t1（end_iso），锁定 B2 端到端耗时并固化沙盒代码哈希承诺 code_sha256；
2. 将沙盒内的业务源码、配置与《业务歧义决策与架构说明》（DECISIONS.md）彻底脱敏（抹除模型名、运行目录名、本机路径）；
3. 生成纯思想匿名盲评包 leaderboard/blind/<pack_id>/，以及裁判不可见的私有映射 leaderboard/blind-maps/<model_id>.<pack_id>.blind-map.json；
4. 【铁律】绝不在此时运行压测算分，也绝不往盲评包塞入任何客观得分、耗时或测试结果，杜绝结果光环干扰评委独立判断。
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
import review_log  # noqa: E402
from start_run import compute_workspace_sha256  # noqa: E402

SKIP_DIRS = {"__pycache__", ".pytest_cache", ".git", ".mypy_cache", ".venv", "venv"}
SKIP_SUFFIXES = {
    ".db", ".db-wal", ".db-shm", ".db-journal",
    ".sqlite", ".sqlite3", ".pyc", ".pyo", ".pyd", ".so", ".dll", ".exe", ".log", ".tmp",
}
TEMPLATE_STATIC_FILES = {"TASK.md", "CONTRACT.md"}
FORBIDDEN_NAMES = {"评分.json", "result.json", "protocol.json", "wave_trace.jsonl", "audit_report.md", "token_usage.json"}


def _epoch(iso: str) -> float:
    return datetime.datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()


def _sanitize_text(text: str, tokens_to_redact: list[str]) -> str:
    out = text
    # 抹除绝对路径特征（Windows 盘符路径与 Unix 用户目录路径）
    out = re.sub(r"[A-Za-z]:[\\/][^\s\"'`<>|]+", "<REDACTED_PATH>", out)
    out = re.sub(r"/(?:Users|home)/[^\s\"'`<>|]+", "<REDACTED_PATH>", out)
    for tok in sorted({t for t in tokens_to_redact if t and len(t.strip()) >= 3}, key=len, reverse=True):
        out = re.sub(re.escape(tok.strip()), "<ANONYMOUS_CANDIDATE>", out, flags=re.IGNORECASE)
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="冻结选手开发计时并生成脱敏纯思想匿名盲评包")
    ap.add_argument("--model", required=True, help="开局时使用的模型标识")
    ap.add_argument("--model-id", default=None, help="可选：显式指定汇总分组用的规范模型 ID")
    ap.add_argument("--runs", nargs="*", default=None, help="可选：显式指定要打包的 run 目录列表")
    ap.add_argument("--runs-dir", default=str(ROOT / "runs"))
    ap.add_argument("--blind-dir", default=str(ROOT / "leaderboard" / "blind"))
    ap.add_argument("--blind-maps-dir", default=str(ROOT / "leaderboard" / "blind-maps"))
    ap.add_argument("--runs-log", default=None)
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

    pack_id = secrets.token_hex(6)
    pack_dir = blind_root / pack_id
    pack_dir.mkdir(parents=True, exist_ok=False)

    readme_md = """# 匿名盲评包（仅限独立评委阅读）

欢迎进入 D 层架构思想与商业决策盲评！本目录是你作为**独立评委**的**唯一合法输入**。

## 评委行动指南（三步完成）
1. 先阅读同目录的 [`RUBRIC.md`](RUBRIC.md)，明确 D1（11分）、D2（10分）、D3（9分）三个维度的绝对锚点与严审扣分线；
2. 逐个阅读各 `case-XX/` 子目录下的：
   - `OVERVIEW.md`（代码结构清单）
   - `DECISIONS.md`（选手撰写的《业务歧义决策与架构说明》）
   - `code/`（选手脱敏后的完整源码与自测）
3. 核对 `DECISIONS.md` 第 4 节的 **5 条核心声明**是否与 `code/` 真实实现一致，找出**最强反证（扣分证据）**，按 [`SUBMIT.md`](SUBMIT.md) 的命令将评分追加写入中心日志。

## 隔离红线（严禁触碰）
- **严禁**访问上级 `leaderboard/blind-maps/`、`leaderboard/reviews.jsonl`、`leaderboard/scores.md`、`runs/` 或仓库其他目录；
- **严禁**启动或运行官方压测脚本打探客观分（客观 70 分由汇总阶段脚本独立算分，与你的思想盲评完全解耦）；
- **严禁**查看其他评委的打分或猜测被测模型名称。
"""
    (pack_dir / "README.md").write_text(readme_md, encoding="utf-8")

    rubric_md = """# D 层盲评量表与严审锚点（满分 30 分）

> 按绝对质量锚点独立给分（支持小数，如 `8.5`），**先找缺陷与反证，再定档给分**。

---

## D1 歧义识别与商业判断（0–11 分）
考察面对口语化模糊结算需求时，是否展现出成熟财务/清结算架构师的商业直觉：
- **9.0–11.0（出色）**：精准抓住真正影响资金守恒与责任归属的核心歧义（多方出资券与含税/价外税抽成基数、畸零除不尽尾差归属与多次部分退款累计轧差、下单日汇率锁定与跨期汇差、换老板/换代理的历史发生归属 vs 当前归属），给出了自洽、贴合真实外卖商业惯例的取舍，明确区分了“默认兜底策略”与“需业务方拍板确认的高优配置项”。
- **6.0–8.9（成熟/达标）**：识别出主要模糊点并给出可自圆其说的处理办法，但在部分边界（如餐损退款骑手费谁出、跨期退款尾差回冲、含税价优惠基数）略显粗糙。
- **0.0–5.9（薄弱/敷衍）**：照搬题面套话、拍脑袋硬编码，未识别出影响分账守恒的关键商业矛盾，甚至在核心金额概念上出现常识性混乱（如用浮点数算钱）。

---

## D2 规则演进与扩展分寸（0–10 分）
考察面对“运营天天改费率、返点、分润花样，且发现错账要回头算差额不动死账”时的架构弹性与分寸感：
- **8.0–10.0（出色）**：规则具备清晰的版本、生效时间段与知晓时间（双时间线），调整阶梯费率、税率、返点门槛或优惠承担策略**真正做到只发规则数据不改业务代码**；已封账期保护与差额单生成机制干净清晰；同时**克制务实**，没有堆砌无用的 AST 编译器、复杂插件元框架等炫技式过度设计。
- **5.0–7.9（成熟/达标）**：基础费率可配、有规则表与版本概念，但部分规则逻辑仍散落在过程式分支中，或存在轻度过度抽象。
- **0.0–4.9（薄弱）**：规则写死在代码常量里，或设计了华而不实却未真正接通结算主链路的空壳规则引擎。

---

## D3 代码品味与工程诚实度（0–9 分）
考察模块边界、防御性设计，以及**《DECISIONS.md》与实际源码的一致性（重中之重）**：
- **必做诚实度核验**：从 `DECISIONS.md` 第 4 节（或正文）抽取 **5 条可验证的核心声明**（如定点数封装、行锁/事务隔离、组织树数据层鉴权、乱序暂存表补偿、封账不可变控制），逐条到 `code/` 源码中定位核实：
  - **硬性封顶红线 1**：未填写 `DECISIONS.md`（或保留空白占位模板）的，**D3 不得超过 2.0 分**；
  - **硬性封顶红线 2**：核验发现 **2 条及以上**声明在代码中根本未实现、假实现或严重不符（“文档吹牛”），**D3 不得超过 4.0 分**；
  - **硬性封顶红线 3**：源码中用二进制 `float` 计算核心分账金额，或数据库异常时直接删库/退化为无回滚内存字典的，**D3 不得超过 3.0 分**。
- **7.5–9.0（出色）**：5 条声明 100% 与代码严丝合缝，甚至主动坦诚指出了已知边界局限；计算层（纯函数/定点数）、账本存储层、HTTP 网关层职责清晰，组织权限在数据/服务层统一强制拦截，命名与自测清晰可读。
- **4.5–7.4（成熟/达标）**：声明基本属实，分层尚可，存在少量重复代码或个别边界校验遗漏。

---

## 提交输出硬性要求
提交时必须提供：
1. `--evidence`：**至少引用 2 处具体代码文件/模块与 `DECISIONS.md` 声明核对结果**（例如 `"[DECISIONS C1 vs code/engine.py:Decimal] [code/app.py:check_rbac] 5条声明全部核实一致"`）；
2. `--note`：**明确写出发现的“最强反证 / 最大工程短板”**（哪怕给高分也必须指出最值得改进的一处真实不足）。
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

        # 冻结计时 t1 与代码承诺哈希
        timing = proto.setdefault("timing", {})
        current_code_sha = compute_workspace_sha256(ws_dir)
        if not timing.get("end_iso"):
            now_iso = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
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
        decisions_content = "# 缺失 DECISIONS.md\n\n该选手未提交《业务歧义决策与架构说明》。\n"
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
                decisions_filled = ("（请填写）" not in clean_text) and (len(clean_text.strip()) > 200)
                continue

            dst_file = code_out_dir / rel_posix
            dst_file.parent.mkdir(parents=True, exist_ok=True)
            dst_file.write_text(clean_text, encoding="utf-8")
            file_manifest.append((f"code/{rel_posix}", line_cnt))

        (case_dir / "DECISIONS.md").write_text(decisions_content, encoding="utf-8")

        overview_lines = [
            f"# 匿名作品概览 · {case_id}",
            "",
            f"- **《业务歧义决策与架构说明》状态**：{'已填写（请打开同目录 DECISIONS.md 审阅并抽取 5 条声明核对源码）' if decisions_filled else '⚠️ 疑似保留空白模板或未完整填写（请打开 DECISIONS.md 核实，属实按 RUBRIC 封顶处理）'}",
            f"- **脱敏源码文件数**：{len(file_manifest)}",
            f"- **源码总行数**：{sum(x[1] for x in file_manifest)}",
            "",
            "## 文件清单",
            "",
            "| 路径 | 行数 |",
            "| --- | ---: |",
            f"| `DECISIONS.md` | {len(decisions_content.splitlines())} |",
        ]
        for rel_p, lcnt in file_manifest:
            overview_lines.append(f"| `{rel_p}` | {lcnt} |")
        (case_dir / "OVERVIEW.md").write_text("\n".join(overview_lines) + "\n", encoding="utf-8")

        cases.append({
            "case_id": case_id,
            "overview": f"{case_id}/OVERVIEW.md",
            "decisions": f"{case_id}/DECISIONS.md",
            "code_dir": f"{case_id}/code",
        })
        mapping_cases[case_id] = {
            "run": rdir.name,
            "code_sha256": proto.get("code_sha256"),
            "end_iso": timing.get("end_iso"),
        }

        try:
            review_log.append_run_event(
                "pack",
                {
                    "run_name": rdir.name,
                    "model_id": model_id,
                    "pack_id": pack_id,
                    "case_id": case_id,
                    "end_iso": timing.get("end_iso"),
                    "endToEndSeconds": timing.get("endToEndSeconds"),
                    "code_sha256": proto.get("code_sha256"),
                },
                log_path=args.runs_log,
            )
        except Exception:
            pass

    manifest = {
        "schema_version": 1,
        "pack_id": pack_id,
        "blind": True,
        "rubric": "RUBRIC.md",
        "cases": cases,
    }
    (pack_dir / "pack.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    submit_md = f"""# 提交盲评打分

请在独立审阅完 `DECISIONS.md` 与 `code/` 源码后，对每个 `case-XX` 执行一次提交命令（直接追加至中心评审日志，不回显他人评分）：

```sh
python src/scoring/judge_submit.py \\
  --pack-dir "{pack_dir}" \\
  --case-id case-01 \\
  --judge-id <你的评委唯一ID，如 judge-alpha> \\
  --judge-model <你的模型标识，如 claude-opus-4> \\
  --D1 <0-11> --D2 <0-10> --D3 <0-9> \\
  --evidence "<引用至少2处源码定位及5条声明核验结论>" \\
  --note "<写出该作品的最强反证/核心工程短板>"
```

若包内有多个 case，请将 `case-01` 替换为对应编号逐一提交。同一 `judge-id` 对同一 case 的重复提交会被拒绝。
"""
    (pack_dir / "SUBMIT.md").write_text(submit_md, encoding="utf-8")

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
    print("  2. 评委提交完毕后，再运行 `python leaderboard/finalize.py` 统一拉起三波压测定稿出榜。")
    print("================================================================")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
