import {styledText, $, ui, el, group, button, note, modal, details, pre, close} from "./controls.js";

function excerpt(original, [start, size]) {
  const quote = el("div","sim-quote");
  const entities = (original.entities || []).flatMap(mark => {
    const left = Math.max(start, mark.offset);
    const right = Math.min(start + size, mark.offset + mark.length);
    return left < right ? [{...mark,offset:left-start,length:right-left}] : [];
  });
  styledText(quote,{text:original.text.slice(start,start+size),entities});
  return quote;
}

// Лента восстанавливается из разрешённых событий. Черновики группы не пишем в браузер.
export function groupChat(chat, thread, scrollEnd) {
  const url = "chats/" + chat.id + "/group";
  const panel = $("simulation"), author = $("group-author"), input = $("input");
  let state, busy = false, selected = 101, parent = null, sequence = 0;
  const current = () => ui.studio.current === chat && thread.isConnected;
  const member = () => state.participants.find(p => p.uid === selected);
  const control = (label, action, data = {}, cls = "button") =>
    button(label, () => act(action, data), cls);
  const line = (...children) => group("sim-line", ...children);

  async function refresh() {
    if (busy || !current()) return;
    const stamp = ++sequence;
    try {
      const next = await ui.api(url + "?viewer=" + selected);
      if (!current() || stamp !== sequence) return;
      if (state && next.version !== state.version && $("dialog").open) close();
      state = next;
      render();
    } catch (error) {
      if (current()) panel.replaceChildren(note(error.message), button("Обновить",refresh));
    }
  }

  async function act(action, values = {}) {
    if (busy || !current()) return;
    busy = true;
    ++sequence;
    if ($("dialog").open) close();
    panel.setAttribute("aria-busy","true");
    const status = el("span","sim-progress","Обрабатываю событие…");
    status.setAttribute("role","status");
    author.append(status);
    input.disabled = true;
    const picker = author.querySelector("select");
    if (picker) picker.disabled = true;
    ui.inputs();
    try {
      const notice = state.notice?.uid === selected ? state.notice.nonce : undefined;
      const next = await ui.api(url, "POST", {action, uid:selected, version:state.version, notice, ...values});
      if (!current()) return;
      state = next;
      if (action === "say") input.value = "";
      if (["say","sticker","revoke"].includes(action)) parent = null;
      render();
      if (action === "say") input.focus();
    } catch (error) {
      busy = false;
      await refresh();
      throw error;
    } finally {
      busy = false;
      if (current()) {
        panel.removeAttribute("aria-busy");
        if (picker) picker.disabled = false;
        status.remove();
        ui.inputs();
      }
    }
  }

  function compose() {
    const person = member();
    const select = el("select","sim-person");
    select.setAttribute("aria-label","Отправитель");
    for (const p of state.participants) select.add(new Option(p.name, p.uid, false, p.uid === selected));
    select.onchange = () => {
      if (busy) return;
      selected = Number(select.value);
      delete state.notice;
      refresh();
      input.value = "";
      parent = null;
      compose();
      sidebar();
      input.focus();
    };
    input.placeholder = person.name + " пишет в группу…";
    const reply = state.messages.find(m => m.id === parent);
    if (!reply) parent = null;
    author.replaceChildren(line(select, el("small","",person.allowed ? "Есть согласие" : "Без согласия"),
      control("Стикер","sticker",{parent},"link")));
    if (reply) {
      const cancel = button("Отменить",()=>{parent=null;compose();input.focus();},"link");
      const preview = excerpt(reply,[0,60]);
      preview.prepend("Ответ · ");
      author.append(line(preview,cancel));
    }
    ui.inputs();
  }

  function sidebar() {
    const p = member();
    const change = p.allowed ? control("Отозвать согласие","revoke") : control("Разрешить","grant",{},"primary");
    const privacy = group("sim-section",el("h3","","Участие · "+p.name),
      note(p.allowed ? "Лиза учитывает новые тексты. При отзыве они удалятся из архива группы." :
        "С согласия участника тексты попадут в архив и могут уйти модели. Используй вымышленные данные."),
      line(change, p.allowed ? null : control("Не сейчас","later",{},"link")));
    panel.replaceChildren(privacy, group("sim-section",el("h3","","Права Лизы"),
      note(state.admin ? "Упомяни @lisa_studio_bot или ответь на реплику Лизы." : "Обратись через @lisa_studio_bot или нажми «Ответить» под репликой Лизы."),
      state.admin ? control("Снять права администратора","member") : control("Сделать администратором","admin")));
    if (state.notice?.uid === p.uid) {
      const terms = () => modal("Условия участия", ...state.notice.terms.split("\n\n").map(t=>note(t)),
        line(button("Назад",close,"link"), control("Разрешить","grant",{},"primary")));
      const cover = el("details", "sim-mirror");
      const photo = el("img");
      photo.src = "/start-mirror.jpg";
      photo.alt = "Зеркальце Лизы";
      cover.append(el("summary","","Открыть фото под спойлером"), photo);
      privacy.replaceChildren(el("h3","","Видит только " + p.name));
      const words = state.notice.reminder ? "видеть и помнить" : "увидеть и помнить";
      const [before, after] = state.notice.text.split(words);
      const caption = note("");
      caption.append(before, button(words,terms,"link"), after);
      if (state.notice.reminder) privacy.append(caption);
      else privacy.append(cover, caption, line(control("Разрешить","directGrant",{},"primary")));
    }
    const quiet = Math.ceil(state.quiet/60);
    const reason = state.burst ? "Порог разговора достигнут" : state.count >= state.target ?
          "Достигнут порог наблюдения" : "Порог пока не достигнут";
    const clock = group("sim-section",el("h3","","Время группы"),
      el("div","sim-clock",state.time + " МСК"),
      group("sim-times",...[1, 15, 19, 20].map(n=>control("+"+n+" мин","advance",{minutes:n}))),
      control("До воскресенья, 07:00","advance",{minutes:"sunday"},"link"));
    if (state.admin) {
      const eligible = state.participants.filter(person=>person.allowed).length;
      clock.append(note(reason + (quiet ? " · до конца паузы "+quiet+" мин" : " · пауза прошла")),
        el("div","sim-stat",state.burst ? "12 сообщений от двух участников ✓" :
          "За 20 минут · "+state.window+"/12 сообщений, участников "+state.authors+"/2"),
        el("div","sim-stat","С последней реплики Лизы · "+state.count+"/"+state.target));
      if (!state.burst) clock.append(eligible >= 2 ? control("Добавить 12 пробных реплик","sample",{},"link") :
        note("Для примера беседы дай согласие от имени двух участников."));
    }
    panel.append(clock, group("sim-section",el("h3","","Выбор адресата"),
      note("Лиза выберет реплику для ответа. В группе ничего не появится."),
      line(control("Вопрос","choose",{mode:"question"}),control("Стихи","choose",{mode:"poem"}))));
    panel.append(group("sim-section",el("h3","","После обслуживания"),
      note("Пример общего ответа на доступные сообщения с последней реплики Лизы. Лента останется без изменений."),
      control("Проверить возвращение","return")));
    if (state.edition_note) panel.append(note("Последняя проба. " + state.edition_note));
    if (state.trace.length) panel.append(button("Инспектор · последний запрос",()=>{
      modal("Групповой запрос", note("Только для разработчика. Трасса исчезнет после перезапуска или отзыва согласия."),
        ...state.trace.map(step=>details(step.label+" · "+step.status,pre(step))));
    },"link"));
  }

  function message(m) {
    const speaker = m.uid ? m.label : "Лиза";
    const meta = [!m.uid && m.label,m.mask,m.time].filter(Boolean).join(" · ");
    const head = group("speaker",el("b","",speaker),el("small","",meta));
    const item = group("sim-message",head);
    const original = m.parent && state.messages.find(r=>r.id === m.parent);
    if (original) item.append(excerpt(original,m.quoteRange || [0,100]));
    const answer = el("div","answer");
    styledText(answer, m);
    item.append(answer,button("Ответить",()=>{
      if (busy) return;
      parent = m.id;
      compose();
      input.focus();
    },"link"));
    return item;
  }

  function render() {
    const active = state.stage === "active";
    input.disabled = !active;
    author.replaceChildren();
    panel.replaceChildren();
    thread.replaceChildren();
    if (!active) {
      const left = state.stage === "left";
      const box = group("sim-invite",el("h2","",left ? "Лиза вышла из группы" : "Приглашение владельцу"),
        note(left ? "Для возвращения Лизы потребуется новое разрешение." :
          state.invitation || "Саша приглашает Лизу в группу. До одобрения Лиза молчит и не записывает беседу."),
        left ? control("Пригласить снова","invite") :
          line(control("Разрешить","allow",{},"primary"),control("Отклонить","deny")));
      thread.append(box);
      panel.append(el("h3","","Виртуальная группа"),note("Здесь можно разыграть разговор без Telegram. Время меняется вручную. Для ответов используется выбранная модель."));
      ui.inputs();
      return;
    }
    sidebar();
    compose();
    thread.append(...state.messages.map(message));
    if (state.info) {
      const notice = note(state.info);
      notice.setAttribute("role","status");
      thread.append(notice);
    }
    scrollEnd();
  }

  return {refresh,send:async()=>{
    if (!busy && state?.stage === "active" && input.value.trim()) {
      await act("say",{text:input.value.trim(),parent});
    }
  }};
}
