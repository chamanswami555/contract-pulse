// Contract Pulse screen. Reads /api/meta once, then follows /api/stream.
// Every value from the server is written with textContent or as an SVG
// attribute, never as HTML.
"use strict";

const SVG_NS = "http://www.w3.org/2000/svg";
// The page can be served under any path prefix (for example behind an ingress),
// with or without a slash at the end. Every request goes below that path.
const BASE = location.pathname.endsWith("/") ? location.pathname : `${location.pathname}/`;
const byId = (id) => document.getElementById(id);

const rupees0 = new Intl.NumberFormat("en-IN", {
  style: "currency", currency: "INR", maximumFractionDigits: 0,
});
const rupees2 = new Intl.NumberFormat("en-IN", {
  style: "currency", currency: "INR", minimumFractionDigits: 2, maximumFractionDigits: 2,
});
const money = (paise) => (Math.abs(paise) >= 1_000_000 ? rupees0 : rupees2).format(paise / 100);

let meta = null;
let project = null; // (lat, lon) -> [x, y] on the map
const busDots = new Map();
let shownEventIds = new Set();

function clock(ms, withSeconds = true) {
  if (!ms || !meta) return "--:--";
  const local = new Date(ms + meta.depot.utc_offset_minutes * 60_000);
  const two = (n) => String(n).padStart(2, "0");
  const base = `${two(local.getUTCHours())}:${two(local.getUTCMinutes())}`;
  return withSeconds ? `${base}:${two(local.getUTCSeconds())}` : base;
}

function svg(tag, attributes = {}, text = null) {
  const node = document.createElementNS(SVG_NS, tag);
  for (const [name, value] of Object.entries(attributes)) node.setAttribute(name, String(value));
  if (text !== null) node.textContent = text;
  return node;
}

function element(tag, className = "", text = null) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== null) node.textContent = text;
  return node;
}

// ---- The map: drawn once from the routes, then only the bus dots move ----

function drawMap() {
  const map = byId("map");
  const stops = meta.routes.flatMap((route) => route.stops);
  const lats = stops.map((s) => s[2]);
  const lons = stops.map((s) => s[3]);
  const midLat = (Math.min(...lats) + Math.max(...lats)) / 2;
  const squeeze = Math.cos((midLat * Math.PI) / 180);
  const xs = lons.map((lon) => lon * squeeze);
  const [minX, maxX] = [Math.min(...xs), Math.max(...xs)];
  const [minY, maxY] = [Math.min(...lats), Math.max(...lats)];
  const [width, height, pad] = [1000, 620, 56];
  const scale = Math.min((width - 2 * pad) / (maxX - minX), (height - 2 * pad) / (maxY - minY));
  const offsetX = (width - (maxX - minX) * scale) / 2;
  const offsetY = (height - (maxY - minY) * scale) / 2;
  project = (lat, lon) => [
    offsetX + (lon * squeeze - minX) * scale,
    height - offsetY - (lat - minY) * scale,
  ];

  map.replaceChildren();
  for (const route of meta.routes) {
    const points = route.stops.map((s) => project(s[2], s[3]));
    map.append(svg("polyline", {
      class: "map__route", points: points.map((p) => p.map((v) => v.toFixed(1)).join(",")).join(" "),
    }));
    for (const [x, y] of points) map.append(svg("circle", { class: "map__stop", cx: x.toFixed(1), cy: y.toFixed(1), r: 3 }));
    const [endX, endY] = points[points.length - 1];
    const [prevX, prevY] = points[points.length - 2];
    const length = Math.hypot(endX - prevX, endY - prevY) || 1;
    map.append(svg("text", {
      class: "map__label", "text-anchor": "middle", "dominant-baseline": "middle",
      x: (endX + ((endX - prevX) / length) * 30).toFixed(1),
      y: (endY + ((endY - prevY) / length) * 30).toFixed(1),
    }, route.id));
  }
  map.append(svg("g", { id: "map-buses" }));
}

function drawBuses(buses) {
  const layer = byId("map-buses");
  if (!layer || !project) return;
  const counts = { moving: 0, parked: 0, at_risk: 0, late: 0 };
  for (const [busId, lat, lon, , state] of buses) {
    let dot = busDots.get(busId);
    if (!dot) {
      dot = svg("circle", { class: "map__bus", r: 6 });
      dot.append(svg("title", {}, busId));
      busDots.set(busId, dot);
      layer.append(dot);
    }
    const [x, y] = project(lat, lon);
    dot.setAttribute("cx", x.toFixed(1));
    dot.setAttribute("cy", y.toFixed(1));
    dot.setAttribute("r", state === "at_risk" || state === "late" ? 9 : 6);
    dot.dataset.state = state;
    if (state === "at_risk" || state === "late") layer.append(dot); // draw on top
    counts[state] = (counts[state] || 0) + 1;
  }
  byId("legend-moving").textContent = `On a trip: ${counts.moving}`;
  byId("legend-parked").textContent = `Waiting at a stop: ${counts.parked}`;
  byId("legend-risk").textContent = `At risk of a late start: ${counts.at_risk}`;
  byId("legend-late").textContent = `Counted late, not yet away: ${counts.late}`;
}

// ---- The chart: damages through the day, one line ----

function drawChart(history) {
  const chart = byId("chart");
  const caption = byId("chart-caption");
  chart.replaceChildren();
  if (history.length < 2) {
    caption.textContent = "The line appears with the first trip results.";
    return;
  }
  const [width, height] = [600, 240];
  const [left, right, top, bottom] = [8, 92, 14, 30];
  const times = history.map((p) => p[0]);
  const values = history.map((p) => p[1]);
  const [t0, t1] = [times[0], times[times.length - 1]];
  let [low, high] = [Math.min(...values), Math.max(...values)];
  const room = Math.max((high - low) * 0.15, 5_000);
  low = Math.max(0, low - room);
  high += room;
  const x = (t) => left + ((t - t0) / Math.max(1, t1 - t0)) * (width - left - right);
  const y = (v) => top + (1 - (v - low) / (high - low)) * (height - top - bottom);

  for (let step = 0; step <= 3; step += 1) {
    const value = low + ((high - low) * step) / 3;
    chart.append(svg("line", { class: "chart__grid", x1: left, x2: width - right, y1: y(value).toFixed(1), y2: y(value).toFixed(1) }));
    chart.append(svg("text", { class: "chart__tick", x: width - right + 8, y: (y(value) + 4).toFixed(1) }, rupees0.format(value / 100)));
  }
  chart.append(svg("text", { class: "chart__tick", x: left, y: height - 8 }, clock(t0, false)));
  chart.append(svg("text", { class: "chart__tick", x: width - right, y: height - 8, "text-anchor": "end" }, clock(t1, false)));
  chart.append(svg("polyline", {
    class: "chart__line",
    points: history.map((p) => `${x(p[0]).toFixed(1)},${y(p[1]).toFixed(1)}`).join(" "),
  }));
  chart.append(svg("circle", { class: "chart__dot", r: 4, cx: x(t1).toFixed(1), cy: y(values[values.length - 1]).toFixed(1) }));
  caption.textContent = low > 0
    ? `The money axis starts at ${rupees0.format(low / 100)}, not at zero, so the day's change can be seen.`
    : "The money axis starts at zero.";
  chart.setAttribute("aria-label",
    `Line chart of the damages figure from ${clock(t0, false)} to ${clock(t1, false)}: ` +
    `${money(values[0])} at the start, ${money(values[values.length - 1])} now.`);
}

// ---- The latest starts, one square each ----

function drawTape(tape, starts) {
  const holder = byId("tape");
  const marks = holder.children;
  while (marks.length > tape.length) holder.lastElementChild.remove();
  while (marks.length < tape.length) holder.append(document.createElement("span"));
  for (let i = 0; i < tape.length; i += 1) {
    if (marks[i].dataset.result !== tape[i]) marks[i].dataset.result = tape[i];
  }
  holder.setAttribute("aria-label",
    `The latest ${tape.length} trip starts in order. Today so far: ${starts.on_time} on time, ` +
    `${starts.saved} warned and then away in time, ${starts.late} late.`);
  byId("tape-ontime").textContent = `On time: ${starts.on_time}`;
  byId("tape-saved").textContent = `Warned, then left in time: ${starts.saved}`;
  byId("tape-late").textContent = `Late: ${starts.late}`;
}

// ---- The money figure, the four figures and the queue ----

function drawRules(summary) {
  const cell = (label, text, className = "") => {
    const td = element("td", className, text);
    td.dataset.label = label;
    return td;
  };
  byId("rules-body").replaceChildren(...summary.items.map((item) => {
    const row = document.createElement("tr");
    row.append(
      cell("", item.title),
      cell("Clause", item.clause),
      cell("Now", item.value, "num"),
      cell("Contract asks", item.target),
      cell(
        "Money",
        money(item.money_paise) + (item.capped ? " (cap reached)" : ""),
        "num",
      ),
    );
    return row;
  }));
  byId("rules").hidden = false;
  const notes = summary.items.filter((item) => item.note).map((item) => element("p", "", item.note));
  byId("rules-note").replaceChildren(...notes);
  byId("rules-note").hidden = notes.length === 0;
}

function drawMoney(kpi, summary) {
  if (summary) {
    byId("money-figure").textContent = rupees0.format(summary.total_paise / 100);
    drawRules(summary);
  }
  if (!kpi) return;
  if (!summary) byId("money-figure").textContent = rupees0.format(kpi.damages_paise / 100);
  byId("money-line").textContent =
    `Start punctuality is ${kpi.value_pct}% this month. The contract guarantees ${kpi.guaranteed_pct}%.`;
  const share = meta.rule.step_mode === "pro_rata" ? "each part of a percent is charged" : "only whole percents are charged";
  byId("money-rule").textContent =
    `Clause ${kpi.clause}: 1% of the monthly fees of ${rupees0.format(kpi.monthly_fees_paise / 100)} ` +
    `for every 1% below the guaranteed level (${share}). ` +
    `${kpi.trips_on_time.toLocaleString("en-IN")} of ${kpi.trips_due.toLocaleString("en-IN")} trips started on time.` +
    (kpi.capped ? " The damages have reached the cap of the contract." : "");
  byId("stat-next").textContent = money(kpi.late_trip_cost_paise);
  byId("stat-best").textContent = rupees0.format(kpi.best_possible_damages_paise / 100);
  byId("stat-best-note").textContent =
    `${kpi.best_possible_pct}% if all ${kpi.trips_left.toLocaleString("en-IN")} trips left this month start on time`;
}

function drawToday(today) {
  byId("stat-saved").textContent = money(today.saved_paise);
  byId("stat-saved-note").textContent = `${today.saved} of ${today.warnings} warned buses left in time`;
  byId("stat-lost").textContent = money(today.loss_paise);
  byId("stat-lost-note").textContent = `${today.late} late ${today.late === 1 ? "start" : "starts"}`;
}

function drawQueue(warnings, simTime) {
  const list = byId("queue-list");
  const window_ms = (meta.rule.relaxation_s - meta.rule.warn_after_s) * 1000;
  const rows = warnings.map((warning) => {
    const left = Math.max(0, (warning.deadline_ms || 0) - simTime);
    const item = element("li", "queue__item");
    item.append(element("span", "queue__bus", `Bus ${warning.bus_id}, route ${warning.route_id}`));
    const minutes = Math.floor(left / 60_000);
    const seconds = String(Math.floor((left % 60_000) / 1000)).padStart(2, "0");
    item.append(element("span", "queue__left num", `${minutes}:${seconds}`));
    item.append(element("span", "queue__money num", `${money(warning.money_at_risk_paise)} if it starts late`));
    item.append(element("span", "queue__label", "left to leave"));
    const meter = element("span", "queue__meter");
    const fill = document.createElement("span");
    fill.style.transform = `scaleX(${Math.min(1, left / window_ms).toFixed(3)})`;
    meter.append(fill);
    meter.setAttribute("aria-hidden", "true");
    item.append(meter);
    item.append(element("span", "queue__action", "Get the bus out, or send the standby bus."));
    return item;
  });
  list.replaceChildren(...rows);
  byId("queue-empty").hidden = rows.length > 0;
}

// ---- The table: every saved or late start, with its money ----

const EVENT_WORDS = { saved: "Left in time after a warning", loss: "Late start", notice: "Late start" };
const RULE_WORDS = { overspeed: "Over the speed limit" };
const EVENT_SWATCH = { saved: "swatch--saved", loss: "swatch--late", notice: "swatch--late" };

function drawEvents(alerts) {
  const rows = alerts.filter((a) => a.severity in EVENT_WORDS).slice(0, 14);
  const body = byId("events-body");
  const seenBefore = shownEventIds;
  shownEventIds = new Set(rows.map((a) => a.event_id));
  const cell = (label, text, className = "") => {
    const td = element("td", className, text);
    td.dataset.label = label;
    return td;
  };
  body.replaceChildren(...rows.map((alert) => {
    const row = document.createElement("tr");
    if (seenBefore.size > 0 && !seenBefore.has(alert.event_id)) row.dataset.new = "";
    const what = cell("", "", "events__what");
    const swatch = element("span", `swatch ${EVENT_SWATCH[alert.severity]}`);
    swatch.setAttribute("aria-hidden", "true");
    what.append(swatch, document.createTextNode(RULE_WORDS[alert.rule_id] || EVENT_WORDS[alert.severity]));
    const sign = alert.severity === "saved" ? "kept " : "+";
    row.append(
      cell("Time", clock(alert.ts_ms), "num"),
      what,
      cell("Bus", alert.bus_id, "events__bus"),
      cell("Route", alert.route_id),
      cell("Clause", alert.clause),
      cell("Money", `${sign}${money(alert.money_at_risk_paise)}`, "num"),
      cell("", alert.action, "events__why"),
    );
    return row;
  }));
  byId("events-empty").hidden = rows.length > 0;
  byId("events").hidden = rows.length === 0;
}

function render(snapshot) {
  byId("sim-clock").textContent = clock(snapshot.sim_time_ms);
  drawMoney(snapshot.kpi, snapshot.summary);
  drawToday(snapshot.today);
  drawQueue(snapshot.open_warnings, snapshot.sim_time_ms);
  drawBuses(snapshot.buses);
  drawChart(snapshot.history);
  drawTape(snapshot.tape, snapshot.starts);
  drawEvents(snapshot.alerts);
}

// ---- The demo control ----

function setUpControl() {
  const form = byId("fault-form");
  const result = byId("fault-result");
  const send = byId("fault-send");
  const route = byId("fault-route");
  for (const item of meta.routes) route.append(new Option(item.id, item.id));
  if (!meta.can_control) {
    for (const field of form.elements) field.disabled = true;
    result.textContent = "The control is switched off on this server: no control token is set.";
    return;
  }
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const count = Number.parseInt(byId("fault-count").value, 10);
    const minutes = Number.parseInt(byId("fault-delay").value, 10);
    const token = byId("fault-token").value;
    const wrong = [
      [byId("fault-count"), !(count >= 1 && count <= meta.limits.count)],
      [byId("fault-delay"), !(minutes >= 1 && minutes * 60 <= meta.limits.delay_s)],
      [byId("fault-token"), token.length === 0],
    ];
    for (const [field, isWrong] of wrong) field.setAttribute("aria-invalid", String(isWrong));
    const firstWrong = wrong.find(([, isWrong]) => isWrong);
    if (firstWrong) {
      result.textContent = "Check the marked field: buses 1 to 50, minutes 1 to 60, and the token.";
      firstWrong[0].focus();
      return;
    }
    send.setAttribute("aria-busy", "true");
    send.disabled = true;
    result.textContent = "Sending the command.";
    try {
      const response = await fetch(`${BASE}api/fault`, {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-Control-Token": token },
        body: JSON.stringify({ route_id: route.value, count, delay_s: minutes * 60 }),
      });
      if (response.status === 202) {
        result.textContent =
          `The command was accepted: the next ${count} buses of ${route.value} are held back ` +
          `${minutes} minutes. Watch the queue above.`;
      } else if (response.status === 401) {
        result.textContent = "The control token is not right. Nothing was changed.";
      } else if (response.status === 429) {
        result.textContent = "One command in two seconds at most. Nothing was changed; try again.";
      } else {
        const answer = await response.json().catch(() => ({}));
        result.textContent = `The server refused the command (${answer.error || response.status}). Nothing was changed.`;
      }
    } catch {
      result.textContent = "The server could not be reached. Nothing was changed.";
    } finally {
      send.removeAttribute("aria-busy");
      send.disabled = false;
    }
  });
}

// ---- Start ----

function follow() {
  const status = byId("stream-status");
  const error = byId("stream-error");
  const stream = new EventSource(`${BASE}api/stream`);
  stream.onopen = () => {
    status.textContent = "Live, synthetic data";
    status.dataset.state = "live";
    error.hidden = true;
  };
  stream.onmessage = (message) => {
    try {
      render(JSON.parse(message.data));
    } catch (problem) {
      console.error("could not show a snapshot", problem);
    }
  };
  stream.onerror = () => {
    // The browser tries again by itself; say so while it does.
    status.textContent = "Reconnecting";
    delete status.dataset.state;
    error.hidden = false;
  };
}

async function start() {
  try {
    const response = await fetch(`${BASE}api/meta`);
    if (!response.ok) throw new Error(`meta answered ${response.status}`);
    meta = await response.json();
  } catch (problem) {
    byId("stream-error").hidden = false;
    byId("stream-error").textContent =
      "The page could not load the depot and the contract. Reload the page to try again.";
    console.error(problem);
    return;
  }
  byId("depot-name").textContent = `${meta.depot.name}, ${meta.depot.buses} buses`;
  byId("foot-contract").textContent =
    `${meta.contract.title}. ${meta.contract.source} Every depot, bus, stop and figure on this page is synthetic.`;
  drawMap();
  setUpControl();
  try {
    const first = await fetch(`${BASE}api/state`);
    if (first.ok) render(await first.json());
  } catch (problem) {
    console.error(problem);
  }
  follow();
}

start();
