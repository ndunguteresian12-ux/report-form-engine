"""Wallet charge for printing lesson plans and records of work, like schemes:
once per teacher, scheme and year. Viewing and editing stay free."""
import re

from fastapi import APIRouter, Request, HTTPException, Form
from fastapi.responses import HTMLResponse, RedirectResponse
from psycopg2.extras import RealDictCursor

import mpesa_routes as mpesa
from shared import (get_db_connection, require_school_session, require_superadmin_session,
                    get_current_session_user, esc)
from schemes_routes import assert_can_edit_scheme_copy

router = APIRouter()
KINDS = {"lessons": "Lesson plans", "record": "Record of work", "notes": "Lesson notes"}


def _ensure(cur):
    cur.execute("""
        CREATE TABLE IF NOT EXISTS document_prices (kind TEXT PRIMARY KEY, amount NUMERIC(10,2) NOT NULL);
        CREATE TABLE IF NOT EXISTS document_unlocks (
            copy_id INTEGER NOT NULL REFERENCES scheme_copies(id) ON DELETE CASCADE,
            user_id INTEGER NOT NULL, kind TEXT NOT NULL, year INTEGER NOT NULL, amount NUMERIC(10,2) NOT NULL,
            unlocked_at TIMESTAMP DEFAULT NOW(), PRIMARY KEY (copy_id, user_id, kind, year));
        CREATE TABLE IF NOT EXISTS free_prints (
            user_id INTEGER NOT NULL, kind TEXT NOT NULL, copy_id INTEGER NOT NULL, PRIMARY KEY (user_id, kind));
    """)


def _price(cur, kind):
    cur.execute("SELECT amount FROM document_prices WHERE kind = %s;", (kind,))
    row = cur.fetchone()
    # Until you set one, the same price as printing a scheme.
    return float(row["amount"] if row else mpesa.get_billing_settings()["scheme_print_amount"])


def _claim_free(cur, user_id, kind, copy_id):
    """One free print of each kind per teacher, ever. The primary key stops a second."""
    cur.execute("INSERT INTO free_prints (user_id, kind, copy_id) VALUES (%s, %s, %s) ON CONFLICT DO NOTHING RETURNING user_id;",
                (user_id, kind, copy_id))
    return cur.fetchone() is not None


def free_first_scheme(copy_id, user_id, school_id, year):
    """True when this print is the teacher's free scheme; records the unlock."""
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            _ensure(cur)
            claimed = _claim_free(cur, user_id, "scheme", copy_id)
            if claimed:
                cur.execute("""INSERT INTO scheme_print_unlocks (copy_id, user_id, school_id, year) VALUES (%s, %s, %s, %s)
                    ON CONFLICT (copy_id, user_id, year) DO NOTHING;""", (copy_id, user_id, school_id, year))
        conn.commit()
    return claimed


def gate(response, kind, copy, viewer, school_id):
    """Swaps Print for Unlock, and blanks the printout, until this teacher has paid."""
    if not mpesa.BILLING_ENFORCED or not viewer or viewer.get("role") != "staff":
        return response
    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            _ensure(cur)
            price = _price(cur, kind)
            cur.execute("SELECT 1 FROM document_unlocks WHERE copy_id = %s AND user_id = %s AND kind = %s AND year = %s;",
                        (copy["id"], viewer["id"], kind, copy["year"]))
            paid = cur.fetchone()
        conn.commit()
    if paid or price <= 0:
        return response
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM free_prints WHERE user_id = %s AND kind = %s;", (viewer["id"], kind))
            label = f"KES {price:,.0f}" if cur.fetchone() else "first one FREE"
    link = f'<a href="/schemes/documents/{school_id}/{copy["id"]}/unlock/{kind}">🔒 Unlock printing ({label})</a>'
    page = re.sub(r'<button type="button" onclick="window\.print\(\)">.*?</button>', lambda m: link, response.body.decode())
    page = page.replace("</head>", "<style>@media print { main { display:none !important; } }</style></head>")
    return HTMLResponse(page)


@router.get("/schemes/documents/{school_id}/{copy_id}/unlock/{kind}", response_class=HTMLResponse)
def unlock_page(school_id: int, copy_id: int, kind: str, request: Request, low: str = ""):
    auth_error = require_school_session(request, school_id)
    if auth_error:
        return auth_error
    if kind not in KINDS:
        raise HTTPException(status_code=404)
    assert_can_edit_scheme_copy(request, school_id, copy_id)
    viewer = get_current_session_user(request)
    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            _ensure(cur)
            price = _price(cur, kind)
            cur.execute("SELECT 1 FROM free_prints WHERE user_id = %s AND kind = %s;", (viewer["id"], kind))
            if not cur.fetchone():
                price = 0
        conn.commit()
    balance = mpesa.get_wallet_balance(viewer["id"])
    short = '<p style="color:#b45309">Not enough in your wallet.</p>' if low or balance < price else ""
    return HTMLResponse(mpesa._page_shell("Unlock", f"""<div class="bg-white p-6 rounded-2xl border space-y-3">
<h2 class="text-lg font-black">Unlock {KINDS[kind]}</h2>
<p class="text-sm">KES {price:,.0f} for this scheme, for the rest of its year. Wallet: KES {balance:,.2f}</p>{short}
<form method="post"><button class="w-full bg-emerald-700 text-white py-3 rounded-xl font-bold">{'Pay from wallet' if price else 'Unlock my free print'}</button></form>
<a href="/staff/wallet/{school_id}" class="block text-center text-emerald-700 font-bold text-sm">Top up wallet</a>
<a href="/schemes/documents/{school_id}/{copy_id}/{kind}" class="block text-center text-slate-500 text-sm">Back</a></div>"""))


@router.post("/schemes/documents/{school_id}/{copy_id}/unlock/{kind}")
def unlock(school_id: int, copy_id: int, kind: str, request: Request):
    auth_error = require_school_session(request, school_id)
    if auth_error:
        return auth_error
    if kind not in KINDS:
        raise HTTPException(status_code=404)
    assert_can_edit_scheme_copy(request, school_id, copy_id)
    viewer = get_current_session_user(request)
    back = f"/schemes/documents/{school_id}/{copy_id}"
    if viewer.get("role") != "staff" or not mpesa.BILLING_ENFORCED:
        return RedirectResponse(f"{back}/{kind}", status_code=303)
    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            _ensure(cur)
            price = _price(cur, kind)
            cur.execute("SELECT year FROM scheme_copies WHERE id = %s AND school_id = %s;", (copy_id, school_id))
            year = cur.fetchone()["year"]
            if _claim_free(cur, viewer["id"], kind, copy_id):
                price = 0
            # Claim the unlock first, so a double tap can never charge twice.
            cur.execute("""INSERT INTO document_unlocks (copy_id, user_id, kind, year, amount) VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT DO NOTHING RETURNING copy_id;""", (copy_id, viewer["id"], kind, year, price))
            if cur.fetchone() and price > 0:
                cur.execute("""UPDATE staff_wallets SET balance = balance - %s, updated_at = NOW()
                    WHERE user_id = %s AND balance >= %s RETURNING balance;""", (price, viewer["id"], price))
                if not cur.fetchone():
                    conn.rollback()
                    return RedirectResponse(f"{back}/unlock/{kind}?low=1", status_code=303)
        conn.commit()
    return RedirectResponse(f"{back}/{kind}", status_code=303)


@router.get("/superadmin/document-prices", response_class=HTMLResponse)
def prices_page(request: Request, saved: str = ""):
    auth_error = require_superadmin_session(request)
    if auth_error:
        return auth_error
    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            _ensure(cur)
            fields = "".join(f'<label class="block text-sm font-bold">{esc(v)} (KES)<input name="{k}" type="number" min="0" '
                             f'value="{_price(cur, k):.0f}" class="w-full border p-2 rounded-lg"></label>' for k, v in KINDS.items())
        conn.commit()
    return HTMLResponse(mpesa._page_shell("Document prices", f"""<form method="post" class="bg-white p-6 rounded-2xl border space-y-3">
<h2 class="text-lg font-black">Lesson plan, record and notes prices</h2><p class="text-sm">0 means free. {'Saved.' if saved else ''}</p>{fields}
<button class="w-full bg-emerald-700 text-white py-3 rounded-xl font-bold">Save</button></form>"""))


@router.post("/superadmin/document-prices")
def save_prices(request: Request, lessons: int = Form(...), record: int = Form(...), notes: int = Form(...)):
    auth_error = require_superadmin_session(request)
    if auth_error:
        return auth_error
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            _ensure(cur)
            for kind, amount in (("lessons", lessons), ("record", record), ("notes", notes)):
                cur.execute("""INSERT INTO document_prices (kind, amount) VALUES (%s, %s)
                    ON CONFLICT (kind) DO UPDATE SET amount = EXCLUDED.amount;""", (kind, max(0, min(amount, 100000))))
        conn.commit()
    return RedirectResponse("/superadmin/document-prices?saved=1", status_code=303)


def has_free_scheme(user_id):
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            _ensure(cur)
            cur.execute("SELECT 1 FROM free_prints WHERE user_id = %s AND kind = 'scheme';", (user_id,))
            free = cur.fetchone() is None
        conn.commit()
    return free
