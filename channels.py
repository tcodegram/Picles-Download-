"""Canais vinculados: o usuário adiciona o bot como administrador do canal e escolhe o destino das playlists."""
import re
import threading
import time

from telebot import types

from core import bot, db, esc, log, tr, ui_done, ui_edit, ui_send

MAX_CHANNELS = 5
_awaiting = {}  # user_id -> instante em que pediu para vincular
_me = {"id": None}
_lock = threading.Lock()


def bot_id() -> int:
    if _me["id"] is None:
        _me["id"] = bot.get_me().id
    return _me["id"]


def check_post_access(chat_id, user_id=None):
    """(ok, chave_do_erro). O bot precisa ser admin com permissão de publicar; o usuário precisa ser admin do canal."""
    try:
        m = bot.get_chat_member(chat_id, bot_id())
    except Exception as e:  # noqa
        log.info("get_chat_member(bot) %s: %s", chat_id, e)
        return False, "ch_bot_not_admin"
    if m.status not in ("administrator", "creator"):
        return False, "ch_bot_not_admin"
    if m.status == "administrator" and getattr(m, "can_post_messages", True) is False:
        return False, "ch_bot_not_admin"
    if user_id is not None:
        try:
            um = bot.get_chat_member(chat_id, user_id)
        except Exception:  # noqa
            return False, "ch_user_not_admin"
        if um.status not in ("administrator", "creator"):
            return False, "ch_user_not_admin"
    return True, None


def screen(chat_id, user):
    chans = db.list_channels(user.id)
    kb = types.InlineKeyboardMarkup()
    for c in chans:
        kb.add(types.InlineKeyboardButton(tr(user, "ch_remove", title=c["title"][:30]), callback_data=f"ch:del:{c['chat_id']}"))
    kb.add(types.InlineKeyboardButton(tr(user, "ch_add"), callback_data="ch:add"))
    if chans:
        lst = "\n".join(f"• {esc(c['title'])}" + (f" (@{c['username']})" if c["username"] else "") for c in chans)
        text = tr(user, "ch_list", list=lst)
    else:
        text = tr(user, "ch_empty")
    return ui_send(chat_id, text, reply_markup=kb)


def _identify(m):
    """Descobre o canal a partir de uma mensagem encaminhada, @usuario, link t.me ou ID numérico."""
    fo = getattr(m, "forward_origin", None)
    chat = getattr(fo, "chat", None) if fo else None
    chat = chat or getattr(m, "forward_from_chat", None)
    if chat:
        return chat
    text = (getattr(m, "text", None) or "").strip()
    ident = None
    if re.fullmatch(r"-100\d{5,}", text):
        ident = int(text)
    else:
        mm = re.search(r"(?:t\.me/|@)([A-Za-z][\w]{3,})", text)
        if mm:
            ident = "@" + mm.group(1)
    if ident is None:
        return None
    try:
        return bot.get_chat(ident)
    except Exception as e:  # noqa
        log.info("get_chat(%s): %s", ident, e)
        return None


@bot.message_handler(func=lambda m: m.chat.type == "private" and m.from_user.id in _awaiting,
                     content_types=["text", "photo", "video", "audio", "document", "animation", "voice", "video_note"])
def on_link_message(m):
    uid, chat_id = m.from_user.id, m.chat.id
    if (m.text or "").startswith("/"):
        _awaiting.pop(uid, None)  # outro comando cancela a vinculação
        return
    chat = _identify(m)
    if chat is None:
        ui_send(chat_id, tr(uid, "ch_not_found"), clear=False)
        return
    if getattr(chat, "type", "") != "channel":
        ui_send(chat_id, tr(uid, "ch_not_channel"), clear=False)
        return
    if len(db.list_channels(uid)) >= MAX_CHANNELS and chat.id not in {c["chat_id"] for c in db.list_channels(uid)}:
        ui_send(chat_id, tr(uid, "ch_limit", n=MAX_CHANNELS), clear=False)
        return
    ok, err = check_post_access(chat.id, uid)
    if not ok:
        ui_send(chat_id, tr(uid, err), clear=False)
        return
    db.add_channel(uid, chat.id, getattr(chat, "title", None) or str(chat.id), getattr(chat, "username", None))
    _awaiting.pop(uid, None)
    ui_send(chat_id, tr(uid, "ch_linked", title=esc(getattr(chat, "title", None) or str(chat.id))))
    screen(chat_id, m.from_user)


def on_callback(c):
    """Botões ch:add | ch:del:ID | ch:cancel"""
    uid, chat_id = c.from_user.id, c.message.chat.id
    parts = c.data.split(":")
    act = parts[1] if len(parts) > 1 else ""
    if act == "add":
        if len(db.list_channels(uid)) >= MAX_CHANNELS:
            return bot.answer_callback_query(c.id, tr(uid, "ch_limit", n=MAX_CHANNELS), show_alert=True)
        _awaiting[uid] = time.time()
        bot.answer_callback_query(c.id)
        kb = types.InlineKeyboardMarkup().add(types.InlineKeyboardButton(tr(uid, "cancel"), callback_data="ch:cancel"))
        ui_edit(chat_id, c.message.message_id, tr(uid, "ch_prompt"), reply_markup=kb)
    elif act == "del" and len(parts) > 2:
        db.remove_channel(uid, int(parts[2]))
        bot.answer_callback_query(c.id, tr(uid, "ch_removed"))
        ui_done(chat_id, c.message.message_id)
        screen(chat_id, c.from_user)
    else:  # cancel
        _awaiting.pop(uid, None)
        bot.answer_callback_query(c.id)
        ui_done(chat_id, c.message.message_id)
