# Stack driver protocol, version 1

Every stack driver in `stacks/quic/<stack>/` implements this, so that the workload and the client side are the same
shape for every QUIC implementation (`QUIC-STACKS.md`). A server of one stack must work with a client of any other.

## Connection

- QUIC version 1, ALPN `moq-stack-bench`. TLS with any certificate; clients do not verify it. No session
  resumption: every connection makes a full handshake.
- Congestion control and maximum UDP payload come from the command line, not from the peer.
- **Transport settings, the same on every stack** (servers and clients), so that server cost does not depend on which
  client stack is used:

  | Setting | Value |
  |---|---|
  | UDP payload | `--max-udp-payload` from the first packet, held for the whole connection: a stack that lowers it after loss must be set back, and connections that ever sent below it are counted |
  | Socket buffers | 8 MiB requested for send and receive; the sizes obtained are reported |
  | Flow control | 16 MiB per stream, 64 MiB per connection, 10,000 concurrent unidirectional streams |
  | Stream order | older streams first (first in, first out); no round-robin between a viewer's streams |
  | ACK delay and ACK frequency | as the stack ships them; ACK frames received are reported where the stack counts them |
  | Retry and address-validation tokens | off |
  | Certificate | the same file for every server (`--cert`, `--key`); ECDSA P-256 |
  | UDP sockets on a client | viewers spread over 16 sockets (source ports), or one per viewer below 16 |

- **Congestion controllers by name:** `bbr` means different algorithms in different stacks (picoquic `bbr` is BBRv3-like
  and `bbr1` BBRv1; Quinn's `bbr` is a BBRv1 port). Compare stacks on `newreno` or `cubic`, or name the algorithm.
- The client opens the first bidirectional stream (the control stream) and writes one request: one line of UTF-8
  JSON ending in `\n`. The server answers on the same stream with one line of JSON ending in `\n`, then sends data.
  The server ends the control stream (FIN) after its answer; data streams carry on.

## Request

```json
{"version": 1, "mode": "media", "tracks": [
  {"name": "video", "rate_bps": 2000000, "objects_per_s": 30, "objects_per_group": 30},
  {"name": "audio", "rate_bps": 64000, "objects_per_s": 50, "objects_per_group": 10}]}
```

or, for bulk transfer (W1):

```json
{"version": 1, "mode": "bulk"}
```

The server ignores keys it does not know. A request the server cannot serve gets `{"ok": false, "error": "..."}`;
the server then waits up to 1 s for it to be acknowledged and closes the connection with application error 1.

## Answer

```json
{"ok": true, "stack": "picoquic", "fanout": "per-viewer-write", "server_time_ns": 1797900000000000000}
```

`fanout` names how the server writes one object to many viewers (`per-viewer-write`, `batch`, or the stack's own
term). `server_time_ns` is the server's CLOCK_REALTIME when it answered.

## Media mode

- The server keeps one object clock per track shape (name, `rate_bps`, `objects_per_s`, `objects_per_group`) for the
  whole process, shared by every viewer asking for that shape: object `i` is due at `t0 + i / objects_per_s` on
  CLOCK_REALTIME, where `t0` is when the clock started. Every viewer gets the same objects with the same ids and send
  times. The track index in an object's header is its position in that viewer's own request.
- A viewer starts at the next group boundary after its request (object id a multiple of `objects_per_group`).
- For each group of each track, the server opens one unidirectional stream to that viewer, writes the group's objects
  to it as they fall due, and ends the stream with FIN after the group's last object.
- An object on the wire is a 24-byte header, then the payload:

  | Bytes | Field |
  |---|---|
  | 0-7 | object id, unsigned, big-endian, counted per track from 0 |
  | 8-15 | send time: the object's due time, CLOCK_REALTIME in ns, unsigned, big-endian |
  | 16-19 | payload length, unsigned, big-endian |
  | 20-21 | track index in the request's `tracks`, unsigned, big-endian |
  | 22-23 | zero |

  The payload is `round(rate_bps / 8 / objects_per_s) - 24` bytes of any value, at least 0.
- The send time is the due time, not the moment of writing, so a server that falls behind shows it as delay. It
  writes late objects in order and never skips them.
- **Lag:** a viewer is behind by the age of its oldest object not yet sent (put into a packet); a stack that cannot
  tell uses its oldest object not yet acknowledged. Checked at least once a second; a viewer more than 30 s behind is
  closed with application error 2. A server never buffers more than that for a viewer.

## Bulk mode

The server opens one unidirectional stream and writes bytes of any value to it as fast as the stack takes them (in
1 MiB writes, or by filling each packet where the stack pulls data), until the client closes the connection. Nothing
is framed.

## Client measurements

- **Object delay:** the client's CLOCK_REALTIME when it has read an object's last byte, less the object's send time.
  Both ends must share a clock (one host) or have it synchronised and the offset recorded.
- **Every second**, one line of JSON on stdout (or `--out FILE`) per client process:

  ```json
  {"t": 12, "viewers": 100, "connected": 100, "objects": 9600, "bytes": 25600000, "streams": 400,
   "handshakes": 2, "closed": 2, "errors": 0, "cpu_user_s": 0.41, "cpu_sys_s": 0.12, "late_500": 0, "late_200": 0,
   "delay_ms": {"p50": 1.2, "p90": 2.0, "p99": 4.1, "max": 9.0, "worst_viewer_p90": 3.3, "worst_viewer_p95": 3.8}}
  ```

  counts are for that second, `worst_viewer_p90` and `worst_viewer_p95` are the largest of the viewers' own p90 and
  p95 that second, `cpu_user_s` and `cpu_sys_s` are the client process's CPU in that second (a busy client must not
  pass for a slow server), `streams` counts streams completed (FIN received), `bytes` counts headers and payload, and
  `delay_ms` covers the objects completed in it (`null` when none were). In bulk mode `objects`, `streams`,
  `late_500`, `late_200` and `delay_ms` are omitted and `bytes` counts payload received. A negative delay (clocks
  apart) is recorded as 0 and counted in the summary's `negative_delays`.
- **Late viewers:** a connection is late once one of its objects is 500 ms or more past its due time: an object
  that arrives that late, or one that has not arrived by then, which counts from its due time. Before a track's first
  object the deadline is the request's send time plus one group of that track (`objects_per_group /
  objects_per_s`), plus the threshold. The client checks for objects not yet arrived at every per-second line and
  when a connection ends (churn, stop). `late_500` counts the connections that became late in that second (the
  grade reads it); `late_200` is the same at 200 ms. A connection counts at most once in each, and a churn
  replacement is a new connection. The client does not close a late connection. The thresholds are fixed and apply
  to the delay as measured, the path's one-way delay included.
- **At the end**, one line with `"summary": true`: `stack` (the client's own), optionally `server_stack` (from the answer), `seconds` (elapsed), the totals, delay percentiles over the
  whole run, `worst_viewer_p90` and `worst_viewer_p95` over the run (the largest any connection had over its life),
  `late_500` and `late_200` over the run (distinct connections), the client's CPU (`cpu_user_s`, `cpu_sys_s`),
  `socket_buffers` (`{"requested": B, "send": B, "recv": B}`, the sizes obtained), and `missing_groups`: groups that never arrived, judged when each connection ends. A late group is not an
  error; only a group still missing at the end is counted, and not as an error. The client exits with status 1 if it
  saw an error or received nothing.

## Command lines

```
server --port P --cert C --key K [--cc NAME] [--max-udp-payload B] [--cores N] [--seconds S]
client HOST P [--viewers V] [--request JSON | --bulk] [--seconds S] [--ramp-s T] [--join-rate R]
       [--cc NAME] [--max-udp-payload B] [--out FILE]
```

- `--cc`: the congestion controller by the stack's own name (`bbr`, `cubic`, ...). Defaults differ between stacks, so
  every run names it.
- `--max-udp-payload`: the largest UDP payload the stack may send, in bytes. Default 1452.
- `--cores`: how many cores the server may use, in whatever way the stack supports; a driver that supports only one
  says so and refuses more.
- `--ramp-s T`: the initial `--viewers` connect evenly over the first T seconds, viewer i at i * T / V. Default 5,
  at most 3600.
  `--ramp-s 0` connects them all at once, the burst of the session-churn workload (W5).
- `--join-rate R`: viewers closed and replaced by new connections per second, spread evenly from half a period in
  (the first at 1 / (2R) seconds); each new one makes a
  full handshake and sends a new request. A replacement that falls on a viewer the ramp has not started yet is
  skipped.
- With no `--seconds`, a server or client runs until SIGINT or SIGTERM.
- A driver may add options specific to its stack, named in its README.
- The server prints one JSON line a second: `t`, `viewers`, `objects_written` (objects handed to the stack in full),
  `streams_opened`, `bytes` (accepted by the stack for sending), `handshakes`, `errors` (refusals, lag closes and
  connections ending other than by the client's close with code 0, one per connection), and its process CPU for that
  second as `cpu_user_s` and `cpu_sys_s`. When it stops it prints a summary with `"summary": true`: `stack`,
  `version` (stack and build), `fanout`, `seconds` (elapsed), the totals, the same CPU keys as totals, `settings` (an object holding its
  command-line settings), `socket_buffers` (as the client's), `below_payload` (connections that ever sent below
  `--max-udp-payload`), and where the stack reports them `udp_datagrams`, `udp_bytes`, `lost_packets` and
  `acks_received`.
