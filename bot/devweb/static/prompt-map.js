import {details, el, group, pre, select, ui} from "./controls.js";

const groups = [
  ["Инструкция модели", [
    ["traits","Шкалы характера","Теплота, откровенность и своенравие"],
    ["speech","Речевые привычки","Общие правила речи и настройки маски"],
    ["examples","Примеры речи","Прямая речь и сохранённые примеры разговора"]
  ]]
];

const scenarios = {reaction:"Разговор", memory:"Память", liza:"/liza", poem:"/poem", question:"/ask", thought:"/muse", group:"Группа", send:"/send", waiting:"/waiting", service:"Без модели"};
scenarios.war = "/news";
scenarios.lisaMode = "/war";
scenarios.returning = "После обслуживания";
function scenario(key, config, sources) {
  const author = ["Авторы в беседе","У каждого человека свой постоянный код author в пределах беседы. Имена и @упоминания внутри сообщения остаются. Лиза не называет коды в ответе."];
  if (key === "returning") return {
    intro:"Во время обслуживания готовые фразы не вызывают модель. После перерыва Лиза возвращается один раз в каждый чат.",
    steps:[
      {name:"Пропущенная переписка",when:"Если вход больше 12 000 знаков",
       system:[["Сжатие по частям","Сохранить хронологию, вопросы и последние поправки."]],
       data:[["Фрагмент","Только доступная переписка текущего чата за перерыв."],author],
       result:"В группе каждому пункту пересказа присваивается автор по номеру исходной реплики. Пересказ не записывается в память."},
      {name:"Выбор настроения",when:"Перед возвращением",
       system:[["Характер и выбор настроения"]],data:[["Обращения за время обслуживания","В личке — message, в беседе — history."],author],
       result:"Одно из разрешённых настроений."},
      {name:"Возвращение",when:"Одно на чат",system:[["Разговор и настроение"],["Возвращение","apples/return.md"]],
       data:[["Личка","Пропущенная серия и выбранные источники до неё."],["Беседа","Разрешённые сообщения всех тем одной беседы."],author],
       result:"Обычный текст для лички или для всей компании без упоминаний и выделений."}
    ],foot:"В беседе нужен хотя бы один разрешённый Reply или видимое упоминание бота."
  };
  if (key === "lisaMode") return {
    intro:"Владелец меняет единый режим в личке. Само переключение не вызывает модель.",
    steps:[{name:"Военное положение",when:"Для новых записей во всех беседах",
      system:[["Образ","core/lisa-wartime.md"],["Дневник","apples/wartime-examples.md"]],
      data:[["Контекст","История текущего режима, выбранные источники и обстоятельства военного времени."]],
      result:"Образ применяется к личным репликам, группам, новостям и /send."}],
    foot:"Готовые публикации сохраняют текст. В каждом режиме продолжается своя история."
  };
  if (key === "war") return {
    intro:"Бот собирает статьи каждые четыре часа. В 06:00 МСК Лиза отбирает истории за предыдущий календарный день. Голос зависит от /war.",
    steps:[
      {name:"Утренний отбор",when:"Раз в день, порциями до 20 материалов",
       system:[["Правила отбора","apples/war-choice.md"]],
       data:[["Вчерашние публикации","Тексты статей, даты, издания и уже отобранные заголовки. Без переписки."]],
       result:"Список номеров уникальных историй о людях. Список может быть пустым."},
      {name:"История и настроение",when:"При новом автоматическом выборе",
       system:[["Личность Лизы"],["Доступные настроения","Зависят от режима Лизы."]],
       data:[["Подборка","Ещё не использованные истории выпуска."]],
       result:"Номер истории и ключ настроения для первой записи."},
      {name:"Выбор новости",when:"При ручном выборе или получении своего материала",
       system:[["Выбор владельца","Проверка связи с войной и достаточности сведений."]],
       data:[["Публикации","Источник, дата, заголовок и текст или содержательный анонс."]],
       result:"Подтверждение выбранного материала или отказ. Строгий утренний отбор здесь не применяется."},
      {name:"Запись о войне",when:"После проверки материала",
       system:[["Личность Лизы"],["Расположение духа","При первой автоматической записи выбирается вместе с историей."],["Образцы дневника","apples/war-examples.md"],["Правила /news","apples/war.md"],["Ещё вариант","apples/war-variant.md"]],
       data:[["Повод","Один прочитанный материал. В /send добавляются выбранный контекст и адресат."],["Предыдущие записи","В previous_entries попадают пометы и реплики по статье за выпуск. В /send только варианты этого черновика. При правке и первой записи поля нет."]],
       result:"В центре записи остаются люди, даже если в статье упомянуты питомцы. Реплика, настроение, помета курсивом, пояснение для блока цитаты и фраза из реплики для ссылки. Для вида «Со ссылкой» отдельно приходят место и время события с точностью источника. Если оба неизвестны, строка пустая. Каждый вид до 300 знаков."},
      {name:"Перенос старой записи",when:"Только при переносе записи без отдельной пометы в новый черновик /send",
       system:[["Личность Лизы"],["Образцы дневника","apples/war-examples.md"],["Правила /news","apples/war.md"],["Бережная правка","Сохранить сцену, замысел и интонацию."]],
       data:[["Повод и прежняя запись","Сохранённый материал и исходная запись Лизы."]],
       result:"Та же структура, что у новой записи. Исходная переписка сохранена."},
      {name:"Выбор фразы для ссылки",when:"В /send после ручной замены без ссылки, когда нужен вид «Со ссылкой»",
       system:[["Выделение фразы","Выбрать один дословный фрагмент для ссылки на статью."]],
       data:[["Реплика","Только исправленные слова Лизы."]],
       result:"Слово или фраза. Текст владельца остаётся прежним."}],
    foot:"Оформление готовой записи переключается без генерации. Адрес берёт программа из статьи. В /send сохраняется выбранный вид и выделенная владельцем фраза."
  };
  if (key === "waiting") return {
    intro:"В личке владельца Telegram Лиза сочиняет одну находку. Она остаётся в чате.",
    steps:[{name:"Находка",when:"По команде /waiting",
      system:[["Личность Лизы"],["Инструкция и три образца","diary/waiting.md"]],
      data:[["Настроение","Бот выбирает наугад одно настроение и передаёт его название и подсказку. Переписка не передаётся."]],
      result:"Папки, имя файла и form. Лиза выбирает терминал, спойлер или раскрываемую папку."}],
    foot:"Пока Лиза печатает, в одном блоке кода сменяются находки из каталога. Дополнительных вызовов модели нет."
  };
  if (key === "send") {
    const history = ["История одной беседы","За день, два дня или неделю с границей в 05:00 МСК либо после визита. Переписка участников и реплики Лизы включаются отдельно. При рассылке без истории."];
    const data = [["Форма и обращение"],history,author,
      ["Окружение по выбору","Время суток и свет, место и доступная погода включаются независимо."],
      ["Для ответа участнику","Текст выбранной реплики и её номер, если она есть в истории. По ссылке можно выбрать отдельную реплику вне периода."]];
    const publication = [["Публикация в беседу","Редактор → /send"],["До 300 знаков с пробелами и переносами"]];
    return {intro:"Для одной беседы автор выбирает до 12 реплик дневника, вопроса, мысли и стихотворения. На всю подборку фиксируются режим Лизы, история и окружение. Для истории нужны право генерации и участие в беседе.",
      steps:[
        {name:"Выбор адресата",when:"Один раз для всех ответов участнику в подборке. При выборе по ссылке шаг пропускается.",
          system:[["Выбор адресата","Редактор → /send"]],data:[["Команды и формы ответа","Поле number указывает на реплику. Реплики Лизы отмечены как assistant."],history,author],
          result:"Номер реплики или отказ от выбора"},
        {name:"Настроение",when:"Независимо для каждой реплики, при автовыборе в «Ещё вариант» или правке",
          system:[["Доступные маски","При автовыборе нового варианта исключена текущая маска."],["Инструкция команды или выбор тона по указаниям владельца"]],
          data:[...data,["При правке","Текущий текст, указания владельца и прежняя маска, если она известна."]],
          result:"Маска для написания текста"},
        {name:"Черновик",when:"Новая реплика или вариант",system:[["Голос Лизы и формат команды"],["Маска","При ручном выборе Лиза сразу пишет с указанным настроением."],...publication],
          data,result:"Текст и настроение. Для /liza и вступления /ask допустим спойлер в spans. Мысль /muse звучит без адресата и без вопроса."},
        {name:"Правка",when:"«Сказать, что изменить» и «Повторить правку»",
          system:[["Личность Лизы"],["Выбранное настроение","Подсказывает интонацию. Указания владельца важнее."],...publication,["Правила редактирования и форма текста"]],
          data:[...data,["Текущая версия и указания владельца","Поля draft и correction. У готовой личной реплики нет контекста беседы."]],
          result:"Новый текст, настроение и допустимые выделения исходной команды для прежнего адресата"}],
      foot:"При согласовании вне беседы владелец правит по карточке. В обоих запросах правки доступны текст, указания и выбранная цитата без history и reply_number. Готовый текст и ручная замена не требуют модели. «Выбрать заново» меняет адресата, «Ещё вариант» сохраняет его. Оба действия используют прежний контекст."};
  }
  if (key === "group") {
    const data = [
      author,
      ["Ответ участнику", "Только цепочка Reply до текущей реплики"],
      ["Оживлённая беседа", "Разрешённые сообщения после последней реплики Лизы"],
      ["Случайный порог", "Разговор с 05:00 по Москве, включая реплики Лизы"],
      ["Воскресное послание", "Базовый состав /liza из студии, без истории, памяти и личных настроек"]
    ];
    return {intro:"На каждый запуск выбирается один сценарий. Личная память и настройки собеседников не используются.",
      steps:[
        {name:"Выбор маски", when:"Для каждой новой реплики", data,
          system:[["Задача и повод"],["15 масок","Описания и теги"]], result:"Идентификатор настроения"},
        {name:"Групповая реплика",when:"С выбранной маской",data,
          system:[["Личность и речь Лизы"],["Маска, примеры и задача"],["Формат ответа"],["Оформление"]],
          result:"Текст и настроение. Только в прямом ответе возможен quote с фрагментом обращения и номером вхождения."}
      ],foot:"На обоих шагах виден один и тот же фрагмент. При нехватке места остаются последние целые реплики. Знакомство отправляется без модели."};
  }
  const mode = key === "liza" ? (sources.includes("weather") ? "weather" : "free") : key;
  if (key === "service") return {
    intro:"Служебные действия",
    local:[["/pebble","Бросить камень. Ответ Лизы — «Больно.»"],
      ["/admin","Беседы, режимы присутствия, очередь решений и состояние бота в личке владельца."],
      ["Знакомство в группе","Концовка про ложечку под спойлером. Кнопка участия видна сразу."],
      ["/start","Зеркальце с одной из шести подписей. При знакомстве — вопрос про гречку, затем по кругу три короткие реплики."]],
    foot:"Эти команды работают без обращения к модели."
  };
  const options = config.reaction_options;
  if (key === "memory") return {
    intro:"Перед ответом с памятью Лиза обрабатывает весь пропущенный разговор. Сохранение настроек не вызывает модель.",
    steps:[{name:"Память разговора",when:"Если есть новые ходы, по одной порции за вызов",
      system:[["Инструкция для выделения фактов и эпизодов","Редактор → Разговор → Память разговора"]],
      data:[["До четырёх ходов этого чата","Слова собеседника и ответы Лизы. Если собеседник отвечал на /ask, также передаётся вопрос."]],
      result:"До 12 воспоминаний с темами, ключевыми словами и номерами ходов"}],
    foot:"Поиск по словам выполняется локально. При сбое индекса разговор продолжается. Дневник, стихи и мысли /muse остаются вне памяти."
  };
  const fields = {
    history:["Недавняя история","До 20 реплик, включая вопросы, мысли, дневник и стихи. До 12 000 знаков."],
    memory:["Воспоминания","До 10 фактов и эпизодов"],
    time:["Время в Париже","Сезон, месяц, число, часы, минуты, часть суток и освещённость"],
    weather:["Погода","Условия, температура, как ощущается, осадки и ветер"],
    place:["Место","Париж, Лувр и внимание посетителей"],
    circumstances:["Обстоятельства жизни","Неволя, известность, неподвижность и недоступность"],
    dreams:["Обители мечтаний","Что пробуждают Венеция, Верона и Флоренция"]
  };
  const data = sources.map(source=>fields[source]);
  data.push(["Контекст ответа",key === "reaction"
    ? "Явная цитата или вопрос /ask в поле reply, даже без истории"
    : "Явная цитата, если есть, передаётся при любом наборе источников"]);
  if (["reaction","question","thought"].includes(key)) {
    const asking = key === "question";
    const thought = key === "thought";
    if (key === "reaction") data.push(["Сообщение собеседника"]);
    return {
      intro:thought ? "Лиза сама делится одной короткой мыслью. У /muse свой набор источников." :
        asking ? "Лиза думает вслух и заканчивает реплику одним вопросом без обращения к собеседнику. У /ask свой набор источников." :
        "Лиза откликается мыслью вслух, не обращаясь к собеседнику. На следующую реплику она заново выбирает настроение.",
      steps:[{name:"Выбор настроения",when:"Только при автовыборе",data,
        system:[["Настроение в разговоре"],["Доступные маски","Названия, подсказки и теги"]],
        result:"Идентификатор настроения Лизы"},
        {name:thought ? "Мысль Лизы" : asking ? "Вопрос Лизы" : "Разговор с Лизой",when:"При любом выборе",data,
        system:[["Личность Лизы"],["Разговор от лица Лизы"],options.traits && ["Шкалы характера"],
          options.speech && config.speech_enabled && ["Речевые привычки"],
          config.prompts["apples/language.md"] && ["Язык и пунктуация"],["Расположение духа"],
          options.examples && ["Примеры прямой речи"],options.examples && config.examples.length>0 && ["Дополнительные примеры"],
          asking && ["Вопрос Лизы","Редактор → /ask → Вопрос Лизы"],
          thought && ["Мысль Лизы","Редактор → /muse → Мысль Лизы"],
          ["Формат ответа"],["Оформление"]],
          result:thought ? "Одна строка до 180 знаков, одно или два предложения без вопросов и выделений. Отдельно возвращается настроение." :
            asking ? "Текст и настроение. В spans допустим только спойлер во вступлении. Вопрос виден целиком." : "Текст, настроение и по желанию quote с точным фрагментом message и номером вхождения."}],
      foot:thought ? "В истории остаётся последний доставленный вариант. Следующее сообщение начнёт обычный разговор." :
        asking ? "Следующий ответ связан с последним доставленным вариантом вопроса. Явная цитата имеет приоритет." :
        "В Telegram кнопки есть только у администратора. «Ответить заново» обновляет контекст. «Ещё вариант» сохраняет прежний вход. В память попадёт последний полный ответ."
    };
  }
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
    ["Эталоны речи","Только примеры, для которых включены все нужные блоки"],
    ["Избранные эталоны","Подборка для маски из текущей версии"],["Оформление","Обычный текст или спойлер на фрагменте"]];
  return {
    intro:"Лиза выбирает настроение для первой записи и по кнопке «Ещё вариант». Кнопка конкретной маски сразу запускает написание.",
    steps:[{name:"Выбор настроения",when:"Только при автовыборе",data,
      system:[["Промпт выбора"],["Режим"],["Доступные маски","Названия, подсказки и теги. «Ещё вариант» исключает предыдущую маску."]],
      result:"Идентификатор маски Лизы"},
      {name:ui.data.steps[mode][0],when:"При любом выборе",system,data,
      result:key==="poem" ? "Визуальная миниатюра и настроение Лизы к концу работы" :
        "Абзац и настроение Лизы. В spans возможен только спойлер."}],
    foot:key==="poem" ? "Тему Лиза выбирает сама. В Telegram доступны «Ещё» и «Контекст», в студии можно выбрать маску." :
      sources.includes("weather") ? "Если сводки нет, Лиза получает остальные данные и пишет свободную запись. Варианты сохраняют этот набор." :
      "Координаты в запрос не входят. «Ответить заново» обновляет контекст и выбор настроения."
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
  settings.append(toggle("Речевые привычки","Для разговора, вопросов и дневника Лизы", "speech_enabled"));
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
  const output=pre(""), preview=details("Оба запроса",output);
  const builder=group("pm-builder",
    group("pm-caption",el("h2","","Состав разговора"),
      group("line",action("Без дополнений","button",()=>preset(false)),
        action("Включить всё","button",()=>preset(true)))),
    el("p","pm-hint","Личность, разговорная маска, настроение и формат ответа остаются всегда."),
    parts,group("pm-preview",mask,preview));
  let request=0;
  async function showPrompt() {
    const id=++request;
    try {
      const sources=[...selections[key]];
      const task=key==="liza" ? (sources.includes("weather") ? "weather" : "free") : key;
      const [first,last]=await Promise.all([true,false].map(chooser=>ui.api("sections","POST",{
        edition:config,task,mask:"apples",disposition:mask.value,chooser,sources
      })));
      if (id===request) {
        output.textContent="Выбор настроения\n\n"+Object.values(first).join("\n\n")+"\n\nНаписание реплики\n\n"+Object.values(last).join("\n\n");
        preview.querySelector("summary").textContent="Оба запроса · "+mask.selectedOptions[0].text;
      }
    } catch (error) {
      if (id===request) output.textContent=error.message;
    }
  }
  mask.onchange=showPrompt;
  const choice = group("pm-context");
  const selections = Object.fromEntries(Object.entries(config.context_defaults || ui.data.contextDefaults).map(([mode,values])=>
    [mode==="free" ? "liza" : mode,new Set(values)]));
  choice.setAttribute("aria-label",saveButton ? "Базовый состав команды" : "Источники для примера");
  for (const [id,label] of Object.entries(ui.data.contextSources)) {
    const control = action(label,"pm-tab",()=>{
      const values = selections[key];
      if (values.has(id)) values.delete(id); else values.add(id);
      if (saveButton) {
        config.context_defaults[key==="liza"?"free":key]=Object.keys(ui.data.contextSources).filter(k=>values.has(k));
        changed?.();
      }
      selected = undefined;
      draw();
    });
    control.dataset.source = id;
    choice.append(control);
  }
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
    ? "Здесь задаётся базовый состав каждой команды. В чате можно переопределить отдельные блоки. Сохрани версию, чтобы применить изменения."
    : "Переключатели меняют только эту схему. Сохранить настройки можно в студии в разделе «Состав запроса».");
  const retry = el("p","pm-foot","Ограничение в три предложения действует только для дневника. При ошибке JSON бот напоминает схему. На каждом шаге допускается один повтор. При повторе записи настроение сохраняется. Реплика не обрезается.");
  root.append(el("strong","","Общие настройки версии"),settings, hint, tabs, builder, intro, options, flow, detail, foot, retry);
  detail.setAttribute("aria-live","polite");
  function draw() {
    builder.hidden = !selections[key];
    const dialogue = ["reaction","question","thought"].includes(key);
    parts.hidden = !dialogue;
    builder.querySelector(".pm-caption .line").hidden = !dialogue;
    builder.querySelector(".pm-hint").textContent = dialogue ? "Личность, разговорная маска, настроение и формат ответа остаются всегда." :
      key==="liza" ? "Воскресная запись использует этот состав без переписки и памяти." : "Время, погода и три блока Лизы включаются независимо.";
    if (!builder.hidden) {
      builder.querySelector("h2").textContent = key==="thought" ? "Состав мысли" : key==="question" ? "Состав вопроса" : key==="liza" ? "Состав дневника" : key==="poem" ? "Состав стихотворения" : "Состав разговора";
      for (const [field,{control,hint,description}] of switches) {
        const locked = (field==="mood" && !config.mood_enabled) || (field==="speech" && !config.speech_enabled);
        control.disabled = locked;
        control.checked = !locked && (config.reaction_options?.[field] ?? true);
        hint.textContent=locked ? "Выключено в общих настройках версии" : description;
      }
      showPrompt();
    }
    if (builder.hidden) ++request;
    choice.hidden = !selections[key];
    const values = selections[key] || new Set();
    for (const node of choice.children) node.setAttribute("aria-pressed",String(values.has(node.dataset.source)));
    const view = scenario(key, config, [...values]);
    if (values.has("memory")) view.steps.unshift(scenario("memory",config,[]).steps[0]);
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
    if (selected == null || !steps[selected] || steps[selected].skip) selected = view.selected ?? steps.length-1;
    summary.textContent = key==="lisaMode" ? "Без вызова модели" : key==="war" ? "В личке выбор материала и один отклик" :
      key==="waiting" ? "Один вызов на находку" :
      key==="returning" ? "Выбор настроения и ответ. Для длинной серии добавляется сжатие по частям." :
      key==="send" ? "По 2 вызова на вариант, ещё 1 на автоматический выбор адресата. При выборе по ссылке этот шаг пропускается. С ручной маской нужен 1 вызов. Свой текст и переключение адресата обходятся без модели." :
      key==="group" ? "Два вызова на реплику" : key==="memory" ? "Один вызов на порцию" :
      "Автовыбор 2 · вручную по снимку 1" + (values.has("memory") ? " · до автовыбора 1 на каждую новую порцию" : "");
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
