import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import { moduleUrl, openDialogStub, retentionPreviewModuleUrl } from "./retention-harness.mjs";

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
  ${openDialogStub("systemDialog")}
  export function closeDialog() { globalThis.systemDialogCloses += 1; }
  export function notify(message) { globalThis.systemNotification = message; }
`);
const domUrl = moduleUrl(`
  export function escHtml(value) { return String(value ?? ""); }
`);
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
  eventFilterSource.replace('"./dom.js"', JSON.stringify(moduleUrl(`export function escHtml(value) { return String(value ?? ""); }`))),
);
const inventoryUrl = moduleUrl(`
  export function confirmAreaDelete() {}
  export function confirmDeviceDelete() {}
  export function openAreaEditor() {}
  export function openDeviceEditor() {}
`);
const retentionPreviewUrl = await retentionPreviewModuleUrl({ apiUrl, dialogsUrl });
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
  // The golden API response for this request (15 days), counted "now" so it is not stale.
  "/settings/retention/preview?enabled=true&retention_days=15": await (async () => {
    const golden = JSON.parse(
      await readFile(
        new URL("../fixtures/retention_preview_response.json", import.meta.url),
        "utf8",
      ),
    );
    return {
      ...golden,
      proposed: { ...golden.proposed, retention_days: 15 },
      computed_at: new Date().toISOString(),
    };
  })(),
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
    .replace('"./retention-preview.js"', JSON.stringify(retentionPreviewUrl))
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

  await globalThis.window.saveRetention({ retention_days: "15", retention_enabled: "true" });
  const dialog = globalThis.systemDialog;
  // The existing confirmation sentence is kept verbatim ahead of the preview.
  assert.match(
    dialog.options.content,
    /OpenEpisode will automatically and permanently delete managed visual Evidence older than 15 days\./,
  );
  assert.match(dialog.body.innerHTML, /Current: 30 days\. Proposed: 15 days\./);
  assert.equal(dialog.submit.disabled, false);
  await dialog.options.onSubmit();

  assert.deepEqual(globalThis.systemRequests, [{
    path: "/settings/retention",
    options: {
      method: "PUT",
      body: {
        enabled: true,
        retention_days: 15,
        preview_fingerprint: globalThis.systemResponses[
          "/settings/retention/preview?enabled=true&retention_days=15"
        ].fingerprint,
      },
    },
  }]);
  assert.equal(globalThis.systemNotification, "Visual Evidence retention updated");
  assert.equal(globalThis.systemDialogCloses, 1);
  assert.equal(globalThis.policyRefreshes, 1);
});

test("System requires explicit confirmation before disabling retention", async () => {
  globalThis.systemRequests = [];
  globalThis.systemDialogCloses = 0;
  // No preview is served for this proposal: the failed preview must not block disabling.
  await globalThis.window.saveRetention({ retention_days: "30", retention_enabled: null });
  const dialog = globalThis.systemDialog;

  assert.match(dialog.options.title, /Disable automatic deletion/);
  assert.match(
    dialog.options.content,
    /Managed visual Evidence will be retained indefinitely unless manually removed\. A persistent warning will remain visible\./,
  );
  assert.match(dialog.body.innerHTML, /The preview could not be loaded\./);
  assert.equal(dialog.submit.disabled, false);
  await dialog.options.onSubmit();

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
