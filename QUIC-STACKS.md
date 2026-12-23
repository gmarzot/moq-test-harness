# Grading QUIC stacks for MoQT

How to compare QUIC implementations on what a MoQT relay asks of them, rather than on bulk transfer. This file is the
specification: the workloads, the network rules, what is measured and how a stack is graded. It holds no results.

A relay sends small objects to many viewers, opens a new stream for every group, accepts and drops sessions all the
time, and must deliver each object within a latency budget. One bulk stream on one connection measures none of that,
and a stack can be fastest there and still be a poor relay transport. Bulk transfer stays here as a reference row.

## The grade

**Viewers per core inside the latency budget.** The largest number of viewers a server sustains under the MoQT-shaped
load below, while every viewer's per-object delay stays inside the budget, divided by the server host's CPU in cores
at that load.

- **Budget:** no viewer's object arrives 500 ms or more after its due time, or is still missing by then, the
  harness's relay bound, from the viewer's request on, joins included. The delay runs from the object's due time to
  its arrival, the path's one-way delay included, as a player sees it; each run records the path's one-way delay
  beside its figures. A viewer that gets one is late, and a step with any late viewer fails (`late_500`). The second
  figure, at 200 ms, is the highest step with no viewer late by 200 ms (`late_200`). p50, p90, p95 and max are
  reported at every load step; they are not the pass rule.
- **Sustained:** the load is held 60 s at the step that is graded, with nothing lost and no viewer failing.
- **Order of grades:** a stack that fails a run (lost objects, closed connections, a crash) is listed as failed at
  that load, whatever its cost. Among stacks that hold the budget, fewer cores per viewer is better; where two are
  within the run-to-run spread, the lower p90 delay wins.

The workloads W1 to W7 explain a grade: which part of the load limits a stack, and why. They are not added up.

## The MoQT-shaped load

One server (the stack under test, as a relay would run it), one or more client hosts.

| Parameter | Default | Why |
|---|---|---|
| Video per viewer | 1 track, 2 Mb/s, 30 objects a second, a new unidirectional stream every 1 s (one group) | a relay's main cost: one stream per group per viewer |
| Audio per viewer | 1 track, 64 kb/s, 50 objects a second, 10 objects per group | many small objects, a stream every 200 ms |
| Object | an 8-byte object id, an 8-byte send timestamp, then payload to the object's size | delay measured per object, same framing for every stack |
| Joins and leaves | 2 % of viewers replaced every 10 s: close, then a new connection and handshake | session churn under load, as on a live relay |
| Fanout | every viewer gets the same object sequence from the server | the relay pattern; no per-viewer content |
| Steps | viewers raised in steps of 10 % until the budget is missed, the step below held 60 s; a step's viewers connect evenly over its first 5 s | finds the sustained level, not a burst |

A stack's driver may fan out however the stack is meant to be used (one write per viewer, a batch API, a thread per
core), and says which in its output.

## Workloads that explain a grade

Each at fixed offered loads below saturation, then at saturation. Run only those that bear on the question at hand.

| Id | Workload | Figure |
|---|---|---|
| W1 | Bulk: 1 connection, 1 stream (reference) | Gb/s per core with one core full; cores per Gb/s at 1 Gb/s |
| W2 | Stream churn: a new stream per group, 1 to 50 a second per track, many tracks per connection | streams a second per core at a fixed byte rate |
| W3 | Concurrent streams: 10, 100 and 1,000 open at once on one connection | cores per Gb/s against stream count; per-stream delay under loss |
| W4 | Fanout alone: one object sequence to 10, 100, 1,000 and 3,000 connections at 2 Mb/s | cores per 1,000 viewers; object delay p50, p90 and max across viewers |
| W5 | Session churn: new connections a second (full handshake, resumed, 0-RTT), one small fetch, close, beside a held audience; an audience that connects all at once (`--ramp-s 0`) | handshakes a second per core; time to first byte p50 and p99 |
| W6 | Many cores: the grade load on 1, 2, 4 and 8 server cores, with the stack's own threading or a process per core | efficiency at N cores against one core |
| W7 | Bottleneck: W2 and W4 through 1 Gb/s with one round trip and 1 s of buffer, random and bursty loss | object delay p50, p90 and max including repair and head-of-line blocking, beside the router's queue delay |

## Network rules

- **Nothing that emulates the network runs on a measured host.** Delay, rate, buffer and loss live on a router node
  (`moqbench router`, RUNBOOK.md section 4). netem on a sender's egress costs the sender CPU per packet batch, and on
  a receiver's ingress (through an IFB) costs its softirq per packet; either changes the ranking it is meant to
  measure.
- **The router must not be the limit.** `moqbench router capacity` before a series; its CPU and drops are recorded
  with every run, and a run where it was busy is marked and set aside.
- **The bottleneck queue is explicit:** a shaper into a FIFO or named AQM of stated depth, never netem's default
  1,000-packet queue.
- **Characterise the path before each series** (calibration, offloads on both ends recorded), and keep MTU 1500 on
  every interface. Jumbo frames flatter every result.
- **One datagram size for all.** Set each stack's maximum UDP payload to the same value (1,452 bytes on a 1500 path)
  or record what each reached. Path-MTU discovery left at a default can hold one stack at 1,252 bytes while another
  sends 1,452, about 16 % more packets for the same data.

## Measurement

- **CPU:** the server host's CPU as wall time less idle time (`/proc/stat`), which counts interrupt and softirq work
  the busy columns miss, and the server process's own CPU beside it. Per Gb/s, per 1,000 viewers, per 1,000 streams
  and per handshake.
- **Idle cost:** CPU with the audience connected and no data flowing, reported with every grade. A stack that polls
  in a loop while waiting looks expensive at low load and cheap at saturation; this figure tells the two apart.
- **Object delay:** receive time minus the send timestamp in the object (its due time), per viewer, the path's
  one-way delay included. Clocks synchronised on every host (chrony, offset under 0.1 ms recorded before and after
  each run), or the client and server on one host's clock where the topology allows.
- **Datagram sizes:** from the server's capture or the stack's own report, as the contribution lab does
  (`packets` in `summary.json`).
- **Runs:** two rounds per point, interleaved across stacks so a change on the host lands on all of them; a third
  where two disagree by more than 10 %. State the number of runs with every figure. Compare CPU only within one set of
  hosts: the same binaries read noticeably differently on VMs of different sizes.

## Drivers

A driver per stack, server and client, speaking one minimal protocol so that the workload and the client side are
the same shape for every stack. A stack's own perf tool measures that tool as much as the stack.

The protocol in full, with the transport settings every driver applies, is `stacks/quic/PROTOCOL.md`; the drivers
are in `stacks/quic/<stack>/`, each with its build script and README.

- **Protocol:** QUIC, ALPN `moq-stack-bench`. The client opens a bidirectional control stream and sends one line of
  JSON: the tracks it wants and their shape. The server then opens one unidirectional stream per group per track and
  writes objects (id, send timestamp, payload) to it, ending the stream with FIN after the group's last object.
- **Command line:** `server --port P --cert C --key K --cores N --cc NAME --max-udp-payload B` and
  `client HOST P --viewers V --request JSON --seconds S --ramp-s T --join-rate R --out FILE`.
- **Output:** one JSON line per second per client process (viewers, objects, streams, handshakes, per-object delay
  percentiles, late viewers, errors) and a summary at the end; the server prints its CPU and the fanout method it
  used.
- **Validation:** before a driver's figures count, its W1 result must be within 5 % of the stack's own perf tool on
  the same path, and the driver's code is reviewed against the stack's documented API by someone who did not write it.
  A driver that misuses an API makes a stack look slow.
- **Build:** release builds as each project ships them, OpenSSL 3.5 wherever OpenSSL is linked, and the exact commit
  and flags recorded with every run.

## Results

Results stay out of this repository. Each campaign's figures, raw data and run kits go to a private configuration
repository or notes, with the date, the builds, the hosts and the number of runs.
