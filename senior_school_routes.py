"""
senior_school_routes.py — everything specific to CBC Senior School
(Grade 10-12), kept in its own dedicated file so it's reviewable on its
own rather than buried inside main.py or the general timetable module.

Kept separate for the same reason timetable_routes.py / finance_routes.py
/ schemes_routes.py / student_portal_routes.py / notifications_routes.py
are their own files: a distinct router, included into the main app, so
main.py itself doesn't grow with every new feature.

The core idea: unlike Grade 1-9, where every student in a grade studies
the same fixed subject list, Senior School students choose a specific
subject combination (e.g. "STEM - Medicine Track") and different
combinations within the SAME grade study different subjects entirely.
Modeled by repurposing `stream` as the combination name — exactly what
stream already exists for (subdividing a grade into differently-taught
groups) — so combination_subjects just says which subjects belong to a
given (school, grade, combination), reusing the existing class-teacher,
teacher-assignment, and timetable-slot machinery rather than building a
parallel system.

This is Phase 1: the data model and the admin UI to define combinations.
NOT yet done: wiring this into Teaching Assignments and generation so a
Senior School stream's subject list actually comes from its combination
(currently, those still show every subject tagged with the education
level, same as any other level). Marks entry and report cards for
Senior School are a separate, later phase entirely.

CBC alignment (Ministry of Education circular, 8 August 2025): a Senior
School learner takes 7 EXAMINABLE subjects — 4 compulsory (English,
Kiswahili or Kenyan Sign Language for learners with hearing disabilities,
Core or Essential Mathematics, Community Service Learning) plus 3
electives, at least 2 of them from the learner's chosen pathway (STEM,
Social Sciences, or Arts & Sports Science). Physical Education, ICT Skills
and a Pastoral/Religious Programme of Instruction are taught to everyone
but are NOT examined. Core Mathematics is for STEM learners, Essential
Mathematics for the other two pathways. The checks added in this file are
ADVISORY ONLY (they flag, never block or change what a school has already
set up), so live schools' existing combinations keep working untouched.
"""

import json
import urllib.parse
import csv
import io
from fastapi import APIRouter, Request, HTTPException, UploadFile, File
from fastapi.responses import HTMLResponse, RedirectResponse
from psycopg2.extras import RealDictCursor

from shared import (
    esc, get_db_connection,
    require_school_session, require_admin_session,
)

router = APIRouter()

# Every Senior School combination shares these 4 exactly the same way —
# no school-to-school variation, so there's nothing for an admin to
# choose here. These get added to every combination automatically,
# always marked compulsory, without the admin re-ticking them each time.
AUTO_COMPULSORY_SUBJECTS = ["English", "Kiswahili", "Community Service Learning", "Physical Education"]

# Mathematics is compulsory too, but WHICH variant applies genuinely
# differs by combination (a STEM track might use Core, another might use
# Essential) — so this one still needs a choice, just a single required
# one instead of a generic checkbox, and it's always compulsory once
# picked.
MATHEMATICS_VARIANTS = ["Mathematics (Core)", "Mathematics (Essential)", "Advanced Mathematics"]

# A ready-to-use set of real KCSE-style combinations spanning all 3
# pathways (STEM, Social Sciences, Arts and Sports Science), offered as
# an opt-in one-click import so a school doesn't have to define 38
# combinations from scratch — while still leaving each school free to
# delete or adjust whichever ones don't match what they can actually
# offer, same as a manually-created combination. (name, math_variant, [electives])
STANDARD_KCSE_COMBINATIONS = [
    ('Biological Sciences & Medicine Combination', 'Mathematics (Core)', ['Chemistry', 'Biology']),
    ('Physical Sciences & Engineering Combination', 'Mathematics (Core)', ['Chemistry', 'Physics']),
    ('General Pure Sciences Combination', 'Mathematics (Core)', ['Physics', 'Biology']),
    ('Advanced Physical Sciences Combination', 'Advanced Mathematics', ['Chemistry', 'Physics']),
    ('Advanced Biological & Physical Sciences', 'Advanced Mathematics', ['Physics', 'Biology']),
    ('Agri-Science Combination', 'Mathematics (Core)', ['Biology', 'Agriculture']),
    ('Applied Chemistry & Agriculture', 'Mathematics (Core)', ['Chemistry', 'Agriculture']),
    ('Health & Computing Science', 'Mathematics (Core)', ['Biology', 'Computer Studies']),
    ('Applied Tech & Computing', 'Mathematics (Core)', ['Physics', 'Computer Studies']),
    ('Applied Life Sciences & Nutrition', 'Mathematics (Core)', ['Biology', 'Home Science']),
    ('Applied Chemistry & Home Science', 'Mathematics (Core)', ['Chemistry', 'Home Science']),
    ('Architecture & Design Combination', 'Mathematics (Core)', ['Physics', 'Drawing and Design']),
    ('Aviation & Aerospace Engineering', 'Mathematics (Core)', ['Physics', 'Aviation Technology']),
    ('Electrical Engineering Track', 'Mathematics (Core)', ['Physics', 'Electrical Technology']),
    ('Mechanical Engineering Track', 'Mathematics (Core)', ['Physics', 'Mechanical Technology']),
    ('Industrial Technology Track', 'Mathematics (Core)', ['Physics', 'Woodwork / Metalwork']),
    ('Advanced Computing & Systems Engineering', 'Advanced Mathematics', ['Physics', 'Computer Studies']),
    ('Business & Economics Combination', 'Mathematics (Essential)', ['Business Studies', 'Economics', 'History and Citizenship']),
    ('Humanities & Commerce Combination', 'Mathematics (Essential)', ['Business Studies', 'Geography', 'History and Citizenship']),
    ('Religious Studies & Governance', 'Mathematics (Essential)', ['Christian Religious Education', 'History and Citizenship', 'Geography']),
    ('Commerce & Spatial Studies', 'Mathematics (Core)', ['Business Studies', 'Geography']),
    ('Applied Economics & Commerce', 'Mathematics (Essential)', ['Economics', 'Geography', 'Business Studies']),
    ('Ethics, History & Enterprise', 'Mathematics (Essential)', ['History and Citizenship', 'Christian Religious Education', 'Business Studies']),
    ('Multilingual Languages Track', 'Mathematics (Essential)', ['Literature in English', 'Fasihi ya Kiswahili', 'French']),
    ('Languages & Cultural Studies', 'Mathematics (Essential)', ['Literature in English', 'Fasihi ya Kiswahili', 'German']),
    ('Global Languages & Diplomacy', 'Mathematics (Essential)', ['Literature in English', 'Mandarin', 'History and Citizenship']),
    ('Regional & Global Linguistics', 'Mathematics (Essential)', ['Arabic', 'Fasihi ya Kiswahili', 'Literature in English']),
    ('Inclusive Communication & Linguistics', 'Mathematics (Essential)', ['Literature in English', 'Fasihi ya Kiswahili', 'Kenyan Sign Language']),
    ('National & Heritage Languages Track', 'Mathematics (Essential)', ['Literature in English', 'Fasihi ya Kiswahili', 'Indigenous Languages']),
    ('Fine Arts & Digital Design', 'Mathematics (Essential)', ['Fine Art', 'History and Citizenship', 'Computer Studies']),
    ('Commercial Art & Enterprise', 'Mathematics (Essential)', ['Fine Art', 'Art and Design', 'Business Studies']),
    ('Digital Media & Visual Arts', 'Mathematics (Essential)', ['Fine Art', 'Photography & Media Arts', 'Computer Studies']),
    ('Performing Arts & Media Production', 'Mathematics (Essential)', ['Music', 'Theatre and Film', 'Literature in English']),
    ('Creative Arts & International Media', 'Mathematics (Essential)', ['Theatre and Film', 'Music', 'French']),
    ('Music Industry & Audio Technology', 'Mathematics (Essential)', ['Music', 'Business Studies', 'Computer Studies']),
    ('Sports Science & Health Track', 'Mathematics (Essential)', ['Sports and Recreation Science', 'Biology', 'General Science']),
    ('Sports Management & Administration', 'Mathematics (Essential)', ['Sports and Recreation Science', 'Business Studies', 'History and Citizenship']),
    ('Sports Analytics & Technology', 'Mathematics (Essential)', ['Sports and Recreation Science', 'Computer Studies']),
]


# Official Senior School subjects added to the pool (additive — existing
# subjects are never renamed or removed, since live combinations, timetable
# slots and marks point at them by id). These are the names on the
# Ministry's published list that the original pool didn't have.
CBC_OFFICIAL_ADDITIONS = [
    'Music and Dance', 'Fine Arts', 'Sports and Recreation',
    'Aviation', 'Electricity', 'Metalwork', 'Woodwork', 'Power Mechanics',
    'Media Technology', 'Marine and Fisheries Technology',
]

CBC_ELECTIVES_REQUIRED = 3

# Which CBC pathway each subject belongs to. Includes this platform's
# older names (so existing combinations are still understood) — those are
# marked in CBC_NON_OFFICIAL below so the advisory can point them out.
SUBJECT_PATHWAY = {
    # STEM
    'Biology': 'STEM', 'Chemistry': 'STEM', 'Physics': 'STEM', 'General Science': 'STEM',
    'Agriculture': 'STEM', 'Computer Studies': 'STEM', 'Home Science': 'STEM',
    'Aviation': 'STEM', 'Building and Construction': 'STEM', 'Electricity': 'STEM',
    'Metalwork': 'STEM', 'Power Mechanics': 'STEM', 'Woodwork': 'STEM',
    'Media Technology': 'STEM', 'Marine and Fisheries Technology': 'STEM',
    'Aviation Technology': 'STEM', 'Electrical Technology': 'STEM', 'Mechanical Technology': 'STEM',
    'Woodwork / Metalwork': 'STEM', 'Drawing and Design': 'STEM',
    # Social Sciences
    'History and Citizenship': 'Social Sciences', 'Geography': 'Social Sciences',
    'Christian Religious Education': 'Social Sciences', 'Islamic Religious Education': 'Social Sciences',
    'Hindu Religious Education': 'Social Sciences', 'Business Studies': 'Social Sciences',
    'Literature in English': 'Social Sciences', 'Fasihi ya Kiswahili': 'Social Sciences',
    'Indigenous Languages': 'Social Sciences', 'Kenyan Sign Language': 'Social Sciences',
    'Arabic': 'Social Sciences', 'French': 'Social Sciences', 'German': 'Social Sciences',
    'Mandarin': 'Social Sciences', 'Economics': 'Social Sciences',
    # Arts & Sports Science
    'Music and Dance': 'Arts & Sports Science', 'Theatre and Film': 'Arts & Sports Science',
    'Fine Arts': 'Arts & Sports Science', 'Sports and Recreation': 'Arts & Sports Science',
    'Music': 'Arts & Sports Science', 'Fine Art': 'Arts & Sports Science', 'Art and Design': 'Arts & Sports Science',
    'Sports and Recreation Science': 'Arts & Sports Science', 'Photography & Media Arts': 'Arts & Sports Science',
}

# Names this platform used before aligning with the Ministry's list. They
# keep working exactly as before; the advisory just notes they aren't the
# official name / aren't on the official list.
CBC_NON_OFFICIAL = {
    'Music', 'Fine Art', 'Art and Design', 'Sports and Recreation Science', 'Aviation Technology',
    'Electrical Technology', 'Mechanical Technology', 'Woodwork / Metalwork', 'Drawing and Design',
    'Economics', 'Photography & Media Arts', 'Advanced Mathematics',
}


def cbc_advisories(subject_rows):
    """Plain-language notes on how one saved combination lines up with the
    CBC Senior School structure. Purely informational — never blocks a save
    and never edits anything. `subject_rows` are dicts with subject_name and
    is_compulsory (as loaded for the combinations page)."""
    notes = []
    electives = [r['subject_name'] for r in subject_rows if not r['is_compulsory']]
    compulsory = [r['subject_name'] for r in subject_rows if r['is_compulsory']]

    if len(electives) != CBC_ELECTIVES_REQUIRED:
        notes.append(f"Has {len(electives)} elective(s) — CBC learners take exactly {CBC_ELECTIVES_REQUIRED} electives (7 examinable subjects in all).")

    counts = {}
    for name in electives:
        p = SUBJECT_PATHWAY.get(name)
        if p:
            counts[p] = counts.get(p, 0) + 1
    if len(electives) == CBC_ELECTIVES_REQUIRED and counts and max(counts.values()) < 2:
        notes.append("CBC requires at least 2 electives from the learner's chosen pathway.")

    unofficial = sorted(n for n in electives + compulsory if n in CBC_NON_OFFICIAL)
    if unofficial:
        notes.append("Not on the Ministry's Senior School list (or not under its official name): " + ", ".join(unofficial) + ".")

    math = [n for n in compulsory if n in MATHEMATICS_VARIANTS]
    if len(math) > 1:
        notes.append("More than one Mathematics variant is set (" + ", ".join(math) + ") — a learner takes one: Core (STEM) or Essential (other pathways).")
    elif math and counts:
        top = max(counts, key=counts.get)
        if math[0] == 'Mathematics (Essential)' and counts.get('STEM', 0) >= 2:
            notes.append("Mostly STEM electives — STEM learners take Core Mathematics.")
        if math[0] == 'Mathematics (Core)' and top != 'STEM' and counts.get('STEM', 0) == 0:
            notes.append("No STEM electives — non-STEM learners normally take Essential Mathematics (Core is allowed only where Junior School results support it).")
    return notes


def _drop_other_math_variants(cur, school_id, grade_name, stream, keep_variant_name):
    """A combination has ONE Mathematics variant. Re-saving or re-importing
    a combination with a different variant used to leave the old one behind
    too (so it ended up with, say, both Core and Essential). This removes
    only the OTHER variants for that exact grade + combination."""
    others = [v for v in MATHEMATICS_VARIANTS if v != keep_variant_name]
    cur.execute("""
        DELETE FROM combination_subjects
        WHERE school_id = %s AND grade_name = %s AND stream = %s
          AND learning_area_id IN (SELECT id FROM learning_areas WHERE education_level = 'Senior School' AND name = ANY(%s));
    """, (school_id, grade_name, stream, others))


def carry_combinations_forward(cur, school_id):
    """Called inside 'Advance All Classes' right after learners move up.
    A Senior School learner keeps the SAME combination (stream) from Grade
    10 through 12, but each grade has its own combination definition. If
    the grade they just moved INTO has no definition for their combination,
    copy the previous grade's subjects across so they don't suddenly show
    'no subjects defined'. Only fills genuine gaps — never overwrites or
    changes a definition that already exists. Returns rows added."""
    added = 0
    cur.execute("SAVEPOINT combo_carry_forward;")
    try:
        for from_grade, to_grade, to_class_id in (("Grade 10", "Grade 11", 13), ("Grade 11", "Grade 12", 14)):
            cur.execute("""
                INSERT INTO combination_subjects (school_id, grade_name, stream, learning_area_id, is_compulsory)
                SELECT cs.school_id, %s, cs.stream, cs.learning_area_id, cs.is_compulsory
                FROM combination_subjects cs
                WHERE cs.school_id = %s AND cs.grade_name = %s
                  AND cs.stream IN (SELECT DISTINCT s.stream FROM students s
                                    WHERE s.school_id = %s AND s.class_id = %s AND s.stream IS NOT NULL AND s.stream != '')
                  AND NOT EXISTS (SELECT 1 FROM combination_subjects t
                                  WHERE t.school_id = cs.school_id AND t.grade_name = %s AND t.stream = cs.stream)
                ON CONFLICT (school_id, grade_name, stream, learning_area_id) DO NOTHING;
            """, (to_grade, school_id, from_grade, school_id, to_class_id, to_grade))
            added += max(cur.rowcount or 0, 0)
        cur.execute("RELEASE SAVEPOINT combo_carry_forward;")
    except Exception:
        # Convenience step only — it must never be able to break the advance.
        cur.execute("ROLLBACK TO SAVEPOINT combo_carry_forward;")
        cur.execute("RELEASE SAVEPOINT combo_carry_forward;")
        return 0
    return added


SENIOR_GRADES = ["Grade 10", "Grade 11", "Grade 12", "Form 4"]


# ---------------------------------------------------------------------
# Linking learners to their subject combination.
#
# A Senior School learner's `stream` IS their combination name — the
# timetable, teacher assignments and report forms all find their subjects
# through it. It used to be free-typed at registration, so a typo or a
# differently-cased name silently left a learner linked to nothing. These
# helpers let registration, editing and the "assign a whole class" page
# pick from the combinations that actually exist, and make the server
# refuse anything else. No schema change: the stream column stays the link.
# ---------------------------------------------------------------------
def _dict_rows(cur):
    rows = cur.fetchall()
    if rows and not isinstance(rows[0], dict):
        cols = [d[0] for d in cur.description]
        rows = [dict(zip(cols, r)) for r in rows]
    return rows


def get_senior_combination_options(cur, school_id):
    """{grade_name: [{'name': combination, 'subjects': 'English, ...'}]} for
    every combination this school has defined."""
    cur.execute("""
        SELECT cs.grade_name, cs.stream, la.name AS subject_name
        FROM combination_subjects cs JOIN learning_areas la ON la.id = cs.learning_area_id
        WHERE cs.school_id = %s
        ORDER BY cs.grade_name, cs.stream, cs.is_compulsory DESC, la.name;
    """, (school_id,))
    grouped = {}
    for r in _dict_rows(cur):
        grouped.setdefault(r['grade_name'], {}).setdefault(r['stream'], []).append(r['subject_name'])
    return {g: [{"name": n, "subjects": ", ".join(subs)} for n, subs in sorted(c.items())] for g, c in grouped.items()}


def resolve_senior_combination(options_for_grade, typed):
    """Case-insensitive match against the combinations defined for the
    grade. Returns the exact stored name, or None if there's no such one."""
    wanted = (typed or "").strip().casefold()
    for o in options_for_grade or []:
        if o['name'].strip().casefold() == wanted:
            return o['name']
    return None


def resolve_senior_stream_for_save(cur, school_id, grade_name, typed, unchanged_ok=False):
    """The stream value to store for a Senior School learner.
    Blank / 'SINGLE STREAM' means 'not assigned yet' (the existing
    convention). Anything else must be a combination defined for that grade
    — matched case-insensitively and stored under its exact defined name.
    `unchanged_ok` lets an edit keep a learner's legacy value as-is when
    they aren't changing their combination or grade (so fixing a spelling
    in their name never fails because of an old stream value)."""
    typed = (typed or "").strip()
    if not typed or typed.upper() == "SINGLE STREAM":
        return "SINGLE STREAM"
    options = get_senior_combination_options(cur, school_id).get(grade_name, [])
    canonical = resolve_senior_combination(options, typed)
    if canonical:
        return canonical
    if unchanged_ok:
        return typed
    names = ", ".join(o['name'] for o in options) or "none defined yet"
    raise HTTPException(status_code=400, detail=(
        f"'{typed}' isn't a subject combination defined for {grade_name}. "
        f"Choose one from the list ({names}), or leave it unassigned and set it later."))


def senior_combination_field_html(combo_by_class, current_stream, school_id, show_assign_link):
    """The Subject Combination picker for the registration / edit forms.
    `combo_by_class` is {class_id: [{'name','subjects'}]}; the list shown
    follows whichever grade is selected on the form."""
    data = json.dumps(combo_by_class).replace("</", "<\\/")
    current = json.dumps(current_stream or "").replace("</", "<\\/")
    link = (f"<a href='/admin/senior/assign-combinations/{school_id}' class='text-indigo-700 font-bold hover:underline'>Assign a whole class at once →</a>"
            if show_assign_link else "")
    return f"""
    <div id="comboWrapper" class="sm:col-span-2">
        <label class="text-xs font-bold text-slate-600">Subject Combination</label>
        <select name="stream" id="comboSelect" class="w-full border p-2.5 rounded mt-1 bg-white text-sm font-medium text-slate-800"></select>
        <p id="comboSubjects" class="text-[11px] text-slate-600 mt-1.5"></p>
        <p class="text-[10px] text-slate-400 mt-1">This decides the learner's timetable and which subjects print on their report. You can change it later by editing the learner. {link}</p>
    </div>
    <script>
    (function() {{
        var COMBOS = {data};
        var CURRENT = {current};
        var classSelect = document.getElementById('classSelect');
        var sel = document.getElementById('comboSelect');
        var note = document.getElementById('comboSubjects');
        function esc(s) {{ return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/"/g, '&quot;'); }}
        function render(keepValue) {{
            var list = (classSelect && COMBOS[classSelect.value]) || [];
            var html = '<option value="">Not assigned yet (set later)</option>';
            var found = false;
            list.forEach(function(c) {{
                if (c.name === keepValue) found = true;
                html += '<option value="' + esc(c.name) + '"' + (c.name === keepValue ? ' selected' : '') + '>' + esc(c.name) + '</option>';
            }});
            if (keepValue && keepValue !== 'SINGLE STREAM' && !found && classSelect && classSelect.value === CURRENT_CLASS) {{
                html += '<option value="' + esc(keepValue) + '" selected>⚠ ' + esc(keepValue) + ' (not a defined combination)</option>';
            }}
            sel.innerHTML = html;
            show();
            if (!list.length && classSelect && classSelect.value) {{
                note.textContent = 'No combinations are defined for this grade yet — add them on the Subject Combinations page, or register now and assign later.';
            }}
        }}
        function show() {{
            var list = (classSelect && COMBOS[classSelect.value]) || [];
            var hit = list.filter(function(c) {{ return c.name === sel.value; }})[0];
            note.textContent = hit ? 'Subjects: ' + hit.subjects : '';
        }}
        var CURRENT_CLASS = classSelect ? classSelect.value : '';
        if (classSelect) classSelect.addEventListener('change', function() {{ render(classSelect.value === CURRENT_CLASS ? CURRENT : ''); }});
        sel.addEventListener('change', show);
        render(CURRENT);
    }})();
    </script>
    """


def _audit(cur, request, school_id, action, details):
    """Same audit entry the rest of the app writes, inside a savepoint so a
    logging hiccup can never abort the real change."""
    try:
        cur.execute("SAVEPOINT audit_sp;")
        user_id = request.cookies.get("session_user_id")
        label = None
        if user_id:
            cur.execute("SELECT full_name, email FROM users WHERE id = %s;", (user_id,))
            row = cur.fetchone()
            if row:
                label = (row['full_name'] or row['email']) if isinstance(row, dict) else (row[0] or row[1])
        cur.execute("INSERT INTO audit_log (school_id, user_id, actor_label, action, details) VALUES (%s, %s, %s, %s, %s);",
                    (school_id, user_id, label, action, details))
        cur.execute("RELEASE SAVEPOINT audit_sp;")
    except Exception:
        try:
            cur.execute("ROLLBACK TO SAVEPOINT audit_sp;")
            cur.execute("RELEASE SAVEPOINT audit_sp;")
        except Exception:
            pass


def _full_name(r):
    return " ".join(x for x in (r.get('first_name'), r.get('middle_name'), r.get('last_name')) if x)


@router.get("/admin/senior/assign-combinations/{school_id}", response_class=HTMLResponse)
def assign_combinations_view(school_id: int, request: Request, grade_name: str = "Grade 10", saved: str = None):
    """Set or change the subject combination for a whole class of Senior
    School learners in one go. Nothing is saved until 'Save' is pressed."""
    auth_error = require_admin_session(request, school_id)
    if auth_error:
        return auth_error
    if grade_name not in SENIOR_GRADES:
        grade_name = "Grade 10"

    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT school_type FROM schools WHERE id = %s;", (school_id,))
            school = cur.fetchone()
            if not school or school['school_type'] != 'senior_school':
                raise HTTPException(status_code=403, detail="Subject combinations are only available for Senior School institutions.")
            options = get_senior_combination_options(cur, school_id).get(grade_name, [])
            cur.execute("""
                SELECT s.id, s.admission_number, s.first_name, s.middle_name, s.last_name, s.stream
                FROM students s JOIN classes c ON c.id = s.class_id
                WHERE s.school_id = %s AND c.grade_name = %s AND c.education_level = 'Senior School'
                  AND (s.status IS NULL OR s.status != 'GRADUATED')
                ORDER BY s.admission_number ASC;
            """, (school_id, grade_name))
            learners = cur.fetchall()

    names = {o['name'] for o in options}
    counts = {}
    rows_html, unlinked = "", 0
    for L in learners:
        cur_stream = L['stream'] or ""
        unassigned = cur_stream in ("", "SINGLE STREAM")
        linked = cur_stream in names
        counts[cur_stream if linked else ""] = counts.get(cur_stream if linked else "", 0) + 1
        if not linked:
            unlinked += 1
        opts = '<option value="">Not assigned yet</option>' + "".join(
            f'<option value="{esc(o["name"])}" {"selected" if o["name"] == cur_stream else ""}>{esc(o["name"])}</option>' for o in options)
        if not linked and not unassigned:
            opts += f'<option value="{esc(cur_stream)}" selected>⚠ {esc(cur_stream)} (not a defined combination)</option>'
        rows_html += f"""
        <tr class="learner-row border-b text-xs {'bg-amber-50' if not linked else ''}" data-search="{esc((_full_name(L) + ' ' + str(L['admission_number'] or '')).lower())}" data-unassigned="{'1' if not linked else '0'}">
            <td class="p-2 font-mono">{esc(L['admission_number'] or '')}</td>
            <td class="p-2 font-semibold text-slate-700">{esc(_full_name(L))}</td>
            <td class="p-2"><select name="stream_{L['id']}" data-original="{esc(cur_stream if linked else ('' if unassigned else cur_stream))}" class="combo-pick w-full border rounded-lg p-1.5 bg-white text-xs">{opts}</select></td>
        </tr>"""

    summary = "".join(
        f"<span class='text-[11px] font-semibold px-2.5 py-1 rounded-full bg-indigo-100 text-indigo-700 mr-1 mb-1 inline-block'>{esc(o['name'])}: {counts.get(o['name'], 0)}</span>" for o in options)
    summary += f"<span class='text-[11px] font-semibold px-2.5 py-1 rounded-full {'bg-amber-100 text-amber-800' if unlinked else 'bg-slate-100 text-slate-500'} mr-1 mb-1 inline-block'>Not linked: {unlinked}</span>"
    bulk_opts = '<option value="">Choose a combination…</option>' + "".join(f'<option value="{esc(o["name"])}">{esc(o["name"])}</option>' for o in options)
    tabs = "".join(
        f"""<a href="/admin/senior/assign-combinations/{school_id}?grade_name={urllib.parse.quote(g)}" class="px-3 py-1.5 rounded-lg text-xs font-bold transition {'bg-indigo-700 text-white' if g == grade_name else 'bg-white border border-slate-200 text-slate-600 hover:bg-slate-50'}">{g}</a>""" for g in SENIOR_GRADES)

    return HTMLResponse(f"""
    <!DOCTYPE html>
    <html>
    <head><meta name="viewport" content="width=device-width, initial-scale=1.0"><title>Elimu Hub | Assign Combinations</title><script src="https://cdn.jsdelivr.net/npm/@tailwindcss/browser@4"></script></head>
    <body class="bg-slate-100 min-h-screen p-4 sm:p-8">
        <div class="max-w-3xl mx-auto space-y-4">
            <div class="flex items-center justify-between">
                <h1 class="text-lg font-black text-slate-800">👥 Assign Learners to Combinations</h1>
                <a href="/timetable/combinations/{school_id}?grade_name={urllib.parse.quote(grade_name)}" class="text-xs font-bold text-slate-500 hover:text-slate-800">← Subject Combinations</a>
            </div>
            <div class="flex gap-2">{tabs}</div>
            {f"<div class='bg-emerald-50 border border-emerald-200 text-emerald-800 text-xs px-4 py-3 rounded-lg'>✅ Saved — {esc(saved)} learner(s) updated.</div>" if saved else ""}
            <div class="bg-white p-5 rounded-2xl border shadow-xs space-y-3">
                <p class="text-xs text-slate-500">A learner's combination decides their timetable and which subjects print on their report. Changing it never deletes marks already entered. Nothing is saved until you press <b>Save</b>.</p>
                <div>{summary}</div>
                {"<p class='text-xs text-amber-700 bg-amber-50 border border-amber-200 rounded-lg px-3 py-2'>No combinations are defined for " + esc(grade_name) + " yet — add them first on the Subject Combinations page.</p>" if not options else ""}
                <div class="flex flex-wrap gap-2 items-center">
                    <input type="text" id="search" placeholder="Search name or admission no…" class="flex-1 min-w-[160px] border rounded-lg px-3 py-2 text-xs">
                    <label class="text-xs text-slate-600 flex items-center gap-1"><input type="checkbox" id="onlyUnlinked"> Only not linked</label>
                </div>
                <div class="flex flex-wrap gap-2 items-center bg-slate-50 border rounded-lg p-2.5">
                    <span class="text-xs text-slate-600">Set every shown <b>not-linked</b> learner to</span>
                    <select id="bulkPick" class="border rounded-lg p-1.5 text-xs bg-white">{bulk_opts}</select>
                    <button type="button" id="bulkApply" class="text-xs font-bold bg-slate-700 text-white px-3 py-1.5 rounded-lg">Apply to the list</button>
                </div>
            </div>
            <form method="post" action="/api/v1/senior/assign-combinations/{school_id}" class="bg-white rounded-2xl border shadow-xs overflow-hidden" onsubmit="var b=this.querySelector('button[type=submit]'); b.disabled=true; b.textContent='Saving…';">
                <input type="hidden" name="grade_name" value="{esc(grade_name)}">
                <div class="overflow-x-auto"><table class="w-full text-left">
                    <thead><tr class="border-b-2 text-[11px] uppercase text-slate-400"><th class="p-2">Adm No.</th><th class="p-2">Learner</th><th class="p-2">Combination</th></tr></thead>
                    <tbody id="rows">{rows_html or "<tr><td colspan='3' class='p-6 text-center text-xs text-slate-400'>No learners in this grade.</td></tr>"}</tbody>
                </table></div>
                <div class="p-4 border-t flex items-center justify-between">
                    <span id="changeCount" class="text-xs text-slate-500">No changes yet</span>
                    <button type="submit" class="bg-emerald-700 hover:bg-emerald-800 text-white font-bold text-sm px-5 py-2.5 rounded-xl">Save Combinations</button>
                </div>
            </form>
        </div>
        <script>
        (function() {{
            var rows = Array.prototype.slice.call(document.querySelectorAll('.learner-row'));
            function refresh() {{
                var q = document.getElementById('search').value.toLowerCase();
                var only = document.getElementById('onlyUnlinked').checked;
                rows.forEach(function(r) {{
                    var show = r.getAttribute('data-search').indexOf(q) > -1 && (!only || r.getAttribute('data-unassigned') === '1');
                    r.style.display = show ? '' : 'none';
                }});
            }}
            function count() {{
                var n = 0;
                rows.forEach(function(r) {{
                    var s = r.querySelector('.combo-pick');
                    var changed = s.value !== s.getAttribute('data-original');
                    r.style.outline = changed ? '2px solid #6366f1' : '';
                    if (changed) n++;
                }});
                document.getElementById('changeCount').textContent = n ? n + ' unsaved change(s)' : 'No changes yet';
            }}
            document.getElementById('search').addEventListener('input', refresh);
            document.getElementById('onlyUnlinked').addEventListener('change', refresh);
            rows.forEach(function(r) {{ r.querySelector('.combo-pick').addEventListener('change', count); }});
            document.getElementById('bulkApply').addEventListener('click', function() {{
                var v = document.getElementById('bulkPick').value;
                if (!v) return;
                rows.forEach(function(r) {{
                    if (r.style.display !== 'none' && r.getAttribute('data-unassigned') === '1') {{ r.querySelector('.combo-pick').value = v; }}
                }});
                count();
            }});
        }})();
        </script>
    </body>
    </html>
    """)


@router.post("/api/v1/senior/assign-combinations/{school_id}")
async def assign_combinations_save(school_id: int, request: Request):
    """All-or-nothing: every choice is validated first, and if any one is
    not a real combination for the grade, NOTHING is saved."""
    auth_error = require_admin_session(request, school_id)
    if auth_error:
        return auth_error
    form = await request.form()
    grade_name = (form.get("grade_name") or "").strip()
    if grade_name not in SENIOR_GRADES:
        raise HTTPException(status_code=400, detail="Unknown grade.")
    wanted = {}
    for key in form.keys():
        if key.startswith("stream_") and key[7:].isdigit():
            wanted[int(key[7:])] = (form.get(key) or "").strip()

    changed = 0
    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT school_type FROM schools WHERE id = %s;", (school_id,))
            school = cur.fetchone()
            if not school or school['school_type'] != 'senior_school':
                raise HTTPException(status_code=403, detail="Subject combinations are only available for Senior School institutions.")
            options = get_senior_combination_options(cur, school_id).get(grade_name, [])
            valid = {o['name'].casefold(): o['name'] for o in options}
            cur.execute("""
                SELECT s.id, s.stream, s.first_name, s.last_name FROM students s
                JOIN classes c ON c.id = s.class_id
                WHERE s.school_id = %s AND c.grade_name = %s AND c.education_level = 'Senior School'
                  AND s.id = ANY(%s);
            """, (school_id, grade_name, list(wanted.keys()) or [0]))
            current = {r['id']: r for r in cur.fetchall()}

            updates, errors = [], []
            for sid, typed in wanted.items():
                row = current.get(sid)
                if not row:
                    continue    # not in this school/grade — ignored, never touched
                if typed == "" or typed.upper() == "SINGLE STREAM":
                    new = "SINGLE STREAM"
                elif typed.casefold() in valid:
                    new = valid[typed.casefold()]
                elif typed == (row['stream'] or ""):
                    continue    # an old value left exactly as it was
                else:
                    errors.append(f"{row['first_name']} {row['last_name']}: '{typed}'")
                    continue
                if new != (row['stream'] or "SINGLE STREAM"):
                    updates.append((new, sid, school_id, row['stream']))
            if errors:
                raise HTTPException(status_code=400, detail=f"Nothing was saved. These aren't combinations defined for {grade_name}: " + "; ".join(errors[:8]))
            for new, sid, sch, old in updates:
                cur.execute("UPDATE students SET stream = %s WHERE id = %s AND school_id = %s;", (new, sid, sch))
            changed = len(updates)
            conn.commit()
            if changed:
                _audit(cur, request, school_id, "senior_combinations_assigned", f"{changed} {grade_name} learner(s) assigned/changed combination")
                conn.commit()
    return RedirectResponse(url=f"/admin/senior/assign-combinations/{school_id}?grade_name={urllib.parse.quote(grade_name)}&saved={changed}", status_code=303)


def bootstrap_senior_school_schema():
    """Creates/upgrades everything this module owns: the classes
    (Grade 10-12), the Senior School subject pool, and the
    combination_subjects table. Purely additive — safe to run against a
    fresh install or one with years of live school data already in it."""
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            # Grade 10-12 classes. Safe, unused ids (12-14) rather than
            # renumbering anything — every existing school already has
            # real students tied to ids 1-11 (Grade 1-9 plus PP1/PP2),
            # and those must never move.
            classes_payload = [
                (12, 'Grade 10', 'Senior School'),
                (13, 'Grade 11', 'Senior School'),
                (14, 'Grade 12', 'Senior School'),
                (15, 'Form 4', 'Senior School'),  # last 8-4-4 class; not moved by Advance Classes
            ]
            for class_id, grade, level in classes_payload:
                cur.execute("INSERT INTO classes (id, grade_name, education_level) VALUES (%s, %s, %s) ON CONFLICT (id) DO NOTHING;", (class_id, grade, level))

            # The full pool a school can pick from when defining its own
            # subject combinations below — compulsory subjects every
            # student takes regardless of combination, plus the broad
            # elective pool spanning STEM, Social Sciences, and Arts &
            # Sports Science. Not every school offers every one of
            # these — this is the full menu, not a fixed list.
            subjects_payload = [
                'English', 'Kenyan Sign Language', 'Kiswahili',
                'Mathematics (Core)', 'Mathematics (Essential)', 'Advanced Mathematics',
                'Community Service Learning', 'Physical Education',
                'Biology', 'Chemistry', 'Physics', 'General Science', 'Computer Studies',
                'Agriculture', 'Building and Construction', 'Drawing and Design',
                'Business Studies', 'Geography', 'History and Citizenship',
                'Literature in English', 'Fasihi ya Kiswahili',
                'Christian Religious Education', 'Islamic Religious Education', 'Hindu Religious Education',
                'Music', 'Theatre and Film', 'Fine Art', 'Art and Design', 'Sports and Recreation Science',
                'French', 'German', 'Arabic', 'Mandarin',
                # Added for a real bulk combinations import — these are
                # genuine, distinct CBC Senior School subjects (Technical
                # Studies track and Home Science pathway) that weren't in
                # the original pool yet.
                'Aviation Technology', 'Electrical Technology', 'Mechanical Technology',
                'Woodwork / Metalwork', 'Home Science', 'Economics',
                'Indigenous Languages', 'Photography & Media Arts',
            ]
            subjects_payload += CBC_OFFICIAL_ADDITIONS
            for name in subjects_payload:
                cur.execute("INSERT INTO learning_areas (education_level, name) VALUES ('Senior School', %s) ON CONFLICT (education_level, name) DO NOTHING;", (name,))
            conn.commit()

            # --- Subject Combinations table ---
            # is_compulsory distinguishes the 4-5 subjects every
            # combination shares (English, Kiswahili, Mathematics, CSL,
            # PE) from the combination-specific electives, for display
            # purposes.
            cur.execute("""
                CREATE TABLE IF NOT EXISTS combination_subjects (
                    id SERIAL PRIMARY KEY,
                    school_id INTEGER REFERENCES schools(id) ON DELETE CASCADE,
                    grade_name VARCHAR(100) NOT NULL,
                    stream VARCHAR(150) NOT NULL,
                    learning_area_id INTEGER REFERENCES learning_areas(id) ON DELETE CASCADE,
                    is_compulsory BOOLEAN NOT NULL DEFAULT FALSE,
                    UNIQUE (school_id, grade_name, stream, learning_area_id)
                );
                CREATE INDEX IF NOT EXISTS idx_combination_subjects_lookup ON combination_subjects (school_id, grade_name, stream);
            """)
            conn.commit()


@router.get("/timetable/combinations/{school_id}", response_class=HTMLResponse)
def subject_combinations_view(school_id: int, request: Request, grade_name: str = "Grade 10", stream: str = "", orphans: str = None, old: str = None):
    """Lets a school define its own Subject Combinations for Senior
    School — each with a name (used as that combination's `stream`
    value) and a specific set of ELECTIVE subjects, since real schools
    each offer their own limited mix from the full Senior School
    pathway pool, not a fixed set of 3 pathways. The compulsory core
    (English, Kiswahili, Community Service Learning, Physical Education,
    plus a chosen Mathematics variant) is handled automatically — an
    admin only ever picks electives here, never re-ticks the same
    compulsory subjects for every combination."""
    auth_error = require_school_session(request, school_id)
    if auth_error:
        return auth_error

    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT id, name, school_type FROM schools WHERE id = %s;", (school_id,))
            school = cur.fetchone()
            if not school:
                raise HTTPException(status_code=404, detail="School not found.")
            if school['school_type'] != 'senior_school':
                raise HTTPException(status_code=403, detail="Subject Combinations are only available for Senior School institutions. Change this school's type in its registration profile if this is incorrect.")

            # Electives only — the auto-compulsory subjects and the
            # Mathematics variants are handled separately below, never
            # shown as pickable checkboxes here.
            excluded_names = AUTO_COMPULSORY_SUBJECTS + MATHEMATICS_VARIANTS
            cur.execute(
                "SELECT id, name FROM learning_areas WHERE education_level = 'Senior School' AND name != ALL(%s) ORDER BY name ASC;",
                (excluded_names,)
            )
            elective_pool = cur.fetchall()

            cur.execute("""
                SELECT stream, la.id AS learning_area_id, la.name AS subject_name, cs.is_compulsory
                FROM combination_subjects cs JOIN learning_areas la ON cs.learning_area_id = la.id
                WHERE cs.school_id = %s AND cs.grade_name = %s
                ORDER BY stream ASC, la.name ASC;
            """, (school_id, grade_name))
            rows = cur.fetchall()

            # The actual, real stream values students in this grade are
            # registered with — shown as suggestions so a combination
            # name can be picked to match exactly, rather than free-typed
            # and risking a mismatch (confirmed as a real, reported bug:
            # a combination saved under a slightly different name than a
            # student's actual stream shows as having "no subjects
            # defined" on the Assign Teachers page, even though subjects
            # WERE defined — just under a name that doesn't match).
            cur.execute("""
                SELECT DISTINCT s.stream FROM students s
                JOIN classes c ON s.class_id = c.id
                WHERE s.school_id = %s AND c.grade_name = %s AND c.education_level = 'Senior School'
                  AND s.stream IS NOT NULL AND s.stream != '' ORDER BY s.stream ASC;
            """, (school_id, grade_name))
            real_student_streams = [r['stream'] for r in cur.fetchall()]

            cur.execute("""
                SELECT s.stream, COUNT(*) AS n FROM students s JOIN classes c ON s.class_id = c.id
                WHERE s.school_id = %s AND c.grade_name = %s AND c.education_level = 'Senior School'
                  AND (s.status IS NULL OR s.status != 'GRADUATED')
                GROUP BY s.stream;
            """, (school_id, grade_name))
            learner_counts = {r['stream']: r['n'] for r in cur.fetchall()}

    combinations = {}
    for r in rows:
        combinations.setdefault(r['stream'], []).append(r)

    grade_tabs = "".join(
        f"""<a href="/timetable/combinations/{school_id}?grade_name={urllib.parse.quote(g)}"
               class="px-3 py-1.5 rounded-lg text-xs font-bold transition {'bg-indigo-700 text-white' if g == grade_name else 'bg-white border border-slate-200 text-slate-600 hover:bg-slate-50'}">{g}</a>"""
        for g in SENIOR_GRADES
    )

    _total_learners = sum(learner_counts.values())
    _unlinked = sum(n for s, n in learner_counts.items() if s not in combinations)
    assign_bar_html = f"""<div class="bg-white border rounded-2xl px-4 py-3 flex flex-wrap items-center justify-between gap-2">
                <span class="text-xs text-slate-600">👥 <b>{_total_learners}</b> learner(s) in {esc(grade_name)} · <b class="{'text-amber-700' if _unlinked else 'text-emerald-700'}">{_unlinked}</b> not linked to a combination</span>
                <a href="/admin/senior/assign-combinations/{school_id}?grade_name={urllib.parse.quote(grade_name)}" class="text-xs font-bold bg-indigo-700 hover:bg-indigo-800 text-white px-3 py-2 rounded-lg">Assign learners to combinations →</a>
            </div>""" + (f"""<div class="bg-amber-50 border border-amber-200 text-amber-800 text-xs px-4 py-3 rounded-xl">⚠ {esc(orphans)} learner(s) are still registered under the old name <b>{esc(old or '')}</b>. Renaming a combination doesn't move learners — reassign them on the Assign Learners page.</div>""" if orphans and orphans != "0" else "")

    existing_html = ""
    for combo_name, subjects in combinations.items():
        _notes = cbc_advisories(subjects)
        advisory_html = ("<ul class='mt-2 space-y-1'>" + "".join(f"<li class='text-[11px] text-amber-700 bg-amber-50 border border-amber-200 rounded-lg px-2.5 py-1.5'>⚠ {esc(n)}</li>" for n in _notes) + "</ul>") if _notes else "<p class='mt-2 text-[11px] text-emerald-700'>✓ Matches the CBC structure (4 compulsory + 3 electives)</p>"
        subject_chips = "".join(
            f"<span class='text-[11px] font-semibold px-2 py-1 rounded-full {'bg-indigo-100 text-indigo-700' if s['is_compulsory'] else 'bg-slate-100 text-slate-600'} mr-1 mb-1 inline-block'>{esc(s['subject_name'])}{' *' if s['is_compulsory'] else ''}</span>"
            for s in subjects
        )
        existing_html += f"""
        <div class="bg-white p-4 rounded-2xl border shadow-xs mb-3">
            <div class="flex justify-between items-start gap-2">
                <div><h3 class="text-sm font-black text-slate-800">{esc(combo_name)}</h3><p class="text-[11px] text-slate-500 mt-0.5">👥 {learner_counts.get(combo_name, 0)} learner(s) linked</p></div>
                <div class="flex gap-2 shrink-0">
                    <form action="/api/v1/timetable/combinations/rename/{school_id}" method="post" class="flex gap-1 items-center" onsubmit="return this.new_stream.value.trim() !== '';">
                        <input type="hidden" name="grade_name" value="{esc(grade_name)}">
                        <input type="hidden" name="old_stream" value="{esc(combo_name)}">
                        <input type="text" name="new_stream" placeholder="Rename to exactly match student stream" class="text-[11px] border rounded-lg px-2 py-1 w-48">
                        <button type="submit" class="text-[11px] font-bold text-indigo-700 hover:underline whitespace-nowrap">Rename</button>
                    </form>
                    <form action="/api/v1/timetable/combinations/delete/{school_id}" method="post" onsubmit="return confirm('Delete the combination \\'{esc(combo_name)}\\' for {esc(grade_name)}? This does NOT affect students already assigned this stream — reassign them first if needed.');">
                        <input type="hidden" name="grade_name" value="{esc(grade_name)}">
                        <input type="hidden" name="stream" value="{esc(combo_name)}">
                        <button type="submit" class="text-[11px] font-bold text-rose-600 hover:underline">Delete</button>
                    </form>
                </div>
            </div>
            <div class="mt-2">{subject_chips}</div>
            {advisory_html}
        </div>
        """

    auto_compulsory_chips = "".join(
        f"<span class='text-[11px] font-semibold px-2 py-1 rounded-full bg-indigo-100 text-indigo-700 mr-1 mb-1 inline-block'>{esc(name)}</span>"
        for name in AUTO_COMPULSORY_SUBJECTS
    )
    math_variant_radios = "".join(
        f"""<label class="flex items-center gap-2 text-xs p-1.5 hover:bg-slate-50 rounded-lg cursor-pointer">
            <input type="radio" name="math_variant" value="{esc(v)}" {"required" if i == 0 else ""} class="rounded">
            <span>{esc(v)}</span>
        </label>"""
        for i, v in enumerate(MATHEMATICS_VARIANTS)
    )
    elective_checkboxes = "".join(
        f"""<label class="flex items-center gap-2 text-xs p-1.5 hover:bg-slate-50 rounded-lg cursor-pointer">
            <input type="checkbox" name="elective_ids" value="{s['id']}" class="rounded">
            <span>{esc(s['name'])}</span>
        </label>"""
        for s in elective_pool
    )

    return f"""
    <!DOCTYPE html>
    <html>
    <head><meta name="viewport" content="width=device-width, initial-scale=1.0"><title>Elimu Hub | Subject Combinations</title><script src="https://cdn.jsdelivr.net/npm/@tailwindcss/browser@4"></script></head>
    <body class="bg-slate-100 min-h-screen p-4 sm:p-8">
        <div class="max-w-3xl mx-auto space-y-4">
            <a href="/timetable/dashboard/{school_id}" class="text-slate-500 hover:text-slate-700 text-xs font-bold inline-block">← Back to Timetable Workspace</a>
            <div class="bg-white p-6 rounded-2xl border shadow-xs">
                <h2 class="text-lg font-black text-slate-800">🎓 Subject Combinations</h2>
                <p class="text-xs text-slate-400 mb-3">{esc(school['name'])} — pick the electives your school offers; the compulsory core is added automatically. Each combination becomes a schedulable stream, e.g. "{esc(grade_name)}" + "STEM - Medicine Track".</p>
                <div class="flex gap-2 items-center">
                    <div class="flex gap-2">{grade_tabs}</div>
                    <a href="/timetable/combinations/import/{school_id}" class="ml-auto text-xs font-bold text-indigo-700 hover:underline whitespace-nowrap">📤 Bulk Import from CSV</a>
                </div>
            </div>

            {assign_bar_html}

            <div class="bg-indigo-50 border border-indigo-200 text-indigo-900 text-xs rounded-2xl px-4 py-3 leading-relaxed">
                <b>CBC Senior School structure.</b> Each learner takes <b>7 examinable subjects</b>: 4 compulsory (English, Kiswahili — or Kenyan Sign Language for learners with hearing disabilities — Core or Essential Mathematics, and Community Service Learning) plus <b>3 electives</b>, at least 2 from the learner's chosen pathway (STEM, Social Sciences, or Arts &amp; Sports Science). Core Mathematics is for STEM; Essential Mathematics for the other pathways. Physical Education, ICT Skills and the Pastoral/Religious Programme are taught to everyone but are not examined. Notes below are advisory — they never change what you've saved.
            </div>

            <div>
                <h3 class="text-xs font-bold uppercase tracking-wider text-slate-400 mb-2">Existing combinations for {esc(grade_name)}</h3>
                {existing_html or "<p class='text-xs text-slate-400 italic px-1'>None defined yet — add your first one below.</p>"}
            </div>

            <div class="bg-white p-6 rounded-2xl border shadow-xs">
                <h3 class="text-sm font-black text-slate-800 mb-3">+ Add a new combination</h3>
                {f"<div class='bg-amber-50 border border-amber-200 text-amber-800 text-xs px-3 py-2 rounded-lg mb-3'>Setting up subjects for <b>{esc(stream)}</b> — the name below is pre-filled to match exactly. Don't change it unless you mean to create a different combination.</div>" if stream else ""}
                <form action="/api/v1/timetable/combinations/{school_id}" method="post" class="space-y-3">
                    <input type="hidden" name="grade_name" value="{esc(grade_name)}">
                    <div>
                        <label class="text-xs font-bold text-slate-600">Combination Name</label>
                        <input type="text" name="stream" value="{esc(stream)}" placeholder="e.g. STEM - Medicine Track" list="real-streams" class="w-full border p-2.5 rounded-lg mt-1 text-sm" required>
                        <datalist id="real-streams">
                            {"".join(f'<option value="{esc(s)}">' for s in real_student_streams)}
                        </datalist>
                        {f"<p class='text-[10px] text-slate-400 mt-1'>Streams your students are actually registered with: {', '.join(esc(s) for s in real_student_streams)}</p>" if real_student_streams and not stream else ""}
                    </div>
                    <div>
                        <label class="text-xs font-bold text-slate-600">Compulsory (every combination automatically includes these)</label>
                        <div class="mt-1">{auto_compulsory_chips}</div>
                    </div>
                    <div>
                        <label class="text-xs font-bold text-slate-600">Mathematics — choose the variant this combination uses</label>
                        <div class="mt-1 border rounded-lg p-2">{math_variant_radios}</div>
                    </div>
                    <div>
                        <label class="text-xs font-bold text-slate-600">Electives — tick the ones this combination offers</label>
                        <div class="mt-1 border rounded-lg p-2 max-h-72 overflow-y-auto">{elective_checkboxes}</div>
                    </div>
                    <button type="submit" class="w-full bg-indigo-700 hover:bg-indigo-800 text-white font-bold py-2.5 rounded-lg text-sm transition">Save Combination</button>
                </form>
            </div>
        </div>
    </body>
    </html>
    """


@router.post("/api/v1/timetable/combinations/{school_id}")
async def save_subject_combination(school_id: int, request: Request):
    auth_error = require_admin_session(request, school_id)
    if auth_error:
        return auth_error

    form = await request.form()
    grade_name = form.get("grade_name", "").strip()
    stream = form.get("stream", "").strip()
    math_variant = form.get("math_variant", "").strip()
    elective_ids = form.getlist("elective_ids")

    if not grade_name or not stream:
        raise HTTPException(status_code=400, detail="Grade and combination name are both required.")
    if not math_variant or math_variant not in MATHEMATICS_VARIANTS:
        raise HTTPException(status_code=400, detail="Choose which Mathematics variant this combination uses.")

    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT school_type FROM schools WHERE id = %s;", (school_id,))
            school = cur.fetchone()
            if not school or school['school_type'] != 'senior_school':
                raise HTTPException(status_code=403, detail="Subject Combinations are only available for Senior School institutions.")

            # Resolve the auto-compulsory subject names (fixed, same for
            # every combination) plus the chosen Mathematics variant into
            # their learning_area ids — these are never shown as
            # checkboxes, so there's nothing for the admin to submit for
            # them; they're always compulsory=True whenever a
            # combination is saved.
            compulsory_names = AUTO_COMPULSORY_SUBJECTS + [math_variant]
            if grade_name == "Form 4":  # 8-4-4 has no Community Service Learning
                compulsory_names = [n for n in compulsory_names if n != "Community Service Learning"]
            cur.execute(
                "SELECT id FROM learning_areas WHERE education_level = 'Senior School' AND name = ANY(%s);",
                (compulsory_names,)
            )
            compulsory_ids = [r['id'] for r in cur.fetchall()]

            _drop_other_math_variants(cur, school_id, grade_name, stream, math_variant)
            for lid in compulsory_ids:
                cur.execute("""
                    INSERT INTO combination_subjects (school_id, grade_name, stream, learning_area_id, is_compulsory)
                    VALUES (%s, %s, %s, %s, TRUE)
                    ON CONFLICT (school_id, grade_name, stream, learning_area_id)
                    DO UPDATE SET is_compulsory = TRUE;
                """, (school_id, grade_name, stream, lid))

            for eid in elective_ids:
                cur.execute("""
                    INSERT INTO combination_subjects (school_id, grade_name, stream, learning_area_id, is_compulsory)
                    VALUES (%s, %s, %s, %s, FALSE)
                    ON CONFLICT (school_id, grade_name, stream, learning_area_id)
                    DO UPDATE SET is_compulsory = FALSE;
                """, (school_id, grade_name, stream, int(eid)))
            conn.commit()

    return RedirectResponse(url=f"/timetable/combinations/{school_id}?grade_name={urllib.parse.quote(grade_name)}", status_code=303)


@router.post("/api/v1/timetable/combinations/delete/{school_id}")
async def delete_subject_combination(school_id: int, request: Request):
    auth_error = require_admin_session(request, school_id)
    if auth_error:
        return auth_error

    form = await request.form()
    grade_name = form.get("grade_name", "").strip()
    stream = form.get("stream", "").strip()

    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT school_type FROM schools WHERE id = %s;", (school_id,))
            school = cur.fetchone()
            if not school or school['school_type'] != 'senior_school':
                raise HTTPException(status_code=403, detail="Subject Combinations are only available for Senior School institutions.")

            cur.execute("DELETE FROM combination_subjects WHERE school_id = %s AND grade_name = %s AND stream = %s;", (school_id, grade_name, stream))
            conn.commit()

    return RedirectResponse(url=f"/timetable/combinations/{school_id}?grade_name={urllib.parse.quote(grade_name)}", status_code=303)


@router.post("/api/v1/timetable/combinations/rename/{school_id}")
async def rename_subject_combination(school_id: int, request: Request):
    """Fixes exactly the real, confirmed issue: the combination's name
    is free-typed on this page (no pre-fill, no link to real student
    stream values), so it's easy to end up with subjects saved under a
    name that doesn't exactly match the actual `stream` value students
    are registered with (e.g. typed "East" or "STEM - East" when
    students are actually on stream "EAST") — the Assign Teachers page
    then correctly reports "no subjects defined", since as far as the
    database is concerned, they genuinely aren't defined for that exact
    stream string. Renaming updates every combination_subjects row for
    the old name to the new one — no need to redo elective selection
    from scratch."""
    auth_error = require_admin_session(request, school_id)
    if auth_error:
        return auth_error

    form = await request.form()
    grade_name = form.get("grade_name", "").strip()
    old_stream = form.get("old_stream", "").strip()
    new_stream = form.get("new_stream", "").strip()

    if not grade_name or not old_stream or not new_stream:
        raise HTTPException(status_code=400, detail="Grade, current name, and new name are all required.")

    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT school_type FROM schools WHERE id = %s;", (school_id,))
            school = cur.fetchone()
            if not school or school['school_type'] != 'senior_school':
                raise HTTPException(status_code=403, detail="Subject Combinations are only available for Senior School institutions.")

            # If a combination already exists under new_stream, merge into
            # it rather than crash on the unique constraint — the newer
            # (old_stream) row for a given subject wins, since renaming
            # is a deliberate "this is now the correct name" action.
            cur.execute("""
                DELETE FROM combination_subjects
                WHERE school_id = %s AND grade_name = %s AND stream = %s
                  AND learning_area_id IN (
                      SELECT learning_area_id FROM combination_subjects WHERE school_id = %s AND grade_name = %s AND stream = %s
                  );
            """, (school_id, grade_name, new_stream, school_id, grade_name, old_stream))
            cur.execute("""
                UPDATE combination_subjects SET stream = %s
                WHERE school_id = %s AND grade_name = %s AND stream = %s;
            """, (new_stream, school_id, grade_name, old_stream))
            conn.commit()
            # Learners keep the stream they were registered with, so any still
            # on the OLD name are no longer linked — say so rather than let it
            # pass silently.
            cur.execute("""
                SELECT COUNT(*) AS n FROM students s JOIN classes c ON s.class_id = c.id
                WHERE s.school_id = %s AND c.grade_name = %s AND c.education_level = 'Senior School'
                  AND s.stream = %s AND (s.status IS NULL OR s.status != 'GRADUATED') AND %s != %s;
            """, (school_id, grade_name, old_stream, old_stream, new_stream))
            orphaned = int(cur.fetchone()['n'])

    extra = f"&orphans={orphaned}&old={urllib.parse.quote(old_stream)}" if orphaned else ""
    return RedirectResponse(url=f"/timetable/combinations/{school_id}?grade_name={urllib.parse.quote(grade_name)}{extra}", status_code=303)


@router.get("/timetable/combinations/import/{school_id}", response_class=HTMLResponse)
def combinations_import_form(school_id: int, request: Request, error: str = None, imported: str = None):
    """Bulk-define combinations from a CSV instead of one at a time
    through the form — same underlying save as the manual form (goes
    through combination_subjects, per-school, using this school's real
    learning_areas), just accepting many rows at once. Deliberately
    all-or-nothing: every row is validated BEFORE anything is saved, so
    a typo three rows down can't leave the database half-imported."""
    auth_error = require_school_session(request, school_id)
    if auth_error:
        return auth_error

    return HTMLResponse(f"""
    <!DOCTYPE html>
    <html>
    <head><meta name="viewport" content="width=device-width, initial-scale=1.0"><title>Elimu Hub | Bulk Import Combinations</title><script src="https://cdn.jsdelivr.net/npm/@tailwindcss/browser@4"></script></head>
    <body class="bg-slate-100 min-h-screen p-4 sm:p-8">
        <div class="max-w-2xl mx-auto space-y-4">
            <div class="flex items-center justify-between">
                <h1 class="text-lg font-black text-slate-800">📤 Bulk Import Subject Combinations</h1>
                <a href="/timetable/combinations/{school_id}" class="text-xs font-bold text-slate-500 hover:text-slate-800">← Back</a>
            </div>
            {f"<div class='bg-rose-50 border border-rose-200 text-rose-700 text-xs px-4 py-3 rounded-lg whitespace-pre-wrap'>{esc(error)}</div>" if error else ""}
            {f"<div class='bg-emerald-50 border border-emerald-200 text-emerald-800 text-xs px-4 py-3 rounded-lg'>✅ Imported {esc(imported)} combination(s).</div>" if imported else ""}
            <div class="bg-indigo-50 p-6 rounded-2xl border border-indigo-200 shadow-xs">
                <h2 class="text-sm font-black text-slate-800 mb-1">📚 Import Standard KCSE Combinations</h2>
                <p class="text-xs text-slate-500 mb-3">{len(STANDARD_KCSE_COMBINATIONS)} ready-made combinations spanning STEM, Social Sciences, and Arts &amp; Sports Science, added to Grade 10, 11 and 12 at once. You can delete or adjust any that don't match what your school actually offers afterward — same as one you'd created by hand.</p>
                <form action="/api/v1/timetable/combinations/import-standard/{school_id}" method="post" onsubmit="return confirm('Import {len(STANDARD_KCSE_COMBINATIONS)} standard combinations across Grade 10, 11 and 12? You can delete individual ones afterward if your school doesn\\'t offer them.');">
                    <button type="submit" class="w-full bg-indigo-700 hover:bg-indigo-800 text-white font-bold py-2.5 rounded-lg text-sm transition">Import {len(STANDARD_KCSE_COMBINATIONS)} Standard Combinations</button>
                </form>
            </div>
            <div class="text-center text-[11px] text-slate-400 font-bold uppercase tracking-wider">— or, for your own custom list —</div>
            <div class="bg-white p-6 rounded-2xl border shadow-xs">
                <h2 class="text-sm font-black text-slate-800 mb-2">CSV Format</h2>
                <p class="text-xs text-slate-500 mb-3">One row per combination. Compulsory subjects (English, Kiswahili, Community Service Learning, Physical Education) are added automatically — don't include them.</p>
                <div class="bg-slate-50 border rounded-lg p-3 overflow-x-auto">
                    <table class="text-[11px] font-mono whitespace-nowrap">
                        <tr class="font-bold text-slate-600"><td class="pr-4">grade_name</td><td class="pr-4">stream</td><td class="pr-4">math_variant</td><td class="pr-4">elective1</td><td class="pr-4">elective2</td><td>elective3</td></tr>
                        <tr class="text-slate-500"><td class="pr-4">Grade 10</td><td class="pr-4">STEM - Pure Sciences</td><td class="pr-4">Mathematics (Core)</td><td class="pr-4">Chemistry</td><td class="pr-4">Biology</td><td></td></tr>
                    </table>
                </div>
                <p class="text-xs text-slate-500 mt-3"><b>math_variant</b> must be exactly one of: {", ".join(esc(v) for v in MATHEMATICS_VARIANTS)}.</p>
                <p class="text-xs text-slate-500 mt-1">Elective columns (elective1, elective2, ...) can be as many as you need — leave any unused ones blank. Each subject name must exactly match one already in your Senior School subject list.</p>
            </div>
            <div class="bg-white p-6 rounded-2xl border shadow-xs">
                <form action="/api/v1/timetable/combinations/import/{school_id}" method="post" enctype="multipart/form-data" class="space-y-3">
                    <input type="file" name="csv_file" accept=".csv" required class="w-full border p-2.5 rounded-lg text-sm">
                    <button type="submit" class="w-full bg-indigo-700 hover:bg-indigo-800 text-white font-bold py-2.5 rounded-lg text-sm transition">Validate & Import</button>
                </form>
            </div>
        </div>
    </body>
    </html>
    """)


@router.post("/api/v1/timetable/combinations/import-standard/{school_id}")
def import_standard_combinations(request: Request, school_id: int):
    """Same underlying write as the CSV importer's save step — the only
    difference is the data comes from STANDARD_KCSE_COMBINATIONS instead
    of an uploaded file. Every subject name in that constant was already
    confirmed against this platform's real Senior School subject pool,
    so — unlike the CSV path — there's no user-supplied data to validate
    here; a lookup coming back empty for one of these subjects would
    mean the subject pool itself changed, not a bad import."""
    auth_error = require_admin_session(request, school_id)
    if auth_error:
        return auth_error

    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT school_type FROM schools WHERE id = %s;", (school_id,))
            school = cur.fetchone()
            if not school or school['school_type'] != 'senior_school':
                raise HTTPException(status_code=403, detail="Subject Combinations are only available for Senior School institutions.")

            cur.execute("SELECT id, name FROM learning_areas WHERE education_level = 'Senior School';")
            subject_name_to_id = {r['name']: r['id'] for r in cur.fetchall()}
            cur.execute("SELECT id FROM learning_areas WHERE education_level = 'Senior School' AND name = ANY(%s);", (AUTO_COMPULSORY_SUBJECTS,))
            compulsory_ids = [r['id'] for r in cur.fetchall()]

            imported_count = 0
            for stream, math_variant, electives in STANDARD_KCSE_COMBINATIONS:
                math_variant_id = subject_name_to_id.get(math_variant)
                elective_ids = [subject_name_to_id[e] for e in electives if e in subject_name_to_id]
                for grade_name in ["Grade 10", "Grade 11", "Grade 12"]:
                    _drop_other_math_variants(cur, school_id, grade_name, stream, math_variant)
                    for lid in compulsory_ids + ([math_variant_id] if math_variant_id else []):
                        cur.execute("""
                            INSERT INTO combination_subjects (school_id, grade_name, stream, learning_area_id, is_compulsory)
                            VALUES (%s, %s, %s, %s, TRUE)
                            ON CONFLICT (school_id, grade_name, stream, learning_area_id)
                            DO UPDATE SET is_compulsory = TRUE;
                        """, (school_id, grade_name, stream, lid))
                    for eid in elective_ids:
                        cur.execute("""
                            INSERT INTO combination_subjects (school_id, grade_name, stream, learning_area_id, is_compulsory)
                            VALUES (%s, %s, %s, %s, FALSE)
                            ON CONFLICT (school_id, grade_name, stream, learning_area_id)
                            DO UPDATE SET is_compulsory = FALSE;
                        """, (school_id, grade_name, stream, eid))
                imported_count += 1   # one per combination (it is added to all 3 grades)
            conn.commit()

    return RedirectResponse(url=f"/timetable/combinations/import/{school_id}?imported={imported_count}", status_code=303)


@router.post("/api/v1/timetable/combinations/import/{school_id}")
async def combinations_import_save(school_id: int, request: Request, csv_file: UploadFile = File(...)):
    auth_error = require_admin_session(request, school_id)
    if auth_error:
        return auth_error

    raw_bytes = await csv_file.read()
    try:
        text = raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError:
        return RedirectResponse(url=f"/timetable/combinations/import/{school_id}?error={urllib.parse.quote('Could not read this file as text — make sure it is saved as a CSV.')}", status_code=303)

    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames or "grade_name" not in reader.fieldnames or "stream" not in reader.fieldnames or "math_variant" not in reader.fieldnames:
        return RedirectResponse(url=f"/timetable/combinations/import/{school_id}?error={urllib.parse.quote('CSV is missing required columns: grade_name, stream, math_variant.')}", status_code=303)

    elective_cols = [c for c in reader.fieldnames if c.startswith("elective")]
    rows = list(reader)
    if not rows:
        return RedirectResponse(url=f"/timetable/combinations/import/{school_id}?error={urllib.parse.quote('The CSV has no data rows.')}", status_code=303)

    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT school_type FROM schools WHERE id = %s;", (school_id,))
            school = cur.fetchone()
            if not school or school['school_type'] != 'senior_school':
                raise HTTPException(status_code=403, detail="Subject Combinations are only available for Senior School institutions.")

            cur.execute("SELECT id, name FROM learning_areas WHERE education_level = 'Senior School';")
            subject_name_to_id = {r['name']: r['id'] for r in cur.fetchall()}
            cur.execute("SELECT id FROM learning_areas WHERE education_level = 'Senior School' AND name = ANY(%s);", (AUTO_COMPULSORY_SUBJECTS,))
            compulsory_ids = [r['id'] for r in cur.fetchall()]

            # Validate every row FIRST, collecting every problem found, so
            # one bad row's error doesn't hide the next one — an admin
            # fixing a 40-row CSV one error at a time would be painful.
            errors = []
            parsed_rows = []
            for i, row in enumerate(rows, start=2):  # row 1 is the header
                grade_name = (row.get("grade_name") or "").strip()
                stream = (row.get("stream") or "").strip()
                math_variant = (row.get("math_variant") or "").strip()
                electives = [(row.get(c) or "").strip() for c in elective_cols]
                electives = [e for e in electives if e]

                if not grade_name or not stream:
                    errors.append(f"Row {i}: grade_name and stream are both required.")
                    continue
                if math_variant not in MATHEMATICS_VARIANTS:
                    errors.append(f"Row {i} ({stream}): math_variant '{math_variant}' must be exactly one of: {', '.join(MATHEMATICS_VARIANTS)}.")
                    continue
                math_variant_id = subject_name_to_id.get(math_variant)

                elective_ids = []
                row_has_unknown_subject = False
                for e in electives:
                    if e not in subject_name_to_id:
                        errors.append(f"Row {i} ({stream}): subject '{e}' doesn't match any existing Senior School subject.")
                        row_has_unknown_subject = True
                    else:
                        elective_ids.append(subject_name_to_id[e])
                if row_has_unknown_subject:
                    continue

                parsed_rows.append((grade_name, stream, math_variant_id, elective_ids, math_variant))

            if errors:
                error_text = f"Found {len(errors)} problem(s) — nothing was imported. Fix these and try again:\n\n" + "\n".join(errors[:30])
                if len(errors) > 30:
                    error_text += f"\n... and {len(errors) - 30} more."
                return RedirectResponse(url=f"/timetable/combinations/import/{school_id}?error={urllib.parse.quote(error_text)}", status_code=303)

            for grade_name, stream, math_variant_id, elective_ids, math_variant_name in parsed_rows:
                _drop_other_math_variants(cur, school_id, grade_name, stream, math_variant_name)
                for lid in compulsory_ids + ([math_variant_id] if math_variant_id else []):
                    cur.execute("""
                        INSERT INTO combination_subjects (school_id, grade_name, stream, learning_area_id, is_compulsory)
                        VALUES (%s, %s, %s, %s, TRUE)
                        ON CONFLICT (school_id, grade_name, stream, learning_area_id)
                        DO UPDATE SET is_compulsory = TRUE;
                    """, (school_id, grade_name, stream, lid))
                for eid in elective_ids:
                    cur.execute("""
                        INSERT INTO combination_subjects (school_id, grade_name, stream, learning_area_id, is_compulsory)
                        VALUES (%s, %s, %s, %s, FALSE)
                        ON CONFLICT (school_id, grade_name, stream, learning_area_id)
                        DO UPDATE SET is_compulsory = FALSE;
                    """, (school_id, grade_name, stream, eid))
            conn.commit()

    return RedirectResponse(url=f"/timetable/combinations/import/{school_id}?imported={len(parsed_rows)}", status_code=303)

