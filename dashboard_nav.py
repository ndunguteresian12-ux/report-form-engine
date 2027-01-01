"""Compact admin dashboard header with a grouped menu at the top right.
Uses its own CSS, so it does not depend on the built Tailwind file."""
from shared import esc

PRIMARY = [("💰 Finance", "/finance/dashboard/{s}"), ("📅 Timetable", "/timetable/dashboard/{s}"),
           ("👥 Mass Registration", "/admin/students/mass-register/{s}"), ("💼 Bursar", "/admin/bursars/{s}"),
           ("🎁 Refer &amp; Earn", "/refer")]

GROUPS = [
    ("Learners", [("👥 Mass Registration", "/admin/students/mass-register/{s}"),
                  ("📋 Class Rosters", "/admin/class-rosters/{s}"),
                  ("🎓 Graduated Students", "/admin/graduated-students/{s}")]),
    ("Academics", [("📅 Timetable", "/timetable/dashboard/{s}"), ("📘 Schemes of Work", "/schemes/manage/{s}"),
                   ("🔍 Marks Supervision", "/admin/reports/marks-supervision/{s}")]),
    ("Communication", [("📢 Send Notification", "/admin/notifications/custom/{s}"),
                       ("💬 SMS Credit", "/admin/sms-wallet/{s}"), ("📰 Newsletter", "/admin/newsletter/{s}")]),
    ("Money and operations", [("💰 Finance", "/finance/dashboard/{s}"), ("💼 Bursar", "/admin/bursars/{s}"),
                              ("🧾 Payroll", "/payroll/{s}"), ("🏫 Operations", "/operations/{s}"),
                              ("💳 Subscription", "/billing/subscription/{s}"), ("🎁 Refer a School &amp; Earn", "/refer")]),
    ("Settings and account", [("⚙️ School Settings", "/admin/school-settings/{s}"),
                              ("👤 My Profile", "/staff/profile/{s}"), ("🚪 Log Out", "/logout")]),
]

SETUP = [("🏫 School Profile", "/admin/school/profile/{s}"), ("📊 Grading System", "/admin/grading-system/{s}"),
         ("🧑‍🏫 Class Teachers", "/admin/class-teachers/{s}"), ("🔐 Marks Permissions", "/admin/marks-permissions/{s}"),
         ("📋 Activity Log", "/admin/audit-log/{s}"), ("🔧 Fix Mistagged Marks", "/admin/fix-mistagged-marks/{s}")]

_CSS = """<style>
#elimu-nav-btn{display:none!important}
.eh-top{position:sticky;top:0;z-index:40;background:#1e1b4b;color:#fff;display:flex;align-items:center;gap:10px;flex-wrap:wrap;
padding:8px 16px;box-shadow:0 2px 8px rgba(0,0,0,.25);font:600 12px system-ui,sans-serif}
.eh-top .who{display:flex;align-items:center;gap:10px;min-width:0;flex:1 1 220px}
.eh-top .who img{max-height:40px;max-width:40px}.eh-top h1{font-size:14px;margin:0;line-height:1.25}
.eh-top small{display:block;color:#c7d2fe;font-weight:500;font-size:11px}
.eh-quick{display:flex;gap:6px;flex-wrap:wrap;order:2}
.eh-quick a{display:flex;align-items:center;justify-content:center;text-align:center;min-height:36px;padding:4px 11px;border-radius:10px;
color:#fff;background:rgba(255,255,255,.12);text-decoration:none}
.eh-quick a.paid{background:#059669}.eh-quick a.due{background:#e11d48}
#eh-open{order:3;min-height:40px;padding:0 14px;border-radius:10px;border:0;background:#fff;color:#1e1b4b;font:700 13px system-ui;cursor:pointer}
#eh-shade{position:fixed;inset:0;background:rgba(15,23,42,.45);z-index:100000}
#eh-menu{position:fixed;top:0;right:0;bottom:0;width:min(290px,85vw);overflow-y:auto;background:#fff;color:#1e293b;z-index:100001;
padding:12px 12px 90px;font:600 14px system-ui,sans-serif;box-shadow:-4px 0 24px rgba(0,0,0,.2)}
#eh-menu h2{font-size:11px;text-transform:uppercase;letter-spacing:.06em;color:#64748b;margin:14px 8px 4px}
#eh-menu a{display:block;padding:11px 10px;border-radius:10px;color:#334155;text-decoration:none}#eh-menu a:hover{background:#f1f5f9}
#eh-close{float:right;border:0;background:none;font-size:26px;cursor:pointer;color:#64748b}
#eh-shade[hidden],#eh-menu[hidden]{display:none}
@media (max-width:760px){.eh-top{position:static}.eh-top .who{flex:1 1 0}#eh-open{order:1}
.eh-quick{order:2;width:100%;display:grid;grid-template-columns:repeat(3,minmax(0,1fr))}.eh-quick a{padding:4px;font-size:11px}}
@media print{.eh-quick,#eh-open,#eh-menu,#eh-shade{display:none!important}}
</style>"""

_JS = """<script>(function(){
var open=document.getElementById('eh-open'),menu=document.getElementById('eh-menu'),shade=document.getElementById('eh-shade');
function show(on){menu.hidden=shade.hidden=!on;open.setAttribute('aria-expanded',on);(on?document.getElementById('eh-close'):open).focus()}
open.onclick=function(){show(true)};shade.onclick=document.getElementById('eh-close').onclick=function(){show(false)};
document.addEventListener('keydown',function(e){if(e.key==='Escape'&&!menu.hidden)show(false)});
})();</script>"""


def _links(items, school_id):
    return "".join(f'<a href="{url.format(s=school_id)}">{label}</a>' for label, url in items)


def dashboard_header(school_id, school, logo_html, admin_name, term, cycle, sub_text, sub_state):
    """sub_state: 'paid', 'due' or '' (billing not enforced)."""
    welcome = f' · Welcome, {esc(admin_name.split()[0])}' if admin_name and admin_name.split() else ""
    menu = "".join(f"<h2>{title}</h2>{_links(items, school_id)}" for title, items in GROUPS)
    return (f'{_CSS}<header class="eh-top"><div class="who">{logo_html}<div><h1>{esc(school["name"])}</h1>'
            f'<small>{esc(term)} · {esc(cycle)}{welcome}</small></div></div>'
            f'<nav class="eh-quick" aria-label="Quick actions">'
            f'<a class="{sub_state}" href="/billing/subscription/{school_id}">{sub_text}</a>'
            f'{_links(PRIMARY, school_id)}</nav>'
            '<button type="button" id="eh-open" aria-expanded="false" aria-controls="eh-menu">☰ Menu</button></header>'
            '<div id="eh-shade" hidden></div><nav id="eh-menu" aria-label="All tools" hidden>'
            f'<button type="button" id="eh-close" aria-label="Close menu">×</button>{menu}</nav>{_JS}')


def setup_links(school_id):
    """Shown at the top of School Settings."""
    cards = "".join(f'<a href="{url.format(s=school_id)}" style="padding:12px;border:1px solid #cbd5e1;border-radius:12px;'
                    f'background:#fff;color:#1e293b;font:600 13px system-ui;text-decoration:none">{label}</a>'
                    for label, url in SETUP)
    return f'<div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:8px;margin:12px 0">{cards}</div>'
