import {ui, $, el, group, title, row, grid, note, details, pre, button, field, input, select,
  checkbox, modal, close, edition, masks, versions, update, save, scales, maskText, versionDiff} from "./controls.js";
import {arena, preferences, tests} from "./lab.js";

// На HTTP-адресе локальной сети randomUUID доступен не во всех браузерах.
function identifier() {
  return Array.from(crypto.getRandomValues(new Uint8Array(16)), x=>x.toString(16).padStart(2,"0")).join("");
}
const names = {
  history:"История", character:"Характер", masks:"Маски", speech:"Речевые привычки",
  preferences:"Предпочтения", versions:"Версии", publish:"Публикация", arena:"Сравнение", tests:"Тестирование"
};
export async function page(name, opts = {}) {
  const body = group("page-body");
  $("content").className = ["arena","tests"].includes(name) ? "wide" : "";
  $("content").replaceChildren(group("spread heading", el("h1","",names[name]),
    button("В чат", () => ui.go("workspace"), "link")), body);
  if (name === "history") {
    body.append(note("Тестовые чаты доступны до перезапуска стенда."));
    for (const c of ui.studio.chats) body.append(button(c.title, () => ui.chat(c), "history-entry"));
    if (!ui.studio.chats.length) body.append(button("Начать новый чат", () => ui.chat(null)));
    return;
  }
  if (name === "arena") return arena(body, opts);
  if (name === "tests") return tests(body);
  if (name === "preferences") return preferences(body);
  if (name === "versions") return history(body);
  if (name === "publish") return publication(body);
  const config = edition();
  body.oninput = () => { ui.dirty = true; };
  if (name === "masks") return maskEditor(body, config, opts.key);
  if (name === "speech") {
    const editor = speechEditor(config.speech);
    if (opts.phrase) {
      const area = editor.querySelector('[name="replace"]');
      area.value = [area.value, opts.phrase + " → "].filter(Boolean).join("\n");
      area.focus();
      ui.dirty = true;
    }
    body.append(note("Общие правила для реакций и /ask. Пустые поля сохраняют исходную манеру речи."), editor);
  } else {
    body.append(note("Общие черты Лизы для всех масок. Среднее положение сохраняет исходную манеру."),
      scales(config.traits, () => {ui.dirty = true;}));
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

export async function preview(data, key="lunar", task="reaction") {
  const mask = select(masks(data), key), mode = select({reaction:"Реакция", ask:"/ask"}, task);
  const output = group("");
  const render = async () => {
    const sections = await ui.api("sections", "POST", {edition:data, task:mode.value, mask:mask.value});
    output.replaceChildren();
    for (const [name, text] of Object.entries(sections)) {
      const part = details(name, pre(text));
      part.open = ["Характер","Речь","Примеры"].includes(name);
      output.append(part);
    }
    output.append(details("Весь промпт", pre(Object.values(sections).join("\n\n"))));
  };
  mask.onchange = mode.onchange = () => render().catch(e => ui.notice(e.message));
  await render();
  modal("Собранный промпт", grid(field("Маска", mask),field("Режим", mode)), output);
}

function speechEditor(rules, local=false) {
  const lists = group("grid"), controls = group("grid");
  for (const [key, [label, kind]] of Object.entries(ui.data.fields)) {
    const value = rules[key];
    const hint = local ? "Как в общих настройках" : "По умолчанию";
    let n;
    if (kind === "list") {
      n = input(value?.join("\n"), key === "replace" ? "Неудачная фраза → замена" : "По одному на строку", "area");
      lists.append(field(label,n));
    } else {
      if (kind === "count") {
        n = input(value, hint, "number");
        n.min = 1; n.max = 100;
      } else {
        n = select({"":hint, ...Object.fromEntries(kind.map(x => [x,x]))}, value);
      }
      controls.append(field(label,n));
    }
    n.name = key;
    n.oninput = () => {
      if (!n.value.trim()) delete rules[key];
      else rules[key] = kind === "list" ? n.value.split("\n").map(v=>v.trim()).filter(Boolean)
        : kind === "count" ? Number(n.value) : n.value;
    };
  }
  return group("speech", lists, controls);
}

function maskEditor(body, config, key="solar") {
  const tabs = row(), editor = group("");
  function open(id) {
    if (!ui.canLeave()) return;
    page("masks",{key:id});
  }
  function create(copy) {
    const fresh = "m_" + identifier().slice(0, 12);
    config.masks[fresh] = {...(copy ? structuredClone(config.masks[key]) : {text:"", speech:{}, rules:"", description:"",temperature:null}),
      name:copy ? config.masks[key].name + " · копия" : "", active:true, auto:false, archived:false};
    if (copy) {
      const examples = config.examples.filter(x => x.mask === key);
      config.examples.push(...examples.map(x => ({...x, mask:fresh, id:identifier()})));
    }
    ui.dirty = true;
    maskEditor(body, config, fresh);
  }
  for (const [k,m] of Object.entries(config.masks)) {
    tabs.append(button((m.archived ? "Архив · " : "") + (m.name || "Новая"), () => open(k), k === key ? "primary" : "button"));
  }
  tabs.append(button("+ Создать", () => {if (ui.canLeave()) create(false);}, "link"));
  const m = config.masks[key];
  const name = input(m.name,"Название"), desc = input(m.description,"Чем отличается эта маска"),
    text = input(m.text,"Как Лиза говорит в этой маске","area"), rules = input(m.rules,"Когда выборщику стоит её предложить","area"),
    temp = input(m.temperature,"Из настроек шага","number");
  text.className = "large";
  name.maxLength = 48;
  temp.min=0; temp.max=2; temp.step=0.01;
  const [activeLabel,active] = checkbox("Активна",m.active);
  const [autoLabel,auto] = checkbox("Автовыбор",m.auto);
  auto.disabled = active.disabled = key === "lunar" || m.archived;
  const sync = () => {
    Object.assign(m,{name:name.value.trim(), description:desc.value, rules:rules.value, active:active.checked,
      temperature:temp.value === "" ? null : Number(temp.value), auto:auto.checked});
    maskText(config,key,text.value);
  };
  const persist = async () => {
    sync();
    await save(config,"Маска · " + m.name);
    await page("masks",{key});
  };
  const examples = group("");
  const renderExamples = () => {
    examples.replaceChildren();
    for (const ex of config.examples.filter(x => x.mask === key)) {
      examples.append(group("entry", note((ex.task === "ask" ? "/ask · " : "") + ex.input), el("p","",ex.answer),
        button("Убрать из промпта", () => {
          config.examples = config.examples.filter(x=>x.id !== ex.id); ui.dirty = true; renderExamples();
        }, "link")));
    }
  };
  renderExamples();
  const addExample = button("+ Добавить пример", () => {
    const request = input("", "Ситуация", "area"), answer = input("", "Реплика Лизы", "area");
    const task = select({reaction:"Реакция",ask:"Вопрос /ask"});
    modal("Пример речи",field("Режим",task),field("Запрос",request),field("Ответ",answer),
      button("Добавить в маску", () => {
        if (!request.value.trim() || !answer.value.trim()) throw Error("Заполните обе реплики.");
        config.examples.push({id:identifier(),task:task.value,mask:key,input:request.value,answer:answer.value});
        ui.dirty = true; renderExamples(); close();
      }, "primary"));
  });
  const tools = row(button("Сохранить", persist, "primary"),
    button("Предпросмотр", () => {sync(); return preview(config,key);}),
    button("В чат с маской",async () => {
      if (ui.dirty) await persist();
      if (!m.active || m.archived) throw Error("Сначала активируйте маску.");
      ui.chat(null); $("mask").value = key; $("mask").dispatchEvent(new Event("change")); $("input").focus();
    }),
    button("Сравнить",async () => {
      if (ui.dirty) await persist();
      await ui.go("arena",{mask:key,mode:"masks"});
    }),
    button("Дублировать", () => { sync(); create(true); }, "link"));
  if (key !== "lunar") tools.append(button(m.archived ? "Вернуть из архива" : "В архив", async () => {
    m.archived = !m.archived; active.checked = !m.archived; auto.checked = false; await persist();
  }, "link"));
  if (ui.data.defaultMasks[key]) tools.append(button("Исходная маска", () => {
    config.masks[key] = structuredClone(ui.data.defaultMasks[key]);
    ui.dirty = true; maskEditor(body,config,key);
  },"link"));
  for (const node of [name,desc,text,rules,temp,active,auto]) node.addEventListener("input",sync);
  editor.append(grid(field("Название",name),field("Температура",temp)), field("Описание",desc),
    row(activeLabel,autoLabel), field("Условия автовыбора",rules),field("Промпт маски",text),
    details("Свои речевые привычки",speechEditor(m.speech,true)),details("Эталонные примеры",examples,addExample),tools);
  body.replaceChildren(tabs,editor);
}

async function history(body) {
  const name = input("", "Например, «Сдержанная Лиза»"), comment = input("", "Что изменилось");
  const left = select(versions(), ui.data.versions[1]?.id ?? ui.data.revision);
  const right = select(versions(),ui.data.revision), diff = group("");
  const compare = async () => {
    const result = await ui.api("versions/" + left.value + "?other=" + right.value);
    diff.replaceChildren(versionDiff(result.diff));
  };
  left.onchange = right.onchange = () => compare().catch(e=>ui.notice(e.message));
  const file = input("", "", "file");
  file.accept = ".json";
  const reload = () => page("versions");
  const restore = async id => {
    const result = await ui.api("versions/" + id);
    const path = select({"":"Вся конфигурация", ...ui.data.labels});
    modal("Восстановить v" + id, field("Компонент",path),note("Будет создана новая версия. История сохранится."),
      button("Восстановить",async () => {
        if (path.value) {
          const step = Object.keys(ui.data.steps).find(k=>ui.data.steps[k][1] === path.value);
          const temp = step ? result.edition.temperatures[step] ?? ui.data.steps[step][2] : null;
          update(await ui.api("settings","PUT",{revision:ui.data.revision,path:path.value,
            text:result.edition.prompts[path.value],temperature:temp}));
        } else await save(result.edition,"Из версии v" + id);
        close(); await reload();
      },"primary"));
  };
  body.append(grid(field("Имя снимка",name), field("Комментарий",comment)),
    row(button("Создать снимок",async () => {await save(edition(), name.value, comment.value); await reload();},"primary"),
      button("Экспорт JSON",() => {
        const a = el("a");
        a.href = URL.createObjectURL(new Blob([JSON.stringify(edition(),null,2)],{type:"application/json"}));
        a.download = "yablonnaya-v" + ui.data.revision + ".json"; a.click();
        setTimeout(()=> URL.revokeObjectURL(a.href), 1000);
      }),button("Импорт JSON",()=>file.click())),
    title("Сравнить версии"),grid(field("Было",left),field("Стало",right)),diff,title("История изменений"));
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
  await compare();
}

async function publication(body) {
  const preview = await ui.api("publication");
  const data = preview.edition, report = preview.report;
  body.append(note("Версия v" + ui.data.revision + " будет записана в prompts/published/voice.json. Telegram получит её после следующего деплоя через Git."),
    title("Последняя проверка"),note(report ? report.status + " · пройдено " + report.passed + " из " + report.total : "Для этой версии ещё нет отчёта."),
    title("Изменения относительно проекта"), versionDiff(preview.diff),
    title("Эталонные примеры · " + data.examples.length));
  for (const ex of data.examples) body.append(group("entry",note(data.masks[ex.mask].name + " · " + ex.input),el("p","answer",ex.answer)));
  body.append(details("Полный файл публикации",pre(data)));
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
