"""Fluxos: fila por usuário, redes sociais, YouTube (qualidades/playlist), Spotify e jobs em lote."""
import os
import shutil
import threading
import time
import traceback
import uuid
from collections import deque

from telebot import types

import channels
import downloader as dl
import i18n
import mtproto
import plans
import spotify as sp
from config import MAX_CONCURRENT, TMP_DIR, cookie_file
from core import (allow_user, bot, copy_to_channel, db, esc, get_session, log, new_session, report_error,
                  safe_delete, tr, ui_clear, ui_done, ui_edit, ui_protect, ui_send, ui_unprotect)
from platforms import PLATFORMS, SUPPORTED_LINE, detect_platform, extract_url, validate_url, yt_parse
from sender import deliver

_slots = threading.Semaphore(MAX_CONCURRENT)


# ── fila por usuário ──────────────────────────────────────────────────────────
_q_lock = threading.Lock()
_queues = {}      # user_id -> deque[item]
_running = set()  # user_ids com worker ativo


def is_busy(uid) -> bool:
    return uid in _running


def submit(uid, chat_id, mid, token, fn) -> int:
    """Enfileira um job. Retorna quantos itens estão à frente (0 = começa agora)."""
    item = {"chat_id": chat_id, "mid": mid, "token": token, "fn": fn}
    with _q_lock:
        q = _queues.setdefault(uid, deque())
        ahead = len(q) + (1 if uid in _running else 0)
        q.append(item)
        if uid not in _running:
            _running.add(uid)
            threading.Thread(target=_drain, args=(uid,), daemon=True).start()
    return ahead


def _drain(uid):
    while True:
        with _q_lock:
            q = _queues.get(uid)
            if not q:
                _running.discard(uid)
                return
            item = q.popleft()
        s = get_session(item["token"]) if item["token"] else None
        if s and s["cancel"].is_set():  # removido da fila antes de começar
            ui_done(item["chat_id"], item["mid"])
            continue
        try:
            item["fn"]()
        except Exception:  # noqa
            log.exception("job")
        finally:
            ui_unprotect(item["chat_id"], item["mid"])


def queue_full(uid) -> bool:
    """Itens esperando (fora o que está rodando) já no limite do plano?"""
    return len(_queues.get(uid, ())) >= plans.queue_max(uid)


def queue_text(uid, head: str, pos: int) -> str:
    return f"{head}\n{tr(uid, 'queued', pos=pos)}"


def cancel_kb(uid, token: str):
    return types.InlineKeyboardMarkup().add(
        types.InlineKeyboardButton(tr(uid, "remove_queue"), callback_data=f"x:{token}"))


# ── utilidades ────────────────────────────────────────────────────────────────
def new_tmp() -> str:
    p = os.path.join(TMP_DIR, uuid.uuid4().hex[:12])
    os.makedirs(p, exist_ok=True)
    return p


def rm_tmp(p):
    shutil.rmtree(p, ignore_errors=True)


_prem_wait = [0]
_prem_lock = threading.Lock()


def acquire_slot(chat_id, mid, premium=False):
    """Slot global de downloads. Premium passa na frente dos usuários grátis quando há disputa."""
    if premium:
        with _prem_lock:
            _prem_wait[0] += 1
        try:
            _slots.acquire()
        finally:
            with _prem_lock:
                _prem_wait[0] -= 1
        return
    if _prem_wait[0] == 0 and _slots.acquire(blocking=False):
        return
    ui_edit(chat_id, mid, tr(chat_id, "queue_busy"))
    while True:
        if _prem_wait[0] == 0 and _slots.acquire(blocking=False):
            return
        threading.Event().wait(0.5)


def stage_line(uid, stage, attempt, total, label, prev) -> str:
    if stage == "try":
        return tr(uid, "downloading", a=attempt, t=total)
    key = f"r_{prev}" if f"r_{prev}" in i18n.LANGS["pt"] else "r_unknown"
    return tr(uid, "retrying", reason=tr(uid, key), a=attempt, t=total)


def total_bytes(res) -> int:
    return sum(os.path.getsize(i.path) for i in res.items if os.path.exists(i.path))


def media_kind(res) -> str:
    kinds = {i.kind for i in res.items}
    for k in ("video", "audio", "image", "animation"):
        if k in kinds:
            return k
    return "other"


def finish_ok(user, pkey, url, res, sent, attempts, t0, count=True):
    if count:
        db.add_usage(user.id)
    db.log_download(user.id, pkey, url, media_kind(res), "ok", res.method, attempts,
                    len(res.items), total_bytes(res), "", time.time() - t0)
    copy_to_channel(sent, user, PLATFORMS[pkey]["name"], url)


def finish_fail(user, pkey, url, err, attempts, t0):
    db.log_download(user.id, pkey, url, "", "error", err.label, attempts, 0, 0,
                    f"[{err.kind}] {err.detail}", time.time() - t0)
    report_error(user, PLATFORMS[pkey]["name"], url, err)


def fail_text(uid, err, attempts) -> str:
    if err.custom:  # chave de texto (ex.: link de perfil, não de conteúdo)
        return tr(uid, err.custom)
    tried = tr(uid, "tried", n=attempts) if attempts else ""
    return tr(uid, "failed", msg=esc(err.user_text(i18n.lang_of(uid))), tried=tried)


def offer_for(uid):
    return None if plans.is_premium(uid) else plans.offer_kb(uid)


# ── texto livre: roteamento ───────────────────────────────────────────────────
@bot.message_handler(content_types=["text"])
def on_text(m):
    if m.chat.type != "private" or (m.text or "").startswith("/"):
        return
    if not allow_user(m.from_user):
        return
    chat_id, user = m.chat.id, m.from_user
    busy = is_busy(user.id)
    if db.get_bool("delete_user_msg"):
        safe_delete(chat_id, m.message_id)
    url = extract_url(m.text)
    if not url:
        ui_send(chat_id, tr(user, "paste_link", nets=SUPPORTED_LINE), clear=not busy)
        return
    pkey = detect_platform(url)
    problem = validate_url(pkey, url)
    if problem:
        ui_send(chat_id, tr(user, problem), clear=not busy)
        return
    ok_q, used, lim = plans.check_quota(user.id)
    if not ok_q:
        prem = plans.is_premium(user.id)
        ui_send(chat_id, plans.limit_text(user.id, used, lim, prem), reply_markup=offer_for(user.id), clear=not busy)
        return
    if pkey == "youtube":
        return handle_youtube(chat_id, user, url)
    if pkey == "spotify":
        return handle_spotify(chat_id, user, url)
    enqueue_social(chat_id, user, url, pkey)


# ── redes sociais (Instagram, TikTok, Facebook, Pinterest) ────────────────────
def enqueue_social(chat_id, user, url, pkey):
    info = PLATFORMS[pkey]
    head = f"{info['emoji']} <b>{info['name']}</b>"
    if queue_full(user.id):
        ui_send(chat_id, plans.queue_full_text(user.id), reply_markup=offer_for(user.id), clear=False)
        return
    st = ui_send(chat_id, f"{head}\n{tr(user, 'preparing')}", clear=not is_busy(user.id))
    mid = st.message_id
    ui_protect(chat_id, mid)
    token = new_session(user_id=user.id, mid=mid, kind="social")
    pos = submit(user.id, chat_id, mid, token, lambda: social_job(chat_id, user, url, pkey, mid, token))
    if pos > 0:
        ui_edit(chat_id, mid, queue_text(user.id, head, pos), reply_markup=cancel_kb(user.id, token))


def social_job(chat_id, user, url, pkey, mid, token):
    info = PLATFORMS[pkey]
    head = f"{info['emoji']} <b>{info['name']}</b>"
    uid = user.id
    s = get_session(token)
    if s:
        s["running"] = True
    t0, tmp, attempts, acquired = time.time(), new_tmp(), 0, False
    try:
        acquire_slot(chat_id, mid, plans.is_premium(uid))
        acquired = True
        ui_edit(chat_id, mid, f"{head}\n{tr(uid, 'preparing')}")
        ok_q, used, lim = plans.check_quota(uid)
        if not ok_q:
            ui_edit(chat_id, mid, plans.limit_text(uid, used, lim, plans.is_premium(uid)), reply_markup=offer_for(uid))
            ui_unprotect(chat_id, mid)
            return
        url = dl.resolve_url(url)
        problem = validate_url(pkey, url)
        if problem:
            err = dl.DownloadError("Link não é de um conteúdo específico", "unavailable", problem)
            err.custom = problem
            raise err

        def notify(stage, attempt, total, label, prev):
            ui_edit(chat_id, mid, f"{head}\n{stage_line(uid, stage, attempt, total, label, prev)}")

        chain = dl.build_chain(pkey, url, tmp)
        n_att = min(5, max(db.get_int("max_retries", 3), len(chain)))
        res, attempts, _ = dl.run_chain(chain, notify, n_att)
        ui_edit(chat_id, mid, f"{head}\n{tr(uid, 'sending')}")
        res = dl.post_process(res)
        description = (res.description or "").strip()
        dtoken = new_session(user_id=uid, description=description) if description else None
        sent = deliver(chat_id, res, head, dtoken, description, auto_audio=db.get_bool("auto_audio"))
        finish_ok(user, pkey, url, res, sent, attempts, t0)
        ui_done(chat_id, mid)
    except dl.DownloadError as e:
        finish_fail(user, pkey, url, e, attempts, t0)
        ui_edit(chat_id, mid, fail_text(uid, e, attempts or db.get_int("max_retries", 3)))
        ui_unprotect(chat_id, mid)
    except Exception as e:  # noqa
        log.exception("social_job")
        err = dl.DownloadError(str(e), "unknown", traceback.format_exc())
        finish_fail(user, pkey, url, err, attempts, t0)
        ui_edit(chat_id, mid, fail_text(uid, err, attempts or 1))
        ui_unprotect(chat_id, mid)
    finally:
        rm_tmp(tmp)
        if acquired:
            _slots.release()


# ── jobs em lote (YouTube vídeo/playlist, Spotify faixa/álbum/playlist) ───────
def batch_job(chat_id, user, token, header, entries, worker, pkey):
    """worker(entry, tmp, notify) -> (res, attempts, caption, url)"""
    s = get_session(token)
    mid, cancel = s["mid"], s["cancel"]
    uid = user.id
    s["running"] = True
    total = len(entries)
    multi = total > 1
    dest = s.get("dest")  # canal vinculado escolhido pelo usuário (None = este chat)
    target = dest or chat_id
    dest_title = next((c["title"] for c in db.list_channels(uid) if c["chat_id"] == dest), str(dest)) if dest else ""
    ok = fail = 0
    failed = []
    kb_stop = types.InlineKeyboardMarkup().add(types.InlineKeyboardButton(tr(uid, "stop"), callback_data=f"x:{token}"))
    acquired = False
    limit_hit = None
    try:
        acquire_slot(chat_id, mid, plans.is_premium(uid))
        acquired = True
        if dest:
            ok_ch, _err = channels.check_post_access(dest)
            if not ok_ch:
                ui_edit(chat_id, mid, tr(uid, "ch_post_fail", title=esc(dest_title)))
                ui_unprotect(chat_id, mid)
                return
        for n, entry in enumerate(entries, 1):
            if cancel.is_set():
                break
            ok_q, used_q, lim_q = plans.check_quota(uid)
            if not ok_q and not multi:  # playlists não esbarram no teto diário (contam 1 uso no total)
                limit_hit = plans.limit_text(uid, used_q, lim_q, plans.is_premium(uid))
                break
            label = entry.get("title", "")[:70]

            def notify(stage, attempt, tot, lbl, prev, n=n, label=label):
                counter = tr(uid, "batch_item", n=n, total=total, label=esc(label)) if multi else ""
                tail = f"\n\n✅ {ok} • ❌ {fail}" if multi else ""
                ui_edit(chat_id, mid, f"{header}\n\n{counter}{stage_line(uid, stage, attempt, tot, lbl, prev)}{tail}",
                        reply_markup=kb_stop if multi else None)

            tmp, t0, attempts, url = new_tmp(), time.time(), 0, ""
            try:
                res, attempts, caption, url = worker(entry, tmp, notify)
                ui_edit(chat_id, mid, f"{header}\n\n{tr(uid, 'sending_n', n=n, total=total) if multi else tr(uid, 'sending')}",
                        reply_markup=kb_stop if multi else None)
                res = dl.post_process(res)
                sent = deliver(target, res, caption, auto_audio=False, uid=uid)
                finish_ok(user, pkey, url, res, sent, attempts, t0, count=not multi)
                ok += 1
            except (dl.DownloadError, Exception) as e:  # noqa
                if not isinstance(e, dl.DownloadError):
                    log.exception("batch item")
                    e = dl.DownloadError(str(e), "unknown", traceback.format_exc())
                fail += 1
                failed.append(label)
                finish_fail(user, pkey, url or label, e, attempts or 1, t0)
                if not multi:
                    ui_edit(chat_id, mid, fail_text(uid, e, attempts or db.get_int("max_retries", 3)))
                    ui_unprotect(chat_id, mid)
                    return
            finally:
                rm_tmp(tmp)

        if limit_hit and not multi:
            ui_edit(chat_id, mid, limit_hit, reply_markup=offer_for(uid))
            ui_unprotect(chat_id, mid)
            return
        if multi:
            if ok:
                db.add_usage(uid)  # a playlist inteira conta como 1 download
            stopped = tr(uid, "stopped") if (cancel.is_set() or limit_hit) else tr(uid, "done")
            lines = [f"{stopped}\n{header}", "\n" + tr(uid, "sent_fail", ok=ok, fail=fail)]
            if dest and ok:
                lines.append(tr(uid, "ch_sent_to", title=esc(dest_title)))
            if limit_hit:
                lines.append("\n" + limit_hit)
            if failed:
                lines.append("\n" + tr(uid, "couldnt") + "\n" + "\n".join(f"• {esc(x)}" for x in failed[:10]))
            ui_edit(chat_id, mid, "\n".join(lines))
            ui_unprotect(chat_id, mid)
        elif dest:  # avisa no chat do usuário onde o arquivo foi parar
            ui_edit(chat_id, mid, tr(uid, "ch_sent_to", title=esc(dest_title)))
            ui_unprotect(chat_id, mid)
        else:
            ui_done(chat_id, mid)
    finally:
        if acquired:
            _slots.release()
        p = s.get("info_json")
        if p and os.path.exists(p):
            try:
                os.remove(p)
            except OSError:
                pass


def enqueue_batch(chat_id, user, token, header, entries, worker, pkey):
    """Põe um lote (escolha do usuário em um menu) na fila. Retorna a posição."""
    s = get_session(token)
    mid = s["mid"]
    ui_protect(chat_id, mid)
    pos = submit(user.id, chat_id, mid, token,
                 lambda: batch_job(chat_id, user, token, header, entries, worker, pkey))
    if pos > 0:
        ui_edit(chat_id, mid, queue_text(user.id, header, pos), reply_markup=cancel_kb(user.id, token))
    else:
        ui_edit(chat_id, mid, f"{header}\n{tr(user, 'preparing')}")
    return pos


# ── YouTube ───────────────────────────────────────────────────────────────────
YT_HEAD = "▶️ <b>YouTube</b>"


def handle_youtube(chat_id, user, url):
    info = yt_parse(url)
    if info["kind"] == "unknown":
        ui_send(chat_id, tr(user, "yt_need_link"), clear=not is_busy(user.id))
        return
    st = ui_send(chat_id, f"{YT_HEAD}\n{tr(user, 'collecting')}", clear=not is_busy(user.id))
    ui_protect(chat_id, st.message_id)
    threading.Thread(target=yt_prepare, args=(chat_id, user, info, st.message_id), daemon=True).start()


def _fmt_dur(sec) -> str:
    sec = int(sec or 0)
    h, r = divmod(sec, 3600)
    m, s = divmod(r, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _mb(n) -> str:
    n = n / 1048576
    return f"~{n / 1024:.1f} GB" if n >= 1024 else f"~{max(1, round(n))} MB"


def yt_options(info, uid=0) -> dict:
    """Qualidades realmente disponíveis (até 1080p, pela menor dimensão — vale para vídeos verticais) e MP3."""
    fm = info.get("formats") or []
    size = lambda x: x.get("filesize") or x.get("filesize_approx") or 0  # noqa
    audio = [x for x in fm if x.get("vcodec") == "none" and x.get("acodec") not in (None, "none")]
    abest = max((size(x) for x in audio), default=0)
    by = {}
    for x in fm:
        if x.get("vcodec") in (None, "none") or not (x.get("height") or x.get("width")):
            continue
        q = min(x.get("height") or 99999, x.get("width") or 99999)
        by.setdefault(q, []).append(x)
    qs = sorted(by, reverse=True)
    avail = [q for q in qs if q <= 1080][:5] or qs[-1:]
    dur = int(info.get("duration") or 0)
    heights = []
    for q in avail:
        sizes = [size(x) for x in by[q] if size(x)]
        s = (max(sizes) + abest) if sizes else 0
        label = f"🎬 {q}p"
        if s:
            label += f" • {_mb(s)}"
            if s > 49 * 1048576 and not mtproto.available():
                label += tr(uid, "q_parts") if uid else " • em partes"
        heights.append((q, label))
    return {"duration": dur, "heights": heights,
            "mp3": "🎵 MP3" + (f" • {_mb(dur * 192000 / 8)}" if dur else "")}


def add_dest_row(kb, uid, token):
    """Se o usuário tem canais vinculados, mostra "📍 Destino: ..." (toque para alternar)."""
    chans = db.list_channels(uid)
    if not chans:
        return
    s = get_session(token) or {}
    dest = s.get("dest")
    name = next((c["title"] for c in chans if c["chat_id"] == dest), None) if dest else None
    kb.add(types.InlineKeyboardButton(tr(uid, "dst_btn", name=(name or tr(uid, "dst_chat"))[:28]),
                                      callback_data=f"dst:{token}"))


def _yt_kb(prefix, token, uid, opts=None, hq=False, free=False):
    """free=True: plano grátis (até 480p); as qualidades maiores aparecem trancadas."""
    kb = types.InlineKeyboardMarkup(row_width=2)
    lock = types.InlineKeyboardButton(tr(uid, "q_lock"), callback_data="pm:plans")
    if opts and opts["heights"]:
        hs = opts["heights"]
        locked = False
        if free:
            allowed = [(q, lbl) for q, lbl in hs if q <= plans.FREE_MAX_HEIGHT] or hs[-1:]
            locked = len(allowed) < len(hs)
            hs = allowed
        kb.add(*[types.InlineKeyboardButton(lbl, callback_data=f"{prefix}:{token}:{q}") for q, lbl in hs])
        if locked:
            kb.add(lock)
        mp3 = opts["mp3"]
    else:
        if not free:
            kb.add(types.InlineKeyboardButton(tr(uid, "q_hq" if hq else "q_max"), callback_data=f"{prefix}:{token}:max"))
        kb.add(types.InlineKeyboardButton(tr(uid, "q_mid_short" if hq else "q_mid"), callback_data=f"{prefix}:{token}:mid"))
        if free:
            kb.add(lock)
        mp3 = tr(uid, "q_mp3")
    kb.add(types.InlineKeyboardButton(mp3, callback_data=f"{prefix}:{token}:mp3"))
    add_dest_row(kb, uid, token)
    kb.add(types.InlineKeyboardButton(tr(uid, "cancel"), callback_data=f"x:{token}"))
    return kb


def _sp_kb(uid, token, n):
    kb = types.InlineKeyboardMarkup()
    kb.add(types.InlineKeyboardButton(tr(uid, "sp_all", n=n), callback_data=f"sp:{token}:go"))
    add_dest_row(kb, uid, token)
    kb.add(types.InlineKeyboardButton(tr(uid, "cancel"), callback_data=f"x:{token}"))
    return kb


def _video_text(uid, title, author, duration=0, note="") -> str:
    meta = f"👤 {esc(author)}" if author else ""
    if duration:
        meta += f" • ⏱ {_fmt_dur(duration)}"
    return f"▶️ <b>{esc(title[:150])}</b>\n{meta}\n\n{tr(uid, 'yt_choose')}{note}"


def yt_prepare(chat_id, user, info, mid, force=None):
    """force: 'one' | 'all' para links que têm vídeo + playlist."""
    uid = user.id
    try:
        kind = info["kind"]
        if kind == "both" and force is None:
            token = new_session(user_id=uid, mid=mid, yt=info)
            kb = types.InlineKeyboardMarkup()
            kb.add(types.InlineKeyboardButton(tr(uid, "yt_only"), callback_data=f"yb:{token}:one"),
                   types.InlineKeyboardButton(tr(uid, "yt_playlist_full"), callback_data=f"yb:{token}:all"))
            kb.add(types.InlineKeyboardButton(tr(uid, "cancel"), callback_data=f"x:{token}"))
            ui_edit(chat_id, mid, tr(uid, "yt_both"), reply_markup=kb)
            return
        want_list = (kind == "playlist") or force == "all"
        ck = cookie_file("youtube")
        maxp = db.get_int("max_playlist", 0)  # 0 = sem limite

        def notify(stage, attempt, total, label, prev):
            ui_edit(chat_id, mid, f"{YT_HEAD}\n{tr(uid, 'collecting')}\n{stage_line(uid, stage, attempt, total, label, prev)}")

        if want_list and not plans.can_playlist(uid):
            ui_edit(chat_id, mid, plans.playlist_upsell(uid), reply_markup=offer_for(uid))
            ui_unprotect(chat_id, mid)
            return
        if want_list:
            url = info["list_url"]
            data, _, _ = dl.youtube_info(url, ck, notify, playlist=True, max_items=maxp)
            entries = [{"id": e["id"], "title": e.get("title") or e["id"], "duration": e.get("duration")}
                       for e in (data.get("entries") or []) if e and e.get("id")
                       and (e.get("title") or "") not in ("[Private video]", "[Deleted video]")]
            if not entries:
                raise dl.DownloadError("Playlist vazia", "unavailable", url)
            count = data.get("playlist_count") or len(entries)
            if maxp:
                entries = entries[:maxp]
            total_dur = sum(int(e.get("duration") or 0) for e in entries)
            token = new_session(user_id=uid, mid=mid, kind="yt_list", entries=entries,
                                title=data.get("title") or "Playlist")
            extra = tr(uid, "yt_limit_items", n=maxp) if (maxp and count > maxp) else ""
            dur = f" • ⏱ {_fmt_dur(total_dur)}" if total_dur else ""
            get_session(token)["rebuild"] = lambda: _yt_kb("yp", token, uid, hq=True)
            ui_edit(chat_id, mid, tr(uid, "yt_list_text", title=esc((data.get("title") or "Playlist")[:120]),
                                     n=len(entries), dur=dur, extra=extra),
                    reply_markup=_yt_kb("yp", token, uid, hq=True))
            return

        # vídeo único: coleta formatos reais; se não der, usa oEmbed e tenta baixar mesmo assim
        url = info["video_url"]
        data = err = None
        if db.get_bool("yt_collect") and not dl.yt_down():
            try:
                data, _, _ = dl.youtube_info(url, ck, notify)
            except dl.DownloadError as e:
                err = e
                report_error(user, "YouTube", url, e)
        if data:
            title = data.get("title") or "Vídeo"
            author = data.get("uploader") or data.get("channel") or ""
            opts = yt_options(data, uid)
            note, dur = "", opts["duration"]
        else:
            meta = dl.yt_oembed(url)
            if not meta:
                raise err or dl.DownloadError("Não consegui ler o vídeo", "unavailable", url)
            title, author, dur, opts = meta["title"] or "Vídeo", meta["author"], 0, None
            note = tr(uid, "q_noinfo") if db.get_bool("yt_collect") else ""
        token = new_session(user_id=uid, mid=mid, kind="yt_video", vid=info["vid"], title=title, uploader=author)
        if data:
            try:
                get_session(token)["info_json"] = dl.save_info(data, token)
            except OSError:
                log.warning("não consegui salvar info.json")
        free_plan = bool(plans.max_height(uid))
        get_session(token)["rebuild"] = lambda: _yt_kb("yq", token, uid, opts, free=free_plan)
        ui_edit(chat_id, mid, _video_text(uid, title, author, dur, note),
                reply_markup=_yt_kb("yq", token, uid, opts, free=free_plan))
    except dl.DownloadError as e:
        report_error(user, "YouTube", info.get("video_url") or info.get("list_url") or "", e)
        ui_edit(chat_id, mid, fail_text(uid, e, 0))
        ui_unprotect(chat_id, mid)
    except Exception as e:  # noqa
        log.exception("yt_prepare")
        err = dl.DownloadError(str(e), "unknown", traceback.format_exc())
        report_error(user, "YouTube", "", err)
        ui_edit(chat_id, mid, fail_text(uid, err, 0))
        ui_unprotect(chat_id, mid)


def quality_name(uid, q: str) -> str:
    key = {"max": "qn_max", "mid": "qn_mid", "mp3": "qn_mp3"}.get(q)
    return tr(uid, key) if key else f"{q}p"


def yt_worker(quality, info_json=None):
    def w(entry, tmp, notify):
        url = f"https://www.youtube.com/watch?v={entry['id']}"
        res, att, _ = dl.youtube_download(url, quality, tmp, cookie_file("youtube"), notify,
                                          db.get_int("max_retries", 3), info_json=info_json)
        res.title = res.title or entry.get("title", "")
        icon = "🎵" if quality == "mp3" else "▶️"
        return res, att, f"{icon} <b>{esc((entry.get('title') or res.title)[:150])}</b>", url
    return w


# ── Spotify ───────────────────────────────────────────────────────────────────
SP_HEAD = "🎧 <b>Spotify</b>"


def handle_spotify(chat_id, user, url):
    st = ui_send(chat_id, f"{SP_HEAD}\n{tr(user, 'reading')}", clear=not is_busy(user.id))
    ui_protect(chat_id, st.message_id)
    threading.Thread(target=sp_prepare, args=(chat_id, user, url, st.message_id), daemon=True).start()


def sp_prepare(chat_id, user, url, mid):
    uid = user.id
    try:
        parsed = sp.parse_url(url)
        if not parsed:
            raise dl.DownloadError("Link do Spotify não reconhecido", "unavailable", url)
        kind, sid = parsed
        if kind != "track" and not plans.can_playlist(uid):
            ui_edit(chat_id, mid, plans.playlist_upsell(uid), reply_markup=offer_for(uid))
            ui_unprotect(chat_id, mid)
            return
        col = sp.fetch(kind, sid, db.get_int("max_playlist", 0))
        entries = [{"title": f"{t.artist} - {t.title}".strip(" -"), "track": t} for t in col.tracks]
        token = new_session(user_id=uid, mid=mid, kind="sp", entries=entries, name=col.name)
        header = f"🎧 <b>{esc(col.name[:100])}</b>"
        if kind == "track":
            if queue_full(uid):
                ui_edit(chat_id, mid, plans.queue_full_text(uid))
                ui_unprotect(chat_id, mid)
                return
            enqueue_batch(chat_id, user, token, header, entries, sp_worker, "spotify")
            return
        extra = tr(uid, "sp_extra", n=len(entries), total=col.total) if col.total > len(entries) else ""
        if col.source == "embed" and len(entries) >= 95:  # a página pública só lista ~100 faixas
            extra += tr(uid, "sp_embed_cap")
        n = len(entries)
        get_session(token)["rebuild"] = lambda: _sp_kb(uid, token, n)
        ui_edit(chat_id, mid, tr(uid, "sp_text", name=esc(col.name[:120]), n=n, extra=extra),
                reply_markup=_sp_kb(uid, token, n))
    except dl.DownloadError as e:
        report_error(user, "Spotify", url, e)
        ui_edit(chat_id, mid, fail_text(uid, e, 0))
        ui_unprotect(chat_id, mid)
    except Exception as e:  # noqa
        log.exception("sp_prepare")
        err = dl.DownloadError(str(e), "unknown", traceback.format_exc())
        report_error(user, "Spotify", url, err)
        ui_edit(chat_id, mid, fail_text(uid, err, 0))
        ui_unprotect(chat_id, mid)


def sp_worker(entry, tmp, notify):
    t = entry["track"]
    chain = sp.track_chain(t, tmp)
    res, att, _ = dl.run_chain(chain, notify, max(db.get_int("max_retries", 3), len(chain)))
    cap = f"🎧 <b>{esc(t.title[:150])}</b>\n{esc(t.artist[:150])}"
    return res, att, cap, f"spotify: {t.artist} - {t.title}"


# ── idioma ────────────────────────────────────────────────────────────────────
def language_kb(uid):
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.add(*[types.InlineKeyboardButton(name, callback_data=f"lg:{code}") for code, name in i18n.NAMES.items()])
    kb.add(types.InlineKeyboardButton(tr(uid, "lang_auto"), callback_data="lg:auto"))
    return kb


# ── botões inline ─────────────────────────────────────────────────────────────
@bot.callback_query_handler(func=lambda c: bool(c.data) and not c.data.startswith("adm:"))
def on_callback(c):
    if not allow_user(c.from_user):
        return bot.answer_callback_query(c.id)
    uid = c.from_user.id
    parts = c.data.split(":")
    act = parts[0]
    token = parts[1] if len(parts) > 1 else ""
    chat_id = c.message.chat.id
    if act == "pm":  # tela do plano Premium
        bot.answer_callback_query(c.id)
        plans.premium_screen(chat_id, c.from_user)
        return
    if act == "ch":  # canais vinculados
        return channels.on_callback(c)
    if act == "lg":  # escolha de idioma
        code = parts[1]
        i18n.set_override(uid, "" if code == "auto" else code)
        lang = i18n.note(uid, c.from_user.language_code)
        bot.answer_callback_query(c.id, i18n.NAMES.get(lang, lang))
        ui_done(chat_id, c.message.message_id)
        from commands import welcome_text
        ui_send(chat_id, welcome_text(c.from_user))
        return
    s = get_session(token)
    if not s or s.get("user_id") != uid:
        return bot.answer_callback_query(c.id, tr(uid, "cb_expired"))

    if act == "d":  # descrição (dado solicitado: não é apagado)
        bot.answer_callback_query(c.id)
        text = (s.get("description") or "").strip()
        bot.send_message(chat_id, tr(uid, "desc_title", text=esc(text[:3500])) if text else tr(uid, "no_desc"))
        return

    if act == "x":  # cancelar menu / remover da fila / parar lote em andamento
        s["cancel"].set()
        if s.get("running"):
            return bot.answer_callback_query(c.id, tr(uid, "cb_stopping"))
        bot.answer_callback_query(c.id, tr(uid, "cb_removed"))
        ui_done(chat_id, s["mid"])
        return

    if act == "dst":  # alterna o destino: este chat → canal 1 → canal 2 → ...
        chans = db.list_channels(uid)
        ids = [None] + [ch["chat_id"] for ch in chans]
        cur = s.get("dest")
        nxt = ids[(ids.index(cur) + 1) % len(ids)] if cur in ids else None
        if nxt is not None:
            ok_ch, _err = channels.check_post_access(nxt)
            if not ok_ch:
                return bot.answer_callback_query(c.id, tr(uid, "dst_alert"), show_alert=True)
        s["dest"] = nxt
        bot.answer_callback_query(c.id)
        try:
            bot.edit_message_reply_markup(chat_id, s["mid"], reply_markup=s["rebuild"]())
        except Exception as e:  # noqa
            log.debug("dst: %s", e)
        return

    if act == "yb":  # vídeo dentro de playlist
        bot.answer_callback_query(c.id)
        ui_edit(chat_id, s["mid"], f"{YT_HEAD}\n{tr(uid, 'collecting')}")
        threading.Thread(target=yt_prepare, args=(chat_id, c.from_user, s["yt"], s["mid"], parts[2]),
                         daemon=True).start()
        return

    if act in ("yq", "yp", "sp"):
        if s.get("started"):
            return bot.answer_callback_query(c.id, tr(uid, "cb_already"))
        user = c.from_user
        cap = plans.max_height(uid)
        q = parts[2] if len(parts) > 2 else ""
        if act == "yq" and cap and (q == "max" or (q.isdigit() and int(q) > cap)):
            return bot.answer_callback_query(c.id, tr(uid, "cb_lock_quality"), show_alert=True)
        if queue_full(uid):
            return bot.answer_callback_query(c.id, tr(uid, "cb_queue_full"), show_alert=True)
        s["started"] = True
        if act == "yq":
            entries = [{"id": s["vid"], "title": s["title"]}]
            header = f"▶️ <b>{esc(s['title'][:100])}</b> • {quality_name(uid, q)}"
            args = (chat_id, user, token, header, entries, yt_worker(q, s.get("info_json")), "youtube")
        elif act == "yp":
            header = f"📃 <b>{esc(s['title'][:90])}</b> • {quality_name(uid, q)}"
            args = (chat_id, user, token, header, s["entries"], yt_worker(q), "youtube")
        else:
            header = f"🎧 <b>{esc(s['name'][:100])}</b>"
            args = (chat_id, user, token, header, s["entries"], sp_worker, "spotify")
        pos = enqueue_batch(*args)
        bot.answer_callback_query(c.id, tr(uid, "cb_added", pos=pos) if pos else tr(uid, "cb_starting"))
