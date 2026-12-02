"""Núcleo: instância do bot, banco, chat limpo, sessões, canal de log e notificações."""
import html
import threading
import time
import uuid

import telebot
from telebot import apihelper, types
from telebot.apihelper import ApiTelegramException

from config import ADMIN_IDS, BOT_TOKEN, DB_PATH, LOG_CHANNEL_ID, log
import i18n
from database import DB

apihelper.CONNECT_TIMEOUT = 30
apihelper.READ_TIMEOUT = 600
apihelper.RETRY_ON_ERROR = True

bot = telebot.TeleBot(BOT_TOKEN, parse_mode="HTML", threaded=True, num_threads=8)
db = DB(DB_PATH)
i18n.bind(db)
tr = i18n.tr
esc = html.escape


_bot_user = {"name": None}


def bot_username() -> str:
    """@usuario do próprio bot (sem o @); vazio se não der para consultar."""
    if _bot_user["name"] is None:
        try:
            _bot_user["name"] = bot.get_me().username or ""
        except Exception:  # noqa
            return ""
    return _bot_user["name"]


# ── chat limpo ────────────────────────────────────────────────────────────────
_ui_lock = threading.Lock()
_ui = {}  # chat_id -> [message_id]


def ui_track(chat_id, mid):
    with _ui_lock:
        _ui.setdefault(chat_id, []).append(mid)


def safe_delete(chat_id, mid):
    try:
        bot.delete_message(chat_id, mid)
    except Exception:
        pass


_protected = {}  # chat_id -> {message_id}: itens na fila, menus aguardando escolha, jobs em andamento


def ui_protect(chat_id, mid):
    with _ui_lock:
        _protected.setdefault(chat_id, set()).add(mid)


def ui_unprotect(chat_id, mid):
    with _ui_lock:
        _protected.get(chat_id, set()).discard(mid)


def ui_clear(chat_id):
    """Apaga as mensagens de interface, menos as protegidas (fila, menus pendentes, job rodando)."""
    with _ui_lock:
        prot = _protected.get(chat_id, set())
        all_ids = _ui.get(chat_id, [])
        ids = [m for m in all_ids if m not in prot]
        _ui[chat_id] = [m for m in all_ids if m in prot]
    for mid in ids:
        safe_delete(chat_id, mid)


def ui_done(chat_id, mid):
    """Apaga só a mensagem de status de um job concluído."""
    with _ui_lock:
        _protected.get(chat_id, set()).discard(mid)
        if mid in _ui.get(chat_id, []):
            _ui[chat_id].remove(mid)
    safe_delete(chat_id, mid)


def ui_send(chat_id, text, clear=True, **kw):
    """Envia mensagem de interface (apaga as anteriores para manter o chat limpo)."""
    if clear:
        ui_clear(chat_id)
    msg = bot.send_message(chat_id, text, **kw)
    ui_track(chat_id, msg.message_id)
    return msg


def ui_edit(chat_id, mid, text, **kw):
    try:
        bot.edit_message_text(text, chat_id, mid, **kw)
    except ApiTelegramException as e:
        if "not modified" not in str(e):
            log.debug("ui_edit: %s", e)
    except Exception as e:  # noqa
        log.debug("ui_edit: %s", e)


# ── sessões (dados de botões inline) ──────────────────────────────────────────
_sessions = {}
_sess_lock = threading.Lock()


def new_session(**data) -> str:
    token = uuid.uuid4().hex[:10]
    data["ts"] = time.time()
    data.setdefault("cancel", threading.Event())
    with _sess_lock:
        cutoff = time.time() - 6 * 3600
        for k in [k for k, v in _sessions.items() if v["ts"] < cutoff]:
            _sessions.pop(k, None)
        _sessions[token] = data
    return token


def get_session(token):
    with _sess_lock:
        return _sessions.get(token)


# ── usuários ──────────────────────────────────────────────────────────────────
def display_name(u) -> str:
    return " ".join(x for x in (u.first_name, u.last_name) if x) or str(u.id)


def user_tag(u) -> str:
    handle = f" (@{u.username})" if u.username else ""
    return f"{esc(display_name(u))}{handle} • <code>{u.id}</code>"


def notify_admins(text, **kw):
    for aid in ADMIN_IDS:
        try:
            bot.send_message(aid, text, **kw)
        except Exception as e:  # noqa
            log.debug("notify_admins %s: %s", aid, e)


def allow_user(u) -> bool:
    """Registra o usuário (avisa admins se for novo) e retorna False se estiver banido."""
    is_new = db.upsert_user(u)
    i18n.note(u.id, u.language_code)
    if is_new and db.get_bool("notify_new_users"):
        lang = f"\n🌍 {esc(u.language_code)}" if u.language_code else ""
        notify_admins(f"🆕 <b>Novo usuário</b>\n👤 {user_tag(u)}{lang}\n👥 Total: <b>{db.users_total()}</b>")
    return not db.is_banned(u.id)


# ── canal privado de log ──────────────────────────────────────────────────────
_warned = {"channel": False}
_err_throttle = {}


def channel_on() -> bool:
    return bool(LOG_CHANNEL_ID) and db.get_bool("log_channel")


def copy_to_channel(sent, user, pkey_name: str, url: str):
    """Copia as mídias enviadas ao usuário para o canal privado."""
    if not channel_on() or not sent:
        return
    cap = (f"👤 {user_tag(user)}\n🌐 {esc(pkey_name)}\n🔗 {esc((url or '')[:300])}")[:1000]
    try:
        for i, m in enumerate(sent):
            if i == 0 or getattr(m, "media_group_id", None) is None:
                bot.copy_message(LOG_CHANNEL_ID, m.chat.id, m.message_id, caption=cap)
            else:
                bot.copy_message(LOG_CHANNEL_ID, m.chat.id, m.message_id)
    except Exception as e:  # noqa
        log.warning("canal de log: %s", e)
        if not _warned["channel"]:
            _warned["channel"] = True
            notify_admins("⚠️ Não consegui enviar para o canal de log. Confirme que o bot é <b>administrador</b> "
                          f"do canal e que LOG_CHANNEL_ID está correto.\n<code>{esc(str(e)[:200])}</code>")


_probe_state = {"t": 0.0}


def _auto_probe():
    """Roda o teste do runtime JS (no máx. a cada 30 min) e manda o resultado aos admins."""
    if time.time() - _probe_state["t"] < 1800:
        return
    _probe_state["t"] = time.time()

    def work():
        import downloader as dl
        notify_admins("🧪 <b>Teste automático do runtime JS</b>\n<pre>" + esc(dl.js_probe()) + "</pre>")

    threading.Thread(target=work, daemon=True).start()


def report_error(user, pkey_name: str, url: str, err):
    """Envia detalhes técnicos da falha ao canal e (com limite de frequência) aos admins."""
    text = (f"❌ <b>Falha</b> • {esc(pkey_name)} • <code>{err.kind}</code>\n👤 {user_tag(user)}\n"
            f"🔗 {esc((url or '')[:300])}\n<pre>{esc((err.detail or '')[-1200:])}</pre>")
    if channel_on():
        try:
            bot.send_message(LOG_CHANNEL_ID, text[:4000])
        except Exception as e:  # noqa
            log.debug("report canal: %s", e)
    if err.kind in ("js", "memory"):
        _auto_probe()
    if err.kind in ("auth", "unknown", "network", "js", "format", "memory"):
        key = (pkey_name, err.kind)
        now = time.time()
        if now - _err_throttle.get(key, 0) > 600:
            _err_throttle[key] = now
            hints = {
                "memory": ("\n💡 O servidor matou o Node (SIGKILL) por falta de RAM. Aumente a memória do app "
                           "(MEMORY no squarecloud.app/painel, ideal ≥ 1024) e confira em /admin → 🩺 Diagnóstico."),
                "auth": "\n💡 Atualize os cookies em /admin → 🍪 Cookies.",
                "js": "\n💡 Falta o runtime JS do yt-dlp: /admin → 🧩 Runtime JS.",
                "format": ("\n💡 Sem formatos: costuma ser runtime JS ausente (/admin → 🧩 Runtime JS) "
                           "ou cookies do YouTube vencidos (reenvie, exportando em janela anônima)."),
            }
            notify_admins(text[:3800] + hints.get(err.kind, ""))
