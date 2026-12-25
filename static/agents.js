"use strict";
// Custom agents and the account section. Uses the helpers in ui.js and app.js.
const GROUPS = { web: "搜尋與讀網頁", python: "執行 Python", images: "生成圖片", files: "撰寫文件", memory: "讀寫記憶", schedules: "排程", extensions: "使用技能與外掛", build: "建立技能與外掛" };
const agentOf = id => state.agents.find(a => a.id === id);

function openAgent(id) {
  const a = agentOf(id);
  reset(); state.project = null; state.agent = id;
  history.replaceState(null, "", "#agent=" + id);
  document.body.classList.add("fresh");
  if (state.config.models[a.model]) { $("model").value = a.model; fillLevels(a.level); }
  $("messages").replaceChildren(el("div", { className: "hello" }, el("h2", { textContent: a.name }), a.description ? el("p", { className: "dim", textContent: a.description }) : null,
    el("div", { className: "actions center" }, btn("編輯", guard(() => editAgent(id))))));
  renderConversations(); renderComposer(); $("input").focus();
}

async function editAgent(id) {
  const a = agentOf(id) || { name: "", description: "", instructions: "", model: $("model").value, level: $("level").value, tools: state.config.tool_groups, connectors: [] };
  reset(); state.project = null; state.agent = null;
  const seq = state.seq;
  document.body.classList.remove("fresh"); document.body.classList.add("editing");  // the form is not a place to chat
  const [n, name] = field("名稱", { value: a.name, required: true, maxLength: 60, placeholder: "例如：合約審查員" }), [d, description] = field("簡介", { value: a.description, maxLength: 300, placeholder: "它負責什麼（只給你看）" });
  const instructions = el("textarea", { rows: 9, maxLength: 20000, value: a.instructions, placeholder: "角色、步驟、輸出格式、不能做的事。\n例如：逐條檢查合約，列出對我方不利的條款、原因和建議改法。不確定的地方要說明，不要猜。" });
  const [m, model] = choice("模型", Object.entries(state.config.models).map(([k, v]) => [k, v.label]), a.model), [l, level] = choice("思考程度", [], "");
  const levels = () => { const can = state.config.models[model.value].levels; level.replaceChildren(...can.map(v => el("option", { value: v, textContent: LEVELS[v] || v }))); level.value = can.includes(a.level) ? a.level : can[0]; };
  model.onchange = levels; levels();
  const checks = (list, on) => list.map(([value, label]) => el("label", {}, el("input", { type: "checkbox", value, checked: on.includes(value) }), label));
  const tools = el("div", { className: "checks" }, checks(state.config.tool_groups.map(g => [g, GROUPS[g] || g]), a.tools)), services = el("div", { className: "checks" }, checks(usable().map(c => [c.id, c.name]), a.connectors));
  const picked = box => [...box.querySelectorAll("input:checked")].map(i => i.value), save = el("button", { className: "btn solid", textContent: id ? "儲存" : "建立" });
  const form = el("form", {}, n, d, el("label", { className: "field" }, "指示", instructions), el("div", { className: "pair" }, m, l), el("h4", { textContent: "可以使用的工具" }), tools,
    el("h4", { textContent: "可以使用的連接器" }), usable().length ? services : el("p", { className: "dim", textContent: "還沒有連接任何服務" }), el("div", { className: "actions" }, save,
      id ? btn("開始對話", () => openAgent(id)) : null,
      id ? btn("刪除", guard(async () => { if (confirm(`刪除 agent「${a.name}」和它的文件？對話會保留。`)) { await api("/agents/" + id, "DELETE"); await loadAgents(); newConversation(); } }), "bad") : null));
  form.onsubmit = guard(async e => {
    e.preventDefault();
    const made = await json("/agents" + (id ? "/" + id : ""), id ? "PUT" : "POST", { name: name.value.trim(), description: description.value, instructions: instructions.value, model: model.value, level: level.value, tools: picked(tools), connectors: picked(services) });
    await loadAgents();
    if (id) { save.textContent = "已儲存"; setTimeout(() => save.textContent = "儲存", 1500); } else await editAgent(made.id);
  });
  const documents = el("div");
  $("messages").replaceChildren(el("div", { className: "msg project" }, el("h2", { textContent: id ? a.name : "新增 agent" }), el("p", { className: "dim", textContent: "Agent 是一個有專門指示的助理，只能使用你勾選的工具。" }), form, documents));
  $("messages").scrollTop = 0;
  renderConversations();
  if (!id) return name.focus();
  const refresh = async () => {
    const list = await uploader("agent_id=" + id, refresh)();
    if (seq === state.seq) documents.replaceChildren(el("h4", { textContent: "專屬文件" }), el("p", { className: "dim", textContent: "只有這個 agent 查得到。" }), ...list.filter(Boolean));
  };
  await refresh();
}

async function loadAgents() { state.agents = await json("/agents"); renderConversations(); }

function accountView(me) {
  if (!me.login) return null;
  const have = me.linked.map(x => x.provider), names = Object.fromEntries(me.providers.map(p => [p.id, p.label]));
  return el("div", { className: "card" }, el("h3", { textContent: me.name || me.email }), el("p", { className: "dim", textContent: me.linked.map(x => `${names[x.provider] || x.provider}：${x.email}`).join("、") }),
    el("div", { className: "actions" }, me.providers.filter(p => !have.includes(p.id)).map(p => el("a", { className: "btn", href: `/auth/${p.id}/login?link=true` }, `連結 ${p.label} 帳號`)),
      btn("登出", guard(async () => { await api("/logout", "POST"); location.href = "/login.html"; }))));
}

$("agent-new").onclick = guard(() => { closeSidebarOnMobile(); return editAgent(null); });
