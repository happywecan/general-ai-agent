"use strict";
const $ = id => document.getElementById(id);
const LEVELS = { minimal: "極低", low: "低", medium: "中", high: "高" };
const TOOLS = { run_python: "執行 Python", generate_image: "生成圖片", save_memory: "寫入記憶", delete_memory: "刪除記憶",
  load_skill: "載入技能", create_skill: "建立技能", create_plugin: "建立外掛" };
const state = { cid: null, config: null, extensions: [], attachments: [], streaming: null, loadSeq: 0, stick: true };

// ---------- helpers ----------
// All text goes through textContent; only markdown uses innerHTML, after DOMPurify.
function el(tag, props = {}, ...children) {
  const node = Object.assign(document.createElement(tag), props);
  node.append(...children.filter(c => c != null));
  return node;
}
async function api(path, method = "GET", body) {
  const form = body instanceof FormData;
  const res = await fetch("/api" + path, { method, body: form ? body : body && JSON.stringify(body),
    headers: { "X-Agent-UI": "1", ...(body && !form ? { "Content-Type": "application/json" } : {}) } });
  if (!res.ok) {
    const detail = (await res.json().catch(() => ({}))).detail;
    throw new Error(typeof detail === "string" ? detail : `HTTP ${res.status}`);
  }
  return res;
}
const get = async (...a) => (await api(...a)).json();
const notice = text => { $("status").textContent = text; };
const guard = fn => async (...a) => { try { notice(""); await fn(...a); } catch (e) { notice(e.message); } };

// Remote images are dropped: they could leak chat content through their URL.
function markdown(text) {
  const node = el("div");
  node.innerHTML = DOMPurify.sanitize(marked.parse(text), { FORBID_TAGS: ["img", "style", "form", "input", "video", "audio"], FORBID_ATTR: ["style", "id"] });
  node.querySelectorAll("a").forEach(a => { a.target = "_blank"; a.rel = "noopener noreferrer"; });
  return node;
}

// ---------- rendering ----------
const fileUrl = name => `/api/conversations/${state.cid}/files/${encodeURIComponent(name)}`;
function fileView(name) {
  // The query defeats the browser cache when a later run overwrites the same file name.
  if (/\.(png|jpe?g|gif|webp)$/i.test(name))
    return el("a", { href: fileUrl(name), target: "_blank" }, el("img", { className: "media", src: `${fileUrl(name)}?t=${Date.now()}`, alt: name, onload: () => scroll() }));
  return el("a", { className: "file", href: fileUrl(name), download: name, textContent: "📄 " + name });
}
function toolView(b) {
  const label = TOOLS[b.name] || "外掛 " + b.name.replace(/^plugin_/, "");
  const box = el("div");
  const mark = b.running ? "⏳" : b.ok ? "✓" : "✗";
  const d = el("details", {}, el("summary", { textContent: `${mark} ${label}` }));
  const { code, ...rest } = b.args || {};
  if (code) d.append(el("pre", { textContent: code }));
  if (Object.keys(rest).length) d.append(el("pre", { textContent: JSON.stringify(rest, null, 2) }));
  if (b.result) {
    const r = b.result;
    const text = "stdout" in r
      ? [r.stdout, r.stderr && "[stderr]\n" + r.stderr, r.timed_out && "[逾時]"].filter(Boolean).join("\n") || "（沒有輸出）"
      : JSON.stringify(r, null, 2);
    d.append(el("pre", { textContent: text }));
  }
  box.append(d, ...(b.files || []).map(fileView));
  if (b.extension_id) box.append(extensionCard(b.extension_id));
  return box;
}
function extensionCard(id) {
  const card = el("div", { className: "card" });
  card.dataset.ext = id;
  fillExtension(card);
  return card;
}
function fillExtension(card) {
  const e = state.extensions.find(x => x.id === card.dataset.ext);
  card.replaceChildren();
  card.classList.toggle("draft", e?.status === "draft");
  if (!e) { card.append(el("span", { className: "meta", textContent: "（已刪除）" })); return; }
  const status = { draft: "等待你核准", enabled: "已啟用", disabled: "已停用" }[e.status];
  const kind = e.kind === "skill" ? "技能" : e.spec.runtime === "http" ? "外掛 · 會連外 HTTP" : "外掛 · 沙盒 Python";
  const act = guard(async (path, method, body) => { await api(path, method, body); await loadExtensions(); });
  const button = (text, cls, fn) => el("button", { type: "button", textContent: text, className: cls, onclick: fn });
  const set = s => () => act(`/extensions/${e.id}/status`, "POST", { status: s });
  const details = el("details", { open: e.status === "draft" }, el("summary", { textContent: "內容" }),
    el("pre", { textContent: e.kind === "skill" ? e.spec.instructions : e.spec.source }));
  if (e.kind === "plugin") details.append(el("pre", { textContent: JSON.stringify(e.spec.parameters, null, 2) }));
  card.append(el("h3", { textContent: e.name }), el("div", { className: "meta", textContent: `${kind} · ${status}` }),
    el("p", { textContent: e.description }), details,
    el("div", { className: "actions" },
      e.status === "enabled" ? button("停用", "", set("disabled")) : button(e.status === "draft" ? "核准並啟用" : "啟用", "primary", set("enabled")),
      button(e.status === "draft" ? "拒絕" : "刪除", "danger", () => act(`/extensions/${e.id}`, "DELETE"))));
}
function usageView(b) {
  const cached = b.cached ? `（快取 ${b.cached.toLocaleString()}）` : "";
  return el("div", { className: "usage", textContent: `${b.model} · 輸入 ${b.input.toLocaleString()}${cached} · 輸出 ${b.output.toLocaleString()} tokens · 約 $${b.cost.toFixed(5)}` });
}
function blockView(b) {
  if (b.type === "text") return markdown(b.text);
  if (b.type === "thought") return el("details", {}, el("summary", { textContent: "思考過程" }), el("div", { className: "thought", textContent: b.text }));
  if (b.type === "tool") return toolView(b);
  if (b.type === "usage") return usageView(b);
  return el("p", { className: "danger", textContent: b.message || "" });
}
function userView(m) {
  const text = m.blocks[0]?.text;
  return el("div", { className: "msg user" }, text ? el("div", { className: "bubble", textContent: text }) : null, ...(m.files || []).map(fileView));
}
function emptyView() {
  const examples = ["建立一個技能：幫我把會議記錄整理成待辦清單", "建立一個外掛：計算 BMI 並給出分級", "用 Python 畫出 sin 和 cos 的圖", "畫一隻在台北街頭喝珍奶的柴犬"];
  return el("div", { className: "empty" }, el("h1", { textContent: "今天想做什麼？" }),
    el("div", { className: "examples" }, ...examples.map(t => el("button", { type: "button", textContent: t, onclick: () => { $("input").value = t; $("input").focus(); } }))));
}
function scroll(force) {
  if (force) state.stick = true;
  if (state.stick) $("messages").scrollTop = $("messages").scrollHeight;
}

// ---------- data ----------
async function loadExtensions() {
  state.extensions = await get("/extensions");
  const drafts = state.extensions.filter(e => e.status === "draft").length;
  $("draft-count").textContent = drafts;
  $("draft-count").hidden = !drafts;
  document.querySelectorAll("[data-ext]").forEach(fillExtension);
}
async function loadConversations() {
  const list = await get("/conversations");
  $("conversations").replaceChildren(...list.map(c => el("div", { className: "conv" + (c.id === state.cid ? " active" : "") },
    el("button", { className: "title", textContent: c.title, title: c.title, onclick: guard(() => openConversation(c.id)) }),
    el("button", { className: "del", textContent: "✕", ariaLabel: "刪除 " + c.title, onclick: guard(async () => {
      if (!confirm(`刪除「${c.title}」和它的檔案？`)) return;
      await api("/conversations/" + c.id, "DELETE");
      if (c.id === state.cid) newConversation();
      await loadConversations();
    }) }))));
}
function newConversation() {
  state.loadSeq++;
  state.cid = null; state.streaming = null;
  setAttachments([]);
  location.hash = "";
  $("messages").replaceChildren(emptyView());
  setBusy(false);
  loadConversations().catch(e => notice(e.message));
  $("input").focus();
}
async function openConversation(cid, keepDraft) {
  const seq = ++state.loadSeq;
  const c = await get("/conversations/" + cid);
  if (seq !== state.loadSeq) return;
  if (!keepDraft && cid !== state.cid) setAttachments([]);
  state.cid = cid; state.streaming = null;
  location.hash = cid;
  const nodes = [];
  let turn = null;
  for (const m of c.messages) {
    if (m.role === "user") { nodes.push(userView(m)); turn = null; continue; }
    if (!turn) nodes.push(turn = el("div", { className: "msg" }));
    turn.append(...m.blocks.map(blockView));
  }
  $("messages").replaceChildren(...(nodes.length ? nodes : [emptyView()]));
  setBusy(c.running);
  scroll(true);
  await loadConversations();
  // Reopened while the agent is still working in the background: poll until it finishes.
  if (c.running) setTimeout(() => { if (seq === state.loadSeq) openConversation(cid, true).catch(e => notice(e.message)); }, 1500);
}
function setBusy(busy) {
  state.busy = busy;
  $("send").textContent = busy ? "停止" : "送出";
}
function setAttachments(list) {
  state.attachments = list;
  $("attachments").replaceChildren(...list.map(n => el("button", { type: "button", className: "file", textContent: `${n} ✕`, onclick: () => setAttachments(state.attachments.filter(x => x !== n)) })));
}
async function ensureConversation() {
  if (!state.cid) { state.cid = (await get("/conversations", "POST")).id; location.hash = state.cid; }
  return state.cid;
}

// ---------- chat ----------
async function send() {
  const text = $("input").value.trim();
  if (!text && !state.attachments.length) return;
  setBusy(true);
  const cid = await ensureConversation();
  const attachments = state.attachments;
  let res;
  try {
    res = await api(`/conversations/${cid}/chat`, "POST", { text, attachments, model: $("model").value, level: $("level").value });
  } catch (e) { setBusy(false); throw e; }
  $("input").value = ""; resize();
  setAttachments([]);
  document.querySelector(".empty")?.remove();
  const turn = el("div", { className: "msg" });
  const wait = el("div", { className: "meta", textContent: "思考中…" });
  turn.append(wait);
  $("messages").append(userView({ blocks: [{ text }], files: attachments }), turn);
  scroll(true);
  const token = state.streaming = {};
  loadConversations().catch(() => {});

  let block = null, view = null, pending = false;
  const paint = () => {
    pending = false;
    if (!block) return;
    const open = view.open;
    const next = blockView(block);
    if (open) next.open = true;
    view.replaceWith(next); view = next;
    scroll();
  };
  const start = b => { if (pending) paint(); block = b; view = blockView(b); wait.before(view); scroll(); };
  const handle = async ev => {
    if (ev.type === "text" || ev.type === "thought") {
      if (block?.type === ev.type) { block.text += ev.text; if (!pending) { pending = true; requestAnimationFrame(paint); } }
      else start({ ...ev });
    } else if (ev.type === "tool_start") start({ ...ev, type: "tool", running: true });
    else if (ev.type === "tool_end") {
      if (ev.extension_id) await loadExtensions();
      block = { ...ev, type: "tool" }; paint(); block = null;
    } else if (ev.type === "usage" || ev.type === "error") { start(ev); block = null; }
  };
  try {
    const reader = res.body.pipeThrough(new TextDecoderStream()).getReader();
    let buffer = "";
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += value;
      const events = buffer.split("\n\n");
      buffer = events.pop();
      for (const e of events) if (state.streaming === token) await handle(JSON.parse(e.slice(6)));
    }
  } finally {
    if (state.streaming === token) { if (pending) paint(); wait.remove(); state.streaming = null; setBusy(false); }
  }
}
const submit = guard(async () => {
  if (state.busy) { if (state.cid) await api(`/conversations/${state.cid}/stop`, "POST"); return; }
  await send();
});
function resize() { const i = $("input"); i.style.height = "auto"; i.style.height = i.scrollHeight + "px"; }

// ---------- dialogs ----------
function dialog(title, ...nodes) {
  $("dialog-title").textContent = title;
  $("dialog-body").replaceChildren(...nodes);
  if (!$("dialog").open) $("dialog").showModal();
}
const openExtensions = guard(async () => {
  await loadExtensions();
  const hint = el("p", { className: "meta", textContent: "技能是給 AI 的做事方法；外掛是 AI 可以呼叫的新工具。直接在對話裡描述你要的，AI 會寫好草稿，由你核准後才會生效。" });
  const ask = (label, text) => el("button", { type: "button", textContent: label, onclick: () => { $("dialog").close(); $("input").value = text; $("input").focus(); } });
  dialog("技能與外掛", hint, el("div", { className: "actions" }, ask("用對話建立技能", "建立一個技能："), ask("用對話建立外掛", "建立一個外掛：")), ...state.extensions.map(e => extensionCard(e.id)));
});
const openMemories = guard(async () => {
  const list = await get("/memories");
  dialog("記憶", el("p", { className: "meta", textContent: "這些內容會帶進每一個對話。" }),
    ...(list.length ? list.map(m => el("div", { className: "card" }, el("div", { textContent: m.text }),
      el("div", { className: "actions" }, el("button", { className: "danger", textContent: "刪除", onclick: guard(async () => { await api("/memories/" + m.id, "DELETE"); await openMemories(); }) })))) : [el("p", { textContent: "還沒有記憶。試試說「記住我喜歡簡短的回答」。" })]));
});

// ---------- start ----------
function fillLevels() {
  const levels = state.config.models[$("model").value].levels;
  const want = localStorage.level || "low";
  $("level").replaceChildren(...levels.map(l => el("option", { value: l, textContent: LEVELS[l] || l })));
  $("level").value = levels.includes(want) ? want : levels[0];
}
const init = guard(async () => {
  state.config = await get("/config");
  $("model").replaceChildren(...Object.entries(state.config.models).map(([id, m]) => el("option", { value: id, textContent: m.label })));
  $("model").value = state.config.models[localStorage.model] ? localStorage.model : state.config.default_model;
  fillLevels();
  await loadExtensions();
  const cid = location.hash.slice(1);
  if (cid) await openConversation(cid).catch(newConversation); else newConversation();
  if (!state.config.has_key) notice("找不到 GEMINI_API_KEY，請檢查 .env");
  else if (!state.config.sandbox) notice("沙盒未就緒，無法執行程式碼");
});
$("model").onchange = () => { localStorage.model = $("model").value; fillLevels(); };
$("level").onchange = () => { localStorage.level = $("level").value; };
// Follow new output only while the user is at the bottom.
$("messages").onscroll = () => { const m = $("messages"); state.stick = m.scrollHeight - m.scrollTop - m.clientHeight < 80; };
$("new").onclick = newConversation;
$("open-ext").onclick = openExtensions;
$("open-mem").onclick = openMemories;
$("dialog-close").onclick = () => $("dialog").close();
$("menu").onclick = () => document.body.classList.toggle("collapsed");
$("composer").onsubmit = e => { e.preventDefault(); submit(); };
$("input").oninput = resize;
$("input").onkeydown = e => { if (e.key === "Enter" && !e.shiftKey && !e.isComposing && e.keyCode !== 229) { e.preventDefault(); if (!state.busy) submit(); } };
$("attach").onclick = () => $("file").click();
$("file").onchange = guard(async () => {
  const cid = await ensureConversation();
  try {
    for (const f of $("file").files) {
      const form = new FormData(); form.append("file", f);
      const { name } = await get(`/conversations/${cid}/files`, "POST", form);
      if (state.cid === cid) setAttachments([...state.attachments, name]);
    }
  } finally { $("file").value = ""; }
});
if (innerWidth < 700) document.body.classList.add("collapsed");
init();
