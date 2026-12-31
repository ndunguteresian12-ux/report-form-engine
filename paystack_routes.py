"""
paystack_routes.py — Paystack collections for Elimu Hub (Kenya, KES).

Runs ALONGSIDE the Safaricom (Daraja) and Equity (Jenga) modules, for the same
three payments: school subscription, SMS credit and staff wallet top-up (which
pays for scheme of work downloads). Like them, it only COLLECTS money.

Two ways to pay
  /billing/paystack/{school}/mpesa     M-Pesa STK prompt on the payer's phone
                                       (Charge API, provider "mpesa"); ref PSM...
  /billing/paystack/{school}/checkout  Paystack's hosted page: card, M-Pesa and
                                       whatever else is enabled on your account; ref PSC...

How money is credited (the safe part)
  Money is credited ONLY after the server asks Paystack "did this reference
  succeed, for this exact amount, in KES?" (GET /transaction/verify). Nothing a
  browser sends, and nothing in a webhook body, is trusted by itself. The
  question is asked when Paystack's signed webhook arrives, when the payer comes
  back from checkout, and while the status page waits, so one lost webhook never
  leaves a paid school waiting. A payment can only be applied once.

Environment variables (Render):
    PAYSTACK_ENABLED          "true" to switch on (default: off)
    PAYSTACK_SECRET_KEY       sk_test_... or sk_live_... from the Paystack dashboard
    PAYSTACK_TEST_SCHOOL_IDS  with a TEST key only: comma-separated school ids that see
                              the Paystack buttons. Everyone else sees nothing.
    PUBLIC_BASE_URL           e.g. https://elimuhub.net

Paystack dashboard: Settings > API Keys & Webhooks. Paste this module's webhook
address (shown on /superadmin/billing/paystack) into the TEST and LIVE webhook URL
fields. Test and live are separate and each needs its own URL.
"""

import os
import re
import hmac
import json
import math
import time
import hashlib
import logging
import secrets
from urllib.parse import urlparse

import requests
from fastapi import APIRouter, Request, HTTPException, Form
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse
from starlette.concurrency import run_in_threadpool

import mpesa_routes as billing
from shared import (
    esc, get_db_connection, RealDictCursor, require_school_session, require_admin_session,
    require_superadmin_session, get_current_session_user,
)

router = APIRouter()
logger = logging.getLogger(__name__)


def _env(name: str, default: str = "") -> str:
    return (os.getenv(name) or default).strip()


PAYSTACK_API = "https://api.paystack.co"
PAYSTACK_ENABLED = _env("PAYSTACK_ENABLED").lower() == "true"
PAYSTACK_SECRET_KEY = _env("PAYSTACK_SECRET_KEY")
KEY_VALID = PAYSTACK_SECRET_KEY.startswith(("sk_test_", "sk_live_"))
IS_LIVE = PAYSTACK_SECRET_KEY.startswith("sk_live_")
PAYSTACK_TEST_SCHOOL_IDS = {int(x) for x in re.findall(r"\d+", _env("PAYSTACK_TEST_SCHOOL_IDS"))}

REF_RE = re.compile(r"PS[MC][0-9A-F]{16}")
# How long an STK prompt may stay unanswered before we call it failed (Paystack
# gives the customer 180 seconds).
STK_GIVE_UP_AFTER = 300
_pending_since: dict = {}
_last_checked: dict = {}


def _public_base_url() -> str:
    if billing.PUBLIC_BASE_URL:
        return billing.PUBLIC_BASE_URL
    m = re.match(r"^(https?://[^/]+)", billing.MPESA_CALLBACK_URL or "")
    return m.group(1) if m else ""


def _configured() -> bool:
    return bool(PAYSTACK_ENABLED and KEY_VALID and _public_base_url())


def paystack_available(school_id: int) -> bool:
    """Who may see and use Paystack. With a TEST key it is limited to your test
    schools, so test money can never unlock anything for a real school."""
    if not _configured():
        return False
    if IS_LIVE:
        return billing.BILLING_ENFORCED
    return school_id in PAYSTACK_TEST_SCHOOL_IDS


def _headers() -> dict:
    return {"Authorization": f"Bearer {PAYSTACK_SECRET_KEY}", "Content-Type": "application/json"}


# ---------------------------------------------------------------- setup

def bootstrap_paystack():
    """Creates the event log table. Never raises: a failure only disables the log."""
    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS paystack_event_log (
                        id SERIAL PRIMARY KEY,
                        event VARCHAR(80),
                        reference VARCHAR(100),
                        outcome VARCHAR(120) NOT NULL,
                        payload TEXT,
                        created_at TIMESTAMP NOT NULL DEFAULT NOW()
                    );
                """)
                conn.commit()
    except Exception:
        logger.exception("Paystack setup failed; the event log is unavailable but payments are unaffected.")


def _log_event(event: str, reference: str, outcome: str, payload: str = ""):
    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("INSERT INTO paystack_event_log (event, reference, outcome, payload) VALUES (%s, %s, %s, %s);",
                            ((event or "")[:80], (reference or "")[:100], (outcome or "")[:120], (payload or "")[:6000]))
                conn.commit()
    except Exception:
        logger.exception("Could not write the Paystack event log.")


# ---------------------------------------------------------------- the pay form

def paystack_form_html(school_id: int, purpose: str, viewer: dict, quotes: dict = None,
                       default_amount: int = 100, min_amount: int = 1) -> str:
    """The Paystack form shown under the other payment options, or '' when it
    isn't available to this school."""
    if not paystack_available(school_id):
        return ""
    if purpose == "subscription":
        options = "".join(
            f'<option value="{key}">{esc(billing.SUBSCRIPTION_PLAN_LABELS[key])} — KES {q["amount"]:,.0f}</option>'
            for key, q in (quotes or {}).items() if q["amount"] >= 1)
        if not options:
            return ""
        what = f'<select name="plan" class="w-full p-2.5 border rounded-lg bg-white text-sm">{options}</select>'
    else:
        what = (f'<input type="number" name="amount" value="{int(default_amount)}" min="{int(min_amount)}" '
                f'max="150000" step="1" required class="w-full p-2.5 border rounded-lg bg-white text-sm">')
    try:
        from jenga_routes import jenga_available
        other_online = billing.DARAJA_ENABLED or jenga_available(school_id)
    except Exception:
        other_online = billing.DARAJA_ENABLED
    heading = "Or pay with Paystack" if other_online else "Pay online"
    test_note = "" if IS_LIVE else "<p class='text-[11px] text-amber-700 font-bold'>TEST MODE — visible to test schools only.</p>"
    phone = esc((viewer or {}).get("phone_number") or "")
    base = f"/billing/paystack/{school_id}"
    return f"""
        <div class="border-t pt-3 mt-3 space-y-3">
            <h3 class="font-black text-slate-800 text-sm">{heading}</h3>
            <p class="text-xs text-slate-500">M-Pesa prompt on your phone, or card on Paystack's secure page.</p>
            {test_note}
            <form method="post" action="{base}/mpesa" class="space-y-3">
                <input type="hidden" name="purpose" value="{purpose}">
                {what}
                <input type="tel" name="phone_number" placeholder="M-Pesa phone number, e.g. 07XXXXXXXX" value="{phone}" required class="w-full p-2.5 border rounded-lg bg-white text-sm">
                <button type="submit" class="w-full bg-emerald-600 hover:bg-emerald-700 text-white py-2.5 rounded-xl text-sm font-bold transition">📲 Pay with M-Pesa (prompt on my phone)</button>
                <button type="submit" formaction="{base}/checkout" formnovalidate class="w-full bg-sky-700 hover:bg-sky-800 text-white py-2.5 rounded-xl text-sm font-bold transition">💳 Card or other options</button>
            </form>
        </div>
    """


def _error_page(message: str, technical: str = ""):
    # Paystack's own reason is shown only in TEST mode (which only test schools can reach),
    # so you can see what to fix. Real schools always get the plain message.
    tech_html = (f"<p class='text-xs bg-amber-50 border border-amber-200 text-amber-900 rounded-lg px-3 py-2 break-words'>"
                 f"<b>Test mode detail:</b> {esc(technical)}</p>") if (technical and not IS_LIVE) else ""
    return HTMLResponse(billing._page_shell("Payment Error", f"""
        <div class="bg-white p-6 rounded-2xl border shadow-xs space-y-3">
            <h2 class="text-lg font-black text-slate-800">Couldn't start the payment</h2>
            <p class="text-sm text-slate-500">{esc(message)}</p>
            {tech_html}
            <p class="text-xs text-slate-400">Press your browser's Back button to try again.</p>
        </div>
    """))


# ---------------------------------------------------------------- starting a payment

def _prepare(request: Request, school_id: int, purpose: str, phone_number: str, plan, amount, need_phone: bool = True):
    """Checks shared by both Paystack buttons. Returns a dict, or a response to send back."""
    if purpose not in ("subscription", "sms_topup", "wallet_topup"):
        raise HTTPException(status_code=400, detail="Unknown payment type.")
    check = require_school_session if purpose == "wallet_topup" else require_admin_session
    auth_error = check(request, school_id)
    if auth_error:
        return auth_error
    viewer = get_current_session_user(request)
    if not viewer:
        raise HTTPException(status_code=401, detail="Not logged in.")
    if not paystack_available(school_id):
        raise HTTPException(status_code=403, detail="Paystack payments aren't live yet.")

    msisdn = billing._normalize_msisdn(phone_number) if phone_number else ""
    if len(msisdn) != 12:
        if not need_phone:
            msisdn = ""
        else:
            raise HTTPException(status_code=400, detail="Enter a valid phone number, e.g. 07XXXXXXXX.")

    students = rate = None
    if purpose == "subscription":
        if plan not in billing.SUBSCRIPTION_PLAN_DAYS:
            raise HTTPException(status_code=400, detail="Unknown plan.")
        # The price is always worked out on the server, never taken from the browser.
        quote = billing.get_subscription_quotes(school_id)[plan]
        total = quote["amount"]
        if total < 1:
            raise HTTPException(status_code=400, detail="Subscription pricing isn't set up for this school yet.")
        total = int(math.ceil(total))
        if quote["mode"] == "per_student":
            students, rate = quote["students"], quote["rate"]
        reference_id = billing.SUBSCRIPTION_PLAN_DAYS[plan]
        description = "Elimu Hub subscription"
    else:
        minimum = billing.SMS_TOPUP_MIN if purpose == "sms_topup" else 1
        if amount is None or not math.isfinite(amount) or amount != int(amount) or not minimum <= amount <= 150000:
            raise HTTPException(status_code=400, detail=f"Enter a whole number of shillings from {minimum} to 150,000.")
        total = int(amount)
        reference_id = school_id if purpose == "sms_topup" else viewer["id"]
        description = "SMS credit" if purpose == "sms_topup" else "Wallet top-up"
    return dict(viewer=viewer, msisdn=msisdn, total=total, reference_id=reference_id, students=students,
                rate=rate, description=description, school_id=school_id, purpose=purpose)


def _save_pending(p: dict, ref: str):
    """Saved BEFORE the payer is sent to pay, so a fast confirmation can never
    arrive for an order we don't know about."""
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO mpesa_transactions (school_id, initiated_by_user_id, purpose, reference_id, amount,
                    phone_number, account_reference, checkout_request_id, student_count, unit_rate, provider)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'paystack');
            """, (p["school_id"], p["viewer"]["id"], p["purpose"], p["reference_id"], p["total"], p["msisdn"],
                  ref, ref, p["students"], p["rate"]))
            conn.commit()


def _mark_failed(ref: str, note: str):
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE mpesa_transactions SET status = 'failed', result_desc = %s, updated_at = NOW()
                WHERE checkout_request_id = %s AND provider = 'paystack' AND status = 'pending';
            """, ((note or "")[:200], ref))
            conn.commit()


def _email_for(p: dict) -> str:
    return (p["viewer"].get("email") or billing.RECEIPT_EMAIL or "billing@elimuhub.net").strip()


def _metadata(p: dict, ref: str) -> dict:
    return {"app": "elimu-hub", "school_id": p["school_id"], "purpose": p["purpose"], "order": ref}


@router.post("/billing/paystack/{school_id}/mpesa")
async def paystack_mpesa(school_id: int, request: Request, purpose: str = Form(...), phone_number: str = Form(...),
                         plan: str = Form(None), amount: float = Form(None)):
    """Sends an M-Pesa STK prompt to the payer's phone."""
    p = _prepare(request, school_id, purpose, phone_number, plan, amount)
    if not isinstance(p, dict):
        return p
    ref = "PSM" + secrets.token_hex(8).upper()
    await run_in_threadpool(_save_pending, p, ref)

    detail, accepted = "", False
    try:
        body = {"email": _email_for(p), "amount": p["total"] * 100, "currency": "KES", "reference": ref,
                "mobile_money": {"phone": "+" + p["msisdn"], "provider": "mpesa"},
                "metadata": _metadata(p, ref)}
        resp = await run_in_threadpool(lambda: requests.post(f"{PAYSTACK_API}/charge", headers=_headers(), json=body, timeout=30))
        try:
            data = resp.json()
        except ValueError:
            data = {}
        inner = data.get("data") or {}
        accepted = resp.status_code == 200 and data.get("status") is True and inner.get("status") != "failed"
        if not accepted:
            reason = inner.get("gateway_response") or inner.get("message") or inner.get("display_text") or data.get("message") or resp.text
            detail = f"HTTP {resp.status_code}: {str(reason)[:200]}"
    except Exception as exc:
        logger.exception("Paystack M-Pesa charge failed for school %s", school_id)
        detail = f"Could not reach Paystack: {type(exc).__name__}"

    if not accepted:
        logger.error("Paystack M-Pesa prompt rejected for %s: %s", ref, detail)
        await run_in_threadpool(_mark_failed, ref, f"Prompt not sent. {detail}")
        return _error_page("We couldn't send the M-Pesa prompt to your phone. Please check the number and try again, or use another payment option.", detail)
    return RedirectResponse(url=f"/billing/status/{ref}", status_code=303)


@router.post("/billing/paystack/{school_id}/checkout")
async def paystack_checkout(school_id: int, request: Request, purpose: str = Form(...), phone_number: str = Form(""),
                            plan: str = Form(None), amount: float = Form(None)):
    """Sends the payer to Paystack's hosted page (card, M-Pesa, other enabled channels)."""
    p = _prepare(request, school_id, purpose, phone_number, plan, amount, need_phone=False)
    if not isinstance(p, dict):
        return p
    ref = "PSC" + secrets.token_hex(8).upper()
    await run_in_threadpool(_save_pending, p, ref)

    detail, url = "", ""
    try:
        body = {"email": _email_for(p), "amount": p["total"] * 100, "currency": "KES", "reference": ref,
                "callback_url": f"{_public_base_url()}/billing/paystack/return", "metadata": _metadata(p, ref)}
        resp = await run_in_threadpool(lambda: requests.post(f"{PAYSTACK_API}/transaction/initialize", headers=_headers(), json=body, timeout=30))
        try:
            data = resp.json()
        except ValueError:
            data = {}
        url = str((data.get("data") or {}).get("authorization_url") or "")
        host = (urlparse(url).hostname or "").lower()
        if not (resp.status_code == 200 and data.get("status") is True and url.startswith("https://")
                and (host == "paystack.com" or host.endswith(".paystack.com"))):
            url = ""
            detail = f"HTTP {resp.status_code}: {str(data.get('message') or resp.text)[:150]}"
    except Exception as exc:
        logger.exception("Paystack checkout could not be started for school %s", school_id)
        detail = f"Could not reach Paystack: {type(exc).__name__}"

    if not url:
        logger.error("Paystack checkout rejected for %s: %s", ref, detail)
        await run_in_threadpool(_mark_failed, ref, f"Checkout not opened. {detail}")
        return _error_page("We couldn't open the payment page. Please try again, or use another payment option.", detail)
    return RedirectResponse(url=url, status_code=303)


@router.get("/billing/paystack/return")
def paystack_return(reference: str = "", trxref: str = ""):
    """Where Paystack sends the browser afterwards. It credits nothing by itself:
    it asks Paystack to confirm the payment, then shows the status page."""
    ref = (reference or trxref or "").strip()
    if not REF_RE.fullmatch(ref):
        raise HTTPException(status_code=404, detail="Unknown payment.")
    try:
        settle_reference(ref, "return")
    except Exception:
        logger.exception("Paystack return check failed for %s", ref)
    return RedirectResponse(url=f"/billing/status/{ref}", status_code=303)


# ---------------------------------------------------------------- verifying and crediting

def _verify(reference: str):
    """Asks Paystack about one reference. Returns its data dict, or None when
    Paystack has no such transaction yet (404). Raises on any other failure."""
    resp = requests.get(f"{PAYSTACK_API}/transaction/verify/{reference}", headers=_headers(), timeout=20)
    if resp.status_code == 404:
        return None
    resp.raise_for_status()
    body = resp.json()
    if body.get("status") is not True:
        return None
    data = body.get("data") or {}
    if str(data.get("reference") or "") != reference:
        raise ValueError("Paystack answered about a different reference.")
    return data


def settle_reference(reference: str, source: str = "") -> str:
    """Confirms one Paystack payment with Paystack and, only if it really
    succeeded for the right amount, credits it exactly once. Returns a short
    outcome word. Safe to call as often as you like, from anywhere."""
    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT * FROM mpesa_transactions WHERE checkout_request_id = %s AND provider = 'paystack';", (reference,))
            txn = cur.fetchone()
    if not txn:
        return "unknown"
    if txn["status"] == "completed":
        return "already completed"
    if not IS_LIVE and txn["school_id"] not in PAYSTACK_TEST_SCHOOL_IDS:
        return "ignored: test payment for a non-test school"

    data = _verify(reference)
    ps_status = str((data or {}).get("status") or "pending").lower()

    if ps_status == "success":
        try:
            paid = int(data.get("amount"))
        except (TypeError, ValueError):
            paid = -1
        expected = int(round(float(txn["amount"]) * 100))
        if str(data.get("currency") or "").upper() != "KES" or paid != expected:
            _fail_final(txn, f"Amount/currency mismatch: Paystack reports {data.get('currency')} {paid / 100 if paid >= 0 else '?'}, expected KES {expected / 100:.2f}. Not credited: check manually.")
            return "amount mismatch"
        code = str(data.get("receipt_number") or "").strip().upper() or f"PS{data.get('id') or txn['id']}"
        return _credit(txn, code[:50])

    now = time.time()
    since = _pending_since.setdefault(reference, now)
    if len(_pending_since) > 2000:
        for k in [k for k, v in _pending_since.items() if now - v > 3600]:
            _pending_since.pop(k, None)
    if ps_status in ("failed", "reversed"):
        _fail_pending(txn, str(data.get("gateway_response") or "Payment failed")[:200])
        return "failed"
    is_stk = reference.startswith("PSM")
    waited = now - since
    if is_stk and ((ps_status == "abandoned" and waited > STK_GIVE_UP_AFTER - 60) or waited > STK_GIVE_UP_AFTER * 2):
        _fail_pending(txn, "The M-Pesa prompt was not approved in time.")
        return "failed"
    return "pending"


def _fail_pending(txn: dict, note: str):
    _mark_failed(txn["checkout_request_id"], note)


def _fail_final(txn: dict, note: str):
    """A payment Paystack reports as successful but that doesn't match our order:
    recorded as failed with a clear note, never credited."""
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE mpesa_transactions SET status = 'failed', result_desc = %s, updated_at = NOW()
                WHERE id = %s AND status = 'pending';
            """, (note[:200], txn["id"]))
            conn.commit()


def _credit(txn: dict, code: str) -> str:
    receipt = None
    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            # The one place a payment becomes 'completed'. Only the caller that
            # wins this UPDATE applies the credit, so it can never happen twice.
            cur.execute("""
                UPDATE mpesa_transactions
                SET status = 'completed', result_desc = 'Confirmed by Paystack', mpesa_receipt_number = %s, updated_at = NOW()
                WHERE id = %s AND status IN ('pending', 'failed')
                RETURNING id;
            """, (code, txn["id"]))
            if cur.fetchone() is None:
                return "already completed"
            receipt = billing._apply_successful_payment(cur, txn, code)
            conn.commit()
    _pending_since.pop(txn["checkout_request_id"], None)
    if receipt:
        billing._email_receipt_in_background(receipt)
    return "completed"


def reconcile_pending(reference: str):
    """Called while the status page is waiting: at most one question to Paystack
    every 5 seconds per payment, so a lost webhook never strands a paid school."""
    if not REF_RE.fullmatch(reference or ""):
        return
    now = time.time()
    if now - _last_checked.get(reference, 0) < 5:
        return
    _last_checked[reference] = now
    if len(_last_checked) > 2000:
        for k in [k for k, v in _last_checked.items() if now - v > 600]:
            _last_checked.pop(k, None)
    try:
        settle_reference(reference, "status poll")
    except Exception:
        logger.exception("Paystack status check failed for %s", reference)


# ---------------------------------------------------------------- webhook

def _signature_ok(raw: bytes, header: str) -> bool:
    if not (PAYSTACK_SECRET_KEY and header):
        return False
    expected = hmac.new(PAYSTACK_SECRET_KEY.encode(), raw, hashlib.sha512).hexdigest()
    return hmac.compare_digest(expected, header.strip().lower())


@router.post("/api/v1/paystack/webhook")
async def paystack_webhook(request: Request):
    raw = await request.body()
    if not _signature_ok(raw, request.headers.get("x-paystack-signature") or ""):
        logger.warning("Paystack webhook rejected: bad or missing signature")
        return JSONResponse({"status": "rejected"}, status_code=401)
    try:
        payload = json.loads(raw.decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("not an object")
    except Exception:
        return JSONResponse({"status": "bad request"}, status_code=400)

    event = str(payload.get("event") or "")
    reference = str((payload.get("data") or {}).get("reference") or "")
    if event == "charge.success" and REF_RE.fullmatch(reference):
        # A database or Paystack error raises a 500 on purpose, so Paystack retries.
        outcome = await run_in_threadpool(settle_reference, reference, "webhook")
    elif event == "charge.success":
        outcome = "not an Elimu Hub reference"
    else:
        outcome = "event ignored"
    await run_in_threadpool(_log_event, event, reference, outcome, raw.decode("utf-8", "replace"))
    return JSONResponse({"status": "received"})


# ---------------------------------------------------------------- Super Admin

@router.get("/superadmin/billing/paystack", response_class=HTMLResponse)
def superadmin_paystack(request: Request, msg: str = ""):
    auth_error = require_superadmin_session(request)
    if auth_error:
        return auth_error
    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            try:
                cur.execute("SELECT * FROM paystack_event_log ORDER BY id DESC LIMIT 30;")
                logs = cur.fetchall()
            except Exception:
                conn.rollback()
                logs = []
    rows = "".join(f"""
        <tr class="border-b text-xs align-top">
            <td class="p-2">{esc(str(l['created_at'])[:16])}</td><td class="p-2">{esc(l['event'] or '')}</td>
            <td class="p-2 font-mono">{esc(l['reference'] or '—')}</td><td class="p-2 font-bold">{esc(l['outcome'])}</td>
            <td class="p-2"><details><summary>view</summary><pre class="whitespace-pre-wrap">{esc(l['payload'] or '')}</pre></details></td>
        </tr>""" for l in logs) or "<tr><td colspan='5' class='p-4 text-center text-xs text-slate-400'>No webhook calls received yet.</td></tr>"
    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("""
                SELECT id, checkout_request_id, school_id, purpose, amount, status, result_desc
                FROM mpesa_transactions WHERE provider = 'paystack' ORDER BY id DESC LIMIT 15;
            """)
            attempts = cur.fetchall()
    attempt_rows = "".join(f"""
        <tr class="border-b text-xs align-top">
            <td class="p-2 font-mono">{esc(a['checkout_request_id'])}</td><td class="p-2">{a['school_id']}</td>
            <td class="p-2">{esc(a['purpose'])} · KES {float(a['amount']):,.0f}</td>
            <td class="p-2 font-bold">{esc(a['status'])}</td><td class="p-2 text-slate-600 break-words">{esc(a['result_desc'] or '—')}</td>
        </tr>""" for a in attempts) or "<tr><td colspan='5' class='p-4 text-center text-xs text-slate-400'>No Paystack payments started yet.</td></tr>"
    mode = "LIVE" if IS_LIVE else ("TEST" if KEY_VALID else "not set")
    msg_html = f"<div class='bg-sky-50 border border-sky-200 text-sky-800 text-xs px-4 py-2 rounded-xl'>{esc(msg)}</div>" if msg else ""
    return billing._page_shell("Paystack", f"""
        <a href="/superadmin/billing/settings" class="text-slate-500 text-xs font-bold">← Back to Billing Settings</a>
        <div class="bg-white p-6 rounded-2xl border shadow-xs space-y-3">
            <h2 class="text-lg font-black text-slate-800">Paystack</h2>
            {msg_html}
            <div class="text-xs text-slate-600 space-y-1">
                <p>Switched on: <b>{PAYSTACK_ENABLED}</b> · Key: <b>{mode}</b> · Site address set: <b>{bool(_public_base_url())}</b> · Ready: <b>{_configured()}</b></p>
                <p>Webhook address to paste into the Paystack dashboard (Settings, API Keys &amp; Webhooks), for both test and live:</p>
                <p class="font-mono bg-slate-50 border rounded-lg px-3 py-2 break-all">{esc(_public_base_url() or '(set PUBLIC_BASE_URL first)')}/api/v1/paystack/webhook</p>
            </div>
            <form method="post" action="/api/v1/superadmin/paystack/check-key" class="flex items-center gap-3">
                <button class="bg-indigo-700 hover:bg-indigo-800 text-white px-4 py-2 rounded-lg text-sm font-bold">🔑 Check my Paystack key</button>
                <span class="text-[11px] text-slate-400">Asks Paystack whether it accepts the key on Render. Changes nothing.</span>
            </form>
            <form method="post" action="/api/v1/superadmin/paystack/verify" class="flex gap-2">
                <input name="reference" placeholder="Reference, e.g. PSM0123456789ABCDEF" class="flex-1 p-2.5 border rounded-lg text-sm font-mono">
                <button class="bg-slate-800 text-white px-4 rounded-lg text-sm font-bold">Check with Paystack</button>
            </form>
            <p class="text-[11px] text-slate-400">Asks Paystack about one payment and credits it if, and only if, Paystack confirms it for the right amount. Safe to repeat.</p>
        </div>
        <div class="bg-white p-6 rounded-2xl border shadow-xs space-y-3 overflow-x-auto">
            <h3 class="text-sm font-black text-slate-800">Recent Paystack payments (newest first)</h3>
            <table class="w-full"><thead><tr class="text-left text-xs border-b-2"><th class="p-2">Reference</th><th class="p-2">School</th><th class="p-2">Payment</th><th class="p-2">Status</th><th class="p-2">Reason / note</th></tr></thead><tbody>{attempt_rows}</tbody></table>
        </div>
        <div class="bg-white p-6 rounded-2xl border shadow-xs space-y-3 overflow-x-auto">
            <h3 class="text-sm font-black text-slate-800">Recent webhook calls</h3>
            <table class="w-full"><thead><tr class="text-left text-xs border-b-2"><th class="p-2">Received</th><th class="p-2">Event</th><th class="p-2">Reference</th><th class="p-2">Outcome</th><th class="p-2">Data</th></tr></thead><tbody>{rows}</tbody></table>
        </div>
    """, wide=True)


@router.post("/api/v1/superadmin/paystack/verify")
async def superadmin_paystack_verify(request: Request, reference: str = Form(...)):
    auth_error = require_superadmin_session(request)
    if auth_error:
        return auth_error
    from urllib.parse import quote
    ref = reference.strip().upper()
    if not REF_RE.fullmatch(ref):
        msg = "That is not an Elimu Hub Paystack reference (it starts with PSM or PSC)."
    else:
        try:
            msg = f"{ref}: {await run_in_threadpool(settle_reference, ref, 'super admin')}"
        except Exception as exc:
            logger.exception("Super admin Paystack check failed for %s", ref)
            msg = f"{ref}: could not reach Paystack ({type(exc).__name__})."
    return RedirectResponse(url="/superadmin/billing/paystack?msg=" + quote(msg), status_code=303)


@router.post("/api/v1/superadmin/paystack/check-key")
async def superadmin_paystack_check_key(request: Request):
    """Read-only: asks Paystack whether it accepts the secret key configured on Render."""
    auth_error = require_superadmin_session(request)
    if auth_error:
        return auth_error
    from urllib.parse import quote
    if not KEY_VALID:
        msg = "PAYSTACK_SECRET_KEY is missing or is not a secret key (it must start with sk_test_ or sk_live_)."
    else:
        mode = "LIVE" if IS_LIVE else "TEST"
        try:
            resp = await run_in_threadpool(lambda: requests.get(f"{PAYSTACK_API}/transaction?perPage=1", headers=_headers(), timeout=20))
            try:
                body = resp.json()
            except ValueError:
                body = {}
            if resp.status_code == 200 and body.get("status") is True:
                msg = f"Paystack accepted the {mode} key."
            else:
                msg = f"Paystack did NOT accept the {mode} key (HTTP {resp.status_code}): {str(body.get('message') or resp.text)[:160]}"
        except Exception as exc:
            msg = f"Could not reach Paystack ({type(exc).__name__})."
    return RedirectResponse(url="/superadmin/billing/paystack?msg=" + quote(msg), status_code=303)
