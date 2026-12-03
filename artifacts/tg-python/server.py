import os, re, glob, shutil, sqlite3, asyncio, json, io, zipfile, tempfile, secrets
import base64, hashlib, hmac, time
from functools import lru_cache
from uuid import uuid4
from pathlib import Path
from typing import Optional, List, Literal, Union
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

from fastapi import FastAPI, HTTPException, UploadFile, File, Request, Response
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from starlette.background import BackgroundTask
from pydantic import BaseModel, Field
import uvicorn
import phonenumbers

from telethon import TelegramClient
from telethon.sessions import SQLiteSession
from telethon.sessions.sqlite import CURRENT_VERSION
from telethon.errors import (
    PhoneCodeInvalidError, PhoneCodeExpiredError,
    SessionPasswordNeededError, PasswordHashInvalidError, FloodWaitError,
    PeerFloodError, UserPrivacyRestrictedError, InputUserDeactivatedError,
    ChatWriteForbiddenError, UserIsBlockedError, UsernameInvalidError,
    UsernameNotOccupiedError,
    AuthKeyNotFound, AuthKeyUnregisteredError,
    FrozenMethodInvalidError,
)
from telethon.tl.functions.account import (
    GetPasswordRequest, GetAuthorizationsRequest,
    ResetAuthorizationRequest, SendVerifyEmailCodeRequest, VerifyEmailRequest,
)
from telethon.tl.functions.auth import ResetAuthorizationsRequest
from telethon.tl.functions.channels import JoinChannelRequest
from telethon.tl.functions.messages import (
    StartBotRequest, ImportChatInviteRequest, CheckChatInviteRequest,
)
from telethon.tl.types import (
    EmailVerifyPurposeLoginChange, EmailVerifyPurposeLoginSetup,
    EmailVerificationCode,
)

BLANK_SMS_CHAR = "\u2800"  # Braille Pattern Blank (renders completely empty in Telegram)


class FastMemorySession(SQLiteSession):
    """Loads a .session SQLite database into RAM (:memory:) so 150-300+ concurrent
    Telegram clients never block the event loop on SQLite disk fsync/locks."""

    def __init__(self, session_path: str):
        super().__init__(session_path)

    def _cursor(self):
        if self._conn is None:
            mem = sqlite3.connect(":memory:", check_same_thread=False)
            mem.execute("PRAGMA synchronous=OFF")
            mem.execute("PRAGMA journal_mode=MEMORY")
            disk_path = Path(self.filename)
            if disk_path.exists() and disk_path.stat().st_size > 0:
                try:
                    disk_conn = sqlite3.connect(str(disk_path), timeout=5)
                    disk_conn.backup(mem)
                    disk_conn.close()
                except Exception:
                    pass
            self._conn = mem
            c = self._conn.cursor()
            c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='sessions'")
            if not c.fetchone():
                self._create_table(
                    c,
                    """version (version integer primary key)""",
                    """sessions (
                        dc_id integer primary key,
                        server_address text,
                        port integer,
                        auth_key blob,
                        takeout_id integer
                    )""",
                    """entities (
                        id integer primary key,
                        hash integer not null,
                        username text,
                        phone integer,
                        name text,
                        date integer
                    )""",
                    """sent_files (
                        md5_digest blob,
                        file_size integer,
                        type integer,
                        id integer,
                        hash integer,
                        primary key(md5_digest, file_size, type)
                    )""",
                    """update_state (
                        id integer primary key,
                        pts integer,
                        qts integer,
                        date integer,
                        seq integer
                    )""",
                )
                c.execute("insert into version values (?)", (CURRENT_VERSION,))
                self._conn.commit()
            c.close()
        return self._conn.cursor()

    def save(self):
        if self._conn is not None:
            self._conn.commit()


def load_local_environment(env_path=None, environ=None):
    env_path = Path(env_path) if env_path else Path(__file__).parent / ".env"
    if not env_path.exists():
        return
    environ = os.environ if environ is None else environ
    for line in env_path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key not in {"ADMIN_PASSWORD", "SESSION_SECRET"} or key in environ:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        environ[key] = value


load_local_environment()

API_ID   = 32140582
API_HASH = "e9597b6e5e64a9d093071e20d0545f3f"
DEFAULT_2FA_PASSWORD = "4735908767"
ADMIN_USERNAME       = "sopnox"

BASE_DIR     = Path(__file__).parent
SESSIONS_DIR = BASE_DIR / "sessions"
SESSIONS_DIR.mkdir(exist_ok=True)
STATIC_DIR         = BASE_DIR / "static"
DB_PATH            = str(BASE_DIR / "accounts.db")
USERS_PATH         = BASE_DIR / "users.json"
FAILED_LOGOUT_PATH = BASE_DIR / "failed_logouts.json"
CONFIG_PATH        = BASE_DIR / "config.json"
STORE_DB_PATH      = BASE_DIR / "store.sqlite"


# ── Helpers: Message & Target parsing ─────────────────────────────────────────
def prepare_message_text(message: Optional[str], blank: bool = False) -> str:
    if blank or message is None or not str(message).strip():
        return BLANK_SMS_CHAR
    return str(message)


def normalize_target_peer(target: str) -> Union[str, int]:
    raw = str(target or "").strip()
    if not raw:
        raise HTTPException(400, "Target username or link is required")
    if re.fullmatch(r"-?\d+", raw):
        return int(raw)
    m = re.match(r"(?:https?://)?(?:t\.me|telegram\.me)/([^?/\s]+)", raw, re.IGNORECASE)
    if m:
        slug = m.group(1)
        if slug.startswith("+"):
            return raw
        return "@" + slug.lstrip("@")
    if not raw.startswith("@"):
        return "@" + raw
    return raw


# ── Config JSON ───────────────────────────────────────────────────────────────
def load_config() -> dict:
    if CONFIG_PATH.exists():
        try:
            return json.loads(CONFIG_PATH.read_text())
        except Exception:
            pass
    return {"auto_2fa_password": DEFAULT_2FA_PASSWORD}


def save_config(data: dict):
    CONFIG_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2))


def get_auto_2fa_password() -> str:
    return load_config().get("auto_2fa_password", DEFAULT_2FA_PASSWORD) or DEFAULT_2FA_PASSWORD


# ── Failed Logout JSON ────────────────────────────────────────────────────────
def load_failed_logouts() -> list:
    if FAILED_LOGOUT_PATH.exists():
        try:
            return json.loads(FAILED_LOGOUT_PATH.read_text())
        except Exception:
            pass
    return []


def save_failed_logouts(data: list):
    FAILED_LOGOUT_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2))


def record_failed_logout(phone: str, error: str):
    data = load_failed_logouts()
    for item in data:
        if item["phone"] == phone and not item.get("resolved"):
            item["error"] = error
            item["timestamp"] = datetime.now(timezone.utc).isoformat()
            save_failed_logouts(data)
            return
    data.append({
        "phone": phone,
        "error": error,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "resolved": False,
    })
    save_failed_logouts(data)


def resolve_failed_logout(phone: str):
    data = load_failed_logouts()
    data = [d for d in data if not (d["phone"] == phone and not d.get("resolved"))]
    save_failed_logouts(data)


# ── Users JSON ────────────────────────────────────────────────────────────────
def load_users() -> dict:
    if USERS_PATH.exists():
        try:
            return json.loads(USERS_PATH.read_text())
        except Exception:
            pass
    return {}


def save_users(data: dict):
    USERS_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2))


def user_ensure(username: str) -> bool:
    username = str(username or "").strip()
    if not username or username.lower() == ADMIN_USERNAME.lower():
        return False
    data = load_users()
    if username in data:
        return False
    data[username] = {"sold_numbers": [], "assigned_numbers": [], "total_logins": 0}
    save_users(data)
    return True


def user_record_sale(username: str, phone: str):
    data = load_users()
    if username not in data:
        data[username] = {"sold_numbers": [], "assigned_numbers": [], "total_logins": 0}
    u = data[username]
    u.setdefault("sold_numbers", [])
    u.setdefault("assigned_numbers", [])
    if phone not in u["sold_numbers"]:
        u["sold_numbers"].append(phone)
    u["total_logins"] = u.get("total_logins", 0) + 1
    save_users(data)


def user_get_stats(username: str) -> dict:
    data = load_users()
    u = data.get(username, {"sold_numbers": [], "total_logins": 0})
    return {
        "username": username,
        "sold_numbers": u.get("sold_numbers", []),
        "assigned_numbers": u.get("assigned_numbers", []),
        "total_logins": u.get("total_logins", 0),
    }


def user_assign_numbers(username: str, phones: List[str]) -> list:
    data = load_users()
    if username not in data:
        raise HTTPException(404, "User not found")

    clean_phones = list(dict.fromkeys(str(phone).strip() for phone in phones if str(phone).strip()))
    account_phones = {account["phone"] for account in db_all()}
    missing = [phone for phone in clean_phones if phone not in account_phones]
    if missing:
        raise HTTPException(404, f"Account not found: {missing[0]}")

    for other_username, user_data in data.items():
        if other_username == username:
            continue
        owned = set(user_data.get("assigned_numbers", []))
        conflict = next((phone for phone in clean_phones if phone in owned), None)
        if conflict:
            raise HTTPException(409, f"{conflict} is already assigned to {other_username}")

    user_data = data[username]
    assigned = user_data.setdefault("assigned_numbers", [])
    added = [phone for phone in clean_phones if phone not in assigned]
    assigned.extend(added)
    save_users(data)
    return added


def user_unassign_number(username: str, phone: str) -> bool:
    data = load_users()
    if username not in data:
        raise HTTPException(404, "User not found")
    assigned = data[username].setdefault("assigned_numbers", [])
    if phone not in assigned:
        return False
    assigned.remove(phone)
    save_users(data)
    return True


# ── Bot link parser ───────────────────────────────────────────────────────────
def parse_bot_link(link: str):
    link = link.strip()
    if link.startswith('@'):
        return link, ''
    m = re.match(r'(?:https?://)?t\.me/([^?/\s]+)(?:\?start=([^\s]+))?', link)
    if m:
        return '@' + m.group(1), m.group(2) or ''
    return link, ''


# ── Database (WAL mode + timeout for concurrent safety) ───────────────────────
@contextmanager
def accounts_connection():
    conn = sqlite3.connect(DB_PATH, timeout=20)
    conn.execute("PRAGMA journal_mode=WAL")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db():
    with accounts_connection() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS accounts (
            phone TEXT PRIMARY KEY,
            first_name TEXT DEFAULT '',
            last_name TEXT,
            username TEXT,
            user_id TEXT,
            has_2fa INTEGER DEFAULT 0,
            logged_in_at TEXT DEFAULT NULL
        )""")
        try:
            c.execute("ALTER TABLE accounts ADD COLUMN logged_in_at TEXT DEFAULT NULL")
        except Exception:
            pass


@lru_cache(maxsize=10000)
def phone_country_code(phone: str) -> Optional[str]:
    digits = re.sub(r"\D", "", str(phone or ""))
    if digits.startswith("00"):
        digits = digits[2:]
    if not digits:
        return None
    try:
        parsed = phonenumbers.parse(f"+{digits}", None)
        region = phonenumbers.region_code_for_number(parsed)
    except phonenumbers.NumberParseException:
        return None
    return region if region and region not in {"ZZ", "001"} else None


def db_all():
    with accounts_connection() as c:
        rows = c.execute(
            "SELECT phone,first_name,last_name,username,user_id,has_2fa,logged_in_at FROM accounts"
        ).fetchall()
    return [
        {"phone": r[0], "firstName": r[1], "lastName": r[2],
         "username": r[3], "id": r[4], "has2fa": bool(r[5]),
         "loggedInAt": r[6], "countryCode": phone_country_code(r[0])}
        for r in rows
    ]


def db_save(phone, user, has_2fa=False):
    now = datetime.now(timezone.utc).isoformat()
    with accounts_connection() as c:
        c.execute(
            "INSERT OR REPLACE INTO accounts VALUES (?,?,?,?,?,?,?)",
            (phone, user.first_name or "", user.last_name,
             user.username, str(user.id), int(has_2fa), now)
        )


def db_save_many(records):
    if not records:
        return
    now = datetime.now(timezone.utc).isoformat()
    rows = [
        (
            phone,
            user.first_name or "",
            user.last_name,
            user.username,
            str(user.id),
            int(has_2fa),
            now,
        )
        for phone, user, has_2fa in records
    ]
    with accounts_connection() as c:
        c.executemany(
            "INSERT OR REPLACE INTO accounts VALUES (?,?,?,?,?,?,?)",
            rows,
        )


def db_save_placeholders(phones):
    if not phones:
        return
    now = datetime.now(timezone.utc).isoformat()
    rows = [(phone, "", None, None, "", 0, now) for phone in phones]
    with accounts_connection() as c:
        c.executemany(
            """INSERT OR IGNORE INTO accounts
               (phone, first_name, last_name, username, user_id, has_2fa, logged_in_at)
               VALUES (?,?,?,?,?,?,?)""",
            rows,
        )


def db_delete(phone):
    with accounts_connection() as c:
        c.execute("DELETE FROM accounts WHERE phone=?", (phone,))


def db_set_2fa(phone, val):
    with accounts_connection() as c:
        c.execute("UPDATE accounts SET has_2fa=? WHERE phone=?", (int(val), phone))


@contextmanager
def store_connection():
    connection = sqlite3.connect(STORE_DB_PATH, timeout=20)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA foreign_keys=ON")
    try:
        yield connection
    finally:
        connection.close()


def init_store_db():
    with store_connection() as c:
        c.executescript("""
            CREATE TABLE IF NOT EXISTS customers (
                email TEXT PRIMARY KEY,
                password_salt TEXT NOT NULL,
                password_hash TEXT NOT NULL,
                balance_credits REAL NOT NULL DEFAULT 0 CHECK(balance_credits >= 0),
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS store_products (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                category TEXT NOT NULL DEFAULT '',
                description TEXT NOT NULL DEFAULT '',
                price_credits REAL NOT NULL CHECK(price_credits >= 0),
                stock INTEGER NOT NULL CHECK(stock >= 0),
                per_user_limit INTEGER NOT NULL CHECK(per_user_limit > 0),
                active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS store_purchases (
                id TEXT PRIMARY KEY,
                customer_email TEXT NOT NULL REFERENCES customers(email),
                product_id INTEGER REFERENCES store_products(id),
                product_name TEXT NOT NULL,
                quantity INTEGER NOT NULL CHECK(quantity > 0),
                unit_price_credits REAL NOT NULL CHECK(unit_price_credits >= 0),
                total_credits REAL NOT NULL CHECK(total_credits >= 0),
                purchased_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS store_wallet_ledger (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                customer_email TEXT NOT NULL REFERENCES customers(email),
                purchase_id TEXT UNIQUE REFERENCES store_purchases(id),
                amount_credits REAL NOT NULL,
                balance_after_credits REAL NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_store_products_active
                ON store_products(active, stock);
            CREATE INDEX IF NOT EXISTS idx_store_purchases_customer
                ON store_purchases(customer_email, purchased_at);
        """)


# ── Session helpers ───────────────────────────────────────────────────────────
def phone_safe(phone: str) -> str:
    return re.sub(r"[^a-zA-Z0-9]", "_", phone)


def session_name(phone: str) -> str:
    return str(SESSIONS_DIR / phone_safe(phone))


def make_client(sess: str, fast_memory: bool = False) -> TelegramClient:
    if fast_memory:
        return TelegramClient(
            FastMemorySession(sess),
            API_ID,
            API_HASH,
            connection_retries=1,
            retry_delay=0,
            timeout=10,
            auto_reconnect=False,
        )
    return TelegramClient(sess, API_ID, API_HASH)


# ── Pending login sessions & background jobs ──────────────────────────────────
_pending: dict = {}
_upload_jobs: dict = {}
_group_dm_jobs: dict = {}
_user_blast_jobs: dict = {}
_group_chat_blast_jobs: dict = {}


# ── App ───────────────────────────────────────────────────────────────────────
@asynccontextmanager
async def lifespan(app):
    init_db()
    init_store_db()
    yield
    for d in list(_pending.values()):
        try:
            await d["client"].disconnect()
        except Exception:
            pass


app = FastAPI(lifespan=lifespan)
SESSION_COOKIE = "tg_manager_session"
SESSION_MAX_AGE = 12 * 60 * 60


def create_session_token(username: str, role: str) -> str:
    secret = os.getenv("SESSION_SECRET")
    if not secret:
        raise HTTPException(503, "Server session secret is not configured")
    payload = json.dumps(
        {"username": username, "role": role, "expires": int(time.time()) + SESSION_MAX_AGE},
        separators=(",", ":"),
    ).encode()
    encoded = base64.urlsafe_b64encode(payload).decode().rstrip("=")
    signature = hmac.new(secret.encode(), encoded.encode(), hashlib.sha256).hexdigest()
    return f"{encoded}.{signature}"


def read_session_token(token: Optional[str]) -> Optional[dict]:
    if not token:
        return None
    secret = os.getenv("SESSION_SECRET")
    if not secret:
        return None
    try:
        encoded, signature = token.rsplit(".", 1)
        expected = hmac.new(secret.encode(), encoded.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(signature, expected):
            return None
        payload_bytes = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
        payload = json.loads(payload_bytes)
        if payload.get("expires", 0) < int(time.time()):
            return None
        if payload.get("role") not in ("admin", "user") or not payload.get("username"):
            return None
        return payload
    except (ValueError, TypeError, json.JSONDecodeError):
        return None


@app.middleware("http")
async def enforce_api_session(request: Request, call_next):
    path = request.url.path
    public_paths = {
        "/api/healthz", "/api/auth/login", "/api/auth/register",
        "/api/auth/session", "/api/auth/logout",
    }
    if not path.startswith("/api/") or path in public_paths:
        return await call_next(request)

    session = read_session_token(request.cookies.get(SESSION_COOKIE))
    if not session:
        return JSONResponse(status_code=401, content={"detail": "Please log in"})

    admin_only = (
        path.startswith("/api/admin/") or
        path.startswith("/api/store/admin/") or
        path == "/api/telegram/accounts" or
        path in {"/api/telegram/start-bot-all", "/api/telegram/join-all"}
    )
    if admin_only and session["role"] != "admin":
        return JSONResponse(status_code=403, content={"detail": "Admin access required"})

    if session["role"] != "admin" and not path.startswith("/api/store/"):
        return JSONResponse(status_code=403, content={"detail": "Customer accounts can only access the store"})

    if path.startswith("/api/telegram/accounts/") and session["role"] != "admin":
        from urllib.parse import unquote
        phone = unquote(path[len("/api/telegram/accounts/"):].split("/", 1)[0])
        assigned = user_get_stats(session["username"])["assigned_numbers"]
        if phone not in assigned:
            return JSONResponse(status_code=403, content={"detail": "This account is not assigned to your user"})

    if path.startswith("/api/user/") and path != "/api/user/record-sale":
        username = path[len("/api/user/"):].split("/", 1)[0]
        if session["role"] != "admin" and username != session["username"]:
            return JSONResponse(status_code=403, content={"detail": "Cannot access another user's data"})

    return await call_next(request)


# ── Request models ────────────────────────────────────────────────────────────
class SendCodeBody(BaseModel):
    phone: str

class SignInBody(BaseModel):
    phone: str
    code: str
    sessionId: str
    password: Optional[str] = None

class Disable2faBody(BaseModel):
    password: str

class Enable2faBody(BaseModel):
    current_password: Optional[str] = None

class SendMsgBody(BaseModel):
    username: str
    message: Optional[str] = ""
    blank: bool = False

class GroupDmStartBody(BaseModel):
    group_username: str
    phones: List[str]
    message: Optional[str] = ""
    blank: bool = False
    delay_seconds: float = Field(default=0.0, ge=0.0, le=120.0)
    concurrency: int = Field(default=150, ge=1, le=400)
    max_users: Optional[int] = Field(default=None, ge=1, le=5000)

class DmUserAllAccountsBody(BaseModel):
    target_username: str
    message: Optional[str] = ""
    blank: bool = False
    phones: Optional[List[str]] = None
    delay_seconds: float = Field(default=0.0, ge=0.0, le=60.0)
    concurrency: int = Field(default=150, ge=1, le=400)

class GroupChatBlastBody(BaseModel):
    group_username: str
    message: Optional[str] = ""
    blank: bool = False
    phones: Optional[List[str]] = None
    delay_seconds: float = Field(default=0.0, ge=0.0, le=60.0)
    concurrency: int = Field(default=150, ge=1, le=400)

class JoinBody(BaseModel):
    channel: str

class JoinAllBody(BaseModel):
    channel: str

class TermSessBody(BaseModel):
    hash: str

class EmailBody(BaseModel):
    email: str

class VerifyEmailBody(BaseModel):
    email: str
    code: str

class RecordSaleBody(BaseModel):
    username: str
    phone: str
    had2fa: bool = False
    old_password: Optional[str] = None

class AssignNumbersBody(BaseModel):
    phones: List[str]

class AuthLoginBody(BaseModel):
    username: str
    password: Optional[str] = None

class RegisterBody(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=10, max_length=256)

STORE_CREDIT_QUANTUM = Decimal("0.01")


def normalize_credit_amount(value) -> Decimal:
    try:
        amount = Decimal(str(value))
        if not amount.is_finite() or amount < 0:
            raise InvalidOperation
        normalized = amount.quantize(STORE_CREDIT_QUANTUM)
    except (InvalidOperation, TypeError, ValueError):
        raise HTTPException(422, "Enter a valid non-negative credit amount")
    if normalized != amount:
        raise HTTPException(422, "Credit amounts support up to 2 decimal places")
    return normalized


def credit_amount_json(value) -> float:
    return float(normalize_credit_amount(value))


def credit_amount_sql(value) -> str:
    return format(normalize_credit_amount(value), "f")


class StoreProductBody(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    category: str = Field(default="", max_length=60)
    description: str = Field(default="", max_length=1000)
    price_credits: Decimal = Field(gt=Decimal("0"), le=Decimal("1000000000"))
    stock: int = Field(ge=0, le=1000000)
    per_user_limit: int = Field(ge=1, le=1000000)


class CreateUserBody(BaseModel):
    username: str


class StartBotBody(BaseModel):
    bot_link: str


class StartBotAllBody(BaseModel):
    bot_link: str


class BulkPhonesBody(BaseModel):
    phones: List[str]


class BulkDisable2faBody(BaseModel):
    phones: List[str]
    password: Optional[str] = None


PASSWORD_HASH_ITERATIONS = 310_000


def normalize_customer_email(email: str) -> str:
    value = str(email or "").strip().lower()
    if len(value) > 254 or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", value):
        raise HTTPException(400, "Enter a valid email address")
    return value


def password_digest(password: str, salt_hex: Optional[str] = None):
    salt = bytes.fromhex(salt_hex) if salt_hex else secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, PASSWORD_HASH_ITERATIONS
    )
    return salt.hex(), digest.hex()


def verify_customer_password(password: str, salt_hex: str, expected_hex: str) -> bool:
    try:
        _, actual_hex = password_digest(password, salt_hex)
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(actual_hex, expected_hex)


def set_auth_cookie(response: Response, username: str, role: str):
    response.set_cookie(
        key=SESSION_COOKIE,
        value=create_session_token(username, role),
        max_age=SESSION_MAX_AGE,
        httponly=True,
        secure=True,
        samesite="lax",
        path="/",
    )


# ── Auth ──────────────────────────────────────────────────────────────────────
@app.post("/api/auth/login")
async def auth_login(body: AuthLoginBody, response: Response):
    u = body.username.strip()
    if not u:
        raise HTTPException(400, "Email or admin username required")
    if u.lower() == ADMIN_USERNAME.lower():
        expected_password = os.getenv("ADMIN_PASSWORD")
        if not expected_password:
            raise HTTPException(503, "Admin password is not configured")
        if not body.password or not hmac.compare_digest(body.password, expected_password):
            raise HTTPException(401, "Invalid username or password")
        set_auth_cookie(response, u, "admin")
        return {"username": u, "role": "admin"}

    email = normalize_customer_email(u)
    if not body.password:
        raise HTTPException(401, "Invalid email or password")
    with store_connection() as c:
        customer = c.execute(
            "SELECT password_salt,password_hash FROM customers WHERE email=?",
            (email,),
        ).fetchone()
    if not customer or not verify_customer_password(
        body.password, customer["password_salt"], customer["password_hash"]
    ):
        raise HTTPException(401, "Invalid email or password")

    set_auth_cookie(response, email, "user")
    return {"username": email, "email": email, "role": "user"}


@app.post("/api/auth/register")
async def auth_register(body: RegisterBody, response: Response):
    email = normalize_customer_email(body.email)
    if len(body.password) < 10:
        raise HTTPException(400, "Password must be at least 10 characters")
    salt, digest = password_digest(body.password)
    now = datetime.now(timezone.utc).isoformat()
    try:
        with store_connection() as c:
            c.execute(
                "INSERT INTO customers(email,password_salt,password_hash,created_at) VALUES(?,?,?,?)",
                (email, salt, digest, now),
            )
    except sqlite3.IntegrityError:
        raise HTTPException(409, "An account with this email already exists")

    set_auth_cookie(response, email, "user")
    return {"username": email, "email": email, "role": "user"}


@app.get("/api/auth/session")
async def auth_session(request: Request):
    session = read_session_token(request.cookies.get(SESSION_COOKIE))
    if not session:
        raise HTTPException(401, "Please log in")
    return {"username": session["username"], "role": session["role"]}


@app.post("/api/auth/logout")
async def auth_logout(response: Response):
    response.delete_cookie(SESSION_COOKIE, path="/", httponly=True, secure=True, samesite="lax")
    return {"success": True}


# ── Safe product store ────────────────────────────────────────────────────────
class StorePurchaseBody(BaseModel):
    product_id: int = Field(gt=0)


class BalanceAdjustmentBody(BaseModel):
    amount_credits: Decimal
    action: Literal["add", "subtract"]


def serialize_store_product(row):
    return {
        "id": row["id"],
        "name": row["name"],
        "category": row["category"],
        "description": row["description"],
        "price_credits": credit_amount_json(row["price_credits"]),
        "stock": row["stock"],
        "per_user_limit": row["per_user_limit"],
        "active": bool(row["active"]),
        "sold_count": row["sold_count"] if "sold_count" in row.keys() else 0,
    }


@app.get("/api/store/me")
async def store_me(request: Request):
    session = read_session_token(request.cookies.get(SESSION_COOKIE))
    email = normalize_customer_email(session["username"])
    with store_connection() as c:
        customer = c.execute(
            "SELECT email,balance_credits,created_at FROM customers WHERE email=?",
            (email,),
        ).fetchone()
    if not customer:
        raise HTTPException(404, "Customer account not found")
    return {
        "email": customer["email"],
        "balance_credits": credit_amount_json(customer["balance_credits"]),
        "created_at": customer["created_at"],
    }


@app.get("/api/store/products")
async def store_products():
    with store_connection() as c:
        rows = c.execute(
            """SELECT p.*, COALESCE(SUM(o.quantity),0) AS sold_count
               FROM store_products p
               LEFT JOIN store_purchases o ON o.product_id=p.id
               WHERE p.active=1 AND p.stock>0
               GROUP BY p.id ORDER BY p.created_at DESC, p.id DESC"""
        ).fetchall()
    return [serialize_store_product(row) for row in rows]


@app.get("/api/store/purchases")
async def store_customer_purchases(request: Request):
    session = read_session_token(request.cookies.get(SESSION_COOKIE))
    email = normalize_customer_email(session["username"])
    with store_connection() as c:
        rows = c.execute(
            """SELECT id,product_name,quantity,unit_price_credits,total_credits,purchased_at
               FROM store_purchases WHERE customer_email=?
               ORDER BY purchased_at DESC""",
            (email,),
        ).fetchall()
    return [
        {
            **dict(row),
            "unit_price_credits": credit_amount_json(row["unit_price_credits"]),
            "total_credits": credit_amount_json(row["total_credits"]),
        }
        for row in rows
    ]


@app.post("/api/store/purchases")
async def store_purchase(body: StorePurchaseBody, request: Request):
    session = read_session_token(request.cookies.get(SESSION_COOKIE))
    email = normalize_customer_email(session["username"])
    now = datetime.now(timezone.utc).isoformat()
    receipt_id = uuid4().hex
    with store_connection() as c:
        c.execute("BEGIN IMMEDIATE")
        product = c.execute(
            "SELECT * FROM store_products WHERE id=? AND active=1",
            (body.product_id,),
        ).fetchone()
        if not product or product["stock"] < 1:
            raise HTTPException(404, "This product is no longer available")
        customer = c.execute(
            "SELECT balance_credits FROM customers WHERE email=?",
            (email,),
        ).fetchone()
        if not customer:
            raise HTTPException(404, "Customer account not found")
        bought = c.execute(
            "SELECT COALESCE(SUM(quantity),0) FROM store_purchases WHERE customer_email=? AND product_id=?",
            (email, body.product_id),
        ).fetchone()[0]
        if bought >= product["per_user_limit"]:
            raise HTTPException(409, "You have reached this product's purchase limit")
        total = normalize_credit_amount(product["price_credits"])
        balance = normalize_credit_amount(customer["balance_credits"])
        if balance < total:
            raise HTTPException(402, "Not enough credits. Contact @SHOPNO_XDN on Telegram to add balance.")
        changed = c.execute(
            "UPDATE store_products SET stock=stock-1,updated_at=? WHERE id=? AND stock>0",
            (now, body.product_id),
        ).rowcount
        if changed != 1:
            raise HTTPException(409, "This product just sold out")
        new_balance = (balance - total).quantize(STORE_CREDIT_QUANTUM)
        c.execute(
            "UPDATE customers SET balance_credits=? WHERE email=?",
            (credit_amount_sql(new_balance), email),
        )
        c.execute(
            """INSERT INTO store_purchases
               (id,customer_email,product_id,product_name,quantity,unit_price_credits,total_credits,purchased_at)
               VALUES(?,?,?,?,1,?,?,?)""",
            (
                receipt_id, email, body.product_id, product["name"],
                credit_amount_sql(total), credit_amount_sql(total), now,
            ),
        )
        if total:
            c.execute(
                """INSERT INTO store_wallet_ledger
                   (customer_email,purchase_id,amount_credits,balance_after_credits,created_at)
                   VALUES(?,?,?,?,?)""",
                (
                    email, receipt_id, format(-total, "f"),
                    credit_amount_sql(new_balance), now,
                ),
            )
        c.commit()
        return {
            "receipt_id": receipt_id,
            "product_name": product["name"],
            "quantity": 1,
            "unit_price_credits": credit_amount_json(total),
            "total_credits": credit_amount_json(total),
            "balance_credits": credit_amount_json(new_balance),
            "purchased_at": now,
        }


@app.get("/api/store/admin/products")
async def store_admin_products():
    with store_connection() as c:
        rows = c.execute(
            """SELECT p.*, COALESCE(SUM(o.quantity),0) AS sold_count
               FROM store_products p
               LEFT JOIN store_purchases o ON o.product_id=p.id
               GROUP BY p.id ORDER BY p.created_at DESC, p.id DESC"""
        ).fetchall()
    return [serialize_store_product(row) for row in rows]


@app.get("/api/store/admin/customers")
async def store_admin_customers():
    with store_connection() as c:
        rows = c.execute(
            "SELECT email, balance_credits, created_at FROM customers ORDER BY email"
        ).fetchall()
    return [
        {
            "email": row["email"],
            "balance_credits": credit_amount_json(row["balance_credits"]),
            "created_at": row["created_at"],
        }
        for row in rows
    ]


@app.post("/api/store/admin/customers/{email}/balance")
async def store_admin_adjust_customer_balance(email: str, body: BalanceAdjustmentBody):
    email = normalize_customer_email(email)
    amount = normalize_credit_amount(body.amount_credits)
    if amount <= 0:
        raise HTTPException(422, "Adjustment amount must be greater than zero")
    delta = amount if body.action == "add" else -amount
    now = datetime.now(timezone.utc).isoformat()
    with store_connection() as c:
        c.execute("BEGIN IMMEDIATE")
        customer = c.execute(
            "SELECT balance_credits FROM customers WHERE email=?", (email,)
        ).fetchone()
        if not customer:
            c.rollback()
            raise HTTPException(404, "Customer not found")
        current_balance = normalize_credit_amount(customer["balance_credits"])
        new_balance = (current_balance + delta).quantize(STORE_CREDIT_QUANTUM)
        if new_balance < 0:
            c.rollback()
            raise HTTPException(409, "Balance cannot be reduced below zero")
        c.execute(
            "UPDATE customers SET balance_credits=? WHERE email=?",
            (credit_amount_sql(new_balance), email),
        )
        c.execute(
            """INSERT INTO store_wallet_ledger
               (customer_email, purchase_id, amount_credits, balance_after_credits, created_at)
               VALUES (?, NULL, ?, ?, ?)""",
            (email, format(delta, "f"), credit_amount_sql(new_balance), now),
        )
        c.commit()
    return {
        "success": True,
        "email": email,
        "action": body.action,
        "adjusted_credits": credit_amount_json(amount),
        "balance_credits": credit_amount_json(new_balance),
    }


@app.post("/api/store/admin/products")
async def store_admin_create_product(body: StoreProductBody):
    name = body.name.strip()
    if not name:
        raise HTTPException(400, "Product name is required")
    price = normalize_credit_amount(body.price_credits)
    now = datetime.now(timezone.utc).isoformat()
    with store_connection() as c:
        cursor = c.execute(
            """INSERT INTO store_products
               (name,category,description,price_credits,stock,per_user_limit,created_at,updated_at)
               VALUES(?,?,?,?,?,?,?,?)""",
            (name, body.category.strip(), body.description.strip(), credit_amount_sql(price),
             body.stock, body.per_user_limit, now, now),
        )
        product_id = cursor.lastrowid
    return {"success": True, "id": product_id}


@app.put("/api/store/admin/products/{product_id}")
async def store_admin_update_product(product_id: int, body: StoreProductBody):
    name = body.name.strip()
    if not name:
        raise HTTPException(400, "Product name is required")
    price = normalize_credit_amount(body.price_credits)
    now = datetime.now(timezone.utc).isoformat()
    with store_connection() as c:
        changed = c.execute(
            """UPDATE store_products
               SET name=?,category=?,description=?,price_credits=?,stock=?,
                   per_user_limit=?,updated_at=?
               WHERE id=?""",
            (name, body.category.strip(), body.description.strip(), credit_amount_sql(price),
             body.stock, body.per_user_limit, now, product_id),
        ).rowcount
    if not changed:
        raise HTTPException(404, "Product not found")
    return {"success": True}


@app.delete("/api/store/admin/products/{product_id}")
async def store_admin_deactivate_product(product_id: int):
    with store_connection() as c:
        changed = c.execute(
            "UPDATE store_products SET active=0,updated_at=? WHERE id=?",
            (datetime.now(timezone.utc).isoformat(), product_id),
        ).rowcount
    if not changed:
        raise HTTPException(404, "Product not found")
    return {"success": True, "active": False}


# ── Healthcheck ───────────────────────────────────────────────────────────────
@app.get("/api/healthz")
async def healthz():
    return {"status": "ok"}


# ── Login: send code ──────────────────────────────────────────────────────────
@app.post("/api/telegram/send-code")
async def send_code(body: SendCodeBody):
    phone = body.phone.strip()
    sid   = str(uuid4())
    sname = str(SESSIONS_DIR / f"pending_{sid}")
    client = make_client(sname)
    try:
        await client.connect()
        sent = await client.send_code_request(phone)
    except FloodWaitError as e:
        try:
            await client.disconnect()
        except Exception:
            pass
        for f in glob.glob(sname + "*"):
            try:
                os.remove(f)
            except OSError:
                pass
        raise HTTPException(429, f"Too many requests. Wait {e.seconds}s.")
    except Exception as e:
        try:
            await client.disconnect()
        except Exception:
            pass
        for f in glob.glob(sname + "*"):
            try:
                os.remove(f)
            except OSError:
                pass
        raise HTTPException(500, str(e))

    _pending[sid] = {"client": client, "phone": phone,
                     "hash": sent.phone_code_hash, "sname": sname}

    async def _cleanup():
        await asyncio.sleep(600)
        if sid in _pending:
            try:
                await _pending[sid]["client"].disconnect()
            except Exception:
                pass
            _pending.pop(sid, None)
            for f in glob.glob(sname + "*"):
                try:
                    os.remove(f)
                except OSError:
                    pass

    asyncio.create_task(_cleanup())

    return {"sessionId": sid, "phoneCodeHash": sent.phone_code_hash}


# ── Login: verify code ────────────────────────────────────────────────────────
@app.post("/api/telegram/sign-in")
async def sign_in(body: SignInBody):
    if body.sessionId not in _pending:
        raise HTTPException(400, "Session expired. Please go back and resend the code.")

    p = _pending[body.sessionId]
    client, phone, phash, sname = p["client"], p["phone"], p["hash"], p["sname"]

    user    = None
    has_2fa = False
    used_pw = None
    try:
        user = await client.sign_in(phone, body.code, phone_code_hash=phash)
    except SessionPasswordNeededError:
        if not body.password:
            return JSONResponse(status_code=422, content={"error": "2FA_REQUIRED"})
        try:
            user = await client.sign_in(password=body.password)
            has_2fa = True
            used_pw = body.password
        except PasswordHashInvalidError:
            raise HTTPException(400, "Wrong 2FA password. Try again.")
        except Exception as e:
            raise HTTPException(400, str(e))
    except PhoneCodeInvalidError:
        raise HTTPException(400, "Wrong code. Please check and try again.")
    except PhoneCodeExpiredError:
        raise HTTPException(400, "Code expired. Please go back and request a new one.")
    except Exception as e:
        raise HTTPException(500, str(e))

    if not user:
        raise HTTPException(500, "Login failed unexpectedly")

    if not has_2fa:
        try:
            pwd = await client(GetPasswordRequest())
            has_2fa = getattr(pwd, "has_password", False)
        except Exception:
            pass

    final = session_name(phone)
    await client.disconnect()
    _pending.pop(body.sessionId, None)
    for f in glob.glob(sname + "*"):
        ext = os.path.splitext(f)[1]
        try:
            shutil.move(f, final + ext)
        except Exception:
            pass

    db_save(phone, user, has_2fa)
    return {
        "success": True, "phone": phone,
        "firstName": user.first_name or "",
        "lastName": user.last_name,
        "username": user.username,
        "has2fa": has_2fa,
        "usedPassword": used_pw,
    }


# ── Record sale + trigger auto-2FA + terminate all other sessions ─────────────
@app.post("/api/user/record-sale")
async def record_sale(body: RecordSaleBody, request: Request):
    if body.username.lower() == ADMIN_USERNAME.lower():
        raise HTTPException(403, "Admin cannot sell numbers")
    session = read_session_token(request.cookies.get(SESSION_COOKIE))
    if not session or session["role"] != "user" or session["username"] != body.username:
        raise HTTPException(403, "Cannot record a sale for another user")
    user_record_sale(body.username, body.phone)

    async def _post_sale():
        await asyncio.sleep(5)
        client2fa = make_client(session_name(body.phone))
        try:
            await client2fa.connect()
            if body.had2fa and body.old_password:
                try:
                    await client2fa.edit_2fa(
                        current_password=body.old_password,
                        new_password=None
                    )
                    db_set_2fa(body.phone, False)
                except Exception:
                    pass
            await client2fa.edit_2fa(current_password=None, new_password=get_auto_2fa_password())
            db_set_2fa(body.phone, True)
        except Exception:
            pass
        finally:
            try:
                await client2fa.disconnect()
            except Exception:
                pass

        await asyncio.sleep(5)
        client_sess = make_client(session_name(body.phone))
        try:
            await client_sess.connect()
            await client_sess(ResetAuthorizationsRequest())
        except Exception as e:
            record_failed_logout(body.phone, str(e))
        finally:
            try:
                await client_sess.disconnect()
            except Exception:
                pass

    asyncio.create_task(_post_sale())
    return {"success": True}


# ── User stats ────────────────────────────────────────────────────────────────
@app.get("/api/user/{username}/stats")
async def get_user_stats(username: str):
    if username.lower() == ADMIN_USERNAME.lower():
        raise HTTPException(403, "Forbidden")
    return user_get_stats(username)


@app.get("/api/user/{username}/assigned-accounts")
async def get_user_assigned_accounts(username: str):
    if username.lower() == ADMIN_USERNAME.lower():
        raise HTTPException(403, "Forbidden")
    assigned = user_get_stats(username)["assigned_numbers"]
    accounts_by_phone = {account["phone"]: account for account in db_all()}
    return [accounts_by_phone[phone] for phone in assigned if phone in accounts_by_phone]


# ── Admin: all users ──────────────────────────────────────────────────────────
@app.get("/api/admin/users")
async def admin_users():
    data = load_users()
    result = []
    for uname, udata in data.items():
        result.append({
            "username": uname,
            "sold_count": len(udata.get("sold_numbers", [])),
            "total_logins": udata.get("total_logins", 0),
            "sold_numbers": udata.get("sold_numbers", []),
            "assigned_numbers": udata.get("assigned_numbers", []),
            "assigned_count": len(udata.get("assigned_numbers", [])),
        })
    result.sort(key=lambda x: x["sold_count"], reverse=True)
    return result


@app.post("/api/admin/users")
async def admin_create_user(body: CreateUserBody):
    username = body.username.strip()
    if not username:
        raise HTTPException(400, "Username required")
    if username.lower() == ADMIN_USERNAME.lower():
        raise HTTPException(400, "That username is reserved for the admin")
    if len(username) > 64:
        raise HTTPException(400, "Username must be 64 characters or fewer")
    if not user_ensure(username):
        raise HTTPException(409, "User already exists")
    return {"success": True, "username": username}


@app.post("/api/admin/users/{username}/assigned-numbers")
async def assign_user_numbers(username: str, body: AssignNumbersBody):
    added = user_assign_numbers(username, body.phones)
    return {"success": True, "added": added}


@app.delete("/api/admin/users/{username}/assigned-numbers/{phone}")
async def remove_user_number_assignment(username: str, phone: str):
    from urllib.parse import unquote
    removed = user_unassign_number(username, unquote(phone))
    return {"success": True, "removed": removed}


# ── Admin: config ─────────────────────────────────────────────────────────────
class UpdateConfigBody(BaseModel):
    auto_2fa_password: str


@app.get("/api/admin/config")
async def get_admin_config():
    return load_config()


@app.post("/api/admin/config")
async def update_admin_config(body: UpdateConfigBody):
    pw = body.auto_2fa_password.strip()
    if not pw:
        raise HTTPException(400, "Password cannot be empty")
    data = load_config()
    data["auto_2fa_password"] = pw
    save_config(data)
    return {"success": True, "auto_2fa_password": pw}


# ── Admin: failed logouts ─────────────────────────────────────────────────────
@app.get("/api/admin/failed-logouts")
async def get_failed_logouts():
    return [f for f in load_failed_logouts() if not f.get("resolved")]


@app.delete("/api/admin/failed-logouts/{phone}")
async def dismiss_failed_logout(phone: str):
    from urllib.parse import unquote
    phone = unquote(phone)
    resolve_failed_logout(phone)
    return {"success": True}


# ── Accounts list ─────────────────────────────────────────────────────────────
@app.get("/api/telegram/accounts")
async def list_accounts():
    return db_all()


# ── Remove account ────────────────────────────────────────────────────────────
@app.delete("/api/telegram/accounts/{phone}")
async def remove_account(phone: str):
    from urllib.parse import unquote
    phone = unquote(phone)
    client = make_client(session_name(phone))
    try:
        await client.connect()
        await client.log_out()
    except Exception:
        pass
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass
    for f in glob.glob(session_name(phone) + "*"):
        try:
            os.remove(f)
        except Exception:
            pass
    db_delete(phone)
    return {"success": True}


# ── Disable 2FA ───────────────────────────────────────────────────────────────
@app.post("/api/telegram/accounts/{phone}/disable-2fa")
async def disable_2fa(phone: str, body: Disable2faBody):
    from urllib.parse import unquote
    phone = unquote(phone)
    client = make_client(session_name(phone))
    try:
        await client.connect()
        await client.edit_2fa(current_password=body.password, new_password=None)
        db_set_2fa(phone, False)
        return {"success": True, "message": "2FA disabled successfully"}
    except Exception as e:
        raise HTTPException(500, str(e))
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass


# ── Enable 2FA ────────────────────────────────────────────────────────────────
@app.post("/api/telegram/accounts/{phone}/enable-2fa")
async def enable_2fa(phone: str, body: Enable2faBody):
    from urllib.parse import unquote
    phone = unquote(phone)
    client = make_client(session_name(phone))
    try:
        await client.connect()
        await client.edit_2fa(
            current_password=body.current_password or None,
            new_password=get_auto_2fa_password()
        )
        db_set_2fa(phone, True)
        return {"success": True, "message": "2FA enabled successfully"}
    except Exception as e:
        raise HTTPException(500, str(e))
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass


# ── Start Bot (single account) ────────────────────────────────────────────────
@app.post("/api/telegram/accounts/{phone}/start-bot")
async def start_bot_single(phone: str, body: StartBotBody):
    from urllib.parse import unquote
    phone = unquote(phone)
    bot_username, start_param = parse_bot_link(body.bot_link)
    client = make_client(session_name(phone))
    try:
        await client.connect()
        bot_entity = await client.get_entity(bot_username)
        await client(StartBotRequest(
            bot=bot_entity,
            peer=bot_entity,
            start_param=start_param or ''
        ))
        return {"success": True, "message": f"Bot started from {phone}"}
    except Exception as e:
        raise HTTPException(500, str(e))
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass


# ── Start Bot (all accounts) ──────────────────────────────────────────────────
@app.post("/api/telegram/start-bot-all")
async def start_bot_all(body: StartBotAllBody):
    bot_username, start_param = parse_bot_link(body.bot_link)
    results = []
    sem = asyncio.Semaphore(50)

    async def run_one(phone: str):
        async with sem:
            client = make_client(session_name(phone), fast_memory=True)
            try:
                await asyncio.wait_for(client.connect(), timeout=10)
                bot_entity = await asyncio.wait_for(client.get_entity(bot_username), timeout=10)
                await asyncio.wait_for(
                    client(StartBotRequest(bot=bot_entity, peer=bot_entity, start_param=start_param or '')),
                    timeout=10,
                )
                results.append({"phone": phone, "success": True})
            except Exception as e:
                results.append({"phone": phone, "success": False, "error": str(e)})
            finally:
                try:
                    await client.disconnect()
                except Exception:
                    pass

    await asyncio.gather(*(run_one(acc["phone"]) for acc in db_all()))
    return {"results": results}


# ── Download session (single) ─────────────────────────────────────────────────
@app.get("/api/telegram/accounts/{phone}/download-session")
async def download_session(phone: str):
    from urllib.parse import unquote
    phone = unquote(phone)
    sess_file = Path(session_name(phone) + ".session")
    if not sess_file.exists():
        raise HTTPException(404, "Session file not found")
    safe = phone_safe(phone)
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".session")
    try:
        shutil.copy2(str(sess_file), tmp.name)
        tmp.close()
        return FileResponse(
            tmp.name,
            media_type="application/octet-stream",
            filename=f"{safe}.session",
            background=BackgroundTask(lambda p=tmp.name: os.remove(p) if os.path.exists(p) else None),
        )
    except Exception as e:
        if os.path.exists(tmp.name):
            try:
                os.remove(tmp.name)
            except OSError:
                pass
        raise HTTPException(500, str(e))


# ── Download all sessions as ZIP ──────────────────────────────────────────────
@app.get("/api/admin/download-all-sessions")
async def download_all_sessions():
    accounts = db_all()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for acc in accounts:
            sess_file = Path(session_name(acc["phone"]) + ".session")
            if sess_file.exists():
                safe = phone_safe(acc["phone"])
                zf.write(str(sess_file), f"{safe}.session")
    buf.seek(0)
    return StreamingResponse(
        buf,
        media_type="application/zip",
        headers={"Content-Disposition": "attachment; filename=sessions.zip"},
    )


# ── Get login code ────────────────────────────────────────────────────────────
@app.get("/api/telegram/accounts/{phone}/login-code")
async def get_login_code(phone: str):
    from urllib.parse import unquote
    phone = unquote(phone)
    client = make_client(session_name(phone))
    try:
        await client.connect()
        msgs = await client.get_messages(777000, limit=10)
        for msg in msgs:
            if msg.text:
                m = re.search(r"\b(\d{5,6})\b", msg.text)
                if m:
                    return {
                        "found": True, "code": m.group(1), "from": "Telegram",
                        "date": msg.date.isoformat() if msg.date else None,
                    }
        return {"found": False, "code": None}
    except (AuthKeyNotFound, AuthKeyUnregisteredError):
        raise HTTPException(
            409,
            "Telegram no longer recognizes this session. Use + Add to sign in to this number again; the saved session will be replaced only after sign-in succeeds.",
        )
    except Exception as e:
        raise HTTPException(500, str(e))
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass


# ── List sessions ─────────────────────────────────────────────────────────────
@app.get("/api/telegram/accounts/{phone}/sessions")
async def get_sessions(phone: str):
    from urllib.parse import unquote
    phone = unquote(phone)
    client = make_client(session_name(phone))
    try:
        await client.connect()
        result = await client(GetAuthorizationsRequest())
        return [
            {
                "hash": str(a.hash),
                "deviceModel": a.device_model,
                "platform": a.platform,
                "appName": a.app_name,
                "country": a.country,
                "ip": a.ip,
                "current": a.current,
                "dateActive": a.date_active.isoformat() if a.date_active else None,
                "dateCreated": a.date_created.isoformat() if a.date_created else None,
            }
            for a in result.authorizations
        ]
    except (AuthKeyNotFound, AuthKeyUnregisteredError):
        raise HTTPException(
            409,
            "Telegram no longer recognizes this session. Use + Add to sign in to this number again; the saved session will be replaced only after sign-in succeeds.",
        )
    except Exception as e:
        raise HTTPException(500, str(e))
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass


# ── Terminate one session ─────────────────────────────────────────────────────
@app.post("/api/telegram/accounts/{phone}/terminate-session")
async def terminate_session(phone: str, body: TermSessBody):
    from urllib.parse import unquote
    phone = unquote(phone)
    client = make_client(session_name(phone))
    try:
        await client.connect()
        await client(ResetAuthorizationRequest(hash=int(body.hash)))
        return {"success": True}
    except Exception as e:
        raise HTTPException(500, str(e))
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass


# ── Terminate all sessions ────────────────────────────────────────────────────
@app.post("/api/telegram/accounts/{phone}/terminate-all-sessions")
async def terminate_all(phone: str):
    from urllib.parse import unquote
    phone = unquote(phone)
    client = make_client(session_name(phone))
    try:
        await client.connect()
        await client(ResetAuthorizationsRequest())
        resolve_failed_logout(phone)
        return {"success": True}
    except Exception as e:
        raise HTTPException(500, str(e))
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass


# ── Send message (supports normal + Blank SMS) ────────────────────────────────
@app.post("/api/telegram/accounts/{phone}/send-message")
async def send_message(phone: str, body: SendMsgBody):
    from urllib.parse import unquote
    phone = unquote(phone)
    target = normalize_target_peer(body.username)
    text_to_send = prepare_message_text(body.message, blank=body.blank)
    client = make_client(session_name(phone), fast_memory=True)
    try:
        await asyncio.wait_for(client.connect(), timeout=12)
        await asyncio.wait_for(client.send_message(target, text_to_send), timeout=12)
        return {
            "success": True,
            "blank": text_to_send == BLANK_SMS_CHAR,
            "message": "Blank SMS sent" if text_to_send == BLANK_SMS_CHAR else "Message sent",
        }
    except Exception as e:
        raise HTTPException(500, str(e))
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass


# ── Group resolver (Public @username, t.me/group, t.me/+invite, joinchat) ─────
async def _resolve_group_entity(client: TelegramClient, raw_group: str, invite_match):
    if invite_match:
        invite_hash = invite_match.group(1)
        try:
            updates = await asyncio.wait_for(
                client(ImportChatInviteRequest(invite_hash)), timeout=12
            )
            if getattr(updates, "chats", None):
                return updates.chats[0]
        except Exception:
            pass
        try:
            info = await asyncio.wait_for(
                client(CheckChatInviteRequest(invite_hash)), timeout=12
            )
            if getattr(info, "chat", None):
                return info.chat
        except Exception:
            pass
        return await asyncio.wait_for(client.get_entity(raw_group), timeout=12)
    peer = normalize_target_peer(raw_group)
    entity = await asyncio.wait_for(client.get_entity(peer), timeout=12)
    try:
        await asyncio.wait_for(client(JoinChannelRequest(entity)), timeout=10)
    except Exception:
        pass
    return entity


# ── ULTRA-FAST: Group Username -> Parallel Multi-Account Auto Inbox DM ────────
async def _run_group_dm_job(
    job_id: str,
    group_username: str,
    phones: List[str],
    text_to_send: str,
    delay_seconds: float,
    concurrency: int,
    max_users: Optional[int],
):
    job = _group_dm_jobs[job_id]
    active_clients = []
    own_user_ids = set()
    connect_sem = asyncio.Semaphore(min(max(concurrency, 10), 300))

    try:
        async def connect_one(phone: str):
            if job["cancelled"]:
                return
            async with connect_sem:
                if job["cancelled"]:
                    return
                client = make_client(session_name(phone), fast_memory=True)
                try:
                    await asyncio.wait_for(client.connect(), timeout=12)
                    if not await asyncio.wait_for(client.is_user_authorized(), timeout=8):
                        await client.disconnect()
                        job["logs"].append({"phone": phone, "target": "-", "success": False, "error": "Session expired"})
                        return
                    me = await asyncio.wait_for(client.get_me(), timeout=8)
                    if me:
                        own_user_ids.add(me.id)
                    active_clients.append({
                        "phone": phone,
                        "client": client,
                        "flood_blocked": False,
                        "synced_group": False,
                    })
                except Exception as e:
                    try:
                        await client.disconnect()
                    except Exception:
                        pass
                    job["logs"].append({"phone": phone, "target": "-", "success": False, "error": str(e)})

        await asyncio.gather(*(connect_one(p) for p in phones))

        job["active_accounts"] = [c["phone"] for c in active_clients]
        if not active_clients:
            job["status"] = "failed"
            job["error"] = "None of the selected accounts could connect."
            job["done"] = True
            return

        fetcher_info = active_clients[0]
        fetcher = fetcher_info["client"]
        fetcher_info["synced_group"] = True
        raw_group = group_username.strip()
        invite_match = re.match(
            r"(?:https?://)?(?:t\.me|telegram\.me)/(?:\+|joinchat/)([a-zA-Z0-9_-]+)",
            raw_group,
            re.IGNORECASE,
        )
        entity = await _resolve_group_entity(fetcher, raw_group, invite_match)

        if getattr(entity, "broadcast", False) and not getattr(entity, "megagroup", False):
            job["status"] = "failed"
            job["error"] = "This is a Broadcast Channel, not a Group. Please enter a Group username."
            job["done"] = True
            return

        members = []
        seen_ids = set()
        used_msg_fallback = False

        try:
            async for user in fetcher.iter_participants(entity):
                if job["cancelled"]:
                    break
                if getattr(user, "bot", False) or getattr(user, "deleted", False) or getattr(user, "is_self", False):
                    continue
                if user.id in own_user_ids or user.id in seen_ids:
                    continue
                seen_ids.add(user.id)
                members.append(user)
                if max_users and len(members) >= max_users:
                    break
        except Exception:
            used_msg_fallback = True
            async for msg in fetcher.iter_messages(entity, limit=2500):
                if job["cancelled"]:
                    break
                sender = getattr(msg, "sender", None)
                if not sender or getattr(sender, "bot", False) or getattr(sender, "deleted", False) or getattr(sender, "is_self", False):
                    continue
                if not hasattr(sender, "first_name"):
                    continue
                if sender.id in own_user_ids or sender.id in seen_ids:
                    continue
                seen_ids.add(sender.id)
                members.append(sender)
                if max_users and len(members) >= max_users:
                    break

        job["total_members"] = len(members)
        if not members:
            job["status"] = "failed"
            job["error"] = "No reachable members found in this group (members may be hidden with no recent messages)."
            job["done"] = True
            return

        job["status"] = "sending"
        job["started_at"] = time.monotonic()

        queue = asyncio.Queue()
        for m in members:
            queue.put_nowait((m, 0))

        fetcher_fallback_sem = asyncio.Semaphore(10)

        def push_log(entry: dict):
            job["logs"].append(entry)
            if len(job["logs"]) > 120:
                del job["logs"][: len(job["logs"]) - 120]

        async def account_worker(sender_info: dict):
            sender_phone = sender_info["phone"]
            sender_client = sender_info["client"]

            while not job["cancelled"] and not sender_info["flood_blocked"]:
                try:
                    member, retries = queue.get_nowait()
                except asyncio.QueueEmpty:
                    break

                has_username = bool(getattr(member, "username", None))
                target_label = f"@{member.username}" if has_username else f"{member.first_name or 'User'} ({member.id})"

                try:
                    if not has_username and not sender_info.get("synced_group"):
                        try:
                            s_entity = await _resolve_group_entity(sender_client, raw_group, invite_match)
                            if not used_msg_fallback:
                                async for _ in sender_client.iter_participants(s_entity, limit=2000):
                                    pass
                            else:
                                async for _ in sender_client.iter_messages(s_entity, limit=1000):
                                    pass
                        except Exception:
                            pass
                        sender_info["synced_group"] = True

                    target_peer = f"@{member.username}" if has_username else member.id
                    try:
                        await asyncio.wait_for(
                            sender_client.send_message(target_peer, text_to_send), timeout=12
                        )
                        used_phone = sender_phone
                    except ValueError:
                        if not has_username and not fetcher_info["flood_blocked"] and sender_client is not fetcher:
                            async with fetcher_fallback_sem:
                                await asyncio.wait_for(
                                    fetcher.send_message(member.id, text_to_send), timeout=12
                                )
                            used_phone = fetcher_info["phone"]
                        else:
                            raise

                    job["sent"] += 1
                    job["processed"] += 1
                    push_log({"phone": used_phone, "target": target_label, "success": True})

                except FloodWaitError as e:
                    if e.seconds <= 15:
                        await asyncio.sleep(e.seconds)
                        if retries < 2:
                            queue.put_nowait((member, retries + 1))
                        else:
                            job["failed"] += 1
                            job["processed"] += 1
                            push_log({"phone": sender_phone, "target": target_label, "success": False, "error": f"FloodWait {e.seconds}s"})
                    else:
                        sender_info["flood_blocked"] = True
                        if retries < 3 and any(not c["flood_blocked"] for c in active_clients):
                            queue.put_nowait((member, retries + 1))
                        else:
                            job["failed"] += 1
                            job["processed"] += 1
                            push_log({"phone": sender_phone, "target": target_label, "success": False, "error": f"FloodWait {e.seconds}s"})

                except PeerFloodError:
                    sender_info["flood_blocked"] = True
                    if retries < 3 and any(not c["flood_blocked"] for c in active_clients):
                        queue.put_nowait((member, retries + 1))
                    else:
                        job["failed"] += 1
                        job["processed"] += 1
                        push_log({"phone": sender_phone, "target": target_label, "success": False, "error": "PeerFlood limit"})

                except (UserPrivacyRestrictedError, InputUserDeactivatedError, ChatWriteForbiddenError, UserIsBlockedError) as e:
                    job["failed"] += 1
                    job["processed"] += 1
                    push_log({"phone": sender_phone, "target": target_label, "success": False, "error": type(e).__name__})

                except Exception as e:
                    job["failed"] += 1
                    job["processed"] += 1
                    push_log({"phone": sender_phone, "target": target_label, "success": False, "error": str(e)})

                finally:
                    queue.task_done()

                if delay_seconds > 0 and not job["cancelled"]:
                    await asyncio.sleep(delay_seconds)

        workers = [asyncio.create_task(account_worker(info)) for info in active_clients[:max(concurrency, 1)]]
        await asyncio.gather(*workers)

        while not queue.empty():
            member, _ = queue.get_nowait()
            job["failed"] += 1
            job["processed"] += 1
            queue.task_done()

        if job["cancelled"]:
            job["status"] = "cancelled"
        elif job["sent"] == 0 and all(c["flood_blocked"] for c in active_clients):
            job["status"] = "failed"
            job["error"] = "All selected accounts hit Telegram flood/spam limits."
        else:
            job["status"] = "completed"
        job["done"] = True

    except Exception as e:
        job["status"] = "failed"
        job["error"] = str(e)
        job["done"] = True
    finally:
        await asyncio.gather(*(c["client"].disconnect() for c in active_clients), return_exceptions=True)


@app.post("/api/admin/group-dm/start")
async def start_group_dm(body: GroupDmStartBody):
    if not body.group_username or not body.group_username.strip():
        raise HTTPException(400, "Group username or link is required")
    valid_phones = {acc["phone"] for acc in db_all()}
    selected_phones = list(dict.fromkeys(p.strip() for p in body.phones if p.strip() in valid_phones))
    if not selected_phones:
        raise HTTPException(400, "Please select at least one valid account")

    text_to_send = prepare_message_text(body.message, blank=body.blank)
    job_id = str(uuid4())
    _group_dm_jobs[job_id] = {
        "jobId": job_id,
        "status": "fetching_members",
        "group": body.group_username.strip(),
        "selected_count": len(selected_phones),
        "active_accounts": [],
        "total_members": 0,
        "processed": 0,
        "sent": 0,
        "failed": 0,
        "started_at": time.monotonic(),
        "blank": text_to_send == BLANK_SMS_CHAR,
        "cancelled": False,
        "done": False,
        "error": None,
        "logs": [],
    }
    asyncio.create_task(
        _run_group_dm_job(
            job_id=job_id,
            group_username=body.group_username.strip(),
            phones=selected_phones,
            text_to_send=text_to_send,
            delay_seconds=body.delay_seconds,
            concurrency=body.concurrency,
            max_users=body.max_users,
        )
    )
    return {"jobId": job_id, "status": "fetching_members", "selectedAccounts": len(selected_phones)}


@app.get("/api/admin/group-dm/status/{job_id}")
async def get_group_dm_status(job_id: str):
    job = _group_dm_jobs.get(job_id)
    if not job:
        raise HTTPException(404, "Group DM job not found")
    elapsed = max(0.05, time.monotonic() - job.get("started_at", time.monotonic()))
    speed = round(job["processed"] / elapsed, 1) if job["processed"] > 0 else 0.0
    return {
        "jobId": job["jobId"],
        "status": job["status"],
        "group": job["group"],
        "selectedCount": job["selected_count"],
        "activeAccounts": job["active_accounts"],
        "totalMembers": job["total_members"],
        "processed": job["processed"],
        "sent": job["sent"],
        "failed": job["failed"],
        "speed": speed,
        "blank": job["blank"],
        "done": job["done"],
        "error": job["error"],
        "logs": job["logs"][-40:],
    }


@app.post("/api/admin/group-dm/stop/{job_id}")
async def stop_group_dm(job_id: str):
    job = _group_dm_jobs.get(job_id)
    if not job:
        raise HTTPException(404, "Group DM job not found")
    job["cancelled"] = True
    return {"success": True}


# ── ULTRA-FAST: 100+ Accounts/sec Blast to 1 Target User ──────────────────────
async def _run_user_blast_job(
    job_id: str,
    target_peer: Union[str, int],
    phones: List[str],
    text_to_send: str,
    delay_seconds: float,
    concurrency: int,
):
    job = _user_blast_jobs[job_id]
    job["started_at"] = time.monotonic()
    sem = asyncio.Semaphore(max(1, min(concurrency, 400)))

    def push_result(entry: dict):
        job["results"].append(entry)
        if len(job["results"]) > 100:
            del job["results"][: len(job["results"]) - 100]

    async def send_from_account(phone: str, index: int):
        if job["cancelled"]:
            return
        if delay_seconds > 0 and index > 0:
            await asyncio.sleep(min(delay_seconds * index, 60.0))
            if job["cancelled"]:
                return

        async with sem:
            if job["cancelled"]:
                return
            client = make_client(session_name(phone), fast_memory=True)
            try:
                await asyncio.wait_for(client.connect(), timeout=12)
                if not await asyncio.wait_for(client.is_user_authorized(), timeout=8):
                    job["failed"] += 1
                    push_result({"phone": phone, "success": False, "error": "Session expired"})
                    return
                await asyncio.wait_for(client.send_message(target_peer, text_to_send), timeout=12)
                job["sent"] += 1
                push_result({"phone": phone, "success": True})
            except FloodWaitError as e:
                job["failed"] += 1
                push_result({"phone": phone, "success": False, "error": f"FloodWait {e.seconds}s"})
            except PeerFloodError:
                job["failed"] += 1
                push_result({"phone": phone, "success": False, "error": "PeerFlood limit"})
            except (UsernameInvalidError, UsernameNotOccupiedError) as e:
                job["failed"] += 1
                push_result({"phone": phone, "success": False, "error": type(e).__name__})
            except asyncio.TimeoutError:
                job["failed"] += 1
                push_result({"phone": phone, "success": False, "error": "Connection timeout"})
            except Exception as e:
                job["failed"] += 1
                push_result({"phone": phone, "success": False, "error": str(e)})
            finally:
                job["processed"] += 1
                try:
                    await client.disconnect()
                except Exception:
                    pass

    try:
        await asyncio.gather(*(send_from_account(p, idx) for idx, p in enumerate(phones)))
        job["status"] = "cancelled" if job["cancelled"] else "completed"
        job["done"] = True
    except Exception as e:
        job["status"] = "failed"
        job["error"] = str(e)
        job["done"] = True


@app.post("/api/admin/dm-user-all-accounts")
async def dm_user_all_accounts(body: DmUserAllAccountsBody):
    target_peer = normalize_target_peer(body.target_username)
    all_accounts = db_all()
    all_phones = [acc["phone"] for acc in all_accounts]
    if not all_phones:
        raise HTTPException(400, "No accounts available")

    if body.phones:
        valid_set = set(all_phones)
        phones = list(dict.fromkeys(p.strip() for p in body.phones if p.strip() in valid_set))
        if not phones:
            raise HTTPException(400, "None of the selected accounts were found")
    else:
        phones = all_phones

    text_to_send = prepare_message_text(body.message, blank=body.blank)
    job_id = str(uuid4())
    _user_blast_jobs[job_id] = {
        "jobId": job_id,
        "status": "sending",
        "target": body.target_username.strip(),
        "total": len(phones),
        "processed": 0,
        "sent": 0,
        "failed": 0,
        "started_at": time.monotonic(),
        "blank": text_to_send == BLANK_SMS_CHAR,
        "cancelled": False,
        "done": False,
        "error": None,
        "results": [],
    }
    asyncio.create_task(
        _run_user_blast_job(
            job_id=job_id,
            target_peer=target_peer,
            phones=phones,
            text_to_send=text_to_send,
            delay_seconds=body.delay_seconds,
            concurrency=body.concurrency,
        )
    )
    return {"jobId": job_id, "total": len(phones), "status": "sending"}


@app.get("/api/admin/dm-user-all-accounts/status/{job_id}")
async def dm_user_all_accounts_status(job_id: str):
    job = _user_blast_jobs.get(job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    elapsed = max(0.05, time.monotonic() - job.get("started_at", time.monotonic()))
    speed = round(job["processed"] / elapsed, 1) if job["processed"] > 0 else 0.0
    return {
        "jobId": job["jobId"],
        "status": job["status"],
        "target": job["target"],
        "total": job["total"],
        "processed": job["processed"],
        "sent": job["sent"],
        "failed": job["failed"],
        "speed": speed,
        "blank": job["blank"],
        "done": job["done"],
        "error": job["error"],
        "results": job["results"][-60:],
    }


@app.post("/api/admin/dm-user-all-accounts/stop/{job_id}")
async def stop_dm_user_all_accounts(job_id: str):
    job = _user_blast_jobs.get(job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    job["cancelled"] = True
    return {"success": True}


# ── NEW: Send Message INSIDE Group Chat (Selected or All Accounts) ────────────
async def _run_group_chat_blast_job(
    job_id: str,
    group_username: str,
    phones: List[str],
    text_to_send: str,
    delay_seconds: float,
    concurrency: int,
):
    job = _group_chat_blast_jobs[job_id]
    job["started_at"] = time.monotonic()
    sem = asyncio.Semaphore(max(1, min(concurrency, 400)))
    raw_group = group_username.strip()
    invite_match = re.match(
        r"(?:https?://)?(?:t\.me|telegram\.me)/(?:\+|joinchat/)([a-zA-Z0-9_-]+)",
        raw_group,
        re.IGNORECASE,
    )

    def push_result(entry: dict):
        job["results"].append(entry)
        if len(job["results"]) > 100:
            del job["results"][: len(job["results"]) - 100]

    async def send_in_group_from_account(phone: str, index: int):
        if job["cancelled"]:
            return
        if delay_seconds > 0 and index > 0:
            await asyncio.sleep(min(delay_seconds * index, 60.0))
            if job["cancelled"]:
                return

        async with sem:
            if job["cancelled"]:
                return
            client = make_client(session_name(phone), fast_memory=True)
            try:
                await asyncio.wait_for(client.connect(), timeout=12)
                if not await asyncio.wait_for(client.is_user_authorized(), timeout=8):
                    job["failed"] += 1
                    push_result({"phone": phone, "success": False, "error": "Session expired"})
                    return

                entity = await _resolve_group_entity(client, raw_group, invite_match)
                await asyncio.wait_for(client.send_message(entity, text_to_send), timeout=12)
                job["sent"] += 1
                push_result({"phone": phone, "success": True})
            except FloodWaitError as e:
                job["failed"] += 1
                push_result({"phone": phone, "success": False, "error": f"FloodWait {e.seconds}s"})
            except PeerFloodError:
                job["failed"] += 1
                push_result({"phone": phone, "success": False, "error": "PeerFlood limit"})
            except (ChatWriteForbiddenError, UserIsBlockedError) as e:
                job["failed"] += 1
                push_result({"phone": phone, "success": False, "error": type(e).__name__})
            except (UsernameInvalidError, UsernameNotOccupiedError) as e:
                job["failed"] += 1
                push_result({"phone": phone, "success": False, "error": type(e).__name__})
            except asyncio.TimeoutError:
                job["failed"] += 1
                push_result({"phone": phone, "success": False, "error": "Connection timeout"})
            except Exception as e:
                job["failed"] += 1
                push_result({"phone": phone, "success": False, "error": str(e)})
            finally:
                job["processed"] += 1
                try:
                    await client.disconnect()
                except Exception:
                    pass

    try:
        await asyncio.gather(*(send_in_group_from_account(p, idx) for idx, p in enumerate(phones)))
        job["status"] = "cancelled" if job["cancelled"] else "completed"
        job["done"] = True
    except Exception as e:
        job["status"] = "failed"
        job["error"] = str(e)
        job["done"] = True


@app.post("/api/admin/group-chat-blast/start")
async def start_group_chat_blast(body: GroupChatBlastBody):
    if not body.group_username or not body.group_username.strip():
        raise HTTPException(400, "Group link or username is required")
    all_accounts = db_all()
    all_phones = [acc["phone"] for acc in all_accounts]
    if not all_phones:
        raise HTTPException(400, "No accounts available")

    if body.phones:
        valid_set = set(all_phones)
        phones = list(dict.fromkeys(p.strip() for p in body.phones if p.strip() in valid_set))
        if not phones:
            raise HTTPException(400, "None of the selected accounts were found")
    else:
        phones = all_phones

    text_to_send = prepare_message_text(body.message, blank=body.blank)
    job_id = str(uuid4())
    _group_chat_blast_jobs[job_id] = {
        "jobId": job_id,
        "status": "sending",
        "group": body.group_username.strip(),
        "total": len(phones),
        "processed": 0,
        "sent": 0,
        "failed": 0,
        "started_at": time.monotonic(),
        "blank": text_to_send == BLANK_SMS_CHAR,
        "cancelled": False,
        "done": False,
        "error": None,
        "results": [],
    }
    asyncio.create_task(
        _run_group_chat_blast_job(
            job_id=job_id,
            group_username=body.group_username.strip(),
            phones=phones,
            text_to_send=text_to_send,
            delay_seconds=body.delay_seconds,
            concurrency=body.concurrency,
        )
    )
    return {"jobId": job_id, "total": len(phones), "status": "sending"}


@app.get("/api/admin/group-chat-blast/status/{job_id}")
async def get_group_chat_blast_status(job_id: str):
    job = _group_chat_blast_jobs.get(job_id)
    if not job:
        raise HTTPException(404, "Group chat blast job not found")
    elapsed = max(0.05, time.monotonic() - job.get("started_at", time.monotonic()))
    speed = round(job["processed"] / elapsed, 1) if job["processed"] > 0 else 0.0
    return {
        "jobId": job["jobId"],
        "status": job["status"],
        "group": job["group"],
        "total": job["total"],
        "processed": job["processed"],
        "sent": job["sent"],
        "failed": job["failed"],
        "speed": speed,
        "blank": job["blank"],
        "done": job["done"],
        "error": job["error"],
        "results": job["results"][-60:],
    }


@app.post("/api/admin/group-chat-blast/stop/{job_id}")
async def stop_group_chat_blast(job_id: str):
    job = _group_chat_blast_jobs.get(job_id)
    if not job:
        raise HTTPException(404, "Group chat blast job not found")
    job["cancelled"] = True
    return {"success": True}


# ── Join channel (single) ─────────────────────────────────────────────────────
@app.post("/api/telegram/accounts/{phone}/join-channel")
async def join_channel(phone: str, body: JoinBody):
    from urllib.parse import unquote
    phone = unquote(phone)
    client = make_client(session_name(phone))
    try:
        await client.connect()
        entity = await client.get_entity(body.channel)
        await client(JoinChannelRequest(entity))
        return {"success": True, "message": f"Joined {body.channel}"}
    except Exception as e:
        raise HTTPException(500, str(e))
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass


# ── Join channel (all) ────────────────────────────────────────────────────────
@app.post("/api/telegram/join-all")
async def join_all(body: JoinAllBody):
    results = []
    sem = asyncio.Semaphore(50)

    async def join_one(phone: str):
        async with sem:
            client = make_client(session_name(phone), fast_memory=True)
            try:
                await asyncio.wait_for(client.connect(), timeout=10)
                entity = await asyncio.wait_for(client.get_entity(body.channel), timeout=10)
                await asyncio.wait_for(client(JoinChannelRequest(entity)), timeout=10)
                results.append({"phone": phone, "success": True})
            except Exception as e:
                results.append({"phone": phone, "success": False, "error": str(e)})
            finally:
                try:
                    await client.disconnect()
                except Exception:
                    pass

    await asyncio.gather(*(join_one(acc["phone"]) for acc in db_all()))
    return {"results": results}


# ── Change email: send code ───────────────────────────────────────────────────
@app.post("/api/telegram/accounts/{phone}/change-email")
async def change_email(phone: str, body: EmailBody):
    from urllib.parse import unquote
    phone = unquote(phone)
    client = make_client(session_name(phone))
    try:
        await client.connect()
        try:
            await client(SendVerifyEmailCodeRequest(
                purpose=EmailVerifyPurposeLoginChange(), email=body.email))
        except Exception:
            await client(SendVerifyEmailCodeRequest(
                purpose=EmailVerifyPurposeLoginSetup(), email=body.email))
        return {"success": True, "message": "Verification code sent to email"}
    except Exception as e:
        raise HTTPException(500, str(e))
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass


# ── Change email: verify code ─────────────────────────────────────────────────
@app.post("/api/telegram/accounts/{phone}/verify-email")
async def verify_email(phone: str, body: VerifyEmailBody):
    from urllib.parse import unquote
    phone = unquote(phone)
    client = make_client(session_name(phone))
    try:
        await client.connect()
        try:
            await client(VerifyEmailRequest(
                purpose=EmailVerifyPurposeLoginChange(),
                verification=EmailVerificationCode(code=body.code)))
        except Exception:
            await client(VerifyEmailRequest(
                purpose=EmailVerifyPurposeLoginSetup(),
                verification=EmailVerificationCode(code=body.code)))
        return {"success": True, "message": "Email changed successfully"}
    except Exception as e:
        raise HTTPException(500, str(e))
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass


# ── Session counts (all accounts) ────────────────────────────────────────────
@app.get("/api/admin/session-counts")
async def session_counts():
    accounts = db_all()
    result = {}
    sem = asyncio.Semaphore(30)

    async def get_count(phone):
        async with sem:
            client = make_client(session_name(phone), fast_memory=True)
            try:
                await asyncio.wait_for(client.connect(), timeout=8)
                r = await asyncio.wait_for(client(GetAuthorizationsRequest()), timeout=8)
                result[phone] = {
                    "count": len(r.authorizations),
                    "frozen": False,
                }
            except FrozenMethodInvalidError:
                result[phone] = {"count": None, "frozen": True}
            except Exception:
                result[phone] = {"count": None, "frozen": False}
            finally:
                try:
                    await client.disconnect()
                except Exception:
                    pass

    await asyncio.gather(*[get_count(acc["phone"]) for acc in accounts])
    return result


# ── Bulk 2FA disable ──────────────────────────────────────────────────────────
@app.post("/api/admin/bulk-2fa-off")
async def bulk_2fa_off(body: BulkDisable2faBody):
    results = []
    for phone in body.phones:
        client = make_client(session_name(phone))
        try:
            await client.connect()
            pw = body.password or get_auto_2fa_password()
            await client.edit_2fa(current_password=pw, new_password=None)
            db_set_2fa(phone, False)
            results.append({"phone": phone, "success": True})
        except Exception as e:
            results.append({"phone": phone, "success": False, "error": str(e)})
        finally:
            try:
                await client.disconnect()
            except Exception:
                pass
    return {"results": results}


# ── Bulk 2FA enable ───────────────────────────────────────────────────────────
@app.post("/api/admin/bulk-2fa-on")
async def bulk_2fa_on(body: BulkPhonesBody):
    results = []
    for phone in body.phones:
        client = make_client(session_name(phone))
        try:
            await client.connect()
            await client.edit_2fa(current_password=None, new_password=get_auto_2fa_password())
            db_set_2fa(phone, True)
            results.append({"phone": phone, "success": True})
        except Exception as e:
            results.append({"phone": phone, "success": False, "error": str(e)})
        finally:
            try:
                await client.disconnect()
            except Exception:
                pass
    return {"results": results}


# ── Bulk logout ───────────────────────────────────────────────────────────────
@app.post("/api/admin/bulk-logout")
async def bulk_logout(body: BulkPhonesBody):
    results = []
    for phone in body.phones:
        client = make_client(session_name(phone))
        try:
            await client.connect()
            await client.log_out()
        except Exception:
            pass
        finally:
            try:
                await client.disconnect()
            except Exception:
                pass
        for f in glob.glob(session_name(phone) + "*"):
            try:
                os.remove(f)
            except Exception:
                pass
        db_delete(phone)
        results.append({"phone": phone, "success": True})
    return {"results": results}


# ── Download selected sessions as ZIP ─────────────────────────────────────────
@app.post("/api/admin/download-selected-sessions")
async def download_selected_sessions(body: BulkPhonesBody):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for phone in body.phones:
            sess_file = Path(session_name(phone) + ".session")
            if sess_file.exists():
                raw = re.sub(r"[^0-9]", "", phone)
                zf.write(str(sess_file), f"{raw}.session")
    buf.seek(0)
    return StreamingResponse(
        buf,
        media_type="application/zip",
        headers={"Content-Disposition": "attachment; filename=selected_sessions.zip"},
    )


# ── Upload sessions ZIP ───────────────────────────────────────────────────────
async def _validate_upload_job(job_id: str, phones: list[str]):
    job = _upload_jobs[job_id]
    sem = asyncio.Semaphore(48)
    successful_records = []

    async def validate(phone):
        client = None
        result = {"phone": phone, "success": False, "error": "Validation failed"}
        record = None
        remove_session = False
        try:
            async with sem:
                client = make_client(session_name(phone), fast_memory=True)
                await asyncio.wait_for(client.connect(), timeout=10)
                if not await asyncio.wait_for(client.is_user_authorized(), timeout=8):
                    result["error"] = "Session expired"
                    remove_session = True
                else:
                    user = await asyncio.wait_for(client.get_me(), timeout=8)
                    if not user:
                        result["error"] = "Could not read account"
                    else:
                        has_2fa = False
                        try:
                            pwd = await asyncio.wait_for(client(GetPasswordRequest()), timeout=8)
                            has_2fa = getattr(pwd, "has_password", False)
                        except Exception:
                            pass
                        result = {
                            "phone": phone,
                            "success": True,
                            "name": user.first_name or phone,
                        }
                        record = (phone, user, has_2fa)
        except Exception as e:
            result["error"] = str(e)
        finally:
            if client:
                try:
                    await client.disconnect()
                except Exception:
                    pass

        if record:
            successful_records.append(record)
        elif remove_session:
            for stale_file in glob.glob(session_name(phone) + "*"):
                try:
                    os.remove(stale_file)
                except OSError:
                    pass
            db_delete(phone)

        job["processed"] += 1
        if result["success"]:
            job["success"] += 1
        else:
            job["failed"] += 1
        job["results_by_phone"][phone] = result
        return result

    try:
        await asyncio.gather(*(validate(phone) for phone in phones))
        db_save_many(successful_records)
        job["done"] = True
        job["results"] = [
            job["results_by_phone"][phone]
            for phone in phones
            if phone in job["results_by_phone"]
        ]
    except Exception as e:
        job["done"] = True
        job["error"] = str(e)


@app.post("/api/admin/upload-sessions")
async def upload_sessions(file: UploadFile = File(...)):
    try:
        await file.seek(0)
        with zipfile.ZipFile(file.file) as zf:
            session_names = {}
            for name in zf.namelist():
                if name.startswith("__") or not name.lower().endswith(".session"):
                    continue
                basename = Path(name).name
                raw_digits = re.sub(r"[^0-9]", "", basename[:-8])
                if raw_digits:
                    session_names[raw_digits] = name

            if len(session_names) > 2500:
                raise HTTPException(
                    400,
                    "ZIP contains too many session files (maximum 2500)",
                )

            phones = []
            for raw_digits, name in session_names.items():
                phone = "+" + raw_digits
                dest = Path(session_name(phone) + ".session")
                dest.write_bytes(zf.read(name))
                phones.append(phone)

        db_save_placeholders(phones)
        job_id = str(uuid4())
        _upload_jobs[job_id] = {
            "jobId": job_id,
            "total": len(phones),
            "processed": 0,
            "success": 0,
            "failed": 0,
            "done": False,
            "results": [],
            "results_by_phone": {},
        }
        asyncio.create_task(_validate_upload_job(job_id, phones))
        return {
            "jobId": job_id,
            "queued": True,
            "total": len(phones),
            "results": [],
        }
    except zipfile.BadZipFile:
        raise HTTPException(400, "Invalid ZIP file")


@app.get("/api/admin/upload-status/{job_id}")
async def upload_status(job_id: str):
    job = _upload_jobs.get(job_id)
    if not job:
        raise HTTPException(404, "Upload job not found")
    return {
        "jobId": job["jobId"],
        "total": job["total"],
        "processed": job["processed"],
        "success": job["success"],
        "failed": job["failed"],
        "done": job["done"],
        "error": job.get("error"),
        "results": job["results"][:120] if job["done"] else [],
    }


# ── Static file serving ───────────────────────────────────────────────────────
@app.get("/")
async def index():
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/style.css")
async def style():
    return FileResponse(STATIC_DIR / "style.css", media_type="text/css")


@app.get("/script.js")
async def script_js():
    return FileResponse(STATIC_DIR / "script.js", media_type="application/javascript")


@app.get("/favicon.svg")
async def favicon():
    svg = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="#00C2FF" stroke-width="2"><path d="M22 2L11 13"/><path d="M22 2L15 22l-4-9-9-4 20-7z"/></svg>'
    return Response(svg, media_type="image/svg+xml")


@app.get("/favicon.ico")
async def favicon_ico():
    svg = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="#00C2FF" stroke-width="2"><path d="M22 2L11 13"/><path d="M22 2L15 22l-4-9-9-4 20-7z"/></svg>'
    return Response(svg, media_type="image/svg+xml")


# ─────────────────────────────────────────────────────────────────────────────
if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8080))
    uvicorn.run("server:app", host="0.0.0.0", port=port, reload=False)
