import {ui, $, el, group, note, title, button, details, pre, manualReaction} from "./controls.js";
import {chapters} from "./articles.js";
import {parameters} from "./parameters.js";

const all = chapters.flatMap(([,list])=>list);
const storageKey="yablonnaya-guide";
const paragraph = text=>el("p","",text);
const line = (key,value)=>group("guide-line",el("b","",key),paragraph(value));
const display = v=>Array.isArray(v) ? v.join(" · ") : String(v);
function usageTable(label, rows) {
  const table = el("table","guide-usage");
  const head = table.createTHead().insertRow();
  for (const text of [label,"Разговор","/liza","/ask","/muse"]) head.append(el("th","",text));
  const body = table.createTBody();
  for (const [name,reaction,diary,question,thought,explanation] of rows) {
    const row = body.insertRow();
    const heading = el("th","",name);
    heading.scope = "row";
    row.append(heading, ...[reaction,diary,question,thought].map(value=>el("td","",value)));
    if (explanation) {
      const extra = body.insertRow(), cell = extra.insertCell();
      extra.hidden = true;
      cell.colSpan = head.cells.length;
      cell.className = "rule-explanation";
      const toggle = button(name,()=>{
        extra.hidden = !extra.hidden;
        toggle.setAttribute("aria-expanded",String(!extra.hidden));
        if (!extra.hidden && !cell.childElementCount) {
          const [,use,example] = explanation;
          cell.append(paragraph(use),el("p","field-example",example));
        }
      },"rule-toggle");
      toggle.setAttribute("aria-expanded","false");
      heading.replaceChildren(toggle);
    }
  }
  return table;
}

const tasks = ["reaction","free","question","thought"];
function speechValue(mask,task,rule) {
  const d = ui.data;
  if (!d.maskUsage[mask][task]) return "Недоступно";
  const origin = d.maskUsage[mask][task].speech[rule];
  if (!origin) return "Без правила";
  return origin === "mask" ? display(d.masks[mask].speech[rule])+" · маска" : display(d.speech[rule])+" · общее";
}

function maskUsage(key, m) {
  const d = ui.data, usage = d.maskUsage[key];
  if (!usage) return note("Маска недоступна для ответа. Сохранённые настройки вернутся при включении.");
  const maskFields = parameters("masks",d), rules = parameters("speech",d);
  const values = render => tasks.map(task=>usage[task] ? render(task) : "Недоступно");
  const rows = [
    ["Температура", ...values(task=>usage[task].temperature + (m.temperature == null ? " · шаг" : " · маска")),
      maskFields["Температура"]],
    ["Образцы речи", ...values(task=>task!=="free"
      ? (d.reaction_options?.examples===false ? "Выключены" : "Прямая речь") : d.referenceCount)],
    ["Дополнительные примеры", ...values(task=>task!=="free" && d.reaction_options?.examples===false ? "Выключены" :
      d.examples.filter(x=>x.mask===key && x.task===(task==="free" ? task : "reaction")).length),
      maskFields["Эталонные примеры"]],
  ];
  for (const [k,[label]] of Object.entries(d.fields)) {
    if (tasks.some(task=>usage[task]?.speech[k])) rows.push([label, ...values(task=>speechValue(key,task,k)),rules[label]]);
  }
  return group("", note("Нажми на название параметра, чтобы увидеть пояснение и пример."),
    usageTable(m.name,rows), d.speech_enabled ? null :
    note("Дополнительные речевые привычки выключены. Сохранённые правила в запрос не попадут."));
}

function fieldList(id) {
  const d = ui.data, entries = Object.entries(parameters(id,d));
  if (!entries.length) return document.createDocumentFragment();
  const box = group("guide-fields",title("Как используются параметры"));
  for (const [name,[where,use,example]] of entries) {
    const item = details(name, paragraph(use),el("p","field-example",example));
    item.dataset.field = name;
    item.querySelector("summary").append(el("span","",where));
    if (id==="speech") {
      const rule = Object.keys(d.fields).find(k=>d.fields[k][0]===name);
      if (rule) {
        const kind = d.fields[rule][1];
        item.append(note(Array.isArray(kind) ? kind.join(" · ") :
          kind==="list" ? "По одному выражению на строку, до 1 000 символов." :
          rule==="minimum" ? "1 или 2 предложения." : "От 1 до 3 предложений."),
          paragraph("Общее значение в v"+d.revision+" · "+(d.speech[rule]!=null ? display(d.speech[rule]) : "не задано")));
        if (d.speech_enabled) item.append(usageTable("Маска",Object.keys(d.maskUsage).map(key=>
          [d.masks[key].name,...tasks.map(task=>speechValue(key,task,rule))])));
        else item.append(note("Речевые привычки выключены. Это правило сейчас не применяется."));
      }
    }
    if (id==="character") {
      for (const [key,[label,,,levels]] of Object.entries(d.scales)) {
        if (name !== label) continue;
        item.append(note("В версии v"+d.revision+" выбрано "+d.traits[key]+" из 5"),
          ...levels.map((text,i)=>line(i+1,text||"Дополнительная инструкция отсутствует")));
      }
    }
    box.append(item);
  }
  return box;
}

function live(id) {
  const d=ui.data, box=group("live-guide");
  if(id==="commands") for(const [cmd,caption] of Object.entries(ui.studio.commands)) {
    const example = cmd === "ask" && !d.dispositions ? " о планах на выходные" : "";
    box.append(line("/" + cmd + example,caption));
  }
  if(id==="models"){
    box.append(title("Модели · "+ui.studio.provider),...Object.values(ui.studio.models).map(paragraph),title("Температуры шагов"));
    for(const [k,[label,,base]] of Object.entries(d.steps)) box.append(line(label,d.temperatures[k]??base));
  }
  if(id==="masks"){
    box.append(title("Что получит модель в версии v"+d.revision),
      note("Здесь показаны настройки реакций и самостоятельных записей. В запрос входят все эталоны выбранной версии."));
    for (const [key,m] of Object.entries(d.masks)) {
      const status = d.dispositions ? "общая манера речи" : m.archived ? "в архиве" : !m.active ? "выключена" : m.auto ? "автовыбор" : "вручную";
      box.append(details(m.name+" · "+status,paragraph(m.description),
        manualReaction(key) ? note("Единый голос для всех записей.") : line("Условия автовыбора",m.rules||"Не заданы"),maskUsage(key,m),
        details("Промпт маски",pre(m.text), ...Object.entries(d.maskFacets[key] || {})
          .filter(([id])=>m.facets[id]).map(([,f])=>line(f.name,f.text+"\n\n"+f.example)))));
    }
    if (d.dispositions) {
      if (d.prompts["apples/language.md"]) box.append(details("Язык и пунктуация",pre(d.prompts["apples/language.md"])));
      box.append(title("Расположения духа · "+Object.keys(d.dispositions).length),details("Выбор настроения",pre(d.prompts[d.chooser])));
      for (const [key,m] of Object.entries(d.dispositions)) {
        box.append(details(m.name,line("Теги для автовыбора",d.mood_tags[key].join(", ")),pre(d.prompts[m.path])));
      }
    }
  }
  if(id==="mood") box.append(line("Анализ настроения", !d.mood_enabled ? "Выключен" :
    d.reaction_options?.mood===false ? "Выключен для реакций студии" : "Включён"));
  if(id==="speech") box.append(line("Речевые привычки", !d.speech_enabled ? "Выключены" :
    d.reaction_options?.speech===false ? "Выключены для реакций студии" : "Включены"));
  if(id==="character") box.append(details("Личность Лизы · текст",pre(d.prompts["core/lisa.md"])));
  if(id==="prompts"){
    box.append(title("Тексты версии v"+d.revision),note("Здесь можно только читать. Сохранённые настройки доступны в редакторе."));
    for (const [path,label] of Object.entries(d.labels)) box.append(details(label,pre(d.prompts[path])));
  }
  return box;
}

export function setupGuide(){
  const panel=$("manual"), content=$("reading"), search=$("guide-search"), back=$("contents");
  const close = $("guide-close");
  const chapterName = el("span","guide-chapter");
  back.after(chapterName);
  const normalize = text=>text.toLocaleLowerCase("ru").replaceAll("ё","е");
  let saved={}, topic=null, from, previousFocus;
  try {saved=JSON.parse(localStorage.getItem(storageKey))||{};} catch {}
  const drawIndex=()=>{
    topic=null;
    chapterName.hidden=true;
    back.hidden=true;
    search.hidden=false;
    const query=normalize(search.value.trim());
    content.replaceChildren(el("h1","","Информация"),note("Руководство по студии · "+all.length+" главы · v"+ui.data.revision));
    const last=all.find(a=>a[0]===saved.topic);
    if(last && !query) content.append(button("Продолжить · "+last[1],()=>read(last[0],true),"resume"));
    let count=0;
    if(query){
      const matches=[];
      for(const [id,chapter] of all) {
        for (const [name,values] of Object.entries(parameters(id,ui.data))) {
          const rank=[name,...values].findIndex(text=>normalize(text).includes(query));
          if(rank>=0) matches.push({rank,name,chapter,id});
        }
      }
      if(matches.length) content.append(title("Параметры"));
      for(const {id,name,chapter} of matches.sort((a,b)=>a.rank-b.rank)){
        const hit=button(name,()=>read(id,false,name),"chapter-link field-hit");
        hit.append(el("small","",chapter));
        content.append(hit);
        count++;
      }
    }
    for(const [category,list] of chapters){
      const box=group("chapter-list",title(category));
      for(const a of list){
        if(query && !normalize([category,...a,live(a[0]).textContent].join(" ")).includes(query)) continue;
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
  function read(id,restore=false,field){
    const idx=all.findIndex(a=>a[0]===id);
    const [,name,target,description,example,...tech]=all[idx];
    topic=id; search.hidden=true;back.hidden=false;
    chapterName.textContent=name;
    chapterName.hidden=false;
    const toSettings=button(from ? "Вернуться к полю" : (target==="workspace" ? "Открыть чат" : "Перейти в раздел"),()=>{
      panel.close();
      if(!from && target!==ui.panel) return ui.go(target);
    },"primary");
    const nav=group("article-pager");
    if(idx>0)nav.append(button("← "+all[idx-1][1],()=>read(all[idx-1][0]),"link"));
    if(idx+1<all.length)nav.append(button(all[idx+1][1]+" →",()=>read(all[idx+1][0]),"link"));
    content.replaceChildren(note("Глава "+(idx+1)+" из "+all.length),el("h1","",name),paragraph(description),
      group("example",title("На практике"),paragraph(example)),fieldList(id),live(id),
      details("Как это работает",...tech.map(paragraph)),toSettings,nav);
    if(restore && saved.topic===id) content.querySelectorAll("details").forEach((n,i)=>{
      n.open=Boolean(saved.opened?.[i]);
    });
    content.scrollTop=restore ? saved.position||0 : 0;
    content.focus({preventScroll:true});
    if(field){
      const item=Array.from(content.querySelectorAll("[data-field]")).find(n=>n.dataset.field===field);
      if(item){
        item.open=true;
        item.querySelector("summary").focus({preventScroll:true});
        item.scrollIntoView({block:"start"});
      }
    }
    remember();
  }
  content.onscroll=remember;
  content.addEventListener("toggle",remember,true);
  search.oninput=drawIndex;
  back.onclick=()=>{remember();drawIndex();};
  close.onclick=()=>panel.close();
  panel.onclose=()=>{if(previousFocus?.isConnected && previousFocus.getClientRects().length) previousFocus.focus({preventScroll:true});};
  ui.guide=(id,field,control)=>{
    previousFocus=control || document.activeElement;
    document.body.classList.remove("drawer-open");
    from=Boolean(id);
    close.textContent=control ? "К полю" : "Закрыть";
    search.value="";
    panel.showModal();
    if(id) read(id,false,field); else drawIndex();
  };
  $("guide-open").onclick=()=>ui.guide();
}
