/* The deck: one vacancy at a time. Decisions apply at once on screen and are sent in order behind it. */
let sending = Promise.resolve();
let reasonFor = null, reasonTimer = null, refilling = false;

function applyDeck(d) {
  // Keep the card on screen where it is: a refresh must not swap it under the finger.
  const shown = state.deck && state.deck.cards[0];
  if (shown && !d.cards.some((c) => c.id === shown.id)) d.cards.unshift(shown);
  else if (shown) d.cards = [d.cards.find((c) => c.id === shown.id), ...d.cards.filter((c) => c.id !== shown.id)];
  state.deck = d;
}
async function loadDeck() {
  if (refilling) return;
  refilling = true;
  try { await sending; const n = decided; const d = await api("/deck"); if (n === decided) applyDeck(d); }
  finally { refilling = false; }
}

function bars(criteria) {
  return h("div", { class: "crit" }, criteria.map((c) => h("div", { class: "cr" + (c.score == null ? " unknown" : "") },
    h("div", { class: "cr-t" }, h("span", {}, c.title), h("span", { class: "cr-n" }, c.note || "не указано")),
    h("div", { class: "cr-b", role: "img", "aria-label": `${c.title}: ${c.score == null ? "неизвестно" : c.score + " из 10"}` },
      h("i", { style: `width:${c.score == null ? 0 : Math.max(4, c.score * 10)}%;background:${scoreColor(c.score)}` })))));
}
function scoreWord(s) { return s >= 9 ? "Отлично подходит" : s >= 8 ? "Хорошо подходит" : s >= 6 ? "Можно попробовать" : "Слабое совпадение"; }

function cardView(c) {
  const facts = [c.salary || "Зарплата не указана", c.remote ? "Удалённо" : c.region].filter(Boolean);
  const text = c.description ? h("div", { class: "desc" }, c.description) : h("div", { class: "note", style: "padding:0" }, "Полный текст ещё не загружен. Его можно открыть на сайте.");
  const box = h("div", { class: "card" }, h("h3", {}, "Текст вакансии",
    c.url ? h("button", { class: "icon-btn", onclick: () => openLink(c.url) }, svg(ICON.ext, 15), "На сайте") : null), text);
  if (c.alternate && /^https:\/\/(?:hh\.ru|finder\.work|t\.me)\//.test(c.alternate)) {
    const host = new URL(c.alternate).hostname;
    box.append(h("button", { class: "more alt-link", onclick: () => openLink(c.alternate) }, "Открыть также на " + host));
  }
  requestAnimationFrame(() => clampText(text, box));
  return h("div", { class: "deck-card" },
    h("div", { class: "card top" },
      h("h1", {}, c.title || "Вакансия"),
      c.company ? h("div", { class: "company" }, c.company) : null,
      h("div", { class: "facts-row" }, facts.map((f) => h("span", {}, f))),
      h("div", { class: "verdict", style: `--sc:${scoreColor(c.score)}` },
        h("div", { class: "big" }, c.score == null ? "—" : c.score, h("small", {}, "/10")),
        h("div", {}, h("b", {}, c.score == null ? "Ещё не оценена" : scoreWord(c.score)), c.reason ? h("p", {}, c.reason) : null)),
      c.criteria.length ? bars(c.criteria)
        : h("div", { class: "hint-s" }, c.preliminary ? "Предварительная оценка по краткому описанию вакансии." : ""),
      c.source ? h("div", { class: "f-meta" }, [c.kind === "tg" ? "📣 " + c.source : "🔎 " + c.source, when(c.created_at)].join(" · ")) : null),
    box);
}
function clampText(el, box) {
  if (el.classList.contains("desc") && el.scrollHeight > el.clientHeight + 4) {
    el.classList.add("clamped");
    box.append(h("button", { class: "more", onclick: (e) => { el.classList.add("open"); el.classList.remove("clamped"); e.target.remove(); } }, "Показать полностью"));
  }
}

/* deep search: many narrow hh queries, started by hand */
let deepTimer = null, deepStarting = false, deepRequest = 0;
function refreshDeep() {
  document.querySelectorAll(".deep-slot").forEach((slot) => {
    const box = deepBox();
    slot.replaceChildren(...(box ? [box] : []));
  });
}
function deepSlot() {
  return h("div", { class: "deep-slot" }, deepBox());
}
async function loadDeep() {
  if (deepStarting) return;
  clearTimeout(deepTimer);
  const request = ++deepRequest;
  const was = state.deep?.running;
  try {
    const data = await api("/deep");
    if (request !== deepRequest) return;
    state.deep = data;
  } catch {
    if (request === deepRequest) deepTimer = setTimeout(loadDeep, 10000);
    return;
  }
  const d = state.deep;
  if (d.running) deepTimer = setTimeout(loadDeep, 2500);
  else if (d.next_at) deepTimer = setTimeout(loadDeep, Math.max(30000, nextDeep(d) - Date.now() + 1000));
  if (was && !d.running) {
    const last = d.last || {};
    if (last.state === "failed") { haptic("error"); toast(last.error); }
    else if (last.state === "done") { haptic("ok"); toast(last.good ? `Нашёл подходящих: ${last.good}` : "Подходящего не нашлось"); }
    await loadDeck().catch(() => toast("Не удалось обновить карточки"));
    if (onDeck()) { renderHome(); return; }
  }
  refreshDeep();
}
async function startDeep() {
  if (deepStarting) return;
  deepStarting = true;
  ++deepRequest;
  haptic();
  refreshDeep();
  try { state.deep = await api("/deep", { method: "POST" }); }
  catch (e) { haptic("error"); toast(e.message); }
  finally { deepStarting = false; }
  if (onDeck()) renderHome(); else refreshDeep();
  loadDeep();
}
function nextDeep(d) { return new Date(d.next_at.replace(" ", "T") + "Z"); }
function deepBox() {
  const d = state.deep;
  if (!d) return null;
  if (d.running) {
    return h("div", { class: "card deep", role: "status" }, h("div", { class: "deep-t" }, h("div", { class: "spinner" }), h("b", {}, d.step), h("span", {}, d.total > 1 ? `${d.done} из ${d.total}` : "")),
      h("div", { class: "cr-b" }, h("i", { style: `width:${Math.round((d.done / Math.max(1, d.total)) * 100)}%;background:var(--accent)` })),
      h("div", { class: "note", style: "padding:8px 0 0" }, (d.found ? `Уже нашёл ${d.found}. ` : "") + "Это займёт несколько минут, приложение можно закрыть."));
  }
  if (d.next_at) {
    const next = nextDeep(d).toLocaleString("ru-RU", { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
    return h("div", { class: "card deep" }, h("b", {}, "Глубокий поиск · hh и Finder"),
      h("div", { class: "note", style: "padding:6px 0 0" }, `Проверено: ${d.last.looked} · Подходит: ${d.last.good}. Следующий запуск — ${next}. ${d.last.warning || ""}`));
  }
  if (!d.available || !d.eligible) return null;
  const failed = d.last && d.last.state === "failed" ? d.last.error : null;
  return h("div", { class: "card deep" }, h("b", {}, "🔬 Глубокий поиск · hh и Finder"),
    h("div", { class: "note", style: "padding:4px 0 12px" }, failed || "Перебираю похожие должности за последний месяц, лучшие читаю целиком. Можно запускать раз в день."),
    h("button", { class: "btn", disabled: deepStarting, onclick: startDeep }, deepStarting ? "Запускаю…" : failed ? "Запустить ещё раз" : "Запустить"));
}

function deckView() {
  const d = state.deck;
  if (!d) return h("div", {}, h("div", { class: "sk", style: "height:340px;margin-bottom:12px" }), h("div", { class: "sk", style: "height:140px" }));
  if (!d.cards.length) return h("div", {}, deepSlot(), emptyDeck(d));
  return h("div", {}, state.deep?.running ? deepSlot() : null, cardView(d.cards[0]), state.deep?.running ? null : deepSlot());
}
function emptyDeck(d) {
  const s = state.summary, subs = state.searches && state.searches.searches;
  const weak = d.weak ? h("button", { class: "btn ghost", onclick: openWeak }, `Слабые совпадения: ${d.weak}`) : null;
  const block = (icon, title, text, ...btns) => h("div", { class: "empty" }, h("div", { class: "e" }, icon), h("b", {}, title), text, h("div", { class: "empty-btns" }, btns));
  if (s && s.has_resume === false) return block("📄", "Начнём с резюме", "По нему я сравниваю вакансии и пишу письма.", h("button", { class: "btn", onclick: renderResume }, "Добавить резюме"), weak);
  if (subs && !subs.length) return block("🔎", "Откуда брать вакансии?", "Подключи готовую подборку, и новые вакансии начнут приходить сами.", h("button", { class: "btn", onclick: openSearches }, "Выбрать подборку"), weak);
  if (d.waiting) return block("⏳", "Читаю новые вакансии", `Ещё ${d.waiting} ${plural(d.waiting, "ждёт", "ждут", "ждут")} оценки. Подходящие появятся здесь сами.`, weak);
  return block("🎉", "Пока всё просмотрено", "Проверяю hh каждые 10 минут, Finder каждые 15 минут, каналы раз в полчаса. О самых подходящих напишу в чат.", weak,
    h("button", { class: "btn ghost", onclick: renderAdd }, "Добавить вакансию вручную"));
}

/* the bar under the card */
function deckBar() {
  const bar = document.getElementById("bar"), d = state.deck;
  if (!onDeck() || !d || (!d.cards.length && !d.can_undo)) { bar.replaceChildren(); document.body.classList.remove("with-bar"); return; }
  document.body.classList.add("with-bar");
  const c = d.cards[0];
  bar.replaceChildren(h("div", { class: "bar-in" },
    reasonFor ? h("div", { class: "why" }, h("span", {}, "Почему?"), Object.entries(REASONS).map(([key, label]) => h("button", { class: "chip", onclick: () => giveReason(key) }, label))) : null,
    h("div", { class: "acts" + (c ? "" : " only") },
      h("button", { class: "act back", disabled: !d.can_undo, onclick: goBack }, svg(ICON.undo, 20), h("span", {}, "Назад")),
      c ? h("button", { class: "act no", onclick: () => decide(c, "skip") }, svg(ICON.x, 20), "Не то") : null,
      c ? h("button", { class: "act yes", onclick: () => decide(c, "take") }, svg(ICON.check, 20), "Беру") : null)));
}
function askReason(id) {
  clearTimeout(reasonTimer); reasonFor = id;
  if (id) reasonTimer = setTimeout(() => { reasonFor = null; deckBar(); }, 7000);
}
function giveReason(key) {
  const id = reasonFor; askReason(null); haptic("select"); deckBar(); toast("Учту в следующих оценках");
  send(() => api(`/deck/${id}`, { method: "POST", body: { reason: key } }));
}

let decided = 0;
function send(job) { const p = sending.then(job); sending = p.catch(() => {}); return p; }
async function decide(c, action) {
  const d = state.deck;
  if (!d.cards[0] || d.cards[0].id !== c.id) return;
  decided++;
  haptic(action === "take" ? "ok" : null);
  d.cards.shift(); d.left = Math.max(0, d.left - 1); d.can_undo = true;
  askReason(action === "skip" ? c.id : null);
  renderHome();
  if (action === "take") toast("Взяли, письмо уже пишется");
  try {
    await send(() => api(`/deck/${c.id}`, { method: "POST", body: { action } }));
    if (action === "take") loadVacancies();
    if (d.cards.length < 4) { const empty = !d.cards.length; await loadDeck(); if (empty && onDeck()) renderHome(); else deckBar(); }
  } catch (e) {
    haptic("error"); toast(e.message); askReason(null);
    state.deck.cards.unshift(c); state.deck.left++;
    if (onDeck()) renderHome();
  }
}
async function goBack() {
  askReason(null); decided++;
  document.querySelectorAll(".act").forEach((b) => { b.disabled = true; });
  try {
    const c = await send(() => api("/deck/undo", { method: "POST" }));
    haptic("select");
    state.deck.cards = [c, ...state.deck.cards.filter((x) => x.id !== c.id)]; state.deck.left++;
    toast(c.was === "take" ? "Вернул. Письмо отменено" : "Вернул прошлую вакансию");
    if (c.was === "take") loadVacancies();
  } catch (e) {
    haptic("error"); toast(e.message);
    if (/некуда/.test(e.message)) state.deck.can_undo = false;
  }
  if (onDeck()) renderHome();
}
function onDeck() { return current === "home" && state.tab === "deck"; }

/* weak matches: nothing is dropped silently */
async function openWeak() {
  current = "weak"; backButton(goHome); chrome();
  mount(h("div", { class: "screen" }, h("h2", { class: "add-t" }, "Слабые совпадения"), skeleton()));
  try {
    const feed = await api("/feed");
    if (current !== "weak") return;
    const items = feed.items.filter((i) => i.score != null && i.score < feed.min_score);
    mount(h("div", { class: "screen" }, h("h2", { class: "add-t" }, "Слабые совпадения"),
      h("p", { class: "add-p" }, "Оценка ниже 6. Загляни, если карточек мало."),
      h("div", { class: "list" }, items.length ? items.map((i) => h("button", { class: "row", onclick: () => openCard(i.id) }, scoreRing(i.score),
        h("div", { class: "body" }, h("div", { class: "title" }, i.title), h("div", { class: "meta" }, [i.company, i.salary].filter(Boolean).join(" · ") || "Подробности внутри"),
          i.reason ? h("div", { class: "f-reason" }, i.reason) : null))) : h("div", { class: "empty" }, "Здесь пусто"))));
  } catch (e) { mount(failed(e, openWeak)); }
}
async function openCard(id) {
  current = "card:" + id; backButton(openWeak); chrome();
  mount(h("div", { class: "screen" }, h("div", { class: "sk", style: "height:300px" })));
  try {
    const c = await api(`/feed/${id}`);
    if (current !== "card:" + id) return;
    const act = async (action) => { try { await api(`/deck/${id}`, { method: "POST", body: { action } }); state.deck && (state.deck.can_undo = true); toast(action === "take" ? "Взяли. Письмо пишется" : "Скрыто"); if (action === "take") loadVacancies(); openWeak(); } catch (e) { toast(e.message); } };
    mount(h("div", { class: "screen" }, cardView(c), h("div", { class: "row-btns" },
      h("button", { class: "btn ghost", onclick: () => act("skip") }, "Не то"), h("button", { class: "btn", onclick: () => act("take") }, "Беру"))));
  } catch (e) { mount(failed(e, () => openCard(id))); }
}
