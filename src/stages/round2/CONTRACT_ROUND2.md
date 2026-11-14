# 网关通信契约协议 · 第二轮增量（CONTRACT Round 2：#13–#28，累计 28 个业务接口）

本契约在 [`CONTRACT.md`](CONTRACT.md)（#01–#12）基础上新增 16 个业务接口（#13–#28），同时原有 `#07 POST /api/v1/orders/create` 的 `coupons` 列表支持传入活动券字段。业务规则详见 [`TASK_ROUND2.md`](TASK_ROUND2.md)。

---

## 0. 对第 1 轮 `#07 orders/create` 中 `coupons` 元素的兼容扩展

`coupons` 数组中每个对象可包含：
```json
{
  "coupon_id": "CPN_BIND_01",
  "campaign_id": "CAMP_DE_NEWYEAR",
  "discount_amount": "20.00",
  "platform_ratio": "0.50",
  "agent_ratio": "0.10",
  "merchant_ratio": "0.40",
  "allowed_categories": ["FOOD"]
}
```
- 若该 `coupon_id` 已通过 `#15 coupons/bind` 预先绑定某活动，可仅传 `{"coupon_id": "CPN_BIND_01"}`（自动继承已绑定的金额与活动出资比例）；若未预绑定则直接按传入的 `campaign_id`（可选）与各出资比例计算（缺省 `agent_ratio` 为 `"0.00"`）。

---

## 1. 第二轮新增业务接口定义（共 16 个：#13–#28）

### #13 创建或更新联合营销活动池 `POST /api/v1/campaigns/upsert`
- 请求体：
```json
{
  "campaign_id": "CAMP_DE_01",
  "country": "DE",
  "currency": "EUR",
  "budget_cap": "500.00",
  "platform_ratio": "0.60",
  "agent_ratio": "0.10",
  "merchant_ratio": "0.30",
  "min_order_amount": "30.00",
  "allowed_categories": ["FOOD"],
  "effective_from": "2026-01-01T00:00:00Z",
  "effective_to": "2026-12-31T23:59:59Z",
  "recorded_at": "2026-01-01T00:00:00Z"
}
```
- 响应 `200`：`{"ok": true, "campaign_id": "CAMP_DE_01", "budget_cap": "500.00"}`

### #14 查询营销活动预算状态 `GET /api/v1/campaigns/<campaign_id>?as_of=<ISO_OPTIONAL>`
- 响应 `200`（不存在返回 `404`）：
```json
{
  "ok": true,
  "campaign_id": "CAMP_DE_01",
  "currency": "EUR",
  "budget_cap": "500.00",
  "budget_used": "42.00",
  "budget_remaining": "458.00",
  "orders_count": 3
}
```

### #15 发放绑定单次优惠券 `POST /api/v1/coupons/bind`
- 请求体：
```json
{
  "coupon_id": "CPN_001",
  "campaign_id": "CAMP_DE_01",
  "discount_amount": "20.00",
  "user_id": "USER_88",
  "expires_at": "2026-03-01T00:00:00Z",
  "recorded_at": "2026-01-02T00:00:00Z"
}
```
- 响应 `200`：`{"ok": true, "coupon_id": "CPN_001", "campaign_id": "CAMP_DE_01", "status": "ISSUED"}`

### #16 商家/门店专属协议覆盖 `POST /api/v1/contracts/override`
- 请求体：
```json
{
  "contract_id": "CTR_VIP_M1",
  "target_id": "MERCH_DE_01",
  "target_type": "MERCHANT",
  "commission_tiers": [
    {"min_gmv": "0.00", "max_gmv": "10000.00", "platform_rate": "0.15", "agent_rate": "0.03"},
    {"min_gmv": "10000.00", "max_gmv": null, "platform_rate": "0.10", "agent_rate": "0.02"}
  ],
  "settlement_delay_days": 2,
  "effective_from": "2026-01-01T00:00:00Z",
  "effective_to": null,
  "recorded_at": "2026-01-01T00:00:00Z"
}
```
- 响应 `200`：`{"ok": true, "contract_id": "CTR_VIP_M1", "target_id": "MERCH_DE_01"}`

### #17 订单售后部分/全额退款 `POST /api/v1/orders/<order_id>/refunds`
- 请求体：
```json
{
  "event_id": "EVT_REF_01",
  "refund_id": "REF_01",
  "reason": "FOOD_QUALITY",
  "line_refunds": [
    {"line_id": "L1", "refund_amount": "53.50"}
  ],
  "refund_items_amount": null,
  "refund_delivery_amount": "0.00",
  "refund_tax_amount": null,
  "total_refund_to_customer": "53.50",
  "fx_rate": null,
  "refunded_at": "2026-01-12T10:00:00Z",
  "recorded_at": "2026-01-12T10:00:02Z"
}
```
  - `reason` 枚举：`"ORDER_ABORTED"` | `"FOOD_QUALITY"` | `"MISSING_ITEM"` | `"MERCHANT_DELAY"` | `"GOODWILL"`。
  - 若传了 `line_refunds` 则按对应明细行退；若 `line_refunds` 为空则按 `refund_items_amount` 在剩余可退商品行间按比例分摊。
- 响应 `200`（原单尚未创建或未完单时暂存返回 `202` 且 `status: "PENDING_ORDER"`；超退返回 `409` 或 `400`）：
```json
{
  "ok": true,
  "refund_id": "REF_01",
  "order_id": "ORD_1001",
  "duplicate": false,
  "status": "APPLIED"
}
```

### #18 查询订单历史退款列表 `GET /api/v1/orders/<order_id>/refunds?as_of=<ISO_OPTIONAL>`
- 响应 `200`（越权 `403`）：
```json
{
  "ok": true,
  "order_id": "ORD_1001",
  "refund_count": 1,
  "refunded_total": "53.50",
  "refunds": [
    {"refund_id": "REF_01", "reason": "FOOD_QUALITY", "total_refund_to_customer": "53.50", "status": "APPLIED", "refunded_at": "2026-01-12T10:00:00Z"}
  ]
}
```

### #19 已完单追加骑手补贴 `POST /api/v1/orders/<order_id>/adjust-delivery`
- 请求体：
```json
{
  "adjustment_id": "DELIV_ADJ_01",
  "extra_rider_payout": "4.00",
  "platform_share_ratio": "0.75",
  "agent_share_ratio": "0.25",
  "reason": "Severe blizzard subsidy",
  "occurred_at": "2026-01-06T12:00:00Z",
  "recorded_at": "2026-01-06T12:00:02Z"
}
```
- 响应 `200`：`{"ok": true, "adjustment_id": "DELIV_ADJ_01", "order_id": "ORD_1001"}`

### #20 立案发起投诉争议冻结 `POST /api/v1/disputes/open`
- 请求体：
```json
{
  "dispute_id": "DISP_01",
  "order_id": "ORD_1001",
  "merchant_id": "MERCH_DE_01",
  "freeze_amount": "40.00",
  "currency": "EUR",
  "reason": "Foreign object claim",
  "opened_at": "2026-01-13T09:00:00Z",
  "recorded_at": "2026-01-13T09:00:02Z"
}
```
- 响应 `200`：`{"ok": true, "dispute_id": "DISP_01", "status": "OPEN", "frozen_amount": "40.00"}`

### #21 仲裁结案与责任扣罚 `POST /api/v1/disputes/<dispute_id>/resolve`
- 请求体：
```json
{
  "event_id": "EVT_DRES_01",
  "verdict": "SPLIT_LIABILITY",
  "penalty_total": "30.00",
  "merchant_penalty_ratio": "0.80",
  "occurred_at": "2026-01-15T10:00:00Z",
  "recorded_at": "2026-01-15T10:00:02Z"
}
```
  - `verdict` 枚举：`"DISMISS"` | `"MERCHANT_PENALTY"` | `"SPLIT_LIABILITY"`。
- 响应 `200`：`{"ok": true, "dispute_id": "DISP_01", "status": "RESOLVED", "verdict": "SPLIT_LIABILITY"}`

### #22 查询争议详情 `GET /api/v1/disputes/<dispute_id>?as_of=<ISO_OPTIONAL>`
- 响应 `200`（越权 `403`，不存在 `404`）：
```json
{
  "ok": true,
  "dispute_id": "DISP_01",
  "order_id": "ORD_1001",
  "merchant_id": "MERCH_DE_01",
  "currency": "EUR",
  "status": "RESOLVED",
  "verdict": "SPLIT_LIABILITY",
  "frozen_amount": "0.00",
  "penalty_total": "30.00"
}
```

### #23 扣收商家增值服务费 `POST /api/v1/value-added/charge`
- 请求体：
```json
{
  "charge_id": "VAS_01",
  "merchant_id": "MERCH_DE_01",
  "country": "DE",
  "currency": "EUR",
  "service_type": "AD_BOOST",
  "amount_ex_tax": "100.00",
  "tax_rate": "0.19",
  "occurred_at": "2026-01-18T00:00:00Z",
  "recorded_at": "2026-01-18T00:00:02Z"
}
```
- 响应 `200`：`{"ok": true, "charge_id": "VAS_01", "total_charged": "119.00", "debt_incurred": "0.00"}`

### #24 穿仓欠款主动追偿冲抵 `POST /api/v1/debt/clawback`
- 请求体：
```json
{
  "clawback_id": "CLAW_01",
  "merchant_id": "MERCH_DE_01",
  "currency": "EUR",
  "recorded_at": "2026-01-22T00:00:00Z"
}
```
- 响应 `200`：`{"ok": true, "clawback_id": "CLAW_01", "merchant_id": "MERCH_DE_01", "recovered_amount": "35.00", "remaining_debt": "0.00"}`

### #25 月度超额累进阶梯清算回补 `POST /api/v1/periods/settle-brackets`
- 请求体：
```json
{
  "settlement_id": "BRK_2026_01",
  "country": "DE",
  "period": "2026-01",
  "settled_at": "2026-01-31T23:59:00Z",
  "recorded_at": "2026-01-31T23:59:05Z"
}
```
- 响应 `200`：
```json
{
  "ok": true,
  "settlement_id": "BRK_2026_01",
  "period": "2026-01",
  "adjusted_merchants_count": 1,
  "adjustments": [
    {"merchant_id": "MERCH_DE_01", "currency": "EUR", "delta_merchant_net": "-80.00", "delta_platform_net": "64.00", "delta_agent_net": "16.00"}
  ]
}
```

### #26 组织视角账本汇总查询 `GET /api/v1/orgs/<org_id>/ledger?period=<YYYY-MM_OPT>&as_of=<ISO_OPT>&attribution_mode=OCCURRENCE|CURRENT`
- 响应 `200`（越权 `403`）：
```json
{
  "ok": true,
  "org_id": "MERCH_DE_01",
  "attribution_mode": "OCCURRENCE",
  "entry_count": 6,
  "totals_by_currency": {
    "EUR": {
      "merchant_delta": "120.00",
      "platform_delta": "45.00",
      "agent_delta": "10.00",
      "rider_delta": "12.00",
      "tax_delta": "18.00",
      "customer_cash_delta": "205.00"
    }
  },
  "entries": []
}
```

### #27 骑手收入对账单查询 `GET /api/v1/riders/<rider_id>/statement?currency=<CCY_OPT>&period=<YYYY-MM_OPT>&as_of=<ISO_OPT>`
- 响应 `200`（越权 `403`）：
```json
{
  "ok": true,
  "rider_id": "RIDER_DE_01",
  "currency": "EUR",
  "pending_balance": "0.00",
  "settled_balance": "16.50",
  "total_earned": "16.50",
  "completed_orders_count": 2,
  "cancelled_comp_count": 1
}
```

### #28 商家月度税务与发票预览单 `GET /api/v1/merchants/<merchant_id>/invoices/preview?period=<YYYY-MM>&currency=<CCY>&as_of=<ISO_OPT>`
- 响应 `200`（越权 `403`）：
```json
{
  "ok": true,
  "merchant_id": "MERCH_DE_01",
  "period": "2026-01",
  "currency": "EUR",
  "gross_customer_paid": "205.00",
  "total_tax": "18.00",
  "tax_by_category": {"FOOD": "14.00", "BEVERAGE": "4.00"},
  "value_added_fees_ex_tax": "100.00",
  "value_added_tax": "19.00",
  "net_merchant_revenue": "120.00"
}
```
