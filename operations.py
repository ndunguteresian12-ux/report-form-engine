"""Operations: library, transport, boarding and inventory. School admins only."""
import csv
import io

from fastapi import APIRouter, Request, Form, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from psycopg2.extras import RealDictCursor, Json

from shared import get_db_connection, require_admin_session, get_current_session_user, esc
from ops_billing import charge

router = APIRouter()
# title, thing, what its number means, what you do with it, needs a learner
MODULES = {
    "library": ("Library", "Book", "Copies", "Lend", True),
    "transport": ("Transport", "Route", "Seats", "Assign", True),
    "boarding": ("Boarding", "Dormitory", "Beds", "Allocate", True),
    "inventory": ("Inventory", "Item", "Quantity in stock", "Issue", False),
}


# Extra details kept for each book, route, dormitory or item.
FIELDS = {"library": ("Author", "ISBN or book number", "Subject", "Shelf"),
          "transport": ("Vehicle registration", "Driver", "Driver phone", "Pick-up points", "Fee per term"),
          "boarding": ("House parent", "Phone", "Boys or girls", "Fee per term"),
          "inventory": ("Category", "Unit", "Reorder level", "Store location", "Supplier")}
# What is noted when something is given out.
NOTE = {"library": "Copy number", "transport": "Pick-up point", "boarding": "Bed or cubicle", "inventory": "Purpose"}


def _low(module, item):
    level = str((item["meta"] or {}).get("Reorder level", ""))
    return module == "inventory" and level.isdigit() and item["free"] <= int(level)


def _meta_inputs(module, meta=None):
    return "".join(f'<label>{f}<input name="m{i}" maxlength="120" value="{esc((meta or {}).get(f, ""))}"></label>'
                   for i, f in enumerate(FIELDS[module]))


def _term(cur, school_id):
    """(term, year, library fine per day) from School Settings."""
    cur.execute("ALTER TABLE school_settings ADD COLUMN IF NOT EXISTS library_fine_per_day NUMERIC(8,2) NOT NULL DEFAULT 0;")
    cur.execute("SELECT active_term, active_year, library_fine_per_day FROM school_settings WHERE school_id = %s;", (school_id,))
    r = cur.fetchone()
    return r["active_term"], r["active_year"], float(r["library_fine_per_day"])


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
        ALTER TABLE ops_items ADD COLUMN IF NOT EXISTS meta JSONB NOT NULL DEFAULT '{}';
        ALTER TABLE ops_records ADD COLUMN IF NOT EXISTS note TEXT;
    """)


def _page(title, back, body):
    return HTMLResponse(f"""<!DOCTYPE html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Elimu Hub | {title}</title><style>body{{font-family:system-ui,Arial,sans-serif;background:#f1f5f9;color:#0f172a;margin:0;font-size:14px}}
header{{background:#064e3b;color:#fff;padding:14px}} header a{{color:#a7f3d0;text-decoration:none}} h1{{margin:6px 0 0;font-size:21px}}
main{{max-width:960px;margin:auto;padding:12px}} section,details,a.card{{display:block;background:#fff;border:1px solid #dbe4e0;border-radius:12px;padding:14px;margin-bottom:12px}}
.grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px;margin-bottom:12px}} .grid>*{{margin:0}} .grid b{{display:block;font-size:22px;color:#047857}}
a.card{{color:#0f172a;text-decoration:none;border-top:4px solid #047857}} summary,h3{{font-weight:700;font-size:15px;cursor:pointer;margin:0 0 6px}}
label{{display:block;font-size:12px;color:#475569}} input,select{{display:block;width:100%;box-sizing:border-box;padding:10px;margin:3px 0 8px;border:1px solid #cbd5e1;border-radius:8px}}
button,.btn{{display:inline-block;padding:9px 16px;border:0;border-radius:8px;background:#047857;color:#fff;font-weight:700;text-decoration:none;font-size:13px}}
table{{width:100%;border-collapse:collapse}} td,th{{text-align:left;padding:8px;border-bottom:1px solid #e2e8f0;vertical-align:top}} th{{background:#ecfdf5;font-size:12px}}
.t{{overflow-x:auto}} .bad{{color:#b91c1c;font-weight:700}} td details{{padding:6px;margin:4px 0;min-width:180px}}
@media print{{header a,details,form,.btn,button,.no-print{{display:none!important}} body{{background:#fff}} section{{border:0;padding:0}} header{{background:none;color:#000}}}}</style></head>
<body><header><a href="{back}">← Back</a><h1>{title}</h1></header><main>{body}</main>
<script>document.querySelectorAll('input[data-find]').forEach(b=>b.oninput=()=>{{for(const r of document.querySelectorAll('#'+b.dataset.find+' tbody tr'))
r.hidden=!r.textContent.toLowerCase().includes(b.value.toLowerCase())}})</script></body></html>""")


def _table(key, heads, rows):
    return (f'<input class="no-print" data-find="{key}" placeholder="Search…"><div class="t"><table id="{key}"><thead><tr>'
            + "".join(f"<th>{h}</th>" for h in heads) + "</tr></thead><tbody>" + rows + "</tbody></table></div>")


@router.get("/operations/{school_id}")
def home(school_id: int, request: Request):
    error = _guard(request, school_id)
    if error:
        return error
    kind = school_type(school_id)
    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            _ensure(cur)
            cur.execute("""SELECT i.module, COUNT(DISTINCT i.id) AS items, COUNT(r.id) AS out,
                COUNT(r.id) FILTER (WHERE r.due < CURRENT_DATE) AS late
                FROM ops_items i LEFT JOIN ops_records r ON r.item_id = i.id AND r.closed_at IS NULL
                WHERE i.school_id = %s GROUP BY i.module;""", (school_id,))
            stats = {r["module"]: r for r in cur.fetchall()}
        conn.commit()
    cards = '<div class="grid">' + "".join(
        f'<a class="card" href="/operations/{school_id}/{k}">{v[0]}<b>{stats.get(k, {}).get("out", 0)}</b>'
        f'{v[1].lower()} records open · {stats.get(k, {}).get("items", 0)} registered'
        + (f'<div class="bad">{stats[k]["late"]} overdue</div>' if stats.get(k, {}).get("late") else "") + "</a>"
        for k, v in MODULES.items() if k != TYPES[kind][1]) + "</div>"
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
            cur.execute("""SELECT i.id, i.name, i.total, i.meta, i.total - COALESCE(SUM(r.qty) FILTER (WHERE r.closed_at IS NULL), 0) AS free
                FROM ops_items i LEFT JOIN ops_records r ON r.item_id = i.id
                WHERE i.school_id = %s AND i.module = %s GROUP BY i.id ORDER BY i.name;""", (school_id, module))
            items = cur.fetchall()
            records = _records(cur, school_id, module)
            learners = []
            if learner:
                cur.execute("""SELECT admission_number, first_name, last_name FROM students
                    WHERE school_id = %s AND (status IS NULL OR status != 'GRADUATED') ORDER BY admission_number;""", (school_id,))
                learners = cur.fetchall()
        conn.commit()
    active = [r for r in records if not r["closed_at"]]
    late = sum(1 for r in active if r["late"])
    back_word = "Return" if module in ("library", "inventory") else "Remove"
    tiles = [(f"{thing}s", len(items)), (number, sum(i["total"] for i in items)), ("Free", sum(i["free"] for i in items)),
             ("Overdue" if module == "library" else "Low stock" if module == "inventory" else "Full",
              late if module == "library" else sum(1 for i in items if (_low(module, i) if module == "inventory" else i["free"] == 0)))]
    stats = '<div class="grid">' + "".join(f"<section>{k}<b>{v}</b></section>" for k, v in tiles) + "</div>"
    stock = "".join(
        f"<tr><td><b>{esc(i['name'])}</b><br><small>{' · '.join(esc(f'{k}: {v}') for k, v in (i['meta'] or {}).items() if v)}</small></td>"
        f"<td>{i['total']}</td><td class='{'bad' if _low(module, i) or i['free'] == 0 else ''}'>{i['free']}</td><td><details><summary>Edit</summary>"
        f'<form method="post" action="{base}/edit"><input type="hidden" name="item_id" value="{i["id"]}"><label>Name<input name="name" required value="{esc(i["name"])}"></label>'
        f'{_meta_inputs(module, i["meta"])}<button>Save</button></form>'
        f'<form method="post" action="{base}/stock"><input type="hidden" name="item_id" value="{i["id"]}"><label>Add (+) or remove (-) {number.lower()}<input name="change" type="number" required></label><button>Adjust</button></form>'
        f'<form method="post" action="{base}/delete" onsubmit="return confirm(\'Delete?\')"><input type="hidden" name="item_id" value="{i["id"]}"><button>Delete</button></form></details></td></tr>'
        for i in items)
    rows = "".join(
        f"<tr><td>{esc(r['person'])}</td><td>{esc(r['name'])}{' × ' + str(r['qty']) if module == 'inventory' else ''}<br><small>{esc(r['note'])}</small></td>"
        f"<td>{r['created_at']:%d %b %Y}{'<br>Due ' + format(r['due'], '%d %b %Y') if r['due'] else ''}{'<br><span class=bad>OVERDUE</span>' if r['late'] else ''}</td>"
        f'<td class="no-print"><form method="post" action="{base}/return"><input type="hidden" name="record_id" value="{r["id"]}"><button>{back_word}</button></form></td></tr>' for r in active)
    history = "".join(f"<tr><td>{esc(r['person'])}</td><td>{esc(r['name'])}</td><td>{r['created_at']:%d %b %Y}</td><td>{r['closed_at']:%d %b %Y}</td></tr>"
                      for r in records if r["closed_at"])
    if learner:
        who = ('<label>Learner (type a name or admission number)<input name="who" list="learners" required autocomplete="off"></label><datalist id="learners">'
               + "".join(f'<option value="{esc(s["admission_number"])}">{esc(s["first_name"])} {esc(s["last_name"])}</option>' for s in learners) + "</datalist>")
    else:
        who = '<label>Issued to (person or department)<input name="who" required></label>'
    extra = {"library": '<label>Due date<input name="due" type="date" required></label>',
             "inventory": '<label>Quantity<input name="qty" type="number" min="1" value="1" required></label>'}.get(module, "")
    options = "".join(f'<option value="{i["id"]}">{esc(i["name"])} ({i["free"]} free)</option>' for i in items if i["free"] > 0)
    money = ""
    if module in ("transport", "boarding"):
        money = (f'<section class="no-print"><h3>Bill this term</h3><p>Adds each {thing.lower()}\'s “Fee per term” to its learners\' balances, once per term.</p>'
                 f'<form method="post" action="{base}/bill" onsubmit="return confirm(\'Add these fees to learners balances?\')"><button>Bill learners</button></form></section>')
    elif module == "library":
        with get_db_connection() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                rate = _term(cur, school_id)[2]
            conn.commit()
        money = (f'<details class="no-print"><summary>Late fine: KES {rate:,.0f} a day</summary><form method="post" action="{base}/fine">'
                 f'<label>KES per day late (0 = no fines)<input name="rate" type="number" min="0" max="1000" value="{rate:.0f}"></label><button>Save</button></form></details>')
    if module == "library":
        money = f'<p><a class="btn" href="{base}/desk">📚 Library desk: scan, copies, stocktake, labels</a></p>' + money
    elif module == "inventory":
        money = (f'<p><a class="btn" href="/operations/{school_id}/inventory/stores">📦 Deliveries, maintenance, reorder list</a> '
                 f'<a class="btn" href="/operations/{school_id}/inventory/requests">Requisitions</a></p>')
    body = f"""<p><b>{esc(msg)}</b></p>{stats}{money}
<details open><summary>{verb}</summary><form method="post" action="{base}/assign"><label>{thing}<select name="item_id" required>{options}</select></label>{who}{extra}
<label>{NOTE[module]}<input name="note" maxlength="120"></label><button>{verb}</button></form></details>
<details><summary>Register a new {thing.lower()}</summary><form method="post" action="{base}/add"><label>{thing} name<input name="name" required maxlength="120"></label>
<label>{number}<input name="total" type="number" min="0" required></label>{_meta_inputs(module)}<button>Save {thing.lower()}</button></form></details>
<section><h3>Current register ({len(active)})</h3><p class="no-print"><button onclick="window.print()">Print register</button> <a class="btn" href="{base}/export">Download for Excel</a></p>
{_table("now", ("Name", thing, "Date", ""), rows)}</section>
<section class="no-print"><h3>{thing}s</h3>{_table("stock", (thing, number, "Free", ""), stock)}</section>
<details><summary>History (returned or removed)</summary>{_table("past", ("Name", thing, "From", "To"), history)}</details>"""
    return _page(title, f"/operations/{school_id}", body)


def _records(cur, school_id, module):
    cur.execute("""SELECT r.id, r.person, r.qty, r.note, r.due, r.created_at, r.closed_at, i.name,
        (r.closed_at IS NULL AND r.due < CURRENT_DATE) AS late FROM ops_records r JOIN ops_items i ON i.id = r.item_id
        WHERE i.school_id = %s AND i.module = %s ORDER BY r.closed_at DESC NULLS FIRST, i.name, r.person LIMIT 3000;""", (school_id, module))
    return cur.fetchall()


@router.get("/operations/{school_id}/{module}/export")
def export(school_id: int, module: str, request: Request):
    error = _guard(request, school_id, module)
    if error:
        return error
    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            _ensure(cur)
            records = _records(cur, school_id, module)
        conn.commit()
    safe = lambda v: "'" + str(v) if str(v).startswith(("=", "+", "-", "@")) else ("" if v is None else v)
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["Name", MODULES[module][1], "Quantity", NOTE[module], "Date", "Due", "Closed"])
    for r in records:
        writer.writerow([safe(r[k]) for k in ("person", "name", "qty", "note", "created_at", "due", "closed_at")])
    return Response("\ufeff" + out.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": f"attachment; filename={module}.csv"})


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


async def _meta(request, module):
    form = await request.form()
    return {f: str(form.get(f"m{i}", "")).strip()[:120] for i, f in enumerate(FIELDS.get(module, ()))}


@router.post("/operations/{school_id}/{module}/edit")
async def edit_item(school_id: int, module: str, request: Request, item_id: int = Form(...), name: str = Form(...)):
    meta = await _meta(request, module)

    def work(cur):
        cur.execute("UPDATE ops_items SET name = %s, meta = %s WHERE id = %s AND school_id = %s AND module = %s;",
                    (name.strip()[:120], Json(meta), item_id, school_id, module))
        return "Saved" if cur.rowcount else "Nothing changed"
    return _act(request, school_id, module, work)


@router.post("/operations/{school_id}/{module}/delete")
def delete_item(school_id: int, module: str, request: Request, item_id: int = Form(...)):
    def work(cur):
        # Anything with history is kept, so past records are never lost.
        cur.execute("""DELETE FROM ops_items WHERE id = %s AND school_id = %s AND module = %s
            AND NOT EXISTS (SELECT 1 FROM ops_records WHERE item_id = ops_items.id);""", (item_id, school_id, module))
        return "Deleted" if cur.rowcount else "Kept: it has records. Set its number to 0 instead"
    return _act(request, school_id, module, work)


@router.post("/operations/{school_id}/{module}/add")
async def add_item(school_id: int, module: str, request: Request, name: str = Form(...), total: int = Form(...)):
    meta = await _meta(request, module)

    def work(cur):
        cur.execute("INSERT INTO ops_items (school_id, module, name, total, meta) VALUES (%s, %s, %s, %s, %s);",
                    (school_id, module, name.strip()[:120], max(0, min(total, 1_000_000)), Json(meta)))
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
           qty: int = Form(1), due: str = Form(""), note: str = Form("")):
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
        cur.execute("INSERT INTO ops_records (item_id, student_id, person, qty, due, note) VALUES (%s, %s, %s, %s, NULLIF(%s, '')::date, %s);",
                    (item_id, student_id, person, count, due if module == "library" else "", note.strip()[:120]))
        return "Saved"
    return _act(request, school_id, module, work)


@router.post("/operations/{school_id}/{module}/bill")
def bill(school_id: int, module: str, request: Request):
    def work(cur):
        from finance_routes import FINANCE_MODULE_ENABLED
        if module not in ("transport", "boarding") or not FINANCE_MODULE_ENABLED:
            return "Finance is not switched on"
        term, year, _ = _term(cur, school_id)
        cur.execute("""SELECT r.student_id, i.meta->>'Fee per term' AS fee FROM ops_records r JOIN ops_items i ON i.id = r.item_id
            WHERE i.school_id = %s AND i.module = %s AND r.closed_at IS NULL AND r.student_id IS NOT NULL;""", (school_id, module))
        billed = skipped = 0
        for row in cur.fetchall():
            fee = (row["fee"] or "").replace(",", "").strip()
            if fee.isdigit() and 0 < int(fee) <= 1_000_000:
                billed += charge(cur, school_id, row["student_id"], module, module, term, year, int(fee))
            else:
                skipped += 1
        return f"Billed {billed} learners for {term} {year}" + (f". {skipped} have no valid fee" if skipped else "")
    return _act(request, school_id, module, work)


@router.post("/operations/{school_id}/{module}/fine")
def set_fine(school_id: int, module: str, request: Request, rate: int = Form(...)):
    def work(cur):
        _term(cur, school_id)
        cur.execute("UPDATE school_settings SET library_fine_per_day = %s WHERE school_id = %s;", (max(0, min(rate, 1000)), school_id))
        return "Saved"
    return _act(request, school_id, module, work)


@router.post("/operations/{school_id}/{module}/return")
def give_back(school_id: int, module: str, request: Request, record_id: int = Form(...)):
    def work(cur):
        cur.execute("""UPDATE ops_records r SET closed_at = NOW() FROM ops_items i
            WHERE r.id = %s AND i.id = r.item_id AND i.school_id = %s AND i.module = %s AND r.closed_at IS NULL
            RETURNING r.student_id, GREATEST(CURRENT_DATE - r.due, 0) AS days;""", (record_id, school_id, module))
        row = cur.fetchone()
        if not row:
            return "Nothing changed"
        if module == "library" and row["days"] and row["student_id"]:
            from finance_routes import FINANCE_MODULE_ENABLED
            term, year, rate = _term(cur, school_id)
            fine = int(rate * row["days"])
            if fine and FINANCE_MODULE_ENABLED:
                charge(cur, school_id, row["student_id"], "fine", f"fine:{record_id}", term, year, fine)
                return f"Returned. Fine of KES {fine} added to fees"
            if fine:
                return f"Returned. Collect a fine of KES {fine}"
        return "Done"
    return _act(request, school_id, module, work)
