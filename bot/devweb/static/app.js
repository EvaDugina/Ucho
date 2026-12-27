import {setupGuide} from "./guide.js";
import {info} from "./help.js";
import {styledText, ui, update, modal, close, note, button, row, manualMask} from "./controls.js";
import {page} from "./studio.js";
import {actions, forgetArena} from "./lab.js";
import {setupEditor} from "./editor.js";
import {openDiary,openCollection} from "./books.js";
import {groupChat} from "./simulation.js";

const $ = id => document.getElementById(id);
export function element(tag, cls, value) {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (value !== undefined) node.textContent = value;
  return node;
}
export async function api(path, method = "GET", data) {
  const options = {method};
  if (method !== "GET") {
    options.headers = {"Content-Type": "application/json"};
    options.body = JSON.stringify(data ?? {});
  }
  const response = await fetch("/api/" + path, options);
  if (!response.ok) {
    const error = new Error((await response.text()) || "Стенд недоступен.");
    error.status = response.status;
    throw error;
  }
  return response.json();
}
let timer;
export function notice(text) {
  ($("dialog").open ? $("dialog") : $("main")).append($("notice"));
  $("notice").textContent = text;
  $("notice").hidden = false;
  clearTimeout(timer);
  timer = setTimeout(() => $("notice").hidden = true, 6000);
}
const studio = {chats: [], current: null, models: {}, source: null};
let sending = false;
let draftMask = "";
let editor;
let thread;
let mode = "owner", simulation;
const roleNames = {owner:"Владелец", public:"Обычный пользователь", group:"Группа"};
function chooseMode(value) {
  mode = value;
  $("workspace").classList.toggle("simulating", mode === "group");
  $("simulation").hidden = $("group-author").hidden = mode !== "group";
  $("chat-modes").hidden = !studio.commands?.liza || Boolean(studio.current);
  for (const item of $("chat-modes").children) item.setAttribute("aria-pressed", item.dataset.mode === mode);
  $("public-start").hidden = mode !== "public";
  document.querySelector(".quick").hidden = mode !== "owner";
  $("command-toggle").parentElement.hidden = mode === "group";
  for (const item of $("commands").children) item.hidden = mode !== "owner" && item.dataset.cmd !== "pebble";
  $("breadcrumb").textContent = "Чат с Лизой · " + roleNames[mode];
  $("input").placeholder = mode === "group" ? "Сообщение в группу…" : "Напиши Лизе…";
  $("input").disabled = mode === "group";
  hideCommands();
}
const draftKey = id => "ucho-draft-" + (id || "new");
function storeDraft() {
  if (mode === "group") return;
  const key=draftKey(studio.current?.id);
  const text=$("input").value;
  try {
    if(text || draftMask)sessionStorage.setItem(key,JSON.stringify({text,mask:draftMask}));
    else sessionStorage.removeItem(key);
  } catch { notice("Браузер не смог сохранить черновик сообщения."); }
}
function loadDraft(id) {
  let data;
  try { data=JSON.parse(sessionStorage.getItem(draftKey(id))); } catch {}
  $("input").value=data?.text || "";
  draftMask="";
  inputs();
}
function discardDraftsExcept(chats) {
  const keep=new Set(chats.map(c=>draftKey(c.id)));
  keep.add(draftKey(null));
  for(const k of Object.keys(sessionStorage)) {
    if(k.startsWith("ucho-draft-") && !keep.has(k))sessionStorage.removeItem(k);
  }
}
function syncChats(chats) {
  if(studio.current && !chats.some(c=>c.id===studio.current.id)) removeChat(studio.current.id);
  studio.chats=chats.map(c=>c.id===studio.current?.id ? Object.assign(studio.current,c) : c);
  discardDraftsExcept(chats);
}
function removeChat(id) {
  sessionStorage.removeItem(draftKey(id));
  studio.chats=studio.chats.filter(c=>c.id!==id);
  if(studio.current?.id===id) {
    $("books").hidden=true;
    if ($("dialog").open) close();
    studio.source?.close();
    studio.current=studio.source=null;
    sessionStorage.removeItem("ucho-chat");
    simulation = null;
    $("simulation").replaceChildren();
    $("group-author").replaceChildren();
    chooseMode("owner");
    thread.replaceChildren();
    $("workspace").classList.add("empty");
    loadDraft(null);
  }
  forgetArena(id);
  historyList();
}
function setPanel(name) {
  $("books").hidden = true;
  for (const panel of ["login", "workspace", "editor", "page"]) $(panel).hidden = panel !== name;
  document.querySelectorAll("[data-panel]").forEach(n => n.classList.toggle("active", n.dataset.panel === ui.panel));
  $("breadcrumb").textContent = name === "editor" ? "Редактор промптов" : "Чат с Лизой · " + roleNames[mode];
  document.body.classList.remove("drawer-open");
}
function historyList() {
  if (ui.panel === "history" && !document.hidden) ui.refreshHistory?.();
}
function canLeave() {
  if (ui.dirty && !window.confirm("Закрыть без сохранения?")) return false;
  ui.dirty = false;
  return editor.canLeave();
}
async function navigate(name, options = {}) {
  if (!canLeave()) return;
  ui.panel = name;
  if (name === "workspace") {
    setPanel(name);
    return;
  }
  setPanel(name === "editor" ? "editor" : "page");
  if (name === "editor") {
    await editor.open(options.path);
    return;
  }
  const header = document.querySelector('[data-panel="' + name + '"]');
  $("breadcrumb").textContent = header.textContent;
  $("page").scrollTop = 0;
  await page(name, options);
}
function updateChat(info) {
  const chat = studio.chats.find(c => c.id === info.id);
  const meta = {model: info.model, title: info.title, voiceName:info.voiceName, reactionMask:info.reactionMask,
    lastAt:info.lastAt,expiresAt:info.expiresAt,diaryEnabled:info.diaryEnabled};
  if (chat) Object.assign(chat, meta);
  if(studio.current?.id===info.id) {
    Object.assign(studio.current,meta);
    $("model").value=info.model;
    inputs();
  }
  historyList();
}
function inputs() {
  const mask = $("mask");
  if (ui.data) mask.value = manualMask(ui.data);
  mask.disabled = true;
  mask.closest("label").title = "Маска Лизы";
  mask.setAttribute("aria-label", "Маска Лизы");
  $("send").disabled = sending || $("input").disabled || !$("input").value.trim();
}
function fresh() {
  if (!canLeave()) return;
  selectChat(null);
}
function selectChat(chat) {
  ui.panel = "workspace";
  $("diary-status").hidden=true;
  studio.source?.close();
  studio.current = chat;
  simulation = null;
  $("simulation").removeAttribute("aria-busy");
  $("simulation").replaceChildren();
  $("group-author").replaceChildren();
  chooseMode(chat?.mode || "owner");
  sessionStorage.setItem("ucho-chat", chat?.id || "");
  setPanel("workspace");
  $("model").value = chat?.model || Object.keys(studio.models)[0];
  hideCommands();
  loadDraft(chat?.id);
  thread = element("div", "thread");
  $("timeline").replaceChildren(thread);
  $("workspace").classList.add("empty");
  historyList();
  if (!chat) return;
  if (chat.mode === "group") {
    $("workspace").classList.remove("empty");
    simulation = groupChat(chat, thread, scrollEnd);
  }
  const source = new EventSource("/api/chats/" + chat.id + "/events");
  studio.source = source;
  function on(name, fn) {
    source.addEventListener(name, event => {
      if (studio.source === source) fn(JSON.parse(event.data));
    });
  }
  on("info",updateChat);
  on("group", () => simulation?.refresh());
  on("warning",notice);
  on("deleted",()=>{
    removeChat(chat.id);
    notice("Чат удалён или срок хранения истёк.");
  });
  let waiting = null;
  on("snapshot", state => {
    if (chat.mode === "group") {
      updateChat(state);
      simulation.refresh();
      return;
    }
    waiting = state.waiting;
    if (state.cleared) {
      if ($("dialog").open) close();
      forgetArena(chat.id);
      sessionStorage.removeItem(draftKey(chat.id));
      loadDraft(chat.id);
    }
    thread.replaceChildren(...state.turns.map(turn => renderTurn(turn, waiting)));
    updateChat(state);
    $("workspace").classList.toggle("empty", !state.turns.length);
    scrollEnd();
  });
  on("turn", turn => {
    if (turn.status === "готово" && turn.voiceName) {
      if (chat.voiceName !== turn.voiceName) {
        chat.voiceName = turn.voiceName;
        historyList();
      }
    }
    const follow = nearEnd();
    const previous = $("turn-" + turn.id);
    const next = renderTurn(turn, waiting);
    const error=turn.steps.findLast(s=>s.error);
    if(error && turn.status==="ошибка") paintConnection({ok:false,detail:error.result});
    if(turn.status==="готово" && turn.steps.some(s=>s.provider && s.status==="готово"))
      paintConnection({ok:true,detail:"Модель ответила на последний запрос."});
    if (previous) previous.replaceWith(next);
    else thread.append(next);
    $("workspace").classList.remove("empty");
    if (follow || !previous) scrollEnd();
  });
  on("waiting", frame => {
    waiting = frame.text ? frame : null;
    const box = $("waiting-" + frame.id);
    if (box) {
      const follow = nearEnd();
      renderFinding(box, waiting);
      if (follow) scrollEnd();
    }
  });
  on("preview", patch => {
    const box = $("preview-" + patch.id);
    if (box) {
      const follow = nearEnd();
      box.textContent = patch.text;
      if (follow) scrollEnd();
    }
  });
  source.onerror = () => {
    if (studio.source === source && ui.panel === "workspace") $("breadcrumb").textContent = "Восстанавливаем соединение…";
    if (source.readyState===EventSource.CLOSED && studio.source===source) {
      api("chats").then(rows=>{
        if(studio.source===source && !rows.some(c=>c.id===chat.id))removeChat(chat.id);
      }).catch(e=>notice(e.message));
    }
  };
  source.onopen = () => { if (!$("workspace").hidden) $("breadcrumb").textContent = "Чат с Лизой · " + roleNames[mode]; };
}
function nearEnd() {
  const list = $("timeline");
  return list.scrollHeight - list.scrollTop - list.clientHeight < 90;
}
function scrollEnd() {
  const list = $("timeline");
  list.scrollTop = list.scrollHeight;
}
async function copyText(text) {
  if (navigator.clipboard?.writeText) return navigator.clipboard.writeText(text);
  // На телефоне студия открывается по локальному HTTP без Clipboard API.
  const field = element("textarea", "sr");
  field.readOnly = true;
  field.value = text;
  const focused = document.activeElement;
  document.body.append(field);
  try {
    field.focus({preventScroll:true});
    field.select();
    if (!document.execCommand("copy")) throw new Error("Копирование недоступно");
  } finally {
    field.remove();
    focused?.focus({preventScroll:true});
  }
}
function copyMessage(text, label) {
  const btn = $("copy-message").content.firstElementChild.cloneNode(true);
  const icon = btn.querySelector("use");
  let reset;
  function showCopied(copied) {
    btn.title = copied ? "Скопировано" : label;
    btn.setAttribute("aria-label", btn.title);
    btn.classList.toggle("copied", copied);
    icon.setAttribute("href", copied ? "/icons.svg#check" : "/icons.svg#copy");
  }
  showCopied(false);
  btn.onclick = async () => {
    try {
      await copyText(text);
      clearTimeout(reset);
      showCopied(true);
      reset = setTimeout(() => showCopied(false), 1500);
    } catch {
      notice("Не удалось скопировать. Выдели текст и скопируй его вручную.");
    }
  };
  return btn;
}
function renderFinding(box, frame) {
  if (frame?.form === "folder" || frame?.form === "spoiler") {
    box.replaceChildren();
    styledText(box, frame);
  } else if (frame?.kind === "system") {
    const [title, caption] = frame.text.split("\n");
    box.replaceChildren(document.createTextNode(title), element("span", "system-caption", caption));
  } else {
    box.textContent = frame?.text || "";
  }
}

function renderTurn(turn, waiting) {
  const node = element("article", "turn");
  node.id = "turn-" + turn.id;
  if (!turn.variant && !turn.confirmed) {
    node.append(element("div", "user-text", turn.input), copyMessage(turn.input, "Скопировать своё сообщение"));
  }
  if (mode === "public" && turn.status === "готово" && !turn.messages.length && !turn.steps.length) {
    node.append(element("small", "status", "Команда недоступна обычному пользователю."));
    return node;
  }
  const tools = turn.steps.length ? actions(mode === "public" ? {...turn,task:null} : turn,
    {chat: studio.current.id, turn: turn.id}) : null;
  const speaker = element("div", "speaker");
  speaker.append(element("b", "", "Лиза"));
  if (turn.steps.length) {
    const voice = turn.voice || turn.mask;
    const meta = [studio.models[turn.model], turn.voiceName || (voice && voice[0].toUpperCase() + voice.slice(1))].filter(Boolean);
    if (turn.dispositionName) meta.push(turn.dispositionName);
    speaker.append(element("small", "", meta.join(" · ")));
  }
  node.append(speaker);
  if (turn.partial) {
    node.append(element("div", "preview", turn.partial), copyMessage(turn.partial, "Скопировать часть ответа"),
      element("small", "status", "Ответ прерван"));
  }
  for (const message of turn.messages) {
    if (message.sticker) {
      const sticker = element("img", "mirror-sticker");
      sticker.alt = "Зеркальце Лизы";
      sticker.width = 196;
      sticker.height = 147;
      sticker.onerror = () => sticker.remove();
      sticker.src = message.sticker;
      node.append(sticker);
      continue;
    }
    const answer = element("div", message.preformatted ? "answer poem" : "answer");
    if (message.quote) {
      const quote = element("div", "sim-quote");
      styledText(quote, message.quote);
      answer.append(quote);
    }
    if (message.photo) {
      const photo = element("img");
      photo.src = message.photo;
      photo.alt = "Зеркальце Лизы";
      answer.append(photo);
    }
    if (message.text) styledText(answer, message);
    node.append(answer);
    if (message.text) {
      const copy = copyMessage(message.text, "Скопировать ответ Лизы");
      if (tools && turn.status === "готово" && message === turn.messages.at(-1)) tools.prepend(copy);
      else node.append(copy);
    }
    if (message.buttons) {
      const menu = element("div", "menu-buttons");
      if (message.contextMenu) {
        menu.classList.add("context-menu");
        menu.setAttribute("role", "group");
        menu.setAttribute("aria-label", "Контекст Лизы");
      }
      const moods = turn.dispositionName && element("div", "mood-buttons");
      if (moods) {
        moods.setAttribute("role", "group");
        moods.setAttribute("aria-label", "Новый вариант с выбранной маской");
      }
      for (const item of message.buttons) {
        const button = element("button", "", item.label);
        if (message.contextMenu && /^[✓○] /.test(item.label)) {
          button.setAttribute("aria-pressed", String(item.label.startsWith("✓")));
        }
        if (/^ctx:(save|write|redo)/.test(item.value)) button.classList.add("context-confirm");
        button.onclick = () => submit({menu: message.id, value: item.value});
        if (moods && item.mood) {
          if (item.mood === turn.disposition) {
            button.setAttribute("aria-current", "true");
            button.title = "Написать ещё раз в том же настроении";
          }
          moods.append(button);
        } else {
          menu.append(button);
        }
      }
      if (moods?.childElementCount) {
        menu.classList.add("mood-menu");
        menu.append(element("small", "", "«Ещё вариант» меняет настроение"), moods);
      }
      node.append(menu);
      if (message.contextMenu) {
        const credit = element("small", "weather-credit", "Погода · ");
        for (const [name,url] of [["Open-Meteo","https://open-meteo.com/"],
          ["CC BY 4.0","https://creativecommons.org/licenses/by/4.0/"]]) {
          const link = element("a", "", name);
          link.href = url;
          link.target = "_blank";
          link.rel = "noreferrer";
          credit.append(link);
        }
        node.append(credit);
      }
    }
  }
  const preview = element("div", "preview", turn.preview);
  preview.id = "preview-" + turn.id;
  node.append(preview);
  if (turn.status === "выполняется") {
    const finding = element("div", "waiting");
    if (waiting?.id === turn.id) renderFinding(finding, waiting);
    finding.id = "waiting-" + turn.id;
    node.append(finding);
  }
  if (turn.status !== "готово") {
    const label = turn.status === "выполняется" ? (turn.steps.at(-1)?.label || "Обработка") + "…" : turn.status;
    node.append(element("small", "status", label));
  }
  if (turn.retryable) node.append(button("Повторить",()=>submit({retry:turn.id}),"button retry"));
  if (tools) node.append(tools);
  return node;
}
async function submit(button) {
  if (sending || (!button && !$("input").value.trim())) return;
  if (mode === "group") {
    if (!button && simulation) await simulation.send().catch(err => notice(err.message));
    return;
  }
  const model = $("model").value;
  const mask = $("mask").disabled ? null : $("mask").value || null;
  const original = $("input").value;
  const text = original.trim();
  sending = true;
  inputs();
  try {
    let chat = studio.current;
    if (!chat) {
      chat = await api("chats", "POST", {mode});
      studio.chats.unshift(chat);
      const pending = sessionStorage.getItem(draftKey(null));
      if(pending)sessionStorage.setItem(draftKey(chat.id),pending);
      sessionStorage.removeItem(draftKey(null));
      if (!studio.current && ui.panel === "workspace") {
        selectChat(chat);
        $("model").value = model;
      } else if (!studio.current) {
        loadDraft(null);
      }
    }
    if (!button && text.toLowerCase()==="/dnevnik" && chat.diaryEnabled) $("diary-status").hidden=false;
    const result = await api("chats/" + chat.id + "/messages", "POST", {model, mask, ...(button || {text})});
    updateChat(result.chat);
    if (result.diary) {
      if (studio.current?.id === chat.id && $("input").value === original && result.diary !== "disabled") {
        $("input").value = "";
        storeDraft();
      }
      await openDiary(chat.id,result.diary);
      return;
    }
    if (studio.current?.id === chat.id && !button && $("input").value===original) {
      $("input").value = "";
      draftMask = $("mask").value = "";
      storeDraft();
      $("input").focus();
    } else if(!button && studio.current?.id!==chat.id) {
      const saved = sessionStorage.getItem(draftKey(chat.id));
      if(saved && JSON.parse(saved).text===original)sessionStorage.removeItem(draftKey(chat.id));
    }
  } catch (err) {
    notice(err.message);
  } finally { $("diary-status").hidden=true; sending = false; inputs(); }
}
function pickCommand(cmd, send) {
  $("input").value = cmd;
  hideCommands();
  inputs();
  storeDraft();
  $("input").focus();
  if (send) submit();
}
function drawer() {
  if (matchMedia("(max-width:760px)").matches) document.body.classList.toggle("drawer-open");
  else document.body.classList.toggle("collapsed");
}
function paintConnection(state) {
  const b=$("connection");
  b.dataset.state = state.ok ? "ok" : "issue";
  b.title = state.detail;
  b.lastElementChild.textContent = ui.studio.provider+(state.ok?"":" · проверить");
  b.setAttribute("aria-label","Проверить связь с API. "+state.detail);
}
let checking;
function checkAPI(){
  if(checking) return checking;
  const b=$("connection");
  b.dataset.state="checking";
  b.lastElementChild.textContent="Проверка…";
  checking=api("provider").catch(()=>({ok:false,detail:"Стенд не отвечает. Обнови страницу."}))
    .then(state=>{paintConnection(state); return state;}).finally(()=>{checking=null;});
  return checking;
}
$("connection").onclick=async()=>{
  const state=await checkAPI();
  const list=Object.entries(studio.models).map(([id,name])=>{
    const wire=studio.provider==="AITunnel"?id.split("/")[1]:id;
    return note(name+" · "+(state.models?.includes(wire)?"в каталоге":"нет в ответе каталога"));
  });
  modal("Связь с API",element("h3","",studio.provider),note(state.detail),
    ...(state.ok ? list : []),note(state.attempts===2 ? "После сбоя связи каталог проверен повторно. Генерация не запускалась." : ""),
    note(state.ms ? "Время проверки · "+state.ms+" мс":""),
    row(button("Проверить снова",()=>$("connection").onclick()),button("Открыть справку",()=>ui.guide("errors"),"link")));
};
async function boot() {
  Object.assign(ui, {api, notice, inputs, studio, go: navigate, chat: selectChat, canLeave, copyText,
    syncChats,updateChat,removeChat});
  editor = setupEditor(() => navigate("workspace"));
  try {
    const params = new URLSearchParams(location.hash.slice(1));
    const key = params.get("key");
    if (key) {
      history.replaceState(null, "", location.pathname);
      await api("login", "POST", {key});
    }
    const data = await api("catalog");
    $("provider-status").hidden = data.llm_ready;
    $("devices").hidden = false;
    $("connect").hidden = data.mobile || !data.wifi;
    syncChats(data.chats);
    setInterval(historyList,5000);
    document.addEventListener("visibilitychange",historyList);
    Object.assign(studio,{models:data.models,commands:data.commands,provider:data.provider});
    update(await api("settings"));
    setupGuide();
    checkAPI();
    for(const [id,label] of [["group","Действие"],["file","Промпт"],["temperature","Температура шага"]]){
      const n=$(id);
      n.previousElementSibling.append(info(label,n));
    }
    $("prompt-text").before(info("Текст промпта",$("prompt-text")));
    $("mask").closest("label").after(info("Маска",$("mask")));
    $("model").closest("label").after(info("Модель",$("model")));
    $("input").before(info("Сообщение Лизе",$("input")));
    $("navigation").hidden = $("publication").hidden = false;
    for (const [id, label] of Object.entries(data.models)) $("model").add(new Option(label, id));
    for (const [command, desc] of Object.entries(data.commands)) {
      const button = element("button");
      button.dataset.cmd = command;
      button.type = "button";
      button.append(element("code", "", "/" + command), element("small", "", desc));
      button.onclick = () => pickCommand("/" + command, false);
      $("commands").append(button);
    }
    selectChat(studio.chats.find(chat => chat.id === sessionStorage.getItem("ucho-chat")) || null);
  } catch (err) {
    setPanel("login");
    $("new-chat").disabled = $("open-editor").disabled = true;
    $("desktop-login").hidden = false;
    if (err.status !== 401 || err.message !== "В этом браузере нужно войти на стенд.") {
      $("login-error").textContent = err.message;
    }
  }
}
$("logout").onclick = async () => {
  if (!canLeave()) return;
  try {
    await api("logout","POST");
    discardDraftsExcept([]);
    sessionStorage.removeItem(draftKey(null));
    sessionStorage.removeItem("ucho-chat");
    location.replace("/");
  }
  catch (err) { notice(err.message); }
};
let countdown;
async function connectPhone() {
  const invitation = await api("pair","POST");
  const image = element("img","phone-qr");
  image.alt = "Одноразовый QR-код для телефона";
  image.src = invitation.png;
  const status = note("");
  const pin = element("p","phone-pin",invitation.code);
  const end = Date.now() + invitation.expires * 1000;
  const tick = () => {
    const left = Math.max(0,Math.ceil((end - Date.now())/1000));
    status.textContent = left ? "Код для одного входа · " + Math.floor(left / 60) + ":" + String(left % 60).padStart(2,"0") :
      "Срок действия кода истёк.";
    if (!left) { image.hidden = pin.hidden = true; clearInterval(countdown); }
  };
  clearInterval(countdown);
  tick();
  countdown = setInterval(tick,1000);
  modal("Подключить телефон",note("Подключи телефон к той же сети Wi-Fi и наведи камеру на QR-код."),
    note("Откроется отдельный временный чат с публичной Лизой. Используй доверенную сеть, соединение по HTTP не зашифровано."),
    image,note("Или открой в браузере телефона"),element("code","",invitation.url),
    note("и введи код"),pin,status,
    row(button("Новый код",connectPhone),button("Отключить телефоны",async () => {
      await api("pair","DELETE"); close(); notice("Все телефоны отключены, выданный код отменён.");
    })),
    note("Доступ к студии действует до 8 часов или до перезапуска. Соединение по HTTP. Используй только доверенную сеть."));
}
$("connect").onclick = () => connectPhone().catch(err=>notice(err.message));
$("collection-open").onclick = () => openCollection(studio.current.id).catch(e=>notice(e.message));
$("diary-open").onclick = () => openDiary(studio.current.id).catch(e=>notice(e.message));
$("new-chat").onclick = fresh;
for (const item of $("chat-modes").children) item.onclick = async () => {
  if (sending || studio.current) return;
  if (item.dataset.mode !== "group") {
    chooseMode(item.dataset.mode);
    $("input").focus();
    return;
  }
  sending = true;
  inputs();
  try {
    const chat = await api("chats", "POST", {mode:"group"});
    studio.chats.unshift(chat);
    if (!studio.current && ui.panel === "workspace") {
      const model = $("model").value;
      selectChat(chat);
      if (model !== chat.model) {
        updateChat(await api("chats/" + chat.id + "/model", "PUT", {model}));
      }
    }
  } catch (error) { notice(error.message); }
  finally { sending = false; inputs(); }
};
$("expand").onclick = $("collapse").onclick = $("backdrop").onclick = drawer;
document.querySelectorAll("[data-panel]").forEach(btn => {
  btn.onclick = () => navigate(btn.dataset.panel).catch(err => notice(err.message));
});
$("dialog").onclose = () => {clearInterval(countdown); $("main").append($("notice")); $("inside").replaceChildren();};
$("copy-login").onclick = async () => {
  try { await copyText($("login-command").textContent); notice("Команда скопирована"); }
  catch { notice("Выдели команду и скопируй её."); }
};
$("input").oninput = () => {inputs();storeDraft();};
$("model").onchange = async () => {
  const chat = studio.current;
  if (!chat) return;
  try {
    updateChat(await api("chats/" + chat.id + "/model", "PUT", {model: $("model").value}));
  } catch (err) { notice(err.message); }
};
$("composer").onsubmit = event => { event.preventDefault(); submit(); };
$("input").onkeydown = event => {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
    event.preventDefault();
    submit();
  }
};
function hideCommands() {
  $("commands").hidden = true;
  $("command-toggle").setAttribute("aria-expanded", "false");
}
function positionCommands() {
  const menu = $("commands");
  if (menu.hidden) return;
  const rect = $("command-toggle").getBoundingClientRect();
  const top = window.visualViewport?.offsetTop || 0;
  const bottom = top + (window.visualViewport?.height || innerHeight);
  const above = rect.top - top - 18;
  const below = bottom - rect.bottom - 18;
  menu.style.maxHeight = Math.max(0,Math.min(360,Math.max(above,below))) + "px";
  menu.style.left = Math.max(12,Math.min(rect.left,innerWidth-menu.offsetWidth-12)) + "px";
  menu.style.top = (above>=below ? rect.top-menu.offsetHeight-6 : rect.bottom+6) + "px";
}
$("command-toggle").onclick = () => {
  if (!$("commands").hidden) return hideCommands();
  $("commands").hidden = false;
  $("commands").scrollTop = 0;
  $("command-toggle").setAttribute("aria-expanded","true");
  positionCommands();
};
window.addEventListener("resize", positionCommands);
window.visualViewport?.addEventListener("resize", positionCommands);
window.visualViewport?.addEventListener("scroll", positionCommands);
$("workspace").addEventListener("scroll", positionCommands);
document.addEventListener("click", event => {
  if (!event.target.closest(".commands-wrap")) hideCommands();
});
document.addEventListener("keydown", event => {
  if (event.key === "Escape") {
    if (!$("commands").hidden) {
      hideCommands();
      $("command-toggle").focus();
    }
    document.body.classList.remove("drawer-open");
  }
});
document.querySelectorAll("[data-command]").forEach(button => button.onclick = () => pickCommand(button.dataset.command, true));
// Повторное открытие ссылки в той же вкладке меняет только фрагмент.
window.addEventListener("hashchange", () => {
  if (/^#(pair|key)=/.test(location.hash)) location.reload();
});
if (location.hostname === "localhost") location.replace("http://127.0.0.1:8080/" + location.hash);
else boot();
