"""Painel do administrador: estatísticas, usuários, cookies, configurações e diagnóstico."""
import os
import shutil
import sys
import threading

from telebot import types

import cookies as ck
import downloader as dl
import mtproto
import payments
import plans
from config import ADMIN_IDS, COOKIE_PLATFORMS, DATA_DIR, DB_PATH, LOG_CHANNEL_ID, SPOTIFY_CLIENT_ID, YT_PROXY
from core import bot, db, display_name, esc, log, safe_delete, tr, ui_clear, ui_edit, ui_send

awaiting_cookie = {}  # admin_id -> plataforma

CFG = [
    ("monetization", "💰 Limites e cobrança ativos", "bool"),
    ("free_daily_limit", "🆓 Downloads/dia (grátis)", [5, 10, 15, 20, 30]),
    ("premium_price", "⭐ Preço do Premium (Stars/mês)", [50, 100, 150, 250]),
    ("premium_cap", "⭐ Teto diário do Premium (0 = sem teto)", [0, 50, 100, 200, 500]),
    ("free_queue", "📥 Fila do grátis (itens esperando)", [1, 2, 3]),
    ("auto_audio", "🎧 Enviar áudio junto do vídeo", "bool"),
    ("delete_user_msg", "🧹 Apagar o link enviado", "bool"),
    ("log_channel", "📡 Copiar downloads no canal", "bool"),
    ("notify_new_users", "🆕 Avisar novos usuários", "bool"),
    ("yt_collect", "🔎 Coletar qualidades do YouTube antes", "bool"),
    ("max_retries", "🔁 Tentativas por download", [2, 3, 4, 5]),
    ("max_playlist", "📃 Itens por playlist (0 = sem limite)", [0, 50, 100, 200, 500]),
]


def is_admin(uid) -> bool:
    return uid in ADMIN_IDS


def _btn(text, data):
    return types.InlineKeyboardButton(text, callback_data=data)


def _back(kb=None):
    kb = kb or types.InlineKeyboardMarkup()
    kb.add(_btn("⬅️ Voltar", "adm:main"))
    return kb


# ── telas ─────────────────────────────────────────────────────────────────────
def main_screen():
    s = db.stats()
    mon = "✅ ligadas (limites ativos)" if plans.enabled() else "❌ desligadas (tudo liberado)"
    text = ("🛠 <b>Painel do administrador</b>\n\n"
            f"👥 {s['users_total']} usuários • 🆕 {s['users_today']} hoje\n"
            f"⬇️ {s['ok_today']} downloads hoje • ❌ {s['err_today']} falhas\n"
            f"💰 Assinaturas: {mon}")
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.add(_btn("📊 Estatísticas", "adm:stats"), _btn("👥 Usuários", "adm:users"),
           _btn("🍪 Cookies", "adm:cookies"), _btn("⚙️ Configurações", "adm:cfg"),
           _btn("🩺 Diagnóstico", "adm:diag"), _btn("🔄 Atualizar yt-dlp", "adm:upd"),
           _btn("🧩 Runtime JS", "adm:js"), _btn("🧪 Testar YouTube", "adm:yt"),
           _btn("💰 Assinaturas", "adm:subs"))
    kb.add(_btn("✖️ Fechar", "adm:close"))
    return text, kb


def stats_screen():
    s = db.stats()
    tot7 = s["ok_7d"] + s["err_7d"]
    rate = f"{100 * s['ok_7d'] / tot7:.0f}%" if tot7 else "—"
    lines = ["📊 <b>Estatísticas</b>\n",
             f"👥 Usuários: <b>{s['users_total']}</b> (+{s['users_today']} hoje • {s['active_today']} ativos hoje)",
             f"⬇️ Downloads: <b>{s['ok_total']}</b> • ❌ Falhas: <b>{s['err_total']}</b>",
             f"📅 Hoje: {s['ok_today']} ok • {s['err_today']} falhas",
             f"📈 Sucesso (7 dias): <b>{rate}</b>",
             f"💾 Volume enviado: {s['bytes_total'] / 1048576:.0f} MB"]
    if s["by_platform"]:
        lines.append("\n<b>Por rede (7 dias)</b>")
        for name, total, ok in s["by_platform"]:
            lines.append(f"• {esc(name)}: {total} ({ok} ok)")
    if s["last_errors"]:
        lines.append("\n<b>Últimos erros</b>")
        for when, plat, err in s["last_errors"]:
            lines.append(f"• {when[5:16]} {esc(plat)}: <code>{esc((err or '')[:70])}</code>")
    return "\n".join(lines), _back()


def users_screen():
    lines = ["👥 <b>Usuários</b>\n", "<b>Mais ativos</b>"]
    for r in db.top_users(8):
        who = f"@{r['username']}" if r["username"] else esc(r["first_name"] or str(r["user_id"]))
        lines.append(f"• {who} — {r['downloads']} downloads")
    lines.append("\n<b>Mais recentes</b>")
    for r in db.recent_users(8):
        who = f"@{r['username']}" if r["username"] else esc(r["first_name"] or str(r["user_id"]))
        lines.append(f"• {who} • <code>{r['user_id']}</code> • {r['first_seen'][:10]}")
    lines.append("\n<i>Banir: /ban ID • Desbanir: /unban ID</i>")
    return "\n".join(lines), _back()


def _cookie_line(p) -> str:
    i = ck.info(p)
    label = ck.RULES[p]["label"]
    if not i["exists"]:
        return f"❌ <b>{label}</b>: sem cookies"
    exp = ""
    if i.get("expires_days") is not None:
        exp = " • ⚠️ expirado" if i["expires_days"] < 0 else f" • expira em ~{i['expires_days']} dias"
    return f"✅ <b>{label}</b>: {i['count']} cookies • salvo há {i['age_days']}d{exp}"


def subs_screen(note=""):
    s = db.premium_stats()
    price = db.get_int("premium_price", 100)
    on = plans.enabled()
    lines = ["💰 <b>Assinaturas</b>\n",
             ("🟢 <b>Sistema LIGADO</b> — usuários grátis têm limites" if on else
              "🔴 <b>Sistema DESLIGADO</b> — todos usam à vontade, sem limites") + (f"\n{note}" if note else "") + "\n",
             f"⭐ Premium ativos: <b>{s['active']}</b> ({s['active_stars']} via Stars)",
             f"📈 Receita bruta: <b>{s['stars_total']}</b> Stars • últimos 30 dias: {s['stars_30d']}",
             f"🔁 MRR estimado: ~{s['active_stars'] * price} Stars/mês • preço atual {price}",
             f"🆕 Cobranças hoje: {s['payments_today']} • reembolsos: {s['refunded']}"]
    rows = db.list_premium(8)
    if rows:
        lines.append("\n<b>Premium (vencem por último)</b>")
        for r in rows:
            who = f"@{r['username']}" if r["username"] else esc(r["first_name"] or str(r["user_id"]))
            until = plans.local(plans_dt(r["premium_until"]))
            lines.append(f"• {who} • <code>{r['user_id']}</code> • até {until:%d/%m} • {r['premium_source'] or '-'}")
    lines.append("\n<i>/grant ID DIAS • /revoke ID • /refund ID</i>")
    kb = types.InlineKeyboardMarkup()
    kb.add(_btn("🔴 Desligar assinaturas (liberar tudo)" if on else "🟢 Ligar assinaturas (ativar limites)", "adm:mon"))
    return "\n".join(lines), _back(kb)


def plans_dt(text):
    from datetime import datetime
    return datetime.strptime(text, "%Y-%m-%d %H:%M:%S")


def cookies_screen():
    text = ("🍪 <b>Cookies</b>\nSó das redes que costumam exigir login. Ficam salvos em arquivo e "
            "sobrevivem a reinícios.\n\n" + "\n".join(_cookie_line(p) for p in COOKIE_PLATFORMS))
    kb = types.InlineKeyboardMarkup(row_width=2)
    for p in COOKIE_PLATFORMS:
        kb.add(_btn(f"📤 {ck.RULES[p]['label']}", f"adm:ck:{p}"))
        if ck.info(p)["exists"]:
            kb.add(_btn(f"🗑 Remover {ck.RULES[p]['label']}", f"adm:ckdel:{p}"))
    return text, _back(kb)


def cfg_screen():
    kb = types.InlineKeyboardMarkup()
    for key, label, kind in CFG:
        val = db.get(key)
        shown = ("✅" if val == "1" else "❌") if kind == "bool" else ("sem limite" if val == "0" else f"{val}")
        kb.add(_btn(f"{label}: {shown}", f"adm:tg:{key}"))
    note = "" if LOG_CHANNEL_ID else "\n\n<i>Canal de log: defina LOG_CHANNEL_ID nas variáveis de ambiente.</i>"
    return "⚙️ <b>Configurações</b>\nToque para alterar." + note, _back(kb)


def diag_text() -> str:
    js = dl.js_runtime()
    mem = dl.mem_info()
    if mem:
        used, limit = mem
        warn = " ⚠️ pouco para o YouTube (use ≥ 1024)" if limit and limit < 900 else ""
        mem_line = f"🧠 Memória: {used} MB em uso / {limit or '?'} MB{warn}"
    else:
        mem_line = "🧠 Memória: não consegui ler"
    lines = [
        "🩺 <b>Diagnóstico</b>\n",
        mem_line,
        f"🐍 Python {sys.version.split()[0]}",
        f"📥 yt-dlp: <code>{esc(dl.ytdlp_version() or 'não encontrado')}</code>",
        f"🖼 gallery-dl: <code>{esc(dl.gallerydl_version() or 'não encontrado')}</code>",
        f"🎞 ffmpeg: {'✅' if shutil.which('ffmpeg') else '❌'} • ffprobe: {'✅' if shutil.which('ffprobe') else '❌'}",
        f"🧩 Runtime JS: {('✅ ' + js[0]) if js else '❌ não encontrado — o YouTube não libera formatos sem ele'}",
        f"🧩 yt-dlp-ejs: {'✅' if dl.ejs_installed() else '⚠️ ausente (uso o download remoto ejs:github)'}",
        f"📦 Upload grande (MTProto): {'✅ ' if mtproto.available() else '❌ '}{esc(mtproto.status())}",
        f"🌐 Proxy do YouTube: {'✅ configurado' if YT_PROXY else '➖ não'}",
        f"🎧 Spotify API: {'✅ credenciais' if SPOTIFY_CLIENT_ID else '➖ sem credenciais (usando página pública)'}",
    ]
    if LOG_CHANNEL_ID:
        try:
            chat = bot.get_chat(LOG_CHANNEL_ID)
            lines.append(f"📡 Canal de log: ✅ {esc(chat.title or str(LOG_CHANNEL_ID))}")
        except Exception as e:  # noqa
            lines.append(f"📡 Canal de log: ❌ <code>{esc(str(e)[:120])}</code>")
    else:
        lines.append("📡 Canal de log: ➖ não configurado")
    for p in COOKIE_PLATFORMS:
        lines.append(_cookie_line(p))
    size = os.path.getsize(DB_PATH) / 1024 if os.path.exists(DB_PATH) else 0
    lines.append(f"\n💾 Dados em <code>{esc(DATA_DIR)}</code> • banco {size:.0f} KB")
    return "\n".join(lines)


# ── comandos ──────────────────────────────────────────────────────────────────
@bot.message_handler(commands=["admin"])
def cmd_admin(m):
    if m.chat.type != "private":
        return
    if not is_admin(m.from_user.id):
        if not ADMIN_IDS:
            bot.send_message(m.chat.id, "Defina a variável ADMIN_ID com o seu ID para usar o painel.")
        return
    awaiting_cookie.pop(m.from_user.id, None)
    text, kb = main_screen()
    ui_send(m.chat.id, text, reply_markup=kb)
    safe_delete(m.chat.id, m.message_id)


def _ban(m, banned: bool):
    if not is_admin(m.from_user.id):
        return
    parts = m.text.split()
    if len(parts) < 2 or not parts[1].lstrip("-").isdigit():
        bot.send_message(m.chat.id, "Use: /ban ID ou /unban ID")
        return
    ok = db.set_banned(int(parts[1]), banned)
    bot.send_message(m.chat.id, ("🚫 Banido" if banned else "✅ Desbanido") + f": <code>{parts[1]}</code>"
                     if ok else "Usuário não encontrado no banco.")


@bot.message_handler(commands=["ban"])
def cmd_ban(m):
    _ban(m, True)


@bot.message_handler(commands=["unban"])
def cmd_unban(m):
    _ban(m, False)


# ── upload de cookies ─────────────────────────────────────────────────────────
@bot.message_handler(content_types=["document"])
def on_document(m):
    uid = m.from_user.id
    if m.chat.type != "private" or not is_admin(uid):
        return
    platform = awaiting_cookie.get(uid)
    if not platform:
        bot.send_message(m.chat.id, "Para enviar cookies use /admin → 🍪 Cookies e escolha a rede.")
        return
    doc = m.document
    if (doc.file_size or 0) > 2 * 1024 * 1024:
        bot.send_message(m.chat.id, "❌ Arquivo muito grande para ser um cookies.txt.")
        return
    try:
        raw = bot.download_file(bot.get_file(doc.file_id).file_path)
        ok, msg, text = ck.validate_cookies(platform, raw.decode("utf-8", errors="ignore"))
        safe_delete(m.chat.id, m.message_id)  # cookies são sensíveis: some do chat
        if not ok:
            ui_send(m.chat.id, f"❌ {esc(msg)}\n\nEnvie outro arquivo ou use /admin para voltar.")
            return
        ck.save_cookies(platform, text)
        awaiting_cookie.pop(uid, None)
        body, kb = cookies_screen()
        ui_send(m.chat.id, f"✅ Cookies do <b>{ck.RULES[platform]['label']}</b> salvos ({esc(msg)}).\n\n{body}", reply_markup=kb)
    except Exception as e:  # noqa
        log.exception("cookies upload")
        ui_send(m.chat.id, f"❌ Erro ao salvar: <code>{esc(str(e)[:200])}</code>")


COOKIE_HELP = {
    "instagram": "Exporte estando logado em instagram.com (de preferência numa conta secundária).",
    "facebook": "Exporte estando logado em facebook.com.",
    "youtube": ("⚠️ Importante: abra uma <b>janela anônima</b>, entre no YouTube, abra "
                "youtube.com/robots.txt, exporte <b>só os cookies do site atual</b> e feche a janela. "
                "Exportar de uma sessão normal (ou de todos os sites) faz o Google invalidar os cookies. "
                "Eu descarto automaticamente cookies de outros sites."),
}


# ── callbacks ─────────────────────────────────────────────────────────────────
@bot.callback_query_handler(func=lambda c: bool(c.data) and c.data.startswith("adm:"))
def on_admin_cb(c):
    uid = c.from_user.id
    if not is_admin(uid):
        return bot.answer_callback_query(c.id, "Sem permissão.", show_alert=True)
    chat_id, mid = c.message.chat.id, c.message.message_id
    parts = c.data.split(":")
    act = parts[1]
    arg = parts[2] if len(parts) > 2 else ""

    def show(screen):
        text, kb = screen
        ui_edit(chat_id, mid, text, reply_markup=kb)

    if act == "main":
        awaiting_cookie.pop(uid, None)
        bot.answer_callback_query(c.id)
        return show(main_screen())
    if act == "close":
        awaiting_cookie.pop(uid, None)
        bot.answer_callback_query(c.id)
        return ui_clear(chat_id)
    if act == "mon":
        now_on = db.toggle("monetization")
        s = db.premium_stats()
        note = ""
        if not now_on and s["active_stars"]:
            note = (f"⚠️ {s['active_stars']} assinante(s) continuam sendo cobrados pelo Telegram até cancelarem. "
                    "Use /refund ID para reembolsar e cancelar.")
        bot.answer_callback_query(c.id, "Assinaturas LIGADAS" if now_on else "Assinaturas DESLIGADAS — tudo liberado")
        return show(subs_screen(note))
    if act == "subs":
        bot.answer_callback_query(c.id)
        return show(subs_screen())
    if act == "stats":
        bot.answer_callback_query(c.id)
        return show(stats_screen())
    if act == "users":
        bot.answer_callback_query(c.id)
        return show(users_screen())
    if act == "cookies":
        awaiting_cookie.pop(uid, None)
        bot.answer_callback_query(c.id)
        return show(cookies_screen())
    if act == "ck" and arg in COOKIE_PLATFORMS:
        awaiting_cookie[uid] = arg
        bot.answer_callback_query(c.id)
        label = ck.RULES[arg]["label"]
        kb = types.InlineKeyboardMarkup().add(_btn("⬅️ Cancelar", "adm:cookies"))
        return ui_edit(chat_id, mid,
                       f"📤 <b>Cookies do {label}</b>\n\nEnvie agora o arquivo <code>cookies.txt</code> "
                       f"(formato Netscape) como <b>documento</b>.\n\nExtensão sugerida: <i>Get cookies.txt LOCALLY</i>.\n"
                       f"{COOKIE_HELP[arg]}", reply_markup=kb)
    if act == "ckdel" and arg in COOKIE_PLATFORMS:
        ck.delete_cookies(arg)
        bot.answer_callback_query(c.id, "Removido.")
        return show(cookies_screen())
    if act == "cfg":
        bot.answer_callback_query(c.id)
        return show(cfg_screen())
    if act == "tg":
        for key, _, kind in CFG:
            if key == arg:
                if kind == "bool":
                    db.toggle(key)
                else:
                    cur = db.get_int(key, kind[0])
                    db.set(key, kind[(kind.index(cur) + 1) % len(kind)] if cur in kind else kind[0])
        bot.answer_callback_query(c.id)
        return show(cfg_screen())
    if act == "diag":
        bot.answer_callback_query(c.id, "Verificando…")
        ui_edit(chat_id, mid, "🩺 Verificando…")
        return show((diag_text(), _back()))
    if act == "yt":
        bot.answer_callback_query(c.id, "Testando…")
        ui_edit(chat_id, mid, "🧪 Testando o YouTube com cada perfil… (pode levar alguns minutos)")

        def render(rows, done=False):
            lines = ["🧪 <b>Teste do YouTube</b> <i>(vídeo público de exemplo)</i>\n"]
            for label, ok, info in rows:
                lines.append(f"{'✅' if ok else '❌'} <b>{esc(label)}</b>\n<code>{esc(info[:350])}</code>")
            lines.append("\n" + ("Concluído. Se algum perfil ✅, o bot já passa a usá-lo primeiro." if done else "…"))
            return "\n".join(lines)

        def work_yt():
            rows = dl.youtube_selftest(progress=lambda r: ui_edit(chat_id, mid, render(r), reply_markup=_back()))
            show((render(rows, True), _back()))
        threading.Thread(target=work_yt, daemon=True).start()
        return
    if act == "js":
        bot.answer_callback_query(c.id, "Instalando…")
        ui_edit(chat_id, mid, "🧩 Verificando/instalando o runtime JavaScript… (baixa ~40 MB, pode levar um minuto)")

        def work_js():
            ok, msg = dl.ensure_js_runtime()
            ok2, msg2 = dl.ensure_quickjs()
            show((f"{'✅' if ok else '❌'} <b>Runtime JS</b>\n<code>{esc(msg[:300])}</code>\n"
                  f"{'✅' if ok2 else '⚠️'} <code>{esc(msg2[:200])}</code>\n"
                  f"yt-dlp-ejs: {'✅' if dl.ejs_installed() else '⚠️ ausente'}\n\n"
                  f"<pre>{esc(dl.js_probe())}</pre>", _back()))
        threading.Thread(target=work_js, daemon=True).start()
        return
    if act == "upd":
        bot.answer_callback_query(c.id, "Atualizando…")
        ui_edit(chat_id, mid, "🔄 Atualizando yt-dlp e gallery-dl… (pode levar um minuto)")

        def work():
            ok, out = dl.pip_upgrade()
            text = (f"{'✅ Atualizado' if ok else '❌ Falhou'}\n"
                    f"yt-dlp: <code>{esc(dl.ytdlp_version() or '?')}</code>\n"
                    f"gallery-dl: <code>{esc(dl.gallerydl_version() or '?')}</code>")
            if not ok:
                text += f"\n<pre>{esc(out[-500:])}</pre>"
            show((text, _back()))
        threading.Thread(target=work, daemon=True).start()
        return
    bot.answer_callback_query(c.id)


@bot.message_handler(commands=["grant"])
def cmd_grant(m):
    """/grant ID DIAS — libera Premium manualmente (testes, cortesia, suporte)."""
    if not is_admin(m.from_user.id):
        return
    p = m.text.split()
    if len(p) < 3 or not p[1].lstrip("-").isdigit() or not p[2].isdigit():
        return bot.send_message(m.chat.id, "Use: /grant ID DIAS")
    from datetime import timedelta
    from database import utcnow
    uid, days = int(p[1]), int(p[2])
    base = max(utcnow(), db.premium_until(uid) or utcnow())
    until = base + timedelta(days=days)
    db.grant_premium(uid, until, "admin")
    bot.send_message(m.chat.id, f"✅ Premium até {plans.local(until):%d/%m/%Y} para <code>{uid}</code>")
    try:
        bot.send_message(uid, tr(uid, "gift", until=f"{plans.local(until):%d/%m/%Y}"))
    except Exception:  # noqa
        pass


@bot.message_handler(commands=["revoke"])
def cmd_revoke(m):
    if not is_admin(m.from_user.id):
        return
    p = m.text.split()
    if len(p) < 2 or not p[1].lstrip("-").isdigit():
        return bot.send_message(m.chat.id, "Use: /revoke ID")
    db.revoke_premium(int(p[1]))
    bot.send_message(m.chat.id, f"🚫 Premium removido de <code>{p[1]}</code>")


@bot.message_handler(commands=["refund"])
def cmd_refund(m):
    """/refund ID — reembolsa a última cobrança em Stars e encerra o Premium."""
    if not is_admin(m.from_user.id):
        return
    p = m.text.split()
    if len(p) < 2 or not p[1].lstrip("-").isdigit():
        return bot.send_message(m.chat.id, "Use: /refund ID")
    ok, msg = payments.refund_last(int(p[1]))
    bot.send_message(m.chat.id, ("✅ " if ok else "❌ ") + esc(msg))
