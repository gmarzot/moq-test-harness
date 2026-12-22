use std::{
    collections::HashMap,
    future::Future,
    io,
    net::{Ipv4Addr, Ipv6Addr, SocketAddr},
    os::fd::{AsRawFd, FromRawFd, OwnedFd},
    path::PathBuf,
    pin::Pin,
    sync::{
        atomic::{AtomicBool, AtomicI64, AtomicU64, Ordering::Relaxed},
        Arc, Mutex,
    },
    task::{Context as TaskContext, Waker},
    time::{Duration, Instant},
};

use anyhow::{Context, Result};
use bytes::{BufMut, Bytes, BytesMut};
use quinn::{
    crypto::rustls::QuicServerConfig, Connection, ConnectionError, Endpoint, SendStream,
    StoppedError, TransportErrorCode, ValidationTokenConfig, VarInt,
};
use rustls::pki_types::{pem::PemObject, CertificateDer, PrivateKeyDer, PrivatePkcs8KeyDer};
use serde_json::json;
use tokio::{
    io::unix::AsyncFd,
    sync::broadcast::{self, error::RecvError},
};

use crate::*;

/// Each (viewer, track) is a task that takes objects from the track's broadcast channel and
/// writes them to its own stream.
pub const FANOUT: &str = "task-per-viewer";

const MAX_BEHIND_NS: u64 = 30_000_000_000;

#[derive(clap::Args)]
pub struct Opt {
    #[arg(long, default_value_t = 4433)]
    port: u16,
    /// Certificate chain, PEM. A self-signed ECDSA P-256 one is made if omitted.
    #[arg(long, requires = "key")]
    cert: Option<PathBuf>,
    /// Private key, PEM.
    #[arg(long, requires = "cert")]
    key: Option<PathBuf>,
    #[arg(long, value_enum, default_value = "cubic")]
    cc: Cc,
    #[arg(long, default_value_t = 1452)]
    max_udp_payload: u16,
    /// 1: current-thread runtime; N: multi-thread runtime with N workers.
    #[arg(long, default_value_t = 1)]
    cores: usize,
    /// Stop after this many seconds (default: on SIGINT or SIGTERM).
    #[arg(long)]
    seconds: Option<u64>,
}

#[derive(Clone)]
struct Obj {
    id: u64,
    /// Due time, CLOCK_MONOTONIC ns.
    due: u64,
    data: Bytes,
}

/// Track shape: name, rate_bps, objects_per_s, objects_per_group.
type TrackKey = (String, u64, u64, u64);

struct Server {
    /// Per shape: the clock's channel and the track index its headers carry.
    tracks: Mutex<HashMap<TrackKey, (broadcast::Sender<Obj>, u16)>>,
    viewers: AtomicI64,
    max_udp_payload: u16,
}

type Acked = Pin<Box<dyn Future<Output = Result<Option<VarInt>, StoppedError>> + Send + Sync>>;

/// One viewer's objects not yet acknowledged, by stream.
struct Lag {
    /// Due time of the first object of each track's open stream, 0 when none.
    open: Vec<AtomicU64>,
    /// Finished streams not yet fully acknowledged: first object's due time, ack future.
    unacked: Mutex<Vec<(u64, Acked)>>,
}

struct Track {
    /// Index in this viewer's request.
    idx: u16,
    /// Index in the shared objects' headers.
    clock_idx: u16,
    per_group: u64,
}

pub fn run(opt: Opt) -> Result<()> {
    let mut rt = if opt.cores <= 1 {
        tokio::runtime::Builder::new_current_thread()
    } else {
        tokio::runtime::Builder::new_multi_thread()
    };
    if opt.cores > 1 {
        rt.worker_threads(opt.cores);
    }
    rt.enable_all().build()?.block_on(serve(opt))
}

async fn serve(opt: Opt) -> Result<()> {
    let (certs, key) = identity(&opt)?;
    let mut tls = rustls::ServerConfig::builder_with_provider(provider())
        .with_protocol_versions(&[&rustls::version::TLS13])?
        .with_no_client_auth()
        .with_single_cert(certs, key)?;
    tls.alpn_protocols = vec![ALPN.to_vec()];
    tls.ignore_client_order = true;
    let mut cfg = quinn::ServerConfig::with_crypto(Arc::new(QuicServerConfig::try_from(tls)?));
    cfg.transport_config(transport(opt.cc, opt.max_udp_payload));
    // No NEW_TOKEN frames; Retry is never sent since every Incoming is accepted directly.
    let mut tokens = ValidationTokenConfig::default();
    tokens.sent(0);
    cfg.validation_token_config(tokens);

    let (socket, sndbuf, rcvbuf) = bind(SocketAddr::from((Ipv6Addr::UNSPECIFIED, opt.port)))
        .or_else(|_| bind(SocketAddr::from((Ipv4Addr::UNSPECIFIED, opt.port))))
        .context("binding UDP socket")?;
    let ep = Endpoint::new(
        endpoint_config(opt.max_udp_payload)?,
        Some(cfg),
        socket,
        Arc::new(quinn::TokioRuntime),
    )?;
    eprintln!("quinn-driver server listening on {}", ep.local_addr()?);

    let srv = Arc::new(Server {
        tracks: Mutex::default(),
        viewers: AtomicI64::new(0),
        max_udp_payload: opt.max_udp_payload,
    });
    {
        let (ep, srv) = (ep.clone(), srv.clone());
        tokio::spawn(async move {
            while let Some(incoming) = ep.accept().await {
                tokio::spawn(handle(incoming, srv.clone()));
            }
        });
    }

    let mut out = Out::open(None)?;
    let start = Instant::now();
    let mut tick = tokio::time::interval_at(
        (start + Duration::from_secs(1)).into(),
        Duration::from_secs(1),
    );
    let stop = signalled();
    tokio::pin!(stop);
    let (mut total, mut t, mut last_cpu) = (Counts::default(), 0u64, cpu());
    loop {
        tokio::select! {
            _ = tick.tick() => {
                t += 1;
                let c = take();
                let now_cpu = cpu();
                out.line(&json!({
                    "t": t, "viewers": srv.viewers.load(Relaxed), "objects_written": c.objects,
                    "streams_opened": c.streams, "bytes": c.bytes, "handshakes": c.handshakes,
                    "errors": c.errors, "cpu_user_s": round3(now_cpu.0 - last_cpu.0),
                    "cpu_sys_s": round3(now_cpu.1 - last_cpu.1)}));
                total.add(&c);
                last_cpu = now_cpu;
                if Some(t) == opt.seconds {
                    break;
                }
            }
            _ = &mut stop => break,
        }
    }
    ep.close(0u32.into(), b"server stopping");
    // Lets sessions record their connection stats.
    tokio::time::sleep(Duration::from_millis(200)).await;
    total.add(&take());
    let (user, sys) = cpu();
    out.line(&json!({
        "summary": true, "stack": STACK, "version": VERSION, "fanout": FANOUT,
        "seconds": round3(start.elapsed().as_secs_f64()),
        "objects_written": total.objects, "streams_opened": total.streams, "bytes": total.bytes,
        "handshakes": total.handshakes, "errors": total.errors,
        "cpu_user_s": round3(user), "cpu_sys_s": round3(sys),
        "settings": {"port": opt.port, "cert": opt.cert, "key": opt.key, "cc": opt.cc.name(),
                     "max_udp_payload": opt.max_udp_payload, "cores": opt.cores,
                     "seconds": opt.seconds},
        "socket_buffers": socket_buffers(sndbuf, rcvbuf),
        "below_payload": total.below_payload, "udp_datagrams": total.udp_datagrams,
        "udp_bytes": total.udp_bytes, "lost_packets": total.lost_packets,
        "acks_received": total.acks_received}));
    let _ = tokio::time::timeout(Duration::from_millis(500), ep.wait_idle()).await;
    Ok(())
}

fn identity(opt: &Opt) -> Result<(Vec<CertificateDer<'static>>, PrivateKeyDer<'static>)> {
    if let (Some(cert), Some(key)) = (&opt.cert, &opt.key) {
        let certs = CertificateDer::pem_file_iter(cert)?.collect::<Result<_, _>>()?;
        return Ok((certs, PrivateKeyDer::from_pem_file(key)?));
    }
    let ck = rcgen::generate_simple_self_signed(vec!["localhost".into()])?;
    let key = PrivatePkcs8KeyDer::from(ck.signing_key.serialize_der());
    Ok((vec![ck.cert.der().clone()], key.into()))
}

/// False for the peer's close with code 0 and for this server's own close.
fn abnormal(e: &ConnectionError) -> bool {
    match e {
        ConnectionError::ApplicationClosed(c) => c.error_code != VarInt::from_u32(0),
        ConnectionError::ConnectionClosed(c) => c.error_code != TransportErrorCode::NO_ERROR,
        ConnectionError::LocallyClosed => false,
        _ => true,
    }
}

/// Runs one connection; counts at most one error for it.
async fn handle(incoming: quinn::Incoming, srv: Arc<Server>) {
    let conn = match incoming.await {
        Ok(c) => c,
        // An application close during the handshake carries no code.
        Err(ConnectionError::ConnectionClosed(c))
            if c.error_code == TransportErrorCode::APPLICATION_ERROR =>
        {
            return
        }
        Err(e) => return record(|c| c.errors += u64::from(abnormal(&e))),
    };
    record(|c| c.handshakes += 1);
    let failed = Arc::new(AtomicBool::new(false));
    if let Err(e) = session(&conn, &srv, &failed).await {
        if conn.close_reason().is_none() {
            eprintln!("session {}: {e:#}", conn.remote_address());
            failed.store(true, Relaxed);
            conn.close(1u32.into(), b"bad request");
        }
    }
    let error = failed.load(Relaxed) || conn.close_reason().is_some_and(|e| abnormal(&e));
    let s = conn.stats();
    record(|c| {
        c.errors += u64::from(error);
        c.udp_datagrams += s.udp_tx.datagrams;
        c.udp_bytes += s.udp_tx.bytes;
        c.lost_packets += s.path.lost_packets;
        c.acks_received += s.frame_rx.acks;
        c.below_payload += u64::from(s.path.current_mtu < srv.max_udp_payload);
    });
}

async fn session(conn: &Connection, srv: &Arc<Server>, failed: &Arc<AtomicBool>) -> Result<()> {
    let (mut send, mut recv) = conn.accept_bi().await?;
    let req = read_line(&mut recv).await.and_then(|line| {
        let r: Request = serde_json::from_slice(&line)?;
        r.validate().map(|_| r)
    });
    let req = match req {
        Ok(r) => r,
        Err(e) => {
            if conn.close_reason().is_none() {
                failed.store(true, Relaxed);
                reject(conn, send, &format!("{e:#}")).await;
            }
            return Ok(());
        }
    };
    let answer = json!({"ok": true, "stack": STACK, "fanout": FANOUT, "server_time_ns": now_ns()});
    send.write_all(format!("{answer}\n").as_bytes()).await?;
    let _ = send.finish();

    srv.viewers.fetch_add(1, Relaxed);
    if req.bulk() {
        tokio::spawn(bulk(conn.clone()));
    } else {
        let lag = Arc::new(Lag {
            open: req.tracks.iter().map(|_| AtomicU64::new(0)).collect(),
            unacked: Mutex::default(),
        });
        for (i, t) in req.tracks.iter().enumerate() {
            let (rx, clock_idx) = srv.subscribe(i as u16, t);
            let track = Track {
                idx: i as u16,
                clock_idx,
                per_group: t.objects_per_group,
            };
            let task = viewer_track(conn.clone(), rx, track, lag.clone(), failed.clone());
            tokio::spawn(task);
        }
        tokio::spawn(watch_lag(conn.clone(), lag, failed.clone()));
    }
    conn.closed().await;
    srv.viewers.fetch_sub(1, Relaxed);
    Ok(())
}

async fn reject(conn: &Connection, mut send: SendStream, error: &str) {
    let line = format!("{}\n", json!({"ok": false, "error": error}));
    let _ = send.write_all(line.as_bytes()).await;
    let _ = send.finish();
    let _ = tokio::time::timeout(Duration::from_secs(1), send.stopped()).await;
    conn.close(1u32.into(), b"bad request");
}

impl Server {
    /// Joins the clock for this track shape, starting it on first use.
    fn subscribe(&self, idx: u16, t: &TrackSpec) -> (broadcast::Receiver<Obj>, u16) {
        let key = (
            t.name.clone(),
            t.rate_bps.to_bits(),
            t.objects_per_s.to_bits(),
            t.objects_per_group,
        );
        let mut tracks = self.tracks.lock().unwrap();
        if let Some((tx, clock_idx)) = tracks.get(&key) {
            return (tx.subscribe(), *clock_idx);
        }
        // Holds over 30 s of objects, so the lag check fires before a receiver overflows.
        let (tx, rx) = broadcast::channel(((t.objects_per_s * 31.0) as usize).clamp(64, 1 << 20));
        tokio::spawn(clock(idx, t.clone(), tx.clone()));
        tracks.insert(key, (tx, idx));
        (rx, idx)
    }
}

/// Object `i` is due at `t0 + i / objects_per_s`, `t0` being the clock's start, and carries that
/// time as its send time. Each is built once and shared by all viewers.
async fn clock(idx: u16, t: TrackSpec, tx: broadcast::Sender<Obj>) {
    let timer = Timer::new().unwrap_or_else(|e| fatal("timerfd", e));
    let period_ns = 1e9 / t.objects_per_s;
    let payload = t.payload() as usize;
    let (t0, t0_real) = (mono_ns(), now_ns());
    for id in 0u64.. {
        let offset = (id as f64 * period_ns) as u64;
        let due = t0 + offset;
        if let Err(e) = timer.wait(due).await {
            fatal("timerfd", e);
        }
        let mut b = BytesMut::with_capacity(24 + payload);
        b.put_u64(id);
        b.put_u64(t0_real + offset);
        b.put_u32(payload as u32);
        b.put_u16(idx);
        b.put_u16(0);
        b.resize(24 + payload, 0);
        let _ = tx.send(Obj {
            id,
            due,
            data: b.freeze(),
        });
    }
}

fn fatal(what: &str, e: io::Error) -> ! {
    eprintln!("{what}: {e}");
    std::process::exit(1)
}

fn mono_ns() -> u64 {
    let mut ts = libc::timespec {
        tv_sec: 0,
        tv_nsec: 0,
    };
    unsafe { libc::clock_gettime(libc::CLOCK_MONOTONIC, &mut ts) };
    ts.tv_sec as u64 * 1_000_000_000 + ts.tv_nsec as u64
}

/// A timerfd on tokio's reactor: wakes within the kernel's timer slack, where tokio's own timer
/// rounds deadlines up to whole milliseconds.
struct Timer(AsyncFd<OwnedFd>);

impl Timer {
    fn new() -> io::Result<Self> {
        let fd = unsafe {
            libc::timerfd_create(
                libc::CLOCK_MONOTONIC,
                libc::TFD_NONBLOCK | libc::TFD_CLOEXEC,
            )
        };
        if fd < 0 {
            return Err(io::Error::last_os_error());
        }
        Ok(Self(AsyncFd::new(unsafe { OwnedFd::from_raw_fd(fd) })?))
    }

    /// Waits until CLOCK_MONOTONIC reaches `at_ns`; returns at once if it has passed.
    async fn wait(&self, at_ns: u64) -> io::Result<()> {
        let at = libc::timespec {
            tv_sec: (at_ns / 1_000_000_000) as _,
            tv_nsec: (at_ns % 1_000_000_000) as _,
        };
        let spec = libc::itimerspec {
            it_interval: libc::timespec {
                tv_sec: 0,
                tv_nsec: 0,
            },
            it_value: at,
        };
        let fd = self.0.as_raw_fd();
        if unsafe {
            libc::timerfd_settime(fd, libc::TFD_TIMER_ABSTIME, &spec, std::ptr::null_mut())
        } < 0
        {
            return Err(io::Error::last_os_error());
        }
        loop {
            let mut ready = self.0.readable().await?;
            let read = ready.try_io(|_| {
                let mut expirations = 0u64;
                match unsafe { libc::read(fd, (&mut expirations as *mut u64).cast(), 8) } {
                    8 => Ok(()),
                    _ => Err(io::Error::last_os_error()),
                }
            });
            if let Ok(r) = read {
                return r;
            }
        }
    }
}

/// Writes one track to one viewer: a new stream per group, FIN after the group's last object.
async fn viewer_track(
    conn: Connection,
    mut rx: broadcast::Receiver<Obj>,
    track: Track,
    lag: Arc<Lag>,
    failed: Arc<AtomicBool>,
) {
    let open = &lag.open[track.idx as usize];
    let mut stream: Option<SendStream> = None;
    loop {
        let obj = match rx.recv().await {
            Ok(o) => o,
            Err(RecvError::Lagged(_)) => return fell_behind(&conn, &failed),
            Err(RecvError::Closed) => return,
        };
        let pos = obj.id % track.per_group;
        if pos == 0 {
            match conn.open_uni().await {
                Ok(s) => stream = Some(s),
                Err(_) => return,
            }
            open.store(obj.due, Relaxed);
            record(|c| c.streams += 1);
        }
        // Before the first group boundary there is no stream yet.
        let Some(s) = stream.as_mut() else { continue };
        let len = obj.data.len() as u64;
        let written = if track.idx == track.clock_idx {
            s.write_chunk(obj.data).await
        } else {
            let mut hdr = BytesMut::from(&obj.data[..24]);
            hdr[20..22].copy_from_slice(&track.idx.to_be_bytes());
            s.write_all_chunks(&mut [hdr.freeze(), obj.data.slice(24..)])
                .await
        };
        if written.is_err() {
            return;
        }
        record(|c| {
            c.objects += 1;
            c.bytes += len;
        });
        if pos == track.per_group - 1 {
            let _ = s.finish();
            let acked: Acked = Box::pin(s.stopped());
            lag.unacked
                .lock()
                .unwrap()
                .push((open.load(Relaxed), acked));
            open.store(0, Relaxed);
            stream = None;
        }
    }
}

/// Once a second: closes the viewer with application error 2 when its oldest object not yet
/// acknowledged is more than 30 s past due. Quinn does not tell when data went into a packet.
async fn watch_lag(conn: Connection, lag: Arc<Lag>, failed: Arc<AtomicBool>) {
    let mut tick = tokio::time::interval(Duration::from_secs(1));
    loop {
        tokio::select! {
            _ = tick.tick() => {}
            _ = conn.closed() => return,
        }
        let mut oldest = lag
            .open
            .iter()
            .map(|d| d.load(Relaxed))
            .filter(|&d| d != 0)
            .min()
            .unwrap_or(u64::MAX);
        let mut cx = TaskContext::from_waker(Waker::noop());
        lag.unacked.lock().unwrap().retain_mut(|(due, acked)| {
            let pending = acked.as_mut().poll(&mut cx).is_pending();
            if pending {
                oldest = oldest.min(*due);
            }
            pending
        });
        if oldest != u64::MAX && mono_ns().saturating_sub(oldest) > MAX_BEHIND_NS {
            return fell_behind(&conn, &failed);
        }
    }
}

fn fell_behind(conn: &Connection, failed: &AtomicBool) {
    failed.store(true, Relaxed);
    conn.close(2u32.into(), b"viewer more than 30 s behind");
}

async fn bulk(conn: Connection) {
    static CHUNK: [u8; 64 << 10] = [0; 64 << 10];
    let Ok(mut s) = conn.open_uni().await else {
        return;
    };
    record(|c| c.streams += 1);
    let chunk = Bytes::from_static(&CHUNK);
    while s.write_chunk(chunk.clone()).await.is_ok() {
        record(|c| c.bytes += CHUNK.len() as u64);
    }
}
