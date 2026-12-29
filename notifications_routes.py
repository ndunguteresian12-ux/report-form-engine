"""
notifications_routes.py — bulk SMS to parents: progress-report summaries
and general custom announcements.

Kept entirely separate from main.py, matching the same pattern as
timetable_routes.py / finance_routes.py / schemes_routes.py /
student_portal_routes.py: a distinct router, included into the main app.

Two things live here:
  1. Send Progress Reports — a concise, personalized SMS per student
     summarizing their current assessment cycle's results, sent to
     whichever parent phone number(s) are on file.
  2. Send Custom Notification — a free-text message an admin writes once
     and sends to every parent phone number for a chosen audience (a
     specific class, or the whole school).

Both show exactly how many messages will actually go out BEFORE
sending — SMS costs real money per message, so there's no "oops, that
just sent 400 texts" surprise. Both run the actual sending as a
background task so the request returns immediately rather than risking
a timeout waiting for every message to finish for a large school.

WhatsApp is NOT built here. That needs a real WhatsApp Business API
account (Meta Cloud API or a provider like Twilio) — a separate piece of
infrastructure to set up, the same way SMTP needed real Gmail
credentials before email could work. SMS is what's ready to build on
right now.
"""

import os
import re
import logging
import urllib.parse
from decimal import Decimal, ROUND_HALF_UP
from fastapi import APIRouter, Request, HTTPException, BackgroundTasks
from fastapi.responses import HTMLResponse, RedirectResponse
from psycopg2 import IntegrityError
from psycopg2.extras import RealDictCursor

from shared import (
    esc, get_db_connection, send_sms, is_sms_configured, sms_parts, require_superadmin_session,
    get_sms_diagnostics, get_sms_provider_balance, to_gsm7, _kenyan_phone_to_254,
    require_school_session, require_admin_session, full_student_name,
    get_current_session_user, get_teacher_class_keys, teacher_can_access_class,
)

router = APIRouter()

# Real SMS sending (Celcom Africa) is OFF unless the environment variable
# SMS_SENDING_ENABLED is set to true on the server. It stays off by default, so
# deploying this code changes nothing until you deliberately switch it on, and
# you can switch it off again the same way. This ONLY gates the SMS-sending
# step: in-app learner notifications and the pages themselves are always live,
# since delivering a message inside the Learner Portal has nothing to do with
# the SMS provider. Sending also requires the Celcom credentials to be
# present (is_sms_configured()); otherwise nothing is sent and nothing is
# reported as sent.
SMS_SENDING_ENABLED = (os.getenv("SMS_SENDING_ENABLED") or "").strip().lower() in ("1", "true", "yes", "on")

logger = logging.getLogger(__name__)


def _money_env(name: str, default: str) -> Decimal:
    """A money amount from an environment variable, always sane: an unset,
    unreadable, zero, negative or absurd value falls back to the default
    instead of silently over- or under-charging schools."""
    raw = (os.getenv(name) or "").strip()
    try:
        value = Decimal(raw) if raw else Decimal(default)
        if not (Decimal("0") < value <= Decimal("1000")):
            raise ValueError("out of range")
    except Exception:
        logger.warning(f"{name}={raw!r} is not a valid amount - using {default}")
        value = Decimal(default)
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


# What a school is charged per SMS PART (one SMS = up to 160 characters; longer
# messages are split into more parts, exactly as the SMS provider bills them).
SMS_PRICE_PER_PART = _money_env("SMS_PRICE_PER_PART", "2.10")
# What your SMS provider (Celcom) charges YOU per part. Used only to ESTIMATE your margin on
# the superadmin page; it never affects what schools are charged.
SMS_PROVIDER_COST_PER_PART = _money_env("SMS_PROVIDER_COST_PER_PART", "0.30")

# Every bulk SMS ends with this, so parents know it is an automated message
# that cannot be answered (it is sent from a sender ID, which cannot receive
# replies). Set SMS_NO_REPLY_FOOTER to your own wording, or to an empty value
# to turn it off. Keep it short and plain ASCII: it counts toward the length.
_footer_env = os.getenv("SMS_NO_REPLY_FOOTER")
SMS_NO_REPLY_FOOTER = " Do not reply." if _footer_env is None else _footer_env


def _coming_soon_page(title: str) -> HTMLResponse:
    return HTMLResponse(f"""
    <!DOCTYPE html>
    <html>
    <head><meta name="viewport" content="width=device-width, initial-scale=1.0"><title>Elimu Hub | {esc(title)}</title><script src="https://cdn.jsdelivr.net/npm/@tailwindcss/browser@4"></script></head>
    <body class="bg-slate-100 min-h-screen flex items-center justify-center p-4">
        <div class="bg-white p-8 rounded-2xl border shadow-xs w-full max-w-md text-center">
            <p class="text-4xl mb-3">🚧</p>
            <h2 class="text-lg font-black text-slate-800">{esc(title)}</h2>
            <p class="text-sm text-slate-500 mt-2">Coming soon — we're setting up a new SMS provider to make this even more reliable. Thanks for your patience!</p>
        </div>
    </body>
    </html>
    """)


def bootstrap_notifications_schema():
    """One new table: a log of every bulk send, for accountability and so
    re-visiting this page doesn't leave an admin guessing whether
    something was already sent. Called once at startup from main.py,
    same pattern as the other modules' bootstrap_*_schema functions."""
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS notification_log (
                    id SERIAL PRIMARY KEY,
                    school_id INTEGER REFERENCES schools(id) ON DELETE CASCADE,
                    kind VARCHAR(30) NOT NULL,
                    grade_name VARCHAR(100),
                    education_level VARCHAR(100),
                    stream VARCHAR(100),
                    message_preview TEXT,
                    recipient_count INTEGER NOT NULL DEFAULT 0,
                    sent_count INTEGER NOT NULL DEFAULT 0,
                    failed_count INTEGER NOT NULL DEFAULT 0,
                    sent_by_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
                    created_at TIMESTAMP DEFAULT NOW()
                );

                -- One row per RECIPIENT, unlike notification_log above
                -- (one row per bulk SEND, aggregate counts only, no
                -- per-student breakdown or full message text) — this is
                -- what actually lets a learner see their own real
                -- messages in their portal. Deliberately independent of
                -- SMS delivery: this gets written regardless of whether
                -- SMS is currently enabled, since in-app delivery has
                -- nothing to do with which SMS provider is configured.
                CREATE TABLE IF NOT EXISTS learner_notifications (
                    id SERIAL PRIMARY KEY,
                    school_id INTEGER REFERENCES schools(id) ON DELETE CASCADE,
                    student_id INTEGER REFERENCES students(id) ON DELETE CASCADE,
                    title VARCHAR(200) NOT NULL,
                    message TEXT NOT NULL,
                    is_read BOOLEAN NOT NULL DEFAULT FALSE,
                    created_at TIMESTAMP DEFAULT NOW()
                );
                CREATE INDEX IF NOT EXISTS idx_learner_notifications_student ON learner_notifications (student_id, created_at DESC);

                -- School-published newsletter posts, visible to every
                -- learner at the school — a different shape than
                -- notifications (longer-form, not per-recipient, no
                -- read/unread tracking needed since it's a shared feed
                -- everyone sees the same version of).
                CREATE TABLE IF NOT EXISTS school_newsletters (
                    id SERIAL PRIMARY KEY,
                    school_id INTEGER REFERENCES schools(id) ON DELETE CASCADE,
                    title VARCHAR(200) NOT NULL,
                    body TEXT NOT NULL,
                    posted_by_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
                    created_at TIMESTAMP DEFAULT NOW()
                );
                CREATE INDEX IF NOT EXISTS idx_school_newsletters_school ON school_newsletters (school_id, created_at DESC);

                -- SMS credit: a prepaid balance per school, SEPARATE from
                -- schools.wallet_balance. The CHECK means the balance can
                -- never go below zero, even if two sends race each other.
                CREATE TABLE IF NOT EXISTS sms_wallets (
                    school_id INTEGER PRIMARY KEY REFERENCES schools(id) ON DELETE CASCADE,
                    balance NUMERIC(12, 2) NOT NULL DEFAULT 0 CHECK (balance >= 0),
                    updated_at TIMESTAMP DEFAULT NOW()
                );

                -- Every shilling in or out, with the balance after it: the
                -- audit trail. kind: topup | debit | refund.
                CREATE TABLE IF NOT EXISTS sms_wallet_transactions (
                    id SERIAL PRIMARY KEY,
                    school_id INTEGER REFERENCES schools(id) ON DELETE CASCADE,
                    kind VARCHAR(20) NOT NULL,
                    amount NUMERIC(12, 2) NOT NULL,
                    balance_after NUMERIC(12, 2) NOT NULL,
                    reference VARCHAR(100),
                    notification_log_id INTEGER,
                    note TEXT,
                    created_by_user_id INTEGER,
                    created_at TIMESTAMP DEFAULT NOW()
                );
                CREATE INDEX IF NOT EXISTS idx_sms_wallet_tx_school ON sms_wallet_transactions (school_id, created_at DESC);
                -- The same M-Pesa confirmation code can only ever credit once.
                CREATE UNIQUE INDEX IF NOT EXISTS uq_sms_wallet_topup_reference ON sms_wallet_transactions (reference) WHERE kind = 'topup' AND reference IS NOT NULL;

                -- Billing details of each bulk send. billing_status:
                -- none (not billed) | sending | settled | reconciled.
                ALTER TABLE notification_log ADD COLUMN IF NOT EXISTS sms_parts INTEGER NOT NULL DEFAULT 0;
                ALTER TABLE notification_log ADD COLUMN IF NOT EXISTS parts_sent INTEGER NOT NULL DEFAULT 0;
                ALTER TABLE notification_log ADD COLUMN IF NOT EXISTS price_per_part NUMERIC(8, 2);
                ALTER TABLE notification_log ADD COLUMN IF NOT EXISTS sms_charged NUMERIC(12, 2) NOT NULL DEFAULT 0;
                ALTER TABLE notification_log ADD COLUMN IF NOT EXISTS sms_refunded NUMERIC(12, 2) NOT NULL DEFAULT 0;
                ALTER TABLE notification_log ADD COLUMN IF NOT EXISTS billing_status VARCHAR(20) NOT NULL DEFAULT 'none';
                ALTER TABLE notification_log ADD COLUMN IF NOT EXISTS last_progress_at TIMESTAMP;
            """)
            conn.commit()


def _build_progress_report_message(school_name: str, student_name: str, cycle: str, term: str, year: int, avg_score: float, subject_count: int) -> str:
    """Deliberately concise — a full per-subject breakdown would run to
    several SMS segments (each one costing extra) for a typical 8-9
    subject CBC learner. A short summary that points to the portal for
    the real detail is both cheaper and reinforces actually using the
    portal, rather than trying to cram a whole report card into a text
    message."""
    # Plain ASCII only, deliberately — an em-dash or other non-GSM-7
    # character would silently force the whole message into UCS-2
    # encoding (70 chars/segment instead of 160), roughly doubling the
    # real cost of every single message sent through this function.
    return (
        f"{school_name}: {student_name}'s {cycle} results for {term} {year} - "
        f"average {avg_score:.0f}% across {subject_count} subject(s). "
        f"See the Elimu Hub portal for details."
    )


def _money(value) -> Decimal:
    return Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _final_sms_text(message: str) -> str:
    """What is really sent to a parent: the message plus the no-reply note.
    Billing is always worked out from THIS text, so a school is charged for
    exactly what goes out."""
    return to_gsm7((message or "").rstrip() + SMS_NO_REPLY_FOOTER)


def _with_school_name(message: str, school_name: str) -> str:
    """Every SMS a parent gets must say which school it is from. The sender
    ID on the phone is Elimu Hub's (one for all schools), so the school's name
    goes at the start of the text. Not added twice when the message already
    begins with it (progress reports do)."""
    name = (school_name or "").strip()
    text = (message or "").strip()
    if not name or text.lower().startswith(name.lower()):
        return text
    return f"{name}: {text}"


def _prepare_sms_batch(recipients: list, message_fn, school_name: str) -> list:
    """[(phone, final_text, parts)] for every recipient. The text always
    starts with the school's name and ends with the no-reply note."""
    batch = []
    for phone, kwargs in recipients:
        msg = message_fn(**kwargs) if callable(message_fn) else message_fn
        text = _final_sms_text(_with_school_name(msg, school_name))
        batch.append((phone, text, sms_parts(text)))
    return batch


# ------------------------- SMS credit (prepaid wallet) -------------------------
def get_sms_balance(cur, school_id: int) -> Decimal:
    cur.execute("SELECT balance FROM sms_wallets WHERE school_id = %s;", (school_id,))
    row = cur.fetchone()
    return _money(row["balance"]) if row else Decimal("0.00")


def _apply_wallet_credit(cur, school_id, amount, kind, reference=None, log_id=None, note=None, user_id=None):
    """Adds money to a school's SMS credit and records it. Returns the new
    balance. For a top-up with a reference that was already credited, adds
    nothing and returns None (so a payment can never be counted twice)."""
    amount = _money(amount)
    if amount <= 0:
        raise ValueError("amount must be positive")
    if kind == "topup" and reference:
        cur.execute("SELECT id FROM sms_wallet_transactions WHERE kind = 'topup' AND reference = %s;", (reference,))
        if cur.fetchone():
            return None
    cur.execute("""
        INSERT INTO sms_wallets (school_id, balance) VALUES (%s, %s)
        ON CONFLICT (school_id) DO UPDATE SET balance = sms_wallets.balance + EXCLUDED.balance, updated_at = NOW()
        RETURNING balance;
    """, (school_id, amount))
    balance = _money(cur.fetchone()["balance"])
    cur.execute("""
        INSERT INTO sms_wallet_transactions (school_id, kind, amount, balance_after, reference, notification_log_id, note, created_by_user_id)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s);
    """, (school_id, kind, amount, balance, reference, log_id, note, user_id))
    return balance


def credit_sms_wallet(cur, school_id, amount, reference, note=None, user_id=None):
    """Public hook for adding paid-for SMS credit. Safe to call twice with the
    same reference (returns None the second time). The M-Pesa payment
    callback should call this once a payment is confirmed."""
    return _apply_wallet_credit(cur, school_id, amount, "topup", reference=reference, note=note, user_id=user_id)


def reserve_sms_funds(cur, school_id, amount, log_id, note=None):
    """Takes `amount` from the school's credit, but ONLY if there is enough.
    One atomic statement, so two sends can never both spend the same money.
    Returns the new balance, or None when the balance is too low."""
    amount = _money(amount)
    cur.execute("""
        UPDATE sms_wallets SET balance = balance - %s, updated_at = NOW()
        WHERE school_id = %s AND balance >= %s
        RETURNING balance;
    """, (amount, school_id, amount))
    row = cur.fetchone()
    if not row:
        return None
    balance = _money(row["balance"])
    cur.execute("""
        INSERT INTO sms_wallet_transactions (school_id, kind, amount, balance_after, notification_log_id, note)
        VALUES (%s, 'debit', %s, %s, %s, %s);
    """, (school_id, -amount, balance, log_id, note))
    return balance


def _charge_for_batch(cur, school_id: int, batch: list, log_id: int):
    """Charges the school for a prepared batch inside the CALLER's open
    transaction. Returns None on success, or (needed, available) when the
    credit is too low (the caller must then roll back)."""
    total_parts = sum(p for _, _, p in batch)
    cost = _money(SMS_PRICE_PER_PART * total_parts)
    cur.execute("""
        UPDATE notification_log
        SET sms_parts = %s, price_per_part = %s, sms_charged = %s, billing_status = 'sending', last_progress_at = NOW()
        WHERE id = %s;
    """, (total_parts, SMS_PRICE_PER_PART, cost, log_id))
    if reserve_sms_funds(cur, school_id, cost, log_id, f"{len(batch)} SMS, {total_parts} part(s)") is None:
        return cost, get_sms_balance(cur, school_id)
    return None


def _record_progress(log_id: int, sent: int, failed: int, parts_sent: int):
    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    UPDATE notification_log SET sent_count = %s, failed_count = %s, parts_sent = %s, last_progress_at = NOW()
                    WHERE id = %s AND billing_status = 'sending';
                """, (sent, failed, parts_sent, log_id))
                conn.commit()
    except Exception as e:
        logger.error(f"Could not record SMS send progress for log {log_id}: {e}")


def _settle_sms_send(log_id: int, school_id: int, sent: int, failed: int, parts_sent: int, failed_parts: int):
    """Final accounting once every message was attempted: refunds the parts
    that did not go out. The status flip happens first and only one caller
    can win it, so a send can never be refunded twice."""
    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT price_per_part FROM notification_log WHERE id = %s;", (log_id,))
            row = cur.fetchone()
            price = _money(row["price_per_part"]) if row and row["price_per_part"] is not None else SMS_PRICE_PER_PART
            refund = _money(price * failed_parts)
            cur.execute("""
                UPDATE notification_log
                SET sent_count = %s, failed_count = %s, parts_sent = %s, sms_refunded = %s, billing_status = 'settled', last_progress_at = NOW()
                WHERE id = %s AND billing_status = 'sending'
                RETURNING id;
            """, (sent, failed, parts_sent, refund, log_id))
            if cur.fetchone() and refund > 0:
                _apply_wallet_credit(cur, school_id, refund, "refund", log_id=log_id, note=f"{failed} message(s) could not be sent")
            conn.commit()


def reconcile_stuck_sms_sends() -> int:
    """Safety net for a send that was cut off (for example the server restarted
    mid-send during a deploy): once a send has shown no progress for 10 minutes,
    the school is refunded for everything that was charged but not sent. Safe
    to run any time and from several places at once; each send is claimed once."""
    handled = 0
    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("""
                SELECT id FROM notification_log
                WHERE billing_status = 'sending' AND COALESCE(last_progress_at, created_at) < NOW() - INTERVAL '10 minutes'
                LIMIT 50;
            """)
            for row in cur.fetchall():
                cur.execute("""
                    UPDATE notification_log SET billing_status = 'reconciled'
                    WHERE id = %s AND billing_status = 'sending' AND COALESCE(last_progress_at, created_at) < NOW() - INTERVAL '10 minutes'
                    RETURNING school_id, sms_charged, parts_sent, price_per_part;
                """, (row["id"],))
                claimed = cur.fetchone()
                if not claimed:
                    continue
                price = _money(claimed["price_per_part"]) if claimed["price_per_part"] is not None else SMS_PRICE_PER_PART
                refund = _money(claimed["sms_charged"]) - _money(price * claimed["parts_sent"])
                if refund > 0:
                    cur.execute("UPDATE notification_log SET sms_refunded = %s WHERE id = %s;", (refund, row["id"]))
                    _apply_wallet_credit(cur, claimed["school_id"], refund, "refund", log_id=row["id"], note="Send was interrupted - unsent messages refunded")
                handled += 1
            conn.commit()
    return handled


def _send_bulk_sms_task(batch: list, log_id: int, school_id: int):
    """Runs as a background task: sends each prepared (phone, text, parts) one
    at a time, saving progress after every message, then refunds the parts
    that failed. Kept as a plain function (not async) since send_sms is a
    blocking HTTP call - FastAPI runs this in a worker thread, so it doesn't
    hold up the page the admin already got back."""
    sent = failed = parts_sent = failed_parts = 0
    for phone, text, parts in batch:
        try:
            ok = bool(send_sms(phone, text))
        except Exception as e:
            logger.error(f"send_sms raised unexpectedly: {type(e).__name__}: {e}")
            ok = False
        if ok:
            sent += 1
            parts_sent += parts
        else:
            failed += 1
            failed_parts += parts
        _record_progress(log_id, sent, failed, parts_sent)
    try:
        _settle_sms_send(log_id, school_id, sent, failed, parts_sent, failed_parts)
    except Exception as e:
        # Money stays held rather than lost; reconcile_stuck_sms_sends() refunds
        # the unsent part from the saved progress after 10 minutes.
        logger.error(f"Could not settle SMS send {log_id}: {e}")


def _send_result_banner(sent, sms_live: bool) -> str:
    """What the admin is told right after pressing send. Only claims SMS are
    going out when they really are."""
    if not sent:
        return ""
    if sms_live:
        return ("<div class='bg-emerald-50 border border-emerald-200 text-emerald-800 text-xs px-4 py-2.5 rounded-xl'>✅ Saved to the learners' in-app notifications. "
                "The SMS are being sent in the background. Any SMS the provider does not accept are refunded to your SMS credit automatically.</div>")
    return ("<div class='bg-amber-50 border border-amber-200 text-amber-900 text-xs px-4 py-2.5 rounded-xl'>✅ Saved to the learners' in-app notifications.<br>"
            "⚠️ <strong>No SMS were sent.</strong> SMS sending is switched off, or not set up yet, on this server.</div>")


def _sms_error_banner(sms_error, need, have, school_id: int, can_top_up: bool) -> str:
    if sms_error != "insufficient":
        return ""
    try:
        need_v, have_v = _money(Decimal(str(need))), _money(Decimal(str(have)))
        detail = f"This needs KES {need_v} of SMS credit but the balance is KES {have_v}."
    except Exception:
        detail = "There is not enough SMS credit."
    action = (f'<a href="/admin/sms-wallet/{school_id}" class="underline font-bold">Top up SMS credit</a>' if can_top_up
              else "Please ask your school admin to top up the SMS credit.")
    return f'<div class="bg-rose-50 border border-rose-200 text-rose-800 text-xs px-4 py-3 rounded-xl">⚠️ Not sent. {detail} Nothing was sent and nothing was charged. {action}</div>'


def _sms_credit_box(balance: Decimal, school_id: int, can_top_up: bool, extra: str = "") -> str:
    link = f' · <a href="/admin/sms-wallet/{school_id}" class="underline font-semibold">Top up</a>' if can_top_up else ""
    return (f'<div class="bg-white border border-slate-200 rounded-2xl p-4 text-xs text-slate-600">'
            f'<p class="font-bold text-slate-800">💳 SMS credit: KES {balance}{link}</p>'
            f'<p class="mt-1">KES {SMS_PRICE_PER_PART} per SMS part (up to 160 characters is 1 part). Messages go out from a no-reply sender; parents cannot reply. Messages that fail are refunded automatically.</p>{extra}</div>')


def _parent_phones_for_student(student: dict) -> list:
    """Both phone numbers if both are on file, deduplicated (a family
    that entered the same number for both mother and father shouldn't
    get charged twice for the same message)."""
    phones = {student.get('mother_phone'), student.get('father_phone')}
    return [p for p in phones if p]


# ============================================================
# Send Progress Reports — a personalized SMS per student,
# summarizing their current assessment cycle's results.
# ============================================================

@router.get("/admin/notifications/progress-reports/{school_id}", response_class=HTMLResponse)
def progress_reports_preview(school_id: int, request: Request, grade_name: str, education_level: str, stream: str, sms_error: str = None, need: str = None, have: str = None, sending: str = None):
    auth_error = require_school_session(request, school_id)
    if auth_error:
        return auth_error

    viewer = get_current_session_user(request)
    if viewer and viewer.get('role') == 'staff':
        with get_db_connection() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                class_keys = get_teacher_class_keys(cur, school_id, viewer['id'])
        if not teacher_can_access_class(class_keys, grade_name, education_level, stream):
            raise HTTPException(status_code=403, detail="You're not connected to this class.")

    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT name FROM schools WHERE id = %s;", (school_id,))
            school = cur.fetchone()

            cur.execute("SELECT active_term, active_year, active_cycle FROM school_settings WHERE school_id = %s;", (school_id,))
            settings = cur.fetchone() or {}
            active_term = settings.get('active_term') or 'Term 1'
            active_year = settings.get('active_year') or 2026
            active_cycle = settings.get('active_cycle') or 'Opener'

            cur.execute("""
                SELECT s.id, s.admission_number, s.first_name, s.middle_name, s.last_name, s.mother_phone, s.father_phone,
                       AVG(sc.raw_score) AS avg_score, COUNT(sc.id) AS subject_count
                FROM students s
                JOIN classes c ON s.class_id = c.id
                LEFT JOIN student_scores sc ON sc.student_id = s.id AND sc.term = %s AND sc.year = %s AND sc.cycle_name = %s
                WHERE s.school_id = %s AND c.grade_name = %s AND c.education_level = %s
                  AND (%s = 'SINGLE STREAM' OR s.stream = %s) AND (s.status IS NULL OR s.status != 'GRADUATED')
                GROUP BY s.id
                ORDER BY s.admission_number ASC;
            """, (active_term, active_year, active_cycle, school_id, grade_name, education_level, stream, stream))
            students = cur.fetchall()

    has_marks = [s for s in students if s['subject_count'] and s['subject_count'] > 0]
    # What will really be sent: one SMS per learner per parent phone (two
    # siblings who share a phone each get their own message), so count those
    # pairs rather than unique phone numbers.
    sms_total = sum(len(_parent_phones_for_student(s)) for s in has_marks)

    can_top_up = not (viewer and viewer.get('role') == 'staff')
    sms_live = SMS_SENDING_ENABLED and is_sms_configured()
    billing_html = _sms_error_banner(sms_error, need, have, school_id, can_top_up)
    can_afford = True
    if sms_live and sms_total:
        parts_total = sum(
            sms_parts(_final_sms_text(_build_progress_report_message(
                school['name'] if school else 'Elimu Hub', full_student_name(s), active_cycle, active_term, active_year,
                float(s['avg_score']), s['subject_count']))) * len(_parent_phones_for_student(s))
            for s in has_marks)
        cost = _money(SMS_PRICE_PER_PART * parts_total)
        with get_db_connection() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                balance = get_sms_balance(cur, school_id)
        can_afford = balance >= cost
        billing_html += _sms_credit_box(balance, school_id, can_top_up,
            f'<p class="mt-2 font-bold {"text-slate-800" if can_afford else "text-rose-700"}">This send: {sms_total} SMS, {parts_total} part(s) = KES {cost}'
            f'{"" if can_afford else " - not enough credit"}</p>')

    rows_html = "".join(f"""
        <tr class="border-b border-slate-100 text-sm">
            <td class="p-2.5 font-semibold text-slate-700">{esc(full_student_name(s))}</td>
            <td class="p-2.5 text-center">{f"{float(s['avg_score']):.0f}%" if s['avg_score'] is not None else "<span class='text-slate-300 italic text-xs'>No marks yet</span>"}</td>
            <td class="p-2.5 text-center">{len(_parent_phones_for_student(s))} phone(s)</td>
        </tr>
        """ for s in students)

    section_label = grade_name if (not stream or stream.upper() == "SINGLE STREAM") else f"{grade_name} {stream}"
    encoded_grade, encoded_level, encoded_stream = urllib.parse.quote(grade_name), urllib.parse.quote(education_level), urllib.parse.quote(stream)

    return f"""
    <!DOCTYPE html>
    <html>
    <head><meta name="viewport" content="width=device-width, initial-scale=1.0"><title>Elimu Hub | Send Progress Reports</title><script src="https://cdn.jsdelivr.net/npm/@tailwindcss/browser@4"></script></head>
    <body class="bg-slate-100 min-h-screen p-4 sm:p-8">
        <div class="max-w-2xl mx-auto space-y-4">
            <div class="bg-white p-6 rounded-2xl border shadow-xs">
                <h2 class="text-lg font-black text-slate-800">📲 Send Progress Reports</h2>
                <p class="text-xs text-slate-400">{esc(section_label)} — {esc(active_cycle)}, {esc(active_term)} {active_year}</p>
            </div>

            <div class="bg-indigo-50 border border-indigo-200 rounded-2xl p-4">
                <p class="text-sm font-bold text-indigo-800">{sms_total} SMS will be sent</p>
                <p class="text-xs text-indigo-600 mt-1">{len(has_marks)} of {len(students)} learner(s) have marks recorded for {esc(active_cycle)}. Only they'll get a message — the rest have nothing to report yet.</p>
            </div>

            {_send_result_banner(sending, sms_live)}
            {billing_html}

            <div class="bg-white rounded-2xl border shadow-xs overflow-hidden">
                <table class="w-full text-left border-collapse">
                    <thead><tr class="border-b-2 text-[11px] uppercase text-slate-400"><th class="p-2.5">Learner</th><th class="p-2.5 text-center">{esc(active_cycle)} Average</th><th class="p-2.5 text-center">Parent Contacts</th></tr></thead>
                    <tbody>{rows_html or "<tr><td colspan='3' class='p-4 text-center text-slate-400 italic text-xs'>No learners in this class.</td></tr>"}</tbody>
                </table>
            </div>

            <form action="/api/v1/notifications/progress-reports/{school_id}" method="post" onsubmit="return confirm('Send {sms_total} SMS now? This cannot be undone once sent.');">
                <input type="hidden" name="grade_name" value="{esc(grade_name)}">
                <input type="hidden" name="education_level" value="{esc(education_level)}">
                <input type="hidden" name="stream" value="{esc(stream)}">
                <button type="submit" {"disabled" if (not sms_total or not can_afford) else ""} class="w-full bg-indigo-700 hover:bg-indigo-800 disabled:bg-slate-300 disabled:cursor-not-allowed text-white font-bold py-3 rounded-xl text-sm transition">Send {sms_total} SMS Now</button>
            </form>
        </div>
    </body>
    </html>
    """


@router.post("/api/v1/notifications/progress-reports/{school_id}")
async def progress_reports_send(school_id: int, request: Request, background_tasks: BackgroundTasks):
    auth_error = require_school_session(request, school_id)
    if auth_error:
        return auth_error

    form = await request.form()
    grade_name = form.get("grade_name", "")
    education_level = form.get("education_level", "")
    stream = form.get("stream", "") or "SINGLE STREAM"

    viewer = get_current_session_user(request)
    if viewer and viewer.get('role') == 'staff':
        with get_db_connection() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                class_keys = get_teacher_class_keys(cur, school_id, viewer['id'])
        if not teacher_can_access_class(class_keys, grade_name, education_level, stream):
            raise HTTPException(status_code=403, detail="You're not connected to this class.")

    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT name FROM schools WHERE id = %s;", (school_id,))
            school = cur.fetchone()

            cur.execute("SELECT active_term, active_year, active_cycle FROM school_settings WHERE school_id = %s;", (school_id,))
            settings = cur.fetchone() or {}
            active_term = settings.get('active_term') or 'Term 1'
            active_year = settings.get('active_year') or 2026
            active_cycle = settings.get('active_cycle') or 'Opener'

            cur.execute("""
                SELECT s.id, s.first_name, s.middle_name, s.last_name, s.mother_phone, s.father_phone,
                       AVG(sc.raw_score) AS avg_score, COUNT(sc.id) AS subject_count
                FROM students s
                JOIN classes c ON s.class_id = c.id
                JOIN student_scores sc ON sc.student_id = s.id AND sc.term = %s AND sc.year = %s AND sc.cycle_name = %s
                WHERE s.school_id = %s AND c.grade_name = %s AND c.education_level = %s
                  AND (%s = 'SINGLE STREAM' OR s.stream = %s) AND (s.status IS NULL OR s.status != 'GRADUATED')
                GROUP BY s.id;
            """, (active_term, active_year, active_cycle, school_id, grade_name, education_level, stream, stream))
            students = cur.fetchall()

            recipients = []
            for s in students:
                student_name = full_student_name(s)
                # In-app: always written, regardless of SMS status — a
                # learner sees this the moment they next open their
                # portal, independent of any SMS provider at all. Richer
                # than the SMS version since there's no per-segment cost
                # or length constraint here.
                cur.execute("""
                    INSERT INTO learner_notifications (school_id, student_id, title, message)
                    VALUES (%s, %s, %s, %s);
                """, (
                    school_id, s['id'],
                    f"{active_cycle} Results Ready",
                    f"Your {active_cycle} results for {active_term} {active_year} are in — average {float(s['avg_score']):.0f}% across {s['subject_count']} subject(s). Check your Performance section for the full breakdown."
                ))
                for phone in _parent_phones_for_student(s):
                    recipients.append((phone, {
                        'school_name': school['name'] if school else 'Elimu Hub',
                        'student_name': student_name,
                        'cycle': active_cycle, 'term': active_term, 'year': active_year,
                        'avg_score': float(s['avg_score']), 'subject_count': s['subject_count'],
                    }))

            cur.execute("""
                INSERT INTO notification_log (school_id, kind, grade_name, education_level, stream, message_preview, recipient_count, sent_by_user_id)
                VALUES (%s, 'progress_report', %s, %s, %s, %s, %s, %s) RETURNING id;
            """, (school_id, grade_name, education_level, stream, f"Progress reports for {active_cycle} {active_term} {active_year}", len(recipients), viewer['id'] if viewer else None))
            log_id = cur.fetchone()['id']

            # Charge the school's SMS credit in the SAME transaction as the
            # in-app notifications and the log row: either all of it is saved
            # or (not enough credit) none of it is.
            batch = _prepare_sms_batch(recipients, _build_progress_report_message, school['name'] if school else 'Elimu Hub') if (SMS_SENDING_ENABLED and is_sms_configured()) else []
            shortfall = _charge_for_batch(cur, school_id, batch, log_id) if batch else None
            if shortfall:
                conn.rollback()
            else:
                conn.commit()

    encoded_grade, encoded_level, encoded_stream = urllib.parse.quote(grade_name), urllib.parse.quote(education_level), urllib.parse.quote(stream)
    if shortfall:
        return RedirectResponse(url=f"/admin/notifications/progress-reports/{school_id}?grade_name={encoded_grade}&education_level={encoded_level}&stream={encoded_stream}&sms_error=insufficient&need={shortfall[0]}&have={shortfall[1]}", status_code=303)
    if batch:
        background_tasks.add_task(_send_bulk_sms_task, batch, log_id, school_id)
    return RedirectResponse(url=f"/admin/notifications/progress-reports/{school_id}?grade_name={encoded_grade}&education_level={encoded_level}&stream={encoded_stream}&sending=1", status_code=303)


# ============================================================
# Send Custom Notification — one free-text message to a chosen
# audience: a specific class, or (admin only) the whole school.
# ============================================================

@router.get("/admin/notifications/custom/{school_id}", response_class=HTMLResponse)
def custom_notification_form(school_id: int, request: Request, sent: str = None, sms_error: str = None, need: str = None, have: str = None):
    auth_error = require_school_session(request, school_id)
    if auth_error:
        return auth_error

    viewer = get_current_session_user(request)
    is_admin = not (viewer and viewer.get('role') == 'staff')

    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT name FROM schools WHERE id = %s;", (school_id,))
            school = cur.fetchone()

            if not is_admin:
                class_keys = get_teacher_class_keys(cur, school_id, viewer['id'])
            cur.execute("""
                SELECT DISTINCT c.grade_name, c.education_level, COALESCE(s.stream, 'SINGLE STREAM') AS stream
                FROM classes c LEFT JOIN students s ON s.class_id = c.id AND s.school_id = %s AND (s.status IS NULL OR s.status != 'GRADUATED')
                ORDER BY c.grade_name ASC, stream ASC;
            """, (school_id,))
            all_classes = cur.fetchall()

    if not is_admin:
        allowed_classes = [c for c in all_classes if teacher_can_access_class(class_keys, c['grade_name'], c['education_level'], c['stream'])]
    else:
        allowed_classes = all_classes

    sms_live = SMS_SENDING_ENABLED and is_sms_configured()
    custom_billing_html = _sms_error_banner(sms_error, need, have, school_id, is_admin)
    if sms_live:
        with get_db_connection() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                custom_billing_html += _sms_credit_box(get_sms_balance(cur, school_id), school_id, is_admin)

    class_options = "".join(
        f"<option value='{esc(c['grade_name'])}|{esc(c['education_level'])}|{esc(c['stream'])}'>{esc(c['grade_name'])}{' ' + esc(c['stream']) if c['stream'] != 'SINGLE STREAM' else ''} ({esc(c['education_level'])})</option>"
        for c in allowed_classes
    )

    return f"""
    <!DOCTYPE html>
    <html>
    <head><meta name="viewport" content="width=device-width, initial-scale=1.0"><title>Elimu Hub | Send Notification</title><script src="https://cdn.jsdelivr.net/npm/@tailwindcss/browser@4"></script></head>
    <body class="bg-slate-100 min-h-screen p-4 sm:p-8">
        <div class="max-w-lg mx-auto space-y-4">
            <div class="bg-white p-6 rounded-2xl border shadow-xs">
                <h2 class="text-lg font-black text-slate-800">📢 Send Notification</h2>
                <p class="text-xs text-slate-400">{esc(school['name'] if school else '')}</p>
            </div>

            {custom_billing_html}

            {_send_result_banner(sent, sms_live)}

            <form action="/api/v1/notifications/custom/{school_id}" method="post" class="bg-white p-6 rounded-2xl border shadow-xs space-y-3" onsubmit="return confirm('Send this message now? SMS costs apply per recipient, and this cannot be undone once sent.');">
                <div>
                    <label class="text-xs font-bold text-slate-600">Audience</label>
                    <select name="audience" class="w-full border p-2.5 rounded-lg mt-1 text-sm bg-white" required>
                        {"<option value='WHOLE_SCHOOL'>Whole School</option>" if is_admin else ""}
                        {class_options}
                    </select>
                </div>
                <div>
                    <label class="text-xs font-bold text-slate-600">Message</label>
                    <textarea name="message" rows="4" maxlength="480" placeholder="e.g. School closes for half-term break this Friday, 12th June. Learners resume on Monday, 22nd June." class="w-full border p-2.5 rounded-lg mt-1 text-sm" required></textarea>
                    <p class="text-[10px] text-slate-400 mt-1">Kept under 480 characters (about 3 SMS segments) — longer messages cost more per recipient. Your school's name is added to the start of every SMS automatically, so parents can see exactly who it is from.</p>
                </div>
                <button type="submit" class="w-full bg-indigo-700 hover:bg-indigo-800 text-white font-bold py-2.5 rounded-lg text-sm transition">Send</button>
            </form>
        </div>
    </body>
    </html>
    """


@router.post("/api/v1/notifications/custom/{school_id}")
async def custom_notification_send(school_id: int, request: Request, background_tasks: BackgroundTasks):
    auth_error = require_school_session(request, school_id)
    if auth_error:
        return auth_error

    form = await request.form()
    audience = (form.get("audience") or "").strip()
    message = (form.get("message") or "").strip()[:480]
    if not audience or not message:
        raise HTTPException(status_code=400, detail="Audience and message are both required.")

    viewer = get_current_session_user(request)
    is_admin = not (viewer and viewer.get('role') == 'staff')

    if audience == "WHOLE_SCHOOL" and not is_admin:
        raise HTTPException(status_code=403, detail="Only an admin can message the whole school.")

    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            if audience == "WHOLE_SCHOOL":
                grade_name, education_level, stream = None, None, None
                cur.execute("""
                    SELECT s.id, s.mother_phone, s.father_phone FROM students s
                    WHERE s.school_id = %s AND (s.status IS NULL OR s.status != 'GRADUATED');
                """, (school_id,))
            else:
                grade_name, education_level, stream = audience.split("|")
                if not is_admin:
                    class_keys = get_teacher_class_keys(cur, school_id, viewer['id'])
                    if not teacher_can_access_class(class_keys, grade_name, education_level, stream):
                        raise HTTPException(status_code=403, detail="You're not connected to this class.")
                cur.execute("""
                    SELECT s.id, s.mother_phone, s.father_phone FROM students s
                    JOIN classes c ON s.class_id = c.id
                    WHERE s.school_id = %s AND c.grade_name = %s AND c.education_level = %s
                      AND (%s = 'SINGLE STREAM' OR s.stream = %s) AND (s.status IS NULL OR s.status != 'GRADUATED');
                """, (school_id, grade_name, education_level, stream, stream))
            student_rows = cur.fetchall()

            # In-app: one row per STUDENT, not deduplicated by phone —
            # unlike the SMS side below, each learner should see this in
            # their own portal regardless of whether they share a parent
            # phone with a sibling. Always written regardless of SMS
            # status.
            for s in student_rows:
                cur.execute("""
                    INSERT INTO learner_notifications (school_id, student_id, title, message)
                    VALUES (%s, %s, %s, %s);
                """, (school_id, s['id'], "School Notification", message))

            # Deduplicated across every student — unlike progress reports
            # (a personalized message per learner, where a shared phone
            # correctly gets one message per child), this is the exact
            # same message for everyone, so a parent with two children in
            # the audience should only be charged for it once.
            unique_phones = set()
            for r in student_rows:
                unique_phones.update(p for p in (r['mother_phone'], r['father_phone']) if p)
            recipients = [(phone, {}) for phone in unique_phones]

            cur.execute("""
                INSERT INTO notification_log (school_id, kind, grade_name, education_level, stream, message_preview, recipient_count, sent_by_user_id)
                VALUES (%s, 'custom', %s, %s, %s, %s, %s, %s) RETURNING id;
            """, (school_id, grade_name, education_level, stream, message[:200], len(recipients), viewer['id'] if viewer else None))
            log_id = cur.fetchone()['id']

            # Same all-or-nothing charge as progress reports (see there).
            cur.execute("SELECT name FROM schools WHERE id = %s;", (school_id,))
            school_row = cur.fetchone()
            batch = _prepare_sms_batch(recipients, message, school_row['name'] if school_row else 'Elimu Hub') if (SMS_SENDING_ENABLED and is_sms_configured()) else []
            shortfall = _charge_for_batch(cur, school_id, batch, log_id) if batch else None
            if shortfall:
                conn.rollback()
            else:
                conn.commit()

    if shortfall:
        return RedirectResponse(url=f"/admin/notifications/custom/{school_id}?sms_error=insufficient&need={shortfall[0]}&have={shortfall[1]}", status_code=303)
    if batch:
        background_tasks.add_task(_send_bulk_sms_task, batch, log_id, school_id)

    return RedirectResponse(url=f"/admin/notifications/custom/{school_id}?sent=1", status_code=303)


# ============================================================
# School Newsletter — longer-form posts every learner at the
# school sees in their portal. Admin-only to publish; every
# student sees the same shared feed, unlike notifications
# (per-recipient, with read/unread state).
# ============================================================

@router.get("/admin/newsletter/{school_id}", response_class=HTMLResponse)
def newsletter_management(school_id: int, request: Request, posted: str = None):
    auth_error = require_admin_session(request, school_id)
    if auth_error:
        return auth_error

    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT name FROM schools WHERE id = %s;", (school_id,))
            school = cur.fetchone()

            cur.execute("""
                SELECT n.id, n.title, n.body, n.created_at, u.full_name AS posted_by_name
                FROM school_newsletters n LEFT JOIN users u ON n.posted_by_user_id = u.id
                WHERE n.school_id = %s ORDER BY n.created_at DESC LIMIT 20;
            """, (school_id,))
            posts = cur.fetchall()

    posts_html = "".join(f"""
        <div class="bg-white p-4 rounded-2xl border shadow-xs mb-3">
            <div class="flex justify-between items-start">
                <h3 class="text-sm font-black text-slate-800">{esc(p['title'])}</h3>
                <form action="/api/v1/newsletter/delete/{school_id}/{p['id']}" method="post" onsubmit="return confirm('Delete this newsletter post? It will disappear from every learner\\'s portal immediately.');">
                    <button type="submit" class="text-[11px] font-bold text-rose-600 hover:underline">Delete</button>
                </form>
            </div>
            <p class="text-xs text-slate-600 mt-1.5 whitespace-pre-wrap">{esc(p['body'])}</p>
            <p class="text-[10px] text-slate-400 mt-2">{p['created_at'].strftime('%d %b %Y, %I:%M %p')}{f" — posted by {esc(p['posted_by_name'])}" if p['posted_by_name'] else ""}</p>
            <a href="/admin/newsletter/{school_id}/print/{p['id']}" class="inline-block mt-2 bg-indigo-700 text-white text-xs font-bold px-3 py-2 rounded-lg">🖨️ Print for learners (with fees)</a>
        </div>
        """ for p in posts)

    return HTMLResponse(f"""
    <!DOCTYPE html>
    <html>
    <head><meta name="viewport" content="width=device-width, initial-scale=1.0"><title>Elimu Hub | School Newsletter</title><script src="https://cdn.jsdelivr.net/npm/@tailwindcss/browser@4"></script></head>
    <body class="bg-slate-100 min-h-screen p-4 sm:p-8">
        <div class="max-w-2xl mx-auto space-y-4">
            <div class="bg-white p-6 rounded-2xl border shadow-xs">
                <h2 class="text-lg font-black text-slate-800">📰 School Newsletter</h2>
                <p class="text-xs text-slate-400">{esc(school['name'] if school else '')} — every learner sees these posts in their Learner Portal.</p>
            </div>

            {"<div class='bg-emerald-50 border border-emerald-200 text-emerald-800 text-xs px-4 py-2.5 rounded-xl'>✅ Posted — every learner will see this the next time they open their portal.</div>" if posted else ""}

            <div class="bg-white p-6 rounded-2xl border shadow-xs">
                <h3 class="text-sm font-black text-slate-800 mb-3">+ New Post</h3>
                <form action="/api/v1/newsletter/{school_id}" method="post" class="space-y-3">
                    <div>
                        <label class="text-xs font-bold text-slate-600">Title</label>
                        <input type="text" name="title" placeholder="e.g. Term 2 Sports Day" class="w-full border p-2.5 rounded-lg mt-1 text-sm" required>
                    </div>
                    <div>
                        <label class="text-xs font-bold text-slate-600">Body</label>
                        <textarea name="body" rows="5" placeholder="Write the full post here — no length limit, unlike SMS." class="w-full border p-2.5 rounded-lg mt-1 text-sm" required></textarea>
                    </div>
                    <button type="submit" class="w-full bg-indigo-700 hover:bg-indigo-800 text-white font-bold py-2.5 rounded-lg text-sm transition">Publish</button>
                </form>
            </div>

            <div>
                <h3 class="text-xs font-bold uppercase tracking-wider text-slate-400 mb-2">Published Posts</h3>
                {posts_html or "<p class='text-xs text-slate-400 italic px-1'>Nothing published yet.</p>"}
            </div>
        </div>
    </body>
    </html>
    """)


@router.post("/api/v1/newsletter/{school_id}")
async def newsletter_publish(school_id: int, request: Request):
    auth_error = require_admin_session(request, school_id)
    if auth_error:
        return auth_error

    form = await request.form()
    title = (form.get("title") or "").strip()
    body = (form.get("body") or "").strip()
    if not title or not body:
        raise HTTPException(status_code=400, detail="Title and body are both required.")

    viewer = get_current_session_user(request)

    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO school_newsletters (school_id, title, body, posted_by_user_id)
                VALUES (%s, %s, %s, %s);
            """, (school_id, title, body, viewer['id'] if viewer else None))
            conn.commit()

    return RedirectResponse(url=f"/admin/newsletter/{school_id}?posted=1", status_code=303)


@router.post("/api/v1/newsletter/delete/{school_id}/{post_id}")
def newsletter_delete(school_id: int, post_id: int, request: Request):
    auth_error = require_admin_session(request, school_id)
    if auth_error:
        return auth_error

    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM school_newsletters WHERE id = %s AND school_id = %s;", (post_id, school_id))
            conn.commit()

    return RedirectResponse(url=f"/admin/newsletter/{school_id}", status_code=303)


# ============================================================
# SMS credit pages. The admin's own page shows the balance, how
# billing works and the history; the superadmin page credits a
# school after its M-Pesa payment is confirmed, and shows revenue.
# ============================================================
_TX_LABELS = {"topup": ("Top-up", "text-emerald-700"), "debit": ("SMS sent", "text-slate-700"), "refund": ("Refund", "text-indigo-700")}


@router.get("/admin/sms-wallet/{school_id}", response_class=HTMLResponse)
def sms_wallet_page(school_id: int, request: Request):
    auth_error = require_admin_session(request, school_id)
    if auth_error:
        return auth_error
    reconcile_stuck_sms_sends()

    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT name FROM schools WHERE id = %s;", (school_id,))
            school = cur.fetchone()
            balance = get_sms_balance(cur, school_id)
            cur.execute("""
                SELECT kind, amount, balance_after, reference, note, created_at
                FROM sms_wallet_transactions WHERE school_id = %s ORDER BY id DESC LIMIT 25;
            """, (school_id,))
            txs = cur.fetchall()

    rows = "".join(f"""
        <tr class="border-b border-slate-100 text-xs">
            <td class="p-2.5 text-slate-500">{esc(str(t['created_at'])[:16])}</td>
            <td class="p-2.5 font-semibold {_TX_LABELS.get(t['kind'], ('', 'text-slate-700'))[1]}">{esc(_TX_LABELS.get(t['kind'], (t['kind'], ''))[0])}</td>
            <td class="p-2.5 text-right font-mono {'text-emerald-700' if _money(t['amount']) > 0 else 'text-slate-700'}">{'+' if _money(t['amount']) > 0 else ''}{_money(t['amount'])}</td>
            <td class="p-2.5 text-right font-mono text-slate-500">{_money(t['balance_after'])}</td>
            <td class="p-2.5 text-slate-400">{esc(t['reference'] or t['note'] or '')}</td>
        </tr>""" for t in txs)

    try:
        from mpesa_routes import BILLING_ENFORCED, DARAJA_ENABLED
        online_topup_live = BILLING_ENFORCED and DARAJA_ENABLED
    except Exception:
        online_topup_live = False
    viewer = get_current_session_user(request)
    if online_topup_live:
        topup_html = f"""
                <h3 class="font-black text-slate-800">Top up with M-Pesa</h3>
                <p class="text-xs text-slate-500">You will get an M-Pesa prompt on your phone. Your credit is added the moment the payment is confirmed. KES 1,000 buys about {int(Decimal(1000) / SMS_PRICE_PER_PART)} SMS.</p>
                <form method="post" action="/admin/sms-wallet/{school_id}/topup" class="space-y-3">
                    <input type="tel" name="phone_number" placeholder="M-Pesa number, e.g. 07XXXXXXXX" value="{esc((viewer or {}).get('phone_number') or '')}" required class="w-full p-2.5 border rounded-lg bg-white text-sm">
                    <input type="number" name="amount" value="1000" min="50" max="150000" step="1" required class="w-full p-2.5 border rounded-lg bg-white text-sm">
                    <button type="submit" class="w-full bg-emerald-700 hover:bg-emerald-800 text-white py-2.5 rounded-xl text-sm font-bold transition">🚀 Top Up with M-Pesa</button>
                </form>"""
    else:
        topup_html = ""
    from jenga_routes import jenga_form_html
    from paystack_routes import paystack_form_html
    topup_html += jenga_form_html(school_id, "sms_topup", viewer, default_amount=1000, min_amount=50)
    topup_html += paystack_form_html(school_id, "sms_topup", viewer, default_amount=1000, min_amount=50)

    support_bits = [x for x in ((os.getenv("SUPPORT_PHONE") or "").strip(), (os.getenv("SUPPORT_EMAIL") or "").strip()) if x]
    contact = " · ".join(esc(x) for x in support_bits) or "Elimu Hub support"

    return f"""
    <!DOCTYPE html>
    <html>
    <head><meta name="viewport" content="width=device-width, initial-scale=1.0"><title>Elimu Hub | SMS Credit</title><script src="https://cdn.jsdelivr.net/npm/@tailwindcss/browser@4"></script></head>
    <body class="bg-slate-100 min-h-screen p-4 sm:p-8">
        <div class="max-w-2xl mx-auto space-y-4">
            <div class="bg-white p-6 rounded-2xl border shadow-xs">
                <h2 class="text-lg font-black text-slate-800">💳 SMS Credit</h2>
                <p class="text-xs text-slate-400">{esc(school['name'] if school else '')}</p>
                <p class="text-3xl font-black text-emerald-700 mt-3">KES {balance}</p>
                <p class="text-xs text-slate-500 mt-1">Available to send SMS to parents.</p>
            </div>

            <div class="bg-white p-6 rounded-2xl border shadow-xs text-sm text-slate-600 space-y-2">
                {topup_html}
                <h3 class="font-black text-slate-800">{"Other ways to top up" if topup_html else "How to top up"}</h3>
                <p>{"If M-Pesa does not work for you, pay" if topup_html else "Pay for SMS credit"} by M-Pesa, then send the M-Pesa confirmation code and your school name to <strong>{contact}</strong>. Your credit is added as soon as the payment is confirmed.</p>
                <h3 class="font-black text-slate-800 pt-2">How it works</h3>
                <ul class="list-disc pl-5 text-xs space-y-1">
                    <li>Each SMS costs <strong>KES {SMS_PRICE_PER_PART}</strong> per part. A message of up to 160 characters is 1 part; longer messages use more parts.</li>
                    <li>The cost is taken when you press send. If there is not enough credit, nothing is sent.</li>
                    <li>Any SMS that could not be sent is refunded to your credit automatically.</li>
                    <li>Messages are sent from a no-reply sender, and start with your school's name. Parents cannot reply to them.</li>
                </ul>
            </div>

            <div class="bg-white rounded-2xl border shadow-xs overflow-hidden">
                <h3 class="font-black text-slate-800 p-4 pb-2 text-sm">Recent activity</h3>
                <table class="w-full text-left border-collapse">
                    <thead><tr class="border-b-2 text-[11px] uppercase text-slate-400"><th class="p-2.5">Date</th><th class="p-2.5">Type</th><th class="p-2.5 text-right">KES</th><th class="p-2.5 text-right">Balance</th><th class="p-2.5">Details</th></tr></thead>
                    <tbody>{rows or "<tr><td colspan='5' class='p-4 text-center text-slate-400 italic text-xs'>No activity yet.</td></tr>"}</tbody>
                </table>
            </div>
        </div>
    </body>
    </html>
    """


_SUPER_RESULTS = {
    "credited": ("emerald", "✅ SMS credit added."),
    "duplicate": ("amber", "⚠️ That M-Pesa code was already used to credit a school. Nothing was added."),
    "invalid": ("rose", "⚠️ Check the school, the amount (more than 0) and the M-Pesa code (6 to 20 letters/numbers). Nothing was added."),
}


@router.get("/superadmin/sms-wallets", response_class=HTMLResponse)
def superadmin_sms_wallets(request: Request, result: str = None, n: str = None):
    auth_error = require_superadmin_session(request)
    if auth_error:
        return auth_error
    reconcile_stuck_sms_sends()

    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("""
                SELECT s.id, s.name, COALESCE(w.balance, 0) AS balance
                FROM schools s LEFT JOIN sms_wallets w ON w.school_id = s.id
                ORDER BY s.name ASC;
            """)
            schools = cur.fetchall()
            cur.execute("""
                SELECT COALESCE(SUM(sms_charged - sms_refunded), 0) AS revenue, COALESCE(SUM(parts_sent), 0) AS parts
                FROM notification_log WHERE billing_status IN ('settled', 'reconciled');
            """)
            totals = cur.fetchone()
            cur.execute("SELECT COALESCE(SUM(amount), 0) AS held FROM sms_wallet_transactions WHERE kind = 'topup';")
            topped_up = cur.fetchone()

    revenue = _money(totals["revenue"])
    parts = int(totals["parts"])
    est_cost = _money(SMS_PROVIDER_COST_PER_PART * parts)
    margin = revenue - est_cost
    price_warning = ""
    if SMS_PROVIDER_COST_PER_PART >= SMS_PRICE_PER_PART:
        price_warning = (f'<div class="bg-rose-50 border border-rose-200 text-rose-800 text-sm px-4 py-3 rounded-xl">⚠️ Your SMS provider cost (KES {SMS_PROVIDER_COST_PER_PART} per part, SMS_PROVIDER_COST_PER_PART) is '
                         f'not below what you charge schools (KES {SMS_PRICE_PER_PART}, SMS_PRICE_PER_PART). You would lose money on every SMS. Raise the price or check the cost figure.</div>')

    if result == "reconciled":
        try:
            count = int(n)
        except (TypeError, ValueError):
            count = 0
        banner_colour, banner_text = "emerald", f"✅ Checked interrupted sends: {count} refunded."
    else:
        banner_colour, banner_text = _SUPER_RESULTS.get(result or "", (None, None))
    banner = f'<div class="bg-{banner_colour}-50 border border-{banner_colour}-200 text-{banner_colour}-800 text-sm px-4 py-3 rounded-xl">{banner_text}</div>' if banner_colour else ""

    options = "".join(f"<option value='{s['id']}'>{esc(s['name'])} (KES {_money(s['balance'])})</option>" for s in schools)
    rows = "".join(f"<tr class='border-b border-slate-100 text-sm'><td class='p-2.5 font-semibold text-slate-700'>{esc(s['name'])}</td><td class='p-2.5 text-right font-mono'>{_money(s['balance'])}</td></tr>" for s in schools)

    return f"""
    <!DOCTYPE html>
    <html>
    <head><meta name="viewport" content="width=device-width, initial-scale=1.0"><title>Elimu Hub | SMS Credit (Superadmin)</title><script src="https://cdn.jsdelivr.net/npm/@tailwindcss/browser@4"></script></head>
    <body class="bg-slate-100 min-h-screen p-4 sm:p-8">
        <div class="max-w-3xl mx-auto space-y-4">
            <div class="bg-white p-6 rounded-2xl border shadow-xs">
                <h2 class="text-lg font-black text-slate-800">💳 SMS Credit - All Schools</h2>
                <div class="grid grid-cols-2 sm:grid-cols-4 gap-3 mt-4 text-center">
                    <div class="bg-slate-50 rounded-xl p-3"><p class="text-[10px] uppercase text-slate-400 font-bold">Collected from schools</p><p class="font-black text-slate-800">KES {revenue}</p></div>
                    <div class="bg-slate-50 rounded-xl p-3"><p class="text-[10px] uppercase text-slate-400 font-bold">SMS parts sent (accepted)</p><p class="font-black text-slate-800">{parts}</p></div>
                    <div class="bg-slate-50 rounded-xl p-3"><p class="text-[10px] uppercase text-slate-400 font-bold">Est. SMS provider cost</p><p class="font-black text-slate-800">KES {est_cost}</p></div>
                    <div class="bg-emerald-50 rounded-xl p-3"><p class="text-[10px] uppercase text-emerald-600 font-bold">Est. earnings</p><p class="font-black text-emerald-700">KES {margin}</p></div>
                </div>
                <p class="text-[11px] text-slate-400 mt-3">Earnings are an estimate: what schools were charged for SMS the provider accepted, minus KES {SMS_PROVIDER_COST_PER_PART} per part (set the real figure in SMS_PROVIDER_COST_PER_PART on Render). Total ever topped up: KES {_money(topped_up['held'])}. Keep your SMS provider (Celcom) balance funded, or sends will fail (schools are refunded automatically).</p>
            </div>

            {price_warning}

            {banner}

            <form action="/superadmin/sms-wallets/credit" method="post" class="bg-white p-6 rounded-2xl border shadow-xs space-y-3">
                <h3 class="font-black text-slate-800 text-sm">Add SMS credit after a confirmed M-Pesa payment</h3>
                <select name="school_id" class="w-full border p-2.5 rounded-lg text-sm bg-white" required>{options}</select>
                <input type="text" name="amount" inputmode="decimal" placeholder="Amount received (KES)" class="w-full border p-2.5 rounded-lg text-sm" required>
                <input type="text" name="reference" placeholder="M-Pesa confirmation code (e.g. SLK4X7Y9ZA)" class="w-full border p-2.5 rounded-lg text-sm uppercase" required>
                <button type="submit" class="w-full bg-emerald-700 hover:bg-emerald-800 text-white font-bold py-2.5 rounded-lg text-sm transition">Add credit</button>
            </form>

            <div class="bg-white rounded-2xl border shadow-xs overflow-hidden">
                <table class="w-full text-left border-collapse">
                    <thead><tr class="border-b-2 text-[11px] uppercase text-slate-400"><th class="p-2.5">School</th><th class="p-2.5 text-right">Balance (KES)</th></tr></thead>
                    <tbody>{rows or "<tr><td colspan='2' class='p-4 text-center text-slate-400 italic text-xs'>No schools.</td></tr>"}</tbody>
                </table>
            </div>

            <form action="/superadmin/sms-wallets/reconcile" method="post" class="text-center">
                <button type="submit" class="text-xs text-slate-500 underline">Check for interrupted sends and refund them</button>
            </form>
        </div>
    </body>
    </html>
    """


@router.post("/superadmin/sms-wallets/credit")
async def superadmin_sms_wallet_credit(request: Request):
    auth_error = require_superadmin_session(request)
    if auth_error:
        return auth_error
    form = await request.form()
    reference = (form.get("reference") or "").strip().upper()
    try:
        school_id = int(form.get("school_id"))
        amount = _money(Decimal(str((form.get("amount") or "").strip().replace(",", ""))))
        if not (Decimal("0") < amount <= Decimal("1000000")) or not re.fullmatch(r"[A-Z0-9]{6,20}", reference):
            raise ValueError("invalid")
    except Exception:
        return RedirectResponse(url="/superadmin/sms-wallets?result=invalid", status_code=303)

    viewer = get_current_session_user(request)
    outcome = "credited"
    try:
        with get_db_connection() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("SELECT id FROM schools WHERE id = %s;", (school_id,))
                if not cur.fetchone():
                    outcome = "invalid"
                elif credit_sms_wallet(cur, school_id, amount, reference, note="M-Pesa payment", user_id=viewer['id'] if viewer else None) is None:
                    outcome = "duplicate"
                conn.commit()
    except IntegrityError:
        outcome = "duplicate"
    return RedirectResponse(url=f"/superadmin/sms-wallets?result={outcome}", status_code=303)


@router.post("/superadmin/sms-wallets/reconcile")
async def superadmin_sms_wallet_reconcile(request: Request):
    auth_error = require_superadmin_session(request)
    if auth_error:
        return auth_error
    return RedirectResponse(url=f"/superadmin/sms-wallets?result=reconciled&n={reconcile_stuck_sms_sends()}", status_code=303)


# ============================================================
# Superadmin: send ONE test SMS and see exactly what the provider
# answered, plus whether the account has credit and which sender ID
# is in use. Costs one SMS; touches no school's credit or data.
# ============================================================
_SMS_TEST_MESSAGE = "Elimu Hub test message. If you can read this, SMS sending works. Do not reply."


def _sms_failure_hint(text: str) -> str:
    t = (text or "").lower()
    if "1004" in t or "low bulk credit" in t or "insufficient" in t:
        return "Your Celcom account is out of credit. Top it up in your Celcom dashboard, then try again."
    if "1006" in t or "4091" in t or "4092" in t or "invalid credentials" in t or "no api key" in t or "no partner id" in t:
        return "Celcom did not accept the credentials. Check CELCOM_PARTNER_ID and CELCOM_API_KEY on Render (use the pair from the GET API KEY & PARTNER ID button, no spaces)."
    if "1001" in t or "invalid sender" in t:
        return "Celcom does not recognise that sender ID. Check CELCOM_SENDER_ID matches the sender ID registered and approved on your Celcom account exactly."
    if "1003" in t or "invalid mobile" in t or "invalidphone" in t:
        return "Celcom says that is not a valid mobile number."
    if "1002" in t or "network not allowed" in t:
        return "Celcom says that mobile network is not enabled on your account. Ask Celcom to enable it."
    if "4090" in t or "internal error" in t or "1005" in t or "1007" in t or "system error" in t:
        return "Celcom had a temporary problem on its side. Wait a few minutes and try again."
    if "unrecognised reply" in t:
        return "Celcom's reply was not in the expected format, so the message was treated as NOT sent. Please send me the reply shown below."
    return ""


def _sms_test_page(result_html: str = "") -> str:
    diag = get_sms_diagnostics()
    creds_present = diag["provider"] == "celcom" and not ({"CELCOM_PARTNER_ID", "CELCOM_API_KEY"} & set(diag["missing"]))
    balance, balance_error = get_sms_provider_balance() if creds_present else (None, None)

    def row(icon, label, text):
        return f"<tr class='border-b border-slate-100 text-sm'><td class='p-2.5 w-8'>{icon}</td><td class='p-2.5 font-semibold text-slate-700'>{label}</td><td class='p-2.5 text-slate-600'>{text}</td></tr>"

    if not diag["known_provider"]:
        provider_text = f"<strong>unknown SMS_PROVIDER '{esc(diag['provider'])}': nothing can be sent</strong>. Remove SMS_PROVIDER on Render, or set it to celcom."
    elif diag["configured"]:
        provider_text = "credentials are all set"
    else:
        provider_text = f"<strong>not set up: nothing can be sent.</strong> Missing on Render: {esc(', '.join(diag['missing']))}"
    rows = [row("✅" if diag["configured"] else "❌", "SMS provider", f"{esc(diag['provider_label'])} - {provider_text}")]
    if diag["provider"] == "celcom":
        if balance is not None:
            rows.append(row("✅" if balance > 0 else "❌", "Celcom balance", f"{balance:,.2f} (as shown in your Celcom account)" + ("" if balance > 0 else " - <strong>no credit, Celcom will refuse to send</strong>")))
        elif creds_present:
            rows.append(row("❌", "Celcom balance", f"could not be read: {esc(balance_error)}"))
        rows.append(row("✅" if diag["sender_id"] else "❌", "Sender ID", esc(diag["sender_id"]) if diag["sender_id"] else "<strong>not set</strong>. Messages cannot be sent without the sender ID registered on your Celcom account (CELCOM_SENDER_ID)."))
    rows.append(row("✅" if SMS_SENDING_ENABLED else "⚠️", "Bulk sending to parents", "switched ON" if SMS_SENDING_ENABLED else "switched OFF (SMS_SENDING_ENABLED is not true). Bulk SMS to parents are NOT sent until you turn this on. This test works either way."))

    return f"""
    <!DOCTYPE html>
    <html>
    <head><meta name="viewport" content="width=device-width, initial-scale=1.0"><title>Elimu Hub | SMS Test</title><script src="https://cdn.jsdelivr.net/npm/@tailwindcss/browser@4"></script></head>
    <body class="bg-slate-100 min-h-screen p-4 sm:p-8">
        <div class="max-w-2xl mx-auto space-y-4">
            <div class="bg-white p-6 rounded-2xl border shadow-xs">
                <h2 class="text-lg font-black text-slate-800">📨 SMS Test</h2>
                <p class="text-xs text-slate-400 mb-3">Check your SMS setup, then send one real test message.</p>
                <table class="w-full text-left">{''.join(rows)}</table>
            </div>
            {result_html}
            <form method="post" action="/superadmin/sms-test" class="bg-white p-6 rounded-2xl border shadow-xs space-y-3">
                <h3 class="font-black text-slate-800 text-sm">Send a test SMS</h3>
                <input type="tel" name="phone_number" placeholder="Your phone, e.g. 07XXXXXXXX" required class="w-full border p-2.5 rounded-lg text-sm">
                <p class="text-[11px] text-slate-400">Sends: "{esc(_SMS_TEST_MESSAGE)}" and uses about one SMS of your Celcom credit. It does not touch any school's SMS credit.</p>
                <button type="submit" class="w-full bg-indigo-700 hover:bg-indigo-800 text-white font-bold py-2.5 rounded-lg text-sm transition">Send test SMS</button>
            </form>
        </div>
    </body>
    </html>
    """


@router.get("/superadmin/sms-test", response_class=HTMLResponse)
def superadmin_sms_test_page(request: Request):
    auth_error = require_superadmin_session(request)
    if auth_error:
        return auth_error
    return _sms_test_page()


@router.post("/superadmin/sms-test", response_class=HTMLResponse)
async def superadmin_sms_test_send(request: Request):
    auth_error = require_superadmin_session(request)
    if auth_error:
        return auth_error
    form = await request.form()
    number = _kenyan_phone_to_254(form.get("phone_number") or "")

    def box(colour, title, detail):
        return f'<div class="bg-{colour}-50 border border-{colour}-200 text-{colour}-900 text-sm px-4 py-3 rounded-xl space-y-1"><p class="font-bold">{title}</p>{detail}</div>'

    if not number:
        return _sms_test_page(box("rose", "❌ Not sent: that is not a valid Kenyan mobile number.", "<p class='text-xs'>Use a format like 0712345678.</p>"))
    if not is_sms_configured():
        # send_sms() would only LOG a pretend send here and report success, so
        # say plainly that nothing was sent.
        return _sms_test_page(box("rose", "❌ Nothing was sent: the SMS credentials are not set on this server.", f"<p class='text-xs'>Missing on Render: {esc(', '.join(get_sms_diagnostics()['missing']) or 'a valid SMS_PROVIDER')}</p>"))

    ok = send_sms(number, _SMS_TEST_MESSAGE)
    diag = get_sms_diagnostics()
    raw = diag["last_response"] or diag["last_error"] or "(no reply from the provider)"
    raw_html = f"<p class='text-[11px] text-slate-500 break-all'>The provider replied: {esc(raw)}</p>"
    if ok:
        result = box("emerald", "✅ Accepted by the SMS provider for sending.",
                     "<p class='text-xs'>This means Celcom took the message, not that it has reached the phone. Check your phone now, and the delivery report in your Celcom dashboard if nothing arrives within a minute or two.</p>" + raw_html)
    else:
        hint = _sms_failure_hint(f"{diag['last_error'] or ''} {diag['last_response'] or ''}")
        result = box("rose", "❌ NOT sent.", (f"<p class='text-xs font-semibold'>{esc(hint)}</p>" if hint else "") + f"<p class='text-xs'>{esc(diag['last_error'] or '')}</p>" + raw_html)
    return _sms_test_page(result)
