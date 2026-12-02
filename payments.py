"""Pagamentos com Telegram Stars: pré-checkout, confirmação, renovações e reembolso."""
from datetime import datetime, timedelta

import plans
from core import allow_user, bot, db, esc, log, notify_admins, tr, user_tag
from database import utcnow


@bot.pre_checkout_query_handler(func=lambda q: True)
def on_pre_checkout(q):
    ok = (q.currency == "XTR" and str(q.invoice_payload).startswith("premium:") and plans.enabled()
          and not db.is_banned(q.from_user.id))
    try:
        bot.answer_pre_checkout_query(q.id, ok=ok, error_message=None if ok else tr(q.from_user.id, "sub_disabled"))
    except Exception as e:  # noqa
        log.warning("pre_checkout: %s", e)


@bot.message_handler(content_types=["successful_payment"])
def on_paid(m):
    sp, u = m.successful_payment, m.from_user
    allow_user(u)
    if sp.currency != "XTR":
        return
    exp_ts = getattr(sp, "subscription_expiration_date", None)
    recurring = bool(getattr(sp, "is_recurring", False) or getattr(sp, "is_first_recurring", False))
    renewal = bool(getattr(sp, "is_recurring", False)) and not bool(getattr(sp, "is_first_recurring", False))
    now = utcnow()
    current = db.premium_until(u.id)
    if exp_ts:
        until = datetime.utcfromtimestamp(int(exp_ts))
    else:
        until = max(now, current or now) + timedelta(days=30)
    if not db.record_payment(u.id, sp.telegram_payment_charge_id, sp.total_amount, sp.currency,
                             sp.invoice_payload, recurring, until):
        return  # evento repetido
    db.grant_premium(u.id, until, "stars")
    shown = plans.local(until)
    try:
        bot.send_message(u.id, tr(u.id, "paid_renewed" if renewal else "paid_activated", until=f"{shown:%d/%m/%Y %H:%M}"))
    except Exception as e:  # noqa
        log.warning("aviso de pagamento: %s", e)
    notify_admins(f"💰 <b>{'Renovação' if renewal else 'Nova assinatura'}</b> • {sp.total_amount} Stars\n"
                  f"👤 {user_tag(u)}\n📅 até {shown:%d/%m/%Y}")


def refund_last(user_id: int):
    """Reembolsa a última cobrança em Stars e encerra o Premium. Retorna (ok, mensagem)."""
    p = db.last_payment(user_id)
    if not p:
        return False, "Nenhuma cobrança a reembolsar."
    j = plans.tg_call("refundStarPayment", {"user_id": user_id, "telegram_payment_charge_id": p["charge_id"]})
    if not j.get("ok"):
        return False, str(j.get("description", "erro desconhecido"))[:200]
    db.mark_refunded(p["charge_id"])
    db.revoke_premium(user_id)
    # evita nova cobrança automática (melhor esforço)
    plans.tg_call("editUserStarSubscription",
                  {"user_id": user_id, "telegram_payment_charge_id": p["charge_id"], "is_canceled": True})
    return True, f"{p['amount']} Stars reembolsadas."
