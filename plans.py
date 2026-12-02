"""Planos Free x Premium: cotas diárias, limites por plano, textos de venda e link de assinatura (Stars)."""
import time
from datetime import timedelta

import requests
from telebot import types

import i18n
from config import ADMIN_IDS, BOT_TOKEN, SUPPORT_CONTACT, TZ_OFFSET_HOURS, log
from core import db, esc, tr, ui_send

FREE_MAX_HEIGHT = 480
SUB_PERIOD = 30 * 24 * 3600  # o Telegram só aceita assinaturas de 30 dias


def enabled() -> bool:
    return db.get_bool("monetization")


def is_admin(uid) -> bool:
    return uid in ADMIN_IDS


def is_premium(uid) -> bool:
    return is_admin(uid) or db.is_premium(uid)


def daily_limit(uid):
    """None = sem limite."""
    if not enabled() or is_admin(uid):
        return None
    if db.is_premium(uid):
        return db.get_int("premium_cap", 100) or None   # 0 = sem teto
    return db.get_int("free_daily_limit", 10)


def check_quota(uid):
    """(pode_baixar, usados_hoje, limite|None)"""
    lim = daily_limit(uid)
    used = db.usage_today(uid)
    return (lim is None or used < lim), used, lim


def max_height(uid):
    """Altura máxima do YouTube no plano (None = sem limite)."""
    return None if (not enabled() or is_premium(uid)) else FREE_MAX_HEIGHT


def can_playlist(uid) -> bool:
    return (not enabled()) or is_premium(uid)


def queue_max(uid) -> int:
    key = "premium_queue" if (not enabled() or is_premium(uid)) else "free_queue"
    return db.get_int(key, 1)


# ── link de assinatura (Telegram Stars) ───────────────────────────────────────
_links = {}  # (preço, idioma) -> (url, timestamp)


def tg_call(method: str, payload: dict) -> dict:
    try:
        r = requests.post(f"https://api.telegram.org/bot{BOT_TOKEN}/{method}", json=payload, timeout=20)
        return r.json()
    except (requests.RequestException, ValueError) as e:
        return {"ok": False, "description": str(e)}


def invoice_link(lang: str = "pt"):
    """Link da assinatura mensal em Stars no idioma do usuário (cache de 1h; refeito se o preço mudar)."""
    price = db.get_int("premium_price", 100)
    key = (price, lang)
    hit = _links.get(key)
    if hit and time.time() - hit[1] < 3600:
        return hit[0]
    j = tg_call("createInvoiceLink", {
        "title": i18n.t(lang, "inv_title"),
        "description": i18n.t(lang, "inv_desc"),
        "payload": f"premium:{price}",
        "currency": "XTR",
        "prices": [{"label": i18n.t(lang, "inv_label"), "amount": price}],
        "subscription_period": SUB_PERIOD,
    })
    if j.get("ok"):
        _links[key] = (j["result"], time.time())
        return j["result"]
    log.warning("createInvoiceLink falhou: %s", j.get("description"))
    return None


def offer_kb(uid):
    price = db.get_int("premium_price", 100)
    link = invoice_link(i18n.lang_of(uid))
    kb = types.InlineKeyboardMarkup()
    if link:
        kb.add(types.InlineKeyboardButton(tr(uid, "btn_subscribe", price=price), url=link))
    else:
        kb.add(types.InlineKeyboardButton(tr(uid, "btn_view_premium"), callback_data="pm:plans"))
    return kb


# ── textos ────────────────────────────────────────────────────────────────────
def local(dt):
    return dt + timedelta(hours=TZ_OFFSET_HOURS)


def limit_text(uid, used, lim, premium) -> str:
    return tr(uid, "limit_premium" if premium else "limit_free", used=used, lim=lim)


def playlist_upsell(uid) -> str:
    return tr(uid, "playlist_upsell")


def queue_full_text(uid) -> str:
    return tr(uid, "queue_full")


def premium_text(user) -> str:
    uid = user.id
    price = db.get_int("premium_price", 100)
    used = db.usage_today(uid)
    if is_admin(uid):
        return tr(uid, "prem_admin")
    if db.is_premium(uid):
        until = local(db.premium_until(uid))
        return tr(uid, "prem_active", until=f"{until:%d/%m/%Y %H:%M}", used=used, cap=db.get_int("premium_cap", 100))
    lim = db.get_int("free_daily_limit", 10)
    today = tr(uid, "today_line", used=used, lim=lim) if enabled() else ""
    return tr(uid, "prem_offer", price=price, lim=lim, fq=db.get_int("free_queue", 1),
              pq=db.get_int("premium_queue", 10), today=today)


def premium_screen(chat_id, user):
    if not enabled():  # sistema de assinatura desligado: tudo liberado
        return ui_send(chat_id, tr(user.id, "prem_off"))
    kb = None if is_premium(user.id) else offer_kb(user.id)
    return ui_send(chat_id, premium_text(user), reply_markup=kb)


def support_text(user) -> str:
    return tr(user.id, "support", contact=esc(SUPPORT_CONTACT), uid=user.id)
