# REST API v1

Episode exposes its product API under `/api/v1` and publishes an interactive
OpenAPI description at `/docs` with the machine-readable schema at
`/openapi.json`. The unversioned `/health` endpoint is intended for container
health checks.

The API currently assumes a trusted local network. It has no authentication or
authorization layer and should not be published directly to the Internet.

## Conventions

- Identifiers are opaque, case-sensitive strings. Clients must not infer dates,
  relationships, or resource types from an identifier's format.
- Timestamps are RFC 3339 values. Episode returns timezone-aware UTC values and
  uses `Z` where supported by the serializer.
- Defined states and configuration choices use lowercase `snake_case` values.
  Event types and integration sources remain extensible strings because plugins
  may introduce new values.
- Response fields defined by a schema remain present when their value is `null`.
  Metadata objects are additive and must be treated as integration-owned data.
- Credentials, private storage paths, and raw payload bytes are excluded from
  normal JSON resource responses.

Episode resources use these lifecycle states:

- `active`: accepts related active Events and Evidence associations;
- `quiescent`: within the configured settling grace and still mutable;
- `finalizing`: the grace has expired; normal Events and Evidence are preserved
  but cannot extend or join the Episode while already-started recording output
  is finalized;
- `closed`: a sealed historical Episode whose final manifest has been written;
- `archived`: retained historical metadata outside the active lifecycle.

`finalizing` is transient during successful operation, but may remain visible
after a failure or restart until recovery retries it. Late or inactive
observations that arrive after the grace period are returned as preserved,
unassigned resources; they do not reopen or amend `finalizing` or `closed`
Episodes. Retention may later expire managed Evidence bytes while preserving
the Evidence identity and integrity metadata.

## Collections

Time-based collections—Episodes, Events, Evidence, and ingestion Receipts—use:

- `limit`: 1–500 items, default 100;
- `offset`: number of items to skip, default 0.

Collections are returned as JSON arrays. A shorter page means the collection is
exhausted. Episodes, Events, and Evidence use stable newest-first ordering with
the resource identifier as a tie-breaker. Receipts use oldest-first ordering so
their delivery chain reads chronologically. Clients that need a complete Episode
should continue paging its Events, Evidence, or Receipts until a short page is
returned.

Areas and Devices are deliberately unpaginated because they are bounded
configuration inventory and are returned alphabetically. Batch cover lookup is
a mapping operation rather than a pageable collection.

## Device onboarding

`GET /api/v1/devices/integrations/catalog` returns bounded, non-secret metadata
for Device integrations. Pass `manufacturer` and `device_type` to receive
matching recommendations. The response includes each integration's declared
capabilities and targeting scope; it never includes credentials or plugin
configuration. An external plugin may be listed as informational, but the
version-1 external plugin contract has no onboarding validation hook; catalogue
visibility never authorizes a probe or activates plugin code.

`POST /api/v1/devices/validate` performs the initial generic ONVIF-only probe
when `integration_ids` is omitted. After discovery, clients may send an
explicit list of approved built-in Device integration IDs (for example `onvif`
and `hikvision-isapi`) to request only those probes. Unknown, shared-transport,
or integrations without a validation contract are rejected. Multiple selected
integrations are allowed and each result remains separate. Validation changes
stored support metadata only; it does not enable an integration or modify the
Device.

Credentials are used only by the explicitly selected validators and are never
returned in the response or included in validation errors.

`POST /api/v1/devices/validate-video` tests an explicitly configured manual
RTSP/RTSPS endpoint with a bounded probe. It does not save a Device, create
Evidence, or retain stream bytes. The response reports only a safe status,
summary, and basic stream details such as a codec when available.

Device detail responses include runtime `video_sources` discovered by the
configured media integrations, plus the configured manual RTSP endpoint when
present. Each item exposes a stable source ID, display name, provider, protocol,
and dimensions/FPS/codec when the integration can report them; stream URLs and
credentials are never returned. `metadata_kind`
distinguishes configured profile values, advertised camera capabilities,
observed stream properties, and unknown values. Advertised choices are not a
claim about the camera's currently selected encode settings.
Devices may be configured for video before a plugin has completed discovery;
while no usable source is registered or configured, recording cannot start.

The Device detail `capture_policy` reports `automatic_snapshots` for capture on
all active Events and `snapshot_event_types` for canonical Event types that
trigger snapshots independently. The default event-type list contains
`doorbell`; those snapshots are captured only when the Device has a registered
snapshot source. Snapshot Evidence references its triggering Event and Episode;
the original Event delivery is not modified.

`configuration.video.recording_source_id` is empty for **Automatic**, which
preserves the integration's current preferred source. Otherwise it pins future
recordings to a discovered source ID (or `manual` when a manual RTSP endpoint is
configured). If an explicitly pinned source is not available at recording time,
Episode reports that and does not silently fall back to another stream. A source
change affects recordings that start after the configuration is saved; it does
not switch an active recording. Plugins learn or refresh candidates when they
start or reconnect.

Devices also expose a separate `setup_state`: `ready` or `needs_setup`.
`needs_setup` is an intentional draft state for inventory onboarding and is
independent from the operator-controlled `enabled` flag. Draft Devices are
excluded from new canonical Event, Evidence, Episode, and recording target
selection, while raw deliveries addressed to them are still preserved and
remain unmatched for auditability. The state is stored in the existing Device
metadata envelope; no database migration or reset is required. A manual
manufacturer value is only an operator-provided catalogue hint and is never
treated as proof that a vendor protocol is supported.

Capture profiles are also bounded configuration. `GET /api/v1/capture-profiles`
returns the built-in and custom profiles, including their explicit `active`,
`builtin`, `include_all_devices`, `device_ids`, and `event_filter` state. The
built-in `all-devices` profile is immutable and dynamic; an empty custom
`device_ids` array is valid.

Offset pagination is intentionally simple for the beta lifecycle. New activity
arriving while a client walks older pages may move offsets; consumers requiring
a stable historical export should first work from a closed Episode.

The global Event collection accepts `episode_id`, `area_id`, `device_id`,
`event_type`, `event_state`, and `has_episode` filters. It also accepts the
optional `observed_from` and `observed_before` RFC 3339 bounds. The lower bound
is inclusive (`timestamp >= observed_from`) and the upper bound is exclusive
(`timestamp < observed_before`); both values must include a timezone offset,
and `observed_before` must be later than `observed_from`. The Activity view
uses these bounds for local-calendar presets and custom whole-day ranges. The
global Evidence collection accepts `episode_id`, `event_id`, `area_id`,
`device_id`, `evidence_type`, and `has_episode`. It also accepts optional
`captured_from` and `captured_before` RFC 3339 bounds with the same inclusive
lower and exclusive upper semantics and timezone requirements. These bounds
filter the Evidence `timestamp`, which is the capture/start timestamp. A long
recording is selected by its start time only; the filter does not use interval
overlap. The Evidence view uses these bounds for the same local-calendar
presets and custom whole-day ranges. `has_episode=false` is the supported way
to find observations or artifacts that have not been associated with an
Episode; absence of a direct `event_id` is not itself an error because
recordings and other Episode-level Evidence need not belong to one Event.

The Episode collection accepts `area_id`, `state`, and the optional
`overlaps_from` and `overlaps_before` RFC 3339 bounds. An Episode overlaps the
window when it starts before `overlaps_before` (exclusive) and ends at or after
`overlaps_from` (inclusive); an Episode without a closing time ends at its last
Event, or at its start if it has none. The global Event and Evidence
collections accept the same window as `episode_overlaps_from` and
`episode_overlaps_before`, returning every item that belongs to an overlapping
Episode regardless of the item's own timestamp. Items not associated with an
Episode never match. Both bounds require a timezone offset, and the upper bound
must be later than the lower bound. A client such as the Timeline can therefore
load all Episodes, Events, and Evidence for a day with three paged reads
instead of two requests per Episode. Each item keeps its `episode_id`, so the
client can regroup them.

## Errors

JSON API errors use one envelope:

```json
{
  "error": {
    "code": "not_found",
    "message": "Event not found",
    "details": []
  }
}
```

Validation errors use `validation_error` and include details with `location`,
`message`, and `type`. A request that requires a prior review, such as an
enabled retention save without its preview fingerprint, returns `428` with
`precondition_required`. Unexpected failures return a generic `internal_error`;
private exception details remain in server logs.

The Event input is the deliberate exception: once a delivery has been preserved,
an `unmatched` or `rejected` result returns its receipt-shaped outcome so the
sender can retain the `receipt_id`. Failures that occur before preservation use
the normal error envelope.

## Receipts and raw deliveries

Shared HTTP/FTP and plugin ingress preserve the exact delivery bytes, seal the
Raw Artifact, and create its Receipt before dispatching handlers. The Receipt
remains queryable regardless of whether a handler accepts, ignores, rejects, or
cannot match the delivery. A status of `accepted` can also mean storage-only
acceptance: no handler matched, every matching handler abstained, or a single
claimed `accepted` result had no Event or Evidence. A valid abstention has no
claim, uses the `accepted` status, and contains no observation.

A claimed `ignored`, `rejected`, or `unmatched` result must not include an
observation. An observation with a non-`accepted` status, an unsupported result
or status, a wrong observation type, both Event and Evidence, or an observation
without a claim is malformed. Malformed results count as dispatch failures and
cannot produce canonical side effects.

| Example | Receipt status | Interpretation |
| --- | --- | --- |
| No handler claims, all handlers abstain, or one claimed `accepted` result has no observation | `accepted` | Raw Artifact and Receipt only |
| A handler claims a delivery it intentionally does not interpret | `ignored` | Raw Artifact and Receipt only |
| A handler deliberately rejects a claimed delivery | `rejected` | Raw Artifact and Receipt only; malformed or failed dispatches use the aggregate reasons below |
| A handler claims but marks it unmatched, or core Device resolution cannot accept an Event/Evidence | `unmatched` | Raw Artifact and Receipt only |
| One claimed `accepted` result contains an Event or Evidence and resolves successfully | `accepted` | Existing canonicalization and Episode rules apply |

Dispatch outcomes use this precedence, independent of registration and
completion order:

1. Two or more valid claims reject the Receipt with
   `reason: "multiple_ingress_handlers_claimed_delivery"`. The Receipt metadata
   includes the conflicting handler IDs in `handler_conflict`, even if another
   handler also failed.
2. With zero or one valid claim, any matcher exception, handler exception,
   timeout, or malformed result rejects the Receipt with
   `reason: "ingress_handler_failed"`. This blocks interpretation, even when
   another handler returned a valid claim. A deliberate `ignored`, `rejected`,
   or `unmatched` result is an outcome, not a dispatch failure.
3. With one valid claim and no failures, the claimed status is used; only an
   `accepted` observation is passed through Device resolution and the Episode
   engine. Core resolution can itself change an accepted observation to
   `unmatched`, for example when its Device is unknown, disabled, or still needs
   setup.
4. With no claims and no failures, the Receipt remains `accepted` and storage
   only. A matcher nonmatch or handler abstention never vetoes another claim.

`metadata.ingress_handlers` contains each dispatched handler ID, state, and
optional safe diagnostic. States include `claimed`, `observed` (a valid
abstention), `failed`, `timed_out`, and `malformed`; diagnostics use generic
messages and do not expose exception text. Nonmatching handlers are not
dispatched and do not appear in this list.

Use the paged Receipt collection to locate a delivery. For the built-in Hikvision
Alarm Server connector, the stored source is `http:alarm_server`:

```http
GET /api/v1/receipts?source=http:alarm_server&status=rejected&limit=100
GET /api/v1/receipts/{receipt_id}
GET /api/v1/receipts/{receipt_id}/artifact
```

The artifact download route takes the `receipt_id`, not the Receipt's
`artifact_id`; the latter remains available as the Raw Artifact identity in the
Receipt representation.

The Receipt representation continues to include `status`, `artifact_id`,
`has_artifact`, `transport`, `reason`, and metadata; these endpoint semantics do
not change the API response shape. A handler failure remains distinguishable
from an intentional rejection by `reason` and the per-handler diagnostics.

For a delivery submitted by a Device plugin, Receipt `metadata.plugin_id`
identifies that plugin. When an external plugin's claim is selected, Receipt
`metadata.external_plugin` records the registered interpreter. The canonical
Event also records the selected handler. The API uses that handler to set the
canonical origin's `kind` to `plugin` and `id` to the registered plugin ID,
including when Receipt diagnostics are incomplete. `origins[].source` retains
the observation's source label, which can be a vendor label such as
`acme:tripwire`. For historical Events without a recognizable external handler
ID, the API keeps the existing source display. A historical Receipt's
`external_plugin` alone cannot establish the registered interpreter. See
[reserved provenance fields and collision policy](PLUGINS.md#reserved-provenance-fields-and-collision-policy).

Transport-level acknowledgements are separate from interpretation status. The
Alarm Server HTTP endpoint returns HTTP `200` with `{"status":"ok","receipt_id":"..."}`
after preserving the delivery, even when that Receipt is later `rejected`,
`ignored`, or `unmatched`; `ok` acknowledges preservation, not successful
interpretation. Inspect the persisted Receipt to determine its outcome. The Event
API has its own HTTP status and receipt response rules for malformed JSON and
schema failures (see the [Event API guide](EVENT_API.md#raw-preservation-and-errors)).

## Evidence files, thumbnails, and availability

Binary and media endpoints return their native content type. A successful
artifact response is the preserved file; JSON errors are returned only when the
requested resource or file cannot be served.

`/evidence/{evidence_id}/file` serves the preserved Evidence bytes. A playable
HLS recording redirects to its playlist; an HLS recording whose finalization
validation failed serves its component manifest instead, and the invalid
playlist endpoint returns `404`.
`/evidence/{evidence_id}/thumbnail` serves a fixed-size JPEG derived on demand
for collection and timeline presentation. Thumbnails are disposable cache
entries below `data/cache/thumbnails`; they are not Raw Artifacts, Evidence, or
Episode bundle contents. Removing the cache never removes or changes Evidence.

`/evidence/{evidence_id}/closest-event` is an optional annotation lookup. When
the Evidence exists but no Event falls inside the configured snapshot window,
it returns `200` with `event`, `bounding_box`, and `target_type` set to `null`.
A missing Evidence resource still returns `404`.

Evidence resources expose `availability`, `expired_at`, and
`expiration_reason`. Retention-expired Evidence remains as a tombstone in JSON
and Episode manifests, while its file and thumbnail endpoints return `410`.

## Retention settings

`GET /api/v1/settings/retention` returns the global visual Evidence policy,
confirmation state, and cleanup status, including `last_run` (the latest sweep's
counts and timestamps) and `next_cleanup_at` (`null` while retention is disabled,
the service is stopped, or a sweep is running). A new installation reports an
active 30-day policy with `policy_state: "unconfirmed"`.

`GET /api/v1/settings/retention/preview?enabled=<bool>&retention_days=<1-3650>`
describes what saving that policy would do, without changing anything. It never
deletes, writes a setting, or records confirmation. It returns:

- `current` and `proposed` policies, and a `consequence` of `deletes_more`,
  `deletes_less`, `stops_deletion`, `starts_deletion`, or `unchanged`.
- `deletes_on_confirm`: `true` whenever the proposed policy is enabled, because
  every enabled save runs cleanup immediately and removes everything already
  eligible under the new cutoff, including material waiting from earlier
  sweeps.
- `already_eligible` (eligible under the current effective cutoff and waiting
  for cleanup) and `newly_eligible` (made eligible by the proposed cutoff).
  Both are counts only: `items`, `unassigned_items`, `incomplete_recordings`,
  `pictures` (embedded Event pictures), `picture_bytes`, `known_bytes`,
  `unknown_size_items`, `shared_file_items`, `mismatched_bundle_items`,
  `protected_items`, `protected_partial`, `examined_rows`, and `partial`. Byte
  figures are lower bounds: they sum only recorded sizes of files that would
  be removed, and exclude shared files, items without a recorded size,
  recordings whose bundle directory would not be removed, and time-lapse
  files. `protected_items` counts material in Episodes that are not yet
  sealed; it is not deleted, and cleanup rechecks every item when it runs.
  Both objects are `null` when `result_state` is `not_applicable` or
  `unavailable`.
- `result_state`: `estimate`, `partial` (the count stopped at a bounded number of
  rows), `unavailable` (the count did not finish within its time budget), or
  `not_applicable` (the proposed policy is disabled).
- `fingerprint`, `computed_at`, `warnings`, `next_cleanup_at`, and `last_run`.

The preview reads on its own read-only database connection with a time and row
budget, so it does not stall ingestion. It exposes no path, Evidence ID, or
Event ID, and returns `503` when retention is unavailable. At most two previews
count at once; identical requests in flight share one computation. A preview
that gets no slot within its time budget returns `429` (`rate_limited`,
"Another retention preview is running. Retry shortly.") with `Retry-After: 2`;
nothing has changed and the request can simply be repeated. The `fingerprint`
binds the stored policy and this proposal (`enabled` and `retention_days`).

`PUT /api/v1/settings/retention` accepts `enabled`, `retention_days` from 1
through 3650, and `preview_fingerprint`; any successful update records explicit
administrator confirmation. Updating an enabled policy immediately runs one
cleanup pass. `preview_fingerprint` must be the `fingerprint` of a preview of
this same proposal that the operator reviewed whenever `enabled` is `true`: a
missing value returns `428` ("Review the retention preview before confirming.")
and a value that no longer matches returns `409` ("The retention policy changed
after this preview. Review the new preview before confirming."). The value
stops matching when the stored policy changed after the preview or when the
saved `enabled`/`retention_days` differ from the previewed ones, so a preview of
30 to 7 days cannot save 1 day. The service enforces this rule, not the
endpoint. Neither error changes
the policy or runs cleanup, and the comparison and the write are atomic, so two
saves carrying the same fingerprint cannot both succeed. A fingerprint is a
change detector, not authorization. Saving `enabled: false` needs no fingerprint,
does not delete Evidence, and reports `policy_state: "disabled"` so clients can
keep the condition visible.

## Current views

Active Episodes expose `/api/v1/episodes/{episode_id}/current-views` as a small
operational projection of Devices currently recording that Episode. Once the
playlist references a complete initialization segment and first media fragment,
`mode: "hls"` provides a local `stream_url`; before then, a registered snapshot
provider may supply `mode: "snapshot"`. Neither response exposes Device
credentials. Devices without a ready stream or snapshot provider remain in the
collection with `mode: "unavailable"` so preview support is never confused with
recording health. `recording_state`, `fragment_count`, and `last_fragment_at` explain
whether capture is starting, progressing, reconnecting, or recovering without
revealing the upstream stream URL.

## Diagnostics and recording alerts

`GET /api/v1/diagnostics` includes a bounded active `recordings` collection and
up to ten persisted `recording_issues`. Active entries report fragment progress,
reconnect count, and safe exit information. Recent issues identify incomplete
recording Evidence across application restarts. The compact `/api/v1/status`
endpoint continues to expose only aggregate health and active-recording count.

The diagnostics `storage` object is served from a cache and never scans the data
directory while handling a request. `state` is `calculating` (no scan has
finished; `data_bytes` and `measured_at` are `null`), `fresh` (growth since
`measured_at` is picked up by the next scan, normally within 15 minutes), `stale` (a managed
change the cache could not size happened since the last scan, so `data_bytes` is
approximate until the next one), or `failed` (the latest scan failed and
`data_bytes` is the last known value, if any). `measured_at` is when the last scan
finished. `filesystem_total_bytes` and `filesystem_free_bytes` are read live and
are `null` when unavailable. The `retention` object adds `last_run` with
`state` (`running`, `completed`, `failed`, or `cancelled`), `examined`, `expired`,
`skipped`, `failed`, `started_at`, and `finished_at`. These are counts and
timestamps only; no path or error text is included.

`GET /api/v1/settings/retention` and the diagnostics `retention` object carry a
`warnings` list of stable codes: `policy_unreadable` (the stored policy could not
be read and the 30-day default is in effect) and `long_retention` (retention is
enabled with a period above the 30-day default). The list is empty when neither
applies; it never contains stored text.

`GET /api/v1/alerts` returns a bounded newest-first collection of warning alerts
derived from unexpired `incomplete_recording` Evidence whose finalization reason
is `invalid_hls_playlist` or `incomplete_hls_finalization`. It accepts `limit`
(1–50, default 50) and `offset` (default 0), and returns a JSON array. Each
alert is backed by one Evidence ID and has this shape:

```json
{
  "id": "evidence-id",
  "severity": "warning",
  "code": "invalid_hls_playlist",
  "title": "Recording playlist failed validation",
  "message": "The recording was preserved as incomplete because its HLS playlist could not be validated (playlist_header_missing).",
  "created_at": "2026-10-01T12:00:00Z",
  "device_id": "camera-id",
  "episode_id": "episode-id",
  "evidence_id": "evidence-id",
  "playlist_validation": {
    "valid": false,
    "error": "playlist_header_missing",
    "fragment_count": 2,
    "referenced_fragment_count": 0,
    "unreferenced_fragment_count": 1,
    "empty_fragment_count": 0,
    "preserved_temporary_component_count": 0,
    "temporary_components_preserved": false,
    "playlist_temporary_preserved": false
  },
  "ffmpeg_exit_code": 1
}
```

`episode_id` and `ffmpeg_exit_code` may be `null`. `playlist_validation.valid`
and `playlist_validation.error` may also be `null`; diagnostic counts and
booleans default to zero and false. `code` is `invalid_hls_playlist` when
playlist validation fails or `incomplete_hls_finalization` when finalization
leaves incomplete components. Both use `severity: "warning"`. The response is
a JSON array, including when empty. Paths, stderr, credentials, and raw
payloads are never included. Alerts are not acknowledged or stored separately:
they disappear when their source Evidence expires under retention. The UI's
page and retry state does not change this API contract.

## Recording components

HLS recording playlists and components are served from
`/api/v1/recordings/{evidence_id}/{component_path}`. Active playlists are never
cached; finalized media fragments are immutable and may be cached. The route
only exposes the known playlist, initialization file, component manifest, and
media-fragment paths within the exact recording bundle. Legacy MP4 Evidence
continues to use `/evidence/{evidence_id}/file`.

## Episode timing

Device detail exposes `capture_policy.activity_window_seconds`. An active
Event from that Device contributes this minimum duration to its Episode.
Episode resources expose the resulting persisted `minimum_end_at`; later
active Events can move that deadline forward, while inactive Events cannot
shorten it. Clients should treat the deadline as lifecycle state, not as a
countdown owned by any individual recording Device.

`GET /api/v1/settings/episode` exposes the installation's bounded
`quiescent_grace_seconds` setting. `PUT` accepts a value from 0 through 60
seconds. When a minimum Episode deadline passes, the Episode enters
`quiescent`; recordings remain active for this Area-level continuation window.
An active Event received within the window continues the same Episode. A value
of zero disables the settling period. This setting is distinct from the
per-Device `activity_window_seconds` policy.

## Installation URL and notifications

`GET /api/v1/settings/installation` returns the non-secret global
`external_url`. `PUT` accepts the address operators use to reach this Episode
installation, or a blank value to clear it. It must be an absolute HTTP(S) URL
without credentials, query, or fragment; a deployment path is allowed and
trailing slashes are removed. The backend never derives this value from a
request host. Outbound integrations may use it to create absolute UI links.

`GET /api/v1/settings/notifications/episode-started` returns the current
best-effort webhook policy as `enabled`, `payload_format`, `timeout_seconds`,
and `url_configured`. The credential-bearing URL is write-only and is never
returned. `PUT` accepts those policy fields plus an optional `url`; an omitted
or blank webhook URL preserves the saved value through the API.
`clear_url: true` explicitly removes the webhook destination and requires
notifications to be disabled.

`POST /api/v1/settings/notifications/episode-started/test` sends a labeled,
bounded test request using the saved URL and format without creating an Event
or Episode. It may be used while notifications are disabled. Its response
reports only immediate success, a sanitized message, and an optional HTTP
status—not the destination or a persisted delivery record. Discord tests
preview the embed style without creating an Episode or including an Episode
link. Settings changes apply immediately and do not require an application
restart.

## Capture profiles and event filters

`POST /api/v1/capture-profiles`, and `GET`, `PUT`, or `DELETE` on
`/api/v1/capture-profiles/{profile_id}`, manage custom profiles. The built-in or
currently active profile cannot be deleted, and the built-in profile cannot be
edited. `GET /api/v1/capture-profiles/active` returns `{profile,
recent_changes}` with bounded newest-first activation history. `PUT` on that
resource accepts `{"profile_id": "..."}` and atomically changes the active
selection; activating the already-active profile is an idempotent no-op.

Capture profile create and update payloads accept an optional `event_filter`: a
JSON array of event classes that this profile suppresses as capture triggers,
default `[]` (no filtering). Every class is selectable, at both levels:
`motion`, `heartbeat`, `condition`, `security`, `detection`, `access`, and
`unknown`. A profile and a Device are offered exactly the same classes, so one
selector means one thing whatever it names and whoever it is applied to. An
unknown class name is rejected with `422`, as is a duplicate. `digital_input` (a
wired alarm input, reached by both the Hikvision `alarm` report and an ONVIF
digital-input topic) is a `detection`; see the [operations guide](OPERATIONS.md) for what each class contains.

Suppressing a class removes only its power to start or lengthen a recording. Its
Raw Artifact, Receipt, and canonical Event are still persisted, and a filtered
Event still joins an already open Episode as context.

Each Device carries its own `event_filter` in `episode_policy`: an array (possibly
empty) is that camera's own selector, and `null` (the default) means it follows
the active Capture profile. The Device value wins in both directions, so `[]`
is an explicit negative that keeps every observation while a profile filters.
The class selector is the only supported filter representation at both levels.

The active selection is capture policy, not Device connectivity. New active
Events from excluded Devices are still preserved and returned with a
`participation` object containing the durable decision, but have no Episode. An
Event suppressed by the class filter is returned with `participation`
`reason: "generic_event_filtered"`, the exact normalized `filtered_event_type`,
its `filtered_event_class`, and the deciding `filter_source` (`"device"` or
`"profile"`). Such an Event still cannot open or extend an Episode or start an
action, but when one was already open it is attributed to it: `episode_id` is
set and `participation.attachment` is `"attached"`, otherwise
`"no_open_episode"`. Attribution never extends the Episode, restarts a quiet one,
or creates Evidence. Internal recording-target IDs are not exposed in Event API
projections. Profile changes apply to later canonical Events and never interrupt
current recordings.

## Compatibility during beta

The `/api/v1` resource shapes and Device/ingress plugin API v1 are compatibility
boundaries during the beta cycle. Changes should be additive wherever practical.
New metadata keys, Event types, sources, capabilities, and enum values from
plugins must not break clients. Any unavoidable incompatible change will be
called out in release notes before the version is published.

The inbound automation endpoint has additional trust and idempotency rules; see
the [Event API guide](EVENT_API.md).

The participation `reason` value `generic_event_filtered` identifies a filtered
Event, with `filtered_event_class` and `filter_source` identifying the class and
the level that selected it. The Event remains preserved and may attach to an
already-open Episode as context, but it does not trigger or extend capture.
