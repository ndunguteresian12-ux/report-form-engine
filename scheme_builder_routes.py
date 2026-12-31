"""
scheme_builder_routes.py — KICD curriculum library + Scheme of Work builder.

Why this exists
---------------
schemes_routes.py only lets a teacher open a PDF-derived "master" that the
super admin uploaded, and every row of it comes along whether the teacher
needs it or not. This module replaces that as the PRIMARY way to get a
scheme, without touching the tables live schools already use:

  1. CURRICULUM LIBRARY (super admin owns it)
       curriculum_strands -> curriculum_substrands
     One row per KICD strand / sub-strand, per education level + grade +
     subject, holding the KICD content a scheme row is made of: specific
     learning outcomes, suggested learning experiences, key inquiry
     questions, learning resources, assessment methods, and the suggested
     number of lessons. The library is filled by CSV import, by editing in
     the browser, or by mining the masters already uploaded as PDFs.

  2. BUILDER (teachers / admins)
     Pick grade + subject + term, tick ONLY the strands/sub-strands you
     want to cover, set weeks and lessons-per-week (pre-filled from the
     timetable), and the engine lays the lessons out week by week and
     writes a normal scheme_copies / scheme_copy_rows record.

  3. Because the output is the same scheme_copies / scheme_copy_rows the
     rest of the app already understands, the editor, print page, print
     paywall (keyed on copy_id) and year roll-over all keep working.

Everything here is additive: new tables only, no existing table is altered
by this file (the three small ALTERs live in schemes_routes.py).
"""

import csv
import io
import json
import logging
import re
from pathlib import Path

from psycopg2.extras import execute_values
from fastapi import APIRouter, Request, HTTPException, Form, UploadFile, File
from fastapi.responses import HTMLResponse, RedirectResponse, Response, JSONResponse

import textbooks
from shared import (
    esc,
    get_db_connection,
    RealDictCursor,
    require_school_session,
    require_superadmin_session,

    get_current_session_user,
)
from schemes_routes import _normalize_match_key, can_edit_scheme_copy

router = APIRouter()
logger = logging.getLogger(__name__)

CURRICULUM_LEVELS = ["ECDE", "Lower Primary", "Upper Primary", "Junior School", "Senior School"]
TERMS = ["Term 1", "Term 2", "Term 3"]

# Starting points only — every term's real length differs by year's
# ministry calendar, so the builder lets the teacher change these.
DEFAULT_TERM_WEEKS = {"Term 1": 13, "Term 2": 13, "Term 3": 10}

MAX_LESSONS_PER_SUBSTRAND = 60
MAX_SELECTED_SUBSTRANDS = 200

_HEAD = (
    '<meta name="viewport" content="width=device-width, initial-scale=1.0">'
    '<script src="https://cdn.jsdelivr.net/npm/@tailwindcss/browser@4"></script>'
)


# ============================================================
# Schema
# ============================================================

BUILDER_READY = False


def _create_library_tables():
    """Creates the curriculum library tables. Purely additive and safe to
    re-run on every startup."""
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS curriculum_strands (
                    id SERIAL PRIMARY KEY,
                    education_level VARCHAR(100) NOT NULL,
                    grade_name VARCHAR(100) NOT NULL,
                    subject_name VARCHAR(150) NOT NULL,
                    grade_key VARCHAR(100) NOT NULL,
                    subject_key VARCHAR(150) NOT NULL,
                    strand_number VARCHAR(20),
                    strand_name TEXT NOT NULL,
                    sort_order INTEGER NOT NULL DEFAULT 0,
                    UNIQUE (education_level, grade_key, subject_key, strand_name)
                );
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS curriculum_substrands (
                    id SERIAL PRIMARY KEY,
                    strand_id INTEGER NOT NULL REFERENCES curriculum_strands(id) ON DELETE CASCADE,
                    substrand_number VARCHAR(20),
                    substrand_name TEXT NOT NULL,
                    suggested_lessons INTEGER NOT NULL DEFAULT 4,
                    learning_outcomes TEXT,
                    learning_experiences TEXT,
                    key_inquiry_questions TEXT,
                    learning_resources TEXT,
                    assessment_methods TEXT,
                    sort_order INTEGER NOT NULL DEFAULT 0,
                    UNIQUE (strand_id, substrand_name)
                );
            """)
            # Lesson-level content. A sub-strand can have curated lesson topics
            # (each with exactly the three outcomes, activities, question,
            # The textbook each school uses for a grade and subject.
            cur.execute("""
                CREATE TABLE IF NOT EXISTS school_textbooks (
                    school_id INTEGER NOT NULL, grade_key TEXT NOT NULL, subject_key TEXT NOT NULL,
                    title TEXT NOT NULL, PRIMARY KEY (school_id, grade_key, subject_key));
            """)
            # resources and assessment that appear in a printed scheme). If it
            # has none, the engine derives them from the KICD outcomes.
            cur.execute("""
                CREATE TABLE IF NOT EXISTS curriculum_lesson_topics (
                    id SERIAL PRIMARY KEY,
                    substrand_id INTEGER NOT NULL REFERENCES curriculum_substrands(id) ON DELETE CASCADE,
                    title TEXT NOT NULL,
                    lessons INTEGER NOT NULL DEFAULT 1,
                    outcomes TEXT,
                    experiences TEXT,
                    key_inquiry_question TEXT,
                    resources TEXT,
                    assessment TEXT,
                    sort_order INTEGER NOT NULL DEFAULT 0,
                    UNIQUE (substrand_id, title)
                );
            """)
            cur.execute("CREATE INDEX IF NOT EXISTS idx_curriculum_topics_sub ON curriculum_lesson_topics (substrand_id);")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_curriculum_strands_lookup ON curriculum_strands (education_level, grade_key, subject_key);")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_curriculum_substrands_strand ON curriculum_substrands (strand_id);")
            cur.execute("""
                CREATE TABLE IF NOT EXISTS curriculum_seed_log (
                    seed_key TEXT PRIMARY KEY,
                    seeded_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
            """)
            conn.commit()


def bootstrap_scheme_builder_schema():
    """Call once at startup. Creates the library tables and loads the built-in
    KICD data (kicd_data.py) the first time each subject/grade is seen. If
    setup fails the rest of the app still boots: the builder simply reports
    that it is temporarily unavailable instead of taking the site down."""
    global BUILDER_READY
    try:
        _create_library_tables()
        BUILDER_READY = True
    except Exception:
        BUILDER_READY = False
        logger.exception("Scheme builder setup failed; the builder is disabled until the next restart.")
        return
    try:
        added = seed_builtin_curriculum()
        if added:
            logger.info("Scheme builder: loaded %s built-in KICD sub-strand(s).", added)
    except Exception:
        logger.exception("Scheme builder: loading the built-in KICD data failed (the builder still works with what is in the library).")


def _unavailable_page():
    return HTMLResponse(
        f"<!DOCTYPE html><html><head>{_HEAD}</head><body class='bg-slate-100 p-10'><div class='max-w-md mx-auto bg-white p-8 rounded-2xl border text-center'>"
        "<h2 class='font-black text-slate-800 mb-2'>Scheme builder temporarily unavailable</h2>"
        "<p class='text-sm text-slate-500'>Your existing schemes of work are not affected. Please try again shortly or contact your Elimu Hub administrator.</p></div></body></html>",
        status_code=503)


# ============================================================
# Pure helpers (no DB) — the lesson-layout engine
# ============================================================

_BULLET_PATTERN = re.compile(r"^\s*(?:\(?(?:\d{1,2}|[A-Za-z])[.)]|[-•*▪●–])\s+")
_NUMBER_PREFIX_PATTERN = re.compile(r"^\s*(\d+(?:\.\d+)*)\.?\s+(.+)$", re.S)
_SUB_SPLIT = re.compile(r"\s+[-–—]\s+")
_AFFECTIVE = re.compile(r"^(appreciate|recognise|recognize|promote|reflect|value|enjoy|embrace|show\s+(?:interest|respect))\b", re.I)
_TITLE_TAIL = re.compile(r"\s+(?:in|for|to|of)\s+(?:different|various|real[ -]life|learning|everyday|day[- ]to[- ]day)\b.*$", re.I)

# The wording of the printed scheme the schools already use.
OUTCOMES_LEAD = "By the end of the lesson, the learner should be able to:"
EXPERIENCES_LEAD = "In groups and individually, learners are guided to:"

# Kiswahili schemes are written in Kiswahili throughout.
OUTCOMES_LEAD_SW = "Kufikia mwisho wa somo, mwanafunzi aweze:"
EXPERIENCES_LEAD_SW = "Katika vikundi na mmoja mmoja, mwanafunzi aelekezwe:"
_AFFECTIVE_SW = re.compile(r"^ku(changamkia|furahia|onea|thamini|chukulia|jivunia|penda|jenga|ridhia|kuza)\b", re.I)


def _is_kiswahili(outcomes):
    """Kiswahili outcomes all open with an infinitive ('Kueleza…', 'Kutambua…')."""
    return bool(outcomes) and all(o.lower().startswith(("ku", "kw")) for o in outcomes)


def _clean_text(value):
    return re.sub(r"[ \t]+", " ", (value or "").replace("\r", "")).strip()


def _split_items(text):
    """Splits a multi-line field into its items.

    If any line starts with a bullet or number ('-', '•', '1.', 'a)'), the
    field is treated as a bulleted list: lines before the first bullet are
    a lead-in ('By the end of the lesson…') and are dropped, and unbulleted
    lines after a bullet are wrapped continuations of it (PDF extraction
    breaks long bullets across lines). Otherwise every line is one item."""
    lines = [l.strip() for l in (text or "").replace("\r", "").split("\n") if l.strip()]
    if not lines:
        return []
    if not any(_BULLET_PATTERN.match(l) for l in lines):
        return lines
    items = []
    for l in lines:
        if _BULLET_PATTERN.match(l):
            items.append(_BULLET_PATTERN.sub("", l, count=1).strip())
        elif items:
            items[-1] = (items[-1] + " " + l).strip()
    return [i for i in items if i]


def _chunk(items, n):
    """Splits `items` into `n` consecutive groups. With fewer items than
    groups, items are repeated across neighbouring groups so none is empty."""
    if n <= 0:
        return []
    m = len(items)
    if not items:
        return [[] for _ in range(n)]
    if m >= n:
        return [items[j * m // n:(j + 1) * m // n] for j in range(n)]
    return [[items[min(m - 1, j * m // n)]] for j in range(n)]


def _fit_lessons(counts, target, mins=None):
    """Scales per-sub-strand lesson counts so they total exactly `target`
    (largest-remainder method), never going below each sub-strand's minimum.
    If the minimums alone exceed the target it cannot fit, so the counts
    are returned unchanged (callers reject that case first)."""
    n = len(counts)
    mins = [max(1, int(m)) for m in (mins if mins is not None else [1] * n)]
    counts = [max(mins[i], int(counts[i])) for i in range(n)]
    if not counts or target < sum(mins):
        return counts
    total = sum(counts)
    if total == target:
        return counts
    raw = [c * target / total for c in counts]
    base = [max(mins[i], int(raw[i])) for i in range(n)]
    diff = target - sum(base)
    order = sorted(range(n), key=lambda i: raw[i] - int(raw[i]), reverse=(diff > 0))
    guard = 0
    while diff != 0 and guard < 100000:
        idx = order[guard % n]
        if diff > 0:
            base[idx] += 1
            diff -= 1
        elif base[idx] > mins[idx]:
            base[idx] -= 1
            diff += 1
        guard += 1
    return base


def _label(number, name):
    number = (number or "").strip()
    name = (name or "").strip()
    return f"{number} {name}".strip()


def _split_number(label):
    """'1.1 Whole Numbers' -> ('1.1', 'Whole Numbers'); no number -> ('', label)."""
    label = _clean_text(label)
    m = _NUMBER_PREFIX_PATTERN.match(label)
    if m:
        return m.group(1), m.group(2).strip()
    return "", label


def _bullets(items):
    return "\n".join("- " + i for i in items)


def _topic_title(outcome):
    t = _TITLE_TAIL.sub("", (outcome or "").strip().rstrip("."))
    return (t[:1].upper() + t[1:]) if t else ""


def derive_lesson_units(sub):
    """Builds lesson topics from a KICD sub-strand when none are curated.

    Every lesson topic carries exactly THREE outcomes, as in the printed
    scheme: two skill/knowledge outcomes plus the sub-strand's closing
    'appreciate…' outcome. KICD lists the skill outcomes first and the
    affective one last, so skills are taken two at a time in order. An odd
    leftover skill is paired with the one before it (a deliberate
    revisit), never dropped. Activities are shared out across the topics,
    one question each; resources and assessment methods apply to all."""
    name = (sub.get("substrand_name") or "").strip()
    outcomes = _split_items(sub.get("learning_outcomes"))
    experiences = _split_items(sub.get("learning_experiences"))
    questions = _split_items(sub.get("key_inquiry_questions"))
    resources = _split_items(sub.get("learning_resources"))
    assessment = _split_items(sub.get("assessment_methods"))

    swahili = _is_kiswahili(outcomes)
    skills = list(outcomes)
    final = None
    if len(skills) > 1 and (_AFFECTIVE.match(skills[-1]) or (swahili and _AFFECTIVE_SW.match(skills[-1]))):
        final = skills.pop()
    if final is None:
        final = (f"Kuonea fahari umuhimu wa {name} katika maisha ya kila siku" if swahili
                 else f"Appreciate the use of {name.lower()} in real life")
    if not skills:
        return [{"title": name, "outcomes": [], "experiences": experiences, "kiq": (questions or [""])[0],
                 "resources": resources, "assessment": assessment, "weight": 1, "incomplete": True}]

    pad = (f"Kushiriki kikamilifu katika shughuli za ujifunzaji kuhusu {name}" if swahili
           else f"Participate actively in learning activities on {name.lower()}")
    groups = []
    for i in range(0, len(skills), 2):
        grp = skills[i:i + 2]
        if len(grp) == 1:
            grp = [skills[i - 1], skills[i]] if i > 0 else [skills[i], pad]
        groups.append((skills[i], grp + [final]))

    exp_chunks = _chunk(experiences, len(groups))
    q_chunks = _chunk(questions, len(groups))
    units = []
    for idx, (lead_skill, outs) in enumerate(groups):
        units.append({
            "title": _topic_title(lead_skill), "outcomes": outs, "experiences": exp_chunks[idx],
            "kiq": (q_chunks[idx] or [""])[0], "resources": resources, "assessment": assessment,
            "weight": 1, "incomplete": False,
        })
    return units


def curated_units(topic_rows):
    units = []
    for r in topic_rows:
        units.append({
            "title": r["title"], "outcomes": _split_items(r["outcomes"]), "experiences": _split_items(r["experiences"]),
            "kiq": (_split_items(r["key_inquiry_question"]) or [""])[0], "resources": _split_items(r["resources"]),
            "assessment": _split_items(r["assessment"]), "weight": max(1, r["lessons"] or 1), "incomplete": False,
        })
    return units


def _units_for(cur, subs):
    """{sub-strand id: [lesson units]} — curated topics where the library
    has them, derived from the KICD outcomes where it doesn't."""
    ids = [x["id"] for x in subs]
    topics = {}
    if ids:
        cur.execute("SELECT * FROM curriculum_lesson_topics WHERE substrand_id = ANY(%s) ORDER BY substrand_id, sort_order, id;", (ids,))
        for r in cur.fetchall():
            topics.setdefault(r["substrand_id"], []).append(r)
    return {x["id"]: (curated_units(topics[x["id"]]) if topics.get(x["id"]) else derive_lesson_units(x)) for x in subs}


def _unit_cells(sub, unit):
    title = (unit.get("title") or "").strip()
    sub_name = (sub.get("substrand_name") or "").strip()
    sub_label = sub_name if (not title or title.lower() == sub_name.lower()) else f"{sub_name} - {title}"
    swahili = _is_kiswahili(unit["outcomes"])
    outcomes_lead = OUTCOMES_LEAD_SW if swahili else OUTCOMES_LEAD
    experiences_lead = EXPERIENCES_LEAD_SW if swahili else EXPERIENCES_LEAD
    return {
        "strand": (sub.get("strand_name") or "").strip().upper(),
        "sub_strand": sub_label,
        "learning_outcomes": (outcomes_lead + "\n" + _bullets(unit["outcomes"])) if unit["outcomes"] else "",
        "learning_experiences": (experiences_lead + "\n" + _bullets(unit["experiences"])) if unit["experiences"] else "",
        "key_inquiry_questions": unit.get("kiq") or "",
        "learning_resources": _bullets(unit["resources"]),
        "assessment_methods": _bullets(unit["assessment"]),
    }


# KICD weekly lesson allocation by level, from the "Lesson allocation" table at the
# front of the 2024 reviewed curriculum designs (the same table appears in every
# design of a level: Grades 1-3, 4-6 and 7-9). Subjects are matched by a canonical
# key so "Integrated Science", "Science and Technology" etc. all resolve correctly
# for their level. The Pastoral/Religious Instruction Programme (1 lesson at Lower
# and Upper Primary) is not a learning area and has no scheme of work.
KICD_LESSONS_PER_WEEK = {
    "Lower Primary": {"indigenous": 2, "kiswahili": 4, "english": 5, "mathematics": 5, "religious": 3, "environmental": 4, "creative": 7},
    "Upper Primary": {"english": 5, "kiswahili": 4, "mathematics": 5, "religious": 3, "science": 4, "agriculture": 4, "social": 3, "creative": 6},
    "Junior School": {"english": 5, "kiswahili": 4, "mathematics": 5, "religious": 4, "social": 4, "science": 5, "pretechnical": 4, "agriculture": 4, "creative": 5},
}


def canonical_subject(name):
    """'Christian Religious Education' -> 'religious', 'Integrated Science' and
    'Science and Technology' -> 'science', 'Kenya Sign Language' -> 'kiswahili'
    (KSL replaces Kiswahili, with the same allocation). Unknown names pass through."""
    k = re.sub(r"[^a-z]", "", (name or "").lower())
    if "pretechnical" in k:
        return "pretechnical"
    if "indigenous" in k:
        return "indigenous"
    if "kiswahili" in k or "signlanguage" in k or k == "ksl":
        return "kiswahili"
    if "english" in k:
        return "english"
    if "math" in k:
        return "mathematics"
    if "religious" in k or k in ("cre", "ire", "hre"):
        return "religious"
    if "environmental" in k:
        return "environmental"
    if "creative" in k:
        return "creative"
    if "science" in k:
        return "science"
    if "social" in k:
        return "social"
    if "agricultur" in k:
        return "agriculture"
    return k


def kicd_lessons_per_week(level, subject):
    """KICD's weekly lessons for a learning area at a level, or 0 if unknown."""
    return KICD_LESSONS_PER_WEEK.get(level, {}).get(canonical_subject(subject), 0)


def plan_term(weeks, lessons_per_week, midterm_on, midterm_week, midterm_days, assess_weeks, closing_weeks, start_week=1, start_lesson=1):
    """Lays the term out week by week.

    The last `closing_weeks` weeks are closing, the `assess_weeks` before
    them are end-term assessment, and everything else is teaching. A
    mid-term break lands on one teaching week: a full week (5 days) has no
    lessons; a shorter break keeps the week but takes lessons off it in
    proportion to the days lost (4 lessons/week, 2 days off -> 2 lessons)."""
    plan = []
    for w in range(1, weeks + 1):
        if w > weeks - closing_weeks:
            kind = "closing"
        elif w > weeks - closing_weeks - assess_weeks:
            kind = "assess"
        else:
            kind = "teach"
        plan.append({"week": w, "kind": kind, "capacity": lessons_per_week if kind == "teach" else 0, "break_days": 0})
    if midterm_on and 1 <= midterm_week <= weeks and plan[midterm_week - 1]["kind"] == "teach":
        days = max(1, min(5, midterm_days))
        wk = plan[midterm_week - 1]
        if days >= 5:
            wk["kind"], wk["capacity"] = "midterm", 0
        else:
            wk["capacity"] = max(0, lessons_per_week - int(lessons_per_week * days / 5 + 0.5))
            wk["break_days"] = days
    for wk in plan:
        wk["first"] = 1
        if wk["week"] < start_week and wk["kind"] in ("teach", "midterm"):
            wk["kind"], wk["capacity"] = "opening", 0
        elif wk["week"] == start_week and wk["kind"] == "teach" and start_lesson > 1:
            wk["first"] = min(start_lesson, lessons_per_week)
            wk["capacity"] = max(0, min(wk["capacity"], lessons_per_week - wk["first"] + 1))
    return plan


def _note_row(week, strand, text):
    return {"week_number": str(week), "lesson_number": "", "strand": strand, "sub_strand": "", "learning_outcomes": "",
            "learning_experiences": text, "key_inquiry_questions": "", "learning_resources": "", "assessment_methods": "", "reflection": ""}


def build_scheme_rows(blocks, plan, lessons_per_week):
    """blocks = [(sub-strand, lesson units, lessons allotted)] in teaching
    order; plan = plan_term(...). Lessons are poured into the teaching
    weeks in order (each lesson topic repeats over the lessons it is
    given, as in the printed scheme); mid-term break, assessment and
    closing weeks get their own rows at their real week numbers. Lessons
    that don't fit run on past the end of the term."""
    lessons = []
    for sub, units, n in blocks:
        per_unit = _fit_lessons([u.get("weight", 1) for u in units], max(n, len(units)))
        for unit, count in zip(units, per_unit):
            lessons.extend([_unit_cells(sub, unit)] * count)

    rows, idx = [], 0
    for wk in plan:
        if wk["kind"] == "teach":
            if wk["first"] > 1:
                rows.append(_note_row(wk["week"], "OPENING", "Opening of school and opener assessment."))
            for lesson_no in range(wk["first"], wk["first"] + wk["capacity"]):
                if idx >= len(lessons):
                    break
                rows.append(dict(lessons[idx], week_number=str(wk["week"]), lesson_number=str(lesson_no), reflection=""))
                idx += 1
            if wk["break_days"]:
                rows.append(_note_row(wk["week"], "MID-TERM BREAK", f"Mid-term break ({wk['break_days']} day(s) off this week)."))
        elif wk["kind"] == "opening":
            rows.append(_note_row(wk["week"], "OPENING", "Opening of school and opener assessment."))
        elif wk["kind"] == "midterm":
            rows.append(_note_row(wk["week"], "MID-TERM BREAK", "Mid-term break."))
        elif wk["kind"] == "assess":
            rows.append(_note_row(wk["week"], "END-TERM ASSESSMENT", "End-of-term assessments."))
        else:
            rows.append(_note_row(wk["week"], "CLOSING", "Closing of school."))

    lpw = max(1, lessons_per_week)
    extra = 0
    while idx < len(lessons):
        rows.append(dict(lessons[idx], week_number=str(len(plan) + 1 + extra // lpw), lesson_number=str(extra % lpw + 1), reflection=""))
        idx += 1
        extra += 1
    return rows


def _grade_sort_key(name):
    m = re.search(r"(\d+)", name or "")
    return (int(m.group(1)) if m else 99, name or "")


def _level_sort_key(level):
    return CURRICULUM_LEVELS.index(level) if level in CURRICULUM_LEVELS else len(CURRICULUM_LEVELS)


def _json_for_script(obj):
    return json.dumps(obj).replace("</", "<\\/")


def _int_in_range(value, default, low, high):
    try:
        v = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, v))


# ============================================================
# Library queries
# ============================================================

def _library_tree(cur):
    """{level: {grade: [subject, ...]}} for every combination in the library."""
    cur.execute("""
        SELECT education_level, MIN(grade_name) AS grade_name, MIN(subject_name) AS subject_name
        FROM curriculum_strands GROUP BY education_level, grade_key, subject_key;
    """)
    tree = {}
    for r in cur.fetchall():
        tree.setdefault(r["education_level"], {}).setdefault(r["grade_name"], []).append(r["subject_name"])
    ordered = {}
    for level in sorted(tree.keys(), key=_level_sort_key):
        ordered[level] = {}
        for grade in sorted(tree[level].keys(), key=_grade_sort_key):
            ordered[level][grade] = sorted(tree[level][grade])
    return ordered


TERM_WEIGHTS = [13, 13, 10]   # a year's content is shared across the terms in proportion to their usual length


def recommend_terms(lessons):
    """For a year's sub-strands in curriculum order (with their lesson
    counts), returns the term (1, 2 or 3) each belongs in. The year is cut
    in proportion to the term lengths and each sub-strand goes to the term
    in which its middle lesson falls, so none is ever split."""
    total = sum(lessons)
    if total <= 0:
        return [0] * len(lessons)
    weight = sum(TERM_WEIGHTS)
    bounds = [sum(TERM_WEIGHTS[:i + 1]) / weight * total for i in range(len(TERM_WEIGHTS))]
    out, cumulative = [], 0
    for n in lessons:
        middle = cumulative + n / 2
        cumulative += n
        out.append(next((i + 1 for i, b in enumerate(bounds) if middle < b), len(TERM_WEIGHTS)))
    return out


def _library_outline(cur, level, grade, subject):
    cur.execute("""
        SELECT st.id AS strand_id, st.strand_number, st.strand_name,
               ss.id AS sub_id, ss.substrand_number, ss.substrand_name, ss.suggested_lessons, ss.learning_outcomes,
               ss.learning_experiences, ss.key_inquiry_questions, ss.learning_resources, ss.assessment_methods
        FROM curriculum_strands st
        JOIN curriculum_substrands ss ON ss.strand_id = st.id
        WHERE st.education_level = %s AND st.grade_key = %s AND st.subject_key = %s
        ORDER BY st.sort_order, st.id, ss.sort_order, ss.id;
    """, (level, _normalize_match_key(grade), _normalize_match_key(subject)))
    rows = cur.fetchall()
    units = _units_for(cur, [{"id": r["sub_id"], "substrand_name": r["substrand_name"], "learning_outcomes": r["learning_outcomes"],
                              "learning_experiences": r["learning_experiences"], "key_inquiry_questions": r["key_inquiry_questions"],
                              "learning_resources": r["learning_resources"], "assessment_methods": r["assessment_methods"]} for r in rows])
    cur.execute("SELECT DISTINCT substrand_id FROM curriculum_lesson_topics WHERE substrand_id = ANY(%s);", ([r["sub_id"] for r in rows],))
    curated_ids = {r["substrand_id"] for r in cur.fetchall()}

    strands = []
    index = {}
    for r in rows:
        if r["strand_id"] not in index:
            index[r["strand_id"]] = {"id": r["strand_id"], "number": r["strand_number"] or "", "name": r["strand_name"], "subs": []}
            strands.append(index[r["strand_id"]])
        u = units[r["sub_id"]]
        minimum = len(u)
        if r["sub_id"] in curated_ids:
            default = sum(x["weight"] for x in u)
        else:
            default = max(r["suggested_lessons"], minimum)
        index[r["strand_id"]]["subs"].append({
            "id": r["sub_id"], "number": r["substrand_number"] or "", "name": r["substrand_name"],
            "lessons": min(default, MAX_LESSONS_PER_SUBSTRAND), "min": minimum,
            "warn": "no outcomes in library" if any(x.get("incomplete") for x in u) else "", "rec": 0,
        })
    flat = [sub for st in strands for sub in st["subs"]]
    for sub, term_no in zip(flat, recommend_terms([x["lessons"] for x in flat])):
        sub["rec"] = term_no
    return strands


# ============================================================
# Teacher / admin — the builder
# ============================================================

BUILDER_PAGE = """
<!DOCTYPE html>
<html>
<head>__HEAD__<title>Elimu Hub | Create Scheme of Work</title></head>
<body class="bg-slate-100 min-h-screen p-4 sm:p-8">
<div class="max-w-4xl mx-auto space-y-4 pb-28">
    <a href="__BACK_URL__" class="text-slate-500 hover:text-slate-700 text-xs font-bold inline-block">← Back</a>
    <div class="bg-white p-6 rounded-2xl border shadow-xs">
        <h2 class="text-lg font-black text-slate-800">✨ Create a Scheme of Work</h2>
        <p class="text-xs text-slate-400 mt-1">Choose the class, tick only the strands and sub-strands you want to cover, and Elimu Hub lays the lessons out week by week using the KICD curriculum. You can edit everything afterwards.</p>
    </div>

    __PICKS__

    <form id="builderForm" method="post" action="/api/v1/schemes/builder/__SID__/generate" class="space-y-4">
        <div class="bg-white p-5 rounded-2xl border shadow-xs">
            <h3 class="text-sm font-black text-slate-700 mb-3">1 · Class and term</h3>
            <div class="grid grid-cols-2 sm:grid-cols-4 gap-3">
                <div><label class="text-xs font-bold text-slate-600 block mb-1">Level</label><select id="level" name="level" class="w-full border p-2.5 rounded-xl text-sm bg-white"></select></div>
                <div><label class="text-xs font-bold text-slate-600 block mb-1">Grade</label><select id="grade" name="grade_name" class="w-full border p-2.5 rounded-xl text-sm bg-white"></select></div>
                <div class="col-span-2"><label class="text-xs font-bold text-slate-600 block mb-1">Learning Area / Subject</label><select id="subject" name="subject_name" class="w-full border p-2.5 rounded-xl text-sm bg-white"></select></div>
                <div><label class="text-xs font-bold text-slate-600 block mb-1">Stream</label><select id="stream" name="stream" class="w-full border p-2.5 rounded-xl text-sm bg-white"></select></div>
                <div><label class="text-xs font-bold text-slate-600 block mb-1">Term</label><select id="term" name="term" class="w-full border p-2.5 rounded-xl text-sm bg-white"></select></div>
                <div><label class="text-xs font-bold text-slate-600 block mb-1">Year</label><input id="year" name="year" type="number" value="__YEAR__" class="w-full border p-2.5 rounded-xl text-sm"></div>
                __TEACHER_FIELD__
                <div class="col-span-2 sm:col-span-3"><label for="textbook" class="text-xs font-bold text-slate-600 block mb-1">Textbooks (up to 6, listed first under learning resources)</label>
                    <select id="textbookList" class="w-full border p-2.5 rounded-xl text-sm bg-white"><option value="">Choose a class and subject first</option></select>
                    <div class="flex gap-2 mt-2"><input id="textbook" name="textbook" maxlength="200" autocomplete="off" placeholder="Not listed? Type the title" class="flex-1 min-w-0 border p-2.5 rounded-xl text-sm"><button type="button" id="addBook" class="bg-emerald-700 text-white font-bold px-4 rounded-xl text-sm">Add book</button></div>
                    <ul id="chosenBooks" class="mt-2 space-y-1"></ul></div>
            </div>
            <div id="existingBanner" class="hidden mt-3 p-3 bg-emerald-50 border border-emerald-200 rounded-xl text-xs text-emerald-900"></div>
            <h3 class="text-sm font-black text-slate-700 mt-5 mb-3">Term calendar</h3>
            <div class="grid grid-cols-2 sm:grid-cols-4 gap-3">
                <div><label class="text-xs font-bold text-slate-600 block mb-1">Weeks in term</label><input id="weeks" name="weeks" type="number" min="1" max="20" class="w-full border p-2.5 rounded-xl text-sm"></div>
                <div><label class="text-xs font-bold text-slate-600 block mb-1">Lessons per week</label><input id="lpw" name="lessons_per_week" type="number" min="1" max="15" value="4" class="w-full border p-2.5 rounded-xl text-sm"><p id="lpwHint" class="text-[11px] mt-1 text-slate-400"></p></div>
                <div><label class="text-xs font-bold text-slate-600 block mb-1">End-term assessment weeks</label><input id="assess" name="assess_weeks" type="number" min="0" max="3" value="1" class="w-full border p-2.5 rounded-xl text-sm"></div>
                <div><label class="text-xs font-bold text-slate-600 block mb-1">Closing weeks</label><input id="closing" name="closing_weeks" type="number" min="0" max="2" value="1" class="w-full border p-2.5 rounded-xl text-sm"></div>
            </div>
            <div class="mt-3 p-3 bg-emerald-50 border border-emerald-200 rounded-xl flex flex-wrap items-center gap-3 text-xs text-emerald-900">
                <b>Teaching starts</b> <label>Week <input name="start_week" type="number" min="1" max="20" value="1" class="w-16 border p-1.5 rounded-lg bg-white"></label>
                <label>Lesson <input name="start_lesson" type="number" min="1" max="15" value="1" class="w-16 border p-1.5 rounded-lg bg-white"></label>
                <span>Use this for late opening or opener exams.</span></div>
            <div class="mt-3 p-3 bg-amber-50 border border-amber-200 rounded-xl flex flex-wrap items-center gap-3 text-xs text-amber-900">
                <label class="font-bold flex items-center gap-2"><input type="checkbox" id="midOn" name="midterm" value="1" checked> Mid-term break</label>
                <span>in week</span><input id="midWeek" name="midterm_week" type="number" min="1" max="20" class="w-16 border p-1.5 rounded-lg bg-white">
                <span>lasting</span>
                <select id="midDays" name="midterm_days" class="border p-1.5 rounded-lg bg-white">
                    <option value="5">a full week</option><option value="4">4 days</option><option value="3">3 days</option><option value="2">2 days</option><option value="1">1 day</option>
                </select>
            </div>
            <div id="weekStrip" class="flex flex-wrap gap-1 mt-3"></div>
            <p class="text-[11px] text-slate-400 mt-2">Weeks, breaks and lessons per week are starting points — set them to match your school's calendar and timetable. A short break takes lessons off that week in proportion to the days lost.</p>
        </div>

        <div id="outlineCard" class="hidden bg-white p-5 rounded-2xl border shadow-xs">
            <div class="flex items-center justify-between flex-wrap gap-2 mb-3">
                <h3 class="text-sm font-black text-slate-700">2 · Pick strands and sub-strands</h3>
                <div class="flex items-center gap-2 text-xs font-bold">
                    <button type="button" id="recBtn" class="bg-emerald-700 hover:bg-emerald-800 text-white px-3 py-1.5 rounded-lg">★ Recommended for this term</button>
                    <button type="button" id="quickAll" class="bg-indigo-700 hover:bg-indigo-800 text-white px-3 py-1.5 rounded-lg">⚡ Everything, fitted to the term</button>
                    <button type="button" id="clearAll" class="bg-slate-100 hover:bg-slate-200 text-slate-600 px-3 py-1.5 rounded-lg">Clear</button>
                </div>
            </div>
            <label class="flex items-center gap-2 text-xs text-slate-600 mb-3"><input type="checkbox" id="fit" name="fit" value="1" checked> Adjust lesson counts automatically so the scheme fills the term exactly</label>
            <div id="outlineMsg" class="text-sm text-slate-400 italic"></div>
            <div id="outline" class="space-y-3"></div>
        </div>

        <input type="hidden" name="selection" id="selection">
        <div class="fixed bottom-0 left-0 right-0 bg-white border-t shadow-lg p-3 sm:p-4">
            <div class="max-w-4xl mx-auto flex items-center justify-between gap-3 flex-wrap">
                <p id="summary" class="text-xs font-semibold text-slate-600">Choose a subject to begin.</p>
                <button type="submit" id="generateBtn" disabled class="bg-emerald-700 hover:bg-emerald-800 disabled:bg-slate-300 text-white font-bold px-6 py-3 rounded-xl text-sm transition">Generate Scheme →</button>
            </div>
        </div>
    </form>
</div>

<script>
const SID = __SID__;
const TREE = __TREE__;
const STREAMS = __STREAMS__;
const PREFILL = __PREFILL__;
const TERMS = __TERMS__;
const TERM_WEEKS = __TERM_WEEKS__;
const $ = id => document.getElementById(id);
let outline = [];
let weeksTouched = false;

function fillSelect(sel, values, wanted) {
    sel.innerHTML = '';
    values.forEach(v => { const o = document.createElement('option'); o.value = v; o.textContent = v; sel.appendChild(o); });
    if (wanted && values.includes(wanted)) sel.value = wanted;
}
function onLevel(wantedGrade, wantedSubject, wantedStream) {
    const level = $('level').value;
    fillSelect($('grade'), Object.keys(TREE[level] || {}), wantedGrade);
    onGrade(wantedSubject, wantedStream);
}
function onGrade(wantedSubject, wantedStream) {
    const level = $('level').value, grade = $('grade').value;
    fillSelect($('subject'), (TREE[level] || {})[grade] || [], wantedSubject);
    fillSelect($('stream'), ['ALL'].concat(STREAMS[grade] || []), wantedStream);
    loadOutline();
}
let textbookRequest = 0;
// Each chosen book is sent as its own hidden "textbook" field.
function addBook(title) {
    title = (title || '').trim();
    const list = $('chosenBooks');
    if (!title || list.children.length >= 6 || [...list.querySelectorAll('input')].some(i => i.value === title)) return;
    const li = document.createElement('li'), name = document.createElement('span'), x = document.createElement('button'), h = document.createElement('input');
    li.className = 'flex justify-between items-center gap-2 bg-emerald-50 border border-emerald-200 rounded-lg px-3 py-2 text-sm';
    name.textContent = title; h.type = 'hidden'; h.name = 'textbook'; h.value = title;
    x.type = 'button'; x.textContent = 'Remove'; x.className = 'text-rose-600 font-bold text-xs'; x.onclick = () => li.remove();
    li.append(name, h, x); list.append(li);
}
function takeTypedBook() { addBook($('textbook').value); $('textbook').value = ''; }
$('addBook').onclick = takeTypedBook;
$('textbookList').onchange = () => { addBook($('textbookList').value); $('textbookList').value = ''; };
$('textbook').onkeydown = e => { if (e.key === 'Enter') { e.preventDefault(); takeTypedBook(); } };
async function loadTextbooks() {
    const mine = ++textbookRequest, grade = $('grade').value, subject = $('subject').value;
    $('textbook').value = ''; $('textbookList').length = 0; $('textbookList').add(new Option('Choose a class and subject first', '')); $('chosenBooks').innerHTML = '';
    if (!grade || !subject) return;
    try {
        const q = new URLSearchParams({ grade, subject });
        const d = await (await fetch(`/api/v1/schemes/library/${SID}/textbooks?` + q, { credentials: 'same-origin' })).json();
        if (mine !== textbookRequest) return;
        $('textbookList').options[0].text = d.options.length ? 'Select a textbook…' : 'No listed books: type the title below';
        d.options.forEach(t => $('textbookList').add(new Option(t, t)));
        d.saved.forEach(addBook);
    } catch (e) { /* titles can still be typed */ }
}
async function loadOutline() {
    loadTextbooks();
    const level = $('level').value, grade = $('grade').value, subject = $('subject').value;
    outline = [];
    refreshAllocation(); renderStrip();
    if (!level || !grade || !subject) { $('outlineCard').classList.add('hidden'); updateSummary(); return; }
    $('outlineCard').classList.remove('hidden');
    $('outlineMsg').textContent = 'Loading curriculum…';
    $('outline').innerHTML = '';
    try {
        const url = `/api/v1/schemes/library/${SID}/outline?level=${encodeURIComponent(level)}&grade=${encodeURIComponent(grade)}&subject=${encodeURIComponent(subject)}`;
        const r = await fetch(url, { credentials: 'same-origin' });
        const data = await r.json();
        outline = data.strands.map(st => ({
            id: st.id, number: st.number, name: st.name,
            subs: st.subs.map(s => ({ id: s.id, number: s.number, name: s.name, lessons: s.lessons, min: s.min || 1, warn: s.warn || '', rec: s.rec || 0, checked: false }))
        }));
        $('outlineMsg').textContent = outline.length ? '' : 'This subject has no strands in the library yet.';
        if (!selTouched) applyRecommended();
    } catch (e) {
        $('outlineMsg').textContent = 'Could not load the curriculum — please refresh the page and sign in again if asked.';
    }
    renderOutline(); updateSummary(); checkExisting();
}
function mk(tag, cls, text) { const e = document.createElement(tag); if (cls) e.className = cls; if (text !== undefined) e.textContent = text; return e; }
function moveItem(arr, i, d) { const j = i + d; if (j < 0 || j >= arr.length) return; const t = arr[i]; arr[i] = arr[j]; arr[j] = t; renderOutline(); updateSummary(); }
function renderOutline() {
    const root = $('outline'); root.innerHTML = '';
    outline.forEach((st, si) => {
        const box = mk('div', 'border rounded-xl overflow-hidden');
        const head = mk('div', 'bg-slate-50 px-3 py-2 flex items-center gap-2');
        const all = mk('input'); all.type = 'checkbox';
        all.checked = st.subs.length > 0 && st.subs.every(s => s.checked);
        all.onchange = () => { selTouched = true; st.subs.forEach(s => s.checked = all.checked); renderOutline(); updateSummary(); };
        head.appendChild(all);
        head.appendChild(mk('span', 'text-sm font-bold text-slate-800 flex-1', (st.number ? st.number + ' ' : '') + st.name));
        const up = mk('button', 'text-slate-400 hover:text-slate-700 text-xs px-1', '▲'); up.type = 'button'; up.onclick = () => moveItem(outline, si, -1);
        const dn = mk('button', 'text-slate-400 hover:text-slate-700 text-xs px-1', '▼'); dn.type = 'button'; dn.onclick = () => moveItem(outline, si, 1);
        head.appendChild(up); head.appendChild(dn);
        box.appendChild(head);
        st.subs.forEach((s, ji) => {
            const row = mk('div', 'px-3 py-2 flex items-center gap-2 border-t');
            const cb = mk('input'); cb.type = 'checkbox'; cb.checked = s.checked;
            cb.onchange = () => { selTouched = true; s.checked = cb.checked; renderOutline(); updateSummary(); };
            row.appendChild(cb);
            const lab = mk('span', 'text-sm text-slate-700 flex-1', (s.number ? s.number + ' ' : '') + s.name);
            if (s.warn) lab.appendChild(mk('span', 'ml-2 text-[10px] font-bold text-amber-600', '⚠ ' + s.warn));
            row.appendChild(lab);
            const n = mk('input', 'w-16 border p-1.5 rounded-lg text-sm text-center'); n.type = 'number'; n.min = s.min || 1; n.max = 60; n.value = s.lessons; n.title = 'At least ' + (s.min || 1) + ' lesson(s) so every outcome is covered';
            n.oninput = () => { s.lessons = Math.max(s.min || 1, parseInt(n.value) || 1); updateSummary(); };
            n.onblur = () => { n.value = s.lessons; };
            row.appendChild(n); row.appendChild(mk('span', 'text-[11px] text-slate-400', 'lessons'));
            const u = mk('button', 'text-slate-400 hover:text-slate-700 text-xs px-1', '▲'); u.type = 'button'; u.onclick = () => moveItem(st.subs, ji, -1);
            const d = mk('button', 'text-slate-400 hover:text-slate-700 text-xs px-1', '▼'); d.type = 'button'; d.onclick = () => moveItem(st.subs, ji, 1);
            row.appendChild(u); row.appendChild(d);
            box.appendChild(row);
        });
        root.appendChild(box);
    });
}
function selectedSubs() { const out = []; outline.forEach(st => st.subs.forEach(s => { if (s.checked) out.push(s); })); return out; }
const KICD_ALLOC = __ALLOC__;
let midTouched = false, lpwTouched = !!PREFILL.lpw;
function canonicalSubject(name) {
    const k = (name || '').toLowerCase().replace(/[^a-z]/g, '');
    if (k.includes('pretechnical')) return 'pretechnical';
    if (k.includes('indigenous')) return 'indigenous';
    if (k.includes('kiswahili') || k.includes('signlanguage') || k === 'ksl') return 'kiswahili';
    if (k.includes('english')) return 'english';
    if (k.includes('math')) return 'mathematics';
    if (k.includes('religious') || ['cre', 'ire', 'hre'].includes(k)) return 'religious';
    if (k.includes('environmental')) return 'environmental';
    if (k.includes('creative')) return 'creative';
    if (k.includes('science')) return 'science';
    if (k.includes('social')) return 'social';
    if (k.includes('agricultur')) return 'agriculture';
    return k;
}
function kicdAllocation() { const t = KICD_ALLOC[$('level').value]; return t ? (t[canonicalSubject($('subject').value)] || 0) : 0; }
function planWeeks() {
    const W = parseInt($('weeks').value) || 0, lpw = parseInt($('lpw').value) || 0;
    const closing = parseInt($('closing').value) || 0, assess = parseInt($('assess').value) || 0;
    const plan = [];
    for (let w = 1; w <= W; w++) {
        const kind = w > W - closing ? 'closing' : (w > W - closing - assess ? 'assess' : 'teach');
        plan.push({ week: w, kind, cap: kind === 'teach' ? lpw : 0, days: 0 });
    }
    const m = parseInt($('midWeek').value) || 0, d = parseInt($('midDays').value) || 5;
    if ($('midOn').checked && m >= 1 && m <= W && plan[m - 1].kind === 'teach') {
        if (d >= 5) { plan[m - 1].kind = 'midterm'; plan[m - 1].cap = 0; }
        else { plan[m - 1].cap = Math.max(0, lpw - Math.round(lpw * d / 5)); plan[m - 1].days = d; }
    }
    return plan;
}
function availableLessons() { return planWeeks().reduce((a, p) => a + p.cap, 0); }
function renderStrip() {
    const strip = $('weekStrip'); strip.innerHTML = '';
    const style = { teach: 'bg-indigo-50 text-indigo-700 border-indigo-200', midterm: 'bg-amber-100 text-amber-800 border-amber-300', assess: 'bg-rose-50 text-rose-700 border-rose-200', closing: 'bg-slate-100 text-slate-600 border-slate-300' };
    planWeeks().forEach(p => {
        const label = p.kind === 'teach' ? (p.days ? `W${p.week} · ${p.cap} + break` : `W${p.week} · ${p.cap}`) : p.kind === 'midterm' ? `W${p.week} · break` : p.kind === 'assess' ? `W${p.week} · exams` : `W${p.week} · closing`;
        strip.appendChild(mk('span', 'text-[11px] font-bold px-2 py-1 rounded-lg border ' + style[p.kind], label));
    });
}
function refreshAllocation() {
    const a = kicdAllocation(), hint = $('lpwHint');
    if (a && !lpwTouched) $('lpw').value = a;
    const cur = parseInt($('lpw').value) || 0;
    if (!a) { hint.textContent = ''; hint.className = 'text-[11px] mt-1 text-slate-400'; }
    else if (cur < a) { hint.textContent = `Below the KICD allocation of ${a} per week`; hint.className = 'text-[11px] mt-1 text-amber-600 font-bold'; }
    else { hint.textContent = `KICD allocation: ${a} per week`; hint.className = 'text-[11px] mt-1 text-slate-400'; }
}
function onPlanInput() {
    if (!midTouched) $('midWeek').value = Math.ceil((parseInt($('weeks').value) || 13) / 2);
    refreshAllocation(); renderStrip(); updateSummary();
}
function updateSummary() {
    const sel = selectedSubs(), total = sel.reduce((a, s) => a + (s.lessons || 0), 0), avail = availableLessons();
    const fit = $('fit').checked;
    let msg = `${sel.length} sub-strand(s) · ${total} lesson(s) chosen · ${avail} lesson(s) available`;
    let ok = sel.length > 0 && avail > 0;
    if (!sel.length) msg += ' — tick at least one sub-strand';
    else if (fit && sel.reduce((a, s) => a + (s.min || 1), 0) > avail) { msg += ` — these need at least ${sel.reduce((a, s) => a + (s.min || 1), 0)} lessons to cover every outcome`; ok = false; }
    else if (fit && total !== avail) msg += ` — will be adjusted to exactly ${avail}`;
    else if (!fit && total > avail) msg += ` — ${total - avail} lesson(s) will run past the term`;
    else if (!fit && total < avail) msg += ` — ${avail - total} lesson(s) left unplanned`;
    $('summary').textContent = msg;
    $('generateBtn').disabled = !ok;
}
let selTouched = false;
function termNo() { return TERMS.indexOf($('term').value) + 1; }
function applyRecommended() { const t = termNo(); outline.forEach(st => st.subs.forEach(s => { s.checked = s.rec === t; })); }
async function checkExisting() {
    const banner = $('existingBanner'); banner.classList.add('hidden');
    const grade = $('grade').value, subject = $('subject').value;
    if (!grade || !subject) return;
    try {
        const teacher = document.querySelector('[name=teacher_user_id]');
        const q = new URLSearchParams({ grade, subject, stream: $('stream').value || 'ALL', term: $('term').value, year: $('year').value, teacher_user_id: teacher ? teacher.value : '' });
        const d = await (await fetch(`/api/v1/schemes/builder/${SID}/existing?` + q, { credentials: 'same-origin' })).json();
        if (d.url) {
            banner.innerHTML = '';
            banner.appendChild(document.createTextNode('You already have a scheme for this class and term. '));
            const a = mk('a', 'underline font-bold', 'Open it'); a.href = d.url; banner.appendChild(a);
            banner.appendChild(document.createTextNode(' — or carry on to create another.'));
            banner.classList.remove('hidden');
        }
    } catch (e) { /* the check is a convenience only */ }
}
function applyTermWeeks() {
    if (!weeksTouched) { $('weeks').value = TERM_WEEKS[$('term').value] || 13; }
    if (!selTouched) { applyRecommended(); renderOutline(); }
    onPlanInput(); checkExisting();
}

fillSelect($('level'), Object.keys(TREE), PREFILL.level);
fillSelect($('term'), TERMS, PREFILL.term);
if (PREFILL.lpw) $('lpw').value = PREFILL.lpw;
$('weeks').value = TERM_WEEKS[$('term').value] || 13;
$('midWeek').value = Math.ceil(parseInt($('weeks').value) / 2);
$('level').onchange = () => onLevel();
$('grade').onchange = () => onGrade();
$('subject').onchange = () => loadOutline();
$('term').onchange = applyTermWeeks;
$('stream').onchange = checkExisting;
$('year').oninput = checkExisting;
$('weeks').oninput = () => { weeksTouched = true; onPlanInput(); };
$('lpw').oninput = () => { lpwTouched = true; onPlanInput(); };
$('midWeek').oninput = () => { midTouched = true; onPlanInput(); };
['assess', 'closing', 'midOn', 'midDays'].forEach(id => { $(id).oninput = onPlanInput; $(id).onchange = onPlanInput; });
$('fit').oninput = updateSummary; $('fit').onchange = updateSummary;
$('recBtn').onclick = () => { selTouched = false; applyRecommended(); renderOutline(); updateSummary(); };
$('quickAll').onclick = () => { selTouched = true; outline.forEach(st => st.subs.forEach(s => s.checked = true)); $('fit').checked = true; renderOutline(); updateSummary(); };
$('clearAll').onclick = () => { selTouched = true; outline.forEach(st => st.subs.forEach(s => s.checked = false)); renderOutline(); updateSummary(); };
$('builderForm').onsubmit = () => {
    const sel = selectedSubs().map(s => ({ id: s.id, lessons: s.lessons }));
    $('selection').value = JSON.stringify(sel);
    $('generateBtn').disabled = true; $('generateBtn').textContent = 'Generating…';
};
if (Object.keys(TREE).length) { onLevel(PREFILL.grade, PREFILL.subject, PREFILL.stream); }
else { $('outlineCard').classList.remove('hidden'); $('outlineMsg').textContent = 'The curriculum library is empty — ask your Elimu Hub administrator to load it.'; }
</script>
</body>
</html>
"""


@router.get("/schemes/builder/{school_id}", response_class=HTMLResponse)
def scheme_builder_page(school_id: int, request: Request, level: str = "", grade: str = "", subject: str = "",
                        stream: str = "", lpw: int = 0, term: str = ""):
    auth_error = require_school_session(request, school_id)
    if auth_error:
        return auth_error
    viewer = get_current_session_user(request)
    is_staff = bool(viewer and viewer["role"] == "staff")
    if not BUILDER_READY:
        return _unavailable_page()

    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            tree = _library_tree(cur)

            cur.execute("SELECT active_year, active_term FROM school_settings WHERE school_id = %s;", (school_id,))
            settings = cur.fetchone() or {}

            cur.execute("""
                SELECT DISTINCT c.grade_name, s.stream FROM students s JOIN classes c ON s.class_id = c.id
                WHERE s.school_id = %s AND (s.status IS NULL OR s.status != 'GRADUATED')
                  AND s.stream IS NOT NULL AND TRIM(s.stream) <> '' AND UPPER(TRIM(s.stream)) <> 'SINGLE STREAM'
                ORDER BY s.stream ASC;
            """, (school_id,))
            streams = {}
            for r in cur.fetchall():
                streams.setdefault(r["grade_name"], []).append(r["stream"])

            picks_html = ""
            teachers_options = ""
            if is_staff:
                # The timetable module owns this table. If its shape ever differs, the
                # teacher just loses the "Your classes" shortcuts; the builder still opens.
                try:
                    cur.execute("""
                        SELECT a.grade_name, a.education_level, a.stream, a.lessons_per_week, la.name AS subject_name
                        FROM teacher_subject_assignments a JOIN learning_areas la ON la.id = a.learning_area_id
                        WHERE a.school_id = %s AND a.staff_user_id = %s
                        ORDER BY a.education_level, a.grade_name, la.name;
                    """, (school_id, viewer["id"]))
                    assignments = cur.fetchall()
                except Exception:
                    conn.rollback()
                    logger.exception("Scheme builder: could not read the teacher's timetable assignments.")
                    assignments = []

                library_subjects = {}
                for lvl, grades in tree.items():
                    for g, subs in grades.items():
                        for s in subs:
                            library_subjects[(lvl, _normalize_match_key(g), _normalize_match_key(s))] = (g, s)

                cards = ""
                for a in assignments:
                    match = library_subjects.get((a["education_level"], _normalize_match_key(a["grade_name"]), _normalize_match_key(a["subject_name"])))
                    stream_value = "ALL" if (not a["stream"] or a["stream"].strip().upper() in ("SINGLE STREAM", "ALL")) else a["stream"]
                    label = f"{esc(a['grade_name'])} {esc(stream_value) if stream_value != 'ALL' else ''} · {esc(a['subject_name'])} · {a['lessons_per_week']}/wk"
                    if match:
                        from urllib.parse import quote
                        href = (f"/schemes/builder/{school_id}?level={quote(a['education_level'])}&grade={quote(match[0])}"
                                f"&subject={quote(match[1])}&stream={quote(stream_value)}&lpw={a['lessons_per_week']}")
                        cards += f"<a href='{href}' class='bg-indigo-50 hover:bg-indigo-100 border border-indigo-200 text-indigo-800 px-3 py-2 rounded-xl text-xs font-bold transition'>{label}</a>"
                    else:
                        cards += f"<span class='bg-slate-50 border text-slate-400 px-3 py-2 rounded-xl text-xs' title='Not in the curriculum library yet'>{label}</span>"
                if cards:
                    picks_html = f"<div class='bg-white p-5 rounded-2xl border shadow-xs'><h3 class='text-sm font-black text-slate-700 mb-1'>⚡ Your classes</h3><p class='text-[11px] text-slate-400 mb-3'>From your timetable assignments — tap one to start.</p><div class='flex flex-wrap gap-2'>{cards}</div></div>"
            else:
                cur.execute("SELECT id, email, full_name FROM users WHERE school_id = %s AND role = 'staff' AND is_verified = TRUE ORDER BY full_name NULLS LAST, email ASC;", (school_id,))
                teachers_options = "".join(f"<option value='{t['id']}'>{esc(t['full_name'] or t['email'])}</option>" for t in cur.fetchall())

    active_term = term if term in TERMS else (settings.get("active_term") if settings.get("active_term") in TERMS else "Term 1")
    year = settings.get("active_year") or 2026
    teacher_field = ""  # a scheme belongs to whoever creates it; nobody assigns one
    back_url = f"/schemes/my-schemes/{school_id}"

    page = BUILDER_PAGE
    for key, value in {
        "__HEAD__": _HEAD, "__BACK_URL__": back_url, "__PICKS__": picks_html, "__SID__": str(school_id),
        "__YEAR__": str(year), "__TEACHER_FIELD__": teacher_field,
        "__TREE__": _json_for_script(tree), "__STREAMS__": _json_for_script(streams),
        "__PREFILL__": _json_for_script({"level": level, "grade": grade, "subject": subject, "stream": stream,
                                         "lpw": lpw if lpw > 0 else "", "term": active_term}),
        "__TERMS__": _json_for_script(TERMS), "__TERM_WEEKS__": _json_for_script(DEFAULT_TERM_WEEKS), "__ALLOC__": _json_for_script(KICD_LESSONS_PER_WEEK),
    }.items():
        page = page.replace(key, value)
    return page


def _find_existing_scheme(cur, school_id, grade, subject, stream, term, year, teacher_id):
    """A builder scheme already made for this class, term and year by the
    same teacher (or unassigned, for admins), if any."""
    cur.execute("""
        SELECT id, subject_name, grade_name FROM scheme_copies
        WHERE school_id = %s AND source = 'builder' AND stream = %s AND term = %s AND year = %s
          AND teacher_user_id IS NOT DISTINCT FROM %s ORDER BY id;
    """, (school_id, stream, term, year, teacher_id))
    gk, sk = _normalize_match_key(grade), _normalize_match_key(subject)
    for r in cur.fetchall():
        if _normalize_match_key(r["grade_name"]) == gk and _normalize_match_key(r["subject_name"]) == sk:
            return r["id"]
    return None


@router.get("/api/v1/schemes/builder/{school_id}/existing")
def scheme_builder_existing(school_id: int, request: Request, grade: str, subject: str, stream: str = "ALL", term: str = "",
                            year: int = 0, teacher_user_id: str = ""):
    auth_error = require_school_session(request, school_id)
    if auth_error:
        return auth_error
    viewer = get_current_session_user(request)
    teacher_id = viewer["id"]
    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            existing = _find_existing_scheme(cur, school_id, grade, subject, stream or "ALL", term, year, teacher_id)
    return JSONResponse({"url": f"/schemes/edit/{school_id}/{existing}"} if existing else {})


@router.get("/api/v1/schemes/library/{school_id}/outline")
def scheme_library_outline(school_id: int, request: Request, level: str, grade: str, subject: str):
    auth_error = require_school_session(request, school_id)
    if auth_error:
        return auth_error
    if not BUILDER_READY:
        return JSONResponse({"strands": []}, status_code=503)
    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            strands = _library_outline(cur, level, grade, subject)
    return JSONResponse({"strands": strands})


def _textbook_keys(grade, subject):
    return _normalize_match_key(grade), _normalize_match_key(subject)


@router.get("/api/v1/schemes/library/{school_id}/textbooks")
def scheme_textbooks(school_id: int, request: Request, grade: str, subject: str):
    auth_error = require_school_session(request, school_id)
    if auth_error:
        return auth_error
    options = textbooks.suggestions(grade, subject)
    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT title FROM school_textbooks WHERE school_id = %s AND grade_key = %s AND subject_key = %s;",
                        (school_id, *_textbook_keys(grade, subject)))
            row = cur.fetchone()
    return JSONResponse({"options": options, "saved": row["title"].split("\n") if row else []})


@router.post("/api/v1/schemes/builder/{school_id}/generate")
async def scheme_builder_generate(school_id: int, request: Request):
    auth_error = require_school_session(request, school_id)
    if auth_error:
        return auth_error
    if not BUILDER_READY:
        return _unavailable_page()
    viewer = get_current_session_user(request)
    form = await request.form()

    level = (form.get("level") or "").strip()
    grade = (form.get("grade_name") or "").strip()
    subject = (form.get("subject_name") or "").strip()
    stream = (form.get("stream") or "ALL").strip() or "ALL"
    term = (form.get("term") or "").strip()
    year = _int_in_range(form.get("year"), 0, 2000, 2100)
    weeks = _int_in_range(form.get("weeks"), 0, 1, 20)
    lpw = _int_in_range(form.get("lessons_per_week"), 0, 1, 15)
    assess_weeks = _int_in_range(form.get("assess_weeks"), 1, 0, 3)
    closing_weeks = _int_in_range(form.get("closing_weeks"), 1, 0, 2)
    midterm_on = form.get("midterm") == "1"
    midterm_week = _int_in_range(form.get("midterm_week"), 0, 0, 20)
    midterm_days = _int_in_range(form.get("midterm_days"), 5, 1, 5)
    fit = form.get("fit") == "1"
    typed = (" ".join(str(t).split())[:200] for t in form.getlist("textbook"))
    books = list(dict.fromkeys(t for t in typed if t))[:6]

    if level not in CURRICULUM_LEVELS or not grade or not subject:
        raise HTTPException(status_code=400, detail="Please choose a level, grade and subject.")
    if term not in TERMS or not year or not weeks or not lpw:
        raise HTTPException(status_code=400, detail="Please set the term, year, weeks and lessons per week.")
    if assess_weeks + closing_weeks >= weeks:
        raise HTTPException(status_code=400, detail="Assessment and closing weeks must be fewer than the weeks in the term.")
    start_week = _int_in_range(form.get("start_week"), 1, 1, 20)
    start_lesson = _int_in_range(form.get("start_lesson"), 1, 1, 15)
    if start_week > weeks - assess_weeks - closing_weeks or start_lesson > lpw:
        raise HTTPException(status_code=400, detail="Teaching must start in a teaching week, on a lesson within the week.")
    plan = plan_term(weeks, lpw, midterm_on, midterm_week, midterm_days, assess_weeks, closing_weeks, start_week, start_lesson)
    if midterm_on and not (1 <= midterm_week <= weeks and plan[midterm_week - 1]["kind"] in ("midterm",) or (1 <= midterm_week <= weeks and plan[midterm_week - 1]["break_days"])):
        raise HTTPException(status_code=400, detail="The mid-term break must fall in a teaching week, before the end-term assessment weeks.")

    try:
        selection = json.loads(form.get("selection") or "[]")
        assert isinstance(selection, list)
    except (ValueError, AssertionError):
        raise HTTPException(status_code=400, detail="The selection could not be read — please try again.")
    if not selection or len(selection) > MAX_SELECTED_SUBSTRANDS:
        raise HTTPException(status_code=400, detail="Tick at least one sub-strand.")

    requested = []
    seen = set()
    for item in selection:
        try:
            sub_id = int(item["id"])
        except (KeyError, TypeError, ValueError):
            raise HTTPException(status_code=400, detail="The selection contained an invalid item.")
        if sub_id in seen:
            continue
        seen.add(sub_id)
        requested.append((sub_id, _int_in_range(item.get("lessons"), 4, 1, MAX_LESSONS_PER_SUBSTRAND)))

    available = sum(w["capacity"] for w in plan)
    if available <= 0:
        raise HTTPException(status_code=400, detail="The term has no teaching lessons left — check weeks, breaks and lessons per week.")

    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            teacher_id = viewer["id"]

            cur.execute("""
                SELECT ss.*, st.strand_number, st.strand_name, st.subject_name, st.grade_name
                FROM curriculum_substrands ss JOIN curriculum_strands st ON st.id = ss.strand_id
                WHERE ss.id = ANY(%s) AND st.education_level = %s AND st.grade_key = %s AND st.subject_key = %s;
            """, ([r[0] for r in requested], level, _normalize_match_key(grade), _normalize_match_key(subject)))
            found = {r["id"]: r for r in cur.fetchall()}
            if len(found) != len(requested):
                raise HTTPException(status_code=400, detail="Some selected sub-strands do not belong to that subject — please reload and try again.")

            subs = [found[sub_id] for sub_id, _ in requested]
            unit_map = _units_for(cur, subs)
            mins = [len(unit_map[x["id"]]) for x in subs]
            counts = [max(n, m) for (_, n), m in zip(requested, mins)]
            if fit:
                if sum(mins) > available:
                    raise HTTPException(status_code=400, detail=f"Covering every outcome of what you picked needs at least {sum(mins)} lessons, but the term has {available} — tick fewer sub-strands or add lessons per week.")
                counts = _fit_lessons(counts, available, mins)
            rows = build_scheme_rows([(x, unit_map[x["id"]], c) for x, c in zip(subs, counts)], plan, lpw)

            # Teacher name and TSC number are NOT copied onto the scheme: the
            # print page reads them from the school's staff record, so a
            # corrected name or TSC number shows up on every scheme at once.
            first = subs[0]
            if form.get("force") != "1":
                existing_id = _find_existing_scheme(cur, school_id, first["grade_name"], first["subject_name"], stream, term, year, teacher_id)
                if existing_id:
                    hidden = "".join(f"<input type='hidden' name='{esc(k)}' value='{esc(str(v))}'>" for k, v in form.multi_items() if k != "force")
                    return HTMLResponse(f"""<!DOCTYPE html><html><head>{_HEAD}</head><body class="bg-slate-100 p-6"><div class="max-w-md mx-auto bg-white p-8 rounded-2xl border shadow-xs text-center">
                        <h2 class="font-black text-slate-800 mb-2">A scheme for this class already exists</h2>
                        <p class="text-sm text-slate-500 mb-5">{esc(first['subject_name'])} — {esc(first['grade_name'])}, {esc(term)} {year} is already in your schemes of work.</p>
                        <a href="/schemes/edit/{school_id}/{existing_id}" class="block bg-emerald-700 hover:bg-emerald-800 text-white font-bold py-3 rounded-xl text-sm mb-3">Open the existing scheme</a>
                        <form method="post" action="/api/v1/schemes/builder/{school_id}/generate">{hidden}<input type="hidden" name="force" value="1">
                            <button type="submit" class="w-full bg-slate-100 hover:bg-slate-200 text-slate-600 font-bold py-3 rounded-xl text-sm">Create another one anyway</button></form>
                        <a href="javascript:history.back()" class="block text-xs text-slate-400 mt-4">← Back</a></div></body></html>""", status_code=409)
            cur.execute("""
                INSERT INTO scheme_copies (school_id, master_id, subject_name, grade_name, education_level, stream, term, year,
                                           teacher_user_id, imported_by_user_id, source, weeks_planned, lessons_per_week)
                VALUES (%s, NULL, %s, %s, %s, %s, %s, %s, %s, %s, 'builder', %s, %s) RETURNING id;
            """, (school_id, first["subject_name"], first["grade_name"], level, stream, term, year, teacher_id, viewer["id"], weeks, lpw))
            copy_id = cur.fetchone()["id"]

            if books:
                for r in rows:
                    if r["lesson_number"]:  # breaks and exam weeks have no resources
                        r["learning_resources"] = "\n".join([f"- {t}" for t in books] + [r["learning_resources"]]).strip()
                cur.execute("""
                    INSERT INTO school_textbooks (school_id, grade_key, subject_key, title) VALUES (%s, %s, %s, %s)
                    ON CONFLICT (school_id, grade_key, subject_key) DO UPDATE SET title = EXCLUDED.title;
                """, (school_id, *_textbook_keys(grade, subject), "\n".join(books)))
            fields = ("week_number", "lesson_number", "strand", "sub_strand", "learning_outcomes", "learning_experiences",
                      "key_inquiry_questions", "learning_resources", "assessment_methods", "reflection")
            execute_values(cur, f"INSERT INTO scheme_copy_rows (copy_id, sort_order, {', '.join(fields)}) VALUES %s",
                           [(copy_id, i, *(r[f] for f in fields)) for i, r in enumerate(rows)])
            conn.commit()

    return RedirectResponse(url=f"/schemes/edit/{school_id}/{copy_id}?saved=1", status_code=303)


@router.post("/api/v1/schemes/builder/{school_id}/duplicate/{copy_id}")
def scheme_builder_duplicate(school_id: int, copy_id: int, request: Request, term: str = Form(...), year: int = Form(...)):
    """Copies a scheme (rows and all) into another term/year as the current
    teacher's own — the fastest route to a Term 2 scheme from Term 1."""
    auth_error = require_school_session(request, school_id)
    if auth_error:
        return auth_error
    viewer = get_current_session_user(request)
    if term not in TERMS or not (2000 <= year <= 2100):
        raise HTTPException(status_code=400, detail="Choose a valid term and year.")

    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT * FROM scheme_copies WHERE id = %s AND school_id = %s;", (copy_id, school_id))
            original = cur.fetchone()
            if not original:
                raise HTTPException(status_code=404, detail="Scheme not found.")
            if not can_edit_scheme_copy(viewer, original):
                raise HTTPException(status_code=403, detail="This scheme belongs to another teacher.")

            owner = viewer["id"]
            cur.execute("""
                INSERT INTO scheme_copies (school_id, master_id, subject_name, grade_name, education_level, stream, term, year,
                                           teacher_user_id, teacher_name_override, tsc_number_override, imported_by_user_id, source, weeks_planned, lessons_per_week)
                VALUES (%s, NULL, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'builder', %s, %s) RETURNING id;
            """, (school_id, original["subject_name"], original["grade_name"], original["education_level"], original["stream"], term, year,
                  owner, original["teacher_name_override"], original["tsc_number_override"], viewer["id"], original["weeks_planned"], original["lessons_per_week"]))
            new_id = cur.fetchone()["id"]
            cur.execute("""
                INSERT INTO scheme_copy_rows (copy_id, sort_order, week_number, lesson_number, strand, sub_strand, learning_outcomes,
                                              learning_experiences, key_inquiry_questions, learning_resources, assessment_methods, reflection)
                SELECT %s, sort_order, week_number, lesson_number, strand, sub_strand, learning_outcomes,
                       learning_experiences, key_inquiry_questions, learning_resources, assessment_methods, ''
                FROM scheme_copy_rows WHERE copy_id = %s;
            """, (new_id, copy_id))
            conn.commit()

    return RedirectResponse(url=f"/schemes/edit/{school_id}/{new_id}?saved=1", status_code=303)


@router.post("/api/v1/schemes/builder/{school_id}/delete/{copy_id}")
def scheme_builder_delete(school_id: int, copy_id: int, request: Request):
    """Lets a teacher remove a scheme they built themselves. Admins can
    remove any; legacy master-derived copies stay admin-only."""
    auth_error = require_school_session(request, school_id)
    if auth_error:
        return auth_error
    viewer = get_current_session_user(request)
    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT id, teacher_user_id, source FROM scheme_copies WHERE id = %s AND school_id = %s;", (copy_id, school_id))
            row = cur.fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="Scheme not found.")
            if viewer["role"] == "staff" and not (row["source"] == "builder" and row["teacher_user_id"] == viewer["id"]):
                raise HTTPException(status_code=403, detail="You can only delete schemes you created.")
            cur.execute("DELETE FROM scheme_copies WHERE id = %s AND school_id = %s;", (copy_id, school_id))
            conn.commit()
    back = f"/schemes/my-schemes/{school_id}"
    return RedirectResponse(url=back, status_code=303)


# ============================================================
# Super admin — the curriculum library
# ============================================================

def _upsert_substrand(cur, level, grade, subject, strand_number, strand_name, sub_number, sub_name, lessons, content, mode):
    """Inserts a strand + sub-strand into the library and returns the
    sub-strand id. mode='merge' updates an existing sub-strand but never
    blanks out text with an empty cell; mode='skip' leaves anything already
    in the library untouched."""
    grade_key, subject_key = _normalize_match_key(grade), _normalize_match_key(subject)
    cur.execute("""
        INSERT INTO curriculum_strands (education_level, grade_name, subject_name, grade_key, subject_key, strand_number, strand_name, sort_order)
        VALUES (%s, %s, %s, %s, %s, %s, %s,
                (SELECT COALESCE(MAX(sort_order), -1) + 1 FROM curriculum_strands WHERE education_level = %s AND grade_key = %s AND subject_key = %s))
        ON CONFLICT (education_level, grade_key, subject_key, strand_name)
        DO UPDATE SET strand_number = COALESCE(NULLIF(EXCLUDED.strand_number, ''), curriculum_strands.strand_number)
        RETURNING id;
    """, (level, grade, subject, grade_key, subject_key, strand_number, strand_name, level, grade_key, subject_key))
    strand_id = cur.fetchone()["id"]

    values = (strand_id, sub_number, sub_name, lessons, content["outcomes"], content["experiences"], content["kiq"],
              content["resources"], content["assessment"], strand_id)
    if mode == "skip":
        action = "DO NOTHING"
    else:
        action = """DO UPDATE SET
            substrand_number = COALESCE(NULLIF(EXCLUDED.substrand_number, ''), curriculum_substrands.substrand_number),
            suggested_lessons = EXCLUDED.suggested_lessons,
            learning_outcomes = COALESCE(NULLIF(EXCLUDED.learning_outcomes, ''), curriculum_substrands.learning_outcomes),
            learning_experiences = COALESCE(NULLIF(EXCLUDED.learning_experiences, ''), curriculum_substrands.learning_experiences),
            key_inquiry_questions = COALESCE(NULLIF(EXCLUDED.key_inquiry_questions, ''), curriculum_substrands.key_inquiry_questions),
            learning_resources = COALESCE(NULLIF(EXCLUDED.learning_resources, ''), curriculum_substrands.learning_resources),
            assessment_methods = COALESCE(NULLIF(EXCLUDED.assessment_methods, ''), curriculum_substrands.assessment_methods)"""
    cur.execute(f"""
        INSERT INTO curriculum_substrands (strand_id, substrand_number, substrand_name, suggested_lessons, learning_outcomes,
                                           learning_experiences, key_inquiry_questions, learning_resources, assessment_methods, sort_order)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s,
                (SELECT COALESCE(MAX(sort_order), -1) + 1 FROM curriculum_substrands WHERE strand_id = %s))
        ON CONFLICT (strand_id, substrand_name) {action} RETURNING id;
    """, values)
    row = cur.fetchone()
    if row:
        return row["id"]
    cur.execute("SELECT id FROM curriculum_substrands WHERE strand_id = %s AND substrand_name = %s;", (strand_id, sub_name))
    return cur.fetchone()["id"]


def _upsert_topic(cur, substrand_id, title, lessons, content, mode):
    """Adds one lesson topic under a sub-strand ('skip' keeps an existing one)."""
    if mode == "skip":
        action = "DO NOTHING"
    else:
        action = """DO UPDATE SET lessons = EXCLUDED.lessons,
            outcomes = COALESCE(NULLIF(EXCLUDED.outcomes, ''), curriculum_lesson_topics.outcomes),
            experiences = COALESCE(NULLIF(EXCLUDED.experiences, ''), curriculum_lesson_topics.experiences),
            key_inquiry_question = COALESCE(NULLIF(EXCLUDED.key_inquiry_question, ''), curriculum_lesson_topics.key_inquiry_question),
            resources = COALESCE(NULLIF(EXCLUDED.resources, ''), curriculum_lesson_topics.resources),
            assessment = COALESCE(NULLIF(EXCLUDED.assessment, ''), curriculum_lesson_topics.assessment)"""
    cur.execute(f"""
        INSERT INTO curriculum_lesson_topics (substrand_id, title, lessons, outcomes, experiences, key_inquiry_question, resources, assessment, sort_order)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s,
                (SELECT COALESCE(MAX(sort_order), -1) + 1 FROM curriculum_lesson_topics WHERE substrand_id = %s))
        ON CONFLICT (substrand_id, title) {action};
    """, (substrand_id, title, lessons, content["outcomes"], content["experiences"], content["kiq"],
          content["resources"], content["assessment"], substrand_id))


def _split_commas(text):
    """Splits on commas that are not inside brackets: 'Steps (up, down), cards' -> 2 items."""
    out, depth, cur = [], 0, ""
    for ch in text or "":
        if ch in "([":
            depth += 1
        elif ch in ")]":
            depth = max(0, depth - 1)
        if ch == "," and depth == 0:
            out.append(cur.strip())
            cur = ""
        else:
            cur += ch
    out.append(cur.strip())
    return [o for o in out if o]


def _builtin_blocks():
    """kicd_data.CURRICULUM followed by the designs in kicd_designs.json. A
    missing or broken file is logged and never blocks the other one."""
    blocks = []
    try:
        from kicd_data import CURRICULUM
        blocks += CURRICULUM
    except ImportError:
        logger.warning("Scheme builder: kicd_data.py not found.")
    try:
        with open(Path(__file__).with_name("kicd_designs.json"), encoding="utf-8") as f:
            blocks += json.load(f)
    except (OSError, ValueError):
        logger.exception("Scheme builder: kicd_designs.json could not be loaded.")
    return blocks


def seed_builtin_curriculum():
    """Loads the built-in designs (see _builtin_blocks) into the library, ONCE per subject/grade.
    A seed log records what has been loaded, so a restart never re-adds a
    sub-strand the super admin deleted and never touches one they edited;
    rows already in the library are always left as they are."""
    cap = lambda x: x[:1].upper() + x[1:]
    added = 0
    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            for block in _builtin_blocks():
                level = block.get("level")
                if level not in CURRICULUM_LEVELS:
                    continue
                key = f"{level}|{block['grade']}|{block['subject']}|builtin-v1"
                cur.execute("SELECT 1 FROM curriculum_seed_log WHERE seed_key = %s;", (key,))
                if cur.fetchone():
                    continue
                # A subject the school system already holds (CSV import, mined
                # masters, hand edits) is left alone, so nothing is duplicated.
                # Not logged: delete it in the library and restart to load this.
                cur.execute("SELECT 1 FROM curriculum_strands WHERE education_level = %s AND grade_key = %s AND subject_key = %s LIMIT 1;",
                            (level, _normalize_match_key(block["grade"]), _normalize_match_key(block["subject"])))
                if cur.fetchone():
                    logger.warning("Scheme builder: %s %s is already in the library; built-in design not loaded.", block["grade"], block["subject"])
                    continue
                for strand in block["strands"]:
                    for sub in strand["subs"]:
                        _upsert_substrand(
                            cur, level, block["grade"], block["subject"], f"{strand['no']}.0", strand["name"], sub["no"] if "." in str(sub["no"]) else f"{strand['no']}.{sub['no']}", sub["name"],
                            max(1, min(MAX_LESSONS_PER_SUBSTRAND, int(sub.get("lessons") or 4))),
                            {"outcomes": "\n".join(cap(o) for o in sub.get("outcomes", [])),
                             "experiences": "\n".join(cap(e) for e in sub.get("experiences", [])),
                             "kiq": "\n".join(sub.get("kiqs", [])),
                             "resources": "\n".join(cap(r) for r in (sub["resources"] if isinstance(sub.get("resources"), list) else _split_commas(sub.get("resources", "")))),
                             "assessment": "\n".join(a.strip() for a in (sub["assessment"] if isinstance(sub.get("assessment"), list) else (sub.get("assessment") or "").split(";")) if a.strip())},
                            "skip")
                        added += 1
                cur.execute("INSERT INTO curriculum_seed_log (seed_key) VALUES (%s) ON CONFLICT DO NOTHING;", (key,))
                conn.commit()   # per subject, so one bad block cannot undo the rest
    return added


@router.get("/superadmin/curriculum", response_class=HTMLResponse)
def curriculum_overview(request: Request, msg: str = ""):
    auth_error = require_superadmin_session(request)
    if auth_error:
        return auth_error

    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("""
                SELECT st.education_level, MIN(st.grade_name) AS grade_name, MIN(st.subject_name) AS subject_name,
                       COUNT(DISTINCT st.id) AS strands, COUNT(ss.id) AS substrands, COALESCE(SUM(ss.suggested_lessons), 0) AS lessons,
                       COUNT(ss.id) FILTER (WHERE COALESCE(ss.learning_outcomes, '') = '') AS missing_outcomes,
                       (SELECT COUNT(*) FROM curriculum_lesson_topics t2 JOIN curriculum_substrands s2 ON s2.id = t2.substrand_id
                        JOIN curriculum_strands st2 ON st2.id = s2.strand_id
                        WHERE st2.education_level = st.education_level AND st2.grade_key = st.grade_key AND st2.subject_key = st.subject_key) AS topics
                FROM curriculum_strands st LEFT JOIN curriculum_substrands ss ON ss.strand_id = st.id
                GROUP BY st.education_level, st.grade_key, st.subject_key;
            """)
            combos = sorted(cur.fetchall(), key=lambda r: (_level_sort_key(r["education_level"]), _grade_sort_key(r["grade_name"]), r["subject_name"]))

    from urllib.parse import quote
    rows_html = ""
    for c in combos:
        q = f"level={quote(c['education_level'])}&grade={quote(c['grade_name'])}&subject={quote(c['subject_name'])}"
        warn = f"<span class='text-amber-600 font-bold'> · {c['missing_outcomes']} without outcomes</span>" if c["missing_outcomes"] else ""
        rows_html += f"""
        <div class="bg-white rounded-2xl border shadow-xs p-4 flex items-center justify-between flex-wrap gap-2">
            <div>
                <h3 class="text-sm font-bold text-slate-800">{esc(c['subject_name'])} — {esc(c['grade_name'])} <span class="text-slate-400 font-normal">({esc(c['education_level'])})</span></h3>
                <p class="text-xs text-slate-400">{c['strands']} strand(s) · {c['substrands']} sub-strand(s) · {c['topics']} lesson topic(s) · {c['lessons']} suggested lessons{warn}</p>
            </div>
            <div class="flex items-center gap-3">
                <a href="/superadmin/curriculum/edit?{q}" class="text-indigo-700 hover:underline text-xs font-bold">Edit →</a>
                <a href="/superadmin/curriculum/export.csv?{q}" class="text-slate-500 hover:underline text-xs font-bold">CSV</a>
                <form action="/api/v1/superadmin/curriculum/delete" method="post" onsubmit="return confirm('Remove this subject from the library? Schemes teachers already generated are not affected.');">
                    <input type="hidden" name="level" value="{esc(c['education_level'])}"><input type="hidden" name="grade" value="{esc(c['grade_name'])}"><input type="hidden" name="subject" value="{esc(c['subject_name'])}">
                    <button type="submit" class="text-rose-500 hover:text-rose-700 text-xs font-bold">Remove</button>
                </form>
            </div>
        </div>"""

    level_options = "".join(f"<option>{esc(lv)}</option>" for lv in CURRICULUM_LEVELS)
    notice = f"<div class='bg-emerald-50 border border-emerald-200 text-emerald-800 text-xs px-4 py-3 rounded-xl'>{esc(msg)}</div>" if msg else ""

    return f"""
    <!DOCTYPE html><html><head>{_HEAD}<title>Elimu Hub | Curriculum Library</title></head>
    <body class="bg-[#F7F9F8] min-h-screen">
        <header class="bg-white border-b px-6 sm:px-8 py-4">
            <a href="/superadmin/dashboard" class="text-slate-400 hover:text-slate-600 text-xs font-bold block mb-1">← Back to Super Admin Portal</a>
            <h1 class="text-base font-bold text-slate-900">📚 KICD Curriculum Library</h1>
            <p class="text-xs text-slate-400">The strands and sub-strands teachers pick from when they create a scheme of work.</p>
        </header>
        <div class="p-4 sm:p-8 max-w-3xl mx-auto space-y-4">
            {notice}
            <div class="grid sm:grid-cols-2 gap-4">
                <form action="/api/v1/superadmin/curriculum/import" method="post" enctype="multipart/form-data" class="bg-white p-4 rounded-2xl border shadow-xs space-y-2">
                    <h3 class="text-sm font-black text-slate-700">Import from CSV / Excel-saved CSV</h3>
                    <input type="file" name="csv_file" accept=".csv,text/csv" class="w-full border p-2 rounded-xl text-xs bg-white" required>
                    <button type="submit" class="w-full bg-indigo-800 hover:bg-indigo-900 text-white font-bold py-2.5 rounded-xl text-xs transition">Import</button>
                    <a href="/superadmin/curriculum/template.csv" class="text-[11px] text-indigo-700 font-bold hover:underline block">⬇ Download the CSV template</a>
                </form>
                <form action="/api/v1/superadmin/curriculum/from-masters" method="post" class="bg-white p-4 rounded-2xl border shadow-xs space-y-2" onsubmit="return confirm('Add strands and sub-strands found in the uploaded master schemes to the library? Anything already in the library is left untouched.');">
                    <h3 class="text-sm font-black text-slate-700">Build from uploaded master schemes</h3>
                    <p class="text-[11px] text-slate-400">Mines the PDFs you already uploaded for strands, sub-strands, outcomes and activities. Never overwrites existing library entries. Review the results afterwards.</p>
                    <button type="submit" class="w-full bg-slate-800 hover:bg-slate-900 text-white font-bold py-2.5 rounded-xl text-xs transition">Mine uploaded masters</button>
                </form>
            </div>
            <form action="/superadmin/curriculum/edit" method="get" class="bg-white p-4 rounded-2xl border shadow-xs grid grid-cols-2 sm:grid-cols-4 gap-2 items-end">
                <div><label class="text-[11px] font-bold text-slate-500 block mb-1">Level</label><select name="level" class="w-full border p-2 rounded-lg text-sm bg-white">{level_options}</select></div>
                <div><label class="text-[11px] font-bold text-slate-500 block mb-1">Grade</label><input name="grade" placeholder="Grade 8" class="w-full border p-2 rounded-lg text-sm" required></div>
                <div><label class="text-[11px] font-bold text-slate-500 block mb-1">Subject</label><input name="subject" placeholder="Mathematics" class="w-full border p-2 rounded-lg text-sm" required></div>
                <button type="submit" class="bg-emerald-700 hover:bg-emerald-800 text-white font-bold py-2 rounded-lg text-xs transition">+ Add subject</button>
            </form>
            <div class="space-y-3">{rows_html or "<p class='text-slate-400 text-sm italic text-center py-8'>The library is empty — import a CSV or mine the uploaded masters.</p>"}</div>
        </div>
    </body></html>
    """


CSV_COLUMNS = ["level", "grade", "subject", "strand_no", "strand", "substrand_no", "substrand", "lesson_topic", "lessons",
               "learning_outcomes", "learning_experiences", "key_inquiry_questions", "learning_resources", "assessment_methods"]

CSV_ALIASES = {
    "level": ["level", "educationlevel"],
    "grade": ["grade", "gradename", "class"],
    "subject": ["subject", "learningarea", "subjectname"],
    "strand_no": ["strandno", "strandnumber", "strandnum"],
    "strand": ["strand", "strandname"],
    "substrand_no": ["substrandno", "substrandnumber", "substrandnum"],
    "substrand": ["substrand", "substrandname"],
    "lesson_topic": ["lessontopic", "topic", "lessontitle"],
    "lessons": ["lessons", "suggestedlessons", "nooflessons"],
    "learning_outcomes": ["learningoutcomes", "specificlearningoutcomes", "outcomes", "slo"],
    "learning_experiences": ["learningexperiences", "suggestedlearningexperiences", "experiences"],
    "key_inquiry_questions": ["keyinquiryquestions", "keyinquiryquestion", "kiq"],
    "learning_resources": ["learningresources", "resources"],
    "assessment_methods": ["assessmentmethods", "assessment"],
}


def _csv_header_map(fieldnames):
    mapping = {}
    for name in fieldnames or []:
        norm = re.sub(r"[^a-z]", "", (name or "").lower())
        for field, aliases in CSV_ALIASES.items():
            if norm in aliases and field not in mapping.values():
                mapping[name] = field
                break
    return mapping


def _match_level(raw):
    for lv in CURRICULUM_LEVELS:
        if lv.lower() == (raw or "").strip().lower():
            return lv
    return None


@router.get("/superadmin/curriculum/template.csv")
def curriculum_csv_template(request: Request):
    """Two kinds of row share one layout. A row with no lesson_topic is the
    KICD sub-strand (all its outcomes, activities, …). Rows WITH a
    lesson_topic are the curated per-lesson content (exactly three
    outcomes) — optional; without them the builder derives lessons from
    the sub-strand row."""
    auth_error = require_superadmin_session(request)
    if auth_error:
        return auth_error
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(CSV_COLUMNS)
    w.writerow(["Upper Primary", "Grade 5", "Mathematics", "", "EXAMPLE STRAND (delete these rows)", "", "Lines", "", 5,
                "Identify horizontal and vertical lines in different situations\nDraw horizontal and vertical lines in different situations\nAppreciate the use of lines in real life",
                "Identify lines in the classroom\nDraw lines using rulers", "Where are lines used?", "Rulers\nStraight edges", "Oral questions\nWritten exercises"])
    w.writerow(["Upper Primary", "Grade 5", "Mathematics", "", "EXAMPLE STRAND (delete these rows)", "", "Lines", "Identifying and drawing horizontal and vertical lines", 2,
                "Identify horizontal and vertical lines in different situations\nDraw horizontal and vertical lines in different situations\nAppreciate the use of horizontal and vertical lines in real life",
                "Identify lines in the classroom and within the environment\nDraw horizontal and vertical lines using rulers", "Where are horizontal and vertical lines used?",
                "Mentor Mathematics learners book grade 5 page 188-189\nRulers", "Oral questions\nWritten exercises\nObservation"])
    return Response(content="\ufeff" + buf.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": 'attachment; filename="curriculum_template.csv"'})


@router.get("/superadmin/curriculum/export.csv")
def curriculum_csv_export(request: Request, level: str = "", grade: str = "", subject: str = ""):
    auth_error = require_superadmin_session(request)
    if auth_error:
        return auth_error
    where, params = ["1=1"], []
    if level:
        where.append("st.education_level = %s"); params.append(level)
    if grade:
        where.append("st.grade_key = %s"); params.append(_normalize_match_key(grade))
    if subject:
        where.append("st.subject_key = %s"); params.append(_normalize_match_key(subject))
    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(f"""
                SELECT st.education_level, st.grade_name, st.subject_name, st.strand_number, st.strand_name,
                       ss.id AS sub_id, ss.substrand_number, ss.substrand_name, ss.suggested_lessons, ss.learning_outcomes,
                       ss.learning_experiences, ss.key_inquiry_questions, ss.learning_resources, ss.assessment_methods
                FROM curriculum_strands st JOIN curriculum_substrands ss ON ss.strand_id = st.id
                WHERE {' AND '.join(where)}
                ORDER BY st.education_level, st.grade_key, st.subject_key, st.sort_order, ss.sort_order;
            """, params)
            subs = cur.fetchall()
            cur.execute("SELECT * FROM curriculum_lesson_topics WHERE substrand_id = ANY(%s) ORDER BY substrand_id, sort_order, id;", ([r["sub_id"] for r in subs],))
            topics = {}
            for t in cur.fetchall():
                topics.setdefault(t["substrand_id"], []).append(t)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(CSV_COLUMNS)
    for r in subs:
        base = [r["education_level"], r["grade_name"], r["subject_name"], r["strand_number"] or "", r["strand_name"], r["substrand_number"] or "", r["substrand_name"]]
        w.writerow(base + ["", r["suggested_lessons"], r["learning_outcomes"] or "", r["learning_experiences"] or "",
                           r["key_inquiry_questions"] or "", r["learning_resources"] or "", r["assessment_methods"] or ""])
        for t in topics.get(r["sub_id"], []):
            w.writerow(base + [t["title"], t["lessons"], t["outcomes"] or "", t["experiences"] or "", t["key_inquiry_question"] or "",
                               t["resources"] or "", t["assessment"] or ""])
    return Response(content="\ufeff" + buf.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": 'attachment; filename="curriculum_export.csv"'})


@router.post("/api/v1/superadmin/curriculum/import")
async def curriculum_csv_import(request: Request, csv_file: UploadFile = File(...)):
    auth_error = require_superadmin_session(request)
    if auth_error:
        return auth_error

    raw = await csv_file.read()
    if len(raw) > 5 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="CSV is too large (max 5MB).")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("cp1252", errors="replace")

    try:
        dialect = csv.Sniffer().sniff(text[:4096], delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel
    reader = csv.DictReader(io.StringIO(text), dialect=dialect)
    header_map = _csv_header_map(reader.fieldnames)
    needed = {"level", "grade", "subject", "strand", "substrand"}
    if not needed.issubset(set(header_map.values())):
        missing = ", ".join(sorted(needed - set(header_map.values())))
        raise HTTPException(status_code=400, detail=f"The CSV is missing required column(s): {missing}. Download the template to see the expected layout.")

    imported, topics_imported, errors = 0, 0, []
    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            for line_no, raw_row in enumerate(reader, start=2):
                row = {header_map[k]: (v or "").strip() for k, v in raw_row.items() if k in header_map}
                if not any(row.values()):
                    continue
                if row.get("strand", "").upper().startswith("EXAMPLE STRAND"):
                    continue
                level = _match_level(row.get("level"))
                if not level:
                    errors.append(f"Line {line_no}: unknown level '{row.get('level', '')}'.")
                    continue
                if not (row.get("grade") and row.get("subject") and row.get("strand") and row.get("substrand")):
                    errors.append(f"Line {line_no}: grade, subject, strand and substrand are all required.")
                    continue
                s_no, s_name = row.get("strand_no", ""), row["strand"]
                if not s_no:
                    s_no, s_name = _split_number(s_name)
                ss_no, ss_name = row.get("substrand_no", ""), row["substrand"]
                if not ss_no:
                    ss_no, ss_name = _split_number(ss_name)
                content = {"outcomes": row.get("learning_outcomes", ""), "experiences": row.get("learning_experiences", ""),
                           "kiq": row.get("key_inquiry_questions", ""), "resources": row.get("learning_resources", ""),
                           "assessment": row.get("assessment_methods", "")}
                if row.get("lesson_topic"):
                    sub_id = _upsert_substrand(cur, level, row["grade"], row["subject"], s_no, s_name, ss_no, ss_name, 4,
                                               {"outcomes": "", "experiences": "", "kiq": "", "resources": "", "assessment": ""}, "skip")
                    _upsert_topic(cur, sub_id, row["lesson_topic"], _int_in_range(row.get("lessons"), 1, 1, MAX_LESSONS_PER_SUBSTRAND), content, "merge")
                    topics_imported += 1
                else:
                    _upsert_substrand(cur, level, row["grade"], row["subject"], s_no, s_name, ss_no, ss_name,
                                      _int_in_range(row.get("lessons"), 4, 1, MAX_LESSONS_PER_SUBSTRAND), content, "merge")
                    imported += 1
            conn.commit()

    summary = f"Imported {imported} sub-strand row(s) and {topics_imported} lesson topic(s)."
    if errors:
        summary += f" {len(errors)} row(s) skipped — " + " ".join(errors[:5]) + (" …" if len(errors) > 5 else "")
    from urllib.parse import quote
    return RedirectResponse(url=f"/superadmin/curriculum?msg={quote(summary)}", status_code=303)


@router.post("/api/v1/superadmin/curriculum/from-masters")
def curriculum_from_masters(request: Request):
    """Bootstraps the library from schemes already uploaded as PDFs.

    Each master row is one lesson. Rows are grouped into lesson topics (a
    topic's rows repeat the same content), and the 'Sub-strand - Topic'
    label is split into sub-strand and topic. The topic's own three
    outcomes, activities, question, resources and assessment are kept
    exactly as uploaded, so schemes built from them look like the originals.
    Blank strand/sub-strand cells (merged cells in the PDF) inherit the row
    above. Existing library entries are never overwritten."""
    auth_error = require_superadmin_session(request)
    if auth_error:
        return auth_error

    def _items(value, split_dashes=False):
        out = []
        for it in _split_items(value):
            out.extend(p.strip(" -") for p in (re.split(r"\s+-\s+", it) if split_dashes else [it]) if p.strip(" -"))
        return out

    def _one(value):
        # A key inquiry question is a single sentence that PDF extraction wraps
        # across several lines, so the lines are re-joined, not split.
        text = " ".join(_BULLET_PATTERN.sub("", (value or "").strip(), count=1).split())
        return [text] if text else []

    groups, order = {}, []
    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("""
                SELECT m.id AS master_id, m.education_level, m.grade_name, m.subject_name,
                       r.strand, r.sub_strand, r.learning_outcomes, r.learning_experiences,
                       r.key_inquiry_questions, r.learning_resources, r.assessment_methods
                FROM scheme_masters m JOIN scheme_master_rows r ON r.master_id = m.id
                ORDER BY m.id, r.sort_order;
            """)
            master_rows = cur.fetchall()

            last_master, last_strand, last_label = None, "", ""
            for r in master_rows:
                if r["master_id"] != last_master:
                    last_master, last_strand, last_label = r["master_id"], "", ""
                strand = _clean_text(r["strand"]).replace("\n", " ") or last_strand
                label = _clean_text(r["sub_strand"]).replace("\n", " ") or (last_label if strand == last_strand else "")
                last_strand, last_label = strand, label
                if not strand or not label or r["education_level"] not in CURRICULUM_LEVELS:
                    continue
                parts = _SUB_SPLIT.split(label, 1)
                sub_name = parts[0].strip()
                title = parts[1].strip() if len(parts) > 1 else ""
                skey = (r["education_level"], _normalize_match_key(r["grade_name"]), _normalize_match_key(r["subject_name"]), strand.lower(), sub_name.lower())
                g = groups.get(skey)
                if g is None:
                    g = groups[skey] = {"level": r["education_level"], "grade": r["grade_name"], "subject": r["subject_name"],
                                        "strand": strand, "sub": sub_name, "topics": {}}
                    order.append(skey)
                tk = (title or sub_name).lower()
                tp = g["topics"].get(tk)
                if tp is None:
                    tp = g["topics"][tk] = {"title": title or sub_name, "lessons": {}, "outcomes": _items(r["learning_outcomes"]),
                                            "experiences": _items(r["learning_experiences"]), "kiq": _one(r["key_inquiry_questions"]),
                                            "resources": _items(r["learning_resources"]), "assessment": _items(r["assessment_methods"], True)}
                tp["lessons"][r["master_id"]] = tp["lessons"].get(r["master_id"], 0) + 1

            subs_added = topics_added = 0
            for key in order:
                g = groups[key]
                s_no, s_name = _split_number(g["strand"])
                ss_no, ss_name = _split_number(g["sub"])
                union = {k: [] for k in ("outcomes", "experiences", "kiq", "resources", "assessment")}
                total = 0
                for tp in g["topics"].values():
                    total += max(tp["lessons"].values())
                    for k in union:
                        for it in tp[k]:
                            if it not in union[k]:
                                union[k].append(it)
                sub_id = _upsert_substrand(cur, g["level"], g["grade"], g["subject"], s_no, s_name, ss_no, ss_name,
                                           max(1, min(MAX_LESSONS_PER_SUBSTRAND, total)),
                                           {k: "\n".join(v) for k, v in union.items()}, "skip")
                subs_added += 1
                cur.execute("SELECT COUNT(*) AS n FROM curriculum_lesson_topics WHERE substrand_id = %s;", (sub_id,))
                if cur.fetchone()["n"] == 0:
                    for tp in g["topics"].values():
                        _upsert_topic(cur, sub_id, tp["title"], max(tp["lessons"].values()),
                                      {"outcomes": "\n".join(tp["outcomes"]), "experiences": "\n".join(tp["experiences"]),
                                       "kiq": "\n".join(tp["kiq"]), "resources": "\n".join(tp["resources"]),
                                       "assessment": "\n".join(tp["assessment"])}, "skip")
                        topics_added += 1
            conn.commit()

    from urllib.parse import quote
    msg = (f"Scanned {len(master_rows)} master row(s): {subs_added} sub-strand(s) and {topics_added} lesson topic(s) added. "
           "Existing library entries were left untouched — open each subject to review, as PDF text can carry typos.")
    return RedirectResponse(url=f"/superadmin/curriculum?msg={quote(msg)}", status_code=303)


@router.post("/api/v1/superadmin/curriculum/delete")
def curriculum_delete(request: Request, level: str = Form(...), grade: str = Form(...), subject: str = Form(...)):
    auth_error = require_superadmin_session(request)
    if auth_error:
        return auth_error
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM curriculum_strands WHERE education_level = %s AND grade_key = %s AND subject_key = %s;",
                        (level, _normalize_match_key(grade), _normalize_match_key(subject)))
            conn.commit()
    return RedirectResponse(url="/superadmin/curriculum", status_code=303)


CURRICULUM_EDITOR_PAGE = """
<!DOCTYPE html>
<html>
<head>__HEAD__<title>Elimu Hub | Edit Curriculum</title></head>
<body class="bg-slate-100 min-h-screen p-4 sm:p-8">
<div class="max-w-4xl mx-auto space-y-4 pb-24">
    <a href="/superadmin/curriculum" class="text-slate-500 hover:text-slate-700 text-xs font-bold inline-block">← Back to Curriculum Library</a>
    <div class="bg-white p-6 rounded-2xl border shadow-xs">
        <h2 class="text-lg font-black text-slate-800">📚 __TITLE__</h2>
        <p class="text-xs text-slate-400 mt-1">Put one item per line in the outcome, activity, question, resource and assessment boxes. The builder turns each sub-strand into lesson topics with three outcomes each. Curated lesson topics (loaded by CSV or mined from uploaded schemes) are kept when you save, unless you rename their sub-strand. __SAVED__</p>
    </div>
    <form id="editorForm" method="post" action="/api/v1/superadmin/curriculum/save" class="space-y-3">
        <input type="hidden" name="payload" id="payload">
        <div id="strands" class="space-y-3"></div>
        <button type="button" id="addStrand" class="w-full bg-white hover:bg-slate-50 border border-dashed border-slate-300 text-slate-500 font-bold py-3 rounded-2xl text-sm transition">+ Add a Strand</button>
        <button type="submit" class="w-full bg-emerald-700 hover:bg-emerald-800 text-white font-bold py-3.5 rounded-xl text-sm transition shadow-lg sticky bottom-4">💾 Save Library Entry</button>
    </form>
</div>
<script>
const DATA = __DATA__;
const root = document.getElementById('strands');
function mk(tag, cls, text) { const e = document.createElement(tag); if (cls) e.className = cls; if (text !== undefined) e.textContent = text; return e; }
function inp(val, ph, cls, set) { const i = mk('input', cls || 'w-full border p-2 rounded-lg text-sm'); i.value = val || ''; i.placeholder = ph || ''; i.oninput = () => set(i.value); return i; }
function area(val, ph, set) { const t = mk('textarea', 'w-full border p-2 rounded-lg text-sm'); t.rows = 3; t.value = val || ''; t.placeholder = ph || ''; t.oninput = () => set(t.value); return t; }
function field(label, node, cls) { const d = mk('div', cls); d.appendChild(mk('label', 'text-[11px] font-bold text-slate-500 uppercase block mb-1', label)); d.appendChild(node); return d; }
function btn(text, cls, fn) { const b = mk('button', cls, text); b.type = 'button'; b.onclick = fn; return b; }
function move(arr, i, d) { const j = i + d; if (j < 0 || j >= arr.length) return; const t = arr[i]; arr[i] = arr[j]; arr[j] = t; render(); }
function render() {
    root.innerHTML = '';
    DATA.strands.forEach((st, si) => {
        const box = mk('div', 'bg-white border rounded-2xl p-4 space-y-3');
        const head = mk('div', 'flex gap-2 items-end');
        head.appendChild(field('Strand no.', inp(st.number, '1.0', 'w-full border p-2 rounded-lg text-sm', v => st.number = v), 'w-20'));
        head.appendChild(field('Strand', inp(st.name, 'e.g. Numbers', null, v => st.name = v), 'flex-1'));
        head.appendChild(btn('▲', 'text-slate-400 px-1', () => move(DATA.strands, si, -1)));
        head.appendChild(btn('▼', 'text-slate-400 px-1', () => move(DATA.strands, si, 1)));
        head.appendChild(btn('✕', 'text-rose-400 hover:text-rose-600 px-1 font-bold', () => { if (confirm('Remove this strand and its sub-strands?')) { DATA.strands.splice(si, 1); render(); } }));
        box.appendChild(head);
        st.subs.forEach((s, ji) => {
            const sub = mk('div', 'border rounded-xl p-3 space-y-2 bg-slate-50');
            const sh = mk('div', 'flex gap-2 items-end');
            sh.appendChild(field('No.', inp(s.number, '1.1', null, v => s.number = v), 'w-20'));
            sh.appendChild(field('Sub-strand', inp(s.name, 'e.g. Whole Numbers', null, v => s.name = v), 'flex-1'));
            const n = inp(s.lessons, '', null, v => s.lessons = parseInt(v) || 1); n.type = 'number'; n.min = 1;
            sh.appendChild(field('Lessons', n, 'w-24'));
            sh.appendChild(btn('▲', 'text-slate-400 px-1', () => move(st.subs, ji, -1)));
            sh.appendChild(btn('▼', 'text-slate-400 px-1', () => move(st.subs, ji, 1)));
            sh.appendChild(btn('✕', 'text-rose-400 hover:text-rose-600 px-1 font-bold', () => { st.subs.splice(ji, 1); render(); }));
            sub.appendChild(sh);
            const grid = mk('div', 'grid sm:grid-cols-2 gap-2');
            grid.appendChild(field('Specific learning outcomes', area(s.outcomes, 'One per line', v => s.outcomes = v)));
            grid.appendChild(field('Suggested learning experiences', area(s.experiences, 'One per line', v => s.experiences = v)));
            grid.appendChild(field('Key inquiry questions', area(s.kiq, 'One per line', v => s.kiq = v)));
            grid.appendChild(field('Learning resources', area(s.resources, 'One per line', v => s.resources = v)));
            grid.appendChild(field('Assessment methods', area(s.assessment, 'One per line', v => s.assessment = v)));
            sub.appendChild(grid);
            box.appendChild(sub);
        });
        box.appendChild(btn('+ Add Sub-Strand', 'text-indigo-700 hover:underline text-xs font-bold', () => { st.subs.push({ number: '', name: '', lessons: 4, outcomes: '', experiences: '', kiq: '', resources: '', assessment: '' }); render(); }));
        root.appendChild(box);
    });
}
document.getElementById('addStrand').onclick = () => { DATA.strands.push({ number: '', name: '', subs: [] }); render(); };
document.getElementById('editorForm').onsubmit = () => { document.getElementById('payload').value = JSON.stringify(DATA); };
render();
</script>
</body>
</html>
"""


@router.get("/superadmin/curriculum/edit", response_class=HTMLResponse)
def curriculum_editor(request: Request, level: str, grade: str, subject: str, saved: str = ""):
    auth_error = require_superadmin_session(request)
    if auth_error:
        return auth_error
    if level not in CURRICULUM_LEVELS:
        raise HTTPException(status_code=400, detail="Unknown education level.")

    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("""
                SELECT st.id AS strand_id, st.strand_number, st.strand_name, ss.substrand_number, ss.substrand_name, ss.suggested_lessons,
                       ss.learning_outcomes, ss.learning_experiences, ss.key_inquiry_questions, ss.learning_resources, ss.assessment_methods, ss.id AS sub_id
                FROM curriculum_strands st LEFT JOIN curriculum_substrands ss ON ss.strand_id = st.id
                WHERE st.education_level = %s AND st.grade_key = %s AND st.subject_key = %s
                ORDER BY st.sort_order, st.id, ss.sort_order, ss.id;
            """, (level, _normalize_match_key(grade), _normalize_match_key(subject)))
            rows = cur.fetchall()

    strands, index = [], {}
    for r in rows:
        if r["strand_id"] not in index:
            index[r["strand_id"]] = {"number": r["strand_number"] or "", "name": r["strand_name"], "subs": []}
            strands.append(index[r["strand_id"]])
        if r["sub_id"]:
            index[r["strand_id"]]["subs"].append({
                "number": r["substrand_number"] or "", "name": r["substrand_name"], "lessons": r["suggested_lessons"],
                "outcomes": r["learning_outcomes"] or "", "experiences": r["learning_experiences"] or "",
                "kiq": r["key_inquiry_questions"] or "", "resources": r["learning_resources"] or "", "assessment": r["assessment_methods"] or "",
            })

    data = {"level": level, "grade": grade, "subject": subject, "strands": strands}
    page = CURRICULUM_EDITOR_PAGE
    for key, value in {
        "__HEAD__": _HEAD, "__TITLE__": esc(f"{subject} — {grade} ({level})"),
        "__SAVED__": "✅ Saved." if saved else "", "__DATA__": _json_for_script(data),
    }.items():
        page = page.replace(key, value)
    return page


@router.post("/api/v1/superadmin/curriculum/save")
async def curriculum_save(request: Request):
    """Replaces the library entry for one level/grade/subject with what the
    editor submitted. Safe for live schools: generated schemes are
    independent copies and hold no reference back to the library."""
    auth_error = require_superadmin_session(request)
    if auth_error:
        return auth_error
    form = await request.form()
    try:
        data = json.loads(form.get("payload") or "")
        level, grade, subject = data["level"], data["grade"].strip(), data["subject"].strip()
        strands = data["strands"]
    except (ValueError, KeyError, TypeError, AttributeError):
        raise HTTPException(status_code=400, detail="The editor data could not be read — please try again.")
    if level not in CURRICULUM_LEVELS or not grade or not subject:
        raise HTTPException(status_code=400, detail="Level, grade and subject are required.")

    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            grade_key, subject_key = _normalize_match_key(grade), _normalize_match_key(subject)
            # Lesson topics hang off sub-strands, which this save rebuilds, so
            # set them aside and re-attach them to the sub-strand of the same
            # name. (Renaming a sub-strand here drops its lesson topics.)
            cur.execute("""
                SELECT st.strand_name, ss.substrand_name, t.title, t.lessons, t.outcomes, t.experiences, t.key_inquiry_question,
                       t.resources, t.assessment, t.sort_order
                FROM curriculum_lesson_topics t JOIN curriculum_substrands ss ON ss.id = t.substrand_id
                JOIN curriculum_strands st ON st.id = ss.strand_id
                WHERE st.education_level = %s AND st.grade_key = %s AND st.subject_key = %s ORDER BY t.sort_order, t.id;
            """, (level, grade_key, subject_key))
            kept_topics = {}
            for t in cur.fetchall():
                kept_topics.setdefault((t["strand_name"].lower(), t["substrand_name"].lower()), []).append(t)
            cur.execute("DELETE FROM curriculum_strands WHERE education_level = %s AND grade_key = %s AND subject_key = %s;", (level, grade_key, subject_key))
            seen_strands = set()
            for si, st in enumerate(strands):
                name = _clean_text(st.get("name"))
                if not name or name.lower() in seen_strands:
                    continue
                seen_strands.add(name.lower())
                cur.execute("""
                    INSERT INTO curriculum_strands (education_level, grade_name, subject_name, grade_key, subject_key, strand_number, strand_name, sort_order)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING id;
                """, (level, grade, subject, grade_key, subject_key, _clean_text(st.get("number")), name, si))
                strand_id = cur.fetchone()["id"]
                seen_subs = set()
                for ji, s in enumerate(st.get("subs") or []):
                    sub_name = _clean_text(s.get("name"))
                    if not sub_name or sub_name.lower() in seen_subs:
                        continue
                    seen_subs.add(sub_name.lower())
                    cur.execute("""
                        INSERT INTO curriculum_substrands (strand_id, substrand_number, substrand_name, suggested_lessons, learning_outcomes,
                                                           learning_experiences, key_inquiry_questions, learning_resources, assessment_methods, sort_order)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id;
                    """, (strand_id, _clean_text(s.get("number")), sub_name,
                          _int_in_range(s.get("lessons"), 4, 1, MAX_LESSONS_PER_SUBSTRAND),
                          (s.get("outcomes") or "").strip(), (s.get("experiences") or "").strip(), (s.get("kiq") or "").strip(),
                          (s.get("resources") or "").strip(), (s.get("assessment") or "").strip(), ji))
                    new_sub_id = cur.fetchone()["id"]
                    for t in kept_topics.get((name.lower(), sub_name.lower()), []):
                        cur.execute("""
                            INSERT INTO curriculum_lesson_topics (substrand_id, title, lessons, outcomes, experiences, key_inquiry_question, resources, assessment, sort_order)
                            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s);
                        """, (new_sub_id, t["title"], t["lessons"], t["outcomes"], t["experiences"], t["key_inquiry_question"],
                              t["resources"], t["assessment"], t["sort_order"]))
            conn.commit()

    from urllib.parse import quote
    return RedirectResponse(url=f"/superadmin/curriculum/edit?level={quote(level)}&grade={quote(grade)}&subject={quote(subject)}&saved=1", status_code=303)
