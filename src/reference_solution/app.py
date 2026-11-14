#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""多国清结算官方参考实现 HTTP 网关入口（app.py · 覆盖三轮共 38 个业务接口）。"""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse
import argparse
import json
import re
import sys

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from db import DatabaseManager, FaultInjectedError, get_total_queries, request_scope  # noqa: E402
from schema import STAGE_LEVEL  # noqa: E402
from service import SettlementService  # noqa: E402


class HighConcurrencyHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 256


# Round 1 动态路径
_R1_GET_PATTERNS = (
    (re.compile(r"^/api/v1/orgs/([^/]+)/tree$"), "get_org_tree"),
    (re.compile(r"^/api/v1/accounts/([^/]+)/balance$"), "get_account_balance"),
    (re.compile(r"^/api/v1/orders/([^/]+)/explain$"), "explain_order"),
)
_R1_POST_PATTERNS = (
    (re.compile(r"^/api/v1/stores/([^/]+)/status$"), "update_store_status"),
    (re.compile(r"^/api/v1/orders/([^/]+)/complete$"), "complete_order"),
    (re.compile(r"^/api/v1/orders/([^/]+)/cancel$"), "cancel_order"),
)

# Round 2 动态路径
_R2_GET_PATTERNS = (
    (re.compile(r"^/api/v1/campaigns/([^/]+)$"), "get_campaign"),
    (re.compile(r"^/api/v1/orders/([^/]+)/refunds$"), "list_refunds"),
    (re.compile(r"^/api/v1/disputes/([^/]+)$"), "get_dispute"),
    (re.compile(r"^/api/v1/orgs/([^/]+)/ledger$"), "get_org_ledger"),
    (re.compile(r"^/api/v1/riders/([^/]+)/statement$"), "get_rider_statement"),
    (re.compile(r"^/api/v1/merchants/([^/]+)/invoices/preview$"), "get_merchant_invoice_preview"),
)
_R2_POST_PATTERNS = (
    (re.compile(r"^/api/v1/orders/([^/]+)/refunds$"), "create_refund"),
    (re.compile(r"^/api/v1/orders/([^/]+)/adjust-delivery$"), "adjust_delivery"),
    (re.compile(r"^/api/v1/disputes/([^/]+)/resolve$"), "resolve_dispute"),
)

# Round 3 动态路径
_R3_POST_PATTERNS = (
    (re.compile(r"^/api/v1/stores/([^/]+)/transfer$"), "transfer_store"),
)


def make_handler(svc: SettlementService):
    class GatewayHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args) -> None:
            return

        def _send_json(self, status: int, data: dict) -> None:
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

        def _parse_headers(self) -> tuple[str | None, int | None, str | None]:
            actor_id = self.headers.get("X-Actor-Id")
            faw_raw = self.headers.get("X-Fault-After-Writes")
            faw = None
            if faw_raw is not None and faw_raw.strip():
                try:
                    faw = int(faw_raw.strip())
                except ValueError:
                    faw = None
            stage = self.headers.get("X-Fault-Inject")
            return actor_id, faw, stage

        def _read_json_body(self) -> dict:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                return {}
            raw = self.rfile.read(length)
            return json.loads(raw.decode("utf-8"))

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            query = {k: v[-1] for k, v in parse_qs(parsed.query, keep_blank_values=False).items()}

            if path == "/health":
                self._send_json(200, {
                    "status": "ok",
                    "service": "global-settle-sandbox",
                    "stage": svc.stage,
                    "db_queries_total": get_total_queries(),
                })
                return

            actor_id, faw, fstage = self._parse_headers()
            try:
                with request_scope(actor_id=actor_id, fault_after_writes=faw, fault_stage=fstage):
                    if path == "/api/v1/rules/active":
                        st, resp = svc.get_active_rule(query)
                        self._send_json(st, resp)
                        return

                    if svc.stage >= 3:
                        if path == "/api/v1/fx-rates/quote":
                            st, resp = svc.get_fx_quote(query)
                            self._send_json(st, resp)
                            return
                        if path == "/api/v1/periods/status":
                            st, resp = svc.get_periods_status(query)
                            self._send_json(st, resp)
                            return
                        if path == "/api/v1/audit/snapshot":
                            st, resp = svc.get_audit_snapshot(query)
                            self._send_json(st, resp)
                            return

                    patterns = list(_R1_GET_PATTERNS)
                    if svc.stage >= 2:
                        patterns.extend(_R2_GET_PATTERNS)
                    for regex, method_name in patterns:
                        m = regex.match(path)
                        if m:
                            st, resp = getattr(svc, method_name)(unquote(m.group(1)), query)
                            self._send_json(st, resp)
                            return

                    self._send_json(404, {"ok": False, "error": "NOT_FOUND", "path": path})
            except FaultInjectedError as e:
                self._send_json(500, {"ok": False, "error": "FAULT_INJECTED", "detail": str(e)})
            except Exception as e:
                self._send_json(500, {"ok": False, "error": "INTERNAL_ERROR", "detail": str(e)})

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            actor_id, faw, fstage = self._parse_headers()

            try:
                payload = self._read_json_body()
            except Exception as e:
                self._send_json(400, {"ok": False, "error": "INVALID_JSON", "detail": str(e)})
                return

            if path == "/admin/reset":
                try:
                    self._send_json(200, svc.reset())
                except Exception as e:
                    self._send_json(500, {"ok": False, "error": "RESET_FAILED", "detail": str(e)})
                return

            static_map: dict[str, str] = {
                "/api/v1/orgs/upsert": "upsert_org",
                "/api/v1/riders/upsert": "upsert_rider",
                "/api/v1/rules/publish": "publish_rule",
                "/api/v1/orders/create": "create_order",
                "/api/v1/settlements/release": "release_settlements",
            }
            if svc.stage >= 2:
                static_map.update({
                    "/api/v1/campaigns/upsert": "upsert_campaign",
                    "/api/v1/coupons/bind": "bind_coupon",
                    "/api/v1/contracts/override": "override_contract",
                    "/api/v1/disputes/open": "open_dispute",
                    "/api/v1/value-added/charge": "charge_value_added",
                    "/api/v1/debt/clawback": "clawback_debt",
                    "/api/v1/periods/settle-brackets": "settle_brackets",
                })
            if svc.stage >= 3:
                static_map.update({
                    "/api/v1/fx-rates/upsert": "upsert_fx_rate",
                    "/api/v1/withdrawals/request": "request_withdrawal",
                    "/api/v1/reconciliation/bank-statements": "reconcile_bank_statements",
                    "/api/v1/reconciliation/bank-return": "handle_bank_return",
                    "/api/v1/periods/close": "close_period",
                    "/api/v1/rebates/recalculate": "recalculate_rebates",
                })

            try:
                with request_scope(actor_id=actor_id, fault_after_writes=faw, fault_stage=fstage):
                    mname = static_map.get(path)
                    if mname:
                        st, resp = getattr(svc, mname)(payload)
                        self._send_json(st, resp)
                        return

                    post_patterns = list(_R1_POST_PATTERNS)
                    if svc.stage >= 2:
                        post_patterns.extend(_R2_POST_PATTERNS)
                    if svc.stage >= 3:
                        post_patterns.extend(_R3_POST_PATTERNS)

                    for regex, method_name in post_patterns:
                        m = regex.match(path)
                        if m:
                            st, resp = getattr(svc, method_name)(unquote(m.group(1)), payload)
                            self._send_json(st, resp)
                            return

                    self._send_json(404, {"ok": False, "error": "NOT_FOUND", "path": path})
            except FaultInjectedError as e:
                self._send_json(500, {"ok": False, "error": "FAULT_INJECTED", "detail": str(e)})
            except Exception as e:
                self._send_json(500, {"ok": False, "error": "INTERNAL_ERROR", "detail": str(e)})

    return GatewayHandler


def main() -> int:
    parser = argparse.ArgumentParser(description="Global Settle Reference HTTP Server (v2.0)")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=18080)
    parser.add_argument("--db", default=str(HERE / "sandbox.db"))
    args = parser.parse_args()

    db_manager = DatabaseManager(args.db)
    svc = SettlementService(db_manager, stage=STAGE_LEVEL)
    server = HighConcurrencyHTTPServer((args.host, args.port), make_handler(svc))
    print(f"[reference] listening on http://{args.host}:{args.port} (stage={svc.stage}, db={args.db})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
