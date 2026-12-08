"""
shared.py — dependency-free helpers used across the app.

This module exists specifically to avoid a circular import between
main.py and timetable_routes.py: both import from here, neither imports
from the other. Anything added here should stay self-contained (only
stdlib / third-party imports, no dependency on main.py's globals).
"""

import os
import html
import bcrypt
import logging
import requests as http_requests
import psycopg2
from psycopg2 import pool as psycopg2_pool
from psycopg2.extras import RealDictCursor
from contextlib import contextmanager

from fastapi import Request, HTTPException
from fastapi.responses import RedirectResponse

# Same logger name as main.py — logging.getLogger caches by name, so this
# is the SAME underlying logger instance, not a separate one; log lines
# from here show up interleaved with main.py's own, exactly as if this
# code still lived there.
logger = logging.getLogger("cbe_engine")

# Used throughout the HTML-rendering routes to escape user-supplied text
# before splicing it into inline HTML (prevents XSS).
esc = html.escape

# Moved here from main.py so a new route module (e.g.
# student_portal_routes.py) can hash/verify a password without importing
# from main.py directly — that would create exactly the circular import
# this file exists to avoid. Behavior is unchanged; every existing call
# site in main.py now imports these from here instead of defining them
# locally.
def get_password_hash(password: str) -> str:
    """Hashes a password using bcrypt."""
    return bcrypt.hashpw(password.encode('utf-8'), bcrypt.gensalt()).decode('utf-8')

def verify_password(plain_password: str, hashed_password: str) -> bool:
    """Verifies a password against a stored hash."""
    return bcrypt.checkpw(plain_password.encode('utf-8'), hashed_password.encode('utf-8'))


# Moved here from main.py for the same reason as get_password_hash above —
# student_portal_routes.py needs these too (to let a class teacher, not
# just an admin, manage their own students' parent contacts), and
# importing from main.py directly would create a circular import.
def _normalize_stream_for_match(stream) -> str:
    """Treats 'SINGLE STREAM' (the placeholder this app uses throughout
    its URLs/forms for a class with no real sub-streams) as equivalent to
    a blank/NULL stream value — teacher_subject_assignments and
    class_teachers always store a literal stream string, while
    students.stream is often genuinely blank/NULL for a school with no
    real sub-streams. Comparing these directly without normalizing is
    exactly the bug class that broke scheme-of-work visibility earlier in
    this project; every access-control check here goes through this."""
    return None if (not stream or not stream.strip() or stream.strip().upper() == "SINGLE STREAM") else stream.strip()


def get_teacher_class_keys(cur, school_id: int, user_id: int) -> set:
    """Every (grade_name, education_level, normalized_stream) this staff
    member is connected to — either as the assigned class (homeroom)
    teacher, or as a subject teacher with at least one teaching
    assignment there (from the timetable module's own teacher_subject_
    assignments table — the single source of truth for "who teaches
    what", reused here rather than building a second one). Only call
    this to restrict role == 'staff' — admins and super admins are never
    restricted by this."""
    cur.execute("SELECT grade_name, education_level, stream FROM class_teachers WHERE school_id = %s AND teacher_user_id = %s;", (school_id, user_id))
    rows = list(cur.fetchall())
    cur.execute("SELECT DISTINCT grade_name, education_level, stream FROM teacher_subject_assignments WHERE school_id = %s AND staff_user_id = %s;", (school_id, user_id))
    rows += list(cur.fetchall())
    return {(r['grade_name'], r['education_level'], _normalize_stream_for_match(r['stream'])) for r in rows}


def teacher_can_access_class(class_keys: set, grade_name: str, education_level: str, stream: str) -> bool:
    """Checks a specific class against a teacher's allowed set, built by
    get_teacher_class_keys."""
    return (grade_name, education_level, _normalize_stream_for_match(stream)) in class_keys


def is_teacher_of_this_class(cur, school_id: int, user_id: int, grade_name: str, education_level: str, stream: str) -> bool:
    """Is this staff member the assigned class (homeroom) teacher for this
    exact class? A class teacher gets full access to every subject for
    their own class — unlike a subject-only teacher, who's restricted to
    just what they're assigned to teach, and (in student_portal_routes.py)
    is NOT allowed to edit a student's parent contact details — that's
    kept to the homeroom teacher and admins only, not every subject
    teacher who happens to teach a class once a week."""
    target_stream = _normalize_stream_for_match(stream)
    cur.execute("SELECT stream FROM class_teachers WHERE school_id = %s AND teacher_user_id = %s AND grade_name = %s AND education_level = %s;", (school_id, user_id, grade_name, education_level))
    return any(_normalize_stream_for_match(r['stream']) == target_stream for r in cur.fetchall())


# Moved here from main.py so a new route module (notifications_routes.py,
# for bulk SMS to parents) can send SMS without importing from main.py
# directly — that would create exactly the circular import this file
# exists to avoid.
#
# --- SMS provider configuration ---
# SMS_PROVIDER selects which backend send_sms() actually uses —
# "celcom" (default) or "android_gateway". Every call site
# throughout the app just calls send_sms(phone, message); which real
# service that reaches is purely a config switch here, never something
# the calling code needs to know or change.
SMS_PROVIDER = (os.getenv("SMS_PROVIDER") or "celcom").strip().lower()

# Celcom Africa config (https://celcomafrica.com/developers-center). Credentials
# come ONLY from environment variables (Render dashboard) - never put them in
# code. Get the Partner ID and API key from your Celcom account (the "GET API
# KEY & PARTNER ID" button); the sender ID is the name Celcom registered for you.
CELCOM_PARTNER_ID = (os.getenv("CELCOM_PARTNER_ID") or "").strip() or None
CELCOM_API_KEY = (os.getenv("CELCOM_API_KEY") or "").strip() or None
# No default on purpose: a message must never go out under a sender name that
# was guessed rather than registered on your account.
CELCOM_SENDER_ID = (os.getenv("CELCOM_SENDER_ID") or "").strip() or None
CELCOM_SEND_URL = "https://isms.celcomafrica.com/api/services/sendsms/"
CELCOM_BALANCE_URL = "https://isms.celcomafrica.com/api/services/getbalance/"

# Android SMS Gateway config (github.com/capcom6/android-sms-gateway,
# cloud mode — the app on the phone connects out to sms-gate.app's cloud
# relay, since a phone on a home/school WiFi network can't otherwise be
# reached from Render). The app's own README explicitly warns this isn't
# recommended for batch sending, due to real mobile-operator throttling
# risk on a regular consumer SIM — worth remembering if delivery becomes
# unreliable at higher volumes.
ANDROID_GATEWAY_USERNAME = (os.getenv("ANDROID_GATEWAY_USERNAME") or "").strip() or None
ANDROID_GATEWAY_PASSWORD = (os.getenv("ANDROID_GATEWAY_PASSWORD") or "").strip() or None
ANDROID_GATEWAY_URL = "https://api.sms-gate.app/3rdparty/v1/message"
# Local-network mode instead of cloud — only reachable if this app and
# the phone are on the same network, which a Render-hosted app never is.
# Left here for local testing only; ANDROID_GATEWAY_URL above is what's
# actually used against a real deployment.
ANDROID_GATEWAY_LOCAL_URL = (os.getenv("ANDROID_GATEWAY_LOCAL_URL") or "").strip() or None

# HOW TO ADD ANOTHER SMS PROVIDER LATER (it is three small steps, and nothing
# outside this file needs to change - every screen just calls send_sms()):
#   1. Read its credentials from environment variables (like CELCOM_* above).
#   2. Add one line to _SMS_PROVIDERS_CONFIGURED below: its name -> "are its
#      credentials present?".
#   3. Write a _send_via_<name>(phone_number, message) -> bool function (return
#      True only when the provider accepted the message, set _last_sms_error
#      otherwise) and register it in _SMS_SENDERS further down.
# Then switch over by setting SMS_PROVIDER=<name> on Render. Billing to schools
# is separate (SMS_PRICE_PER_PART), so a cheaper provider simply raises your margin.
_SMS_PROVIDERS_CONFIGURED = {
    "celcom": bool(CELCOM_PARTNER_ID and CELCOM_API_KEY and CELCOM_SENDER_ID),
    "android_gateway": bool(ANDROID_GATEWAY_USERNAME and ANDROID_GATEWAY_PASSWORD),
}

if SMS_PROVIDER in _SMS_PROVIDERS_CONFIGURED:
    _sms_configured = _SMS_PROVIDERS_CONFIGURED[SMS_PROVIDER]
else:
    # Anything else (for example a leftover SMS_PROVIDER=africas_talking
    # setting on the server) is treated as "not configured": the app keeps
    # running and messages are only logged, never sent. It cannot crash.
    _sms_configured = False
    logger.warning(f"Unknown SMS_PROVIDER '{SMS_PROVIDER}' - use one of: {', '.join(sorted(_SMS_PROVIDERS_CONFIGURED))}.")

if _sms_configured:
    logger.info(f"SMS provider '{SMS_PROVIDER}' configured — messages will be sent via real SMS.")
else:
    logger.warning(
        f"SMS provider '{SMS_PROVIDER}' NOT configured (missing credentials for it). "
        "Messages will only be logged server-side (simulated SMS) until configured."
    )

_last_sms_error = None
_last_sms_response = None   # the provider's last raw reply (credentials are masked out) - for the superadmin SMS test page


def _kenyan_phone_to_international(phone_number: str) -> str:
    """The Android SMS Gateway app expects full international format
    (+254...); phone numbers are stored in the local "07..."/"01..."
    format throughout this app (matching how a Kenyan admin actually
    types them in). Africa's Talking accepts either format directly, so
    this conversion is only applied for the android_gateway provider."""
    digits = "".join(c for c in phone_number if c.isdigit() or c == "+")
    if digits.startswith("+"):
        return digits
    if digits.startswith("0"):
        return "+254" + digits[1:]
    if digits.startswith("254"):
        return "+" + digits
    return "+254" + digits  # best-effort fallback for an unexpected format


# GSM 7-bit alphabet (what a normal SMS uses). Characters in the extension set
# take two positions. Anything outside both forces the whole message to UCS-2
# (70 characters per SMS instead of 160) - e.g. an em-dash or emoji.
_GSM7_BASIC = set("@£$¥èéùìòÇ\nØø\rÅåΔ_ΦΓΛΩΠΨΣΘΞÆæßÉ !\"#¤%&'()*+,-./0123456789:;<=>?¡ABCDEFGHIJKLMNOPQRSTUVWXYZÄÖÑÜ§¿abcdefghijklmnopqrstuvwxyzäöñüà")
_GSM7_EXT = set("^{}\\[~]|€\f")


def sms_parts(message: str) -> int:
    """How many SMS 'parts' a message is billed as. One SMS holds 160 GSM
    characters (153 each once it is split into several parts); a message with
    any non-GSM character holds 70 (67 each when split). This is what SMS
    providers count and charge by, so the app bills the same way."""
    text = message or ""
    if text == "":
        return 1
    if all(c in _GSM7_BASIC or c in _GSM7_EXT for c in text):
        length = sum(2 if c in _GSM7_EXT else 1 for c in text)
        return 1 if length <= 160 else -(-length // 153)
    length = len(text.encode("utf-16-le")) // 2
    return 1 if length <= 70 else -(-length // 67)


import re as _re
import unicodedata

# Phone keyboards turn plain punctuation into "smart" characters that are NOT in
# the GSM7 alphabet. Providers that accept GSM7 only (Celcom) would garble or
# reject them, and a single one would also change how the message is billed.
_GSM7_REPLACEMENTS = {
    "\u2018": "'", "\u2019": "'", "\u201a": "'", "\u2032": "'", "\u02bc": "'", "`": "'",
    "\u201c": '"', "\u201d": '"', "\u201e": '"', "\u2033": '"',
    "\u2013": "-", "\u2014": "-", "\u2015": "-", "\u2212": "-", "\u2010": "-", "\u2011": "-",
    "\u2026": "...", "\u2022": "-", "\u00d7": "x", "\u2122": "TM", "\u00a9": "(c)", "\u00ae": "(R)",
    "\u00a0": " ", "\u2002": " ", "\u2003": " ", "\u2009": " ", "\u202f": " ", "\t": " ",
    "\u200b": "", "\u200c": "", "\u200d": "", "\ufeff": "", "\u00ad": "",
}


def to_gsm7(text) -> str:
    """The text rewritten using only GSM7 characters: smart quotes and dashes
    become plain ones, accents with no GSM form lose the accent (c-cedilla -> c),
    emoji and invisible characters are dropped, anything else becomes '?'.
    Safe to apply twice. Billing and sending both use this, so a school is
    charged for exactly the text that is sent."""
    out = []
    for original in str(text or ""):
        for ch in _GSM7_REPLACEMENTS.get(original, original):
            if ch in _GSM7_BASIC or ch in _GSM7_EXT:
                out.append(ch)
                continue
            base = "".join(c for c in unicodedata.normalize("NFKD", ch) if not unicodedata.combining(c))
            if base and all(c in _GSM7_BASIC or c in _GSM7_EXT for c in base):
                out.append(base)
            elif unicodedata.category(ch) in ("So", "Sk", "Cf", "Cs", "Cc", "Mn", "Me"):
                continue
            else:
                out.append("?")
    return "".join(out)


def _kenyan_phone_to_254(phone_number: str):
    """Providers want digits only, no plus: 2547XXXXXXXX / 2541XXXXXXXX.
    Accepts 07xx / 01xx / +254... / 254... / bare 9-digit numbers, with
    spaces or dashes. Returns None when it is not a plausible Kenyan mobile
    number, so we never send (or pay for) a message that cannot be
    delivered."""
    digits = "".join(c for c in str(phone_number or "") if c.isdigit())
    if digits.startswith("254") and len(digits) == 12:
        national = digits[3:]
    elif digits.startswith("0") and len(digits) == 10:
        national = digits[1:]
    elif len(digits) == 9:
        national = digits
    else:
        return None
    if national[0] not in "71":
        return None
    return "254" + national


def is_sms_configured() -> bool:
    """True only when real SMS can actually be sent (provider known and its
    credentials present). Used so the bulk screens never report messages as
    'sent' when they were only logged."""
    return _sms_configured


def _send_via_android_gateway(phone_number: str, message: str) -> bool:
    global _last_sms_error
    try:
        url = ANDROID_GATEWAY_LOCAL_URL or ANDROID_GATEWAY_URL
        response = http_requests.post(
            url,
            auth=(ANDROID_GATEWAY_USERNAME, ANDROID_GATEWAY_PASSWORD),
            headers={"Content-Type": "application/json"},
            json={
                "textMessage": {"text": message},
                "phoneNumbers": [_kenyan_phone_to_international(phone_number)],
            },
            timeout=15,
        )
        response.raise_for_status()
        _last_sms_error = None
        return True
    except Exception as sms_err:
        _last_sms_error = f"{type(sms_err).__name__}: {sms_err}"
        logger.error(f"SMS send failed (android_gateway): {_last_sms_error}")
        return False


# What Celcom's reply codes mean (from their developer documentation).
_CELCOM_CODES = {
    1001: "Invalid sender ID", 1002: "Network not allowed", 1003: "Invalid mobile number", 1004: "Low bulk credits",
    1005: "Failed. System error", 1006: "Invalid credentials", 1007: "Failed. System error", 1008: "No delivery report",
    1009: "Unsupported data type", 1010: "Unsupported request type", 4090: "Internal error. Try again after 5 minutes",
    4091: "No Partner ID is set", 4092: "No API key provided", 4093: "Details not found",
}


def _celcom_key(key) -> str:
    return _re.sub(r"[^a-z]", "", str(key).lower())


def _celcom_field(item, names):
    """First value in a reply item whose key matches one of `names`, ignoring
    capitalisation and punctuation (so 'response-code' and 'ResponseCode' match)."""
    if isinstance(item, dict):
        for k, v in item.items():
            if _celcom_key(k) in names:
                return v
    return None


def _celcom_code_of(item):
    value = _celcom_field(item, ("responsecode", "resposecode", "code"))   # their docs have shown both spellings
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _redact(text: str) -> str:
    """Never let a credential end up in stored text, even if a provider echoes it back."""
    for secret in (CELCOM_API_KEY, CELCOM_PARTNER_ID):
        if secret and len(secret) >= 4:
            text = text.replace(secret, "***")
    return text


def _interpret_celcom_reply(status_code: int, data):
    """(accepted?, explanation). Fail-closed: only a reply that clearly says
    success counts, so an unexpected reply is treated as NOT sent (and the
    school is refunded) rather than as a send that may never have happened."""
    if not (200 <= status_code < 300) or not isinstance(data, dict):
        code = _celcom_code_of(data)
        return False, f"HTTP {status_code}" + (f", Celcom code {code}: {_CELCOM_CODES.get(code, 'unknown')}" if code else "")
    responses = data.get("responses")
    if not isinstance(responses, list) or not responses:
        code = _celcom_code_of(data)
        if code is not None:
            detail = _celcom_field(data, ("responsedescription", "resposedescription", "description", "message")) or _CELCOM_CODES.get(code, "unknown")
            return False, f"Celcom code {code}: {detail}"
        return False, "unrecognised reply from Celcom"
    for item in responses:
        code = _celcom_code_of(item)
        if code is not None:
            if code != 200:
                detail = _celcom_field(item, ("responsedescription", "resposedescription", "description", "message")) or _CELCOM_CODES.get(code, "unknown")
                return False, f"Celcom code {code}: {detail}"
        elif not (isinstance(item, dict) and item.get("messageid")):
            return False, "unrecognised reply from Celcom"
    return True, ""


def _send_via_celcom(phone_number: str, message: str) -> bool:
    global _last_sms_error, _last_sms_response
    _last_sms_response = None
    number = _kenyan_phone_to_254(phone_number)
    if not number:
        _last_sms_error = "InvalidPhone: not a valid Kenyan mobile number"
        logger.error("SMS not sent (celcom): invalid phone number")
        return False

    # One attempt only, deliberately NO automatic retry: if a request times out
    # after Celcom already accepted it, a retry would text the parent twice and
    # be charged twice.
    try:
        response = http_requests.post(
            CELCOM_SEND_URL,
            json={
                "partnerID": CELCOM_PARTNER_ID,
                "apikey": CELCOM_API_KEY,
                "mobile": number,
                "message": to_gsm7(message),
                "shortcode": CELCOM_SENDER_ID,
                "pass_type": "plain",
            },
            timeout=15,
        )
    except Exception as sms_err:
        _last_sms_error = _redact(f"{type(sms_err).__name__}: {sms_err}")
        logger.error(f"SMS send failed (celcom): {_last_sms_error}")
        return False

    _last_sms_response = _redact(f"HTTP {response.status_code}: {(response.text or '')[:400]}")
    try:
        data = response.json()
    except ValueError:
        data = None
    accepted, detail = _interpret_celcom_reply(response.status_code, data)
    if accepted:
        _last_sms_error = None
        return True
    _last_sms_error = _redact(detail)
    logger.error(f"SMS send failed (celcom): {_last_sms_error}")
    return False


# provider name -> the function that sends one message with it
_SMS_SENDERS = {
    "celcom": _send_via_celcom,
    "android_gateway": _send_via_android_gateway,
}


def send_sms(phone_number: str, message: str) -> bool:
    """Sends an SMS via whichever provider SMS_PROVIDER selects, if
    configured; otherwise logs the message as a simulated send. Returns
    True if a real send succeeded or a simulated send was logged, False
    only on a genuine sending failure."""
    if not _sms_configured:
        logger.info(f"[SIMULATED SMS] To: {phone_number} | Message: {message}")
        return True
    return _SMS_SENDERS[SMS_PROVIDER](phone_number, message)


_SMS_PROVIDER_LABELS = {"celcom": "Celcom Africa", "android_gateway": "Android SMS Gateway"}


def get_sms_diagnostics() -> dict:
    """What the SMS setup looks like right now, for the superadmin test page.
    Contains no credentials."""
    missing = []
    if SMS_PROVIDER == "celcom":
        missing = [name for name, value in (("CELCOM_PARTNER_ID", CELCOM_PARTNER_ID), ("CELCOM_API_KEY", CELCOM_API_KEY), ("CELCOM_SENDER_ID", CELCOM_SENDER_ID)) if not value]
    elif SMS_PROVIDER == "android_gateway":
        missing = [name for name, value in (("ANDROID_GATEWAY_USERNAME", ANDROID_GATEWAY_USERNAME), ("ANDROID_GATEWAY_PASSWORD", ANDROID_GATEWAY_PASSWORD)) if not value]
    return {
        "provider": SMS_PROVIDER,
        "provider_label": _SMS_PROVIDER_LABELS.get(SMS_PROVIDER, SMS_PROVIDER),
        "known_provider": SMS_PROVIDER in _SMS_PROVIDERS_CONFIGURED,
        "configured": _sms_configured,
        "missing": missing,
        "sender_id": CELCOM_SENDER_ID if SMS_PROVIDER == "celcom" else None,
        "last_error": _last_sms_error,
        "last_response": _last_sms_response,
    }


def get_sms_provider_balance():
    """(balance, None) from the SMS provider, or (None, reason). Read-only and
    costs nothing; it also proves the credentials are accepted. The number is
    in the units your provider account shows (Celcom: your bulk credits)."""
    if SMS_PROVIDER != "celcom":
        return None, "Balance check is only available for Celcom."
    if not (CELCOM_PARTNER_ID and CELCOM_API_KEY):
        return None, "Celcom credentials are not set on this server."
    try:
        response = http_requests.post(CELCOM_BALANCE_URL, json={"partnerID": CELCOM_PARTNER_ID, "apikey": CELCOM_API_KEY}, timeout=10)
    except Exception as e:
        return None, _redact(f"{type(e).__name__}: {e}")
    try:
        data = response.json()
    except ValueError:
        data = None
    candidates = []
    if isinstance(data, dict):
        candidates.append(data)
        if isinstance(data.get("responses"), list):
            candidates.extend(x for x in data["responses"] if isinstance(x, dict))
    if 200 <= response.status_code < 300:
        for item in candidates:
            value = _celcom_field(item, ("credit", "credits", "balance", "bulkcredits"))
            try:
                if value is not None and not isinstance(value, bool):
                    return float(str(value).replace(",", "").strip()), None
            except ValueError:
                pass
    for item in candidates:
        code = _celcom_code_of(item)
        if code is not None and code != 200:
            return None, f"Celcom code {code}: {_CELCOM_CODES.get(code, 'unknown')}"
    return None, _redact(f"HTTP {response.status_code}: unexpected reply: {(response.text or '')[:200]}")


# --- Database Setup ---
DATABASE_URL = os.getenv("DATABASE_URL")
if not DATABASE_URL:
    raise ValueError("DATABASE_URL must be set in Render environment variables.")

# Connection pool — reuses a small set of open connections instead of
# opening/closing a new one on every request. Uses ThreadedConnectionPool
# (not SimpleConnectionPool) because FastAPI's sync routes run across
# multiple worker threads. Sized generously for 4-8 schools; adjust via
# env vars if you scale well beyond that.
#
# Created lazily (on first actual use) rather than at import time — so if
# Neon happens to be unreachable at the exact moment the app starts up, the
# app still boots, and the pool just gets created on the first request that
# needs it.
_db_pool = None

def _get_pool():
    global _db_pool
    if _db_pool is None:
        _db_pool = psycopg2_pool.ThreadedConnectionPool(
            int(os.getenv("DB_POOL_MIN_CONN", "2")),
            int(os.getenv("DB_POOL_MAX_CONN", "20")),
            dsn=DATABASE_URL,
        )
    return _db_pool

@contextmanager
def get_db_connection():
    pool = _get_pool()
    conn = None
    last_err = None

    # Actively verify the connection is alive before handing it to a route.
    # A dead-but-not-marked-closed connection is the actual cause of the
    # "SSL SYSCALL error: EOF detected" / "bad record mac" crashes — Neon can
    # silently kill an idle connection at the network layer without psycopg2
    # noticing until the next real query runs. A cheap SELECT 1 here catches
    # that upfront and swaps in a fresh connection instead of crashing the
    # actual request.
    #
    # Retries bumped from 3 to 5, and the catch widened to also include
    # InterfaceError: after Neon suspends an idle compute, EVERY connection
    # the pool is currently holding can go stale at once, not just one —
    # with a pool as small as DB_POOL_MIN_CONN=2, 3 attempts isn't
    # guaranteed to cycle through all of them before a genuinely fresh one
    # gets created. InterfaceError ("connection already closed") is a
    # second, separate exception psycopg2 can raise for a dead connection,
    # depending on exactly when the network drop is noticed — a ping that
    # only caught OperationalError could still hand out a connection that
    # raises InterfaceError instead.
    for _ in range(5):
        candidate = pool.getconn()
        if candidate.closed:
            try:
                pool.putconn(candidate, close=True)
            except psycopg2_pool.PoolError:
                pass
            continue
        try:
            with candidate.cursor() as ping_cur:
                ping_cur.execute("SELECT 1;")
        except (psycopg2.OperationalError, psycopg2.InterfaceError) as ping_err:
            last_err = ping_err
            try:
                pool.putconn(candidate, close=True)
            except psycopg2_pool.PoolError:
                pass
            continue
        conn = candidate
        break

    if conn is None:
        raise last_err or psycopg2.OperationalError("Could not obtain a healthy database connection.")

    try:
        yield conn
    except Exception:
        # If something went wrong mid-transaction, roll back before the
        # connection goes back in the pool so the next borrower doesn't
        # inherit a half-finished transaction. Guard against the connection
        # itself having died during the request (rollback would then raise).
        try:
            if not conn.closed:
                conn.rollback()
        except (psycopg2.InterfaceError, psycopg2.OperationalError):
            pass
        raise
    finally:
        # Never return a dead connection to the pool — that just hands the
        # same crash to the next request. Discard it so the pool opens a
        # fresh one next time it's needed.
        try:
            if conn.closed:
                pool.putconn(conn, close=True)
            else:
                pool.putconn(conn)
        except psycopg2_pool.PoolError:
            pass


def get_current_session_user(request: Request):
    """Looks up the actual logged-in user's role and school_id from the
    database via session_user_id, rather than trusting the session_role /
    session_school_id cookie values directly. Cookies (even httponly ones)
    can be edited client-side via browser dev tools, so authorization
    decisions must never trust their contents — only use session_user_id
    as a lookup key. Returns a dict {id, role, school_id, is_verified} or
    None if there's no valid session.

    Also updates last_active_at for the super admin "who's online now"
    view — throttled to once per 60 seconds per user (checked in the same
    query, via the WHERE clause, rather than a separate read-then-write)
    so this doesn't turn into a write on every single page load across
    the whole app, given this function runs on nearly every authenticated
    request. The lookup above and this update happen in the same
    transaction/connection, not a second one, so this adds no extra
    round-trip in the common case."""
    user_id = request.cookies.get("session_user_id")
    if not user_id:
        return None
    try:
        user_id = int(user_id)
    except ValueError:
        return None
    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT id, role, school_id, is_verified FROM users WHERE id = %s;", (user_id,))
            user = cur.fetchone()
            if user:
                cur.execute(
                    "UPDATE users SET last_active_at = NOW() WHERE id = %s AND (last_active_at IS NULL OR last_active_at < NOW() - INTERVAL '60 seconds');",
                    (user_id,)
                )
                conn.commit()
            return user

def require_school_session(request: Request, school_id: int):
    """Confirms the request belongs to a real, currently valid account tied
    to this school. Returns a redirect Response if unauthenticated, or None
    if OK to proceed."""
    user = get_current_session_user(request)
    if not user:
        return RedirectResponse(url="/login?error=Authentication+required.", status_code=303)
    if user['role'] != 'superadmin' and str(user['school_id']) != str(school_id):
        raise HTTPException(
            status_code=403,
            detail="Access Denied: You do not have privileges for this institution."
        )
    return None

def require_admin_session(request: Request, school_id: int):
    """Like require_school_session, but also blocks staff-role accounts —
    verified from the database, not from a client-supplied cookie value."""
    user = get_current_session_user(request)
    if not user:
        return RedirectResponse(url="/login?error=Authentication+required.", status_code=303)
    if user['role'] != 'superadmin' and str(user['school_id']) != str(school_id):
        raise HTTPException(
            status_code=403,
            detail="Access Denied: You do not have privileges for this institution."
        )
    if user['role'] == 'staff':
        raise HTTPException(
            status_code=403,
            detail="Access Denied: Administrator privileges required for this action."
        )
    return None

def require_admin_pro_session(request: Request, school_id: int):
    """Stricter than require_admin_session — only the Head of
    Institution's own account (role='admin_pro') or the platform
    superadmin pass. A regular 'admin' (e.g. a deputy) is blocked here,
    even though they'd pass require_admin_session fine everywhere else.
    Used specifically for the finance figures a client asked to be
    reserved for the HOI alone: total collected and expenditure."""
    user = get_current_session_user(request)
    if not user:
        return RedirectResponse(url="/login?error=Authentication+required.", status_code=303)
    if user['role'] != 'superadmin' and str(user['school_id']) != str(school_id):
        raise HTTPException(
            status_code=403,
            detail="Access Denied: You do not have privileges for this institution."
        )
    if user['role'] not in ('admin_pro', 'superadmin'):
        raise HTTPException(
            status_code=403,
            detail="Access Denied: This section is reserved for the Head of Institution."
        )
    return None


def with_query_param(base_url: str, key: str, value: str) -> str:
    """Appends a query param to a URL, correctly using '?' or '&' depending
    on whether the URL (e.g. from get_dashboard_url) already has one."""
    sep = "&" if "?" in base_url else "?"
    return f"{base_url}{sep}{key}={value}"

def get_dashboard_url(request: Request, school_id: int) -> str:
    """Returns the correct 'home' dashboard URL for whoever is logged in —
    staff go back to their own portal, admin_pro to their own separate,
    narrow dashboard, neither to the regular admin-only dashboard."""
    user = get_current_session_user(request)
    if user and user['role'] == 'staff':
        return f"/staff/dashboard/{school_id}?user_id={user['id']}"
    if user and user['role'] == 'admin_pro':
        return f"/admin-pro/dashboard/{school_id}"
    return f"/admin/dashboard/{school_id}"

def require_superadmin_session(request: Request):
    """Gates the super admin portal — not tied to any single school_id.
    Verified from the database, not from a client-supplied cookie value."""
    user = get_current_session_user(request)
    if not user or user['role'] != 'superadmin':
        return RedirectResponse(url="/login?error=Authentication+required.", status_code=303)
    return None


# --- Subject ordering / display helpers ---
SUBJECT_DISPLAY_ORDER = {
    'Junior School': ['English', 'Kiswahili', 'Mathematics', 'Integrated science.', 'Creative arts and sports.', 'Social studies', 'Christian religious education', 'Agriculture', 'pretechnical studies.'],
    'Upper Primary': ['English', 'Kiswahili', 'Mathematics', 'Integrated science.', 'Creative arts and sports.', 'Social studies', 'Christian religious education', 'Agriculture'],
    'Lower Primary': ['ENGLISH', 'LUGHA', 'MATHEMATICS', 'INTEGRATED SCIENCE'],
}

SUBJECT_ABBREVIATIONS = {
    'mathematics': 'MAT', 'english': 'ENG', 'kiswahili': 'KIS', 'lugha': 'LUGHA',
    'integrated science.': 'INT/SC', 'integrated science': 'INT/SC',
    'creative arts and sports.': 'CAS', 'creative arts and sports': 'CAS',
    'social studies': 'SST', 'christian religious education': 'C.R.E',
    'agriculture': 'AGRI', 'pretechnical studies.': 'PRE TECH', 'pretechnical studies': 'PRE TECH',
}

def full_student_name(student_row) -> str:
    """Builds 'First Middle Surname' from a student row, correctly handling
    students with no middle name on file (no double-space, no 'None')."""
    parts = [student_row.get('first_name'), student_row.get('middle_name'), student_row.get('last_name')]
    return " ".join(p for p in parts if p)

def sort_subjects_for_display(subjects, education_level):
    """Orders a list of {'id', 'name'} learning-area rows using the canonical
    subject sequence for that education level, so report columns read in a
    familiar order instead of raw alphabetical/DB order."""
    order = SUBJECT_DISPLAY_ORDER.get(education_level, [])
    order_index = {name.lower(): i for i, name in enumerate(order)}
    return sorted(subjects, key=lambda s: (order_index.get(s['name'].lower(), len(order)), s['name']))

def abbreviate_subject(name: str) -> str:
    key = name.strip().lower()
    return SUBJECT_ABBREVIATIONS.get(key, (name[:3].upper() if len(name) >= 3 else name.upper()))
