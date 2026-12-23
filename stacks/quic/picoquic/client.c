/* picoquic stack driver, client side (stacks/quic/PROTOCOL.md). Viewers are spread over up to 16 worker
 * threads, each with its own QUIC context, packet loop and UDP socket; the main thread reports. */
#include <inttypes.h>
#include <netinet/in.h>
#include <pthread.h>
#include <signal.h>
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

#include <picoquic.h>
#include <picoquic_packet_loop.h>
#include <picoquic_utils.h>
#include <picosocks.h>

#include "common.h"

#define DEFAULT_REQUEST                                                                         \
    "{\"version\": 1, \"mode\": \"media\", \"tracks\": ["                                       \
    "{\"name\": \"video\", \"rate_bps\": 2000000, \"objects_per_s\": 30, \"objects_per_group\": 30}, " \
    "{\"name\": \"audio\", \"rate_bps\": 64000, \"objects_per_s\": 50, \"objects_per_group\": 10}]}"
#define BULK_REQUEST "{\"version\": 1, \"mode\": \"bulk\"}"
#define MAX_WORKERS 16
#define DRAIN_US 300000
/* Delays at which a connection counts as late, once each. */
#define LATE_500_US 500000
#define LATE_200_US 200000
/* Completed ids kept above a track's frontier. A gap this wide is already late at up to 8192 objects a second. */
#define FRONT_WINDOW 4096
#define MAX_RAMP_S 3600
#define ADD(counter, n) atomic_fetch_add_explicit(&(counter), (n), memory_order_relaxed)

typedef struct st_worker_t worker_t;

/* One track of a connection: the lowest object id not yet completed, and completions above it. */
typedef struct {
    int started;
    uint64_t next;
    uint64_t ref_id; /* first object completed, and its send time: due times follow from them */
    uint64_t ref_ns;
    uint64_t done[FRONT_WINDOW / 64]; /* by id % FRONT_WINDOW */
} front_t;

/* Receive state of one data stream: the object header being read, then the payload left. */
typedef struct st_istream_t {
    struct st_istream_t* next;
    struct st_istream_t* prev;
    uint8_t hdr[DRV_HDR];
    size_t hdr_len;
    uint64_t left;
    uint64_t next_id; /* expected id of the next object, once one was read */
    int track;        /* -1 until the first object */
} istream_t;

typedef struct {
    picoquic_cnx_t* cnx;
    worker_t* w;
    int slot;   /* viewer slot, -1 once closed by the client */
    int by_us;  /* closed by the client */
    int ready;
    int failed; /* counted in errors */
    int below;  /* counted in below_payload */
    int ended;  /* end-of-connection accounting done */
    size_t mtu;
    char ans[512];
    size_t ans_len;
    int answered;
    istream_t* streams;
    uint64_t g_min[DRV_MAX_TRACKS]; /* groups seen per track, for missing_groups */
    uint64_t g_max[DRV_MAX_TRACKS];
    uint64_t g_seen[DRV_MAX_TRACKS];
    uint32_t* sec_us; /* delays completed this second */
    uint32_t sec_n;
    uint32_t sec_cap;
    drv_vhist_t life; /* delays over the connection */
    uint64_t req_ns;  /* when the request went out (1-RTT ready); 0 before */
    front_t* front;   /* per track; NULL in bulk mode */
    int late;         /* 1: counted in late_500, 2: in late_200 */
} conn_t;

struct st_worker_t {
    int index;
    picoquic_quic_t* quic;
    picoquic_network_thread_ctx_t* thread;
    picoquic_packet_loop_param_t param;
    pthread_mutex_t lock; /* hsec, the worker's slots and their delays, shared with the reporter */
    drv_hist_t* hsec;
    int next_start;      /* next initial viewer slot this worker connects */
    uint64_t next_churn; /* next churn event this worker handles */
    uint64_t drain_until_us;
    double worst_p90_ms; /* over the connections that ended */
    double worst_p95_ms;
    drv_cnx_counts_t counts;
    atomic_int finished;
};

typedef struct {
    _Atomic uint64_t objects;
    _Atomic uint64_t bytes;
    _Atomic uint64_t streams;
    _Atomic uint64_t handshakes;
    _Atomic uint64_t closed;
    _Atomic uint64_t errors;
    _Atomic uint64_t late_500; /* connections that first reached the threshold */
    _Atomic uint64_t late_200;
} counters_t;

typedef struct {
    uint64_t objects;
    uint64_t bytes;
    uint64_t streams;
    uint64_t handshakes;
    uint64_t closed;
    uint64_t errors;
    uint64_t late_500;
    uint64_t late_200;
} totals_t;

static struct {
    struct sockaddr_storage addr;
    char sni[256];
    char request[DRV_MAX_LINE + 1];
    size_t request_len;
    int is_bulk;
    drv_request_t req;
    size_t payload[DRV_MAX_TRACKS];
    size_t max_payload;
    int nb_viewers;
    int nb_workers;
    conn_t** slots;
    worker_t workers[MAX_WORKERS];
    uint64_t t0_us;
    uint64_t ramp_us;  /* initial viewers connect evenly over this */
    uint64_t churn_us; /* interval between replacements, 0 for none */
    atomic_int connected;
    atomic_int stopping;
    _Atomic uint64_t negative_delays; /* objects stamped after they arrived: clocks out of step */
    _Atomic uint64_t missing_groups;
    _Atomic uint64_t below_payload;
    atomic_int nb_told;
    counters_t sec;
    totals_t tot;
    drv_hist_t* hsec;
    drv_hist_t* hall;
    FILE* out;
} C;

static volatile sig_atomic_t stop_flag;

static void on_signal(int sig)
{
    (void)sig;
    stop_flag = 1;
}

static void tell(const char* fmt, uint64_t a, uint64_t b)
{
    if (atomic_fetch_add(&C.nb_told, 1) < 10) {
        fprintf(stderr, fmt, a, b);
    }
}

/* Errors count once per connection. */
static void count_error(conn_t* c)
{
    if (c == NULL || !c->failed) {
        if (c != NULL) {
            c->failed = 1;
        }
        ADD(C.sec.errors, 1);
    }
}

static int client_cb(picoquic_cnx_t* cnx, uint64_t stream_id, uint8_t* bytes, size_t length,
    picoquic_call_back_event_t event, void* callback_ctx, void* stream_ctx);

static void new_conn(worker_t* w, int slot, uint64_t now)
{
    conn_t* c = (conn_t*)calloc(1, sizeof(conn_t));
    if (c == NULL) {
        count_error(NULL);
        return;
    }
    c->w = w;
    c->slot = slot;
    if (!C.is_bulk && (c->front = (front_t*)calloc((size_t)C.req.nb_tracks, sizeof(front_t))) == NULL) {
        count_error(NULL);
        free(c);
        return;
    }
    c->cnx = picoquic_create_cnx(w->quic, picoquic_null_connection_id, picoquic_null_connection_id,
        (struct sockaddr*)&C.addr, now, DRV_QUIC_V1, C.sni, DRV_ALPN, 1);
    if (c->cnx == NULL) {
        count_error(NULL);
        free(c->front);
        free(c);
        return;
    }
    picoquic_set_callback(c->cnx, client_cb, c);
    if (picoquic_start_client_cnx(c->cnx) != 0 ||
        picoquic_add_to_stream(c->cnx, picoquic_get_next_local_stream_id(c->cnx, 0), (const uint8_t*)C.request,
            C.request_len, 0) != 0) {
        count_error(c);
        c->by_us = 1;
        c->slot = -1;
        picoquic_close(c->cnx, 0);
        return;
    }
    pthread_mutex_lock(&w->lock);
    C.slots[slot] = c;
    pthread_mutex_unlock(&w->lock);
}

static void mark_late(conn_t* c, int64_t age_us)
{
    if (age_us >= LATE_500_US && !(c->late & 1)) {
        c->late |= 1;
        ADD(C.sec.late_500, 1);
    }
    if (age_us >= LATE_200_US && !(c->late & 2)) {
        c->late |= 2;
        ADD(C.sec.late_200, 1);
    }
}

static void front_complete(front_t* f, uint64_t id, uint64_t sent_ns)
{
    if (!f->started) {
        f->started = 1;
        f->next = f->ref_id = id;
        f->ref_ns = sent_ns;
    }
    /* Beyond the window the frontier stays where it is, stalled. */
    if (id < f->next || id - f->next >= FRONT_WINDOW) {
        return;
    }
    f->done[(id % FRONT_WINDOW) / 64] |= 1ull << (id % 64);
    while (f->done[(f->next % FRONT_WINDOW) / 64] & (1ull << (f->next % 64))) {
        f->done[(f->next % FRONT_WINDOW) / 64] &= ~(1ull << (f->next % 64));
        f->next++;
    }
}

/* Counts a connection late for an object not yet received, from its due time. Before a track's first object
 * the deadline is the request time plus one group. */
static void check_overdue(conn_t* c, uint64_t now_ns)
{
    if (c->front == NULL || c->late == 3 || c->req_ns == 0) {
        return;
    }
    for (int i = 0; i < C.req.nb_tracks; i++) {
        const front_t* f = &c->front[i];
        const drv_track_spec_t* t = &C.req.tracks[i];
        double due_ns = f->started ? (double)f->ref_ns + ((double)f->next - (double)f->ref_id) * 1e9 / t->objects_per_s
                                   : (double)c->req_ns + (double)t->objects_per_group * 1e9 / t->objects_per_s;
        if ((double)now_ns > due_ns) {
            mark_late(c, (int64_t)(((double)now_ns - due_ns) / 1000));
        }
    }
}

/* Missing groups and the viewer's p90 and p95, judged when the connection ends. */
static void conn_end(conn_t* c)
{
    uint64_t missing = 0;
    if (c->ended) {
        return;
    }
    c->ended = 1;
    check_overdue(c, drv_realtime_ns());
    for (int i = 0; i < C.req.nb_tracks; i++) {
        if (c->g_seen[i] > 0) {
            missing += c->g_max[i] - c->g_min[i] + 1 - c->g_seen[i];
        }
    }
    ADD(C.missing_groups, missing);
    if (c->life.n > 0) {
        double p90 = drv_vhist_pct_ms(&c->life, 0.90);
        double p95 = drv_vhist_pct_ms(&c->life, 0.95);
        c->w->worst_p90_ms = (p90 > c->w->worst_p90_ms) ? p90 : c->w->worst_p90_ms;
        c->w->worst_p95_ms = (p95 > c->w->worst_p95_ms) ? p95 : c->w->worst_p95_ms;
    }
}

static void leave_slot(conn_t* c)
{
    if (c->slot >= 0) {
        pthread_mutex_lock(&c->w->lock);
        C.slots[c->slot] = NULL;
        pthread_mutex_unlock(&c->w->lock);
        c->slot = -1;
    }
    if (c->ready) {
        c->ready = 0;
        atomic_fetch_sub(&C.connected, 1);
    }
}

/* Closes a viewer from the client side; its memory goes at picoquic's close callback.
 * Closes at the end of the run are not counted in "closed". */
static void retire_conn(conn_t* c, int counted)
{
    leave_slot(c);
    c->by_us = 1;
    conn_end(c);
    picoquic_close(c->cnx, 0);
    if (counted) {
        ADD(C.sec.closed, 1);
    }
}

static void free_istream(conn_t* c, uint64_t stream_id, istream_t* s)
{
    if (s->prev != NULL) {
        s->prev->next = s->next;
    }
    else {
        c->streams = s->next;
    }
    if (s->next != NULL) {
        s->next->prev = s->prev;
    }
    picoquic_unlink_app_stream_ctx(c->cnx, stream_id);
    free(s);
}

static void on_answer(conn_t* c, const uint8_t* bytes, size_t len)
{
    const uint8_t* nl;
    char err[128];
    int ok = 0;
    if (c->answered) {
        return;
    }
    nl = memchr(bytes, '\n', len);
    if (nl != NULL) {
        len = (size_t)(nl - bytes);
    }
    if (c->ans_len + len >= sizeof(c->ans)) {
        len = sizeof(c->ans) - 1 - c->ans_len;
    }
    memcpy(c->ans + c->ans_len, bytes, len);
    c->ans_len += len;
    if (nl == NULL) {
        return;
    }
    c->answered = 1;
    /* A refused request is left for the server to close with application error 1. */
    if (drv_parse_answer(c->ans, c->ans_len, &ok, err, sizeof(err)) != 0 || !ok) {
        fprintf(stderr, "server refused the request: %s\n", err);
        count_error(c);
    }
}

static void record_object(conn_t* c, int track, uint64_t id, uint64_t sent_ns, uint64_t d_us)
{
    worker_t* w = c->w;
    pthread_mutex_lock(&w->lock);
    if (track >= 0) {
        front_complete(&c->front[track], id, sent_ns);
    }
    mark_late(c, (int64_t)d_us);
    drv_hist_add(w->hsec, d_us);
    if (c->sec_n == c->sec_cap) {
        uint32_t cap = (c->sec_cap == 0) ? 128 : 2 * c->sec_cap;
        uint32_t* a = (uint32_t*)realloc(c->sec_us, cap * sizeof(uint32_t));
        if (a != NULL) {
            c->sec_us = a;
            c->sec_cap = cap;
        }
    }
    if (c->sec_n < c->sec_cap) {
        c->sec_us[c->sec_n++] = (d_us > UINT32_MAX) ? UINT32_MAX : (uint32_t)d_us;
    }
    pthread_mutex_unlock(&w->lock);
    drv_vhist_add(&c->life, d_us);
}

/* A stream's first object starts its group; checks the header against the request. */
static void on_header(conn_t* c, uint64_t stream_id, istream_t* s)
{
    uint64_t id = drv_get_be64(s->hdr);
    int track = (s->hdr[20] << 8) | s->hdr[21];
    s->left = drv_get_be32(s->hdr + 16);
    if (track >= C.req.nb_tracks || s->left != C.payload[track]) {
        tell("stream %" PRIu64 ", object %" PRIu64 ": unknown track or wrong payload length\n", stream_id, id);
        count_error(c);
    }
    else if (s->track < 0) {
        uint64_t g = id / C.req.tracks[track].objects_per_group;
        if (id % C.req.tracks[track].objects_per_group != 0) {
            tell("stream %" PRIu64 ", object %" PRIu64 ": does not start a group\n", stream_id, id);
            count_error(c);
        }
        if (c->g_seen[track] == 0 || g < c->g_min[track]) {
            c->g_min[track] = g;
        }
        if (c->g_seen[track] == 0 || g > c->g_max[track]) {
            c->g_max[track] = g;
        }
        c->g_seen[track]++;
        s->track = track;
    }
    else if (track != s->track || id != s->next_id) {
        tell("stream %" PRIu64 ", object %" PRIu64 ": not the next object of the group\n", stream_id, id);
        count_error(c);
    }
    s->next_id = id + 1;
}

/* Reads objects across stream frames; an object's delay is taken when its last byte is read. */
static void on_data(conn_t* c, uint64_t stream_id, istream_t* s, const uint8_t* p, size_t len, int fin)
{
    uint64_t now_ns = 0;

    if (s == NULL) {
        if ((s = (istream_t*)calloc(1, sizeof(istream_t))) == NULL ||
            picoquic_set_app_stream_ctx(c->cnx, stream_id, s) != 0) {
            free(s);
            count_error(c);
            return;
        }
        s->track = -1;
        s->next = c->streams;
        if (c->streams != NULL) {
            c->streams->prev = s;
        }
        c->streams = s;
    }
    ADD(C.sec.bytes, len);
    while (len > 0) {
        size_t k;
        if (s->hdr_len < DRV_HDR) {
            k = DRV_HDR - s->hdr_len;
            k = (k < len) ? k : len;
            memcpy(s->hdr + s->hdr_len, p, k);
            s->hdr_len += k;
            if (s->hdr_len == DRV_HDR) {
                on_header(c, stream_id, s);
            }
        }
        else {
            k = (s->left < len) ? (size_t)s->left : len;
            s->left -= k;
        }
        p += k;
        len -= k;
        if (s->hdr_len == DRV_HDR && s->left == 0) {
            uint64_t sent_ns = drv_get_be64(s->hdr + 8);
            if (now_ns == 0) {
                now_ns = drv_realtime_ns();
            }
            if (now_ns < sent_ns) {
                ADD(C.negative_delays, 1);
            }
            record_object(c, s->track, drv_get_be64(s->hdr), sent_ns, (now_ns > sent_ns) ? (now_ns - sent_ns) / 1000 : 0);
            ADD(C.sec.objects, 1);
            s->hdr_len = 0;
        }
    }
    if (fin) {
        if (s->hdr_len != 0) {
            tell("stream %" PRIu64 ", object %" PRIu64 ": stream ended inside an object\n", stream_id, s->next_id);
            count_error(c);
        }
        else if (s->track < 0 || s->next_id % C.req.tracks[s->track].objects_per_group != 0) {
            tell("stream %" PRIu64 ", object %" PRIu64 ": stream ended before the group's last object\n", stream_id,
                s->next_id);
            count_error(c);
        }
        ADD(C.sec.streams, 1);
        free_istream(c, stream_id, s);
    }
}

static int client_cb(picoquic_cnx_t* cnx, uint64_t stream_id, uint8_t* bytes, size_t length,
    picoquic_call_back_event_t event, void* callback_ctx, void* stream_ctx)
{
    conn_t* c = (conn_t*)callback_ctx;

    if (c == NULL) {
        return 0;
    }
    switch (event) {
    case picoquic_callback_almost_ready:
    case picoquic_callback_ready:
        if (c->mtu == 0) {
            c->mtu = drv_packet_size_target(cnx, C.max_payload);
        }
        (void)drv_hold_packet_size(cnx, c->mtu);
        if (c->req_ns == 0) {
            c->req_ns = drv_realtime_ns();
        }
        if (event == picoquic_callback_ready && !c->ready && !c->by_us) {
            c->ready = 1;
            atomic_fetch_add(&C.connected, 1);
            ADD(C.sec.handshakes, 1);
        }
        break;
    case picoquic_callback_stream_data:
    case picoquic_callback_stream_fin:
        if (c->by_us) {
            break;
        }
        if (drv_hold_packet_size(cnx, c->mtu) && !c->below) {
            c->below = 1;
            ADD(C.below_payload, 1);
        }
        if ((stream_id & 2) == 0) {
            on_answer(c, bytes, length);
        }
        else if (C.is_bulk) {
            ADD(C.sec.bytes, length);
        }
        else {
            on_data(c, stream_id, (istream_t*)stream_ctx, bytes, length, event == picoquic_callback_stream_fin);
        }
        break;
    case picoquic_callback_stream_reset:
        if (stream_ctx != NULL) {
            free_istream(c, stream_id, (istream_t*)stream_ctx);
        }
        if (!c->by_us) {
            count_error(c);
        }
        break;
    case picoquic_callback_close:
    case picoquic_callback_application_close:
    case picoquic_callback_stateless_reset:
        if (!c->by_us) {
            if (!c->failed) {
                tell("connection closed: application error %" PRIu64 ", transport error 0x%" PRIx64 "\n",
                    picoquic_get_application_error(cnx),
                    picoquic_get_remote_error(cnx) ? picoquic_get_remote_error(cnx) : picoquic_get_local_error(cnx));
            }
            leave_slot(c);
            conn_end(c);
            ADD(C.sec.closed, 1);
            count_error(c);
        }
        drv_add_cnx_counts(cnx, &c->w->counts);
        while (c->streams != NULL) {
            istream_t* s = c->streams;
            c->streams = s->next;
            free(s);
        }
        free(c->sec_us);
        free(c->front);
        free(c);
        picoquic_set_callback(cnx, NULL, NULL);
        break;
    default:
        break;
    }
    return 0;
}

static uint64_t start_time(int slot)
{
    return C.t0_us + (uint64_t)slot * C.ramp_us / (uint64_t)C.nb_viewers;
}

static uint64_t churn_time(uint64_t n)
{
    return C.t0_us + C.churn_us / 2 + n * C.churn_us;
}

/* Replacement n goes to slot n % V, which belongs to worker slot % K. */
static uint64_t next_churn_for(const worker_t* w, uint64_t n)
{
    while ((int)((n % (uint64_t)C.nb_viewers) % (uint64_t)C.nb_workers) != w->index) {
        n++;
    }
    return n;
}

static int loop_cb(picoquic_quic_t* quic, picoquic_packet_loop_cb_enum mode, void* ctx, void* arg)
{
    worker_t* w = (worker_t*)ctx;
    uint64_t now;
    uint64_t next = UINT64_MAX;
    int made = 0;

    if (mode == picoquic_packet_loop_ready) {
        ((picoquic_packet_loop_options_t*)arg)->do_time_check = 1;
        return 0;
    }
    if (mode != picoquic_packet_loop_time_check && mode != picoquic_packet_loop_wake_up) {
        return 0;
    }
    now = picoquic_current_time();
    if (w->drain_until_us != 0) {
        if (now >= w->drain_until_us) {
            atomic_store(&w->finished, 1);
            return PICOQUIC_NO_ERROR_TERMINATE_PACKET_LOOP;
        }
        next = w->drain_until_us;
    }
    else if (atomic_load(&C.stopping)) {
        for (int i = w->index; i < C.nb_viewers; i += C.nb_workers) {
            if (C.slots[i] != NULL) {
                retire_conn(C.slots[i], 0);
            }
        }
        w->drain_until_us = now + DRAIN_US;
        next = now;
    }
    else {
        while (w->next_start < C.nb_viewers && now >= start_time(w->next_start)) {
            new_conn(w, w->next_start, now);
            w->next_start += C.nb_workers;
            made = 1;
        }
        if (w->next_start < C.nb_viewers) {
            next = start_time(w->next_start);
        }
        while (C.churn_us != 0 && now >= churn_time(w->next_churn)) {
            int k = (int)(w->next_churn % (uint64_t)C.nb_viewers);
            /* A slot not yet started has no viewer to replace. */
            if (k < w->next_start) {
                if (C.slots[k] != NULL) {
                    retire_conn(C.slots[k], 1);
                }
                new_conn(w, k, now);
                made = 1;
            }
            w->next_churn = next_churn_for(w, w->next_churn + 1);
        }
        if (C.churn_us != 0 && churn_time(w->next_churn) < next) {
            next = churn_time(w->next_churn);
        }
    }
    if (mode == picoquic_packet_loop_time_check) {
        packet_loop_time_check_arg_t* tc = (packet_loop_time_check_arg_t*)arg;
        /* The loop sends only after its wait: don't hold a new connection's first packet. */
        if (made || next <= now) {
            tc->delta_t = 0;
        }
        else if (next != UINT64_MAX && (int64_t)(next - now) < tc->delta_t) {
            tc->delta_t = (int64_t)(next - now);
        }
    }
    return 0;
}

static int cmp_u32(const void* a, const void* b)
{
    uint32_t x = *(const uint32_t*)a;
    uint32_t y = *(const uint32_t*)b;
    return (x > y) - (x < y);
}

/* Takes this second's counts and adds them to the totals. */
static totals_t take_second(void)
{
    totals_t sec;
    sec.objects = atomic_exchange(&C.sec.objects, 0);
    sec.bytes = atomic_exchange(&C.sec.bytes, 0);
    sec.streams = atomic_exchange(&C.sec.streams, 0);
    sec.handshakes = atomic_exchange(&C.sec.handshakes, 0);
    sec.closed = atomic_exchange(&C.sec.closed, 0);
    sec.errors = atomic_exchange(&C.sec.errors, 0);
    sec.late_500 = atomic_exchange(&C.sec.late_500, 0);
    sec.late_200 = atomic_exchange(&C.sec.late_200, 0);
    C.tot.objects += sec.objects;
    C.tot.bytes += sec.bytes;
    C.tot.streams += sec.streams;
    C.tot.handshakes += sec.handshakes;
    C.tot.closed += sec.closed;
    C.tot.errors += sec.errors;
    C.tot.late_500 += sec.late_500;
    C.tot.late_200 += sec.late_200;
    return sec;
}

static void report(int t, double cpu_u, double cpu_s)
{
    FILE* f = C.out;
    double worst = 0;
    double worst95 = 0;
    uint64_t now_ns = drv_realtime_ns();
    totals_t sec;

    memset(C.hsec, 0, sizeof(drv_hist_t));
    for (int i = 0; i < C.nb_workers; i++) {
        worker_t* w = &C.workers[i];
        pthread_mutex_lock(&w->lock);
        drv_hist_merge(C.hsec, w->hsec);
        memset(w->hsec, 0, sizeof(drv_hist_t));
        for (int k = w->index; k < C.nb_viewers; k += C.nb_workers) {
            conn_t* c = C.slots[k];
            if (c != NULL) {
                check_overdue(c, now_ns);
            }
            if (c != NULL && c->sec_n > 0) {
                double p90, p95;
                qsort(c->sec_us, c->sec_n, sizeof(uint32_t), cmp_u32);
                p90 = c->sec_us[(c->sec_n * 9 + 9) / 10 - 1] / 1000.0;
                p95 = c->sec_us[(c->sec_n * 95 + 99) / 100 - 1] / 1000.0;
                worst = (p90 > worst) ? p90 : worst;
                worst95 = (p95 > worst95) ? p95 : worst95;
                c->sec_n = 0;
            }
        }
        pthread_mutex_unlock(&w->lock);
    }
    drv_hist_merge(C.hall, C.hsec);
    sec = take_second();
    fprintf(f, "{\"t\": %d, \"viewers\": %d, \"connected\": %d", t, C.nb_viewers, atomic_load(&C.connected));
    if (!C.is_bulk) {
        fprintf(f, ", \"objects\": %" PRIu64, sec.objects);
    }
    fprintf(f, ", \"bytes\": %" PRIu64, sec.bytes);
    if (!C.is_bulk) {
        fprintf(f, ", \"streams\": %" PRIu64, sec.streams);
    }
    fprintf(f, ", \"handshakes\": %" PRIu64 ", \"closed\": %" PRIu64 ", \"errors\": %" PRIu64
               ", \"cpu_user_s\": %.3f, \"cpu_sys_s\": %.3f",
        sec.handshakes, sec.closed, sec.errors, cpu_u, cpu_s);
    if (!C.is_bulk) {
        fprintf(f, ", \"late_500\": %" PRIu64 ", \"late_200\": %" PRIu64 ", \"delay_ms\": ", sec.late_500,
            sec.late_200);
        drv_hist_print(f, C.hsec, worst, worst95);
    }
    fputs("}\n", f);
    fflush(f);
}

static void usage(void)
{
    fprintf(stderr, "usage: client HOST P [--viewers V] [--request JSON | --bulk] [--seconds S] [--ramp-s T]\n"
                    "              [--join-rate R] [--cc NAME] [--max-udp-payload B] [--out FILE]\n");
    exit(2);
}

int main(int argc, char** argv)
{
    const char* host = NULL;
    int port = 0;
    const char* request = DEFAULT_REQUEST;
    const char* cc = DRV_DEFAULT_CC;
    const char* out = NULL;
    double seconds = 0;
    double join_rate = 0;
    double ramp_s = 5;
    int is_name = 0;
    char err[128];
    uint64_t now, end_us, next_report_us, stop_us;
    double u0 = 0, s0 = 0, u, s;
    int t = 0, ret = 0, loop_status = 0, sndbuf, rcvbuf, nb_pos = 0;
    double worst_run = 0;
    double worst95_run = 0;
    drv_cnx_counts_t counts = { 0 };
    sigset_t sigs;
    struct sigaction sa;

    C.nb_viewers = 1;
    C.max_payload = DRV_DEFAULT_PAYLOAD;
    for (int i = 1; i < argc; i++) {
        if (strcmp(argv[i], "--viewers") == 0) {
            C.nb_viewers = atoi(drv_optarg(argc, argv, &i));
        }
        else if (strcmp(argv[i], "--request") == 0) {
            request = drv_optarg(argc, argv, &i);
        }
        else if (strcmp(argv[i], "--bulk") == 0) {
            request = BULK_REQUEST;
        }
        else if (strcmp(argv[i], "--seconds") == 0) {
            seconds = atof(drv_optarg(argc, argv, &i));
        }
        else if (strcmp(argv[i], "--ramp-s") == 0) {
            ramp_s = atof(drv_optarg(argc, argv, &i));
        }
        else if (strcmp(argv[i], "--join-rate") == 0) {
            join_rate = atof(drv_optarg(argc, argv, &i));
        }
        else if (strcmp(argv[i], "--cc") == 0) {
            cc = drv_optarg(argc, argv, &i);
        }
        else if (strcmp(argv[i], "--max-udp-payload") == 0) {
            C.max_payload = (size_t)atol(drv_optarg(argc, argv, &i));
        }
        else if (strcmp(argv[i], "--out") == 0) {
            out = drv_optarg(argc, argv, &i);
        }
        else if (argv[i][0] != '-' && nb_pos == 0) {
            host = argv[i];
            nb_pos++;
        }
        else if (argv[i][0] != '-' && nb_pos == 1) {
            port = atoi(argv[i]);
            nb_pos++;
        }
        else {
            usage();
        }
    }
    if (host == NULL || port <= 0 || port > 65535 || C.nb_viewers < 1 || C.nb_viewers > DRV_MAX_CNX / 2 ||
        seconds < 0 || join_rate < 0 || !(ramp_s >= 0 && ramp_s <= MAX_RAMP_S)) {
        usage();
    }
    if (C.max_payload < 1200 || C.max_payload > PICOQUIC_MAX_PACKET_SIZE) {
        fprintf(stderr, "--max-udp-payload must be 1200..%d\n", PICOQUIC_MAX_PACKET_SIZE);
        return 2;
    }
    /* One line on the wire. */
    C.request_len = strlen(request);
    if (C.request_len >= DRV_MAX_LINE) {
        fprintf(stderr, "request too long\n");
        return 2;
    }
    for (size_t i = 0; i < C.request_len; i++) {
        C.request[i] = (request[i] == '\n' || request[i] == '\r') ? ' ' : request[i];
    }
    C.request[C.request_len++] = '\n';
    if (drv_parse_request(C.request, C.request_len, &C.req, err, sizeof(err)) != 0) {
        fprintf(stderr, "bad request: %s\n", err);
        return 2;
    }
    C.is_bulk = C.req.is_bulk;
    for (int i = 0; i < C.req.nb_tracks; i++) {
        C.payload[i] = drv_payload_size(&C.req.tracks[i]);
    }
    if (picoquic_get_server_address(host, port, &C.addr, &is_name) != 0) {
        fprintf(stderr, "cannot resolve %s\n", host);
        return 2;
    }
    snprintf(C.sni, sizeof(C.sni), "%s", is_name ? host : "localhost");
    C.out = stdout;
    if (out != NULL && (C.out = fopen(out, "w")) == NULL) {
        perror(out);
        return 2;
    }
    C.nb_workers = (C.nb_viewers < MAX_WORKERS) ? C.nb_viewers : MAX_WORKERS;
    C.slots = (conn_t**)calloc((size_t)C.nb_viewers, sizeof(conn_t*));
    C.hsec = (drv_hist_t*)calloc(1, sizeof(drv_hist_t));
    C.hall = (drv_hist_t*)calloc(1, sizeof(drv_hist_t));
    if (C.slots == NULL || C.hsec == NULL || C.hall == NULL) {
        return 1;
    }
    drv_socket_buffers(C.addr.ss_family, &sndbuf, &rcvbuf);

    picoquic_register_all_congestion_control_algorithms();
    now = picoquic_current_time();
    C.t0_us = now;
    C.ramp_us = (uint64_t)(ramp_s * 1e6);
    if (join_rate > 0) {
        C.churn_us = (uint64_t)(1e6 / join_rate);
    }
    for (int i = 0; i < C.nb_workers; i++) {
        worker_t* w = &C.workers[i];
        uint32_t max_cnx = (uint32_t)(4 * (C.nb_viewers / C.nb_workers + 1) + 64);
        w->index = i;
        /* No ticket store: every connection makes a full handshake. */
        w->quic = picoquic_create(max_cnx, NULL, NULL, NULL, DRV_ALPN, NULL, NULL, NULL, NULL, NULL, now, NULL, NULL,
            NULL, 0);
        if (w->quic == NULL || (w->hsec = (drv_hist_t*)calloc(1, sizeof(drv_hist_t))) == NULL) {
            fprintf(stderr, "cannot create the QUIC context\n");
            return 1;
        }
        if (picoquic_set_default_congestion_algorithm_by_name(w->quic, cc) != 0) {
            fprintf(stderr, "unknown congestion controller: %s\n", cc);
            return 2;
        }
        picoquic_set_null_verifier(w->quic);
        drv_transport_settings(w->quic, C.max_payload);
        pthread_mutex_init(&w->lock, NULL);
        w->param.local_af = C.addr.ss_family;
        w->param.socket_buffer_size = DRV_SOCKET_BUFFER;
        w->next_start = i;
        w->next_churn = next_churn_for(w, 0);
    }

    sigemptyset(&sigs);
    sigaddset(&sigs, SIGINT);
    sigaddset(&sigs, SIGTERM);
    pthread_sigmask(SIG_BLOCK, &sigs, NULL);
    for (int i = 0; i < C.nb_workers; i++) {
        worker_t* w = &C.workers[i];
        if ((w->thread = picoquic_start_network_thread(w->quic, &w->param, loop_cb, w, &ret)) == NULL) {
            fprintf(stderr, "cannot start worker %d (%d)\n", i, ret);
            return 1;
        }
    }
    memset(&sa, 0, sizeof(sa));
    sa.sa_handler = on_signal;
    sigaction(SIGINT, &sa, NULL);
    sigaction(SIGTERM, &sa, NULL);
    pthread_sigmask(SIG_UNBLOCK, &sigs, NULL);

    end_us = (seconds > 0) ? now + (uint64_t)(seconds * 1e6) : 0;
    next_report_us = now + 1000000;
    for (;;) {
        uint64_t target;
        now = picoquic_current_time();
        if (now >= next_report_us) {
            drv_cpu(&u, &s);
            report(++t, u - u0, s - s0);
            u0 = u;
            s0 = s;
            next_report_us += 1000000;
            continue;
        }
        if (stop_flag || (end_us != 0 && now >= end_us)) {
            break;
        }
        target = (end_us != 0 && end_us < next_report_us) ? end_us : next_report_us;
        usleep((useconds_t)((target - now < 999999) ? target - now : 999999));
    }
    stop_us = picoquic_current_time();

    atomic_store(&C.stopping, 1);
    for (int i = 0; i < C.nb_workers; i++) {
        picoquic_wake_up_network_thread(C.workers[i].thread);
    }
    for (int waited = 0; waited < 200; waited++) {
        int done = 1;
        for (int i = 0; i < C.nb_workers; i++) {
            done &= atomic_load(&C.workers[i].finished);
        }
        if (done) {
            break;
        }
        usleep(10000);
    }
    for (int i = 0; i < C.nb_workers; i++) {
        worker_t* w = &C.workers[i];
        if (w->thread->return_code != 0) {
            loop_status = w->thread->return_code;
        }
        picoquic_delete_network_thread(w->thread);
        picoquic_free(w->quic);
        drv_hist_merge(C.hall, w->hsec);
        worst_run = (w->worst_p90_ms > worst_run) ? w->worst_p90_ms : worst_run;
        worst95_run = (w->worst_p95_ms > worst95_run) ? w->worst_p95_ms : worst95_run;
        counts.max_received = (w->counts.max_received > counts.max_received) ? w->counts.max_received
                                                                              : counts.max_received;
    }
    (void)take_second();

    drv_cpu(&u, &s);
    fprintf(C.out, "{\"summary\": true, \"stack\": \"picoquic\", \"seconds\": %.3f, \"viewers\": %d, \"sockets\": %d",
        (double)(stop_us - C.t0_us) / 1e6, C.nb_viewers, C.nb_workers);
    if (!C.is_bulk) {
        fprintf(C.out, ", \"objects\": %" PRIu64, C.tot.objects);
    }
    fprintf(C.out, ", \"bytes\": %" PRIu64, C.tot.bytes);
    if (!C.is_bulk) {
        fprintf(C.out, ", \"streams\": %" PRIu64, C.tot.streams);
    }
    fprintf(C.out, ", \"handshakes\": %" PRIu64 ", \"closed\": %" PRIu64 ", \"errors\": %" PRIu64, C.tot.handshakes,
        C.tot.closed, C.tot.errors);
    if (!C.is_bulk) {
        fprintf(C.out, ", \"late_500\": %" PRIu64 ", \"late_200\": %" PRIu64 ", \"delay_ms\": ", C.tot.late_500,
            C.tot.late_200);
        drv_hist_print(C.out, C.hall, worst_run, worst95_run);
        fprintf(C.out,
            ", \"worst_viewer_p90\": %.3f, \"worst_viewer_p95\": %.3f, \"negative_delays\": %" PRIu64
            ", \"missing_groups\": %" PRIu64,
            worst_run, worst95_run, atomic_load(&C.negative_delays), atomic_load(&C.missing_groups));
    }
    fprintf(C.out, ", \"cpu_user_s\": %.3f, \"cpu_sys_s\": %.3f, \"socket_buffers\": {\"requested\": %d, \"send\": %d, \"recv\": %d}"
                   ", \"below_payload\": %" PRIu64 ", \"max_packet_received\": %zu, \"loop_status\": %d}\n",
        u, s, DRV_SOCKET_BUFFER, sndbuf, rcvbuf, atomic_load(&C.below_payload), counts.max_received, loop_status);
    fflush(C.out);
    if (loop_status != 0 || C.tot.errors != 0 || (C.is_bulk ? C.tot.bytes : C.tot.objects) == 0) {
        return 1;
    }
    return 0;
}
