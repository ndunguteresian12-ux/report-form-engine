"""Offline marks entry.

A teacher downloads a class sheet while online, types marks with no connection,
and sends them when the connection returns.

Switched OFF unless OFFLINE_MODE_SCHOOLS is set ("12,40" for pilot schools, or "all").
Lives entirely under /offline/ so its service worker cannot affect any other page.
The server applies the same rules as online entry and never silently overwrites
a mark that somebody else changed in the meantime.
"""
import os

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from psycopg2.extras import RealDictCursor

from shared import (get_current_session_user, get_db_connection, get_teacher_class_keys,
                    teacher_can_access_class)
from permissions import marks_locked

router = APIRouter(prefix="/offline")
ROLES = ("staff", "admin", "admin_pro")
MAX_CHANGES = 500
NO_STORE = {"Cache-Control": "no-store"}


def _enabled(school_id=None):
    value = os.getenv("OFFLINE_MODE_SCHOOLS", "").strip().lower()
    if not value:
        return False
    if school_id is None or value == "all":
        return True
    return str(school_id) in {v.strip() for v in value.split(",")}


def offline_link(school_id: int) -> str:
    """A link for the online marks page; empty for schools not switched on."""
    if not _enabled(school_id):
        return ""
    return ('<p style="text-align:center;padding:14px;font:700 14px system-ui">'
            '<a href="/offline/" style="color:#047857">📴 Poor network? Enter marks offline</a></p>')


def _fail(status, code, message):
    return JSONResponse({"error": code, "message": message}, status_code=status, headers=NO_STORE)


def _viewer(request: Request):
    """(user, None) when allowed, otherwise (None, error response)."""
    user = get_current_session_user(request)
    if not user:
        return None, _fail(401, "login", "Please log in again. Your marks stay on this phone.")
    if user["role"] not in ROLES or not user["school_id"]:
        return None, _fail(403, "role", "This account cannot enter marks.")
    if user["role"] == "staff" and not user["is_verified"]:
        return None, _fail(403, "inactive", "This account has been switched off.")
    if not _enabled(user["school_id"]):
        return None, _fail(403, "off", "Offline entry is not switched on for your school.")
    if user["role"] == "staff":
        # Same rule as subscription_gate: unpaid schools have no staff marks entry.
        from mpesa_routes import BILLING_ENFORCED, is_school_subscription_active
        if BILLING_ENFORCED and not is_school_subscription_active(user["school_id"]):
            return None, _fail(403, "unpaid", "Out of service. Please contact your school admin.")
    return user, None


def _subjects(cur, user, grade, level, stream):
    """Subjects this user may enter for this class; None means the class is not theirs."""
    import main  # imported late: main imports this module
    school_id, allowed = user["school_id"], None
    if user["role"] == "staff":
        keys = get_teacher_class_keys(cur, school_id, user["id"])
        if not teacher_can_access_class(keys, grade, level, stream):
            return None
        allowed = main.get_teacher_learning_area_ids(cur, school_id, user["id"], grade, level, stream)
    cur.execute("SELECT id, name FROM learning_areas WHERE education_level = %s ORDER BY name;", (level,))
    return [r for r in cur.fetchall() if allowed is None or r["id"] in allowed]


def _phase(cur, school_id, level):
    import main
    cur.execute("SELECT active_term, active_year, marks_entry_deadline FROM school_settings WHERE school_id = %s;",
                (school_id,))
    row = cur.fetchone() or {}
    return {"term": row.get("active_term") or "Term 1", "year": row.get("active_year") or 2026,
            "cycle": main.get_active_cycle_for_level(school_id, level),
            "deadline": row.get("marks_entry_deadline")}


def _deadline_passed(user, phase):
    import main
    return bool(user["role"] == "staff" and phase["deadline"] and main.kenya_now() > phase["deadline"])


def _students(cur, school_id, grade, stream, level):
    cur.execute("""
        SELECT s.id, s.admission_number, s.first_name, s.middle_name, s.last_name
        FROM students s JOIN classes c ON c.id = s.class_id
        WHERE s.school_id = %s AND c.grade_name = %s AND c.education_level = %s AND s.stream = %s
          AND (s.status IS NULL OR s.status != 'GRADUATED')
        ORDER BY s.admission_number;""", (school_id, grade, level, stream))
    return cur.fetchall()


def _saved(cur, table, columns, ids, area, phase):
    # table and columns are fixed strings from this file, never user input.
    cur.execute(f"SELECT student_id, {columns} FROM {table} WHERE student_id = ANY(%s) AND learning_area_id = %s "
                "AND cycle_name = %s AND term = %s AND year = %s;",
                (ids, area, phase["cycle"], phase["term"], phase["year"]))
    return {r["student_id"]: r for r in cur.fetchall()}


def _number(value):
    return None if value is None else round(float(value), 2)


@router.get("/api/classes")
def classes(request: Request):
    user, error = _viewer(request)
    if error:
        return error
    school_id, result = user["school_id"], []
    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("""
                SELECT DISTINCT c.grade_name, c.education_level, s.stream
                FROM students s JOIN classes c ON c.id = s.class_id
                WHERE s.school_id = %s AND (s.status IS NULL OR s.status != 'GRADUATED')
                ORDER BY 2, 1, 3;""", (school_id,))
            for c in cur.fetchall():
                subjects = _subjects(cur, user, c["grade_name"], c["education_level"], c["stream"])
                if subjects:
                    result.append({**c, "subjects": subjects})
    return JSONResponse({"user_id": user["id"], "classes": result}, headers=NO_STORE)


@router.get("/api/sheet")
def sheet(request: Request, grade_name: str, education_level: str, stream: str, learning_area_id: int):
    user, error = _viewer(request)
    if error:
        return error
    school_id = user["school_id"]
    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            subjects = _subjects(cur, user, grade_name, education_level, stream)
            subject = next((s for s in subjects or [] if s["id"] == learning_area_id), None)
            if not subject:
                return _fail(403, "class", "You are not assigned to this class and subject.")
            phase = _phase(cur, school_id, education_level)
            pupils = _students(cur, school_id, grade_name, stream, education_level)
            ids = [p["id"] for p in pupils]
            scores = _saved(cur, "student_scores", "raw_score", ids, learning_area_id, phase)
            papers = _saved(cur, "paper_based_scores", "id", ids, learning_area_id, phase)
    rows = [{"id": p["id"], "adm": p["admission_number"],
             "name": " ".join(filter(None, (p["first_name"], p["middle_name"], p["last_name"]))),
             "saved": _number(scores.get(p["id"], {}).get("raw_score")),
             "paper": p["id"] in papers} for p in pupils]
    return JSONResponse({
        "user_id": user["id"], "grade_name": grade_name, "education_level": education_level, "stream": stream,
        "learning_area_id": learning_area_id, "subject": subject["name"],
        "term": phase["term"], "year": phase["year"], "cycle": phase["cycle"],
        "deadline": phase["deadline"].strftime("%d %b %Y, %H:%M") if phase["deadline"] else None,
        "closed": _deadline_passed(user, phase), "locked": marks_locked(school_id, user), "students": rows,
    }, headers=NO_STORE)


@router.post("/api/sync")
async def sync(request: Request):
    if not request.headers.get("content-type", "").startswith("application/json"):
        return _fail(415, "type", "Bad request.")
    try:
        data = await request.json()
        grade, level, stream = str(data["grade_name"]), str(data["education_level"]), str(data["stream"])
        area, owner = int(data["learning_area_id"]), int(data["user_id"])
        wanted = (str(data["term"]), int(data["year"]), str(data["cycle"]))
        out_of = float(data["out_of"])
        changes = data["changes"]
        assert 0 < out_of <= 1000 and isinstance(changes, list) and len(changes) <= MAX_CHANGES
        changes = [(int(c["id"]), None if c["base"] is None else float(c["base"]), float(c["value"]))
                   for c in changes]
    except (KeyError, TypeError, ValueError, AssertionError):
        return _fail(400, "data", "This sheet could not be read.")

    from starlette.concurrency import run_in_threadpool
    return await run_in_threadpool(_apply, request, grade, level, stream, area, owner, wanted, out_of, changes)


def _apply(request, grade, level, stream, area, owner, wanted, out_of, changes):
    import main
    user, error = _viewer(request)
    if error:
        return error
    if user["id"] != owner:  # shared phones: never save one teacher's sheet under another
        return _fail(403, "owner", "These marks belong to another account. Log in as the teacher who typed them.")
    school_id, results = user["school_id"], {}
    locked = marks_locked(school_id, user)
    with get_db_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            subjects = _subjects(cur, user, grade, level, stream)
            if not any(s["id"] == area for s in subjects or []):
                return _fail(403, "class", "You are no longer assigned to this class and subject.")
            phase = _phase(cur, school_id, level)
            if wanted != (phase["term"], phase["year"], phase["cycle"]):
                return _fail(409, "phase", f"The school has moved to {phase['term']} {phase['year']}, "
                             f"{phase['cycle']}. Nothing was saved. Ask your admin to enter these marks.")
            if _deadline_passed(user, phase):
                return _fail(409, "closed", "Marks entry has closed. Nothing was saved. "
                             "Keep this sheet and ask your admin to extend the deadline.")
            # One sync at a time per school and subject, so a double tap cannot insert twice.
            cur.execute("SELECT pg_advisory_xact_lock(%s, %s);", (school_id, area))
            ids = [p["id"] for p in _students(cur, school_id, grade, stream, level)]
            scores = _saved(cur, "student_scores", "id, raw_score", ids, area, phase)
            papers = _saved(cur, "paper_based_scores", "id", ids, area, phase)
            count = 0
            for student_id, base, entered in changes:
                key = str(student_id)
                if student_id not in ids or not 0 <= entered <= out_of:
                    results[key] = {"status": "invalid"}
                    continue
                raw = round(entered / out_of * 100, 2)
                row = scores.get(student_id)
                current = _number(row["raw_score"]) if row else None
                if current == raw:  # already there, e.g. the reply to an earlier sync was lost
                    results[key] = {"status": "saved", "saved": raw}
                elif student_id in papers:
                    results[key] = {"status": "paper", "saved": current}
                elif current != (None if base is None else round(base, 2)):
                    results[key] = {"status": "conflict", "saved": current}
                elif row and locked:
                    results[key] = {"status": "locked", "saved": current}
                else:
                    if row:
                        cur.execute("UPDATE student_scores SET raw_score = %s, entered_marks = %s, "
                                    "entered_out_of = %s WHERE id = %s;", (raw, entered, out_of, row["id"]))
                    else:
                        cur.execute("INSERT INTO student_scores (student_id, learning_area_id, cycle_name, raw_score, "
                                    "entered_marks, entered_out_of, term, year) VALUES (%s,%s,%s,%s,%s,%s,%s,%s);",
                                    (student_id, area, phase["cycle"], raw, entered, out_of,
                                     phase["term"], phase["year"]))
                    results[key] = {"status": "saved", "saved": raw}
                    count += 1
            if count:
                main.log_audit_action(cur, request, school_id, "marks_synced_offline",
                                      f"Saved {count} score(s): {grade} {stream}, cycle {phase['cycle']}")
            conn.commit()
    return JSONResponse({"results": results}, headers=NO_STORE)


_PAGE = r"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Elimu Hub | Offline marks</title>
<link rel="manifest" href="/offline/manifest.json"><meta name="theme-color" content="#047857">
<style>body{font:15px system-ui,sans-serif;margin:0 auto;max-width:620px;padding:14px 14px 120px;background:#f1f5f9;color:#0f172a}
h1{font-size:20px}.card{background:#fff;border:1px solid #cbd5e1;border-radius:12px;padding:12px;margin:10px 0}
select,input,button{font:inherit;padding:10px;border-radius:8px;border:1px solid #94a3b8;box-sizing:border-box;background:#fff;color:#0f172a}
select{width:100%;margin:4px 0}button{font-weight:700;min-height:44px}.go{background:#047857;color:#fff;border:0;width:100%}
.row{display:flex;gap:10px;align-items:center;border-top:1px solid #e2e8f0;padding:8px 0}.row div{flex:1}.row input{width:84px}
small{color:#475569}.bad{color:#b91c1c;font-weight:700}.ok{color:#047857;font-weight:700}#msg{font-weight:700}</style></head>
<body><h1>Offline marks</h1><p id="net"></p><p id="msg" role="status"></p><main id="main"></main>
<script>
(function(){
const main=document.getElementById('main'), KEY='ehOffline.v1';
let store={user:null,classes:[],sheets:{}};
try{store=Object.assign(store,JSON.parse(localStorage.getItem(KEY)||'{}'))}catch(e){}
const keep=()=>{try{localStorage.setItem(KEY,JSON.stringify(store));return true}catch(e){say('This phone could not store the marks. Free some space before continuing.');return false}};
const say=t=>{document.getElementById('msg').textContent=t};
const el=(tag,text,props)=>{const n=Object.assign(document.createElement(tag),props||{});if(text!=null)n.textContent=text;return n};
const idOf=s=>[s.user_id,s.grade_name,s.education_level,s.stream,s.learning_area_id,s.term,s.year,s.cycle].join('|');
const pending=s=>s.students.filter(p=>p.value!==undefined&&p.value!=='');
const net=()=>{document.getElementById('net').textContent=navigator.onLine?'🟢 Connected':'🔴 No connection. You can keep typing.'};
addEventListener('online',net);addEventListener('offline',net);net();

async function call(url,options){
  const stop=new AbortController(), timer=setTimeout(()=>stop.abort(),30000);
  try{
    const r=await fetch(url,Object.assign({credentials:'same-origin',signal:stop.signal},options));
    const body=await r.json().catch(()=>null);
    if(!r.ok||!body) throw new Error((body&&body.message)||'The server could not be reached properly. Try again.');
    return body;
  }catch(e){
    if(e.name==='AbortError'||e instanceof TypeError) throw new Error('No connection. Your marks are safe on this phone.');
    throw e;
  }finally{clearTimeout(timer)}
}
function adopt(userId){
  if(store.user!==userId){store.user=userId;store.classes=[];}
}
async function refresh(){
  try{const d=await call('/offline/api/classes');adopt(d.user_id);store.classes=d.classes;keep();home()}
  catch(e){say(e.message);home()}
}
async function download(c,area){
  say('Downloading…');
  try{
    const q=new URLSearchParams({grade_name:c.grade_name,education_level:c.education_level,stream:c.stream,learning_area_id:area});
    const s=await call('/offline/api/sheet?'+q), key=idOf(s), old=store.sheets[key];
    s.out_of=old?old.out_of:100;
    if(old) for(const p of s.students){const o=old.students.find(x=>x.id===p.id);
      if(o&&o.value!==undefined&&o.value!==''){p.value=o.value;p.saved=o.saved;p.note=o.note}}
    store.sheets[key]=s;
    if(keep()){if(navigator.storage&&navigator.storage.persist)navigator.storage.persist();say('Ready to use without internet.');open(key)}
  }catch(e){say(e.message)}
}
function home(){
  main.textContent='';
  const card=el('div',null,{className:'card'});card.append(el('b','1. Download a class (needs internet once)'));
  if(store.classes.length){
    const cls=el('select'), sub=el('select');
    store.classes.forEach((c,i)=>cls.append(el('option',c.grade_name+' '+c.stream+' ('+c.education_level+')',{value:i})));
    const fill=()=>{sub.textContent='';store.classes[cls.value].subjects.forEach(s=>sub.append(el('option',s.name,{value:s.id})))};
    cls.onchange=fill;fill();
    card.append(cls,sub,el('button','Download class sheet',{className:'go',onclick:()=>download(store.classes[cls.value],sub.value)}));
  }else card.append(el('p','Connect to the internet and log in, then reload this page.'),el('a','Log in',{href:'/login'}));
  main.append(card,el('h3','2. Sheets on this phone'));
  const mine=Object.entries(store.sheets).filter(([,s])=>s.user_id===store.user);
  if(!mine.length) main.append(el('p','None yet.'));
  for(const [key,s] of mine){
    const d=el('div',null,{className:'card'});
    d.append(el('b',s.grade_name+' '+s.stream+' · '+s.subject),el('br'),
      el('small',s.term+' '+s.year+' · '+s.cycle+' · '+pending(s).length+' mark(s) waiting to be sent'),el('br'),
      el('button','Open',{onclick:()=>open(key)}),' ',
      el('button','Remove from phone',{onclick:e=>{
        if(pending(s).length&&!e.target.dataset.sure){e.target.dataset.sure=1;e.target.textContent='Tap again: unsent marks will be lost';return}
        delete store.sheets[key];keep();home()}}));
    main.append(d);
  }
}
function open(key){
  const s=store.sheets[key];main.textContent='';
  main.append(el('button','← All sheets',{onclick:()=>{say('');home()}}),el('h3',s.grade_name+' '+s.stream+' · '+s.subject),
    el('p',s.term+' '+s.year+' · '+s.cycle+(s.deadline?' · Deadline '+s.deadline:'')));
  if(s.closed) main.append(el('p','Marks entry was closed when this sheet was downloaded.',{className:'bad'}));
  const out=el('input',null,{type:'number',min:1,max:1000,value:s.out_of,inputMode:'decimal',style:'width:90px'});
  out.disabled=pending(s).length>0;
  out.onchange=()=>{s.out_of=Number(out.value)>0?Number(out.value):100;keep();open(key)};
  const label=el('label','Marks are out of ');label.append(out);main.append(label);
  const card=el('div',null,{className:'card'});
  for(const p of s.students){
    const row=el('div',null,{className:'row'}), who=el('div');
    who.append(el('b',p.name),el('br'),el('small',p.adm+(p.saved==null?'':' · on server: '+p.saved+'%')));
    if(p.note){who.append(el('br'),el('span',p.note,{className:p.note.startsWith('Sent')?'ok':'bad'}))}
    if(p.conflict){
      who.append(el('br'),
        el('button','Use mine',{onclick:()=>{p.conflict=false;p.note='Will replace the server mark when sent.';keep();open(key)}}),' ',
        el('button','Keep server',{onclick:()=>{p.conflict=false;p.note='';delete p.value;keep();open(key)}}));
    }
    const input=el('input',null,{type:'number',min:0,step:'any',inputMode:'decimal',value:p.value===undefined?'':p.value});
    input.setAttribute('aria-label','Mark for '+p.name);
    input.disabled=p.paper||(s.locked&&p.saved!=null);
    if(input.disabled) input.placeholder=p.paper?'2 papers':'locked';
    input.oninput=()=>{
      if(input.value===''){delete p.value}else p.value=input.value;
      p.note=Number(input.value)>s.out_of||Number(input.value)<0?'Must be between 0 and '+s.out_of:'';
      input.style.borderColor=p.note?'#b91c1c':'';keep();out.disabled=pending(s).length>0;
    };
    row.append(who,input);card.append(row);
  }
  const send=el('button','Send marks',{className:'go'});
  send.onclick=async()=>{
    const ready=pending(s).filter(p=>!p.conflict&&Number(p.value)>=0&&Number(p.value)<=s.out_of);
    if(!ready.length){say('There are no marks ready to send.');return}
    send.disabled=true;say('Sending…');
    try{
      const body={user_id:s.user_id,grade_name:s.grade_name,education_level:s.education_level,stream:s.stream,
        learning_area_id:s.learning_area_id,term:s.term,year:s.year,cycle:s.cycle,out_of:s.out_of,
        changes:ready.map(p=>({id:p.id,base:p.saved,value:Number(p.value)}))};
      const d=await call('/offline/api/sync',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
      let sent=0,left=0;
      for(const p of ready){
        const r=d.results[p.id]; if(!r){left++;continue}
        if(r.status==='saved'){p.saved=r.saved;p.note='Sent ✓';delete p.value;sent++}
        else{left++;
          if(r.status==='conflict'){p.conflict=true;p.saved=r.saved;p.note='Someone else changed this mark. Yours: '+p.value+'/'+s.out_of}
          else p.note={locked:'Saved marks are locked. Ask your admin.',paper:'This pupil has two-paper marks. Enter online.',invalid:'Not accepted.'}[r.status]}
      }
      keep();open(key);say(sent+' sent.'+(left?' '+left+' still need attention.':''));
    }catch(e){say(e.message);send.disabled=false}
  };
  main.append(card,send);
}
if('serviceWorker' in navigator) navigator.serviceWorker.register('/offline/sw.js').catch(()=>say('This browser cannot open the page without internet.'));
home();
if(navigator.onLine) refresh();
})();
</script></body></html>"""

# Caches only this one page (no pupil data). Marks and API replies are never cached here.
_SW = """const CACHE='eh-offline-v1';
self.addEventListener('install',e=>e.waitUntil(caches.open(CACHE).then(c=>c.add('/offline/')).then(()=>self.skipWaiting())));
self.addEventListener('activate',e=>e.waitUntil(caches.keys().then(k=>Promise.all(
  k.filter(n=>n.startsWith('eh-offline-')&&n!==CACHE).map(n=>caches.delete(n)))).then(()=>self.clients.claim())));
self.addEventListener('fetch',e=>{
  const url=new URL(e.request.url);
  if(e.request.method!=='GET'||url.pathname!=='/offline/') return;
  const saved=()=>caches.match('/offline/');
  const live=fetch(e.request).then(r=>{
    if(!r.ok||r.redirected) return saved().then(s=>s||r);
    const copy=r.clone();e.waitUntil(caches.open(CACHE).then(c=>c.put('/offline/',copy)));return r;});
  const slow=new Promise(done=>setTimeout(done,4000)).then(saved).then(s=>s||live);
  e.respondWith(Promise.race([live,slow]).catch(saved));
});
"""


@router.get("/", response_class=HTMLResponse)
def page():
    if not _enabled():
        return Response(status_code=404)
    return HTMLResponse(_PAGE)


@router.get("/sw.js")
def service_worker():
    if not _enabled():
        return Response(status_code=404)
    return Response(_SW, media_type="application/javascript", headers={"Cache-Control": "no-cache"})


@router.get("/manifest.json")
def manifest():
    return JSONResponse({"name": "Elimu Hub Offline Marks", "short_name": "EH Marks", "start_url": "/offline/",
                         "scope": "/offline/", "display": "standalone", "theme_color": "#047857",
                         "background_color": "#f1f5f9",
                         "icons": [{"src": f"/static/icon-{n}.png", "sizes": f"{n}x{n}", "type": "image/png"}
                                   for n in (192, 512)]})
