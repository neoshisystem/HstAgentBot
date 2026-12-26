"""Isolated journal contract: no network or operational database."""
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from operation_node_scope import (
    Claim, ScopeError, make_scope, seal, begin_step, record_ack, node_receipts_complete,
)

CLAIM = Claim("test", 1, 200, "key", "token")
BINDING = "a" * 64
CLOCK = lambda: 101

def _scope(**values):
    params = dict(mode="verified_remote", inbounds=[[8,82],[7,71],[9,71]],
                  steps=["quota","expiry"], binding_digest=BINDING,
                  panel_revision=3, account_revision=4)
    params.update(values)
    return make_scope(**params)

def _response(ids=(71,82)):
    return {"nodeResults":[{"nodeId":i,"status":"applied"} for i in ids]}

class ScopeContract(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "synthetic.db"
        self.conn = sqlite3.connect(self.path)
        self.conn.row_factory = sqlite3.Row
        # The fields used here have the same names/types as migration 011.
        self.conn.executescript("""
        CREATE TABLE panels(id INTEGER PRIMARY KEY,revision INTEGER NOT NULL);
        CREATE TABLE accounts(id INTEGER PRIMARY KEY,revision INTEGER NOT NULL,panel_id INTEGER NOT NULL);
        CREATE TABLE panel_operations(
          operation_id TEXT PRIMARY KEY, account_id INTEGER,panel_id INTEGER NOT NULL,
          kind TEXT NOT NULL,expected_effect_json TEXT NOT NULL,state TEXT NOT NULL,
          lock_key TEXT NOT NULL,lock_token TEXT NOT NULL,generation INTEGER NOT NULL,
          lease_until INTEGER,evidence_json TEXT);
        INSERT INTO panels VALUES(1,3);
        INSERT INTO accounts VALUES(2,4,1);
        INSERT INTO panel_operations VALUES('test',2,1,'renewal',
          '{"other":"preserve","target":{"quota":3}}','dispatching','key','token',1,200,'{}');
        """)

    def tearDown(self):
        self.conn.close()
        self.temp.cleanup()

    def row(self):
        return self.conn.execute("SELECT * FROM panel_operations").fetchone()

    def state(self):
        return json.loads(self.row()["expected_effect_json"])

    def seal(self, **values):
        params = dict(scope=_scope(), panel_id=1, account_id=2, kind="renewal",
                      binding_digest=BINDING, baseline={"x":2}, clock=CLOCK)
        params.update(values)
        return seal(self.conn, CLAIM, **params)

    def start(self, step="quota", **values):
        params = dict(step=step, scope_digest=self.state()["node_scope"]["digest"],
                      binding_digest=BINDING, clock=CLOCK)
        params.update(values)
        begin_step(self.conn, CLAIM, **params)

    def ack(self, step="quota", **values):
        params = dict(step=step, scope_digest=self.state()["node_scope"]["digest"],
                      binding_digest=BINDING, response=_response(), clock=CLOCK)
        params.update(values)
        record_ack(self.conn, CLAIM, **params)

    def test_seal_visible_across_connections_and_no_terminal_mutation(self):
        token=self.seal()
        self.assertEqual(len(token),64)
        self.start()
        with sqlite3.connect(self.path) as other:
            observed=json.loads(other.execute("SELECT expected_effect_json FROM panel_operations").fetchone()[0])
        self.assertEqual(observed,self.state())
        self.assertEqual(observed["other"],"preserve")
        self.assertEqual(observed["baseline"],{"x":2})
        self.assertEqual(observed["target"],{"quota":3})
        self.assertEqual(observed["node_scope"]["scope"]["nodes"],[71,82])
        self.assertEqual(self.row()["state"],"dispatching")
        self.assertFalse(self.conn.in_transaction)

    def test_two_fenced_steps_complete_but_not_effect_or_settlement(self):
        self.seal()
        self.assertFalse(node_receipts_complete(self.row()))
        with self.assertRaises(ScopeError): self.ack()
        with self.assertRaises(ScopeError): self.start("expiry")
        self.start()
        with self.assertRaises(ScopeError): self.start()
        with self.assertRaises(ScopeError): self.start("expiry")
        self.ack(response=_response((82,71)))
        self.assertFalse(node_receipts_complete(self.row()))
        with self.assertRaises(ScopeError): self.ack()
        self.start("expiry"); self.ack("expiry")
        self.assertTrue(node_receipts_complete(self.row()))
        self.assertEqual(self.row()["state"],"dispatching")
        self.assertEqual(self.row()["evidence_json"],"{}")
        with self.assertRaises(ScopeError): self.start("expiry")

    def test_bad_ack_cannot_complete_or_replay(self):
        self.seal(); self.start()
        for reply in (
            {}, {"nodeResults":None}, _response(()), _response((71,)), _response((71,99)),
            _response((71,82,99)), _response((71,71,82)), _response((True,82)),
            _response(("71",82)), _response((0,82)),
            {"nodeResults":[{"nodeId":71,"status":"pending"},{"nodeId":82,"status":"applied"}]},
            {"nodeResults":[{"nodeId":71,"status":"failed"},{"nodeId":82,"status":"applied"}]},
            {**_response(),"nodePending":True}, {**_response(),"nodePending":0},
            {**_response(),"deletePendingReason":"pending"},
        ):
            with self.subTest(reply=reply):
                before=self.state()
                with self.assertRaises(ScopeError): self.ack(response=reply)
                self.assertEqual(self.state(),before)
                self.assertFalse(node_receipts_complete(self.row()))
                with self.assertRaises(ScopeError): self.start()

    def test_unknown_or_malformed_topology(self):
        for values in (
            {"mode":"unknown"}, {"inbounds":[]}, {"inbounds":[[7,True]]},
            {"inbounds":[[7,71],[7,82]]}, {"inbounds":[[7,None]]},
            {"mode":"verified_local"}, {"steps":["quota","quota"]}, {"steps":2},
            {"steps":[True]}, {"panel_revision":True}, {"account_revision":-1},
        ):
            with self.subTest(values=values),self.assertRaises(ScopeError): _scope(**values)

    def test_verified_local_only(self):
        self._local("verified_local")

    def test_verified_legacy_only(self):
        self._local("verified_legacy_standalone")

    def _local(self,mode):
        self.seal(scope=_scope(mode=mode,inbounds=[[7,None]],steps=["quota"]))
        self.start()
        with self.assertRaises(ScopeError): self.ack(response=_response((71,)))
        self.ack(response={})
        self.assertTrue(node_receipts_complete(self.row()))

    def test_stale_identity_revision_or_claim(self):
        self.seal(); self.start()
        before=self.state()
        for sql,restore in (
            ("UPDATE panels SET revision=4","UPDATE panels SET revision=3"),
            ("UPDATE accounts SET revision=5","UPDATE accounts SET revision=4"),
            ("UPDATE accounts SET panel_id=3","UPDATE accounts SET panel_id=1"),
            ("UPDATE panel_operations SET generation=2","UPDATE panel_operations SET generation=1"),
            ("UPDATE panel_operations SET lease_until=201","UPDATE panel_operations SET lease_until=200"),
            ("UPDATE panel_operations SET lock_token='other'","UPDATE panel_operations SET lock_token='token'"),
        ):
            with self.subTest(sql=sql):
                self.conn.execute(sql);self.conn.commit()
                with self.assertRaises(ScopeError): self.ack()
                self.assertEqual(self.state(),before)
                self.assertFalse(node_receipts_complete(self.row()))
                self.conn.execute(restore);self.conn.commit()

    def test_fresh_clock_after_lock_and_before_commit(self):
        calls=[]
        def clock():
            self.assertTrue(self.conn.in_transaction)
            calls.append(True)
            return 101 if len(calls)==1 else 200
        before=self.state()
        with self.assertRaises(ScopeError): self.seal(clock=clock)
        self.assertEqual(len(calls),2)
        self.assertEqual(self.state(),before)
        self.assertFalse(self.conn.in_transaction)

    def test_crash_and_expired_scope_unknown(self):
        self.seal();self.start()
        with sqlite3.connect(self.path) as other:
            other.row_factory=sqlite3.Row
            before=other.execute("SELECT expected_effect_json FROM panel_operations").fetchone()[0]
            # Synthetic simulation of the actual worker's expiry transition.
            other.execute("UPDATE panel_operations SET state='needs_reconciliation',lease_until=NULL,evidence_json='{\"outcome\":\"unknown\"}'")
            other.commit()
            self.assertEqual(other.execute("SELECT expected_effect_json FROM panel_operations").fetchone()[0],before)
            self.assertFalse(node_receipts_complete(other.execute("SELECT * FROM panel_operations").fetchone()))
        with self.assertRaises(ScopeError): self.ack()
        self.assertFalse(node_receipts_complete(self.row()))

    def test_nested_transaction_and_scope_replacement(self):
        self.conn.execute("BEGIN")
        with self.assertRaises(ScopeError): self.seal()
        self.assertTrue(self.conn.in_transaction)
        self.conn.rollback()
        self.seal()
        before=self.state()
        with self.assertRaises(ScopeError): self.seal()
        self.assertEqual(self.state(),before)

    def test_prior_baseline_preserved_and_bool_not_equal_int(self):
        self.conn.execute("UPDATE panel_operations SET expected_effect_json=?", (json.dumps({"baseline":{"x":True}}),));self.conn.commit()
        with self.assertRaises(ScopeError): self.seal(baseline={"x":1})
        self.assertEqual(self.state(),{"baseline":{"x":True}})

    def test_binding_and_digest_wrong(self):
        self.seal()
        with self.assertRaises(ScopeError): self.start(binding_digest="b"*64)
        with self.assertRaises(ScopeError): self.start(scope_digest="b"*64)
        self.start()
        with self.assertRaises(ScopeError): self.ack(binding_digest="b"*64)

    def test_duplicate_json_keys_fail_closed(self):
        self.conn.execute("UPDATE panel_operations SET expected_effect_json=?", ('{"other":1,"other":2}',));self.conn.commit()
        with self.assertRaises(ScopeError): self.seal()
        self.assertFalse(node_receipts_complete(self.row()))

    def test_tampered_receipt_and_absent_journal_never_complete(self):
        self.assertFalse(node_receipts_complete(self.row()))
        self.seal();self.start();self.ack();self.start("expiry");self.ack("expiry")
        state=self.state()
        state["node_scope"]["progress"][0]["nodes"]=[True,82]
        self.conn.execute("UPDATE panel_operations SET expected_effect_json=?", (json.dumps(state),));self.conn.commit()
        self.assertFalse(node_receipts_complete(self.row()))

if __name__=="__main__":
    unittest.main()
