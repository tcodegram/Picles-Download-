"""Comandos públicos: /start, /help, /id, /premium, /language, /paysupport."""
import mtproto
import plans
from core import allow_user, bot, db, display_name, esc, safe_delete, tr, ui_send
from platforms import PLATFORMS


LINE = "◆ ━━━━━━━━❪✪❫━━━━━━━━ ◆"


def account_card(user) -> str:
    """Cartão com os dados da conta no topo do menu: usuário, ID, plano e uso."""
    uid = user.id
    who = f"@{user.username}" if getattr(user, "username", None) else display_name(user)
    if plans.is_admin(uid):
        plan = tr(uid, "plan_admin")
    elif not plans.enabled():
        plan = tr(uid, "plan_open")
    elif db.is_premium(uid):
        plan = tr(uid, "plan_premium", until=f"{plans.local(db.premium_until(uid)):%d/%m/%Y}")
    else:
        plan = tr(uid, "plan_free")
    used, lim = db.usage_today(uid), plans.daily_limit(uid)
    today = tr(uid, "acct_today", used=used, lim=lim) if lim else tr(uid, "acct_today_open", used=used)
    return "\n".join([LINE, tr(uid, "acct_user", user=esc(who)), tr(uid, "acct_id", uid=uid),
                      tr(uid, "acct_plan", plan=plan), today,
                      tr(uid, "acct_total", total=db.user_downloads(uid)), LINE])


def welcome_text(user) -> str:
    features = "\n".join(tr(user, f"feat_{k}") for k in ("instagram", "tiktok", "facebook", "pinterest", "youtube", "spotify"))
    big = tr(user, "big_mt" if mtproto.available() else "big_parts")
    free = tr(user, "welcome_free", n=db.get_int("free_daily_limit", 10)) if plans.enabled() else tr(user, "welcome_open")
    return account_card(user) + "\n" + tr(user, "welcome", name=esc(display_name(user)), features=features, big=big, free=free)


@bot.message_handler(commands=["start", "help", "ajuda"])
def cmd_start(m):
    if m.chat.type != "private" or not allow_user(m.from_user):
        return
    ui_send(m.chat.id, welcome_text(m.from_user))
    safe_delete(m.chat.id, m.message_id)


@bot.message_handler(commands=["id"])
def cmd_id(m):
    if m.chat.type == "private":
        bot.send_message(m.chat.id, f"🆔 <code>{m.from_user.id}</code>")


@bot.message_handler(commands=["premium", "plano"])
def cmd_premium(m):
    if m.chat.type != "private" or not allow_user(m.from_user):
        return
    plans.premium_screen(m.chat.id, m.from_user)
    safe_delete(m.chat.id, m.message_id)


@bot.message_handler(commands=["paysupport"])
def cmd_paysupport(m):
    if m.chat.type != "private" or not allow_user(m.from_user):
        return
    ui_send(m.chat.id, plans.support_text(m.from_user))
    safe_delete(m.chat.id, m.message_id)


@bot.message_handler(commands=["language", "idioma"])
def cmd_language(m):
    if m.chat.type != "private" or not allow_user(m.from_user):
        return
    from flows import language_kb
    ui_send(m.chat.id, tr(m.from_user, "lang_pick"), reply_markup=language_kb(m.from_user.id))
    safe_delete(m.chat.id, m.message_id)


@bot.message_handler(commands=["channels", "canais"])
def cmd_channels(m):
    if m.chat.type != "private" or not allow_user(m.from_user):
        return
    import channels
    channels.screen(m.chat.id, m.from_user)
    safe_delete(m.chat.id, m.message_id)
