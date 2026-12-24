import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

// EPI-18: dialog contract details that do not need a browser.
const uiFile = name => readFile(new URL("../../src/episode/ui/" + name, import.meta.url), "utf8");
const toUrl = source => "data:text/javascript;base64," + Buffer.from(source).toString("base64");
const domUrl = toUrl(await uiFile("dom.js"));
const modalUrl = toUrl(await uiFile("modal.js"));
const dialogs = await import(toUrl(
  (await uiFile("dialogs.js")).replace('"./dom.js"', JSON.stringify(domUrl)).replace('"./modal.js"', JSON.stringify(modalUrl)),
));

function element(tag = "div") {
  const attributes = new Map();
  const children = [];
  return {
    tag, id: "", className: "", textContent: "", innerHTML: "", dataset: {}, children,
    classList: { add() {}, remove() {}, toggle() {}, contains: () => false },
    setAttribute: (key, value) => attributes.set(key, String(value)),
    getAttribute: key => (attributes.has(key) ? attributes.get(key) : null),
    hasAttribute: key => attributes.has(key),
    appendChild(child) { children.push(child); },
    remove() {},
  };
}

function setup(existing = []) {
  const registry = new Map(existing.map(node => [node.id, node]));
  const body = element("body");
  body.appendChild = child => { if (child.id) registry.set(child.id, child); body.children.push(child); };
  globalThis.document = { body, createElement: element, getElementById: id => registry.get(id) ?? null };
  globalThis.setTimeout = () => 0;
  return { registry };
}

test("the toast area is a polite live region that stays available under a modal", () => {
  const { registry } = setup();
  dialogs.notify("Saved", "success");
  const host = registry.get("toast-host");
  assert.equal(host.getAttribute("role"), "status");
  assert.equal(host.getAttribute("aria-live"), "polite");
  assert.equal(host.dataset.modalExempt, "", "exempt from the inert background so it is still announced");
});

test("an existing toast region is reused, and the message is text", () => {
  const host = element();
  host.id = "toast-host";
  setup([host]);
  dialogs.notify(`<b>Saved</b>`, "success");
  assert.equal(host.children.length, 1);
  assert.equal(host.children[0].textContent, "<b>Saved</b>");
  assert.equal(host.children[0].innerHTML, "");
  assert.equal(host.children[0].hasAttribute("role"), false, "a success message does not interrupt");
});

test("a failure message is announced assertively", () => {
  const host = element();
  host.id = "toast-host";
  setup([host]);
  dialogs.notify("Could not save", "warning");
  assert.equal(host.children[0].getAttribute("role"), "alert");
});
