# Quinn stack driver

Server and client for the stack driver protocol ([`../PROTOCOL.md`](../PROTOCOL.md)) on
[Quinn](https://github.com/quinn-rs/quinn), for the workloads in [`QUIC-STACKS.md`](../../../QUIC-STACKS.md).

## Build

    ./build.sh        # cargo build --release --locked; prints the binary path

Needs Rust 1.93 or later (`cargo` on `PATH` or in `~/.cargo/bin`). Versions are fixed by `Cargo.toml` and
`Cargo.lock`: quinn 0.11.12, quinn-proto 0.11.19 and quinn-udp 0.5.16 from crates.io, rustls 0.23 with the ring
provider, tokio 1.52. Release profile with thin LTO; no `target-cpu=native`.

## Run

One binary, `target/release/quinn-driver`, with the protocol's command lines as subcommands:

    quinn-driver server --port P [--cert C --key K] [--cc cubic|newreno|bbr] [--max-udp-payload B] [--cores N] [--seconds S]
    quinn-driver client HOST P [--viewers V] [--request JSON | --bulk] [--seconds S] [--ramp-s T]
                       [--join-rate R] [--cc NAME] [--max-udp-payload B] [--out FILE]

- Give `--cert`/`--key` the ECDSA P-256 files shared by all stacks. Without them the server makes a self-signed
  ECDSA P-256 certificate.
- Without `--seconds` either side runs until SIGINT or SIGTERM, then prints its summary.
- Without `--request` or `--bulk` the client sends the two-track media request from PROTOCOL.md.
- `--ramp-s` (default 5) spreads the initial viewers' connects evenly over that many seconds; 0 connects them all
  at once.
- `--cc` defaults to Quinn's default, `cubic`. `bbr` is Quinn's experimental BBR (a BBRv1 port), so compare stacks
  on `cubic` or `newreno`.

Output is one JSON line a second and a summary line, with the keys PROTOCOL.md lists. In the server's summary the
command-line settings sit under `settings` (whose `seconds` is the `--seconds` setting, while the top-level `seconds`
is the elapsed time), and both summaries report the socket buffers under `socket_buffers` (requested, send and
receive as the kernel reports them). The server counts at most one error per connection: a refusal, a lag close, or
any end other than the client's close with code 0. Its `udp_datagrams`, `udp_bytes`, `lost_packets` and
`acks_received` come from Quinn's connection stats. `below_payload` stays 0 unless a peer advertises a smaller
`max_udp_payload_size`, since `min_mtu` holds the payload.

## Fanout: `task-per-viewer`

- One object clock per track shape (name, rate, objects per second, objects per group), started by the first request
  for that shape. It runs on a timerfd registered with tokio's reactor, because tokio's own timer rounds deadlines up
  to whole milliseconds.
- Each object is built once as a `Bytes` (24-byte header and payload) and published on the shape's tokio `broadcast`
  channel. Its send time is its due time, `t0 + i / objects_per_s` from the clock's start, so an object written late
  keeps it. The header carries the track index of the first request for that shape. A viewer that lists the track at
  another index writes its own 24-byte header, followed by the shared payload.
- Each (viewer, track) pair is a task that receives from the channel, opens a stream with `Connection::open_uni` at
  each group boundary, writes every object with `SendStream::write_chunk` (Quinn keeps the shared `Bytes`, no copy)
  and calls `SendStream::finish` after the group's last object. A new viewer's task skips objects until the next
  group boundary.
- Lag is the age of the viewer's oldest object not yet acknowledged, because Quinn does not tell when data goes into
  a packet. For each finished group stream the server keeps the first object's due time with the stream's
  acknowledgement future (`SendStream::stopped`, which completes once all its data is acknowledged). Each track's open
  stream counts as unacknowledged. A task per viewer checks once a second and closes the viewer with application
  error 2 when the lag passes 30 s. So a slow viewer holds at most about 30 s of data on the server. A viewer that
  overflows the channel, which holds 31 s of objects, is closed the same way.

Bulk mode writes one static 1 MiB `Bytes` repeatedly with `write_chunk` on one uni stream, the write size of
quinn's own perf tool.

## Hot path

- Server: `SendStream::write_chunk` per object per viewer, `Connection::open_uni` and `SendStream::finish` per
  group. Each write takes the connection's lock and wakes its driver task. The driver task builds packets and sends
  them with `sendmsg`, using GSO where the kernel has it.
- Client: `Connection::accept_uni`, then `RecvStream::read_chunks` with 32 slots per call, without copying. Objects
  are parsed across chunk boundaries.
- Threading: `--cores 1` runs a current-thread tokio runtime; `--cores N` a multi-thread runtime with N workers.
  Connection driver tasks spread over the workers. Quinn's endpoint is still one driver task on one UDP socket, and it
  receives and routes every incoming datagram. The client runs one worker per CPU it may use (`taskset` counts) and
  spreads viewers over 16 endpoints (UDP sockets), one per viewer below 16.

## Transport settings

- `--max-udp-payload B` sets `initial_mtu` and `min_mtu` to B with MTU discovery off, so every packet uses B from
  the first one and black-hole detection cannot lower it. It also sets `EndpointConfig::max_udp_payload_size`
  (the transport parameter). Default 1452.
- Flow control, both sides: 16 MiB per stream, 64 MiB per connection, 10,000 concurrent uni streams. Send window
  16 MiB of unacknowledged data per connection.
- Socket buffers: 8 MiB requested for send and receive. The kernel caps them at `net.core.wmem_max` and
  `net.core.rmem_max`, and reports double the usable size.
- Stream order: `send_fairness(false)`, so older streams are sent first, with no round-robin.
- Retry is never sent (every `Incoming` is accepted directly). The server sends no NEW_TOKEN frames
  (`ValidationTokenConfig::sent(0)`), and the client stores none (`NoneTokenStore`).
- ACK delay and ACK frequency are left as Quinn ships them (ACK frequency off).
- TLS 1.3 with AES-128-GCM preferred, and the server picks by its own order. The client disables session resumption
  (every join is a full handshake), sends no 0-RTT, and accepts any certificate. It still checks the handshake
  signature.

## Client checks

Each stream must start at a group boundary, carry consecutive ids of one track with that track's payload length, and
end with FIN after the full group. Each failed check, stream reset or unexpected connection loss counts in `errors`.
When a connection ends, groups between the first and last seen of each track that never arrived count in
`missing_groups`, not as errors, so a late or retransmitted group is not a fault.

Every second the client also reports its process CPU, and each viewer's p90 and p95 delay; the largest of these
are `worst_viewer_p90` and `worst_viewer_p95`. The summary's are the largest any connection had over its life. A
connection counts once in `late_500` (`late_200`) when an object arrives 500 ms (200 ms) or more past due or is
found missing that long after its due time, checked every second and when the connection ends; it is not closed for
it. Per track it keeps the lowest object id not yet completed and a window of 4,096 completed ids above it. A
signal ends the run with a line for the partial second.
The client exits with status 1 after any error or if it received nothing.

A viewer whose connection fails reconnects after 1 s. `--join-rate` closes viewers round-robin, the first half a
period in, and replaces each at once with a new connection; a viewer the ramp has not started yet is skipped.

## Known limits

- Linux only (timerfd, `getrusage`).
- The server's receive path is one task on one socket whatever `--cores` says. Several endpoints on one port with
  `SO_REUSEPORT` would spread it; that is not done.
- `objects_written` and `bytes` on the server count data accepted into Quinn's send buffers, not data on the wire.
- The delay histogram has 1 µs steps up to 128 µs, then under 0.8 % relative error. A negative delay (clock offset
  between hosts) is recorded as 0 and counted in the summary's `negative_delays`.
- Object clocks keep running with no viewers: one timer wake per object per track.
- Lag is measured by acknowledgement, so it includes one round trip and the client's ACK delay, and a stream counts
  as unacknowledged until all of it is. With 1 s video groups the lag can read up to a group long.
- Each track's objects pass through one tokio `broadcast` channel. With several worker threads its locks will be
  contended, so measure that (perf) before W6 figures count.
