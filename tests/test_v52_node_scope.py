import unittest
from panel_adapters.node_scope import DiscoveryContract, NodeScope, ScopeUnknown, resolve_scope, validate_ack

CURRENT=DiscoveryContract.VERIFIED_CURRENT_OPTIONS
LEGACY=DiscoveryContract.VERIFIED_LEGACY_STANDALONE
ROWS=[{"id":7,"nodeId":71},{"id":8,"nodeId":82},{"id":9,"nodeId":71},{"id":10}]
def ack(*ids):
    return {"nodeResults":[{"nodeId":i,"status":"applied"} for i in ids]}

class NodeScopeContract(unittest.TestCase):
    def test_exact_immediate_nodes_dedup_and_local(self):
        scope=resolve_scope(ROWS,[9,8,7,10],contract=CURRENT)
        self.assertEqual(scope.inbound_to_node,((7,71),(8,82),(9,71),(10,None)))
        self.assertEqual(scope.nodes,(71,82))
        self.assertEqual(validate_ack(scope,ack(82,71)),(71,82))

    def test_nested_guid_not_aliased(self):
        scope=resolve_scope([{"id":7,"nodeId":71,"originNodeGuid":"remote-other"}],[7],contract=CURRENT)
        self.assertEqual(scope.nodes,(71,))
        self.assertEqual(validate_ack(scope,ack(71)),(71,))

    def test_verified_local_nil_omission(self):
        scope=resolve_scope([{"id":7},{"id":8,"nodeId":None}],[7,8],contract=CURRENT)
        self.assertEqual(scope.mode,"verified_local")
        self.assertEqual(validate_ack(scope,{}),())
        self.assertEqual(validate_ack(scope,{"nodeResults":[],"nodePending":False}),())
        with self.assertRaises(ScopeUnknown): validate_ack(scope,ack(71))

    def test_explicit_legacy(self):
        scope=resolve_scope([{"id":7}],[7],contract=LEGACY)
        self.assertEqual(scope.mode,"verified_legacy_standalone")
        self.assertEqual(validate_ack(scope,{}),())
        with self.assertRaises(ScopeUnknown): resolve_scope(ROWS,[7],contract=LEGACY)

    def test_unknown_contract(self):
        for contract in (None,"verified_current_options",True,0):
            with self.subTest(contract=contract), self.assertRaises(ScopeUnknown):
                resolve_scope([{"id":7}],[7],contract=contract)

    def test_invalid_targets(self):
        for targets in ([],[7,7],[True],[0],[-1],["7"],[7,999],{7},None):
            with self.subTest(targets=targets),self.assertRaises(ScopeUnknown):
                resolve_scope(ROWS,targets,contract=CURRENT)

    def test_bad_discovery(self):
        for rows in (None,{},[None],[{"nodeId":71}],[{"id":True}],[{"id":0}],
                     [{"id":7,"nodeId":True}],[{"id":7,"nodeId":0}],
                     [{"id":7,"nodeId":-1}],[{"id":7,"nodeId":"71"}],
                     [{"id":7},{"id":7}],[{"id":7,"nodeId":71},{"id":7,"nodeId":82}]):
            with self.subTest(rows=rows),self.assertRaises(ScopeUnknown):
                resolve_scope(rows,[7],contract=CURRENT)

    def test_remote_ack_rejects_all_unproven(self):
        scope=resolve_scope(ROWS,[7,8],contract=CURRENT)
        for response in (None,[],{},ack(),ack(71),ack(71,99),ack(71,82,99),
                         ack(71,71,82),ack(True,82),ack("71",82),ack(0,82),
                         {"nodeResults":None},{"nodeResults":{}},
                         {"nodeResults":[{"nodeId":71,"status":"pending"},{"nodeId":82,"status":"applied"}]},
                         {"nodeResults":[{"nodeId":71,"status":"failed"},{"nodeId":82,"status":"applied"}]},
                         {"nodeResults":[{"nodeId":71},{"nodeId":82,"status":"applied"}]},
                         {"nodeResults":[{"nodeId":71,"status":"Applied"},{"nodeId":82,"status":"applied"}]},
                         {**ack(71,82),"nodePending":True},{**ack(71,82),"nodePending":0},
                         {**ack(71,82),"nodePending":None},{**ack(71,82),"deletePendingReason":"pending"},
                         {**ack(71,82),"deletePendingReason":False}):
            with self.subTest(response=response),self.assertRaises(ScopeUnknown):
                validate_ack(scope,response)

    def test_manual_malformed_scope_rejected(self):
        for scope in (None,NodeScope("unknown",((7,None),),()),NodeScope("verified_remote",((7,71),),(True,)),
                      NodeScope("verified_remote",((7,71),),(82,)),
                      NodeScope("verified_local",((7,71),),(71,)),
                      NodeScope("verified_local",((7,None),(7,None)),()),
                      NodeScope("verified_remote",((8,82),(7,71)),(71,82))):
            with self.subTest(scope=scope),self.assertRaises(ScopeUnknown):
                validate_ack(scope,{})

if __name__=="__main__": unittest.main()
