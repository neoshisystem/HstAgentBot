"""Private representative-tree drafts and atomic, actor/bot-bound confirmation."""
import html
import json
import time

import database
import rep_tree_service as tree
import v52_router
from confirmation_service import create_confirmation, consume_confirmation, ConfirmationMismatch, ConfirmationError
from ui_v52 import button, render_page


def _private(ctx):
    if ctx.get("chat_type")!="private" or ctx.get("chat_id")!=ctx.get("actor_tg_id"):
        raise PermissionError("مدیریت نماینده را در گفت‌وگوی خصوصی همان بات انجام دهید.")


def _bot_active(conn,ctx):
    if conn.execute("SELECT 1 FROM bot_registry WHERE bot_id=? AND status='active'",(ctx.get("bot_id"),)).fetchone() is None:
        raise PermissionError("بات جاری فعال و ثبت‌شده نیست؛ از بات مجاز پیش‌نمایش تازه بگیرید.")


def _record(conn,rep_id):
    row=conn.execute("SELECT id,telegram_id,parent_rep_id,tier,billing_mode,credit_limit_toman,is_active,deleted_at "
                     "FROM representatives WHERE id=?",(rep_id,)).fetchone()
    if row is None:
        raise ValueError("نماینده یافت نشد.")
    return dict(row)


def edit(ctx,rep_id):
    _private(ctx)
    tree._require_root(tree._actor(ctx))
    with database.get_db() as conn:
        _bot_active(conn,ctx)
        rep=_record(conn,rep_id)
        state=tree._financial_state(conn,rep_id)
    body=f"نماینده: {rep_id}\nسقف اعتبار: {rep['credit_limit_toman']:,} تومان\nتعهد نیازمند بررسی: {'بله' if state['requires_reconciliation'] else 'خیر'}"
    rows=[[button("تغییر والد",f"v52:reppar:{rep_id}"),button("سقف اعتبار",f"v52:repcredit:{rep_id}")],
          [button("آرشیو نماینده",f"v52:reparch:{rep_id}")],
          [button("زیرنمایندگان",f"v52:subreps:{rep_id}")]]
    return render_page("مدیریت نماینده",body,persona="admin",page_kind="preview",rows=rows,parent_callback="v52:home:admin")


def begin(ctx,action,rep_id,mode=None):
    _private(ctx)
    if action=="create":
        with database.get_db() as conn:
            _bot_active(conn,ctx)
            tree._require_parent(conn,tree._actor(ctx),rep_id)
            tree.validate_parent_change(conn,rep_id)
        if mode not in {"credit","prepaid_wallet"}:
            raise ValueError("مدل مالی معتبر نیست.")
        prompt="کد | نام | شناسهٔ تلگرام | سقف اعتبار را ارسال کنید."
    else:
        tree._require_root(tree._actor(ctx))
        prompt="شناسهٔ والد جدید را ارسال کنید؛ برای ریشه 0 بنویسید." if action=="parent" else "سقف اعتبار به تومان؛ 0 یعنی نامحدود."
    payload={"action":action,"rep_id":rep_id,"mode":mode}
    if action=="archive":
        return preview(ctx,payload,{})
    v52_router.DEFAULT_FSM.set(ctx,"rep_lifecycle",payload=payload,parent_callback=f"v52:subreps:{rep_id}",now=int(time.time()))
    return render_page("اطلاعات نماینده",prompt,persona=ctx["persona"],page_kind="form",rows=[],parent_callback=f"v52:subreps:{rep_id}")


def apply_text(ctx,payload,text):
    _private(ctx)
    try:
        if payload["action"]=="create":
            parts=[p.strip() for p in text.split("|")]
            if len(parts)!=4 or not parts[0] or not parts[1]:
                raise ValueError("چهار بخش کد | نام | شناسه تلگرام | سقف اعتبار لازم است.")
            values={"rep_code":parts[0],"name":parts[1],"telegram_id":int(parts[2]),"credit_limit_toman":int(parts[3])}
        else:
            number=int(text.strip())
            if number<0:
                raise ValueError("عدد نباید منفی باشد.")
            values={"parent_rep_id":number or None} if payload["action"]=="parent" else {"limit":number}
        return preview(ctx,payload,values)
    except Exception:
        v52_router.DEFAULT_FSM.set(ctx,"rep_lifecycle",payload=payload,parent_callback="v52:home:"+ctx["persona"],now=int(time.time()))
        raise


def preview(ctx,payload,values):
    _private(ctx)
    now=int(time.time())
    with database.get_db() as conn,tree._atomic(conn):
        _bot_active(conn,ctx)
        action,rep_id=payload["action"],payload["rep_id"]
        if action=="create":
            tree._require_parent(conn,tree._actor(ctx),rep_id)
            tree.validate_parent_change(conn,rep_id)
            if values["telegram_id"]<=0 or values["credit_limit_toman"]<0:
                raise ValueError("شناسه یا سقف اعتبار معتبر نیست.")
            before=_record(conn,rep_id)
        else:
            tree._require_root(tree._actor(ctx))
            before=_record(conn,rep_id)
            if action=="parent":
                tree.validate_parent_change(conn,values["parent_rep_id"],rep_id)
        data={**payload,"values":values,"before":before}
        confirmation=create_confirmation(conn,actor_tg_id=ctx["actor_tg_id"],bot_id=ctx["bot_id"],
            action="representative.change",target_type="representative",target_id=rep_id,
            expected_revision=1,payload=data,now=now)
    labels={"create":"ساخت زیرنماینده","parent":"تغییر والد","credit":"تغییر سقف اعتبار","archive":"آرشیو نماینده"}
    fields={"rep_code":"کد","name":"نام","telegram_id":"شناسهٔ تلگرام","credit_limit_toman":"سقف اعتبار","limit":"سقف اعتبار","parent_rep_id":"والد جدید"}
    body=f"نماینده/والد: {rep_id}\nعملیات: {labels[action]}\n"+"\n".join(f"{fields[k]}: {v if v is not None else 'ریشه'}" for k,v in values.items())
    if action=="archive":
        with database.get_db() as conn:
            state=tree._financial_state(conn,rep_id)
        body+=f"\nتعهد نیازمند بررسی: {'بله' if state['requires_reconciliation'] else 'خیر'}؛ سوابق و تعهدها حفظ می‌شوند."
    return render_page("تأیید تغییر نماینده",html.escape(body),persona=ctx["persona"],page_kind="preview",
        parent_callback="v52:home:"+ctx["persona"],rows=[[button("تأیید",f"v52:repcf:{confirmation['nonce']}"),button("لغو",confirmation["callback_no"])]])


def confirm(ctx,nonce):
    _private(ctx)
    now=int(time.time())
    with database.get_db() as conn,tree._atomic(conn):
        _bot_active(conn,ctx)
        row=conn.execute("SELECT payload_json,target_id FROM action_confirmations WHERE nonce=? AND action='representative.change'",(nonce,)).fetchone()
        if row is None:
            raise ValueError("تأیید نماینده یافت نشد.")
        data=json.loads(row[0])
        try:
            consumed=consume_confirmation(conn,nonce=nonce,actor_tg_id=ctx["actor_tg_id"],bot_id=ctx["bot_id"],
                action="representative.change",target_type="representative",target_id=row[1],expected_revision=1,now=now)
        except ConfirmationMismatch as exc:
            raise PermissionError("این تأیید برای شخص و بات جاری مجاز نیست.") from exc
        except ConfirmationError as exc:
            raise ValueError("تأیید لغو شده یا مهلتش تمام شده است؛ پیش‌نمایش تازه بگیرید.") from exc
        if consumed["replayed"]:
            body="این تغییر قبلاً ثبت شده است."
        else:
            action,rep_id,values=data["action"],data["rep_id"],data["values"]
            if _record(conn,rep_id)!=data["before"]:
                raise ValueError("اطلاعات نماینده تغییر کرده است؛ پیش‌نمایش تازه بگیرید.")
            if action=="create":
                result=tree.create_sub_rep(ctx,rep_id,billing_mode=data["mode"],conn=conn,**values)
            elif action=="parent":
                tree._require_root(tree._actor(ctx))
                rep=_record(conn,rep_id)
                row_rep=conn.execute("SELECT rep_code,name,scope_filter FROM representatives WHERE id=?",(rep_id,)).fetchone()
                result=tree.promote_actor(ctx,rep["telegram_id"],rep_code=row_rep[0],name=row_rep[1],scope_filter=row_rep[2],
                                          parent_rep_id=values["parent_rep_id"],conn=conn)
            elif action=="credit":
                result=tree.update_credit_limit(ctx,rep_id,values["limit"],conn=conn)
            elif action=="archive":
                result=tree.soft_delete_rep(ctx,rep_id,conn=conn)
            else:
                raise ValueError("عملیات نماینده معتبر نیست.")
            conn.execute("UPDATE action_confirmations SET operation_id=? WHERE nonce=?",(f"rep:{result['rep_id']}",nonce))
            body=f"تغییر نمایندهٔ {result['rep_id']} ثبت شد."
            if action=="archive":
                body+=f"\nتعهد نیازمند بررسی: {'بله' if result['unresolved_financial']['requires_reconciliation'] else 'خیر'}"
    return render_page("نتیجهٔ مدیریت نماینده",body,persona=ctx["persona"],page_kind="preview",rows=[],parent_callback="v52:home:"+ctx["persona"])
