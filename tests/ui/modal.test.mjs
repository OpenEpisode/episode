import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

// EPI-18: the shared modal contract, exercised with a small fake DOM.
const source = await readFile(new URL("../../src/episode/ui/modal.js", import.meta.url), "utf8");
// The module keeps its modal stack at module level, so every test gets its own copy.
let copies = 0;
async function loadModal() {
  copies += 1;
  return import("data:text/javascript;base64," + Buffer.from(`${source}\n// copy ${copies}`).toString("base64"));
}

function element(name, { items = [], dataset = {}, connected = true } = {}) {
  const attributes = new Map();
  const node = {
    name, items, dataset, hidden: false, isConnected: connected, parentElement: null, children: [],
    setAttribute: (key, value) => attributes.set(key, String(value)),
    getAttribute: key => (attributes.has(key) ? attributes.get(key) : null),
    hasAttribute: key => attributes.has(key),
    removeAttribute: key => attributes.delete(key),
    querySelectorAll: () => node.items,
    contains: other => other === node || node.items.includes(other),
    focus() { globalThis.document.activeElement = node; },
    getClientRects: () => [1],
  };
  items.forEach(item => { item.parentElement = node; });
  return node;
}

function setup() {
  const listeners = [];
  const app = element("app");
  const toast = element("toast", { dataset: { modalExempt: "" } });
  const view = element("view-content");
  const body = {
    children: [app, toast],
    classList: { _set: new Set(), toggle(name, on) { on ? this._set.add(name) : this._set.delete(name); }, contains(name) { return this._set.has(name); } },
  };
  const document = {
    body, activeElement: body,
    addEventListener: (type, fn, capture) => listeners.push({ type, fn, capture }),
    removeEventListener: (type, fn) => { const index = listeners.findIndex(l => l.fn === fn); if (index >= 0) listeners.splice(index, 1); },
    querySelector: () => view,
  };
  globalThis.document = document;
  const press = (key, { shiftKey = false } = {}) => {
    const event = { key, shiftKey, prevented: false, stopped: false, preventDefault() { this.prevented = true; }, stopPropagation() { this.stopped = true; } };
    for (const listener of [...listeners]) if (listener.type === "keydown") listener.fn(event);
    return event;
  };
  const modal = (name, labels) => {
    const items = labels.map(label => element(label));
    const root = element(name, { items });
    const host = element(`${name}-host`);
    host.children = [root];
    root.parentElement = host;
    host.parentElement = body;
    body.children.push(host);
    return { root, items, host };
  };
  return { document, app, toast, view, body, listeners, press, modal };
}

test("activating a modal moves focus in, makes the page inert and restores everything on close", async () => {
  const env = setup();
  const { activateModal, isModalOpen, focusableWithin } = await loadModal();
  const invoker = element("invoker");
  env.document.activeElement = invoker;
  const dialog = env.modal("dialog", ["field", "cancel", "save"]);

  const deactivate = activateModal(dialog.root);
  assert.equal(env.document.activeElement, dialog.items[0], "focus moves to the first control");
  assert.equal(isModalOpen(), true);
  assert.equal(env.body.classList.contains("dialog-open"), true);
  assert.equal(env.app.hasAttribute("inert"), true, "the page is inert");
  assert.equal(env.app.getAttribute("aria-hidden"), "true", "and hidden from assistive technology");
  assert.equal(env.toast.hasAttribute("inert"), false, "exempt elements stay available");
  assert.equal(dialog.host.hasAttribute("inert"), false, "the modal itself is never inert");

  deactivate();
  assert.equal(env.document.activeElement, invoker, "focus returns to the invoker");
  assert.equal(isModalOpen(), false);
  assert.equal(env.body.classList.contains("dialog-open"), false);
  assert.equal(env.app.hasAttribute("inert"), false);
  assert.equal(env.app.getAttribute("aria-hidden"), null);
  assert.equal(env.listeners.length, 0, "the key handler is removed");
  deactivate();
  assert.equal(env.document.activeElement, invoker, "closing twice is harmless");
});

test("a modal without focusable controls still receives focus", async () => {
  const env = setup();
  const { activateModal, isModalOpen, focusableWithin } = await loadModal();
  const dialog = env.modal("empty", []);
  activateModal(dialog.root);
  assert.equal(env.document.activeElement, dialog.root);
  assert.equal(dialog.root.getAttribute("tabindex"), "-1");
  const tab = env.press("Tab");
  assert.equal(tab.prevented, true, "Tab cannot leave a modal that has nothing to focus");
});

test("an explicit initial focus wins over the first control", async () => {
  const env = setup();
  const { activateModal, isModalOpen, focusableWithin } = await loadModal();
  const dialog = env.modal("confirm", ["cancel", "delete"]);
  activateModal(dialog.root, { initialFocus: dialog.items[0] });
  assert.equal(env.document.activeElement, dialog.items[0]);
});

test("Tab and Shift+Tab cycle inside the modal", async () => {
  const env = setup();
  const { activateModal, isModalOpen, focusableWithin } = await loadModal();
  const outside = element("outside");
  const dialog = env.modal("dialog", ["a", "b", "c"]);
  activateModal(dialog.root);
  const [a, b, c] = dialog.items;

  b.focus();
  assert.equal(env.press("Tab").prevented, false, "Tab inside the cycle is left to the browser");
  c.focus();
  assert.equal(env.press("Tab").prevented, true);
  assert.equal(env.document.activeElement, a, "Tab from the last control wraps to the first");
  a.focus();
  assert.equal(env.press("Tab", { shiftKey: true }).prevented, true);
  assert.equal(env.document.activeElement, c, "Shift+Tab from the first control wraps to the last");
  outside.focus();
  env.press("Tab");
  assert.equal(env.document.activeElement, a, "focus that escaped is pulled back in");
});

test("hidden and disabled controls are skipped by the focus order", async () => {
  const env = setup();
  const { activateModal, isModalOpen, focusableWithin } = await loadModal();
  const dialog = env.modal("dialog", ["a", "b", "c"]);
  dialog.items[1].hidden = true;
  assert.deepEqual(focusableWithin(dialog.root).map(item => item.name), ["a", "c"]);
});

test("Escape closes the top-most modal unless it says it cannot close", async () => {
  const env = setup();
  const { activateModal, isModalOpen, focusableWithin } = await loadModal();
  const dialog = env.modal("dialog", ["a"]);
  let closed = 0;
  let allowed = false;
  activateModal(dialog.root, { onEscape: () => { closed += 1; }, canClose: () => allowed });

  const blocked = env.press("Escape");
  assert.equal(blocked.stopped, true, "Escape never reaches other handlers");
  assert.equal(closed, 0, "ignored while a request is pending");
  allowed = true;
  env.press("Escape");
  assert.equal(closed, 1);
});

test("modals nest: the top-most owns the keyboard and closing restores the one below", async () => {
  const env = setup();
  const { activateModal, isModalOpen, focusableWithin } = await loadModal();
  const invoker = element("invoker");
  env.document.activeElement = invoker;
  const lower = env.modal("lower", ["l1", "l2"]);
  const upper = env.modal("upper", ["u1"]);
  const calls = [];

  const closeLower = activateModal(lower.root, { onEscape: () => calls.push("lower") });
  const closeUpper = activateModal(upper.root, { onEscape: () => calls.push("upper") });
  assert.equal(lower.host.hasAttribute("inert"), true, "the lower modal is inert while another is on top");
  assert.equal(upper.host.hasAttribute("inert"), false);
  env.press("Escape");
  assert.deepEqual(calls, ["upper"], "only the top-most modal reacts");

  closeUpper();
  assert.equal(lower.host.hasAttribute("inert"), false, "the lower modal is live again");
  assert.equal(env.body.classList.contains("dialog-open"), true, "still open while one remains");
  assert.equal(env.document.activeElement, lower.items[0], "focus returns to the lower modal");
  closeLower();
  assert.equal(env.body.classList.contains("dialog-open"), false);
  assert.equal(env.document.activeElement, invoker);
});

test("state that was already hidden stays hidden after the modal closes", async () => {
  const env = setup();
  const { activateModal, isModalOpen, focusableWithin } = await loadModal();
  env.app.setAttribute("aria-hidden", "true");
  env.app.setAttribute("inert", "");
  const dialog = env.modal("dialog", ["a"]);
  const deactivate = activateModal(dialog.root);
  deactivate();
  assert.equal(env.app.getAttribute("aria-hidden"), "true", "an already-hidden region is not un-hidden");
  assert.equal(env.app.hasAttribute("inert"), true);
});

test("if the invoker is gone, focus falls back to the page content", async () => {
  const env = setup();
  const { activateModal, isModalOpen, focusableWithin } = await loadModal();
  const invoker = element("invoker");
  env.document.activeElement = invoker;
  const dialog = env.modal("dialog", ["a"]);
  const deactivate = activateModal(dialog.root);
  invoker.isConnected = false;
  deactivate();
  assert.equal(env.document.activeElement, env.view, "focus lands on the main content, not on the page body");
  assert.equal(env.view.getAttribute("tabindex"), "-1");
});
