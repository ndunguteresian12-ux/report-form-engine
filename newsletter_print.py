"""
Printable take-home newsletter: school letterhead, the post, and each learner's
fee structure and balance. One learner per page. Read-only.

main.py:  from newsletter_print import router as newsletter_print_router
          app.include_router(newsletter_print_router)
"""
from collections import defaultdict

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from shared import (RealDictCursor, esc, full_student_name, get_db_connection,
                    require_admin_session)
from finance_routes import FINANCE_MODULE_ENABLED, _get_school_and_settings

router = APIRouter()

STYLE = """
@page { size: A4 portrait; margin: 12mm; }
body { font-family: Arial, sans-serif; color: #1e293b; margin: 0; padding: 16px; }
.page { max-width: 186mm; margin: 0 auto 32px; }
.page + .page { break-before: page; page-break-before: always; }
.head { display: flex; gap: 14px; align-items: center; border-bottom: 3px double #334155; padding-bottom: 10px; }
.head img { width: 70px; height: 70px; object-fit: contain; }
h1 { margin: 0; font-size: 20px; } h2 { font-size: 15px; }
.body { white-space: pre-wrap; font-size: 13px; line-height: 1.5; }
table { width: 100%; border-collapse: collapse; font-size: 12px; }
th, td { border: 1px solid #cbd5e1; padding: 5px 7px; text-align: right; }
th:first-child, td:first-child { text-align: left; }
.bar { text-align: center; margin-bottom: 16px; }
button, .bar a { display: inline-block; padding: 10px 18px; margin: 4px; border: 0; border-radius: 8px;
  background: #3730a3; color: #fff; font-weight: bold; font-size: 14px; text-decoration: none; }
@media print { body { padding: 0; } .bar { display: none; } }
"""


def _page(body):
    return HTMLResponse(
        "<!DOCTYPE html><html><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width, initial-scale=1'>"
        f"<title>Elimu Hub | Newsletter</title><style>{STYLE}</style></head><body>{body}</body></html>")


def _fees_table(categories, fees, openings, paid, student_id, grade):
    rows, totals = "", [0.0, 0.0, 0.0, 0.0]
    for c in categories:
        fee = float(fees.get((c["id"], grade), 0))
        brought = float(openings.get((student_id, c["id"]), 0))
        done = float(paid.get((student_id, c["id"]), 0))
        values = [fee, brought, done, fee + brought - done]
        if not any(values):
            continue
        totals = [t + v for t, v in zip(totals, values)]
        rows += f"<tr><td>{esc(c['name'])}</td>" + "".join(f"<td>{v:,.2f}</td>" for v in values) + "</tr>"
    if not rows:
        return "<p>No fee records for this term.</p>"
    balance = totals[3]
    label = f"Balance due: KSh {balance:,.2f}" if balance >= 0 else f"Paid in advance: KSh {-balance:,.2f}"
    return ("<table><tr><th>Fee item (KSh)</th><th>This term</th><th>Brought forward</th><th>Paid</th><th>Balance</th></tr>"
            f"{rows}<tr><th>Total</th>" + "".join(f"<th>{v:,.2f}</th>" for v in totals) +
            f"</tr></table><p><b>{label}</b></p>")


@router.get("/admin/newsletter/{school_id}/print/{post_id}", response_class=HTMLResponse)
def newsletter_print(school_id: int, post_id: int, request: Request, class_id: int = None, stream: str = None):
    auth_error = require_admin_session(request, school_id)
    if auth_error:
        return auth_error
    base = f"/admin/newsletter/{school_id}/print/{post_id}"
    back = f"<a href='/admin/newsletter/{school_id}'>Back</a>"

    with get_db_connection() as conn:
        conn.rollback()
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SET TRANSACTION READ ONLY;")
            school, term, year = _get_school_and_settings(cur, school_id)
            cur.execute("SELECT title, body, created_at FROM school_newsletters WHERE id = %s AND school_id = %s;",
                        (post_id, school_id))
            post = cur.fetchone()
            if not post:
                conn.rollback()
                return _page(f"<div class='bar'><p>Newsletter not found.</p>{back}</div>")

            if class_id is None or stream is None:
                cur.execute("""SELECT DISTINCT c.id, c.grade_name, COALESCE(s.stream, '') AS stream
                               FROM students s JOIN classes c ON c.id = s.class_id
                               WHERE s.school_id = %s AND (s.status IS NULL OR s.status != 'GRADUATED')
                               ORDER BY c.grade_name, stream;""", (school_id,))
                classes = cur.fetchall()
                conn.rollback()
                links = "".join(
                    f"<a href='{base}?class_id={c['id']}&amp;stream={esc(c['stream']).replace(' ', '%20')}'>"
                    f"{esc(c['grade_name'])} {esc('' if c['stream'] == 'SINGLE STREAM' else c['stream'])}</a>"
                    for c in classes) or "<p>No learners found.</p>"
                return _page(f"<div class='bar'><h2>Choose a class: {esc(post['title'])}</h2>{links}<p>{back}</p></div>")

            cur.execute("""SELECT s.id, s.first_name, s.middle_name, s.last_name, s.admission_number, c.grade_name
                           FROM students s JOIN classes c ON c.id = s.class_id
                           WHERE s.school_id = %s AND c.id = %s AND COALESCE(s.stream, '') = %s
                             AND (s.status IS NULL OR s.status != 'GRADUATED')
                           ORDER BY s.admission_number;""", (school_id, class_id, stream))
            students = cur.fetchall()

            categories, fees, openings, paid = [], {}, {}, defaultdict(float)
            if FINANCE_MODULE_ENABLED:
                cur.execute("SELECT id, name FROM fee_categories WHERE school_id = %s ORDER BY is_default DESC, name;",
                            (school_id,))
                categories = cur.fetchall()
                cur.execute("""SELECT fee_category_id, grade_name, amount FROM fee_structures
                               WHERE school_id = %s AND term = %s AND year = %s;""", (school_id, term, year))
                fees = {(r["fee_category_id"], r["grade_name"]): r["amount"] for r in cur.fetchall()}
                cur.execute("""SELECT student_id, fee_category_id, amount FROM fee_opening_balances
                               WHERE school_id = %s AND term = %s AND year = %s;""", (school_id, term, year))
                openings = {(r["student_id"], r["fee_category_id"]): r["amount"] for r in cur.fetchall()}
                cur.execute("""SELECT student_id, fee_category_id, SUM(amount) AS total FROM fee_payments
                               WHERE school_id = %s AND term = %s AND year = %s
                               GROUP BY student_id, fee_category_id;""", (school_id, term, year))
                for r in cur.fetchall():
                    paid[r["student_id"], r["fee_category_id"]] = float(r["total"])
        conn.rollback()

    logo = school.get("logo_url") or ""
    if logo and not logo.startswith("http"):
        logo = "/" + logo.lstrip("/")
    letterhead = ("<div class='head'>" + (f"<img src='{esc(logo)}' alt=''>" if logo else "") +
                  f"<div><h1>{esc(school['name'])}</h1><div>{esc(school.get('physical_address'))}, "
                  f"{esc(school.get('sub_county'))}</div>" +
                  (f"<div><i>Motto: {esc(school['motto'])}</i></div>" if school.get("motto") else "") + "</div></div>")

    pages = ""
    for s in students:
        finance = ""
        if FINANCE_MODULE_ENABLED:
            finance = (f"<h2>Fee structure and balance: {esc(term)} {year}</h2>" +
                       _fees_table(categories, fees, openings, paid, s["id"], s["grade_name"]))
        pages += (f"<div class='page'>{letterhead}<p><b>Learner:</b> {esc(full_student_name(s))} &nbsp; "
                  f"<b>Adm:</b> {esc(s['admission_number'])} &nbsp; <b>Class:</b> {esc(s['grade_name'])}</p>"
                  f"<h2>{esc(post['title'])}</h2><p>{post['created_at'].strftime('%d %b %Y')}</p>"
                  f"<div class='body'>{esc(post['body'])}</div>{finance}"
                  "<p style='margin-top:36px'>Head of Institution: ______________________</p></div>")

    bar = (f"<div class='bar'><button type='button' onclick='window.print()'>Print / Save as PDF "
           f"({len(students)} learners)</button><a href='{base}'>Change class</a></div>")
    return _page(bar + (pages or "<p>No learners in this class.</p>"))
