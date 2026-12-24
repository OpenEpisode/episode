import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

const moduleUrl = source =>
  "data:text/javascript;base64," + Buffer.from(source).toString("base64");

const source = await readFile(
  new URL("../../src/episode/ui/player-controls.js", import.meta.url),
  "utf8",
);

// Stub media-player.js (imported by player-controls.js).
const mediaUrl = moduleUrl(`
  export function attachMediaSource(video, url, opts) {
    globalThis.mediaAttachCalls = globalThis.mediaAttachCalls || [];
    globalThis.mediaAttachCalls.push({ url, live: opts?.live });
    globalThis.mediaStateCallbacks = globalThis.mediaStateCallbacks || [];
    if (opts?.onState) globalThis.mediaStateCallbacks.push(opts.onState);
    opts?.onState?.({ state: "loading", message: "Loading recording…" });
    return () => {};
  }
  export function evidenceMediaUrl(evidence) {
    return evidence?.metadata?.format === "hls-fmp4"
      ? "/api/v1/recordings/" + encodeURIComponent(evidence.id) + "/index.m3u8"
      : "/api/v1/evidence/" + encodeURIComponent(evidence.id) + "/file";
  }
  export function updateMediaStatus(el, opts) {
    if (el) {
      const visible = !["ready", "idle"].includes(opts.state);
      el.className = "media-playback-status media-state-" + opts.state + (visible ? "" : " hidden");
      el.textContent = opts.message || "";
    }
  }
`);

const playerUrl = moduleUrl(
  source.replace('"./media-player.js?v=8"', JSON.stringify(mediaUrl)),
);

const {
  seekOffset,
  findSegment,
  formatTime,
  renderControls,
  mountPlayer,
  SPEEDS,
  replaceKeepingFocus,
} = await import(playerUrl);

const SEG_A = { start: 1000, end: 5000, id: "seg-a", metadata: { format: "hls-fmp4" } };
const SEG_B = { start: 8000, end: 12000, id: "seg-b", metadata: { format: "hls-fmp4" } };

test("seekOffset returns 0 when playhead is before segment start", () => {
  assert.equal(seekOffset(500, 1000), 0);
  assert.equal(seekOffset(0, 1000), 0);
});

test("seekOffset returns correct seconds when playhead is inside segment", () => {
  assert.equal(seekOffset(3000, 1000), 2); // 2 s in
  assert.equal(seekOffset(1000, 1000), 0); // at start
  assert.equal(seekOffset(4999, 1000), 3.999); // near end
});

test("seekOffset clamps to 0 for negative offsets", () => {
  assert.equal(seekOffset(500, 1000), 0);
  assert.equal(seekOffset(-100, 0), 0);
});

test("findSegment returns the containing segment", () => {
  assert.equal(findSegment([SEG_A, SEG_B], 3000), SEG_A);
  assert.equal(findSegment([SEG_A, SEG_B], 9000), SEG_B);
});

test("findSegment returns nearest segment when between gaps", () => {
  // 6500 is 1500 from A.end (5000) and 1500 from B.start (8000) → either is fine
  const result = findSegment([SEG_A, SEG_B], 6500);
  assert.ok(result === SEG_A || result === SEG_B);
  // 5100 is 100 from A.end and 2900 from B.start → A
  assert.equal(findSegment([SEG_A, SEG_B], 5100), SEG_A);
  // 7900 is 2900 from A.end and 100 from B.start → B
  assert.equal(findSegment([SEG_A, SEG_B], 7900), SEG_B);
});

test("findSegment returns null for empty segments", () => {
  assert.equal(findSegment([], 3000), null);
  assert.equal(findSegment(null, 3000), null);
  assert.equal(findSegment(undefined, 3000), null);
});

test("formatTime formats seconds correctly", () => {
  assert.equal(formatTime(0), "0:00");
  assert.equal(formatTime(5), "0:05");
  assert.equal(formatTime(60), "1:00");
  assert.equal(formatTime(65), "1:05");
  assert.equal(formatTime(3600), "1:00:00");
  assert.equal(formatTime(3665), "1:01:05");
  assert.equal(formatTime(-1), "0:00");
  assert.equal(formatTime(NaN), "0:00");
});

test("SPEEDS contains the expected playback rates", () => {
  assert.deepEqual(SPEEDS, [0.5, 1, 2, 4, 8, 16]);
});

test("renderControls produces a toolbar with all buttons", () => {
  const html = renderControls({ isPlaying: false, speed: 1 });
  assert.ok(html.includes('role="toolbar"'));
  assert.ok(html.includes('data-ctl="playpause"'));
  assert.ok(html.includes('data-ctl="back10"'));
  assert.ok(html.includes('data-ctl="fwd10"'));
  assert.ok(html.includes('data-ctl="speed"'));
  assert.ok(html.includes('data-ctl="mute"'));
  assert.ok(html.includes('data-ctl="fullscreen"'));
  assert.ok(html.includes('data-ctl="export"'));
  assert.ok(!html.includes('data-ctl="live"'));
  assert.ok(html.includes('data-ctl-time'));
  // Play icon when not playing
  assert.ok(html.includes('icons.svg#play'));
  assert.ok(!html.includes('icons.svg#pause'));
});

test("renderControls toggles play/pause icon and active states", () => {
  const playing = renderControls({ isPlaying: true, isMuted: true, speed: 4 });
  assert.ok(playing.includes('icons.svg#pause'));
  assert.ok(!playing.includes('icons.svg#play'));
  assert.ok(playing.includes('class="tl-ctl-btn active" data-ctl="mute"'));
  assert.ok(playing.includes('value="4" selected'));
  assert.ok(!playing.includes('data-ctl="live"'));
});

test("clicking the video gives it keyboard focus for playback shortcuts", () => {
  const listeners = new Map();
  const focusCalls = [];
  const video = {
    paused: true,
    currentTime: 0,
    playbackRate: 1,
    muted: false,
    addEventListener: (type, listener) => listeners.set(type, listener),
    removeEventListener: type => listeners.delete(type),
    focus: options => focusCalls.push(options),
    removeAttribute() {},
    load() {},
  };
  const classList = { add() {}, remove() {} };
  const emptyMessage = { textContent: "" };
  const empty = { classList, querySelector: () => emptyMessage };
  const controls = { addEventListener() {}, querySelector: () => null, innerHTML: "" };
  const episodeLink = { classList };
  const stage = { offsetHeight: 0, style: { removeProperty() {} } };
  const container = {
    innerHTML: "",
    querySelector(selector) {
      return {
        ".tl-player-video": video,
        ".tl-media-status": {},
        ".tl-controls-wrap": controls,
        ".tl-player-empty": empty,
        ".tl-episode-link": episodeLink,
        ".tl-player-stage": stage,
      }[selector] || null;
    },
  };
  const oldGlobals = {
    document: globalThis.document,
    setInterval: globalThis.setInterval,
    clearInterval: globalThis.clearInterval,
  };
  globalThis.document = {
    fullscreenElement: null,
    addEventListener() {},
    removeEventListener() {},
  };
  globalThis.setInterval = () => 1;
  globalThis.clearInterval = () => {};

  try {
    const player = mountPlayer(container);
    assert.match(container.innerHTML, /<video[^>]*tabindex="0"/);
    listeners.get("click")();
    assert.deepEqual(focusCalls, [{ preventScroll: true }]);
    player.cleanup();
    assert.equal(listeners.has("click"), false);
  } finally {
    for (const [key, value] of Object.entries(oldGlobals)) {
      if (value === undefined) delete globalThis[key];
      else globalThis[key] = value;
    }
  }
});

test("clearing the selected recording hides stale loading status", () => {
  const listeners = new Map();
  const video = {
    paused: true,
    currentTime: 0,
    playbackRate: 1,
    muted: false,
    addEventListener: (type, listener) => listeners.set(type, listener),
    removeEventListener: type => listeners.delete(type),
    focus() {},
    pause() { this.paused = true; },
    removeAttribute() {},
    load() {},
  };
  const status = { className: "hidden", textContent: "" };
  const classList = { add() {}, remove() {} };
  const emptyMessage = { textContent: "" };
  const empty = { classList, querySelector: () => emptyMessage };
  const controls = { addEventListener() {}, querySelector: () => null, innerHTML: "" };
  const episodeLink = { classList };
  const stage = { offsetHeight: 0, style: { removeProperty() {} } };
  const container = {
    innerHTML: "",
    querySelector(selector) {
      return {
        ".tl-player-video": video,
        ".tl-media-status": status,
        ".tl-controls-wrap": controls,
        ".tl-player-empty": empty,
        ".tl-episode-link": episodeLink,
        ".tl-player-stage": stage,
      }[selector] || null;
    },
  };
  const oldGlobals = {
    document: globalThis.document,
    setInterval: globalThis.setInterval,
    clearInterval: globalThis.clearInterval,
    mediaStateCallbacks: globalThis.mediaStateCallbacks,
  };
  globalThis.mediaStateCallbacks = [];
  globalThis.document = {
    fullscreenElement: null,
    addEventListener() {},
    removeEventListener() {},
  };
  globalThis.setInterval = () => 1;
  globalThis.clearInterval = () => {};

  try {
    const player = mountPlayer(container);
    player.loadSegment(SEG_A, SEG_A.start);
    const staleStateCallback = globalThis.mediaStateCallbacks.at(-1);
    assert.match(status.className, /media-state-loading/);
    assert.equal(status.textContent, "Loading recording…");

    player.loadSegment(null);
    player.setEmptyMessage("No recordings available for the selected cameras");
    assert.match(status.className, /media-state-idle hidden/);
    assert.equal(status.textContent, "");
    assert.equal(emptyMessage.textContent, "No recordings available for the selected cameras");
    staleStateCallback({ state: "loading", message: "Loading recording…" });
    assert.match(status.className, /media-state-idle hidden/);
    assert.equal(status.textContent, "");
    player.cleanup();
  } finally {
    for (const [key, value] of Object.entries(oldGlobals)) {
      if (value === undefined) delete globalThis[key];
      else globalThis[key] = value;
    }
  }
});

// EPI-18: the control bar exposes toggle state and keeps keyboard focus across re-renders.
test("fullscreen is a toggle button that exposes its pressed state", () => {
  assert.match(renderControls({ isFullscreen: false }), /data-ctl="fullscreen"[^>]*aria-pressed="false"/);
  assert.match(renderControls({ isFullscreen: true }), /data-ctl="fullscreen"[^>]*aria-pressed="true"/);
});

test("play and mute expose their state through their accessible name", () => {
  assert.match(renderControls({ isPlaying: false }), /data-ctl="playpause" aria-label="Play"/);
  assert.match(renderControls({ isPlaying: true }), /data-ctl="playpause" aria-label="Pause"/);
  assert.match(renderControls({ isMuted: false }), /data-ctl="mute"[^>]*aria-label="Mute"/);
  assert.match(renderControls({ isMuted: true }), /data-ctl="mute"[^>]*aria-label="Unmute"/);
});

test("re-rendering the bar returns focus to the same control", () => {
  const made = new Map();
  const control = name => {
    const element = { dataset: { ctl: name }, focused: false, focus() { this.focused = true; globalThis.document.activeElement = this; } };
    made.set(name, element);
    return element;
  };
  let focusedOld = control("speed");
  const wrap = {
    _html: "",
    contains: node => node === focusedOld,
    querySelector: selector => made.get(selector.match(/data-ctl="([^"]+)"/)?.[1]) ?? null,
    set innerHTML(value) { this._html = value; made.clear(); control("playpause"); control("speed"); control("mute"); },
    get innerHTML() { return this._html; },
  };
  const previous = globalThis.document;
  globalThis.document = { activeElement: focusedOld };
  try {
    replaceKeepingFocus(wrap, "<new/>");
    assert.equal(globalThis.document.activeElement, made.get("speed"), "the speed select is focused again");
    assert.equal(made.get("speed").focused, true);
    assert.equal(made.get("playpause").focused, false, "other controls are untouched");

    // Focus elsewhere on the page must not be pulled into the bar.
    const outside = { dataset: {} };
    globalThis.document.activeElement = outside;
    replaceKeepingFocus(wrap, "<again/>");
    assert.equal(globalThis.document.activeElement, outside);
  } finally {
    globalThis.document = previous;
  }
});

// EPI-18: the real control bar keeps focus when a click or a change re-renders it.
test("mute click and speed change leave keyboard focus on the same control", () => {
  const handlers = {};
  const buttons = new Map();
  const video = {
    paused: true, currentTime: 0, playbackRate: 1, muted: false,
    addEventListener() {}, removeEventListener() {}, focus() {}, removeAttribute() {}, load() {}, pause() {}, play: () => Promise.resolve(),
  };
  const classList = { add() {}, remove() {} };
  const makeButton = name => {
    const button = { dataset: { ctl: name }, focusCount: 0, value: "1" };
    button.focus = () => { button.focusCount += 1; globalThis.document.activeElement = button; };
    button.closest = selector => (selector.includes(name) || selector === "[data-ctl]" ? button : null);
    buttons.set(name, button);
    return button;
  };
  let active = makeButton("mute");
  const controls = {
    set innerHTML(html) { this._html = html; for (const name of ["playpause", "mute", "speed", "fullscreen"]) makeButton(name); },
    get innerHTML() { return this._html; },
    addEventListener(type, fn) { handlers[type] = fn; },
    contains: node => [...buttons.values()].includes(node) && node === active,
    querySelector: selector => buttons.get(selector.match(/data-ctl="([^"]+)"/)?.[1]) ?? null,
  };
  const container = {
    innerHTML: "",
    querySelector: selector => ({
      ".tl-player-video": video,
      ".tl-media-status": {},
      ".tl-controls-wrap": controls,
      ".tl-player-empty": { classList, querySelector: () => ({ textContent: "" }) },
      ".tl-episode-link": { classList },
      ".tl-player-stage": { offsetHeight: 0, style: { removeProperty() {} } },
    })[selector] || null,
  };
  const previous = { document: globalThis.document, setInterval: globalThis.setInterval, clearInterval: globalThis.clearInterval };
  globalThis.document = { fullscreenElement: null, activeElement: null, addEventListener() {}, removeEventListener() {} };
  globalThis.setInterval = () => 1;
  globalThis.clearInterval = () => {};
  try {
    const player = mountPlayer(container);
    // The operator is on the mute button and activates it.
    active = buttons.get("mute");
    globalThis.document.activeElement = active;
    const oldMute = active;
    handlers.click({ target: oldMute });
    assert.notEqual(buttons.get("mute"), oldMute, "the bar really was re-rendered");
    assert.equal(globalThis.document.activeElement, buttons.get("mute"), "focus is on the new mute button");

    // And again on the speed select, changed by keyboard.
    active = buttons.get("speed");
    globalThis.document.activeElement = active;
    const oldSpeed = active;
    oldSpeed.value = "2";
    handlers.change({ target: oldSpeed });
    assert.notEqual(buttons.get("speed"), oldSpeed, "the bar was re-rendered again");
    assert.equal(globalThis.document.activeElement, buttons.get("speed"), "focus is on the new speed select");
    player.cleanup();
  } finally {
    for (const [key, value] of Object.entries(previous)) {
      if (value === undefined) delete globalThis[key];
      else globalThis[key] = value;
    }
  }
});
