import assert from "node:assert/strict";
import test from "node:test";
import { loadUi } from "./_load-ui.mjs";

// EPI-20: hostile-data tests for the views that render API values but have no
// dedicated test file of their own. Each view is loaded with its real import
// graph; only api.js and view.js are replaced.
const POISON = `"><img src=x onerror=alert(1)> & 'q'`;
const assertInert = (html, label = "") => {
  assert.ok(String(html).length > 0, `${label} rendered`);
  assert.doesNotMatch(html, /<img src=x/i, `${label} no injected element`);
  assert.doesNotMatch(String(html).replace(/\sonerror="[^"]*"/g, ""), /"\s*onerror=/i, `${label} no injected attribute`);
  assert.doesNotMatch(html, /&amp;(?:amp|lt|gt|quot|#039|#39);/i, `${label} nothing double-escaped`);
};

function makeElement() {
  const children = new Map();
  return {
    innerHTML: "", textContent: "", className: "", hidden: false, disabled: false, href: "", src: "", id: "", dataset: {},
    classList: { add() {}, remove() {}, toggle() {}, contains() { return false; } },
    setAttribute() {}, addEventListener() {}, appendChild() {}, remove() {}, pause() {}, focus() {},
    querySelectorAll() { return []; },
    querySelector(selector) {
      if (!children.has(selector)) children.set(selector, makeElement());
      return children.get(selector);
    },
  };
}
const registry = new Map();
const body = makeElement();
body.appendChild = element => { if (element.id) registry.set(element.id, element); };
globalThis.document = {
  addEventListener() {}, body, createElement: () => makeElement(),
  getElementById: id => registry.get(id) ?? null, querySelector: () => null, querySelectorAll: () => [],
};
globalThis.window = { setInterval() { return 0; }, setTimeout() { return 0; }, clearInterval() {}, clearTimeout() {}, addEventListener() {} };
globalThis.setTimeout = () => 0;

const apiStub = `
  export const API = "/api/v1";
  export async function api(path) { return globalThis.viewResponses(path); }
  export async function apiAll(path) { return globalThis.viewResponses(path) ?? []; }
  export async function apiRequest() { return null; }
  export async function apiBlob() { return new Blob([]); }
`;
const viewStub = `
  export function showLoading() {}
  export function showError(error) { globalThis.viewError = error; }
  export function showContent(html) { globalThis.viewHtml = html; }
  export function toggleCollapse() {}
`;
globalThis.viewResponses = () => [];

test("event-filter controls escape hostile selections and names exactly once", async () => {
  const filter = await loadUi("event-filter.js");
  for (const level of ["profile", "device"]) {
    assertInert(filter.eventClassCheckboxes("event_filter", [POISON, "motion"], level), `checkboxes(${level})`);
    const select = filter.eventFilterSelect("event_filter", [POISON, "motion"], level);
    assertInert(select, `select(${level})`);
    assert.match(select, /&lt;img src=x/i, `select(${level}) shows the hostile class as escaped text`);
    // The summary and note helpers return plain text; every caller escapes them
    // (the controls above embed the summary) or assigns them with textContent.
    assert.equal(typeof filter.eventFilterSummary([POISON, "motion"]), "string");
    assert.equal(typeof filter.eventFilterNote([POISON]), "string");
  }
  assertInert(filter.deviceEventFilterSelect("event_filter", [POISON, "security"], { profileName: POISON }), "device select");
  // describeDeviceEventFilter returns plain text (its caller applies escHtml); the badge is constant markup.
  assert.equal(typeof filter.describeDeviceEventFilter([POISON, "motion"], POISON), "string");
  assertInert(filter.deviceEventFilterBadge([POISON, "security"]), "badge");
});

test("dialogs escape a hostile title, subtitle, labels and confirmation message exactly once", async () => {
  const dialogs = await loadUi("dialogs.js");
  const overlay = dialogs.openDialog({ title: POISON, subtitle: POISON, submitLabel: POISON, content: "<p>safe</p>", onSubmit() {} });
  assertInert(overlay.innerHTML, "openDialog");
  dialogs.closeDialog();
  const confirm = dialogs.confirmDialog({ title: POISON, message: POISON, confirmLabel: POISON, onConfirm() {} });
  assertInert(confirm.innerHTML, "confirmDialog");
  assert.match(confirm.innerHTML, /&lt;img src=x/i, "the hostile message is shown, escaped");
  dialogs.closeDialog();
  dialogs.notify(POISON, "warning");
  const toast = registry.get("toast-host");
  assert.ok(toast === undefined || toast.innerHTML === "", "toast text is set with textContent, never as markup");
});

test("sidebar status, alerts and recent Episodes escape hostile values exactly once", async () => {
  const sidebar = await loadUi("sidebar.js", { "api.js": apiStub });
  assertInert(sidebar.sidebarStatusView({ state: POISON, active_recordings: POISON, version: POISON }), "status");
  assertInert(sidebar.sidebarStatusView({ state: "degraded", active_recordings: 2 }), "status degraded");
  assertInert(sidebar.sidebarAlertsView([
    { id: POISON, severity: POISON, code: POISON, title: POISON, message: POISON, device_id: POISON, episode_id: POISON },
  ]), "alerts");
  assertInert(sidebar.recentEpisodesView([{ id: POISON, state: POISON, primary_area_id: POISON }]), "recent");
});

test("retention policy banner escapes a hostile policy exactly once", async () => {
  const host = makeElement();
  host.id = "policy-banner";
  registry.set("policy-banner", host);
  globalThis.viewResponses = () => ({ policy_state: `unconfirmed${POISON}`, retention_days: `30${POISON}`, enabled: true });
  const retention = await loadUi("retention-policy.js", { "api.js": apiStub });
  await retention.refreshRetentionPolicy();
  assertInert(host.innerHTML, "banner");
  globalThis.viewResponses = () => ({ policy_state: "disabled", retention_days: POISON, enabled: false });
  await retention.refreshRetentionPolicy();
  assertInert(host.innerHTML, "disabled banner");
  registry.delete("policy-banner");
});

test("onboarding escapes hostile API data exactly once", async () => {
  globalThis.viewHtml = "";
  globalThis.viewError = null;
  const poisonDeep = value => {
    if (typeof value === "string") return value + POISON;
    if (Array.isArray(value)) return value.map(poisonDeep);
    if (value && typeof value === "object") return Object.fromEntries(Object.entries(value).map(([k, v]) => [k, poisonDeep(v)]));
    return value;
  };
  globalThis.viewResponses = path => {
    const route = path.split("?")[0];
    if (route === "/areas") return [poisonDeep({ id: "a", name: "Yard", enabled: true })];
    if (route === "/devices") return [poisonDeep({ id: "d", name: "Cam", enabled: true, setup_state: "ready", state: "healthy" })];
    if (route === "/status") return poisonDeep({ state: "healthy", integrations: { healthy: 1, total: 1 }, services: {} });
    if (route === "/settings/retention") return { enabled: true, retention_days: `30${POISON}`, policy_state: "unconfirmed" };
    return [];
  };
  const onboarding = await loadUi("onboarding.js", { "api.js": apiStub, "view.js": viewStub });
  await onboarding.welcome();
  assert.equal(globalThis.viewError, null, `welcome did not fail (${globalThis.viewError?.message ?? ""})`);
  assertInert(globalThis.viewHtml, "welcome (unconfirmed retention)");

  // The confirmed-and-enabled branch prints the retention days in different text.
  const previous = globalThis.viewResponses;
  globalThis.viewResponses = path => path.split("?")[0] === "/settings/retention"
    ? { enabled: true, retention_days: `30${POISON}`, policy_state: "configured", confirmed_at: "2026-09-13T22:53:06Z" }
    : previous(path);
  globalThis.viewHtml = "";
  await onboarding.welcome();
  assertInert(globalThis.viewHtml, "welcome (confirmed retention)");
  assert.match(globalThis.viewHtml, /Automatic deletion is enabled after NaN days/, "the confirmed branch rendered");
});

test("delivery viewer shows a hostile text payload and metadata as text exactly once", async () => {
  const viewerModule = await loadUi("delivery-viewer.js");
  const originalFetch = globalThis.fetch;
  globalThis.fetch = async () => new Response(`{"note":"${POISON.replaceAll('"', '\\"')}"} <script>alert(1)</script>`, {
    status: 200, headers: { "Content-Type": "text/plain" },
  });
  try {
    viewerModule.openDeliveryViewer([{
      id: `r${POISON}`, source: POISON, transport: POISON, status: POISON, has_artifact: true,
      received_at: "2026-08-10T12:09:11Z", media_type: "text/plain", artifact_url: `/api/v1/receipts/r/artifact?x=${POISON}`,
    }], 0);
    await new Promise(resolve => setImmediate(resolve));
    await new Promise(resolve => setImmediate(resolve));
    const viewer = registry.get("delivery-viewer");
    const content = viewer.querySelector("#delivery-viewer-content").innerHTML;
    const facts = viewer.querySelector("#delivery-viewer-facts").innerHTML;
    assertInert(facts, "facts");
    assert.doesNotMatch(content, /<script/i, "payload text is never markup");
    assertInert(content, "content");
    assert.match(content, /&lt;script&gt;/, "the payload is shown as escaped text");
    const download = viewer.querySelector("#delivery-viewer-download");
    assert.doesNotMatch(download.href, /javascript:/i);
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("toast text is a textContent assignment of the raw message, never markup", async () => {
  const dialogs = await loadUi("dialogs.js");
  dialogs.notify("first", "success"); // creates the toast host
  const host = registry.get("toast-host");
  const toasts = [];
  host.appendChild = element => toasts.push(element);
  dialogs.notify(POISON, POISON);
  assert.equal(toasts.length, 1);
  assert.equal(toasts[0].textContent, POISON, "raw text, neither escaped nor double-escaped");
  assert.equal(toasts[0].innerHTML, "", "never assigned through innerHTML");
});

test("delivery viewer title, subtitle and counter are textContent of raw values", async () => {
  const viewerModule = await loadUi("delivery-viewer.js");
  const originalFetch = globalThis.fetch;
  globalThis.fetch = async () => new Response("plain", { status: 200, headers: { "Content-Type": "text/plain" } });
  try {
    registry.delete("delivery-viewer");
    viewerModule.openDeliveryViewer([{
      id: "r1", source: POISON, transport: POISON, status: "accepted", has_artifact: true,
      received_at: "2026-08-10T12:09:11Z", media_type: "text/plain",
    }], 0);
    await new Promise(resolve => setImmediate(resolve));
    const viewer = registry.get("delivery-viewer");
    const title = viewer.querySelector("#delivery-viewer-title");
    assert.equal(title.textContent, POISON, "title is the raw source text");
    assert.equal(title.innerHTML, "", "title is never assigned as markup");
    const subtitle = viewer.querySelector("#delivery-viewer-subtitle");
    assert.ok(subtitle.textContent.includes("transport"), "subtitle is set as text");
    assert.equal(subtitle.innerHTML, "");
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("constant-only markup stays constant whatever the input is", async () => {
  const sidebar = await loadUi("sidebar.js", { "api.js": apiStub });
  const unknown = sidebar.sidebarStatusView({ state: POISON });
  assert.match(unknown, /Status unknown/, "an unrecognised state falls back to the fixed label");
  assert.doesNotMatch(unknown, /img|onerror|alert/i, "nothing from the input reaches the markup");
  const healthy = sidebar.sidebarStatusView({ state: "healthy" });
  assert.match(healthy, /All systems operational/);

  const filter = await loadUi("event-filter.js");
  const labelled = [
    ...Object.values(filter.EVENT_CLASS_LABELS),
    ...filter.EVENT_CLASSES,
    ...filter.PROFILE_EVENT_FILTER_PRESETS.flatMap(preset => [preset.id, preset.label ?? "", preset.description ?? ""]),
    filter.FILTER_EFFECT_NOTE, filter.FILTER_FIELDSET_NOTE,
  ].filter(value => typeof value === "string");
  assert.ok(labelled.length > 10, "the vocabulary was collected");
  for (const value of labelled) assert.doesNotMatch(value, /[<>"]/, `vocabulary text has no markup characters: ${value}`);
});

test("view helpers show an error as text and place content only through the caller's markup", async () => {
  const elements = new Map();
  const element = () => ({ innerHTML: "", textContent: "", classList: { add() {}, remove() {} } });
  for (const selector of ["#view-loading", "#view-error", "#view-content"]) elements.set(selector, element());
  const original = globalThis.document.querySelector;
  globalThis.document.querySelector = selector => elements.get(selector) ?? null;
  try {
    const view = await loadUi("view.js");
    view.showError(POISON);
    const error = elements.get("#view-error");
    assert.equal(error.textContent, POISON, "the error message is the raw text");
    assert.equal(error.innerHTML, "", "the error is never assigned as markup");
    view.showLoading();
    assert.equal(elements.get("#view-content").innerHTML, "", "loading clears the content");
  } finally {
    globalThis.document.querySelector = original;
  }
});
