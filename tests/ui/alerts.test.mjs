import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

const moduleUrl = source =>
  "data:text/javascript;base64," + Buffer.from(source).toString("base64");
const source = await readFile(
  new URL("../../src/episode/ui/alerts.js", import.meta.url),
  "utf8",
);
const apiUrl = moduleUrl(`
  export async function api(path) {
    globalThis.alertApiPaths.push(path);
    return globalThis.alertApiHandler(path);
  }
`);
const componentsUrl = moduleUrl(`
  export function pageHeader(value) { return "<header><h2>" + value.title + "</h2></header>"; }
`);
const domUrl = moduleUrl(`
  export function escHtml(value) {
    return String(value ?? "").replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll(">", "&gt;").replaceAll('"', "&quot;");
  }
`);
const formatUrl = moduleUrl(`
  export function fmtShort(value) { return String(value ?? ""); }
  export function plural(value, label) { return value + " " + label + (value === 1 ? "" : "s"); }
  export function titleCase(value) { return String(value ?? "").replaceAll("_", " ").replace(/\\b\\w/g, letter => letter.toUpperCase()); }
  export function trunc(value, length) { return String(value ?? "").slice(0, length); }
`);
const viewUrl = moduleUrl(`
  export function showContent(html) { globalThis.alertHtml = html; }
  export function showError(error) { globalThis.alertError = error; }
  export function showLoading() { globalThis.alertLoading += 1; }
`);

globalThis.alertApiPaths = [];
globalThis.alertHtml = "";
globalThis.alertLoading = 0;
globalThis.alertRetryListener = null;
globalThis.document = {
  querySelector(selector) {
    if (selector !== "[data-alert-retry]" || !globalThis.alertHtml.includes("data-alert-retry")) return null;
    return {
      addEventListener(event, listener) {
        if (event === "click") globalThis.alertRetryListener = listener;
      },
    };
  },
};

const module = await import(moduleUrl(
  source
    .replace('"./api.js"', JSON.stringify(apiUrl))
    .replace('"./components.js"', JSON.stringify(componentsUrl))
    .replace('"./dom.js"', JSON.stringify(domUrl))
    .replace('"./format.js"', JSON.stringify(formatUrl))
    .replace('"./view.js"', JSON.stringify(viewUrl)),
));

function reset(handler) {
  globalThis.alertApiHandler = handler;
  globalThis.alertApiPaths = [];
  globalThis.alertHtml = "";
  globalThis.alertLoading = 0;
  globalThis.alertRetryListener = null;
}

function sampleAlert(id, title = id) {
  return {
    id,
    code: "invalid_hls_playlist",
    title,
    message: "The playlist was empty.",
    created_at: "2026-10-01T10:00:00Z",
    device_id: "camera-one",
    evidence_id: `evidence-${id}`,
  };
}

test("alerts render newest first with evidence and episode links", () => {
  const html = module.renderAlertsPage([
    {
      ...sampleAlert("old", "Older alert"),
      created_at: "2026-10-01T09:00:00Z",
      episode_id: "episode-old",
    },
    {
      ...sampleAlert("new", "Newer alert"),
      episode_id: null,
      ffmpeg_exit_code: 1,
      playlist_validation: { valid: false, error: "No media segments" },
    },
  ]);
  assert.ok(html.indexOf("Newer alert") < html.indexOf("Older alert"));
  assert.match(html, /#evidence\/evidence-new/);
  assert.match(html, /#episode\/episode-old/);
  assert.match(html, /Technical details/);
  assert.match(html, /No media segments/);
  assert.match(html, /href="#system\/alerts"/);
});

test("empty alerts only describe the current view", () => {
  const html = module.renderAlertsPage([]);
  assert.match(html, /No alerts to show for this view/);
  assert.doesNotMatch(html, /operating normally|system health/);
  assert.doesNotMatch(html, /system-alert-row/);
});

test("alerts request a bounded page and preserve query parameters in pagination", async () => {
  reset(async path => path.includes("limit=1") ? [sampleAlert("older")] : Array.from(
    { length: 50 },
    (_, index) => sampleAlert(`page-${index}`),
  ));
  await module.alerts(1, new URLSearchParams("area_id=front-yard"));
  assert.deepEqual(globalThis.alertApiPaths, [
    "/alerts?limit=50&offset=0",
    "/alerts?limit=1&offset=50",
  ]);
  assert.match(globalThis.alertHtml, /Older →/);
  assert.match(globalThis.alertHtml, /#system\/alerts\?area_id=front-yard&amp;page=2/);

  reset(async path => path.includes("limit=1") ? [] : []);
  await module.alerts(2, new URLSearchParams("area_id=front-yard"));
  assert.deepEqual(globalThis.alertApiPaths, ["/alerts?limit=50&offset=50"]);
  assert.match(globalThis.alertHtml, /Page 2/);
});

test("same-page refresh failure keeps its successful results and retry recovers", async () => {
  const parameters = new URLSearchParams("device_id=porch");
  reset(async () => [sampleAlert("saved", "Saved alert")]);
  await module.alerts(1, parameters);
  assert.match(globalThis.alertHtml, /Saved alert/);

  reset(async () => { throw new Error("credentials=must-not-be-rendered"); });
  await module.alerts(1, parameters);
  assert.match(globalThis.alertHtml, /Saved alert/);
  assert.match(globalThis.alertHtml, /Alerts could not be refreshed/);
  assert.match(globalThis.alertHtml, /last successful results for this page and query/);
  assert.match(globalThis.alertHtml, /data-alert-retry/);
  assert.doesNotMatch(globalThis.alertHtml, /credentials=must-not-be-rendered/);
  assert.equal(globalThis.alertLoading, 0);

  const retry = globalThis.alertRetryListener;
  reset(async () => [sampleAlert("recovered", "Recovered alert")]);
  await retry();
  assert.match(globalThis.alertHtml, /Recovered alert/);
  assert.doesNotMatch(globalThis.alertHtml, /could not be refreshed|could not be loaded|Refreshing alerts/);
});

test("initial failure is generic, credential-free, and has an accessible retry", async () => {
  const parameters = new URLSearchParams("page=3&area_id=garage");
  reset(async () => { throw new Error("Authorization: Bearer hidden-token"); });
  await module.alerts(3, parameters);
  assert.match(globalThis.alertHtml, /Alerts could not be loaded/);
  assert.match(globalThis.alertHtml, /Check your connection and try again/);
  assert.match(globalThis.alertHtml, /<button type="button"[^>]*data-alert-retry/);
  assert.match(globalThis.alertHtml, /role="alert"/);
  assert.doesNotMatch(globalThis.alertHtml, /hidden-token|Authorization/);

  const retry = globalThis.alertRetryListener;
  reset(async () => [sampleAlert("recovered-page-three", "Recovered page three")]);
  await retry();
  assert.deepEqual(globalThis.alertApiPaths, ["/alerts?limit=50&offset=100"]);
  assert.match(globalThis.alertHtml, /Recovered page three/);
  assert.doesNotMatch(globalThis.alertHtml, /could not be loaded|data-alert-retry/);
});

test("late page or query responses never replace the currently requested results", async () => {
  let resolveFirst;
  let resolveSecond;
  reset(path => path.includes("offset=0")
    ? new Promise(resolve => { resolveFirst = resolve; })
    : new Promise(resolve => { resolveSecond = resolve; }));

  const first = module.alerts(1, new URLSearchParams("area_id=first"));
  const second = module.alerts(2, new URLSearchParams("area_id=second"));
  resolveSecond([sampleAlert("second", "Second query page two")]);
  await second;
  assert.match(globalThis.alertHtml, /Second query page two/);

  resolveFirst([sampleAlert("first", "First query page one")]);
  await first;
  assert.match(globalThis.alertHtml, /Second query page two/);
  assert.doesNotMatch(globalThis.alertHtml, /First query page one/);
});

test("a superseded same-query response cannot overwrite the cached results", async () => {
  let resolveOlder;
  let resolveNewer;
  let callCount = 0;
  const parameters = new URLSearchParams("race=same-query");
  reset(() => new Promise(resolve => {
    callCount += 1;
    if (callCount === 1) resolveOlder = resolve;
    else resolveNewer = resolve;
  }));

  const olderRequest = module.alerts(1, parameters);
  const newerRequest = module.alerts(1, parameters);
  resolveNewer([sampleAlert("newer", "Newer same-query result")]);
  await newerRequest;
  resolveOlder([sampleAlert("older", "Older same-query result")]);
  await olderRequest;

  reset(async () => { throw new Error("refresh failed"); });
  await module.alerts(1, parameters);
  assert.match(globalThis.alertHtml, /Newer same-query result/);
  assert.match(globalThis.alertHtml, /Alerts could not be refreshed/);
  assert.doesNotMatch(globalThis.alertHtml, /Older same-query result/);
});

test("a late alert response does not replace a different current view", async () => {
  let resolveResponse;
  reset(() => new Promise(resolve => { resolveResponse = resolve; }));
  const pending = module.alerts(1, new URLSearchParams("view=alerts"));
  module.cancelAlertsRequest();
  globalThis.alertHtml = "<main>Current different view</main>";
  resolveResponse([sampleAlert("late", "Late alert result")]);
  await pending;
  assert.equal(globalThis.alertHtml, "<main>Current different view</main>");
});

test("a failed query never borrows a different query's cached page", async () => {
  reset(async () => [sampleAlert("other-query", "Other query result")]);
  await module.alerts(1, new URLSearchParams("status=old"));

  reset(async () => { throw new Error("private failure detail"); });
  await module.alerts(1, new URLSearchParams("status=current"));
  assert.match(globalThis.alertHtml, /Alerts could not be loaded/);
  assert.doesNotMatch(globalThis.alertHtml, /Other query result|private failure detail/);
});

test("a malformed response is an error rather than a successful empty result", async () => {
  reset(async () => ({ alerts: [] }));
  await module.alerts(1, new URLSearchParams("response=malformed"));
  assert.match(globalThis.alertHtml, /Alerts could not be loaded/);
  assert.doesNotMatch(globalThis.alertHtml, /No alerts to show for this view/);
});

const POISON = `"><img src=x onerror=alert(1)> & 'q'`;
const assertInert = html => {
  assert.doesNotMatch(html, /<img src=x/i, "no injected element");
  assert.doesNotMatch(html, /"\s*onerror=/i, "no injected attribute");
  assert.doesNotMatch(html, /&amp;(?:amp|lt|gt|quot|#039|#39);/i, "nothing is double-escaped");
};

test("alert rows and the alerts page escape hostile values exactly once", () => {
  const html = module.renderAlertsPage([{
    id: POISON, severity: "warning", code: POISON, title: POISON, message: POISON,
    created_at: "2026-10-01T09:00:00Z", device_id: POISON, episode_id: POISON, evidence_id: POISON,
    playlist_validation: { valid: false, error: POISON },
    ffmpeg_exit_code: 1,
  }]);
  assertInert(html);
});
