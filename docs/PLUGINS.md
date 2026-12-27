# Plugin authoring

Episode's beta lifecycle establishes plugin API v1 as the supported contract for
out-of-tree Device and ingress plugins throughout the beta cycle. A plugin can
be copied into the mounted `plugins/` directory and activated through
configuration without changing, rebuilding, or importing from Episode's
internal source tree.

The contract is intentionally small. Additive capabilities may appear during
beta, but an incompatible contract will use a different `plugin_api` version
rather than silently loading incompatible code.

## What a plugin owns

A plugin may connect to an external Device or protocol, preserve opaque
deliveries, and interpret its own preserved deliveries into normalized Event or
Evidence observations. A Device plugin may also register an assigned camera's
runtime media sources and snapshot endpoints. Episode still owns:

- durable raw-artifact and receipt creation;
- Device and Area authority;
- deduplication and correlation;
- Episode lifetime and action policy;
- Evidence storage and portable Episode bundles.

In particular, a plugin reports an observation; it does not choose the Episode
deadline. Core correlation resolves the authoritative Device and applies that
Device's activity window after successful processing.

### Register recording sources

Device plugins can register one or more selectable video sources for each
assigned Device. The source URI and credentials are runtime-only; the UI and
Device API receive only the safe `VideoSourceInfo` description. Use stable,
non-secret source IDs across reconnects so an operator's saved choice continues
to identify the same stream. If a source is removed or temporarily unavailable,
an explicitly selected source is reported unavailable and Episode does not
silently switch to another one.

```python
from episode.plugin_api import MediaSource, VideoMode, VideoSourceInfo

context.media.register(
    MediaSource(
        device_id=device.id,
        stream_uri=main_stream_uri,
        username=device.username,
        password=device.password,
        source="acme-camera",
        video_source=VideoSourceInfo(
            id="main",
            name="Main stream",
            protocol="rtsp",
            metadata_kind="capabilities",
            modes=(VideoMode(width=2560, height=1440, frame_rates=(15, 20, 25)),),
            default=True,
        ),
    )
)
```

Register each independently selectable profile/transport with its own stable
ID. `default=True` identifies the plugin's preferred source for **Automatic**;
if no source is marked default, Episode keeps the first registered usable
source as the default. This flag is not a claim that advertised capability
settings are currently active.
Use `metadata_kind="configured"` for active profile configuration,
`"capabilities"` for camera-advertised modes, `"observed"` for measured stream
properties, and `"unknown"` when details are unavailable. Do not manufacture
resolution, frame rate, or codec values from a URL or profile name. The Device
configuration stores only the chosen ID; recording remains owned by Episode's
core recorder and an active recording is not switched when that setting changes.

A plugin also does not decide whether an observation drives capture. The core
maps canonical `event_type` strings to event classes and applies the Capture
Profile or Device selector (`docs/ARCHITECTURE.md`). Map vendor topics to the
existing canonical types and pass anything you cannot attest to through
verbatim: an unrecognized type is `unknown`, which an operator must select
explicitly before it is suppressed, so a camera stays audible by default. Do not
invent or rename types to make a message fall inside
or outside a class — that moves a capture-coverage decision into plugin code and
makes the operator's policy unreadable. Dropping messages before the core sees
them (for example a vendor `ignore_events` option) stops *interpretation* and
produces no canonical Event; use it only for traffic that should never become an
Event, and say so in the plugin's own documentation.

Built-in Device integrations declare the vendor spellings they recognise, the
canonical type each one means, and the vendor documentation that says so, in
`episode/plugins/event_vocabulary.py`. Fill a row in from your vendor's
documentation rather than from a captured payload or from another adapter's
naming, and replace `needs-documentation` in the same change;
`tests/test_event_vocabulary.py` fails when a row is added without a citation,
when an adapter emits a canonical name the class model does not know, or when two
spellings of one signal land in different classes. An undocumented signal is
carried as `unknown` until its row exists — that is the safe state, not a bug
to route around by guessing a type.

Plugins must import only from `episode.plugin_api`. Modules below
`episode.plugins`, `episode.ingestion`, `episode.storage`, and `episode.engine`
are implementation details and may change without a plugin API version change.

Action and processor plugin kinds are reserved for later contracts. External
plugins can register URI-based media for core recording and snapshot actions;
they cannot replace those actions or supply native media callbacks through v1.
AI processing and historical reprocessing are not v1 extension points.

## Directory and manifest

Each plugin occupies one direct child of the mounted plugin directory:

```text
plugins/
└── my-sensor/
    ├── episode-plugin.json
    └── plugin.py
```

`episode-plugin.json` describes the plugin without executing it:

```json
{
  "schema_version": 1,
  "id": "acme-tripwire",
  "name": "Acme Tripwire",
  "version": "0.1.0",
  "plugin_api": "1",
  "kind": "device",
  "entrypoint": "plugin.py:create_plugin",
  "capabilities": ["events"],
  "manufacturer_scope": ["Acme"],
  "device_types": ["camera", "sensor"],
  "configuration_schema": {
    "type": "object",
    "properties": {
      "port": {"type": "integer", "minimum": 1, "maximum": 65535}
    }
  }
}
```

`manufacturer_scope` is optional targeting metadata used by Device onboarding;
it does not activate or execute a plugin. Use an array for a vendor-specific
plugin, or the explicit string `"universal"` for a vendor-neutral Device
integration. An omitted field is `unspecified` and is not advertised as a
universal match. `device_types` is also optional and limits recommendations to
the listed physical roles. Existing manifests without these fields remain
valid, but are informational until explicitly configured.

The onboarding catalogue reads these fields from the manifest without
importing plugin code. An unconfigured third-party plugin may be shown as an
informational candidate, but it cannot be selected for validation or started
until its normal `episode.json` activation entry is present. A configured
plugin's runtime assignment is still controlled by that activation entry; the
version-1 external plugin contract does not expose a generic validation hook,
so manifest metadata alone never authorizes a probe.

Supported version-1 kinds are `device` and `ingress`. The entrypoint must be a
relative `.py` file inside the plugin directory followed by a callable name. A
larger plugin may use `package/__init__.py:create_plugin`; normal relative
imports inside that package are supported. `configuration_schema` documents the
settings contract for tooling. At present, the plugin remains responsible for
validating its setting values. Plugin directories and entrypoints that resolve
outside the mounted plugin root are rejected.

Episode reads manifests at startup but imports code only for plugins explicitly
enabled in `episode.json`. Unrelated files—including native SDK libraries—are
ignored unless their directory contains a manifest for a configured plugin.

## Activate a plugin

First create the Device and assign its Area in Episode's UI. Then add a top-level
entry to `episode.json`:

```json
{
  "plugins": [
    {
      "id": "acme-tripwire",
      "enabled": true,
      "device_ids": ["garden-tripwire"],
      "settings": {
        "port": 9876
      }
    }
  ]
}
```

`device_ids` is an explicit permission boundary. A Device plugin receives only
the active Devices listed there, including their connection credentials and its
plugin-specific Device configuration. It cannot see credentials belonging to
other Devices through the public context. An unknown or disabled Device makes
the plugin fail with a configuration error rather than silently broadening its
scope.

Each entry also accepts an optional core-owned `drain_timeout` (seconds,
default 5, at most 300). It bounds how long in-flight ingress dispatches of
that plugin may drain during stop or reload before the remainder is cancelled;
see [stop, drain, and reload ordering](#stop-drain-and-reload-ordering).

Restart Episode after changing plugin files or configuration. Plugin state,
version, errors, handler counters, and assigned Device integration state appear
under **System** and **Devices**.

## Implement the lifecycle

The manifest factory receives an `episode.plugin_api.PluginContext` and returns
an object with three methods:

```python
from episode.plugin_api import PluginContext, PluginState, PluginStatus


class MyPlugin:
    def __init__(self, context: PluginContext):
        self.context = context

    async def start(self) -> None:
        pass

    async def stop(self) -> None:
        pass

    def status(self) -> PluginStatus:
        return PluginStatus(state=PluginState.READY)


def create_plugin(context: PluginContext) -> MyPlugin:
    return MyPlugin(context)
```

Do not open connections, start threads, or perform network I/O at module import
time. Validate configuration in the factory and acquire runtime resources in
`start()`, with rollback on partial failure. If a factory raises, Episode can
remove registered ingress/media resources but cannot recover arbitrary sockets
or tasks the factory created before returning. `stop()` must close connections,
cancel owned tasks, and return promptly. Episode bounds asynchronous startup to 60 seconds and shutdown to 15
seconds; a timeout fails only that plugin and does not prevent other configured
plugins from starting or stopping. These bounds cannot protect Episode from
synchronous blocking code, which is another reason to install only reviewed
plugins.

Saving a Device restarts only integrations whose relevant inputs changed;
other plugin instances stay connected. Built-in camera integrations ignore
core-only recording policy, source selection, filter, and display-name edits.
An out-of-tree plugin is refreshed when a field in its assigned public
`DeviceConfig` changes, including its plugin-specific configuration, but not
for unrelated core policy fields. The restart is at plugin granularity, so if
several Devices share one plugin, editing one relevant input may briefly
disconnect the others. A plugin that supplies native video must cleanly end an
active handler on `stop()` so the recorder can mark an interrupted capture
honestly. Shared built-in ingress handlers declare which inventory fields they
actually use.

## Stop, drain, and reload ordering

Every runtime start is one *generation* with a unique owner token carried by
every registration the generation makes (ingress handlers and media sources).
Stopping or replacing a plugin follows one ordered sequence:

1. The manager starts one monotonic shutdown deadline (15 seconds by default)
   and immediately fences the generation. The plugin's `stop()` hook may finish
   owned teardown, but it cannot admit new submissions, registrations or
   dispatches. The hook and drain share the manager budget.
2. In-flight ingress dispatches of that generation are drained to the smaller
   of the remaining budget and the per-plugin `drain_timeout` (seconds, default
   5, at most 300). Episode reserves the final 20% of the manager budget, up to
   2 seconds, for cancellation, durable terminal outcomes and mandatory
   cleanup. No fresh drain window starts after the deadline. Every durably
   accepted delivery receives a completed, drained, stale or cancelled outcome.
3. Only then are the generation's registrations, media sources, and imported
   modules released. If the stop hook times out or mandatory cleanup cannot
   be confirmed before the deadline, Episode reports degraded shutdown and
   blocks unsafe replacement.

Fencing guarantees:

- A stopped or replaced generation cannot submit deliveries or mutate
  registrations, media, or diagnostics; those actions fail with a bounded
  `StaleGenerationError` (a `RuntimeError` subclass) and no side effects.
- Removal is owner-scoped: a delayed cleanup from an old generation can never
  remove a replacement generation's registrations or media, even though the
  deterministic handler and media identifiers are reused.
- Media registrations are staged from factory entry until startup succeeds.
- Plugin submissions retain each registration identity during raw storage.
  A replacement cannot claim those bytes. Cancellation during a
  committed upload read leaves the artifact intact and the Receipt rejected
  with a reason.
- A handler completion that arrives after its handler was unregistered is
  recorded as a stale outcome and its result is never applied.
- Queue, drain, cancel, reject, and stale counters stay explainable through
  bounded retired handler diagnostics after unregister.
- The generation's entrypoint module and its helper submodules are removed
  from `sys.modules` on stop and after manifest, import, factory, or partial
  startup failures. Each load reads the Python entrypoint and package helpers
  from source, even for same-size edits within one timestamp tick.

These guarantees cover asynchronous lifecycle paths. Episode makes no claim of
protection against arbitrary synchronous plugin code that never yields to the
event loop.

## Preserve before interpreting

Register a handler, then submit exact source bytes through the public ingress
service:

```python
from episode.plugin_api import (
    EventObservation,
    HandlerRegistration,
    HandlerResult,
    RawDelivery,
)


async def interpret(delivery):
    return HandlerResult(
        claimed=True,
        event=EventObservation(
            timestamp=delivery.received_at,
            event_type="tripwire",
            source="acme:tripwire",
        ),
    )


context.ingress.register(
    HandlerRegistration(
        id="events",
        matcher=lambda delivery: delivery.media_type == "application/octet-stream",
        handler=interpret,
    )
)

await context.ingress.submit(
    RawDelivery(
        device_id=context.devices[0].id,
        received_at=received_at,
        payload=exact_source_bytes,
        source="acme:tripwire",
    )
)
```

Episode seals and checksums the `RawDelivery` and creates its receipt before the
handler sees `StoredDelivery`. A malformed payload should therefore return a
claimed `HandlerResult` with `ReceiptStatus.REJECTED`; do not discard it before
submission. Ordinary handler exceptions and cooperative timeouts reject that
receipt and update health metrics. The current handler timeout relies on cancellation
cooperation: suppressing cancellation can delay dispatch and is unsupported.
Keep matchers fast and nonblocking; synchronous plugin code cannot be preempted
by these asynchronous timeouts.

### Reserved provenance fields and collision policy

Core-owned routing and provenance fields identify which plugin produced a
delivery and which Device it belongs to. Plugins can never override them:

- The core reserves `plugin_id`, `device_id`, `area_id`, `source`, `transport`,
  `external_plugin`, `vendor`, `vendor_conflicts`, and
  `provenance_rejected_keys`. Only *top-level* keys carry authority. A reserved
  key nested inside caller data is inert. Delivery metadata accepts `vendor`
  as input to the namespace described below.
- `area_id` is reserved but is not copied into delivery metadata: Area identity
  travels as a first-class delivery, envelope, and Receipt field.
- At delivery admission, the core keeps its own values for conflicting keys.
  Episode preserves the rejected caller values verbatim under
  `vendor_conflicts.<key>` and lists the keys in `provenance_rejected_keys` so
  the original input remains auditable.
- Handler results: a `HandlerResult.metadata` that sets a reserved key, an
  Event/Evidence `metadata` that sets an identity key (`plugin_id`, `device_id`,
  `area_id`, `external_plugin`, namespace keys), or an Event/Evidence `source`
  inside another plugin's `plugin:<id>` namespace is rejected as malformed. The
  stored envelope remains preserved and the Receipt records the rejection. The
  `plugin:` namespace test is whitespace- and case-insensitive, so
  `Plugin:other` and ` plugin:other` are rejected too; a plugin may state its
  own `plugin:<id>` identity or any non-namespaced vendor label such as
  `acme:tripwire`, which is presentation only.
- Matcher authority comes from the plugin's registration and its assigned
  Devices; vendor metadata is never consulted for routing or matching.
- A plugin can supply untrusted vendor metadata in `RawDelivery.metadata["vendor"]`.
  Episode stores it once under `vendor.<registered_plugin_id>` without a conflict
  record. Core routing, matching, and provenance projection use core-owned fields.
- Receipt `metadata.plugin_id` identifies the Device plugin that submitted a
  delivery, when applicable. Receipt `metadata.external_plugin` identifies the
  registered external plugin when its claim is selected. The canonical Event
  stores the selected registration in `metadata.ingress_handler`. The public
  Event origin uses that registration to identify the interpreting plugin and
  retains a vendor label such as `acme:tripwire` as its `source`. See the
  [REST API guide](API.md#receipts-and-raw-deliveries).

### Handler outcomes and Receipt diagnostics

A matcher returning `False` is a normal nonmatch. A handler can also abstain by
returning `HandlerResult()` (or another valid result with `claimed=False`,
`status=accepted`, and no observation). Neither creates a claim or vetoes
another handler. If no handler claims the delivery, Episode keeps its
storage-only `accepted` Receipt.

A claimed `accepted` result may contain no observation, one Event, or one
Evidence. With no observation it also leaves a storage-only `accepted` Receipt.
A claimed `ignored`, `rejected`, or `unmatched` result must contain no
observation; it records that outcome without creating an Event, Evidence, or
Episode. An `accepted` Event or Evidence is resolved by the core. For example,
an unknown, disabled, or **Needs setup** Device can make that Receipt
`unmatched`.

```python
from episode.plugin_api import HandlerResult, ReceiptStatus

# Valid abstention: this handler makes no claim.
return HandlerResult()

# Valid claim, but the delivery has no canonical observation.
return HandlerResult(claimed=True)

# Deliberate outcomes never carry an Event or Evidence.
return HandlerResult(claimed=True, status=ReceiptStatus.IGNORED)
return HandlerResult(claimed=True, status=ReceiptStatus.REJECTED)
return HandlerResult(claimed=True, status=ReceiptStatus.UNMATCHED)
```

Episode classifies these results as malformed: a return value other than
`HandlerResult`, an unsupported status, a value of the wrong type in either
observation field, both observation fields set, an observation without a claim,
or an observation paired with any status other than `accepted`. A malformed
result is a dispatch failure, not a deliberate rejection. It cannot provide a
valid claim or observation. The external-plugin boundary accepts only the public
`episode.plugin_api.EventObservation` and `EvidenceObservation` classes; an
internal or otherwise lookalike observation object is malformed even if it has
the same fields.

Receipt precedence does not depend on handler registration or completion order:

1. Two or more valid claims reject the Receipt as
   `multiple_ingress_handlers_claimed_delivery`. This conflict takes precedence
   over any other dispatch failure.
2. With zero or one valid claim, any matcher exception, handler exception,
   timeout, or malformed result rejects it as `ingress_handler_failed` and
   blocks all interpretation. One or several failures have the same aggregate
   outcome. A claimed `ignored`, `rejected`, or `unmatched` result is not itself
   a dispatch failure.
3. With one valid claim and no failures, Episode uses its declared outcome and
   processes an observation only when its status is `accepted`.
4. With no claims and no failures, Episode keeps the storage-only `accepted`
   Receipt. A nonmatch or abstention does not veto another claim.

The preserved Receipt records per-handler entries in its `metadata` under
`ingress_handlers`. Each entry includes the registered handler ID and state;
failures include a safe diagnostic such as `Handler failed.`, `Handler timed
out.`, `Matcher failed.`, or `Malformed handler result.` Exception details are
not copied into these public diagnostics. A multi-claim Receipt also records the
claiming IDs under `handler_conflict`. See the [REST API guide](API.md#receipts-and-raw-deliveries)
for how to find a Receipt and download its Raw Artifact.

The adapter supplies the assigned Device and Area to normalized observations.
A plugin cannot redirect an observation to an unassigned Device by changing its
result. Use `dedup_key` only when the source protocol provides a genuinely
stable observation identity.

A `device` plugin's handlers receive only deliveries submitted by that same
plugin, and Episode forces observations back to the assigned Device and Area. An
`ingress` plugin instead registers matchers over deliveries already preserved by
shared non-plugin transports such as HTTP or FTP. It receives no Device
credentials unless `device_ids` are explicitly assigned, but it may return a
parsed `device_id` or `device_address` for core resolution. Because an ingress
plugin can inspect matching shared payloads, enable only plugins you trust.

## Register camera media

A Device plugin that discovers media can make it available to Episode's existing
recording and snapshot actions:

```python
from episode.plugin_api import MediaSource

context.media.register(
    MediaSource(
        device_id=context.devices[0].id,
        stream_uri="rtsp://camera.example/live",
        snapshot_uri="http://camera.example/snapshot.jpg",
        username=context.devices[0].username,
        password=context.devices[0].password,
        profile_token="main",
    )
)
```

Only explicitly assigned Devices may be registered. Call
`context.media.unregister(device_id)` when replacing an endpoint; Episode also
removes media owned by the plugin during shutdown. Media registration is runtime
state: it does not rewrite evidence or editable Device configuration.

### Plugin-native snapshot and video sources

A protocol that cannot serve media over plain HTTP can register callables on the
in-tree media source instead of URIs. `snapshot_fetcher` returns
`(content, content_type)` or raises, and is preferred over `snapshot_uri`.
`video_handler` is its symmetric counterpart for recording: Episode calls
`handler(push)` and the handler pushes Annex-B access units with `await
push(chunk)` until it returns, raises, or is cancelled, and `codec_hint` names the
elementary-stream demuxer (`h264` or `hevc`) from a real capability rather than a
guess. These callbacks remain in-tree contracts. The public `plugin_api.MediaSource`
supports URI-based sources and optional safe `VideoSourceInfo` metadata, but
out-of-tree plugins cannot supply snapshot or video callbacks until that contract
is agreed and versioned.

The recorder keeps writing the same HLS bundle either way; only where the bytes
come from changes. Fragmentation, the component manifest, finalization, retention,
and the incomplete-versus-recording decision stay core-owned, and a handler never
chooses an Episode, a deadline, or an Evidence type.

The failure contract follows that ownership. A handler that raises, or one whose
bytes the recorder's FFmpeg cannot decode, ends the recording and its bundle is
published as an incomplete capture rather than a plausible-looking recording. A
handler that returns while the Episode is still recording is also an incomplete
capture; normal recording shutdown cancels the handler. If a handler is blocked
handing over one chunk for longer than the recorder's write timeout
(`PIPE_WRITE_TIMEOUT_SECONDS`, 10 seconds) is treated as a stalled source, which
ends the attempt the way a dead connection does. A handler is always cancelled when
its recording stops, so a plugin cannot leak a camera session past the recording it
fed.

## Working example

[`examples/plugins/udp-sensor`](../examples/plugins/udp-sensor) is a complete,
dependency-free Device plugin. It accepts UDP messages in the form
`event_type:active` or `event_type:inactive`, preserves each datagram exactly,
and emits a normalized Event.

To try it from a release checkout:

```bash
cp -a examples/plugins/udp-sensor plugins/udp-sensor
```

Create a Sensor Device in the UI, configure `example-udp-sensor` as shown above,
and expose the configured UDP port with a local `compose.override.yaml`:

```yaml
services:
  episode:
    ports:
      - "9876:9876/udp"
```

After restarting Episode, send a test message:

```bash
printf 'tripwire:active' | nc -u -w1 episode-host 9876
```

The example is educational and is not intended as an authenticated production
protocol.

## Trust and failure boundaries

Third-party plugins are trusted executable Python code. API version 1 is not a
sandbox: a plugin can consume CPU or memory, block the event loop, access files
available to the Episode process, and read credentials for its assigned
Devices. Install only reviewed plugins and keep the `plugins/` mount read-only.

Episode isolates ordinary startup, status, handler, timeout, and shutdown
exceptions so one failing plugin does not prevent other configured integrations
from operating. Resource registrations made by a plugin are removed even when
its factory or startup fails. Common secret fields in status output are redacted,
but this is a guard against accidental exposure rather than a security boundary;
generic identifier fields such as `token` remain visible because some protocols
use them for non-secret profile identity, and trusted code can still disclose
data under arbitrary names. Native code that requires stronger crash isolation
should use a supervised worker process, as the built-in Hikvision HCNetSDK
integration does. Process-level sandboxing and third-party dependency
installation are outside the version-1 contract.

## Author checklist

Before publishing a plugin, verify that it:

- declares manifest schema version `1` and plugin API `1`;
- imports public integration types only from `episode.plugin_api`;
- performs no network, thread, or process work during module import;
- is not imported when it is installed but unconfigured;
- accepts only explicitly assigned Devices and cannot claim another Device's
  credentials or media registration;
- submits exact source bytes before parsing and preserves rejected deliveries;
- reports useful lifecycle and instance health without credentials or private
  paths;
- closes connections, tasks, registrations, and media during `stop()`;
- never assumes that plugin shutdown alone finalizes core recording actions;
- contains tests for valid input, malformed input, duplicate delivery, startup
  failure, timeout, and cleanup.

The included UDP sensor is both the minimal repository layout and the CI-backed
reference implementation. Episode's test suite loads its real manifest and
entrypoint, submits a datagram, verifies raw preservation and Episode creation,
and exercises plugin failure isolation.
