"""Upload de arquivos grandes (até 2 GB) via MTProto (Telethon) usando o token do próprio bot.
A API HTTP de bots aceita só 50 MB; o MTProto aceita até 2000 MiB. Requer TG_API_ID e TG_API_HASH."""
import asyncio
import logging
import os
import threading

from config import BOT_TOKEN, DATA_DIR, TG_API_HASH, TG_API_ID

log = logging.getLogger("mediabot.mt")

MAX_BYTES = 1990 * 1024 * 1024  # limite de 2000 MiB, com folga
_state = {"client": None, "loop": None, "ready": False, "error": ""}


class Unavailable(Exception):
    """MTProto indisponível para este envio (o chamador cai para o envio em partes)."""


def configured() -> bool:
    return bool(TG_API_ID and TG_API_HASH)


def available() -> bool:
    return bool(_state["ready"])


def status() -> str:
    if not configured():
        return "não configurado (defina TG_API_ID e TG_API_HASH)"
    return "ativo" if available() else f"falhou: {_state['error'] or 'iniciando'}"


def start(timeout: int = 60):
    """Conecta em segundo plano. Retorna (ok, mensagem)."""
    if not configured():
        return False, "não configurado"
    done = threading.Event()

    def run():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        _state["loop"] = loop

        async def boot():
            from telethon import TelegramClient
            client = TelegramClient(os.path.join(DATA_DIR, "mt_bot"), TG_API_ID, TG_API_HASH)
            await client.start(bot_token=BOT_TOKEN)
            return client

        try:
            _state["client"] = loop.run_until_complete(boot())
            _state["ready"] = True
        except Exception as e:  # noqa
            _state["error"] = str(e)[:200]
            log.exception("MTProto não iniciou")
        finally:
            done.set()
        if _state["ready"]:
            loop.run_forever()

    threading.Thread(target=run, daemon=True, name="mtproto").start()
    done.wait(timeout)
    return available(), _state["error"] or ("ok" if available() else "tempo esgotado")


async def _send(chat_id, path, caption, kind, meta, thumb, title, performer):
    from telethon.tl.types import DocumentAttributeAudio, DocumentAttributeVideo
    client = _state["client"]
    try:
        entity = await client.get_input_entity(chat_id)
    except (ValueError, TypeError) as e:
        raise Unavailable(f"usuário ainda não visto pela sessão MTProto: {e}")
    attrs = None
    if kind == "video":
        attrs = [DocumentAttributeVideo(duration=int(meta.get("duration") or 0), w=int(meta.get("width") or 0),
                                        h=int(meta.get("height") or 0), supports_streaming=True)]
    elif kind == "audio":
        attrs = [DocumentAttributeAudio(duration=int(meta.get("duration") or 0), title=title or None,
                                        performer=performer or None)]
    msg = await client.send_file(entity, path, caption=caption or None, parse_mode="html", attributes=attrs,
                                 thumb=thumb, supports_streaming=(kind == "video"),
                                 force_document=(kind == "document"), part_size_kb=512)
    return msg.id


def send_file(chat_id, path, caption="", kind="document", meta=None, thumb=None, title="", performer="",
              timeout=7200) -> int:
    """Envia (bloqueante) e devolve o message_id. Levanta Unavailable/Exception se falhar."""
    if not available():
        raise Unavailable("MTProto desligado")
    fut = asyncio.run_coroutine_threadsafe(
        _send(chat_id, path, caption, kind, meta or {}, thumb, title, performer), _state["loop"])
    return fut.result(timeout=timeout)
