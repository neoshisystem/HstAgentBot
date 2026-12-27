"""Offline acceptance tests for legacy panel and financial bootstraps."""

from __future__ import annotations

import importlib.util
import shutil
import sqlite3
from pathlib import Path

import pytest

# Load Telegram entry-point modules against the real config before legacy fixtures swap it.
import admin_panel, panel_admin_ui, purchase_checkout, readiness_evidence, rep_bot, user_portal

from bootstrap_v52 import (
    BootstrapError,
    bootstrap_financial_edges,
    bootstrap_legacy_panel,
)
from migrations_runner import apply_migrations


_MIGRATIONS = (
    "001_policy",
    "002_panels",
    "003_accounts",
    "004_plans",
    "005_tree",
    "006_bots",
    "007_access",
    "008_orders",
    "009_finance",
)


def _load_helpers(root, monkeypatch, tmp_path):
    spec = importlib.util.spec_from_file_location(
        "_hstagentbot_v52_bootstrap_helpers",
        Path(__file__).with_name("v52_helpers.py"),
    )
    assert spec is not None and spec.loader is not None
    helpers = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helpers)
    database, sentinel = helpers.load_database_module(root, monkeypatch, tmp_path)
    return helpers, database, sentinel


def _apply_prefix(root, tmp_path, conn):
    source = root / "migrations"
    target = tmp_path / "bootstrap-migrations-001-009"
    target.mkdir(exist_ok=True)
    for name in _MIGRATIONS:
        shutil.copyfile(source / f"{name}.sql", target / f"{name}.sql")
    assert apply_migrations(conn, target, now=1794237000) == list(_MIGRATIONS)
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def _open_migrated_db(database, path):
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _insert_legacy_account(conn, account_id, rep_id, account_code, email, owner_tg_id):
    conn.execute(
        "INSERT INTO accounts(id,rep_id,account_code,email,customer_name,sub_id,"
        "enable,total_gb,expiry_time,owner_tg_id) "
        "VALUES(?,?,?,?,?,'V52_SYNTHETIC_SUB',1,10.0,0,?)",
        (
            account_id,
            rep_id,
            account_code,
            email,
            f"V52 owner {owner_tg_id}",
            owner_tg_id,
        ),
    )


def _insert_legacy_reservation(conn, account_code, email):
    conn.execute(
        "INSERT INTO reserved_packages("
        "rep_id,account_code,email,plan_code,plan_name,gb,days,on_first_connect,"
        "charge_amount,actor_id,actor_name,status"
        ") VALUES(202,?,?, 'V52-PLAN-A','V52 plan',5,30,0,700,101,'fixture','pending')",
        (account_code, email),
    )


def test_legacy_mapping_preserves_prices_and_owners(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[1]
    helpers, database, sentinel = _load_helpers(root, monkeypatch, tmp_path)

    with helpers.make_db(database, monkeypatch, tmp_path, filename="legacy-map.sqlite3") as db_path:
        helpers.seed_actor(database, actor_tg_id=101, rep_id=202, rep_tg_id=303, wallet_balance=777)
        with database.get_db() as seed:
            _insert_legacy_account(
                seed, 303, 202, "V52-LEGACY-A", "legacy-a@example.invalid", 101
            )
            _insert_legacy_account(
                seed, 304, 202, "V52-LEGACY-B", "legacy-b@example.invalid", 404
            )
            seed.execute(
                "INSERT INTO pricing_plans(plan_code,name,gb,days,rep_price,user_price,is_quick,sort_order) "
                "VALUES('V52-PLAN-A','Fixture Plan A',5,30,1200,1800,0,1)"
            )
            seed.execute(
                "INSERT INTO pricing_plans(plan_code,name,gb,days,rep_price,user_price,is_quick,sort_order) "
                "VALUES('V52-PLAN-B','Fixture Plan B',10,60,2400,3600,0,2)"
            )
            seed.execute(
                "UPDATE representatives SET balance_toman=9876 WHERE id=202"
            )
            _insert_legacy_reservation(
                seed, "V52-LEGACY-A", "legacy-a@example.invalid"
            )
            _insert_legacy_reservation(
                seed, "V52-LEGACY-B", "legacy-b@example.invalid"
            )

        conn = _open_migrated_db(database, db_path)
        try:
            _apply_prefix(root, tmp_path, conn)
            # A second panel exists before the one-time default-panel bootstrap.
            conn.execute(
                "INSERT INTO panels(id,panel_code,name,panel_type,is_default,lifecycle,created_at) "
                "VALUES(9002,'V52-SECOND','Second panel','3x-ui',0,'active',1794237000)"
            )
            before_accounts = [tuple(row) for row in conn.execute(
                "SELECT id,owner_tg_id FROM accounts ORDER BY id"
            ).fetchall()]
            before_prices = [tuple(row) for row in conn.execute(
                "SELECT plan_code,rep_price,user_price FROM pricing_plans "
                "WHERE plan_code LIKE 'V52-%' ORDER BY plan_code"
            ).fetchall()]
            before_rep_balance = conn.execute(
                "SELECT balance_toman FROM representatives WHERE id=202"
            ).fetchone()[0]
            before_wallet = conn.execute(
                "SELECT balance_toman FROM user_wallets WHERE user_id=101"
            ).fetchone()[0]

            result = bootstrap_legacy_panel(
                conn,
                {
                    "id": 9001,
                    "panel_code": "V52-LEGACY-DEFAULT",
                    "name": "Synthetic legacy default",
                    "panel_type": "3x-ui",
                },
                1794237001,
            )
            assert result == {"panel_id": 9001, "mapped_reservations": 2}
            assert [tuple(row) for row in conn.execute(
                "SELECT id,panel_id,seller_key,owner_tg_id FROM accounts ORDER BY id"
            ).fetchall()] == [
                (303, 9001, "rep:202", 101),
                (304, 9001, "rep:202", 404),
            ]
            assert [tuple(row) for row in conn.execute(
                "SELECT panel_id,next_value FROM panel_counters ORDER BY panel_id"
            ).fetchall()] == [(9001, 1)]
            assert [tuple(row) for row in conn.execute(
                "SELECT plan_code,panel_id,allowed FROM plan_panels ORDER BY plan_code"
            ).fetchall()] == [
                (str(row[0]), 9001, 1)
                for row in conn.execute(
                    "SELECT plan_code FROM pricing_plans ORDER BY plan_code"
                ).fetchall()
            ]
            assert {"V52-PLAN-A", "V52-PLAN-B"} == {
                row[0] for row in conn.execute(
                    "SELECT plan_code FROM plan_panels WHERE panel_id=9001"
                ).fetchall()
            } & {"V52-PLAN-A", "V52-PLAN-B"}
            assert [tuple(row) for row in conn.execute(
                "SELECT id,panel_id,account_id FROM reserved_packages ORDER BY id"
            ).fetchall()] == [(1, 9001, 303), (2, 9001, 304)]
            assert [tuple(row) for row in conn.execute(
                "SELECT id,is_default FROM panels ORDER BY id"
            ).fetchall()] == [(9001, 1), (9002, 0)]
            assert [tuple(row) for row in conn.execute(
                "SELECT plan_code,rep_price,user_price FROM pricing_plans "
                "WHERE plan_code LIKE 'V52-%' ORDER BY plan_code"
            ).fetchall()] == before_prices
            assert [tuple(row) for row in conn.execute(
                "SELECT id,owner_tg_id FROM accounts ORDER BY id"
            ).fetchall()] == before_accounts
            assert conn.execute(
                "SELECT balance_toman FROM representatives WHERE id=202"
            ).fetchone()[0] == before_rep_balance
            assert conn.execute(
                "SELECT balance_toman FROM user_wallets WHERE user_id=101"
            ).fetchone()[0] == before_wallet
            assert conn.execute(
                "SELECT COUNT(*) FROM plan_panels WHERE panel_id=9002"
            ).fetchone()[0] == 0
        finally:
            conn.close()

    # A code that points at one legacy account while its email points at another
    # is ambiguous. All panel/account/plan writes must roll back together.
    with helpers.make_db(database, monkeypatch, tmp_path, filename="legacy-ambiguous.sqlite3") as db_path:
        helpers.seed_actor(database, actor_tg_id=101, rep_id=202, rep_tg_id=303)
        with database.get_db() as seed:
            _insert_legacy_account(
                seed, 311, 202, "V52-COLLISION-CODE", "collision-a@example.invalid", 101
            )
            _insert_legacy_account(
                seed, 312, 202, "V52-OTHER-CODE", "collision-b@example.invalid", 404
            )
            _insert_legacy_reservation(
                seed, "V52-COLLISION-CODE", "collision-b@example.invalid"
            )
        conn = _open_migrated_db(database, db_path)
        try:
            _apply_prefix(root, tmp_path, conn)
            with pytest.raises(BootstrapError, match="ambiguous"):
                bootstrap_legacy_panel(
                    conn,
                    {
                        "id": 9011,
                        "panel_code": "V52-AMBIGUOUS-DEFAULT",
                        "name": "Ambiguous synthetic default",
                        "panel_type": "3x-ui",
                    },
                    1794237010,
                )
            assert conn.execute("SELECT COUNT(*) FROM panels").fetchone()[0] == 0
            assert conn.execute(
                "SELECT COUNT(*) FROM panel_counters"
            ).fetchone()[0] == 0
            assert conn.execute(
                "SELECT COUNT(*) FROM plan_panels"
            ).fetchone()[0] == 0
            assert conn.execute(
                "SELECT COUNT(*) FROM accounts WHERE panel_id IS NOT NULL"
            ).fetchone()[0] == 0
            assert conn.execute(
                "SELECT COUNT(*) FROM reserved_packages "
                "WHERE panel_id IS NOT NULL OR account_id IS NOT NULL"
            ).fetchone()[0] == 0
        finally:
            conn.close()


def test_opening_anchor_preserves_signed_debt(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[1]
    helpers, database, sentinel = _load_helpers(root, monkeypatch, tmp_path)

    with helpers.make_db(database, monkeypatch, tmp_path, filename="financial-anchors.sqlite3") as db_path:
        helpers.seed_actor(database, actor_tg_id=101, rep_id=202, rep_tg_id=303, wallet_balance=300)
        with database.get_db() as seed:
            seed.execute(
                "INSERT INTO representatives(id,rep_code,name,telegram_id,group_id,topic_id,"
                "scope_filter,balance_toman,is_active) "
                "VALUES(199,'root_admin_rep','Root identity',9090,0,0,'',0,1)"
            )
            seed.execute(
                "INSERT INTO representatives(id,rep_code,name,telegram_id,group_id,topic_id,"
                "scope_filter,balance_toman,is_active) "
                "VALUES(203,'V52-REP-203','Credit representative',404,0,0,'',-200,1)"
            )
            seed.execute(
                "UPDATE representatives SET balance_toman=900 WHERE id=202"
            )
            seed.execute(
                "INSERT INTO financial_ledger("
                "rep_id,user_id,account_code,email,plan_code,transaction_type,amount,"
                "balance_after,description,actor_id,actor_name"
                ") VALUES(202,NULL,'legacy','legacy@example.invalid','legacy-plan',"
                "'debit',5,900,'pre-cutoff immutable history',9090,'fixture')"
            )
        conn = _open_migrated_db(database, db_path)
        try:
            _apply_prefix(root, tmp_path, conn)
            conn.execute(
                "INSERT INTO merchant_wallets(merchant_key,user_tg_id,balance_toman) "
                "VALUES('rep:202',101,450)"
            )
            pre_reps = conn.execute(
                "SELECT id,balance_toman FROM representatives ORDER BY id"
            ).fetchall()
            pre_wallets = conn.execute(
                "SELECT user_id,balance_toman FROM user_wallets ORDER BY user_id"
            ).fetchall()
            pre_merchant_wallets = conn.execute(
                "SELECT merchant_key,user_tg_id,balance_toman FROM merchant_wallets"
            ).fetchall()
            old_history = conn.execute(
                "SELECT id,rep_id,transaction_type,amount,balance_after,description "
                "FROM financial_ledger"
            ).fetchall()

            result = bootstrap_financial_edges(conn, "S12-W03-B02", 1794237100)
            assert result == {
                "cutoff_id": "S12-W03-B02",
                "already_applied": False,
                "edge_count": 2,
                "anchor_count": 4,
            }
            assert [tuple(row) for row in conn.execute(
                "SELECT child_rep_id,parent_key,debt_toman FROM rep_edges ORDER BY child_rep_id"
            ).fetchall()] == [(202, "root", 900), (203, "root", -200)]
            assert conn.execute(
                "SELECT COUNT(*) FROM rep_edges WHERE child_rep_id=199"
            ).fetchone()[0] == 0
            anchors = conn.execute(
                "SELECT rep_id,user_id,amount,balance_after,merchant_key,ledger_scope,edge_id "
                "FROM financial_ledger WHERE transaction_type='opening_anchor' "
                "ORDER BY ledger_scope,rep_id,user_id"
            ).fetchall()
            assert len(anchors) == 4
            assert {(r["rep_id"], r["user_id"], r["amount"], r["balance_after"], r["merchant_key"], r["ledger_scope"]) for r in anchors} == {
                (202, None, 900, 900, "root", "edge"),
                (203, None, 200, -200, "root", "edge"),
                (None, 101, 300, 300, "root", "wallet"),
                (202, 101, 450, 450, "rep:202", "wallet"),
            }
            assert all(
                row["edge_id"] is not None
                for row in anchors if row["ledger_scope"] == "edge"
            )
            assert all(
                row["edge_id"] is None
                for row in anchors if row["ledger_scope"] == "wallet"
            )
            assert conn.execute(
                "SELECT id,rep_id,transaction_type,amount,balance_after,description "
                "FROM financial_ledger WHERE transaction_type='debit'"
            ).fetchall() == old_history
            assert conn.execute(
                "SELECT id,balance_toman FROM representatives ORDER BY id"
            ).fetchall() == pre_reps
            assert conn.execute(
                "SELECT user_id,balance_toman FROM user_wallets ORDER BY user_id"
            ).fetchall() == pre_wallets
            assert conn.execute(
                "SELECT merchant_key,user_tg_id,balance_toman FROM merchant_wallets"
            ).fetchall() == pre_merchant_wallets

            ledger_count = conn.execute(
                "SELECT COUNT(*) FROM financial_ledger"
            ).fetchone()[0]
            edge_count = conn.execute("SELECT COUNT(*) FROM rep_edges").fetchone()[0]
            replay = bootstrap_financial_edges(conn, "S12-W03-B02", 1794237200)
            assert replay["already_applied"] is True
            assert replay["anchor_count"] == 4
            assert conn.execute(
                "SELECT COUNT(*) FROM financial_ledger"
            ).fetchone()[0] == ledger_count
            assert conn.execute(
                "SELECT COUNT(*) FROM rep_edges"
            ).fetchone()[0] == edge_count
            assert conn.execute(
                "SELECT id,balance_toman FROM representatives ORDER BY id"
            ).fetchall() == pre_reps
            assert conn.execute(
                "SELECT user_id,balance_toman FROM user_wallets ORDER BY user_id"
            ).fetchall() == pre_wallets
            assert conn.execute(
                "SELECT merchant_key,user_tg_id,balance_toman FROM merchant_wallets"
            ).fetchall() == pre_merchant_wallets
        finally:
            conn.close()


@pytest.fixture
def legacy_install_db(tmp_path, monkeypatch):
    import base64
    import sys
    root = Path(__file__).resolve().parents[1]
    helpers, db, _ = _load_helpers(root, monkeypatch, tmp_path)
    monkeypatch.setitem(sys.modules, "database", db)
    monkeypatch.setattr(db, "ADMIN_TELEGRAM_ID", 9090)
    import identity_service
    monkeypatch.setattr(sys.modules["config"], "ADMIN_TELEGRAM_ID", 9090)
    monkeypatch.setattr(identity_service, "config", sys.modules["config"])
    monkeypatch.setenv("BACKUP_ENCRYPTION_KEY", base64.urlsafe_b64encode(bytes(range(32))).decode())
    with helpers.make_db(db, monkeypatch, tmp_path):
        yield db


@pytest.fixture
def install_db(legacy_install_db, monkeypatch):
    monkeypatch.setenv("V52_MIGRATIONS_ENABLED", "1")
    legacy_install_db.init_db()
    return legacy_install_db


def _install(db, **kwargs):
    return db.bootstrap_v52_installation(bot_id=77, username="fixture", token="fixture", **kwargs)


def test_installation_rejects_uncut_legacy_data(install_db):
    with install_db.get_db() as conn:
        conn.execute("INSERT INTO user_wallets(user_id,balance_toman) VALUES(101,100000)")
    with pytest.raises(BootstrapError, match="offline"):
        _install(install_db)
    with install_db.get_db() as conn:
        assert not conn.execute("SELECT 1 FROM system_settings WHERE key='v52_ui_enabled' AND value='1'").fetchone()


def test_offline_cutover_retry_and_reconciliation(install_db):
    from financial_service import available_balance
    from report_service import reconcile_balances
    db = install_db
    with db.get_db() as conn:
        conn.execute("INSERT INTO user_wallets(user_id,balance_toman) VALUES(101,100000),(102,30000)")
        conn.execute("""CREATE TRIGGER fail_second BEFORE INSERT ON financial_ledger
            WHEN NEW.transaction_type='opening_anchor' AND NEW.user_id=102
            BEGIN SELECT RAISE(ABORT,'injected opening failure'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="injected opening failure"):
        _install(db, offline_cutover=True)
    with db.get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM financial_ledger").fetchone()[0] == 0
        assert not conn.execute("SELECT 1 FROM system_settings WHERE key='v52.bootstrap.financial_cutoff'").fetchone()
        assert not conn.execute("SELECT 1 FROM system_settings WHERE key='v52_ui_enabled' AND value='1'").fetchone()
        conn.execute("DROP TRIGGER fail_second")
    _install(db, offline_cutover=True)
    with db.get_db() as conn:
        anchors = list(map(tuple, conn.execute("SELECT id,business_key FROM financial_ledger ORDER BY id")))
        assert available_balance(conn, "wallet:root:101") == 100000
        assert reconcile_balances(conn=conn)["state"] == "matched"
    _install(db)
    with db.get_db() as conn:
        assert anchors == list(map(tuple, conn.execute("SELECT id,business_key FROM financial_ledger ORDER BY id")))
        conn.execute("UPDATE user_wallets SET balance_toman=99999 WHERE user_id=101")
    with pytest.raises(BootstrapError, match="reconciliation"):
        _install(db)


def test_gate_rejects_unresolved_legacy_receipt_and_preserves_it(install_db):
    db = install_db
    with db.get_db() as conn:
        conn.execute("INSERT INTO payment_receipts(tracking_code,user_id,role,amount_toman) "
                     "VALUES('old',101,'end_user',5000)")
    with pytest.raises(BootstrapError, match="unresolved payment_receipts"):
        _install(db, offline_cutover=True)
    with db.get_db() as conn:
        assert tuple(conn.execute("SELECT status,amount_toman FROM payment_receipts").fetchone()) == ("pending", 5000)
        assert conn.execute("SELECT count(*) FROM financial_ledger").fetchone()[0] == 0
        conn.execute("UPDATE payment_receipts SET status='rejected' WHERE tracking_code='old'")
    _install(db, offline_cutover=True)


def test_fresh_cutover_restart_and_corrupt_marker(install_db):
    from bootstrap_v52 import require_financial_activation
    db = install_db
    with pytest.raises(ValueError, match="readiness blocked"):
        db.set_setting("v52_ui_enabled", "1")
    _install(db)
    db.init_db()  # Install-time seed may add a native child under root.
    _install(db)
    with db.get_db() as conn:
        require_financial_activation(conn)
        conn.execute("UPDATE system_settings SET value='[]' WHERE key='v52.bootstrap.financial_cutoff'")
    with db.get_db() as conn, pytest.raises(BootstrapError, match="invalid financial cutoff"):
        require_financial_activation(conn)


def test_upgrade_preserves_an_existing_empty_native_child_edge(install_db):
    from bootstrap_v52 import require_financial_activation
    db = install_db
    with db.get_db() as conn:
        conn.execute("INSERT INTO representatives(rep_code,name,telegram_id,scope_filter) "
                     "VALUES('root_admin_rep','root',9090,'')")
        conn.execute("INSERT INTO representatives(id,rep_code,name,scope_filter) VALUES(202,'parent','parent','')")
        conn.execute("INSERT INTO representatives(id,rep_code,name,scope_filter,parent_rep_id) "
                     "VALUES(203,'child','child','',202)")
        conn.execute("INSERT INTO rep_edges(parent_key,child_rep_id,billing_mode,started_at) "
                     "VALUES('rep:202',203,'credit',100)")
    with db.get_db() as conn:
        child_edge = conn.execute("SELECT id,parent_key FROM rep_edges WHERE parent_key<>'root'").fetchone()
        assert child_edge is not None
    _install(db, offline_cutover=True)
    with db.get_db() as conn:
        require_financial_activation(conn)
        anchor = conn.execute("SELECT merchant_key,balance_after FROM financial_ledger "
                              "WHERE edge_id=? AND transaction_type='opening_anchor'", (child_edge[0],)).fetchone()
        assert tuple(anchor) == (child_edge[1], 0)


def test_missing_opening_blocks_restart_without_reanchoring(install_db):
    db = install_db
    _install(db)
    with db.get_db() as conn:
        conn.execute("UPDATE system_settings SET value=json_set(value,'$.anchor_count',7) "
                     "WHERE key='v52.bootstrap.financial_cutoff'")
        before = conn.execute("SELECT COUNT(*) FROM financial_ledger").fetchone()[0]
    with pytest.raises(BootstrapError, match="counts do not match"):
        _install(db, offline_cutover=True)
    with db.get_db() as conn:
        assert conn.execute("SELECT count(*) FROM financial_ledger").fetchone()[0] == before


def test_upgrade_from_legacy_file_uses_signed_cache_and_skips_old_history(legacy_install_db, monkeypatch):
    from financial_service import available_balance
    from report_service import reconcile_balances
    db = legacy_install_db
    with db.get_db() as conn:
        conn.execute("INSERT INTO representatives(id,rep_code,name,scope_filter) VALUES(202,'seller','seller','')")
        conn.execute("INSERT INTO user_wallets(user_id,balance_toman) VALUES(101,100000)")
        conn.execute("UPDATE representatives SET balance_toman=-40000 WHERE id=202")
        conn.execute("INSERT INTO financial_ledger(user_id,transaction_type,amount,balance_after,"
                     "description,actor_id) VALUES(101,'credit',100000,100000,'legacy',9090)")
        assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name='schema_migrations'").fetchone()
    monkeypatch.setenv("V52_MIGRATIONS_ENABLED", "1")
    db.init_db()
    with pytest.raises(BootstrapError, match="offline"):
        _install(db)
    _install(db, offline_cutover=True)
    with db.get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0] == 18
        assert available_balance(conn, "wallet:root:101") == 100000
        assert conn.execute("SELECT debt_toman FROM rep_edges WHERE child_rep_id=202").fetchone()[0] == -40000
        assert conn.execute("SELECT COUNT(*) FROM financial_ledger WHERE ledger_scope='legacy'").fetchone()[0] == 1
        assert reconcile_balances(conn=conn)["state"] == "matched"


def test_unmarked_live_posting_cannot_be_turned_into_an_opening(install_db):
    db = install_db
    with db.get_db() as conn:
        conn.execute("INSERT INTO financial_ledger(user_id,transaction_type,amount,balance_after,description,"
                     "actor_id,merchant_key,ledger_scope) VALUES(101,'credit',100,100,'v52',101,'root','wallet')")
    with pytest.raises(BootstrapError, match="unmarked v5.2"):
        _install(db, offline_cutover=True)
    with db.get_db() as conn:
        assert [tuple(row) for row in conn.execute("SELECT transaction_type,amount FROM financial_ledger")] == [("credit", 100)]


@pytest.mark.parametrize("ambiguous", [False, True])
def test_installation_binds_legacy_reservations_atomically(legacy_install_db, monkeypatch, ambiguous):
    db = legacy_install_db
    with db.get_db() as conn:
        conn.execute("INSERT INTO representatives(id,rep_code,name,scope_filter) VALUES(202,'seller','seller','')")
        _insert_legacy_account(conn, 303, 202, "first", "first@example.invalid", 101)
        _insert_legacy_account(conn, 304, 202, "second", "second@example.invalid", 102)
        _insert_legacy_reservation(conn, "first", "first@example.invalid")
        _insert_legacy_reservation(conn, "second", "first@example.invalid" if ambiguous else "second@example.invalid")
    monkeypatch.setenv("V52_MIGRATIONS_ENABLED", "1")
    db.init_db()
    if ambiguous:
        with pytest.raises(BootstrapError, match="ambiguous"):
            _install(db, offline_cutover=True)
        with db.get_db() as conn:
            assert conn.execute("SELECT COUNT(*) FROM panels").fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM accounts WHERE panel_id IS NOT NULL").fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM reserved_packages WHERE account_id IS NOT NULL").fetchone()[0] == 0
        return

    first = _install(db, offline_cutover=True)
    panel = first["default_panel_id"]
    assert _install(db, offline_cutover=True)["default_panel_id"] == panel
    with db.get_db() as conn:
        assert [tuple(r) for r in conn.execute(
            "SELECT id,owner_tg_id,panel_id,seller_key FROM accounts ORDER BY id"
        )] == [(303, 101, panel, "rep:202"), (304, 102, panel, "rep:202")]
        assert [tuple(r) for r in conn.execute(
            "SELECT account_id,panel_id,status FROM reserved_packages ORDER BY id"
        )] == [(303, panel, "pending"), (304, panel, "pending")]
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_unresolved_reservation_activation_lock_blocks_cutover(install_db):
    with install_db.get_db() as conn:
        conn.execute("INSERT INTO operation_locks(lock_key,token,expires_at) "
                     "VALUES('reservation-activation:10','fixture',1)")
    with pytest.raises(BootstrapError, match="operation_locks"):
        _install(install_db, offline_cutover=True)


def test_restart_preserves_operator_tariffs_and_offer_rules(install_db):
    db = install_db
    # This is an existing operator-managed default, not an implicit new-install panel.
    with db.get_db() as conn:
        conn.execute("INSERT INTO panels(panel_code,name,panel_type,lifecycle,is_default,created_at) "
                     "VALUES('existing','Existing','3x-ui','maintenance',1,1)")
    panel = _install(db)["default_panel_id"]
    with db.get_db() as conn:
        conn.execute("UPDATE pricing_plans SET name='edited',gb=31,days=19,is_quick=0,sort_order=88 "
                     "WHERE plan_code='20gb_30d'")
        conn.execute("UPDATE plan_panels SET allowed=0 WHERE plan_code='20gb_30d' AND panel_id=?", (panel,))
        conn.execute("DELETE FROM plan_panels WHERE plan_code='30gb_30d'")
        conn.execute("DELETE FROM plan_panels WHERE plan_code='10gb_30d'")
        conn.execute("DELETE FROM pricing_plans WHERE plan_code='10gb_30d'")
    db.init_db()
    _install(db)
    with db.get_db() as conn:
        plan = conn.execute("SELECT name,gb,days,is_quick,sort_order FROM pricing_plans "
                            "WHERE plan_code='20gb_30d'").fetchone()
        assert tuple(plan) == ("edited", 31, 19, 0, 88)
        assert conn.execute("SELECT allowed FROM plan_panels WHERE plan_code='20gb_30d' AND panel_id=?",
                            (panel,)).fetchone()[0] == 0
        assert conn.execute("SELECT 1 FROM plan_panels WHERE plan_code='30gb_30d'").fetchone() is None
        assert conn.execute("SELECT 1 FROM pricing_plans WHERE plan_code='10gb_30d'").fetchone() is None


def test_startup_sample_data_requires_explicit_staging_opt_in(install_db, monkeypatch):
    db = install_db
    monkeypatch.delenv("HSTAGENTBOT_SEED_STAGING_SAMPLES", raising=False)
    _install(db)
    db.init_db()
    with db.get_db() as conn:
        for table in ("digital_products", "digital_inventory", "coupons"):
            assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
        assert conn.execute("SELECT 1 FROM representatives WHERE rep_code=?",
                            (db.SAMPLE_SUB_REP_CODE,)).fetchone() is None
    monkeypatch.setenv("HSTAGENTBOT_SEED_STAGING_SAMPLES", "1")
    db.init_db()
    with db.get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM digital_products").fetchone()[0] > 0
        assert conn.execute("SELECT COUNT(*) FROM coupons").fetchone()[0] == 1


@pytest.mark.parametrize("installed_metadata", [False, True])
def test_runtime_uses_evidence_for_selected_feature_and_preserves_admin_disable(
    install_db, monkeypatch, tmp_path, installed_metadata
):
    import hashlib
    import json

    commit = "a" * 40
    tests = '<testsuite>' + ''.join(
        f'<testcase classname="test_v52_support" name="test_case_{n}"/>' for n in range(502)
    ) + '</testsuite>'
    report = tmp_path / "suite.xml"
    report.write_text(tests)
    entry = {"file": report.name, "sha256": hashlib.sha256(report.read_bytes()).hexdigest()}
    manifest = tmp_path / "evidence.json"
    manifest.write_text(json.dumps({
        "commit": commit, "evidence": {"EV-01:suite": entry}, "contracts": {"support_contract": entry},
    }))
    monkeypatch.setenv("V52_READINESS_MANIFEST", str(manifest))
    monkeypatch.setenv("BUILD_COMMIT", commit)
    monkeypatch.setenv("V52_UI_ENABLED", "1")
    db = install_db
    monkeypatch.setattr(db, "__file__", str(tmp_path / "database.py"))
    build_file = tmp_path / ".build_info"
    if installed_metadata:
        build_file.write_text(commit, encoding="ascii")
        monkeypatch.setenv("BUILD_COMMIT", "b" * 40)
    _install(db)
    assert db.get_setting("v52_ui_enabled") == "0"
    assert not db.v52_feature_available("support")

    db.set_setting("v52_ui_enabled", "1")
    assert db.v52_feature_available("support")
    assert not db.v52_feature_available("digital")
    db.set_setting("v52_ui_enabled", "0")
    _install(db)
    assert not db.v52_feature_available("support")
    if installed_metadata:
        build_file.write_text("b" * 40, encoding="ascii")
        monkeypatch.setenv("BUILD_COMMIT", commit)
    else:
        monkeypatch.setenv("BUILD_COMMIT", "b" * 40)
    with pytest.raises(ValueError, match="readiness blocked"):
        db.set_setting("v52_ui_enabled", "1")


def test_fresh_installation_without_panel_does_not_publish_offers(install_db):
    from bootstrap_v52 import require_financial_activation
    db = install_db
    first = _install(db)
    assert first["default_panel_id"] is None
    with db.get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM panels").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM plan_panels").fetchone()[0] == 0
        require_financial_activation(conn)
        conn.execute("INSERT INTO panels(panel_code,name,panel_type,lifecycle,is_default,created_at) "
                     "VALUES('later','Later','3x-ui','maintenance',0,1)")
    assert _install(db)["default_panel_id"] is None
    with db.get_db() as conn:
        require_financial_activation(conn)
        assert tuple(conn.execute("SELECT COUNT(*),SUM(is_default) FROM panels").fetchone()) == (1,0)
        assert conn.execute("SELECT COUNT(*) FROM plan_panels").fetchone()[0] == 0


def test_installation_existing_nondefault_without_legacy_is_valid(install_db):
    db = install_db
    with db.get_db() as conn:
        conn.execute("INSERT INTO panels(panel_code,name,panel_type,lifecycle,is_default,created_at) "
                     "VALUES('existing','Existing','3x-ui','maintenance',0,1)")
    assert _install(db)["default_panel_id"] is None
    with db.get_db() as conn:
        assert tuple(conn.execute("SELECT COUNT(*),SUM(is_default) FROM panels").fetchone()) == (1,0)
        assert conn.execute("SELECT COUNT(*) FROM plan_panels").fetchone()[0] == 0


def test_panel_setup_and_service_visibility_without_default(install_db, monkeypatch):
    """The setup gate requires real contract evidence, not an already registered panel."""
    from types import SimpleNamespace
    import sys
    import admin_panel, panel_admin_ui, purchase_checkout, readiness_evidence, rep_bot, user_portal

    db = install_db
    _install(db)
    for module in (admin_panel, purchase_checkout, rep_bot, user_portal):
        monkeypatch.setattr(module, "database", db)
    monkeypatch.setattr(panel_admin_ui, "config", sys.modules["config"])
    # Unit-style fixture only. No manifest file/real Telegram or panel access.
    evidence = {
        "EV-01:suite": {"sha256": "a" * 64, "verified": True},
        "EV-05:bot_identity": {"sha256": "b" * 64, "verified": True,
                               "observations": {"bot_id": 77}},
    }
    contracts = dict.fromkeys(("finance_acceptance", "multipanel_contract",
                               "digital_contract", "support_contract",
                               "forums_contract", "multibot_contract"), True)
    monkeypatch.setattr(readiness_evidence, "load_readiness_evidence",
                        lambda *a, **k: {"evidence": evidence, "contracts": contracts, "errors": {}})
    with db.get_db() as conn:
        conn.execute("UPDATE system_settings SET value='1' WHERE key='v52_ui_enabled'")
        assert conn.execute("SELECT COUNT(*) FROM panels").fetchone()[0] == 0

    def buttons(markup):
        return {b.callback_data: b.text for row in markup.inline_keyboard for b in row}

    state = SimpleNamespace(bot_data={"enforce_v52_readiness": True}, user_data={})
    assert db.v52_feature_available("multipanel")
    assert "v52:panels" in buttons(admin_panel.build_admin_main_keyboard())
    assert not rep_bot._v52_route_is_blocked(state, "v52:panelnew")
    rootctx = {"actor_tg_id": 9090, "chat_id": 9090, "chat_type": "private", "is_root": True}
    with db.get_db() as conn:
        panel_admin_ui.require_admin_read(conn, rootctx)
        with pytest.raises(PermissionError):
            panel_admin_ui.require_admin_read(conn, {"actor_tg_id": 101, "chat_id": 101, "chat_type": "private"})
    assert "3X-UI" in str(panel_admin_ui.begin_add_panel(rootctx).reply_markup)
    db.ensure_bot_user(101, "fixture", "Fixture", role="end_user")
    assert purchase_checkout.catalogue({"actor_tg_id": 101, "bot_id": 77}) == ([], [])
    menu = buttons(user_portal.build_user_portal_keyboard())
    assert "v52:shop" not in menu
    assert "غیرفعال" in menu["v52:featurehelp:service"]
    assert "user:goods_hub" in menu
    with db.get_db() as conn:
        conn.execute("INSERT INTO panels(panel_code,name,panel_type,lifecycle,is_default,raw_url,auth_cipher,host,created_at) "
                     "VALUES('fixture','Fixture','3x-ui','active',0,'https://panel.example.invalid','synthetic','panel.example.invalid',1)")
    assert "غیرفعال" not in buttons(user_portal.build_user_portal_keyboard())["v52:service"]
    contracts["finance_acceptance"] = False
    menu = buttons(user_portal.build_user_portal_keyboard())
    assert "v52:shop" not in menu
    assert "غیرفعال" in menu["v52:featurehelp:service"]
    assert rep_bot._v52_route_is_blocked(state, "corefinance")
    contracts["multipanel_contract"] = False
    assert rep_bot._v52_route_is_blocked(state, "v52:panelnew")
    menu = buttons(admin_panel.build_admin_main_keyboard())
    assert "v52:panels" not in menu
    assert "غیرفعال" in menu["v52:featurehelp:panels"]
