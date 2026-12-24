import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

// EPI-18: the off-canvas navigation sheet.
const uiFile = name => readFile(new URL("../../src/episode/ui/" + name, import.meta.url), "utf8");
const toUrl = source => "data:text/javascript;base64," + Buffer.from(source).toString("base64");
const modalUrl = toUrl(await uiFile("modal.js"));
const { createMobileNav } = await import(toUrl((await uiFile("mobile-nav.js")).replace('"./modal.js"', JSON.stringify(modalUrl))));

function classList() {
  const set = new Set();
  return { toggle: (name, on) => (on ?? !set.has(name) ? set.add(name) : set.delete(name)), contains: name => set.has(name), has: name => set.has(name) };
}
function attrs(extra = {}) {
  const map = new Map();
  return { setAttribute: (k, v) => map.set(k, String(v)), getAttribute: k => (map.has(k) ? map.get(k) : null), removeAttribute: k => map.delete(k), hasAttribute: k => map.has(k), ...extra };
}

function setup({ matches = true } = {}) {
  const link = { name: "first-link", focus() { globalThis.document.activeElement = this; } };
  const sidebar = { ...attrs(), classList: classList(), querySelector: () => link };
  const overlay = { ...attrs(), classList: classList() };
  overlay.classList.toggle("hidden", true);
  const toggle = { ...attrs(), name: "toggle", focus() { globalThis.document.activeElement = this; } };
  let changeHandler = null;
  const mediaQuery = { matches, addEventListener: (_type, fn) => { changeHandler = fn; } };
  globalThis.document = { body: { style: {}, classList: classList(), children: [] }, activeElement: null };
  const calls = [];
  const activate = (root, options) => { calls.push({ root, options }); return () => calls.push("deactivated"); };
  const nav = createMobileNav({ sidebar, overlay, toggle, mediaQuery, activate });
  return { nav, sidebar, overlay, toggle, link, mediaQuery, calls, change: () => changeHandler() };
}

test("closed on a narrow screen: the toggle reports collapsed and the sheet is out of the Tab order", () => {
  const { sidebar, toggle, overlay } = setup();
  assert.equal(toggle.getAttribute("aria-expanded"), "false");
  assert.equal(toggle.getAttribute("aria-label"), "Open navigation");
  assert.equal(sidebar.hasAttribute("inert"), true, "off-screen links are not focusable");
  assert.equal(sidebar.getAttribute("aria-hidden"), "true");
  assert.equal(overlay.classList.contains("hidden"), true);
});

test("on a wide screen the sidebar is an ordinary, reachable sidebar", () => {
  const { sidebar, nav } = setup({ matches: false });
  assert.equal(sidebar.hasAttribute("inert"), false);
  nav.toggle();
  assert.equal(nav.isOpen(), false, "the sheet never opens on a wide screen");
});

test("opening exposes the state, joins the modal contract and focuses the navigation", () => {
  const { nav, sidebar, toggle, overlay, link, calls } = setup();
  nav.toggle();
  assert.equal(toggle.getAttribute("aria-expanded"), "true");
  assert.equal(toggle.getAttribute("aria-label"), "Close navigation");
  assert.equal(sidebar.classList.contains("open"), true);
  assert.equal(overlay.classList.contains("hidden"), false);
  assert.equal(sidebar.hasAttribute("inert"), false, "the open sheet is live");
  assert.equal(calls[0].root, sidebar);
  assert.equal(calls[0].options.initialFocus, link, "focus goes into the navigation");
  assert.equal(globalThis.document.body.style.overflow, "hidden");
});

test("closing (Escape, overlay or button) collapses, re-inerts the sheet and returns focus to the toggle", () => {
  const { nav, sidebar, toggle, calls } = setup();
  nav.toggle();
  calls[0].options.onEscape();
  assert.equal(nav.isOpen(), false);
  assert.equal(toggle.getAttribute("aria-expanded"), "false");
  assert.equal(toggle.getAttribute("aria-label"), "Open navigation");
  assert.equal(sidebar.hasAttribute("inert"), true);
  assert.equal(globalThis.document.activeElement, toggle, "focus is back on the button that opened it");
  assert.ok(calls.includes("deactivated"), "the modal contract is released");
  assert.equal(globalThis.document.body.style.overflow, "");
  nav.toggle();
  nav.toggle();
  assert.equal(nav.isOpen(), false, "toggle opens and closes repeatedly");
});

test("growing past the breakpoint closes the sheet and makes the sidebar a normal sidebar", () => {
  const { nav, sidebar, mediaQuery, change } = setup();
  nav.toggle();
  mediaQuery.matches = false;
  change();
  assert.equal(nav.isOpen(), false);
  assert.equal(sidebar.hasAttribute("inert"), false);
  assert.equal(sidebar.hasAttribute("aria-hidden"), false);
  mediaQuery.matches = true;
  change();
  assert.equal(sidebar.hasAttribute("inert"), true, "narrowing again hides the sheet from the Tab order");
});
