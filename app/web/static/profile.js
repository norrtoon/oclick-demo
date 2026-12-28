/* Everything about the person in one place: what they look for, the resume, how letters sound. */
const SECTIONS = [
  ["Что ищу", ["directions", "roles", "work_format", "location", "salary_min", "level"]],
  ["Важно для оценки", ["stop_words", "extra"]],
  ["Письма", ["name", "grammar", "tone", "length", "sample_letter"]],
];
async function loadProfile() {
  try { state.profile = await api("/profile"); } catch (e) { if (!state.profile) toast(e.message); return; }
  if (current === "home" && state.tab === "profile") renderHome();
}
function field(key) { return state.profile.fields.find((f) => f.key === key); }
let saving = Promise.resolve(), saveSeq = 0;
async function saveField(key, value, quiet) {
  // Quick taps: send in order, and let only the latest answer repaint the screen.
  const mine = ++saveSeq;
  const saved = saving.then(() => api("/profile", { method: "PUT", body: { key, value } }));
  saving = saved.catch(() => {});
  const fresh = await saved;
  if (mine !== saveSeq) return;
  state.profile = fresh;
  if (state.summary) state.summary.has_resume = state.profile.has_resume;
  if (!quiet) toast("Сохранено");
  if (["location", "work_format", "salary_min"].includes(key)) api("/searches").then(applySearches).catch(() => {});
  if (["directions", "roles", "work_format", "salary_min", "level", "resume", "extra", "location"].includes(key)) loadDeck().catch(() => {});
}
function shortValue(f) {
  if (!f.value || (Array.isArray(f.value) && !f.value.length)) return null;
  if (f.key === "salary_min") return "от " + Number(f.value).toLocaleString("ru-RU") + " ₽";
  const t = String(f.value); return t.length > 90 ? t.slice(0, 87) + "…" : t;
}
function profileView() {
  if (!state.profile) return skeleton();
  const resume = field("resume"), subs = state.searches && state.searches.searches;
  const wrap = h("div", { class: "pf" });
  wrap.append(h("div", { class: "card" }, h("h3", {}, "Резюме"),
    resume.value ? h("div", {}, h("div", { class: "pf-ok" }, svg(ICON.check, 16), "Загружено"), h("div", { class: "note clip" }, resume.value.slice(0, 220)))
      : h("div", { class: "note", style: "padding:0" }, "Без резюме оценки примерные, а письма общие."),
    h("div", { class: "row-btns" }, fileButton(), h("button", { class: "btn ghost", onclick: renderResume }, resume.value ? "Посмотреть" : "Вставить текст"))));
  wrap.append(h("button", { class: "card pf-link", onclick: openSearches }, h("div", {}, h("b", {}, "Откуда вакансии"),
    h("div", { class: "note", style: "padding:0" }, subs ? (subs.length ? `Подписок: ${subs.length}` : "Подключи готовую подборку") : "Поиски hh, Finder и каналы")), h("span", { class: "b-go" }, "›")));
  wrap.append(h("button", { class: "card pf-link", onclick: openStats }, h("div", {}, h("b", {}, "Результаты поиска"),
    h("div", { class: "note", style: "padding:0" }, "Источники и запросы за 30 дней")), h("span", { class: "b-go" }, "›")));
  for (const [title, keys] of SECTIONS) {
    const box = h("div", { class: "card pf-box" }, h("h3", {}, title));
    for (const key of keys) box.append(fieldRow(field(key)));
    wrap.append(box);
  }
  return wrap;
}
function fieldRow(f) {
  if (f.kind === "choice" || f.kind === "multi") {
    const many = f.kind === "multi", on = (o) => (many ? f.value.includes(o) : f.value === o);
    return h("div", { class: "pf-row" }, h("div", { class: "pf-t" }, f.title),
      h("div", { class: "statuses" }, f.options.map((o) => h("button", { class: "st" + (on(o) ? " on" : ""), style: "--c:var(--accent)", "aria-pressed": on(o) ? "true" : "false", onclick: async () => {
        haptic("select");
        // The profile may have been refreshed since this button was drawn: change the current one, not the drawn one.
        const cur = field(f.key), before = cur.value;
        cur.value = many ? (before.includes(o) ? before.filter((x) => x !== o) : [...before, o]) : o;
        const y = window.scrollY; renderHome(); window.scrollTo(0, y);
        try { await saveField(f.key, cur.value, true); } catch (e) { field(f.key).value = before; toast(e.message); renderHome(); }
      } }, o))));
  }
  const v = shortValue(f);
  return h("button", { class: "pf-row tap", onclick: () => editField(f) }, h("div", { class: "pf-t" }, f.title),
    h("div", { class: "pf-v" + (v ? "" : " none") }, v || "Не указано"), h("span", { class: "b-go" }, "›"));
}
function editField(f) {
  current = "edit:" + f.key; backButton(goHome);
  const long = ["extra", "sample_letter", "stop_words", "roles"].includes(f.key);
  const input = long ? h("textarea", { placeholder: "Напиши здесь" }) : h("input", { class: "field big", inputmode: f.kind === "number" ? "numeric" : null });
  input.value = f.value || "";
  editor(f.title, f.hint, input, () => saveField(f.key, input.value));
}
function editor(title, hint, input, save) {
  const err = h("div", { class: "err", role: "alert" });
  const go = async () => {
    mainButton("Сохраняю…", () => {}, { progress: true, disabled: true });
    try { await save(); haptic("ok"); goHome(); } catch (e) { haptic("error"); err.textContent = e.message; mainButton("Сохранить", go); }
  };
  const screen = h("div", { class: "screen" }, h("h2", { class: "add-t" }, title), h("p", { class: "add-p" }, hint), input, err);
  if (!mainButton("Сохранить", go)) screen.append(h("button", { class: "btn", style: "margin-top:12px", onclick: go }, "Сохранить"));
  mount(screen); chrome();
  setTimeout(() => input.focus(), 200);
}
function fileButton() {
  const pick = h("input", { type: "file", accept: ".pdf,.docx,.txt", style: "display:none" });
  const btn = h("button", { class: "btn soft", onclick: () => pick.click() }, "Загрузить файл");
  pick.addEventListener("change", async () => {
    const file = pick.files[0]; if (!file) return;
    btn.disabled = true; btn.textContent = "Читаю файл…";
    try {
      state.profile = await api("/profile/resume-file", { method: "POST", file, headers: { "Content-Type": "application/octet-stream", "X-File-Name": encodeURIComponent(file.name) } });
      if (state.summary) state.summary.has_resume = true;
      haptic("ok"); toast("Резюме загружено 👍"); loadDeck().catch(() => {});
    } catch (e) { haptic("error"); toast(e.message); }
    goHome();
  });
  return h("span", { class: "file" }, pick, btn);
}
async function renderResume() {
  current = "resume"; backButton(goHome);
  if (!state.profile) { try { state.profile = await api("/profile"); } catch (e) { toast(e.message); goHome(); return; } }
  const ta = h("textarea", { placeholder: "Вставь сюда текст резюме: опыт, места работы, навыки, образование", style: "min-height:52vh;overflow:auto" });
  ta.value = field("resume").value || "";
  editor("Резюме", "Проще всего скопировать текст со своей страницы на hh. Имя и контакты перед отправкой в нейросеть вырезаются.", ta, () => saveField("resume", ta.value));
}
function openSearches() {
  loadDeep();
  current = "searches"; backButton(goHome); mainButton(null); renderSearches();
  if (!state.searches) api("/searches").then((o) => { applySearches(o); renderSearches(); }).catch((e) => toast(e.message));
}
function renderSearches() {
  if (current !== "searches") return;
  const y = window.scrollY;
  mount(h("div", { class: "screen" }, h("h2", { class: "add-t" }, "Откуда вакансии"), searchesView())); chrome(); window.scrollTo(0, y);
}

async function openStats() {
  current = "stats"; backButton(goHome); mainButton(null); chrome();
  mount(skeleton());
  let data;
  try { data = await api("/stats"); }
  catch (e) { if (current === "stats") mount(failed(e, openStats)); return; }
  if (current !== "stats") return;
  const rows = (items) => items.map((r) => {
    const pct = r.found ? Math.round(100 * r.good / r.found) : 0;
    return h("div", { class: "stat-row" },
      h("div", { class: "stat-label" }, h("b", {}, r.label), h("span", {}, r.found ? pct + "% подходят" : "Нет данных")),
      h("div", { class: "cr-b" }, h("i", { style: "width:" + pct + "%;background:var(--accent)" })),
      h("div", { class: "stat-counts" }, [["Найдено", r.found], ["Подходит", r.good], ["Беру", r.taken], ["Отправлено", r.applied]].map(
        ([label, n]) => h("div", {}, h("strong", {}, n), label))));
  });
  mount(h("div", { class: "screen stats" },
    h("h2", { class: "add-t" }, "Результаты поиска"),
    h("div", { class: "note" }, "Текущая лента за последние 30 дней. Подходят вакансии с оценкой от " + data.minimum + "/10."),
    h("div", { class: "card" }, h("h3", {}, "Источники"), rows(data.sources)),
    h("div", { class: "note" }, "Повторы учитываются один раз у первого источника. «Отправлено» включает только отмеченные отклики."),
    h("div", { class: "card" }, h("h3", {}, "Поисковые запросы"), data.queries.length ? rows(data.queries)
      : h("div", { class: "note" }, "Здесь появятся запросы, которые принесут новые вакансии с hh и Finder.")),
    h("button", { class: "btn ghost", onclick: goHome }, "Вернуться в профиль")));
}
