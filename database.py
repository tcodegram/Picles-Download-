"""Banco SQLite: usuários, downloads e configurações."""
import sqlite3
import threading
from datetime import datetime, timedelta, timezone

from config import TZ_OFFSET_HOURS

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
  user_id INTEGER PRIMARY KEY,
  username TEXT, first_name TEXT, last_name TEXT, language TEXT,
  first_seen TEXT, last_seen TEXT,
  downloads INTEGER DEFAULT 0,
  banned INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS downloads(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER, platform TEXT, url TEXT, kind TEXT,
  status TEXT, method TEXT, attempts INTEGER, files INTEGER, bytes INTEGER,
  error TEXT, seconds REAL, created_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_dl_created ON downloads(created_at);
CREATE INDEX IF NOT EXISTS idx_dl_user ON downloads(user_id);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS payments(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER, charge_id TEXT UNIQUE, amount INTEGER, currency TEXT, payload TEXT,
  recurring INTEGER DEFAULT 0, created_at TEXT, expires_at TEXT, refunded INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_pay_user ON payments(user_id);
CREATE TABLE IF NOT EXISTS channels(
  user_id INTEGER, chat_id INTEGER, title TEXT, username TEXT, created_at TEXT,
  PRIMARY KEY(user_id, chat_id)
);
CREATE TABLE IF NOT EXISTS usage(
  user_id INTEGER, day TEXT, count INTEGER DEFAULT 0,
  PRIMARY KEY(user_id, day)
);
"""

DEFAULTS = {
    "auto_audio": "1",
    "delete_user_msg": "1",
    "log_channel": "1",
    "notify_new_users": "1",
    "max_retries": "3",
    "max_playlist": "0",       # 0 = sem limite de itens por playlist
    "yt_collect": "1",
    "monetization": "1",       # liga limites do plano grátis
    "free_daily_limit": "10",  # downloads/dia no grátis
    "premium_price": "100",    # Stars por mês
    "premium_cap": "100",      # uso justo do Premium (downloads/dia)
    "free_queue": "1",         # itens esperando na fila (grátis)
    "premium_queue": "10",
}


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _fmt(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _now() -> str:
    return _fmt(utcnow())


class DB:
    def __init__(self, path: str):
        self.conn = sqlite3.connect(path, check_same_thread=False, timeout=30)
        self.conn.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        self.tz = f"{TZ_OFFSET_HOURS:+d} hours"
        with self.lock:
            try:
                self.conn.execute("PRAGMA journal_mode=WAL")
            except sqlite3.DatabaseError:
                pass
            self.conn.executescript(SCHEMA)
            cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(users)")}
            for col in ("premium_until", "premium_source", "lang"):
                if col not in cols:
                    self.conn.execute(f"ALTER TABLE users ADD COLUMN {col} TEXT")
            self.conn.commit()

    def _exec(self, sql, params=(), fetch=None):
        with self.lock:
            cur = self.conn.execute(sql, params)
            self.conn.commit()
            if fetch == "one":
                return cur.fetchone()
            if fetch == "all":
                return cur.fetchall()
            return cur

    # ── usuários ───────────────────────────────────────────────────────────
    def upsert_user(self, u) -> bool:
        """Registra/atualiza o usuário. Retorna True se for novo."""
        row = self._exec("SELECT user_id FROM users WHERE user_id=?", (u.id,), "one")
        if row:
            self._exec(
                "UPDATE users SET username=?, first_name=?, last_name=?, language=?, last_seen=? WHERE user_id=?",
                (u.username, u.first_name, u.last_name, u.language_code, _now(), u.id),
            )
            return False
        self._exec(
            "INSERT INTO users(user_id,username,first_name,last_name,language,first_seen,last_seen) VALUES(?,?,?,?,?,?,?)",
            (u.id, u.username, u.first_name, u.last_name, u.language_code, _now(), _now()),
        )
        return True

    def is_banned(self, user_id: int) -> bool:
        row = self._exec("SELECT banned FROM users WHERE user_id=?", (user_id,), "one")
        return bool(row and row["banned"])

    def set_banned(self, user_id: int, banned: bool) -> bool:
        cur = self._exec("UPDATE users SET banned=? WHERE user_id=?", (1 if banned else 0, user_id))
        return cur.rowcount > 0

    def users_total(self) -> int:
        return self._exec("SELECT COUNT(*) FROM users", fetch="one")[0]

    def top_users(self, n=10):
        return self._exec(
            "SELECT user_id, username, first_name, downloads FROM users ORDER BY downloads DESC LIMIT ?",
            (n,), "all")

    def recent_users(self, n=10):
        return self._exec(
            "SELECT user_id, username, first_name, first_seen FROM users ORDER BY first_seen DESC LIMIT ?",
            (n,), "all")

    # ── downloads ──────────────────────────────────────────────────────────
    def log_download(self, user_id, platform, url, kind, status, method="", attempts=1,
                     files=0, bytes_=0, error="", seconds=0.0):
        self._exec(
            "INSERT INTO downloads(user_id,platform,url,kind,status,method,attempts,files,bytes,error,seconds,created_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (user_id, platform, (url or "")[:500], kind, status, method, attempts, files, bytes_,
             (error or "")[:1500], round(seconds, 1), _now()),
        )
        if status == "ok":
            self._exec("UPDATE users SET downloads=downloads+1 WHERE user_id=?", (user_id,))

    def stats(self) -> dict:
        tz = self.tz

        def q(sql, p=()):
            return self._exec(sql, p, "one")[0] or 0

        s = {
            "users_total": q("SELECT COUNT(*) FROM users"),
            "users_today": q("SELECT COUNT(*) FROM users WHERE date(first_seen,?)=date('now',?)", (tz, tz)),
            "active_today": q("SELECT COUNT(*) FROM users WHERE date(last_seen,?)=date('now',?)", (tz, tz)),
            "ok_total": q("SELECT COUNT(*) FROM downloads WHERE status='ok'"),
            "err_total": q("SELECT COUNT(*) FROM downloads WHERE status!='ok'"),
            "ok_today": q("SELECT COUNT(*) FROM downloads WHERE status='ok' AND date(created_at,?)=date('now',?)", (tz, tz)),
            "err_today": q("SELECT COUNT(*) FROM downloads WHERE status!='ok' AND date(created_at,?)=date('now',?)", (tz, tz)),
            "ok_7d": q("SELECT COUNT(*) FROM downloads WHERE status='ok' AND created_at>=datetime('now','-7 days')"),
            "err_7d": q("SELECT COUNT(*) FROM downloads WHERE status!='ok' AND created_at>=datetime('now','-7 days')"),
            "bytes_total": q("SELECT SUM(bytes) FROM downloads WHERE status='ok'"),
        }
        s["by_platform"] = [
            (r[0], r[1], r[2] or 0) for r in self._exec(
                "SELECT platform, COUNT(*), SUM(CASE WHEN status='ok' THEN 1 ELSE 0 END) FROM downloads "
                "WHERE created_at>=datetime('now','-7 days') GROUP BY platform ORDER BY COUNT(*) DESC",
                fetch="all")
        ]
        s["last_errors"] = [
            (r[0], r[1], r[2]) for r in self._exec(
                "SELECT created_at, platform, error FROM downloads WHERE status!='ok' ORDER BY id DESC LIMIT 5",
                fetch="all")
        ]
        return s

    def user_downloads(self, user_id: int) -> int:
        row = self._exec("SELECT downloads FROM users WHERE user_id=?", (user_id,), "one")
        return int(row["downloads"] or 0) if row else 0

    # ── canais vinculados (destino das playlists) ─────────────────────────
    def add_channel(self, user_id, chat_id, title, username=None):
        self._exec("INSERT INTO channels(user_id,chat_id,title,username,created_at) VALUES(?,?,?,?,?) "
                   "ON CONFLICT(user_id,chat_id) DO UPDATE SET title=excluded.title, username=excluded.username",
                   (user_id, chat_id, title, username, _now()))

    def list_channels(self, user_id):
        return self._exec("SELECT chat_id, title, username FROM channels WHERE user_id=? ORDER BY created_at",
                          (user_id,), "all")

    def remove_channel(self, user_id, chat_id):
        self._exec("DELETE FROM channels WHERE user_id=? AND chat_id=?", (user_id, chat_id))

    # ── idioma ────────────────────────────────────────────────────────────
    def get_lang(self, user_id: int) -> str:
        row = self._exec("SELECT lang FROM users WHERE user_id=?", (user_id,), "one")
        return (row["lang"] or "") if row else ""

    def set_lang(self, user_id: int, code: str):
        self._exec("UPDATE users SET lang=? WHERE user_id=?", (code or None, user_id))

    def user_language(self, user_id: int) -> str:
        row = self._exec("SELECT language FROM users WHERE user_id=?", (user_id,), "one")
        return (row["language"] or "") if row else ""

    # ── premium / pagamentos / uso diário ──────────────────────────────────
    def premium_until(self, user_id: int):
        row = self._exec("SELECT premium_until FROM users WHERE user_id=?", (user_id,), "one")
        if row and row["premium_until"]:
            return datetime.strptime(row["premium_until"], "%Y-%m-%d %H:%M:%S")
        return None

    def is_premium(self, user_id: int) -> bool:
        until = self.premium_until(user_id)
        return bool(until and until > utcnow())

    def grant_premium(self, user_id: int, until: datetime, source: str = "stars"):
        self._exec("INSERT OR IGNORE INTO users(user_id, first_seen, last_seen) VALUES(?,?,?)",
                   (user_id, _now(), _now()))
        self._exec("UPDATE users SET premium_until=?, premium_source=? WHERE user_id=?",
                   (_fmt(until), source, user_id))

    def revoke_premium(self, user_id: int):
        self._exec("UPDATE users SET premium_until=? WHERE user_id=?", (_fmt(utcnow()), user_id))

    def record_payment(self, user_id, charge_id, amount, currency, payload, recurring, expires_at) -> bool:
        """False se essa cobrança já foi registrada (Telegram pode reenviar o evento)."""
        try:
            self._exec(
                "INSERT INTO payments(user_id,charge_id,amount,currency,payload,recurring,created_at,expires_at)"
                " VALUES(?,?,?,?,?,?,?,?)",
                (user_id, charge_id, amount, currency, payload, 1 if recurring else 0, _now(), _fmt(expires_at)))
            return True
        except sqlite3.IntegrityError:
            return False

    def last_payment(self, user_id: int):
        return self._exec(
            "SELECT * FROM payments WHERE user_id=? AND refunded=0 ORDER BY id DESC LIMIT 1", (user_id,), "one")

    def mark_refunded(self, charge_id: str):
        self._exec("UPDATE payments SET refunded=1 WHERE charge_id=?", (charge_id,))

    def usage_today(self, user_id: int) -> int:
        row = self._exec("SELECT count FROM usage WHERE user_id=? AND day=date('now',?)", (user_id, self.tz), "one")
        return row["count"] if row else 0

    def add_usage(self, user_id: int, n: int = 1):
        self._exec(
            "INSERT INTO usage(user_id, day, count) VALUES(?, date('now',?), ?) "
            "ON CONFLICT(user_id, day) DO UPDATE SET count=count+?", (user_id, self.tz, n, n))

    def premium_stats(self) -> dict:
        def q(sql, p=()):
            return self._exec(sql, p, "one")[0] or 0
        now = _now()
        return {
            "active": q("SELECT COUNT(*) FROM users WHERE premium_until>?", (now,)),
            "active_stars": q("SELECT COUNT(*) FROM users WHERE premium_until>? AND premium_source='stars'", (now,)),
            "stars_total": q("SELECT SUM(amount) FROM payments WHERE refunded=0"),
            "stars_30d": q("SELECT SUM(amount) FROM payments WHERE refunded=0 AND created_at>=datetime('now','-30 days')"),
            "payments_today": q("SELECT COUNT(*) FROM payments WHERE refunded=0 AND date(created_at,?)=date('now',?)",
                                (self.tz, self.tz)),
            "refunded": q("SELECT COUNT(*) FROM payments WHERE refunded=1"),
        }

    def list_premium(self, n=8):
        return self._exec(
            "SELECT user_id, username, first_name, premium_until, premium_source FROM users "
            "WHERE premium_until>? ORDER BY premium_until DESC LIMIT ?", (_now(), n), "all")

    # ── configurações ──────────────────────────────────────────────────────
    def get(self, key: str) -> str:
        row = self._exec("SELECT value FROM settings WHERE key=?", (key,), "one")
        return row["value"] if row else DEFAULTS.get(key, "")

    def set(self, key: str, value: str):
        self._exec("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                   (key, str(value)))

    def get_bool(self, key: str) -> bool:
        return self.get(key) == "1"

    def get_int(self, key: str, default: int = 0) -> int:
        try:
            return int(self.get(key))
        except (TypeError, ValueError):
            return default

    def toggle(self, key: str) -> bool:
        new = "0" if self.get_bool(key) else "1"
        self.set(key, new)
        return new == "1"
