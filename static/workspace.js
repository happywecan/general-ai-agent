"use strict";
// Projects, schedules, sharing and the preview panel. Uses the helpers in ui.js and app.js.
const CANVAS = /\.(html|md|svg|txt|csv|json|py|js|css|sql)$/i;
const when = ts => new Date(ts).toLocaleString("zh-TW", { month: "numeric", day: "numeric", weekday: "short", hour: "2-digit", minute: "2-digit", hour12: false });
const projectOf = id => state.projects.find(p => p.id === id);

// ---------- preview panel ----------
let canvas = null;
function closeCanvas() { canvas = null; document.body.classList.remove("canvas-open"); $("canvas-body").replaceChildren(); }
async function openCanvas(name, source = false) {
  if (canvas?.dirty && !confirm("還有沒儲存的修改，要放棄嗎？")) return;
  const cid = state.cid, { content } = await json(`/conversations/${cid}/files/${encodeURIComponent(name)}/content`);
  if (cid !== state.cid) return;
  canvas = { name, dirty: false };
  document.body.classList.add("canvas-open");
  $("canvas-name").textContent = name;
  $("canvas-download").href = fileUrl(name); $("canvas-download").download = name;
  const rendered = /\.(html|svg|md)$/i.test(name);
  $("canvas-mode").hidden = !rendered; $("canvas-mode").textContent = source ? "預覽" : "編輯原始碼";
  $("canvas-mode").onclick = guard(() => openCanvas(name, !source));
  $("canvas-save").hidden = true;
  if (rendered && !source) {
    if (/\.md$/i.test(name)) return $("canvas-body").replaceChildren(el("div", { className: "page" }, markdown(content)));
    // No allow-same-origin: the page cannot reach this app, its cookies or its storage.
    const frame = el("iframe", { title: name });
    frame.setAttribute("sandbox", "allow-scripts");
    frame.src = `${fileUrl(name)}/preview?t=${Date.now()}`;
    return $("canvas-body").replaceChildren(frame);
  }
  const input = el("textarea", { value: content, spellcheck: false, ariaLabel: name });
  input.oninput = () => { canvas.dirty = true; $("canvas-save").hidden = false; };
  $("canvas-save").onclick = guard(async () => {
    await api(`/conversations/${cid}/files/${encodeURIComponent(name)}/content`, "PUT", { content: input.value });
    canvas.dirty = false; await openCanvas(name, !rendered);
  });
  $("canvas-body").replaceChildren(input);
}

// ---------- deep research ----------
function setResearch(on) {
  state.research = on;
  $("research").replaceChildren(...on ? [el("button", { type: "button", className: "chip", ariaLabel: "關閉深入研究", onclick: () => setResearch(false) }, icon("search"), "深入研究", icon("x"))] : []);
}

// ---------- projects ----------
const newProject = guard(async () => {
  const name = prompt("專案名稱");
  if (!name?.trim()) return;
  const made = await json("/projects", "POST", { name: name.trim() });
  await loadConversations(); await openProject(made.id);
});
async function openProject(id) {
  reset();
  state.project = id; state.agent = null; renderComposer();
  history.replaceState(null, "", "#project=" + id);
  document.body.classList.remove("fresh");
  const seq = state.seq;
  await loadConversations();
  const refresh = async () => {
    const p = projectOf(id), files = await uploader("project_id=" + id, refresh)();
    if (seq !== state.seq || state.cid) return;
    const input = $("project-instructions")?.value ?? p.instructions;
    const text = el("textarea", { id: "project-instructions", rows: 5, maxLength: 8000, value: input, placeholder: "例如：這是客戶 A 的提案，語氣正式，金額一律用新台幣。" });
    const save = btn("儲存", guard(async () => { await api("/projects/" + id, "PUT", { name: p.name, instructions: text.value }); p.instructions = text.value; save.textContent = "已儲存"; setTimeout(() => save.textContent = "儲存", 1500); }), "solid");
    const chats = state.conversations.filter(c => c.project_id === id);
    $("messages").replaceChildren(el("div", { className: "msg project" }, el("div", { className: "row" }, el("h2", { className: "text", textContent: p.name }),
      btn("重新命名", guard(async () => { const name = prompt("專案名稱", p.name); if (name?.trim()) { await api("/projects/" + id, "PUT", { name: name.trim(), instructions: p.instructions }); await openProject(id); } })),
      btn("刪除", guard(async () => { if (confirm(`刪除專案「${p.name}」和它的文件？對話會保留。`)) { await api("/projects/" + id, "DELETE"); newConversation(); } }), "bad")),
      el("p", { className: "dim", textContent: "在下方輸入訊息，就會在這個專案開始新對話。這裡的指示和文件只用在這個專案。" }),
      el("label", { className: "field" }, "專案指示", text), el("div", { className: "actions" }, save), el("h4", { textContent: "專案文件" }), ...files.filter(Boolean), el("h4", { textContent: "對話" }),
      chats.length ? el("div", { className: "list" }, chats.map(c => el("button", { type: "button", className: "row", onclick: guard(() => openConversation(c.id)) }, el("span", { className: "text", textContent: c.title }), icon("chevron")))) : el("p", { className: "dim", textContent: "還沒有對話" })));
  };
  await refresh();
  $("messages").scrollTop = 0;
}

// ---------- schedules ----------
async function schedulesPane() {
  const list = await json("/schedules");
  const row = s => el("div", { className: "row" }, el("div", { className: "text" }, el("div", { textContent: s.title }),
      el("div", { className: "dim", textContent: `${REPEAT[s.repeat]} · ${s.enabled ? "下次 " + when(s.next_run) : "已停用"}${s.last_run ? " · 上次 " + when(s.last_run) : ""}` })),
    s.conversation_id ? btn("看結果", guard(async () => { $("settings").close(); await openConversation(s.conversation_id); })) : null,
    btn("立即執行", guard(async () => { const r = await json(`/schedules/${s.id}/run`, "POST"); $("settings").close(); await openConversation(r.conversation_id); })),
    btn(s.enabled ? "停用" : "啟用", guard(async () => { await api(`/schedules/${s.id}/enabled`, "POST", { enabled: !s.enabled }); await schedulesPane(); })),
    el("button", { type: "button", className: "icon-btn", ariaLabel: "刪除 " + s.title, onclick: guard(async () => { if (confirm(`刪除排程「${s.title}」？之前的結果會保留。`)) { await api("/schedules/" + s.id, "DELETE"); await schedulesPane(); } }) }, icon("trash")));
  pane(el("h2", { textContent: "排程" }), el("p", { className: "dim", textContent: "讓 AI 在指定時間自己執行，結果會出現在對話裡。這台電腦和服務要開著；關機時錯過的，開機後會補跑一次。也可以在對話中說「每天早上八點整理科技新聞」。" }),
    el("div", { className: "actions" }, btn("新增排程", guard(scheduleForm), "solid")), el("h4"), list.length ? el("div", { className: "list" }, list.map(row)) : null);
}
function scheduleForm() {
  const start = new Date(Date.now() + 864e5); start.setHours(8, 0, 0, 0);
  const local = new Date(start - start.getTimezoneOffset() * 6e4).toISOString().slice(0, 16);
  const [t, title] = field("名稱", { required: true, maxLength: 100, placeholder: "例如：早晨科技新聞" }), [w, first] = field("第一次執行", { type: "datetime-local", required: true, value: local });
  const [r, repeat] = choice("重複", Object.entries(REPEAT), "daily"), prompt = el("textarea", { rows: 5, required: true, minLength: 2, maxLength: 5000, placeholder: "要 AI 做什麼？寫完整一點，執行時它看不到其他對話。" });
  const form = el("form", {}, t, el("label", { className: "field" }, "內容", prompt), w, r, el("div", { className: "actions" }, el("button", { className: "btn solid", textContent: "建立" })));
  form.onsubmit = guard(async e => {
    e.preventDefault();
    await api("/schedules", "POST", { title: title.value, prompt: prompt.value, first_run: first.value, repeat: repeat.value, model: $("model").value, level: $("level").value, connectors: activeConnectors().map(c => c.id) });
    await schedulesPane();
  });
  pane(backTo(schedulesPane), el("h4"), el("h2", { textContent: "新增排程" }), form);
}

// ---------- share ----------
const shareDialog = guard(async () => {
  const cid = state.cid, { share, local_only } = await json(`/conversations/${cid}/share`), path = `/conversations/${cid}/share`;
  const url = share && `${location.origin}/share.html#${share.token}`, again = fn => guard(async () => { await fn(); await shareDialog(); });
  $("share-body").replaceChildren(...[
    el("p", { className: "dim", textContent: "分享的是目前內容的唯讀副本，之後的訊息不會出現。只包含文字和網頁來源，不含檔案、圖片、工具資料和知識庫出處。" }),
    local_only ? el("div", { className: "card ask", textContent: "目前網站只在這台電腦執行，所以連結別人打不開。要傳給別人請下載檔案；部署到公司主機後連結就能用。" }) : null,
    url ? el("div", { className: "copyline" }, el("code", { textContent: url }), copyButton(() => url)) : null,
    url ? el("p", { className: "dim", textContent: "最後更新 " + when(share.updated) }) : null,
    el("div", { className: "actions" }, btn(url ? "更新內容" : "建立連結", again(() => api(path, "POST")), "solid"), url ? btn("取消分享", again(() => api(path, "DELETE")), "bad") : null,
      el("a", { className: "btn", href: `/api/conversations/${cid}/export` }, "下載 Markdown"))].filter(Boolean));
  if (!$("share").open) $("share").showModal();
});

$("canvas-close").onclick = () => { if (!canvas?.dirty || confirm("還有沒儲存的修改，要放棄嗎？")) closeCanvas(); };
$("project-new").onclick = newProject;
$("share-open").onclick = shareDialog;
$("share-close").onclick = () => $("share").close();
$("move").onchange = guard(async () => { await api("/conversations/" + state.cid, "PATCH", { project_id: $("move").value || null }); state.project = $("move").value || null; await loadConversations(); });
// Scheduled runs add conversations while the page is open.
setInterval(() => { if (!document.hidden && !state.busy) loadConversations().catch(() => {}); }, 30_000);
