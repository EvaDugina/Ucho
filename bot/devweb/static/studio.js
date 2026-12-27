import {ui, $, el, group, title, row, grid, note, details, pre, button, field, input, select,
  checkbox, advanced, validate, modal, close, edition, masks, manualReaction, fillMasks, versions, update, save, scales, maskText, versionDiff} from "./controls.js";
import {info} from "./help.js";
import {libraryEditor, references, restoreUses, extraFor, removeExtra} from "./library.js";
import {promptMap} from "./prompt-map.js";
import {historyPage} from "./history.js";
import {diaryEditor} from "./books.js";
import {arena, preferences, tests} from "./lab.js";

// На HTTP-адресе локальной сети randomUUID доступен не во всех браузерах.
function identifier() {
  return Array.from(crypto.getRandomValues(new Uint8Array(16)), x=>x.toString(16).padStart(2,"0")).join("");
}
const names = {
  library:"Библиотека реплик", composition:"Состав запроса", diary:"Дневник Лизы",
  history:"История", character:"Характер", masks:"Маски", speech:"Речевые привычки",
  preferences:"Предпочтения", versions:"Версии", publish:"Публикация", arena:"Сравнение", tests:"Тестирование"
};
export async function page(name, opts = {}) {
  const body = group("page-body");
  $("content").className = ["arena","tests","composition","library"].includes(name) ? "wide" : "";
  $("content").replaceChildren(group("spread heading", el("h1","",names[name]),
    button("В чат", () => ui.go("workspace"), "link")), body);
  if (name === "history") return historyPage(body);
  if (name === "arena") return arena(body, opts);
  if (name === "tests") return tests(body);
  if (name === "preferences") return preferences(body);
  if (name === "versions") return history(body);
  if (name === "publish") return publication(body);
  const config = edition();
  if (name === "library") return libraryEditor(body, config, opts, preview);
  if (name === "composition") {
    const submit = button("Сохранить версию", async () => {
      body.inert = true;
      try { await save(config, names[name]); }
      finally { body.inert = false; }
    }, "primary");
    body.append(promptMap(config, () => {ui.dirty = true;}, submit, info));
    return;
  }
  body.oninput = () => { ui.dirty = true; };
  if (name === "diary") return diaryEditor(body,config,facetControls);
  if (name === "masks") return maskEditor(body, config, opts.key, opts.task);
  if (name === "speech") {
    body.append(row(note(config.speech_enabled ? "Речевые привычки включены." : "Правила сохранены и выключены."),
      button("Изменить в разделе «Состав запроса»", () => ui.go("composition"), "link")));
    const editor = speechEditor(config.speech);
    if (opts.phrase) {
      editor.querySelector("details").open = true;
      const area = editor.querySelector('[name="replace"]');
      area.value = [area.value, opts.phrase + " → "].filter(Boolean).join("\n");
      area.dispatchEvent(new Event("input")); area.focus();
      ui.dirty = true;
    }
    body.append(note("Общие правила для реакций и самостоятельных записей. Значение маски имеет приоритет."), editor);
  } else {
    const lisa=input(config.prompts["core/lisa.md"],"","area");
    lisa.className="large"; lisa.required=true;
    lisa.oninput=()=>{config.prompts["core/lisa.md"]=lisa.value;};
    body.append(note("Черты Лизы. Среднее положение сохраняет исходную манеру."),
      scales(config.traits, () => {ui.dirty = true;}),
      advanced("Системный промпт",field("Личность Лизы",lisa)));
  }
  body.append(row(button("Сохранить", () => save(config, names[name]), "primary"),
    button("Предпросмотр", () => preview(config)),
    button("Сравнить", async () => {
      if (ui.dirty) await save(config, names[name]);
      await ui.go("arena", {mode:name === "character" ? "traits" : "versions"});
    }), button("Сбросить", () => {
      if (name === "character") {
        for (const n of body.querySelectorAll("input[type=range]")) {
          n.value = 3;
          n.dispatchEvent(new Event("input"));
        }
      } else {
        for (const key of Object.keys(config.speech)) delete config.speech[key];
        body.querySelector(".speech").replaceWith(speechEditor(config.speech));
      }
      ui.dirty = true;
    }, "link")));
}

export async function preview(data, key="apples", task="reaction", disposition="plain") {
  if(!$("page").hidden) validate($("content"));
  const mask = select(masks(data,task), key), mode = select({reaction:"Разговор", free:"/liza · без погоды", weather:"/liza · с погодой", poem:"/poem", question:"/ask", thought:"/muse"}, task);
  const moods = select({choose:"Выбор настроения", ...Object.fromEntries(
    Object.entries(ui.data.dispositions || {}).map(([id,m])=>[id,m.name]))}, disposition);
  const output = group("");
  let request = 0;
  const render = async () => {
    const id = ++request;
    const sections = await ui.api("sections", "POST", {edition:data, task:mode.value, mask:mask.value,
      disposition:moods.value, chooser:moods.value==="choose"});
    if (id !== request) return;
    output.replaceChildren();
    for (const [name, text] of Object.entries(sections)) {
      const part = details(name, pre(text));
      part.open = ["Характер","Речь","Язык и пунктуация","Примеры","Расположение духа","Избранные эталоны","Выбор настроения","Доступные маски","Визуальная поэзия","Вопрос Лизы"].includes(name);
      output.append(part);
    }
    output.append(details("Весь промпт", pre(Object.values(sections).join("\n\n"))));
  };
  moods.onchange = mask.onchange = () => render().catch(e => ui.notice(e.message));
  mode.onchange = () => {
    fillMasks(mask,data,mode.value);
    mask.onchange();
  };
  await render();
  modal("Собранный промпт", grid(ui.data.dispositions ? field("Настроение для просмотра",moods) :
    field("Маска", mask),field("Режим", mode)), output);
}

function speechEditor(rules, maskKey=null) {
  const basic=grid(), extra=grid();
  const local=Boolean(maskKey);
  const defaults=local ? ui.data.defaultMasks[maskKey]?.speech : ui.data.defaultSpeech;
  for (const [key,[label,kind]] of Object.entries(ui.data.fields)) {
    const value=rules[key], shared=local ? ui.data.speech[key] : undefined;
    const inherited=Array.isArray(shared)?shared.join("\n"):shared;
    const hint=local ? "Общее · "+(inherited ?? "не задано") :
      (kind==="count" ? "Зависит от маски" : "Без правила");
    let n;
    if(kind==="list") n=input(value?.join("\n"),inherited||"По одному на строку","area");
    else if(kind==="count"){
      n=input(value,hint,"number");n.min=1;
      n.max=ui.data.masks.apples ? (key==="minimum" ? 2 : 3) : 100;
    } else n=select({"":hint,...Object.fromEntries(kind.map(x=>[x,x]))},value);
    n.name=key;
    const original=JSON.stringify(value)===JSON.stringify(defaults?.[key]);
    const origin=value==null ? (local ? "Унаследовано" : "По маске") :
      (original && ui.data.sources[(maskKey || "common")+"."+key]) || "Изменено вручную";
    const text = [
      kind==="list" && "По одному на строку, до 1 000 символов.",
      local && "Своё значение заменяет общее. Очисти поле для наследования.",
      !ui.data.speech_enabled && "Речевые привычки сейчас выключены в разделе «Состав запроса»."
    ].filter(Boolean).join(" ");
    const target=local || ["minimum","maximum","length","metaphor","advice","favorite"].includes(key) ? basic : extra;
    target.append(field(label,n,{article:"speech",text,origin}));
    n.oninput=()=>{
      if (!n.value.trim()) delete rules[key];
      else rules[key]=kind==="list"?n.value.split("\n").map(v=>v.trim()).filter(Boolean):
        kind==="count"?Number(n.value):n.value;
    };
  }
  return group("speech",basic,local?null:advanced("Дополнительные правила речи",extra));
}

function facetControls(mask, catalog, article="masks") {
  const box = group("mask-facets", title(article==="diary" ? "Черты дневника" : "Черты маски"),
    note("Каждая черта добавляет в промпт свой текст и пример. Нажми «i», чтобы их прочитать."));
  const flags = {};
  for (const [key, facet] of Object.entries(catalog)) {
    const control = input("", "", "checkbox");
    flags[key] = control.checked = Boolean(mask.facets[key]);
    control.oninput = () => {
      flags[key] = control.checked;
      mask.facets = flags;
    };
    const label = el("label","check");
    label.append(control, document.createTextNode(facet.name));
    box.append(group("check-pair",label,info(facet.name,control,{article})));
  }
  return box;
}

function referenceExamples(config) {
  if (config.library) {
    const entries = references(config,"diary");
    return details("Эталонные реплики · "+entries.length, button("Открыть библиотеку",()=>ui.go("library"),"link"),
      pre(entries.map(([,line])=>line.text).join("\n\n")));
  }
  const corpus = config.prompts["apples/examples.txt"].trim();
  const sections = corpus.split(/^## /m).filter(Boolean).map(part => {
    const [heading, ...entries] = part.trim().split(/\n\n+/);
    return details(heading + " · " + entries.length, pre(entries.join("\n\n")));
  });
  return details(ui.data.labels["apples/examples.txt"], ...sections);
}

function moodEditor(config) {
  const options = {choose:{name:"Выбор настроения · разговор",path:ui.data.dialogueChooser},
    diary:{name:"Выбор настроения · дневник и стихи",path:ui.data.chooser}, ...ui.data.dispositions};
  const selectMood = select(Object.fromEntries(Object.entries(options).map(([id,item])=>[id,item.name])));
  const pane = group("");

  const draw = () => {
    const key = selectMood.value;
    const {path,indices} = options[key];
    pane.replaceChildren();
    if (indices) {
      const tags = input(config.mood_tags[key].join(", "), "Слова через запятую", "area");
      tags.required = true;
      tags.className = "mood-tags";
      tags.oninput = () => {
        config.mood_tags[key] = tags.value.split(/[,\n]/).map(word=>word.trim()).filter(Boolean);
        tags.setCustomValidity(config.mood_tags[key].length ? "" : "Укажи хотя бы один тег.");
      };
      pane.append(field("Теги для автовыбора",tags),
        group("spread",note("Разделяй слова запятыми. Теги нужны только для выбора маски."),
          button("Посмотреть автовыбор",()=>preview(config,"apples","reaction","choose"),"link")));
    }
    const prompt = input(config.prompts[path],"","area");
    prompt.required=true;
    prompt.className="large";
    prompt.oninput=()=>{config.prompts[path]=prompt.value;};
    pane.append(field(indices ? "Промпт настроения" : "Как Лиза выбирает настроение",prompt));
    if (indices) {
      const linked=references(config,key);
      pane.append(details("Эталоны для дневника · "+linked.length,
        button("Править в библиотеке",()=>ui.go("library",{target:key}),"link"),
        pre(linked.map(([,line])=>line.text).join("\n\n"))));
    }
    pane.append(row(button("Сохранить",()=>save(config,"Лиза · "+options[selectMood.value].name),"primary"),
      button("Предпросмотр",()=>key==="diary" ? preview(config,"apples","free","choose") : preview(config,"apples","reaction",key)),
      button("Исходный текст",()=>{
        prompt.value=config.prompts[path]=ui.data.base[path];
        ui.dirty=true;
      },"link")));
  };
  selectMood.oninput=e=>e.stopPropagation();
  selectMood.onchange=draw;
  draw();
  return group("mask-editor",title("Расположения духа · "+Object.keys(ui.data.dispositions).length),
    note("Выбери маску, чтобы изменить её теги и промпт. Все правки сохранятся одной версией."),
    field("Промпт для редактирования",selectMood),pane);
}

function maskEditor(body, config, key="apples", task="reaction") {
  const tabs = row(), editor = group("mask-editor");
  function open(id) {
    if (!ui.canLeave()) return;
    page("masks",{key:id,task});
  }
  for (const [k,m] of Object.entries(config.masks)) {
    tabs.append(button((m.archived ? "Архив · " : "") + (m.name || "Новая"), () => open(k), k === key ? "primary" : "button"));
  }
  const m = config.masks[key];
  const onlyReaction = manualReaction(key);
  if (onlyReaction) task="reaction";
  const name = input(m.name,"Название"), desc = input(m.description,"Чем отличается эта маска","area"),
    text = input(m.text,"Как Лиза говорит в этой маске","area"), rules = input(m.rules,"Когда выборщику стоит её предложить","area"),
    temp = input(m.temperature,"Из настроек шага","number");
  text.className = "large";
  // Редактируем выразительный абзац самой инструкции, сохраняя единый текст в обоих редакторах.
  const starts = {apples:"О человеческих чувствах"};
  const tone=input("", "Коротко опиши тон и ритм ответа","area");
  let section;
  function readTone(){
    const parts=text.value.split("\n");
    let index=parts.findIndex(t=>starts[key] && t.startsWith(starts[key]));
    // После замены первой фразы ищем прежний абзац по его окружению.
    const base=ui.data.defaultMasks[key]?.text.split("\n") || [];
    const original=base.findIndex(t=>t.startsWith(starts[key]));
    if(index<0 && original>0 && parts[0]===base[0] && parts.length>original &&
       parts.slice(0,original).join("\n")===base.slice(0,original).join("\n")) index=original;
    if(index<0) index=parts.findIndex(t=>t.trim() && !t.startsWith("#"));
    if(index<0) index=parts.length-1;
    const next=parts.findIndex((t,i)=>i>index && (!t.trim() || (key==="observer" && t.startsWith("Оставь вывод"))));
    const end=next<0 ? parts.length : next;
    section={start:parts.slice(0,index),end:parts.slice(end)};
    tone.value=parts.slice(index,end).join("\n");
  }
  readTone();
  text.addEventListener("input",readTone);
  tone.oninput=()=>{
    text.value=[...section.start,tone.value,...section.end].join("\n");
    sync();
  };
  name.maxLength = 48;
  temp.min=0; temp.max=2; temp.step=0.01;
  const [scopeLabel,scope]=checkbox("Только для обычной реакции",m.reaction_length_only);
  const [activeLabel,active] = checkbox("Активна",m.active);
  const [autoLabel,auto] = checkbox("Автовыбор",m.auto);
  active.disabled = true;
  const sync = () => {
    Object.assign(m,{name:name.value.trim(), description:desc.value, rules:rules.value, active:active.checked, reaction_length_only:scope.checked,
      temperature:temp.value === "" ? null : Number(temp.value), auto:auto.checked});
    maskText(config,key,text.value);
  };
  const persist = async () => {
    sync();
    await save(config,"Маска · " + m.name);
    await page("masks",{key,task});
  };
  const examples = group("");
  const renderExamples = () => {
    examples.replaceChildren();
    for (const ex of config.examples.filter(x => x.mask === key && x.task === task)) {
      const remove = button("Убрать из промпта", () => {
        removeExtra(config,ex.id); ui.dirty = true; renderExamples();
      }, "link");
      remove.disabled=addExample.disabled;
      const example=extraFor(config,ex.id);
      examples.append(group("entry",note(example?.uses.extra.cue ?? ex.input),el("p","",example?.text ?? ex.answer),remove));
    }
  };
  const addExample = button("+ Добавить пример", () => {
    const request = input("", "Ситуация", "area"), answer = input("", "Реплика Лизы", "area");
    modal(task==="ask" ? "Пример вопроса /ask" : "Пример реакции",field("Запрос",request),field("Ответ",answer),
      button("Добавить в маску", () => {
        if (!request.value.trim() || !answer.value.trim()) throw Error("Заполните обе реплики.");
        config.examples.push({id:identifier(),task,mask:key,input:request.value,answer:answer.value});
        ui.dirty = true; renderExamples(); close();
      }, "primary"));
  });
  const showPreview = button("Предпросмотр", () => {sync(); return preview(config,key,task);});
  const chat = button("В чат с маской",async () => {
    if (ui.dirty) await persist();
    ui.chat(null);
    $("mask").value = key;
    $("mask").dispatchEvent(new Event("change"));
    $("input").focus();
  });
  const compare = button("Сравнить",async () => {
    if (ui.dirty) await persist();
    await ui.go("arena",{mask:key,mode:"models",task});
  });
  const tools = row(button("Сохранить", persist, "primary"),showPreview,chat,compare);
  if (ui.data.defaultMasks[key]) tools.append(button("Исходная маска", () => {
    config.masks[key] = structuredClone(ui.data.defaultMasks[key]);
    maskText(config,key,config.masks[key].text);
    ui.dirty = true; maskEditor(body,config,key,task);
  },"link"));
  for (const node of [name,desc,text,rules,temp,active,auto,scope]) node.addEventListener("input",sync);
  desc.maxLength=rules.maxLength=2000; text.maxLength=100000;
  text.required=name.required=true;
  const mode = group("mask-mode");
  mode.setAttribute("role","group");
  mode.setAttribute("aria-label","Настройки маски для выбранного действия");
  for (const [value,caption] of [["reaction","Реакция"],["ask","/ask"]]) {
    const tab=el("button","",caption);
    tab.type="button";
    tab.value=value;
    tab.onclick=()=>{ task=value; refresh(); };
    mode.append(tab);
  }
  const status=note("");
  status.setAttribute("aria-live","polite");
  const composition=button("Изменить состав запроса",()=>ui.go("composition"),"link");
  const facets=ui.data.maskFacets[key] ? facetControls(m,ui.data.maskFacets[key]) : null;
  const speech=speechEditor(m.speech,key), speechTitle=title("Свои речевые привычки");
  const limitNote=note(""), exampleBox=details("Дополнительные примеры",examples,addExample);
  const autoNote=note("");
  // Переключение действия меняет доступность полей, сохраняя их значения и несохранённые правки.
  function refresh() {
    const ask=task==="ask", off=m.archived || !active.checked;
    const options=ask ? null : config.reaction_options;
    const automatic=!onlyReaction && options?.auto_mask!==false;
    const speechOn=config.speech_enabled && options?.speech!==false;
    const examplesOn=options?.examples!==false;
    for (const tab of mode.children) tab.setAttribute("aria-pressed",String(tab.value===task));
    const disabled=[];
    if (!onlyReaction && !automatic) disabled.push("автовыбор");
    if (!speechOn) disabled.push("речевые привычки");
    if (!examplesOn) disabled.push("дополнительные примеры");
    status.textContent=m.archived ? "Маска в архиве. Верни её из архива, чтобы изменить настройки." :
      off ? "Маска выключена. Включи «Активна», чтобы изменить настройки." :
      disabled.length ? "Отключено · "+disabled.join(", ") : "";
    composition.hidden=off || !disabled.length;
    for (const n of [name,desc,tone,text,temp,showPreview,chat,compare]) n.disabled=off;
    for (const n of facets?.querySelectorAll("input") || []) n.disabled=off;
    temp.placeholder="По умолчанию · "+(config.temperatures[task]??ui.data.steps[task][2]);
    auto.disabled=off || !automatic || key==="lunar";
    rules.disabled=off || !automatic || !auto.checked;
    rules.required=auto.checked;
    autoNote.textContent=off ? "" : !automatic ? "Автовыбор реакций выключен в составе запроса." :
      !auto.checked ? "Чтобы задать условия, включи «Автовыбор»." : "";
    scope.disabled=off || !speechOn;
    const limited=ask && scope.checked;
    limitNote.textContent=limited && !scope.disabled ? "Для /ask действуют общие границы числа предложений." : "";
    speechTitle.textContent="Свои речевые привычки"+(scope.disabled ? " · выключены" : "");
    for (const n of speech.querySelectorAll("[name]")) {
      n.disabled=scope.disabled || (limited && ["minimum","maximum"].includes(n.name));
    }
    addExample.disabled=off || !examplesOn;
    exampleBox.querySelector("summary").textContent="Дополнительные примеры"+(addExample.disabled ? " · выключены" : "");
    renderExamples();
  }
  for (const n of [active,auto,scope]) n.addEventListener("input",refresh);
  refresh();
  editor.append(group("mask-state",group("spread",onlyReaction ? note("Реакции и самостоятельные записи") : mode,activeLabel),
    group("mask-hint",status,composition)),
    field("Название",name),field("Описание",desc),note("Название и описание видны в студии. В промпт маски они не входят."),
    field("Манера речи",tone));
  const language = "apples/language.md";
  if (config.prompts[language]) {
    const rules = input(config.prompts[language],"","area");
    rules.required = true;
    rules.className = "large";
    rules.oninput = () => {config.prompts[language] = rules.value;};
    editor.append(field(ui.data.labels[language], rules),
      note("Общая инструкция для всех масок действует и при выключенных речевых привычках."));
  }
  editor.append(referenceExamples(config));
  if (facets) editor.append(facets);
  editor.append(advanced("Тонкая настройка маски",grid(field("Температура",temp,{article:"masks",origin:m.temperature==null?"Унаследовано":"Изменено вручную"}),onlyReaction ? null : autoLabel),
      ...(onlyReaction ? [] : [field("Условия автовыбора",rules),autoNote]),field("Промпт маски",text),
      speechTitle,...(onlyReaction ? [] : [scopeLabel,limitNote]),speech,exampleBox),tools);
  if (ui.data.dispositions) body.replaceChildren(moodEditor(config),title("Общая манера речи"),editor);
  else body.replaceChildren(tabs,editor);
}

async function history(body) {
  const name = input("", "Например, «Сдержанная Лиза»"), comment = input("", "Что изменилось");
  const compare = () => {
    const left = select(versions(), ui.data.versions[1]?.id ?? ui.data.revision);
    const right = select(versions(),ui.data.revision), diff = group("");
    let request = 0;
    async function render() {
      const current = ++request;
      diff.replaceChildren(note("Загрузка…"));
      try {
        const result = await ui.api("versions/" + left.value + "?other=" + right.value);
        if (current === request) diff.replaceChildren(versionDiff(result.diff));
      } catch (err) {
        if (current === request) diff.replaceChildren(el("p","warning",err.message));
      }
    }
    left.onchange = right.onchange = render;
    modal("Сравнить версии",grid(field("Было",left),field("Стало",right)),diff);
    return render();
  };
  const file = input("", "", "file");
  file.accept = ".json";
  const reload = () => page("versions");
  const restore = async id => {
    const result = await ui.api("versions/" + id);
    const available = Object.entries(ui.data.labels).filter(([key])=>Object.hasOwn(result.edition.prompts,key));
    const path = select({"":"Вся конфигурация", ...Object.fromEntries(available)});
    modal("Восстановить v" + id, field("Компонент",path),note("Будет создана новая версия. История сохранится."),
      button("Восстановить",async () => {
        const restored = path.value && ui.data.library && restoreUses(path.value, result.edition);
        const game = ui.data.manualReactions.find(key=>path.value==="masks/lisa-"+key+".md");
        if (path.value==="lisa_diary") {
          const data = edition();
          data.lisa_diary = result.edition.lisa_diary;
          await save(data,"Дневник Лизы из v" + id);
        } else if (game) {
          const data = edition();
          maskText(data,game,result.edition.prompts[path.value]);
          data.masks[game].facets = result.edition.masks[game].facets;
          await save(data,data.masks[game].name+" из v" + id);
        } else if (restored) {
          await save(restored,"Инструкция и её реплики из v" + id);
        } else if (path.value) {
          const step = Object.keys(ui.data.steps).find(k=>ui.data.steps[k][1] === path.value);
          const temp = step ? result.edition.temperatures[step] ?? ui.data.steps[step][2] : null;
          update(await ui.api("settings","PUT",{revision:ui.data.revision,path:path.value,
            text:result.edition.prompts[path.value],temperature:temp}));
        } else await save(result.edition,"Из версии v" + id);
        close(); await reload();
      },"primary"));
  };
  body.append(grid(field("Имя снимка",name), field("Комментарий",comment)),
    row(button("Создать снимок",async () => {await save(edition(), name.value, comment.value); await reload();},"primary")),
    row(button("Сравнить версии",compare),button("Импорт JSON",()=>file.click()),button("Экспорт JSON",() => {
        const a = el("a");
        a.href = URL.createObjectURL(new Blob([JSON.stringify(edition(),null,2)],{type:"application/json"}));
        a.download = "yablonnaya-v" + ui.data.revision + ".json"; a.click();
        setTimeout(()=> URL.revokeObjectURL(a.href), 1000);
      })),title("История изменений"));
  file.onchange = async () => {
    try {
      const loaded = JSON.parse(await file.files[0].text());
      await save(loaded,"Импорт JSON"); await reload();
    } catch (err) {ui.notice(err.message);}
  };
  for (const v of ui.data.versions) {
    body.append(group("spread entry",group("",el("strong","","v" + v.id + "  " + (v.name || "Снимок")),
      note([v.created + " UTC",v.comment].filter(Boolean).join(" · "))),
      button("Восстановить",()=>restore(v.id))));
  }
}

async function publication(body) {
  const preview = await ui.api("publication");
  const data = preview.edition, report = preview.report;
  const extras=data.library ? references(data,"extra").map(([,line])=>({
    mask:"apples",input:line.uses.extra.cue,answer:line.text
  })) : data.examples;
  body.append(note("Версия v" + ui.data.revision + " будет записана в prompts/published/apples.json. Telegram получит её после следующего деплоя через Git."),
    note("Анализ настроения " + (data.mood_enabled ? "включён" : "выключен") +
      " · Речевые привычки " + (data.speech_enabled ? "включены" : "выключены")),
    title("Последняя проверка"),note(report ? report.status + " · пройдено " + report.passed + " из " + report.total : "Для этой версии ещё нет отчёта."),
    title("Изменения относительно проекта"), versionDiff(preview.diff),
    referenceExamples(data),title("Дополнительные примеры · " + extras.length));
  for (const ex of extras) body.append(group("entry",note(data.masks[ex.mask].name + " · " + ex.input),el("p","answer",ex.answer)));
  body.append(row(button("Посмотреть JSON",()=>modal("Файл публикации",pre(data)))));
  if (!preview.diff) return;
  const [label, approval] = checkbox("Я проверил изменения и примеры, которые попадут в историю Git.",false);
  const write = button("Записать в проект", async () => {
    if (!approval.checked) return;
    update(await ui.api("publication","POST",{token:preview.token}));
    await page("publish"); ui.notice("Версия записана в проект. Деплой выполняется отдельно.");
  },"primary");
  write.disabled = true;
  approval.onchange = () => {write.disabled = !approval.checked;};
  body.append(label, row(write));
}
