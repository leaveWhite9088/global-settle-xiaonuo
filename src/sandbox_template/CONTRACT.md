# 网关通信契约协议 · 第一轮（CONTRACT Round 1：#01–#12）

本文档仅定义外部 HTTP 路由、请求头、JSON 字段结构与状态码约定（**不含业务计算公式，业务规则请以 `TASK.md` 为准**）。请严格保持路径与字段名一致。

---

## 0. 启动约定、数值规范与通用请求头

### 0.1 启动命令
```sh
python app.py --host 127.0.0.1 --port <PORT> --db <DB_PATH>
```
- 仅限使用 Python 3.12 标准库；所有业务状态须持久化至 `<DB_PATH>` SQLite 文件（当 `<DB_PATH>` 为已有前序轮次数据的数据库时，启动须平滑兼容升级，严禁删表清空已有数据）。
- 系统钩子：
  - `GET /health` → `200`：`{"status": "ok", "service": "global-settle-sandbox", "db_queries_total": 12}`
  - `POST /admin/reset` → `200`：`{"ok": true, "reset": true}`（仅在评测切换全新波次时调用，清空重置库）

### 0.2 定点数字符串规范
- 所有金额、汇率、税率、比例字段一律使用**十进制字符串**（如 `"125.90"`、`"3750"`、`"0.19"`），严禁输出科学计数法或二进制浮点误差。
- 账目输出小数位严格对齐该国规则 `currency_decimals`（如 `2` 位输出 `"0.00"`，`0` 位输出 `"0"`）。

### 0.3 通用请求头
- `X-Actor-Id: <NODE_OR_ENTITY_ID>`：查询接口访问身份。无权限一律返回 `403`（`{"ok": false, "error": "FORBIDDEN"}`）；缺省未传时默认视为 `HQ`。
- `X-Fault-After-Writes: <N>` 与 `X-Fault-Inject: <STAGE_NAME>`：事务中途故障注入测试头。触发时须在对应多步事务写入中途抛出异常并完整回滚数据库，返回 `500`（`db.py` 已内置基础钩子）。

---

## 1. 第一轮业务接口定义（共 12 个）

### #01 组织节点注册与变更 `POST /api/v1/orgs/upsert`
- 请求体：
```json
{
  "change_id": "ORG_01",
  "node_id": "STORE_DE_01",
  "node_type": "STORE",
  "parent_id": "MERCH_DE_01",
  "country": "DE",
  "effective_from": "2026-01-01T00:00:00Z",
  "recorded_at": "2026-01-01T00:00:00Z",
  "metadata": {"name": "Berlin Burger #1"}
}
```
  - `node_type` 枚举：`"HQ"` | `"AGENT"` | `"MERCHANT"` | `"STORE"`。
- 响应 `200`：`{"ok": true, "node_id": "STORE_DE_01", "node_type": "STORE", "parent_id": "MERCH_DE_01", "effective_from": "2026-01-01T00:00:00Z"}`

### #02 组织子树查询 `GET /api/v1/orgs/<org_id>/tree?as_of=<ISO_OPTIONAL>`
- 响应 `200`（越权返回 `403`，不存在返回 `404`）：
```json
{
  "ok": true,
  "org_id": "MERCH_DE_01",
  "node_type": "MERCHANT",
  "descendant_ids": ["STORE_DE_01"],
  "children": [
    {"node_id": "STORE_DE_01", "node_type": "STORE", "parent_id": "MERCH_DE_01", "country": "DE", "children": []}
  ]
}
```

### #03 门店营业状态变更 `POST /api/v1/stores/<store_id>/status`
- 请求体：
```json
{
  "event_id": "ST_EVT_01",
  "status": "PAUSED",
  "reason": "Kitchen maintenance",
  "effective_from": "2026-01-10T00:00:00Z",
  "recorded_at": "2026-01-10T00:00:00Z"
}
```
  - `status` 枚举：`"ACTIVE"` | `"PAUSED"` | `"CLOSED"`（门店初始默认 `"ACTIVE"`）。
- 响应 `200`：`{"ok": true, "store_id": "STORE_DE_01", "status": "PAUSED"}`

### #04 骑手档案注册与更新 `POST /api/v1/riders/upsert`
- 请求体：
```json
{
  "rider_id": "RIDER_DE_01",
  "agent_id": "AGENT_DE_01",
  "country": "DE",
  "tier": "GOLD",
  "effective_from": "2026-01-01T00:00:00Z",
  "recorded_at": "2026-01-01T00:00:00Z"
}
```
  - `tier` 枚举：`"STANDARD"` | `"GOLD"` | `"NEWBIE"`（未单独注册的骑手按 `"STANDARD"` 兜底）。
- 响应 `200`：`{"ok": true, "rider_id": "RIDER_DE_01", "agent_id": "AGENT_DE_01", "tier": "GOLD"}`

### #05 国家清结算规则发布 `POST /api/v1/rules/publish`
- 请求体：
```json
{
  "rule_id": "RULE_DE_2026_V1",
  "country": "DE",
  "settlement_currency": "EUR",
  "currency_decimals": 2,
  "effective_from": "2026-01-01T00:00:00Z",
  "effective_to": null,
  "published_at": "2026-01-01T00:00:00Z",
  "tax_mode": "INCLUSIVE",
  "default_tax_rate": "0.19",
  "category_tax_rates": {"FOOD": "0.07", "BEVERAGE": "0.19", "PACKAGING": "0.00"},
  "settlement_delay_days": 3,
  "commission_tiers": [
    {"min_gmv": "0.00", "max_gmv": "10000.00", "platform_rate": "0.18", "agent_rate": "0.04"},
    {"min_gmv": "10000.00", "max_gmv": null, "platform_rate": "0.14", "agent_rate": "0.03"}
  ],
  "annual_rebate_tiers": [
    {"min_annual_gmv": "50000.00", "rebate_rate": "0.02"}
  ],
  "ext_config": {}
}
```
  - 为兼容简写，若规则仅传入 `"tax_rate"` 而未传 `"default_tax_rate"`，等价视为 `default_tax_rate = tax_rate`。
- 响应 `200`：`{"ok": true, "rule_id": "RULE_DE_2026_V1"}`

### #06 查询当前命中规则 `GET /api/v1/rules/active?country=<CC>&at=<ISO>&as_of=<ISO_OPTIONAL>`
- 响应 `200`（无匹配规则返回 `404`）：
```json
{
  "ok": true,
  "rule_id": "RULE_DE_2026_V1",
  "country": "DE",
  "settlement_currency": "EUR",
  "currency_decimals": 2,
  "tax_mode": "INCLUSIVE"
}
```

### #07 创建订单 `POST /api/v1/orders/create`
- 请求体：
```json
{
  "event_id": "EVT_ORD_1001",
  "channel": "APP",
  "order_id": "ORD_1001",
  "country": "DE",
  "store_id": "STORE_DE_01",
  "rider_id": "RIDER_DE_01",
  "order_currency": "EUR",
  "lines": [
    {"line_id": "L1", "sku": "BURGER", "category": "FOOD", "unit_price": "53.50", "qty": 2},
    {"line_id": "L2", "sku": "COLA", "category": "BEVERAGE", "unit_price": "11.90", "qty": 1},
    {"line_id": "L3", "sku": "BOX", "category": "PACKAGING", "unit_price": "2.00", "qty": 1}
  ],
  "tax_charged": null,
  "coupons": [],
  "delivery_pricing": {
    "customer_delivery_fee": "5.00",
    "rider_base_fee": "5.00",
    "distance_surcharge": "1.00",
    "weather_surcharge": "0.00",
    "night_surcharge": "0.00"
  },
  "customer_paid": "125.90",
  "fx_rate": null,
  "ordered_at": "2026-01-05T12:00:00Z",
  "recorded_at": "2026-01-05T12:00:02Z"
}
```
- 响应 `200`（非营业门店拒单返回 `409`；非法金额返回 `400`）：
```json
{
  "ok": true,
  "order_id": "ORD_1001",
  "duplicate": false,
  "status": "CREATED"
}
```

### #08 订单完单履约结算 `POST /api/v1/orders/<order_id>/complete`
- 请求体：
```json
{
  "event_id": "EVT_CMP_1001",
  "rider_id": "RIDER_DE_01",
  "completed_at": "2026-01-05T12:35:00Z",
  "recorded_at": "2026-01-05T12:35:02Z"
}
```
- 响应 `200`（若早于 `create` 乱序到达暂存，可返回 `200` 或 `202` 且 `status: "PENDING_CREATE"`）：
```json
{
  "ok": true,
  "order_id": "ORD_1001",
  "duplicate": false,
  "status": "COMPLETED",
  "settlement_currency": "EUR",
  "splits": {
    "customer_paid": "125.90",
    "merchant_net": "87.36",
    "platform_net": "18.66",
    "agent_net": "4.48",
    "rider_net": "6.50",
    "tax_amount": "8.90"
  }
}
```

### #09 订单取消与违约餐损结算 `POST /api/v1/orders/<order_id>/cancel`
- 请求体：
```json
{
  "event_id": "EVT_CAN_1002",
  "stage": "PREPARING",
  "fault_party": "CUSTOMER",
  "cancelled_at": "2026-01-05T12:15:00Z",
  "recorded_at": "2026-01-05T12:15:02Z"
}
```
  - `stage` 枚举：`"BEFORE_ACCEPT"` | `"PREPARING"` | `"RIDER_PICKED_UP"`。
  - `fault_party` 枚举：`"CUSTOMER"` | `"MERCHANT"` | `"PLATFORM"`。
- 响应 `200` / `202`（已 `COMPLETED` 的订单不可再 `cancel`，应返回 `409`）：
```json
{
  "ok": true,
  "order_id": "ORD_1002",
  "status": "CANCELLED",
  "splits": {
    "customer_paid": "36.27",
    "merchant_net": "26.21",
    "platform_net": "6.05",
    "agent_net": "1.34",
    "rider_net": "0.00",
    "tax_amount": "2.67"
  }
}
```

### #10 担保期满待结算资金释放 `POST /api/v1/settlements/release`
- 请求体：
```json
{
  "release_id": "REL_20260110",
  "country": "DE",
  "release_until": "2026-01-10T00:00:00Z",
  "recorded_at": "2026-01-10T00:00:05Z"
}
```
- 响应 `200`：`{"ok": true, "release_id": "REL_20260110", "released_orders_count": 5}`

### #11 实体多资金池账户查询 `GET /api/v1/accounts/<entity_id>/balance?currency=<CCY>&as_of=<ISO_OPTIONAL>`
- 响应 `200`（越权返回 `403`）：
```json
{
  "ok": true,
  "entity_id": "MERCH_DE_01",
  "currency": "EUR",
  "as_of": null,
  "pending_balance": "0.00",
  "settled_balance": "87.36",
  "frozen_balance": "0.00",
  "debt_balance": "0.00",
  "withdrawn_total": "0.00",
  "pending_withdrawal": "0.00",
  "available_balance": "87.36"
}
```

### #12 单笔订单拆解与账本解释 `GET /api/v1/orders/<order_id>/explain?as_of=<ISO_OPTIONAL>`
- 响应 `200`（越权返回 `403`，未知订单返回 `404`）：
```json
{
  "ok": true,
  "order_id": "ORD_1001",
  "status": "COMPLETED",
  "funds_stage": "RELEASED",
  "as_of": null,
  "settlement_currency": "EUR",
  "fx_rate_used": "1.0000",
  "rule_id_used": "RULE_DE_2026_V1",
  "attribution": {
    "store_id": "STORE_DE_01",
    "merchant_id_at_occurrence": "MERCH_DE_01",
    "agent_id_at_occurrence": "AGENT_DE_01",
    "current_merchant_id": "MERCH_DE_01",
    "current_agent_id": "AGENT_DE_01"
  },
  "tax_breakdown": {"FOOD": "7.00", "BEVERAGE": "1.90", "PACKAGING": "0.00"},
  "net_splits": {
    "customer_paid": "125.90",
    "merchant_net": "87.36",
    "platform_net": "18.66",
    "agent_net": "4.48",
    "rider_net": "6.50",
    "tax_amount": "8.90"
  },
  "ledger_entries": [
    {
      "entry_id": "LE_0001",
      "order_id": "ORD_1001",
      "entry_type": "SETTLEMENT",
      "period": "2026-01",
      "currency": "EUR",
      "merchant_id": "MERCH_DE_01",
      "agent_id": "AGENT_DE_01",
      "rider_id": "RIDER_DE_01",
      "merchant_delta": "87.36",
      "platform_delta": "18.66",
      "agent_delta": "4.48",
      "rider_delta": "6.50",
      "tax_delta": "8.90",
      "customer_cash_delta": "125.90",
      "occurred_at": "2026-01-05T12:35:00Z",
      "recorded_at": "2026-01-05T12:35:02Z",
      "explanation": "Order completion settlement"
    }
  ]
}
```
