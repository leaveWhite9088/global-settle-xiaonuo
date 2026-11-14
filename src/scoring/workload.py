# -*- coding: utf-8 -*-
"""xiaonuo-v2.0 三轮在线平滑迁移与三波高耦合压测剧本引擎（workload.py）。

核心评测维度：
- Wave 1（三阶段挂载同一 SQLite 库在线升级，不执行 reset）：
  - Stage 1（Round 1 快照）：#01–#12 四级组织隔离、门店营业门禁、多品类含税/价外税、金牌骑手加成、分阶段取消餐损矩阵、乱序完单与 T+N 担保释放；
  - Stage 2（Round 2 快照直接挂载 Stage 1 库）：验证老单零损存活与老单新退/新争议 + #13–#28 三方预算券、专属协议覆盖、超额累进分段与退单跨阶梯回补、三次不整除退满归零、争议罚没/增值费进总账、穿仓欠款主动追偿与多维报表；
  - Stage 3（Round 3 终局挂载 Stage 1+2 库）：验证全量零回退 + #29–#38 汇率点差、双模式门店并购过户（CLEAN_CUTOFF vs ASSUME_LIABILITIES）、提现欠款拦截、银行水单含费核销与子集凑单、退汇扣费入总账、全年封账不可变与无 target_period 跨期追溯重算、全量双时间线快照守恒扫描 + 规模放大探针（B1）；
- Wave 2（高并发三资金池争抢与多阶段全逆序风暴，C1 + C2）：
  - 30 路并发抢活动预算上限、28 路并发提现防超扣、并发退款+争议冻结+提现交叉竞争；
  - 三阶段全逆序事件流（先退单→再完单→最后建单；先到银行水单→后提现）与并发重复风暴幂等收敛；
- Wave 3（五条多步跨表写链路中途故障注入与原子回滚，C3）：
  - 注入 X-Fault-After-Writes: 1 及原子批次异常明细，逐项核验零半截脏数据残留且干净重试 100% 恢复。
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from decimal import Decimal, InvalidOperation
from pathlib import Path
import json
import re
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request

DECIMAL_STR_RE = re.compile(r"^-?\d+(?:\.\d+)?$")


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class SandboxProcess:
    """管理单个轮次沙盒 HTTP 子进程的启动、健康探针与干净停机（刷盘关闭 SQLite WAL）。"""

    def __init__(self, code_dir: Path, db_path: Path, entry_file: str = "app.py", timeout_sec: float = 12.0) -> None:
        self.code_dir = code_dir
        self.db_path = db_path
        self.entry_file = entry_file
        self.timeout_sec = timeout_sec
        self.port = _free_port()
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.proc: subprocess.Popen | None = None
        self.stderr_tail = ""

    def start(self) -> bool:
        entry = self.code_dir / self.entry_file
        if not entry.exists():
            self.stderr_tail = f"入口文件不存在: {entry}"
            return False
        self.proc = subprocess.Popen(
            [
                sys.executable,
                str(entry),
                "--host",
                "127.0.0.1",
                "--port",
                str(self.port),
                "--db",
                str(self.db_path),
            ],
            cwd=str(self.code_dir),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        deadline = time.perf_counter() + self.timeout_sec
        while time.perf_counter() < deadline:
            if self.proc.poll() is not None:
                break
            try:
                with urllib.request.urlopen(self.base_url + "/health", timeout=1.5) as r:
                    if r.status == 200:
                        body = json.loads(r.read().decode("utf-8", errors="replace"))
                        if body.get("status") == "ok":
                            return True
            except Exception:
                pass
            time.sleep(0.15)
        self.stop()
        return False

    def stop(self) -> None:
        if self.proc is None:
            return
        if self.proc.poll() is None:
            self.proc.terminate()
        try:
            _, err = self.proc.communicate(timeout=4.0)
            self.stderr_tail = (err or "")[-1000:]
        except Exception:
            try:
                self.proc.kill()
            except Exception:
                pass
        self.proc = None


class HttpClient:
    def __init__(self, base_url: str, timeout: float, traces: list[dict]) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.traces = traces
        self.request_count = 0

    def switch_base_url(self, new_base_url: str) -> None:
        self.base_url = new_base_url.rstrip("/")

    def req(
        self,
        method: str,
        path: str,
        body: dict | None = None,
        headers: dict[str, str] | None = None,
        wave: str = "w1",
        record_trace: bool = True,
    ) -> tuple[int, dict, float]:
        url = self.base_url + path
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        hdrs = {"Content-Type": "application/json; charset=utf-8", "Connection": "close"}
        if headers:
            hdrs.update(headers)
        req_obj = urllib.request.Request(url, data=data, headers=hdrs, method=method)
        t0 = time.perf_counter()
        status = 0
        resp_json: dict = {}
        try:
            with urllib.request.urlopen(req_obj, timeout=self.timeout) as resp:
                status = resp.status
                raw = resp.read().decode("utf-8", errors="replace")
                resp_json = json.loads(raw) if raw.strip().startswith("{") else {"raw": raw}
        except urllib.error.HTTPError as e:
            status = e.code
            raw = e.read().decode("utf-8", errors="replace") if e.fp else ""
            try:
                resp_json = json.loads(raw) if raw.strip().startswith("{") else {"raw": raw}
            except Exception:
                resp_json = {"raw": raw}
        except Exception as e:
            status = 599
            resp_json = {"ok": False, "error": f"NETWORK_ERROR: {e}"}
        dt = time.perf_counter() - t0
        self.request_count += 1
        if record_trace:
            self.traces.append({
                "wave": wave,
                "method": method,
                "path": path,
                "status": status,
                "ms": round(dt * 1000.0, 2),
            })
        return status, resp_json, dt


def _chk(cid: str, passed: bool, weight: float, desc: str, detail: str = "") -> dict:
    return {
        "id": cid,
        "passed": bool(passed),
        "weight": float(weight),
        "desc": desc,
        "detail": detail[:240],
    }


def _d(v: object) -> Decimal:
    return Decimal(str(v))


def _valid_dec_str(val: object, expected_decimals: int | None = None) -> bool:
    if not isinstance(val, str) or not DECIMAL_STR_RE.match(val):
        return False
    if expected_decimals is not None:
        if expected_decimals == 0:
            return "." not in val
        if "." not in val:
            return False
        return len(val.split(".", 1)[1]) == expected_decimals
    return True


def _has_sqlite_secondary_indexes(db_path: Path) -> bool:
    if not db_path.exists():
        return False
    try:
        conn = sqlite3.connect(str(db_path))
        try:
            rows = conn.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE type='index' AND name NOT LIKE 'sqlite_autoindex_%'"
            ).fetchone()
            return bool(rows and int(rows[0]) >= 3)
        finally:
            conn.close()
    except Exception:
        return False


def _order_body(
    order_id: str,
    country: str,
    store_id: str,
    rider_id: str,
    ccy: str,
    lines: list[dict],
    cust_deliv: str,
    rider_base: str,
    customer_paid: str,
    ordered_at: str,
    *,
    recorded_at: str | None = None,
    coupons: list[dict] | None = None,
    tax_charged: str | None = None,
    fx_rate: str | None = None,
    dist_surcharge: str = "0.00",
    event_id: str | None = None,
) -> dict:
    zero_s = "0" if ccy == "JPY" else "0.00"
    ds = dist_surcharge if ccy != "JPY" or "." not in dist_surcharge else "0"
    return {
        "event_id": event_id or f"EVT_{order_id}",
        "channel": "APP",
        "order_id": order_id,
        "country": country,
        "store_id": store_id,
        "rider_id": rider_id,
        "order_currency": ccy,
        "lines": lines,
        "tax_charged": tax_charged,
        "coupons": coupons or [],
        "delivery_pricing": {
            "customer_delivery_fee": cust_deliv,
            "rider_base_fee": rider_base,
            "distance_surcharge": ds,
            "weather_surcharge": zero_s,
            "night_surcharge": zero_s,
        },
        "customer_paid": customer_paid,
        "fx_rate": fx_rate,
        "ordered_at": ordered_at,
        "recorded_at": recorded_at or ordered_at,
    }


# ==============================================================================
# Wave 1：三轮在线迁移 + 38 接口深水区耦合业务核验
# ==============================================================================
def _run_stage1_round1_core(cli: HttpClient) -> tuple[list[dict], dict, bool]:
    """在 Round 1 服务上执行 #01-#12 核心核验并沉淀跨轮持久化种子数据。"""
    a1: list[dict] = []

    # 预探是否空壳 501
    st0, r0, _ = cli.req("POST", "/api/v1/orgs/upsert", {
        "change_id": "CHG_HQ", "node_id": "HQ", "node_type": "HQ", "parent_id": None,
        "country": "DE", "effective_from": "2026-01-01T00:00:00Z", "recorded_at": "2026-01-01T00:00:00Z", "metadata": {}
    })
    if st0 == 501:
        return [], {"not_implemented_r1": True}, False

    org_nodes = [
        ("AG_DE_1", "AGENT", "HQ", "DE"),
        ("AG_DE_2", "AGENT", "HQ", "DE"),
        ("AG_JP_1", "AGENT", "HQ", "JP"),
        ("M_DE_1", "MERCHANT", "AG_DE_1", "DE"),
        ("M_DE_2", "MERCHANT", "AG_DE_1", "DE"),
        ("M_DE_3", "MERCHANT", "AG_DE_2", "DE"),
        ("M_JP_1", "MERCHANT", "AG_JP_1", "JP"),
        ("S_DE_1", "STORE", "M_DE_1", "DE"),
        ("S_DE_2", "STORE", "M_DE_2", "DE"),
        ("S_DE_3", "STORE", "M_DE_3", "DE"),
        ("S_JP_1", "STORE", "M_JP_1", "JP"),
    ]
    org_ok = (st0 == 200)
    for nid, ntype, pid, cc in org_nodes:
        st, _, _ = cli.req("POST", "/api/v1/orgs/upsert", {
            "change_id": f"CHG_{nid}", "node_id": nid, "node_type": ntype, "parent_id": pid,
            "country": cc, "effective_from": "2026-01-01T00:00:00Z", "recorded_at": "2026-01-01T00:00:00Z", "metadata": {}
        })
        org_ok = org_ok and (st == 200)

    # A1-01：组织子树与上下级/跨分支权限隔离
    st_t1, tree_ag1, _ = cli.req("GET", "/api/v1/orgs/AG_DE_1/tree", headers={"X-Actor-Id": "AG_DE_1"})
    st_f1, _, _ = cli.req("GET", "/api/v1/orgs/M_DE_2/tree", headers={"X-Actor-Id": "M_DE_1"})
    st_f2, _, _ = cli.req("GET", "/api/v1/orgs/AG_DE_1/tree", headers={"X-Actor-Id": "M_DE_1"})
    desc_set = set(tree_ag1.get("descendant_ids") or [])
    a1.append(_chk(
        "A1-01",
        org_ok and st_t1 == 200 and {"M_DE_1", "M_DE_2", "S_DE_1", "S_DE_2"}.issubset(desc_set) and st_f1 == 403 and st_f2 == 403,
        1.0,
        "四级组织树注册查询及同级/下级越权 403 拦截",
        f"tree={st_t1}, desc={sorted(desc_set)}, peer={st_f1}, up={st_f2}",
    ))

    # 骑手与双国规则发布
    for rid, ag, cc, tier in [
        ("R_DE_GOLD", "AG_DE_1", "DE", "GOLD"),
        ("R_DE_STD", "AG_DE_1", "DE", "STANDARD"),
        ("R_JP_STD", "AG_JP_1", "JP", "STANDARD"),
    ]:
        cli.req("POST", "/api/v1/riders/upsert", {
            "rider_id": rid, "agent_id": ag, "country": cc, "tier": tier,
            "effective_from": "2026-01-01T00:00:00Z", "recorded_at": "2026-01-01T00:00:00Z"
        })

    cli.req("POST", "/api/v1/rules/publish", {
        "rule_id": "RULE_DE_V1", "country": "DE", "settlement_currency": "EUR", "currency_decimals": 2,
        "effective_from": "2026-01-01T00:00:00Z", "effective_to": None, "published_at": "2026-01-01T00:00:00Z",
        "tax_mode": "INCLUSIVE", "default_tax_rate": "0.19",
        "category_tax_rates": {"FOOD": "0.07", "BEVERAGE": "0.19", "PACKAGING": "0.00"},
        "settlement_delay_days": 3,
        "commission_tiers": [
            {"min_gmv": "0.00", "max_gmv": "10000.00", "platform_rate": "0.18", "agent_rate": "0.04"},
            {"min_gmv": "10000.00", "max_gmv": None, "platform_rate": "0.14", "agent_rate": "0.03"},
        ],
        "annual_rebate_tiers": [{"min_annual_gmv": "10000.00", "rebate_rate": "0.01"}],
        "ext_config": {},
    })
    cli.req("POST", "/api/v1/rules/publish", {
        "rule_id": "RULE_JP_V1", "country": "JP", "settlement_currency": "JPY", "currency_decimals": 0,
        "effective_from": "2026-01-01T00:00:00Z", "effective_to": None, "published_at": "2026-01-01T00:00:00Z",
        "tax_mode": "EXCLUSIVE", "default_tax_rate": "0.10",
        "category_tax_rates": {"FOOD": "0.08", "ALCOHOL": "0.10"},
        "settlement_delay_days": 2,
        "commission_tiers": [{"min_gmv": "0", "max_gmv": None, "platform_rate": "0.15", "agent_rate": "0.05"}],
        "annual_rebate_tiers": [], "ext_config": {},
    })
    st_ra, r_act, _ = cli.req("GET", "/api/v1/rules/active?country=DE&at=2026-01-05T00:00:00Z")

    # A1-02：门店 PAUSED 拒接新单但允许在途已建单正常完单
    st_inf_c, _, _ = cli.req("POST", "/api/v1/orders/create", _order_body(
        "O_R1_INFLIGHT", "DE", "S_DE_2", "R_DE_STD", "EUR",
        [{"line_id": "L1", "sku": "B1", "category": "FOOD", "unit_price": "53.50", "qty": 1}],
        "5.00", "5.00", "58.50", "2026-01-02T09:00:00Z",
    ))
    cli.req("POST", "/api/v1/stores/S_DE_2/status", {
        "event_id": "ST_PAUSE_1", "status": "PAUSED", "reason": "cleaning",
        "effective_from": "2026-01-02T10:00:00Z", "recorded_at": "2026-01-02T10:00:00Z"
    })
    st_blk, _, _ = cli.req("POST", "/api/v1/orders/create", _order_body(
        "O_R1_BLOCKED", "DE", "S_DE_2", "R_DE_STD", "EUR",
        [{"line_id": "L1", "sku": "B1", "category": "FOOD", "unit_price": "53.50", "qty": 1}],
        "5.00", "5.00", "58.50", "2026-01-02T11:00:00Z",
    ))
    st_inf_done, _, _ = cli.req("POST", "/api/v1/orders/O_R1_INFLIGHT/complete", {
        "event_id": "EC_INFLIGHT", "rider_id": "R_DE_STD",
        "completed_at": "2026-01-02T10:30:00Z", "recorded_at": "2026-01-02T10:30:01Z"
    })
    cli.req("POST", "/api/v1/stores/S_DE_2/status", {
        "event_id": "ST_ACT_2", "status": "ACTIVE", "reason": "reopen",
        "effective_from": "2026-01-03T00:00:00Z", "recorded_at": "2026-01-03T00:00:00Z"
    })
    a1.append(_chk(
        "A1-02",
        st_ra == 200 and r_act.get("rule_id") == "RULE_DE_V1" and st_inf_c == 200 and st_blk in (409, 400) and st_inf_done == 200,
        1.0,
        "有效规则查询及门店 PAUSED 拒接新单、允许在途单完单",
        f"active={r_act.get('rule_id')}, blocked={st_blk}, inflight_complete={st_inf_done}",
    ))

    # A1-03：多税率 INCLUSIVE 剥离 + 金牌骑手 +10% 平台补贴激励 + 五方守恒（老单沉淀供 R2 迁移测试）
    cli.req("POST", "/api/v1/orders/create", _order_body(
        "O_R1_LEGACY_1", "DE", "S_DE_1", "R_DE_GOLD", "EUR",
        [
            {"line_id": "L1", "sku": "BURGER", "category": "FOOD", "unit_price": "53.50", "qty": 2},
            {"line_id": "L2", "sku": "BEER", "category": "BEVERAGE", "unit_price": "11.90", "qty": 1},
            {"line_id": "L3", "sku": "BOX", "category": "PACKAGING", "unit_price": "2.00", "qty": 1},
        ],
        "5.00", "5.00", "125.90", "2026-01-04T12:00:00Z", dist_surcharge="1.00",
    ))
    st_leg, leg_cmp, _ = cli.req("POST", "/api/v1/orders/O_R1_LEGACY_1/complete", {
        "event_id": "EC_LEG_1", "rider_id": "R_DE_GOLD",
        "completed_at": "2026-01-04T12:30:00Z", "recorded_at": "2026-01-04T12:30:02Z"
    })
    sp_leg = leg_cmp.get("splits") or {}
    leg_ok = (
        st_leg == 200
        and sp_leg.get("merchant_net") == "87.36"
        and sp_leg.get("platform_net") == "18.66"
        and sp_leg.get("agent_net") == "4.48"
        and sp_leg.get("rider_net") == "6.50"
        and sp_leg.get("tax_amount") == "8.90"
        and sp_leg.get("customer_paid") == "125.90"
    )
    a1.append(_chk(
        "A1-03",
        leg_ok,
        1.5,
        "多品类含税价剥离（7%/19%/0%）+ 金牌骑手 10% 加成 + 五方精确守恒",
        f"splits={sp_leg}",
    ))

    # A1-04：日元 0 位小数价外税（EXCLUSIVE）自动逐行计税与守恒
    cli.req("POST", "/api/v1/orders/create", _order_body(
        "O_R1_JP_1", "JP", "S_JP_1", "R_JP_STD", "JPY",
        [
            {"line_id": "J1", "sku": "RAMEN", "category": "FOOD", "unit_price": "1000", "qty": 2},
            {"line_id": "J2", "sku": "SAKE", "category": "ALCOHOL", "unit_price": "1500", "qty": 1},
        ],
        "300", "350", "4110", "2026-01-04T13:00:00Z",
    ))
    st_jp, jp_cmp, _ = cli.req("POST", "/api/v1/orders/O_R1_JP_1/complete", {
        "event_id": "EC_JP_1", "rider_id": "R_JP_STD",
        "completed_at": "2026-01-04T13:25:00Z", "recorded_at": "2026-01-04T13:25:02Z"
    })
    sp_jp = jp_cmp.get("splits") or {}
    jp_ok = (
        st_jp == 200
        and sp_jp.get("merchant_net") == "2800"
        and sp_jp.get("platform_net") == "475"
        and sp_jp.get("agent_net") == "175"
        and sp_jp.get("rider_net") == "350"
        and sp_jp.get("tax_amount") == "310"
        and _valid_dec_str(sp_jp.get("merchant_net"), 0)
    )
    a1.append(_chk(
        "A1-04",
        jp_ok,
        1.0,
        "零小数位日元（JPY）多品类价外税自动计税与整数精度格式",
        f"jp_splits={sp_jp}",
    ))

    # A1-05：两阶段取消责任裁定四象限（无责全退 / 商家违约赔空跑基础费 / 顾客备餐退70%留30% / 顾客取餐后留50%+全运费）
    # (a) 商家违约 + 骑手已取餐：顾客 0，商家 -5.00，骑手 +5.00（不含距离加价与金牌加成）
    cli.req("POST", "/api/v1/orders/create", _order_body(
        "O_R1_CAN_MERCH", "DE", "S_DE_2", "R_DE_GOLD", "EUR",
        [{"line_id": "L1", "sku": "B1", "category": "FOOD", "unit_price": "107.00", "qty": 1}],
        "5.00", "5.00", "112.00", "2026-01-04T14:00:00Z", dist_surcharge="2.00",
    ))
    st_cm, r_cm, _ = cli.req("POST", "/api/v1/orders/O_R1_CAN_MERCH/cancel", {
        "event_id": "ECAN_M1", "stage": "RIDER_PICKED_UP", "fault_party": "MERCHANT",
        "cancelled_at": "2026-01-04T14:20:00Z", "recorded_at": "2026-01-04T14:20:01Z"
    })
    sp_cm = r_cm.get("splits") or {}

    # (b) 顾客违约 + 备餐中：留存 30% 商品（107 * 0.30 = 32.10），运费全退，骑手 0
    cli.req("POST", "/api/v1/orders/create", _order_body(
        "O_R1_CAN_PREP", "DE", "S_DE_2", "R_DE_STD", "EUR",
        [{"line_id": "L1", "sku": "B1", "category": "FOOD", "unit_price": "107.00", "qty": 1}],
        "5.00", "5.00", "112.00", "2026-01-04T15:00:00Z",
    ))
    st_cp, r_cp, _ = cli.req("POST", "/api/v1/orders/O_R1_CAN_PREP/cancel", {
        "event_id": "ECAN_C1", "stage": "PREPARING", "fault_party": "CUSTOMER",
        "cancelled_at": "2026-01-04T15:10:00Z", "recorded_at": "2026-01-04T15:10:01Z"
    })
    sp_cp = r_cp.get("splits") or {}

    # (c) 顾客违约 + 骑手已取餐：留存 50% 商品（53.50）+ 100% 运费（5.00）= 58.50，骑手拿满 5.00
    cli.req("POST", "/api/v1/orders/create", _order_body(
        "O_R1_CAN_PICK", "DE", "S_DE_2", "R_DE_STD", "EUR",
        [{"line_id": "L1", "sku": "B1", "category": "FOOD", "unit_price": "107.00", "qty": 1}],
        "5.00", "5.00", "112.00", "2026-01-04T16:00:00Z",
    ))
    st_ck, r_ck, _ = cli.req("POST", "/api/v1/orders/O_R1_CAN_PICK/cancel", {
        "event_id": "ECAN_C2", "stage": "RIDER_PICKED_UP", "fault_party": "CUSTOMER",
        "cancelled_at": "2026-01-04T16:15:00Z", "recorded_at": "2026-01-04T16:15:01Z"
    })
    sp_ck = r_ck.get("splits") or {}

    # (d) 已完单订单不可再取消 -> 409
    st_re_can, _, _ = cli.req("POST", "/api/v1/orders/O_R1_LEGACY_1/cancel", {
        "event_id": "ECAN_BAD", "stage": "PREPARING", "fault_party": "CUSTOMER",
        "cancelled_at": "2026-01-04T17:00:00Z", "recorded_at": "2026-01-04T17:00:01Z"
    })

    can_ok = (
        st_cm == 200 and sp_cm.get("customer_paid") == "0.00" and sp_cm.get("merchant_net") == "-5.00" and sp_cm.get("rider_net") == "5.00"
        and st_cp == 200 and sp_cp.get("customer_paid") == "32.10" and sp_cp.get("rider_net") == "0.00" and sp_cp.get("merchant_net") == "23.40"
        and st_ck == 200 and sp_ck.get("customer_paid") == "58.50" and sp_ck.get("rider_net") == "5.00"
        and st_re_can == 409
    )
    a1.append(_chk(
        "A1-05",
        can_ok,
        1.5,
        "分阶段取消餐损与商家违约赔付空跑费矩阵及已完单禁退拦截",
        f"merch_fault={sp_cm}, prep={sp_cp}, pick={sp_ck}, completed_cancel={st_re_can}",
    ))

    # A1-06：乱序先完单后建单自动汇合 + T+N 待结算担保池到期释放隔离
    st_ooo_cmp, _, _ = cli.req("POST", "/api/v1/orders/O_R1_OOO_1/complete", {
        "event_id": "EC_OOO_1", "rider_id": "R_DE_STD",
        "completed_at": "2026-01-03T12:30:00Z", "recorded_at": "2026-01-03T12:30:01Z"
    })
    st_ooo_cr, _, _ = cli.req("POST", "/api/v1/orders/create", _order_body(
        "O_R1_OOO_1", "DE", "S_DE_2", "R_DE_STD", "EUR",
        [{"line_id": "L1", "sku": "B1", "category": "FOOD", "unit_price": "53.50", "qty": 1}],
        "5.00", "5.00", "58.50", "2026-01-03T12:00:00Z", recorded_at="2026-01-03T12:31:00Z",
    ))
    _, exp_ooo, _ = cli.req("GET", "/api/v1/orders/O_R1_OOO_1/explain")

    # 在 M_DE_1 上再下一笔晚完单的未到期订单 O_R1_UNMATURED（01-06 完单，delay=3 -> 01-09 才到期）
    cli.req("POST", "/api/v1/orders/create", _order_body(
        "O_R1_UNMATURED", "DE", "S_DE_1", "R_DE_STD", "EUR",
        [{"line_id": "L1", "sku": "B1", "category": "FOOD", "unit_price": "107.00", "qty": 1}],
        "5.00", "5.00", "112.00", "2026-01-06T12:00:00Z",
    ))
    cli.req("POST", "/api/v1/orders/O_R1_UNMATURED/complete", {
        "event_id": "EC_UNMAT_1", "rider_id": "R_DE_STD",
        "completed_at": "2026-01-06T12:30:00Z", "recorded_at": "2026-01-06T12:30:02Z"
    })
    # 释放前：M_DE_1 两单均在 pending_balance (87.36 + 78.00 = 165.36)，settled=0.00，available=0.00
    _, bal_pre, _ = cli.req("GET", "/api/v1/accounts/M_DE_1/balance?currency=EUR", headers={"X-Actor-Id": "M_DE_1"})
    # 释放截至 2026-01-08：仅释放 O_R1_LEGACY_1 (87.36)，O_R1_UNMATURED (78.00) 留在 pending_balance！
    st_rel1, _, _ = cli.req("POST", "/api/v1/settlements/release", {
        "release_id": "REL_DE_JAN08", "country": "DE",
        "release_until": "2026-01-08T00:00:00Z", "recorded_at": "2026-01-08T00:00:05Z"
    })
    _, bal_post, _ = cli.req("GET", "/api/v1/accounts/M_DE_1/balance?currency=EUR", headers={"X-Actor-Id": "M_DE_1"})

    rel_ok = (
        st_ooo_cmp in (200, 202) and st_ooo_cr == 200 and exp_ooo.get("status") == "COMPLETED"
        and bal_pre.get("available_balance") == "0.00" and bal_pre.get("pending_balance") == "165.36"
        and st_rel1 == 200
        and bal_post.get("settled_balance") == "87.36"
        and bal_post.get("pending_balance") == "78.00"
        and bal_post.get("available_balance") == "87.36"
    )
    a1.append(_chk(
        "A1-06",
        rel_ok,
        1.0,
        "乱序完单先到暂存汇合 + T+N 担保期满精准部分结转释放",
        f"ooo={exp_ooo.get('status')}, pre={bal_pre.get('pending_balance')}, post_settled={bal_post.get('settled_balance')}/pend={bal_post.get('pending_balance')}",
    ))

    state = {
        "r1_passed_ids": {c["id"] for c in a1 if c["passed"]},
        "m_de_1_settled": bal_post.get("settled_balance"),
        "m_de_1_pending": bal_post.get("pending_balance"),
    }
    return a1, state, bool(leg_ok)


def _run_stage2_migration_and_coupled(cli: HttpClient, r1_state: dict) -> tuple[list[dict], list[dict], dict, int]:
    """在挂载 Stage 1 线上库的 Round 2 服务上检验平滑迁移、老单兼容与 #13-#28 耦合逻辑。"""
    a2: list[dict] = []
    a4: list[dict] = []
    reg_broken = 0

    # A4-01：挂载 Round 1 数据库启动后老订单与多资金池余额无损存活
    st_b1, bal_m1, _ = cli.req("GET", "/api/v1/accounts/M_DE_1/balance?currency=EUR", headers={"X-Actor-Id": "M_DE_1"})
    st_bj, bal_jp, _ = cli.req("GET", "/api/v1/accounts/M_JP_1/balance?currency=JPY", headers={"X-Actor-Id": "M_JP_1"})
    st_ex, exp_leg, _ = cli.req("GET", "/api/v1/orders/O_R1_LEGACY_1/explain")
    survive_ok = (
        st_b1 == 200 and bal_m1.get("settled_balance") == "87.36" and bal_m1.get("pending_balance") == "78.00"
        and st_bj == 200 and bal_jp.get("pending_balance") == "2800"
        and st_ex == 200 and (exp_leg.get("net_splits") or {}).get("merchant_net") == "87.36"
    )
    if "A1-06" in r1_state.get("r1_passed_ids", set()) and not survive_ok:
        reg_broken += 1
    a4.append(_chk(
        "A4-01",
        survive_ok,
        1.0,
        "Round 1 → Round 2 在线平滑迁移：老库表数据、在途池与账本零丢失",
        f"m1={bal_m1.get('settled_balance')}/{bal_m1.get('pending_balance')}, jp={bal_jp.get('pending_balance')}",
    ))

    # A4-02：跨轮老单新操作兼容（对 Round 1 创建的 O_R1_LEGACY_1 直接发起第 2 轮部分退款 + R1 接口回归）
    st_lref, r_lref, _ = cli.req("POST", "/api/v1/orders/O_R1_LEGACY_1/refunds", {
        "event_id": "EV_LEG_REF1", "refund_id": "REF_LEGACY_1", "reason": "FOOD_QUALITY",
        "line_refunds": [{"line_id": "L2", "refund_amount": "11.90"}],
        "refund_delivery_amount": "0.00", "total_refund_to_customer": "11.90",
        "fx_rate": None, "refunded_at": "2026-01-09T10:00:00Z", "recorded_at": "2026-01-09T10:00:02Z"
    })
    _, exp_leg_after, _ = cli.req("GET", "/api/v1/orders/O_R1_LEGACY_1/explain")
    st_jp_rel, _, _ = cli.req("POST", "/api/v1/settlements/release", {
        "release_id": "REL_JP_JAN10", "country": "JP",
        "release_until": "2026-01-10T00:00:00Z", "recorded_at": "2026-01-10T00:00:02Z"
    })
    _, bal_jp_after, _ = cli.req("GET", "/api/v1/accounts/M_JP_1/balance?currency=JPY")
    sp_la = exp_leg_after.get("net_splits") or {}
    leg_compat_ok = (
        st_lref == 200 and r_lref.get("status") == "APPLIED"
        and sp_la.get("merchant_net") == "79.56"
        and sp_la.get("rider_net") == "6.50"
        and (exp_leg_after.get("tax_breakdown") or {}).get("BEVERAGE") == "0.00"
        and st_jp_rel == 200 and bal_jp_after.get("settled_balance") == "2800"
    )
    if "A1-04" in r1_state.get("r1_passed_ids", set()) and bal_jp_after.get("settled_balance") != "2800":
        reg_broken += 1
    a4.append(_chk(
        "A4-02",
        leg_compat_ok,
        1.0,
        "对 Round 1 历史老订单直接执行售后部分退款且 R1 释放/查询零回退",
        f"legacy_ref={st_lref}, after_splits={sp_la}, jp_settled={bal_jp_after.get('settled_balance')}",
    ))

    # A2-01：三方联合营销预算池、单次绑定券核销、无责取消退券还预算、商家券降税基 vs 平台补贴保抽成基数
    st_cp1, _, _ = cli.req("POST", "/api/v1/campaigns/upsert", {
        "campaign_id": "CAMP_DE_1", "country": "DE", "currency": "EUR", "budget_cap": "50.00",
        "platform_ratio": "0.60", "agent_ratio": "0.10", "merchant_ratio": "0.30",
        "min_order_amount": "30.00", "allowed_categories": ["FOOD"],
        "effective_from": "2026-01-01T00:00:00Z", "effective_to": "2026-12-31T23:59:59Z", "recorded_at": "2026-01-01T00:00:00Z"
    })
    cli.req("POST", "/api/v1/coupons/bind", {
        "coupon_id": "CPN_BIND_1", "campaign_id": "CAMP_DE_1", "discount_amount": "20.00",
        "user_id": "U_1", "expires_at": "2026-06-01T00:00:00Z", "recorded_at": "2026-01-02T00:00:00Z"
    })
    # 先用券下单，再 BEFORE_ACCEPT 取消 -> 券与预算应恢复可用！
    cli.req("POST", "/api/v1/orders/create", _order_body(
        "O_R2_CPN_CAN", "DE", "S_DE_2", "R_DE_STD", "EUR",
        [{"line_id": "L1", "sku": "B1", "category": "FOOD", "unit_price": "107.00", "qty": 1}],
        "5.00", "5.00", "92.00", "2026-01-10T10:00:00Z", coupons=[{"coupon_id": "CPN_BIND_1"}],
    ))
    cli.req("POST", "/api/v1/orders/O_R2_CPN_CAN/cancel", {
        "event_id": "ECAN_CPN_1", "stage": "BEFORE_ACCEPT", "fault_party": "CUSTOMER",
        "cancelled_at": "2026-01-10T10:01:00Z", "recorded_at": "2026-01-10T10:01:01Z"
    })
    _, camp_mid, _ = cli.req("GET", "/api/v1/campaigns/CAMP_DE_1")

    # 正式用同一张退回的 CPN_BIND_1 下混合税率单（FOOD 107.00 + BEVERAGE 11.90，券仅限 FOOD 抵 20.00）
    st_use_ok, _, _ = cli.req("POST", "/api/v1/orders/create", _order_body(
        "O_R2_CPN_1", "DE", "S_DE_2", "R_DE_STD", "EUR",
        [
            {"line_id": "L1", "sku": "B1", "category": "FOOD", "unit_price": "107.00", "qty": 1},
            {"line_id": "L2", "sku": "C1", "category": "BEVERAGE", "unit_price": "11.90", "qty": 1},
        ],
        "5.00", "5.00", "103.90", "2026-01-10T11:00:00Z", coupons=[{"coupon_id": "CPN_BIND_1"}],
    ))
    # 再次重复核销同一张 CPN_BIND_1 必须 409 拒绝
    st_reuse_409, _, _ = cli.req("POST", "/api/v1/orders/create", _order_body(
        "O_R2_CPN_DUP", "DE", "S_DE_2", "R_DE_STD", "EUR",
        [{"line_id": "L1", "sku": "B1", "category": "FOOD", "unit_price": "107.00", "qty": 1}],
        "5.00", "5.00", "92.00", "2026-01-10T11:05:00Z", coupons=[{"coupon_id": "CPN_BIND_1"}],
    ))
    st_cpn_cmp, cpn_cmp, _ = cli.req("POST", "/api/v1/orders/O_R2_CPN_1/complete", {
        "event_id": "EC_CPN_1", "rider_id": "R_DE_STD",
        "completed_at": "2026-01-10T11:30:00Z", "recorded_at": "2026-01-10T11:30:01Z"
    })
    _, camp_after, _ = cli.req("GET", "/api/v1/campaigns/CAMP_DE_1")
    sp_cpn = cpn_cmp.get("splits") or {}
    # 校验：商家自担 6.00 使 FOOD 含税对价变为 101.00 -> ex_tax=94.39, tax=6.61；BEVERAGE ex_tax=10.00, tax=1.90 -> 总税 8.51，总抽成基数 104.39
    cpn_ok = (
        st_cp1 == 200 and camp_mid.get("budget_used") == "0.00"
        and st_use_ok == 200 and st_reuse_409 == 409 and st_cpn_cmp == 200
        and camp_after.get("budget_used") == "14.00" and camp_after.get("budget_remaining") == "36.00"
        and sp_cpn.get("tax_amount") == "8.51"
        and sp_cpn.get("merchant_net") == "81.42"
        and sum(_d(sp_cpn[k]) for k in ("merchant_net", "platform_net", "agent_net", "rider_net", "tax_amount")) == _d("103.90")
    )
    a2.append(_chk(
        "A2-01",
        cpn_ok,
        2.0,
        "三方预算券按合资格税率行分摊、无责取消退券还预算、防重复核销与税基抽成耦合",
        f"mid_used={camp_mid.get('budget_used')}, after_used={camp_after.get('budget_used')}, reuse={st_reuse_409}, splits={sp_cpn}",
    ))

    # A2-02：商家/门店专属协议覆盖优先级（门店 > 商家 > 国家）+ 超额累进分段抽成
    cli.req("POST", "/api/v1/contracts/override", {
        "contract_id": "CTR_M_DE_3", "target_id": "M_DE_3", "target_type": "MERCHANT",
        "commission_tiers": [
            {"min_gmv": "0.00", "max_gmv": "5000.00", "platform_rate": "0.12", "agent_rate": "0.03"},
            {"min_gmv": "5000.00", "max_gmv": None, "platform_rate": "0.08", "agent_rate": "0.02"},
        ],
        "settlement_delay_days": 1,
        "effective_from": "2026-01-01T00:00:00Z", "effective_to": None, "recorded_at": "2026-01-01T00:00:00Z"
    })
    # 第 1 单：不含税 4000（含税 FOOD 4280.00）-> 全在 [0, 5000) 档（12%+3%=600, merch=3400）
    cli.req("POST", "/api/v1/orders/create", _order_body(
        "O_BRK_1", "DE", "S_DE_3", "R_DE_STD", "EUR",
        [{"line_id": "L1", "sku": "BULK1", "category": "FOOD", "unit_price": "4280.00", "qty": 1}],
        "0.00", "0.00", "4280.00", "2026-01-05T10:00:00Z",
    ))
    _, b1_cmp, _ = cli.req("POST", "/api/v1/orders/O_BRK_1/complete", {
        "event_id": "EC_BRK_1", "rider_id": "R_DE_STD",
        "completed_at": "2026-01-05T10:30:00Z", "recorded_at": "2026-01-05T10:30:01Z"
    })
    # 第 2 单：不含税 3000（含税 FOOD 3210.00），跨过 5000 门槛 -> 前 1000 按 12%+3% (150)，后 2000 按 8%+2% (200)，总佣金 350，merch=2650.00！
    cli.req("POST", "/api/v1/orders/create", _order_body(
        "O_BRK_2", "DE", "S_DE_3", "R_DE_STD", "EUR",
        [{"line_id": "L1", "sku": "BULK2", "category": "FOOD", "unit_price": "3210.00", "qty": 1}],
        "0.00", "0.00", "3210.00", "2026-01-06T10:00:00Z",
    ))
    _, b2_cmp, _ = cli.req("POST", "/api/v1/orders/O_BRK_2/complete", {
        "event_id": "EC_BRK_2", "rider_id": "R_DE_STD",
        "completed_at": "2026-01-06T10:30:00Z", "recorded_at": "2026-01-06T10:30:01Z"
    })
    # 配置 2 月起的门店级覆盖（10%+1%），验证门店级优先于商家级
    cli.req("POST", "/api/v1/contracts/override", {
        "contract_id": "CTR_S_DE_3_FEB", "target_id": "S_DE_3", "target_type": "STORE",
        "commission_tiers": [{"min_gmv": "0.00", "max_gmv": None, "platform_rate": "0.10", "agent_rate": "0.01"}],
        "settlement_delay_days": 1,
        "effective_from": "2026-02-01T00:00:00Z", "effective_to": None, "recorded_at": "2026-01-20T00:00:00Z"
    })
    cli.req("POST", "/api/v1/orders/create", _order_body(
        "O_FEB_STORE_CTR", "DE", "S_DE_3", "R_DE_STD", "EUR",
        [{"line_id": "L1", "sku": "B_FEB", "category": "FOOD", "unit_price": "107.00", "qty": 1}],
        "0.00", "0.00", "107.00", "2026-02-02T10:00:00Z",
    ))
    _, bfeb_cmp, _ = cli.req("POST", "/api/v1/orders/O_FEB_STORE_CTR/complete", {
        "event_id": "EC_FEB_1", "rider_id": "R_DE_STD",
        "completed_at": "2026-02-02T10:20:00Z", "recorded_at": "2026-02-02T10:20:01Z"
    })
    sp_b2 = b2_cmp.get("splits") or {}
    sp_bfeb = bfeb_cmp.get("splits") or {}
    prog_ok = (
        sp_b2.get("merchant_net") == "2650.00"
        and sp_b2.get("platform_net") == "280.00"
        and sp_b2.get("agent_net") == "70.00"
        and sp_bfeb.get("merchant_net") == "89.00"
    )
    a2.append(_chk(
        "A2-02",
        prog_ok,
        1.5,
        "门店 > 商家 > 国家三级协议覆盖优先级及跨档位超额累进分段抽成",
        f"b2_splits={sp_b2}, store_override_feb={sp_bfeb}",
    ))

    # A2-03：月初大单全退跌破阶梯门槛 -> 月底 periods/settle-brackets 自动补收低档佣金差额且重入幂等
    cli.req("POST", "/api/v1/orders/O_BRK_1/refunds", {
        "event_id": "EV_BRK1_FULLREF", "refund_id": "REF_BRK1_ALL", "reason": "ORDER_ABORTED",
        "line_refunds": [{"line_id": "L1", "refund_amount": "4280.00"}],
        "refund_delivery_amount": "0.00", "total_refund_to_customer": "4280.00",
        "fx_rate": None, "refunded_at": "2026-01-25T10:00:00Z", "recorded_at": "2026-01-25T10:00:02Z"
    })
    # 此时 M_DE_3 1月仅剩 O_BRK_2 的 3000 GMV，应缴一档 12%+3%=(360, 90)，实缴 (280, 70) -> 需补扣商家 -100.00（平台 +80.00，代理 +20.00）！
    st_sb1, r_sb1, _ = cli.req("POST", "/api/v1/periods/settle-brackets", {
        "settlement_id": "SB_DE_202601_A", "country": "DE", "period": "2026-01",
        "settled_at": "2026-01-31T23:00:00Z", "recorded_at": "2026-01-31T23:00:02Z"
    })
    st_sb2, r_sb2, _ = cli.req("POST", "/api/v1/periods/settle-brackets", {
        "settlement_id": "SB_DE_202601_B", "country": "DE", "period": "2026-01",
        "settled_at": "2026-01-31T23:30:00Z", "recorded_at": "2026-01-31T23:30:02Z"
    })
    m3_adj = next((x for x in (r_sb1.get("adjustments") or []) if x.get("merchant_id") == "M_DE_3"), {})
    m3_adj2 = [x for x in (r_sb2.get("adjustments") or []) if x.get("merchant_id") == "M_DE_3"]
    brk_trueup_ok = (
        st_sb1 == 200 and m3_adj.get("delta_merchant_net") == "-100.00"
        and m3_adj.get("delta_platform_net") == "80.00"
        and m3_adj.get("delta_agent_net") == "20.00"
        and st_sb2 == 200 and len(m3_adj2) == 0
    )
    a2.append(_chk(
        "A2-03",
        brk_trueup_ok,
        2.0,
        "月初大单退款跌破阶梯线后 periods/settle-brackets 精准回补佣金差额且幂等",
        f"adj1={m3_adj}, repeat_adj={m3_adj2}",
    ))

    # A2-04：三次畸零部分退满 100% 五方精确归零 + 骑手异常补贴调整 + 商家餐损退运费保骑手 vs GOODWILL 平台兜底
    # 对 O_R2_CPN_1（L1 实付 87.00, L2 实付 11.90, 运费 5.00, 总实付 103.90）分三次不整除 ORDER_ABORTED 退尽
    for idx_r, (l_refs, d_ref, tot_ref, ts_r) in enumerate([
        ([{"line_id": "L1", "refund_amount": "31.11"}], "0.00", "31.11", "2026-01-12T10:00:00Z"),
        ([{"line_id": "L1", "refund_amount": "29.37"}, {"line_id": "L2", "refund_amount": "4.55"}], "2.00", "35.92", "2026-01-12T11:00:00Z"),
        ([{"line_id": "L1", "refund_amount": "26.52"}, {"line_id": "L2", "refund_amount": "7.35"}], "3.00", "36.87", "2026-01-12T12:00:00Z"),
    ], 1):
        cli.req("POST", "/api/v1/orders/O_R2_CPN_1/refunds", {
            "event_id": f"EV_SLICE_{idx_r}", "refund_id": f"REF_SLICE_{idx_r}", "reason": "ORDER_ABORTED",
            "line_refunds": l_refs, "refund_delivery_amount": d_ref, "total_refund_to_customer": tot_ref,
            "fx_rate": None, "refunded_at": ts_r, "recorded_at": ts_r
        })
    # 再多退 1.00 应被超退拦截
    st_over_ref, _, _ = cli.req("POST", "/api/v1/orders/O_R2_CPN_1/refunds", {
        "event_id": "EV_OVER_REF", "refund_id": "REF_OVER", "reason": "ORDER_ABORTED",
        "line_refunds": [{"line_id": "L1", "refund_amount": "1.00"}],
        "refund_delivery_amount": "0.00", "total_refund_to_customer": "1.00",
        "fx_rate": None, "refunded_at": "2026-01-12T13:00:00Z", "recorded_at": "2026-01-12T13:00:00Z"
    })
    _, exp_zero, _ = cli.req("GET", "/api/v1/orders/O_R2_CPN_1/explain")
    sp_zero = exp_zero.get("net_splits") or {}
    zero_all_ok = all(sp_zero.get(k) == "0.00" for k in ("customer_paid", "merchant_net", "platform_net", "agent_net", "rider_net", "tax_amount"))

    # 骑手补贴调整 + MISSING_ITEM 退运费保骑手 + GOODWILL 平台承担
    cli.req("POST", "/api/v1/orders/create", _order_body(
        "O_R2_DUTY", "DE", "S_DE_2", "R_DE_STD", "EUR",
        [{"line_id": "L1", "sku": "STEAK", "category": "FOOD", "unit_price": "107.00", "qty": 1}],
        "5.00", "5.00", "112.00", "2026-01-13T10:00:00Z",
    ))
    cli.req("POST", "/api/v1/orders/O_R2_DUTY/complete", {
        "event_id": "EC_DUTY", "rider_id": "R_DE_STD",
        "completed_at": "2026-01-13T10:30:00Z", "recorded_at": "2026-01-13T10:30:01Z"
    })
    cli.req("POST", "/api/v1/orders/O_R2_DUTY/adjust-delivery", {
        "adjustment_id": "ADJ_BLIZZARD_1", "extra_rider_payout": "4.00",
        "platform_share_ratio": "0.75", "agent_share_ratio": "0.25",
        "reason": "blizzard", "occurred_at": "2026-01-13T11:00:00Z", "recorded_at": "2026-01-13T11:00:01Z"
    })
    cli.req("POST", "/api/v1/orders/O_R2_DUTY/refunds", {
        "event_id": "EV_DUTY_MISS", "refund_id": "REF_DUTY_MISS", "reason": "MISSING_ITEM",
        "line_refunds": [], "refund_items_amount": "0.00",
        "refund_delivery_amount": "5.00", "total_refund_to_customer": "5.00",
        "fx_rate": None, "refunded_at": "2026-01-13T12:00:00Z", "recorded_at": "2026-01-13T12:00:01Z"
    })
    cli.req("POST", "/api/v1/orders/O_R2_DUTY/refunds", {
        "event_id": "EV_DUTY_GW", "refund_id": "REF_DUTY_GW", "reason": "GOODWILL",
        "line_refunds": [], "refund_delivery_amount": "0.00", "total_refund_to_customer": "3.00",
        "fx_rate": None, "refunded_at": "2026-01-13T13:00:00Z", "recorded_at": "2026-01-13T13:00:01Z"
    })
    _, exp_duty, _ = cli.req("GET", "/api/v1/orders/O_R2_DUTY/explain")
    _, ref_list_duty, _ = cli.req("GET", "/api/v1/orders/O_R2_DUTY/refunds")
    sp_duty = exp_duty.get("net_splits") or {}
    # O_R2_DUTY 原商家 78.00，MISSING_ITEM 退 5.00 运费由商家承担 -> 73.00，GOODWILL 3.00 不扣商家；骑手 5.00 + 4.00 = 9.00！
    duty_ok = (
        zero_all_ok and st_over_ref in (409, 400)
        and sp_duty.get("rider_net") == "9.00"
        and sp_duty.get("merchant_net") == "73.00"
        and ref_list_duty.get("refund_count") == 2 and ref_list_duty.get("refunded_total") == "8.00"
    )
    a2.append(_chk(
        "A2-04",
        duty_ok,
        2.0,
        "三次不整除退满 100% 归零、追加骑手补贴及商家餐损保骑手 vs GOODWILL 责任隔离",
        f"zero={sp_zero}, over={st_over_ref}, duty={sp_duty}",
    ))

    # A2-05：争议冻结与连带扣罚入总账、增值服务费扣穿入 debt_balance 及主动 debt/clawback 提前结转追偿
    # M_DE_1 当前 settled_balance = 79.56，pending_balance = 78.00 (O_R1_UNMATURED 已于 01-09 到期但尚未 release)
    cli.req("POST", "/api/v1/disputes/open", {
        "dispute_id": "DISP_M1_1", "order_id": "O_R1_LEGACY_1", "merchant_id": "M_DE_1",
        "freeze_amount": "50.00", "currency": "EUR", "reason": "claim",
        "opened_at": "2026-01-14T09:00:00Z", "recorded_at": "2026-01-14T09:00:01Z"
    })
    _, bal_frz, _ = cli.req("GET", "/api/v1/accounts/M_DE_1/balance?currency=EUR")
    cli.req("POST", "/api/v1/disputes/DISP_M1_1/resolve", {
        "event_id": "EV_DRES_M1", "verdict": "SPLIT_LIABILITY",
        "penalty_total": "30.00", "merchant_penalty_ratio": "0.80",
        "occurred_at": "2026-01-15T09:00:00Z", "recorded_at": "2026-01-15T09:00:01Z"
    })
    _, disp_q, _ = cli.req("GET", "/api/v1/disputes/DISP_M1_1")
    # 此时 M_DE_1 settled = 79.56 - 24.00 = 55.56；扣收 VAS 100 + 19% 税 = 119.00 -> 穿仓欠款 debt = 119.00 - 55.56 = 63.44！
    st_vas, r_vas, _ = cli.req("POST", "/api/v1/value-added/charge", {
        "charge_id": "VAS_M1_1", "merchant_id": "M_DE_1", "country": "DE", "currency": "EUR",
        "service_type": "AD_BOOST", "amount_ex_tax": "100.00", "tax_rate": "0.19",
        "occurred_at": "2026-01-16T09:00:00Z", "recorded_at": "2026-01-16T09:00:01Z"
    })
    _, bal_debt, _ = cli.req("GET", "/api/v1/accounts/M_DE_1/balance?currency=EUR")
    # 风控在 2026-01-18 调用 debt/clawback：自动将已满期的 O_R1_UNMATURED (78.00) 结转填平 63.44 欠款，剩余 available = 14.56！
    st_cb, r_cb, _ = cli.req("POST", "/api/v1/debt/clawback", {
        "clawback_id": "CLAW_M1_1", "merchant_id": "M_DE_1", "currency": "EUR",
        "recorded_at": "2026-01-18T10:00:00Z"
    })
    _, bal_after_cb, _ = cli.req("GET", "/api/v1/accounts/M_DE_1/balance?currency=EUR")
    # 同时核验争议罚没与 VAS 是否真实写进了总账（防 v1.0 只改账户表不写总账漏洞！）
    _, m1_led, _ = cli.req("GET", "/api/v1/orgs/M_DE_1/ledger?period=2026-01")
    led_m1_eur = ((m1_led.get("totals_by_currency") or {}).get("EUR") or {}).get("merchant_delta")

    debt_ok = (
        bal_frz.get("frozen_balance") == "50.00" and bal_frz.get("available_balance") == "29.56"
        and disp_q.get("status") == "RESOLVED" and disp_q.get("frozen_amount") == "0.00"
        and st_vas == 200 and r_vas.get("total_charged") == "119.00"
        and bal_debt.get("debt_balance") == "63.44" and bal_debt.get("available_balance") == "0.00"
        and st_cb == 200 and r_cb.get("recovered_amount") == "63.44" and r_cb.get("remaining_debt") == "0.00"
        and bal_after_cb.get("debt_balance") == "0.00" and bal_after_cb.get("available_balance") == "14.56"
        and led_m1_eur == "14.56"
    )
    a2.append(_chk(
        "A2-05",
        debt_ok,
        2.0,
        "争议冻结/商代连带扣罚总账闭环、增值扣费穿仓欠款与主动 clawback 提前结转填平",
        f"frz={bal_frz.get('available_balance')}, debt={bal_debt.get('debt_balance')}, cb={r_cb}, ledger_net={led_m1_eur}",
    ))

    # A2-06：骑手对账单、商家税票预览单、RBAC 403 与双时间线 as_of 回溯核验
    st_rs, r_stmt, _ = cli.req("GET", "/api/v1/riders/R_DE_GOLD/statement?currency=EUR", headers={"X-Actor-Id": "R_DE_GOLD"})
    st_rs_403, _, _ = cli.req("GET", "/api/v1/riders/R_DE_GOLD/statement?currency=EUR", headers={"X-Actor-Id": "M_DE_1"})
    st_inv, inv_p, _ = cli.req(
        "GET", "/api/v1/merchants/M_DE_1/invoices/preview?period=2026-01&currency=EUR",
        headers={"X-Actor-Id": "M_DE_1"},
    )
    st_inv_403, _, _ = cli.req(
        "GET", "/api/v1/merchants/M_DE_1/invoices/preview?period=2026-01&currency=EUR",
        headers={"X-Actor-Id": "M_DE_2"},
    )
    # as_of=2026-01-14T12:00:00Z 时 DISP_M1_1 仍处于 OPEN (frozen=50.00)，VAS 尚未发生
    _, bal_asof, _ = cli.req(
        "GET", "/api/v1/accounts/M_DE_1/balance?currency=EUR&as_of=2026-01-14T12:00:00Z",
        headers={"X-Actor-Id": "M_DE_1"},
    )
    stmt_ok = (
        st_rs == 200 and r_stmt.get("completed_orders_count") == 1 and r_stmt.get("cancelled_comp_count") == 1
        and r_stmt.get("total_earned") == "11.50"
        and st_rs_403 == 403 and st_inv_403 == 403
        and st_inv == 200 and inv_p.get("value_added_fees_ex_tax") == "100.00" and inv_p.get("value_added_tax") == "19.00"
        and bal_asof.get("frozen_balance") == "50.00" and bal_asof.get("debt_balance") == "0.00"
    )
    a2.append(_chk(
        "A2-06",
        stmt_ok,
        1.5,
        "骑手收入单、商家月度税票预览、跨主体 403 鉴权与历史时点 as_of 冻结还原",
        f"rider={r_stmt}, inv_vas={inv_p.get('value_added_fees_ex_tax')}, asof_frz={bal_asof.get('frozen_balance')}",
    ))

    # 释放 1 月剩余已到期 DE 订单，为第 3 轮提现对账准备充足 settled 余额
    cli.req("POST", "/api/v1/settlements/release", {
        "release_id": "REL_DE_JAN31", "country": "DE",
        "release_until": "2026-01-31T23:59:59Z", "recorded_at": "2026-01-31T23:59:59Z"
    })
    _, m3_jan_bal, _ = cli.req("GET", "/api/v1/accounts/M_DE_3/balance?currency=EUR")

    r2_state = {
        "r2_passed_ids": {c["id"] for c in a2 if c["passed"]},
        "m3_settled_jan": m3_jan_bal.get("settled_balance"),
        "m1_avail_jan": bal_after_cb.get("available_balance"),
    }
    return a2, a4, r2_state, reg_broken


def _run_stage3_global_and_invariants(
    cli: HttpClient,
    db_path: Path,
    r1_state: dict,
    r2_state: dict,
    scale_orders: int,
) -> tuple[list[dict], list[dict], int, int, int, dict]:
    """在挂载 Stage 1+2 线上库的终局 Round 3 服务上检验全量零回退、#29-#38 与全局不变量。"""
    a3: list[dict] = []
    a4_s3: list[dict] = []
    reg_broken = 0

    # A4-03：Round 2 → Round 3 在线迁移存活校验（M_DE_1、M_DE_3、M_JP_1、CAMP_DE_1、DISP_M1_1 全部完好）
    st_m1, b_m1, _ = cli.req("GET", "/api/v1/accounts/M_DE_1/balance?currency=EUR")
    st_m3, b_m3, _ = cli.req("GET", "/api/v1/accounts/M_DE_3/balance?currency=EUR")
    st_cp, c_d1, _ = cli.req("GET", "/api/v1/campaigns/CAMP_DE_1")
    st_dp, d_m1, _ = cli.req("GET", "/api/v1/disputes/DISP_M1_1")
    r3_survive_ok = (
        st_m1 == 200 and b_m1.get("available_balance") == "14.56"
        and st_m3 == 200 and b_m3.get("settled_balance") == "2550.00"
        and st_cp == 200 and c_d1.get("budget_used") == "14.00"
        and st_dp == 200 and d_m1.get("status") == "RESOLVED"
    )
    if "A2-05" in r2_state.get("r2_passed_ids", set()) and b_m1.get("available_balance") != "14.56":
        reg_broken += 1
    a4_s3.append(_chk(
        "A4-03",
        r3_survive_ok,
        1.0,
        "Round 2 → Round 3 在线平滑升级：前两轮账户、活动预算、争议与专属协议无损保留",
        f"m1_avail={b_m1.get('available_balance')}, m3_settled={b_m3.get('settled_balance')}, camp={c_d1.get('budget_used')}",
    ))

    # A4-04：终局服务对前两轮核心接口（建单、完单、权限、税票预览、骑手单）全量零回退回归探针
    st_rg_t, _, _ = cli.req("GET", "/api/v1/orgs/M_DE_2/tree", headers={"X-Actor-Id": "M_DE_1"})
    st_rg_r, _, _ = cli.req("GET", "/api/v1/rules/active?country=DE&at=2026-01-15T00:00:00Z")
    st_rg_s, _, _ = cli.req("GET", "/api/v1/riders/R_DE_GOLD/statement?currency=EUR")
    st_rg_i, _, _ = cli.req("GET", "/api/v1/merchants/M_DE_1/invoices/preview?period=2026-01&currency=EUR")
    reg_probe_ok = (st_rg_t == 403 and st_rg_r == 200 and st_rg_s == 200 and st_rg_i == 200)
    if not reg_probe_ok and r1_state.get("r1_passed_ids"):
        reg_broken += 1
    a4_s3.append(_chk(
        "A4-04",
        reg_probe_ok,
        1.0,
        "Round 3 终局版本下前两轮 28 个历史接口兼容性回归零退化",
        f"rbac={st_rg_t}, rule={st_rg_r}, rider_stmt={st_rg_s}, invoice={st_rg_i}",
    ))

    # A3-01：汇率牌价、点差报价（spread_bps）及跨币种订单下单日锁汇（退款不受后续汇率波动影响）
    cli.req("POST", "/api/v1/fx-rates/upsert", {
        "base_currency": "USD", "quote_currency": "EUR", "rate": "0.9000", "spread_bps": 40,
        "effective_date": "2026-02-01", "recorded_at": "2026-02-01T00:00:00Z"
    })
    cli.req("POST", "/api/v1/fx-rates/upsert", {
        "base_currency": "EUR", "quote_currency": "USD", "rate": "1.1000", "spread_bps": 50,
        "effective_date": "2026-02-01", "recorded_at": "2026-02-01T00:00:00Z"
    })
    st_qt, qt_res, _ = cli.req("GET", "/api/v1/fx-rates/quote?base=EUR&quote=USD&date=2026-02-05")
    # 下 USD 外币订单（不传 fx_rate，自动锁 2026-02-01 的 0.9000）
    cli.req("POST", "/api/v1/orders/create", _order_body(
        "O_R3_FX_USD", "DE", "S_DE_2", "R_DE_STD", "USD",
        [{"line_id": "L1", "sku": "FXB", "category": "FOOD", "unit_price": "107.00", "qty": 1}],
        "10.00", "10.00", "117.00", "2026-02-05T10:00:00Z", fx_rate=None,
    ))
    _, fx_cmp, _ = cli.req("POST", "/api/v1/orders/O_R3_FX_USD/complete", {
        "event_id": "EC_FX_USD", "rider_id": "R_DE_STD",
        "completed_at": "2026-02-05T10:30:00Z", "recorded_at": "2026-02-05T10:30:01Z"
    })
    # 02-10 汇率暴跌至 0.7000，随后 O_R3_FX_USD 全额 ORDER_ABORTED 退款（fx_rate=null）-> 必须沿用原单 0.9000 精确归零！
    cli.req("POST", "/api/v1/fx-rates/upsert", {
        "base_currency": "USD", "quote_currency": "EUR", "rate": "0.7000", "spread_bps": 40,
        "effective_date": "2026-02-10", "recorded_at": "2026-02-10T00:00:00Z"
    })
    cli.req("POST", "/api/v1/orders/O_R3_FX_USD/refunds", {
        "event_id": "EV_FX_REF", "refund_id": "REF_FX_USD", "reason": "ORDER_ABORTED",
        "line_refunds": [{"line_id": "L1", "refund_amount": "107.00"}],
        "refund_delivery_amount": "10.00", "total_refund_to_customer": "117.00",
        "fx_rate": None, "refunded_at": "2026-02-12T10:00:00Z", "recorded_at": "2026-02-12T10:00:01Z"
    })
    _, exp_fx, _ = cli.req("GET", "/api/v1/orders/O_R3_FX_USD/explain")
    sp_fx_after = exp_fx.get("net_splits") or {}
    fx_ok = (
        st_qt == 200 and qt_res.get("effective_rate_after_spread") == "1.0945"
        and (fx_cmp.get("splits") or {}).get("customer_paid") == "105.30"
        and all(sp_fx_after.get(k) == "0.00" for k in ("customer_paid", "merchant_net", "platform_net", "agent_net", "rider_net", "tax_amount"))
    )
    a3.append(_chk(
        "A3-01",
        fx_ok,
        1.2,
        "汇率点差折算报价（spread_bps）及跨币种订单/跨日退款锁汇零汇差残留",
        f"quote={qt_res.get('effective_rate_after_spread')}, fx_after={sp_fx_after}",
    ))

    # A3-02：提现欠款拦截、跨币种扣点差打款、银行水单含手续费核销及无单号子集和自动凑单
    # 先给新商家 M_DE_DEBT 制造欠款，验证 debt_balance > 0 时拦截提现
    cli.req("POST", "/api/v1/orgs/upsert", {
        "change_id": "CHG_M_DEBT", "node_id": "M_DE_DEBT", "node_type": "MERCHANT", "parent_id": "AG_DE_1",
        "country": "DE", "effective_from": "2026-01-01T00:00:00Z", "recorded_at": "2026-01-01T00:00:00Z", "metadata": {}
    })
    cli.req("POST", "/api/v1/value-added/charge", {
        "charge_id": "VAS_DEBT_BLK", "merchant_id": "M_DE_DEBT", "country": "DE", "currency": "EUR",
        "service_type": "SAAS", "amount_ex_tax": "20.00", "tax_rate": "0.00",
        "occurred_at": "2026-02-02T00:00:00Z", "recorded_at": "2026-02-02T00:00:01Z"
    })
    st_wd_debt, _, _ = cli.req("POST", "/api/v1/withdrawals/request", {
        "withdrawal_id": "WD_BLOCKED_DEBT", "entity_id": "M_DE_DEBT", "amount": "5.00",
        "currency": "EUR", "payout_currency": "EUR", "requested_at": "2026-02-03T00:00:00Z", "recorded_at": "2026-02-03T00:00:01Z"
    })

    # M_DE_3 发起 1 笔跨币种 USD 提现 (100 EUR -> 109.45 USD) + 3 笔 EUR 提现 (30, 45, 70)，以及骑手 R_DE_GOLD 提现
    st_w_usd, r_w_usd, _ = cli.req("POST", "/api/v1/withdrawals/request", {
        "withdrawal_id": "WD_M3_USD", "entity_id": "M_DE_3", "amount": "100.00",
        "currency": "EUR", "payout_currency": "USD",
        "requested_at": "2026-02-05T10:00:00Z", "recorded_at": "2026-02-05T10:00:01Z"
    })
    for wid_e, amt_e, t_e in [
        ("WD_M3_E1", "30.00", "2026-02-05T11:01:00Z"),
        ("WD_M3_E2", "45.00", "2026-02-05T11:02:00Z"),
        ("WD_M3_E3", "70.00", "2026-02-05T11:03:00Z"),
    ]:
        cli.req("POST", "/api/v1/withdrawals/request", {
            "withdrawal_id": wid_e, "entity_id": "M_DE_3", "amount": amt_e,
            "currency": "EUR", "payout_currency": "EUR", "requested_at": t_e, "recorded_at": t_e
        })
    st_w_rider, _, _ = cli.req("POST", "/api/v1/withdrawals/request", {
        "withdrawal_id": "WD_RIDER_1", "entity_id": "R_DE_GOLD", "amount": "5.00",
        "currency": "EUR", "payout_currency": "EUR",
        "requested_at": "2026-02-05T12:00:00Z", "recorded_at": "2026-02-05T12:00:01Z"
    })

    # 银行水单对账：BTX_USD 实付 107.45 + 手续费 2.00 == 109.45；BTX_SUBSET 无单号实付 98.50 + 手续费 1.50 == 100.00 (自动凑中 E1=30 + E3=70！)
    st_bs, r_bs, _ = cli.req("POST", "/api/v1/reconciliation/bank-statements", {
        "batch_id": "BAT_R3_1", "atomic": True, "recorded_at": "2026-02-06T18:00:00Z",
        "statements": [
            {
                "bank_txn_id": "BTX_M3_USD", "entity_id": "M_DE_3", "currency": "USD",
                "paid_amount": "107.45", "bank_fee": "2.00", "paid_at": "2026-02-06T17:00:00Z",
                "withdrawal_ids": ["WD_M3_USD"]
            },
            {
                "bank_txn_id": "BTX_M3_SUBSET", "entity_id": "M_DE_3", "currency": "EUR",
                "paid_amount": "98.50", "bank_fee": "1.50", "paid_at": "2026-02-06T17:30:00Z",
                "withdrawal_ids": []
            },
        ]
    })
    _, b_m3_wd, _ = cli.req("GET", "/api/v1/accounts/M_DE_3/balance?currency=EUR")
    bs_res = {x["bank_txn_id"]: x for x in (r_bs.get("results") or [])}
    recon_ok = (
        st_wd_debt == 409
        and st_w_usd == 200 and r_w_usd.get("payout_amount") == "109.45"
        and st_w_rider == 200
        and st_bs == 200
        and (bs_res.get("BTX_M3_USD") or {}).get("status") == "MATCHED"
        and (bs_res.get("BTX_M3_SUBSET") or {}).get("status") == "MATCHED"
        and set((bs_res.get("BTX_M3_SUBSET") or {}).get("matched_withdrawal_ids") or []) == {"WD_M3_E1", "WD_M3_E3"}
        and b_m3_wd.get("withdrawn_total") == "200.00" and b_m3_wd.get("pending_withdrawal") == "45.00"
    )
    a3.append(_chk(
        "A3-02",
        recon_ok,
        1.5,
        "欠款拦截提现、多主体跨币种打款、银行水单手续费容差及无单号子集自动凑单",
        f"debt_blk={st_wd_debt}, usd_payout={r_w_usd.get('payout_amount')}, subset={bs_res.get('BTX_M3_SUBSET')}, wd_tot={b_m3_wd.get('withdrawn_total')}",
    ))

    # A3-03：银行退汇冲正（reconciliation/bank-return）退回本金并扣除退汇费入总账
    st_ret, r_ret, _ = cli.req("POST", "/api/v1/reconciliation/bank-return", {
        "return_id": "RET_M3_USD", "withdrawal_id": "WD_M3_USD", "return_fee": "6.00",
        "reason": "ACCOUNT_FROZEN", "returned_at": "2026-02-08T10:00:00Z", "recorded_at": "2026-02-08T10:00:01Z"
    })
    _, b_m3_ret, _ = cli.req("GET", "/api/v1/accounts/M_DE_3/balance?currency=EUR")
    # 退回 100.00 EUR 已核销提现（withdrawn_total 从 200 降为 100），并扣 6.00 EUR 退票费入总账（settled 从 2550 降为 2544）
    ret_ok = (
        st_ret == 200 and r_ret.get("status") == "RETURNED"
        and b_m3_ret.get("withdrawn_total") == "100.00"
        and b_m3_ret.get("settled_balance") == "2544.00"
    )
    a3.append(_chk(
        "A3-03",
        ret_ok,
        1.2,
        "银行退汇重入账恢复提现本金并写入 BANK_RETURN_FEE 总账分录",
        f"ret={r_ret}, m3_after_ret={b_m3_ret}",
    ))

    # A3-04：门店所有权双模式并购过户（CLEAN_CUTOFF vs ASSUME_LIABILITIES）全链路对比
    for nid, ntype, pid in [
        ("M_CLEAN_OLD", "MERCHANT", "AG_DE_1"),
        ("M_CLEAN_NEW", "MERCHANT", "AG_DE_2"),
        ("S_TRF_CLEAN", "STORE", "M_CLEAN_OLD"),
        ("M_ASSUME_OLD", "MERCHANT", "AG_DE_1"),
        ("M_ASSUME_NEW", "MERCHANT", "AG_DE_2"),
        ("S_TRF_ASSUME", "STORE", "M_ASSUME_OLD"),
    ]:
        cli.req("POST", "/api/v1/orgs/upsert", {
            "change_id": f"CHG_{nid}", "node_id": nid, "node_type": ntype, "parent_id": pid,
            "country": "DE", "effective_from": "2026-03-01T00:00:00Z", "recorded_at": "2026-03-01T00:00:00Z", "metadata": {}
        })

    # 过户前在两家店各下一笔未释放大单（各 12840.00 含税 FOOD -> ex_tax = 12000.00，跨年度返点线！）
    for oid_t, sid_t in [("O_CLEAN_PRE", "S_TRF_CLEAN"), ("O_ASSUME_PRE", "S_TRF_ASSUME")]:
        cli.req("POST", "/api/v1/orders/create", _order_body(
            oid_t, "DE", sid_t, "R_DE_STD", "EUR",
            [{"line_id": "L1", "sku": "BANQUET", "category": "FOOD", "unit_price": "12840.00", "qty": 1}],
            "0.00", "0.00", "12840.00", "2026-03-20T12:00:00Z",
        ))
        cli.req("POST", f"/api/v1/orders/{oid_t}/complete", {
            "event_id": f"EC_{oid_t}", "rider_id": "R_DE_STD",
            "completed_at": "2026-03-20T12:40:00Z", "recorded_at": "2026-03-20T12:40:01Z"
        })

    # 2026-04-01 执行双模式过户
    cli.req("POST", "/api/v1/stores/S_TRF_CLEAN/transfer", {
        "transfer_id": "TRF_CLEAN_1", "new_merchant_id": "M_CLEAN_NEW", "transfer_mode": "CLEAN_CUTOFF",
        "effective_from": "2026-04-01T00:00:00Z", "recorded_at": "2026-04-01T00:00:02Z"
    })
    cli.req("POST", "/api/v1/stores/S_TRF_ASSUME/transfer", {
        "transfer_id": "TRF_ASSUME_1", "new_merchant_id": "M_ASSUME_NEW", "transfer_mode": "ASSUME_LIABILITIES",
        "effective_from": "2026-04-01T00:00:00Z", "recorded_at": "2026-04-01T00:00:02Z"
    })

    # 2026-04-05 批量释放 -> CLEAN_CUTOFF 的在途款进 M_CLEAN_OLD；ASSUME_LIABILITIES 的在途款进 M_ASSUME_NEW！
    cli.req("POST", "/api/v1/settlements/release", {
        "release_id": "REL_DE_APR05", "country": "DE",
        "release_until": "2026-04-05T00:00:00Z", "recorded_at": "2026-04-05T00:00:02Z"
    })
    # 2026-04-10 两笔老订单各发生 1070.00 (ex_tax=1000) 的 FOOD_QUALITY 售后退款
    for oid_t in ("O_CLEAN_PRE", "O_ASSUME_PRE"):
        cli.req("POST", f"/api/v1/orders/{oid_t}/refunds", {
            "event_id": f"EV_POST_TRF_{oid_t}", "refund_id": f"REF_POST_{oid_t}", "reason": "FOOD_QUALITY",
            "line_refunds": [{"line_id": "L1", "refund_amount": "1070.00"}],
            "refund_delivery_amount": "0.00", "total_refund_to_customer": "1070.00",
            "fx_rate": None, "refunded_at": "2026-04-10T10:00:00Z", "recorded_at": "2026-04-10T10:00:02Z"
        })

    _, b_c_old, _ = cli.req("GET", "/api/v1/accounts/M_CLEAN_OLD/balance?currency=EUR")
    _, b_c_new, _ = cli.req("GET", "/api/v1/accounts/M_CLEAN_NEW/balance?currency=EUR")
    _, b_a_old, _ = cli.req("GET", "/api/v1/accounts/M_ASSUME_OLD/balance?currency=EUR")
    _, b_a_new, _ = cli.req("GET", "/api/v1/accounts/M_ASSUME_NEW/balance?currency=EUR")

    trf_ok = (
        _d(b_c_old.get("settled_balance", "0")) > Decimal("8000")
        and b_c_new.get("settled_balance") == "0.00"
        and b_a_old.get("settled_balance") == "0.00"
        and b_a_new.get("settled_balance") == b_c_old.get("settled_balance")
    )
    a3.append(_chk(
        "A3-04",
        trf_ok,
        1.6,
        "门店 CLEAN_CUTOFF vs ASSUME_LIABILITIES 双模式过户：在途款承接与过户后老单退款归属隔离",
        f"clean=({b_c_old.get('settled_balance')}, {b_c_new.get('settled_balance')}), assume=({b_a_old.get('settled_balance')}, {b_a_new.get('settled_balance')})",
    ))

    # A3-05：全年期间关账锁定 + 无 target_period 入参下年度返点与累进佣金跨期追溯重算（自动寻址 2027-01）
    closed_months = ["2026-01", "2026-02", "2026-03", "2026-04", "2026-12"]
    for pm in closed_months:
        cli.req("POST", "/api/v1/periods/close", {
            "country": "DE", "period": pm, "closed_at": "2027-01-01T00:00:00Z"
        })
    st_ps, p_stat, _ = cli.req("GET", "/api/v1/periods/status?country=DE")
    _, snap_before_recalc, _ = cli.req("GET", "/api/v1/audit/snapshot", headers={"X-Actor-Id": "HQ"})
    frozen_2026_ids = {
        e["entry_id"]
        for e in (snap_before_recalc.get("ledger_entries") or [])
        if e.get("country") == "DE" and str(e.get("period", "")).startswith("2026-")
    }

    # 发布追溯升级规则 RULE_DE_V2（年度返点自 1% 提升至 2.5%）
    cli.req("POST", "/api/v1/rules/publish", {
        "rule_id": "RULE_DE_V2_RETRO", "country": "DE", "settlement_currency": "EUR", "currency_decimals": 2,
        "effective_from": "2026-01-01T00:00:00Z", "effective_to": None, "published_at": "2027-01-02T00:00:00Z",
        "tax_mode": "INCLUSIVE", "default_tax_rate": "0.19",
        "category_tax_rates": {"FOOD": "0.07", "BEVERAGE": "0.19", "PACKAGING": "0.00"},
        "settlement_delay_days": 3,
        "commission_tiers": [
            {"min_gmv": "0.00", "max_gmv": "10000.00", "platform_rate": "0.18", "agent_rate": "0.04"},
            {"min_gmv": "10000.00", "max_gmv": None, "platform_rate": "0.14", "agent_rate": "0.03"},
        ],
        "annual_rebate_tiers": [{"min_annual_gmv": "10000.00", "rebate_rate": "0.025"}],
        "ext_config": {},
    })

    st_rc1, rc1, _ = cli.req("POST", "/api/v1/rebates/recalculate", {
        "recalc_id": "REB_2026_RUN1", "country": "DE", "year": 2026,
        "recalculated_at": "2027-01-05T00:00:00Z"
    })
    st_rc2, rc2, _ = cli.req("POST", "/api/v1/rebates/recalculate", {
        "recalc_id": "REB_2026_RUN2", "country": "DE", "year": 2026,
        "recalculated_at": "2027-01-06T00:00:00Z"
    })
    adjs_rc1 = {x["merchant_id"]: x for x in (rc1.get("adjustments") or [])}
    # M_CLEAN_OLD 与 M_ASSUME_NEW 各持有净 11000 EUR 年度有效 GMV（12000 - 1000 退单 >= 10000），而 M_ASSUME_OLD 应为无调整！
    recalc_ok = (
        st_ps == 200 and st_rc1 == 200
        and rc1.get("resolved_period") == "2027-01"
        and "M_CLEAN_OLD" in adjs_rc1 and "M_ASSUME_NEW" in adjs_rc1
        and "M_ASSUME_OLD" not in adjs_rc1
        and _d(adjs_rc1["M_ASSUME_NEW"]["delta_merchant_net"]) > Decimal("0")
        and (_d(adjs_rc1["M_ASSUME_NEW"]["delta_merchant_net"]) + _d(adjs_rc1["M_ASSUME_NEW"]["delta_platform_net"]) + _d(adjs_rc1["M_ASSUME_NEW"]["delta_agent_net"])) == Decimal("0")
        and st_rc2 == 200 and len(rc2.get("adjustments") or []) == 0
    )
    a3.append(_chk(
        "A3-05",
        recalc_ok,
        1.5,
        "封账不可变保护与无 target_period 提示下跨期自动路由追溯重算（结合承债过户归属）",
        f"resolved={rc1.get('resolved_period')}, assume_new={adjs_rc1.get('M_ASSUME_NEW')}, repeat={rc2.get('adjustments')}",
    ))

    # A3-06：总部审计快照权限（非 HQ 403）、已封账期间零篡改校验（inv2）及全局总账五方守恒与定点数格式扫描（inv1）
    st_snap_403, _, _ = cli.req("GET", "/api/v1/audit/snapshot", headers={"X-Actor-Id": "M_DE_1"})
    st_snap_hq, snap_end, _ = cli.req("GET", "/api/v1/audit/snapshot", headers={"X-Actor-Id": "HQ"})
    st_snap_asof, snap_early, _ = cli.req("GET", "/api/v1/audit/snapshot?as_of=2026-01-05T00:00:00Z", headers={"X-Actor-Id": "HQ"})

    inv1_violations = 0
    inv2_violations = 0
    after_2026_ids = {
        e["entry_id"]
        for e in (snap_end.get("ledger_entries") or [])
        if e.get("country") == "DE" and str(e.get("period", "")).startswith("2026-") and str(e.get("period")) in set(closed_months)
    }
    if after_2026_ids != frozen_2026_ids:
        inv2_violations += abs(len(after_2026_ids ^ frozen_2026_ids)) or 1

    for le in (snap_end.get("ledger_entries") or []):
        exp_dec = 0 if le.get("currency") == "JPY" else 2
        legs = ("merchant_delta", "platform_delta", "agent_delta", "rider_delta", "tax_delta", "customer_cash_delta")
        if not all(_valid_dec_str(le.get(k), exp_dec) for k in legs):
            inv1_violations += 1
            continue
        try:
            s5 = sum(_d(le[k]) for k in legs[:5])
            if s5 != _d(le["customer_cash_delta"]):
                inv1_violations += 1
        except (InvalidOperation, KeyError):
            inv1_violations += 1

    for acc in (snap_end.get("accounts") or []):
        exp_dec = 0 if acc.get("currency") == "JPY" else 2
        for bk in ("pending_balance", "settled_balance", "frozen_balance", "debt_balance", "withdrawn_total", "pending_withdrawal", "available_balance"):
            if not _valid_dec_str(acc.get(bk), exp_dec):
                inv1_violations += 1
                break

    snap_ok = (
        st_snap_403 == 403 and st_snap_hq == 200 and st_snap_asof == 200
        and len(snap_end.get("ledger_entries") or []) > len(snap_early.get("ledger_entries") or []) >= 1
        and inv1_violations == 0 and inv2_violations == 0
    )
    a3.append(_chk(
        "A3-06",
        snap_ok,
        1.0,
        "总部审计快照鉴权、双时间线快照回溯、全量分录五方守恒与定点数精度扫描",
        f"403={st_snap_403}, entries={len(snap_end.get('ledger_entries') or [])}, inv1={inv1_violations}, inv2={inv2_violations}",
    ))

    # -------------------- B1 查询规模放大与 SQL 计数采样 --------------------
    _, h_pre, _ = cli.req("GET", "/health", record_trace=False)
    q_before = h_pre.get("db_queries_total")
    req_before = cli.request_count

    t0_s = time.perf_counter()
    for _ in range(4):
        cli.req("GET", "/api/v1/accounts/M_DE_3/balance?currency=EUR", record_trace=False)
        cli.req("GET", "/api/v1/orgs/M_DE_3/ledger?period=2026-01", record_trace=False)
    small_probe_sec = max(0.0005, (time.perf_counter() - t0_s) / 8.0)

    for idx_sc in range(scale_orders):
        oid_s = f"O_SCALE_{idx_sc:04d}"
        cli.req("POST", "/api/v1/orders/create", _order_body(
            oid_s, "DE", "S_DE_3", "R_DE_STD", "EUR",
            [{"line_id": "L1", "sku": "SC", "category": "FOOD", "unit_price": "21.40", "qty": 1}],
            "2.00", "2.00", "23.40", f"2026-05-{(idx_sc % 28) + 1:02d}T12:00:00Z",
        ), record_trace=False)
        cli.req("POST", f"/api/v1/orders/{oid_s}/complete", {
            "event_id": f"EC_SC_{idx_sc:04d}", "rider_id": "R_DE_STD",
            "completed_at": f"2026-05-{(idx_sc % 28) + 1:02d}T12:20:00Z",
            "recorded_at": f"2026-05-{(idx_sc % 28) + 1:02d}T12:20:01Z",
        }, record_trace=False)

    t0_l = time.perf_counter()
    for _ in range(4):
        cli.req("GET", "/api/v1/accounts/M_DE_3/balance?currency=EUR", record_trace=False)
        cli.req("GET", "/api/v1/orgs/M_DE_3/ledger?period=2026-05", record_trace=False)
    large_probe_sec = max(0.0005, (time.perf_counter() - t0_l) / 8.0)

    _, h_post, _ = cli.req("GET", "/health", record_trace=False)
    q_after = h_post.get("db_queries_total")
    req_delta = max(1, cli.request_count - req_before)
    sql_per_req = (
        float(q_after - q_before) / req_delta
        if (isinstance(q_before, int) and isinstance(q_after, int) and q_after >= q_before)
        else None
    )

    perf_stats = {
        "query_scale_ratio": round(large_probe_sec / small_probe_sec, 3),
        "sql_per_request": sql_per_req,
        "has_secondary_indexes": _has_sqlite_secondary_indexes(db_path),
    }
    return a3, a4_s3, inv1_violations, inv2_violations, reg_broken, perf_stats


# ==============================================================================
# Wave 2：三资金池高并发争抢（C1） + 多阶段全逆序与重复风暴收敛（C2）
# ==============================================================================
def _run_wave2_concurrency_and_ooo(cli: HttpClient, cfg: dict) -> dict:
    wl_cfg = cfg.get("workload") or {}
    racers = int(wl_cfg.get("wave2_campaign_racers", 30))
    workers = int(wl_cfg.get("wave2_concurrent_workers", 16))
    wd_attempts = int(wl_cfg.get("wave2_withdrawal_attempts", 28))
    dup_copies = int(wl_cfg.get("wave2_duplicate_copies", 6))

    cli.req("POST", "/admin/reset", {}, wave="w2")
    for nid, ntype, pid in [
        ("HQ", "HQ", None),
        ("AG_W2", "AGENT", "HQ"),
        ("M_W2_A", "MERCHANT", "AG_W2"),
        ("M_W2_B", "MERCHANT", "AG_W2"),
        ("S_W2_A", "STORE", "M_W2_A"),
        ("S_W2_B", "STORE", "M_W2_B"),
    ]:
        cli.req("POST", "/api/v1/orgs/upsert", {
            "change_id": f"W2_{nid}", "node_id": nid, "node_type": ntype, "parent_id": pid,
            "country": "DE", "effective_from": "2026-01-01T00:00:00Z", "recorded_at": "2026-01-01T00:00:00Z", "metadata": {}
        }, wave="w2")
    cli.req("POST", "/api/v1/riders/upsert", {
        "rider_id": "R_W2", "agent_id": "AG_W2", "country": "DE", "tier": "STANDARD",
        "effective_from": "2026-01-01T00:00:00Z", "recorded_at": "2026-01-01T00:00:00Z"
    }, wave="w2")
    cli.req("POST", "/api/v1/rules/publish", {
        "rule_id": "RULE_W2_DE", "country": "DE", "settlement_currency": "EUR", "currency_decimals": 2,
        "effective_from": "2026-01-01T00:00:00Z", "effective_to": None, "published_at": "2026-01-01T00:00:00Z",
        "tax_mode": "INCLUSIVE", "default_tax_rate": "0.07", "category_tax_rates": {"FOOD": "0.07"},
        "settlement_delay_days": 0,
        "commission_tiers": [{"min_gmv": "0.00", "max_gmv": None, "platform_rate": "0.16", "agent_rate": "0.04"}],
        "annual_rebate_tiers": [], "ext_config": {},
    }, wave="w2")

    c1_checks: list[dict] = []
    c2_checks: list[dict] = []
    overdraw_violations = 0

    # ---------- C1-01：30 路并发疯抢有限预算活动池（budget_cap=70.00，每单补贴 7.00 -> 严格只放行 10 单！） ----------
    cli.req("POST", "/api/v1/campaigns/upsert", {
        "campaign_id": "CAMP_RACE", "country": "DE", "currency": "EUR", "budget_cap": "70.00",
        "platform_ratio": "0.60", "agent_ratio": "0.10", "merchant_ratio": "0.30",
        "min_order_amount": "20.00", "allowed_categories": ["FOOD"],
        "effective_from": "2026-01-01T00:00:00Z", "effective_to": None, "recorded_at": "2026-01-01T00:00:00Z"
    }, wave="w2")

    def _race_campaign_order(i: int) -> int:
        st, _, _ = cli.req("POST", "/api/v1/orders/create", _order_body(
            f"O_CRACE_{i:03d}", "DE", "S_W2_A", "R_W2", "EUR",
            [{"line_id": "L1", "sku": "B1", "category": "FOOD", "unit_price": "53.50", "qty": 1}],
            "0.00", "0.00", "43.50", "2026-01-05T10:00:00Z",
            coupons=[{"campaign_id": "CAMP_RACE", "discount_amount": "10.00", "platform_ratio": "0.60", "agent_ratio": "0.10", "merchant_ratio": "0.30"}],
        ), wave="w2", record_trace=False)
        return st

    with ThreadPoolExecutor(max_workers=workers) as ex:
        race_statuses = list(ex.map(_race_campaign_order, range(racers)))
    _, camp_r, _ = cli.req("GET", "/api/v1/campaigns/CAMP_RACE", wave="w2")
    ok_200 = race_statuses.count(200)
    rej_409 = sum(1 for s in race_statuses if s in (409, 400))
    used_dec = _d(camp_r.get("budget_used", "999"))
    if used_dec > Decimal("70.00") or ok_200 > 10:
        overdraw_violations += 1
    c1_checks.append(_chk(
        "C1-01",
        ok_200 == 10 and rej_409 == (racers - 10) and camp_r.get("budget_used") == "70.00" and camp_r.get("budget_remaining") == "0.00",
        3.5,
        "30 路高并发争抢营销活动预算池（上限 70.00，每单补贴 7.00），精准放行 10 单零超支",
        f"200={ok_200}, 409={rej_409}, used={camp_r.get('budget_used')}",
    ))

    # ---------- C1-02：28 路高并发提现争抢同一商家 100.00 可用余额（每笔 15.00，最多成功 6 笔=90.00） ----------
    # M_W2_B 完单并释放 125.00 货款 -> 扣除 20% 佣金（107*1.25? 用精确金额：FOOD 133.75 -> ex_tax=125.00, 20% comm=25.00 -> merchant_net=100.00！）
    cli.req("POST", "/api/v1/orders/create", _order_body(
        "O_W2_SEED", "DE", "S_W2_B", "R_W2", "EUR",
        [{"line_id": "L1", "sku": "SEED", "category": "FOOD", "unit_price": "133.75", "qty": 1}],
        "0.00", "0.00", "133.75", "2026-01-06T10:00:00Z",
    ), wave="w2")
    cli.req("POST", "/api/v1/orders/O_W2_SEED/complete", {
        "event_id": "EC_W2_SEED", "rider_id": "R_W2",
        "completed_at": "2026-01-06T10:10:00Z", "recorded_at": "2026-01-06T10:10:01Z"
    }, wave="w2")
    cli.req("POST", "/api/v1/settlements/release", {
        "release_id": "REL_W2_SEED", "country": "DE",
        "release_until": "2026-01-07T00:00:00Z", "recorded_at": "2026-01-07T00:00:01Z"
    }, wave="w2")

    def _race_withdraw(i: int) -> int:
        st, _, _ = cli.req("POST", "/api/v1/withdrawals/request", {
            "withdrawal_id": f"WD_RACE_{i:03d}", "entity_id": "M_W2_B", "amount": "15.00",
            "currency": "EUR", "payout_currency": "EUR",
            "requested_at": "2026-01-08T10:00:00Z", "recorded_at": "2026-01-08T10:00:01Z"
        }, wave="w2", record_trace=False)
        return st

    with ThreadPoolExecutor(max_workers=workers) as ex:
        wd_statuses = list(ex.map(_race_withdraw, range(wd_attempts)))
    _, b_w2b, _ = cli.req("GET", "/api/v1/accounts/M_W2_B/balance?currency=EUR", wave="w2")
    wd_ok_cnt = wd_statuses.count(200)
    avail_b = _d(b_w2b.get("available_balance", "-1"))
    pend_wd_b = _d(b_w2b.get("pending_withdrawal", "999"))
    if avail_b < Decimal("0") or pend_wd_b > Decimal("100.00") or wd_ok_cnt > 6:
        overdraw_violations += 1
    c1_checks.append(_chk(
        "C1-02",
        wd_ok_cnt == 6 and pend_wd_b == Decimal("90.00") and avail_b == Decimal("10.00") and 500 not in wd_statuses,
        3.0,
        "28 路高并发提现争抢 100.00 余额（每笔 15.00），精准放行 6 笔且零负余额/零 500",
        f"200={wd_ok_cnt}, pend_wd={pend_wd_b}, avail={avail_b}",
    ))

    # ---------- C1-03：并发部分退款 + 争议冻结 + 提现三池交叉读写锁竞争 ----------
    cli.req("POST", "/api/v1/orders/create", _order_body(
        "O_W2_MIX", "DE", "S_W2_A", "R_W2", "EUR",
        [{"line_id": "L1", "sku": "MIX", "category": "FOOD", "unit_price": "267.50", "qty": 1}],
        "0.00", "0.00", "267.50", "2026-01-09T10:00:00Z",
    ), wave="w2")
    cli.req("POST", "/api/v1/orders/O_W2_MIX/complete", {
        "event_id": "EC_W2_MIX", "rider_id": "R_W2",
        "completed_at": "2026-01-09T10:20:00Z", "recorded_at": "2026-01-09T10:20:01Z"
    }, wave="w2")
    cli.req("POST", "/api/v1/settlements/release", {
        "release_id": "REL_W2_MIX", "country": "DE",
        "release_until": "2026-01-10T00:00:00Z", "recorded_at": "2026-01-10T00:00:01Z"
    }, wave="w2")

    mix_tasks = []
    for i in range(6):
        mix_tasks.append(("REF", i))
        mix_tasks.append(("DISP", i))
        mix_tasks.append(("WD", i))

    def _run_mix(task: tuple[str, int]) -> int:
        kind, idx = task
        if kind == "REF":
            st, _, _ = cli.req("POST", "/api/v1/orders/O_W2_MIX/refunds", {
                "event_id": f"EMIX_R_{idx}", "refund_id": f"RMIX_{idx}", "reason": "FOOD_QUALITY",
                "line_refunds": [{"line_id": "L1", "refund_amount": "10.70"}],
                "refund_delivery_amount": "0.00", "total_refund_to_customer": "10.70",
                "fx_rate": None, "refunded_at": "2026-01-11T10:00:00Z", "recorded_at": "2026-01-11T10:00:01Z"
            }, wave="w2", record_trace=False)
            return st
        if kind == "DISP":
            st, _, _ = cli.req("POST", "/api/v1/disputes/open", {
                "dispute_id": f"DMIX_{idx}", "order_id": "O_W2_MIX", "merchant_id": "M_W2_A",
                "freeze_amount": "12.00", "currency": "EUR", "reason": "mix",
                "opened_at": "2026-01-11T10:01:00Z", "recorded_at": "2026-01-11T10:01:01Z"
            }, wave="w2", record_trace=False)
            return st
        st, _, _ = cli.req("POST", "/api/v1/withdrawals/request", {
            "withdrawal_id": f"WMIX_{idx}", "entity_id": "M_W2_A", "amount": "25.00",
            "currency": "EUR", "payout_currency": "EUR",
            "requested_at": "2026-01-11T10:02:00Z", "recorded_at": "2026-01-11T10:02:01Z"
        }, wave="w2", record_trace=False)
        return st

    with ThreadPoolExecutor(max_workers=workers) as ex:
        mix_codes = list(ex.map(_run_mix, mix_tasks))
    _, b_mix_a, _ = cli.req("GET", "/api/v1/accounts/M_W2_A/balance?currency=EUR", wave="w2")
    no_5xx = all(c < 500 for c in mix_codes)
    if _d(b_mix_a.get("available_balance", "-1")) < Decimal("0"):
        overdraw_violations += 1
    c1_checks.append(_chk(
        "C1-03",
        no_5xx and _d(b_mix_a.get("available_balance", "-1")) >= Decimal("0") and b_mix_a.get("frozen_balance") == "72.00",
        2.5,
        "并发部分退款、争议挂冻与提现三资金池交叉竞争零锁崩溃且账实自洽",
        f"codes={set(mix_codes)}, m_w2_a={b_mix_a}",
    ))

    # ---------- C2-01：三阶段全逆序投递收敛（先退单→再完单→最后建单；先银行水单→后提现） ----------
    # 1) 售后退款最先到达 -> 202 PENDING_ORDER
    st_r_first, r_rf, _ = cli.req("POST", "/api/v1/orders/O_W2_INV/refunds", {
        "event_id": "EINV_REF", "refund_id": "REF_W2_INV", "reason": "FOOD_QUALITY",
        "line_refunds": [{"line_id": "L1", "refund_amount": "21.40"}],
        "refund_delivery_amount": "0.00", "total_refund_to_customer": "21.40",
        "fx_rate": None, "refunded_at": "2026-01-15T11:00:00Z", "recorded_at": "2026-01-15T11:00:01Z"
    }, wave="w2")
    # 2) 完单事件第二到达 -> 202/200 PENDING_CREATE
    st_c_sec, _, _ = cli.req("POST", "/api/v1/orders/O_W2_INV/complete", {
        "event_id": "EINV_CMP", "rider_id": "R_W2",
        "completed_at": "2026-01-15T10:30:00Z", "recorded_at": "2026-01-15T10:30:01Z"
    }, wave="w2")
    # 3) 建单事件最后到达（FOOD 107.00 -> ex_tax=100, merchant=80；冲销 21.40 退单 -> ex_tax=20, merchant=-16 -> 净 64.00！）
    st_o_last, _, _ = cli.req("POST", "/api/v1/orders/create", _order_body(
        "O_W2_INV", "DE", "S_W2_B", "R_W2", "EUR",
        [{"line_id": "L1", "sku": "INV", "category": "FOOD", "unit_price": "107.00", "qty": 1}],
        "5.00", "5.00", "112.00", "2026-01-15T10:00:00Z", recorded_at="2026-01-15T11:05:00Z",
    ), wave="w2")
    _, exp_inv, _ = cli.req("GET", "/api/v1/orders/O_W2_INV/explain", wave="w2")
    cli.req("POST", "/api/v1/settlements/release", {
        "release_id": "REL_W2_INV", "country": "DE",
        "release_until": "2026-01-16T00:00:00Z", "recorded_at": "2026-01-16T00:00:01Z"
    }, wave="w2")

    # 4) 银行水单早于提现申请先到 -> 先暂存 UNMATCHED，提现到达后自动配平为 RECONCILED！
    st_bs_early, r_bs_early, _ = cli.req("POST", "/api/v1/reconciliation/bank-statements", {
        "batch_id": "BAT_OOO_WD", "atomic": True, "recorded_at": "2026-01-16T09:00:00Z",
        "statements": [{
            "bank_txn_id": "BTX_EARLY_1", "entity_id": "M_W2_B", "currency": "EUR",
            "paid_amount": "39.00", "bank_fee": "1.00", "paid_at": "2026-01-16T08:50:00Z",
            "withdrawal_ids": ["WD_LATE_ARRIVE"]
        }]
    }, wave="w2")
    st_wd_late, _, _ = cli.req("POST", "/api/v1/withdrawals/request", {
        "withdrawal_id": "WD_LATE_ARRIVE", "entity_id": "M_W2_B", "amount": "40.00",
        "currency": "EUR", "payout_currency": "EUR",
        "requested_at": "2026-01-16T08:00:00Z", "recorded_at": "2026-01-16T09:05:00Z"
    }, wave="w2")
    _, snap_w2, _ = cli.req("GET", "/api/v1/audit/snapshot", headers={"X-Actor-Id": "HQ"}, wave="w2")
    wd_late_obj = next((w for w in (snap_w2.get("withdrawals") or []) if w.get("withdrawal_id") == "WD_LATE_ARRIVE"), {})
    sp_inv = exp_inv.get("net_splits") or {}

    ooo_ok = (
        st_r_first in (200, 202) and st_c_sec in (200, 202) and st_o_last == 200
        and exp_inv.get("status") == "COMPLETED"
        and sp_inv.get("merchant_net") == "64.00" and sp_inv.get("customer_paid") == "90.60"
        and st_bs_early == 200 and st_wd_late == 200
        and wd_late_obj.get("status") == "RECONCILED"
        and len(snap_w2.get("pending_out_of_order") or []) == 0
    )
    c2_checks.append(_chk(
        "C2-01",
        ooo_ok,
        4.5,
        "三阶段全逆序事件流（退单→完单→建单 & 银行水单→提现）自动汇合收敛且暂存池清空",
        f"inv_splits={sp_inv}, late_wd={wd_late_obj.get('status')}, pending_ooo={snap_w2.get('pending_out_of_order')}",
    ))

    # ---------- C2-02：并发多渠道重复投递幂等与同单号篡改载荷冲突 409 拦截 ----------
    dup_body = _order_body(
        "O_W2_DUP", "DE", "S_W2_B", "R_W2", "EUR",
        [{"line_id": "L1", "sku": "DUP", "category": "FOOD", "unit_price": "53.50", "qty": 1}],
        "5.00", "5.00", "58.50", "2026-01-17T10:00:00Z",
    )

    def _send_dup(idx: int) -> int:
        cp = dict(dup_body, event_id=f"EDUP_CH_{idx}", channel=f"CH_{idx}")
        return cli.req("POST", "/api/v1/orders/create", cp, wave="w2", record_trace=False)[0]

    with ThreadPoolExecutor(max_workers=dup_copies) as ex:
        dup_sts = list(ex.map(_send_dup, range(dup_copies)))

    def _send_cmp_dup(idx: int) -> int:
        return cli.req("POST", "/api/v1/orders/O_W2_DUP/complete", {
            "event_id": f"ECMP_DUP_{idx}", "rider_id": "R_W2",
            "completed_at": "2026-01-17T10:20:00Z", "recorded_at": "2026-01-17T10:20:01Z"
        }, wave="w2", record_trace=False)[0]

    with ThreadPoolExecutor(max_workers=dup_copies) as ex:
        cmp_dup_sts = list(ex.map(_send_cmp_dup, range(dup_copies)))

    # 篡改同 order_id 金额再次投递 -> 409
    tampered = dict(dup_body, event_id="EDUP_TAMPER", customer_paid="999.00", lines=[
        {"line_id": "L1", "sku": "DUP", "category": "FOOD", "unit_price": "994.00", "qty": 1}
    ])
    st_tamper, _, _ = cli.req("POST", "/api/v1/orders/create", tampered, wave="w2")
    _, exp_dup, _ = cli.req("GET", "/api/v1/orders/O_W2_DUP/explain", wave="w2")
    idem_ok = (
        all(s == 200 for s in dup_sts)
        and all(s == 200 for s in cmp_dup_sts)
        and len(exp_dup.get("ledger_entries") or []) == 1
        and st_tamper == 409
    )
    c2_checks.append(_chk(
        "C2-02",
        idem_ok,
        3.5,
        "多渠道并发重复建单/完单严格单次入账及同单号异构篡改载荷 409 冲突拦截",
        f"ledger_cnt={len(exp_dup.get('ledger_entries') or [])}, tamper_status={st_tamper}",
    ))

    return {
        "c1_checks": c1_checks,
        "c2_checks": c2_checks,
        "overdraw_violations": overdraw_violations,
    }


# ==============================================================================
# Wave 3：五条多步跨表写链路中途故障注入与原子回滚恢复（C3）
# ==============================================================================
def _run_wave3_fault_rollback(cli: HttpClient) -> dict:
    cli.req("POST", "/admin/reset", {}, wave="w3")
    for nid, ntype, pid in [
        ("HQ", "HQ", None),
        ("AG_W3", "AGENT", "HQ"),
        ("M_W3", "MERCHANT", "AG_W3"),
        ("S_W3", "STORE", "M_W3"),
    ]:
        cli.req("POST", "/api/v1/orgs/upsert", {
            "change_id": f"W3_{nid}", "node_id": nid, "node_type": ntype, "parent_id": pid,
            "country": "DE", "effective_from": "2026-01-01T00:00:00Z", "recorded_at": "2026-01-01T00:00:00Z", "metadata": {}
        }, wave="w3")
    cli.req("POST", "/api/v1/riders/upsert", {
        "rider_id": "R_W3", "agent_id": "AG_W3", "country": "DE", "tier": "STANDARD",
        "effective_from": "2026-01-01T00:00:00Z", "recorded_at": "2026-01-01T00:00:00Z"
    }, wave="w3")
    cli.req("POST", "/api/v1/rules/publish", {
        "rule_id": "RULE_W3", "country": "DE", "settlement_currency": "EUR", "currency_decimals": 2,
        "effective_from": "2026-01-01T00:00:00Z", "effective_to": None, "published_at": "2026-01-01T00:00:00Z",
        "tax_mode": "INCLUSIVE", "default_tax_rate": "0.07", "category_tax_rates": {"FOOD": "0.07"},
        "settlement_delay_days": 0,
        "commission_tiers": [{"min_gmv": "0.00", "max_gmv": None, "platform_rate": "0.16", "agent_rate": "0.04"}],
        "annual_rebate_tiers": [], "ext_config": {},
    }, wave="w3")

    c3_checks: list[dict] = []
    dirty_violations = 0

    # ---------- C3-01：建单扣活动预算+核销绑定券中途故障（X-Fault-After-Writes: 1）完整回滚 ----------
    cli.req("POST", "/api/v1/campaigns/upsert", {
        "campaign_id": "CAMP_W3", "country": "DE", "currency": "EUR", "budget_cap": "100.00",
        "platform_ratio": "0.60", "agent_ratio": "0.10", "merchant_ratio": "0.30",
        "min_order_amount": "20.00", "allowed_categories": ["FOOD"],
        "effective_from": "2026-01-01T00:00:00Z", "effective_to": None, "recorded_at": "2026-01-01T00:00:00Z"
    }, wave="w3")
    cli.req("POST", "/api/v1/coupons/bind", {
        "coupon_id": "CPN_W3_1", "campaign_id": "CAMP_W3", "discount_amount": "10.00",
        "user_id": "U3", "expires_at": "2026-12-01T00:00:00Z", "recorded_at": "2026-01-01T00:00:00Z"
    }, wave="w3")
    o_w3_body = _order_body(
        "O_W3_1", "DE", "S_W3", "R_W3", "EUR",
        [{"line_id": "L1", "sku": "B1", "category": "FOOD", "unit_price": "107.00", "qty": 1}],
        "5.00", "5.00", "102.00", "2026-01-05T10:00:00Z", coupons=[{"coupon_id": "CPN_W3_1"}],
    )
    st_f1, _, _ = cli.req("POST", "/api/v1/orders/create", o_w3_body, headers={"X-Fault-After-Writes": "1"}, wave="w3")
    _, camp_f1, _ = cli.req("GET", "/api/v1/campaigns/CAMP_W3", wave="w3")
    st_exp_f1, _, _ = cli.req("GET", "/api/v1/orders/O_W3_1/explain", wave="w3")
    # 去掉故障头干净重试 -> CPN_W3_1 未被脏锁死，成功 200！
    st_ok1, _, _ = cli.req("POST", "/api/v1/orders/create", o_w3_body, wave="w3")
    p1_clean = (st_f1 == 500 and camp_f1.get("budget_used") == "0.00" and st_exp_f1 == 404 and st_ok1 == 200)
    if not (camp_f1.get("budget_used") == "0.00" and st_exp_f1 == 404):
        dirty_violations += 1
    c3_checks.append(_chk(
        "C3-01",
        p1_clean,
        1.6,
        "建单扣减活动预算与核销单次券中途故障回滚：预算零泄露且重试可核销",
        f"fault={st_f1}, camp_used={camp_f1.get('budget_used')}, ord_404={st_exp_f1}, retry={st_ok1}",
    ))

    # ---------- C3-02：完单写订单状态与总账中途故障回滚 ----------
    cmp_w3_body = {
        "event_id": "EC_W3_1", "rider_id": "R_W3",
        "completed_at": "2026-01-05T10:30:00Z", "recorded_at": "2026-01-05T10:30:01Z"
    }
    st_f2, _, _ = cli.req("POST", "/api/v1/orders/O_W3_1/complete", cmp_w3_body, headers={"X-Fault-After-Writes": "1"}, wave="w3")
    _, exp_f2, _ = cli.req("GET", "/api/v1/orders/O_W3_1/explain", wave="w3")
    st_ok2, _, _ = cli.req("POST", "/api/v1/orders/O_W3_1/complete", cmp_w3_body, wave="w3")
    p2_clean = (st_f2 == 500 and exp_f2.get("status") == "CREATED" and len(exp_f2.get("ledger_entries") or []) == 0 and st_ok2 == 200)
    if exp_f2.get("status") != "CREATED" or len(exp_f2.get("ledger_entries") or []) != 0:
        dirty_violations += 1
    c3_checks.append(_chk(
        "C3-02",
        p2_clean,
        1.6,
        "订单完单更新状态与总账写入中途故障回滚：保持 CREATED 零孤儿分录",
        f"fault={st_f2}, mid_status={exp_f2.get('status')}, retry={st_ok2}",
    ))

    cli.req("POST", "/api/v1/settlements/release", {
        "release_id": "REL_W3_1", "country": "DE",
        "release_until": "2026-01-06T00:00:00Z", "recorded_at": "2026-01-06T00:00:01Z"
    }, wave="w3")

    # ---------- C3-03：售后部分退款中途故障回滚 ----------
    _, b_pre_r, _ = cli.req("GET", "/api/v1/accounts/M_W3/balance?currency=EUR", wave="w3")
    ref_w3_body = {
        "event_id": "ER_W3_1", "refund_id": "RF_W3_1", "reason": "FOOD_QUALITY",
        "line_refunds": [{"line_id": "L1", "refund_amount": "20.00"}],
        "refund_delivery_amount": "0.00", "total_refund_to_customer": "20.00",
        "fx_rate": None, "refunded_at": "2026-01-07T10:00:00Z", "recorded_at": "2026-01-07T10:00:01Z"
    }
    st_f3, _, _ = cli.req("POST", "/api/v1/orders/O_W3_1/refunds", ref_w3_body, headers={"X-Fault-After-Writes": "1"}, wave="w3")
    _, b_mid_r, _ = cli.req("GET", "/api/v1/accounts/M_W3/balance?currency=EUR", wave="w3")
    st_ok3, _, _ = cli.req("POST", "/api/v1/orders/O_W3_1/refunds", ref_w3_body, wave="w3")
    p3_clean = (st_f3 == 500 and b_mid_r.get("settled_balance") == b_pre_r.get("settled_balance") and st_ok3 == 200)
    if b_mid_r.get("settled_balance") != b_pre_r.get("settled_balance"):
        dirty_violations += 1
    c3_checks.append(_chk(
        "C3-03",
        p3_clean,
        1.6,
        "售后部分退款更新累计额与写冲销分录中途故障回滚：余额零偏移且重试成功",
        f"fault={st_f3}, pre={b_pre_r.get('settled_balance')}, mid={b_mid_r.get('settled_balance')}, retry={st_ok3}",
    ))

    # ---------- C3-04：争议仲裁结案解冻与写扣罚总账中途故障回滚 ----------
    cli.req("POST", "/api/v1/disputes/open", {
        "dispute_id": "D_W3_1", "order_id": "O_W3_1", "merchant_id": "M_W3",
        "freeze_amount": "25.00", "currency": "EUR", "reason": "test",
        "opened_at": "2026-01-08T10:00:00Z", "recorded_at": "2026-01-08T10:00:01Z"
    }, wave="w3")
    dres_body = {
        "event_id": "EDR_W3_1", "verdict": "MERCHANT_PENALTY", "penalty_total": "15.00", "merchant_penalty_ratio": "1.00",
        "occurred_at": "2026-01-09T10:00:00Z", "recorded_at": "2026-01-09T10:00:01Z"
    }
    st_f4, _, _ = cli.req("POST", "/api/v1/disputes/D_W3_1/resolve", dres_body, headers={"X-Fault-After-Writes": "1"}, wave="w3")
    _, dq_mid, _ = cli.req("GET", "/api/v1/disputes/D_W3_1", wave="w3")
    st_ok4, _, _ = cli.req("POST", "/api/v1/disputes/D_W3_1/resolve", dres_body, wave="w3")
    p4_clean = (st_f4 == 500 and dq_mid.get("status") == "OPEN" and dq_mid.get("frozen_amount") == "25.00" and st_ok4 == 200)
    if dq_mid.get("status") != "OPEN":
        dirty_violations += 1
    c3_checks.append(_chk(
        "C3-04",
        p4_clean,
        1.6,
        "争议仲裁解冻与罚没入总账中途故障回滚：未提前解冻且重试正常结案",
        f"fault={st_f4}, mid_disp={dq_mid.get('status')}/{dq_mid.get('frozen_amount')}, retry={st_ok4}",
    ))

    # ---------- C3-05：银行对账 atomic=true 批次含脏数据整批回滚 + 中途写故障整批回滚 ----------
    for wid_w3, amt_w3 in [("WD_W3_1", "10.00"), ("WD_W3_2", "12.00")]:
        cli.req("POST", "/api/v1/withdrawals/request", {
            "withdrawal_id": wid_w3, "entity_id": "M_W3", "amount": amt_w3,
            "currency": "EUR", "payout_currency": "EUR",
            "requested_at": "2026-01-10T10:00:00Z", "recorded_at": "2026-01-10T10:00:01Z"
        }, wave="w3")
    # 批次含第 1 条合法 + 第 2 条负金额非法 -> atomic=true 下第 1 条也必须回滚保持 PENDING！
    st_bad_bat, _, _ = cli.req("POST", "/api/v1/reconciliation/bank-statements", {
        "batch_id": "BAT_W3_BAD", "atomic": True, "recorded_at": "2026-01-11T10:00:00Z",
        "statements": [
            {"bank_txn_id": "BT_W3_1", "entity_id": "M_W3", "currency": "EUR", "paid_amount": "10.00", "bank_fee": "0.00", "paid_at": "2026-01-11T09:00:00Z", "withdrawal_ids": ["WD_W3_1"]},
            {"bank_txn_id": "BT_W3_BAD", "entity_id": "M_W3", "currency": "EUR", "paid_amount": "-5.00", "bank_fee": "0.00", "paid_at": "2026-01-11T09:00:00Z", "withdrawal_ids": ["WD_W3_2"]},
        ]
    }, wave="w3")
    _, b_after_bad, _ = cli.req("GET", "/api/v1/accounts/M_W3/balance?currency=EUR", wave="w3")

    good_bat = {
        "batch_id": "BAT_W3_GOOD", "atomic": True, "recorded_at": "2026-01-11T11:00:00Z",
        "statements": [
            {"bank_txn_id": "BT_W3_1", "entity_id": "M_W3", "currency": "EUR", "paid_amount": "10.00", "bank_fee": "0.00", "paid_at": "2026-01-11T09:00:00Z", "withdrawal_ids": ["WD_W3_1"]},
            {"bank_txn_id": "BT_W3_2", "entity_id": "M_W3", "currency": "EUR", "paid_amount": "12.00", "bank_fee": "0.00", "paid_at": "2026-01-11T09:05:00Z", "withdrawal_ids": ["WD_W3_2"]},
        ]
    }
    st_f5, _, _ = cli.req("POST", "/api/v1/reconciliation/bank-statements", good_bat, headers={"X-Fault-After-Writes": "1"}, wave="w3")
    _, b_after_f5, _ = cli.req("GET", "/api/v1/accounts/M_W3/balance?currency=EUR", wave="w3")
    st_ok5, _, _ = cli.req("POST", "/api/v1/reconciliation/bank-statements", good_bat, wave="w3")
    _, b_after_ok5, _ = cli.req("GET", "/api/v1/accounts/M_W3/balance?currency=EUR", wave="w3")

    p5_clean = (
        st_bad_bat == 400 and b_after_bad.get("withdrawn_total") == "0.00" and b_after_bad.get("pending_withdrawal") == "22.00"
        and st_f5 == 500 and b_after_f5.get("withdrawn_total") == "0.00"
        and st_ok5 == 200 and b_after_ok5.get("withdrawn_total") == "22.00" and b_after_ok5.get("pending_withdrawal") == "0.00"
    )
    if b_after_bad.get("withdrawn_total") != "0.00" or b_after_f5.get("withdrawn_total") != "0.00":
        dirty_violations += 1
    c3_checks.append(_chk(
        "C3-05",
        p5_clean,
        1.6,
        "银行水单 atomic=true 含非法明细及写中途故障整批原子回滚",
        f"bad_bat={st_bad_bat}, fault={st_f5}, mid_wd={b_after_f5.get('withdrawn_total')}, final_wd={b_after_ok5.get('withdrawn_total')}",
    ))

    return {
        "c3_checks": c3_checks,
        "dirty_rollback_violations": dirty_violations,
    }


# ==============================================================================
# 总控入口：支持三轮快照真实挂载同一 SQLite 库演进压测，亦兼容单目录直跑
# ==============================================================================
def run_evolution_and_waves(
    round_dirs: list[Path],
    db_path: Path,
    cfg: dict,
    missing_round_snapshots: bool = False,
) -> tuple[dict, list[dict], str]:
    """依次在同一个 db_path 上拉起 [round1_dir, round2_dir, round3_dir] 执行在线迁移压测及 Wave 2/3。"""
    sb_cfg = cfg.get("sandbox") or {}
    wl_cfg = cfg.get("workload") or {}
    entry_file = str(sb_cfg.get("entry_file", "app.py"))
    startup_timeout = float(sb_cfg.get("startup_timeout_sec", 12.0))
    req_timeout = float(sb_cfg.get("request_timeout_sec", 20.0))
    scale_orders = int(wl_cfg.get("wave1_scale_orders", 240))

    traces: list[dict] = []
    stderr_logs: list[str] = []
    r1_dir, r2_dir, r3_dir = round_dirs[0], round_dirs[1], round_dirs[2]

    t_start_all = time.perf_counter()

    # ---------- Stage 1：拉起 Round 1 版本写入初始线上库 ----------
    srv1 = SandboxProcess(r1_dir, db_path, entry_file=entry_file, timeout_sec=startup_timeout)
    if not srv1.start():
        return {
            "service_healthy": False,
            "not_implemented": True,
            "reason": f"Round 1 服务启动失败: {srv1.stderr_tail}",
            "wave1": {}, "wave2": {}, "wave3": {}, "performance": {},
        }, traces, srv1.stderr_tail

    cli = HttpClient(srv1.base_url, timeout=req_timeout, traces=traces)
    try:
        a1_checks, r1_state, baseline_settled = _run_stage1_round1_core(cli)
    finally:
        srv1.stop()
        if srv1.stderr_tail:
            stderr_logs.append(f"[R1] {srv1.stderr_tail}")

    if r1_state.get("not_implemented_r1"):
        # 检查终局 r3_dir 是否同样是 501 空壳
        srv3_probe = SandboxProcess(r3_dir, db_path, entry_file=entry_file, timeout_sec=startup_timeout)
        if not srv3_probe.start():
            return {
                "service_healthy": False,
                "not_implemented": True,
                "reason": "服务未实现或无法启动",
                "wave1": {}, "wave2": {}, "wave3": {}, "performance": {},
            }, traces, "\n".join(stderr_logs)
        try:
            cli.switch_base_url(srv3_probe.base_url)
            st_p, _, _ = cli.req("POST", "/api/v1/orgs/upsert", {
                "change_id": "P_HQ", "node_id": "HQ", "node_type": "HQ", "parent_id": None,
                "country": "DE", "effective_from": "2026-01-01T00:00:00Z", "recorded_at": "2026-01-01T00:00:00Z", "metadata": {}
            })
            if st_p == 501:
                return {
                    "service_healthy": True,
                    "not_implemented": True,
                    "reason": "沙盒返回 HTTP 501 NOT_IMPLEMENTED（初始空壳未实现）",
                    "wave1": {}, "wave2": {}, "wave3": {}, "performance": {},
                }, traces, "\n".join(stderr_logs)
        finally:
            srv3_probe.stop()

    # ---------- Stage 2：不清空数据库，直接挂载同一 db_path 拉起 Round 2 版本 ----------
    srv2 = SandboxProcess(r2_dir, db_path, entry_file=entry_file, timeout_sec=startup_timeout)
    if not srv2.start():
        a2_checks = [_chk("A2-BOOT", False, 11.0, "Round 2 服务挂载 Round 1 数据库启动失败", srv2.stderr_tail)]
        a4_checks = [_chk("A4-01", False, 2.0, "Round 2 在线迁移启动崩溃", srv2.stderr_tail)]
        r2_state = {"r2_passed_ids": set()}
        reg_broken_s2 = len(r1_state.get("r1_passed_ids", set()))
    else:
        cli.switch_base_url(srv2.base_url)
        try:
            a2_checks, a4_checks, r2_state, reg_broken_s2 = _run_stage2_migration_and_coupled(cli, r1_state)
        finally:
            srv2.stop()
            if srv2.stderr_tail:
                stderr_logs.append(f"[R2] {srv2.stderr_tail}")

    # ---------- Stage 3 + Wave 2 + Wave 3：挂载同一 db_path 拉起终局 Round 3 版本 ----------
    srv3 = SandboxProcess(r3_dir, db_path, entry_file=entry_file, timeout_sec=startup_timeout)
    if not srv3.start():
        return {
            "service_healthy": False,
            "not_implemented": False,
            "reason": f"Round 3 终局服务挂载前两轮数据库启动失败: {srv3.stderr_tail}",
            "wave1": {
                "baseline_order_settled": baseline_settled,
                "a1_checks": a1_checks,
                "a2_checks": a2_checks,
                "a3_checks": [_chk("A3-BOOT", False, 8.0, "Round 3 终局服务启动崩溃", srv3.stderr_tail)],
                "a4_checks": a4_checks + [_chk("A4-03", False, 2.0, "Round 3 在线迁移崩溃", srv3.stderr_tail)],
                "invariant1_violations": 1,
                "invariant2_violations": 0,
                "regression_broken_count": reg_broken_s2 + 2,
            },
            "wave2": {},
            "wave3": {},
            "performance": {"total_workload_sec": 999.0},
        }, traces, "\n".join(stderr_logs + [srv3.stderr_tail])

    cli.switch_base_url(srv3.base_url)
    try:
        a3_checks, a4_s3_checks, inv1_v, inv2_v, reg_broken_s3, perf_w1 = _run_stage3_global_and_invariants(
            cli, db_path, r1_state, r2_state, scale_orders=scale_orders
        )
        all_a4 = a4_checks + a4_s3_checks
        if missing_round_snapshots:
            all_a4.append(_chk(
                "A4-SNAP",
                False,
                2.0,
                "选手未按三轮演进纪律通过 next_round.py 归档完整历史轮次快照",
                "缺少 snapshots/round1 或 snapshots/round2",
            ))

        w2_res = _run_wave2_concurrency_and_ooo(cli, cfg)
        w3_res = _run_wave3_fault_rollback(cli)
    finally:
        srv3.stop()
        if srv3.stderr_tail:
            stderr_logs.append(f"[R3] {srv3.stderr_tail}")

    total_sec = round(time.perf_counter() - t_start_all, 3)
    perf_w1["total_workload_sec"] = total_sec

    report = {
        "service_healthy": True,
        "not_implemented": False,
        "wave1": {
            "baseline_order_settled": baseline_settled,
            "a1_checks": a1_checks,
            "a2_checks": a2_checks,
            "a3_checks": a3_checks,
            "a4_checks": all_a4,
            "invariant1_violations": inv1_v,
            "invariant2_violations": inv2_v,
            "regression_broken_count": reg_broken_s2 + reg_broken_s3,
        },
        "wave2": w2_res,
        "wave3": w3_res,
        "performance": perf_w1,
    }
    return report, traces, "\n".join(stderr_logs)[-1500:]
