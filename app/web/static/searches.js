/* ---------- searches ---------- */
let pollTimer = null;
function typing() { const a = document.activeElement; return a && app.contains(a) && /^(INPUT|TEXTAREA)$/.test(a.tagName); }
function applySearches(o) {
  const was = state.searches && state.searches.checking;
  state.searches = o;
  if (o.failed && o.failed.length) toast("Не открылось: " + o.failed.join(", ") + ". Проверь ссылку.");
  if (o.checking && !pollTimer) pollTimer = setInterval(pollSearches, 4000);
  if (!o.checking && pollTimer) { clearInterval(pollTimer); pollTimer = null; }
  if (was && !o.checking) {
    haptic("ok");
    toast(o.found ? `Нашёл подходящих: ${o.found}. Читаю их и добавляю в карточки` : "Проверил. Подходящего пока нет — новое будет приходить само");
  }
}
async function pollSearches() {
  try {
    applySearches(await api("/searches"));
    if (current === "searches" && !typing()) renderSearches();
  } catch { /* try again on the next tick */ }
}
async function searchAction(path, opts, okText) {
  haptic();
  try {
    const o = await api(path, opts);
    applySearches(o);
    if (okText) toast(typeof okText === "function" ? okText(o) : okText);
    renderSearches();
    return o;
  } catch (e) { haptic("error"); toast(e.message); return null; }
}

function searchesView() {
  const o = state.searches;
  if (!o) return skeleton();
  const wrap = h("div", { class: "list" });
  if (o.checking) wrap.append(h("div", { class: "checking" }, h("div", { class: "spinner" }), "Проверяю новые подписки и оцениваю вакансии… Подходящие появятся в карточках."));

  wrap.append(deepSlot(), finderForm());
  const left = o.presets.filter((p) => !p.added);
  wrap.append(section("Готовые подборки", o.presets.length,
    left.length > 1 ? h("button", { class: "sec-btn", onclick: () => searchAction("/searches", { method: "POST", body: { presets: ["all"] } }, (r) => `Подключено: ${r.added}`) }, "Подключить все") : null));
  const place = o.where.work_format === "Удалёнка" ? "удалённо" : o.where.area || "по всей России";
  for (const p of o.presets) {
    wrap.append(h("div", { class: "card preset" },
      h("div", { class: "p-main" },
        h("div", { class: "title" }, p.title),
        h("div", { class: "meta" }, `Поиск hh ${p.remote_only ? "удалённо" : place}${o.where.salary_min ? ", от " + o.where.salary_min.toLocaleString("ru-RU") + " ₽" : ""}`),
        h("div", { class: "meta" }, "Каналы: " + p.channels.map((c) => "@" + c).join(", "))),
      p.added ? h("span", { class: "p-on" }, svg(ICON.check, 16), "Есть")
        : h("button", { class: "btn soft p-btn", onclick: () => searchAction("/searches", { method: "POST", body: { presets: [p.key] } }, (r) => r.added ? `Подключено: ${r.added}` : "Уже всё подключено") }, "Подключить")));
  }

  wrap.append(section("Мои подписки", `${o.searches.length}/${o.limit}`));
  if (!o.searches.length) wrap.append(h("div", { class: "note" }, "Пока ни одной. Подключи готовую подборку выше или добавь свой поиск."));
  else {
    const box = h("div", { class: "card subs" });
    for (const s of o.searches) {
      const sub = s.checking ? h("span", { class: "s-check" }, h("span", { class: "spinner sm" }), "проверяю…")
        : s.broken ? h("span", { style: "color:var(--danger)" }, "⚠️ не отвечает")
        : s.kind === "tg" ? "Telegram-канал" : s.kind === "finder" ? "Finder · каждые 15 минут" : "Поиск на hh";
      box.append(h("div", { class: "sub" },
        h("span", { class: "s-ic" }, s.kind === "tg" ? "📣" : "🔎"),
        h("div", { class: "s-body" }, h("div", { class: "s-label" }, s.label), h("div", { class: "meta" }, sub)),
        s.kind === "finder" ? null : h("button", { class: "s-act", "aria-label": "Открыть", onclick: () => openLink(s.url) }, svg(ICON.ext, 18)),
        h("button", { class: "s-act del", "aria-label": "Удалить", onclick: () => confirmDelete(s) }, svg(ICON.trash, 18))));
    }
    wrap.append(box);
  }

  wrap.append(section("Добавить свою"));
  const input = h("input", { class: "field", placeholder: "Ссылка на поиск hh или @канал", value: state.customDraft || "", enterkeyhint: "done" });
  input.addEventListener("input", () => { state.customDraft = input.value; });
  const add = async () => {
    if (!input.value.trim()) { input.focus(); return; }
    if (await searchAction("/searches", { method: "POST", body: { text: input.value } }, "Подписка добавлена, проверяю…")) state.customDraft = "";
  };
  input.addEventListener("keydown", (e) => { if (e.key === "Enter") { input.blur(); add(); } });
  wrap.append(h("div", { class: "card" },
    h("div", { class: "composer", style: "margin-top:0" }, input, h("button", { class: "send", "aria-label": "Добавить", onclick: add }, svg(ICON.plus, 18))),
    h("div", { class: "hint-s" }, "Поиск: открой hh.ru, задай запрос и фильтры, скопируй адрес страницы с результатами. Канал: любой публичный, например @rabota_go.")));

  wrap.append(suggestCard(o));
  return wrap;
}

function suggestCard(o) {
  const s = state.suggest || {};
  const card = h("div", { class: "card" }, h("h3", {}, "Запросы под тебя"));
  if (!o.can_suggest) { card.append(h("div", { class: "note", style: "padding:0" }, "Добавь резюме — и я подскажу, по каким запросам искать на hh."), h("button", { class: "btn soft", style: "margin-top:10px", onclick: renderResume }, "Добавить резюме")); return card; }
  if (s.loading) { card.append(h("div", { class: "f-progress", style: "margin:0" }, h("div", { class: "spinner" }), "Думаю над запросами…")); return card; }
  if (!s.queries) {
    card.append(h("div", { class: "note", style: "padding:0 0 10px" }, "Нейросеть посмотрит резюме и предложит 3–5 поисковых запросов для hh."),
      h("button", { class: "btn soft", onclick: loadSuggest }, "💡 Подсказать запросы"));
    return card;
  }
  for (const q of s.queries) {
    card.append(h("div", { class: "q" },
      h("code", {}, q.query), q.why ? h("div", { class: "meta" }, q.why) : null,
      h("div", { class: "f-actions", style: "margin-top:8px" },
        h("button", { class: "btn soft", onclick: () => searchAction("/searches", { method: "POST", body: { query: q.query } }, "Подписка добавлена, проверяю…") }, "Подписаться"),
        h("button", { class: "btn ghost", onclick: () => openLink("https://hh.ru/search/vacancy?text=" + encodeURIComponent(q.query)) }, svg(ICON.ext, 16), "На hh"))));
  }
  card.append(h("button", { class: "more", onclick: loadSuggest }, "Другие варианты"));
  return card;
}
async function loadSuggest() {
  haptic(); state.suggest = { loading: true }; renderSearches();
  try { state.suggest = { queries: (await api("/searches/suggest", { method: "POST" })).queries }; if (!state.suggest.queries.length) toast("Нейросеть не ответила — попробуй через минуту"); }
  catch (e) { state.suggest = {}; toast(e.message); }
  renderSearches();
}
function confirmDelete(s) {
  const go = (ok) => { if (ok) searchAction(`/searches/${s.id}`, { method: "DELETE" }, "Подписка удалена"); };
  if (tg && inTg && can("6.2") && tg.showConfirm) tg.showConfirm(`Удалить подписку «${s.label}»?`, go);
  else go(window.confirm(`Удалить подписку «${s.label}»?`));
}


function section(title, n, action) {
  return h("div", { class: "sec" }, h("span", {}, title, n != null ? h("small", {}, n) : null), action || null);
}

function finderForm() {
  const input = h("input", { class: "field", placeholder: "Например, оператор чата", maxlength: 80,
    "aria-label": "Должность на Finder", value: state.finderDraft || "", enterkeyhint: "done" });
  const button = h("button", { class: "btn soft", type: "submit" }, "Подписаться на Finder");
  input.addEventListener("input", () => { state.finderDraft = input.value; });
  return h("form", { class: "card finder-form", onsubmit: async (e) => {
    e.preventDefault();
    const finder = input.value.trim();
    if (!finder || button.disabled) { input.focus(); return; }
    button.disabled = true;
    button.textContent = "Подключаю…";
    state.finderDraft = "";
    const ok = await searchAction("/searches", { method: "POST", body: { finder } }, "Finder подключён. Проверяю вакансии");
    if (!ok) { state.finderDraft = finder; button.disabled = false; button.textContent = "Подписаться на Finder"; }
  } }, h("b", {}, "Новые вакансии на Finder"),
  h("div", { class: "note" }, "Проверяю каждые 15 минут. Для удалёнки ищу по всей России, иначе учитываю город из профиля."),
  input, button);
}
