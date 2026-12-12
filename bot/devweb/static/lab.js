import {ui, el, group, title, row, grid, note, details, pre, button, field, input, select, checkbox,
  modal, close, edition, masks, versions, save, scales} from "./controls.js";

const modes = {reaction:"Реакция",ask:"Вопрос /ask"};
const labels = ["В характере", "Слишком ИИ", "Банально", "Многословно", "Слишком грубо", "Исправить"];
const model = id => ui.studio.models[id] || id;
const post = (path, data) => ui.api(path,"POST",data);
const votes = ["A", "B", "C"];
const pick = (turn, source) => ({
  task:turn.task, input:turn.input, source, revision:turn.revision, mask:turn.voice, model:turn.model,
  temperature:turn.steps.at(-1)?.temperature, traits:turn.traits
});

function inspect(turn, source, shared=[]) {
  const parts = [];
  const stepList = [...shared,...turn.steps];
  const active = stepList.at(-1);
  parts.push(note([model(turn.model),turn.voiceName,"v" + turn.revision].filter(Boolean).join(" · ")));
  if (turn.traits) parts.push(note(Object.entries(ui.data.scales).map(([key,info]) => info[0] + " " + turn.traits[key] + "/5").join(" · ")));
  if (turn.decision) parts.push(details("Решение о маске",pre(turn.decision)));
  if (turn.checks) {
    parts.push(note(turn.checks.sentences + " предл. · " + turn.checks.words + " слов"));
    for (const issue of turn.checks.issues) parts.push(el("p","warning",issue));
    if (!turn.checks.issues.length) parts.push(note("Формальные проверки пройдены"));
  }
  if (active?.sections) {
    parts.push(title("Состав промпта"));
    for (const [name,text] of Object.entries(active.sections)) parts.push(details(name,pre(text)));
    const data = active.input.map(n=>n.content).join("\n");
    for (const [key,label] of [["SESSION_TRANSCRIPT","История"],["PROFILE_CONTEXT","Память"],
      ["CURRENT_MESSAGE_ANALYSIS","Анализ записи"],["COMMUNICATION_GUIDANCE","Пожелания к общению"]]) {
      const value = data.split("<<<" + key + "\n")[1]?.split("\n" + key + ">>>")[0];
      if (value) parts.push(details(label,pre(value)));
    }
  }
  parts.push(title("Шаги обработки"));
  for (const step of stepList) {
    const info = [step.provider,step.model,step.temperature != null ? "t = " + step.temperature : "",
      step.ms != null ? step.ms + " мс" : "",step.tokens != null ? step.tokens + " ток." : "",
      step.cost != null ? "Стоимость " + step.cost : "",step.prompt_hash].filter(Boolean);
    const items = [note(info.join(" · "))];
    for (const [label,value] of [["Системный промпт",step.system],["Данные запроса",step.input],
        ["Результат",step.result],["Итог",step.final]]) {
      if (value !== undefined) items.push(title(label),pre(value));
    }
    if (step.task) items.push(button("Редактировать промпт", () => {
      close(); return ui.go("editor",{path:ui.data.steps[step.task][1]});
    }));
    parts.push(details(step.label + " · " + step.status,...items));
  }
  if (turn.answer || (source && turn.task && turn.status === "готово")) parts.push(bottom(turn,source));
  modal("Инспектор",...parts);
}

function response(turn) {
  return turn.answer || turn.steps.at(-1)?.final || turn.messages.at(-1)?.text;
}
function rate(turn) {
  const answer = response(turn), corrected = input("", "Как должна ответить Лиза?", "area");
  const choice = select(Object.fromEntries(labels.map(x=>[x,x])));
  const request = input(turn.input,"Исходная реплика","area");
  modal("Оценить ответ", note("Эти реплики сохранятся в локальной библиотеке. Добавить пример в промпт можно отдельно."),
    field("Ситуация",request),pre(answer),field("Оценка",choice),field("Твой вариант",corrected),
    button("Сохранить оценку",async () => {
      if (choice.value === "Исправить" && !corrected.value.trim()) throw Error("Введите свой вариант.");
      await post("library/feedback",{...pick(turn),input:request.value,answer,label:choice.value,corrected:corrected.value});
      close(); ui.notice("Оценка добавлена в предпочтения");
    },"primary"));
}
function saveCase(turn, done) {
  const text = input(turn?.input?.replace(/^\/ask\s*/,"") || "","","area");
  const groupName = input("", "Мои ситуации"), task = select(modes, turn?.task);
  const context = input("","Предыстория","area"), expect = input("","Что важно услышать от Лизы"),
    avoid = input("","По одной фразе на строку","area");
  modal("Новый сценарий",grid(field("Группа",groupName),field("Режим",task)),field("Сообщение",text),
    field("Контекст",context),field("Критерий для ручной оценки",expect),field("Нежелательные фразы",avoid),
    button("Сохранить сценарий", async () => {
      await post("library/case",{group:groupName.value || "Мои ситуации",task:task.value,input:text.value,
        context:context.value,expect:expect.value,avoid:avoid.value});
      close(); ui.notice("Сценарий сохранён"); await done?.();
    },"primary"));
}
function bottom(turn, source) {
  const line = row();
  if (source) {
    for (const [name,single] of [["Повторить",true],["Сравнить",false]]) line.append(button(name,() => {
      close(); return ui.go("arena",{...pick(turn,source), single});
    },"link"));
  }
  line.append(button("Оценить",()=>rate(turn),"link"),button("В тесты",()=>saveCase(turn),"link"));
  return line;
}
export function actions(turn,source,shared=[]) {
  const line = row(button("Инспектор · " + (shared.length + turn.steps.length),()=>inspect(turn,source,shared),"link"));
  line.classList.add("turn-actions");
  if (turn.task && turn.status === "готово" && response(turn)) {
    line.append(...Array.from(bottom(turn,source).children));
    let selected = "";
    const ban = button("Лиза так не говорит",()=> {
      const value = input(selected || response(turn),"","area"), replacement = input("","Желательная замена");
      modal("Лиза так не говорит",field("Фраза",value),field("Заменить на",replacement),
        button("Добавить в общую речь",async () => {
          if (!value.value.trim()) return;
          const data = edition();
          (data.speech.replace ??= []).push([value.value.trim(),replacement.value.trim()].filter(Boolean).join(" → "));
          await save(data,"Речевые привычки"); close();
        },"primary"));
    },"link");
    ban.onpointerdown = () => {
      const phrase = window.getSelection()?.toString()?.trim();
      selected = phrase && response(turn).includes(phrase) ? phrase : "";
    };
    line.append(ban);
  }
  return line;
}

function configBox(opts, index=0, testing=false) {
  const version = select(versions(),opts.revision ?? ui.data.revision);
  const modelName = select(ui.studio.models,opts.model);
  const mask = select(masks(), opts.mask || "lunar");
  const temp = input(opts.temperature,"По настройкам","number");
  temp.min=0; temp.max=2; temp.step=.05;
  let traits, active;
  const traitsBox = group("");
  const content = group("variant",
    title(testing ? "Параметры прогона" : "Вариант " + votes[index]),
    field("Модель",modelName),grid(field("Маска",mask),field("Температура",temp)),
    field("Версия",version),details("Характер",traitsBox));
  async function refresh(specific) {
    const id = Number(version.value);
    const data = id === ui.data.revision ? ui.data : (await ui.api("versions/" + id)).edition;
    if (id !== Number(version.value)) return;
    const previous = specific?.mask || mask.value;
    const choices = masks(data);
    mask.replaceChildren(...Object.entries(choices).map(([k,v])=>new Option(v,k)));
    mask.value = Object.hasOwn(choices,previous) ? previous : "lunar";
    traits = structuredClone(specific?.traits || data.traits);
    traitsBox.replaceChildren(scales(traits));
    active = id;
  }
  version.onchange = () => refresh().catch(err=>ui.notice(err.message));
  const ready = refresh(opts);
  return {content,ready, value:() => {
    if (active !== Number(version.value)) throw Error("Дождись загрузки версии.");
    return {mask:mask.value,model:modelName.value,revision:active,temperature:temp.value === "" ? null : Number(temp.value),traits};
  }};
}

function listen(id, render) {
  const events = new EventSource("/api/jobs/" + id + "/events");
  events.onmessage = event => {
    const state = JSON.parse(event.data);
    if (state.status !== "выполняется") events.close();
    render(state);
  };
  events.onerror = () => {
    if (events.readyState === EventSource.CLOSED) ui.notice("Эксперимент недоступен.");
  };
}
let lastArena;
export function forgetArena() { lastArena = null; }
export async function arena(body, opts={}) {
  const count = select({2:"Два варианта",3:"Три варианта"},2);
  const preset = select({models:"Модели",masks:"Маски",versions:"Версии",traits:"Характер",temps:"Температуры"},opts.mode);
  const task = select(modes,opts.task);
  const request = input(opts.input || "", "Что скажешь Лизе?", "area");
  request.readOnly = task.disabled = Boolean(opts.source);
  let configs;
  const boxes = group("variants"), result = group("");
  const setup = () => {
    configs = Array.from({length:opts.single ? 1 : Number(count.value)},(_,i) => {
      const data = {...opts};
      if (preset.value === "models") {
        const keys = Object.keys(ui.studio.models);
        data.model = keys[(Math.max(0,keys.indexOf(opts.model)) + i)%keys.length];
      } else if (preset.value === "masks") {
        const keys = Object.keys(masks());
        data.mask = keys[(Math.max(0,keys.indexOf(opts.mask)) + i)%keys.length];
      } else if (preset.value === "versions") {
        data.revision = ui.data.versions[i]?.id || ui.data.revision;
        delete data.traits;
        delete data.temperature;
      }
      else if (preset.value === "temps") data.temperature = [.2,.7,1.1][i];
      else data.traits = {...ui.data.traits, warmth:[1,5,3][i]};
      const field = configBox(data,i);
      if (preset.value === "traits") field.content.querySelector("details").open = true;
      return field;
    });
    boxes.replaceChildren(...configs.map(c=>c.content));
  };
  preset.onchange = count.onchange = setup;
  setup();
  const form = el("fieldset");
  if (!opts.single) form.append(grid(field("Сравнить",preset),field("Количество",count)));
  form.append(boxes,field("Режим",task),field(opts.source ? "Сохранённый контекст" : "Сообщение",request));
  const start = async () => {
    if (!opts.source && !request.value.trim()) throw Error("Введите сообщение.");
    await Promise.all(configs.map(c=>c.ready));
    const state = await post("jobs",{input:request.value,task:task.value,source:opts.source,
      variants:configs.map(c=>c.value())});
    bind(state);
  };
  function draw(state) {
    if (!body.isConnected && !lastArena) return;
    const busy = state.status === "выполняется";
    const voted = state.vote != null;
    form.disabled = busy;
    const command = data => post("jobs/" + state.id,data);
    const cards = group("variants"), decisions = row();
    for (const t of state.variants) {
      const card = group("variant", title(votes[t.id] + " · " + model(t.model)),
        note(t.voiceName + " · v" + t.revision + " · t = " + (t.steps.at(-1)?.temperature ?? t.temperature ?? "авто")),
        el("div","answer",t.answer || t.preview || t.status));
      if (t.steps.length) card.append(actions({...t,input:state.case.input}, null, state.steps));
      if (!busy && !voted && state.status === "готово") card.append(button("↻ Повторить",async () => {
        bind(await command({action:"retry",index:t.id}));
      }));
      if (state.vote === t.id) card.classList.add("chosen");
      cards.append(card);
    }
    if (busy) decisions.append(note("Выполняется…"), button("Остановить",()=>command({action:"stop"})));
    else if (state.status !== "готово") decisions.append(note(state.status),pre(state.steps.at(-1)?.result || "Проверьте подключение к модели."));
    else if (state.variants.length > 1 && state.variants.every(t=>t.answer)) {
      if (voted) {
        decisions.append(note(typeof state.vote === "number" ? "Выбран вариант " + votes[state.vote] :
          state.vote === "tie" ? "Ничья" : "Все варианты не подошли"));
        if (Number.isInteger(state.vote)) decisions.append(button("Продолжить в новом чате",async () => {
          const chat = await command({action:"fork"});
          ui.studio.chats.unshift(chat); ui.chat(chat);
        },"primary"));
      } else {
        for (const winner of [...state.variants.map(t=>t.id),"tie","bad"]) {
          const name = winner === "tie" ? "Ничья" : winner === "bad" ? "Все плохие" : "Лучше " + votes[winner];
          decisions.append(button(name,async () => {draw(await command({action:"vote",winner}));}));
        }
      }
    }
    result.replaceChildren(title("Ответы"),note(state.case.input),cards,decisions);
    if (body.isConnected || lastArena?.id === state.id) lastArena = state;
  }
  function bind(state) {
    draw(state); listen(state.id,draw); result.scrollIntoView({block:"nearest"});
  }
  form.append(row(button(opts.single ? "Повторить ответ" : "Сравнить ответы", start, "primary"),
    opts.source ? button("Другой запрос",()=>ui.go("arena")) : null));
  body.append(note(opts.source ? "Используется контекст на момент исходного ответа. Дневник не изменится." :
    "Анализ выполняется один раз моделью A. Варианты получают одинаковые данные."),form,result);
  if (opts.single) await start();
  else if (lastArena && !Object.keys(opts).length) {
    if (lastArena.status === "выполняется") bind(lastArena); else draw(lastArena);
  }
}

export async function preferences(body) {
  const [feedback, results] = await Promise.all(["feedback","vote"].map(kind=>ui.api("library/" + kind)));
  const filters = [], filterBox = group("grid"), list = group("");
  const wins = new Map(), counts = new Map();
  for (const vote of results) vote.variants.forEach((v,i) => {
    for (const key of [model(v.model),v.voiceName,"v"+v.revision]) {
      const data = wins.get(key) || [0,0]; data[1]++;
      if (i === vote.winner) data[0]++;
      wins.set(key,data);
    }
  });
  for (const item of feedback) counts.set(item.label,(counts.get(item.label)||0)+1);
  const stat = details("Статистика · " + results.length + " сравнений, " + feedback.length + " оценок",
    title("Победы / участия"), ...Array.from(wins,([k,v])=>note(k+" · "+v.join(" / "))),
    title("Оценки"),...Array.from(counts,([k,n])=>note(k + " · " + n)));
  body.append(note("Только выбранные вручную примеры входят в промпт и следующую публикацию."),stat,filterBox,list);
  for (const [k,name,labelsMap] of [["mask","Маска",masks()],["task","Действие",modes],
      ["model","Модель",ui.studio.models],["label","Оценка",{}]]) {
    const filter = select({"":"Все",...Object.fromEntries(feedback.map(f=>[f[k],labelsMap[f[k]] || f[k]]))});
    filter.onchange = render;
    filters.push(f=>!filter.value || filter.value === f[k]);
    filterBox.append(field(name,filter));
  }
  function render() {
    list.replaceChildren();
    for (const f of feedback.filter(f=>filters.every(match=>match(f)))) {
      const id = "feedback-" + f.id;
      const included = ui.data.examples.some(ex=>ex.id===id);
      const chosen = button(included ? "Убрать из промпта" : "Включить в промпт",async () => {
        const data = edition();
        if (included) data.examples = data.examples.filter(ex=>ex.id!==id);
        else data.examples.push({id,input:f.input,answer:f.corrected || f.answer,mask:f.mask,task:f.task});
        await save(data,"Эталонные примеры");
        render();
      },included ? "primary" : "button");
      list.append(group("entry",title(f.label),note([model(f.model),ui.data.masks[f.mask]?.name || f.mask,
        modes[f.task],"v"+f.revision].join(" · ")),pre(f.input),el("p","answer",f.answer),
        f.corrected ? group("correction",title("Твой вариант"),el("p","answer",f.corrected)) : null,
        row(chosen,button("В тесты",()=>saveCase(f),"link"),button("Удалить",async () => {
          if (included) throw Error("Сначала убери пример из промпта.");
          if (!confirm("Удалить оценку и реплики из библиотеки? Сохранённые версии не изменятся.")) return;
          await post("library/feedback",{delete:f.id}); await ui.go("preferences");
        },"link"))));
    }
    if (!list.children.length) list.append(note("Пока нет подходящих оценок. Нажми «Оценить» под ответом в чате или сравнении."));
  }
  render();
}

let runningTest;
export async function tests(body) {
  const cases = await ui.api("library/case");
  const box = configBox({},0,true);
  const selected = [], checklist = group("case-list"), count = note(""), form = el("fieldset");
  const summary = () => {
    const chosen = selected.filter(s=>s.control.checked);
    const calls = chosen.reduce((n,item)=>n+(item.data.task==="ask" ? 1 : 3),0);
    count.textContent = chosen.length + " сценариев · до " + calls + " запросов к API";
  };
  for (const category of new Set(cases.map(c=>c.group))) {
    const items = cases.filter(c=>c.group===category).map(c=>{
      const [label,control] = checkbox((c.task==="ask" ? "/ask · " : "") + c.input,true);
      selected.push({control,data:c}); control.onchange = summary;
      return label;
    });
    checklist.append(details(category+" · "+items.length,...items));
  }
  const toggle = value => {selected.forEach(item=>item.control.checked=value);summary();};
  summary();
  const status = group(""), reports = group("");
  async function history() {
    const rows = await ui.api("library/report");
    reports.replaceChildren(title("Отчёты"));
    if (!rows.length) { reports.append(note("Завершённые прогоны появятся здесь.")); return; }
    const options = Object.fromEntries(rows.map(r=>[r.id,"№" + r.id + " · v" + r.revision + " · " + r.created]));
    const left = select(options,rows[0].id), right = select({"":"Без сравнения",...options},rows[1]?.id ?? "");
    const output = group("variants");
    const render = () => {
      output.replaceChildren();
      for (const sel of [left,right]) {
        const r = rows.find(item=>item.id===Number(sel.value));
        if (!r) continue;
        const scores = r.rows.filter(x=>x.rating).map(x=>x.rating);
        const avg = list => list.length ? (list.reduce((a,b)=>a+b,0)/list.length).toFixed(1) : "—";
        const banned = r.rows.flatMap(x => x.issues).filter(x => x.startsWith("Запрещённое") || x.startsWith("Нежелательная")).length;
        const card = group("variant", title(model(r.model)),note(r.voiceName+" · v"+r.revision+" · "+r.status),
          el("strong","",r.passed + " из " + r.total + " прошли проверки"),
          note("Запрещённые выражения · " + banned),
          note("Повторы начала · " + r.repeated + "   /   Слов в среднем · " + avg(r.rows.map(t=>t.words))),
          note("Твоя оценка · " + avg(scores) + " из 5"));
        for (const [i,entry] of r.rows.entries()) {
          const rating = select({"":"Без оценки",1:"1",2:"2",3:"3",4:"4",5:"5"},entry.rating || "");
          rating.onchange = async () => {
            if (!rating.value) return;
            try {
              await post("library/report",{id:r.id,index:i,rating:Number(rating.value)});
              entry.rating = Number(rating.value); render();
            } catch(e) {ui.notice(e.message);}
          };
          card.append(details((entry.issues.length ? "△ " : "✓ ") + entry.case.input,
            note(entry.case.context),el("p","answer",entry.answer),note(entry.case.expect),
            ...entry.issues.map(x=>el("p","warning",x)),field("В характере Лизы",rating)));
        }
        output.append(card);
      }
    };
    left.onchange=right.onchange=render;
    reports.append(grid(field("Прогон",left),field("Сравнить с",right)),output);
    render();
  }
  function follow(job) {
    form.disabled = true;
    runningTest = job;
    listen(job.id,state=>{
      const busy = state.status === "выполняется";
      const progress = el("progress"); progress.max=state.total; progress.value=state.rows.length;
      const stop = button("Остановить",()=>post("jobs/"+job.id,{action:"stop"}));
      status.replaceChildren(row(progress,note(state.status+" · "+state.rows.length+" / "+state.total),busy?stop:null));
      if (!busy) {
        runningTest = null; form.disabled = false;
        history().catch(e=>ui.notice(e.message));
      }
    });
  }
  form.append(box.content,row(button("Выбрать все",()=>toggle(true),"link"),button("Снять выбор",()=>toggle(false),"link"),
    button("+ Свой сценарий",()=>saveCase(null,()=>ui.go("tests")),"link")),checklist,
    row(button("Запустить тесты",async ()=>{
      const ids = selected.filter(s=>s.control.checked).map(s=>s.data.id);
      if (!ids.length) throw Error("Выберите сценарии.");
      await box.ready;
      follow(await post("jobs",{variants:[box.value()],cases:ids}));
    },"primary"),count));
  body.append(note("Формат и речь проверяются автоматически. Характер оцениваешь ты по шкале от 1 до 5."),form,status,reports);
  if (runningTest) follow(runningTest);
  await history();
}
