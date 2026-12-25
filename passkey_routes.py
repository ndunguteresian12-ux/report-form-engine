"""
Fingerprint / face login (passkeys) for admins and teachers.
Biometrics never leave the phone: we store only a public key.
Needs PUBLIC_BASE_URL (e.g. https://elimuhub.net); without it the feature is off.
"""
import json
import logging
import os
import secrets
from urllib.parse import urlparse

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from webauthn import (generate_authentication_options, generate_registration_options, options_to_json,
                      verify_authentication_response, verify_registration_response)
from webauthn.helpers import base64url_to_bytes, bytes_to_base64url
from webauthn.helpers.structs import (AuthenticatorSelectionCriteria, PublicKeyCredentialDescriptor,
                                      ResidentKeyRequirement, UserVerificationRequirement)

from shared import (RealDictCursor, esc, get_current_session_user, get_dashboard_url,
                    get_db_connection, verify_password)

logger = logging.getLogger("cbe_engine")
router = APIRouter()

ORIGIN = (os.getenv("PUBLIC_BASE_URL") or "").strip().rstrip("/")
RP_ID = urlparse(ORIGIN).hostname
ROLES = ("admin", "admin_pro", "staff")
FLOW_COOKIE = "eh_passkey"


def bootstrap_passkey_schema():
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS passkeys (
                    credential_id TEXT PRIMARY KEY,
                    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    public_key BYTEA NOT NULL,
                    sign_count BIGINT NOT NULL DEFAULT 0,
                    label TEXT NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );
                CREATE TABLE IF NOT EXISTS passkey_challenges (
                    id TEXT PRIMARY KEY,
                    challenge BYTEA NOT NULL,
                    user_id INTEGER,
                    expires_at TIMESTAMPTZ NOT NULL
                );
                -- A password change also removes that user's fingerprint logins.
                CREATE OR REPLACE FUNCTION drop_passkeys() RETURNS trigger AS $$
                BEGIN
                    DELETE FROM passkeys WHERE user_id = NEW.id;
                    RETURN NEW;
                END $$ LANGUAGE plpgsql;
                DROP TRIGGER IF EXISTS users_password_drops_passkeys ON users;
                CREATE TRIGGER users_password_drops_passkeys AFTER UPDATE OF password_hash ON users
                    FOR EACH ROW WHEN (OLD.password_hash IS DISTINCT FROM NEW.password_hash)
                    EXECUTE FUNCTION drop_passkeys();
            """)
            conn.commit()


def _query(sql, args=(), fetch=None):
    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, args)
            result = cur.fetchone() if fetch == "one" else cur.fetchall() if fetch == "all" else None
            conn.commit()
            return result


def _user(request: Request):
    if not ORIGIN:
        raise HTTPException(status_code=404, detail="Fingerprint login is not set up.")
    user = get_current_session_user(request)
    if not user or user["role"] not in ROLES:
        raise HTTPException(status_code=403, detail="Log in as a school admin or teacher first.")
    return user


def _start(options, user_id=None):
    """Stores the one-time challenge and ties it to this browser."""
    flow = secrets.token_urlsafe(24)
    _query("DELETE FROM passkey_challenges WHERE expires_at < NOW();")
    _query("INSERT INTO passkey_challenges VALUES (%s, %s, %s, NOW() + INTERVAL '5 minutes');",
           (flow, options.challenge, user_id))
    response = JSONResponse(json.loads(options_to_json(options)))
    response.set_cookie(FLOW_COOKIE, flow, max_age=300, httponly=True, samesite="strict",
                        secure=ORIGIN.startswith("https"))
    return response


def _finish(request: Request):
    """Returns the challenge once; it can never be replayed."""
    row = _query("DELETE FROM passkey_challenges WHERE id = %s AND expires_at > NOW() RETURNING challenge, user_id;",
                 (request.cookies.get(FLOW_COOKIE) or "",), "one")
    if not row:
        raise HTTPException(status_code=400, detail="That attempt expired. Try again.")
    return bytes(row["challenge"]), row["user_id"]


@router.post("/api/v1/passkeys/register/options")
def register_options(request: Request, body: dict):
    user = _user(request)
    row = _query("SELECT email, full_name, password_hash FROM users WHERE id = %s;", (user["id"],), "one")
    # Ask for the password so an unattended, logged-in computer can't add a fingerprint.
    failures = f"passkey|{user['id']}"
    recent = _query("SELECT COUNT(*) AS n FROM login_attempts WHERE identifier = %s "
                    "AND attempted_at > NOW() - INTERVAL '15 minutes';", (failures,), "one")
    if recent["n"] >= 5:
        raise HTTPException(status_code=429, detail="Too many attempts. Wait 15 minutes.")
    try:
        ok = verify_password(str(body.get("password", ""))[:72], row["password_hash"])
    except ValueError:
        ok = False
    if not ok:
        _query("INSERT INTO login_attempts (identifier) VALUES (%s);", (failures,))
        raise HTTPException(status_code=400, detail="Wrong password.")
    existing = _query("SELECT credential_id FROM passkeys WHERE user_id = %s;", (user["id"],), "all")
    options = generate_registration_options(
        rp_id=RP_ID, rp_name="Elimu Hub", user_id=str(user["id"]).encode(), user_name=row["email"],
        user_display_name=row["full_name"] or row["email"],
        exclude_credentials=[PublicKeyCredentialDescriptor(id=base64url_to_bytes(r["credential_id"])) for r in existing],
        authenticator_selection=AuthenticatorSelectionCriteria(
            resident_key=ResidentKeyRequirement.REQUIRED,
            user_verification=UserVerificationRequirement.REQUIRED))
    return _start(options, user["id"])


@router.post("/api/v1/passkeys/register/verify")
def register_verify(request: Request, body: dict):
    user = _user(request)
    challenge, owner = _finish(request)
    if owner != user["id"]:
        raise HTTPException(status_code=400, detail="Try again.")
    try:
        result = verify_registration_response(
            credential=body["credential"], expected_challenge=challenge, expected_rp_id=RP_ID,
            expected_origin=ORIGIN, require_user_verification=True)
    except Exception:
        logger.warning("Passkey registration failed for user %s", user["id"], exc_info=True)
        raise HTTPException(status_code=400, detail="Could not set up this phone.")
    label = str(body.get("label") or "My phone").strip()[:40]
    _query("INSERT INTO passkeys (credential_id, user_id, public_key, sign_count, label) VALUES (%s, %s, %s, %s, %s);",
           (bytes_to_base64url(result.credential_id), user["id"], result.credential_public_key,
            result.sign_count, label))
    return {"ok": True}


@router.post("/api/v1/passkeys/login/options")
def login_options():
    if not ORIGIN:
        raise HTTPException(status_code=404, detail="Fingerprint login is not set up.")
    return _start(generate_authentication_options(
        rp_id=RP_ID, user_verification=UserVerificationRequirement.REQUIRED))


@router.post("/api/v1/passkeys/login/verify")
def login_verify(request: Request, body: dict):
    challenge, _ = _finish(request)
    credential = body.get("credential") or {}
    row = _query("""
        SELECT p.credential_id, p.public_key, p.sign_count, u.id, u.role, u.school_id, u.is_verified, s.status
        FROM passkeys p JOIN users u ON u.id = p.user_id LEFT JOIN schools s ON s.id = u.school_id
        WHERE p.credential_id = %s;""", (str(credential.get("id", "")),), "one")
    failed = HTTPException(status_code=401, detail="Fingerprint login failed. Use your password.")
    if not row or row["role"] not in ROLES:
        raise failed
    try:
        result = verify_authentication_response(
            credential=credential, expected_challenge=challenge, expected_rp_id=RP_ID,
            expected_origin=ORIGIN, credential_public_key=bytes(row["public_key"]),
            credential_current_sign_count=row["sign_count"], require_user_verification=True)
    except Exception:
        raise failed
    if (row["status"] or "active") != "active" or (row["role"] == "staff" and not row["is_verified"]):
        raise HTTPException(status_code=403, detail="This account is not active.")
    _query("UPDATE passkeys SET sign_count = %s WHERE credential_id = %s;",
           (result.new_sign_count, row["credential_id"]))
    school = row["school_id"]
    url = {"admin": f"/admin/dashboard/{school}", "admin_pro": f"/admin-pro/dashboard/{school}",
           "staff": f"/staff/dashboard/{school}?user_id={row['id']}"}[row["role"]]
    response = JSONResponse({"url": url})
    response.set_cookie("session_user_id", str(row["id"]))  # security.py swaps this for a real session
    return response


@router.post("/api/v1/passkeys/delete")
def delete_passkey(request: Request, body: dict):
    user = _user(request)
    _query("DELETE FROM passkeys WHERE credential_id = %s AND user_id = %s;",
           (str(body.get("id", "")), user["id"]))
    return {"ok": True}


JS = r"""
const dec = s => Uint8Array.from(atob(s.replace(/-/g,'+').replace(/_/g,'/')), c => c.charCodeAt(0));
const enc = b => btoa(String.fromCharCode(...new Uint8Array(b))).replace(/\+/g,'-').replace(/\//g,'_').replace(/=/g,'');
async function post(url, data) {
  const r = await fetch(url, {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(data||{})});
  const j = await r.json().catch(() => null);
  if (!r.ok) throw new Error((j && j.detail) || 'Could not complete that. Please try again.');
  return j;
}
function pack(c) {
  const response = {};
  for (const k of ['clientDataJSON','attestationObject','authenticatorData','signature','userHandle'])
    if (c.response[k]) response[k] = enc(c.response[k]);
  return {id:c.id, rawId:enc(c.rawId), type:c.type, response};
}
async function passkeyLogin() {
  try {
    const o = await post('/api/v1/passkeys/login/options');
    o.challenge = dec(o.challenge);
    const c = await navigator.credentials.get({publicKey:o});
    location.href = (await post('/api/v1/passkeys/login/verify', {credential:pack(c)})).url;
  } catch (e) { document.getElementById('pk-msg').textContent = e.message; }
}
async function passkeyAdd() {
  try {
    const o = await post('/api/v1/passkeys/register/options', {password:document.getElementById('pk-pass').value});
    o.challenge = dec(o.challenge); o.user.id = dec(o.user.id);
    (o.excludeCredentials || []).forEach(x => x.id = dec(x.id));
    const c = await navigator.credentials.create({publicKey:o});
    await post('/api/v1/passkeys/register/verify', {credential:pack(c), label:document.getElementById('pk-label').value});
    location.reload();
  } catch (e) { document.getElementById('pk-msg').textContent = e.message; }
}
async function passkeyRemove(id) { await post('/api/v1/passkeys/delete', {id}); location.reload(); }
"""


def login_button_html() -> str:
    if not ORIGIN:
        return ""
    return ("<button type='button' onclick='passkeyLogin()' style='width:100%;margin-top:12px;padding:12px;"
            "border:2px solid #047857;border-radius:8px;color:#047857;font-weight:700'>Log in with fingerprint or face</button>"
            "<p id='pk-msg' role='alert' style='font-size:12px;color:#b91c1c;margin-top:8px'></p>"
            f"<script>{JS}</script>")


@router.get("/passkeys", response_class=HTMLResponse)
def manage_page(request: Request):
    if not get_current_session_user(request):
        return RedirectResponse(url="/login", status_code=303)
    user = _user(request)
    keys = _query("SELECT credential_id, label, created_at FROM passkeys WHERE user_id = %s ORDER BY created_at;",
                  (user["id"],), "all")
    rows = "".join(
        f"<li style='display:flex;justify-content:space-between;padding:10px 0;border-top:1px solid #e2e8f0'>"
        f"<span>{esc(k['label'])}, added {k['created_at']:%d %b %Y}</span>"
        f"<button onclick=\"passkeyRemove('{esc(k['credential_id'])}')\" style='color:#be123c;font-weight:700'>Remove</button></li>"
        for k in keys) or "<li>No phones set up yet.</li>"
    field = "width:100%;box-sizing:border-box;padding:12px;margin:6px 0 12px;border:1px solid #cbd5e1;border-radius:8px"
    return f"""<!DOCTYPE html><html><head><meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Elimu Hub | Fingerprint login</title></head>
    <body style="font-family:system-ui,sans-serif;max-width:420px;margin:0 auto;padding:24px;color:#16243a">
    <h1 style="font-size:22px">Fingerprint or face login</h1>
    <p>Set this up only on your own phone. Anyone who can unlock the phone can log in as you.</p>
    <label>Your password<input id="pk-pass" type="password" style="{field}"></label>
    <label>Name for this phone<input id="pk-label" maxlength="40" value="My phone" style="{field}"></label>
    <button onclick="passkeyAdd()" style="width:100%;padding:13px;background:#047857;color:#fff;border:0;border-radius:8px;font-weight:700">Set up this phone</button>
    <p id="pk-msg" role="alert" style="color:#b91c1c"></p>
    <h2 style="font-size:16px">Your phones</h2><ul style="list-style:none;padding:0">{rows}</ul>
    <p><a href="{get_dashboard_url(request, user['school_id'])}">Back to dashboard</a></p>
    <script>{JS}</script></body></html>"""
