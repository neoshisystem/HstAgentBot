"""Private, read-before-write selection of one or more default panel inbounds."""
from __future__ import annotations

import asyncio
import json
import secrets
import time
from collections.abc import Mapping

import database
from panel_admin_ui import _parse_inbounds
from ui_v52 import button, render_error, render_page

KEY = "v52_panel_inbound_draft"
TTL = 600
PAGE_SIZE = 12


def _identity(ctx):
    actor, bot = ctx.get("actor_tg_id"), ctx.get("bot_id")
    if (ctx.get("persona") != "admin" or not ctx.get("is_root") or
            type(actor) is not int or actor <= 0 or type(bot) is not int or bot <= 0 or
            ctx.get("chat_type") != "private" or ctx.get("chat_id") != actor):
        raise PermissionError("انتخاب inbound فقط در گفت‌وگوی خصوصی root مجاز است.")
    if not isinstance(ctx.get("user_data"), dict):
        raise ValueError("نشست انتخاب در دسترس نیست.")
    return actor, bot


def invalidate(ctx):
    """Leaving the picker invalidates only this actor/bot's own private draft."""
    try:
        identity = _identity(ctx)
    except (PermissionError, ValueError):
        return
    data = ctx["user_data"]
    draft = data.get(KEY)
    if isinstance(draft, dict) and draft.get("identity") == identity:
        data.pop(KEY, None)


def _error(panel, message):
    return render_error(message, persona="admin", parent_callback=f"v52:panel:{panel}",
                        rows=[[button("شروع دوبارهٔ انتخاب", f"v52:panelinbound:{panel}")]])


def _get_panel(panel_id):
    with database.get_db() as conn:
        return conn.execute(
            "SELECT revision, default_inbound_ids_json FROM panels WHERE id=?",
            (panel_id,)).fetchone()


def _listing(raw, panel):
    if (not isinstance(raw, Mapping) or raw.get("state") != "found" or
            not isinstance(raw.get("inbounds"), list) or type(raw.get("panel_id")) is not int
            or raw["panel_id"] != panel):
        raise ValueError("دریافت فهرست معتبر از پنل ممکن نشد.")
    result = {}
    for item in raw["inbounds"]:
        if not isinstance(item, Mapping):
            raise ValueError("فهرست inbound نامعتبر است.")
        ident = item.get("id")
        if (type(ident) is not int or not 1 <= ident <= 999999999999999999 or
                ident in result or type(item.get("enable")) is not bool):
            raise ValueError("شناسه یا وضعیت inbound نامعتبر است.")
        # Keep only safe, bounded display metadata and the verified enable bit.
        result[ident] = (item["enable"], " ".join(str(item.get("protocol") or "—").split())[:30],
                         " ".join(str(item.get("remark") or "—").split())[:55])
    return result


def _bound(ctx, nonce):
    identity = _identity(ctx)
    draft = ctx["user_data"].get(KEY)
    if (not isinstance(draft, dict) or draft.get("identity") != identity or
            draft.get("nonce") != nonce or draft.get("expires", 0) <= time.monotonic() or
            "items" not in draft):
        raise ValueError("این انتخاب منقضی یا نامعتبر است؛ دوباره از منوی پنل شروع کنید.")
    return draft


def _render(draft):
    nonce = draft["nonce"]
    panel = draft["panel"]
    selected = draft["selected"]
    items = draft["items"]
    keys = sorted(set(items).union(selected))
    page_count = max(1, (len(keys) + PAGE_SIZE - 1) // PAGE_SIZE)
    current = min(draft["page"], page_count - 1)
    draft["page"] = current
    lines = [f"پنل {panel} | صفحه {current + 1} از {page_count}",
             f"تعداد انتخاب‌شده: {len(selected)}",
             "تا زمان تأیید، هیچ تنظیمی ذخیره نمی‌شود.",
             "در صورت انتخاب خالی، ساخت اکانت از اولین inbound فعالِ پیدا‌شده استفاده می‌کند.", ""]
    rows = []
    for ident in keys[current * PAGE_SIZE:(current + 1) * PAGE_SIZE]:
        enabled, protocol, remark = items.get(ident, (False, "—", "دیگر در فهرست نیست"))
        chosen = ident in selected
        lines.append(f"{'✓' if chosen else '○'} {ident} | {protocol} | {remark} | "
                     f"{'فعال' if enabled else 'غیرفعال/ناموجود'}")
        if chosen or enabled:
            op = "del" if chosen else "add"
            rows.append([button(f"{'حذف انتخاب' if chosen else 'انتخاب'} {ident}",
                                f"v52:panelpick:{nonce}:{op}:{ident}")])
    nav = []
    if current:
        nav.append(button("صفحه قبل", f"v52:panelpick:{nonce}:page:{current-1}"))
    if current + 1 < page_count:
        nav.append(button("صفحه بعد", f"v52:panelpick:{nonce}:page:{current+1}"))
    if nav:
        rows.append(nav)
    if all(items.get(ident, (False,))[0] for ident in selected):
        rows.append([button("تأیید و ذخیره" if selected else "تأیید انتخاب خودکار",
                            f"v52:panelpick:{nonce}:save")])
    else:
        lines.append("برای تأیید، انتخاب‌های غیرفعال یا ناموجود را حذف کنید.")
    rows.append([button("لغو و بازگشت", f"v52:panelpick:{nonce}:cancel")])
    return render_page("انتخاب Inbound پیش‌فرض ساخت اکانت", "\n".join(lines),
                       persona="admin", page_kind="form", rows=rows)


async def start(ctx, panel_id, lister):
    identity = _identity(ctx)
    row = _get_panel(panel_id)
    if row is None:
        return _error(panel_id, "پنل موردنظر وجود ندارد.")
    selected = list(_parse_inbounds(row["default_inbound_ids_json"]))
    if any(type(x) is not int or not 1 <= x <= 999999999999999999 for x in selected):
        return _error(panel_id, "تنظیم فعلی شناسهٔ نامعتبر دارد؛ تغییر اعمال نشد.")
    data = ctx["user_data"]
    draft = {"identity": identity, "panel": panel_id, "nonce": secrets.token_hex(8),
             "expires": time.monotonic() + TTL, "revision": row["revision"],
             "old_json": row["default_inbound_ids_json"], "selected": selected, "page": 0}
    data[KEY] = draft
    try:
        items = _listing(await asyncio.to_thread(lister, panel_id), panel_id)
    except ValueError as exc:
        if data.get(KEY) is draft:
            data.pop(KEY, None)
        return _error(panel_id, str(exc))
    if data.get(KEY) is not draft or time.monotonic() >= draft["expires"]:
        return _error(panel_id, "نشست تغییر کرده است؛ دوباره شروع کنید.")
    draft["items"] = items
    return _render(draft)


def legacy(ctx, panel_id):
    _identity(ctx)
    invalidate(ctx)
    return _error(panel_id, "دکمهٔ قدیمی منقضی شده است. برای انتخاب چند inbound دوباره شروع کنید.")


async def action(ctx, nonce, op, value, lister):
    draft = _bound(ctx, nonce)
    data = ctx["user_data"]
    panel, items, selected = draft["panel"], draft["items"], draft["selected"]
    if op == "cancel":
        data.pop(KEY, None)
        return render_page("انتخاب لغو شد", "هیچ تغییری ذخیره نشد.", persona="admin",
                           parent_callback=f"v52:panel:{panel}")
    if op in ("add", "del", "page"):
        if op == "add":
            if value not in items or not items[value][0] or value in selected:
                return _error(panel, "این inbound برای انتخاب معتبر نیست.")
            selected.append(value)
        elif op == "del":
            if value not in selected:
                return _error(panel, "این inbound انتخاب نشده است.")
            selected.remove(value)
        else:
            count = max(1, (len(set(items).union(selected)) + PAGE_SIZE - 1) // PAGE_SIZE)
            if value is None or not 0 <= value < count:
                return _error(panel, "شمارهٔ صفحه نامعتبر است.")
            draft["page"] = value
        draft["nonce"] = secrets.token_hex(8)
        return _render(draft)
    if op != "save" or value is not None:
        return _error(panel, "عملیات نامعتبر است.")
    # Consume this screen before the await, so duplicate taps cannot write.
    # A new picker, navigation or cancellation during discovery invalidates it.
    if any(not items.get(ident, (False,))[0] for ident in selected):
        return _error(panel, "انتخاب غیرفعال یا ناموجود است.")
    draft["nonce"] = secrets.token_hex(8)
    try:
        fresh = _listing(await asyncio.to_thread(lister, panel), panel)
    except ValueError as exc:
        if data.get(KEY) is draft:
            data.pop(KEY, None)
        return _error(panel, str(exc))
    if data.get(KEY) is not draft or time.monotonic() >= draft["expires"]:
        return _error(panel, "نشست تغییر کرده است؛ هیچ تغییری ذخیره نشد.")
    data.pop(KEY, None)
    if any(not fresh.get(ident, (False,))[0] for ident in selected):
        return _error(panel, "فهرست پنل تغییر کرده است؛ هیچ تغییری ذخیره نشد.")
    with database.get_db() as conn:
        changed = conn.execute(
            "UPDATE panels SET default_inbound_ids_json=?, revision=revision+1 "
            "WHERE id=? AND revision=? AND default_inbound_ids_json IS ?",
            (json.dumps(selected), panel, draft["revision"], draft["old_json"])).rowcount
    if changed != 1:
        return _error(panel, "تنظیم پنل تغییر کرده است؛ دوباره شروع کنید.")
    summary = ", ".join(map(str, selected[:30])) if selected else "انتخاب خودکار"
    if len(selected) > 30:
        summary += f" و {len(selected)-30} مورد دیگر"
    return render_page("Inboundهای پیش‌فرض ثبت شدند",
                       "شناسه‌ها: " + summary,
                       persona="admin", page_kind="result", parent_callback=f"v52:panel:{panel}")
