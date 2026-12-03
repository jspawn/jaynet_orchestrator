/* library.js — shared, zero-YAML builders for personal skills, visual step-card
   chains, quick chain runner, and per-project instructions.
   Self-contained (own CSS + DOM), same pattern as dialog.js and wizard.js, so
   both the chat sidebar (index.html) and Account page (account.html) use the
   exact same UI without duplicating code. */
(function () {
  const css = `
.jlib-ov{position:fixed;inset:0;background:rgba(4,6,10,.65);backdrop-filter:blur(3px);
  display:flex;align-items:center;justify-content:center;z-index:220;padding:16px}
.jlib-box{background:var(--panel,#14181f);color:var(--fg,#dde3ec);
  border:1px solid var(--border,#272f3b);border-radius:14px;width:min(720px,96vw);
  max-height:90vh;display:flex;flex-direction:column;overflow:hidden;
  box-shadow:0 16px 48px rgba(0,0,0,.45)}
.jlib-box.narrow{width:min(480px,95vw)}
.jlib-hd{display:flex;align-items:center;gap:10px;padding:14px 18px;
  border-bottom:1px solid var(--border,#272f3b);flex:none}
.jlib-hd b{font-size:15px}
.jlib-hd .jlib-tag{font-family:var(--mono,monospace);font-size:10.5px;
  padding:2px 7px;border-radius:99px;border:1px solid var(--border,#272f3b);
  color:var(--muted,#8893a4)}
.jlib-hd .jlib-x{margin-left:auto;background:none;border:0;color:var(--muted,#8893a4);
  font-size:16px;cursor:pointer;padding:2px 6px;border-radius:6px}
.jlib-hd .jlib-x:hover{color:var(--fg,#dde3ec);background:var(--panel2,#1b212b)}
.jlib-bd{padding:16px 18px;overflow:auto;display:flex;flex-direction:column;gap:12px}
.jlib-ft{display:flex;align-items:center;gap:8px;padding:12px 18px;
  border-top:1px solid var(--border,#272f3b);flex:none;flex-wrap:wrap}
.jlib-ft .jlib-sp{margin-left:auto}
.jlib-lbl{display:flex;flex-direction:column;gap:4px;font-size:12px;color:var(--muted,#8893a4)}
.jlib-in,.jlib-ta,.jlib-sel{width:100%;box-sizing:border-box;background:var(--panel2,#1b212b);
  color:var(--fg,#dde3ec);border:1px solid var(--border,#272f3b);border-radius:8px;
  padding:8px 10px;font:inherit;font-size:13px}
.jlib-ta{min-height:100px;resize:vertical;line-height:1.45}
.jlib-ta.mono{font-family:var(--mono,monospace);font-size:12px}
.jlib-in:focus,.jlib-ta:focus,.jlib-sel:focus{outline:2px solid var(--accent,#DAA520);outline-offset:1px}
.jlib-row{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.jlib-btn{background:var(--panel2,#1b212b);color:var(--fg,#dde3ec);
  border:1px solid var(--border,#272f3b);border-radius:8px;padding:7px 12px;
  cursor:pointer;font:inherit;font-size:12.5px;font-weight:600}
.jlib-btn:hover{border-color:var(--accent,#DAA520)}
.jlib-btn.pri{background:var(--accent,#DAA520);color:#1f1604;border:0}
body.light .jlib-btn.pri{color:#fff}
.jlib-btn.pri:hover{filter:brightness(1.06)}
.jlib-btn.dan{color:var(--err,#f47a82);border-color:var(--err,#f47a82)}
.jlib-btn.sm{padding:4px 8px;font-size:11.5px;border-radius:6px}
.jlib-btn:disabled{opacity:.5;cursor:default}
.jlib-draft{background:var(--panel2,#1b212b);border:1px dashed var(--border,#272f3b);
  border-radius:10px;padding:10px 12px;display:flex;flex-direction:column;gap:8px}
.jlib-draft-row{display:flex;gap:8px}
.jlib-draft-row .jlib-in{flex:1}
.jlib-note{font-size:12px;color:var(--muted,#8893a4)}
.jlib-note.err{color:var(--err,#f47a82)}
.jlib-note.ok{color:var(--ok,#5ad19a)}
.jlib-steps{display:flex;flex-direction:column;gap:10px}
.jlib-step{background:var(--panel2,#1b212b);border:1px solid var(--border,#272f3b);
  border-radius:10px;padding:10px 12px;display:flex;flex-direction:column;gap:8px}
.jlib-step-hd{display:flex;align-items:center;gap:6px;flex-wrap:wrap}
.jlib-step-num{font-family:var(--mono,monospace);font-size:11px;font-weight:700;
  color:var(--accent,#DAA520)}
.jlib-step-id{width:130px;padding:4px 8px;font-family:var(--mono,monospace);font-size:12px}
.jlib-seg{display:inline-flex;border:1px solid var(--border,#272f3b);border-radius:7px;overflow:hidden}
.jlib-seg button{background:none;border:0;color:var(--muted,#8893a4);padding:4px 9px;
  font:inherit;font-size:11.5px;font-weight:600;cursor:pointer}
.jlib-seg button.on{background:var(--accent,#DAA520);color:#1f1604}
body.light .jlib-seg button.on{color:#fff}
.jlib-chips{display:flex;gap:5px;flex-wrap:wrap;align-items:center}
.jlib-chip{background:none;border:1px solid var(--border,#272f3b);color:var(--accent,#DAA520);
  border-radius:99px;padding:2px 8px;font-family:var(--mono,monospace);font-size:11px;
  cursor:pointer}
.jlib-chip:hover{border-color:var(--accent,#DAA520);background:rgba(218,165,32,.12)}
.jlib-optgrid{display:grid;grid-template-columns:1fr 1fr;gap:8px}
.jlib-sub{font-size:12px;color:var(--muted,#8893a4);margin:0}
@media (max-width:600px){ .jlib-optgrid{grid-template-columns:1fr} }
`;
  const style = document.createElement("style");
  style.textContent = css;
  document.head.appendChild(style);

  function el(tag, cls, text) {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text !== undefined) n.textContent = text;
    return n;
  }

  function slugify(s) {
    return String(s || "").trim().toLowerCase()
      .replace(/[^a-z0-9_-]+/g, "-").replace(/^-+|-+$/g, "").slice(0, 48);
  }

  async function reqJson(url, opts) {
    const r = await fetch(url, opts);
    if (r.status === 401) { location.href = "/login"; throw new Error("unauth"); }
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(d.detail || ("HTTP " + r.status));
    return d;
  }

  function insertAtCursor(ta, snippet) {
    const start = ta.selectionStart || 0, end = ta.selectionEnd || 0;
    ta.value = ta.value.slice(0, start) + snippet + ta.value.slice(end);
    ta.focus();
    ta.selectionStart = ta.selectionEnd = start + snippet.length;
    ta.dispatchEvent(new Event("input"));
  }

  function makeModal(title, badge, narrow) {
    const ov = el("div", "jlib-ov");
    const box = el("div", "jlib-box" + (narrow ? " narrow" : ""));
    const hd = el("div", "jlib-hd");
    hd.appendChild(el("b", "", title));
    if (badge) hd.appendChild(el("span", "jlib-tag", badge));
    const x = el("button", "jlib-x", "✕");
    x.type = "button";
    x.setAttribute("aria-label", "Close");
    hd.appendChild(x);
    const bd = el("div", "jlib-bd");
    const ft = el("div", "jlib-ft");
    box.appendChild(hd); box.appendChild(bd); box.appendChild(ft);
    ov.appendChild(box);
    let closeCb = null;
    function close(val) {
      document.removeEventListener("keydown", onKey, true);
      ov.remove();
      if (closeCb) closeCb(val);
    }
    function onKey(e) { if (e.key === "Escape") { e.stopPropagation(); close(null); } }
    x.onclick = () => close(null);
    ov.addEventListener("mousedown", (e) => { if (e.target === ov) close(null); });
    document.addEventListener("keydown", onKey, true);
    document.body.appendChild(ov);
    return { ov, box, bd, ft, close, onClose(fn) { closeCb = fn; } };
  }

  function buildDraftBox(kind, onDrafted) {
    const wrap = el("div", "jlib-draft");
    wrap.appendChild(el("span", "jlib-note",
      "✨ Draft with local AI — describe what this " + kind + " should do in one sentence:"));
    const row = el("div", "jlib-draft-row");
    const inp = el("input", "jlib-in");
    inp.placeholder = kind === "skill"
      ? "e.g. turn messy meeting notes into owners, decisions, and action items"
      : "e.g. research a topic on the web, then summarize the key facts into 5 bullets";
    const btn = el("button", "jlib-btn", "Draft");
    btn.type = "button";
    const status = el("span", "jlib-note");
    btn.onclick = async () => {
      const desc = inp.value.trim();
      if (!desc) { inp.focus(); return; }
      btn.disabled = true; btn.textContent = "Drafting…";
      status.className = "jlib-note"; status.textContent = "asking local brain…";
      try {
        const res = await reqJson("/api/user/library/draft", {
          method: "POST", headers: { "content-type": "application/json" },
          body: JSON.stringify({ kind, description: desc }),
        });
        onDrafted(res);
        status.className = "jlib-note ok"; status.textContent = "draft ready — review and save";
      } catch (err) {
        status.className = "jlib-note err"; status.textContent = String(err.message || err);
      } finally {
        btn.disabled = false; btn.textContent = "Draft";
      }
    };
    inp.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); btn.click(); } });
    row.appendChild(inp); row.appendChild(btn);
    wrap.appendChild(row); wrap.appendChild(status);
    return wrap;
  }

  async function openSkillModal(opts) {
    const o = opts || {};
    const mode = o.mode || (o.name ? "edit" : "new");
    let data = { name: "", description: "", body: "", content: "", editable: true };
    if (o.name) {
      data = await reqJson("/api/user/skills/" + encodeURIComponent(o.name));
      if (mode === "duplicate") {
        data.name = slugify(data.name + "-mine");
        data.editable = true;
      }
    }
    const readOnly = mode === "edit" && !data.editable;
    const title = mode === "new" ? "New personal skill"
      : mode === "duplicate" ? "Duplicate skill to my library"
      : (readOnly ? "View skill" : "Edit personal skill");
    const m = makeModal(title, readOnly ? (data.origin || "shared") : "mine");
    let rawMode = false;

    const nameLbl = el("label", "jlib-lbl", "Name (letters, digits, dash, underscore)");
    const nameIn = el("input", "jlib-in");
    nameIn.value = data.name || "";
    nameIn.placeholder = "e.g. meeting-notes";
    if (mode === "edit") nameIn.readOnly = true;
    nameLbl.appendChild(nameIn);

    const descLbl = el("label", "jlib-lbl", "When should JayNet use this skill?");
    const descIn = el("input", "jlib-in");
    descIn.value = data.description || "";
    descIn.placeholder = "Short trigger, e.g. Use when summarizing meeting transcripts or call notes";
    descIn.readOnly = readOnly;
    descLbl.appendChild(descIn);

    const bodyLbl = el("label", "jlib-lbl", "Instructions (plain text or markdown)");
    const bodyTa = el("textarea", "jlib-ta");
    bodyTa.style.minHeight = "200px";
    bodyTa.value = data.body || "";
    bodyTa.placeholder = "1. Extract key decisions.\n2. List action items with owner and due date.\n3. Keep the summary under 15 bullets.";
    bodyTa.readOnly = readOnly;
    bodyLbl.appendChild(bodyTa);

    const rawLbl = el("label", "jlib-lbl", "Raw SKILL.md (frontmatter + markdown)");
    const rawTa = el("textarea", "jlib-ta mono");
    rawTa.style.minHeight = "260px";
    rawTa.value = data.content || "";
    rawTa.readOnly = readOnly;
    rawLbl.appendChild(rawTa);
    rawLbl.hidden = true;

    if (!readOnly) {
      m.bd.appendChild(buildDraftBox("skill", (res) => {
        const p = res.parsed || {};
        if (!nameIn.value.trim() && p.name) nameIn.value = slugify(p.name);
        if (p.description) descIn.value = p.description;
        if (p.body) bodyTa.value = p.body;
        if (res.draft) rawTa.value = res.draft;
      }));
    }
    m.bd.appendChild(nameLbl);
    m.bd.appendChild(descLbl);
    m.bd.appendChild(bodyLbl);
    m.bd.appendChild(rawLbl);

    const note = el("span", "jlib-note");
    const rawBtn = el("button", "jlib-btn sm", "Advanced SKILL.md");
    rawBtn.type = "button";
    rawBtn.onclick = () => {
      rawMode = !rawMode;
      if (rawMode) {
        const nm = slugify(nameIn.value) || "my-skill";
        const dsc = descIn.value.trim().replace(/\n/g, " ");
        rawTa.value = "---\nname: " + nm + "\ndescription: " + JSON.stringify(dsc) + "\n---\n\n" + bodyTa.value.trim() + "\n";
      }
      descLbl.hidden = rawMode;
      bodyLbl.hidden = rawMode;
      rawLbl.hidden = !rawMode;
      rawBtn.textContent = rawMode ? "Simple editor" : "Advanced SKILL.md";
    };
    m.ft.appendChild(rawBtn);
    m.ft.appendChild(note);
    m.ft.appendChild(el("span", "jlib-sp"));

    if (mode === "edit" && data.editable) {
      const del = el("button", "jlib-btn dan", "Delete");
      del.type = "button";
      del.onclick = async () => {
        const ok = window.dlgConfirm
          ? await window.dlgConfirm("Delete personal skill “" + data.name + "”?", { yes: "delete" })
          : window.confirm("Delete personal skill " + data.name + "?");
        if (!ok) return;
        try {
          await reqJson("/api/user/skills/" + encodeURIComponent(data.name), { method: "DELETE" });
          m.close({ deleted: data.name });
          if (o.onSaved) o.onSaved();
        } catch (err) { note.className = "jlib-note err"; note.textContent = err.message; }
      };
      m.ft.appendChild(del);
    }
    if (readOnly) {
      const dup = el("button", "jlib-btn pri", "Duplicate to my library");
      dup.type = "button";
      dup.onclick = () => { m.close(null); openSkillModal({ name: data.name, mode: "duplicate", onSaved: o.onSaved }); };
      m.ft.appendChild(dup);
    } else {
      const cancel = el("button", "jlib-btn", "Cancel");
      cancel.type = "button";
      cancel.onclick = () => m.close(null);
      const save = el("button", "jlib-btn pri", "Save skill");
      save.type = "button";
      save.onclick = async () => {
        const nm = slugify(nameIn.value);
        if (!nm) { note.className = "jlib-note err"; note.textContent = "Enter a valid skill name"; nameIn.focus(); return; }
        save.disabled = true; note.className = "jlib-note"; note.textContent = "saving…";
        try {
          const payload = rawMode
            ? { content: rawTa.value }
            : { description: descIn.value.trim(), body: bodyTa.value };
          await reqJson("/api/user/skills/" + encodeURIComponent(nm), {
            method: "PUT", headers: { "content-type": "application/json" },
            body: JSON.stringify(payload),
          });
          m.close({ saved: nm });
          if (o.onSaved) o.onSaved();
        } catch (err) {
          note.className = "jlib-note err"; note.textContent = err.message;
          save.disabled = false;
        }
      };
      m.ft.appendChild(cancel);
      m.ft.appendChild(save);
    }
    (mode === "edit" ? descIn : nameIn).focus();
  }

  async function openChainModal(opts) {
    const o = opts || {};
    const mode = o.mode || (o.name ? "edit" : "new");
    let data = {
      name: "", description: "", content: "", editable: true,
      steps: [{ id: "step_1", kind: "prompt", text: "Summarize and analyze:\n\n{{input}}", model: "", tools: [] }],
    };
    if (o.name) {
      data = await reqJson("/api/user/chains/" + encodeURIComponent(o.name));
      if (!Array.isArray(data.steps) || !data.steps.length) {
        data.steps = [{ id: "step_1", kind: "prompt", text: "{{input}}", model: "", tools: [] }];
      }
      if (mode === "duplicate") {
        data.name = slugify(data.name + "-mine");
        data.editable = true;
      }
    }
    const readOnly = mode === "edit" && !data.editable;
    const title = mode === "new" ? "New personal chain"
      : mode === "duplicate" ? "Duplicate chain to my library"
      : (readOnly ? "View chain" : "Edit personal chain");
    const m = makeModal(title, readOnly ? (data.origin || "shared") : "mine");
    let rawMode = false;
    let steps = data.steps.map((s, i) => ({
      id: s.id || ("step_" + (i + 1)),
      kind: s.kind === "agent" ? "agent" : "prompt",
      text: s.text || "",
      model: s.model || "",
      tools: Array.isArray(s.tools) ? s.tools.join(", ") : String(s.tools || ""),
    }));

    const nameLbl = el("label", "jlib-lbl", "Name (letters, digits, dash, underscore)");
    const nameIn = el("input", "jlib-in");
    nameIn.value = data.name || "";
    nameIn.placeholder = "e.g. research-and-brief";
    if (mode === "edit") nameIn.readOnly = true;
    nameLbl.appendChild(nameIn);

    const descLbl = el("label", "jlib-lbl", "Description");
    const descIn = el("input", "jlib-in");
    descIn.value = data.description || "";
    descIn.placeholder = "One-line summary of what this pipeline does";
    descIn.readOnly = readOnly;
    descLbl.appendChild(descIn);

    const stepsWrap = el("div", "jlib-steps");
    const addBtn = el("button", "jlib-btn sm", "+ Add step");
    addBtn.type = "button";
    addBtn.hidden = readOnly;

    const rawLbl = el("label", "jlib-lbl", "Raw chain YAML");
    const rawTa = el("textarea", "jlib-ta mono");
    rawTa.style.minHeight = "280px";
    rawTa.value = data.content || "";
    rawTa.readOnly = readOnly;
    rawLbl.appendChild(rawTa);
    rawLbl.hidden = true;

    function renderSteps() {
      stepsWrap.innerHTML = "";
      steps.forEach((st, idx) => {
        const card = el("div", "jlib-step");
        const hd = el("div", "jlib-step-hd");
        hd.appendChild(el("span", "jlib-step-num", "Step " + (idx + 1)));

        const idIn = el("input", "jlib-in jlib-step-id");
        idIn.value = st.id;
        idIn.placeholder = "step_" + (idx + 1);
        idIn.readOnly = readOnly;
        idIn.oninput = () => { st.id = idIn.value.trim(); };
        hd.appendChild(idIn);

        const seg = el("div", "jlib-seg");
        const bPrompt = el("button", st.kind === "prompt" ? "on" : "", "Prompt");
        const bAgent = el("button", st.kind === "agent" ? "on" : "", "Agent");
        bPrompt.type = "button"; bAgent.type = "button";
        bPrompt.title = "Single fast local LLM call";
        bAgent.title = "Sub-agent with tools (web, files, code…)";
        if (!readOnly) {
          bPrompt.onclick = () => { st.kind = "prompt"; renderSteps(); };
          bAgent.onclick = () => { st.kind = "agent"; renderSteps(); };
        }
        seg.appendChild(bPrompt); seg.appendChild(bAgent);
        hd.appendChild(seg);

        if (!readOnly) {
          const sp = el("span"); sp.style.marginLeft = "auto"; hd.appendChild(sp);
          const up = el("button", "jlib-btn sm", "↑"); up.type = "button";
          up.disabled = idx === 0;
          up.onclick = () => { const t = steps[idx - 1]; steps[idx - 1] = st; steps[idx] = t; renderSteps(); };
          const dn = el("button", "jlib-btn sm", "↓"); dn.type = "button";
          dn.disabled = idx === steps.length - 1;
          dn.onclick = () => { const t = steps[idx + 1]; steps[idx + 1] = st; steps[idx] = t; renderSteps(); };
          const rm = el("button", "jlib-btn sm dan", "✕"); rm.type = "button";
          rm.disabled = steps.length <= 1;
          rm.onclick = () => { steps.splice(idx, 1); renderSteps(); };
          hd.appendChild(up); hd.appendChild(dn); hd.appendChild(rm);
        }
        card.appendChild(hd);

        const ta = el("textarea", "jlib-ta");
        ta.style.minHeight = "74px";
        ta.value = st.text;
        ta.readOnly = readOnly;
        ta.placeholder = st.kind === "agent"
          ? "Task for the sub-agent, e.g. Research {{input}} and return key facts with sources"
          : "Prompt for the model, e.g. Distill into 5 bullets:\\n\\n{{steps.step_1.output}}";
        ta.oninput = () => { st.text = ta.value; };
        card.appendChild(ta);

        if (!readOnly) {
          const chips = el("div", "jlib-chips");
          chips.appendChild(el("span", "jlib-note", "Insert:"));
          const addChip = (label, snippet) => {
            const c = el("button", "jlib-chip", label);
            c.type = "button";
            c.onclick = () => insertAtCursor(ta, snippet);
            chips.appendChild(c);
          };
          addChip("{{input}}", "{{input}}");
          for (let j = 0; j < idx; j++) {
            const pid = steps[j].id || ("step_" + (j + 1));
            addChip("{{steps." + pid + ".output}}", "{{steps." + pid + ".output}}");
          }
          card.appendChild(chips);
        }

        const opt = el("div", "jlib-optgrid");
        const mLbl = el("label", "jlib-lbl", "Model (optional)");
        const mIn = el("input", "jlib-in");
        mIn.value = st.model;
        mIn.placeholder = "default: local-orchestrator";
        mIn.readOnly = readOnly;
        mIn.oninput = () => { st.model = mIn.value.trim(); };
        mLbl.appendChild(mIn);
        opt.appendChild(mLbl);

        if (st.kind === "agent") {
          const tLbl = el("label", "jlib-lbl", "Tools (optional, comma-separated)");
          const tIn = el("input", "jlib-in");
          tIn.value = st.tools;
          tIn.placeholder = "e.g. web.search, web.fetch";
          tIn.readOnly = readOnly;
          tIn.oninput = () => { st.tools = tIn.value; };
          tLbl.appendChild(tIn);
          opt.appendChild(tLbl);
        }
        card.appendChild(opt);
        stepsWrap.appendChild(card);
      });
    }

    addBtn.onclick = () => {
      const prevId = steps.length ? (steps[steps.length - 1].id || ("step_" + steps.length)) : "";
      steps.push({
        id: "step_" + (steps.length + 1),
        kind: "prompt",
        text: prevId ? ("Refine this output:\n\n{{steps." + prevId + ".output}}") : "{{input}}",
        model: "",
        tools: "",
      });
      renderSteps();
    };

    if (!readOnly) {
      m.bd.appendChild(buildDraftBox("chain", (res) => {
        const p = res.parsed || {};
        if (p.description) descIn.value = p.description;
        if (Array.isArray(p.steps) && p.steps.length) {
          steps = p.steps.map((s, i) => ({
            id: s.id || ("step_" + (i + 1)),
            kind: s.kind === "agent" ? "agent" : "prompt",
            text: s.text || "",
            model: s.model || "",
            tools: Array.isArray(s.tools) ? s.tools.join(", ") : "",
          }));
          renderSteps();
        }
        if (res.draft) rawTa.value = res.draft;
      }));
    }
    m.bd.appendChild(nameLbl);
    m.bd.appendChild(descLbl);
    m.bd.appendChild(stepsWrap);
    m.bd.appendChild(addBtn);
    m.bd.appendChild(rawLbl);
    renderSteps();

    const note = el("span", "jlib-note");
    const rawBtn = el("button", "jlib-btn sm", "Advanced YAML");
    rawBtn.type = "button";
    rawBtn.onclick = () => {
      rawMode = !rawMode;
      descLbl.hidden = rawMode;
      stepsWrap.hidden = rawMode;
      addBtn.hidden = rawMode || readOnly;
      rawLbl.hidden = !rawMode;
      rawBtn.textContent = rawMode ? "Visual builder" : "Advanced YAML";
    };
    m.ft.appendChild(rawBtn);
    m.ft.appendChild(note);
    m.ft.appendChild(el("span", "jlib-sp"));

    if (mode === "edit" && data.editable) {
      const del = el("button", "jlib-btn dan", "Delete");
      del.type = "button";
      del.onclick = async () => {
        const ok = window.dlgConfirm
          ? await window.dlgConfirm("Delete personal chain “" + data.name + "”?", { yes: "delete" })
          : window.confirm("Delete personal chain " + data.name + "?");
        if (!ok) return;
        try {
          await reqJson("/api/user/chains/" + encodeURIComponent(data.name), { method: "DELETE" });
          m.close({ deleted: data.name });
          if (o.onSaved) o.onSaved();
        } catch (err) { note.className = "jlib-note err"; note.textContent = err.message; }
      };
      m.ft.appendChild(del);
    }
    if (readOnly) {
      const dup = el("button", "jlib-btn pri", "Duplicate to my library");
      dup.type = "button";
      dup.onclick = () => { m.close(null); openChainModal({ name: data.name, mode: "duplicate", onSaved: o.onSaved }); };
      m.ft.appendChild(dup);
    } else {
      const cancel = el("button", "jlib-btn", "Cancel");
      cancel.type = "button";
      cancel.onclick = () => m.close(null);
      const save = el("button", "jlib-btn pri", "Save chain");
      save.type = "button";
      save.onclick = async () => {
        const nm = slugify(nameIn.value);
        if (!nm) { note.className = "jlib-note err"; note.textContent = "Enter a valid chain name"; nameIn.focus(); return; }
        save.disabled = true; note.className = "jlib-note"; note.textContent = "saving…";
        try {
          const payload = rawMode
            ? { content: rawTa.value }
            : {
                description: descIn.value.trim(),
                steps: steps.map((s) => ({
                  id: s.id.trim(),
                  kind: s.kind,
                  text: s.text,
                  model: s.model,
                  tools: s.kind === "agent" ? s.tools : undefined,
                })),
              };
          await reqJson("/api/user/chains/" + encodeURIComponent(nm), {
            method: "PUT", headers: { "content-type": "application/json" },
            body: JSON.stringify(payload),
          });
          m.close({ saved: nm });
          if (o.onSaved) o.onSaved();
        } catch (err) {
          note.className = "jlib-note err"; note.textContent = err.message;
          save.disabled = false;
        }
      };
      m.ft.appendChild(cancel);
      m.ft.appendChild(save);
    }
    (mode === "edit" ? descIn : nameIn).focus();
  }

  function openRunChainModal(name, description) {
    return new Promise((resolve) => {
      const m = makeModal("Run chain: " + name, "chain", true);
      m.onClose(resolve);
      if (description) m.bd.appendChild(el("p", "jlib-sub", description));
      const lbl = el("label", "jlib-lbl", "Input ({{input}})");
      const ta = el("textarea", "jlib-ta");
      ta.placeholder = "What should this chain work on?";
      lbl.appendChild(ta);
      m.bd.appendChild(lbl);
      const cancel = el("button", "jlib-btn", "Cancel");
      cancel.type = "button"; cancel.onclick = () => m.close(null);
      const run = el("button", "jlib-btn pri", "Run chain →");
      run.type = "button";
      run.onclick = () => {
        const val = ta.value.trim();
        if (!val) { ta.focus(); return; }
        m.close(val);
      };
      ta.addEventListener("keydown", (e) => {
        if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) { e.preventDefault(); run.click(); }
      });
      m.ft.appendChild(el("span", "jlib-sp"));
      m.ft.appendChild(cancel); m.ft.appendChild(run);
      ta.focus();
    });
  }

  function openProjectInstructionsModal(project, onSaved) {
    const m = makeModal("Project instructions — " + (project.name || project.id), "project", true);
    m.bd.appendChild(el("p", "jlib-sub",
      "Applied automatically to every chat in this project (conventions, stack, tone, goals). Max 4,000 characters."));
    const ta = el("textarea", "jlib-ta");
    ta.style.minHeight = "180px";
    ta.maxLength = 4000;
    ta.value = project.instructions || "";
    ta.placeholder = "e.g. This is a FastAPI + Svelte repo. Always write pytest tests for backend changes and keep replies brief.";
    const count = el("span", "jlib-note");
    const syncCount = () => { count.textContent = ta.value.length + " / 4000"; };
    ta.oninput = syncCount; syncCount();
    m.bd.appendChild(ta);
    const note = el("span", "jlib-note");
    const cancel = el("button", "jlib-btn", "Cancel");
    cancel.type = "button"; cancel.onclick = () => m.close(null);
    const save = el("button", "jlib-btn pri", "Save instructions");
    save.type = "button";
    save.onclick = async () => {
      save.disabled = true; note.className = "jlib-note"; note.textContent = "saving…";
      try {
        const updated = await reqJson("/api/projects/" + encodeURIComponent(project.id), {
          method: "PATCH", headers: { "content-type": "application/json" },
          body: JSON.stringify({ instructions: ta.value }),
        });
        m.close(updated);
        if (onSaved) onSaved(updated);
      } catch (err) {
        note.className = "jlib-note err"; note.textContent = err.message;
        save.disabled = false;
      }
    };
    m.ft.appendChild(count); m.ft.appendChild(note); m.ft.appendChild(el("span", "jlib-sp"));
    m.ft.appendChild(cancel); m.ft.appendChild(save);
    ta.focus();
  }

  function openPromptModal(opts) {
    const o = opts || {};
    const existing = o.prompt || null;
    const m = makeModal(existing ? ("Edit prompt: " + existing.name) : "New prompt template", "prompt");
    const nameLbl = el("label", "jlib-lbl", "Shortcut name (used with /prompt <name>)");
    const nameIn = el("input", "jlib-in");
    nameIn.value = existing ? existing.name : "";
    nameIn.placeholder = "e.g. pr-review";
    if (existing) nameIn.readOnly = true;
    nameLbl.appendChild(nameIn);

    const descLbl = el("label", "jlib-lbl", "Short description");
    const descIn = el("input", "jlib-in");
    descIn.value = existing ? (existing.description || "") : "";
    descIn.placeholder = "e.g. Structured code review checklist";
    descLbl.appendChild(descIn);

    const tplLbl = el("label", "jlib-lbl", "Template (use {{variable}} placeholders for quick fill-in)");
    const tplTa = el("textarea", "jlib-ta");
    tplTa.style.minHeight = "160px";
    tplTa.value = existing ? (existing.template || "") : "";
    tplTa.placeholder = "Review this {{language}} code for bugs, security, and clarity:\n\n{{code}}";
    tplLbl.appendChild(tplTa);

    m.bd.append(nameLbl, descLbl, tplLbl);
    const note = el("span", "jlib-note");
    m.ft.appendChild(note); m.ft.appendChild(el("span", "jlib-sp"));
    if (existing) {
      const del = el("button", "jlib-btn dan", "Delete");
      del.type = "button";
      del.onclick = async () => {
        if (!window.confirm("Delete prompt template " + existing.name + "?")) return;
        try {
          await reqJson("/api/user/prompts/" + encodeURIComponent(existing.name), { method: "DELETE" });
          m.close({ deleted: existing.name });
          if (o.onSaved) o.onSaved();
        } catch (err) { note.className = "jlib-note err"; note.textContent = err.message; }
      };
      m.ft.appendChild(del);
    }
    const cancel = el("button", "jlib-btn", "Cancel");
    cancel.type = "button"; cancel.onclick = () => m.close(null);
    const save = el("button", "jlib-btn pri", "Save prompt");
    save.type = "button";
    save.onclick = async () => {
      const nm = slugify(nameIn.value);
      if (!nm) { note.className = "jlib-note err"; note.textContent = "Enter a valid shortcut name"; nameIn.focus(); return; }
      if (!tplTa.value.trim()) { note.className = "jlib-note err"; note.textContent = "Template cannot be empty"; tplTa.focus(); return; }
      save.disabled = true;
      try {
        await reqJson("/api/user/prompts/" + encodeURIComponent(nm), {
          method: "PUT", headers: { "content-type": "application/json" },
          body: JSON.stringify({ title: nm, description: descIn.value.trim(), template: tplTa.value }),
        });
        m.close({ saved: nm });
        if (o.onSaved) o.onSaved();
      } catch (err) { note.className = "jlib-note err"; note.textContent = err.message; save.disabled = false; }
    };
    m.ft.append(cancel, save);
    (existing ? tplTa : nameIn).focus();
  }

  function openFillPromptModal(prompt) {
    const vars = Array.isArray(prompt.variables) ? prompt.variables : [];
    if (!vars.length) return Promise.resolve(prompt.template || "");
    return new Promise((resolve) => {
      const m = makeModal("Fill prompt: " + prompt.name, "prompt", true);
      m.onClose(resolve);
      if (prompt.description) m.bd.appendChild(el("p", "jlib-sub", prompt.description));
      const inputs = {};
      for (const v of vars) {
        const lbl = el("label", "jlib-lbl", v);
        const inp = el("textarea", "jlib-ta");
        inp.style.minHeight = "56px";
        inp.placeholder = "Value for {{" + v + "}}";
        lbl.appendChild(inp);
        m.bd.appendChild(lbl);
        inputs[v] = inp;
      }
      const cancel = el("button", "jlib-btn", "Cancel");
      cancel.type = "button"; cancel.onclick = () => m.close(null);
      const go = el("button", "jlib-btn pri", "Insert prompt");
      go.type = "button";
      go.onclick = () => {
        let out = String(prompt.template || "");
        for (const v of vars) {
          out = out.replace(new RegExp("\\{\\{\\s*" + v.replace(/[.*+?^${}()|[\]\\]/g, "\\$&") + "\\s*\\}\\}", "g"), inputs[v].value);
        }
        m.close(out);
      };
      m.ft.append(el("span", "jlib-sp"), cancel, go);
      const first = inputs[vars[0]]; if (first) first.focus();
    });
  }

  function openPersonaModal(opts) {
    const o = opts || {};
    const existing = o.persona || null;
    const m = makeModal(existing ? ("Edit persona: " + existing.name) : "New persona / assistant", "persona");
    const rowTop = el("div", "jlib-optgrid");
    const nameLbl = el("label", "jlib-lbl", "Slug (e.g. rust-reviewer)");
    const nameIn = el("input", "jlib-in");
    nameIn.value = existing ? existing.name : "";
    if (existing) nameIn.readOnly = true;
    nameLbl.appendChild(nameIn);

    const titleLbl = el("label", "jlib-lbl", "Display title");
    const titleIn = el("input", "jlib-in");
    titleIn.value = existing ? (existing.title || existing.name) : "";
    titleIn.placeholder = "e.g. Rust Reviewer";
    titleLbl.appendChild(titleIn);
    rowTop.append(nameLbl, titleLbl);

    const rowMid = el("div", "jlib-optgrid");
    const iconLbl = el("label", "jlib-lbl", "Icon / emoji");
    const iconIn = el("input", "jlib-in");
    iconIn.value = existing ? (existing.icon || "✦") : "✦";
    iconLbl.appendChild(iconIn);

    const modelLbl = el("label", "jlib-lbl", "Preferred local model (optional)");
    const modelIn = el("input", "jlib-in");
    modelIn.value = existing ? (existing.model || "") : "";
    modelIn.placeholder = "blank = active brain";
    modelLbl.appendChild(modelIn);
    rowMid.append(iconLbl, modelLbl);

    const descLbl = el("label", "jlib-lbl", "Short description");
    const descIn = el("input", "jlib-in");
    descIn.value = existing ? (existing.description || "") : "";
    descLbl.appendChild(descIn);

    const instrLbl = el("label", "jlib-lbl", "System instructions");
    const instrTa = el("textarea", "jlib-ta");
    instrTa.style.minHeight = "130px";
    instrTa.value = existing ? (existing.instructions || "") : "";
    instrTa.placeholder = "How this persona should think, answer, and format output…";
    instrLbl.appendChild(instrTa);

    const rowBot = el("div", "jlib-optgrid");
    const skLbl = el("label", "jlib-lbl", "Preferred skills (comma-separated, optional)");
    const skIn = el("input", "jlib-in");
    skIn.value = existing && Array.isArray(existing.skills) ? existing.skills.join(", ") : "";
    skIn.placeholder = "e.g. codebase-review, debugging";
    skLbl.appendChild(skIn);

    const tlLbl = el("label", "jlib-lbl", "Allowed tools subset (comma-separated, optional)");
    const tlIn = el("input", "jlib-in");
    tlIn.value = existing && Array.isArray(existing.tools) ? existing.tools.join(", ") : "";
    tlIn.placeholder = "blank = normal tools";
    tlLbl.appendChild(tlIn);
    rowBot.append(skLbl, tlLbl);

    m.bd.append(rowTop, rowMid, descLbl, instrLbl, rowBot);
    const note = el("span", "jlib-note");
    m.ft.append(note, el("span", "jlib-sp"));
    if (existing) {
      const del = el("button", "jlib-btn dan", "Delete");
      del.type = "button";
      del.onclick = async () => {
        if (!window.confirm("Delete persona " + existing.name + "?")) return;
        try {
          await reqJson("/api/user/personas/" + encodeURIComponent(existing.name), { method: "DELETE" });
          m.close({ deleted: existing.name });
          if (o.onSaved) o.onSaved();
        } catch (err) { note.className = "jlib-note err"; note.textContent = err.message; }
      };
      m.ft.appendChild(del);
    }
    const cancel = el("button", "jlib-btn", "Cancel");
    cancel.type = "button"; cancel.onclick = () => m.close(null);
    const save = el("button", "jlib-btn pri", "Save persona");
    save.type = "button";
    save.onclick = async () => {
      const nm = slugify(nameIn.value);
      if (!nm) { note.className = "jlib-note err"; note.textContent = "Enter a valid slug"; nameIn.focus(); return; }
      save.disabled = true;
      try {
        await reqJson("/api/user/personas/" + encodeURIComponent(nm), {
          method: "PUT", headers: { "content-type": "application/json" },
          body: JSON.stringify({
            title: titleIn.value.trim() || nm,
            icon: iconIn.value.trim() || "✦",
            description: descIn.value.trim(),
            instructions: instrTa.value,
            model: modelIn.value.trim(),
            skills: skIn.value,
            tools: tlIn.value,
          }),
        });
        m.close({ saved: nm });
        if (o.onSaved) o.onSaved();
      } catch (err) { note.className = "jlib-note err"; note.textContent = err.message; save.disabled = false; }
    };
    m.ft.append(cancel, save);
    (existing ? titleIn : nameIn).focus();
  }

  function openMcpModal(opts) {
    const o = opts || {};
    const existing = o.server || null;
    const m = makeModal(existing ? ("Edit MCP server: " + existing.name) : "Add remote HTTP MCP server", "mcp", true);
    m.bd.appendChild(el("p", "jlib-sub",
      "Connect a remote HTTPS/HTTP streamable MCP server scoped to your account (public endpoints only; local stdio commands remain admin-only)."));
    const nameLbl = el("label", "jlib-lbl", "Name");
    const nameIn = el("input", "jlib-in");
    nameIn.value = existing ? existing.name : "";
    nameIn.placeholder = "e.g. docs-mcp";
    if (existing) nameIn.readOnly = true;
    nameLbl.appendChild(nameIn);

    const urlLbl = el("label", "jlib-lbl", "Streamable HTTP URL");
    const urlIn = el("input", "jlib-in");
    urlIn.value = existing ? (existing.url || "") : "";
    urlIn.placeholder = "https://mcp.example.com/mcp";
    urlLbl.appendChild(urlIn);

    const descLbl = el("label", "jlib-lbl", "Description (optional)");
    const descIn = el("input", "jlib-in");
    descIn.value = existing ? (existing.description || "") : "";
    descLbl.appendChild(descIn);

    m.bd.append(nameLbl, urlLbl, descLbl);
    const note = el("span", "jlib-note");
    m.ft.append(note, el("span", "jlib-sp"));
    if (existing) {
      const del = el("button", "jlib-btn dan", "Delete");
      del.type = "button";
      del.onclick = async () => {
        if (!window.confirm("Remove MCP server " + existing.name + "?")) return;
        try {
          await reqJson("/api/user/mcp/" + encodeURIComponent(existing.name), { method: "DELETE" });
          m.close({ deleted: existing.name });
          if (o.onSaved) o.onSaved();
        } catch (err) { note.className = "jlib-note err"; note.textContent = err.message; }
      };
      m.ft.appendChild(del);
    }
    const cancel = el("button", "jlib-btn", "Cancel");
    cancel.type = "button"; cancel.onclick = () => m.close(null);
    const save = el("button", "jlib-btn pri", "Save server");
    save.type = "button";
    save.onclick = async () => {
      const nm = slugify(nameIn.value);
      if (!nm) { note.className = "jlib-note err"; note.textContent = "Enter a valid name"; nameIn.focus(); return; }
      save.disabled = true;
      try {
        await reqJson("/api/user/mcp/" + encodeURIComponent(nm), {
          method: "PUT", headers: { "content-type": "application/json" },
          body: JSON.stringify({ url: urlIn.value.trim(), description: descIn.value.trim() }),
        });
        m.close({ saved: nm });
        if (o.onSaved) o.onSaved();
      } catch (err) { note.className = "jlib-note err"; note.textContent = err.message; save.disabled = false; }
    };
    m.ft.append(cancel, save);
    (existing ? urlIn : nameIn).focus();
  }

  window.JayLibrary = {
    openSkillModal,
    openChainModal,
    openRunChainModal,
    openProjectInstructionsModal,
    openPromptModal,
    openFillPromptModal,
    openPersonaModal,
    openMcpModal,
  };
})();
