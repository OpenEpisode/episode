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
const modalUrl = moduleUrl(await uiFile("modal.js"));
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
    .replace('"./modal.js"', JSON.stringify(modalUrl))
    .replace('"./format.js"', JSON.stringify(formatUrl))
    .replace('"./media-player.js?v=8"', JSON.stringify(mediaUrl)),
);
const { renderEvidenceGrid } = await import(galleryUrl);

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
  assert.match(html, /this\.src='\/api\/v1\/evidence\/snapshot-1\/file'/);
  assert.match(html, /this\.hidden=true/);
  assert.doesNotMatch(html, /<video/);
  assert.doesNotMatch(html, /evidence\/expired-snapshot\/thumbnail/);
  assert.match(html, /Visual Evidence expired under the retention policy/);
});

// EPI-18: an evidence card opens a modal from its keydown handler and moves focus into
// it. If the handler does not cancel the key, the browser delivers the same Enter to the
// newly focused Close button and the viewer closes at once.
test("evidence cards cancel the key that opens the viewer", () => {
  const html = renderEvidenceGrid([
    { id: "a", device_id: "cam", timestamp: "2026-08-10T12:09:11Z", evidence_type: "snapshot", mime_type: "image/jpeg", metadata: {} },
  ]);
  const handler = html.match(/onkeydown="([^"]*)"/)?.[1] ?? "";
  assert.match(handler, /event\.preventDefault\(\)/, "Enter and Space are cancelled before the viewer opens");
  assert.match(handler, /Enter/);
  assert.match(handler, /' '/, "Space activates the card as well");
  assert.match(handler, /showCarousel\(null, 0\)/);
});
