import {details, el, group, manualMask, masks, pre, select, ui} from "./controls.js";

const groups = [
  ["Шаги обработки", [
    ["mood","Анализ настроения","Оценка текущего сообщения"],
    ["auto_mask","Автовыбор маски","Иначе маска закреплена за чатом"],
    ["process","Анализ личности","Новые наблюдения для профиля"]
  ]],
  ["Инструкция модели", [
    ["base","Общие правила","Обращение и работа с фактами"],
    ["task","Инструкция реакции","Дополнения из reaction.md"],
    ["traits","Шкалы характера","Теплота, прямота и возражения"],
    ["speech","Речевые привычки","Общие правила речи и настройки маски"],
    ["examples","Эталонные примеры","Образцы для этой маски"]
  ]],
  ["Данные разговора", [
    ["history","История разговора","Более ранние реплики"],
    ["previous","Предыдущая реплика Лизы","Последний вопрос или ответ"],
    ["profile","Накопленный профиль","Сохранённые наблюдения"],
    ["guidance","Предпочтения общения","Памятка о манере общения"],
    ["source","Тема и источник","Тема беседы и данные события"]
  ]]
];

// Схемы показывают правила сборки. Фактический запрос доступен только в инспекторе ответа.
const scenarios = {
  reaction:"Реакция", ask:"/ask", diary:"/dnevnik", tour:"Экскурсия", mirror:"/mirror", miniature:"/telo", week:"Воскресенье", service:"Без модели", telegram:"Telegram"
};
function scenario(key, config, manual) {
  if (key === "telegram") return {
    intro:"Сокращённый режим Telegram. История начинается с последней /cleancontext.",
    local:[
      ["Запись","Настроение и анализ хранятся отдельно. Выбор одного из семи голосов по тексту и истории."],
      ["Реакция","Личность Лизы, маска с чертами, история, предыдущая реплика и запись."],
      ["Смена маски","Тот же контекст с другим голосом. В беседе остаётся последний вариант."],
      ["/dnevnik","Новые ходы и до семи страниц этой главы. Без новых ходов только чтение."],
      ["/collection","Просмотр без модели. Экспонат приходит вместе с ответом Коллекционерши."]],
    foot:"В студии действует отдельная редакция. Личные страницы не влияют на публичные ответы."};
  if (key === "diary") return {
    intro:"Только по команде /dnevnik в чате с включённым дневником. Без новых реплик открывается тетрадь без вызова модели.",
    steps:[{name:"Дневник Лизы",when:"есть новые реплики",
      system:[["Личность Лизы"],["Инструкция дневника","выбранные черты и объём страницы"]],
      data:[["Новая переписка","до 24 000 знаков, с названиями масок"],["Предыдущие страницы","до "+config.lisa_diary.memory]],
      result:"Одна личная страница. Доступна сразу, в разговор не попадает."}],
    foot:"Профиль и анализ настроения сюда не передаются."};
  if (key === "tour") return {
    intro:"По кнопке в коллекции текущего чата. Самостоятельный просмотр не вызывает модель.",
    steps:[{name:"Экскурсия",when:"есть экспонаты",system:[["Личность Лизы"],["Инструкция экскурсии"]],
      data:[["Коллекция","только экспонаты этого чата"]],result:"Лиза рассказывает о выбранных предметах, максимум о семи."}],
    foot:"Экскурсия не входит в историю разговора."};
  const options = key === "reaction" && config.reaction_options;
  const on = field => !options || options[field];
  const mood = config.mood_enabled && on("mood"), speech = config.speech_enabled && on("speech");
  if (!on("auto_mask")) manual = true;
  const ask = key === "ask";
  const profile = ["Профиль", "если уже собран · до 3 500 знаков"];
  const memory = [on("profile") && profile, mood && !options && ["Оценка настроения", "если есть снимок · до 1 200 знаков"]];
  const history = on("history") && ["История сессии", options ? "до предыдущей реплики" : "если есть контекст"];
  const previous = on("previous") && ["Предыдущая реплика Лизы", "до 8 000 знаков или пометка о заметке"];
  const guidance = on("guidance") && ["Пожелания к общению", "из последней памятки · до 4 096 знаков"];
  const classify = {
    name:"Настроение", when:key === "mirror" ? "последняя запись" : "после сохранения", skip:!mood, skippedLabel:"выключено",
    system:[["Оценить состояние", "mood.md + список допустимых качеств"]],
    data:[history, options && previous, on("profile") && profile, [key === "mirror" ? "Последняя запись" : "Текущий текст", "слова владельца"]],
    result:"Оценка состояния или отметка, что данных мало. При нехватке данных новая оценка не сохраняется."
  };
  const preparation = [
    {name:"Памятка", when:"новые сообщения",
      system:[["Общие правила"], ["Личность Лизы"], ["Обновить пожелания", "communication.md"]],
      data:[["Прошлая памятка", "до 4 096 знаков"], ["Новые сообщения", "с контекстом · порции до 12 000 знаков"]],
      result:"Обновлённые пожелания для дальнейшего общения. В текст разбора памятка не передаётся."},
    {name:"События", when:"обновился дневник",
      system:[["Выделить факты", "diary-entry.md"]],
      data:[["Дата записи"], ["Собственный текст", "без блоков цитирования"]],
      result:"События одной записи. Готовые результаты для неизменившейся части дневника используются повторно."},
    {name:"Связи", when:"есть с чем сверить",
      system:[["Сопоставить события", "diary-links.md"]],
      data:[["Новые факты", "из текущей записи"], ["Прежние истории", "каталог по частям"]],
      result:"Связи с прошлыми событиями. Извлечение и поиск связей повторяются по мере обработки записей."}
  ];
  const miniature = {
    name:"Миниатюра", when:key === "week" ? "нет наблюдений" : "по команде или в срок",
    system:[["Задача и семь образцов", "miniature.md"], ["Как учесть погоду", "garden-weather.md · при успешном запросе"]],
    data:[["Предыдущие миниатюры", "до 7 реплик по 1 000 знаков"],
      ["Погода сада", "если доступна · местное время, день или ночь, погодные условия, температура, ощущаемая температура, осадки и ветер"]],
    result:"Одна миниатюра. Лиза может не упоминать погоду. Без доступа к Open-Meteo оба погодных блока исчезают."
  };
  if (key === "mirror") return {
    intro:"Разбор всего дневника. Если нет ни записей, ни профиля, бот отвечает готовой фразой.",
    steps:[...preparation, {...classify, result:"Обновляется отдельный снимок. Эта оценка не входит в запрос для разбора дневника."},
      {name:"Профиль", when:"есть наблюдения",
        system:[["Обновить профиль", "about.md"]],
        data:[["Прежний профиль", "до 24 000 знаков"], ["Новые наблюдения", "до 12 за вызов · вывод и цитата до 800 знаков каждый"]],
        result:"Обновлённый профиль. Если новых наблюдений нет, берётся предыдущий профиль."},
      {name:"Разбор", when:"есть материал",
        system:[["Собрать разбор", "diary-mirror.md"]],
        data:[["Число записей"], ["Профиль", "до 24 000 знаков"], ["Черновик", "со второй порции · до 16 000 знаков"],
          ["События", "часть индекса без поля с цитатой"]],
        result:"Каждый следующий вызов уточняет предыдущий черновик. Владелец получает последнюю версию разбора."}],
    foot:"Маски, речевые привычки и оценка настроения в итоговый запрос не входят. Личные данные разбора скрыты в инспекторе."
  };
  if (key === "week") return {
    intro:"В воскресенье с 10:00 по Москве бот ищет изменения за семь дней в историях, которые затрагивают минимум две даты.",
    steps:[...preparation, {name:"Неделя", when:"есть свежие события",
      system:[["Найти изменения", "diary-week.md"]],
      data:[["Границы недели"], ["История по частям", "плюс три последних свежих события без цитат"],
        ["Прежние наблюдения", "до пяти по этой истории"], ["Сколько ещё поместится", "общий предел — три"]],
      result:"Бот отправляет до трёх наблюдений. Повтор уже разобранной истории без развития пропускается."}, miniature],
    selected:3, foot:"Если наблюдений нет, вместо разбора приходит миниатюра. При ошибке разбора бот повторяет попытку позже."
  };
  if (key === "miniature") return {
    intro:"Одна схема для /telo, плановой миниатюры в 19:00 мск раз в 4–7 дней вне воскресенья и замены пустого недельного разбора.",
    steps:[miniature],
    foot:"Координаты в модель не попадают. В студии используется центр Петербурга. В Telegram владелец задаёт точку через /mylouvre. Профиль, переписка и настройки диалоговых масок сюда не входят."
  };
  if (key === "service") return {
    intro:"Здесь бот выполняет действие сам. Инструкция и данные для модели не собираются.",
    local:[
      ["/ask без текста","Меню тем","Выбор запускает /ask"],
      ["/start","Готовое приветствие","Фото с подписью"],
      ["/help","Список команд","Справка"],
      ["/mylouvre","Геолокация владельца","Сохранение точки"],
      ["/whereismylouvre","Точка сада","Карта в Telegram"],
      ["/pebble","Готовый ответ","«Больно.»"],
      ["/leta","Подтверждение","Очистка дневника"],
      ["Неизвестная команда","Подсказка","Ссылка на /help"]
    ], foot:"В студии обе команды сада показывают подсказку о настройке в Telegram."
  };
  const selector = {
    name:"Выбор маски", when:manual ? "вручную в студии" : "автоматически", skip:manual, skippedLabel:"вручную",
    system:[["Выбрать голос", "select-mask.md + доступные для автовыбора маски"]],
    data:[["Задача и текущая маска", ask ? "тема вопроса" : "режим реакции"],
      !ask && mood && ["Оценка этой записи", "если определена"], [ask ? "Затравка" : "Текущий текст"],
      on("history") && ["Недавний разговор", "до 8 000 последних знаков"], options && previous, guidance],
    result:"Модель предлагает маску. Голос сохраняется на три ответа. Сменить его раньше можно по явной просьбе или при переходе к Lunar в уязвимый момент. Резервный голос — Lunar."
  };
  const common = [history, ...memory, previous, ["Текст владельца"]];
  const source = on("source") && ["Тема и сведения об источнике", "без служебного решения о маске"];
  const currentMood = mood && ["Настроение сообщения", "если данных мало, передаётся null"];
  const process = {
    name:"Наблюдения", when:"каждая запись", skip:!on("process"), skippedLabel:"выключено",
    system:[["Выделить наблюдения о человеке", "process.md"]],
    data:[...common,currentMood,source], result:"Новые наблюдения для профиля с цитатами. Если оснований нет, список остаётся пустым."
  };
  const final = {
    name:ask ? "Вопрос" : "Реакция", when:"ответ Лизы",
    system:[on("base") && ["Общие правила", "base.md"], ["Личность Лизы", "lisa.md"],
      on("traits") && ["Характер", "для шкал со значением, отличным от 3"],
      ["Маска", ask ? "один голос с поддержкой вопросов" : "один голос · игровые маски вручную, с включёнными чертами и примерами"],
      !ask && ["Только у Коллекционерши","поля reaction и exhibit, экспонат или null в том же ответе"],
      speech && ["Речевые привычки", "если заданы · правило маски заменяет одноимённое общее"],
      on("examples") && ["Примеры", "для этой маски и задачи · до 5 000 знаков на ситуацию и на ответ"],
      on("task") ? ["Задача", ask ? "ask.md" : "reaction.md"] : ["Формат ответа","JSON с полем reaction"]],
    data:ask ? [["Режим и тема", "выбранная тема или любая"], ...memory, guidance, ["Затравка", "если добавлена после /ask"]]
      : [...common, !options && currentMood, source,
        on("process") ? ["Анализ этой записи", (mood ? "оценка и " : "") + "до шести новых наблюдений с цитатами"] : currentMood, guidance],
    result:ask ? "Один вопрос открывает новую сессию. Недавняя беседа помогает выбрать голос и не входит в финальный запрос."
      : "Лиза отвечает на запись без встречного вопроса." + (on("process") ? " Наблюдения сохраняются для последующего обновления профиля." : "")
  };
  return {
    intro:ask ? "Без текста /ask сначала открывает меню. После выбора темы или команды с затравкой бот готовит вопрос. Новая оценка настроения не запрашивается."
      : "Бот сначала сохраняет запись или ответ на вопрос. Затем каждый активный шаг отправляет модели отдельный запрос.",
    steps:ask ? [selector, final] : [classify, selector, process, final],
    foot:(ask ? "Ограничения длины маски с пометкой «Только для обычной реакции» пропускаются." :
      "При восстановлении бот использует уже сохранённое решение о маске. Повторно записывать сообщение не нужно.") +
      (on("task") ? " При настройке голоса в конец задачи добавляется напоминание о приоритете правил и формате реплики." : "")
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
  let key = "reaction", selected, manual = false;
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
  settings.append(toggle("Анализ настроения","Разрешить во всех сценариях, включая /mirror", "mood_enabled"),
    toggle("Речевые привычки","Разрешить для реакций и /ask", "speech_enabled"));
  if (saveButton) settings.append(saveButton);
  const parts = group("pm-groups"), switches = new Map();
  function changeOptions(values) {
    config.reaction_options = {...ui.data.reactionDefaults, ...config.reaction_options, ...values};
    manual = manualChoice.checked = false;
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
  const mask = select(masks(config),manualMask(config));
  mask.setAttribute("aria-label","Маска для предпросмотра");
  const output=pre(""), preview=details("Системный промпт реакции",output);
  const builder=group("pm-builder",
    group("pm-caption",el("h2","","Состав реакции"),
      group("line",action("Только Лиза и маска","button",()=>preset(false)),
        action("Включить всё","button",()=>preset(true)))),
    el("p","pm-hint","Только в студии · для всех масок. Личность Лизы, маска, текущее сообщение и формат JSON остаются всегда."),
    parts,group("pm-preview",mask,preview));
  let request=0;
  async function showPrompt() {
    const id=++request;
    try {
      const sections=await ui.api("sections","POST",{edition:config,task:"reaction",mask:mask.value});
      if (id===request) {
        output.textContent=Object.values(sections).join("\n\n");
        preview.querySelector("summary").textContent="Системный промпт · "+Object.keys(sections).join(" → ");
      }
    } catch (error) {
      if (id===request) output.textContent=error.message;
    }
  }
  mask.onchange=showPrompt;
  const manualChoice = el("input");
  manualChoice.type = "checkbox";
  manualChoice.onchange = () => { manual = manualChoice.checked; draw(); };
  const manualLabel = el("label","pm-manual");
  manualLabel.append(manualChoice,document.createTextNode("Показать ручной выбор маски"));
  options.append(summary, manualLabel);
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
    ? "Схема меняется сразу. Сохрани версию для следующих запросов в студии. У сокращённого режима Telegram своя редакция."
    : "Переключатели меняют только эту схему. Сохранить настройки можно в студии в разделе «Состав запроса».");
  const retry = el("p","pm-foot","Если ответ не соответствует схеме JSON, бот дописывает схему к инструкции и повторяет один раз только этот шаг с теми же данными.");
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
    const view = scenario(key, config, manual);
    for (const tab of tabs.children) tab.setAttribute("aria-pressed",String(tab.dataset.scenario === key));
    intro.textContent = view.intro;
    foot.textContent = view.foot;
    flow.replaceChildren();
    detail.replaceChildren();
    manualLabel.hidden = key === "reaction" ? config.reaction_options?.auto_mask===false : key !== "ask";
    options.hidden = retry.hidden = Boolean(view.local);
    flow.classList.toggle("pm-local",Boolean(view.local));
    if (view.local) {
      for (const row of view.local) flow.append(group("pm-line", ...row.map(label=>el("span","",label))));
      return;
    }
    const steps = view.steps;
    if (selected == null || steps[selected].skip) selected = view.selected ?? steps.length-1;
    const fixed = ["reaction","ask","miniature","diary","tour"].includes(key);
    summary.textContent = fixed ? "Вызовов модели без повторов · " + steps.filter(s=>!s.skip).length
      : "Число вызовов зависит от объёма дневника";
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
