"""Stops a save from an old marks page overwriting newer marks.

The page carries what it showed (hidden "was_" fields). On save:
  - a pupil the teacher did not touch is not written at all;
  - a pupil the teacher changed is written only if the database still holds
    what the teacher saw; otherwise the newer mark is kept and reported.
Pages opened before this update have no "was_" fields and save as before.
"""
import re

from shared import esc

_ENTRY = re.compile(r"^(\d+):([0-9.]{0,7}(?:-[0-9.]{0,7})?)$")


def _num(value):
    try:
        return round(float(value), 2)
    except (TypeError, ValueError):
        return None


def hidden(name, value):
    return f'<input type="hidden" name="{name}" value="{"" if value is None else value}">'


def lock_sheet(cur, school_id, learning_area_id):
    """One save at a time per subject (shared with offline sync), until commit."""
    cur.execute("SELECT pg_advisory_xact_lock(%s, %s);", (school_id, learning_area_id))


def _current_raw(cur, key):
    cur.execute("SELECT raw_score FROM student_scores WHERE student_id = %s AND learning_area_id = %s "
                "AND cycle_name = %s AND term = %s AND year = %s;", key)
    row = cur.fetchone()
    return _num(row[0]) if row else None


def check_single(cur, form, key, entered, out_of, raw):
    """'write', 'unchanged' or 'conflict' for one single-mark field. key = the five lookup values."""
    sid = key[0]
    if f"was_score_{sid}" not in form:
        return "write"
    if _num(form.get(f"was_score_{sid}")) == _num(entered) and _num(form.get("was_out_of")) == _num(out_of):
        return "unchanged"
    current = _current_raw(cur, key)
    if current == _num(raw):
        return "unchanged"
    return "write" if current == _num(form.get(f"was_raw_{sid}")) else "conflict"


def check_paper(cur, form, key, p1, p2, max1, max2):
    sid = key[0]
    if f"was_paper1_{sid}" not in form:
        return "write"
    seen = (_num(form.get(f"was_paper1_{sid}")), _num(form.get(f"was_paper2_{sid}")))
    typed = (_num(p1), _num(p2))
    if typed == seen and (_num(form.get("was_paper1_max")), _num(form.get("was_paper2_max"))) == (max1, max2):
        return "unchanged"
    cur.execute("SELECT paper1_marks, paper2_marks FROM paper_based_scores WHERE student_id = %s AND "
                "learning_area_id = %s AND cycle_name = %s AND term = %s AND year = %s;", key)
    row = cur.fetchone()
    current = (_num(row[0]), _num(row[1])) if row else (None, None)
    same = current == seen and _current_raw(cur, key) == _num(form.get(f"was_raw_{sid}"))
    return "write" if same else "conflict"


def conflict_banner(text, students, full_name):
    """Tells the teacher which marks were kept, and what they had typed."""
    names = {s["id"]: full_name(s) for s in students}
    lines = []
    for item in (text or "").split(",")[:100]:
        match = _ENTRY.match(item)
        if match and int(match[1]) in names:
            typed = match[2].replace("-", " / ") or "blank"
            lines.append(f"<li>{esc(names[int(match[1])])}: you typed <b>{typed}</b></li>")
    if not lines:
        return ""
    return ('<div role="alert" style="background:#fef2f2;border:2px solid #dc2626;color:#7f1d1d;padding:14px;'
            'border-radius:12px;font-size:14px"><b>Not saved for these learners:</b> their marks were changed by '
            'someone else after you opened the page. The newer marks are shown below and were kept.'
            f'<ul style="margin:8px 0 0 18px;list-style:disc">{"".join(lines)}</ul></div>')
