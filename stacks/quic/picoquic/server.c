/* picoquic stack driver, server side (stacks/quic/PROTOCOL.md). Single-threaded on picoquic's packet loop. */
#include <inttypes.h>
#include <math.h>
#include <netinet/in.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include <picoquic.h>
#include <picoquic_packet_loop.h>
#include <picoquic_utils.h>

#include "common.h"

#ifndef DRV_BUILD
#define DRV_BUILD "unrecorded build"
#endif

/* Each due object marks every viewer's group stream active; picoquic pulls the bytes in prepare_to_send. */
#define FANOUT "per-viewer-active-stream"
#define MAX_LAG_US 30000000
#define ERR_REFUSED 1
#define ERR_TOO_FAR_BEHIND 2

typedef struct st_track_t track_t;
typedef struct st_viewer_t viewer_t;
typedef struct st_sub_t sub_t;
typedef struct st_ostream_t ostream_t;

/* One outgoing unidirectional stream: a group of one track, or the bulk stream (sub == NULL). */
struct st_ostream_t {
    ostream_t* next;
    ostream_t* prev;
    viewer_t* v;
    sub_t* sub;
    uint64_t stream_id;
    uint64_t next_obj; /* next object to write */
    uint64_t last_obj; /* last object of the group */
    size_t off;        /* bytes of next_obj already written */
    int active;
};

/* A viewer's subscription to one track. */
struct st_sub_t {
    viewer_t* v;
    track_t* t;
    uint16_t index; /* track index in the viewer's request */
    uint64_t start_group;
    ostream_t* cur; /* stream of the newest group */
    size_t slot;    /* position in t->subs */
};

/* One object clock, shared by every viewer of the same track shape. */
struct st_track_t {
    drv_track_spec_t spec;
    size_t payload;
    size_t obj_size;
    uint64_t next_id; /* next object to fall due */
    sub_t** subs;
    size_t nb_subs;
    size_t cap_subs;
};

struct st_viewer_t {
    picoquic_cnx_t* cnx;
    char* req; /* request line, while it is read */
    size_t req_len;
    int answered;
    int counted;
    int closing;              /* closed by the server */
    int failed;               /* counted in errors */
    int below;                /* counted in below_payload */
    size_t mtu;               /* packet size held for the connection */
    uint64_t control_id;      /* stream that carries the refusal */
    uint64_t refuse_until_us; /* refused: close once acknowledged or at this time */
    int nb_subs;
    sub_t subs[DRV_MAX_TRACKS];
    ostream_t* streams;
};

typedef struct {
    uint64_t objects;
    uint64_t streams;
    uint64_t bytes;
    uint64_t handshakes;
    uint64_t errors;
} counters_t;

static struct {
    picoquic_quic_t* quic;
    size_t max_payload;
    int stopping;
    uint64_t t0_us; /* loop clock at start */
    uint64_t t0_ns; /* CLOCK_REALTIME at start */
    uint64_t end_us;
    uint64_t next_report_us;
    int report_t;
    track_t* tracks[DRV_MAX_TRACKS];
    int nb_tracks;
    uint64_t viewers; /* connections with an accepted request */
    uint64_t below_payload;
    counters_t sec;
    counters_t tot;
    drv_cnx_counts_t cnx_counts;
    double cpu_u;
    double cpu_s;
    int tx_method;      /* as picoquic reports it when the loop is ready */
    char tx_reason[160];
} S;

static volatile sig_atomic_t stop_flag;

static void on_signal(int sig)
{
    (void)sig;
    stop_flag = 1;
}

static uint64_t due_us(const track_t* t, uint64_t i)
{
    return S.t0_us + (uint64_t)((double)i * 1e6 / t->spec.objects_per_s);
}

/* Send time is the object's due time on the realtime clock, so late objects keep it. */
static uint64_t stamp_ns(const track_t* t, uint64_t i)
{
    return S.t0_ns + (uint64_t)((double)i * 1e9 / t->spec.objects_per_s);
}

static void count_error(viewer_t* v)
{
    if (!v->failed) {
        v->failed = 1;
        S.sec.errors++;
    }
}

static void hold_packet_size(viewer_t* v)
{
    if (drv_hold_packet_size(v->cnx, v->mtu) && !v->below) {
        v->below = 1;
        S.below_payload++;
    }
}

static ostream_t* open_stream(viewer_t* v, sub_t* sub, uint64_t first, uint64_t last)
{
    ostream_t* o = (ostream_t*)calloc(1, sizeof(ostream_t));
    if (o == NULL) {
        return NULL;
    }
    o->v = v;
    o->sub = sub;
    o->stream_id = picoquic_get_next_local_stream_id(v->cnx, 1);
    o->next_obj = first;
    o->last_obj = last;
    /* Marking active creates the stream, so the next call gets a new id. */
    if (picoquic_mark_active_stream(v->cnx, o->stream_id, 1, o) != 0) {
        free(o);
        return NULL;
    }
    o->active = 1;
    o->next = v->streams;
    if (v->streams != NULL) {
        v->streams->prev = o;
    }
    v->streams = o;
    S.sec.streams++;
    return o;
}

static void free_stream(ostream_t* o)
{
    viewer_t* v = o->v;
    if (o->prev != NULL) {
        o->prev->next = o->next;
    }
    else {
        v->streams = o->next;
    }
    if (o->next != NULL) {
        o->next->prev = o->prev;
    }
    if (o->sub != NULL && o->sub->cur == o) {
        o->sub->cur = NULL;
    }
    picoquic_unlink_app_stream_ctx(v->cnx, o->stream_id);
    free(o);
}

/* Object i of track t falls due: open group streams at a boundary, wake every viewer's group stream. */
static void produce(track_t* t, uint64_t i)
{
    uint64_t g_size = t->spec.objects_per_group;
    uint64_t g = i / g_size;
    int is_first = (i % g_size) == 0;

    t->next_id = i + 1;
    for (size_t k = 0; k < t->nb_subs; k++) {
        sub_t* s = t->subs[k];
        ostream_t* o;
        if (g < s->start_group) {
            continue;
        }
        if (is_first && (s->cur = open_stream(s->v, s, i, i + g_size - 1)) == NULL) {
            count_error(s->v);
        }
        o = s->cur;
        if (o != NULL && o->last_obj >= i && !o->active) {
            picoquic_mark_active_stream(s->v->cnx, o->stream_id, 1, o);
            o->active = 1;
        }
    }
}

static int send_media(ostream_t* o, uint8_t* ctx, size_t space)
{
    track_t* t = o->sub->t;
    uint64_t last = (t->next_id - 1 < o->last_obj) ? t->next_id - 1 : o->last_obj;
    uint64_t avail = (o->next_obj > last) ? 0 : (last + 1 - o->next_obj) * t->obj_size - o->off;
    size_t n = (avail < space) ? (size_t)avail : space;
    int done = (n == avail);
    int fin = done && avail > 0 && last == o->last_obj;
    uint8_t* buf = picoquic_provide_stream_data_buffer(ctx, n, fin, !done);

    if (buf == NULL) {
        return -1;
    }
    S.sec.bytes += n;
    while (n > 0) {
        size_t k;
        if (o->off < DRV_HDR) {
            uint8_t h[DRV_HDR];
            drv_put_header(h, o->next_obj, stamp_ns(t, o->next_obj), (uint32_t)t->payload, o->sub->index);
            k = DRV_HDR - o->off;
            k = (k < n) ? k : n;
            memcpy(buf, h + o->off, k);
        }
        else {
            k = t->obj_size - o->off;
            k = (k < n) ? k : n;
            memset(buf, 0x30, k);
        }
        buf += k;
        n -= k;
        o->off += k;
        if (o->off == t->obj_size) {
            o->off = 0;
            o->next_obj++;
            S.sec.objects++;
        }
    }
    if (done) {
        o->active = 0;
    }
    if (fin) {
        free_stream(o);
    }
    return 0;
}

static int send_bulk(uint8_t* ctx, size_t space)
{
    uint8_t* buf = picoquic_provide_stream_data_buffer(ctx, space, 0, 1);
    if (buf == NULL) {
        return -1;
    }
    memset(buf, 0x30, space);
    S.sec.bytes += space;
    return 0;
}

static track_t* find_track(const drv_track_spec_t* spec, uint64_t now)
{
    track_t* t;
    for (int i = 0; i < S.nb_tracks; i++) {
        t = S.tracks[i];
        if (strcmp(t->spec.name, spec->name) == 0 && t->spec.rate_bps == spec->rate_bps &&
            t->spec.objects_per_s == spec->objects_per_s && t->spec.objects_per_group == spec->objects_per_group) {
            return t;
        }
    }
    if (S.nb_tracks >= DRV_MAX_TRACKS || (t = (track_t*)calloc(1, sizeof(track_t))) == NULL) {
        return NULL;
    }
    S.tracks[S.nb_tracks++] = t;
    t->spec = *spec;
    t->payload = drv_payload_size(spec);
    t->obj_size = DRV_HDR + t->payload;
    /* The clock runs from server start; the first object produced is the next one due. */
    t->next_id = (uint64_t)ceil((double)(now - S.t0_us) * spec->objects_per_s / 1e6);
    return t;
}

/* Drops the track shapes no viewer uses, so they stop waking the loop. */
static void retire_idle_tracks(void)
{
    for (int i = 0; i < S.nb_tracks;) {
        if (S.tracks[i]->nb_subs == 0) {
            free(S.tracks[i]->subs);
            free(S.tracks[i]);
            S.tracks[i] = S.tracks[--S.nb_tracks];
        }
        else {
            i++;
        }
    }
}

static int attach_media(viewer_t* v, const drv_request_t* req, uint64_t now, char* err, size_t err_len)
{
    track_t* tracks[DRV_MAX_TRACKS];
    for (int i = 0; i < req->nb_tracks; i++) {
        if ((tracks[i] = find_track(&req->tracks[i], now)) == NULL) {
            snprintf(err, err_len, "too many distinct tracks on this server");
            return -1;
        }
    }
    for (int i = 0; i < req->nb_tracks; i++) {
        track_t* t = tracks[i];
        sub_t* s = &v->subs[i];
        if (t->nb_subs == t->cap_subs) {
            size_t cap = (t->cap_subs == 0) ? 64 : 2 * t->cap_subs;
            sub_t** subs = (sub_t**)realloc(t->subs, cap * sizeof(sub_t*));
            if (subs == NULL) {
                snprintf(err, err_len, "out of memory");
                return -1;
            }
            t->subs = subs;
            t->cap_subs = cap;
        }
        s->v = v;
        s->t = t;
        s->index = (uint16_t)i;
        s->start_group = (t->next_id + t->spec.objects_per_group - 1) / t->spec.objects_per_group;
        s->slot = t->nb_subs;
        t->subs[t->nb_subs++] = s;
        v->nb_subs = i + 1;
    }
    return 0;
}

/* Stops sending to a viewer: leaves its tracks and drops its streams. */
static void viewer_detach(viewer_t* v)
{
    for (int i = 0; i < v->nb_subs; i++) {
        sub_t* s = &v->subs[i];
        track_t* t = s->t;
        t->subs[s->slot] = t->subs[--t->nb_subs];
        t->subs[s->slot]->slot = s->slot;
    }
    v->nb_subs = 0;
    while (v->streams != NULL) {
        free_stream(v->streams);
    }
    if (v->counted) {
        v->counted = 0;
        S.viewers--;
    }
}

static void viewer_close(viewer_t* v, uint64_t error)
{
    v->closing = 1;
    viewer_detach(v);
    picoquic_close(v->cnx, error);
}

/* Sends a refusal and closes with application error 1 once it is acknowledged, or after 1 s. */
static void refuse(viewer_t* v, uint64_t stream_id, const char* err)
{
    char ans[256];
    int n = snprintf(ans, sizeof(ans), "{\"ok\": false, \"error\": \"%s\"}\n", err);
    uint64_t now = picoquic_get_quic_time(S.quic);
    viewer_detach(v);
    picoquic_add_to_stream(v->cnx, stream_id, (uint8_t*)ans, (size_t)n, 1);
    v->control_id = stream_id;
    v->refuse_until_us = now + 1000000;
    picoquic_set_app_wake_time(v->cnx, now + 1000);
    count_error(v);
}

static void on_request(viewer_t* v, uint64_t stream_id)
{
    drv_request_t req;
    char err[128];
    char ans[256];
    int n;
    uint64_t now = picoquic_get_quic_time(S.quic);

    v->answered = 1;
    err[0] = 0;
    if (drv_parse_request(v->req, v->req_len, &req, err, sizeof(err)) == 0 &&
        (req.is_bulk || attach_media(v, &req, now, err, sizeof(err)) == 0)) {
        n = snprintf(ans, sizeof(ans), "{\"ok\": true, \"stack\": \"picoquic\", \"fanout\": \"%s\", \"server_time_ns\": %" PRIu64 "}\n",
            FANOUT, drv_realtime_ns());
        picoquic_add_to_stream(v->cnx, stream_id, (uint8_t*)ans, (size_t)n, 1);
        v->counted = 1;
        S.viewers++;
        if (req.is_bulk && open_stream(v, NULL, 0, 0) == NULL) {
            count_error(v);
        }
        return;
    }
    refuse(v, stream_id, err);
    retire_idle_tracks();
}

static void on_control_data(viewer_t* v, uint64_t stream_id, const uint8_t* bytes, size_t len)
{
    const uint8_t* nl;
    if (v->answered) {
        return;
    }
    if (v->req == NULL && (v->req = (char*)malloc(DRV_MAX_LINE)) == NULL) {
        return;
    }
    nl = memchr(bytes, '\n', len);
    if (nl != NULL) {
        len = (size_t)(nl - bytes);
    }
    if (v->req_len + len >= DRV_MAX_LINE) {
        v->answered = 1;
        refuse(v, stream_id, "request too long");
        return;
    }
    memcpy(v->req + v->req_len, bytes, len);
    v->req_len += len;
    if (nl != NULL) {
        on_request(v, stream_id);
        free(v->req);
        v->req = NULL;
    }
}

/* Oldest object of this subscription not yet put into a packet, or UINT64_MAX if none is pending. */
static uint64_t oldest_pending(const sub_t* s)
{
    uint64_t oldest = UINT64_MAX;
    for (ostream_t* o = s->v->streams; o != NULL; o = o->next) {
        if (o->sub == s && o->next_obj < oldest) {
            oldest = o->next_obj;
        }
    }
    return (oldest == UINT64_MAX || oldest >= s->t->next_id) ? UINT64_MAX : oldest;
}

static void close_late_viewers(uint64_t now)
{
    for (int i = 0; i < S.nb_tracks; i++) {
        track_t* t = S.tracks[i];
        size_t k = 0;
        while (k < t->nb_subs) {
            sub_t* s = t->subs[k];
            uint64_t oldest = oldest_pending(s);
            if (oldest != UINT64_MAX && now > due_us(t, oldest) + MAX_LAG_US) {
                count_error(s->v);
                viewer_close(s->v, ERR_TOO_FAR_BEHIND); /* removes s from t->subs */
            }
            else {
                k++;
            }
        }
    }
    retire_idle_tracks();
}

static int server_cb(picoquic_cnx_t* cnx, uint64_t stream_id, uint8_t* bytes, size_t length,
    picoquic_call_back_event_t event, void* callback_ctx, void* stream_ctx)
{
    viewer_t* v = (viewer_t*)callback_ctx;

    if (v == NULL) {
        if ((v = (viewer_t*)calloc(1, sizeof(viewer_t))) == NULL) {
            return -1;
        }
        v->cnx = cnx;
        picoquic_set_callback(cnx, server_cb, v);
    }
    switch (event) {
    case picoquic_callback_almost_ready:
    case picoquic_callback_ready:
        if (v->mtu == 0) {
            v->mtu = drv_packet_size_target(cnx, S.max_payload);
        }
        (void)drv_hold_packet_size(cnx, v->mtu);
        if (event == picoquic_callback_ready) {
            S.sec.handshakes++;
        }
        break;
    case picoquic_callback_stream_data:
    case picoquic_callback_stream_fin:
        if ((stream_id & 3) == 0 && !v->closing) {
            on_control_data(v, stream_id, bytes, length);
        }
        break;
    case picoquic_callback_prepare_to_send:
        if (stream_ctx == NULL) {
            return (picoquic_provide_stream_data_buffer(bytes, 0, 0, 0) == NULL) ? -1 : 0;
        }
        hold_packet_size(v);
        return (((ostream_t*)stream_ctx)->sub != NULL) ? send_media((ostream_t*)stream_ctx, bytes, length)
                                                     : send_bulk(bytes, length);
    case picoquic_callback_stop_sending:
        if (stream_ctx != NULL) {
            free_stream((ostream_t*)stream_ctx);
            picoquic_reset_stream(cnx, stream_id, 0);
        }
        break;
    case picoquic_callback_app_wakeup:
        if (v->refuse_until_us != 0 && !v->closing) {
            uint64_t now = picoquic_get_quic_time(S.quic);
            if (drv_stream_done(cnx, v->control_id) || now >= v->refuse_until_us) {
                viewer_close(v, ERR_REFUSED);
            }
            else {
                picoquic_set_app_wake_time(cnx, now + 1000);
            }
        }
        break;
    case picoquic_callback_close:
    case picoquic_callback_application_close:
    case picoquic_callback_stateless_reset:
        /* A client's close with application code 0 is the normal end of a viewer. */
        if (!v->closing && !S.stopping &&
            (event != picoquic_callback_application_close || picoquic_get_application_error(cnx) != 0)) {
            count_error(v);
        }
        viewer_detach(v);
        retire_idle_tracks();
        drv_add_cnx_counts(cnx, &S.cnx_counts);
        free(v->req);
        free(v);
        /* picoquic's null callback fails every event, which would stop the loop. */
        picoquic_set_app_wake_time(cnx, 0);
        picoquic_set_callback(cnx, NULL, NULL);
        break;
    default:
        break;
    }
    return 0;
}

static void report(void)
{
    double u, s;
    drv_cpu(&u, &s);
    S.report_t++;
    printf("{\"t\": %d, \"viewers\": %" PRIu64 ", \"objects_written\": %" PRIu64 ", \"streams_opened\": %" PRIu64
           ", \"bytes\": %" PRIu64 ", \"handshakes\": %" PRIu64 ", \"errors\": %" PRIu64
           ", \"cpu_user_s\": %.3f, \"cpu_sys_s\": %.3f}\n",
        S.report_t, S.viewers, S.sec.objects, S.sec.streams, S.sec.bytes, S.sec.handshakes, S.sec.errors,
        u - S.cpu_u, s - S.cpu_s);
    fflush(stdout);
    S.cpu_u = u;
    S.cpu_s = s;
    S.tot.objects += S.sec.objects;
    S.tot.streams += S.sec.streams;
    S.tot.bytes += S.sec.bytes;
    S.tot.handshakes += S.sec.handshakes;
    S.tot.errors += S.sec.errors;
    memset(&S.sec, 0, sizeof(S.sec));
}

static int loop_cb(picoquic_quic_t* quic, picoquic_packet_loop_cb_enum mode, void* ctx, void* arg)
{
    if (mode == picoquic_packet_loop_ready) {
        picoquic_network_thread_ctx_t* thread = (picoquic_network_thread_ctx_t*)ctx;
        ((picoquic_packet_loop_options_t*)arg)->do_time_check = 1;
        S.tx_method = thread->tx_method;
        snprintf(S.tx_reason, sizeof(S.tx_reason), "%s", thread->tx_method_reason);
    }
    else if (mode == picoquic_packet_loop_time_check) {
        packet_loop_time_check_arg_t* tc = (packet_loop_time_check_arg_t*)arg;
        uint64_t now = tc->current_time;
        uint64_t next;
        int produced = 0;

        if (now >= S.next_report_us) {
            close_late_viewers(now);
            report();
            S.next_report_us += 1000000;
        }
        if (stop_flag || (S.end_us != 0 && now >= S.end_us)) {
            return PICOQUIC_NO_ERROR_TERMINATE_PACKET_LOOP;
        }
        next = S.next_report_us;
        if (S.end_us != 0 && S.end_us < next) {
            next = S.end_us;
        }
        for (int i = 0; i < S.nb_tracks; i++) {
            track_t* t = S.tracks[i];
            while (due_us(t, t->next_id) <= now) {
                produce(t, t->next_id);
                produced = 1;
            }
            if (due_us(t, t->next_id) < next) {
                next = due_us(t, t->next_id);
            }
        }
        /* Streams just marked active are sent without waiting. */
        if (produced || next <= now) {
            tc->delta_t = 0;
        }
        else if ((int64_t)(next - now) < tc->delta_t) {
            tc->delta_t = (int64_t)(next - now);
        }
    }
    return 0;
}

static void usage(void)
{
    fprintf(stderr, "usage: server --port P --cert C --key K [--cc NAME] [--max-udp-payload B] [--cores N] [--seconds S]\n"
                    "              [--af-xdp]\n");
    exit(2);
}

/* JSON string of text, with quotes, backslashes and control characters replaced by '?'. */
static void print_json_string(const char* text)
{
    putchar('"');
    for (const char* c = text; *c != 0; c++) {
        putchar((*c == '"' || *c == '\\' || (unsigned char)*c < 0x20) ? '?' : *c);
    }
    putchar('"');
}

int main(int argc, char** argv)
{
    int port = 0;
    const char* cert = NULL;
    const char* key = NULL;
    const char* cc = DRV_DEFAULT_CC;
    long cores = 1;
    double seconds = 0;
    int af_xdp = 0;
    picoquic_packet_loop_param_t param = { 0 };
    picoquic_network_thread_ctx_t thread = { 0 };
    int sndbuf, rcvbuf;
    double u, s;
    uint64_t now;

    S.max_payload = DRV_DEFAULT_PAYLOAD;
    for (int i = 1; i < argc; i++) {
        if (strcmp(argv[i], "--port") == 0) {
            port = atoi(drv_optarg(argc, argv, &i));
        }
        else if (strcmp(argv[i], "--cert") == 0) {
            cert = drv_optarg(argc, argv, &i);
        }
        else if (strcmp(argv[i], "--key") == 0) {
            key = drv_optarg(argc, argv, &i);
        }
        else if (strcmp(argv[i], "--cc") == 0) {
            cc = drv_optarg(argc, argv, &i);
        }
        else if (strcmp(argv[i], "--max-udp-payload") == 0) {
            S.max_payload = (size_t)atol(drv_optarg(argc, argv, &i));
        }
        else if (strcmp(argv[i], "--cores") == 0) {
            cores = atol(drv_optarg(argc, argv, &i));
        }
        else if (strcmp(argv[i], "--seconds") == 0) {
            seconds = atof(drv_optarg(argc, argv, &i));
        }
        else if (strcmp(argv[i], "--af-xdp") == 0) {
            af_xdp = 1;
        }
        else {
            usage();
        }
    }
    if (port <= 0 || port > 65535 || cert == NULL || key == NULL) {
        usage();
    }
    if (cores != 1) {
        fprintf(stderr, "this driver runs picoquic single-threaded: --cores must be 1 (run a server per core instead)\n");
        return 2;
    }
    if (S.max_payload < 1200 || S.max_payload > PICOQUIC_MAX_PACKET_SIZE) {
        fprintf(stderr, "--max-udp-payload must be 1200..%d\n", PICOQUIC_MAX_PACKET_SIZE);
        return 2;
    }

    picoquic_register_all_congestion_control_algorithms();
    now = picoquic_current_time();
    S.quic = picoquic_create(DRV_MAX_CNX, cert, key, NULL, DRV_ALPN, server_cb, NULL, NULL, NULL, NULL, now, NULL,
        NULL, NULL, 0);
    if (S.quic == NULL) {
        fprintf(stderr, "cannot create the QUIC context (check --cert and --key)\n");
        return 1;
    }
    if (picoquic_set_default_congestion_algorithm_by_name(S.quic, cc) != 0) {
        fprintf(stderr, "unknown congestion controller: %s\n", cc);
        return 2;
    }
    drv_transport_settings(S.quic, S.max_payload);
    drv_socket_buffers(AF_INET, &sndbuf, &rcvbuf);

    S.t0_us = picoquic_current_time();
    S.t0_ns = drv_realtime_ns();
    S.next_report_us = S.t0_us + 1000000;
    S.end_us = (seconds > 0) ? S.t0_us + (uint64_t)(seconds * 1e6) : 0;
    signal(SIGINT, on_signal);
    signal(SIGTERM, on_signal);

    param.local_port = (uint16_t)port;
    param.local_af = 0;
    param.socket_buffer_size = DRV_SOCKET_BUFFER;
    /* picoquic's AF_XDP send path; sendmsg where it cannot open or send. */
    param.use_af_xdp = af_xdp;
    thread.quic = S.quic;
    thread.param = &param;
    thread.loop_callback = loop_cb;
    thread.loop_callback_ctx = &thread;
    (void)picoquic_packet_loop_v3((void*)&thread);

    /* Freeing the context closes the remaining connections, which adds their packet counts. */
    S.stopping = 1;
    picoquic_free(S.quic);
    drv_cpu(&u, &s);
    printf("{\"summary\": true, \"stack\": \"picoquic\", \"version\": \"picoquic %s; %s\", \"fanout\": \"%s\""
           ", \"seconds\": %.3f, \"objects_written\": %" PRIu64 ", \"streams_opened\": %" PRIu64 ", \"bytes\": %" PRIu64
           ", \"handshakes\": %" PRIu64 ", \"errors\": %" PRIu64 ", \"cpu_user_s\": %.3f, \"cpu_sys_s\": %.3f"
           ", \"settings\": {\"port\": %d, \"cc\": \"%s\", \"max_udp_payload\": %zu, \"cores\": %ld, \"seconds\": %g"
           ", \"af_xdp\": %s}"
           ", \"socket_buffers\": {\"requested\": %d, \"send\": %d, \"recv\": %d}, \"below_payload\": %" PRIu64
           ", \"udp_datagrams\": %" PRIu64 ", \"udp_bytes\": %" PRIu64 ", \"lost_packets\": %" PRIu64
           ", \"udp_max_payload_sent\": %zu, \"loop_status\": %d, \"tx_method\": ",
        PICOQUIC_VERSION, DRV_BUILD, FANOUT, (double)(picoquic_current_time() - S.t0_us) / 1e6,
        S.tot.objects + S.sec.objects, S.tot.streams + S.sec.streams, S.tot.bytes + S.sec.bytes,
        S.tot.handshakes + S.sec.handshakes, S.tot.errors + S.sec.errors, u, s,
        port, cc, S.max_payload, cores, seconds, af_xdp ? "true" : "false", DRV_SOCKET_BUFFER, sndbuf, rcvbuf,
        S.below_payload, S.cnx_counts.datagrams, S.cnx_counts.bytes, S.cnx_counts.lost, S.cnx_counts.max_sent,
        thread.return_code);
    print_json_string(picoquic_tx_method_to_string(S.tx_method));
    fputs(", \"tx_method_reason\": ", stdout);
    print_json_string(S.tx_reason);
    fputs("}\n", stdout);
    fflush(stdout);
    return (thread.return_code == 0) ? 0 : 1;
}
