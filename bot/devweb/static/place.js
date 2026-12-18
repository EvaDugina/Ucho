import {ui, $, el, group, row, note, input, button, modal, close} from "./controls.js";

function coordinate(label, value, bound) {
  const node = input(value, "", "number");
  node.min = -bound;
  node.max = bound;
  node.step = "any";
  node.required = true;
  return [node, group("field", el("label", "", label), node)];
}

export async function choosePlace() {
  const {point, weather} = await ui.api("place");
  const canvas = group("garden-map");
  const [lat, latField] = coordinate("Широта", point.latitude, 90);
  const [lon, lonField] = coordinate("Долгота", point.longitude, 180);
  const provider = el("a", "link", "Open-Meteo");
  provider.href = "https://open-meteo.com/";
  provider.target = "_blank";
  provider.rel = "noopener";
  const conditions = note("");
  function show(data) {
    conditions.replaceChildren(data ? [data.season, data.local_time.replace("T"," "), data.condition,
      data.temperature_c + " °C"].join(" · ") + " · " : "Погода недоступна · ", provider);
  }
  show(weather);
  let map, marker;
  const save = button("Сохранить", async () => {
    if (!lat.reportValidity() || !lon.reportValidity()) return;
    save.disabled = true;
    try {
      const next = await ui.api("place", "PUT", {latitude:lat.valueAsNumber, longitude:lon.valueAsNumber});
      if (!canvas.isConnected) return;
      show(next.weather);
      if (map) {
        marker.setLatLng([next.point.latitude,next.point.longitude]);
        map.panTo(marker.getLatLng());
      }
      ui.notice("Место сохранено. Используй /telo для записи Лизы.");
    } finally {save.disabled = false;}
  }, "primary");
  modal("Место на карте", canvas, note("Щёлкни по карте или перетащи метку. Для запроса погоды координаты округляются до сотой градуса."),
    group("grid", latField, lonField), conditions, row(save, button("Готово", close)));
  lat.oninput = lon.oninput = () => {conditions.textContent = "Сохрани точку, чтобы обновить погоду.";};
  if (!window.L) {
    canvas.textContent = "Карта недоступна. Введи координаты ниже.";
    return;
  }
  const position = [point.latitude, point.longitude];
  map = L.map(canvas).setView(position,9);
  L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
    maxZoom:18, attribution:'© <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a>'
  }).addTo(map);
  marker = L.marker(position, {draggable:true}).addTo(map);
  function mark(p) {
    marker.setLatLng(p);
    lat.value = +p.lat.toFixed(6);
    lon.value = +p.wrap().lng.toFixed(6);
    lat.oninput();
  }
  map.on("click", e => mark(e.latlng));
  marker.on("dragend", () => mark(marker.getLatLng()));
  $("dialog").addEventListener("close", () => map.remove(), {once:true});
}
