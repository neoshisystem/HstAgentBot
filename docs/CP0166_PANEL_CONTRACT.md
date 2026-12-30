# CP0166 Panel Contract (WP-03 / WP-04)

Reviewed central-client updates: **3x-ui v3.13.0 and v3.13.5**. No universal compatibility is claimed.

## Panel types

| Type | New sale | Notes |
|---|---|---|
| `3x-ui` v3.13.0 and v3.13.5 | mint at sale | Supported contract, incl. node ack fields |
| `3x-ui` v3.11.0 | independent panels only | No node ack; exact read-back compensates. Multi-node mutation is unsupported — upgrade to 3.13.0 |
| other 3x-ui versions | no | `unsupported_needs_review` until verified |
| `manual` / pool | from pre-allocated stock | Existing manual-pool flow preserved; not a mint-at-sale catalogue panel |
| Marzban / Hiddify / Rebecca | no | Visible but disabled in the wizard, with reason and the way forward; no dead test/activate buttons |

`panel_version_support(version, multi_node=...)` in `panel_adapters/models.py`
is the single classifier. `verify_connection` reports `version_support` and
`transport_security` (`https` / `http_insecure` metadata flag only; HTTP
transport policy belongs to WP-08).

## Lifecycle

Stored: `active | capacity | drain | maintenance` + `is_hidden`.
Display: `active | sold_out | hidden | drain | maintenance`
(`capacity` ≡ `sold_out`). `eligibility_service.lifecycle_policy` is canonical:

- `active`: new sales + renewals
- `sold_out` / `hidden`: **no new sales, renewals stay open**
- `drain` / `maintenance` (also when hidden): both closed
- unknown: fail closed

## Sale eligibility

`eligibility_service.sale_decision(...)` returns `sellable`, machine-readable
`reasons`, lifecycle policy, panel support and `mintable`. It checks plan
active/audience/`sale_status`, panel lifecycle+hidden, unsupported driver
type, actor capability/tier, rep assignment and plan/panel scope.
Catalogue checkout must additionally require `mintable` (3X-UI with an
automatic naming strategy); manual/pool sells from stock.
`plan_terms_decision`: `gb=0` is unlimited, not invalid; custom/stepped plans
need a chosen amount from the quote flow.

Sellable inbounds for a fresh UUID client are enabled **VLESS/VMess** only
(`SELLABLE_PROTOCOLS`). Inbound listings carry remark, port, protocol,
transport, node id/name and a `sellable` flag; an empty configured set means
the deterministic first sellable inbound by id, and a configured set that is
not a subset of the live sellable set is an explicit error.

## Capacity

`reserve_capacity` takes a fresh snapshot, a TTL (default 6h) and optionally
`visible_client_emails`. One prospective client counts once across snapshot,
active reservations and in-flight `create_client` operations. Near the cap
(≤2 slots left) the snapshot must be ≤30s old, otherwise the caller must
re-observe. `expire_stale_reservations` releases only expired reservations
with no in-flight operation and no live order; UNKNOWN work keeps its slot.

## CP0215 update contract

Compared [v3.13.0 (522ad1e) to v3.13.5 (8557685)](https://github.com/MHSanaei/3x-ui/compare/v3.13.0...v3.13.5).
The public OpenAPI paths for server/status, clients/get, traffic, update,
bulkEnable, bulkDisable, bulkAdjust and resetTraffic match. The separate
updateTraffic endpoint changed and is outside this binding. Use authenticated
`obj.panelVersion` only. A single v/V prefix and whitespace are accepted.
Unreviewed patch versions, prereleases and build suffixes cannot select a
contract. A missing status is transient. A known unsupported version stops
before the write. Rotation never resends an uncertain write.

- [Partial update](https://github.com/MHSanaei/3x-ui/blob/8557685aa14feee51c69e1668890678bd0292380/internal/web/service/client_partial_update.go#L12-L34)
  preserves omitted fields and per-inbound flow. Send only subId, credential
  id, totalGB (bytes) and/or expiryTime (ms) as intended. ClientRecord.id is
  the numeric row key, uuid is the read credential. A unique valid path
  segment may be 24 hex characters. No UUID format requirement for subId.
- [Controller](https://github.com/MHSanaei/3x-ui/blob/8557685aa14feee51c69e1668890678bd0292380/internal/web/controller/client.go#L354-L398)
  can report partial application. Bulk switches take emails and report
  changed/skipped. Check nodePending and nodeResults independently. Neither
  ACK nor a master GET establishes independent node or session proof.
  Depletion now considers every server (client_renewal_reenable.go). Never
  assume automatic reactivation. Verify current limits, enablement and usage.
- [Legacy topology](https://github.com/MHSanaei/3x-ui/blob/c621ba9014a6aa21fd7c9ecf45655e44e24ebf13/internal/web/service/inbound.go#L332-L366)
  uses authenticated inbounds/options. Local nodeId is omitted. Require
  visible local coverage of every attached inbound before legacy replacement.
- Acceptance after independent installation requires a **new** private UI
  confirmation, one POST, a matching generation and fresh readback, unchanged
  sibling credentials and a fresh owner result. Never replay prior requests.

## Adapter semantics (reviewed versions)

- `totalGB` is **bytes** on the wire despite its name; `0` = unlimited.
- Node ack: absence of `nodeResults` never proves multi-node coverage.
  When expected node ids are known (target inbounds' `nodeId`), every node
  must report `applied`. `create_client` accepts `expected_node_ids` in spec.
- Session: password-auth login is serialized; an auth failure drops the
  stale cookie and re-logs-in once. Only safe methods (GET/HEAD) are retried
  once; a mutation is never blindly resent and its outcome stays UNKNOWN.
- `bulkAdjust` **shifts** quota and the current expiry; it does not restart
  expiry from now. A client auto-disabled by depletion is auto re-enabled
  when the adjustment lifts depletion; a manually disabled client stays
  disabled. Read-back verifies exactly that.
- Credentials: first colon splits `username:password` (password may contain
  colons/spaces); JSON `username`/`password` is the unambiguous form and is
  stored canonically. Password login with 2FA is explicitly unsupported —
  use a Bearer API token.
- Sync: rep scope tokens match only as delimited prefixes; existing owners
  are never reassigned by scope; quota is stored exactly; unknown quota/time
  for a new client goes to operator review instead of becoming fake
  unlimited; clients absent from a successfully read panel are tombstoned
  only if previously observed and with no in-flight operation.

## Integration notes for the parent

- `purchase_checkout.py` (not owned here): use `sale_decision` reasons for
  catalogue labelling/pagination (SVC-35), require `mintable`, pass
  `visible_client_emails` to `reserve_capacity`, and resolve inbounds via
  `resolve_sellable_inbound_ids`.
- Router wiring needed for new callbacks: `v52:plans:page:<n>` →
  `tariff_hub(ctx, page=n)` and `v52:ps:<plan_code>:<status>` →
  `apply_plan_sale_status`.
- Existing test `tests/test_v52_capacity.py` pins `expires_at is None`;
  reservations now carry a TTL, so that assertion must be updated.
- Addon quote target expiry must use shift-from-current-expiry semantics.
