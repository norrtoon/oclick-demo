"use strict";
const tg = window.Telegram && window.Telegram.WebApp;
const app = document.getElementById("app");
const can = (v) => tg && tg.isVersionAtLeast && tg.isVersionAtLeast(v);
// Inside a Telegram client (not a plain browser tab with test init data): native buttons and theme.
const inTg = !!(tg && tg.initData && tg.platform && tg.platform !== "unknown");

const STATUS = {
  new: { label: "Новая", c: "var(--c-new)" },
  applied: { label: "Отклик", c: "var(--c-applied)" },
  interview: { label: "Пригласили", c: "var(--c-interview)" },
  offer: { label: "Оффер", c: "var(--c-offer)" },
  rejected: { label: "Отказ", c: "var(--c-rejected)" },
  skipped: { label: "Не подходит", c: "var(--c-skipped)" },
};
const ACTIVE = ["new", "applied", "interview", "offer"];
const REWRITE = { short: "✂️ Короче", formal: "👔 Официальнее", lively: "😊 Живее", regen: "🔄 Другой вариант" };
const REASONS = { pay: "Зарплата", calls: "Звонки", schedule: "График", other: "Не моё" };
const QUICK_TEXT = { short: "Сделай письмо короче", formal: "Сделай тон официальнее", lively: "Сделай письмо живее и теплее", regen: "Напиши другой вариант письма" };

const state = { tab: "deck", filter: "ready", query: "", summary: null, vacancies: null, deck: null, profile: null, searches: null };
let current = "home";

/* ---------- helpers ---------- */
function h(tag, attrs, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v == null || v === false) continue;
    if (k === "class") el.className = v;
    else if (k === "style") el.style.cssText = v;
    else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else el.setAttribute(k, v === true ? "" : v);
  }
  for (const kid of kids.flat()) if (kid != null && kid !== false) el.append(kid.nodeType ? kid : String(kid));
  return el;
}
function svg(path, size = 20) {
  const s = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  s.setAttribute("width", size); s.setAttribute("height", size); s.setAttribute("viewBox", "0 0 24 24");
  s.setAttribute("fill", "none"); s.setAttribute("stroke", "currentColor"); s.setAttribute("stroke-width", "2");
  s.setAttribute("stroke-linecap", "round"); s.setAttribute("stroke-linejoin", "round");
  s.innerHTML = path; // constant icon paths only
  return s;
}
const ICON = {
  plus: '<path d="M12 5v14M5 12h14"/>',
  search: '<circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/>',
  copy: '<rect x="9" y="9" width="12" height="12" rx="2"/><path d="M5 15V5a2 2 0 0 1 2-2h10"/>',
  ext: '<path d="M14 4h6v6M10 14 20 4M19 14v5a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V6a1 1 0 0 1 1-1h5"/>',
  check: '<path d="M5 12.5 10 17l9-10"/>',
  undo: '<path d="M9 14 4 9l5-5"/><path d="M4 9h10a6 6 0 0 1 0 12h-3"/>',
  x: '<path d="M6 6l12 12M18 6 6 18"/>',
  deck: '<rect x="4" y="7" width="16" height="13" rx="3"/><path d="M7 4h10"/>',
  mail: '<rect x="3" y="5" width="18" height="14" rx="3"/><path d="m4 7 8 6 8-6"/>',
  user: '<circle cx="12" cy="8" r="4"/><path d="M4 20c1.5-4 5-5 8-5s6.500 1 8 5"/>',
  pen: '<path d="M4 20h4L19 9l-4-4L4 16v4z"/>',
  send: '<path d="M12 19V5M5 12l7-7 7 7"/>',
  trash: '<path d="M4 7h16M10 11v6M14 11v6M6 7l1 12a2 2 0 0 0 2 2h6a2 2 0 0 0 2-2l1-12M9 7V4h6v3"/>',
};
function haptic(kind) {
  if (!tg || !tg.HapticFeedback || !can("6.1")) return;
  if (kind === "ok" || kind === "error") tg.HapticFeedback.notificationOccurred(kind === "ok" ? "success" : "error");
  else if (kind === "select") tg.HapticFeedback.selectionChanged();
  else tg.HapticFeedback.impactOccurred("light");
}
let toastTimer;
function toast(text) {
  const t = document.getElementById("toast");
  t.textContent = text; t.classList.add("show");
  clearTimeout(toastTimer); toastTimer = setTimeout(() => t.classList.remove("show"), 2200);
}
function scoreColor(s) { return s == null ? "var(--hint)" : s >= 8 ? "var(--s-good)" : s >= 6 ? "var(--s-mid)" : "var(--s-bad)"; }
function scoreRing(s) {
  return h("div", { class: "score" + (s == null ? " none" : ""), style: `--sc:${scoreColor(s)};--p:${(s || 0) * 10}` }, h("span", {}, s == null ? "—" : s));
}
function pill(status) {
  const m = STATUS[status] || { label: status, c: "var(--hint)" };
  return h("span", { class: "pill", style: `--c:${m.c}` }, m.label);
}
function when(ts) {
  if (!ts) return "";
  const d = new Date(ts.replace(" ", "T") + "Z");
  const mins = Math.floor((Date.now() - d.getTime()) / 60000);
  if (mins < 60) return mins <= 1 ? "только что" : `${mins} мин назад`;
  if (mins < 24 * 60 && new Date().getDate() === d.getDate()) return `${Math.floor(mins / 60)} ч назад`;
  const days = Math.floor(mins / 1440);
  if (days <= 0) return "сегодня";
  if (days === 1) return "вчера";
  if (days < 7) return `${days} дн. назад`;
  return d.toLocaleDateString("ru-RU", { day: "numeric", month: "short" });
}
function plural(n, one, few, many) {
  const m10 = n % 10, m100 = n % 100;
  return m10 === 1 && m100 !== 11 ? one : m10 >= 2 && m10 <= 4 && (m100 < 12 || m100 > 14) ? few : many;
}
function host(url) { try { return new URL(url).hostname.replace(/^www\./, ""); } catch { return ""; } }
function openLink(url) { if (tg && tg.openLink) tg.openLink(url); else window.open(url, "_blank", "noopener"); }
async function copy(text) {
  try { await navigator.clipboard.writeText(text); return true; } catch {
    const ta = h("textarea", { style: "position:fixed;opacity:0" }); ta.value = text; document.body.append(ta);
    ta.select(); const ok = document.execCommand("copy"); ta.remove(); return ok;
  }
}

/* ---------- API ---------- */
async function api(path, opts = {}) {
  let res;
  try {
    res = await fetch("/api" + path, {
      method: opts.method || "GET",
      headers: { "Authorization": "tma " + (tg ? tg.initData : ""), ...(opts.body ? { "Content-Type": "application/json" } : {}), ...(opts.headers || {}) },
      body: opts.file || (opts.body ? JSON.stringify(opts.body) : undefined),
    });
  } catch { throw new Error("Нет связи. Проверь интернет и попробуй ещё раз."); }
  let data = null;
  try { data = await res.json(); } catch { /* not json */ }
  if (!res.ok) throw new Error((data && data.error) || "Что-то пошло не так. Попробуй ещё раз.");
  return data;
}
function patchCached(v) {
  if (!state.vacancies) return;
  const i = state.vacancies.findIndex((x) => x.id === v.id);
  const brief = { id: v.id, title: v.title, company: v.company, salary: v.salary, url: v.url, source: v.source, status: v.status, fit_score: v.fit_score, created_at: v.created_at,
    letter_state: v.letter ? "ready" : v.job ? (v.job.state === "failed" ? "failed" : "writing") : "none" };
  if (i >= 0) state.vacancies[i] = brief; else state.vacancies.unshift(brief);
  const counts = {}; for (const s in STATUS) counts[s] = 0;
  for (const x of state.vacancies) counts[x.status] = (counts[x.status] || 0) + 1;
  if (state.summary) state.summary.counts = counts;
}

/* ---------- Telegram buttons + navigation ---------- */
let mainHandler = null, backHandler = null;
function mainButton(text, handler, opts = {}) {
  if (!inTg || !tg.MainButton) return false;
  if (mainHandler) tg.MainButton.offClick(mainHandler);
  mainHandler = handler;
  if (!text) { tg.MainButton.hide(); return true; }
  tg.MainButton.setParams({ text, is_active: !opts.disabled, is_visible: true });
  if (opts.progress) tg.MainButton.showProgress(false); else tg.MainButton.hideProgress();
  tg.MainButton.onClick(handler);
  return true;
}
function backButton(handler) {
  if (!tg || !tg.BackButton || !can("6.1")) return;
  if (backHandler) tg.BackButton.offClick(backHandler);
  backHandler = handler;
  if (handler) { tg.BackButton.onClick(handler); tg.BackButton.show(); } else tg.BackButton.hide();
}
function mount(node) { app.replaceChildren(node); window.scrollTo(0, 0); }
