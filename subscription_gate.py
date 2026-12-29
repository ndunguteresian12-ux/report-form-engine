"""
What an unpaid school can do (only when billing is enforced):
  admin / admin_pro : warning banner; printing and downloads go to the payment page
  staff             : portal stays open; marks entry, reports/analysis, printing and
                      downloads show "Out of service". Schemes of work are unaffected,
                      because teachers pay for their own scheme printing.
  learners, parents and super admin : unaffected
"""
from fastapi import Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from starlette.concurrency import run_in_threadpool

# Always reachable: signing in and out, assets, the learner portal, and paying.
OPEN = ("/login", "/logout", "/static/", "/uploads/", "/api/v1/auth/", "/student/", "/api/v1/student/",
        "/sw.js", "/manifest", "/forgot-password", "/reset-password")
PAYING = ("billing", "paystack", "jenga", "mpesa")
# Pages that exist to print, download or unlock a document (schemes of work included).
PRINT_PATHS = ("print", "download", "export", "/import/template", "/finance/receipt/",
               "/schemes/pay/", "/schemes/unlock/")
DOWNLOADS = ("application/pdf", "text/csv", "spreadsheet", "ms-excel", "wordprocessing",
             "msword", "application/zip", "application/octet-stream")

OUT_OF_SERVICE = """<!DOCTYPE html><html><head><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Elimu Hub | Out of service</title></head>
<body style="font-family:system-ui,sans-serif;text-align:center;padding:64px 20px;color:#16243a">
<h1>Out of service</h1><p>Please contact your school admin.</p>
<p><a href="/staff/dashboard/__SCHOOL__" style="display:inline-block;padding:13px 26px;border-radius:24px;background:#047857;color:#fff;font-weight:700;text-decoration:none">&#8592; Back to dashboard</a></p></body></html>"""

# Staff pages that are switched off while the school is unpaid (plus PRINT_PATHS).
STAFF_BLOCKED = ("/staff/bulk-entry", "/admin/scores/", "/api/v1/scores/", "/admin/reports/",
                 "/api/v1/reports/", "fix-mistagged")

# Any print button or Ctrl+P on a staff page shows the message instead.
STAFF_NO_PRINT = """<script>(function(){function no(){alert("Out of service. Please contact your school admin.")}
window.print=no})()</script><style>@media print{body>*{display:none!important}body::before{content:
"Out of service. Please contact your school admin.";display:block;padding:40px;font-size:20px}}</style>"""

BANNER = """<div role="alert" style="background:#b91c1c;color:#fff;padding:14px 16px;text-align:center;
font:700 15px system-ui,sans-serif">Your school's subscription is not paid. Printing and downloads are disabled
and the staff portal is out of service. <a href="/billing/subscription/{school_id}" style="color:#fff;
text-decoration:underline">Pay now</a></div>"""

# Print buttons and Ctrl+P go to the payment page; the CSS keeps the printed sheet blank.
NO_PRINT = """<script>(function(){function pay(){location.href="/billing/subscription/__SCHOOL__"}
window.print=pay;window.addEventListener("beforeprint",pay)})()</script><style>@media print{body>*{display:none!important}body::before{content:
"Printing is disabled until your school's subscription is paid.";display:block;padding:40px;font-size:20px}}</style>"""


def _out_of_service(school):
    # A real link: it also works in a new tab, where there is no page to go back to.
    return HTMLResponse(OUT_OF_SERVICE.replace("__SCHOOL__", str(int(school))), status_code=403)


async def gate(request: Request, call_next):
    path = request.url.path
    role = request.cookies.get("session_role")        # set by security.py, not by the browser
    school = request.cookies.get("session_school_id", "")
    if role not in ("admin", "admin_pro", "staff", "bursar") or not school.isdigit() or path.startswith(OPEN):
        return await call_next(request)

    from mpesa_routes import BILLING_ENFORCED, is_school_subscription_active
    if not BILLING_ENFORCED or await run_in_threadpool(is_school_subscription_active, int(school)):
        return await call_next(request)

    if any(word in path for word in PAYING):          # paying and receipts always work
        return await call_next(request)
    staff = role == "staff"
    if staff and "/schemes" in path:
        return await call_next(request)

    pay_page = f"/billing/subscription/{int(school)}"
    if staff:
        if any(word in path for word in STAFF_BLOCKED + PRINT_PATHS):
            return _out_of_service(school)
    elif any(word in path for word in PRINT_PATHS):
        return RedirectResponse(pay_page, status_code=303)

    response = await call_next(request)
    kind = response.headers.get("content-type", "").lower()
    if (any(k in kind for k in DOWNLOADS)
            or "attachment" in response.headers.get("content-disposition", "").lower()):
        if staff:
            return _out_of_service(school)
        return RedirectResponse(pay_page, status_code=303)
    if "text/html" not in kind:
        return response

    html = b"".join([chunk async for chunk in response.body_iterator]).decode("utf-8", "replace")
    extra = STAFF_NO_PRINT if staff else (
        NO_PRINT.replace("__SCHOOL__", str(int(school))) + BANNER.format(school_id=school))
    start = html.find("<body")
    if start >= 0:
        start = html.find(">", start) + 1
        html = html[:start] + extra + html[start:]
    else:
        html = extra + html
    new = Response(html, status_code=response.status_code)
    new.raw_headers = [h for h in response.raw_headers if h[0].lower() != b"content-length"] + [
        (b"content-length", str(len(new.body)).encode())]
    return new


def install_subscription_gate(app):
    app.middleware("http")(gate)   # install BEFORE install_security so sessions are resolved first
