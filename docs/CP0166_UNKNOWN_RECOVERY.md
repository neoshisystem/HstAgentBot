# CP0166 WP-05 — UNKNOWN recovery contract

Scope: operation lifecycle only (`operation_service`, `operation_worker`,
`paid_renewal`, `paid_purchase`, `rotation_service`,
`reconciliation_service`, `reservation_dispatch`, `operation_node_scope`,
`operation_reports`). Adapter read-back (SVC-53 adapter side), finance
capture/refund policy, auth and UI wiring are parent/other-worker work;
this package exposes the APIs below for that wiring.

## Outcome classification (never conflated)

| Classification | Meaning | Automatic action |
|---|---|---|
| `applied` | Exact intended quota/expiry/enablement proven (directional `used_bytes`) | Finalize/capture once via existing finalizers |
| `failed_not_applied` | Proven not applied **and** permanent | Finalize failure/compensation once |
| `unsent` | Dispatch ticket never consumed (crash after claim) | Requeue same intent, bounded |
| `unsent_retryable` | Wire write proven absent, cause transient (lookup unavailable, capability, feature/lifecycle, inbound disabled) | Requeue with backoff, bounded; **no refund, no capture** |
| `unsent_operator` | Provably unsent but needs a human (decryption failure, binding/identity change, manual disable) | Escalate/dead-letter immediately |
| `unknown` | Write may have applied (timeout, node-unverified, partial) | Read-only probes only; **never blind resend, duplicate, capture or refund** |

## Directional matching (SVC-16/17/53 operation side)

`operation_service.directional_effect_match(before, target, observed, now=…)`

- Quota, expiry, quota/time modes: **exact intended values** are the proof.
- `used_bytes` is directional: legitimate traffic increase never blocks an
  effect proven by exact quota/expiry/mode changes. A **reset-only** effect
  is proven only by an authoritative decrease; unchanged, increased or
  missing `used_bytes` stays `ambiguous` (`reset_unproven`).
- Manual disable after application is preserved (`manual_disable_preserved`,
  applied with `enabled_after=False`).
- Re-enabling a manually suspended client is a **conflict**, never silent
  success. Re-enabling a depleted/expired client is accepted and recorded
  (`reenabled_after_depletion_or_expiry`). Snapshot `disable_reason`
  (`manual|suspended|…` vs `depleted|expired`) wins when present.
- Partial application (quota moved, expiry not) is `conflict` → probes →
  operator, with a recorded diff.
- `not_applied` (before-state read-back) never authorizes redispatch: two
  unchanged read-backs do not exclude an outstanding delayed write.
  Redispatch requires authoritative nonapplication/idempotency proof
  (ticket never consumed, wire write proven absent, or sealed purchase
  anchor absent for the exact generation). Intervening unknown
  observations reset the candidate sequence; stale generations are inert.
- Concurrent subscription-link/credential rotation and inbound/invariant
  drift are recorded as diff, not allowed to strand a proven effect.
  Rotation candidate equality is authoritative proof.

## Node-unverified (SVC-12)

- Adapter evidence may carry sanitized `node_results`
  (`[{node_id, status}]`); operation side stores them plus
  `expected_nodes`. Sealed node-scope journal nodes win when present
  (`operation_node_scope.expected_nodes_from_row`).
- `node_results_verdict(expected, results)`: `applied` only when **every**
  expected node reports `applied` and no foreign node appears;
  `not_applied` only on explicit per-node `not_applied/verified_absent`;
  pending/failed/missing/foreign/unknown-expected-set stay UNKNOWN.
- `adapter.probe_node_application(email)` is implemented for 3x-ui: it
  maps client inboundIds to nodeIds and node health, reporting only
  `pending`/`unknown`. v3.13.0 has no per-client node-application GET
  (`nodeResults` exist only on mutation responses), so a master-only read
  never proves `applied`; operations stay UNKNOWN/escalated.
- On escalation the customer gets one «در حال بررسی» outbox notice
  (`panel-operation:{id}:unknown`); no success/failure claim.

## Probes, backoff, escalation, dead-letter (SVC-13/15)

Recovery state persists in `evidence_json.unknown_recovery` (no schema
change): `first_unknown_at`, `probes`, `next_probe_at`, `escalated_at`,
`dead_letter_at`, `classification`, `reason`, `diff`,
`pre_dispatch_attempts`, `next_attempt_at`.

Defaults (`UnknownPolicy`, all env-configurable, malformed values fall
back to defaults):

| Env | Default | Meaning |
|---|---|---|
| `CP0166_UNKNOWN_PROBE_INITIAL_SECONDS` | 30 | first probe delay |
| `CP0166_UNKNOWN_PROBE_MAX_SECONDS` | 900 | backoff cap (exponential, deterministic jitter from attempt ≥2) |
| `CP0166_UNKNOWN_ESCALATE_AFTER_SECONDS` | 3600 | UNKNOWN SLA → operator queue |
| `CP0166_UNKNOWN_MAX_PROBES` | 12 | probe budget → operator queue |
| `CP0166_PRE_DISPATCH_MAX_ATTEMPTS` | 8 | unsent retries before dead-letter |
| `CP0166_PRE_DISPATCH_MAX_AGE_SECONDS` | 86400 | unsent retry age cap |
| `CP0166_PREPARED_TTL_SECONDS` | 900 | prepared rotation intent TTL (SVC-20) |

Escalation/dead-letter **never** compensates, refunds, captures or
resends. Dispatch and reconciliation queues are fetched separately and
interleaved in both `paid_renewal.process_pending` and
`rotation_service.process_pending`; poison rows back off via
`next_probe_at` and leave the eligible set once escalated, so healthy
paid work cannot starve (SVC-15).

## Lease, heartbeat, job ownership (SVC-18/22)

- `operation_worker.heartbeat(conn, claim=…)` extends a live lease;
  expired/stale generations never revive and their results stay UNKNOWN.
- `dispatch_claimed(..., heartbeat_factory=lambda: database.get_db())`
  beats at lease/3 during long multi-node dispatch (wired in renewal,
  rotation, reservation). A missed beat degrades to UNKNOWN, never resend.
- Paid jobs carry an owner token (`scheduled_jobs.lease_token`); stale
  workers cannot transition jobs. Terminal completion is allowed only
  when the operation itself is terminal.

## Operator exit APIs (parent/UI wiring)

- `reconciliation_service.unknown_queue(conn, now=…)` — escalated /
  dead-letter queue with age, probes, classification, diff.
- `operation_reports.unknown_backlog(ctx, now=…)` — root-only counts +
  oldest age for backlog alarming (INV-07).
- `reconciliation_service.operator_decide(conn, operation_id=…,
  actor_id=…, decision=…, reason=…, now=…, account_mapping=…)` —
  requires escalation/SLA expiry, actor and recorded reason.
  `applied`/`not_applied` finalize through the existing evidence-bound
  finalizers (capture/refund exactly once, audit fields in evidence).
  `compensate` records intent plus one idempotent
  `unknown_compensation` finance task (`money_moved=False`,
  `finance_wiring_required=False`, `finance_task_key=...`); money moves
  only through the refund workflow.
  `requeue` resets probe budget/SLA for another probe cycle.
- `paid_renewal.operator_requeue(conn, order_id=…, actor_id=…,
  reason=…, now=…)` — recorded exit from `operator_review` jobs.

## Intentional behaviour changes (existing tests to update at integration)

1. Legitimate `used_bytes` drift before/during renewal or add-on now
   completes the paid order instead of definite-failure + refund
   (`test_proven_no_write_compensation…`,
   `test_proven_addon_failure_credits…`).
2. Revoked authority / unsupported rotation scope before send is
   retryable-until-TTL instead of immediate definite failure
   (`test_revoked_authority…`, `test_unsupported_credential_scope…`).
3. Disabled inbound on paid purchase retries/escalates instead of
   immediate refund (`test_no_write_refund_and_capacity_release…`).

## NOT VERIFIED

Live panel/node behaviour, adapter `probe_node_application`, adapter-side
SVC-53 read-back, finance compensation wiring, and UI surfacing of the
operator queue. Synthetic tests: `tests/test_cp0166_operations.py`.
