"""Camada de download: yt-dlp, gallery-dl, scraping genérico, ffmpeg e motor de tentativas."""
import html as _html
import json
import logging
import mimetypes
import os
import platform as _platform
import re
import shutil
import site
import subprocess
import sys
import threading
import time
import zipfile
from dataclasses import dataclass, field
from typing import Callable, List
from urllib.parse import urlparse

import requests

from config import DATA_DIR, MAX_UPLOAD_BYTES, TMP_DIR, YT_CONCURRENCY, YT_PROXY, cookie_file

log = logging.getLogger("mediabot.dl")

PY = sys.executable
FFMPEG = shutil.which("ffmpeg") or "ffmpeg"
FFPROBE = shutil.which("ffprobe") or "ffprobe"

UA_DESKTOP = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36")
UA_MOBILE = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) AppleWebKit/605.1.15 "
             "(KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1")

VIDEO_EXT = {".mp4", ".mkv", ".webm", ".mov", ".m4v"}
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp", ".avif", ".heic", ".bmp"}
AUDIO_EXT = {".mp3", ".m4a", ".opus", ".ogg", ".aac", ".wav"}
YT_HEIGHTS = (1080, 720, 480, 360, 240)
HARD_MAX_BYTES = 8 * 1024 ** 3  # acima disso nem tentamos enviar (o envio usa MTProto ou partes)


# ── erros ─────────────────────────────────────────────────────────────────────
USER_MESSAGES = {
    "auth": "O site pediu login ou bloqueou o acesso do servidor. O administrador foi avisado.",
    "unavailable": "O conteúdo parece privado, removido ou indisponível.",
    "too_large": "O arquivo é grande demais para ser enviado.",
    "disk": "O servidor ficou sem espaço em disco para este arquivo.",
    "network": "Instabilidade de conexão ou limite do site. Tente de novo em alguns minutos.",
    "memory": "O servidor ficou sem memória ao processar o YouTube. O administrador foi avisado.",
    "js": "O YouTube exige um componente técnico que ainda não está pronto no servidor. O administrador foi avisado.",
    "format": "O YouTube não liberou os formatos deste vídeo para o servidor. O administrador foi avisado.",
    "unknown": "Não consegui baixar este link.",
}


class DownloadError(Exception):
    def __init__(self, message: str = "", kind: str = "unknown", detail: str = ""):
        super().__init__(message)
        self.kind = kind
        self.detail = detail or message
        self.label = ""
        self.custom = ""

    @property
    def user_message(self) -> str:
        return self.custom or USER_MESSAGES.get(self.kind, USER_MESSAGES["unknown"])

    def user_text(self, lang: str = "pt") -> str:
        """Mensagem para o usuário no idioma dele."""
        import i18n
        return i18n.t(lang, f"err_{self.kind}") if f"err_{self.kind}" in i18n.LANGS["pt"] else self.user_message


def classify_error(text: str) -> str:
    t = (text or "").lower()
    if any(k in t for k in ("no space left", "disk quota exceeded", "errno 28")):
        return "disk"
    if any(k in t for k in ("returncode: -9", "returncode=-9", "out of memory", "heap out of memory", "killed")):
        return "memory"
    if any(k in t for k in ("javascript runtime", "no supported javascript", "ejs", "challenge solving",
                            "n challenge", "nsig", "[jsc", "error solving")):
        return "js"
    if any(k in t for k in ("sign in to confirm", "not a bot", "login required", "log in", "use --cookies",
                            "rate-limit", "rate limit", "checkpoint", "confirm your age", "age-restricted",
                            "requires login", "cookies")):
        return "auth"
    if "requested format is not available" in t or "no video formats" in t:
        return "format"
    if any(k in t for k in ("larger than", "too large", "file is larger")):
        return "too_large"
    if any(k in t for k in ("private", "not available", "unavailable", "removed", "deleted",
                            "does not exist", "no video", "not found", "404", "unsupported url",
                            "no media", "no results")):
        return "unavailable"
    if any(k in t for k in ("timed out", "timeout", "connection", "temporary failure", "name or service",
                            "network", "http error 5", "429", "too many requests", "reset by peer")):
        return "network"
    return "unknown"


_PRIORITY = ("disk", "memory", "js", "auth", "format", "too_large", "unavailable", "network", "unknown")


def combine_errors(errors: List[DownloadError]) -> DownloadError:
    if not errors:
        return DownloadError("Falha desconhecida")
    kind = next((k for k in _PRIORITY if any(e.kind == k for e in errors)), "unknown")
    detail = "\n".join(f"[{e.label or '?'}/{e.kind}] {e.detail[:400]}" for e in errors)
    out = DownloadError(str(errors[-1]), kind, detail)
    out.label = errors[-1].label
    return out


# ── modelos ───────────────────────────────────────────────────────────────────
@dataclass
class Item:
    path: str
    kind: str  # video | image | animation | audio


@dataclass
class Result:
    items: List[Item] = field(default_factory=list)
    title: str = ""
    description: str = ""
    uploader: str = ""
    duration: int = 0
    method: str = ""


# ── utilitários ───────────────────────────────────────────────────────────────
def _run(cmd, timeout=300, env=None):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        raise DownloadError("Tempo esgotado", "network", f"timeout: {' '.join(map(str, cmd[:6]))}")
    except FileNotFoundError as e:
        raise DownloadError("Ferramenta ausente", "unknown", str(e))


def _read_int(path):
    try:
        with open(path) as f:
            v = f.read().strip()
        return None if v == "max" else int(v)
    except (OSError, ValueError):
        return None


def mem_info():
    """(usado_MB, limite_MB|None) do contêiner (cgroup v2/v1) ou None se não der para ler."""
    for lim, cur in (("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory.current"),
                     ("/sys/fs/cgroup/memory/memory.limit_in_bytes", "/sys/fs/cgroup/memory/memory.usage_in_bytes")):
        used = _read_int(cur)
        if used is not None:
            limit = _read_int(lim)
            if limit and limit > 1 << 50:
                limit = None
            return used // 1048576, (limit // 1048576 if limit else None)
    return None


def _js_env(yt=None):
    """Limita o heap do V8 (node/deno) a ~45% da RAM do contêiner e, no perfil jitless, desliga o JIT."""
    env = dict(os.environ)
    flags = []
    if (yt or {}).get("jitless"):
        flags.append("--jitless")
    mi = mem_info()
    if mi and mi[1]:
        flags.append(f"--max-old-space-size={max(128, int(mi[1] * 0.45))}")
    if flags:
        env["NODE_OPTIONS"] = " ".join(flags)
        env["DENO_V8_FLAGS"] = ",".join(flags)
    return env


_yt_sem = threading.Semaphore(YT_CONCURRENCY)


def _run_yt(cmd, timeout, url, heavy=True, yt=None):
    """yt-dlp no YouTube: ambiente com heap limitado e, nas operações pesadas, uma por vez."""
    if not _is_yt(url):
        return _run(cmd, timeout)
    env = _js_env(yt)
    if heavy:
        with _yt_sem:
            return _run(cmd, timeout, env)
    return _run(cmd, timeout, env)


def _tail(text: str, n: int = 700) -> str:
    text = (text or "").strip()
    return text[-n:]


def _short(line: str, n: int = 300) -> str:
    return line if len(line) <= n else line[:n] + "…"


def _err_text(stderr: str) -> str:
    """Resume o stderr do yt-dlp: linhas ERROR + avisos de JS (só o começo de cada linha)."""
    lines = [l.strip() for l in (stderr or "").splitlines() if l.strip()]
    errs = [_short(l) for l in lines if l.startswith("ERROR")][-2:]
    js = [_short(l) for l in lines if any(k in l.lower() for k in ("javascript", "ejs", "challenge", "[jsc"))][:2]
    return _tail("\n".join(errs + js), 900) if (errs or js) else _short(_tail(stderr), 600)


def clear_dir(path: str):
    for name in os.listdir(path):
        p = os.path.join(path, name)
        try:
            if os.path.isfile(p) or os.path.islink(p):
                os.remove(p)
            elif os.path.isdir(p):
                shutil.rmtree(p, ignore_errors=True)
        except OSError:
            pass


def collect(out_dir: str) -> List[Item]:
    items = []
    for name in sorted(os.listdir(out_dir)):
        p = os.path.join(out_dir, name)
        if not os.path.isfile(p) or os.path.getsize(p) == 0:
            continue
        ext = os.path.splitext(name)[1].lower()
        if ext in VIDEO_EXT:
            kind = "video"
        elif ext in IMAGE_EXT:
            kind = "image"
        elif ext == ".gif":
            kind = "animation"
        elif ext in AUDIO_EXT:
            kind = "audio"
        else:
            continue
        items.append(Item(p, kind))
    return items


def _info_from(infos: list) -> dict:
    if not infos:
        return {}
    i = infos[0]
    return {
        "title": (i.get("title") or "")[:300],
        "description": (i.get("description") or "")[:4000],
        "uploader": i.get("uploader") or i.get("channel") or "",
        "duration": int(i.get("duration") or 0),
    }


# ── yt-dlp ────────────────────────────────────────────────────────────────────
def js_runtime():
    """(nome, caminho) do runtime JavaScript disponível, ou None."""
    local = os.path.join(DATA_DIR, "bin", "deno")
    if os.path.isfile(local) and os.access(local, os.X_OK):
        return "deno", local
    for name in ("deno", "node", "bun"):
        p = shutil.which(name)
        if p:
            return name, p
    for cand in (os.path.join(os.path.dirname(PY), "deno"), os.path.join(site.getuserbase(), "bin", "deno")):
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return "deno", cand
    return None


YT_PROFILES = [
    ("padrão", {}),
    ("jitless", {"jitless": True}),                      # V8 sem JIT: menos memória e funciona em sandboxes restritos
    ("quickjs", {"runtime": "quickjs", "jitless": True}),  # runtime leve (se instalado)
    ("android_vr", {"clients": "android_vr", "cookies": False}),
    ("tv+safari", {"clients": "tv,web_safari"}),
]
_yt_best = {"i": 0}  # último perfil que funcionou (começamos por ele nas próximas vezes)


def _is_yt(url: str) -> bool:
    return "youtu" in url or url.startswith(("ytsearch", "ytmsearch"))


def qjs_runtime():
    local = os.path.join(DATA_DIR, "bin", "qjs")
    if os.path.isfile(local) and os.access(local, os.X_OK):
        return "quickjs", local
    p = shutil.which("qjs")
    return ("quickjs", p) if p else None


def _ytdlp_base(remote: bool = True, runtime=None):
    # O YouTube exige um runtime JS (deno/node/quickjs) + componentes EJS para liberar os formatos.
    cmd = [PY, "-m", "yt_dlp", "--no-colors"]
    if remote:
        cmd += ["--remote-components", "ejs:github"]
    rt = (qjs_runtime() if runtime == "quickjs" else None) or js_runtime()
    if rt:
        cmd += ["--js-runtimes", f"{rt[0]}:{rt[1]}"]
    return cmd


def _build(url, cookies=None, alt=False, yt=None) -> list:
    """Monta a base do comando yt-dlp (perfil do YouTube, cookies, proxy)."""
    yt = yt or {}
    is_yt = _is_yt(url)
    cmd = _ytdlp_base(yt.get("remote", True), yt.get("runtime"))
    if is_yt and yt.get("clients"):
        cmd += ["--extractor-args", f"youtube:player_client={yt['clients']}"]
    if alt and not is_yt:
        cmd += ["--user-agent", UA_MOBILE, "--add-header", "Accept-Language:pt-BR,pt;q=0.9,en;q=0.8"]
    if cookies and yt.get("cookies", True):
        cmd += ["--cookies", cookies]
    if is_yt and YT_PROXY:
        cmd += ["--proxy", YT_PROXY]
    return cmd


def ytdlp_download(url, out_dir, cookies=None, fmt=None, audio_only=False, audio_quality="192K",
                   no_playlist=True, alt=False, playlist_end=10, timeout=900, yt=None,
                   sort=None, from_info=False) -> Result:
    """from_info=True: `url` é um arquivo .info.json já extraído (evita resolver o desafio de JS de novo)."""
    clear_dir(out_dir)
    eff = "https://youtu.be/from-info" if from_info else url
    cmd = _build(eff, cookies, alt, yt) + [
        "--no-progress", "--restrict-filenames",
        "-o", os.path.join(out_dir, "%(autonumber)03d_%(id).50s.%(ext)s"),
        "-j", "--no-simulate",
        "--socket-timeout", "30", "--retries", "3", "--fragment-retries", "3",
        "--concurrent-fragments", "4",
    ]
    if audio_only:
        cmd += ["-f", "bestaudio/best", "-x", "--audio-format", "mp3", "--audio-quality", audio_quality]
    else:
        cmd += ["-f", fmt or "bv*+ba/b", "--merge-output-format", "mp4"]
        if sort:
            cmd += ["-S", sort]
    cmd += ["--no-playlist"] if no_playlist else ["--yes-playlist", "--playlist-end", str(playlist_end)]
    cmd += ["--load-info-json", url] if from_info else [url]

    p = _run_yt(cmd, timeout, eff, yt=yt)
    infos = []
    for line in (p.stdout or "").splitlines():
        line = line.strip()
        if line.startswith("{"):
            try:
                infos.append(json.loads(line))
            except ValueError:
                pass
    items = collect(out_dir)
    if audio_only:
        items = [i for i in items if i.kind == "audio"]
    elif any(i.kind in ("video", "image", "animation") for i in items):
        items = [i for i in items if i.kind != "audio"]
    if not items:
        err = _err_text(p.stderr)
        raise DownloadError("yt-dlp não retornou arquivos", classify_error(err), err or f"rc={p.returncode}")
    return Result(items=items, method="yt-dlp-alt" if alt else "yt-dlp", **_info_from(infos))


def yt_info(url, cookies=None, playlist=False, alt=False, max_items=50, yt=None, timeout=180) -> dict:
    cmd = _build(url, cookies, alt, yt) + ["-J", "--socket-timeout", "30"]
    if playlist:
        cmd += ["--flat-playlist", "--yes-playlist"]
        if max_items and max_items > 0:
            cmd += ["--playlist-end", str(max_items)]
    else:
        cmd += ["--no-playlist"]
    cmd.append(url)
    p = _run_yt(cmd, timeout, url, heavy=not playlist, yt=yt)
    if p.returncode != 0 or not (p.stdout or "").strip():
        err = _err_text(p.stderr)
        raise DownloadError("Falha ao ler informações", classify_error(err), err)
    try:
        return json.loads(p.stdout)
    except ValueError:
        raise DownloadError("Resposta inválida do yt-dlp", "unknown", _tail(p.stdout))


def yt_search(query: str, cookies=None, n: int = 5, yt=None, engine: str = "ytsearch") -> list:
    target = f"{engine}{n}:{query}"
    cmd = _build(target, cookies, False, yt) + ["-J", "--flat-playlist", "--socket-timeout", "30", target]
    p = _run(cmd, 120)
    if p.returncode != 0 or not (p.stdout or "").strip():
        err = _err_text(p.stderr)
        raise DownloadError("Busca falhou", classify_error(err), err)
    try:
        return [e for e in (json.loads(p.stdout).get("entries") or []) if e and (e.get("id") or e.get("url"))]
    except ValueError:
        raise DownloadError("Busca inválida", "unknown", _tail(p.stdout))


def yt_oembed(url: str):
    """Título/canal/miniatura via oEmbed: rápido e quase sempre livre do bloqueio anti-bot."""
    try:
        r = requests.get("https://www.youtube.com/oembed", params={"url": url, "format": "json"},
                         headers={"User-Agent": UA_DESKTOP}, timeout=10)
        if r.status_code == 200:
            j = r.json()
            return {"title": j.get("title", ""), "author": j.get("author_name", ""),
                    "thumb": j.get("thumbnail_url", "")}
    except (requests.RequestException, ValueError):
        pass
    return None


def youtube_selftest(url="https://www.youtube.com/watch?v=jNQXAC9IVRw", progress=None):
    """Testa cada perfil de extração no vídeo público 'Me at the zoo'. Retorna [(perfil, ok, resumo)]."""
    ck = cookie_file("youtube")
    out = []
    for i, (label, prof) in enumerate(YT_PROFILES):
        t0 = time.time()
        try:
            info = yt_info(url, ck, yt=prof, timeout=90)
            fm = info.get("formats") or []
            hs = sorted({f.get("height") for f in fm if f.get("height")}, reverse=True)
            out.append((label, bool(hs), f"{len(fm)} formatos • alturas {hs[:5]} • {time.time() - t0:.0f}s"))
            if hs and not any(r[1] for r in out[:-1]):
                _yt_best["i"] = i
        except DownloadError as e:
            out.append((label, False, f"[{e.kind}] {e.detail[:300]}"))
        if progress:
            progress(list(out))
    return out


def _vfmt(h: int) -> str:
    # Prefere H.264 + AAC (compatível com todos os players do Telegram)
    return (f"bv*[height<={h}][vcodec^=avc1]+ba[ext=m4a]/bv*[height<={h}]+ba/b[height<={h}]/b")


# ── gallery-dl ────────────────────────────────────────────────────────────────
def gallerydl_download(url, out_dir, cookies=None, timeout=300) -> Result:
    clear_dir(out_dir)
    cmd = [PY, "-m", "gallery_dl", "-D", out_dir, "--write-metadata", "--range", "1-20"]
    if cookies:
        cmd += ["--cookies", cookies]
    cmd.append(url)
    p = _run(cmd, timeout)
    items = collect(out_dir)
    if not items:
        err = _tail((p.stderr or "") + "\n" + (p.stdout or ""))
        raise DownloadError("gallery-dl não retornou arquivos", classify_error(err), err)
    desc = title = ""
    for name in sorted(os.listdir(out_dir)):
        if name.endswith(".json"):
            try:
                with open(os.path.join(out_dir, name), encoding="utf-8") as f:
                    d = json.load(f)
                desc = desc or next((str(d[k]) for k in ("description", "content", "caption", "text") if d.get(k)), "")
                title = title or str(d.get("title") or "")
            except (OSError, ValueError):
                pass
    return Result(items=items, title=title[:300], description=desc[:4000], method="gallery-dl")


# ── scraping genérico (og:video / og:image / JSON embutido) ───────────────────
def _meta_values(html_text: str, names) -> list:
    out = []
    for m in re.finditer(r"<meta\s+[^>]*>", html_text, re.I):
        tag = m.group(0)
        key = re.search(r'(?:property|name)\s*=\s*["\']([^"\']+)["\']', tag, re.I)
        val = re.search(r'content\s*=\s*["\']([^"\']*)["\']', tag, re.I)
        if key and val and key.group(1).lower() in names:
            out.append(_html.unescape(val.group(1)))
    return out


_JSON_KEYS = r"playUrl|play_url|videoUrl|video_url|contentUrl|srcNoMark|downloadUrl|mp4Url|url_no_watermark"


def _unescape_url(u: str) -> str:
    return (u.replace("\\u002F", "/").replace("\\u0026", "&").replace("\\/", "/")
             .replace("&amp;", "&"))


def extract_candidates(html_text: str) -> dict:
    videos = _meta_values(html_text, {"og:video", "og:video:url", "og:video:secure_url", "twitter:player:stream"})
    for m in re.finditer(r'"(?:%s)"\s*:\s*"(https?:[^"]+)"' % _JSON_KEYS, html_text):
        videos.append(_unescape_url(m.group(1)))
    videos = [u for u in dict.fromkeys(videos) if u.startswith("http")]
    videos.sort(key=lambda u: 0 if ".mp4" in u.lower() else 1)
    images = [u for u in dict.fromkeys(_meta_values(html_text, {"og:image", "og:image:secure_url", "twitter:image"}))
              if u.startswith("http")]
    title = (_meta_values(html_text, {"og:title"}) or [""])[0]
    desc = (_meta_values(html_text, {"og:description", "description"}) or [""])[0]
    return {"videos": videos, "images": images, "title": title, "description": desc}


def _download_file(url, dest_dir, base, headers, max_bytes=200 * 1024 * 1024) -> str:
    try:
        with requests.get(url, headers=headers, stream=True, timeout=(10, 60), allow_redirects=True) as r:
            if r.status_code >= 400:
                raise DownloadError(f"HTTP {r.status_code}",
                                    "unavailable" if r.status_code in (403, 404, 410) else "network", url)
            ctype = r.headers.get("content-type", "").split(";")[0].strip().lower()
            if ctype.startswith("text/") or "json" in ctype:
                raise DownloadError("Resposta não é mídia", "unavailable", f"{ctype} {url}")
            ext = mimetypes.guess_extension(ctype) or os.path.splitext(urlparse(url).path)[1] or ".bin"
            if ext == ".jpe":
                ext = ".jpg"
            path = os.path.join(dest_dir, base + ext)
            written = 0
            with open(path, "wb") as f:
                for chunk in r.iter_content(262144):
                    if not chunk:
                        continue
                    written += len(chunk)
                    if written > max_bytes:
                        raise DownloadError("Arquivo muito grande", "too_large", url)
                    f.write(chunk)
        return path
    except requests.RequestException as e:
        raise DownloadError("Falha de rede", "network", str(e))


def generic_scrape(url, out_dir) -> Result:
    clear_dir(out_dir)
    headers = {"User-Agent": UA_MOBILE, "Accept-Language": "pt-BR,pt;q=0.9,en;q=0.8"}
    try:
        r = requests.get(url, headers=headers, timeout=25, allow_redirects=True)
    except requests.RequestException as e:
        raise DownloadError("Falha de rede", "network", str(e))
    if r.status_code >= 400:
        raise DownloadError(f"HTTP {r.status_code}", "unavailable" if r.status_code in (403, 404, 410) else "network", url)
    cand = extract_candidates(r.text)
    last = None
    for i, vurl in enumerate(cand["videos"][:4]):
        try:
            _download_file(vurl, out_dir, f"{i:03d}_video", headers)
            break
        except DownloadError as e:
            last = e
    if not collect(out_dir):
        for i, iurl in enumerate(cand["images"][:2]):
            tries = [iurl]
            if "pinimg.com" in iurl:
                tries.insert(0, re.sub(r"/\d+x/", "/originals/", iurl))
            for u in tries:
                try:
                    _download_file(u, out_dir, f"{i:03d}_image", headers)
                    break
                except DownloadError as e:
                    last = e
            if collect(out_dir):
                break
    items = collect(out_dir)
    if not items:
        raise DownloadError("Nenhuma mídia encontrada na página", last.kind if last else "unavailable",
                            last.detail if last else f"sem og:video/og:image em {url}")
    return Result(items=items, title=cand["title"][:300], description=cand["description"][:4000], method="scrape")


# ── ffmpeg ────────────────────────────────────────────────────────────────────
def ensure_mp4(path: str) -> str:
    if path.lower().endswith(".mp4"):
        return path
    out = os.path.splitext(path)[0] + "_c.mp4"
    p = _run([FFMPEG, "-y", "-i", path, "-c", "copy", "-movflags", "+faststart", out], 300)
    if p.returncode != 0 or not os.path.exists(out):
        p = _run([FFMPEG, "-y", "-i", path, "-c:v", "libx264", "-preset", "veryfast", "-crf", "26",
                  "-c:a", "aac", "-movflags", "+faststart", out], 900)
    if p.returncode == 0 and os.path.exists(out) and os.path.getsize(out) > 0:
        os.remove(path)
        return out
    return path


def shrink_video(path: str) -> bool:
    out = os.path.splitext(path)[0] + "_s.mp4"
    for h, crf in ((720, 29), (480, 32), (360, 35)):
        p = _run([FFMPEG, "-y", "-i", path, "-vf", f"scale=-2:'min({h},ih)'", "-c:v", "libx264",
                  "-preset", "veryfast", "-crf", str(crf), "-c:a", "aac", "-b:a", "96k",
                  "-movflags", "+faststart", out], 900)
        if p.returncode == 0 and os.path.exists(out) and os.path.getsize(out) <= MAX_UPLOAD_BYTES:
            os.replace(out, path)
            return True
    if os.path.exists(out):
        os.remove(out)
    return False


def normalize_image(path: str) -> str:
    if os.path.splitext(path)[1].lower() in {".webp", ".avif", ".heic", ".bmp"}:
        out = os.path.splitext(path)[0] + ".jpg"
        p = _run([FFMPEG, "-y", "-i", path, "-frames:v", "1", "-q:v", "2", out], 60)
        if p.returncode == 0 and os.path.exists(out):
            os.remove(path)
            return out
    return path


def probe_duration(path: str) -> int:
    try:
        p = _run([FFPROBE, "-v", "error", "-show_entries", "format=duration", "-of", "json", path], 30)
        return int(float((json.loads(p.stdout or "{}").get("format") or {}).get("duration") or 0))
    except Exception:
        return 0


def probe_video(path: str) -> dict:
    """largura/altura (considerando rotação) e duração, para o envio via MTProto."""
    try:
        p = _run([FFPROBE, "-v", "error", "-select_streams", "v:0", "-show_entries",
                  "stream=width,height:stream_side_data=rotation:format=duration", "-of", "json", path], 30)
        d = json.loads(p.stdout or "{}")
        st = (d.get("streams") or [{}])[0]
        w, h = int(st.get("width") or 0), int(st.get("height") or 0)
        rot = next((abs(int(x.get("rotation", 0))) for x in st.get("side_data_list", []) if "rotation" in x), 0)
        if rot in (90, 270):
            w, h = h, w
        return {"width": w, "height": h, "duration": int(float((d.get("format") or {}).get("duration") or 0))}
    except Exception:
        return {"width": 0, "height": 0, "duration": 0}


def make_thumb(video_path: str, out_path: str):
    """Quadro do vídeo (JPEG 320 px) usado como miniatura no envio via MTProto."""
    p = _run([FFMPEG, "-y", "-ss", "1", "-i", video_path, "-frames:v", "1", "-vf", "scale=320:-2", out_path], 60)
    if p.returncode != 0 or not os.path.exists(out_path):
        p = _run([FFMPEG, "-y", "-i", video_path, "-frames:v", "1", "-vf", "scale=320:-2", out_path], 60)
    return out_path if p.returncode == 0 and os.path.exists(out_path) else None


def split_media(path: str, limit: int) -> List[str]:
    """Divide um vídeo/áudio em partes ≤ limit bytes SEM reencodar (mantém a qualidade)."""
    import math
    import glob
    size = os.path.getsize(path)
    dur = probe_duration(path)
    if not dur:
        raise DownloadError("Não consegui medir a duração para dividir", "too_large", path)
    base, ext = os.path.splitext(path)
    n = max(2, math.ceil(size / (limit * 0.8)))  # margem: os cortes caem em quadros-chave
    for _ in range(4):
        for old in glob.glob(f"{base}_p[0-9][0-9][0-9]{ext}"):
            os.remove(old)
        seg = max(2, int(dur / n))
        cmd = [FFMPEG, "-y", "-i", path, "-map", "0:v:0?", "-map", "0:a:0?", "-c", "copy", "-f", "segment",
               "-segment_time", str(seg), "-reset_timestamps", "1"]
        if ext.lower() == ".mp4":
            cmd += ["-segment_format_options", "movflags=+faststart"]
        p = _run(cmd + [f"{base}_p%03d{ext}"], 1800)
        parts = sorted(glob.glob(f"{base}_p[0-9][0-9][0-9]{ext}"))
        if p.returncode == 0 and parts and all(0 < os.path.getsize(x) <= limit for x in parts):
            return parts
        n = int(n * 1.6) + 1
    raise DownloadError("Não consegui dividir o arquivo em partes pequenas", "too_large", path)


def extract_audio(video_path: str, out_path: str, bitrate: str = "192k"):
    p = _run([FFMPEG, "-y", "-i", video_path, "-vn", "-map", "a:0?", "-ar", "44100", "-ac", "2",
              "-b:a", bitrate, out_path], 180)
    if p.returncode != 0 or not os.path.exists(out_path) or os.path.getsize(out_path) < 2048:
        return None
    return out_path


def safe_filename(name: str, maxlen: int = 110) -> str:
    """Nome de arquivo legível: tira caracteres proibidos/controle e limita o tamanho."""
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', " ", name or "")
    name = re.sub(r"\s+", " ", name).strip(" .")
    return (name[:maxlen].rstrip(" .") or "arquivo")


def tag_mp3(path: str, title: str, artist: str, album: str = "", comment: str = ""):
    out = path + ".tag.mp3"
    cmd = [FFMPEG, "-y", "-i", path, "-c", "copy", "-metadata", f"title={title}", "-metadata", f"artist={artist}"]
    if album:
        cmd += ["-metadata", f"album={album}"]
    if comment:
        cmd += ["-metadata", f"comment={comment}"]
    cmd.append(out)
    p = _run(cmd, 120)
    if p.returncode == 0 and os.path.exists(out) and os.path.getsize(out) > 0:
        os.replace(out, path)


def post_process(res: Result) -> Result:
    new = []
    for it in res.items:
        try:
            if it.kind == "video":
                new.append(Item(ensure_mp4(it.path), "video"))
            elif it.kind == "image":
                new.append(Item(normalize_image(it.path), "image"))
            else:
                new.append(it)
        except DownloadError:
            raise
        except Exception:
            log.exception("post_process")
            new.append(it)
    res.items = new
    return res


# ── motor de tentativas ───────────────────────────────────────────────────────
Notify = Callable[[str, int, int, str, object], None]  # (stage, attempt, total, label, prev_kind)


def run_chain(chain, notify: Notify, max_attempts: int = 3):
    """Executa estratégias em ordem. Retorna (resultado, tentativas, rótulo)."""
    n = max(1, int(max_attempts))
    plan = list(chain[:n])
    while len(plan) < n:
        plan.append(chain[0])
    errors: List[DownloadError] = []
    for i, (label, fn) in enumerate(plan, start=1):
        prev = errors[-1].kind if errors else None
        notify("try" if i == 1 else "retry", i, n, label, prev)
        if i > 1:
            time.sleep(min(1.5 * (i - 1), 4))
        try:
            return fn(), i, label
        except DownloadError as e:
            e.label = label
            errors.append(e)
            log.warning("tentativa %s/%s (%s) falhou [%s]: %s", i, n, label, e.kind, e.detail[:200])
            if sum(1 for x in errors if x.kind == "unavailable") >= 2:
                break
        except Exception as e:  # noqa
            log.exception("erro inesperado em %s", label)
            err = DownloadError(str(e)[:200], "unknown", repr(e))
            err.label = label
            errors.append(err)
    raise combine_errors(errors)


def _adaptive(steps, run, kind, notify, max_attempts, profile0=0, nprof=1):
    """Tenta baixar trocando de perfil a cada falha e reduzindo a qualidade se passar de 50 MB."""
    si, pi, fails, last, errors = 0, profile0 % max(nprof, 1), 0, None, []
    while True:
        step = steps[si]
        stage = "try" if last is None else ("shrink" if last.kind == "too_large" else "retry")
        notify(stage, min(fails + 1, max_attempts), max_attempts, str(step), last.kind if last else None)
        try:
            res = run(step, pi)
            for it in res.items:
                if it.kind == kind and os.path.getsize(it.path) > HARD_MAX_BYTES:
                    raise DownloadError("Arquivo grande demais", "too_large",
                                        f"{os.path.getsize(it.path) // 1048576}MB com {step}")
            res.method = f"{res.method} {step}"
            return res, fails + 1, str(step)
        except DownloadError as e:
            prof = YT_PROFILES[pi][0] if nprof > 1 else ""
            e.label = f"{step}{'/' + prof if prof else ''}"
            errors.append(e)
            last = e
            if e.kind == "too_large":
                if si + 1 >= len(steps):
                    raise combine_errors(errors)
                si += 1
                continue
            fails += 1
            if fails >= max_attempts or (e.kind == "unavailable" and fails >= 2):
                raise combine_errors(errors)
            pi = (pi + 1) % max(nprof, 1)
            time.sleep(min(2 * fails, 5))


_QUALITY = {"max": 1080, "mid": 480}
_yt_health = {"until": 0.0}


def _yt_mark(ok: bool, kind: str = ""):
    """Disjuntor: depois de uma falha total (bloqueio/JS/memória), o Spotify pula o YouTube por 5 min."""
    if ok:
        _yt_health["until"] = 0.0
    elif kind in ("memory", "js", "auth", "format", "network"):
        _yt_health["until"] = time.time() + 300


def yt_down() -> bool:
    return time.time() < _yt_health["until"]


def save_info(data: dict, token: str) -> str:
    path = os.path.join(TMP_DIR, f"yt_{token}.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f)
    return path


def youtube_info(url, cookies, notify, playlist=False, max_items=50):
    """Coleta os dados (formatos, duração...) girando pelos perfis. Retorna (dados, tentativas, rótulo)."""
    n = len(YT_PROFILES)
    start = _yt_best["i"]
    chain = []
    for k in range(n):
        pi = (start + k) % n
        name, prof = YT_PROFILES[pi]

        def fn(pi=pi, prof=prof):
            data = yt_info(url, cookies, playlist=playlist, max_items=max_items, yt=prof, timeout=150)
            _yt_best["i"] = pi
            _yt_mark(True)
            return data
        chain.append((f"dados {name}", fn))
    try:
        return run_chain(chain, notify, n)
    except DownloadError as e:
        _yt_mark(False, e.kind)
        raise


def youtube_download(url, quality, out_dir, cookies, notify, max_attempts=3, info_json=None):
    """quality: 'max' | 'mid' | 'mp3' | altura (ex. '720'). Retorna (Result, tentativas, rótulo).
    Com info_json, a 1ª tentativa reaproveita os links já extraídos (sem novo desafio de JS)."""
    n = len(YT_PROFILES)
    attempts = max(int(max_attempts), n)
    info_ok = [bool(info_json)]

    def runner(make):
        def run(step, pi):
            pi %= n
            if info_ok[0] and info_json and os.path.exists(info_json):
                try:
                    res = make(step, YT_PROFILES[pi][1], True)
                    _yt_mark(True)
                    return res
                except DownloadError as e:
                    if e.kind == "too_large":
                        raise
                    info_ok[0] = False
                    log.warning("--load-info-json falhou (%s); extraindo de novo", e.detail[:150])
            res = make(step, YT_PROFILES[pi][1], False)
            _yt_best["i"] = pi
            _yt_mark(True)
            return res
        return run

    try:
        if quality == "mp3":
            return _adaptive(
                ("192K",),
                runner(lambda q, prof, fi: ytdlp_download(info_json if fi else url, out_dir, cookies=cookies,
                                                          audio_only=True, audio_quality=q, yt=prof, from_info=fi)),
                "audio", notify, attempts, _yt_best["i"], n)
        h = _QUALITY.get(quality) or int(quality)
        return _adaptive(
            [f"{h}p"],
            runner(lambda q, prof, fi: ytdlp_download(
                info_json if fi else url, out_dir, cookies=cookies, fmt="bv*+ba/b",
                sort=f"res:{int(q[:-1])},vcodec:h264,acodec:aac", yt=prof, from_info=fi)),
            "video", notify, attempts, _yt_best["i"], n)
    except DownloadError as e:
        _yt_mark(False, e.kind)
        raise


# ── links curtos e validação de "veio vídeo?" ─────────────────────────────────
_SHORT_HOSTS = ("pin.it", "vm.tiktok.com", "vt.tiktok.com", "instagr.am", "fb.me")


def resolve_url(url: str) -> str:
    """Segue o redirecionamento de links curtos (pin.it, vm.tiktok.com...) até o link final."""
    p = urlparse(url)
    host = (p.hostname or "").lower()
    if host in _SHORT_HOSTS or (host.endswith("tiktok.com") and p.path.startswith("/t/")):
        try:
            r = requests.get(url, headers={"User-Agent": UA_MOBILE}, timeout=12, allow_redirects=True)
            return r.url or url
        except requests.RequestException:
            return url
    return url


_VIDEO_HINTS = {
    "instagram": ("/reel/", "/reels/", "/tv/"),
    "tiktok": ("/video/",),
    "facebook": ("/reel/", "/watch", "/videos/", "fb.watch"),
}
_page_cache = {}


def expects_video(platform: str, url: str) -> bool:
    """O link é de um vídeo? Pela URL; se for ambíguo (ex.: post do Instagram), olha as tags da página."""
    low = url.lower()
    if any(h in low for h in _VIDEO_HINTS.get(platform, ())):
        return True
    if platform not in _VIDEO_HINTS:
        return False
    if url in _page_cache:
        return _page_cache[url]
    val = False
    try:
        r = requests.get(url, headers={"User-Agent": UA_MOBILE, "Accept-Language": "pt-BR,pt;q=0.9"}, timeout=12)
        t = r.text.lower()
        val = bool(extract_candidates(r.text)["videos"]) or 'content="video' in t or '"is_video":true' in t
    except requests.RequestException:
        pass
    _page_cache[url] = val
    return val


def _guard(platform, url, fn):
    """Rejeita resultado só com imagem (miniatura) quando o link é de um vídeo, e segue para a próxima estratégia."""
    def run():
        res = fn()
        if not any(i.kind in ("video", "animation") for i in res.items) and expects_video(platform, url):
            raise DownloadError("Veio só imagem de um link de vídeo", "unknown",
                                f"{res.method}: apenas {len(res.items)} imagem(ns), sem vídeo")
        return res
    return run


def build_chain(platform: str, url: str, out_dir: str):
    ck = cookie_file(platform)
    Y = lambda alt=False: (lambda: ytdlp_download(url, out_dir, cookies=ck, no_playlist=False, alt=alt))  # noqa
    G = lambda: gallerydl_download(url, out_dir, cookies=ck)  # noqa
    S = lambda: generic_scrape(url, out_dir)  # noqa
    if platform == "pinterest":
        return [("gallery-dl", G), ("yt-dlp", Y()), ("página", S)]
    if platform in ("instagram", "tiktok"):
        chain = [("yt-dlp", Y()), ("gallery-dl", G), ("yt-dlp alternativo", Y(True)), ("página", S)]
    elif platform == "facebook":
        chain = [("yt-dlp", Y()), ("yt-dlp alternativo", Y(True)), ("gallery-dl", G), ("página", S)]
    else:
        return [("yt-dlp", Y()), ("yt-dlp alternativo", Y(True))]
    return [(label, _guard(platform, url, fn)) for label, fn in chain]


# ── manutenção ────────────────────────────────────────────────────────────────
def _version(module: str):
    try:
        p = _run([PY, "-m", module, "--version"], 30)
        out = (p.stdout or "").strip().splitlines()
        return out[0] if p.returncode == 0 and out else None
    except DownloadError:
        return None


def ytdlp_version():
    return _version("yt_dlp")


def gallerydl_version():
    return _version("gallery_dl")


def pip_upgrade(packages=("yt-dlp[default]", "gallery-dl"), timeout=300):
    def attempt(pkgs):
        base = [PY, "-m", "pip", "install", "-U", "--quiet", "--disable-pip-version-check"]
        p = _run(base + list(pkgs), timeout)
        if p.returncode != 0 and "externally-managed" in (p.stderr or "").lower():
            p = _run(base + ["--break-system-packages"] + list(pkgs), timeout)
        return p

    p = attempt(packages)
    if p.returncode != 0 and any("[default]" in x for x in packages):
        p = attempt(tuple(x.replace("[default]", "") for x in packages))
    return p.returncode == 0, _tail((p.stderr or "") + (p.stdout or ""), 400)


def _install_deno() -> str:
    arch = _platform.machine().lower()
    triple = "aarch64-unknown-linux-gnu" if arch in ("aarch64", "arm64") else "x86_64-unknown-linux-gnu"
    url = f"https://github.com/denoland/deno/releases/latest/download/deno-{triple}.zip"
    bin_dir = os.path.join(DATA_DIR, "bin")
    os.makedirs(bin_dir, exist_ok=True)
    zpath = os.path.join(bin_dir, "deno.zip")
    with requests.get(url, stream=True, timeout=(15, 180), allow_redirects=True) as r:
        r.raise_for_status()
        with open(zpath, "wb") as f:
            for chunk in r.iter_content(1 << 20):
                f.write(chunk)
    with zipfile.ZipFile(zpath) as z:
        z.extract("deno", bin_dir)
    os.remove(zpath)
    path = os.path.join(bin_dir, "deno")
    os.chmod(path, 0o755)
    p = _run([path, "--version"], 30)
    if p.returncode != 0:
        raise RuntimeError(_tail(p.stderr))
    return path


def ensure_js_runtime(force: bool = False):
    """Garante um runtime JavaScript para o YouTube. Retorna (ok, mensagem)."""
    rt = js_runtime()
    if rt and not force:
        return True, f"{rt[0]} em {rt[1]}"
    errors = []
    try:
        return True, f"deno instalado em {_install_deno()}"
    except Exception as e:  # noqa
        errors.append(f"download: {str(e)[:150]}")
    try:
        ok, out = pip_upgrade(("deno",), 300)
        rt = js_runtime()
        if ok and rt:
            return True, f"{rt[0]} em {rt[1]}"
        errors.append(f"pip: {out[:150]}")
    except Exception as e:  # noqa
        errors.append(f"pip: {str(e)[:150]}")
    return False, " | ".join(errors)


def _install_quickjs() -> str:
    arch = _platform.machine().lower()
    name = "qjs-linux-aarch64" if arch in ("aarch64", "arm64") else "qjs-linux-x86_64"
    url = f"https://github.com/quickjs-ng/quickjs/releases/latest/download/{name}"
    bin_dir = os.path.join(DATA_DIR, "bin")
    os.makedirs(bin_dir, exist_ok=True)
    path = os.path.join(bin_dir, "qjs")
    with requests.get(url, stream=True, timeout=(15, 120), allow_redirects=True) as r:
        r.raise_for_status()
        with open(path, "wb") as f:
            for chunk in r.iter_content(1 << 20):
                f.write(chunk)
    os.chmod(path, 0o755)
    p = _run([path, "-e", "console.log(1+1)"], 30)
    if p.returncode != 0 or "2" not in (p.stdout or ""):
        os.remove(path)
        raise RuntimeError(f"qjs não executou (rc={p.returncode}) {_tail(p.stderr, 150)}")
    return path


def ensure_quickjs(force: bool = False):
    """Instala o QuickJS (runtime leve) para o perfil de reserva. Retorna (ok, mensagem)."""
    rt = qjs_runtime()
    if rt and not force:
        return True, f"quickjs em {rt[1]}"
    try:
        return True, f"quickjs instalado em {_install_quickjs()}"
    except Exception as e:  # noqa
        return False, f"quickjs: {str(e)[:200]}"


_JS_ALLOC = ("const a=[];for(let i=0;i<%d;i++){const b=new Uint8Array(8*1024*1024);b.fill(1);a.push(b)}"
             "console.log('ok '+a.length*8+'MB')")


def js_probe() -> str:
    """Testa o runtime JS: roda um script simples, com/sem JIT e alocando memória. Mostra onde o servidor mata."""
    rt = js_runtime()
    lines = []
    mi = mem_info()
    lines.append(f"memória: {mi[0]} MB em uso / {mi[1] or '?'} MB" if mi else "memória: ilegível")
    if not rt:
        return "\n".join(lines + ["nenhum runtime JS encontrado"])
    name, path = rt
    lines.append(f"runtime: {name} ({path})")
    ev = ["-e"] if name == "node" else ["eval"]

    def t(label, args, extra_env=None, timeout=90):
        env = dict(os.environ)
        env.update(extra_env or {})
        try:
            p = _run([path] + args, timeout, env)
            out = ((p.stdout or "") + (p.stderr or "")).strip().replace("\n", " ")[:70]
            lines.append(f"{label}: rc={p.returncode} {out}")
            return p.returncode
        except DownloadError as e:
            lines.append(f"{label}: erro {e.detail[:70]}")
            return -1

    t("versão", ["--version"])
    t("script simples", ev + ["console.log(1+1)"])
    if name == "node":
        t("sem JIT", ["--jitless"] + ev + ["console.log(1+1)"])
    for mb in (64, 160, 320, 640):
        rc = t(f"alocar {mb} MB", ev + [_JS_ALLOC % (mb // 8)])
        if rc != 0:
            break
    q = qjs_runtime()
    if q:
        try:
            p = _run([q[1], "-e", "console.log(1+1)"], 30)
            lines.append(f"quickjs: rc={p.returncode} {(p.stdout or '').strip()[:30]}")
        except DownloadError as e:
            lines.append(f"quickjs: erro {e.detail[:60]}")
    else:
        lines.append("quickjs: não instalado")
    return "\n".join(lines)


def ejs_installed() -> bool:
    import importlib
    import importlib.util
    importlib.invalidate_caches()
    return importlib.util.find_spec("yt_dlp_ejs") is not None


def self_update():
    try:
        ok, out = pip_upgrade()
        log.info("auto-update yt-dlp/gallery-dl: %s %s", "ok" if ok else "falhou", out)
    except Exception:
        log.exception("auto-update")
    try:
        ok, msg = ensure_js_runtime()
        log.info("runtime JS: %s %s | yt-dlp-ejs=%s", "ok" if ok else "FALHOU", msg, ejs_installed())
    except Exception:
        log.exception("runtime JS")
    try:
        ok, msg = ensure_quickjs()
        log.info("quickjs: %s %s", "ok" if ok else "FALHOU", msg)
    except Exception:
        log.exception("quickjs")
