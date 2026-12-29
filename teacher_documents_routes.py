"""Lesson plans (CBE layout) and records of work, both generated from a scheme
of work. Mounted through schemes_routes, so main.py needs no change."""
import json
import os
import re
from html import escape

from fastapi import APIRouter, Request, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse
from psycopg2.extras import RealDictCursor

from shared import get_db_connection, require_school_session, get_current_session_user
from kiswahili import translate
from schemes_routes import assert_can_edit_scheme_copy, _staff_record

router = APIRouter()
_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "kicd_competencies.json")
with open(_path, encoding="utf-8") as f:
    _COMPETENCIES = json.load(f)


def esc(value):
    return escape(str(value or ""))


def _norm(text):
    return re.sub(r"[^a-z0-9]", "", (text or "").lower())


def _ensure_table(cur):
    # Keyed by week and lesson, not row id, so editing a scheme keeps the record.
    cur.execute("""
        CREATE TABLE IF NOT EXISTS records_of_work (
            copy_id INTEGER NOT NULL REFERENCES scheme_copies(id) ON DELETE CASCADE,
            week TEXT NOT NULL, lesson TEXT NOT NULL, date_taught DATE,
            work_done TEXT, reflection TEXT, PRIMARY KEY (copy_id, week, lesson));
        CREATE TABLE IF NOT EXISTS lesson_plan_edits (
            copy_id INTEGER NOT NULL REFERENCES scheme_copies(id) ON DELETE CASCADE,
            week TEXT NOT NULL, lesson TEXT NOT NULL, field TEXT NOT NULL,
            content TEXT NOT NULL, PRIMARY KEY (copy_id, week, lesson, field));
    """)


def _numbered(rows):
    """Lessons only (breaks and exams have no outcomes). Imported schemes often
    have a blank lesson number: give those the next free one in that week."""
    rows = [r for r in rows if (r["lesson_number"] or "").strip() or (r["learning_outcomes"] or "").strip()]
    used = {_key(r) for r in rows}
    for r in rows:
        week, lesson = _key(r)
        if not lesson:
            n = 1
            while (week, str(n)) in used:
                n += 1
            r["lesson_number"] = str(n)
            used.add((week, str(n)))
    return rows


def _load(request, school_id, copy_id):
    assert_can_edit_scheme_copy(request, school_id, copy_id)
    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            _ensure_table(cur)
            cur.execute("SELECT * FROM scheme_copies WHERE id = %s AND school_id = %s;", (copy_id, school_id))
            copy = cur.fetchone()
            if not copy:
                raise HTTPException(status_code=404, detail="Scheme not found.")
            cur.execute("SELECT name FROM schools WHERE id = %s;", (school_id,))
            school = (cur.fetchone() or {}).get("name") or ""
            staff = _staff_record(cur, school_id, copy, get_current_session_user(request))
            cur.execute("SELECT * FROM scheme_copy_rows WHERE copy_id = %s ORDER BY sort_order;", (copy_id,))
            rows = _numbered(cur.fetchall())
            cur.execute("SELECT * FROM records_of_work WHERE copy_id = %s;", (copy_id,))
            records = {(r["week"], r["lesson"]): r for r in cur.fetchall()}
        conn.commit()
    return copy, school, staff, rows, records


def _key(row):
    return (row["week_number"] or "").strip(), (row["lesson_number"] or "").strip()


def _bullets(text):
    return [line.strip()[2:] for line in (text or "").splitlines() if line.strip().startswith("- ")] \
        or [line.strip() for line in (text or "").splitlines() if line.strip()]


def _competencies(copy, sub_strand):
    wanted = _norm(sub_strand)
    grade = re.search(r"\d+", copy["grade_name"] or "")
    subject = _norm(copy["subject_name"])
    for key, subs in _COMPETENCIES.items():
        g, s = key.split("|")
        if grade and g.split()[-1] == grade.group() and _norm(s) == subject:
            matches = [n for n in subs if wanted.startswith(_norm(n))]
            return subs[max(matches, key=len)] if matches else {}
    return {}


# Portrait A4, Times New Roman 12pt. Used by lesson plans only.
_PLAN_CSS = """<style>
.plan { font-family:"Times New Roman",Times,"Liberation Serif",serif; font-size:12pt; line-height:1.35; color:#1f2937;
  box-sizing:border-box; width:210mm; max-width:100%; background:#fff; padding:12mm; border:1px solid #cbd5d1;
  box-shadow:0 4px 18px rgba(0,0,0,.10); -webkit-print-color-adjust:exact; print-color-adjust:exact; }
.plan h1 { background:#064e3b; color:#fff; padding:9px; font-size:17pt; text-transform:uppercase; letter-spacing:1px;
  border-radius:6px 6px 0 0; }
.plan h2 { background:#ecfdf5; color:#064e3b; padding:5px; font-size:13pt; letter-spacing:4px; margin:0 0 10px;
  border-bottom:3px double #b45309; }
.plan h3 { font-size:12pt; color:#064e3b; text-transform:uppercase; background:#f0f7f4; border-left:4px solid #b45309;
  padding:3px 8px; margin:11px 0 5px; break-after:avoid; }
.plan table { margin:8px 0; } .plan th, .plan td { border:1px solid #9db8ad; padding:5px 7px; }
.plan th { background:#064e3b; color:#fff; }
.plan p, .plan li { orphans:2; widows:2; } @media print { .plan .missing { display:none; } } .plan .fill { min-height:22px; }
@media screen { .plan [contenteditable]:hover, .plan [contenteditable]:focus { background:#fffbeb; outline:1px dashed #b45309; }
  body { background:#eef2f0; } }
@media screen and (max-width:600px) { .plan { padding:10px; } .plan th, .plan td { padding:3px; font-size:10pt; } }
@media print { .plan { width:auto; max-width:none; border:0; box-shadow:none; padding:10mm 12mm; } }
.plan.record { width:297mm; } .plan.record .gap td { border:0; }
@media print { .plan.record { padding:0 8mm; } }
.pagefoot { text-align:center; font-size:9pt; color:#475569; font-family:"Times New Roman",serif; }
@media print { .pagefoot { position:fixed; left:0; right:0; bottom:2.5mm; } }
</style>"""


def _foot(staff, school):
    return f'<div class="pagefoot">{esc(staff["full_name"])} &middot; {esc(school)}</div>'


def _page(school, title, toolbar, body, landscape=False, subject=""):
    return HTMLResponse(translate(subject, f"""<!DOCTYPE html><html><head><meta charset="utf-8"><meta name="eh-nodark">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>{esc(school)}</title><style>
@page {{ size: A4 {'landscape' if landscape else 'portrait'}; margin: 0; }}
body {{ font-family: Arial, sans-serif; color:#111; margin:0; padding:12px; font-size:13px; }}
h1 {{ font-size:18px; margin:0; text-align:center; }} h2 {{ font-size:14px; margin:4px 0 10px; text-align:center; }}
h3 {{ font-size:13px; margin:10px 0 3px; }} p {{ margin:2px 0; }} ul {{ margin:2px 0; padding-left:18px; }}
table {{ width:100%; border-collapse:collapse; }} th,td {{ border:1px solid #555; padding:5px; text-align:left; vertical-align:top; }}
.sheet {{ max-width:1100px; margin:0 auto 24px; }} .fill {{ border-bottom:1px dotted #555; min-height:20px; }}
.bar {{ display:flex; gap:8px; flex-wrap:wrap; margin-bottom:12px; align-items:center; }}
.bar a, .bar button, .bar select {{ padding:8px 12px; }} .scroll {{ overflow-x:auto; }}
input, textarea {{ width:100%; box-sizing:border-box; border:0; font:inherit; background:#f1f5f9; }}
.gap td {{ border:0; height:8mm; padding:0; }} input[type=hidden] {{ display:none; }}
@media print {{
  body {{ padding:0; }} body > *:not(main), .bar {{ display:none !important; }} input, textarea {{ background:none; }} input[type=date][value=""] {{ visibility:hidden; }}
  .sheet {{ max-width:none; margin:0; padding:{'0 8mm' if landscape else '10mm 12mm'}; break-after:page; -webkit-box-decoration-break:clone; box-decoration-break:clone; }}
  .sheet:last-child {{ break-after:auto; }} .scroll {{ overflow:visible; }} .top {{ padding-top:8mm; }}
}}
</style></head><body><main><div class="bar">{toolbar}<button type="button" onclick="window.print()">Print / Save as PDF</button></div>{body}</main></body></html>"""))


@router.get("/schemes/documents/{school_id}/{copy_id}/lessons", response_class=HTMLResponse)
def lesson_plans(school_id: int, copy_id: int, request: Request, week: str = None):
    auth_error = require_school_session(request, school_id)
    if auth_error:
        return auth_error
    copy, school, staff, rows, records = _load(request, school_id, copy_id)
    if (copy.get("stream") or "").upper() == "ALL":
        copy["stream"] = ""
    weeks = list(dict.fromkeys(_key(r)[0] for r in rows))
    week = week if week in weeks or week == "all" else (weeks[0] if weeks else "")
    grade = re.search(r"\d+", copy["grade_name"] or "")
    number = int(grade.group()) if grade else 7
    minutes = 30 if "PP" in (copy["grade_name"] or "").upper() or number <= 3 else 35 if number <= 6 else 40

    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT week, lesson, field, content FROM lesson_plan_edits WHERE copy_id = %s;", (copy_id,))
            edits = {(w, l, f): c for w, l, f, c in cur.fetchall()}

    plans = []
    for row in rows:
        if week != "all" and _key(row)[0] != week:
            continue
        swahili = bool(re.search("kiswahili|lugha", copy["subject_name"] or "", re.I))
        steps = _bullets(row["learning_experiences"])
        steps = [s for s in steps if not s.endswith(":")]
        size = max(1, -(-len(steps) // 3))
        steps_html = "".join(f"<p><b>{'Hatua' if swahili else 'Step'} {i + 1}:</b> {esc('; '.join(steps[i * size:(i + 1) * size]))}</p>"
                             for i in range(-(-len(steps) // size)))
        kiq = " ".join(_bullets(row["key_inquiry_questions"]))
        extra = _competencies(copy, row["sub_strand"])
        def section(kind, heading):
            items = extra.get(kind)
            saved = edits.get((*_key(row), kind))
            # Nothing to show: left off the printout, but the teacher can still fill it on screen.
            hide = "" if (items or saved) else " missing"
            return f'<div class="part{hide}"><h3>{heading}</h3>{box(kind, listing(items), "div")}</div>'

        def filled(heading, content, present):
            return f"<h3>{heading}</h3>{content}" if present else ""

        listing = lambda items: "<ul>" + "".join(f"<li>{esc(i)}</li>" for i in items) + "</ul>" if items else '<p class="fill" contenteditable></p>'
        record = records.get(_key(row)) or {}
        date = record.get("date_taught")
        intro = (f"Pitia somo lililotangulia, kisha waulize wanafunzi: {kiq}" if swahili
                 else f"Review the previous lesson, then ask learners: {kiq}")
        end = ("Fanya muhtasari wa mambo muhimu na uthibitishe kama matokeo yametimizwa." if swahili
               else "Summarise the key points and check that the outcomes have been achieved.")
        extended = (f"Wanafunzi waendelee kujifunza kuhusu {row['strand']} nyumbani." if swahili
                    else "Learners practise what they have learnt at home and report in the next lesson.")
        def box(field, default, tag="p", css="", attrs=""):
            saved = edits.get((*_key(row), field))
            inner = esc(saved) if saved is not None else default
            style = ' style="white-space:pre-line"' if saved is not None else ""
            return (f'<{tag} class="{css}" contenteditable data-w="{esc(_key(row)[0])}" data-l="{esc(_key(row)[1])}" '
                    f'data-f="{field}"{style} {attrs}>{inner}</{tag}>')

        plans.append(f"""<section class="sheet plan" data-w="{esc(_key(row)[0])}" data-l="{esc(_key(row)[1])}"><h1>{esc(school)}</h1><h2>LESSON PLAN</h2>
<p><b>Teacher:</b> {esc(staff['full_name'])} &nbsp; <b>TSC No.:</b> {esc(staff['tsc_number'])}</p>
<table><tr><th>Learning area</th><th>Grade</th><th>Date</th><th>Time</th><th>Roll</th></tr>
<tr><td>{esc(copy['subject_name'])}</td><td>{esc(copy['grade_name'])} {esc(copy.get('stream'))}</td>
{box('date', date.strftime('%d/%m/%Y') if date else '', 'td')}{box('time', f'{minutes} minutes', 'td')}{box('roll', '', 'td')}</tr></table>
<p><b>Term:</b> {esc(copy['term'])} &nbsp; <b>Year:</b> {esc(copy['year'])} &nbsp; <b>Week:</b> {esc(_key(row)[0])} &nbsp; <b>Lesson:</b> {esc(_key(row)[1])}</p>
<h3>Strand</h3><p>{esc(row['strand'])}</p><h3>Sub-strand</h3><p>{esc(row['sub_strand'])}</p>
<h3>Specific learning outcomes</h3><p style="white-space:pre-line">{esc(row['learning_outcomes'])}</p>
{filled("Key inquiry question(s)", f"<p>{esc(kiq)}</p>", kiq)}
{section('c', 'Core competencies')}{section('v', 'Values')}
{section('p', 'Pertinent and contemporary issues')}
{filled("Learning resources", listing(_bullets(row["learning_resources"])), _bullets(row["learning_resources"]))}
<h3>Organisation of learning</h3>
<p><b>Introduction (5 minutes)</b></p>{box('intro', esc(intro))}
<p><b>Lesson development ({minutes - 10} minutes)</b></p>{box('steps', steps_html, 'div')}
<p><b>Conclusion (5 minutes)</b></p>{box('end', esc(end))}
<h3>Extended activity</h3>{box('extended', esc(extended))}
{filled("Assessment", listing(_bullets(row["assessment_methods"])), _bullets(row["assessment_methods"]))}
<h3>Reflection on the lesson</h3>{box('reflection', esc(record.get('reflection')), css='fill')}</section>""")

    options = "".join(f'<option value="{esc(w)}"{" selected" if w == week else ""}>Week {esc(w)}</option>' for w in weeks)
    toolbar = f"""<a href="/schemes/edit/{school_id}/{copy_id}">← Scheme</a>
<a href="/schemes/documents/{school_id}/{copy_id}/record">Record of work</a>
<a href="/schemes/documents/{school_id}/{copy_id}/notes">Lesson notes</a>
<form method="get"><select name="week" onchange="this.form.submit()">{options}<option value="all"{" selected" if week == "all" else ""}>All weeks</option></select></form>
<button type="button" id="save">Save changes</button><span id="msg" role="status"></span>"""
    script = """<script>
(()=>{const changed=new Set(), msg=document.getElementById('msg');
document.addEventListener('input',e=>{if(e.target.dataset.f){changed.add(e.target);const part=e.target.closest('.part'); if(part) part.classList.toggle('missing',!e.target.innerText.trim());msg.textContent='Not saved yet'}});
document.getElementById('save').onclick=async()=>{
  const items=[...changed].map(el=>({week:el.dataset.w,lesson:el.dataset.l,field:el.dataset.f,content:el.innerText.trim()}));
  try{const r=await fetch(location.pathname,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(items)});
    if(!r.ok||r.redirected) throw 0; changed.clear(); msg.textContent='Saved.'}
  catch(e){msg.textContent='Could not save. Your text is still here; check the connection or log in again in another tab.'}};
addEventListener('beforeunload',e=>{if(changed.size)e.preventDefault()});})();
</script>"""
    return document_billing.gate(_page(school, "Lesson plans", toolbar, _PLAN_CSS + ("".join(plans) or "<p>This scheme has no lessons yet.</p>") + _foot(staff, school) + script, subject=copy["subject_name"]), "lessons", copy, get_current_session_user(request), school_id)


@router.post("/schemes/documents/{school_id}/{copy_id}/lessons")
async def save_lesson_plans(school_id: int, copy_id: int, request: Request):
    auth_error = require_school_session(request, school_id)
    if auth_error:
        return auth_error
    rows = _load(request, school_id, copy_id)[3]  # also checks this teacher may edit
    planned = {_key(r) for r in rows}
    allowed = {"date", "time", "roll", "intro", "steps", "end", "extended", "reflection", "c", "v", "p"}
    items = await request.json()
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            for item in items[:3000]:
                key = (str(item.get("week")), str(item.get("lesson")))
                if key in planned and item.get("field") in allowed:
                    cur.execute("""
                        INSERT INTO lesson_plan_edits (copy_id, week, lesson, field, content) VALUES (%s, %s, %s, %s, %s)
                        ON CONFLICT (copy_id, week, lesson, field) DO UPDATE SET content = EXCLUDED.content;
                    """, (copy_id, *key, item["field"], str(item.get("content") or "")[:5000]))
        conn.commit()
    return {"saved": True}


@router.get("/schemes/documents/{school_id}/{copy_id}/record", response_class=HTMLResponse)
def record_of_work(school_id: int, copy_id: int, request: Request, saved: str = None):
    auth_error = require_school_session(request, school_id)
    if auth_error:
        return auth_error
    copy, school, staff, rows, records = _load(request, school_id, copy_id)
    if (copy.get("stream") or "").upper() == "ALL":
        copy["stream"] = ""
    body = []
    for i, row in enumerate(rows):
        record = records.get(_key(row)) or {}
        week, lesson = _key(row)
        work = record.get("work_done") or row["sub_strand"]
        body.append(f"""<tr><td>{esc(week)}<input type="hidden" name="week_{i}" value="{esc(week)}"></td>
<td>{esc(lesson)}<input type="hidden" name="lesson_{i}" value="{esc(lesson)}"></td>
<td><input type="date" name="date_{i}" value="{esc(record.get('date_taught'))}"></td>
<td>{esc(row['strand'])}</td><td>{esc(row['sub_strand'])}</td>
<td><textarea name="work_{i}" rows="3">{esc(work)}</textarea></td>
<td><textarea name="reflection_{i}" rows="3">{esc(record.get('reflection'))}</textarea></td><td></td></tr>""")
    table = f"""<form id="record" method="post" class="sheet plan record"><div class="top"><h1>{esc(school)}</h1><h2>RECORD OF WORK COVERED</h2>
<p><b>Teacher:</b> {esc(staff['full_name'])} &nbsp; <b>TSC No.:</b> {esc(staff['tsc_number'])} &nbsp; <b>Learning area:</b> {esc(copy['subject_name'])} &nbsp;
<b>Grade:</b> {esc(copy['grade_name'])} {esc(copy.get('stream'))} &nbsp; <b>Term:</b> {esc(copy['term'])} &nbsp; <b>Year:</b> {esc(copy['year'])}</p></div>
<div class="scroll"><table style="min-width:850px"><thead><tr class="gap"><td colspan="8"></td></tr>
<tr><th>Week</th><th>Lesson</th><th>Date</th><th>Strand</th><th>Sub-strand</th><th style="width:24%">Work covered</th><th style="width:20%">Reflection</th><th style="width:8%">Signature</th></tr></thead>
<tbody>{''.join(body)}</tbody><tfoot><tr class="gap"><td colspan="8"></td></tr></tfoot></table></div></form>"""
    toolbar = f"""<a href="/schemes/edit/{school_id}/{copy_id}">← Scheme</a>
<a href="/schemes/documents/{school_id}/{copy_id}/lessons">Lesson plans</a>
<button type="submit" form="record">Save record</button>{'<b>Saved.</b>' if saved else ''}"""
    return document_billing.gate(_page(school, "Record of work", toolbar, _PLAN_CSS + table + _foot(staff, school), landscape=True, subject=copy["subject_name"]), "record", copy, get_current_session_user(request), school_id)


@router.post("/schemes/documents/{school_id}/{copy_id}/record")
async def save_record(school_id: int, copy_id: int, request: Request):
    auth_error = require_school_session(request, school_id)
    if auth_error:
        return auth_error
    copy, _, _, rows, _ = _load(request, school_id, copy_id)
    form = await request.form()
    planned = {_key(r): r["sub_strand"] for r in rows}
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            i = 0
            while f"week_{i}" in form:
                key = (form[f"week_{i}"], form.get(f"lesson_{i}", ""))
                date = form.get(f"date_{i}") or None
                if date and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
                    date = None
                work = (form.get(f"work_{i}") or "").strip()
                note = (form.get(f"reflection_{i}") or "").strip()
                if key in planned:
                    if work == (planned[key] or "").strip():
                        work = ""  # still the planned text: keep following the scheme
                    cur.execute("""
                        INSERT INTO records_of_work (copy_id, week, lesson, date_taught, work_done, reflection)
                        VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT (copy_id, week, lesson)
                        DO UPDATE SET date_taught = EXCLUDED.date_taught, work_done = EXCLUDED.work_done, reflection = EXCLUDED.reflection;
                    """, (copy_id, *key, date, work, note))
                i += 1
        conn.commit()
    return RedirectResponse(f"/schemes/documents/{school_id}/{copy_id}/record?saved=1", status_code=303)


@router.get("/schemes/records/{school_id}", response_class=HTMLResponse)
def teacher_records(school_id: int, request: Request):
    """One place for a teacher's lesson plans and records of work."""
    auth_error = require_school_session(request, school_id)
    if auth_error:
        return auth_error
    viewer = get_current_session_user(request)
    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            # Own schemes first, then shared school copies not assigned to anyone.
            cur.execute("""
                SELECT id, subject_name, grade_name, stream, term, year FROM scheme_copies
                WHERE school_id = %s AND (teacher_user_id = %s
                      OR (teacher_user_id IS NULL AND source <> 'builder'))
                ORDER BY (teacher_user_id IS NULL), year DESC, term DESC, grade_name, subject_name;
            """, (school_id, viewer["id"]))
            copies = cur.fetchall()
    button = "flex:1;text-align:center;padding:10px;border-radius:10px;color:#fff;font-weight:bold;text-decoration:none;background:"
    cards = "".join(
        f'<div style="background:#fff;border:1px solid #cbd5e1;border-radius:14px;padding:14px;margin-bottom:10px">'
        f'<b>{esc(c["subject_name"])}</b><p>{esc(c["grade_name"])} {esc("" if c["stream"] == "ALL" else c["stream"])} · '
        f'{esc(c["term"])} {esc(c["year"])}</p><div style="display:flex;gap:8px;margin-top:8px">'
        f'<a style="{button}#047857" href="/schemes/documents/{school_id}/{c["id"]}/lessons">📘 Lesson plans</a>'
        f'<a style="{button}#334155" href="/schemes/documents/{school_id}/{c["id"]}/record">🗒 Record of work</a>'
        f'<a style="{button}#b45309" href="/schemes/documents/{school_id}/{c["id"]}/notes">📝 Notes</a></div></div>'
        for c in copies) or "<p>No schemes of work yet. Build one first, then come back here.</p>"
    return HTMLResponse(f"""<!DOCTYPE html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Elimu Hub | Teacher Records</title></head>
<body style="font-family:Arial,sans-serif;background:#f1f5f9;margin:0;padding:16px;font-size:14px">
<div style="max-width:560px;margin:0 auto">
<p><a href="/staff/dashboard/{school_id}">← Dashboard</a> &nbsp; <a href="/schemes/my-schemes/{school_id}">My Schemes of Work</a></p>
<h1 style="font-size:20px">Teacher Records</h1>{cards}</div></body></html>""")


from lesson_notes_routes import router as _notes_router  # last: it uses the helpers above
router.include_router(_notes_router)


import document_billing  # last: it uses modules loaded above
router.include_router(document_billing.router)
