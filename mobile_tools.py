"""Phone-friendly Back and Download PDF buttons. Staff may view report forms only."""
import re

from fastapi.responses import HTMLResponse, RedirectResponse

from shared import get_current_session_user, get_db_connection

# Sending report forms is for school admins only. Staff may view them, nothing more.
ADMIN_ONLY = re.compile(r"^/(admin/notifications/progress-reports|api/v1/notifications/progress-reports)/")
REPORT_FORMS = re.compile(r"^/api/v1/reports/bulk-print/")
_VIEW_ONLY = (b'<style>@media print{body *{display:none!important}}button[onclick*="print"],a[onclick*="print"]{display:none!important}</style>'
              b'<script>window.print=function(){}</script>')
# Pages that are documents or exam analysis: they get a Download button.
DOCUMENTS = re.compile(r"^/(admin/reports/|api/v1/reports/bulk-print/|schemes/print/|schemes/documents/\d+/\d+/(lessons|record|notes)$)")
# Front pages and dashboards need no Back button.
NO_BACK = re.compile(r"^/$|^/(login|register|logout|student/login)|dashboard")
_HIDE_FOR_STAFF = (b'<style>a[href*="/notifications/progress-reports/"]'
                   b'{display:none!important}</style>')

_BAR = """<style>.eh-bar{position:fixed;left:10px;right:10px;bottom:calc(10px + env(safe-area-inset-bottom,0px));display:flex;
justify-content:space-between;gap:10px;pointer-events:none;z-index:9999}.eh-bar button{pointer-events:auto;min-height:44px;padding:10px 18px;
border:0;border-radius:22px;font:bold 14px Arial,sans-serif;color:#fff;background:#334155;box-shadow:0 3px 10px rgba(0,0,0,.3)}
.eh-bar .eh-dl{margin-left:auto;background:#047857}body{padding-bottom:70px}@media print{.eh-bar{display:none!important}body{padding-bottom:0}}</style>
<div class="eh-bar">__BUTTONS__</div>"""
_BACK = """<button type="button" onclick="history.length>1?history.back():location.assign('/')">&#8592; Back</button>"""
_DOWNLOAD = """<button type="button" class="eh-dl" title="Then choose Save as PDF" onclick="window.print()">&#11015; Download PDF</button>"""


# Admin pages a staff account is sent away from (the menu must never lead there).
STAFF_KEPT_OUT = re.compile(r"^/(admin/dashboard|finance/dashboard|schemes/manage|timetable/(dashboard|plans|subjects-config|periods|"
                            r"custom-subjects|subject-availability|sync-rules|class-links|constraints|diagnostic))/")


def staff_menu(page, school_id):
    """The side menu picks its links from the page address: make it follow the role."""
    page = page.replace(b"var sid = idMatch ? idMatch[1] : '';", b"var sid = '%d';" % int(school_id))
    return page.replace(b"path.indexOf('/staff/') !== -1 ||", b"true || path.indexOf('/staff/') !== -1 ||")


ANALYSIS = re.compile(r"^/admin/reports/")


def staff_may_print(school_id):
    """The admin's switch on the permissions page. Off if it was never set."""
    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT staff_can_print FROM school_settings WHERE school_id = %s;", (school_id,))
                row = cur.fetchone()
        return bool(row and row[0])
    except Exception:
        return False


# Phones only: dashboard headers scroll away, and their buttons become an even grid.
DASHBOARD = re.compile(r"^/(admin|staff)/dashboard/")
_PHONE_DASHBOARD = b"""<style>@media (max-width:640px){
header.sticky{position:static!important;flex-direction:column!important;align-items:stretch!important;padding:14px 12px!important;gap:12px!important}
header.sticky>div:last-child{display:grid!important;grid-template-columns:repeat(3,minmax(0,1fr));gap:8px!important;width:100%}
header.sticky>div:last-child>*{margin:0!important;width:100%;box-sizing:border-box;min-height:56px;padding:6px 4px!important;
  font-size:11px!important;line-height:1.35;text-align:center;border-radius:12px!important;overflow-wrap:anywhere}
header.sticky>div:last-child>*:not(.hidden):not([hidden]){display:flex!important;align-items:center;justify-content:center}
body{padding-bottom:90px!important}}</style>"""


def add_tools(path, page, role, allowed=False):
    """The page with whatever buttons it is missing."""
    buttons = ""
    if not NO_BACK.search(path) and not re.search("\u2190|&larr;|>\\s*Back\\b|Back to ".encode(), page):
        buttons += _BACK
    view_only = bool(REPORT_FORMS.search(path) or ANALYSIS.search(path)) and role == "staff" and not allowed
    if DOCUMENTS.search(path) and not view_only:
        buttons += _DOWNLOAD
    extra = (_BAR.replace("__BUTTONS__", buttons).encode() if buttons else b"") + (_HIDE_FOR_STAFF if role == "staff" else b"") + (_VIEW_ONLY if view_only else b"")
    if DASHBOARD.search(path):
        extra += _PHONE_DASHBOARD
    at = page.rfind(b"</body>")
    return page if not extra or at < 0 else page[:at] + extra + page[at:]


async def _tools(request, call_next):
    path = request.url.path
    if ADMIN_ONLY.search(path) or (REPORT_FORMS.search(path) and request.method != "GET"):
        user = get_current_session_user(request)
        if not user or user.get("role") == "staff":
            return HTMLResponse('<p style="font:16px system-ui;padding:24px">Only a school admin can send or change report forms. '
                                '<a href="javascript:history.back()">Go back</a></p>', status_code=403)
    if STAFF_KEPT_OUT.search(path):
        user = get_current_session_user(request)
        if user and user.get("role") == "staff":
            return RedirectResponse(f"/staff/dashboard/{user['school_id']}", status_code=303)
    response = await call_next(request)
    if request.method != "GET" or response.status_code != 200 or "text/html" not in response.headers.get("content-type", ""):
        return response
    body = b"".join([chunk async for chunk in response.body_iterator])
    role, allowed = None, False
    if REPORT_FORMS.search(path) or ANALYSIS.search(path) or b"/notifications/progress-reports/" in body or b"elimu-nav-root" in body:
        user = get_current_session_user(request) or {}
        role = user.get("role")
        if role == "staff":
            body = staff_menu(body, user["school_id"])
            allowed = staff_may_print(user["school_id"])
    new = HTMLResponse(add_tools(path, body, role, allowed), status_code=200)
    # Keep the original headers (cookies included); only the length has changed.
    new.raw_headers = [h for h in response.raw_headers if h[0].lower() != b"content-length"] + [
        h for h in new.raw_headers if h[0].lower() == b"content-length"]
    return new


def install_mobile_tools(app):
    app.middleware("http")(_tools)


def staff_lock(request, school_id, toolbar, head):
    """Called inside each report page, where the login is certainly known."""
    user = get_current_session_user(request) or {}
    if user.get("role") != "staff" or staff_may_print(school_id):
        return toolbar, head
    return ("<p><b>View only.</b> Ask your school admin to allow printing.</p>",
            head + '<style>@media print{body *{display:none!important}}.eh-dl{display:none!important}</style>'
                   '<script>window.print=function(){alert("Your school admin has not allowed staff printing.")}</script>')
