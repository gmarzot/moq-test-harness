# Relay fabrics

A fabric is several relays peered into one mesh and tested as one system: per-hop
latency, how fast names and subscriptions cross it, and what live delivery does
while peers change or links degrade. A fabric runs on one Docker host, or with
one relay per VM in a cloud testbed ([VM fabrics](#vm-fabrics)). Adapters
exist for moqx with moq-fabric, for LAPS and for aiomoqt-relay; each relay node
picks its own, so one fabric can mix them ([Mixed fabrics](#mixed-fabrics),
[aiomoqt-relay as a via](#aiomoqt-relay-as-a-via),
[aiomoqt-relay in the mixed fabrics](#aiomoqt-relay-in-the-mixed-fabrics)).

## Quick start

```bash
./bin/moqx-peering-build.sh <deployment> [ref]          # moqx-peering:<sha8> and :latest on the Docker host
./bin/moqbench fabric up <deployment>                     # render, start, wait until every link is connected
./bin/moqbench fabric state <deployment>                  # each relay's peer sessions
./bin/moqbench fabric run <deployment> example-fabric     # the example suite; results/fabric/<deployment>-<stamp>/
./bin/moqbench fabric down <deployment>
```

`deployments/docker-fabric-example.toml` runs on the local Docker. To drive a
Docker host over ssh, copy it to `deployments/<name>.local.toml` (ignored by git)
and set `host = "<user>@<address>"`. The harness needs Python 3.11 or newer
locally, and openssl; the Docker host needs Docker with Compose.

## Model

A docker deployment lists relay nodes and client nodes; its `[fabric]` table says
how the relays peer:

| key | default | meaning |
|---|---|---|
| `adapter` | `moqx-peering` | the relay and its interconnect, for relay nodes that name none (`moqx-peering`, `laps`, `aiomoqt-relay`) |
| `image` | `moqx-peering:latest` for moqx, `peer_image` for aiomoqt-relay | relay image, for relay nodes of that adapter that name none |
| `moqx_api` | `peering` | moqx's peering config and admin routes: `peering` (`peering.method` and `/peering`) or `fabric` (the `fabric` block alone and `/fabric`) |
| `scope_id` | unset | the moq-fabric scope of moqx's service, with `moqx_api = "fabric"`. From 0.4.0-rc2, moqx peers only services that have one; older builds ignore it. aiomoqt-relay and LAPS clients are in scope 0 |
| `mesh` | `moq-fabric` | the relay mesh protocol: `moq-fabric` or `mosh`; every relay's adapter must speak it (see [Mesh grading](#mesh-grading)) |
| `topology` | `line` | `line`, `star`, `ring`, `full`, `ladder` (two rows, the first half of `order` on top), `grid`, `tree` (binary, the first node the root), `random` (connected, every node of `degree`, from `seed`) or `custom` (with `links`) |
| `seed`, `degree` | `1`, `3` | the `random` topology's seed and node degree; a test's own `seed` and `degree` win |
| `order` | relay nodes in file order | the first node is the ingest relay, the last the egress relay |
| `hub` | first in order | the centre of a star |
| `wire` | `full` | `full` gives every relay pair a link network, so links can be added at runtime; `topology` only the topology's |
| `subnet` | `10.77.0.0/16` | the access network is its first /24, then one /24 per link |
| `link_prefix` | `24` | each link network's prefix: 24 (up to 250 links), 26 (1,000) or 28 (4,000) |
| `threads`, `check_interval_ms`, `draft` | `2`, `5000`, `18` | relay IO threads, peer reconnect interval, client MoQT draft |
| `dial` | none | `[dialer, listener]` pairs that override which end dials a link |
| `metrics` | none | `[node, peer, metric]`: the session metric a dialing moqx relay starts with on that link; a dialing aiomoqt-relay gets it through peer.metric once the links are up |
| `link_delay_ms` | none | one-way delay in each direction on every relay pair's link, set at `fabric up` with the `link.impair` netem machinery and gone at `fabric down` |
| `link_delays` | none | `[relay, relay, ms]` entries: that link's delay instead (0 for none) |
| `peer_pip`, `peer_command`, `peer_image` | see [Mixed fabrics](#mixed-fabrics) | peer nodes |
| `aiomoqt`, `aiopquic` | releases | client versions in the lab image (`build/lab-node.Dockerfile`) |
| `clip`, `player`, `viewer_address` | none, none, `127.0.0.1` | see [Video](#video) |

Each link is dialed from one side only: the node earlier in `order` dials,
unless a `dial` entry says otherwise. Nodes take an optional `fabric_role`
(`edge`, `via`, `stub`) and `cpus` (a cpuset); relay nodes also take `adapter`,
`image`, `admin_image`, `node_metric` (the node metric a moqx or aiomoqt-relay
node advertises, default 100), `relay_args` (extra arguments for an aiomoqt-relay,
such as `["--dual"]`, which serves WebTransport beside raw QUIC) and `viewer_port`
(see [Video](#video)). A relay node with `external` is one the harness does not
run (see [Outside relays](#outside-relays)).

On the Docker host each relay is two containers, as a pod is. The holder owns
the relay's addresses: one on the access network, one per link network. The
relay runs in the holder's network namespace, so its addresses, qdiscs and peer
links survive killing and restarting the relay. Every link is its own bridge
network, so an impairment on a link interface affects exactly that link and no
client traffic. All networks are internal, except a `viewer` network that joins
the relays with a `viewer_port`. The relay's control API listens on
the namespace's loopback; the harness reaches it with `docker exec` through the
holder. Clients reach relays on the access network only.

A per-testbed CA and one EC P-256 leaf per relay are made with openssl under the
ignored `.testbed/fabric/<deployment>/certs/`. Leaves are valid for 13 days, so a
browser can accept a relay's WebTransport by its certificate's hash, and are
reissued as they near expiry. Each relay's certificate directory is writable by
the relay.

For moqx, every listener offers drafts 16, 18 and 22, the cache is on, the admin
server binds 127.0.0.1:8000, `peering.method` is `fabric` with the node in a
top-level `fabric` block (with `moqx_api = "fabric"`, the block alone, and the
admin routes are `/fabric` instead of `/peering`), peering listens on UDP 33434,
`node_id` is the node name, and MoQ Cluster is not configured. `bin/moqx-peering-build.sh` applies the
local patches in the ignored `patches/local/moqx-peering/`; set `PATCH_DIR` to an
empty folder to build without them.

## Scenarios

A fabric suite test names a scenario in `scenarios/fabric/` and a topology:

```toml
[[test]]
type     = "fabric"
scenario = "peer-churn"
topology = "line"
seconds  = 165
```

Test keys: `object_size`, `rate`, `group_size` (default 1000 B, 30/s, 30 per
group), `draft`, `pub_draft` and `sub_draft` (the publishers' and the
subscribers' MoQT draft, by default `draft`), `pub_ns` (overrides the
scenario's), `peering_poll_s`, `slo_ms`, `subs` (the size of every population
in the scenario), `links` (custom), `suffix`, `note`. A
test whose clients would use a draft one of its relays does not take (LAPS: 18)
is reported as SKIP, and the suite goes on.

| scenario | measures | verdicts |
|---|---|---|
| `steady` | per-hop latency, jitter and loss: one publisher on the ingest relay, one reference subscriber on every relay | every subscriber gets every object once |
| `propagation` | a PUBLISH_NAMESPACE reaching every moqx relay's `/state`, polled every 2 ms, and every other relay's namespaces, sampled once at the end of the settle window; then subscribers nearest first, cold then warm | the namespace reaches every relay; the publisher's relay delivers every object once; remote subscribers of a moqx publisher are XFAIL (see `expect_remote`) |
| `subscribe-setup` | connect to SUBSCRIBE_OK and connect to first object, for a PUBLISH-announced track, farthest relay first, cold then warm | each subscriber gets every object once |
| `peer-churn` | gap, loss, duplicates, recovery and latency before and after each peer change during live delivery | per event: `hitless` (no loss, no duplicates) or `group-loss` (at most one group lost, no duplicates) |
| `egress-fanout` | a load_sim audience on the egress relay beside the reference subscribers; each link's send rate | the audience holds the gate; each link carrying the track carries it once (0.5–1.6 times its payload rate) |
| `edge-scale` | one load_sim audience per relay | every audience holds the gate on its own |
| `late-join` | an MSF publisher (pub_media: catalog and audio), then one late `sub_media --analyze` per relay: time to catalog and to each track's first frame | catalog received, every track delivered without duplicates; a refused catalog joining FETCH across peering is XFAIL (`expect_across`) |
| `video-metric` | a looped video for browsers beside the reference stream, while the ingest relay moves the egress relay's traffic between the direct link and the transit relay every 30 s, at a group's end (see [Video](#video)) | per event: `hitless` for the reference subscribers; the video is for watching |
| `video-demo` | `video-metric` for ten minutes, with a change every minute and the reference subscribers started 2 s apart | as `video-metric` |
| `metric-flip` | path changes through each relay's own control API: onto the direct link at a group's end and mid-group, then by the transit relay, each followed by a change back | per event: `hitless`; each event is labelled with where in its group the publisher was |
| `datagram-transit-origin` | datagrams published on the transit relay, a subscriber on every relay | every subscriber gets every datagram once |
| `datagram-through-transit` | datagrams from the ingest relay while the transit relay has a local subscriber | every subscriber, the egress relay's included, gets every datagram once |
| `datagram-through-transit-control` | the same with no subscriber on the transit relay | as above |
| `via-sub-churn`, `via-sub-churn-reverse` | four named subscribers joining and leaving, staggered and overlapping, past a via | each is complete from its first object; after the last leaves the via carries nothing and holds no subscribe |
| `via-local-sub` | a subscriber on the via joining and leaving while one past it runs throughout | hitless for the far subscriber at both transitions; the via's subscriber complete; afterwards the via holds no subscribe of its own and still carries the track |
| `via-edge-sub-kill` | SIGKILL of the subscriber past the via, then of the relay past it | at both, `no-gap` for the via's subscriber |
| `via-pair-failover`, `via-pair-failover-reverse`, `via-pair-failover-kill` | the cheaper of two vias on a ring stopped (or killed), then started | only the cheaper via carries the track before and after; the other carries it meanwhile; `group-loss` on the stop, `bounded-gap` on the kill (moq-fabric's 20 s idle timeout plus one group) |
| `relay-restart`, `relay-restart-kill` | the transit, egress and ingest relay stopped (or killed) and started again in turn, 30 s apart so a relay that goes without closing its sessions is detected (20 s idle timeout) before the next, a reference subscriber on every relay | per event and subscriber: outage, loss and `recovers` (delivery resumes without the client reconnecting); a subscriber on the restarted relay, and every subscriber when the publisher's relay restarts, is SKIP |
| `namespace-tuples` | two publishers on the ingest relay whose namespaces concatenate alike (`<ns>/a/bc`, `<ns>/ab/c`, object sizes 300 B apart), then a subscriber to each on every relay | each subscriber receives only its own track (by object size) |
| `fetch-peer` | a joining FETCH (aiomoqt's join example) on the publisher's relay and on every other relay, while a subscriber on the publisher's relay keeps the publisher sending | FETCH_OK on the publisher's relay; across peering, `expect_across = "fail"` reports a refusal as XFAIL and a success as XPASS |
| `config-check` | the relay's config validator (`moqx validate-config`) run in its image, once per image, on the rendered config and on variants: `peering.method` fabric without the `fabric` block, the block with `cluster.enabled: true`, the cluster method or no method with the block (with `moqx_api = "fabric"`, only the block with `cluster.enabled: true`), an expired certificate (not with `moqx_api = "fabric"`), `check_interval_ms` 1000, a URL as a peer host, a duplicate peer, a localhost peer on the node's own listen port, and a key readable by its group; then the image started beside the relay with no `peering` or `fabric` block, and its `/peering` (or `/fabric`), add-peer, remove-peer and restart-peer | per case: the stock config loads, the group-readable key loads with its warning, every other variant is refused with its reason in the output; the node without `peering` reports `method: cluster` and answers each POST 409; a relay with no validator (LAPS, aiomoqt-relay) is SKIP |
| `peer-session` | each relay's peer sessions and its own identity, read through its control API once the links are up | per link: both ends `connected`, the end the harness chose `dialed` and the other `accepted`, `srtt_us` above 0 and the peer identified at both ends; per end: the peer's node id and contact as that end shows them equal the peer's own; what a relay does not report is SKIP, and a relay that does not answer is FAIL |
| `announce-delivery` | a discovery client (`remote/fabric/discover.py`: SUBSCRIBE_NAMESPACE, and SUBSCRIBE_TRACKS from draft 18) on every relay, then on the ingest relay a PUBLISH_NAMESPACE publisher (`<ns>/namespace`) and a PUBLISH publisher (`<ns>/track`); after they end, a late discovery client on every relay | each client told of the namespace and of the track, with the time from each announcement; each late client told of nothing under the run's namespace (names announced back between relays would keep each other alive; an echo the relay de-duplicates is not visible to clients) |
| `subscribe-race` | subscribers on every relay but the publisher's started 4 s before the publisher, each asking its relay to wait for one (`rendezvous_s`); they leave at 30 s while it keeps sending | each subscriber gets every object from its first, with the time from the announcement to its first object; the links carry the track while subscribers run and carry nothing after the last left. Run with the test's `pub_ns = true` for a PUBLISH_NAMESPACE publisher |
| `peer-verbs` | on a triangle, the ingest relay removes, adds back, restarts and re-prices its egress peer, removes it again, then adds a peer already present, removes the absent one and adds a peer whose host is a URL | per event: accepted (2xx) or refused (4xx, or a LAPS error result) as the event's `accept` says, and no answer fails either; `recovers` after each accepted change, `hitless` across each refusal |
| `relay-restart-both-ways` | the transit relay of a line stopped and started, with a publisher on the ingest relay and one on the egress relay (`back_publisher`) and both tracks received on both | per direction, event and subscriber: `recovers`, as in `relay-restart` |
| `cross-draft` | steady delivery with the test's `pub_draft` and `sub_draft` | every subscriber gets every object once |
| `empty-track-name` | a track with an empty name, announced with PUBLISH_NAMESPACE and PUBLISH, a subscriber on every relay; the egress relay stopped and started, then a new subscriber on it | each subscriber complete from its first object, the one after the restart included |

A subscriber gets every object once when nothing is missing or duplicated from
its first object until a second before it was due to end: objects sent after its
last one count, so a subscriber that ends early fails.

The gate for an audience: over its steady samples (from the first at the full
population to three before the end), at least 95% have the full population,
at least 90% of the expected receive rate and a p90 at or under the test's
`slo_ms` (default 500), and load_sim exits 0.

Scenario keys: `mode` (`stream`, `setup`, `media`, `fetch`, `tuples`,
`announce`, `sessions` or `config`), `publisher`, `subscribers` (`["all"]`,
`["others"]` for every relay but the publisher's, or node names and roles),
`pub_ns` (`true` announces the namespace only, `"both"` the namespace and the
track), `track` (the track name, by default `probe`; it may be empty),
`sub_start_s`, `peering_poll_s`, `state_poll_ms`, `netdev_s`, `settle_s`,
`gap_s`, `warm_s`, `late_s` (announce), `rendezvous_s` (stream: from draft 18,
how long a subscriber asks its relay to wait for a publisher), `cold_order`,
`namespace_check`,
`datagram` (the publisher sends ObjectDatagrams), `audio_frames_per_group`
(media), `fetch_history` (fetch), `expect_across` (fetch and media: whether a
joining FETCH across peering passes or fails), `[[event]]` tables (an
event may carry a `label` for the report), and `[[population]]` tables (`edge`:
a node, a role or `each`; `subs`; `subs_per_proc`) for load_sim audiences on
the load hosts.

`announce` runs discovery clients and two publishers (see `announce-delivery`),
`sessions` reads each relay's peer sessions and identity `settle_s` after the
links are up, and `config` runs each relay image's config validation; the
last two start no clients.

Stream scenarios may also start the publisher at `pub_start_s` (default 0), start
the reference subscribers `gap_s` apart (default 0: all at `sub_start_s`) and end
them at `sub_stop_s` (default two seconds before the end), run a second publisher
on `back_publisher` (a node or role) whose track (namespace `<ns>-back`) every
subscriber relay also receives as `back-<node>`, publish the deployment's `clip`
beside it (`video = true`, see [Video](#video)), collect the event logs of
aiomoqt-relay nodes that keep one (`relay_events = true`:
`poll-events-<node>.jsonl`, read every 0.5 s), and name subscribers and path
expectations.

- `[[subscriber]]`: `name`, `on` (a node or role) and `expect` (`complete`,
  the default, or `none`). `sub.*` events start and end it; it runs as
  `sub-<name>`. Its loss is counted over the time it ran: `complete` passes
  when it received every object once from its first until it ended. Events are
  analysed for a named subscriber only while it runs.
- `[[expect_path]]`: `node`, a window `from_s`-`to_s` (seconds from the run
  start), `label`, and one or more of `carries` (the relay sends the
  track to a peer at half its rate or more), `subscribed` (it holds a fabric
  subscribe for the track, its own or one it forwards) and `own_subscribe` (its
  own, for local viewers), each `true` or `false`. They are read from the
  relay's polled peering state through its adapter (`Adapter.sample`): bytes
  sent to peers for aiomoqt-relay, data streams open on peer sessions for moqx.
  Where the state cannot tell (LAPS, whose state is not polled), `carries` comes
  from the relay's link send rates; a state nothing reports is SKIP.
- `[[expect_links]]`: a window `from_s`-`to_s`, `label`, and `carries`: whether
  any relay sends the track to a peer at half its rate or more, from the link
  counters alone.

`[expect_remote]` marks a known defect: when the publisher's relay runs
`publisher_adapter`, subscribers on every other relay are expected to fail
(`expect = "fail"`, with a `defect` description). They report XFAIL, or XPASS
once the defect is fixed; neither counts as a pass, and XPASS fails the run so
the expectation gets updated.

## Faults

An event is `at_s` seconds from the run start (the publisher's start unless
`pub_start_s` delays it), a verb, and nodes by name or role (`ingest`,
`egress`, `transit`):

| verb | arguments | does |
|---|---|---|
| `peer.add`, `peer.remove`, `peer.restart` | `on`, `peer`, `host` (`peer.add`) | through the adapter, from `on` toward `peer`, or toward `host` instead of the peer's address |
| `peer.metric` | `on`, `peer`, `metric` | the session metric `on` uses for `peer` |
| `link.impair` | `on`, `peer`, `netem`, `direction` | `tc netem` on the link's interfaces: both ends, or only `on`'s or `peer`'s sending side |
| `link.impair` with `profile` | `on`, `peer`, `profile`, `direction` | a named netem profile instead of `netem`: `regional-clean`, `transcontinental` or `longhaul-lossy` |
| `link.down`, `link.clear` | `on`, `peer`, `direction` | 100% loss on the link; remove its impairment |
| `link.flap` | `on`, `peer`, `down_s`, `up_s`, `count`, `direction` | `count` pairs of `link.down` and, `down_s` later, `link.clear`, every `down_s + up_s` |
| `link.close`, `link.open` | `on`, `peer` | through the adapter of the end that dials the link: remove the peer (a graceful close), add it back |
| `node.isolate`, `node.rejoin` | `on` | `link.down` or `link.clear` on every link of the node, both ways |
| `partition`, `heal` | `side` | the same on every link with one end in `side`: nodes or roles, or `"half"` (the first half of `order`) |
| `node.kill`, `node.stop`, `node.start` | `on`, `signal`, `grace_s` | the relay container; its namespace stays |
| `node.freeze`, `node.thaw` | `on` | pause and resume the relay's cgroup |
| `sub.start` | `sub` | start a named subscriber, until the run's end |
| `sub.stop`, `sub.kill` | `sub` | SIGINT (it ends and prints its summary) or SIGKILL to a named subscriber |

The same verbs are commands: `moqbench fabric peer|link|node <deployment> ...`.
Each applied event records host-clock times bracketing it in `faults.jsonl`. An
event `expect` sets that event's verdict, which needs objects after the event:
`hitless` (no loss, no duplicates),
`group-loss` (at most one group lost, no duplicates), `no-gap` (hitless, and no
inter-arrival gap over `max_gap_ms`, by default twice the object interval) or
`bounded-gap` (delivery resumed within `max_gap_ms`, which it needs) or
`recovers` (delivery resumed without a reconnect, for each subscriber that was
receiving; on a node event, a subscriber of the restarted relay or of its
publisher's relay is SKIP). `subs` limits the verdict to the named subscribers
it lists. Delivery that stops for good while the publisher still sends has no
recovery. A peer.* event's `accept` (`true` or `false`) adds a verdict on its
answer: accepted is a 2xx status, refused a 4xx or a LAPS error result, and no
answer fails either; an adapter that lacks the verb is SKIP.
`moqbench fabric check` lists impairments left on any relay namespace and
`--clear` removes them; every run checks before it ends and clears what it finds.
A static link delay is not counted as left over: on a delayed link, `link.impair` without its own
`delay` keeps it, and `link.clear` and `--clear` restore it.

An event with `phase` (0 to 1) waits, once its `at_s` comes, so that its action starts when the publisher is that
far into a group, by the publisher's latest group start in its log. It is released early by the median lag from
release to action start of the phased events before it (`aim_lead_s`), so the first lands late by that lag. Its
record carries `aimed_phase`, the phase at the action's start, or `phase_unaimed` when no group had started.

## Measurement

Every publisher and reference subscriber runs in the one client container, so
latency needs no clock synchronization. Each client line is prefixed with the
host time it was read (`remote/fabric/tsline.py`). The tools run with
`--log data=trace`, which logs every object sent and received with its group and
object IDs.

- **Latency**: the subscriber tool's own figures from the object timestamps
  (p50/p95/p99, jitter), and per-object send-to-arrival times from the trace
  lines (p50/p90/p99). The trace figures include the logging path on both sides.
- **Loss and duplicates**: from the trace lines. Missing objects are those the
  publisher sent between a subscriber's first and last arrival that it never
  received; a duplicate is a repeated group and object ID.
- **Events**: for each event, the largest inter-arrival gap in the following ten
  seconds (or until the next event), including an outage that spans the event or
  outlasts the window; the objects sent in that span and never received, with
  their IDs; duplicates; recovery (event start to the end of a gap longer than
  three object intervals, empty if delivery never resumed); median latency
  before and after; and the delivery path before and after.
- **Path**: from interface counters. Every link is its own interface, so each
  relay's send rate on each link is exact; the links carrying at least half the
  track's rate, followed back from a relay, give its paths from the ingest relay.
  More than one path into a relay means it receives the track more than once.
  The summary also reports each directed link's mean send rate.
- **Setup**: connect to SUBSCRIBE_OK and connect to first object, from the
  subscriber's own output.
- **Announcements**: each discovery client's JSON lines (`ready`, `namespace`,
  `publish`, `namespace-done`, `error`), timed against the publisher's own
  PUBLISH_NAMESPACE or PUBLISH as it logs writing it.

A run folder holds the client logs, `faults.jsonl`, the pollers' JSONL (a body is
stored only when it changed; `poll-net-*` holds interface counters; `cgroup.jsonl`
each relay's and client's container CPU and memory, sampled every second on the
host), each relay's log and final `/peering` and
`/state`, the rendered stack, `meta.json` (images, versions, addresses) and
`summary.json` from `./bin/fabric-report.py`. `meta.json` is first written once
the fabric is up, with `"partial": true`, and rewritten whole when the test
ends; the report skips a folder whose `meta.json` is still partial. A `sessions`
run adds `sessions-<node>.json`; a `config` run adds `config-check.json`, each
case's exit status and output.

Polling a relay's control API is not free and can change what it measures:
`peering_poll_s` sets the rate, and the steady scenario polls every 5 s.

**Cost**: the summary's `cost` gives each relay's and client's CPU (mean, and
peak over spans of a second or more, in cores) and peak memory over the
publisher's sends. On Docker it comes from each container's cgroup (memory is
its anonymous memory); on VMs from the relay's process, by the adapter's
process name (memory is its RSS), and from the whole host for clients and for
a relay process that was not found.

## Live view

```bash
./bin/fabric-view                                         # follow the newest running test under results/fabric
./bin/fabric-view results/fabric/<deployment>-<stamp>     # the newest running test of one run
./bin/fabric-view --replay results/fabric/<run>/<test>    # a finished test
```

Then open http://127.0.0.1:8766/. The page draws the test's relays from its `meta.json`, coloured by
implementation, and shows:

- **Links**: the links carrying at least a quarter of the track's rate flow from sender to receiver, drawn
  thicker as the rate grows. The rates come from the same counters as **Path** above. A quarter, not half, so
  that during a move the old path shows while it drains.
- **Costs**: a badge at the end of a link whose session costs more than its relay's node metric, or whose cost
  a `peer.metric` event has just changed.
- **Viewers**: each reference subscriber's delay from the publisher (the mean over each second, drawn for the last
  two minutes) and its path from the publisher's relay. The delay is as good as the two hosts' clocks, and exact
  where they share one. A viewer also shows its objects per second, the objects missing from its sequence and its
  longest wait for an object, and whether it is stalled, its relay is down, or it ended. In a [video](#video) test,
  each aiomoqt-relay with someone watching also shows the video: how many watch it there, the objects arriving per
  second (frames, and an end-of-group marker per group) and its path.
- **Peer sessions**: each link's state, both ends' costs, smoothed RTT and send rates, from the relays'
  peering polls. A relay with no peering poll (LAPS) leaves its end blank.
- **Relays**: CPU and memory, from `cgroup.jsonl` on Docker and the relay process (or its host) on VMs.
- **Events**: the scenario's events beside what the data shows: a session lost or regained, a viewer moving
  onto a new path, a clear change in its delay after that, a stall and its loss. With `relay_events`, also when a
  relay's video feed moved, at the relay's own time.

A skipped object counts as missing once it is a second late, and no longer if it still arrives, so a test's total is
the report's. When live data stops coming, the page says so and for how long, and shows no viewer as receiving.

Live mode starts once the test's fabric is up and its partial `meta.json` exists. It reads that file and
`faults.jsonl` from the test's results folder. It follows the clients' logs and the pollers' files on the Docker
host, or on every VM, with a niced `tail -F` over the harness's ssh connections. It starts nothing on a host, and
it moves to the next test when one starts. Replay has a scrubber, 1×–10× speeds, space to pause, ←/→ to step
5 s and T to switch light and dark.

**Paths** come from the relays where they say: an aiomoqt-relay whose `GET /moq-fabric` has `start_unix_ns`
names the session that feeds each track, and its event log says when that changed. The view follows a track from
relay to relay this way. A readout counts for 2.5 s, so without `relay_events` poll at least every 2 s
(`peering_poll_s`). From a relay that does not say (moqx, LAPS, an older aiomoqt-relay), the rest of the path is
inferred from link rates, which cannot tell tracks apart.

## Video

A stream scenario with `video = true` also runs `pub_media` on the publisher's
relay for the length of the test: the deployment's `clip` (an H.264 mp4, path
from the repo root), looped, in the namespace `<ns>-video`. The reference stream
runs beside it, so the report and the live view work as usual.

A relay with a `viewer_port` serves browsers on this machine: it joins a
`viewer` network that is not internal, and its client port is published on
`viewer_address`:`viewer_port` (UDP). An aiomoqt-relay also needs
`relay_args = ["--dual"]`; moqx serves WebTransport at `/moq-relay`. When the fabric is
up, a run prints one link per such relay, with its certificate's hash so that no
certificate needs installing, and records them in `meta.json`. `player` is the
player page the links open; without it they are the query alone.

```bash
# A 30 s test pattern with a running clock and a tone, one key frame a second.
mkdir -p .testbed && ffmpeg -f lavfi -i testsrc2=size=1280x720:rate=30 -f lavfi -i sine=frequency=440:sample_rate=48000 \
  -t 30 -c:v libx264 -profile:v main -bf 0 -g 30 -sc_threshold 0 -b:v 2M -pix_fmt yuv420p -c:a aac .testbed/clip.mp4
(cd <moq-playa>/examples && npx vite --host 127.0.0.1 --port 5173)          # the player page
./bin/aiomoqt-relay-build.sh docker-video-aio-example
./bin/fabric-view                                                           # the live view, in another terminal
./bin/moqbench fabric run docker-video-aio-example example-video-fabric
```

`docker-video-aio-example` is a triangle of aiomoqt-relay nodes with viewers on
the ingest and egress relays; its metric changes move the egress viewer's path
while the ingest viewer's stays put. The links ask the player for a 500 ms buffer.
The scenario polls the relays every second and collects their event logs, for the
live view's video paths.

`docker-mixed-video-example` is the same triangle with three implementations:
aiomoqt-relay takes the publisher, LAPS is the transit relay and moqx serves the
browser. `example-mixed-video` runs `video-demo` on it, which starts the reference
subscribers apart because LAPS can stop delivering when several join at the same
moment. If a viewer gets nothing, stop the run with Ctrl-C and start it again: each
run brings up a new fabric.

```bash
./bin/aiomoqt-relay-build.sh docker-mixed-video-example
./bin/moqx-peering-build.sh docker-mixed-video-example
./bin/laps-build.sh docker-mixed-video-example
./bin/moqbench fabric run docker-mixed-video-example example-mixed-video
```

On WSL2 with NAT networking, a browser on Windows does not reach UDP ports on
WSL's loopback. Copy the deployment to `deployments/<name>.local.toml`, set its
`viewer_address` to WSL's own address (the first one `hostname -I` prints, which
can change on restart), and run `<name>`.

On VMs a relay's `viewer_port` is its own client port (4433 for aiomoqt-relay and moqx), and its link has the
relay's public address. The browser's address must be allowed to reach it (`allowed_cidrs`). Each run copies the
clip to the reference host, where `pub_media` runs.

A browser plays the sound only after a click in the page; a headless one needs
`--autoplay-policy=no-user-gesture-required`.

## VM fabrics

An aws or oci deployment with a `[fabric]` table runs one relay per VM. Its relay
nodes, which share one shape, become `relay_count` relays; the first probe is
the reference host (the publisher, every reference subscriber and the local
time source), and the load nodes run the audiences. `deployments/oci-fabric-example.toml`
is three relays, two load hosts and a reference host.

```bash
./bin/moqbench up <deployment>                             # Terraform: relays, load hosts, reference host
AIOMOQT_VERSION=0.15.0rc4 TOOLS=aiomoqt RELAYS=none ./bin/testbed-provision.sh
./bin/testbed-tune.sh                                      # every relay, client and probe
./bin/testbed-chrony.sh                                    # the reference host as everyone's time source
./bin/bw-baseline.sh                                       # every node to relay 1, then every relay pair
./bin/moqx-peering-build.sh <deployment> peering/moq-peering   # on the first relay host
./bin/moqbench fabric deploy <deployment>                  # the image to the other relays
./bin/moqbench fabric run <deployment> example-fabric-vm
```

Relays run the adapter's image with host networking and listen on their private
addresses; peering runs over the same addresses. `moqbench fabric deploy` copies
the image from the first relay host that has it, or from `--from <ssh target>`,
through the machine running the harness.

**Impairments** never touch the NIC's tuned qdiscs. A flower filter on the
peer's address, on the NIC's clsact egress hook (`side = "send"`, the default)
or ingress hook (`side = "receive"`), redirects that peer's packets through an
ifb device (`mbo<k>` or `mbi<k>`) whose root is netem. `direction` picks which
end's traffic is impaired, as on Docker. `moqbench fabric check` lists ifb
devices, mirred filters and netem qdiscs left on any relay; `--clear` removes
them.

**Link rates** come from an nft table on each relay that counts bytes to and
from every other relay.

**Telemetry**: `remote/load-monitor.py` runs on every host for the run. On a
relay it also sums the relay process's CPU, RSS and threads and samples the nft
counters every sample, and `/peering` every `peering_poll_s`; the namespace check polls `/state` beside each relay as on Docker.

**Clock**: `./bin/testbed-chrony.sh` makes the reference host a chrony server
disciplined by the provider's link-local time service, and every other host its
client. Every run records `chronyc tracking` on every host at its start and end,
and the summary reports each host's offset and a budget of twice the worst one.
Reference subscribers share the publisher's clock and need none of it; audience
latency on the load hosts does.

### Across regions

An oci fabric's nodes can each name a `region`, with one relay in each.
`deployments/oci-regions.toml` is a relay in each of three regions and a reference
host beside the first.

```bash
./bin/moqbench up oci-regions                              # every region's hosts, then one host list
RELAYS=none TOOLS=aiomoqt AIOMOQT_VERSION=0.15.0rc4 ./bin/testbed-provision.sh
./bin/testbed-chrony.sh                                    # each host on its own region's time service
./bin/aiomoqt-relay-build.sh oci-regions                   # on the first relay host
./bin/moqbench fabric deploy oci-regions                   # the image to the other relays
./bin/moqbench fabric run oci-regions example-regions
./bin/moqbench fabric run oci-regions example-regions-video   # ten minutes, to watch in a browser (Video)
./bin/moqbench down oci-regions                            # every region, then a check of what each has left
```

`up` makes each region a testbed of its own, `<deployment>-<region>`, with the
region's newest Ubuntu 24.04 image. It then goes round again to open each region to
the other regions' hosts, for MoQT (UDP 4433), peering (UDP 33434) and ping only. A
run that fails part way leaves hosts up: `down` removes them too. `down` goes by what `up` created, not by the regions
the file names now, so it must run in the same checkout. It succeeds only when every region has answered that nothing
is left. After a change of regions or compartment, `up` asks for a `down` first. Keep the settings files `up` writes
(`oci/envs/<deployment>*.local.tfvars`): while one is missing for hosts created here, both commands fail and say what to
do. Hosts that another deployment or `bin/testbed.sh` made are never touched.

Relays peer over their public addresses, since the regions share no private network
and their private ranges overlap. A relay node that also has the `subscriber` role
runs its own reference subscriber, so its latency is that of a viewer in the relay's
region. The publisher and the subscribers then have different clocks; the summary's
clock budget says how far apart they may be.

`deployments/oci-mixed-regions.toml` is the mixed video fabric across the same three
regions: aiomoqt-relay takes the publisher, LAPS is in the middle and moqx serves
browsers. Its three images are built on this machine, as for
`docker-mixed-video-example`, and copied to the relays that run them.

```bash
./bin/aiomoqt-relay-build.sh docker-mixed-video-example    # the three images, on this machine
./bin/moqx-peering-build.sh docker-mixed-video-example
./bin/laps-build.sh docker-mixed-video-example
./bin/moqbench up oci-mixed-regions
RELAYS=none TOOLS=aiomoqt AIOMOQT_VERSION=0.15.0rc6 ./bin/testbed-provision.sh
./bin/testbed-chrony.sh
./bin/moqbench fabric deploy oci-mixed-regions --from local  # each image to the relays that run it
./bin/moqbench fabric run oci-mixed-regions example-mixed-video
./bin/moqbench down oci-mixed-regions
```

## Mixed fabrics

Relays of different implementations peer when they speak the same interconnect;
moqx and LAPS both use moq-fabric. `deployments/docker-mixed-fabric-example.toml`
is a triangle of moqx-a, LAPS and moqx-b on the local Docker, with an aiomoqt peer
node, and `suites/example-mixed-fabric.toml` runs steady delivery, propagation
and a path change through each relay's control API (`metric-flip`).

```bash
./bin/moqx-peering-build.sh docker-mixed-fabric-example
./bin/laps-build.sh docker-mixed-fabric-example [ref]      # laps:<sha8> and laps:builder-<sha8>, and :latest
./bin/moqbench fabric run docker-mixed-fabric-example example-mixed-fabric
```

**LAPS** runs `lapsRelay` with its peers on the command line: `-b 0.0.0.0` (it
binds loopback otherwise), `-p 33435` for clients, `-e <node>` as its peering
label, `--peer_port 33434`, one `--peer` per link it dials, and the node's
certificate. Its clients speak MoQT draft 18 only, so a test whose clients
would use another draft on a LAPS relay is SKIP. It has no peer-metric flag (a
`metrics` entry on a link LAPS dials is refused; use a `peer.metric` event),
checks its peers every 5 s, and ignores SIGTERM, so its container's stop signal
is SIGINT, on which it closes its peer sessions. Control
is lapsAdmin (JSON-RPC over MoQ) in a sidecar container in the relay's namespace,
from `admin_image`, by default the image's builder tag (`laps:X` -> `laps:builder-X`),
which carries lapsAdmin. Every call is MoQ traffic that floods the fabric, so the
harness reads LAPS state only to change a peer, once at the end of propagation's
settle window and at the end of a run, checks readiness by its listening port,
and checks a link from its moqx end when it has one. `bin/laps-build.sh` builds
both images from Quicr/laps at a ref, with local patches from the ignored
`patches/local/laps/`; a patched build is tagged `<sha8>-p<count>`. The
datagram scenarios show the difference between a LAPS image with and without a
fix: give the LAPS node the image to test.

**Peer nodes** (`roles = ["peer"]`) join the fabric as aiomoqt peering nodes, not
relays. Each runs `peer_command` in its own container on the access network,
from `peer_image` (`build/fabric-peer.Dockerfile`: the lab image plus `peer_pip`,
by default aiomoqt's 0.15.0 dev branch). The image is built once per `peer_pip`;
remove it to rebuild from a branch that moved. The command is a template:

| field | becomes |
|---|---|
| `{peers}` | `--peer <address>:33434` for each relay in the node's `dials` (default `["ingest"]`) |
| `{node}` | the node's name |
| `{seconds}` | the run's length |
| `{output}` | the JSON report path in the run's results |
| `{namespace}`, `{track}` | the run's track |

The default is `moq-fabric-probe {peers} -p 0 --node-id {node} -t {seconds} -i 5 -o {output}`;
a node's own `command` replaces it, and its own `image` replaces `peer_image`.
`moq-fabric-bench` fits the same template, for example
`moq-fabric-bench {peers} --node-id {node} --role sub -N {namespace} -T {track} -t {seconds} -o {output}`
receives the run's track over peering. The summary reports what each peer node
learned: the relays it saw, how many announces and subscribes passed the hash
check, and whether it stayed a leaf (it sent no NODE_INFO and no learned path
runs through it). For moq-fabric-bench it does so per end (`pub`, `sub`), and adds
each received track's objects, loss, duplicates, payload check, latency
(p50/p90/p99) and header-to-first-object time, and each published track's
object count; a received track is checked for every object once. Peer nodes run
on Docker fabrics only.

## aiomoqt-relay as a via

`deployments/docker-via-example.toml` is a ring of LAPS, two aiomoqt-relay vias
and moqx: `laps`, `via-1` (node metric 100), `moqx`, `via-2` (200).
`suites/example-via.toml` runs the via scenarios on it: tests 1-4 peer only the
line `laps - via-1 - moqx`, tests 5-7 the ring. The controls run the same suite
with moqx as both vias (`docker-via-moqx-example`) and with LAPS
(`docker-via-laps-example`, tests 1-4 only: LAPS takes no node metric), so a
loss is attributed to the via or to the ends.

```bash
./bin/moqx-peering-build.sh docker-via-example
./bin/laps-build.sh docker-via-example
./bin/moqbench fabric run docker-via-example example-via
./bin/moqbench fabric run docker-via-moqx-example example-via
./bin/moqbench fabric run docker-via-laps-example example-via --only 1 --only 2 --only 3 --only 4
```

An aiomoqt-relay node runs from `peer_image` unless it names an `image`:

    aiomoqt-relay --quic --bind 0.0.0.0 --port 4433 --cert /certs/relay.pem --key /certs/relay.key
      --control /fabric/run/control.sock --pause-after 5 --node-id <node> --node-metric <node_metric>
      --peer-port 33434 [--peer <address>:33434 ...]

with one `--peer` per link it dials. `--pause-after 5` withdraws a track's
fabric subscribe 5 s after its last local viewer leaves. The control socket's
folder (`nodes/<node>/run`) is mounted in the relay and in its holder, so the
harness and the pollers reach it from the holder across relay restarts:
`GET /moq-fabric` gives peer state, namespaces and the samples path checks read;
`POST /moq-fabric/peer?op=add|remove|restart|metric&host=H&port=P[&metric=M]`
changes a peer, addressed by the session's host and port as `GET /moq-fabric`
reports them. `op=restart` closes the session and dials again; a relay that
answers 400 to it has no restart, and `peer.restart` is SKIP.

On a VM fabric the relay runs with host networking from `peer_image`, its run
folder under the stack on the VM (`~/<stack_dir>/<deployment>/nodes/<node>/run`),
where the harness and load-monitor reach the control socket.
`./bin/aiomoqt-relay-build.sh <deployment> [ref]` builds the image on the first
relay host (the lab image, then aiomoqt from `peer_pip` resolved to a commit),
records it in `.testbed/builds/`, and `moqbench fabric deploy` copies it to the
other relays. On Docker, `fabric up` builds `peer_image` when the host lacks it;
the script rebuilds it from a ref.

## aiomoqt-relay in the mixed fabrics

The mixed scenarios name relays by role, so each rotation is a relay order that
puts aiomoqt-relay (`aio`) in one role, with moqx and LAPS in the others:

| deployment | ingest (publisher's relay) | transit | egress | session metric 300 |
|---|---|---|---|---|
| `docker-mix-aio-ingest-example` | aio | laps | moqx | aio to moqx, through peer.metric once the links are up |
| `docker-mix-aio-transit-example` | moqx | aio | laps | moqx to laps |
| `docker-mix-aio-egress-example` | moqx | laps | aio | moqx to aio |

Each is a triangle whose direct ingest-egress link costs 300, so traffic takes
the transit relay until metric-flip makes the direct link cheaper. A
`-line-example` beside each has the same order on a line with no metrics, for
the line tests; a metric must be on a link of the test's topology.
`suites/example-mix-aio.toml` runs the triangle tests (steady, propagation,
subscribe-setup, metric-flip, late-join, fetch-peer, the datagram scenarios,
relay-restart and its kill variant, edge-scale and namespace-tuples) and
`suites/example-mix-aio-line.toml` the line tests (steady, peer-churn,
relay-restart and its kill variant). The ingest rotation measures aio as the
publisher's relay, the egress rotation as the subscriber's relay; every relay
has subscribers in each. `suites/example-fanout-step.toml` grows the egress
relay's audience from 500 to 4,000 subscribers: on the three line deployments
the egress is moqx, LAPS and aio in turn, so its `cost` and gate rows compare
the implementations as the subscriber's relay.

```bash
./bin/moqx-peering-build.sh docker-mix-aio-ingest-example
./bin/laps-build.sh docker-mix-aio-ingest-example
for role in ingest transit egress; do
  ./bin/moqbench fabric run docker-mix-aio-$role-example example-mix-aio
  ./bin/moqbench fabric run docker-mix-aio-$role-line-example example-mix-aio-line
done
```

aiomoqt-relay runs with `--node-id <node>`, so a restarted relay comes back
under the label it had. A session metric it took through peer.metric is gone
after a restart; in the ingest rotation the ingest relay restarts last.

## Outside relays

A relay the harness does not run can be a node of its fabric: a relay node with
`external`, the relay's host name or IPv4 address. It takes only `adapter` (what
it runs, for its client port, path and drafts), `viewer_url` (its https://
WebTransport URL, for a browser link) and `client_url` (a moqt:// or https://
URL for the reference clients, instead of the adapter's port and path at its
host). It must accept peers on UDP 33434.

- Each link to an outside relay is dialed by the harness's end; a `dial` entry
  cannot make the outside relay dial. A link between two outside relays is set
  up by whoever runs them: the live view draws it, the harness does not wait for
  it.
- `up`, `deploy` and `down` leave outside relays alone, and they are not cloud
  hosts. On oci their addresses join `fabric_peers`, so they may also dial in.
- Their state, CPU and memory are not read: links and routes are seen from the
  harness's end. On VMs the nft counters measure what goes to and from them; on
  Docker the links to them have no interface of their own and are not measured,
  so a link check that would need them reads SKIP. Session checks judge the
  harness's end of a link to an outside relay.
- Clients for an outside relay run on the reference host, or the client
  container. Its browser link carries no certificate hash.
- node verbs and peer verbs on an outside relay are skipped. Link verbs toward
  one run at the harness's end on VMs (a send side at the outside relay becomes
  the receive side here); on Docker they are skipped. A skipped event is a SKIP
  verdict of its own. `link_delays` and `metrics` entries cannot start at an
  outside relay.
- A population with `edge = "each"` runs on the harness's relays only; one that
  names an outside relay runs there.
- The host is resolved on the machine that runs the harness. `fabric up`,
  `render` and `run` stop if it does not resolve; `down` and `check` still
  work.
- On Docker the relays linked to an outside relay, and the client containers,
  also join an `outside` network that reaches beyond the host.

`docker-outside-example` is the mixed video example with moqx outside.

## Mesh grading

Mesh grading runs the same scenarios, clients and faults against each mesh implementation and grades them side by
side. A cell is a mesh and the relays that run it, from `[fabric] mesh` and the nodes' adapters:
`moq-fabric/moqx-peering`, `moq-fabric/aiomoqt-relay`, `moq-fabric/mixed:laps+moqx-peering`. Each run's
`meta.json` names its `mesh` and `cell`, and `media_off` when nothing subscribes, so its links carry only mesh
control and keep-alives. Each adapter declares the meshes it speaks and its peer port; today all three speak
moq-fabric on UDP 33434.

```bash
./bin/moqbench fabric run docker-mesh-example example-mesh-core      # five times or more per cell
./bin/moqbench fabric run docker-mesh-example example-mesh-chaos
./bin/mesh-scorecard.py results/fabric --out results/scorecard     # scorecard.json and scorecard.md
```

`deployments/docker-mesh-example.toml` is six aiomoqt-relays, `m1` to `m6`, every pair wired;
`docker-mesh-moqx-example.toml` the same with moqx. The `mesh-*` scenarios name those relays: on a `ring` the
ingest relay `m1` sits next to the egress relay `m6`, and a `ladder` puts `m1 m2 m3` on top and `m4 m5 m6` below.

| scenario | topology | does | graded on |
|---|---|---|---|
| `mesh-reroute-phased` | ring | the direct link priced up and down at four group phases, twice each | loss, duplicates, longest gap |
| `mesh-link-close` | ring | the direct link's session closed, reopened 30 s later | service convergence, loss, control cost |
| `mesh-link-blackhole` | ring | the direct link drops everything for 60 s | detection, reconvergence, loss |
| `mesh-node-kill`, `-stop`, `-freeze` | ladder | m2, then m5, killed, stopped or frozen for 30 s; every path crosses one | service convergence, loss |
| `mesh-node-isolate` | ladder | every link of m2, then of m5, cut for 30 s | as above, with no session close to tell |
| `mesh-link-flap` | ring | the direct link down 1 s and up 4 s twelve times, then fast flaps | storms, loss, CPU |
| `mesh-partition-heal` | ladder | the rows cut apart for 20 s | the top row's continuity, the bottom row's recovery |
| `mesh-leave-storm` | ladder | m3 stopped and started, m4 killed and started | storms, control messages, CPU, loss elsewhere |
| `mesh-control-cost` | ladder | with no media: a link closed and reopened, a relay killed and started | bytes, packets and time to quiet per event |
| `mesh-impaired-links` | ring | the direct link through three netem profiles | latency inflation, loss, route stability |

The suites add `steady` on a line and a ring, `subscribe-race` and `announce-delivery`.

Every summary has a `mesh` block (`lib/fabric/mesh_metrics.py`): end-to-end latency percentiles to p99.9 and the
maximum; ms per hop fitted over the subscribers' hop counts, and net of configured link delay; path stretch; wire
efficiency (bytes on every link against the payload times the links of the shortest-path tree, with links that carry
the track twice); and per event the subscribers affected, service convergence (the worst subscriber's recovery),
restoration (for subscribers an earlier event cut off and this one brings back, such as a heal), path convergence (until the carrying links stop changing), loss, duplicates, wire bytes and packets above the
baseline, time to quiet, a storm flag, CPU-seconds above the baseline and excess latency. Control messages and
bytes come from a relay whose adapter reports them (`Adapter.control_counters`); otherwise they are empty and
`mesh-control-cost` stands in. The window is 10 s, or up to the next event.

`bin/mesh-scorecard.py` reads every run under its paths (complete runs only: a partial `meta.json` or unfinished
clients exclude a run, with the reason), groups them by scenario, topology and cell, and grades each metric in
`scorecards/mesh-v1.toml`: A, B, C or F by thresholds, pass or fail for gates, I when a cell has fewer than
`min_repeats` runs and SKIP when the cell cannot do it. A category's grade is its worst metric; there is no overall
score. `scorecard.md` heads each cell with its builds, timers and hosts, then one table per category, then what was
skipped or excluded and which runs fed each cell.

Keep transport timers equal across cells, or read detection apart from reconvergence: a silent failure costs each
relay's idle timeout before anything moves.

## Adapters

`lib/fabric/adapter.py` is the relay-neutral interface: render a node's config
and container (and a control sidecar when it needs one), report readiness, add,
remove, restart and re-price a peer, and read peer state, the node's own
identity, namespaces, raw state and metrics; a relay with a config validator
also gives the config variants it must refuse and its other peering method. A
verb the relay lacks raises `Unsupported` and the event is reported as skipped.
A node's identity is moqx's `/peering` top level, aiomoqt-relay's
`/moq-fabric` node id and label, and LAPS's node id and relay id.
`lib/fabric/moqx_peering.py` implements it for moqx, `lib/fabric/laps.py` for
LAPS and `lib/fabric/aiomoqt_relay.py` for aiomoqt-relay.

## Limits

One Docker host shares its CPUs, memory and kernel among every relay and client:
results are functional and relative, not capacity. Pin cores with `cpus`.
Further adapters, and fabrics across clouds or with several relays in a region of a
multi-region fabric, are later phases.
