"""Strict, registered v5.2 callback/text/photo router and isolated draft FSM.

The router resolves callbacks only; business mutations remain inside the declared
service handlers. FSM identity includes bot, human actor and chat to prevent
cross-bot or cross-chat draft leakage.
"""
from __future__ import annotations
import config

from dataclasses import dataclass
import re
from typing import Any, Callable

from ui_v52 import render_error

MAX_CALLBACK_BYTES = 64
DEFAULT_TTL_SECONDS = 900
_ID = re.compile(r"^[1-9][0-9]{0,17}$")
_SLUG = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,47}$")
_NONCE = re.compile(r"^[A-Za-z0-9_-]{16,40}$")

#: Draft states that accept a plain text answer. The registry lives in one place
#: because ``DraftFSM.set`` and ``DraftFSM.consume`` must agree exactly: a state
#: accepted by one and not the other silently swallows the operator's answer.
TEXT_STATES: frozenset[str] = frozenset({
    "account_form",
    "goods_manual_secret", "support_ticket_body", "support_reply",
    "panel_connection_url", "panel_connection_token",
    "inventory_manual_batch", "inventory_digital_batch", "inventory_digital_replace", "inventory_digital_confirm",
    "addon_quantity", "root_adjustment",
    "ownership_transfer", "ownership_transfer_reason", "goods_product_draft",
    "goods_product_price", "goods_product_guide",
    "panel_connection_name",
    "ticket_status_new", "ticket_status_edit",
    "tier_new", "tier_edit",
    "domain_hostname",
    # S57: plan-category administration, the tier price matrix, coupons and the
    # admin-initiated refund destination.
    "plan_category_new", "plan_category_edit",
    "tier_plan_price", "refund_destination",
    "coupon_new", "coupon_edit", "checkout_coupon", "rep_lifecycle",
    "panel_advanced",
    # S60: the private-DM answer that carries a dedicated bot's token. Without it the
    # "send me the token" form was a dead end — the state was never settable, so the
    # operator's token fell through to the ordinary text handlers.
    "bot_register_token",
    # S62: the subscription-domain wizard step for panels.
    "panel_connection_suburl", "panel_connection_http_confirm",
    "additional_payment",
    "refund_review", "refund_reopen", "catalogue_search", "unknown_decision",
})

#: Draft states that also accept a photo attachment.
PHOTO_STATES: frozenset[str] = frozenset({"support_ticket_body", "support_reply"})


@dataclass(frozen=True)
class Route:
    name: str
    handler: str
    params: dict[str, Any]
    scope: str


@dataclass
class FSMEntry:
    bot_id: int
    telegram_id: int
    chat_id: int
    state: str
    parent_callback: str | None
    expires_at: int
    payload: dict[str, Any]


_CALLBACK_PATTERNS: tuple[tuple[re.Pattern[str], str, str, Callable[[re.Match[str]], dict[str, Any]]], ...] = (
    # The bridge handles this read-only route before action/readiness dispatch;
    # only the known affordance identifiers are registered. Actual actor and
    # per-key persona admission are rechecked by _v52_show_feature_help.
    (re.compile(r"^v52:featurehelp:(panels|bots|domains|cards|plans|shop|tickets|ticketsettings|abuse_admin|tiers|forums|coupons|profiles|catalog|abuse_user|service|issuance|salesorders|unavailable)$"), "show_feature_help", "actor", lambda m: {"key": m[1]}),
    (re.compile(r"^v52:ri:([a-f0-9]{32})$"), "radar_incident", "root DM", lambda m: {"tracking_id": m[1]}),
    (re.compile(r"^v52:rp:([a-f0-9]{32}):([1-9][0-9]{0,17})$"), "radar_customer_profile", "root DM", lambda m: {"tracking_id": m[1], "customer_id": int(m[2])}),
    (re.compile(r"^v52:home:(admin|rep|user)$"), "route_home", "persona", lambda m: {"persona": m[1]}),
    # Legacy placeholder emitted by older builds' navigation rows; kept registered so
    # messages already delivered to users keep navigating instead of erroring.
    (re.compile(r"^v52:back:(admin|rep|user)$"), "route_home", "persona", lambda m: {"persona": m[1]}),
    (re.compile(r"^v52:sub:([1-9][0-9]{0,17})$"), "open_account_profiles", "view_config", lambda m: {"account_id": int(m[1])}),
    (re.compile(r"^v52:profiles$"), "list_profiles", "actor", lambda m: {}),
    (re.compile(r"^v52:profile:([1-9][0-9]{0,17})(?::([1-9][0-9]{0,17}))?$"), "show_profile", "owner/root", lambda m: {"profile_id": int(m[1]), **({"candidate_account_id": int(m[2])} if m[2] else {})}),
    (re.compile(r"^v52:padd:([1-9][0-9]{0,17}):([1-9][0-9]{0,17})$"), "add_member", "owner/root", lambda m: {"profile_id": int(m[1]), "account_id": int(m[2])}),
    (re.compile(r"^v52:premove:([1-9][0-9]{0,17}):([1-9][0-9]{0,17})$"), "preview_remove", "owner/root", lambda m: {"profile_id": int(m[1]), "account_id": int(m[2])}),
    (re.compile(r"^v52:pnew:([0-9]{1,18})$"), "begin_create", "actor", lambda m: {"account_id": int(m[1])}),
    (re.compile(r"^v52:plink:([1-9][0-9]{0,17})(?::([1-9][0-9]{0,17}))?$"), "show_link", "owner/root", lambda m: {"profile_id": int(m[1]), **({"candidate_account_id": int(m[2])} if m[2] else {})}),
    (re.compile(r"^v52:pqr:([1-9][0-9]{0,17})(?::([1-9][0-9]{0,17}))?$"), "show_qr", "owner/root", lambda m: {"profile_id": int(m[1]), **({"candidate_account_id": int(m[2])} if m[2] else {})}),
    (re.compile(r"^v52:prot:([1-9][0-9]{0,17})$"), "preview_rotate", "owner/root", lambda m: {"profile_id": int(m[1])}),
    (re.compile(r"^v52:ppause:([1-9][0-9]{0,17}):(0|1)$"), "preview_enabled", "owner/root", lambda m: {"profile_id": int(m[1]), "enabled": m[2] == "1"}),
    (re.compile(r"^v52:pdel:([1-9][0-9]{0,17})$"), "preview_delete", "owner/root", lambda m: {"profile_id": int(m[1])}),
    (re.compile(r"^v52:pclear:([1-9][0-9]{0,17})$"), "preview_clear", "owner/root", lambda m: {"profile_id": int(m[1])}),
    (re.compile(r"^v52:prename:([1-9][0-9]{0,17})$"), "begin_rename", "owner/root", lambda m: {"profile_id": int(m[1])}),
    (re.compile(r"^v52:rotate:(sub|cred):([1-9][0-9]{0,17})$"), "preview_rotation", "manager/owner/seller/root", lambda m: {"rotation_type": m[1], "account_id": int(m[2])}),
    (re.compile(r"^v52:rotate:confirm:(sub|cred):([1-9][0-9]{0,17})$"), "confirm_rotation", "manager/owner/seller/root", lambda m: {"rotation_type": m[1], "account_id": int(m[2])}),
    (re.compile(r"^v52:traffic:([1-9][0-9]{0,17}):(pause|resume|suspend|lift)$"), "root_adjustment", "view_config", lambda m: {"account_id": int(m[1]), "mode": m[2]}),
    (re.compile(r"^v52:traffic:([1-9][0-9]{0,17}):(reset_usage|set_quota_bytes|unlimited_quota)$"), "root_adjustment", "root DM", lambda m: {"account_id": int(m[1]), "mode": m[2]}),
    (re.compile(r"^v52:expiry:([1-9][0-9]{0,17}):(set_expiry_utc|set_remaining_days|unlimited_time)$"), "root_adjustment", "root DM", lambda m: {"account_id": int(m[1]), "mode": m[2]}),
    (re.compile(r"^v52:traffic:([1-9][0-9]{0,17})$"), "begin_traffic", "root", lambda m: {"account_id": int(m[1])}),
    (re.compile(r"^v52:expiry:([1-9][0-9]{0,17})$"), "begin_expiry", "root", lambda m: {"account_id": int(m[1])}),
    (re.compile(r"^v52:grants:([1-9][0-9]{0,17})$"), "show_grants", "owner/seller/root", lambda m: {"account_id": int(m[1])}),
    (re.compile(r"^v52:gset:([1-9][0-9]{0,17}):(viewer|manager)$"), "begin_grant", "owner/seller/root", lambda m: {"account_id": int(m[1]), "level": m[2]}),
    (re.compile(r"^v52:grevoke:([1-9][0-9]{0,17}):([1-9][0-9]{0,17})$"), "preview_revoke", "owner/seller/root", lambda m: {"account_id": int(m[1]), "grantee_tg_id": int(m[2])}),
    (re.compile(r"^v52:bot:([1-9][0-9]{0,17})$"), "begin_register_bot", "root", lambda m: {"rep_id": int(m[1])}),
    (re.compile(r"^v52:domain:([1-9][0-9]{0,17})$"), "begin_register", "same rep/root", lambda m: {"rep_id": int(m[1])}),
    (re.compile(r"^v52:panel:([1-9][0-9]{0,17})$"), "show_panel", "root", lambda m: {"panel_id": int(m[1])}),
    (re.compile(r"^v52:panelconfig:([1-9][0-9]{0,17})$"), "begin_panel_config", "root", lambda m: {"panel_id": int(m[1])}),
    (re.compile(r"^v52:paneltest:([1-9][0-9]{0,17})$"), "test_panel_connection", "root", lambda m: {"panel_id": int(m[1])}),
    (re.compile(r"^v52:panelauto:([1-9][0-9]{0,17})$"), "auto_activate_panel", "root", lambda m: {"panel_id": int(m[1])}),
    # Admin navigation surfaces emitted by the merged menus and the panel/bot
    # wizards. Every one of them must resolve to a bridge handler, otherwise the
    # button dead-ends in the "W18 bridge" error page.
    (re.compile(r"^v52:panels$"), "list_panels", "root", lambda m: {}),
    (re.compile(r"^v52:panel$"), "list_panels", "root", lambda m: {}),
    (re.compile(r"^v52:panelnew$"), "begin_add_panel", "root", lambda m: {}),
    (re.compile(r"^v52:panelnew:(?:type:)?(3x-ui|marzban|hiddify|rebecca|manual)$"), "begin_panel_draft", "root", lambda m: {"panel_type": m[1]}),
    (re.compile(r"^v52:panelsettype:([1-9][0-9]{0,17}):(3x-ui|marzban|hiddify|rebecca|manual)$"), "set_panel_type", "root", lambda m: {"panel_id": int(m[1]), "panel_type": m[2]}),
    (re.compile(r"^v52:panelname:([1-9][0-9]{0,17})$"), "begin_panel_name", "root", lambda m: {"panel_id": int(m[1])}),
    (re.compile(r"^v52:panelurl:([1-9][0-9]{0,17})$"), "begin_panel_url", "root", lambda m: {"panel_id": int(m[1])}),
    (re.compile(r"^v52:panelcred:([1-9][0-9]{0,17})$"), "begin_panel_credential", "root", lambda m: {"panel_id": int(m[1])}),
    (re.compile(r"^v52:panelsuburl:([1-9][0-9]{0,17})$"), "begin_panel_suburl", "root", lambda m: {"panel_id": int(m[1])}),
    (re.compile(r"^v52:panelnew:(test|confirm)$"), "confirm_panel_draft", "root", lambda m: {"step": m[1]}),
    (re.compile(r"^v52:panelpolicy:([1-9][0-9]{0,17})$"), "preview_panel_policy", "root", lambda m: {"panel_id": int(m[1])}),
    # S57 advanced panel settings: capacity, naming, subscription host, test
    # account and add-on prices, all of which already exist as ``panels`` columns.
    (re.compile(r"^v52:paneladv:([1-9][0-9]{0,17})$"), "panel_advanced", "root", lambda m: {"panel_id": int(m[1])}),
    (re.compile(r"^v52:paneladvset:([1-9][0-9]{0,17}):(capacity|naming|suburl|test|addons)$"), "begin_panel_advanced", "root DM", lambda m: {"panel_id": int(m[1]), "field": m[2]}),
    (re.compile(r"^v52:panelinbound:([1-9][0-9]{0,17})$"), "choose_panel_inbound", "root DM", lambda m: {"panel_id": int(m[1])}),
    (re.compile(r"^v52:panelsetinbound:([1-9][0-9]{0,17}):([1-9][0-9]{0,17})$"), "set_panel_inbound", "root DM", lambda m: {"panel_id": int(m[1]), "inbound_id": int(m[2])}),
    (re.compile(r"^v52:panelpick:([0-9a-f]{16}):(add|del|page):([0-9]{1,18})$"), "panel_inbound_action", "root DM", lambda m: {"nonce": m[1], "op": m[2], "value": int(m[3])}),
    (re.compile(r"^v52:panelpick:([0-9a-f]{16}):(save|cancel)$"), "panel_inbound_action", "root DM", lambda m: {"nonce": m[1], "op": m[2]}),
    (re.compile(r"^v52:bots$"), "list_bots", "root", lambda m: {}),
    (re.compile(r"^v52:bot:(primary|rep)$"), "begin_register_bot", "root", lambda m: {"kind": m[1]}),
    # S60: the bot-management surface. ``v52:bots`` lists every registered bot and
    # each row opens a detail card whose buttons land here. The patterns cannot
    # shadow ``^v52:bot:(<id>)$`` above because none of them is all-digits after
    # ``v52:bot:``.
    (re.compile(r"^v52:bot:view:([1-9][0-9]{0,17})$"), "bot_view", "root", lambda m: {"bot_id": int(m[1])}),
    (re.compile(r"^v52:bot:pending:([1-9][0-9]{0,17})$"), "bot_pending_preview", "root DM", lambda m: {"bot_id": int(m[1])}),
    (re.compile(r"^v52:bot:enable:([1-9][0-9]{0,17})$"), "bot_enable", "root DM", lambda m: {"bot_id": int(m[1])}),
    (re.compile(r"^v52:bot:disable:([1-9][0-9]{0,17})$"), "bot_disable", "root DM", lambda m: {"bot_id": int(m[1])}),
    (re.compile(r"^v52:bot:reassign:([1-9][0-9]{0,17})$"), "bot_reassign_pick", "root DM", lambda m: {"bot_id": int(m[1])}),
    (re.compile(r"^v52:bot:reassign:([1-9][0-9]{0,17}):(root|[1-9][0-9]{0,17})$"), "bot_reassign", "root DM", lambda m: {"bot_id": int(m[1]), "new_rep": m[2]}),
    (re.compile(r"^v52:bot:del:([1-9][0-9]{0,17})$"), "bot_delete", "root DM", lambda m: {"bot_id": int(m[1])}),
    (re.compile(r"^v52:domains$"), "list_domains", "root", lambda m: {}),
    # v5.2 domain-management surface: list -> detail -> DNS/SSL, lifecycle, delete,
    # and the four-step register wizard (hostname text, then role/panel/primary).
    (re.compile(r"^v52:domainnew$"), "begin_domain_register", "root/same rep", lambda m: {}),
    (re.compile(r"^v52:domainnew:([1-9][0-9]{0,17})$"), "domain_register_rep", "root", lambda m: {"rep_id": int(m[1])}),
    (re.compile(r"^v52:domaindetail:([1-9][0-9]{0,17})$"), "show_domain", "owner/root", lambda m: {"domain_id": int(m[1])}),
    (re.compile(r"^v52:domainrole:(subscription|node)$"), "domain_register_role", "owner/root", lambda m: {"role": m[1]}),
    (re.compile(r"^v52:domainpanel:(none|[1-9][0-9]{0,17})$"), "domain_register_panel", "owner/root", lambda m: {"panel_id": None if m[1] == "none" else int(m[1])}),
    (re.compile(r"^v52:domainprimary:(0|1)$"), "domain_register_primary", "owner/root", lambda m: {"is_primary": m[1] == "1"}),
    (re.compile(r"^v52:domainverify:([1-9][0-9]{0,17})$"), "domain_verify", "owner/root", lambda m: {"domain_id": int(m[1])}),
    (re.compile(r"^v52:domainconfirm:([A-Za-z0-9_-]{24})$"), "domain_confirm_activation", "owner/root", lambda m: {"nonce":m[1]}),
    (re.compile(r"^v52:domainactivate:([1-9][0-9]{0,17})$"), "domainactivate", "owner/root", lambda m: {"domain_id": int(m[1])}),
    (re.compile(r"^v52:domainlife:([1-9][0-9]{0,17})$"), "preview_domain_lifecycle", "owner/root", lambda m: {"domain_id": int(m[1])}),
    (re.compile(r"^v52:domainlife:([1-9][0-9]{0,17}):(active|drain|disabled)$"), "preview_domain_lifecycle", "owner/root", lambda m: {"domain_id": int(m[1]), "state": m[2]}),
    (re.compile(r"^v52:domainlifeok:([1-9][0-9]{0,17}):(active|drain|disabled)$"), "confirm_domain_lifecycle", "owner/root", lambda m: {"domain_id": int(m[1]), "state": m[2]}),
    (re.compile(r"^v52:domaindel:([1-9][0-9]{0,17})$"), "preview_domain_delete", "owner/root", lambda m: {"domain_id": int(m[1])}),
    (re.compile(r"^v52:domaindelok:([1-9][0-9]{0,17})$"), "confirm_domain_delete", "owner/root", lambda m: {"domain_id": int(m[1])}),
    (re.compile(r"^v52:cards(?::([1-9][0-9]{0,8}))?$"), "list_cards", "root DM", lambda m: {"page": int(m[1] or 1)}),
    (re.compile(r"^v52:card:new$"), "begin_bank_card_new", "root DM", lambda m: {}),
    (re.compile(r"^v52:card:([1-9][0-9]{0,17})(?::([1-9][0-9]{0,8}))?$"), "edit_bank_card", "root DM", lambda m: {"card_id": int(m[1]), "page": int(m[2] or 1)}),
    (re.compile(r"^v52:cardcfg:([1-9][0-9]{0,17}):([1-9][0-9]{0,8})$"), "begin_card_settings", "root DM", lambda m: {"card_id": int(m[1]), "page": int(m[2])}),
    (re.compile(r"^v52:cfg:([1-9][0-9]{0,17})$"), "show_configs", "view_config", lambda m: {"account_id": int(m[1])}),
    (re.compile(r"^v52:cfg:([1-9][0-9]{0,17}):([A-Za-z0-9._~-]{1,40})$"), "show_configs", "view_config", lambda m: {"account_id": int(m[1]), "cursor": m[2]}),
    (re.compile(r"^v52:qr:([1-9][0-9]{0,17}):(?:([0-9]{1,4})|([0-9a-f]{16})(?::([tf]_[0-9a-f]{16}))?)$"), "deliver_config_qr", "view_config", lambda m: {"account_id": int(m[1]), "index": int(m[2]) if m[2] else None, "config_key": m[3], "page_token": m[4]}),
    (re.compile(r"^v52:allcfg:([1-9][0-9]{0,17})(?::(card|t_[0-9a-f]{16}))?$"), "deliver_all_configs", "view_config", lambda m: {"account_id": int(m[1]), **({"page_token": m[2]} if m[2] else {})}),
    (re.compile(r"^v52:plans$"), "plan_hub", "root", lambda m: {}),
    (re.compile(r"^v52:plans:page:([0-9]{1,7})$"), "plan_hub_page", "root", lambda m: {"page": int(m[1])}),
    (re.compile(r"^v52:ps:([A-Za-z0-9][A-Za-z0-9._-]{0,47}):(active|paused|hidden|sold_out)$"), "set_plan_sale_status", "root", lambda m: {"plan_code": m[1], "sale_status": m[2]}),
    (re.compile(r"^v52:finance$"), "show_finance", "root", lambda m: {}),
    (re.compile(r"^v52:settle:([1-9][0-9]{0,17})$"), "preview_edge_settlement", "same rep/root DM", lambda m: {"edge_id":int(m[1])}),
    (re.compile(r"^v52:edgepay:([1-9][0-9]{0,17})$"), "manual_edge_payment", "root DM", lambda m: {"edge_id":int(m[1])}),
    (re.compile(r"^v52:extra:([A-Za-z0-9._-]{1,36})$"), "begin_additional_payment", "root DM", lambda m: {"order_id":m[1]}),
    (re.compile(r"^v52:extraok:([A-Za-z0-9_-]{24})$"), "confirm_additional_payment", "root DM", lambda m: {"nonce":m[1]}),
    (re.compile(r"^v52:orders(?::([1-9][0-9]{0,7}))?$"), "list_orders", "actor",
     lambda m: {"page": int(m[1] or 1)}),
    (re.compile(r"^v52:oa:([1-9][0-9]{0,7}):([A-Za-z0-9_-]{1,36})$"), "open_order_account", "actor",
     lambda m: {"page": int(m[1]), "order_id": m[2]}),
    (re.compile(r"^v52:orders:([1-9][0-9]{0,7}):([A-Za-z0-9_-]{1,36})$"), "show_order_detail", "actor",
     lambda m: {"page": int(m[1]), "order_id": m[2]}),
    (re.compile(r"^v52:salesorders(?::([1-9][0-9]{0,7}))?$"), "list_sales_orders", "actor",
     lambda m: {"page": int(m[1] or 1)}),
    (re.compile(r"^v52:salesorders:([1-9][0-9]{0,7}):([A-Za-z0-9_-]{1,36})$"), "show_sales_order_detail", "actor",
     lambda m: {"page": int(m[1]), "order_id": m[2]}),
    (re.compile(r"^v52:account:([1-9][0-9]{0,17}):summary$"), "show_account_card", "view_config",
     lambda m: {"account_id": int(m[1]), "summary": True}),
    (re.compile(r"^v52:adminsvc:(active|critical|inactive|any):([1-9][0-9]{0,7})$"), "admin_services", "root DM",
     lambda m: {"status":m[1],"page":int(m[2])}),
    (re.compile(r"^v52:svcq:(a):(active|critical|inactive|any):([1-9][0-9]{0,7})$"), "begin_service_lookup", "root DM",
     lambda m: {"desk":m[1],"status":m[2],"page":int(m[3])}),
    (re.compile(r"^v52:svcq:(u|personal|all):(active|critical|inactive|any):([1-9][0-9]{0,7})$"), "begin_service_lookup", "actor",
     lambda m: {"desk":m[1],"status":m[2],"page":int(m[3])}),
    (re.compile(r"^v52:findsvc:([a-f0-9]{12}):([1-9][0-9]{0,7})$"), "service_results", "actor",
     lambda m: {"token": m[1], "page": int(m[2])}),
    (re.compile(r"^v52:rq:((?:u|all|personal|a)(?:_(?:active|any|critical|inactive))?|a|r|active|critical|[1-9][0-9]{0,17}):([1-9][0-9]{0,7}):([1-9][0-9]{0,7})(?::([1-9][0-9]{0,17}))?$"), "reservation_queue", "actor",
     lambda m: {"scope": m[1], "origin": int(m[2]), "page": int(m[3]), "rid": int(m[4] or 0)}),
    (re.compile(r"^v52:cancelres:([1-9][0-9]{0,17})(?::((?:u|all|personal|a)(?:_(?:active|any|critical|inactive))?|a|r|active|critical|[1-9][0-9]{0,17}):([1-9][0-9]{0,7}):([1-9][0-9]{0,7}))?$"), "preview_reservation_cancel", "actor",
     lambda m: {"rid": int(m[1]), "scope": m[2], "origin": int(m[3] or 1), "page": int(m[4] or 1)}),
    (re.compile(r"^v52:account:reserved:([1-9][0-9]{0,17}):([1-9][0-9]{0,7})$"), "show_account_card", "view_config",
     lambda m: {"account_id": int(m[1]), "reserved_page": int(m[2])}),
    (re.compile(r"^v52:account:(access:)?([1-9][0-9]{0,17})$"), "show_account_card", "view_config",
     lambda m: {"account_id": int(m[2]), **({"access_view": True} if m[1] else {})}),
    (re.compile(r"^v52:direct:([1-9][0-9]{0,17})$"), "direct_subscription", "view_config", lambda m: {"account_id": int(m[1])}),
    (re.compile(r"^v52:subreps:([1-9][0-9]{0,17})$"), "show_sub_reps", "root", lambda m: {"rep_id": int(m[1])}),
    (re.compile(r"^v52:repnew:([1-9][0-9]{0,17})$"), "rep_begin", "own parent/root", lambda m: {"rep_id":int(m[1])}),
    (re.compile(r"^v52:repnew:([1-9][0-9]{0,17}):(credit|prepaid_wallet)$"), "rep_form", "own parent/root DM", lambda m: {"rep_id":int(m[1]),"action":"create","mode":m[2]}),
    (re.compile(r"^v52:repedit:([1-9][0-9]{0,17})$"), "rep_edit", "root DM", lambda m: {"rep_id":int(m[1])}),
    (re.compile(r"^v52:(reppar|repcredit|reparch|repquota):([1-9][0-9]{0,17})$"), "rep_form", "root DM", lambda m: {"rep_id":int(m[2]),"action":{"reppar":"parent","repcredit":"credit","reparch":"archive","repquota":"quota"}[m[1]]}),
    (re.compile(r"^v52:repcf:([A-Za-z0-9_-]{24})$"), "rep_confirm", "actor DM", lambda m: {"nonce":m[1]}),
    (re.compile(r"^v52:receipt:([0-9a-fA-F-]{16,40})$"), "open_receipt", "payer", lambda m: {"attempt_id": m[1]}),
    (re.compile(r"^v52:life:([1-9][0-9]{0,17}):(active|sold_out|hidden|drain|maintenance)$"), "preview_lifecycle", "root", lambda m: {"panel_id": int(m[1]), "lifecycle": m[2]}),
    (re.compile(r"^v52:life-confirm:([1-9][0-9]{0,17}):(active|sold_out|hidden|drain|maintenance)$"), "confirm_lifecycle", "root", lambda m: {"panel_id": int(m[1]), "lifecycle": m[2]}),
    (re.compile(r"^v52:ri(?::([1-9][0-9]{0,17}))?$"), "issuance_customers", "actor DM", lambda m: {"after": int(m[1] or 0)}),
    (re.compile(r"^v52:riss:([1-9][0-9]{0,17}):([1-9][0-9]{0,7}):(0|[1-9][0-9]{0,17})$"), "issuance_catalogue", "actor DM", lambda m: {"owner_id": int(m[1]), "page": int(m[2]), "after": int(m[3])}),
    (re.compile(r"^v52:riq:([A-Za-z0-9_-]{12})$"), "issuance_preview", "actor DM", lambda m: {"token": m[1]}),
    (re.compile(r"^v52:buy:([A-Za-z0-9][A-Za-z0-9._-]{0,47})(?::([1-9][0-9]{0,17}))?$"), "preview_buy", "seller route", lambda m: {"plan_code": m[1], "panel_id": int(m[2]) if m[2] else None}),
    (re.compile(r"^v52:plan:([A-Za-z0-9][A-Za-z0-9._-]{0,47}):all_explicit$"), "edit_plan_all_explicit", "root", lambda m: {"plan_code": m[1]}),
    (re.compile(r"^v52:plan:([A-Za-z0-9][A-Za-z0-9._-]{0,47})$"), "plan_detail", "root", lambda m: {"plan_code": m[1]}),
    (re.compile(r"^v52:persona:(admin|rep|user)$"), "switch_persona", "actor", lambda m: {"persona": m[1]}),
    (re.compile(r"^v52:renew:([1-9][0-9]{0,17}):catalog$"), "show_renewal_menu", "manager/owner/seller/root", lambda m: {"account_id": int(m[1]), "show_all": True}),
    (re.compile(r"^v52:renewplans:([1-9][0-9]{0,17}):([1-9][0-9]{0,8})$"), "show_renewal_menu", "manager/owner/seller/root", lambda m: {"account_id": int(m[1]), "show_all": True, "page": int(m[2])}),
    (re.compile(r"^v52:renew:([1-9][0-9]{0,17}):([A-Za-z0-9][A-Za-z0-9._-]{0,47})$"), "preview_renew", "manager/owner/seller/root", lambda m: {"account_id": int(m[1]), "plan_code": m[2]}),
    (re.compile(r"^v52:renew:([1-9][0-9]{0,17})$"), "show_renewal_menu", "manager/owner/seller/root", lambda m: {"account_id": int(m[1])}),
    (re.compile(r"^v52:addon:([1-9][0-9]{0,17})(?::(gib|day))?$"), "begin_addon", "owner/seller/root", lambda m: {"account_id": int(m[1]), "addon_type": m[2]}),
    (re.compile(r"^v52:order:([A-Za-z0-9._:-]{1,36})$"), "begin_order", "payer", lambda m: {"quote_id": m[1]}),
    (re.compile(r"^v52:wallet:([0-9a-f]{32})$"), "preview_wallet_checkout", "payer", lambda m: {"quote_id": m[1]}),
    (re.compile(r"^v52:pay:([A-Za-z0-9._:-]{1,36}):(wallet|card)$"), "choose_rail", "payer", lambda m: {"order_id": m[1], "rail": m[2]}),
    (re.compile(r"^v52:receipt:(approve|reject):([A-Za-z0-9._:-]{1,36})$"), "preview_receipt", "reviewer/root", lambda m: {"decision": m[1], "receipt_id": m[2]}),
    (re.compile(r"^v52:salestatus$"), "show_sale_status", "root DM", lambda m: {}),
    (re.compile(r"^v52:salestatus:p:([1-9][0-9]{0,7})$"), "show_sale_status", "root DM", lambda m: {"page": int(m[1])}),
    (re.compile(r"^v52:sd:([A-Za-z0-9][A-Za-z0-9._-]{0,47}):([1-9][0-9]{0,7})$"), "show_sale_status", "root DM",
     lambda m: {"plan_code": m[1], "page": int(m[2])}),
    (re.compile(r"^v52:salestatus:q$"), "begin_catalogue_search", "root DM", lambda m: {"sale_status": True}),
    (re.compile(r"^v52:service$"), "show_service_catalogue", "actor", lambda m: {}),
    (re.compile(r"^v52:shop$"), "show_catalog", "actor", lambda m: {}),
    (re.compile(r"^v52:service:page:([1-9][0-9]{0,7})$"), "show_service_catalogue", "actor", lambda m: {"page": int(m[1])}),
    (re.compile(r"^v52:shop:page:([1-9][0-9]{0,7})$"), "show_service_catalogue", "actor", lambda m: {"page": int(m[1])}),
    (re.compile(r"^v52:(?:service|shop):search$"), "begin_catalogue_search", "actor", lambda m: {}),
    (re.compile(r"^v52:goods:([1-9][0-9]{0,17})$"), "preview_product", "actor+seller", lambda m: {"product_id": int(m[1])}),
    (re.compile(r"^v52:goodsresend:([A-Za-z0-9._:-]{1,36})$"), "goods_resend_preview", "seller/root DM", lambda m: {"order_id":m[1]}),
    (re.compile(r"^v52:goodsresendok:([A-Za-z0-9_-]{24})$"), "goods_resend_confirm", "seller/root DM", lambda m: {"nonce":m[1]}),
    (re.compile(r"^v52:fulfill:([A-Za-z0-9._:-]{1,36})$"), "prepare_manual_delivery", "assigned seller/root", lambda m: {"order_id": m[1]}),
    # Admin shop-management surface. Every callback emitted by goods_ui's admin
    # pages must resolve here or the button dead-ends in the "W18 bridge" error.
    (re.compile(r"^v52:shop:catalog$"), "view_catalog", "actor", lambda m: {}),
    (re.compile(r"^v52:shop:new$"), "begin_product_wizard", "root", lambda m: {}),
    (re.compile(r"^v52:shop:wiz:(delivery|audience):([a-z_]+)$"), "product_wizard_choice", "root", lambda m: {"field": m[1], "value": m[2]}),
    # The preview card's own controls and the skippable usage-guide step. They reuse
    # the same bridge handler, which already understands confirm/edit/skip.
    (re.compile(r"^v52:shop:wiz:(confirm|edit)$"), "product_wizard_choice", "root", lambda m: {"field": m[1], "value": ""}),
    (re.compile(r"^v52:shop:wiz:skip:([a-z_]+)$"), "product_wizard_choice", "root", lambda m: {"field": "skip", "value": ""}),
    (re.compile(r"^v52:shop:product:([1-9][0-9]{0,17})$"), "admin_product_detail", "root", lambda m: {"product_id": int(m[1])}),
    (re.compile(r"^v52:shop:sl:([1-9][0-9]{0,17}):([1-9][0-9]{0,7})$"), "managed_stock_list", "root", lambda m: {"product_id": int(m[1]), "page": int(m[2])}),
    (re.compile(r"^v52:shop:si:([er]):([1-9][0-9]{0,17}):([1-9][0-9]{0,17}):([1-9][0-9]{0,7})$"), "managed_stock_stage", "root", lambda m: {"operation": m[1], "product_id": int(m[2]), "item": int(m[3]), "page": int(m[4])}),
    (re.compile(r"^v52:shop:sc:([a-f0-9]{32})$"), "managed_stock_confirm", "root", lambda m: {"nonce": m[1]}),
    (re.compile(r"^v52:shop:stock:([1-9][0-9]{0,17})$"), "begin_product_stock", "root", lambda m: {"product_id": int(m[1])}),
    # S60 — the explicit split modes and the structured-item wizard. The bare route
    # above now renders the chooser, so these three carry the operator's decision.
    (re.compile(r"^v52:shop:stock:(line|block):([1-9][0-9]{0,17})$"), "begin_product_stock_mode", "root", lambda m: {"mode": m[1], "product_id": int(m[2])}),
    (re.compile(r"^v52:shop:stock:wiz:([1-9][0-9]{0,17})$"), "begin_structured_item", "root", lambda m: {"product_id": int(m[1])}),
    (re.compile(r"^v52:shop:edit:([1-9][0-9]{0,17})$"), "begin_product_edit", "root", lambda m: {"product_id": int(m[1])}),
    (re.compile(r"^v52:shop:toggle:([1-9][0-9]{0,17})$"), "toggle_product", "root", lambda m: {"product_id": int(m[1])}),
    (re.compile(r"^v52:shop:price:([1-9][0-9]{0,17})$"), "begin_product_price", "root", lambda m: {"product_id": int(m[1])}),
    (re.compile(r"^v52:shop:guide:([1-9][0-9]{0,17})$"), "begin_product_guide", "root DM", lambda m: {"product_id": int(m[1])}),
    (re.compile(r"^v52:shop:guideclear:([1-9][0-9]{0,17})$"), "clear_product_guide", "root DM", lambda m: {"product_id": int(m[1])}),
    (re.compile(r"^v52:shop:delete:([1-9][0-9]{0,17}):confirm$"), "confirm_product_delete", "root", lambda m: {"product_id": int(m[1])}),
    (re.compile(r"^v52:shop:delete:([1-9][0-9]{0,17})$"), "preview_product_delete", "root", lambda m: {"product_id": int(m[1])}),
    # S61 Part 2 — paginated admin catalog, sales report, categories, wizard category choices
    (re.compile(r"^v52:shop:catalog:([1-9][0-9]{0,17})$"), "admin_catalog_page", "root", lambda m: {"page": int(m[1])}),
    (re.compile(r"^v52:shop:categories$"), "shop_categories", "root", lambda m: {}),
    (re.compile(r"^v52:shop:sales:([1-9][0-9]{0,17}):([1-9][0-9]{0,17})$"), "shop_sales_report", "root", lambda m: {"product_id": int(m[1]), "page": int(m[2])}),
    (re.compile(r"^v52:shop:wiz:category:([a-z_0-9]+)$"), "product_wizard_category", "root", lambda m: {"value": m[1]}),
    (re.compile(r"^v52:tickets$"), "list_tickets", "actor", lambda m: {}),
    (re.compile(r"^v52:ticketsettings$"), "ticket_status_settings", "root", lambda m: {}),
    (re.compile(r"^v52:ticketstatus:new$"), "begin_ticket_status_new", "root DM", lambda m: {}),
    (re.compile(r"^v52:ticketstatus:edit:([a-z][a-z0-9_]{1,29})$"), "begin_ticket_status_edit", "root DM", lambda m: {"code": m[1]}),
    (re.compile(r"^v52:ticketstatus:toggle:([a-z][a-z0-9_]{1,29})$"), "toggle_ticket_status", "root", lambda m: {"code": m[1]}),
    (re.compile(r"^v52:ticketstatus:del:([a-z][a-z0-9_]{1,29})$"), "delete_ticket_status", "root", lambda m: {"code": m[1]}),
    (re.compile(r"^v52:ticketstatus:set:([1-9][0-9]{0,17}):([a-z][a-z0-9_]{1,29})$"), "set_ticket_status", "operator", lambda m: {"ticket_id": m[1], "code": m[2]}),
    (re.compile(r"^v52:tiers$"), "list_tiers", "root", lambda m: {}),
    (re.compile(r"^v52:tier:new$"), "begin_tier_new", "root DM", lambda m: {}),
    (re.compile(r"^v52:tier:edit:(rep|end_user):([a-z][a-z0-9_]{1,29})$"), "begin_tier_edit", "root DM", lambda m: {"actor_type": m[1], "code": m[2]}),
    (re.compile(r"^v52:tier:del:(rep|end_user):([a-z][a-z0-9_]{1,29})$"), "delete_tier", "root", lambda m: {"actor_type": m[1], "code": m[2]}),
    # --- S57: unified tariff & category centre ------------------------------ #
    # ``v52:plans`` and ``admin:plans`` both render the same hub; the plan card
    # carries the multi-select checkboxes for categories, panels, audience and
    # tariff kind. ``v52:plan:<code>`` is repointed from the old preview to that
    # card, and the explicit all-panels confirmation keeps its own route.
    (re.compile(r"^v52:plancats$"), "plan_categories", "root", lambda m: {}),
    (re.compile(r"^v52:plancatnew$"), "begin_plan_category_new", "root DM", lambda m: {}),
    (re.compile(r"^v52:plancatedit:([a-z][a-z0-9_]{1,29})$"), "begin_plan_category_edit", "root DM", lambda m: {"category_key": m[1]}),
    (re.compile(r"^v52:plancatdel:([a-z][a-z0-9_]{1,29})$"), "delete_plan_category", "root", lambda m: {"category_key": m[1]}),
    (re.compile(r"^v52:pc:([A-Za-z0-9][A-Za-z0-9._-]{0,47}):([a-z][a-z0-9_]{1,29})$"), "toggle_plan_category", "root", lambda m: {"plan_code": m[1], "category_key": m[2]}),
    (re.compile(r"^v52:pp:([A-Za-z0-9][A-Za-z0-9._-]{0,47}):([1-9][0-9]{0,17})$"), "toggle_plan_panel", "root", lambda m: {"plan_code": m[1], "panel_id": int(m[2])}),
    (re.compile(r"^v52:pa:([A-Za-z0-9][A-Za-z0-9._-]{0,47}):(end_user|rep)$"), "toggle_plan_audience", "root", lambda m: {"plan_code": m[1], "audience": m[2]}),
    (re.compile(r"^v52:pk:([A-Za-z0-9][A-Za-z0-9._-]{0,47}):(fixed|unlimited|custom)$"), "set_plan_kind", "root", lambda m: {"plan_code": m[1], "kind": m[2]}),
    (re.compile(r"^v52:planconfirm:([A-Za-z0-9_-]{24})$"), "confirm_plan_change", "root DM", lambda m: {"nonce": m[1]}),
    (re.compile(r"^v52:tassign:([A-Za-z0-9_-]{24})$"), "confirm_tier_assignment", "root DM", lambda m: {"nonce":m[1]}),
    (re.compile(r"^v52:tpl:(edit|clear):([A-Za-z0-9_-]{24})$"), "follow_tier_price_link", "root DM", lambda m: {"action":m[1],"nonce":m[2]}),
    # --- S57: tier-specific plan price matrix ------------------------------- #
    (re.compile(r"^v52:tierprices:(rep|end_user):([a-z][a-z0-9_]{1,29})$"), "tier_price_matrix", "root", lambda m: {"actor_type": m[1], "code": m[2]}),
    (re.compile(r"^v52:tierprice:(rep|end_user):([a-z][a-z0-9_]{1,29}):([A-Za-z0-9][A-Za-z0-9._-]{0,47})$"), "begin_tier_plan_price", "root DM", lambda m: {"actor_type": m[1], "code": m[2], "plan_code": m[3]}),
    (re.compile(r"^v52:tierpriceclear:(rep|end_user):([a-z][a-z0-9_]{1,29}):([A-Za-z0-9][A-Za-z0-9._-]{0,47})$"), "clear_tier_plan_price", "root", lambda m: {"actor_type": m[1], "code": m[2], "plan_code": m[3]}),
    # --- S57: coupons and admin refunds ------------------------------------- #
    (re.compile(r"^v52:coupons$"), "list_coupons", "root", lambda m: {}),
    (re.compile(r"^v52:coupon:([0-9a-f]{32})$"), "begin_checkout_coupon", "actor DM", lambda m: {"quote_id": m[1]}),
    (re.compile(r"^v52:couponnew$"), "begin_coupon_new", "root DM", lambda m: {}),
    (re.compile(r"^v52:couponedit:([A-Za-z0-9][A-Za-z0-9._-]{0,47})$"), "begin_coupon_edit", "root DM", lambda m: {"code": m[1]}),
    (re.compile(r"^v52:coupontoggle:([A-Za-z0-9][A-Za-z0-9._-]{0,47})$"), "toggle_coupon", "root", lambda m: {"code": m[1]}),
    (re.compile(r"^v52:coupondel:([A-Za-z0-9][A-Za-z0-9._-]{0,47})$"), "delete_coupon", "root", lambda m: {"code": m[1]}),
    (re.compile(r"^v52:refunds$"), "list_refunds", "root", lambda m: {}),
    (re.compile(r"^v52:refundorder:([A-Za-z0-9._:-]{1,36})$"), "preview_order_refund", "root", lambda m: {"order_id": m[1]}),
    (re.compile(r"^v52:refundstart:([A-Za-z0-9._:-]{1,36})$"), "begin_refund_destination", "root DM", lambda m: {"order_id": m[1]}),
    (re.compile(r"^v52:tickets:(open|answered|closed|all)(?::([1-9][0-9]{0,5}))?$"), "list_tickets", "actor", lambda m: {"group": m[1], "page": int(m[2] or 1)}),
    (re.compile(r"^v52:ssale:([1-9][0-9]{0,7}):([A-Za-z0-9_-]{1,36})$"), "purchase_support", "actor DM",
     lambda m: {"page": int(m[1]), "order_id": m[2], "sale": True}),
    (re.compile(r"^v52:sorder:([1-9][0-9]{0,7}):([A-Za-z0-9_-]{1,36})$"), "purchase_support", "actor DM",
     lambda m: {"page": int(m[1]), "order_id": m[2]}),
    (re.compile(r"^v52:sreceipt:([1-9][0-9]{0,7}):([1-9][0-9]{0,17})$"), "purchase_support", "actor DM",
     lambda m: {"page": int(m[1]), "receipt_id": int(m[2])}),
    (re.compile(r"^v52:newticket$"), "begin_new_ticket", "actor", lambda m: {}),
    (re.compile(r"^v52:support:([0-9]{1,18})$"), "begin_ticket", "view authorized", lambda m: {"account_id": int(m[1])}),
    (re.compile(r"^v52:abuse$"), "begin_abuse", "all actors; private root destination", lambda m: {}),
    (re.compile(r"^v52:abuse:list(?::([1-9][0-9]{0,5}))?$"), "list_abuse", "root", lambda m: {"page": int(m[1] or 1)}),
    (re.compile(r"^v52:abuse:view:([A-Za-z0-9_-]{1,32})$"), "view_abuse", "root", lambda m: {"ticket_id": m[1]}),
    (re.compile(r"^v52:ticketfile:([1-9][0-9]{0,17})$"), "support_attachment", "message scope", lambda m: {"message_id": int(m[1])}),
    (re.compile(r"^v52:tickettext:([1-9][0-9]{0,17}):([1-9][0-9]?)$"),
     "support_text", "actor DM", lambda m: {"message_id": int(m[1]), "page": int(m[2])}),
    (re.compile(r"^v52:close:([A-Za-z0-9_-]{1,32})$"), "close_ticket", "ticket scope", lambda m: {"ticket_id": m[1]}),
    (re.compile(r"^v52:reopen:([A-Za-z0-9_-]{1,32})$"), "reopen_ticket", "ticket scope", lambda m: {"ticket_id": m[1]}),
    (re.compile(r"^v52:ticket:([A-Za-z0-9_-]{1,32}):(open|answered|closed|all):([1-9][0-9]{0,5})$"),
     "reply_or_escalate", "ticket scope",
     lambda m: {"ticket_id": m[1], "queue_group": m[2], "queue_page": int(m[3])}),
    (re.compile(r"^v52:ticket:([A-Za-z0-9_-]{1,32})$"), "reply_or_escalate", "ticket scope", lambda m: {"ticket_id": m[1]}),
    (re.compile(r"^v52:escalate:([A-Za-z0-9_-]{1,32})$"), "reply_or_escalate", "assigned seller/root", lambda m: {"ticket_id": m[1], "action": "escalate"}),
    (re.compile(r"^v52:transfer:([1-9][0-9]{0,17})$"), "reply_or_escalate", "root preview", lambda m: {"account_id": int(m[1]), "action": "transfer"}),
    (re.compile(r"^v52:ops$"), "show_operations", "root", lambda m: {}),
    (re.compile(r"^v52:ops:([1-9][0-9]{0,8})$"), "show_operations", "root", lambda m: {"page": int(m[1])}),
    (re.compile(r"^v52:ops:([1-9][0-9]{0,8}):([A-Za-z0-9._:-]{1,36})$"), "show_operations", "root", lambda m: {"operation_id": m[2], "queue_page": int(m[1])}),
    (re.compile(r"^v52:reconcile:([A-Za-z0-9._:-]{1,36})$"), "show_operations", "root", lambda m: {"operation_id": m[1]}),
    (re.compile(r"^v52:opsdecide:([A-Za-z0-9._:-]{1,36}):(applied|not_applied|compensate|requeue)$"), "begin_unknown_decision", "root DM", lambda m: {"operation_id": m[1], "decision": m[2]}),
    (re.compile(r"^v52:refund:([A-Za-z0-9._:-]{1,53})$"), "preview_refund", "payer/root", lambda m: {"refund_id": m[1]}),
    (re.compile(r"^v52:rf:([A-Za-z0-9_-]{16})$"), "review_refund", "root DM", lambda m: {"token":m[1]}),
    (re.compile(r"^v52:refundpage:([0-9]{1,5})$"), "refund_page", "root DM", lambda m: {"page":int(m[1])}),
    (re.compile(r"^v52:rfdec:([A-Za-z0-9_-]{16}):(settled|rejected|unknown)$"), "begin_refund_review", "root DM", lambda m: {"token":m[1],"decision":m[2]}),
    (re.compile(r"^v52:rfreopen:([A-Za-z0-9_-]{16})$"), "reopen_refund", "root DM", lambda m: {"token":m[1]}),
    (re.compile(r"^v52:rfok:([A-Za-z0-9_-]{24})$"), "confirm_refund_review", "root DM", lambda m: {"nonce":m[1]}),
    (re.compile(r"^v52:claim:([A-Za-z0-9_-]{16})$"), "review_claim", "root DM", lambda m: {"token":m[1]}),
    (re.compile(r"^v52:claimdec:([A-Za-z0-9_-]{16}):(collect|waive)$"), "begin_claim_review", "root DM", lambda m: {"token":m[1],"decision":m[2]}),
    (re.compile(r"^v52:forums:([A-Za-z0-9._:-]{1,36})$"), "sync_topics", "root", lambda m: {"owner_key": m[1]}),
    (re.compile(r"^v52:poolimport:([1-9][0-9]{0,17})$"), "begin_manual_import", "root DM", lambda m: {"panel_id": int(m[1])}),
    (re.compile(r"^v52:inventory:([1-9][0-9]{0,17})$"), "begin_digital_import", "root DM", lambda m: {"product_id": int(m[1])}),
    # Two-step import confirmations. The staged batch is bound to actor+bot+kind
    # and single-use, so the token alone is enough to authorise the insert; the
    # target id is read back from the staged row because it does not fit inside
    # Telegram's 64-byte callback data alongside the token.
    (re.compile(r"^v52:invok:([A-Za-z0-9_-]{24})$"), "confirm_digital_import", "root DM", lambda m: {"token": m[1]}),
    (re.compile(r"^v52:invno:([A-Za-z0-9_-]{24})$"), "cancel_digital_import", "root DM", lambda m: {"token": m[1]}),
    (re.compile(r"^v52:poolok:([A-Za-z0-9_-]{24})$"), "confirm_manual_import", "root DM", lambda m: {"token": m[1]}),
    (re.compile(r"^v52:poolno:([A-Za-z0-9_-]{24})$"), "cancel_manual_import", "root DM", lambda m: {"token": m[1]}),
    (re.compile(r"^v52:q:([A-Za-z0-9_-]{16,40})$"), "resolve_quote_preview", "actor+seller", lambda m: {"nonce": m[1]}),
    (re.compile(r"^v52:ok:([A-Za-z0-9_-]{16,40})$"), "consume_and_dispatch", "same actor/bot/action/revision", lambda m: {"nonce": m[1]}),
    (re.compile(r"^v52:no:([A-Za-z0-9_-]{16,40})$"), "cancel_confirmation", "same actor/bot", lambda m: {"nonce": m[1]}),
    # --- S58: the shared step-by-step wizard controls ------------------------ #
    # One registered namespace for every wizard in the product. The step and choice
    # are positional indexes rather than values, so a callback stays short, ASCII
    # and free of the operator's own text.
    (re.compile(r"^v52:wz:cancel$"), "wizard_cancel", "actor DM", lambda m: {}),
    (re.compile(r"^v52:wz:prev$"), "wizard_prev", "actor DM", lambda m: {}),
    (re.compile(r"^v52:wz:edit$"), "wizard_edit", "actor DM", lambda m: {}),
    (re.compile(r"^v52:wz:confirm(?::([A-Za-z0-9_-]{16}))?$"), "wizard_confirm", "actor DM", lambda m: {"version": m[1]}),
    (re.compile(r"^v52:link:([1-9][0-9]{0,17})$"), "claim_link", "actor DM", lambda m: {"account_id": int(m[1])}),
    (re.compile(r"^v52:wz:pick:([0-9]{1,2}):([0-9]{1,2})$"), "wizard_pick", "actor DM", lambda m: {"step": int(m[1]), "choice": int(m[2])}),
    (re.compile(r"^v52:wz:done:([0-9]{1,2})$"), "wizard_done", "actor DM", lambda m: {"step": int(m[1])}),
    (re.compile(r"^v52:wz:skip:([0-9]{1,2})$"), "wizard_skip", "actor DM", lambda m: {"step": int(m[1])}),
    (re.compile(r"^v52:wz:gen:([0-9]{1,2})$"), "wizard_generate", "actor DM", lambda m: {"step": int(m[1])}),
    # --- S58: the 360-degree profile hub ------------------------------------- #
    # The profile card's two cross-persona management actions, plus the two
    # contextual drill-downs that carry the card they were opened from. Every one
    # of them is implemented in ``rep_bot._dispatch_v52_callback``: a registry
    # entry without a bridge renders the "not connected to the Bridge" error page
    # instead of the page the operator asked for. The originating surface is an
    # optional group on the two management routes, because a reference long enough
    # to overflow Telegram's 64-byte callback budget is dropped by the emitter
    # rather than sent.
    (re.compile(r"^v52:p360new:([1-9][0-9]{0,17})(?::(tx|rcp|ticket|reg|users|reps|abuse|repnet):([A-Za-z0-9_-]{1,40}))?$"), "p360_issue_service", "root/downstream rep", lambda m: {"user_id": int(m[1]), "origin": m[2] or "", "ref": m[3] or ""}),
    (re.compile(r"^v52:p360own:([1-9][0-9]{0,17})(?::(tx|rcp|ticket|reg|users|reps|abuse|repnet):([A-Za-z0-9_-]{1,40}))?$"), "p360_transfer_ownership", "root/downstream rep", lambda m: {"user_id": int(m[1]), "origin": m[2] or "", "ref": m[3] or ""}),
    (re.compile(r"^v52:p360acc:([1-9][0-9]{0,17}):([1-9][0-9]{0,17}):(tx|rcp|ticket|reg|users|reps|abuse|repnet):([A-Za-z0-9_-]{1,40})$"), "p360_account_card", "root/downstream rep", lambda m: {"account_id": int(m[1]), "user_id": int(m[2]), "origin": m[3], "ref": m[4]}),
    (re.compile(r"^v52:p360tkt:([A-Za-z0-9_-]{1,32}):([1-9][0-9]{0,17}):(tx|rcp|ticket|reg|users|reps|abuse|repnet):([A-Za-z0-9_-]{1,40})$"), "p360_ticket", "root/downstream rep", lambda m: {"ticket_id": m[1], "user_id": int(m[2]), "origin": m[3], "ref": m[4]}),
)


def _positive(value: Any, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{label} must be a positive integer")
    return value


def _identity(context: Any) -> tuple[int, int, int]:
    bot = _value(context, "bot")
    bot_id = _value(context, "bot_id", _value(bot, "id"))
    actor = _value(context, "actor_tg_id", _value(context, "telegram_id"))
    chat_id = _value(context, "chat_id", actor)
    return (_positive(bot_id, "bot_id"), _positive(actor, "telegram_id"), _positive(chat_id, "chat_id"))


def _value(obj: Any, key: str, default=None):
    return obj.get(key, default) if isinstance(obj, dict) else getattr(obj, key, default)


def route_callback(callback_data: str, *, context: Any = None):
    """Strictly resolve a registered callback. Unknown/forged input returns a page, not a crash."""
    if not isinstance(callback_data, str) or not callback_data:
        return render_error("callback خالی یا نامعتبر است.")
    if len(callback_data.encode("utf-8")) > MAX_CALLBACK_BYTES:
        return render_error("callback از سقف ۶۴ بایت بیشتر است.")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in callback_data):
        return render_error("callback دارای نویسه کنترلی است.")
    for pattern, handler, scope, decode in _CALLBACK_PATTERNS:
        match = pattern.fullmatch(callback_data)
        if match:
            return Route(callback_data.split(":", 2)[1], handler, decode(match), scope)
    return render_error("این callback در registry ثبت نشده است.")


class DraftFSM:
    """Small TTL-bound in-memory FSM; callers may persist it in bot/chat-scoped storage."""
    def __init__(self, *, ttl_seconds: int | None = None):
        ttl_seconds = config.FSM_TTL_SECONDS if ttl_seconds is None else ttl_seconds
        if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, int) or not 1 <= ttl_seconds <= 86_400:
            raise ValueError("ttl_seconds must be 1..86400")
        self.ttl_seconds = ttl_seconds
        self._entries: dict[tuple[int, int, int], FSMEntry] = {}

    def set(self, context: Any, state: str, *, payload: dict[str, Any] | None = None,
            parent_callback: str | None = None, now: int) -> FSMEntry:
        bot_id, tg_id, chat_id = _identity(context)
        selected = str(state or "")
        if selected not in TEXT_STATES:
            raise ValueError("unknown v5.2 FSM state")
        if isinstance(now, bool) or not isinstance(now, int) or now < 0:
            raise ValueError("now must be non-negative epoch seconds")
        entry = FSMEntry(bot_id, tg_id, chat_id, selected, parent_callback,
                         now + self.ttl_seconds, dict(payload or {}))
        self._entries[(bot_id, tg_id, chat_id)] = entry
        return entry

    def peek(self, context: Any, *, now: int) -> FSMEntry | None:
        key = _identity(context)
        entry = self._entries.get(key)
        if entry is None:
            return None
        if isinstance(now, bool) or not isinstance(now, int) or now >= entry.expires_at:
            self._entries.pop(key, None)
            return None
        return entry

    def consume(self, context: Any, *, event: str, now: int):
        entry = self.peek(context, now=now)
        if entry is None:
            return None
        accepted = {"text": TEXT_STATES, "photo": PHOTO_STATES}
        if event not in accepted or entry.state not in accepted[event]:
            return None
        self._entries.pop((entry.bot_id, entry.telegram_id, entry.chat_id), None)
        return entry

    def restore(self, context: Any, entry: FSMEntry | None, *, now: int) -> bool:
        """Restore a failed submission without extending TTL or replacing a new form."""
        key = _identity(context)
        if entry is None or key != (entry.bot_id, entry.telegram_id, entry.chat_id):
            return False
        if now >= entry.expires_at or key in self._entries:
            return False
        self._entries[key] = entry
        return True

    def clear(self, context: Any) -> bool:
        return self._entries.pop(_identity(context), None) is not None

    def sweep(self, *, now: int, bot_id: int | None = None) -> int:
        """Expire untouched forms; optional scope cannot affect another bot."""
        if isinstance(now, bool) or not isinstance(now, int) or now < 0:
            raise ValueError("now must be non-negative epoch seconds")
        if bot_id is not None:
            bot_id = _positive(bot_id, "bot_id")
        expired = [key for key, entry in self._entries.items()
                   if now >= entry.expires_at and (bot_id is None or entry.bot_id == bot_id)]
        for key in expired:
            self._entries.pop(key, None)
        return len(expired)


DEFAULT_FSM = DraftFSM()


def route_text(context: Any, text: str, *, now: int, fsm: DraftFSM = DEFAULT_FSM):
    """Consume text only when an unexpired registered draft state owns this identity."""
    if not isinstance(text, str):
        return False
    entry = fsm.consume(context, event="text", now=now)
    if entry is None:
        return False
    return Route(entry.state, entry.state, {"text": text, "payload": dict(entry.payload),
                                           "parent_callback": entry.parent_callback}, "fsm")


def route_photo(context: Any, file_id: str, *, now: int, fsm: DraftFSM = DEFAULT_FSM):
    """Consume photo only for support states that explicitly accept attachments."""
    if not isinstance(file_id, str) or not file_id.strip():
        return False
    entry = fsm.consume(context, event="photo", now=now)
    if entry is None:
        return False
    return Route(entry.state, entry.state, {"file_id": file_id, "payload": dict(entry.payload),
                                           "parent_callback": entry.parent_callback}, "fsm")


def callback_inventory():
    """CP0166 SVC-27/43: explicit registry of every routable callback.

    Each entry carries its handler name and actor scope so tests/CI can assert
    emitted callbacks are a subset of handled ones and no handler lacks a
    declared scope. This is metadata over the same patterns route_callback
    executes; it does not widen admission.
    """
    return [{"pattern": pattern.pattern, "handler": handler, "scope": scope}
            for pattern, handler, scope, _decode in _CALLBACK_PATTERNS]


__all__ = ["Route", "FSMEntry", "DraftFSM", "DEFAULT_FSM", "PHOTO_STATES",
           "TEXT_STATES", "route_callback", "route_text", "route_photo",
           "callback_inventory"]
