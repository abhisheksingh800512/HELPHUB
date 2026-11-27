"""
HelpHub backend  (Python + Flask)

Sign-up / log-in uses a REAL one-time password (OTP) sent by SMS to an Indian mobile number.

Where things live
    - Database : Postgres in the cloud (set DATABASE_URL), or a local SQLite file when
                 DATABASE_URL is not set (good for testing on your own computer).
    - Secrets  : ONLY in environment variables (see .env.example). Never in index.html.
    - SMS      : MSG91 or Twilio, chosen with SMS_PROVIDER.

Run locally
    1. pip install -r requirements.txt
    2. copy .env.example to .env and fill in the values
    3. python app.py   ->  http://127.0.0.1:5000

How the OTP system works (short version)
    1. The server makes a random 6-digit code with Python's `secrets` module.
    2. It saves only a keyed hash (HMAC-SHA256) of the code - never the code itself.
    3. It asks the SMS provider to text the code to the user's phone.
       The code is never sent back to the browser.
    4. The user types the code; the server hashes what was typed and compares.
    5. A code works once, expires after 5 minutes and allows 5 tries.
"""

import base64
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from functools import wraps

from flask import Flask, g, jsonify, request, send_from_directory

try:                                    # only needed when DATABASE_URL points to Postgres
    import psycopg2
    import psycopg2.extras
except ImportError:                     # pragma: no cover
    psycopg2 = None

# ---------------------------------------------------------------------------
# 1. Settings (all secrets come from environment variables)
# ---------------------------------------------------------------------------

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def load_dotenv(path):
    """Tiny .env reader for local testing. Real environment variables always win."""
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


load_dotenv(os.path.join(BASE_DIR, ".env"))

DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
IS_PG = DATABASE_URL.startswith(("postgres://", "postgresql://"))
DB_PATH = os.environ.get("HELPHUB_DB_PATH") or os.path.join(BASE_DIR, "database.db")

# Secret used to protect OTP hashes. Long random text, kept only in the environment.
OTP_SECRET = os.environ.get("OTP_SECRET", "")

ALLOWED_ORIGINS = {
    o.strip().rstrip("/")
    for o in os.environ.get(
        "HELPHUB_ALLOWED_ORIGINS",
        "https://abhisheksingh800512.github.io,http://127.0.0.1:5000,http://localhost:5000",
    ).split(",")
    if o.strip()
}

# Optional: log in with Firebase Phone Authentication instead of our own SMS provider.
# The ONLY server setting needed is the (public) project id; no service-account key or secret is used.
FIREBASE_PROJECT_ID = os.environ.get("FIREBASE_PROJECT_ID", "").strip()
FIREBASE_CERTS_URL = os.environ.get("FIREBASE_CERTS_URL") or "https://www.googleapis.com/robot/v1/metadata/x509/securetoken@system.gserviceaccount.com"
FIREBASE_MAX_SIGNIN_AGE = 300            # the phone verification must have happened in the last 5 minutes

# OTP rules
OTP_TTL_SECONDS = 5 * 60          # a code is valid for 5 minutes
RESEND_SECONDS = 60               # wait 60 s before asking for another code
MAX_VERIFY_ATTEMPTS = 5           # wrong guesses allowed per code
MAX_SENDS_PER_PHONE_HOUR = 5
MAX_SENDS_PER_PHONE_DAY = 10
MAX_SENDS_PER_IP_HOUR = 20
PENDING_SIGNUP_SECONDS = 30 * 60  # how long a half-finished sign-up is remembered
SESSION_DAYS = 7

# SMS provider endpoints (module level so tests can point them at a local test server)
MSG91_URL = "https://control.msg91.com/api/v5/otp"
TWILIO_URL = "https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json"

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 700 * 1024      # room for one compressed photo per request

if os.environ.get("TRUST_PROXY") == "1":
    # On hosts like Render the real visitor IP is in the X-Forwarded-For header.
    from werkzeug.middleware.proxy_fix import ProxyFix
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

# People see:  Requested -> Accepted -> On the Way -> Arrived -> Completed   (or Cancelled)
# The database keeps these words:
STATUSES = ["Searching for help", "Helper Found", "On The Way", "Arrived", "Help Started", "Completed", "Cancelled"]
#            Requested            Accepted        On the Way    Arrived     (old versions only)
URGENCIES = ["Can wait", "Soon", "Urgent"]
CATEGORIES = ["Medical Assistance", "Vehicle Breakdown", "Flat Tyre", "Battery Problem", "Fuel Problem", "Other Emergency",
              "Plumbing", "Electrical Work", "Repair Service"]
SERVICE_TYPES = ("free", "paid")          # Free Community Help  /  Paid Professional Service
OFFER_RADIUS_KM = float(os.environ.get("OFFER_RADIUS_KM") or 50)   # helpers farther than this don't see a request
FINISHED = ["Completed", "Cancelled"]
ROLES = ["user", "helper"]
HELPER_NEXT = {"Helper Found": "On The Way", "On The Way": "Arrived", "Arrived": "Completed", "Help Started": "Completed"}
ACCEPTED_STATUSES = ("Helper Found", "On The Way", "Arrived", "Help Started")   # a helper is assigned and the job is running

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
INDIAN_MOBILE_RE = re.compile(r"^[6-9]\d{9}$")


# ---------------------------------------------------------------------------
# 2. Database (same code for SQLite and Postgres)
# ---------------------------------------------------------------------------

INTEGRITY_ERRORS = (sqlite3.IntegrityError,) + ((psycopg2.IntegrityError,) if psycopg2 else ())


class Result:
    """What conn.execute() returns. Rows come back as plain dictionaries."""

    def __init__(self, cursor):
        self.cursor = cursor

    def fetchone(self):
        row = self.cursor.fetchone()
        return dict(row) if row is not None else None

    def fetchall(self):
        return [dict(r) for r in self.cursor.fetchall()]

    @property
    def rowcount(self):
        return self.cursor.rowcount


class Database:
    def __init__(self):
        if IS_PG:
            if psycopg2 is None:
                raise RuntimeError("DATABASE_URL is set but psycopg2 is not installed (pip install psycopg2-binary).")
            self.raw = psycopg2.connect(DATABASE_URL, connect_timeout=10,
                                        cursor_factory=psycopg2.extras.RealDictCursor)
        else:
            self.raw = sqlite3.connect(DB_PATH)
            self.raw.row_factory = sqlite3.Row

    def execute(self, sql, params=()):
        if IS_PG:
            cursor = self.raw.cursor()
            cursor.execute(sql.replace("?", "%s"), params)   # SQLite uses ?, Postgres uses %s
            return Result(cursor)
        return Result(self.raw.execute(sql, params))

    def commit(self):
        self.raw.commit()

    def rollback(self):
        self.raw.rollback()

    def close(self):
        try:
            self.raw.close()
        except Exception:
            pass


def get_db():
    return Database()


def table_columns(conn, table):
    if IS_PG:
        rows = conn.execute(
            "SELECT column_name AS name FROM information_schema.columns "
            "WHERE table_name = ? AND table_schema = current_schema()", (table,)).fetchall()
    else:
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return {r["name"] for r in rows}


# Columns added to 'requests' in newer versions (added automatically to old databases).
REQUEST_NEW_COLUMNS = {
    "helper_name": "TEXT", "helper_phone": "TEXT", "helper_vehicle": "TEXT", "accepted_at": "TEXT",
    "latitude": "DOUBLE PRECISION", "longitude": "DOUBLE PRECISION",
    "user_id": "INTEGER", "helper_id": "INTEGER",
    "rating": "INTEGER", "feedback": "TEXT", "rated_at": "TEXT",
    "photo": "TEXT",          # one compressed JPEG (as a data URL) taken or chosen when asking for help
    "service_type": "TEXT DEFAULT 'free'",       # 'free' community help or 'paid' professional service
    "agreed_price_inr": "INTEGER",               # the price the requester approved (paid requests only)
    "price_agreed_at": "TEXT",
    "city": "TEXT",                              # from reverse geocoding, used only to look up an indicative price range
    "completed_at": "TEXT",
    "payment_user_reported_at": "TEXT",          # what people REPORT about paying outside HelpHub - never verified by HelpHub
    "payment_helper_reported_at": "TEXT",
}
# Lists never carry the (large) photo itself, only whether there is one.
REQ_COLS = ("id, name, phone, problem, description, location, urgency, status, created_at, helper_name, helper_phone, "
            "helper_vehicle, accepted_at, latitude, longitude, user_id, helper_id, rating, feedback, rated_at, "
            "service_type, agreed_price_inr, price_agreed_at, city, completed_at, payment_user_reported_at, payment_helper_reported_at, "
            "(photo IS NOT NULL) AS has_photo, "
            "(SELECT COUNT(*) FROM offers o WHERE o.request_id = requests.id AND o.status IN ('interested', 'price_proposed')) AS offer_count, "
            "(SELECT COUNT(*) FROM offers o2 WHERE o2.request_id = requests.id AND o2.status = 'price_proposed') AS proposed_count")


def upgrade_legacy_users(conn):
    """
    Older HelpHub versions had email+password accounts. Those cannot log in with OTP.
    We do NOT delete them: the old table is renamed, old logins are ended, and old requests are
    detached from any account (so they are kept in the database but nobody can see them).
    """
    columns = table_columns(conn, "users")
    if not columns or "password_hash" not in columns:
        return
    target = "users_old_password_accounts"
    if table_columns(conn, target):
        target += "_" + datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    conn.execute(f"ALTER TABLE users RENAME TO {target}")
    if table_columns(conn, "sessions"):
        conn.execute("DELETE FROM sessions")
    request_columns = table_columns(conn, "requests")
    if "user_id" in request_columns and "helper_id" in request_columns:
        conn.execute("UPDATE requests SET user_id = NULL, helper_id = NULL")
    print(f"[HelpHub] Old password accounts were kept in table '{target}'. Everyone signs up again with a mobile number.")


def init_db():
    conn = get_db()
    try:
        if IS_PG:
            conn.execute("SELECT pg_advisory_xact_lock(727001)")    # one worker at a time
        auto = "SERIAL PRIMARY KEY" if IS_PG else "INTEGER PRIMARY KEY AUTOINCREMENT"
        upgrade_legacy_users(conn)

        conn.execute(f"""
            CREATE TABLE IF NOT EXISTS requests (
                id          {auto},
                name        TEXT NOT NULL,
                phone       TEXT NOT NULL,
                problem     TEXT NOT NULL,
                description TEXT,
                location    TEXT NOT NULL,
                urgency     TEXT NOT NULL DEFAULT 'Soon',
                status      TEXT NOT NULL DEFAULT 'Searching for help',
                created_at  TEXT NOT NULL,
                helper_name    TEXT,
                helper_phone   TEXT,
                helper_vehicle TEXT,
                accepted_at    TEXT,
                latitude       DOUBLE PRECISION,
                longitude      DOUBLE PRECISION,
                user_id        INTEGER,
                helper_id      INTEGER,
                rating         INTEGER,
                feedback       TEXT,
                rated_at       TEXT,
                photo          TEXT,
                service_type   TEXT DEFAULT 'free',
                agreed_price_inr INTEGER,
                price_agreed_at  TEXT,
                city             TEXT,
                completed_at     TEXT,
                payment_user_reported_at   TEXT,
                payment_helper_reported_at TEXT
            )""")
        existing = table_columns(conn, "requests")
        for column, column_type in REQUEST_NEW_COLUMNS.items():
            if column not in existing:
                conn.execute(f"ALTER TABLE requests ADD COLUMN {column} {column_type}")
                print(f"[HelpHub] Database upgraded: added column '{column}'")
        conn.execute("UPDATE requests SET service_type = 'free' WHERE service_type IS NULL")

        conn.execute(f"""
            CREATE TABLE IF NOT EXISTS users (
                id             {auto},
                full_name      TEXT NOT NULL,
                email          TEXT NOT NULL,
                phone_number   TEXT NOT NULL,
                phone_verified INTEGER NOT NULL DEFAULT 1,
                role           TEXT NOT NULL,
                created_at     TEXT NOT NULL,
                updated_at     TEXT NOT NULL,
                avatar         TEXT,
                services       TEXT
            )""")
        if "avatar" not in table_columns(conn, "users"):
            conn.execute("ALTER TABLE users ADD COLUMN avatar TEXT")        # optional profile photo
        if "services" not in table_columns(conn, "users"):
            conn.execute("ALTER TABLE users ADD COLUMN services TEXT")      # helper's service categories, e.g. "Plumbing|Flat Tyre"
        # These two lines are what stop duplicate accounts:
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS ux_users_phone ON users (phone_number)")
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS ux_users_email ON users (email)")

        conn.execute("""
            CREATE TABLE IF NOT EXISTS sessions (
                token_hash TEXT PRIMARY KEY,
                user_id    INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL
            )""")
        conn.execute(f"""
            CREATE TABLE IF NOT EXISTS otp_codes (
                id           {auto},
                phone_number TEXT NOT NULL,
                purpose      TEXT NOT NULL,
                code_hash    TEXT NOT NULL,
                expires_at   TEXT NOT NULL,
                attempts     INTEGER NOT NULL DEFAULT 0,
                created_at   TEXT NOT NULL
            )""")
        conn.execute("CREATE INDEX IF NOT EXISTS ix_otp_codes_phone ON otp_codes (phone_number, purpose)")
        conn.execute(f"""
            CREATE TABLE IF NOT EXISTS otp_requests (
                id           {auto},
                phone_number TEXT NOT NULL,
                ip           TEXT NOT NULL,
                created_at   TEXT NOT NULL
            )""")
        conn.execute("CREATE INDEX IF NOT EXISTS ix_otp_requests_phone ON otp_requests (phone_number, created_at)")
        conn.execute("CREATE INDEX IF NOT EXISTS ix_otp_requests_ip ON otp_requests (ip, created_at)")
        # The helper's LATEST shared position for a request (one row per request, deleted when the job ends).
        conn.execute("""
            CREATE TABLE IF NOT EXISTS helper_locations (
                request_id  INTEGER PRIMARY KEY,
                helper_id   INTEGER NOT NULL,
                latitude    DOUBLE PRECISION NOT NULL,
                longitude   DOUBLE PRECISION NOT NULL,
                accuracy    DOUBLE PRECISION,
                address     TEXT,
                address_lat DOUBLE PRECISION,
                address_lng DOUBLE PRECISION,
                updated_at  TEXT NOT NULL
            )""")
        # Requests a helper said "no" to (so they stop seeing them; other helpers still do).
        conn.execute("""
            CREATE TABLE IF NOT EXISTS request_declines (
                request_id INTEGER NOT NULL,
                helper_id  INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                PRIMARY KEY (request_id, helper_id)
            )""")
        # A helper's "I'm interested" (and, for paid help, their price proposal) on an open request.
        conn.execute(f"""
            CREATE TABLE IF NOT EXISTS offers (
                id          {auto},
                request_id  INTEGER NOT NULL,
                helper_id   INTEGER NOT NULL,
                status      TEXT NOT NULL,
                price_inr    INTEGER,
                labour_inr   INTEGER,
                material_inr INTEGER,
                price_note   TEXT,
                vehicle      TEXT,
                distance_km  DOUBLE PRECISION,
                eta_minutes  INTEGER,
                created_at  TEXT NOT NULL,
                updated_at  TEXT NOT NULL,
                UNIQUE (request_id, helper_id)
            )""")
        conn.execute("CREATE INDEX IF NOT EXISTS ix_offers_request ON offers (request_id, status)")
        conn.execute(f"""
            CREATE TABLE IF NOT EXISTS messages (
                id         {auto},
                request_id INTEGER NOT NULL,
                helper_id  INTEGER NOT NULL,
                sender_id  INTEGER NOT NULL,
                body       TEXT NOT NULL,
                created_at TEXT NOT NULL,
                read_at    TEXT
            )""")
        conn.execute("CREATE INDEX IF NOT EXISTS ix_messages_thread ON messages (request_id, helper_id, id)")
        conn.execute(f"""
            CREATE TABLE IF NOT EXISTS price_revisions (
                id            {auto},
                request_id    INTEGER NOT NULL,
                helper_id     INTEGER NOT NULL,
                old_price_inr INTEGER NOT NULL,
                new_price_inr INTEGER NOT NULL,
                reason        TEXT NOT NULL,
                status        TEXT NOT NULL,
                created_at    TEXT NOT NULL,
                decided_at    TEXT
            )""")
        conn.execute(f"""
            CREATE TABLE IF NOT EXISTS notifications (
                id         {auto},
                user_id    INTEGER NOT NULL,
                kind       TEXT NOT NULL,
                request_id INTEGER,
                title      TEXT NOT NULL,
                body       TEXT,
                created_at TEXT NOT NULL,
                read_at    TEXT
            )""")
        conn.execute("CREATE INDEX IF NOT EXISTS ix_notifications_user ON notifications (user_id, id)")
        conn.execute(f"""
            CREATE TABLE IF NOT EXISTS reports (
                id               {auto},
                reporter_id      INTEGER NOT NULL,
                reported_user_id INTEGER NOT NULL,
                request_id       INTEGER NOT NULL,
                reason           TEXT NOT NULL,
                details          TEXT,
                created_at       TEXT NOT NULL,
                UNIQUE (reporter_id, reported_user_id, request_id)
            )""")
        # Indicative price ranges. EMPTY on purpose: HelpHub never invents market prices.
        # Insert rows yourself only if you have a reliable source (see README).
        conn.execute(f"""
            CREATE TABLE IF NOT EXISTS price_guides (
                id         {auto},
                category   TEXT NOT NULL,
                city       TEXT,
                min_inr    INTEGER NOT NULL,
                max_inr    INTEGER NOT NULL,
                source     TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )""")
        # Each Firebase verification can be exchanged for a HelpHub login only once.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS firebase_token_uses (
                token_hash TEXT PRIMARY KEY,
                used_at    TEXT NOT NULL
            )""")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS pending_signups (
                phone_number TEXT PRIMARY KEY,
                full_name    TEXT NOT NULL,
                email        TEXT NOT NULL,
                role         TEXT NOT NULL,
                created_at   TEXT NOT NULL,
                expires_at   TEXT NOT NULL
            )""")
        # Requests that were assigned under the old "first helper wins" flow get an accepted offer record,
        # so chat and the new screens work for them too. (Runs every start; it only adds missing rows.)
        conn.execute(
            "INSERT INTO offers (request_id, helper_id, status, vehicle, created_at, updated_at) "
            "SELECT id, helper_id, 'accepted', helper_vehicle, COALESCE(accepted_at, created_at), COALESCE(accepted_at, created_at) "
            "FROM requests WHERE helper_id IS NOT NULL AND id NOT IN (SELECT request_id FROM offers)")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def now_dt():
    return datetime.now(timezone.utc)


def iso(moment):
    return moment.isoformat(timespec="microseconds")     # always the same format -> safe to compare as text


def now_iso():
    return iso(now_dt())


# ---------------------------------------------------------------------------
# 3. Errors, CORS
# ---------------------------------------------------------------------------

class ApiError(Exception):
    def __init__(self, status, code, message, **extra):
        super().__init__(message)
        self.status, self.code, self.message, self.extra = status, code, message, extra


@app.errorhandler(ApiError)
def handle_api_error(error):
    body = {"error": error.message, "code": error.code}
    body.update(error.extra)
    return jsonify(body), error.status


@app.errorhandler(404)
def not_found(_e):
    return jsonify({"error": "Not found", "code": "not_found"}), 404


@app.errorhandler(405)
def not_allowed(_e):
    return jsonify({"error": "Method not allowed", "code": "method_not_allowed"}), 405


@app.errorhandler(413)
def too_large(_e):
    return jsonify({"error": "Request is too large", "code": "too_large"}), 413


@app.errorhandler(Exception)
def unexpected_error(error):
    if hasattr(error, "code") and isinstance(error.code, int) and error.code < 500:
        return error                                    # normal HTTP errors pass through
    print(f"[HelpHub] Unexpected server error: {type(error).__name__}: {error}")
    return jsonify({"error": "Something went wrong on the server. Please try again.", "code": "server_error"}), 500


@app.after_request
def add_headers(response):
    origin = request.headers.get("Origin", "").rstrip("/")
    if origin and origin in ALLOWED_ORIGINS:
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Vary"] = "Origin"
        response.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization"
        response.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, DELETE, OPTIONS"
        response.headers["Access-Control-Max-Age"] = "600"
    response.headers["X-Content-Type-Options"] = "nosniff"
    if request.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    return response


# ---------------------------------------------------------------------------
# 4. Input checks
# ---------------------------------------------------------------------------

def json_body():
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def normalize_mobile(raw):
    """Accepts 9876543210, +919876543210, 919876543210, 09876543210 (spaces/dashes ok).
    Returns '+919876543210' or raises ApiError."""
    digits = re.sub(r"[\s\-()]", "", str(raw or ""))
    if digits.startswith("+"):
        digits = digits[1:]
        if not digits.startswith("91"):
            raise ApiError(400, "invalid_mobile", "Only Indian mobile numbers (+91) are supported.")
    if len(digits) == 12 and digits.startswith("91"):
        digits = digits[2:]
    elif len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]
    if not INDIAN_MOBILE_RE.match(digits):
        raise ApiError(400, "invalid_mobile", "Enter a valid 10-digit Indian mobile number.")
    return "+91" + digits


def clean_name(raw):
    name = re.sub(r"\s+", " ", str(raw or "")).strip()
    if len(name) < 2 or len(name) > 60 or re.search(r"[<>\x00-\x1f]", name):
        raise ApiError(400, "invalid_name", "Enter your full name (2 to 60 characters).")
    return name


def clean_email(raw):
    email = str(raw or "").strip().lower()
    if len(email) > 120 or not EMAIL_RE.match(email):
        raise ApiError(400, "invalid_email", "Enter a valid email address.")
    return email


MAX_PHOTO_CHARS = 560_000          # about 400 KB of JPEG once base64-encoded


def clean_photo(raw):
    """The browser sends ONE JPEG as a data URL. We check that it really is a small JPEG."""
    if raw in (None, ""):
        return None
    if not isinstance(raw, str) or not raw.startswith("data:image/jpeg;base64,"):
        raise ApiError(400, "invalid_photo", "The photo must be a JPEG image.")
    if len(raw) > MAX_PHOTO_CHARS:
        raise ApiError(413, "photo_too_large", "The photo is too large. Please retake it.")
    try:
        body = base64.b64decode(raw.split(",", 1)[1], validate=True)
    except ValueError:
        raise ApiError(400, "invalid_photo", "The photo could not be read. Please retake it.")
    if not body.startswith(b"\xff\xd8\xff"):
        raise ApiError(400, "invalid_photo", "The photo must be a JPEG image.")
    return raw


def mask_phone(phone):
    return phone[:3] + " " + phone[3:5] + "XXXXX" + phone[-3:]     # +91 98XXXXX210


def read_coordinate(value, low, high, label):
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ValueError(label + " must be a number")
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError(label + " must be a number")
    if math.isnan(number) or math.isinf(number) or not (low <= number <= high):
        raise ValueError(label + " is out of range")
    return number


# ---------------------------------------------------------------------------
# 5. SMS sending (real SMS through MSG91 or Twilio)
# ---------------------------------------------------------------------------

class SmsError(Exception):
    pass


def sms_provider():
    return os.environ.get("SMS_PROVIDER", "").strip().lower()


def sms_configured():
    env = os.environ.get
    provider = sms_provider()
    if provider == "msg91":
        return bool(env("SMS_API_KEY") and env("SMS_TEMPLATE_ID"))
    if provider == "twilio":
        return bool(env("SMS_API_KEY") and env("SMS_API_SECRET") and env("SMS_FROM"))
    return False


def otp_secret_ok():
    return len(OTP_SECRET) >= 16


def http_call(url, headers, data):
    """POST helper. Returns (status, text). Never put the URL in an error message (it can hold a key)."""
    req = urllib.request.Request(url, data=data, method="POST", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode("utf-8", "replace")
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        raise SmsError("could not reach the SMS provider (" + str(getattr(error, "reason", error))[:80] + ")")


def send_via_msg91(phone, otp):
    key = os.environ["SMS_API_KEY"]
    params = {
        "template_id": os.environ["SMS_TEMPLATE_ID"],
        "mobile": phone.lstrip("+"),            # 91XXXXXXXXXX
        "authkey": key,
        "otp": otp,
        "otp_length": 6,
        "otp_expiry": OTP_TTL_SECONDS // 60,
    }
    status, text = http_call(
        MSG91_URL + "?" + urllib.parse.urlencode(params),
        {"Content-Type": "application/json", "Accept": "application/json", "authkey": key},
        b"{}",
    )
    try:
        data = json.loads(text)
    except ValueError:
        data = {}
    # MSG91 can answer HTTP 200 with {"type": "error"}, so the body must be checked too.
    if status >= 400 or data.get("type") != "success":
        raise SmsError("MSG91 rejected the request: " + str(data.get("message") or ("HTTP " + str(status)))[:160])


def send_via_twilio(phone, otp):
    sid = os.environ["SMS_API_KEY"]            # Twilio Account SID
    token = os.environ["SMS_API_SECRET"]       # Twilio Auth Token
    sender = os.environ["SMS_FROM"]            # a Twilio number (+1...) or a Messaging Service SID (MG...)
    form = {"To": phone, "Body": f"Your HelpHub verification code is {otp}. It is valid for {OTP_TTL_SECONDS // 60} minutes. Do not share it with anyone."}
    form["MessagingServiceSid" if sender.startswith("MG") else "From"] = sender
    basic = base64.b64encode(f"{sid}:{token}".encode()).decode()
    status, text = http_call(
        TWILIO_URL.format(sid=urllib.parse.quote(sid)),
        {"Authorization": "Basic " + basic, "Content-Type": "application/x-www-form-urlencoded"},
        urllib.parse.urlencode(form).encode(),
    )
    if status not in (200, 201):
        try:
            data = json.loads(text)
        except ValueError:
            data = {}
        raise SmsError("Twilio rejected the request: " + str(data.get("message") or ("HTTP " + str(status)))[:160]
                       + (" (code " + str(data["code"]) + ")" if data.get("code") else ""))


def send_sms_otp(phone, otp):
    """Send the OTP by real SMS. There is no fallback and nothing is simulated."""
    provider = sms_provider()
    if provider == "msg91":
        return send_via_msg91(phone, otp)
    if provider == "twilio":
        return send_via_twilio(phone, otp)
    raise SmsError("SMS_PROVIDER is not set to 'msg91' or 'twilio'")


# ---------------------------------------------------------------------------
# 6. OTP logic: create, rate-limit, send, verify
# ---------------------------------------------------------------------------

def hash_otp(phone, purpose, otp):
    """Keyed hash. Without OTP_SECRET a stolen database can't be used to recover codes."""
    return hmac.new(OTP_SECRET.encode(), f"{phone}|{purpose}|{otp}".encode(), hashlib.sha256).hexdigest()


def client_ip():
    return request.remote_addr or "unknown"


def sends_since(conn, column, value, seconds):
    cutoff = iso(now_dt() - timedelta(seconds=seconds))
    row = conn.execute(f"SELECT COUNT(*) AS n FROM otp_requests WHERE {column} = ? AND created_at > ?", (value, cutoff)).fetchone()
    return int(row["n"])


def oldest_send_since(conn, column, value, seconds):
    cutoff = iso(now_dt() - timedelta(seconds=seconds))
    row = conn.execute(f"SELECT MIN(created_at) AS t FROM otp_requests WHERE {column} = ? AND created_at > ?", (value, cutoff)).fetchone()
    return datetime.fromisoformat(row["t"]) if row and row["t"] else now_dt()


def retry_seconds(oldest, window):
    return max(1, int(window - (now_dt() - oldest).total_seconds()) + 1)


def issue_otp(phone, purpose):
    """Rate-limit, create, store (hashed) and SMS a new OTP. Raises ApiError on any problem."""
    if not otp_secret_ok():
        raise ApiError(503, "server_not_configured", "The server is missing its OTP_SECRET setting.")
    if not sms_configured():
        raise ApiError(503, "sms_not_configured", "SMS sending is not set up on the server yet.")

    conn = get_db()
    try:
        ip = client_ip()
        # tidy old rows
        conn.execute("DELETE FROM otp_requests WHERE created_at < ?", (iso(now_dt() - timedelta(days=2)),))
        conn.execute("DELETE FROM otp_codes WHERE expires_at < ?", (iso(now_dt() - timedelta(hours=1)),))
        conn.execute("DELETE FROM pending_signups WHERE expires_at < ?", (now_iso(),))

        # 1) 60-second cooldown per phone number
        #    (only while an unused, unexpired code exists - after a successful login you can log in again)
        last = conn.execute("SELECT created_at FROM otp_requests WHERE phone_number = ? ORDER BY id DESC LIMIT 1", (phone,)).fetchone()
        active = conn.execute("SELECT id FROM otp_codes WHERE phone_number = ? AND expires_at > ? LIMIT 1", (phone, now_iso())).fetchone()
        if last and active:
            wait = RESEND_SECONDS - (now_dt() - datetime.fromisoformat(last["created_at"])).total_seconds()
            if wait > 0:
                wait = int(math.ceil(wait))
                raise ApiError(429, "cooldown", f"Please wait {wait} seconds before asking for another OTP.", retryAfterSeconds=wait)
        # 2) hourly / daily caps per phone number, hourly cap per IP address
        if sends_since(conn, "phone_number", phone, 3600) >= MAX_SENDS_PER_PHONE_HOUR:
            wait = retry_seconds(oldest_send_since(conn, "phone_number", phone, 3600), 3600)
            raise ApiError(429, "rate_limited", "Too many OTP requests for this number. Please try again later.", retryAfterSeconds=wait)
        if sends_since(conn, "phone_number", phone, 86400) >= MAX_SENDS_PER_PHONE_DAY:
            wait = retry_seconds(oldest_send_since(conn, "phone_number", phone, 86400), 86400)
            raise ApiError(429, "rate_limited", "Daily OTP limit reached for this number. Please try again tomorrow.", retryAfterSeconds=wait)
        if sends_since(conn, "ip", ip, 3600) >= MAX_SENDS_PER_IP_HOUR:
            wait = retry_seconds(oldest_send_since(conn, "ip", ip, 3600), 3600)
            raise ApiError(429, "rate_limited", "Too many OTP requests from your network. Please try again later.", retryAfterSeconds=wait)

        otp = f"{secrets.randbelow(10 ** 6):06d}"                 # 6 random digits (000000-999999)
        moment = now_dt()
        conn.execute("DELETE FROM otp_codes WHERE phone_number = ? AND purpose = ?", (phone, purpose))   # old code stops working
        code_id = conn.execute(
            "INSERT INTO otp_codes (phone_number, purpose, code_hash, expires_at, attempts, created_at) VALUES (?, ?, ?, ?, 0, ?) RETURNING id",
            (phone, purpose, hash_otp(phone, purpose, otp), iso(moment + timedelta(seconds=OTP_TTL_SECONDS)), iso(moment))).fetchone()["id"]
        log_id = conn.execute(
            "INSERT INTO otp_requests (phone_number, ip, created_at) VALUES (?, ?, ?) RETURNING id", (phone, ip, iso(moment))).fetchone()["id"]
        conn.commit()

        try:
            send_sms_otp(phone, otp)
        except SmsError as error:
            conn.execute("DELETE FROM otp_codes WHERE id = ?", (code_id,))
            conn.execute("DELETE FROM otp_requests WHERE id = ?", (log_id,))      # a failed send does not use up the user's quota
            conn.commit()
            print(f"[HelpHub] SMS to {mask_phone(phone)} failed: {error}")       # the OTP itself is never logged
            raise ApiError(502, "sms_failed", "We couldn't send the SMS right now. Please try again in a moment.")
    except ApiError:
        conn.commit()          # keep the housekeeping deletes
        raise
    finally:
        conn.close()

    return {"message": "OTP sent", "phoneNumber": mask_phone(phone),
            "expiresInSeconds": OTP_TTL_SECONDS, "resendAfterSeconds": RESEND_SECONDS}


# ---------------------------------------------------------------------------
# 7. Sessions
# ---------------------------------------------------------------------------

def hash_token(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def create_session(conn, user_id):
    """Random token -> the browser keeps it; the database keeps only its hash."""
    token = secrets.token_urlsafe(32)
    moment = now_dt()
    conn.execute("INSERT INTO sessions (token_hash, user_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
                 (hash_token(token), user_id, iso(moment), iso(moment + timedelta(days=SESSION_DAYS))))
    conn.execute("DELETE FROM sessions WHERE expires_at < ?", (iso(moment),))
    return token


def user_json(row):
    return {"id": row["id"], "fullName": row["full_name"], "email": row["email"], "phoneNumber": row["phone_number"],
            "phoneVerified": bool(row["phone_verified"]), "role": row["role"], "createdAt": row["created_at"]}


def load_user_from_token():
    header = request.headers.get("Authorization", "")
    if not header.startswith("Bearer "):
        return None
    token = header[7:].strip()
    if not token:
        return None
    conn = get_db()
    try:
        return conn.execute(
            "SELECT users.id, users.full_name, users.email, users.phone_number, users.phone_verified, users.role, users.created_at, users.updated_at "
            "FROM sessions JOIN users ON users.id = sessions.user_id "
            "WHERE sessions.token_hash = ? AND sessions.expires_at > ?", (hash_token(token), now_iso())).fetchone()
    finally:
        conn.close()


def login_required(role=None):
    def decorator(view):
        @wraps(view)
        def wrapper(*args, **kwargs):
            user = load_user_from_token()
            if user is None:
                return jsonify({"error": "Please log in to continue.", "code": "unauthorized"}), 401
            if role and user["role"] != role:
                who = "helper accounts" if role == "helper" else "requester accounts"
                return jsonify({"error": "This action is only available to " + who + ".", "code": "forbidden"}), 403
            g.user = user
            return view(*args, **kwargs)
        return wrapper
    return decorator


# ---------------------------------------------------------------------------
# 8. Routes: website files + health
# ---------------------------------------------------------------------------

@app.route("/")
def home():
    return send_from_directory(BASE_DIR, "index.html")


PUBLIC_FILES = {"config.js", "chatbot.css", "chatbot.js"}      # the only extra files the local server hands out


@app.route("/<name>")
def public_file(name):
    if name not in PUBLIC_FILES:
        raise ApiError(404, "not_found", "Not found")
    return send_from_directory(BASE_DIR, name)


@app.route("/api/health", methods=["GET"])
def health():
    return jsonify({"ok": True, "database": "postgres" if IS_PG else "sqlite",
                    "otpSecretSet": otp_secret_ok(), "smsConfigured": sms_configured(),
                    "firebaseConfigured": bool(FIREBASE_PROJECT_ID)})


# ---------------------------------------------------------------------------
# 9. Routes: authentication
# ---------------------------------------------------------------------------

USER_COLS = "id, full_name, email, phone_number, phone_verified, role, created_at, updated_at"


def user_by(conn, column, value):
    return conn.execute(f"SELECT {USER_COLS} FROM users WHERE {column} = ?", (value,)).fetchone()


@app.route("/api/auth/signup", methods=["POST"])
def signup():
    """Step 1 of sign-up: check the details, remember them, text an OTP. The account is NOT created yet."""
    data = json_body()
    full_name = clean_name(data.get("fullName"))
    email = clean_email(data.get("email"))
    phone = normalize_mobile(data.get("phoneNumber"))
    role = str(data.get("role") or "user").strip()
    if role not in ROLES:
        raise ApiError(400, "invalid_role", "Choose an account type: User or Helper.")

    conn = get_db()
    try:
        if user_by(conn, "phone_number", phone):
            raise ApiError(409, "phone_exists", "This mobile number is already registered. Please log in.")
        if user_by(conn, "email", email):
            raise ApiError(409, "email_exists", "An account with this email already exists. Please log in.")
        conn.execute("DELETE FROM pending_signups WHERE phone_number = ?", (phone,))
        conn.execute("INSERT INTO pending_signups (phone_number, full_name, email, role, created_at, expires_at) VALUES (?, ?, ?, ?, ?, ?)",
                     (phone, full_name, email, role, now_iso(), iso(now_dt() + timedelta(seconds=PENDING_SIGNUP_SECONDS))))
        conn.commit()
    finally:
        conn.close()
    return jsonify(issue_otp(phone, "signup"))


@app.route("/api/auth/login", methods=["POST"])
def login():
    """Step 1 of log-in: the account must exist, then an OTP is texted to its mobile number."""
    phone = normalize_mobile(json_body().get("phoneNumber"))
    conn = get_db()
    try:
        if not user_by(conn, "phone_number", phone):
            raise ApiError(404, "account_not_found", "No account found for this mobile number. Please sign up first.")
    finally:
        conn.close()
    return jsonify(issue_otp(phone, "login"))


@app.route("/api/auth/send-otp", methods=["POST"])
def send_otp():
    """Send (or re-send) an OTP for a sign-up or log-in that was already started."""
    data = json_body()
    phone = normalize_mobile(data.get("phoneNumber"))
    purpose = str(data.get("purpose") or "").strip()
    if purpose not in ("signup", "login"):
        raise ApiError(400, "invalid_purpose", "purpose must be 'signup' or 'login'.")
    conn = get_db()
    try:
        if purpose == "login":
            if not user_by(conn, "phone_number", phone):
                raise ApiError(404, "account_not_found", "No account found for this mobile number. Please sign up first.")
        else:
            pending = conn.execute("SELECT * FROM pending_signups WHERE phone_number = ?", (phone,)).fetchone()
            if not pending or pending["expires_at"] <= now_iso():
                raise ApiError(400, "signup_expired", "Your sign-up session expired. Please fill in the form again.")
    finally:
        conn.close()
    return jsonify(issue_otp(phone, purpose))


@app.route("/api/auth/verify-otp", methods=["POST"])
def verify_otp():
    """Check the code. For sign-up this creates the account; for log-in it finds it. Then starts a session."""
    data = json_body()
    phone = normalize_mobile(data.get("phoneNumber"))
    purpose = str(data.get("purpose") or "").strip()
    otp = str(data.get("otp") or "").strip()
    if purpose not in ("signup", "login"):
        raise ApiError(400, "invalid_purpose", "purpose must be 'signup' or 'login'.")
    if not re.fullmatch(r"\d{6}", otp):
        raise ApiError(400, "invalid_otp_format", "Enter the 6-digit OTP.")
    if not otp_secret_ok():
        raise ApiError(503, "server_not_configured", "The server is missing its OTP_SECRET setting.")

    conn = get_db()
    try:
        record = conn.execute("SELECT * FROM otp_codes WHERE phone_number = ? AND purpose = ? ORDER BY id DESC LIMIT 1", (phone, purpose)).fetchone()
        if record is None:
            raise ApiError(400, "otp_missing", "No OTP found for this number. Please request a new OTP.")
        if record["expires_at"] <= now_iso():
            conn.execute("DELETE FROM otp_codes WHERE id = ?", (record["id"],))
            conn.commit()
            raise ApiError(400, "otp_expired", "This OTP has expired. Please request a new one.")

        # Count this attempt first (atomic), so parallel guessing can't exceed the limit.
        counted = conn.execute("UPDATE otp_codes SET attempts = attempts + 1 WHERE id = ? AND attempts < ?", (record["id"], MAX_VERIFY_ATTEMPTS))
        conn.commit()
        if counted.rowcount == 0:
            raise ApiError(429, "too_many_attempts", "Too many wrong attempts. Please request a new OTP.")

        if not hmac.compare_digest(record["code_hash"], hash_otp(phone, purpose, otp)):
            left = MAX_VERIFY_ATTEMPTS - (record["attempts"] + 1)
            if left <= 0:
                raise ApiError(429, "too_many_attempts", "Too many wrong attempts. Please request a new OTP.")
            raise ApiError(400, "wrong_otp", f"Wrong OTP. You have {left} attempt{'s' if left != 1 else ''} left.", attemptsLeft=left)

        used = conn.execute("DELETE FROM otp_codes WHERE id = ?", (record["id"],))       # a code works only once
        conn.commit()
        if used.rowcount == 0:
            raise ApiError(400, "otp_missing", "This OTP was already used. Please request a new one.")

        if purpose == "signup":
            pending = conn.execute("SELECT * FROM pending_signups WHERE phone_number = ?", (phone,)).fetchone()
            if not pending or pending["expires_at"] <= now_iso():
                raise ApiError(400, "signup_expired", "Your sign-up session expired. Please fill in the form again.")
            if user_by(conn, "phone_number", phone):
                raise ApiError(409, "phone_exists", "This mobile number is already registered. Please log in.")
            if user_by(conn, "email", pending["email"]):
                raise ApiError(409, "email_exists", "An account with this email already exists. Please log in.")
            stamp = now_iso()
            try:
                user_id = conn.execute(
                    "INSERT INTO users (full_name, email, phone_number, phone_verified, role, created_at, updated_at) "
                    "VALUES (?, ?, ?, 1, ?, ?, ?) RETURNING id",
                    (pending["full_name"], pending["email"], phone, pending["role"], stamp, stamp)).fetchone()["id"]
            except INTEGRITY_ERRORS:
                conn.rollback()
                raise ApiError(409, "account_exists", "An account with these details already exists. Please log in.")
            conn.execute("DELETE FROM pending_signups WHERE phone_number = ?", (phone,))
            user = user_by(conn, "id", user_id)
            status = 201
            print(f"[HelpHub] New {user['role']} account created: #{user_id}")
        else:
            user = user_by(conn, "phone_number", phone)
            if user is None:
                raise ApiError(404, "account_not_found", "No account found for this mobile number. Please sign up first.")
            status = 200

        token = create_session(conn, user["id"])
        conn.commit()
        return jsonify({"token": token, "user": user_json(user)}), status
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Firebase Phone Authentication (optional)
#   1. The browser asks Firebase to text a code and confirms it with the user.
#   2. Firebase gives the browser a signed "ID token" that says "this phone number was just verified".
#   3. The browser sends that token here. We check Google's signature, our project id and the age of the
#      verification, then create (sign-up) or find (log-in) the HelpHub account and start our own session.
# ---------------------------------------------------------------------------

FIREBASE_KEYS = {"keys": {}, "expires": 0.0, "fetched": 0.0}
FIREBASE_LOCK = threading.Lock()
PRECHECK_CALLS = {}
FAILED_LOGINS = {}                        # per-IP count of refused Firebase tokens (in memory)
MAX_FAILS, FAIL_WINDOW_SECONDS = 8, 15 * 60


def too_many_failures(key):
    recent = [t for t in FAILED_LOGINS.get(key, []) if time.time() - t < FAIL_WINDOW_SECONDS]
    FAILED_LOGINS[key] = recent
    return len(recent) >= MAX_FAILS


def record_failure(key):
    FAILED_LOGINS.setdefault(key, []).append(time.time())


def load_firebase_keys(force=False):
    """Download Google's public signing certificates (cached as long as Google allows)."""
    now = time.time()
    with FIREBASE_LOCK:
        if not force and FIREBASE_KEYS["keys"] and now < FIREBASE_KEYS["expires"]:
            return
        if FIREBASE_KEYS["keys"] and now - FIREBASE_KEYS["fetched"] < 10:
            return                                         # don't hammer Google
        FIREBASE_KEYS["fetched"] = now
        try:
            req = urllib.request.Request(FIREBASE_CERTS_URL, headers={"Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=8) as resp:
                certs = json.loads(resp.read().decode("utf-8", "replace"))
                cache_control = resp.headers.get("Cache-Control", "")
            from cryptography import x509
            keys = {kid: x509.load_pem_x509_certificate(pem.encode()).public_key() for kid, pem in certs.items()}
        except ImportError:
            raise ApiError(503, "firebase_not_installed", "The server is missing the 'cryptography' package (see requirements.txt).")
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            raise ApiError(503, "firebase_unreachable", "Could not reach Google to check your verification. Please try again.")
        match = re.search(r"max-age=(\d+)", cache_control)
        FIREBASE_KEYS.update(keys=keys, expires=now + (int(match.group(1)) if match else 3600))


def verify_firebase_token(id_token):
    """Return the verified claims of a Firebase PHONE sign-in, or raise a 401."""
    try:
        import jwt
    except ImportError:
        raise ApiError(503, "firebase_not_installed", "The server is missing the 'PyJWT' package (see requirements.txt).")
    refused = ApiError(401, "invalid_firebase_token", "We couldn't verify your OTP. Please try again.")
    try:
        header = jwt.get_unverified_header(id_token)
    except jwt.PyJWTError:
        raise refused
    if header.get("alg") != "RS256" or not header.get("kid"):
        raise refused
    load_firebase_keys()
    key = FIREBASE_KEYS["keys"].get(header["kid"])
    if key is None:
        load_firebase_keys(force=True)
        key = FIREBASE_KEYS["keys"].get(header["kid"])
    if key is None:
        raise refused
    try:
        claims = jwt.decode(id_token, key, algorithms=["RS256"], audience=FIREBASE_PROJECT_ID,
                            issuer="https://securetoken.google.com/" + FIREBASE_PROJECT_ID, leeway=10,
                            options={"require": ["exp", "iat", "aud", "iss", "sub"]})
    except jwt.PyJWTError:
        raise refused
    auth_time = claims.get("auth_time")
    if not isinstance(auth_time, (int, float)) or auth_time > time.time() + 10 or time.time() - auth_time > FIREBASE_MAX_SIGNIN_AGE:
        raise ApiError(401, "stale_sign_in", "This verification is too old. Please request a new OTP.")
    if (claims.get("firebase") or {}).get("sign_in_provider") != "phone" or not claims.get("phone_number") or not str(claims.get("sub") or ""):
        raise refused
    return claims


@app.route("/api/auth/precheck", methods=["POST"])
def auth_precheck():
    """
    Used before Firebase sends an SMS (SMS costs money): is this log-in / sign-up even possible?
    Nothing is sent or stored here.
    """
    key = request.remote_addr or "unknown"
    recent = [t for t in PRECHECK_CALLS.get(key, []) if time.time() - t < 600]
    if len(recent) >= 40:
        raise ApiError(429, "rate_limited", "Too many attempts. Please wait a few minutes.")
    PRECHECK_CALLS[key] = recent + [time.time()]
    data = json_body()
    purpose = str(data.get("purpose") or "").strip()
    phone = normalize_mobile(data.get("phoneNumber"))
    conn = get_db()
    try:
        if purpose == "login":
            if not user_by(conn, "phone_number", phone):
                raise ApiError(404, "account_not_found", "No account found for this mobile number. Please sign up first.")
        elif purpose == "signup":
            clean_name(data.get("fullName"))
            email = clean_email(data.get("email"))
            if str(data.get("role") or "user").strip() not in ROLES:
                raise ApiError(400, "invalid_role", "Choose an account type: User or Helper.")
            if user_by(conn, "phone_number", phone):
                raise ApiError(409, "phone_exists", "This mobile number is already registered. Please log in.")
            if user_by(conn, "email", email):
                raise ApiError(409, "email_exists", "An account with this email already exists. Please log in.")
        else:
            raise ApiError(400, "invalid_purpose", "purpose must be 'signup' or 'login'.")
    finally:
        conn.close()
    return jsonify({"ok": True})


@app.route("/api/auth/firebase", methods=["POST"])
def firebase_auth():
    """Exchange a Firebase phone-verification token for a HelpHub login (creates the account on sign-up)."""
    if not FIREBASE_PROJECT_ID:
        raise ApiError(503, "firebase_not_configured", "Firebase login is not set up on the server (FIREBASE_PROJECT_ID is missing).")
    throttle = "firebase|" + (request.remote_addr or "")
    if too_many_failures(throttle):
        raise ApiError(429, "too_many_attempts", "Too many attempts. Please wait 15 minutes and try again.")
    data = json_body()
    purpose = str(data.get("purpose") or "").strip()
    id_token = str(data.get("idToken") or "")
    if purpose not in ("signup", "login") or not id_token or len(id_token) > 4096:
        raise ApiError(400, "invalid_request", "Something was wrong with that request. Please try again.")
    try:
        claims = verify_firebase_token(id_token)
    except ApiError as error:
        if error.status == 401:
            record_failure(throttle)
        raise
    phone = normalize_mobile(claims["phone_number"])

    conn = get_db()
    try:
        conn.execute("DELETE FROM firebase_token_uses WHERE used_at < ?", (iso(now_dt() - timedelta(hours=2)),))
        try:
            conn.execute("INSERT INTO firebase_token_uses (token_hash, used_at) VALUES (?, ?)", (hash_token(id_token), now_iso()))
        except INTEGRITY_ERRORS:
            conn.rollback()
            raise ApiError(401, "token_reused", "This verification was already used. Please request a new OTP.")
        if purpose == "signup":
            full_name = clean_name(data.get("fullName"))
            email = clean_email(data.get("email"))
            role = str(data.get("role") or "user").strip()
            if role not in ROLES:
                raise ApiError(400, "invalid_role", "Choose an account type: User or Helper.")
            if user_by(conn, "phone_number", phone):
                raise ApiError(409, "phone_exists", "This mobile number is already registered. Please log in.")
            if user_by(conn, "email", email):
                raise ApiError(409, "email_exists", "An account with this email already exists. Please log in.")
            stamp = now_iso()
            try:
                user_id = conn.execute(
                    "INSERT INTO users (full_name, email, phone_number, phone_verified, role, created_at, updated_at) VALUES (?, ?, ?, 1, ?, ?, ?) RETURNING id",
                    (full_name, email, phone, role, stamp, stamp)).fetchone()["id"]
            except INTEGRITY_ERRORS:
                conn.rollback()
                raise ApiError(409, "account_exists", "An account with these details already exists. Please log in.")
            user = user_by(conn, "id", user_id)
            status = 201
            print(f"[HelpHub] New {role} account created (Firebase phone login): #{user_id}")
        else:
            user = user_by(conn, "phone_number", phone)
            if user is None:
                raise ApiError(404, "account_not_found", "No account found for this mobile number. Please sign up first.")
            status = 200
        token = create_session(conn, user["id"])
        conn.commit()
        FAILED_LOGINS.pop(throttle, None)
        return jsonify({"token": token, "user": user_json(user)}), status
    finally:
        conn.close()


@app.route("/api/auth/me", methods=["GET"])
@login_required()
def me():
    return jsonify({"user": user_json(g.user)})


@app.route("/api/auth/logout", methods=["POST"])
@login_required()
def logout():
    token = request.headers.get("Authorization", "")[7:].strip()
    conn = get_db()
    try:
        conn.execute("DELETE FROM sessions WHERE token_hash = ?", (hash_token(token),))
        conn.commit()
    finally:
        conn.close()
    return jsonify({"message": "Logged out"})


# ---------------------------------------------------------------------------
# 10. Routes: help requests (unchanged behaviour)
# ---------------------------------------------------------------------------

def request_phase(data):
    """The status people read. (The database keeps the older, simpler words in 'status'.)"""
    status = data.get("status")
    if status == "Searching for help":
        if data.get("service_type") == "paid" and int(data.get("proposed_count") or 0) > 0:
            return "Price Proposed"
        if int(data.get("offer_count") or 0) > 0:
            return "Helper Interested"
        return "Requested"
    return {"Helper Found": "Confirmed", "On The Way": "On the Way", "Arrived": "Arrived", "Help Started": "In progress",
            "Completed": "Completed", "Cancelled": "Cancelled"}.get(status, status)


def services_from(raw):
    return [x for x in str(raw or "").split("|") if x in CATEGORIES]


def helper_serves(raw, category):
    """A helper with no categories chosen is open to everything; otherwise the category must match."""
    chosen = services_from(raw)
    return (not chosen) or category in chosen


def notify(conn, user_id, kind, request_id, title, body=""):
    """Save an in-app notification (it is shown in the bell menu; no push / SMS / email is sent)."""
    conn.execute("INSERT INTO notifications (user_id, kind, request_id, title, body, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                 (user_id, kind, request_id, title[:120], (body or "")[:300], now_iso()))


def notify_new_request(conn, row):
    kind_text = "Paid" if row.get("service_type") == "paid" else "Free community"
    helpers = conn.execute("SELECT id, services FROM users WHERE role = 'helper' ORDER BY id DESC LIMIT 200").fetchall()
    for helper in helpers:
        if helper_serves(helper["services"], row["problem"]):
            notify(conn, helper["id"], "new_request", row["id"], f"New request: {row['problem']}", f"{kind_text} help needed. Open your dashboard to show interest.")


def public_dict(row):
    data = dict(row)
    data.pop("access_token", None)          # column from an older version, never shown
    data.pop("photo", None)
    data["offer_count"] = int(data.get("offer_count") or 0)
    data["proposed_count"] = int(data.get("proposed_count") or 0)
    data["phase"] = request_phase(data)
    data["service_type"] = data.get("service_type") or "free"
    data["has_photo"] = bool(data.get("has_photo"))
    data["has_location"] = data.get("latitude") is not None
    data["request_code"] = "HH-" + str(1000 + data["id"])
    if data.get("status") in FINISHED:       # contact numbers are hidden once the request has ended
        data.pop("phone", None)
        data.pop("helper_phone", None)
    return data


def hide_gps(data):
    data["latitude"] = None
    data["longitude"] = None
    return data


@app.route("/api/requests", methods=["POST"])
@login_required("user")
def create_request():
    data = json_body()
    name = str(data.get("name", "")).strip()[:60]
    phone = g.user["phone_number"]           # always the OTP-verified number of the logged-in account (never taken from the browser)
    problem = str(data.get("problem", "")).strip()[:40]
    description = str(data.get("description", "")).strip()[:500]
    location = str(data.get("location", "")).strip()[:200]
    urgency = str(data.get("urgency", "Soon")).strip() or "Soon"
    service_type = str(data.get("serviceType", "free")).strip() or "free"

    missing = [f for f, v in [("name", name), ("problem", problem), ("location", location)] if not v]
    if missing:
        raise ApiError(400, "missing_fields", "Missing required field(s): " + ", ".join(missing))
    if urgency not in URGENCIES:
        raise ApiError(400, "invalid_urgency", "urgency must be one of: " + ", ".join(URGENCIES))
    if problem not in CATEGORIES:
        raise ApiError(400, "invalid_category", "problem must be one of: " + ", ".join(CATEGORIES))
    if service_type not in SERVICE_TYPES:
        raise ApiError(400, "invalid_service_type", "serviceType must be 'free' or 'paid'")
    try:
        latitude = read_coordinate(data.get("latitude"), -90, 90, "latitude")
        longitude = read_coordinate(data.get("longitude"), -180, 180, "longitude")
    except ValueError as error:
        raise ApiError(400, "invalid_coordinates", str(error))
    if (latitude is None) != (longitude is None):
        raise ApiError(400, "invalid_coordinates", "latitude and longitude must be sent together")
    photo = clean_photo(data.get("photo"))
    city = ""
    if latitude is not None:                 # the city is only used to look up an indicative price range
        found = geocode_lookup(latitude, longitude, timeout=3)
        city = (found or {}).get("city") or ""

    conn = get_db()
    try:
        new_id = conn.execute(
            "INSERT INTO requests (name, phone, problem, description, location, urgency, status, created_at, latitude, longitude, user_id, photo, service_type, city) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id",
            (name, phone, problem, description, location, urgency, STATUSES[0], now_iso(), latitude, longitude, g.user["id"], photo, service_type, city)).fetchone()["id"]
        row = conn.execute(f"SELECT {REQ_COLS} FROM requests WHERE id = ?", (new_id,)).fetchone()
        notify_new_request(conn, row)
        conn.commit()
    finally:
        conn.close()
    print(f"[HelpHub] NEW request {public_dict(row)['request_code']}: {problem} | {urgency} | GPS: {'yes' if latitude is not None else 'no'} | photo: {'yes' if photo else 'no'}")
    return jsonify(public_dict(row)), 201


@app.route("/api/requests", methods=["GET"])
@login_required()
def list_requests():
    column = "user_id" if g.user["role"] == "user" else "helper_id"
    conn = get_db()
    try:
        rows = conn.execute(f"SELECT {REQ_COLS} FROM requests WHERE {column} = ? ORDER BY id DESC", (g.user["id"],)).fetchall()
    finally:
        conn.close()
    out = []
    for r in rows:                           # lists never contain phone numbers
        item = hide_gps(public_dict(r))
        item.pop("phone", None)
        item.pop("helper_phone", None)
        out.append(item)
    return jsonify(out)


@app.route("/api/requests/<int:request_id>", methods=["GET"])
@login_required()
def get_request(request_id):
    conn = get_db()
    try:
        row = conn.execute(f"SELECT {REQ_COLS} FROM requests WHERE id = ?", (request_id,)).fetchone()
        if row is None or g.user["id"] not in (row["user_id"], row["helper_id"]):
            raise ApiError(404, "not_found", "Request not found")
        revision = conn.execute("SELECT id, old_price_inr, new_price_inr, reason, created_at FROM price_revisions WHERE request_id = ? AND status = 'pending' ORDER BY id DESC LIMIT 1", (request_id,)).fetchone()
        unread = 0
        if row["helper_id"]:
            unread = int(conn.execute("SELECT COUNT(*) AS n FROM messages WHERE request_id = ? AND helper_id = ? AND sender_id <> ? AND read_at IS NULL",
                                      (request_id, row["helper_id"], g.user["id"])).fetchone()["n"])
    finally:
        conn.close()
    data = public_dict(row)
    data["pending_revision"] = revision
    data["chat_unread"] = unread
    return jsonify(data)


@app.route("/api/requests/<int:request_id>/status", methods=["PUT"])
@login_required()
def update_status(request_id):
    status = str(json_body().get("status", "")).strip()
    if status not in STATUSES:
        raise ApiError(400, "invalid_status", "status must be one of: " + ", ".join(STATUSES))
    conn = get_db()
    try:
        row = conn.execute(f"SELECT {REQ_COLS} FROM requests WHERE id = ?", (request_id,)).fetchone()
        uid = g.user["id"]
        if row is None or uid not in (row["user_id"], row["helper_id"]):
            raise ApiError(404, "not_found", "Request not found")
        current = row["status"]
        if status == current:
            return jsonify(public_dict(row))
        if current in FINISHED:
            raise ApiError(409, "finished", "This request is already " + current + " and can't be changed.")
        if uid == row["user_id"]:
            allowed = (status == "Cancelled") or (status == "Completed" and current in ("Arrived", "Help Started"))
            why = "You can cancel your request, or mark it completed after the helper has arrived."
        else:
            allowed = (status == "Cancelled") or HELPER_NEXT.get(current) == status
            nxt = HELPER_NEXT.get(current)
            why = "Next step is '" + nxt + "'." if nxt else "This status can't be changed."
        if not allowed:
            raise ApiError(403, "not_allowed", "Not allowed. " + why)
        conn.execute("UPDATE requests SET status = ? WHERE id = ?", (status, request_id))
        if status in FINISHED:               # the job is over: forget the helper's shared position
            conn.execute("DELETE FROM helper_locations WHERE request_id = ?", (request_id,))
            conn.execute("UPDATE offers SET status = 'closed', updated_at = ? WHERE request_id = ? AND status IN ('interested', 'price_proposed')", (now_iso(), request_id))
        if status == "Completed":
            conn.execute("UPDATE requests SET completed_at = ? WHERE id = ?", (now_iso(), request_id))
        # tell the other people involved (in-app notifications)
        code = "HH-" + str(1000 + request_id)
        if status == "Cancelled":
            if uid == row["user_id"]:
                targets = [r["helper_id"] for r in conn.execute("SELECT helper_id FROM offers WHERE request_id = ? AND status IN ('closed', 'accepted')", (request_id,)).fetchall()]
            else:
                targets = [row["user_id"]]
            for target in set(t for t in targets if t):
                notify(conn, target, "cancelled", request_id, f"Request {code} was cancelled", "")
        else:
            label = {"On The Way": "On the Way", "Arrived": "Arrived", "Completed": "Completed"}.get(status, status)
            target = row["user_id"] if uid == row["helper_id"] else row["helper_id"]
            if target:
                notify(conn, target, "status", request_id, f"Request {code}: {label}", "")
        conn.commit()
        row = conn.execute(f"SELECT {REQ_COLS} FROM requests WHERE id = ?", (request_id,)).fetchone()
    finally:
        conn.close()
    print(f"[HelpHub] Request {public_dict(row)['request_code']} -> {status}")
    return jsonify(public_dict(row))


@app.route("/api/requests/open", methods=["GET"])
@login_required("helper")
def open_requests():
    """
    Requests a helper may offer to help with: still open, in one of the helper's service categories, not declined,
    not already offered on, and (when the helper sends ?lat=&lng=) within OFFER_RADIUS_KM. Nearest first.
    No phone number and no exact GPS position is included. The helper's own position is only used for this call.
    """
    try:
        lat = read_coordinate(request.args.get("lat"), -90, 90, "lat")
        lng = read_coordinate(request.args.get("lng"), -180, 180, "lng")
    except ValueError as error:
        raise ApiError(400, "invalid_coordinates", str(error))
    if lat is None or lng is None:
        lat = lng = None
    uid = g.user["id"]
    conn = get_db()
    try:
        mine = conn.execute("SELECT services FROM users WHERE id = ?", (uid,)).fetchone()
        rows = conn.execute(
            f"SELECT {REQ_COLS} FROM requests WHERE status = ? AND user_id IS NOT NULL "
            "AND id NOT IN (SELECT request_id FROM request_declines WHERE helper_id = ?) "
            "AND id NOT IN (SELECT request_id FROM offers WHERE helper_id = ?)", (STATUSES[0], uid, uid)).fetchall()
    finally:
        conn.close()
    rank = {"Urgent": 0, "Soon": 1}
    result = []
    for r in rows:
        if not helper_serves(mine["services"] if mine else None, r["problem"]):
            continue
        distance = None
        if lat is not None and r["latitude"] is not None:
            distance = haversine_km(lat, lng, r["latitude"], r["longitude"])
            if distance > OFFER_RADIUS_KM:
                continue
        item = hide_gps(public_dict(r))
        for key in ("phone", "user_id", "helper_phone", "helper_name", "helper_vehicle", "city"):
            item.pop(key, None)
        item["distanceKm"] = round(distance, 1) if distance is not None else None
        result.append((distance is None, distance or 0, rank.get(r["urgency"], 2), r["id"], item))
    result.sort(key=lambda t: t[:4])
    return jsonify([t[4] for t in result])


@app.route("/api/requests/mine", methods=["GET"])
@login_required("helper")
def my_jobs():
    conn = get_db()
    try:
        rows = conn.execute(f"SELECT {REQ_COLS} FROM requests WHERE helper_id = ? AND status NOT IN ('Completed', 'Cancelled') ORDER BY id DESC", (g.user["id"],)).fetchall()
        out = []
        for r in rows:
            item = public_dict(r)
            item["chat_unread"] = int(conn.execute("SELECT COUNT(*) AS n FROM messages WHERE request_id = ? AND helper_id = ? AND sender_id <> ? AND read_at IS NULL",
                                                   (r["id"], g.user["id"], g.user["id"])).fetchone()["n"])
            item["pending_revision"] = conn.execute("SELECT id, old_price_inr, new_price_inr, reason, created_at FROM price_revisions WHERE request_id = ? AND status = 'pending' ORDER BY id DESC LIMIT 1", (r["id"],)).fetchone()
            out.append(item)
    finally:
        conn.close()
    return jsonify(out)


@app.route("/api/requests/<int:request_id>/photo", methods=["GET"])
@login_required()
def get_request_photo(request_id):
    """The photo goes to the requester, the confirmed helper, and helpers who have shown interest in this request."""
    conn = get_db()
    try:
        row = conn.execute("SELECT user_id, helper_id, photo FROM requests WHERE id = ?", (request_id,)).fetchone()
        interested = conn.execute("SELECT id FROM offers WHERE request_id = ? AND helper_id = ? AND status IN ('interested', 'price_proposed', 'accepted')",
                                  (request_id, g.user["id"])).fetchone() if row else None
    finally:
        conn.close()
    if row is None or not row["photo"] or (g.user["id"] not in (row["user_id"], row["helper_id"]) and not interested):
        raise ApiError(404, "not_found", "No photo for this request.")
    return jsonify({"photo": row["photo"]})


# ---------------------------------------------------------------------------
# Reverse geocoding: coordinates -> a readable address (OpenStreetMap Nominatim, no API key)
# The browser asks OUR server, our server asks Nominatim. If you later switch to a provider that
# needs a key, the key stays here in an environment variable, never in index.html.
# ---------------------------------------------------------------------------

GEOCODER_URL = os.environ.get("GEOCODER_URL") or "https://nominatim.openstreetmap.org/reverse"
GEOCODER_USER_AGENT = os.environ.get("GEOCODER_USER_AGENT") or "HelpHub-College-Project/1.0"   # Nominatim asks for an identifying name
GEO_CACHE = {}
GEO_LOCK = threading.Lock()
GEO_LAST_CALL = [0.0]
GEO_USER_CALLS = {}
MAX_GEOCODES_PER_10_MIN = 30


def first_of(address, keys):
    for key in keys:
        if address.get(key):
            return str(address[key])
    return ""


def build_address(address, display_name=""):
    """Street (if known), locality, city, state, country -> 'Raj Nagar, Ghaziabad, Uttar Pradesh, India'."""
    street = first_of(address, ["road", "pedestrian", "footway", "path"])
    if street and address.get("house_number"):
        street = str(address["house_number"]) + " " + street
    locality = first_of(address, ["neighbourhood", "suburb", "quarter", "city_district", "residential", "hamlet", "village"])
    city = first_of(address, ["city", "town", "municipality", "village", "county", "state_district"])
    state = str(address.get("state") or "")
    country = str(address.get("country") or "")
    parts, seen = [], set()
    for part in (street, locality, city, state, country):
        if part and part.lower() not in seen:
            seen.add(part.lower())
            parts.append(part)
    if len(parts) < 2 and display_name:
        parts = [p.strip() for p in display_name.split(",") if p.strip()][:4]
    return ", ".join(parts), locality, city, state


def geocode_lookup(lat, lng, timeout=8):
    """Coordinates -> {'address','locality','city','state'} or None. Cached and polite to Nominatim."""
    key = (round(lat, 4), round(lng, 4))                 # ~11 metres: same spot -> same answer, no extra request
    if key in GEO_CACHE:
        return GEO_CACHE[key]
    with GEO_LOCK:                                        # Nominatim's rule: at most 1 request per second
        pause = 1.1 - (time.time() - GEO_LAST_CALL[0])
        if pause > 0:
            time.sleep(pause)
        GEO_LAST_CALL[0] = time.time()
        query = urllib.parse.urlencode({"format": "jsonv2", "lat": lat, "lon": lng, "zoom": 18, "addressdetails": 1, "accept-language": "en"})
        req = urllib.request.Request(GEOCODER_URL + "?" + query, headers={"User-Agent": GEOCODER_USER_AGENT, "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8", "replace"))
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as error:
            print(f"[HelpHub] Reverse geocoding failed: {type(error).__name__}")
            return None
    if not isinstance(data, dict) or data.get("error"):
        return None
    text, locality, city, state = build_address(data.get("address") or {}, str(data.get("display_name") or ""))
    if not text:
        return None
    result = {"address": text, "locality": locality, "city": city, "state": state}
    if len(GEO_CACHE) > 500:
        GEO_CACHE.clear()
    GEO_CACHE[key] = result
    return result


@app.route("/api/geocode/reverse", methods=["GET"])
@login_required()
def reverse_geocode():
    try:
        lat = read_coordinate(request.args.get("lat"), -90, 90, "lat")
        lng = read_coordinate(request.args.get("lng"), -180, 180, "lng")
    except ValueError as error:
        raise ApiError(400, "invalid_coordinates", str(error))
    if lat is None or lng is None:
        raise ApiError(400, "invalid_coordinates", "lat and lng are required")

    uid = g.user["id"]
    recent = [t for t in GEO_USER_CALLS.get(uid, []) if time.time() - t < 600]
    if len(recent) >= MAX_GEOCODES_PER_10_MIN:
        raise ApiError(429, "rate_limited", "Too many location lookups. Please wait a few minutes.")
    GEO_USER_CALLS[uid] = recent + [time.time()]

    result = geocode_lookup(lat, lng)
    if result is None:
        raise ApiError(502, "geocode_failed", "Unable to determine your location name. Please try again.")
    return jsonify(result)


# ---------------------------------------------------------------------------
# Helper tracking: contact details, live location, distance, ETA, ratings
# Everything below is only visible to the TWO accounts of an accepted request.
# ---------------------------------------------------------------------------

ROUTING_URL = os.environ.get("ROUTING_URL") or "https://router.project-osrm.org/route/v1/driving"   # OSRM public demo: free, no key, no live traffic
ETA_CACHE = {}


def haversine_km(lat1, lng1, lat2, lng2):
    """Straight-line ('as the crow flies') distance. This is NOT the travel distance and says nothing about travel time."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lng2 - lng1) / 2) ** 2
    return 6371.0088 * 2 * math.asin(math.sqrt(a))


def route_eta(h_lat, h_lng, r_lat, r_lng):
    """Ask the routing service for the ROAD route. Returns {'minutes', 'distanceKm'} or None when it can't tell us."""
    key = (round(h_lat, 4), round(h_lng, 4), round(r_lat, 4), round(r_lng, 4))
    hit = ETA_CACHE.get(key)
    if hit and time.time() - hit[0] < (30 if hit[1] else 20):
        return hit[1]
    result = None
    url = f"{ROUTING_URL}/{h_lng},{h_lat};{r_lng},{r_lat}?overview=false&alternatives=false"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": GEOCODER_USER_AGENT, "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
        route = (data.get("routes") or [None])[0] if isinstance(data, dict) and data.get("code") == "Ok" else None
        if route and isinstance(route.get("duration"), (int, float)):
            result = {"minutes": max(1, int(round(route["duration"] / 60.0))),
                      "distanceKm": round(float(route.get("distance") or 0) / 1000.0, 1)}
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as error:
        print(f"[HelpHub] Routing service unavailable: {type(error).__name__}")
    if len(ETA_CACHE) > 500:
        ETA_CACHE.clear()
    ETA_CACHE[key] = (time.time(), result)
    return result


def helper_rating_stats(conn, helper_id):
    """Average and count of the REAL stored ratings (nothing is made up)."""
    row = conn.execute("SELECT COUNT(rating) AS n, AVG(rating) AS a FROM requests WHERE helper_id = ? AND rating IS NOT NULL", (helper_id,)).fetchone()
    count = int(row["n"] or 0)
    return {"count": count, "average": round(float(row["a"]), 1) if count else None}


def load_party_request(conn, request_id):
    """The request, but only if the logged-in user is its requester or its accepted helper (else 404)."""
    row = conn.execute(f"SELECT {REQ_COLS} FROM requests WHERE id = ?", (request_id,)).fetchone()
    if row is None or g.user["id"] not in (row["user_id"], row["helper_id"]):
        raise ApiError(404, "not_found", "Request not found")
    return row


@app.route("/api/requests/<int:request_id>/contact", methods=["GET"])
@login_required()
def get_contact(request_id):
    """The OTHER person's name, verified phone number, photo (and rating if they are the helper)."""
    conn = get_db()
    try:
        row = load_party_request(conn, request_id)
        if row["helper_id"] is None or row["status"] not in ACCEPTED_STATUSES:
            raise ApiError(403, "contact_unavailable", "Contact details are only shared while an accepted request is active.")
        is_requester = g.user["id"] == row["user_id"]
        other_id = row["helper_id"] if is_requester else row["user_id"]
        other = conn.execute("SELECT id, full_name, phone_number, phone_verified, avatar FROM users WHERE id = ?", (other_id,)).fetchone()
        if other is None:
            raise ApiError(404, "not_found", "Contact not found")
        result = {"role": "helper" if is_requester else "requester", "name": other["full_name"], "phone": other["phone_number"],
                  "phoneVerified": bool(other["phone_verified"]), "photo": other["avatar"] or None,
                  "vehicle": row["helper_vehicle"] if is_requester else None}
        if is_requester:
            result["rating"] = helper_rating_stats(conn, other_id)
    finally:
        conn.close()
    return jsonify(result)


@app.route("/api/requests/<int:request_id>/helper-location", methods=["PUT"])
@login_required("helper")
def put_helper_location(request_id):
    """The assigned helper sends their current position (only after they chose to share it)."""
    data = json_body()
    try:
        lat = read_coordinate(data.get("latitude"), -90, 90, "latitude")
        lng = read_coordinate(data.get("longitude"), -180, 180, "longitude")
        accuracy = read_coordinate(data.get("accuracy"), 0, 100000, "accuracy")
    except ValueError as error:
        raise ApiError(400, "invalid_coordinates", str(error))
    if lat is None or lng is None:
        raise ApiError(400, "invalid_coordinates", "latitude and longitude are required")

    conn = get_db()
    try:
        row = load_party_request(conn, request_id)
        if row["helper_id"] != g.user["id"]:
            raise ApiError(404, "not_found", "Request not found")
        if row["status"] not in ACCEPTED_STATUSES:
            conn.execute("DELETE FROM helper_locations WHERE request_id = ?", (request_id,))
            conn.commit()
            raise ApiError(409, "finished", "This request has ended, so location sharing has stopped.")
        previous = conn.execute("SELECT * FROM helper_locations WHERE request_id = ?", (request_id,)).fetchone()
        address, address_lat, address_lng = (previous["address"], previous["address_lat"], previous["address_lng"]) if previous else (None, None, None)
        # Look up the readable place name only when it is missing or the helper moved ~150 m
        if address is None or address_lat is None or haversine_km(lat, lng, address_lat, address_lng) > 0.15:
            found = geocode_lookup(lat, lng, timeout=4)
            if found:
                address, address_lat, address_lng = found["address"], lat, lng
        stamp = now_iso()
        conn.execute(
            "INSERT INTO helper_locations (request_id, helper_id, latitude, longitude, accuracy, address, address_lat, address_lng, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (request_id) DO UPDATE SET helper_id = excluded.helper_id, latitude = excluded.latitude, longitude = excluded.longitude, "
            "accuracy = excluded.accuracy, address = excluded.address, address_lat = excluded.address_lat, address_lng = excluded.address_lng, updated_at = excluded.updated_at",
            (request_id, g.user["id"], lat, lng, accuracy, address, address_lat, address_lng, stamp))
        conn.commit()
    finally:
        conn.close()
    return jsonify({"updatedAt": stamp, "address": address})


@app.route("/api/requests/<int:request_id>/helper-location", methods=["DELETE"])
@login_required("helper")
def stop_helper_location(request_id):
    """'Stop sharing location': the stored position is deleted immediately."""
    conn = get_db()
    try:
        row = load_party_request(conn, request_id)
        if row["helper_id"] != g.user["id"]:
            raise ApiError(404, "not_found", "Request not found")
        conn.execute("DELETE FROM helper_locations WHERE request_id = ?", (request_id,))
        conn.commit()
    finally:
        conn.close()
    return jsonify({"message": "Location sharing stopped"})


@app.route("/api/requests/<int:request_id>/helper-location", methods=["GET"])
@login_required()
def get_helper_location(request_id):
    """Latest helper position + straight-line distance + road-route ETA, for the requester (and the helper themself)."""
    conn = get_db()
    try:
        row = load_party_request(conn, request_id)
        loc = conn.execute("SELECT * FROM helper_locations WHERE request_id = ?", (request_id,)).fetchone()
    finally:
        conn.close()

    status = row["status"]
    body = {"status": status, "sharing": False, "helper": None, "requester": None, "distanceKm": None,
            "eta": {"available": False, "reason": "Helper hasn't shared live location yet."}}
    if status in FINISHED or row["helper_id"] is None:
        body["eta"] = {"available": False, "reason": "This request has ended." if status in FINISHED else "No helper has been confirmed yet."}
        return jsonify(body)

    has_requester_gps = row["latitude"] is not None and row["longitude"] is not None
    if has_requester_gps:
        body["requester"] = {"latitude": row["latitude"], "longitude": row["longitude"]}
    if loc:
        age = max(0, int((now_dt() - datetime.fromisoformat(loc["updated_at"])).total_seconds()))
        body["sharing"] = True
        body["helper"] = {"latitude": loc["latitude"], "longitude": loc["longitude"], "address": loc["address"],
                          "updatedAt": loc["updated_at"], "ageSeconds": age, "accuracy": loc["accuracy"]}
        if has_requester_gps:
            body["distanceKm"] = round(haversine_km(loc["latitude"], loc["longitude"], row["latitude"], row["longitude"]), 1)

    if status in ("Arrived", "Help Started"):
        body["eta"] = {"available": False, "reason": "The helper has arrived."}
    elif not loc:
        pass                                                        # keeps "Helper hasn't shared live location yet."
    elif not has_requester_gps:
        body["eta"] = {"available": False, "reason": "ETA unavailable: the requester's exact location was not shared."}
    else:
        route = route_eta(loc["latitude"], loc["longitude"], row["latitude"], row["longitude"])
        if route:
            body["eta"] = {"available": True, "minutes": route["minutes"], "routeKm": route["distanceKm"],
                           "basis": "Road route estimate. Live traffic is not included."}
        else:
            body["eta"] = {"available": False, "reason": "ETA unavailable: the route service could not be reached."}
    return jsonify(body)


@app.route("/api/requests/<int:request_id>/decline", methods=["POST"])
@login_required("helper")
def decline_request(request_id):
    """A helper says no to an open request. It disappears for THEM; other helpers still see it."""
    conn = get_db()
    try:
        row = conn.execute("SELECT id, status FROM requests WHERE id = ?", (request_id,)).fetchone()
        if row is None:
            raise ApiError(404, "not_found", "Request not found")
        if row["status"] != STATUSES[0]:
            raise ApiError(409, "not_open", "This request is no longer open.")
        conn.execute("INSERT INTO request_declines (request_id, helper_id, created_at) VALUES (?, ?, ?) ON CONFLICT DO NOTHING",
                     (request_id, g.user["id"], now_iso()))
        conn.commit()
    finally:
        conn.close()
    return jsonify({"message": "Request declined"})


# ---- optional profile photo (shown to the other person on an accepted request) ----

MAX_AVATAR_CHARS = 90_000


@app.route("/api/profile/photo", methods=["GET"])
@login_required()
def get_profile_photo():
    conn = get_db()
    try:
        row = conn.execute("SELECT avatar FROM users WHERE id = ?", (g.user["id"],)).fetchone()
    finally:
        conn.close()
    return jsonify({"photo": row["avatar"] if row and row["avatar"] else None})


@app.route("/api/profile/photo", methods=["PUT"])
@login_required()
def put_profile_photo():
    photo = clean_photo(json_body().get("photo"))
    if not photo:
        raise ApiError(400, "invalid_photo", "Please choose a photo.")
    if len(photo) > MAX_AVATAR_CHARS:
        raise ApiError(413, "photo_too_large", "The profile photo is too large. Please choose a smaller one.")
    conn = get_db()
    try:
        conn.execute("UPDATE users SET avatar = ?, updated_at = ? WHERE id = ?", (photo, now_iso(), g.user["id"]))
        conn.commit()
    finally:
        conn.close()
    return jsonify({"photo": photo})


@app.route("/api/profile/photo", methods=["DELETE"])
@login_required()
def delete_profile_photo():
    conn = get_db()
    try:
        conn.execute("UPDATE users SET avatar = NULL, updated_at = ? WHERE id = ?", (now_iso(), g.user["id"]))
        conn.commit()
    finally:
        conn.close()
    return jsonify({"photo": None})


@app.route("/api/requests/<int:request_id>/rating", methods=["PUT"])
@login_required("user")
def rate_helper(request_id):
    data = json_body()
    try:
        rating = int(data.get("rating"))
    except (TypeError, ValueError):
        raise ApiError(400, "invalid_rating", "rating must be a whole number from 1 to 5")
    if rating < 1 or rating > 5:
        raise ApiError(400, "invalid_rating", "rating must be a whole number from 1 to 5")
    feedback = str(data.get("feedback", "")).strip()[:200]
    conn = get_db()
    try:
        row = conn.execute(f"SELECT {REQ_COLS} FROM requests WHERE id = ?", (request_id,)).fetchone()
        if row is None or row["user_id"] != g.user["id"]:
            raise ApiError(404, "not_found", "Request not found")
        if row["status"] != "Completed" or row["helper_id"] is None:
            raise ApiError(409, "not_completed", "You can rate the helper after the request is completed.")
        if row["rating"] is not None:
            raise ApiError(409, "already_rated", "You have already rated this request.")
        conn.execute("UPDATE requests SET rating = ?, feedback = ?, rated_at = ? WHERE id = ?", (rating, feedback, now_iso(), request_id))
        conn.commit()
        row = conn.execute(f"SELECT {REQ_COLS} FROM requests WHERE id = ?", (request_id,)).fetchone()
    finally:
        conn.close()
    print(f"[HelpHub] {public_dict(row)['request_code']} rated {rating}/5")
    return jsonify(public_dict(row))


@app.route("/api/requests", methods=["DELETE"])
@login_required("user")
def delete_my_requests():
    conn = get_db()
    try:
        for table in ("offers", "messages", "price_revisions", "notifications", "helper_locations", "request_declines"):
            conn.execute(f"DELETE FROM {table} WHERE request_id IN (SELECT id FROM requests WHERE user_id = ?)", (g.user["id"],))
        conn.execute("DELETE FROM requests WHERE user_id = ?", (g.user["id"],))
        conn.commit()
    finally:
        conn.close()
    return jsonify({"message": "Your requests were deleted"})


# ---------------------------------------------------------------------------
# 11. Start
# ---------------------------------------------------------------------------

from chat import register_chat          # HelpHub AI  ->  POST /api/chat   (see chat.py)
register_chat(app, login_required, json_body, ApiError)

import marketplace                       # offers, prices, chat, notifications, reports  (see marketplace.py)
from types import SimpleNamespace
marketplace.register(app, SimpleNamespace(
    get_db=get_db, login_required=login_required, json_body=json_body, ApiError=ApiError, INTEGRITY_ERRORS=INTEGRITY_ERRORS,
    now_iso=now_iso, now_dt=now_dt, iso=iso, haversine_km=haversine_km, route_eta=route_eta, read_coordinate=read_coordinate,
    helper_rating_stats=helper_rating_stats, public_dict=public_dict, REQ_COLS=REQ_COLS, CATEGORIES=CATEGORIES,
    FINISHED=FINISHED, ACCEPTED_STATUSES=ACCEPTED_STATUSES, STATUSES=STATUSES, OFFER_RADIUS_KM=OFFER_RADIUS_KM,
    notify=notify, services_from=services_from, helper_serves=helper_serves))

init_db()
if not otp_secret_ok():
    print("[HelpHub] WARNING: OTP_SECRET is missing or shorter than 16 characters. OTP login will not work.")
if not sms_configured():
    print("[HelpHub] WARNING: SMS provider is not configured (SMS_PROVIDER / SMS_API_KEY ...). OTPs cannot be sent.")

if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, debug=True)
