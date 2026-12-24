import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

const moduleUrl = source =>
  "data:text/javascript;base64," + Buffer.from(source).toString("base64");

const source = await readFile(
  new URL("../../src/episode/ui/camera-list.js", import.meta.url),
  "utf8",
);

const domUrl = moduleUrl(`
  export function escHtml(value) {
    return String(value ?? "").replace(/[&<>"']/g, ch => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
    }[ch]));
  }
`);
const apiUrl = moduleUrl(`
  export const API = "/api/v1";
  globalThis.cameraApiCalls = globalThis.cameraApiCalls || [];
  export async function api(path) {
    globalThis.cameraApiCalls.push(path);
    return [];
  }
`);
const formatUrl = moduleUrl(`
  export function trunc(value, length) {
    const text = String(value ?? "");
    return text.length > length ? text.slice(0, length - 1) + "…" : text;
  }
  export function titleCase(value) {
    return String(value ?? "").replace(/_/g, " ").replace(/\\b\\w/g, c => c.toUpperCase());
  }
`);
const inventoryUrl = moduleUrl(`
  export function operationalIndicator(state) {
    if (state === "healthy") return "online";
    if (state === "degraded") return "warning";
    if (state === "disabled" || state === "unknown") return "idle";
    return "offline";
  }
`);

const cameraListUrl = moduleUrl(
  source
    .replace('"./dom.js"', JSON.stringify(domUrl))
    .replace('"./api.js"', JSON.stringify(apiUrl))
    .replace('"./format.js"', JSON.stringify(formatUrl))
    .replace('"./inventory-pages.js"', JSON.stringify(inventoryUrl)),
);
const { cameraStatus, renderCameraList, mountCameraList } = await import(cameraListUrl);

test("cameraStatus maps OperationalState to a status dot", () => {
  assert.equal(cameraStatus("healthy"), "online");
  assert.equal(cameraStatus("degraded"), "warning");
  assert.equal(cameraStatus("unavailable"), "offline");
  assert.equal(cameraStatus("disabled"), "offline");
  assert.equal(cameraStatus("unknown"), "offline");
});

test("renderCameraList renders multi-camera checkboxes and selection actions", () => {
  const html = renderCameraList(
    [
      { id: "cam-1", name: "Front", state: "healthy", identity: { model: "DS-2CD" } },
      { id: "cam-2", name: "Back", state: "disabled", identity: {} },
    ],
    "cam-1",
  );
  assert.match(html, /role="group" aria-label="Cameras"/);
  assert.match(html, /data-cam-select="all"/);
  assert.match(html, /data-cam-select="none"/);
  assert.match(html, /data-cam-id="cam-1"/);
  assert.match(html, /data-cam-id="cam-2"/);
  assert.match(html, /data-cam-toggle="cam-1" checked/);
  assert.match(html, /data-cam-toggle="cam-2"/);
  assert.match(html, /class="tl-cam selected"/); // cam-1: selected + healthy (online)
  assert.match(html, /class="tl-cam offline"/); // cam-2: disabled (offline)
  assert.match(html, /Front/);
  assert.match(html, /DS-2CD/);
});

test("renderCameraList shows an empty state when there are no cameras", () => {
  assert.match(renderCameraList([], null), /No cameras configured/);
});

function fakeMount(cameras, selectedIds) {
  const onSelectionCalls = [];
  const selected = selectedIds instanceof Set ? selectedIds : new Set(selectedIds ? [selectedIds] : []);
  const toggles = cameras.map(device => ({
    dataset: { camToggle: device.id },
    checked: selected.has(device.id),
    focus() {},
  }));
  const buttons = cameras.map(device => ({
    dataset: { camId: device.id },
    classList: { toggle(name, active) { this[name] = active; } },
    querySelector(sel) {
      if (sel === ".tl-cam-img") return { src: "", dataset: {} };
      return null;
    },
  }));
  const handlers = {};
  buttons.forEach((button, index) => {
    button.querySelector = sel => {
      if (sel === ".tl-cam-img") return { src: "", dataset: {} };
      if (sel === "[data-cam-toggle]") return toggles[index];
      return null;
    };
  });
  const list = {
    querySelectorAll(sel) {
      if (sel === ".tl-cam") return buttons;
      if (sel === "[data-cam-toggle]") return toggles;
      return [];
    },
    addEventListener(type, fn) { handlers[type] = fn; },
    removeEventListener(type) { delete handlers[type]; },
  };
  const container = {
    innerHTML: "",
    querySelector: sel => sel === ".tl-cam-list" ? list : null,
  };
  const cleanup = mountCameraList(container, {
    cameras,
    selectedIds: selected,
    onSelectionChange: ids => onSelectionCalls.push(ids),
  });
  return { container, buttons, toggles, onSelectionCalls, cleanup, handlers };
}

test("mountCameraList wires checkbox selection and updates selected cameras", () => {
  const cameras = [
    { id: "cam-1", name: "Front", state: "healthy", identity: {} },
    { id: "cam-2", name: "Back", state: "healthy", identity: {} },
  ];
  const { buttons, toggles, onSelectionCalls, handlers, cleanup } = fakeMount(cameras, new Set(["cam-1"]));

  // Simulate including the second camera.
  toggles[1].checked = true;
  handlers.change({ target: { closest: () => toggles[1] } });

  assert.equal(buttons[1].classList.selected, true);
  assert.equal(toggles[1].checked, true);
  assert.equal(buttons[0].classList.selected, true);
  assert.deepEqual([...onSelectionCalls[0]], ["cam-1", "cam-2"]);

  handlers.click({ target: { closest: () => ({ dataset: { camSelect: "none" } }) } });
  assert.equal(buttons[0].classList.selected, false);
  assert.equal(toggles[0].checked, false);
  assert.deepEqual([...onSelectionCalls[1]], []);

  cleanup();
});

test("mountCameraList requests the latest snapshot thumbnail per camera", async () => {
  globalThis.cameraApiCalls = [];
  const cameras = [
    { id: "cam-1", name: "Front", state: "healthy", identity: {} },
    { id: "cam-2", name: "Back", state: "healthy", identity: {} },
  ];
  const { cleanup } = fakeMount(cameras, "cam-1");
  await new Promise(resolve => setTimeout(resolve, 0));
  cleanup();

  assert.deepEqual(globalThis.cameraApiCalls, [
    "/evidence?device_id=cam-1&evidence_type=snapshot&limit=1",
    "/evidence?device_id=cam-2&evidence_type=snapshot&limit=1",
  ]);
});

// EPI-18: camera keyboard navigation is deterministic at every position.
// ArrowUp/ArrowDown move one step and clamp at the ends (no wrap); Home/End jump;
// with nothing focused ArrowDown focuses the first camera and ArrowUp the last.
function expectedFocus(key, index, count) {
  const last = count - 1;
  if (key === "Home") return 0;
  if (key === "End") return last;
  if (index === -1) return key === "ArrowDown" ? 0 : last;
  if (key === "ArrowDown") return Math.min(last, index + 1);
  return Math.max(0, index - 1);
}

for (const count of [1, 2, 3, 5]) {
  test(`camera keys are deterministic at every position with ${count} camera(s)`, () => {
    const cameras = Array.from({ length: count }, (_, i) => ({ id: `cam-${i}`, name: `Cam ${i}`, state: "healthy", identity: {} }));
    const { toggles, handlers, cleanup } = fakeMount(cameras, new Set());
    const previousDocument = globalThis.document;
    globalThis.document = { activeElement: null };
    toggles.forEach(toggle => { toggle.focus = () => { globalThis.document.activeElement = toggle; }; });
    try {
      for (const key of ["ArrowDown", "ArrowUp", "Home", "End"]) {
        for (let start = -1; start < count; start += 1) {
          globalThis.document.activeElement = start === -1 ? null : toggles[start];
          let prevented = false;
          handlers.keydown({ key, preventDefault() { prevented = true; } });
          const landed = toggles.indexOf(globalThis.document.activeElement);
          assert.equal(landed, expectedFocus(key, start, count), `${key} from ${start === -1 ? "nothing" : start} of ${count}`);
          assert.ok(prevented, `${key} is handled, so the page does not scroll`);
        }
      }
    } finally {
      globalThis.document = previousDocument;
      cleanup();
    }
  });
}
