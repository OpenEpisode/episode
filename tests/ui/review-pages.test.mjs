import assert from "node:assert/strict";
import test from "node:test";
import { loadUi } from "./_load-ui.mjs";

globalThis.window = {
  setInterval() { return 0; }, setTimeout() { return 0; }, clearInterval() {}, clearTimeout() {},
  addEventListener() {}, removeEventListener() {}, location: { hash: "" },
};
const dummyElement = () => ({
  innerHTML: "", textContent: "", className: "", hidden: false, dataset: {},
  classList: { add() {}, remove() {}, toggle() {} }, setAttribute() {}, addEventListener() {},
  querySelector() { return null; }, querySelectorAll() { return []; },
});
globalThis.document = {
  addEventListener() {}, getElementById: dummyElement, querySelector: dummyElement,
  querySelectorAll() { return []; }, body: dummyElement(),
};
globalThis.location = { hash: "" };
class NoopObserver { observe() {} unobserve() {} disconnect() {} }
globalThis.ResizeObserver = NoopObserver;
globalThis.IntersectionObserver = NoopObserver;
globalThis.MutationObserver = NoopObserver;
globalThis.requestAnimationFrame = () => 0;
globalThis.cancelAnimationFrame = () => {};
globalThis.reviewHtml = "";
globalThis.reviewError = null;
globalThis.reviewResponses = () => [];

const module = await loadUi("review-pages.js", {
  "api.js": `
    export const API = "/api/v1";
    export async function api(path) { return globalThis.reviewResponses(path); }
    export async function apiAll(path) { return globalThis.reviewResponses(path) ?? []; }
    export async function apiRequest() { return null; }
    export async function apiBlob() { return new Blob([]); }
  `,
  "view.js": `
    export function showLoading() {}
    export function showError(error) { globalThis.reviewError = error; }
    export function showContent(html) { globalThis.reviewHtml = html; }
    export function toggleCollapse() {}
  `,
});

const POISON = `"><img src=x onerror=alert(1)> & 'q'`;
const DATES = ["timestamp", "start_time", "end_time", "last_event_time", "created_at", "received_at", "evaluated_at", "expired_at"];
const ENUMS = ["event_type", "evidence_type", "mime_type", "transport", "event_state", "state"];
let KEEP = new Set([...DATES, ...ENUMS]);
const poison = (value, key = "") => {
  if (typeof value === "string") return KEEP.has(key) ? value : value + POISON;
  if (Array.isArray(value)) return value.map(item => poison(item, key));
  if (value && typeof value === "object") {
    return Object.fromEntries(Object.entries(value).map(([name, item]) => [name, poison(item, name)]));
  }
  return value;
};

let fixtures;
const buildFixtures = () => {
  const area = poison({ id: "yard", name: "Yard", location: "Back", enabled: true });
  const device = poison({ id: "cam", name: "Camera", device_type: "camera", area_id: "yard", enabled: true,
  identity: { manufacturer: "Acme", model: "X" }, integrations: [], capabilities: ["video"] });
  const episodeRow = poison({ id: "ep1", primary_area_id: "yard", start_time: "2026-08-10T12:08:40Z",
  end_time: "2026-08-10T12:10:00Z", state: "closed", event_count: 2, device_ids: ["cam"], trigger_type: "motion" });
  const eventRow = poison({ id: "e1", timestamp: "2026-08-10T12:09:11Z", event_type: "motion", event_state: "active",
  device_id: "cam", area_id: "yard", episode_id: "ep1", source: "camera", sources: ["camera"], title: "Motion",
  metadata: { label: "x", unlock_outcome: "ok" }, participation: { allowed: true } });
  const snapshot = poison({ id: "snap", device_id: "cam", area_id: "yard", event_id: "e1", episode_id: "ep1",
  timestamp: "2026-08-10T12:09:12Z", evidence_type: "snapshot", mime_type: "image/jpeg", metadata: { origin: "ftp", label: "x" } });
  const recording = poison({ id: "rec", device_id: "cam", episode_id: "ep1", timestamp: "2026-08-10T12:08:47Z",
  evidence_type: "recording", mime_type: "video/mp4", byte_size: 1024, metadata: { duration_seconds: 5, format: "hls-fmp4" } });
  const receipt = poison({ id: "r1", event_id: "e1", source: "camera", transport: "http", status: "accepted",
  created_at: "2026-08-10T12:09:11Z", artifact_url: "/api/v1/receipts/r1/artifact", metadata: { plugin_id: "p" } });

  fixtures = { area, device, episodeRow, eventRow, snapshot, recording, receipt };
};
buildFixtures();

const responses = path => {
  const { area, device, episodeRow, eventRow, snapshot, recording, receipt } = fixtures;
  const route = path.split("?")[0];
  if (route === "/areas") return [area];
  if (route === "/devices") return [device];
  if (route === "/episodes") return [episodeRow];
  if (route === "/covers") return {};
  if (/^\/episodes\/[^/]+$/.test(route)) return episodeRow;
  if (/^\/episodes\/[^/]+\/events$/.test(route)) return [eventRow];
  if (/^\/episodes\/[^/]+\/evidence$/.test(route)) return [snapshot, recording];
  if (/^\/episodes\/[^/]+\/current-views$/.test(route)) return [];
  if (/^\/events\/[^/]+$/.test(route)) return eventRow;
  if (/^\/events\/[^/]+\/closest-snapshot$/.test(route)) return snapshot;
  if (route === "/receipts") return [receipt];
  if (route === "/evidence") return [snapshot, recording];
  if (/^\/evidence\/[^/]+$/.test(route)) return snapshot;
  if (/^\/evidence\/[^/]+\/closest-event$/.test(route)) return eventRow;
  return [];
};

async function render(name, run) {
  globalThis.reviewHtml = "";
  globalThis.reviewError = null;
  globalThis.reviewResponses = responses;
  await run();
  assert.equal(globalThis.reviewError, null, `${name}: no error (${globalThis.reviewError?.message ?? globalThis.reviewError})`);
  return globalThis.reviewHtml;
}

for (const [name, run] of [
  ["episodes", () => module.episodes(1)],
  ["episode", () => module.episode("ep1")],
  ["event", () => module.event("e1")],
  ["evidence", () => module.evidence("", 1, new URLSearchParams())],
  ["evidenceDetail", () => module.evidenceDetail("snap")],
]) {
  test(`${name} page escapes hostile API text exactly once`, async () => {
    const html = await render(name, run);
    assert.ok(html.length > 200, `${name} rendered`);
    assert.match(html, /&lt;img src=x/i, `${name}: the hostile text is shown, escaped`);
    assert.doesNotMatch(html, /<img src=x/i, `${name}: no injected element`);
    assert.doesNotMatch(html.replace(/\sonerror="[^"]*"/g, ""), /"\s*onerror=/i, `${name}: no injected attribute`);
    assert.doesNotMatch(html, /&amp;(?:amp|lt|gt|quot|#039|#39);/i, `${name}: nothing double-escaped`);
  });
}

test("pages also stay inert when enum-like fields (types, states, transports) are hostile", async () => {
  KEEP = new Set(DATES);
  buildFixtures();
  try {
    for (const [name, run] of [
      ["episodes", () => module.episodes(1)],
      ["episode", () => module.episode("ep1")],
      ["event", () => module.event("e1")],
      ["evidence", () => module.evidence("", 1, new URLSearchParams())],
      ["evidenceDetail", () => module.evidenceDetail("snap")],
    ]) {
      const html = await render(name, run);
      assert.ok(html.length > 100, `${name} rendered`);
      assert.doesNotMatch(html, /<img src=x/i, `${name}: no injected element`);
      assert.doesNotMatch(html.replace(/\sonerror="[^"]*"/g, ""), /"\s*onerror=/i, `${name}: no injected attribute`);
      assert.doesNotMatch(html, /&amp;(?:amp|lt|gt|quot|#039|#39);/i, `${name}: nothing double-escaped`);
    }
  } finally {
    KEEP = new Set([...DATES, ...ENUMS]);
    buildFixtures();
  }
});
