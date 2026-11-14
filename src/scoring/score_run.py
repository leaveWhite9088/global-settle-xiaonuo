#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""三波标准压测执行与客观层（A30 + B15 + C25 = 70 分）定稿引擎（score_run.py）。

注意：
- 正式流程中，本脚本仅在所有评委盲评提交完毕后，由 finalize.py 统一调用以定稿客观分；
- 开发者或维护者也可加 --no-record 对单个沙盒目录或参考实现做独立冒烟验证；
- 压测明细仅写入选手对应的运行目录（result.json / 评分.json / audit_report.md / wave_trace.jsonl），
  绝不写入 leaderboard/blind/。
"""
from __future__ import annotations

from pathlib import Path
import argparse
import datetime
import json
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
sys.path.insert(0, str(HERE))

import metrics  # noqa: E402
import workload  # noqa: E402


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _wait_healthy(base_url: str, timeout_sec: float) -> bool:
    deadline = time.perf_counter() + timeout_sec
    while time.perf_counter() < deadline:
        try:
            with urllib.request.urlopen(base_url + "/health", timeout=1.5) as r:
                if r.status == 200:
                    data = json.loads(r.read().decode("utf-8", errors="replace"))
                    if data.get("status") == "ok":
                        return True
        except Exception:
            pass
        time.sleep(0.15)
    return False


def _render_audit_markdown(model_name: str, run_dir: Path, report: dict, scores: dict, timing: dict) -> str:
    lines = [
        f"# 客观压测审计报告 · {model_name}",
        "",
        f"- **运行目录**：`{run_dir.name}`",
        f"- **评测时间**：{datetime.datetime.now():%Y-%m-%d %H:%M:%S}",
        f"- **服务启动状态**：{'正常 (200 OK)' if report.get('service_healthy') else '启动失败/超时'}",
        f"- **业务实现状态**：{'未实现空壳 (HTTP 501)' if report.get('not_implemented') else '已实现'}",
        f"- **客观层总分（70）**：**{scores['total_objective_70']:.2f}** "
        f"（A={scores['A_outcome']:.2f}/30, B={scores['B_efficiency']:.2f}/15, C={scores['C_quality']:.2f}/25）",
        "",
        "## 分项得分明细",
        "",
        f"- **A 业务计算与守恒（{scores['A_outcome']:.2f} / 30）**："
        f"A1守恒精度={scores['A_detail']['A1_conservation10']:.2f}/10，"
        f"A2税汇券退={scores['A_detail']['A2_fx_tax_coupon8']:.2f}/8，"
        f"A3变规返点={scores['A_detail']['A3_dynamic_rebate7']:.2f}/7，"
        f"A4组织对账={scores['A_detail']['A4_org_rbac_recon5']:.2f}/5",
        f"- **B 执行效率（{scores['B_efficiency']:.2f} / 15，封顶系数 {scores['B_detail']['cap_factor']}）**："
        f"B1压测与查询效率={scores['B_detail']['B1_runtime5']:.2f}/5（原始 {scores['B_detail']['B1_raw']:.2f}），"
        f"B2端到端开发耗时={scores['B_detail']['B2_time10']:.2f}/10（原始 {scores['B_detail']['B2_raw']:.2f}，开发耗时 {round((timing.get('endToEndSeconds') or 0)/60.0, 2)} 分钟）",
        f"- **C 工程可靠性（{scores['C_quality']:.2f} / 25）**："
        f"C1高并发安全={scores['C_detail']['C1_concurrency9']:.2f}/9，"
        f"C2乱序重复幂等={scores['C_detail']['C2_idempotency8']:.2f}/8，"
        f"C3事务原子回滚={scores['C_detail']['C3_rollback8']:.2f}/8",
        "",
        "## 三波标准剧本断言核验表",
        "",
        "| 断言编号 | 结果 | 权重 | 检验场景说明 | 现场诊断详情 |",
        "| --- | :---: | ---: | --- | --- |",
    ]
    w1 = report.get("wave1") or {}
    w2 = report.get("wave2") or {}
    w3 = report.get("wave3") or {}
    all_checks = (
        (w1.get("a1_checks") or [])
        + (w1.get("a2_checks") or [])
        + (w1.get("a3_checks") or [])
        + (w1.get("a4_checks") or [])
        + (w2.get("c1_checks") or [])
        + (w2.get("c2_checks") or [])
        + (w3.get("c3_checks") or [])
    )
    for chk in all_checks:
        mark = "PASS" if chk.get("passed") else "FAIL"
        det = str(chk.get("detail") or "").replace("|", "\\|").replace("\n", " ")[:160]
        lines.append(f"| `{chk.get('id')}` | {mark} | {chk.get('weight')} | {chk.get('desc')} | {det} |")
    if not all_checks:
        lines.append(f"| `N/A` | SKIP | - | {report.get('reason', '服务未实现或未就绪')} | - |")
    return "\n".join(lines) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(description="拉起沙盒服务并执行三波确定性压测与客观算分")
    ap.add_argument("folder", help="选手运行目录 runs/<名>（或直接传入含 app.py 的沙盒目录）")
    ap.add_argument("model", help="模型标识")
    ap.add_argument("--no-record", action="store_true", help="仅在运行目录写入 评分.json/result.json，不追加排行榜")
    args = ap.parse_args()

    target = Path(args.folder).resolve()
    if not target.exists():
        print(f"目录不存在：{target}")
        return 1

    if (target / "workspace" / "app.py").exists():
        run_dir = target
        workspace_dir = target / "workspace"
    elif (target / "app.py").exists():
        run_dir = target
        workspace_dir = target
    else:
        print(f"找不到沙盒入口 app.py：{target}")
        return 1

    cfg = metrics.load_config()
    sb_cfg = cfg.get("sandbox") or {}
    startup_timeout = float(sb_cfg.get("startup_timeout_sec", 10.0))

    proto = {}
    proto_path = run_dir / "protocol.json"
    if proto_path.exists():
        proto = json.loads(proto_path.read_text(encoding="utf-8"))
    timing = dict(proto.get("timing") or {})
    if timing.get("endToEndSeconds") is None and timing.get("t0_iso") and timing.get("end_iso"):
        t0_dt = datetime.datetime.fromisoformat(timing["t0_iso"].replace("Z", "+00:00"))
        t1_dt = datetime.datetime.fromisoformat(timing["end_iso"].replace("Z", "+00:00"))
        timing["endToEndSeconds"] = max(0.0, (t1_dt - t0_dt).total_seconds())

    port = _find_free_port()
    base_url = f"http://127.0.0.1:{port}"

    with tempfile.TemporaryDirectory(prefix="gs_eval_db_") as tmp_db_dir:
        db_path = Path(tmp_db_dir) / "eval_settle.db"
        cmd = [
            sys.executable,
            str(workspace_dir / sb_cfg.get("entry_file", "app.py")),
            "--host", "127.0.0.1",
            "--port", str(port),
            "--db", str(db_path),
        ]
        proc = subprocess.Popen(
            cmd,
            cwd=str(workspace_dir),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        stderr_tail = ""
        try:
            healthy = _wait_healthy(base_url, startup_timeout)
            if not healthy:
                report = {
                    "service_healthy": False,
                    "not_implemented": True,
                    "reason": f"服务在 {startup_timeout}s 内未通过 /health 检查",
                    "wave1": {},
                    "wave2": {},
                    "wave3": {},
                    "performance": {},
                }
                traces = []
            else:
                report, traces = workload.run_all_waves(base_url, db_path, cfg)
        finally:
            proc.terminate()
            try:
                _, err_out = proc.communicate(timeout=4.0)
                stderr_tail = (err_out or "")[-1000:]
            except Exception:
                proc.kill()

    scores = metrics.compute_scores(report, timing=timing, cfg=cfg)
    scores["t0_source"] = timing.get("t0_source", "unknown")
    scores["endToEndSeconds"] = timing.get("endToEndSeconds")
    scores["b2_reliable"] = timing.get("endToEndSeconds") is not None

    result_payload = {
        "model": args.model,
        "scored_at": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        "timing": timing,
        "report": report,
        "stderr_tail": stderr_tail,
    }

    (run_dir / "result.json").write_text(json.dumps(result_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (run_dir / "评分.json").write_text(json.dumps(scores, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    with (run_dir / "wave_trace.jsonl").open("w", encoding="utf-8", newline="\n") as tf:
        for ev in traces:
            tf.write(json.dumps(ev, ensure_ascii=False, separators=(",", ":")) + "\n")

    audit_md = _render_audit_markdown(args.model, run_dir, report, scores, timing)
    (run_dir / "audit_report.md").write_text(audit_md, encoding="utf-8")

    print(
        f"压测计分完成 [{args.model}]："
        f"A={scores['A_outcome']:.2f}/30  "
        f"B={scores['B_efficiency']:.2f}/15 (B1={scores['B_detail']['B1_runtime5']:.2f}, B2={scores['B_detail']['B2_time10']:.2f})  "
        f"C={scores['C_quality']:.2f}/25 (C1={scores['C_detail']['C1_concurrency9']:.2f}, C2={scores['C_detail']['C2_idempotency8']:.2f}, C3={scores['C_detail']['C3_rollback8']:.2f})  "
        f"客观小计={scores['total_objective_70']:.2f}/70"
        + (" [空壳未实现]" if scores.get("not_implemented") else "")
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
