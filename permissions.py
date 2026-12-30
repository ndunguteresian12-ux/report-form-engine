"""
Who may change marks that are already saved.
Admins always can. A teacher can only when the school-wide switch is on, or an
admin has switched it on for that teacher. Entering new marks is never blocked.
"""
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from shared import RealDictCursor, esc, get_db_connection, require_admin_session

router = APIRouter()


def bootstrap_permissions_schema():
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS can_edit_marks BOOLEAN NOT NULL DEFAULT FALSE;")
            conn.commit()


def own_edit_right(viewer) -> bool:
    if not viewer or viewer.get("role") != "staff":
        return False
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT can_edit_marks FROM users WHERE id = %s;", (viewer["id"],))
            row = cur.fetchone()
            return bool(row and row[0])


def marks_locked(school_id: int, viewer) -> bool:
    """True when this viewer may add new marks but not change saved ones."""
    if not viewer or viewer.get("role") != "staff" or own_edit_right(viewer):
        return False
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT allow_marks_edit_delete FROM school_settings WHERE school_id = %s;", (school_id,))
            row = cur.fetchone()
            return not (row and row[0])


def lock_script(school_id: int, viewer) -> str:
    """Shows saved marks as read-only, so a teacher is never silently ignored."""
    if not marks_locked(school_id, viewer):
        return ""
    return """<p style="padding:10px 14px;background:#eef2f7;border-radius:8px;font-size:13px">Saved marks are locked.
    You can enter missing marks. To correct a saved one, ask your admin to turn on editing for you.</p>
    <script>document.addEventListener('DOMContentLoaded',()=>{for(const i of document.querySelectorAll('#marksForm input')){
      if(/^(score|paper1|paper2)_[0-9]+$/.test(i.name)&&i.value!==''){i.readOnly=true;i.style.background='#eef2f7'}}})</script>"""


@router.get("/admin/marks-permissions/{school_id}", response_class=HTMLResponse)
def permissions_page(school_id: int, request: Request, saved: str = ""):
    auth_error = require_admin_session(request, school_id)
    if auth_error:
        return auth_error
    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("ALTER TABLE school_settings ADD COLUMN IF NOT EXISTS staff_can_print BOOLEAN NOT NULL DEFAULT FALSE;")
            conn.commit()
            cur.execute("SELECT allow_marks_edit_delete, staff_can_print FROM school_settings WHERE school_id = %s;", (school_id,))
            settings = cur.fetchone()
            cur.execute("SELECT id, full_name, email, can_edit_marks FROM users WHERE school_id = %s AND role = 'staff' "
                        "ORDER BY full_name NULLS LAST, email;", (school_id,))
            staff = cur.fetchall()
    check = lambda on: "checked" if on else ""
    rows = "".join(
        f'<label class="flex items-center gap-3 py-2 border-t text-sm"><input type="checkbox" name="teacher" '
        f'value="{s["id"]}" {check(s["can_edit_marks"])} class="w-5 h-5">{esc(s["full_name"] or s["email"])}</label>'
        for s in staff) or '<p class="text-sm text-slate-500">No teachers yet.</p>'
    return f"""<!DOCTYPE html><html><head><meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Elimu Hub | Staff permissions</title><script src="https://cdn.jsdelivr.net/npm/@tailwindcss/browser@4"></script></head>
    <body class="bg-slate-100 min-h-screen p-4 sm:p-8"><div class="max-w-xl mx-auto space-y-4">
    <a href="/admin/dashboard/{school_id}" class="text-sm font-bold text-emerald-700">Back to dashboard</a>
    <form method="post" action="/api/v1/marks-permissions/{school_id}" class="bg-white rounded-2xl border p-6 space-y-3">
      <h1 class="text-lg font-black">Who can change saved marks</h1>
      <p class="text-sm text-slate-500">Admins always can. Teachers can always enter new marks. {'Saved.' if saved else ''}</p>
      <label class="flex items-center gap-3 text-sm font-bold"><input type="checkbox" name="everyone" value="1"
        {check(settings and settings["allow_marks_edit_delete"])} class="w-5 h-5">All teachers</label>
      <p class="text-xs text-slate-500">Or choose individual teachers:</p><div>{rows}</div>
      <h2 class="text-lg font-black pt-3 border-t">Staff printing</h2>
      <label class="flex items-center gap-3 text-sm font-bold"><input type="checkbox" name="staff_print" value="1"
        {check(settings and settings["staff_can_print"])} class="w-5 h-5">Staff may print and download report forms and analysis</label>
      <button class="w-full bg-emerald-700 text-white font-bold py-3 rounded-xl">Save</button>
    </form></div></body></html>"""


@router.post("/api/v1/marks-permissions/{school_id}")
async def save_permissions(school_id: int, request: Request):
    auth_error = require_admin_session(request, school_id)
    if auth_error:
        return auth_error
    form = await request.form(max_fields=5000)
    chosen = [int(v) for v in form.getlist("teacher") if str(v).isdigit()]
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("ALTER TABLE school_settings ADD COLUMN IF NOT EXISTS staff_can_print BOOLEAN NOT NULL DEFAULT FALSE;")
            cur.execute("UPDATE school_settings SET allow_marks_edit_delete = %s, staff_can_print = %s WHERE school_id = %s;",
                        (bool(form.get("everyone")), bool(form.get("staff_print")), school_id))
            cur.execute("UPDATE users SET can_edit_marks = (id = ANY(%s::int[])) WHERE school_id = %s AND role = 'staff';",
                        (chosen, school_id))
            conn.commit()
    return RedirectResponse(f"/admin/marks-permissions/{school_id}?saved=1", status_code=303)
