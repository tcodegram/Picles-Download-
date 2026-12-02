"""Ponto de entrada do Media Downloader Bot."""
import shutil
import threading

from telebot import types

import admin  # noqa: F401  (registra handlers)
import commands  # noqa: F401
import payments  # noqa: F401
import downloader as dl
import flows  # noqa: F401
import i18n
import mtproto
from config import ADMIN_IDS, AUTO_UPDATE, DATA_DIR, LOG_CHANNEL_ID, TMP_DIR, log
import core
from core import bot, db, notify_admins


def _cmds(lang):
    t = lambda k: i18n.t(lang, k)  # noqa
    return [types.BotCommand("start", t("cmd_start")), types.BotCommand("premium", t("cmd_premium")),
            types.BotCommand("channels", t("cmd_channels")), types.BotCommand("language", t("cmd_language")),
            types.BotCommand("paysupport", t("cmd_paysupport"))]


def setup_commands():
    try:
        bot.set_my_commands(_cmds("pt"))
        for code in i18n.LANGS:  # cada usuário vê os comandos no idioma do próprio Telegram
            bot.set_my_commands(_cmds(code), language_code=code)
        for aid in ADMIN_IDS:
            bot.set_my_commands(_cmds("pt") + [types.BotCommand("admin", "Painel do administrador")],
                                scope=types.BotCommandScopeChat(aid))
    except Exception as e:  # noqa
        log.warning("set_my_commands: %s", e)


def main():
    shutil.rmtree(TMP_DIR, ignore_errors=True)
    import os
    os.makedirs(TMP_DIR, exist_ok=True)
    log.info("Dados em %s | admins=%s | canal=%s", DATA_DIR, sorted(ADMIN_IDS), LOG_CHANNEL_ID)
    log.info("yt-dlp=%s gallery-dl=%s", dl.ytdlp_version(), dl.gallerydl_version())
    def boot_checks():
        if mtproto.configured():
            ok, msg = mtproto.start()
            notify_admins(("📦 <b>Upload grande (MTProto)</b>: ✅ ativo — arquivos de até 2 GB vão inteiros."
                           if ok else f"📦 <b>Upload grande (MTProto)</b>: ❌ {core.esc(msg)}\nArquivos grandes serão enviados em partes."))
        else:
            notify_admins("📦 <b>Upload grande (MTProto)</b>: ➖ não configurado. Arquivos acima de 50 MB serão "
                          "enviados em partes. Defina TG_API_ID e TG_API_HASH (my.telegram.org) para enviar até 2 GB inteiros.")
        if AUTO_UPDATE:
            dl.self_update()
        notify_admins("🧪 <b>Runtime JS (YouTube)</b>\n<pre>" + core.esc(dl.js_probe()) + "</pre>")

    threading.Thread(target=boot_checks, daemon=True).start()
    setup_commands()
    notify_admins(f"🟢 <b>Bot online</b>\n👥 {db.users_total()} usuários cadastrados")
    log.info("Bot iniciado ✅")
    bot.infinity_polling(timeout=30, long_polling_timeout=30, skip_pending=True,
                         allowed_updates=["message", "callback_query", "pre_checkout_query"])


if __name__ == "__main__":
    main()
