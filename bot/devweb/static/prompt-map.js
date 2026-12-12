import {el, group} from "./controls.js";

// Схемы показывают правила сборки. Фактический запрос доступен только в инспекторе ответа.
const scenarios = {
  reaction:"Реакция", ask:"/ask", mirror:"/mirror", miniature:"/telo", week:"Воскресенье", service:"Без модели"
};
function scenario(key, config, manual) {
  const mood = config.mood_enabled, speech = config.speech_enabled;
  const ask = key === "ask";
  const profile = ["Профиль", "если уже собран · до 3 500 знаков"];
  const memory = [profile, mood && ["Оценка настроения", "если есть снимок · до 1 200 знаков"]];
  const history = ["История сессии", "если есть контекст"];
  const guidance = ["Пожелания к общению", "из последней памятки · до 4 096 знаков"];
  const classify = {
    name:"Настроение", when:key === "mirror" ? "последняя запись" : "после сохранения", skip:!mood, skippedLabel:"выключено",
    system:[["Оценить состояние", "mood.md + список допустимых качеств"]],
    data:[history, profile, [key === "mirror" ? "Последняя запись" : "Текущий текст", "слова владельца"]],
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
      ["Недавний разговор", "до 8 000 последних знаков"], guidance],
    result:"Модель предлагает маску. Голос сохраняется на три ответа. Сменить его раньше можно по явной просьбе или при переходе к Lunar в уязвимый момент. Резервный голос — Lunar."
  };
  const common = [history, ...memory, ["Последний вопрос", "до 8 000 знаков или пометка о заметке"], ["Текст владельца"],
    mood && ["Настроение сообщения", "если данных мало, передаётся null"],
    ["Тема и сведения об источнике", "без служебного решения о маске"]];
  const process = {
    name:"Наблюдения", when:"каждая запись",
    system:[["Выделить наблюдения о человеке", "process.md"]],
    data:common, result:"Новые наблюдения для профиля с цитатами. Если оснований нет, список остаётся пустым."
  };
  const final = {
    name:ask ? "Вопрос" : "Реакция", when:"ответ Лизы",
    system:[["Общие правила", "base.md"], ["Личность Лизы", "lisa.md"],
      ["Характер", "для шкал со значением, отличным от 3"], ["Маска", "текст одного выбранного голоса"],
      speech && ["Речевые привычки", "если заданы · правило маски заменяет одноимённое общее"],
      ["Примеры", "для этой маски и задачи · до 5 000 знаков на ситуацию и на ответ"], ["Задача", ask ? "ask.md" : "reaction.md"]],
    data:ask ? [["Режим и тема", "выбранная тема или любая"], ...memory, guidance, ["Затравка", "если добавлена после /ask"]]
      : [...common, ["Анализ этой записи", (mood ? "оценка и " : "") + "до шести новых наблюдений с цитатами"], guidance],
    result:ask ? "Один вопрос открывает новую сессию. Недавняя беседа помогает выбрать голос и не входит в финальный запрос."
      : "Лиза отвечает на запись без встречного вопроса. Наблюдения сохраняются для последующего обновления профиля."
  };
  return {
    intro:ask ? "Без текста /ask сначала открывает меню. После выбора темы или команды с затравкой бот готовит вопрос. Новая оценка настроения не запрашивается."
      : "Бот сначала сохраняет запись или ответ на вопрос. Затем каждый активный шаг отправляет модели отдельный запрос.",
    steps:ask ? [selector, final] : [classify, selector, process, final],
    foot:(ask ? "Ограничения длины маски с пометкой «Только для обычной реакции» пропускаются." :
      "При восстановлении бот использует уже сохранённое решение о маске. Повторно записывать сообщение не нужно.") +
      " При настройке голоса в конец задачи добавляется напоминание о приоритете правил и формате реплики."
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
  settings.append(toggle("Анализ настроения","Оценивать записи и учитывать прошлую оценку", "mood_enabled"),
    toggle("Речевые привычки","Добавлять правила речи для всех масок и каждой в отдельности", "speech_enabled"));
  if (saveButton) settings.append(saveButton);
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
    ? "Схема меняется сразу. Сохрани версию для следующих запросов в студии. Для Telegram нужны публикация и деплой."
    : "Переключатели меняют только эту схему. Сохранить настройки можно в студии в разделе «Состав запроса».");
  const retry = el("p","pm-foot","Если ответ не соответствует схеме JSON, бот дописывает схему к инструкции и повторяет один раз только этот шаг с теми же данными.");
  root.append(settings, hint, tabs, intro, options, flow, detail, foot, retry);
  detail.setAttribute("aria-live","polite");
  function draw() {
    const view = scenario(key, config, manual);
    for (const tab of tabs.children) tab.setAttribute("aria-pressed",String(tab.dataset.scenario === key));
    intro.textContent = view.intro;
    foot.textContent = view.foot;
    flow.replaceChildren();
    detail.replaceChildren();
    manualLabel.hidden = key !== "reaction" && key !== "ask";
    options.hidden = retry.hidden = Boolean(view.local);
    flow.classList.toggle("pm-local",Boolean(view.local));
    if (view.local) {
      for (const row of view.local) flow.append(group("pm-line", ...row.map(label=>el("span","",label))));
      return;
    }
    const steps = view.steps;
    if (selected == null || steps[selected].skip) selected = view.selected ?? steps.length-1;
    const fixed = key === "reaction" || key === "ask" || key === "miniature";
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
