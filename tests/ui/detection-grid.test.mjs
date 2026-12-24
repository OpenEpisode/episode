import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

const moduleUrl = source =>
  "data:text/javascript;base64," + Buffer.from(source).toString("base64");

const source = await readFile(
  new URL("../../src/episode/ui/detection-grid.js", import.meta.url),
  "utf8",
);

// Stub dom.js
const domUrl = moduleUrl(`
  export function escHtml(value) {
    return String(value)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }
`);

// Stub format.js
const formatUrl = moduleUrl(`
  export function fmtTime(value) {
    if (!value) return "—";
    const date = new Date(value);
    const pad = v => String(v).padStart(2, "0");
    return pad(date.getHours()) + ":" + pad(date.getMinutes()) + ":" + pad(date.getSeconds());
  }
`);

const gridUrl = moduleUrl(
  source
    .replace('"./dom.js"', JSON.stringify(domUrl))
    .replace('"./format.js"', JSON.stringify(formatUrl)),
);

const {
  PAGE_SIZE,
  DEFAULT_DETECTION_LIMIT,
  DETECTION_LIMIT_OPTIONS,
  DETECTION_TYPE_LABELS,
  filterDetections,
  limitDetections,
  relativeTime,
  renderDetectionTile,
  renderFilterBar,
  renderDetectionGrid,
  mountDetectionGrid,
} = await import(gridUrl);

const NOW = 1700000000000;
const DET_A = { id: "ev-1", type: "human_detection", time: NOW - 30000, snapshot: { id: "snap-1" } };
const DET_B = { id: "ev-2", type: "vehicle_detection", time: NOW - 60000, snapshot: null };
const DET_C = { id: "ev-3", type: "motion_detection", time: NOW - 120000 };

test("detection count defaults to 50 with supported limits", () => {
  assert.equal(PAGE_SIZE, 50);
  assert.equal(DEFAULT_DETECTION_LIMIT, 50);
  assert.deepEqual(DETECTION_LIMIT_OPTIONS, [25, 50, 100, 200, "ALL"]);
});

test("DETECTION_TYPE_LABELS maps canonical types to display labels", () => {
  assert.equal(DETECTION_TYPE_LABELS.human_detection, "Person");
  assert.equal(DETECTION_TYPE_LABELS.vehicle_detection, "Vehicle");
  assert.equal(DETECTION_TYPE_LABELS.motion_detection, "Motion");
  assert.equal(DETECTION_TYPE_LABELS.doorbell, "Doorbell");
  assert.equal(DETECTION_TYPE_LABELS.door_access, "Door");
  assert.equal(DETECTION_TYPE_LABELS.tamper_detection, "Tamper");
  assert.equal(DETECTION_TYPE_LABELS.manual_trigger, "Manual");
});

test("filterDetections returns only matching types", () => {
  const all = new Set(Object.keys(DETECTION_TYPE_LABELS));
  assert.equal(filterDetections([DET_A, DET_B, DET_C], all).length, 3);
  const onlyHuman = new Set(["human_detection"]);
  const result = filterDetections([DET_A, DET_B, DET_C], onlyHuman);
  assert.equal(result.length, 1);
  assert.equal(result[0].id, "ev-1");
});

test("filterDetections handles empty and null input", () => {
  assert.deepEqual(filterDetections([], new Set(["human_detection"])), []);
  assert.deepEqual(filterDetections(null, new Set(["human_detection"])), []);
  assert.deepEqual(filterDetections(undefined, new Set(["human_detection"])), []);
});

test("filterDetections can restrict results to a selected time interval", () => {
  const all = new Set(Object.keys(DETECTION_TYPE_LABELS));
  const result = filterDetections([DET_A, DET_B, DET_C], all, NOW, {
    start: NOW - 80000,
    end: NOW - 40000,
  });
  assert.deepEqual(result.map(detection => detection.id), ["ev-2"]);
  assert.ok(renderDetectionGrid([], all, NOW, {
    timeRange: { start: NOW - 80000, end: NOW - 40000 },
  }).includes("No detections in the selected period"));
});

test("limitDetections keeps newest grouped results after filtering", () => {
  const all = new Set(Object.keys(DETECTION_TYPE_LABELS));
  const detections = Array.from({ length: 75 }, (_, index) => ({
    id: `ev-${index}`,
    type: index % 2 ? "vehicle_detection" : "human_detection",
    time: NOW - index * 1000,
  }));
  const filtered = filterDetections(detections, new Set(["human_detection"]), NOW);
  const limited = limitDetections(filtered, 25);
  assert.equal(filtered.length, 38);
  assert.equal(limited.length, 25);
  assert.equal(limited[0].id, "ev-0");
  assert.equal(limited.at(-1).id, "ev-48");
  assert.equal(limitDetections(filtered, "ALL").length, filtered.length);
  assert.equal(limitDetections(filtered, 100).length, filtered.length);
  assert.ok(all.has(limited[0].type));
});

test("relativeTime formats seconds, minutes, hours, days", () => {
  assert.equal(relativeTime(NOW, NOW), "0s ago");
  assert.equal(relativeTime(NOW - 30000, NOW), "30s ago");
  assert.equal(relativeTime(NOW - 60000, NOW), "1m ago");
  assert.equal(relativeTime(NOW - 120000, NOW), "2m ago");
  assert.equal(relativeTime(NOW - 3600000, NOW), "1h ago");
  assert.equal(relativeTime(NOW - 7200000, NOW), "2h ago");
  assert.equal(relativeTime(NOW - 86400000, NOW), "1d ago");
  assert.equal(relativeTime(NOW + 5000, NOW), "upcoming");
});

test("renderDetectionTile produces a button with overlays", () => {
  const html = renderDetectionTile({ ...DET_A, nowMs: NOW });
  assert.ok(html.includes('class="tl-det-tile"'));
  assert.ok(html.includes('data-det-id="ev-1"'));
  assert.ok(html.includes(`data-det-time="${DET_A.time}"`));
  assert.ok(html.includes('data-det-type="human_detection"'));
  assert.ok(html.includes("30s ago"));
  assert.ok(html.includes("Person"));
  assert.ok(html.includes("/api/v1/evidence/snap-1/thumbnail"));
  assert.ok(html.includes('loading="lazy"'));
  assert.ok(html.includes('class="tl-det-time"'));
  assert.ok(html.includes('class="tl-det-type"'));
});

test("renderDetectionTile hides the thumbnail when no media is associated", () => {
  const html = renderDetectionTile({ ...DET_B, nowMs: NOW });
  assert.ok(html.includes('data-det-id="ev-2"'));
  assert.ok(!html.includes("<img"));
  assert.ok(!html.includes("tl-det-thumb"));
  assert.ok(!html.includes("icons.svg#activity"));
  assert.ok(html.includes('class="tl-det-time"'));
  assert.ok(html.includes("Vehicle"));
});

test("renderDetectionTile removes the thumbnail block when the image fails to load", () => {
  const html = renderDetectionTile({ ...DET_A, nowMs: NOW });
  assert.ok(html.includes("this.parentElement.remove()"));
});

test("renderFilterBar produces toggle buttons with active state", () => {
  const types = ["human_detection", "vehicle_detection"];
  const active = new Set(["human_detection"]);
  const html = renderFilterBar(types, active);
  assert.ok(html.includes('role="group"'));
  assert.ok(html.includes('class="tl-det-filter active" data-filter="human_detection"'));
  assert.ok(html.includes('class="tl-det-filter" data-filter="vehicle_detection"'));
  assert.ok(html.includes('aria-pressed="true"'));
  assert.ok(html.includes('aria-pressed="false"'));
});

test("renderDetectionGrid shows newest tiles first up to visibleCount with sentinel", () => {
  const all = new Set(Object.keys(DETECTION_TYPE_LABELS));
  const html = renderDetectionGrid([DET_A, DET_B, DET_C], all, NOW, { visibleCount: 2 });
  assert.ok(html.includes('role="grid"'));
  assert.ok(html.includes('data-det-id="ev-1"'));
  assert.ok(html.includes('data-det-id="ev-2"'));
  assert.ok(!html.includes('data-det-id="ev-3"'));
  assert.ok(html.includes('data-det-sentinel'));
});

test("renderDetectionGrid shows empty state when no detections match", () => {
  const all = new Set(Object.keys(DETECTION_TYPE_LABELS));
  const html = renderDetectionGrid([], all, NOW);
  assert.ok(html.includes('class="tl-det-empty"'));
  assert.ok(html.includes("No detections"));
});

test("renderDetectionGrid respects active filters", () => {
  const onlyVehicle = new Set(["vehicle_detection"]);
  const html = renderDetectionGrid([DET_A, DET_B, DET_C], onlyVehicle, NOW);
  assert.ok(!html.includes('data-det-id="ev-1"'));
  assert.ok(html.includes('data-det-id="ev-2"'));
  assert.ok(!html.includes('data-det-id="ev-3"'));
});

test("renderDetectionGrid with ALL renders every matching detection", () => {
  const detections = Array.from({ length: 300 }, (_, index) => ({
    id: `human-${index}`,
    type: "human_detection",
    time: NOW - index * 1000,
  }));
  const html = renderDetectionGrid(detections, new Set(["human_detection"]), NOW, {
    limit: "ALL",
  });
  // ALL must not be capped at the default page size (50): every tile shows.
  assert.equal((html.match(/data-det-id=/g) || []).length, 300);
  assert.ok(html.includes('data-det-id="human-0"'));
  assert.ok(html.includes('data-det-id="human-299"'));
  assert.ok(!html.includes("data-det-sentinel"));
});

test("renderDetectionGrid applies the count limit after filters", () => {
  const detections = Array.from({ length: 60 }, (_, index) => ({
    id: `human-${index}`,
    type: "human_detection",
    time: NOW - index * 1000,
  }));
  const html = renderDetectionGrid(detections, new Set(["human_detection"]), NOW, {
    limit: 25,
    visibleCount: 10,
  });
  assert.equal((html.match(/data-det-id=/g) || []).length, 10);
  assert.ok(!html.includes('data-det-id="human-25"'));
  assert.ok(html.includes("data-det-sentinel"));
});

test("VIRTUAL_THRESHOLD is 200", async () => {
  const { VIRTUAL_THRESHOLD } = await import(gridUrl);
  assert.equal(VIRTUAL_THRESHOLD, 200);
});

test("renderDetectionTile includes data-det-time on time span", () => {
  const html = renderDetectionTile({ ...DET_A, nowMs: NOW });
  assert.ok(html.includes(`data-det-time="${DET_A.time}"`));
});

test("mountDetectionGrid enables a newly seen event type and keeps the operator's choice", () => {
  const originals = {
    IntersectionObserver: globalThis.IntersectionObserver,
    setInterval: globalThis.setInterval,
    clearInterval: globalThis.clearInterval,
  };
  globalThis.IntersectionObserver = class { observe() {} disconnect() {} };
  globalThis.setInterval = () => 1;
  globalThis.clearInterval = () => {};
  const container = {
    innerHTML: "",
    addEventListener() {},
    removeEventListener() {},
    querySelector: () => null,
    querySelectorAll: () => [],
  };
  const unrecognized = {
    id: "ev-u", type: "unrecognized", time: NOW - 5000, deviceId: "cam",
    event: { id: "ev-u", event_type: "unrecognized" }, snapshot: { id: "snap-u" },
  };
  const changes = [];
  try {
    const grid = mountDetectionGrid(container, {
      detections: [unrecognized],
      activeFilters: new Set(Object.keys(DETECTION_TYPE_LABELS)),
      nowMs: NOW,
      onFilterChange: filters => changes.push([...filters]),
    });
    assert.ok(container.innerHTML.includes("snap-u/thumbnail"), "the unrecognized snapshot is shown");
    assert.ok(container.innerHTML.includes('data-filter="unrecognized" aria-pressed="true"'));
    assert.equal(changes.length, 1);
    assert.ok(changes[0].includes("unrecognized"));

    // The operator turns it off; a later refresh must not turn it back on.
    grid.setFilters(new Set(Object.keys(DETECTION_TYPE_LABELS)));
    grid.update([unrecognized]);
    assert.ok(!container.innerHTML.includes("snap-u/thumbnail"));
    assert.ok(container.innerHTML.includes('data-filter="unrecognized" aria-pressed="false"'));
    assert.equal(changes.length, 1);
    grid.cleanup();
  } finally {
    for (const [key, value] of Object.entries(originals)) {
      if (value === undefined) delete globalThis[key];
      else globalThis[key] = value;
    }
  }
});

// EPI-18: Enter on a detection tile (a <button>) must activate it exactly once. The
// handler clicks the tile itself, so it has to cancel the browser's own Enter
// activation, otherwise the action fires twice.
test("Enter on a detection tile activates it once and cancels the native activation", () => {
  const originals = { IntersectionObserver: globalThis.IntersectionObserver, setInterval: globalThis.setInterval, clearInterval: globalThis.clearInterval };
  globalThis.IntersectionObserver = class { observe() {} disconnect() {} };
  globalThis.setInterval = () => 1;
  globalThis.clearInterval = () => {};
  const handlers = {};
  const tile = { clicks: 0, click() { this.clicks += 1; }, focus() {} };
  tile.closest = selector => (selector === "[data-det-id]" ? tile : null);
  const container = {
    innerHTML: "",
    addEventListener(type, fn) { handlers[type] = fn; },
    removeEventListener() {},
    querySelector: () => null,
    querySelectorAll: selector => (selector === "[data-det-id]" ? [tile] : []),
  };
  try {
    const grid = mountDetectionGrid(container, { detections: [DET_A], activeFilters: new Set(Object.keys(DETECTION_TYPE_LABELS)), nowMs: NOW });
    let prevented = false;
    handlers.keydown({ key: "Enter", target: tile, preventDefault() { prevented = true; } });
    assert.equal(tile.clicks, 1, "the tile is activated");
    assert.equal(prevented, true, "the browser's own Enter activation is cancelled");
    grid.cleanup();
  } finally {
    for (const [key, value] of Object.entries(originals)) {
      if (value === undefined) delete globalThis[key];
      else globalThis[key] = value;
    }
  }
});
