"""
Equity Bank (Jenga Payment Gateway) collections for Elimu Hub.

Runs ALONGSIDE M-Pesa (mpesa_routes.py) for the same three payments:
school subscription, SMS credit and staff wallet top-up (which pays for
scheme of work downloads). Like the M-Pesa module, it only COLLECTS money.

Flow
  1. We save a 'pending' row in mpesa_transactions (provider='jenga').
  2. The browser is sent to Jenga's hosted checkout (Equity account,
     Equitel, cards, mobile money).
  3. Money is credited ONLY when Jenga's Instant Payment Notification (IPN),
     protected by a username/password, reaches /api/v1/jenga/ipn.
     The browser coming back from checkout never credits anything.

Environment variables (Render):
    JENGA_ENABLED          "true" to switch on (default: off)
    JENGA_ENV              "uat" or "production" (default: uat)
    JENGA_TEST_SCHOOL_IDS  in uat only: comma-separated school ids that see
                           the Equity button. Every other school sees nothing.
    JENGA_MERCHANT_CODE    from JengaHQ
    JENGA_CONSUMER_SECRET  from JengaHQ
    JENGA_API_KEY          from JengaHQ
    JENGA_PRIVATE_KEY      RSA private key (PEM) whose public key is on JengaHQ
    JENGA_IPN_USERNAME     the same pair you enter under JengaHQ > Settings > IPN
    JENGA_IPN_PASSWORD
    PUBLIC_BASE_URL        e.g. https://yourapp.onrender.com
    JENGA_CHECKOUT_URL     optional override of the hosted checkout address
    JENGA_STK_ENABLED      "false" hides the M-Pesa push button (default: shown)
    JENGA_STK_IDENTITY     ID value Jenga's STK form requires (default 0000000)
    MPESA_DARAJA_ENABLED   (in mpesa_routes) "false" hides the Safaricom form

Two ways to pay through Jenga, same table, same IPN, same crediting:
    /billing/jenga/{school}/stk    M-Pesa STK push to the payer's phone
                                   (Jenga wallet-based settlement; order ref EHM...)
    /billing/jenga/{school}/start  Jenga hosted checkout: card, Equitel,
                                   Equity account (order ref EH...)
"""

import os
import re
import hmac
import json
import math
import base64
import logging
import secrets

import requests
from fastapi import APIRouter, Request, HTTPException, Form
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse
from starlette.concurrency import run_in_threadpool

import mpesa_routes as billing
from shared import (
    esc, get_db_connection, RealDictCursor, require_school_session,
    require_admin_session, require_superadmin_session, get_current_session_user,
)

router = APIRouter()
logger = logging.getLogger(__name__)


def _env(name: str, default: str = "") -> str:
    return (os.getenv(name) or default).strip()


JENGA_ENABLED = _env("JENGA_ENABLED").lower() == "true"
JENGA_ENV = _env("JENGA_ENV", "uat").lower()
IS_PRODUCTION = JENGA_ENV == "production"
JENGA_MERCHANT_CODE = _env("JENGA_MERCHANT_CODE")
JENGA_CONSUMER_SECRET = _env("JENGA_CONSUMER_SECRET")
JENGA_API_KEY = _env("JENGA_API_KEY")
JENGA_PRIVATE_KEY = _env("JENGA_PRIVATE_KEY").replace("\\n", "\n")
JENGA_IPN_USERNAME = _env("JENGA_IPN_USERNAME")
JENGA_IPN_PASSWORD = _env("JENGA_IPN_PASSWORD")
JENGA_TEST_SCHOOL_IDS = {int(x) for x in re.findall(r"\d+", _env("JENGA_TEST_SCHOOL_IDS"))}
JENGA_API_BASE = "https://api.finserve.africa" if IS_PRODUCTION else "https://uat.finserve.africa"
JENGA_STK_ENABLED = _env("JENGA_STK_ENABLED", "true").lower() != "false"
JENGA_STK_IDENTITY = _env("JENGA_STK_IDENTITY") or "0000000"
JENGA_CHECKOUT_URL = _env("JENGA_CHECKOUT_URL") or (
    "https://v3.jengapgw.io/processPayment" if IS_PRODUCTION
    else "https://v3-uat.jengapgw.io/processPayment")


def _public_base_url() -> str:
    if billing.PUBLIC_BASE_URL:
        return billing.PUBLIC_BASE_URL
    m = re.match(r"^(https?://[^/]+)", billing.MPESA_CALLBACK_URL or "")
    return m.group(1) if m else ""


def _configured() -> bool:
    return all((JENGA_MERCHANT_CODE, JENGA_CONSUMER_SECRET, JENGA_API_KEY, JENGA_PRIVATE_KEY,
                JENGA_IPN_USERNAME, JENGA_IPN_PASSWORD, _public_base_url()))


def jenga_available(school_id: int) -> bool:
    """Who may see and use the Equity option. In UAT it is limited to your
    test schools, so test money can never unlock anything for a real school."""
    if not (JENGA_ENABLED and _configured()):
        return False
    if IS_PRODUCTION:
        return billing.BILLING_ENFORCED
    return school_id in JENGA_TEST_SCHOOL_IDS


def _get_access_token() -> str:
    resp = requests.post(
        f"{JENGA_API_BASE}/authentication/api/v3/authenticate/merchant",
        headers={"Api-Key": JENGA_API_KEY, "Content-Type": "application/json"},
        json={"merchantCode": JENGA_MERCHANT_CODE, "consumerSecret": JENGA_CONSUMER_SECRET},
        timeout=15,
    )
    resp.raise_for_status()
    return resp.json()["accessToken"]


def _sign(data: str) -> str:
    # Imported here so a missing package can never stop the whole app starting.
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding
    key = serialization.load_pem_private_key(JENGA_PRIVATE_KEY.encode(), password=None)
    return base64.b64encode(key.sign(data.encode(), padding.PKCS1v15(), hashes.SHA256())).decode()


def jenga_form_html(school_id: int, purpose: str, viewer: dict, quotes: dict = None,
                    default_amount: int = 100, min_amount: int = 1) -> str:
    """The 'Pay with Equity' form shown under the M-Pesa one, or '' if the
    option isn't available to this school."""
    if not jenga_available(school_id):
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
    test_note = "" if IS_PRODUCTION else "<p class='text-[11px] text-amber-700 font-bold'>TEST MODE — visible to test schools only.</p>"
    phone = esc((viewer or {}).get("phone_number") or "")
    base = f"/billing/jenga/{school_id}"
    stk_label = "📲 M-Pesa prompt via Equity" if billing.DARAJA_ENABLED else "📲 Pay with M-Pesa"
    stk_button = (f'<button type="submit" formaction="{base}/stk" class="w-full bg-emerald-600 hover:bg-emerald-700 text-white py-2.5 rounded-xl text-sm font-bold transition">{stk_label}</button>'
                  if JENGA_STK_ENABLED else "")
    heading = "Or pay through Equity Bank" if billing.DARAJA_ENABLED else "Pay online"
    return f"""
        <div class="border-t pt-3 mt-3 space-y-3">
            <h3 class="font-black text-slate-800 text-sm">{heading}</h3>
            <p class="text-xs text-slate-500">M-Pesa prompt on your phone, or card, Equitel and Equity account on Equity's secure page.</p>
            {test_note}
            <form method="post" action="{base}/start" class="space-y-3">
                <input type="hidden" name="purpose" value="{purpose}">
                {what}
                <input type="tel" name="phone_number" placeholder="M-Pesa phone number, e.g. 07XXXXXXXX" value="{phone}" required class="w-full p-2.5 border rounded-lg bg-white text-sm">
                {stk_button}
                <button type="submit" class="w-full bg-rose-800 hover:bg-rose-900 text-white py-2.5 rounded-xl text-sm font-bold transition">🏦 Card / Equitel / Equity account</button>
            </form>
        </div>
    """


def _error_page(message: str):
    return HTMLResponse(billing._page_shell("Payment Error", f"""
        <div class="bg-white p-6 rounded-2xl border shadow-xs space-y-3">
            <h2 class="text-lg font-black text-slate-800">Couldn't start the payment</h2>
            <p class="text-sm text-slate-500">{esc(message)}</p>
            <p class="text-xs text-slate-400">Press your browser's Back button to try again.</p>
        </div>
    """))


def _prepare(request: Request, school_id: int, purpose: str, phone_number: str, plan, amount):
    """Checks shared by both Jenga buttons. Returns a dict, or a response to send back."""
    if purpose not in ("subscription", "sms_topup", "wallet_topup"):
        raise HTTPException(status_code=400, detail="Unknown payment type.")
    check = require_school_session if purpose == "wallet_topup" else require_admin_session
    auth_error = check(request, school_id)
    if auth_error:
        return auth_error
    viewer = get_current_session_user(request)
    if not viewer:
        raise HTTPException(status_code=401, detail="Not logged in.")
    if not jenga_available(school_id):
        raise HTTPException(status_code=403, detail="Equity payments aren't live yet.")

    msisdn = billing._normalize_msisdn(phone_number)
    if len(msisdn) != 12:
        raise HTTPException(status_code=400, detail="Enter a valid phone number, e.g. 07XXXXXXXX.")

    students = rate = None
    if purpose == "subscription":
        if plan not in billing.SUBSCRIPTION_PLAN_DAYS:
            raise HTTPException(status_code=400, detail="Unknown plan.")
        # Price is always worked out on the server, exactly as for M-Pesa.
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


def _save_pending(p: dict, order_ref: str):
    """The pending row is saved BEFORE the customer is sent to pay, so a fast
    confirmation can never arrive for an order we don't know about."""
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO mpesa_transactions (school_id, initiated_by_user_id, purpose, reference_id, amount,
                    phone_number, account_reference, checkout_request_id, student_count, unit_rate, provider)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'jenga');
            """, (p["school_id"], p["viewer"]["id"], p["purpose"], p["reference_id"], p["total"], p["msisdn"],
                  order_ref, order_ref, p["students"], p["rate"]))
            conn.commit()


def _mark_failed(order_ref: str, note: str):
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE mpesa_transactions SET status = 'failed', result_desc = %s, updated_at = NOW()
                WHERE checkout_request_id = %s AND provider = 'jenga' AND status = 'pending';
            """, (note[:200], order_ref))
            conn.commit()


@router.post("/billing/jenga/{school_id}/stk")
async def jenga_stk(school_id: int, request: Request, purpose: str = Form(...), phone_number: str = Form(...),
                    plan: str = Form(None), amount: float = Form(None)):
    """M-Pesa STK push through Jenga (wallet-based settlement)."""
    p = _prepare(request, school_id, purpose, phone_number, plan, amount)
    if not isinstance(p, dict):
        return p
    if not JENGA_STK_ENABLED:
        raise HTTPException(status_code=403, detail="M-Pesa through Equity isn't switched on.")

    viewer, total, local_phone = p["viewer"], p["total"], "0" + p["msisdn"][3:]
    order_ref = "EHM" + secrets.token_hex(8).upper()
    await run_in_threadpool(_save_pending, p, order_ref)

    detail = ""
    try:
        token = await run_in_threadpool(_get_access_token)
        # Exact order Jenga documents: orderReference + currency + msisdn + amount
        signature = _sign(f"{order_ref}KES{local_phone}{total}")
        body = {
            "order": {"orderReference": order_ref, "orderAmount": total, "orderCurrency": "KES",
                      "source": "APICHECKOUT", "countryCode": "KE", "description": p["description"]},
            "customer": {"name": viewer.get("full_name") or "Elimu Hub User",
                         "email": viewer.get("email") or billing.RECEIPT_EMAIL,
                         "phoneNumber": local_phone, "identityNumber": JENGA_STK_IDENTITY},
            "payment": {"paymentReference": order_ref + "P1", "paymentCurrency": "KES", "service": "MPESA",
                        "provider": "JENGA", "details": {"msisdn": local_phone, "paymentAmount": total}},
        }
        resp = await run_in_threadpool(lambda: requests.post(
            f"{JENGA_API_BASE}/api-checkout/mpesa-stk-push/v3.0/init",
            headers={"Authorization": f"Bearer {token}", "Signature": signature, "Content-Type": "application/json"},
            json=body, timeout=30))
        try:
            data = resp.json()
        except ValueError:
            data = {}
        accepted = resp.status_code == 200 and data.get("status") is not False
        if not accepted:
            detail = f"HTTP {resp.status_code}: {str(data.get('message') or resp.text)[:150]}"
    except Exception as exc:
        logger.exception("Jenga STK push failed for school %s", school_id)
        accepted, detail = False, f"Could not reach Jenga: {type(exc).__name__}"

    if not accepted:
        logger.error("Jenga STK push rejected for %s: %s", order_ref, detail)
        await run_in_threadpool(_mark_failed, order_ref, f"STK not sent. {detail}")
        return _error_page("We couldn't send the M-Pesa prompt to your phone. Please check the number and try again, or use another payment option.")
    return RedirectResponse(url=f"/billing/status/{order_ref}", status_code=303)


@router.post("/billing/jenga/{school_id}/start")
async def jenga_start(school_id: int, request: Request, purpose: str = Form(...), phone_number: str = Form(...),
                      plan: str = Form(None), amount: float = Form(None)):
    """Jenga hosted checkout: card, Equitel, Equity account."""
    p = _prepare(request, school_id, purpose, phone_number, plan, amount)
    if not isinstance(p, dict):
        return p
    viewer, total, msisdn = p["viewer"], p["total"], p["msisdn"]

    order_ref = "EH" + secrets.token_hex(8).upper()
    callback_url = f"{_public_base_url()}/billing/jenga/return/{order_ref}"

    try:
        token = await run_in_threadpool(_get_access_token)
        signature = _sign(f"{JENGA_MERCHANT_CODE}{order_ref}KES{total}{callback_url}")
    except Exception:
        logger.exception("Jenga checkout could not be prepared for school %s", school_id)
        return _error_page("Equity payments are unavailable right now. Please try again or use another payment option.")

    await run_in_threadpool(_save_pending, p, order_ref)

    names = (viewer.get("full_name") or "Elimu Hub User").split()
    fields = {
        "token": token,
        "merchantCode": JENGA_MERCHANT_CODE,
        "currency": "KES",
        "orderAmount": str(total),
        "orderReference": order_ref,
        "productType": "Service",
        "productDescription": p["description"],
        "extraData": order_ref,
        "paymentTimeLimit": "15mins",
        "customerFirstName": names[0],
        "customerLastName": names[-1],
        "customerPostalCodeZip": "00100",
        "customerAddress": "Kenya",
        "customerEmail": viewer.get("email") or billing.RECEIPT_EMAIL,
        "customerPhone": "0" + msisdn[3:],
        "callbackUrl": callback_url,
        "countryCode": "KE",
        "signature": signature,
    }
    inputs = "".join(f'<input type="hidden" name="{k}" value="{esc(v)}">' for k, v in fields.items())
    return HTMLResponse(billing._page_shell("Equity Checkout", f"""
        <div class="bg-white p-6 rounded-2xl border shadow-xs space-y-3 text-center">
            <p class="text-sm text-slate-500">Taking you to Equity's secure checkout…</p>
            <form id="jengaForm" method="post" action="{esc(JENGA_CHECKOUT_URL)}">
                {inputs}
                <button type="submit" class="w-full bg-rose-800 text-white py-2.5 rounded-xl text-sm font-bold">Continue</button>
            </form>
        </div>
        <script>document.getElementById('jengaForm').submit();</script>
    """))


@router.get("/billing/jenga/return/{order_ref}")
def jenga_return(order_ref: str):
    """Where Jenga sends the browser afterwards. Credits NOTHING; it only
    shows the status page, which waits for the IPN."""
    if not re.fullmatch(r"EH[0-9A-F]{16}", order_ref[:18]):
        raise HTTPException(status_code=404, detail="Unknown payment.")
    return RedirectResponse(url=f"/billing/status/{order_ref[:18]}", status_code=303)


def _ipn_auth_ok(request: Request) -> bool:
    if not (JENGA_IPN_USERNAME and JENGA_IPN_PASSWORD):
        return False
    expected = "Basic " + base64.b64encode(f"{JENGA_IPN_USERNAME}:{JENGA_IPN_PASSWORD}".encode()).decode()
    return hmac.compare_digest((request.headers.get("authorization") or "").encode(), expected.encode())


def process_ipn(payload: dict) -> str:
    """Applies one authenticated notification and returns what happened."""
    customer = payload.get("customer") or {}
    tx = payload.get("transaction") or {}
    order = payload.get("order") if isinstance(payload.get("order"), dict) else {}
    candidates = [str(v).strip() for v in (customer.get("reference"), order.get("orderReference"),
                  payload.get("orderReference"), tx.get("orderReference")) if v]
    order_ref = candidates[0] if candidates else ""
    bank_ref = str(tx.get("reference") or "").strip().upper()
    success = str(tx.get("status") or "").upper() == "SUCCESS"
    # For an M-Pesa push Jenga puts the real M-Pesa code (e.g. ED990222) in "remarks".
    mode = str(tx.get("additionalInfo") or tx.get("paymentMode") or payload.get("paymentMode") or "").upper()
    remarks = str(tx.get("remarks") or "").strip().upper()
    if success and mode.startswith("MPESA") and re.fullmatch(r"[A-Z0-9]{8,12}", remarks):
        bank_ref = remarks
    paid = tx.get("orderAmount", tx.get("amount"))
    currency = str(tx.get("orderCurrency") or tx.get("currency") or "").upper()
    receipt = None

    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            txn = None
            for cand in candidates:
                cur.execute("SELECT * FROM mpesa_transactions WHERE checkout_request_id = %s AND provider = 'jenga';", (cand,))
                txn = cur.fetchone()
                if txn:
                    order_ref = cand
                    break
            if not txn:
                outcome = "unmatched"
            elif not IS_PRODUCTION and txn["school_id"] not in JENGA_TEST_SCHOOL_IDS:
                outcome = "ignored: test payment for a non-test school"
            else:
                try:
                    amount_ok = currency == "KES" and abs(float(paid) - float(txn["amount"])) < 0.01
                except (TypeError, ValueError):
                    amount_ok = False
                if success and not amount_ok:
                    new_status, note = "failed", f"Amount/currency mismatch: got {currency} {paid}. Not credited — check manually."
                elif success:
                    new_status, note = "completed", "Confirmed by Jenga"
                else:
                    new_status, note = "failed", str(tx.get("remarks") or "Payment failed")[:200]
                # A completed payment is final. A failed attempt may still be
                # followed by a successful retry of the same order.
                allowed = ("pending", "failed") if new_status == "completed" else ("pending",)
                cur.execute("""
                    UPDATE mpesa_transactions
                    SET status = %s, result_desc = %s, mpesa_receipt_number = %s, updated_at = NOW()
                    WHERE id = %s AND status IN %s
                    RETURNING id;
                """, (new_status, note, bank_ref[:50] or None, txn["id"], allowed))
                if cur.fetchone() is None:
                    outcome = "duplicate: already processed"
                else:
                    outcome = new_status
                    if new_status == "completed":
                        receipt = billing._apply_successful_payment(cur, txn, bank_ref or f"JNG-{txn['id']}")

            cur.execute("""
                INSERT INTO jenga_ipn_log (order_reference, bank_reference, outcome, payload)
                VALUES (%s, %s, %s, %s);
            """, (order_ref[:100], bank_ref[:100], outcome, json.dumps(payload)[:8000]))
            conn.commit()

    if receipt:
        billing._email_receipt_in_background(receipt)
    return outcome


@router.post("/api/v1/jenga/ipn")
async def jenga_ipn(request: Request):
    if not _ipn_auth_ok(request):
        logger.warning("Jenga IPN rejected: wrong or missing username/password")
        return JSONResponse({"status": "rejected"}, status_code=401)
    try:
        payload = await request.json()
        if not isinstance(payload, dict):
            raise ValueError("not an object")
    except Exception:
        return JSONResponse({"status": "bad request"}, status_code=400)
    # A database error raises a 500 on purpose: nothing is half-saved.
    outcome = await run_in_threadpool(process_ipn, payload)
    logger.info("Jenga IPN processed: %s", outcome)
    return JSONResponse({"status": "received"})


@router.get("/superadmin/billing/jenga-ipn", response_class=HTMLResponse)
def superadmin_jenga_ipn_log(request: Request):
    auth_error = require_superadmin_session(request)
    if auth_error:
        return auth_error
    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT * FROM jenga_ipn_log ORDER BY id DESC LIMIT 30;")
            logs = cur.fetchall()
    rows = "".join(f"""
        <tr class="border-b text-xs align-top">
            <td class="p-2">{esc(str(l['created_at'])[:16])}</td>
            <td class="p-2 font-mono">{esc(l['order_reference'] or '—')}</td>
            <td class="p-2 font-mono">{esc(l['bank_reference'] or '—')}</td>
            <td class="p-2 font-bold">{esc(l['outcome'])}</td>
            <td class="p-2"><details><summary>view</summary><pre class="whitespace-pre-wrap">{esc(l['payload'])}</pre></details></td>
        </tr>""" for l in logs) or "<tr><td colspan='5' class='p-4 text-center text-xs text-slate-400'>No notifications received yet.</td></tr>"
    return billing._page_shell("Jenga Notifications", f"""
        <a href="/superadmin/billing/settings" class="text-slate-500 text-xs font-bold">← Back to Billing Settings</a>
        <div class="bg-white p-6 rounded-2xl border shadow-xs space-y-3 overflow-x-auto">
            <h2 class="text-lg font-black text-slate-800">Equity (Jenga) notifications — {esc(JENGA_ENV)}</h2>
            <p class="text-xs"><a href="/superadmin/billing/jenga-check" class="text-emerald-700 font-bold">Check an M-Pesa push order with Jenga →</a></p>
            <p class="text-xs text-slate-400">Switched on: {JENGA_ENABLED}. All settings present: {_configured()}. "unmatched" means money may have arrived that we could not link to an order: check it in JengaHQ.</p>
            <table class="w-full"><thead><tr class="text-left text-xs border-b-2"><th class="p-2">Received</th><th class="p-2">Order</th><th class="p-2">Bank ref</th><th class="p-2">Outcome</th><th class="p-2">Data</th></tr></thead><tbody>{rows}</tbody></table>
        </div>
    """, wide=True)


@router.get("/superadmin/billing/jenga-check", response_class=HTMLResponse)
def superadmin_jenga_check(request: Request, ref: str = ""):
    """Read-only: asks Jenga what it thinks of one M-Pesa push order. Credits nothing."""
    auth_error = require_superadmin_session(request)
    if auth_error:
        return auth_error
    result = ""
    ref = ref.strip()
    if ref:
        if not re.fullmatch(r"EHM[0-9A-F]{16}", ref):
            result = "That doesn't look like an M-Pesa push order reference (EHM…)."
        else:
            try:
                resp = requests.get(f"{JENGA_API_BASE}/api-checkout/mpesa-stk-push/v3.0/status/order/{ref}",
                                    headers={"Authorization": f"Bearer {_get_access_token()}"}, timeout=20)
                result = f"HTTP {resp.status_code}\n{resp.text[:3000]}"
            except Exception as exc:
                result = f"Could not reach Jenga: {type(exc).__name__}"
    return billing._page_shell("Check a Jenga order", f"""
        <a href="/superadmin/billing/jenga-ipn" class="text-slate-500 text-xs font-bold">← Back to Jenga notifications</a>
        <div class="bg-white p-6 rounded-2xl border shadow-xs space-y-3">
            <h2 class="text-lg font-black text-slate-800">Check an M-Pesa push order with Jenga</h2>
            <form method="get" class="flex gap-2"><input name="ref" value="{esc(ref)}" placeholder="EHM…" class="flex-1 p-2.5 border rounded-lg text-sm font-mono"><button class="bg-slate-800 text-white px-4 rounded-lg text-sm font-bold">Check</button></form>
            <pre class="text-xs bg-slate-50 p-3 rounded-lg whitespace-pre-wrap">{esc(result)}</pre>
            <p class="text-xs text-slate-400">This only shows Jenga's answer. It never credits a school.</p>
        </div>
    """)
