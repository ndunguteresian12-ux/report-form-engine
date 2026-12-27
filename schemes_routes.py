"""
schemes_routes.py — Schemes of Work module for Elimu Hub.

Workflow:
  1. Super Admin uploads a master scheme (PDF) for a subject/grade/term,
     tagged with metadata. The system attempts to parse it into structured
     rows (week, lesson, strand, sub-strand, objectives, activities, key
     inquiry questions, resources, assessment). Since PDF table extraction
     is inherently unreliable, the parse is never trusted blindly — Super
     Admin reviews and corrects the parsed rows in a web editor before the
     scheme is finalized as a master template.
  2. School Admins see available masters matching their school's grades
     and can "Import" one, creating a school-specific COPY (never editing
     the master itself) — then assign that copy to the teacher who
     actually teaches that subject/grade.
  3. Teachers see schemes assigned to them in their staff portal, can
     freely edit any field (per explicit product decision — this is their
     document to adapt), and print a professional-looking document with
     their name/TSC number in the header.

Master and copy are separate tables throughout, deliberately: editing a
school's copy must never alter the master template other schools import
from, and re-importing a master must never silently overwrite a
teacher's in-progress customizations.
"""

import os
import re
import logging
import urllib.parse
from fastapi import APIRouter, Request, HTTPException, Form, UploadFile, File
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from starlette.concurrency import run_in_threadpool

from shared import (
    esc,
    get_db_connection,
    RealDictCursor,
    require_school_session,
    require_admin_session,
    require_superadmin_session,
    get_dashboard_url,
    get_current_session_user,
)

router = APIRouter()
logger = logging.getLogger(__name__)

EDUCATION_LEVELS = ["Lower Primary", "Upper Primary", "Junior School"]


def _normalize_match_key(text):
    """Loosens subject/grade name comparisons so real inconsistencies in
    how names get typed or seeded elsewhere in the app (case differences,
    a stray trailing period, extra whitespace) don't silently break the
    exact-match filter below. Confirmed against this app's own seed data
    in main.py: Lower Primary subjects are stored ALL CAPS ('MATHEMATICS'),
    Junior/Upper Primary are stored Title Case with some carrying a
    trailing period ('Integrated science.'), while a scheme master's
    subject_name is freely typed by the super admin at upload time
    ('Mathematics', 'Integrated Science') — none of which match the
    timetable data byte-for-byte, even when they clearly mean the same
    subject. This keeps the filter meaningful without requiring every
    scheme upload to retype subject names to match a specific school's
    exact historical seed casing/punctuation."""
    return re.sub(r"[^a-z0-9]", "", (text or "").lower())


def bootstrap_schemes_schema():
    """Creates/upgrades every table this module owns. Purely additive."""
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            # --- Master templates, uploaded once by Super Admin, shared
            # across every school that teaches that subject/grade. ---
            cur.execute("""
                CREATE TABLE IF NOT EXISTS scheme_masters (
                    id SERIAL PRIMARY KEY,
                    subject_name VARCHAR(150) NOT NULL,
                    grade_name VARCHAR(100) NOT NULL,
                    education_level VARCHAR(100) NOT NULL,
                    term VARCHAR(20) NOT NULL,
                    year INTEGER NOT NULL,
                    title VARCHAR(255),
                    source_pdf_url TEXT,
                    source_pdf_filename VARCHAR(255),
                    parse_review_status VARCHAR(20) NOT NULL DEFAULT 'draft',
                    created_by_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
                    created_at TIMESTAMP DEFAULT NOW(),
                    published_at TIMESTAMP
                );
            """)
            # The original uploaded PDF, stored directly rather than
            # depending on Supabase Storage being configured — parsing
            # can miss content on some document layouts, and having the
            # real source right there to reference (not just a filename)
            # is what makes filling in the gaps during review actually
            # fast and trustworthy, rather than a guessing game.
            cur.execute("ALTER TABLE scheme_masters ADD COLUMN IF NOT EXISTS source_pdf_data BYTEA;")
            cur.execute("""
                CREATE TABLE IF NOT EXISTS scheme_master_rows (
                    id SERIAL PRIMARY KEY,
                    master_id INTEGER REFERENCES scheme_masters(id) ON DELETE CASCADE,
                    sort_order INTEGER NOT NULL DEFAULT 0,
                    week_number TEXT,
                    lesson_number TEXT,
                    strand TEXT,
                    sub_strand TEXT,
                    learning_outcomes TEXT,
                    learning_experiences TEXT,
                    key_inquiry_questions TEXT,
                    learning_resources TEXT,
                    assessment_methods TEXT,
                    reflection TEXT
                );
            """)
            # Widen existing deployments too — these were originally
            # VARCHAR(20), which is too tight for whatever a real uploaded
            # document sometimes puts in a "week"/"lesson" cell (a whole
            # phrase, a merged cell, a misaligned column from the source
            # document). Every other field in this table was always TEXT;
            # these two never had a real reason to be shorter, and the
            # mismatch caused uploads to crash with StringDataRightTruncation
            # whenever a real document didn't fit the artificial limit.
            # ALTER COLUMN TYPE to TEXT is always safe and lossless here —
            # it only widens, never truncates existing data — and is a
            # no-op to re-run on a database that's already been widened.
            cur.execute("ALTER TABLE scheme_master_rows ALTER COLUMN week_number TYPE TEXT;")
            cur.execute("ALTER TABLE scheme_master_rows ALTER COLUMN lesson_number TYPE TEXT;")

            # --- Per-school copies — created when a school "imports" a
            # master. Independent from that point on: editing a copy never
            # touches the master, and re-importing never touches an
            # existing copy. ---
            cur.execute("""
                CREATE TABLE IF NOT EXISTS scheme_copies (
                    id SERIAL PRIMARY KEY,
                    school_id INTEGER REFERENCES schools(id) ON DELETE CASCADE,
                    master_id INTEGER REFERENCES scheme_masters(id) ON DELETE SET NULL,
                    subject_name VARCHAR(150) NOT NULL,
                    grade_name VARCHAR(100) NOT NULL,
                    education_level VARCHAR(100) NOT NULL,
                    stream VARCHAR(100) NOT NULL DEFAULT 'ALL',
                    term VARCHAR(20) NOT NULL,
                    year INTEGER NOT NULL,
                    teacher_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
                    teacher_name_override VARCHAR(150),
                    tsc_number_override VARCHAR(50),
                    imported_by_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
                    imported_at TIMESTAMP DEFAULT NOW()
                );
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS scheme_copy_rows (
                    id SERIAL PRIMARY KEY,
                    copy_id INTEGER REFERENCES scheme_copies(id) ON DELETE CASCADE,
                    sort_order INTEGER NOT NULL DEFAULT 0,
                    week_number TEXT,
                    lesson_number TEXT,
                    strand TEXT,
                    sub_strand TEXT,
                    learning_outcomes TEXT,
                    learning_experiences TEXT,
                    key_inquiry_questions TEXT,
                    learning_resources TEXT,
                    assessment_methods TEXT,
                    reflection TEXT
                );
            """)
            # Same widening as scheme_master_rows above, and for the same
            # reason — a copy is created by literally copying a master
            # row's values, so if the master row's week_number/lesson_number
            # can now be arbitrarily long, the copy table must accept the
            # same length or every auto-propagation to a school would just
            # move this exact crash one step later instead of fixing it.
            cur.execute("ALTER TABLE scheme_copy_rows ALTER COLUMN week_number TYPE TEXT;")
            cur.execute("ALTER TABLE scheme_copy_rows ALTER COLUMN lesson_number TYPE TEXT;")
            # Added for the KICD scheme builder (scheme_builder_routes.py).
            # 'master' = the original PDF-derived copies (default, so every
            # existing row keeps behaving exactly as before); 'builder' =
            # generated from the curriculum library, owned by one teacher.
            cur.execute("ALTER TABLE scheme_copies ADD COLUMN IF NOT EXISTS source VARCHAR(20) NOT NULL DEFAULT 'master';")
            cur.execute("ALTER TABLE scheme_copies ADD COLUMN IF NOT EXISTS weeks_planned INTEGER;")
            cur.execute("ALTER TABLE scheme_copies ADD COLUMN IF NOT EXISTS lessons_per_week INTEGER;")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_scheme_copies_school ON scheme_copies (school_id);")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_scheme_copies_teacher ON scheme_copies (teacher_user_id);")
            conn.commit()

    # Every published master gets auto-copied to every school that doesn't
    # already have one — no admin import required, per explicit product
    # decision. Idempotent (WHERE NOT EXISTS), so running this on every
    # startup is what safely backfills any master a school is missing —
    # including retroactively for schemes published before this existed,
    # and automatically for schools that register after a master already
    # exists. Verified directly against a real Postgres instance before
    # shipping: correctly skips schools that already have a copy (e.g.
    # one manually imported earlier), correctly leaves that existing
    # copy's rows untouched, and correctly creates+populates new copies
    # for everyone else.
    auto_copy_published_masters_to_all_schools()


# Legacy behaviour: every published PDF master used to be pushed to every
# school automatically. Teachers now build schemes from the curriculum
# library instead, so this is OFF by default. Copies schools already have
# are untouched either way. Set SCHEMES_LEGACY_AUTOCOPY=1 to restore it.
LEGACY_MASTER_AUTOCOPY = os.getenv("SCHEMES_LEGACY_AUTOCOPY", "0").strip() == "1"


def can_edit_scheme_copy(viewer, copy):
    """Staff may open/edit/print: legacy master-derived copies (as before —
    those stay visible to every teacher at the school) and builder-made
    schemes that are THEIRS. Another teacher's builder scheme is private.
    Admins are never restricted here."""
    if not viewer:
        return False
    if viewer["role"] != "staff":
        return True
    if (copy.get("source") or "master") != "builder":
        return True
    return copy.get("teacher_user_id") == viewer["id"]


def assert_can_edit_scheme_copy(request, school_id: int, copy_id: int):
    viewer = get_current_session_user(request)
    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT id, teacher_user_id, source FROM scheme_copies WHERE id = %s AND school_id = %s;", (copy_id, school_id))
            row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Scheme not found.")
    if not can_edit_scheme_copy(viewer, row):
        raise HTTPException(status_code=403, detail="This scheme belongs to another teacher.")


def auto_copy_published_masters_to_all_schools():
    if not LEGACY_MASTER_AUTOCOPY:
        return
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                WITH new_copies AS (
                    INSERT INTO scheme_copies (school_id, master_id, subject_name, grade_name, education_level, stream, term, year)
                    SELECT s.id, m.id, m.subject_name, m.grade_name, m.education_level, 'ALL', m.term, m.year
                    FROM schools s
                    CROSS JOIN scheme_masters m
                    WHERE m.parse_review_status = 'published'
                      AND NOT EXISTS (
                          SELECT 1 FROM scheme_copies sc WHERE sc.school_id = s.id AND sc.master_id = m.id
                      )
                    RETURNING id, master_id
                )
                INSERT INTO scheme_copy_rows (copy_id, sort_order, week_number, lesson_number, strand, sub_strand, learning_outcomes, learning_experiences, key_inquiry_questions, learning_resources, assessment_methods, reflection)
                SELECT nc.id, mr.sort_order, mr.week_number, mr.lesson_number, mr.strand, mr.sub_strand, mr.learning_outcomes, mr.learning_experiences, mr.key_inquiry_questions, mr.learning_resources, mr.assessment_methods, mr.reflection
                FROM new_copies nc
                JOIN scheme_master_rows mr ON mr.master_id = nc.master_id;
            """)
            conn.commit()


def roll_forward_scheme_copies(cur, school_id: int, old_year, new_year):
    """When a school's active year changes, creates a fresh scheme_copies
    row (with its own genuinely new copy_id, and its own copied-over
    lesson rows) for every scheme_copy the school had in the old year —
    so a scheme that's already in use just carries forward automatically
    rather than the school needing to manually re-import the exact same
    content every single year. The old year's copy is left completely
    untouched as a historical record of what was actually taught that
    year, including any edits a teacher had made to it.

    Deliberately gives the new year's copy a NEW copy_id rather than
    just changing the old row's year in place — confirmed directly:
    the print paywall (mpesa_routes.has_scheme_print_unlock) is keyed on
    copy_id, and a teacher who already paid to print the old year's
    version should NOT get the new year for free just because it rolled
    forward automatically; a new year is meant to require unlocking
    again the same as any other scheme.

    Safe to call more than once for the same old_year -> new_year
    transition (confirmed against real data): the NOT EXISTS check means
    a scheme that's already been rolled forward is simply skipped rather
    than duplicated, so this can be triggered from more than one place
    (a settings save, or the dedicated year-end promotion flow) without
    coordinating which one "owns" the rollover.

    Returns silently (does nothing) if old_year and new_year are the
    same, or either is missing — callers don't need their own guard for
    "did the year actually change" before calling this."""
    if not old_year or not new_year or old_year == new_year:
        return
    # Each old copy is paired with its own freshly reserved id up front, so
    # its lesson rows are carried over by that exact pairing. (The previous
    # version matched old and new copies on subject/grade/term, which would
    # double the lesson rows once two copies share those values — possible
    # now that teachers create their own schemes.)
    cur.execute("""
        WITH pairs AS (
            SELECT old_copy.id AS old_id,
                   nextval(pg_get_serial_sequence('scheme_copies', 'id')) AS new_id,
                   old_copy.school_id, old_copy.master_id, old_copy.subject_name, old_copy.grade_name, old_copy.education_level,
                   old_copy.stream, old_copy.term, old_copy.teacher_user_id, old_copy.teacher_name_override,
                   old_copy.tsc_number_override, old_copy.imported_by_user_id, old_copy.source,
                   old_copy.weeks_planned, old_copy.lessons_per_week
            FROM scheme_copies old_copy
            WHERE old_copy.school_id = %(school_id)s AND old_copy.year = %(old_year)s
              AND NOT EXISTS (
                  SELECT 1 FROM scheme_copies existing
                  WHERE existing.school_id = old_copy.school_id AND existing.year = %(new_year)s
                    AND existing.subject_name = old_copy.subject_name AND existing.grade_name = old_copy.grade_name
                    AND existing.education_level = old_copy.education_level AND existing.stream = old_copy.stream AND existing.term = old_copy.term
                    AND existing.source = old_copy.source
                    AND existing.teacher_user_id IS NOT DISTINCT FROM old_copy.teacher_user_id
              )
        ),
        inserted AS (
            INSERT INTO scheme_copies (id, school_id, master_id, subject_name, grade_name, education_level, stream, term, year,
                                       teacher_user_id, teacher_name_override, tsc_number_override, imported_by_user_id, source, weeks_planned, lessons_per_week)
            SELECT new_id, school_id, master_id, subject_name, grade_name, education_level, stream, term, %(new_year)s,
                   teacher_user_id, teacher_name_override, tsc_number_override, imported_by_user_id, source, weeks_planned, lessons_per_week
            FROM pairs
            RETURNING id
        )
        INSERT INTO scheme_copy_rows (copy_id, sort_order, week_number, lesson_number, strand, sub_strand, learning_outcomes, learning_experiences, key_inquiry_questions, learning_resources, assessment_methods, reflection)
        SELECT p.new_id, r.sort_order, r.week_number, r.lesson_number, r.strand, r.sub_strand, r.learning_outcomes, r.learning_experiences, r.key_inquiry_questions, r.learning_resources, r.assessment_methods, r.reflection
        FROM pairs p
        JOIN scheme_copy_rows r ON r.copy_id = p.old_id;
    """, {"school_id": school_id, "old_year": old_year, "new_year": new_year})


SCHEME_ROW_FIELDS = [
    "week_number", "lesson_number", "strand", "sub_strand",
    "learning_outcomes", "learning_experiences", "key_inquiry_questions",
    "learning_resources", "assessment_methods", "reflection",
]

SCHEME_ROW_LABELS = {
    "week_number": "Week", "lesson_number": "Lesson No.",
    "strand": "Strand", "sub_strand": "Sub-Strand",
    "learning_outcomes": "Learning Outcomes", "learning_experiences": "Learning Experiences",
    "key_inquiry_questions": "Key Inquiry Question(s)", "learning_resources": "Learning Resources",
    "assessment_methods": "Assessment Methods", "reflection": "Reflection",
}


# ============================================================
# PDF Parsing — best-effort extraction of a scheme's table into structured
# rows. PDF table extraction is inherently unreliable (text position and
# column boundaries vary a lot between documents), so this is deliberately
# NOT trusted blindly anywhere downstream — every parsed row goes through
# a human review/edit step before being saved as a master. Untested
# against a real sample PDF as of writing; expect to tune the column-
# matching logic once tried against an actual upload.
# ============================================================

# Maps flexible header text (lowercased, punctuation-stripped) found in the
# PDF to our internal field names — handles the common variations schemes
# actually use (e.g. "S/NO" vs "WK", "SUB STRAND" vs "SUB-STRAND").
HEADER_MATCH_PATTERNS = {
    "week_number": ["wk", "week", "wks"],
    "lesson_number": ["lsn", "lssn", "kipindi"],
    "strand": ["strand", "madakuu", "theme"],
    "sub_strand": ["substrand", "madandogo"],
    "learning_outcomes": ["learningoutcomes", "specificlearningoutcomes", "objectives", "shabaha", "lessonlearningoutcomes"],
    "learning_experiences": ["learningexperiences", "coreactivities", "shughuli", "shughulizaufunzaji"],
    "key_inquiry_questions": ["keyinquiryquestion", "keyinquiryquestions", "kiq", "maswalidadisi"],
    "learning_resources": ["learningresources", "resources", "nyenzo"],
    "assessment_methods": ["assessmentmethods", "assessment", "tathmini"],
    "reflection": ["reflection", "remarks", "maoni"],
}


def _normalize_header(text):
    return re.sub(r"[^a-z]", "", (text or "").lower())


# Patterns normalized once here, the same way header text gets normalized
# at match time — this is what makes the exact bug found against a real
# Kiswahili scheme structurally impossible to reintroduce: a pattern like
# "mada kuu" written with a space would otherwise never match normalized
# header text (which never contains spaces) via exact OR substring
# matching, silently leaving that column unmapped.
NORMALIZED_HEADER_MATCH_PATTERNS = {
    field: [_normalize_header(p) for p in patterns]
    for field, patterns in HEADER_MATCH_PATTERNS.items()
}


_LETTER_SPACING_PATTERN = re.compile(r"\b(?:[A-Za-z](?:\s(?=[A-Za-z]\b))){2,}[A-Za-z]\b")


def _fix_letter_spacing(text):
    """Some PDF exports render one specific wrapped line within a cell
    with each character individually positioned (a justification
    artifact) rather than as one continuous text run — pdfplumber then
    extracts it as separate single-letter 'words' no matter which
    extraction method is used (confirmed against a real scheme PDF: this
    persisted through extract_words, cropped extract_text, and table cell
    extraction alike). Real English essentially never has a genuine run
    of 3+ standalone single letters, so detecting that pattern and
    rejoining it is a safe, reliable repair — and it never touches a
    real short word like "a" or "I" appearing on its own."""
    if not text:
        return text
    return _LETTER_SPACING_PATTERN.sub(lambda m: m.group(0).replace(" ", ""), text)


_EXCESSIVE_WHITESPACE_PATTERN = re.compile(r'\s+')
# Two safe cases only, each confirmed against real edge cases before
# shipping: (1) 2+ letters before the punctuation mark — the end of an
# actual word, never a single-letter abbreviation component like the "e"
# in "e.g." or an initial like "J."; (2) one or more digits before a
# period — a numbered list marker like "1." or "12.", always safe since
# list numbers are never part of an abbreviation. A narrower pattern
# (either case alone) either left numbered-list items unfixed or broke
# "e.g." itself by inserting a space mid-abbreviation — both confirmed
# with real test cases, not just reasoned about.
_MISSING_SPACE_AFTER_PUNCTUATION_PATTERN = re.compile(r'(?<=[a-zA-Z]{2}[.,;:])(?=[A-Za-z])|(?<=\d\.)(?=[A-Za-z])')


def _clean_scheme_cell_text(text):
    """Cleans up common everyday PDF-extraction messiness within a
    single scheme cell's text — a different, more general problem than
    _fix_letter_spacing above (which handles one specific, narrow
    artifact: individually-spaced letters). This handles two things
    instead:
    1. Collapses embedded line-wraps and repeated whitespace into single
       spaces — a cell that wrapped across several lines in the original
       PDF otherwise displays with literal line breaks and irregular
       gaps baked in, rather than reading as one flowing sentence.
    2. Inserts a missing space after sentence punctuation immediately
       followed by a letter, e.g. "1.Learners identify..." becomes
       "1. Learners identify..." — a very common PDF-extraction artifact
       from justified or tightly-kerned text.
    Deliberately does NOT touch a period followed by a digit (so a
    genuine decimal like "3.5" is never touched), and deliberately does
    NOT touch a single letter before a period (so abbreviations like
    "e.g." and initials like "J.K." are never broken apart)."""
    if not text:
        return text
    text = _EXCESSIVE_WHITESPACE_PATTERN.sub(' ', text.strip())
    text = _MISSING_SPACE_AFTER_PUNCTUATION_PATTERN.sub(' ', text)
    return text.strip()



# A genuine header cell is always a short label ("Learning Outcomes",
# 17 chars) — never a full sentence. Real CBC lesson content routinely
# USES these same words in ordinary prose ("formative assessment",
# "available resources", "learners reflect on the sub-strand") — and the
# substring-matching fallback below, needed to catch real header
# variations, means a genuine data row can rack up 4+ "matches" purely
# from mentioning these words in passing. Confirmed against a completely
# ordinary, realistic data row: it hit 6/10 field matches before this
# cap existed, comfortably clearing the 4-match confidence threshold and
# getting itself mistaken for a brand new header — silently corrupting
# the column mapping for every row after it on that page and beyond.
# That's the actual, confirmed mechanism behind rows coming out blank.
MAX_HEADER_CELL_LENGTH = 40


def _match_column_to_field(header_text):
    if header_text and len(header_text.strip()) > MAX_HEADER_CELL_LENGTH:
        return None  # too long to plausibly be a header label — this is what a data cell looks like
    normalized = _normalize_header(header_text)
    if not normalized:
        return None
    # Exact match first, across every field, before any substring
    # matching — otherwise a short pattern like "strand" would wrongly
    # match "SUB-STRAND" (normalized "substrand") just because it's a
    # substring, silently colliding two genuinely different columns onto
    # the same field.
    for field, patterns in NORMALIZED_HEADER_MATCH_PATTERNS.items():
        if normalized in patterns:
            return field
    # Fall back to substring matching, but only for patterns that are at
    # least 5 characters — short patterns are exactly what causes false
    # substring collisions like the one above.
    for field, patterns in NORMALIZED_HEADER_MATCH_PATTERNS.items():
        for pattern in patterns:
            if len(pattern) >= 5 and (pattern in normalized or normalized in pattern):
                return field
    return None


def parse_scheme_pdf(filepath: str):
    """Attempts to extract scheme rows from a PDF using pdfplumber's table
    detection. Returns (rows, warnings) — rows is a best-effort list of
    dicts with SCHEME_ROW_FIELDS keys (missing/unmatched fields are empty
    strings, never crashes on a row that doesn't fully match); warnings is
    a list of human-readable strings surfaced to the admin during review,
    since this parse should never be silently trusted."""
    import pdfplumber

    MAX_PAGES = 40  # a real scheme of work is realistically well under this; this is a safety cap, not an expected limit

    rows = []
    warnings = []

    try:
        with pdfplumber.open(filepath) as pdf:
            if not pdf.pages:
                return [], ["The PDF has no pages."]

            if len(pdf.pages) > MAX_PAGES:
                warnings.append(
                    f"This PDF has {len(pdf.pages)} pages — only the first {MAX_PAGES} were scanned "
                    f"to keep processing time reasonable. Add any remaining lessons manually below."
                )

            # A row must confidently match at least this many of our known
            # fields to be treated as a genuine header row — otherwise a
            # small, unrelated table elsewhere (e.g. a title block that
            # pdfplumber mistakes for a tiny table) gets treated as the
            # column structure for every row that follows, silently
            # wiping out all the real content. This was a real, confirmed
            # bug against an actual scheme PDF.
            MIN_CONFIDENT_HEADER_MATCHES = 4

            # Once a column mapping is already working, overwriting it is
            # the single riskiest moment in this whole function — a wrong
            # re-detection here doesn't just fail to find a header, it
            # actively corrupts every row that follows. So re-detection
            # requires a distinctly higher bar than the first detection
            # did — a second, independent layer of defense on top of the
            # length cap above, not a replacement for it.
            MIN_CONFIDENT_REDETECT_MATCHES = 7

            # Deliberately checks EVERY row for header-likeness, not just
            # each table's first row — this is what correctly handles a
            # real multi-page scheme: the true header might not be on
            # page 1 at all (a title/cover block there can get detected as
            # its own small "table" first), and later pages' tables don't
            # necessarily repeat the header, so their first row is real
            # data that must not be mistaken for one. Rows encountered
            # before the real header is ever found (like a title page) are
            # correctly skipped rather than guessed at.
            column_field_map = None
            for page_num, page in enumerate(pdf.pages[:MAX_PAGES], start=1):
                tables = page.extract_tables()
                if not tables:
                    continue
                for table in tables:
                    if not table:
                        continue
                    for row in table:
                        candidate_map = [_match_column_to_field(cell) for cell in row]
                        matched_count = sum(1 for f in candidate_map if f)

                        required_matches = MIN_CONFIDENT_HEADER_MATCHES if column_field_map is None else MIN_CONFIDENT_REDETECT_MATCHES
                        if matched_count >= required_matches:
                            # A genuine header row — establishes (or
                            # re-confirms, on a later page) the column
                            # structure. Never treated as data itself.
                            column_field_map = candidate_map
                            continue

                        if column_field_map is None:
                            # Haven't found the real header yet — this is
                            # pre-header content (e.g. a title page) and
                            # can't be meaningfully mapped to fields.
                            continue

                        if not any((cell or "").strip() for cell in row):
                            continue  # skip fully blank rows

                        row_dict = {field: "" for field in SCHEME_ROW_FIELDS}
                        for col_idx, cell_value in enumerate(row):
                            if col_idx >= len(column_field_map):
                                break
                            field = column_field_map[col_idx]
                            if field:
                                row_dict[field] = _clean_scheme_cell_text(_fix_letter_spacing((cell_value or "").strip()))
                        # A row whose only content is a stray "Page N"
                        # watermark (picked up as if it were real cell
                        # content) isn't a real lesson — safe to drop
                        # automatically rather than leaving it for manual
                        # cleanup, since this pattern is unambiguous.
                        non_empty_values = [v for v in row_dict.values() if v]
                        if len(non_empty_values) == 1 and re.fullmatch(r"Page \d+", non_empty_values[0].strip()):
                            continue

                        rows.append(row_dict)

            if not rows:
                warnings.append(
                    "Could not detect any table structure in this PDF — it may be a scanned "
                    "image rather than a real text/table layer, or use a layout this parser "
                    "doesn't recognize. You'll need to enter the rows manually below."
                )
    except Exception as e:
        logger.warning(f"Scheme PDF parse failed for {filepath}: {e}")
        return [], [f"The PDF could not be read at all ({e}). You'll need to enter the rows manually below."]

    return rows, warnings


# ============================================================
# Super Admin — upload a master scheme, review/correct the parsed rows,
# then publish it so schools can see and import it.
# ============================================================

@router.get("/superadmin/schemes/upload", response_class=HTMLResponse)
def schemes_upload_form(request: Request):
    auth_error = require_superadmin_session(request)
    if auth_error:
        return auth_error

    level_options = "".join(f"<option value='{esc(lvl)}'>{esc(lvl)}</option>" for lvl in EDUCATION_LEVELS)

    return f"""
    <!DOCTYPE html>
    <html>
    <head><meta name="viewport" content="width=device-width, initial-scale=1.0"><title>Elimu Hub | Upload Scheme of Work</title><script src="https://cdn.jsdelivr.net/npm/@tailwindcss/browser@4"></script></head>
    <body class="bg-slate-100 min-h-screen p-4 sm:p-8">
        <div class="max-w-lg mx-auto space-y-4">
            <a href="/superadmin/schemes/list" class="text-slate-500 hover:text-slate-700 text-xs font-bold inline-block">← Back to Master Schemes</a>
            <div class="bg-white p-6 rounded-2xl border shadow-xs">
            <h2 class="text-lg font-black text-slate-800">📘 Upload Master Scheme of Work</h2>
            <p class="text-xs text-slate-400 mb-4">Upload a PDF — the system will try to detect the table and split it into rows automatically. This becomes visible to schools and teachers immediately, so you'll land on the review screen right after to check and fix anything the parser got wrong.</p>
            <form action="/api/v1/superadmin/schemes/upload" method="post" enctype="multipart/form-data" class="space-y-3">
                <div>
                    <label class="text-xs font-bold text-slate-600 block mb-1">Subject / Learning Area</label>
                    <input type="text" name="subject_name" placeholder="e.g. Mathematics" class="w-full border p-2.5 rounded-xl text-sm" required>
                </div>
                <div class="grid grid-cols-2 gap-3">
                    <div>
                        <label class="text-xs font-bold text-slate-600 block mb-1">Education Level</label>
                        <select name="education_level" class="w-full border p-2.5 rounded-xl text-sm bg-white" required>{level_options}</select>
                    </div>
                    <div>
                        <label class="text-xs font-bold text-slate-600 block mb-1">Grade</label>
                        <input type="text" name="grade_name" placeholder="e.g. Grade 8" class="w-full border p-2.5 rounded-xl text-sm" required>
                    </div>
                </div>
                <div class="grid grid-cols-2 gap-3">
                    <div>
                        <label class="text-xs font-bold text-slate-600 block mb-1">Term</label>
                        <select name="term" class="w-full border p-2.5 rounded-xl text-sm bg-white">
                            <option>Term 1</option><option>Term 2</option><option>Term 3</option>
                        </select>
                    </div>
                    <div>
                        <label class="text-xs font-bold text-slate-600 block mb-1">Year</label>
                        <input type="number" name="year" value="2026" class="w-full border p-2.5 rounded-xl text-sm" required>
                    </div>
                </div>
                <div>
                    <label class="text-xs font-bold text-slate-600 block mb-1">Scheme PDF</label>
                    <input type="file" name="pdf_file" accept="application/pdf" class="w-full border p-2.5 rounded-xl text-sm bg-white" required>
                </div>
                <button type="submit" class="w-full bg-indigo-800 hover:bg-indigo-900 text-white font-bold py-3 rounded-xl text-sm transition">Upload &amp; Parse</button>
            </form>
            </div>
        </div>
    </body>
    </html>
    """


@router.post("/api/v1/superadmin/schemes/upload")
async def schemes_upload_process(
    request: Request, subject_name: str = Form(...), education_level: str = Form(...),
    grade_name: str = Form(...), term: str = Form(...), year: int = Form(...),
    pdf_file: UploadFile = File(...),
):
    auth_error = require_superadmin_session(request)
    if auth_error:
        return auth_error

    if not pdf_file.filename.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Please upload a PDF file.")

    contents = await pdf_file.read()
    if len(contents) > 20 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="PDF is too large (max 20MB).")

    tmp_path = f"/tmp/scheme_upload_{os.urandom(8).hex()}.pdf"
    with open(tmp_path, "wb") as f:
        f.write(contents)

    try:
        # Run in a background thread, not directly on the event loop —
        # PDF table detection is genuinely CPU-intensive and can take a
        # while on a complex document. Calling it directly here would
        # freeze the entire worker (including its ability to respond to
        # gunicorn's own health checks) for the whole duration, which is
        # exactly what caused a WORKER TIMEOUT / SIGABRT in production.
        parsed_rows, parse_warnings = await run_in_threadpool(parse_scheme_pdf, tmp_path)
    finally:
        try:
            os.remove(tmp_path)
        except OSError:
            pass

    with get_db_connection() as conn:
        with conn.cursor() as cur:
            recorded_by = request.cookies.get("session_user_id")
            # Published immediately on upload — no separate approval step
            # blocking visibility. The review/edit page (redirected to
            # right below) is still there to check and fix content, but
            # it's a convenience, not a gate.
            cur.execute("""
                INSERT INTO scheme_masters (subject_name, grade_name, education_level, term, year, title, source_pdf_filename, source_pdf_data, parse_review_status, created_by_user_id, published_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'published', %s, NOW()) RETURNING id;
            """, (subject_name.strip(), grade_name.strip(), education_level, term, year, f"{subject_name.strip()} — {grade_name.strip()}", pdf_file.filename, contents, recorded_by))
            master_id = cur.fetchone()[0]

            for i, row in enumerate(parsed_rows):
                cur.execute("""
                    INSERT INTO scheme_master_rows (master_id, sort_order, week_number, lesson_number, strand, sub_strand, learning_outcomes, learning_experiences, key_inquiry_questions, learning_resources, assessment_methods, reflection)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s);
                """, (
                    master_id, i, row["week_number"], row["lesson_number"], row["strand"], row["sub_strand"],
                    row["learning_outcomes"], row["learning_experiences"], row["key_inquiry_questions"],
                    row["learning_resources"], row["assessment_methods"], row["reflection"],
                ))
            conn.commit()

    # Immediately propagate to every school — no admin import required.
    # The bootstrap-time call handles retroactive backfill and new
    # schools registering later; this call is what makes a freshly
    # uploaded scheme visible school-wide right away, not just on the
    # next restart.
    auto_copy_published_masters_to_all_schools()

    warning_param = urllib.parse.quote("|".join(parse_warnings)) if parse_warnings else ""
    return RedirectResponse(url=f"/superadmin/schemes/review/{master_id}?warnings={warning_param}", status_code=303)


@router.get("/superadmin/schemes/pdf/{master_id}")
def schemes_view_source_pdf(master_id: int, request: Request):
    """Serves the original uploaded PDF's raw bytes, for embedding
    directly on the review page — so whoever is fixing up whatever the
    parser missed can see the real source right there, rather than
    needing to dig up their own copy of the file separately."""
    auth_error = require_superadmin_session(request)
    if auth_error:
        return auth_error

    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT source_pdf_data, source_pdf_filename FROM scheme_masters WHERE id = %s;", (master_id,))
            row = cur.fetchone()
            if not row or not row[0]:
                raise HTTPException(status_code=404, detail="No source PDF stored for this scheme — it may have been uploaded before this feature was added.")

    pdf_bytes, filename = row
    return Response(
        content=bytes(pdf_bytes),
        media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="{filename or "scheme.pdf"}"'},
    )


@router.get("/superadmin/schemes/review/{master_id}", response_class=HTMLResponse)
def schemes_review_form(master_id: int, request: Request, warnings: str = ""):
    auth_error = require_superadmin_session(request)
    if auth_error:
        return auth_error

    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("""
                SELECT id, subject_name, grade_name, education_level, term, year, title,
                       source_pdf_filename, parse_review_status, created_by_user_id, created_at, published_at,
                       (source_pdf_data IS NOT NULL) AS has_source_pdf
                FROM scheme_masters WHERE id = %s;
            """, (master_id,))
            master = cur.fetchone()
            if not master:
                raise HTTPException(status_code=404, detail="Scheme not found.")

            cur.execute("SELECT * FROM scheme_master_rows WHERE master_id = %s ORDER BY sort_order ASC;", (master_id,))
            rows = cur.fetchall()

    warning_list = [w for w in warnings.split("|") if w] if warnings else []
    warnings_html = "".join(f"<li>{esc(w)}</li>" for w in warning_list)

    def _row_block(row_id, row_data, idx):
        field_inputs = ""
        for field in SCHEME_ROW_FIELDS:
            value = esc(row_data.get(field, "") or "")
            label = SCHEME_ROW_LABELS[field]
            is_short = field in ("week_number", "lesson_number")
            field_inputs += f"""
            <div class="{'col-span-1' if is_short else 'col-span-3'}">
                <label class="text-[11px] font-bold text-slate-500 uppercase block mb-1">{esc(label)}</label>
                {"<input type='text' name='" + field + "_" + str(idx) + "' value='" + value + "' class='w-full border p-2 rounded-lg text-sm'>" if is_short else "<textarea name='" + field + "_" + str(idx) + "' rows='3' class='w-full border p-2 rounded-lg text-sm'>" + value + "</textarea>"}
            </div>
            """
        return f"""
        <div class="bg-white border rounded-2xl p-4 grid grid-cols-6 gap-2 relative">
            <button type="button" onclick="this.closest('.bg-white').remove()" class="absolute top-2 right-2 text-rose-400 hover:text-rose-600 text-xs font-bold">✕ Remove</button>
            <input type="hidden" name="row_ids" value="{idx}">
            {field_inputs}
        </div>
        """

    rows_html = "".join(_row_block(r['id'], r, i) for i, r in enumerate(rows))

    if master['has_source_pdf']:
        pdf_panel = f"""
        <iframe src="/superadmin/schemes/pdf/{master_id}" style="width:100%; height:100%; border:none; border-radius:12px;" title="Original uploaded scheme PDF"></iframe>
        """
    else:
        pdf_panel = """
        <div style="width:100%; height:100%; display:flex; align-items:center; justify-content:center; text-align:center; padding:24px;">
            <p style="color:#94a3b8; font-size:13px;">No source PDF stored for this scheme — it was uploaded before this feature was added. Re-upload it to keep the original alongside future edits.</p>
        </div>
        """

    return f"""
    <!DOCTYPE html>
    <html>
    <head><meta name="viewport" content="width=device-width, initial-scale=1.0"><title>Elimu Hub | Review Scheme</title><script src="https://cdn.jsdelivr.net/npm/@tailwindcss/browser@4"></script></head>
    <body class="bg-slate-100 min-h-screen p-4 sm:p-8">
        <div class="max-w-[1600px] mx-auto space-y-4">
            <a href="/superadmin/schemes/list" class="text-slate-500 hover:text-slate-700 text-xs font-bold inline-block">← Back to Master Schemes</a>
            <div class="bg-white p-6 rounded-2xl border shadow-xs">
                <div class="flex items-center justify-between flex-wrap gap-2">
                    <h2 class="text-lg font-black text-slate-800">📘 Review — {esc(master['subject_name'])} — {esc(master['grade_name'])} ({esc(master['term'])} {master['year']})</h2>
                    <form action="/api/v1/superadmin/schemes/clean-text/{master_id}" method="post" onsubmit="return confirm('Re-run text cleanup on every row of this scheme? This tidies up spacing and punctuation artifacts left over from the original PDF extraction — it does not change the actual wording, and any manual edits you\\'ve already made here are preserved and cleaned the same way.');">
                        <button type="submit" class="bg-indigo-700 hover:bg-indigo-800 text-white px-3.5 py-2 rounded-xl text-xs font-bold transition">✨ Re-clean Text</button>
                    </form>
                </div>
                <p class="text-xs text-slate-400 mt-1">{len(rows)} row(s) detected. This scheme is already live and visible to schools. Parsing is best-effort, not guaranteed accurate — the original PDF is shown alongside so you can quickly fill in anything it missed.</p>
                {f"<div class='bg-amber-50 border border-amber-200 text-amber-800 text-xs px-4 py-3 rounded-xl mt-3'><b>⚠️ Parser flagged these concerns:</b><ul class='list-disc list-inside mt-1'>{warnings_html}</ul></div>" if warning_list else ""}
            </div>

            <div class="grid grid-cols-1 lg:grid-cols-2 gap-4 items-start">
                <div class="bg-white rounded-2xl border shadow-xs overflow-hidden lg:sticky lg:top-4" style="height: calc(100vh - 220px); min-height: 500px;">
                    {pdf_panel}
                </div>

                <form action="/api/v1/superadmin/schemes/publish/{master_id}" method="post" class="space-y-3">
                    {rows_html or "<p class='text-slate-400 text-sm italic bg-white p-6 rounded-2xl border text-center'>No rows were detected — add them manually using the button below, referencing the PDF alongside, or re-upload a clearer PDF.</p>"}
                    <button type="button" onclick="addBlankRow()" class="w-full bg-white hover:bg-slate-50 border border-dashed border-slate-300 text-slate-500 font-bold py-3 rounded-2xl text-sm transition">+ Add a Row Manually</button>
                    <div class="flex gap-3 sticky bottom-4">
                        <button type="submit" class="flex-1 bg-emerald-700 hover:bg-emerald-800 text-white font-bold py-3.5 rounded-xl text-sm transition shadow-lg">💾 Save Changes</button>
                    </div>
                </form>
            </div>
        </div>

        <script>
        let nextIdx = {len(rows)};
        function addBlankRow() {{
            const fields = {SCHEME_ROW_FIELDS!r};
            const shortFields = ['week_number', 'lesson_number'];
            const labels = {SCHEME_ROW_LABELS!r};
            const container = document.createElement('div');
            container.className = 'bg-white border rounded-2xl p-4 grid grid-cols-6 gap-2 relative';
            let inner = `<button type="button" onclick="this.closest('.bg-white').remove()" class="absolute top-2 right-2 text-rose-400 hover:text-rose-600 text-xs font-bold">✕ Remove</button><input type="hidden" name="row_ids" value="${{nextIdx}}">`;
            fields.forEach(f => {{
                const isShort = shortFields.includes(f);
                inner += `<div class="${{isShort ? 'col-span-1' : 'col-span-3'}}"><label class="text-[11px] font-bold text-slate-500 uppercase block mb-1">${{labels[f]}}</label>${{isShort ? `<input type='text' name='${{f}}_${{nextIdx}}' class='w-full border p-2 rounded-lg text-sm'>` : `<textarea name='${{f}}_${{nextIdx}}' rows='3' class='w-full border p-2 rounded-lg text-sm'></textarea>`}}</div>`;
            }});
            container.innerHTML = inner;
            document.querySelector('form').insertBefore(container, document.querySelector('form').lastElementChild.previousElementSibling);
            nextIdx++;
        }}
        </script>
    </body>
    </html>
    """


@router.post("/api/v1/superadmin/schemes/clean-text/{master_id}")
def schemes_clean_text(master_id: int, request: Request):
    """Re-runs _clean_scheme_cell_text (and _fix_letter_spacing) against
    every row of an already-uploaded master scheme — for schemes
    uploaded before this cleanup step existed, or as a manual re-run if
    a super admin notices lingering messiness. Only touches the master;
    schools that already imported a copy keep their own version
    unchanged (they can re-import if they want the cleaned text too —
    see the existing "already imported, re-import to get updates"
    pattern on the available-schemes page)."""
    auth_error = require_superadmin_session(request)
    if auth_error:
        return auth_error

    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT id FROM scheme_masters WHERE id = %s;", (master_id,))
            if not cur.fetchone():
                raise HTTPException(status_code=404, detail="Scheme not found.")

            select_cols = ", ".join(SCHEME_ROW_FIELDS)
            cur.execute(f"SELECT id, {select_cols} FROM scheme_master_rows WHERE master_id = %s;", (master_id,))
            rows = cur.fetchall()
            for row in rows:
                cleaned = {f: _clean_scheme_cell_text(_fix_letter_spacing(row.get(f) or "")) for f in SCHEME_ROW_FIELDS}
                set_clause = ", ".join(f"{f} = %s" for f in SCHEME_ROW_FIELDS)
                cur.execute(f"UPDATE scheme_master_rows SET {set_clause} WHERE id = %s;", (*[cleaned[f] for f in SCHEME_ROW_FIELDS], row['id']))
            conn.commit()

    return RedirectResponse(url=f"/superadmin/schemes/review/{master_id}", status_code=303)


@router.post("/api/v1/superadmin/schemes/publish/{master_id}")
async def schemes_publish(master_id: int, request: Request):
    """Saves the (reviewed and corrected) rows as the current master
    content, replacing whatever was there before. The scheme was already
    published at upload time — this just updates its content, it doesn't
    gate visibility. Harmless to re-run repeatedly; published_at simply
    reflects the most recent edit."""
    auth_error = require_superadmin_session(request)
    if auth_error:
        return auth_error

    form = await request.form()
    row_ids = form.getlist("row_ids")

    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM scheme_masters WHERE id = %s;", (master_id,))
            if not cur.fetchone():
                raise HTTPException(status_code=404, detail="Scheme not found.")

            # Replace every row wholesale with the reviewed version — the
            # form is the complete, corrected set the admin just approved.
            cur.execute("DELETE FROM scheme_master_rows WHERE master_id = %s;", (master_id,))
            for sort_order, idx in enumerate(row_ids):
                cur.execute("""
                    INSERT INTO scheme_master_rows (master_id, sort_order, week_number, lesson_number, strand, sub_strand, learning_outcomes, learning_experiences, key_inquiry_questions, learning_resources, assessment_methods, reflection)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s);
                """, (
                    master_id, sort_order,
                    (form.get(f"week_number_{idx}") or "").strip(),
                    (form.get(f"lesson_number_{idx}") or "").strip(),
                    (form.get(f"strand_{idx}") or "").strip(),
                    (form.get(f"sub_strand_{idx}") or "").strip(),
                    (form.get(f"learning_outcomes_{idx}") or "").strip(),
                    (form.get(f"learning_experiences_{idx}") or "").strip(),
                    (form.get(f"key_inquiry_questions_{idx}") or "").strip(),
                    (form.get(f"learning_resources_{idx}") or "").strip(),
                    (form.get(f"assessment_methods_{idx}") or "").strip(),
                    (form.get(f"reflection_{idx}") or "").strip(),
                ))

            cur.execute("UPDATE scheme_masters SET parse_review_status = 'published', published_at = NOW() WHERE id = %s;", (master_id,))
            conn.commit()

    # Safety net — cheap no-op if every school already has a copy, but
    # catches any school that was somehow missed (e.g. a very recent
    # registration racing the original upload's own auto-copy call).
    auto_copy_published_masters_to_all_schools()

    return RedirectResponse(url="/superadmin/schemes/list", status_code=303)


@router.post("/api/v1/superadmin/schemes/delete/{master_id}")
def schemes_delete_master(master_id: int, request: Request):
    """Deletes a master template and every school's auto-propagated copy
    of it (scheme_copy_rows cascade off scheme_copies via their own FK).

    Previously this only deleted the master itself and left every
    school's copy in place (scheme_copies.master_id was ON DELETE SET
    NULL) — that made sense back when copies were something a school
    admin deliberately imported and might have customized. Now that
    every published master is auto-copied to every school with no
    admin action involved, an orphaned auto-copy has no owner who
    "imported" it on purpose, so leaving it behind after the master is
    removed is exactly the bug: super admin sees it gone, every school
    still sees it. Deleting a master now removes it everywhere.

    Note: this also removes any edits a teacher made to their copy. The
    confirmation dialog on the list page says so explicitly before this
    runs, since that's now real, irreversible data loss for a teacher
    who customized their scheme."""
    auth_error = require_superadmin_session(request)
    if auth_error:
        return auth_error

    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM scheme_masters WHERE id = %s;", (master_id,))
            if not cur.fetchone():
                raise HTTPException(status_code=404, detail="Scheme not found.")
            cur.execute("DELETE FROM scheme_copies WHERE master_id = %s;", (master_id,))
            cur.execute("DELETE FROM scheme_masters WHERE id = %s;", (master_id,))
            conn.commit()

    return RedirectResponse(url="/superadmin/schemes/list", status_code=303)


@router.get("/superadmin/schemes/list", response_class=HTMLResponse)
def schemes_master_list(request: Request):
    auth_error = require_superadmin_session(request)
    if auth_error:
        return auth_error

    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("""
                SELECT m.*, COUNT(r.id) AS row_count,
                       (SELECT COUNT(*) FROM scheme_copies c WHERE c.master_id = m.id) AS import_count
                FROM scheme_masters m
                LEFT JOIN scheme_master_rows r ON r.master_id = m.id
                GROUP BY m.id ORDER BY m.created_at DESC;
            """)
            masters = cur.fetchall()

    rows_html = ""
    for m in masters:
        if m['import_count'] > 0:
            confirm_msg = (
                f"Remove this master template ({m['subject_name']} — {m['grade_name']})? "
                f"This will also delete it from all {m['import_count']} school(s) it's currently in "
                f"\\u2014 including any edits a teacher has made to their copy. This cannot be undone."
            )
        else:
            confirm_msg = (
                f"Remove this master template ({m['subject_name']} — {m['grade_name']})? "
                f"No school has this scheme yet, so nothing else is affected. This cannot be undone."
            )
        # Single quotes inside the message are escaped for the JS string
        # literal; esc() then handles the surrounding HTML attribute.
        confirm_msg_js_safe = confirm_msg.replace("'", "\\'")
        rows_html += f"""
        <div class="bg-white rounded-2xl border shadow-xs p-4 flex items-center justify-between flex-wrap gap-2">
            <div>
                <h3 class="text-sm font-bold text-slate-800">{esc(m['subject_name'])} — {esc(m['grade_name'])} <span class="text-slate-400 font-normal">({esc(m['education_level'])})</span></h3>
                <p class="text-xs text-slate-400">{esc(m['term'])} {m['year']} — {m['row_count']} row(s) — imported by {m['import_count']} school(s)</p>
            </div>
            <div class="flex gap-2 items-center">
                <span class="text-[10px] font-bold px-2 py-1 rounded-full {'bg-emerald-50 text-emerald-700 border border-emerald-200' if m['parse_review_status'] == 'published' else 'bg-amber-50 text-amber-700 border border-amber-200'}">{esc(m['parse_review_status'])}</span>
                <a href="/superadmin/schemes/review/{m['id']}" class="text-indigo-700 hover:underline text-xs font-bold">Edit →</a>
                <form action="/api/v1/superadmin/schemes/delete/{m['id']}" method="post" onsubmit="return confirm('{esc(confirm_msg_js_safe)}');">
                    <button type="submit" class="text-rose-500 hover:text-rose-700 text-xs font-bold">Remove</button>
                </form>
            </div>
        </div>
        """

    return f"""
    <!DOCTYPE html>
    <html>
    <head><meta name="viewport" content="width=device-width, initial-scale=1.0"><title>Elimu Hub | Master Schemes</title><script src="https://cdn.jsdelivr.net/npm/@tailwindcss/browser@4"></script></head>
    <body class="bg-[#F7F9F8] min-h-screen">
        <header class="bg-white border-b px-6 sm:px-8 py-4 flex justify-between items-center">
            <div>
                <a href="/superadmin/dashboard" class="text-slate-400 hover:text-slate-600 text-xs font-bold block mb-1">← Back to Super Admin Portal</a>
                <h1 class="text-base font-bold text-slate-900">📘 Master Schemes of Work</h1>
            </div>
            <div class="flex items-center gap-2">
                <a href="/superadmin/curriculum" class="text-emerald-700 hover:text-emerald-900 text-xs font-bold">📚 Curriculum Library</a>
                <a href="/superadmin/schemes/danger-zone" class="text-rose-500 hover:text-rose-700 text-xs font-bold">⚠️ Danger Zone</a>
                <a href="/superadmin/schemes/upload" class="bg-indigo-800 hover:bg-indigo-900 text-white px-4 py-2 rounded-xl text-xs font-bold transition">+ Upload New</a>
            </div>
        </header>
        <div class="p-4 sm:p-8 max-w-3xl mx-auto space-y-3">
            {rows_html or "<p class='text-slate-400 text-sm italic text-center py-8'>No schemes uploaded yet.</p>"}
        </div>
    </body>
    </html>
    """


@router.get("/superadmin/schemes/danger-zone", response_class=HTMLResponse)
def schemes_danger_zone(request: Request):
    """Shows exactly what a full wipe would delete before allowing it —
    platform-wide, irreversible, so this is deliberately hard to trigger
    by accident: requires typing a specific confirmation phrase, checked
    both client-side and server-side."""
    auth_error = require_superadmin_session(request)
    if auth_error:
        return auth_error

    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT COUNT(*) AS cnt FROM scheme_masters;")
            master_count = cur.fetchone()['cnt']
            cur.execute("SELECT COUNT(*) AS cnt FROM scheme_master_rows;")
            master_row_count = cur.fetchone()['cnt']
            cur.execute("SELECT COUNT(*) AS cnt FROM scheme_copies;")
            copy_count = cur.fetchone()['cnt']
            cur.execute("SELECT COUNT(*) AS cnt FROM scheme_copy_rows;")
            copy_row_count = cur.fetchone()['cnt']
            cur.execute("SELECT COUNT(DISTINCT school_id) AS cnt FROM scheme_copies;")
            school_count = cur.fetchone()['cnt']

    return f"""
    <!DOCTYPE html>
    <html>
    <head><meta name="viewport" content="width=device-width, initial-scale=1.0"><title>Elimu Hub | Danger Zone</title><script src="https://cdn.jsdelivr.net/npm/@tailwindcss/browser@4"></script></head>
    <body class="bg-rose-50 min-h-screen p-4 sm:p-8">
        <div class="max-w-lg mx-auto space-y-4">
            <a href="/superadmin/schemes/list" class="text-slate-500 hover:text-slate-700 text-xs font-bold inline-block">← Back to Master Schemes</a>

            <div class="bg-white p-6 rounded-2xl border-2 border-rose-300 shadow-xs">
                <h2 class="text-lg font-black text-rose-700">⚠️ Delete All Schemes of Work</h2>
                <p class="text-xs text-slate-500 mt-2">This permanently deletes, platform-wide, across every school:</p>
                <ul class="text-sm mt-3 space-y-1.5 bg-rose-50 rounded-xl p-4 border border-rose-100">
                    <li><b>{master_count}</b> master scheme(s) — <span class="text-slate-400">{master_row_count} lesson row(s) total</span></li>
                    <li><b>{copy_count}</b> school copy/copies across <b>{school_count}</b> school(s) — <span class="text-slate-400">{copy_row_count} lesson row(s) total</span></li>
                </ul>
                <p class="text-xs text-rose-600 font-semibold mt-3">This includes any edits individual teachers have made to their own school's copy. This cannot be undone through the app — only a database backup restore can recover this afterward.</p>

                <form action="/api/v1/superadmin/schemes/delete-all" method="post" class="mt-5" onsubmit="return document.getElementById('confirmPhrase').value === 'DELETE ALL SCHEMES';">
                    <label class="text-xs font-bold text-slate-600 block mb-1">Type <code class="bg-slate-100 px-1.5 py-0.5 rounded">DELETE ALL SCHEMES</code> to confirm</label>
                    <input type="text" id="confirmPhrase" name="confirm_phrase" class="w-full border-2 border-rose-200 p-2.5 rounded-xl text-sm mb-3" autocomplete="off" required>
                    <button type="submit" class="w-full bg-rose-600 hover:bg-rose-700 text-white font-bold py-3 rounded-xl text-sm transition">Permanently Delete Everything</button>
                </form>
            </div>
        </div>
    </body>
    </html>
    """


@router.post("/api/v1/superadmin/schemes/delete-all")
def schemes_delete_all(request: Request, confirm_phrase: str = Form("")):
    """Wipes every scheme master and every school's copy, platform-wide.
    Server-side confirmation-phrase check — the client-side one is a
    convenience, not the actual safeguard, since a form can always be
    submitted directly. Verified the deletion order and cascade behavior
    directly against a real Postgres instance before shipping this:
    deleting scheme_copies first (cascades to scheme_copy_rows), then
    scheme_masters (cascades to scheme_master_rows), leaves zero
    orphaned rows in either case."""
    auth_error = require_superadmin_session(request)
    if auth_error:
        return auth_error

    if confirm_phrase != "DELETE ALL SCHEMES":
        raise HTTPException(status_code=400, detail="Confirmation phrase did not match — nothing was deleted.")

    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM scheme_copies;")
            cur.execute("DELETE FROM scheme_masters;")
            conn.commit()

    return RedirectResponse(url="/superadmin/schemes/list", status_code=303)


# ============================================================
# School Admin — browse published masters matching their school's grades,
# import one (creating an independent copy), and assign it to the
# teacher who actually teaches that subject/grade.
# ============================================================

@router.get("/schemes/available/{school_id}", response_class=HTMLResponse)
def schemes_available_for_school(school_id: int, request: Request):
    auth_error = require_admin_session(request, school_id)
    if auth_error:
        return auth_error

    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT name FROM schools WHERE id = %s;", (school_id,))
            school = cur.fetchone()

            cur.execute("""
                SELECT m.*, COUNT(r.id) AS row_count,
                       EXISTS(SELECT 1 FROM scheme_copies c WHERE c.master_id = m.id AND c.school_id = %s) AS already_imported
                FROM scheme_masters m
                LEFT JOIN scheme_master_rows r ON r.master_id = m.id
                WHERE m.parse_review_status = 'published'
                GROUP BY m.id ORDER BY m.grade_name ASC, m.subject_name ASC;
            """, (school_id,))
            masters = cur.fetchall()

    rows_html = "".join(f"""
        <div class="bg-white rounded-2xl border shadow-xs p-4 flex items-center justify-between flex-wrap gap-2">
            <div>
                <h3 class="text-sm font-bold text-slate-800">{esc(m['subject_name'])} — {esc(m['grade_name'])} <span class="text-slate-400 font-normal">({esc(m['education_level'])})</span></h3>
                <p class="text-xs text-slate-400">{esc(m['term'])} {m['year']} — {m['row_count']} lesson(s) planned</p>
            </div>
            {f'''<span class="text-xs font-bold text-emerald-700 bg-emerald-50 border border-emerald-200 px-3 py-1.5 rounded-xl">✅ Already Imported</span>''' if m['already_imported'] else f'''<a href="/schemes/import/{school_id}/{m['id']}" class="bg-indigo-700 hover:bg-indigo-800 text-white px-4 py-2 rounded-xl text-xs font-bold transition">Import to School →</a>'''}
        </div>
    """ for m in masters)

    return f"""
    <!DOCTYPE html>
    <html>
    <head><meta name="viewport" content="width=device-width, initial-scale=1.0"><title>Elimu Hub | Schemes of Work</title><script src="https://cdn.jsdelivr.net/npm/@tailwindcss/browser@4"></script></head>
    <body class="bg-[#F7F9F8] min-h-screen">
        <header class="bg-white border-b px-6 sm:px-8 py-4 flex flex-col sm:flex-row sm:justify-between sm:items-center gap-2">
            <div>
                <a href="/schemes/manage/{school_id}" class="text-slate-400 hover:text-slate-600 text-xs font-bold block mb-1">← Back to Manage Schemes</a>
                <h1 class="text-base font-bold text-slate-900">📘 Schemes of Work — {esc(school['name']) if school else ''}</h1>
                <p class="text-xs text-slate-400">Master schemes published by Elimu Hub, ready to import for your school.</p>
            </div>
            <a href="/schemes/manage/{school_id}" class="bg-slate-800 hover:bg-slate-900 text-white px-4 py-2 rounded-xl text-xs font-bold transition">📋 Manage Imported Schemes</a>
        </header>
        <div class="p-4 sm:p-8 max-w-3xl mx-auto space-y-3">
            {rows_html or "<p class='text-slate-400 text-sm italic text-center py-8'>No published schemes available yet.</p>"}
        </div>
    </body>
    </html>
    """


@router.get("/schemes/import/{school_id}/{master_id}", response_class=HTMLResponse)
def schemes_import_form(school_id: int, master_id: int, request: Request):
    """Confirms the import and picks which teacher/stream it belongs to,
    in one step."""
    auth_error = require_admin_session(request, school_id)
    if auth_error:
        return auth_error

    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT subject_name, grade_name, education_level, term, year FROM scheme_masters WHERE id = %s AND parse_review_status = 'published';", (master_id,))
            master = cur.fetchone()
            if not master:
                raise HTTPException(status_code=404, detail="Scheme not found or not yet published.")

            cur.execute("SELECT id, email, full_name FROM users WHERE school_id = %s AND role = 'staff' AND is_verified = TRUE ORDER BY full_name NULLS LAST, email ASC;", (school_id,))
            staff_members = cur.fetchall()

            cur.execute("""
                SELECT DISTINCT s.stream FROM students s JOIN classes c ON s.class_id = c.id
                WHERE s.school_id = %s AND c.grade_name = %s AND c.education_level = %s
                  AND (s.status IS NULL OR s.status != 'GRADUATED') ORDER BY s.stream ASC;
            """, (school_id, master['grade_name'], master['education_level']))
            streams = [r['stream'] for r in cur.fetchall()] or ['ALL']

    staff_options = "".join(f"<option value='{s['id']}'>{esc(s['full_name'] or s['email'])}</option>" for s in staff_members)
    stream_options = "".join(f"<option value='{esc(s)}'>{esc(s)}</option>" for s in streams)

    return f"""
    <!DOCTYPE html>
    <html>
    <head><meta name="viewport" content="width=device-width, initial-scale=1.0"><title>Elimu Hub | Import Scheme</title><script src="https://cdn.jsdelivr.net/npm/@tailwindcss/browser@4"></script></head>
    <body class="bg-slate-100 min-h-screen p-4 sm:p-8">
        <div class="max-w-lg mx-auto space-y-4">
            <a href="/schemes/available/{school_id}" class="text-slate-500 hover:text-slate-700 text-xs font-bold inline-block">← Back to Available Schemes</a>
            <div class="bg-white p-6 rounded-2xl border shadow-xs">
            <h2 class="text-lg font-black text-slate-800">Import: {esc(master['subject_name'])} — {esc(master['grade_name'])}</h2>
            <p class="text-xs text-slate-400 mb-4">This creates your school's own copy — customizing it later never affects the master template.</p>
            <form action="/api/v1/schemes/import/{school_id}/{master_id}" method="post" class="space-y-3">
                <div>
                    <label class="text-xs font-bold text-slate-600 block mb-1">Assign to Teacher</label>
                    <select name="teacher_user_id" class="w-full border p-2.5 rounded-xl text-sm bg-white">
                        <option value="">— Assign later —</option>{staff_options}
                    </select>
                </div>
                <div>
                    <label class="text-xs font-bold text-slate-600 block mb-1">Stream</label>
                    <select name="stream" class="w-full border p-2.5 rounded-xl text-sm bg-white">{stream_options}</select>
                </div>
                <button type="submit" class="w-full bg-indigo-800 hover:bg-indigo-900 text-white font-bold py-3 rounded-xl text-sm transition">Import This Scheme</button>
            </form>
            </div>
        </div>
    </body>
    </html>
    """


@router.post("/api/v1/schemes/import/{school_id}/{master_id}")
def schemes_import_process(school_id: int, master_id: int, request: Request, teacher_user_id: str = Form(""), stream: str = Form("ALL")):
    auth_error = require_admin_session(request, school_id)
    if auth_error:
        return auth_error

    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT subject_name, grade_name, education_level, term, year FROM scheme_masters WHERE id = %s;", (master_id,))
            master = cur.fetchone()
            if not master:
                raise HTTPException(status_code=404, detail="Scheme not found.")

            teacher_id = int(teacher_user_id) if teacher_user_id else None
            imported_by = request.cookies.get("session_user_id")

            cur.execute("""
                INSERT INTO scheme_copies (school_id, master_id, subject_name, grade_name, education_level, stream, term, year, teacher_user_id, imported_by_user_id)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id;
            """, (school_id, master_id, master['subject_name'], master['grade_name'], master['education_level'], stream, master['term'], master['year'], teacher_id, imported_by))
            copy_id = cur.fetchone()['id']

            cur.execute("SELECT * FROM scheme_master_rows WHERE master_id = %s ORDER BY sort_order ASC;", (master_id,))
            master_rows = cur.fetchall()
            for row in master_rows:
                cur.execute("""
                    INSERT INTO scheme_copy_rows (copy_id, sort_order, week_number, lesson_number, strand, sub_strand, learning_outcomes, learning_experiences, key_inquiry_questions, learning_resources, assessment_methods, reflection)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s);
                """, (
                    copy_id, row['sort_order'], row['week_number'], row['lesson_number'], row['strand'], row['sub_strand'],
                    row['learning_outcomes'], row['learning_experiences'], row['key_inquiry_questions'],
                    row['learning_resources'], row['assessment_methods'], row['reflection'],
                ))
            conn.commit()

    return RedirectResponse(url=f"/schemes/manage/{school_id}", status_code=303)


@router.get("/schemes/manage/{school_id}", response_class=HTMLResponse)
def schemes_manage_school(school_id: int, request: Request):
    """Admin's view of every imported scheme at their school, and who
    it's assigned to."""
    auth_error = require_admin_session(request, school_id)
    if auth_error:
        return auth_error

    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT name FROM schools WHERE id = %s;", (school_id,))
            school = cur.fetchone()

            cur.execute("""
                SELECT c.*, u.full_name AS teacher_name, u.email AS teacher_email
                FROM scheme_copies c LEFT JOIN users u ON c.teacher_user_id = u.id
                WHERE c.school_id = %s ORDER BY c.grade_name ASC, c.subject_name ASC;
            """, (school_id,))
            copies = cur.fetchall()

            cur.execute("SELECT id, email, full_name FROM users WHERE school_id = %s AND role = 'staff' AND is_verified = TRUE ORDER BY full_name NULLS LAST, email ASC;", (school_id,))
            staff_members = cur.fetchall()

    # Grouped School → Term → Grade/Class → Scheme(s), per the requested
    # reorganization — a flat list stops being usable once a school has
    # imported schemes across multiple terms and grades.
    by_term = {}
    for c in copies:
        by_term.setdefault(c['term'], {}).setdefault(c['grade_name'], []).append(c)

    def _scheme_card(c):
        staff_options = "".join(f"<option value='{s['id']}' {'selected' if s['id'] == c['teacher_user_id'] else ''}>{esc(s['full_name'] or s['email'])}</option>" for s in staff_members)
        confirm_msg = f"Remove {c['subject_name']} — {c['grade_name']} from your school? This deletes your school\\'s copy of this scheme permanently, including any edits made to it. This cannot be undone."
        return f"""
        <div class="bg-white rounded-2xl border shadow-xs p-4 flex items-center justify-between flex-wrap gap-3">
            <div>
                <h3 class="text-sm font-bold text-slate-800">{esc(c['subject_name'])} {esc(c['stream']) if c['stream'] != 'ALL' else ''}</h3>
                <p class="text-xs text-slate-400">{c['year']}</p>
            </div>
            <div class="flex items-center gap-2">
                <form action="/api/v1/schemes/assign/{school_id}/{c['id']}" method="post" class="flex items-center gap-2">
                    <select name="teacher_user_id" class="border p-2 rounded-lg text-xs bg-white">
                        <option value="">— Unassigned —</option>{staff_options}
                    </select>
                    <button type="submit" class="bg-indigo-700 hover:bg-indigo-800 text-white px-3 py-2 rounded-lg text-xs font-bold transition">Save</button>
                    <a href="/schemes/edit/{school_id}/{c['id']}" class="text-indigo-700 hover:underline text-xs font-bold ml-1">Edit →</a>
                </form>
                <form action="/api/v1/schemes/delete-copy/{school_id}/{c['id']}" method="post" onsubmit="return confirm('{esc(confirm_msg)}');">
                    <button type="submit" class="text-rose-500 hover:text-rose-700 text-xs font-bold">Remove</button>
                </form>
            </div>
        </div>
        """

    sections_html = ""
    for term in sorted(by_term.keys()):
        grades_html = ""
        for grade_name in sorted(by_term[term].keys()):
            cards_html = "".join(_scheme_card(c) for c in by_term[term][grade_name])
            grades_html += f"""
            <div class="mb-4">
                <h3 class="text-xs font-bold uppercase tracking-wider text-slate-400 mb-2 pl-1">{esc(grade_name)}</h3>
                <div class="space-y-2">{cards_html}</div>
            </div>
            """
        sections_html += f"""
        <div class="mb-8">
            <h2 class="text-sm font-black text-slate-700 mb-3 pb-2 border-b-2 border-indigo-100">📅 {esc(term)}</h2>
            {grades_html}
        </div>
        """

    return f"""
    <!DOCTYPE html>
    <html>
    <head><meta name="viewport" content="width=device-width, initial-scale=1.0"><title>Elimu Hub | Manage Schemes</title><script src="https://cdn.jsdelivr.net/npm/@tailwindcss/browser@4"></script></head>
    <body class="bg-[#F7F9F8] min-h-screen">
        <header class="bg-white border-b px-6 sm:px-8 py-4 flex flex-col sm:flex-row sm:justify-between sm:items-center gap-2">
            <div>
                <a href="/admin/dashboard/{school_id}" class="text-slate-400 hover:text-slate-600 text-xs font-bold block mb-1">← Back to Dashboard</a>
                <h1 class="text-base font-bold text-slate-900">📋 Manage Schemes — {esc(school['name']) if school else ''}</h1>
                <p class="text-xs text-slate-400">Imported schemes, organized by term and grade.</p>
            </div>
            <div class="flex items-center gap-2">
                <a href="/schemes/builder/{school_id}" class="bg-emerald-700 hover:bg-emerald-800 text-white px-4 py-2 rounded-xl text-xs font-bold transition">✨ Create Scheme</a>
                <a href="/schemes/available/{school_id}" class="bg-slate-100 hover:bg-slate-200 text-slate-600 px-4 py-2 rounded-xl text-xs font-bold transition">Import Legacy</a>
            </div>
        </header>
        <div class="p-4 sm:p-8 max-w-3xl mx-auto">
            {sections_html or "<p class='text-slate-400 text-sm italic text-center py-8'>No schemes imported yet.</p>"}
        </div>
    </body>
    </html>
    """


@router.post("/api/v1/schemes/delete-copy/{school_id}/{copy_id}")
def schemes_delete_copy(school_id: int, copy_id: int, request: Request):
    """Deletes a school's own imported scheme copy. Independent of
    whether the master template it originally came from still exists —
    this is exactly what's needed for a copy that's become orphaned
    (master deleted) or simply no longer wanted, neither of which the
    super admin's master-level delete can address."""
    auth_error = require_admin_session(request, school_id)
    if auth_error:
        return auth_error

    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM scheme_copies WHERE id = %s AND school_id = %s;", (copy_id, school_id))
            if not cur.fetchone():
                raise HTTPException(status_code=404, detail="Scheme not found.")
            cur.execute("DELETE FROM scheme_copies WHERE id = %s AND school_id = %s;", (copy_id, school_id))
            conn.commit()

    return RedirectResponse(url=f"/schemes/manage/{school_id}", status_code=303)


@router.post("/api/v1/schemes/assign/{school_id}/{copy_id}")
def schemes_assign_teacher(school_id: int, copy_id: int, request: Request, teacher_user_id: str = Form("")):
    auth_error = require_admin_session(request, school_id)
    if auth_error:
        return auth_error

    with get_db_connection() as conn:
        with conn.cursor() as cur:
            teacher_id = int(teacher_user_id) if teacher_user_id else None
            cur.execute("UPDATE scheme_copies SET teacher_user_id = %s WHERE id = %s AND school_id = %s;", (teacher_id, copy_id, school_id))
            conn.commit()

    return RedirectResponse(url=f"/schemes/manage/{school_id}", status_code=303)


# ============================================================
# Staff (teacher) — view schemes assigned to them, edit any field freely
# (explicit product decision — this is their document to adapt), and
# print a professional document with their name/TSC number in the header.
# ============================================================

@router.get("/schemes/my-schemes/{school_id}", response_class=HTMLResponse)
def my_schemes_list(school_id: int, request: Request):
    auth_error = require_school_session(request, school_id)
    if auth_error:
        return auth_error

    viewer = get_current_session_user(request)
    user_id = viewer["id"] if viewer else None
    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT name FROM schools WHERE id = %s;", (school_id,))
            school = cur.fetchone()
            cur.execute("SELECT active_year, active_term FROM school_settings WHERE school_id = %s;", (school_id,))
            settings = cur.fetchone() or {}

            cur.execute("""
                SELECT c.*, (SELECT COUNT(*) FROM scheme_copy_rows r WHERE r.copy_id = c.id) AS row_count
                FROM scheme_copies c
                WHERE c.school_id = %s
                ORDER BY c.grade_name ASC, c.subject_name ASC;
            """, (school_id,))
            all_school_schemes = cur.fetchall()

    # Two groups: schemes that are the teacher's own (built by them, or
    # assigned to them), and the older PDF-derived schemes every teacher at
    # the school has always been able to see. Another teacher's builder
    # scheme is private and never listed.
    mine = [s for s in all_school_schemes if s["teacher_user_id"] == user_id]
    shared_legacy = [s for s in all_school_schemes if s["teacher_user_id"] != user_id and (s.get("source") or "master") != "builder"]

    default_year = settings.get("active_year") or 2026
    term_options = "".join(f"<option>{t}</option>" for t in ("Term 1", "Term 2", "Term 3"))

    def _scheme_card(s, own):
        is_builder = (s.get("source") or "master") == "builder"
        stream = esc(s["stream"]) if s["stream"] != "ALL" else ""
        badge = "<span class='text-[10px] font-bold px-2 py-0.5 rounded-full bg-emerald-50 text-emerald-700 border border-emerald-200'>Built by you</span>" if (own and is_builder) else (
            "<span class='text-[10px] font-bold px-2 py-0.5 rounded-full bg-indigo-50 text-indigo-700 border border-indigo-200'>Assigned to you</span>" if own else "")
        actions = ""
        if own:
            actions = f"""
            <details class="text-xs">
                <summary class="cursor-pointer text-slate-500 hover:text-slate-800 font-bold select-none">⋯ More</summary>
                <div class="mt-2 p-3 bg-slate-50 rounded-xl border space-y-2">
                    <form action="/api/v1/schemes/builder/{school_id}/duplicate/{s['id']}" method="post" class="flex items-center gap-1 flex-wrap">
                        <span class="text-slate-500 font-bold">Copy to</span>
                        <select name="term" class="border p-1.5 rounded-lg bg-white">{term_options}</select>
                        <input type="number" name="year" value="{default_year}" class="border p-1.5 rounded-lg w-20">
                        <button type="submit" class="bg-indigo-700 hover:bg-indigo-800 text-white px-2.5 py-1.5 rounded-lg font-bold">Duplicate</button>
                    </form>
                    {f'''<form action="/api/v1/schemes/builder/{school_id}/delete/{s['id']}" method="post" onsubmit="return confirm('Delete this scheme permanently, including your edits?');"><button type="submit" class="text-rose-500 hover:text-rose-700 font-bold">Delete this scheme</button></form>''' if is_builder else ""}
                </div>
            </details>"""
        return f"""
        <div class="bg-white rounded-2xl border shadow-xs p-4 space-y-2">
            <div class="flex items-center justify-between flex-wrap gap-2">
                <div>
                    <h3 class="text-sm font-bold text-slate-800">{esc(s['subject_name'])} {stream} {badge}</h3>
                    <p class="text-xs text-slate-400">{s['year']} — {s['row_count']} lesson(s)</p>
                </div>
                <a href="/schemes/edit/{school_id}/{s['id']}" class="text-xs text-indigo-700 font-bold hover:underline">Open →</a>
            </div>
            {actions}
        </div>
        """

    def _grouped(schemes, own):
        by_term = {}
        for s in schemes:
            by_term.setdefault(s["year"], {}).setdefault(s["term"], {}).setdefault(s["grade_name"], []).append(s)
        html = ""
        for year in sorted(by_term.keys(), reverse=True):
            for term in sorted(by_term[year].keys()):
                grades_html = ""
                for grade_name in sorted(by_term[year][term].keys()):
                    cards = "".join(_scheme_card(s, own) for s in by_term[year][term][grade_name])
                    grades_html += f"""
                    <div class="mb-4">
                        <h3 class="text-xs font-bold uppercase tracking-wider text-slate-400 mb-2 pl-1">{esc(grade_name)}</h3>
                        <div class="space-y-2">{cards}</div>
                    </div>"""
                html += f"""
                <div class="mb-8">
                    <h2 class="text-sm font-black text-slate-700 mb-3 pb-2 border-b-2 border-indigo-100">📅 {esc(term)} {year}</h2>
                    {grades_html}
                </div>"""
        return html

    mine_html = _grouped(mine, True)
    legacy_html = _grouped(shared_legacy, False)

    empty_mine = """
        <div class="bg-white rounded-2xl border border-dashed p-8 text-center">
            <p class="text-sm text-slate-500 mb-3">You haven't created a scheme of work yet.</p>
            <p class="text-xs text-slate-400">It takes a minute: pick your class, tick the strands you'll cover, and the weeks are laid out for you.</p>
        </div>"""

    legacy_block = f"""
        <details class="mt-8">
            <summary class="cursor-pointer text-sm font-bold text-slate-500 hover:text-slate-800 select-none">📂 Other schemes at your school ({len(shared_legacy)})</summary>
            <div class="mt-4">{legacy_html}</div>
        </details>""" if shared_legacy else ""

    return f"""
    <!DOCTYPE html>
    <html>
    <head><meta name="viewport" content="width=device-width, initial-scale=1.0"><title>Elimu Hub | My Schemes of Work</title><script src="https://cdn.jsdelivr.net/npm/@tailwindcss/browser@4"></script></head>
    <body class="bg-[#F7F9F8] min-h-screen">
        <header class="bg-white border-b px-6 sm:px-8 py-4 flex flex-col sm:flex-row sm:justify-between sm:items-center gap-2">
            <div>
                <a href="{get_dashboard_url(request, school_id)}" class="text-slate-400 hover:text-slate-600 text-xs font-bold block mb-1">← Back to Dashboard</a>
                <h1 class="text-base font-bold text-slate-900">📘 My Schemes of Work — {esc(school['name']) if school else ''}</h1>
                <p class="text-xs text-slate-400">Create a scheme from the KICD curriculum, then edit and print it with your name and TSC number.</p>
            </div>
            <a href="/schemes/builder/{school_id}" class="bg-emerald-700 hover:bg-emerald-800 text-white px-5 py-2.5 rounded-xl text-sm font-bold transition text-center">✨ Create Scheme of Work</a>
        </header>
        <div class="p-4 sm:p-8 max-w-3xl mx-auto">
            {mine_html or empty_mine}
            {legacy_block}
        </div>
    </body>
    </html>
    """


def _staff_record(cur, school_id, copy, viewer):
    """Name and TSC number for a scheme, straight from the staff record: the
    assigned teacher, or the staff member viewing a scheme assigned to nobody."""
    user_id = copy["teacher_user_id"]
    if not user_id and viewer and viewer["role"] == "staff":
        user_id = viewer["id"]
    cur.execute("SELECT full_name, tsc_number FROM users WHERE id = %s AND school_id = %s;", (user_id, school_id))
    return cur.fetchone() or {"full_name": None, "tsc_number": None}


@router.get("/schemes/edit/{school_id}/{copy_id}", response_class=HTMLResponse)
def scheme_copy_editor(school_id: int, copy_id: int, request: Request, saved: str = None):
    auth_error = require_school_session(request, school_id)
    if auth_error:
        return auth_error
    assert_can_edit_scheme_copy(request, school_id, copy_id)

    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT * FROM scheme_copies WHERE id = %s AND school_id = %s;", (copy_id, school_id))
            copy = cur.fetchone()
            if not copy:
                raise HTTPException(status_code=404, detail="Scheme not found.")

            cur.execute("SELECT * FROM scheme_copy_rows WHERE copy_id = %s ORDER BY sort_order ASC;", (copy_id,))
            rows = cur.fetchall()
            viewer = get_current_session_user(request)
            staff = _staff_record(cur, school_id, copy, viewer)

    # One table row per lesson, with every column visible, like the printed scheme.
    widths = {"week_number": 64, "lesson_number": 64, "strand": 130, "sub_strand": 150,
              "learning_outcomes": 270, "learning_experiences": 270, "key_inquiry_questions": 180,
              "learning_resources": 170, "assessment_methods": 150, "reflection": 150}

    def _row_block(row_data, idx):
        cells = "".join(
            f'<td><textarea name="{field}_{idx}" aria-label="{esc(SCHEME_ROW_LABELS[field])}">'
            f'{esc(row_data.get(field, "") or "")}</textarea></td>'
            for field in SCHEME_ROW_FIELDS)
        return (f'<tr><td class="act"><input type="hidden" name="row_ids" value="{idx}">'
                f'<button type="button" title="Remove lesson" aria-label="Remove lesson" onclick="removeRow(this)">✕</button></td>{cells}</tr>')

    head = "".join(f'<th style="width:{widths[f]}px">{esc(SCHEME_ROW_LABELS[f])}</th>' for f in SCHEME_ROW_FIELDS)
    rows_html = "".join(_row_block(r, i) for i, r in enumerate(rows))
    blank_row = _row_block({}, "__N__")

    viewer = get_current_session_user(request)
    back_url = f"/schemes/manage/{school_id}" if viewer and viewer['role'] != 'staff' else f"/schemes/my-schemes/{school_id}"
    back_label = "Manage Schemes" if viewer and viewer['role'] != 'staff' else "My Schemes of Work"

    # Staff see a paywall on the print button until they've unlocked this
    # specific scheme copy for its year; admins/super admins print for free.
    # While billing isn't enforced yet (no production M-Pesa credentials
    # set up), everyone prints free — see mpesa_routes.BILLING_ENFORCED.
    print_button = f'<a href="/schemes/print/{school_id}/{copy_id}" target="_blank" class="bg-slate-800 hover:bg-slate-900 text-white px-4 py-2 rounded-xl text-xs font-bold transition">🖨 Print</a>'
    from mpesa_routes import BILLING_ENFORCED
    if BILLING_ENFORCED and viewer and viewer['role'] == 'staff':
        from mpesa_routes import has_scheme_print_unlock, get_billing_settings
        if has_scheme_print_unlock(copy_id, viewer['id'], copy['year']):
            print_button = f'<a href="/schemes/print/{school_id}/{copy_id}" target="_blank" class="bg-slate-800 hover:bg-slate-900 text-white px-4 py-2 rounded-xl text-xs font-bold transition">🖨 Print ✅</a>'
        else:
            price = get_billing_settings()["scheme_print_amount"]
            print_button = f'<a href="/schemes/pay/{school_id}/{copy_id}" class="bg-amber-600 hover:bg-amber-700 text-white px-4 py-2 rounded-xl text-xs font-bold transition">🔒 Unlock Print (KES {price:,.0f})</a>'

    return f"""
    <!DOCTYPE html>
    <html>
    <head><meta name="viewport" content="width=device-width, initial-scale=1.0"><title>Elimu Hub | {esc(copy['subject_name'])} Scheme</title><script src="https://cdn.jsdelivr.net/npm/@tailwindcss/browser@4"></script></head>
    <body class="bg-slate-100 min-h-screen p-4 sm:p-8">
        <div class="space-y-4">
            <a href="{back_url}" class="text-slate-500 hover:text-slate-700 text-xs font-bold inline-block">← Back to {esc(back_label)}</a>
            <div class="bg-white p-6 rounded-2xl border shadow-xs">
                <div class="flex items-center justify-between flex-wrap gap-2">
                    <h2 class="text-lg font-black text-slate-800">{esc(copy['subject_name'])} — {esc(copy['grade_name'])} {esc(copy['stream']) if copy['stream'] != 'ALL' else ''} ({esc(copy['term'])} {copy['year']})</h2>
                    {print_button}
                </div>
                <p class="text-xs text-slate-400 mt-1">Edit any field freely — this is your own copy, changes here never affect the master template or other schools.</p>
                {"<div class='bg-emerald-50 border border-emerald-200 text-emerald-800 text-xs px-4 py-2 rounded-xl mt-3'>✅ Saved.</div>" if saved else ""}
            </div>

            <p class="bg-white rounded-2xl border shadow-xs p-4 text-sm text-slate-700"><b>Teacher:</b> {esc(staff['full_name'] or 'Not assigned')} &nbsp; <b>TSC No.:</b> {esc(staff['tsc_number'] or 'Not on staff record')}<br><span class="text-xs text-slate-400">Filled in from the staff records. An administrator can correct them there.</span></p>

            <style>
            .sheet{{overflow:auto;max-height:78vh;background:#fff;border:1px solid #cbd5e1;border-radius:8px}}
            .sheet table{{table-layout:fixed;width:1650px;min-width:100%;border-collapse:collapse;font-size:13px}}
            .sheet th{{position:sticky;top:0;background:#1e293b;color:#fff;padding:8px;text-align:left;z-index:1}}
            .sheet td{{border:1px solid #cbd5e1;vertical-align:top;padding:0}}
            .sheet textarea{{display:block;width:100%;min-height:110px;border:0;padding:8px;resize:vertical;field-sizing:content;box-sizing:border-box}}
            .sheet textarea:focus{{background:#ecfdf5;outline:2px solid #047857;outline-offset:-2px}}
            .sheet .act{{text-align:center;padding-top:8px;color:#e11d48}}
            </style>
            <form id="scheme" action="/api/v1/schemes/save/{school_id}/{copy_id}" method="post" class="space-y-3">
                <p class="text-xs text-slate-500">Click any cell to edit. Scroll sideways to see all columns.</p>
                <div class="sheet"><table>
                    <thead><tr><th style="width:36px"></th>{head}</tr></thead>
                    <tbody id="rows">{rows_html}</tbody>
                </table></div>
                <button type="button" onclick="addBlankRow()" class="w-full bg-white hover:bg-slate-50 border border-dashed border-slate-300 text-slate-500 font-bold py-3 rounded-2xl text-sm">+ Add a Lesson</button>
                <button type="submit" class="w-full bg-emerald-700 hover:bg-emerald-800 text-white font-bold py-3.5 rounded-xl text-sm shadow-lg sticky bottom-4">💾 Save Changes</button>
            </form>
            <template id="blank"><table><tbody>{blank_row}</tbody></table></template>
        </div>

        <script>
        let nextIdx = {len(rows)}, dirty = false;
        const form = document.getElementById('scheme');
        form.addEventListener('input', () => dirty = true);
        form.addEventListener('submit', () => dirty = false);
        window.addEventListener('beforeunload', e => {{ if (dirty) e.preventDefault(); }});
        function removeRow(button) {{
            if (confirm('Remove this lesson?')) {{ button.closest('tr').remove(); dirty = true; }}
        }}
        function addBlankRow() {{
            const html = document.getElementById('blank').innerHTML.replaceAll('__N__', nextIdx++);
            const holder = document.createElement('template');
            holder.innerHTML = html;
            const row = holder.content.querySelector('tr');
            document.getElementById('rows').appendChild(row);
            row.querySelector('textarea').focus();
            dirty = true;
        }}
        </script>
    </body>
    </html>
    """


@router.post("/api/v1/schemes/save/{school_id}/{copy_id}")
async def scheme_copy_save_rows(school_id: int, copy_id: int, request: Request):
    auth_error = require_school_session(request, school_id)
    if auth_error:
        return auth_error
    assert_can_edit_scheme_copy(request, school_id, copy_id)

    # A full term has well over 1,000 fields, the default limit.
    form = await request.form(max_fields=20000)
    row_ids = form.getlist("row_ids")

    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM scheme_copies WHERE id = %s AND school_id = %s;", (copy_id, school_id))
            if not cur.fetchone():
                raise HTTPException(status_code=404, detail="Scheme not found.")

            cur.execute("DELETE FROM scheme_copy_rows WHERE copy_id = %s;", (copy_id,))
            for sort_order, idx in enumerate(row_ids):
                cur.execute("""
                    INSERT INTO scheme_copy_rows (copy_id, sort_order, week_number, lesson_number, strand, sub_strand, learning_outcomes, learning_experiences, key_inquiry_questions, learning_resources, assessment_methods, reflection)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s);
                """, (
                    copy_id, sort_order,
                    (form.get(f"week_number_{idx}") or "").strip(),
                    (form.get(f"lesson_number_{idx}") or "").strip(),
                    (form.get(f"strand_{idx}") or "").strip(),
                    (form.get(f"sub_strand_{idx}") or "").strip(),
                    (form.get(f"learning_outcomes_{idx}") or "").strip(),
                    (form.get(f"learning_experiences_{idx}") or "").strip(),
                    (form.get(f"key_inquiry_questions_{idx}") or "").strip(),
                    (form.get(f"learning_resources_{idx}") or "").strip(),
                    (form.get(f"assessment_methods_{idx}") or "").strip(),
                    (form.get(f"reflection_{idx}") or "").strip(),
                ))
            conn.commit()

    return RedirectResponse(url=f"/schemes/edit/{school_id}/{copy_id}?saved=1", status_code=303)


@router.get("/schemes/print/{school_id}/{copy_id}", response_class=HTMLResponse)
def scheme_copy_print(school_id: int, copy_id: int, request: Request):
    """A professional printable scheme of work — teacher name/TSC number
    in the header, full lesson table below. Purely read-only."""
    auth_error = require_school_session(request, school_id)
    if auth_error:
        return auth_error
    assert_can_edit_scheme_copy(request, school_id, copy_id)

    viewer = get_current_session_user(request)

    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT * FROM schools WHERE id = %s;", (school_id,))
            school = cur.fetchone()

            cur.execute("SELECT * FROM scheme_copies WHERE id = %s AND school_id = %s;", (copy_id, school_id))
            copy = cur.fetchone()
            if not copy:
                raise HTTPException(status_code=404, detail="Scheme not found.")
            staff = _staff_record(cur, school_id, copy, viewer)

            cur.execute("SELECT * FROM scheme_copy_rows WHERE copy_id = %s ORDER BY sort_order ASC;", (copy_id,))
            rows = cur.fetchall()

    # Teachers pay individually, per scheme, per year, before they can
    # print/download it — once paid for this scheme's year, it's free for
    # the rest of that year. Admins and super admins are never gated here.
    # While billing isn't enforced yet, nobody is gated — see
    # mpesa_routes.BILLING_ENFORCED.
    from mpesa_routes import BILLING_ENFORCED
    if BILLING_ENFORCED and viewer and viewer['role'] == 'staff':
        from mpesa_routes import has_scheme_print_unlock
        if not has_scheme_print_unlock(copy_id, viewer['id'], copy['year']):
            return RedirectResponse(url=f"/schemes/pay/{school_id}/{copy_id}", status_code=303)

    teacher_display_name = staff["full_name"] or "___________________"
    tsc_display = staff["tsc_number"] or "___________________"
    school_name = school["name"] if school else ""
    class_name = f"{copy['grade_name']} {copy['stream'] if copy['stream'] not in (None, '', 'ALL', 'SINGLE STREAM') else ''}".strip()

    logo_src = school.get('logo_url') if school else None
    logo_html = ""
    if logo_src:
        final_src = logo_src if logo_src.startswith("http") else f"/{logo_src.lstrip('/')}"
        logo_html = f"<img src='{final_src}' style='width:60px;height:60px;object-fit:contain;' />"

    rows_html = ""
    prev_week = None
    for r in rows:
        def _fmt(field):
            val = r.get(field) or ""
            return esc(val).replace("\n", "<br>")
        # The week number is printed once, on the first lesson of that week.
        wk = (r['week_number'] or '').strip()
        week_shown = wk if (wk and wk != prev_week) else ''
        if wk:
            prev_week = wk
        rows_html += f"""
        <tr>
            <td style="padding:7px 8px;border:1px solid #cbd5e1;text-align:center;">{esc(week_shown)}</td>
            <td style="padding:7px 8px;border:1px solid #cbd5e1;text-align:center;">{esc(r['lesson_number'] or '')}</td>
            <td style="padding:7px 8px;border:1px solid #cbd5e1;font-size:12px;">{_fmt('strand')}</td>
            <td style="padding:7px 8px;border:1px solid #cbd5e1;">{_fmt('sub_strand')}</td>
            <td style="padding:7px 8px;border:1px solid #cbd5e1;">{_fmt('learning_outcomes')}</td>
            <td style="padding:7px 8px;border:1px solid #cbd5e1;">{_fmt('learning_experiences')}</td>
            <td style="padding:7px 8px;border:1px solid #cbd5e1;">{_fmt('key_inquiry_questions')}</td>
            <td style="padding:7px 8px;border:1px solid #cbd5e1;">{_fmt('learning_resources')}</td>
            <td style="padding:7px 8px;border:1px solid #cbd5e1;">{_fmt('assessment_methods')}</td>
            <td style="padding:7px 8px;border:1px solid #cbd5e1;">{_fmt('reflection')}</td>
        </tr>
        """

    return f"""
    <!DOCTYPE html>
    <html>
    <head>
        <meta name="viewport" content="width=device-width, initial-scale=1.0">
        <title>{esc(school_name)}</title>
        <style>
            /* No page margin, so the browser cannot print its own date, title or web address.
               The blank rows in the table head and foot give each page its margin instead. */
            @page {{ size: A4 landscape; margin: 0; }}
            .gap td {{ height: 8mm; border: none; padding: 0; }}
            body {{ font-family: Arial, sans-serif; color: #1e293b; padding: 16px; font-size: 14px; }}
            @media print {{ body > *:not(.doc), .no-print {{ display: none !important; }} body {{ margin: 0; padding: 0; }} .letterhead {{ padding-top: 8mm; }} }}
            /* cover page: a sheet of its own, A4 landscape */
            * {{ -webkit-print-color-adjust: exact; print-color-adjust: exact; }}
            .cover {{ box-sizing: border-box; height: 190mm; margin-bottom: 24px; border: 2.5mm solid #12233f; padding: 2mm; text-align: center; }}
            .cover .frame {{ box-sizing: border-box; height: 100%; border: .4mm solid #0b6b4f; display: flex; flex-direction: column; align-items: center; justify-content: center; padding: 6mm; }}
            .cover img {{ width: 28mm !important; height: 28mm !important; margin-bottom: 4mm; }}
            .cover h1, .cover h2 {{ font-family: Cambria, Georgia, serif; color: #12233f; margin: 0; overflow-wrap: anywhere; }}
            .cover h1 {{ font-size: 30px; text-transform: uppercase; letter-spacing: 1px; }}
            .cover .rule {{ width: 45mm; height: 1.2mm; background: #0b6b4f; margin: 5mm 0; }}
            .cover .kind {{ margin: 0 0 3mm; font-size: 14px; letter-spacing: 5px; text-transform: uppercase; color: #0b6b4f; font-weight: bold; }}
            .cover h2 {{ font-size: 44px; }}
            .cover .class {{ margin: 3mm 0 0; font-size: 22px; font-weight: bold; }}
            .cover .when {{ margin: 2mm 0 0; font-size: 17px; color: #475569; }}
            .cover dl {{ display: flex; margin: 10mm 0 0; border-top: .3mm solid #cbd5e1; border-bottom: .3mm solid #cbd5e1; }}
            .cover dl div {{ padding: 4mm 12mm; min-width: 55mm; }}
            .cover dl div + div {{ border-left: .3mm solid #cbd5e1; }}
            .cover dt {{ font-size: 11px; letter-spacing: 2px; text-transform: uppercase; color: #64748b; }}
            .cover dd {{ margin: 1.5mm 0 0; font-size: 17px; font-weight: bold; }}
            @media print {{ .cover {{ height: 209mm; margin: 0; border-width: 0; padding: 9mm; break-after: page; }} .cover .frame {{ border: 2.5mm double #12233f; }} .doc {{ padding: 0; }} .letterhead, table, .doc > p {{ margin-left: 8mm !important; margin-right: 8mm !important; width: auto; }} .letterhead table {{ margin-left: 0 !important; }} .doc > table {{ width: calc(100% - 16mm); }} }}
            table {{ width: 100%; border-collapse: collapse; margin-top: 10px; table-layout: fixed; }}
            th {{ background: #f1f5f9; border: 1px solid #cbd5e1; padding: 8px; font-size: 13px; text-transform: uppercase; }}
            td {{ font-size: 13px; line-height: 1.4; vertical-align: top; word-wrap: break-word; overflow-wrap: break-word; }}
        </style>
    </head>
    <body>
        <div class="doc">
        <div class="no-print" style="text-align:right; margin-bottom:12px;">
            <button onclick="window.print()" style="background:#4f46e5;color:white;border:none;padding:10px 18px;border-radius:8px;font-weight:bold;cursor:pointer;">🖨 Print / Save as PDF</button>
        </div>
        <section class="cover">
            <div class="frame">
                {logo_html}
                <h1>{esc(school_name)}</h1>
                <div class="rule"></div>
                <p class="kind">Scheme of Work</p>
                <h2>{esc(copy['subject_name'])}</h2>
                <p class="class">{esc(class_name)}</p>
                <p class="when">{esc(copy['term'])} &nbsp;&middot;&nbsp; {copy['year']}</p>
                <dl>
                    <div><dt>Teacher</dt><dd>{esc(teacher_display_name)}</dd></div>
                    <div><dt>TSC Number</dt><dd>{esc(tsc_display)}</dd></div>
                </dl>
            </div>
        </section>
        <div class="letterhead">
        <div style="display:flex;align-items:center;gap:14px;border-bottom:3px double #4f46e5;padding-bottom:10px;">
            {logo_html}
            <div>
                <h1 style="margin:0;font-size:21px;">{esc(school_name)}</h1>
                <p style="margin:2px 0 0;font-size:15px;font-weight:bold;">SCHEME OF WORK</p>
            </div>
        </div>
        <table style="margin-top:10px;border:none;">
            <tr>
                <td style="border:none;padding:3px 0;font-size:14px;"><b>Teacher:</b> {esc(teacher_display_name)}</td>
                <td style="border:none;padding:3px 0;font-size:14px;"><b>TSC No.:</b> {esc(tsc_display)}</td>
                <td style="border:none;padding:3px 0;font-size:14px;"><b>Learning Area:</b> {esc(copy['subject_name'])}</td>
            </tr>
            <tr>
                <td style="border:none;padding:3px 0;font-size:14px;"><b>Grade:</b> {esc(copy['grade_name'])} {esc(copy['stream']) if copy['stream'] != 'ALL' else ''}</td>
                <td style="border:none;padding:3px 0;font-size:14px;"><b>Term:</b> {esc(copy['term'])}</td>
                <td style="border:none;padding:3px 0;font-size:14px;"><b>Year:</b> {copy['year']}</td>
            </tr>
        </table>
        </div>
        <table>
            <colgroup><col style="width:3%"><col style="width:3%"><col style="width:9%"><col style="width:9%"><col style="width:15%"><col style="width:16%"><col style="width:10%"><col style="width:13%"><col style="width:12%"><col style="width:10%"></colgroup>
            <thead>
                <tr class="gap"><td colspan="10"></td></tr>
                <tr>
                    <th style="width:3%;">Wk</th><th style="width:3%;">Lsn</th><th style="width:9%;">Strand</th><th style="width:9%;">Sub-Strand</th><th style="width:15%;">Learning Outcomes</th>
                    <th style="width:16%;">Learning Experiences</th><th style="width:10%;">Key Inquiry Question(s)</th><th style="width:13%;">Learning Resources</th>
                    <th style="width:12%;">Assessment Methods</th><th style="width:10%;">Reflection</th>
                </tr>
            </thead>
            <tbody>{rows_html or "<tr><td colspan='10' style='padding:20px;text-align:center;color:#94a3b8;'>No lessons added yet.</td></tr>"}</tbody>
            <tfoot><tr class="gap"><td colspan="10"></td></tr></tfoot>
        </table>
        <p style="margin:0 0 4px;font-size:12px;color:#64748b;text-align:center;">{esc(school_name)}</p>
        </div>
    </body>
    </html>
    """