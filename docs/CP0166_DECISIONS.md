# CP0166 WP01/WP02 — decisions and defaults (worker A: auth + finance)

Base: `69abe954fd3a79abdfaefcc216794e394317e7d2`. Synthetic tests only; no
live panel/bot/database was touched. Anything not exercised by
`tests/test_cp0166_auth_finance.py` or the focused suites named in the
handoff is **NOT VERIFIED**.

## Safe defaults taken

1. **Referral rewards (SVC-51)** are disabled unless BOTH
   `referral_budget_toman` (finite total program budget, paid + pending
   reservations) and `referral_reward_cap_toman` (per-reward cap) are
   configured in `system_settings`. Optional
   `referral_referrer_cap_toman` bounds one referrer. No period budget was
   invented; the budget is total spend until the owner raises it.
2. **Below-cost fixed price (SVC-09)** fails closed: a fixed tier price
   below the upstream edge obligation raises `PricingError`. No audited
   root override existed, so none was invented. Tier *discounts* remain
   root policy, except in the generic addon/digital chain where a
   discounted final price below upstream also fails closed.
3. **Addon (SVC-58)** one-dimensional sale fails closed in
   `available_kinds`: GiB requires usable time, days require usable quota.
   Both exhausted routes to plan renewal (both dimensions restart). A
   combined volume+days addon remains deferred: who pays for the dead
   period (shift vs restart pricing basis) is an owner policy decision.
4. **Legacy issuance (SVC-02)** is permanently closed for *new* intents,
   fail-closed: readiness False/unavailable/raising never reopens it.
   Already-accepted pre-cutover intents drain; canonical/manual-pool sales
   use authorized quote/order paths independent of the legacy gate.
5. **Card upstream debt (SVC-01/45)** is reserved as edge holds at order
   creation (credit/prepaid checked before the customer pays) and captured
   on receipt approval. In-flight pre-CP0166 card orders without holds are
   backfilled at approval with direct postings; `valid_payment` still
   accepts already-accepted legacy orders with no holds during the drain
   window — remove that branch after in-flight orders complete.
6. **Settlement (SVC-46)**: received money always posts — up to current
   edge debt, excess to the rep's wallet in the parent tenant. A genuinely
   late settlement receipt posts the same way. Root *manual* settlement
   (`settlement_service.manual_payment`) still rejects overpayment because
   root can enter the exact amount.
7. **Rep purchase (SVC-03/06)**: buyer identity is the unique active
   `representatives.telegram_id` membership; seller is the direct parent,
   not the bot merchant. `bot_users.role/rep_id/tier` are never authority.
   Persona `user` buys as a customer even if a membership exists.
8. **Customer owner (SVC-04)**: quote/intent carry `owner_tg_id` /
   `customer_tg_id` for an approved customer assigned to the buying rep;
   the config is delivered to the customer and the rep receives a receipt
   without the config. A bare display name keeps legacy behaviour.
9. **Origin gate (SVC-48)**: a decided+approved customer is not locked to
   the origin bot; an undecided applicant remains origin-bound.
10. **Quote integrity (SVC-49/19)**: destination columns are in the
    fingerprint and snapshot; pre-CP0166 quotes load only during the
    migration window and only if their snapshot destination matches.
    Renewal/addon quotes without binding revisions are refused at freeze
    time and at order creation.

## Parent integration required (files outside worker A ownership)

- `rep_bot.py` (SVC-31): wrap every `CommandHandler` registration with
  `authorization_policy.guard_command(handler, "<command>")`. Sensitive
  root mutations still need their preview + one-use nonce inside handlers.
- `operation_service.py`: `finalize_success` rejects card orders with
  holds (`card success conflicts with wallet reservations`) and
  `finalize_failure` compensation now reverses captured upstream debt via
  `payment_service.compensate_card_order`. Allow card orders whose holds
  are exactly the captured `edge:` holds; keep rejecting wallet holds.
  Also set `accounts.owner_tg_id`/`seller_key` from quote spec
  (`owner_tg_id`, `seller_key`) in paid purchase finalization, and deliver
  to the owner (SVC-04).
- `paid_renewal.py` (SVC-19): missing revision in spec must go to operator
  review instead of defaulting to the current revision for already-accepted
  legacy orders (`valid_payment` now rejects those, which routes them to
  review, but the explicit check belongs there too).
- `panel_admin_ui.py` (SVC-45): addon rep prices
  (`extra_gib_rep_price`/`extra_day_rep_price`) have no writer; a rep
  seller with unset rep base price now fails closed at quote time.
- `checkout_ui.py` / `refund_service.py`: display and refund paths that
  assume card orders have no holds must learn captured upstream edge holds.
- Existing tests that pin the old behaviour need updating for: settlement
  overpayment now posting partial+excess, open attempts reserving card
  capacity, timely-receipt bank resolution fulfilling instead of refunding,
  renewal quotes requiring revisions, pool expiry window, and referral
  rewards requiring budget+cap settings.

## NOT VERIFIED

- Live panel/3x-ui (any version), live bot tenants, WHM/hosting, real
  cards/receipts, concurrency under real load, and migration of a
  production database with in-flight legacy intents/orders.
- Combined volume+days addon pricing basis (owner policy, SVC-58).
- Hashed multi-platform lockfile (SVC-24): exact-version locks ship;
  `--require-hashes` needs package-index enumeration of every supported
  Python/platform artifact and must not be fabricated locally.
