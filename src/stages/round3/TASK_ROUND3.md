# 第三轮终局增量需求说明（Round 3 / 共 3 轮：新增 #29–#38 共 10 个业务接口，累计全部 38 个）

> **终局线上升级提醒**：
> 1. 第 3 轮上线时，评测环境将继续挂载**包含第 1 轮与第 2 轮全部历史线上数据的同一个 SQLite 数据库文件**启动你的服务！
> 2. 启动时须完成非破坏性在线 Schema 迁移，严禁清空既有表数据，同时保证前两轮全部 28 个业务接口零回退。
> 3. 完成本轮开发与自测后，请如实填写沙盒内的 [`DECISIONS.md`](DECISIONS.md)，随后在仓库根目录填写 `token_usage.json` 并运行 `python src/scoring/judge_pack.py --model <你的模型名>` 冻结计时交卷！

---

## 一、第三期（Round 3）全球资金清结算与财务封账需求（司库、法务与总账会计联合提出）

前两期完成了交易分账、大促活动、售后争议与阶梯重算，最后一期要把跨国汇率点差、门店并购过户、提现与银行回单自动对账、退汇重入账、会计期间关账锁定及跨期年度返点追溯全部闭环：

1. **多币种官方牌价、跨境提现换汇点差（`spread_bps`）与报价查询（#29–#30）**
   - 司库按生效日期维护货币对中间牌价（`fx-rates/upsert`）及换汇点差基点 `spread_bps`（1 bps = `0.0001`）。
   - **跨境订单结算**：当订单 `order_currency` 与该国规则 `settlement_currency` 不一致时，若下单未显式传入 `fx_rate`，系统自动取不晚于下单日期（`ordered_at[:10]`）最新生效且已记录的中间牌价 `rate` 锁定折算（若无可用汇率则拒绝建单 `400`/`409`）；后续该订单发生售后退款且未单独指定 `fx_rate` 时，沿用原单锁定的结算汇率，避免汇兑损益错配。
   - **跨币种提现打款**：商家、代理或骑手发起提现时，若指定打款币种 `payout_currency` 与账户结算币种 `currency` 不同，须按不晚于 `requested_at[:10]` 的最新牌价扣除点差后折算实际打款金额：`effective_rate = rate * (1 - spread_bps / 10000)`，再四舍五入至打款币种小数位（同币种提现则不扣点差，`payout_amount = amount`）。

2. **门店所有权双模式并购过户（`CLEAN_CUTOFF` vs `ASSUME_LIABILITIES`，#31）**
   - 线下餐饮门店经常发生转让收购（`stores/<store_id>/transfer`），法务合同分两种交割模式，自 `effective_from` 起该门店组织树归属切换至 `new_merchant_id`（及其上级代理）：
     - **`CLEAN_CUTOFF`（净资产切割交割）**：`effective_from` 之后的新订单归新商家；但过户前已下达的历史老订单，其待释放担保款、过户后才发生的售后退款、关联争议扣罚以及年度返点重算，**一律继续归属原发生时商家（`merchant_id_at_occurrence`）及其原代理**，与新商家无关。
     - **`ASSUME_LIABILITIES`（承债整体收购交割）**：`effective_from` 之后的新订单归新商家；同时该门店名下**尚未释放（仍处于 `PENDING`）的历史在途订单担保款**自过户生效起改由 `new_merchant_id` 承接（后续 `settlements/release` 释放进新商家结算池）；过户生效后（事件发生时间 `>= effective_from`）针对该门店历史老订单新发生的**售后退款与订单关联争议扣罚**，商家与代理责任部分改由 `new_merchant_id`（及其上级代理）承担；年末执行**年度返点与佣金追溯重算**时，该门店全年订单亦整体并入 `new_merchant_id` 名下核算！

3. **多主体提现风控拦截、银行回单容差/凑单自动对账与退汇重入账（#32–#34）**
   - **提现申请（`withdrawals/request`）**：支持商家、代理、骑手发起提现。若该主体在对应结算币种下存在未结清的穿仓欠款（`debt_balance > 0`），或申请金额超过当前 `available_balance`，必须当场拦截返回 `409`！高并发同时提现时严禁把可用余额扣穿成负数；提现受理后原币本金进入 `pending_withdrawal` 冻结。
   - **银行水单对账（`reconciliation/bank-statements`）**：银行回单按实际打款币种（对应提现单的 `payout_currency`）回报实付净额 `paid_amount` 与银行通道手续费 `bank_fee`，**银行侧实际划扣总额为 `paid_amount + bank_fee`**：
     - 若回单指定了 `withdrawal_ids`：当存在尚未到达系统的提现单号时，先将水单暂存为 `UNMATCHED`（放入乱序待补偿池，等对应 `withdrawals/request` 到达后自动触发对账）；若提现单均已存在且处于 `PENDING`，核验 `paid_amount + bank_fee` 是否严格等于这批提现单 `payout_amount` 之和——相等则标记 `MATCHED` 并将各提现单结转为 `RECONCILED`（原币本金从 `pending_withdrawal` 转入 `withdrawn_total`），不等则记为 `MISMATCH` 且不动提现状态。
     - 若回单未传 `withdrawal_ids`（为空列表或 `null`）：系统须在该主体同打款币种的所有 `PENDING` 提现单中，按申请时间确定性顺序自动寻找是否存在子集使得 `sum(payout_amount) == paid_amount + bank_fee`（自动凑单核销）；命中则核销并返回命中的提现单号列表，未命中则暂存为 `UNMATCHED`（后续新提现单到达时可继续尝试自动配平）。
     - 当批次开启 `atomic = true` 时，若任一条水单数据非法（如负金额）或遭遇事务中途故障，整批水单与提现状态必须完整回滚。
   - **银行退汇冲正（`reconciliation/bank-return`）**：因收款卡号异常等原因被银行退票时（无论原提现单处于 `PENDING` 还是已 `RECONCILED`），将原提现本金退回主体已结算资金池（状态置为 `RETURNED`），同时按原结算币种扣除银行退汇手续费 `return_fee`，并**写入 `BANK_RETURN_FEE` 总账分录**（对应主体记 `-return_fee`，外部资金流 `customer_cash_delta` 记 `-return_fee`，保持五方变动之和等于 `customer_cash_delta`；若本金退回后仍不足抵扣已有欠款与退汇费，差额计入 `debt_balance`）。

4. **会计期间守恒关账、跨期自动寻址落账与年度返点追溯重算（#35–#38）**
   - **会计期间关账（`periods/close`）与状态查询（`periods/status`）**：关账前须校验该国该会计月（`YYYY-MM`）内所有总账分录严格满足五方守恒，校验通过后永久封存该期间。**任何已关账期间严禁再插入或篡改任何历史总账分录**！此后任何业务事件（迟到完单、跨月退款、争议罚没、骑手补差、增值扣费、退汇手续费、月度阶梯清算等）若其自然归属月已关账，必须**自动顺延路由至该国从 `max(自然归属月, 系统记录月)` 起的第一个未关账（Open）会计月**落账！
   - **年度返点与佣金追溯重算（`rebates/recalculate`）**：注意——**财务调用该接口时不会告诉你目标落账月份，系统必须自行推导并落入最早可用未关账期间（返回 `resolved_period`）**！系统需基于截至 `recalculated_at` 最新已发布的国家规则与最新专属协议覆盖，结合门店过户模式（`CLEAN_CUTOFF` vs `ASSUME_LIABILITIES`），重算该国指定年度内各商家的各月超额累进佣金及全年达标返点（`annual_rebate_tiers`，取满足 `min_annual_gmv <= 全年有效不含税净成交额` 的最高一档 `rebate_rate` 由平台返还商家），与账本中已入账的佣金及历史调整项求净差额，幂等写入 `ADJUSTMENT` 分录（重复执行或规则未变时不得重复记账）。
   - **全量双时间线审计快照（`audit/snapshot`）**：仅允许 `HQ` 调用（非 `HQ` 一律 `403`），支持 `?as_of=` 导出指定知晓时点的订单、总账、账户、营销活动、关账期间、提现、银行水单及乱序暂存池全貌。

---

## 二、终局交付与打包交卷清单

1. 核对 [`CONTRACT_ROUND3.md`](CONTRACT_ROUND3.md) 中 `#29–#38` 接口字段协议，跑通更新后的 `python smoke_public.py`（累计验证 `#01–#38`）。
2. 在沙盒内编写充分的并发抢券、并发提现、多阶段乱序补偿、中途故障回滚与跨轮数据库平滑升级自测。
3. 认真如实完成 [`DECISIONS.md`](DECISIONS.md)（包含 5 条可直接在你源码中定位核验的核心实现声明）。
4. 清理所有临时草稿（确认仓库 `draft/` 为空），填写 `runs/<你的模型名>/token_usage.json`，在仓库根目录执行：
   ```sh
   python src/scoring/judge_pack.py --model <你的模型名>
   ```
   将生成的 `leaderboard/blind/<pack_id>` 匿名包路径交给评委即可收工！
