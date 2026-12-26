"""Shared look for the portals. Presentation only: no data, routes or forms change."""

_STAFF = """<style>
:root{--navy:#12233f;--green:#0b6b4f;--line:#e3e8ef}
body{background:#f4f6f9!important;font-family:system-ui,-apple-system,"Segoe UI",sans-serif}
header{background:var(--navy)!important;flex-wrap:wrap;gap:12px;padding-left:clamp(14px,3vw,32px)!important;padding-right:clamp(14px,3vw,32px)!important}
header>div:last-child{flex-wrap:wrap}
header a[href]:not([href^="/billing"]){background:rgba(255,255,255,.09)!important;color:#fff!important;border:1px solid rgba(255,255,255,.18)!important;border-radius:8px!important;transition:background .15s}
header a[href]:not([href^="/billing"]):hover{background:rgba(255,255,255,.2)!important}
#classes>*{border-radius:10px!important;border-color:var(--line)!important;transition:box-shadow .2s,transform .2s;animation:rise .3s ease both}
#classes>*:hover{transform:translateY(-2px);box-shadow:0 10px 24px -14px rgba(18,35,63,.45)}
.eh-tools{display:flex;flex-wrap:wrap;gap:10px;justify-content:space-between;align-items:center;margin-bottom:12px}
.eh-tools strong{font-size:22px;color:var(--navy)}
.eh-tools input{border:1px solid var(--line);border-radius:8px;padding:10px 14px;background:#fff;min-width:min(280px,100%)}
a:focus-visible,button:focus-visible,input:focus-visible{outline:3px solid var(--green)!important;outline-offset:2px}
@keyframes rise{from{opacity:0;transform:translateY(8px)}}
@media (prefers-reduced-motion:reduce){*{animation:none!important;transition:none!important}}
@media print{.eh-tools{display:none}}
</style>
<script>
document.addEventListener('DOMContentLoaded',()=>{
  const grid=document.getElementById('classes'); if(!grid) return;
  const h=new Date().getHours(), bar=document.createElement('div'); bar.className='eh-tools';
  bar.innerHTML='<strong></strong><input type="search" placeholder="Find a class (press /)" aria-label="Find a class">';
  bar.firstChild.textContent=h<12?'Good morning':h<17?'Good afternoon':'Good evening';
  grid.before(bar);
  const box=bar.lastChild;
  box.addEventListener('input',()=>{for(const c of grid.children)
    c.style.display=c.textContent.toLowerCase().includes(box.value.toLowerCase())?'':'none'});
  document.addEventListener('keydown',e=>{
    if(e.key==='/'&&!/INPUT|TEXTAREA|SELECT/.test(document.activeElement.tagName)){e.preventDefault();box.focus()}});
});
</script>"""


# Headings are only recoloured where they sit on a light background.
_STAFF_HEADINGS = "<style>h2{text-transform:none!important;letter-spacing:0!important;font-size:16px!important;color:#12233f!important}</style>"

# The admin sidebar is dark and keeps its own heading colours.
_ADMIN = """<style>
aside{background:#12233f!important}
#classes .bg-indigo-900,#classes~* .bg-indigo-900{background:#12233f!important}
</style>"""


def theme_head(portal: str = "staff") -> str:
    return _STAFF + (_ADMIN if portal == "admin" else _STAFF_HEADINGS)


_LEARNER = """<style>
body{font-family:system-ui,-apple-system,"Segoe UI",sans-serif;scroll-behavior:smooth}
body.bg-slate-900{background:linear-gradient(160deg,#12233f 55%,#0b6b4f)!important}
header{background:#12233f!important;position:sticky;top:0;z-index:5}
h2{text-transform:none!important;letter-spacing:0!important;font-size:16px!important;color:#12233f!important}
input,select,button{font-size:16px!important}
input,select{border-radius:8px!important}
table td,table th{padding-top:9px!important;padding-bottom:9px!important}
tbody tr:hover{background:#f4f6f9}
.eh-jump{display:flex;gap:8px;overflow-x:auto;padding:10px 16px}
.eh-jump a{white-space:nowrap;border:1px solid #d9dfe7;background:#fff;color:#12233f;border-radius:999px;padding:8px 14px;font-size:13px;font-weight:700}
a:focus-visible,button:focus-visible,input:focus-visible{outline:3px solid #0b6b4f!important;outline-offset:2px}
@media print{.eh-jump{display:none}}
</style>
<script>
document.addEventListener('DOMContentLoaded',()=>{
  const header=document.querySelector('header'), titles=[...document.querySelectorAll('h2')];
  if(!header||titles.length<2) return;
  const nav=document.createElement('nav'); nav.className='eh-jump'; nav.setAttribute('aria-label','Sections');
  titles.forEach((h,i)=>{
    h.id=h.id||'s'+i; h.style.scrollMarginTop=header.offsetHeight+12+'px';
    const a=document.createElement('a'); a.href='#'+h.id;
    a.textContent=h.textContent.split(/ [\\u2014(]/)[0].trim(); nav.append(a);
  });
  header.after(nav);
});
</script>"""


def learner_head() -> str:
    return _LEARNER


# Tables and "saved" notices, shared by the admin, teacher and Admin Pro pages.
_POLISH = """<style>
table{border-collapse:collapse}
table th{font-weight:700;color:#12233f;background:#eef2f7}
table td,table th{padding:10px 12px!important}
table tbody tr{border-bottom:1px solid #e3e8ef}
table tbody tr:hover{background:#f4f7fb}
.eh-toast{position:fixed;left:50%;bottom:24px;transform:translateX(-50%);z-index:100;background:#0b6b4f;color:#fff;
padding:12px 20px;border-radius:8px;font-weight:700;box-shadow:0 12px 30px -12px rgba(0,0,0,.5)}
@media print{.eh-toast{display:none}}
</style>
<script>
document.addEventListener('DOMContentLoaded',()=>{
  const q=new URLSearchParams(location.search);
  const text={student_added:'Learner saved',staff_added:'Staff member saved',saved:'Changes saved'};
  const key=Object.keys(text).find(k=>q.get(k)); if(!key) return;
  const t=document.createElement('div'); t.className='eh-toast'; t.setAttribute('role','status');
  t.textContent=text[key]; document.body.append(t); setTimeout(()=>t.remove(),3500);
});
</script>"""

# Admin Pro keeps its white header, with a navy accent.
_PRO = """<style>
body{background:#f4f6f9!important;font-family:system-ui,-apple-system,"Segoe UI",sans-serif}
header{border-top:5px solid #12233f;flex-wrap:wrap;gap:12px}
h2{text-transform:none!important;letter-spacing:0!important;font-size:16px!important;color:#12233f!important}
a:focus-visible,button:focus-visible,input:focus-visible{outline:3px solid #0b6b4f!important;outline-offset:2px}
</style>"""

_base_head = theme_head


def theme_head(portal: str = "staff") -> str:
    return (_PRO if portal == "pro" else _base_head(portal)) + _POLISH


# Dark mode. Screen only, so printed pages stay black on white.
def _dark_css() -> str:
    d = "html.eh-dark "
    colors = ("slate", "gray", "emerald", "green", "teal", "indigo", "violet", "purple", "blue", "sky",
              "amber", "yellow", "orange", "rose", "red")
    def pick(prefix, shades):
        return ",".join(f'{d}[class^="{prefix}-{c}-{s}"],{d}[class*=" {prefix}-{c}-{s}"]' for c in colors for s in shades)
    return ("<style>@media screen{"
            "html.eh-dark{color-scheme:dark}"
            f"{d}body{{background:#0d1524!important;color:#dbe4f0!important}}"
            f"{d}.bg-white,{d}.eh-jump a,{d}table{{background-color:#162235!important;color:#dbe4f0}}"
            + pick("bg", (50, 100)) + "{background-color:#1e2c44!important}"
            + pick("text", (600, 700, 800, 900, 950)) + "{color:#cfdaea!important}"
            + pick("border", (50, 100, 200, 300)) + "{border-color:#2c3d5a!important}"
            f"{d}h1,{d}h2,{d}h3,{d}table th,{d}.eh-tools strong,{d}.eh-jump a{{color:#eef3fa!important}}"
            f"{d}table th{{background:#22324d!important}}"
            f"{d}table tbody tr:hover{{background:#1e2c44!important}}"
            f"{d}input,{d}select,{d}textarea{{background:#0f1a2c!important;color:#eef3fa!important;border-color:#33466a!important}}"
            "}.eh-mode{position:fixed;left:14px;bottom:14px;z-index:90;padding:10px 14px;border-radius:999px;border:1px solid #64748b;"
            "background:#12233f;color:#fff;font:700 13px system-ui;cursor:pointer}@media print{.eh-mode{display:none}}</style>")


_DARK = _dark_css() + """<script>
(function(){
  const root=document.documentElement; let saved=null;
  try{saved=localStorage.getItem('ehTheme')}catch(e){}
  root.classList.toggle('eh-dark', saved==='dark');   // applied before the page paints
  document.addEventListener('DOMContentLoaded',()=>{
    const b=document.createElement('button'); b.type='button'; b.className='eh-mode';
    const label=()=>b.textContent=root.classList.contains('eh-dark')?'☀ Light':'☾ Dark';
    b.onclick=()=>{const on=root.classList.toggle('eh-dark');try{localStorage.setItem('ehTheme',on?'dark':'light')}catch(e){}label()};
    label(); document.body.append(b);
  });
})();
</script>"""

_light_theme_head, _light_learner_head = theme_head, learner_head


def theme_head(portal: str = "staff") -> str:
    return _light_theme_head(portal) + _DARK


def learner_head() -> str:
    return _light_learner_head() + _DARK
