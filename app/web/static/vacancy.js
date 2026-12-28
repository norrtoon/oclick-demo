/* One tracked vacancy: letter, chat, status; and adding one by hand. */
const drafts = {}, asked = {};
async function openVacancy(id, quiet = false) {
  current = "vacancy:" + id;
  backButton(goHome);
  if (!quiet) mainButton(null);
  chrome();
  if (!quiet) mount(h("div", { class: "screen" }, h("div", { class: "sk", style: "height:120px;margin-bottom:12px" }), h("div", { class: "sk", style: "height:200px" })));
  try { renderVacancy(await api(`/vacancies/${id}`)); }
  catch (e) { mount(h("div", { class: "screen" }, h("div", { class: "empty" }, h("div", { class: "e" }, "😕"), e.message))); }
}

function autosize(ta, max = 240) {
  const fit = () => { ta.style.height = "auto"; ta.style.height = Math.min(ta.scrollHeight, max) + "px"; };
  ta.addEventListener("input", fit); requestAnimationFrame(fit);
  return ta;
}

function renderVacancy(v, opts = {}) {
  if (current !== "vacancy:" + v.id) return;
  patchCached(v);
  clearTimeout(renderVacancy.timer);
  const writing = !v.letter && v.job && v.job.state === "queued";
  if (writing) renderVacancy.timer = setTimeout(() => { if (current === "vacancy:" + v.id && !typing()) openVacancy(v.id, true); }, 3000);
  let busy = !!opts.pending;
  const toSend = v.status === "new" && v.url;
  const mainText = asked[v.id] && v.status === "new" ? "Отметить: отправлено" : toSend ? "Скопировать и открыть вакансию" : "Скопировать письмо";
  const mainAct = async () => {
    if (asked[v.id] && v.status === "new") { delete asked[v.id]; await setStatus("applied"); return; }
    await doCopy();
    if (toSend) { asked[v.id] = true; openLink(v.url); renderVacancy(v); }
  };
  const copyMain = () => { if (v.letter && !busy) mainButton(mainText, mainAct); else mainButton(null); };

  const doCopy = async () => {
    if (!v.letter) return;
    if (await copy(v.letter)) { haptic("ok"); toast("Письмо скопировано"); }
    else toast("Не получилось скопировать — выдели текст вручную");
  };
  const setStatus = async (status) => {
    if (busy || status === v.status) return;
    haptic("select");
    const prev = v.status; v.status = status; renderVacancy(v);
    try { renderVacancy(await api(`/vacancies/${v.id}`, { method: "PATCH", body: { status } })); if (status === "applied") toast("Удачи! 🤞"); }
    catch (e) { v.status = prev; renderVacancy(v); toast(e.message); }
  };
  // pending: what to show while waiting; mine: the user's chat message to echo; typing: the model is answering in chat
  const call = async (path, body, pending, mine) => {
    if (busy) return;
    haptic();
    renderVacancy(v, { pending, mine, typing: path.endsWith("/chat") });
    try {
      const fresh = await api(path, { method: body.text != null ? "PUT" : "POST", body });
      const changed = fresh.letter_id !== v.letter_id;
      haptic("ok"); renderVacancy(fresh);
      if (changed && fresh.letter) { flashLetter(); if (path.endsWith("/chat")) toast("Письмо обновлено ↑"); }
    } catch (e) { haptic("error"); toast(e.message); renderVacancy(v); }
  };
  const send = (message) => {
    const text = (message || "").trim();
    if (!text) return;
    drafts[v.id] = "";
    call(`/vacancies/${v.id}/chat`, { message: text }, "Думаю…", text);
  };

  /* letter */
  const letterCard = h("div", { class: "card", id: "letter" });
  const showLetter = () => {
    letterCard.replaceChildren(
      h("h3", {}, "Письмо", v.letter ? h("span", { class: "h-actions" },
        h("button", { class: "icon-btn", onclick: startEdit, disabled: busy }, svg(ICON.pen, 15), "Править"),
        h("button", { class: "icon-btn", onclick: doCopy }, svg(ICON.copy, 15), "Копировать")) : null),
      v.letter
        ? h("div", { class: "letter" + (busy ? " busy" : "") }, v.letter)
        : writing && !busy ? h("div", { class: "f-progress", style: "margin:0" }, h("div", { class: "spinner" }), "Пишу письмо. Можно вернуться к карточкам, оно сохранится.")
        : !v.description ? pasteText()
        : [h("p", { style: "margin:0 0 12px;color:var(--hint)" }, (v.job && v.job.error) || "Письма ещё нет."),
           h("button", { class: "btn", onclick: () => call(`/vacancies/${v.id}/letter`, { action: "write" }, "Пишу письмо…"), disabled: busy }, svg(ICON.pen, 16), "Написать письмо")]);
  };
  const pasteText = () => {
    const ta = autosize(h("textarea", { class: "edit", placeholder: "Текст вакансии целиком" }), 420);
    return [h("p", { style: "margin:0 0 10px;color:var(--hint)" }, (v.job && v.job.error) || "Нужен текст вакансии."), ta,
      h("div", { class: "row-btns" }, v.url ? h("button", { class: "btn ghost", onclick: () => openLink(v.url) }, "Открыть сайт") : null,
        h("button", { class: "btn", onclick: () => call(`/vacancies/${v.id}/text`, { text: ta.value }, "Сохраняю…") }, "Написать письмо"))];
  };
  const startEdit = () => {
    haptic();
    mainButton(null);
    const ta = autosize(h("textarea", { class: "edit" }), 520);
    ta.value = v.letter;
    letterCard.replaceChildren(h("h3", {}, "Правка письма"), ta,
      h("div", { class: "row-btns" },
        h("button", { class: "btn ghost", onclick: () => { showLetter(); copyMain(); } }, "Отмена"),
        h("button", { class: "btn", onclick: () => call(`/vacancies/${v.id}/letter`, { text: ta.value }, "Сохраняю…") }, svg(ICON.check, 16), "Сохранить")));
    setTimeout(() => ta.focus(), 50);
  };
  showLetter();

  /* chat */
  const factsBlock = (m) => {
    const box = h("div", { class: "facts" });
    if (m.facts_state === "saved") {
      box.append(h("div", {}, "✓ Запомнил в профиль: " + m.facts.join("; ")),
        h("button", { class: "m-link", onclick: () => call(`/vacancies/${v.id}/rescore`, {}, "Пересчитываю…") }, "Пересчитать оценку с учётом этого"));
    } else {
      box.append(h("div", { class: "f-q" }, "Запомнить о тебе для следующих писем?"),
        h("ul", {}, m.facts.map((f) => h("li", {}, f))),
        h("div", { class: "f-btns" },
          h("button", { class: "rw on", disabled: busy, onclick: () => call(`/vacancies/${v.id}/chat/${m.id}/facts`, { save: true }, "Запоминаю…") }, "Запомнить"),
          h("button", { class: "rw", disabled: busy, onclick: () => call(`/vacancies/${v.id}/chat/${m.id}/facts`, { save: false }, "…") }, "Не надо")));
    }
    return box;
  };
  const msgs = h("div", { class: "msgs" });
  if (!v.chat.length && !opts.mine) {
    msgs.append(h("div", { class: "chat-hint" }, "Напиши, что поменять или спроси совета. Например: «убери про Битрикс», «добавь, что я знаю английский», «почему ты начал так?»"));
  }
  for (const m of v.chat) {
    if (m.role === "edit") { msgs.append(h("div", { class: "m-note" }, m.text)); continue; }
    const bubble = h("div", { class: "m " + (m.role === "user" ? "me" : "ai") }, m.text);
    if (m.role === "assistant" && m.letter_id) {
      const isCurrent = m.letter_id === v.letter_id;
      bubble.append(h("div", { class: "m-tag" }, isCurrent ? "✍️ Это текущая версия письма" : "✍️ Обновил письмо",
        !isCurrent ? h("button", { class: "m-link", onclick: () => call(`/vacancies/${v.id}/letter/restore`, { letter_id: m.letter_id }, "Возвращаю…") }, "Вернуть эту версию") : null));
    }
    if (m.facts && m.facts.length && m.facts_state !== "dismissed") bubble.append(factsBlock(m));
    msgs.append(bubble);
  }
  if (opts.mine) msgs.append(h("div", { class: "m me" }, opts.mine));
  if (opts.typing) msgs.append(h("div", { class: "m ai typing" }, h("i"), h("i"), h("i")));
  const input = autosize(h("textarea", { class: "composer-in", rows: "1", placeholder: v.letter ? "Что поменять в письме?" : "Спроси что-нибудь о вакансии", disabled: busy }), 140);
  input.value = drafts[v.id] || "";
  input.addEventListener("input", () => { drafts[v.id] = input.value; });
  input.addEventListener("focus", () => mainButton(null));
  input.addEventListener("blur", () => setTimeout(copyMain, 150));
  input.addEventListener("keydown", (e) => { if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) send(input.value); });
  const chatCard = h("div", { class: "card" },
    h("h3", {}, "Доработать с ИИ"),
    msgs,
    v.letter ? h("div", { class: "rewrites" }, Object.entries(REWRITE).map(([quick, label]) =>
      h("button", { class: "rw", disabled: busy, onclick: () => call(`/vacancies/${v.id}/chat`, { quick }, "Думаю…", QUICK_TEXT[quick]) }, label))) : null,
    h("div", { class: "composer" }, input,
      h("button", { class: "send", "aria-label": "Отправить", disabled: busy, onclick: () => send(input.value) }, svg(ICON.send, 18))));

  /* fit + description */
  const fit = v.fit_score != null || v.gaps.length || v.stop_words.length
    ? h("div", { class: "card" }, h("h3", {}, "Насколько подходит",
          h("button", { class: "icon-btn", disabled: busy, onclick: () => call(`/vacancies/${v.id}/rescore`, {}, "Пересчитываю…") }, "↻ Пересчитать")),
        v.fit_score != null ? h("div", { class: "fit", style: `--sc:${scoreColor(v.fit_score)}` },
          h("div", { class: "big" }, v.fit_score, h("small", {}, "/10")),
          v.fit_summary ? h("p", {}, v.fit_summary) : null) : null,
        v.criteria.length ? bars(v.criteria) : null,
        v.gaps.length ? [h("div", { class: "gaps-t" }, "Чего нет в резюме"), h("ul", { class: "gaps" }, v.gaps.map((g) => h("li", {}, g)))] : null,
        v.stop_words.length ? h("div", { class: "warn" }, "⚠️ Стоп-слова: " + v.stop_words.join(", ")) : null,
        v.has_resume ? null : h("div", { class: "hint-s" }, "Оценка примерная: резюме ещё нет. ",
          h("button", { class: "m-link", style: "font-size:13px", onclick: renderResume }, "Добавить резюме")))
    : null;
  const desc = h("div", { class: "desc" }, v.description);
  const descCard = v.description ? h("div", { class: "card" }, h("h3", {}, "Текст вакансии"), desc) : h("span");
  requestAnimationFrame(() => clampText(desc, descCard));

  const screen = h("div", { class: "screen" },
    h("div", { class: "d-head" },
      h("h1", {}, v.title || "Вакансия"),
      v.company ? h("div", { class: "company" }, v.company) : null,
      v.salary ? h("div", { class: "salary" }, v.salary) : null,
      h("div", { class: "links" },
        v.url ? h("a", { href: v.url, onclick: (e) => { e.preventDefault(); openLink(v.url); }, style: "display:inline-flex;gap:5px;align-items:center" }, svg(ICON.ext, 15), host(v.url)) : null,
        h("span", {}, "добавлена " + when(v.created_at)))),
    letterCard,
    h("div", { class: "card" }, h("h3", {}, asked[v.id] && v.status === "new" ? "Получилось отправить?" : "Статус"),
      h("div", { class: "statuses" }, Object.entries(STATUS).map(([id, m]) =>
        h("button", { class: "st" + (v.status === id ? " on" : ""), style: `--c:${m.c}`, onclick: () => setStatus(id) }, id === "applied" ? "Отправлено" : m.label)))),
    v.letter ? chatCard : null, fit, descCard);
  const y = window.scrollY;
  app.replaceChildren(screen); chrome();
  window.scrollTo(0, y);

  if (v.letter && !mainButton(busy ? opts.pending : mainText, busy ? () => {} : mainAct, { progress: busy, disabled: busy })) {
    letterCard.append(h("button", { class: "btn", style: "margin-top:14px", disabled: busy, onclick: mainAct }, mainText));
  } else if (!v.letter) mainButton(null);
}
function flashLetter() {
  const el = document.getElementById("letter");
  if (!el) return;
  el.classList.remove("flash"); void el.offsetWidth; el.classList.add("flash");
}


/* ---------- add ---------- */
function renderAdd() {
  current = "add";
  backButton(goHome); chrome();
  const ta = h("textarea", { placeholder: "https://hh.ru/vacancy/…\n\nили весь текст вакансии", autofocus: true });
  const err = h("div", { class: "err" });
  const submit = () => {
    const text = ta.value.trim();
    if (!text) { haptic("error"); ta.focus(); return; }
    runAdd(text);
  };
  const update = () => mainButton("Разобрать и написать письмо", submit, { disabled: !ta.value.trim() });
  ta.addEventListener("input", update);
  const screen = h("div", { class: "screen" },
    h("h2", { class: "add-t" }, "Новая вакансия"),
    h("p", { class: "add-p" }, "Вставь ссылку или текст — я оценю, насколько она подходит, и напишу письмо."),
    ta, err,
    h("div", { class: "tips" }, "Ссылки с hh.ru, superjob, habr career и большинства сайтов открываются сами. Если сайт не пускает — скопируй текст вакансии целиком."));
  if (!mainButton("Разобрать и написать письмо", submit, { disabled: true })) screen.append(h("button", { class: "btn", onclick: submit }, "Разобрать и написать письмо"));
  mount(screen);
  update();
  setTimeout(() => ta.focus(), 250);
  renderAdd.err = err; renderAdd.ta = ta;
}
async function runAdd(text) {
  haptic();
  const s1 = h("li", { class: "on" }, h("span", { class: "dot" }), "Читаю вакансию");
  const s2 = h("li", {}, h("span", { class: "dot" }), "Оцениваю и пишу письмо");
  mainButton(null);
  backButton(null);
  mount(h("div", { class: "screen" }, h("h2", { class: "add-t" }, "Секунду…"),
    h("p", { class: "add-p" }, "Письмо обычно готово за 10–30 секунд."), h("div", { class: "card" }, h("ul", { class: "steps" }, s1, s2))));
  const done = (li) => { li.className = "done"; li.firstChild.replaceChildren(svg(ICON.check, 14)); };
  try {
    const { id, duplicate } = await api("/vacancies", { method: "POST", body: { text } });
    done(s1);
    if (duplicate) { toast("Эта вакансия уже есть"); openVacancy(id); return; }
    s2.className = "on";
    try { patchCached(await api(`/vacancies/${id}/letter`, { method: "POST", body: { action: "write" } })); done(s2); haptic("ok"); }
    catch (e) { toast(e.message); }
    openVacancy(id);
  } catch (e) {
    haptic("error");
    renderAdd();
    renderAdd.ta.value = text;
    renderAdd.err.textContent = e.message;
    mainButton("Разобрать и написать письмо", () => runAdd(renderAdd.ta.value.trim()));
  }
}
