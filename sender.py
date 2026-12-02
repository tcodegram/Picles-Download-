"""Envio de mídias ao usuário (vídeo, fotos, álbuns, áudio)."""
import os
import tempfile

from telebot import types
from telebot.apihelper import ApiTelegramException

import downloader as dl
import mtproto
from config import MAX_UPLOAD_BYTES
from core import bot, bot_username, esc, log, tr


class _Sent:
    """Representa uma mensagem enviada via MTProto (o que o copy_to_channel precisa)."""
    def __init__(self, chat_id, message_id):
        self.chat = type("C", (), {"id": chat_id})()
        self.message_id = message_id
        self.media_group_id = None


class _Fallback(Exception):
    """Força o envio individual quando o álbum não é viável."""


def _send_large(chat_id, item, caption, title, performer, uid=None):
    """>50 MB: MTProto (até ~2 GB, arquivo inteiro). Se não der, divide em partes SEM reencodar."""
    p, size = item.path, os.path.getsize(item.path)
    if mtproto.available() and size <= mtproto.MAX_BYTES:
        try:
            meta, thumb = {}, None
            if item.kind == "video":
                meta = dl.probe_video(p)
                thumb = dl.make_thumb(p, p + ".thumb.jpg")
            elif item.kind == "audio":
                meta = {"duration": dl.probe_duration(p)}
            kind = item.kind if item.kind in ("video", "audio") else "document"
            mid = mtproto.send_file(chat_id, p, caption, kind, meta, thumb, title, performer)
            return _Sent(chat_id, mid)
        except Exception as e:  # noqa
            log.warning("envio MTProto falhou (%s); dividindo em partes", e)
    if item.kind not in ("video", "audio"):
        raise dl.DownloadError("Arquivo grande demais para enviar", "too_large", f"{size // 1048576}MB")
    limit = mtproto.MAX_BYTES if (mtproto.available() and size > mtproto.MAX_BYTES) else MAX_UPLOAD_BYTES
    parts = dl.split_media(p, limit)
    out = []
    for i, part in enumerate(parts, 1):
        label = tr(uid or chat_id, "part_label", i=i, n=len(parts))
        cap = f"{caption}\n{label}" if caption else label
        sent = send_item(chat_id, dl.Item(part, item.kind), cap, title=title, performer=performer, uid=uid)
        out.extend(sent if isinstance(sent, list) else [sent])
    return out


def send_item(chat_id, item, caption, kb=None, title="", performer="", uid=None):
    p = item.path
    size = os.path.getsize(p)
    if size > MAX_UPLOAD_BYTES:
        return _send_large(chat_id, item, caption, title, performer, uid)
    try:
        with open(p, "rb") as f:
            if item.kind == "video":
                kw = {}
                dur = dl.probe_duration(p)
                if dur:
                    kw["duration"] = dur
                return bot.send_video(chat_id, f, caption=caption, reply_markup=kb, supports_streaming=True, **kw)
            if item.kind == "animation":
                return bot.send_animation(chat_id, f, caption=caption, reply_markup=kb)
            if item.kind == "image":
                return bot.send_photo(chat_id, f, caption=caption, reply_markup=kb)
            if item.kind == "audio":
                return bot.send_audio(chat_id, f, caption=caption, reply_markup=kb,
                                      title=(title or None), performer=(performer or None))
    except ApiTelegramException as e:
        if e.error_code == 429:
            raise
        log.warning("envio como mídia falhou (%s); tentando como documento", e)
    with open(p, "rb") as f:
        return bot.send_document(chat_id, f, caption=caption, reply_markup=kb)


def _handle() -> str:
    u = bot_username()
    return f"@{u}" if u else ""


def _unique(path: str) -> str:
    base, ext = os.path.splitext(path)
    n, cand = 2, path
    while os.path.exists(cand):
        cand = f"{base} ({n}){ext}"
        n += 1
    return cand


def prepare_media(item, res):
    """Dá nome legível ao arquivo (Artista - Título.mp3 / Título.mp4) e grava as tags ID3 do MP3.
    Sem isso o Telegram mostra o nome aleatório do yt-dlp (001_xxxx.mp3)."""
    try:
        title, artist = (res.title or "").strip(), (res.uploader or "").strip()
        if not title or item.kind not in ("audio", "video"):
            return item
        base = f"{artist} - {title}" if (item.kind == "audio" and artist and artist.lower() not in title.lower()) else title
        ext = os.path.splitext(item.path)[1]
        new = os.path.join(os.path.dirname(item.path), dl.safe_filename(base) + ext)
        if new != item.path:
            new = _unique(new)
            os.replace(item.path, new)
            item = dl.Item(new, item.kind)
        if item.kind == "audio" and ext.lower() == ".mp3":
            dl.tag_mp3(item.path, title, artist, comment=_handle())
    except Exception:  # noqa
        log.exception("prepare_media")
    return item


def _as_list(x):
    return x if isinstance(x, list) else [x]


def deliver(chat_id, res, caption, desc_token=None, description="", auto_audio=False, uid=None):
    """Envia todos os itens do resultado. Retorna lista de mensagens enviadas."""
    sent = []
    res.items = [prepare_media(i, res) for i in res.items]
    images = [i for i in res.items if i.kind == "image"]
    others = [i for i in res.items if i.kind != "image"]
    description = (description or "").strip()
    kb = None
    if description and desc_token:
        kb = types.InlineKeyboardMarkup().add(
            types.InlineKeyboardButton("📄 Descrição", callback_data=f"d:{desc_token}"))

    # Álbum de fotos (a descrição vai na legenda, pois álbuns não aceitam botões)
    if len(images) >= 2:
        group_cap = caption + (f"\n\n{esc(description[:700])}" if description else "")
        for n in range(0, len(images), 10):
            chunk = images[n:n + 10]
            files = []
            try:
                media = []
                for idx, it in enumerate(chunk):
                    if os.path.getsize(it.path) > 10 * 1024 * 1024:
                        raise _Fallback("foto acima de 10 MB")
                    f = open(it.path, "rb")
                    files.append(f)
                    media.append(types.InputMediaPhoto(f, caption=(group_cap[:1024] if (n == 0 and idx == 0) else None)))
                sent.extend(bot.send_media_group(chat_id, media))
            except (ApiTelegramException, _Fallback) as e:
                if getattr(e, "error_code", 0) == 429:
                    raise
                log.warning("álbum falhou (%s); enviando uma a uma", e)
                for it in chunk:
                    sent.extend(_as_list(send_item(chat_id, it, None, uid=uid)))
            finally:
                for f in files:
                    f.close()
    elif images:
        sent.extend(_as_list(send_item(chat_id, images[0], caption, kb if not others else None, uid=uid)))
        if not others:
            kb = None

    first_video = None
    for it in others:
        m = send_item(chat_id, it, caption, kb, title=res.title, performer=(_handle() or res.uploader), uid=uid)
        kb = None  # botão só na primeira mídia
        sent.extend(_as_list(m))
        if it.kind == "video" and first_video is None:
            first_video = it

    if auto_audio and first_video is not None:
        out = os.path.join(os.path.dirname(first_video.path), "audio_extraido.mp3")
        audio = dl.extract_audio(first_video.path, out)
        if audio:
            try:
                a_item = prepare_media(dl.Item(audio, "audio"), res) if res.title else dl.Item(audio, "audio")
                sent.extend(_as_list(send_item(chat_id, a_item, tr(uid or chat_id, "audio_caption"),
                                               title=(res.title or tr(uid or chat_id, "audio_default"))[:60],
                                               performer=(_handle() or res.uploader), uid=uid)))
            except dl.DownloadError:
                pass
    return sent
