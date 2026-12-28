"""Teachers follow their class when classes are advanced; reversible with the undo.
Streams are unchanged. PP1 and PP2 are not touched."""
import re

_TABLES = ("class_teachers", "teacher_subject_assignments")
_GRADED = "school_id = %s AND grade_name ~* '^ *grade *[0-9]+ *$'"
_FINAL = (9, 12)
_ALIASES = {"scienceandtechnology": "integratedscience"}


def _norm(name):
    key = re.sub(r"[^a-z]", "", (name or "").lower())
    return _ALIASES.get(key, key)


def _backup_table(cur):
    cur.execute("""CREATE TABLE IF NOT EXISTS class_advance_teacher_backup (
        history_id INTEGER NOT NULL, table_name TEXT NOT NULL, data JSONB NOT NULL);""")


def move_teachers(cur, school_id, history_id):
    """Returns (assignments moved, assignments left for the admin to set)."""
    _backup_table(cur)
    cur.execute("SELECT grade_name, education_level FROM classes;")
    classes = {int(re.search(r"\d+", g)[0]): (g, lv) for g, lv in cur.fetchall() if re.match(r"(?i) *grade", g)}
    cur.execute("SELECT id, education_level, name FROM learning_areas;")
    areas = cur.fetchall()
    name_of = {i: n for i, _, n in areas}
    area_in = {(lv, _norm(n)): i for i, lv, n in areas}
    moved = left = 0
    for table in _TABLES:
        cur.execute(f"INSERT INTO class_advance_teacher_backup SELECT %s, %s, to_jsonb(t) FROM {table} t WHERE {_GRADED};",
                    (history_id, table, school_id))
        cur.execute(f"DELETE FROM {table} WHERE {_GRADED} RETURNING *;", (school_id,))
        columns = [d[0] for d in cur.description]
        for values in cur.fetchall():
            row = dict(zip(columns, values))
            number = int(re.search(r"\d+", row["grade_name"])[0])
            target = None if number in _FINAL else classes.get(number + 1)
            if target and row.get("learning_area_id"):
                new_area = area_in.get((target[1], _norm(name_of.get(row["learning_area_id"]))))
                target = target if new_area else None
                row["learning_area_id"] = new_area
            if not target:
                left += 1
                continue
            row["grade_name"], row["education_level"] = target
            del row["id"]
            cur.execute(f"INSERT INTO {table} ({', '.join(row)}) VALUES ({', '.join(['%s'] * len(row))}) ON CONFLICT DO NOTHING;",
                        list(row.values()))
            moved += cur.rowcount
            left += 1 - cur.rowcount
    return moved, left


def restore_teachers(cur, school_id, history_id):
    """Puts assignments back as they were. Does nothing for older advances."""
    _backup_table(cur)
    cur.execute("SELECT 1 FROM class_advance_teacher_backup WHERE history_id = %s LIMIT 1;", (history_id,))
    if not cur.fetchone():
        return
    for table in _TABLES:
        cur.execute(f"DELETE FROM {table} WHERE {_GRADED};", (school_id,))
        cur.execute(f"""INSERT INTO {table} SELECT (jsonb_populate_record(NULL::{table}, data)).*
            FROM class_advance_teacher_backup WHERE history_id = %s AND table_name = %s;""", (history_id, table))
