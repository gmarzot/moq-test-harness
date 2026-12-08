# Delivery monitors

A monitor measures delivery continuously, for days, on real paths. Each lane delivers one MPEG-TS stream to a
receiver host, and the receiver scores every second of it. A dashboard on the receiver shows availability
over the last hour, day and week, which seconds were errored and why, and the received rate and delay.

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
| `relay` | `sub_media --analyze -i 1` on the receiver, subscribed to a track through a relay; with a list of `url`s and `ha = "merge"` or `"failover"`, through all of them as one stream (`sub_media --ha`) | sub_media's interval rows, at each of its playout buffers (100, 200, 300, 500, 1000 ms) |
| `moqt` | `pub_media --msfts` on the sender dials `sub_media -Q` on the receiver directly | the receiver's common playout and TS tap, at each buffer in `buffers` |
| `srt` | an SRT caller on the sender, a listener with `latency = latency_ms` on the receiver | the same TS tap on the listener's output |

`moqt` and `srt` lanes share one source on the sender: `source` writes the TS to a local UDP port, and a
fan-out copies each datagram to every lane's sender. At the same buffer, the `moqt` and `srt` lanes are scored
by the same playout and tap code (`remote/contrib/`), over the same path at the same time.

A `moqt` lane with `repair_ms` runs `sub_media --repair` against a publisher that keeps 30 s of history.

Any lane can carry a `label` (the dashboard's name for it; default: its `name`) and a one-line `detail`, such as
what runs and which hop is the long one. The dashboard's run line shows the source, the monitor's optional
`path` (default: the sender to the receiver at a lane's `rtt_ms`), and the package versions `deploy` found on
each host. Chart PNGs carry the labels and the run line.

A `relay` listener that goes 30 s without media, or with every packet late at its largest buffer, stops and
subscribes again, as a player re-syncs. A track that ends and comes back, such as a daily publisher restart,
is picked up that way; the seconds in between are scored.

## Errored seconds

A view is one lane at one buffer D. A second of a view is errored when, in that second, it has:

- no data, or no report while the lane was running (down);
- a continuity error (a lost TS packet);
- a lost object or a missing group (relay lanes);
- an output gap of 200 ms or more (tap lanes);
- a late packet or a break at D.

On a relay lane, a receiver that exits is down until its next report, however soon that comes. While it keeps
running, a report up to 3 s after the last one covers the seconds between them.

Availability is 1 − errored seconds ÷ observed seconds. Nines is −log10 of the errored fraction. With no
errored second in n seconds, the dashboard shows the 95 % confidence bound log10(n / 3) instead (the rule of
three): claiming five nines with no errored second takes about 300,000 s, or 3.5 days.

Every delivery outage counts, short or planned. `moqbench monitor event` records why one happened:

- **A source event** when there was nothing to deliver, for example a publisher restart the relay lane saw as an
  outage. Its seconds are left out of availability and counted as source.
- **A planned event** (`--planned`) when you interrupted what is being measured, for example a relay restarted
  for an upgrade. Viewers lost the stream, so it stays in availability. Each window that holds one also shows
  availability *without planned restarts*: use that figure to compare protocols.
- No event for anything else that breaks.

Seconds in both a source and a planned event are source.

## Hosts

The receiver needs a Python with aiomoqt (`python`) and, for SRT lanes, `srt-live-transmit` (`srt`). The sender
needs the same for its lanes, plus whatever `source` runs. `deploy` copies the scripts under `dir`, installs one
systemd unit per process (`moqmon-<monitor>-rx-*` and `-tx-*`), restarts only the units whose scripts changed,
and opens the lanes' UDP ports where ufw is active. `cpus` pins every sender unit to those CPUs.
On the receiver, a `moqt` lane's unit (sub_media, playout and tap) has `CPUWeight=300`, other lanes the default
100, and the rollup and dashboard units 10, so a busy receiver starves the rollup before any lane.

Per lane, the receiver keeps `lanes/<lane>/data/<date>.jsonl` (sub_media rows, older days gzipped) and
`lanes/<lane>/tap/<start>/` (tap and playout files per start). `rollup.py` scores them every 30 s into
`www/data/`, keeps the last 5 minutes per lane in `www/data/live.json` (every 5 s, `--live`) for the
dashboard's live section, and keeps its state in `state/`.
A lane silent for 10 s is marked down (or no data) up to the edge; those marks stay provisional for 15 minutes,
and rows that arrive within them (the rollup was behind, not the lane) clear them.

The dashboard listens on 127.0.0.1 only. `moqbench monitor tunnel <spec>` prints the ssh command that forwards it.
