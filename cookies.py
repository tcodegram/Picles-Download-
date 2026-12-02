"""Leitura, validação e armazenamento de cookies.txt (formato Netscape)."""
import os
import time

from config import cookie_path

RULES = {
    "instagram": {"label": "Instagram", "domains": ("instagram.com",), "keys": ("sessionid",)},
    "facebook": {"label": "Facebook", "domains": ("facebook.com",), "keys": ("c_user", "xs")},
    "youtube": {"label": "YouTube", "domains": ("youtube.com", "google.com"),
                "keys": ("SID", "__Secure-3PSID", "LOGIN_INFO")},
}


def parse_cookies(text: str):
    """Retorna lista de (domain, name, expiry:int)."""
    out = []
    for line in text.replace("\r\n", "\n").split("\n"):
        line = line.strip()
        if line.startswith("#HttpOnly_"):
            line = line[len("#HttpOnly_"):]
        elif not line or line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) >= 7:
            try:
                exp = int(float(parts[4]))
            except ValueError:
                exp = 0
            out.append((parts[0].lower(), parts[5], exp))
    return out


def _filter_domains(platform: str, text: str):
    """Mantém só os cookies do(s) domínio(s) da rede. Retorna (texto, mantidos, removidos)."""
    domains = RULES[platform]["domains"]
    kept, dropped, out = 0, 0, []
    for line in text.replace("\r\n", "\n").split("\n"):
        raw = line.strip()
        body = raw[len("#HttpOnly_"):] if raw.startswith("#HttpOnly_") else raw
        if body and (raw.startswith("#HttpOnly_") or not raw.startswith("#")):
            parts = body.split("\t")
            if len(parts) >= 7:
                if any(d in parts[0].lower() for d in domains):
                    out.append(line)
                    kept += 1
                else:
                    dropped += 1
                continue
    header = "# Netscape HTTP Cookie File\n"
    return header + "\n".join(out) + ("\n" if out else ""), kept, dropped


def validate_cookies(platform: str, text: str):
    """(ok, mensagem, texto_normalizado) — o texto já vem filtrado para os domínios da rede."""
    text = text.lstrip("\ufeff").replace("\r\n", "\n")
    cookies = parse_cookies(text)
    rule = RULES[platform]
    if not cookies:
        return False, "Formato inválido: não encontrei cookies no formato Netscape (cookies.txt).", text
    if not any(any(k in d for k in rule["domains"]) for d, _, _ in cookies):
        return False, f"Esse arquivo não tem cookies do {rule['label']}. Exporte estando logado no site.", text
    clean, kept, dropped = _filter_domains(platform, text)
    names = {n for _, n, _ in parse_cookies(clean)}
    msg = f"{kept} cookies"
    if dropped:
        msg += f" • descartei {dropped} de outros sites"
    if not names & set(rule["keys"]):
        msg += f"\n⚠️ Não achei {'/'.join(rule['keys'])} — talvez a conta não estivesse logada."
    return True, msg, clean


def save_cookies(platform: str, text: str) -> str:
    path = cookie_path(platform)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return path


def delete_cookies(platform: str) -> bool:
    path = cookie_path(platform)
    if os.path.exists(path):
        os.remove(path)
        return True
    return False


def info(platform: str) -> dict:
    path = cookie_path(platform)
    if not os.path.isfile(path):
        return {"exists": False}
    try:
        with open(path, encoding="utf-8", errors="ignore") as f:
            cookies = parse_cookies(f.read())
    except OSError:
        return {"exists": False}
    keys = set(RULES[platform]["keys"])
    exps = [e for _, n, e in cookies if n in keys and e > 0]
    days = int((min(exps) - time.time()) / 86400) if exps else None
    return {
        "exists": True,
        "count": len(cookies),
        "size": os.path.getsize(path),
        "age_days": int((time.time() - os.path.getmtime(path)) / 86400),
        "expires_days": days,
    }
