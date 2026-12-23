# picoquic driver

Server and client for [`../PROTOCOL.md`](../PROTOCOL.md) on picoquic's C API, with picoquic built the way
aiopquic builds it.

## Build

```
OPENSSL_ROOT_DIR=/path/to/openssl-3.5 ./build.sh
OPENSSL_ROOT_DIR=/path/to/openssl-3.5 AIOPQUIC_DIR=/path/to/aiopquic ./build.sh
```

- picoquic and picotls at the commits pinned by aiopquic's submodules. Without `AIOPQUIC_DIR`, aiopquic is fetched
  from GitHub at `AIOPQUIC_REF` (default in `build.sh`) for the pins and patches; picoquic and picotls come from
  GitHub, or from the aiopquic checkout's submodules when they hold the commits.
- aiopquic's `patches/*.patch` applied to picoquic in name order.
- aiopquic's default flags: `-O3 -DNDEBUG -march=native -flto -fno-plt`, `DISABLE_DEBUG_PRINTF`, Fusion AES-GCM on
  x86_64 (`WITH_FUSION` in picotls, `PTLS_WITH_FUSION` in picoquic). The driver is compiled with the same flags.
- OpenSSL from `OPENSSL_ROOT_DIR`, found at run time through the binary's rpath.

Output in `build/bin/`: `server`, `client`, `picoquicdemo` (same tree and flags, for validation) and `BUILD-INFO`
(commits, patches, flags, OpenSSL version, compiler; the server reports the same in `version`). To check a build:

```
nm build/bin/server | grep -c ptls_fusion       # non-zero on x86_64
ldd build/bin/server | grep -E 'libssl|libcrypto' # paths under OPENSSL_ROOT_DIR
```

## Run

```
build/bin/server --port 4433 --cert cert.pem --key key.pem [--cc bbr] [--max-udp-payload 1452] [--seconds S]
    [--af-xdp]
build/bin/client 127.0.0.1 4433 --viewers 10 --seconds 30 --join-rate 1 [--ramp-s 5] [--request JSON | --bulk]
    [--out FILE]
```

Use the shared ECDSA P-256 certificate (PROTOCOL.md). Defaults: `--cc bbr` (picoquic's own tools default to it;
the library's built-in default is newreno; picoquic's `bbr` is BBRv3-like, `bbr1` is BBRv1), `--max-udp-payload
1452`, client `--viewers 1`, `--ramp-s 5` and the two-track request from PROTOCOL.md. Without `--seconds`, both
run until SIGINT or SIGTERM.

Both print the JSON lines of PROTOCOL.md. Notes on the values:

- Server `udp_datagrams`, `udp_bytes`, `lost_packets`: picoquic's per-connection counters (datagrams sent, bytes of
  the packets sent, packets declared lost), summed over connections. picoquic does not count ACK frames received, so
  `acks_received` is absent. The summary adds `udp_max_payload_sent` and the command line under `settings`.
- `socket_buffers`: `send` and `recv` are what the kernel reports (`getsockopt`) for a UDP socket that asked for
  `requested` bytes, as picoquic's sockets do; Linux reports twice the size it accepted, capped by
  `net.core.wmem_max` and `rmem_max`.
- `below_payload`: connections whose packet size picoquic had lowered and the driver put back (server: checked
  before every stream write; client: on every receive). The client reports its own side.
- Errors count once per connection. The server counts refused requests, viewers closed for being more than 30 s
  behind, and connections that end other than by the client's close with code 0. The client counts connections
  closed by the peer or the stack, refused requests, reset streams, and objects that break the wire format (wrong
  track index or payload length, a stream that does not start at a group boundary, skips an object, or ends before
  the group's last object); it exits with status 1 on any error or if it received nothing.
- Client `worst_viewer_p90` and `worst_viewer_p95`: per second, the largest p90 and p95 among the viewers' delays
  that second; in the summary, the largest of any viewer over its whole connection. `late_500` and `late_200`: a
  connection counts once, when an object arrives 500 ms (200 ms) or more past due or is found missing that long
  after its due time (checked at each report and when the connection ends); it stays connected. Per track it keeps
  the lowest object id not yet completed and a window of 4,096 completed ids above it. `missing_groups`: per
  connection and track, groups between the first and last seen that never arrived, counted when the connection
  ends.

## Fanout

`fanout` is `per-viewer-active-stream`. One timer drives every track's object clock. When an object falls due, the
server opens a new unidirectional stream for each viewer at a group boundary, and marks each viewer's current group
stream active. picoquic then asks for the bytes when it builds packets for that connection, and the header and
payload are written straight into the packet: nothing is queued or copied per viewer before the stack wants it. A
stream that has caught up goes inactive until the next object.

## Transport settings

As PROTOCOL.md's table, on server and client contexts: initial windows of 16 MiB per stream and 64 MiB per
connection (picoquic keeps the connection window 64 MiB ahead of what was received and grows stream windows as they
are consumed), 10,000 unidirectional streams, FIFO stream order (picoquic's default priority 9), no Retry and no
address-validation tokens (cookie mode 0, half-open Retry threshold lifted), 8 MiB socket buffers requested, ACK
delay and frequency as shipped. The client spreads its viewers over min(16, viewers) worker threads, each with its
own QUIC context, packet loop and UDP socket; the main thread reports. Each worker connects its share of the initial
viewers from its packet loop, viewer i at i * `--ramp-s` / V.

## picoquic APIs on the hot path

- `picoquic_packet_loop_v3`: picoquic's socket loop (UDP GSO, batched receive), one thread. The object clock and the
  client's ramp and churn timers are `picoquic_packet_loop_time_check`: the loop sleeps until the next object
  is due, with no busy loop. A connection made there is sent at once (the loop sends only after its wait).
- `picoquic_mark_active_stream`, `picoquic_callback_prepare_to_send`, `picoquic_provide_stream_data_buffer`: the
  just-in-time send path, which is also what picoquicdemo's perf server uses. FIN is set with the group's last byte.
- `picoquic_get_next_local_stream_id`: a stream per group; marking it active creates it.
- Client: `picoquic_callback_stream_data` and `_stream_fin` deliver each stream in order; objects are parsed across
  frames and an object's delay is taken when its last byte is read.
- Packet size: `picoquic_set_mtu_max` keeps the advertised `max_udp_payload_size` above `--max-udp-payload`, path
  MTU discovery is blocked, and each path's packet size is set to `--max-udp-payload` (or the peer's limit if lower)
  when the handshake completes. picoquic drops a path back to 1252 bytes after a timer-based loss and, with
  discovery off, never raises it again, so the driver puts it back before each stream write (one comparison). There
  is no public setter: it is written through `picoquic_internal.h`, as aiopquic also does.

## AF_XDP send path (`--af-xdp`)

A server option of this driver only. It sets `use_af_xdp` in picoquic's packet loop parameters: picoquic opens an
AF_XDP socket in copy mode on the default route's interface (the driver does not set `dest_if`) and sends through
it, while receiving stays on the UDP socket; each GSO batch becomes one frame per packet. `--af-xdp` also attaches
a pass-through XDP program to that interface's receive path, so an on/off comparison measures both. It needs root,
or CAP_BPF, CAP_NET_ADMIN and CAP_NET_RAW. Without them, or on an interface that refuses it, picoquic sends with
sendmsg as usual.

- The socket takes the first NIC queue it can bind, queue 0 unless another AF_XDP socket holds it; the queue cannot
  be chosen. Its frames go straight to that queue, past the interface's qdisc.
- Datagrams to another interface, to loopback or to a destination without a neighbour entry, and any that meet a
  full TX ring, go by sendmsg without being counted. `tx_method` reports only what opened at start, so check the
  kernel's UDP counters (`nstat` UdpOutDatagrams) against the NIC's packet counters to see what AF_XDP carried.
- The server summary has `af_xdp` under `settings`, and what picoquic reported when its loop started: `tx_method`
  (`AF_XDP copy (GSO as TX batch)` or `sendmsg`) and `tx_method_reason` (interface, queue and XDP mode, or why it
  fell back).

## Validation against picoquicdemo (W1)

Bulk on loopback, the same congestion controller and packet size, each process on its own physical core, runs of the
two tools interleaved:

```
taskset -c 8 build/bin/server --port 4433 --cert C --key K --cc bbr --max-udp-payload 1452 --seconds 25
taskset -c 10 build/bin/client 127.0.0.1 4433 --bulk --seconds 20 --cc bbr --max-udp-payload 1452
    # goodput = summary bytes * 8 / t

taskset -c 8 build/bin/picoquicdemo -c C -k K -p 4434 -G bbr -m 1480 -F server.csv
taskset -c 10 build/bin/picoquicdemo -a perf -G bbr -m 1480 127.0.0.1 4434 "*1:397:N;"
    # N bytes, about 20 s of transfer; read Download_Mbps
```

picoquicdemo writes ticket and token files in its working directory. It reaches the packet size through path MTU
discovery; check `max_mtu_sent` in its `-F` log before comparing.

## Limits

- Single-threaded: `--cores` other than 1 is refused. A process per core is the way to use more.
- One client process uses at most 16 worker threads and sockets; large audiences need several processes.
- Send time in an object header is the object's due time on the server's realtime clock (`t0 + i /
  objects_per_s`), so time lost while the server is late is counted in the delay.
- Streams are served first in, first out; audio and video are not prioritised.
- Bulk mode fills each packet the stack offers; there is no 1 MiB write unit with this API.
- At most 16 track shapes in use at once per server process (a shape no viewer uses is dropped) and 4096 bytes per
  request line.
- Socket buffers larger than the host's `wmem_max` and `rmem_max` are capped by the kernel (`HOST-TUNING.md`).
- New connections make full handshakes (no ticket store); resumption and 0-RTT are not exercised.
