"use strict";
(() => {
  const back = document.createElement("button");
  back.textContent = "‹ Назад";
  back.style.cssText = "color:var(--link);min-height:40px;padding:0 12px";
  back.hidden = true;
  window.Telegram = { WebApp: {
    initData: "INIT_DATA",
    ready() {}, expand() {}, isVersionAtLeast: () => true,
    openLink: () => toast("В демо используются вымышленные вакансии."),
    BackButton: {
      onClick(fn) { back.onclick = fn; }, offClick() { back.onclick = null; },
      show() { back.hidden = false; }, hide() { back.hidden = true; },
    },
  }};
  document.addEventListener("DOMContentLoaded", () => {
    const header = document.createElement("header");
    header.style.cssText = "display:flex;align-items:center;max-width:600px;margin:auto;min-height:40px";
    const label = document.createElement("span");
    label.textContent = "oclick · Демо";
    label.style.cssText = "margin-left:auto;padding:0 16px;color:var(--hint);font-size:14px";
    header.append(back, label);
    document.body.prepend(header);
  });
})();
