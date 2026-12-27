"""Pure topology and ACK checks for a verified panel contract.

No transport, configuration, database, or settlement activity occurs here.
The adapter must establish the endpoint/version and authoritative target list
before choosing a contract. Unknown or invalid topology raises ScopeUnknown.
"""
from dataclasses import dataclass
from enum import Enum

class ScopeUnknown(ValueError):
    """No authoritative exact topology or acknowledgement."""

class DiscoveryContract(Enum):
    VERIFIED_CURRENT_OPTIONS = "verified_current_options"
    VERIFIED_LEGACY_STANDALONE = "verified_legacy_standalone"

def _positive(value):
    return type(value) is int and value > 0

def _ids(values):
    if (type(values) not in (list, tuple) or not values
            or any(not _positive(value) for value in values)
            or len(set(values)) != len(values)):
        raise ScopeUnknown("invalid target inbound IDs")
    return set(values)

@dataclass(frozen=True)
class NodeScope:
    mode: str
    inbound_to_node: tuple[tuple[int, int | None], ...]
    nodes: tuple[int, ...]

def _validated(scope):
    if type(scope) is not NodeScope or not scope.inbound_to_node:
        raise ScopeUnknown("invalid node scope")
    if type(scope.inbound_to_node) is not tuple or type(scope.nodes) is not tuple:
        raise ScopeUnknown("invalid immutable scope")
    seen=set()
    expected=set()
    for pair in scope.inbound_to_node:
        if type(pair) is not tuple or len(pair)!=2:
            raise ScopeUnknown("invalid binding")
        inbound,node=pair
        if not _positive(inbound) or inbound in seen or (node is not None and not _positive(node)):
            raise ScopeUnknown("invalid binding")
        seen.add(inbound)
        if node is not None:
            expected.add(node)
    if scope.inbound_to_node != tuple(sorted(scope.inbound_to_node)):
        raise ScopeUnknown("noncanonical scope")
    if any(not _positive(n) for n in scope.nodes) or scope.nodes != tuple(sorted(expected)):
        raise ScopeUnknown("wrong node set")
    if scope.mode not in ("verified_local", "verified_remote", "verified_legacy_standalone"):
        raise ScopeUnknown("invalid mode")
    if bool(expected) != (scope.mode=="verified_remote"):
        raise ScopeUnknown("mode and coverage disagree")
    return scope

def resolve_scope(rows, target_inbound_ids, *, contract):
    """Frozen exact requested inbounds and immediate acknowledgement nodes.

    Only the official proven compatible options endpoint may interpret omitted
    nodeId as local. A legacy standalone contract must be established separately,
    never inferred from a failed lookup or absent metadata.
    """
    if type(contract) is not DiscoveryContract:
        raise ScopeUnknown("unverified discovery contract")
    selected=_ids(target_inbound_ids)
    if type(rows) is not list:
        raise ScopeUnknown("invalid discovery response")
    seen=set()
    mapped={}
    for row in rows:
        if type(row) is not dict or not _positive(row.get("id")):
            raise ScopeUnknown("malformed inbound identity")
        inbound=row["id"]
        if inbound in seen:
            raise ScopeUnknown("duplicate inbound identity")
        seen.add(inbound)
        node=row.get("nodeId")
        if node is not None and not _positive(node):
            raise ScopeUnknown("malformed node identity")
        if contract is DiscoveryContract.VERIFIED_LEGACY_STANDALONE and node is not None:
            raise ScopeUnknown("legacy standalone claim contradicted")
        if inbound in selected:
            mapped[inbound]=node
    if set(mapped)!=selected:
        raise ScopeUnknown("target inbound absent")
    nodes=tuple(sorted({node for node in mapped.values() if node is not None}))
    mode=("verified_legacy_standalone" if contract is DiscoveryContract.VERIFIED_LEGACY_STANDALONE
          else ("verified_remote" if nodes else "verified_local"))
    return _validated(NodeScope(mode,tuple(sorted(mapped.items())),nodes))

def validate_ack(scope, response):
    """Return exact positive immediate-node IDs or reject.

    This proves reported acknowledgement coverage only. It never substitutes
    for master effect readback or grants retry/financial authority.
    """
    scope=_validated(scope)
    if type(response) is not dict:
        raise ScopeUnknown("invalid acknowledgement")
    if "nodePending" in response and response["nodePending"] is not False:
        raise ScopeUnknown("pending or malformed aggregate flag")
    if "deletePendingReason" in response and response["deletePendingReason"] not in (None,""):
        raise ScopeUnknown("pending deletion")
    rows=response.get("nodeResults",[])
    if type(rows) is not list:
        raise ScopeUnknown("malformed node results")
    observed=set()
    for item in rows:
        if type(item) is not dict:
            raise ScopeUnknown("malformed node result")
        node=item.get("nodeId")
        if not _positive(node) or node in observed or item.get("status")!="applied":
            raise ScopeUnknown("missing, duplicate, malformed or non-applied ACK")
        observed.add(node)
    if tuple(sorted(observed))!=scope.nodes:
        raise ScopeUnknown("incomplete or foreign node acknowledgement")
    return scope.nodes
