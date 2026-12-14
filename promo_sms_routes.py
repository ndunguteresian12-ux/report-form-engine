"""
Super Admin promotional SMS — message the staff of your schools directly.

This is YOUR channel to school staff (admins and teachers) for promotions and
announcements. It is separate from the schools' own bulk SMS (which is paid
from each school's SMS wallet): nothing here is ever charged to a school; it
is paid from your own SMS provider account.

Built to be hard to misuse:
  * Only a super admin can reach any of it.
  * It obeys the same master switch as every other SMS in the app
    (SMS_SENDING_ENABLED). While that is off you can write and preview
    campaigns but nothing is sent, and nothing is ever reported as "sent"
    unless a real send succeeded.
  * You always see exactly who will get it (a preview of the real audience)
    before anything goes out, and the audience is re-checked at send time.
  * Every message is branded ("Elimu Hub: ...") and ends with an opt-out
    line. Numbers on the opt-out list never receive a promotion.
  * Each person receives a given message once: duplicate numbers (the same
    teacher on two schools) and invalid numbers are skipped.
  * A double-click or a refresh can't send a campaign twice (one-time token).
  * Every campaign is logged with per-recipient results; a running campaign
    can be cancelled, and one that was interrupted can be resumed without
    re-sending to anyone who already got it.
"""

import os
import re
import json
import time
import uuid
import logging
import urllib.parse

from fastapi import APIRouter, Request, HTTPException, BackgroundTasks
from fastapi.responses import HTMLResponse, RedirectResponse
from psycopg2.extras import RealDictCursor

from shared import (
    esc, get_db_connection, send_sms, is_sms_configured, sms_parts, to_gsm7, _kenyan_phone_to_254,
    require_superadmin_session, get_sms_diagnostics, get_sms_provider_balance, get_current_session_user,
)

router = APIRouter()
logger = logging.getLogger(__name__)

# Same master switch the rest of the app's SMS uses (notifications_routes.py).
SMS_SENDING_ENABLED = (os.getenv("SMS_SENDING_ENABLED") or "").strip().lower() in ("1", "true", "yes", "on")

BRAND = (os.getenv("PROMO_SMS_BRAND") or "Elimu Hub").strip()
MAX_PARTS = 4                      # longest message allowed, in SMS parts
MAX_MESSAGE_CHARS = 480            # what the super admin types (before the brand + opt-out line)
MAX_RECIPIENTS = int(os.getenv("PROMO_SMS_MAX_RECIPIENTS") or "3000")
SEND_DELAY_SECONDS = float(os.getenv("PROMO_SMS_DELAY_SECONDS") or "0.05")
STUCK_AFTER_MINUTES = 20           # a 'sending' campaign with no progress this long is marked interrupted
ALLOWED_PLACEHOLDERS = ("{first_name}", "{school}")
ROLE_GROUPS = {"admins": ("admin", "admin_pro"), "staff": ("staff",)}


def sms_is_live() -> bool:
    """Real sending is allowed AND the provider is fully configured."""
    return bool(SMS_SENDING_ENABLED and is_sms_configured())


# ---------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------
def bootstrap_promo_sms_schema():
    """Three new tables (all additive; nothing existing is touched)."""
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS promo_sms_campaigns (
                    id SERIAL PRIMARY KEY,
                    token VARCHAR(64) UNIQUE NOT NULL,
                    created_by_user_id INTEGER,
                    message TEXT NOT NULL,
                    filters TEXT,
                    recipient_count INTEGER NOT NULL DEFAULT 0,
                    sent_count INTEGER NOT NULL DEFAULT 0,
                    failed_count INTEGER NOT NULL DEFAULT 0,
                    skipped_summary TEXT,
                    status VARCHAR(20) NOT NULL DEFAULT 'sending',
                    created_at TIMESTAMP NOT NULL DEFAULT NOW(),
                    last_progress_at TIMESTAMP NOT NULL DEFAULT NOW(),
                    finished_at TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS promo_sms_recipients (
                    id SERIAL PRIMARY KEY,
                    campaign_id INTEGER NOT NULL REFERENCES promo_sms_campaigns(id) ON DELETE CASCADE,
                    user_id INTEGER,
                    school_id INTEGER,
                    school_name VARCHAR(255),
                    first_name VARCHAR(100),
                    phone VARCHAR(20) NOT NULL,
                    status VARCHAR(12) NOT NULL DEFAULT 'pending',
                    sent_at TIMESTAMP
                );
                CREATE INDEX IF NOT EXISTS idx_promo_recipients_campaign ON promo_sms_recipients (campaign_id, status);
                CREATE TABLE IF NOT EXISTS sms_opt_outs (
                    phone VARCHAR(20) PRIMARY KEY,
                    reason VARCHAR(200),
                    created_at TIMESTAMP NOT NULL DEFAULT NOW(),
                    created_by_user_id INTEGER
                );
            """)
            conn.commit()


# ---------------------------------------------------------------------
# Message building
# ---------------------------------------------------------------------
def optout_text() -> str:
    custom = (os.getenv("PROMO_SMS_OPTOUT_TEXT") or "").strip()
    if custom:
        return custom
    phone = (os.getenv("SUPPORT_PHONE") or "").strip()
    return f"To stop promos call {phone}" if phone else "To stop promos contact Elimu Hub support"


def first_name_of(full_name) -> str:
    parts = (full_name or "").strip().split()
    return parts[0].capitalize() if parts else "there"


def render_message(template: str, first_name: str, school_name: str) -> str:
    """The exact text one person receives: brand + their message (with
    {first_name} / {school} filled in) + the opt-out line, converted to the
    GSM7 characters every provider accepts."""
    body = (template or "").strip()
    body = body.replace("{first_name}", first_name or "there").replace("{school}", school_name or "your school")
    return to_gsm7(f"{BRAND}: {body}\n{optout_text()}")


def validate_template(template: str) -> str:
    """Returns the cleaned template or raises HTTPException(400)."""
    text = (template or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="Write a message first.")
    if len(text) > MAX_MESSAGE_CHARS:
        raise HTTPException(status_code=400, detail=f"That message is {len(text)} characters — the limit is {MAX_MESSAGE_CHARS}.")
    unknown = [p for p in re.findall(r"\{[^{}]*\}", text) if p not in ALLOWED_PLACEHOLDERS]
    if unknown:
        raise HTTPException(status_code=400, detail="Unknown placeholder " + ", ".join(sorted(set(unknown))) + ". You can use {first_name} and {school}.")
    return text


# ---------------------------------------------------------------------
# Audience
# ---------------------------------------------------------------------
def parse_filters(form) -> dict:
    scope = "selected" if (form.get("scope") or "") == "selected" else "all"
    ids = []
    for raw in form.getlist("school_ids"):
        if str(raw).isdigit():
            ids.append(int(raw))
    category = (form.get("category") or "all").strip().lower()
    if category not in ("all", "public", "private", "unclassified"):
        category = "all"
    groups = [g for g in form.getlist("groups") if g in ROLE_GROUPS]
    return {"scope": scope, "school_ids": sorted(set(ids)), "category": category,
            "include_pending": (form.get("include_pending") or "") == "1", "groups": groups}


def validate_filters(f: dict):
    if not f["groups"]:
        raise HTTPException(status_code=400, detail="Choose who to message: school admins, teachers, or both.")
    if f["scope"] == "selected" and not f["school_ids"]:
        raise HTTPException(status_code=400, detail="You chose 'only schools I pick' but didn't tick any school.")


def resolve_audience(cur, f: dict) -> dict:
    """Who would receive a message right now. Deduplicated by phone number;
    invalid numbers and opted-out numbers are counted and skipped."""
    roles = []
    for g in f["groups"]:
        roles.extend(ROLE_GROUPS[g])
    statuses = ["active"] + (["pending"] if f["include_pending"] else [])
    sql = """SELECT u.id AS user_id, u.full_name, u.phone_number, u.role, s.id AS school_id, s.name AS school_name
             FROM users u JOIN schools s ON s.id = u.school_id
             WHERE u.role = ANY(%s) AND s.status = ANY(%s)"""
    params = [roles, statuses]
    if f["scope"] == "selected":
        sql += " AND s.id = ANY(%s)"
        params.append(f["school_ids"])
    if f["category"] in ("public", "private"):
        sql += " AND s.ownership = %s"
        params.append(f["category"])
    elif f["category"] == "unclassified":
        sql += " AND s.ownership IS NULL"
    sql += " ORDER BY s.name ASC, u.role ASC, u.full_name ASC;"
    cur.execute(sql, tuple(params))
    rows = cur.fetchall()
    cur.execute("SELECT phone FROM sms_opt_outs;")
    opted_out = {r["phone"] if isinstance(r, dict) else r[0] for r in cur.fetchall()}

    recipients, seen = [], set()
    skipped = {"no_phone": 0, "invalid_phone": 0, "opted_out": 0, "duplicate": 0}
    by_school = {}
    for r in rows:
        raw = (r["phone_number"] or "").strip()
        if not raw:
            skipped["no_phone"] += 1
            continue
        phone = _kenyan_phone_to_254(raw)
        if not phone:
            skipped["invalid_phone"] += 1
            continue
        if phone in opted_out:
            skipped["opted_out"] += 1
            continue
        if phone in seen:
            skipped["duplicate"] += 1
            continue
        seen.add(phone)
        recipients.append({"user_id": r["user_id"], "phone": phone, "first_name": first_name_of(r["full_name"]),
                           "school_id": r["school_id"], "school_name": r["school_name"]})
        name, n = by_school.get(r["school_id"], (r["school_name"], 0))
        by_school[r["school_id"]] = (name, n + 1)
    return {"matched": len(rows), "recipients": recipients, "skipped": skipped, "by_school": by_school}


def measure(template: str, recipients: list) -> dict:
    """Exact SMS parts for the real rendered text of every recipient."""
    total, longest = 0, 0
    for r in recipients:
        p = sms_parts(render_message(template, r["first_name"], r["school_name"]))
        total += p
        longest = max(longest, p)
    return {"total_parts": total, "max_parts": longest}


# ---------------------------------------------------------------------
# Page shell
# ---------------------------------------------------------------------
def _shell(title: str, body: str, refresh: int = 0) -> str:
    meta = f'<meta http-equiv="refresh" content="{refresh}">' if refresh else ""
    return f"""<!DOCTYPE html>
<html>
<head><meta name="viewport" content="width=device-width, initial-scale=1.0">{meta}<title>Elimu Hub | {esc(title)}</title>
<script src="https://cdn.jsdelivr.net/npm/@tailwindcss/browser@4"></script></head>
<body class="bg-slate-100 min-h-screen p-4 sm:p-8">
    <div class="max-w-3xl mx-auto space-y-4">{body}</div>
</body>
</html>"""


def _status_banner() -> str:
    if not SMS_SENDING_ENABLED:
        return ("<div class='bg-amber-50 border border-amber-200 text-amber-800 text-xs px-4 py-3 rounded-xl'>"
                "⚠️ SMS sending is switched <b>OFF</b> on this server (<code>SMS_SENDING_ENABLED</code>). You can write and preview campaigns, "
                "but nothing will be sent until it is turned on.</div>")
    if not is_sms_configured():
        d = get_sms_diagnostics()
        return ("<div class='bg-amber-50 border border-amber-200 text-amber-800 text-xs px-4 py-3 rounded-xl'>"
                f"⚠️ SMS provider isn't fully set up (missing: {esc(', '.join(d.get('missing') or ['provider settings']))}). Nothing can be sent. "
                "<a href='/superadmin/sms-test' class='font-bold underline'>Check the SMS test page</a>.</div>")
    balance, why = get_sms_provider_balance()
    bal = (f"Provider balance: <b>{esc(str(balance))}</b>" if balance is not None else f"Provider balance unavailable ({esc(str(why))})")
    return f"<div class='bg-emerald-50 border border-emerald-200 text-emerald-800 text-xs px-4 py-3 rounded-xl'>✅ SMS sending is on. {bal}</div>"


# ---------------------------------------------------------------------
# Compose
# ---------------------------------------------------------------------
@router.get("/superadmin/promo-sms", response_class=HTMLResponse)
def promo_compose_page(request: Request, test: str = None, error: str = None):
    auth_error = require_superadmin_session(request)
    if auth_error:
        return auth_error
    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("""SELECT id, name, status, ownership FROM schools WHERE status IN ('active', 'pending') ORDER BY name ASC;""")
            schools = cur.fetchall()
            cur.execute("""SELECT id, message, recipient_count, sent_count, failed_count, status, created_at
                           FROM promo_sms_campaigns ORDER BY id DESC LIMIT 8;""")
            recent = cur.fetchall()
            cur.execute("SELECT COUNT(*) AS n FROM sms_opt_outs;")
            opt_count = cur.fetchone()["n"]

    cat_label = {'public': 'Public', 'private': 'Private'}
    school_boxes = "".join(
        f"""<label class="school-row flex items-center gap-2 text-xs py-1" data-name="{esc(s['name'].lower())}">
              <input type="checkbox" name="school_ids" value="{s['id']}"> <span class="flex-1">{esc(s['name'])}</span>
              <span class="text-[10px] text-slate-400">{cat_label.get(s['ownership'], '—')}{' · pending' if s['status'] == 'pending' else ''}</span></label>"""
        for s in schools)
    recent_rows = "".join(
        f"""<tr class="border-b text-xs"><td class="p-2"><a class="text-indigo-700 font-bold" href="/superadmin/promo-sms/campaign/{c['id']}">#{c['id']}</a></td>
            <td class="p-2 text-slate-500 whitespace-nowrap">{c['created_at']:%d %b %Y %H:%M}</td>
            <td class="p-2">{esc((c['message'] or '')[:60])}{'…' if len(c['message'] or '') > 60 else ''}</td>
            <td class="p-2 text-right">{c['sent_count']}/{c['recipient_count']}{f" <span class='text-rose-600'>({c['failed_count']} failed)</span>" if c['failed_count'] else ''}</td>
            <td class="p-2">{esc(c['status'])}</td></tr>""" for c in recent) or "<tr><td colspan='5' class='p-4 text-center text-xs text-slate-400'>No campaigns yet.</td></tr>"
    flash = ""
    if test == "ok":
        flash = "<div class='bg-emerald-50 border border-emerald-200 text-emerald-800 text-xs px-4 py-2 rounded-xl'>✅ Test message sent. Check that phone.</div>"
    elif test == "fail":
        flash = "<div class='bg-rose-50 border border-rose-200 text-rose-800 text-xs px-4 py-2 rounded-xl'>❌ The test message could not be sent. See the <a href='/superadmin/sms-test' class='font-bold underline'>SMS test page</a> for the provider's error.</div>"
    if error:
        flash += f"<div class='bg-rose-50 border border-rose-200 text-rose-800 text-xs px-4 py-2 rounded-xl'>{esc(error)}</div>"
    overhead = len(f"{BRAND}: \n{optout_text()}")

    body = f"""
        <div class="flex items-center justify-between">
            <h1 class="text-lg font-black text-slate-800">📣 Promotional SMS to School Staff</h1>
            <a href="/superadmin/dashboard" class="text-xs font-bold text-slate-500 hover:text-slate-800">← Super Admin Portal</a>
        </div>
        {_status_banner()}
        {flash}
        <form method="post" action="/superadmin/promo-sms/preview" class="bg-white p-5 rounded-2xl border shadow-xs space-y-4">
            <div>
                <label class="text-xs font-bold text-slate-600">Message</label>
                <textarea name="message" id="msg" rows="5" maxlength="{MAX_MESSAGE_CHARS}" required class="w-full border rounded-lg p-3 mt-1 text-sm" placeholder="Hi {{first_name}}, {{school}} can now ..."></textarea>
                <div class="flex flex-wrap items-center justify-between gap-2 mt-1">
                    <span class="text-[11px] text-slate-500">Starts with “{esc(BRAND)}:” and ends with an opt-out line automatically. Use <code>{{first_name}}</code> and <code>{{school}}</code>.</span>
                    <span id="counter" class="text-[11px] font-bold text-slate-600"></span>
                </div>
            </div>
            <div class="grid sm:grid-cols-2 gap-4">
                <div>
                    <p class="text-xs font-bold text-slate-600 mb-1">Send to</p>
                    <label class="text-xs flex items-center gap-2"><input type="checkbox" name="groups" value="admins" checked> School admins</label>
                    <label class="text-xs flex items-center gap-2"><input type="checkbox" name="groups" value="staff" checked> Teachers / staff</label>
                </div>
                <div>
                    <label class="text-xs font-bold text-slate-600">School category</label>
                    <select name="category" class="w-full border rounded-lg p-2 mt-1 text-xs bg-white">
                        <option value="all">All schools</option><option value="public">Public schools only</option>
                        <option value="private">Private schools only</option><option value="unclassified">Not classified yet</option>
                    </select>
                    <label class="text-xs flex items-center gap-2 mt-2"><input type="checkbox" name="include_pending" value="1"> Include schools still pending approval</label>
                </div>
            </div>
            <div>
                <p class="text-xs font-bold text-slate-600 mb-1">Which schools?</p>
                <label class="text-xs flex items-center gap-2"><input type="radio" name="scope" value="all" checked> Every school that matches the filters above</label>
                <label class="text-xs flex items-center gap-2"><input type="radio" name="scope" value="selected" id="scopeSelected"> Only the schools I tick below</label>
                <div class="mt-2 border rounded-lg p-2">
                    <div class="flex gap-2 mb-2">
                        <input type="text" id="schoolSearch" placeholder="Search schools…" class="flex-1 border rounded-lg px-2 py-1 text-xs">
                        <button type="button" id="tickShown" class="text-[11px] font-bold border rounded-lg px-2">Tick shown</button>
                        <button type="button" id="clearTicks" class="text-[11px] font-bold border rounded-lg px-2">Clear</button>
                    </div>
                    <div class="max-h-48 overflow-y-auto">{school_boxes or "<p class='text-xs text-slate-400 p-2'>No schools.</p>"}</div>
                </div>
            </div>
            <div class="border-t pt-4 grid sm:grid-cols-2 gap-3 items-end">
                <div>
                    <label class="text-xs font-bold text-slate-600">Send a test to one number first</label>
                    <input type="text" name="test_phone" placeholder="07xx xxx xxx" class="w-full border rounded-lg p-2 mt-1 text-xs">
                </div>
                <button type="submit" formaction="/superadmin/promo-sms/test" class="bg-white border border-slate-300 text-slate-700 text-xs font-bold py-2.5 rounded-xl">Send test message</button>
            </div>
            <button type="submit" class="w-full bg-indigo-700 hover:bg-indigo-800 text-white py-3 rounded-xl text-sm font-bold">Preview who will receive it →</button>
        </form>
        <div class="bg-white p-5 rounded-2xl border shadow-xs">
            <div class="flex items-center justify-between mb-2">
                <h2 class="text-sm font-black text-slate-800">Recent campaigns</h2>
                <a href="/superadmin/promo-sms/opt-outs" class="text-xs font-bold text-indigo-700">🚫 Opt-out list ({opt_count})</a>
            </div>
            <div class="overflow-x-auto"><table class="w-full text-left"><thead><tr class="text-[10px] uppercase text-slate-400 border-b"><th class="p-2">#</th><th class="p-2">When</th><th class="p-2">Message</th><th class="p-2 text-right">Delivered</th><th class="p-2">Status</th></tr></thead><tbody>{recent_rows}</tbody></table></div>
        </div>
        <script>
        (function() {{
            var msg = document.getElementById('msg'), counter = document.getElementById('counter'), overhead = {overhead};
            function count() {{
                var n = msg.value.length + overhead;
                var parts = n <= 160 ? 1 : Math.ceil(n / 153);
                counter.textContent = msg.value.length + ' characters · about ' + parts + ' SMS part(s) each';
            }}
            msg.addEventListener('input', count); count();
            var rows = Array.prototype.slice.call(document.querySelectorAll('.school-row'));
            document.getElementById('schoolSearch').addEventListener('input', function() {{
                var q = this.value.toLowerCase();
                rows.forEach(function(r) {{ r.style.display = r.getAttribute('data-name').indexOf(q) > -1 ? '' : 'none'; }});
            }});
            document.getElementById('tickShown').addEventListener('click', function() {{
                rows.forEach(function(r) {{ if (r.style.display !== 'none') r.querySelector('input').checked = true; }});
                document.getElementById('scopeSelected').checked = true;
            }});
            document.getElementById('clearTicks').addEventListener('click', function() {{
                rows.forEach(function(r) {{ r.querySelector('input').checked = false; }});
            }});
        }})();
        </script>
    """
    return _shell("Promotional SMS", body)


# ---------------------------------------------------------------------
# Test send (one number, no campaign created)
# ---------------------------------------------------------------------
@router.post("/superadmin/promo-sms/test")
async def promo_test_send(request: Request):
    auth_error = require_superadmin_session(request)
    if auth_error:
        return auth_error
    form = await request.form()
    try:
        template = validate_template(form.get("message"))
    except HTTPException as e:
        return RedirectResponse(url="/superadmin/promo-sms?error=" + urllib.parse.quote(e.detail), status_code=303)
    phone = _kenyan_phone_to_254(form.get("test_phone") or "")
    if not phone:
        return RedirectResponse(url="/superadmin/promo-sms?error=" + urllib.parse.quote("Enter a valid Kenyan mobile number for the test."), status_code=303)
    if not sms_is_live():
        return RedirectResponse(url="/superadmin/promo-sms?error=" + urllib.parse.quote("SMS sending isn't live on this server, so no test was sent."), status_code=303)
    try:
        ok = bool(send_sms(phone, render_message(template, "Test", "Your School")))
    except Exception as e:
        logger.error(f"promo test send raised: {type(e).__name__}: {e}")
        ok = False
    return RedirectResponse(url="/superadmin/promo-sms?test=" + ("ok" if ok else "fail"), status_code=303)


# ---------------------------------------------------------------------
# Preview
# ---------------------------------------------------------------------
def _hidden(name, value):
    return f'<input type="hidden" name="{esc(name)}" value="{esc(str(value))}">'


@router.post("/superadmin/promo-sms/preview", response_class=HTMLResponse)
async def promo_preview(request: Request):
    auth_error = require_superadmin_session(request)
    if auth_error:
        return auth_error
    form = await request.form()
    try:
        template = validate_template(form.get("message"))
        filters = parse_filters(form)
        validate_filters(filters)
    except HTTPException as e:
        return RedirectResponse(url="/superadmin/promo-sms?error=" + urllib.parse.quote(e.detail), status_code=303)

    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            audience = resolve_audience(cur, filters)
    recipients = audience["recipients"]
    m = measure(template, recipients)
    sk = audience["skipped"]

    problems = []
    if not recipients:
        problems.append("Nobody matches these choices, so there is nothing to send.")
    if len(recipients) > MAX_RECIPIENTS:
        problems.append(f"{len(recipients):,} recipients is over the safety limit of {MAX_RECIPIENTS:,} per campaign. Narrow the audience.")
    if m["max_parts"] > MAX_PARTS:
        problems.append(f"The longest message would be {m['max_parts']} SMS parts; the limit is {MAX_PARTS}. Shorten it.")
    if not sms_is_live():
        problems.append("SMS sending isn't live on this server, so this campaign can't be sent yet.")

    sample = ""
    if recipients:
        r0 = recipients[0]
        sample = render_message(template, r0["first_name"], r0["school_name"])
    school_rows = "".join(f"<tr class='border-b text-xs'><td class='p-2'>{esc(name)}</td><td class='p-2 text-right'>{n}</td></tr>"
                          for name, n in sorted(audience["by_school"].values(), key=lambda x: (-x[1], x[0]))[:25])
    more = len(audience["by_school"]) - 25
    skipped_bits = ", ".join(f"{sk[k]} {label}" for k, label in (("opted_out", "opted out"), ("duplicate", "duplicate number(s)"), ("invalid_phone", "invalid number(s)"), ("no_phone", "no number")) if sk[k])

    token = uuid.uuid4().hex
    hidden = _hidden("message", template) + _hidden("scope", filters["scope"]) + _hidden("category", filters["category"]) \
        + _hidden("include_pending", "1" if filters["include_pending"] else "0") + _hidden("token", token) + _hidden("expected", len(recipients)) \
        + "".join(_hidden("groups", g) for g in filters["groups"]) + "".join(_hidden("school_ids", i) for i in filters["school_ids"])
    if problems:
        send_block = "".join(f"<div class='bg-rose-50 border border-rose-200 text-rose-800 text-xs px-4 py-2 rounded-xl'>⚠ {esc(p)}</div>" for p in problems)
    else:
        send_block = f"""
        <form method="post" action="/superadmin/promo-sms/send" class="space-y-3" onsubmit="var b=this.querySelector('button[type=submit]'); b.disabled=true; b.textContent='Starting…';">
            {hidden}
            <label class="text-xs flex items-start gap-2"><input type="checkbox" name="confirm" value="yes" required class="mt-0.5"> I've checked the preview and want to send this to <b>{len(recipients):,}</b> people.</label>
            <button type="submit" class="w-full bg-emerald-700 hover:bg-emerald-800 text-white py-3 rounded-xl text-sm font-bold">Send to {len(recipients):,} people</button>
        </form>"""
    body = f"""
        <a href="/superadmin/promo-sms" class="text-xs font-bold text-slate-500 hover:text-slate-800">← Edit message</a>
        <div class="bg-white p-5 rounded-2xl border shadow-xs space-y-4">
            <h1 class="text-lg font-black text-slate-800">Preview</h1>
            <div class="grid grid-cols-3 gap-3 text-center">
                <div class="bg-indigo-50 rounded-xl p-3"><div class="text-[10px] font-bold text-indigo-700 uppercase">Will receive</div><div class="text-xl font-black">{len(recipients):,}</div></div>
                <div class="bg-slate-50 rounded-xl p-3"><div class="text-[10px] font-bold text-slate-500 uppercase">Schools</div><div class="text-xl font-black">{len(audience['by_school']):,}</div></div>
                <div class="bg-slate-50 rounded-xl p-3"><div class="text-[10px] font-bold text-slate-500 uppercase">SMS parts in total</div><div class="text-xl font-black">{m['total_parts']:,}</div></div>
            </div>
            {f"<p class='text-xs text-slate-500'>Skipped: {esc(skipped_bits)}.</p>" if skipped_bits else ""}
            <div><p class="text-xs font-bold text-slate-600 mb-1">What the first person will receive</p>
                <pre class="bg-slate-50 border rounded-lg p-3 text-xs whitespace-pre-wrap">{esc(sample) or '—'}</pre>
                <p class="text-[11px] text-slate-400 mt-1">{sms_parts(sample) if sample else 0} SMS part(s) for this one. It is paid from your SMS provider account — never charged to a school.</p></div>
            <div class="overflow-x-auto max-h-56 overflow-y-auto"><table class="w-full text-left"><thead><tr class="text-[10px] uppercase text-slate-400 border-b"><th class="p-2">School</th><th class="p-2 text-right">Recipients</th></tr></thead><tbody>{school_rows}</tbody></table>
                {f"<p class='text-[11px] text-slate-400 p-2'>…and {more} more school(s).</p>" if more > 0 else ""}</div>
            {send_block}
        </div>
    """
    return HTMLResponse(_shell("Preview", body))


# ---------------------------------------------------------------------
# Send (creates the campaign, then sends in the background)
# ---------------------------------------------------------------------
def _db(sql, params=None):
    """One short statement on its own connection (used by the background task)."""
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params or ())
            conn.commit()


def _run_campaign(campaign_id: int):
    """Background task: sends one message at a time to every still-pending
    recipient, saving progress after each. Safe to run again on the same
    campaign (it only ever touches recipients still marked 'pending')."""
    try:
        with get_db_connection() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("SELECT message, status FROM promo_sms_campaigns WHERE id = %s;", (campaign_id,))
                camp = cur.fetchone()
        if not camp or camp["status"] != "sending":
            return
        template = camp["message"]
        while True:
            with get_db_connection() as conn:
                with conn.cursor(cursor_factory=RealDictCursor) as cur:
                    cur.execute("SELECT status FROM promo_sms_campaigns WHERE id = %s;", (campaign_id,))
                    status = cur.fetchone()["status"]
                    if status != "sending":
                        return      # cancelled (or interrupted) — stop at once
                    cur.execute("""SELECT id, phone, first_name, school_name FROM promo_sms_recipients
                                   WHERE campaign_id = %s AND status = 'pending' ORDER BY id LIMIT 25;""", (campaign_id,))
                    batch = cur.fetchall()
            if not batch:
                break
            for r in batch:
                with get_db_connection() as conn:
                    with conn.cursor(cursor_factory=RealDictCursor) as cur:
                        cur.execute("SELECT status FROM promo_sms_campaigns WHERE id = %s;", (campaign_id,))
                        if cur.fetchone()["status"] != "sending":
                            return
                try:
                    ok = bool(send_sms(r["phone"], render_message(template, r["first_name"], r["school_name"])))
                except Exception as e:
                    logger.error(f"promo send raised: {type(e).__name__}: {e}")
                    ok = False
                _db("UPDATE promo_sms_recipients SET status = %s, sent_at = NOW() WHERE id = %s;", ("sent" if ok else "failed", r["id"]))
                _db("UPDATE promo_sms_campaigns SET " + ("sent_count = sent_count + 1" if ok else "failed_count = failed_count + 1") + ", last_progress_at = NOW() WHERE id = %s;", (campaign_id,))
                if SEND_DELAY_SECONDS:
                    time.sleep(SEND_DELAY_SECONDS)
        _db("UPDATE promo_sms_campaigns SET status = 'completed', finished_at = NOW() WHERE id = %s AND status = 'sending';", (campaign_id,))
    except Exception as e:
        logger.error(f"promo campaign {campaign_id} crashed: {type(e).__name__}: {e}")
        try:
            _db("UPDATE promo_sms_campaigns SET status = 'interrupted' WHERE id = %s AND status = 'sending';", (campaign_id,))
        except Exception:
            pass


@router.post("/superadmin/promo-sms/send")
async def promo_send(request: Request, background_tasks: BackgroundTasks):
    auth_error = require_superadmin_session(request)
    if auth_error:
        return auth_error
    form = await request.form()
    if (form.get("confirm") or "") != "yes":
        raise HTTPException(status_code=400, detail="Please tick the confirmation box on the preview page.")
    token = (form.get("token") or "").strip()
    if not re.fullmatch(r"[0-9a-f]{32}", token):
        raise HTTPException(status_code=400, detail="This send request is missing its token. Start again from the preview.")
    template = validate_template(form.get("message"))
    filters = parse_filters(form)
    validate_filters(filters)
    if not sms_is_live():
        raise HTTPException(status_code=400, detail="SMS sending isn't live on this server. Nothing was sent.")
    viewer = get_current_session_user(request)

    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            # Double-click / refresh: the same token always maps to the same campaign.
            cur.execute("SELECT id FROM promo_sms_campaigns WHERE token = %s;", (token,))
            existing = cur.fetchone()
            if existing:
                return RedirectResponse(url=f"/superadmin/promo-sms/campaign/{existing['id']}", status_code=303)

            audience = resolve_audience(cur, filters)
            recipients = audience["recipients"]
            m = measure(template, recipients)
            if not recipients:
                raise HTTPException(status_code=400, detail="Nobody matches these choices. Nothing was sent.")
            if len(recipients) > MAX_RECIPIENTS:
                raise HTTPException(status_code=400, detail=f"Over the safety limit of {MAX_RECIPIENTS:,} recipients per campaign. Narrow the audience.")
            if m["max_parts"] > MAX_PARTS:
                raise HTTPException(status_code=400, detail=f"A message would be {m['max_parts']} SMS parts; the limit is {MAX_PARTS}.")
            try:
                expected = int(form.get("expected") or -1)
            except ValueError:
                expected = -1
            if expected != len(recipients):
                raise HTTPException(status_code=400, detail=f"The audience changed since the preview ({expected} then, {len(recipients)} now). Please preview again before sending.")

            cur.execute("""
                INSERT INTO promo_sms_campaigns (token, created_by_user_id, message, filters, recipient_count, skipped_summary, status)
                VALUES (%s, %s, %s, %s, %s, %s, 'sending') RETURNING id;
            """, (token, viewer["id"] if viewer else None, template, json.dumps(filters), len(recipients), json.dumps(audience["skipped"])))
            campaign_id = cur.fetchone()["id"]
            for r in recipients:
                cur.execute("""
                    INSERT INTO promo_sms_recipients (campaign_id, user_id, school_id, school_name, first_name, phone)
                    VALUES (%s, %s, %s, %s, %s, %s);
                """, (campaign_id, r["user_id"], r["school_id"], r["school_name"], r["first_name"], r["phone"]))
            conn.commit()
    background_tasks.add_task(_run_campaign, campaign_id)
    return RedirectResponse(url=f"/superadmin/promo-sms/campaign/{campaign_id}", status_code=303)


# ---------------------------------------------------------------------
# Campaign page, cancel, resume
# ---------------------------------------------------------------------
@router.get("/superadmin/promo-sms/campaign/{campaign_id}", response_class=HTMLResponse)
def promo_campaign_page(campaign_id: int, request: Request):
    auth_error = require_superadmin_session(request)
    if auth_error:
        return auth_error
    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            # A campaign that stopped making progress (server restarted, etc.)
            cur.execute("""UPDATE promo_sms_campaigns SET status = 'interrupted'
                           WHERE id = %s AND status = 'sending' AND last_progress_at < NOW() - make_interval(mins => %s);""", (campaign_id, STUCK_AFTER_MINUTES))
            conn.commit()
            cur.execute("SELECT * FROM promo_sms_campaigns WHERE id = %s;", (campaign_id,))
            c = cur.fetchone()
            if not c:
                raise HTTPException(status_code=404, detail="Campaign not found.")
            cur.execute("SELECT COUNT(*) AS n FROM promo_sms_recipients WHERE campaign_id = %s AND status = 'pending';", (campaign_id,))
            pending = cur.fetchone()["n"]
            cur.execute("""SELECT school_name, first_name, phone FROM promo_sms_recipients
                           WHERE campaign_id = %s AND status = 'failed' ORDER BY id LIMIT 50;""", (campaign_id,))
            failures = cur.fetchall()
    total = c["recipient_count"] or 1
    done = c["sent_count"] + c["failed_count"]
    pct = min(100, int(done * 100 / total))
    badge = {"sending": "bg-blue-100 text-blue-700", "completed": "bg-emerald-100 text-emerald-700",
             "cancelled": "bg-slate-200 text-slate-700", "interrupted": "bg-amber-100 text-amber-800"}.get(c["status"], "bg-slate-100")
    actions = ""
    if c["status"] == "sending":
        actions = f"<form method='post' action='/superadmin/promo-sms/campaign/{campaign_id}/cancel' onsubmit=\"return confirm('Stop sending? Messages already sent cannot be recalled.');\"><button class='w-full bg-white border border-rose-300 text-rose-700 py-2.5 rounded-xl text-xs font-bold'>Stop sending</button></form>"
    elif c["status"] in ("interrupted", "cancelled") and pending:
        actions = f"<form method='post' action='/superadmin/promo-sms/campaign/{campaign_id}/resume'><button class='w-full bg-indigo-700 text-white py-2.5 rounded-xl text-xs font-bold'>Resume — send to the {pending} who haven't received it</button></form>"
    fail_rows = "".join(f"<tr class='border-b text-xs'><td class='p-2'>{esc(f['school_name'] or '')}</td><td class='p-2'>{esc(f['first_name'] or '')}</td><td class='p-2 font-mono'>{esc(f['phone'])}</td></tr>" for f in failures)
    fail_block = (f"<div><p class='text-xs font-bold text-slate-600 mb-1'>Failed (first 50)</p><div class='overflow-x-auto'><table class='w-full text-left'><tbody>{fail_rows}</tbody></table></div>"
                  "<p class='text-[11px] text-slate-400 mt-1'>Check the <a href='/superadmin/sms-test' class='underline'>SMS test page</a> for the provider's last error.</p></div>") if failures else ""
    body = f"""
        <a href="/superadmin/promo-sms" class="text-xs font-bold text-slate-500 hover:text-slate-800">← Promotional SMS</a>
        <div class="bg-white p-5 rounded-2xl border shadow-xs space-y-4">
            <div class="flex items-center justify-between"><h1 class="text-lg font-black text-slate-800">Campaign #{c['id']}</h1><span class="text-[11px] font-bold px-2.5 py-1 rounded-full {badge}">{esc(c['status'])}</span></div>
            <div class="w-full bg-slate-100 rounded-full h-3"><div class="bg-emerald-500 h-3 rounded-full" style="width:{pct}%"></div></div>
            <div class="grid grid-cols-4 gap-2 text-center">
                <div class="bg-slate-50 rounded-xl p-2"><div class="text-[10px] uppercase font-bold text-slate-500">Recipients</div><div class="text-lg font-black">{c['recipient_count']:,}</div></div>
                <div class="bg-emerald-50 rounded-xl p-2"><div class="text-[10px] uppercase font-bold text-emerald-700">Sent</div><div class="text-lg font-black">{c['sent_count']:,}</div></div>
                <div class="bg-rose-50 rounded-xl p-2"><div class="text-[10px] uppercase font-bold text-rose-700">Failed</div><div class="text-lg font-black">{c['failed_count']:,}</div></div>
                <div class="bg-slate-50 rounded-xl p-2"><div class="text-[10px] uppercase font-bold text-slate-500">Waiting</div><div class="text-lg font-black">{pending:,}</div></div>
            </div>
            <div><p class="text-xs font-bold text-slate-600 mb-1">Message</p><pre class="bg-slate-50 border rounded-lg p-3 text-xs whitespace-pre-wrap">{esc(c['message'])}</pre></div>
            {actions}
            {fail_block}
        </div>
    """
    return HTMLResponse(_shell(f"Campaign #{campaign_id}", body, refresh=5 if c["status"] == "sending" else 0))


@router.post("/superadmin/promo-sms/campaign/{campaign_id}/cancel")
def promo_cancel(campaign_id: int, request: Request):
    auth_error = require_superadmin_session(request)
    if auth_error:
        return auth_error
    _db("UPDATE promo_sms_campaigns SET status = 'cancelled', finished_at = NOW() WHERE id = %s AND status = 'sending';", (campaign_id,))
    return RedirectResponse(url=f"/superadmin/promo-sms/campaign/{campaign_id}", status_code=303)


@router.post("/superadmin/promo-sms/campaign/{campaign_id}/resume")
def promo_resume(campaign_id: int, request: Request, background_tasks: BackgroundTasks):
    auth_error = require_superadmin_session(request)
    if auth_error:
        return auth_error
    if not sms_is_live():
        raise HTTPException(status_code=400, detail="SMS sending isn't live on this server. Nothing was sent.")
    _db("UPDATE promo_sms_campaigns SET status = 'sending', finished_at = NULL, last_progress_at = NOW() WHERE id = %s AND status IN ('interrupted', 'cancelled');", (campaign_id,))
    background_tasks.add_task(_run_campaign, campaign_id)
    return RedirectResponse(url=f"/superadmin/promo-sms/campaign/{campaign_id}", status_code=303)


# ---------------------------------------------------------------------
# Opt-out list
# ---------------------------------------------------------------------
@router.get("/superadmin/promo-sms/opt-outs", response_class=HTMLResponse)
def promo_optouts_page(request: Request, added: str = None, bad: str = None):
    auth_error = require_superadmin_session(request)
    if auth_error:
        return auth_error
    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT phone, reason, created_at FROM sms_opt_outs ORDER BY created_at DESC LIMIT 500;")
            rows = cur.fetchall()
    items = "".join(f"""<tr class="border-b text-xs"><td class="p-2 font-mono">{esc(r['phone'])}</td><td class="p-2 text-slate-500">{esc(r['reason'] or '')}</td>
        <td class="p-2 text-slate-400 whitespace-nowrap">{r['created_at']:%d %b %Y}</td>
        <td class="p-2 text-right"><form method="post" action="/superadmin/promo-sms/opt-outs/remove"><input type="hidden" name="phone" value="{esc(r['phone'])}"><button class="text-[11px] font-bold text-rose-700">Remove</button></form></td></tr>""" for r in rows) \
        or "<tr><td colspan='4' class='p-4 text-center text-xs text-slate-400'>Nobody has opted out.</td></tr>"
    flash = ""
    if added is not None:
        flash += f"<div class='bg-emerald-50 border border-emerald-200 text-emerald-800 text-xs px-4 py-2 rounded-xl'>✅ {esc(added)} number(s) added.</div>"
    if bad and bad != "0":
        flash += f"<div class='bg-amber-50 border border-amber-200 text-amber-800 text-xs px-4 py-2 rounded-xl'>{esc(bad)} entr(ies) weren't valid Kenyan mobile numbers and were ignored.</div>"
    body = f"""
        <a href="/superadmin/promo-sms" class="text-xs font-bold text-slate-500 hover:text-slate-800">← Promotional SMS</a>
        <div class="bg-white p-5 rounded-2xl border shadow-xs space-y-4">
            <h1 class="text-lg font-black text-slate-800">🚫 Opt-out list</h1>
            <p class="text-xs text-slate-500">Anyone who asks to stop receiving promotions goes here. These numbers are always skipped, whatever the audience. Add a number as soon as someone asks to opt out.</p>
            {flash}
            <form method="post" action="/superadmin/promo-sms/opt-outs/add" class="space-y-2">
                <textarea name="numbers" rows="3" required placeholder="One number per line, e.g. 0712 345 678" class="w-full border rounded-lg p-2 text-xs"></textarea>
                <input type="text" name="reason" maxlength="190" placeholder="Reason (optional)" class="w-full border rounded-lg p-2 text-xs">
                <button type="submit" class="w-full bg-slate-800 text-white py-2.5 rounded-xl text-xs font-bold">Add to opt-out list</button>
            </form>
            <div class="overflow-x-auto"><table class="w-full text-left"><tbody>{items}</tbody></table></div>
        </div>
    """
    return HTMLResponse(_shell("Opt-outs", body))


@router.post("/superadmin/promo-sms/opt-outs/add")
async def promo_optouts_add(request: Request):
    auth_error = require_superadmin_session(request)
    if auth_error:
        return auth_error
    form = await request.form()
    viewer = get_current_session_user(request)
    reason = (form.get("reason") or "").strip()[:190] or None
    good, bad = [], 0
    for line in re.split(r"[\n,;]+", form.get("numbers") or ""):
        if not line.strip():
            continue
        p = _kenyan_phone_to_254(line)
        if p:
            good.append(p)
        else:
            bad += 1
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            for p in sorted(set(good)):
                cur.execute("INSERT INTO sms_opt_outs (phone, reason, created_by_user_id) VALUES (%s, %s, %s) ON CONFLICT (phone) DO NOTHING;",
                            (p, reason, viewer["id"] if viewer else None))
            conn.commit()
    return RedirectResponse(url=f"/superadmin/promo-sms/opt-outs?added={len(set(good))}&bad={bad}", status_code=303)


@router.post("/superadmin/promo-sms/opt-outs/remove")
async def promo_optouts_remove(request: Request):
    auth_error = require_superadmin_session(request)
    if auth_error:
        return auth_error
    form = await request.form()
    _db("DELETE FROM sms_opt_outs WHERE phone = %s;", ((form.get("phone") or "").strip(),))
    return RedirectResponse(url="/superadmin/promo-sms/opt-outs", status_code=303)
