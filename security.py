"""
Security layer for Elimu Hub.

1. Server-side sessions. The browser only holds a random token; the user id,
   role and school are looked up in the database on every request. Cookies
   typed in by the client are thrown away, so existing route code that reads
   session_user_id / session_school_id keeps working but can trust them.
2. Rate limits on the public forms.

Install in main.py:   install_security(app)   (after the users table exists)
"""
import hashlib
import logging
import os
import secrets
import urllib.parse
from http.cookies import SimpleCookie

from starlette.concurrency import run_in_threadpool
from starlette.responses import PlainTextResponse

from shared import get_db_connection

logger = logging.getLogger("cbe_engine")

COOKIE = "eh_session"
SESSION_HOURS = 12
LEGACY = ("session_user_id", "session_role", "session_school_id", "session_student_id")
STUDENT_COOKIE = "eh_student"
STUDENT_SESSION_DAYS = 7

# path: (window in minutes, max per IP, max per account or None)
LIMITS = {
    "/api/v1/auth/login":                  (15, 60, None),  # per-email limit already in the route
    "/api/v1/auth/reset-password":         (15, 20, 5),
    "/api/v1/auth/forgot-password":        (60, 10, 3),
    "/api/v1/schools/verify-email":        (15, 20, 5),
    "/api/v1/schools/resend-verification": (60, 10, 3),
    "/api/v1/tenant/register":             (60, 3, None),
    "/api/v1/student/login":               (15, 60, 8),
    "/api/v1/passkeys/login/options":     (15, 60, None),
    "/api/v1/passkeys/login/verify":      (15, 60, None),
}
# Form field that identifies the account (default: email).
ACCOUNT_FIELD = {"/api/v1/student/login": "phone"}
MAX_FORM_BYTES = 16 * 1024


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def bootstrap_security_schema():
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS user_sessions (
                    token_hash TEXT PRIMARY KEY,
                    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    expires_at TIMESTAMPTZ NOT NULL
                );
                CREATE TABLE IF NOT EXISTS student_sessions (
                    token_hash TEXT PRIMARY KEY,
                    student_id INTEGER NOT NULL REFERENCES students(id) ON DELETE CASCADE,
                    expires_at TIMESTAMPTZ NOT NULL
                );
                CREATE TABLE IF NOT EXISTS rate_events (
                    bucket TEXT NOT NULL,
                    happened_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );
                CREATE INDEX IF NOT EXISTS rate_events_idx ON rate_events (bucket, happened_at);

                -- Any password change, from any screen, ends that user's sessions.
                CREATE OR REPLACE FUNCTION drop_user_sessions() RETURNS trigger AS $$
                BEGIN
                    DELETE FROM user_sessions WHERE user_id = NEW.id;
                    RETURN NEW;
                END $$ LANGUAGE plpgsql;
                DROP TRIGGER IF EXISTS users_password_changed ON users;
                CREATE TRIGGER users_password_changed AFTER UPDATE OF password_hash ON users
                    FOR EACH ROW WHEN (OLD.password_hash IS DISTINCT FROM NEW.password_hash)
                    EXECUTE FUNCTION drop_user_sessions();

                -- Changing a parent's number ends that learner's sessions.
                CREATE OR REPLACE FUNCTION drop_student_sessions() RETURNS trigger AS $$
                BEGIN
                    DELETE FROM student_sessions WHERE student_id = NEW.id;
                    RETURN NEW;
                END $$ LANGUAGE plpgsql;
                DROP TRIGGER IF EXISTS students_phone_changed ON students;
                CREATE TRIGGER students_phone_changed AFTER UPDATE OF mother_phone, father_phone ON students
                    FOR EACH ROW WHEN (OLD.mother_phone IS DISTINCT FROM NEW.mother_phone
                                    OR OLD.father_phone IS DISTINCT FROM NEW.father_phone)
                    EXECUTE FUNCTION drop_student_sessions();
            """)
            conn.commit()


def _lookup(token: str):
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT u.id, u.role, u.school_id
                FROM user_sessions s
                JOIN users u ON u.id = s.user_id
                LEFT JOIN schools sc ON sc.id = u.school_id
                WHERE s.token_hash = %s AND s.expires_at > NOW()
                  AND (u.role = 'superadmin' OR COALESCE(sc.status, 'active') = 'active')
                  AND (u.role <> 'staff' OR u.is_verified);
            """, (_hash(token),))
            return cur.fetchone()


def _create(user_id: int) -> str:
    token = secrets.token_urlsafe(32)
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM user_sessions WHERE expires_at < NOW();")
            cur.execute(
                "INSERT INTO user_sessions (token_hash, user_id, expires_at) "
                "VALUES (%s, %s, NOW() + make_interval(hours => %s));",
                (_hash(token), user_id, SESSION_HOURS))
            conn.commit()
    return token


def _delete(token: str):
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM user_sessions WHERE token_hash = %s;", (_hash(token),))
            conn.commit()


def _student_lookup(token: str):
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT s.student_id FROM student_sessions s
                JOIN students st ON st.id = s.student_id
                LEFT JOIN schools sc ON sc.id = st.school_id
                WHERE s.token_hash = %s AND s.expires_at > NOW()
                  AND COALESCE(sc.status, 'active') = 'active';
            """, (_hash(token),))
            row = cur.fetchone()
            return row[0] if row else None


def _student_create(student_id: int) -> str:
    token = secrets.token_urlsafe(32)
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM student_sessions WHERE expires_at < NOW();")
            cur.execute(
                "INSERT INTO student_sessions (token_hash, student_id, expires_at) "
                "VALUES (%s, %s, NOW() + make_interval(days => %s));",
                (_hash(token), student_id, STUDENT_SESSION_DAYS))
            conn.commit()
    return token


def _student_delete(token: str):
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM student_sessions WHERE token_hash = %s;", (_hash(token),))
            conn.commit()


def _over_limit(bucket: str, minutes: int, maximum: int) -> bool:
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            # Lock per bucket so parallel requests cannot all slip under the limit.
            cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s));", (bucket,))
            cur.execute("DELETE FROM rate_events WHERE happened_at < NOW() - INTERVAL '1 day';")
            cur.execute(
                "SELECT COUNT(*) FROM rate_events WHERE bucket = %s "
                "AND happened_at > NOW() - make_interval(mins => %s);", (bucket, minutes))
            over = cur.fetchone()[0] >= maximum
            if not over:
                cur.execute("INSERT INTO rate_events (bucket) VALUES (%s);", (bucket,))
            conn.commit()
            return over


class SecurityMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        headers = {k.decode("latin-1"): v.decode("latin-1") for k, v in scope["headers"]}
        path = scope["path"].rstrip("/") or "/"

        if scope["method"] == "POST" and path in LIMITS:
            receive, blocked = await self._limit(scope, receive, headers, path)
            if blocked:
                response = PlainTextResponse("Too many attempts. Please try again later.", status_code=429)
                return await response(scope, receive, send)

        # Parse the cookie header by hand: keep other cookies, drop ours.
        cookies, token, student_token = [], None, None
        for name, value in scope["headers"]:
            if name != b"cookie":
                continue
            for part in value.decode("latin-1").split(";"):
                key, _, val = part.strip().partition("=")
                if key == COOKIE:
                    token = val
                elif key == STUDENT_COOKIE:
                    student_token = val
                elif key and key not in LEGACY:
                    cookies.append(f"{key}={val}")

        if token and not path.startswith(("/static", "/uploads")):
            if path == "/logout":
                await run_in_threadpool(_delete, token)
            else:
                user = await run_in_threadpool(_lookup, token)
                if user:
                    uid, role, school_id = user
                    cookies += [f"session_user_id={uid}", f"session_role={role}",
                                f"session_school_id={school_id or 0}"]

        if student_token and not path.startswith(("/static", "/uploads")):
            if path == "/student/logout":
                await run_in_threadpool(_student_delete, student_token)
            else:
                student_id = await run_in_threadpool(_student_lookup, student_token)
                if student_id:
                    cookies.append(f"session_student_id={student_id}")

        new_headers = [(k, v) for k, v in scope["headers"] if k != b"cookie"]
        if cookies:
            new_headers.append((b"cookie", "; ".join(cookies).encode("latin-1")))
        scope = dict(scope, headers=new_headers)

        secure = (os.getenv("COOKIE_SECURE", "").lower() == "true"
                  or headers.get("x-forwarded-proto", "").startswith("https"))

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                out, login_id, student_login = [], None, None
                for name, value in message["headers"]:
                    if name.lower() == b"set-cookie":
                        jar = SimpleCookie()
                        jar.load(value.decode("latin-1"))
                        key = next(iter(jar), "")
                        if key in LEGACY:
                            if key == "session_user_id" and jar[key].value.isdigit():
                                login_id = int(jar[key].value)
                            # Only the password-checked login may start a learner session.
                            if (key == "session_student_id" and jar[key].value.isdigit()
                                    and path == "/api/v1/student/login"):
                                student_login = int(jar[key].value)
                            continue  # never send the old cookies to the browser
                    out.append((name, value))
                flags = "Path=/; HttpOnly; SameSite=Lax" + ("; Secure" if secure else "")
                if login_id is not None:
                    new_token = await run_in_threadpool(_create, login_id)
                    out.append((b"set-cookie",
                                f"{COOKIE}={new_token}; Max-Age={SESSION_HOURS * 3600}; {flags}".encode()))
                elif path == "/logout":
                    out.append((b"set-cookie", f"{COOKIE}=; Max-Age=0; {flags}".encode()))
                if student_login is not None:
                    new_token = await run_in_threadpool(_student_create, student_login)
                    out.append((b"set-cookie",
                                f"{STUDENT_COOKIE}={new_token}; Max-Age={STUDENT_SESSION_DAYS * 86400}; {flags}".encode()))
                elif path == "/student/logout":
                    out.append((b"set-cookie", f"{STUDENT_COOKIE}=; Max-Age=0; {flags}".encode()))
                message = dict(message, headers=out)
            await send(message)

        await self.app(scope, receive, send_wrapper)

    async def _limit(self, scope, receive, headers, path):
        minutes, per_ip, per_email = LIMITS[path]
        ip = (headers.get("cf-connecting-ip")
              or headers.get("x-forwarded-for", "").split(",")[0].strip()
              or (scope.get("client") or ("unknown",))[0])
        if await run_in_threadpool(_over_limit, f"{path}|ip|{ip}", minutes, per_ip):
            logger.warning("Rate limit (IP %s) on %s", ip, path)
            return receive, True
        if per_email is None:
            return receive, False

        # Read the (small) form to get the account, then replay it to the route.
        # These forms are url-encoded; anything else or oversized is refused.
        if not headers.get("content-type", "").startswith("application/x-www-form-urlencoded"):
            return receive, True
        body, more = b"", True
        while more:
            message = await receive()
            body += message.get("body", b"")
            more = message.get("more_body", False)
            if len(body) > MAX_FORM_BYTES:
                return receive, True
        field = ACCOUNT_FIELD.get(path, "email")
        values = urllib.parse.parse_qs(body.decode("utf-8", "replace")).get(field, [""])
        account = values[-1].strip().lower()   # the route also takes the last value
        blocked = await run_in_threadpool(_over_limit, f"{path}|{field}|{account}", minutes, per_email)

        replayed = False

        async def replay():
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        return replay, blocked


def install_security(app):
    bootstrap_security_schema()
    app.add_middleware(SecurityMiddleware)
