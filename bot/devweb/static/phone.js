const $ = id => document.getElementById(id);
let timer, busy = false, lastView = "";

function showChat(visible) {
  $("workspace").hidden = $("logout").hidden = !visible;
  $("login").hidden = visible;
  if (!visible) {
    clearTimeout(timer);
    lastView = "";
    $("thread").replaceChildren();
    $("input").value = "";
  }
}

function status(pending, waiting) {
  busy = pending;
  for (const id of ["send", "start", "pebble"]) $(id).disabled = busy;
  $("status").textContent = waiting ? "Лиза печатает…" : "";
  if (!waiting) $("thread").querySelector(".waiting-path")?.remove();
}

function render({turns, busy, waiting}) {
  showChat(true);
  status(busy, waiting);
  clearTimeout(timer);
  timer = setTimeout(() => refresh(), busy ? (waiting ? 500 : 150) : 20000);
  const snapshot = JSON.stringify(turns);
  if (lastView === snapshot) {
    if (waiting) showPath(waiting);
    return;
  }
  lastView = snapshot;
  $("workspace").classList.toggle("empty", !turns.length);
  $("thread").replaceChildren();
  for (const {input, answers} of turns) {
    const row = document.createElement("article");
    row.className = "turn";
    for (const [i, text] of [input, ...answers].entries()) {
      const message = document.createElement("p");
      message.className = i ? "answer" : "user-text";
      message.textContent = text;
      row.append(message);
    }
    $("thread").append(row);
  }
  if (waiting) showPath(waiting);
  $("timeline").scrollTop = $("timeline").scrollHeight;
}

function showPath(text) {
  let block = $("thread").querySelector(".waiting-path");
  if (!block) {
    block = document.createElement("pre");
    block.className = "waiting-path";
    block.append(document.createElement("code"));
    $("thread").append(block);
  }
  const code = block.firstChild;
  if (code.textContent !== text) {
    code.textContent = text;
    $("timeline").scrollTop = $("timeline").scrollHeight;
  }
}

async function api(name, data) {
  const response = await fetch("/api/" + name, data ? {
    method: "POST", headers: {"Content-Type":"application/json"}, body: JSON.stringify(data)
  } : {});
  if (response.status === 401) {
    showChat(false);
    if (name !== "login") return null;
  }
  if (!response.ok) throw Error(response.status >= 500 ? "Студия недоступна." : await response.text());
  return response.json();
}

let revision = 0;
async function refresh(data, action = "phone") {
  const current = ++revision;
  clearTimeout(timer);
  $("error").hidden = true;
  try {
    if (action === "logout") {
      await api("logout", {});
      showChat(false);
      return;
    }
    if (action === "login") {
      await api("login", data);
      $("phone-code").value = "";
      data = undefined;
    }
    if (data) status(true);
    const view = await api("phone", data);
    if (!view || current !== revision) return;
    if (data?.text === $("input").value.trim()) $("input").value = "";
    render(view);
  } catch (err) {
    if (current !== revision) return;
    status(false);
    if ($("workspace").hidden) showChat(false);
    $("error").textContent = err.message;
    $("error").hidden = false;
    if (!$("workspace").hidden) timer = setTimeout(() => refresh(), 5000);
  }
}

$("phone-login").onsubmit = event => {
  event.preventDefault();
  refresh({pair: $("phone-code").value}, "login");
};
$("logout").onclick = () => refresh({}, "logout");
$("composer").onsubmit = event => {
  event.preventDefault();
  const text = $("input").value.trim();
  if (!busy && text) refresh({text});
};
for (const command of ["start", "pebble"]) {
  $(command).onclick = () => refresh({text: "/" + command});
}
const pair = new URLSearchParams(location.hash.slice(1)).get("pair");
history.replaceState(null, "", location.pathname);
if (pair) refresh({pair}, "login");
else refresh();
