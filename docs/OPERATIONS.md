# Using Episode

This guide describes the operator-facing behavior behind Episode correlation,
recording, notifications, storage, and recovery. For deployment and network
configuration, see the [installation guide](INSTALLATION.md).

## Verify your first capture

Start with one Area and one Device before adding more integrations:

1. Add and validate the Device using its [setup guide](README.md#connect-a-device-or-automation).
   Save it ready and enabled; **Needs setup** is a draft, not working capture.
2. Enable an Event source as well as media if you want the camera to trigger
   recording. For a separate sensor or doorbell, put the recording camera in
   the same Area and select **Any Episode in this Area** (`on_episode`).
3. Check the active Capture profile includes the source and intended cameras,
   and that its event filter does not suppress the test observation. Confirm
   the retention policy before keeping real footage.
4. Trigger one expected observation, such as a motion event supported by your
   configured integration. For an automation source, use the
   [Event API example](EVENT_API.md#submit-an-event) with your own Device ID.
5. Find the Event and its Episode. Check the Device, Area and time, then open
   the recording/current view. A successful connection check alone does not
   prove that Events arrive or that playable video is being captured.
6. Let the activity window and quiescent grace finish. Reopen the Episode and
   play its finalized recording. Confirm that any gap or incomplete capture is
   visible; live preview alone is not the completion check.

An Episode without video may be valid for an event-only source. If you expected
video, check recording behavior, selected source, and **System → Recordings**.
If no Event appears, check **System → Integrations** and the integration's
troubleshooting guide. Snapshot capture is separate from video. By default,
Episode requests a snapshot for active `doorbell` Events when their Device has a
snapshot-capable integration. Set `actions.snapshot.event_types` to include
other canonical Event types, or enable `actions.snapshot.enabled` to capture
every active Event. Configured Hikvision Doorbells with HCNetSDK event
integration request the image over their already-running SDK connection. Each
image is separate Evidence and never modifies the original Event delivery.

## Areas and recording behavior

An Area is the current correlation and action boundary. Related Events from
Devices in the same Area contribute to one evolving Episode.

Each video Device has a recording behavior:

- `on_event` records when that Device emits an active Event;
- `on_episode` records whenever an active Event opens or updates an Episode in
  its Area, including Events from doorbells and non-video sensors.

A Device saved as **Needs setup** is an inventory draft, not an active capture
source or recording target. It cannot create canonical Events, Evidence, or
Episodes until marked ready. Incoming deliveries remain preserved as Raw
Artifacts and unmatched Receipts for diagnosis. This is different from
deliberately disabling a ready Device, and neither change erases historical
activity or interrupts a recording already in progress.

Media and triggering are separate: a camera may record **Any Episode in this
Area** using a validated manual RTSP stream without receiving Events itself.
ONVIF media discovery does not imply ONVIF Events are enabled. Conversely, an
Event API or SDK-only Device can trigger an Episode without a video stream of
its own.

Each Device also has an **Episode activity window**. When it emits an active
Event, the Device guarantees that the Episode remains open for at least that
many seconds. Later Events can extend the deadline but never shorten it.
Devices joining through `on_episode` follow the Episode lifetime; their own
activity window applies only when they emit a contributing Event.

`episode_timeout` is the fallback for Devices without an explicit activity
window. Inactive observations remain preserved but do not extend or shorten the
deadline, and duplicate connector deliveries do not restart actions.

When the minimum deadline passes, an Episode enters a short **quiescent**
settling state. Recordings continue during this configurable grace period. A
new active Event returns the same Area Episode to active. If the grace expires,
the Episode enters **finalizing**: normal Events and Evidence can no longer
extend or join it, while recording output already in progress is finalized.
Episode writes one final atomic manifest and then becomes **closed**. A failure
or restart leaves it finalizing for a later retry. Configure the grace period
under **System → Recordings**.

If SQLite remains unavailable beyond an Episode's full capture lease, the
recorder stops from its locally maintained monotonic deadline rather than
waiting for another database read. It parks the HLS workspace for recovery and
does not publish Evidence until the Episode reaches its `FINALIZING` barrier.
If Evidence cannot be persisted there, no completed Evidence row is published;
the workspace remains recoverable and the Recorder reports a degraded state
until retry succeeds. Episode timeout writes retry with capped backoff while
storage recovers.

Events or Evidence that arrive after the grace period remain preserved and
searchable, but unassigned. They never reopen or amend a finalizing or closed
Episode. This keeps a closed Episode a stable, sealed account of what was
observed within its lifecycle.

## Capture profiles

Capture profiles provide a small armed/disarmed-style control under **System →
Capture profiles**:

- **All Devices** is built in and dynamically includes current and future
  enabled Devices;
- custom profiles contain a fixed Device selection;
- an empty custom profile is a useful Disarmed state.

The active profile is always visible in the application shell. Profiles govern
new Episode participation, not connectivity or preservation. An excluded
Device remains connected, and Episode still preserves its Raw Artifacts,
Receipts, and canonical Events, but its active Events cannot open or extend an
Episode or start actions.

### Filtering noisy event classes

A profile can also suppress observation classes so they stop opening Episodes on
their own. Under **System → Capture profiles**, choose a preset (`No filtering`,
`Motion only`, `Motion + status`, `Motion + status + audio`, `Everything —
nothing triggers an Episode`) or `Custom…`; the live summary states exactly what
the profile filters.

**Every class can be filtered, and a Capture profile and a camera are offered
exactly the same classes.** That symmetry is deliberate: one filter has to mean
one thing, whatever it names and whoever it is applied to. The classes are
`motion` (passive scene change), `heartbeat` (routine device bookkeeping such as
`system` and periodic battery reports), `condition` (`audio_detection`),
`security` (`tamper_detection`, `tampering_detection`, `video_loss`,
`battery_low`), `detection` (`human_detection`, `vehicle_detection`,
`line_crossing_detection`, `doorbell`, `digital_input`, …), `access` records, and
`unknown` (any event type the core does not recognize).

A wired alarm input is a `detection`, not a `security` event, because it asserts
nothing about the camera — it reports that a signal **you** decided was worth
raising has been raised, and which physical terminal means what is a deployment
choice written into the camera, not a property of the signal. Both spellings
reach the one canonical type: Hikvision's `alarm` and an ONVIF digital-input
channel or `DIInput`/`DIInputStatus` topic. Selecting `detection` therefore
covers them on both cameras, and selecting it silences a wired trigger too, so
it is not a safe "just drop the object detections" choice.

Filtering is never implicit and never a deletion: nothing is suppressed unless
you name its class. Because `unknown` has to be selected explicitly, an
unfamiliar camera stays fully audible by default.

The class of an Event, and therefore the effect of your selection, does not
depend on who made the camera. Every built-in integration resolves its own
recognisable signals onto the same vendor-neutral type, and an integration that
cannot tell what a message means reports it as unrecognized rather than falling
back to a name it happens to own, so an unidentified signal cannot be muted by a
`heartbeat` selection on one camera and kept on another. A camera whose topic
list includes things Episode does not interpret keeps those deliveries preserved
and counts them under that plugin's Device status, which is where to look when a
camera appears silent.

Suppressing `security` is the choice most likely to cost you evidence: it means
the camera does not record itself being tampered with, losing its picture, or
running down. It is available at both levels, but a camera with its own `security`
selection is marked `Tamper / video loss not captured` in the Device list so the
state is visible without opening the dialog.

A filtered Event is still preserved and queryable. When an Episode is already
open it is attributed to that Episode for the record — visible in the timeline —
but it does not extend the Episode, restart a quiet one, or start any capture.
The Activity view labels it `Filtered · <class> · by <profile>`, or names the
camera when the camera decided.

Changing profiles never interrupts an existing recording. Episode persists the
participation decision and selected action targets so a restart or later
configuration change cannot reinterpret already accepted activity.

## Episode-start notifications

Episode can send one optional HTTP POST when a new Episode is created. It
supports a versioned generic JSON payload and a Discord-compatible embed.
Configure the destination, format, timeout, and test action under **System →
Notifications**. Changes apply immediately.

The webhook URL is a write-only secret. The UI displays a fixed mask:

- leave the mask unchanged to preserve the destination;
- paste a new URL to replace it;
- delete the mask and save to clear and disable notifications.

The global **External Episode URL** under **System → Overview** supplies
clickable links for notifications and future outbound integrations. Episode
does not infer or trust the HTTP request host; review and explicitly save the
browser's separately labeled suggested address. Until it is saved, Overview
shows **Not configured** and outbound notifications omit the Episode link.

Generic payloads include the Episode, triggering Event, Area, Device,
timestamps, state, and relative UI path. An absolute `episode.url` is added only
when the global external URL is configured. Discord embeds show the Area,
Event, Device, time, and an optional link to the ongoing Episode.

Delivery is intentionally best effort: one bounded in-memory queue, a short
timeout, and no retries or history. A slow or unavailable destination cannot
stop capture, but a notification can be lost during failure, overload,
shutdown, or restart.

## Recording alerts

**System → Alerts** lists warning alerts for retained, incomplete recordings
whose HLS playlist validation or finalization needs review. Open the related
Evidence and Episode to inspect the preserved recording components and their
diagnostics. The alerts disappear when their source Evidence expires under the
retention policy.

The list is newest first and paginated. An empty page means there are no alerts
to show for that page and view; it is not a report of overall recording or
system health. If a refresh fails, the page keeps the last successful results
for that same page and query with a stale notice. Use **Retry** to refresh them.
If no results have loaded for the current view, the page shows a generic error
and a **Try again** button. Changing page or query never reuses another view's
results.

## Recordings and live review

Recordings are rolling HLS/fMP4 bundles. Each participating camera contributes
one logical recording Evidence item to an Episode, backed by a playlist,
initialization file, immutable media fragments, and a checksummed component
manifest. This allows playback while the Episode is active and keeps the whole
recording portable.

Before publishing a recording as complete, Episode validates that the playlist
has an fMP4 initialization reference and at least one non-empty fragment that
it actually references. It adds `#EXT-X-ENDLIST` only after that validation
succeeds. If the playlist is invalid, or FFmpeg leaves an uncommitted temporary
component, the bundle is marked **Incomplete** and the original components are
preserved and inventoried. A structurally valid playlist can still be played
as a partial capture; an invalid playlist is not sent to the video player.
The validation result and FFmpeg exit code are retained for diagnosis.

In **Devices → Edit → Recording source**, **Automatic** uses the preferred
source registered by the active integration. When integrations discover more
than one usable stream, the list shows their provider, protocol, and any known
resolution, frame rate, or codec. These details distinguish an active profile,
advertised camera capability, an observed stream, and unknown information;
advertised modes do not prove what the camera is currently transmitting. A
source can be pinned for future recordings. If that exact choice is unavailable,
Episode reports the problem rather than quietly recording from a different
stream. Updating the selection does not alter an already-running recording; its
active workspace retains the resolved source ID for restart recovery as well.
Device configuration can be saved before asynchronous plugin discovery finishes;
recording starts only after a usable source is available.
The source URI and credentials are never part of the public Device projection.

`actions.recording.fragment_seconds` controls the target fragment duration
(four seconds by default). Camera keyframe intervals can make fragments longer.
This controls playback latency and file granularity, not Episode duration.

By default each recording is pulled over the camera's RTSP stream. A Reolink
device can instead record from an on-demand native `cmdId=3` burst
(`configs.reolink.settings.native_video: true`): the camera opens the burst
with an I-Frame on tested cameras, which can reduce startup delay compared with
waiting for an RTSP keyframe. Timing depends on model, firmware and configuration;
see the [Reolink media notes](REOLINK-SETUP.md#media). The bundle,
manifest, Evidence, and retention are unchanged — only the bytes' origin differs.
Native recording is off by default; enable it after confirming the camera
streams the chosen `preview_variant` natively.

For ongoing recordings, the UI uses the browser's native HLS support when
available. Browsers without native HLS use the pinned hls.js light build from
jsDelivr as a fallback; those browsers require Internet access to load it.
H.264 with AAC has the broadest compatibility; HEVC/H.265 is preserved without
transcoding and plays only when the browser and operating system provide a
decoder. HEVC recording is written with the `hvc1` codec tag (Safari/WebKit, the
main HEVC-capable browser, requires it and rejects the in-band `hev1` tag); the
parameter sets live in `init.mp4`, so every fragment is self-contained for
decoder initialization.

While an Episode is active, **Ongoing recordings** are treated as live
operational previews. They use the browser's standard muted video controls and
do not add Episode-specific seeking, review, or NOW controls. The preview may
trail the newest captured frame by a small buffering interval. When the Episode
closes, the preview is marked complete and the resulting Evidence remains
available through the normal Evidence player for review.

### Timeline

**Timeline** is the default view and the first item in the left navigation.
For a selected date and camera it shows a camera list, a vertical 24-hour
axis, the player, and a detection grid of snapshot Evidence.

The date field uses `DD/MM/YYYY` and is stepped with the adjacent arrows or
the calendar picker. The axis zoom covers 24 h, 12 h, 6 h, 1 h, and 15 min.
Clicking the axis seeks the player; dragging scrubs within the current
recording without re-attaching the stream. The player provides play/pause,
±10 s, speed (0.5×–16×), mute, fullscreen, and an export button that opens
the clip's HLS playlist in a new tab. An Episode link appears while the
current segment belongs to an Episode. The detection grid shows 4, 8, 16, or
32 rows, or ALL rows with virtualized scrolling; selecting a detection seeks
the player and highlights the tile.

Keyboard: `Space` plays/pauses, `←`/`→` seek ±5 s, `Shift+←`/`Shift+→` pause
and step one frame, `↑`/`↓` jump to the previous/next snapshot, `+`/`-`
zoom, `[`/`]` step speed, `m` mutes, and `f` toggles fullscreen.

Current camera views are operational previews. They become Evidence only
through an explicit preservation action.

A camera URL capture is bounded: FFmpeg gives up on a camera that accepts the
connection and then stops answering after 15 seconds of silent socket I/O, and
that attempt reconnects like any other ended capture. Failed and reconnecting
recordings report FFmpeg's own last message as part of their reason, in
`System → Recordings` and the logs. That message is truncated and stripped of
the camera username and password, because FFmpeg prints the full stream URL,
credentials included, whenever it cannot open it. Host and port are kept so the
failing camera is still identifiable.

FFmpeg is launched with a synchronous local process-creation call so the recorder
owns its process handle before yielding to Episode finalization. Process creation
is normally brief, but an operating-system stall inside `Popen` has no hard
application-level deadline. This is separate from the RTSP socket timeout above.
After the handle is assigned, recorder shutdown waits up to five seconds for the
child to exit before killing it.

## Shutdown and recovery

During shutdown, Episode signals all active FFmpeg processes together and
leaves their HLS bundles recoverable. Concurrent stop requests send at most one
termination signal to each child, allowing FFmpeg to finish its HLS playlist;
an unresponsive child is forcibly stopped after the five-second exit timeout.
On startup, capture can continue in the
same logical recording with a discontinuity marker when its Episode remains
active. Finalizing Episodes are retried after recorder recovery; a failed
finalization remains visible as finalizing instead of being silently marked
closed. If FFmpeg exits while an Episode is still active, the recorder keeps its
existing HLS workspace and retries with capped backoff; it does not create a
second recording Evidence item for the same camera and Episode. A Device outage
therefore appears as reconnecting until capture resumes or the Episode ends.
The Episode engine also resumes Event-to-Episode correlation interrupted after
an Event was persisted, without changing that Event's original capture decision.
Closed Episodes are trusted sealed history and are not scanned or rebuilt during
normal startup.

Startup loads the retention policy synchronously, then runs the initial visual
cleanup in the background. Plugin activation remains synchronous so configured
capture paths are ready before connectors begin delivering. Phase timing logs
identify slow startup work without making old Episode directories part of the
critical path.

Use **System → Recordings** to inspect active, reconnecting, stalled, or
interrupted captures.

### Active manifest freshness

The `manifest.json` beside an active HLS playlist is a sidecar inventory, not
the live progress source. Episode refreshes it at most once every 60 seconds
while capture is running. This is a refresh cadence, not a strict maximum-age
guarantee: startup or reconnect delays and slow filesystem scans can extend how
old the sidecar is. Finalization rebuilds the inventory from the complete
bundle; use the active recording view or playlist for current progress rather
than treating a temporarily absent sidecar entry as a missing fragment.

### Recover an interrupted capture safely

1. Check the Episode state and **System → Recordings**. An `ACTIVE` or
   `QUIESCENT` Episode can resume the same HLS workspace after a restart, with
   an explicit playlist discontinuity. A `FINALIZING` Episode retries bundle
   finalization; do not start a second recording or move its workspace.
2. Let the Episode finish its lifecycle and inspect the resulting Evidence.
   Episode marks output incomplete when the playlist or its referenced
   components are invalid, or temporary media could not be committed. Incomplete
   components are preserved and inventoried for diagnosis; they are not
   successful complete recordings.
3. If the Episode remains `FINALIZING` or the recording stays interrupted,
   preserve the entire `data/episodes/<episode-id>/recordings/` directory and
   relevant logs. Check writable storage and database health. If a service
   restart is needed, use the existing data volume and run only one Episode
   instance against it; startup resumes mutable workspaces or retries
   finalization. Do not hand-edit `index.m3u8` or `manifest.json`, delete
   fragments, or remove the workspace as a repair step.
4. Treat an `incomplete_recording` on a `CLOSED` Episode as preserved partial
   output, not as media that will be appended later. Closed Episodes are sealed;
   copy any needed components before separate, deliberate cleanup.

## Data and portability

Runtime data lives under `./data`. Each Episode directory contains its raw
payloads, Evidence, an atomic `manifest.json`, and an append-only
`journal.ndjson`. The directory remains understandable even if the SQLite
operational index is unavailable.

Original Evidence is immutable and checksummed. Detection regions, thumbnails,
timelapses, transcodes, and future AI results are derived material and never
replace the original bytes.

Each Episode records a safe historical snapshot of its Area and participating
Device identities at capture time, including recording targets selected by
`on_episode`. Names or addresses changed later in Devices do not rewrite that
history. Credentials, integration configuration, and stream URLs are excluded.

Back up or synchronize `./data` separately when its contents matter. Copies
outside Episode are not governed by Episode's retention policy.

## Retention

Episode automatically removes managed visual Evidence after 30 days by
default, and that default is active from the first start, before anyone has
confirmed it. Under **System → Storage** an administrator confirms the policy or
chooses another period; confirming only acknowledges or changes it and is not a
precondition for deletion.

**System → Storage** also flags two conditions. If the stored policy cannot be
read, Episode uses the 30-day default and says so; saving a policy clears the
notice. If the period is longer than the 30-day default, the jurisdiction note is
highlighted, because requirements for keeping surveillance material vary.

Disabling automatic deletion requires confirmation and leaves a persistent UI
warning. Cleanup runs initially in the background after startup recovery and
then hourly. It removes original and derived visual files together and leaves
an integrity-bearing expiration tombstone. Retention is the deliberate
post-closure Evidence lifecycle: it may remove managed bytes and record their
expiry, but it does not add Events, Evidence, or associations to a sealed
Episode. Legal and operational requirements vary; exported Evidence and
external backups need their own lifecycle policy.

Eligibility is decided when bytes are about to be removed, not when the sweep
starts. Evidence and Event pictures that belong to an `ACTIVE`, `QUIESCENT`, or
`FINALIZING` Episode never expire; those of a `CLOSED` Episode expire once older
than the policy period. Visual material that is not assigned to any Episode ages
out on the same period, because it has no closure to wait for. Files an active
recording is still writing are skipped and retried on the next sweep.

A file that more than one Evidence item or Event picture points at is removed only
when the last of those references expires; expiring one reference leaves the bytes
for the others and tombstones just that item. An expired item keeps its identity,
size, and checksum, so the tombstone stays truthful.

Expiry runs in a fixed order: bytes are removed, the tombstone is committed, then
the Episode's `journal.ndjson` and `manifest.json` are updated. A failure before
the commit leaves the item available and the next sweep retries it. A failure
after the commit leaves a correct tombstone with a journal that does not mention
it; on every start, before the first sweep, Episode appends the missing journal
entries from the database and rebuilds the affected manifests. This repair never
removes bytes and is safe to repeat. A cancelled sweep rolls back its uncommitted
database writes and releases the cleanup lock.

Cleanup works through candidates in bounded batches (200 at a time) ordered by
time, so a large archive never becomes one list in memory or one long
transaction; each item is expired and committed on its own. Every item ends in
one outcome: expired, skipped because its Episode is not closed (or it was
already handled), skipped because an active recording is still writing it, or
failed. A skipped item is reconsidered by the next sweep. A failed item stays
available and is retried by the next sweep; a file that is already missing is not
a failure. **System → Storage** and the diagnostics report counts for the latest
sweep (examined, expired, skipped, failed, and whether it completed, failed, or
was cancelled) without file paths or error text; details stay in the log.
Stopping Episode mid-sweep leaves every item either fully available or fully
expired, and the next sweep continues from whatever remains.

Retention consent, review before first deletion, and legal holds are separate
decisions; this behavior does not change what is enabled or confirmed.

### Previewing a retention change

Before **System → Storage** or first-run setup saves an enabled policy, the
confirmation dialog shows the existing confirmation sentence and policy notices,
then a read-only preview below them. It states the current and proposed policy
(`Current: 30 days (not yet confirmed). Proposed: 7 days.`), what the change does
(shortening makes more material eligible, lengthening makes none and restores
nothing, disabling stops deletion so storage grows until removal), and a bounded
estimate of what **confirming will delete**:

- *Already eligible and waiting for cleanup*: material older than the current
  effective period that no sweep has removed yet. Every enabled save runs one
  cleanup pass immediately, so confirming an unchanged or longer period can
  still delete this backlog (recently closed Episodes, items an earlier sweep
  skipped or failed, material missed while cleanup was degraded).
- *Newly eligible*: material the proposed period adds.
- Unassigned items, incomplete recordings, and embedded Event pictures are
  counted and itemized; the total includes pictures.

The preview is an estimate. Byte figures are lower bounds ("N or more"): they sum
only recorded sizes of files that would actually be removed. Items without a
recorded size, files shared with another live Evidence item or Event picture
(removed only when every reference expires), and recordings whose bundle
directory would not be removed are counted but reported separately, and
time-lapse files are not counted. Very large archives are counted up to a
bounded number of rows and labelled "at least" with a partial-count note; if the
count does not finish within its time budget the dialog says the amount is
unknown and you can still confirm. The preview runs on its own read-only
database connection, so it does not stall or interrupt capture, and it reports
counts only: no paths or identifiers. It also reports how many items in
Episodes that are still open are protected (never deleted until the Episode
closes), when the next hourly cleanup is due, and the outcome of the last one.

The preview grants no deletion authority and changes nothing, including the
confirmation time. Cleanup still rechecks every item when it deletes it, so an
item that joined an open Episode after the preview is kept. Deleted items leave
an expiry record; exported and externally stored copies are not covered.

At most two previews count at once and identical ones share a single count. If
a preview cannot get a slot within its time budget the API answers `429` with
`Retry-After: 2` and the dialog shows the same retry state as any failed
preview: Retry is offered, and disabling is still allowed.

An enabled save must carry the fingerprint of the preview the operator reviewed
for that same proposal (`preview_fingerprint` in the REST API); a preview of one
period cannot confirm another. Without it the API answers `428` ("Review
the retention preview before confirming."); if another operator changed the
policy after the preview, or the saved period differs from the previewed one, it
answers `409` ("The retention policy changed after
this preview. Review the new preview before confirming."). Neither changes the
policy or runs cleanup; the dialog refreshes and asks for a second confirmation,
as it also does when a preview is more than five minutes old. Disabling
automatic deletion never needs a preview, so it is never blocked, and if the
preview cannot be loaded the dialog offers a retry and blocks only enabled
saves. This check detects a changed policy; it is not authentication, which
remains a separate security concern ([Security](SECURITY.md)).

### Storage size

**System** shows how much space Episode data uses from a cache that a background
scan refreshes about every 15 minutes, so opening the page never walks the data
directory. Right after startup it shows **Calculating…** until the first scan
finishes. Retention removals of known size adjust the figure immediately.
Anything the cache cannot size (such as removing a recording bundle) or a change
that overlaps a scan marks the figure **approximate, updating** until the next
scan corrects it. If a scan fails the last measurement is shown and marked as
such. Free and total filesystem space are read at request time. On very large
archives a scan can take a while and generates read I/O; it does not block
requests or capture.
