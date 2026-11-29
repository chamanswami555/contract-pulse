// Runs the script of the screen against a small stand-in for a browser, and prints what it drew.
// Usage: node page_harness.js <app.js> <index.html> <meta.json> <state.json> [<later-state.json>]
//
// The stand-in knows only what the script needs. A member it does not know is reported as a
// problem, so the test fails loudly when the script starts to use something new.
"use strict";

const fs = require("fs");
const vm = require("vm");

const [scriptPath, htmlPath, metaPath, statePath, laterPath] = process.argv.slice(2);
const html = fs.readFileSync(htmlPath, "utf8");
const idsInPage = new Set([...html.matchAll(/\bid="([^"]+)"/g)].map((match) => match[1]));
const meta = JSON.parse(fs.readFileSync(metaPath, "utf8"));
const state = JSON.parse(fs.readFileSync(statePath, "utf8"));
const later = laterPath ? JSON.parse(fs.readFileSync(laterPath, "utf8")) : null;

const problems = [];

const madeWithId = new Map(); // elements the script made itself and gave an id
let serials = 0;

class Element {
  constructor(tag) {
    this.tagName = tag;
    this.children = [];
    this.dataset = {};
    this.attributes = {};
    this.style = {};
    this.textContent = "";
    this.className = "";
    this.hidden = false;
    this.value = "";
    this.disabled = false;
    this.classList = { add() {}, remove() {}, toggle() {}, contains: () => false };
    this.parent = null;
    this.self = null;
    this.serial = (serials += 1);
  }
  adopt(nodes) { for (const node of nodes) if (node && typeof node === "object") node.parent = this; }
  append(...nodes) { this.adopt(nodes); this.children.push(...nodes); }
  appendChild(node) { this.adopt([node]); this.children.push(node); return node; }
  replaceChildren(...nodes) { this.adopt(nodes); this.children.splice(0, this.children.length, ...nodes); }
  remove() {
    if (!this.parent) return;
    const at = this.parent.children.findIndex((child) => child.serial === this.serial);
    if (at >= 0) this.parent.children.splice(at, 1);
    this.parent = null;
  }
  setAttribute(name, value) {
    this.attributes[name] = String(value);
    if (name === "id") madeWithId.set(String(value), this.self || this);
  }
  getAttribute(name) { return name in this.attributes ? this.attributes[name] : null; }
  removeAttribute(name) { delete this.attributes[name]; }
  addEventListener() {}
  focus() {}
  get firstChild() { return this.children[0] || null; }
  get lastChild() { return this.children[this.children.length - 1] || null; }
  get firstElementChild() { return this.children[0] || null; }
  get lastElementChild() { return this.children[this.children.length - 1] || null; }
  get childElementCount() { return this.children.length; }
}

function strict(element) {
  const proxy = new Proxy(element, {
    get(target, name, receiver) {
      if (typeof name === "symbol" || name in target) return Reflect.get(target, name, receiver);
      problems.push(`the script used a member the stand-in does not know: ${String(name)}`);
      return undefined;
    },
  });
  element.self = proxy;
  return proxy;
}

const byIdStore = new Map();
const document = {
  getElementById(id) {
    if (madeWithId.has(id)) return madeWithId.get(id);
    if (!idsInPage.has(id)) problems.push(`the script asked for an id that is not in the page: ${id}`);
    if (!byIdStore.has(id)) byIdStore.set(id, strict(new Element(`#${id}`)));
    return byIdStore.get(id);
  },
  createElement: (tag) => strict(new Element(tag)),
  createElementNS: (_namespace, tag) => strict(new Element(tag)),
  createTextNode: (text) => ({ textContent: String(text) }),
  addEventListener() {},
};

const streams = [];
class EventSource {
  constructor(url) {
    this.url = url;
    streams.push(this);
  }
  close() {}
}

async function fetchStandIn(url) {
  const body = url.endsWith("api/meta") ? meta : url.endsWith("api/state") ? state : null;
  if (body === null) problems.push(`the script fetched an address the stand-in does not know: ${url}`);
  return { ok: body !== null, status: body === null ? 404 : 200, json: async () => body };
}

function Option(text, value) {
  const option = strict(new Element("option"));
  option.textContent = String(text);
  option.value = String(value === undefined ? text : value);
  return option;
}

Object.assign(globalThis, {
  document,
  Option,
  location: { pathname: "/some-prefix" },
  EventSource,
  fetch: fetchStandIn,
  setInterval: () => 0,
});
console.error = (...parts) => problems.push(parts.map(String).join(" "));
process.on("unhandledRejection", (reason) => problems.push(`unhandled: ${String(reason)}`));

function textOf(node) {
  if (!node) return "";
  const own = node.textContent || "";
  return own + (node.children || []).map(textOf).join(" ");
}

async function main() {
  try {
    vm.runInThisContext(fs.readFileSync(scriptPath, "utf8"), { filename: "app.js" });
  } catch (problem) {
    problems.push(`the script did not load: ${String(problem)}`);
  }
  await new Promise((resolve) => setTimeout(resolve, 50));
  const afterFirst = {
    event_rows: document.getElementById("events-body").children.length,
    rule_rows: document.getElementById("rules-body").children.length,
    gate: document.getElementById("pipe-positions").textContent,
    where_routes: document.getElementById("where-routes").children.length,
    where_buses: document.getElementById("where-buses").children.length,
    where_hidden: document.getElementById("where-tables").hidden,
    first_event: textOf(document.getElementById("events-body").children[0]),
  };
  if (streams.length !== 1) problems.push(`expected one stream, found ${streams.length}`);
  if (later && streams.length === 1) {
    streams[0].onopen();
    streams[0].onmessage({ data: JSON.stringify(later) });
  }
  const events = document.getElementById("events-body").children;
  console.log(JSON.stringify({
    problems,
    after_first: afterFirst,
    event_rows: events.length,
    queue_items: document.getElementById("queue-list").children.length,
    money: textOf(document.getElementById("money-figure")),
    status: document.getElementById("stream-status").textContent,
    stream_url: streams.length ? streams[0].url : "",
  }));
}

main();
