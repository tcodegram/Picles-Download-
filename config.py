"""Configuração central: variáveis de ambiente, caminhos e cookies."""
import logging
import os
import re
import shutil

logging.basicConfig(
    format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
    level=logging.INFO,
)
log = logging.getLogger("mediabot")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def _env_int(name: str, default: int) -> int:
    try:
        return int(_env(name, str(default)))
    except ValueError:
        return default


BOT_TOKEN = _env("BOT_TOKEN")
if not BOT_TOKEN:
    raise SystemExit("Defina a variável de ambiente BOT_TOKEN.")

# Vários admins: ADMIN_ID=123,456
ADMIN_IDS = {int(x) for x in re.findall(r"-?\d+", _env("ADMIN_ID"))}

# Canal privado que recebe cópia dos downloads (ex.: -1001234567890)
_raw_channel = _env("LOG_CHANNEL_ID")
if re.fullmatch(r"-?\d+", _raw_channel):
    LOG_CHANNEL_ID = int(_raw_channel)
else:
    LOG_CHANNEL_ID = _raw_channel or None

# Proxy opcional só para YouTube (ex.: http://user:pass@host:porta) — ajuda quando o IP do servidor é bloqueado
YT_PROXY = _env("YT_PROXY")

# Contato exibido em /paysupport (ex.: @seuusuario)
SUPPORT_CONTACT = _env("SUPPORT_CONTACT", "o administrador do bot")

# Upload de arquivos grandes (até 2 GB) via MTProto: api_id/api_hash em https://my.telegram.org
TG_API_ID = _env_int("TG_API_ID", 0)
TG_API_HASH = _env("TG_API_HASH")

SPOTIFY_CLIENT_ID = _env("SPOTIFY_CLIENT_ID")
SPOTIFY_CLIENT_SECRET = _env("SPOTIFY_CLIENT_SECRET")

AUTO_UPDATE = _env("AUTO_UPDATE", "1") != "0"
MAX_CONCURRENT = max(1, _env_int("MAX_CONCURRENT", 3))
# Extrações do YouTube que rodam ao mesmo tempo (o solver de JS gasta muita RAM)
YT_CONCURRENCY = max(1, _env_int("YT_CONCURRENCY", 1))
TZ_OFFSET_HOURS = _env_int("TZ_OFFSET", -3)  # Brasília

# Limite de upload de bots no Telegram é 50 MB; deixamos margem.
MAX_UPLOAD_BYTES = 49 * 1024 * 1024


def _writable(path: str) -> bool:
    try:
        os.makedirs(path, exist_ok=True)
        probe = os.path.join(path, ".w")
        with open(probe, "w") as f:
            f.write("1")
        os.remove(probe)
        return True
    except OSError:
        return False


def _pick_data_dir() -> str:
    for cand in (_env("DATA_DIR"), os.path.join(BASE_DIR, "data"), "/tmp/mediabot_data"):
        if cand and _writable(cand):
            return cand
    raise SystemExit("Nenhum diretório gravável encontrado para o banco/cookies.")


DATA_DIR = _pick_data_dir()
COOKIES_DIR = os.path.join(DATA_DIR, "cookies")
TMP_DIR = os.path.join(DATA_DIR, "tmp")
DB_PATH = os.path.join(DATA_DIR, "mediabot.db")
os.makedirs(COOKIES_DIR, exist_ok=True)
os.makedirs(TMP_DIR, exist_ok=True)

# Cookies que acompanham o deploy (pasta data/cookies dentro do zip)
_bundled = os.path.join(BASE_DIR, "data", "cookies")
if os.path.abspath(_bundled) != os.path.abspath(COOKIES_DIR) and os.path.isdir(_bundled):
    for _f in os.listdir(_bundled):
        if _f.endswith(".txt") and not os.path.exists(os.path.join(COOKIES_DIR, _f)):
            shutil.copy2(os.path.join(_bundled, _f), os.path.join(COOKIES_DIR, _f))

COOKIE_PLATFORMS = ("instagram", "facebook", "youtube")


def cookie_path(platform: str) -> str:
    return os.path.join(COOKIES_DIR, f"{platform}.txt")


def cookie_file(platform: str):
    """Caminho do cookies.txt da plataforma, ou None se não existir."""
    p = cookie_path(platform)
    return p if os.path.isfile(p) and os.path.getsize(p) > 50 else None
