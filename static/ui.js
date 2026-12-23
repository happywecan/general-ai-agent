"use strict";
// Shared by the app and the public share page. Sources are filled in by whoever renders.
const sources = {};
const $ = id => document.getElementById(id);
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

function copyButton(getText) {
  const b = el("button", { type: "button", className: "icon-btn", ariaLabel: "複製" }, icon("copy"));
  b.onclick = async () => { await navigator.clipboard.writeText(getText()); b.replaceChildren(icon("check")); setTimeout(() => b.replaceChildren(icon("copy")), 1200); };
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
    t.replaceWith(...parts.flatMap((p, i) => i % 2 ? p.split(/\s*,\s*/).map(r => sources[r] ? sourceLink(sources[r], "cite") : "") : [p]));
  }
}
function sourceLink(s, cls) {
  const label = s.title + (s.page ? ` 第 ${s.page} 頁` : "");
  if (/^https:\/\//.test(s.url || "")) return el("a", { className: cls || "", href: s.url, target: "_blank", rel: "noopener noreferrer", title: label, textContent: label });
  return el("button", { type: "button", className: cls || "", title: label, textContent: label, onclick: () => { $("source-title").textContent = label; $("source-text").textContent = s.text || ""; $("source").showModal(); } });
}
const remember = b => { for (const s of b.sources || []) sources[s.ref] = s; };
