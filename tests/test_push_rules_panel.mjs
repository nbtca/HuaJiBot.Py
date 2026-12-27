// Exercise the actual panel's input, submit and reload handlers without a browser.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

class Element {
  children = [];
  dataset = {};
  listeners = {};
  value = "";
  get rows() { return this.children; }
  set rows(count) {} // Textarea height.
  get cells() { return this.children; }
  get firstElementChild() { return this.children[0]; }
  setAttribute() {}
  append(child) { child.parent = this; this.children.push(child); }
  add(option) { this.append(option); }
  replaceChildren(...children) { this.children = children; this.value = ""; }
  remove() { this.parent.children.splice(this.parent.children.indexOf(this), 1); }
  addEventListener(type, listener) { this.listeners[type] = listener; }
  querySelectorAll(selector) {
    return selector === "select" ? this.rows.map(row => row.cells[1].firstElementChild) : [];
  }
}
const elements = new Map();
function get(id) {
  if (!elements.has(id)) elements.set(id, new Element());
  return elements.get(id);
}
globalThis.document = { getElementById: get, createElement: () => new Element(), documentElement: new Element() };
globalThis.Option = class {
  constructor(text, value) { this.text = text; this.value = value; }
};
const data = JSON.parse(readFileSync(0, "utf8"));
let saves = 0;
globalThis.window = {
  addEventListener() {},
  AstrBotPluginView: {
    ready: async () => ({}),
    apiGet: async () => data,
    apiPost: async (path, { rules }) => {
      saves++;
      data.rules = JSON.parse(JSON.stringify(rules));
      return data;
    },
  },
};
const source = readFileSync(new URL("../views/push-rules/app.js", import.meta.url));
await import("data:text/javascript;base64," + source.toString("base64"));

const group = i => get("github-groups").rows[i];
const route = i => get("github-routes").rows[i].cells[1].firstElementChild;
const submit = () => get("rules-form").listeners.submit({ preventDefault() {} });
function edit(i, ...values) {
  const field = group(i).cells[0].firstElementChild;
  for (const value of values) {
    field.value = value;
    field.listeners.input();
  }
}
function selected(i) {
  const select = route(i);
  return select.children.find(option => option.value === select.value).text;
}

get("add-github-route").listeners.click();
get("add-github-group").listeners.click();
edit(2, "a", "ab", "abc");
assert.equal(selected(0), "a");
assert.equal(selected(1), "ab");
assert.equal(route(2).value, "");
get("github-routes").rows[2].cells[2].firstElementChild.listeners.click();

edit(1, "a"); // Backspace to an existing name.
await submit();
assert.equal(saves, 0);
edit(1, "", "a", "ab", "abd");
edit(0, "  pasted  ");
await submit();
assert.equal(saves, 1);
assert.deepEqual(data.rules.github.routes, { "org/a": "pasted", "org/ab": "abd" });
await get("reload").listeners.click();
assert.equal(selected(0), "pasted");
assert.equal(selected(1), "abd");

group(0).cells[2].firstElementChild.listeners.click();
get("add-github-group").listeners.click();
edit(2, "pasted");
await submit();
assert.equal(saves, 1, "deleting and recreating a name requires explicit selection");
assert.equal(selected(1), "abd");
route(0).value = route(0).children.find(option => option.text === "abc").value;
await submit();
assert.equal(saves, 2);
assert.equal(selected(0), "abc");
process.stdout.write(JSON.stringify(data.rules));
