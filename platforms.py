"""Detecção de plataformas e parsing de links."""
import re
from urllib.parse import parse_qs, urlparse

PLATFORMS = {
    "instagram": {"name": "Instagram", "emoji": "📸"},
    "tiktok": {"name": "TikTok", "emoji": "🎵"},
    "facebook": {"name": "Facebook", "emoji": "📘"},
    "pinterest": {"name": "Pinterest", "emoji": "📌"},
    "youtube": {"name": "YouTube", "emoji": "▶️"},
    "spotify": {"name": "Spotify", "emoji": "🎧"},
}

_HOSTS = {
    "instagram": ("instagram.com", "instagr.am"),
    "tiktok": ("tiktok.com",),
    "facebook": ("facebook.com", "fb.watch", "fb.com", "fb.me"),
    "pinterest": ("pin.it",),
    "youtube": ("youtube.com", "youtu.be", "youtube-nocookie.com"),
    "spotify": ("spotify.com", "spotify.link"),
}


def _host(url: str) -> str:
    try:
        return (urlparse(url).hostname or "").lower()
    except ValueError:
        return ""


def detect_platform(url: str):
    host = _host(url)
    if not host:
        return None
    if re.search(r"(^|\.)pinterest\.[a-z.]{2,}$", host):
        return "pinterest"
    for key, domains in _HOSTS.items():
        if any(host == d or host.endswith("." + d) for d in domains):
            return key
    return None


def extract_url(text: str):
    """Acha o primeiro link suportado no texto (aceita sem https://)."""
    text = text or ""
    for m in re.finditer(r"https?://[^\s<>\"']+", text):
        url = m.group(0).rstrip(".,;:!?)]}»”'\"")
        if detect_platform(url):
            return url
    for tok in text.split():
        if "." in tok and not tok.startswith("http"):
            cand = "https://" + tok.rstrip(".,;:!?)]}»”'\"")
            if detect_platform(cand):
                return cand
    return None


def _mix_vid(lst):
    """Mixes automáticos (RD + id do vídeo) — devolve o id do vídeo inicial, se houver."""
    if lst and lst.startswith("RD") and not lst.startswith("RDCLAK") and re.fullmatch(r"[\w-]{11}", lst[2:]):
        return lst[2:]
    return None


def yt_parse(url: str) -> dict:
    """kind: video | playlist | both | unknown"""
    p = urlparse(url)
    host = (p.hostname or "").lower()
    q = parse_qs(p.query)
    parts = [x for x in p.path.split("/") if x]
    vid = None
    if host.endswith("youtu.be"):
        vid = parts[0] if parts else None
    elif parts and parts[0] in ("shorts", "live", "embed", "v") and len(parts) > 1:
        vid = parts[1]
    else:
        vid = (q.get("v") or [None])[0]
    lst = (q.get("list") or [None])[0]
    if lst and vid:
        kind = "both"
    elif lst:
        kind = "playlist"
    elif vid:
        kind = "video"
    else:
        kind = "unknown"
    start = vid or _mix_vid(lst)
    if lst and (lst.startswith("RD") and start):
        # Mixes só abrem com um vídeo inicial: usamos a URL watch?v=...&list=...
        list_url = f"https://www.youtube.com/watch?v={start}&list={lst}"
    elif lst:
        list_url = f"https://www.youtube.com/playlist?list={lst}"
    else:
        list_url = None
    return {
        "kind": kind,
        "vid": vid,
        "list": lst,
        "video_url": f"https://www.youtube.com/watch?v={vid}" if vid else None,
        "list_url": list_url,
        "mix": bool(lst and lst.startswith("RD") and not lst.startswith("RDCLAK")),
    }


def validate_url(pkey: str, url: str):
    """Chave do texto de erro se o link não for de um conteúdo específico (perfil, board...). None se ok."""
    p = urlparse(url)
    host, path = (p.hostname or "").lower(), p.path.lower()
    if pkey == "instagram":
        if host.endswith("instagr.am") or re.search(r"/(p|reel|reels|tv|stories|share)/", path):
            return None
        return "val_instagram"
    if pkey == "tiktok":
        if host in ("vm.tiktok.com", "vt.tiktok.com") or re.search(r"/(video|photo|v|t)/", path):
            return None
        return "val_tiktok"
    if pkey == "pinterest":
        if host.endswith("pin.it") or "/pin/" in path:
            return None
        return "val_pinterest"
    return None


SUPPORTED_LINE = " • ".join(f"{v['emoji']} {v['name']}" for v in PLATFORMS.values())
