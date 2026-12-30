# Contribution transports

`moqbench contrib` sends one live MPEG-TS service over an emulated WAN with each contribution
transport in turn, under the same seeded impairment, and measures what comes out: end-to-end delay
PCR by PCR, residual loss, output breaks at fixed playout buffers, the share late or lost at equal
latency budgets, recovery overhead, and recovery from outages. The lanes are SRT, RIST and MoQT
(moq2ts over moqx, and aiomoqt over moqx).

## Quick start

```bash
docker build -t moqbench-contrib-tools:dev   -f build/contrib-tools.Dockerfile build
docker build -t moqbench-contrib-ffmpeg:n9.0.2 -f build/contrib-ffmpeg.Dockerfile build
docker build -t moqbench-contrib-moq2ts:dev  -f build/contrib-moq2ts.Dockerfile build
docker build -t moqbench-contrib-aiomoqt:dev -f build/contrib-aiomoqt.Dockerfile build   # AIOMOQT, AIOPQUIC: other versions
docker pull ghcr.io/openmoq/moqx:v0.3.7-amd64

./bin/moqbench contrib up docker-contrib-example          # namespaces, veths, routes; prints the checks
./bin/moqbench contrib calibrate docker-contrib-example   # what the emulator applies, per profile
./bin/moqbench contrib run docker-contrib-example example-contrib --scenario dev \
    --lane srt --lane moqt-moq2ts --profile random-loss --variant D=4xRTT --variant relay_cc=bbr2 --repeats 1
./bin/moqbench contrib report results/contrib/<run>       # re-analyze run folders
./bin/moqbench contrib explain results/contrib/<run>      # why each late stretch was late
./bin/moqbench contrib regrade results/contrib/<run>      # pixel-exact pictures (capture_ts = true)
```

Results land in `results/contrib/<deployment>-<stamp>/<NNN>-<lane>-<profile>-<variant>-r<repeat>/`,
with `suite.json` and `host.json` beside them. `results/` is ignored by git. Each run prints one
line: delay, PCR loss and breaks at its first output (for a MoQT lane, the first playout buffer), late
or lost at each D from raw arrivals when the lane has them, the anchor's offset over the one-way delay,
the absolute score (for SRT, from the captures) and lossless pictures, each with its counts, then the
publisher, relay, subscriber and playout CPU in cores (and the extra viewers' delivery, restarts and CPU,
see Many subscribers). A short run
is flagged `SHORT` and warned about. A run fails, flagged `EVENTS`, when a planned link event before its end did
not happen or its command failed.

## Topology

```
 src ──wa0/va0── wan ──vb0/wb0── dst          one host, one CLOCK_REALTIME
  │  239.79.0.1:5000                 │  239.79.0.2:6000.. (outputs)
  tsp regulate → senders, input tap  receivers → playout → output taps, analyser
```

- Three network namespaces, each held by a container (`mbc-<deployment>-src|wan|dst`), joined by
  plain veth pairs: no bridge, NAT or conntrack. `wan` routes between the two /24s.
- Segmentation offloads are off on every veth, and RPS steers each veth's receive queue to its
  namespace's CPUs, and so does the multicast dummy in each endpoint. Without RPS a sender that
  migrates between CPUs reorders its own packets.
- Each lane process runs in its own container inside one namespace. Its signals reach every process
  of its pipeline, so files flush on stop. Every container carries the label
  `org.moqbench.contrib=<deployment>`, and `down` removes only those.
- Sources fan out on a multicast group over a dummy interface in `src`; outputs do the same in `dst`.
- `dual_path = true` adds a second, independent pair of links (`va1`/`vb1`).

**Placement.** MoQT lanes cross the WAN on one hop of the two:

- `last-mile` (default): publisher and relay in `src`, the subscriber in `dst`. The relay's delivery
  to the receiver is impaired.
- `first-mile`: the relay in `dst`. The publisher's delivery to the relay is impaired.

With `relay = "none"` (first-mile only, aiomoqt LOC and MSFTS lanes) there is no relay: `sub_media`
listens on raw QUIC in `dst` and `pub_media --pub-ns` in `src` dials it across the WAN, one hop with
the sender calling the receiver, as SRT's caller and listener do. The publisher's controller is on
that hop.

SRT and RIST are one hop either way.

**Many subscribers.** `subscribers = N` in a test (default 1, up to 200) runs N − 1 extra viewers on
each MoQT lane with a relay, each subscribing to the lane's track through it, to measure relay fan-out
cost and the measured subscriber's delay at N viewers. Only the first subscriber feeds the output
taps, the playout and the scores; the viewers discard what they receive.

- They run in the relay's namespace and dial it on `127.0.0.1`, so their traffic never crosses the
  impaired hop: in `first-mile` that is `dst`, beside the measured subscriber; in `last-mile`, `src`,
  beside the publisher. They share that namespace's cores unless the docker deployment defines a
  `viewers` node, whose `cpus` they take instead:

  ```toml
  [[nodes]]
  name  = "viewers"
  roles = ["viewers"]
  cpus  = "12-15"     # required
  ```

- `viewer` picks the program: `moq2ts` (default), `moq2ts-receiver`, with its statistics in
  `viewer<i>.json`; or `sub_media --ts-out -`, a Python process per viewer and so heavier. Their TS goes
  to a byte counter (`viewer<i>.bytes`). `moq2ts-receiver` reads TS tracks on draft 18 only, so the LOC
  lane and other `draft`s run `sub_media` viewers instead (LOC: `--analyze`, its report in
  `viewer<i>-analyze-*.csv`).
- Viewers start after the measured subscriber, 16 at a time, one container each (`viewer2` …
  `viewerN`), and reconnect like it. The measurement window, and with it the fault timeline, opens
  `join_s` after the source starts or 3 s after the last viewer is up, whichever is later; the fixture is
  60 s longer to allow for it, and `join_s` in `meta.json` is the one used. A file source plays once, with
  its events timed from its first datagram, so its window cannot wait: set `join_s` long enough.
- **A run fails** when a viewer did not receive the stream, or when the viewers were up too late for the
  window (`late`). Each viewer must have received 90 % of what the window held, or of what the measured
  subscriber got when the publisher's hop held both back, in non-null TS bytes (LOC: video frames).
- `summary.json` has `viewers`: `n`, `received`, `short` (the viewers that fell short), `floor` and
  `least` (what each owed and the least any got, in `unit`), `restarts`, `up_s` and `late`. Viewer restarts
  are not in `reconnections`, which counts the measured receiver's. `capture` writes no qlog for
  viewers. `meta.json` records `viewers`: count, program (and why it differs from `viewer`), namespace, the
  node whose cpus they use, and the URL. Lanes without a relay run none, and a test whose lanes have no
  relay is rejected.

**Joins.** `joins = true` in a test measures a viewer joining a stream that is already on air, in place of a
measured receiver. It runs the `srt` and `moqt-aiomoqt-msfts` lanes, `last-mile`, so the viewer's whole
path is the impaired one. `suites/example-joins.toml` is an example.

- When the window opens, one viewer joins every 6.05 s until it closes, so each join falls 50 ms later in a 1 s
  group. Each is stopped with SIGTERM after 4.8 s, and killed 1.2 s later if it is still running. The first 4 s
  from its first datagram are scored.
- **MoQT:** `sub_media --ts-playout D --playout-deadline D` holds its output D behind live and drops what is late, as
  SRT does. It asks for the open group from its start: by a joining FETCH on draft 18, a fill on draft 22.
- **SRT:** the sender listens and the viewer calls it, latency D. It starts where the stream is. One sender
  serves one viewer.
- `subscribers = 2` keeps one viewer on beside the relay, so that the stream flows and the group's start is in
  the relay's cache. Without it aiomoqt-relay pauses the publisher 0.5 s after each viewer leaves
  (`--pause-after`), and the next join waits for the publisher's next group.

## Impairment

All of it lives in `wan`, so no endpoint or relay socket is charged for queued packets. Each
direction has a fixed tree built once per run, on its egress interface:

```
root 1:  netem limit 100000 delay D [slot MIN MAX] rate 1gbit [loss gemodel p r 1-h 1-k] seed S
10:      netem delay 1ms reorder P%       (when the profile reorders)
20:      tbf rate CAP burst B limit Q     (CAP = cap x the stream's Ethernet rate; Q = 60 ms at CAP)
30:      fq_codel                         (cap_aqm = "fq_codel": replaces tbf's drop-tail FIFO)
```

- **Jitter** uses `slot`. `rate 1gbit` keeps the delay line FIFO, so jitter does not reorder;
  reordering is a separate, small stage.
- **Events** change the tree in place (`tc qdisc change`, restating every netem parameter). Outages
  add the direction's ingress interface to an nft set that one counted drop rule matches. Outages run
  on their own timeline thread, so qdisc changes planned at the same moment do not delay their end;
  an outage of up to 1 s runs as one command that adds the block, sleeps and removes it, so it lasts
  its planned length plus one nft call. With a file source, events are anchored instead (see below).
- **Bottleneck buffer.** `cap_latency_ms` sizes the tbf FIFO as queueing delay at the cap rate (60 ms
  by default). The bloat profiles deepen it to bloated sizes; with `cap_aqm = "fq_codel"` FQ-CoDel at its
  defaults manages that queue instead. The queue is set in bytes, at least two full frames, and a `rate`
  event leaves those bytes alone, as a device's buffer does: at half the rate the same queue takes twice
  as long to drain.
- **Bucket.** The tbf bucket is 1 ms at the cap rate, at least two full frames, so what a sender sends at
  once leaves at the cap. `cap_burst` (bytes, or a size like `"64kb"`) sets a larger one: it passes
  unshaped after a pause and adds as much to the queue. `provisioned` uses it to stand in for a policer.
- **Cross traffic.** A `cross` event runs iperf3 from `src` to a server in `dst` through the same
  tree, so the queue it builds depends on load: a TCP flow (the kernel's controller, or `cc`) fills
  the bottleneck buffer the way a competing upload does. The k-th cross event uses port 5201 + k.
- **Counters.** nft accounting counters count every packet per direction before any qdisc, and cross
  traffic apart. Each run records them every second, with every qdisc's packets, drops and backlog.
- **Reported loss** is the loss applied, not the loss commanded: netem drops, cap drops and outage
  drops are reported apart.
- **Seeds.** The two directions have different seeds; every lane of a repeat sees the same loss
  pattern. netem restarts its PRNG at the seed a `change` restates, so every event change restates a
  fresh one: the pattern never replays from an event.

Profiles are `profiles/contrib/<id>.toml`, found over the MOQBENCH_CONFIG folders first and then this
repository, so a config folder's `profiles/contrib/` adds profiles and, on a name clash, replaces the
repository's. Scenario-specific event schedules belong there, as profiles that `base` one of these:

| id | name | RTT | jitter (slot) | forward loss | cap | events |
|---|---|---|---|---|---|---|
| `lan` | control LAN | 1 ms | — | — | 2.0× | — |
| `random-loss` | reference WAN | 50 ms | — | 0.5 % random | — | — |
| `regional-clean` | clean regional | 20 ms | 0–2 ms | GE 0.02 % | 2.0× | — |
| `national-managed` | managed national | 60 ms | 0–6 ms | GE 0.1 % | 1.5× | 200 ms loss run, 64 ms link fail |
| `transcontinental` | unmanaged transcontinental | 80 ms | 0–16 ms | GE 0.5 % | 1.5× | 256 ms outage, 8 ms route step |
| `intercontinental-good` | intercontinental, good | 100 ms | 0–10 ms | GE 0.3 % | 1.5× | 128 ms outage, 4 ms step |
| `longhaul-lossy` | long-haul unmanaged | 250 ms | 0–20 ms | GE 1 % | 1.3× | 400 ms outage, 16 ms step |
| `intercontinental-bad` | bad intercontinental | 400 ms | 0–50 ms | GE 3 % | 1.2× | 1.6 s outage and 64 ms step every 2 min; 0.5 s loss runs |
| `cellular-handover` | cellular uplink | 60 ms | 0–20 ms | GE 2 % | 1.5× | handover gap and RTT rise; rate dip to 0.8× |
| `leo-satellite` | LEO satellite | 60 ms | 0–14 ms | GE 0.4 % | 1.5× | 45 ms burst and RTT step every 15 s |
| `outage-ladder` | outage ladder | as `transcontinental` | | | 1.5× | 0.5, 2, 5, 30 s: forward only, then both |
| `bloat-cable` | bloated cable uplink | 30 ms | — | — | 2.5×, 500 ms FIFO | TCP upload 20 s on, 20 s off |
| `bloat-cellular` | cellular uplink, deep buffer | 60 ms | 0–10 ms | — | 1.2×, 1 s FIFO | rate dips to 0.8× (8 s) and 0.5× (5 s) every 30 s |
| `cable-fqcodel` | bloat-cable with FQ-CoDel | 30 ms | — | — | 2.5×, FQ-CoDel | as `bloat-cable` |
| `cloud-path` | real path only (VMs) | 0 ms added | — | — | — | — |
| `cloud-lossy` | real path, unmanaged loss (VMs) | 0 ms added | 0–16 ms | GE 0.5 % | 1.5× | as `transcontinental` |
| `cloud-bloat` | real path, bloated uplink (VMs) | 0 ms added | — | — | 2.5×, 500 ms FIFO | as `bloat-cable` |
| `cloud-outage-ladder` | real path, outage ladder (VMs) | as `cloud-lossy` | | | 1.5× | as `outage-ladder` |
| `clean-50`, `clean-100` | clean provisioned path | 50 / 100 ms | — | — | — | — |
| `provisioned` | dedicated access or cloud interconnect | 40 ms | — | GE 0.01 % | 1.25×, 64 kB bucket, FIFO of 64 kB + 5 ms | 200 ms route flap |
| `isp-transit` | best-effort ISP transit | 100 ms | — | — (from the queue) | 2.0×, 100 ms FIFO | 4 TCP uploads 10 s every 41.7 s; 256 ms outage; 8 ms step |
| `geo-satellite` | GEO satellite IP link | 600 ms | — | GE 0.01 % | 1.5×, 100 ms FIFO | rain fade to 0.75× for 30 s (assumed) |
| `starlink-business` | LEO business uplink | 40 ms, redrawn | — | GE 0.4 % each way | 30 Mb/s, 150 ms FIFO | capacity, delay and a 60 ms loss burst every 15 s (assumed sizes) |
| `transit-outage-ladder` | outage ladder on `isp-transit` | 100 ms | | | 2.0× | as `outage-ladder` |
| `random-stress` | random-loss envelope | 100 ms | — | random 3 % | — | — |
| `fifo30-q35-rtt20`, `fifo30-q35-rtt90` | 30 Mb/s FIFO bottleneck | 20 / 90 ms | — | — | 30 Mb/s each way, 35 ms FIFO | — |

**Broadcast contribution set.** `clean-50`, `clean-100`, `provisioned`, `isp-transit`, `geo-satellite`,
`starlink-business`, `transit-outage-ladder` and `random-stress` cover the paths large-scale contribution
uses: provisioned or cloud interconnect, best-effort transit, satellite and LEO. On them loss comes from
queues, policers and outages over a small floor, as measured paths show; random loss is kept to one
labelled envelope. A profile's `role` says which it is: `control`, `realistic`, `envelope` or `stress`;
`basis` cites its sources and names the parameters that are assumed.

- **Profile keys.** `role`, `basis`; `forward`, `reverse`: `delay_ms` (default RTT/2), `slot_ms`, `rate`,
  `loss = { gemodel = [...] }` or `{ random = PCT }`, `reorder_pct`, `cap` or `cap_mbit`,
  `cap_latency_ms`, `cap_burst`, `cap_aqm` (`fifo` or `fq_codel`), `seed`. `[[event]]` tables have a `kind`:
  - `outage`: `for_ms`, `direction`;
  - `step`: `delta_ms`, `for_s`;
  - `rate`: `factor`, `for_s`;
  - `cross`: `for_s`, `proto` (`tcp`, default, or `udp`), `load` (udp: its rate as a multiple of the
    stream's), `streams`, `cc` (tcp);
  - `drop`: `at_ms`, a list of points in ms from the first source datagram, increasing and at least
    20 ms apart, and `direction` (`fwd`, default, `rev` or `both`). File sources on docker only.

  Every other event takes `at_s` and an optional `every_s`. `at_s` may be fractional.
- **Inheritance.** `base` extends another profile.
- **Run length.** `run_s` sets a minimum length for runs on that profile (synthetic sources).

```toml
# <config>/profiles/contrib/replay-a.toml
id   = "replay-a"
base = "fifo30-q35-rtt20"

[[event]]
kind   = "drop"            # one datagram at each point
at_ms  = [4000, 4250.5, 9000]
direction = "fwd"

[[event]]
kind   = "outage"
at_s   = 6.5               # from the first source datagram (file source)
for_ms = 120
direction = "fwd"
```

**Anchored events.** With a file source the run picks an anchor 3 s ahead on the src host's
CLOCK_MONOTONIC, and the source starts there (below). On docker a waiter process in `wan`, started
before the anchor, runs the events: the source tap sends it the receive time of the first source
datagram, and it sleeps until that time + `at_s` or `at_ms` on the same clock and issues each action
itself. Outages and drop arms are nft set changes sent as one acknowledged nfnetlink batch each; step
and rate changes run `tc` from there. If the tap reports nothing within 1 s of the anchor, events are
timed from the anchor and `anchor_end` says so. Cross traffic stays on the controller's timeline, timed
from the anchor. On VMs every event runs from the controller, as for synthetic sources, and drop events
are PENDING.

**Drop event.** Each point has its own rule after the outage rule:
`iifname @armK limit rate 1/day burst 1 packets counter name "dropK" drop`. Its set `armK` is empty
until the point, when the waiter adds the direction's ingress interfaces (both of them for `both`);
the one-packet token bucket, which refills once a day, then passes exactly one packet to the drop:
the first datagram at the wan ingress after the arm (after an outage ends, if one is on), cross traffic
apart. The rule is never removed during the run; spent, it matches nothing more. A packet socket on the
ingress interfaces records the first datagrams after each arm, without holding up the next event. The
point fixes the time of the drop, not the media in the datagram: that depends on the sender.

**faults.jsonl** for an anchored run holds the waiter's records: `anchor_ready` (anchor on both clocks,
lead, whether nfnetlink and the packet socket are available); `first_datagram` (`origin`, the time
events count from, its `offset_ms` after the anchor, and `seen`, false when it is the anchor itself);
one per action with `at_s` (planned), `t_s` (when it was issued), `arm_s` (the set change's start and
acknowledgement), `t0`, `t1` (CLOCK_REALTIME) and `via` (`netlink`, or `nft` when falling back); for
drops also `dropped_packets` and `size` (from the rule's counter: 1 and the IP length of the datagram
taken), `seen` (the first datagrams after the arm: time, interface, length) and `drop_s`, the first of
them with the counted size; and `anchor_end` with any errors. Times in seconds count from the first
source datagram.

## Source

| tier | video | audio | multiplex |
|---|---|---|---|
| `mpeg2-20m` (primary) | 1080p25 MPEG-2, 17 Mb/s CBR, 1 s closed GOP | MPEG-1 Layer II 192 kb/s | 20 Mb/s, null-padded |
| `mpeg2-8m` | 720p25 MPEG-2, 6.5 Mb/s | as above | 8 Mb/s |
| `mpeg2-40m` | 1080p25 MPEG-2, 36 Mb/s | as above | 40 Mb/s |
| `h264-20m` (LOC lane) | 1080p25 H.264, 17 Mb/s CBR, 1 s GOP | AAC 192 kb/s | 20 Mb/s |
| `h264-720p30` | 720p30 H.264, 1.8 Mb/s CBR, 2 s GOP | AAC 192 kb/s | 2.2 Mb/s |
| `h264-1080p30` | 1080p30 H.264, 3.7 Mb/s CBR, 2 s GOP | AAC 192 kb/s | 4.3 Mb/s |

- **Fixture.** PAT/PMT every 100 ms and PCR every 20 ms. FFmpeg n9.0.2 encodes `testsrc2` once
  per tier and length into `.testbed/contrib/<deployment>/sources/`.
- **Pacing.** `tsp -P regulate --pcr-synchronous` paces the fixture on its PCR to the source group
  in 1316-byte datagrams.
- **Soak.** The `soak` scenario sets `source_mode = "live"` for runs of hours.
- **LOC lane.** It needs H.264, so it uses `h264-20m` whatever the suite's tier; with a file source it
  needs the file to be H.264 and is PENDING otherwise.

**File sources.** A suite may declare recorded TS files and a test names one as its `source`:

```toml
[file_source.clip-a]
file    = "clip-a.ts"     # in <work>/sources (.testbed/contrib/<deployment>/sources on a local host)
sha256  = "<64 hex digits>"
codec   = "mpeg2v"        # or "h264", "hevc"
mux_bps = 20000000        # optional: measured from the PCRs when left out
warmup_s = 0              # optional: seconds of PAT/PMT warm-up ahead of the stream

[[test]]
type     = "contribution"
lanes    = ["srt", "moqt-aiomoqt-msfts"]
profiles = ["replay-a"]
source   = "clip-a"
scenario = "replay"       # e.g. join_s = 0, drain_s = 5
```

- The file is never encoded. Before the first cell it must be in the sources folder with that sha256;
  a missing file or another digest stops the run. Its size and `mux_bps` give its duration; when
  `mux_bps` is left out it is measured between the first and last PCR of the first PCR PID
  (`mux_from = "pcr"` in `meta.json`). SRT's `inputbw`, the repair FETCH history and cross-traffic
  loads use that rate.
- It plays once. `tsp` starts on a FIFO and regulates at the constant `mux_bps` (not on the PCRs, which
  would release the packets ahead of the first PCR at once); a feeder opens the FIFO, sleeps until the
  anchor and writes the file into it, then 350 null packets as a CBR mux keeps sending, so a packager
  holding a partial object completes it. Its start is in `source-feed.json`; `meta.json` has `anchor`
  and `first_datagram` (the input tap's first datagram against the anchor, in ms).
- `warmup_s` (default 0, off; up to 2.5): that long before the anchor the feeder sends one datagram of
  the file's first PAT, its PMT and five nulls to the source group. A publisher that reads its input's
  program before connecting is then connected and subscribed when the stream starts; without it,
  its connection and subscription overlap the start. Taps capture the datagram but do not count a
  PAT/PMT/null-only datagram as the stream's start.
- The run measures from `join_s` (which may be 0) to the end of the file, then drains `drain_s`;
  `seconds`, `--seconds`, `run_s` and `source_mode` do not apply. MoQT subscribers on relay lanes
  still start 3 s after the source, as for synthetic sources.

## Lanes

| lane | sender (src) | receiver (dst) |
|---|---|---|
| `srt` | `srt-live-transmit` from the source group, caller | `srt-live-transmit` listener to the output group |
| `rist` | `ristsender -p 1` | `ristreceiver -p 1` |
| `moqt-moq2ts` | `tsp` → SRT (latency 100) → `moq2ts-cli --transparent --draft 18 --quic-idle-timeout 3000` → moqx | `moq2ts-receiver --draft 18` → PCR-locked playout |
| `moqt-aiomoqt-loc` | `pub_media --ts udp://@…` (LOC) → moqx | `sub_media --frame-log` (sha1 per frame) |
| `moqt-aiomoqt-msfts` | `pub_media --ts udp://@… --msfts --msfts-packets 7` → moqx | `sub_media --ts-out` → PCR-locked playout |
| `moqt-aiomoqt-dual` | `pub_media` to one aiomoqt-relay over two paths | `sub_media --ts-out` → playout |
| `moqt-moq2ts-aiomoqt` | as `moqt-moq2ts` | `sub_media --ts-out` → PCR-locked playout |
| `moqt-aiomoqt-moq2ts` | as `moqt-aiomoqt-msfts` | `moq2ts-receiver --draft 18` → PCR-locked playout |

**SRT** sets `-chunk:1316` and `lossmaxttl=32` on both ends, and takes its input from UDP, never a
pipe. Its buffers and flight window hold at least (latency + RTT + 1 s) of input at 1.5×, doubled.
`latency` = D.

**RIST** uses `buffer` = D, `rtt-min` = RTT/2 and `rtt-max` = 2 × RTT + 40, a reorder buffer of at
least 25 ms (more than the profile's slot), and `bandwidth` = 1.5 × the multiplex.

**moqx v0.3.7** runs from its release image:

- configuration: `MOQX_CC` (the `relay_cc` sweep, default `bbr2`), 16/256 send and receive packets
  per loop, a 32 MB UDP buffer, 8 threads, cache on, path MTU ignored, `[18, 16]` versions in that
  order, jemalloc with `MALLOC_CONF=thp:always`;
- every MoQT lane uses draft 18, except the aiomoqt MSFTS endpoints under `draft`;
- admin counters are sampled every second.

**aiomoqt-relay** replaces moqx with `relay = "aiomoqt"` in a test: `moq_interop_relay --quic` from
the aiomoqt image, with `--cc-algo` from `relay_cc` (default `bbr`). The relay-admin sampler runs
only for moqx. `relay = "none"` takes no `relay_cc`; its runs carry the variant key `relay=none`.

**moq2ts** is built from pinned commits (v1.4.0-rc5) against moqxr v0.4.25, and the receiver against moq5.
That receiver reads the catalog aiomoqt 0.15 publishes.

- **Carriage.** Transparent (`--transparent`, an alias of `--unmodified`): every source packet is
  forwarded unchanged, null packets included, so the output TS equals the source.
- **Ingest.** `ingest = "stdin"` replaces the SRT ingest with `--video /dev/stdin`.

**aiomoqt** lanes probe the image's tools before a run:

- `pub_media --ts udp://@GROUP:PORT` reads the source group directly; without it, `udp2pipe.py`
  feeds `--ts -`.
- `pub_media` runs with `--reconnect`: a session lost in an outage longer than QUIC's idle timeout is
  redialled and published again, as SRT's caller reconnects.
- The LOC lane matches frames on the sha1 that `sub_media --frame-log` writes; the source tap
  hashes each H.264 frame as the LOC payload aiomoqt's demuxer yields. Without `--frame-log` it
  falls back to `--pipe video` into an H.264 tap matched on slice data.
- The MSFTS lane carries the TS packets unmodified (`--msfts`, 7 per object), and `sub_media
  --ts-out` writes them on arrival to the common playout and taps. It reports PENDING until the
  image has `--ts udp://`, `--msfts` and `--ts-out`.
- Each `sub_media` also writes its own `--analyze` report (and, for MSFTS, `--arrival-log`), kept
  as diagnostics.
- Build an image from a branch with `--build-arg AIOMOQT=git+https://github.com/<owner>/aiomoqt@<branch>`.
- MoQT publishers run with `AIOPQUIC_GSO=0`.

**Receivers reconnect.** Each MoQT receiver runs in a loop that reconnects one second after it
exits. Each exit is logged and counted as a reconnection.

**PCR-locked playout** (`remote/contrib/playout.py`) is the MoQT receivers' output stage:

- Each packet gets a media time from the PCR.
- The clock anchors on the first PCR, then once more 3 s later at the live edge, so a relay's cached
  join burst plays out first.
- Each buffer in `playout_ms` (default 300 and 200 ms) is its own output group. A raw output
  forwards packets on arrival.

## Variants and budgets

- **Budgets.** D = each of `rtt_multiples` (2, 3, 4, 6) × max(RTT, `rtt_floor_ms` = 20), plus
  `budgets_ms` (200, 300).
- **SRT and RIST** run once per D, with SRT latency and RIST buffer set to D. SRT also runs once per
  `srt_crypto`: `none` (default), `aes-ctr` or `aes-gcm` (a test passphrase, AES-128; GCM needs the
  tools image's SRT built with its AEAD option, which `build/contrib-tools.Dockerfile` does), and once
  per `srt_fec`: `none` (default), `fec-10x5` (SRT's FEC filter, 10 columns by 5 rows, staircase,
  ARQ only for what FEC cannot rebuild) or `fec-row10` (row-only, one FEC packet per 10, ARQ in
  parallel); the sender's overhead ceiling rises to 100% with either. `srt_latency_ms` sweeps SRT's
  latency apart from D: `budget` (default, latency = D) or a latency in ms, 20-10000 (label
  `lat<ms>`); `srt_oheadbw` sweeps the sender's overhead ceiling: `auto` (default, 50, or 100 with FEC)
  or a percentage, 5-100 (label `ohead<pct>`). Both apply on both ends, buffers sized for the latency.
- **MoQT lanes** run once per congestion controller on the impaired hop: `relay_cc` for the relay
  (moqx: bbr2, bbr, cubic; aiomoqt-relay: picoquic's names) in `last-mile`, `pub_cc` for the
  aiomoqt publisher (bbr, bbr1, cubic, c4) in `first-mile` and in the dual-path lane. A test that
  sweeps a controller no lane runs on the impaired hop is rejected. The MSFTS lane also runs once
  per `pub_timing` (`none`, or `mapping` for `--timestamp-mapping`). The aiomoqt lanes run once per
  `pub_deadline`: `none`, `budget` for `pub_media --delivery-timeout D` at each budget D, or `half`
  for D/2 (label `deadline<ms>`). The MSFTS lane also runs once per `sub_repair`: `none`, or `half`
  for `sub_media --repair D/2` with `pub_media --fetch-history` holding 30 s of the stream (label
  `repair<ms>`), so a group reset at a D/2 deadline is fetched again within D. The aiomoqt MSFTS
  publishers also run once per `msfts_packets`, TS packets per object (default 7; label `pkts<n>`
  for any other) and once per `msfts_subgroup_ms`: 0 (default, one subgroup per group) or N for
  `pub_media --msfts-subgroup-ms N`, a new subgroup every N ms within the group (label `slice<N>`).
  The MSFTS lane also runs once per `pub_cc_options`: `none`, or a `pub_media --cc-options` string
  with `{D}` filled with each budget (e.g. `L{D}O{D}` for the floor controllers; label `cco<opts>`),
  and once per `sub_deadline`: `none`, or `budget` for `sub_media --delivery-timeout D`, which also
  caps the subscriber's reorder hold where supported (label `sdl<ms>`). The aiomoqt MSFTS endpoints
  (and the dual-path lane) also run once per `draft`, the MoQT draft of `pub_media` and `sub_media`:
  16, 18 (default), 20 or 22 (label `draft<n>` for any but 18); drafts moqx does not run (20, 22) are
  PENDING with moqx as the relay.
  Each run is scored at every D from the raw arrival times.
- **Filters.** `--variant D=4xRTT`, `--variant relay_cc=bbr2`, `--lane` and `--profile` narrow a
  suite.

## Measurement

**Taps** (`tstap.py`) take the kernel receive time (`SO_TIMESTAMPNS`) of every datagram, moved onto
CLOCK_MONOTONIC so that a wall-clock step never reaches a delay. They log:

- every PCR, with the non-null packet count so far;
- every video PES: PTS, key frame, first and last datagram, and whether a continuity error broke
  it;
- output gaps, and per-second counts.

The input tap sits on the source group in `src`; output taps sit on the output groups in `dst`.

| metric | definition |
|---|---|
| end-to-end delay | each PCR's output time minus its input time, matched PCR by PCR; min, p50, p99, p99.9, max |
| frame delay | per video PES matched on PTS (on a slice-data hash for the LOC lane): first byte in to first byte out, key frames and others apart, and to the last byte out |
| PCR lost, programme lost | PCRs of the window never output; × the PCR interval |
| residual TS loss | 1 − output/input non-null packets between the first and last PCR both taps saw |
| output breaks | gaps ≥ `break_ms` (200) at an output, on each playout buffer and offline from raw arrivals; and the longest stretch without one (the soak headline) |
| late or lost at D | units missing, or with delay above the live-edge delay + D (`late_or_lost_pct`, counts in `late_or_lost_n`) |
| anchor offset | the live-edge delay minus the one-way delay floor (`anchor_offset_ms`, every tap): a standing backlog the anchor-relative score does not see |
| late or lost at owd + D | on arrival taps (`raw`, the LOC frame log): units missing, or with delay above the one-way delay + D (`late_or_lost_abs`: pct, late, total) |
| SRT from the captures | `srt_pcap`, see below |
| lossless pictures | per output with frames (`pictures`): pictures lossless, damaged GOPs, their media seconds, and the longest damaged run, see below |
| first byte, first picture | per output with frames (`start`): from the source's first video byte to the output's first video byte (`ttfb_ms`) and to the last byte of its first whole keyframe (`ttff_ms`), and the source pictures before that keyframe (`skipped_pictures`); `output` is `arrival`, or `held` after a receive or playout buffer, see below |
| short run | `short_run`: the window holds under 90 % of the input units its seconds imply at the source's PCR interval (`units`: observed, expected) |
| wire bytes, goodput | bytes each way on the WAN over the scored seconds (nft, before any qdisc) against the source's; on-time source bytes per forward wire byte at each D (`wire` in `summary.json`; the run line prints both ratios) |
| datagram sizes | with `capture` on, from each link's src capture: the sender's UDP payload sizes, as datagrams a second, mean, median and the largest size in use (the largest size at least 3 datagrams and 0.5 % of them have exactly, so path-MTU probes, single datagrams of their own sizes, do not count), the share of datagrams at it, the size in use in the first and last second, the second it was first in use, and each change of the size in use that held 2 s (seconds from the sender's first datagram, its handshake; a second of under 20 datagrams has no size) (`packets` in `summary.json`; the run line prints the rate, mean and largest). A QUIC lane whose sender never went above 1,252 bytes, picoquic's starting size, is marked `SMALLPKT` |
| applied impairment | netem, cap, AQM and outage drops per direction, and cross-traffic packets; the events as applied, with host times |
| queue fill | the bottleneck's largest backlog as queueing delay against the depth it was given, from the 100 ms qdisc samples (`capture = "headers"`) |
| cross traffic | iperf3 JSON per flow from the client (`cross-<event>.json`: per-second rate, retransmissions, cwnd, RTT) and the server |
| relay | moqx admin counters, first to last sample (sent, losses, retransmissions, PTO, cwnd-blocked, pacer lag, RTT) |
| publisher | moq2ts objects and SRT ingest loss and drops; aiomoqt `--stats-json`; SRT and RIST JSON statistics |
| receiver | playout buffer depth against target, late packets, reconnections (the measured receiver's), socket drops (`ss -uamn`) |
| analyser | `tsp -I ip <out> -P continuity -P pcrverify -O drop` on the main output |
| clock | 1 ms timer probe in `src` and `dst`: pauses, and wall-clock steps |
| CPU | each container's CPU time over the window, from its cgroup v2 `cpu.stat`, and cores used (CPU seconds / window seconds), per container and per role |

- **Window.** The measurement window opens `join_s` after the first source datagram, for `seconds`
  (for a file source, to the file's last datagram).
- **CPU.** One host-side shell reads every container's `cpu.stat` as the window opens and again as it
  closes (or the source ends): the systemd driver's `system.slice/docker-<id>.scope`, else the
  cgroupfs driver's `docker/<id>`, else `docker exec <container> cat /sys/fs/cgroup/cpu.stat`. Roles:
  `publisher` (sender stage, ingest included), `relay`, `subscriber` (the receiver), `playout`, `viewers`,
  `source`, `probes` (taps, analyser, samplers, captures) and `cross`. The window is timed on the host's
  uptime, which a clock step does not move.
  - `playout` is the harness's own PCR-locked stage on MoQT lanes, writing every output; SRT and RIST have
    none. With `sub_media` it has its own container. `moq2ts-receiver` pipes into it inside `moq2ts-rcv`, so
    that lane's `subscriber` holds both, marked `includes: "playout"`, and the run line says so: don't
    compare it with another lane's subscriber.
  - `meta.json` has `cpu: {available, window_s, methods, procs: {name: {role, usage_s, user_s, system_s,
    cores, includes?}}, roles: {role: {usage_s, cores, n, includes?}}}`; a container started inside the
    window counts from zero and is marked `late`, one gone by the end is marked `missing`. `summary.json`
    has `cpu: {window_s, cores: {role: cores}, includes?, viewers: {n, max}}`. VM deployments record
    `cpu: {available: false, reason}`.
- **Two scores.** The anchor-relative score measures each unit against the least-delayed unit 3 to 5 s
  into the run, as a playout locked at the live edge would; a sender that carries a standing backlog
  moves that edge, and the score hides the backlog. The absolute score measures against the one-way
  delay floor, the profile's RTT / 2 (plus half the measured base RTT on VMs), so `anchor_offset_ms`
  and the gap between the two scores show the backlog. Every percentage carries its late units and
  total.
- **SRT from the captures.** SRT's output tap sits after TSBPD (latency D), so its delay already holds
  D and an absolute deadline on it marks almost every unit late. With `capture` on, `srt_pcap` scores
  SRT from the WAN captures: a data packet is on time at D when its first copy of any kind reaches the
  dst capture within owd + D of its first send in the src capture (`packets`). A PCR unit is timed from
  the input tap, moved onto the capture clock by the PCRs at the front of SRT payloads, so queueing in
  the sender counts as it does for MoQT (`pcr_units`, comparable with MoQT's `raw` score). A unit's
  packet comes from interpolating sequence numbers on the PCR between those PCRs: SRT numbers packets
  in input order and the multiplex is constant-rate, so this lands within a few packets. Packet-filter
  (FEC) packets (message number 0, R clear) are left out; a unit that no copy delivered but SRT's
  output has was rebuilt by FEC and is on time (`rebuilt_units`), while `packets` counts rebuilds lost.
- **Lossless pictures.** A picture is whole when the output has it (matched on PTS) with the source's
  size, and hash when both taps hash, without a continuity break; on an arrival tap its last byte must
  also arrive within owd + D of the source's last byte, per D. On a playout output, SRT's included, the
  deadline is the output's own live-edge delay (its anchor) plus 50 ms (key `playout`, with `limit_ms`):
  a buffer that drifts later as a queue grows, as SRT's TSBPD does, delivers late pictures, which do not
  count. A picture is
  lossless when it and every picture back to the most recent keyframe are whole: one lost TS packet
  damages the rest of its GOP. The MPEG-2 sources have no B pictures, so this is what an exact decode
  shows. Each entry reports `lossless_pct` with `lossless` and `total`, `damaged_gops` of `gops`,
  `damaged_gop_s` (media seconds of damaged GOPs) and `longest_damaged_s` (the longest run of
  non-lossless pictures). The LOC lane has no picture score.
- **First byte, first picture.** `start` times a broadcast from its first picture, not a viewer joining
  one that is already on air (that is Joins, below). Sender and receiver processes are running before the source starts, but
  what the figure includes differs by lane:
  - SRT is connected before the source starts, so it has no connection set-up in it.
  - An aiomoqt publisher announces its track only after it has read the stream's PAT and PMT, and
    depending on its version connects only then too. Direct MoQT's figure includes that set-up, unless
    a file source's `warmup_s` sends the tables far enough ahead.
  - SRT's and RIST's `out` is after the receive buffer, MoQT's `raw` on arrival. Compare `out` with the
    MoQT playout output of the same buffer (`po300` with SRT at latency 300), not with `raw`. The run line
    gives each output and says which it is.

  Left out for MoQT through a relay, where the receiver starts 3 s after the source, and for the LOC lane.
  `first_good` in Regrade is the same measure on decoded pictures, from the first source datagram.
- **Joins.** A joins run has `joins` in `summary.json` in place of `outputs`: `each` join, and over all of them
  and by quarter of the group (`by_position`) the median and worst case. Times count from the first datagram the
  viewer sent, in a capture on its side (`joins.pcap`), so both transports' handshakes are in them and neither
  program's start-up.

  | field | is |
  |---|---|
  | `position_ms` | how far into its group the stream was: MoQT, from the Largest Object in SUBSCRIBE_OK (by its time, when live starts in a later group); SRT, when its first data packet was sent |
  | `first_byte_ms` | the first media the viewer put out |
  | `first_picture_ms` | the end of the first whole, unbroken key frame it put out, matched to the source's |
  | `settled_ms`, `behind_ms` | when its delay stopped changing (within 20 ms, over 10 PCRs), and that delay less the one-way delay: D, if the viewer holds it |
  | `live` | pictures the source began from 100 ms after the join's place in the stream (by then it has repeated PAT and PMT): `lost`, not put out whole; `late`, more than 50 ms behind owd + D |
  | `start`, `start_pictures` | MoQT: objects, and whole pictures, put out of the group's start, up to the Largest Object. They go out at once, behind schedule by design, so they are not in `live`. A join whose live objects begin in a later group (it came at a group's end, or the publisher was paused) has no group start: `later_group` |

  - A join without a whole key frame is `failed`, with what was missing, and ranks behind every other: the median
    or worst case it falls on reads `none`. So is one whose viewer exited by itself before it was stopped, ended
    with an error, or had to be killed.
  - The group's start reaches the output tap as one burst. Each run first sends the tap 2.5 MB at once, and reads
    its sockets' drop counters after. A join whose tap dropped anything is left unscored, and either one fails the
    run: the tap, not the transport, was too slow.
  - `first_viewer_delay_ms` is the staying viewer's delay while a join is being watched and between joins.
  - The source sends in bursts of a few tens of ms. SRT reproduces them and a paced output does not, so compare
    `behind_ms` no closer than that.
  - Every tap stamps the wall clock, as the capture and `sub_media`'s logs do; a step marks the run
    `clock_disturbed`.
- **Clock steps.** Taps, the playout and the calibration probe run on CLOCK_MONOTONIC (on VMs the
  taps stamp CLOCK_REALTIME; see VM deployments). The LOC
  lane matches against `sub_media`'s wall-clock frame log, so its source tap stamps wall-clock time
  too; such a run is marked `clock_disturbed` when the clock probe sees a wall-clock step above
  20 ms, and its delay figures are then unreliable.
- **Verdicts.** `lan` must read zero errors: nothing missing, no continuity errors, no breaks. Any run
  that delivers nothing fails.

**Captures.** `capture` in a test records what a late frame needs explained:

| `capture` | records |
|---|---|
| `none` (default) | nothing more |
| `headers` | tcpdump on the WAN-facing interface in `src` and `dst` (`src0.pcap`, `dst0.pcap`), 96 bytes per packet, cross traffic left out; picoquic qlog from every aiomoqt endpoint (`qlog-<process>/`, through `AIOPQUIC_QLOG_DIR`); the bottleneck's qdiscs every 100 ms (`qdisc-wan.jsonl`) |
| `full` | as `headers`, with whole packets, and each aiomoqt endpoint's TLS keys (`keys-<process>.log`) so the QUIC captures can be decrypted |

SRT runs unencrypted, so its headers in the capture carry sequence numbers and retransmission flags;
its per-interval statistics are recorded on every run. moqx writes no qlog. qlog records every
packet, which costs the endpoints some CPU. Captures and qlogs are gzipped when the run is collected;
at 20 Mb/s a 5-minute `headers` run keeps a few tens of MB per interface and per qlog, and `full`
adds about 750 MB per interface. `capture_ts = true`, set apart from `capture`, keeps the taps' TS
bytes for `contrib regrade` (see Regrade).

**Explaining a run.** `moqbench contrib explain <results or run folder> ...` finds, at each D, the
units late or lost exactly as the anchor-relative score counts them, groups consecutive ones into
stretches, and gives each stretch the first cause that fits, with the numbers that decided it:

| cause | means | needs |
|---|---|---|
| `outage` | the stretch overlaps an outage or the recovery after it (at least 1 s, or 10 RTTs) | `faults.jsonl` and a clock anchor |
| `sender-below-media-rate` | the sender's WAN egress fell behind the source; its backlog covers half the stretch's median excess delay | `src0.pcap`, or a covering qlog; qlog adds cwnd, bytes in flight and pacing, SRT stats its send buffer |
| `queueing` | one-way WAN delay above its floor covers half that excess | both pcaps (packets matched on their captured bytes), or `qdisc-wan.jsonl` |
| `repair` | WAN losses in the stretch or just before it, with their repair latency | SRT: both pcaps; QUIC: a covering qlog, else both pcaps (losses only) |
| `head-of-line` | MoQT units whose own data was not lost waited behind a repaired loss in their stream | a covering qlog of the WAN sender |
| `unexplained` | nothing fits; lists the causes whose inputs were absent | — |

- **Clocks.** Taps and qlog run on CLOCK_MONOTONIC; pcaps, faults, qdisc and SRT stats on
  CLOCK_REALTIME. The offset comes from the sender's first Initial in qlog and the src pcap, SRT's
  PCRs in the src pcap, or sub_media's arrival log, corrected by the clock probe's steps. Without
  them, the source start time gives a coarse offset that widens outage windows by 0.5 s. When the
  taps stamp CLOCK_REALTIME (`wall_clock` in `meta.json`) only qlog is moved, by the first Initial.
- **Output.** Each run gets `explain.json`: stretches with start, end, units, D, cause and
  evidence, and totals by cause per D, checked against `summary.json`. Each results folder gets
  `explain.md`: per profile, late-or-lost % (late units / units) by arm and D with the share by
  cause, and, at each D where the SRT run at latency D has fewer late units than a MoQT arm, the
  difference and the causes behind it.

## Regrade

`moqbench contrib regrade` is the primary comparison between lanes: it grades what a receiver could
show, picture by picture, from the TS bytes themselves. The late-or-lost score above stays as a
secondary figure.

**Capture.** `capture_ts = true` in a test makes the taps keep, per tap, `ts-<tap>.ts` (every byte
received, in order) and `ts-<tap>.times` (one 12-byte record per datagram: little-endian int64
receive time in ns on the tap's clock, then uint32 byte count). A TS packet takes the time of the
datagram that completes it. The source tap (`in`; its times are the source offer times) and each
lane's own output are kept: `out` for SRT and RIST (after TSBPD or the RIST buffer), `raw` for MoQT
lanes (what `sub_media --ts-out` or the moq2ts receiver writes, on arrival). Playout outputs are not
kept. At 20 Mb/s each tap writes about 300 MB per 120 s; the files are collected with the rest of
the run and are not compressed. On a remote Docker host or a VM the collected originals stay in
`<work>/runs/<run>`, captures included, until you delete them; `--delete-ts` removes only the local copy.

**Command.**

```bash
./bin/moqbench contrib regrade <results or run folder> ... [--budget-ms N ...] [--clock cadence|pes|both|last_ts|all]
                                                           [--keep-ts | --delete-ts]
```

Budgets are the run's own D (its variant's `D`, else the test's budgets), D plus the profile's one-way
delay (the scoring's absolute deadline, owd + D; on VMs with half the measured base RTT), and each
`--budget-ms`. `--delete-ts` removes `ts-*.ts` from each run graded without error (the `.times` files stay; a later
regrade then reuses the run's `regrade.json`). Needs PyAV (`pip install av`).

**Arrival and held outputs.** `raw` is graded on arrival, at each budget. `out` has been through the
transport's receive buffer, which sets its delay whatever the path did, so a budget counted from the
source measures the configured latency. It is marked *held* and graded on its own schedule, as
*Lossless pictures* above grades a playout output: a picture's TS are on time up to the output's
live-edge delay + 50 ms after the source sent the picture's last coded TS. That delay is `limit_ms`.

- A held output has no minimum budget. SRT's minimum is the lowest latency in an `srt_latency_ms` sweep
  that still delivers everything: no TS missing and every picture exact on its own schedule.
- **Between a held and an arrival output use the `last_ts` clock** (*exact (last TS)* in `regrade.md`, beside
  *exact (own schedule)*): both count from the source's last TS of the picture. MoQT's deadline at owd + D is
  when SRT at latency D releases that TS; the held rule allows 50 ms more. Regrade MoQT with `--budget-ms`
  at the SRT run's `limit_ms` and the two rules are the same. `cadence` and `pes` count from the picture's
  start, so they also charge it its own sending time.
- A held output's figures on `cadence` and `pes`, its buffer's delay included, are in `regrade.json` as
  `buffer_included`. Don't compare them with an arrival output's.

**Rules.**

- **Alignment.** An output TS packet is the source packet after the last one placed when the 188 bytes
  agree and the source had sent it. Otherwise a packet of an elementary stream whose bytes occur once in
  the source is placed there. Any other (PSI, stuffing, whose bytes recur) never moves the position: it
  waits for the next packet that does, and takes a place leading up to it. A placed packet counts when it
  is ahead of its PID's last one; behind it, it is a duplicate, or out of order when the source packet had
  not arrived. A source packet passed over is missing, so delivery must be in order per PID. Packets the
  source does not have (PSI a receiver makes, corrupt packets) are unmatched: counted and not graded.
  Null packets are counted apart and left out of every scope.
- **Scope.** The window is the measurement window (first source datagram + `join_s`, for `seconds`).
  The **acquired** scope, the primary one, starts at the first coded TS of the first random-access
  picture (MPEG-2 I, H.264 IDR, HEVC IRAP) whose first TS falls in the window, and holds every
  non-null source TS from there to the window's end and every picture wholly inside it. The window
  scope reports TS counts only.
- **TS lag.** Output arrival minus source offer of the same packet, both on the taps' clock. A TS is
  on time at budget B when delivered with lag ≤ B.
- **Clocks.** A picture starts, on **cadence** (its presentation slot), at anchor + (PTS − PTS₀) /
  90 kHz, where the anchor is the offer time of the first coded TS of the scope's first picture and
  PTS₀ its PTS (PTS wrap handled); on **pes**, at the offer time of its own first coded TS; on
  **last_ts**, at the offer time of its last, when the source has sent all of it. Its
  deadline at B is start + B, and its bytes are on time when every coded TS arrived by then.
- **Pictures without a PTS** are decoded and graded like the others. They have no presentation slot, so
  on cadence they start at their offer time; `no_pts` counts them, and the printed line and `regrade.md`
  name the count. A PES that starts no picture belongs to the picture before it.
- **Pixel-exact.** At each B and clock, each scope picture's video PES is rebuilt from its output TS
  that arrived by the picture's deadline (a picture whose first TS is missing or late is not fed)
  and the pictures go, in decode order, to one decoder. The reference is the source's scope decoded
  the same way. A picture is exact when the sha1 of its decoded planes (visible bytes of each row)
  equals the reference's; a picture the decoder never emits is not exact. Pictures
  the reference decoder does not emit (leading pictures of an open GOP) are left out of the
  denominator and counted in `reference_missing`.
- **Minimum budgets** (arrival outputs). `complete`: when every non-null scope TS was delivered, max(largest TS lag,
  largest last-coded-TS arrival − picture start), per clock; otherwise null, with `missing` and the
  first missing packet. `pictures`: the same over pictures alone, null unless every picture decodes
  exact from all delivered bytes.
- **First good picture.** `first_good`: the first scope picture in decode order that decodes exact
  from all delivered bytes, with its index, PTS and `at_ms`, the arrival of its last coded TS after the
  stream's first source datagram. `first_good_at` gives the same per clock and B, from the on-time
  decode. With a file source and `join_s = 0` it is the time to good video from the start of
  publishing.
- **Wire.** (forward + reverse WAN bytes) / source bytes, and each way apart, from `wire` in
  `summary.json`: nft counts before impairment and the source tap's bytes, both over the window's
  whole seconds.

**Output.** Each run gets `regrade.json`: `budgets_ms`, `clocks`, `primary` (the graded output:
`raw`, else `out`), `wire` (`ratio`, `fwd_ratio`, `rev_ratio`, the byte counts and what they cover),
`late_or_lost_pct` (the run's own score, secondary) and per output:

| key | holds |
|---|---|
| `output` | `arrival` or `held` |
| `alignment` | output packets, matched, duplicates, out of order, unmatched (and by PID), output nulls, sync losses |
| `window`, `acquired` | `ts` (non-null in scope), `delivered`, `missing`, `first_missing` (source packet index, and ms after the scope start), `late` and `on_time` per B, `max_lag_ms`, `nulls`; `acquired` adds `start_index` and `start_after_window_ms` |
| `pictures` | `in_scope`, `reference_missing`, `no_pts`, `complete`, `exact_all_delivered`, `on_time` per clock and B, `exact` per clock and B (`n`, `pct`); for a held output, `playout` in place of the clocks |
| `min_budget_ms` | `complete` and `pictures`, per clock (null as above); null for a held output |
| `playout` (held) | `rule`, `live_edge_ms`, `limit_ms` |
| `buffer_included` (held) | `on_time`, `exact`, `first_good_at` and `min_budget_ms` per clock and B, the buffer's delay included |
| `decode` | seconds, decodes run, reference decode errors |

Each folder argument gets `regrade.md`: a row per run (TS missing / in scope; for an arrival output,
exact pictures per B on each clock with counts and minimum budgets cadence/pes/last TS; for a held one, exact
pictures on its own schedule; wire ratio, late-or-lost) and, per profile, lane and variant, the median
and min–max of each metric across repeats with the repeat count.

**Cost.** One reference decode plus one per budget and clock; identical inputs share a decode, and a
clean run needs only the reference. Run it on the lab host after a suite; on VM deployments the taps
stamp CLOCK_REALTIME on two hosts, so lags carry the nodes' clock offset.

## Calibration

`moqbench contrib calibrate` runs a sequenced UDP probe at the stream's packet rate through each
profile (events off) and echoes it back. It reports, against what the profile commands:

- forward and reverse loss, with the expected spread of the Gilbert-Elliott chain over that many
  packets;
- one-way delay p1, p50 and p99;
- RTT;
- reordering, as packets and as events;
- forward loss periods (RFC 3357): count, mean, p99 and longest in packets, mean in ms, and the mean
  distance between them, against the mean burst the loss model commands.

A profile with a forward cap then gets a second pass over its bottleneck alone, without loss, jitter or
reordering. A probe at 1.3x the cap must come out at the cap (within 1 %) and wait as long as the full
queue is deep; under FQ-CoDel that wait is reported, not judged. A burst sent a second after the queue has
drained must leave at the cap once the bucket is spent. A profile is `OK` when both passes hold. A rate short of the cap with
the right queue means the host held the emulator up for longer than its bucket lasts: a busy or virtual
machine.

The queue's delay is read from the round trip, on one clock. On VMs the one-way delay is reported but not
judged, since it rests on two clocks. It also records the
host's socket buffer limits. `net.core.rmem_max` is global, not per namespace;
below 8 MB it is raised with `sudo -n sysctl`, and the value before and after is recorded.

## Scenarios

| scenario | length | join | source |
|---|---|---|---|
| `standard` | 300 s | 10 s | fixture |
| `dev` | 60 s | 10 s | fixture |
| `soak` | 4 h (set `seconds`) | 10 s | live encode; the headline is hours without an output break |

`join_s` is whole seconds, at least 1, or 0 with a file source.

## VM deployments

An `aws` or `oci` deployment runs on two VMs, `src` and `dst`. The real path between them is the
WAN; a profile's impairment is layered on top of it: on a third VM, `wan`, that routes between them,
or without one on each receiver.

```toml
provider = "oci"            # or "aws"

[contribution]
stack_dir = "moqbench-contrib"   # under each node's $HOME unless absolute

[[nodes]]
name    = "src"
host    = "user@src-vm"         # ssh target
address = "10.0.0.10"           # the IPv4 address dst dials to reach src
cpus    = "0-3"                 # optional: every container on the node is pinned here

[[nodes]]
name    = "dst"
host    = "user@dst-vm"
address = "10.0.0.20"

[[nodes]]                       # optional: a router that carries the impairment
name    = "wan"
host    = "user@router-vm"
```

**With a router.** Give the deployment a `wan` node whenever CPU matters: neither endpoint then takes
any emulator work, and both keep their offloads. The router needs one interface toward each endpoint
and has to be on the path both ways. `./bin/moqbench router setup` arranges that on an OCI testbed with
a `router` node; `src` is then the relay host at its private address, and `dst` a client at its `far`
address (`.testbed/inventory.json`). The trees sit on the router's legs, for the packets between the two
addresses only. `up` stops when a path goes around the router or the router already holds an impairment,
and `run` when it does not carry 1.5x the suite's largest load both ways at once. Each run records the
router's CPU and what it dropped outside its queues (`router` in `summary.json`), and is marked `ROUTER`
when a core averaged over 70 % for the run, or it dropped more than a stray packet. A router carries one
deployment at a time: `up` stops when another's lane is on it. Captures are taken on the router.

**What each node needs.**

- ssh from the controller in batch mode, and `docker` usable by that user without sudo.
- Every image of `[contribution.images]`, already loaded; `up` lists the missing ones per node.
- chrony, synchronised (`chronyc tracking` reports `Leap status: Normal`); `up` stops otherwise.
- `sudo -n` for `modprobe ifb` and for raising `net.core.rmem_max`.
- Open UDP between the two addresses: SRT 9000, RIST 8193, MoQT 4433, and TCP and UDP 5201–5208 for
  cross traffic; ICMP for the RTT checks.
- `address` must be the source address the peer sees, which is what the ingress filter matches.

**Placement.** Each lane process runs in its own container on its node with `--network host`, under
the node's work folder. Procs in `src` run on the src VM, `dst` on the dst VM; the relay runs on the
node its placement names and is reached on `127.0.0.1` from its own side, as in the docker topology.
The source and output multicast groups loop back locally on a dummy interface (`mbcmc0`, with a route
for 239.0.0.0/8). `collect` pulls both nodes' run folders into the one local run folder.

**Impairment without a router.** The receiver pays for it, more so when its stack reads single packets:
keep such runs out of CPU comparisons. `up` sends everything arriving from the peer's address through an ifb on each node
(a `clsact` ingress filter at pref 300 with `mirred` to `mbcf0` on dst, `mbcr0` on src), and turns
receive and segmentation offloads off on the interface toward the peer, whose MTU it lowers to 1500: cloud
networks often offer 9000, which no contribution path carries. Each run lowers it again, since a DHCP
renewal can raise it, and records it with the RTT; `bin/testbed-tune.sh` pins it for good. Each run builds the
profile's trees on the ifbs: forward on dst, reverse on src. A profile's delay is added to the real
path; each run records the unimpaired RTT before and after (`path.start`, `path.end` in `meta.json`).
`cloud-path` adds nothing. nft accounting has the docker counter names: `fwd0` counts what src sends
to dst's address on src's egress, `rev0` what dst sends to src's on dst's egress, `cross-fwd0` and
`cross-rev0` the cross-traffic ports apart. An outage adds the far sender's address to the
receiver's blocked set, dropped (and counted as `outage`) on ingress after the tree.

**Clocks.** Every tap stamps CLOCK_REALTIME, so delays across the two VMs rest on chrony. Each run
records `chronyc tracking` (offset, RMS offset, stratum) from both nodes at its start and end, and is
marked `clock_disturbed` when either node is more than 1 ms from NTP time, as well as on a wall-clock
step above 20 ms.

**Teardown.** `down` removes every container of the deployment, the ifbs, the filter, the dummy
interface and the nft table on both nodes, and sets the offloads and the MTU back to what `up` found
(recorded in `stack_dir` on the node, and kept there if they cannot be set back). `check` pings each
way and reports offloads, chrony and what the deployment has left on each node, with or without
`up`.

**Limits.**

- `dual_path` and `moqt-aiomoqt-dual` need the docker provider, and so does the LOC lane without
  `sub_media --frame-log`; those cells are PENDING on VMs.
- Budgets and SRT buffers follow the profile's RTT, not the real path's: add the measured RTT by
  hand when it is not small.
- The `dst0.pcap` capture is taken on dst's ifb, after the forward tree but before the outage drop,
  so packets an outage drops still appear in it, and SRT's capture score counts them as arrived.
- `render-vm` prints the commands `up` runs on each node.

## Limits

- One host shares its CPUs among the endpoints, the emulator and the relays; pin each namespace with
  `cpus`.
- Laptop numbers are indicative: Docker Desktop and WSL add a VM layer, its timer behaviour and its
  clock steps.
- The LOC lane carries H.264, so it cannot carry the MPEG-2 tiers; it is graded frame by frame.
