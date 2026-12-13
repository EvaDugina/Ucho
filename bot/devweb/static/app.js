import {setupGuide} from "./guide.js";
import {info} from "./help.js";
import {ui, update, modal, close, note, button, row, manualMask, manualReaction} from "./controls.js";
import {page} from "./studio.js";
import {actions, forgetArena} from "./lab.js";
import {setupEditor} from "./editor.js";
import {openDiary,openCollection} from "./books.js";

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
const draftKey = id => "ucho-draft-" + (id || "new");
function storeDraft() {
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
  draftMask=$("mask").value=Object.hasOwn(ui.data.masks,data?.mask) ? data.mask : "";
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
    thread.replaceChildren();
    $("workspace").classList.add("empty");
    loadDraft(null);
  }
  forgetArena(id);
  historyList();
}
function setPanel(name) {
  $("books").hidden = name !== "workspace" || !studio.current;
  for (const panel of ["login", "workspace", "editor", "page"]) $(panel).hidden = panel !== name;
  document.querySelectorAll("[data-panel]").forEach(n => n.classList.toggle("active", n.dataset.panel === ui.panel));
  $("breadcrumb").textContent = name === "editor" ? "Редактор промптов" : "Чат с Лизой";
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
  const cmd = $("input").value.trim().split(/\s+/)[0].split("@")[0].toLowerCase();
  const fixed = cmd.startsWith("/") && cmd !== "/ask";
  const mask = $("mask");
  const sticky = !cmd.startsWith("/") && ui.data?.reaction_options?.auto_mask === false;
  const auto = mask.querySelector('option[value=""]');
  if (auto) auto.hidden = auto.disabled = sticky;
  for (const option of mask.options) {
    if (option.value && manualReaction(option.value)) option.hidden = option.disabled = cmd === "/ask";
  }
  mask.closest("label").title = sticky ? "Маска реакций этого чата" : "Маска на одну отправку";
  mask.setAttribute("aria-label",mask.closest("label").title);
  let option = mask.querySelector("[data-fixed]");
  if (fixed) {
    if (!option) {
      option = new Option("", "fixed");
      option.dataset.fixed = "1";
      mask.add(option);
    }
    option.textContent = cmd === "/telo" ? "Миниатюра" : "Без маски";
    mask.value = "fixed";
  } else if (option) {
    option.remove();
    mask.value = draftMask;
  }
  mask.disabled = fixed;
  if (!fixed) {
    if (sticky) mask.value = manualMask(ui.data,draftMask || studio.current?.reactionMask);
    else mask.value = cmd === "/ask" && manualReaction(draftMask) ? "" : draftMask;
    if (mask.selectedIndex < 0) mask.value = "";
  }
  $("send").disabled = sending || !$("input").value.trim();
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
  const source = new EventSource("/api/chats/" + chat.id + "/events");
  studio.source = source;
  function on(name, fn) {
    source.addEventListener(name, event => {
      if (studio.source === source) fn(JSON.parse(event.data));
    });
  }
  on("info",updateChat);
  on("warning",notice);
  on("deleted",()=>{
    removeChat(chat.id);
    notice("Чат удалён или срок хранения истёк.");
  });
  on("snapshot", state => {
    if (state.cleared) {
      if ($("dialog").open) close();
      forgetArena(chat.id);
      sessionStorage.removeItem(draftKey(chat.id));
      loadDraft(chat.id);
    }
    thread.replaceChildren(...state.turns.map(turn => renderTurn(turn)));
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
    const next = renderTurn(turn, previous);
    const error=turn.steps.findLast(s=>s.error);
    if(error && turn.status==="ошибка") paintConnection({ok:false,detail:error.result});
    if(turn.status==="готово" && turn.steps.some(s=>s.provider && s.status==="готово"))
      paintConnection({ok:true,detail:"Модель ответила на последний запрос."});
    if (previous) previous.replaceWith(next);
    else thread.append(next);
    $("workspace").classList.remove("empty");
    if (follow || !previous) scrollEnd();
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
  source.onopen = () => { if (!$("workspace").hidden) $("breadcrumb").textContent = "Чат с Лизой"; };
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
function renderTurn(turn) {
  const node = element("article", "turn");
  node.id = "turn-" + turn.id;
  node.append(element("div", "user-text", turn.input), copyMessage(turn.input, "Скопировать своё сообщение"));
  const tools = turn.steps.length ? actions(turn, {chat: studio.current.id, turn: turn.id}) : null;
  const speaker = element("div", "speaker");
  speaker.append(element("b", "", "Лиза"));
  if (turn.steps.length) {
    const voice = turn.voice || turn.mask;
    const meta = [studio.models[turn.model], turn.voiceName || (voice && voice[0].toUpperCase() + voice.slice(1))].filter(Boolean);
    speaker.append(element("small", "", meta.join(" · ")));
  }
  node.append(speaker);
  if (turn.partial) {
    node.append(element("div", "preview", turn.partial), copyMessage(turn.partial, "Скопировать часть ответа"),
      element("small", "status", "Ответ прерван"));
  }
  for (const message of turn.messages) {
    const answer = element("div", "answer");
    if (message.photo) {
      const photo = element("img");
      photo.src = message.photo;
      photo.alt = "Зеркальце Лизы";
      answer.append(photo);
    }
    if (message.text) answer.append(document.createTextNode(message.text));
    node.append(answer);
    if (message.text) {
      const copy = copyMessage(message.text, "Скопировать ответ Лизы");
      if (tools && turn.status === "готово" && message === turn.messages.at(-1) && !message.buttons) tools.prepend(copy);
      else node.append(copy);
    }
    if (message.buttons) {
      const menu = element("div", "menu-buttons");
      for (const item of message.buttons) {
        const button = element("button", "", item.label);
        button.onclick = () => submit({menu: message.id, value: item.value});
        menu.append(button);
      }
      node.append(menu);
    }
  }
  const preview = element("div", "preview", turn.preview);
  preview.id = "preview-" + turn.id;
  node.append(preview);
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
  const model = $("model").value;
  const mask = $("mask").disabled ? null : $("mask").value || null;
  const original = $("input").value;
  const text = original.trim();
  sending = true;
  inputs();
  try {
    let chat = studio.current;
    if (!chat) {
      chat = await api("chats", "POST");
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
    const key = params.get("key"), pair = params.get("pair");
    if (key || pair) {
      history.replaceState(null, "", location.pathname);
      await api("login", "POST", {key, pair});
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
      button.type = "button";
      button.append(element("code", "", "/" + command), element("small", "", desc));
      button.onclick = () => pickCommand("/" + command, false);
      $("commands").append(button);
    }
    selectChat(studio.chats.find(chat => chat.id === sessionStorage.getItem("ucho-chat")) || null);
  } catch (err) {
    setPanel("login");
    $("new-chat").disabled = $("open-editor").disabled = true;
    const mobile = location.port === "8081";
    $("phone-login").hidden = !mobile;
    $("desktop-login").hidden = mobile;
    if (err.status !== 401 || err.message !== "В этом браузере нужно войти на стенд.") {
      $("login-error").textContent = err.message;
    }
  }
}
$("phone-login").onsubmit = async event => {
  event.preventDefault();
  try {
    await api("login","POST",{pair:$("phone-code").value.trim()});
    location.replace("/");
  } catch (err) { $("login-error").textContent = err.message; }
};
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
$("mask").onchange = async () => {
  draftMask = $("mask").value;
  storeDraft();
  const chat = studio.current;
  if (!chat || ui.data.reaction_options?.auto_mask !== false || $("input").value.trim().startsWith("/")) return;
  try {
    const data = await api("chats/" + chat.id + "/reaction-mask","PUT",{mask:draftMask});
    if (studio.current === chat && data.reactionMask === draftMask) {
      draftMask = "";
      storeDraft();
    }
    updateChat(data);
  } catch(err) { notice(err.message); }
};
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
