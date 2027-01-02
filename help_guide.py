"""Step-by-step guide at /help, filtered by the reader's role, with search.
Keep the wording in step with the button labels on screen."""
from urllib.parse import unquote

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from shared import esc, get_current_session_user

router = APIRouter()
HEAD, TEACH, MONEY = ("admin", "admin_pro", "superadmin"), ("admin", "admin_pro", "superadmin", "staff"), ("bursar",)

# (id, who sees it, title, page paths it helps with, steps, tip)
TOPICS = [
 ("start", HEAD, "Start here: set up a new school", ["/admin/dashboard", "/admin-pro"], [
  "Open <b>☰ Menu → School Settings → School Profile</b>. Fill in the school details and press <b>Save Changes</b>. Upload the Head of Institution's signature.",
  "On the dashboard, tap <b>ADD LOGO</b> at the top left and upload the school logo.",
  "Set the year, term and exam phase (see <i>Set the term and exam phase</i>).",
  "Add your teachers (see <i>Add a staff member</i>).",
  "Register learners (see <i>Register learners</i>).",
  "Choose class teachers and assign subject teachers. Teachers only see classes they are assigned to.",
 ], "Do these in order. Each step depends on the ones before it."),
 ("term", HEAD, "Set the term and exam phase", ["/admin/school-settings"], [
  "Open <b>☰ Menu → School Settings</b>.",
  "Choose the <b>Active Year</b>, <b>Academic Term</b> and <b>Assessment Phase</b>.",
  "Optionally set a <b>Marks Entry Deadline</b>. After it, teachers cannot enter marks.",
  "Press <b>Commit Engine Settings</b>.",
  "If levels sit different exams, use <b>Per-Level Exam Cycles</b>, then <b>Save Per-Level Cycles</b>.",
 ], "Every mark is filed under the term and phase set here. Check them before each exam."),
 ("staff", HEAD, "Add a staff member", ["/staff/register-panel", "/admin/staff"], [
  "On the dashboard, find <b>Staff</b> and press <b>+ Add</b>.",
  "Enter the full name, TSC number, phone, email and an initial password.",
  "Press <b>Create Account</b>, then give the teacher their email and password privately.",
 ], "For someone who has left, use <b>Deactivate</b> rather than Delete."),
 ("learners", HEAD, "Register learners", ["/admin/students", "/admin/class-rosters"], [
  "Press <b>Mass Registration</b> in the header.",
  "Choose the class and stream, then type one learner per row. Use <b>Add 10 rows</b> for more.",
  "Press <b>Register learners</b>.",
  "To correct a learner, open <b>☰ Menu → Class Rosters</b>, choose the class and press <b>Edit</b>.",
 ], "Check the admission numbers before registering."),
 ("teachers", HEAD, "Assign class and subject teachers", ["/admin/class-teachers", "/timetable/assignments"], [
  "Class teacher: <b>☰ Menu → School Settings → Class Teachers</b>, choose a teacher for each class and press <b>Save</b>.",
  "Subject teachers: open <b>Timetable</b>, choose <b>Teachers</b> on the class, pick a teacher for each subject and press <b>Save Assignments</b>.",
 ], "If a teacher says a class or subject is missing, check these two places first."),
 ("marks", TEACH, "Enter marks", ["/staff/bulk-entry", "/staff/dashboard"], [
  "Open your class from the dashboard (<b>Bulk Entry</b> on a class card).",
  "Choose the <b>Target Learning Subject</b> and check the <b>Evaluation Phase</b>.",
  "Set <b>This exam is out of</b> (for example 50). Type raw marks; the system converts them.",
  "Press <b>Batch Commit Class Sheet</b> and wait for the confirmation.",
  "If you are told a mark was changed by someone else, compare the two before entering yours again.",
 ], "Leave a learner blank if they did not sit the exam."),
 ("offline", TEACH, "Enter marks with poor or no network", ["/offline"], [
  "While you have network, log in and open <b>Enter marks offline</b> at the bottom of the marks page.",
  "Download the class sheet for your subject.",
  "Type the marks. They stay on your phone.",
  "When network returns, press <b>Send marks</b> and check for any that need attention.",
 ], "Available only if your school has offline entry switched on. Do not clear browser data before sending."),
 ("documents", TEACH, "Download, send or print your documents", ["/schemes"], [
  "Open a scheme of work, lesson plan, record of work or lesson note.",
  "Press <b>Download PDF</b> to keep a copy on your phone.",
  "Press <b>Send</b> to share it by WhatsApp, email or another app.",
  "Press <b>Print</b> if your phone or computer is connected to a printer.",
 ], "Save your changes before downloading, or they will not be in the PDF."),
 ("permissions", HEAD, "Decide who can change saved marks", ["/admin/marks-permissions"], [
  "Open <b>☰ Menu → School Settings → Marks Permissions</b>.",
  "Choose who may change saved marks and whether staff may print reports, then press <b>Save</b>.",
 ], "Give editing rights to as few people as practical."),
 ("grading", HEAD, "Set the grading system", ["/admin/grading-system"], [
  "Open <b>☰ Menu → School Settings → Grading System</b>.",
  "Adjust the bands, or use <b>+ Add another band</b>.",
  "Press <b>Save Grading System</b>.",
 ], "Agree the bands before printing reports."),
 ("reports", HEAD, "Print report forms and analysis", ["/admin/reports", "/api/v1/reports"], [
  "Find the class card on the dashboard.",
  "<b>Bulk Print</b> gives report forms for the class. <b>Merit List</b> ranks learners.",
  "<b>Subj. Analysis</b>, <b>Grade Distribution</b> and <b>Top 10</b> show performance.",
  "<b>Send Reports</b> sends progress messages to parents.",
 ], "Check a few report forms on screen before printing the whole class."),
 ("timetable", HEAD, "Build the timetable", ["/timetable"], [
  "Assign subject teachers first (see <i>Assign class and subject teachers</i>).",
  "Open <b>Timetable</b> and press <b>Test &amp; Generate Level</b> or <b>Test &amp; Generate WHOLE SCHOOL</b>.",
  "Open a class to adjust single lessons, then print.",
 ], "Generating the whole school together helps avoid teacher clashes."),
 ("messages", HEAD, "Send a notification", ["/admin/notifications", "/admin/sms-wallet"], [
  "Open <b>☰ Menu → Send Notification</b>.", "Choose the <b>Audience</b>, write the <b>Message</b> and press <b>Send</b>.",
  "For SMS, check <b>☰ Menu → SMS Credit</b> first.",
 ], "Read the message once more before sending. A sent SMS cannot be recalled."),
 ("bursar", HEAD, "Add a bursar", ["/admin/bursars"], [
  "Press <b>Bursar</b> in the header.", "Under <b>Add a bursar</b>, fill in the details and press <b>Create bursar</b>.",
 ], "A bursar can only use the finance and payroll areas."),
 ("money", MONEY, "Bursar: what you can do", ["/finance", "/payroll"], [
  "Your account opens the finance and payroll areas only.", "Record each payment against the correct learner.",
  "Log out when you leave a shared computer.",
 ], "Ask the school administrator for anything outside finance."),
 ("advance", HEAD, "Move classes up at the start of a year", [], [
  "Confirm last year's marks and reports are complete.",
  "Open <b>☰ Menu → School Settings → Advance All Classes</b> and read the warning.",
  "Confirm only once.",
 ], "This can be done once a year. Do not do it just to try it."),
 ("login", TEACH + MONEY, "Password and login problems", ["/login"], [
  "On the login page use the forgot-password link.", "If no email arrives, ask your school administrator.",
  "On a shared phone or computer, always log out.",
 ], "Never share your password."),
]


def topic_for(path: str):
    for topic in TOPICS:
        if any(path.startswith(p) for p in topic[3]):
            return topic[0]
    return ""


@router.get("/help", response_class=HTMLResponse)
def help_page(request: Request, page: str = ""):
    user = get_current_session_user(request)
    if not user:
        return RedirectResponse("/login", status_code=303)
    open_id, items = topic_for(unquote(page)), []
    for key, roles, title, _paths, steps, tip in TOPICS:
        if user["role"] not in roles:
            continue
        lines = "".join(f"<li>{s}</li>" for s in steps)
        items.append(f'<details id="{key}"{" open" if key == open_id else ""}><summary>{esc(title)}</summary>'
                     f'<ol>{lines}</ol><p class="tip">💡 {tip}</p></details>')
    return HTMLResponse(f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Elimu Hub | Guide</title>
<style>body{{font:15px/1.6 system-ui,sans-serif;max-width:680px;margin:0 auto;padding:16px 14px 110px;background:#f8fafc;color:#0f172a}}
input{{width:100%;box-sizing:border-box;font:inherit;padding:12px;border:1px solid #94a3b8;border-radius:10px}}
details{{background:#fff;border:1px solid #cbd5e1;border-radius:12px;margin:10px 0;padding:0 14px}}
summary{{font-weight:700;padding:13px 0;cursor:pointer}}li{{margin:8px 0}}.tip{{background:#eef2ff;border-radius:8px;padding:10px}}
a{{color:#4338ca}}</style></head><body>
<p><a href="javascript:history.back()">← Back</a></p><h1>How to use Elimu Hub</h1>
<input type="search" id="find" placeholder="Search, e.g. marks, report, password" aria-label="Search the guide">
<p id="none" hidden>Nothing matched. Try a shorter word.</p>{"".join(items)}
<script>var find=document.getElementById('find');find.oninput=function(){{var t=find.value.trim().toLowerCase(),n=0;
document.querySelectorAll('details').forEach(function(d){{var hit=d.textContent.toLowerCase().indexOf(t)>-1;d.hidden=!hit;d.open=!!t&&hit;if(hit)n++}});
document.getElementById('none').hidden=n>0}};</script></body></html>""")
