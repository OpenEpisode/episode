import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import { moduleUrl, openDialogStub, retentionPreviewModuleUrl } from "./retention-harness.mjs";

const apiUrl = moduleUrl(`
  export async function api(path) {
    globalThis.previewFetches.push(path);
    const next = globalThis.previewResponses.length > 1
      ? globalThis.previewResponses.shift()
      : globalThis.previewResponses[0];
    const value = typeof next === "function" ? await next() : next;
    if (value instanceof Error) throw value;
    return value;
  }
  export async function apiRequest(path, options) {
    globalThis.previewRequests.push({ path, options });
    const failure = globalThis.previewPutFailures.shift();
    if (failure) throw failure;
  }
`);
const dialogsUrl = moduleUrl(`
  ${openDialogStub("previewDialog")}
  export function closeDialog() { globalThis.previewCloses += 1; }
`);
const module = await import(await retentionPreviewModuleUrl({ apiUrl, dialogsUrl }));

const golden = JSON.parse(
  await readFile(new URL("../fixtures/retention_preview_response.json", import.meta.url), "utf8"),
);
const NOW = Date.parse("2026-08-25T12:00:00Z");
const MINUTE = 60 * 1000;
const POLICY_CHANGED =
  "The retention policy changed after this preview. Review the new preview before confirming.";

const impact = (overrides = {}) => ({
  ...golden.already_eligible,
  items: 0,
  unassigned_items: 0,
  incomplete_recordings: 0,
  pictures: 0,
  picture_bytes: 0,
  known_bytes: 0,
  unknown_size_items: 0,
  shared_file_items: 0,
  mismatched_bundle_items: 0,
  protected_items: 0,
  protected_partial: false,
  partial: false,
  ...overrides,
});
const preview = (overrides = {}) => ({
  ...structuredClone(golden),
  already_eligible: impact(),
  newly_eligible: impact(),
  ...overrides,
});
const text = html => html.replace(/<[^>]+>/g, " ").replace(/\s+/g, " ");

function reset(...responses) {
  globalThis.previewResponses = responses;
  globalThis.previewFetches = [];
  globalThis.previewRequests = [];
  globalThis.previewPutFailures = [];
  globalThis.previewCloses = 0;
  globalThis.previewDialog = null;
}

async function open(options = {}) {
  let saved = 0;
  const done = module.openRetentionConfirm({
    enabled: true,
    retentionDays: 7,
    title: "Confirm visual Evidence retention?",
    existingMessage: "Existing sentence.",
    confirmLabel: "Confirm retention",
    onSaved: async () => { saved += 1; },
    now: () => NOW,
    ...options,
  });
  return { done, dialog: globalThis.previewDialog, saved: () => saved };
}

test("keeps the existing confirmation message verbatim", async () => {
  reset(preview());
  const message =
    "OpenEpisode will automatically and permanently delete managed visual Evidence older than 7 days.";
  const { done, dialog } = await open({ existingMessage: message });
  assert.equal(dialog.options.content.startsWith(`<p class="dialog-message">${message}</p>`), true);
  await done;
  assert.equal(dialog.body.innerHTML.startsWith(`<p class="dialog-message">${message}</p>`), true);
  assert.equal(dialog.options.title, "Confirm visual Evidence retention?");
  assert.equal(dialog.options.submitLabel, "Confirm retention");
});

test("renders each consequence with exact copy", () => {
  const expected = {
    deletes_more: "Shortening the period makes more material eligible for permanent deletion.",
    starts_deletion:
      "Enabling retention makes material older than 7 days eligible for permanent deletion.",
    deletes_less:
      "Lengthening the period makes no new material eligible; material already deleted is not restored.",
    stops_deletion:
      "Automatic deletion stops. Visual Evidence will accumulate and use storage until removed manually.",
    unchanged: "The period is unchanged.",
  };
  for (const [consequence, copy] of Object.entries(expected)) {
    assert.ok(
      text(module.renderRetentionPreview(preview({ consequence }))).includes(copy),
      consequence,
    );
  }
  const header = text(module.renderRetentionPreview(preview()));
  assert.match(header, /Current: 30 days\. Proposed: 7 days\./);
  const disabled = text(module.renderRetentionPreview(preview({
    proposed: { enabled: false, retention_days: 30 },
    consequence: "stops_deletion",
    deletes_on_confirm: false,
    already_eligible: null,
    newly_eligible: null,
    result_state: "not_applicable",
  })));
  assert.match(disabled, /Proposed: Automatic deletion disabled\./);
  assert.match(disabled, /Nothing is deleted automatically while retention is disabled\./);
  assert.doesNotMatch(disabled, /Confirming deletes|Deletion starts/);
});

test("renders backlog and immediate deletion for an unchanged period", () => {
  const html = text(module.renderRetentionPreview(preview({
    consequence: "unchanged",
    proposed: { enabled: true, retention_days: 30 },
    already_eligible: impact({ items: 3, known_bytes: 3000 }),
    newly_eligible: impact(),
  })));
  assert.match(html, /The period is unchanged\./);
  assert.match(
    html,
    /Confirming deletes about 3 items \(2\.9 KiB or more\): 3 already eligible and waiting for cleanup, 0 newly eligible\./,
  );
  assert.match(html, /Deletion starts as soon as you confirm\./);
});

test("renders estimate, partial (at least), unavailable and zero states", () => {
  const estimate = text(module.renderRetentionPreview(preview({
    already_eligible: impact({ items: 2, pictures: 1, unassigned_items: 1, known_bytes: 200 }),
    newly_eligible: impact({
      items: 1,
      incomplete_recordings: 1,
      known_bytes: 60,
      picture_bytes: 25,
      unknown_size_items: 1,
      mismatched_bundle_items: 1,
      shared_file_items: 2,
    }),
  })));
  assert.match(
    estimate,
    /Confirming deletes about 4 items \(285 B or more\): 3 already eligible and waiting for cleanup, 1 newly eligible\./,
  );
  assert.match(
    estimate,
    /Includes 1 without an Episode, 1 incomplete recordings and 1 event pictures\./,
  );
  assert.match(
    estimate,
    /2 items have no recorded size; 2 items share files that are removed only when every reference expires; time-lapse files are not counted\./,
  );
  assert.match(estimate, /Counted at \d{4}-\d{2}-\d{2}/);
  assert.doesNotMatch(estimate, /partial count/);

  const partial = text(module.renderRetentionPreview(preview({
    result_state: "partial",
    already_eligible: impact({ items: 5, partial: true }),
  })));
  assert.match(partial, /Confirming deletes at least 5 items/);
  assert.match(partial, /This is a partial count; the archive was too large to count fully\./);

  const unavailable = text(module.renderRetentionPreview(preview({
    result_state: "unavailable",
    already_eligible: null,
    newly_eligible: null,
  })));
  assert.match(
    unavailable,
    /The impact could not be calculated in time\. You can still confirm, but the amount is unknown\./,
  );
  assert.doesNotMatch(unavailable, /Confirming deletes/);
  assert.match(unavailable, /Deletion starts as soon as you confirm\./);

  const zero = text(module.renderRetentionPreview(preview()));
  assert.match(zero, /Confirming deletes nothing right now\. Counted at/);
});

test("renders loading state with submit disabled", async () => {
  let release;
  reset(() => new Promise(resolve => { release = () => resolve(preview()); }));
  const { done, dialog } = await open();
  assert.match(dialog.body.innerHTML, /Calculating the impact…/);
  assert.equal(dialog.submit.disabled, true);
  release();
  await done;
  assert.doesNotMatch(dialog.body.innerHTML, /Calculating the impact…/);
  assert.equal(dialog.submit.disabled, false);
  assert.deepEqual(globalThis.previewFetches, [
    "/settings/retention/preview?enabled=true&retention_days=7",
  ]);
});

test("renders unconfirmed, disabled and unreadable-policy notices with the preview", () => {
  const unconfirmed = module.renderRetentionPreview(preview({
    current: { ...golden.current, policy_state: "unconfirmed", confirmed_at: null },
  }));
  assert.match(unconfirmed, /Retention policy not yet confirmed/);
  assert.match(unconfirmed, /The 30-day default is already active and removes eligible material/);
  assert.match(text(unconfirmed), /Current: 30 days \(not yet confirmed\)\./);

  const disabled = module.renderRetentionPreview(preview({
    current: { enabled: false, retention_days: 30, policy_state: "disabled", confirmed_at: null },
    consequence: "starts_deletion",
  }));
  assert.match(disabled, /Automatic deletion is disabled/);
  assert.match(disabled, /Managed visual Evidence will remain until manually removed\./);
  assert.match(text(disabled), /Current: Automatic deletion disabled\./);

  const unreadable = module.renderRetentionPreview(preview({ warnings: ["policy_unreadable"] }));
  assert.match(
    unreadable,
    /The stored retention policy could not be read\. The 30-day default is in effect\. Review and confirm the policy\./,
  );
  const clean = module.renderRetentionPreview(preview());
  assert.doesNotMatch(clean, /not yet confirmed|could not be read|is disabled/);
});

test("renders protected, expiry-record, next and last cleanup lines", () => {
  const html = text(module.renderRetentionPreview(preview({
    newly_eligible: impact({ protected_items: 4, protected_partial: true }),
    next_cleanup_at: "2026-08-25T13:00:00Z",
    last_run: {
      state: "completed",
      examined: 9,
      expired: 6,
      skipped: 2,
      failed: 1,
      started_at: "2026-08-25T11:00:00Z",
      finished_at: "2026-08-25T11:05:00Z",
    },
  })));
  assert.match(
    html,
    /Items in Episodes that are still open are protected \(4\+ now\) and are rechecked when cleanup runs\./,
  );
  assert.match(html, /Deleted items leave a record of their expiry\./);
  assert.match(html, /Next cleanup: \d{4}-\d{2}-\d{2} [\d:]+\./);
  assert.match(html, /Last cleanup: \d{4}-\d{2}-\d{2} [\d:]+ — 6 removed, 2 skipped, 1 failed\./);

  const bare = text(module.renderRetentionPreview(preview()));
  assert.match(bare, /\(0 now\)/);
  assert.match(bare, /Next cleanup: unknown\. No cleanup has run yet\./);
});

test("stale preview is refreshed and needs a second confirm", async () => {
  const first = preview({ computed_at: "2026-08-25T12:00:00Z", fingerprint: "old" });
  const second = preview({ computed_at: "2026-08-25T12:06:00Z", fingerprint: "new" });
  reset(first, second);
  let clock = NOW;
  const { done, dialog, saved } = await open({ now: () => clock });
  await done;

  clock = NOW + 6 * MINUTE;
  await dialog.options.onSubmit();

  assert.deepEqual(globalThis.previewRequests, []);
  assert.equal(globalThis.previewFetches.length, 2);
  assert.match(dialog.body.innerHTML, /This count was refreshed\. Review it and confirm again\./);
  assert.equal(dialog.submit.disabled, false);
  assert.equal(saved(), 0);

  await dialog.options.onSubmit();

  assert.equal(globalThis.previewRequests.length, 1);
  assert.equal(globalThis.previewRequests[0].options.body.preview_fingerprint, "new");
  assert.equal(globalThis.previewCloses, 1);
  assert.equal(saved(), 1);
});

test("409 refreshes and needs a second confirm", async () => {
  reset(preview({ fingerprint: "old" }), preview({ fingerprint: "new" }));
  const { done, dialog, saved } = await open();
  await done;
  globalThis.previewPutFailures.push(Object.assign(new Error(POLICY_CHANGED), { status: 409 }));

  await dialog.options.onSubmit();

  assert.equal(globalThis.previewRequests.length, 1);
  assert.equal(globalThis.previewCloses, 0);
  assert.equal(saved(), 0);
  assert.ok(dialog.body.innerHTML.includes(POLICY_CHANGED));
  assert.equal(dialog.submit.disabled, false);

  await dialog.options.onSubmit();

  assert.equal(globalThis.previewRequests.length, 2);
  assert.equal(globalThis.previewRequests[1].options.body.preview_fingerprint, "new");
  assert.equal(saved(), 1);
});

test("a 409 refreshes whatever its message says", async () => {
  reset(preview({ fingerprint: "old" }), preview({ fingerprint: "new" }));
  const { done, dialog, saved } = await open();
  await done;
  globalThis.previewPutFailures.push(
    Object.assign(new Error("Some reworded conflict message"), { status: 409 }),
  );

  await dialog.options.onSubmit();

  assert.equal(globalThis.previewRequests.length, 1);
  assert.equal(globalThis.previewFetches.length, 2);
  assert.equal(saved(), 0);
  assert.ok(dialog.body.innerHTML.includes(POLICY_CHANGED));

  await dialog.options.onSubmit();

  assert.equal(globalThis.previewRequests[1].options.body.preview_fingerprint, "new");
  assert.equal(saved(), 1);
});

test("a failure with the conflict wording but another status is not a refresh", async () => {
  reset(preview());
  const { done, dialog } = await open();
  await done;
  globalThis.previewPutFailures.push(Object.assign(new Error(POLICY_CHANGED), { status: 500 }));

  await assert.rejects(dialog.options.onSubmit(), /changed after this preview/);

  assert.equal(globalThis.previewFetches.length, 1);
});

test("a browser clock ahead of the server does not make a fresh preview stale", async () => {
  // The server counted an hour "ago" by the browser's clock; staleness is measured from load.
  reset(preview({ computed_at: "2026-08-25T11:00:00Z", fingerprint: "fresh" }));
  const { done, dialog, saved } = await open({ now: () => NOW });
  await done;

  await dialog.options.onSubmit();

  assert.equal(globalThis.previewFetches.length, 1);
  assert.equal(globalThis.previewRequests.length, 1);
  assert.equal(globalThis.previewRequests[0].options.body.preview_fingerprint, "fresh");
  assert.equal(saved(), 1);
});

test("other save failures are shown by the dialog and keep it open", async () => {
  reset(preview());
  const { done, dialog, saved } = await open();
  await done;
  globalThis.previewPutFailures.push(new Error("Retention service is unavailable"));

  await assert.rejects(dialog.options.onSubmit(), /Retention service is unavailable/);

  assert.equal(globalThis.previewCloses, 0);
  assert.equal(saved(), 0);
});

test("cancel sends no PUT", async () => {
  reset(preview());
  const { done } = await open();
  await done;

  assert.deepEqual(globalThis.previewRequests, []);
  assert.equal(globalThis.previewCloses, 0);
});

test("confirm sends preview_fingerprint", async () => {
  reset(preview({ fingerprint: "abc123" }));
  const { done, dialog, saved } = await open({ retentionDays: 7 });
  await done;

  await dialog.options.onSubmit();

  assert.deepEqual(globalThis.previewRequests, [{
    path: "/settings/retention",
    options: {
      method: "PUT",
      body: { enabled: true, retention_days: 7, preview_fingerprint: "abc123" },
    },
  }]);
  assert.equal(globalThis.previewCloses, 1);
  assert.equal(saved(), 1);
});

test("preview failure still allows disabling and blocks only enabled saves", async () => {
  reset(new Error("503 Service Unavailable"));
  const enabling = await open({ enabled: true });
  await enabling.done;
  assert.match(enabling.dialog.body.innerHTML, /The preview could not be loaded\./);
  assert.match(enabling.dialog.body.innerHTML, /data-retention-retry/);
  assert.equal(enabling.dialog.submit.disabled, true);
  await assert.rejects(enabling.dialog.options.onSubmit(), /The preview could not be loaded\./);
  assert.deepEqual(globalThis.previewRequests, []);

  // Retry recovers without reopening the dialog.
  globalThis.previewResponses = [preview({ fingerprint: "retry" })];
  enabling.dialog.listeners.click({
    target: { closest: selector => (selector === "[data-retention-retry]" ? {} : null) },
  });
  await new Promise(resolve => setTimeout(resolve, 0));
  assert.equal(enabling.dialog.submit.disabled, false);
  assert.match(enabling.dialog.body.innerHTML, /Current: 30 days/);

  reset(new Error("503 Service Unavailable"));
  const disabling = await open({
    enabled: false,
    retentionDays: 30,
    existingMessage: "Retained indefinitely.",
  });
  await disabling.done;
  assert.match(disabling.dialog.body.innerHTML, /The preview could not be loaded\./);
  assert.equal(disabling.dialog.submit.disabled, false);
  await disabling.dialog.options.onSubmit();
  assert.deepEqual(globalThis.previewRequests, [{
    path: "/settings/retention",
    options: { method: "PUT", body: { enabled: false, retention_days: 30 } },
  }]);
  assert.equal(disabling.saved(), 1);
});

test("a busy preview (429) is a failed preview: Retry is offered and disabling still works", async () => {
  const busy = Object.assign(new Error("Another retention preview is running. Retry shortly."), {
    status: 429,
  });
  reset(busy);
  const enabling = await open({ enabled: true });
  await enabling.done;
  assert.match(enabling.dialog.body.innerHTML, /The preview could not be loaded\./);
  assert.match(enabling.dialog.body.innerHTML, /data-retention-retry/);
  assert.equal(enabling.dialog.submit.disabled, true);
  await assert.rejects(enabling.dialog.options.onSubmit(), /The preview could not be loaded\./);
  assert.deepEqual(globalThis.previewRequests, []);

  // Retrying once the other preview has finished loads the preview normally.
  globalThis.previewResponses = [preview({ fingerprint: "after-busy" })];
  enabling.dialog.listeners.click({
    target: { closest: selector => (selector === "[data-retention-retry]" ? {} : null) },
  });
  await new Promise(resolve => setTimeout(resolve, 0));
  assert.equal(enabling.dialog.submit.disabled, false);
  assert.doesNotMatch(enabling.dialog.body.innerHTML, /could not be loaded/);

  reset(busy);
  const disabling = await open({
    enabled: false,
    retentionDays: 30,
    existingMessage: "Retained indefinitely.",
  });
  await disabling.done;
  assert.match(disabling.dialog.body.innerHTML, /data-retention-retry/);
  assert.equal(disabling.dialog.submit.disabled, false);
  await disabling.dialog.options.onSubmit();
  assert.deepEqual(globalThis.previewRequests, [{
    path: "/settings/retention",
    options: { method: "PUT", body: { enabled: false, retention_days: 30 } },
  }]);
  assert.equal(disabling.saved(), 1);
});

test("escapes all preview values", async () => {
  const hostile = "<img src=x onerror=alert(1)>";
  const html = module.renderRetentionPreview(preview({
    computed_at: hostile,
    next_cleanup_at: hostile,
    proposed: { enabled: true, retention_days: hostile },
    already_eligible: impact({ items: hostile, known_bytes: hostile, pictures: hostile }),
    newly_eligible: impact({ protected_items: hostile, unassigned_items: hostile }),
    last_run: { state: "completed", expired: hostile, skipped: hostile, failed: hostile, finished_at: hostile },
  }));
  assert.doesNotMatch(html, /<img|onerror/);

  reset(preview());
  const { done, dialog } = await open({ existingMessage: hostile });
  assert.doesNotMatch(dialog.options.content, /<img/);
  await done;
  assert.doesNotMatch(dialog.body.innerHTML, /<img/);
  assert.match(dialog.body.innerHTML, /&lt;img/);
});

test("dialog contains no hold wording", async () => {
  const variants = [
    preview(),
    preview({ consequence: "deletes_less", result_state: "partial" }),
    preview({ result_state: "unavailable", already_eligible: null, newly_eligible: null }),
    preview({
      proposed: { enabled: false, retention_days: 30 },
      deletes_on_confirm: false,
      result_state: "not_applicable",
      already_eligible: null,
      newly_eligible: null,
    }),
  ];
  for (const variant of variants) {
    assert.doesNotMatch(module.renderRetentionPreview(variant), /hold|legal|freeze|pause/i);
  }
  reset(new Error("boom"));
  const { done, dialog } = await open();
  await done;
  assert.doesNotMatch(dialog.body.innerHTML, /hold|legal|freeze|pause/i);
});

test("renders the golden API fixture with matching numbers", () => {
  const html = text(module.renderRetentionPreview(golden));
  const { already_eligible: already, newly_eligible: newly } = golden;
  const alreadyCount = already.items + already.pictures;
  const newlyCount = newly.items + newly.pictures;
  const bytes = already.known_bytes + already.picture_bytes + newly.known_bytes + newly.picture_bytes;
  assert.match(html, /Current: 30 days\. Proposed: 7 days\./);
  assert.ok(
    html.includes(
      `Confirming deletes about ${alreadyCount + newlyCount} items (${bytes} B or more): ` +
        `${alreadyCount} already eligible and waiting for cleanup, ${newlyCount} newly eligible.`,
    ),
    html,
  );
  assert.ok(
    html.includes(
      `Includes ${already.unassigned_items + newly.unassigned_items} without an Episode, ` +
        `${already.incomplete_recordings + newly.incomplete_recordings} incomplete recordings and ` +
        `${already.pictures + newly.pictures} event pictures.`,
    ),
  );
  assert.ok(html.includes(`protected (${newly.protected_items} now)`));
});
