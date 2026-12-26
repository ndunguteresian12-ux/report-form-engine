"""
Keeps typed-but-unsaved marks on the teacher's own device.
It never sends anything to the server: marks are saved only by the usual button.
"""

_SCRIPT = r"""<script>
(function(){
  const form=document.getElementById('marksForm'); if(!form) return;
  const MARK=/^(score|paper1|paper2)_\d+$/, WEEK=7*864e5;
  const val=n=>(form.elements[n]||{}).value||'';
  const key='ehDraft|'+[form.action,form.dataset.period,val('grade_name'),val('education_level'),val('stream'),
    val('learning_area_id'),val('cycle_name'),val('edit_term'),val('edit_year'),val('edit_cycle')].join('|');
  const fields=[...form.querySelectorAll('input')].filter(i=>MARK.test(i.name)&&!i.disabled&&!i.readOnly);
  const server=new Map(fields.map(i=>[i.name,i.value]));   // what the database holds right now
  const store={
    read(){try{const d=JSON.parse(localStorage.getItem(key));return d&&Date.now()-d.at<WEEK?d.marks:{}}catch(e){return {}}},
    write(m){try{Object.keys(m).length?localStorage.setItem(key,JSON.stringify({at:Date.now(),marks:m})):localStorage.removeItem(key);return true}catch(e){return false}}
  };
  const note=document.createElement('div');
  note.setAttribute('role','status');
  note.style.cssText='position:sticky;top:0;z-index:30;display:none;padding:10px 14px;background:#fef3c7;color:#78350f;font:600 13px system-ui';
  form.prepend(note);
  function say(text,actions){
    note.textContent=text+' '; note.style.display='block';
    (actions||[]).forEach(([label,run])=>{const b=document.createElement('button');b.type='button';b.textContent=label;
      b.style.cssText='margin-left:8px;padding:6px 12px;border:1px solid #78350f;border-radius:6px;font-weight:700';b.onclick=run;note.append(b)});
  }
  // Drop entries the server already has; set aside ones where the saved mark changed since.
  let marks=store.read(), changed=0;
  for(const [name,m] of Object.entries(marks)){
    if(!server.has(name)||server.get(name)===m.v) delete marks[name];
    else if(server.get(name)!==m.b){delete marks[name];changed++}
  }
  store.write(marks);
  const skipped=changed?' '+changed+' older draft mark(s) were dropped because the saved mark has changed since.':'';
  const waiting=Object.keys(marks).length;
  if(waiting) say('You have '+waiting+' unsaved mark(s) from earlier.'+skipped,[
    ['Restore',()=>{for(const i of fields) if(marks[i.name]){i.value=marks[i.name].v;dirty=true}
      say('Restored. Check them, then save as usual.')}],
    ['Discard',()=>{marks={};store.write(marks);note.style.display='none'}]]);
  else if(changed) say(skipped);

  let dirty=false, sending=false;
  form.addEventListener('input',e=>{
    const i=e.target; if(!server.has(i.name)) return;
    dirty=true;
    if(i.value===server.get(i.name)) delete marks[i.name]; else marks[i.name]={b:server.get(i.name),v:i.value};
    const ok=store.write(marks);
    say(ok?'Not saved yet. A draft is kept on this device.':'Not saved yet. This device cannot keep a draft.');
  });
  // Without a connection, stay on the page instead of losing what was typed.
  document.addEventListener('submit',e=>{
    if(e.target!==form) return;
    if(!navigator.onLine){e.preventDefault();e.stopPropagation();say('No internet connection. Your marks are still here. Save again when you are back online.');return}
    sending=true;
  },true);
  addEventListener('beforeunload',e=>{if(dirty&&!sending&&Object.keys(marks).length) e.preventDefault()});
})();
</script>"""


def marks_draft_js() -> str:
    return _SCRIPT
