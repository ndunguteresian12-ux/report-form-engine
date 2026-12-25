"""
What an unpaid school can do (only when billing is enforced):
  admin / admin_pro : warning banner; printing and downloads go to the payment page
  staff             : "Out of service"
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
<h1>Out of service</h1><p>The staff portal is not available for your school. Please contact your school administrator.</p>
<p><a href="/logout">Log out</a></p></body></html>"""

BANNER = """<div role="alert" style="background:#b91c1c;color:#fff;padding:14px 16px;text-align:center;
font:700 15px system-ui,sans-serif">Your school's subscription is not paid. Printing and downloads are disabled
and the staff portal is out of service. <a href="/billing/subscription/{school_id}" style="color:#fff;
text-decoration:underline">Pay now</a></div>"""

# Print buttons and Ctrl+P go to the payment page; the CSS keeps the printed sheet blank.
NO_PRINT = """<script>(function(){function pay(){location.href="/billing/subscription/__SCHOOL__"}
window.print=pay;window.addEventListener("beforeprint",pay)})()</script><style>@media print{body>*{display:none!important}body::before{content:
"Printing is disabled until your school's subscription is paid.";display:block;padding:40px;font-size:20px}}</style>"""


async def gate(request: Request, call_next):
    path = request.url.path
    role = request.cookies.get("session_role")        # set by security.py, not by the browser
    school = request.cookies.get("session_school_id", "")
    if role not in ("admin", "admin_pro", "staff") or not school.isdigit() or path.startswith(OPEN):
        return await call_next(request)

    from mpesa_routes import BILLING_ENFORCED, is_school_subscription_active
    if not BILLING_ENFORCED or await run_in_threadpool(is_school_subscription_active, int(school)):
        return await call_next(request)

    if role == "staff":
        return HTMLResponse(OUT_OF_SERVICE, status_code=403)
    if any(word in path for word in PAYING):          # admins must be able to pay and get receipts
        return await call_next(request)

    pay_page = f"/billing/subscription/{int(school)}"
    if any(word in path for word in PRINT_PATHS):
        return RedirectResponse(pay_page, status_code=303)

    response = await call_next(request)
    kind = response.headers.get("content-type", "").lower()
    if (any(k in kind for k in DOWNLOADS)
            or "attachment" in response.headers.get("content-disposition", "").lower()):
        return RedirectResponse(pay_page, status_code=303)
    if "text/html" not in kind:
        return response

    html = b"".join([chunk async for chunk in response.body_iterator]).decode("utf-8", "replace")
    start = html.find("<body")
    if start >= 0:
        start = html.find(">", start) + 1
        html = html[:start] + NO_PRINT.replace("__SCHOOL__", str(int(school))) + BANNER.format(school_id=school) + html[start:]
    else:
        html = NO_PRINT.replace("__SCHOOL__", str(int(school))) + BANNER.format(school_id=school) + html
    new = Response(html, status_code=response.status_code)
    new.raw_headers = [h for h in response.raw_headers if h[0].lower() != b"content-length"] + [
        (b"content-length", str(len(new.body)).encode())]
    return new


def install_subscription_gate(app):
    app.middleware("http")(gate)   # install BEFORE install_security so sessions are resolved first
