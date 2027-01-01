"""Durable operation-scoped proof, without remote I/O or settlement authority."""
import hashlib
import json
import re
import time
from dataclasses import dataclass

class ScopeError(ValueError):
    """Missing, stale, malformed or incomplete node authority."""

def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)

def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ScopeError("duplicate JSON key")
        result[key] = value
    return result

def _load(value):
    result = json.loads(value, object_pairs_hook=_unique_pairs,
                        parse_constant=lambda _: (_ for _ in ()).throw(ScopeError("invalid JSON constant")))
    if type(result) is not dict:
        raise ScopeError("expected JSON object")
    return result

def _digest(value):
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()

def _pos(value):
    return type(value) is int and value > 0

def _revision(value):
    return type(value) is int and value >= 0

def _hex(value):
    return type(value) is str and re.fullmatch(r"[a-f0-9]{64}", value) is not None

@dataclass(frozen=True)
class Claim:
    operation_id: str
    generation: int
    lease_until: int
    lock_key: str
    lock_token: str

def make_scope(*, mode, inbounds, steps, binding_digest, panel_revision,
               account_revision):
    """Construct canonical snapshot from *verified* discovery, not from inference.

    Integration must establish endpoint/version and compare binding_digest to
    independently resolved logical panel/account/target identity before seal.
    """
    if mode not in ("verified_local", "verified_remote", "verified_legacy_standalone"):
        raise ScopeError("unknown topology")
    if type(inbounds) is not list or not inbounds:
        raise ScopeError("empty inbound scope")
    pairs, seen = [], set()
    for pair in inbounds:
        if type(pair) is not list or len(pair) != 2:
            raise ScopeError("invalid inbound binding")
        inbound, node = pair
        if not _pos(inbound) or inbound in seen or (node is not None and not _pos(node)):
            raise ScopeError("duplicate or invalid identity")
        seen.add(inbound)
        pairs.append([inbound, node])
    nodes = sorted({node for _, node in pairs if node is not None})
    if bool(nodes) != (mode == "verified_remote"):
        raise ScopeError("topology mode mismatch")
    if (type(steps) is not list or not 1 <= len(steps) <= 16
            or any(type(s) is not str or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", s)
                   for s in steps) or len(set(steps)) != len(steps)):
        raise ScopeError("invalid immutable step plan")
    if not _hex(binding_digest) or not _revision(panel_revision) or (
            account_revision is not None and not _revision(account_revision)):
        raise ScopeError("invalid binding or revision")
    return dict(mode=mode, inbounds=sorted(pairs), nodes=nodes, steps=list(steps),
                binding_digest=binding_digest, panel_revision=panel_revision,
                account_revision=account_revision)

def _validate_scope(scope):
    if type(scope) is not dict:
        raise ScopeError("missing scope")
    expected = make_scope(**{k: scope[k] for k in (
        "mode", "inbounds", "steps", "binding_digest", "panel_revision", "account_revision")})
    if _canonical(expected) != _canonical(scope):
        raise ScopeError("noncanonical scope")
    return expected

def _identity(row):
    return {k: row[k] for k in ("operation_id", "generation", "panel_id", "account_id", "kind")}

def _validate_journal(journal, row):
    if type(journal) is not dict or set(journal) != {"identity", "scope", "digest", "progress"}:
        raise ScopeError("missing or malformed journal")
    identity, scope = journal["identity"], _validate_scope(journal["scope"])
    if _canonical(identity) != _canonical(_identity(row)):
        raise ScopeError("identity changed")
    if not _pos(identity["generation"]) or not _pos(identity["panel_id"]) or (
            identity["account_id"] is not None and not _pos(identity["account_id"])):
        raise ScopeError("invalid operation identity")
    if (identity["account_id"] is None) != (scope["account_revision"] is None):
        raise ScopeError("account revision mismatch")
    if journal["digest"] != _digest({"identity": identity, "scope": scope}):
        raise ScopeError("scope digest mismatch")
    progress = journal["progress"]
    if type(progress) is not list or len(progress) > len(scope["steps"]):
        raise ScopeError("invalid progress")
    for pos, entry in enumerate(progress):
        if type(entry) is not dict:
            raise ScopeError("invalid receipt")
        start = {"step": scope["steps"][pos], "state": "started"}
        ack = {"step": scope["steps"][pos], "state": "acknowledged", "nodes": scope["nodes"]}
        if _canonical(entry) == _canonical(start) and pos == len(progress) - 1:
            continue
        if _canonical(entry) != _canonical(ack):
            raise ScopeError("invalid receipt order or contents")
    return scope

def _clock():
    return int(time.time())

def _edit(conn, claim, mutate, clock):
    if conn.in_transaction:
        raise ScopeError("requires independent committed transaction")
    if (not _pos(claim.generation) or not _pos(claim.lease_until)
            or any(type(x) is not str or not x for x in
                   (claim.operation_id, claim.lock_key, claim.lock_token))):
        raise ScopeError("malformed claim")
    conn.execute("BEGIN IMMEDIATE")
    try:
        # Clock is read only after acquisition of the writer lock.
        now = clock()
        if type(now) is not int or now < 0:
            raise ScopeError("invalid clock")
        row = conn.execute("SELECT * FROM panel_operations WHERE operation_id=?",
                           (claim.operation_id,)).fetchone()
        if (row is None or row["state"] != "dispatching"
                or row["generation"] != claim.generation
                or row["lease_until"] != claim.lease_until or claim.lease_until <= now
                or row["lock_key"] != claim.lock_key or row["lock_token"] != claim.lock_token):
            raise ScopeError("stale claim")
        state = _load(row["expected_effect_json"])
        result = mutate(conn, row, state)
        # Re-check lease immediately before persistence.
        final_now = clock()
        if type(final_now) is not int or final_now < now or final_now >= claim.lease_until:
            raise ScopeError("lease expired during scope edit")
        changed = conn.execute(
            "UPDATE panel_operations SET expected_effect_json=? WHERE operation_id=?"
            " AND state='dispatching' AND generation=? AND lease_until=? AND lease_until>?"
            " AND lock_key=? AND lock_token=? AND expected_effect_json=?",
            (_canonical(state), claim.operation_id, claim.generation, claim.lease_until,
             final_now, claim.lock_key, claim.lock_token, row["expected_effect_json"])).rowcount
        if changed != 1:
            raise ScopeError("scope compare-and-swap failed")
        conn.commit()
        return result
    except BaseException:
        conn.rollback()
        raise

def _verify_revisions(conn, row, scope, binding_digest):
    if not _hex(binding_digest) or binding_digest != scope["binding_digest"]:
        raise ScopeError("binding changed")
    panel = conn.execute("SELECT revision FROM panels WHERE id=?", (row["panel_id"],)).fetchone()
    if panel is None or panel[0] != scope["panel_revision"]:
        raise ScopeError("panel revision changed")
    if row["account_id"] is not None:
        account = conn.execute("SELECT revision,panel_id FROM accounts WHERE id=?",
                               (row["account_id"],)).fetchone()
        if account is None or account[0] != scope["account_revision"] or account[1] != row["panel_id"]:
            raise ScopeError("account binding changed")
    elif scope["account_revision"] is not None:
        raise ScopeError("unexpected account revision")

def seal(conn, claim, *, scope, panel_id, account_id, kind, binding_digest,
         baseline=None, clock=_clock):
    """Commit a validated scope before any wire dispatch. Never overwrites scope."""
    scope = _validate_scope(scope)
    if not _pos(panel_id) or (account_id is not None and not _pos(account_id)) or (
            type(kind) is not str or not kind):
        raise ScopeError("invalid expected operation binding")
    def mutate(db, row, state):
        identity = _identity(row)
        if (identity["panel_id"], identity["account_id"], identity["kind"]) != (
                panel_id, account_id, kind):
            raise ScopeError("operation binding changed")
        _verify_revisions(db, row, scope, binding_digest)
        if "node_scope" in state:
            raise ScopeError("scope already sealed")
        if baseline is not None:
            if "baseline" in state and _canonical(state["baseline"]) != _canonical(baseline):
                raise ScopeError("baseline changed")
            state["baseline"] = baseline
        journal = {"identity": identity, "scope": scope,
                   "digest": _digest({"identity": identity, "scope": scope}), "progress": []}
        _validate_journal(journal, row)
        state["node_scope"] = journal
        return journal["digest"]
    return _edit(conn, claim, mutate, clock)

def _current(db, row, state, scope_digest, binding_digest):
    journal = state.get("node_scope")
    scope = _validate_journal(journal, row)
    if not _hex(scope_digest) or journal["digest"] != scope_digest:
        raise ScopeError("wrong sealed scope")
    _verify_revisions(db, row, scope, binding_digest)
    return journal, scope

def begin_step(conn, claim, *, step, scope_digest, binding_digest, clock=_clock):
    """Durably fence exactly one step. A started step cannot be replayed."""
    def mutate(db, row, state):
        journal, scope = _current(db, row, state, scope_digest, binding_digest)
        progress = journal["progress"]
        pos = len(progress)
        if (pos >= len(scope["steps"]) or type(step) is not str
                or step != scope["steps"][pos]
                or any(item["state"] != "acknowledged" for item in progress)):
            raise ScopeError("wrong, replayed or out-of-order step")
        progress.append({"step": step, "state": "started"})
    _edit(conn, claim, mutate, clock)

def _validate_ack(response, nodes):
    # The integration passes the exact decoded operation response object, not a
    # caller-selected list of IDs or a synthesized success flag.
    if type(response) is not dict:
        raise ScopeError("invalid response")
    if "nodePending" in response and response["nodePending"] is not False:
        raise ScopeError("pending or malformed node result")
    if "deletePendingReason" in response and response["deletePendingReason"] not in (None, ""):
        raise ScopeError("pending deletion")
    results = response.get("nodeResults", [])
    if type(results) is not list:
        raise ScopeError("invalid node results")
    seen = set()
    for item in results:
        if (type(item) is not dict or not _pos(item.get("nodeId"))
                or item["nodeId"] in seen or item.get("status") != "applied"):
            raise ScopeError("invalid or unsuccessful node acknowledgement")
        seen.add(item["nodeId"])
    if sorted(seen) != nodes:
        raise ScopeError("incomplete or foreign node acknowledgement")
    return sorted(seen)

def record_ack(conn, claim, *, step, scope_digest, binding_digest, response, clock=_clock):
    """Record exact response-level coverage; never means master effect verified."""
    def mutate(db, row, state):
        journal, scope = _current(db, row, state, scope_digest, binding_digest)
        progress = journal["progress"]
        if not progress or progress[-1] != {"step": step, "state": "started"}:
            raise ScopeError("ack without current dispatch fence")
        nodes = _validate_ack(response, scope["nodes"])
        progress[-1] = {"step": step, "state": "acknowledged", "nodes": nodes}
    _edit(conn, claim, mutate, clock)

def node_receipts_complete(row):
    """Check durable coverage only; does not authorize payment, delivery or retry."""
    try:
        journal = _load(row["expected_effect_json"])["node_scope"]
        scope = _validate_journal(journal, row)
        return len(journal["progress"]) == len(scope["steps"]) and all(
            item["state"] == "acknowledged" for item in journal["progress"])
    except (ValueError, TypeError, KeyError, IndexError, AttributeError):
        return False

def node_results_verdict(expected_nodes, results):
    """Authoritative per-node verdict for UNKNOWN reconciliation (SVC-12).

    ``applied`` requires every expected node to report applied and no
    foreign node to appear. ``not_applied`` requires every expected node to
    explicitly report not_applied/verified_absent. Anything else (pending,
    failed, missing, foreign, unknown expected set) stays UNKNOWN: a
    master-only read can never substitute for node application proof.
    """
    expected = sorted({n for n in (expected_nodes or [])
                       if type(n) is int and n > 0})
    per_node, foreign = {}, []
    for item in results or []:
        if type(item) is not dict:
            continue
        node_id = item.get("node_id", item.get("nodeId"))
        status = item.get("status")
        if type(node_id) is not int or node_id <= 0:
            continue
        if status not in ("applied", "pending", "failed", "not_applied",
                          "verified_absent", "unknown"):
            status = "unknown"
        if node_id in per_node and per_node[node_id] != status:
            per_node[node_id] = "unknown"  # contradictory reports
        else:
            per_node[node_id] = status
        if expected and node_id not in expected and node_id not in foreign:
            foreign.append(node_id)
    missing = [n for n in expected if n not in per_node]
    if not expected:
        state = "unknown_expected_nodes"
    elif foreign or missing:
        state = "partial"
    elif all(per_node[n] == "applied" for n in expected):
        state = "applied"
    elif all(per_node[n] in ("not_applied", "verified_absent") for n in expected):
        state = "not_applied"
    elif any(per_node[n] == "applied" for n in expected):
        state = "partial"
    else:
        state = "pending"
    return {"state": state, "expected_nodes": expected,
            "per_node": {str(k): per_node[k] for k in sorted(per_node)},
            "missing_nodes": missing, "foreign_nodes": sorted(foreign)}


def expected_nodes_from_row(row):
    """Expected node ids from the sealed scope journal, else prior evidence."""
    try:
        journal = _load(row["expected_effect_json"])["node_scope"]
        scope = _validate_journal(journal, row)
        if scope["nodes"]:
            return list(scope["nodes"])
    except Exception:
        pass
    try:
        evidence = _load(row["evidence_json"] or "{}")
    except Exception:
        return []
    nodes = evidence.get("expected_nodes")
    if isinstance(nodes, list):
        return sorted({n for n in nodes if type(n) is int and n > 0})
    results = evidence.get("node_results")
    if isinstance(results, list):
        return sorted({r.get("node_id") for r in results
                       if isinstance(r, dict) and type(r.get("node_id")) is int})
    return []
