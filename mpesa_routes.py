"""
Daraja (M-Pesa) STK Push integration for Elimu Hub.

Scope is deliberately narrow — this module only ever COLLECTS money, never
sends it out, so it only implements Lipa Na M-Pesa Online (STK Push):

  1. School subscription — a flat fee, paid by a school admin, that unlocks
     the whole school for a period (termly or yearly). Stored as
     schools.subscription_expires_at.
  2. Scheme of work print/download — a small fee, paid by an individual
     teacher, that unlocks printing/downloading one specific scheme copy
     for the rest of that scheme's year. Stored as rows in
     scheme_print_unlocks, keyed by (copy_id, user_id, year) — a teacher
     who has already paid for e.g. Grade 4 Term 2 Mathematics this year
     can print/download it as many times as they like without paying
     again, but a future year's version of that same subject/grade is a
     new scheme_copies row (new upload → new master → new copy) and gets
     billed again on its own.

All prices (subscription termly/yearly amounts, scheme print price) are
set by the Super Admin at /superadmin/billing/settings and stored in the
billing_settings table — nothing money-related is hardcoded here.

  3. SMS credit — a school admin tops up the school's prepaid SMS credit (used for
     bulk SMS to parents, see notifications_routes.py). The full amount paid
     becomes SMS credit the moment Safaricom confirms it. Switched on by the same
     MPESA_BILLING_ENFORCED setting as everything else here. No receipt is issued
     for it; the top-up is recorded (with the M-Pesa code) in the school's SMS
     credit history.

Receipts: every successful school SUBSCRIPTION payment (not teacher wallet top-ups) issues a receipt in the name
of RECEIPT_BUSINESS_NAME (default "CoreDesk Technologies"). Optional extras to
print on it: RECEIPT_KRA_PIN, RECEIPT_ADDRESS, RECEIPT_PHONE, RECEIPT_EMAIL.
It is shown on screen, listed under "payment receipts", and emailed to the payer
(uses the same RESEND_API_KEY / RESEND_FROM_EMAIL as the rest of Elimu Hub).

Environment variables (set these on Render):
    MPESA_ENV                 "sandbox" or "production"        (default: sandbox)
    MPESA_CONSUMER_KEY        from your Daraja app
    MPESA_CONSUMER_SECRET     from your Daraja app
    MPESA_SHORTCODE           your Paybill/Till (sandbox default: 174379)
    MPESA_PASSKEY             your Lipa Na M-Pesa Online passkey
    MPESA_CALLBACK_URL        full public HTTPS URL Safaricom should POST
                               results to, INCLUDING the secret token, e.g.
                               https://elimuhub.onrender.com/api/v1/mpesa/callback?token=<MPESA_CALLBACK_SECRET>
    MPESA_CALLBACK_SECRET     a long random string (e.g. 48 hex characters).
                               Required in production. Safaricom does not sign
                               callbacks, so this secret in the URL is what
                               proves a "payment succeeded" message really came
                               from Safaricom and not from someone who read the
                               checkout id off their own browser's address bar.
"""

import os
import re
import json
import hmac
import csv
import io
import math
from decimal import Decimal, ROUND_CEILING
import threading
import base64
import logging
import datetime
import requests
from fastapi import APIRouter, Request, HTTPException, Form
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse, Response
from starlette.concurrency import run_in_threadpool

from shared import (
    esc,
    get_db_connection,
    RealDictCursor,
    require_school_session,
    require_admin_session,
    require_superadmin_session,
    get_current_session_user,
    get_dashboard_url,
)

router = APIRouter()
logger = logging.getLogger(__name__)

# Subscription plan durations — how long each plan lasts once paid. Not
# super-admin-editable (only the amounts are); these are fixed to match
# the Kenyan school calendar with a small buffer for late renewal.
SUBSCRIPTION_PLAN_DAYS = {
    "termly": 120,
    "yearly": 380,
}
SUBSCRIPTION_PLAN_LABELS = {
    "termly": "Per Term",
    "yearly": "Per Year",
}

# Master switch for actually charging anyone. Defaults to OFF, so pushing
# this doesn't suddenly block real teachers/admins at live schools from
# printing schemes or losing dashboard access before production M-Pesa
# credentials are ready. Flip MPESA_BILLING_ENFORCED=true on Render only
# once real Daraja production credentials are in place — until then,
# every paywall in this module is bypassed and everything stays free.
BILLING_ENFORCED = (os.getenv("MPESA_BILLING_ENFORCED") or "false").strip().lower() == "true"
# Set MPESA_DARAJA_ENABLED=false to hide the direct-Safaricom "Pay with M-Pesa"
# forms (e.g. while you have no Till yet and take M-Pesa through Jenga instead).
# Default is true, so nothing changes unless you set it.
DARAJA_ENABLED = (os.getenv("MPESA_DARAJA_ENABLED") or "true").strip().lower() != "false"

# --- Daraja config ---
MPESA_ENV = (os.getenv("MPESA_ENV") or "sandbox").strip().lower()
MPESA_CONSUMER_KEY = (os.getenv("MPESA_CONSUMER_KEY") or "").strip()
MPESA_CONSUMER_SECRET = (os.getenv("MPESA_CONSUMER_SECRET") or "").strip()
MPESA_SHORTCODE = (os.getenv("MPESA_SHORTCODE") or "174379").strip()
MPESA_PASSKEY = (os.getenv("MPESA_PASSKEY") or "").strip()
# Set this ONLY for a Buy Goods Till. MPESA_SHORTCODE is then the store / head
# office number Safaricom gave with the passkey. Leave empty for a Paybill.
MPESA_TILL_NUMBER = (os.getenv("MPESA_TILL_NUMBER") or "").strip()
MPESA_CALLBACK_URL = (os.getenv("MPESA_CALLBACK_URL") or "").strip()
MPESA_CALLBACK_SECRET = (os.getenv("MPESA_CALLBACK_SECRET") or "").strip()

MPESA_BASE_URL = (
    "https://api.safaricom.co.ke" if MPESA_ENV == "production"
    else "https://sandbox.safaricom.co.ke"
)


def bootstrap_mpesa_schema():
    """Creates/upgrades every table this module owns. Purely additive."""
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("ALTER TABLE schools ADD COLUMN IF NOT EXISTS subscription_expires_at TIMESTAMP;")

            # One-time backfill for schools that existed before this trial
            # feature was added — they have subscription_expires_at = NULL,
            # which would otherwise mean an abrupt cutoff to "no active
            # subscription" the instant billing is enforced, unlike new
            # signups which get a one-term trial automatically at creation
            # (see the registration route in main.py). This grants the same
            # one-term grace period retroactively, but the WHERE clause
            # makes it safe to re-run on every deploy — it only ever
            # touches a school that has NEVER had any subscription/trial
            # value set, so it never overwrites a real paid subscription
            # or a trial that's already been granted (including by this
            # same backfill running again on the next deploy).
            cur.execute("""
                UPDATE schools
                SET subscription_expires_at = NOW() + (%s || ' days')::INTERVAL
                WHERE subscription_expires_at IS NULL;
            """, (SUBSCRIPTION_PLAN_DAYS["termly"],))
            # Distinguishes "free trial" from "actually paid" purely for
            # display — both use subscription_expires_at as the single
            # source of truth for whether printing/subscription features
            # are unlocked, so is_school_subscription_active() and the
            # print-paywall gating never need to know or care which kind
            # of active period a school is in.
            cur.execute("ALTER TABLE schools ADD COLUMN IF NOT EXISTS subscription_is_trial BOOLEAN NOT NULL DEFAULT FALSE;")

            # Single-row settings table — Super Admin edits these amounts,
            # nothing about pricing lives in code.
            cur.execute("""
                CREATE TABLE IF NOT EXISTS billing_settings (
                    id INTEGER PRIMARY KEY DEFAULT 1,
                    subscription_termly_amount NUMERIC(10, 2) NOT NULL DEFAULT 4000,
                    subscription_yearly_amount NUMERIC(10, 2) NOT NULL DEFAULT 11000,
                    scheme_print_amount NUMERIC(10, 2) NOT NULL DEFAULT 20,
                    updated_at TIMESTAMP DEFAULT NOW(),
                    CONSTRAINT billing_settings_single_row CHECK (id = 1)
                );
            """)
            cur.execute("INSERT INTO billing_settings (id) VALUES (1) ON CONFLICT (id) DO NOTHING;")

            # Population-based subscription pricing. Purely additive, and the
            # mode DEFAULTS TO 'flat', so deploying this changes nothing for any
            # live school until the Super Admin deliberately switches the mode.
            cur.execute("ALTER TABLE billing_settings ADD COLUMN IF NOT EXISTS subscription_pricing_mode VARCHAR(20) NOT NULL DEFAULT 'flat';")
            cur.execute("ALTER TABLE billing_settings ADD COLUMN IF NOT EXISTS subscription_per_student_termly NUMERIC(10, 2) NOT NULL DEFAULT 0;")
            cur.execute("ALTER TABLE billing_settings ADD COLUMN IF NOT EXISTS subscription_per_student_yearly NUMERIC(10, 2) NOT NULL DEFAULT 0;")
            cur.execute("ALTER TABLE billing_settings ADD COLUMN IF NOT EXISTS subscription_minimum_termly NUMERIC(10, 2) NOT NULL DEFAULT 0;")
            cur.execute("ALTER TABLE billing_settings ADD COLUMN IF NOT EXISTS subscription_minimum_yearly NUMERIC(10, 2) NOT NULL DEFAULT 0;")

            # Public vs private school pricing. The per-learner columns above
            # are the PUBLIC school rates; these are the PRIVATE-school
            # defaults. Both default to 0 (= "not set"), so nothing changes
            # for anyone until the Super Admin fills them in.
            for _col in ("private_per_student_termly", "private_per_student_yearly",
                         "private_minimum_termly", "private_minimum_yearly"):
                cur.execute(f"ALTER TABLE billing_settings ADD COLUMN IF NOT EXISTS {_col} NUMERIC(10, 2) NOT NULL DEFAULT 0;")
            # A school's category. NULL = not declared yet (every school that
            # existed before this feature starts that way).
            cur.execute("ALTER TABLE schools ADD COLUMN IF NOT EXISTS ownership VARCHAR(10);")
            cur.execute("ALTER TABLE schools ADD COLUMN IF NOT EXISTS ownership_confirmed_at TIMESTAMP;")
            # Optional per-school agreed rate for PRIVATE schools (e.g. a deal
            # struck with a director). Blank figure = use the private default.
            cur.execute("""
                CREATE TABLE IF NOT EXISTS school_billing_terms (
                    school_id INTEGER PRIMARY KEY REFERENCES schools(id) ON DELETE CASCADE,
                    custom_per_student_termly NUMERIC(10, 2),
                    custom_per_student_yearly NUMERIC(10, 2),
                    custom_minimum_termly NUMERIC(10, 2),
                    custom_minimum_yearly NUMERIC(10, 2),
                    note TEXT,
                    updated_by_user_id INTEGER,
                    updated_at TIMESTAMP NOT NULL DEFAULT NOW()
                );
            """)

            cur.execute("""
                CREATE TABLE IF NOT EXISTS mpesa_transactions (
                    id SERIAL PRIMARY KEY,
                    school_id INTEGER NOT NULL REFERENCES schools(id) ON DELETE CASCADE,
                    initiated_by_user_id INTEGER,
                    purpose VARCHAR(30) NOT NULL,          -- 'subscription' or 'scheme_print'
                    reference_id INTEGER,                   -- copy_id for scheme_print, plan days for subscription
                    amount NUMERIC(10, 2) NOT NULL,
                    phone_number VARCHAR(20) NOT NULL,
                    account_reference VARCHAR(50),
                    merchant_request_id VARCHAR(100),
                    checkout_request_id VARCHAR(100) UNIQUE,
                    status VARCHAR(20) NOT NULL DEFAULT 'pending',  -- pending, completed, failed
                    mpesa_receipt_number VARCHAR(50),
                    result_desc TEXT,
                    created_at TIMESTAMP DEFAULT NOW(),
                    updated_at TIMESTAMP DEFAULT NOW()
                );
            """)

            # Snapshot of what a population-priced subscription payment was
            # based on (learner count and per-learner rate at the moment of
            # payment) — NULL for flat-rate payments and for every payment made
            # before this feature existed.
            cur.execute("ALTER TABLE mpesa_transactions ADD COLUMN IF NOT EXISTS student_count INTEGER;")
            cur.execute("ALTER TABLE mpesa_transactions ADD COLUMN IF NOT EXISTS unit_rate NUMERIC(10, 2);")
            # Which gateway took the payment: 'mpesa' (every existing row) or 'jenga'.
            cur.execute("ALTER TABLE mpesa_transactions ADD COLUMN IF NOT EXISTS provider VARCHAR(20) NOT NULL DEFAULT 'mpesa';")
            cur.execute("""
                CREATE TABLE IF NOT EXISTS jenga_ipn_log (
                    id SERIAL PRIMARY KEY,
                    order_reference VARCHAR(100),
                    bank_reference VARCHAR(100),
                    outcome VARCHAR(80) NOT NULL,
                    payload TEXT,
                    created_at TIMESTAMP NOT NULL DEFAULT NOW()
                );
            """)

            cur.execute("""
                CREATE TABLE IF NOT EXISTS scheme_print_unlocks (
                    id SERIAL PRIMARY KEY,
                    copy_id INTEGER NOT NULL REFERENCES scheme_copies(id) ON DELETE CASCADE,
                    user_id INTEGER NOT NULL,
                    school_id INTEGER NOT NULL REFERENCES schools(id) ON DELETE CASCADE,
                    year INTEGER NOT NULL,
                    unlocked_at TIMESTAMP DEFAULT NOW(),
                    UNIQUE (copy_id, user_id, year)
                );
            """)

            # Each teacher tops this up via M-Pesa whenever they like, then
            # unlocking a scheme's print/download just deducts from it
            # instantly — no separate M-Pesa prompt per scheme.
            cur.execute("""
                CREATE TABLE IF NOT EXISTS staff_wallets (
                    user_id INTEGER PRIMARY KEY,
                    school_id INTEGER NOT NULL REFERENCES schools(id) ON DELETE CASCADE,
                    balance NUMERIC(10, 2) NOT NULL DEFAULT 0,
                    updated_at TIMESTAMP DEFAULT NOW()
                );
            """)

            # One immutable receipt per completed payment (snapshot of what was
            # paid, to whom, and for what — never recalculated later).
            cur.execute("""
                CREATE TABLE IF NOT EXISTS payment_receipts (
                    id INTEGER PRIMARY KEY,
                    receipt_number VARCHAR(30) UNIQUE NOT NULL,
                    transaction_id INTEGER UNIQUE NOT NULL REFERENCES mpesa_transactions(id) ON DELETE CASCADE,
                    school_id INTEGER NOT NULL REFERENCES schools(id) ON DELETE CASCADE,
                    user_id INTEGER,
                    purpose VARCHAR(30) NOT NULL,
                    payer_name TEXT,
                    payer_email TEXT,
                    payer_phone VARCHAR(20),
                    description TEXT NOT NULL,
                    period_note TEXT,
                    amount NUMERIC(10, 2) NOT NULL,
                    mpesa_receipt_number VARCHAR(50),
                    email_status VARCHAR(20) NOT NULL DEFAULT 'pending',
                    issued_at TIMESTAMP NOT NULL
                );
            """)
            # NULL on older receipts, which were all M-Pesa.
            cur.execute("ALTER TABLE payment_receipts ADD COLUMN IF NOT EXISTS payment_method VARCHAR(60);")
            cur.execute("CREATE SEQUENCE IF NOT EXISTS payment_receipts_id_seq;")
            cur.execute("ALTER TABLE payment_receipts ALTER COLUMN id SET DEFAULT nextval('payment_receipts_id_seq');")
            cur.execute("ALTER SEQUENCE payment_receipts_id_seq OWNED BY payment_receipts.id;")
            conn.commit()


def get_billing_settings() -> dict:
    """Reads the Super Admin's current prices. Always returns a row —
    bootstrap_mpesa_schema guarantees one exists.

    Converts the NUMERIC columns to plain float rather than leaving them
    as psycopg2's default decimal.Decimal — several call sites do direct
    arithmetic against wallet balances (which are floats, see
    get_wallet_balance), and Python raises a TypeError on Decimal-minus-
    float rather than silently coercing one to the other. Converting
    once here means every caller gets a plain float automatically,
    instead of needing its own float() cast at every comparison site."""
    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT * FROM billing_settings WHERE id = 1;")
            row = dict(cur.fetchone())
    for key in ("subscription_termly_amount", "subscription_yearly_amount", "scheme_print_amount",
                "subscription_per_student_termly", "subscription_per_student_yearly",
                "subscription_minimum_termly", "subscription_minimum_yearly",
                "private_per_student_termly", "private_per_student_yearly",
                "private_minimum_termly", "private_minimum_yearly"):
        row[key] = float(row[key])
    return row


# ---------------------------------------------------------------------
# Subscription pricing — flat rate OR by school population.
#
# The amount a school is charged is ALWAYS calculated here, on the server,
# at the moment the payment is started. The browser never sends an amount.
# That figure is stored on the mpesa_transactions row, and the Safaricom
# callback is checked against that stored figure, so what the school is
# asked to pay is exactly what gets credited.
# ---------------------------------------------------------------------

def resolve_school_rates(settings: dict, ownership, custom, plan: str):
    """Which per-learner rate and minimum fee apply to one school for one
    plan. Returns (rate, minimum, source).

      public school   -> the public rates
      private school  -> the private defaults, except any figure the Super
                         Admin has agreed with that school (custom), which
                         replaces it field by field
      no category yet -> (None, None, 'unclassified'): the school can't be
                         billed until a super admin classifies it
    """
    if ownership == "public":
        return (settings["subscription_per_student_%s" % plan], settings["subscription_minimum_%s" % plan], "public")
    if ownership == "private":
        rate, minimum, source = settings["private_per_student_%s" % plan], settings["private_minimum_%s" % plan], "private"
        if custom:
            if custom.get("custom_per_student_%s" % plan) is not None:
                rate, source = custom["custom_per_student_%s" % plan], "agreed"
            if custom.get("custom_minimum_%s" % plan) is not None:
                minimum, source = custom["custom_minimum_%s" % plan], "agreed"
        return (rate, minimum, source)
    return (None, None, "unclassified")


def calculate_subscription_amount(settings: dict, student_count: int, plan: str, school_pricing: dict = None) -> dict:
    """Pure function (no database) — easy to test.

    flat mode        -> the Super Admin's flat termly/yearly amount, unchanged
                        from how this system has always charged.
    per_student mode -> learners x per-learner rate (public / private /
                        agreed — see resolve_school_rates), but never less
                        than the minimum fee, rounded UP to a whole shilling
                        (STK Push only accepts whole shillings).

    `school_pricing` is {'ownership': 'public'|'private'|None, 'custom': {...}|None}.
    Left out, the school is priced as a public school (the original behaviour).
    """
    if plan not in ("termly", "yearly"):
        raise ValueError("Unknown plan.")
    student_count = max(int(student_count or 0), 0)

    if settings.get("subscription_pricing_mode") != "per_student":
        flat = settings["subscription_termly_amount"] if plan == "termly" else settings["subscription_yearly_amount"]
        return {"mode": "flat", "students": student_count, "rate": None,
                "minimum": None, "minimum_applied": False, "amount": flat, "source": None}

    pricing = school_pricing or {"ownership": "public", "custom": None}
    rate_f, min_f, source = resolve_school_rates(settings, pricing.get("ownership"), pricing.get("custom"), plan)
    if source == "unclassified":
        return {"mode": "per_student", "students": student_count, "rate": None,
                "minimum": None, "minimum_applied": False, "amount": 0, "source": source}

    rate = Decimal(str(rate_f))
    minimum = Decimal(str(min_f))
    raw = rate * student_count
    charged = max(raw, minimum)
    return {"mode": "per_student", "students": student_count, "rate": float(rate),
            "minimum": float(minimum), "minimum_applied": raw < minimum,
            "amount": int(charged.to_integral_value(rounding=ROUND_CEILING)), "source": source}


def get_school_pricing(cur, school_id: int) -> dict:
    """A school's category and any agreed (custom) rate, for pricing."""
    cur.execute("SELECT ownership FROM schools WHERE id = %s;", (school_id,))
    row = cur.fetchone()
    ownership = row["ownership"] if row else None
    cur.execute("""
        SELECT custom_per_student_termly, custom_per_student_yearly, custom_minimum_termly, custom_minimum_yearly
        FROM school_billing_terms WHERE school_id = %s;
    """, (school_id,))
    t = cur.fetchone()
    custom = {k: (float(v) if v is not None else None) for k, v in dict(t).items()} if t else None
    return {"ownership": ownership, "custom": custom}


def count_billable_students(cur, school_id: int) -> int:
    """Learners who count towards a school's subscription: every learner
    except those already GRADUATED. This is the same definition the Super
    Admin portal already uses for its 'Students' column, so the number a
    school is billed on always matches the number you see there."""
    cur.execute("""
        SELECT COUNT(*) AS n FROM students
        WHERE school_id = %s AND (status IS NULL OR status != 'GRADUATED');
    """, (school_id,))
    return int(cur.fetchone()["n"])


def get_subscription_quotes(school_id: int, settings: dict = None) -> dict:
    """{'termly': quote, 'yearly': quote} for one school — its learner count,
    its category and any agreed rate are all read here, on the server."""
    settings = settings or get_billing_settings()
    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            students = count_billable_students(cur, school_id)
            pricing = get_school_pricing(cur, school_id)
    return {plan: calculate_subscription_amount(settings, students, plan, pricing) for plan in ("termly", "yearly")}


def _normalize_msisdn(phone: str) -> str:
    """Daraja wants 2547XXXXXXXX / 2541XXXXXXXX with no plus, no spaces.
    Accepts however a Kenyan number is typically typed (07..., 01...,
    +254..., 254...) and normalizes it."""
    digits = re.sub(r"\D", "", phone or "")
    if digits.startswith("0") and len(digits) == 10:
        return "254" + digits[1:]
    if digits.startswith("254") and len(digits) == 12:
        return digits
    if digits.startswith("7") or digits.startswith("1"):
        if len(digits) == 9:
            return "254" + digits
    return digits


def _get_access_token() -> str:
    if not MPESA_CONSUMER_KEY or not MPESA_CONSUMER_SECRET:
        raise RuntimeError("MPESA_CONSUMER_KEY / MPESA_CONSUMER_SECRET are not set.")

    resp = requests.get(
        f"{MPESA_BASE_URL}/oauth/v1/generate?grant_type=client_credentials",
        auth=(MPESA_CONSUMER_KEY, MPESA_CONSUMER_SECRET),
        timeout=15,
    )
    resp.raise_for_status()
    return resp.json()["access_token"]


def _initiate_stk_push(phone: str, amount: int, account_reference: str, transaction_desc: str) -> dict:
    """Calls Daraja's STK Push endpoint. Returns the raw JSON response,
    which on success contains MerchantRequestID and CheckoutRequestID —
    the callback later arrives keyed by CheckoutRequestID."""
    if not MPESA_SHORTCODE or not MPESA_PASSKEY:
        raise RuntimeError("MPESA_SHORTCODE / MPESA_PASSKEY are not set.")
    if not MPESA_CALLBACK_URL:
        raise RuntimeError("MPESA_CALLBACK_URL is not set.")
    if MPESA_ENV == "production" and not MPESA_CALLBACK_SECRET:
        raise RuntimeError("MPESA_CALLBACK_SECRET is not set (required in production).")
    if MPESA_CALLBACK_SECRET and MPESA_CALLBACK_SECRET not in MPESA_CALLBACK_URL:
        raise RuntimeError("MPESA_CALLBACK_URL must contain ?token=<MPESA_CALLBACK_SECRET>.")

    token = _get_access_token()
    timestamp = datetime.datetime.now().strftime("%Y%m%d%H%M%S")
    password = base64.b64encode(
        f"{MPESA_SHORTCODE}{MPESA_PASSKEY}{timestamp}".encode()
    ).decode()

    payload = {
        "BusinessShortCode": MPESA_SHORTCODE,
        "Password": password,
        "Timestamp": timestamp,
        "TransactionType": "CustomerBuyGoodsOnline" if MPESA_TILL_NUMBER else "CustomerPayBillOnline",
        "Amount": int(amount),
        "PartyA": phone,
        "PartyB": MPESA_TILL_NUMBER or MPESA_SHORTCODE,
        "PhoneNumber": phone,
        "CallBackURL": MPESA_CALLBACK_URL,
        "AccountReference": account_reference[:12],
        "TransactionDesc": transaction_desc[:13],
    }

    resp = requests.post(
        f"{MPESA_BASE_URL}/mpesa/stkpush/v1/processrequest",
        json=payload,
        headers={"Authorization": f"Bearer {token}"},
        timeout=20,
    )
    resp.raise_for_status()
    return resp.json()


def _page_shell(title: str, body: str, wide: bool = False) -> str:
    return f"""
    <!DOCTYPE html>
    <html>
    <head><meta name="viewport" content="width=device-width, initial-scale=1.0"><title>Elimu Hub | {esc(title)}</title><script src="https://cdn.jsdelivr.net/npm/@tailwindcss/browser@4"></script></head>
    <body class="bg-slate-100 min-h-screen p-4 sm:p-8">
        <div class="{'max-w-4xl' if wide else 'max-w-md'} mx-auto space-y-4">
            {body}
        </div>
    </body>
    </html>
    """


# ---------------------------------------------------------------------
# Subscription — paid by a school admin, unlocks the whole school.
# ---------------------------------------------------------------------

@router.get("/billing/subscription/{school_id}", response_class=HTMLResponse)
def subscription_billing_page(school_id: int, request: Request):
    auth_error = require_admin_session(request, school_id)
    if auth_error:
        return auth_error

    viewer = get_current_session_user(request)
    settings = get_billing_settings()
    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT subscription_expires_at FROM schools WHERE id = %s;", (school_id,))
            school = cur.fetchone()

    expires_at = school["subscription_expires_at"] if school else None
    is_active = bool(expires_at and expires_at > datetime.datetime.now())
    status_html = (
        f"<div class='bg-emerald-50 border border-emerald-200 text-emerald-800 text-xs px-4 py-2 rounded-xl'>✅ Active until {expires_at.strftime('%d %b %Y')}</div>"
        if is_active else
        "<div class='bg-amber-50 border border-amber-200 text-amber-800 text-xs px-4 py-2 rounded-xl'>⚠️ No active subscription</div>"
    )

    quotes = get_subscription_quotes(school_id, settings)
    per_student_mode = settings.get("subscription_pricing_mode") == "per_student"
    pricing_unavailable = per_student_mode and any(q["amount"] < 1 for q in quotes.values())

    unavailable_msg = ("Your school's category (public or private) hasn't been confirmed yet, so your subscription fee can't be worked out."
                       if any(q.get("source") == "unclassified" for q in quotes.values())
                       else "Subscription pricing for your school isn't ready yet.") + " Please contact Elimu Hub support."

    def _plan_detail(q):
        if q["mode"] != "per_student" or q.get("rate") is None:
            return ""
        label = {"public": "public school rate", "private": "private school rate", "agreed": "your agreed rate"}.get(q.get("source"), "")
        line = f"{q['students']:,} learners × KES {q['rate']:,.2f}" + (f" ({label})" if label else "")
        if q["minimum_applied"]:
            line = f"Minimum fee applies (KES {q['minimum']:,.0f})" + (f" — {label}" if label else "")
        return f'<span class="block text-[11px] text-slate-400 font-normal ml-5">{esc(line)}</span>'

    plan_options = "".join(
        f"""<label class="flex items-center justify-between p-3 border rounded-xl cursor-pointer hover:bg-slate-50">
                <span><input type="radio" name="plan" value="{key}" {"checked" if key == "termly" else ""} class="mr-2">{esc(SUBSCRIPTION_PLAN_LABELS[key])}{_plan_detail(q)}</span>
                <span class="font-bold text-slate-700">KES {q["amount"]:,.0f}</span>
            </label>"""
        for key, q in quotes.items()
    )
    if per_student_mode:
        plan_options += f"""<p class="text-[11px] text-slate-400">Your fee is based on your school's current enrolment of {quotes['termly']['students']:,} active learners (graduated learners are not counted). The final amount is confirmed when you pay.</p>"""

    if not BILLING_ENFORCED:
        # Not live yet — show the plans for reference, but no working
        # payment form, since a real M-Pesa number can't complete an STK
        # push against sandbox credentials.
        payment_section = f"""
            <div class="bg-slate-50 border border-slate-200 text-slate-600 text-xs px-4 py-3 rounded-xl">
                💳 Subscriptions aren't live yet — check back soon. Here's a preview of the plans:
            </div>
            <div class="space-y-2 opacity-60 pointer-events-none">{plan_options}</div>
        """
    elif pricing_unavailable:
        payment_section = f"""
            <div class="bg-amber-50 border border-amber-200 text-amber-800 text-xs px-4 py-3 rounded-xl">
                ⚠️ {unavailable_msg}
            </div>
        """
    else:
        payment_section = f"""
            <form method="post" action="/billing/subscription/{school_id}/pay" class="space-y-3">
                <div class="space-y-2">{plan_options}</div>
                <div>
                    <label class="text-xs font-bold text-slate-500">M-Pesa phone number</label>
                    <input type="tel" name="phone_number" placeholder="07XXXXXXXX" value="{esc(viewer.get('phone_number') or '') if viewer else ''}" required class="w-full p-2.5 border rounded-lg mt-1 bg-white">
                </div>
                <button type="submit" class="w-full bg-emerald-600 hover:bg-emerald-700 text-white py-2.5 rounded-xl text-sm font-bold transition">Pay with M-Pesa</button>
            </form>
        """

    from jenga_routes import jenga_form_html
    from paystack_routes import paystack_form_html
    if BILLING_ENFORCED and not pricing_unavailable and not DARAJA_ENABLED:
        payment_section = ""
    if not pricing_unavailable:
        payment_section += jenga_form_html(school_id, "subscription", viewer, quotes=quotes)
        payment_section += paystack_form_html(school_id, "subscription", viewer, quotes=quotes)
    if BILLING_ENFORCED and not pricing_unavailable and not payment_section.strip():
        payment_section = """
            <div class="bg-amber-50 border border-amber-200 text-amber-800 text-xs px-4 py-3 rounded-xl">
                ⚠️ Online payment isn't available right now. Please contact support.
            </div>
        """

    body = f"""
        <a href="{get_dashboard_url(request, school_id)}" class="text-slate-500 hover:text-slate-700 text-xs font-bold inline-block">← Back to Dashboard</a>
        <div class="bg-white p-6 rounded-2xl border shadow-xs space-y-4">
            <h2 class="text-lg font-black text-slate-800">Elimu Hub Subscription</h2>
            {status_html if BILLING_ENFORCED else ""}
            {payment_section}
            {f'<a href="/billing/receipts/{school_id}" class="block text-center text-emerald-700 text-xs font-bold">🧾 View payment receipts</a>' if BILLING_ENFORCED else ""}
        </div>
    """
    return _page_shell("Subscription", body)


@router.post("/billing/subscription/{school_id}/pay")
async def subscription_billing_pay(school_id: int, request: Request, plan: str = Form(...), phone_number: str = Form(...)):
    auth_error = require_admin_session(request, school_id)
    if auth_error:
        return auth_error

    if not (BILLING_ENFORCED and DARAJA_ENABLED):
        raise HTTPException(status_code=403, detail="Subscriptions aren't live yet.")

    if plan not in SUBSCRIPTION_PLAN_DAYS:
        raise HTTPException(status_code=400, detail="Unknown plan.")

    viewer = get_current_session_user(request)
    settings = get_billing_settings()
    quote = get_subscription_quotes(school_id, settings)[plan]
    plan_amount = quote["amount"]
    if quote["mode"] == "per_student" and plan_amount < 1:
        raise HTTPException(status_code=400, detail="Subscription pricing isn't set up for this school yet. Please contact support.")
    snapshot_students = quote["students"] if quote["mode"] == "per_student" else None
    snapshot_rate = quote["rate"] if quote["mode"] == "per_student" else None
    plan_days = SUBSCRIPTION_PLAN_DAYS[plan]
    msisdn = _normalize_msisdn(phone_number)
    if not msisdn or len(msisdn) != 12:
        raise HTTPException(status_code=400, detail="Enter a valid Safaricom number, e.g. 07XXXXXXXX.")

    try:
        stk_response = await run_in_threadpool(
            _initiate_stk_push,
            msisdn,
            plan_amount,
            f"EH-{school_id}",
            "Elimu Hub Subscription",
        )
    except Exception as e:
        logger.exception("STK push failed for school %s subscription", school_id)
        return _page_shell("Payment Error", f"""
            <div class="bg-white p-6 rounded-2xl border shadow-xs space-y-3">
                <h2 class="text-lg font-black text-slate-800">Couldn't start the payment</h2>
                <p class="text-sm text-slate-500">{esc(str(e))}</p>
                <a href="/billing/subscription/{school_id}" class="text-emerald-700 text-xs font-bold">← Try again</a>
            </div>
        """)

    checkout_request_id = stk_response.get("CheckoutRequestID")
    merchant_request_id = stk_response.get("MerchantRequestID")
    if not checkout_request_id:
        return _page_shell("Payment Error", f"""
            <div class="bg-white p-6 rounded-2xl border shadow-xs space-y-3">
                <h2 class="text-lg font-black text-slate-800">Couldn't start the payment</h2>
                <p class="text-sm text-slate-500">{esc(stk_response.get('errorMessage') or stk_response.get('ResponseDescription') or 'Safaricom did not accept this request.')}</p>
                <a href="/billing/subscription/{school_id}" class="text-emerald-700 text-xs font-bold">← Try again</a>
            </div>
        """)

    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO mpesa_transactions (school_id, initiated_by_user_id, purpose, reference_id, amount, phone_number, account_reference, merchant_request_id, checkout_request_id, student_count, unit_rate)
                VALUES (%s, %s, 'subscription', %s, %s, %s, %s, %s, %s, %s, %s);
            """, (school_id, viewer['id'] if viewer else None, plan_days, plan_amount, msisdn, f"EH-{school_id}", merchant_request_id, checkout_request_id, snapshot_students, snapshot_rate))
            conn.commit()

    return RedirectResponse(url=f"/billing/status/{checkout_request_id}", status_code=303)


# ---------------------------------------------------------------------
# Staff wallet — teachers top this up via M-Pesa whenever they like;
# unlocking a scheme's print/download deducts from it instantly.
# ---------------------------------------------------------------------

def get_wallet_balance(user_id: int) -> float:
    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT balance FROM staff_wallets WHERE user_id = %s;", (user_id,))
            row = cur.fetchone()
    return float(row["balance"]) if row else 0.0


@router.get("/staff/wallet/{school_id}", response_class=HTMLResponse)
def staff_wallet_page(school_id: int, request: Request):
    auth_error = require_school_session(request, school_id)
    if auth_error:
        return auth_error

    viewer = get_current_session_user(request)
    if not viewer:
        raise HTTPException(status_code=401, detail="Not logged in.")

    balance = get_wallet_balance(viewer['id'])
    price = get_billing_settings()["scheme_print_amount"]

    from jenga_routes import jenga_form_html
    from paystack_routes import paystack_form_html
    jenga_html = (jenga_form_html(school_id, "wallet_topup", viewer, default_amount=max(int(price * 5), 100))
                  + paystack_form_html(school_id, "wallet_topup", viewer, default_amount=max(int(price * 5), 100)))

    if not BILLING_ENFORCED:
        body = f"""
            <a href="/staff/dashboard/{school_id}" class="text-slate-500 hover:text-slate-700 text-xs font-bold inline-block">← Back to Dashboard</a>
            <div class="bg-white p-6 rounded-2xl border shadow-xs space-y-4">
                <h2 class="text-lg font-black text-slate-800">My Wallet</h2>
                <div class="bg-slate-50 border border-slate-200 text-slate-600 text-xs px-4 py-3 rounded-xl">
                    💳 Scheme print/download charges aren't live yet — every scheme is free to print and download for now. Check back soon.
                </div>
                {jenga_html}
            </div>
        """
        return _page_shell("My Wallet", body)

    safaricom_form = f"""
            <form method="post" action="/staff/wallet/{school_id}/topup" class="space-y-3">
                <div>
                    <label class="text-xs font-bold text-slate-500">M-Pesa phone number</label>
                    <input type="tel" name="phone_number" placeholder="07XXXXXXXX" value="{esc(viewer.get('phone_number') or '')}" required class="w-full p-2.5 border rounded-lg mt-1 bg-white">
                </div>
                <div>
                    <label class="text-xs font-bold text-slate-500">Top-up amount (KES)</label>
                    <input type="number" name="amount" value="{max(price * 5, 100):.0f}" min="{price:.0f}" step="1" required class="w-full p-2.5 border rounded-lg mt-1 bg-white">
                </div>
                <button type="submit" class="w-full bg-emerald-600 hover:bg-emerald-700 text-white py-2.5 rounded-xl text-sm font-bold transition">🚀 Top Up with M-Pesa</button>
            </form>
    """ if DARAJA_ENABLED else ""

    body = f"""
        <a href="/staff/dashboard/{school_id}" class="text-slate-500 hover:text-slate-700 text-xs font-bold inline-block">← Back to Dashboard</a>
        <div class="bg-white p-6 rounded-2xl border shadow-xs space-y-4">
            <h2 class="text-lg font-black text-slate-800">My Wallet</h2>
            <div class="bg-gradient-to-br from-emerald-50 to-white border border-emerald-100 rounded-xl p-4">
                <p class="text-[10px] text-emerald-700 font-bold uppercase tracking-wide">Current Balance</p>
                <p class="text-2xl font-black text-slate-900">KES {balance:,.2f}</p>
            </div>
            <p class="text-xs text-slate-400">Each scheme of work costs KES {price:,.0f} to print/download, deducted from this balance the moment you unlock it — no extra M-Pesa prompt needed once you've topped up.</p>
            {safaricom_form}
            {jenga_html}
        </div>
    """
    return _page_shell("My Wallet", body)


@router.post("/staff/wallet/{school_id}/topup")
async def staff_wallet_topup(school_id: int, request: Request, phone_number: str = Form(...), amount: float = Form(...)):
    auth_error = require_school_session(request, school_id)
    if auth_error:
        return auth_error

    if not (BILLING_ENFORCED and DARAJA_ENABLED):
        raise HTTPException(status_code=403, detail="Wallet top-ups aren't live yet.")

    viewer = get_current_session_user(request)
    if not viewer:
        raise HTTPException(status_code=401, detail="Not logged in.")

    # Whole shillings only: STK Push charges int(amount), so a fractional
    # figure would credit the wallet with more than was actually paid.
    if not math.isfinite(amount) or amount < 1 or amount != int(amount):
        raise HTTPException(status_code=400, detail="Top-up amount must be a whole number of shillings, at least 1.")
    if amount > 150000:
        raise HTTPException(status_code=400, detail="Top-up amount cannot be more than KES 150,000 at a time.")
    amount = int(amount)

    msisdn = _normalize_msisdn(phone_number)
    if not msisdn or len(msisdn) != 12:
        raise HTTPException(status_code=400, detail="Enter a valid Safaricom number, e.g. 07XXXXXXXX.")

    try:
        stk_response = await run_in_threadpool(
            _initiate_stk_push,
            msisdn,
            amount,
            f"EH-W{viewer['id']}",
            "Elimu Hub Wallet Top-up",
        )
    except Exception as e:
        logger.exception("STK push failed for wallet top-up, user %s", viewer['id'])
        return _page_shell("Payment Error", f"""
            <div class="bg-white p-6 rounded-2xl border shadow-xs space-y-3">
                <h2 class="text-lg font-black text-slate-800">Couldn't start the payment</h2>
                <p class="text-sm text-slate-500">{esc(str(e))}</p>
                <a href="/staff/wallet/{school_id}" class="text-emerald-700 text-xs font-bold">← Try again</a>
            </div>
        """)

    checkout_request_id = stk_response.get("CheckoutRequestID")
    merchant_request_id = stk_response.get("MerchantRequestID")
    if not checkout_request_id:
        return _page_shell("Payment Error", f"""
            <div class="bg-white p-6 rounded-2xl border shadow-xs space-y-3">
                <h2 class="text-lg font-black text-slate-800">Couldn't start the payment</h2>
                <p class="text-sm text-slate-500">{esc(stk_response.get('errorMessage') or stk_response.get('ResponseDescription') or 'Safaricom did not accept this request.')}</p>
                <a href="/staff/wallet/{school_id}" class="text-emerald-700 text-xs font-bold">← Try again</a>
            </div>
        """)

    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO mpesa_transactions (school_id, initiated_by_user_id, purpose, reference_id, amount, phone_number, account_reference, merchant_request_id, checkout_request_id)
                VALUES (%s, %s, 'wallet_topup', %s, %s, %s, %s, %s, %s);
            """, (school_id, viewer['id'], viewer['id'], amount, msisdn, f"EH-W{viewer['id']}", merchant_request_id, checkout_request_id))
            conn.commit()

    return RedirectResponse(url=f"/billing/status/{checkout_request_id}", status_code=303)


# ---------------------------------------------------------------------
# SMS credit — a school admin tops up the school's prepaid SMS balance.
# Money collected here is credited by the callback below (purpose
# 'sms_topup'); the amount is the whole shillings asked for and checked
# against what Safaricom reports, exactly like every other payment here.
# ---------------------------------------------------------------------
SMS_TOPUP_MIN = 50
SMS_TOPUP_MAX = 150000


@router.post("/admin/sms-wallet/{school_id}/topup")
async def sms_wallet_topup(school_id: int, request: Request, phone_number: str = Form(...), amount: float = Form(...)):
    auth_error = require_admin_session(request, school_id)
    if auth_error:
        return auth_error

    if not (BILLING_ENFORCED and DARAJA_ENABLED):
        raise HTTPException(status_code=403, detail="Online SMS top-ups aren't live yet.")

    viewer = get_current_session_user(request)
    if not viewer:
        raise HTTPException(status_code=401, detail="Not logged in.")

    # Whole shillings only: STK Push charges int(amount), so a fractional
    # figure would credit more SMS credit than was actually paid.
    if not math.isfinite(amount) or amount != int(amount) or amount < SMS_TOPUP_MIN:
        raise HTTPException(status_code=400, detail=f"Top-up amount must be a whole number of shillings, at least KES {SMS_TOPUP_MIN}.")
    if amount > SMS_TOPUP_MAX:
        raise HTTPException(status_code=400, detail=f"Top-up amount cannot be more than KES {SMS_TOPUP_MAX:,} at a time.")
    amount = int(amount)

    msisdn = _normalize_msisdn(phone_number)
    if not msisdn or len(msisdn) != 12:
        raise HTTPException(status_code=400, detail="Enter a valid Safaricom number, e.g. 07XXXXXXXX.")

    try:
        stk_response = await run_in_threadpool(
            _initiate_stk_push,
            msisdn,
            amount,
            f"EH-SMS{school_id}",
            "SMS Credit",
        )
    except Exception as e:
        logger.exception("STK push failed for SMS top-up, school %s", school_id)
        return _page_shell("Payment Error", f"""
            <div class="bg-white p-6 rounded-2xl border shadow-xs space-y-3">
                <h2 class="text-lg font-black text-slate-800">Couldn't start the payment</h2>
                <p class="text-sm text-slate-500">{esc(str(e))}</p>
                <a href="/admin/sms-wallet/{school_id}" class="text-emerald-700 text-xs font-bold">← Try again</a>
            </div>
        """)

    checkout_request_id = stk_response.get("CheckoutRequestID")
    merchant_request_id = stk_response.get("MerchantRequestID")
    if not checkout_request_id:
        return _page_shell("Payment Error", f"""
            <div class="bg-white p-6 rounded-2xl border shadow-xs space-y-3">
                <h2 class="text-lg font-black text-slate-800">Couldn't start the payment</h2>
                <p class="text-sm text-slate-500">{esc(stk_response.get('errorMessage') or stk_response.get('ResponseDescription') or 'Safaricom did not accept this request.')}</p>
                <a href="/admin/sms-wallet/{school_id}" class="text-emerald-700 text-xs font-bold">← Try again</a>
            </div>
        """)

    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO mpesa_transactions (school_id, initiated_by_user_id, purpose, reference_id, amount, phone_number, account_reference, merchant_request_id, checkout_request_id)
                VALUES (%s, %s, 'sms_topup', %s, %s, %s, %s, %s, %s);
            """, (school_id, viewer['id'], school_id, amount, msisdn, f"EH-SMS{school_id}", merchant_request_id, checkout_request_id))
            conn.commit()

    return RedirectResponse(url=f"/billing/status/{checkout_request_id}", status_code=303)


# ---------------------------------------------------------------------
# Scheme of work print/download — paid individually by each teacher out
# of their wallet balance, once per scheme copy per year.
# ---------------------------------------------------------------------

@router.get("/schemes/pay/{school_id}/{copy_id}", response_class=HTMLResponse)
def scheme_print_billing_page(school_id: int, copy_id: int, request: Request):
    auth_error = require_school_session(request, school_id)
    if auth_error:
        return auth_error

    viewer = get_current_session_user(request)
    if not viewer:
        raise HTTPException(status_code=401, detail="Not logged in.")

    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT subject_name, grade_name, term, year FROM scheme_copies WHERE id = %s AND school_id = %s;", (copy_id, school_id))
            copy = cur.fetchone()
    if not copy:
        raise HTTPException(status_code=404, detail="Scheme not found.")

    # Already paid for this scheme's year? Don't make them pay again —
    # send them straight to print.
    if has_scheme_print_unlock(copy_id, viewer['id'], copy['year']):
        return RedirectResponse(url=f"/schemes/print/{school_id}/{copy_id}", status_code=303)

    price = get_billing_settings()["scheme_print_amount"]
    balance = get_wallet_balance(viewer['id'])
    can_afford = balance >= price

    if can_afford:
        action_html = f"""
            <form method="post" action="/schemes/unlock/{school_id}/{copy_id}">
                <button type="submit" class="w-full bg-emerald-600 hover:bg-emerald-700 text-white py-2.5 rounded-xl text-sm font-bold transition">Unlock for KES {price:,.0f} from Wallet</button>
            </form>
        """
    else:
        shortfall = price - balance
        action_html = f"""
            <div class="bg-amber-50 border border-amber-200 text-amber-800 text-xs px-4 py-2.5 rounded-xl">
                Your wallet balance (KES {balance:,.2f}) isn't enough. You need KES {shortfall:,.2f} more.
            </div>
            <a href="/staff/wallet/{school_id}" class="block text-center w-full bg-emerald-600 hover:bg-emerald-700 text-white py-2.5 rounded-xl text-sm font-bold transition">Top Up Wallet</a>
        """

    body = f"""
        <a href="/schemes/edit/{school_id}/{copy_id}" class="text-slate-500 hover:text-slate-700 text-xs font-bold inline-block">← Back to Scheme</a>
        <div class="bg-white p-6 rounded-2xl border shadow-xs space-y-4">
            <h2 class="text-lg font-black text-slate-800">Unlock Printing/Download</h2>
            <p class="text-sm text-slate-500">{esc(copy['subject_name'])} — {esc(copy['grade_name'])} ({esc(copy['term'])} {copy['year']})</p>
            <p class="text-xs text-slate-400">KES {price:,.0f} for {copy['year']}. Once unlocked, you can print or download this specific scheme as many times as you like for the rest of {copy['year']} — you won't be charged again for it until next year's version is uploaded. Your wallet balance: <span class="font-bold text-slate-600">KES {balance:,.2f}</span>.</p>
            {action_html}
        </div>
    """
    return _page_shell("Unlock Scheme", body)


@router.post("/schemes/unlock/{school_id}/{copy_id}")
def scheme_print_unlock_from_wallet(school_id: int, copy_id: int, request: Request):
    auth_error = require_school_session(request, school_id)
    if auth_error:
        return auth_error

    viewer = get_current_session_user(request)
    if not viewer:
        raise HTTPException(status_code=401, detail="Not logged in.")

    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT id, year FROM scheme_copies WHERE id = %s AND school_id = %s;", (copy_id, school_id))
            copy = cur.fetchone()
            if not copy:
                raise HTTPException(status_code=404, detail="Scheme not found.")

            if has_scheme_print_unlock(copy_id, viewer['id'], copy['year']):
                return RedirectResponse(url=f"/schemes/print/{school_id}/{copy_id}", status_code=303)

            price = get_billing_settings()["scheme_print_amount"]

            # Atomic, race-safe deduction: only succeeds if the balance is
            # still sufficient at the moment this runs, so a teacher can't
            # unlock two schemes at once with money they only have once.
            cur.execute("""
                UPDATE staff_wallets SET balance = balance - %s, updated_at = NOW()
                WHERE user_id = %s AND balance >= %s
                RETURNING balance;
            """, (price, viewer['id'], price))
            updated = cur.fetchone()

            if not updated:
                conn.commit()
                return RedirectResponse(url=f"/schemes/pay/{school_id}/{copy_id}", status_code=303)

            cur.execute("""
                INSERT INTO scheme_print_unlocks (copy_id, user_id, school_id, year)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (copy_id, user_id, year) DO NOTHING;
            """, (copy_id, viewer['id'], school_id, copy['year']))
            conn.commit()

    return RedirectResponse(url=f"/schemes/print/{school_id}/{copy_id}", status_code=303)


# ---------------------------------------------------------------------
# Shared: status polling page + Daraja callback.
# ---------------------------------------------------------------------

@router.get("/billing/status/{checkout_request_id}", response_class=HTMLResponse)
def billing_status_page(checkout_request_id: str, request: Request):
    """A small polling page — checks /api/v1/mpesa/status every 3s until
    Safaricom's callback has landed, then redirects to the right place.
    Equity (Jenga) payments use the same page and wait for Jenga's IPN."""
    heading, hint = "Check your phone", "Enter your M-Pesa PIN on the prompt sent to your phone to complete this payment."
    if re.fullmatch(r"EHM[0-9A-F]{16}", checkout_request_id):
        heading, hint = "Check your phone", "Enter your M-Pesa PIN on the prompt sent to your phone. If you have already paid, do not pay again — your account updates as soon as the confirmation arrives."
    elif re.fullmatch(r"PSM[0-9A-F]{16}", checkout_request_id):
        heading, hint = "Check your phone", "Enter your M-Pesa PIN on the prompt sent to your phone. If you have already paid, do not pay again — your account updates as soon as the confirmation arrives."
    elif re.fullmatch(r"PSC[0-9A-F]{16}", checkout_request_id):
        heading, hint = "Confirming your payment", "Waiting for Paystack to confirm. If you have paid, do not pay again — your account updates as soon as the confirmation arrives."
    elif re.fullmatch(r"EH[0-9A-F]{16}", checkout_request_id):
        heading, hint = "Confirming your payment", "Waiting for Equity to confirm. If you have paid, do not pay again — your account updates as soon as the confirmation arrives."
    body = f"""
        <div class="bg-white p-6 rounded-2xl border shadow-xs space-y-3 text-center" id="statusBox">
            <h2 class="text-lg font-black text-slate-800">{heading}</h2>
            <p class="text-sm text-slate-500">{hint}</p>
            <div class="text-xs text-slate-400 animate-pulse">Waiting for confirmation…</div>
        </div>
        <script>
        const checkoutId = {json.dumps(checkout_request_id).replace("<", "")};
        async function poll() {{
            try {{
                const res = await fetch(`/api/v1/mpesa/status/${{checkoutId}}`);
                const data = await res.json();
                if (data.status === 'completed') {{
                    document.getElementById('statusBox').innerHTML = '<h2 class="text-lg font-black text-emerald-700">✅ Payment received</h2><p class="text-sm text-slate-500">Redirecting…</p>';
                    setTimeout(() => {{ window.location.href = data.redirect_url || '/'; }}, 1200);
                    return;
                }}
                if (data.status === 'failed') {{
                    document.getElementById('statusBox').innerHTML = '<h2 class="text-lg font-black text-rose-700">Payment not completed</h2><p class="text-sm text-slate-500">' + (data.result_desc || 'The payment was cancelled or timed out.') + '</p>';
                    return;
                }}
                setTimeout(poll, 3000);
            }} catch (e) {{
                setTimeout(poll, 3000);
            }}
        }}
        poll();
        </script>
    """
    return _page_shell("Payment Status", body)


@router.get("/api/v1/mpesa/status/{checkout_request_id}")
def mpesa_status_check(checkout_request_id: str):
    if checkout_request_id.startswith("PS"):
        # Paystack payments are confirmed by asking Paystack (rate-limited), so a
        # lost webhook never leaves a paid school waiting.
        try:
            from paystack_routes import reconcile_pending
            reconcile_pending(checkout_request_id)
        except Exception:
            logger.exception("Paystack status check failed")
    receipt_id = None
    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT * FROM mpesa_transactions WHERE checkout_request_id = %s;", (checkout_request_id,))
            txn = cur.fetchone()
            if txn and txn["status"] == "completed":
                try:
                    cur.execute("SELECT id FROM payment_receipts WHERE transaction_id = %s;", (txn["id"],))
                    row = cur.fetchone()
                    receipt_id = row["id"] if row else None
                except Exception:
                    conn.rollback()

    if not txn:
        return JSONResponse({"status": "pending"})

    redirect_url = None
    if txn["status"] == "completed":
        if receipt_id:
            redirect_url = f"/billing/receipt/{txn['school_id']}/{receipt_id}"
        elif txn["purpose"] == "subscription":
            redirect_url = f"/billing/subscription/{txn['school_id']}"
        elif txn["purpose"] == "wallet_topup":
            redirect_url = f"/staff/wallet/{txn['school_id']}"
        elif txn["purpose"] == "sms_topup":
            redirect_url = f"/admin/sms-wallet/{txn['school_id']}"

    return JSONResponse({
        "status": txn["status"],
        "result_desc": txn["result_desc"],
        "redirect_url": redirect_url,
    })


# ---------------------------------------------------------------------
# Automatic payment receipts — for school SUBSCRIPTIONS only.
#
# The moment Safaricom confirms a subscription payment, a receipt is issued in the
# name of the business that received the money (default: CoreDesk
# Technologies), shown to the payer on screen straight away, kept in
# their receipts list, and emailed to them. The receipt is a SNAPSHOT
# stored once — later changes to a school name or price never alter it.
# Issuing a receipt can never block or undo the payment itself.
# ---------------------------------------------------------------------

RECEIPT_BUSINESS_NAME = (os.getenv("RECEIPT_BUSINESS_NAME") or "CoreDesk Technologies").strip()
RECEIPT_KRA_PIN = (os.getenv("RECEIPT_KRA_PIN") or "").strip()
RECEIPT_ADDRESS = (os.getenv("RECEIPT_ADDRESS") or "").strip()
RECEIPT_PHONE = (os.getenv("RECEIPT_PHONE") or "").strip()
RECEIPT_EMAIL = (os.getenv("RECEIPT_EMAIL") or "").strip()
# The company logo printed at the top of every receipt. Served from the app's own
# /static folder (put coredesk-logo.png there). Set RECEIPT_LOGO_URL to "none" to
# fall back to a plain-text business name. PUBLIC_BASE_URL (e.g. https://elimuhub.onrender.com)
# lets emails use a full web address for the logo; if it is not set, the address is
# worked out from MPESA_CALLBACK_URL.
RECEIPT_LOGO_URL = (os.getenv("RECEIPT_LOGO_URL") if os.getenv("RECEIPT_LOGO_URL") is not None else "/static/coredesk-logo.png").strip()
PUBLIC_BASE_URL = (os.getenv("PUBLIC_BASE_URL") or "").strip().rstrip("/")

# Same email settings the rest of Elimu Hub uses (see send_email in main.py).
RESEND_API_KEY = (os.getenv("RESEND_API_KEY") or "").strip() or None
RESEND_FROM_EMAIL = (os.getenv("RESEND_FROM_EMAIL") or "onboarding@resend.dev").strip()
SMTP_FROM_NAME = (os.getenv("SMTP_FROM_NAME") or "Elimu Hub").strip()


def _eat_now() -> datetime.datetime:
    """Kenya time (UTC+3, no daylight saving) regardless of the server's timezone."""
    return datetime.datetime.utcnow() + datetime.timedelta(hours=3)


def _logo_url(for_email: bool) -> str:
    """Where the logo image lives, or '' to use the text name instead. Emails
    need a full https:// address (a relative path means nothing in someone's inbox)."""
    url = RECEIPT_LOGO_URL
    if not url or url.lower() == "none":
        return ""
    if url.lower().startswith(("http://", "https://")) or not for_email:
        return url
    base = PUBLIC_BASE_URL
    if not base:
        m = re.match(r"^(https?://[^/]+)", MPESA_CALLBACK_URL or "")
        base = m.group(1) if m else ""
    return f"{base}{url}" if base else ""


def _mask_phone(phone: str) -> str:
    phone = phone or ""
    return f"{phone[:4]}•••••{phone[-3:]}" if len(phone) >= 9 else phone


def _issue_receipt(cur, txn: dict, mpesa_receipt_number):
    """Writes the receipt snapshot for a payment that has just been credited
    (same transaction). Returns the receipt as a dict, or None.

    Receipts are issued for school SUBSCRIPTIONS only. Teacher wallet
    top-ups (and anything else) never get one."""
    if txn["purpose"] != "subscription":
        return None
    cur.execute("SELECT name FROM schools WHERE id = %s;", (txn["school_id"],))
    school = cur.fetchone()
    school_name = school["name"] if school else ""

    payer_name, payer_email = None, None
    if txn.get("initiated_by_user_id"):
        cur.execute("SELECT full_name, email FROM users WHERE id = %s;", (txn["initiated_by_user_id"],))
        u = cur.fetchone()
        if u:
            payer_name, payer_email = u["full_name"], u["email"]

    purpose = txn["purpose"]
    period_note = None
    if purpose == "subscription":
        days = txn["reference_id"] or 30
        plan_label = next((SUBSCRIPTION_PLAN_LABELS[k] for k, d in SUBSCRIPTION_PLAN_DAYS.items() if d == days), f"{days} days")
        description = f"Elimu Hub school subscription — {plan_label}"
        if txn.get("student_count"):
            description += f" ({int(txn['student_count']):,} learners)"
        cur.execute("SELECT subscription_expires_at FROM schools WHERE id = %s;", (txn["school_id"],))
        row = cur.fetchone()
        if row and row["subscription_expires_at"]:
            period_note = f"Subscription active until {row['subscription_expires_at']:%d %b %Y}"

    if txn.get("provider") == "jenga":
        payment_method = "M-Pesa (via Equity Jenga)" if str(txn.get("checkout_request_id") or "").startswith("EHM") else "Equity Bank (Jenga)"
    elif txn.get("provider") == "paystack":
        payment_method = "M-Pesa (via Paystack)" if str(txn.get("checkout_request_id") or "").startswith("PSM") else "Paystack (card or M-Pesa)"
    elif MPESA_TILL_NUMBER:
        payment_method = f"M-Pesa (Till {MPESA_TILL_NUMBER})"
    else:
        payment_method = f"M-Pesa (Paybill {MPESA_SHORTCODE})"

    issued_at = _eat_now()
    cur.execute("SELECT nextval(pg_get_serial_sequence('payment_receipts', 'id')) AS id;")
    receipt_id = cur.fetchone()["id"]
    receipt_number = f"RCT-{issued_at:%Y}-{int(receipt_id):05d}"
    cur.execute("""
        INSERT INTO payment_receipts
            (id, receipt_number, transaction_id, school_id, user_id, purpose, payer_name, payer_email,
             payer_phone, description, period_note, amount, mpesa_receipt_number, issued_at, payment_method)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (transaction_id) DO NOTHING
        RETURNING id;
    """, (receipt_id, receipt_number, txn["id"], txn["school_id"], txn.get("initiated_by_user_id"), purpose, payer_name, payer_email,
          txn["phone_number"], description, period_note, txn["amount"], mpesa_receipt_number, issued_at, payment_method))
    if cur.fetchone() is None:
        return None
    return {
        "id": receipt_id, "receipt_number": receipt_number, "school_id": txn["school_id"], "school_name": school_name,
        "purpose": purpose, "payer_name": payer_name, "payer_email": payer_email, "payer_phone": txn["phone_number"],
        "description": description, "period_note": period_note, "amount": float(txn["amount"]),
        "mpesa_receipt_number": mpesa_receipt_number, "issued_at": issued_at, "payment_method": payment_method,
    }


def _issue_receipt_safely(cur, txn: dict, mpesa_receipt_number):
    """A receipt problem must never block or undo a real payment, so any
    failure here is rolled back to a savepoint and logged, and crediting stands."""
    try:
        cur.execute("SAVEPOINT issue_receipt;")
        receipt = _issue_receipt(cur, txn, mpesa_receipt_number)
        cur.execute("RELEASE SAVEPOINT issue_receipt;")
        return receipt
    except Exception as e:
        logger.error("Receipt could not be issued for payment %s (payment itself is unaffected): %s", txn.get("id"), e)
        try:
            cur.execute("ROLLBACK TO SAVEPOINT issue_receipt;")
        except Exception:
            pass
        return None


def _is_test_receipt(r: dict) -> bool:
    if "Paystack" in (r.get("payment_method") or ""):
        return not (os.getenv("PAYSTACK_SECRET_KEY") or "").strip().startswith("sk_live_")
    if "Jenga" in (r.get("payment_method") or ""):
        return (os.getenv("JENGA_ENV") or "uat").strip().lower() != "production"
    return MPESA_ENV != "production"


def _receipt_inner_html(r: dict, for_email: bool = False) -> str:
    """The receipt itself. Inline styles only, so the exact same markup works
    on the page, when printed, and inside an email."""
    logo = _logo_url(for_email)
    if logo:
        brand_html = (f"<img src=\"{esc(logo)}\" alt=\"{esc(RECEIPT_BUSINESS_NAME)}\" width=\"200\" "
                      f"style=\"display:block;margin:0 auto 4px auto;width:200px;max-width:70%;height:auto;border:0;\">")
    else:
        brand_html = f"<div style='font-size:20px;font-weight:800;'>{esc(RECEIPT_BUSINESS_NAME)}</div>"
    contact_bits = [b for b in (RECEIPT_ADDRESS, RECEIPT_PHONE, RECEIPT_EMAIL) if b]
    contact_html = f"<div style='font-size:12px;color:#64748b;margin-top:2px;'>{esc(' · '.join(contact_bits))}</div>" if contact_bits else ""
    pin_html = f"<div style='font-size:12px;color:#64748b;'>KRA PIN: {esc(RECEIPT_KRA_PIN)}</div>" if RECEIPT_KRA_PIN else ""
    note_html = f"<tr><td style='padding:6px 0;color:#64748b;'>Note</td><td style='padding:6px 0;text-align:right;'>{esc(r['period_note'])}</td></tr>" if r.get("period_note") else ""
    method = r.get("payment_method") or f"M-Pesa (Paybill {MPESA_SHORTCODE})"
    is_jenga = method.startswith("Equity") or "Paystack" in method   # these show a transaction reference
    test_banner_html = (
        "<div style='text-align:center;background:#fef3c7;border:1px solid #fcd34d;color:#92400e;font-size:12px;font-weight:700;padding:8px;border-radius:8px;margin-bottom:12px;'>"
        "TEST RECEIPT — sandbox payment, no real money was received</div>"
    ) if _is_test_receipt(r) else ""
    payer_line = esc(r.get("payer_name") or "")
    school_line = esc(r.get("school_name") or "")
    when = r["issued_at"].strftime("%d %b %Y, %I:%M %p") + " (EAT)" if r.get("issued_at") else ""
    return f"""
    <div style="font-family:Arial,Helvetica,sans-serif;max-width:520px;margin:0 auto;border:1px solid #e2e8f0;border-radius:14px;padding:24px;background:#ffffff;color:#0f172a;">
        <div style="text-align:center;border-bottom:2px solid #0f172a;padding-bottom:14px;margin-bottom:16px;">
            {brand_html}
            <div style="font-size:12px;color:#64748b;">Elimu Hub</div>
            {pin_html}{contact_html}
        </div>
        {test_banner_html}
        <div style="text-align:center;font-size:13px;font-weight:800;letter-spacing:2px;color:#047857;margin-bottom:14px;">PAYMENT RECEIPT</div>
        <table style="width:100%;border-collapse:collapse;font-size:14px;">
            <tr><td style="padding:6px 0;color:#64748b;">Receipt no.</td><td style="padding:6px 0;text-align:right;font-weight:700;">{esc(r['receipt_number'])}</td></tr>
            <tr><td style="padding:6px 0;color:#64748b;">Date</td><td style="padding:6px 0;text-align:right;">{esc(when)}</td></tr>
            <tr><td style="padding:6px 0;color:#64748b;">Received from</td><td style="padding:6px 0;text-align:right;">{school_line}{"<br>" if school_line and payer_line else ""}{payer_line}</td></tr>
            <tr><td style="padding:6px 0;color:#64748b;">Paid by</td><td style="padding:6px 0;text-align:right;">{esc(_mask_phone(r.get('payer_phone')))}</td></tr>
            <tr><td style="padding:6px 0;color:#64748b;">Payment method</td><td style="padding:6px 0;text-align:right;">{esc(method)}</td></tr>
            <tr><td style="padding:6px 0;color:#64748b;">{"Transaction ref" if is_jenga else "M-Pesa code"}</td><td style="padding:6px 0;text-align:right;font-family:monospace;font-weight:700;">{esc(r.get('mpesa_receipt_number') or '—')}</td></tr>
            <tr><td style="padding:6px 0;color:#64748b;">For</td><td style="padding:6px 0;text-align:right;">{esc(r['description'])}</td></tr>
            {note_html}
        </table>
        <div style="margin-top:14px;padding:14px;background:#ecfdf5;border-radius:10px;text-align:center;">
            <div style="font-size:11px;color:#047857;font-weight:700;letter-spacing:1px;">AMOUNT PAID</div>
            <div style="font-size:26px;font-weight:800;">KES {float(r['amount']):,.2f}</div>
        </div>
        <div style="margin-top:14px;font-size:11px;color:#94a3b8;text-align:center;">This is a computer-generated receipt and is valid without a signature. Thank you for your payment.</div>
    </div>
    """


def _send_receipt_email_now(r: dict) -> str:
    """Emails the receipt. Returns 'sent', 'failed', 'no_email' or 'not_configured'.
    Never raises. Records the outcome on the receipt row."""
    status = "no_email"
    try:
        if r.get("payer_email"):
            if not RESEND_API_KEY:
                status = "not_configured"
            else:
                resp = requests.post(
                    "https://api.resend.com/emails",
                    headers={"Authorization": f"Bearer {RESEND_API_KEY}", "Content-Type": "application/json"},
                    json={
                        "from": f"{SMTP_FROM_NAME} <{RESEND_FROM_EMAIL}>",
                        "to": [r["payer_email"]],
                        "subject": f"{'[TEST] ' if _is_test_receipt(r) else ''}Payment receipt {r['receipt_number']} — {RECEIPT_BUSINESS_NAME}",
                        "html": f"<meta charset='utf-8'><div style='background:#f1f5f9;padding:24px;'>{_receipt_inner_html(r, for_email=True)}</div>",
                    },
                    timeout=15,
                )
                status = "sent" if resp.status_code < 400 else "failed"
                if status == "failed":
                    logger.error("Receipt email failed: HTTP %s %s", resp.status_code, resp.text[:200])
    except Exception as e:
        status = "failed"
        logger.error("Receipt email failed: %s", e)
    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("UPDATE payment_receipts SET email_status = %s WHERE id = %s;", (status, r["id"]))
                conn.commit()
    except Exception as e:
        logger.warning("Could not record receipt email status: %s", e)
    return status


def _email_receipt_in_background(r: dict):
    """Fire-and-forget so Safaricom's callback is answered immediately."""
    threading.Thread(target=_send_receipt_email_now, args=(r,), daemon=True).start()


def _receipt_visibility_sql(viewer: dict):
    """Subscription receipts belong to the school, so school admins (and the
    super admin) may see them. Teachers and other roles may not (None)."""
    if viewer.get("role") in ("admin", "admin_pro", "superadmin"):
        return "purpose = 'subscription'", ()
    return None


@router.get("/billing/receipt/{school_id}/{receipt_id}", response_class=HTMLResponse)
def view_receipt(school_id: int, receipt_id: int, request: Request):
    auth_error = require_school_session(request, school_id)
    if auth_error:
        return auth_error
    viewer = get_current_session_user(request)
    if not viewer:
        raise HTTPException(status_code=401, detail="Not logged in.")

    visibility = _receipt_visibility_sql(viewer)
    if visibility is None:
        raise HTTPException(status_code=403, detail="Payment receipts are available to school administrators only.")
    where, params = visibility
    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(f"""
                SELECT pr.*, s.name AS school_name FROM payment_receipts pr
                JOIN schools s ON s.id = pr.school_id
                WHERE pr.id = %s AND pr.school_id = %s AND {where.replace('purpose', 'pr.purpose').replace('user_id', 'pr.user_id')};
            """, (receipt_id, school_id) + params)
            r = cur.fetchone()
    if not r:
        raise HTTPException(status_code=404, detail="Receipt not found.")

    back_url = f"/billing/subscription/{school_id}"
    return f"""
    <!DOCTYPE html>
    <html>
    <head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1.0"><title>Receipt {esc(r['receipt_number'])}</title>
    <style>body{{background:#f1f5f9;margin:0;padding:24px;font-family:Arial,Helvetica,sans-serif}}
    .bar{{max-width:520px;margin:0 auto 14px auto;display:flex;gap:10px;justify-content:space-between;align-items:center}}
    .bar a,.bar button{{font-size:13px;font-weight:700;color:#334155;background:#fff;border:1px solid #cbd5e1;border-radius:10px;padding:8px 14px;text-decoration:none;cursor:pointer}}
    @media print{{body{{background:#fff;padding:0}} .bar{{display:none}}}}</style></head>
    <body>
        <div class="bar"><a href="{back_url}">← Back</a><a href="/billing/receipts/{school_id}">All receipts</a><button onclick="window.print()">🖨️ Print / Save as PDF</button></div>
        {_receipt_inner_html(r)}
    </body>
    </html>
    """


@router.get("/billing/receipts/{school_id}", response_class=HTMLResponse)
def list_receipts(school_id: int, request: Request):
    auth_error = require_school_session(request, school_id)
    if auth_error:
        return auth_error
    viewer = get_current_session_user(request)
    if not viewer:
        raise HTTPException(status_code=401, detail="Not logged in.")

    visibility = _receipt_visibility_sql(viewer)
    if visibility is None:
        raise HTTPException(status_code=403, detail="Payment receipts are available to school administrators only.")
    where, params = visibility
    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(f"""
                SELECT id, receipt_number, description, amount, issued_at FROM payment_receipts
                WHERE school_id = %s AND {where} ORDER BY id DESC LIMIT 100;
            """, (school_id,) + params)
            rows = cur.fetchall()

    items = "".join(f"""
        <tr class="border-b">
            <td class="p-3 text-xs font-mono"><a class="text-emerald-700 font-bold" href="/billing/receipt/{school_id}/{r['id']}">{esc(r['receipt_number'])}</a></td>
            <td class="p-3 text-xs text-slate-500">{r['issued_at']:%d %b %Y}</td>
            <td class="p-3 text-xs">{esc(r['description'])}</td>
            <td class="p-3 text-xs font-bold text-right">KES {float(r['amount']):,.2f}</td>
        </tr>""" for r in rows) or "<tr><td colspan='4' class='p-6 text-center text-xs text-slate-400'>No receipts yet — one appears here automatically after every successful payment.</td></tr>"
    body = f"""
        <a href="{get_dashboard_url(request, school_id)}" class="text-slate-500 hover:text-slate-700 text-xs font-bold inline-block">← Back to Dashboard</a>
        <div class="bg-white p-6 rounded-2xl border shadow-xs space-y-3">
            <h2 class="text-lg font-black text-slate-800">🧾 Payment Receipts</h2>
            <div class="overflow-x-auto"><table class="w-full text-sm">
                <thead><tr class="border-b-2 text-left text-[11px] uppercase text-slate-400"><th class="p-3">Receipt</th><th class="p-3">Date</th><th class="p-3">For</th><th class="p-3 text-right">Amount</th></tr></thead>
                <tbody>{items}</tbody>
            </table></div>
        </div>
    """
    return _page_shell("Receipts", body)


def _apply_successful_payment(cur, txn: dict, mpesa_receipt_number):
    """Credits one confirmed payment (M-Pesa or Jenga) and returns the receipt,
    if one is issued. The caller must already have moved the transaction to
    'completed' in this same database transaction, so it can only run once."""
    if txn["purpose"] == "subscription":
        days = txn["reference_id"] or 30
        cur.execute("""
            UPDATE schools
            SET subscription_expires_at = GREATEST(COALESCE(subscription_expires_at, NOW()), NOW()) + (%s || ' days')::INTERVAL,
                subscription_is_trial = FALSE
            WHERE id = %s;
        """, (days, txn["school_id"]))
    elif txn["purpose"] == "wallet_topup":
        # reference_id holds the user_id for a wallet top-up.
        cur.execute("""
            INSERT INTO staff_wallets (user_id, school_id, balance, updated_at)
            VALUES (%s, %s, %s, NOW())
            ON CONFLICT (user_id) DO UPDATE SET balance = staff_wallets.balance + EXCLUDED.balance, updated_at = NOW();
        """, (txn["reference_id"], txn["school_id"], txn["amount"]))
    elif txn["purpose"] == "sms_topup":
        # The M-Pesa confirmation code is the credit's unique
        # reference, so the same payment can never be credited twice
        # (even if someone also adds it by hand in the superadmin page).
        from notifications_routes import credit_sms_wallet
        credited = credit_sms_wallet(
            cur, txn["school_id"], txn["amount"], mpesa_receipt_number or f"STK-{txn['id']}",
            note={"jenga": "Equity (Jenga) top-up", "paystack": "Paystack top-up"}.get(txn.get("provider"), "M-Pesa top-up"), user_id=txn.get("initiated_by_user_id"),
        )
        if credited is None:
            logger.error("SMS top-up %s (M-Pesa %s) was NOT credited: that code was already credited.", txn["id"], mpesa_receipt_number)

    # Receipt for the payer — after crediting, and never able to undo it.
    return _issue_receipt_safely(cur, txn, mpesa_receipt_number)


def _callback_token_ok(request: Request) -> bool:
    """Safaricom does not sign STK callbacks, and a payer can see their own
    checkout id in the browser address bar — so without a secret, anyone could
    POST a fake 'payment succeeded' for their own id and get free credit. The
    secret lives only in the callback URL we give Safaricom (server-to-server),
    never on any page a user sees."""
    if not MPESA_CALLBACK_SECRET:
        return MPESA_ENV != "production"   # sandbox testing only; production always needs the secret
    supplied = request.query_params.get("token", "")
    return hmac.compare_digest(supplied.encode(), MPESA_CALLBACK_SECRET.encode())


@router.post("/api/v1/mpesa/callback")
async def mpesa_callback(request: Request):
    """Safaricom POSTs here after the customer completes or cancels the
    STK prompt. No session auth here — this call comes from Safaricom's
    servers, not a logged-in browser. Must always return 200 quickly or
    Daraja will retry."""
    if not _callback_token_ok(request):
        logger.warning("M-Pesa callback REJECTED: missing/incorrect token (or MPESA_CALLBACK_SECRET not set in production)")
        return JSONResponse({"ResultCode": 1, "ResultDesc": "Rejected"}, status_code=403)

    try:
        payload = await request.json()
    except Exception:
        logger.warning("M-Pesa callback received non-JSON body")
        return JSONResponse({"ResultCode": 0, "ResultDesc": "Accepted"})

    stk_callback = (payload.get("Body") or {}).get("stkCallback") or {}
    checkout_request_id = stk_callback.get("CheckoutRequestID")
    result_code = stk_callback.get("ResultCode")
    result_desc = stk_callback.get("ResultDesc")

    if not checkout_request_id:
        logger.warning("M-Pesa callback missing CheckoutRequestID: %s", payload)
        return JSONResponse({"ResultCode": 0, "ResultDesc": "Accepted"})

    issued_receipt = None
    mpesa_receipt_number = None
    paid_amount = None
    if result_code == 0:
        items = ((stk_callback.get("CallbackMetadata") or {}).get("Item")) or []
        for item in items:
            if item.get("Name") == "MpesaReceiptNumber":
                mpesa_receipt_number = item.get("Value")
            elif item.get("Name") == "Amount":
                paid_amount = item.get("Value")

    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT * FROM mpesa_transactions WHERE checkout_request_id = %s;", (checkout_request_id,))
            txn = cur.fetchone()

            if not txn or txn.get("provider") in ("jenga", "paystack"):
                logger.warning("M-Pesa callback for unknown CheckoutRequestID: %s", checkout_request_id)
                return JSONResponse({"ResultCode": 0, "ResultDesc": "Accepted"})

            new_status = "completed" if result_code == 0 else "failed"

            # The amount Safaricom says was paid must match what we asked for.
            if new_status == "completed" and paid_amount is not None:
                try:
                    amount_ok = int(float(paid_amount)) == int(float(txn["amount"]))
                except (TypeError, ValueError):
                    amount_ok = False
                if not amount_ok:
                    logger.error("M-Pesa callback amount mismatch for %s: paid %s, expected %s", checkout_request_id, paid_amount, txn["amount"])
                    new_status = "failed"
                    result_desc = f"Amount mismatch: paid {paid_amount}, expected {txn['amount']}. Not credited — check manually."

            # Only the FIRST callback for a payment may change it. Safaricom can
            # retry a callback, and a repeat must never credit twice. A payment
            # that is no longer 'pending' is left exactly as it is.
            cur.execute("""
                UPDATE mpesa_transactions
                SET status = %s, result_desc = %s, mpesa_receipt_number = %s, updated_at = NOW()
                WHERE checkout_request_id = %s AND status = 'pending'
                RETURNING id;
            """, (new_status, result_desc, mpesa_receipt_number, checkout_request_id))
            if cur.fetchone() is None:
                logger.info("M-Pesa callback for already-processed payment %s ignored (duplicate or late).", checkout_request_id)
                return JSONResponse({"ResultCode": 0, "ResultDesc": "Accepted"})

            if new_status == "completed":
                issued_receipt = _apply_successful_payment(cur, txn, mpesa_receipt_number)

            conn.commit()

    if issued_receipt:
        _email_receipt_in_background(issued_receipt)

    return JSONResponse({"ResultCode": 0, "ResultDesc": "Accepted"})


@router.get("/superadmin/billing/mpesa-transactions", response_class=HTMLResponse)
def superadmin_mpesa_transactions(request: Request):
    """Shows the last 30 mpesa_transactions rows exactly as stored —
    this is the ground truth for what actually happened to a payment,
    since it tells us whether Safaricom's callback ever reached us at
    all (status stuck on 'pending' = callback never arrived; status
    'completed' but the wallet/subscription still looks wrong = the
    callback arrived but something after that failed)."""
    auth_error = require_superadmin_session(request)
    if auth_error:
        return auth_error

    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("""
                SELECT t.*, s.name AS school_name
                FROM mpesa_transactions t
                LEFT JOIN schools s ON t.school_id = s.id
                ORDER BY t.created_at DESC
                LIMIT 30;
            """)
            txns = cur.fetchall()

    rows = ""
    for t in txns:
        status_color = {"completed": "text-emerald-700", "failed": "text-rose-600", "pending": "text-amber-600"}.get(t["status"], "text-slate-500")
        rows += f"""
        <tr class="border-b text-xs">
            <td class="p-2">{t['id']}</td>
            <td class="p-2">{esc(t['school_name'] or '—')}</td>
            <td class="p-2">{esc(t['purpose'])} <span class="text-slate-400">({esc(t.get('provider') or 'mpesa')})</span></td>
            <td class="p-2">{t['reference_id'] if t['reference_id'] is not None else '—'}</td>
            <td class="p-2">KES {t['amount']:,.0f}</td>
            <td class="p-2 font-mono">{esc(t['phone_number'])}</td>
            <td class="p-2 font-bold {status_color}">{esc(t['status'])}</td>
            <td class="p-2">{esc(t['mpesa_receipt_number'] or '—')}</td>
            <td class="p-2 text-slate-400">{esc((t['result_desc'] or '—')[:60])}</td>
            <td class="p-2 text-slate-400">{t['created_at'].strftime('%d %b %H:%M')}</td>
        </tr>
        """

    body = f"""
        <a href="/superadmin/billing/settings" class="text-slate-500 hover:text-slate-700 text-xs font-bold inline-block">← Back to Billing Settings</a>
        <div class="bg-white p-6 rounded-2xl border shadow-xs space-y-4 overflow-x-auto">
            <h2 class="text-lg font-black text-slate-800">Recent Payments (M-Pesa and Equity)</h2>
            <a href="/superadmin/billing/jenga-ipn" class="text-emerald-700 text-xs font-bold">Equity (Jenga) notifications →</a>
            <a href="/superadmin/billing/paystack" class="text-emerald-700 text-xs font-bold ml-3">Paystack →</a>
            <p class="text-xs text-slate-400">If a payment shows status "pending" here even though the customer got a real M-Pesa confirmation SMS, Safaricom's callback never reached this server — almost always a wrong/unreachable MPESA_CALLBACK_URL. If it shows "completed" but a wallet/subscription still looks unpaid, the callback arrived but something in processing it failed.</p>
            <table class="w-full min-w-[900px]">
                <thead><tr class="border-b-2 text-xs text-left"><th class="p-2">ID</th><th class="p-2">School</th><th class="p-2">Purpose</th><th class="p-2">Ref</th><th class="p-2">Amount</th><th class="p-2">Phone</th><th class="p-2">Status</th><th class="p-2">Receipt</th><th class="p-2">Result</th><th class="p-2">Created</th></tr></thead>
                <tbody>{rows if rows else '<tr><td colspan="10" class="p-4 text-center text-slate-400">No transactions yet.</td></tr>'}</tbody>
            </table>
        </div>
    """
    return _page_shell("M-Pesa Transactions", body)


# ---------------------------------------------------------------------
# Super Admin: every payment receipt, across every school.
# Read-only — nothing here can create, change or delete a receipt.
# ---------------------------------------------------------------------
RECEIPTS_PER_PAGE = 50


def _parse_date_or_none(raw):
    try:
        return datetime.datetime.strptime((raw or "").strip(), "%Y-%m-%d").date()
    except ValueError:
        return None


def _receipt_filters(school_id, date_from, date_to, q):
    """Builds the WHERE clause shared by the list page and the CSV export.
    Every value goes through query parameters — nothing is pasted into SQL."""
    where, params = ["1=1"], []
    if (school_id or "").strip().isdigit():
        where.append("pr.school_id = %s")
        params.append(int(school_id))
    d_from, d_to = _parse_date_or_none(date_from), _parse_date_or_none(date_to)
    if d_from:
        where.append("pr.issued_at >= %s")
        params.append(d_from)
    if d_to:
        where.append("pr.issued_at < %s::date + INTERVAL '1 day'")
        params.append(d_to)
    q = (q or "").strip()
    if q:
        where.append("(pr.receipt_number ILIKE %s OR pr.mpesa_receipt_number ILIKE %s OR s.name ILIKE %s OR pr.payer_name ILIKE %s OR pr.payer_phone ILIKE %s)")
        params.extend([f"%{q}%"] * 5)
    return " AND ".join(where), params, d_from, d_to, q


@router.get("/superadmin/billing/receipts", response_class=HTMLResponse)
def superadmin_all_receipts(request: Request, school_id: str = "", date_from: str = "", date_to: str = "",
                            q: str = "", page: int = 1):
    auth_error = require_superadmin_session(request)
    if auth_error:
        return auth_error

    where, params, d_from, d_to, q = _receipt_filters(school_id, date_from, date_to, q)
    page = max(int(page or 1), 1)
    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(f"""
                SELECT COUNT(*) AS n, COALESCE(SUM(pr.amount), 0) AS total
                FROM payment_receipts pr JOIN schools s ON s.id = pr.school_id WHERE {where};
            """, tuple(params))
            agg = cur.fetchone()
            cur.execute(f"""
                SELECT pr.id, pr.receipt_number, pr.issued_at, pr.description, pr.amount, pr.payer_name,
                       pr.mpesa_receipt_number, pr.email_status, s.name AS school_name
                FROM payment_receipts pr JOIN schools s ON s.id = pr.school_id
                WHERE {where} ORDER BY pr.id DESC LIMIT %s OFFSET %s;
            """, tuple(params) + (RECEIPTS_PER_PAGE, (page - 1) * RECEIPTS_PER_PAGE))
            rows = cur.fetchall()
            cur.execute("SELECT id, name FROM schools ORDER BY name ASC;")
            schools = cur.fetchall()

    total_count, total_amount = int(agg["n"]), float(agg["total"])
    pages = max((total_count + RECEIPTS_PER_PAGE - 1) // RECEIPTS_PER_PAGE, 1)

    from urllib.parse import urlencode
    def _qs(**extra):
        base = {"school_id": school_id, "date_from": d_from or "", "date_to": d_to or "", "q": q}
        base.update(extra)
        return urlencode({k: v for k, v in base.items() if v not in ("", None)})

    school_options = '<option value="">All schools</option>' + "".join(
        f'<option value="{s["id"]}" {"selected" if str(s["id"]) == (school_id or "").strip() else ""}>{esc(s["name"])}</option>' for s in schools)

    items = "".join(f"""
        <tr class="border-b text-xs">
            <td class="p-2 font-mono"><a class="text-emerald-700 font-bold" href="/superadmin/billing/receipt/{r['id']}">{esc(r['receipt_number'])}</a></td>
            <td class="p-2 text-slate-500 whitespace-nowrap">{r['issued_at']:%d %b %Y}</td>
            <td class="p-2 font-semibold text-slate-700">{esc(r['school_name'])}</td>
            <td class="p-2">{esc(r['description'])}</td>
            <td class="p-2 text-slate-500">{esc(r['payer_name'] or '—')}</td>
            <td class="p-2 font-mono">{esc(r['mpesa_receipt_number'] or '—')}</td>
            <td class="p-2 font-bold text-right whitespace-nowrap">KES {float(r['amount']):,.2f}</td>
            <td class="p-2 text-slate-400">{esc(r['email_status'] or '—')}</td>
        </tr>""" for r in rows) or "<tr><td colspan='8' class='p-6 text-center text-xs text-slate-400'>No receipts match these filters.</td></tr>"

    prev_link = f'<a class="px-3 py-1.5 border rounded-lg text-xs font-bold" href="?{_qs(page=page - 1)}">← Previous</a>' if page > 1 else ""
    next_link = f'<a class="px-3 py-1.5 border rounded-lg text-xs font-bold" href="?{_qs(page=page + 1)}">Next →</a>' if page < pages else ""

    body = f"""
        <a href="/superadmin/dashboard" class="text-slate-500 hover:text-slate-700 text-xs font-bold inline-block">← Back to Super Admin Portal</a>
        <div class="bg-white p-6 rounded-2xl border shadow-xs space-y-4">
            <div class="flex items-center justify-between flex-wrap gap-2">
                <h2 class="text-lg font-black text-slate-800">🧾 All Payment Receipts</h2>
                <a href="/superadmin/billing/receipts.csv?{_qs()}" class="bg-emerald-600 hover:bg-emerald-700 text-white text-xs font-bold px-3 py-2 rounded-lg">⬇ Download CSV</a>
            </div>
            <form method="get" action="/superadmin/billing/receipts" class="grid grid-cols-2 md:grid-cols-5 gap-2">
                <select name="school_id" class="p-2 border rounded-lg text-xs bg-white md:col-span-2">{school_options}</select>
                <input type="date" name="date_from" value="{d_from or ''}" class="p-2 border rounded-lg text-xs" title="From">
                <input type="date" name="date_to" value="{d_to or ''}" class="p-2 border rounded-lg text-xs" title="To">
                <input type="text" name="q" value="{esc(q)}" placeholder="Receipt no., M-Pesa code, payer…" class="p-2 border rounded-lg text-xs md:col-span-4">
                <button type="submit" class="bg-slate-800 hover:bg-slate-900 text-white text-xs font-bold rounded-lg px-3 py-2">Filter</button>
            </form>
            <div class="grid grid-cols-2 gap-3">
                <div class="bg-emerald-50 rounded-xl p-3 text-center"><div class="text-[10px] font-bold text-emerald-700 uppercase">Receipts</div><div class="text-xl font-black">{total_count:,}</div></div>
                <div class="bg-emerald-50 rounded-xl p-3 text-center"><div class="text-[10px] font-bold text-emerald-700 uppercase">Total</div><div class="text-xl font-black">KES {total_amount:,.0f}</div></div>
            </div>
            <div class="overflow-x-auto"><table class="w-full min-w-[820px] text-left">
                <thead><tr class="border-b-2 text-[11px] uppercase text-slate-400"><th class="p-2">Receipt</th><th class="p-2">Date</th><th class="p-2">School</th><th class="p-2">For</th><th class="p-2">Payer</th><th class="p-2">M-Pesa code</th><th class="p-2 text-right">Amount</th><th class="p-2">Email</th></tr></thead>
                <tbody>{items}</tbody>
            </table></div>
            <div class="flex items-center justify-between text-xs text-slate-400">
                <span>Page {page} of {pages}</span><span class="flex gap-2">{prev_link}{next_link}</span>
            </div>
        </div>
    """
    return _page_shell("All Receipts", body, wide=True)


def _csv_safe(value):
    """Stops a school/payer name starting with = + - @ from running as a
    formula when the CSV is opened in Excel."""
    text = "" if value is None else str(value)
    return "'" + text if text[:1] in ("=", "+", "-", "@") else text


@router.get("/superadmin/billing/receipts.csv")
def superadmin_all_receipts_csv(request: Request, school_id: str = "", date_from: str = "", date_to: str = "", q: str = ""):
    auth_error = require_superadmin_session(request)
    if auth_error:
        return auth_error
    where, params, *_ = _receipt_filters(school_id, date_from, date_to, q)
    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(f"""
                SELECT pr.receipt_number, pr.issued_at, s.name AS school_name, pr.description, pr.period_note,
                       pr.payer_name, pr.payer_phone, pr.mpesa_receipt_number, pr.amount
                FROM payment_receipts pr JOIN schools s ON s.id = pr.school_id
                WHERE {where} ORDER BY pr.id DESC;
            """, tuple(params))
            rows = cur.fetchall()
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["Receipt no.", "Date (EAT)", "School", "For", "Note", "Payer", "Payer phone", "M-Pesa code", "Amount (KES)"])
    for r in rows:
        writer.writerow([_csv_safe(r["receipt_number"]), r["issued_at"].strftime("%Y-%m-%d %H:%M"), _csv_safe(r["school_name"]),
                         _csv_safe(r["description"]), _csv_safe(r["period_note"]), _csv_safe(r["payer_name"]),
                         _csv_safe(r["payer_phone"]), _csv_safe(r["mpesa_receipt_number"]), f"{float(r['amount']):.2f}"])
    return Response(content="\ufeff" + out.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="elimu-hub-receipts-{_eat_now():%Y%m%d}.csv"'})


@router.get("/superadmin/billing/receipt/{receipt_id}", response_class=HTMLResponse)
def superadmin_view_receipt(receipt_id: int, request: Request):
    auth_error = require_superadmin_session(request)
    if auth_error:
        return auth_error
    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("""
                SELECT pr.*, s.name AS school_name FROM payment_receipts pr
                JOIN schools s ON s.id = pr.school_id WHERE pr.id = %s;
            """, (receipt_id,))
            r = cur.fetchone()
    if not r:
        raise HTTPException(status_code=404, detail="Receipt not found.")
    return f"""
    <!DOCTYPE html>
    <html>
    <head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1.0"><title>Receipt {esc(r['receipt_number'])}</title>
    <style>body{{background:#f1f5f9;margin:0;padding:24px;font-family:Arial,Helvetica,sans-serif}}
    .bar{{max-width:520px;margin:0 auto 14px auto;display:flex;gap:10px;justify-content:space-between;align-items:center}}
    .bar a,.bar button{{font-size:13px;font-weight:700;color:#334155;background:#fff;border:1px solid #cbd5e1;border-radius:10px;padding:8px 14px;text-decoration:none;cursor:pointer}}
    @media print{{body{{background:#fff;padding:0}} .bar{{display:none}}}}</style></head>
    <body>
        <div class="bar"><a href="/superadmin/billing/receipts">← All receipts</a><button onclick="window.print()">🖨️ Print / Save as PDF</button></div>
        {_receipt_inner_html(r)}
    </body>
    </html>
    """


@router.get("/superadmin/billing/mpesa-diagnostic", response_class=HTMLResponse)
def superadmin_mpesa_diagnostic(request: Request):
    """Shows whether the RUNNING process actually sees each MPESA_*
    environment variable as set — never the values themselves. This
    exists because 'I set it on Render' and 'this process can see it'
    are two different claims, and the only way to tell them apart for
    sure is to ask the process directly rather than guess from
    screenshots of the dashboard."""
    auth_error = require_superadmin_session(request)
    if auth_error:
        return auth_error

    # These aren't secrets — a public URL and a public test shortcode —
    # so show them in full rather than masked, since seeing the exact
    # value is the whole point of checking a callback delivery failure.
    NON_SENSITIVE = {"MPESA_ENV", "MPESA_SHORTCODE", "MPESA_CALLBACK_URL"}

    checks = [
        ("MPESA_ENV", MPESA_ENV, "sandbox' or 'production"),
        ("MPESA_CONSUMER_KEY", MPESA_CONSUMER_KEY, None),
        ("MPESA_CONSUMER_SECRET", MPESA_CONSUMER_SECRET, None),
        ("MPESA_SHORTCODE", MPESA_SHORTCODE, "174379 in sandbox"),
        ("MPESA_PASSKEY", MPESA_PASSKEY, None),
        ("MPESA_CALLBACK_URL", MPESA_CALLBACK_URL, None),
        ("MPESA_CALLBACK_SECRET", MPESA_CALLBACK_SECRET, "required in production"),
    ]

    rows = ""
    for name, value, hint in checks:
        is_set = bool(value)
        status = f"<span class='text-emerald-700 font-bold'>✅ Set ({len(value)} characters)</span>" if is_set else "<span class='text-rose-600 font-bold'>❌ Not set / empty</span>"
        if not is_set:
            preview = ""
        elif name in NON_SENSITIVE:
            shown_value = re.sub(r"(token=)[^&]+", lambda m: m.group(1) + "••••", value)
            preview = f"<span class='text-slate-600 text-xs font-mono'>{esc(shown_value)}</span>"
        elif len(value) > 4:
            preview = f"<span class='text-slate-400 text-xs'>starts with: {esc(value[:4])}…</span>"
        else:
            preview = ""
        rows += f"""
        <tr class="border-b">
            <td class="p-3 font-mono text-xs font-bold">{name}</td>
            <td class="p-3">{status}</td>
            <td class="p-3">{preview}</td>
        </tr>
        """

    body = f"""
        <a href="/superadmin/billing/settings" class="text-slate-500 hover:text-slate-700 text-xs font-bold inline-block">← Back to Billing Settings</a>
        <div class="bg-white p-6 rounded-2xl border shadow-xs space-y-4">
            <h2 class="text-lg font-black text-slate-800">M-Pesa Environment Variable Check</h2>
            <p class="text-xs text-slate-400">This checks what the CURRENTLY RUNNING process actually sees — not what's saved on Render's dashboard. If a variable shows "Not set" here after you've saved it and redeployed, the name almost certainly doesn't match exactly (case, spelling, a stray space) between what's on Render and what the code reads.</p>
            <table class="w-full text-sm">
                <thead><tr class="border-b-2"><th class="p-3 text-left">Variable</th><th class="p-3 text-left">Status</th><th class="p-3 text-left"></th></tr></thead>
                <tbody>{rows}</tbody>
            </table>
            <a href="/superadmin/billing/receipts" class="block text-center w-full bg-emerald-600 hover:bg-emerald-700 text-white text-xs py-2.5 rounded-xl font-semibold transition mb-2">🧾 View All Payment Receipts</a>
            <a href="/superadmin/billing/mpesa-transactions" class="block text-center w-full bg-indigo-600 hover:bg-indigo-700 text-white text-xs py-2.5 rounded-xl font-semibold transition">📋 View Recent Transactions</a>
        </div>
    """
    return _page_shell("M-Pesa Diagnostic", body)


@router.get("/superadmin/billing/settings", response_class=HTMLResponse)
def superadmin_billing_settings_page(request: Request, saved: str = None):
    auth_error = require_superadmin_session(request)
    if auth_error:
        return auth_error

    settings = get_billing_settings()

    # Revenue actually collected (completed transactions only — pending
    # or failed ones never moved real money). Subscriptions and staff
    # wallet top-ups are the only two channels money ever comes in
    # through; 'scheme_print' is a legacy purpose from before the wallet
    # model and is included in the staff total for historical accuracy,
    # in case any old direct per-scheme payments exist.
    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("""
                SELECT purpose, COUNT(*) AS cnt, COALESCE(SUM(amount), 0) AS total
                FROM mpesa_transactions
                WHERE status = 'completed'
                GROUP BY purpose;
            """)
            by_purpose = {r['purpose']: r for r in cur.fetchall()}

    subscription_total = float(by_purpose.get('subscription', {}).get('total', 0) or 0)
    subscription_count = by_purpose.get('subscription', {}).get('cnt', 0) or 0
    staff_total = float(by_purpose.get('wallet_topup', {}).get('total', 0) or 0) + float(by_purpose.get('scheme_print', {}).get('total', 0) or 0)
    staff_count = (by_purpose.get('wallet_topup', {}).get('cnt', 0) or 0) + (by_purpose.get('scheme_print', {}).get('cnt', 0) or 0)
    sms_total = float(by_purpose.get('sms_topup', {}).get('total', 0) or 0)
    sms_count = by_purpose.get('sms_topup', {}).get('cnt', 0) or 0

    revenue_cards = f"""
        <div class="grid grid-cols-1 sm:grid-cols-3 gap-3">
            <div class="bg-gradient-to-br from-indigo-50 to-white border border-indigo-100 rounded-xl p-4">
                <p class="text-[10px] text-indigo-700 font-bold uppercase tracking-wide">Collected from Schools (Subscriptions)</p>
                <p class="text-2xl font-black text-slate-900">KES {subscription_total:,.0f}</p>
                <p class="text-xs text-slate-400">{subscription_count} completed payment(s)</p>
            </div>
            <div class="bg-gradient-to-br from-emerald-50 to-white border border-emerald-100 rounded-xl p-4">
                <p class="text-[10px] text-emerald-700 font-bold uppercase tracking-wide">Collected from Staff (Wallet Top-ups)</p>
                <p class="text-2xl font-black text-slate-900">KES {staff_total:,.0f}</p>
                <p class="text-xs text-slate-400">{staff_count} completed payment(s)</p>
            </div>
            <div class="bg-gradient-to-br from-amber-50 to-white border border-amber-100 rounded-xl p-4">
                <p class="text-[10px] text-amber-700 font-bold uppercase tracking-wide">Collected from Schools (SMS Credit)</p>
                <p class="text-2xl font-black text-slate-900">KES {sms_total:,.0f}</p>
                <p class="text-xs text-slate-400">{sms_count} completed payment(s)</p>
            </div>
        </div>
    """

    # Price preview: what every school WOULD be charged under the per-learner
    # rates below, each at ITS OWN category rate or agreed rate (shown even
    # while the mode is still flat, so the Super Admin can check the numbers
    # against live schools before switching anything).
    preview_settings = dict(settings, subscription_pricing_mode="per_student")
    rates_set = all(settings[k] > 0 for k in ("subscription_per_student_termly", "subscription_per_student_yearly",
                                              "private_per_student_termly", "private_per_student_yearly"))
    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("""
                SELECT sc.id, sc.name, sc.status, sc.ownership,
                    (SELECT COUNT(*) FROM students st WHERE st.school_id = sc.id AND (st.status IS NULL OR st.status != 'GRADUATED')) AS learners,
                    bt.custom_per_student_termly, bt.custom_per_student_yearly, bt.custom_minimum_termly, bt.custom_minimum_yearly
                FROM schools sc LEFT JOIN school_billing_terms bt ON bt.school_id = sc.id
                WHERE sc.status != 'deactivated' ORDER BY sc.name ASC;
            """)
            preview_schools = cur.fetchall()
    preview_rows, total_new_termly, total_flat_termly, unclassified_count = "", 0, 0, 0
    _src_label = {"public": "public rate", "private": "private rate", "agreed": "agreed rate", "unclassified": "not classified"}
    for sc in preview_schools:
        custom = {k: (float(sc[k]) if sc[k] is not None else None) for k in
                  ("custom_per_student_termly", "custom_per_student_yearly", "custom_minimum_termly", "custom_minimum_yearly")}
        pricing = {"ownership": sc["ownership"], "custom": custom if any(v is not None for v in custom.values()) else None}
        q_term = calculate_subscription_amount(preview_settings, sc["learners"], "termly", pricing)
        q_year = calculate_subscription_amount(preview_settings, sc["learners"], "yearly", pricing)
        unclassified = q_term["source"] == "unclassified"
        unclassified_count += 1 if unclassified else 0
        total_new_termly += q_term["amount"]
        total_flat_termly += settings["subscription_termly_amount"]
        note = " <span class='text-[10px] text-amber-600'>(minimum)</span>" if q_term["minimum_applied"] else ""
        shown = rates_set and not unclassified
        cat = {"public": "Public", "private": "Private"}.get(sc["ownership"], "—")
        preview_rows += f"""
            <tr class="border-b border-slate-100 text-xs {'bg-amber-50' if unclassified else ''}">
                <td class="p-2 font-semibold text-slate-700"><a href="/superadmin/billing/school/{sc['id']}" class="hover:underline">{esc(sc['name'])}</a></td>
                <td class="p-2">{cat}<span class="block text-[10px] text-slate-400">{_src_label[q_term['source']]}</span></td>
                <td class="p-2 text-center">{sc['learners']:,}</td>
                <td class="p-2 text-right font-bold">{'KES {:,.0f}'.format(q_term['amount']) if shown else '—'}{note if shown else ''}</td>
                <td class="p-2 text-right font-bold">{'KES {:,.0f}'.format(q_year['amount']) if shown else '—'}</td>
                <td class="p-2 text-right text-slate-400">KES {settings['subscription_termly_amount']:,.0f}</td>
            </tr>"""
    preview_html = f"""
        <div class="bg-white p-6 rounded-2xl border shadow-xs space-y-3">
            <h3 class="text-sm font-black text-slate-800">Price preview — by population</h3>
            <p class="text-xs text-slate-400">What each school would pay at its own category rate (active learners only; graduated learners are not counted). Nothing is charged differently until you switch the pricing method to "By population" and save.</p>
            {"" if rates_set else "<p class='text-xs text-amber-700 bg-amber-50 border border-amber-200 rounded-lg px-3 py-2'>Enter a per-learner rate for BOTH public and private schools (term and year) and save to see the preview.</p>"}
            {f"<p class='text-xs text-amber-700 bg-amber-50 border border-amber-200 rounded-lg px-3 py-2'>⚠️ {unclassified_count} school(s) haven't been classified as public or private yet. <a href='/superadmin/billing/school-categories' class='font-bold underline'>Classify them</a> — you can't switch to per-learner billing until every school is classified.</p>" if unclassified_count else ""}
            <div class="overflow-x-auto"><table class="w-full text-left">
                <thead><tr class="text-[10px] uppercase tracking-wide text-slate-400 border-b">
                    <th class="p-2">School</th><th class="p-2">Category</th><th class="p-2 text-center">Learners</th><th class="p-2 text-right">Per term</th><th class="p-2 text-right">Per year</th><th class="p-2 text-right">Current flat (term)</th>
                </tr></thead>
                <tbody>{preview_rows or "<tr><td colspan='6' class='p-4 text-center text-slate-400 italic'>No schools yet.</td></tr>"}</tbody>
            </table></div>
            {f"<p class='text-xs text-slate-500'>If every classified school paid for one term: <b>KES {total_new_termly:,.0f}</b> by population vs <b>KES {total_flat_termly:,.0f}</b> flat.</p>" if rates_set and preview_schools else ""}
        </div>
    """

    mode_is_pop = settings["subscription_pricing_mode"] == "per_student"

    body = f"""
        <a href="/superadmin/dashboard" class="text-slate-500 hover:text-slate-700 text-xs font-bold inline-block">← Back to Super Admin Portal</a>
        <div class="bg-white p-6 rounded-2xl border shadow-xs space-y-4">
            <h2 class="text-lg font-black text-slate-800">Billing Settings</h2>
            {revenue_cards}
            <p class="text-xs text-slate-400">These are the only place prices are set in the whole system — every school subscription payment and every teacher's scheme print/download payment uses these amounts.</p>
            <a href="/superadmin/billing/mpesa-diagnostic" class="text-xs font-bold text-indigo-700 hover:text-indigo-900 inline-block">🔍 Check M-Pesa environment variables</a>
            <a href="/superadmin/billing/school-categories" class="text-xs font-bold text-indigo-700 hover:text-indigo-900 inline-block ml-4">🏷️ School Categories (public / private) &amp; agreed rates</a>
            <a href="/superadmin/billing/paystack" class="text-xs font-bold text-indigo-700 hover:text-indigo-900 inline-block ml-4">💳 Paystack</a>
            <a href="/superadmin/billing/jenga-ipn" class="text-xs font-bold text-indigo-700 hover:text-indigo-900 inline-block ml-4">🏦 Equity (Jenga)</a>
            {"<div class='bg-emerald-50 border border-emerald-200 text-emerald-800 text-xs px-4 py-2 rounded-xl'>✅ Saved.</div>" if saved else ""}
            <form method="post" action="/superadmin/billing/settings" class="space-y-4">
                <div class="border rounded-xl p-4 space-y-2 bg-slate-50">
                    <label class="text-xs font-bold text-slate-500">How are schools charged for their subscription?</label>
                    <select name="subscription_pricing_mode" class="w-full p-2.5 border rounded-lg bg-white">
                        <option value="flat" {"" if mode_is_pop else "selected"}>Flat rate — the same fee for every school</option>
                        <option value="per_student" {"selected" if mode_is_pop else ""}>By population — per learner</option>
                    </select>
                    <p class="text-[11px] text-slate-400">Population = each school's active learners (graduated learners are not counted). Check the preview below before switching.</p>
                </div>
                <div class="border rounded-xl p-4 space-y-3">
                    <h3 class="text-sm font-black text-slate-800">🏛️ Public schools — per learner</h3>
                    <div class="grid grid-cols-2 gap-3">
                        <div>
                            <label class="text-xs font-bold text-slate-500">Per learner — Per Term (KES)</label>
                            <input type="number" step="0.01" min="0" name="subscription_per_student_termly" value="{settings['subscription_per_student_termly']:.2f}" class="w-full p-2.5 border rounded-lg mt-1 bg-white">
                        </div>
                        <div>
                            <label class="text-xs font-bold text-slate-500">Per learner — Per Year (KES)</label>
                            <input type="number" step="0.01" min="0" name="subscription_per_student_yearly" value="{settings['subscription_per_student_yearly']:.2f}" class="w-full p-2.5 border rounded-lg mt-1 bg-white">
                        </div>
                        <div>
                            <label class="text-xs font-bold text-slate-500">Minimum fee — Per Term (KES)</label>
                            <input type="number" step="1" min="0" name="subscription_minimum_termly" value="{settings['subscription_minimum_termly']:.0f}" class="w-full p-2.5 border rounded-lg mt-1 bg-white">
                        </div>
                        <div>
                            <label class="text-xs font-bold text-slate-500">Minimum fee — Per Year (KES)</label>
                            <input type="number" step="1" min="0" name="subscription_minimum_yearly" value="{settings['subscription_minimum_yearly']:.0f}" class="w-full p-2.5 border rounded-lg mt-1 bg-white">
                        </div>
                    </div>
                </div>
                <div class="border rounded-xl p-4 space-y-3">
                    <h3 class="text-sm font-black text-slate-800">🏫 Private schools — default per learner</h3>
                    <div class="grid grid-cols-2 gap-3">
                        <div>
                            <label class="text-xs font-bold text-slate-500">Per learner — Per Term (KES)</label>
                            <input type="number" step="0.01" min="0" name="private_per_student_termly" value="{settings['private_per_student_termly']:.2f}" class="w-full p-2.5 border rounded-lg mt-1 bg-white">
                        </div>
                        <div>
                            <label class="text-xs font-bold text-slate-500">Per learner — Per Year (KES)</label>
                            <input type="number" step="0.01" min="0" name="private_per_student_yearly" value="{settings['private_per_student_yearly']:.2f}" class="w-full p-2.5 border rounded-lg mt-1 bg-white">
                        </div>
                        <div>
                            <label class="text-xs font-bold text-slate-500">Minimum fee — Per Term (KES)</label>
                            <input type="number" step="1" min="0" name="private_minimum_termly" value="{settings['private_minimum_termly']:.0f}" class="w-full p-2.5 border rounded-lg mt-1 bg-white">
                        </div>
                        <div>
                            <label class="text-xs font-bold text-slate-500">Minimum fee — Per Year (KES)</label>
                            <input type="number" step="1" min="0" name="private_minimum_yearly" value="{settings['private_minimum_yearly']:.0f}" class="w-full p-2.5 border rounded-lg mt-1 bg-white">
                        </div>
                    </div>
                    <p class="text-[11px] text-slate-400">These apply to every private school. To give one private school its own agreed rate, open it from <a href="/superadmin/billing/school-categories" class="text-indigo-700 font-bold">School Categories</a> and use <b>Terms</b>.</p>
                </div>
                <div class="grid grid-cols-2 gap-3 border-t pt-4">
                    <div>
                        <label class="text-xs font-bold text-slate-500">Flat rate — Per Term (KES)</label>
                        <input type="number" step="1" min="0" name="subscription_termly_amount" value="{settings['subscription_termly_amount']:.0f}" required class="w-full p-2.5 border rounded-lg mt-1 bg-white">
                    </div>
                    <div>
                        <label class="text-xs font-bold text-slate-500">Flat rate — Per Year (KES)</label>
                        <input type="number" step="1" min="0" name="subscription_yearly_amount" value="{settings['subscription_yearly_amount']:.0f}" required class="w-full p-2.5 border rounded-lg mt-1 bg-white">
                    </div>
                    <p class="col-span-2 text-[11px] text-slate-400">Flat rates are only used while the method above is "Flat rate".</p>
                </div>
                <div>
                    <label class="text-xs font-bold text-slate-500">Scheme of work print/download — per teacher, per scheme, per year (KES)</label>
                    <input type="number" step="1" min="0" name="scheme_print_amount" value="{settings['scheme_print_amount']:.0f}" required class="w-full p-2.5 border rounded-lg mt-1 bg-white">
                </div>
                <button type="submit" class="w-full bg-emerald-600 hover:bg-emerald-700 text-white py-2.5 rounded-xl text-sm font-bold transition">Save Prices</button>
            </form>
        </div>
        {preview_html}
    """
    return _page_shell("Billing Settings", body, wide=True)


@router.post("/superadmin/billing/settings")
def superadmin_billing_settings_save(
    request: Request,
    subscription_termly_amount: float = Form(...),
    subscription_yearly_amount: float = Form(...),
    scheme_print_amount: float = Form(...),
    # New fields arrive as text so a blank or missing value (e.g. an old
    # cached copy of the form) keeps the current setting instead of zeroing it.
    subscription_pricing_mode: str = Form(""),
    subscription_per_student_termly: str = Form(""),
    subscription_per_student_yearly: str = Form(""),
    subscription_minimum_termly: str = Form(""),
    subscription_minimum_yearly: str = Form(""),
    private_per_student_termly: str = Form(""),
    private_per_student_yearly: str = Form(""),
    private_minimum_termly: str = Form(""),
    private_minimum_yearly: str = Form(""),
):
    auth_error = require_superadmin_session(request)
    if auth_error:
        return auth_error

    for label, value in [
        ("Per Term subscription", subscription_termly_amount),
        ("Per Year subscription", subscription_yearly_amount),
        ("Scheme print/download", scheme_print_amount),
    ]:
        if value < 0 or not math.isfinite(value):
            raise HTTPException(status_code=400, detail=f"{label} price cannot be negative.")

    current = get_billing_settings()

    def _money(label, raw, keep):
        raw = (raw or "").strip()
        if raw == "":
            return keep
        try:
            value = float(raw)
        except ValueError:
            raise HTTPException(status_code=400, detail=f"{label} must be a number.")
        if value < 0 or not math.isfinite(value):
            raise HTTPException(status_code=400, detail=f"{label} cannot be negative.")
        return value

    per_student_termly = _money("Per-learner term rate", subscription_per_student_termly, current["subscription_per_student_termly"])
    per_student_yearly = _money("Per-learner year rate", subscription_per_student_yearly, current["subscription_per_student_yearly"])
    minimum_termly = _money("Per-term minimum fee", subscription_minimum_termly, current["subscription_minimum_termly"])
    minimum_yearly = _money("Per-year minimum fee", subscription_minimum_yearly, current["subscription_minimum_yearly"])
    private_termly = _money("Private per-learner term rate", private_per_student_termly, current["private_per_student_termly"])
    private_yearly = _money("Private per-learner year rate", private_per_student_yearly, current["private_per_student_yearly"])
    private_min_termly = _money("Private per-term minimum fee", private_minimum_termly, current["private_minimum_termly"])
    private_min_yearly = _money("Private per-year minimum fee", private_minimum_yearly, current["private_minimum_yearly"])

    mode = (subscription_pricing_mode or "").strip() or current["subscription_pricing_mode"]
    if mode not in ("flat", "per_student"):
        raise HTTPException(status_code=400, detail="Unknown pricing method.")
    if mode == "per_student" and (per_student_termly <= 0 or per_student_yearly <= 0 or private_termly <= 0 or private_yearly <= 0):
        raise HTTPException(status_code=400, detail="Set a per-learner rate (Per Term and Per Year) for BOTH public and private schools before switching to population-based pricing.")
    if mode == "per_student":
        # A school with no category can't be priced, and would be unable to
        # pay. Refuse the switch until every live school is classified.
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT COUNT(*) FROM schools WHERE status != 'deactivated' AND ownership IS NULL;")
                unclassified = cur.fetchone()[0]
        if unclassified:
            raise HTTPException(status_code=400, detail=f"{unclassified} school(s) haven't been classified as public or private yet. Classify them on the School Categories page first, then switch.")

    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE billing_settings
                SET subscription_termly_amount = %s,
                    subscription_yearly_amount = %s,
                    scheme_print_amount = %s,
                    subscription_pricing_mode = %s,
                    subscription_per_student_termly = %s,
                    subscription_per_student_yearly = %s,
                    subscription_minimum_termly = %s,
                    subscription_minimum_yearly = %s,
                    private_per_student_termly = %s,
                    private_per_student_yearly = %s,
                    private_minimum_termly = %s,
                    private_minimum_yearly = %s,
                    updated_at = NOW()
                WHERE id = 1;
            """, (subscription_termly_amount, subscription_yearly_amount, scheme_print_amount,
                  mode, per_student_termly, per_student_yearly, minimum_termly, minimum_yearly,
                  private_termly, private_yearly, private_min_termly, private_min_yearly))
            conn.commit()

    return RedirectResponse(url="/superadmin/billing/settings?saved=1", status_code=303)


# ---------------------------------------------------------------------
# Public / private school categories and agreed rates (Super Admin only).
#
# The category is declared when a school registers, but only a SUPER ADMIN
# can change it afterwards — otherwise a school could simply pick the cheaper
# rate. A category isn't "confirmed" until a super admin ticks it here.
# ---------------------------------------------------------------------
def _billing_audit(cur, request, school_id, action, details):
    """Audit entry in a savepoint, so a logging hiccup can never undo the
    real change."""
    try:
        cur.execute("SAVEPOINT billing_audit_sp;")
        user_id = request.cookies.get("session_user_id")
        label = None
        if user_id:
            cur.execute("SELECT full_name, email FROM users WHERE id = %s;", (user_id,))
            row = cur.fetchone()
            if row:
                label = (row["full_name"] or row["email"]) if isinstance(row, dict) else (row[0] or row[1])
        cur.execute("INSERT INTO audit_log (school_id, user_id, actor_label, action, details) VALUES (%s, %s, %s, %s, %s);",
                    (school_id, user_id, label, action, details))
        cur.execute("RELEASE SAVEPOINT billing_audit_sp;")
    except Exception:
        try:
            cur.execute("ROLLBACK TO SAVEPOINT billing_audit_sp;")
            cur.execute("RELEASE SAVEPOINT billing_audit_sp;")
        except Exception:
            pass


@router.get("/superadmin/billing/school-categories", response_class=HTMLResponse)
def superadmin_school_categories_page(request: Request, saved: str = None):
    auth_error = require_superadmin_session(request)
    if auth_error:
        return auth_error
    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("""
                SELECT sc.id, sc.name, sc.status, sc.ownership, sc.ownership_confirmed_at,
                    (SELECT COUNT(*) FROM students st WHERE st.school_id = sc.id AND (st.status IS NULL OR st.status != 'GRADUATED')) AS learners,
                    (bt.school_id IS NOT NULL) AS has_terms
                FROM schools sc LEFT JOIN school_billing_terms bt ON bt.school_id = sc.id
                WHERE sc.status != 'deactivated'
                ORDER BY (sc.ownership IS NULL) DESC, sc.name ASC;
            """)
            schools = cur.fetchall()
    unset = sum(1 for s in schools if not s["ownership"])
    unconfirmed = sum(1 for s in schools if s["ownership"] and not s["ownership_confirmed_at"])
    rows = "".join(f"""
        <tr class="border-b border-slate-100 text-xs {'bg-amber-50' if not s['ownership'] else ''}">
            <td class="p-2 font-semibold text-slate-700">{esc(s['name'])}<span class="block text-[10px] text-slate-400">{s['learners']:,} learner(s)</span></td>
            <td class="p-2">
                <select name="own_{s['id']}" class="border rounded-lg p-1.5 bg-white text-xs">
                    <option value="" {'selected' if not s['ownership'] else ''}>— Not set —</option>
                    <option value="public" {'selected' if s['ownership'] == 'public' else ''}>Public</option>
                    <option value="private" {'selected' if s['ownership'] == 'private' else ''}>Private</option>
                </select>
            </td>
            <td class="p-2"><label class="text-[11px] text-slate-600 flex items-center gap-1"><input type="checkbox" name="conf_{s['id']}" {'checked' if s['ownership_confirmed_at'] else ''}> Confirmed</label>
                {"<span class='block text-[10px] text-amber-700'>declared at registration, not confirmed</span>" if s['ownership'] and not s['ownership_confirmed_at'] else ""}</td>
            <td class="p-2 text-xs"><a href="/superadmin/billing/school/{s['id']}" class="text-indigo-700 font-bold hover:underline">Terms →</a>{" <span class='text-[10px] bg-indigo-100 text-indigo-700 rounded-full px-2 py-0.5 ml-1'>agreed rate</span>" if s['has_terms'] and s['ownership'] == 'private' else ""}</td>
        </tr>""" for s in schools) or "<tr><td colspan='4' class='p-6 text-center text-slate-400 text-xs'>No schools yet.</td></tr>"
    body = f"""
        <a href="/superadmin/billing/settings" class="text-slate-500 hover:text-slate-700 text-xs font-bold inline-block">← Back to Billing Settings</a>
        <div class="bg-white p-6 rounded-2xl border shadow-xs space-y-4">
            <h2 class="text-lg font-black text-slate-800">🏷️ School Categories</h2>
            <p class="text-xs text-slate-500">Each school is billed at its category's per-learner rate. A school's category is declared at registration; only you can change it. Tick <b>Confirmed</b> once you have checked that the category is right.</p>
            {f"<div class='bg-emerald-50 border border-emerald-200 text-emerald-800 text-xs px-4 py-2 rounded-xl'>✅ Saved — {esc(saved)} school(s) updated.</div>" if saved else ""}
            {f"<div class='bg-amber-50 border border-amber-200 text-amber-800 text-xs px-4 py-2 rounded-xl'>⚠️ {unset} school(s) have no category yet. Per-learner billing can't be switched on until every school is classified.</div>" if unset else ""}
            {f"<div class='bg-slate-50 border border-slate-200 text-slate-600 text-xs px-4 py-2 rounded-xl'>{unconfirmed} school(s) declared a category at registration that you haven't confirmed yet.</div>" if unconfirmed else ""}
            <form method="post" action="/superadmin/billing/school-categories" onsubmit="var b=this.querySelector('button[type=submit]'); b.disabled=true; b.textContent='Saving…';">
                <div class="overflow-x-auto"><table class="w-full text-left">
                    <thead><tr class="text-[10px] uppercase tracking-wide text-slate-400 border-b"><th class="p-2">School</th><th class="p-2">Category</th><th class="p-2">Check</th><th class="p-2">Agreed rate</th></tr></thead>
                    <tbody>{rows}</tbody>
                </table></div>
                <button type="submit" class="mt-4 w-full bg-emerald-600 hover:bg-emerald-700 text-white py-2.5 rounded-xl text-sm font-bold transition">Save Categories</button>
            </form>
        </div>
    """
    return _page_shell("School Categories", body, wide=True)


@router.post("/superadmin/billing/school-categories")
async def superadmin_school_categories_save(request: Request):
    """All-or-nothing: one invalid value means nothing is saved."""
    auth_error = require_superadmin_session(request)
    if auth_error:
        return auth_error
    form = await request.form()
    wanted, confirm = {}, {}
    for key in form.keys():
        if key.startswith("own_") and key[4:].isdigit():
            wanted[int(key[4:])] = (form.get(key) or "").strip().lower()
        elif key.startswith("conf_") and key[5:].isdigit():
            confirm[int(key[5:])] = True
    for sid, val in wanted.items():
        if val not in ("", "public", "private"):
            raise HTTPException(status_code=400, detail="Unknown category. Nothing was saved.")

    settings = get_billing_settings()
    changed = 0
    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT id, name, ownership, ownership_confirmed_at FROM schools WHERE id = ANY(%s);", (list(wanted.keys()) or [0],))
            current = {r["id"]: r for r in cur.fetchall()}
            updates = []
            for sid, val in wanted.items():
                row = current.get(sid)
                if not row:
                    continue
                new_own = val or None
                want_conf = bool(confirm.get(sid)) and new_own is not None
                had_conf = row["ownership_confirmed_at"] is not None
                if new_own == row["ownership"] and want_conf == had_conf:
                    continue
                if settings["subscription_pricing_mode"] == "per_student" and new_own is None and row["ownership"] is not None:
                    raise HTTPException(status_code=400, detail=f"{row['name']}: a school can't be un-classified while per-learner billing is on. Nothing was saved.")
                updates.append((sid, row, new_own, want_conf))
            for sid, row, new_own, want_conf in updates:
                cur.execute("UPDATE schools SET ownership = %s, ownership_confirmed_at = " + ("NOW()" if want_conf else "NULL") + " WHERE id = %s;", (new_own, sid))
            changed = len(updates)
            conn.commit()
            for sid, row, new_own, want_conf in updates:
                _billing_audit(cur, request, sid, "billing_category_set",
                               f"Category {row['ownership'] or 'not set'} -> {new_own or 'not set'}{' (confirmed)' if want_conf else ' (not confirmed)'}")
            if updates:
                conn.commit()
    return RedirectResponse(url=f"/superadmin/billing/school-categories?saved={changed}", status_code=303)


@router.get("/superadmin/billing/school/{school_id}", response_class=HTMLResponse)
def superadmin_school_terms_page(school_id: int, request: Request, saved: str = None):
    """One school's category, what it is charged, and (private schools only)
    an agreed rate that replaces the private default."""
    auth_error = require_superadmin_session(request)
    if auth_error:
        return auth_error
    settings = get_billing_settings()
    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT id, name, ownership, ownership_confirmed_at FROM schools WHERE id = %s;", (school_id,))
            school = cur.fetchone()
            if not school:
                raise HTTPException(status_code=404, detail="School not found.")
            learners = count_billable_students(cur, school_id)
            pricing = get_school_pricing(cur, school_id)
            cur.execute("SELECT note, updated_at FROM school_billing_terms WHERE school_id = %s;", (school_id,))
            terms_row = cur.fetchone()

    preview_settings = dict(settings, subscription_pricing_mode="per_student")
    _label = {"public": "Public school rate", "private": "Private school default", "agreed": "Agreed rate", "unclassified": "Not classified"}
    plan_rows = ""
    for plan, name in (("termly", "Per Term"), ("yearly", "Per Year")):
        q = calculate_subscription_amount(preview_settings, learners, plan, pricing)
        ready = q["source"] != "unclassified" and q["amount"] > 0
        plan_rows += f"""
            <tr class="border-b text-xs">
                <td class="p-2 font-semibold">{name}</td>
                <td class="p-2 text-right">{'KES {:,.2f}'.format(q['rate']) if q['rate'] is not None else '—'}</td>
                <td class="p-2 text-right">{'KES {:,.0f}'.format(q['minimum']) if q['minimum'] is not None else '—'}</td>
                <td class="p-2">{_label[q['source']]}</td>
                <td class="p-2 text-right font-bold">{'KES {:,.0f}'.format(q['amount']) if ready else '—'}</td>
            </tr>"""
    custom = pricing["custom"] or {}
    def _v(key, fmt):
        v = custom.get(key)
        return "" if v is None else fmt % v
    is_private = school["ownership"] == "private"
    cat = {"public": "Public", "private": "Private"}.get(school["ownership"], "Not set")
    clear_html = ""
    if pricing["custom"]:
        clear_html = f"<form method='post' action='/superadmin/billing/school/{school_id}/terms/clear' onsubmit=\"return confirm('Remove the agreed rate? This school goes back to the private-school default.');\"><button type='submit' class='w-full bg-white border border-rose-200 text-rose-700 py-2 rounded-xl text-xs font-bold'>Remove agreed rate</button></form>"
    if is_private:
        terms_form = f"""
            <form method="post" action="/superadmin/billing/school/{school_id}/terms" class="space-y-3 border-t pt-4">
                <h3 class="text-sm font-black text-slate-800">🤝 Agreed rate for this school</h3>
                <p class="text-xs text-slate-500">Leave a box empty to use the private-school default for that figure. Only filled boxes replace the default.</p>
                <div class="grid grid-cols-2 gap-3">
                    <div><label class="text-xs font-bold text-slate-500">Per learner — Per Term (KES)</label>
                        <input type="number" step="0.01" min="0" name="custom_per_student_termly" value="{_v('custom_per_student_termly', '%.2f')}" placeholder="default {settings['private_per_student_termly']:.2f}" class="w-full p-2.5 border rounded-lg mt-1 bg-white"></div>
                    <div><label class="text-xs font-bold text-slate-500">Per learner — Per Year (KES)</label>
                        <input type="number" step="0.01" min="0" name="custom_per_student_yearly" value="{_v('custom_per_student_yearly', '%.2f')}" placeholder="default {settings['private_per_student_yearly']:.2f}" class="w-full p-2.5 border rounded-lg mt-1 bg-white"></div>
                    <div><label class="text-xs font-bold text-slate-500">Minimum fee — Per Term (KES)</label>
                        <input type="number" step="1" min="0" name="custom_minimum_termly" value="{_v('custom_minimum_termly', '%.0f')}" placeholder="default {settings['private_minimum_termly']:.0f}" class="w-full p-2.5 border rounded-lg mt-1 bg-white"></div>
                    <div><label class="text-xs font-bold text-slate-500">Minimum fee — Per Year (KES)</label>
                        <input type="number" step="1" min="0" name="custom_minimum_yearly" value="{_v('custom_minimum_yearly', '%.0f')}" placeholder="default {settings['private_minimum_yearly']:.0f}" class="w-full p-2.5 border rounded-lg mt-1 bg-white"></div>
                </div>
                <div><label class="text-xs font-bold text-slate-500">Note (who agreed it, when)</label>
                    <input type="text" name="note" maxlength="300" value="{esc((terms_row or {}).get('note') or '')}" placeholder="e.g. Agreed with the director, 12 Jan 2027" class="w-full p-2.5 border rounded-lg mt-1 bg-white"></div>
                <button type="submit" class="w-full bg-emerald-600 hover:bg-emerald-700 text-white py-2.5 rounded-xl text-sm font-bold transition">Save Agreed Rate</button>
            </form>
            {clear_html}
        """
    else:
        terms_form = f"""<p class="text-xs text-slate-500 border-t pt-4">Agreed rates can only be set for <b>private</b> schools. This school is {esc(cat.lower())}. Change its category on the <a href="/superadmin/billing/school-categories" class="text-indigo-700 font-bold">School Categories</a> page.</p>"""
    body = f"""
        <a href="/superadmin/billing/school-categories" class="text-slate-500 hover:text-slate-700 text-xs font-bold inline-block">← Back to School Categories</a>
        <div class="bg-white p-6 rounded-2xl border shadow-xs space-y-4">
            <div>
                <h2 class="text-lg font-black text-slate-800">{esc(school['name'])}</h2>
                <p class="text-xs text-slate-500">Category: <b>{cat}</b>{" · confirmed" if school['ownership_confirmed_at'] else (" · <span class='text-amber-700'>not confirmed</span>" if school['ownership'] else "")} · {learners:,} active learner(s)</p>
            </div>
            {"<div class='bg-emerald-50 border border-emerald-200 text-emerald-800 text-xs px-4 py-2 rounded-xl'>✅ Saved.</div>" if saved else ""}
            <div class="overflow-x-auto"><table class="w-full text-left">
                <thead><tr class="text-[10px] uppercase tracking-wide text-slate-400 border-b"><th class="p-2">Plan</th><th class="p-2 text-right">Per learner</th><th class="p-2 text-right">Minimum</th><th class="p-2">Basis</th><th class="p-2 text-right">Charge today</th></tr></thead>
                <tbody>{plan_rows}</tbody>
            </table></div>
            {"<p class='text-[11px] text-slate-400'>Shown as it would be charged under per-learner billing. " + ("Per-learner billing is on." if settings['subscription_pricing_mode'] == 'per_student' else "Per-learner billing is not switched on yet, so this school is still charged the flat rate.") + "</p>"}
            {terms_form}
        </div>
    """
    return _page_shell("School Billing Terms", body, wide=True)


@router.post("/superadmin/billing/school/{school_id}/terms")
def superadmin_school_terms_save(
    school_id: int, request: Request,
    custom_per_student_termly: str = Form(""), custom_per_student_yearly: str = Form(""),
    custom_minimum_termly: str = Form(""), custom_minimum_yearly: str = Form(""),
    note: str = Form(""),
):
    auth_error = require_superadmin_session(request)
    if auth_error:
        return auth_error

    def _opt(label, raw, must_be_positive):
        raw = (raw or "").strip()
        if raw == "":
            return None
        try:
            v = Decimal(raw)
        except Exception:
            raise HTTPException(status_code=400, detail=f"{label} must be a number.")
        if not v.is_finite() or v < 0 or (must_be_positive and v == 0):
            raise HTTPException(status_code=400, detail=f"{label} must be more than 0." if must_be_positive else f"{label} cannot be negative.")
        if v > 100000:
            raise HTTPException(status_code=400, detail=f"{label} looks far too large — check for a typo.")
        return v.quantize(Decimal("0.01"))

    vals = (
        _opt("Per-learner term rate", custom_per_student_termly, True),
        _opt("Per-learner year rate", custom_per_student_yearly, True),
        _opt("Per-term minimum fee", custom_minimum_termly, False),
        _opt("Per-year minimum fee", custom_minimum_yearly, False),
    )
    if all(v is None for v in vals):
        raise HTTPException(status_code=400, detail="Enter at least one agreed figure, or use 'Remove agreed rate'.")
    note = (note or "").strip()[:300]

    viewer = get_current_session_user(request)
    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT name, ownership FROM schools WHERE id = %s;", (school_id,))
            school = cur.fetchone()
            if not school:
                raise HTTPException(status_code=404, detail="School not found.")
            if school["ownership"] != "private":
                raise HTTPException(status_code=400, detail="Agreed rates can only be set for private schools.")
            cur.execute("""
                INSERT INTO school_billing_terms
                    (school_id, custom_per_student_termly, custom_per_student_yearly, custom_minimum_termly, custom_minimum_yearly, note, updated_by_user_id, updated_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, NOW())
                ON CONFLICT (school_id) DO UPDATE SET
                    custom_per_student_termly = EXCLUDED.custom_per_student_termly,
                    custom_per_student_yearly = EXCLUDED.custom_per_student_yearly,
                    custom_minimum_termly = EXCLUDED.custom_minimum_termly,
                    custom_minimum_yearly = EXCLUDED.custom_minimum_yearly,
                    note = EXCLUDED.note,
                    updated_by_user_id = EXCLUDED.updated_by_user_id,
                    updated_at = NOW();
            """, (school_id, *vals, note or None, viewer["id"] if viewer else None))
            conn.commit()
            shown = ", ".join(f"{lbl} {v}" for lbl, v in zip(("term rate", "year rate", "term min", "year min"), vals) if v is not None)
            _billing_audit(cur, request, school_id, "billing_terms_set", f"Agreed rate set: {shown}" + (f" — {note}" if note else ""))
            conn.commit()
    return RedirectResponse(url=f"/superadmin/billing/school/{school_id}?saved=1", status_code=303)


@router.post("/superadmin/billing/school/{school_id}/terms/clear")
def superadmin_school_terms_clear(school_id: int, request: Request):
    auth_error = require_superadmin_session(request)
    if auth_error:
        return auth_error
    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("DELETE FROM school_billing_terms WHERE school_id = %s;", (school_id,))
            removed = cur.rowcount
            conn.commit()
            if removed:
                _billing_audit(cur, request, school_id, "billing_terms_removed", "Agreed rate removed — back to the private-school default")
                conn.commit()
    return RedirectResponse(url=f"/superadmin/billing/school/{school_id}?saved=1", status_code=303)


def is_school_subscription_active(school_id: int) -> bool:
    """Call this from anywhere you need to gate a feature behind an
    active school subscription."""
    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT subscription_expires_at FROM schools WHERE id = %s;", (school_id,))
            row = cur.fetchone()
    return bool(row and row["subscription_expires_at"] and row["subscription_expires_at"] > datetime.datetime.now())


def subscription_status_label(school: dict) -> tuple:
    """Given a school row (must include subscription_expires_at and
    subscription_is_trial — both present on any 'SELECT * FROM schools'
    row), returns (label_text, color_class) for consistent display
    across the admin header badge, sidebar widget, and super admin
    table. A free trial and a real paid subscription both unlock the
    exact same features (is_school_subscription_active doesn't
    distinguish them at all) — this label exists purely so an admin
    understands *why* they currently have access, since a trial ending
    soon needs a different next action (pay) than an active paid period
    does (nothing)."""
    expires_at = school.get('subscription_expires_at')
    is_trial = school.get('subscription_is_trial')
    if expires_at and expires_at > datetime.datetime.now():
        if is_trial:
            return (f"🎓 Free Trial — ends {expires_at.strftime('%d %b %Y')}", "bg-gradient-to-r from-amber-500 to-amber-600")
        return (f"✅ Active until {expires_at.strftime('%d %b %Y')}", "bg-gradient-to-r from-emerald-500 to-emerald-600")
    return ("⚠️ No active subscription", "bg-gradient-to-r from-rose-500 to-rose-600")


def render_admin_print_toolbar_and_content(school_id: int, document_content_html: str, doc_label: str, button_color: str = "#4f46e5", max_height_px: int = 480):
    """Every printable admin-portal document (rosters, merit lists, top
    10 lists, grade distribution, subject analysis, class statements,
    receipts, bulk report card batches) routes its toolbar + content
    through this one function, so the "requires a subscription to
    print" behavior only has to be changed in one place rather than
    across nine separate route bodies.

    Returns (toolbar_button_html, content_html, extra_style_html):
      - toolbar_button_html: goes inside the existing .no-print div —
        the real print button when subscribed, a "Subscribe to Print"
        link instead when not.
      - content_html: the actual document body — unchanged when
        subscribed; when not, wrapped in a height-limited, overflow-
        hidden container (default max_height_px=480, adjustable per
        call — a dense multi-page batch like report cards can pass a
        taller value so the preview shows a meaningful chunk rather
        than a sliver of the first page) with a "Subscribe to unlock"
        card underneath. This wrapping never parses or splits the
        original HTML, so it's safe regardless of the document's
        internal structure.
      - extra_style_html: goes in <head> — empty when subscribed; when
        not, a print-stylesheet rule that blanks the entire physical
        printout except a lock message, so bypassing the disabled
        button with Ctrl+P still doesn't produce the real document on
        paper or as a browser-native PDF.

    Honest limitation: this is a strong deterrent for the ordinary
    "click print" / "Ctrl+P" path, not a cryptographic guarantee —
    someone determined enough with browser dev tools could still strip
    this out of the page's own HTML/CSS. There's no real PDF file or
    server-side PDF library involved anywhere in this codebase; every
    one of these pages has always been a browser-rendered HTML page
    that "Save as PDF" captures via the browser's own print dialog."""
    if is_school_subscription_active(school_id):
        toolbar_button = f'<button onclick="window.print()" style="background:{button_color};color:white;border:none;padding:10px 18px;border-radius:8px;font-weight:bold;cursor:pointer;">🖨 Print / Save as PDF</button><p style="font-size:10px;color:#94a3b8;margin:6px 0 0;">Tip: in the print dialog, choose "Save as PDF" as the destination to download a file instead of printing on paper.</p>'
        return toolbar_button, document_content_html, ""

    toolbar_button = f'<a href="/billing/subscription/{school_id}" style="background:#f59e0b;color:white;padding:10px 18px;border-radius:8px;font-weight:bold;text-decoration:none;display:inline-block;">🔒 Subscribe to Print</a><p style="font-size:10px;color:#94a3b8;margin:6px 0 0;">This school\'s Elimu Hub subscription is inactive, so printing/saving and part of this document are locked.</p>'

    extra_style_html = """
    <style>
        @media print {
            body * { visibility: hidden !important; }
            .eh-print-lock, .eh-print-lock * { visibility: visible !important; }
            .eh-print-lock {
                position: fixed !important; top: 0; left: 0; width: 100%; height: 100%;
                display: flex !important; align-items: center; justify-content: center;
                background: white !important; z-index: 999999;
            }
        }
        .eh-print-lock { display: none; }
    </style>
    """

    print_lock_div = f"""
    <div class="eh-print-lock">
        <div style="text-align:center; font-family: sans-serif; padding: 40px;">
            <p style="font-size:26px; font-weight:900; margin:0 0 12px;">🔒 Subscription Required</p>
            <p style="font-size:14px; color:#475569; margin:0;">This school does not have an active Elimu Hub subscription.<br>Visit /billing/subscription/{school_id} to unlock printing.</p>
        </div>
    </div>
    """

    content_html = f"""
    <div style="position:relative; max-height:{max_height_px}px; overflow:hidden;">
        {document_content_html}
        <div style="position:absolute; bottom:0; left:0; right:0; height:240px; background:linear-gradient(to bottom, rgba(255,255,255,0), white 65%); pointer-events:none;"></div>
    </div>
    <div style="text-align:center; margin-top:16px; padding:22px; background:#fffbeb; border:2px dashed #f59e0b; border-radius:16px;">
        <p style="font-weight:900; font-size:16px; margin:0 0 8px; color:#92400e;">🔒 Subscribe to unlock the rest of this {esc(doc_label)}</p>
        <p style="font-size:12px; color:#94a3b8; margin:0 0 14px;">Your school doesn't currently have an active Elimu Hub subscription, so part of this document is hidden and printing/saving is disabled.</p>
        <a href="/billing/subscription/{school_id}" style="background:#f59e0b;color:white;padding:10px 22px;border-radius:10px;font-weight:900;text-decoration:none;display:inline-block;">Subscribe Now</a>
    </div>
    {print_lock_div}
    """

    return toolbar_button, content_html, extra_style_html


def has_scheme_print_unlock(copy_id: int, user_id: int, year: int) -> bool:
    """Call this before letting a teacher print/download a scheme copy.
    Scoped to the scheme's own year — paying for Grade 4 Term 2 Maths this
    year never carries over to a future year's re-upload of that same
    subject/grade, since that re-upload is a new scheme_copies row with
    its own id and year."""
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM scheme_print_unlocks WHERE copy_id = %s AND user_id = %s AND year = %s;", (copy_id, user_id, year))
            return cur.fetchone() is not None
