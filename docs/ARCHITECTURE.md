# Architecture

Episode is a local-first incident capture system. Core transports receive and
preserve opaque deliveries; configured plugins can interpret them into a small
vendor-neutral domain. Neither layer decides how incidents are correlated or
which actions run.

For a first read, follow [Processing flow](#processing-flow),
[Domain language](#domain-language), [Current module boundaries](#current-module-boundaries),
and [Known constraints](#known-constraints). The persistence and bundle sections
are detailed references for storage changes. For setup and daily use, start
with the [documentation map](README.md) instead.

## Processing flow

```mermaid
flowchart LR
    Device[Device or user] --> Transport[Core transport or configured Device plugin]
    Transport --> Ingress[Raw-first ingress]
    Ingress --> Artifact[Sealed raw artifact]
    Ingress --> Receipt[Ingestion receipt]
    Ingress --> Router[Configured plugin or core handlers]
    Router --> Canonical[Normalized observation]
    Canonical --> Participation[Capture participation decision]
    Participation --> Engine[Episode engine]
    Engine --> Bundle[Episode bundle]
    Engine --> Targets[Action target resolver]
    Targets --> Action[Recording and snapshot actions]
    Action --> Bundle
```

Raw bytes and their receipt are committed before a handler receives an
immutable ingress envelope. That envelope includes the receipt and artifact
identities, bounded payload bytes, byte length, SHA-256, seal state, and
transport metadata. A malformed, unknown, ignored, or failed delivery therefore
still has a durable receipt and artifact record.

Handler selection is explicit. The core normalized Event contract is registered
only when its Event API transport is configured. Installed files do not activate
plugins, handler execution uses a cooperative asynchronous timeout, ordinary
failures are isolated, and conflicting claims are rejected instead of being resolved by registration order.

## Domain language

| Concept | Responsibility | Mutability |
| --- | --- | --- |
| Area | Physical coverage and correlation boundary | Configuration evolves |
| Device | Physical source role: camera, doorbell, alarm panel, sensor, or other | Discovery metadata evolves |
| Capture Profile | Operator-selected set of Devices eligible for new capture | Configuration and active selection evolve |
| Raw Artifact | Exact bytes received or generated | Content is sealed and checksummed |
| Ingestion Receipt | One delivery through one connector | Associations may be added |
| Event | Canonical observation deduplicated across receipts | Core observation is stable |
| Evidence | Snapshot, recording, or other incident material | Original bytes are stable |
| Episode | Correlated interpretation of related activity | Evolves until sealed |

An Event is not a connector message. ONVIF, ISAPI, and Alarm Server can each
create a receipt for the same camera observation while sharing one canonical
Event. Complementary observations, such as broad ONVIF motion followed by a
vendor human classification, remain distinct Events in the same Episode. ONVIF
is the primary standards-based path; vendor connectors add detail.

General annotation, processing-run, and action-run persistence and APIs are not
implemented. Any future derived result must be versioned, preserve provenance,
and never overwrite original evidence or prior results.

State transitions also have lifecycle meaning. Every active Event contributes a
minimum deadline using the triggering Device's activity window. The Episode
persists the greatest contributed deadline, so later Events may extend it but
cannot shorten it. Configuration edits or restarts cannot change that persisted
minimum deadline. Recording Devices that joined through Area policy follow the
Episode; they do not impose their own window unless they also emit an Event.

When that deadline passes, an active Episode enters `QUIESCENT` for the
configured five-second settling grace by default. Recordings and current views
remain active during this short Area-level horizon. An active Event whose
reception time falls within the horizon joins the same Episode, returns it to
`ACTIVE`, and contributes its Device activity window. If the horizon expires
without active activity, the Episode enters `FINALIZING`. It cannot be extended
or receive normal Event/Evidence associations in this state. The recording
engine finishes output that was already in progress, then the repository writes
one final atomic manifest and marks the Episode `CLOSED`. A failure leaves it
`FINALIZING` so startup recovery can retry it; it never silently presents an
incomplete capture as closed history. The grace is persisted as an installation
setting and can be changed under **System → Recordings**. Lifecycle correlation
uses the Event's ingress reception time captured before database processing so
queue or database latency does not create an artificial split.

The Episode engine retains the persisted activity deadline in memory and sends
the resulting capture lease (`minimum_end_at` plus settling grace) with Episode
updates. The recorder converts it to a monotonic local deadline, advances it
only when a newer persisted Event extends the lease, and enforces it without a
database read. A newer grace-setting revision can replace the lease. If
SQLite prevents lifecycle writes, the timeout loop retries with capped
exponential backoff and notifies the recorder when a cached lease expires. The
recorder then stops capture and parks the HLS workspace as recoverable. It does
not publish Evidence until the Episode reaches `FINALIZING`; once storage
recovers, that barrier retries the workspace before the Episode can close. A
failed Evidence write leaves the workspace recoverable and the recorder
degraded, with no complete Evidence row published.

An inactive Event is paired with the latest preceding active Event only while
that Episode is still mutable (`ACTIVE` or `QUIESCENT`). After the grace period,
late inactive Events and Evidence remain preserved and unassigned. They never
reopen or amend a `FINALIZING` or `CLOSED` Episode. This lifecycle policy
belongs to correlation, not to protocol plugins.

Before a newly canonicalized active Event reaches correlation, the core records
a Capture-profile participation decision. The built-in `all-devices` profile is
dynamic; custom profiles contain an explicit Device set and may intentionally be
empty. Exclusion is not an ingestion filter: the Raw Artifact, Receipt, and Event
remain preserved and queryable, but the Event cannot create or extend an Episode
or start actions. Inactive Events bypass this gate so a transition received
while its preceding Episode is still mutable can be preserved alongside that
accepted Event without opening a new Episode or extending its deadline.

The same gate applies a configurable **event class filter**. The core classifies
canonical, vendor-neutral `event_type` strings (`src/episode/domain/event_filter.py`)
into semantic classes and never into vendor names: `motion`, `heartbeat`,
`condition`, `security`, `detection`, `access`, and `unknown`. A selector is a
set of classes, and an active Event is suppressed when its class is in the
effective selector. Every class is selectable, and both levels offer the same
set, so no class is privileged and a Capture Profile is not less capable than a
Device. Unknown types classify as `unknown`, which keeps the default safe: an
operator has to select that class deliberately before anything the build cannot
name is suppressed. Suppression removes only the power to start or lengthen a
recording; the Raw Artifact, Receipt, and canonical Event are persisted first,
and a filtered Event still joins an open Episode as context. Mapping vendor
topics to canonical types stays a plugin responsibility; the core owns the class
model.

Because the class model is the operator's only lever, one filter has to mean the
same thing on every camera. That holds only while adapters resolve equivalent
signals to the same canonical type and none of them falls back into a filterable
class when it does not recognise a message. An integration that cannot tell what
a message means emits `unrecognized`, not a name it happens to own such as
`system` (`heartbeat`), because otherwise one camera's noise could be suppressed
while an identical signal from another camera could not be. An
integration may also decline to interpret a topic at all; such deliveries stay
preserved, are reported on the plugin's Device status rather than guessed into a
type, and can never be filtered because they never become Events.
`tests/test_event_filter_parity.py` pins both properties across every built-in
Device integration.

Suppression is not deletion. A filtered Event keeps `allowed=False` with reason
`generic_event_filtered`, the exact `filtered_event_type`, its
`filtered_event_class`, and the deciding `filter_source`, and remains persisted,
queryable, and auditable. It cannot open or extend an Episode or start actions.
When an Episode was already open, the Event is instead **attributed** to it
(`episode_id` set, participation `attachment` `attached`) so the record shows
what the camera saw during that activity, without extending its deadline,
restarting a quiescent Episode, or producing Evidence; with nothing open,
`attachment` is `no_open_episode`. Attribution never reopens a closed Episode.

Effective filtering resolves by precedence: an explicit per-Device `event_filter`
(an array, possibly empty) overrides the active Capture Profile's selector; `null`
(the default) follows the profile, and `[]` is an explicit negative that keeps
every observation while a profile filters. This specific-over-general rule means a
camera-level choice always wins over the profile-level policy, including against
its own Area. Like all participation decisions, the filter is evaluated at
canonicalization time and snapshotted with the Event, so later profile or camera
changes affect only new Events. A stored Device value that cannot be read at all
(corrupted rather than written by an operator) resolves to inherit, not to `[]`:
inventing an explicit negative from a damaged row would pin a camera out of
profile policy permanently and silently, whereas inherit keeps the operator's
current profile authoritative and heals when the Device is saved again. Neither
fallback can widen filtering.

The decision stores the profile identity and evaluation time separately from
plugin metadata. For an accepted Event it also snapshots the exact recording
target IDs selected at that moment. Action dispatch and restart recovery consume
that snapshot instead of re-evaluating the current profile, Device Area, enabled
state, or recording mode. The triggering Device's effective activity window is
snapshotted with the decision as well, so recovering an interrupted correlation
does not apply a later Device edit. A later profile or inventory change therefore
affects new Events only and cannot stop an existing capture.

After a new Episode and its triggering Event association are durable, the
engine publishes one vendor-neutral `episode.created` runtime message. Updates
to an existing or quiescent Episode do not emit it again. This is an internal
lifecycle signal for actions and operational integrations; it is not a second
Event and does not alter the portable record.

## Current module boundaries

```text
src/episode/
├── connectors/       shared ingress transports
├── ingestion/        raw-first preservation and bounded plugin dispatch
├── plugins/          lazy integrations and protocol/vendor interpretation
│   ├── onvif/        standards-based Device integration
│   ├── reolink/       direct Baichuan Device integration
│   └── hikvision/    import-empty vendor namespace and shared XML helpers
│       ├── alarm_server/
│       ├── ftp/
│       ├── isapi/
│       └── sdk/
├── media/            camera media registry and timelapse service
├── actions/          vendor-neutral snapshot action
├── capture_profiles.py  core capture-participation policy and event class filter
├── domain/event_filter.py  vendor-neutral event classes, selectors, and precedence
├── installation.py   global non-secret installation identity settings
├── notifications.py  bounded outbound Episode-start delivery
├── domain/           vendor-neutral models and identities
├── engine/           correlation and lifecycle orchestration
├── inventory/        persistent Device/Area configuration service and validation
├── plugin_api/       versioned public contract for out-of-tree plugins
├── recording/        vendor-neutral recording action
├── storage/          SQLite, immutable files, provenance, bundle projection
├── retention.py      visual Evidence lifecycle and expiration tombstones
├── api/              public HTTP representation
└── ui/               static Episode-first web interface
```

Dependencies point inward: transports, plugins, storage, actions, API, and UI
may depend on domain concepts. The domain must not depend on Hikvision, FastAPI,
SQLite, or FFmpeg. Shared transports must not import vendor parsers.

The shared-ingress implementations now cover two transport shapes. The core
HTTP transport preserves the complete Alarm Server request body, while the
configured Hikvision handler extracts `EventNotificationAlert` and emits a
normalized observation. The core FTP transport preserves each uploaded file;
the Hikvision FTP handler recognizes supported filenames and emits snapshot
Evidence. Unknown files remain visible raw deliveries. HCNetSDK Doorbell
callbacks follow the same raw-first route; native decoding remains isolated in
the SDK plugin. For explicitly configured Hikvision Cameras, a separate
supervised worker reads current stream settings and registers selectable
main/sub video handlers; it does not subscribe to camera alarm Events. Video
is streamed only on recording demand, while the core recorder remains
responsible for HLS packaging, manifests, Evidence, and retention.

The Reolink plugin owns its Baichuan TCP connection, authentication, capability
discovery, snapshot requests, RTSP media registration, subscription lifecycle,
reconnect behavior, and notification interpretation. Exact received Event
frames cross the same raw-first boundary before recognized observations are
normalized. Unsupported frames remain preserved, and the plugin remains inert
unless a Device explicitly enables it.

Within that boundary the plugin may also prepare media ahead of demand: a
snapshot fetch can start when an Event frame arrives instead of after the Event
becomes canonical, and an opt-in native preview pass (`cmdId=3`, stopped by
`cmdId=6` on every exit path) can learn a camera's codec, resolution, and
time-to-first-keyframe while warming its encoder. Both are fire-and-forget,
serialized, bounded, and counted, and neither produces a delivery. **Recording
ownership stays in the core**: the recorder owns the HLS/fMP4 bundle, its
component inventory, crash recovery, and retention. A native preview can inform
and prime capture; when selected as a recording source, its bytes enter the
core recorder rather than becoming Evidence inside the plugin.

An opt-in `native_video` setting makes the on-demand `cmdId=3` burst the
Automatic recording **source** instead of RTSP. Operators can also pin a
discovered recording source per Device. The plugin does not keep a continuous
preview session: it issues the command when a recording starts, the camera opens
with an I-Frame, and `cmdId=6` stops the burst on every exit path. The bytes are
handed to the core recorder's pipe as Annex-B access units through the
`video_handler` contract, so the bundle, manifest, Evidence, and retention remain
core-owned — only the origin of the elementary stream changes. The AAC (ADTS)
audio the camera interleaves with that video is forwarded on a second pipe and
recorded with it; ADPCM, which no measured firmware sends, is counted but not
recorded. Because the camera
leads with a keyframe, the acquisition delay (recording start → first access
unit) collapses from the ~3.5 s an RTSP keyframe-wait costs toward the measured
~0.15 s of the first native picture. A native HEVC source is written with the
`hvc1` codec tag — WebKit (Safari), the browser with the broadest HEVC playback,
requires it and rejects the in-band `hev1` tag; the parameter sets stay in
`init.mp4`, so each fragment is self-contained for decoder initialization.

Recording-source choice does not determine snapshot delivery. The media
registry prefers an event-bound snapshot fetcher for tokenized requests and
otherwise uses a snapshot-capable source, even when another connector supplies
the selected video stream.

Snapshot actions run for configured canonical Event types independently of
the optional all-Event snapshot setting. The default configured type is
`doorbell`; capture occurs only when the Device has a registered snapshot
provider. The action stores a separate Evidence item linked to the triggering
Event and its active Episode, leaving the raw delivery untouched. Device plugins
provide only the snapshot capability; the core event policy, Episode
association, persistence, and retention remain vendor-neutral.

The optional Event API is the vendor-neutral exception to plugin interpretation:
its JSON schema is already a canonical observation contract, so a core-owned
handler validates it after raw preservation. The referenced Device's stored Area
is authoritative. Unknown or disabled Devices remain unmatched receipts, and
producer identifiers provide idempotency without bypassing canonicalization.

ISAPI stream ownership, Digest authentication, idle-stream detection, reconnect
behavior, bounded stream decoding, ignored-Event policy, and XML interpretation
live in its lazily activated Device plugin. A 60-second byte-level watchdog
breaks half-open connections and exposes stream activity and reconnect counters
through plugin diagnostics. ONVIF discovery, media registration, validation,
snapshot endpoints, pull-point subscriptions, and notification interpretation
follow the same lifecycle. Complete SOAP pull responses are preserved before
derived notifications are interpreted. The application core sees only generic
plugin services, raw deliveries, media registrations, inventory updates, and
normalized observations.

The plugin context exposes narrow typed services rather than concrete core
implementations. Registration metadata is the authoritative catalog for a
plugin's operational name, integration type, activation configuration, validation,
scope, and advertised capabilities. API and inventory projections consume that
catalog instead of maintaining vendor-specific maps. Public plugin status is
validated as JSON-safe data; a broken status implementation degrades only that
plugin.

Third-party plugins use the separate, versioned `episode.plugin_api` facade.
Direct children of the mounted plugin directory may declare an
`episode-plugin.json`; manifests are inspected without importing their code and
only explicit top-level plugin configuration activates an entrypoint. The
adapter scopes Device configuration to declared Device IDs, namespaces ingress
handlers, supplies authoritative Area identity, and translates public
observations back into the core raw-first pipeline. Built-in integrations retain
their internal contract while plugin API v1 remains supported throughout beta.

Plugin API version 1 supports Device and ingress plugins. Action and processor
kinds are reserved, not implemented. Third-party Python executes in the Episode
process and is trusted rather than sandboxed; ordinary lifecycle and handler
failures are isolated, while native integrations should use supervised workers
when process-level crash containment matters.

External-plugin directories and entrypoints must resolve inside the mounted
plugin root. Factory and partial-startup failures release namespaced ingress and
media registrations. Public status projection rejects unsupported values and
redacts common secret field names; because plugins are trusted code, this only
prevents accidental disclosure and is not a sandbox.

Runtime resources are entered through one application lifecycle and released in
reverse order. Shared transports stop accepting deliveries before plugin
handlers, actions, the Episode engine, and storage are stopped. A failure in one
cleanup is logged without preventing the remaining resources from closing.
The manager bounds its waits for asynchronous plugin startup and shutdown and
uses a cancellation grace period. Work that suppresses cancellation may outlive
that wait; synchronous import, factory or status code can still block the host
event loop. These are trusted in-process extensions, not a sandbox. See the
[plugin trust and failure boundaries](PLUGINS.md#trust-and-failure-boundaries).

The optional Episode-start webhook is a deliberately small operational bridge.
Its `episode.created` handler only writes to a bounded in-memory queue; one
worker creates a credential-free Episode/Event projection and performs a
bounded HTTP request. Failures are logged without exposing the configured URL
and cannot propagate into correlation or recording. It has no retries,
delivery ledger, or recovery guarantee. Those guarantees are not provided by
the current notification contract.

Webhook settings live in the existing SQLite `system_settings` store and are
managed under **System → Notifications**. SQLite is the only configuration
source. The credential-bearing webhook URL is accepted only through a
write-only API field; public projections expose `url_configured` instead. A
separate global, non-secret External Episode URL is managed under **System →
Overview**, validated as an absolute HTTP(S) address, and used only for
additive absolute links in outbound projections. The backend never derives it
from a request or container host. Webhook updates reconfigure the subscriber
immediately. A separate test operation uses the same bounded sender without
publishing an Event or creating an Episode.

At startup, storage bootstraps SQLite and the required directories, then scopes
correctness recovery and filesystem inspection to unsealed Episodes
(`ACTIVE`, `QUIESCENT`, and `FINALIZING`). Closed Episodes are trusted sealed
history: their receipts, artifacts, Evidence, counters, and manifests are not
globally scanned or rebuilt during normal startup. The Episode engine restores
open lifecycle state; the recording engine recovers interrupted workspaces and
retries persisted `FINALIZING` Episodes after recorder recovery. An interrupted
HLS recording resumes in its existing Evidence workspace with an explicit
playlist discontinuity; it does not create a second logical recording. The
Episode engine also resumes active Events committed before a crash interrupted
correlation, using their stored participation decision and original receipt
time when available (otherwise the saved decision time) rather than current
profile settings. Intentionally excluded Events and
filtered Events already marked as having no open Episode stay unassigned.

Retention policy is loaded synchronously so the running service knows its
effective safety policy, while the initial visual cleanup runs in the
background after recorder recovery. Plugin activation remains synchronous and
capture-safe. Startup logs phase timings so slow storage, recovery, plugins, or
connectors are diagnosable without making closed-history scans part of the
critical path.


## Persistence model

SQLite is the operational index. It makes filtering and correlation efficient,
but it is not the only way to understand an incident.

SQLite runs in write-ahead-log (WAL) mode so API and engine reads can continue
while connectors commit raw deliveries. Connections use a bounded busy timeout
for brief writer contention and enforce foreign keys. The raw-delivery
connection persists its Receipt before the normalized Event or Evidence exists
and links it afterwards. A separate capture-profile connection keeps the active
pointer and its audit row in one transaction without an unrelated operational
commit splitting them. Raw-delivery transactions are serialized and always
rolled back when interrupted, including task cancellation, so an abandoned
connector task cannot retain the database write lock.

The storage layer keeps one stable repository façade for application callers,
while inventory, canonical Event, and provenance SQL live in focused stores.
Raw Artifacts describe immutable content; Receipts exclusively describe how,
when, and from where that content arrived.

Startup recovery derives Event and Evidence counters from canonical rows and
rebuilds portable manifests only for unsealed Episodes. Final manifests read
every associated Event, Evidence item, and Receipt in pages rather than cutting
off large Episodes at a fixed row count. Interrupted writes can therefore be
repaired while sealed history is left untouched and out of the normal startup
path.

Area and Device inventory is persistent configuration stored in SQLite and
managed through the UI. `episode.json` remains responsible only for system-wide
services and action defaults. Disabling inventory preserves historical
relationships, and referenced records cannot be deleted. Device type expresses
physical role, never vendor. Vendor identity is discovered when possible, while
optional vendor integrations remain separate configurations. A Device's
`configs` determine which integrations are enabled; `capabilities` describe
what the Device has actually advertised or demonstrated. Saving or deleting a
Device reconciles the running plugin set from the authoritative inventory.
Only integrations whose runtime inputs changed are restarted; built-in camera
integrations do not reconnect for edits to recording policy, a selected video
source, event filtering, or display name. Shared ingress handlers and
out-of-tree plugins compare the inventory fields they actually receive. Other
plugin instances keep their connections and registered media sources. ONVIF
and Reolink discovery merge only their own capability and metadata updates into
the latest stored Device, so a running plugin cannot overwrite an operator's
unrelated edit with an old Device snapshot. An already-running recording is
not retargeted by a Device edit, but changing the integration that supplies
its native video may interrupt that capture. Newly added Devices participate
in later qualifying Events.

A Device can be saved as `needs_setup` without claiming it is operational. This
is distinct from an intentionally disabled Device. It remains visible in
inventory but is excluded from new plugin activation, canonical Events,
Evidence, Episodes, and recording-target selection. Opaque deliveries still
cross the raw-first boundary and remain as unmatched Receipts and Raw Artifacts.
Existing recordings and historical associations are not rewritten when a
Device's setup state changes. The state is stored as a managed inventory
metadata value to preserve the current pre-1.0 database schema; callers use the
typed Device field rather than interpreting metadata directly.

The additive tables include:

- `areas` and `devices`: authoritative inventory, capability configuration,
  credentials, and active state.
- `raw_artifacts`: location, media type, byte length, SHA-256, and seal state.
- `ingestion_receipts`: source, timing, parse status, and links to artifacts,
  Events, Evidence, and Episodes.
- `events`: canonical observations with a stable deduplication key, immutable
  Capture-profile decision, and exact recording-target snapshot.
- `capture_profiles`, `capture_profile_state`, and `capture_profile_changes`:
  bounded operator policy, the single active selection, and append-only
  activation history.
- `evidence`: incident material with artifact and integrity references.
- `episodes`: lifecycle and summary index.
- `system_settings`: UI-managed installation policy such as visual retention,
  the external installation URL, and bounded notification settings.
- `evidence_expirations`: intentional Evidence tombstones after retained bytes
  are removed.

During the pre-release lifecycle, Episode supports only the current database
schema. Small, explicitly supported additive steps may be applied automatically
when they preserve existing records without reinterpretation. General schema
migration guarantees begin when the stable storage contract is declared; until
then, an incompatible development release may require a clean database.

## Episode bundles

Every correlated incident is portable as a directory:

```text
data/episodes/<episode-id>/
├── manifest.json
├── journal.ndjson
├── events/
├── snapshots/
├── recordings/
│   └── <evidence-id>/
│       ├── index.m3u8
│       ├── init.mp4
│       ├── manifest.json
│       └── segments/
│           └── segment-000000.m4s
├── other/
└── timelapses/
```

`manifest.json` is an atomic index containing the Episode, historical safe Area
and Device identity, canonical Events, receipts, Evidence, relative file paths,
byte lengths, and SHA-256 checksums. Unsealed manifests may be rebuilt while
capture is recovering. The finalization barrier writes the last manifest before
the Episode becomes closed, so a closed bundle is not silently reconstructed
from current inventory.

Each canonical Event also carries its capture participation decision — allowed,
profile identity, reason, evaluated time, and for a filtered Event the
suppressed type, its class, the deciding level, and the attachment outcome — so
an operator can tell why an observation did not drive capture without the
database or the UI. A filtered Event that attached to an already-open Episode is
counted and snapshotted with it, because it is genuinely part of what happened
there; only its power to start or extend anything was removed.

Area and Device identity snapshots are recorded when an Event is accepted into
an Episode and when participating Evidence is associated. They preserve the
name, physical role, area relationship, address, and other safe display identity
observed at capture time, including Devices selected through `on_episode` before
their recording is finalized. Credentials, integration configuration, and
stream URLs are never copied into these snapshots. Later inventory edits do not
rewrite Episode history.

`journal.ndjson` is append-only history for important bundle changes. A copied
Episode directory therefore retains its relationships even when `episode.db` is
unavailable.

The manifest and journal are derived metadata. They may evolve; original
artifact bytes are never annotated or rendered with overlays.

The Episode review timeline is also a derived projection. Vendor bounding boxes
remain Event metadata and are rendered as a separate overlay. For review only,
consecutive target snapshots can extend a short-lived detection track and later
annotated Events can update its region. A gap or explicit inactive Event closes
the track. This inference is not written back to Events, Evidence, manifests, or
raw artifacts.

Collection views use fixed-profile JPEG thumbnails generated from immutable
Evidence on demand. These files live only below `data/cache/thumbnails`, are
keyed by Evidence checksum—or stable Evidence ID when a legacy row has no
checksum—and presentation profile. They can be discarded and regenerated at
any time. The thumbnail cache has no storage
repository dependency and cannot mutate or delete Evidence, Raw Artifacts,
receipts, manifests, journals, or Episode bundle contents.

Each participating camera creates one logical recording Evidence item for the
Episode. Its filesystem bundle contains an event-style HLS playlist, fMP4
initialization data, small immutable media fragments, and a dedicated atomic
component manifest. The component manifest inventories every fragment with its
sequence, observed timestamp and duration when available, byte length, and
SHA-256 checksum. Individual fragments are implementation components: they do
not become Evidence rows or UI cards.

The workspace exists while capture is active, but the Evidence row is published
only after finalization. On shutdown Episode signals all active FFmpeg processes
before awaiting them, preserving each workspace for recovery. A restart resumes
the same bundle with a playlist discontinuity when its Episode is still active;
otherwise it finalizes the bundle. Legacy `.mp4.part` files retain their
compatibility recovery path.

Each FFmpeg child has dedicated workers for its blocking process wait and stderr
drain. These lifetime operations do not occupy the shared asyncio executor, so a
live capture cannot starve another capture's cleanup or ordinary filesystem jobs.
An incomplete finalization decision is retained in the capture state before
publication, and preserved partial components remain incomplete across retries
and recovery.

The recording action copies the camera video bitstream and transcodes audio to
AAC when present; it does not silently transcode video Evidence for browser
compatibility. Video normally arrives over a camera URL, but a plugin may instead
push framed access units on the recorder's behalf, in which case FFmpeg reads them
from a pipe and is stamped by arrival time because an elementary stream carries no
timestamps of its own. The input is the only part that changes: the recorder still
owns the child process, the bundle, finalization, and retention, and it cancels the
plugin's feed when it stops reading so a camera session cannot outlive the
recording. A source that declares audio may push framed AAC on a second pipe, and
that audio is copied into the bundle as sent, not transcoded. FFmpeg refuses an
audio input that closes empty and blocks on one that never delivers, so the
recorder starts the plugin first and gives FFmpeg an audio input only once audio
has actually arrived within a short window after the first picture; a camera
with no microphone, or with audio switched off, records video only and still
records. The picture is stamped by arrival time and the audio keeps its own
sample clock: stamping both by arrival makes ffmpeg 7 hold back whichever input
runs ahead, which measured as a camera's ~16 fps dropping to ~3 fps. Current views prefer native HLS and use the pinned,
integrity-checked hls.js CDN build only as a fallback. They are live operational
previews with standard browser video controls; Episode-specific DVR and review
controls are intentionally not part of the current-view contract. Completed
recordings remain reviewable through the Evidence player. H.264 is broadly
playable, while HEVC playback remains dependent on browser and operating-system
decoder support. Future compatibility proxies or transcodes must be separate
derived presentation artifacts.

One global visual Evidence retention policy defaults to an active but
unconfirmed 30-day period and is managed from the System UI. An administrator
must explicitly confirm the default, select another period, or disable automatic
deletion. Disabled retention remains persistently visible in the UI. Initial
cleanup runs in the background after startup recovery, then hourly; it removes
complete expired recording bundles, snapshots, embedded pictures, thumbnails,
timelapses, and other Episode-managed visual copies. The canonical Evidence row,
Raw Artifact, and portable manifest retain identity and integrity metadata while
removing recoverable file paths. Files currently being written are deferred until
a later cleanup, and failures degrade System status for operator action.
Retention is a deliberate post-closure Evidence lifecycle: it may remove
managed bytes and record their expiry, but it does not add Events, Evidence, or
associations to a sealed Episode.

Evidence correlation uses the source observation timestamp and Area while the
Episode remains mutable. Delayed uploads that arrive after the grace period are
still preserved as Evidence and receipts, but remain unassigned; they cannot
update a closed bundle. An active same-Area Episode remains the fallback for
small clock differences between independent sources only while it is mutable.

## Canonical event identity

The first implementation derives a key from:

```text
device id + observed timestamp + normalized event type + event state
```

This intentionally handles duplicate ISAPI and Alarm Server deliveries from the
same configured device. The Event API can provide a stronger producer identifier.
It scopes an external identifier by producer and Device, stores it on every
receipt, and derives the canonical key without changing the Event representation.

## Integrity and immutability

- Incoming raw deliveries and completed Evidence are SHA-256 hashed.
- Write permissions are removed when the filesystem supports it.
- File moves are collision-safe and never intentionally overwrite evidence.
- Episode association is committed before files are relocated, making an
  interrupted operation recoverable.
- Startup reconciles database paths, receipt links, and checksum-identical files
  already moved into folders only for unsealed Episodes, then rebuilds their
  manifests. Closed bundles are not rescanned as part of normal startup.
- Public APIs expose checksums and provenance, not internal absolute paths.
- Overlays and future AI output belong in annotations or derived artifacts.

This is tamper-evident local storage, not a cryptographic chain of custody.
This implementation does not provide signed manifests or external timestamping.

## Extension rules

New shared transports should submit opaque deliveries to `IngestionService`.
Device and ingress-handler plugins register narrow matchers and return a
normalized observation only after the durable boundary. Device integrations own
their protocol clients, discovery, connection supervision, validation, and
interpretation; the application must not construct protocol-specific
connectors.

Current implementation exception: Hikvision ISAPI can suppress repeated states
for explicitly ignored Event types before submission. The first observed state
and transitions pass through, but suppressed repeats have no Raw Artifact or
Receipt. This falls short of the preserve-first rule above and must not be
copied into new integrations. Prefer core capture filtering when the intent is
to stop an observation triggering recording while keeping its delivery history.

Device integrations may register multiple runtime video-source candidates per
Device. Each candidate keeps its URI and credentials inside the media registry
and supplies a bounded, vendor-neutral descriptor for the API and UI. Automatic
recording uses the integration's designated default. An operator may pin a
stable source ID for future recordings; a missing pinned source is unavailable,
not a request to fall back. Source discovery is runtime state and is refreshed
by the integration, while the selected ID is ordinary Device configuration.
Changing that ID does not switch an active recording. The registry and recorder
remain core-owned, and plugins continue to own protocol discovery and media
acquisition. The active HLS workspace also retains the resolved source ID so
startup recovery resumes the same source; legacy workspaces without that field
continue using the configured Automatic or pinned choice.

New actions should consume canonical domain messages or target-resolution
decisions. They must not subscribe directly to vendor-specific connector
payloads. Recording targets are currently resolved from the Event source and
Area; this boundary can accept future target strategies without changing
connectors or recording execution.

The UI's active-Episode current views are operational views of the HLS recording
already being captured, with short-lived snapshot previews as a startup
fallback. They are limited to Devices actively recording that Episode and never
expose camera credentials. A missing current view does not affect recording
health.

The current public product has no processor or annotation API. Any future
derived processing must preserve source evidence and provenance; it must not
replace prior results or modify source evidence.

## Dialog and keyboard contract

Every modal surface (dialogs from `dialogs.js`, the evidence carousel, the
delivery viewer and the mobile navigation sheet) activates through
`activateModal` in `src/episode/ui/modal.js`, so keyboard behaviour is the same
everywhere:

| Behaviour | Rule |
| --- | --- |
| Opening | Focus moves into the modal: the first field, or for a dialog without fields the safe action (Cancel when the action is destructive, otherwise the primary button). A modal with nothing focusable focuses itself. |
| Tab and Shift+Tab | Cycle inside the modal. Focus that has escaped is pulled back in. |
| Escape | Closes the top-most modal. It is ignored while a dialog's request is in flight (the form is `aria-busy`), so a slow save is never abandoned half-way. |
| Background | The rest of the page is `inert` and `aria-hidden` while a modal is open. An element opts out with `data-modal-exempt` (the toast area, so status messages are still announced). |
| Closing | Focus returns to the element that opened the modal, or to the page content if that element is gone. Opening a dialog from inside another replaces it and keeps the original invoker. |
| State | `body.dialog-open` is set while any modal is open. The timeline shortcuts and the stylesheet read it. |

A key handler that opens a modal and moves focus must call `preventDefault()`
first; otherwise the browser delivers the same Enter to the newly focused button
and the modal closes at once. A handler that clicks a `<button>` itself must
cancel the native activation for the same reason (it would fire twice).

Timeline shortcuts respond only while focus is inside the timeline view (the
player stage is the element made to hold it). They ignore Ctrl, Meta and Alt
combinations, IME composition, form fields, buttons, the axis, anything inside a
dialog, and any open modal. Camera keys: ArrowUp and ArrowDown move one step and
stop at the ends (no wrap), Home and End jump to the first and last camera.

The control bar keeps keyboard focus when it re-renders, and its toggles expose
state (the play and mute buttons change their accessible name, fullscreen uses
`aria-pressed`). The mobile navigation toggle reports `aria-expanded`; the closed
sheet is `inert` so its off-screen links are not in the Tab order. Animations and
transitions are reduced under `prefers-reduced-motion`.

`tests/ui/modal.test.mjs` and `tests/ui/mobile-nav.test.mjs` cover the logic;
`tests/e2e/keyboard.e2e.mjs` drives the same behaviour in a real browser (optional,
see `tests/e2e/README.md`, which also lists what still needs a manual
screen-reader review).

## Operational API projection

The API owns the stable operational representation consumed by the UI. It
projects internal connector and plugin state into vendor-neutral Services,
Integrations, Device identity, Device capabilities, and capture policy.
Connector dictionaries and plugin lifecycle objects are diagnostics inputs;
they are not UI contracts.

`/health` remains a minimal liveness response. `/api/v1/status` is the compact,
frequently-polled summary and deliberately excludes connector discovery data.
`/api/v1/diagnostics` provides richer normalized detail for the System view,
including a bounded credential-free projection of active recording progress
and recent persisted incomplete captures. The recorder treats a lack of new HLS
fragments as a stalled stream after a conservative internal window, restarts
FFmpeg, and exposes the recovery state without leaking its RTSP URL.
Device collection responses are compact; Device detail adds safe network,
policy, media-profile, and integration information without exposing credentials
or internal configuration structures.

Growing top-level collections have validated limits and offsets. Area and
Device mutation routes enforce referential safety, duplicate-address checks,
write-only credentials, and active-Area constraints. Integration support,
configured selection, and runtime health are separate states: safe validation
probes provide evidence without activating connectors, and transient failures
are never presented as proof of unsupported hardware. Device changes are durable
immediately and reconcile affected Device integrations before the mutation
request completes. Core-only policy edits leave built-in Device connections
running; endpoint, credential, Area, or integration-specific changes refresh
the affected integration. Unaffected integrations stay running. Recordings retain
their resolved source, but a changed integration may interrupt a capture that
uses its native video handler; interruption is recorded explicitly.

Receipt collection queries support deterministic offset pagination and filters
for source, outcome status, Episode, Event, and Evidence. A single-receipt route
provides direct traceability, while artifact bytes remain on the separate
artifact download route. Transport and concise outcome reason are projected as
first-class fields without removing the underlying diagnostic metadata.

## Known constraints

- Correlation is restricted to time-proximate Events within the same Area.
- The generic Event API is a trusted-LAN input, not an authenticated public webhook.
- `on_event` video devices record their own active Events; `on_episode` video
  devices record active Episodes in their Area, including Episodes opened by
  non-video sources.
- Episode minimum duration is contributed by triggering Devices; later active
  Events may extend it but no Event can shorten it.
- Recording lifetime follows Episode lifetime; ONVIF snapshot capture is
  explicit and disabled by default.
- Broader event-to-action policy is not implemented.
- Episode-start webhook delivery is best effort and is not replayed after
  failure, overload, shutdown, or restart.
- Authentication and safe Internet exposure are not implemented.
- Annotation, processing-run, and action-run persistence and APIs are not
  implemented.
- Capture resumes after an application or host restart while the persisted
  Episode remains mutable and its recording target can be reconstructed.
  Persisted `FINALIZING` Episodes are retried after recorder recovery. A
  restart may still create a capture gap or leave an unfinished fragment; these
  conditions remain explicit instead of being presented as continuous media.

These are current constraints. Proposals are not supported behavior until they
are implemented and verified.
