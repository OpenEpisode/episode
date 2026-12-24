import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

const moduleUrl = source =>
  "data:text/javascript;base64," + Buffer.from(source).toString("base64");
const uiFile = name => readFile(
  new URL("../../src/episode/ui/" + name, import.meta.url),
  "utf8",
);

const domUrl = moduleUrl(await uiFile("dom.js"));
const formatUrl = moduleUrl(await uiFile("format.js"));
const timelineUrl = moduleUrl(await uiFile("timeline.js"));
const timeline = await import(timelineUrl);
const apiUrl = moduleUrl(
  (await uiFile("api.js")).replace('"./dom.js"', JSON.stringify(domUrl)),
);
const componentsUrl = moduleUrl(
  (await uiFile("components.js"))
    .replace('"./dom.js"', JSON.stringify(domUrl))
    .replace('"./format.js"', JSON.stringify(formatUrl)),
);
const mediaUrl = moduleUrl(
  "export function attachMediaSource() { return () => {}; } "
  + "export function evidenceMediaUrl() { return '/media'; } "
  + "export function updateMediaStatus() {}",
);
const episodeViewUrl = moduleUrl(
  (await uiFile("episode-view.js"))
    .replace('"./api.js"', JSON.stringify(apiUrl))
    .replace('"./components.js"', JSON.stringify(componentsUrl))
    .replace('"./dom.js"', JSON.stringify(domUrl))
    .replace('"./format.js"', JSON.stringify(formatUrl))
    .replace('"./timeline.js"', JSON.stringify(timelineUrl))
    .replace('"./media-player.js?v=8"', JSON.stringify(mediaUrl)),
);
const { renderEpisodeWorkspace } = await import(episodeViewUrl);

test("renders a media-first timeline with all Doorbell states and snapshots", () => {
  const episode = {
    id: "episode-1",
    start_time: "2026-08-10T12:08:47Z",
    last_event_time: "2026-08-10T12:09:11Z",
    end_time: "2026-08-10T12:09:43Z",
  };
  const events = [
    {
      id: "ring",
      timestamp: "2026-08-10T12:08:47Z",
      device_id: "doorbell",
      event_type: "doorbell",
      event_state: "active",
      sources: ["hikvision:sdk"],
      metadata: { phase: "ringing" },
    },
    {
      id: "dismissed",
      timestamp: "2026-08-10T12:09:03Z",
      device_id: "doorbell",
      event_type: "doorbell",
      event_state: "inactive",
      sources: ["hikvision:sdk"],
      metadata: { phase: "dismissed" },
    },
    {
      id: "unlock",
      timestamp: "2026-08-10T12:08:58Z",
      device_id: "doorbell",
      event_type: "door_access",
      event_state: "active",
      sources: ["hikvision:sdk"],
      metadata: {
        sdk_event_name: "unlock_record",
        lock_name: "Door1",
        unlock_method: "householder",
        unlock_outcome: "not_reported_by_device",
      },
    },
    {
      id: "human",
      timestamp: "2026-08-10T12:09:11Z",
      device_id: "camera",
      event_type: "human_detection",
      event_state: "active",
      sources: ["hikvision:isapi"],
      metadata: { bounding_box: { x: 0.1, y: 0.2, width: 0.3, height: 0.4 } },
    },
  ];
  const evidence = [
    {
      id: "doorbell-recording",
      timestamp: "2026-08-10T12:08:47Z",
      device_id: "doorbell",
      evidence_type: "recording",
      metadata: { duration_seconds: 56 },
    },
    {
      id: "camera-recording",
      timestamp: "2026-08-10T12:08:47Z",
      device_id: "camera",
      evidence_type: "recording",
      metadata: { duration_seconds: 56 },
    },
    {
      id: "snapshot-1",
      timestamp: "2026-08-10T12:09:11.032Z",
      device_id: "camera",
      evidence_type: "snapshot",
      metadata: { origin: "ftp", event_type: "md_with_target" },
    },
    {
      id: "snapshot-2",
      timestamp: "2026-08-10T12:09:14Z",
      device_id: "camera",
      evidence_type: "snapshot",
      metadata: { origin: "ftp", event_type: "md_with_target" },
    },
  ];

  const { html, model } = renderEpisodeWorkspace(episode, events, evidence, []);

  assert.match(html, /episode-media-stage/);
  assert.match(html, /episode-timeline-rail/);
  assert.match(html, /Doorbell rang/);
  assert.match(html, /<strong>doorbell<\/strong>/);
  assert.match(html, /<span>16s<\/span>/);
  assert.match(html, /Human detected/);
  assert.match(html, /Doorbell call ended/);
  assert.match(html, /Door unlock record/);
  assert.match(html, /Door1 · Householder/);
  assert.match(html, /Lock: Door1/);
  assert.match(html, /Method: Householder/);
  assert.equal((html.match(/<strong>Snapshot<\/strong>/g) || []).length, 2);
  assert.match(html, /evidence\/snapshot-1\/thumbnail/);
  assert.match(html, /Linked to Human detected/);
  assert.match(html, /Uncorrelated evidence/);
  assert.match(html, /Detection overlay/);
  assert.equal(model.recordings.length, 2);
});

test("renders same-second Events as one Device moment with independent controls", () => {
  const episode = {
    start_time: "2026-08-10T12:00:00Z",
    end_time: "2026-08-10T12:00:05Z",
  };
  const events = [
    {
      id: "human-a",
      timestamp: "2026-08-10T12:00:01.100Z",
      device_id: "camera",
      event_type: "human_detection",
      event_state: "active",
      sources: ["hikvision:isapi"],
      metadata: { bounding_box: { x: 0.1, y: 0.2, width: 0.2, height: 0.2 } },
    },
    {
      id: "human-b",
      timestamp: "2026-08-10T12:00:01.800Z",
      device_id: "camera",
      event_type: "human_detection",
      event_state: "active",
      sources: ["onvif"],
      metadata: { bounding_box: { x: 0.7, y: 0.2, width: 0.2, height: 0.2 } },
    },
    {
      id: "other-camera",
      timestamp: "2026-08-10T12:00:01.500Z",
      device_id: "other-camera",
      event_type: "motion_detection",
      event_state: "active",
      sources: ["onvif"],
      metadata: {},
    },
    {
      id: "later",
      timestamp: "2026-08-10T12:00:02.000Z",
      device_id: "camera",
      event_type: "motion_detection",
      event_state: "active",
      sources: ["onvif"],
      metadata: {},
    },
  ];

  const { html, model } = renderEpisodeWorkspace(episode, events, [], [], new Map([
    ["camera", "Garagem"],
    ["other-camera", "Porta Principal"],
  ]));
  const eventMoments = model.moments.filter(moment => moment.kind === "events");
  const cameraMoment = eventMoments.find(moment =>
    moment.entries.some(entry => entry.event.id === "human-a")
  );

  assert.equal(eventMoments.length, 3);
  assert.deepEqual(cameraMoment.entries.map(entry => entry.event.id), ["human-a", "human-b"]);
  assert.match(html, /data-timeline-group-id="moment-event-human-a"/);
  assert.match(html, /<strong>Garagem<\/strong>/);
  assert.match(html, /2 observations/);
  assert.match(html, /data-moment-id="event-human-a"/);
  assert.match(html, /data-moment-id="event-human-b"/);
  assert.match(html, /href="#event\/human-a"/);
  assert.match(html, /href="#event\/human-b"/);
  assert.match(html, /source-chip|hikvision:isapi/);
  assert.match(html, /data-timeline-group-id="moment-event-other-camera"/);
  assert.match(html, /data-timeline-group-id="moment-event-later"/);
});

test("uses configured Device names while preserving Device identity in the model", () => {
  const episode = {
    id: "episode-1",
    start_time: "2026-08-10T12:08:47Z",
    last_event_time: "2026-08-10T12:08:48Z",
    end_time: "2026-08-10T12:08:49Z",
  };
  const events = [{
    id: "event-1",
    timestamp: "2026-08-10T12:08:47Z",
    device_id: "camera-internal-id",
    event_type: "motion_detection",
    event_state: "active",
    sources: ["onvif"],
    metadata: {},
  }];
  const evidence = [{
    id: "recording-1",
    timestamp: "2026-08-10T12:08:47Z",
    device_id: "camera-internal-id",
    evidence_type: "recording",
    metadata: { duration_seconds: 2 },
  }];

  const { html, model } = renderEpisodeWorkspace(
    episode,
    events,
    evidence,
    [],
    new Map([["camera-internal-id", "Front Camera"]]),
  );

  assert.match(html, /Front Camera/);
  assert.doesNotMatch(html, />camera-internal-id</);
  assert.equal(model.recordings[0].device_id, "camera-internal-id");
});

test("keeps supporting review panels in the Episode workspace", () => {
  const episode = {
    start_time: "2026-08-10T12:08:47Z",
    end_time: "2026-08-10T12:08:49Z",
  };

  const { html } = renderEpisodeWorkspace(
    episode,
    [],
    [],
    [],
    new Map(),
    '<section id="supporting-review">All evidence</section>',
  );

  assert.match(html, /class="episode-secondary-stack"/);
  assert.match(html, /class="episode-primary-column"/);
  assert.match(html, /id="supporting-review"/);
});

test("matches a video detection only near its timestamp and on the same Device", () => {
  const entries = [
    {
      id: "camera-detection",
      kind: "event",
      start: 10000,
      deviceId: "camera",
      event: { metadata: { bounding_box: { x: 0.1, y: 0.2, width: 0.3, height: 0.4 } } },
    },
    {
      id: "other-detection",
      kind: "event",
      start: 11000,
      deviceId: "other-camera",
      event: { metadata: { bounding_box: { x: 0.2, y: 0.2, width: 0.2, height: 0.2 } } },
    },
  ];

  const tracks = timeline.buildDetectionTracks(entries);
  assert.equal(timeline.detectionForMoment(tracks, "camera", 11500)?.id, "camera-detection");
  assert.equal(timeline.detectionForMoment(tracks, "camera", 13000), null);
  assert.equal(timeline.detectionForMoment(tracks, "missing-camera", 11000), null);
});

test("keeps a video detection alive through related snapshot observations", () => {
  const event = {
    id: "camera-detection",
    kind: "event",
    start: 10000,
    deviceId: "camera",
    event: {
      id: "event",
      event_type: "human_detection",
      event_state: "active",
      metadata: { bounding_box: { x: 0.1, y: 0.2, width: 0.3, height: 0.4 } },
    },
  };
  const entries = [event, 12100, 14200].map((item, index) => index === 0 ? item : ({
    id: "snapshot-" + index,
    kind: "snapshot",
    start: item,
    deviceId: "camera",
    item: { event_id: null, metadata: { event_type: "md_with_target" } },
    relatedEvent: event.event,
  }));

  const tracks = timeline.buildDetectionTracks(entries);
  assert.equal(timeline.detectionForMoment(tracks, "camera", 15000)?.id, "camera-detection");
  assert.equal(timeline.detectionForMoment(tracks, "camera", 17000), null);
});

const POISON = `"><img src=x onerror=alert(1)> & 'q'`;
const KEEP = new Set(["timestamp", "event_type", "evidence_type", "start_time", "end_time", "last_event_time"]);
const poisonText = (value, key = "") => {
  if (typeof value === "string") return KEEP.has(key) ? value : value + POISON;
  if (Array.isArray(value)) return value.map(item => poisonText(item, key));
  if (value && typeof value === "object") {
    return Object.fromEntries(Object.entries(value).map(([name, item]) => [name, poisonText(item, name)]));
  }
  return value;
};

test("Episode workspace escapes hostile Event, Evidence and Device text exactly once", () => {
  const episode = poisonText({
    id: "episode-1", primary_area_id: "yard",
    start_time: "2026-08-10T12:08:40Z", end_time: "2026-08-10T12:10:00Z",
  });
  const events = poisonText([
    {
      id: "unlock", timestamp: "2026-08-10T12:08:58Z", device_id: "doorbell", event_type: "door_access",
      event_state: "active", sources: ["hikvision:sdk"], title: "Door unlock record",
      metadata: { sdk_event_name: "unlock_record", lock_name: "Door1", unlock_method: "householder", unlock_outcome: "not_reported" },
    },
    {
      id: "human", timestamp: "2026-08-10T12:09:11Z", device_id: "camera", event_type: "human_detection",
      event_state: "active", sources: ["hikvision:isapi"], title: "Human detected",
      metadata: { label: "x" },
    },
  ]);
  const evidence = poisonText([
    { id: "rec", timestamp: "2026-08-10T12:08:47Z", device_id: "camera", evidence_type: "recording", metadata: { duration_seconds: 56 } },
    { id: "snap", timestamp: "2026-08-10T12:09:11Z", device_id: "camera", evidence_type: "snapshot", metadata: { origin: "ftp" } },
  ]);
  const names = new Map([[events[0].device_id, POISON], [events[1].device_id, POISON]]);
  const { html } = renderEpisodeWorkspace(episode, events, evidence, [], names);
  assert.ok(html.length > 200, "the workspace rendered");
  assert.doesNotMatch(html, /<img src=x/i, "no injected element");
  assert.doesNotMatch(html.replace(/\sonerror="[^"]*"/g, ""), /"\s*onerror=/i, "no injected attribute");
  assert.doesNotMatch(html, /&amp;(?:amp|lt|gt|quot|#039);/i, "nothing is double-escaped");
  assert.match(html, /Outcome: /, "the unlock outcome row rendered");
});

test("Episode workspace stays inert when Event types and states are hostile too", () => {
  const DATES_ONLY = new Set(["timestamp", "start_time", "end_time", "last_event_time"]);
  const poisonAll = (value, key = "") => {
    if (typeof value === "string") return DATES_ONLY.has(key) ? value : value + POISON;
    if (Array.isArray(value)) return value.map(item => poisonAll(item, key));
    if (value && typeof value === "object") {
      return Object.fromEntries(Object.entries(value).map(([name, item]) => [name, poisonAll(item, name)]));
    }
    return value;
  };
  const episode = poisonAll({ id: "ep", primary_area_id: "yard", start_time: "2026-08-10T12:08:40Z", end_time: "2026-08-10T12:10:00Z" });
  const events = poisonAll([
    { id: "u", timestamp: "2026-08-10T12:08:58Z", device_id: "doorbell", event_type: "door_access", event_state: "active",
      sources: ["s"], title: "Unlock", metadata: { sdk_event_name: "unlock_record", lock_name: "D", unlock_method: "m", unlock_outcome: "o" } },
    { id: "h", timestamp: "2026-08-10T12:09:11Z", device_id: "camera", event_type: "human_detection", event_state: "active",
      sources: ["s"], title: "Human", metadata: {} },
  ]);
  const evidence = poisonAll([
    { id: "r", timestamp: "2026-08-10T12:08:47Z", device_id: "camera", evidence_type: "recording", metadata: { duration_seconds: 5 } },
    { id: "s", timestamp: "2026-08-10T12:09:11Z", device_id: "camera", evidence_type: "snapshot", metadata: { origin: "ftp" } },
  ]);
  const { html } = renderEpisodeWorkspace(episode, events, evidence, [], new Map());
  assert.ok(html.length > 100, "the workspace rendered");
  assert.doesNotMatch(html, /<img src=x/i, "no injected element");
  assert.doesNotMatch(html.replace(/\sonerror="[^"]*"/g, ""), /"\s*onerror=/i, "no injected attribute");
  assert.doesNotMatch(html, /&amp;(?:amp|lt|gt|quot|#039);/i, "nothing is double-escaped");
});
