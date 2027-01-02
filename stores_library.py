"""Library desk, copy tracking, stocktaking, requisitions, deliveries and maintenance.
Builds on ops_items / ops_records, so the existing Operations pages stay correct."""
import csv
import io

from fastapi import APIRouter, Request, Form
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from psycopg2.extras import RealDictCursor

import operations as ops
from ops_billing import charge
from shared import get_db_connection, require_school_session, get_current_session_user, esc

router = APIRouter(prefix="/operations/{school_id}")
STATUSES = ("Available", "Reserved", "Damaged", "Under Repair", "Lost")
OUT = ("Damaged", "Under Repair", "Lost")  # not on the shelf, so not counted in stock
LIMIT, DAYS = 3, 14  # books per learner, loan length


def _run(work):
    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            ops._ensure(cur)
            cur.execute("""
              CREATE TABLE IF NOT EXISTS ops_copies (id SERIAL PRIMARY KEY, school_id INTEGER NOT NULL,
                item_id INTEGER NOT NULL REFERENCES ops_items(id) ON DELETE CASCADE, code TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'Available', holder TEXT, UNIQUE (school_id, code));
              CREATE TABLE IF NOT EXISTS ops_requests (id SERIAL PRIMARY KEY, school_id INTEGER NOT NULL,
                item_id INTEGER NOT NULL REFERENCES ops_items(id) ON DELETE CASCADE, qty INTEGER NOT NULL,
                department TEXT, reason TEXT, requested_by TEXT, requester_id INTEGER, status TEXT NOT NULL DEFAULT 'Pending',
                decided_by TEXT, collected_by TEXT, created_at TIMESTAMP DEFAULT NOW(), decided_at TIMESTAMP);
              CREATE TABLE IF NOT EXISTS ops_log (id SERIAL PRIMARY KEY, school_id INTEGER NOT NULL,
                item_id INTEGER NOT NULL REFERENCES ops_items(id) ON DELETE CASCADE, kind TEXT NOT NULL,
                party TEXT, qty INTEGER, amount NUMERIC(12,2), note TEXT, next_due DATE, by_name TEXT,
                created_at TIMESTAMP DEFAULT NOW());""")
            result = work(cur)
        conn.commit()
    return result


def _back(school_id, path, msg):
    from urllib.parse import quote
    return RedirectResponse(f"/operations/{school_id}/{path}?msg={quote(msg)}", status_code=303)


def _name(request):
    user = get_current_session_user(request) or {}
    return user.get("full_name") or user.get("email") or "Unknown"


def _field(label, name, extra="", kind="text"):
    return f'<label>{label}<input name="{name}" type="{kind}" {extra}></label>'


def _items(cur, school_id, module):
    cur.execute("SELECT id, name, total, meta FROM ops_items WHERE school_id=%s AND module=%s ORDER BY name;",
                (school_id, module))
    return cur.fetchall()


def _select(items):
    return ('<label>Item<select name="item_id" required>' + "".join(
        f'<option value="{i["id"]}">{esc(i["name"])}</option>' for i in items) + "</select></label>")


SCAN = """<button type="button" class="scan" data-for="{0}">📷 Scan</button>"""
SCRIPT = """<video id="cam" playsinline hidden style="width:100%;border-radius:10px"></video><script>
document.querySelectorAll('.scan').forEach(function(b){b.onclick=async function(){
 if(!('BarcodeDetector' in window)){alert('This phone cannot scan in the browser. Type the number or use a USB scanner.');return}
 var v=document.getElementById('cam'),s;try{s=await navigator.mediaDevices.getUserMedia({video:{facingMode:'environment'}})}catch(e){alert('Allow the camera to scan.');return}
 v.srcObject=s;v.hidden=false;await v.play();var d=new BarcodeDetector(),end=Date.now()+20000;
 (async function look(){var f=await d.detect(v).catch(function(){return[]});
  if(f.length||Date.now()>end){s.getTracks().forEach(function(t){t.stop()});v.hidden=true;
   if(f.length){var el=document.getElementById(b.dataset.for);el.value=el.tagName==='TEXTAREA'?(el.value?el.value+'\\n':'')+f[0].rawValue:f[0].rawValue;el.dispatchEvent(new Event('input'))}}
  else requestAnimationFrame(look)})()}});
var t=document.getElementById('codes');if(t){var k='ehStock'+location.pathname;t.value=localStorage.getItem(k)||'';t.oninput=function(){localStorage.setItem(k,t.value)}}
</script>"""


@router.get("/library/desk")
def desk(school_id: int, request: Request, msg: str = ""):
    error = ops._guard(request, school_id, "library")
    if error:
        return error

    def work(cur):
        cur.execute("""SELECT c.code, c.status, i.name, r.person, r.due, (r.due < CURRENT_DATE) AS late
            FROM ops_copies c JOIN ops_items i ON i.id=c.item_id
            LEFT JOIN ops_records r ON r.item_id=c.item_id AND r.note=c.code AND r.closed_at IS NULL
            WHERE c.school_id=%s AND i.module='library' ORDER BY i.name, c.code LIMIT 5000;""", (school_id,))
        return _items(cur, school_id, "library"), cur.fetchall()
    books, copies = _run(work)
    base = f"/operations/{school_id}/library"
    rows = "".join(
        f"<tr><td>{esc(c['code'])}</td><td>{esc(c['name'])}</td><td class='{'bad' if c['late'] or c['status'] in OUT else ''}'>"
        f"{'Borrowed: ' + esc(c['person']) + (' (OVERDUE)' if c['late'] else '') if c['person'] else esc(c['status'])}</td></tr>" for c in copies)
    body = f"""<p><b>{esc(msg)}</b></p>
<section><h3>Issue or return</h3><form method="post" action="{base}/desk">{_field('Book number (scan or type)', 'code', 'id="code" required autofocus')}{SCAN.format('code')}
{_field('Learner admission number (leave empty to return)', 'who')}<button>Go</button></form></section>
<details><summary>Add numbered copies</summary><form method="post" action="{base}/copies">{_select(books)}
{_field('First book number, e.g. LIB-0001', 'first', 'required maxlength="30"')}{_field('How many', 'count', 'value="1" min="1" max="200" required', 'number')}<button>Add copies</button></form></details>
<details><summary>Mark a copy damaged, lost or reserved</summary><form method="post" action="{base}/status">{_field('Book number', 'code', 'id="code2" required')}{SCAN.format('code2')}
<label>Status<select name="status">{''.join(f'<option>{s}</option>' for s in STATUSES)}</select></label>
{_field('Replacement charge in KES (lost or damaged, optional)', 'fee', 'min="0" max="100000"', 'number')}<button>Save</button></form></details>
<details><summary>Stocktake</summary><form method="post" action="{base}/stocktake"><label>Scan every book on the shelves, one number per line<textarea name="codes" id="codes" rows="8" style="width:100%"></textarea></label>{SCAN.format('codes')} <button>Compare</button></form></details>
<p><a class="btn" href="{base}/labels">Print barcode labels</a></p>
<section><h3>Copies ({len(copies)})</h3>{ops._table('copies', ('Number', 'Book', 'Status'), rows)}</section>{SCRIPT}"""
    return ops._page("Library desk", base, body)


@router.post("/library/desk")
def circulate(school_id: int, request: Request, code: str = Form(...), who: str = Form("")):
    error = ops._guard(request, school_id, "library")
    if error:
        return error
    code, who = code.strip()[:30], who.strip()[:40]

    def find(cur):
        cur.execute("""SELECT c.*, i.name, r.id AS loan FROM ops_copies c JOIN ops_items i ON i.id=c.item_id
            LEFT JOIN ops_records r ON r.item_id=c.item_id AND r.note=c.code AND r.closed_at IS NULL
            WHERE c.school_id=%s AND c.code=%s FOR UPDATE OF c;""", (school_id, code))
        copy = cur.fetchone()
        if not copy:
            return "No book has that number", None
        if copy["loan"]:
            return ("Already borrowed. Return it first", None) if who else ("", copy["loan"])
        if not who:
            return "To issue, enter the learner's admission number", None
        if copy["status"] != "Available":
            return f"This copy is marked {copy['status']}", None
        cur.execute("""SELECT id, first_name, last_name, admission_number FROM students WHERE school_id=%s
            AND admission_number=%s AND (status IS NULL OR status != 'GRADUATED') FOR UPDATE;""", (school_id, who))
        s = cur.fetchone()
        if not s:
            return "No learner with that admission number", None
        cur.execute("""SELECT COUNT(*) AS n, COUNT(*) FILTER (WHERE r.due < CURRENT_DATE) AS late FROM ops_records r
            JOIN ops_items i ON i.id=r.item_id WHERE r.student_id=%s AND i.module='library' AND r.closed_at IS NULL;""", (s["id"],))
        held = cur.fetchone()
        if held["late"] or held["n"] >= LIMIT:
            return "Not issued: the learner has an overdue book or the maximum number", None
        item, free = ops._locked_item(cur, school_id, "library", copy["item_id"])
        if free < 1:
            return "Not issued: the register shows no free copy. Return the older loan first", None
        cur.execute("""INSERT INTO ops_records (item_id, student_id, person, qty, due, note)
            VALUES (%s,%s,%s,1,CURRENT_DATE + %s,%s);""",
                    (copy["item_id"], s["id"], f"{s['first_name']} {s['last_name']} ({s['admission_number']})", DAYS, code))
        return f"Issued {copy['name']} to {s['first_name']} for {DAYS} days", None
    msg, loan = _run(find)
    if loan:  # the existing return handles fines exactly as before
        ops.give_back(school_id, "library", request, loan)
        msg = f"Returned {code}. Any late fine follows your library fine setting"
    return _back(school_id, "library/desk", msg)


@router.post("/library/copies")
def add_copies(school_id: int, request: Request, item_id: int = Form(...), first: str = Form(...), count: int = Form(1)):
    error = ops._guard(request, school_id, "library")
    if error:
        return error
    import re
    m = re.match(r"^(.*?)(\d+)$", first.strip()[:30])
    if not m or not 1 <= count <= 200:
        return _back(school_id, "library/desk", "The first book number must end in digits")

    def work(cur):
        item, _ = ops._locked_item(cur, school_id, "library", item_id)
        if not item:
            return "Book not found"
        added = 0
        for n in range(int(m[2]), int(m[2]) + count):
            cur.execute("INSERT INTO ops_copies (school_id,item_id,code) VALUES (%s,%s,%s) ON CONFLICT DO NOTHING;",
                        (school_id, item_id, f"{m[1]}{n:0{len(m[2])}d}"))
            added += cur.rowcount
        cur.execute("""UPDATE ops_items SET total = GREATEST(total, (SELECT COUNT(*) FROM ops_copies WHERE item_id=%s
            AND status NOT IN %s)) WHERE id=%s;""", (item_id, OUT, item_id))
        return f"Added {added} copies. {count - added} numbers were already in use"
    return _back(school_id, "library/desk", _run(work))


@router.post("/library/status")
def set_status(school_id: int, request: Request, code: str = Form(...), status: str = Form(...), fee: str = Form("")):
    error = ops._guard(request, school_id, "library")
    if error:
        return error

    def work(cur):
        cur.execute("SELECT * FROM ops_copies WHERE school_id=%s AND code=%s FOR UPDATE;", (school_id, code.strip()))
        c = cur.fetchone()
        if not c or status not in STATUSES:
            return "No book has that number"
        cur.execute("""SELECT id, student_id FROM ops_records WHERE item_id=%s AND note=%s AND closed_at IS NULL;""",
                    (c["item_id"], c["code"]))
        loan, note = cur.fetchone(), ""
        if loan and status not in OUT:
            return "This copy is borrowed. Return it first"
        change = int(c["status"] in OUT) - int(status in OUT)
        cur.execute("UPDATE ops_copies SET status=%s WHERE id=%s;", (status, c["id"]))
        cur.execute("UPDATE ops_items SET total = GREATEST(total + %s, 0) WHERE id=%s;", (change, c["item_id"]))
        if loan:
            cur.execute("UPDATE ops_records SET closed_at=NOW() WHERE id=%s;", (loan["id"],))
            if fee.isdigit() and 0 < int(fee) <= 100000 and loan["student_id"]:
                from finance_routes import FINANCE_MODULE_ENABLED
                term, year, _ = ops._term(cur, school_id)
                if FINANCE_MODULE_ENABLED:
                    charge(cur, school_id, loan["student_id"], "fine", f"lost:{loan['id']}", term, year, int(fee))
                    note = f". KES {fee} added to fees"
                else:
                    note = f". Collect KES {fee}"
        return f"{c['code']} marked {status}{note}"
    return _back(school_id, "library/desk", _run(work))


@router.post("/library/stocktake")
def stocktake(school_id: int, request: Request, codes: str = Form("")):
    error = ops._guard(request, school_id, "library")
    if error:
        return error
    seen = {c.strip() for c in codes[:200000].splitlines() if c.strip()}

    def work(cur):
        cur.execute("""SELECT c.code, c.status, i.name, r.id AS loan FROM ops_copies c JOIN ops_items i ON i.id=c.item_id
            LEFT JOIN ops_records r ON r.item_id=c.item_id AND r.note=c.code AND r.closed_at IS NULL
            WHERE c.school_id=%s ORDER BY i.name, c.code;""", (school_id,))
        return cur.fetchall()
    copies = _run(work)
    found = [("Missing from shelf", c["code"], c["name"]) for c in copies
             if c["code"] not in seen and not c["loan"] and c["status"] in ("Available", "Reserved")]
    found += [("On shelf but recorded " + ("borrowed" if c["loan"] else c["status"]), c["code"], c["name"])
              for c in copies if c["code"] in seen and (c["loan"] or c["status"] == "Lost")]
    found += [("Unknown number", x, "") for x in sorted(seen - {c["code"] for c in copies})]
    rows = "".join(f"<tr><td>{esc(a)}</td><td>{esc(b)}</td><td>{esc(c)}</td></tr>" for a, b, c in found)
    return ops._page("Stocktake result", f"/operations/{school_id}/library/desk",
                     f'<section><p>{len(seen)} scanned, {len(found)} to check.</p><button onclick="window.print()">Print</button>'
                     + ops._table("st", ("Finding", "Number", "Book"), rows) + "</section>")


@router.get("/library/labels")
def labels(school_id: int, request: Request):
    error = ops._guard(request, school_id, "library")
    if error:
        return error
    try:
        from reportlab.graphics.barcode import code128
        from reportlab.lib.pagesizes import A4
        from reportlab.pdfgen import canvas
    except ImportError:
        return _back(school_id, "library/desk", "Labels need the reportlab package")

    def work(cur):
        cur.execute("""SELECT c.code, i.name FROM ops_copies c JOIN ops_items i ON i.id=c.item_id
            WHERE c.school_id=%s ORDER BY c.code LIMIT 2000;""", (school_id,))
        return cur.fetchall()
    out = io.BytesIO()
    pdf = canvas.Canvas(out, pagesize=A4)
    for n, c in enumerate(_run(work)):
        if n and n % 24 == 0:
            pdf.showPage()
        x, y = 30 + (n % 24 % 3) * 180, A4[1] - 100 - (n % 24 // 3) * 98
        bar = code128.Code128(c["code"], barHeight=34, barWidth=0.9)
        bar.drawOn(pdf, x, y + 22)
        pdf.setFont("Helvetica", 9)
        pdf.drawString(x + 10, y + 10, c["code"])
        pdf.drawString(x + 10, y, c["name"].encode("cp1252", "ignore").decode("cp1252")[:30])
    pdf.save()
    return Response(out.getvalue(), media_type="application/pdf",
                    headers={"Content-Disposition": 'attachment; filename="book_labels.pdf"'})


# ---- Stores: requisitions (staff), approvals, deliveries and maintenance ----
@router.get("/inventory/requests")
def requests_page(school_id: int, request: Request, msg: str = ""):
    error = require_school_session(request, school_id)
    if error:
        return error
    user = get_current_session_user(request)
    admin = user["role"] in ("admin", "admin_pro", "superadmin")

    def work(cur):
        cur.execute("""SELECT r.*, i.name FROM ops_requests r JOIN ops_items i ON i.id=r.item_id
            WHERE r.school_id=%s AND (%s OR r.requester_id=%s) ORDER BY (r.status='Pending') DESC, r.id DESC LIMIT 500;""",
                    (school_id, admin, user["id"]))
        return _items(cur, school_id, "inventory"), cur.fetchall()
    items, reqs = _run(work)
    base = f"/operations/{school_id}/inventory/requests"

    def actions(r):
        if not admin or r["status"] != "Pending":
            return ""
        return (f'<form method="post" action="{base}/{r["id"]}">{_field("Collected by", "collected_by", "maxlength=80")}'
                '<button name="action" value="issue">Approve and issue</button> <button name="action" value="reject">Reject</button></form>')
    rows = "".join(
        f"<tr><td>{r['created_at']:%d %b}<br>{esc(r['requested_by'])}<br><small>{esc(r['department'])}</small></td>"
        f"<td>{esc(r['name'])} × {r['qty']}<br><small>{esc(r['reason'])}</small></td>"
        f"<td>{esc(r['status'])}<br><small>{esc(r['decided_by'])} {esc(r['collected_by'])}</small>{actions(r)}</td></tr>" for r in reqs)
    body = f"""<p><b>{esc(msg)}</b></p><details open><summary>Request supplies</summary><form method="post" action="{base}">{_select(items)}
{_field('Quantity', 'qty', 'min="1" value="1" required', 'number')}{_field('Department', 'department', 'maxlength="80" required')}
{_field('Reason', 'reason', 'maxlength="160"')}<button>Send request</button></form></details>
<section>{ops._table('rq', ('Requested', 'Item', 'Status'), rows)}</section>"""
    back = f"/operations/{school_id}/inventory/stores" if admin else f"/staff/dashboard/{school_id}"
    return ops._page("Requisitions", back, body)


@router.post("/inventory/requests")
def new_request(school_id: int, request: Request, item_id: int = Form(...), qty: int = Form(...),
                department: str = Form(...), reason: str = Form("")):
    error = require_school_session(request, school_id)
    if error:
        return error
    user = get_current_session_user(request)

    def work(cur):
        cur.execute("SELECT 1 FROM ops_items WHERE id=%s AND school_id=%s AND module='inventory';", (item_id, school_id))
        if not cur.fetchone() or not 1 <= qty <= 100000:
            return "Check the item and quantity"
        cur.execute("""INSERT INTO ops_requests (school_id,item_id,qty,department,reason,requested_by,requester_id)
            VALUES (%s,%s,%s,%s,%s,%s,%s);""",
                    (school_id, item_id, qty, department.strip()[:80], reason.strip()[:160], _name(request), user["id"]))
        return "Request sent"
    return _back(school_id, "inventory/requests", _run(work))


@router.post("/inventory/requests/{request_id}")
def decide(school_id: int, request_id: int, request: Request, action: str = Form(...), collected_by: str = Form("")):
    error = ops._guard(request, school_id, "inventory")
    if error:
        return error

    def work(cur):
        cur.execute("SELECT * FROM ops_requests WHERE id=%s AND school_id=%s AND status='Pending' FOR UPDATE;",
                    (request_id, school_id))
        r = cur.fetchone()
        if not r:
            return "Already handled"
        status = "Rejected"
        if action == "issue":
            if not collected_by.strip():
                return "Enter who collected the items"
            item, free = ops._locked_item(cur, school_id, "inventory", r["item_id"])
            if r["qty"] > free:
                return "Not enough in stock"
            cur.execute("INSERT INTO ops_records (item_id,person,qty,note) VALUES (%s,%s,%s,%s);",
                        (r["item_id"], f"{collected_by.strip()[:80]} ({r['department']})", r["qty"], f"Requisition {r['id']}"))
            status = "Issued"
        cur.execute("""UPDATE ops_requests SET status=%s, decided_by=%s, collected_by=%s, decided_at=NOW() WHERE id=%s;""",
                    (status, _name(request), collected_by.strip()[:80], request_id))
        return status
    return _back(school_id, "inventory/requests", _run(work))


@router.get("/inventory/stores")
def stores(school_id: int, request: Request, msg: str = ""):
    error = ops._guard(request, school_id, "inventory")
    if error:
        return error

    def work(cur):
        cur.execute("""SELECT l.*, i.name FROM ops_log l JOIN ops_items i ON i.id=l.item_id WHERE l.school_id=%s
            ORDER BY l.id DESC LIMIT 500;""", (school_id,))
        log = cur.fetchall()
        cur.execute("SELECT COUNT(*) AS n FROM ops_requests WHERE school_id=%s AND status='Pending';", (school_id,))
        pending = cur.fetchone()["n"]
        cur.execute("""SELECT COUNT(*) AS n FROM (SELECT DISTINCT ON (item_id) next_due FROM ops_log WHERE school_id=%s
            AND kind='Maintenance' ORDER BY item_id, id DESC) x WHERE next_due <= CURRENT_DATE + 14;""", (school_id,))
        service = cur.fetchone()["n"]
        cur.execute("""SELECT i.id, i.name, i.meta, i.total - COALESCE(SUM(r.qty) FILTER (WHERE r.closed_at IS NULL),0) AS free
            FROM ops_items i LEFT JOIN ops_records r ON r.item_id=i.id WHERE i.school_id=%s AND i.module='inventory'
            GROUP BY i.id ORDER BY i.name;""", (school_id,))
        return log, pending, service, cur.fetchall()
    log, pending, service, items = _run(work)
    base = f"/operations/{school_id}"
    low = [i for i in items if ops._low("inventory", i)]
    lows = "".join(f"<tr><td>{esc(i['name'])}</td><td class='bad'>{i['free']}</td><td>{esc((i['meta'] or {}).get('Supplier'))}</td></tr>" for i in low)
    rows = "".join(
        f"<tr><td>{r['created_at']:%d %b %Y}</td><td>{esc(r['kind'])}<br>{esc(r['name'])}</td><td>{esc(r['party'])} {r['qty'] or ''}<br>"
        f"<small>{esc(r['note'])}</small></td><td>{f'KES {r['amount']:,.0f}' if r['amount'] is not None else ''}"
        f"{'<br>Next: ' + format(r['next_due'], '%d %b %Y') if r['next_due'] else ''}</td></tr>" for r in log)
    body = f"""<p><b>{esc(msg)}</b></p><div class="grid"><a class="card" href="{base}/inventory/requests">Pending requisitions<b>{pending}</b></a>
<a class="card" href="#low">Below reorder level<b>{len(low)}</b></a><a class="card" href="#log">Service due in 14 days<b>{service}</b></a></div>
<details><summary>Receive a delivery</summary><form method="post" action="{base}/inventory/stores/log"><input type="hidden" name="kind" value="Delivery">{_select(items)}
{_field('Supplier', 'party', 'maxlength="80" required')}{_field('Quantity received', 'qty', 'min="1" required', 'number')}
{_field('Total cost, KES', 'amount', 'min="0" step="0.01" required', 'number')}{_field('Delivery note or invoice number', 'note', 'maxlength="160"')}<button>Receive</button></form></details>
<details><summary>Record a repair or service</summary><form method="post" action="{base}/inventory/stores/log"><input type="hidden" name="kind" value="Maintenance">{_select(items)}
{_field('Done by', 'party', 'maxlength="80"')}{_field('What was done', 'note', 'maxlength="160" required')}{_field('Cost, KES', 'amount', 'min="0" step="0.01"', 'number')}
{_field('Next service date', 'next_due', '', 'date')}<button>Save</button></form></details>
<section id="low"><h3>Reorder list</h3>{ops._table('lw', ('Item', 'In stock', 'Supplier'), lows)}</section>
<section id="log"><h3>Deliveries and maintenance</h3><p><a class="btn" href="{base}/inventory/stores/export">Download for Excel</a> <button onclick="window.print()">Print / PDF</button></p>
{ops._table('lg', ('Date', 'What', 'Details', 'Cost'), rows)}</section>"""
    return ops._page("Stores", f"{base}/inventory", body)


@router.post("/inventory/stores/log")
def add_log(school_id: int, request: Request, kind: str = Form(...), item_id: int = Form(...), party: str = Form(""),
            qty: int = Form(None), amount: str = Form(""), note: str = Form(""), next_due: str = Form("")):
    error = ops._guard(request, school_id, "inventory")
    if error:
        return error

    def work(cur):
        item, _ = ops._locked_item(cur, school_id, "inventory", item_id)
        try:
            cost = float(amount) if amount else None
        except ValueError:
            return "Check the cost"
        if not item or kind not in ("Delivery", "Maintenance") or (cost is not None and not 0 <= cost < 1e9):
            return "Check the entry"
        if kind == "Delivery":
            if not qty or not 0 < qty <= 100000:
                return "Check the quantity"
            cur.execute("UPDATE ops_items SET total = total + %s WHERE id=%s;", (qty, item_id))
        cur.execute("""INSERT INTO ops_log (school_id,item_id,kind,party,qty,amount,note,next_due,by_name)
            VALUES (%s,%s,%s,%s,%s,%s,%s,NULLIF(%s,'')::date,%s);""",
                    (school_id, item_id, kind, party.strip()[:80], qty, cost, note.strip()[:160], next_due, _name(request)))
        return "Saved"
    return _back(school_id, "inventory/stores", _run(work))


@router.get("/inventory/stores/export")
def export(school_id: int, request: Request):
    error = ops._guard(request, school_id, "inventory")
    if error:
        return error

    def work(cur):
        cur.execute("""SELECT l.created_at, l.kind, i.name, l.party, l.qty, l.amount, l.note, l.next_due, l.by_name
            FROM ops_log l JOIN ops_items i ON i.id=l.item_id WHERE l.school_id=%s ORDER BY l.id;""", (school_id,))
        return cur.fetchall()
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["Date", "Type", "Item", "Supplier or technician", "Quantity", "Cost", "Note", "Next service", "Entered by"])
    for r in _run(work):
        writer.writerow(["'" + v if isinstance(v, str) and v[:1] in "=+-@" and v else v for v in r.values()])
    return Response("\ufeff" + out.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": "attachment; filename=stores.csv"})


def stores_link(school_id):
    return (f'<p style="margin:8px 0"><a href="/operations/{school_id}/inventory/requests" '
            'style="font:700 13px system-ui;color:#047857">📦 Request supplies</a></p>')
