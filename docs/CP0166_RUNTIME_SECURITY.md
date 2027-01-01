# CP0166 — Runtime, UI, Security & Readiness (WP-06..WP-09, worker package D)

Base: `69abe954fd3a79abdfaefcc216794e394317e7d2`. Synthetic tests only;
live panel/bot/host acceptance remains `NOT VERIFIED` until isolated-lab runs.

## Defaults chosen

- **Gateway**: same-host by default, as a *separate* systemd unit
  (`<service>-gateway.service`, `sub_gateway.py`), loopback bind
  `127.0.0.1:8088` (`SUB_GATEWAY_BIND`), independent restart, real listener
  health (`GET /healthz`, DB readiness `GET /readyz`) probed by the installer.
  External hosting is an explicit contract: `--gateway-external` requires an
  HTTPS `SUB_GATEWAY_BASE_URL` and the operator verifies external `/healthz`.
  A subscription link is only "ready" when the independent listener is healthy.
- **Partial failure**: any failed subscription source ⇒ whole response is
  `503` + empty body + `Retry-After: 60` + `X-Subscription-Status:
  partial_failure_retryable` (or `all_sources_failed`). Never HTTP 200 with a
  subset, because clients replace their full list. Healthy-empty stays 200.
- **Retention**: never silently deletes user/financial/support/receipt/audit
  records. `retention_plan` is a dry-run count; `apply_retention` requires
  `confirm=True` and only removes sent outbox rows / completed jobs past the
  horizon (default 180 days). Corrupt backup archives are bounded by moving
  excess (newest 3 kept in place) into `quarantine/` — moved, never deleted.
- **Backup schedule**: daily systemd timer (`<service>-backup.timer`,
  `Persistent=true`, randomized delay) running the encrypted verified backup;
  `archive_retention_report` alarms on stale/corrupt archives.
- **Workers**: supervised with bounded restart (default 3, exponential
  backoff), per-worker health (`runtime_workers.health/workers_ready`), and a
  secret-free failure alarm (log + optional callback). Periodic jobs retry
  with bounded backoff (3 attempts) then dead-letter as `failed`.
- **HTTP panels**: non-loopback `http://` requires explicit confirmation
  (`PanelEndpoint.require_http_confirmation`) and carries a persistent
  Persian warning (`http_warning_fa` / `http_panel_warning`); loopback HTTP
  is allowed with a local-only note; HTTPS has no warning.
- **Deletion**: confirm page shows open obligations and issues a one-shot
  nonce (15 min, bound to admin session + target); stale/forged callbacks are
  rejected. Deletion quarantines owned accounts (owner removed, disabled,
  tombstoned, sub-id cleared), revokes grants, disables subscription
  profiles, and preserves financial/wallet/order/support/receipt/audit rows.
  Quarantined accounts are not claimable until root reassigns them.
- **Evidence**: `readiness_evidence.redact_evidence` drops sensitive keys and
  scans string *values* for URLs, subscription links, UUIDs and token-shaped
  strings. Readiness observations are redacted on load.
- **Menus**: an allowed-but-unavailable menu item stays visible, labelled
  «(غیرفعال)», and opens a why/how page (`v52:featurehelp:*`, including the
  generic `unavailable` key). Service-sale readiness derives from catalog
  facts: active panel + either credential column + selected inbound + active
  mapped plan, with concrete Persian reasons.
- **Checkout preview**: buyer sees final amount, own coupon (percent/cap/
  applied distinguished) and service spec (duration, volume, inbound/
  protocol, location/node, expiry basis, delivery). The internal price chain
  is never rendered.
- **Order detail**: state-appropriate registered actions (continue payment /
  resend receipt, view service/config after delivery, support with order id).
  No cancel/refund button is emitted until a nonce-bound handler exists.
- **Expiry/outbox**: expiry warnings cover quota-exhausted/on-hold accounts
  and fall back from an inactive seller bot to the primary bot, with an
  operator-visible reason. Terminal outbox rows always alarm; dead-letter
  summary + idempotent requeue exist (`delivery_unknown` requeue requires
  proof of non-delivery).
- **Support photos**: admission follows FSM state + workflow role (root
  included); photo and image-document (JPEG/PNG/WebP/GIF, ≤10 MiB) accepted
  via `support_workflows.photo_attachment_decision`.
- **Readiness**: a contract is proven only by its own unskipped testcases in
  its own module — one aggregate JUnit cannot vouch for every contract, and a
  skipped contract testcase blocks it. Entrypoint scenarios
  (`ENTRYPOINT_SCENARIOS`, three roles + gateway + support photo) gate
  readiness separately from test counts (`test_count_is_not_acceptance`).
  `governance_status` flags stale recorded heads in docs/PR bodies.
- **Dependencies**: compatible-release caps in `requirements.txt`; a hashed
  lockfile remains the release target (not generated here).

## Parent integration notes (files outside this package's ownership)

1. `rep_bot.py` `handle_photo`: call
   `support_workflows.photo_attachment_decision(ctx, fsm_state, message)`
   before the end_user/rep role gate so root support replies work (SVC-62);
   route document-image messages through the same decision.
2. `rep_bot.py` order list / seller views: use
   `checkout_ui.order_notice_recipients` + `order_page_window` for seller/
   parent sale & delivery notices and pagination (SVC-10); enqueue one
   idempotent outbox row per recipient. Legacy intent history unification is
   still owned by the finance/operations packages.
3. `operation_worker.py` `_public_evidence`: store evidence only through
   `readiness_evidence.redact_evidence` (SVC-21) and validate
   `dispatch_origin` against a whitelist.
4. Panel wizard (`panel_admin_ui.py`): call `http_panel_warning(url)`; block
   save until explicit confirmation for non-loopback HTTP and show
   `warning_fa` persistently on the panel card (SVC-63).
5. Coupon admin edit (`finance_admin_ui.py`, finance-owned): render
   percent/cap/fixed via `checkout_coupon_ui.coupon_terms_fa` semantics
   (SVC-50 display side done here; edit form is finance-owned).
6. Existing tests pinning the old contracts need updating by their owners:
   partial-failure HTTP 200 (`tests/test_v52_gateway_payload.py`,
   `tests/test_audit13.py` r042), bot delete callback name
   (`tests/test_v52_s60_live_audit_fixes.py` expects `v52:bot:delete:`),
   and any assertion on the rendered price chain.
7. Worker admission gates should consult `runtime_workers.workers_ready`
   and outbox `dead_letter_summary` for operator pages; scheduler handler
   for `backup_period_spec` is a fallback to the installer timer.
8. CI/readiness manifest: emit per-contract JUnit (or one JUnit containing
   each contract module's own unskipped testcases) plus `entrypoints`
   booleans per `ENTRYPOINT_SCENARIOS`; run CI on the real PR base.

## NOT VERIFIED

Live gateway listener/TLS, installer on a real host, backup timer firing,
worker restart under systemd, Telegram photo delivery, and panel HTTP
warning in the real wizard — all require the isolated-lab acceptance run.
