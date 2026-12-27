"""Signs the login cookies so nobody can type in another person's ID.
Add LAST in main.py:  app.add_middleware(SignedSessionCookies)
Needs the SESSION_SECRET environment variable (32+ random characters)."""
import hashlib
import hmac
import os
import time

DAYS = {"session_user_id": 7, "session_school_id": 7, "session_role": 7, "session_student_id": 30}
SECRET = os.getenv("SESSION_SECRET", "").encode()
if len(SECRET) < 32:  # refuse to start rather than run unprotected
    raise ValueError("Set SESSION_SECRET (32+ random characters) before deploying.")


def _mac(name, value, expires):
    return hmac.new(SECRET, f"{name}|{value}|{expires}".encode(), hashlib.sha256).hexdigest()


def _verify(name, signed):
    try:
        value, expires, mac = signed.rsplit(".", 2)
        if int(expires) > time.time() and hmac.compare_digest(mac.encode(), _mac(name, value, expires).encode()):
            return value
    except ValueError:
        pass
    return None


def _incoming(header):
    kept = []
    for part in header.split(";"):
        name, sep, value = part.strip().partition("=")
        if name in DAYS:
            value = _verify(name, value)
            if value is None:
                continue  # unsigned, altered or expired: treated as logged out
        kept.append(name + sep + value)
    return "; ".join(kept)


def _outgoing(header):
    first, sep, rest = header.partition(";")
    name, _, value = first.partition("=")
    if name in DAYS and value.strip('"'):
        expires = int(time.time()) + DAYS[name] * 86400
        first = f"{name}={value}.{expires}.{_mac(name, value, expires)}"
    return first + sep + rest


class SignedSessionCookies:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        scope = dict(scope, headers=[
            (k, _incoming(v.decode("latin-1")).encode("latin-1") if k == b"cookie" else v)
            for k, v in scope["headers"]])

        async def signed_send(message):
            if message["type"] == "http.response.start":
                message = dict(message, headers=[
                    (k, _outgoing(v.decode("latin-1")).encode("latin-1") if k.lower() == b"set-cookie" else v)
                    for k, v in message.get("headers", [])])
            await send(message)

        await self.app(scope, receive, signed_send)
