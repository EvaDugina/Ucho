// Общие элементы студии. Тексты пользователя и модели выводятся через textContent.
export const $ = id => document.getElementById(id);
export const ui = {};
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
export function field(label, input) {
  const n = el("label", "field");
  n.append(el("span", "", label), input);
  return n;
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
  return [label, n];
}
export function modal(name, ...items) {
  const content = $("inside");
  content.replaceChildren(group("spread", el("h2", "", name), button("Закрыть", close, "link")), ...items);
  if (!$("dialog").open) $("dialog").showModal();
  content.scrollTop = 0;
}
export function close() { $("dialog").close(); }
export const edition = (s = ui.data) => structuredClone(Object.fromEntries(
  ["format", "prompts", "temperatures", "traits", "speech", "masks", "examples"].map(k => [k, s[k]])));
export const masks = (data = ui.data) => Object.fromEntries(Object.entries(data.masks)
  .filter(([, m]) => m.active && !m.archived).map(([k, m]) => [k, m.name]));
export const versions = () => Object.fromEntries(ui.data.versions.map(v => [v.id, "v" + v.id + (v.name ? " · " + v.name : "")]));
export function update(data) {
  ui.data = data;
  const mask = $("mask"), old = mask.value;
  mask.replaceChildren(new Option("Авто", ""));
  for (const [k, label] of Object.entries(masks())) mask.add(new Option(label, k));
  if (Object.hasOwn(masks(), old)) mask.value = old;
  ui.inputs();
  $("revision").textContent = (data.pending ? "Черновик" : data.hasPublication ? "В проекте" : "Исходная") + " · v" + data.revision;
  $("publication").classList.toggle("pending", data.pending);
}
export async function save(data, name = "", comment = "") {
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
    wrap.append(group("scale", group("spread", title(name), count), range,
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
