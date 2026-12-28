"""Reseller programme: one commission for each school an agent brings in.
Payments are sent by you (e.g. M-Pesa) and recorded here; nothing is sent automatically."""
import logging
import secrets
from urllib.parse import quote

from fastapi import APIRouter, Request, Form
from fastapi.responses import HTMLResponse, RedirectResponse
from psycopg2.extras import RealDictCursor

from shared import get_db_connection, require_superadmin_session, get_current_session_user, esc

router = APIRouter()
HOME = "/superadmin/resellers"
KINDS = ("Agent", "ICT teacher", "School admin")


_SUBSCRIBED = ("EXISTS (SELECT 1 FROM payment_receipts p WHERE p.school_id = s.school_id "
               "AND p.purpose = 'subscription' AND p.amount > 0)")


def _ensure(cur):
    cur.execute("""
        CREATE TABLE IF NOT EXISTS resellers (id SERIAL PRIMARY KEY, name TEXT NOT NULL, phone TEXT NOT NULL UNIQUE,
            kind TEXT NOT NULL, token TEXT NOT NULL UNIQUE, created_at TIMESTAMP DEFAULT NOW());
        CREATE TABLE IF NOT EXISTS reseller_schools (school_id INTEGER PRIMARY KEY,  -- one agent per school
            reseller_id INTEGER NOT NULL REFERENCES resellers(id), school_name TEXT NOT NULL,
            amount NUMERIC(10,2) NOT NULL, linked_at TIMESTAMP DEFAULT NOW(), paid_at TIMESTAMP, payment_ref TEXT UNIQUE);
        CREATE TABLE IF NOT EXISTS reseller_settings (id INTEGER PRIMARY KEY, amount NUMERIC(10,2) NOT NULL);
        ALTER TABLE resellers ADD COLUMN IF NOT EXISTS user_id INTEGER UNIQUE;
        ALTER TABLE resellers ADD COLUMN IF NOT EXISTS code TEXT UNIQUE;
        UPDATE resellers SET code = 'EH' || upper(substr(md5(token), 1, 6)) WHERE code IS NULL;
    """)


def _page(title, body):
    return HTMLResponse(f"""<!DOCTYPE html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="referrer" content="no-referrer"><title>Elimu Hub | {title}</title><style>
body {{ font-family:Arial,sans-serif; background:#f1f5f9; margin:0; padding:16px; font-size:14px }} main {{ max-width:760px; margin:auto }}
section {{ background:#fff; border:1px solid #cbd5e1; border-radius:14px; padding:14px; margin-bottom:12px; overflow-x:auto }}
table {{ width:100%; border-collapse:collapse }} td,th {{ border-bottom:1px solid #e2e8f0; padding:7px; text-align:left }}
input,select,button {{ padding:8px; margin:3px 0 }} button {{ background:#047857; color:#fff; border:0; border-radius:8px; font-weight:bold }}
</style></head><body><main><h1>{title}</h1>{body}</main></body></html>""")


def _table(heads, rows):
    return ("<table><tr>" + "".join(f"<th>{h}</th>" for h in heads) + "</tr>"
            + "".join("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>" for r in rows) + "</table>")


def _run(request, sql, values):
    """A Super Admin change, then back to the programme page."""
    auth_error = require_superadmin_session(request)
    if auth_error:
        return auth_error
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            _ensure(cur)
            cur.execute(sql, values)
            done = cur.rowcount
        conn.commit()
    return RedirectResponse(f"{HOME}?msg={'Saved' if done else 'Nothing+changed'}", status_code=303)


@router.get(HOME)
def admin_page(request: Request, msg: str = ""):
    auth_error = require_superadmin_session(request)
    if auth_error:
        return auth_error
    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            _ensure(cur)
            cur.execute("SELECT amount FROM reseller_settings WHERE id = 1;")
            rate = float((cur.fetchone() or {}).get("amount") or 0)
            cur.execute("SELECT * FROM resellers ORDER BY name;")
            agents = cur.fetchall()
            cur.execute("SELECT id, name FROM schools WHERE id NOT IN (SELECT school_id FROM reseller_schools) ORDER BY name;")
            free = cur.fetchall()
            cur.execute("SELECT s.*, r.name, r.phone, " + _SUBSCRIBED + " AS subscribed FROM reseller_schools s JOIN resellers r ON r.id = s.reseller_id "
                        "ORDER BY s.paid_at IS NOT NULL, s.linked_at DESC;")
            links = cur.fetchall()
        conn.commit()
    options = lambda rows: "".join(f'<option value="{r["id"]}">{esc(r["name"])}</option>' for r in rows)
    status = lambda x: (f"Paid {x['paid_at']:%d %b %Y}<br>{esc(x['payment_ref'])}" if x["paid_at"] else
                        f'<form method="post" action="{HOME}/pay"><input type="hidden" name="school_id" value="{x["school_id"]}">'
                        f'<input name="ref" required placeholder="M-Pesa code" size="12"><button>Mark paid</button></form>'
                        f'<form method="post" action="{HOME}/unlink"><input type="hidden" name="school_id" value="{x["school_id"]}"><button>Remove</button></form>')
    body = f"""<p><b>{esc(msg)}</b></p>
<section><form method="post" action="{HOME}/rate">Commission per school (KES) <input name="amount" type="number" min="0" value="{rate:.0f}" required><button>Save</button></form></section>
<section><h3>Add an agent</h3><form method="post" action="{HOME}/agent"><input name="name" placeholder="Full name" required maxlength="80">
<input name="phone" placeholder="M-Pesa phone" required pattern="(0|\\+?254)[0-9]{{9}}"><select name="kind">{''.join(f'<option>{k}</option>' for k in KINDS)}</select><button>Add</button></form>
{_table(("Name", "Phone", "Type", "Private link"), [(esc(a['name']), esc(a['phone']), esc(a['kind']) + '<br><b>' + esc(a['code']) + '</b>', f'<a href="/reseller/{a["token"]}">Open and share</a>') for a in agents])}</section>
<section><h3>Link a school to its agent</h3><form method="post" action="{HOME}/link"><select name="school_id" required>{options(free)}</select>
<select name="reseller_id" required>{options(agents)}</select><button>Link</button></form></section>
<section><h3>Commissions</h3>{_table(("School", "Agent", "KES", "Payment"), [(esc(x['school_name']) + ('<br>✅ Subscription paid' if x['subscribed'] else '<br>⏳ No subscription payment yet'), esc(x['name']) + '<br>' + esc(x['phone']), f"{x['amount'] or rate:,.0f}", status(x)) for x in links])}</section>"""
    return _page("Reseller Programme", body)


@router.post(HOME + "/rate")
def set_rate(request: Request, amount: int = Form(...)):
    return _run(request, "INSERT INTO reseller_settings (id, amount) VALUES (1, %s) ON CONFLICT (id) DO UPDATE SET amount = EXCLUDED.amount;",
                (max(0, min(amount, 1_000_000)),))


@router.post(HOME + "/agent")
def add_agent(request: Request, name: str = Form(...), phone: str = Form(...), kind: str = Form(...)):
    return _run(request, "INSERT INTO resellers (name, phone, kind, token) VALUES (%s, %s, %s, %s) ON CONFLICT (phone) DO NOTHING;",
                (name.strip()[:80], phone.strip()[:13], kind if kind in KINDS else KINDS[0], secrets.token_urlsafe(24)))


@router.post(HOME + "/link")
def link_school(request: Request, school_id: int = Form(...), reseller_id: int = Form(...)):
    # The amount is fixed now, so changing the rate later does not change what was promised.
    return _run(request, """INSERT INTO reseller_schools (school_id, reseller_id, school_name, amount)
        SELECT s.id, %s, s.name, t.amount FROM schools s, reseller_settings t WHERE s.id = %s AND t.id = 1 AND t.amount > 0
        ON CONFLICT (school_id) DO NOTHING;""", (reseller_id, school_id))


@router.post(HOME + "/pay")
def mark_paid(request: Request, school_id: int = Form(...), ref: str = Form(...)):
    return _run(request, """UPDATE reseller_schools SET paid_at = NOW(), payment_ref = %s, amount = COALESCE(NULLIF(amount, 0), (SELECT amount FROM reseller_settings WHERE id = 1), 0) WHERE school_id = %s AND paid_at IS NULL
        AND NOT EXISTS (SELECT 1 FROM reseller_schools WHERE payment_ref = %s);""",
                (ref.strip().upper()[:30], school_id, ref.strip().upper()[:30]))


@router.post(HOME + "/unlink")
def unlink(request: Request, school_id: int = Form(...)):
    return _run(request, "DELETE FROM reseller_schools WHERE school_id = %s AND paid_at IS NULL;", (school_id,))


@router.get("/reseller/{token}")
def agent_page(token: str):
    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            _ensure(cur)
            cur.execute("SELECT id, name FROM resellers WHERE token = %s;", (token,))
            agent = cur.fetchone()
            cur.execute("SELECT school_name, amount, paid_at FROM reseller_schools WHERE reseller_id = %s ORDER BY linked_at DESC;",
                        (agent["id"] if agent else 0,))
            rows = cur.fetchall()
        conn.commit()
    if not agent:
        return HTMLResponse("Link not found.", status_code=404)
    total = lambda paid: sum(r["amount"] for r in rows if bool(r["paid_at"]) == paid)
    return _page("My Elimu Hub earnings", f"<section><b>{esc(agent['name'])}</b><p>Paid: KES {total(True):,.0f} · Awaiting payment: KES {total(False):,.0f}</p>"
                 + _table(("School", "KES", "Status"), [(esc(r['school_name']), f"{r['amount']:,.0f}",
                                                         "Paid" if r["paid_at"] else "Awaiting payment") for r in rows]) + "</section>")


def apply_referral(school_id, school_name, code, admin_email, admin_phone):
    """Called after a school registers. A problem here never blocks registration."""
    code = (code or "").strip().upper()[:12]
    if not code:
        return
    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                _ensure(cur)
                # No rewarding yourself: the agent must not be the new school's admin.
                cur.execute("""INSERT INTO reseller_schools (school_id, reseller_id, school_name, amount)
                    SELECT %s, r.id, %s, COALESCE((SELECT amount FROM reseller_settings WHERE id = 1), 0)
                    FROM resellers r LEFT JOIN users u ON u.id = r.user_id
                    WHERE r.code = %s AND r.phone <> %s AND lower(COALESCE(u.email, '')) <> lower(%s)
                    ON CONFLICT (school_id) DO NOTHING;""", (school_id, school_name, code, admin_phone, admin_email))
            conn.commit()
    except Exception:
        logging.exception("Referral not recorded for school %s", school_id)


def _portal_user(request):
    user = get_current_session_user(request)
    return user if user and user.get("role") in ("staff", "admin") else None


@router.get("/refer")
def refer_page(request: Request, msg: str = ""):
    user = _portal_user(request)
    if not user:
        return RedirectResponse("/", status_code=303)
    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            _ensure(cur)
            cur.execute("SELECT amount FROM reseller_settings WHERE id = 1;")
            rate = float((cur.fetchone() or {}).get("amount") or 0)
            cur.execute("SELECT * FROM resellers WHERE user_id = %s;", (user["id"],))
            me = cur.fetchone()
            cur.execute("SELECT s.school_name, s.amount, s.paid_at, " + _SUBSCRIBED + " AS subscribed FROM reseller_schools s "
                        "WHERE s.reseller_id = %s ORDER BY s.linked_at DESC;", (me["id"] if me else 0,))
            rows = cur.fetchall()
        conn.commit()
    reward = f"KES {rate:,.0f}" if rate else "a cash reward"
    pitch = f"""<section style="background:#064e3b;color:#fff"><h2>Know a school that still struggles with report forms? Get paid to help it.</h2>
<p style="font-size:16px">Invite a school to Elimu Hub and earn <b style="color:#fcd34d">{reward} for every school</b> that starts and pays its first subscription. There is no limit on the number of schools.</p>
<p>1. Share your code. &nbsp; 2. The school registers with it. &nbsp; 3. When they pay, you get paid by M-Pesa.</p></section>"""
    note = f"<p><b>{esc(msg)}</b></p>"
    terms = ("<p><small>Terms: one reward per school, paid once, only after its first subscription payment is received. "
             "The code must be entered at registration. You cannot refer a school you register as admin. "
             "Get your head teacher's approval where school policy requires it.</small></p>")
    if not me:
        return _page("Refer a School & Earn", pitch + note + f"""<section><form method="post" action="/refer">
<label>Your M-Pesa number<br><input name="phone" required pattern="(0|\\+?254)[0-9]{{9}}" value="{esc(user.get('phone_number'))}"></label><br>
<label><input type="checkbox" required> I agree to the terms below</label><br><button>Get my referral code</button></form>{terms}</section>""")
    link = f"{str(request.base_url).replace('http://', 'https://')}register?ref={me['code']}"
    text = f"Manage marks, report forms, fees and schemes of work with Elimu Hub. Register your school here: {link} (referral code {me['code']})"

    def view(r):
        amount = float(r["amount"] or rate)
        state = "Paid to you ✅" if r["paid_at"] else "Earned, awaiting payment" if r["subscribed"] else "Registered, waiting for first payment"
        return (esc(r["school_name"]), "100" if r["subscribed"] or r["paid_at"] else "0 (100 pending)", f"KES {amount:,.0f}", state)

    points = 100 * sum(1 for r in rows if r["subscribed"] or r["paid_at"])
    expected = sum(float(r["amount"] or rate) for r in rows if not r["paid_at"])
    paid = sum(float(r["amount"]) for r in rows if r["paid_at"])
    return _page("Refer a School & Earn", pitch + note + f"""<section><p>Your code</p><h1 style="letter-spacing:3px">{esc(me['code'])}</h1>
<input readonly value="{esc(link)}" style="width:100%" onclick="this.select()">
<p><a href="https://wa.me/?text={quote(text)}" target="_blank" rel="noopener">📲 Share on WhatsApp</a></p></section>
<section><p><b>Points:</b> {points} &nbsp; <b>Expected:</b> KES {expected:,.0f} &nbsp; <b>Paid:</b> KES {paid:,.0f}</p>
<p><small>Expected includes schools that have not paid yet.</small></p>{_table(("School", "Points", "Reward", "Status"), [view(r) for r in rows])}{terms}</section>""")


@router.post("/refer")
def join(request: Request, phone: str = Form(...)):
    user = _portal_user(request)
    if not user:
        return RedirectResponse("/", status_code=303)
    token = secrets.token_urlsafe(24)
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            _ensure(cur)
            cur.execute("""INSERT INTO resellers (name, phone, kind, token, user_id, code)
                VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING;""",
                        ((user.get("full_name") or user.get("email") or "Member")[:80], phone.strip()[:13],
                         "School admin" if user["role"] == "admin" else "ICT teacher", token, user["id"],
                         "EH" + secrets.token_hex(3).upper()))
            added = cur.rowcount
        conn.commit()
    return RedirectResponse("/refer" if added else "/refer?msg=That+number+is+already+registered.+Contact+support.", status_code=303)
