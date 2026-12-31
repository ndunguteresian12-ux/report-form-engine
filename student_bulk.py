"""Mass registration of learners, typed or pasted from Excel. School admins only."""
import re
from datetime import date, datetime

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse
from psycopg2.extras import RealDictCursor

from shared import get_db_connection, require_admin_session, get_current_session_user, esc

router = APIRouter()
PHONE = re.compile(r"^(?:\+?254|0)?([17]\d{8})$")


def _guard(request, school_id):
    error = require_admin_session(request, school_id)
    if error:
        return error
    if (get_current_session_user(request) or {}).get("role") not in ("admin", "admin_pro", "superadmin"):
        return HTMLResponse("Only a school admin can register learners.", status_code=403)
    return None


def _classes(cur, school_id):
    cur.execute("ALTER TABLE students ADD COLUMN IF NOT EXISTS date_of_birth DATE;")
    cur.execute("SELECT school_type FROM schools WHERE id = %s;", (school_id,))
    senior = (cur.fetchone() or {}).get("school_type") == "senior_school"
    cur.execute("SELECT id, grade_name, education_level FROM classes WHERE (education_level = 'Senior School') = %s ORDER BY id;", (senior,))
    return cur.fetchall()


def _phone(value):
    value = re.sub(r"[\s-]", "", value or "")
    if not value:
        return None
    m = PHONE.match(value)
    if not m:
        raise ValueError(f"phone {value} is not valid")
    return "0" + m[1]


def _birthday(value):
    value = (value or "").strip()
    if not value:
        return None
    for fmt in ("%d/%m/%Y", "%Y-%m-%d", "%d-%m-%Y"):   # day first, as written in Kenya
        try:
            born = datetime.strptime(value, fmt).date()
        except ValueError:
            continue
        if date(1990, 1, 1) <= born <= date.today():
            return born
    raise ValueError("date of birth should be day/month/year, e.g. 05/03/2015")


def _save(cur, school_id, classes, row):
    """Adds one learner or raises ValueError saying what is wrong."""
    adm, name, grade, stream, mother, father, dob = [(v or "").strip() for v in row]
    words = name.split()
    if not adm or len(words) < 2:
        raise ValueError("needs an admission number and at least two names")
    wanted = re.sub(r"\s", "", grade).lower()
    found = [c for c in classes if wanted in (re.sub(r"\s", "", c["grade_name"]).lower(), c["grade_name"].split()[-1].lower())]
    if len(found) != 1:
        raise ValueError(f"grade '{grade}' is not recognised")
    cls = found[0]
    phones, born = (_phone(mother), _phone(father)), _birthday(dob)
    if cls["education_level"] == "Senior School":
        from senior_school_routes import resolve_senior_stream_for_save
        with cur.connection.cursor() as plain:
            stream = resolve_senior_stream_for_save(plain, school_id, cls["grade_name"], stream)
    else:
        stream = stream.upper()[:50] or "SINGLE STREAM"
    cur.execute("""INSERT INTO students (school_id, admission_number, first_name, middle_name, last_name, class_id, stream,
        education_level, status, mother_phone, father_phone, date_of_birth) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,'ACTIVE',%s,%s,%s)
        ON CONFLICT (school_id, admission_number) DO NOTHING;""",
        (school_id, adm[:100], words[0][:100], " ".join(words[1:-1])[:100] or None, words[-1][:100], cls["id"], stream,
         cls["education_level"], *phones, born))
    if not cur.rowcount:
        raise ValueError(f"admission number {adm} is already registered")


HEADS = ("Admission No.", "Full name", "Grade", "Stream", "Mother's phone", "Father's phone", "Date of birth")


def _page(school_id, classes, rows, note):
    rows = rows + [[""] * 7 for _ in range(max(10 - len(rows), 3))]
    body = "".join("<tr>" + "".join(f'<td><input name="c{i}" value="{esc(v)}"{" list=grades" if i == 2 else ""}></td>' for i, v in enumerate(r)) + "</tr>" for r in rows)
    grades = "".join(f'<option value="{esc(c["grade_name"])}">' for c in classes)
    return HTMLResponse(f"""<!DOCTYPE html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Elimu Hub | Mass registration</title><style>body{{font-family:system-ui,Arial,sans-serif;background:#f1f5f9;margin:0;padding:12px;font-size:14px}}
.t{{overflow-x:auto;background:#fff;border:1px solid #cbd5e1;border-radius:10px}} table{{border-collapse:collapse;width:100%;min-width:900px}}
th{{background:#064e3b;color:#fff;padding:8px;text-align:left}} td{{border:1px solid #e2e8f0}} input{{width:100%;box-sizing:border-box;border:0;padding:9px;font-size:14px}}
button{{padding:10px 18px;border:0;border-radius:8px;background:#047857;color:#fff;font-weight:700;margin:10px 6px 0 0}}</style></head><body>
<a href="/admin/students/roster/{school_id}">← Back to student registry</a><h1>Mass registration</h1>{note}
<p>Type below, or copy the columns in Excel <b>in this order</b> and paste into the first empty box. Phones and date of birth are optional.</p>
<form method="post" onsubmit="this.querySelector('button[type=submit]').disabled=true"><div class="t"><table id="grid"><thead><tr>{''.join(f'<th>{h}</th>' for h in HEADS)}</tr></thead><tbody>{body}</tbody></table></div>
<button type="button" id="more">Add 10 rows</button><button type="submit">Register learners</button></form><datalist id="grades">{grades}</datalist>
<script>const tb=document.querySelector('#grid tbody');
const addRow=()=>{{const r=tb.rows[tb.rows.length-1].cloneNode(true);r.querySelectorAll('input').forEach(i=>i.value='');tb.appendChild(r)}};
document.getElementById('more').onclick=()=>{{for(let i=0;i<10;i++)addRow()}};
tb.addEventListener('paste',e=>{{const text=e.clipboardData.getData('text');if(!/[\\t\\n]/.test(text))return;e.preventDefault();
const row=e.target.closest('tr').sectionRowIndex, col=e.target.closest('td').cellIndex;
text.replace(/\\r/g,'').replace(/\\n+$/,'').split('\\n').forEach((line,y)=>{{while(tb.rows.length<=row+y)addRow();
line.split('\\t').forEach((v,x)=>{{const c=tb.rows[row+y].cells[col+x];if(c)c.querySelector('input').value=v.trim()}})}})}});</script></body></html>""")


@router.get("/admin/students/mass-register/{school_id}")
def form(school_id: int, request: Request):
    error = _guard(request, school_id)
    if error:
        return error
    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            classes = _classes(cur, school_id)
        conn.commit()
    return _page(school_id, classes, [], "")


@router.post("/admin/students/mass-register/{school_id}")
async def register(school_id: int, request: Request):
    error = _guard(request, school_id)
    if error:
        return error
    data = await request.form(max_fields=4000)
    columns = [data.getlist(f"c{i}") for i in range(7)]
    rows = [list(r) for r in zip(*columns) if any(str(v).strip() for v in r)][:500]
    saved, failed, problems = 0, [], []
    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            classes = _classes(cur, school_id)
            conn.commit()
            for number, row in enumerate(rows, 1):
                cur.execute("SAVEPOINT learner;")  # one bad row never undoes the others
                try:
                    _save(cur, school_id, classes, row)
                    cur.execute("RELEASE SAVEPOINT learner;")
                    saved += 1
                except Exception as exc:
                    cur.execute("ROLLBACK TO SAVEPOINT learner;")
                    reason = getattr(exc, "detail", None) or (str(exc) if isinstance(exc, ValueError) else "could not be saved")
                    failed.append(row)
                    problems.append(f"<li>{esc(row[1] or row[0] or f'Row {number}')}: {esc(reason)}</li>")
        conn.commit()
    note = f'<p style="color:#047857"><b>{saved} learner(s) registered.</b></p>'
    if failed:
        note += f'<div style="color:#b91c1c"><b>{len(failed)} not saved. They are still below; correct them and register again.</b><ul>{"".join(problems)}</ul></div>'
    return _page(school_id, classes, failed, note)
