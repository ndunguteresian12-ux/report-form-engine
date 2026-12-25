"""
landing_page.py — the public introduction page shown at https://elimuhub.net/

Visitors see what Elimu Hub is, then choose "Log in" or "Create account"
(school registration). Self-contained: no external scripts, fonts or images,
so it loads fast on mobile data. Pure presentation: it never touches the
database and shows no real school data (the dashboard picture is a labelled
illustration).
"""
import json
from html import escape
from math import pi

# --- Public contact details (change them here) ---
CONTACT_EMAIL = "support@elimuhub.net"
CONTACT_PHONES = [            # (shown on the page, number for the tap-to-call link)
    ("0728 850 004", "+254728850004"),
    ("0756 831 022", "+254756831022"),
]

_FEATURES = [
    ("Marks &amp; CBC grading",
     "Enter marks by class and subject. Performance levels (EE, ME, AE, BE) come from your school's own grading bands.",
     '<path d="M4 19V5m0 14h16M8 15l3-4 3 2 4-6"/>'),
    ("Report forms",
     "Produce a report form for every learner, ready to print, straight from the marks already entered.",
     '<path d="M7 3h8l4 4v14H7zM15 3v4h4M10 12h6M10 16h6"/>'),
    ("Reports &amp; analysis",
     "Merit lists, subject analysis and grade distribution, with clear bar and pie charts for each class.",
     '<path d="M12 3v9h9A9 9 0 1 1 12 3zM15 3.5A9 9 0 0 1 20.5 9H15z"/>'),
    ("Fees &amp; finance",
     "Keep track of fee payments and balances for every learner in one place.",
     '<path d="M3 7h18v12H3zM3 11h18M7 15h3"/>'),
    ("Timetables",
     "Build and share class and teacher timetables without clashes or spreadsheets.",
     '<path d="M4 5h16v15H4zM4 10h16M9 5v15M15 10v10"/>'),
    ("Schemes of work",
     "Prepare and download schemes of work for your classes, matched to the CBC.",
     '<path d="M5 4h11a3 3 0 0 1 3 3v13H8a3 3 0 0 1-3-3zM8 8h7M8 12h7"/>'),
    ("SMS to parents &amp; staff",
     "Send notices straight to guardians and staff by SMS, and top up your school's SMS credit when you need it.",
     '<path d="M4 5h16v11H9l-5 4zM8 10h8"/>'),
    ("Senior School ready",
     "From ECDE through Junior School to Senior School (Grades 10 to 12), all in the same system.",
     '<path d="M3 9l9-5 9 5-9 5zM7 11.5V16c0 1.5 2.2 3 5 3s5-1.5 5-3v-4.5"/>'),
]

_STEPS = [
    ("Register your school", "Create your account and verify your email to activate your school."),
    ("Set up in minutes", "Add your classes, staff and learners."),
    ("Start working", "Enter marks, send notices and generate report forms."),
]


def _dashboard_illustration() -> str:
    """A small, clearly labelled sample of the dashboard charts (static SVG)."""
    groups = [[62, 67, 72], [58, 62, 66], [55, 59, 63], [50, 54, 58]]
    colors = ["#c7d2fe", "#818cf8", "#4338ca"]
    base_y, top_y, bar_w, gap, x0 = 128, 28, 15, 3, 26
    bars = ""
    for gi, g in enumerate(groups):
        gx = x0 + gi * 66
        for bi, v in enumerate(g):
            h = (base_y - top_y) * v / 100
            bars += (f'<rect x="{gx + bi * (bar_w + gap)}" y="{base_y - h:.1f}" width="{bar_w}" height="{h:.1f}" '
                     f'rx="4" fill="{colors[bi]}"/>')
    grid = "".join(
        f'<line x1="20" x2="290" y1="{base_y - (base_y - top_y) * t / 100:.1f}" y2="{base_y - (base_y - top_y) * t / 100:.1f}" '
        f'stroke="#e2e8f0" stroke-width="1"/>' for t in (0, 50, 100))

    # Donut: shares of marks by performance level
    shares = [("#10b981", 14), ("#3b82f6", 43), ("#f59e0b", 33), ("#ef4444", 10)]
    r, c = 40, 2 * pi * 40
    ring, offset = "", 0.0
    for color, pct in shares:
        seg = c * pct / 100
        ring += (f'<circle cx="60" cy="60" r="{r}" fill="none" stroke="{color}" stroke-width="16" '
                 f'stroke-dasharray="{seg - 2:.2f} {c - seg + 2:.2f}" stroke-dashoffset="{-offset:.2f}" '
                 f'transform="rotate(-90 60 60)"/>')
        offset += seg

    return f"""
    <figure class="mock" aria-label="Illustration of the Elimu Hub dashboard charts, using sample data">
        <div class="mock-top"><span class="dot"></span><span class="dot"></span><span class="dot"></span>
            <span class="mock-tag">Sample data</span></div>
        <div class="mock-body">
            <div class="mock-card">
                <b>Performance by level</b>
                <svg viewBox="0 0 300 150" role="img" aria-hidden="true">{grid}{bars}</svg>
                <div class="legend"><i style="background:#c7d2fe"></i>Opener <i style="background:#818cf8"></i>Midterm
                    <i style="background:#4338ca"></i>End Term</div>
            </div>
            <div class="mock-card">
                <b>Performance levels</b>
                <svg viewBox="0 0 120 120" role="img" aria-hidden="true">{ring}</svg>
                <div class="legend"><i style="background:#10b981"></i>EE <i style="background:#3b82f6"></i>ME
                    <i style="background:#f59e0b"></i>AE <i style="background:#ef4444"></i>BE</div>
            </div>
        </div>
    </figure>
    """


_CSS = """
*{box-sizing:border-box;margin:0;padding:0}
html{scroll-behavior:smooth}
body{font-family:system-ui,-apple-system,'Segoe UI',Roboto,sans-serif;color:#0f172a;background:#f8fafc;line-height:1.55;-webkit-font-smoothing:antialiased}
a{color:inherit;text-decoration:none}
.wrap{max-width:1120px;margin:0 auto;padding:0 20px}
:focus-visible{outline:3px solid #34d399;outline-offset:3px;border-radius:8px}

/* buttons */
.btn{display:inline-flex;align-items:center;justify-content:center;gap:8px;padding:13px 24px;border-radius:12px;font-weight:800;font-size:15px;border:2px solid transparent;transition:transform .15s,background .15s,border-color .15s;cursor:pointer;white-space:nowrap}
.btn:hover{transform:translateY(-1px)}
.btn-primary{background:#047857;color:#fff;box-shadow:0 8px 24px -8px rgba(4,120,87,.7)}
.btn-primary:hover{background:#065f46}
.btn-ghost{background:rgba(255,255,255,.06);color:#fff;border-color:rgba(255,255,255,.35)}
.btn-ghost:hover{background:rgba(255,255,255,.14);border-color:#fff}
.btn-sm{padding:9px 16px;font-size:13.5px;border-radius:10px}

/* hero */
.hero{background:radial-gradient(900px 480px at 85% -10%,rgba(16,185,129,.28),transparent 60%),radial-gradient(700px 420px at -10% 110%,rgba(79,70,229,.25),transparent 60%),#0b1220;color:#fff;padding-bottom:84px}
.nav{display:flex;align-items:center;justify-content:space-between;padding:20px 0}
.brand{display:flex;align-items:center;gap:10px;font-weight:900;font-size:19px;letter-spacing:-.01em}
.brand img{width:36px;height:36px;border-radius:10px}
.nav-actions{display:flex;gap:10px;align-items:center}
.hero-grid{display:grid;grid-template-columns:1.05fr .95fr;gap:48px;align-items:center;padding-top:44px}
.pill{display:inline-block;font-size:12.5px;font-weight:800;letter-spacing:.04em;text-transform:uppercase;color:#6ee7b7;background:rgba(16,185,129,.14);border:1px solid rgba(110,231,183,.35);padding:6px 12px;border-radius:999px;margin-bottom:18px}
h1{font-size:clamp(34px,5.2vw,56px);line-height:1.06;font-weight:900;letter-spacing:-.03em}
h1 em{font-style:normal;color:#6ee7b7}
.lead{margin-top:18px;font-size:clamp(16px,2vw,19px);color:#cbd5e1;max-width:34em}
.cta{display:flex;flex-wrap:wrap;gap:12px;margin-top:30px}
.fineprint{margin-top:14px;font-size:13px;color:#94a3b8}

/* illustration */
.mock{background:#fff;border-radius:20px;box-shadow:0 30px 70px -20px rgba(0,0,0,.65);overflow:hidden;color:#0f172a;transform:rotate(1deg)}
.mock-top{display:flex;align-items:center;gap:6px;padding:12px 16px;background:#f1f5f9;border-bottom:1px solid #e2e8f0}
.dot{width:10px;height:10px;border-radius:50%;background:#cbd5e1}
.mock-tag{margin-left:auto;font-size:11px;font-weight:800;color:#475569;background:#e2e8f0;padding:3px 9px;border-radius:999px}
.mock-body{display:grid;grid-template-columns:1.5fr 1fr;gap:12px;padding:14px}
.mock-card{border:1px solid #e2e8f0;border-radius:14px;padding:12px}
.mock-card b{font-size:12px;color:#334155}
.mock-card svg{display:block;width:100%;height:auto;margin:6px 0}
.legend{font-size:10.5px;font-weight:700;color:#64748b;display:flex;flex-wrap:wrap;gap:4px 8px;align-items:center}
.legend i{display:inline-block;width:9px;height:9px;border-radius:3px;margin-right:-2px}

/* sections */
section{padding:72px 0}
.eyebrow{font-size:12.5px;font-weight:800;letter-spacing:.08em;text-transform:uppercase;color:#047857}
h2{font-size:clamp(26px,3.6vw,38px);line-height:1.15;font-weight:900;letter-spacing:-.02em;margin-top:8px}
.sub{margin-top:12px;color:#475569;max-width:40em;font-size:17px}
.features{display:grid;grid-template-columns:repeat(4,1fr);gap:16px;margin-top:38px}
.card{background:#fff;border:1px solid #e2e8f0;border-radius:18px;padding:22px;transition:transform .2s,box-shadow .2s,border-color .2s}
.card:hover{transform:translateY(-3px);box-shadow:0 18px 40px -22px rgba(15,23,42,.35);border-color:#a7f3d0}
.icon{width:44px;height:44px;border-radius:12px;background:#ecfdf5;color:#047857;display:grid;place-items:center;margin-bottom:14px}
.icon svg{width:22px;height:22px;fill:none;stroke:currentColor;stroke-width:1.8;stroke-linecap:round;stroke-linejoin:round}
.card h3{font-size:16.5px;font-weight:800}
.card p{margin-top:6px;font-size:14.5px;color:#475569}

.band{background:#fff;border-top:1px solid #e2e8f0;border-bottom:1px solid #e2e8f0}
.steps{display:grid;grid-template-columns:repeat(3,1fr);gap:20px;margin-top:36px;counter-reset:s}
.step{position:relative;padding:24px;border-radius:18px;background:#f8fafc;border:1px solid #e2e8f0}
.step::before{counter-increment:s;content:counter(s);display:grid;place-items:center;width:34px;height:34px;border-radius:50%;background:#047857;color:#fff;font-weight:900;margin-bottom:12px}
.step h3{font-size:17px;font-weight:800}
.step p{margin-top:4px;color:#475569;font-size:15px}

.roles{display:grid;grid-template-columns:1fr 1fr;gap:20px;margin-top:36px}
.role{background:#0b1220;color:#e2e8f0;border-radius:20px;padding:28px}
.role h3{color:#fff;font-size:20px;font-weight:900}
.role ul{margin-top:14px;list-style:none;display:grid;gap:10px}
.role li{padding-left:28px;position:relative;font-size:15px}
.role li::before{content:"";position:absolute;left:0;top:6px;width:16px;height:16px;border-radius:50%;background:#10b981 url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 16 16'%3E%3Cpath d='M4.5 8.5l2.3 2.3 4.7-5' fill='none' stroke='white' stroke-width='2' stroke-linecap='round' stroke-linejoin='round'/%3E%3C/svg%3E") center/16px no-repeat}

.contact{display:grid;grid-template-columns:1fr 1fr;gap:16px;margin-top:34px}
.contact .card{display:flex;gap:16px;align-items:flex-start}
.contact .card>div:last-child{min-width:0}
.contact .icon{flex:none;margin:0}
.contact h3{margin-bottom:6px}
.contact a.big{display:block;overflow-wrap:anywhere;font-size:20px;font-weight:900;letter-spacing:-.01em;color:#0f172a;padding:2px 0}
.contact a.big:hover{color:#047857}
.contact .note{margin-top:6px;font-size:13.5px;color:#64748b}
.final{background:linear-gradient(135deg,#065f46,#0f766e);color:#fff;text-align:center;border-radius:28px;padding:56px 24px;margin:0 0 72px}
.final h2{color:#fff}
.final p{margin:12px auto 0;max-width:34em;color:#d1fae5;font-size:17px}
.final .cta{justify-content:center}
.final .btn-primary{background:#fff;color:#065f46;box-shadow:none}
.final .btn-primary:hover{background:#ecfdf5}

footer{border-top:1px solid #e2e8f0;padding:28px 0 40px;color:#64748b;font-size:13.5px}
.foot{display:flex;flex-wrap:wrap;gap:12px 28px;align-items:center;justify-content:space-between}
.foot a{font-weight:700;color:#334155}
.foot a:hover{color:#047857}

@media (max-width:980px){
  .features{grid-template-columns:repeat(2,1fr)}
  .contact{grid-template-columns:1fr 1fr}
  .hero-grid{grid-template-columns:1fr;gap:36px}
  .mock{transform:none;max-width:560px}
}
@media (max-width:640px){
  section{padding:52px 0}
  .hero{padding-bottom:56px}
  .features,.steps,.roles,.contact{grid-template-columns:1fr}
  .btn{width:100%}
  .nav-actions .btn{width:auto}
  .brand span{font-size:17px}
  .contact a.big{font-size:18px}
  .mock-body{grid-template-columns:1fr}
}
@media (max-width:400px){
  .nav-create{display:none}  /* the hero shows both buttons right below */
}
@media (prefers-reduced-motion:reduce){*{transition:none!important;scroll-behavior:auto!important}}

/* refined, calmer look */
body{background:#fff;color:#16243a}
h1,h2{font-family:Cambria,Georgia,'Times New Roman',serif;font-weight:700;letter-spacing:-.01em}
.hero{background:#12233f;padding-bottom:72px}
h1{font-size:clamp(32px,4.4vw,48px);line-height:1.15}
.btn{border-radius:6px;font-weight:700;transition:background .15s}
.btn:hover{transform:none}
.btn-sm{border-radius:6px}
.btn-primary{background:#0b6b4f;box-shadow:none}
.mock{transform:none;border-radius:8px;box-shadow:0 16px 40px -20px rgba(0,0,0,.5)}
.mock-card,.role{border-radius:8px}
.role{background:#12233f}
section{padding:64px 0}
h2{margin-top:0}
.features{grid-template-columns:repeat(2,1fr);gap:0 48px}
.card{background:none;border:0;border-top:1px solid #d9dfe7;border-radius:0;padding:22px 0;display:grid;grid-template-columns:40px 1fr;column-gap:14px;align-content:start}
.card:hover{transform:none;box-shadow:none;border-color:#d9dfe7}
.icon{grid-row:span 2;width:40px;height:40px;border-radius:6px;background:#eef3f8;color:#12233f;margin:0}
.band{background:#f4f6f8}
.step{background:#fff;border-radius:8px}
@media (max-width:720px){.features{grid-template-columns:1fr}}
"""


def render_landing_page(site_base_url: str, icon_uri: str, pwa_head: str = "") -> str:
    site = escape(site_base_url.rstrip("/"), quote=True)
    title = "Elimu Hub | School Management System for Kenyan CBC Schools"
    desc = ("Elimu Hub helps Kenyan CBC schools manage marks, report forms, fees, timetables and schemes of work "
            "in one place. Log in or register your school.")
    cards = "".join(
        f'<div class="card"><div class="icon"><svg viewBox="0 0 24 24" aria-hidden="true">{svg}</svg></div>'
        f'<h3>{name}</h3><p>{text}</p></div>' for name, text, svg in _FEATURES)
    phone_links = "".join(f'<a class="big" href="tel:{escape(tel, quote=True)}">{escape(label)}</a>' for label, tel in CONTACT_PHONES)
    footer_phones = " &nbsp;&middot;&nbsp; ".join(f'<a href="tel:{escape(tel, quote=True)}">{escape(label)}</a>' for label, tel in CONTACT_PHONES)
    org_json = json.dumps({
        "@context": "https://schema.org", "@type": "Organization", "name": "Elimu Hub",
        "legalName": "Coredesk Technologies", "url": site_base_url.rstrip("/") + "/",
        "email": CONTACT_EMAIL,
        "contactPoint": [{"@type": "ContactPoint", "contactType": "customer support", "email": CONTACT_EMAIL,
                          "telephone": tel, "areaServed": "KE", "availableLanguage": ["en", "sw"]}
                         for _, tel in CONTACT_PHONES],
    }).replace("<", "\\u003c")
    steps = "".join(f'<div class="step"><h3>{escape(n)}</h3><p>{escape(t)}</p></div>' for n, t in _STEPS)

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<meta name="description" content="{escape(desc, quote=True)}">
<link rel="canonical" href="{site}/">
<meta property="og:type" content="website">
<meta property="og:site_name" content="Elimu Hub">
<meta property="og:title" content="{title}">
<meta property="og:description" content="{escape(desc, quote=True)}">
<meta property="og:url" content="{site}/">
<meta property="og:image" content="{site}/static/icon-192.png">
<meta name="twitter:card" content="summary">
<link rel="icon" href="{icon_uri}">
<script>
/* The installed phone app opens straight to the login screen, not this page. */
if (window.matchMedia('(display-mode: standalone)').matches || window.navigator.standalone === true) {{
    window.location.replace('/login');
}}
</script>
{pwa_head}
<script type="application/ld+json">{org_json}</script>
<style>{_CSS}</style>
</head>
<body>
<header class="hero">
  <div class="wrap">
    <nav class="nav" aria-label="Main">
      <a class="brand" href="/" aria-label="Elimu Hub home"><img src="{icon_uri}" alt=""><span>Elimu Hub</span></a>
      <div class="nav-actions">
        <a class="btn btn-ghost btn-sm" href="/login">Log in</a>
        <a class="btn btn-primary btn-sm nav-create" href="/register">Create account</a>
      </div>
    </nav>
    <div class="hero-grid">
      <div>
        <h1>School management for Kenyan CBC schools</h1>
        <p class="lead">Elimu Hub helps your school enter marks, produce report forms, track fees, build timetables and prepare schemes of work, without the paperwork.</p>
        <div class="cta">
          <a class="btn btn-primary" href="/login">Log in</a>
          <a class="btn btn-ghost" href="/register">Create your school account</a>
        </div>
        <p class="fineprint">New school? Registration starts with a quick email verification.</p>
      </div>
      {_dashboard_illustration()}
    </div>
  </div>
</header>

<main>
<section id="features">
  <div class="wrap">
    <h2>Everything a CBC school does every term</h2>
    <p class="sub">One system for the work that fills your term, from the first marks of Opener to the last report form of End Term.</p>
    <div class="features">{cards}</div>
  </div>
</section>

<section class="band" id="how">
  <div class="wrap">
    <h2>Up and running in three steps</h2>
    <div class="steps">{steps}</div>
  </div>
</section>

<section id="who">
  <div class="wrap">
    <h2>The right tools for each person</h2>
    <div class="roles">
      <div class="role">
        <h3>For school leaders</h3>
        <ul>
          <li>See how every class and subject is performing</li>
          <li>Manage staff accounts and class teachers</li>
          <li>Run merit lists, subject analysis and grade distribution</li>
          <li>Look after your subscription and SMS credit</li>
        </ul>
      </div>
      <div class="role">
        <h3>For teachers</h3>
        <ul>
          <li>Enter marks quickly for your own classes and subjects</li>
          <li>See how your learners are doing across the term</li>
          <li>Prepare and download schemes of work</li>
          <li>Keep one simple login for everything</li>
        </ul>
      </div>
    </div>
  </div>
</section>

<section id="contact">
  <div class="wrap">
    <h2>Questions? We are happy to help</h2>
    <p class="sub">Talk to us about registering your school, getting your staff started, or anything you would like to know about Elimu Hub.</p>
    <div class="contact">
      <div class="card">
        <div class="icon"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M5 4h4l2 5-2.5 1.5a11 11 0 0 0 5 5L15 13l5 2v4a2 2 0 0 1-2 2A16 16 0 0 1 3 6a2 2 0 0 1 2-2z"/></svg></div>
        <div><h3>Call us</h3>{phone_links}<p class="note">Tap a number to call from your phone.</p></div>
      </div>
      <div class="card">
        <div class="icon"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M3 6h18v12H3zM3 7l9 7 9-7"/></svg></div>
        <div><h3>Email us</h3><a class="big" href="mailto:{escape(CONTACT_EMAIL, quote=True)}">{escape(CONTACT_EMAIL)}</a><p class="note">Prefer to write? Send us a message.</p></div>
      </div>
    </div>
  </div>
</section>

<div class="wrap">
  <div class="final">
    <h2>Ready to bring your school onto Elimu Hub?</h2>
    <p>Log in to carry on where you left off, or register your school to get started.</p>
    <div class="cta">
      <a class="btn btn-primary" href="/login">Log in</a>
      <a class="btn btn-ghost" href="/register">Create your school account</a>
    </div>
  </div>
</div>
</main>

<footer>
  <div class="wrap foot">
    <span>&copy; Elimu Hub &middot; a product of Coredesk Technologies<br>
      <a href="mailto:{escape(CONTACT_EMAIL, quote=True)}">{escape(CONTACT_EMAIL)}</a> &nbsp;&middot;&nbsp; {footer_phones}</span>
    <span><a href="/terms">Terms and conditions</a> &nbsp;&middot;&nbsp; <a href="/login">Log in</a> &nbsp;&middot;&nbsp; <a href="/register">Create account</a></span>
  </div>
</footer>
</body>
</html>
"""
