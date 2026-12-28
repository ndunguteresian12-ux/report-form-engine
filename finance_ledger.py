"""
Ledger check (read-only). Rebuilds each learner's balance from the first fee
record onwards and compares it with the balance the system shows today.
It never writes: the database transaction is opened READ ONLY.

main.py:  from finance_ledger import router as finance_ledger_router
          app.include_router(finance_ledger_router)
"""
import csv
import io
from collections import defaultdict
from decimal import Decimal

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, Response

from shared import (RealDictCursor, esc, full_student_name, get_db_connection,
                    require_admin_session)
from finance_routes import (FINANCE_MODULE_ENABLED, _coming_soon_page,
                            _get_school_and_settings, _period_key)

router = APIRouter()
ZERO = Decimal("0")


def _periods(start, end):
    """Every (year, term number) from start to end, inclusive."""
    year, term = start
    while (year, term) <= end:
        yield year, term
        year, term = (year + 1, 1) if term >= 3 else (year, term + 1)


def build_rows(cur, school_id, active):
    """One row per learner and fee category where there is anything to compare."""
    cur.execute("""SELECT s.id, s.first_name, s.middle_name, s.last_name, s.admission_number, s.status, c.grade_name
                   FROM students s LEFT JOIN classes c ON c.id = s.class_id
                   WHERE s.school_id = %s ORDER BY s.admission_number;""", (school_id,))
    students = cur.fetchall()
    cur.execute("SELECT id, name FROM fee_categories WHERE school_id = %s ORDER BY id;", (school_id,))
    categories = cur.fetchall()

    cur.execute("SELECT fee_category_id, grade_name, term, year, amount FROM fee_structures WHERE school_id = %s;", (school_id,))
    fees = {(r["fee_category_id"], r["grade_name"], _period_key(r["term"], r["year"])): r["amount"] for r in cur.fetchall()}

    openings, paid = defaultdict(dict), defaultdict(lambda: defaultdict(lambda: ZERO))
    unreadable = set()      # learners with a term we cannot place (not Term 1, 2 or 3)
    cur.execute("SELECT student_id, fee_category_id, term, year, amount, note FROM fee_opening_balances WHERE school_id = %s;", (school_id,))
    for r in cur.fetchall():
        period = _period_key(r["term"], r["year"])
        if period[1]:
            openings[r["student_id"], r["fee_category_id"]][period] = (r["amount"], r["note"] or "")
        else:
            unreadable.add(r["student_id"])
    cur.execute("SELECT student_id, fee_category_id, term, year, amount FROM fee_payments WHERE school_id = %s;", (school_id,))
    for r in cur.fetchall():
        period = _period_key(r["term"], r["year"])
        if period[1]:
            paid[r["student_id"], r["fee_category_id"]][period] += r["amount"]
        else:
            unreadable.add(r["student_id"])

    cur.execute("""SELECT hs.student_id, h.old_active_term, h.old_active_year, cl.grade_name
                   FROM class_promotion_history_students hs
                   JOIN class_promotion_history h ON h.id = hs.history_id AND h.reverted_at IS NULL
                   LEFT JOIN classes cl ON cl.id = hs.old_class_id
                   WHERE h.school_id = %s AND h.old_active_year IS NOT NULL
                   ORDER BY h.performed_at;""", (school_id,))
    history = defaultdict(list)
    for r in cur.fetchall():
        history[r["student_id"]].append((_period_key(r["old_active_term"], r["old_active_year"]), r["grade_name"]))
    for runs in history.values():
        runs.sort(key=lambda run: run[0])

    def grade_in(student, period):
        for until, grade in history.get(student["id"], []):
            if period <= until:
                return grade
        return None if student["status"] == "GRADUATED" else student["grade_name"]

    rows = []
    for s in students:
        for c in categories:
            key, cat = (s["id"], c["id"]), c["id"]
            opening, payments = openings.get(key, {}), paid.get(key, {})

            def fee(period):
                return fees.get((cat, grade_in(s, period), period), ZERO)

            system = fee(active) + opening.get(active, (ZERO, ""))[0] - payments.get(active, ZERO)
            # Start at the first record. With no record at all, only the active term is charged.
            start = min([p for p in list(opening) + list(payments) if p <= active], default=active)
            ledger = opening.get(start, (ZERO, ""))[0]
            for period in _periods(start, active):
                ledger += fee(period) - payments.get(period, ZERO)

            notes = []
            if any(start < p <= active and not note.startswith("Carried forward")
                   for p, (_, note) in opening.items()):
                notes.append("Has a later balance with a different note: check it")
            if any(p > active for p in payments):
                notes.append("Has payments dated in a future term")
            if s["id"] in unreadable:
                notes.append("Has a record with an unrecognised term")
            if system or ledger or notes:
                rows.append({"adm": s["admission_number"], "name": full_student_name(s), "category": c["name"],
                             "system": system, "ledger": ledger, "difference": ledger - system,
                             "note": "; ".join(notes)})
    return rows


def _load(school_id):
    with get_db_connection() as conn:
        conn.rollback()
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SET TRANSACTION READ ONLY;")
            school, term, year = _get_school_and_settings(cur, school_id)
            rows = build_rows(cur, school_id, _period_key(term, year))
        conn.rollback()
    return school, term, year, rows


def _safe(value):
    """Stops a spreadsheet from running text as a formula."""
    text = str(value or "")
    return "'" + text if text.startswith(("=", "+", "-", "@")) else text


@router.get("/finance/ledger-check/{school_id}", response_class=HTMLResponse)
def ledger_check(school_id: int, request: Request):
    auth_error = require_admin_session(request, school_id)
    if auth_error:
        return auth_error
    if not FINANCE_MODULE_ENABLED:
        return _coming_soon_page(school_id, request)
    school, term, year, rows = _load(school_id)
    review = [r for r in rows if r["difference"] or r["note"]]
    body = "".join(
        f"<tr><td>{esc(r['adm'])}</td><td>{esc(r['name'])}</td><td>{esc(r['category'])}</td>"
        f"<td>{r['system']:,.2f}</td><td>{r['ledger']:,.2f}</td><td>{r['difference']:,.2f}</td>"
        f"<td>{esc(r['note'])}</td></tr>" for r in review) or "<tr><td colspan='7'>All balances match.</td></tr>"
    return f"""<!DOCTYPE html><html><head><meta name="viewport" content="width=device-width, initial-scale=1">
    <title>Elimu Hub | Ledger check</title><style>
    body{{font-family:system-ui,sans-serif;max-width:1000px;margin:0 auto;padding:20px;color:#16243a}}
    div{{overflow-x:auto}} table{{width:100%;border-collapse:collapse;font-size:14px}}
    td,th{{text-align:left;padding:8px;border-bottom:1px solid #d9dfe7}}</style></head><body>
    <p><a href="/finance/dashboard/{school_id}">Back to Finance</a></p>
    <h1>Ledger check: {esc(school['name'])}</h1>
    <p>{esc(term)} {year}. {len(rows) - len(review)} balances match and {len(review)} need review.
    Nothing is changed by this page. <a href="/finance/ledger-check/{school_id}/export">Download all as CSV</a></p>
    <div><table><tr><th>Adm</th><th>Learner</th><th>Category</th><th>System (KES)</th><th>Ledger (KES)</th>
    <th>Difference</th><th>Note</th></tr>{body}</table></div></body></html>"""


@router.get("/finance/ledger-check/{school_id}/export")
def ledger_check_export(school_id: int, request: Request):
    auth_error = require_admin_session(request, school_id)
    if auth_error:
        return auth_error
    if not FINANCE_MODULE_ENABLED:
        return _coming_soon_page(school_id, request)
    _, _, _, rows = _load(school_id)
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["admission_number", "learner", "category", "system_balance", "ledger_balance", "difference", "note"])
    for r in rows:
        writer.writerow([_safe(r["adm"]), _safe(r["name"]), _safe(r["category"]),
                         r["system"], r["ledger"], r["difference"], r["note"]])
    return Response(out.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": f"attachment; filename=ledger_check_{school_id}.csv"})
