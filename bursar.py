"""Bursar accounts: finance pages only. Everything else is refused (deny by default)."""
import re

from fastapi import APIRouter, Request, Form
from fastapi.responses import HTMLResponse, RedirectResponse
from psycopg2.extras import RealDictCursor

from shared import get_db_connection, get_password_hash, get_current_session_user, require_admin_session, esc

router = APIRouter()
# The ONLY places a bursar may go. Anything new is closed to them unless added here.
ALLOWED = re.compile(r"^/(payroll/|finance/|api/v1/finance/|billing/|api/v1/billing/|api/v1/auth/|login|logout|static/|forgot-password|help$|reset-password|sw\.js|manifest|favicon|$)")


async def _guard(request, call_next):
    user = get_current_session_user(request) if "session_user_id" in request.cookies else None
    if not user or user.get("role") != "bursar":
        return await call_next(request)
    path, school = request.url.path, user.get("school_id")
    if path.startswith(("/logout", "/login", "/api/v1/auth/", "/static/")):
        return await call_next(request)
    if not user.get("is_verified"):
        return HTMLResponse('<p style="padding:24px">This bursar account has been switched off. <a href="/logout">Log out</a></p>', status_code=403)
    if re.match(r"^/(staff|admin)/dashboard/", path):
        return RedirectResponse(f"/finance/dashboard/{school}", status_code=303)
    if not ALLOWED.match(path):
        return HTMLResponse('<p style="font:16px system-ui;padding:24px">A bursar account can only use Finance. '
                            f'<a href="/finance/dashboard/{school}">Go to Finance</a></p>', status_code=403)
    response = await call_next(request)
    if path.startswith("/finance/dashboard/") and "text/html" in response.headers.get("content-type", ""):
        body = b"".join([c async for c in response.body_iterator]).decode()
        link = f'<a href="/payroll/{school}" style="position:fixed;right:12px;top:12px;z-index:9999;background:#047857;color:#fff;padding:10px 16px;border-radius:20px;font-weight:700">💰 Payroll</a>'
        return HTMLResponse(body.replace("</body>", link + "</body>"), status_code=response.status_code)
    return response


def install_bursar(app):
    app.middleware("http")(_guard)
    app.include_router(router)


def _admin_only(request, school_id):
    auth_error = require_admin_session(request, school_id)
    if auth_error:
        return auth_error
    if get_current_session_user(request).get("role") == "bursar":
        return HTMLResponse("Not allowed.", status_code=403)
    return None


@router.get("/admin/bursars/{school_id}", response_class=HTMLResponse)
def bursars_page(school_id: int, request: Request, msg: str = ""):
    error = _admin_only(request, school_id)
    if error:
        return error
    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT id, full_name, email, is_verified FROM users WHERE school_id = %s AND role = 'bursar' ORDER BY full_name;", (school_id,))
            rows = cur.fetchall()
    people = "".join(
        f'<form method="post" action="/admin/bursars/{school_id}/toggle"><p><b>{esc(r["full_name"])}</b><br>{esc(r["email"])} · '
        f'{"Active" if r["is_verified"] else "Switched off"}</p><input type="hidden" name="user_id" value="{r["id"]}">'
        f'<button>{"Switch off" if r["is_verified"] else "Switch on"}</button></form>' for r in rows) or "<p>No bursar yet.</p>"
    return f"""<!DOCTYPE html><html><head><meta name="viewport" content="width=device-width, initial-scale=1"><title>Elimu Hub | Bursar</title>
<style>body{{font-family:Arial,sans-serif;background:#f1f5f9;margin:0;padding:16px}}main{{max-width:520px;margin:auto}}
form{{background:#fff;border:1px solid #cbd5e1;border-radius:12px;padding:14px;margin-bottom:12px}}
input{{display:block;width:100%;box-sizing:border-box;padding:10px;margin:6px 0}}button{{padding:10px 18px;border:0;border-radius:8px;background:#047857;color:#fff;font-weight:bold}}</style></head>
<body><main><a href="/admin/dashboard/{school_id}">← Back to dashboard</a><h1>Bursar accounts</h1><p><b>{esc(msg)}</b></p>{people}
<form method="post" action="/admin/bursars/{school_id}"><h3>Add a bursar</h3><input name="full_name" placeholder="Full name" required maxlength="100">
<input name="email" type="email" placeholder="Email (used to log in)" required><input name="phone" placeholder="Phone number" maxlength="15">
<input name="password" type="password" placeholder="Temporary password (8+ characters)" required minlength="8" autocomplete="new-password"><button>Create bursar</button></form></main></body></html>"""


@router.post("/admin/bursars/{school_id}")
def add_bursar(school_id: int, request: Request, full_name: str = Form(...), email: str = Form(...),
               password: str = Form(...), phone: str = Form("")):
    error = _admin_only(request, school_id)
    if error:
        return error
    email = email.strip().lower()
    if len(password) < 8:
        return RedirectResponse(f"/admin/bursars/{school_id}?msg=Password+is+too+short", status_code=303)
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            # Never turn an existing account into a bursar.
            cur.execute("SELECT 1 FROM users WHERE lower(email) = %s;", (email,))
            if cur.fetchone():
                return RedirectResponse(f"/admin/bursars/{school_id}?msg=That+email+already+has+an+account", status_code=303)
            cur.execute("""INSERT INTO users (email, password_hash, role, school_id, is_verified, full_name, phone_number)
                VALUES (%s, %s, 'bursar', %s, TRUE, %s, %s);""",
                        (email, get_password_hash(password[:72]), school_id, full_name.strip()[:100], phone.strip()[:15] or None))
        conn.commit()
    return RedirectResponse(f"/admin/bursars/{school_id}?msg=Bursar+created", status_code=303)


@router.post("/admin/bursars/{school_id}/toggle")
def toggle_bursar(school_id: int, request: Request, user_id: int = Form(...)):
    error = _admin_only(request, school_id)
    if error:
        return error
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE users SET is_verified = NOT is_verified WHERE id = %s AND school_id = %s AND role = 'bursar';", (user_id, school_id))
        conn.commit()
    return RedirectResponse(f"/admin/bursars/{school_id}", status_code=303)
