"use strict";
const $ = id => document.getElementById(id);
const LEVELS = { minimal: "思考：極低", low: "思考：低", medium: "思考：中", high: "思考：高" };
const TOOLS = { run_python: ["執行 Python", "code"], generate_image: ["生成圖片", "image"], save_memory: ["更新記憶", "memory"],
  delete_memory: ["刪除記憶", "memory"], load_skill: ["載入技能", "book"], create_skill: ["建立技能", "book"], create_plugin: ["建立外掛", "plug"],
  web_search: ["搜尋網路", "globe"], read_url: ["讀取網頁", "globe"], search_knowledge: ["搜尋知識庫", "db"] };
const state = { cid: null, config: null, extensions: [], connectors: null, conversations: [], attachments: [],
  streaming: null, seq: 0, sources: {}, stick: true, busy: false, snapshot: "", off: new Set(JSON.parse(localStorage.off || "[]")) };

// ---------- helpers ----------
// Everything goes through textContent. Only markdown uses innerHTML, after DOMPurify.
function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(props)) if (v != null) k in node ? node[k] = v : node.setAttribute(k, v);
  node.append(...children.flat().filter(c => c != null && c !== false));
  return node;
}
function icon(name, cls) {
  const s = document.createElementNS("http://www.w3.org/2000/svg", "svg"), u = document.createElementNS("http://www.w3.org/2000/svg", "use");
  u.setAttribute("href", "#i-" + name);
  if (cls) s.setAttribute("class", cls);
  s.setAttribute("aria-hidden", "true");
  s.append(u);
  return s;
}
const btn = (text, onclick, cls = "") => el("button", { type: "button", className: "btn " + cls, textContent: text, onclick });
const logo = (c, small) => el("span", { className: "logo" + (small ? " small" : "") }, c.icon ? el("img", { src: `icons/${c.icon}.svg`, alt: "" }) : c.name[0].toUpperCase());

async function api(path, method = "GET", body) {
  const form = body instanceof FormData;
  const res = await fetch("/api" + path, { method, body: form ? body : body && JSON.stringify(body),
    headers: { "X-Agent-UI": "1", ...(body && !form ? { "Content-Type": "application/json" } : {}) } });
  if (!res.ok) {
    const detail = (await res.json().catch(() => ({}))).detail;
    throw new Error(typeof detail === "string" ? detail : `發生錯誤（HTTP ${res.status}）`);
  }
  return res;
}
const json = async (...a) => (await api(...a)).json();
function notice(text) { $("status").textContent = text; $("settings-error").textContent = text; }
const guard = fn => async (...a) => { try { notice(""); await fn(...a); } catch (e) { notice(e.message); } };

function copyButton(getText) {
  const b = el("button", { type: "button", className: "icon-btn", ariaLabel: "複製" }, icon("copy"));
  b.onclick = guard(async () => { await navigator.clipboard.writeText(getText()); b.replaceChildren(icon("check")); setTimeout(() => b.replaceChildren(icon("copy")), 1200); });
  return b;
}
// Remote images are dropped: their URL could carry chat content to another server.
function markdown(text) {
  const node = el("div", { className: "md" });
  node.innerHTML = DOMPurify.sanitize(marked.parse(text), { FORBID_TAGS: ["img", "style", "form", "input", "video", "audio"], FORBID_ATTR: ["style", "id", "class"] });
  node.querySelectorAll("a").forEach(a => { a.target = "_blank"; a.rel = "noopener noreferrer"; });
  node.querySelectorAll("pre").forEach(p => { const box = el("div", { className: "codebox" }); p.replaceWith(box); box.append(p, copyButton(() => p.textContent)); });
  cite(node);
  return node;
}
// Turns [W1] / [K12] into links, only for sources a tool really returned.
function cite(node) {
  const walker = document.createTreeWalker(node, NodeFilter.SHOW_TEXT), texts = [];
  while (walker.nextNode()) if (!walker.currentNode.parentElement.closest("code, a")) texts.push(walker.currentNode);
  for (const t of texts) {
    const parts = t.data.split(/\[((?:[WK]\d+)(?:\s*,\s*[WK]\d+)*)\]/);
    if (parts.length < 3) continue;
    t.replaceWith(...parts.flatMap((p, i) => i % 2 ? p.split(/\s*,\s*/).map(r => state.sources[r] ? sourceLink(state.sources[r], "cite") : "") : [p]));
  }
}
function sourceLink(s, cls) {
  const label = s.title + (s.page ? ` 第 ${s.page} 頁` : "");
  if (/^https:\/\//.test(s.url || "")) return el("a", { className: cls || "", href: s.url, target: "_blank", rel: "noopener noreferrer", title: label, textContent: label });
  return el("button", { type: "button", className: cls || "", title: label, textContent: label, onclick: () => { $("source-title").textContent = label; $("source-text").textContent = s.text || ""; $("source").showModal(); } });
}
const remember = b => { for (const s of b.sources || []) state.sources[s.ref] = s; };

// ---------- messages ----------
const fileUrl = name => `/api/conversations/${state.cid}/files/${encodeURIComponent(name)}`;
function fileView(name) {
  // The query defeats the browser cache when a later run overwrites the same file name.
  if (/\.(png|jpe?g|gif|webp)$/i.test(name))
    return el("a", { href: fileUrl(name), target: "_blank" }, el("img", { className: "media", src: `${fileUrl(name)}?t=${Date.now()}`, alt: name, onload: () => scroll() }));
  return el("a", { className: "file", href: fileUrl(name), download: name }, icon("file"), name);
}
function step(lead, label, body, cls = "") {
  return el("details", { className: "step" }, el("summary", { className: cls }, lead, el("span", { textContent: label }), icon("chevron", "chev")), el("div", { className: "step-body" }, body));
}
const pre = value => el("pre", { textContent: typeof value === "string" ? value : JSON.stringify(value, null, 2) });
function toolView(b) {
  remember(b);
  const [name, glyph] = b.connector ? [`${b.connector.name} · ${b.connector.title}`] : TOOLS[b.name] || ["外掛 · " + b.name.replace(/^plugin_/, ""), "plug"];
  const body = [], { code, ...rest } = b.args || {};
  if (code) body.push(pre(code));
  if (Object.keys(rest).length) body.push(pre(rest));
  if (b.sources?.length) {
    if (b.result.summary) body.push(markdown(b.result.summary));
    body.push(el("div", { className: "sources" }, b.sources.map(s => sourceLink(s))));
    if (b.queries?.length) body.push(el("div", { className: "dim" }, "Google 搜尋：", b.queries.map(q => el("a", { href: "https://www.google.com/search?q=" + encodeURIComponent(q), target: "_blank", rel: "noopener noreferrer", textContent: q + " " }))));
  } else if (b.result) {
    const r = b.result;
    if ("stdout" in r) body.push(pre([r.stdout, r.stderr && "[stderr]\n" + r.stderr, r.timed_out && "[逾時]"].filter(Boolean).join("\n") || "（沒有輸出）"));
    else body.push(pre(typeof r.content === "string" ? r.content : r));
  }
  const suffix = b.running ? "…" : b.declined ? "（已拒絕）" : b.ok ? "" : "（失敗）";
  const cls = b.running ? "running" : b.ok || b.declined ? "" : "failed";
  return el("div", {}, step(b.connector ? logo(b.connector, true) : icon(glyph), name + suffix, body, cls),
    (b.files || []).map(fileView), b.extension_id ? extensionCard(b.extension_id) : null);
}
function traceLink(id) {
  if (!id || !state.config.grafana) return null;
  const pane = { a: { datasource: "tempo", queries: [{ refId: "A", datasource: { type: "tempo", uid: "tempo" }, queryType: "traceql", query: id }], range: { from: "now-7d", to: "now" } } };
  return el("a", { href: `${state.config.grafana}/explore?schemaVersion=1&orgId=1&panes=${encodeURIComponent(JSON.stringify(pane))}`, target: "_blank", rel: "noopener", textContent: "執行紀錄" });
}
function usageView(b) {
  const cached = b.cached ? `，快取 ${Math.round(b.cached / b.input * 100)}%` : "";
  return el("div", { className: "usage" }, `${b.model} · 輸入 ${b.input.toLocaleString()}${cached} · 輸出 ${b.output.toLocaleString()} · $${b.cost.toFixed(4)}`, traceLink(b.trace_id));
}
function blockView(b) {
  if (b.type === "text") return markdown(b.text);
  if (b.type === "thought") return step(icon("memory"), "思考過程", el("div", { className: "thought", textContent: b.text }));
  if (b.type === "tool") return toolView(b);
  if (b.type === "usage") return usageView(b);
  return el("p", { className: "error" }, b.message || "", el("span", { className: "usage" }, traceLink(b.trace_id)));
}
function userView(m) {
  const text = m.blocks[0]?.text;
  return el("div", { className: "msg user" }, (m.files || []).map(fileView), text ? el("div", { className: "bubble", textContent: text }) : null);
}
function scroll(force) {
  if (force) state.stick = true;
  if (state.stick) $("messages").scrollTop = $("messages").scrollHeight;
}

// ---------- approvals ----------
function approvalView(a) {
  const cid = state.cid, fields = {};
  const card = el("div", { className: "card ask", role: "group", ariaLabel: "需要你確認" });
  card.dataset.approval = a.id;
  const decide = decision => guard(async () => {
    card.querySelectorAll("button").forEach(b => b.disabled = true);
    const content = Object.fromEntries(Object.entries(fields).map(([k, f]) => [k, f.type === "checkbox" ? f.checked : f.dataset.number ? Number(f.value) : f.value]).filter(([, v]) => v !== ""));
    try { await api(`/conversations/${cid}/approvals/${a.id}`, "POST", { decision, content }); card.remove(); }
    finally { card.querySelectorAll("button").forEach(b => b.disabled = false); }
  });
  const who = a.connector ? a.connector.name : "外掛";
  const head = a.reason === "new_url" ? "要開啟這個網址嗎？" : a.message ? `${who} 需要你確認` : a.reason ? `外掛 ${a.name} 要連到外部網站` : `允許 ${who} 執行「${a.connector.title}」？`;
  const note = a.reason === "new_url" ? "這個網址是 AI 自己產生的，不是你提供或搜尋到的。請確認裡面沒有夾帶你的資料。" : a.message || (a.reason ? "這個對話已讀取過你的私人資料，下面的內容會送到外部網站。" : a.read_only ? "讀取資料，不會更改內容。" : "這個動作可能會更改你的資料。");
  card.append(el("div", { className: "row" }, a.connector ? logo(a.connector) : icon("shield"), el("div", { className: "text" }, el("h3", { textContent: head }), el("div", { className: "dim", textContent: note }))));
  if (a.args) card.append(el("div", { className: "actions" }), pre(a.args));
  for (const [key, s] of Object.entries(a.schema?.properties || {})) {
    const label = s.title || key;
    const input = s.enum ? el("select", {}, s.enum.map(v => el("option", { value: v, textContent: v })))
      : el("input", { type: s.type === "boolean" ? "checkbox" : /number|integer/.test(s.type) ? "number" : "text" });
    if (/number|integer/.test(s.type)) input.dataset.number = "1";
    if (s.default != null) s.type === "boolean" ? input.checked = s.default : input.value = s.default;
    fields[key] = input;
    card.append(el("label", { className: "field" }, s.type === "boolean" ? [input, label] : [label, input]));
  }
  card.append(el("div", { className: "actions" }, btn(a.message ? "同意" : "允許這次", decide("once"), "solid"), a.can_always ? btn("一律允許", decide("always")) : null, btn("拒絕", decide("deny"))));
  return card;
}

// ---------- conversations ----------
function groupOf(ts) {
  const today = new Date().setHours(0, 0, 0, 0) / 1000;
  return ts >= today ? "今天" : ts >= today - 86400 ? "昨天" : ts >= today - 7 * 86400 ? "過去 7 天" : "更早";
}
function renderConversations() {
  const q = $("filter").value.trim().toLowerCase(), nodes = [];
  let last = "";
  for (const c of state.conversations.filter(c => c.title.toLowerCase().includes(q))) {
    const g = groupOf(Date.parse(c.updated) / 1000);
    if (g !== last) nodes.push(el("div", { className: "group", textContent: last = g }));
    nodes.push(el("div", { className: "conv" + (c.id === state.cid ? " active" : "") },
      el("button", { className: "open", textContent: c.title, title: c.title, onclick: guard(() => { closeSidebarOnMobile(); return openConversation(c.id); }) }),
      el("button", { className: "icon-btn", ariaLabel: "刪除 " + c.title, onclick: guard(async () => {
        if (!confirm(`刪除「${c.title}」和它的檔案？`)) return;
        await api("/conversations/" + c.id, "DELETE");
        if (c.id === state.cid) newConversation(); else await loadConversations();
      }) }, icon("trash"))));
  }
  $("conversations").replaceChildren(...nodes);
  $("title").textContent = state.conversations.find(c => c.id === state.cid)?.title || "";
}
async function loadConversations() { state.conversations = await json("/conversations"); renderConversations(); }
const closeSidebarOnMobile = () => { if (innerWidth <= 760) document.body.classList.add("collapsed"); };
function newConversation() {
  state.seq++; state.cid = null; state.streaming = null; state.snapshot = ""; state.sources = {};
  setAttachments([]); setBusy(false);
  history.replaceState(null, "", "/");
  document.body.classList.add("fresh");
  $("messages").replaceChildren(el("div", { className: "hello" }, el("h2", { textContent: "今天想完成什麼？" })));
  loadConversations().catch(e => notice(e.message));
  $("input").focus();
}
async function openConversation(cid, polling) {
  const seq = polling ? state.seq : ++state.seq;
  const c = await json("/conversations/" + cid);
  if (seq !== state.seq) return;
  if (!polling && cid !== state.cid) setAttachments([]);
  if (cid !== state.cid) state.sources = {};
  state.cid = cid; state.streaming = null;
  history.replaceState(null, "", "#" + cid);
  const snapshot = JSON.stringify([c.messages, c.approvals, c.running]);
  if (!polling || snapshot !== state.snapshot) {  // re-render only on change, so half-filled forms survive polling
    state.snapshot = snapshot;
    const nodes = [];
    let turn = null;
    const open = () => turn || (nodes.push(turn = el("div", { className: "msg" })), turn);
    for (const m of c.messages) {
      if (m.role === "user") { nodes.push(userView(m)); turn = null; } else open().append(...m.blocks.map(blockView));
    }
    if (c.running) open().append(...c.approvals.map(approvalView), el("div", { className: "dim running", textContent: c.approvals.length ? "等待你的決定" : "處理中…" }));
    document.body.classList.toggle("fresh", !nodes.length);
    $("messages").replaceChildren(...nodes);
    setBusy(c.running);
    scroll(!polling);
    await loadConversations();
  }
  if (c.running) setTimeout(() => { if (seq === state.seq) openConversation(cid, true).catch(e => notice(e.message)); }, 1500);
}
function setBusy(busy) {
  state.busy = busy;
  $("send").replaceChildren(icon(busy ? "stop" : "send"));
  $("send").ariaLabel = busy ? "停止" : "送出";
}
function setAttachments(list) {
  state.attachments = list;
  $("attachments").replaceChildren(...list.map(n => el("button", { type: "button", className: "file", ariaLabel: "移除 " + n, onclick: () => setAttachments(state.attachments.filter(x => x !== n)) }, icon("file"), n, icon("x"))));
}
async function ensureConversation() {
  if (!state.cid) { state.cid = (await json("/conversations", "POST")).id; history.replaceState(null, "", "#" + state.cid); }
  return state.cid;
}

// ---------- chat ----------
async function send() {
  const text = $("input").value.trim();
  if (!text && !state.attachments.length) return;
  setBusy(true);
  let res, cid;
  const files = state.attachments;
  try {
    cid = await ensureConversation();
    res = await api(`/conversations/${cid}/chat`, "POST", { text, attachments: files, model: $("model").value, level: $("level").value, connectors: activeConnectors().map(c => c.id) });
  } catch (e) { setBusy(false); throw e; }
  $("input").value = ""; resize(); setAttachments([]);
  if (document.body.classList.contains("fresh")) { document.body.classList.remove("fresh"); $("messages").replaceChildren(); }
  const turn = el("div", { className: "msg" }), wait = el("div", { className: "dim running", textContent: "思考中…" });
  turn.append(wait);
  $("messages").append(userView({ blocks: [{ text }], files }), turn);
  scroll(true);
  const token = state.streaming = {};
  loadConversations().catch(() => {});

  let block = null, view = null, pending = false;
  const paint = () => {
    pending = false;
    if (!block) return;
    const next = blockView(block), was = view.matches("details") ? view : view.querySelector("details");
    if (was?.open) (next.matches("details") ? next : next.querySelector("details")).open = true;
    view.replaceWith(next); view = next; scroll();
  };
  const start = b => { if (pending) paint(); block = b; view = blockView(b); wait.before(view); scroll(); };
  const handle = async ev => {
    if (ev.type === "text" || ev.type === "thought") {
      if (block?.type === ev.type) { block.text += ev.text; if (!pending) { pending = true; requestAnimationFrame(paint); } } else start({ ...ev });
    } else if (ev.type === "tool_start") start({ ...ev, type: "tool", running: true });
    else if (ev.type === "tool_end") { if (ev.extension_id) await loadExtensions(); block = { ...ev, type: "tool" }; paint(); block = null; }
    else if (ev.type === "approval") { wait.hidden = true; wait.before(approvalView(ev)); scroll(); }
    else if (ev.type === "approval_done") { wait.hidden = false; document.querySelector(`[data-approval="${ev.id}"]`)?.remove(); }
    else if (ev.type === "usage" || ev.type === "error") { start(ev); block = null; }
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
    if (state.streaming === token) { if (pending) paint(); wait.remove(); turn.querySelectorAll("[data-approval]").forEach(n => n.remove()); state.streaming = null; setBusy(false); }
  }
}
const submit = guard(async () => { if (state.busy) { if (state.cid) await api(`/conversations/${state.cid}/stop`, "POST"); } else await send(); });
function resize() { const i = $("input"); i.style.height = "auto"; i.style.height = i.scrollHeight + "px"; }

// ---------- composer menu ----------
const usable = () => (state.connectors?.connected || []).filter(c => c.status === "connected");
const activeConnectors = () => usable().filter(c => !state.off.has(c.id));
function renderComposer() {
  $("active-connectors").replaceChildren(...activeConnectors().map(c => el("span", { title: c.name + " 已開啟" }, logo(c, true))));
}
function toggleMenu(open = $("plus-menu").hidden) {
  $("plus-menu").hidden = !open;
  $("plus").setAttribute("aria-expanded", open);
  if (!open) return;
  $("plus-menu").replaceChildren(
    el("button", { type: "button", className: "nav", onclick: () => { toggleMenu(false); $("file").click(); } }, icon("clip"), "上傳檔案"), el("hr"),
    ...usable().map(c => el("label", { className: "nav toggle" }, logo(c, true), c.name, el("input", { type: "checkbox", role: "switch", checked: !state.off.has(c.id), onchange: e => {
      e.target.checked ? state.off.delete(c.id) : state.off.add(c.id);
      localStorage.off = JSON.stringify([...state.off]); renderComposer();
    } }))),
    el("button", { type: "button", className: "nav", onclick: () => { toggleMenu(false); openSettings("connectors"); } }, icon("plug"), usable().length ? "管理連接器" : "連接 GitHub、Google Drive…"));
}

// ---------- settings ----------
const PANES = { connectors: connectorsPane, knowledge: knowledgePane, extensions: extensionsPane, memory: memoryPane };
const openSettings = guard(async tab => {
  document.querySelectorAll(".tabs button").forEach(b => b.classList.toggle("active", b.dataset.tab === tab));
  if (!$("settings").open) $("settings").showModal();
  closeSidebarOnMobile();
  await PANES[tab]();
});
const pane = (...nodes) => { $("pane").replaceChildren(...nodes.flat().filter(Boolean)); document.querySelector(".pane").scrollTop = 0; };
const backTo = fn => el("button", { type: "button", className: "btn", onclick: guard(fn) }, icon("back"), "返回");
const statusPill = c => el("span", { className: "pill " + (c.status === "connected" ? "ok" : "warn"), textContent: c.status === "connected" ? "已連接" : "需要授權" });

async function loadConnectors() { state.connectors = await json("/connectors"); renderComposer(); }
async function connectorsPane() {
  await loadConnectors();
  const { catalog, connected, ready } = state.connectors, have = new Set(connected.map(c => c.catalog));
  pane(el("h2", { textContent: "連接器" }), el("p", { className: "dim", textContent: "透過 MCP 開放標準，讓 AI 使用你在其他服務的資料。會更改資料的動作預設都會先問你。" }),
    ready ? null : el("div", { className: "card ask", textContent: "尚未設定 SECRET_KEY，暫時只能使用不需登入的連接器。設定方式見 README。" }),
    connected.length ? [el("h4", { textContent: "已加入" }), el("div", { className: "list" }, connected.map(c => el("button", { type: "button", className: "row", onclick: guard(() => connectorDetail(c)) },
      logo(c), el("span", { className: "text" }, el("div", { textContent: c.name }), el("div", { className: "dim", textContent: `${c.tools.length} 個工具` })), statusPill(c), icon("chevron"))))] : null,
    el("h4", { textContent: "目錄" }), el("div", { className: "grid" }, catalog.filter(c => !have.has(c.id)).map(c => el("div", { className: "card" },
      el("div", { className: "row" }, logo(c), el("div", { className: "text" }, el("h3", { textContent: c.name }), el("div", { className: "dim", textContent: c.publisher })), btn("連接", guard(() => connectForm(c)))),
      el("p", { className: "dim", textContent: c.description })))),
    el("div", { className: "actions" }, btn("加入自訂 MCP server", guard(() => connectForm(null)))));
}
const field = (label, props) => { const input = el("input", { autocomplete: "off", ...props }); return [el("label", { className: "field" }, label, input), input]; };
const choice = (label, options, value) => { const s = el("select", {}, options.map(([v, t]) => el("option", { value: v, textContent: t }))); if (value) s.value = value; return [el("label", { className: "field" }, label, s), s]; };
async function connectForm(c, auth) {
  const labels = { token: "存取權杖（token）", oauth: "OAuth 登入", oauth_auto: "OAuth 登入（自動註冊）", none: "不需登入" };
  const methods = c ? c.auth : ["oauth_auto", "none", "token"];
  auth = auth || methods[0];
  const nodes = [], inputs = {};
  const add = (key, [node, input]) => { nodes.push(node); inputs[key] = input; };
  if (!c) {
    nodes.push(el("div", { className: "card ask", textContent: "只加入你信任的 server。它會收到 AI 傳給它的內容，也能把文字送進對話。所有工具預設都會先問你。" }));
    add("name", field("名稱", { placeholder: "例如：公司內部工具" })); add("url", field("MCP server 網址", { type: "url", placeholder: "https://example.com/mcp" }));
  }
  if (methods.length > 1) {
    const [node, select] = choice("登入方式", methods.map(m => [m, labels[m]]), auth);
    select.onchange = () => connectForm(c, select.value);
    nodes.push(node);
  }
  if (c?.access) add("access", choice("存取範圍", [["read", "唯讀（建議）"], ["write", "可讀寫，寫入前會先問你"]]));
  const help = (text, url) => nodes.push(el("div", { className: "card" }, el("p", { className: "dim", textContent: text }), url ? el("div", { className: "actions" }, el("a", { className: "btn", href: url, target: "_blank", rel: "noopener noreferrer" }, "開啟設定頁", icon("link"))) : null));
  if (auth === "token") { if (c) help(c.token_help, c.token_url); add("token", field("Token", { type: "password", placeholder: "只會加密存在本機" })); }
  if (auth === "oauth") {
    help(c.oauth_help, c.oauth_url);
    nodes.push(el("div", { className: "field" }, "Redirect / callback URL", el("div", { className: "copyline" }, el("code", { textContent: c.redirect_uri }), copyButton(() => c.redirect_uri))));
    add("client_id", field("Client ID", {})); add("client_secret", field("Client secret", { type: "password" }));
  }
  const submit = el("button", { className: "btn solid", textContent: "連接" });
  const form = el("form", {}, nodes, el("div", { className: "actions" }, submit));
  form.onsubmit = guard(async e => {
    e.preventDefault(); submit.disabled = true; submit.textContent = "連接中…"; notice("");
    try {
      const made = await json("/connectors", "POST", { catalog: c?.id || "", auth, ...Object.fromEntries(Object.entries(inputs).map(([k, i]) => [k, i.value])) });
      await loadConnectors();
      if (auth.startsWith("oauth")) await authorizeStep(made); else await connectorDetail(made);
    } finally { submit.disabled = false; submit.textContent = "連接"; }
  });
  pane(backTo(connectorsPane), el("h4"), el("div", { className: "row" }, c ? logo(c) : null, el("div", { className: "text" }, el("h2", { textContent: c ? `連接 ${c.name}` : "加入自訂 MCP server" }), c ? el("div", { className: "dim", textContent: c.url }) : null)), form);
}
async function authorizeStep(c) {
  const { url } = await json(`/connectors/${c.id}/authorize`, "POST"), host = new URL(url).host;
  pane(backTo(connectorsPane), el("h4"), el("div", { className: "row" }, logo(c), el("div", { className: "text" }, el("h2", { textContent: `授權 ${c.name}` }))),
    el("div", { className: "card" }, el("p", {}, "接下來會前往 ", el("strong", { textContent: host }), "，由對方確認你的身分與授權範圍。你的密碼不會經過這裡。"),
      el("div", { className: "actions" }, el("a", { className: "btn solid", href: url, textContent: `前往 ${host}` }))));
}
async function connectorDetail(c) {
  const update = async promise => { const fresh = await promise; await loadConnectors(); await connectorDetail(fresh); };
  const POLICY = [["allow", "一律允許"], ["ask", "每次詢問"], ["block", "封鎖"]];
  const select = (names, value, label) => { const s = el("select", { className: "policy", ariaLabel: label }, value ? null : el("option", { value: "", textContent: "自訂" }), POLICY.map(([v, t]) => el("option", { value: v, textContent: t }))); s.value = value || ""; s.onchange = guard(() => update(json(`/connectors/${c.id}/policy`, "POST", { tools: names, policy: s.value }))); return s; };
  const group = (title, tools) => tools.length ? [el("div", { className: "row" }, el("h4", { className: "text", textContent: `${title}（${tools.length}）` }), select(tools.map(t => t.name), tools.every(t => t.policy === tools[0].policy) ? tools[0].policy : "", title)),
    el("div", { className: "list" }, tools.map(t => el("div", { className: "row" }, el("div", { className: "text" }, el("div", { textContent: t.title }), el("div", { className: "dim", textContent: t.description })), select([t.name], t.policy, t.title))))] : [];
  pane(backTo(connectorsPane), el("h4"), el("div", { className: "row" }, logo(c), el("div", { className: "text" }, el("h2", { textContent: c.name }), el("div", { className: "dim", textContent: c.url })), statusPill(c)),
    el("div", { className: "actions" }, c.auth.startsWith("oauth") && c.status !== "connected" ? btn("授權", guard(() => authorizeStep(c)), "solid") : null,
      c.status === "connected" ? btn("重新整理工具", guard(() => update(json(`/connectors/${c.id}/refresh`, "POST")))) : null,
      btn("中斷連接", guard(async () => { if (!confirm(`中斷 ${c.name}？儲存的憑證會刪除。`)) return; await api("/connectors/" + c.id, "DELETE"); await connectorsPane(); }), "bad")),
    group("讀取", c.tools.filter(t => t.read_only)), group(c.tools.some(t => t.read_only) ? "寫入與刪除" : "工具（未標示讀寫）", c.tools.filter(t => !t.read_only)));
}

async function loadExtensions() {
  state.extensions = await json("/extensions");
  const drafts = state.extensions.filter(e => e.status === "draft").length;
  $("draft-count").textContent = drafts; $("draft-count").hidden = !drafts;
  document.querySelectorAll("[data-ext]").forEach(fillExtension);
}
function extensionCard(id) { const card = el("div", { className: "card" }); card.dataset.ext = id; fillExtension(card); return card; }
function fillExtension(card) {
  const e = state.extensions.find(x => x.id === card.dataset.ext);
  card.replaceChildren();
  card.classList.toggle("ask", e?.status === "draft");
  if (!e) { card.append(el("span", { className: "dim", textContent: "已刪除" })); return; }
  const act = guard(async (...a) => { await api(...a); await loadExtensions(); });
  const set = status => () => act(`/extensions/${e.id}/status`, "POST", { status });
  const kind = e.kind === "skill" ? "技能" : e.spec.runtime === "http" ? "外掛 · 會連到外部網站" : "外掛 · 在沙盒執行";
  const content = step(icon("code"), "檢視內容", [pre(e.kind === "skill" ? e.spec.instructions : e.spec.source), e.kind === "plugin" ? pre(e.spec.parameters) : null]);
  content.open = e.status === "draft";
  card.append(el("div", { className: "row" }, el("div", { className: "text" }, el("h3", { textContent: e.name }), el("div", { className: "dim", textContent: kind })),
      el("span", { className: "pill " + { draft: "warn", enabled: "ok", disabled: "" }[e.status], textContent: { draft: "等待核准", enabled: "已啟用", disabled: "已停用" }[e.status] })),
    el("p", { textContent: e.description }), content,
    el("div", { className: "actions" }, e.status === "enabled" ? btn("停用", set("disabled")) : btn(e.status === "draft" ? "核准並啟用" : "啟用", set("enabled"), "solid"), btn(e.status === "draft" ? "拒絕" : "刪除", () => act(`/extensions/${e.id}`, "DELETE"), "bad")));
}
async function extensionsPane() {
  await loadExtensions();
  const ask = (label, text) => btn(label, () => { $("settings").close(); $("input").value = text; $("input").focus(); });
  pane(el("h2", { textContent: "技能與外掛" }), el("p", { className: "dim", textContent: "技能教 AI 怎麼做事，外掛給 AI 新的計算或公開 API。在對話中描述需求即可建立，由你核准後生效。需要登入的服務請用連接器。" }),
    el("div", { className: "actions" }, ask("用對話建立技能", "建立一個技能："), ask("用對話建立外掛", "建立一個外掛：")), state.extensions.map(e => extensionCard(e.id)));
}
async function knowledgePane() {
  const list = await json("/documents"), input = el("input", { type: "file", multiple: true, hidden: true, accept: ".pdf,.docx,.xlsx,.txt,.md,.csv,.json,.html,.htm" });
  const upload = btn("上傳文件", () => input.click(), "solid");
  input.onchange = guard(async () => {
    upload.disabled = true; upload.textContent = "上傳中…";
    try { for (const f of input.files) { const form = new FormData(); form.append("file", f); await api("/documents", "POST", form); } }
    finally { const message = $("settings-error").textContent; await knowledgePane(); $("settings-error").textContent = message; }
  });
  const status = { processing: ["處理中", "warn"], ready: ["可搜尋", "ok"], failed: ["失敗", "warn"] };
  const table = el("div", { className: "list" }, list.map(d => el("div", { className: "row" }, icon("file"),
    el("div", { className: "text" }, el("div", { textContent: d.name }), el("div", { className: "dim", textContent: d.error || `${(d.bytes / 1024).toFixed(0)} KB${d.chunks ? ` · ${d.chunks} 段` : ""}` })),
    el("span", { className: "pill " + status[d.status][1], textContent: status[d.status][0] }),
    d.status === "failed" ? btn("重試", guard(async () => { await api(`/documents/${d.id}/retry`, "POST"); await knowledgePane(); })) : null,
    el("button", { type: "button", className: "icon-btn", ariaLabel: "刪除 " + d.name, onclick: guard(async () => { if (confirm(`從知識庫刪除「${d.name}」？`)) { await api("/documents/" + d.id, "DELETE"); await knowledgePane(); } }) }, icon("trash")))));
  table.dataset.docs = "1";
  pane(el("h2", { textContent: "知識庫" }), el("p", { className: "dim", textContent: "上傳文件後，AI 會在每個對話中依內容搜尋並附上出處。支援 PDF、Word、Excel、Markdown、文字與網頁檔，每份上限 8 MB。" }),
    el("div", { className: "actions" }, upload, input), el("h4"), list.length ? table : null);
  if (list.some(d => d.status === "processing")) setTimeout(() => { if ($("settings").open && document.querySelector("[data-docs]")) knowledgePane().catch(e => notice(e.message)); }, 1500);
}
async function memoryPane() {
  const list = await json("/memories");
  pane(el("h2", { textContent: "記憶" }), el("p", { className: "dim", textContent: "這些內容會帶進每個對話。" }), el("h4"),
    list.length ? el("div", { className: "list" }, list.map(m => el("div", { className: "row" }, el("div", { className: "text", textContent: m.text }),
      el("button", { type: "button", className: "icon-btn", ariaLabel: "刪除記憶", onclick: guard(async () => { await api("/memories/" + m.id, "DELETE"); await memoryPane(); }) }, icon("trash")))))
      : el("p", { className: "dim", textContent: "還沒有記憶。在對話中說「記住我喜歡簡短的回答」就會加入。" }));
}

// ---------- start ----------
function fillLevels() {
  const levels = state.config.models[$("model").value].levels, want = localStorage.level || "low";
  $("level").replaceChildren(...levels.map(l => el("option", { value: l, textContent: LEVELS[l] || l })));
  $("level").value = levels.includes(want) ? want : levels[0];
}
const init = guard(async () => {
  setBusy(false);
  state.config = await json("/config");
  $("model").replaceChildren(...Object.entries(state.config.models).map(([id, m]) => el("option", { value: id, textContent: m.label })));
  $("model").value = state.config.models[localStorage.model] ? localStorage.model : state.config.default_model;
  fillLevels();
  await Promise.all([loadExtensions(), loadConnectors()]);
  const hash = location.hash.slice(1);
  if (/^[0-9a-f]{32}$/.test(hash)) await openConversation(hash).catch(newConversation); else newConversation();
  if (hash.startsWith("connected=")) { await openSettings("connectors"); if (hash !== "connected=ok") notice("授權沒有完成，請再試一次。"); }
  else if (!state.config.has_key) notice("找不到 GEMINI_API_KEY，請檢查 .env");
  else if (!state.config.sandbox) notice("沙盒未就緒，無法執行程式碼");
});
$("model").onchange = () => { localStorage.model = $("model").value; fillLevels(); };
$("level").onchange = () => { localStorage.level = $("level").value; };
$("new").onclick = () => { closeSidebarOnMobile(); newConversation(); };
$("filter").oninput = renderConversations;
$("collapse").onclick = () => document.body.classList.add("collapsed");
$("expand").onclick = () => document.body.classList.remove("collapsed");
document.querySelectorAll("[data-tab]").forEach(b => b.onclick = () => openSettings(b.dataset.tab));
$("settings-close").onclick = () => $("settings").close();
$("source-close").onclick = () => $("source").close();
$("settings").onclose = () => notice("");
$("plus").onclick = () => toggleMenu();
document.addEventListener("click", e => { if (!$("plus-menu").hidden && !e.target.closest("#plus-menu, #plus")) toggleMenu(false); });
document.addEventListener("keydown", e => { if (e.key === "Escape" && !$("plus-menu").hidden) { toggleMenu(false); $("plus").focus(); } });
$("messages").onscroll = () => { const m = $("messages"); state.stick = m.scrollHeight - m.scrollTop - m.clientHeight < 80; };
$("composer").onsubmit = e => { e.preventDefault(); submit(); };
$("input").oninput = resize;
$("input").onkeydown = e => { if (e.key === "Enter" && !e.shiftKey && !e.isComposing && e.keyCode !== 229) { e.preventDefault(); if (!state.busy) submit(); } };
$("file").onchange = guard(async () => {
  const cid = await ensureConversation();
  try {
    for (const f of $("file").files) {
      const form = new FormData(); form.append("file", f);
      const { name } = await json(`/conversations/${cid}/files`, "POST", form);
      if (state.cid === cid) setAttachments([...state.attachments, name]);
    }
  } finally { $("file").value = ""; }
});
if (innerWidth <= 760) document.body.classList.add("collapsed");
init();
