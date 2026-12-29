"""Read all subtree obligations before a serialized structural change."""
from financial_service import _edge_debt, _wallet_balance


def financial_state(conn, rep_id, *, first_identity=False):
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    cte = ("WITH RECURSIVE subtree(id) AS (SELECT id FROM representatives WHERE id=? UNION "
           "SELECT r.id FROM representatives r JOIN subtree s ON r.parent_rep_id=s.id) ")
    def rows(sql):
        return conn.execute(cte+sql,(rep_id,)).fetchall()
    def count(table,sql):
        return int(rows(sql)[0][0]) if table in tables else 0
    owners = "SELECT 'rep:'||id FROM subtree"
    telegrams = "SELECT r.telegram_id FROM representatives r JOIN subtree s ON s.id=r.id"
    edges = rows("SELECT e.id,e.debt_toman FROM rep_edges e JOIN subtree s ON s.id=e.child_rep_id") if "rep_edges" in tables else []
    debt,exposure,discrepancies = 0,0,0
    ledger_columns = {r[1] for r in conn.execute("PRAGMA table_info(financial_ledger)")}
    authoritative = {"ledger_scope","edge_id","merchant_key","balance_after"} <= ledger_columns
    root_debts = {}
    for edge in edges:
        value = _edge_debt(conn,int(edge[0])) if authoritative else int(edge[1] or 0)
        debt += value
        exposure += abs(value)
        discrepancies += int(authoritative and value != int(edge[1] or 0))
        parent = conn.execute("SELECT parent_key,child_rep_id FROM rep_edges WHERE id=?",(edge[0],)).fetchone()
        if parent[0]=="root":
            root_debts[parent[1]]=root_debts.get(parent[1],0)+value
    rep_discrepancies = sum(int(int(r[1] or 0)!=root_debts.get(r[0],0)) for r in rows(
        "SELECT r.id,r.balance_toman FROM representatives r JOIN subtree s ON s.id=r.id"))
    # Do not infer ownership of an old posting from an edge's current parent.
    wallet_exposure = 0
    legacy_exposure = 0
    if authoritative:
        for row in rows("SELECT DISTINCT l.merchant_key,l.user_id FROM financial_ledger l "
                        f"WHERE l.merchant_key IN ({owners}) AND l.user_id IS NOT NULL AND l.edge_id IS NULL "
                        "AND l.ledger_scope IN ('wallet','legacy')"):
            wallet_exposure += abs(_wallet_balance(conn,row[0],int(row[1])))
        for row in rows("SELECT l.rep_id,SUM(CASE WHEN l.transaction_type='debit' THEN l.amount ELSE -l.amount END) "
                        "FROM financial_ledger l WHERE l.rep_id IN (SELECT id FROM subtree) "
                        "AND l.ledger_scope='legacy' AND l.edge_id IS NULL AND l.transaction_type IN ('debit','credit') "
                        "AND NOT EXISTS(SELECT 1 FROM financial_ledger a JOIN rep_edges e ON e.id=a.edge_id "
                        "WHERE e.child_rep_id=l.rep_id AND a.transaction_type='opening_anchor') GROUP BY l.rep_id"):
            legacy_exposure += abs(int(row[1] or 0))
    source_predicate = (
        "EXISTS (SELECT 1 FROM subtree s JOIN representatives r ON r.id=s.id WHERE "
        "h.source_key='rep:'||s.id OR h.source_key LIKE 'wallet:rep:'||s.id||':%' "
        "OR h.source_key='wallet:root:'||r.telegram_id)"
    )
    if "rep_edges" in tables:
        source_predicate += " OR h.source_key IN (SELECT 'edge:'||e.id FROM rep_edges e JOIN subtree s ON s.id=e.child_rep_id)"
    holds = count("financial_holds","SELECT COUNT(*) FROM financial_holds h WHERE h.state='active' AND ("+source_predicate+")")
    rewards = count("cashback_budget_holds","SELECT COUNT(*) FROM cashback_budget_holds h WHERE h.state='active' AND ("+source_predicate+")")
    order_scope = (f"o.merchant_key IN ({owners}) OR o.actor_tg_id IN ({telegrams}) "
                   "OR q.account_id IN (SELECT a.id FROM accounts a JOIN subtree s ON s.id=a.rep_id)")
    orders = count("payment_orders","SELECT COUNT(*) FROM payment_orders o JOIN quotes q ON q.quote_id=o.quote_id "
                   "WHERE o.status IN ('awaiting_payment','pending_review','accepted','exception') AND ("+order_scope+")") if "quotes" in tables else 0
    # Only the transaction inserting a new representative can request this.
    # Never discount an account/merchant obligation, even for the same actor.
    personal = ""
    if first_identity and {"operation_attempts", "action_confirmations"} <= tables:
        personal = """
        AND NOT (p.state='prepared' AND p.generation=0 AND p.lease_until IS NULL
          AND p.order_id IS NULL AND p.kind IN ('rotate_subscription_url','rotate_connection_credentials')
          AND NOT EXISTS (SELECT 1 FROM operation_attempts t WHERE t.operation_id=p.operation_id)
          AND EXISTS (SELECT 1 FROM accounts a JOIN action_confirmations c ON c.operation_id=p.operation_id
            WHERE a.id=p.account_id AND a.owner_tg_id=p.actor_tg_id AND a.deleted_at IS NULL
              AND a.panel_id=p.panel_id AND a.seller_key NOT IN (SELECT 'rep:'||id FROM subtree)
              AND c.actor_tg_id=p.actor_tg_id AND c.bot_id=p.bot_id AND c.action=p.kind
              AND c.consumed_at IS NOT NULL AND c.target_id=CAST(p.account_id AS TEXT)
              AND p.idempotency_key='rotation:'||c.nonce))
        """
    unknown = count("panel_operations","SELECT COUNT(*) FROM panel_operations p WHERE "
                    "p.state IN ('prepared','dispatching','needs_reconciliation') AND ("
                    f"(p.actor_tg_id IN ({telegrams}) {personal}) OR p.account_id IN "
                    "(SELECT a.id FROM accounts a JOIN subtree s ON s.id=a.rep_id) OR p.order_id IN "
                    "(SELECT o.order_id FROM payment_orders o JOIN quotes q ON q.quote_id=o.quote_id WHERE "+order_scope+"))") if "quotes" in tables else 0
    refunds = count("wallet_refund_holds","SELECT COUNT(*) FROM wallet_refund_holds WHERE state='active' AND ("
                    f"merchant_key IN ({owners}) OR user_tg_id IN ({telegrams}))")
    coupons = count("coupon_uses","SELECT COUNT(*) FROM coupon_uses c JOIN payment_orders o ON o.order_id=c.order_id "
                    f"WHERE c.state='held' AND o.merchant_key IN ({owners})")
    reservations = count("reserved_packages","SELECT COUNT(*) FROM reserved_packages WHERE rep_id IN (SELECT id FROM subtree) "
                          "AND status='pending'")
    intents = count("rep_action_intents","SELECT COUNT(*) FROM rep_action_intents WHERE rep_id IN (SELECT id FROM subtree) "
                    "AND status IN ('pending','reserved','processing','needs_reconciliation')")
    user_intents = count("user_action_intents","SELECT COUNT(*) FROM user_action_intents u WHERE "
                        "u.status IN ('pending','reserved','processing','needs_reconciliation') AND ("
                        f"u.user_id IN ({telegrams}) OR u.account_code IN "
                        "(SELECT a.account_code FROM accounts a JOIN subtree s ON s.id=a.rep_id))")
    renewals = count("rep_renewal_intents","SELECT COUNT(*) FROM rep_renewal_intents WHERE rep_id IN (SELECT id FROM subtree) "
                     "AND status IN ('processing','needs_reconciliation')")
    confirmations = count("account_renewal_confirmations","SELECT COUNT(*) FROM account_renewal_confirmations c WHERE "
                          "(c.status IN ('processing','needs_reconciliation') OR (c.status='pending' AND c.expires_at>CAST(strftime('%s','now') AS INTEGER))) "
                          "AND (c.rep_id IN (SELECT id FROM subtree) OR c.account_code IN "
                          "(SELECT a.account_code FROM accounts a JOIN subtree s ON s.id=a.rep_id))")
    pending_jobs = count("scheduled_jobs","SELECT COUNT(*) FROM scheduled_jobs j JOIN payment_orders o ON o.order_id="
                         "CASE WHEN json_valid(j.result_json) THEN json_extract(j.result_json,'$.order_id') ELSE NULL END "
                         "JOIN quotes q ON q.quote_id=o.quote_id WHERE j.kind IN ('finalize_promotions','financial_debt_claim') "
                         "AND j.state IN ('pending','running','operator_review') AND ("+order_scope+")") if "quotes" in tables else 0
    result = {"edge_debt_toman":debt,"edge_balance_exposure_toman":exposure,
              "projection_discrepancy_count":discrepancies,"wallet_balance_exposure_toman":wallet_exposure,
              "representative_projection_discrepancy_count":rep_discrepancies,
              "legacy_balance_exposure_toman":legacy_exposure,
              "active_hold_count":holds,"cashback_hold_count":rewards,"open_order_count":orders,
              "unknown_operation_count":unknown,"refund_hold_count":refunds,
              "coupon_hold_count":coupons,"legacy_reservation_count":reservations,"legacy_intent_count":intents,
              "legacy_user_intent_count":user_intents,"pending_financial_job_count":pending_jobs}
    result.update(legacy_renewal_count=renewals,legacy_confirmation_count=confirmations)
    result["requires_reconciliation"] = any(result.values())
    return result
