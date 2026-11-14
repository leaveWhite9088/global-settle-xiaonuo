#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""公开基础连通性冒烟脚本（供选手在沙盒内自检契约字段拼写与服务启动）。

注意：本脚本仅覆盖最基础的单笔正常下单与查询导出路径，用于确认接口格式无误；
不代表复杂税汇、部分退款、动态变规、高并发争抢及中途故障回滚已通过。
请在沙盒内自行编写完备的业务自测用例。
"""
from __future__ import annotations

from decimal import Decimal
from pathlib import Path
import json
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

HERE = Path(__file__).resolve().parent


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _req(base_url: str, method: str, path: str, body: dict | None = None, headers: dict | None = None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    hdrs = {"Content-Type": "application/json"}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(base_url + path, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=8.0) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw)
        except Exception:
            parsed = {"raw": raw}
        return e.code, parsed


def main() -> int:
    port = _free_port()
    base_url = f"http://127.0.0.1:{port}"
    with tempfile.TemporaryDirectory(prefix="gs_public_smoke_") as tmpdir:
        db_path = Path(tmpdir) / "smoke.db"
        proc = subprocess.Popen(
            [sys.executable, str(HERE / "app.py"), "--host", "127.0.0.1", "--port", str(port), "--db", str(db_path)],
            cwd=str(HERE),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            ready = False
            for _ in range(40):
                try:
                    code, data = _req(base_url, "GET", "/health")
                    if code == 200 and data.get("status") == "ok":
                        ready = True
                        break
                except Exception:
                    time.sleep(0.15)
            if not ready:
                print("[FAIL] 服务未能在预期时间内启动并通过 /health 检查")
                return 1

            code, data = _req(base_url, "POST", "/admin/reset", {})
            assert code == 200 and data.get("reset") is True, f"/admin/reset 失败: {code} {data}"

            # 1. 注册最简四级组织树
            orgs = [
                ("HQ", "HQ", None),
                ("AGENT_SG_01", "AGENT", "HQ"),
                ("MERCH_SG_01", "MERCHANT", "AGENT_SG_01"),
                ("STORE_SG_01", "STORE", "MERCH_SG_01"),
            ]
            for idx, (nid, ntype, pid) in enumerate(orgs, 1):
                code, resp = _req(base_url, "POST", "/api/v1/orgs/upsert", {
                    "change_id": f"SMK_ORG_{idx}",
                    "node_id": nid,
                    "node_type": ntype,
                    "parent_id": pid,
                    "country": "SG",
                    "effective_from": "2026-01-01T00:00:00Z",
                    "recorded_at": "2026-01-01T00:00:00Z",
                })
                if code == 501:
                    print("[NOT_IMPLEMENTED] 业务接口尚未实现（返回 HTTP 501）。完成编码后再运行本脚本验收连通性。")
                    return 1
                assert code == 200 and resp.get("ok") is True, f"orgs/upsert 失败: {code} {resp}"

            # 2. 发布一条基础国家结算规则
            code, resp = _req(base_url, "POST", "/api/v1/rules/publish", {
                "rule_id": "SMK_RULE_SG_V1",
                "country": "SG",
                "settlement_currency": "SGD",
                "currency_decimals": 2,
                "effective_from": "2026-01-01T00:00:00Z",
                "effective_to": None,
                "published_at": "2026-01-01T00:00:00Z",
                "tax_mode": "EXCLUSIVE",
                "tax_rate": "0.09",
                "commission_tiers": [
                    {"min_gmv": "0.00", "max_gmv": None, "platform_rate": "0.15", "agent_rate": "0.05"}
                ],
                "annual_rebate_tiers": [],
                "ext_config": {},
            })
            assert code == 200 and resp.get("ok") is True, f"rules/publish 失败: {code} {resp}"

            # 3. 灌入一笔无优惠券基础订单并核对五方加总守恒
            code, resp = _req(base_url, "POST", "/api/v1/events/order", {
                "event_id": "SMK_EVT_01",
                "channel": "APP",
                "order_id": "SMK_ORD_01",
                "country": "SG",
                "store_id": "STORE_SG_01",
                "order_currency": "SGD",
                "items_subtotal": "100.00",
                "tax_charged": "9.00",
                "coupons": [],
                "delivery_pricing": {
                    "customer_delivery_fee": "6.00",
                    "rider_base_fee": "6.00",
                    "distance_surcharge": "0.00",
                    "weather_surcharge": "0.00",
                    "night_surcharge": "0.00",
                },
                "customer_paid": "115.00",
                "fx_rate": None,
                "ordered_at": "2026-01-10T12:00:00Z",
                "settled_at": "2026-01-10T12:30:00Z",
                "recorded_at": "2026-01-10T12:30:05Z",
            })
            assert code == 200 and resp.get("ok") is True, f"events/order 失败: {code} {resp}"
            splits = resp.get("splits") or {}
            for k in ("customer_paid", "merchant_net", "platform_net", "agent_net", "rider_net", "tax_amount"):
                assert k in splits and isinstance(splits[k], str), f"splits 缺少字符串字段 {k}: {splits}"
            total = sum(Decimal(splits[k]) for k in ("merchant_net", "platform_net", "agent_net", "rider_net", "tax_amount"))
            assert total == Decimal("115.00"), f"分账不守恒: 五方之和 {total} != 115.00"

            # 4. 核对余额查询、订单解释与全量快照字段结构
            code, bal = _req(
                base_url,
                "GET",
                "/api/v1/accounts/MERCH_SG_01/balance?currency=SGD",
                headers={"X-Actor-Id": "MERCH_SG_01"},
            )
            assert code == 200 and Decimal(bal["available_balance"]) == Decimal("80.00"), f"余额查询异常: {code} {bal}"

            code, exp = _req(
                base_url,
                "GET",
                "/api/v1/orders/SMK_ORD_01/explain",
                headers={"X-Actor-Id": "AGENT_SG_01"},
            )
            assert code == 200 and "net_splits" in exp and "ledger_entries" in exp, f"explain 结构异常: {code} {exp}"

            code, snap = _req(base_url, "GET", "/api/v1/audit/snapshot", headers={"X-Actor-Id": "HQ"})
            assert code == 200 and "SMK_ORD_01" in (snap.get("orders") or {}), f"snapshot 结构异常: {code} {snap}"

            print("[PASS] 公开基础连通性冒烟测试全部通过！契约路径与核心返回字段格式核验正确。")
            return 0
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=3.0)
            except Exception:
                proc.kill()


if __name__ == "__main__":
    raise SystemExit(main())
