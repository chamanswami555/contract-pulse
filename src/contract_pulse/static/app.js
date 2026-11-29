// Contract Pulse screen. Reads /api/meta once, then follows /api/stream.
// The stream gives the whole picture first, then only the parts that changed.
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
const picture = {}; // the newest value of every part of the picture
let lastMessageAt = 0; // when the stream last gave something, on the clock of this page
let speedFrom = null; // [page time, simulated time] from where the speed is measured
const whole = (n) => n.toLocaleString("en-IN");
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
    caption.textContent = "The line appears a few minutes after the first results of the day.";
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
    `Line chart of the money at risk, all rules together, from ${clock(t0, false)} to ${clock(t1, false)}: ` +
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
  const total = starts.on_time + starts.saved + starts.late;
  byId("tape-caption").textContent = total > tape.length
    ? `The squares are the last ${tape.length} starts. The counts below are all ${whole(total)} starts of today.`
    : "";
  byId("tape-ontime").textContent = `On time today: ${whole(starts.on_time)}`;
  byId("tape-saved").textContent = `Warned, then left in time: ${whole(starts.saved)}`;
  byId("tape-late").textContent = `Late: ${whole(starts.late)}`;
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
        item.charged === false
          ? "not charged"
          : money(item.money_paise) + (item.capped ? " (cap reached)" : ""),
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
  const best = summary && summary.best_total_paise != null ? summary.best_total_paise : null;
  if (summary) {
    byId("money-figure").textContent = rupees0.format(summary.total_paise / 100);
    drawRules(summary);
    const avoid = byId("money-avoid");
    avoid.hidden = best === null;
    if (best !== null) {
      const open = Math.max(0, summary.total_paise - best);
      avoid.textContent =
        `${rupees0.format(best / 100)} of it is fixed already for this month. ` +
        `${rupees0.format(open / 100)} can still be avoided, if every trip left starts and arrives in time.`;
    }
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
  byId("stat-best").textContent = rupees0.format((best ?? kpi.best_possible_damages_paise) / 100);
  byId("stat-best-note").textContent =
    `All rules together. Start punctuality would be ${kpi.best_possible_pct}% ` +
    `if all ${whole(kpi.trips_left)} trips left this month start on time.`;
}

function drawToday(today) {
  byId("stat-saved").textContent = money(today.saved_paise);
  const silent = today.no_data || 0;
  byId("stat-saved-note").textContent =
    `${whole(today.saved)} of ${whole(today.warnings)} warned buses left in time` +
    (silent ? `; ${whole(silent)} sent no data at the deadline and got no result` : "");
  byId("stat-lost").textContent = money(today.loss_paise);
  byId("stat-lost-note").textContent =
    `${whole(today.late)} late ${today.late === 1 ? "start" : "starts"}, each at its price against a start in time`;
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

const EVENT_WORDS = {
  saved: "Left in time after a warning", loss: "Late start", notice: "Late start",
  unknown: "No data at the deadline",
};
const RULE_WORDS = { overspeed: "Over the speed limit" };
const EVENT_SWATCH = {
  saved: "swatch--saved", loss: "swatch--late", notice: "swatch--late", unknown: "swatch--parked",
};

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
    const whatWord = alert.severity === "unknown"
      ? EVENT_WORDS.unknown
      : RULE_WORDS[alert.rule_id] || EVENT_WORDS[alert.severity];
    const what = cell("", "", "events__what");
    const swatch = element("span", `swatch ${EVENT_SWATCH[alert.severity]}`);
    swatch.setAttribute("aria-hidden", "true");
    what.append(swatch, document.createTextNode(whatWord));
    const sign = alert.severity === "saved" ? "kept " : "+";
    const amount = alert.severity === "unknown" ? "no result" : `${sign}${money(alert.money_at_risk_paise)}`;
    row.append(
      cell("Time", clock(alert.ts_ms), "num"),
      what,
      cell("Bus", alert.bus_id, "events__bus"),
      cell("Route", alert.route_id),
      cell("Clause", alert.clause),
      cell("Money", amount, "num"),
      cell("", alert.action, "events__why"),
    );
    return row;
  }));
  byId("events-empty").hidden = rows.length > 0;
  byId("events").hidden = rows.length === 0;
}

// ---- Where the money of the day went: by route, and the buses that cost the most ----

function drawWhere(where) {
  if (!where) return;
  const cell = (label, text, className = "") => {
    const td = element("td", className, text);
    td.dataset.label = label;
    return td;
  };
  byId("where-routes").replaceChildren(...where.routes.map((route) => {
    const row = document.createElement("tr");
    row.append(
      cell("", `Route ${route.route_id}`, "events__what"),
      cell("Late starts", whole(route.late), "num"),
      cell("Their cost", money(route.late_paise), "num"),
      cell("Left in time", whole(route.saved), "num"),
      cell("Money kept", money(route.saved_paise), "num"),
      cell("Too fast", whole(route.speed), "num"),
    );
    return row;
  }));
  byId("where-buses").replaceChildren(...where.buses.map((bus) => {
    const row = document.createElement("tr");
    row.append(
      cell("", `Bus ${bus.bus_id}`, "events__what"),
      cell("Late starts", whole(bus.late), "num"),
      cell("Too fast", whole(bus.speed), "num"),
      cell("Cost today", money(bus.late_paise + bus.speed_paise), "num"),
    );
    return row;
  }));
  const any = where.routes.length > 0;
  byId("where-tables").hidden = !any;
  byId("where-empty").hidden = any;
}

// ---- The pipeline strip: what this page took from the topics ----

const REFUSED_WORDS = {
  bad_frame: "not in the packet format", duplicate: "sent twice", clock_ahead: "with a clock far ahead",
  unknown_device: "from an unknown device", bad_checksum: "with a wrong checksum",
};

function drawPipeline(taken) {
  if (!taken) return;
  const refused = Object.entries(taken.refused || {});
  const refusedText = refused.length
    ? `. Refused by the gate: ${refused.map(([reason, n]) => `${whole(n)} ${REFUSED_WORDS[reason] || reason.replaceAll("_", " ")}`).join(", ")}`
    : "";
  byId("pipe-positions").textContent =
    `${whole(taken.positions)} positions read by this page since it started${refusedText}`;
  byId("pipe-facts").textContent =
    `${whole(taken.trip_facts)} trip facts and ${whole(taken.data_windows)} data counts of 5 minutes in the topic`;
  byId("pipe-money").textContent =
    `${whole(taken.money_messages)} money messages, ${whole(taken.ledger_entries)} ledger entries, ${whole(taken.alerts)} alerts in the topics`;
  const offsets = Object.entries(taken.engine_offsets || {});
  byId("pipe-offsets").textContent = offsets.length
    ? `The newest figures come from the engine at ${offsets.map(([p, o]) => `offset ${whole(o)} of partition ${p}`).join(" and ")} of trip_events`
    : "";
  const opening = meta.opening;
  const window = taken.last_window
    ? ` In the newest 5 minutes ${whole(taken.last_window[0])} of ${whole(taken.last_window[1])} bus-minutes had data.`
    : "";
  byId("pipe-note").textContent =
    `The first month, ${opening.month}, did not begin with this stream: it opened with ${whole(opening.trips_due)} trips ` +
    `already due, ${whole(opening.trips_on_time)} of them on time (synthetic opening figures). Every trip after that ` +
    `was counted from the stream.${window}`;
}

function drawClockLabel(simTime) {
  const now = performance.now();
  // Measure from a fixed point. A jump of the simulated clock (the night) starts a new measure.
  if (!speedFrom || simTime - speedFrom[1] > 3_600_000 || simTime < speedFrom[1]) {
    speedFrom = [now, simTime];
    return;
  }
  if (now - speedFrom[0] < 10_000) return;
  const speed = (simTime - speedFrom[1]) / (now - speedFrom[0]);
  byId("clock-label").textContent = speed > 1.5
    ? `Depot time, simulated, ${Math.round(speed)} times faster than real time`
    : "Depot time, simulated";
  if (now - speedFrom[0] > 120_000) speedFrom = [now, simTime];
}

function render(snapshot) {
  byId("sim-clock").textContent = clock(snapshot.sim_time_ms);
  drawClockLabel(snapshot.sim_time_ms);
  drawPipeline(snapshot.pipeline);
  drawMoney(snapshot.kpi, snapshot.summary);
  drawToday(snapshot.today);
  drawQueue(snapshot.open_warnings, snapshot.sim_time_ms);
  drawBuses(snapshot.buses);
  drawChart(snapshot.history);
  drawTape(snapshot.tape, snapshot.starts);
  drawEvents(snapshot.alerts);
  drawWhere(snapshot.where);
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
      render(Object.assign(picture, JSON.parse(message.data)));
      lastMessageAt = performance.now();
      status.textContent = "Live, synthetic data";
      status.dataset.state = "live";
      error.hidden = true;
    } catch (problem) {
      console.error("could not show a snapshot", problem);
    }
  };
  // The connection can be open and still give nothing. Do not call that live.
  setInterval(() => {
    const quiet = Math.round((performance.now() - lastMessageAt) / 1000);
    if (lastMessageAt === 0 || quiet < 6) return;
    status.textContent = "Waiting for data";
    delete status.dataset.state;
    error.textContent = `No new data for ${quiet} seconds. The figures below are the last ones received.`;
    error.hidden = false;
  }, 1000);
  stream.onerror = () => {
    // The browser tries again by itself; say so while it does.
    status.textContent = "Reconnecting";
    delete status.dataset.state;
    error.textContent =
      "The live stream stopped. The page is trying again; the figures below are the last ones received.";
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
    if (first.ok) render(Object.assign(picture, await first.json()));
  } catch (problem) {
    console.error(problem);
  }
  follow();
}

start();
