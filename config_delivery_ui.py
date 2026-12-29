"""ACL-first configuration display, exact-URI QR delivery and UTF-8 exports."""
from __future__ import annotations

import hashlib
import inspect
from dataclasses import dataclass
from io import BytesIO
from html import escape
from typing import Any, Callable, Mapping

import access_service
import database
import qrcode
import re

from telegram import InlineKeyboardMarkup

from ui_v52 import button, persona_name, render_page, render_uri

from account_card_service import _format_bytes, _format_epoch, require_current

TELEGRAM_TEXT_LIMIT = 3800
MAX_CONFIG_PAGES = 100

# Short page tokens keep callback_data within Telegram's 64-byte limit even for
# an 18-digit account id plus a long/opaque adapter cursor. A token is bound to
# one account, one actor, one cursor and one back target; unknown, expired or
# cross-account tokens fail closed. The registry is process-local: after a
# restart an old page button fails closed and the user reopens page one.
_PAGE_TOKENS: dict[str, tuple[int, str, str, str]] = {}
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
    return str(value or f"کانفیگ {index + 1}")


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
    identity = str(node_key) if node_key else _uri(node)
    return hashlib.sha256(f"{account_id}\0{identity}".encode("utf-8")).hexdigest()[:16]


def _mint_page_token(ctx: Any, account_id: int, cursor: str, back_callback: str) -> str:
    digest = hashlib.sha256(
        f"{account_id}\0{_actor_key(ctx)}\0{cursor}\0{back_callback}".encode("utf-8")
    ).hexdigest()[:16]
    token = f"t_{digest}"
    _PAGE_TOKENS[token] = (account_id, _actor_key(ctx), str(cursor), back_callback)
    while len(_PAGE_TOKENS) > _PAGE_TOKEN_LIMIT:
        _PAGE_TOKENS.pop(next(iter(_PAGE_TOKENS)))
    return token


def _resolve_page_token(ctx: Any, account_id: int, token: str) -> tuple[str, str]:
    entry = _PAGE_TOKENS.get(str(token))
    if entry is None or entry[0] != account_id or entry[1] != _actor_key(ctx):
        raise ConfigDeliveryError("configuration page expired or does not belong to this account")
    return entry[2], entry[3]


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


async def direct_subscription(ctx, aid, *, adapter_factory, message):
    """Resolve only the linked panel host and the currently verified subscription."""
    from sub_manager import get_subscription_url
    _require_private_destination(ctx, message)
    def check(account):
        if not account or not access_service.authorize_account(ctx, aid, "view_config"):
            raise PermissionError("private service access required")
        require_current(ctx, account)

    account = _load_account(aid)
    check(account)
    adapter = await _await(adapter_factory.resolve_account_adapter(aid))
    lookup = await _await(adapter.get_client(account["email"]))
    client = getattr(lookup, "client", None)
    if (getattr(lookup, "state", None) != "found"
            or getattr(client, "ref", None) != (aid,account["panel_id"],account["email"])
            or not client.subscription_id or database.read_account_sub_id(aid) != client.subscription_id):
        raise ConfigDeliveryError("subscription binding unavailable")
    url = get_subscription_url(client.subscription_id, account_ref=account)
    if not url:
        raise ConfigDeliveryError("subscription domain unavailable")
    check(account)
    page = render_page("اشتراک مستقیم سرویس", persona=_persona(ctx), body_html=render_uri(url),
                       rows=[], parent_callback=f"v52:account:{aid}")
    await message.reply_photo(photo=BytesIO(_qr_bytes(url)), caption="QR اشتراک همین سرویس",
                              reply_markup=page.reply_markup, protect_content=True)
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
    if not items and cursor is None and callable(getattr(adapter, 'get_client', None)):
        # Only the first page falls back: an empty later page is the real end of the
        # server cursor, not a panel that failed to enumerate the account.
        lookup = await _await(adapter.get_client(account["email"]))
        client = getattr(lookup, "client", None)
        if (getattr(lookup, "state", None) != "found" or not client
                or client.ref != (account_id,account["panel_id"],account["email"])
                or not client.subscription_id or database.read_account_sub_id(account_id) != client.subscription_id):
            return dict(account), [], next_cursor
        require_current(ctx, account)
        if not authorize(ctx, account_id, "view_config"):
            raise PermissionError("configuration access changed")
        fallback = _subscription_fallback(account)
        if fallback is not None:
            items = [fallback]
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
        items.extend(page_items)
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
    if cursor is not None and str(cursor).startswith("t_"):
        page_token = str(cursor)
        real_cursor, back_callback = _resolve_page_token(ctx, account_id, page_token)
    elif cursor is not None:
        # Legacy verbatim cursor from an already-rendered button.
        real_cursor, back_callback = str(cursor), f"v52:cfg:{account_id}"
    else:
        real_cursor, back_callback = None, f"v52:account:{account_id}"
    current_callback = (
        f"v52:cfg:{account_id}:{page_token}" if page_token else f"v52:cfg:{account_id}"
    )
    account, items, next_cursor = await _fetch(
        account_id, adapter_factory=adapter_factory, account_loader=account_loader,
        authorizer=authorizer, ctx=ctx, cursor=real_cursor,
    )
    rows = []
    for index, item in enumerate(items):
        identity = _config_identity(account_id, item)
        callback = f"v52:qr:{account_id}:{identity}"
        if page_token:
            callback += f":{page_token}"
        label = _label(item, index)
        short_label = label if len(label) <= 24 else f"{label[:20]}… {index + 1}"
        rows.append([button(f"QR · {short_label}", callback)])
    if items:
        all_callback = f"v52:allcfg:{account_id}"
        if page_token:
            all_callback += f":{page_token}"
        rows.append([button("دریافت همه کانفیگ‌ها", all_callback)])
    if next_cursor:
        token = _mint_page_token(ctx, account_id, str(next_cursor), current_callback)
        rows.append([button("صفحه بعد", f"v52:cfg:{account_id}:{token}")])
    body_html = "\n\n".join(
        f"{escape(_label(item, index), quote=True)}\n{render_uri(_uri(item))}"
        for index, item in enumerate(items)
    ) or "برای این حساب کانفیگی در دسترس نیست."
    page = render_page(
        f"کانفیگ‌های {account.get('account_code') or account_id}",
        persona=_persona(ctx),
        parent_callback=back_callback, rows=rows, body_html=body_html,
    )
    result = ConfigPage(account_id, page.text, tuple(items), page.reply_markup, next_cursor)
    if message is not None:
        await _await(message.reply_text(
            result.text, reply_markup=result.reply_markup, parse_mode="HTML"
        ))
    return result


def _escape_markdown_v2(text: str) -> str:
    """Escape MarkdownV2 special characters outside triple-backtick code blocks."""
    parts = re.split(r'(```)', text)
    escaped: list[str] = []
    inside_code = False
    special = r'_*[]()~`>#+-=|{}.!'
    for part in parts:
        if part == '```':
            escaped.append(part)
            inside_code = not inside_code
        elif inside_code:
            escaped.append(part)
        else:
            result = []
            for ch in part:
                if ch in special:
                    result.append('\\' + ch)
                else:
                    result.append(ch)
            escaped.append(''.join(result))
    return ''.join(escaped)


def _account_status_text(account: Mapping[str, Any]) -> str:
    enable = account.get("enable")
    return "فعال" if enable else "غیرفعال"


def _quota_text(account: Mapping[str, Any]) -> str:
    total_gb = account.get("total_gb")
    if total_gb is None:
        return "نامعلوم"
    return _format_bytes(int(float(total_gb) * 1024 ** 3))


def _expiry_text(account: Mapping[str, Any]) -> str:
    raw = account.get("expiry_time")
    if raw is None:
        return "نامعلوم"
    epoch = int(raw)
    if epoch < 1_000_000_000:
        return "نامحدود"
    formatted = _format_epoch(epoch)
    return formatted if formatted else "نامعلوم"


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
    """Build a unified photo message with QR code, account info, config code block and self-service buttons.

    ``config_key`` selects one exact config of this account across all pages
    and fails closed when it is missing or ambiguous; a legacy positional
    ``index`` from an already-rendered button keeps first-page semantics.
    """
    aid = _positive_account_id(account_id)
    if isinstance(index, bool) or not isinstance(index, int) or index < 0:
        index = -1
    _require_private_destination(ctx, message)
    back_callback = f"v52:cfg:{aid}"
    if page_token:
        try:
            _resolve_page_token(ctx, aid, str(page_token))
            back_callback = f"v52:cfg:{aid}:{page_token}"
        except ConfigDeliveryError:
            back_callback = f"v52:cfg:{aid}"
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
    if index < 0 or index >= len(items):
        return QRDelivery(aid, index, None, None, None, page.reply_markup, "invalid_index")

    uri = _uri(items[index])
    from qrcode.exceptions import DataOverflowError
    try:
        image = _qr_bytes(uri, qr_factory)
    except DataOverflowError:
        if message is not None:
            await _await(message.reply_document(
                document=BytesIO(uri.encode("utf-8")), filename=f"account-{aid}-config.txt",
                caption="داده از ظرفیت QR بیشتر است؛ کانفیگ کامل در فایل UTF-8 تحویل شد."))
        return QRDelivery(aid, index, uri, None, None, page.reply_markup, "document")

    # --- Caption (MarkdownV2) ---
    label = account.get("account_code") or f"#{aid}"
    status = _account_status_text(account)
    quota = _quota_text(account)
    expiry = _expiry_text(account)
    raw_caption = (
        f"*حساب:* {label}\n"
        f"*وضعیت:* {status}\n"
        f"*حجم:* {quota}\n"
        f"*انقضا:* {expiry}\n\n"
        f"کانفیگ {index + 1}:\n"
        f"```\n{uri}\n```"
    )
    authorize = authorizer or access_service.authorize_account
    can_renew = authorize(ctx, aid, "renew")
    if not can_renew:
        raw_caption += "\nتمدید این حساب از این چت در دسترس نیست."
    caption = _escape_markdown_v2(raw_caption)
    long_caption = len(caption.encode("utf-16-le")) // 2 > 1024
    if long_caption:
        caption = "QR کانفیگ؛ متن کامل در فایل UTF-8 پیوست ارسال می‌شود."

    # --- Inline buttons ---
    rows: list[list[Any]] = [
        [button("🔄 تغییر UUID", f"v52:rotate:cred:{aid}")],
        [button("🔄 بازنشانی لینک", f"v52:rotate:sub:{aid}")],
    ]
    if can_renew:
        rows.append([button("تمدید سرویس", f"v52:renew:{aid}")])
    rows.append([button("⬅️ بازگشت", back_callback), button("🏠 خانه", f"v52:home:{persona}")])
    markup = InlineKeyboardMarkup(rows)
    result = QRDelivery(aid, index, uri, uri, image, markup, "ok")

    if message is not None:
        await _await(message.reply_photo(
            photo=BytesIO(image), caption=caption,
            reply_markup=markup, parse_mode="MarkdownV2",
        ))
        if long_caption:
            await _await(message.reply_document(document=BytesIO(uri.encode("utf-8")),
                filename=f"account-{aid}-config.txt"))
    return result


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
    if page_token is not None:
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
    if len(payload) > TELEGRAM_TEXT_LIMIT:
        document = BytesIO(payload)
        filename = f"account-{aid}-configs.txt"
        if message is not None:
            await _await(message.reply_document(
                document=document, filename=filename, reply_markup=markup,
                caption=f"کانفیگ‌های {escape(str(account.get('account_code') or aid))}",
            ))
        return {"status": "document", "payload": payload, "filename": filename,
                "reply_markup": markup}
    text = "\n\n".join(render_uri(_uri(item)) for item in items)
    if message is not None:
        await _await(message.reply_text(
            text or "کانفیگی در دسترس نیست.", parse_mode="HTML", reply_markup=markup))
    return {"status": "text", "payload": payload, "text": text, "reply_markup": markup}


__all__ = ["ConfigPage", "QRDelivery", "ConfigDeliveryError",
           "show_configs", "deliver_config_qr", "deliver_all_configs"]
