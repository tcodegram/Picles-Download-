"""Spotify: lê faixas/álbuns/playlists e baixa cada faixa buscando no YouTube."""
import json
import logging
import os
import re
import time
import unicodedata
from dataclasses import dataclass, field
from typing import List
from urllib.parse import urlparse

import requests

import downloader as dl
from config import SPOTIFY_CLIENT_ID, SPOTIFY_CLIENT_SECRET, cookie_file

log = logging.getLogger("mediabot.spotify")

_SP_RE = re.compile(r"open\.spotify\.com/(?:intl-[a-z-]+/)?(?:embed/)?(track|album|playlist)/([A-Za-z0-9]{10,30})")
_UA = dl.UA_DESKTOP


@dataclass
class Track:
    title: str
    artist: str
    duration_ms: int = 0
    album: str = ""


@dataclass
class Collection:
    kind: str
    sid: str
    name: str
    tracks: List[Track] = field(default_factory=list)
    total: int = 0
    source: str = ""


def parse_url(url: str):
    """Retorna (tipo, id) ou None. Resolve links curtos spotify.link."""
    host = (urlparse(url).hostname or "").lower()
    if host.endswith("spotify.link"):
        try:
            url = requests.get(url, headers={"User-Agent": _UA}, timeout=15, allow_redirects=True).url
        except requests.RequestException:
            return None
    m = _SP_RE.search(url)
    return (m.group(1), m.group(2)) if m else None


# ── API oficial (opcional, client credentials) ────────────────────────────────
_tok = {"v": None, "exp": 0.0}


def _api_token() -> str:
    if _tok["v"] and time.time() < _tok["exp"] - 30:
        return _tok["v"]
    r = requests.post("https://accounts.spotify.com/api/token", data={"grant_type": "client_credentials"},
                      auth=(SPOTIFY_CLIENT_ID, SPOTIFY_CLIENT_SECRET), timeout=15)
    r.raise_for_status()
    j = r.json()
    _tok["v"], _tok["exp"] = j["access_token"], time.time() + int(j.get("expires_in", 3600))
    return _tok["v"]


def _api_get(url, params=None):
    for attempt in (1, 2):
        r = requests.get(url, headers={"Authorization": f"Bearer {_api_token()}"}, params=params, timeout=20)
        if r.status_code == 401 and attempt == 1:
            _tok["v"] = None
            continue
        r.raise_for_status()
        return r.json()


def _track_from(t: dict, album: str = "") -> Track:
    return Track(
        title=t.get("name", "").strip(),
        artist=", ".join(a.get("name", "") for a in t.get("artists", []) if a.get("name")),
        duration_ms=int(t.get("duration_ms") or 0),
        album=album or (t.get("album") or {}).get("name", ""),
    )


def _fetch_api(kind: str, sid: str, limit: int) -> Collection:
    base = "https://api.spotify.com/v1"
    if kind == "track":
        j = _api_get(f"{base}/tracks/{sid}")
        return Collection(kind, sid, j["name"], [_track_from(j)], 1)
    if kind == "album":
        j = _api_get(f"{base}/albums/{sid}")
        items, nxt = list(j["tracks"]["items"]), j["tracks"].get("next")
        while nxt and (not limit or len(items) < limit):
            pj = _api_get(nxt)
            items += pj["items"]
            nxt = pj.get("next")
        return Collection(kind, sid, j["name"], [_track_from(i, j["name"]) for i in (items[:limit] if limit else items)],
                          j.get("total_tracks", len(items)))
    j = _api_get(f"{base}/playlists/{sid}", params={
        "fields": "name,tracks(total,next,items(track(name,duration_ms,artists(name),album(name))))"})
    items, nxt = list(j["tracks"]["items"]), j["tracks"].get("next")
    while nxt and (not limit or len(items) < limit):
        pj = _api_get(nxt)
        items += pj["items"]
        nxt = pj.get("next")
    tracks = [_track_from(i["track"]) for i in items if i.get("track")]
    return Collection(kind, sid, j["name"], tracks[:limit] if limit else tracks, j["tracks"].get("total", len(tracks)))


# ── Página embed (sem credenciais) ────────────────────────────────────────────
def _find_key(obj, key):
    if isinstance(obj, dict):
        if obj.get(key):
            return obj[key]
        for v in obj.values():
            r = _find_key(v, key)
            if r:
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = _find_key(v, key)
            if r:
                return r
    return None


def _clean(s) -> str:
    return re.sub(r"\s+", " ", str(s or "").replace("\xa0", " ")).strip()


def _ms(v) -> int:
    try:
        d = int(float(v or 0))
    except (TypeError, ValueError):
        return 0
    return d * 1000 if 0 < d < 1000 else d  # alguns formatos vêm em segundos


def parse_embed(html_text: str, kind: str) -> Collection:
    m = re.search(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', html_text, re.S)
    if not m:
        raise ValueError("embed sem __NEXT_DATA__")
    data = json.loads(m.group(1))
    entity = _find_key(data, "entity") or {}
    name = _clean(entity.get("name") or entity.get("title"))
    tl = entity.get("trackList") or _find_key(data, "trackList") or []
    tracks = []
    for t in tl:
        title = _clean(t.get("title") or t.get("name"))
        artist = _clean(t.get("subtitle") or ", ".join(
            a.get("name", "") for a in t.get("artists", []) if isinstance(a, dict)))
        if title:
            tracks.append(Track(title, artist, _ms(t.get("duration"))))
    if not tracks and kind == "track" and name:
        artists = entity.get("artists") or []
        artist = ", ".join(a.get("name", "") for a in artists if isinstance(a, dict)) or entity.get("subtitle", "")
        tracks.append(Track(name, _clean(artist), _ms(entity.get("duration"))))
    return Collection(kind, "", name, tracks, len(tracks))


def _fetch_embed(kind: str, sid: str) -> Collection:
    r = requests.get(f"https://open.spotify.com/embed/{kind}/{sid}", headers={"User-Agent": _UA}, timeout=20)
    r.raise_for_status()
    col = parse_embed(r.text, kind)
    col.sid = sid
    return col


def _fetch_og(sid: str) -> Collection:
    r = requests.get(f"https://open.spotify.com/track/{sid}", headers={"User-Agent": _UA}, timeout=20)
    r.raise_for_status()
    og = dl.extract_candidates(r.text)
    title = _clean(og["title"])
    desc = _clean(og["description"])
    first = desc.split("·")[0] if "·" in desc else ""
    artist = _clean(first.split("Spotify.")[-1]) if first else ""
    if not title:
        raise ValueError("og:title ausente")
    return Collection("track", sid, title, [Track(title, artist)], 1)


def fetch(kind: str, sid: str, limit: int = 0) -> Collection:
    """limit=0: sem limite (a página pública do Spotify só expõe ~100 faixas; a API traz tudo)."""
    errors = []
    attempts = []
    if SPOTIFY_CLIENT_ID and SPOTIFY_CLIENT_SECRET:
        attempts.append(("api", lambda: _fetch_api(kind, sid, limit)))
    attempts.append(("embed", lambda: _fetch_embed(kind, sid)))
    if kind == "track":
        attempts.append(("og", lambda: _fetch_og(sid)))
    for label, fn in attempts:
        try:
            col = fn()
            if col.tracks:
                col.total = max(col.total, len(col.tracks))
                col.source = label
                if limit:
                    col.tracks = col.tracks[:limit]
                return col
            errors.append(f"{label}: vazio")
        except Exception as e:  # noqa
            errors.append(f"{label}: {str(e)[:150]}")
    raise dl.DownloadError("Não consegui ler esse link do Spotify", "unavailable", " | ".join(errors))


# ── download das faixas ───────────────────────────────────────────────────────
_BAD = ("live", "cover", "karaoke", "instrumental", "remix", "sped up", "slowed", "reverb", "8d", "nightcore",
        "tribute", "reaction")


def pick_match(entries, title: str, artist: str, duration_ms: int = 0):
    want = f"{title} {artist}".lower()
    best, best_score = None, 1e9
    for e in entries:
        et = (e.get("title") or "").lower()
        dur = e.get("duration") or 0
        score = abs(dur - duration_ms / 1000.0) if (duration_ms and dur) else 15.0
        for w in _BAD:
            if w in et and w not in want:
                score += 40
        if dur and dur > 900 and (not duration_ms or duration_ms / 1000 < 900):
            score += 100  # coletâneas/mixes
        ch = (e.get("channel") or e.get("uploader") or "").lower()
        if ch.endswith("- topic") or "vevo" in ch or (artist and artist.lower().split(",")[0] in ch):
            score -= 5
        if score < best_score:
            best, best_score = e, score
    return best


def _finish(res, track):
    for it in res.items:
        if it.kind == "audio" and it.path.lower().endswith(".mp3"):
            dl.tag_mp3(it.path, track.title, track.artist, track.album)
            if os.path.getsize(it.path) > dl.MAX_UPLOAD_BYTES:
                raise dl.DownloadError("Faixa grande demais", "too_large", it.path)
    res.title, res.uploader, res.method = track.title, track.artist, "spotify"
    return res


def _norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def sc_accept(entry: dict, track: Track) -> bool:
    """SoundCloud tem muito upload não oficial: exige duração parecida e todas as palavras do título."""
    dur = entry.get("duration") or 0
    if track.duration_ms and dur and abs(dur - track.duration_ms / 1000) > 12:
        return False
    et = _norm(entry.get("title") or "")
    core = _norm(re.split(r"[(\[\-]", track.title)[0])
    if core and not all(w in et.split() for w in core.split()):
        return False
    want = f"{track.title} {track.artist}".lower()
    return not any(w in et for w in _BAD if w not in want)


def track_chain(track: Track, out_dir: str):
    """Saudável: YouTube → YouTube → SoundCloud → YouTube. Com o YouTube caído: só SoundCloud (rápido)."""
    cookies = cookie_file("youtube")
    queries = [f"{track.artist} - {track.title}", f"{track.title} {track.artist} official audio",
               f"{track.title} {track.artist}"]
    n = len(dl.YT_PROFILES)
    first = dl._yt_best["i"]

    def yt_try(q, pi):
        def fn():
            try:
                prof = dl.YT_PROFILES[pi % n][1]
                entries = dl.yt_search(q, cookies, n=6, yt=prof)
                best = pick_match(entries, track.title, track.artist, track.duration_ms)
                if not best:
                    raise dl.DownloadError("Nenhum resultado", "unknown", f"busca sem resultados: {q}")
                url = best.get("url") or ""
                if not url.startswith("http"):
                    url = f"https://www.youtube.com/watch?v={best['id']}"
                res = dl.ytdlp_download(url, out_dir, cookies=cookies, audio_only=True, audio_quality="192K", yt=prof)
                dl._yt_mark(True)
                return _finish(res, track)
            except dl.DownloadError as e:
                dl._yt_mark(False, e.kind)
                raise
        return fn

    def sc_try(q):
        def fn():
            entries = [e for e in dl.yt_search(q, None, n=10, engine="scsearch") if sc_accept(e, track)]
            best = pick_match(entries, track.title, track.artist, track.duration_ms)
            if not best:
                raise dl.DownloadError("Nada compatível no SoundCloud", "unknown", f"scsearch sem match: {q}")
            res = dl.ytdlp_download(best["url"], out_dir, audio_only=True, audio_quality="192K")
            return _finish(res, track)
        return fn

    if dl.yt_down():
        return [("SoundCloud", sc_try(queries[0])), ("SoundCloud 2", sc_try(queries[1]))]
    return [("YouTube", yt_try(queries[0], first)),
            ("YouTube 2", yt_try(queries[1], first + 1)),
            ("SoundCloud", sc_try(queries[0])),
            ("YouTube 3", yt_try(queries[2], first + 2))]
