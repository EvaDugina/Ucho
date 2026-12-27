import {ui, el, group, title, row, note, button, input, select, edition, save} from "./controls.js";

const labels = () => ({
  diary:"Дневник", dialogue:"Разговор", poem:"Стихи", extra:"Дополнительные примеры",
  ...Object.fromEntries(Object.entries(ui.data.dispositions).map(([k,m])=>[k,m.name]))
});

const newKey = () => "v:"+Array.from(crypto.getRandomValues(new Uint8Array(12)),
  x=>x.toString(16).padStart(2,"0")).join("");

export function references(data, target) {
  return Object.entries(data.library.items).filter(([,line])=>Object.hasOwn(line.uses,target))
    .sort((a,b)=>a[1].uses[target].order-b[1].uses[target].order);
}

// У выбранного в «Предпочтениях» примера может быть местный вариант.
export function extraFor(data, id) {
  const key="x:"+id;
  const line=data.library?.items[key];
  if (line?.uses.extra) return line;
  return Object.values(data.library?.items || {}).find(item=>item.uses.extra?.replaces===key);
}

export function removeExtra(data, id) {
  data.examples=data.examples.filter(ex=>ex.id!==id);
  const line=extraFor(data,id);
  if (line) delete line.uses.extra;
}

// При частичном восстановлении не переписываем общую реплику других инструкций.
export function restoreUses(path, previous) {
  const target = {"apples/examples.txt":"diary","apples/dialogue-examples.md":"dialogue",
    "apples/poem.md":"poem"}[path] || Object.keys(ui.data.dispositions).find(k=>ui.data.dispositions[k].path===path);
  if (!target || !previous.library) return null;
  const data = edition(), items = data.library.items;
  data.prompts[path] = previous.prompts[path];
  if (["diary","dialogue"].includes(target)) data.library.imported[target]=previous.library.imported[target];
  if (previous.mood_tags[target]) data.mood_tags[target]=previous.mood_tags[target];
  if (target==="poem") {
    if (Object.hasOwn(previous.temperatures,target)) data.temperatures[target]=previous.temperatures[target];
    else delete data.temperatures[target];
  }
  for (const [,line] of references(data,target)) delete line.uses[target];
  for (const [id,old] of references(previous,target)) {
    let key=id;
    const use=structuredClone(old.uses[target]);
    if (items[id] && (items[id].text!==old.text || JSON.stringify(items[id].requires)!==JSON.stringify(old.requires))) {
      key=newKey();
      if (ui.data.dispositions[target]) use.replaces=old.uses[target].replaces || id;
    }
    if (use.replaces && !items[use.replaces]) {
      const original=previous.library.items[use.replaces];
      items[use.replaces]={...structuredClone(original),uses:{}};
    }
    items[key] ??= {...structuredClone(old),uses:{}};
    items[key].uses[target]=use;
  }
  return data;
}

function check(label, active, action) {
  const n=input("","","checkbox"), wrap=el("label","quote-check");
  n.checked=active;
  n.onchange=()=>action(n.checked);
  wrap.append(n,document.createTextNode(label));
  return wrap;
}
function labeled(text, control) {
  const label=el("label","quote-field");
  label.append(el("span","",text),control);
  return label;
}

export function libraryEditor(body,data,opts,preview) {
  let items=data.library.items;
  const targets=labels();
  const search=input("","Текст или номер","search");
  const filter=select({all:"Все инструкции",...targets,none:"Без связей"},opts.target || "all");
  const rows=group("quote-list"), form=group("quote-form"), count=note("");
  const changed=()=>{ui.dirty=true;};
  let current=null;
  function nextOrder(target) {
    return 1+Math.max(0,...references(data,target).map(([,line])=>line.uses[target].order));
  }
  function create(line,target) {
    const id=newKey();
    items[id]=line;
    search.value="";
    filter.value=target || "all";
    changed();
    drawList(id);
    form.querySelector("textarea").focus();
  }
  function drawList(wanted) {
    const term=search.value.toLowerCase().trim().replace(/^№\s*/,""), target=filter.value;
    const all=Object.hasOwn(targets,target) ? references(data,target) : Object.entries(items);
    const matches=all.filter(([id,line])=>(target!=="none" || !Object.keys(line.uses).length) &&
      (!term || id==="d:"+term || line.text.toLowerCase().includes(term) ||
        Object.values(line.uses).some(use=>use.cue.toLowerCase().includes(term))));
    current=matches.some(([id])=>id===wanted) ? wanted : matches[0]?.[0];
    count.textContent="Найдено "+matches.length+" из "+Object.keys(items).length;
    rows.replaceChildren();
    for (const [id,line] of matches) {
      const node=button("",()=>{current=id; drawForm();},"quote-item");
      node.dataset.key=id;
      const label=id.startsWith("d:") ? "№ "+id.slice(2) : Object.values(line.uses).some(use=>use.replaces) ? "Вариант" : "Реплика";
      node.append(el("small","",label+" · "+(Object.keys(line.uses).map(k=>targets[k]).join(", ")||"Без связей")),
        el("span","",line.text || "Новая реплика"));
      rows.append(node);
    }
    drawForm();
    rows.querySelector('[aria-pressed="true"]')?.scrollIntoView({block:"nearest"});
  }
  function drawForm() {
    form.replaceChildren();
    let selected;
    for (const n of rows.children) {
      n.setAttribute("aria-pressed",String(n.dataset.key===current));
      if (n.dataset.key===current) selected=n;
    }
    if (!current) {
      form.append(title("Нет подходящих реплик"),note("Попробуй другой запрос или выбери все инструкции."));
      return;
    }
    const line=items[current], uses=line.uses, active=Object.keys(uses);
    const text=input(line.text,"Текст Лизы","area");
    text.required=true;
    text.rows=4;
    text.oninput=()=>{
      line.text=text.value;
      selected.lastElementChild.textContent=line.text||"Новая реплика";
      changed();
    };
    const scope=active.map(k=>targets[k]).join(", ");
    form.append(title(current.startsWith("d:")?"Эталон № "+current.slice(2):"Реплика Лизы"),
      note(active.length ? "Правка изменит текст в следующих разделах — "+scope+"." : "Пока не используется."),
      labeled("Слова Лизы",text));
    const requirements=group("quote-checks");
    for(const [id,name] of Object.entries(ui.data.blockLabels)) {
      requirements.append(check(name,line.requires.includes(id),v=>{
        line.requires=v ? [...line.requires,id] : line.requires.filter(k=>k!==id);
        changed();
      }));
    }
    form.append(title("Требует"),requirements,note("Нужны все отмеченные блоки. Без отметок ограничений нет."),
      title("Используется в"));
    const links=group("quote-checks");
    for(const [id,name] of Object.entries(targets)) {
      if(id==="extra" && !uses.extra) continue;
      links.append(check(name,Boolean(uses[id]),on=>{
        if(on) {
          const separate=references(data,id).find(([,other])=>other.uses[id].replaces===current);
          if (separate) {
            uses[id]={...separate[1].uses[id],replaces:null};
            delete separate[1].uses[id];
          } else uses[id]={order:nextOrder(id),cue:"",replaces:null};
        } else {
          const source=uses[id].replaces || current;
          if (id==="extra" && source.startsWith("x:")) removeExtra(data,source.slice(2));
          else delete uses[id];
        }
        changed();
        drawList(current);
      }));
    }
    form.append(links);
    for(const id of active) {
      const use=uses[id], controls=row();
      if (id==="dialogue" || id==="extra") {
        const cue=input(use.cue,"Например, «Пойдём гулять?»");
        cue.oninput=()=>{use.cue=cue.value;changed();};
        form.append(labeled("Вводная · "+targets[id],cue));
      }
      if (active.length>1 || use.replaces) {
        controls.append(el("strong","",targets[id]));
        if (use.replaces) {
          controls.append(button("Вернуть общий текст",()=>{
            const origin=use.replaces;
            items[origin].uses[id]={...use,replaces:null};
            delete uses[id];
            changed();
            drawList(origin);
          },"link"));
        } else {
          controls.append(button("Создать отдельный вариант",()=>{
            const origin=current;
            delete uses[id];
            create({text:line.text,requires:[...line.requires],uses:{[id]:{...use,replaces:origin}}},id);
          },"link"));
        }
        form.append(controls);
      }
    }
    const target=filter.value!=="all" && uses[filter.value] ? filter.value : active[0];
    if (target) form.append(button("Посмотреть в запросе",()=>preview(data,"apples",
      ["dialogue","extra"].includes(target)?"reaction":target==="poem"?"poem":"free",
      ui.data.dispositions[target]?target:"plain")));
  }

  search.oninput=()=>drawList(current);
  filter.onchange=()=>drawList(current);
  const add=button("Новая реплика",()=>{
    const target=Object.hasOwn(targets,filter.value) ? filter.value : null;
    create({text:"",requires:[],uses:target?{[target]:{order:nextOrder(target),cue:"",replaces:null}}:{}},target);
  });
  const commit=button("Сохранить версию",async()=>{
    const empty=Object.keys(items).find(id=>!items[id].text.trim());
    if(empty) {
      search.value=""; filter.value="all"; drawList(empty);
      form.querySelector("textarea").focus();
      throw Error("Впиши слова Лизы.");
    }
    body.inert=true;
    try {
      await save(data,"Библиотека реплик");
      data.library=structuredClone(ui.data.library);
      items=data.library.items;
      drawList(current);
    } finally { body.inert=false; }
  },"primary");
  body.append(group("spread",note("Выбери реплику, чтобы изменить текст или её связи."),row(add,commit)),
    group("quote-layout",group("quote-filters",labeled("Поиск",search),labeled("Используется в",filter),count,rows),form));
  drawList(opts.id);
}
