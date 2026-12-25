"use strict";
(async () => {
  const res = await fetch("/api/shared", { headers: { "X-Share-Token": location.hash.slice(1) } }), data = await res.json();
  if (res.status === 401) { sessionStorage.returnTo = location.pathname + location.hash; location.href = "/login.html"; return; }
  if (!res.ok) { $("shared").replaceChildren(el("p", { className: "dim", textContent: data.detail })); return; }
  document.title = data.title;
  for (const s of data.sources) sources[s.ref] = s;
  $("shared").replaceChildren(el("h1", { textContent: data.title }), el("p", { className: "dim", textContent: "AI 對話的唯讀副本 · " + new Date(data.updated).toLocaleDateString("zh-TW") }),
    ...data.messages.map(m => m.role === "user" ? el("div", { className: "msg user" }, el("div", { className: "bubble", textContent: m.text })) : el("div", { className: "msg" }, markdown(m.text))));
})();
