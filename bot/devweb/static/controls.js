import {info} from "./help.js";
// Общие элементы студии. Тексты пользователя и модели выводятся через textContent.
export const $ = id => document.getElementById(id);
export const ui = {};

// Telegram и String.slice считают позиции в единицах UTF-16.
export function styledText(target, message) {
  const text = message.text;
  if (message.form === "folder") {
    const [title, caption] = text.split("\n");
    const folder = el("details", "finding-folder");
    folder.append(el("summary", "", title), el("div", "", caption));
    target.append(folder);
    return;
  }
  const tags = new Map(Object.entries({bold:"strong", italic:"em", underline:"u",
    strikethrough:"s", spoiler:"button", code:"code", pre:"code", blockquote:"blockquote"}));
  // У цитаты Telegram может быть спойлер внутри курсива или наоборот.
  const marks = (message.entities || []).filter(({type,offset,length}) =>
    tags.has(type) && Number.isInteger(offset) && Number.isInteger(length) &&
    offset >= 0 && length > 0 && offset + length <= text.length
  ).sort((a,b) => a.offset - b.offset || b.length - a.length);
  let pos = 0;
  const stack = [{node:target, end:text.length}];
  function appendUntil(end) {
    if (end > pos) stack.at(-1).node.append(document.createTextNode(text.slice(pos,end)));
    pos = end;
  }
  for (const {type, offset, length} of marks) {
    while (stack.at(-1).end <= offset) {
      appendUntil(stack.at(-1).end);
      stack.pop();
    }
    if (offset + length > stack.at(-1).end) continue;
    appendUntil(offset);
    const mark = el(tags.get(type));
    if (type === "spoiler") {
      mark.type = "button";
      mark.className = "tg-spoiler";
      mark.setAttribute("aria-label","Показать скрытый текст");
      mark.onclick = () => mark.replaceWith(...mark.childNodes);
    }
    stack.at(-1).node.append(mark);
    stack.push({node:mark,end:offset + length});
  }
  while (stack.length) {
    appendUntil(stack.at(-1).end);
    stack.pop();
  }
}
export function el(tag, cls = "", text) {
  const n = document.createElement(tag);
  n.className = cls;
  if (text !== undefined) n.textContent = text;
  return n;
}
export function group(cls, ...children) {
  const n = el("div", cls);
  n.append(...children.filter(x => x != null));
  return n;
}
export const row = (...items) => group("line", ...items);
export const grid = (...items) => group("grid", ...items);
export const note = text => el("p", "muted", text);
export const title = text => el("h3", "", text);
export const pre = value => el("pre", "", typeof value === "string" ? value : JSON.stringify(value, null, 2));
export function details(text, ...children) {
  const n = el("details");
  n.append(el("summary", "", text), ...children);
  return n;
}
export function button(text, fn, cls = "button") {
  const n = el("button", cls, text);
  n.type = "button";
  n.onclick = async () => {
    n.disabled = true;
    try { await fn(); }
    catch (err) { ui.notice(err.message); }
    finally { n.disabled = false; }
  };
  return n;
}
export function advanced(label, ...children) {
  const n = details(label, ...children);
  n.className = "advanced";
  return n;
}
let fieldNumber = 0;
export function field(label, input, opts={}) {
  const id = input.id ||= "setting-"+(++fieldNumber);
  const caption = el("label", "", label);
  caption.htmlFor = id;
  const line = group("field-caption",caption,info(label,input,opts));
  if (opts.origin) {
    const tag = el("small","source-tag");
    const show = origin => {input.dataset.origin=tag.textContent=origin;};
    show(opts.origin);
    input.addEventListener("input",()=>show(input.value ? "Изменено вручную" : "Унаследовано"));
    line.append(tag);
  }
  return group("field",line,input);
}
export function input(value, hint = "", type = "text") {
  const n = el(type === "area" ? "textarea" : "input");
  if (type !== "area") n.type = type;
  n.placeholder = hint;
  n.value = value ?? "";
  return n;
}
export function select(options, value) {
  const n = el("select");
  for (const [key, label] of Object.entries(options)) n.add(new Option(label, key));
  if (value != null && Object.hasOwn(options, value)) n.value = value;
  return n;
}
export function checkbox(text, checked) {
  const n = input("", "", "checkbox");
  n.checked = Boolean(checked);
  const label = el("label", "check");
  label.append(n, document.createTextNode(text));
  const key = text.startsWith("Я проверил") ? "Подтверждение" :
    ["Активна","Автовыбор","Только для обычной реакции"].includes(text) ? text : "Сценарий";
  return [group("check-pair",label,info(key,n)), n];
}
export function modal(name, ...items) {
  const content = $("inside");
  content.replaceChildren(group("spread", el("h2", "", name), button("Закрыть", close, "link")), ...items);
  if (!$("dialog").open) $("dialog").showModal();
  content.scrollTop = 0;
}
export function close() { $("dialog").close(); }
export const edition = (s = ui.data) => structuredClone(Object.fromEntries(
  ["format", "mood_set", "mood_tags", "mood_enabled", "speech_enabled", "reaction_options", "lisa_diary", "prompts", "temperatures", "traits", "speech", "masks", "examples", "library", "context_defaults"]
    .map(k => [k, s[k]])));
export const manualReaction = key => ui.data.manualReactions.includes(key);
export const masks = (data = ui.data, task = "reaction") => Object.fromEntries(Object.entries(data.masks)
  .filter(([key, m]) => m.active && !m.archived && (task !== "ask" || !manualReaction(key)))
  .map(([k, m]) => [k, m.name]));
export function fillMasks(select, data, task, previous=select.value) {
  const choices = masks(data,task);
  select.replaceChildren(...Object.entries(choices).map(([k,v])=>new Option(v,k)));
  select.value = manualMask(data,previous);
}
export function manualMask(data, selected) {
  const choices = masks(data);
  if (Object.hasOwn(choices,selected)) return selected;
  return Object.keys(choices).find(k=>choices[k].trim().toLowerCase()==="monday") || Object.keys(choices)[0];
}
export const versions = () => Object.fromEntries(ui.data.versions.map(v => [v.id, "v" + v.id + (v.name ? " · " + v.name : "")]));
export function update(data) {
  ui.data = data;
  const mask = $("mask"), old = mask.value;
  mask.replaceChildren();
  for (const [k, label] of Object.entries(masks())) mask.add(new Option(label, k));
  if (Object.hasOwn(masks(), old)) mask.value = old;
  ui.inputs();
  document.querySelector('[data-panel="library"]').hidden = !data.library;
  $("revision").textContent = (data.pending ? "Черновик" : data.hasPublication ? "В проекте" : "Исходная") + " · v" + data.revision;
  $("publication").classList.toggle("pending", data.pending);
}
export function reveal(n) {
  for(let p=n.parentElement;p;p=p.parentElement) if(p.tagName==="DETAILS")p.open=true;
  n.focus();n.scrollIntoView({block:"center"});
}
document.addEventListener("invalid",event=>reveal(event.target),true);
export function validate(root) {
  const bad=root?.querySelector(":invalid:not(fieldset)");
  if(bad){reveal(bad);bad.reportValidity();throw Error("Проверь выделенное поле.");}
  for (const node of root?.querySelectorAll("textarea[name]")||[]) {
    if (node.value.split("\n").some(v=>v.trim().length>1000)){
      reveal(node);throw Error("Сократи строку правила до 1000 символов.");
    }
  }
  const min=root?.querySelector('[name="minimum"]'), max=root?.querySelector('[name="maximum"]');
  if(min?.value && max?.value && Number(min.value)>Number(max.value)){
    reveal(max); throw Error("Максимум предложений меньше минимума.");
  }
}
export async function save(data, name = "", comment = "") {
  if(!$("dialog").open && !$("page").hidden) validate($("content"));
  const next = await ui.api("settings", "PUT", {revision: ui.data.revision, edition:data, name, comment});
  update(next);
  ui.dirty = false;
  ui.notice("Сохранена версия v" + next.revision);
}
export function scales(values, onChange) {
  const wrap = group("scales");
  for (const [key, [name, low, high, texts]] of Object.entries(ui.data.scales)) {
    const range = input(values[key], "", "range");
    range.min = 1; range.max = 5; range.value = values[key];
    range.setAttribute("aria-label", name);
    const count = el("output"), rule = note("");
    const render = () => {
      count.textContent = range.value + " / 5";
      rule.textContent = texts[Number(range.value)-1] || "Исходная манера Лизы";
    };
    range.oninput = () => {values[key] = Number(range.value); render(); onChange?.();};
    render();
    wrap.append(group("scale", group("spread", group("field-caption",title(name),info(name,range,{
      article:"character",text:texts.map((v,i)=>(i+1)+" · "+(v||"Исходная манера Лизы")).join("\n")
    })), count), range,
      group("spread", el("small","",low), el("small","",high)), rule));
  }
  return wrap;
}
export function maskText(data, key, text) {
  data.masks[key].text = text;
  const path = "masks/lisa-" + key + ".md";
  if (Object.hasOwn(data.prompts, path)) data.prompts[path] = text;
}
export function versionDiff(diff) {
  const box = pre("");
  for (const line of (diff || "Изменений нет").split("\n")) {
    box.append(el("span", line[0] === "+" ? "added" : line[0] === "-" ? "removed" : "", line + "\n"));
  }
  return box;
}
