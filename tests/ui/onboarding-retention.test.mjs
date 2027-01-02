import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import { moduleUrl, openDialogStub, retentionPreviewModuleUrl } from "./retention-harness.mjs";

const source = await readFile(
  new URL("../../src/episode/ui/onboarding.js", import.meta.url),
  "utf8",
);
const apiUrl = moduleUrl(`
  export async function api(path) { return globalThis.onboardingResponses[path]; }
  export async function apiRequest(path, options) {
    globalThis.onboardingRequests.push({ path, options });
    globalThis.onboardingResponses["/settings/retention"] = {
      enabled: options.body.enabled,
      retention_days: options.body.retention_days,
      policy_state: options.body.enabled ? "configured" : "disabled",
    };
  }
`);
const componentsUrl = moduleUrl(`
  export function pageHeader(value) { return "<header><h2>" + value.title + "</h2></header>"; }
`);
const dialogsUrl = moduleUrl(`
  ${openDialogStub("onboardingDialog")}
  export function closeDialog() { globalThis.onboardingDialogCloses += 1; }
  export function notify(message) { globalThis.onboardingNotification = message; }
`);
const inventoryUrl = moduleUrl(`
  export function openAreaEditor() {}
  export function openDeviceEditor() {}
`);
const retentionPreviewUrl = await retentionPreviewModuleUrl({ apiUrl, dialogsUrl });
const retentionUrl = moduleUrl(`
  export async function refreshRetentionPolicy() { globalThis.retentionRefreshes += 1; }
`);
const viewUrl = moduleUrl(`
  export function showContent(html) { globalThis.onboardingHtml = html; }
  export function showError(error) { throw new Error(error); }
  export function showLoading() {}
`);

globalThis.window = {};
globalThis.retentionRefreshes = 0;
globalThis.onboardingRequests = [];
globalThis.onboardingDialogCloses = 0;
globalThis.onboardingResponses = {
  "/areas?include_disabled=true": [{ id: "entrance", enabled: true }],
  "/devices?include_disabled=true": [{ id: "camera" }],
  "/status": { integrations: { healthy: 1, total: 1 } },
  "/settings/retention": {
    enabled: true,
    retention_days: 30,
    policy_state: "unconfirmed",
  },
  "/settings/retention/preview?enabled=true&retention_days=30": {
    current: {
      enabled: true,
      retention_days: 30,
      policy_state: "unconfirmed",
      confirmed_at: null,
    },
    proposed: { enabled: true, retention_days: 30 },
    consequence: "unchanged",
    deletes_on_confirm: true,
    already_eligible: null,
    newly_eligible: null,
    result_state: "unavailable",
    fingerprint: "abc123",
    computed_at: new Date().toISOString(),
    warnings: [],
    next_cleanup_at: null,
    last_run: null,
  },
};

const module = await import(moduleUrl(
  source
    .replace('"./api.js"', JSON.stringify(apiUrl))
    .replace('"./components.js"', JSON.stringify(componentsUrl))
    .replace('"./dialogs.js"', JSON.stringify(dialogsUrl))
    .replace('"./inventory.js"', JSON.stringify(inventoryUrl))
    .replace('"./retention-policy.js"', JSON.stringify(retentionUrl))
    .replace('"./retention-preview.js"', JSON.stringify(retentionPreviewUrl))
    .replace('"./view.js"', JSON.stringify(viewUrl)),
));

test("unconfirmed retention keeps first-run setup open", async () => {
  assert.equal(await module.onboardingNeeded(), true);
  await module.welcome();
  assert.match(globalThis.onboardingHtml, /Confirm visual Evidence retention/);
  assert.match(globalThis.onboardingHtml, /Confirm 30 days/);
});

test("confirming the default records the policy and completes setup", async () => {
  await globalThis.window.confirmDefaultRetention(30);
  const dialog = globalThis.onboardingDialog;
  assert.match(dialog.options.content, /permanently delete/);
  assert.match(dialog.options.content, /Exported and externally stored copies are not covered\./);
  assert.match(dialog.body.innerHTML, /Retention policy not yet confirmed/);
  await dialog.options.onSubmit();

  assert.deepEqual(globalThis.onboardingRequests, [{
    path: "/settings/retention",
    options: {
      method: "PUT",
      body: { enabled: true, retention_days: 30, preview_fingerprint: "abc123" },
    },
  }]);
  assert.equal(globalThis.onboardingNotification, "Visual Evidence retention confirmed");
  assert.equal(globalThis.onboardingDialogCloses, 1);
  assert.equal(globalThis.retentionRefreshes, 1);
  assert.equal(await module.onboardingNeeded(), false);
  assert.match(globalThis.onboardingHtml, /evidence workspace is ready/i);
});
