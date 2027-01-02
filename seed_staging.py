"""Creates a demo school with made-up people. Run once on staging:  python seed_staging.py
Refuses unless APP_ENV=staging and the database has no school other than the demo."""
import os
import sys

import bcrypt

if os.getenv("APP_ENV", "").lower() != "staging":
    sys.exit("Refused: APP_ENV is not 'staging'.")
password = os.getenv("STAGING_PASSWORD", "")
if len(password) < 10:
    sys.exit("Set STAGING_PASSWORD (at least 10 characters) first.")

import main  # noqa: F401  (creates the tables)
from shared import get_db_connection

hashed = bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()
with get_db_connection() as conn:
    with conn.cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM schools")
        if cur.fetchone()[0]:
            sys.exit("Refused: this database already has a school. Seed an empty database only.")
        cur.execute("INSERT INTO schools (name, sub_county, physical_address) VALUES ('Demo School','Demo','Demo') RETURNING id")
        school = cur.fetchone()[0]
        cur.execute("INSERT INTO school_settings (school_id, active_term, active_year, active_cycle) "
                    "VALUES (%s,'Term 1',2027,'Opener') ON CONFLICT DO NOTHING", (school,))
        users = {}
        for email, role in (("admin@demo.test", "admin"), ("teacher@demo.test", "staff")):
            cur.execute("INSERT INTO users (email, password_hash, role, school_id, is_verified, full_name) "
                        "VALUES (%s,%s,%s,%s,TRUE,%s) RETURNING id", (email, hashed, role, school, "Demo " + role))
            users[role] = cur.fetchone()[0]
        cur.execute("SELECT id, grade_name, education_level FROM classes WHERE education_level='Junior School' ORDER BY id LIMIT 1")
        class_id, grade, level = cur.fetchone()
        for i, name in enumerate(("Amina", "Brian", "Chebet", "David"), 1):
            cur.execute("INSERT INTO students (school_id, class_id, admission_number, first_name, last_name, stream, education_level) "
                        "VALUES (%s,%s,%s,%s,'Demo','East',%s)", (school, class_id, f"D{i}", name, level))
        cur.execute("INSERT INTO class_teachers (school_id, grade_name, education_level, stream, teacher_user_id) "
                    "VALUES (%s,%s,%s,'East',%s)", (school, grade, level, users["staff"]))
        conn.commit()
print("Demo school ready. Log in as admin@demo.test or teacher@demo.test.")
