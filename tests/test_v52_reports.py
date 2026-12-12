"""W15.4 acceptance: one gross order, separate edge cost and read-only reconcile."""
from __future__ import annotations

from contextlib import closing
import sqlite3

from report_service import nightly_metrics, reconcile_balances


def test_no_double_count_cascade():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE payment_orders(
            order_id TEXT PRIMARY KEY,quote_id TEXT NOT NULL,merchant_key TEXT NOT NULL,
            purpose TEXT NOT NULL,status TEXT NOT NULL,amount_toman INTEGER NOT NULL,
            created_at INTEGER NOT NULL
        );
        CREATE TABLE quotes(quote_id TEXT PRIMARY KEY,panel_id INTEGER,account_id INTEGER);
        CREATE TABLE accounts(id INTEGER PRIMARY KEY,panel_id INTEGER);
        CREATE TABLE refund_requests(
            refund_id TEXT PRIMARY KEY,order_id TEXT,merchant_key TEXT NOT NULL,
            amount_toman INTEGER NOT NULL,state TEXT NOT NULL,settled_at INTEGER
        );
        CREATE TABLE representatives(id INTEGER PRIMARY KEY,balance_toman INTEGER);
        CREATE TABLE rep_edges(id INTEGER PRIMARY KEY,parent_key TEXT,child_rep_id INTEGER,
                               active INTEGER DEFAULT 1,debt_toman INTEGER DEFAULT 0);
        CREATE TABLE user_wallets(user_id INTEGER PRIMARY KEY,balance_toman INTEGER);
        CREATE TABLE merchant_wallets(merchant_key TEXT,user_tg_id INTEGER,balance_toman INTEGER);
        CREATE TABLE financial_ledger(
            id INTEGER PRIMARY KEY,rep_id INTEGER,edge_id INTEGER,order_id TEXT,
            transaction_type TEXT NOT NULL,amount INTEGER NOT NULL,balance_after INTEGER,
            ledger_scope TEXT,merchant_key TEXT,business_key TEXT,user_id INTEGER
        );
    """)
    try:
        conn.execute("INSERT INTO quotes VALUES('q-1',11,1)")
        conn.execute("INSERT INTO accounts VALUES(1,11)")
        conn.execute(
            "INSERT INTO payment_orders VALUES('o-1','q-1','root','vpn_buy','completed',1000,150)"
        )
        conn.execute(
            "INSERT INTO refund_requests VALUES('r-1','o-1','root',100,'settled',175)"
        )
        conn.executemany(
            "INSERT INTO representatives VALUES(?,?)", [(201,50),(202,25)]
        )
        conn.executemany(
            "INSERT INTO rep_edges(id,parent_key,child_rep_id) VALUES(?,?,?)", [(1,'rep:201',201),(2,'rep:202',202)]
        )
        # These edge rows are wholesale allocation records, not customer sales.
        conn.executemany(
            "INSERT INTO financial_ledger(id,rep_id,edge_id,order_id,transaction_type,"
            "amount,balance_after,ledger_scope,merchant_key) "
            "VALUES(?,NULL,?,'o-1','edge_cost',?,NULL,'rep_edge',?)",
            [(1,1,900,'rep:201'),(2,2,950,'rep:202')],
        )
        # An anchored suffix projects 20 + 10 - 5 = 25, while cache is deliberately 50.
        conn.executemany(
            "INSERT INTO financial_ledger(id,rep_id,edge_id,order_id,transaction_type,"
            "amount,balance_after,ledger_scope,merchant_key) "
            "VALUES(?,?,NULL,NULL,?,?,? ,?, 'root')",
            [
                (3,201,"opening_anchor",0,20,"opening_anchor"),
                (4,201,"debit",10,30,"rep_edge"),
                (5,201,"credit",5,25,"rep_edge"),
                (6,202,"opening_anchor",0,25,"opening_anchor"),
            ],
        )
        before_balances = [tuple(row) for row in conn.execute(
            "SELECT id,balance_toman FROM representatives ORDER BY id"
        )]
        before_ledger_count = conn.execute("SELECT COUNT(*) FROM financial_ledger").fetchone()[0]

        metrics = nightly_metrics(100,200,conn=conn)
        assert metrics["gross_sales_toman"] == 1000  # not 1000 + 900 + 950.
        assert metrics["refunds_toman"] == 100
        assert metrics["net_sales_toman"] == 900
        assert metrics["wholesale_cost_toman"] == 1850
        assert metrics["panel_metrics"][0]["panel_id"] == 11
        assert metrics["panel_metrics"][0]["gross_toman"] == 1000
        assert {row["representative_key"] for row in metrics["top_3_representatives"]} == {
            "rep:201", "rep:202"
        }

        reconciliation = reconcile_balances(conn=conn)
        rep201 = next(item for item in reconciliation["alerts"] if item["rep_id"] == 201)
        assert rep201["state"] == "discrepancy"
        assert rep201["projected_balance_toman"] == 25
        assert rep201["cached_balance_toman"] == 50
        assert reconciliation["mutated"] is False
        assert [tuple(row) for row in conn.execute(
            "SELECT id,balance_toman FROM representatives ORDER BY id"
        )] == before_balances
        assert conn.execute("SELECT COUNT(*) FROM financial_ledger").fetchone()[0] == before_ledger_count
    finally:
        conn.close()


def _scoped_accounts(path=":memory:"):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE representatives(id INTEGER PRIMARY KEY,balance_toman INTEGER,rep_code TEXT);
        CREATE TABLE rep_edges(id INTEGER PRIMARY KEY,parent_key TEXT,child_rep_id INTEGER,
                               active INTEGER,debt_toman INTEGER);
        CREATE TABLE user_wallets(user_id INTEGER PRIMARY KEY,balance_toman INTEGER);
        CREATE TABLE merchant_wallets(merchant_key TEXT,user_tg_id INTEGER,balance_toman INTEGER);
        CREATE TABLE financial_ledger(id INTEGER PRIMARY KEY,rep_id INTEGER,user_id INTEGER,
            merchant_key TEXT,edge_id INTEGER,ledger_scope TEXT,transaction_type TEXT,
            amount INTEGER,balance_after INTEGER);
        INSERT INTO representatives VALUES(1,50000,'seller'),(2,0,'child'),(3,0,'root_admin_rep');
        INSERT INTO rep_edges VALUES(7,'root',1,1,50000),(8,'rep:1',2,1,-300);
        INSERT INTO user_wallets VALUES(111,30000);
        INSERT INTO merchant_wallets VALUES('rep:1',111,90000),('rep:1',222,5);
        INSERT INTO financial_ledger VALUES
            (1,1,NULL,'root',7,'edge','debit',8000,8000),
            (2,1,NULL,'root',7,'edge','opening_anchor',40000,40000),
            (3,1,111,'rep:1',NULL,'wallet','opening_anchor',100000,100000),
            (4,1,NULL,'root',7,'edge','debit',10000,50000),
            (5,1,111,'rep:1',NULL,'wallet','debit',10000,90000),
            (6,1,222,'rep:1',NULL,'wallet','opening_anchor',5,5),
            (7,NULL,111,'root',NULL,'legacy','credit',30000,30000),
            (8,2,NULL,'rep:1',8,'edge','opening_anchor',300,-300),
            (9,1,111,'rep:1',NULL,'legacy','credit',8,8);
    """)
    return conn


def test_reconcile_isolates_each_cache_and_detects_offsetting_errors():
    with closing(_scoped_accounts()) as conn:
        report = reconcile_balances(conn=conn)
        assert report["state"] == "matched"
        assert report["projections"][0]["projected_balance_toman"] == 50_000
        conn.execute("UPDATE rep_edges SET debt_toman=49999 WHERE id=7")
        conn.execute("UPDATE representatives SET balance_toman=50001 WHERE id=1")
        conn.execute("UPDATE merchant_wallets SET balance_toman=90002 WHERE user_tg_id=111")
        conn.execute("UPDATE user_wallets SET balance_toman=29998 WHERE user_id=111")
        conn.execute("PRAGMA query_only=ON")
        report = reconcile_balances(conn=conn)
        assert {(a["cache"], a["source_key"], a["difference_toman"]) for a in report["alerts"]} == {
            ("representatives", "edge:7", 1), ("rep_edges", "edge:7", -1),
            ("merchant_wallets", "wallet:rep:1:111", 2), ("user_wallets", "wallet:root:111", -2),
        }
        assert report == reconcile_balances(conn=conn)
        assert conn.in_transaction
        conn.rollback()
        assert reconcile_balances(conn=conn)["state"] == "matched"


def test_reconcile_missing_cache_and_unknown_operation_stay_source_local():
    with closing(_scoped_accounts()) as conn:
        conn.execute("DELETE FROM merchant_wallets WHERE user_tg_id=222")
        conn.execute("INSERT INTO financial_ledger VALUES(10,1,111,'rep:1',NULL,'wallet','unexpected',1,0)")
        conn.execute("PRAGMA query_only=ON")
        alerts = {a["source_key"]: a for a in reconcile_balances(conn=conn)["alerts"]}
        assert set(alerts) == {"wallet:rep:1:111", "wallet:rep:1:222"}
        assert alerts["wallet:rep:1:111"]["unknown_types"] == ["unexpected"]
        assert alerts["wallet:rep:1:222"]["state"] == "cache_missing"
        assert alerts["wallet:rep:1:222"]["projected_balance_toman"] == 5


def test_reconcile_reads_one_snapshot_during_concurrent_posting(tmp_path):
    path = tmp_path / "ledger.sqlite"
    with closing(_scoped_accounts(path)) as reader, closing(sqlite3.connect(path)) as writer:
        reader.execute("PRAGMA journal_mode=WAL")
        committed = []

        def post_before_cache_read(sql):
            if "FROM rep_edges" in sql and not committed:
                with writer:
                    writer.execute("INSERT INTO financial_ledger VALUES(10,1,NULL,'root',7,'edge','debit',10,50010)")
                    writer.execute("UPDATE rep_edges SET debt_toman=50010 WHERE id=7")
                    writer.execute("UPDATE representatives SET balance_toman=50010 WHERE id=1")
                committed.append(True)

        reader.set_trace_callback(post_before_cache_read)
        first = reconcile_balances(conn=reader)
        reader.set_trace_callback(None)
        assert committed and first["state"] == "matched"
        assert first["projections"][0]["projected_balance_toman"] == 50000
        assert not reader.in_transaction
        second = reconcile_balances(conn=reader)
        assert second["state"] == "matched"
        assert second["projections"][0]["projected_balance_toman"] == 50010


def test_closed_edge_and_second_seller_keep_separate_balances():
    with closing(_scoped_accounts()) as conn:
        conn.executescript("""
            INSERT INTO rep_edges VALUES(9,'root',1,0,700);
            INSERT INTO financial_ledger VALUES(10,1,NULL,'root',9,'edge','opening_anchor',700,700);
            INSERT INTO merchant_wallets VALUES('rep:2',111,12);
            INSERT INTO financial_ledger VALUES(11,2,111,'rep:2',NULL,'wallet','credit',12,12);
        """)
        pristine = reconcile_balances(conn=conn)
        assert pristine["state"] == "matched"
        sources = {row["source_key"]: row for row in pristine["source_projections"]}
        assert sources["edge:9"]["projected_balance_toman"] == 700
        assert sources["wallet:rep:2:111"]["projected_balance_toman"] == 12
        conn.execute("UPDATE rep_edges SET debt_toman=0 WHERE id=9")
        alerts = reconcile_balances(conn=conn)["alerts"]
        assert [(a["source_key"], a["difference_toman"]) for a in alerts] == [("edge:9", -700)]
