"""Phone-friendly Back and Download PDF buttons, and admin-only report forms."""
import re

from fastapi.responses import HTMLResponse

from shared import get_current_session_user

# Printing, downloading and sending report forms is for school admins only.
ADMIN_ONLY = re.compile(r"^/(api/v1/reports/bulk-print|admin/notifications/progress-reports|api/v1/notifications/progress-reports)/")
# Pages that are documents or exam analysis: they get a Download button.
DOCUMENTS = re.compile(r"^/(admin/reports/|api/v1/reports/bulk-print/|schemes/print/|schemes/documents/\d+/\d+/(lessons|record|notes)$)")
# Front pages and dashboards need no Back button.
NO_BACK = re.compile(r"^/$|^/(login|register|logout|student/login)|dashboard")
_HIDE_FOR_STAFF = (b'<style>a[href*="/reports/bulk-print/"],a[href*="/notifications/progress-reports/"]'
                   b'{display:none!important}</style>')

_BAR = """<style>.eh-bar{position:fixed;left:10px;right:10px;bottom:calc(10px + env(safe-area-inset-bottom,0px));display:flex;
justify-content:space-between;gap:10px;pointer-events:none;z-index:9999}.eh-bar button{pointer-events:auto;min-height:44px;padding:10px 18px;
border:0;border-radius:22px;font:bold 14px Arial,sans-serif;color:#fff;background:#334155;box-shadow:0 3px 10px rgba(0,0,0,.3)}
.eh-bar .eh-dl{margin-left:auto;background:#047857}body{padding-bottom:70px}@media print{.eh-bar{display:none!important}body{padding-bottom:0}}</style>
<div class="eh-bar">__BUTTONS__</div>"""
_BACK = """<button type="button" onclick="history.length>1?history.back():location.assign('/')">&#8592; Back</button>"""
_DOWNLOAD = """<button type="button" class="eh-dl" onclick="alert('Choose Save as PDF. On iPhone, pinch the preview open, then Share and Save to Files.');window.print()">&#11015; Download PDF</button>"""


def add_tools(path, page, role):
    """The page with whatever buttons it is missing."""
    buttons = ""
    if not NO_BACK.search(path) and not re.search("\u2190|&larr;|>\\s*Back\\b|Back to ".encode(), page):
        buttons += _BACK
    if DOCUMENTS.search(path):
        buttons += _DOWNLOAD
    extra = (_BAR.replace("__BUTTONS__", buttons).encode() if buttons else b"") + (_HIDE_FOR_STAFF if role == "staff" else b"")
    at = page.rfind(b"</body>")
    return page if not extra or at < 0 else page[:at] + extra + page[at:]


async def _tools(request, call_next):
    path = request.url.path
    if ADMIN_ONLY.search(path):
        user = get_current_session_user(request)
        if not user or user.get("role") not in ("admin", "superadmin"):
            return HTMLResponse('<p style="font:16px system-ui;padding:24px">Only a school admin can print, download or send report forms. '
                                '<a href="javascript:history.back()">Go back</a></p>', status_code=403)
    response = await call_next(request)
    if request.method != "GET" or response.status_code != 200 or "text/html" not in response.headers.get("content-type", ""):
        return response
    body = b"".join([chunk async for chunk in response.body_iterator])
    role = None
    if b"/reports/bulk-print/" in body or b"/notifications/progress-reports/" in body:
        role = (get_current_session_user(request) or {}).get("role")
    new = HTMLResponse(add_tools(path, body, role), status_code=200)
    # Keep the original headers (cookies included); only the length has changed.
    new.raw_headers = [h for h in response.raw_headers if h[0].lower() != b"content-length"] + [
        h for h in new.raw_headers if h[0].lower() == b"content-length"]
    return new


def install_mobile_tools(app):
    app.middleware("http")(_tools)
