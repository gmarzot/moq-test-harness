//! Quinn driver for the moq-stack-bench protocol (`stacks/quic/PROTOCOL.md`).

mod client;
mod server;

use std::{
    fs::File,
    io::Write,
    net::SocketAddr,
    path::Path,
    sync::{
        atomic::{AtomicUsize, Ordering::Relaxed},
        Arc, Mutex, OnceLock,
    },
    time::{SystemTime, UNIX_EPOCH},
};

use anyhow::{bail, Result};
use clap::{Parser, ValueEnum};
use quinn::{congestion, EndpointConfig, RecvStream, TransportConfig, VarInt};
use rustls::crypto::{ring, CryptoProvider};
use serde::Deserialize;
use serde_json::{json, Value};
use socket2::{Domain, Protocol, Socket, Type};

pub const ALPN: &[u8] = b"moq-stack-bench";
pub const STACK: &str = "quinn";
pub const VERSION: &str = concat!(
    "quinn 0.11.12 (quinn-proto 0.11.18, quinn-udp 0.5.15, rustls 0.23.40 ring); quinn-driver ",
    env!("CARGO_PKG_VERSION"),
    ", release, thin LTO"
);
const SOCKET_BUFFER: usize = 8 << 20;

#[derive(Parser)]
#[command(
    name = "quinn-driver",
    about = "Quinn driver for the moq-stack-bench protocol"
)]
enum Cli {
    /// Serve media or bulk data to clients
    Server(server::Opt),
    /// Connect viewers to a server and measure what they receive
    Client(client::Opt),
}

fn main() -> Result<()> {
    match Cli::parse() {
        Cli::Server(opt) => server::run(opt),
        Cli::Client(opt) => {
            if !client::run(opt)? {
                std::process::exit(1);
            }
            Ok(())
        }
    }
}

#[derive(Clone, Copy, ValueEnum)]
pub enum Cc {
    Cubic,
    Newreno,
    Bbr,
}

impl Cc {
    pub fn name(self) -> &'static str {
        match self {
            Cc::Cubic => "cubic",
            Cc::Newreno => "newreno",
            Cc::Bbr => "bbr",
        }
    }
}

#[derive(Deserialize)]
pub struct Request {
    pub version: u64,
    pub mode: String,
    #[serde(default)]
    pub tracks: Vec<TrackSpec>,
}

#[derive(Deserialize, Clone)]
pub struct TrackSpec {
    pub name: String,
    pub rate_bps: f64,
    pub objects_per_s: f64,
    pub objects_per_group: u64,
}

impl TrackSpec {
    pub fn payload(&self) -> u32 {
        ((self.rate_bps / 8.0 / self.objects_per_s).round() - 24.0).max(0.0) as u32
    }
}

impl Request {
    pub fn bulk(&self) -> bool {
        self.mode == "bulk"
    }

    pub fn validate(&self) -> Result<()> {
        if self.version != 1 {
            bail!("unsupported version {}", self.version);
        }
        match self.mode.as_str() {
            "bulk" => Ok(()),
            "media" => {
                if self.tracks.is_empty() || self.tracks.len() > u16::MAX as usize {
                    bail!("media mode needs 1 to 65535 tracks");
                }
                for t in &self.tracks {
                    let ok = t.objects_per_s > 0.0
                        && t.objects_per_s <= 1e6
                        && t.objects_per_group > 0
                        && t.rate_bps >= 0.0
                        && t.rate_bps / 8.0 / t.objects_per_s < (1u64 << 31) as f64;
                    if !ok {
                        bail!("track {:?} has an unusable shape", t.name);
                    }
                }
                Ok(())
            }
            m => bail!("unknown mode {m:?}"),
        }
    }
}

/// The protocol's transport settings, the same for server and client.
pub fn transport(cc: Cc, mtu: u16) -> Arc<TransportConfig> {
    let mut t = TransportConfig::default();
    // Fixed datagram size from the first packet: no discovery, no black-hole fallback.
    t.initial_mtu(mtu).min_mtu(mtu).mtu_discovery_config(None);
    t.congestion_controller_factory(match cc {
        Cc::Cubic => Arc::new(congestion::CubicConfig::default()),
        Cc::Newreno => Arc::new(congestion::NewRenoConfig::default()),
        Cc::Bbr => Arc::new(congestion::BbrConfig::default()),
    });
    t.stream_receive_window(VarInt::from_u32(16 << 20))
        .receive_window(VarInt::from_u32(64 << 20))
        .max_concurrent_uni_streams(10_000u32.into())
        // Unacknowledged data per connection; the lag check bounds a media viewer at 30 s.
        .send_window(16 << 20)
        // Older streams first, no round-robin.
        .send_fairness(false);
    Arc::new(t)
}

pub fn endpoint_config(mtu: u16) -> Result<EndpointConfig> {
    let mut cfg = EndpointConfig::default();
    cfg.max_udp_payload_size(mtu)?;
    Ok(cfg)
}

/// ring provider with AES-128-GCM preferred, as quinn-perf configures it.
pub fn provider() -> Arc<CryptoProvider> {
    use ring::cipher_suite::*;
    Arc::new(CryptoProvider {
        cipher_suites: vec![
            TLS13_AES_128_GCM_SHA256,
            TLS13_AES_256_GCM_SHA384,
            TLS13_CHACHA20_POLY1305_SHA256,
        ],
        ..ring::default_provider()
    })
}

/// Socket buffer sizes obtained, as the kernel reports them.
pub fn socket_buffers(send: usize, recv: usize) -> Value {
    json!({"requested": SOCKET_BUFFER, "send": send, "recv": recv})
}

/// Binds a UDP socket; returns it with the send and receive buffer sizes obtained.
pub fn bind(addr: SocketAddr) -> Result<(std::net::UdpSocket, usize, usize)> {
    let s = Socket::new(Domain::for_address(addr), Type::DGRAM, Some(Protocol::UDP))?;
    if addr.is_ipv6() {
        s.set_only_v6(false)?;
    }
    // Capped by net.core.{w,r}mem_max.
    let _ = s.set_send_buffer_size(SOCKET_BUFFER);
    let _ = s.set_recv_buffer_size(SOCKET_BUFFER);
    s.bind(&addr.into())?;
    let (send, recv) = (s.send_buffer_size()?, s.recv_buffer_size()?);
    Ok((s.into(), send, recv))
}

/// Reads one `\n`-terminated line (without the `\n`) from a control stream.
pub async fn read_line(recv: &mut RecvStream) -> Result<Vec<u8>> {
    const MAX: usize = 64 << 10;
    let mut line = Vec::new();
    while let Some(chunk) = recv.read_chunk(MAX - line.len(), true).await? {
        if let Some(end) = chunk.bytes.iter().position(|&b| b == b'\n') {
            line.extend_from_slice(&chunk.bytes[..end]);
            return Ok(line);
        }
        line.extend_from_slice(&chunk.bytes);
        if line.len() >= MAX {
            bail!("control line longer than {MAX} bytes");
        }
    }
    bail!("control stream ended before a full line")
}

pub fn now_ns() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap()
        .as_nanos() as u64
}

/// Process CPU as (user, system) seconds.
pub fn cpu() -> (f64, f64) {
    let mut r: libc::rusage = unsafe { std::mem::zeroed() };
    unsafe { libc::getrusage(libc::RUSAGE_SELF, &mut r) };
    let s = |t: libc::timeval| t.tv_sec as f64 + t.tv_usec as f64 / 1e6;
    (s(r.ru_utime), s(r.ru_stime))
}

pub fn round3(x: f64) -> f64 {
    (x * 1000.0).round() / 1000.0
}

pub async fn signalled() {
    let mut term = tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate())
        .expect("SIGTERM handler");
    tokio::select! {
        _ = tokio::signal::ctrl_c() => {}
        _ = term.recv() => {}
    }
}

pub struct Out(Box<dyn Write + Send>);

impl Out {
    pub fn open(path: Option<&Path>) -> Result<Self> {
        Ok(Self(match path {
            Some(p) => Box::new(File::create(p)?),
            None => Box::new(std::io::stdout()),
        }))
    }

    pub fn line(&mut self, v: &Value) {
        let _ = writeln!(self.0, "{v}");
        let _ = self.0.flush();
    }
}

/// Log-linear histogram of microsecond values, under 0.8 % relative error.
#[derive(Default)]
pub struct Hist {
    buckets: Vec<u64>,
    n: u64,
    max: u64,
}

const SUB_BITS: u32 = 7;
const SUB: u64 = 1 << SUB_BITS;

impl Hist {
    fn index(v: u64) -> usize {
        if v < SUB {
            return v as usize;
        }
        let msb = 63 - v.leading_zeros();
        let group = (msb - SUB_BITS + 1) as u64;
        (group * SUB + (v >> (msb - SUB_BITS)) - SUB) as usize
    }

    fn lower(i: usize) -> u64 {
        let i = i as u64;
        if i < SUB {
            i
        } else {
            (i % SUB + SUB) << (i / SUB - 1)
        }
    }

    pub fn is_empty(&self) -> bool {
        self.n == 0
    }

    pub fn record(&mut self, v: u64) {
        let i = Self::index(v);
        if i >= self.buckets.len() {
            self.buckets.resize(i + 1, 0);
        }
        self.buckets[i] += 1;
        self.n += 1;
        self.max = self.max.max(v);
    }

    pub fn merge(&mut self, o: &Hist) {
        if o.buckets.len() > self.buckets.len() {
            self.buckets.resize(o.buckets.len(), 0);
        }
        for (a, b) in self.buckets.iter_mut().zip(&o.buckets) {
            *a += b;
        }
        self.n += o.n;
        self.max = self.max.max(o.max);
    }

    pub fn quantile(&self, q: f64) -> u64 {
        let rank = ((q * self.n as f64).ceil() as u64).max(1);
        let mut seen = 0;
        for (i, &c) in self.buckets.iter().enumerate() {
            seen += c;
            if seen >= rank {
                let (lo, hi) = (Self::lower(i), Self::lower(i + 1));
                return (lo + (hi - lo) / 2).min(self.max);
            }
        }
        self.max
    }

    /// `delay_ms`: p50, p90, p99, max, worst_viewer_p90 and worst_viewer_p95 in ms; null if empty.
    pub fn json(&self, worst_viewer: (u64, u64)) -> Value {
        if self.n == 0 {
            return Value::Null;
        }
        let ms = |us: u64| us as f64 / 1000.0;
        json!({"p50": ms(self.quantile(0.5)), "p90": ms(self.quantile(0.9)),
               "p99": ms(self.quantile(0.99)), "max": ms(self.max),
               "worst_viewer_p90": ms(worst_viewer.0), "worst_viewer_p95": ms(worst_viewer.1)})
    }
}

/// Counters for one interval, kept per thread and merged by the reporter.
#[derive(Default)]
pub struct Counts {
    pub objects: u64,
    pub bytes: u64,
    pub streams: u64,
    pub handshakes: u64,
    pub closed: u64,
    pub errors: u64,
    pub udp_datagrams: u64,
    pub udp_bytes: u64,
    pub lost_packets: u64,
    pub acks_received: u64,
    pub below_payload: u64,
    pub negative_delays: u64,
    pub missing_groups: u64,
    /// Connections whose delay first reached 500 ms, and 200 ms.
    pub late_500: u64,
    pub late_200: u64,
    pub delay: Hist,
}

impl Counts {
    pub fn add(&mut self, o: &Counts) {
        self.objects += o.objects;
        self.bytes += o.bytes;
        self.streams += o.streams;
        self.handshakes += o.handshakes;
        self.closed += o.closed;
        self.errors += o.errors;
        self.udp_datagrams += o.udp_datagrams;
        self.udp_bytes += o.udp_bytes;
        self.lost_packets += o.lost_packets;
        self.acks_received += o.acks_received;
        self.below_payload += o.below_payload;
        self.negative_delays += o.negative_delays;
        self.missing_groups += o.missing_groups;
        self.late_500 += o.late_500;
        self.late_200 += o.late_200;
        self.delay.merge(&o.delay);
    }
}

#[repr(align(128))]
#[derive(Default)]
struct Shard(Mutex<Counts>);

const SHARDS: usize = 64;
static STATS: OnceLock<Vec<Shard>> = OnceLock::new();

fn shards() -> &'static [Shard] {
    STATS.get_or_init(|| (0..SHARDS).map(|_| Shard::default()).collect())
}

thread_local! {
    static SHARD: usize = {
        static NEXT: AtomicUsize = AtomicUsize::new(0);
        NEXT.fetch_add(1, Relaxed) % SHARDS
    };
}

/// Updates this thread's counters.
pub fn record(f: impl FnOnce(&mut Counts)) {
    let i = SHARD.with(|i| *i);
    f(&mut shards()[i].0.lock().unwrap());
}

/// Takes and resets every thread's counters.
pub fn take() -> Counts {
    let mut total = Counts::default();
    for s in shards() {
        total.add(&std::mem::take(&mut *s.0.lock().unwrap()));
    }
    total
}
