"""Checks the things that must never break. Needs an EMPTY throwaway database on this machine:
  DATABASE_URL=postgresql://postgres:postgres@localhost:5432/test python -m pytest -q"""
import os
import subprocess
import sys
from urllib.parse import urlparse

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if urlparse(os.getenv("DATABASE_URL", "")).hostname not in ("localhost", "127.0.0.1"):
    pytest.exit("Refused: tests write data, so DATABASE_URL must be a database on localhost.")
os.environ.update(APP_ENV="staging", STAGING_PASSWORD="Testing-12345", OFFLINE_MODE_SCHOOLS="all",
                  SESSION_SECRET="t" * 48)
sys.path.insert(0, ROOT)
subprocess.run([sys.executable, "seed_staging.py"], cwd=ROOT, check=True)

from fastapi.testclient import TestClient  # noqa: E402

import main  # noqa: E402
from shared import get_db_connection  # noqa: E402


def sql(query, args=()):
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(query, args)
            rows = cur.fetchall() if cur.description else []
            conn.commit()
    return rows


def login(who):
    client = TestClient(main.app, base_url="https://testserver")
    client.post("/api/v1/auth/login", data={"email": f"{who}@demo.test", "password": "Testing-12345"},
                follow_redirects=False)
    return client


@pytest.fixture(scope="module")
def ids():
    school = sql("SELECT id FROM schools")[0][0]
    grade, level = sql("SELECT grade_name, education_level FROM class_teachers")[0]
    return {"school": school, "grade": grade, "level": level,
            "area": sql("SELECT id FROM learning_areas WHERE education_level=%s ORDER BY name LIMIT 1", (level,))[0][0],
            "pupil": sql("SELECT id FROM students ORDER BY admission_number LIMIT 1")[0][0]}


def test_pages_open(ids):
    assert TestClient(main.app).get("/login").status_code == 200
    head = login("admin")
    for path in ("dashboard", "school-settings", "class-rosters", "grading-system", "class-teachers"):
        assert head.get(f"/admin/{path}/{ids['school']}").status_code == 200, path
    assert head.get("/refer").status_code == 200
    assert "Enter marks" in login("teacher").get("/help").text


def test_teacher_cannot_open_admin_pages(ids):
    assert login("teacher").get(f"/admin/dashboard/{ids['school']}", follow_redirects=False).status_code != 200


def test_old_page_does_not_overwrite_newer_mark(ids):
    sql("DELETE FROM student_scores")
    pupil, teacher = ids["pupil"], login("teacher")
    form = {"learning_area_id": ids["area"], "grade_name": ids["grade"], "education_level": ids["level"],
            "stream": "East", "out_of": "100", "was_out_of": "100"}
    url = f"/api/v1/scores/bulk-save/{ids['school']}"
    teacher.post(url, data={**form, f"score_{pupil}": "40", f"was_score_{pupil}": "", f"was_raw_{pupil}": ""},
                 follow_redirects=False)
    assert float(sql("SELECT raw_score FROM student_scores")[0][0]) == 40
    sql("UPDATE student_scores SET raw_score = 75")  # someone else corrects it
    teacher.post(url, data={**form, f"score_{pupil}": "40", f"was_score_{pupil}": "40", f"was_raw_{pupil}": "40"},
                 follow_redirects=False)
    assert float(sql("SELECT raw_score FROM student_scores")[0][0]) == 75


def test_offline_sync_reports_conflict(ids):
    sql("DELETE FROM student_scores")
    teacher = login("teacher")
    sheet = teacher.get("/offline/api/sheet", params={"grade_name": ids["grade"], "education_level": ids["level"],
                                                      "stream": "East", "learning_area_id": ids["area"]}).json()
    body = {k: sheet[k] for k in ("user_id", "grade_name", "education_level", "stream", "learning_area_id",
                                  "term", "year", "cycle")}
    body.update(out_of=100, changes=[{"id": ids["pupil"], "base": 10, "value": 55}])
    result = teacher.post("/offline/api/sync", json=body).json()["results"][str(ids["pupil"])]
    assert result["status"] == "conflict"


def test_error_page_offers_go_back(ids):
    page = login("admin").get("/no-such-page", headers={"Accept": "text/html"})
    assert page.status_code == 404 and "Go back to the page" in page.text
