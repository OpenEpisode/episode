import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import { realDomUrl } from "./_real-dom.mjs";

const moduleUrl = source =>
  "data:text/javascript;base64," + Buffer.from(source).toString("base64");
const source = await readFile(
  new URL("../../src/episode/ui/inventory-pages.js", import.meta.url),
  "utf8",
);

const apiUrl = moduleUrl(`
  export const API = "/api/v1";
  export async function api(path) { return globalThis.systemResponses[path]; }
  export async function apiRequest(path, options) {
    if (globalThis.systemRequestError) throw globalThis.systemRequestError;
    globalThis.systemRequests.push({ path, options });
  }
`);
const componentsUrl = moduleUrl(`
  export function detailMetric() { return ""; }
  export function eventSourceBadges() { return ""; }
  export function pageHeader(value) { return "<header><h2>" + value.title + "</h2></header>"; }
  export function sectionHeading() { return ""; }
`);
const dialogsUrl = moduleUrl(`
  export function confirmDialog(options) { globalThis.systemConfirmation = options; }
  export function closeDialog() { globalThis.systemDialogCloses += 1; }
  export function notify(message) { globalThis.systemNotification = message; }
`);
const domUrl = realDomUrl;
const formatUrl = moduleUrl(`
  export function fmtBytes(value) { return String(value ?? 0); }
  export function fmtShort(value) { return String(value ?? ""); }
  export function plural(value, label) { return value + " " + label; }
  export function titleCase(value) {
    return String(value ?? "").split("_")
      .map(part => part ? part[0].toUpperCase() + part.slice(1) : part)
      .join(" ");
  }
`);
const timelineUrl = moduleUrl(`export function eventTitle() { return "Event"; }`);
// Loaded for real, so the inventory pages' Device filter column is exercised by
// the same harness that renders those pages.
const eventFilterSource = await readFile(
  new URL("../../src/episode/ui/event-filter.js", import.meta.url),
  "utf8",
);
const eventFilterUrl = moduleUrl(
  eventFilterSource.replace('"./dom.js"', JSON.stringify(realDomUrl)),
);
const inventoryUrl = moduleUrl(`
  export function confirmAreaDelete() {}
  export function confirmDeviceDelete() {}
  export function openAreaEditor() {}
  export function openDeviceEditor() {}
`);
const retentionPolicyUrl = moduleUrl(`
  export async function refreshRetentionPolicy() { globalThis.policyRefreshes += 1; }
`);
const viewUrl = moduleUrl(`
  export function showContent(html) { globalThis.systemHtml = html; }
  export function showError(error) { throw new Error(error); }
  export function showLoading() {}
`);

globalThis.window = { location: { origin: "https://episode.example:8989" } };
globalThis.FormData = class {
  constructor(form) { this.form = form; }
  get(name) { return this.form[name]; }
};
globalThis.systemRequests = [];
globalThis.systemRequestError = null;
globalThis.policyRefreshes = 0;
globalThis.systemDialogCloses = 0;
globalThis.systemResponses = {
  "/diagnostics": {
    status: {
      version: "0.1.0-beta.3",
      state: "healthy",
      active_recordings: 0,
      integrations: { healthy: 0, total: 0 },
    },
    services: [{
      id: "recorder",
      name: "Recorder",
      state: "degraded",
      summary: "1 active recording",
      metrics: {
        completed_recordings: 8,
        reconnects: 2,
        incomplete_recordings: 1,
        failures: 0,
      },
    }],
    integrations: [],
    recordings: [{
      evidence_id: "evidence-one",
      episode_id: "episode-one",
      device_id: "front-camera",
      started_at: "2026-08-28T12:00:00Z",
      state: "reconnecting",
      ready: true,
      fragment_count: 12,
      last_fragment_at: "2026-08-28T12:01:00Z",
      reconnect_count: 1,
      last_exit_code: 1,
      last_error: "FFmpeg exited with code 1; reconnecting",
    }],
    recording_issues: [{
      evidence_id: "incomplete-one",
      episode_id: "episode-old",
      device_id: "garage-camera",
      timestamp: "2026-08-27T12:00:00Z",
      reason: "retry_limit_exceeded",
    }],
    storage: { data_bytes: 0, filesystem_free_bytes: 1000 },
  },
  "/settings/retention": {
    enabled: true,
    retention_days: 30,
    policy_state: "unconfirmed",
    confirmed_at: null,
    notice: "Retention requirements vary by jurisdiction and use case.",
  },
  "/settings/episode": {
    quiescent_grace_seconds: 5,
    default_quiescent_grace_seconds: 5,
    min_quiescent_grace_seconds: 0,
    max_quiescent_grace_seconds: 60,
    notice: "Brief continuation window after the activity deadline.",
  },
  "/settings/installation": { external_url: "" },
};

const module = await import(moduleUrl(
  source
    .replace('"./api.js"', JSON.stringify(apiUrl))
    .replace('"./components.js"', JSON.stringify(componentsUrl))
    .replace('"./dialogs.js"', JSON.stringify(dialogsUrl))
    .replace('"./dom.js"', JSON.stringify(domUrl))
    .replace('"./event-filter.js"', JSON.stringify(eventFilterUrl))
    .replace('"./format.js"', JSON.stringify(formatUrl))
    .replace('"./timeline.js"', JSON.stringify(timelineUrl))
    .replace('"./inventory.js"', JSON.stringify(inventoryUrl))
    .replace('"./retention-policy.js"', JSON.stringify(retentionPolicyUrl))
    .replace('"./view.js"', JSON.stringify(viewUrl)),
));

test("System separates overview, recording, and storage concerns", async () => {
  await module.systemStatus();

  assert.match(globalThis.systemHtml, /System sections/);
  assert.match(globalThis.systemHtml, /href="#system\/recordings"/);
  assert.match(globalThis.systemHtml, /href="#system\/integrations"/);
  assert.match(globalThis.systemHtml, /href="#system\/storage"/);
  assert.match(globalThis.systemHtml, /External Episode URL/);
  assert.match(
    globalThis.systemHtml,
    /name="external_url"[^>]+value=""/,
  );
  assert.match(globalThis.systemHtml, /Not configured/);
  assert.match(globalThis.systemHtml, /will not include an Episode link/);
  assert.match(globalThis.systemHtml, /Suggested from this browser/);
  assert.match(globalThis.systemHtml, /data-external-url="https:\/\/episode\.example:8989"/);
  assert.match(globalThis.systemHtml, /Use this address/);
  assert.doesNotMatch(globalThis.systemHtml, /name="retention_days"/);
  assert.doesNotMatch(globalThis.systemHtml, /Interrupted recordings/);

  globalThis.systemRequests = [];
  await globalThis.window.useSuggestedExternalUrl({
    dataset: { externalUrl: "https://episode.example:8989" },
  });
  assert.deepEqual(globalThis.systemRequests, [{
    path: "/settings/installation",
    options: {
      method: "PUT",
      body: { external_url: "https://episode.example:8989" },
    },
  }]);
  assert.equal(globalThis.systemNotification, "External Episode URL updated");

  globalThis.systemRequests = [];
  await globalThis.window.saveInstallationSettings({
    external_url: "https://episode.example/install/",
  });
  assert.deepEqual(globalThis.systemRequests, [{
    path: "/settings/installation",
    options: {
      method: "PUT",
      body: { external_url: "https://episode.example/install/" },
    },
  }]);
  assert.equal(globalThis.systemNotification, "External Episode URL updated");

  globalThis.systemResponses["/settings/installation"] = {
    external_url: "https://episode.example/install",
  };
  await module.systemStatus();
  assert.match(globalThis.systemHtml, /Configured/);
  assert.match(
    globalThis.systemHtml,
    /name="external_url"[^>]+value="https:\/\/episode\.example\/install"/,
  );
  assert.doesNotMatch(globalThis.systemHtml, /Use this address/);

  await module.systemStatus("recordings");
  assert.match(globalThis.systemHtml, /Recording activity/);
  assert.match(globalThis.systemHtml, /front-camera/);
  assert.match(globalThis.systemHtml, /reconnecting/i);
  assert.match(globalThis.systemHtml, /12 fragment/);
  assert.match(globalThis.systemHtml, /Interrupted recordings/);
  assert.match(globalThis.systemHtml, /until retention expires them/);
  assert.match(globalThis.systemHtml, /garage-camera/);
  assert.match(globalThis.systemHtml, /Review capture/);
  assert.match(globalThis.systemHtml, /No action is required/);
  assert.match(globalThis.systemHtml, /Episode settling grace/);
  assert.match(globalThis.systemHtml, /name="quiescent_grace_seconds"/);
  assert.match(globalThis.systemHtml, /value="5"/);
  assert.doesNotMatch(globalThis.systemHtml, /name="retention_days"/);

  globalThis.systemRequests = [];
  await globalThis.window.saveEpisodeLifecycle({ quiescent_grace_seconds: "8" });
  assert.deepEqual(globalThis.systemRequests, [{
    path: "/settings/episode",
    options: { method: "PUT", body: { quiescent_grace_seconds: 8 } },
  }]);
  assert.equal(globalThis.systemNotification, "Episode settling grace updated");

  globalThis.systemRequestError = new Error("validation failed");
  await globalThis.window.saveEpisodeLifecycle({ quiescent_grace_seconds: "61" });
  assert.equal(
    globalThis.systemNotification,
    "Could not update Episode settling grace: validation failed",
  );
  globalThis.systemRequestError = null;

  globalThis.systemRequests = [];

  await module.systemStatus("storage");

  assert.match(globalThis.systemHtml, /name="retention_days"/);
  assert.match(globalThis.systemHtml, /value="30"/);
  assert.match(globalThis.systemHtml, /requirements vary by jurisdiction/);
  assert.match(globalThis.systemHtml, /class="section system-retention"/);
  assert.match(globalThis.systemHtml, /class="system-retention-form"/);
  assert.match(globalThis.systemHtml, /Retention policy not yet confirmed/);
  assert.match(globalThis.systemHtml, /30-day default is already active and removes eligible material; confirm it or choose another period\./);
  assert.doesNotMatch(globalThis.systemHtml, /Confirmation required|not yet been reviewed/);
  assert.match(globalThis.systemHtml, /name="retention_enabled"[^>]+checked/);
  assert.doesNotMatch(globalThis.systemHtml, /Interrupted recordings/);

  globalThis.window.saveRetention({ retention_days: "15", retention_enabled: "true" });
  assert.match(globalThis.systemConfirmation.message, /permanently delete.*15 days/);
  await globalThis.systemConfirmation.onConfirm();

  assert.deepEqual(globalThis.systemRequests, [{
    path: "/settings/retention",
    options: { method: "PUT", body: { enabled: true, retention_days: 15 } },
  }]);
  assert.equal(globalThis.systemNotification, "Visual Evidence retention updated");
  assert.equal(globalThis.systemDialogCloses, 1);
  assert.equal(globalThis.policyRefreshes, 1);
});

test("System requires explicit confirmation before disabling retention", async () => {
  globalThis.systemRequests = [];
  globalThis.systemDialogCloses = 0;
  globalThis.window.saveRetention({ retention_days: "30", retention_enabled: null });

  assert.match(globalThis.systemConfirmation.title, /Disable automatic deletion/);
  assert.match(globalThis.systemConfirmation.message, /retained indefinitely/);
  await globalThis.systemConfirmation.onConfirm();

  assert.deepEqual(globalThis.systemRequests, [{
    path: "/settings/retention",
    options: { method: "PUT", body: { enabled: false, retention_days: 30 } },
  }]);
  assert.equal(globalThis.systemNotification, "Automatic retention disabled");
  assert.equal(globalThis.systemDialogCloses, 1);
});

test("Integration diagnostics are readable while preserving raw JSON", () => {
  const html = module.renderDiagnosticDetails({
    connected: true,
    selected_profile: "main",
    last_message_at: "2026-09-08T12:34:56Z",
    event_topics: Array.from({ length: 14 }, (_, index) => `Topic${index + 1}`),
    profiles: [{
      token: "main",
      name: "Main stream",
      encoding: "H264",
      width: 3840,
      height: 2160,
      snapshot: true,
    }],
  });

  assert.match(html, /class="diagnostic-facts"/);
  assert.match(html, /Connected/);
  assert.match(html, /Yes/);
  assert.match(html, /Event Topics/);
  assert.match(html, /Show 2 more/);
  assert.match(html, /Main stream/);
  assert.match(html, /View raw JSON/);
});

test("Episode data size says when it is calculating, approximate, or unavailable", async () => {
  const diagnostics = globalThis.systemResponses["/diagnostics"];
  const original = diagnostics.storage;
  const render = async storage => {
    diagnostics.storage = storage;
    await module.systemStatus();
    return globalThis.systemHtml.match(/<dt>Episode data<\/dt><dd>(.*?)<\/dd>/)[1];
  };
  try {
    assert.match(
      await render({ state: "calculating", data_bytes: null, measured_at: null }),
      /^Calculating/,
    );
    assert.doesNotMatch(
      await render({ state: "calculating", data_bytes: null, measured_at: null }),
      /^0/,
    );
    assert.equal(
      await render({ state: "fresh", data_bytes: 2048, measured_at: "2026-08-27T12:00:00Z" }),
      "2048",
    );
    assert.match(
      await render({ state: "stale", data_bytes: 2048, measured_at: "2026-08-27T12:00:00Z" }),
      /^2048 .*updating/i,
    );
    assert.match(
      await render({ state: "failed", data_bytes: 2048, measured_at: "2026-08-27T12:00:00Z" }),
      /^2048 .*last measurement/i,
    );
    assert.match(
      await render({ state: "failed", data_bytes: null, measured_at: null }),
      /^Unavailable/,
    );
  } finally {
    diagnostics.storage = original;
  }
});

test("System Storage flags an unreadable policy and a period above the default", async () => {
  const settings = globalThis.systemResponses["/settings/retention"];
  const original = { ...settings };
  try {
    settings.warnings = ["policy_unreadable"];
    await module.systemStatus("storage");
    assert.match(
      globalThis.systemHtml,
      /The stored retention policy could not be read\. The 30-day default is in effect\. Review and confirm the policy\./,
    );
    assert.doesNotMatch(globalThis.systemHtml, /configuration-note notice/);

    Object.assign(settings, { warnings: ["long_retention"], retention_days: 90 });
    await module.systemStatus("storage");
    assert.match(globalThis.systemHtml, /notice notice-warning configuration-note[^>]*>[^<]*jurisdiction/);
    assert.doesNotMatch(globalThis.systemHtml, /could not be read/);

    Object.assign(settings, { warnings: [], retention_days: 30 });
    await module.systemStatus("storage");
    assert.doesNotMatch(globalThis.systemHtml, /could not be read|notice-warning configuration-note/);
  } finally {
    Object.assign(settings, original);
    if (!("warnings" in original)) delete settings.warnings;
  }
});

test("Integration diagnostics escape hostile values for HTML exactly once", () => {
  const poison = `"><img src=x onerror=alert(1)> & 'q'`;
  const html = module.renderDiagnosticDetails({
    summary: poison,
    last_error: poison,
    [`key${poison}`]: poison,
    event_topics: [poison, "Topic2"],
    profiles: [{ token: poison, name: poison, encoding: poison, width: 3840 }],
  });
  assert.doesNotMatch(html, /<img src=x/i, "no injected element");
  assert.doesNotMatch(html, /"\s*onerror=alert/, "no injected attribute");
  assert.match(html, /&lt;img src=x onerror=alert\(1\)&gt; &amp; &#039;q&#039;/, "shown once as text");
  assert.doesNotMatch(html, /&amp;(?:amp|lt|gt|quot|#039);/i, "nothing is double-escaped");
});

test("External URL keeps raw text: shown once in the form, saved without entities", async () => {
  const saved = `https://episode.example/?a=1&b="2"&c=<x>&d=%26amp%3B`;
  globalThis.systemResponses["/settings/installation"] = { external_url: saved };
  await module.systemStatus();
  const html = globalThis.systemHtml;
  assert.doesNotMatch(html, /value="https:\/\/episode\.example\/\?a=1&b=/, "raw & must not reach the attribute");
  assert.doesNotMatch(html, /<x>/, "no raw markup from the saved address");
  const attribute = html.match(/name="external_url"[^>]+value="([^"]*)"/)[1];
  const decoded = attribute.replaceAll("&lt;", "<").replaceAll("&gt;", ">")
    .replaceAll("&quot;", '"').replaceAll("&#039;", "'").replaceAll("&amp;", "&");
  assert.equal(decoded, saved, "a browser decodes the attribute once to the saved address");

  globalThis.systemRequests = [];
  await globalThis.window.saveInstallationSettings({ external_url: decoded });
  assert.equal(globalThis.systemRequests.at(-1).options.body.external_url, saved);
});

const POISON = `"><img src=x onerror=alert(1)> & 'q'`;
// Date fields go through fmt*(), which never echoes its input in production
// (it prints digits or a dash) but whose test stub does, so they stay valid.
const poisonStrings = (value, key = "") => {
  if (typeof value === "string") return /(_at|timestamp)$/.test(key) ? value : value + POISON;
  if (Array.isArray(value)) return value.map(item => poisonStrings(item, key));
  if (value && typeof value === "object") {
    return Object.fromEntries(Object.entries(value).map(([name, item]) => [name, poisonStrings(item, name)]));
  }
  return value;
};

test("every System section escapes hostile diagnostics, integrations and settings exactly once", async () => {
  const saved = structuredClone(globalThis.systemResponses);
  try {
    const diagnostics = poisonStrings(globalThis.systemResponses["/diagnostics"]);
    diagnostics.integrations = [poisonStrings({
      id: "onvif:cam", name: "Camera", type: "onvif", kind: "device", state: "healthy",
      device_id: "cam", capabilities: ["video"], summary: "Connected",
      details: { model: "X", last_error: "none", profiles: [{ token: "main", name: "Main" }], tags: ["a", "b"] },
    })];
    globalThis.systemResponses["/diagnostics"] = diagnostics;
    globalThis.systemResponses["/settings/installation"] = { external_url: `https://episode.example/${POISON}` };
    globalThis.systemResponses["/settings/retention"] = {
      enabled: true, retention_days: `30${POISON}`, policy_state: "unconfirmed", confirmed_at: null, notice: `notice${POISON}`,
    };
    globalThis.systemResponses["/settings/episode"] = {
      quiescent_grace_seconds: `5${POISON}`, default_quiescent_grace_seconds: `5${POISON}`,
      min_quiescent_grace_seconds: `0${POISON}`, max_quiescent_grace_seconds: `60${POISON}`, notice: `notice${POISON}`,
    };
    for (const section of [undefined, "recordings", "integrations", "storage"]) {
      await module.systemStatus(section);
      const html = globalThis.systemHtml;
      assert.ok(html.length > 0, `${section ?? "overview"} rendered`);
      assert.doesNotMatch(html, /<img src=x/i, `${section ?? "overview"}: no injected element near: ${JSON.stringify(html.match(/[\s\S]{0,160}<img src=x[\s\S]{0,60}/)?.[0])}`);
      assert.doesNotMatch(html, /"\s*onerror=/i, `${section ?? "overview"}: no injected attribute`);
      assert.doesNotMatch(html, /&amp;(?:amp|lt|gt|quot|#039);/i, `${section ?? "overview"}: nothing double-escaped`);
    }
  } finally {
    globalThis.systemResponses = saved;
  }
});

test("Devices, Areas and Device detail pages escape hostile API text exactly once", async () => {
  const saved = globalThis.systemResponses;
  const device = poisonStrings({
    id: "cam", name: "Camera", device_type: "camera", area_id: "yard", enabled: true, state: "healthy",
    setup_state: "ready", ip_address: "192.0.2.10", capabilities: ["video"],
    identity: { manufacturer: "Acme", model: "X1", firmware_version: "1.0" },
    integrations: [{ id: "onvif:cam", type: "onvif", kind: "device", state: "healthy", summary: "ok", details: { model: "X" } }],
    event_filter: null, capture_policy: { recording: "on_event", snapshot: "on_event" },
    episode_policy: { activity_window_seconds: 30 },
  });
  const area = poisonStrings({ id: "yard", name: "Yard", location: "Back", enabled: true });
  device.enabled = true;
  device.area_id = area.id;
  device.id = "cam";
  const event = poisonStrings({
    id: "e1", timestamp: "2026-09-28T20:00:00Z", event_type: "motion", event_state: "active",
    device_id: "cam", source: "camera", sources: ["camera"],
  });
  event.timestamp = "2026-09-28T20:00:00Z";
  try {
    globalThis.systemResponses = {
      ...saved,
      "/devices?include_disabled=true": [device],
      "/areas?include_disabled=true": [area],
      "/devices/cam": device,
      "/events?device_id=cam&limit=12": [event],
      "/evidence?device_id=cam&limit=24": [],
    };
    for (const [name, render] of [
      ["devices", () => module.devices()],
      ["areas", () => module.areas()],
      ["deviceView", () => module.deviceView("cam")],
    ]) {
      globalThis.systemHtml = "";
      await render();
      const html = globalThis.systemHtml;
      assert.ok(html.length > 100, `${name} rendered`);
      assert.match(html, /&lt;img src=x/i, `${name}: the hostile text is shown, escaped`);
      assert.doesNotMatch(html, /<img src=x/i, `${name}: no injected element`);
      assert.doesNotMatch(html.replace(/\sonerror="[^"]*"/g, ""), /"\s*onerror=/i, `${name}: no injected attribute`);
      assert.doesNotMatch(html, /&amp;(?:amp|lt|gt|quot|#039);/i, `${name}: nothing double-escaped`);
    }
  } finally {
    globalThis.systemResponses = saved;
  }
});

test("hostile settling-grace settings fall back to numeric defaults and never reach the markup", async () => {
  const saved = globalThis.systemResponses;
  try {
    globalThis.systemResponses = {
      ...saved,
      "/settings/episode": {
        quiescent_grace_seconds: `5${POISON}`, default_quiescent_grace_seconds: `5${POISON}`,
        min_quiescent_grace_seconds: `0${POISON}`, max_quiescent_grace_seconds: `60${POISON}`, notice: "n",
      },
    };
    let found = false;
    for (const section of [undefined, "recordings", "integrations", "storage"]) {
      await module.systemStatus(section);
      const html = globalThis.systemHtml;
      const form = html.match(/name="quiescent_grace_seconds"[^>]*>/);
      if (!form) continue;
      found = true;
      assert.doesNotMatch(form[0], /img|onerror|alert|&/i, "no input text reaches the form");
      assert.match(form[0], /min="\d+"/);
      assert.match(form[0], /max="\d+"/);
      assert.match(form[0], /value="\d+"/);
    }
    assert.ok(found, "the settling-grace form rendered in at least one section");
  } finally {
    globalThis.systemResponses = saved;
  }
});
