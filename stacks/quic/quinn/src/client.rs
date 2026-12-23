use std::{
    net::{Ipv4Addr, Ipv6Addr, SocketAddr},
    path::PathBuf,
    sync::{
        atomic::{AtomicBool, AtomicI64, Ordering::Relaxed},
        Arc, Mutex, OnceLock,
    },
    time::{Duration, Instant},
};

use anyhow::{bail, Context, Result};
use bytes::Bytes;
use quinn::{crypto::rustls::QuicClientConfig, ConnectionError, Endpoint, ReadError, RecvStream};
use rustls::{
    client::danger::{HandshakeSignatureValid, ServerCertVerified, ServerCertVerifier},
    pki_types::{CertificateDer, ServerName, UnixTime},
    DigitallySignedStruct, SignatureScheme,
};
use serde_json::{json, Value};
use tokio::{
    sync::{watch, Notify},
    task::JoinSet,
};

use crate::*;

const DEFAULT_REQUEST: &str = r#"{"version": 1, "mode": "media", "tracks": [
  {"name": "video", "rate_bps": 2000000, "objects_per_s": 30, "objects_per_group": 30},
  {"name": "audio", "rate_bps": 64000, "objects_per_s": 50, "objects_per_group": 10}]}"#;

#[derive(clap::Args)]
pub struct Opt {
    host: String,
    port: u16,
    #[arg(long, default_value_t = 1)]
    viewers: usize,
    /// Request JSON (default: the two-track media request of PROTOCOL.md).
    #[arg(long, conflicts_with = "bulk")]
    request: Option<String>,
    #[arg(long)]
    bulk: bool,
    /// Run time (default: until SIGINT or SIGTERM).
    #[arg(long)]
    seconds: Option<u64>,
    /// Seconds over which the initial viewers connect, evenly (0: all at once).
    #[arg(long, default_value_t = 5.0)]
    ramp_s: f64,
    /// Viewers closed and replaced per second.
    #[arg(long, default_value_t = 0.0)]
    join_rate: f64,
    #[arg(long, value_enum, default_value = "cubic")]
    cc: Cc,
    #[arg(long, default_value_t = 1452)]
    max_udp_payload: u16,
    #[arg(long)]
    out: Option<PathBuf>,
}

struct Ctx {
    addr: SocketAddr,
    cfg: quinn::ClientConfig,
    line: Vec<u8>,
    bulk: bool,
    /// Per track: (objects per group, payload bytes).
    tracks: Vec<(u64, u32)>,
    /// Per track: objects a second.
    rates: Vec<f64>,
    connected: AtomicI64,
    stack: OnceLock<String>,
    stop: watch::Receiver<bool>,
    /// Viewers whose delays the reporter still collects.
    viewers: Mutex<Vec<Arc<Viewer>>>,
}

/// One connection's group starts, delays and lateness.
struct Viewer {
    /// Per track: the first object id of each group stream seen.
    groups: Mutex<Vec<Vec<u64>>>,
    state: Mutex<State>,
    done: AtomicBool,
}

#[derive(Default)]
struct State {
    /// Delays in the current second, and over the connection's life.
    sec: Hist,
    life: Hist,
    fronts: Vec<Frontier>,
    /// When the request was written.
    req_ns: u64,
    /// Counted in late_500, late_200.
    late: (bool, bool),
}

impl State {
    /// Counts the connection late, once per threshold, for a delay in us.
    fn mark(&mut self, us: i64) -> (u64, u64) {
        let new = (!self.late.0 && us >= 500_000, !self.late.1 && us >= 200_000);
        self.late = (self.late.0 || new.0, self.late.1 || new.1);
        (u64::from(new.0), u64::from(new.1))
    }

    /// Counts the connection late for an object not yet received, from its due time. Before a
    /// track's first object the deadline is the request time plus one group.
    fn overdue(&mut self, now: u64, ctx: &Ctx) -> (u64, u64) {
        let mut age = i64::MIN;
        for (f, (&(per_group, _), &rate)) in
            self.fronts.iter().zip(ctx.tracks.iter().zip(&ctx.rates))
        {
            let due = if f.started {
                f.ref_ns as f64 + (f.next as f64 - f.ref_id as f64) * 1e9 / rate
            } else {
                self.req_ns as f64 + per_group as f64 * 1e9 / rate
            };
            age = age.max(((now as f64 - due) / 1000.0) as i64);
        }
        self.mark(age)
    }
}

/// Completed ids kept above a frontier. A gap this wide is already late at up to 8192 objects a
/// second.
const WINDOW: u64 = 4096;

/// One track of a connection: the lowest object id not yet completed, and completions above it.
struct Frontier {
    started: bool,
    next: u64,
    /// First object completed, and its send time: due times follow from them.
    ref_id: u64,
    ref_ns: u64,
    /// By id % WINDOW.
    done: [u64; (WINDOW / 64) as usize],
}

impl Default for Frontier {
    fn default() -> Self {
        Self {
            started: false,
            next: 0,
            ref_id: 0,
            ref_ns: 0,
            done: [0; (WINDOW / 64) as usize],
        }
    }
}

impl Frontier {
    fn complete(&mut self, id: u64, send_ns: u64) {
        if !self.started {
            (self.started, self.next, self.ref_id, self.ref_ns) = (true, id, id, send_ns);
        }
        // Beyond the window the frontier stays where it is, stalled.
        if id < self.next || id - self.next >= WINDOW {
            return;
        }
        let bit = |id: u64| ((id % WINDOW / 64) as usize, 1u64 << (id % 64));
        let (w, b) = bit(id);
        self.done[w] |= b;
        loop {
            let (w, b) = bit(self.next);
            if self.done[w] & b == 0 {
                break;
            }
            self.done[w] &= !b;
            self.next += 1;
        }
    }
}

impl Viewer {
    fn new(tracks: usize) -> Self {
        Self {
            groups: Mutex::new(vec![Vec::new(); tracks]),
            state: Mutex::new(State {
                fronts: std::iter::repeat_with(Frontier::default)
                    .take(tracks)
                    .collect(),
                req_ns: now_ns(),
                ..Default::default()
            }),
            done: AtomicBool::new(false),
        }
    }

    /// Groups between the first and last seen of each track that never arrived.
    fn missing_groups(&self, tracks: &[(u64, u32)]) -> u64 {
        let mut groups = self.groups.lock().unwrap();
        groups
            .iter_mut()
            .zip(tracks)
            .map(|(starts, &(per_group, _))| {
                starts.sort_unstable();
                starts.dedup();
                match (starts.first(), starts.last()) {
                    (Some(a), Some(b)) => (b - a) / per_group + 1 - starts.len() as u64,
                    _ => 0,
                }
            })
            .sum()
    }
}

/// Returns false when the run saw an error or received nothing.
pub fn run(opt: Opt) -> Result<bool> {
    // Honours the CPU affinity mask (taskset).
    let threads = std::thread::available_parallelism().map_or(1, |n| n.get());
    let mut rt = if threads == 1 {
        tokio::runtime::Builder::new_current_thread()
    } else {
        let mut b = tokio::runtime::Builder::new_multi_thread();
        b.worker_threads(threads);
        b
    };
    rt.enable_all().build()?.block_on(main(opt))
}

async fn main(opt: Opt) -> Result<bool> {
    let text = match (&opt.request, opt.bulk) {
        (_, true) => r#"{"version": 1, "mode": "bulk"}"#,
        (Some(r), _) => r.as_str(),
        (None, _) => DEFAULT_REQUEST,
    };
    let value: Value = serde_json::from_str(text).context("request is not JSON")?;
    let req: Request = serde_json::from_value(value.clone())?;
    if let Err(e) = req.validate() {
        eprintln!("request is not servable ({e:#}); sending it as given");
    }
    let addr = tokio::net::lookup_host((opt.host.as_str(), opt.port))
        .await?
        .next()
        .context("host has no address")?;
    let viewers = opt.viewers.max(1);
    if !(0.0..=3600.0).contains(&opt.ramp_s) {
        bail!("--ramp-s must be 0 to 3600");
    }

    // Viewers spread over 16 UDP sockets, one per viewer below 16.
    let local = match addr {
        SocketAddr::V4(_) => SocketAddr::from((Ipv4Addr::UNSPECIFIED, 0)),
        SocketAddr::V6(_) => SocketAddr::from((Ipv6Addr::UNSPECIFIED, 0)),
    };
    let mut buffers = (0, 0);
    let eps = (0..viewers.min(16))
        .map(|_| {
            let (socket, send, recv) = bind(local)?;
            buffers = (send, recv);
            let cfg = endpoint_config(opt.max_udp_payload)?;
            Ok(Endpoint::new(
                cfg,
                None,
                socket,
                Arc::new(quinn::TokioRuntime),
            )?)
        })
        .collect::<Result<Vec<_>>>()?;

    let (stop_tx, stop) = watch::channel(false);
    let ctx = Arc::new(Ctx {
        addr,
        cfg: client_config(opt.cc, opt.max_udp_payload)?,
        line: format!("{}\n", serde_json::to_string(&value)?).into_bytes(),
        bulk: req.bulk(),
        tracks: req
            .tracks
            .iter()
            .map(|t| (t.objects_per_group.max(1), t.payload()))
            .collect(),
        rates: req.tracks.iter().map(|t| t.objects_per_s).collect(),
        connected: AtomicI64::new(0),
        stack: OnceLock::new(),
        stop,
        viewers: Mutex::default(),
    });

    let leaves: Arc<Vec<Notify>> = Arc::new((0..viewers).map(|_| Notify::new()).collect());
    let start = Instant::now();
    let ramp = Duration::from_secs_f64(opt.ramp_s);
    // When initial viewer i connects.
    let joins_at = move |i: usize| start + ramp.mul_f64(i as f64 / viewers as f64);
    let mut slots = JoinSet::new();
    for i in 0..viewers {
        slots.spawn(slot(
            eps[i % eps.len()].clone(),
            ctx.clone(),
            leaves.clone(),
            i,
            joins_at(i),
        ));
    }
    if opt.join_rate > 0.0 {
        let leaves = leaves.clone();
        let period = Duration::from_secs_f64(1.0 / opt.join_rate);
        tokio::spawn(async move {
            // Half a period in, as in the picoquic client: no replacement falls on a run's end.
            let mut tick = tokio::time::interval_at((Instant::now() + period / 2).into(), period);
            tick.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Delay);
            for k in 0.. {
                tick.tick().await;
                let i = k % leaves.len();
                // A slot not yet started has no viewer to replace.
                if Instant::now() >= joins_at(i) {
                    leaves[i].notify_one();
                }
            }
        });
    }

    let mut out = Out::open(opt.out.as_deref())?;
    let mut tick = tokio::time::interval_at(
        (start + Duration::from_secs(1)).into(),
        Duration::from_secs(1),
    );
    let stopped = signalled();
    tokio::pin!(stopped);
    let (mut total, mut t, mut last_cpu, mut worst_run) = (Counts::default(), 0u64, cpu(), (0, 0));
    loop {
        // A signal ends the run with a line for the partial second.
        let last = tokio::select! {
            _ = tick.tick() => Some(t + 1) == opt.seconds,
            _ = &mut stopped => true,
        };
        t += 1;
        let mut c = take();
        let worst = collect(&ctx, &mut c, &mut worst_run, false);
        let now_cpu = cpu();
        let used = (now_cpu.0 - last_cpu.0, now_cpu.1 - last_cpu.1);
        out.line(&line(&ctx, viewers, &c, used, worst, json!({"t": t})));
        total.add(&c);
        last_cpu = now_cpu;
        if last {
            break;
        }
    }

    let _ = stop_tx.send(true);
    for ep in &eps {
        ep.close(0u32.into(), b"done");
    }
    let _ = tokio::time::timeout(Duration::from_secs(2), async {
        while slots.join_next().await.is_some() {}
    })
    .await;
    // Only the missing groups and late viewers of connections closed at the end count after the
    // last line.
    let mut tail = take();
    total.missing_groups += tail.missing_groups;
    total.late_500 += tail.late_500;
    total.late_200 += tail.late_200;
    collect(&ctx, &mut tail, &mut worst_run, true);

    let server_stack = ctx.stack.get().cloned().unwrap_or_default();
    let head = json!({"summary": true, "stack": "quinn", "server_stack": server_stack,
                      "seconds": round3(start.elapsed().as_secs_f64())});
    let mut summary = line(&ctx, viewers, &total, cpu(), worst_run, head);
    summary["socket_buffers"] = socket_buffers(buffers.0, buffers.1);
    if !ctx.bulk {
        summary["worst_viewer_p90"] = (worst_run.0 as f64 / 1000.0).into();
        summary["worst_viewer_p95"] = (worst_run.1 as f64 / 1000.0).into();
        summary["missing_groups"] = total.missing_groups.into();
        summary["negative_delays"] = total.negative_delays.into();
    }
    out.line(&summary);
    for ep in &eps {
        let _ = tokio::time::timeout(Duration::from_millis(500), ep.wait_idle()).await;
    }
    let received = if ctx.bulk { total.bytes } else { total.objects };
    Ok(total.errors == 0 && received > 0)
}

/// Merges each viewer's delays of the second into `c` and returns the worst viewer p90 and p95 of
/// the second. Viewers that ended (all of them when `all`) leave the list and count in `worst_run`.
fn collect(ctx: &Ctx, c: &mut Counts, worst_run: &mut (u64, u64), all: bool) -> (u64, u64) {
    let mut worst = (0, 0);
    let now = now_ns();
    ctx.viewers.lock().unwrap().retain(|v| {
        let mut d = v.state.lock().unwrap();
        if !d.sec.is_empty() {
            worst.0 = worst.0.max(d.sec.quantile(0.9));
            worst.1 = worst.1.max(d.sec.quantile(0.95));
            c.delay.merge(&d.sec);
            d.sec = Hist::default();
        }
        let keep = !all && !v.done.load(Relaxed);
        if keep {
            let late = d.overdue(now, ctx);
            c.late_500 += late.0;
            c.late_200 += late.1;
        } else if !d.life.is_empty() {
            worst_run.0 = worst_run.0.max(d.life.quantile(0.9));
            worst_run.1 = worst_run.1.max(d.life.quantile(0.95));
        }
        keep
    });
    worst
}

fn line(
    ctx: &Ctx,
    viewers: usize,
    c: &Counts,
    cpu: (f64, f64),
    worst: (u64, u64),
    mut v: Value,
) -> Value {
    v["viewers"] = viewers.into();
    if v.get("summary").is_none() {
        v["connected"] = ctx.connected.load(Relaxed).into();
    }
    if !ctx.bulk {
        v["objects"] = c.objects.into();
    }
    v["bytes"] = c.bytes.into();
    if !ctx.bulk {
        v["streams"] = c.streams.into();
    }
    v["handshakes"] = c.handshakes.into();
    v["closed"] = c.closed.into();
    v["errors"] = c.errors.into();
    v["cpu_user_s"] = round3(cpu.0).into();
    v["cpu_sys_s"] = round3(cpu.1).into();
    if !ctx.bulk {
        v["late_500"] = c.late_500.into();
        v["late_200"] = c.late_200.into();
        v["delay_ms"] = c.delay.json(worst);
    }
    v
}

/// Keeps one viewer connected from `at`: reconnects after a churn leave, or after 1 s on an error.
async fn slot(ep: Endpoint, ctx: Arc<Ctx>, leaves: Arc<Vec<Notify>>, i: usize, at: Instant) {
    let mut stop = ctx.stop.clone();
    tokio::select! {
        _ = tokio::time::sleep_until(at.into()) => {}
        _ = stop.changed() => return,
    }
    while !*stop.borrow() {
        if let Err(e) = viewer(&ep, &ctx, &leaves[i], &mut stop).await {
            if *stop.borrow() {
                break;
            }
            record(|c| c.errors += 1);
            eprintln!("viewer {i}: {e:#}");
            tokio::select! {
                _ = tokio::time::sleep(Duration::from_secs(1)) => {}
                _ = stop.changed() => {}
            }
        }
    }
}

/// Counts a live connection, and a closed one when dropped.
struct Live<'a>(&'a AtomicI64);

impl<'a> Live<'a> {
    fn new(n: &'a AtomicI64) -> Self {
        n.fetch_add(1, Relaxed);
        Self(n)
    }
}

impl Drop for Live<'_> {
    fn drop(&mut self) {
        self.0.fetch_sub(1, Relaxed);
        record(|c| c.closed += 1);
    }
}

/// When a connection ends: counts its missing groups and lateness, and hands its delays to the
/// reporter.
struct Ended<'a>(&'a Viewer, &'a Ctx);

impl Drop for Ended<'_> {
    fn drop(&mut self) {
        let missing = self.0.missing_groups(&self.1.tracks);
        let late = self.0.state.lock().unwrap().overdue(now_ns(), self.1);
        record(|c| {
            c.missing_groups += missing;
            c.late_500 += late.0;
            c.late_200 += late.1;
        });
        self.0.done.store(true, Relaxed);
    }
}

async fn viewer(
    ep: &Endpoint,
    ctx: &Arc<Ctx>,
    leave: &Notify,
    stop: &mut watch::Receiver<bool>,
) -> Result<()> {
    let conn = ep
        .connect_with(ctx.cfg.clone(), ctx.addr, "localhost")?
        .await?;
    record(|c| c.handshakes += 1);
    let _live = Live::new(&ctx.connected);
    let (mut send, mut recv) = conn.open_bi().await?;
    let v = Arc::new(Viewer::new(ctx.tracks.len()));
    ctx.viewers.lock().unwrap().push(v.clone());
    let _ended = Ended(&v, ctx);
    send.write_all(&ctx.line).await?;
    let answer: Value = serde_json::from_slice(&read_line(&mut recv).await?)?;
    if answer["ok"] != true {
        bail!("server refused the request: {}", answer["error"]);
    }
    let _ = send.finish();
    ctx.stack
        .get_or_init(|| answer["stack"].as_str().unwrap_or_default().to_string());

    let accept = async {
        loop {
            match conn.accept_uni().await {
                Ok(s) => {
                    tokio::spawn(read_stream(s, ctx.clone(), v.clone()));
                }
                Err(e) => return e,
            }
        }
    };
    tokio::select! {
        _ = leave.notified() => {
            conn.close(0u32.into(), b"leave");
            Ok(())
        }
        _ = stop.changed() => Ok(()),
        e = accept => match e {
            ConnectionError::LocallyClosed if *stop.borrow() => Ok(()),
            e => Err(e.into()),
        },
    }
}

async fn read_stream(mut s: RecvStream, ctx: Arc<Ctx>, v: Arc<Viewer>) {
    let mut bufs: [Bytes; 32] = Default::default();
    let mut p = Parser::default();
    let mut delays = Vec::new();
    loop {
        let n = match s.read_chunks(&mut bufs).await {
            Ok(Some(n)) => n,
            Ok(None) => {
                let bad = !ctx.bulk && !p.complete(&ctx);
                return record(|c| {
                    c.streams += 1;
                    c.errors += u64::from(bad);
                });
            }
            // Counted by the viewer task.
            Err(ReadError::ConnectionLost(_)) => return,
            Err(e) => {
                eprintln!("stream {}: {e}", s.id());
                return record(|c| c.errors += 1);
            }
        };
        let bytes: usize = bufs[..n].iter().map(|b| b.len()).sum();
        if ctx.bulk {
            record(|c| c.bytes += bytes as u64);
            continue;
        }
        let ok = bufs[..n].iter().all(|b| p.feed(b, &ctx, &v, &mut delays));
        let negative = std::mem::take(&mut p.negative);
        let mut late = (0, 0);
        {
            let mut d = v.state.lock().unwrap();
            for &(track, id, send_ns, us) in &delays {
                d.sec.record(us);
                d.life.record(us);
                d.fronts[track].complete(id, send_ns);
                let new = d.mark(us as i64);
                late = (late.0 + new.0, late.1 + new.1);
            }
        }
        record(|c| {
            c.bytes += bytes as u64;
            c.objects += delays.len() as u64;
            c.negative_delays += negative;
            c.errors += u64::from(!ok);
            c.late_500 += late.0;
            c.late_200 += late.1;
        });
        delays.clear();
        if !ok {
            eprintln!("stream {}: malformed object", s.id());
            return;
        }
    }
}

/// Splits a group stream into objects and checks ids, track and length.
#[derive(Default)]
struct Parser {
    hdr: [u8; 24],
    have: usize,
    left: u64,
    track: usize,
    id: u64,
    send_ns: u64,
    count: u64,
    started: bool,
    /// Objects received before their send time (clocks apart), recorded as 0.
    negative: u64,
}

impl Parser {
    /// Returns false on a framing error.
    /// Pushes (track, id, send time, delay in us) for each object completed.
    fn feed(
        &mut self,
        mut b: &[u8],
        ctx: &Ctx,
        v: &Viewer,
        delays: &mut Vec<(usize, u64, u64, u64)>,
    ) -> bool {
        while !b.is_empty() {
            if self.have < 24 {
                let k = (24 - self.have).min(b.len());
                self.hdr[self.have..self.have + k].copy_from_slice(&b[..k]);
                self.have += k;
                b = &b[k..];
                if self.have < 24 {
                    break;
                }
                if !self.header(ctx, v) {
                    return false;
                }
            } else {
                let k = self.left.min(b.len() as u64);
                self.left -= k;
                b = &b[k as usize..];
            }
            if self.left == 0 {
                let now = now_ns();
                self.negative += u64::from(now < self.send_ns);
                let us = now.saturating_sub(self.send_ns) / 1000;
                delays.push((self.track, self.id, self.send_ns, us));
                self.have = 0;
                self.count += 1;
            }
        }
        true
    }

    fn header(&mut self, ctx: &Ctx, v: &Viewer) -> bool {
        let field =
            |r: std::ops::Range<usize>| self.hdr[r].iter().fold(0u64, |a, &b| a << 8 | b as u64);
        let (id, send_ns, len, track) = (
            field(0..8),
            field(8..16),
            field(16..20),
            field(20..22) as usize,
        );
        let Some(&(per_group, payload)) = ctx.tracks.get(track) else {
            return false;
        };
        if len != payload as u64 || field(22..24) != 0 {
            return false;
        }
        if !self.started {
            if id % per_group != 0 {
                return false;
            }
            v.groups.lock().unwrap()[track].push(id);
            self.started = true;
            self.track = track;
        } else if track != self.track || id != self.id + 1 {
            return false;
        }
        (self.id, self.send_ns, self.left) = (id, send_ns, len);
        true
    }

    /// At FIN: whole objects only, and the full group.
    fn complete(&self, ctx: &Ctx) -> bool {
        self.have == 0 && self.started && self.count == ctx.tracks[self.track].0
    }
}

fn client_config(cc: Cc, mtu: u16) -> Result<quinn::ClientConfig> {
    let provider = provider();
    let mut tls = rustls::ClientConfig::builder_with_provider(provider.clone())
        .with_protocol_versions(&[&rustls::version::TLS13])?
        .dangerous()
        .with_custom_certificate_verifier(Arc::new(NoVerify(provider)))
        .with_no_client_auth();
    tls.alpn_protocols = vec![ALPN.to_vec()];
    // Every connection makes a full handshake.
    tls.resumption = rustls::client::Resumption::disabled();
    let mut cfg = quinn::ClientConfig::new(Arc::new(QuicClientConfig::try_from(tls)?));
    cfg.transport_config(transport(cc, mtu));
    cfg.token_store(Arc::new(quinn::NoneTokenStore));
    Ok(cfg)
}

/// Accepts any certificate; still checks the handshake signature.
#[derive(Debug)]
struct NoVerify(Arc<rustls::crypto::CryptoProvider>);

impl ServerCertVerifier for NoVerify {
    fn verify_server_cert(
        &self,
        _: &CertificateDer<'_>,
        _: &[CertificateDer<'_>],
        _: &ServerName<'_>,
        _: &[u8],
        _: UnixTime,
    ) -> Result<ServerCertVerified, rustls::Error> {
        Ok(ServerCertVerified::assertion())
    }

    fn verify_tls12_signature(
        &self,
        msg: &[u8],
        cert: &CertificateDer<'_>,
        dss: &DigitallySignedStruct,
    ) -> Result<HandshakeSignatureValid, rustls::Error> {
        rustls::crypto::verify_tls12_signature(
            msg,
            cert,
            dss,
            &self.0.signature_verification_algorithms,
        )
    }

    fn verify_tls13_signature(
        &self,
        msg: &[u8],
        cert: &CertificateDer<'_>,
        dss: &DigitallySignedStruct,
    ) -> Result<HandshakeSignatureValid, rustls::Error> {
        rustls::crypto::verify_tls13_signature(
            msg,
            cert,
            dss,
            &self.0.signature_verification_algorithms,
        )
    }

    fn supported_verify_schemes(&self) -> Vec<SignatureScheme> {
        self.0.signature_verification_algorithms.supported_schemes()
    }
}
