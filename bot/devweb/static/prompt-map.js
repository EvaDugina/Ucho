import {details, el, group, pre, select, ui} from "./controls.js";

const groups = [
  ["Инструкция модели", [
    ["traits","Шкалы характера","Теплота, откровенность и своенравие"],
    ["speech","Речевые привычки","Общие правила речи и настройки маски"],
    ["examples","Дополнительные примеры","Сохранённые эталоны реакции"]
  ]]
];

const scenarios = {reaction:"Реакция", liza:"/liza", poem:"/poem", service:"Без модели"};
function scenario(key, config, choice) {
  const sources = key === "liza" ? ui.data.contexts[choice][1] : [];
  const mode = key === "liza" ? (sources.includes("weather") ? "weather" : "free") : key;
  if (key === "service") return {
    intro:"Служебные действия",
    local:[["/pebble","Бросить камень. Ответ Лизы — «Больно.»"],
      ["/start","Зеркальце с миниатюрой «Ещё одна страница»."]],
    foot:"Эти команды работают без обращения к модели."
  };
  const options = config.reaction_options;
  const common = [["Личность Лизы"],["Лиза в яблоках","Манера речи"],
    options.traits && ["Шкалы характера","Значения вне середины"]];
  const mood = ["Выбранная маска","Название и промпт настроения без тегов"];
  const system = key==="poem" ? [...common, mood,
    ["Визуальная поэзия","Художественные приёмы и все миниатюры из инструкции"],
    ["Формат ответа","Рисунок текста, отступы и пустые строки сохраняются"]
  ] : [...common,
    options.speech && config.speech_enabled && ["Речевые привычки","Только заполненные поля"],
    config.prompts["apples/language.md"] && ["Язык и пунктуация","Общее правило для всех масок"],
    ["Формат ответа","Обычно одно предложение, иногда два, редко три"],
    mood, ["Задача",ui.data.steps[mode][0]],
    key==="reaction" && options.examples && config.examples.length>0 && ["Дополнительные примеры"],
    [ui.data.labels["apples/examples.txt"],"По абзацу на пример"],
    ["Избранные эталоны","Подборка для маски из текущей версии"]];
  const part = ["Часть суток в Саду","Утро, день, вечер или ночь. Без даты и часов."];
  const fields = {
    time:["Время в Венеции","Сезон, месяц, число, часы, минуты, часть суток и освещённость"],
    weather:["Погода","Условия, температура, как ощущается, осадки и ветер"],
    place:["Место","Венеция глазами Лизы · текст из редактора"]
  };
  const data = {reaction:[part,["Текущая запись","Только одно сообщение"]], poem:[part],
    liza:sources.length ? sources.map(source=>fields[source]) : [["Пустой объект {}","Нет сведений об окружении"]]};
  return {
    intro:"Лиза выбирает настроение для первой записи и по кнопке «Ещё вариант». Кнопка конкретной маски сразу запускает написание.",
    steps:[{name:"Выбор настроения",when:"Только при автовыборе",data:data[key],
      system:[["Промпт выбора"],["Режим"],["Доступные маски","Названия, подсказки и теги. «Ещё вариант» исключает предыдущую маску."]],
      result:"Идентификатор маски Лизы"},
      {name:ui.data.steps[mode][0],when:"При любом выборе",system,data:data[key],
      result:key==="poem" ? "Визуальная миниатюра и настроение Лизы к концу работы" :
        config.mood_set==="diary" ? "Настроение и текст одним абзацем" : "Запись одним абзацем и настроение Лизы к концу записи"}],
    foot:key==="reaction" ? "Даже на прямой вопрос Лиза откликается записью о себе без обращения к читателю." :
      key==="poem" ? "Тему Лиза выбирает сама. В Telegram доступна только кнопка «Ещё», в студии можно выбрать маску." :
      sources.includes("weather") ? "Если сводки нет, Лиза получает остальные данные и пишет свободную запись. Варианты сохраняют этот набор." :
      "Координаты в запрос не входят. Все варианты одной записи получают одинаковые данные."
  };
}

function action(label, cls, callback) {
  const button = el("button", cls, label);
  button.type = "button";
  button.onclick = callback;
  return button;
}

function column(heading, role, items) {
  const list = el("ol", "pm-parts");
  for (const [name, hint] of items.filter(Boolean)) {
    const item = el("li");
    item.append(el("span", "", name));
    if (hint) item.append(el("span", "pm-hint", hint));
    list.append(item);
  }
  return group("pm-column", group("pm-head", el("strong","",heading), el("code","",role)), list);
}

export function promptMap(config, changed, saveButton, info) {
  const root = group("prompt-map"), settings = group("pm-controls"), tabs = group("pm-tabs");
  const intro = el("p","pm-intro"), flow = group("pm-flow"), detail = group("pm-detail");
  const foot = el("p","pm-foot"), summary = el("span","pm-hint");
  const options = group("pm-options");
  let key = "reaction", selected;
  function toggle(label, description, field) {
    const control = el("input");
    control.type = "checkbox";
    control.setAttribute("role","switch");
    control.checked = config[field];
    control.onchange = () => {
      config[field] = control.checked;
      changed?.();
      draw();
    };
    const line = el("label", "pm-toggle");
    line.append(control, group("", el("strong","",label), el("span","pm-hint",description)));
    return info ? group("pm-switch",line,info(label,control)) : line;
  }
  settings.append(toggle("Речевые привычки","Для дневниковых записей Лизы", "speech_enabled"));
  if (saveButton) settings.append(saveButton);
  const parts = group("pm-groups"), switches = new Map();
  function changeOptions(values) {
    config.reaction_options = {...ui.data.reactionDefaults, ...config.reaction_options, ...values};
    changed?.();
    draw();
  }
  function preset(enabled) {
    changeOptions(Object.fromEntries([...switches.keys()].map(k=>[k,enabled])));
  }
  for (const [heading, fields] of groups) {
    const box = el("fieldset","pm-fields");
    box.append(el("legend","",heading));
    for (const [key,label,description] of fields) {
      const control=el("input");
      control.type="checkbox";
      control.setAttribute("role","switch");
      control.setAttribute("aria-label",label+" · реакция");
      control.onchange=()=>changeOptions({[key]:control.checked});
      const hint=el("span","pm-hint",description), line=el("label","pm-toggle");
      line.append(control,group("",el("strong","",label),hint));
      box.append(line);
      switches.set(key,{control,hint,description});
    }
    parts.append(box);
  }
  const mask = select(Object.fromEntries(Object.entries(ui.data.dispositions).map(([id,m])=>[id,m.name])), "plain");
  mask.setAttribute("aria-label","Маска для предпросмотра");
  const output=pre(""), preview=details("Системный промпт реакции",output);
  const builder=group("pm-builder",
    group("pm-caption",el("h2","","Состав реакции"),
      group("line",action("Без дополнений","button",()=>preset(false)),
        action("Включить всё","button",()=>preset(true)))),
    el("p","pm-hint","Личность, манера речи, эталонные реплики и формат ответа остаются всегда."),
    parts,group("pm-preview",mask,preview));
  let request=0;
  async function showPrompt() {
    const id=++request;
    try {
      const sections=await ui.api("sections","POST",{edition:config,task:"reaction",mask:"apples",disposition:mask.value});
      if (id===request) {
        output.textContent=Object.values(sections).join("\n\n");
        preview.querySelector("summary").textContent="Системный промпт · "+Object.keys(sections).join(" → ");
      }
    } catch (error) {
      if (id===request) output.textContent=error.message;
    }
  }
  mask.onchange=showPrompt;
  const choice = select(Object.fromEntries(Object.entries(ui.data.contexts).map(([id,[label]])=>[id,label])), "liza:none");
  choice.setAttribute("aria-label","Контекст записи Лизы");
  choice.onchange = draw;
  options.append(choice,summary);
  tabs.setAttribute("role","group");
  tabs.setAttribute("aria-label","Сценарий");
  for (const [id, label] of Object.entries(scenarios)) {
    const tab = action(label, "pm-tab", () => {
      key = id;
      selected = undefined;
      draw();
    });
    tab.dataset.scenario = id;
    tabs.append(tab);
  }
  const hint = el("p","pm-sub",saveButton
    ? "Схема меняется сразу. Сохрани версию для следующих запросов в студии."
    : "Переключатели меняют только эту схему. Сохранить настройки можно в студии в разделе «Состав запроса».");
  const retry = el("p","pm-foot","Ограничение в три предложения действует только для дневника. При ошибке JSON бот напоминает схему. На каждом шаге допускается один повтор. При повторе записи настроение сохраняется. Реплика не обрезается.");
  root.append(el("strong","","Общие настройки версии"),settings, hint, tabs, builder, intro, options, flow, detail, foot, retry);
  detail.setAttribute("aria-live","polite");
  function draw() {
    builder.hidden = key !== "reaction";
    if (!builder.hidden) {
      for (const [field,{control,hint,description}] of switches) {
        const locked = (field==="mood" && !config.mood_enabled) || (field==="speech" && !config.speech_enabled);
        control.disabled = locked;
        control.checked = !locked && (config.reaction_options?.[field] ?? true);
        hint.textContent=locked ? "Выключено в общих настройках версии" : description;
      }
      showPrompt();
    }
    choice.hidden = key !== "liza";
    const view = scenario(key, config, choice.value);
    for (const tab of tabs.children) tab.setAttribute("aria-pressed",String(tab.dataset.scenario === key));
    intro.textContent = view.intro;
    foot.textContent = view.foot;
    flow.replaceChildren();
    detail.replaceChildren();
    options.hidden = retry.hidden = Boolean(view.local);
    flow.classList.toggle("pm-local",Boolean(view.local));
    if (view.local) {
      for (const row of view.local) flow.append(group("pm-line", ...row.map(label=>el("span","",label))));
      return;
    }
    const steps = view.steps;
    if (selected == null || steps[selected].skip) selected = view.selected ?? steps.length-1;
    summary.textContent = "Вызовов без повторов · автовыбор 2 · вручную 1";
    const focus = () => {
      const step = steps[selected];
      Array.from(flow.children).forEach((node,i)=>node.setAttribute("aria-pressed",String(i===selected)));
      detail.replaceChildren(
        group("pm-caption",el("h2","",step.name),steps.length > 1 ? el("span","pm-hint","Выбери шаг выше, чтобы увидеть его запрос") : null),
        group("pm-pair",column("Инструкция","system",step.system),el("span","pm-plus","+"),
          column("Данные","user",step.data)),
        group("pm-output",el("strong","","→ Результат"),el("span","",step.result))
      );
    };
    steps.forEach((step,i) => {
      const node = action("", "pm-node", () => { selected = i; focus(); });
      node.disabled = !!step.skip;
      node.append(el("strong","",step.name),el("span","pm-hint",step.skip ? step.skippedLabel : step.when));
      flow.append(node);
    });
    focus();
  }
  draw();
  return root;
}
