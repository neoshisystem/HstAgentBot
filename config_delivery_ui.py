"""ACL-first configuration display, exact-URI QR delivery and UTF-8 exports."""
from __future__ import annotations

import hashlib
import inspect
from dataclasses import dataclass
from io import BytesIO
from html import escape
from typing import Any, Callable, Mapping
from urllib.parse import urlsplit

import access_service
import database
import math
import qrcode
from panel_adapters.base import AdapterUnavailable

from telegram import InlineKeyboardMarkup

from ui_v52 import button, persona_name, render_page, render_uri

from account_card_service import _format_bytes, _format_epoch, require_current, carry_parent, shareable_service

TELEGRAM_TEXT_LIMIT = 3800
MAX_CONFIG_PAGES = 100

# Short page tokens keep callback_data within Telegram's 64-byte limit even for
# an 18-digit account id plus a long/opaque adapter cursor. A token is bound to
# one account, one actor, one cursor and one back target; unknown, expired or
# cross-account tokens fail closed. The registry is process-local: after a
# restart an old page button fails closed and the user reopens page one.
_PAGE_TOKENS: dict[str, tuple[int, str, str | None, str, int, bool]] = {}
_PAGE_TOKEN_LIMIT = 4096


class ConfigDeliveryError(RuntimeError):
    pass


@dataclass(frozen=True)
class ConfigPage:
    account_id: int
    text: str
    configs: tuple[Any, ...]
    reply_markup: Any
    next_cursor: str | None = None
    status: str = "ok"


@dataclass(frozen=True)
class QRDelivery:
    account_id: int
    index: int
    uri: str | None
    qr_data: str | None
    image: bytes | None
    reply_markup: Any
    status: str


async def _await(value):
    return await value if inspect.isawaitable(value) else value


def _load_account(account_id: int) -> dict[str, Any] | None:
    with database.get_db() as conn:
        row = conn.execute(
            "SELECT * FROM accounts WHERE id=? AND deleted_at IS NULL", (account_id,)
        ).fetchone()
        return dict(row) if row is not None else None


def _actor_value(ctx: Any, key: str):
    return ctx.get(key) if isinstance(ctx, Mapping) else getattr(ctx, key, None)


def _require_private_destination(ctx, message=None):
    actor = _actor_value(ctx, "actor_tg_id") or _actor_value(ctx, "telegram_id")
    chat_id = _actor_value(ctx, "chat_id")
    if (_actor_value(ctx, "chat_type") != "private" or not actor
            or (chat_id is not None and chat_id != actor)):
        raise PermissionError("configuration delivery requires the actor's private chat")
    chat = getattr(message, "chat", None)
    if chat is not None and (chat.type != "private" or chat.id != actor):
        raise PermissionError("configuration destination does not match the actor's private chat")


def _uri(node: Any) -> str:
    value = node.get("uri") if isinstance(node, Mapping) else getattr(node, "uri", None)
    if not isinstance(value, str) or not value or "\n" in value or "\r" in value:
        raise ConfigDeliveryError("panel returned an invalid configuration URI")
    return value


def _label(node: Any, index: int) -> str:
    value = node.get("label") if isinstance(node, Mapping) else getattr(node, "label", None)
    get = node.get if isinstance(node, Mapping) else lambda key: getattr(node, key, None)
    name = get("inbound_remark") or value or f"کانفیگ {index + 1}"
    port = get("port")
    if type(port) is not int or not 0 < port <= 65535:
        try:
            # clients/links supplies URIs, not an authoritative join to node IDs.
            port = urlsplit(_uri(node)).port
        except ValueError:
            port = None
    parts = [" ".join(str(v).split())[:64] for v in (name, get("node_name")) if v]
    if port:
        parts.append(str(port))
    return " · ".join(parts)


def _positive_account_id(account_id: Any) -> int:
    if isinstance(account_id, bool):
        raise ValueError("account_id must be positive")
    try:
        value = int(account_id)
    except (TypeError, ValueError):
        raise ValueError("account_id must be positive") from None
    if value <= 0 or str(account_id).strip() != str(value):
        raise ValueError("account_id must be positive")
    return value


def _persona(ctx: Any) -> str:
    raw = str(_actor_value(ctx, "persona") or "user").strip().lower()
    if raw == "super_admin":
        raw = "admin"
    try:
        return persona_name(raw)
    except ValueError:
        return "user"


def _actor_key(ctx: Any) -> str:
    return f"{_actor_value(ctx, 'bot_id')}:{_actor_value(ctx, 'actor_tg_id') or _actor_value(ctx, 'telegram_id')}"


def _config_identity(account_id: int, node: Any) -> str:
    """Short exact-config identity bound to the account; never the URI itself."""
    node_key = node.get("node_key") if isinstance(node, Mapping) else getattr(node, "node_key", None)
    identity = f"{node_key}\0{_uri(node)}" if node_key else _uri(node)
    return hashlib.sha256(f"{account_id}\0{identity}".encode("utf-8")).hexdigest()[:16]


def _mint_page_token(ctx: Any, account_id: int, cursor: str | None, back_callback: str, *, offset=0, qr_only=False) -> str:
    digest = hashlib.sha256(
        f"{account_id}\0{_actor_key(ctx)}\0{cursor}\0{back_callback}\0{offset}\0{qr_only}".encode("utf-8")
    ).hexdigest()[:16]
    token = f"t_{digest}"
    _PAGE_TOKENS[token] = (account_id, _actor_key(ctx), cursor, back_callback, offset, qr_only)
    while len(_PAGE_TOKENS) > _PAGE_TOKEN_LIMIT:
        _PAGE_TOKENS.pop(next(iter(_PAGE_TOKENS)))
    return token


def _resolve_page_token(ctx: Any, account_id: int, token: str) -> tuple[str | None, str, int, bool]:
    entry = _PAGE_TOKENS.get(str(token))
    if entry is None or entry[0] != account_id or entry[1] != _actor_key(ctx):
        raise ConfigDeliveryError("configuration page expired or does not belong to this account")
    return entry[2:]


def _page_result(value: Any) -> tuple[list[Any], str | None]:
    if isinstance(value, Mapping):
        items = value.get("items", value.get("configs", []))
        cursor = value.get("next_cursor")
    else:
        items = getattr(value, "items", value)
        cursor = getattr(value, "next_cursor", None)
    if items is None:
        items = []
    if not isinstance(items, (list, tuple)):
        raise ConfigDeliveryError("panel configuration result has an invalid shape")
    return list(items), str(cursor) if cursor not in (None, "") else None


def _qr_bytes(uri: str, qr_factory: Callable[[str], Any] | None = None) -> bytes:
    result = qr_factory(uri) if qr_factory else qrcode.make(uri)
    if isinstance(result, bytes):
        return result
    output = BytesIO()
    if hasattr(result, "save"):
        result.save(output, format="PNG")
    elif hasattr(result, "read"):
        output.write(result.read())
    else:
        raise ConfigDeliveryError("QR renderer did not return image bytes")
    return output.getvalue()


def _subscription_fallback(account: Mapping[str, Any]) -> dict[str, Any] | None:
    """One config item built from the account's subscription link, or ``None``.

    A production account can answer the panel with no configs while still having a
    perfectly good subscription URL — the panel may simply not enumerate it. Falling
    back to that URL means the operator can always copy the link and get its QR code
    instead of being told there is nothing to deliver.
    """
    cipher = account.get("sub_id_cipher")
    if cipher:
        from crypto_store import decrypt_secret
        sub_id = decrypt_secret(cipher, "hstagent/columns/v1").strip()
    else:
        sub_id = str(account.get("sub_id") or "").strip()
    if not sub_id:
        return None
    url = ""
    try:
        import internal_panel_compat
        url = internal_panel_compat.get_sub_url(sub_id, account_ref=account)
    except Exception:
        url = ""
    if not url:
        try:
            import sub_manager
            url = sub_manager.get_subscription_url(sub_id, account_ref=account)
        except Exception:
            url = ""
    if not isinstance(url, str) or not url or "\n" in url or "\r" in url:
        return None
    return {"uri": url, "label": "لینک اشتراک"}


def _subscription_only(item):
    return isinstance(item, Mapping) and item.get("subscription_only") is True


def _config_file_callback(ctx, aid, identity, page_token=None):
    token = page_token or _mint_page_token(ctx, aid, None, f"v52:account:{aid}")
    return f"v52:qr:{aid}:{identity}:f_{token[2:]}"


def config_rows(account_id):
    return [[button(label, callback)] for label, callback in (
        ("📱 دریافت کانفیگ‌ها", f"v52:cfg:{account_id}"),
        ("📄 دریافت همه کانفیگ‌ها یکجا", f"v52:allcfg:{account_id}:card"),
        ("▦ QR کانفیگ‌ها", f"v52:cfg:{account_id}:qr"),
    )]


def _matches_subscription(aid, observed):
    try:
        return bool(observed and database.read_account_sub_id(aid) == observed)
    except ValueError:
        return False  # migrated secret required; config retrieval stays independent


async def direct_subscription(ctx, aid, *, adapter_factory, message, summary=None, card_read=None):
    """Resolve only the linked panel host and the currently verified subscription."""
    from sub_manager import get_subscription_url
    _require_private_destination(ctx, message)
    def check(account):
        if not account or not access_service.authorize_account(ctx, aid, "view_config"):
            raise PermissionError("private service access required")
        require_current(ctx, account)

    account = _load_account(aid)
    check(account)
    if summary is None:
        adapter = await _await(adapter_factory.resolve_account_adapter(aid))
        lookup = await _await(adapter.get_client(account["email"]))
    else:
        if not card_read or summary.status != "fresh" or summary.account_id != aid:
            raise ConfigDeliveryError("missing fresh card binding")
        original, lookup = card_read
        if original["id"] != aid:
            raise ConfigDeliveryError("card account changed")
        check(original)
    client = getattr(lookup, "client", None)
    if (getattr(lookup, "state", None) != "found"
            or getattr(client, "ref", None) != (aid,account["panel_id"],account["email"])
            or not _matches_subscription(aid, client.subscription_id)):
        raise ConfigDeliveryError("subscription binding unavailable")
    url = get_subscription_url(client.subscription_id, account_ref=account)
    if not url:
        raise ConfigDeliveryError("subscription domain unavailable")
    check(account)
    from checkout_ui import reference_copy_row
    copy = reference_copy_row("📋 کپی لینک اشتراک", url) if len(url.encode("utf-16-le")) <= 512 else []
    caption = "🔗 لینک اشتراک\n" + render_uri(url)
    page = render_page("اشتراک مستقیم سرویس", persona=_persona(ctx), body_html=render_uri(url),
                       rows=[copy] if copy else [], parent_callback=f"v52:account:{aid}")
    if summary is not None:
        from account_card_service import remember_parent
        caption = summary.text + "\n" + render_uri(url)
        page = render_page("خلاصه سرویس", persona=_persona(ctx),
                           rows=([copy] if copy else []) + [[button("⚙️ مدیریت سرویس", f"v52:account:{aid}")]],
                           parent_callback=remember_parent(ctx, aid) or f"v52:home:{_persona(ctx)}")
    from qrcode.exceptions import DataOverflowError
    try:
        if len(caption.encode("utf-16-le")) > 2048:
            raise DataOverflowError
        image = _qr_bytes(url)
    except (ValueError, DataOverflowError):
        if summary is not None:
            raise ConfigDeliveryError("summary unavailable") from None
        sent = await message.reply_document(document=BytesIO(url.encode()), filename="subscription.txt",
                                            caption="لینک کامل اشتراک", protect_content=not shareable_service(ctx, aid),
                                            reply_markup=page.reply_markup)
        carry_parent(ctx, aid, sent)
        return page
    sent = await message.reply_photo(photo=BytesIO(image), caption=caption, parse_mode="HTML",
                              reply_markup=page.reply_markup, protect_content=not shareable_service(ctx, aid))
    carry_parent(ctx, aid, sent)
    return page


async def _fetch(
    account_id: int,
    *,
    adapter_factory: Any,
    account_loader: Callable[[int], Mapping[str, Any] | None] | None,
    authorizer: Callable[[Any, int, str], bool] | None,
    ctx: Any,
    cursor: str | None = None,
) -> tuple[dict[str, Any], list[Any], str | None]:
    authorize = authorizer or access_service.authorize_account
    _require_private_destination(ctx)
    if not authorize(ctx, account_id, "view_config"):
        raise PermissionError("actor cannot view this account configuration")
    account = (account_loader or _load_account)(account_id)
    if not account:
        raise ConfigDeliveryError("account is unavailable")
    if account_loader is None:
        require_current(ctx, account)
    loaded_id = account.get("id")
    if loaded_id is not None and _positive_account_id(loaded_id) != account_id:
        raise ConfigDeliveryError("loaded account does not match the requested account")
    adapter = await _await(adapter_factory.resolve_account_adapter(account_id))
    if cursor is not None:
        page_method = getattr(adapter, "get_client_configs_page", None)
        if not callable(page_method):
            raise ConfigDeliveryError("this adapter does not expose server-cursor pagination")
        result = await _await(page_method(str(account.get("email", "")), cursor=cursor))
    else:
        result = await _await(adapter.get_client_configs(str(account.get("email", ""))))
    items, next_cursor = _page_result(result)
    if not authorize(ctx, account_id, "view_config"):
        raise PermissionError("actor cannot view this account configuration")
    if account_loader is None:
        require_current(ctx, account)
    if items and account_loader is None:
        import rotation_service
        try:
            with database.get_db() as conn:
                rotation_service.verify_rotated_links(conn, account, [_uri(item) for item in items])
        except rotation_service.RotationError:
            raise ConfigDeliveryError("stale configuration") from None
    if not items and cursor is None and callable(getattr(adapter, 'get_client', None)):
        # Only the first page falls back: an empty later page is the real end of the
        # server cursor, not a panel that failed to enumerate the account.
        lookup = await _await(adapter.get_client(account["email"]))
        client = getattr(lookup, "client", None)
        if (getattr(lookup, "state", None) != "found" or not client
                or client.ref != (account_id,account["panel_id"],account["email"])
                or not _matches_subscription(account_id, client.subscription_id)):
            return dict(account), [], next_cursor
        require_current(ctx, account)
        if not authorize(ctx, account_id, "view_config"):
            raise PermissionError("configuration access changed")
        fallback = _subscription_fallback(account)
        if fallback is not None:
            items = [{**fallback, "subscription_only": True}]
    for item in items:
        _uri(item)
    return dict(account), items, next_cursor


async def _fetch_all(
    account_id: int,
    *,
    adapter_factory: Any,
    account_loader: Callable[[int], Mapping[str, Any] | None] | None,
    authorizer: Callable[[Any, int, str], bool] | None,
    ctx: Any,
) -> tuple[dict[str, Any], list[Any]]:
    """Every config across every adapter page; cursor cycles fail closed."""
    account: dict[str, Any] = {}
    items: list[Any] = []
    cursor: str | None = None
    seen: set[str] = set()
    for _ in range(MAX_CONFIG_PAGES):
        account, page_items, next_cursor = await _fetch(
            account_id, adapter_factory=adapter_factory, account_loader=account_loader,
            authorizer=authorizer, ctx=ctx, cursor=cursor,
        )
        items.extend(item for item in page_items if not _subscription_only(item))
        if not next_cursor:
            return account, items
        if next_cursor in seen:
            raise ConfigDeliveryError("panel configuration cursor cycle")
        seen.add(next_cursor)
        cursor = next_cursor
    raise ConfigDeliveryError("panel configuration pagination exceeds the page limit")


async def show_configs(
    ctx: Any,
    account_id: int,
    *,
    adapter_factory: Any,
    account_loader: Callable[[int], Mapping[str, Any] | None] | None = None,
    authorizer: Callable[[Any, int, str], bool] | None = None,
    cursor: str | None = None,
    message: Any = None,
) -> ConfigPage:
    """Fetch configurations only after ACL; never place a URI in callback data.

    QR buttons carry a short identity bound to this exact account and config,
    page buttons carry a short token bound to this account/actor/cursor, so
    every callback stays within 64 bytes for any account id or cursor.
    """
    account_id = _positive_account_id(account_id)
    _require_private_destination(ctx, message)
    page_token: str | None = None
    offset, qr_only = 0, cursor == 'qr'
    if cursor is not None and str(cursor).startswith("t_"):
        page_token = str(cursor)
        real_cursor, back_callback, offset, qr_only = _resolve_page_token(ctx, account_id, page_token)
    elif cursor is not None and not qr_only:
        # Legacy verbatim cursor from an already-rendered button.
        real_cursor, back_callback = str(cursor), f"v52:cfg:{account_id}"
    else:
        real_cursor, back_callback = None, f"v52:account:{account_id}"
    current_callback = (
        f"v52:cfg:{account_id}" + (f":{page_token}" if page_token else ":qr" if qr_only else "")
    )
    account, items, next_cursor = await _fetch(
        account_id, adapter_factory=adapter_factory, account_loader=account_loader,
        authorizer=authorizer, ctx=ctx, cursor=real_cursor,
    )
    direct_only = len(items) == 1 and _subscription_only(items[0])
    if direct_only:
        items = []
    count = len(items)
    if offset and offset >= count:
        raise ConfigDeliveryError("configuration page changed")
    items = items[offset:offset + 4]
    if qr_only and not page_token:
        page_token = _mint_page_token(ctx, account_id, real_cursor, f"v52:account:{account_id}", qr_only=True)
    rows = []
    for index, item in enumerate(items, start=offset):
        identity = _config_identity(account_id, item)
        callback = f"v52:qr:{account_id}:{identity}"
        if page_token:
            callback += f":{page_token}"
        label = _label(item, index)
        short_label = label if len(label) <= 24 else f"{label[:20]}… {index + 1}"
        rows.append([button(f"{index + 1} · QR · {short_label}", callback)])
        if not qr_only:
            from checkout_ui import reference_copy_row
            uri = _uri(item)
            copy = (reference_copy_row(f"📋 کپی کانفیگ {index + 1}", uri)
                    if len(uri.encode("utf-16-le")) <= 512 else [])
            rows.append(copy or [button(f"📄 فایل کانفیگ {index + 1}",
                                        _config_file_callback(ctx, account_id, identity, page_token))])
    if items:
        if not qr_only and not page_token:
            rows.append(config_rows(account_id)[2])
        all_callback = f"v52:allcfg:{account_id}"
        if page_token:
            all_callback += f":{page_token}"
        rows.append([button("📄 دریافت همه کانفیگ‌ها", all_callback)])
    if offset + len(items) < count or next_cursor:
        more_here = offset + len(items) < count
        token = _mint_page_token(ctx, account_id, real_cursor if more_here else str(next_cursor),
                                 current_callback, offset=offset + len(items) if more_here else 0,
                                 qr_only=qr_only)
        rows.append([button("صفحه بعد", f"v52:cfg:{account_id}:{token}")])
    body_html = "\n\n".join(
        f"{index + 1} · {escape(_label(item, index), quote=True)}\n{render_uri(_uri(item))}"
        for index, item in enumerate(items, start=offset)
    ) or "برای این حساب کانفیگی در دسترس نیست."
    if direct_only:
        body_html = "کانفیگ مستقل دریافت نشد. لینک اشتراک این سرویس را جداگانه باز کنید."
        rows.append([button("لینک اشتراک و QR", f"v52:direct:{account_id}")])
    if items and (qr_only or len(body_html.encode("utf-16-le")) // 2 > 3600):
        names = "\n".join(f"{i + 1} · {escape(_label(item, i))}" for i, item in enumerate(items, offset))
        prompt = ("برای دریافت QR یک کانفیگ را انتخاب کنید." if qr_only else
                  "برای ورود تکی از کپی یا فایل همان کانفیگ و برای ورود گروهی از دریافت همه استفاده کنید.")
        body_html = f"{prompt}\n{names}"
    page = render_page(
        f"کانفیگ‌های {account.get('account_code') or account_id}",
        persona=_persona(ctx),
        parent_callback=back_callback, rows=rows, body_html=body_html,
    )
    result = ConfigPage(account_id, page.text, tuple(items), page.reply_markup, next_cursor)
    if message is not None:
        await _await(message.reply_text(
            result.text, reply_markup=result.reply_markup, parse_mode="HTML", protect_content=account_loader is not None or not shareable_service(ctx, account_id)
        ))
    return result


def _quota_text(account: Mapping[str, Any]) -> str:
    raw = account.get("total_gb")
    try:
        size = float(raw) * 1024 ** 3
    except (ValueError, TypeError, OverflowError):
        return "نامعلوم"
    if isinstance(raw, bool) or not math.isfinite(size) or size < 0:
        return "نامعلوم"
    return _format_bytes(int(size))


def _expiry_text(account: Mapping[str, Any]) -> str:
    raw = account.get("expiry_time")
    if raw == 0 and not isinstance(raw, bool):
        return "نامحدود"
    return _format_epoch(raw) or "نامعلوم"


async def _send_private(ctx, aid, sender, *, account_loader, **kwargs):
    sent = await _await(sender(protect_content=account_loader is not None or not shareable_service(ctx, aid), **kwargs))
    carry_parent(ctx, aid, sent)


async def deliver_config_qr(
    ctx: Any,
    account_id: int,
    index: int | None = None,
    *,
    adapter_factory: Any,
    account_loader: Callable[[int], Mapping[str, Any] | None] | None = None,
    authorizer: Callable[[Any, int, str], bool] | None = None,
    qr_factory: Callable[[str], Any] | None = None,
    message: Any = None,
    config_key: str | None = None,
    page_token: str | None = None,
) -> QRDelivery:
    """Send one exact QR or file. Management stays on the authorized card.

    ``config_key`` selects one exact config of this account across all pages
    and fails closed when it is missing or ambiguous; a legacy positional
    ``index`` from an already-rendered button keeps first-page semantics.
    """
    aid = _positive_account_id(account_id)
    if isinstance(index, bool) or not isinstance(index, int) or index < 0:
        index = -1
    _require_private_destination(ctx, message)
    back_callback = f"v52:cfg:{aid}"
    file_only = bool(page_token and page_token.startswith("f_"))
    if file_only:
        page_token = "t_" + page_token[2:]
    if page_token:
        _resolve_page_token(ctx, aid, str(page_token))
        back_callback = f"v52:cfg:{aid}:{page_token}"
    if config_key:
        account, items = await _fetch_all(
            aid, adapter_factory=adapter_factory, account_loader=account_loader,
            authorizer=authorizer, ctx=ctx,
        )
        matches = [pos for pos, item in enumerate(items)
                   if _config_identity(aid, item) == str(config_key)]
        index = matches[0] if len(matches) == 1 else -1
    else:
        account, items, _ = await _fetch(
            aid, adapter_factory=adapter_factory, account_loader=account_loader,
            authorizer=authorizer, ctx=ctx,
        )
    persona = _persona(ctx)
    page = render_page(
        "QR کانفیگ", "این شماره کانفیگ معتبر نیست؛ فهرست را دوباره باز کنید.",
        persona=persona,
        parent_callback=back_callback,
    )
    if index < 0 or index >= len(items) or _subscription_only(items[index]):
        return QRDelivery(aid, index, None, None, None, page.reply_markup, "invalid_index")

    uri = _uri(items[index])
    rows = []
    ref_line = ""
    actor = _actor_value(ctx, "actor_tg_id") or _actor_value(ctx, "telegram_id")
    if account_loader is None and account.get("owner_tg_id") == actor:
        from account_card_service import owned_purchase
        from checkout_ui import reference_copy_row
        from purchase_references import find, display
        with database.get_db() as conn:
            purchase = owned_purchase(conn, _actor_value(ctx, "bot_id"), aid, actor)
            ref = find(conn, "S", purchase["order_id"]) if purchase else None
        if ref:
            ref_line = f"کد خرید: {display(ref)}\n"
            copy = reference_copy_row("📋 کپی کد خرید", ref)
            if copy:
                rows.append(copy)
    rows.append([button("⚙️ مدیریت سرویس", f"v52:account:{aid}")])
    rows.append([button("⬅️ بازگشت", back_callback), button("🏠 خانه", f"v52:home:{persona}")])
    markup = InlineKeyboardMarkup(rows)
    if file_only:
        if message is not None:
            await _send_private(ctx, aid, message.reply_document, account_loader=account_loader, document=BytesIO(uri.encode()),
                                filename="config.txt", reply_markup=markup, caption=f"کانفیگ {index + 1}")
        return QRDelivery(aid, index, uri, None, None, markup, "document")
    from qrcode.exceptions import DataOverflowError
    try:
        # Version 40-M byte capacity. Some qrcode versions raise ValueError
        # while trying to construct version 41 instead of DataOverflowError.
        if qr_factory is None and len(uri.encode("utf-8")) > 2331:
            raise DataOverflowError
        image = _qr_bytes(uri, qr_factory)
    except DataOverflowError:
        if message is not None:
            await _send_private(ctx, aid, message.reply_document, account_loader=account_loader, document=BytesIO(uri.encode("utf-8")),
                                filename=f"account-{aid}-config.txt", reply_markup=markup,
                                caption="داده از ظرفیت QR بیشتر است؛ کانفیگ کامل در فایل UTF-8 است.")
        return QRDelivery(aid, index, uri, None, None, markup, "document")

    label = escape(str(account.get("account_code") or "سرویس")[:48])
    enabled = account.get("enable")
    status = "فعال" if enabled == 1 else "غیرفعال" if enabled == 0 else "نامعلوم"
    name = escape(_label(items[index], index)[:80])
    heading = f"{ref_line}کانفیگ {index + 1} · {name}"
    caption = (f"{heading}\nحساب: {label}\nآخرین ثبت محلی: {status}\nحجم: {_quota_text(account)}\n"
               f"انقضا: {_expiry_text(account)}\n{render_uri(uri)}")
    if len(caption.encode("utf-16-le")) > 2048:
        caption = heading + "\nبرای ورود به برنامه فایل همین کانفیگ را بگیرید."
        callback = _config_file_callback(ctx, aid, _config_identity(aid, items[index]), page_token)
        markup = InlineKeyboardMarkup([[button("📄 فایل همین کانفیگ", callback)], *rows])
    if message is not None:
        await _send_private(ctx, aid, message.reply_photo, account_loader=account_loader, photo=BytesIO(image), caption=caption,
                            reply_markup=markup, parse_mode="HTML")
    return QRDelivery(aid, index, uri, uri, image, markup, "ok")


async def deliver_all_configs(
    ctx: Any,
    account_id: int,
    *,
    adapter_factory: Any,
    account_loader: Callable[[int], Mapping[str, Any] | None] | None = None,
    authorizer: Callable[[Any, int, str], bool] | None = None,
    message: Any = None,
    page_token: str | None = None,
) -> dict[str, Any]:
    """Send every config from every page; never truncate configuration data."""
    aid = _positive_account_id(account_id)
    _require_private_destination(ctx, message)
    back_callback = f"v52:cfg:{aid}"
    if page_token == "card":
        back_callback = f"v52:account:{aid}"
    elif page_token is not None:
        _resolve_page_token(ctx, aid, page_token)
        back_callback += f":{page_token}"
    account, items = await _fetch_all(
        aid, adapter_factory=adapter_factory, account_loader=account_loader,
        authorizer=authorizer, ctx=ctx,
    )
    payload = ("\n".join(_uri(item) for item in items)).encode("utf-8")
    markup = InlineKeyboardMarkup([[
        button("⬅️ بازگشت", back_callback),
        button("🏠 خانه", f"v52:home:{_persona(ctx)}"),
    ]])
    text = render_uri(payload.decode("utf-8")) if items else ""
    if len(payload) > TELEGRAM_TEXT_LIMIT or len(text.encode("utf-16-le")) // 2 > TELEGRAM_TEXT_LIMIT:
        filename = f"account-{aid}-configs.txt"
        if message is not None:
            await _send_private(ctx, aid, message.reply_document, account_loader=account_loader, document=BytesIO(payload), filename=filename,
                                reply_markup=markup, caption="کانفیگ‌های سرویس")
        return {"status": "document", "payload": payload, "filename": filename,
                "reply_markup": markup}
    if message is not None:
        await _send_private(ctx, aid, message.reply_text, account_loader=account_loader, text=text or "کانفیگی در دسترس نیست.",
                            parse_mode="HTML", reply_markup=markup)
    return {"status": "text", "payload": payload, "text": text, "reply_markup": markup}


__all__ = ["ConfigPage", "QRDelivery", "ConfigDeliveryError",
           "show_configs", "deliver_config_qr", "deliver_all_configs"]
