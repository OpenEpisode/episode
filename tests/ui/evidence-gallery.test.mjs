import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

const moduleUrl = source =>
  "data:text/javascript;base64," + Buffer.from(source).toString("base64");
const uiFile = name => readFile(
  new URL("../../src/episode/ui/" + name, import.meta.url),
  "utf8",
);

globalThis.window = {};
globalThis.document = { addEventListener() {} };

const domUrl = moduleUrl(await uiFile("dom.js"));
const formatUrl = moduleUrl(await uiFile("format.js"));
const apiUrl = moduleUrl(
  (await uiFile("api.js")).replace('"./dom.js"', JSON.stringify(domUrl)),
);
const mediaUrl = moduleUrl(
  "export function attachMediaSource() { return () => {}; } "
  + "export function evidenceMediaUrl() { return '/media'; } "
  + "export function isHlsEvidence(item) { return item?.metadata?.format === 'hls-fmp4'; } "
  + "export function isPlayableVideoEvidence(item) { return item?.mime_type?.startsWith('video/') || (item?.metadata?.format === 'hls-fmp4' && item?.metadata?.playlist_validation?.valid !== false); } "
  + "export function updateMediaStatus() {}",
);
const galleryUrl = moduleUrl(
  (await uiFile("evidence-gallery.js"))
    .replace('"./api.js"', JSON.stringify(apiUrl))
    .replace('"./dom.js"', JSON.stringify(domUrl))
    .replace('"./format.js"', JSON.stringify(formatUrl))
    .replace('"./media-player.js?v=8"', JSON.stringify(mediaUrl)),
);
const { renderEvidenceGrid, renderEpisodeEvidence: module_renderEpisodeEvidence } = await import(galleryUrl);

test("Evidence collections use cached thumbnails while viewers retain originals", () => {
  const html = renderEvidenceGrid([
    {
      id: "snapshot-1",
      device_id: "camera",
      evidence_type: "snapshot",
      mime_type: "image/jpeg",
      metadata: {},
    },
    {
      id: "recording-1",
      device_id: "camera",
      evidence_type: "recording",
      mime_type: "video/mp4",
      metadata: {},
    },
    {
      id: "invalid-recording",
      device_id: "camera",
      evidence_type: "incomplete_recording",
      mime_type: "application/json",
      metadata: { format: "hls-fmp4", playlist_validation: { valid: false } },
    },
    {
      id: "expired-snapshot",
      device_id: "camera",
      evidence_type: "snapshot",
      mime_type: "image/jpeg",
      availability: "expired",
      metadata: {},
    },
  ]);

  assert.match(html, /evidence\/snapshot-1\/thumbnail/);
  assert.match(html, /evidence\/recording-1\/thumbnail/);
  assert.doesNotMatch(html, /evidence\/invalid-recording\/thumbnail/);
  assert.match(html, /Incomplete Recording/);
  assert.match(html, /data-fallback-src="\/api\/v1\/evidence\/snapshot-1\/file"/);
  assert.match(html, /data-fallback-hide/);
  assert.doesNotMatch(html, /onerror=/);
  assert.doesNotMatch(html, /<video/);
  assert.doesNotMatch(html, /evidence\/expired-snapshot\/thumbnail/);
  assert.match(html, /Visual Evidence expired under the retention policy/);
});

test("Evidence grid shows hostile identifiers and metadata once, as text", () => {
  const poison = `"><img src=x onerror=alert(1)>`;
  const html = renderEvidenceGrid([
    {
      id: `snap${poison}`,
      device_id: `cam${poison}`,
      event_id: `event${poison}`,
      episode_id: `episode${poison}`,
      evidence_type: "snapshot",
      mime_type: "image/jpeg",
      metadata: { label: poison },
    },
  ]);
  assert.doesNotMatch(html, /<img src=x/i, "no injected element");
  assert.doesNotMatch(html, /"\s*onerror=alert/, "no injected attribute");
  assert.doesNotMatch(html, /&amp;(?:quot|gt|lt);/, "nothing is double-escaped");
});

test("Episode evidence section escapes hostile identifiers, names and metadata exactly once", () => {
  const poison = `"><img src=x onerror=alert(1)> & 'q'`;
  const html = module_renderEpisodeEvidence([
    { id: `snap${poison}`, device_id: `cam${poison}`, area_id: `area${poison}`, event_id: `ev${poison}`, episode_id: `ep${poison}`,
      timestamp: "2026-08-10T12:09:11Z", evidence_type: "snapshot", mime_type: "image/jpeg", metadata: { origin: poison, label: poison } },
    { id: `rec${poison}`, device_id: `cam${poison}`, timestamp: "2026-08-10T12:08:47Z", evidence_type: "recording",
      mime_type: "video/mp4", byte_size: 1024, metadata: { duration_seconds: 5, format: "hls-fmp4", label: poison } },
    { id: `bad${poison}`, device_id: "cam", timestamp: "2026-08-10T12:08:50Z", evidence_type: "incomplete_recording",
      mime_type: "application/json", metadata: { reason: poison, playlist_validation: { valid: false, error: poison } } },
    { id: `gone${poison}`, device_id: "cam", timestamp: "2026-08-10T12:00:00Z", evidence_type: "snapshot",
      mime_type: "image/jpeg", availability: "expired", metadata: {} },
  ]);
  assert.ok(html.length > 100, "the section rendered");
  assert.doesNotMatch(html, /<img src=x/i, "no injected element");
  assert.doesNotMatch(html.replace(/\sonerror="[^"]*"/g, ""), /"\s*onerror=/i, "no injected attribute");
  assert.doesNotMatch(html, /&amp;(?:amp|lt|gt|quot|#039);/i, "nothing is double-escaped");
});

test("Evidence renderers stay inert when evidence type, MIME type and availability are hostile", () => {
  const poison = `"><img src=x onerror=alert(1)> & 'q'`;
  const items = [
    { id: "a", device_id: "cam", timestamp: "2026-08-10T12:09:11Z", evidence_type: `snapshot${poison}`,
      mime_type: `image/jpeg${poison}`, availability: `available${poison}`, metadata: { format: poison } },
    { id: "b", device_id: "cam", timestamp: "2026-08-10T12:08:47Z", evidence_type: `recording${poison}`,
      mime_type: `video/mp4${poison}`, metadata: { format: `hls-fmp4${poison}`, reason: poison } },
  ];
  for (const html of [renderEvidenceGrid(items), module_renderEpisodeEvidence(items)]) {
    assert.doesNotMatch(html, /<img src=x/i, "no injected element");
    assert.doesNotMatch(html.replace(/\sonerror="[^"]*"/g, ""), /"\s*onerror=/i, "no injected attribute");
    assert.doesNotMatch(html, /&amp;(?:amp|lt|gt|quot|#039);/i, "nothing is double-escaped");
  }
});
