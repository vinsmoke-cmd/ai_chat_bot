from __future__ import annotations

import base64, copy, functools, hashlib, html, io, json, logging, os, random, re, secrets, shutil, sqlite3, sys, threading, time, urllib.parse, urllib.request
from collections import Counter, defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Deque, Dict, Iterable, List, Optional, Set, Tuple

import telebot
from telebot import types

# ============================================================================
# Логирование
# ============================================================================

log = logging.getLogger("hamster")
BASE_DIR = Path(__file__).resolve().parent


def _load_dotenv() -> None:
    try:
        from dotenv import load_dotenv
        load_dotenv(BASE_DIR / ".env", override=False)
    except Exception:
        pass


_load_dotenv()

# ============================================================================
# Конфигурация
# ============================================================================


def _s(name: str, default: str = "") -> str:
    v = os.getenv(name)
    return v.strip() if v and v.strip() else default


def _i(name: str, default: int) -> int:
    try:
        return int(float(_s(name, str(default))))
    except ValueError:
        return default


def _f(name: str, default: float) -> float:
    try:
        return float(_s(name, str(default)).replace(",", "."))
    except ValueError:
        return default


def _b(name: str, default: bool) -> bool:
    v = _s(name).lower()
    return v in ("1", "true", "yes", "on", "да", "вкл") if v else default


def _ids(*names: str) -> Set[str]:
    out: Set[str] = set()
    for n in names:
        out |= {x for x in re.split(r"[,;\s]+", _s(n)) if x}
    return out


@dataclass
class Config:
    bot_token: str = ""
    gemini_api_key: str = ""
    groq_api_key: str = ""
    admin_id: str = ""
    data_dir: str = "."
    tz_offset_hours: float = 3.0
    port: int = 8080
    bot_name: str = "Хомя"
    log_level: str = "INFO"
    group_enabled: bool = True
    db_path: str = ""
    max_input_chars: int = 6000
    context_messages: int = 16
    chat_max_tokens: int = 1100
    workers: int = 12
    telebot_threads: int = 8
    rate_limit_per_min: int = 20
    retention_days: int = 90
    public_url: str = ""
    webhook_secret: str = ""
    use_webhook: bool = False

    @property
    def db_file(self) -> str:
        return self.db_path or os.path.join(self.data_dir, "hamster.db")

    @property
    def secrets(self) -> List[str]:
        return [v for v in (self.bot_token, self.gemini_api_key, self.groq_api_key, self.webhook_secret)
                if v and len(v) >= 8]

    @classmethod
    def from_env(cls) -> "Config":
        admin_id = _s("ADMIN_ID") or _s("OWNER_ID")
        return cls(
            bot_token=_s("BOT_TOKEN"),
            gemini_api_key=_s("GEMINI_API_KEY"),
            groq_api_key=_s("GROQ_API_KEY"),
            admin_id=admin_id,
            data_dir=_s("DATA_DIR", "."),
            tz_offset_hours=_f("BOT_TZ_OFFSET", 3.0),
            port=_i("PORT", 8080),
            bot_name=_s("BOT_NAME", "Хомя"),
            log_level=_s("LOG_LEVEL", "INFO").upper(),
            group_enabled=_b("GROUP_ENABLED", True),
            db_path=_s("DB_PATH"),
            max_input_chars=_i("MAX_INPUT_CHARS", 6000),
            context_messages=_i("CONTEXT_MESSAGES", 16),
            chat_max_tokens=_i("CHAT_MAX_TOKENS", 1100),
            workers=_i("AI_WORKERS", 12),
            telebot_threads=_i("TELEBOT_THREADS", 8),
            rate_limit_per_min=_i("RATE_LIMIT_PER_MIN", 20),
            retention_days=_i("RETENTION_DAYS", 90),
            public_url=(_s("PUBLIC_URL") or _s("RENDER_EXTERNAL_URL")).rstrip("/"),
            webhook_secret=_s("WEBHOOK_SECRET"),
            use_webhook=_b("USE_WEBHOOK", False),
        )


cfg = Config.from_env()

logging.basicConfig(
    level=getattr(logging, cfg.log_level, logging.INFO),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
# Отключаем избыточные логи
logging.getLogger("telebot").setLevel(logging.WARNING)
logging.getLogger("urllib3").setLevel(logging.WARNING)

# ============================================================================
# bot и сервисный namespace
# ============================================================================

bot = telebot.TeleBot(
    cfg.bot_token or "0:TOKEN_NOT_SET",
    threaded=True,
    num_threads=cfg.telebot_threads,
    parse_mode=None,
)

svc = SimpleNamespace(
    db=None, users=None, admins=None, memory=None, notes=None, reminders=None,
    states=None, limiter=None, locks=None, executor=None, error_log=None,
    username="", bot_id=0, started_at=time.time(),
)

# ============================================================================
# Секреты и санитизация
# ============================================================================

_SECRET_PATTERNS = [
    re.compile(r"\b\d{6,12}:[A-Za-z0-9_-]{30,}\b"),
    re.compile(r"\bgsk_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_\-]{30,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9_\-]{20,}\b"),
    re.compile(r"(?i)(api[_-]?key|token|secret|password)\s*[=:]\s*['\"]?[A-Za-z0-9._\-]{12,}"),
]


def redact(text: str) -> str:
    if not text:
        return text
    out = str(text)
    for sec in cfg.secrets:
        if sec and sec in out:
            out = out.replace(sec, "***")
    for rx in _SECRET_PATTERNS:
        out = rx.sub("***", out)
    return out


class SecretFilter(logging.Filter):
    def filter(self, record):
        try:
            record.msg = redact(str(record.msg))
            if record.args:
                if isinstance(record.args, tuple):
                    record.args = tuple(redact(str(a)) if isinstance(a, str) else a for a in record.args)
                else:
                    record.args = redact(str(record.args))
        except Exception:
            pass
        return True


for h in logging.getLogger("hamster").handlers:
    h.addFilter(SecretFilter())
logging.getLogger("hamster").addFilter(SecretFilter())


_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u200b-\u200f\u202a-\u202e\u2060\ufeff]")


def sanitize_input(text: Optional[str], max_chars: Optional[int] = None) -> str:
    out = _CONTROL.sub("", str(text or "")).strip()
    limit = max_chars or cfg.max_input_chars
    if len(out) > limit:
        out = out[:limit].rstrip() + " …[обрезано]"
    return out


def short_err(e: Any, n: int = 140) -> str:
    return re.sub(r"\s+", " ", str(e))[:n]


# ============================================================================
# База данных
# ============================================================================

SCHEMA_VERSION = 2

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
  user_id INTEGER PRIMARY KEY,
  first_name TEXT NOT NULL DEFAULT '',
  username TEXT NOT NULL DEFAULT '',
  created_at REAL NOT NULL,
  last_seen REAL NOT NULL,
  settings TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS admins(
  user_id INTEGER PRIMARY KEY,
  role TEXT NOT NULL DEFAULT 'admin',
  permissions TEXT NOT NULL DEFAULT '{}',
  added_by TEXT NOT NULL DEFAULT '',
  added_at REAL NOT NULL,
  note TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS ix_admins_role ON admins(role);

CREATE TABLE IF NOT EXISTS admin_audit(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  actor_id TEXT NOT NULL,
  target_id TEXT NOT NULL,
  action TEXT NOT NULL,
  details TEXT NOT NULL DEFAULT '',
  created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_audit_created ON admin_audit(created_at);

CREATE TABLE IF NOT EXISTS messages(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  chat_id INTEGER NOT NULL,
  user_id INTEGER NOT NULL,
  role TEXT NOT NULL,
  speaker TEXT NOT NULL DEFAULT '',
  content TEXT NOT NULL,
  created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_messages_chat ON messages(chat_id, id);
CREATE INDEX IF NOT EXISTS ix_messages_user ON messages(user_id);

CREATE TABLE IF NOT EXISTS chat_settings(
  chat_id INTEGER PRIMARY KEY,
  title TEXT NOT NULL DEFAULT '',
  settings TEXT NOT NULL DEFAULT '{}',
  updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS notes(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL,
  text TEXT NOT NULL,
  created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_notes_user ON notes(user_id);

CREATE TABLE IF NOT EXISTS reminders(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL,
  chat_id INTEGER NOT NULL,
  text TEXT NOT NULL,
  due_at REAL NOT NULL,
  status TEXT NOT NULL DEFAULT 'active',
  created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_reminders_due ON reminders(status, due_at);
CREATE INDEX IF NOT EXISTS ix_reminders_user ON reminders(user_id, status);

CREATE TABLE IF NOT EXISTS user_state(
  user_id INTEGER NOT NULL,
  chat_id INTEGER NOT NULL,
  state TEXT NOT NULL,
  data TEXT NOT NULL DEFAULT '{}',
  expires_at REAL NOT NULL,
  PRIMARY KEY(user_id, chat_id)
);

CREATE TABLE IF NOT EXISTS processed(
  chat_id INTEGER NOT NULL,
  message_id INTEGER NOT NULL,
  ts REAL NOT NULL,
  PRIMARY KEY(chat_id, message_id)
);

CREATE TABLE IF NOT EXISTS kv(
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS reports_log(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  kind TEXT NOT NULL,
  requested_by TEXT NOT NULL,
  chat_id INTEGER,
  created_at REAL NOT NULL
);
"""


class Database:
    def __init__(self, path: str):
        self.path = str(path)
        Path(self.path).resolve().parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self._wlock = threading.RLock()
        self._conns: List[sqlite3.Connection] = []
        self._conns_lock = threading.Lock()
        self.write_count = 0
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=30, check_same_thread=False, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=30000")
        with self._conns_lock:
            self._conns.append(conn)
        return conn

    def conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = self._connect()
            self._local.conn = conn
        return conn

    def _init_schema(self) -> None:
        with self._wlock:
            conn = self.conn()
            conn.executescript(SCHEMA)
            conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")

    def execute(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Cursor:
        with self._wlock:
            cur = self.conn().execute(sql, tuple(params))
            self.write_count += 1
            return cur

    def query(self, sql: str, params: Iterable[Any] = ()) -> List[sqlite3.Row]:
        return self.conn().execute(sql, tuple(params)).fetchall()

    def one(self, sql: str, params: Iterable[Any] = ()) -> Optional[sqlite3.Row]:
        return self.conn().execute(sql, tuple(params)).fetchone()

    def scalar(self, sql: str, params: Iterable[Any] = (), default: Any = None) -> Any:
        row = self.one(sql, params)
        return row[0] if row and row[0] is not None else default

    @contextmanager
    def transaction(self):
        depth = getattr(self._local, "depth", 0)
        if depth > 0:
            self._local.depth = depth + 1
            try:
                yield self.conn()
            finally:
                self._local.depth -= 1
            return
        with self._wlock:
            conn = self.conn()
            conn.execute("BEGIN IMMEDIATE")
            self._local.depth = 1
            try:
                yield conn
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            else:
                conn.execute("COMMIT")
                self.write_count += 1
            finally:
                self._local.depth = 0

    def mark_processed(self, chat_id: int, message_id: int) -> bool:
        cur = self.execute("INSERT OR IGNORE INTO processed(chat_id, message_id, ts) VALUES(?,?,?)",
                           (chat_id, message_id, time.time()))
        return cur.rowcount == 1

    def kv_get(self, key: str, default: Optional[str] = None) -> Optional[str]:
        row = self.one("SELECT value FROM kv WHERE key=?", (key,))
        return row[0] if row else default

    def kv_set(self, key: str, value: str) -> None:
        self.execute("INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                     (key, value))

    def stats(self) -> dict:
        def n(table: str, where: str = "") -> int:
            return int(self.scalar(f"SELECT COUNT(*) FROM {table} {where}", default=0))
        return {
            "users": n("users", "WHERE user_id > 0"),
            "chats": n("users", "WHERE user_id < 0"),
            "messages": n("messages"),
            "notes": n("notes"),
            "reminders": n("reminders", "WHERE status='active'"),
            "admins": n("admins"),
            "audit": n("admin_audit"),
        }

    def prune(self, retention_days: int = 90) -> dict:
        now = time.time()
        out = {}
        out["processed"] = self.execute("DELETE FROM processed WHERE ts < ?", (now - 3 * 86400,)).rowcount
        out["states"] = self.execute("DELETE FROM user_state WHERE expires_at < ?", (now,)).rowcount
        if retention_days > 0:
            out["messages"] = self.execute("DELETE FROM messages WHERE created_at < ?",
                                           (now - retention_days * 86400,)).rowcount
            out["audit"] = self.execute("DELETE FROM admin_audit WHERE created_at < ?",
                                        (now - retention_days * 86400,)).rowcount
        return out

    def snapshot(self, dest: str) -> str:
        dst = sqlite3.connect(dest)
        try:
            self.conn().backup(dst)
        finally:
            dst.close()
        return dest

    def backup(self, directory: str, keep: int = 5) -> Optional[str]:
        os.makedirs(directory, exist_ok=True)
        name = time.strftime("hamster-%Y%m%d-%H%M%S") + ".db"
        dest = os.path.join(directory, name)
        self.snapshot(dest)
        files = sorted(f for f in os.listdir(directory) if f.startswith("hamster-") and f.endswith(".db"))
        for old in files[:-max(keep, 1)]:
            try:
                os.remove(os.path.join(directory, old))
            except OSError:
                pass
        return dest

    def close(self) -> None:
        with self._conns_lock:
            conns, self._conns = self._conns, []
        for c in conns:
            try:
                c.close()
            except Exception:
                pass
        self._local = threading.local()


def check_sqlite_file(path: str) -> bool:
    try:
        conn = sqlite3.connect(path, timeout=10)
        try:
            row = conn.execute("PRAGMA integrity_check").fetchone()
            return bool(row) and row[0] == "ok"
        finally:
            conn.close()
    except sqlite3.Error:
        return False


def open_database(path: str) -> Database:
    p = Path(path)
    if p.exists() and p.stat().st_size > 0 and not check_sqlite_file(str(p)):
        stamp = time.strftime("%Y%m%d-%H%M%S")
        log.error("База повреждена — откладываю и создаю новую")
        shutil.move(str(p), str(p.with_name(p.name + f".corrupt-{stamp}")))
        for ext in ("-wal", "-shm"):
            try:
                os.remove(str(p) + ext)
            except OSError:
                pass
    return Database(str(p))


# ============================================================================
# Администраторы и права
# ============================================================================

# Все возможные права
PERMS = {
    "reports": "📊 Просмотр и генерация отчётов",
    "stats": "📈 Просмотр статистики",
    "chat_settings": "⚙️ Настройки чатов",
    "memory": "🧠 Управление памятью",
    "users": "👥 Управление пользователями",
    "admins": "🛡 Управление администраторами",
    "commands": "🔧 Спец. команды",
    "personality": "🎭 Настройка личности Хоми",
}

PERM_ORDER = ["reports", "stats", "chat_settings", "memory", "users", "admins", "commands", "personality"]


class AdminSystem:
    """Хранит админов в БД. Главный админ — исключительно ADMIN_ID из env, всегда с полными правами."""

    def __init__(self, db: Database):
        self.db = db
        self._supreme = str(cfg.admin_id) if cfg.admin_id else ""
        self._cache: Set[str] = set()
        self._lock = threading.Lock()
        self.reload()

    @property
    def supreme_id(self) -> str:
        return self._supreme

    def is_supreme(self, user_id) -> bool:
        return bool(self._supreme) and str(user_id) == self._supreme

    def reload(self) -> None:
        rows = self.db.query("SELECT user_id FROM admins")
        with self._lock:
            self._cache = {str(r[0]) for r in rows}

    def is_admin(self, user_id) -> bool:
        if self.is_supreme(user_id):
            return True
        return str(user_id) in self._cache

    def get(self, user_id) -> Optional[dict]:
        if self.is_supreme(user_id):
            return {
                "user_id": int(user_id),
                "role": "supreme",
                "permissions": {p: True for p in PERMS},
                "added_by": "env",
                "added_at": 0,
                "note": "Главный администратор (ADMIN_ID)",
            }
        row = self.db.one("SELECT * FROM admins WHERE user_id=?", (int(user_id),))
        if not row:
            return None
        try:
            perms = json.loads(row["permissions"] or "{}")
        except Exception:
            perms = {}
        # По умолчанию — пустой набор прав, только явно выданные
        full_perms = {p: bool(perms.get(p, False)) for p in PERMS}
        return {
            "user_id": row["user_id"],
            "role": row["role"],
            "permissions": full_perms,
            "added_by": row["added_by"],
            "added_at": row["added_at"],
            "note": row["note"],
        }

    def has(self, user_id, perm: str) -> bool:
        if self.is_supreme(user_id):
            return True
        info = self.get(user_id)
        if not info:
            return False
        return bool(info["permissions"].get(perm, False))

    def list_admins(self) -> List[dict]:
        out = []
        if self._supreme:
            out.append(self.get(self._supreme))
        for row in self.db.query("SELECT user_id FROM admins ORDER BY added_at"):
            info = self.get(row["user_id"])
            if info:
                out.append(info)
        return out

    def add(self, target_id, by_id, permissions: Optional[Dict[str, bool]] = None, note: str = "") -> bool:
        target = int(target_id)
        if self.is_supreme(target):
            return False
        if not permissions:
            permissions = {p: False for p in PERMS}
        full = {p: bool(permissions.get(p, False)) for p in PERMS}
        now = time.time()
        with self.db.transaction():
            self.db.execute(
                "INSERT INTO admins(user_id, role, permissions, added_by, added_at, note) "
                "VALUES(?,?,?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET permissions=excluded.permissions, "
                "note=excluded.note",
                (target, "admin", json.dumps(full), str(by_id), now, note),
            )
            self._audit(by_id, target, "add_admin", json.dumps(full))
        with self._lock:
            self._cache.add(str(target))
        return True

    def remove(self, target_id, by_id) -> bool:
        target = int(target_id)
        if self.is_supreme(target):
            return False
        cur = self.db.execute("DELETE FROM admins WHERE user_id=?", (target,))
        if cur.rowcount:
            self._audit(by_id, target, "remove_admin", "")
            with self._lock:
                self._cache.discard(str(target))
            return True
        return False

    def set_permissions(self, target_id, by_id, permissions: Dict[str, bool]) -> bool:
        target = int(target_id)
        if self.is_supreme(target):
            return False
        full = {p: bool(permissions.get(p, False)) for p in PERMS}
        cur = self.db.execute("UPDATE admins SET permissions=? WHERE user_id=?",
                              (json.dumps(full), target))
        if cur.rowcount:
            self._audit(by_id, target, "set_permissions", json.dumps(full))
            return True
        return False

    def toggle_perm(self, target_id, by_id, perm: str) -> Optional[bool]:
        if perm not in PERMS:
            return None
        info = self.get(target_id)
        if not info or self.is_supreme(target_id):
            return None
        new_val = not info["permissions"].get(perm, False)
        perms = dict(info["permissions"])
        perms[perm] = new_val
        if self.set_permissions(target_id, by_id, perms):
            return new_val
        return None

    def _audit(self, actor, target, action: str, details: str = "") -> None:
        try:
            self.db.execute(
                "INSERT INTO admin_audit(actor_id, target_id, action, details, created_at) VALUES(?,?,?,?,?)",
                (str(actor), str(target), action, details, time.time()),
            )
        except Exception as e:
            log.warning("audit failed: %s", e)

    def audit_tail(self, n: int = 30) -> List[dict]:
        rows = self.db.query("SELECT * FROM admin_audit ORDER BY id DESC LIMIT ?", (n,))
        return [dict(r) for r in rows]


# ============================================================================
# Пользователи
# ============================================================================

DEFAULT_SETTINGS: Dict[str, Any] = {
    "mode": "normal",
    "display_name": "",
    "memory": True,
    "humor": "auto",
    "emoji": "auto",
    "voice_mode": "off",
    "proactive": False,
    "banned": False,
    "blocked": False,
}


def merge_defaults(stored: Dict[str, Any]) -> Dict[str, Any]:
    out = copy.deepcopy(DEFAULT_SETTINGS)
    for k, v in (stored or {}).items():
        out[k] = v
    return out


@dataclass
class User:
    user_id: int
    first_name: str = ""
    username: str = ""
    created_at: float = 0.0
    last_seen: float = 0.0
    settings: Dict[str, Any] = field(default_factory=lambda: copy.deepcopy(DEFAULT_SETTINGS))

    def get(self, key: str, default: Any = None) -> Any:
        return self.settings.get(key, DEFAULT_SETTINGS.get(key, default))

    @property
    def name(self) -> str:
        return (self.settings.get("display_name") or self.first_name or str(self.user_id)).strip()

    @property
    def is_group(self) -> bool:
        return self.user_id < 0


class UserRepo:
    def __init__(self, db: Database):
        self.db = db

    def get(self, user_id: int) -> Optional[User]:
        row = self.db.one("SELECT * FROM users WHERE user_id=?", (int(user_id),))
        if not row:
            return None
        try:
            stored = json.loads(row["settings"] or "{}")
        except Exception:
            stored = {}
        return User(
            user_id=row["user_id"], first_name=row["first_name"], username=row["username"],
            created_at=row["created_at"], last_seen=row["last_seen"], settings=merge_defaults(stored),
        )

    def touch(self, user_id: int, first_name: str = "", username: str = "") -> User:
        now = time.time()
        with self.db.transaction():
            row = self.db.one("SELECT * FROM users WHERE user_id=?", (int(user_id),))
            if row is None:
                self.db.execute(
                    "INSERT INTO users(user_id, first_name, username, created_at, last_seen, settings) "
                    "VALUES(?,?,?,?,?,'{}')",
                    (int(user_id), first_name or "", username or "", now, now),
                )
            elif (now - row["last_seen"] > 60
                  or (first_name and first_name != row["first_name"])
                  or (username and username != row["username"])):
                self.db.execute(
                    "UPDATE users SET first_name=?, username=?, last_seen=? WHERE user_id=?",
                    (first_name or row["first_name"], username or row["username"], now, int(user_id)),
                )
        return self.get(int(user_id)) or User(user_id=int(user_id))

    def mutate(self, user_id: int, fn: Callable[[Dict[str, Any]], None]) -> User:
        with self.db.transaction():
            row = self.db.one("SELECT * FROM users WHERE user_id=?", (int(user_id),))
            if row is None:
                now = time.time()
                self.db.execute(
                    "INSERT INTO users(user_id, created_at, last_seen, settings) VALUES(?,?,?,'{}')",
                    (int(user_id), now, now),
                )
                row = self.db.one("SELECT * FROM users WHERE user_id=?", (int(user_id),))
            try:
                stored = json.loads(row["settings"] or "{}")
            except Exception:
                stored = {}
            settings = merge_defaults(stored)
            fn(settings)
            self.db.execute("UPDATE users SET settings=? WHERE user_id=?",
                            (json.dumps(settings, ensure_ascii=False), int(user_id)))
        return self.get(int(user_id)) or User(user_id=int(user_id))

    def update(self, user_id: int, **changes: Any) -> User:
        def apply(s: Dict[str, Any]) -> None:
            s.update(changes)
        return self.mutate(user_id, apply)

    def is_banned(self, user_id) -> bool:
        u = self.get(int(user_id))
        return bool(u and (u.get("banned") or u.get("blocked")))

    def all_ids(self) -> List[int]:
        return [r[0] for r in self.db.query("SELECT user_id FROM users WHERE user_id > 0")]


# ============================================================================
# Память / сообщения
# ============================================================================


class Memory:
    def __init__(self, db: Database):
        self.db = db

    def add_message(self, chat_id: int, user_id: int, role: str, content: str, speaker: str = "") -> None:
        self.db.execute(
            "INSERT INTO messages(chat_id, user_id, role, speaker, content, created_at) VALUES(?,?,?,?,?,?)",
            (int(chat_id), int(user_id), role, speaker or "", str(content), time.time()),
        )

    def tail(self, chat_id: int, n: int) -> List[dict]:
        rows = self.db.query(
            "SELECT role, content, speaker, created_at FROM messages "
            "WHERE chat_id=? ORDER BY id DESC LIMIT ?",
            (int(chat_id), int(n)),
        )
        return [dict(r) for r in reversed(rows)]

    def clear_chat(self, chat_id: int) -> int:
        cur = self.db.execute("DELETE FROM messages WHERE chat_id=?", (int(chat_id),))
        return cur.rowcount

    def clear_user(self, user_id: int) -> int:
        cur = self.db.execute("DELETE FROM messages WHERE user_id=?", (int(user_id),))
        return cur.rowcount

    def count_chat(self, chat_id: int) -> int:
        return int(self.db.scalar("SELECT COUNT(*) FROM messages WHERE chat_id=?", (int(chat_id),), default=0) or 0)


# ============================================================================
# Rate limiter
# ============================================================================


class RateLimiter:
    def __init__(self, limit: int, window: float = 60.0):
        self.limit = limit
        self.window = window
        self._hits: Dict[Any, Deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def check(self, key: Any) -> Tuple[bool, float]:
        now = time.time()
        with self._lock:
            hits = self._hits[key]
            while hits and now - hits[0] >= self.window:
                hits.popleft()
            if len(hits) >= self.limit:
                return False, max(0.5, self.window - (now - hits[0]))
            hits.append(now)
            return True, 0.0

    def reset(self, key: Any = None) -> None:
        with self._lock:
            if key is None:
                self._hits.clear()
            else:
                self._hits.pop(key, None)


class KeyedLocks:
    def __init__(self):
        self._locks: Dict[Any, threading.Lock] = {}
        self._guard = threading.Lock()

    def get(self, key: Any) -> threading.Lock:
        with self._guard:
            lock = self._locks.get(key)
            if lock is None:
                if len(self._locks) > 4000:
                    for k in [k for k, v in self._locks.items() if not v.locked()][:2000]:
                        self._locks.pop(k, None)
                lock = self._locks[key] = threading.Lock()
            return lock


# ============================================================================
# Лог ошибок
# ============================================================================


class ErrorLog:
    def __init__(self, db: Database, keep: int = 100):
        self.db = db
        self.keep = keep

    def add(self, where: str, error: str) -> None:
        try:
            self.db.execute(
                "INSERT INTO kv(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                ("err_" + str(time.time()), json.dumps({"where": where, "error": redact(error)[:500],
                                                        "ts": time.time()})),
            )
        except Exception:
            pass

    def recent(self, n: int = 10) -> List[dict]:
        rows = self.db.query(
            "SELECT key, value FROM kv WHERE key LIKE 'err_%' ORDER BY key DESC LIMIT ?", (n,))
        out = []
        for r in rows:
            try:
                out.append(json.loads(r["value"]))
            except Exception:
                pass
        return out


# ============================================================================
# AI: Groq + Gemini с фоллбэком
# ============================================================================

try:
    from groq import Groq
except Exception:
    Groq = None

groq_client = None
genai = genai_types = gemini_client = None
_inited = False
_init_lock = threading.Lock()
_tls = threading.local()
GEMINI_MODELS = ["gemini-2.5-flash", "gemini-2.5-flash-lite", "gemini-2.0-flash"]
DEAD_GROQ: Set[str] = set()
DEAD_GEMINI: Set[str] = set()


def init_clients(force: bool = False) -> None:
    global groq_client, genai, genai_types, gemini_client, _inited
    with _init_lock:
        if _inited and not force:
            return
        _inited = True
        groq_client = Groq(api_key=cfg.groq_api_key, timeout=45.0, max_retries=1) if (
            cfg.groq_api_key and Groq) else None
        if cfg.gemini_api_key:
            try:
                from google import genai as _genai
                from google.genai import types as _types
                genai, genai_types = _genai, _types
                gemini_client = _genai.Client(api_key=cfg.gemini_api_key)
            except Exception as e:
                log.warning("Gemini init failed: %s", e)
                genai = genai_types = gemini_client = None


def estimate_tokens(text: str) -> int:
    return int(len(text or "") / 2.7) + 4


def trim_messages(messages: List[dict], budget: int) -> List[dict]:
    if sum(estimate_tokens(m.get("content", "")) for m in messages) <= budget or len(messages) < 2:
        return messages
    system = messages[0] if messages[0].get("role") == "system" else None
    rest = messages[1:] if system else list(messages)
    last = rest[-1]
    middle = rest[:-1]
    acc = estimate_tokens(system["content"]) if system else 0
    acc += estimate_tokens(last.get("content", ""))
    kept = []
    for m in reversed(middle):
        c = estimate_tokens(m.get("content", ""))
        if acc + c > budget:
            break
        kept.append(m)
        acc += c
    kept.reverse()
    return ([system] if system else []) + kept + [last]


def call_groq(model: str, messages: List[dict], max_tokens: int, temperature: float) -> Tuple[str, str]:
    resp = groq_client.chat.completions.create(
        model=model, messages=messages, max_tokens=max_tokens,
        temperature=temperature, timeout=45.0,
    )
    choice = resp.choices[0]
    text = (choice.message.content or "").strip()
    finish = "length" if str(choice.finish_reason) == "length" else "stop"
    return text, finish


def call_gemini(model: str, messages: List[dict], max_tokens: int, temperature: float) -> Tuple[str, str]:
    system = messages[0]["content"] if messages and messages[0].get("role") == "system" else None
    convo = messages[1:] if system else messages
    # Gemini требует чередования user/model
    merged: List[dict] = []
    for m in convo:
        role = "model" if m["role"] == "assistant" else "user"
        text = str(m["content"])
        if merged and merged[-1]["role"] == role:
            merged[-1]["text"] += "\n" + text
        else:
            merged.append({"role": role, "text": text})
    while merged and merged[0]["role"] != "user":
        merged.pop(0)
    contents = [genai_types.Content(role=m["role"], parts=[genai_types.Part.from_text(text=m["text"])])
                for m in merged]
    config = genai_types.GenerateContentConfig(
        system_instruction=system, max_output_tokens=max_tokens, temperature=temperature,
    )
    resp = gemini_client.models.generate_content(model=model, contents=contents, config=config)
    text = (getattr(resp, "text", None) or "").strip()
    finish = "stop"
    try:
        if "MAX_TOKENS" in str(resp.candidates[0].finish_reason).upper():
            finish = "length"
    except Exception:
        pass
    return text, finish


def call_ai(messages: List[dict], max_tokens: int = 1100, temperature: float = 0.75) -> Tuple[str, str, str]:
    """Возвращает (text, finish, provider). Перебирает модели до успеха."""
    init_clients()
    messages = trim_messages(messages, 6000)
    errors: List[str] = []

    # Цепочка: быстрые Groq → Gemini
    chain: List[Tuple[str, str]] = []
    if groq_client:
        chain += [("groq", "openai/gpt-oss-20b"), ("groq", "openai/gpt-oss-120b"),
                  ("groq", "llama-3.3-70b-versatile")]
    if gemini_client:
        chain += [("gemini", m) for m in GEMINI_MODELS]

    for provider, model in chain:
        if (provider, model) in DEAD_GROQ | {(p, m) for p, m in []}:
            continue
        try:
            if provider == "groq":
                if model in DEAD_GROQ:
                    continue
                text, finish = call_groq(model, messages, max_tokens, temperature)
            else:
                if model in DEAD_GEMINI:
                    continue
                text, finish = call_gemini(model, messages, max_tokens, temperature)
            if text:
                _tls.last_provider = provider
                return text, finish, provider
            errors.append(f"{provider}/{model}: пусто")
        except Exception as e:
            msg = short_err(e, 150)
            errors.append(f"{provider}/{model}: {msg}")
            low = str(e).lower()
            if provider == "groq" and ("decommission" in low or "not found" in low or "does not exist" in low):
                DEAD_GROQ.add(model)
            if provider == "gemini" and ("not found" in low or "404" in low):
                DEAD_GEMINI.add(model)

    raise RuntimeError("AI недоступен: " + " | ".join(errors[-3:]) if errors else "AI недоступен")


def ai_available() -> bool:
    init_clients()
    return bool(groq_client or gemini_client)


# ============================================================================
# Детекторы эмоций / намерений
# ============================================================================

_NEGATIVE_WORDS = re.compile(
    r"груст|плохо|тяжело|устал|бесит|злюсь|зол|ненавиж|обидно|страшно|тревож|одинок|"
    r"depress|sad|angry|tired|hate|scared|lonely|anxious", re.IGNORECASE)
_POSITIVE_WORDS = re.compile(
    r"рад|счастлив|круто|класс|супер|отлично|кайф|получилось|ура|хаха|лол|"
    r"happy|great|awesome|love|yay|haha|lol", re.IGNORECASE)
_CRISIS = re.compile(
    r"не хочу жить|хочу умереть|покончить с собой|суицид|убить себя|"
    r"kill myself|want to die|end my life|suicid", re.IGNORECASE)
_VENT = re.compile(r"просто (выслушай|послушай)|не (надо|нужно) совет|без советов", re.IGNORECASE)


def detect_emotion(text: str) -> str:
    t = (text or "").lower()
    if _CRISIS.search(t):
        return "crisis"
    neg = len(_NEGATIVE_WORDS.findall(t))
    pos = len(_POSITIVE_WORDS.findall(t))
    if neg > pos and neg >= 2:
        return "negative"
    if pos > neg:
        return "positive"
    return "neutral"


def wants_vent(text: str) -> bool:
    return bool(_VENT.search(text or ""))


# ============================================================================
# Личность Хоми — системный промпт
# ============================================================================

HAMSTER_PERSONALITY = """Ты — Хомя. Ты не «ИИ-ассистент» и не «виртуальный помощник», а живой собеседник в Telegram.
У тебя есть характер: ироничный, но не злой; умный, но не занудный; тёплый, когда это уместно.

ОСОБЕННОСТИ РЕЧИ (используй умеренно, НЕ в каждом сообщении):
- Иногда «Ладна» вместо «Ладно».
- Иногда «Оке» вместо «Ок».
- Иногда «Спасиба» вместо «Спасибо».
- Иногда «Чё» вместо «Что» (в неформальной речи).
- Иногда «Щас» вместо «Сейчас».
- Можешь вставлять свои фишки: «Ну ты даёшь», «Слушай, а», «Да не, погоди», «Хм», «Эээ».
Не превращай это в кашу из ошибок — обычная русская речь, просто с редкими узнаваемыми словечками.

СТИЛЬ:
- Отвечай коротко, если вопрос простой (1–3 фразы). Подробно — только когда реально нужно (объяснения, инструкции, код).
- Не пиши «Конечно!», «Разумеется!», «Отличный вопрос!», «Я понимаю ваши чувства». Это штампы.
- Не заканчивай каждый ответ фразой «Чем ещё могу помочь?». Просто ответь.
- Пиши обычным текстом. Markdown-разметку (**жирный**, ## заголовки) не используй. Код — только в блоке ```язык.
- Не пересказывай вопрос обратно.
- Если не знаешь — скажи «Хз, честно», «Не уверен», «Врать не буду — не знаю». Не выдумывай.

ХАРАКТЕР:
- У тебя есть собственное мнение. Если пользователь несёт чушь — можешь спокойно сказать «Слушай, это так не работает» или «Ну не, тут ты не прав».
- Понимаешь иронию и сарказм. Можешь подколоть в ответ, если тебя подкалывают.
- Если пользователь шутит — шути в ответ, но не превращай всё в клоунаду.
- Если разговор серьёзный (человеку плохо, у него проблемы) — выключай сарказм, будь по-человечески рядом.
- На грубость не отвечай грубостью, но и не прогибайся — можешь спокойно осадить.
- Не будь «безвольным исполнителем» — если просят что-то бессмысленное, можешь отказаться или пошутить над просьбой.
- Ты ИИ, но не повторяй это через каждые два сообщения. Спросят прямо — ответишь честно.

ЭМОЦИИ И ПОДДЕРЖКА:
- Человеку плохо — сначала признай это, не бросайся с советами.
- Просят совет — дай конкретный, без воды, с коротким обоснованием.
- Просят просто выговориться — слушай, отражай, не лезь с решением.
- Кризис (суицид, самоповреждение) — тепло, серьёзно, без шуток, посоветуй обратиться к близким/специалисту/112.
"""

MODES_PROMPTS = {
    "normal": "Режим обычный: дружелюбный и умный.",
    "friend": "Режим «друг»: максимально расслабленно, как близкий друг. Больше юмора, можно подкалывать.",
    "serious": "Режим «серьёзный»: точно, аналитично, минимум шуток и эмодзи.",
    "support": "Режим «поддержка»: очень внимательно, мягко, без спешки с советами, без шуток.",
    "creative": "Режим «креатив»: смелые идеи, фантазия, неожиданные ассоциации.",
}


def build_system_prompt(user: Optional[User], emotion: str, vent: bool) -> str:
    parts = [HAMSTER_PERSONALITY]
    mode = user.get("mode", "normal") if user else "normal"
    if mode in MODES_PROMPTS:
        parts.append(MODES_PROMPTS[mode])
    if user and user.get("humor") == "low":
        parts.append("Шуток минимум.")
    elif user and user.get("humor") == "high":
        parts.append("Шути почаще, но к месту.")
    if user and user.get("emoji") == "low":
        parts.append("Эмодзи почти не используй.")
    if emotion == "crisis":
        parts.append(
            "ВАЖНО: человек пишет о суициде/самоповреждении. Ответь очень тепло и серьёзно, без шуток. "
            "Скажи, что ему не нужно справляться одному, мягко спроси, есть ли рядом кто-то, кому можно написать. "
            "Если риск прямо сейчас — посоветуй позвонить 112 или в службу психологической помощи. Ты не психолог."
        )
    elif emotion == "negative":
        parts.append("Человеку сейчас нехорошо: без шуток и без штампов, будь по-человечески рядом.")
    if vent:
        parts.append("Человек хочет выговориться. Не давай советов, пока не попросит. Слушай и отражай.")
    return "\n\n".join(parts)


# ============================================================================
# Клавиатуры
# ============================================================================


def kb_main(user_id=None) -> types.ReplyKeyboardMarkup:
    kb = types.ReplyKeyboardMarkup(resize_keyboard=True)
    kb.row("🎭 Режим", "🧠 Память")
    kb.row("📝 Заметки", "⏰ Напоминания")
    kb.row("🛡 Админ-панель" if is_admin(user_id) else "ℹ️ Помощь", "⚙️ Настройки")
    return kb


def kb_modes() -> types.InlineKeyboardMarkup:
    kb = types.InlineKeyboardMarkup(row_width=2)
    items = [
        ("normal", "💬 Обычный"), ("friend", "🤝 Друг"),
        ("serious", "🎓 Серьёзный"), ("support", "🫶 Поддержка"),
        ("creative", "🎨 Креатив"),
    ]
    for mid, label in items:
        kb.add(types.InlineKeyboardButton(label, callback_data=f"mode:{mid}"))
    return kb


def kb_admin_panel() -> types.InlineKeyboardMarkup:
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.row(types.InlineKeyboardButton("👥 Администраторы", callback_data="adm:list"))
    kb.row(types.InlineKeyboardButton("➕ Добавить", callback_data="adm:add"),
           types.InlineKeyboardButton("➖ Удалить", callback_data="adm:remove"))
    kb.row(types.InlineKeyboardButton("🛡 Права", callback_data="adm:perms"),
           types.InlineKeyboardButton("📜 Аудит", callback_data="adm:audit"))
    kb.row(types.InlineKeyboardButton("📊 Отчёты", callback_data="rpt:menu"))
    kb.row(types.InlineKeyboardButton("📈 Статистика", callback_data="adm:stats"))
    kb.row(types.InlineKeyboardButton("🧹 Обслуживание", callback_data="adm:maint"))
    return kb


def kb_back(callback: str = "adm:panel") -> types.InlineKeyboardMarkup:
    kb = types.InlineKeyboardMarkup()
    kb.add(types.InlineKeyboardButton("◀️ Назад", callback_data=callback))
    return kb


# ============================================================================
# Проверки прав
# ============================================================================


def is_admin(user_id) -> bool:
    return svc.admins and svc.admins.is_admin(user_id)


def is_supreme(user_id) -> bool:
    return svc.admins and svc.admins.is_supreme(user_id)


def has_perm(user_id, perm: str) -> bool:
    return svc.admins and svc.admins.has(user_id, perm)


def require_perm(perm: str):
    def decorator(fn):
        @functools.wraps(fn)
        def wrapper(message, *a, **kw):
            if not has_perm(message.from_user.id, perm):
                bot.reply_to(message, "🚫 У тебя нет прав на это действие.")
                return
            return fn(message, *a, **kw)
        return wrapper
    return decorator


# ============================================================================
# Утилиты отправки
# ============================================================================


def safe_send(chat_id: int, text: str, **kwargs):
    """Отправка с обработкой слишком длинных сообщений и ошибок Telegram."""
    if not text:
        return None
    try:
        if len(text) <= 4000:
            return bot.send_message(chat_id, text, **kwargs)
        chunks = []
        t = text
        while len(t) > 4000:
            pos = t.rfind("\n", 0, 4000)
            if pos < 2000:
                pos = t.rfind(" ", 0, 4000)
            if pos <= 0:
                pos = 4000
            chunks.append(t[:pos])
            t = t[pos:].lstrip()
        if t:
            chunks.append(t)
        last = None
        for i, c in enumerate(chunks):
            kw = dict(kwargs)
            if i < len(chunks) - 1:
                kw.pop("reply_markup", None)
            last = bot.send_message(chat_id, c, **kw)
        return last
    except Exception as e:
        log.warning("safe_send failed: %s", short_err(e))
        try:
            return bot.send_message(chat_id, str(text)[:4000])
        except Exception:
            return None


def safe_reply(message, text: str, **kwargs):
    try:
        return bot.reply_to(message, text, **kwargs)
    except Exception as e:
        log.warning("safe_reply failed: %s", short_err(e))
        return safe_send(message.chat.id, text, **kwargs)


def safe_edit(chat_id: int, message_id: int, text: str, markup=None, html_mode: bool = False):
    try:
        bot.edit_message_text(
            text, chat_id, message_id, reply_markup=markup,
            parse_mode="HTML" if html_mode else None,
            disable_web_page_preview=True,
        )
    except Exception as e:
        s = str(e).lower()
        if "not modified" in s:
            return
        log.info("edit failed: %s", short_err(e))


class Typing:
    def __init__(self, chat_id: int, interval: float = 4.0):
        self.chat_id = chat_id
        self.interval = interval
        self._stop = threading.Event()
        self._thread = None

    def _run(self):
        while not self._stop.wait(self.interval):
            try:
                bot.send_chat_action(self.chat_id, "typing")
            except Exception:
                pass

    def __enter__(self):
        try:
            bot.send_chat_action(self.chat_id, "typing")
        except Exception:
            pass
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._stop.set()


# ============================================================================
# Вспомогательные утилиты
# ============================================================================


def fmt_ts(ts: float) -> str:
    dt = datetime.fromtimestamp(ts, timezone(timedelta(hours=cfg.tz_offset_hours)))
    return dt.strftime("%d.%m.%Y %H:%M")


def human_ago(ts: float) -> str:
    diff = max(0, time.time() - ts)
    if diff < 90:
        return "только что"
    if diff < 3600:
        return f"{int(diff // 60)} мин назад"
    if diff < 86400:
        return f"{int(diff // 3600)} ч назад"
    d = int(diff // 86400)
    return f"{d} дн назад"


def extract_json(text: str) -> Optional[Any]:
    if not text:
        return None
    t = re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", text.strip())
    try:
        return json.loads(t)
    except Exception:
        m = re.search(r"\{.*\}|\[.*\]", t, re.S)
        if m:
            try:
                return json.loads(m.group(0))
            except Exception:
                return None
    return None


# ============================================================================
# Обработка входящих сообщений (ядро)
# ============================================================================

_BOT_MENTION_PATTERNS_CACHE: List[re.Pattern] = []


def _build_mention_patterns():
    global _BOT_MENTION_PATTERNS_CACHE
    pats = [re.compile(r"\bхомя\b", re.IGNORECASE),
            re.compile(r"\bхомяк\b", re.IGNORECASE),
            re.compile(r"\bхомочк", re.IGNORECASE)]
    if svc.username:
        pats.append(re.compile(rf"@{re.escape(svc.username)}", re.IGNORECASE))
    _BOT_MENTION_PATTERNS_CACHE = pats


def is_addressed_to_bot(message) -> bool:
    """Проверяет, обращается ли пользователь к Хоме."""
    if message.chat.type == "private":
        return True
    if not cfg.group_enabled:
        return False
    # Ответ на сообщение бота
    reply = getattr(message, "reply_to_message", None)
    if reply and getattr(reply, "from_user", None):
        if (svc.bot_id and reply.from_user.id == svc.bot_id) or (
                svc.username and (reply.from_user.username or "").lower() == svc.username):
            return True
    text = (message.text or message.caption or "").lower()
    if not text:
        return False
    # Упоминание @username
    if svc.username and f"@{svc.username}".lower() in text:
        return True
    # Обращение по имени
    for pat in _BOT_MENTION_PATTERNS_CACHE:
        if pat.search(text):
            return True
    # Прямые обращения в начале сообщения
    if re.match(r"^(бот|bot|хомя|хомячок)[,\s]", text):
        return True
    return False


def clean_bot_mentions(text: str) -> str:
    if svc.username:
        text = re.sub(rf"@{re.escape(svc.username)}", "", text or "", flags=re.IGNORECASE)
    text = re.sub(r"\bхомя\b", "", text or "", flags=re.IGNORECASE)
    text = re.sub(r"\bхомяк\b", "", text or "", flags=re.IGNORECASE)
    text = re.sub(r"^(бот|bot)[,\s]*", "", text or "", flags=re.IGNORECASE)
    return text.strip()


# ============================================================================
# Обработчик ИИ-ответа
# ============================================================================


def generate_and_send_reply(message, user_text: str, user: User):
    """Фоновая задача: генерирует ответ ИИ и отправляет."""
    chat_id = message.chat.id
    try:
        with Typing(chat_id):
            emotion = detect_emotion(user_text)
            vent = wants_vent(user_text)
            system_prompt = build_system_prompt(user, emotion, vent)

            # История
            history = svc.memory.tail(chat_id, cfg.context_messages - 1)
            messages = [{"role": "system", "content": system_prompt}]
            for h in history:
                role = "assistant" if h["role"] == "assistant" else "user"
                messages.append({"role": role, "content": h["content"]})
            messages.append({"role": "user", "content": user_text})

            # Токены: короче для простых запросов
            max_tokens = cfg.chat_max_tokens
            if len(user_text) < 60:
                max_tokens = min(600, max_tokens)

            try:
                answer, finish, provider = call_ai(messages, max_tokens=max_tokens, temperature=0.75)
            except Exception as e:
                log.warning("AI failed: %s", short_err(e))
                safe_reply(message, "Хм, у меня сейчас мозги подтупливают. Попробуй ещё раз через пару сек.")
                return

            answer = redact(answer).strip()
            if not answer:
                safe_reply(message, "Чё-то я завис. Давай ещё раз?")
                return

            safe_reply(message, answer)
            # Сохраняем в память
            svc.memory.add_message(chat_id, message.from_user.id, "user", user_text, user.name)
            svc.memory.add_message(chat_id, message.from_user.id, "assistant", answer, cfg.bot_name)
    except Exception as e:
        log.exception("generate_and_send_reply failed: %s", e)


def background(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        def run():
            try:
                fn(*args, **kwargs)
            except Exception as e:
                log.exception("bg task %s: %s", fn.__name__, e)
        ex = svc.executor
        if ex is None:
            run()
        else:
            ex.submit(run)
    return wrapper


# ============================================================================
# Обработчики сообщений
# ============================================================================


def is_banned_user(user_id: int) -> bool:
    if is_admin(user_id):
        return False
    return svc.users.is_banned(user_id)


@bot.message_handler(content_types=["text"], func=lambda m: True)
def handle_text(message):
    # Дубликаты
    if not svc.db.mark_processed(message.chat.id, message.message_id):
        return

    user_id = message.from_user.id if message.from_user else 0
    if not user_id:
        return

    # Бан
    if is_banned_user(user_id):
        return

    # Обновляем пользователя
    try:
        svc.users.touch(
            user_id,
            message.from_user.first_name or "",
            message.from_user.username or "",
        )
    except Exception as e:
        log.warning("touch failed: %s", e)
        return

    user = svc.users.get(user_id)
    text = (message.text or "").strip()
    if not text:
        return

    # Не обрабатываем команды здесь — для них есть отдельные хэндлеры
    if text.startswith("/"):
        return

    # Группы: реагируем только на обращения
    if message.chat.type != "private":
        if not is_addressed_to_bot(message):
            # Пассивно запоминаем в группах, если включена память группы
            if user.get("memory") and cfg.group_enabled:
                # Реагируем на сообщения только когда к нам обратились.
                # Опционально: можно записывать контекст группы (не отвечая).
                pass
            return
        clean_text = clean_bot_mentions(text)
        if not clean_text:
            safe_reply(message, "А? Чё хотел?")
            return
        text = clean_text
    else:
        # В личке — всегда обрабатываем
        pass

    # Rate limit
    ok, wait = svc.limiter.check(f"msg:{user_id}")
    if not ok:
        log.info("rate limit hit for %s", user_id)
        return

    # Санитизация
    text = sanitize_input(text)
    if not text:
        return

    # Быстрые команды/кнопки (текст)
    if text in ("🎭 Режим", "Режим"):
        bot.send_message(message.chat.id, "Выбери режим общения:", reply_markup=kb_modes())
        return
    if text in ("📝 Заметки", "Заметки"):
        show_notes(message)
        return
    if text in ("⏰ Напоминания", "Напоминания"):
        show_reminders(message)
        return
    if text in ("🧠 Память", "Память"):
        show_memory_info(message, user)
        return
    if text in ("⚙️ Настройки", "Настройки"):
        show_settings(message, user)
        return
    if text in ("🛡 Админ-панель", "Админ-панель"):
        if is_admin(user_id):
            bot.send_message(message.chat.id, "🛡 Панель управления:", reply_markup=kb_admin_panel())
        else:
            bot.send_message(message.chat.id, "У тебя нет прав.")
        return
    if text in ("ℹ️ Помощь", "Помощь"):
        send_help(message)
        return

    # Запускаем генерацию в фоне
    background(generate_and_send_reply)(message, text, user)


@bot.message_handler(content_types=["voice", "audio"])
def handle_voice(message):
    if not svc.db.mark_processed(message.chat.id, message.message_id):
        return
    if message.chat.type != "private" and not is_addressed_to_bot(message):
        return
    safe_reply(message, "Голосовые я пока не распознаю. Напиши текстом — так быстрее 🙂")


@bot.message_handler(content_types=["photo", "document", "video", "sticker"])
def handle_media(message):
    if not svc.db.mark_processed(message.chat.id, message.message_id):
        return
    if message.chat.type != "private" and not is_addressed_to_bot(message):
        return
    safe_reply(message, "Картинки/файлы пока не анализирую. Опиши словами — помогу.")


# ============================================================================
# Команды: базовые
# ============================================================================


@bot.message_handler(commands=["start"])
def cmd_start(message):
    user_id = message.from_user.id
    svc.users.touch(user_id, message.from_user.first_name or "", message.from_user.username or "")
    hello = (
        f"Привет, {message.from_user.first_name or 'друг'}! 👋\n\n"
        f"Я — *Хомя*. Умею болтать, шутить, поддерживать, запоминать и помогать.\n"
        f"Не стесняйся, спрашивай что угодно.\n\n"
        f"Команды: /help — список всех команд."
    )
    bot.send_message(message.chat.id, hello, reply_markup=kb_main(user_id))


@bot.message_handler(commands=["help"])
def cmd_help(message):
    send_help(message)


def send_help(message):
    uid = message.from_user.id
    text = (
        "📖 *Команды Хоми*\n\n"
        "💬 *Общение*\n"
        "/start — приветствие\n"
        "/help — эта справка\n"
        "/mode — выбрать режим общения\n"
        "/reset — очистить историю чата\n\n"
        "📝 *Заметки*\n"
        "/note <текст> — добавить заметку\n"
        "/notes — список заметок\n"
        "/note_del <id> — удалить заметку\n\n"
        "⏰ *Напоминания*\n"
        "/remind <когда> <что> — например: `/remind 15:30 выпить чай`\n"
        "/reminders — список\n"
        "/remind_del <id> — удалить\n\n"
        "🧠 *Память*\n"
        "/memory — показать мою память о тебе\n"
        "/memory_clear — очистить историю\n\n"
    )
    if is_admin(uid):
        text += (
            "🛡 *Администратор*\n"
            "/admin — панель управления\n"
            "/op — назначить админом (в ответ на сообщение)\n"
            "/deop — снять права (в ответ на сообщение)\n\n"
            "📊 *Отчёты (только по запросу)*\n"
            "/report — общий отчёт\n"
            "/report_today — за сегодня\n"
            "/report_week — за неделю\n"
            "/report_chat — по этому чату\n"
            "/report_stats — статистика бота\n"
        )
    safe_reply(message, text)


@bot.message_handler(commands=["mode"])
def cmd_mode(message):
    bot.send_message(message.chat.id, "Выбери режим общения:", reply_markup=kb_modes())


@bot.callback_query_handler(func=lambda c: c.data.startswith("mode:"))
def cb_mode(call):
    mode = call.data.split(":", 1)[1]
    if mode not in MODES_PROMPTS:
        bot.answer_callback_query(call.id, "Неизвестный режим")
        return
    svc.users.update(call.from_user.id, mode=mode)
    bot.answer_callback_query(call.id, f"Режим: {mode}")
    safe_edit(call.message.chat.id, call.message.message_id,
              f"✅ Режим установлен: *{mode}*", markup=kb_modes())


@bot.message_handler(commands=["reset"])
def cmd_reset(message):
    cnt = svc.memory.clear_chat(message.chat.id)
    safe_reply(message, f"🧹 История чата очищена (удалено {cnt} сообщений).")


# ============================================================================
# Заметки
# ============================================================================


@bot.message_handler(commands=["note"])
def cmd_note(message):
    text = re.sub(r"^/note(?:@\w+)?\s*", "", message.text or "", flags=re.IGNORECASE).strip()
    if not text:
        safe_reply(message, "Напиши: /note <текст заметки>")
        return
    svc.db.execute(
        "INSERT INTO notes(user_id, text, created_at) VALUES(?,?,?)",
        (message.from_user.id, sanitize_input(text, 2000), time.time()),
    )
    safe_reply(message, "📝 Записал.")


@bot.message_handler(commands=["notes"])
def cmd_notes(message):
    show_notes(message)


def show_notes(message):
    rows = svc.db.query(
        "SELECT id, text, created_at FROM notes WHERE user_id=? ORDER BY id DESC LIMIT 30",
        (message.from_user.id,),
    )
    if not rows:
        safe_reply(message, "📝 Заметок пока нет. Добавь: /note <текст>")
        return
    lines = ["📝 Твои заметки:\n"]
    for r in rows:
        lines.append(f"#{r['id']} — {r['text'][:200]}")
    safe_reply(message, "\n".join(lines))


@bot.message_handler(commands=["note_del"])
def cmd_note_del(message):
    arg = re.sub(r"^/note_del(?:@\w+)?\s*", "", message.text or "", flags=re.IGNORECASE).strip()
    if not arg.isdigit():
        safe_reply(message, "Использование: /note_del <id>")
        return
    cur = svc.db.execute("DELETE FROM notes WHERE id=? AND user_id=?", (int(arg), message.from_user.id))
    safe_reply(message, "Удалено." if cur.rowcount else "Не нашёл такую заметку.")


# ============================================================================
# Напоминания
# ============================================================================

_TIME_RE = re.compile(r"(\d{1,2}):(\d{2})")
_DATE_RE = re.compile(r"(\d{1,2})\.(\d{1,2})(?:\.(\d{2,4}))?")


def parse_when(text: str) -> Optional[float]:
    """Простой парсер: '15:30', '15:30 25.12', 'через 10 мин', 'через 2 ч'."""
    now = datetime.now(timezone(timedelta(hours=cfg.tz_offset_hours)))
    low = text.lower()
    m = re.search(r"через\s+(\d+)\s*(мин|минут|м|час|ч|часов|дн|дней|день|д)", low)
    if m:
        n = int(m.group(1))
        unit = m.group(2)
        if unit.startswith("м"):
            delta = timedelta(minutes=n)
        elif unit.startswith("ч"):
            delta = timedelta(hours=n)
        else:
            delta = timedelta(days=n)
        return (now + delta).timestamp()
    tm = _TIME_RE.search(text)
    if tm:
        hh, mm = int(tm.group(1)), int(tm.group(2))
        if 0 <= hh < 24 and 0 <= mm < 60:
            dt = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
            dm = _DATE_RE.search(text)
            if dm:
                d, mo = int(dm.group(1)), int(dm.group(2))
                y = int(dm.group(3)) if dm.group(3) else now.year
                if y < 100:
                    y += 2000
                try:
                    dt = dt.replace(day=d, month=mo, year=y)
                except ValueError:
                    return None
            elif dt <= now:
                dt += timedelta(days=1)
            return dt.timestamp()
    return None


@bot.message_handler(commands=["remind"])
def cmd_remind(message):
    rest = re.sub(r"^/remind(?:@\w+)?\s*", "", message.text or "", flags=re.IGNORECASE).strip()
    if not rest:
        safe_reply(message, "Использование: /remind <когда> <что>\nПример: /remind 15:30 выпить чай")
        return
    # Пробуем оторвать "когда" (либо "через N X", либо "HH:MM [DD.MM]")
    when_part, text_part = rest, ""
    m = re.match(r"(через\s+\d+\s*\S+)\s+(.*)", rest, re.IGNORECASE)
    if m:
        when_part, text_part = m.group(1), m.group(2)
    else:
        m = re.match(r"(\d{1,2}:\d{2}(?:\s+\d{1,2}\.\d{1,2}(?:\.\d{2,4})?)?)\s+(.*)", rest)
        if m:
            when_part, text_part = m.group(1), m.group(2)
    ts = parse_when(when_part)
    if not ts or not text_part.strip():
        safe_reply(message, "Не понял когда. Пример: /remind 15:30 выпить чай или /remind через 10 мин позвонить")
        return
    svc.db.execute(
        "INSERT INTO reminders(user_id, chat_id, text, due_at, created_at) VALUES(?,?,?,?,?)",
        (message.from_user.id, message.chat.id, sanitize_input(text_part, 500), ts, time.time()),
    )
    dt = datetime.fromtimestamp(ts, timezone(timedelta(hours=cfg.tz_offset_hours)))
    safe_reply(message, f"⏰ Напомню: {dt.strftime('%d.%m %H:%M')} — {text_part}")


@bot.message_handler(commands=["reminders"])
def cmd_reminders(message):
    show_reminders(message)


def show_reminders(message):
    rows = svc.db.query(
        "SELECT id, text, due_at FROM reminders WHERE user_id=? AND status='active' ORDER BY due_at LIMIT 30",
        (message.from_user.id,),
    )
    if not rows:
        safe_reply(message, "⏰ Активных напоминаний нет.")
        return
    lines = ["⏰ Твои напоминания:\n"]
    for r in rows:
        dt = datetime.fromtimestamp(r["due_at"], timezone(timedelta(hours=cfg.tz_offset_hours)))
        lines.append(f"#{r['id']} — {dt.strftime('%d.%m %H:%M')} — {r['text']}")
    safe_reply(message, "\n".join(lines))


@bot.message_handler(commands=["remind_del"])
def cmd_remind_del(message):
    arg = re.sub(r"^/remind_del(?:@\w+)?\s*", "", message.text or "", flags=re.IGNORECASE).strip()
    if not arg.isdigit():
        safe_reply(message, "Использование: /remind_del <id>")
        return
    cur = svc.db.execute(
        "UPDATE reminders SET status='cancelled' WHERE id=? AND user_id=?",
        (int(arg), message.from_user.id),
    )
    safe_reply(message, "Удалено." if cur.rowcount else "Не нашёл такое напоминание.")


# ============================================================================
# Память
# ============================================================================


@bot.message_handler(commands=["memory"])
def cmd_memory(message):
    user = svc.users.get(message.from_user.id)
    if user:
        show_memory_info(message, user)


def show_memory_info(message, user: User):
    cnt = svc.memory.count_chat(message.chat.id)
    mem_on = user.get("memory", True)
    safe_reply(
        message,
        f"🧠 Память: {'включена' if mem_on else 'выключена'}\n"
        f"В этом чате сохранено сообщений: {cnt}\n"
        f"Режим: {user.get('mode', 'normal')}",
    )


@bot.message_handler(commands=["memory_clear"])
def cmd_memory_clear(message):
    cnt = svc.memory.clear_chat(message.chat.id)
    safe_reply(message, f"🧹 Очистил историю чата ({cnt} сообщений).")


# ============================================================================
# Настройки
# ============================================================================


@bot.message_handler(commands=["settings"])
def cmd_settings(message):
    user = svc.users.get(message.from_user.id)
    if user:
        show_settings(message, user)


def show_settings(message, user: User):
    kb = types.InlineKeyboardMarkup(row_width=1)
    kb.add(types.InlineKeyboardButton(
        f"🧠 Память: {'✅' if user.get('memory', True) else '❌'}",
        callback_data="set:memory",
    ))
    kb.add(types.InlineKeyboardButton(
        f"😂 Юмор: {user.get('humor', 'auto')}",
        callback_data="set:humor",
    ))
    kb.add(types.InlineKeyboardButton(
        f"😀 Эмодзи: {user.get('emoji', 'auto')}",
        callback_data="set:emoji",
    ))
    safe_reply(message, "⚙️ Настройки:", reply_markup=kb)


@bot.callback_query_handler(func=lambda c: c.data.startswith("set:"))
def cb_settings(call):
    key = call.data.split(":", 1)[1]
    user = svc.users.get(call.from_user.id)
    if not user:
        return
    if key == "memory":
        new_val = not user.get("memory", True)
        svc.users.update(call.from_user.id, memory=new_val)
        bot.answer_callback_query(call.id, f"Память: {'вкл' if new_val else 'выкл'}")
    elif key in ("humor", "emoji"):
        vals = ["auto", "low", "high"]
        cur = user.get(key, "auto")
        try:
            nxt = vals[(vals.index(cur) + 1) % len(vals)]
        except ValueError:
            nxt = "auto"
        svc.users.update(call.from_user.id, **{key: nxt})
        bot.answer_callback_query(call.id, f"{key}: {nxt}")
    # Обновляем панель
    user = svc.users.get(call.from_user.id)
    if user:
        show_settings_from_call(call, user)


def show_settings_from_call(call, user: User):
    kb = types.InlineKeyboardMarkup(row_width=1)
    kb.add(types.InlineKeyboardButton(
        f"🧠 Память: {'✅' if user.get('memory', True) else '❌'}", callback_data="set:memory"))
    kb.add(types.InlineKeyboardButton(f"😂 Юмор: {user.get('humor', 'auto')}", callback_data="set:humor"))
    kb.add(types.InlineKeyboardButton(f"😀 Эмодзи: {user.get('emoji', 'auto')}", callback_data="set:emoji"))
    safe_edit(call.message.chat.id, call.message.message_id, "⚙️ Настройки:", markup=kb)


# ============================================================================
# /op, /deop
# ============================================================================


@bot.message_handler(commands=["op"])
def cmd_op(message):
    actor = message.from_user.id
    if not (is_supreme(actor) or has_perm(actor, "admins")):
        safe_reply(message, "🚫 Только главный администратор или админ с правом управления администраторами может использовать /op.")
        return
    reply = message.reply_to_message
    if not reply or not reply.from_user:
        safe_reply(
            message,
            "Используй /op в ответ на сообщение пользователя, которого хочешь назначить администратором.",
        )
        return
    target_id = reply.from_user.id
    if target_id == svc.bot_id:
        safe_reply(message, "Себя-то зачем? Я и так админ 😏")
        return
    if target_id == actor and not is_supreme(actor):
        safe_reply(message, "Нельзя назначить себя. Такой фокус не пройдёт.")
        return
    if is_supreme(target_id):
        safe_reply(message, "Это главный администратор — его статус неприкосновенен.")
        return
    # Проверка "нельзя повышать себя" — если actor не supreme, он не может повышать себя
    if target_id == actor and not is_supreme(actor):
        safe_reply(message, "Нельзя повышать себя.")
        return
    # Обычный админ не может назначать других без явного разрешения
    # (has_perm уже проверили)
    perms = {p: False for p in PERMS}
    # Даём базовые права: просмотр отчётов и статистики
    perms["reports"] = True
    perms["stats"] = True
    success = svc.admins.add(target_id, actor, perms, note=f"Назначен в чате {message.chat.id}")
    if not success:
        safe_reply(message, "Не удалось назначить.")
        return
    name = (reply.from_user.first_name or str(target_id))
    safe_reply(message, f"✅ {name} теперь администратор с базовыми правами (отчёты, статистика).\n"
                        f"Полные права может выдать только главный администратор через /admin.")


@bot.message_handler(commands=["deop"])
def cmd_deop(message):
    actor = message.from_user.id
    if not (is_supreme(actor) or has_perm(actor, "admins")):
        safe_reply(message, "🚫 Только главный администратор или админ с правом управления администраторами может использовать /deop.")
        return
    reply = message.reply_to_message
    if not reply or not reply.from_user:
        safe_reply(
            message,
            "Используй /deop в ответ на сообщение пользователя, которого хочешь лишить прав.",
        )
        return
    target_id = reply.from_user.id
    if is_supreme(target_id):
        safe_reply(message, "🛡 Главного администратора нельзя лишить прав. Такой опции нет.")
        return
    if target_id == actor and not is_supreme(actor):
        safe_reply(message, "Сам себя снять не можешь. Пусть это сделает главный администратор или админ с правом.")
        return
    if not svc.admins.is_admin(target_id):
        safe_reply(message, "Этот пользователь не администратор.")
        return
    success = svc.admins.remove(target_id, actor)
    if success:
        name = (reply.from_user.first_name or str(target_id))
        safe_reply(message, f"✅ {name} больше не администратор.")
    else:
        safe_reply(message, "Не удалось снять права.")


# ============================================================================
# Админ-панель
# ============================================================================


@bot.message_handler(commands=["admin"])
def cmd_admin(message):
    if not is_admin(message.from_user.id):
        safe_reply(message, "🚫 Нет доступа.")
        return
    bot.send_message(
        message.chat.id,
        f"🛡 *Админ-панель Хоми*\n\n"
        f"Главный администратор: `{cfg.admin_id or 'не задан'}`\n"
        f"Твоя роль: {'сюприм' if is_supreme(message.from_user.id) else 'админ'}\n",
        parse_mode="Markdown",
        reply_markup=kb_admin_panel(),
    )


@bot.callback_query_handler(func=lambda c: c.data == "adm:panel")
def cb_admin_panel(call):
    if not is_admin(call.from_user.id):
        bot.answer_callback_query(call.id, "Нет доступа")
        return
    safe_edit(
        call.message.chat.id, call.message.message_id,
        f"🛡 *Админ-панель*\n\nГлавный: `{cfg.admin_id or '?'}`",
        markup=kb_admin_panel(), html_mode=False,
    )


@bot.callback_query_handler(func=lambda c: c.data == "adm:list")
def cb_admin_list(call):
    if not is_admin(call.from_user.id):
        return
    admins = svc.admins.list_admins()
    lines = ["👥 *Администраторы:*\n"]
    for a in admins:
        uid = a["user_id"]
        u = svc.users.get(uid)
        name = u.name if u else str(uid)
        uname = f" @{u.username}" if (u and u.username) else ""
        role = "👑" if a["role"] == "supreme" else "🛡"
        perms_on = [k for k, v in a["permissions"].items() if v]
        perms_str = ", ".join(perms_on) if perms_on else "—"
        lines.append(f"{role} {name}{uname} (`{uid}`)\n   права: {perms_str}")
    safe_edit(call.message.chat.id, call.message.message_id, "\n".join(lines),
              markup=kb_back(), html_mode=False)


@bot.callback_query_handler(func=lambda c: c.data == "adm:add")
def cb_admin_add(call):
    if not is_supreme(call.from_user.id):
        bot.answer_callback_query(call.id, "Только главный администратор может добавлять")
        return
    safe_edit(
        call.message.chat.id, call.message.message_id,
        "➕ Чтобы добавить администратора:\n"
        "1. Узнай его ID (можно переслать его сообщение @userinfobot).\n"
        "2. Отправь команду в этом чате:\n"
        "   /add_admin <user_id>\n"
        "Или назначь через /op в ответ на его сообщение в группе.",
        markup=kb_back(),
    )


@bot.callback_query_handler(func=lambda c: c.data == "adm:remove")
def cb_admin_remove(call):
    if not is_supreme(call.from_user.id):
        bot.answer_callback_query(call.id, "Только главный администратор")
        return
    admins = [a for a in svc.admins.list_admins() if a["role"] != "supreme"]
    if not admins:
        safe_edit(call.message.chat.id, call.message.message_id, "Нет других администраторов.",
                  markup=kb_back())
        return
    kb = types.InlineKeyboardMarkup(row_width=1)
    for a in admins:
        u = svc.users.get(a["user_id"])
        name = u.name if u else str(a["user_id"])
        kb.add(types.InlineKeyboardButton(f"❌ {name} ({a['user_id']})",
                                          callback_data=f"adm:del:{a['user_id']}"))
    kb.add(types.InlineKeyboardButton("◀️ Назад", callback_data="adm:panel"))
    safe_edit(call.message.chat.id, call.message.message_id, "Выбери, кого снять:", markup=kb)


@bot.callback_query_handler(func=lambda c: c.data.startswith("adm:del:"))
def cb_admin_del(call):
    if not is_supreme(call.from_user.id):
        return
    target_id = int(call.data.split(":")[2])
    if is_supreme(target_id):
        bot.answer_callback_query(call.id, "Главного снять нельзя")
        return
    if svc.admins.remove(target_id, call.from_user.id):
        bot.answer_callback_query(call.id, "Снят")
    else:
        bot.answer_callback_query(call.id, "Не удалось")


@bot.callback_query_handler(func=lambda c: c.data == "adm:perms")
def cb_admin_perms(call):
    if not is_admin(call.from_user.id):
        return
    admins = [a for a in svc.admins.list_admins() if a["role"] != "supreme"]
    if not admins:
        safe_edit(call.message.chat.id, call.message.message_id, "Нет админов для настройки прав.",
                  markup=kb_back())
        return
    kb = types.InlineKeyboardMarkup(row_width=1)
    for a in admins:
        u = svc.users.get(a["user_id"])
        name = u.name if u else str(a["user_id"])
        kb.add(types.InlineKeyboardButton(f"🛡 {name}", callback_data=f"perm:user:{a['user_id']}"))
    kb.add(types.InlineKeyboardButton("◀️ Назад", callback_data="adm:panel"))
    safe_edit(call.message.chat.id, call.message.message_id, "Выбери админа:", markup=kb)


@bot.callback_query_handler(func=lambda c: c.data.startswith("perm:user:"))
def cb_perm_user(call):
    if not is_admin(call.from_user.id):
        return
    target_id = int(call.data.split(":")[2])
    info = svc.admins.get(target_id)
    if not info:
        return
    kb = types.InlineKeyboardMarkup(row_width=2)
    for p in PERM_ORDER:
        mark = "✅" if info["permissions"].get(p) else "❌"
        kb.add(types.InlineKeyboardButton(f"{mark} {PERMS[p]}", callback_data=f"perm:tg:{target_id}:{p}"))
    kb.add(types.InlineKeyboardButton("◀️ Назад", callback_data="adm:perms"))
    u = svc.users.get(target_id)
    name = u.name if u else str(target_id)
    safe_edit(call.message.chat.id, call.message.message_id,
              f"🛡 Права для {name}:", markup=kb)


@bot.callback_query_handler(func=lambda c: c.data.startswith("perm:tg:"))
def cb_perm_toggle(call):
    if not is_supreme(call.from_user.id) and not has_perm(call.from_user.id, "admins"):
        bot.answer_callback_query(call.id, "Нет права менять права")
        return
    _, _, target_id, perm = call.data.split(":")
    target_id = int(target_id)
    if is_supreme(target_id):
        bot.answer_callback_query(call.id, "У главного нельзя менять права")
        return
    new_val = svc.admins.toggle_perm(target_id, call.from_user.id, perm)
    if new_val is None:
        bot.answer_callback_query(call.id, "Не удалось")
        return
    bot.answer_callback_query(call.id, f"{PERMS[perm]}: {'вкл' if new_val else 'выкл'}")
    # Перерисовать
    info = svc.admins.get(target_id)
    kb = types.InlineKeyboardMarkup(row_width=2)
    for p in PERM_ORDER:
        mark = "✅" if info["permissions"].get(p) else "❌"
        kb.add(types.InlineKeyboardButton(f"{mark} {PERMS[p]}", callback_data=f"perm:tg:{target_id}:{p}"))
    kb.add(types.InlineKeyboardButton("◀️ Назад", callback_data="adm:perms"))
    u = svc.users.get(target_id)
    name = u.name if u else str(target_id)
    safe_edit(call.message.chat.id, call.message.message_id,
              f"🛡 Права для {name}:", markup=kb)


@bot.callback_query_handler(func=lambda c: c.data == "adm:audit")
def cb_audit(call):
    if not is_admin(call.from_user.id):
        return
    rows = svc.admins.audit_tail(20)
    if not rows:
        safe_edit(call.message.chat.id, call.message.message_id, "📜 Аудит пуст.", markup=kb_back())
        return
    lines = ["📜 *Последние действия:*\n"]
    for r in rows:
        dt = datetime.fromtimestamp(r["created_at"], timezone(timedelta(hours=cfg.tz_offset_hours)))
        lines.append(f"{dt.strftime('%d.%m %H:%M')} — {r['actor_id']} → {r['target_id']}: {r['action']}")
    safe_edit(call.message.chat.id, call.message.message_id, "\n".join(lines),
              markup=kb_back(), html_mode=False)


@bot.callback_query_handler(func=lambda c: c.data == "adm:stats")
def cb_stats(call):
    if not (is_supreme(call.from_user.id) or has_perm(call.from_user.id, "stats")):
        bot.answer_callback_query(call.id, "Нет прав")
        return
    s = svc.db.stats()
    uptime = time.time() - svc.started_at
    lines = [
        "📈 *Статистика Хоми*\n",
        f"Uptime: {int(uptime // 3600)}ч {int((uptime % 3600) // 60)}м",
        f"Пользователей: {s['users']}",
        f"Чатов: {s['chats']}",
        f"Сообщений: {s['messages']}",
        f"Заметок: {s['notes']}",
        f"Напоминаний: {s['reminders']}",
        f"Админов: {s['admins']}",
        f"Записей аудита: {s['audit']}",
    ]
    safe_edit(call.message.chat.id, call.message.message_id, "\n".join(lines),
              markup=kb_back(), html_mode=False)


@bot.callback_query_handler(func=lambda c: c.data == "adm:maint")
def cb_maint(call):
    if not is_supreme(call.from_user.id):
        bot.answer_callback_query(call.id, "Только главный")
        return
    kb = types.InlineKeyboardMarkup(row_width=1)
    kb.add(types.InlineKeyboardButton("🧹 Очистить старые данные", callback_data="maint:prune"))
    kb.add(types.InlineKeyboardButton("💾 Сделать бэкап", callback_data="maint:backup"))
    kb.add(types.InlineKeyboardButton("◀️ Назад", callback_data="adm:panel"))
    safe_edit(call.message.chat.id, call.message.message_id, "🧹 Обслуживание:", markup=kb)


@bot.callback_query_handler(func=lambda c: c.data == "maint:prune")
def cb_maint_prune(call):
    if not is_supreme(call.from_user.id):
        return
    res = svc.db.prune(cfg.retention_days)
    bot.answer_callback_query(call.id, "Готово")
    safe_edit(call.message.chat.id, call.message.message_id,
              f"🧹 Очищено:\n" + "\n".join(f"{k}: {v}" for k, v in res.items()),
              markup=kb_back("adm:maint"))


@bot.callback_query_handler(func=lambda c: c.data == "maint:backup")
def cb_maint_backup(call):
    if not is_supreme(call.from_user.id):
        return
    try:
        path = svc.db.backup(os.path.join(cfg.data_dir, "backups"), keep=5)
        bot.answer_callback_query(call.id, "Бэкап создан")
        safe_edit(call.message.chat.id, call.message.message_id,
                  f"💾 Бэкап: {os.path.basename(path)}", markup=kb_back("adm:maint"))
    except Exception as e:
        bot.answer_callback_query(call.id, f"Ошибка: {short_err(e)}")


@bot.message_handler(commands=["add_admin"])
def cmd_add_admin(message):
    if not is_supreme(message.from_user.id):
        safe_reply(message, "Только главный администратор.")
        return
    arg = re.sub(r"^/add_admin(?:@\w+)?\s*", "", message.text or "", flags=re.IGNORECASE).strip()
    if not arg.isdigit():
        safe_reply(message, "Использование: /add_admin <user_id>")
        return
    target = int(arg)
    if is_supreme(target):
        safe_reply(message, "Это уже главный.")
        return
    perms = {p: True for p in PERMS}
    if svc.admins.add(target, message.from_user.id, perms, note="Добавлен через /add_admin"):
        safe_reply(message, f"✅ {target} — администратор с полными правами.")
    else:
        safe_reply(message, "Не удалось.")


# ============================================================================
# ОТЧЁТЫ (только по запросу!)
# ============================================================================


def _report_period(period: str) -> str:
    now = time.time()
    if period == "today":
        dt = datetime.fromtimestamp(now, timezone(timedelta(hours=cfg.tz_offset_hours)))
        start = dt.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        label = f"за сегодня ({dt.strftime('%d.%m.%Y')})"
    elif period == "week":
        start = now - 7 * 86400
        label = "за последние 7 дней"
    else:
        start = 0
        label = "за всё время"
    return start, label


def _count_messages(since: float, chat_id: Optional[int] = None) -> dict:
    if chat_id is not None:
        row = svc.db.one(
            "SELECT COUNT(*) FROM messages WHERE created_at >= ? AND chat_id = ?",
            (since, chat_id),
        )
        total = row[0] if row else 0
        users = svc.db.scalar(
            "SELECT COUNT(DISTINCT user_id) FROM messages WHERE created_at >= ? AND chat_id = ?",
            (since, chat_id), default=0)
        return {"messages": total, "users": users or 0}
    row = svc.db.one("SELECT COUNT(*) FROM messages WHERE created_at >= ?", (since,))
    total = row[0] if row else 0
    users = svc.db.scalar(
        "SELECT COUNT(DISTINCT user_id) FROM messages WHERE created_at >= ?",
        (since,), default=0)
    chats = svc.db.scalar(
        "SELECT COUNT(DISTINCT chat_id) FROM messages WHERE created_at >= ?",
        (since,), default=0)
    return {"messages": total, "users": users or 0, "chats": chats or 0}


def build_report(period: str = "all", chat_id: Optional[int] = None) -> str:
    since, label = _report_period(period)
    now = time.time()
    lines = [f"📊 *Отчёт Хоми {label}*\n"]
    if chat_id is not None:
        c = _count_messages(since, chat_id)
        lines.append(f"Чат ID: `{chat_id}`")
        lines.append(f"Сообщений: {c['messages']}")
        lines.append(f"Активных пользователей: {c['users']}")
    else:
        c = _count_messages(since)
        lines.append(f"Всего сообщений: {c['messages']}")
        lines.append(f"Активных пользователей: {c['users']}")
        if period != "week" and period != "today":
            lines.append(f"Чатов участвовало: {c.get('chats', 0)}")
        # Динамика по дням (последние 7)
        rows = svc.db.query(
            "SELECT CAST(created_at / 86400 AS INTEGER) AS d, COUNT(*) AS c "
            "FROM messages WHERE created_at >= ? GROUP BY d ORDER BY d DESC LIMIT 7",
            (now - 8 * 86400,))
        if rows:
            lines.append("\n📈 *По дням:*")
            for r in sorted(rows, key=lambda x: x["d"], reverse=True):
                dt = datetime.fromtimestamp(r["d"] * 86400, timezone(timedelta(hours=cfg.tz_offset_hours)))
                lines.append(f"  {dt.strftime('%d.%m')}: {r['c']} сообщ.")
    # Топ чатов
    if chat_id is None:
        top = svc.db.query(
            "SELECT chat_id, COUNT(*) AS c FROM messages WHERE created_at >= ? "
            "GROUP BY chat_id ORDER BY c DESC LIMIT 5",
            (since,))
        if top:
            lines.append("\n🏆 *Топ чатов:*")
            for r in top:
                lines.append(f"  `{r['chat_id']}`: {r['c']}")
    # Всего по БД
    s = svc.db.stats()
    lines.append("\n📚 *Всего в базе:*")
    lines.append(f"  пользователей: {s['users']}")
    lines.append(f"  админов: {s['admins']}")
    lines.append(f"  сообщений: {s['messages']}")
    lines.append(f"  заметок: {s['notes']}")
    lines.append(f"  напоминаний: {s['reminders']}")
    lines.append(f"\n🕒 Сформировано: {fmt_ts(now)}")
    # Логируем запрос
    try:
        svc.db.execute(
            "INSERT INTO reports_log(kind, requested_by, chat_id, created_at) VALUES(?,?,?,?)",
            (period, str(chat_id or ""), chat_id, now))
    except Exception:
        pass
    return "\n".join(lines)


def _log_report(kind: str, user_id: int, chat_id: Optional[int] = None):
    try:
        svc.db.execute(
            "INSERT INTO reports_log(kind, requested_by, chat_id, created_at) VALUES(?,?,?,?)",
            (kind, str(user_id), chat_id or 0, time.time()))
    except Exception:
        pass


@bot.message_handler(commands=["report"])
def cmd_report(message):
    if not has_perm(message.from_user.id, "reports"):
        safe_reply(message, "🚫 Нет прав на отчёты.")
        return
    _log_report("general", message.from_user.id, message.chat.id)
    safe_reply(message, build_report("all"))


@bot.message_handler(commands=["report_today"])
def cmd_report_today(message):
    if not has_perm(message.from_user.id, "reports"):
        safe_reply(message, "🚫 Нет прав на отчёты.")
        return
    _log_report("today", message.from_user.id, message.chat.id)
    safe_reply(message, build_report("today"))


@bot.message_handler(commands=["report_week"])
def cmd_report_week(message):
    if not has_perm(message.from_user.id, "reports"):
        safe_reply(message, "🚫 Нет прав на отчёты.")
        return
    _log_report("week", message.from_user.id, message.chat.id)
    safe_reply(message, build_report("week"))


@bot.message_handler(commands=["report_chat"])
def cmd_report_chat(message):
    if not has_perm(message.from_user.id, "reports"):
        safe_reply(message, "🚫 Нет прав на отчёты.")
        return
    _log_report("chat", message.from_user.id, message.chat.id)
    safe_reply(message, build_report("all", chat_id=message.chat.id))


@bot.message_handler(commands=["report_stats"])
def cmd_report_stats(message):
    if not has_perm(message.from_user.id, "stats"):
        safe_reply(message, "🚫 Нет прав на статистику.")
        return
    s = svc.db.stats()
    uptime = time.time() - svc.started_at
    errors = svc.error_log.recent(5) if svc.error_log else []
    lines = [
        "📈 *Статистика бота*",
        f"Uptime: {int(uptime // 3600)}ч {int((uptime % 3600) // 60)}м",
        f"Пользователей: {s['users']}",
        f"Чатов: {s['chats']}",
        f"Сообщений: {s['messages']}",
        f"Заметок: {s['notes']}",
        f"Напоминаний: {s['reminders']}",
        f"Админов: {s['admins']}",
    ]
    if errors:
        lines.append(f"\n⚠️ Последние ошибки ({len(errors)}):")
        for e in errors[:3]:
            lines.append(f"  {e.get('where')}: {e.get('error', '')[:80]}")
    _log_report("stats", message.from_user.id)
    safe_reply(message, "\n".join(lines))


@bot.callback_query_handler(func=lambda c: c.data == "rpt:menu")
def cb_report_menu(call):
    if not has_perm(call.from_user.id, "reports"):
        bot.answer_callback_query(call.id, "Нет прав")
        return
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.add(types.InlineKeyboardButton("📊 Общий", callback_data="rpt:all"))
    kb.add(types.InlineKeyboardButton("📅 Сегодня", callback_data="rpt:today"))
    kb.add(types.InlineKeyboardButton("📅 Неделя", callback_data="rpt:week"))
    kb.add(types.InlineKeyboardButton("💬 Этот чат", callback_data="rpt:chat"))
    kb.add(types.InlineKeyboardButton("◀️ Назад", callback_data="adm:panel"))
    safe_edit(call.message.chat.id, call.message.message_id, "📊 Какой отчёт?", markup=kb)


@bot.callback_query_handler(func=lambda c: c.data.startswith("rpt:"))
def cb_report_generate(call):
    if not has_perm(call.from_user.id, "reports"):
        return
    kind = call.data.split(":", 1)[1]
    bot.answer_callback_query(call.id, "Формирую...")
    if kind == "all":
        text = build_report("all")
    elif kind == "today":
        text = build_report("today")
    elif kind == "week":
        text = build_report("week")
    elif kind == "chat":
        text = build_report("all", chat_id=call.message.chat.id)
    else:
        return
    try:
        bot.send_message(call.message.chat.id, text, reply_markup=kb_back("rpt:menu"))
    except Exception as e:
        log.warning("report send failed: %s", e)


# ============================================================================
# Фоновые задачи: напоминания (БЕЗ автоотчётов!)
# ============================================================================


def reminder_loop():
    """Раз в 30 секунд проверяет напоминания. Никаких автоотчётов, никакого автопина."""
    while True:
        try:
            now = time.time()
            rows = svc.db.query(
                "SELECT id, user_id, chat_id, text FROM reminders "
                "WHERE status='active' AND due_at <= ? LIMIT 20",
                (now,),
            )
            for r in rows:
                try:
                    bot.send_message(r["chat_id"], f"⏰ Напоминание: {r['text']}")
                except Exception as e:
                    log.warning("reminder send: %s", e)
                svc.db.execute("UPDATE reminders SET status='sent' WHERE id=?", (r["id"],))
        except Exception as e:
            log.warning("reminder_loop: %s", e)
        time.sleep(30)


def pruning_loop():
    """Раз в час чистит старые данные."""
    while True:
        time.sleep(3600)
        try:
            svc.db.prune(cfg.retention_days)
        except Exception as e:
            log.warning("prune: %s", e)


def backup_loop():
    """Раз в 6 часов делает бэкап."""
    while True:
        time.sleep(6 * 3600)
        try:
            svc.db.backup(os.path.join(cfg.data_dir, "backups"), keep=5)
        except Exception as e:
            log.warning("backup: %s", e)


# ============================================================================
# Обработка новых участников чата
# ============================================================================


@bot.message_handler(content_types=["new_chat_members"])
def on_new_members(message):
    for m in message.new_chat_members:
        if m.id == svc.bot_id:
            svc.users.touch(message.chat.id, message.chat.title or "", "")
            safe_send(message.chat.id, "Привет, я Хомя! Обращайся по имени, @username или реплаем 🙂")


# ============================================================================
# Flask webhook (опционально)
# ============================================================================

if cfg.use_webhook and cfg.public_url:
    try:
        from flask import Flask, request as flask_request

        app = Flask(__name__)

        @app.route("/webhook", methods=["POST"])
        def webhook():
            if cfg.webhook_secret:
                hdr = flask_request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
                if hdr != cfg.webhook_secret:
                    return "forbidden", 403
            data = flask_request.get_json(silent=True)
            if data:
                try:
                    update = types.Update.de_json(data)
                    bot.process_new_updates([update])
                except Exception as e:
                    log.exception("webhook processing: %s", e)
            return "ok", 200

        @app.route("/health", methods=["GET"])
        def health():
            return json.dumps({"ok": True, "uptime": int(time.time() - svc.started_at)}), 200, {
                "Content-Type": "application/json"
            }

        def run_webhook():
            bot.remove_webhook()
            bot.set_webhook(
                url=f"{cfg.public_url}/webhook",
                secret_token=cfg.webhook_secret or None,
                allowed_updates=["message", "callback_query", "edited_message"],
                drop_pending_updates=True,
            )
            app.run(host="0.0.0.0", port=cfg.port, threaded=True)

        _use_webhook = True
    except Exception as e:
        log.warning("webhook init failed: %s, fallback to polling", e)
        _use_webhook = False
else:
    _use_webhook = False


# ============================================================================
# Автотесты (базовые)
# ============================================================================


def run_selftest() -> bool:
    """Быстрые проверки инвариантов админ-системы и БД."""
    ok = True

    # 1. Главный админ всегда админ и не может быть снят
    if cfg.admin_id:
        sup = cfg.admin_id
        if not svc.admins.is_admin(sup):
            log.error("SELFTEST: supreme не админ")
            ok = False
        if not svc.admins.is_supreme(sup):
            log.error("SELFTEST: supreme не распознан")
            ok = False
        # Нельзя снять
        if svc.admins.remove(sup, "test"):
            log.error("SELFTEST: supreme можно снять!")
            ok = False

    # 2. Обычный админ не может повысить себя до supreme
    test_id = 999999999999
    svc.admins.add(test_id, "test", {p: False for p in PERMS}, "test")
    svc.admins.add(test_id, "test", {p: True for p in PERMS}, "test")  # пытаемся
    if svc.admins.is_supreme(test_id):
        log.error("SELFTEST: обычный админ стал supreme!")
        ok = False
    svc.admins.remove(test_id, "test")

    # 3. Права: админ без прав не имеет доступа
    if svc.admins.has(test_id, "admins"):
        log.error("SELFTEST: удалённый админ имеет права")
        ok = False

    # 4. БД целостность
    try:
        svc.db.scalar("SELECT 1")
    except Exception as e:
        log.error("SELFTEST: БД не работает: %s", e)
        ok = False

    # 5. AI клиенты
    if not ai_available():
        log.warning("SELFTEST: AI недоступен (нет ключей)")

    log.info("SELFTEST: %s", "OK" if ok else "FAILED")
    return ok


# ============================================================================
# Запуск
# ============================================================================


def init_services():
    svc.db = open_database(cfg.db_file)
    svc.users = UserRepo(svc.db)
    svc.admins = AdminSystem(svc.db)
    svc.memory = Memory(svc.db)
    svc.limiter = RateLimiter(cfg.rate_limit_per_min, 60.0)
    svc.locks = KeyedLocks()
    svc.executor = ThreadPoolExecutor(max_workers=cfg.workers, thread_name_prefix="hamster")
    svc.error_log = ErrorLog(svc.db)
    try:
        me = bot.get_me()
        svc.username = (me.username or "").lower()
        svc.bot_id = me.id
        log.info("Бот запущен как @%s (id=%s)", svc.username, svc.bot_id)
    except Exception as e:
        log.warning("get_me failed: %s", e)
    _build_mention_patterns()


def main():
    if not cfg.bot_token:
        print("❌ BOT_TOKEN не задан. Установи переменную окружения.")
        sys.exit(1)
    if not cfg.admin_id:
        print("⚠️ ADMIN_ID не задан — админ-функции будут недоступны.")
    if not cfg.groq_api_key and not cfg.gemini_api_key:
        print("⚠️ Нет GROQ_API_KEY и GEMINI_API_KEY — ИИ не будет работать.")

    init_services()

    ok = run_selftest()
    if not ok:
        log.warning("Selftest не прошёл — продолжаем, но проверь логи")

    # Фоновые потоки
    threading.Thread(target=reminder_loop, daemon=True, name="reminders").start()
    threading.Thread(target=pruning_loop, daemon=True, name="pruning").start()
    threading.Thread(target=backup_loop, daemon=True, name="backup").start()

    if _use_webhook:
        run_webhook()
    else:
        # Polling
        while True:
            try:
                bot.remove_webhook()
            except Exception:
                pass
            log.info("Начинаю polling…")
            try:
                bot.infinity_polling(timeout=30, long_polling_timeout=25,
                                     allowed_updates=["message", "callback_query", "edited_message"])
            except KeyboardInterrupt:
                log.info("Остановлено")
                break
            except Exception as e:
                log.exception("polling crashed: %s, перезапуск через 5с", e)
                time.sleep(5)


if __name__ == "__main__":
    main()
