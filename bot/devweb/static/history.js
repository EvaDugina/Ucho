import {ui, el, group, note, title, row, button, input, field, modal, close} from "./controls.js";

const date = new Intl.DateTimeFormat("ru-RU",{day:"numeric",month:"short",hour:"2-digit",minute:"2-digit"});
const clock = new Intl.DateTimeFormat("ru-RU",{hour:"2-digit",minute:"2-digit"});
const expiry = new Intl.DateTimeFormat("ru-RU",{day:"numeric",month:"long",year:"numeric",hour:"2-digit",minute:"2-digit"});
const labels = ["Сегодня","Вчера","Последние 7 дней","Ранее"];

function dayNumber(timestamp) {
  const d = new Date(timestamp);
  return Date.UTC(d.getFullYear(),d.getMonth(),d.getDate()) / 86400000;
}

function rename(chat) {
  const name = input(chat.title);
  name.maxLength = 120;
  const save = button("Сохранить",async()=>{
    if (!name.value.trim()) { name.focus(); throw Error("Введи название чата."); }
    const fresh = await ui.api("chats/"+chat.id,"PATCH",{title:name.value.trim()});
    close();
    ui.updateChat(fresh);
  },"primary");
  name.onkeydown = e=>{if(e.key==="Enter" && !e.isComposing) save.click();};
  modal("Переименовать чат",field("Название чата",name,{
    article:"history",text:"От 1 до 120 символов. Название видно на всех подключённых устройствах. Срок хранения не меняется."
  }),save);
  name.select();
}

function remove(chat) {
  modal("Удалить чат?",title(chat.title),
    note("Переписка, дневник, инспектор и снимки этой беседы будут удалены со всех устройств. Отдельные ветки, оценки и версии останутся."),
    row(button("Отмена",close),button("Удалить чат",async()=>{
      await ui.api("chats/"+chat.id,"DELETE");
      close();
      ui.removeChat(chat.id);
    },"button warning")));
}

function entry(chat, recent) {
  const open = button("",()=>ui.chat(chat),"history-entry");
  const when = el("time","muted",(recent ? clock : date).format(chat.lastAt));
  when.dateTime = new Date(chat.lastAt).toISOString();
  const meta = [ui.studio.models[chat.model] || chat.model, chat.voiceName].filter(Boolean);
  open.append(el("span","history-name",chat.title),el("small","",meta.join(" · ")));
  const tools = row(button("Переименовать",()=>rename(chat),"link"),button("Удалить",()=>remove(chat),"link"));
  tools.classList.add("history-tools");
  return group("history-item",open,when,el("small","expiry","Хранится до "+expiry.format(chat.expiresAt)),tools);
}

export function historyPage(body) {
  const list = group("history-list");
  const status = note("");
  status.setAttribute("role","status");
  body.append(note("Чаты хранятся 30 дней с последнего сообщения. Просмотр и переименование не продлевают срок."),
    status,list);
  let request=0, previous="";
  async function load() {
    if (!body.isConnected || ui.panel!=="history") return;
    const current = ++request;
    try {
      const chats = await ui.api("chats");
      if(current!==request || !body.isConnected || ui.panel!=="history") return;
      ui.syncChats(chats);
      const today = dayNumber(Date.now());
      const key = JSON.stringify([today,chats]);
      status.textContent="";
      if(key===previous) return;
      previous=key;
      list.replaceChildren();
      let lastGroup = -1;
      for(const chat of chats) {
        const days = today-dayNumber(chat.lastAt);
        const index = days<=0 ? 0 : days===1 ? 1 : days<7 ? 2 : 3;
        if(index!==lastGroup) list.append(title(labels[index]));
        lastGroup=index;
        list.append(entry(chat,index<2));
      }
    } catch(err) {
      if(current===request)status.textContent="Не удалось обновить историю. "+err.message;
    }
  }
  ui.refreshHistory=load;
  return load();
}
