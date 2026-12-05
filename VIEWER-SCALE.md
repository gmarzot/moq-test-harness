# Short full-viewer tests

`bin/video-scale-suite.py` prepares short cases and assesses saved results.
Deployment identities and results belong in ignored local directories.

`--model video` preserves the existing workload. `av-stream` and `av-mixed`
create one viewer session subscribing to `catalog`, `video`, and `audio`.
Mixed delivery uses datagrams only for audio. Run A/V publishers with
`--publisher-mode namespace`: one connection owns the namespace and all three
tracks attach before its single announcement. The default upstream `track`
mode opens separate publishers and cannot qualify these A/V cases: competing
announcements can replace the upstream owner and interrupt individual tracks.

Each viewer gets constant-sized video objects at 30 fps with 60-object groups,
320-byte audio objects at 50/s (128 kbps), and a 512-byte catalog object every
second (4.096 kbps). Video rates differ from the requested rate only by rounding
to a whole object byte: 2/4/10 Mbps become 1.999920/4.000080/10.000080 Mbps.
The generator uses those actual bytes to choose the A/V population under the
requested aggregate payload budget. One viewer is three track subscriptions,
not three sessions.

These are synthetic track payloads. The catalog is not MSF JSON; subscribers
use fixed track names, not catalog discovery. The video shape is constant-sized,
not the I/B/P burst model selected by `moq-adaptive-bench --video`.

## Find a capacity candidate, then confirm it

Use an adaptive subscriber ramp to find a useful operating point. Fixed cases
are reference checks or short confirmations of a level selected by that ramp;
their requested population is not an estimate of maximum capacity. Choose a
fixed reference count from the complete per-viewer payload budget, including
audio and catalog, and divide the global count across the load clients.

For example, a 2.4 Gbps payload reference with two clients gives 1,124 viewers
at 2 Mbps video, 580 at 4 Mbps, or 236 at 10 Mbps after rounding to equal client
populations. Each viewer still opens three track subscriptions on one session.
These counts come from the workload budget, not measured relay limits.

Keep the adaptive search short, with explicit latency and delivery thresholds,
small payload steps, and separate host-bandwidth and load-generator guards.
Record why it ended: latency or delivery failure, requested population cap,
bandwidth guard, or time budget. Reaching a cap is not proof of a relay maximum.
Ensure the adaptive receiver consumes the same publisher and all required side
tracks; the built-in video presets described below have different byte shapes.

Across independent client controllers, add counts observed at the same time.
Do not add historical peaks or independently confirmed levels from different
intervals. A brief healthy plateau that is later rejected by a controller must
not remain the recommended capacity. Report recovery and an unfinished final
confirmation explicitly.

Confirm the selected level with the per-track delivery and latency assessment
below. Native adaptive aggregate health alone does not establish every track's
delivery floor or p99. Also retain the generator configuration: load-sim and
adaptive bench organize native workers differently, so a failed confirmation
needs load-host evidence before attributing the failure to the relay.

## Prepare and run

```sh
python3 bin/video-scale-suite.py prepare \
  --model av-mixed --rates 2 4 10 --aggregates 1200 2400 3000 \
  --clients 2 --duration 55 --output /tmp/viewer-cases
```

Repeat with `--model av-stream` to compare audio streams. Existing video-only
default arguments are unchanged. The 55-second publisher duration provides a
T30..50 screening window; subscriber drain/cleanup adds time. This is not a
55-second steady hold.

After readiness and source/image verification, start the same generated case
on the publisher and both clients at the same scheduled epoch. Set URL to the
trusted name on the intended private route. Each client uses the case's
per-client subscriber count, not the global total:

```sh
# Publisher only:
moq-load-sim "$URL" -f "$CASE" --role pub --draft 16 --cc-algo bbr \
  --publisher-mode namespace --publisher-report publisher-samples.jsonl \
  -i 5 --report publisher.csv

# Run separately on EACH of the two clients:
moq-load-sim "$URL" -f "$CASE" --role sub --draft 16 --cc-algo bbr \
  --subs-per-proc 100 --stagger .02 -i 5 --report report.csv \
  --track-report track-samples.jsonl
```

These commands show the load-tool arguments, not a complete assessment bundle.
The execution adapter must capture each client's actual tool output in
`output.log` and write `finished.json` with the observed `runner_exit`, alongside
`report.csv` and `track-samples.jsonl`. The assessor requires those runner-produced
artifacts; running the commands above alone does not produce them or establish
a passing assessment. See [MANAGED-HOSTS.md](MANAGED-HOSTS.md) for the adapter
contract.

The generated cases use equal publisher/receiver durations and simultaneous
starts. For matched generator comparisons with a two-second publisher lead
and five-second tail, create separate role scenarios: all publisher tracks
last 62 seconds, receivers last 55 seconds with the same 15-second ramp, and
the assessed case records `publisher_lead_s: 2`. Publisher evidence integrates
elapsed T32..52, corresponding to receiver-relative T30..50. Receiver checks
evaluate intervals ending at T30..50 and include the preceding T25 baseline,
so their combined integrated window is T25..50. These windows overlap but are
not identical. Compare cumulative differences with their actual interval
durations; absolute totals include different warmup periods and are not
comparable. The generator does not schedule this lead or extend role durations
automatically.

Use distinct report directories and fresh namespaces for every case. Your
execution adapter must handle scheduling, any SNI-to-private-IP mapping,
quiet-target checks, host telemetry, and stop cleanup; the scenario generator
does none of those. Draft 16 is a proposed common baseline, subject to a
three-track payload smoke on each target. Add an explicit per-target
compatibility option only if required. Mixed delivery needs a successful audio
datagram smoke, not merely a setup handshake. TLS verification stays enabled.

Keep application payload below the host allowance; the proposed screening
targets are 1.2/2.4/3.0 Gbps including audio and catalog. Retain the separate
whole-interface bandwidth guard and record ACK/protocol overhead, other
traffic, packet rate, CPU, steal, and clock uncertainty. Passing the largest
point is a demonstrated short lower bound, not maximum sustainable capacity.

## Current evidence limitation

Pin and verify the load-tool source on the publisher and both load hosts against
the revision and source hash in `patches/aiomoqt-track-report/manifest.json`.
The validated runtime must support multi-track subscriber groups (`tracks`)
and every other capability listed in the generated suite manifest. A version
string alone does not prove the deployed runtime contains them.

`moq-load-sim` emits one CSV row for the combined
`catalog+video+audio` group. Its `live` field counts sessions that subscribed to
every track; its RX and latency fields aggregate tracks. Its end summary has
per-track cumulative object counts and a 50% floor, plus recent-delivery
sanity checks. That is useful for smoke tests but does not demonstrate a 95%
delivery floor for each track throughout the steady interval, or timing
coverage for every required media track.

The prepared, source-hash-guarded overlay in `patches/aiomoqt-track-report/` adds
`--track-report`, namespace publisher mode, and `--publisher-report` JSONL
sidecars. All tracks in a namespace must have identical finite start times
and durations. Legacy track publisher mode remains the default. The stock
load image does not contain this patch; enable it with an explicitly
validated read-only overlay in owned test containers. The A/V commands require
a patched runtime: `--publisher-mode namespace` and `--publisher-report` on the
publisher, and `--track-report` on each receiver. Verify those capabilities
before running the examples. Unpatched aggregate output cannot qualify A/V
scale cases.

`report` accepts the sidecar and derives per-track interval bytes and objects
from consecutive cumulative counters, checks every required track and complete
viewer population on both clients, requires timestamp coverage on each live
track, and enforces the 95% delivery floor and p90/p99 thresholds per track.
Missing sidecars remain explicitly unresolved. Missing intervals, missing
worker reports, stale reports, counter resets and failures on either client
cannot pass. Video bytes cannot compensate for missing audio or catalog.

Publisher evidence is independently required for A/V assessment. Each publisher
row identifies the namespace, one transport connection, state, monotonic source
time `t`, controller `elapsed_s`, and every track's cumulative `queued_objects`
and `queued_bytes`. The assessment rejects missing tracks, multiple namespace
owners, failures, resets, telemetry gaps and insufficient steady payload on
any track. Queued bytes show publisher activity, not receiver goodput.

```sh
python3 bin/video-scale-suite.py report --suite /tmp/viewer-cases/suite.json \
  --case "$CASE_NAME" --client /path/to/client-a --client /path/to/client-b \
  --publisher /path/to/publisher
```

Each receiver sidecar row has elapsed `t`, `complete_viewers` and a `tracks` map.
Every track contains `active_viewers`, `timed_viewers`, `total_bytes`, `total_objects`,
`lat_n`, `p90_ms`, and `p99_ms`. The collector also emits a population-weighted
worker counter timestamp and oldest sample age so rate checks use actual
counter intervals and reject stale workers. Timing coverage means samples in
the current rolling TrackStats window, not a claim of timestamping every frame.
Active track viewers are accepted subscriptions, not decoded players. Delivery
is checked per track across the client population, not individually at 95% for
every viewer. Keep worst-track/worst-client percentiles separate from pooled
population percentiles.

The assessment expects the nominal five-second report grid. Under severe
controller/reporting delay it rejects missing time slots instead of stretching
the observation window and claiming a pass. Such a result needs inspection of
raw timestamps and load-host CPU, rather than an automatic relay-capacity claim.
Extra per-track aggregation and IPC fields are enabled only with `--track-report`.

Apply the reporting patch into a new overlay file without touching a checkout:

```sh
python3 patches/aiomoqt-track-report/apply-overlay.py \
  --source /path/to/matching/aiomoqt/tools/load_sim.py \
  --output /tmp/load_sim.track-report.py
```

The helper checks the original source SHA, patch SHA and resulting source SHA,
applies with zero fuzz inside a temporary directory and refuses to overwrite
the requested output. The repository contains the small patch, manifest and helper, without a copy
of the complete upstream module.

## Generator density comparison

`moq-load-sim --subs-per-proc N` groups Python sessions into processes. Its
current client construction does **not** pass a `SharedTransport`, so this
is not the shared native-worker strategy used by adaptive bench.

`moq-adaptive-bench --step-subs K` uses one shared picoquic worker per load
process and one source-port socket per viewer. Its `--video --audio --catalog`
already subscribes all three tracks on one session, but the current CLI's
predefined I/B/P profiles cannot be combined with `--sub-mbps`. At 30 fps,
GOP60, native 720p/1080p/4k video is 2.192/4.300/11.760 Mbps before side tracks.
Do not label those as exact 2/4/10 Mbps or adjust FPS silently.

Compare native Rust, load-sim, and adaptive shared-worker clients as distinct
generator configurations. Hold received media bytes, tracks/session, source
ports, draft, TLS, timing checks, duration and CPU affinity equal. First sweep
viewers per process at a modest aggregate load below the relay's configured
bandwidth allowance so relay limits do not hide generator CPU/memory cost.
Report viewers/process, viewers/native worker, viewers/vCPU, RSS/viewer,
received Mbps and packet rate alongside
latency/delivery. A relay-limited run cannot establish maximum client density.

Match the publisher as well as the subscriber model: adaptive bench's audio
shape is 341-byte objects at 46.875/s (127.875 kbps), whereas these load-sim
scenarios use 320 bytes at 50/s (128 kbps). Their object and stream creation
rates differ. For a generator comparison, both receivers must consume the
same publisher/track sequence; separately generated nominally similar audio
is not an equal workload.
