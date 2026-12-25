"use strict";
const REASONS = { not_allowed: "這個帳號不在允許的範圍內，請改用公司帳號。", already_linked: "這個帳號已經屬於另一位使用者，無法連結。", unavailable: "目前連不上登入服務，請稍後再試。" };
(async () => {
  const { providers } = await (await fetch("/api/login-options")).json(), code = location.hash.slice(1);
  if (!providers.length) return location.replace("/");
  if (code) document.getElementById("login-error").textContent = REASONS[code] || "登入沒有完成，請再試一次。";
  document.getElementById("providers").replaceChildren(...providers.map(p => {
    const a = document.createElement("a"), img = document.createElement("img");
    img.src = `icons/${p.id}.svg`; img.alt = "";
    a.className = "btn"; a.href = `/auth/${p.id}/login`; a.append(img, `使用 ${p.label} 登入`);
    return a;
  }));
})();
