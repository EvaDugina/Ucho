import {api, notice} from "./app.js";

import {ui, edition, update, button, maskText, note, versionDiff, modal, close as dismiss, pre, details} from "./controls.js";
import {preview} from "./studio.js";

const $ = id => document.getElementById(id);

export function setupEditor(close) {
  let catalog, group, path, step;
  let dirty = false, compareButton;
  const promptText = $("prompt-text");
  const autoSize = CSS.supports("field-sizing", "content");
  function fitPrompt() {
    if (autoSize || !promptText.clientWidth) return;
    // При замере длинного текста сохраняем положение внешней прокрутки.
    const editor = $("editor"), top = editor.scrollTop;
    const borders = promptText.offsetHeight - promptText.clientHeight;
    promptText.style.height = "0px";
    promptText.style.height = (promptText.scrollHeight + borders) + "px";
    editor.scrollTop = top;
  }
  function setPrompt(text) {
    promptText.value = text;
    fitPrompt();
  }
  if (!autoSize) {
    promptText.addEventListener("input", fitPrompt);
    let width;
    new ResizeObserver(([entry]) => {
      if (width === entry.contentRect.width) return;
      width = entry.contentRect.width;
      fitPrompt();
    }).observe($("edit-fields"));
  }
  const canLeave = () => !dirty || window.confirm("Оставить несохранённые изменения?");
  function showFile() {
    $("editor-extra").open=false;
    $("diff-panel").open=false;
    path = $("file").value;
    const hasFile = Boolean(path);
    $("file-field").hidden = $("edit-fields").hidden = !hasFile;
    $("fixed").hidden = hasFile;
    $("save-status").textContent = "";
    dirty = false;
    if (!hasFile) return;
    step = Object.keys(catalog.steps).find(key => catalog.steps[key][1] === path);
    // Температура относится к команде, даже при просмотре общей маски разговора.
    if (catalog.dispositions && step === "reaction" && !catalog.groups[group].includes(step)) step = undefined;
    $("file-name").textContent = path;
    compareButton.hidden = (catalog.dispositions && group === "/ask")
      || !["Разговор","Запись","/ask"].includes(group) || (step && !["reaction","ask"].includes(step))
      || ["apples/greeting.md","apples/dialogue-memory.md"].includes(path);
    $("placeholder-hint").hidden = path !== "analysis/mood.md";
    $("published-diff").replaceChildren();
    const old = catalog.published.prompts[path];
    if (old !== catalog.prompts[path]) $("published-diff").append(versionDiff("- " + old + "\n+ " + catalog.prompts[path]));
    const related = Object.keys(catalog.groups).filter(name => catalog.shared[name]?.includes(path) || catalog.groups[name].includes(step));
    $("affected").textContent = related.join(" · ");
    setPrompt(catalog.prompts[path] ?? catalog.base[path]);
    $("temp-field").hidden = !step;
    if (step) {
      $("temperature").value = catalog.temperatures[step] ?? catalog.steps[step][2];
      $("temperature").dataset.origin = Object.hasOwn(catalog.temperatures,step) ? "Изменено вручную" : "Из промпта · настройки шага";
    }
  }
  function showGroup() {
    group = $("group").value;
    const files = [...catalog.groups[group].map(key => catalog.steps[key][1]), ...(catalog.shared[group] || [])];
    const separate = ["apples/examples.txt","apples/dialogue-examples.md"];
    const shown = files.filter(path => !catalog.library || !separate.includes(path));
    $("file").replaceChildren(...shown.map(name => new Option(catalog.labels[name], name)));
    showFile();
  }
  function showDiff() {
    $("diff").textContent = catalog.diff || "Тексты совпадают с версией проекта.";
    $("diff-panel").querySelector("a").hidden = !catalog.diff;
  }
  async function open(target) {
    catalog = await api("settings");
    update(catalog);
    $("group").replaceChildren(...Object.keys(catalog.groups).map(name => new Option(name, name)));
    if (target) {
      const name = Object.keys(catalog.groups).find(k => catalog.shared[k]?.includes(target)
        || catalog.groups[k].some(step => catalog.steps[step][1] === target));
      if (name) $("group").value = name;
    }
    showGroup();
    if (target && [...$("file").options].some(n => n.value === target)) {
      $("file").value = target;
      showFile();
    }
    showDiff();
    $("editor").scrollTop = 0;
  }
  const hint = note("Обязательная подстановка  {qualities}");
  hint.id = "placeholder-hint";
  const diff = document.createElement("div");
  diff.id = "published-diff";
  promptText.after(hint);
  $("editor-extra").append(diff,$("diff-panel"));
  $("save").after(button("Предпросмотр", async () => {
    const data = edition(catalog);
    data.prompts[path] = promptText.value;
    if (group === "/send") {
      const usage = path === "apples/group-choice.md"
        ? "Для пробы сохрани версию и в виртуальной группе выбери «Вопрос» или «Стихи». Проверь номер реплики или отказ в инспекторе."
        : "Лиза получает эту инструкцию вместе с голосом, настроением и форматом команды перед подготовкой текста для беседы.";
      modal(catalog.labels[path], note(usage), pre(promptText.value));
      return;
    }
    if (path === "apples/greeting.md" || path === "apples/dialogue-memory.md") {
      const hint = path === "apples/greeting.md"
        ? "Одна реплика на строку. Первая — вопрос при знакомстве. Остальные идут по кругу при возвращении и могут быть без вопроса."
        : "Перед следующим ответом с памятью Лиза разбирает пропущенные ходы порциями до четырёх.";
      modal(catalog.labels[path], note(hint), pre(promptText.value));
      return;
    }
    const block = Object.keys(catalog.blockLabels || {}).find(key=>path==="apples/"+key+".md");
    if (block) {
      const hint = block==="dreams" ? "По порядку — Венеция, Верона, Флоренция. " :
        block==="place" ? "Париж, Лувр. " : "";
      modal(catalog.labels[path], note(hint+"Включённый блок действует при выборе настроения и написании реплики."), pre({[block]:promptText.value.trim()}));
      return;
    }
    const key = Object.keys(data.masks).find(k => path === "masks/lisa-" + k + ".md");
    if (key) maskText(data, key, promptText.value);
    if (catalog.dispositions || (["Запись", "/ask"].includes(group) && (!step || ["ask", "reaction"].includes(step)))) {
      const selected = Object.entries(catalog.dispositions || {}).find(([,m])=>m.path===path)?.[0];
      const mode = catalog.dispositions ? (step || catalog.groups[group][0]) : "reaction";
      const chooser = path===catalog.chooser || path===catalog.dialogueChooser;
      await preview(data, key || "apples", mode, chooser ? "choose" : selected);
    } else {
      modal("Промпт шага", pre(data.prompts[path]));
    }
  }), compareButton = button("Сравнить", async () => {
    if (dirty) {
      if(step && !$("temperature").reportValidity())return;
      await persist();
    }
    const mask = Object.keys(catalog.masks).find(k => path === "masks/lisa-" + k + ".md");
    await ui.go("arena", {mode:"versions",mask,task:group === "/ask" ? "ask" : "reaction"});
  }));
  $("editor-extra").append(button("История промпта", async () => {
    const versions = await api("prompt-history?path=" + encodeURIComponent(path));
    modal("История промпта", note(catalog.labels[path]), ...versions.map(v =>
      details("v" + v.id + " · " + v.created + " UTC", pre(v.text),
        button("Подставить в редактор", () => {
          setPrompt(v.text);
          if (step) $("temperature").value = v.temperature ?? catalog.steps[step][2];
          dirty = true; $("save-status").textContent = "Есть изменения"; dismiss();
        }))));
  }));
  $("group").onchange = () => { if (canLeave()) showGroup(); else $("group").value = group; };
  $("file").onchange = () => { if (canLeave()) showFile(); else $("file").value = path; };
  promptText.oninput = $("temperature").oninput = () => {
    $("temperature").dataset.origin="Изменено вручную";
    dirty = true;
    $("save-status").textContent = "Есть изменения";
  };
  $("restore").onclick = () => {
    setPrompt(catalog.base[path]);
    if (step) $("temperature").value = catalog.steps[step][2];
    dirty = true;
    $("save-status").textContent = "Исходные значения готовы к сохранению";
  };
  async function persist() {
    if(step && !$("temperature").reportValidity())return;
    const payload = {path, text: promptText.value, revision: catalog.revision};
    if (step) payload.temperature = Number($("temperature").value);
    $("save").disabled = true;
    try {
      catalog = await api("settings", "PUT", payload);
      update(catalog);
      showFile();
      showDiff();
      dirty = false;
      $("save-status").textContent = "Черновик сохранён";
    } finally { $("save").disabled = false; }
  }
  $("save").onclick = () => persist().catch(err=>notice(err.message));
  $("editor-close").onclick = () => { if (canLeave()) { dirty = false; close(); } };
  return {open, canLeave() {
    if (!canLeave()) return false;
    dirty = false;
    return true;
  }};
}
