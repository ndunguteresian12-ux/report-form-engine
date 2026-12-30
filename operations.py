"""Operations: library, transport, boarding and inventory. School admins only."""
from fastapi import APIRouter, Request, Form, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse
from psycopg2.extras import RealDictCursor

from shared import get_db_connection, require_admin_session, get_current_session_user, esc

router = APIRouter()
# title, thing, what its number means, what you do with it, needs a learner
MODULES = {
    "library": ("Library", "Book", "Copies", "Lend", True),
    "transport": ("Transport", "Route", "Seats", "Assign", True),
    "boarding": ("Boarding", "Dormitory", "Beds", "Allocate", True),
    "inventory": ("Inventory", "Item", "Quantity in stock", "Issue", False),
}


# School type -> the module it does not use.
TYPES = {"mixed": ("Day and boarding", None), "day": ("Day school only", "boarding"), "boarding": ("Boarding school only", "transport")}


def school_type(school_id):
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("ALTER TABLE school_settings ADD COLUMN IF NOT EXISTS boarding_type TEXT NOT NULL DEFAULT 'mixed';")
            cur.execute("SELECT boarding_type FROM school_settings WHERE school_id = %s;", (school_id,))
            row = cur.fetchone()
        conn.commit()
    return row[0] if row and row[0] in TYPES else "mixed"


def _guard(request, school_id, module=None):
    error = require_admin_session(request, school_id)
    if error:
        return error
    if (get_current_session_user(request) or {}).get("role") not in ("admin", "admin_pro", "superadmin"):
        return HTMLResponse("Only a school admin can open Operations.", status_code=403)
    if module and module not in MODULES:
        raise HTTPException(status_code=404)
    if module and module == TYPES[school_type(school_id)][1]:
        return RedirectResponse(f"/operations/{school_id}", status_code=303)
    return None


def _ensure(cur):
    cur.execute("""
        CREATE TABLE IF NOT EXISTS ops_items (id SERIAL PRIMARY KEY, school_id INTEGER NOT NULL, module TEXT NOT NULL,
            name TEXT NOT NULL, total INTEGER NOT NULL CHECK (total >= 0));
        CREATE TABLE IF NOT EXISTS ops_records (id SERIAL PRIMARY KEY, item_id INTEGER NOT NULL REFERENCES ops_items(id),
            student_id INTEGER REFERENCES students(id) ON DELETE CASCADE, person TEXT NOT NULL, qty INTEGER NOT NULL,
            due DATE, created_at TIMESTAMP DEFAULT NOW(), closed_at TIMESTAMP);
    """)


def _page(title, back, body):
    return HTMLResponse(f"""<!DOCTYPE html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Elimu Hub | {title}</title><style>body{{font-family:Arial,sans-serif;background:#f1f5f9;margin:0;padding:14px;font-size:14px}}
main{{max-width:760px;margin:auto}} section,a.card{{display:block;background:#fff;border:1px solid #cbd5e1;border-radius:12px;padding:14px;margin-bottom:12px}}
a.card{{font-weight:bold;font-size:16px;color:#064e3b;text-decoration:none}} input,select{{width:100%;box-sizing:border-box;padding:10px;margin:4px 0}}
button{{padding:9px 16px;border:0;border-radius:8px;background:#047857;color:#fff;font-weight:bold}} table{{width:100%;border-collapse:collapse}}
td,th{{text-align:left;padding:7px;border-bottom:1px solid #e2e8f0}} div.t{{overflow-x:auto}}</style></head>
<body><main><p><a href="{back}">← Back</a></p><h1>{title}</h1>{body}</main></body></html>""")


@router.get("/operations/{school_id}")
def home(school_id: int, request: Request):
    error = _guard(request, school_id)
    if error:
        return error
    kind = school_type(school_id)
    cards = "".join(f'<a class="card" href="/operations/{school_id}/{k}">{v[0]}</a>' for k, v in MODULES.items() if k != TYPES[kind][1])
    options = "".join(f'<option value="{k}"{" selected" if k == kind else ""}>{v[0]}</option>' for k, v in TYPES.items())
    return _page("Operations", f"/admin/dashboard/{school_id}", cards +
                 f'<section><form method="post" action="/operations/{school_id}/type"><label>Our school is<select name="kind">{options}</select></label><button>Save</button></form></section>')


@router.post("/operations/{school_id}/type")
def set_type(school_id: int, request: Request, kind: str = Form(...)):
    error = _guard(request, school_id)
    if error:
        return error
    school_type(school_id)  # makes sure the column exists
    if kind in TYPES:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("UPDATE school_settings SET boarding_type = %s WHERE school_id = %s;", (kind, school_id))
            conn.commit()
    return RedirectResponse(f"/operations/{school_id}", status_code=303)


@router.get("/operations/{school_id}/{module}")
def module_page(school_id: int, module: str, request: Request, msg: str = ""):
    error = _guard(request, school_id, module)
    if error:
        return error
    title, thing, number, verb, learner = MODULES[module]
    base = f"/operations/{school_id}/{module}"
    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            _ensure(cur)
            cur.execute("""SELECT i.id, i.name, i.total, i.total - COALESCE(SUM(r.qty) FILTER (WHERE r.closed_at IS NULL), 0) AS free
                FROM ops_items i LEFT JOIN ops_records r ON r.item_id = i.id
                WHERE i.school_id = %s AND i.module = %s GROUP BY i.id ORDER BY i.name;""", (school_id, module))
            items = cur.fetchall()
            cur.execute("""SELECT r.id, r.person, r.qty, r.due, r.created_at, i.name, (r.due < CURRENT_DATE) AS late
                FROM ops_records r JOIN ops_items i ON i.id = r.item_id
                WHERE i.school_id = %s AND i.module = %s AND r.closed_at IS NULL ORDER BY r.due NULLS LAST, r.person;""", (school_id, module))
            active = cur.fetchall()
        conn.commit()
    stock = "".join(f"<tr><td>{esc(i['name'])}</td><td>{i['total']}</td><td><b>{i['free']}</b></td><td>"
                    f'<form method="post" action="{base}/stock"><input type="hidden" name="item_id" value="{i["id"]}">'
                    f'<input name="change" type="number" placeholder="+/-" required style="width:70px"> <button>Adjust</button></form></td></tr>' for i in items)
    rows = "".join(f"<tr><td>{esc(r['person'])}</td><td>{esc(r['name'])} × {r['qty']}</td><td>{r['created_at']:%d %b}"
                   f"{' · due ' + format(r['due'], '%d %b') if r['due'] else ''}{' <b style=color:#b91c1c>LATE</b>' if r['late'] else ''}</td><td>"
                   f'<form method="post" action="{base}/return"><input type="hidden" name="record_id" value="{r["id"]}">'
                   f"<button>{'Return' if module in ('library', 'inventory') else 'Remove'}</button></form></td></tr>" for r in active)
    who = (f'<input name="who" required placeholder="{"Admission number" if learner else "Issued to (person or department)"}">')
    extra = {"library": '<label>Due date<input name="due" type="date" required></label>',
             "inventory": '<input name="qty" type="number" min="1" value="1" required>'}.get(module, "")
    options = "".join(f'<option value="{i["id"]}">{esc(i["name"])} ({i["free"]} free)</option>' for i in items if i["free"] > 0)
    body = f"""<p><b>{esc(msg)}</b></p>
<section><h3>{verb}</h3><form method="post" action="{base}/assign"><select name="item_id" required>{options}</select>{who}{extra}<button>{verb}</button></form></section>
<section><h3>Current ({len(active)})</h3><div class="t"><table><tr><th>Who</th><th>{thing}</th><th>Date</th><th></th></tr>{rows}</table></div></section>
<section><h3>{thing}s</h3><div class="t"><table><tr><th>{thing}</th><th>{number}</th><th>Free</th><th></th></tr>{stock}</table></div>
<form method="post" action="{base}/add"><input name="name" required maxlength="120" placeholder="{thing} name"><input name="total" type="number" min="0" required placeholder="{number}"><button>Add {thing.lower()}</button></form></section>"""
    return _page(title, f"/operations/{school_id}", body)


def _act(request, school_id, module, work):
    """Runs one change for this school, then returns to the module with a message."""
    error = _guard(request, school_id, module)
    if error:
        return error
    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            _ensure(cur)
            message = work(cur)
        conn.commit()
    return RedirectResponse(f"/operations/{school_id}/{module}?msg={message.replace(' ', '+')}", status_code=303)


@router.post("/operations/{school_id}/{module}/add")
def add_item(school_id: int, module: str, request: Request, name: str = Form(...), total: int = Form(...)):
    def work(cur):
        cur.execute("INSERT INTO ops_items (school_id, module, name, total) VALUES (%s, %s, %s, %s);",
                    (school_id, module, name.strip()[:120], max(0, min(total, 1_000_000))))
        return "Added"
    return _act(request, school_id, module, work)


def _locked_item(cur, school_id, module, item_id):
    # Locked so two people cannot give out the last one at the same moment.
    cur.execute("SELECT id, total FROM ops_items WHERE id = %s AND school_id = %s AND module = %s FOR UPDATE;", (item_id, school_id, module))
    item = cur.fetchone()
    if not item:
        return None, 0
    cur.execute("SELECT COALESCE(SUM(qty), 0) AS used FROM ops_records WHERE item_id = %s AND closed_at IS NULL;", (item_id,))
    return item, item["total"] - cur.fetchone()["used"]


@router.post("/operations/{school_id}/{module}/stock")
def adjust(school_id: int, module: str, request: Request, item_id: int = Form(...), change: int = Form(...)):
    def work(cur):
        item, free = _locked_item(cur, school_id, module, item_id)
        if not item or free + change < 0 or item["total"] + change > 1_000_000:
            return "Not changed: check the number"
        cur.execute("UPDATE ops_items SET total = total + %s WHERE id = %s;", (change, item_id))
        return "Updated"
    return _act(request, school_id, module, work)


@router.post("/operations/{school_id}/{module}/assign")
def assign(school_id: int, module: str, request: Request, item_id: int = Form(...), who: str = Form(...),
           qty: int = Form(1), due: str = Form("")):
    def work(cur):
        item, free = _locked_item(cur, school_id, module, item_id)
        count = qty if module == "inventory" else 1
        if not item or count < 1 or count > free:
            return "Not enough available"
        student_id, person = None, who.strip()[:120]
        if MODULES[module][4]:
            cur.execute("""SELECT id, first_name, last_name, admission_number FROM students
                WHERE school_id = %s AND admission_number = %s AND (status IS NULL OR status != 'GRADUATED') FOR UPDATE;""", (school_id, person))
            s = cur.fetchone()
            if not s:
                return "No learner with that admission number"
            student_id, person = s["id"], f"{s['first_name']} {s['last_name']} ({s['admission_number']})"
            if module != "library":
                cur.execute("""SELECT 1 FROM ops_records r JOIN ops_items i ON i.id = r.item_id
                    WHERE r.student_id = %s AND i.module = %s AND r.closed_at IS NULL;""", (student_id, module))
                if cur.fetchone():
                    return "That learner already has a place. Remove it first"
        cur.execute("INSERT INTO ops_records (item_id, student_id, person, qty, due) VALUES (%s, %s, %s, %s, NULLIF(%s, '')::date);",
                    (item_id, student_id, person, count, due if module == "library" else ""))
        return "Saved"
    return _act(request, school_id, module, work)


@router.post("/operations/{school_id}/{module}/return")
def give_back(school_id: int, module: str, request: Request, record_id: int = Form(...)):
    def work(cur):
        cur.execute("""UPDATE ops_records r SET closed_at = NOW() FROM ops_items i
            WHERE r.id = %s AND i.id = r.item_id AND i.school_id = %s AND i.module = %s AND r.closed_at IS NULL;""", (record_id, school_id, module))
        return "Done" if cur.rowcount else "Nothing changed"
    return _act(request, school_id, module, work)
