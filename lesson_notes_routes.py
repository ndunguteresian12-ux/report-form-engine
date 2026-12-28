"""Lesson notes built on a scheme of work, with photos, charts, graphs, tables and links."""
import re
from pathlib import Path

import psycopg2
from fastapi import APIRouter, Request, HTTPException, Form
from fastapi.responses import RedirectResponse, Response

from shared import get_db_connection, require_school_session, get_current_session_user
from schemes_routes import assert_can_edit_scheme_copy
from teacher_documents_routes import _load, _page, _foot, _key, _bullets, _PLAN_CSS, esc

router = APIRouter()
_BASE = "/schemes/documents/{school_id}/{copy_id}/notes"


def _ensure(cur):
    cur.execute("""
        CREATE TABLE IF NOT EXISTS lesson_notes (
            copy_id INTEGER NOT NULL REFERENCES scheme_copies(id) ON DELETE CASCADE,
            week TEXT NOT NULL, lesson TEXT NOT NULL, body TEXT NOT NULL, PRIMARY KEY (copy_id, week, lesson));
        CREATE TABLE IF NOT EXISTS lesson_note_images (
            id SERIAL PRIMARY KEY, copy_id INTEGER NOT NULL REFERENCES scheme_copies(id) ON DELETE CASCADE,
            data BYTEA NOT NULL);
    """)


def _norm(text):
    return re.sub(r"[^a-z]", "", (text or "").lower())


def _ready(copy, row):
    """Ready-made notes for this grade, subject and sub-strand, or None."""
    try:
        text = Path(__file__).with_name("lesson_notes_library.txt").read_text(encoding="utf-8")
    except OSError:
        return None
    for block in text.split("=== ")[1:]:
        head, _, body = block.partition("\n")
        grade, subject, topic = [x.strip() for x in head.split("|")]
        if (re.findall(r"\d+", grade) == re.findall(r"\d+", copy["grade_name"] or "")
                and _norm(subject) == _norm(copy["subject_name"]) and _norm(row["sub_strand"]).startswith(_norm(topic))):
            return body.strip()
    return None


def _draft(row, swahili):
    h = (("Malengo", "Swali dadisi", "Maelezo muhimu", "Mfano", "Shughuli", "Maswali ya marudio") if swahili else
         ("Objectives", "Key question", "Key points", "Example", "Activity", "Check your understanding"))
    part = lambda title, items: f"## {title}\n" + "".join(f"- {i}\n" for i in items or [""])
    return "\n".join([part(h[0], _bullets(row["learning_outcomes"])), part(h[1], _bullets(row["key_inquiry_questions"])),
                      part(h[2], []), part(h[3], []), part(h[4], _bullets(row["learning_experiences"])), part(h[5], [])])


def _graph(kind, spec):
    """'Title | Maize=40, Beans=25' as a bar chart or line graph."""
    title, _, data = spec.partition("|")
    points = [(n.strip(), float(v)) for n, v in re.findall(r"([^,=]+)=\s*(\d{1,9}(?:\.\d+)?)", data)][:12]
    if not points:
        return f"<p>{esc(spec)}</p>"
    top, step = max(v for _, v in points) or 1, 560 / len(points)
    xy = [(30 + step * i + step / 2, 200 - 160 * v / top) for i, (_, v) in enumerate(points)]
    if kind == "chart":
        marks = "".join(f'<rect x="{x - step * .3}" y="{y}" width="{step * .6}" height="{200 - y}" fill="#047857"/>' for x, y in xy)
    else:
        marks = (f'<polyline fill="none" stroke="#047857" stroke-width="3" points="{" ".join(f"{x},{y}" for x, y in xy)}"/>'
                 + "".join(f'<circle cx="{x}" cy="{y}" r="4" fill="#b45309"/>' for x, y in xy))
    text = "".join(f'<text x="{x}" y="{y - 8}">{v:g}</text><text x="{x}" y="218">{esc(n[:14])}</text>' for (n, v), (x, y) in zip(points, xy))
    return (f'<figure><figcaption><b>{esc(title.strip())}</b></figcaption><svg viewBox="0 0 620 230" width="100%" '
            f'font-size="12" text-anchor="middle"><path d="M30 20V200H600" fill="none" stroke="#555"/>{marks}{text}</svg></figure>')


def _inline(text):
    safe = esc(text)
    return re.sub(r"https?://[^\s<]+", lambda m: f'<a href="{m[0]}" target="_blank" rel="noopener noreferrer">{m[0]}</a>', safe)


def _render(body, image_base):
    """Everything typed is escaped; only the patterns below become formatting."""
    out, bullets, table = [], [], []

    def flush():
        if bullets:
            out.append("<ul>" + "".join(f"<li>{b}</li>" for b in bullets) + "</ul>")
            bullets.clear()
        if table:
            out.append("<table>" + "".join("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>" for r in table) + "</table>")
            table.clear()

    for line in body.splitlines():
        line = line.strip()
        photo = re.match(r"\[photo:(\d{1,9})\]\s*(.*)", line)
        graph = re.match(r"(chart|graph):\s*(.+)", line, re.I)
        if line.startswith("- "):
            if table:
                flush()
            bullets.append(_inline(line[2:]))
        elif line.startswith("|"):
            if bullets:
                flush()
            table.append([_inline(c.strip()) for c in line.strip("|").split("|")])
        else:
            flush()
            if photo:
                out.append(f'<figure><img src="{image_base}/{photo[1]}" alt="{esc(photo[2])}" style="max-width:100%;max-height:90mm">'
                           f'<figcaption>{esc(photo[2])}</figcaption></figure>')
            elif graph:
                out.append(_graph(graph[1].lower(), graph[2]))
            elif line.startswith("## "):
                out.append(f"<h3>{esc(line[3:])}</h3>")
            elif line:
                out.append(f"<p>{_inline(line)}</p>")
    flush()
    return "".join(out)


@router.get(_BASE)
def notes_page(school_id: int, copy_id: int, request: Request, n: int = 0, saved: str = ""):
    auth_error = require_school_session(request, school_id)
    if auth_error:
        return auth_error
    copy, school, staff, rows, _ = _load(request, school_id, copy_id)
    back = f'<a href="/schemes/edit/{school_id}/{copy_id}">← Scheme</a>'
    if not rows:
        return _page(school, "Lesson notes", back, "<p>This scheme has no lessons yet.</p>")
    n = min(max(n, 0), len(rows) - 1)
    row = rows[n]
    week, lesson = _key(row)
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            _ensure(cur)
            cur.execute("SELECT body FROM lesson_notes WHERE copy_id = %s AND week = %s AND lesson = %s;", (copy_id, week, lesson))
            found = cur.fetchone()
        conn.commit()
    swahili = bool(re.search("kiswahili|lugha", copy["subject_name"] or "", re.I))
    body = found[0] if found else _ready(copy, row) or _draft(row, swahili)
    base = f"/schemes/documents/{school_id}/{copy_id}"
    options = "".join(f'<option value="{i}"{" selected" if i == n else ""}>W{esc(_key(r)[0])} L{esc(_key(r)[1])}: {esc(r["sub_strand"])}</option>'
                      for i, r in enumerate(rows))
    toolbar = f'{back}<form method="get"><select name="n" onchange="this.form.submit()" style="max-width:80vw">{options}</select></form>{"<b>Saved.</b>" if saved else ""}'
    editor = f"""<details class="bar" {'' if found or _ready(copy, row) else 'open'} style="display:block;max-width:210mm;margin:0 auto 12px"><summary><b>✏️ Write or edit these notes</b></summary>
<form method="post" action="{base}/notes"><input type="hidden" name="n" value="{n}">
<p><button type="button" data-add="## Heading">Heading</button> <button type="button" data-add="- Point">Point</button>
<button type="button" data-add="| Item | Meaning |">Table row</button> <button type="button" data-add="chart: Title | Maize=40, Beans=25">Bar chart</button>
<button type="button" data-add="graph: Title | Mon=18, Tue=22, Wed=20">Line graph</button> <button type="button" data-add="https://">Link</button>
<label>📷 Photo <input type="file" accept="image/*" id="photo" style="width:auto"></label> <span id="msg" role="status"></span></p>
<textarea name="body" id="body" rows="18" maxlength="20000" style="border:1px solid #94a3b8;padding:8px">{esc(body)}</textarea>
<p><button>Save notes</button></p></form></details>
<script>
(()=>{{const t=document.getElementById('body'), msg=document.getElementById('msg');
const add=s=>{{t.setRangeText('\\n'+s+'\\n',t.selectionStart,t.selectionEnd,'end');t.focus()}};
document.querySelectorAll('[data-add]').forEach(b=>b.onclick=()=>add(b.dataset.add));
document.getElementById('photo').onchange=async e=>{{const f=e.target.files[0]; if(!f) return; msg.textContent='Uploading…';
  try{{const img=await createImageBitmap(f), k=Math.min(1,1000/Math.max(img.width,img.height)), c=document.createElement('canvas');
    c.width=img.width*k; c.height=img.height*k; c.getContext('2d').drawImage(img,0,0,c.width,c.height);
    const blob=await new Promise(r=>c.toBlob(r,'image/jpeg',.8));
    const res=await fetch('{base}/notes/photo',{{method:'POST',headers:{{'Content-Type':'image/jpeg'}},body:blob}});
    if(!res.ok||res.redirected) throw 0; add('[photo:'+(await res.json()).id+'] Caption'); msg.textContent='Added. Save notes to keep it.'}}
  catch(x){{msg.textContent='Could not upload that photo.'}} e.target.value=''}};}})();
</script>"""
    sheet = f"""<section class="sheet plan" data-w="{esc(week)}" data-l="{esc(lesson)}"><h1>{esc(school)}</h1><h2>LESSON NOTES</h2>
<p><b>{esc(copy['subject_name'])}</b> · {esc(copy['grade_name'])} · {esc(copy['term'])} {esc(copy['year'])} · Week: {esc(week)} · Lesson: {esc(lesson)}</p>
<p><b>{esc(row['strand'])}: {esc(row['sub_strand'])}</b></p>{_render(body, base + '/notes/photo')}</section>"""
    import document_billing
    return document_billing.gate(_page(school, "Lesson notes", toolbar, _PLAN_CSS + editor + sheet + _foot(staff, school), subject=copy["subject_name"]), "notes", copy, get_current_session_user(request), school_id)


@router.post(_BASE)
def save_notes(school_id: int, copy_id: int, request: Request, n: int = Form(...), body: str = Form("")):
    auth_error = require_school_session(request, school_id)
    if auth_error:
        return auth_error
    rows = _load(request, school_id, copy_id)[3]  # also checks this teacher may edit
    if not 0 <= n < len(rows):
        raise HTTPException(status_code=404, detail="Lesson not found.")
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            _ensure(cur)
            cur.execute("""INSERT INTO lesson_notes (copy_id, week, lesson, body) VALUES (%s, %s, %s, %s)
                ON CONFLICT (copy_id, week, lesson) DO UPDATE SET body = EXCLUDED.body;""", (copy_id, *_key(rows[n]), body[:20000]))
        conn.commit()
    return RedirectResponse(f"/schemes/documents/{school_id}/{copy_id}/notes?n={n}&saved=1", status_code=303)


@router.post(_BASE + "/photo")
async def add_photo(school_id: int, copy_id: int, request: Request):
    auth_error = require_school_session(request, school_id)
    if auth_error:
        return auth_error
    assert_can_edit_scheme_copy(request, school_id, copy_id)
    data = bytearray()
    async for chunk in request.stream():
        data += chunk
        if len(data) > 600_000:
            raise HTTPException(status_code=413, detail="Photo too large.")
    if not data.startswith(b"\xff\xd8\xff"):
        raise HTTPException(status_code=400, detail="Not a photo.")
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            _ensure(cur)
            cur.execute("SELECT COUNT(*) FROM lesson_note_images WHERE copy_id = %s;", (copy_id,))
            if cur.fetchone()[0] >= 40:
                raise HTTPException(status_code=400, detail="Photo limit reached for this scheme.")
            cur.execute("INSERT INTO lesson_note_images (copy_id, data) VALUES (%s, %s) RETURNING id;",
                        (copy_id, psycopg2.Binary(bytes(data))))
            new_id = cur.fetchone()[0]
        conn.commit()
    return {"id": new_id}


@router.get(_BASE + "/photo/{image_id}")
def photo(school_id: int, copy_id: int, image_id: int, request: Request):
    auth_error = require_school_session(request, school_id)
    if auth_error:
        return auth_error
    assert_can_edit_scheme_copy(request, school_id, copy_id)
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT data FROM lesson_note_images WHERE id = %s AND copy_id = %s;", (image_id, copy_id))
            row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=404)
    return Response(bytes(row[0]), media_type="image/jpeg",
                    headers={"Cache-Control": "private, max-age=86400", "X-Content-Type-Options": "nosniff"})
