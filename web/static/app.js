const $ = s => document.querySelector(s);
const log=$("#log"), chatList=$("#chatList");
/* ---------- sticky-bottom output scrolling ----------
   Follow new output only while the user is already at the bottom. Scrolling UP
   is user intent and must win instantly: disengage SYNCHRONOUSLY on wheel-up,
   PageUp-style keys and scrollbar drags — otherwise a stick() landing between
   the user's scroll and its (async) scroll event yanks the view back down and
   the log feels "stuck" during a run. stick() is rAF-coalesced, so a token
   burst costs one layout per frame instead of one per token. */
let stickBottom = true, _stickQueued = false;
function atBottom(){ return log.scrollHeight - log.scrollTop - log.clientHeight < 64; }
function stick(){ updateJump(); if(!stickBottom || _stickQueued) return;
  _stickQueued = true;
  requestAnimationFrame(()=>{ _stickQueued = false;
    if(stickBottom) log.scrollTop = log.scrollHeight; }); }
function forceBottom(){ stickBottom = true; log.scrollTop = log.scrollHeight; updateJump(); }
function updateJump(){ const b=document.getElementById("jumpBottom"); if(b) b.classList.toggle("show", !atBottom()); }
log.addEventListener("scroll", ()=>{ if(atBottom()) stickBottom = true; updateJump(); });
log.addEventListener("wheel", e=>{ if(e.deltaY < 0) stickBottom = false; }, {passive:true});
/* touch has no wheel event: a downward finger drag scrolls toward older
   messages, so release stickBottom the same way — otherwise a streaming run
   keeps snapping the log to the bottom and mobile can't scroll at all */
let _touchY = null;
log.addEventListener("touchstart", e=>{ _touchY = e.touches[0].clientY; }, {passive:true});
log.addEventListener("touchmove", e=>{
  if(_touchY == null) return;
  const y = e.touches[0].clientY, dy = y - _touchY; _touchY = y;
  if(dy > 0) stickBottom = false;
}, {passive:true});
log.addEventListener("keydown", e=>{ if(e.key==="PageUp"||e.key==="ArrowUp"||e.key==="Home") stickBottom = false; });
log.addEventListener("mousedown", e=>{ if(e.offsetX > log.clientWidth) stickBottom = false; });   // scrollbar drag
/* ---------- ToDos side panel (harness todo list) ----------
   The loop emits a full-snapshot `todos` event on every change; the latest
   snapshot wins (idempotent, reconnect-safe, replays from saved chats). The
   panel hides entirely when no run has a list. Collapse state: collapsed by
   default — the tab appears when a list exists, expanding is manual. */
// Status icons: the JayNet logo in mini, in traffic-light colors
// (goldenrod = open/working, green = done, red = failed, gray = skipped).
// Constant markup — no model data ever reaches this innerHTML.
const TODO_LOGO_SVG='<svg viewBox="0 0 32 32" width="14" height="14" aria-hidden="true">'
  +'<rect width="32" height="32" rx="7" class="tbg"/>'
  +'<g class="tiles">'
  +'<rect x="5" y="5" width="6" height="6" rx="1.5"/><rect x="13" y="5" width="6" height="6" rx="1.5"/>'
  +'<rect x="21" y="5" width="6" height="6" rx="1.5"/><rect x="21" y="13" width="6" height="6" rx="1.5"/>'
  +'<rect x="5" y="21" width="6" height="6" rx="1.5"/><rect x="21" y="21" width="6" height="6" rx="1.5"/>'
  +'</g><rect x="13" y="13" width="6" height="6" rx="1.5" class="tcore"/></svg>';
let _todoInit=false;
$("#todoLogo").innerHTML=TODO_LOGO_SVG;
function syncTodoToggle(){
  const collapsed=document.body.classList.contains("todo-collapsed");
  const t=$("#todoToggle");
  t.setAttribute("aria-expanded", String(!collapsed));
  t.querySelector(".tt-chev").textContent=collapsed?"«":"»";
}
/* aggregate status for the toggle strip's logo: working pulses goldenrod,
   a failure turns it red, all done/skipped green, otherwise pending gold.
   Precedence: working > failed > pending > done. */
const TODO_STS=["st-working","st-failed","st-pending","st-done"];
function todoAgg(items){
  let failed=false, pending=false;
  for(const it of items){
    const s=it.status||"pending";
    if(s==="working") return "working";
    if(s==="failed") failed=true; else if(s==="pending") pending=true;
  }
  return failed?"failed":(pending?"pending":"done");
}
function syncTodoStatus(items){
  const t=$("#todoToggle");
  t.classList.remove(...TODO_STS);
  if(items && items.length) t.classList.add("st-"+todoAgg(items));
}
function clearTodos(){ $("#todoPanel").hidden=true; $("#todoList").innerHTML=""; syncTodoStatus(null); }
function renderTodos(items, reqs, reqChecks){
  reqs=reqs||[]; reqChecks=reqChecks||{};
  if((!items || !items.length) && !reqs.length){ clearTodos(); return; }
  items=items||[];
  const panel=$("#todoPanel");
  if(panel.hidden && !_todoInit){           // first list this page load
    _todoInit=true;
    document.body.classList.add("todo-collapsed");
  }
  panel.hidden=false;
  syncTodoToggle();
  const list=$("#todoList"); list.innerHTML="";
  let done=0;
  const chkMark=(state)=>{                  // ledger: machine-check state
    const obj=state&&typeof state==="object";
    const verified=obj?state.verified:state;
    const stale=obj&&state.proof_stale===true;
    const s=document.createElement("span");
    s.className="tchk "+(verified===true?"ok":verified===false?"bad":"wait");
    s.textContent=verified===true?"✓":verified===false?"✗":stale?"↻":"…";
    s.title=verified===true?"check verified":verified===false?"check FAILED":stale?"proof stale — workspace changed; rerun check":"check declared — runs when marked done";
    return s;
  };
  for(const it of items){
    if(it.status==="done"||it.status==="skipped") done++;
    const row=document.createElement("div");
    row.className="todo-row st-"+(it.status||"pending");
    const main=document.createElement("button"); main.className="todo-main";
    const ico=document.createElement("span"); ico.className="tico";
    ico.innerHTML=TODO_LOGO_SVG;
    ico.title=it.status||"pending";
    const ttl=document.createElement("span"); ttl.className="ttitle";
    ttl.textContent=it.title||"?";
    main.appendChild(ico); main.appendChild(ttl);
    if(it.check) main.appendChild(chkMark(it));
    const notes=(it.info||[]).filter(Boolean);
    if(it.desc || notes.length){
      const chev=document.createElement("span"); chev.className="tchev"; chev.textContent="▸";
      main.appendChild(chev);
      const det=document.createElement("div"); det.className="todo-detail"; det.hidden=true;
      if(it.desc){ const p=document.createElement("div"); p.className="tdesc"; p.textContent=it.desc; det.appendChild(p); }
      for(const n of notes){ const p=document.createElement("div"); p.className="tnote"; p.textContent=n; det.appendChild(p); }
      main.onclick=()=>{ det.hidden=!det.hidden; chev.textContent=det.hidden?"▸":"▾"; };
      row.appendChild(main); row.appendChild(det);
    } else {
      main.disabled=true;                   // plain row, nothing to expand
      row.appendChild(main);
    }
    list.appendChild(row);
  }
  if(reqs.length){
    const hdr=document.createElement("div"); hdr.className="todo-req-hdr";
    hdr.textContent="Requirements";
    list.appendChild(hdr);
    for(const r of reqs){
      const must=/^\[must\]/i.test(r);
      const row=document.createElement("div");
      row.className="todo-row req-row"+(must?" st-working":"");
      const main=document.createElement("button"); main.className="todo-main"; main.disabled=true;
      const ico=document.createElement("span"); ico.className="tico req-ico";
      ico.textContent=must?"!":"·"; ico.title=must?"must":"optional";
      const ttl=document.createElement("span"); ttl.className="ttitle";
      ttl.textContent=r.replace(/^\[(must|should|nice)\]\s*/i,"");
      main.appendChild(ico); main.appendChild(ttl);
      if(r in reqChecks) main.appendChild(chkMark(reqChecks[r]));
      row.appendChild(main);
      list.appendChild(row);
    }
  }
  $("#todoCount").textContent=items.length?done+"/"+items.length:"";
  syncTodoStatus(items);
}
$("#todoToggle").addEventListener("click", ()=>{
  document.body.classList.toggle("todo-collapsed"); syncTodoToggle();
});

let es=null, currentRun=null, pending=null, cur=null;
let chatEpoch=0, loadEpoch=0, sending=false;
function detachChat(){
  chatEpoch++; loadEpoch++;
  sending=false; _pendingRegen=null;
  if(es) es.close();
  es=null; currentRun=null; cur=null; pending=null;
  LS.removeItem("jaynet.activeRun");
  clearTimeout(_syncT);
  sendQueue.length=0; renderQueue();
  expireCards();
}
// JayNet busy-logo trace: cell numbers (1-based, 3x3) in animation order.
const BUSY_PATH=[1,2,5,7,5,3,6,9]; let busyTimer=null, busyStep=0;
let chat = { id:null, cid:null, title:null, saved:false, turns:[] };
let MAX_FILE_MB = 25;                          // per-file upload cap; refreshed from /api/me
// A stable per-chat id used to key the agent's scratch workspace (work_root when
// no project). Uses the server chat id once saved, else a client-minted uuid that
// persists in localStorage so scratch survives across turns/reloads of this chat.
function ensureCid(){
  if(!chat.cid) chat.cid = chat.id || (crypto.randomUUID ? crypto.randomUUID()
    : "c"+Date.now().toString(36)+Math.random().toString(36).slice(2));
  return chat.cid;
}

/* ---------- session persistence (survive a browser refresh) ---------- */
const LS=window.localStorage, CHAT_KEY="jaynet.chat", SET_KEY="jaynet.settings.v2";
function lsGet(k,def){ try{ const v=LS.getItem(k); return v==null?def:JSON.parse(v); }catch(e){ return def; } }
function lsSet(k,v){ try{ LS.setItem(k, JSON.stringify(v)); return true; }catch(e){ return false; } }
function lsDel(k){ try{ LS.removeItem(k); }catch(e){} }

// Composer settings: toggles + per-run budget fields + active project. (Tool
// enable/disable is already persisted server-side, so it's excluded here.)
// Only fields the user EXPLICITLY edited are persisted (dirty-tracking):
// a pre-filled or server-default value must never harden into a permanent
// per-run override — blank must keep meaning "inherit the layered default".
// (v2 key: v1 stored pre-filled values for everyone, poisoning exactly that.)
const _dirty=new Set();
const _TOGGLES=["share","auto","think"];   // pure client prefs: always persist
function collectSettings(){
  const val=id=>{ const e=$("#"+id); return e?e.value:""; };
  const s={ share:$("#share")?.checked, auto:$("#auto")?.checked, think:$("#think")?.checked,
    projectId:(activeProject?activeProject.id:"") };
  for(const id of _dirty){
    const el=$("#"+id); if(!el) continue;
    s[id]= el.type==="checkbox" ? el.checked : val(id);
  }
  return s;
}
function saveSettings(){
  // Merge over the stored object: dirty fields update (blank string deletes —
  // blank = inherit), everything else stays as it was.
  const cur=lsGet(SET_KEY,{})||{};
  const s=collectSettings();
  for(const [k,v] of Object.entries(s)){
    if(v==="" && !_TOGGLES.includes(k) && k!=="projectId") delete cur[k];
    else cur[k]=v;
  }
  lsSet(SET_KEY,cur);
}
function applySettings(){
  const s=lsGet(SET_KEY,null); if(!s) return null;
  const ck=(id,v)=>{ if($(id)&&typeof v==="boolean") $(id).checked=v; };
  ck("#share",s.share); ck("#auto",s.auto); ck("#think",s.think);
  const set=(id,v)=>{ if($(id)&&v!=null&&v!=="") $(id).value=v; };
  for(const [k,v] of Object.entries(s)){
    if(_TOGGLES.includes(k)||k==="projectId") continue;
    _dirty.add(k);                       // stored => user-set once: keep persisting
    if(typeof v==="boolean") ck("#"+k,v); else set("#"+k,v);
  }
  return s;   // projectId applied by the caller after refreshProjects()
}

// Active chat: persisted on every change so a refresh restores it verbatim.
// Verbose per-turn event logs are dropped only if the payload exceeds the quota.
// The same snapshot is ALSO synced to the server (debounced, per user) so the
// session follows the user across browsers/devices — localStorage is now just
// the offline fallback, the server copy is authoritative.
function chatSnapshot(){
  const full=t=>({user_message:t.user_message, answer:t.answer, run_id:t.run_id,
                  status:t.status, trajectory:t.trajectory||"", events:t.events||[],
                  compacted:t.compacted||null, atts:t.atts||[], time:t.time||null,
                  versions:t.versions||null, verIdx:t.verIdx!=null?t.verIdx:null});
  const turns=chat.turns.map(full);
  // Sync the in-flight turn too: a reload or another device needs the original
  // prompt even before the first model event arrives.
  if(pending && currentRun && !chat.turns.some(t=>t.run_id===pending.run_id))
    turns.push(full(pending));
  return { id:chat.id, cid:chat.cid, title:chat.title, saved:chat.saved, turns };
}
function persistChat(){
  // Keep the FULL per-turn timeline so a reload restores tool rows + commentary even
  // for UNSAVED chats (saved chats also rehydrate from the server). If the full payload
  // busts the localStorage quota, degrade gracefully: full events for the last couple of
  // turns, then text-only slim as a last resort. lsSet returns false on quota failure.
  const slim=t=>({user_message:t.user_message, answer:t.answer, run_id:t.run_id,
                  status:t.status, trajectory:t.trajectory||"",
                  compacted:t.compacted||null, atts:t.atts||[], time:t.time||null});
  const snap=chatSnapshot(), base={ id:snap.id, cid:snap.cid, title:snap.title, saved:snap.saved };
  if(!lsSet(CHAT_KEY, { ...base, turns:snap.turns })){
    const n=chat.turns.length, keep=2;                     // quota hit: keep recent turns' events
    if(!lsSet(CHAT_KEY, { ...base, turns:chat.turns.map((t,i)=> i>=n-keep?snap.turns[i]:slim(t)) }))
      lsSet(CHAT_KEY, { ...base, turns:chat.turns.map(slim) });   // last resort: text only
  }
  syncChatServer();
}

// Server-side sync of the active chat (PUT /api/current-chat). Debounced on a
// trailing edge — persistChat fires at turn boundaries, never per stream event.
// An empty chat syncs as chat:null, which clears the server copy everywhere.
// Fire-and-forget: offline just means localStorage-only, as before.
let _syncT=null;
let temporaryChat=false, _pendingRegen=null, _feedbackRatings={};
function syncChatServer(){
  if(temporaryChat) return;
  clearTimeout(_syncT);
  _syncT=setTimeout(()=>{
    const empty=!chat.turns.length && !chat.id && !chat.cid;
    fetch("/api/current-chat",{method:"PUT",headers:{"content-type":"application/json"},
      body:JSON.stringify({ chat: empty?null:chatSnapshot(),
                            active_run: LS.getItem("jaynet.activeRun") })})
      .catch(()=>{});
  },400);
}

// A /compact summary turn must survive save + reload: the server copy of a
// turn stores only the standard fields, but its run_finish event carries the
// compact payload — derive the meta from there when the field itself is gone.
function compactMetaOf(t){
  if(t.compacted) return t.compacted;
  for(const ev of (t.events||[])) if(ev.type==="run_finish" && ev.data && ev.data.compact){
    const c=ev.data.compact;
    return {dropped:c.dropped_messages||0, kept:c.kept_messages||0, instruction:c.instruction||""};
  }
  return null;
}
function normTurn(t){
  return { user_message:t.user_message, answer:t.answer, run_id:t.run_id,
    status:t.status, trajectory:t.trajectory||"", events:t.events||[],
    compacted:compactMetaOf(t), atts:t.atts||[], time:t.time||null };
}

// Re-render the whole current chat into the log (shared by loadChat + restore).
function renderChatTurns(){
  log.innerHTML=""; cur=null; pending=null; currentRun=null; clearTodos();
  chat.turns.forEach((t,i)=>{
    if(i>0) sep(turnLabel(i+1, t.time));
    addMsg(t.user_message,"user", t.atts);
    const c2=startResponse();
    let fin=null;
    for(const ev of (t.events||[])){ if(ev.type==="run_finish") fin=ev.data; else applyEvent(c2, ev); }
    finalize(c2, fin || {answer:t.answer, status:t.status, budget:{}}, i);
    attachTurnActions(c2);
  });
  renderCtxMeter();
}

/* ---- edit a fired prompt / retry an empty one ------------------------------
   Both drop the turn AND everything after it, put the prompt back in the
   composer; retry also resends immediately. Turns are client-owned and pushed
   wholesale (POST /api/chats + PUT /api/current-chat), so truncation here is
   authoritative everywhere after persistChat(). */
async function truncateTo(i, resend){
  if(currentRun || sending){ setStatus("stop the run first", true); return; }
  const t=chat.turns[i]; if(!t) return;
  const after=chat.turns.length-i-1;
  if(after>0 && !(await dlgConfirm(
      "Editing drops the "+after+" later turn"+(after>1?"s":"")+
      " — the chat continues from your edited prompt."))) return;
  chat.turns.length=i;
  renderChatTurns(); persistChat(); syncIfSaved();
  _histShow(t.user_message||"");
  if(resend) $("#form").requestSubmit();
}
/* ---- regenerate (preserving version history) + fork/branch chat ------------ */
async function regenerateTurn(i){
  if(currentRun || sending){ setStatus("stop the run first", true); return; }
  const t=chat.turns[i]; if(!t) return;
  const after=chat.turns.length-i-1;
  if(after>0 && !(await dlgConfirm(
      "Regenerating drops the "+after+" later turn"+(after>1?"s":"")+
      " — previous answer stays in this turn's version switcher."))) return;
  const prevVers = Array.isArray(t.versions) && t.versions.length
    ? t.versions.slice()
    : [{answer:t.answer||"", events:t.events||[], status:t.status||"ok", run_id:t.run_id||null, time:t.time||null}];
  _pendingRegen={versions:prevVers};
  chat.turns.length=i;
  renderChatTurns(); persistChat();
  _histShow(t.user_message||"");
  $("#form").requestSubmit();
}

function switchTurnVersion(i, delta){
  if(currentRun || sending) return;
  const t=chat.turns[i];
  if(!t || !Array.isArray(t.versions) || t.versions.length<2) return;
  const curIdx = t.verIdx!=null ? t.verIdx : (t.versions.length-1);
  const nextIdx = Math.max(0, Math.min(t.versions.length-1, curIdx+delta));
  if(nextIdx===curIdx) return;
  const v=t.versions[nextIdx];
  t.verIdx=nextIdx; t.answer=v.answer||""; t.events=v.events||[];
  t.status=v.status||"ok"; t.run_id=v.run_id||null;
  renderChatTurns(); persistChat(); syncIfSaved();
}

function forkFromTurn(i){
  if(currentRun || sending){ setStatus("stop the run first", true); return; }
  const sliced=chat.turns.slice(0, i+1).map(t=>JSON.parse(JSON.stringify(t)));
  const baseTitle=(chat.title||"Chat").replace(/\s*\(branch\)$/,"");
  chat={ id:null, cid:null, title:baseTitle+" (branch)", saved:false, turns:sliced };
  updateSaveBtn(); renderChatTurns(); persistChat();
  toast("branched chat from turn "+(i+1));
}

async function rateTurn(runId, rating, upBtn, dnBtn){
  if(!runId) return;
  const next = _feedbackRatings[runId]===rating ? "" : rating;
  try{
    const r=await fetch("/api/feedback",{method:"POST",headers:{"content-type":"application/json"},
      body:JSON.stringify({run_id:runId, rating:next})});
    if(!r.ok) return;
    if(next) _feedbackRatings[runId]=next; else delete _feedbackRatings[runId];
    upBtn.classList.toggle("fb-on", next==="up");
    dnBtn.classList.toggle("fb-on", next==="down");
  }catch(_){}
}

/* Rounded-button row right after a finished response: version switcher, ⧉ copy,
   ↻ regenerate, ⑂ fork, ✎ edit, and 👍/👎 feedback. */
function attachTurnActions(c){
  if(!c || c.turnIdx==null || c.turnIdx>=chat.turns.length) return;
  const t=chat.turns[c.turnIdx];
  if(!t || t.compacted) return;
  const row=document.createElement("div"); row.className="turnacts";
  if(Array.isArray(t.versions) && t.versions.length>1){
    const curV=(t.verIdx!=null?t.verIdx:t.versions.length-1);
    const nav=document.createElement("span"); nav.className="ver-nav";
    const bp=document.createElement("button"); bp.type="button"; bp.textContent="◀"; bp.disabled=curV<=0;
    bp.onclick=()=>switchTurnVersion(c.turnIdx,-1);
    const lbl=document.createElement("span"); lbl.textContent=(curV+1)+"/"+t.versions.length;
    const bn=document.createElement("button"); bn.type="button"; bn.textContent="▶"; bn.disabled=curV>=t.versions.length-1;
    bn.onclick=()=>switchTurnVersion(c.turnIdx,1);
    nav.append(bp,lbl,bn);
    row.appendChild(nav);
  }
  if(!c.emptyAnswer && t.answer){
    const cp=document.createElement("button");
    cp.className="turnbtn"; cp.type="button"; cp.textContent="⧉ copy";
    cp.title="copy answer markdown (Alt+L copies latest)";
    cp.onclick=()=>_copyText(t.answer);
    row.appendChild(cp);
  }
  const rg=document.createElement("button");
  rg.className="turnbtn"; rg.type="button"; rg.textContent=c.emptyAnswer?"↻ retry":"↻ regenerate";
  rg.title="regenerate this reply (keeps previous version in history)";
  rg.onclick=()=>regenerateTurn(c.turnIdx);
  row.appendChild(rg);

  const fk=document.createElement("button");
  fk.className="turnbtn"; fk.type="button"; fk.textContent="⑂ fork";
  fk.title="branch a new chat from this turn (keeps original intact)";
  fk.onclick=()=>forkFromTurn(c.turnIdx);
  row.appendChild(fk);

  const ed=document.createElement("button");
  ed.className="turnbtn"; ed.type="button"; ed.textContent="✎ edit";
  ed.title="edit this prompt (drops later turns; attachments are not re-sent)";
  ed.onclick=()=>truncateTo(c.turnIdx,false);
  row.appendChild(ed);

  if(t.run_id){
    const curR=_feedbackRatings[t.run_id]||"";
    const up=document.createElement("button"); up.className="turnbtn"+(curR==="up"?" fb-on":"");
    up.type="button"; up.textContent="👍"; up.title="good response";
    const dn=document.createElement("button"); dn.className="turnbtn"+(curR==="down"?" fb-on":"");
    dn.type="button"; dn.textContent="👎"; dn.title="needs improvement";
    up.onclick=()=>rateTurn(t.run_id,"up",up,dn);
    dn.onclick=()=>rateTurn(t.run_id,"down",up,dn);
    row.append(up, dn);
  }
  c.root.insertAdjacentElement("afterend", row);
}

/* ---------- context meter (bottom-right): estimated brain window fill ----------
   Calibrated, not guessed: each run_finish reports the FIRST model turn's real
   prompt_tokens (system + tools + history + message). Subtracting the chat text
   we sent yields the fixed overhead; the live estimate is overhead + current
   history chars/4. /compact drops the history term, so the meter falls. */
let ctxOH=null, ctxWin=0;
function histChars(){
  let n=0;
  for(const t of chat.turns){
    if(t.compacted){ n+=(t.answer||"").length+160; continue; }   // wrapper + summary
    n+=(t.user_message||"").length+(t.answer||"").length;
  }
  return n;
}
function renderCtxMeter(){
  const el=$("#ctxMeter"); if(!el) return;
  const lbl=el.querySelector(".lbl"), fill=el.querySelector(".bar i");
  if(ctxOH==null && !chat.turns.length){ el.hidden=true; return; }
  const est=(ctxOH||0)+histChars()/4;
  let s="ctx ~"+fmtTok(est);
  let pct=null;
  if(ctxWin){
    pct=est/ctxWin*100;
    s+="/"+fmtTok(ctxWin)+" · "+Math.round(pct)+"%";
    el.classList.toggle("warn", pct>=60 && pct<80);
    el.classList.toggle("hot", pct>=80);   // matches the loop's warn_fraction nudge
  }
  fill.style.width=pct==null?"0%":Math.min(100,pct)+"%";
  lbl.textContent=s; el.hidden=false;
}

/* ---------- auth + tools panel ---------- */
async function api(p,o){ const r=await fetch(p,o); if(r.status===401){ location.href="/login"; throw new Error("unauth"); } return r; }
async function loadMe(){
  try{
    const me=await (await api("/api/me")).json();
    _meData=me;                                   // slash preview: /imp completion
    $("#who").textContent=me.username;
    const mmWho=$("#mmWho"); if(mmWho) mmWho.textContent=me.username;   // mobile ⋯ menu
    if(me.is_admin) document.querySelectorAll(".adminlink").forEach(el=>el.style.display="");
    if(me.is_admin) document.querySelectorAll(".qs-admin-only").forEach(el=>el.style.display="");
    // Per-run budget controls stay BLANK: blank = inherit. The placeholder
    // shows the effective default — the user's saved account default when set,
    // else the admin-set house default. (Pre-filling values here used to turn
    // into a permanent per-run override on the next settings save.)
    const b=me.budget||{}, eff=me.budget_defaults||{};
    const pw=(id,uv,hv)=>{ const v=(uv!=null)?uv:hv; if(v!=null && $(id)) $(id).placeholder=String(v); };
    pw("#bMaxIter",b.max_iterations,eff.max_iterations);
    const wall=(b.max_wall_clock_s!=null?b.max_wall_clock_s:eff.max_wall_clock_s);
    pw("#bWall",null,wall===0?"off (0)":wall);
    pw("#bCost",b.max_cost_usd,eff.max_cost_usd);
    pw("#bTok",b.max_total_tokens,eff.max_total_tokens);
    pw("#bSubIter", me.sub_iterations_default);
    // Context/parallel toggles initialise from the HOUSE default, so an
    // untouched browser sends exactly what the config intends (a flipped
    // toggle is dirty-tracked and then persists per browser).
    const rd=me.run_defaults||{};
    if($("#cCompact") && rd.compaction_enabled!=null) $("#cCompact").checked=!!rd.compaction_enabled;
    if($("#cParallel") && rd.parallel_enabled!=null) $("#cParallel").checked=!!rd.parallel_enabled;
    // Advanced knobs: placeholder = effective house default (blank = inherit).
    const smp=rd.sampling||{};
    pw("#sTemp",null,smp.temperature); pw("#sTopP",null,smp.top_p);
    pw("#sTopK",null,smp.top_k); pw("#sRepeat",null,smp.repeat_penalty);
    pw("#sSeed",null,smp.seed);
    pw("#cMaxChars",null,rd.max_result_chars); pw("#cKeepLast",null,rd.keep_last);
    pw("#aThresh",null,rd.architect_threshold);
    if($("#aPlanMode")) $("#aPlanMode").value=rd.architect_mode||"";
    if(me.max_file_mb) MAX_FILE_MB=me.max_file_mb;
    // Impersonator badge (/imp) + 1-click header model switcher
    const imp=me.brain_override||{}, ic=$("#impChip");
    if(ic){
      if(imp.alias){
        ic.hidden=false;
        ic.querySelector(".chip-name").textContent=(imp.kind==="cloud"?"☁ ":"")+"imp: "+(imp.label||imp.alias);
      }else ic.hidden=true;
    }
    populateModelSwitcher(me);
    renderGoalChip(me.goal||null);
    // Per-user "save chats by default" pref — auto-save after each run when on.
    try{ saveChatsDefault=!!(await (await api("/api/account/save-chats-default")).json()).enabled; }catch(_){}
    try{ _feedbackRatings=(await (await api("/api/feedback")).json()).ratings||{}; }catch(_){}
  }catch(e){}
}
/* ---------- 1-click model switcher, temp chat & export chat ---------- */
function populateModelSwitcher(me){
  const sel=$("#modelSelect"); if(!sel) return;
  const im=(me&&me.imp_models)||{local:[],cloud:[]};
  const defName=(me&&me.brain_model)||"default brain";
  sel.innerHTML="";
  const optDef=document.createElement("option");
  optDef.value=""; optDef.textContent="brain: "+defName.replace(/\.gguf$/i,"").slice(0,26);
  sel.appendChild(optDef);
  if((im.local||[]).length){
    const g=document.createElement("optgroup"); g.label="Local presets";
    for(const n of im.local){ const o=document.createElement("option"); o.value=n; o.textContent=n; g.appendChild(o); }
    sel.appendChild(g);
  }
  if((im.cloud||[]).length){
    const g=document.createElement("optgroup"); g.label="Cloud models (leaves box)";
    for(const n of im.cloud){ const o=document.createElement("option"); o.value=n; o.textContent="☁ "+n; g.appendChild(o); }
    sel.appendChild(g);
  }
  const imp=(me&&me.brain_override)||{};
  sel.value=imp.preset || imp.label || imp.alias || "";
}
$("#modelSelect")?.addEventListener("change", async ()=>{
  const sel=$("#modelSelect"); const target=sel.value;
  setStatus(target?("switching to "+target+"…"):"restoring default brain…", true);
  try{
    let r=await fetch("/api/chat/model",{method:"POST",headers:{"content-type":"application/json"},
      body:JSON.stringify({target})});
    if(r.status===409){
      const j=await r.json().catch(()=>({}));
      const msg=(j.detail&&j.detail.message)||("Switch to cloud model "+target+"? Chat data leaves this box.");
      if(!(await dlgConfirm(msg, {yes:"switch to cloud"}))){ await loadMe(); setStatus("idle", false); return; }
      r=await fetch("/api/chat/model",{method:"POST",headers:{"content-type":"application/json"},
        body:JSON.stringify({target, confirm:true})});
    }
    const j=await r.json().catch(()=>({}));
    if(!r.ok){ toast(j.detail||"could not switch model"); await loadMe(); setStatus("idle", false); return; }
    await loadMe(); loadModels();
    setStatus(target?("model: "+target):"default brain active", false);
  }catch(err){ toast("model switch failed: "+err.message); setStatus("idle", false); }
});

$("#tempBtn")?.addEventListener("click", ()=>{
  temporaryChat=!temporaryChat;
  const b=$("#tempBtn");
  b.classList.toggle("on", temporaryChat);
  b.setAttribute("aria-pressed", String(temporaryChat));
  const st=$("#tempState"); if(st) st.textContent=temporaryChat?"on":"off";
  $("#chatMenuBtn")?.classList.toggle("has-state", temporaryChat);
  b.title=temporaryChat
    ? "Temporary chat ON — no auto-save, no server sync, no memory writes"
    : "Temporary chat (off) — disable auto-save, cross-device sync, and memory writes";
  toast(temporaryChat ? "temporary chat on (private, not auto-saved)" : "temporary chat off");
});

/* Header chat-actions submenu (next to always-visible New chat button) */
(function initChatMenu(){
  const btn=$("#chatMenuBtn"), pop=$("#chatMenuPop"); if(!btn||!pop) return;
  const close=()=>{ pop.hidden=true; btn.setAttribute("aria-expanded","false"); };
  btn.addEventListener("click",(e)=>{ e.stopPropagation();
    pop.hidden=!pop.hidden; btn.setAttribute("aria-expanded",String(!pop.hidden)); });
  pop.addEventListener("click",()=>{ close(); });
  document.addEventListener("click",(e)=>{
    if(!pop.hidden && e.target!==btn && !btn.contains(e.target) && !pop.contains(e.target)) close(); });
  document.addEventListener("keydown",(e)=>{ if(e.key==="Escape" && !pop.hidden) close(); });
})();

$("#exportBtn")?.addEventListener("click", async ()=>{
  if(!chat.turns.length){ toast("nothing to export yet"); return; }
  const asJson = await dlgConfirm("Export format: click OK for Markdown (.md), or Cancel for JSON (.json).",
    {yes:"Markdown (.md)", no:"JSON (.json)", danger:false});
  const base=(chat.title||"jaynet-chat").replace(/[^a-z0-9_-]+/gi,"-").replace(/^-+|-+$/g,"").slice(0,48)||"jaynet-chat";
  if(asJson){
    const lines=["# "+(chat.title||"JayNet Chat"),""];
    chat.turns.forEach((t,i)=>{
      lines.push("## Turn "+(i+1)+(t.time?(" · "+t.time):""));
      lines.push("**User:**\n\n"+(t.user_message||""));
      lines.push("\n**JayNet:**\n\n"+(t.answer||""));
      lines.push("\n---\n");
    });
    _downloadText(lines.join("\n"), base+".md");
  } else {
    _downloadText(JSON.stringify({title:chat.title||"JayNet Chat", exported_at:new Date().toISOString(),
      turns:chat.turns.map(t=>({user_message:t.user_message, answer:t.answer, time:t.time, status:t.status}))}, null, 2), base+".json");
  }
});

// Per-run sub-agent (agent.spawn) budget override. Blank => server/config default.
function subBudgetOverride(){
  const it=parseInt($("#bSubIter").value,10);
  return (Number.isFinite(it)&&it>0) ? {max_iterations:it} : null;
}

// Per-run budget overrides. Blank field => no override (server config default is used).
function archThreshold(){   // legacy model-rated planning nudge (0-4, 0=off)
  const n=parseInt($("#aThresh").value,10);
  return (Number.isFinite(n) && n>=0 && n<=4) ? n : null;
}
function archMode(){
  const m=$("#aPlanMode")?.value;
  return ["auto","plan","direct"].includes(m) ? m : null;
}
function budgetOverrides(){
  const o={};
  const it=parseInt($("#bMaxIter").value,10); if(Number.isFinite(it)&&it>0) o.max_iterations=it;
  const w=parseFloat($("#bWall").value);      if(Number.isFinite(w)&&w>0)  o.max_wall_clock_s=w;
  const c=parseFloat($("#bCost").value);      if(Number.isFinite(c)&&c>=0) o.max_cost_usd=c;
  const t=parseInt($("#bTok").value,10);      if(Number.isFinite(t)&&t>0)  o.max_total_tokens=t;
  return Object.keys(o).length?o:null;
}
/* Per-run context overrides (compaction + parallel exec) from the Run options.
   Toggles always send: they are initialised from the house default at boot and
   only deviate when the user flipped them (dirty-tracked), so the sent value is
   always the intended one. Numbers only when set (blank = inherit). */
function compactionOverride(){
  const c={ enabled: $("#cCompact")?.checked };
  const mc=parseInt($("#cMaxChars").value,10); if(Number.isFinite(mc)&&mc>0) c.max_result_chars=mc;
  const kl=parseInt($("#cKeepLast").value,10); if(Number.isFinite(kl)&&kl>=0) c.keep_last=kl;
  return c;
}
function parallelOverride(){ return { enabled: $("#cParallel")?.checked }; }
/* Per-run sampler overrides. Only fields the user actually sets are sent; blanks
   fall through to the configured/server default (no restart needed either way). */
function samplingOverride(){
  const o={};
  const t=parseFloat($("#sTemp").value);   if(Number.isFinite(t)&&t>=0) o.temperature=t;
  const p=parseFloat($("#sTopP").value);   if(Number.isFinite(p)&&p>=0) o.top_p=p;
  const k=parseInt($("#sTopK").value,10);  if(Number.isFinite(k)&&k>=0) o.top_k=k;
  const r=parseFloat($("#sRepeat").value); if(Number.isFinite(r)&&r>=0) o.repeat_penalty=r;
  const s=parseInt($("#sSeed").value,10);  if(Number.isFinite(s))      o.seed=s;
  return Object.keys(o).length?o:null;
}
$("#logout").onclick=async()=>{ try{ await fetch("/api/logout",{method:"POST"}); }catch(e){}
  // FE-1: signing out must sign the DATA out too — the persisted transcript
  // (tool args + result previews) and prompt history would otherwise stay
  // readable in this browser profile after logout.
  try{ ["jaynet.chat","jaynet.inputHistory","jaynet.activeRun",...Object.keys(localStorage).filter(k=>k.startsWith("jaynet.draft."))].forEach(k=>localStorage.removeItem(k)); }catch(e){}
  location.href="/login"; };

/* ---------- side panels: collapse on desktop, drawers on mobile ---------- */
function isNarrow(){ return innerWidth<=900; }
function closeDrawers(){ document.body.classList.remove("show-chats","show-tools","show-proj"); }
function drawer(name){ const cls="show-"+name, on=document.body.classList.contains(cls);
  closeDrawers(); if(!on) document.body.classList.add(cls); }   // mobile: one drawer at a time
$("#chatsToggle").addEventListener("click", ()=>{
  if(isNarrow()) drawer("chats"); else document.body.classList.toggle("collapse-chats");
});
/* Mobile ⋯ menu (≤900px): the header hides the title/status/username and the
   action buttons to stay on one line; this popover delegates to the same
   actions and mirrors the username + nerd-mode state. */
(function initMoreMenu(){
  const btn=$("#moreBtn"), pop=$("#morePop"); if(!btn||!pop) return;
  const close=()=>{ pop.hidden=true; btn.setAttribute("aria-expanded","false"); };
  btn.addEventListener("click",(e)=>{ e.stopPropagation();
    pop.hidden=!pop.hidden; btn.setAttribute("aria-expanded",String(!pop.hidden)); });
  document.addEventListener("click",(e)=>{
    if(!pop.hidden && e.target!==btn && !btn.contains(e.target) && !pop.contains(e.target)) close(); });
  document.addEventListener("keydown",(e)=>{ if(e.key==="Escape" && !pop.hidden) close(); });
  const go=(id,fn)=>{ const el=$(id); if(el) el.addEventListener("click",()=>{ close(); fn(); }); };
  go("#mmFlag",()=>$("#flagBtn").click());
  go("#mmLogout",()=>$("#logout").click());
  go("#mmAdmin",()=>{}); go("#mmAccount",()=>{});   // links — just close the popover
})();

/* ---------- quick-settings popover (left of the send button) ---------- */
(function initQuickSettings(){
  const btn=$("#qsBtn"), pop=$("#qsPop"); if(!btn||!pop) return;
  const close=()=>{ pop.hidden=true; btn.setAttribute("aria-expanded","false"); };
  const open =()=>{ pop.hidden=false; btn.setAttribute("aria-expanded","true"); };
  btn.addEventListener("click", (e)=>{ e.stopPropagation(); pop.hidden?open():close(); });
  document.addEventListener("click", (e)=>{
    if(!pop.hidden && e.target!==btn && !btn.contains(e.target) && !pop.contains(e.target)) close(); });
  document.addEventListener("keydown", (e)=>{ if(e.key==="Escape" && !pop.hidden) close(); });
  // Advanced disclosure: collapsed by default, remembered per browser.
  const advBtn=$("#qsAdvBtn"), adv=$("#qsAdv");
  if(advBtn&&adv){
    const setAdv=(on)=>{ adv.hidden=!on; advBtn.setAttribute("aria-expanded",String(on));
      advBtn.textContent=on?"advanced ▾":"advanced ▸";
      try{ localStorage.setItem("jaynet.qsAdv",on?"1":"0"); }catch(_){} };
    advBtn.addEventListener("click",()=>setAdv(adv.hidden));
    try{ if(localStorage.getItem("jaynet.qsAdv")==="1") setAdv(true); }catch(_){}
  }
})();
/* When settings change elsewhere (the account Settings tab writes the same
   localStorage key), re-apply them here so both views stay in sync. */
window.addEventListener("storage", (e)=>{ if(e.key===SET_KEY) applySettings(); });
$("#drawerScrim").addEventListener("click", closeDrawers);
addEventListener("keydown", e=>{ if(e.key==="Escape") closeDrawers(); });
chatList.addEventListener("click", ()=>{ if(isNarrow()) closeDrawers(); });
/* side panels start collapsed (desktop) — except the chat list on the very
   first visit, so a new user discovers saved chats + projects at least once;
   mobile shows them as drawers anyway */
let _firstVisit=false;
try{ _firstVisit=!localStorage.getItem("jaynet.visited"); localStorage.setItem("jaynet.visited","1"); }catch(_){}
document.body.classList.add("collapse-tools");
if(!_firstVisit) document.body.classList.add("collapse-chats");

/* ---------- resizable panels (drag the inner edge; widths persist) ---------- */
(function(){
  const root=document.documentElement, KEY="jaynet.panels";
  try{ const w=JSON.parse(LS.getItem(KEY)||"{}");
       for(const [v,px] of Object.entries(w)) root.style.setProperty(v, px+"px"); }catch(_){}
  const MIN={"--sidew":190,"--projw":260,"--toolw":190}, MAX=860;
  function persist(v,px){ let w={}; try{ w=JSON.parse(LS.getItem(KEY)||"{}"); }catch(_){}
    w[v]=px; LS.setItem(KEY, JSON.stringify(w)); }
  function cur(v){ return parseInt(getComputedStyle(root).getPropertyValue(v))||300; }
  for(const h of document.querySelectorAll(".resizer")){
    h.addEventListener("pointerdown", e=>{
      if(isNarrow()) return;                      // drawers on mobile — no resize
      e.preventDefault();
      const v=h.dataset.var, left=h.classList.contains("resizer-l");
      const x0=e.clientX, w0=cur(v), min=MIN[v]||200;
      h.classList.add("dragging"); document.body.classList.add("resizing");
      h.setPointerCapture(e.pointerId);
      const move=ev=>{ const dx=left?(x0-ev.clientX):(ev.clientX-x0);
        root.style.setProperty(v, Math.max(min,Math.min(MAX,Math.round(w0+dx)))+"px"); };
      const up=()=>{ h.releasePointerCapture(e.pointerId);
        h.removeEventListener("pointermove",move); h.removeEventListener("pointerup",up);
        h.classList.remove("dragging"); document.body.classList.remove("resizing");
        persist(v, cur(v)); };
      h.addEventListener("pointermove",move); h.addEventListener("pointerup",up);
    });
  }
})();

/* ---------- loaded-models footer (orchestrator + specialist) ---------- */
async function loadModels(){
  const foot=$("#modelsFoot"); if(!foot) return;
  let m; try{ m=await (await api("/api/models")).json(); }catch(_){ foot.innerHTML=""; return; }
  foot.innerHTML="";
  const add=(label,info)=>{
    if(!info) return;
    const row=document.createElement("div"); row.className="mrow";
    const dot=document.createElement("span");
    dot.className="mdot"+(info.online===true?" on":info.standby?" standby":info.online===false?" off":"");
    const lab=document.createElement("span"); lab.className="mlabel"; lab.textContent=label;
    const nm=document.createElement("span"); nm.className="mname";
    let display=info.model||info.alias||"—";
    if(info.replicas!=null){
      display=info.replicas>0
        ? `${display} · ${info.replicas}×${info.slots_per_replica||1}`
        : `${display} · standby`;
    }
    nm.textContent=display;
    // Hover tooltip: alias + the model's present settings + liveness.
    const lines=[];
    if(info.alias && info.alias!==info.model) lines.push("alias: "+info.alias);
    const s=info.settings||{};
    for(const k of Object.keys(s)) lines.push(k+": "+s[k]);
    lines.push("status: "+(info.online===false?"offline":info.online===true?"online":info.standby?"standby":"unknown"));
    const tip=lines.join("\n");
    row.title=tip; nm.title=tip; dot.title=tip;   // hover anywhere on the row
    row.append(dot,lab,nm); foot.appendChild(row);
  };
  add("brain", m.orchestrator); add("specialist", m.specialist);
  if(m.swarm) add("swarm", m.swarm);
  if(m.chat && (CHAT_MODE || m.chat.online)) add("chat", m.chat);
}
let _modelsRefreshTimer=null;
function scheduleModelsRefresh(){
  if(_modelsRefreshTimer) return;
  _modelsRefreshTimer=setTimeout(()=>{ _modelsRefreshTimer=null; loadModels(); }, 800);
}

/* 2FA enrollment/disable now lives on the dedicated account page (/account). */

/* ---------- basic rendering ---------- */
function addMsg(text, cls, atts){
  const d=document.createElement("div"); d.className="msg "+cls; d.textContent=text;
  if(atts && atts.length) d.appendChild(renderAtts(atts));
  log.appendChild(d); stick(); return d;
}
function renderAtts(atts){
  const w=document.createElement("div"); w.className="atts";
  for(const a of atts){
    if(a.kind==="image"){ const im=document.createElement("img"); im.src="/api/upload/"+a.id; im.alt=a.name; im.title=a.name+" — click to enlarge"; w.appendChild(im); }
    else { const f=document.createElement("span"); f.className="f"; f.textContent=a.name; w.appendChild(f); }
  }
  return w;
}
/* attachment lightbox: click a thumbnail (message attachments or composer
   chips) → full-screen view; click anywhere or Esc to close. */
document.addEventListener("click", e=>{
  const img=e.target.closest && e.target.closest(".msg .atts img, #chips .chip img");
  if(!img || !img.src) return;
  const ov=document.createElement("div"); ov.className="lightbox";
  const big=document.createElement("img"); big.src=img.src; big.alt=img.alt||"attachment";
  ov.appendChild(big);
  const close=()=>{ ov.remove(); document.removeEventListener("keydown", esc); };
  function esc(ev){ if(ev.key==="Escape") close(); }
  ov.onclick=close;
  document.addEventListener("keydown", esc);
  document.body.appendChild(ov);
});
function fmtSize(n){ return n<1024?n+" B":(n<1048576?(n/1024).toFixed(0)+" KB":(n/1048576).toFixed(1)+" MB"); }
function fmtClock(iso){ if(!iso) return ""; const d=new Date(iso);
  return isNaN(d) ? "" : d.toLocaleTimeString([], {hour:"2-digit", minute:"2-digit"}); }
function turnLabel(n, iso){ const t=fmtClock(iso);
  return "— turn "+n+(t?" · "+t:"")+" —"; }
function sep(t){ const d=document.createElement("div"); d.className="turnsep"; d.textContent=t; log.appendChild(d); }
function setStatus(s, live){ $("#status").textContent=s; $("#dot").classList.toggle("live",!!live);
  const f=$("#form"); if(f) f.classList.toggle("running",!!live);
  const send=$("#send"); if(send){ send.disabled=false;
    send.title=live?"Stop run — type + Enter to queue a follow-up":"Send";
    send.setAttribute("aria-label",live?"Stop run (typing queues a follow-up)":"Send"); }
  if(live) startBusy(); else stopBusy(); }
/* trace the JayNet logo through BUSY_PATH while a run is live */
function startBusy(){ if(busyTimer) return;
  const cells=document.querySelectorAll("#busy span"); if(!cells.length) return;
  busyStep=0;
  const tick=()=>{ cells.forEach(c=>c.classList.remove("on"));
    const n=BUSY_PATH[busyStep % BUSY_PATH.length]; const el=cells[n-1];
    if(el) el.classList.add("on"); busyStep++; };
  tick(); busyTimer=setInterval(tick, 230); }
function stopBusy(){ if(busyTimer){ clearInterval(busyTimer); busyTimer=null; }
  document.querySelectorAll("#busy span").forEach(c=>c.classList.remove("on")); }
function esc(o){ return JSON.stringify(o,null,2); }
function prettyResult(raw){
  // Tool results arrive as the JSON envelope {"status":"ok","result":…}. Unwrap it so
  // the row shows the actual result: a plain string as text, structured data as clean
  // indented JSON — not the raw one-line envelope blob.
  if(!raw) return "";
  try{
    const o=JSON.parse(raw);
    const r=(o && typeof o==="object" && !Array.isArray(o) && ("result" in o)) ? o.result : o;
    if(r==null) return "";
    return (typeof r==="string") ? r : JSON.stringify(r, null, 2);
  }catch(e){ return raw; }   // not JSON (already human text) → show as-is
}
function fmtUsd(x){ return "$"+Number(x||0).toFixed(4); }
function fmtTok(n){ n=Number(n||0); return n>=1000?(n/1000).toFixed(n>=10000?0:1)+"k":String(n); }

/* ---------- a response block: a visible timeline (commentary + the tool calls
   it triggered, pinned together) ending in the final answer ---------- */
function startResponse(){
  const root=document.createElement("div"); root.className="resp";
  const flow=document.createElement("div"); flow.className="flow";
  const foot=document.createElement("div"); foot.className="foot"; foot.textContent="running…";
  root.append(flow, foot);
  log.appendChild(root); stick();
  return { root, flow, foot,
           cur:null, curCalls:null, pending:[], ticker:null,
           toolCount:0, turns:0, model:null,
           llmLive:null, reasonLive:null, prefill:null, agents:null,
           badge:null, lastCost:null };
}
let DEBUG_MODE=false;
function setDebug(on){
  DEBUG_MODE=!!on;
  const cb=$("#cDebug"); if(cb && cb.checked!==DEBUG_MODE) cb.checked=DEBUG_MODE;
  document.body.classList.toggle("debug-on",DEBUG_MODE);
  try{ localStorage.setItem("debugMode",DEBUG_MODE?"1":"0"); }catch(_){}
}
(function(){
  const cb=$("#cDebug"); if(cb) cb.onchange=()=>setDebug(cb.checked);
  try{ if(localStorage.getItem("debugMode")==="1") setDebug(true); }catch(_){}
  // Ctrl+D toggles debug mode (overrides the browser bookmark shortcut here).
  // Admin-only, matching the ⚙ toggle's visibility — the diagnostics view is
  // an admin affordance, so the shortcut must not lie to other users.
  document.addEventListener("keydown",e=>{
    if(e.ctrlKey && !e.shiftKey && !e.altKey && (e.key==="d"||e.key==="D")){
      if(!(_meData&&_meData.is_admin)) return;
      e.preventDefault(); setDebug(!DEBUG_MODE);
    }
  });
})();
/* light theme — "jaynet.theme": dark (default when unset/invalid) | light |
   system (follows the OS, live via matchMedia). Applied as body.light; app.css
   carries the override layer. Mirrors the picker in account → Settings. */
const THEME_KEY="jaynet.theme";
const themeMq=window.matchMedia?matchMedia("(prefers-color-scheme: light)"):null;
function themeGet(){ try{ const v=localStorage.getItem(THEME_KEY); return (v==="light"||v==="system")?v:"dark"; }catch(_){ return "dark"; } }
function applyTheme(){
  const t=themeGet();
  document.body.classList.toggle("light", t==="light" || (t==="system" && !!(themeMq && themeMq.matches)));
}
applyTheme();
if(themeMq){ const mqFlip=()=>{ if(themeGet()==="system") applyTheme(); };
  if(themeMq.addEventListener) themeMq.addEventListener("change",mqFlip);
  else if(themeMq.addListener) themeMq.addListener(mqFlip); }
/* nerd mode — CLI vibe: flat log lines, monospace, ❯ prompt glyphs. Pure CSS
   overlay gated on body.nerd, configured in Account → Appearance → Chat style
   (default ON; "0" = chat bubbles). */
let NERD_MODE=false;
function setNerd(on){
  NERD_MODE=!!on;
  document.body.classList.toggle("nerd",NERD_MODE);
  try{ localStorage.setItem("nerdMode",NERD_MODE?"1":"0"); }catch(_){}
}
(function(){
  try{ if(localStorage.getItem("nerdMode")!=="0") setNerd(true); }catch(_){ setNerd(true); }
})();
/* session mode — orch (brain + specialists) vs. chat (local-chat model). */
let CHAT_MODE=false, _modeSwitching=false, _chatModeInfo={};
function applyChatModeUI(){
  const on=!!CHAT_MODE;
  document.body.classList.toggle("chat-mode", on);
  const w=$("#modeWrap"), bo=$("#modeOrch"), bc=$("#modeChat");
  if(w) w.classList.toggle("switching", _modeSwitching);
  if(bo){ bo.classList.toggle("active", !on); bo.setAttribute("aria-pressed", String(!on)); bo.disabled=_modeSwitching; }
  if(bc){
    bc.classList.toggle("active", on);
    bc.setAttribute("aria-pressed", String(on));
    bc.disabled=_modeSwitching;
    const p=_chatModeInfo.active_preset || _chatModeInfo.chat_preset || "";
    bc.title=p ? ("Chat mode ("+p+")") : "Chat mode (no local-chat preset configured)";
  }
  const inp=$("#input");
  if(inp) inp.dataset.ph=on ? "Chat or brainstorm…" : "Ask, if you dare…";
}
async function loadChatMode(){
  try{
    const r=await api("/api/chat/mode");
    if(!r.ok) return;
    _chatModeInfo=await r.json();
    CHAT_MODE=(_chatModeInfo.mode==="chat");
    applyChatModeUI();
  }catch(_){}
}
async function switchChatMode(target){
  if(_modeSwitching) return;
  const want=(target==="chat");
  if(want===CHAT_MODE) return;
  if(currentRun || sending){ toast("Wait for the active run to finish before switching mode."); return; }
  _modeSwitching=true;
  applyChatModeUI();
  setStatus(want ? "loading chat model…" : "restoring orch brain…", true);
  try{
    const r=await fetch("/api/chat/mode",{method:"POST",headers:{"content-type":"application/json"},
      body:JSON.stringify({mode:target})});
    const j=await r.json().catch(()=>({}));
    if(!r.ok){
      toast(j.detail || "Mode switch failed");
      setStatus("idle", false);
      return;
    }
    CHAT_MODE=(j.mode==="chat");
    _chatModeInfo={..._chatModeInfo, mode:j.mode, active_preset:j.preset||""};
    toast(CHAT_MODE ? ("Chat mode active: "+(j.preset||"local-chat")) : "Orchestrator mode active");
    setStatus("idle", false);
    loadModels();
    if(!chat.turns.length && !currentRun) prewarmChat();
  }catch(e){
    toast("Mode switch failed: "+(e.message||e));
    setStatus("idle", false);
  }finally{
    _modeSwitching=false;
    applyChatModeUI();
  }
}
(function(){
  const bo=$("#modeOrch"), bc=$("#modeChat");
  if(bo) bo.onclick=()=>switchChatMode("orch");
  if(bc) bc.onclick=()=>switchChatMode("chat");
  applyChatModeUI();
})();
/* live sync from the account tab: theme/chat-style changes there fire storage
   events here (storage events only cross tabs, so no echo loop) */
window.addEventListener("storage",e=>{
  if(e.key===THEME_KEY) applyTheme();
  if(e.key==="nerdMode") setNerd(e.newValue!=="0");
});
function killPrefill(c){ if(c.prefill){ if(c.prefill._timer) clearInterval(c.prefill._timer); c.prefill.remove(); c.prefill=null; } }
function debugRow(c, label, data){
  // Always rendered — visibility is CSS-gated via body.debug-on, so Ctrl+D
  // toggles instantly, including rows replayed from a saved chat.
  const row=document.createElement("div"); row.className="dbg-row";
  const summary=typeof data==="string" ? data : JSON.stringify(data, null, 2);
  row.innerHTML="<span class='dbg-label'>"+esc_html(label)+"</span><span class='dbg-data'>"+esc_html(summary)+"</span>";
  c.flow.appendChild(row);
  if(es) stick();
}
/* the active prose block — commentary while the run continues; the LAST one
   becomes the final answer at finalize() */
function curBlock(c){
  if(!c.cur){ c.cur=document.createElement("div"); c.cur.className="seg comment"; c.flow.appendChild(c.cur); }
  return c.cur;
}
function appendProse(c, text){ curBlock(c).textContent+=text; if(es) stick(); }
/* a container for the tool rows triggered by the current commentary */
function callsContainer(c){
  const box=document.createElement("div"); box.className="calls";
  c.flow.appendChild(box); c.curCalls=box; c.swarmBatch=null; return box;
}
function _isSwarmModel(m){
  return /^local-(?:swarm$|preset-swarm-)/.test(String(m||""));
}
function _fmtAgentModel(m){
  const s=String(m||"");
  const sw=/^local-preset-(.+?)(?:-r(\d+))?$/.exec(s);
  if(sw){
    const idx=sw[2]?parseInt(sw[2],10):0;
    return _isSwarmModel(s) ? (sw[1]+" #"+(idx+1)) : sw[1];
  }
  return s;
}
function _ensureSwarmBatch(c){
  if(c.swarmBatch && c.swarmBatch.el.parentElement===c.curCalls) return c.swarmBatch;
  const el=document.createElement("div");
  el.className="callrow swarm-batch run open";
  el.innerHTML="<div class='sb-head'><span class='spin'></span>"+
               "<span class='cn'>◇ swarm</span>"+
               "<span class='meta'></span></div>"+
               "<div class='sb-bar'><div class='sb-fill'></div></div>"+
               "<div class='sb-workers'></div>";
  el.querySelector(".sb-head").onclick=()=>el.classList.toggle("open");
  c.curCalls.appendChild(el);
  c.swarmBatch={el, workers:el.querySelector(".sb-workers"), total:0, ok:0, err:0,
    tokens:0, replicas:new Set()};
  return c.swarmBatch;
}
function _updateSwarmBatch(b){
  if(!b) return;
  const done=b.ok+b.err, running=Math.max(0, b.total-done);
  const pct=b.total?Math.round((done/b.total)*100):0;
  const fill=b.el.querySelector(".sb-fill");
  if(fill) fill.style.width=pct+"%";
  const parts=[`${done}/${b.total} done`];
  if(running>0) parts.push(`${running} running`);
  if(b.err>0) parts.push(`${b.err} failed`);
  if(b.replicas.size>0) parts.push(`${b.replicas.size} replica${b.replicas.size===1?"":"s"}`);
  if(b.tokens>0) parts.push(fmtTok(b.tokens)+" tok");
  const meta=b.el.querySelector(".sb-head .meta");
  if(meta) meta.textContent=parts.join(" · ");
  const cn=b.el.querySelector(".sb-head .cn");
  if(running===0 && b.total>0){
    b.el.classList.remove("run");
    b.el.classList.add("done");
    if(b.err>0) b.el.classList.add("has-err");
    const sp=b.el.querySelector(".sb-head .spin"); if(sp) sp.remove();
    if(cn){
      cn.classList.remove("ok","err","warn");
      cn.classList.add(b.err===0?"ok":(b.ok>0?"warn":"err"));
      cn.textContent=(b.err===0?"✓ ":"✗ ")+"◇ swarm";
    }
  }
}
function fmtDur(ms){ ms=Math.max(0, ms||0);
  return ms<1000 ? Math.round(ms)+" ms" : (ms/1000).toFixed(ms<10000?1:0)+"s"; }
function ensureTicker(c){
  if(c.ticker || !c.pending.length) return;
  c.ticker=setInterval(()=>{ const now=Date.now();
    for(const p of c.pending){ if(p.timerEl) p.timerEl.textContent=fmtDur(now-p.start); }
  }, 100);
}
function stopTicker(c){ if(c.ticker){ clearInterval(c.ticker); c.ticker=null; } }
function takePending(c, name){
  if(!c.pending.length) return null;
  let i=c.pending.findIndex(p=>p.name===name); if(i<0) i=0;
  return c.pending.splice(i,1)[0];
}
function skillTag(name){ return name.startsWith("skill.") ? "<span class='skill'>skill</span> " : ""; }
/* A one-line hint of what a call targets (path, query, url, task…) so the flow
   reads without expanding anything. args may be an object (tool_result) or the
   raw JSON string (model_turn tool_calls). */
/* Shorten noisy workspace/scratch prefixes in tool-call hints so filenames
   and commands remain legible in the compact single-line row. */
function _shortHintPath(s){
  return String(s)
    .replace(/(?:\/[^\s'"]+\/(?:chat-scratch|projects)\/[^/\s'"]+\/[^/\s'"]+\/files\/)/g, "./")
    .replace(/(?:\/[^\s'"]+\/(?:chat-scratch|projects)\/[^/\s'"]+\/[^/\s'"]+\/files)(?=\s|$|['"`])/g, ".");
}
function argsHint(args){
  if(!args) return "";
  if(typeof args==="string"){ try{ args=JSON.parse(args); }catch(_){ args=null; } }
  if(!args || typeof args!=="object") return "";
  for(const k of ["path","file","query","url","task","command","pattern","model",
                  "collection","name","prompt","message","text"]){
    const v=args[k]; if(v==null) continue;
    const s=_shortHintPath(String(v).replace(/\s+/g," ").trim());
    if(s) return s.length>80 ? s.slice(0,80)+"…" : s;
  }
  return "";
}
/* a running tool row: spinner + live seconds, finalized to ✓/✗ + latency */
function addCalls(c, calls){
  if(!c.curCalls) callsContainer(c);
  for(const t of calls){
    const el=document.createElement("div"); el.className="callrow run";
    const hint=argsHint(t.args);
    el.innerHTML="<div class='crhead'><span class='spin'></span>"+
                 "<span class='cn'>"+skillTag(t.name)+esc_html(t.name)+"</span>"+
                 (hint?"<span class='ahint'>"+esc_html(hint)+"</span>":"")+
                 "<span class='timer live'>0 ms</span></div>";
    c.curCalls.appendChild(el);
    c.pending.push({ el, name:t.name, start:Date.now(), timerEl:el.querySelector(".timer") });
  }
  ensureTicker(c);
  if(es) stick();
}
function addToolResult(c, d){
  const ok=d.status!=="error";
  const p=takePending(c, d.tool);
  let el;
  if(p){ el=p.el; }
  else { if(!c.curCalls) callsContainer(c); el=document.createElement("div"); el.className="callrow"; c.curCalls.appendChild(el); }
  el.classList.remove("run");
  const body=ok ? prettyResult(d.result_preview) : ("ERROR: "+(d.error||""));
  const args=(d.args && Object.keys(d.args).length) ? esc(d.args) : "";
  const hint=argsHint(d.args);
  const fc=ok ? fileChangeInfo(d) : null;
  const hasBody=!!(body||args);
  el.innerHTML=
    "<div class='crhead"+(hasBody?" exp":"")+"'>"+
      "<span class='cn "+(ok?"ok":"err")+"'>"+(ok?"✓ ":"✗ ")+skillTag(d.tool||"")+esc_html(d.tool||"")+"</span>"+
      (hint?"<span class='ahint'>"+esc_html(hint)+"</span>":"")+
      (fc?"<span class='fstat'>"+esc_html(fcBadge(fc))+"</span>":"")+
      "<span class='meta'>"+(d.latency_ms!=null?fmtDur(d.latency_ms):"")+"</span>"+
      (d.private?"<span class='priv'>private</span>":"")+
    "</div>"+(hasBody?"<pre></pre>":"")+
    (fc&&fc.diff?"<div class='diffbox'><pre>"+diffHtml(fc.diff)+"</pre></div>":"");
  if(hasBody){
    el.querySelector("pre").textContent =
      (args ? "\u2500 args \u2500\n"+args+(body?"\n\n":"") : "") +
      (body ? (args?"\u2500 result \u2500\n":"")+body : "");
    const h=el.querySelector(".crhead"); h.title="click to expand args + result"; h.style.cursor="pointer";
    h.onclick=()=>el.classList.toggle("open");
  }
  c.toolCount++;
  if(!c.pending.length) stopTicker(c);
  groupConsecutive(c, el, d.tool);
}
/* Consecutive completed rows of the SAME tool collapse into one expandable
   "×N" group row (research runs stack 5× web.search and eat the screen).
   Grouping happens at finalize time only — running rows are never folded —
   and only for directly adjacent siblings, so interleaved tools keep order.
   Works on replay too: saved events re-run through addToolResult. */
function groupConsecutive(c, el, tool){
  if(!tool || !c.curCalls) return;
  el.dataset.tool = tool;
  const prev = el.previousElementSibling;
  if(!prev || !prev.classList) return;
  let group = null;
  if(prev.classList.contains("callgroup") && prev.dataset.tool === tool){
    group = prev;
  } else if(prev.classList.contains("callrow")
            && !prev.classList.contains("run")
            && !prev.classList.contains("delegated")
            && prev.dataset.tool === tool){
    group = document.createElement("div");
    group.className = "callrow callgroup"; group.dataset.tool = tool;
    group.innerHTML = "<div class='crhead exp cgroup-head'></div>"
                    + "<div class='cgroup-items'></div>";
    c.curCalls.replaceChild(group, prev);
    group.querySelector(".cgroup-items").appendChild(prev);
  }
  if(!group) return;
  group.querySelector(".cgroup-items").appendChild(el);
  updateGroupHead(group);
}
function updateGroupHead(group){
  const items = group.querySelectorAll(".cgroup-items > .callrow");
  const errs = group.querySelectorAll(".cgroup-items > .callrow .cn.err").length;
  const head = group.querySelector(".cgroup-head");
  head.innerHTML =
    "<span class='cn "+(errs?"warn":"ok")+"'>"+(errs?"✗ ":"✓ ")
    + esc_html(group.dataset.tool)+"</span>"
    + "<span class='cgroup-n'>×"+items.length+"</span>"
    + (errs ? "<span class='cgroup-err'>"+errs+" failed</span>" : "");
  head.title = "click to expand all "+items.length+" calls";
  head.onclick = () => group.classList.toggle("open");
}
function llmAppend(c, model, text){
  if(!c.llmLive){
    if(!c.curCalls) callsContainer(c);
    c.llmLive=document.createElement("div"); c.llmLive.className="callrow delegated";
    // Find the last pending tool's activity feed for prompt context
    const p=c.pending && c.pending[c.pending.length-1];
    let promptHint="";
    if(p && p.el){
      const lines=p.el.querySelectorAll(".act-line[data-t='prose']");
      if(lines.length){ const last=lines[lines.length-1]; promptHint=last.textContent.replace(/^prompt:\s*/,""); }
    }
    c.llmLive.innerHTML="<div class='crhead'><span class='cn'>llm.call → "+esc_html(model||"")+"</span></div>"
      +(promptHint ? "<div class='llm-prompt'>"+esc_html(promptHint)+"</div>" : "")
      +"<pre></pre>";
    c.curCalls.appendChild(c.llmLive);
  }
  c.llmLive.querySelector("pre").textContent+=text;
  if(es) stick();
}
function esc_html(s){ return s.replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;"); }
/* fs.write/fs.edit results carry {action, …} and (edits) a capped unified diff —
   surface a brief status badge in the row header and the diff inline below it. */
function fileChangeInfo(d){
  try{
    const o=JSON.parse(d.result_preview||"");
    const r=(o&&typeof o==="object"&&!Array.isArray(o)&&("result" in o))?o.result:null;
    if(r&&typeof r==="object"&&(r.diff||r.action)) return r;
  }catch(e){}
  return null;
}
function fcBadge(fc){
  if(fc.action==="edited") return "edited +"+(fc.added||0)+" −"+(fc.removed||0);
  if(fc.action) return fc.lines!=null ? fc.action+" · "+fc.lines+" lines" : fc.action;
  return "";
}
function diffHtml(diff){
  return diff.split("\n").map(l=>{
    const cls=l.startsWith("+")?"da":l.startsWith("-")?"dd":
              l.startsWith("@@")?"dh":l.startsWith("…")?"dm":"";
    return "<span"+(cls?" class='"+cls+"'":"")+">"+esc_html(l)+"</span>";
  }).join("");
}
/* One collapsible thinking block per reasoning segment, created where the
   reasoning actually happened in the flow. Streams open (visible live) with a
   running size estimate, then auto-collapses at the next model turn — it stays
   one click away. */
function reasonAppend(c, text){
  if(text==null) return;
  if(!c.reasonLive){
    if(!text.trim()) return;
    const det=document.createElement("details"); det.className="thinking"; det.open=true;
    det.innerHTML="<summary><span class='sum'></span></summary><div class='tk'><pre></pre></div>";
    c.flow.appendChild(det);
    c.reasonLive={ det, pre:det.querySelector("pre"), sum:det.querySelector(".sum"),
                   start:Date.now(), chars:0 };
  }
  const r=c.reasonLive;
  r.pre.textContent+=text; r.chars+=text.length;
  r.sum.textContent="thinking… ~"+fmtTok(Math.round(r.chars/4))+" tok";
  if(es) stick();
}
function reasonDone(c){
  const r=c.reasonLive; if(!r) return;
  r.det.open=false;
  r.sum.textContent="thought for "+fmtDur(Date.now()-r.start)+" · ~"+fmtTok(Math.round(r.chars/4))+" tok";
  c.reasonLive=null;
}
function warnRow(c, html){
  if(!c.curCalls) callsContainer(c);
  const el=document.createElement("div"); el.className="callrow";
  el.innerHTML="<div class='crhead'>"+html+"</div>"; c.curCalls.appendChild(el);
}
/* run badge (run.badge tool, e.g. "j-space: loop"): lives in the footer,
   survives footLive's cost-line rewrites and saved-chat replays. */
function footBadge(c){ return c.badge ? "<span class='badge mode'>"+esc_html(c.badge)+"</span> · " : ""; }
function footLive(c, costData){
  if(costData && costData.total_usd!=null){
    c.lastCost=costData;
    let s="running… "+fmtUsd(costData.total_usd)+" · "+fmtTok(costData.total_tokens||0)+" tok";
    if(costData.tokens_prompt!=null || costData.tokens_completion!=null)
      s+=" ("+fmtTok(costData.tokens_prompt||0)+" in · "+fmtTok(costData.tokens_completion||0)+" out)";
    c.foot.innerHTML=footBadge(c)+esc_html(s);
  }
}
function finalize(c, d, turnIdx){
  stopTicker(c); reasonDone(c);
  for(const p of c.pending){
    const t=p.el.querySelector(".timer"); if(t) t.classList.remove("live");
    const s=p.el.querySelector(".spin"); if(s) s.remove();
  }
  c.pending=[]; c.llmLive=null;
  killPrefill(c);
  // The final answer, rendered rich: prose as Markdown and each fenced code
  // block in its own box, every block with copy / download / save-to-folder.
  // Prefer the authoritative d.answer; fall back to the streamed text.
  const answerText = (d.answer != null && d.answer !== "") ? d.answer
                     : (c.cur && c.cur.textContent.trim() ? c.cur.textContent : "");
  if (c.cur) { c.cur.remove(); c.cur = null; }
  if (c.toolCount > 0) {
    const pt=document.createElement("button");
    pt.type="button"; pt.className="proc-toggle";
    const lbl=c.toolCount+" tool"+(c.toolCount===1?"":"s");
    const syncPt=()=>{
      const col=c.root.classList.contains("proc-collapsed");
      pt.textContent=(col?"▸ show process (":"▾ hide process (")+lbl+")";
    };
    syncPt();
    pt.onclick=()=>{ c.root.classList.toggle("proc-collapsed"); syncPt(); };
    c.flow.appendChild(pt);
  }
  const a = document.createElement("div"); a.className = "seg answer";
  if (answerText && answerText.trim()) { a.classList.add("rich"); a.appendChild(renderAnswer(answerText)); }
  else a.textContent = "(no answer)";
  c.flow.appendChild(a);
  // footer line
  const b=d.budget||{};
  const tk=b.tokens||{};
  const tot=(tk.total!=null)?tk.total:0;
  let tokStr=fmtTok(tot)+" tok";
  if(tk.prompt!=null || tk.completion!=null)
    tokStr+=" ("+fmtTok(tk.prompt||0)+" in · "+fmtTok(tk.completion||0)+" out"+
            (tk.cached?" · "+fmtTok(tk.cached)+" cached":"")+")";
  const rawModel=String(c.model||"local").replace(/^local-preset-/,"");
  const modelLabel=(rawModel==="local-chat" || (_chatModeInfo.active_preset && rawModel===_chatModeInfo.active_preset))
    ? ("chat · "+rawModel) : rawModel;
  const parts=[ modelLabel,
                (b.iterations||c.turns||1)+" turn"+(((b.iterations||c.turns)>1)?"s":""),
                c.toolCount+" tool"+(c.toolCount===1?"":"s"),
                tokStr, fmtUsd(b.cost_usd),
                (b.elapsed_s!=null?Number(b.elapsed_s).toFixed(1)+"s":"") ];
  let line=esc_html(parts.filter(Boolean).join(" · "));
  if(d.status && d.status!=="ok") line="<span class='badge'>"+esc_html(d.status)+"</span> · "+line;
  c.foot.innerHTML=footBadge(c)+line;
  // Flags for attachTurnActions (the button row after this response): which
  // chat turn this was, and whether it came back empty (→ ↻ retry button).
  c.turnIdx=turnIdx;
  c.emptyAnswer=!answerText.trim();
}

/* preview/open categories for a generated deliverable:
   - editable text/code/data  -> open in the in-app viewer popup (read-only)
   - browser-native (image/pdf/svg/html) -> open in a new tab (renders natively)
   - anything else (archives, binaries) -> download only, no open */
function _ext(name){ return (name||"").toLowerCase().split(".").pop(); }
function editableText(name){
  return ["txt","md","markdown","json","csv","tsv","log","xml","yaml","yml",
          "py","js","ts","tsx","jsx","css","ini","conf","cfg","toml","sh","sql"].includes(_ext(name));
}
function nativeView(name){
  return ["pdf","png","jpg","jpeg","gif","webp","svg","bmp","ico","html","htm"].includes(_ext(name));
}
/* playable in an <audio>/<video> element — inline players in the chat */
function audioView(name){
  return ["wav","mp3","ogg","oga","opus","flac","m4a","aac"].includes(_ext(name));
}
function videoView(name){
  return ["mp4","m4v","webm","ogv","mov"].includes(_ext(name));
}
/* apply one event to a response (used live AND when replaying a saved chat) */
function applyEvent(c, ev){
  const d=ev.data||{};
  switch(ev.type){
    case "run_start":
      debugRow(c, "run_start", {share_private:d.share_private});
      clearTodos();                          // a new run starts with no list
      break;
    case "todos":
      renderTodos(d.items||[], d.requirements||[], d.req_checks||{}); break;
    case "badge":
      c.badge=(d.label||"").trim()||null;
      debugRow(c, "badge", {label:c.badge});
      if(c.lastCost) footLive(c, c.lastCost);
      else c.foot.innerHTML=footBadge(c)+"running…";
      break;
    case "model_start":
      debugRow(c, "model_start", d);
      // Prefill indicator: JayNet # logo animation while the model processes the prompt.
      if(!c.prefill){
        c.prefill=document.createElement("div"); c.prefill.className="prefill";
        c.prefill.innerHTML='<span></span><span></span><span></span><span></span><span></span><span></span><span></span><span></span><span></span>';
        c.flow.appendChild(c.prefill);
        const PPATH=[1,2,5,7,5,3,6,9]; let step=0;
        const cells=c.prefill.querySelectorAll("span");
        c.prefill._timer=setInterval(()=>{
          cells.forEach(s=>s.classList.remove("on"));
          const n=PPATH[step%PPATH.length];
          if(cells[n-1]) cells[n-1].classList.add("on");
          step++;
        }, 230);
        if(es) stick();
      }
      break;
    case "model_turn":
      killPrefill(c);
      debugRow(c, "model_turn", {model:d.model, tool_calls:(d.tool_calls||[]).length, content_len:(d.content||"").length, iteration:ev.iteration});
      if(d.model) c.model=d.model;
      c.turns++;
      if(d.tool_calls && d.tool_calls.length){
        if(c.cur && !c.cur.textContent.trim()) c.cur.remove();   // drop empty commentary
        c.cur=null;
        callsContainer(c);                                       // calls pinned under the comment
        addCalls(c, d.tool_calls);
      } else if(d.content && (!c.cur || !c.cur.textContent)){
        appendProse(c, d.content);                               // non-streaming fallback
      }
      reasonDone(c); c.llmLive=null;
      break;
    case "tool_result":
      debugRow(c, "tool_result", {tool:d.tool, status:d.status, latency:d.latency_ms+"ms", tokens:d.tokens_used||null});
      if(d.tool==="agent.fanout"){ c.swarmBatch=null; if(es) scheduleModelsRefresh(); }
      addToolResult(c, d); break;
    case "confirmation":
      debugRow(c, "confirmation", d);
      warnRow(c, "<span class='cn warn'>confirmation "+(d.approved?"approved":"denied")+"</span>"); break;
    case "token":
      killPrefill(c);
      if(d.scope==="reasoning") reasonAppend(c, d.text);
      else if(d.scope==="llm.call") llmAppend(c, d.model, d.text);
      else appendProse(c, d.text);
      break;
    case "cost":
      debugRow(c, "cost", {model:d.model, delta:"$"+d.delta_usd, total:"$"+d.total_usd, tokens:d.total_tokens, prompt:d.tokens_prompt, completion:d.tokens_completion, cached:d.tokens_cached});
      footLive(c, d); break;
    case "output": {
      // Inline where the deliver happened — a fresh box per event, appended to
      // the flow. (Was: one shared box pinned after the footer, so chips sat
      // below the status line, detached from context, and a second deliver
      // overwrote the first.)
      const href="/api/output/"+(ev.run_id||currentRun);
      const runId=ev.run_id||currentRun;
      // Browser-renderable deliverables preview INLINE in the chat — a generated
      // picture should show up as a picture, not hide behind a download chip.
      // The backend's ?inline=1 already sends real media types + CSP-sandboxed
      // html/svg; svg via <img> cannot execute scripts either. Lazy so a saved
      // chat with many deliverables doesn't fetch them all at once.
      if(d.kind!=="targz" && nativeView(d.name)){
        const prev=document.createElement("div"); prev.className="dl-preview";
        const ext=_ext(d.name);
        if(ext==="pdf" || ext==="html" || ext==="htm"){
          const fr=document.createElement("iframe");
          fr.src=href+"?inline=1"; fr.setAttribute("sandbox",""); fr.loading="lazy";
          fr.title=d.name||"preview";
          prev.appendChild(fr);
        } else {
          const img=document.createElement("img");
          img.src=href+"?inline=1"; img.alt=d.name||"image"; img.loading="lazy";
          img.title="open full size in a new tab";
          img.onclick=()=>window.open(href+"?inline=1","_blank","noopener");
          prev.appendChild(img);
        }
        c.flow.appendChild(prev);
      }
      // Playable deliverables (generated audio/video) get an inline player —
      // preload=none so a saved chat doesn't fetch every clip up front; the
      // download chip below stays for saving/sharing.
      if(d.kind!=="targz" && (audioView(d.name)||videoView(d.name))){
        const prev=document.createElement("div"); prev.className="dl-preview";
        const av=document.createElement(videoView(d.name)?"video":"audio");
        av.controls=true; av.preload="none"; av.src=href+"?inline=1";
        prev.appendChild(av);
        c.flow.appendChild(prev);
      }
      const box=document.createElement("div"); box.className="downloads";
      c.flow.appendChild(box);
      const dl=document.createElement("a"); dl.className="dl"; dl.setAttribute("download","");
      dl.href=href;
      dl.title=(d.kind==="targz")?"download bundled archive":"download";
      dl.textContent="↓ "+(d.name||"download")+" ("+fmtSize(d.size||0)+")";
      box.appendChild(dl);
      const canOpen = d.kind!=="targz" && (editableText(d.name)||nativeView(d.name)||audioView(d.name)||videoView(d.name));
      if(canOpen){
        const op=document.createElement("a"); op.className="dl open"; box.appendChild(op);
        op.textContent="↗ open";
        if(editableText(d.name)){
          // editable text/code/data -> in-app viewer popup (like project files)
          op.removeAttribute("target"); op.removeAttribute("rel"); op.href="#";
          op.title="open in a viewer";
          op.onclick=(e)=>{ e.preventDefault(); FileUI.openDeliverable(runId, d.name); };
        } else {
          // image / pdf / svg / html -> new tab (browser renders it natively)
          op.onclick=null; op.target="_blank"; op.rel="noopener";
          op.href=href+"?inline=1"; op.title="open in a new tab";
        }
      }
      break;
    }
    case "subagent_start": {
      debugRow(c, "subagent_start", d);
      if(!c.curCalls) callsContainer(c);
      const isSwarm=_isSwarmModel(d.model);
      const agentName=d.name||"sub-agent";
      const el=document.createElement("div"); el.className="callrow delegated agent run";
      el.dataset.agentName=agentName;
      el.innerHTML="<div class='crhead'><span class='spin'></span>"+
                   "<span class='cn'>◇ "+esc_html(agentName)+"</span>"+
                   "<span class='meta'>"+esc_html(_fmtAgentModel(d.model))+"</span></div>"+
                   (d.task?"<div class='atask'></div>":"");
      if(d.task){ const at=el.querySelector(".atask"); at.textContent=d.task;
        at.title="click to expand the full task";
        at.onclick=()=>at.classList.toggle("open"); }
      if(isSwarm){
        const batch=_ensureSwarmBatch(c);
        el._swarmBatch=batch;
        batch.total+=1;
        if(d.model) batch.replicas.add(d.model);
        batch.workers.appendChild(el);
        _updateSwarmBatch(batch);
        if(es) scheduleModelsRefresh();
      } else {
        c.curCalls.appendChild(el);
      }
      (c.agents=c.agents||[]).push(el);
      if(es) stick();
      break;
    }
    case "subagent_finish": {
      debugRow(c, "subagent_finish", d);
      const want=d.name||"sub-agent";
      const agents=c.agents||[];
      const el=agents.find(a=>a.classList.contains("run") && a.dataset.agentName===want)
        || agents.find(a=>a.classList.contains("run"));
      if(el){
        el.classList.remove("run");
        const s=el.querySelector(".spin"); if(s) s.remove();
        const cn=el.querySelector(".cn");
        const ok=d.status==="ok";
        if(cn){ cn.classList.add(ok?"ok":"err");
                cn.textContent=(ok?"✓ ":"✗ ")+cn.textContent; }
        const tk=((d.budget||{}).tokens||{});
        const meta=el.querySelector(".meta");
        if(meta && tk.total){
          const baseMeta=meta.textContent;
          meta.textContent=el._swarmBatch && baseMeta
            ? baseMeta+" · "+fmtTok(tk.total)+" tok"
            : fmtTok(tk.total)+" tok";
        }
        if(el._swarmBatch){
          const b=el._swarmBatch;
          if(ok) b.ok+=1; else b.err+=1;
          if(tk.total) b.tokens+=tk.total;
          _updateSwarmBatch(b);
        }
      }
      break;
    }
    case "compaction":
      debugRow(c, "compaction", d);
      warnRow(c, "<span class='cn'>context compacted</span> <span class='meta'>"+
                 (d.compacted||0)+" old result"+(d.compacted===1?"":"s")+" shrunk</span>");
      break;
    case "context_warning":
      warnRow(c, "<span class='cn warn'>context</span> window "+Math.round((d.pressure||0)*100)+
                 "% full — wrapping up (use /compact)");
      break;
    case "verify":
      warnRow(c, "<span class='cn "+(d.ok?"ok":"err")+"'>"+(d.ok?"✓":"✗")+" verifier</span>"+
                 " <span class='meta'>attempt "+(d.attempt||"?")+" — "+esc_html(d.command||"")+"</span>");
      break;
    case "verify_giveup":
      warnRow(c, "<span class='cn err'>✗ verifier gave up</span> <span class='meta'>"+
                 (d.stuck?"same failure repeating":"max checks")+"</span>");
      break;
    case "fresh_retry":
      warnRow(c, "<span class='cn warn'>fresh retry</span> <span class='meta'>"+
                 esc_html(d.tool||"delegation")+" failed "+(d.failures||"?")+
                 "× — retrying de-anchored with the original request</span>");
      break;
    case "markup_leak":
      warnRow(c, "<span class='cn warn'>markup leak</span> <span class='meta'>"+
                 "answer was leaked tool-call markup — restating in plain text</span>");
      break;
    case "output_validation":
      warnRow(c, "<span class='cn warn'>"+(d.retry?"format retry":"unverified format")+
                 "</span> <span class='meta'>"+esc_html(d.issue||"")+"</span>");
      break;
    case "task_state":
      warnRow(c, "<span class='cn'>task snapshot</span> <span class='meta'>"+
                 esc_html(String(d.observed))+" evidence turns, "+
                 esc_html(String(d.stagnant))+" without new results"+
                 (d.advice?" · strategy reminder":"")+"</span>");
      break;
    case "requirements_gate":
      warnRow(c, "<span class='cn warn'>requirements</span> <span class='meta'>"+
                 "final answer bounced: "+esc_html((d.open||[]).join("; "))+"</span>");
      break;
    case "ledger_check":
      warnRow(c, "<span class='cn "+(d.verified?"ok":"err")+"'>"+(d.verified?"✓":"✗")+
                 " ledger</span> <span class='meta'>"+esc_html(d.title||"")+
                 " — "+esc_html(d.command||"")+(d.note?" — "+esc_html(d.note):"")+"</span>");
      break;
    case "budget_warning":
      warnRow(c, "<span class='cn warn'>budget</span> nearing the "+esc_html(d.dimension||"")+
                 " limit ("+Math.round((d.pressure||0)*100)+"%) — wrapping up");
      break;
    case "progress": {
      // Live activity feed: pinned to the running sub-agent row when one is
      // active (a delegate's child is what the user actually watches), else
      // the last pending tool. Visible while running, auto-collapses when the
      // host completes (re-expandable via toggle).
      const runningAgents=(c.agents||[]).filter(a=>a.classList.contains("run"));
      const hostEl=runningAgents.length?runningAgents[runningAgents.length-1]
        :(c.pending&&c.pending.length?c.pending[c.pending.length-1].el:null);
      if(hostEl && d.label){
        let af = hostEl.querySelector(".cractivity");
        if(!af){
          af=document.createElement("div"); af.className="cractivity";
          hostEl.appendChild(af);
          const tog=document.createElement("button"); tog.className="act-toggle";
          tog.textContent="▸ activity"; tog.onclick=()=>{
            hostEl.classList.toggle("show-act");
            tog.textContent=hostEl.classList.contains("show-act")?"▾ activity":"▸ activity";
          };
          hostEl.appendChild(tog);
        }
        if(!(af.lastChild && af.lastChild.textContent===d.label)){
          const line=document.createElement("div"); line.className="act-line";
          line.textContent=d.label;
          if(d.type) line.setAttribute("data-t", d.type);
          if(d.ok===true) line.classList.add("ok");
          else if(d.ok===false) line.classList.add("err");
          af.appendChild(line);
          while(af.childNodes.length>200) af.removeChild(af.firstChild);
          af.scrollTop=af.scrollHeight;
        }
      }
      if(es) stick();
      break;
    }
    default:
      // run_start, tool_selection — normally hidden, shown in debug mode
      if(ev.type==="run_start") debugRow(c, "run_start", {share_private:d.share_private});
      else if(ev.type==="tool_selection"){
        const diag=d.diag||{};
        let detail = "mode:"+d.mode+" count:"+d.count;
        if(diag.core_count!=null) detail += " core:"+diag.core_count;
        if(diag.core_missed && diag.core_missed.length) detail += " MISSED:["+diag.core_missed.join(",")+"]";
        if(diag.kw_triggered && Object.keys(diag.kw_triggered).length)
          detail += " kw:{"+Object.entries(diag.kw_triggered).map(([ns,kw])=>ns+"←\""+kw+"\"").join(", ")+"}";
        else if(diag.kw_triggered) detail += " kw:none";
        if(diag.fallback) detail += " FALLBACK:"+diag.fallback;
        if(!diag.via) detail += "\n⚠ diag missing — old selector.py? check _diag in runtime/selector.py";
        debugRow(c, "tool_selection", detail + "\nfull diag: " + JSON.stringify(d, null, 2));
      }
      else debugRow(c, ev.type, d);
      break;
  }
}

/* ---------- saved-chat sidebar (pins, folders, archive, bulk, full-text search) ---------- */
let _allChats=[], _showArchived=false, _bulkMode=false, _bulkIds=new Set(), _chatSearchT=null;
function renderChatRows(rows, isSearch){
  chatList.innerHTML = rows.length ? "" : ("<div class='empty'>"+(isSearch?"no matching chats or messages":"no saved chats")+"</div>");
  for(const ch of rows){
    const it=document.createElement("div");
    it.className="chatItem"+(ch.id===chat.id?" active":"");
    it.dataset.chatId=ch.id;
    const top=document.createElement("div"); top.className="chat-row-top";
    if(_bulkMode){
      const chk=document.createElement("input"); chk.type="checkbox"; chk.className="chat-chk";
      chk.checked=_bulkIds.has(ch.id);
      chk.onclick=(e)=>{ e.stopPropagation(); if(chk.checked) _bulkIds.add(ch.id); else _bulkIds.delete(ch.id); };
      top.appendChild(chk);
    }
    const pin=document.createElement("button"); pin.type="button";
    pin.className="pin"+(ch.pinned?" on":"");
    pin.textContent=ch.pinned?"★":"☆";
    pin.title=ch.pinned?"Unpin chat":"Pin chat to top";
    pin.onclick=async(e)=>{
      e.stopPropagation();
      await fetch("/api/chats/"+ch.id+"/meta",{method:"PATCH",headers:{"content-type":"application/json"},
        body:JSON.stringify({pinned:!ch.pinned})});
      refreshChats();
    };
    top.appendChild(pin);

    const ttl=document.createElement("span"); ttl.className="ttl";
    ttl.textContent=ch.title||"(untitled)";
    ttl.onclick=()=>loadChat(ch.id);
    top.appendChild(ttl);

    if(ch.project_id && projectsById[ch.project_id]){
      const b=document.createElement("span"); b.className="pbadge";
      b.textContent=projectsById[ch.project_id].name;
      b.title="In project: "+projectsById[ch.project_id].name+" — click to open";
      b.onclick=(e)=>{ e.stopPropagation(); refreshProjects(ch.project_id); };
      top.appendChild(b);
    }
    const when=document.createElement("span"); when.className="when"; when.textContent=String(ch.turns||0);
    top.appendChild(when);

    const fld=document.createElement("button"); fld.type="button"; fld.className="del";
    fld.textContent="🏷"; fld.style.fontSize="11px"; fld.title="Set folder / tag";
    fld.onclick=async(e)=>{
      e.stopPropagation();
      const val=await dlgPrompt("Folder / tag for “"+(ch.title||"chat")+"” (blank to clear):",
        {value:ch.folder||"", yes:"save"});
      if(val===null) return;
      await fetch("/api/chats/"+ch.id+"/meta",{method:"PATCH",headers:{"content-type":"application/json"},
        body:JSON.stringify({folder:val.trim()})});
      refreshChats();
    };
    top.appendChild(fld);

    const arch=document.createElement("button"); arch.type="button"; arch.className="del";
    arch.textContent=ch.archived?"↩":"▤"; arch.style.fontSize="11px";
    arch.title=ch.archived?"Unarchive chat":"Archive chat";
    arch.onclick=async(e)=>{
      e.stopPropagation();
      await fetch("/api/chats/"+ch.id+"/meta",{method:"PATCH",headers:{"content-type":"application/json"},
        body:JSON.stringify({archived:!ch.archived})});
      refreshChats();
    };
    top.appendChild(arch);

    const del=document.createElement("button"); del.type="button"; del.className="del";
    del.textContent="×"; del.title="delete";
    del.onclick=(e)=>{ e.stopPropagation(); askDelete(ch.id, ch.title); };
    top.appendChild(del);
    it.appendChild(top);

    if(ch.folder || ch.snippet || ch.archived){
      const meta=document.createElement("div"); meta.className="cmeta";
      if(ch.folder){ const f=document.createElement("span"); f.className="cfolder"; f.textContent=ch.folder; meta.appendChild(f); }
      if(ch.archived){ const a=document.createElement("span"); a.className="cfolder"; a.textContent="archived"; meta.appendChild(a); }
      if(ch.snippet){ const sn=document.createElement("span"); sn.className="csnip"; sn.textContent=ch.snippet; meta.appendChild(sn); }
      it.appendChild(meta);
    }
    chatList.appendChild(it);
  }
}
function applyChatFilter(){
  const q=($("#chatFilter")?.value||"").trim();
  clearTimeout(_chatSearchT);
  if(!q){ renderChatRows(_allChats, false); return; }
  const ql=q.toLowerCase();
  const local=_allChats.filter(ch=>{
    const pname=(ch.project_id && projectsById[ch.project_id]) ? projectsById[ch.project_id].name : "";
    return ((ch.title||"")+" "+(ch.folder||"")+" "+(ch.tags||"")+" "+pname).toLowerCase().includes(ql);
  });
  renderChatRows(local, true);
  _chatSearchT=setTimeout(async()=>{
    try{
      const qs=new URLSearchParams({q, include_archived:_showArchived?"true":"false"});
      const r=await fetch("/api/chats/search?"+qs.toString());
      if(!r.ok) return;
      if(($("#chatFilter")?.value||"").trim()!==q) return;
      const {chats}=await r.json();
      renderChatRows(chats||[], true);
    }catch(_){}
  }, 220);
}
async function refreshChats(){
  const url="/api/chats"+(_showArchived?"?include_archived=true":"");
  const {chats}=await (await fetch(url)).json();
  _allChats=chats||[];
  applyChatFilter();
}
$("#chatShowArch")?.addEventListener("click", ()=>{
  _showArchived=!_showArchived;
  $("#chatShowArch").classList.toggle("on", _showArchived);
  refreshChats();
});
$("#chatBulkToggle")?.addEventListener("click", ()=>{
  _bulkMode=!_bulkMode; _bulkIds.clear();
  $("#chatBulkToggle").classList.toggle("on", _bulkMode);
  if($("#chatBulkBar")) $("#chatBulkBar").hidden=!_bulkMode;
  applyChatFilter();
});
async function _runBulk(action){
  const ids=Array.from(_bulkIds);
  if(!ids.length){ toast("select at least one chat"); return; }
  if(action==="delete" && !(await dlgConfirm("Delete "+ids.length+" selected chat(s)?",{yes:"delete"}))) return;
  await fetch("/api/chats/bulk",{method:"POST",headers:{"content-type":"application/json"},
    body:JSON.stringify({ids, action})});
  _bulkIds.clear(); _bulkMode=false;
  $("#chatBulkToggle")?.classList.remove("on");
  if($("#chatBulkBar")) $("#chatBulkBar").hidden=true;
  refreshChats();
}
$("#chatBulkArch")?.addEventListener("click", ()=>_runBulk(_showArchived?"unarchive":"archive"));
$("#chatBulkDel")?.addEventListener("click", ()=>_runBulk("delete"));
(function(){
  const flt=$("#chatFilter"); if(!flt) return;
  flt.addEventListener("input", applyChatFilter);
  flt.addEventListener("keydown", e=>{
    if(e.key==="Enter"){
      const first=chatList.querySelector(".chatItem");
      if(first && first.dataset.chatId){ e.preventDefault(); loadChat(first.dataset.chatId); flt.value=""; applyChatFilter(); $("#input")?.focus(); }
    } else if(e.key==="Escape"){
      flt.value=""; applyChatFilter(); $("#input")?.focus();
    }
  });
})();
function updateSaveBtn(){
  const b=$("#saveBtn"); if(!b) return;
  b.classList.toggle("on",chat.saved);
  b.title=chat.saved?"Saved — click to unsave":"Save this chat";
  const lbl=b.querySelector(".cm-lbl"); if(lbl) lbl.textContent=chat.saved?"Saved chat":"Save chat";
  const st=$("#saveState"); if(st) st.textContent=chat.saved?"✓":"";
}
let saveChatsDefault=false;   // per-user server pref (Account → Settings): auto-save each finished run
async function saveChat(){
  if(!chat.turns.length) return;
  const res=await (await fetch("/api/chats",{method:"POST",headers:{"content-type":"application/json"},
    body:JSON.stringify({id:chat.id, title:chat.title, turns:chat.turns, project_id:(activeProject?activeProject.id:null)})})).json();
  chat.id=res.id; chat.title=res.title; chat.saved=true; updateSaveBtn(); refreshChats(); persistChat();
}
async function syncIfSaved(){ if(chat.saved && chat.id) await saveChat(); }
async function askDelete(id, title){
  if(!await dlgConfirm("Remove “"+(title||"this chat")+"” from saved? This permanently deletes it.", {yes:"delete"})) return;
  await fetch("/api/chats/"+id,{method:"DELETE"});
  if(id===chat.id){ chat.saved=false; chat.id=null; updateSaveBtn(); persistChat(); }
  refreshChats();
}
$("#saveBtn").onclick=()=>{ if(!chat.saved) saveChat(); else askDelete(chat.id, chat.title); };

// Flag this session for admin review. The server keeps only the caller's own
// runs and the admin view is structural (no message/tool content) unless the
// user explicitly opts into sharing private context — so this is safe to use
// even for private chats.
$("#flagBtn").onclick=()=>{
  const rids=chat.turns.map(t=>t.run_id).filter(Boolean);
  if(!rids.length){ setStatus("nothing to flag yet", false); return; }
  $("#flagComment").value=""; $("#flagPrivate").checked=false;
  $("#flagModal").classList.add("show");
};
$("#flagNo").onclick=()=>$("#flagModal").classList.remove("show");
$("#flagYes").onclick=async()=>{
  $("#flagModal").classList.remove("show");
  const rids=chat.turns.map(t=>t.run_id).filter(Boolean);
  if(!rids.length) return;
  const comment=$("#flagComment").value.trim();
  const include_private=$("#flagPrivate").checked;
  const r=await api("/api/flag",{method:"POST",headers:{"content-type":"application/json"},
    body:JSON.stringify({comment, include_private, conversation_id:chat.cid, chat_title:chat.title, run_ids:rids})});
  if(r.ok){ const j=await r.json(); setStatus("flagged for review ✓ ("+j.runs+" runs)", false); }
  else { const j=await r.json().catch(()=>({})); setStatus("flag failed: "+(j.detail||r.status), false); }
};

async function loadChat(id){
  saveDraft();
  const epoch=++loadEpoch;
  const c=await (await fetch("/api/chats/"+id)).json();
  if(epoch!==loadEpoch) return;
  detachChat();
  chat={ id:c.id, cid:c.id, title:c.title, saved:true, turns:c.turns.map(normTurn) };
  renderChatTurns();
  setStatus("loaded saved chat", false);
  projSelect.value = c.project_id || "";
  syncActive();
  updateSaveBtn(); refreshChats(); persistChat();
  restoreDraft();
}
let _prewarmTimer=null;
function prewarmChat(){
  clearTimeout(_prewarmTimer);
  _prewarmTimer=setTimeout(()=>{
    if(currentRun) return;
    const raw=$("#aThresh")?.value;
    const threshold=raw===""||raw==null?null:Number(raw);
    fetch("/api/chat/prewarm",{method:"POST",headers:{"content-type":"application/json"},
      body:JSON.stringify({project_id:activeProject?activeProject.id:null,
        chat_id:chat.cid, think:$("#think")?.checked??true,
        architect_threshold:Number.isFinite(threshold)?threshold:null,
        mode:CHAT_MODE?"chat":"orch"})})
      .catch(()=>{});                       // best-effort cache warming only
  },300);
}
$("#newChatTop").onclick=()=>{
  if(isNarrow()) closeDrawers();
  saveDraft();
  detachChat();
  // Explicit new chat is the ONLY thing that starts fresh. If the current chat was
  // never saved it lived only here + in localStorage + the per-user server sync,
  // so clearing it IS the delete (on every device, via syncChatServer's null).
  // A saved chat keeps its server copy in the list; we just detach from it.
  chat={ id:null, cid:null, title:null, saved:false, turns:[] };
  pending=null; currentRun=null; cur=null; log.innerHTML=""; clearTodos();
  lsDel(CHAT_KEY);
  syncChatServer();                            // clears the server snapshot too
  setStatus("idle", false); updateSaveBtn(); refreshChats(); renderCtxMeter();
  restoreDraft();
  if(!activeProject) FileUI.refresh();         // reset the per-chat file counter
  prewarmChat();
};
$("#guidedTop").onclick=async()=>{
  if(isNarrow()) closeDrawers();
  const r=await startWizard();
  if(!r) return;
  if(r.kind==="project"){ $("#newProj").click(); return; }
  $("#newChatTop").click();                    // guided start = a fresh chat
  const el=$("#input");
  el.innerHTML=_ceRenderLines(r.text);         // prefill, never auto-send: review first
  el.focus();
};

/* ---------- projects ---------- */
let activeProject=null;                       // {id,name} or null
let projectsById={};                          // id -> {id,name,...} for chat badges
const projSelect=$("#projSelect");
async function refreshProjects(want){
  const {projects}=await (await fetch("/api/projects")).json();
  projectsById={}; for(const p of projects) projectsById[p.id]=p;
  const keep = want!==undefined ? want : (activeProject?activeProject.id:"");
  projSelect.innerHTML="<option value=''>— no project, showing current chat —</option>";
  for(const p of projects){
    const o=document.createElement("option");
    o.value=p.id; o.textContent=p.name+" ("+(p.file_count||0)+")";
    projSelect.appendChild(o);
  }
  projSelect.value = projects.some(p=>p.id===keep) ? keep : "";
  syncActive();
  refreshChats();                              // resolve project badges now names are known
}
function syncActive(){
  const id=projSelect.value;
  activeProject = id ? {id, name:(projSelect.selectedOptions[0]?.textContent||id)} : null;
  $("#projSection").classList.toggle("chat-mode", !activeProject);
  FileUI.refresh();                            // update the top-bar file counter (+ modal if open)
  // header indicator next to the status: a clickable project-name chip
  const chip=$("#projActive");
  chip.hidden=false;
  const nm=chip.querySelector(".chip-name");
  if(activeProject){
    chip.classList.remove("none");
    if(nm) nm.textContent=activeProject.name;
    chip.title="Project: "+activeProject.name+" — click to open files";
  } else {
    chip.classList.add("none");
    if(nm) nm.textContent="no project";
    chip.title="No project — files live in this chat. Click to open files.";
  }
  const instrBtn=$("#projInstrBtn");
  if(instrBtn){
    instrBtn.hidden=!activeProject;
    const pmeta=activeProject ? projectsById[activeProject.id] : null;
    const has=!!(pmeta && (pmeta.instructions||"").trim());
    instrBtn.classList.toggle("has-rules", has);
    instrBtn.title=has ? "Project custom instructions (active — click to edit)" : "Add project custom instructions";
  }
}
$("#projActive").addEventListener("click", ()=>{ FileUI.open(); });
if($("#projInstrBtn")){
  $("#projInstrBtn").onclick=()=>{
    if(!activeProject || !window.JayLibrary) return;
    const p=projectsById[activeProject.id] || activeProject;
    JayLibrary.openProjectInstructionsModal(p, (updated)=>{
      if(updated && updated.id) projectsById[updated.id]=updated;
      syncActive();
      setStatus("saved project instructions", false);
    });
  };
}
projSelect.onchange=()=>{ syncActive(); saveSettings(); prewarmChat(); };
$("#newProj").onclick=async()=>{
  const name=await dlgPrompt("New project name:", {yes:"create"}); if(!name) return;
  const p=await (await fetch("/api/projects",{method:"POST",headers:{"content-type":"application/json"},
    body:JSON.stringify({name})})).json();
  await refreshProjects(p.id);
  // Offer the charter interview: answers land as the project wiki's first pages.
  if(await dlgConfirm("Charter interview for “"+p.name+"”? One question at a time — "+
      "the answers become the project wiki's first pages (cancel = plain start).",
      {yes:"interview", danger:false})){
    const el=$("#input");
    el.innerHTML=_ceRenderLines("/charter");
    $("#form").requestSubmit();
  }
};
$("#projFromChat").onclick=async()=>{
  if(!chat.turns.length){ setStatus("nothing in this chat yet", false); return; }
  const name=await dlgPrompt("Project name:", {value: chat.title||"Project", yes:"create"}); if(!name) return;
  await saveChat();                       // ensure the server has the chat + its run files
  const r=await (await fetch("/api/chats/"+chat.id+"/promote",{method:"POST",
    headers:{"content-type":"application/json"},body:JSON.stringify({name})})).json();
  if(r.project_id){
    await refreshProjects(r.project_id);  // select it -> future turns work in the project
    setStatus("created project “"+(r.project?r.project.name:name)+"” from this chat", false);
  } else setStatus("could not create project", false);
};
$("#delProj").onclick=async()=>{
  if(!activeProject) return;
  if(!await dlgConfirm("Delete project “"+activeProject.name+"” and all its files? This cannot be undone.", {yes:"delete"})) return;
  await fetch("/api/projects/"+activeProject.id,{method:"DELETE"});
  await refreshProjects("");
};

/* ---------- sidebar Library (personas, prompts, chains, skills) ---------- */
let _libData={skills:[], chains:[], prompts:[], personas:[]}, _pinnedSkill=null, _activePersona=null;

function renderComposerPins(){
  const bar=$("#skillPinBar");
  if(!bar) return;
  if(!_pinnedSkill && !_activePersona){ bar.hidden=true; bar.innerHTML=""; return; }
  bar.hidden=false; bar.innerHTML="";
  if(_activePersona){
    const pill=document.createElement("span"); pill.className="skill-pin persona";
    const lbl=document.createElement("span"); lbl.textContent=(_activePersona.icon||"✦")+" persona:";
    const nm=document.createElement("b"); nm.textContent=_activePersona.title||_activePersona.name;
    const x=document.createElement("button"); x.type="button"; x.textContent="✕"; x.title="Deactivate persona";
    x.onclick=()=>setActivePersona(null);
    pill.append(lbl, nm, x); bar.appendChild(pill);
  }
  if(_pinnedSkill){
    const pill=document.createElement("span"); pill.className="skill-pin";
    const lbl=document.createElement("span"); lbl.textContent="✦ skill:";
    const nm=document.createElement("b"); nm.textContent=_pinnedSkill;
    const x=document.createElement("button"); x.type="button"; x.textContent="✕"; x.title="Clear pinned skill";
    x.onclick=()=>setPinnedSkill(null);
    pill.append(lbl, nm, x); bar.appendChild(pill);
  }
}
function setPinnedSkill(name){ _pinnedSkill = name || null; renderComposerPins(); }
function setActivePersona(persona){ _activePersona = persona || null; renderComposerPins(); }

function setSideTab(pane){
  const isLib = pane==="library";
  $("#sideTabChats")?.classList.toggle("active", !isLib);
  $("#sideTabLib")?.classList.toggle("active", isLib);
  $("#sideTabChats")?.setAttribute("aria-selected", String(!isLib));
  $("#sideTabLib")?.setAttribute("aria-selected", String(isLib));
  if($("#chatsPane")) $("#chatsPane").hidden=isLib;
  if($("#libraryPane")) $("#libraryPane").hidden=!isLib;
  if(isLib && (!_libData.skills.length && !_libData.chains.length)) refreshLibrary();
}

function renderLibrary(){
  const box=$("#libList"); if(!box) return;
  const q=($("#libFilter")?.value||"").trim().toLowerCase();
  const mineCount=(_libData.skills||[]).filter(s=>s.editable).length
    +(_libData.chains||[]).filter(c=>c.editable).length
    +(_libData.prompts||[]).length+(_libData.personas||[]).length;
  const badge=$("#libMineCount");
  if(badge){ badge.hidden=!mineCount; badge.textContent=String(mineCount); }
  box.innerHTML="";

  const sortItems=arr=>arr.slice().sort((a,b)=>(b.editable?1:0)-(a.editable?1:0) || a.name.localeCompare(b.name));
  const match=it=>!q || (it.name||"").toLowerCase().includes(q) || (it.title||"").toLowerCase().includes(q) || (it.description||"").toLowerCase().includes(q);
  const onSaved=()=>{ _slashTools=null; refreshLibrary(); };

  const addSection=(title, items, kind)=>{
    const filtered=sortItems(items||[]).filter(match);
    if(!filtered.length && (kind==="persona"||kind==="prompt") && !q) return;
    const sec=document.createElement("div"); sec.className="lib-sec";
    sec.textContent=title+" ("+filtered.length+")";
    box.appendChild(sec);
    if(!filtered.length){
      const em=document.createElement("div"); em.className="empty";
      em.textContent=q ? "no matches" : ("no "+title.toLowerCase()+" yet");
      box.appendChild(em); return;
    }
    for(const it of filtered){
      const row=document.createElement("div"); row.className="lib-row";
      row.title=(it.description||it.title||it.name);
      const main=document.createElement("div"); main.className="lib-main";
      const nm=document.createElement("div"); nm.className="lib-name";
      nm.appendChild(document.createTextNode((kind==="persona"?((it.icon||"✦")+" "):"")+(it.title||it.name)));
      if(it.editable || kind==="prompt" || kind==="persona"){
        const tag=document.createElement("span"); tag.className="lib-mine"; tag.textContent="mine";
        nm.appendChild(tag);
      }
      const desc=document.createElement("div"); desc.className="lib-desc";
      desc.textContent=it.description || (kind==="chain" ? ((it.steps||0)+" step(s)") : "");
      main.append(nm, desc);
      row.appendChild(main);

      const runBtn=document.createElement("button");
      runBtn.type="button"; runBtn.className="lib-act go";
      runBtn.textContent=kind==="chain"?"▶":(kind==="prompt"?"Insert":(kind==="persona"?"On":"Use"));
      const triggerItem=async()=>{
        if(kind==="skill"){
          setPinnedSkill(it.name);
          if(isNarrow()) closeDrawers();
          $("#input")?.focus();
        } else if(kind==="persona"){
          setActivePersona(_activePersona && _activePersona.name===it.name ? null : it);
          if(isNarrow()) closeDrawers();
          $("#input")?.focus();
        } else if(kind==="prompt" && window.JayLibrary){
          const filled=await JayLibrary.openFillPromptModal(it);
          if(filled==null) return;
          if(isNarrow()) closeDrawers();
          const el=$("#input"); el.innerHTML=_ceRenderLines(filled); el.focus();
        } else if(kind==="chain" && window.JayLibrary){
          const inp=await JayLibrary.openRunChainModal(it.name, it.description||"");
          if(!inp) return;
          if(isNarrow()) closeDrawers();
          const el=$("#input");
          el.innerHTML=_ceRenderLines("/chain "+it.name+" "+inp);
          $("#form").requestSubmit();
        }
      };
      runBtn.onclick=(ev)=>{ ev.stopPropagation(); triggerItem(); };
      row.onclick=triggerItem;

      const editBtn=document.createElement("button");
      editBtn.type="button"; editBtn.className="lib-act";
      editBtn.textContent=(it.editable||kind==="prompt"||kind==="persona") ? "✎" : "⧉";
      editBtn.onclick=(ev)=>{
        ev.stopPropagation();
        if(!window.JayLibrary) return;
        if(kind==="skill") JayLibrary.openSkillModal({name:it.name, mode:"edit", onSaved});
        else if(kind==="chain") JayLibrary.openChainModal({name:it.name, mode:"edit", onSaved});
        else if(kind==="prompt") JayLibrary.openPromptModal({prompt:it, onSaved});
        else if(kind==="persona") JayLibrary.openPersonaModal({persona:it, onSaved});
      };
      row.append(runBtn, editBtn);
      box.appendChild(row);
    }
  };
  addSection("Personas", _libData.personas, "persona");
  addSection("Prompts", _libData.prompts, "prompt");
  addSection("Chains", _libData.chains, "chain");
  addSection("Skills", _libData.skills, "skill");
}

async function refreshLibrary(){
  try{
    const [rLib, rPr, rPe]=await Promise.all([
      fetch("/api/user/library"), fetch("/api/user/prompts"), fetch("/api/user/personas")
    ]);
    const lib=rLib.ok ? await rLib.json() : {skills:[], chains:[]};
    const pr=rPr.ok ? await rPr.json() : {prompts:[]};
    const pe=rPe.ok ? await rPe.json() : {personas:[]};
    _libData={skills:lib.skills||[], chains:lib.chains||[], prompts:pr.prompts||[], personas:pe.personas||[]};
    renderLibrary();
  }catch(_){}
}

$("#sideTabChats")?.addEventListener("click", ()=>setSideTab("chats"));
$("#sideTabLib")?.addEventListener("click", ()=>setSideTab("library"));
$("#libFilter")?.addEventListener("input", renderLibrary);
$("#libNewSkill")?.addEventListener("click", ()=>{
  if(window.JayLibrary) JayLibrary.openSkillModal({mode:"new", onSaved:()=>{ _slashTools=null; refreshLibrary(); }});
});
$("#libNewChain")?.addEventListener("click", ()=>{
  if(window.JayLibrary) JayLibrary.openChainModal({mode:"new", onSaved:()=>{ _slashTools=null; refreshLibrary(); }});
});
$("#libNewPrompt")?.addEventListener("click", ()=>{
  if(window.JayLibrary) JayLibrary.openPromptModal({onSaved:()=>{ _slashTools=null; refreshLibrary(); }});
});
$("#libNewPersona")?.addEventListener("click", ()=>{
  if(window.JayLibrary) JayLibrary.openPersonaModal({onSaved:()=>{ _slashTools=null; refreshLibrary(); }});
});

/* ---------- tool approval ---------- */
function renderConfirm(d){
  const c=document.createElement("div"); c.className="confirm";
  c.innerHTML="<div>approve <span class='tool'>"+esc_html(d.tool)+"</span>?</div>"+
    (d.reason?"<div class='why'></div>":"")+"<pre></pre>"+
    "<div class='row'><button class='approve'>approve</button><button class='deny'>deny</button></div>";
  if(d.reason) c.querySelector(".why").textContent="⚠ "+d.reason;
  c.querySelector("pre").textContent=esc(d.args);
  const fin=ok=>{ c.classList.add("done");
    c.innerHTML="<span class='verdict "+(ok?"ok":"no")+"'>"+(ok?"✓ approved":"✗ denied")+
      "</span> <span class='tool'>"+esc_html(d.tool)+"</span>"; };
  c.querySelector(".approve").onclick=async()=>{ await approve(d.confirmation_id,true); fin(true); };
  c.querySelector(".deny").onclick=async()=>{ await approve(d.confirmation_id,false); fin(false); };
  // inline in the response flow, right where the gated call paused — appending
  // to #log would pin the card at the bottom, detached from its context
  (cur && cur.flow ? cur.flow : log).appendChild(c); stick();
}
async function approve(cid, ok){
  await fetch("/api/approve/"+currentRun,{method:"POST",headers:{"content-type":"application/json"},
    body:JSON.stringify({confirmation_id:cid, approved:ok})});
}

/* ---------- structured questions (ask.user) ---------- */
function renderQuestions(d){
  const wrap=document.createElement("div"); wrap.className="ask";
  const head=document.createElement("div"); head.className="ask-head";
  head.textContent="A few questions before continuing"; wrap.appendChild(head);
  const qEls=[];
  (d.questions||[]).forEach((q,qi)=>{
    const qd=document.createElement("div"); qd.className="ask-q";
    const qt=document.createElement("div"); qt.className="ask-qt"; qt.textContent=q.text; qd.appendChild(qt);
    const opts=q.options||[];
    if(q.type==="free_text" || !opts.length){
      const ta=document.createElement("textarea"); ta.className="ask-text"; ta.rows=2;
      ta.placeholder="Type your answer…"; qd.appendChild(ta);
      qEls.push({q, kind:"free", ta});
    } else {
      const multi=q.type==="multi_select";
      const name="q_"+d.ask_id+"_"+qi; const inputs=[];
      opts.forEach(opt=>{
        const lab=document.createElement("label"); lab.className="ask-opt";
        const inp=document.createElement("input"); inp.type=multi?"checkbox":"radio";
        inp.name=name; inp.value=opt; lab.appendChild(inp);
        const sp=document.createElement("span"); sp.textContent=opt; lab.appendChild(sp);
        qd.appendChild(lab); inputs.push(inp);
      });
      let other=null;
      if(q.allow_text){
        other=document.createElement("input"); other.type="text"; other.className="ask-text";
        other.placeholder="Other / add detail…"; qd.appendChild(other);
      }
      qEls.push({q, kind:multi?"multi":"single", inputs, other});
    }
    wrap.appendChild(qd);
  });
  const row=document.createElement("div"); row.className="row";
  const submit=document.createElement("button"); submit.className="approve"; submit.textContent="Submit answers";
  row.appendChild(submit); wrap.appendChild(row);
  const runId=currentRun;
  submit.onclick=async()=>{
    const answers={};
    for(const e of qEls){
      if(e.kind==="free"){ answers[e.q.id]={value:e.ta.value.trim(), text:""}; }
      else if(e.kind==="single"){ const c=e.inputs.find(i=>i.checked);
        answers[e.q.id]={value:c?c.value:"", text:e.other?e.other.value.trim():""}; }
      else { const vals=e.inputs.filter(i=>i.checked).map(i=>i.value);
        answers[e.q.id]={value:vals, text:e.other?e.other.value.trim():""}; }
    }
    submit.disabled=true;
    try{
      await fetch("/api/answer/"+runId,{method:"POST",headers:{"content-type":"application/json"},
        body:JSON.stringify({ask_id:d.ask_id, answers})});
      // collapse the card into a compact Q→A summary — a dead disabled form with
      // "answers sent" told you nothing; keep what you actually answered visible
      wrap.classList.add("answered");
      wrap.innerHTML="";
      const hd=document.createElement("div"); hd.className="ask-head";
      hd.textContent="A few questions before continuing — answered"; wrap.appendChild(hd);
      for(const e of qEls){
        const a=answers[e.q.id]||{};
        const val=Array.isArray(a.value)?a.value.join(", "):(a.value||"");
        const txt=[val,a.text].filter(Boolean).join(" — ")||"(no answer)";
        const line=document.createElement("div"); line.className="ask-ans";
        const qs=document.createElement("span"); qs.className="q"; qs.textContent=e.q.text;
        const vs=document.createElement("span"); vs.className="v"; vs.textContent=txt;
        line.append(qs,vs); wrap.appendChild(line);
      }
      setStatus("running…", true);
    }catch(err){ submit.disabled=false; dlgAlert("Could not send answers: "+err); }
  };
  // inline in the response flow where the ask fired (same as confirmations)
  (cur && cur.flow ? cur.flow : log).appendChild(wrap); stick();
  setStatus("waiting for your answer…", true);
}

/* Run ended with an unresolved confirm/ask card: collapse it — a live
   approve button against a dead run posts to a void and reads as a UI lie
   (seen in a demo screenshot: approve card still open under "done · ok"). */
function expireCards(){
  document.querySelectorAll("#log .confirm:not(.done)").forEach(c=>{
    c.classList.add("done");
    c.innerHTML="<span class='verdict no'>✗ expired</span> "+
      "<span class='meta'>the run ended before an answer</span>";
  });
  document.querySelectorAll("#log .ask:not(.answered)").forEach(w=>{
    w.classList.add("answered");
    w.innerHTML="<div class='ask-head'>A few questions before continuing — "+
      "expired (the run ended)</div>";
  });
}

/* ---------- run / stream ---------- */
function openStream(runId, cursor=0){
  const source=new EventSource("/api/stream/"+runId+(cursor?"?after="+cursor:""));
  es=source;
  const live=()=>es===source && currentRun===runId;
  currentRun=runId;
  if(pending){ pending.run_id=runId; pending.status="running"; }
  LS.setItem("jaynet.activeRun", runId);   // persist for reconnect on refresh
  syncChatServer();                        // lets OTHER devices attach mid-run
  const onEv = h => e => {
    if(!live()) return;
    try{
      const event=JSON.parse(e.data), seq=Number(e.lastEventId||event.seq);
      if(seq && seq<=cursor) return;
      h(event);
      if(seq) cursor=seq;
    }catch(_){}
  };
  const handle = ev => {
    if(pending){
      if(ev.type==="run_start" && pending.user_message==="(reconnected)"
         && ev.data.message && ev.data.message!=="(fast-path)")
        pending.user_message=ev.data.message;
      pending.events.push(ev);
    }
    applyEvent(cur, ev);
  };
  ["run_start","tool_selection","model_start","model_turn","tool_result","confirmation","token","cost","output","budget_warning","progress",
   "subagent_start","subagent_finish","compaction","context_warning","verify","verify_giveup","fresh_retry","markup_leak","requirements_gate","output_validation","task_state","todos","badge","guard_fired"]
    .forEach(t=>es.addEventListener(t, onEv(handle)));
  es.addEventListener("confirmation_request", onEv(ev=>renderConfirm(ev.data)));
  es.addEventListener("questions_request", onEv(ev=>renderQuestions(ev.data)));
  const finish = ev => {
    if(pending) pending.events.push(ev);
    if(ev.data.prompt_tokens){
      // Calibrate the ctx meter: real first-turn prompt minus the chat text we
      // sent = fixed overhead (system prompt, tool schemas, skill catalog).
      ctxWin=ev.data.context_tokens||ctxWin;
      const sentChars=histChars()+(((pending||{}).user_message)||"").length;
      ctxOH=Math.max(0, ev.data.prompt_tokens-sentChars/4);
    }
    finalize(cur, ev.data, chat.turns.length);
    if(pending){
      if(ev.data.compact){
        // /compact: swap the whole turn list for [summary turn, kept tail turns].
        // The summary turn's answer is the raw brief (what history re-seeds from);
        // its events replay the display bubble (summary + footer) on re-render.
        const c=ev.data.compact, keepN=Math.floor((c.kept_messages||0)/2);
        chat.turns=[{ user_message:pending.user_message, answer:c.summary||"",
                      run_id:ev.run_id, status:ev.data.status, trajectory:"",
                      events:pending.events, compacted:{dropped:c.dropped_messages||0,
                        kept:c.kept_messages||0, instruction:c.instruction||""} },
                    ...(keepN?chat.turns.slice(-keepN):[])];
        sep("— compacted: "+(c.dropped_messages||0)+" messages → summary —");
      }else{
        pending.answer=ev.data.answer||""; pending.status=ev.data.status; pending.run_id=ev.run_id;
        pending.trajectory=ev.data.trajectory||"";
        if(_pendingRegen){
          pending.versions=[..._pendingRegen.versions,
            {answer:pending.answer, events:pending.events||[], status:pending.status,
             run_id:pending.run_id, time:pending.time}];
          pending.verIdx=pending.versions.length-1;
          _pendingRegen=null;
        }
        chat.turns.push(pending);
        attachTurnActions(cur);   // the row lands once the turn exists
      }
      const wasImp=/^\/imp/.test(pending.user_message||"");
      const wasGoal=/^\/(goal|loop)/.test(pending.user_message||"");
      pending=null;
      // Save-by-default: persist unsaved chats too (skipped in temporary chat mode).
      if(!temporaryChat){
        if(saveChatsDefault && !chat.saved) saveChat(); else syncIfSaved();
      }
      persistChat();
      if(wasImp||wasGoal) loadMe();      // /imp* changed the brain badge, /goal* the goal chip
      if(!activeProject) FileUI.refresh(); }         // show files this turn produced
    renderCtxMeter();
    setStatus("done · "+ev.data.status, false);
    es.close(); es=null; currentRun=null; cur=null;
    LS.removeItem("jaynet.activeRun");
    expireCards();              // no live approve/ask cards past the end
    drainQueue();               // a queued follow-up fires as its own turn
  };
  es.addEventListener("run_finish", onEv(finish));

  const terminal = () => {
    if(es){ es.close(); es=null; }
    if(pending && pending.user_message==="(reconnected)"){
      if(cur && cur.root && !cur.root.querySelector(".seg")) cur.root.remove();
      pending=null;
    }
    currentRun=null; cur=null;
    LS.removeItem("jaynet.activeRun");
    setStatus("stream lost — the run may still finish server-side; reload to reconnect", false);
    drainQueue();
  };
  const recover = async () => {
    if(!live()) return;
    try{
      const r=await fetch("/api/v1/runs/"+runId);
      if(r.ok){
        const d=await r.json();
        if(!live()) return;
        if(d.status!=="running"){
          // The run finished and its in-memory replay may already be gone.
          finish({run_id:runId, data:{status:d.status, answer:d.final_answer||""}});
          return;
        }
        // Some proxies close SSE cleanly instead of letting EventSource retry.
        // Poll the authoritative run state, then reopen while it is still live.
        setStatus("stream interrupted — reconnecting…", true);
        setTimeout(()=>{
          if(!live()) return;
          if(es){ es.close(); es=null; }
          currentRun=null;
          openStream(runId, cursor);
        },1000);
        return;
      }
    }catch(_){}
    if(live()) terminal();
  };
  // CONNECTING uses the browser's native Last-Event-ID retry. CLOSED needs the
  // status fallback above: it can mean either a proxy EOF or a finished run.
  es.onerror=()=>{
    if(!live()) return;
    if(es && es.readyState===EventSource.CONNECTING){
      setStatus("stream interrupted — reconnecting…", true);
      return;
    }
    recover();
  };
}
/* ---------- chat attachments ---------- */
let pendingAttachments=[];
$("#attachBtn").addEventListener("click", ()=>$("#fileInput").click());
function extFor(mime){ return ({"image/png":".png","image/jpeg":".jpg","image/gif":".gif",
  "image/webp":".webp","image/bmp":".bmp"})[mime]||".png"; }
async function uploadFiles(files){
  for(const f of files){
    const name=f.name||("pasted-"+Date.now()+extFor(f.type));
    try{
      const r=await fetch("/api/upload?filename="+encodeURIComponent(name),{method:"POST",body:f});
      if(!r.ok){ const e=await r.json().catch(()=>({})); await dlgAlert("Upload failed for "+name+": "+(e.detail||r.status)); continue; }
      pendingAttachments.push(await r.json());
    }catch(err){ await dlgAlert("Upload error for "+name+": "+err); }
  }
  renderChips();
}
$("#fileInput").addEventListener("change", async ()=>{
  await uploadFiles(Array.from($("#fileInput").files||[]));
  $("#fileInput").value="";
});
/* ---------- mic dictation (local whisper stt slot) ----------
   MediaRecorder gives webm/opus, but whisper.cpp without ffmpeg only decodes
   WAV — so the recording is resampled to 16 kHz mono and encoded as PCM WAV
   here in the browser, then forwarded by /api/stt to the stt slot. */
let _micRec=null, _micChunks=[], _micStream=null;
function _wavEncode(samples, rate){
  const n=samples.length, buf=new ArrayBuffer(44+n*2), v=new DataView(buf);
  const wr=(o,s)=>{ for(let i=0;i<s.length;i++) v.setUint8(o+i,s.charCodeAt(i)); };
  wr(0,"RIFF"); v.setUint32(4,36+n*2,true); wr(8,"WAVE"); wr(12,"fmt ");
  v.setUint32(16,16,true); v.setUint16(20,1,true); v.setUint16(22,1,true);
  v.setUint32(24,rate,true); v.setUint32(28,rate*2,true); v.setUint16(32,2,true);
  v.setUint16(34,16,true); wr(36,"data"); v.setUint32(40,n*2,true);
  for(let i=0;i<n;i++){ const s=Math.max(-1,Math.min(1,samples[i]));
    v.setInt16(44+i*2, s<0?s*0x8000:s*0x7FFF, true); }
  return new Blob([buf],{type:"audio/wav"});
}
async function _blobToWav(blob){
  const ctx=new (window.AudioContext||window.webkitAudioContext)();
  try{
    const buf=await ctx.decodeAudioData(await blob.arrayBuffer());
    const rate=16000, len=Math.max(1,Math.ceil(buf.duration*rate));
    const off=new OfflineAudioContext(1,len,rate);
    const src=off.createBufferSource(); src.buffer=buf; src.connect(off.destination); src.start();
    const rendered=await off.startRendering();
    return _wavEncode(rendered.getChannelData(0),rate);
  } finally { ctx.close().catch(()=>{}); }
}
async function micToggle(){
  if(_micRec){ _micRec.stop(); return; }           // second click: stop+send
  let stream;
  try{ stream=await navigator.mediaDevices.getUserMedia({audio:true}); }
  catch(e){ toast("microphone access denied"); return; }
  _micStream=stream; _micChunks=[];
  const rec=new MediaRecorder(stream);
  _micRec=rec;
  rec.ondataavailable=e=>{ if(e.data&&e.data.size) _micChunks.push(e.data); };
  rec.onstop=async()=>{
    _micRec=null;
    if(_micStream){ _micStream.getTracks().forEach(t=>t.stop()); _micStream=null; }
    $("#micBtn").classList.remove("rec");
    if(!_micChunks.length) return;
    const blob=new Blob(_micChunks,{type:rec.mimeType||"audio/webm"});
    try{
      toast("transcribing…");
      const wav=await _blobToWav(blob);
      const fd=new FormData();
      fd.append("file",new File([wav],"mic.wav",{type:"audio/wav"}));
      const r=await fetch("/api/stt",{method:"POST",body:fd});
      const j=await r.json().catch(()=>({}));
      if(!r.ok){ toast(j.detail||"transcription failed"); return; }
      if(j.text) insertIntoInput(j.text+" ");
      else toast("nothing recognized — silence or non-speech?");
    }catch(e){ toast("transcription failed: "+e.message); }
  };
  rec.start();
  $("#micBtn").classList.add("rec");
}
$("#micBtn").addEventListener("click", micToggle);
// only offer the mic when the whisper slot is actually up (server TCP probe)
fetch("/api/stt").then(r=>r.json()).then(j=>{ if(j.available) $("#micBtn").hidden=false; }).catch(()=>{});
/* ---------- smart paste: rich text -> markdown source ----------
   When the clipboard carries formatted text (a web page, a doc, rendered
   markdown), convert its HTML to markdown SOURCE and drop that at the cursor,
   so structure survives instead of being flattened. Plain text and raw markdown
   paste unchanged; image paste (handled below) is left alone. */
function htmlToMarkdown(html){
  // Parse inertly: DOMParser markup never executes (no load/error handlers
  // fire), unlike assigning to innerHTML on a live-document node.
  const root=new DOMParser().parseFromString(html,"text/html").body;
  root.querySelectorAll("script,style,noscript,head,meta,link,title").forEach(n=>n.remove());

  const inline = el => walk(el).replace(/\s+/g," ");
  function listBlock(el, ordered){
    let n=1; const lines=[];
    Array.from(el.children).filter(c=>c.tagName && c.tagName.toLowerCase()==="li").forEach(li=>{
      const marker = ordered ? (n++)+". " : "- ";
      const parts = walk(li).trim().split("\n");
      lines.push(marker + (parts.shift()||""));
      parts.forEach(p=> lines.push(p.length ? "  "+p : ""));   // indent continuations/nested
    });
    return lines.join("\n");
  }
  function tableBlock(tbl){
    const rows=Array.from(tbl.querySelectorAll("tr")); if(!rows.length) return "";
    const cells = tr => Array.from(tr.querySelectorAll("th,td")).map(c=>inline(c).trim().replace(/\|/g,"\\|"));
    const head=cells(rows[0]);
    const out=["| "+head.join(" | ")+" |", "| "+head.map(()=>"---").join(" | ")+" |"];
    rows.slice(1).forEach(tr=>{ const c=cells(tr); if(c.length) out.push("| "+c.join(" | ")+" |"); });
    return out.join("\n");
  }
  function applyInlineStyle(el, s){
    const st=el.style; if(!st) return s;
    const lead=(s.match(/^\s*/)||[""])[0], trail=(s.match(/\s*$/)||[""])[0];
    let core=s.slice(lead.length, s.length-trail.length);
    if(!core) return s;
    const fw=(st.fontWeight||"")+"";
    if(fw==="bold"||fw==="bolder"||parseInt(fw,10)>=600) core="**"+core+"**";
    const fs=(st.fontStyle||"");
    if(fs==="italic"||fs==="oblique") core="*"+core+"*";
    if(/line-through/.test((st.textDecorationLine||"")+(st.textDecoration||""))) core="~~"+core+"~~";
    return lead+core+trail;
  }
  function elem(el){
    switch(el.tagName.toLowerCase()){
      case "h1": return "\n\n# "     +inline(el).trim()+"\n\n";
      case "h2": return "\n\n## "    +inline(el).trim()+"\n\n";
      case "h3": return "\n\n### "   +inline(el).trim()+"\n\n";
      case "h4": return "\n\n#### "  +inline(el).trim()+"\n\n";
      case "h5": return "\n\n##### " +inline(el).trim()+"\n\n";
      case "h6": return "\n\n###### "+inline(el).trim()+"\n\n";
      case "strong": case "b":       { const s=inline(el).trim(); return s?"**"+s+"**":""; }
      case "em": case "i":           { const s=inline(el).trim(); return s?"*"+s+"*":""; }
      case "s": case "del": case "strike": { const s=inline(el).trim(); return s?"~~"+s+"~~":""; }
      case "code": return "`"+el.textContent+"`";
      case "pre":  return "\n\n```\n"+el.textContent.replace(/\n+$/,"")+"\n```\n\n";
      case "a":    { const h=(el.getAttribute("href")||"").trim(); const t=inline(el).trim()||h; return h?"["+t+"]("+h+")":t; }
      case "img":  { const alt=(el.getAttribute("alt")||"").trim(); const src=(el.getAttribute("src")||"").trim(); return (src&&/^(https?:|data:)/.test(src))?"!["+alt+"]("+src+")":alt; }
      case "br":   return "\n";
      case "hr":   return "\n\n---\n\n";
      case "p": case "div": { const s=walk(el).trim(); return s?"\n\n"+s+"\n\n":""; }
      case "blockquote":    { const t=walk(el).trim(); return t?"\n\n"+t.split("\n").map(l=>"> "+l).join("\n")+"\n\n":""; }
      case "ul": return "\n\n"+listBlock(el,false)+"\n\n";
      case "ol": return "\n\n"+listBlock(el,true)+"\n\n";
      case "table": return "\n\n"+tableBlock(el)+"\n\n";
      default: return applyInlineStyle(el, walk(el));   // span/font: honor style-based bold/italic
    }
  }
  function walk(node){
    let out="";
    node.childNodes.forEach(ch=>{
      if(ch.nodeType===3) out += ch.nodeValue.replace(/\s+/g," ");
      else if(ch.nodeType===1) out += elem(ch);
    });
    return out;
  }
  return walk(root).replace(/[ \t]+\n/g,"\n").replace(/\n{3,}/g,"\n\n").replace(/^\s+|\s+$/g,"");
}

function insertIntoInput(text){
  const el=$("#input"); if(!el) return;
  el.focus();
  let done=false;
  try{ done = document.execCommand && document.execCommand("insertText", false, text); }catch(e){ done=false; }
  if(!done){                                  // fallback for contenteditable: insert at caret
    const sel=getSelection();
    if(sel && sel.rangeCount){
      const r=sel.getRangeAt(0); r.deleteContents();
      const node=document.createTextNode(text); r.insertNode(node);
      r.setStartAfter(node); r.collapse(true); sel.removeAllRanges(); sel.addRange(r);
    } else { el.appendChild(document.createTextNode(text)); }
  }
  composerRender();                           // normalise + apply live styling
}

$("#input").addEventListener("paste", e=>{
  const cd=e.clipboardData; if(!cd) return;
  // leave image paste to the handler below
  if(Array.from(cd.items||[]).some(it=>it.kind==="file" && it.type.startsWith("image/"))) return;
  const html = cd.getData ? cd.getData("text/html") : "";
  if(!html || !html.trim()) return;           // plain text / raw markdown -> default paste
  const md = htmlToMarkdown(html);
  if(!md) return;
  e.preventDefault();
  insertIntoInput(md);
});

// Paste images / screenshots straight into the composer (Ctrl/Cmd+V) — works
// anywhere on the page, not just when the textarea is focused. Skips when the
// file editor modal is open so pasting into code doesn't hijack the image.
document.addEventListener("paste", async e=>{
  const ed=$("#editorModal"); if(ed && !ed.hidden) return;
  const items=Array.from((e.clipboardData||{}).items||[]);
  const files=items.filter(it=>it.kind==="file" && it.type.startsWith("image/"))
                   .map(it=>it.getAsFile()).filter(Boolean);
  if(!files.length) return;            // no image -> let normal text paste happen
  e.preventDefault();
  await uploadFiles(files);
});
function renderChips(){
  const box=$("#chips"); box.innerHTML="";
  pendingAttachments.forEach((a,i)=>{
    const c=document.createElement("div"); c.className="chip";
    if(a.kind==="image"){ const im=document.createElement("img"); im.src="/api/upload/"+a.id; c.appendChild(im); }
    const nm=document.createElement("span"); nm.className="nm"; nm.textContent=a.name+" ("+fmtSize(a.size)+")"; c.appendChild(nm);
    const x=document.createElement("span"); x.className="x"; x.textContent="×"; x.title="remove";
    x.onclick=()=>{ pendingAttachments.splice(i,1); renderChips(); }; c.appendChild(x);
    box.appendChild(c);
  });
}

/* ---------- send queue: type while a run is live --------------------------
   The brain awaits specialist delegations mid-turn (it needs the result), so
   a run can hold the chat for minutes. Instead of blocking, a message sent
   during a run queues as a chip above the composer and auto-fires when the
   run ends (finish, error or cancel). The send button with an EMPTY composer
   is still Stop. */
const sendQueue=[];
function renderQueue(){
  const box=$("#queue"); if(!box) return;
  box.innerHTML="";
  if(!sendQueue.length){ box.hidden=true; return; }
  box.hidden=false;
  sendQueue.forEach((q,i)=>{
    const c=document.createElement("span"); c.className="qchip";
    c.title=q.msg||"(attachments)";
    c.textContent="⧉ "+(q.msg||"(attachments)").slice(0,60);
    const x=document.createElement("span"); x.className="x"; x.textContent="×"; x.title="remove from queue";
    x.onclick=()=>{ sendQueue.splice(i,1); renderQueue(); };
    c.appendChild(x); box.appendChild(c);
  });
}
function drainQueue(){
  if(sending || currentRun || !sendQueue.length) return;
  const n=sendQueue.shift(); renderQueue();
  sendNow(n.msg, n.atts);
}

async function sendNow(msg, atts, opts){
  if(sending || currentRun){ sendQueue.push({msg,atts}); renderQueue(); return; }
  const epoch=chatEpoch;
  sending=true;
  try{
    await postTurn(msg, atts, opts, epoch);
  }catch(error){
    if(epoch!==chatEpoch) return;
    cur=null; pending=null; currentRun=null;
    sendQueue.unshift({msg,atts}); renderQueue();
    setStatus("Could not confirm delivery. Check the chat before retrying.", false);
  }finally{
    if(epoch===chatEpoch) sending=false;
  }
}

async function postTurn(msg, atts, opts, epoch){
  const preserveComposer=!!(opts && opts.preserveComposer);
  if(!preserveComposer){
    _histPush(msg); _histIdx=null;
    composerClear();
  }
  stickBottom=true;   // a new turn re-engages follow-to-bottom
  if(chat.turns.length) sep(turnLabel(chat.turns.length+1, new Date().toISOString()));
  addMsg(msg||"(attachments)","user", atts);
  cur=startResponse();
  pending={ user_message:msg, events:[], answer:null, status:null, run_id:null,
            time:new Date().toISOString(),
            // persist {id,name,kind} so the message still shows its
            // images/files after reload, on other devices and in saved chats
            atts:atts.map(a=>({id:a.id, name:a.name, kind:a.kind})) };
  setStatus("running…", true);
  const history=[];
  for(const t of chat.turns){
    if(t.compacted){   // /compact summary turn: re-seed context, not a literal exchange
      history.push({role:"user",content:"[The earlier part of this conversation was compacted into the summary below. Treat it as established context.]\n\n"+t.answer});
      history.push({role:"assistant",content:"Understood — I have the conversation summary and will continue from it."});
      continue;
    }
    history.push({role:"user",content:t.user_message});
    history.push({role:"assistant",content:t.answer||"",trajectory:t.trajectory||""}); }
  const chatDisabled=[];
  if($("#tWeb") && !$("#tWeb").checked) chatDisabled.push("web.*");
  if($("#tCode") && !$("#tCode").checked) chatDisabled.push("code.*");
  if($("#tMem") && !$("#tMem").checked) chatDisabled.push("memory.*");
  const r=await fetch("/api/chat",{method:"POST",headers:{"content-type":"application/json"},
    body:JSON.stringify({message:msg, history, share_private:$("#share")?.checked, auto_confirm:$("#auto")?.checked, think:$("#think")?.checked, budget_overrides:budgetOverrides(), compaction:compactionOverride(), parallel_tools:parallelOverride(), sampling:samplingOverride(), sub_budget:subBudgetOverride(), architect_threshold:archThreshold(), architect_mode:archMode(), attachments:atts.map(a=>a.id), project_id:(activeProject?activeProject.id:null), conversation_id:ensureCid(), mode:CHAT_MODE?"chat":"orch", temporary:temporaryChat, disabled_tools:chatDisabled.length?chatDisabled:null, persona:_activePersona?_activePersona.name:null})});
  if(epoch!==chatEpoch) return;
  // Terminal error states (FE-3): an expired session, an oversized prompt or
  // any non-OK response carries NO run_id — without this the UI opened a
  // stream for "undefined" and spun "running…" forever with the prompt gone.
  if(!r.ok){
    if(r.status===401){ location.href="/login"; return; }
    let detail="request failed ("+r.status+")";
    try{ const d=await r.json(); if(d && d.detail) detail=String(d.detail); }catch(e){}
    if(epoch!==chatEpoch) return;
    if(cur && cur.root && !cur.root.querySelector(".seg")){ cur.root.remove(); }
    cur=null; pending=null;
    sendQueue.unshift({msg, atts}); renderQueue();   // back to the queue, not lost
    setStatus("not sent: "+detail, false);
    return;
  }
  const runId=(await r.json()).run_id;
  if(epoch!==chatEpoch) return;
  if(!runId) throw Error("missing run id");
  openStream(runId);
}

$("#form").addEventListener("submit", async e=>{
  e.preventDefault();
  let msg=composerText().trim();
  const atts=pendingAttachments.slice();
  if(msg.startsWith("/prompt ") && window.JayLibrary){
    const pname=msg.slice(8).trim().split(/\s+/)[0];
    const p=(_libData.prompts||[]).find(x=>x.name===pname);
    if(p){
      const filled=await JayLibrary.openFillPromptModal(p);
      if(filled!=null){ const el=$("#input"); el.innerHTML=_ceRenderLines(filled); el.focus(); }
      return;
    }
  }
  if(msg.startsWith("/persona ")){
    const pname=msg.slice(9).trim().split(/\s+/)[0];
    if(pname==="off"||pname==="none"){ setActivePersona(null); composerClear(); toast("persona cleared"); return; }
    const p=(_libData.personas||[]).find(x=>x.name===pname);
    if(p){ setActivePersona(p); composerClear(); toast("persona active: "+(p.title||p.name)); return; }
  }
  if(_pinnedSkill && msg && !msg.startsWith("/")){
    msg="/skill "+_pinnedSkill+" "+msg;
    setPinnedSkill(null);
  }
  // Run live: text queues a follow-up; an EMPTY composer makes send = STOP.
  if(currentRun || sending){
    if(msg || atts.length){
      sendQueue.push({msg, atts});
      pendingAttachments=[]; renderChips();
      composerClear(); renderQueue();
      setStatus("queued · run active", true);
      return;
    }
    if(!currentRun) return;
    const rid=currentRun;
    try{ await fetch("/api/cancel/"+rid,{method:"POST"}); }catch(_){}
    if(currentRun!==rid) return;
    LS.removeItem("jaynet.activeRun");
    setStatus("cancelling…", true);
    // Authoritative reset is the server's run_finish; but if it's delayed (cancel
    // landed during a blocking tool) or lost, force the UI back to the logo so the
    // Stop button + animation don't stick.
    setTimeout(()=>{
      if(currentRun===rid){
        try{ if(es) es.close(); }catch(_){}
        es=null; currentRun=null; cur=null;
        setStatus("cancelled", false);
        drainQueue();
      }
    }, 2500);
    return;
  }
  if(!msg && !atts.length) return;
  pendingAttachments=[]; renderChips();
  sendNow(msg, atts);
});
$("#input").addEventListener("keydown", e=>{ if(e.key==="Enter"&&!e.shiftKey){ e.preventDefault();
  // Enter never stops a run (that's the button with an empty composer); with
  // text it queues a follow-up while a run is live.
  if(currentRun && !composerText().trim() && !pendingAttachments.length) return;
  $("#form").requestSubmit(); } });

/* ---------- composer history: ArrowUp/Down recalls sent prompts ----------
   Sent messages (slash commands included) persist in localStorage, newest last.
   ArrowUp recalls only with the caret at the very start (so the first Up in a
   multi-line draft still just moves the caret); ArrowDown steps forward again
   and finally restores the stashed draft. The slash popup owns the arrows
   while it is open. */
const HIST_KEY="jaynet.inputHistory", HIST_MAX=50;
let _histIdx=null, _histDraft="";
function _hist(){ return lsGet(HIST_KEY,[]); }
function _histPush(msg){
  if(!msg) return;
  let h=_hist();
  if(h[h.length-1]!==msg){ h.push(msg); lsSet(HIST_KEY, h.slice(-HIST_MAX)); }
}
function _histShow(t){
  const el=$("#input");
  el.innerHTML=_ceRenderLines(t);
  _cePlaceCaret(t.length);
  el.focus();
}
$("#input").addEventListener("keydown", e=>{
  if(e.key!=="ArrowUp" && e.key!=="ArrowDown") return;
  const pop=$("#slashPop");
  if(pop && !pop.hidden) return;          // popup navigation owns the arrows
  const h=_hist(); if(!h.length) return;
  const {text, caret}=_ceRead(true);
  if(e.key==="ArrowUp"){
    if(caret!==0 && _histIdx===null) return;   // mid-text: normal caret move
    e.preventDefault();
    if(_histIdx===null){ _histDraft=text; _histIdx=h.length-1; }
    else if(_histIdx>0) _histIdx--;
    _histShow(h[_histIdx]);
  } else {
    if(_histIdx===null) return;
    if(caret!==text.length) return;            // mid-text: normal caret move
    e.preventDefault();
    if(_histIdx<h.length-1){ _histIdx++; _histShow(h[_histIdx]); }
    else { _histIdx=null; _histShow(_histDraft); }
  }
});
$("#input").addEventListener("input", ()=>{ _histIdx=null; });   // typing ends browsing

const _jb=$("#jumpBottom"); if(_jb) _jb.addEventListener("click", ()=>forceBottom());
updateJump();

/* ===================== rich composer engine =====================
   #input is contenteditable. The user types plain Markdown; we re-style it live
   on every input while keeping the *text content* equal to the raw Markdown
   (markers are shrunk to zero width, not removed) so: (a) the model receives
   exactly what was typed, and (b) caret math over text nodes stays 1:1 with the
   source. Lists indent and show a • ; #, **, _, ` are hidden and their content
   styled. */
let _ceComposing=false;
function _ceEsc(s){ return String(s).replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;"); }
const _BT=String.fromCharCode(96);   // backtick, kept out of template literals

// Inline: wrap **bold**, _italic_/*italic*, `code` — markers hidden, source intact.
function _ceInline(t){
  t=_ceEsc(t);
  const codeRe=new RegExp(_BT+"([^"+_BT+"\\n]+)"+_BT,"g");
  t=t.replace(codeRe,(m,x)=>'<span class="mk">'+_BT+'</span><code>'+x+'</code><span class="mk">'+_BT+'</span>');
  t=t.replace(/\*\*([^*\n]+)\*\*/g,(m,x)=>'<span class="mk">**</span><b>'+x+'</b><span class="mk">**</span>');
  t=t.replace(/(^|[^\w*])_([^_\n]+)_(?=[^\w]|$)/g,(m,p,x)=>p+'<span class="mk">_</span><i>'+x+'</i><span class="mk">_</span>');
  t=t.replace(/(^|[^*])\*([^*\n]+)\*(?!\*)/g,(m,p,x)=>p+'<span class="mk">*</span><i>'+x+'</i><span class="mk">*</span>');
  return t;
}

// One source line -> {cls, style, html}. Preserves every source char in the text.
function _ceLine(line){
  let m=line.match(/^(#{1,6})(\s+)(.*)$/);
  if(m){ const lvl=Math.min(m[1].length,3);
    return {cls:"h"+lvl, style:"", html:'<span class="mk">'+_ceEsc(m[1]+m[2])+'</span>'+_ceInline(m[3])}; }
  const lead=(line.match(/^[ \t]*/)||[""])[0];
  const rest=line.slice(lead.length);
  const baseLevels=Math.floor(lead.replace(/\t/g,"  ").length/2);
  m=rest.match(/^([-*])(\s+)(.*)$/);          // unordered -> • + indent
  if(m){ const depth=baseLevels+1;
    return {cls:"ul", style:"padding-left:"+(depth*1.3).toFixed(2)+"em",
      html:'<span class="mk">'+_ceEsc(lead)+'</span><span class="bul">'+_ceEsc(m[1]+m[2])+'</span>'+_ceInline(m[3])}; }
  m=rest.match(/^(\d+(?:\.\d+)*[.)]?|[A-Za-z][.)]|[ivxlcdmIVXLCDM]+[.)])(\s+)(.*)$/);   // ordered/lettered/roman -> indent, marker kept
  if(m){ const marker=m[1], seg=(marker.match(/\d+/g)||[]).length, depth=baseLevels+Math.max(seg,1);
    return {cls:"ol", style:"padding-left:"+(depth*1.3).toFixed(2)+"em",
      html:'<span class="mk">'+_ceEsc(lead)+'</span><span class="olm">'+_ceEsc(marker+m[2])+'</span>'+_ceInline(m[3])}; }
  return {cls:"", style:"", html:_ceInline(line)};
}

function _ceRenderLines(text){
  return text.split("\n").map(line=>{
    const r=_ceLine(line);
    return '<div class="cl'+(r.cls?(" "+r.cls):"")+'"'+(r.style?(' style="'+r.style+'"'):"")+'>'+(r.html||"<br>")+'</div>';
  }).join("");
}

// Read the (possibly browser-dirtied) DOM back to source, optionally tracking caret.
function _ceRead(withCaret){
  const el=$("#input"); const sel=withCaret?getSelection():null;
  const cont=(sel&&sel.rangeCount)?sel.getRangeAt(0).endContainer:null;
  const coff=(sel&&sel.rangeCount)?sel.getRangeAt(0).endOffset:0;
  let s="", caret=null;
  const rec=(node)=>{
    const kids=node.childNodes;
    for(let i=0;i<kids.length;i++){
      if(withCaret && cont===node && i===coff && caret===null) caret=s.length;
      const n=kids[i];
      if(n.nodeType===3){
        if(withCaret && cont===n) caret=s.length+Math.min(coff,n.nodeValue.length);
        s+=n.nodeValue;
      } else if(n.nodeType===1){
        if(n.tagName==="BR"){ s+="\n"; }
        else{ const block=(n.tagName==="DIV"||n.tagName==="P");
          if(block && s.length && !s.endsWith("\n")) s+="\n";
          rec(n);
          if(block && !s.endsWith("\n")) s+="\n"; }
      }
    }
    if(withCaret && cont===node && coff===kids.length && caret===null) caret=s.length;
  };
  rec(el);
  s=s.replace(/\u00a0/g," ");
  if(s.endsWith("\n")) s=s.slice(0,-1);
  if(caret===null) caret=s.length;
  return {text:s, caret:Math.min(caret,s.length)};
}

function _ceLineLen(line){ let n=0;
  (function w(x){ x.childNodes.forEach(c=>{ if(c.nodeType===3)n+=c.nodeValue.length;
    else if(c.nodeType===1 && c.tagName!=="BR") w(c); }); })(line); return n; }

function _ceSetCaretInLine(line, off){
  const range=document.createRange(), sel=getSelection(); let rem=off, target=null, tOff=0;
  (function w(x){ for(const c of x.childNodes){ if(target) return;
    if(c.nodeType===3){ if(rem<=c.nodeValue.length){ target=c; tOff=rem; return; } rem-=c.nodeValue.length; }
    else if(c.nodeType===1 && c.tagName!=="BR") w(c); } })(line);
  if(target) range.setStart(target,tOff); else range.setStart(line,0);
  range.collapse(true); sel.removeAllRanges(); sel.addRange(range);
}

function _cePlaceCaret(pos){
  const lines=[...$("#input").children]; if(!lines.length) return;
  let rem=Math.max(0,pos);
  for(let i=0;i<lines.length;i++){
    const len=_ceLineLen(lines[i]);
    if(rem<=len || i===lines.length-1){ _ceSetCaretInLine(lines[i], Math.min(rem,len)); return; }
    rem-=len+1;
    if(rem<0){ _ceSetCaretInLine(lines[i], len); return; }
  }
}

function _draftKey(){ return "jaynet.draft."+(chat.id || chat.cid || "_new"); }
function saveDraft(){
  try{
    const t=composerText();
    if(t && t.trim()) localStorage.setItem(_draftKey(), t);
    else localStorage.removeItem(_draftKey());
  }catch(_){}
}
function clearDraft(){ try{ localStorage.removeItem(_draftKey()); }catch(_){} }
function restoreDraft(){
  const el=$("#input"); if(!el) return;
  let saved="";
  try{ saved=localStorage.getItem(_draftKey())||""; }catch(_){}
  if(saved){ el.innerHTML=_ceRenderLines(saved); }
  else { el.innerHTML=""; }
}
function composerText(){ return _ceRead(false).text; }
function composerClear(){ const el=$("#input"); if(el){ el.innerHTML=""; el.focus(); slashHide(); } clearDraft(); }   // keep the caret in the box — Enter must not strand the user
function composerRender(){
  const el=$("#input"); if(!el) return;
  const {text,caret}=_ceRead(true);
  if(text===""){ el.innerHTML=""; clearDraft(); return; }     // empty -> show placeholder
  el.innerHTML=_ceRenderLines(text);
  _cePlaceCaret(caret);
  saveDraft();
}

$("#input").addEventListener("input", ()=>{ if(_ceComposing) return; composerRender(); });
$("#input").addEventListener("compositionstart", ()=>{ _ceComposing=true; });
$("#input").addEventListener("compositionend", ()=>{ _ceComposing=false; composerRender(); });

/* ===================== CLI keyboard shortcuts =====================
   /          focus composer (when focus is not in an input/editor)
   Ctrl/Cmd+K open sidebar + focus saved-chat filter
   Alt+M      toggle Orch <-> Chat mode
   Alt+N      new chat
   Alt+L      copy latest answer markdown to clipboard
   Escape     cancel active run when no modal/popover/slash menu is open */
document.addEventListener("keydown", e=>{
  const t=e.target;
  const inField=t && (t.tagName==="INPUT" || t.tagName==="TEXTAREA" || t.tagName==="SELECT" || t.isContentEditable);
  const modalOpen=!!document.querySelector(".modal-bg.show, .lightbox, .ovl:not([hidden])");
  if((e.ctrlKey || e.metaKey) && !e.shiftKey && !e.altKey && (e.key==="k" || e.key==="K")){
    if(modalOpen) return;
    e.preventDefault();
    if(document.body.classList.contains("collapse-chats")) $("#chatsToggle")?.click();
    if(isNarrow()) document.body.classList.add("show-chats");
    const flt=$("#chatFilter"); if(flt){ flt.focus(); flt.select(); }
    return;
  }
  if(e.altKey && !e.ctrlKey && !e.metaKey && !e.shiftKey && !modalOpen){
    const k=e.key.toLowerCase();
    if(k==="m"){ e.preventDefault(); switchChatMode(CHAT_MODE?"orch":"chat"); return; }
    if(k==="n"){ e.preventDefault(); $("#newChatTop")?.click(); return; }
    if(k==="l"){
      const last=[...chat.turns].reverse().find(x=>x && x.answer && !x.compacted);
      if(last){ e.preventDefault(); _copyText(last.answer); }
      return;
    }
  }
  if(!inField && !modalOpen && !e.ctrlKey && !e.metaKey && !e.altKey && e.key==="/"){
    e.preventDefault(); $("#input")?.focus(); return;
  }
  if(e.key==="Escape" && currentRun && !modalOpen){
    const popOpen=!!document.querySelector("#slashPop:not([hidden]), #qsPop:not([hidden]), #morePop:not([hidden])");
    if(!popOpen){
      e.preventDefault();
      const rid=currentRun;
      fetch("/api/cancel/"+rid,{method:"POST"}).catch(()=>{});
      LS.removeItem("jaynet.activeRun");
      setStatus("cancelling…", true);
    }
  }
});

/* ===================== slash-command preview =====================
   Typing `/...` as the whole message pops a filtered list above the composer.
   First level = meta commands + tool namespaces; typing `<ns>.` drills into
   that namespace's tools. Data: /api/tools (same list the admin page uses).
   Tab completes the highlighted entry, click works too; Enter always sends. */
const SLASH_META=[
  {name:"help",    desc:"command overview — /help tools, /help <tool>"},
  {name:"compact", desc:"summarize older history into a continuity brief"},
  {name:"imp",     desc:"impersonate another model as brain — /imp list; ends with /impstop"},
  {name:"impstop", desc:"stop impersonating; back to the default brain"},
  {name:"wgs",     desc:"skill-authoring session (writing-great-skills playbook)"},
  {name:"selftest", desc:"scoped tool/skill checks — all, tools, skills, or exact names"},
  {name:"llmwiki", desc:"view/grow/prune your LLM-maintained wiki (project or global)"},
  {name:"charter", desc:"charter interview: seed the active project's wiki with its charter"},
  {name:"skill",   desc:"force-load a personal or built-in skill — /skill <name> <request>"},
  {name:"chain",   desc:"run a personal or built-in chain — /chain <name> <input>"},
  {name:"prompt",  desc:"insert a saved prompt template — /prompt <name>"},
  {name:"persona", desc:"activate a saved persona — /persona <name|off>"},
  {name:"goal",    desc:"pursue an objective across runs — /goal <objective> [| done when: …]"},
  {name:"loop",    desc:"fresh-context objective loop — /loop <objective> [| done when: …]; STATE.md carries memory"},
];
let _slashTools=null, _slashSkills=[], _slashChains=[], _slashPrompts=[], _slashPersonas=[], _slashItems=[], _slashSel=0, _meData=null;
async function _slashData(){
  if(_slashTools) return _slashTools;
  try{
    const r=await fetch("/api/tools"); const d=await r.json();
    _slashTools=(d.tools||[]).filter(t=>t.enabled!==false)
      .map(t=>({name:t.name, desc:(t.description||"").split("\n")[0],
                params:Object.keys((t.parameters||{}).properties||{}).map(n=>({
                  name:n,
                  required:((t.parameters||{}).required||[]).includes(n),
                  desc:((((t.parameters||{}).properties||{})[n]||{}).description||"").split("\n")[0]
                }))}));
    _slashSkills=(d.skills||[]).map(s=>({name:s.name,origin:s.origin||"builtin",desc:(s.description||"").split("\n")[0]}));
    _slashChains=(d.chains||[]).map(c=>({name:c.name,origin:c.origin||"builtin",desc:(c.description||"").split("\n")[0]}));
    _slashPrompts=(d.prompts||[]).map(p=>({name:p.name,desc:(p.description||"prompt template").split("\n")[0]}));
    _slashPersonas=(d.personas||[]).map(p=>({name:p.name,desc:(p.description||p.title||"persona").split("\n")[0]}));
  }catch(_){ _slashTools=[]; _slashSkills=[]; _slashChains=[]; _slashPrompts=[]; _slashPersonas=[]; }
  return _slashTools;
}
/* Second-level candidates after `/cmd `: help topics, /imp models + options,
   or a tool's argument names (schema from /api/tools). `prior` = completed
   arg tokens; used arg names are not offered twice. */
function _slashArgCands(cmd, prior){
  const tools=_slashTools||[];
  const used=new Set(prior.map(p=>p.split("=")[0]));
  if(cmd==="help"){
    if(prior.length) return [];
    return [
      {token:"tools",   desc:"every tool, grouped by namespace"},
      {token:"compact", desc:"about /compact"},
      {token:"imp",     desc:"about /imp + /impstop"},
      {token:"wgs",     desc:"about /wgs"},
      {token:"selftest", desc:"about /selftest"},
      {token:"llmwiki", desc:"about /llmwiki"},
      {token:"charter", desc:"about /charter"},
      {token:"skill",   desc:"about /skill"},
      {token:"chain",   desc:"about /chain"},
      {token:"goal",    desc:"about /goal"},
      {token:"loop",    desc:"about /loop"},
      {token:"help",    desc:"about /help itself"},
    ].concat(tools.map(t=>({token:t.name, desc:t.desc})));
  }
  if(cmd==="skill"){
    if(prior.length) return [];
    return (_slashSkills||[]).map(s=>({
      token:s.name,
      desc:(s.origin==="user"?"[mine] ":"")+(s.desc||"skill"),
    }));
  }
  if(cmd==="chain"){
    if(prior.length) return [];
    return (_slashChains||[]).map(c=>({
      token:c.name,
      desc:(c.origin==="user"?"[mine] ":"")+(c.desc||"chain"),
    }));
  }
  if(cmd==="prompt"){
    if(prior.length) return [];
    return (_slashPrompts||[]).map(p=>({token:p.name, desc:p.desc||"prompt template"}));
  }
  if(cmd==="persona"){
    if(prior.length) return [];
    return [{token:"off", desc:"deactivate current persona"}].concat(
      (_slashPersonas||[]).map(p=>({token:p.name, desc:p.desc||"persona"})));
  }
  if(cmd==="selftest"){
    if(prior.length && ["all","tools","skills"].includes(prior[0])) return [];
    const modes=prior.length?[]:[
      {token:"all",    desc:"every advertised tool and every skill"},
      {token:"tools",  desc:"every advertised tool only"},
      {token:"skills", desc:"validate every skill"},
    ];
    return modes.concat(tools.map(t=>({token:t.name,desc:"tool — "+t.desc})),
      (_slashSkills||[]).map(s=>({token:s.name,desc:"skill — "+s.desc})))
      .filter(c=>!used.has(c.token));
  }
  if(cmd==="goal"){
    if(prior.length) return [];
    return [{token:"stop",   desc:"end the goal and clear it"},
            {token:"pause",  desc:"pause after the current turn"},
            {token:"resume", desc:"continue a paused goal"}];
  }
  if(cmd==="imp"||cmd==="impersonate"){
    if(!prior.length){
      const im=(_meData&&_meData.imp_models)||{local:[],cloud:[]};
      return [{token:"list", desc:"models you can impersonate"},
              {token:"off",  desc:"stop impersonating (same as /impstop)"}]
        .concat(im.local.map(n=>({token:n, desc:"local preset — swaps the GPU-1 slot if needed"})))
        .concat(im.cloud.map(n=>({token:n, desc:"cloud alias — add `confirm` (chat leaves the box)"})));
    }
    return [{token:"budget=",   desc:"cost ceiling per run, USD"},
            {token:"ctxguard=", desc:"context-window guard, tokens"},
            {token:"confirm",   desc:"required for cloud aliases"}]
      .filter(c=>!used.has(c.token.replace(/=$/,"")));
  }
  const t=tools.find(x=>x.name===cmd);
  if(t && t.params)
    return t.params.filter(p=>!used.has(p.name))
      .map(p=>({token:p.name+"=", desc:(p.required?"required — ":"")+(p.desc||"")}));
  return [];
}
function slashHide(){ const p=$("#slashPop"); if(p) p.hidden=true; _slashItems=[]; _slashSel=0; }
function _slashInsert(text){
  const el=$("#input");
  el.innerHTML=_ceRenderLines(text);
  _cePlaceCaret(text.length);
  el.focus();
  slashUpdate();                    // namespace drill-in keeps the popup open
}
async function slashUpdate(){
  const pop=$("#slashPop"); if(!pop) return;
  const text=composerText();
  if(!text.startsWith("/") || text.includes("\n")){ slashHide(); return; }
  const tools=await _slashData();
  if(composerText()!==text) return slashUpdate();   // typed on while fetching
  let items=[];
  const sp=text.indexOf(" ");
  if(sp<0){                     // first level: commands + namespaces
    const q=text.slice(1);
    items=SLASH_META.filter(m=>m.name.startsWith(q))
      .map(m=>({label:"/"+m.name, desc:m.desc, insert:"/"+m.name+" "}));
    const ns={};
    for(const t of tools){ const root=t.name.split(".",1)[0]; ns[root]=(ns[root]||0)+1; }
    for(const n of Object.keys(ns).sort())
      if(n.startsWith(q)) items.push({label:"/"+n, desc:ns[n]+" tools", insert:"/"+n+"."});
    const dot=q.indexOf(".");
    if(dot>=0)                  // namespace drill-in: tools under <ns>.
      items=tools.filter(t=>t.name.startsWith(q))
        .map(t=>({label:"/"+t.name, desc:t.desc, insert:"/"+t.name+" "}));
  } else {                      // second level: arguments of a known command
    const cmd=text.slice(1,sp);
    const parts=text.slice(sp+1).split(" ");
    const partial=parts[parts.length-1], prior=parts.slice(0,-1);
    const known=SLASH_META.some(m=>m.name===cmd) || tools.some(t=>t.name===cmd);
    if(known){
      const base="/"+cmd+(prior.length?" "+prior.join(" "):"");
      items=_slashArgCands(cmd, prior)
        .filter(c=>c.token.startsWith(partial))
        .map(c=>({label:base+" "+c.token, desc:c.desc,
                  insert:base+" "+c.token+(c.token.endsWith("=")?"":" ")}));
    }
  }
  _slashItems=items.slice(0,9);
  if(!_slashItems.length){ slashHide(); return; }
  _slashSel=Math.min(_slashSel,_slashItems.length-1);
  pop.innerHTML="";
  _slashItems.forEach((it,i)=>{
    const d=document.createElement("div");
    d.className="slash-item"+(i===_slashSel?" sel":"");
    const c=document.createElement("span"); c.className="sc"; c.textContent=it.label;
    const s=document.createElement("span"); s.className="sd"; s.textContent=it.desc;
    d.append(c,s);
    d.addEventListener("mousedown", e=>{ e.preventDefault(); _slashInsert(it.insert); });
    pop.appendChild(d);
  });
  const hint=document.createElement("div"); hint.className="slash-hint";
  hint.textContent="Tab completes · Enter sends · Esc closes";
  pop.appendChild(hint);
  pop.hidden=false;
}
$("#input").addEventListener("input", slashUpdate);
$("#input").addEventListener("blur", ()=>setTimeout(slashHide,150));
$("#input").addEventListener("keydown", e=>{
  const pop=$("#slashPop");
  if(!pop || pop.hidden || !_slashItems.length) return;
  if(e.key==="Tab"){ e.preventDefault(); _slashInsert(_slashItems[_slashSel].insert); }
  else if(e.key==="ArrowDown"||e.key==="ArrowUp"){
    e.preventDefault();
    _slashSel=(_slashSel+(e.key==="ArrowDown"?1:-1)+_slashItems.length)%_slashItems.length;
    [...pop.querySelectorAll(".slash-item")].forEach((d,i)=>d.classList.toggle("sel", i===_slashSel));
  }
  else if(e.key==="Escape"){ slashHide(); e.stopPropagation(); }
});

/* Impersonator badge: click = /impstop (send is the stop button mid-run, so
   only when idle). The badge itself is refreshed by loadMe() — on boot and
   after any /imp* run finishes (see the run_finish handler). */
const _impChip=$("#impChip");
if(_impChip) _impChip.addEventListener("click", ()=>{
  if(currentRun) return;
  const el=$("#input");
  el.innerHTML=_ceRenderLines("/impstop");
  $("#form").requestSubmit();
});

/* Goal chip (/goal): rendered by loadMe(); a light 30s poll keeps it fresh
   across devices and attaches this browser to a live goal run when idle —
   the same reconnect mechanism used after a refresh, so the finished turn
   lands in the local chat and syncs back up. Click = /goal stop. */
function renderGoalChip(goal){
  const gc=$("#goalChip"); if(!gc) return;
  if(!goal || !goal.objective){ gc.hidden=true; return; }
  gc.hidden=false;
  const st=goal.status||"active";
  gc.classList.toggle("paused", st!=="active");
  gc.title="goal ("+st+"): "+goal.objective+" — click to stop";
  gc.querySelector(".chip-name").textContent=
    (st==="active"?"🎯 ":"🎯 "+st+" ")+goal.turn+"/"+goal.max_turns;
}
async function pollGoal(){
  let me=null;
  try{ me=await (await fetch("/api/me")).json(); }catch(_){ return; }
  const goal=me.goal||null;
  renderGoalChip(goal);
  if(goal && goal.status==="active" && goal.current_run && !currentRun && !sending && !es){
    cur=startResponse();
    pending={user_message:"🎯 goal turn "+(goal.turn||""), answer:"",
             run_id:goal.current_run, status:"running", trajectory:"", events:[]};
    setStatus("goal running…", true);
    openStream(goal.current_run);
  }
}
setInterval(()=>{ pollGoal(); pollJobs(); }, 30000);

/* ---------- job completion notifications ------------------------------------
   Detached jobs (job.start) used to be silent: you had to ask. This poll drops
   a system line into the chat when a job reaches a terminal state. First poll
   after page load only PRIMES the seen-set (no spam for ancient jobs). */
const JOB_SEEN_KEY="jaynet.jobSeen";
async function pollJobs(){
  let jobs;
  try{ jobs=(await (await fetch("/api/jobs/finished")).json()).jobs||[]; }
  catch(_){ return; }
  const seen=lsGet(JOB_SEEN_KEY,{});
  const primed=seen._primed===true;
  let changed=false;
  for(const j of jobs){
    const key=j.job_id, sig=j.state;
    if(seen[key]===sig) continue;
    seen[key]=sig; changed=true;
    if(!primed) continue;                    // first pass: observe, don't tell
    const ok=j.state==="succeeded";
    const label=j.name||j.job_id;
    const exitTxt=j.exit_code!=null?" (exit "+j.exit_code+")":"";
    const tail=(j.log_tail||"").trim();
    const msgEl=addMsg((ok?"✔":"✖")+" job \""+label+"\" "+j.state+exitTxt+
                       (tail?"\n"+tail:""),"sys");
    if(msgEl){
      const btn=document.createElement("button");
      btn.type="button";
      btn.className="mini-btn";
      btn.style.marginLeft="8px";
      btn.textContent="Inspect & continue";
      btn.addEventListener("click", ()=>{
        if(currentRun) return;
        const prompt="Background job \""+label+"\" ("+j.job_id+") "+j.state+exitTxt+
          ". Check its logs and continue.";
        sendNow(prompt, [], {preserveComposer:true});
      });
      msgEl.appendChild(btn);
    }
    stick();
  }
  if(!primed){ seen._primed=true; changed=true; }
  if(changed) lsSet(JOB_SEEN_KEY, seen);
}
const _goalChip=$("#goalChip");
if(_goalChip) _goalChip.addEventListener("click", ()=>{
  if(currentRun) return;
  const el=$("#input");
  el.innerHTML=_ceRenderLines("/goal stop");
  $("#form").requestSubmit();
});

/* ---------- composer Markdown preview ----------
   Toggle the prompt box between edit (textarea) and a rendered-Markdown preview.
   The renderer escapes first (quotes too — alt/href land inside attributes), so
   it's safe to inject the result as HTML. */
// FE-2: remote images render as click-to-load placeholders — one delegated
// handler swaps in the real <img> only on a deliberate click.
document.addEventListener("click", e=>{
  const ph=e.target.closest && e.target.closest(".remote-img");
  if(!ph || !ph.dataset.src) return;
  const img=document.createElement("img");
  img.src=ph.dataset.src; img.alt=ph.textContent||"remote image"; img.loading="lazy";
  img.style.cssText="max-width:100%;height:auto;border-radius:6px;display:block;margin:.5em 0";
  ph.replaceWith(img);
});
function renderMarkdown(src){
  const esc=s=>s.replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;")
    .replace(/"/g,"&quot;").replace(/'/g,"&#39;");
  const blocks=[];
  src=String(src||"").replace(/```[ \t]*\w*\n?([\s\S]*?)```/g,(m,code)=>{
    blocks.push(esc(code.replace(/\n$/,""))); return "\u0001"+(blocks.length-1)+"\u0001"; });
  const lines=esc(src).split(/\n/), out=[]; let i=0;
  const inline=s=>{
    // Link-producing replacements stash their HTML and restore it at the end,
    // so the bare-URL pass can never nest inside an href / data-src / link
    // text it (or the md-link rule) already made.
    const stash=[];
    const keep=h=>{ stash.push(h); return "\u0002"+(stash.length-1)+"\u0002"; };
    return s
    // FE-2: a model-authored ![](https://…) used to become a LIVE remote
    // image the moment the answer rendered — an injection beacon the
    // server-side privacy gate cannot see. Render a click-to-load
    // placeholder instead; the user loads the image deliberately.
    .replace(/!\[([^\]]*)\]\((https?:\/\/[^\s)"]+)(?:\s+(?:"|&quot;)([^"&]*)(?:"|&quot;))?\)/g,
      (m,alt,url,title)=>keep('<span class="remote-img" data-src="'+url+'" title="click to load remote image"'
        +' style="cursor:pointer;font-size:12px;opacity:.8">🖼 '+(alt||"remote image")
        +' <span style="text-decoration:underline">load</span></span>'))
    .replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g,
      (m,txt,url)=>keep('<a href="'+url+'" target="_blank" rel="noopener">'+txt+'</a>'))
    // Bare URLs → clickable links (research answers carry plenty). The text
    // is already HTML-escaped here, so &amp; in a URL is correct as-is in
    // href; an entity boundary (&quot; &#39; &lt; &gt;) ends the URL, and
    // trailing sentence punctuation is not part of it. Backticks and * are
    // excluded too: models wrap URLs in `code`/emphasis spans, and eating
    // the closing marker into the URL lets the span regex pair the leftover
    // opener with the marker now inside the href — broken nesting that
    // compounds .md code's 0.92em shrink (live: house-search answer).
    .replace(/https?:\/\/(?:[^\s<>)"'&`]|&(?!quot;|#39;|lt;|gt;))*[^\s<>)"'&`.,;:!?*]/g,
      u=>'<a href="'+u+'" target="_blank" rel="noopener">'+u+'</a>')
    .replace(/\*\*([^*]+)\*\*/g,"<strong>$1</strong>")
    .replace(/(^|[^*])\*([^*\n]+)\*/g,"$1<em>$2</em>")
    .replace(/`([^`]+)`/g,"<code>$1</code>")
    .replace(/\u0002(\d+)\u0002/g,(m,n)=>stash[+n]);
  };
  const isBlock=l=>/^(#{1,6}\s|\s*[-*+]\s|\s*\d+\.\s|&gt;\s?|\s*\u0001\d+\u0001\s*$)/.test(l);
  while(i<lines.length){
    const ln=lines[i], m=ln.match(/^(#{1,6})\s+(.*)$/);
    if(m){ out.push("<h"+m[1].length+">"+inline(m[2])+"</h"+m[1].length+">"); i++; continue; }
    if(/^\s*([-*_])(\s*\1){2,}\s*$/.test(ln)){ out.push("<hr>"); i++; continue; }
    if(/^\s*\u0001\d+\u0001\s*$/.test(ln)){ out.push(ln.trim()); i++; continue; }
    if(/^&gt;\s?/.test(ln)){ const b=[]; while(i<lines.length&&/^&gt;\s?/.test(lines[i])){ b.push(inline(lines[i].replace(/^&gt;\s?/,""))); i++; } out.push("<blockquote>"+b.join("<br>")+"</blockquote>"); continue; }
    if(/^\s*[-*+]\s+/.test(ln)){ const b=[]; while(i<lines.length&&/^\s*[-*+]\s+/.test(lines[i])){
        const item=lines[i].replace(/^\s*[-*+]\s+/,""); const tm=/^\[([ xX])\]\s+([\s\S]*)$/.exec(item);
        if(tm){ b.push('<li style="list-style:none;margin-left:-1.1em"><input type="checkbox" disabled'
          +(tm[1].toLowerCase()==="x"?" checked":"")+' style="margin-right:6px;vertical-align:middle"> '+inline(tm[2])+"</li>"); }
        else { b.push("<li>"+inline(item)+"</li>"); }
        i++; } out.push("<ul>"+b.join("")+"</ul>"); continue; }
    if(/^\s*\d+\.\s+/.test(ln)){ const b=[]; while(i<lines.length&&/^\s*\d+\.\s+/.test(lines[i])){ b.push("<li>"+inline(lines[i].replace(/^\s*\d+\.\s+/,""))+"</li>"); i++; } out.push("<ol>"+b.join("")+"</ol>"); continue; }
    if(/\|/.test(ln) && i+1<lines.length && /^\s*\|?[ :|-]*-[ :|-]*\|?\s*$/.test(lines[i+1])){
      const cells=r=>r.trim().replace(/^\||\|$/g,"").split("|").map(c=>c.trim());
      let t="<table><thead><tr>"+cells(ln).map(c=>"<th>"+inline(c)+"</th>").join("")+"</tr></thead><tbody>";
      i+=2;
      while(i<lines.length && /\|/.test(lines[i]) && lines[i].trim()!==""){
        t+="<tr>"+cells(lines[i]).map(c=>"<td>"+inline(c)+"</td>").join("")+"</tr>"; i++; }
      out.push(t+"</tbody></table>"); continue;
    }
    if(ln.trim()===""){ i++; continue; }
    const para=[]; while(i<lines.length && lines[i].trim()!=="" && !isBlock(lines[i])){ para.push(inline(lines[i])); i++; }
    out.push("<p>"+para.join("<br>")+"</p>");
  }
  return out.join("\n").replace(/\u0001(\d+)\u0001/g,(m,n)=>"<pre><code>"+blocks[+n]+"</code></pre>");
}

/* ============ rich answer rendering: prose + code blocks, each saveable ============
   Split the final answer on ``` fences: prose runs render as Markdown (.md), code
   runs render in a labelled box. Every block gets copy / download / save-to-folder,
   where "folder" is the current workspace (project or this chat's scratch). */
const _EXT = {python:"py",py:"py",javascript:"js",js:"js",jsx:"jsx",typescript:"ts",ts:"ts",
  tsx:"tsx",bash:"sh",sh:"sh",shell:"sh",zsh:"sh",json:"json",yaml:"yml",yml:"yml",toml:"toml",
  html:"html",xml:"xml",css:"css",scss:"scss",sql:"sql",rust:"rs",go:"go",c:"c",h:"h",cpp:"cpp",
  cc:"cpp",java:"java",kotlin:"kt",swift:"swift",ruby:"rb",rb:"rb",php:"php",r:"r",lua:"lua",
  dockerfile:"Dockerfile",make:"mk",makefile:"mk",diff:"diff",patch:"patch",ini:"ini",
  markdown:"md",md:"md",text:"txt","":"txt"};

function _splitFences(text){
  const lines=String(text).split("\n"), segs=[]; let buf=[], i=0;
  const flush=()=>{ if(buf.length){ segs.push({type:"prose", body:buf.join("\n")}); buf=[]; } };
  const FENCE=/^(\s*)(`{3,}|~{3,})[ \t]*([\w+.#-]*)[ \t]*$/;
  while(i<lines.length){
    const o=FENCE.exec(lines[i]);
    if(o){
      const ch=o[2][0], cnt=o[2].length, lang=(o[3]||"").toLowerCase();
      flush();
      // Depth-aware close: a same-char fence of >= cnt WITH a language opens a
      // nested level (e.g. a ```python inside a ```markdown example); a BARE one
      // closes. The block ends when depth returns to 0. So a 3-backtick markdown
      // example keeps its nested 3-backtick code fence instead of closing early.
      const body=[]; let j=i+1, depth=1, closed=false;
      while(j<lines.length){
        const f=FENCE.exec(lines[j]);
        if(f && f[2][0]===ch && f[2].length>=cnt){
          if(f[3]) depth++;                          // ```lang → nested open
          else { depth--; if(depth===0){ closed=true; break; } }   // ``` → close
        }
        body.push(lines[j]); j++;
      }
      segs.push({type:"code", lang, body:body.join("\n")});
      i = closed ? j+1 : j;
    } else { buf.push(lines[i]); i++; }
  }
  flush();
  return segs;
}
function _filenameFor(lang, n){
  const ext=_EXT[(lang||"").toLowerCase()]||"txt";
  return "snippet"+(n>1?("-"+n):"")+"."+ext;
}
function renderAnswer(text){
  const wrap=document.createElement("div"); wrap.className="ans";
  let codeN=0;
  for(const s of _splitFences(text)){
    if(s.type==="code"){ codeN++; wrap.appendChild(_codeBox(s.body, s.lang, codeN)); }
    else if(s.body.trim()){ wrap.appendChild(_proseBox(s.body)); }
  }
  if(!wrap.children.length) wrap.textContent=text;      // e.g. whitespace-only
  return wrap;
}
function _btn(label, title, fn){
  const b=document.createElement("button"); b.type="button"; b.className="ab-btn";
  b.textContent=label; b.title=title; b.onclick=e=>{ e.stopPropagation(); fn(b); }; return b;
}
function _crudTools(src, name){
  return [
    _btn("copy","Copy to clipboard", ()=>_copyText(src)),
    _btn("download","Download (without saving)", ()=>_downloadText(src, name)),
    _btn("save","Save into the current workspace folder", ()=>_saveToFolder(src, name)),
  ];
}
function _rawPre(text){
  const pre=document.createElement("pre"); pre.className="ab-raw"; pre.hidden=true;
  const c=document.createElement("code"); c.textContent=text; pre.appendChild(c); return pre;
}
// view-source toggle: swap the rendered view for the raw source and back.
function _sourceToggle(rendered, raw){
  return _btn("source","Toggle rendered / raw source", (b)=>{
    const showRaw=raw.hidden;              // currently hidden → reveal it
    raw.hidden=!showRaw; rendered.hidden=showRaw;
    b.textContent=showRaw?"rendered":"source"; b.classList.toggle("on", showRaw);
  });
}
// language → a CodeMirror mode that's bundled locally (else null → no highlight).
/* Self-contained syntax highlighter — no external dependency, guaranteed to run.
   Tokenises comments, strings, numbers and keywords; unknown languages show
   plain (still monospaced). Good enough for a chat UI. */
const _KW = {
  python:"def class return if elif else for while in is not and or import from as with try except finally raise pass break continue lambda yield global nonlocal assert del async await match case with True False None self print",
  js:"function return if else for while do switch case break continue var let const class extends new this super typeof instanceof in of import export default from async await try catch finally throw delete void yield static get set null undefined true false",
  clike:"int long short char float double void bool auto const static struct class public private protected return if else for while do switch case break continue new delete typedef enum union namespace using template typename virtual override final sizeof true false null nullptr this",
  go:"func package import return if else for range switch case break continue var const type struct interface map chan go defer select fallthrough true false nil",
  rust:"fn let mut const struct enum impl trait pub use mod match if else for while loop return break continue as ref move dyn where async await self Self true false Some None Ok Err",
  sql:"select from where insert update delete into values set create table drop alter add primary key foreign references join left right inner outer full on group by order having limit offset distinct union as and or not null is like in between true false",
  bash:"if then elif else fi for while until do done case esac function return in export local readonly declare unset echo printf cd exit source",
  yaml:"true false null yes no on off",
};
const _LANGCFG = {
  python:{kw:"python",line:"#",str:['"""',"'''",'"',"'"]},
  bash:{kw:"bash",line:"#",str:['"',"'"]}, sh:{alias:"bash"}, shell:{alias:"bash"}, zsh:{alias:"bash"},
  js:{kw:"js",line:"//",block:["/*","*/"],str:["`",'"',"'"]},
  javascript:{alias:"js"}, ts:{alias:"js"}, typescript:{alias:"js"}, jsx:{alias:"js"}, tsx:{alias:"js"}, mjs:{alias:"js"},
  json:{kw:"json",str:['"']},
  c:{kw:"clike",line:"//",block:["/*","*/"],str:['"',"'"]}, cpp:{alias:"c"}, "c++":{alias:"c"}, cc:{alias:"c"},
  h:{alias:"c"}, hpp:{alias:"c"}, java:{alias:"c"}, cs:{alias:"c"}, kotlin:{alias:"c"}, kt:{alias:"c"}, scala:{alias:"c"},
  go:{kw:"go",line:"//",block:["/*","*/"],str:["`",'"']},
  rust:{kw:"rust",line:"//",block:["/*","*/"],str:['"']}, rs:{alias:"rust"},
  sql:{kw:"sql",line:"--",block:["/*","*/"],str:["'",'"'],ci:true},
  css:{kw:"css",block:["/*","*/"],str:['"',"'"]}, scss:{alias:"css"}, less:{alias:"css"},
  html:{html:true}, htm:{alias:"html"}, xml:{alias:"html"}, svg:{alias:"html"}, xhtml:{alias:"html"}, vue:{alias:"html"},
  markdown:{md:true}, md:{alias:"markdown"}, mdx:{alias:"markdown"},
  latex:{latex:true}, tex:{alias:"latex"}, sty:{alias:"latex"},
  yaml:{kw:"yaml",line:"#",str:['"',"'"]}, yml:{alias:"yaml"}, toml:{alias:"yaml"}, ini:{alias:"yaml"},
};
function _langCfg(lang){
  let c=_LANGCFG[(lang||"").toLowerCase()], g=0;
  while(c && c.alias && g++<4) c=_LANGCFG[c.alias];
  return c||null;
}
function _hlEsc(s){ return s.replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;"); }
const _TOKSTYLE={kw:"color:#c792ea",str:"color:#c3e88d",com:"color:#7b8aa0;font-style:italic",num:"color:#f78c6c"};
function _highlight(code, lang){
  const cfg=_langCfg(lang); if(!cfg) return null;      // unknown language → plain
  if(cfg.html) return _highlightHtml(code);            // tags/attrs need their own pass
  if(cfg.md) return _highlightMd(code);                // markdown source
  if(cfg.latex) return _highlightLatex(code);          // LaTeX source
  const kw=new Set((_KW[cfg.kw]||"").split(/\s+/).filter(Boolean).map(w=>cfg.ci?w.toLowerCase():w));
  let out="", i=0; const n=code.length;
  // inline styles (not CSS classes) so highlighting survives a stale app.css.
  const span=(cls,t)=>{ out+= cls?('<span style="'+_TOKSTYLE[cls]+'">'+_hlEsc(t)+'</span>'):_hlEsc(t); };
  while(i<n){
    const c=code[i];
    if(cfg.line && code.startsWith(cfg.line,i)){ let j=code.indexOf("\n",i); if(j<0)j=n; span("com",code.slice(i,j)); i=j; continue; }
    if(cfg.block && code.startsWith(cfg.block[0],i)){ let j=code.indexOf(cfg.block[1],i+cfg.block[0].length); j=j<0?n:j+cfg.block[1].length; span("com",code.slice(i,j)); i=j; continue; }
    let sm=false;
    for(const q of (cfg.str||[])){
      if(code.startsWith(q,i)){ let j=i+q.length;
        while(j<n){ if(code[j]==="\\"){ j+=2; continue; } if(code.startsWith(q,j)){ j+=q.length; break; } j++; }
        span("str", code.slice(i, Math.min(j,n))); i=Math.min(j,n); sm=true; break; }
    }
    if(sm) continue;
    if(/[0-9]/.test(c) && !/[\w.]/.test(code[i-1]||"")){
      const m=/^(0x[0-9a-fA-F]+|\d[\d_]*\.?\d*(?:[eE][+-]?\d+)?)/.exec(code.slice(i));
      if(m){ span("num", m[0]); i+=m[0].length; continue; } }
    if(/[A-Za-z_$]/.test(c)){ const w=/^[\w$]+/.exec(code.slice(i))[0];
      span(kw.has(cfg.ci?w.toLowerCase():w)?"kw":null, w); i+=w.length; continue; }
    span(null, c); i++;
  }
  return out;
}
function _highlightHtml(code){
  const S=_TOKSTYLE, TAG="color:#82aaff", ATTR="color:#c792ea";
  let out="", i=0; const n=code.length;
  const push=(st,t)=>{ out+= st?('<span style="'+st+'">'+_hlEsc(t)+'</span>'):_hlEsc(t); };
  while(i<n){
    if(code.startsWith("<!--",i)){ let j=code.indexOf("-->",i); j=j<0?n:j+3; push(S.com, code.slice(i,j)); i=j; continue; }
    if(code[i]==="<" && /[a-zA-Z!/?]/.test(code[i+1]||"")){
      push(null,"<"); i++;
      while(code[i]==="/"||code[i]==="!"||code[i]==="?"){ push(null,code[i]); i++; }
      const nm=/^[\w:.-]+/.exec(code.slice(i)); if(nm){ push(TAG, nm[0]); i+=nm[0].length; }
      while(i<n && code[i]!==">"){
        const c=code[i];
        if(c==='"'||c==="'"){ let k=i+1; while(k<n&&code[k]!==c)k++; k=Math.min(k+1,n); push(S.str, code.slice(i,k)); i=k; continue; }
        const at=/^[\w:.-]+/.exec(code.slice(i)); if(at){ push(ATTR, at[0]); i+=at[0].length; continue; }
        push(null, c); i++;
      }
      if(code[i]===">"){ push(null,">"); i++; }
      continue;
    }
    push(null, code[i]); i++;
  }
  return out;
}
function _highlightInto(codeEl, body, lang){
  const html=_highlight(body, lang);
  if(html!=null){ codeEl.innerHTML=html; codeEl.classList.add("hl"); }
  else codeEl.textContent=body;                       // plain, still monospaced
}
// Markdown SOURCE highlighting (headings, emphasis, code, links, structure).
function _mdInline(text){
  const S=_TOKSTYLE; let out="", i=0; const n=text.length; const raw=_hlEsc;
  while(i<n){
    if(text[i]==="`"){ const j=text.indexOf("`",i+1);
      if(j>=0){ out+='<span style="'+S.str+'">'+raw(text.slice(i,j+1))+'</span>'; i=j+1; continue; } }
    if(text.startsWith("**",i)||text.startsWith("__",i)){ const d=text.slice(i,i+2); const j=text.indexOf(d,i+2);
      if(j>=0){ out+='<span style="color:#ffcb6b">'+raw(text.slice(i,j+2))+'</span>'; i=j+2; continue; } }
    if(text[i]==="["){ const m=/^\[[^\]]+\]\([^)\s]+\)/.exec(text.slice(i));
      if(m){ out+='<span style="color:#c792ea">'+raw(m[0])+'</span>'; i+=m[0].length; continue; } }
    out+=raw(text[i]); i++;
  }
  return out;
}
function _highlightMd(code){
  const S=_TOKSTYLE;
  return String(code).split("\n").map(line=>{
    if(/^\s*(```|~~~)/.test(line)) return '<span style="'+S.com+'">'+_hlEsc(line)+'</span>';
    const h=/^(\s*#{1,6}\s+)(.*)$/.exec(line);
    if(h) return '<span style="color:#82aaff">'+_hlEsc(h[1])+'</span>'+_mdInline(h[2]);
    if(/^\s*>/.test(line)) return '<span style="'+S.com+'">'+_hlEsc(line)+'</span>';
    const li=/^(\s*(?:[-*+]|\d+\.)\s+)([\s\S]*)$/.exec(line);
    if(li) return '<span style="color:#f78c6c">'+_hlEsc(li[1])+'</span>'+_mdInline(li[2]);
    if(/^\s*([-*_])(\s*\1){2,}\s*$/.test(line)) return '<span style="'+S.com+'">'+_hlEsc(line)+'</span>';
    return _mdInline(line);
  }).join("\n");
}
// LaTeX SOURCE highlighting (commands, math delimiters, comments, braces).
function _highlightLatex(code){
  const S=_TOKSTYLE; let out="", i=0; const n=code.length;
  const push=(st,t)=>{ out+= st?('<span style="'+st+'">'+_hlEsc(t)+'</span>'):_hlEsc(t); };
  while(i<n){
    const c=code[i];
    if(c==="%"){ let j=code.indexOf("\n",i); if(j<0)j=n; push(S.com, code.slice(i,j)); i=j; continue; }
    if(c==="\\"){ const m=/^\\([a-zA-Z]+\*?|[^a-zA-Z\s]|\s)/.exec(code.slice(i));
      if(m){ push("color:#82aaff", m[0]); i+=m[0].length; continue; } }
    if(c==="$"){ push("color:#c792ea", "$"); i++; continue; }
    if(c==="{"||c==="}"||c==="["||c==="]"){ push("color:#f78c6c", c); i++; continue; }
    push(null, c); i++;
  }
  return out;
}
const _MD_LANGS=new Set(["markdown","md","mdx"]);
const _TEX_LANGS=new Set(["latex","tex"]);
const _PREVIEW_LANGS=new Set(["html","htm","svg","mermaid"]);

/* ---------- Live Artifact Preview Pane (sandboxed iframe + offline Mermaid SVG) ---------- */
let _artState={code:"", lang:"html", name:"artifact.html"};
function _mermaidToSvg(src){
  const escXml=s=>String(s).replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;").replace(/"/g,"&quot;");
  const lines=String(src||"").split("\n").map(l=>l.trim()).filter(l=>l && !l.startsWith("%%"));
  const head=(lines[0]||"").toLowerCase();
  // Flowchart / graph renderer (TD/LR/TB/RL)
  if(head.startsWith("graph") || head.startsWith("flowchart")){
    const horiz=/\b(lr|rl)\b/.test(head);
    const nodes=new Map(), edges=[];
    const parseNode=raw=>{
      const m=/^([A-Za-z0-9_.-]+)(?:\s*(?:\[\[([^\]]+)\]\]|\[([^\]]+)\]|\(([^)]+)\)|\{([^}]+)\}))?/.exec(raw.trim());
      if(!m) return null;
      const id=m[1], label=(m[2]||m[3]||m[4]||m[5]||id).replace(/^["']|["']$/g,"");
      if(!nodes.has(id)) nodes.set(id, {id, label});
      else if(m[2]||m[3]||m[4]||m[5]) nodes.get(id).label=label;
      return id;
    };
    for(const l of lines.slice(1)){
      const em=/(.+?)\s*(?:-->|==>|-.->|---)\s*(?:\|([^|]+)\|\s*)?(.+)/.exec(l);
      if(em){
        const a=parseNode(em[1]), b=parseNode(em[3]);
        if(a && b) edges.push({from:a, to:b, label:(em[2]||"").trim()});
      }
    }
    if(nodes.size){
      const ids=Array.from(nodes.keys());
      const bw=160, bh=44, gap=46;
      const pos=new Map();
      ids.forEach((id,i)=>pos.set(id, horiz ? {x:24+i*(bw+gap), y:48} : {x:40, y:24+i*(bh+gap)}));
      const W=horiz ? Math.max(360, 48+ids.length*(bw+gap)) : 280;
      const H=horiz ? 150 : Math.max(200, 48+ids.length*(bh+gap));
      const parts=[`<svg xmlns="http://www.w3.org/2000/svg" width="${W}" height="${H}" viewBox="0 0 ${W} ${H}" style="font-family:system-ui,sans-serif;background:#ffffff">`];
      parts.push('<defs><marker id="arr" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse"><path d="M 0 0 L 10 5 L 0 10 z" fill="#475569"/></marker></defs>');
      for(const e of edges){
        const p1=pos.get(e.from), p2=pos.get(e.to); if(!p1||!p2) continue;
        const x1=horiz?(p1.x+bw):(p1.x+bw/2), y1=horiz?(p1.y+bh/2):(p1.y+bh);
        const x2=horiz?p2.x:(p2.x+bw/2), y2=horiz?(p2.y+bh/2):p2.y;
        parts.push(`<line x1="${x1}" y1="${y1}" x2="${x2}" y2="${y2}" stroke="#475569" stroke-width="1.8" marker-end="url(#arr)"/>`);
        if(e.label) parts.push(`<text x="${(x1+x2)/2}" y="${(y1+y2)/2-5}" text-anchor="middle" font-size="11" fill="#334155">${escXml(e.label)}</text>`);
      }
      for(const [id, n] of nodes.entries()){
        const p=pos.get(id);
        parts.push(`<rect x="${p.x}" y="${p.y}" width="${bw}" height="${bh}" rx="8" fill="#f8fafc" stroke="#c28d0e" stroke-width="1.6"/>`);
        parts.push(`<text x="${p.x+bw/2}" y="${p.y+bh/2+4}" text-anchor="middle" font-size="12.5" font-weight="600" fill="#0f172a">${escXml(n.label.slice(0,22))}</text>`);
      }
      parts.push("</svg>");
      return parts.join("");
    }
  }
  return `<pre style="font:13px/1.5 monospace;padding:16px;color:#0f172a;white-space:pre-wrap">${escXml(src)}</pre>`;
}
function openArtifactPreview(body, lang, name){
  const pane=$("#artifactPane"), frame=$("#artFrame"), src=$("#artSrc");
  if(!pane || !frame) return;
  _artState={code:body, lang:lang||"html", name:name||("artifact."+(lang==="svg"?"svg":"html"))};
  $("#artTitle").textContent="Preview";
  $("#artLang").textContent=_artState.lang;
  src.textContent=body; src.hidden=true; frame.hidden=false;
  $("#artToggleSrc").textContent="source";
  let doc="";
  if(_artState.lang==="svg"){
    doc='<!doctype html><html><body style="margin:0;display:flex;align-items:center;justify-content:center;min-height:100vh;background:#fff">'+body+"</body></html>";
  } else if(_artState.lang==="mermaid"){
    doc='<!doctype html><html><body style="margin:0;padding:16px;background:#fff;overflow:auto">'+_mermaidToSvg(body)+"</body></html>";
  } else {
    doc=body;
  }
  frame.srcdoc=doc;
  pane.hidden=false;
}
$("#artClose")?.addEventListener("click", ()=>{ if($("#artifactPane")) $("#artifactPane").hidden=true; });
$("#artToggleSrc")?.addEventListener("click", ()=>{
  const src=$("#artSrc"), frame=$("#artFrame"); if(!src||!frame) return;
  const showSrc=src.hidden; src.hidden=!showSrc; frame.hidden=showSrc;
  $("#artToggleSrc").textContent=showSrc?"preview":"source";
});
$("#artDownload")?.addEventListener("click", ()=>_downloadText(_artState.code, _artState.name));

function _codeBox(body, lang, n){
  const box=document.createElement("div"); box.className="ablock code";
  let rendered;
  if(_MD_LANGS.has(lang)){                 // render markdown as formatted output
    rendered=document.createElement("div"); rendered.className="ab-body md ab-rendered";
    try{ rendered.innerHTML=renderMarkdown(body); }catch(e){ rendered.textContent=body; }
  } else if(_TEX_LANGS.has(lang)){         // typeset the math (falls back to source)
    rendered=_renderLatex(body);
  } else {                                 // code: highlighted source
    rendered=document.createElement("pre"); rendered.className="ab-hl";
    const codeEl=document.createElement("code"); rendered.appendChild(codeEl);
    _highlightInto(codeEl, body, lang);
  }
  const raw=_rawPre(body);
  const head=document.createElement("div"); head.className="ab-head";
  const lbl=document.createElement("span"); lbl.className="ab-lang"; lbl.textContent=lang||"code";
  const tools=document.createElement("div"); tools.className="ab-tools";
  const fname=_filenameFor(lang, n);
  if(_PREVIEW_LANGS.has((lang||"").toLowerCase())){
    tools.append(_btn("▶ preview","Open live sandboxed preview pane", ()=>openArtifactPreview(body, (lang||"").toLowerCase(), fname)));
  }
  tools.append(_sourceToggle(rendered, raw), ..._crudTools(body, fname));
  head.append(lbl, tools);
  box.append(head, rendered, raw);
  return box;
}
// Render a LaTeX block: typeset each math segment via KaTeX (if present),
// leaving comments/text as-is. No KaTeX → highlighted source (graceful).
function _renderLatex(body){
  const k=window.katex;
  if(!k || typeof k.renderToString!=="function"){
    const pre=document.createElement("pre"); pre.className="ab-hl";
    const c=document.createElement("code"); c.innerHTML=_highlightLatex(body); c.classList.add("hl");
    pre.appendChild(c); return pre;
  }
  const div=document.createElement("div"); div.className="ab-body ab-math ab-rendered";
  // Split on blank lines; a chunk WITH delimiters ($, \[, \(, \begin) goes through
  // the segment renderer, a BARE chunk (a formula with no delimiters — common when
  // the model writes the formula straight into a ```latex block) is rendered whole
  // as display math. This is why 'e^{i\pi}+1=0' now renders instead of showing raw.
  const render=(expr)=>{ try{ return k.renderToString(expr.trim(), {displayMode:true, throwOnError:false}); }
                         catch(e){ return _texToHtml(expr, k); } };
  const out=[];
  for(const chunk of String(body).split(/\n\s*\n/)){
    const c=chunk.trim(); if(!c) continue;
    out.push(/\$|\\\[|\\\(|\\begin\{/.test(c) ? _texToHtml(c, k) : render(c));
  }
  div.innerHTML=out.join("") || _texToHtml(body, k);
  return div;
}
function _texToHtml(src, k){
  let out="", i=0; const n=src.length;
  const render=(expr, disp)=>{ try{ return k.renderToString(expr.trim(), {displayMode:disp, throwOnError:false}); }
                               catch(e){ return _hlEsc(expr); } };
  while(i<n){
    if(src[i]==="%"){ let j=src.indexOf("\n",i); if(j<0)j=n;
      out+='<span style="color:#7b8aa0;font-style:italic">'+_hlEsc(src.slice(i,j))+'</span>'; i=j; continue; }
    if(src.startsWith("\\[",i)){ const j=src.indexOf("\\]",i+2); if(j>=0){ out+=render(src.slice(i+2,j),true); i=j+2; continue; } }
    if(src.startsWith("$$",i)){ const j=src.indexOf("$$",i+2); if(j>=0){ out+=render(src.slice(i+2,j),true); i=j+2; continue; } }
    if(src.startsWith("\\(",i)){ const j=src.indexOf("\\)",i+2); if(j>=0){ out+=render(src.slice(i+2,j),false); i=j+2; continue; } }
    const be=/^\\begin\{(\w+\*?)\}/.exec(src.slice(i));
    if(be){ const end="\\end{"+be[1]+"}"; const j=src.indexOf(end,i);
      if(j>=0){ out+=render(src.slice(i,j+end.length),true); i=j+end.length; continue; } }
    if(src[i]==="$"){ const j=src.indexOf("$",i+1); if(j>=0){ out+=render(src.slice(i+1,j),false); i=j+1; continue; } }
    if(src[i]==="\n"){ out+="<br>"; i++; continue; }
    out+=_hlEsc(src[i]); i++;
  }
  return out;
}
function _proseBox(md){
  const box=document.createElement("div"); box.className="ablock prose";
  const rendered=document.createElement("div"); rendered.className="ab-body md";
  try{ rendered.innerHTML=renderMarkdown(md); }
  catch(e){ rendered.className="ab-body"; const p=document.createElement("pre");
    p.style.whiteSpace="pre-wrap"; p.textContent=md; rendered.appendChild(p); }
  const raw=_rawPre(md);
  const head=document.createElement("div"); head.className="ab-head";
  const tools=document.createElement("div"); tools.className="ab-tools";
  tools.append(_sourceToggle(rendered, raw), ..._crudTools(md, "answer.md"));
  head.appendChild(tools);
  box.append(head, rendered, raw);
  return box;
}
async function _copyText(s){
  try{ await navigator.clipboard.writeText(s); toast("copied"); }
  catch(_){ const ta=document.createElement("textarea"); ta.value=s; ta.style.position="fixed";
    ta.style.opacity="0"; document.body.appendChild(ta); ta.select();
    try{ document.execCommand("copy"); toast("copied"); }catch(e){ toast("copy failed"); }
    ta.remove(); }
}
function _downloadText(s, name){
  const blob=new Blob([s],{type:"text/plain;charset=utf-8"}), url=URL.createObjectURL(blob);
  const a=document.createElement("a"); a.href=url; a.download=name;
  document.body.appendChild(a); a.click(); a.remove();
  setTimeout(()=>URL.revokeObjectURL(url), 1000);
}
async function _saveToFolder(s, defaultName){
  const name=await dlgPrompt("Save into the current workspace as:", {value: defaultName}); if(!name) return;
  try{
    const r=await fetch(FileUI.fsBase()+"/file?path="+encodeURIComponent(name),
      {method:"PUT", headers:{"content-type":"text/plain"}, body:s});
    if(!r.ok){ const d=await r.json().catch(()=>({})); await dlgAlert("Save failed: "+(d.detail||("HTTP "+r.status))); return; }
    toast("saved "+name); FileUI.refresh(); if(activeProject) refreshProjects();
  }catch(e){ await dlgAlert("Save failed: "+e.message); }
}
let _toastTimer=null;
function toast(msg){
  let t=document.getElementById("toast");
  if(!t){ t=document.createElement("div"); t.id="toast"; t.className="toast"; document.body.appendChild(t); }
  t.textContent=msg; t.classList.add("show");
  clearTimeout(_toastTimer); _toastTimer=setTimeout(()=>t.classList.remove("show"), 1600);
}

async function init(){
  updateSaveBtn();
  // File explorer module (files.js): inject the chat-owned state it needs.
  FileUI.init({ getProject:()=>activeProject, ensureCid,
                onChanged:()=>{ if(activeProject) refreshProjects(); } });
  await loadMe();                          // account budget prefill + placeholders
  loadModels();                            // loaded-models footer (orchestrator + specialist)
  const s=applySettings();                 // localStorage settings override prefill for fields the user set
  await refreshProjects(s ? s.projectId : undefined);   // restore the selected project
  refreshLibrary();
  // Restore the active chat so a refresh does NOT start a new one. The server's
  // per-user snapshot wins (it's shared across devices); localStorage is the
  // offline fallback, and a localStorage-only chat is pushed up once so
  // pre-sync sessions migrate seamlessly. Only blank if there's nothing anywhere.
  let srv=null;
  try{ srv=await (await fetch("/api/current-chat")).json(); }catch(_){}
  const srvChat=(srv && srv.chat && srv.chat.turns && srv.chat.turns.length) ? srv.chat : null;
  const loc=lsGet(CHAT_KEY,null);
  const locOk=loc && loc.turns && loc.turns.length;
  const saved=srvChat || (locOk ? loc : null);
  if(saved){
    const slimRestore=()=>{
      chat={ id:saved.id||null, cid:saved.cid||null, title:saved.title||null, saved:!!saved.saved,
        turns:saved.turns.map(normTurn) };
      renderChatTurns(); updateSaveBtn(); setStatus("restored", false);
    };
    // A saved chat's full event timeline lives on the server (no longer in
    // localStorage), so pull the server copy to restore commentary + tool rows.
    // Unsaved chats restore the slim transcript (text only) — save to keep the timeline.
    if(saved.saved && saved.id){
      try{ await loadChat(saved.id); }
      catch(_){ slimRestore(); }              // server unreachable / chat gone
    } else {
      slimRestore();
    }
    if(!srvChat && locOk) syncChatServer();   // migrate the local-only chat up
  }
  await refreshChats();

  // Reconnect to a still-running prompt after page refresh — the server
  // snapshot's active_run makes this work across devices, not just browsers.
  const activeRun = (srv && srv.active_run) || LS.getItem("jaynet.activeRun");
  if(activeRun && !es && !sending && !currentRun){
    // Recover the original in-flight prompt synced at run start. Older snapshots
    // fall back to the run_start replay, then to a generic reconnected label.
    let resumed=null;
    const idx=chat.turns.findIndex(t=>t.run_id===activeRun
                                   && (!t.status || t.status==="running"));
    if(idx>=0){ resumed=chat.turns.splice(idx,1)[0]; renderChatTurns(); }
    if(resumed){
      resumed.events=[];
      addMsg(resumed.user_message, "user", resumed.atts);
    }
    cur = startResponse();
    pending = resumed || {user_message:"(reconnected)", answer:"", run_id:activeRun,
                          status:"running", trajectory:"", events:[]};
    setStatus("reconnecting…", true);
    openStream(activeRun);
  }

  // The cost ceiling only matters when a run may leave the house — show it
  // alongside the share toggle and hide it for purely local runs.
  const syncCostRow=()=>{ const r=$("#bCostRow"); if(r) r.hidden=!$("#share")?.checked; };
  syncCostRow();
  $("#share")?.addEventListener("change", syncCostRow);

  ["share","auto","think","sTemp","sTopP","sTopK","sRepeat","sSeed",
   "bMaxIter","bWall","bCost","bTok","bSubIter",
   "cCompact","cMaxChars","cKeepLast","cParallel","aPlanMode","aThresh"].forEach(id=>{
    const el=$("#"+id);
    if(el) el.addEventListener("change", ()=>{ _dirty.add(id); saveSettings();
      if(id==="think" || id==="aThresh") prewarmChat(); });
  });
  await loadChatMode();
  restoreDraft();
  if(!chat.turns.length && !activeRun) prewarmChat();
}
init();

/* ---- Hero background: particle network (adapted from jaynet.ch) ----
   Scoped (no globals), sized to its container, mouse mapped to canvas space,
   paused when the tab is hidden, and skipped under reduced-motion. Each node
   carries a depth z: near nodes drift faster (parallax), draw bigger and
   brighter; far nodes smaller and dimmer. The chat overlays it;
   body.chat-active dims it to the back (see app.css). */
(function(){
  const hero = document.getElementById("hero");
  if(!hero) return;
  const canvas = hero.querySelector("canvas");
  const ctx = canvas.getContext("2d");
  const TAU = 2*Math.PI;
  const SPEED = 0.6;                 // 40% slower than the original drift
  const reduce = matchMedia("(prefers-reduced-motion: reduce)").matches;
  // "animated background" (account → Appearance) — on by default.
  const bgOn = () => { try{
    const v = localStorage.getItem("jaynet.bgAnim");
    if(v != null) return v !== "0";
    const old = localStorage.getItem("jaynet.bgOff");  // brief earlier naming: 0 meant animated
    if(old != null) return old === "0";
    return true;
  }catch(e){ return true; } };
  let balls = [], mouseX = -1e9, mouseY = -1e9, raf = null, lastTime = Date.now();

  function Ball(){
    this.x = Math.random()*canvas.width;
    this.y = Math.random()*canvas.height;
    this.z = 0.35 + Math.random()*0.65;               // depth: 0.35 far → 1 near
    this.vx = (Math.random()*2 - 1) * SPEED * this.z; // parallax: near drifts faster
    this.vy = (Math.random()*2 - 1) * SPEED * this.z;
  }
  Ball.prototype.step = function(){
    if(this.x > canvas.width+50 || this.x < -50) this.vx = -this.vx;
    if(this.y > canvas.height+50 || this.y < -50) this.vy = -this.vy;
    this.x += this.vx; this.y += this.vy;
  };

  function resize(){
    const r = hero.getBoundingClientRect();
    canvas.width  = Math.max(1, r.width|0);
    canvas.height = Math.max(1, r.height|0);
    // density matches the original (~1 node per 65×65 px); keep existing nodes,
    // just add/trim to the new target so a resize doesn't reset the field.
    const target = Math.max(1, Math.round(canvas.width*canvas.height/(65*65)));
    while(balls.length < target) balls.push(new Ball());
    if(balls.length > target) balls.length = target;
  }

  const dist = (a,b) => Math.hypot(a.x-b.x, a.y-b.y);
  const distMouse = b => Math.hypot(b.x-mouseX, b.y-mouseY);

  function update(){
    const diff = Date.now() - lastTime;
    for(let f=0; f*16.6667 < diff; f++) for(const b of balls) b.step();
    lastTime = Date.now();
  }
  function draw(){
    const cs = getComputedStyle(hero);
    const line = (cs.getPropertyValue("--net-line")||"#8f9aa3").trim();
    const hot  = (cs.getPropertyValue("--net-hot") ||"#DAA520").trim();
    ctx.clearRect(0,0,canvas.width,canvas.height);
    for(let i=0;i<balls.length;i++){
      const b = balls[i];
      ctx.beginPath();
      for(let j=balls.length-1;j>i;j--){
        const b2 = balls[j];
        if(dist(b,b2) < 100){
          // depth cue: lines between far nodes fade out
          if(distMouse(b2) > 150){ ctx.strokeStyle = line; ctx.globalAlpha = .2*(.5+.5*(b.z+b2.z)/2); }
          else { ctx.globalAlpha = 0; }
          ctx.moveTo((0.5+b.x)|0,(0.5+b.y)|0);
          ctx.lineTo((0.5+b2.x)|0,(0.5+b2.y)|0);
        }
      }
      ctx.stroke();
      ctx.beginPath();
      const dm = distMouse(b);
      // depth cue: far nodes smaller and dimmer, near nodes big and bright
      if(dm > 200){ ctx.fillStyle = line; ctx.globalAlpha = .2*(.5+.5*b.z); }
      else { ctx.fillStyle = hot; ctx.globalAlpha = (1 - dm/240)*(.5+.5*b.z); }
      ctx.arc((0.5+b.x)|0,(0.5+b.y)|0,3*b.z,0,TAU,false);
      ctx.fill();
    }
    ctx.globalAlpha = 1;
  }
  function frame(){ update(); draw(); raf = requestAnimationFrame(frame); }
  function start(){ if(raf==null && !reduce && bgOn()){ lastTime = Date.now(); raf = requestAnimationFrame(frame); } }
  function stop(){ if(raf!=null){ cancelAnimationFrame(raf); raf = null; } }
  function freeze(){ stop(); ctx.clearRect(0,0,canvas.width,canvas.height); }

  // Document-level mouse, mapped into canvas space (works through the overlay).
  addEventListener("mousemove", e => {
    const r = canvas.getBoundingClientRect();
    mouseX = e.clientX - r.left; mouseY = e.clientY - r.top;
  });
  addEventListener("mouseout", e => { if(!e.relatedTarget){ mouseX = mouseY = -1e9; } });
  document.addEventListener("visibilitychange", () => document.hidden ? stop() : start());
  // Live on/off when the account tab flips the setting (start() self-guards).
  addEventListener("storage", e => { if(e.key==="jaynet.bgAnim" || e.key==="jaynet.bgOff"){ bgOn() ? start() : freeze(); } });
  if(window.ResizeObserver) new ResizeObserver(resize).observe(hero);
  else addEventListener("resize", resize);

  resize();
  if(bgOn()) reduce ? draw() : start();
})();

/* Show the hero only while the chat is empty; dim it once anything is rendered. */
(function(){
  const apply = () => document.body.classList.toggle("chat-active", log.children.length > 0);
  new MutationObserver(apply).observe(log, {childList:true});
  apply();
})();

/* Mobile visual-viewport & virtual-keyboard sync:
   On iOS Safari (and browsers ignoring interactive-widget=resizes-content),
   100dvh stays full-height behind the on-screen keyboard. Pin body to the
   actual visualViewport box, toggle body.kb-open to trim non-essential chrome,
   and keep the latest chat lines visible above the composer. */
(function(){
  const vv = window.visualViewport;
  const root = document.documentElement;
  let baseH = window.innerHeight;
  function syncViewport(){
    if(!isNarrow()){
      root.style.removeProperty("--vvh");
      root.style.removeProperty("--vvt");
      document.body.classList.remove("kb-open");
      return;
    }
    const h = vv ? vv.height : window.innerHeight;
    const t = vv ? vv.offsetTop : 0;
    const ae = document.activeElement;
    const editing = !!(ae && (ae.id === "input" || ae.isContentEditable
      || ae.tagName === "INPUT" || ae.tagName === "TEXTAREA"));
    if(!editing && h > baseH) baseH = h;
    if(window.innerHeight > baseH) baseH = window.innerHeight;
    const kbOpen = (baseH - h > 110) || (window.innerHeight - h > 110);
    root.style.setProperty("--vvh", Math.round(h) + "px");
    root.style.setProperty("--vvt", Math.round(t) + "px");
    document.body.classList.toggle("kb-open", kbOpen);
    if(kbOpen){
      if(window.scrollY !== 0) window.scrollTo(0, 0);
      if(stickBottom && log) log.scrollTop = log.scrollHeight;
    }
  }
  if(vv){
    vv.addEventListener("resize", syncViewport);
    vv.addEventListener("scroll", syncViewport);
  }
  window.addEventListener("resize", ()=>{
    if(!document.body.classList.contains("kb-open")) baseH = window.innerHeight;
    syncViewport();
  });
  window.addEventListener("orientationchange", ()=>{
    setTimeout(()=>{ baseH = window.innerHeight; syncViewport(); }, 250);
  });
  document.addEventListener("focusin", e=>{
    if(!isNarrow()) return;
    const el = e.target;
    if(el && (el.id === "input" || el.isContentEditable
        || el.tagName === "INPUT" || el.tagName === "TEXTAREA")){
      setTimeout(syncViewport, 80);
      setTimeout(syncViewport, 300);
    }
  });
  document.addEventListener("focusout", ()=>{
    if(!isNarrow()) return;
    setTimeout(syncViewport, 120);
  });
  syncViewport();
})();


