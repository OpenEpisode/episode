import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

const moduleUrl = source =>
  "data:text/javascript;base64," + Buffer.from(source).toString("base64");
const source = await readFile(
  new URL("../../src/episode/ui/capture-profiles.js", import.meta.url),
  "utf8",
);

const apiUrl = moduleUrl(`
  export async function api(path) {
    if (globalThis.captureApiError) throw globalThis.captureApiError;
    return globalThis.captureResponses[path];
  }
  export async function apiRequest(path, options) {
    globalThis.captureRequests.push({ path, options });
    if (globalThis.captureRequestError) throw globalThis.captureRequestError;
    if (path === "/capture-profiles/active" && options.method === "PUT") {
      const profile = globalThis.captureResponses["/capture-profiles"].find(item => item.id === options.body.profile_id);
      globalThis.captureResponses["/capture-profiles/active"].profile = { ...profile, active: true };
    }
  }
`);
const componentsUrl = moduleUrl(`
  export function pageHeader(value) { return "<header><h2>" + value.title + "</h2>" + value.actions + "</header>"; }
`);
const dialogsUrl = moduleUrl(`
  export function openDialog(config) { globalThis.captureDialog = config; }
  export function closeDialog() { globalThis.captureDialogClosed = true; }
  export function confirmDialog(config) { globalThis.captureConfirmation = config; }
  export function notify(message, tone) { globalThis.captureNotification = { message, tone }; }
`);
const domUrl = moduleUrl(`
  export function escHtml(value) {
    return String(value ?? "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;").replace(/'/g, "&#039;");
  }
`);
const formatUrl = moduleUrl(`
  export function fmtShort(value) { return String(value ?? ""); }
  export function plural(value, label) { return value + " " + label + (value === 1 ? "" : "s"); }
`);
const viewUrl = moduleUrl(`
  export function showLoading() {}
  export function showError(error) { globalThis.captureError = error; }
  export function showContent(html) { globalThis.captureHtml = html; }
`);
// Load the real shared vocabulary module so the editor cannot drift from the
// classes and presets the API accepts.
const eventFilterSource = await readFile(
  new URL("../../src/episode/ui/event-filter.js", import.meta.url),
  "utf8",
);
const eventFilterModUrl = moduleUrl(eventFilterSource.replace('"./dom.js"', JSON.stringify(domUrl)));

globalThis.window = {};
globalThis.captureActionButtons = [];
globalThis.document = {
  getElementById(id) {
    if (id === "capture-profile-status") return globalThis.captureStatus;
    if (id === "mobile-capture-profile-status") return globalThis.mobileCaptureStatus;
    return null;
  },
  querySelectorAll(selector) {
    return selector === "[data-capture-profile-action]" ? globalThis.captureActionButtons : [];
  },
};
function statusHost(id) {
  return {
    id,
    className: "capture-profile-status hidden",
    innerHTML: "",
    setAttribute(name, value) { this[name] = value; },
  };
}
globalThis.captureStatus = statusHost("capture-profile-status");
globalThis.mobileCaptureStatus = statusHost("mobile-capture-profile-status");
globalThis.captureResponses = {
  "/capture-profiles": [
    { id: "all", name: "All Devices", include_all_devices: true, device_ids: [], builtin: true, active: true, event_filter: [] },
    { id: "night", name: "Night", include_all_devices: false, device_ids: ["front"], builtin: false, active: false, event_filter: ["motion", "heartbeat"] },
  ],
  "/capture-profiles/active": {
    profile: { id: "all", name: "All Devices", include_all_devices: true, device_ids: [], builtin: true, active: true, event_filter: [] },
    recent_changes: [{ previous_profile_id: "night", previous_profile_name: "Night", new_profile_id: "all", new_profile_name: "All Devices", changed_at: "2026-09-09T10:00:00Z", source: "operator" }],
  },
  "/devices?include_disabled=true": [
    { id: "front", name: "Front camera", area_id: "entrance", device_type: "camera", enabled: true },
    { id: "garage", name: "Garage camera", area_id: "garage", device_type: "camera", enabled: true },
  ],
  "/areas?include_disabled=true": [
    { id: "entrance", name: "Entrance" },
    { id: "garage", name: "Garage" },
  ],
};
globalThis.captureRequests = [];
globalThis.captureRequestError = null;
globalThis.captureApiError = null;

const module = await import(moduleUrl(
  source
    .replace('"./api.js"', JSON.stringify(apiUrl))
    .replace('"./components.js"', JSON.stringify(componentsUrl))
    .replace('"./dialogs.js"', JSON.stringify(dialogsUrl))
    .replace('"./dom.js"', JSON.stringify(domUrl))
    .replace('"./event-filter.js"', JSON.stringify(eventFilterModUrl))
    .replace('"./format.js"', JSON.stringify(formatUrl))
    .replace('"./view.js"', JSON.stringify(viewUrl)),
));

test("Capture profiles render active state, immutable All Devices, grouped labels, and history", async () => {
  let createClick;
  globalThis.captureActionButtons = [{
    addEventListener(type, handler) {
      if (type === "click") createClick = handler;
    },
    getAttribute(name) {
      return name === "data-capture-profile-action" ? "create" : null;
    },
  }];
  await module.captureProfiles();

  assert.match(globalThis.captureHtml, /Capture profiles/);
  assert.match(globalThis.captureHtml, /All current and future enabled Devices participate/);
  assert.match(globalThis.captureHtml, /Built-in · cannot edit or delete/);
  assert.match(globalThis.captureHtml, /Night/);
  assert.match(globalThis.captureHtml, /href="#system\/capture-profiles"/);
  assert.match(globalThis.captureHtml, /All Devices/);
  assert.match(globalThis.captureHtml, /Night <span aria-hidden="true">→<\/span> All Devices/);
  assert.match(globalThis.captureHtml, /operator/);
  assert.doesNotMatch(globalThis.captureHtml, /onclick=.*(?:edit|delete).*all/);

  assert.equal(typeof createClick, "function");
  createClick();
  assert.match(globalThis.captureDialog.content, /name="name"/);
  assert.match(globalThis.captureDialog.content, /<legend>Entrance<\/legend>/);
  assert.match(globalThis.captureDialog.content, /for="capture-profile-device-front"/);
  assert.match(globalThis.captureDialog.content, /Leave every box clear for a Disarmed profile/);

  await globalThis.captureDialog.onSubmit(new Map([
    ["name", "Disarmed"],
  ]));
  assert.deepEqual(globalThis.captureRequests.at(-1), {
    path: "/capture-profiles",
    options: { method: "POST", body: { name: "Disarmed", device_ids: [] } },
  });

  globalThis.window.editCaptureProfile("night");
  await globalThis.captureDialog.onSubmit({
    get(name) { return name === "name" ? "Night watch" : null; },
    getAll(name) { return name === "device_id" ? ["front", "garage"] : []; },
  });
  assert.deepEqual(globalThis.captureRequests.at(-1), {
    path: "/capture-profiles/night",
    options: { method: "PUT", body: { name: "Night watch", device_ids: ["front", "garage"] } },
  });

  globalThis.window.deleteCaptureProfile("night");
  await globalThis.captureConfirmation.onConfirm();
  assert.deepEqual(globalThis.captureRequests.at(-1), {
    path: "/capture-profiles/night",
    options: { method: "DELETE" },
  });
});

test("event-class selector renders presets and submits the chosen classes", async () => {
  globalThis.captureRequests = [];
  globalThis.captureResponses["/capture-profiles"].push({
    id: "night-filtered",
    name: "Night filtered",
    include_all_devices: false,
    device_ids: ["front"],
    event_filter: ["heartbeat", "motion"],
    builtin: false,
    active: false,
  });
  await module.captureProfiles();

  // The row states the selector so an operator sees what a profile suppresses
  // before opening it.
  assert.match(globalThis.captureHtml, /Night filtered[\s\S]*· filtering motion, heartbeat/);

  globalThis.window.editCaptureProfile("night-filtered");
  const content = globalThis.captureDialog.content;
  assert.match(content, /name="event_filter"/);
  assert.match(content, /option value="motion-status" selected/);
  assert.match(content, /Filters: Motion, Status/);
  // A profile offers every class, and says what suppressing one does.
  assert.match(content, /value="security"/);
  assert.match(content, /never starts an Episode and never extends one/);

  await globalThis.captureDialog.onSubmit({
    get(name) {
      if (name === "name") return "Night filtered";
      if (name === "event_filter") return "motion-status-audio";
      return null;
    },
    getAll(name) {
      if (name === "device_id") return ["front"];
      return [];
    },
  });
  assert.deepEqual(globalThis.captureRequests.at(-1).options.body, {
    name: "Night filtered",
    device_ids: ["front"],
    // The payload is the canonical sorted form, not the preset's reading order.
    event_filter: ["condition", "heartbeat", "motion"],
  });

  // Custom… submits exactly the ticked classes.
  globalThis.window.editCaptureProfile("night-filtered");
  await globalThis.captureDialog.onSubmit({
    get(name) {
      if (name === "name") return "Night filtered";
      if (name === "event_filter") return "custom";
      return null;
    },
    getAll(name) {
      if (name === "device_id") return ["front"];
      if (name === "event_filter_class") return ["motion", "motion", "heartbeat"];
      return [];
    },
  });
  assert.deepEqual(globalThis.captureRequests.at(-1).options.body.event_filter, [
    "heartbeat",
    "motion",
  ]);

  // An unrecognised value submits nothing rather than a guessed selector.
  globalThis.window.editCaptureProfile("night");
  await globalThis.captureDialog.onSubmit({
    get(name) {
      if (name === "name") return "Night";
      if (name === "event_filter") return "not-a-preset";
      return null;
    },
    getAll(name) {
      return name === "device_id" ? ["front"] : [];
    },
  });
  assert.deepEqual(globalThis.captureRequests.at(-1).options.body, {
    name: "Night",
    device_ids: ["front"],
  });
});

test("Activating a restricted profile requires confirmation and preserves existing recordings", async () => {
  globalThis.captureRequests = [];
  globalThis.captureConfirmation = null;
  globalThis.window.activateCaptureProfile("night");

  assert.equal(globalThis.captureRequests.length, 0);
  assert.match(globalThis.captureConfirmation.title, /Activate Night/);
  assert.match(globalThis.captureConfirmation.message, /Existing recordings continue until their Episode closes/);

  await globalThis.captureConfirmation.onConfirm();
  assert.deepEqual(globalThis.captureRequests[0], {
    path: "/capture-profiles/active",
    options: { method: "PUT", body: { profile_id: "night" } },
  });
  assert.match(globalThis.captureStatus.className, /capture-profile-status-restricted/);
  assert.match(globalThis.captureStatus.innerHTML, /Night/);
  assert.match(globalThis.captureStatus.innerHTML, /Manage/);
  assert.match(globalThis.mobileCaptureStatus.innerHTML, /Night/);

  globalThis.captureConfirmation = null;
  globalThis.window.deleteCaptureProfile("night");
  assert.equal(globalThis.captureConfirmation, null);
  assert.match(globalThis.captureNotification.message, /active Capture profile cannot be deleted/);
});

test("inactive built-in All Devices can be activated but not edited or deleted", async () => {
  let activateClick;
  globalThis.captureActionButtons = [{
    addEventListener(type, handler) {
      if (type === "click") activateClick = handler;
    },
    getAttribute(name) {
      if (name === "data-capture-profile-action") return "activate";
      if (name === "data-profile-id") return "all";
      return null;
    },
  }];
  globalThis.captureRequests = [];
  await module.captureProfiles();

  assert.match(globalThis.captureHtml, /data-capture-profile-action="activate" data-profile-id="all"/);
  assert.doesNotMatch(globalThis.captureHtml, /data-capture-profile-action="(?:edit|delete)" data-profile-id="all"/);
  assert.equal(typeof activateClick, "function");

  activateClick();
  await new Promise(resolve => setTimeout(resolve, 0));
  assert.deepEqual(globalThis.captureRequests[0], {
    path: "/capture-profiles/active",
    options: { method: "PUT", body: { profile_id: "all" } },
  });
});

test("global status distinguishes restricted, All Devices, and unavailable states", async () => {
  globalThis.captureResponses["/capture-profiles/active"].profile = {
    id: "night",
    name: "Night",
    include_all_devices: false,
    device_ids: [],
  };
  await module.refreshCaptureProfileNotice();
  assert.match(globalThis.captureStatus.className, /capture-profile-status-disarmed/);
  assert.match(globalThis.captureStatus.innerHTML, /Night/);
  assert.match(globalThis.captureStatus["aria-label"], /No Devices may start capture/);

  globalThis.captureResponses["/capture-profiles/active"].profile = {
    id: "all",
    name: "All Devices",
    include_all_devices: true,
    device_ids: [],
  };
  await module.refreshCaptureProfileNotice();
  assert.match(globalThis.captureStatus.className, /capture-profile-status-all/);
  assert.doesNotMatch(globalThis.captureStatus.className, /hidden/);
  assert.match(globalThis.captureStatus.innerHTML, /All Devices/);

  globalThis.captureApiError = new Error("profiles unavailable");
  await module.refreshCaptureProfileNotice();
  assert.match(globalThis.captureStatus.className, /capture-profile-status-unavailable/);
  assert.match(globalThis.captureStatus.innerHTML, /Unavailable/);
  globalThis.captureApiError = null;
});

test("profile request errors surface without hiding the rendered UI", async () => {
  const profiles = globalThis.captureResponses["/capture-profiles"];
  const devices = globalThis.captureResponses["/devices?include_disabled=true"];
  const areas = globalThis.captureResponses["/areas?include_disabled=true"];
  globalThis.captureResponses["/capture-profiles"] = [];
  globalThis.captureResponses["/devices?include_disabled=true"] = [];
  globalThis.captureResponses["/areas?include_disabled=true"] = [];
  globalThis.captureResponses["/capture-profiles/active"].profile = {
    id: "all",
    name: "All Devices",
    include_all_devices: true,
    device_ids: [],
  };
  await module.captureProfiles();
  assert.match(globalThis.captureHtml, /No Capture profiles yet/);
  assert.match(globalThis.captureHtml, /built-in All Devices/);
  globalThis.captureResponses["/capture-profiles"] = profiles;
  globalThis.captureResponses["/devices?include_disabled=true"] = devices;
  globalThis.captureResponses["/areas?include_disabled=true"] = areas;

  globalThis.captureApiError = new Error("profiles unavailable");
  await module.captureProfiles();
  assert.match(String(globalThis.captureError), /profiles unavailable/);
  globalThis.captureApiError = null;
});

test("Capture profile edit round trip keeps raw text: shown once, saved without entities", async () => {
  const poison = `Tom & <img src=x onerror="window.__pwned=1"> "q" 'a'`;
  const decode = text => text.replaceAll("&lt;", "<").replaceAll("&gt;", ">")
    .replaceAll("&quot;", '"').replaceAll("&#039;", "'").replaceAll("&amp;", "&");
  const devices = [{ id: "front", name: poison, area_id: "entrance", device_type: "camera", enabled: true }];
  const areas = [{ id: "entrance", name: poison }];
  module.openCaptureProfileEditor(
    { id: "hostile", name: poison, builtin: false, device_ids: ["front"], event_filter: [] },
    devices,
    areas,
  );
  const { content, onSubmit } = globalThis.captureDialog;
  assert.doesNotMatch(content, /<img src=x/i, "no injected element in the editor");
  assert.doesNotMatch(content, /"\s*onerror=/i, "no injected attribute in the editor");
  const shown = decode(content.match(/name="name"[^>]*value="([^"]*)"/)[1]);
  assert.equal(shown, poison, "the form field decodes once to the original name");

  await onSubmit({
    get: key => ({ name: shown }[key] ?? null),
    getAll: key => (key === "device_id" ? ["front"] : []),
  });
  const { options } = globalThis.captureRequests.at(-1);
  assert.equal(options.body.name, poison, "the saved name has no rendering entities");
});

const POISON = `"><img src=x onerror=alert(1)> & 'q'`;

test("Capture profiles page and sidebar notice escape hostile API text exactly once", async () => {
  const poisonText = (value, key = "") => {
    if (typeof value === "string") return /(_at|time)$/.test(key) ? value : value + POISON;
    if (Array.isArray(value)) return value.map(item => poisonText(item, key));
    if (value && typeof value === "object") {
      return Object.fromEntries(Object.entries(value).map(([name, item]) => [name, poisonText(item, name)]));
    }
    return value;
  };
  const saved = globalThis.captureResponses;
  globalThis.captureResponses = poisonText(structuredClone(saved));
  try {
    globalThis.captureHtml = "";
    await module.captureProfiles();
    const page = globalThis.captureHtml;
    await module.refreshCaptureProfileNotice();
    const notice = globalThis.captureStatus.innerHTML; // title/aria-label are DOM property sets, not markup
    for (const [name, html] of [["page", page], ["notice", notice]]) {
      assert.ok(html.length > 50, `${name} rendered`);
      assert.doesNotMatch(html, /<img src=x/i, `${name}: no injected element`);
      assert.doesNotMatch(html.replace(/\sonerror="[^"]*"/g, ""), /"\s*onerror=/i, `${name}: no injected attribute`);
      assert.doesNotMatch(html, /&amp;(?:amp|lt|gt|quot|#039|#39);/i, `${name}: nothing double-escaped`);
    }
    assert.match(page, /&lt;img src=x/i, "the hostile profile text is shown, escaped");
  } finally {
    globalThis.captureResponses = saved;
  }
});

test("Capture profile rows escape the plain-text filter note, and the notice sets raw text properties", async () => {
  const saved = globalThis.captureResponses;
  const profile = (id, extra = {}) => ({ id, name: "Night", include_all_devices: false, device_ids: ["front"],
    builtin: false, active: false, event_filter: [POISON, "motion"], ...extra });
  globalThis.captureResponses = {
    ...saved,
    "/capture-profiles": [saved["/capture-profiles"][0], profile("night")],
    "/capture-profiles/active": { profile: profile("night", { name: POISON, active: true }), recent_changes: [] },
  };
  try {
    globalThis.captureHtml = "";
    await module.captureProfiles();
    const page = globalThis.captureHtml;
    assert.match(page, /&lt;img src=x/i, "the hostile filter class is shown, escaped, in the profile row");
    assert.doesNotMatch(page, /<img src=x/i, "no injected element");
    assert.doesNotMatch(page, /&amp;(?:amp|lt|gt|quot|#039|#39);/i, "nothing double-escaped");

    await module.refreshCaptureProfileNotice();
    const host = globalThis.captureStatus;
    assert.ok(host.title.includes(POISON), "title carries the raw text (a DOM property, not markup)");
    assert.ok(String(host["aria-label"]).includes(POISON), "aria-label carries the raw text");
    assert.doesNotMatch(host.title, /&(?:amp|lt|gt|quot|#039|#39);/, "title is not entity-escaped");
    assert.doesNotMatch(host.innerHTML, /<img src=x/i, "the markup copy is escaped");
  } finally {
    globalThis.captureResponses = saved;
  }
});
