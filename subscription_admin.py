"""Super admin: end a school's subscription and delete test subscription payments."""
import logging

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from shared import (RealDictCursor, esc, get_current_session_user, get_db_connection,
                    require_superadmin_session)

logger = logging.getLogger("cbe_engine")
router = APIRouter()
PAGE = "/superadmin/subscriptions"


@router.get(PAGE, response_class=HTMLResponse)
def subscriptions_page(request: Request, msg: str = ""):
    auth_error = require_superadmin_session(request)
    if auth_error:
        return auth_error
    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT id, name, subscription_expires_at, subscription_is_trial FROM schools ORDER BY name;")
            schools = cur.fetchall()
            cur.execute("""
                SELECT t.id, s.name, t.amount, t.status, t.provider, t.mpesa_receipt_number, t.created_at
                FROM mpesa_transactions t JOIN schools s ON s.id = t.school_id
                WHERE t.purpose = 'subscription' ORDER BY t.created_at DESC;""")
            payments = cur.fetchall()

    school_rows = "".join(f"""
        <tr><td>{esc(s['name'])}</td>
        <td>{s['subscription_expires_at'].strftime('%d %b %Y') if s['subscription_expires_at'] else '-'}{' (trial)' if s['subscription_is_trial'] else ''}</td>
        <td><form method="post" action="{PAGE}/end/{s['id']}" onsubmit="return confirm('End this subscription now?')">
            <button>End subscription</button></form></td></tr>""" for s in schools)
    payment_rows = "".join(f"""
        <tr><td>{esc(p['name'])}</td><td>{p['created_at']:%d %b %Y}</td><td>KES {p['amount']:,.2f}</td>
        <td>{esc(p['status'])} ({esc(p['provider'])})</td><td>{esc(p['mpesa_receipt_number'] or '-')}</td>
        <td><form method="post" action="{PAGE}/payment/delete/{p['id']}">
            <input name="confirm" placeholder="Type DELETE" required size="11"> <button>Delete</button></form></td></tr>"""
                           for p in payments) or "<tr><td colspan='6'>No subscription payments.</td></tr>"
    return f"""<!DOCTYPE html><html><head><meta name="viewport" content="width=device-width, initial-scale=1">
    <title>Elimu Hub | Subscriptions</title><style>
    body{{font-family:system-ui,sans-serif;max-width:960px;margin:0 auto;padding:20px;color:#16243a}}
    div{{overflow-x:auto}} table{{width:100%;border-collapse:collapse;font-size:14px}}
    td,th{{text-align:left;padding:9px;border-bottom:1px solid #d9dfe7}}
    button{{color:#be123c;font-weight:700;padding:6px 10px;cursor:pointer}}</style></head><body>
    <p><a href="/superadmin/dashboard">Back to dashboard</a></p>
    <h1>Subscriptions</h1><p><b>{esc(msg)}</b></p>
    <div><table><tr><th>School</th><th>Active until</th><th></th></tr>{school_rows}</table></div>
    <h2>Subscription payments</h2>
    <p>Delete test payments only. Deleting also removes the receipt, cannot be undone, and does not
       refund money or change the expiry date.</p>
    <div><table><tr><th>School</th><th>Date</th><th>Amount</th><th>Status</th><th>Receipt</th><th></th></tr>{payment_rows}</table></div>
    </body></html>"""


def _back(message: str):
    return RedirectResponse(f"{PAGE}?msg={message.replace(' ', '+')}", status_code=303)


@router.post(PAGE + "/end/{school_id}")
def end_subscription(school_id: int, request: Request):
    auth_error = require_superadmin_session(request)
    if auth_error:
        return auth_error
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            # A past date, never NULL: NULL would be given a new free trial at startup.
            cur.execute("UPDATE schools SET subscription_expires_at = NOW() - INTERVAL '1 day', "
                        "subscription_is_trial = FALSE WHERE id = %s;", (school_id,))
            conn.commit()
    logger.warning("Subscription ended: school %s by user %s", school_id,
                   get_current_session_user(request)["id"])
    return _back("Subscription ended.")


@router.post(PAGE + "/payment/delete/{payment_id}")
def delete_payment(payment_id: int, request: Request, confirm: str = Form("")):
    auth_error = require_superadmin_session(request)
    if auth_error:
        return auth_error
    if confirm.strip() != "DELETE":
        return _back("Nothing deleted. Type DELETE to confirm.")
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM mpesa_transactions WHERE id = %s AND purpose = 'subscription' "
                        "RETURNING school_id, amount, provider, mpesa_receipt_number;", (payment_id,))
            gone = cur.fetchone()
            conn.commit()
    if gone:
        logger.warning("Subscription payment %s deleted by user %s: %s", payment_id,
                       get_current_session_user(request)["id"], gone)
    return _back("Payment deleted." if gone else "Payment not found.")
