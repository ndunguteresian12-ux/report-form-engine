"""Payroll: the bursar prepares, the admin or admin_pro approves. Approved months never change.
Rates as published for 2026 (NSSF limits from February 2026). Check them each year."""
import re
from datetime import date

from fastapi import APIRouter, Request, Form
from fastapi.responses import HTMLResponse, RedirectResponse
from psycopg2.extras import RealDictCursor

from shared import get_db_connection, require_school_session, get_current_session_user, esc

router = APIRouter()
BANDS = ((24000, .10), (8333, .25), (467667, .30), (300000, .325), (float("inf"), .35))
RELIEF, NSSF_CEILING = 2400, 108000
ADMINS = ("admin", "admin_pro")


def calculate(basic, allowances, other):
    gross = basic + allowances
    nssf = round(min(gross, NSSF_CEILING) * .06, 2)
    shif = round(max(300, gross * .0275), 2) if gross else 0
    ahl = round(gross * .015, 2)
    taxable = left = max(0, gross - nssf - shif - ahl)
    tax = 0
    for width, rate in BANDS:
        tax += min(left, width) * rate
        left = max(0, left - width)
    paye = round(max(0, tax - RELIEF), 2)
    net = round(gross - nssf - shif - ahl - paye - other, 2)
    return dict(gross=gross, nssf=nssf, shif=shif, ahl=ahl, taxable=taxable, paye=paye, other=other, net=net)


def _ensure(cur):
    cur.execute("""
        CREATE TABLE IF NOT EXISTS payroll_employees (id SERIAL PRIMARY KEY, school_id INTEGER NOT NULL, name TEXT NOT NULL,
            job TEXT, basic NUMERIC(12,2) NOT NULL, allowances NUMERIC(12,2) NOT NULL, other NUMERIC(12,2) NOT NULL,
            active BOOLEAN NOT NULL DEFAULT TRUE);
        CREATE TABLE IF NOT EXISTS payroll_runs (id SERIAL PRIMARY KEY, school_id INTEGER NOT NULL, month TEXT NOT NULL,
            prepared_by INTEGER, approved_by INTEGER, approved_at TIMESTAMP, UNIQUE (school_id, month));
        CREATE TABLE IF NOT EXISTS payroll_lines (run_id INTEGER NOT NULL REFERENCES payroll_runs(id) ON DELETE CASCADE,
            name TEXT NOT NULL, job TEXT, gross NUMERIC(12,2), nssf NUMERIC(12,2), shif NUMERIC(12,2), ahl NUMERIC(12,2),
            paye NUMERIC(12,2), other NUMERIC(12,2), net NUMERIC(12,2));
    """)


def _who(request, school_id, allowed=ADMINS + ("bursar",)):
    """(user, None), or (None, refusal). Salaries are never shown to other staff."""
    error = require_school_session(request, school_id)
    if error:
        return None, error
    user = get_current_session_user(request) or {}
    if user.get("role") not in allowed or str(user.get("school_id")) != str(school_id):
        return None, HTMLResponse("You do not have access to this payroll action.", status_code=403)
    return user, None


def _page(title, back, body):
    return HTMLResponse(f"""<!DOCTYPE html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Elimu Hub | {title}</title><style>body{{font-family:system-ui,Arial,sans-serif;background:#f1f5f9;margin:0;padding:12px;font-size:14px}}
main{{max-width:900px;margin:auto}} section{{background:#fff;border:1px solid #dbe4e0;border-radius:12px;padding:14px;margin-bottom:12px;overflow-x:auto}}
input{{padding:9px;margin:3px;border:1px solid #cbd5e1;border-radius:8px}} button{{padding:9px 16px;border:0;border-radius:8px;background:#047857;color:#fff;font-weight:700}}
table{{width:100%;border-collapse:collapse;font-size:13px}} td,th{{padding:6px;border-bottom:1px solid #e2e8f0;text-align:right}} td:first-child,th:first-child{{text-align:left}}
@media print{{a,form,button{{display:none}} body{{background:#fff}} .slip{{break-inside:avoid}}}}</style></head>
<body><main><a href="{back}">← Back</a><h1>{title}</h1>{body}</main></body></html>""")


def _table(heads, rows):
    return "<table><tr>" + "".join(f"<th>{h}</th>" for h in heads) + "</tr>" + "".join("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>" for r in rows) + "</table>"


COLUMNS = ("gross", "nssf", "shif", "ahl", "paye", "other", "net")
HEADS = ("Employee", "Gross", "NSSF", "SHIF", "Housing", "PAYE", "Other", "Net pay")


@router.get("/payroll/{school_id}")
def home(school_id: int, request: Request, msg: str = ""):
    user, error = _who(request, school_id)
    if error:
        return error
    bursar = user["role"] == "bursar"
    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            _ensure(cur)
            cur.execute("SELECT * FROM payroll_employees WHERE school_id = %s ORDER BY active DESC, name;", (school_id,))
            people = cur.fetchall()
            cur.execute("SELECT * FROM payroll_runs WHERE school_id = %s ORDER BY month DESC LIMIT 36;", (school_id,))
            runs = cur.fetchall()
        conn.commit()
    base = f"/payroll/{school_id}"
    months = _table(("Month", "Status", ""), [(esc(r["month"]), "Approved ✅" if r["approved_at"] else "Waiting for approval",
                    f'<a href="{base}/run/{r["id"]}">Open</a>') for r in runs])
    body = f"<p><b>{esc(msg)}</b></p><section><h3>Monthly payroll</h3>{months}"
    if bursar:
        body += f'<form method="post" action="{base}/prepare"><input type="month" name="month" value="{date.today():%Y-%m}" required><button>Prepare payroll</button></form>'
    body += "</section>"
    money = lambda v: f"{v:,.0f}"
    if bursar:
        forms = "".join(
            f'<form method="post" action="{base}/employee"><input type="hidden" name="employee_id" value="{p["id"]}">'
            f'<input name="name" value="{esc(p["name"])}" required><input name="job" value="{esc(p["job"])}" placeholder="Job">'
            f'<input name="basic" type="number" min="0" step="0.01" value="{p["basic"]}" title="Basic pay" required>'
            f'<input name="allowances" type="number" min="0" step="0.01" value="{p["allowances"]}" title="Allowances">'
            f'<input name="other" type="number" min="0" step="0.01" value="{p["other"]}" title="Other deductions">'
            f'<label><input type="checkbox" name="active" value="1" {"checked" if p["active"] else ""}> On payroll</label> <button>Save</button></form>' for p in people)
        body += (f'<section><h3>Employees ({len(people)})</h3>{forms}<hr><h3>Add employee</h3><form method="post" action="{base}/employee">'
                 '<input name="name" placeholder="Full name" required><input name="job" placeholder="Job"><input name="basic" type="number" min="0" step="0.01" placeholder="Basic pay" required>'
                 '<input name="allowances" type="number" min="0" step="0.01" placeholder="Allowances"><input name="other" type="number" min="0" step="0.01" placeholder="Other deductions">'
                 '<input type="hidden" name="active" value="1"><button>Add</button></form></section>')
    else:
        body += "<section><h3>Employees</h3>" + _table(("Name", "Basic", "Allowances", "Other deductions"),
                 [(esc(p["name"]), money(p["basic"]), money(p["allowances"]), money(p["other"])) for p in people if p["active"]]) + "</section>"
    back = f"/finance/dashboard/{school_id}" if bursar else f"/admin/dashboard/{school_id}"
    return _page("Payroll", back, body)


@router.post("/payroll/{school_id}/employee")
def save_employee(school_id: int, request: Request, name: str = Form(...), basic: float = Form(...), job: str = Form(""),
                  allowances: float = Form(0), other: float = Form(0), active: str = Form(""), employee_id: int = Form(0)):
    _, error = _who(request, school_id, ("bursar",))
    if error:
        return error
    values = (name.strip()[:100], job.strip()[:80], *[max(0, min(v, 10_000_000)) for v in (basic, allowances, other)], bool(active))
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            _ensure(cur)
            if employee_id:
                cur.execute("UPDATE payroll_employees SET name=%s, job=%s, basic=%s, allowances=%s, other=%s, active=%s WHERE id=%s AND school_id=%s;",
                            (*values, employee_id, school_id))
            else:
                cur.execute("INSERT INTO payroll_employees (name, job, basic, allowances, other, active, school_id) VALUES (%s,%s,%s,%s,%s,%s,%s);",
                            (*values, school_id))
        conn.commit()
    return RedirectResponse(f"/payroll/{school_id}?msg=Saved.+Prepare+the+month+again+to+include+changes", status_code=303)


@router.post("/payroll/{school_id}/prepare")
def prepare(school_id: int, request: Request, month: str = Form(...)):
    user, error = _who(request, school_id, ("bursar",))
    if error:
        return error
    if not re.fullmatch(r"20\d\d-(0[1-9]|1[0-2])", month):
        return RedirectResponse(f"/payroll/{school_id}?msg=Choose+a+month", status_code=303)
    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            _ensure(cur)
            cur.execute("""INSERT INTO payroll_runs (school_id, month, prepared_by) VALUES (%s, %s, %s)
                ON CONFLICT (school_id, month) DO UPDATE SET prepared_by = EXCLUDED.prepared_by
                WHERE payroll_runs.approved_at IS NULL RETURNING id;""", (school_id, month, user["id"]))
            run = cur.fetchone()
            if not run:
                return RedirectResponse(f"/payroll/{school_id}?msg=That+month+is+already+approved", status_code=303)
            cur.execute("DELETE FROM payroll_lines WHERE run_id = %s;", (run["id"],))
            cur.execute("SELECT * FROM payroll_employees WHERE school_id = %s AND active;", (school_id,))
            for p in cur.fetchall():
                pay = calculate(float(p["basic"]), float(p["allowances"]), float(p["other"]))
                cur.execute(f"INSERT INTO payroll_lines (run_id, name, job, {', '.join(COLUMNS)}) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s);",
                            (run["id"], p["name"], p["job"], *[pay[c] for c in COLUMNS]))
        conn.commit()
    return RedirectResponse(f"/payroll/{school_id}/run/{run['id']}", status_code=303)


@router.get("/payroll/{school_id}/run/{run_id}")
def view_run(school_id: int, run_id: int, request: Request):
    user, error = _who(request, school_id)
    if error:
        return error
    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            _ensure(cur)
            cur.execute("SELECT * FROM payroll_runs WHERE id = %s AND school_id = %s;", (run_id, school_id))
            run = cur.fetchone()
            cur.execute("SELECT * FROM payroll_lines WHERE run_id = %s ORDER BY name;", (run["id"] if run else 0,))
            lines = cur.fetchall()
            cur.execute("SELECT name FROM schools WHERE id = %s;", (school_id,))
            school = cur.fetchone()["name"]
        conn.commit()
    if not run:
        return HTMLResponse("Payroll not found.", status_code=404)
    rows = [(esc(x["name"]), *[f"{x[c]:,.2f}" for c in COLUMNS]) for x in lines]
    rows.append(("<b>Total</b>", *[f"<b>{sum(x[c] for x in lines):,.2f}</b>" for c in COLUMNS]))
    body = f"<section><h3>{esc(school)} · {esc(run['month'])}</h3>{_table(HEADS, rows)}"
    gross = sum(float(x["gross"]) for x in lines)
    employer = sum(float(x["nssf"]) + float(x["ahl"]) + 50 for x in lines)
    body += f"<p>Employer's own cost (NSSF, housing levy, NITA): KES {employer:,.2f}. Total cost: KES {gross + employer:,.2f}.</p>"
    if any(x["net"] < 0 for x in lines):
        body += '<p style="color:#b91c1c"><b>Someone has negative net pay. Correct the deductions before approval.</b></p>'
    base = f"/payroll/{school_id}/run/{run_id}"
    if not run["approved_at"] and user["role"] in ADMINS:
        body += (f'<form method="post" action="{base}/approve" onsubmit="return confirm(\'Approve? This cannot be changed.\')"><button>Approve payroll</button></form> '
                 f'<form method="post" action="{base}/reject"><button style="background:#b91c1c">Send back to bursar</button></form>')
    body += '<button onclick="window.print()">Print</button></section>'
    if run["approved_at"]:
        body += "".join(f'<section class="slip"><h3>{esc(school)}: payslip {esc(run["month"])}</h3><p>{esc(x["name"])} · {esc(x["job"])}</p>'
                        + _table(("Item", "KES"), [(h, f"{x[c]:,.2f}") for h, c in zip(HEADS[1:], COLUMNS)]) + "</section>" for x in lines)
    return _page("Payroll", f"/payroll/{school_id}", body)


@router.post("/payroll/{school_id}/run/{run_id}/{action}")
def decide(school_id: int, run_id: int, action: str, request: Request):
    user, error = _who(request, school_id, ADMINS)
    if error:
        return error
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            _ensure(cur)
            if action == "approve":
                cur.execute("""UPDATE payroll_runs SET approved_by = %s, approved_at = NOW() WHERE id = %s AND school_id = %s AND approved_at IS NULL
                    AND EXISTS (SELECT 1 FROM payroll_lines WHERE run_id = payroll_runs.id)
                    AND NOT EXISTS (SELECT 1 FROM payroll_lines WHERE run_id = payroll_runs.id AND net < 0);""", (user["id"], run_id, school_id))
            elif action == "reject":
                cur.execute("DELETE FROM payroll_runs WHERE id = %s AND school_id = %s AND approved_at IS NULL;", (run_id, school_id))
            done = cur.rowcount > 0 and action in ("approve", "reject")
        conn.commit()
    return RedirectResponse(f"/payroll/{school_id}?msg={'Done' if done else 'Not+changed'}", status_code=303)
