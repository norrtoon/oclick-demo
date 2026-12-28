/* Tabs, the list of applications, and the start. */
const GROUPS = {
  ready: { label: "К отправке", has: ["new"], empty: ["✉️", "Здесь будут готовые письма", "Нажми «Беру» на карточке, и письмо появится тут."] },
  sent: { label: "Отправлено", has: ["applied"], empty: ["📨", "Отправленных пока нет", "Отправь письмо и нажми «Отправлено» в вакансии."] },
  invited: { label: "Пригласили", has: ["interview", "offer"], empty: ["💬", "Приглашений пока нет", "Когда позовут на разговор, поменяй статус вакансии."] },
  done: { label: "Завершено", has: ["rejected", "skipped"], empty: ["🗂", "Здесь пусто", "Отказы и неподходящие вакансии попадут сюда."] },
};
const TABS = [["deck", "Вакансии", "deck"], ["mine", "Отклики", "mail"], ["profile", "Профиль", "user"]];

function chrome() {
  const nav = document.getElementById("nav"), home = current === "home";
  nav.style.display = home ? "" : "none";
  document.body.classList.toggle("with-nav", home);
  if (home) {
    const ready = (state.vacancies || []).filter((v) => v.status === "new").length;
    nav.replaceChildren(...TABS.map(([id, label, icon]) => h("button", { class: "nv" + (state.tab === id ? " on" : ""), "aria-current": state.tab === id ? "page" : null, onclick: () => switchTab(id) },
      h("span", { class: "nv-i" }, svg(ICON[icon], 23), id === "mine" && ready ? h("i", { class: "badge" }, ready) : null), label)));
  }
  deckBar();
}
function switchTab(tab) {
  if (state.tab === tab) { window.scrollTo({ top: 0, behavior: "smooth" }); return; }
  haptic("select"); state.tab = tab; renderHome();
  if (tab === "mine") loadVacancies();
  if (tab === "profile") loadProfile();
  if (tab === "deck") loadDeep();
  if (tab === "deck" && (!state.deck || !state.deck.cards.length)) loadDeck().then(() => onDeck() && renderHome()).catch(() => {});
}
function goHome() { current = "home"; renderHome(); }

function renderHome() {
  if (current !== "home") return;
  backButton(null); mainButton(null);
  const head = state.tab === "deck"
    ? h("div", { class: "head" }, h("h2", {}, "Вакансии"), state.deck && state.deck.left ? h("span", {}, `${state.deck.left} ${plural(state.deck.left, "подходит", "подходят", "подходят")}`) : null,
      state.deck && state.deck.cards.length && state.deck.weak ? h("button", { class: "sec-btn", onclick: openWeak }, `Слабые: ${state.deck.weak}`) : null)
    : state.tab === "mine" ? h("div", { class: "head" }, h("h2", {}, "Отклики"), h("button", { class: "sec-btn", onclick: renderAdd }, "+ Добавить")) : h("div", { class: "head" }, h("h2", {}, "Профиль"));
  mount(h("div", { class: "screen" }, head, state.tab === "deck" ? deckView() : state.tab === "mine" ? mineView() : profileView()));
  chrome();
}
function skeleton() { return h("div", { class: "list" }, h("div", { class: "sk" }), h("div", { class: "sk" }), h("div", { class: "sk" })); }
function failed(e, again) {
  return h("div", { class: "screen" }, h("div", { class: "empty" }, h("div", { class: "e" }, "😕"), h("b", {}, "Не загрузилось"), e.message,
    h("div", { class: "empty-btns" }, h("button", { class: "btn soft", onclick: again }, "Попробовать ещё раз"))));
}

/* ---------- applications ---------- */
function mineView() {
  if (!state.vacancies) return skeleton();
  const count = (g) => state.vacancies.filter((v) => GROUPS[g].has.includes(v.status)).length;
  const chips = h("div", { class: "chips" }, Object.entries(GROUPS).map(([id, g]) =>
    h("button", { class: "chip" + (state.filter === id ? " on" : ""), onclick: () => { haptic("select"); state.filter = id; renderHome(); } }, g.label, count(id) ? h("small", {}, count(id)) : null)));
  const rows = state.vacancies.filter((v) => GROUPS[state.filter].has.includes(v.status));
  const [icon, title, text] = GROUPS[state.filter].empty;
  return h("div", {}, chips, rows.length ? h("div", { class: "list" }, rows.map(row))
    : h("div", { class: "empty" }, h("div", { class: "e" }, icon), h("b", {}, title), text));
}
function row(v) {
  const letter = { writing: ["Письмо пишется…", "busy"], ready: ["Письмо готово", "ok"], failed: ["Нужна твоя помощь", "bad"], none: ["Без письма", ""] }[v.letter_state] || ["", ""];
  return h("button", { class: "row", onclick: () => { haptic(); openVacancy(v.id); } }, scoreRing(v.fit_score),
    h("div", { class: "body" }, h("div", { class: "title" }, v.title || "Без названия"),
      h("div", { class: "meta" }, [v.company, v.salary].filter(Boolean).join(" · ") || host(v.url) || "Вакансия из текста"),
      h("div", { class: "foot" }, v.status === "new" ? h("span", { class: "ltr " + letter[1] }, letter[1] === "busy" ? h("span", { class: "spinner sm" }) : null, letter[0]) : pill(v.status), h("span", { class: "when" }, when(v.created_at)))));
}
let writingTimer = null;
async function loadVacancies() {
  try { state.vacancies = await api("/vacancies"); } catch { return; }
  clearTimeout(writingTimer);
  if (state.vacancies.some((v) => v.letter_state === "writing")) writingTimer = setTimeout(loadVacancies, 4000);
  if (current === "home") { if (state.tab === "mine") { const y = window.scrollY; renderHome(); window.scrollTo(0, y); } else chrome(); }
}

/* ---------- start ---------- */
async function start() {
  if (tg) { tg.ready(); tg.expand(); }
  if (inTg) {
    const dark = () => document.documentElement.classList.toggle("dark", tg.colorScheme === "dark");
    dark(); document.documentElement.classList.add("tg");
    tg.onEvent && tg.onEvent("themeChanged", dark);
    if (can("6.1")) { tg.setHeaderColor("secondary_bg_color"); tg.setBackgroundColor("secondary_bg_color"); }
    if (can("7.7") && tg.disableVerticalSwipes) tg.disableVerticalSwipes();
  }
  if (!tg || !tg.initData) {
    mount(h("div", { class: "screen" }, h("div", { class: "empty" }, h("div", { class: "e" }, "📱"), h("b", {}, "Открой из Telegram"),
      "Это приложение работает внутри бота: кнопка «Приложение» рядом с полем ввода.")));
    return;
  }
  current = "home"; renderHome();
  // The deck decides when the first screen is ready; everything else fills in behind it.
  const quiet = (p) => p.catch(() => {});
  const wanted = Number(new URLSearchParams(location.search).get("card"));
  const rest = Promise.all([quiet(api("/summary").then((s) => { state.summary = s; })), quiet(loadVacancies()), quiet(api("/searches").then(applySearches)), quiet(loadDeep())]);
  try {
    const [d, c] = await Promise.all([api("/deck"), wanted ? api(`/deck/${wanted}`).catch(() => null) : null]);
    if (c && !(state.opened)) d.cards = [c, ...d.cards.filter((x) => x.id !== c.id)];
    state.opened = true; state.deck = d;
    if (onDeck()) renderHome();
  } catch (e) { if (onDeck()) { mount(failed(e, start)); } }
  await rest;
  if (onDeck() && state.deck && !state.deck.cards.length) renderHome();
}
async function refreshVisible() {
  if (document.visibilityState !== "visible" || current !== "home" || !state.deck) return;
  if (state.tab === "mine") return loadVacancies();
  if (state.tab !== "deck") return;
  const had = state.deck.cards.length, waiting = state.deck.waiting;
  try { await loadDeck(); } catch { return; }
  if (onDeck() && (!had || !state.deck.cards.length) && (state.deck.cards.length || waiting !== state.deck.waiting)) renderHome();
}
document.addEventListener("visibilitychange", refreshVisible);
setInterval(refreshVisible, 30000);
start();
