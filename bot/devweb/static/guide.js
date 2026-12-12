import {ui, $, el, group, note, title, button, details, pre} from "./controls.js";
import {chapters} from "./articles.js";
import {speechHints} from "./help.js";

const all = chapters.flatMap(([,list])=>list);
const storageKey="yablonnaya-guide";
const exampleReplies = [
  ["Solar","Потрясающе. Завтра уже пора нанимать помощника, столько на него свалилось."],
  ["Lunar","Иногда мне кажется, что в завтрашнем дне мы оставляем себе чуть больше надежды, чем нашли сегодня."],
  ["Observer","Ты уже назвал это привычкой словом «опять»."],
];
const paragraph = text=>el("p","",text);
const line = (key,value)=>group("guide-line",el("b","",key),paragraph(value));
const display = v=>Array.isArray(v) ? v.join(" · ") : String(v);
function live(id) {
  const d=ui.data, box=group("live-guide");
  if(id==="commands") for(const [cmd,caption] of Object.entries(ui.studio.commands)) {
    const example = cmd === "ask" ? " о планах на выходные" : "";
    box.append(line("/" + cmd + example,caption));
  }
  if(id==="models"){
    box.append(title("Модели · "+ui.studio.provider),...Object.values(ui.studio.models).map(paragraph),title("Температуры шагов"));
    for(const [k,[label,,base]] of Object.entries(d.steps)) box.append(line(label,d.temperatures[k]??base));
  }
  if(id==="masks"){
    box.append(title("Пример · «Я опять отложил всё на завтра»"),note("Иллюстрация стиля. Эти примеры не входят в промпт."));
    for (const pair of exampleReplies) box.append(line(...pair));
    box.append(title("Маски в версии v"+d.revision));
    for (const m of Object.values(d.masks)) {
      const rules=Object.entries(m.speech).map(([k,v])=>line(d.fields[k][0],display(v)));
      box.append(details(m.name+" · "+(!m.active || m.archived ? "выключена" : m.auto ? "автовыбор" : "вручную"),
        paragraph(m.description),line("Условия",m.rules||"Не заданы"),line("Температура",m.temperature??"Из шага"),...rules,pre(m.text)));
    }
  }
  if(id==="mood") box.append(line("Анализ настроения", d.mood_enabled ? "Включён" : "Выключен"));
  if(id==="speech") box.append(line("Речевые привычки", d.speech_enabled ? "Включены" : "Выключены"));
  if(id==="speech") for(const [k,[label,type]] of Object.entries(d.fields)) {
    const options=Array.isArray(type)?type.join(" · "):type==="list"?"По одной строке, до 1000 символов":"От 1 до 100";
    box.append(group("guide-line",el("b","",label),paragraph(speechHints[k]),note(options),
      paragraph("Общее значение · "+(d.speech[k]!=null?display(d.speech[k]):"По маске"))));
  }
  if(id==="character") {
    for (const [k,[name,,,levels]] of Object.entries(d.scales)) {
      box.append(details(name+" · "+d.traits[k]+" из 5",...levels.map((v,i)=>line(i+1,v||"Исходная манера Лизы"))));
    }
    box.append(details("Личность Лизы",pre(d.prompts["core/lisa.md"])));
  }
  if(id==="prompts"){
    box.append(title("Тексты версии v"+d.revision),note("Здесь можно только читать. Сохранённые настройки доступны в редакторе."));
    for (const [path,label] of Object.entries(d.labels)) box.append(details(label,pre(d.prompts[path])));
  }
  return box;
}

export function setupGuide(){
  const panel=$("manual"), content=$("reading"), search=$("guide-search"), back=$("contents");
  let saved={}, topic=null, from, previousFocus;
  try {saved=JSON.parse(localStorage.getItem(storageKey))||{};} catch {}
  const drawIndex=()=>{
    topic=null;
    back.hidden=true;
    search.hidden=false;
    const query=search.value.trim().toLocaleLowerCase("ru");
    content.replaceChildren(el("h1","","Информация"),note("Руководство по студии · "+all.length+" главы · v"+ui.data.revision));
    const last=all.find(a=>a[0]===saved.topic);
    if(last && !query) content.append(button("Продолжить · "+last[1],()=>read(last[0],true),"resume"));
    let count=0;
    for(const [category,list] of chapters){
      const box=group("chapter-list",title(category));
      for(const a of list){
        if(query && ![category,...a,live(a[0]).textContent].join(" ").toLocaleLowerCase("ru").includes(query)) continue;
        const n=button(a[1],()=>read(a[0],a[0]===saved.topic),"chapter-link");
        n.append(el("span","","›"));box.append(n);count++;
      }
      if(box.children.length>1) content.append(box);
    }
    if(!count)content.append(paragraph("Ничего не найдено. Попробуй другое слово."));
    content.scrollTop=0;
  };
  const remember=()=>{
    if(!topic || from || !panel.open)return;
    saved={topic,position:content.scrollTop,opened:Array.from(content.querySelectorAll("details"),n=>n.open)};
    try {localStorage.setItem(storageKey,JSON.stringify(saved));} catch {}
  };
  function read(id,restore=false){
    const idx=all.findIndex(a=>a[0]===id);
    const [,name,target,description,example,tech]=all[idx];
    topic=id; search.hidden=true;back.hidden=false;
    const toSettings=button(from ? "Вернуться к полю" : (target==="workspace" ? "Открыть чат" : "Перейти в раздел"),()=>{
      panel.close();
      if(!from && target!==ui.panel) return ui.go(target);
    },"primary");
    const nav=group("article-pager");
    if(idx>0)nav.append(button("← "+all[idx-1][1],()=>read(all[idx-1][0]),"link"));
    if(idx+1<all.length)nav.append(button(all[idx+1][1]+" →",()=>read(all[idx+1][0]),"link"));
    content.replaceChildren(note("Глава "+(idx+1)+" из "+all.length),el("h1","",name),paragraph(description),
      group("example",title("На практике"),paragraph(example)),live(id),
      details("Как это работает",paragraph(tech)),toSettings,nav);
    if(restore && saved.topic===id) content.querySelectorAll("details").forEach((n,i)=>{
      n.open=Boolean(saved.opened?.[i]);
    });
    content.scrollTop=restore ? saved.position||0 : 0;
    content.focus({preventScroll:true});
    remember();
  }
  content.onscroll=remember;
  content.addEventListener("toggle",remember,true);
  search.oninput=drawIndex;
  back.onclick=()=>{remember();drawIndex();};
  $("guide-close").onclick=()=>panel.close();
  panel.onclose=()=>{if(previousFocus?.isConnected && previousFocus.getClientRects().length) previousFocus.focus({preventScroll:true});};
  ui.guide=id=>{
    previousFocus=document.activeElement;
    document.body.classList.remove("drawer-open");
    from=Boolean(id);
    search.value="";
    panel.showModal();
    if(id) read(id); else drawIndex();
  };
  $("guide-open").onclick=()=>ui.guide();
}
