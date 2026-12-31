# Delivery monitors

A monitor measures delivery continuously, for days, on real paths. Each lane delivers one MPEG-TS stream to a
receiver host, and the receiver scores every second of it against fixed budgets: the time from the source to
playout. A dashboard on the receiver shows availability over the last hour, day and week, which seconds were
errored and why, and the received rate and delay.

```
moqbench monitor deploy <spec> [--receiver | --sender] [--dry-run]
moqbench monitor status <spec>
moqbench monitor stop <spec> | start <spec> | remove <spec>
moqbench monitor event <spec> START END LANES LABEL [--planned]
moqbench monitor tunnel <spec>
```

`<spec>` is a path, or a name under `monitors/` (`monitors/<name>.local.toml`, gitignored). `lib/monitor/spec.py`
documents every key.

## Lanes

| Kind | What runs | Scored from |
|---|---|---|
| `relay` | `sub_media --analyze -i 1` on the receiver, subscribed to a track through a relay; with a list of `url`s and `ha = "merge"` or `"failover"`, through all of them as one stream (`sub_media --ha`) | fed by the monitor's `publisher`: as `moqt`; else sub_media's interval rows: each object's delay from its source timestamp, loss, continuity |
| `moqt` | `pub_media --msfts --timestamp-mapping` on the sender dials `sub_media -Q` on the receiver directly | the TS tap on sub_media's output: each PCR's release, timed by the sender's source clock, rate and continuity; sub_media's rows for loss |
| `srt` | an SRT caller on the sender, a listener with `latency = latency_ms` on the receiver | the TS tap on the listener's output: each PCR's release, timed by the sender's source clock |

Every lane can carry the same source. `source` writes the TS to a local UDP port on the sender, and a fan-out
copies each datagram to every `moqt` and `srt` lane's sender and to each `[[publisher]]`. A publisher is one
`pub_media --timestamp-mapping` sending the same objects to each of its relays; a `relay` lane with
`publisher = "<name>"` subscribes to it through one or more of those relays. With the same objects on every
relay, `ha = "merge"` keeps the first copy of each object from either path.

A `moqt` lane with `repair_ms` runs `sub_media --repair` against a publisher that keeps 30 s of history; a
`[[publisher]]` always keeps it. `moqt` and `relay` lanes also take `deadline_ms` and `delivery_timeout_ms`
(`sub_media --playout-deadline`, `--delivery-timeout`), `log_level`, and `arrival_log = true` (`sub_media --arrival-log`,
a file per start under `lanes/<lane>/arrival/`). A `moqt` lane or a `[[publisher]]` takes `subgroup_ms`
(`pub_media --msfts-subgroup-ms`) and `log_level`.

Any lane can carry a `label` (the dashboard's name for it; default: its `name`) and a one-line `detail`, such as
what runs and which hop is the long one. The dashboard's run line shows the source, the monitor's optional
`path` (default: the sender to the receiver at a lane's `rtt_ms`), and the package versions `deploy` found on
each host. Chart PNGs carry the labels and the run line.

A lane with `paused = true` is not deployed or scored; the dashboard keeps its place, marked paused. Colours
follow the lanes' order in the spec, paused ones included.

A `relay` listener that goes 30 s without media, or with every packet late at its largest buffer, stops and
subscribes again, as a player re-syncs. A track that ends and comes back, such as a daily publisher restart,
is picked up that way; the seconds in between are scored.

## Delay from the source

A packet's delay is the time from when it left the source on the sender to when the lane's receiver released
it to the tap: SRT's listener, or sub_media's TS output. `clock.py send` on the sender maps the source's PCR to
the sender's wall clock once a second, and the rollup times each PCR the tap saw by that mapping, the same for
every lane with a tap. A `relay` lane without a tap, or any MoQT lane without `clock_port`, is timed by
sub_media: its whole object's arrival less the object's source time (`--timestamp-mapping`: the PCR on the
sender's wall clock).

With `clock_port` set, `clock.py send` also probes the receiver every 2 s, and `clock.py serve` there logs the
offset between the two wall clocks (`clock/<date>.jsonl`). Every delay is corrected by the probe with the lowest
round trip in its minute; the error is at most half that round trip and the dashboard's run line shows both.

## Errored seconds

A view is one lane at one budget L (`budgets`, default 150, 200, 300 and 500 ms). A lane with `budget_ms` is
scored at that budget only. An SRT lane needs it: SRT plays out a fixed time after its sender, so it is on time
at its own budget and no other. SRT's `latency_ms` counts from the sender and leaves out the path before it, so
set it below `budget_ms` by the delay measured at a known latency. The worst-latency charts draw the selected
budget as a dashed line. A second of a view is errored when, in that second, it has:

- no data, or no report while the lane was running (down);
- a continuity error (a lost TS packet);
- a lost object or a missing group (relay and moqt lanes);
- a lost video frame, or a corrupt one: not pixel exact (below);
- a delay over L.

With `clock_port` set, every video frame is compared with the one the source sent. `clock.py send` gives each
source frame a number and a hash of its coded slices and sends them to the receiver, three times over. On every
lane fed by the monitor's source, `frames.py` (the lane's tap) looks each frame up by its PTS. A frame is corrupt
when it has a missing packet or another hash. It is also corrupt when it may be decoded from a lost or corrupt
frame, which holds until the next key frame that is as sent. Equal slices decode to equal pixels, so nothing is
decoded. A frame the list does not name within 12 s is counted as unchecked, not as errored. Only video is compared:
audio and data are covered by the continuity check.

A second with media but no delay (no source time, or no PCR mapping yet) is untimed: counted on the dashboard,
not errored. Output gaps are counted, not errored: a gap in time is a delay, and a gap in the media is loss.

On a relay lane, a receiver that exits is down until its next report, however soon that comes. While it keeps
running, a report up to 3 s after the last one covers the seconds between them.

Availability is 1 − errored seconds ÷ observed seconds. Nines is −log10 of the errored fraction. With no
errored second in n seconds, the dashboard shows the 95 % confidence bound log10(n / 3) instead (the rule of
three): claiming five nines with no errored second takes about 300,000 s, or 3.5 days.

The dashboard opens with these nines, one cell per budget, each counted from when the last of that budget's
running lanes started, so its lanes compare over the same time. Adding or resuming a lane therefore starts the
count again at its budgets; the history cards keep each lane's own count. There is a row for lanes scored at their
own budget, a row for lanes scored at every budget, each with its late, lost, corrupt, continuity and down
seconds, its lost and corrupt frames, and its worst latency over the last 5 minutes. A restart of the rollup keeps the count.
Below the nines are four tabs: Live (the last 5 minutes per lane), Transport (SRT statistics, MoQT delivery and
relay failover), History (availability per lane, the last hour by the second, per-minute charts) and Events
(errored stretches; source, planned and noted events). The open tab is part of the link: `#live`, `#transport`,
`#history`, `#events`.

Every delivery outage counts, short or planned. `moqbench monitor event` records why one happened:

- **A source event** when there was nothing to deliver, for example a publisher restart the relay lane saw as an
  outage. Its seconds are left out of availability and counted as source.
- **A planned event** (`--planned`) when you interrupted what is being measured, for example a relay restarted
  for an upgrade. Viewers lost the stream, so it stays in availability. Each window that holds one also shows
  availability *without planned restarts*: use that figure to compare protocols.
- No event for anything else that breaks.

Seconds in both a source and a planned event are source.

With `busy` set, the sender runs that command every minute (`clock.py busy`) and reports over the clock link;
while it exits non-zero, the events list shows a note, labelled with its first output line, that the sender host
was busy with other work. A note's seconds stay in.

## Hosts

The receiver needs a Python with aiomoqt (`python`) and, for SRT lanes, `srt-live-transmit` (`srt`). The sender
needs the same for its lanes, plus whatever `source` runs. `deploy` copies the scripts under `dir`, installs one
systemd unit per process (`moqmon-<monitor>-rx-*` and `-tx-*`), restarts only the units whose scripts changed,
and opens the lanes' UDP ports and `clock_port` where ufw is active. `cpus` pins every sender unit to those CPUs.
On the receiver, the unit of a `moqt` lane or of a relay lane with a tap (subscriber and tap) has `CPUWeight=200`,
other lanes the default 100, and the rollup and dashboard units 10, so a busy receiver starves the rollup before any lane.
Each lane's receiver (sub_media or srt-live-transmit) runs at nice -10 and its tap at +10, as do the rollup and
dashboard: a tap stamps datagrams with their kernel receive time, so a late read costs nothing until its 8 MB
socket buffer fills.

Per lane, the receiver keeps `lanes/<lane>/data/<date>.jsonl` (sub_media rows, older days gzipped) and
`lanes/<lane>/tap/<start>/` (tap files per start, and per UTC day after the first: `<date>T000000Z`; the rollup
gzips a folder's tap files once a newer one exists), `lanes/<lane>/frames/<date>.jsonl` (each second's
frames), and `clock/<date>.jsonl` for the source clock; `clock/frames/` lists the source's frames of the last two
days. `rollup.py` scores them every 30 s into
`www/data/`, keeps the last 5 minutes per lane in `www/data/live.json` (every 5 s, `--live`) for the
dashboard's live section, and keeps its state in `state/`.
A lane silent for 10 s is marked down (or no data) up to the edge; those marks stay provisional for 15 minutes,
and rows that arrive within them (the rollup was behind, not the lane) clear them.

The dashboard listens on 127.0.0.1 only. `moqbench monitor tunnel <spec>` prints the ssh command that forwards it.

## Rebuilding the SRT and MoQT bake-off

[`monitors/bakeoff.example.toml`](monitors/bakeoff.example.toml) is a complete spec for a long-running comparison
scored at 120 and 500 ms: SRT at each budget; MoQT direct, stock; at each budget, MoQT direct and tuned
(100 ms subgroups, FETCH history, repair, deadline and delivery timeout) and through two relays merged by
`sub_media --ha merge`; at 500 ms, MoQT through one relay with repair and through two relays with
`sub_media --ha failover`. The delivery timeout, deadline and repair follow the budget, so every tuned lane is
scored at its own budget only, as SRT is, and a lane tested at both budgets has a twin per budget. Copy it to
`monitors/<name>.local.toml` and fill in the hosts, the relays, the remote paths and the source file.

**Placement.**

- Sender and receiver at different sites, with the path you mean to measure between them. Between two regions
  of one cloud, traffic usually stays on the provider's own network, far cleaner than the public Internet, and
  every lane may score alike. Check the path with `mtr` from each end before the count starts and keep the
  output with the run.
- Relay A near the receiver, so the long hop is sender to relay; relay B off the direct route, so a failover
  changes the path.
- Set the SRT lanes' `rtt_ms` to the measured RTT and `path` to name the two sites.

**Hosts.**

- Sender: x86, with CPUs it keeps to itself (`cpus`). It sends one copy of the source per `moqt` and `srt` lane
  and one per relay, each about `mux_bps` plus overhead, around the clock: work out the egress first.
- Receiver: about a core per two lanes, five for the example. Every lane runs a receiver and a tap; a receiver short of CPU starves
  the rollup, then the taps, and its late seconds are the host's, not the path's.
- Both: chrony in sync. The clock probe corrects the offset each minute; a clock that steps within the minute
  still shows as delay.
- Builds: the same aiomoqt (with `[media]`) and aiopquic, and `srt-live-transmit`, on both; on the sender, the
  source's tools (ffmpeg, and TSDuck's `tsp` to pace the TS by its PCRs).

**Ports.** The receiver takes UDP on each `moqt` and `srt` lane's `port` and on `clock_port` from the sender's
address. `deploy` opens them in ufw; a cloud firewall needs the same rules. The relays take MoQT (UDP 4433 in
the example) from the sender and the receiver.

**Starting.**

1. `moqbench monitor deploy <spec> --sender`, then `--receiver`, so a publisher restart does not hit subscribers
   that have just started.
2. Watch the Live tab until every lane delivers, then record the seconds before that as a source event:
   `moqbench monitor event <spec> START END '*' 'start-up'`.
3. A change to a lane or a host starts a fresh count: stop the receiver's units, move `clock events.tsv lanes
   monitor.json state www` under `archive/<date>/` in its `dir`, and deploy again.

**Comparing.** Compare availability without planned restarts, and record every restart you make with
`--planned`. Change budgets or lanes only between counts.

**Not covered.** FEC: `sub_media --fec` does not run with `-Q` (the `moqt` lanes) or `--ha`, and the monitor does
not pass `pub_media --fec-repair`.
