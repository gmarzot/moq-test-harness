#include "common.h"

#include <ctype.h>
#include <math.h>
#include <stdlib.h>
#include <string.h>
#include <sys/resource.h>
#include <time.h>

#include <netinet/in.h>
#include <sys/socket.h>
#include <unistd.h>

#include <picoquic.h>
#include <picoquic_internal.h>

/* Minimal JSON reader: enough for the request and the answer, unknown members skipped. */
typedef struct {
    const char* p;
    const char* end;
} jcur_t;

static void jws(jcur_t* c)
{
    while (c->p < c->end && (*c->p == ' ' || *c->p == '\t' || *c->p == '\n' || *c->p == '\r')) {
        c->p++;
    }
}

static int jlit(jcur_t* c, char ch)
{
    jws(c);
    if (c->p < c->end && *c->p == ch) {
        c->p++;
        return 1;
    }
    return 0;
}

static int jstr(jcur_t* c, char* out, size_t out_len)
{
    size_t n = 0;
    jws(c);
    if (c->p >= c->end || *c->p != '"') {
        return -1;
    }
    c->p++;
    while (c->p < c->end && *c->p != '"') {
        char ch = *c->p++;
        if (ch == '\\') {
            if (c->p >= c->end) {
                return -1;
            }
            ch = *c->p++;
            if (ch == 'u') {
                if (c->end - c->p < 4) {
                    return -1;
                }
                c->p += 4;
                ch = '?';
            }
        }
        if (out != NULL && n + 1 < out_len) {
            out[n++] = ch;
        }
    }
    if (c->p >= c->end) {
        return -1;
    }
    c->p++;
    if (out != NULL && out_len > 0) {
        out[n] = 0;
    }
    return 0;
}

/* A number or a literal (true, false, null). */
static int jword(jcur_t* c, char* out, size_t out_len)
{
    size_t n = 0;
    jws(c);
    while (c->p < c->end && (isalnum((unsigned char)*c->p) || *c->p == '-' || *c->p == '+' || *c->p == '.')) {
        if (n + 1 < out_len) {
            out[n++] = *c->p;
        }
        c->p++;
    }
    out[n] = 0;
    return (n > 0) ? 0 : -1;
}

static int jnum(jcur_t* c, double* v)
{
    char w[64];
    char* e;
    if (jword(c, w, sizeof(w)) != 0) {
        return -1;
    }
    *v = strtod(w, &e);
    return (*e == 0) ? 0 : -1;
}

static int jskip(jcur_t* c, int depth)
{
    char w[64];
    jws(c);
    if (c->p >= c->end || depth > 32) {
        return -1;
    }
    if (*c->p == '"') {
        return jstr(c, NULL, 0);
    }
    if (*c->p == '{' || *c->p == '[') {
        int is_obj = (*c->p == '{');
        char closer = is_obj ? '}' : ']';
        c->p++;
        if (jlit(c, closer)) {
            return 0;
        }
        do {
            if (is_obj && (jstr(c, NULL, 0) != 0 || !jlit(c, ':'))) {
                return -1;
            }
            if (jskip(c, depth + 1) != 0) {
                return -1;
            }
        } while (jlit(c, ','));
        return jlit(c, closer) ? 0 : -1;
    }
    return jword(c, w, sizeof(w));
}

typedef int (*jmember_fn)(jcur_t* c, const char* key, void* ctx);

/* Calls fn for each member with the cursor on its value; fn consumes the value. */
static int jobject(jcur_t* c, jmember_fn fn, void* ctx)
{
    char key[64];
    if (!jlit(c, '{')) {
        return -1;
    }
    if (jlit(c, '}')) {
        return 0;
    }
    do {
        if (jstr(c, key, sizeof(key)) != 0 || !jlit(c, ':') || fn(c, key, ctx) != 0) {
            return -1;
        }
    } while (jlit(c, ','));
    return jlit(c, '}') ? 0 : -1;
}

static int track_member(jcur_t* c, const char* key, void* ctx)
{
    drv_track_spec_t* t = (drv_track_spec_t*)ctx;
    double v;
    if (strcmp(key, "name") == 0) {
        return jstr(c, t->name, sizeof(t->name));
    }
    if (strcmp(key, "rate_bps") == 0) {
        return jnum(c, &t->rate_bps);
    }
    if (strcmp(key, "objects_per_s") == 0) {
        return jnum(c, &t->objects_per_s);
    }
    if (strcmp(key, "objects_per_group") == 0) {
        if (jnum(c, &v) != 0 || v < 1 || v > 1e9) {
            return -1;
        }
        t->objects_per_group = (uint64_t)v;
        return 0;
    }
    return jskip(c, 0);
}

static int request_member(jcur_t* c, const char* key, void* ctx)
{
    drv_request_t* r = (drv_request_t*)ctx;
    if (strcmp(key, "version") == 0) {
        double v;
        if (jnum(c, &v) != 0) {
            return -1;
        }
        r->version = (int)v;
        return 0;
    }
    if (strcmp(key, "mode") == 0) {
        char m[16];
        if (jstr(c, m, sizeof(m)) != 0) {
            return -1;
        }
        r->is_bulk = (strcmp(m, "bulk") == 0) ? 1 : (strcmp(m, "media") == 0) ? 0 : -1;
        return 0;
    }
    if (strcmp(key, "tracks") == 0) {
        if (!jlit(c, '[')) {
            return -1;
        }
        if (jlit(c, ']')) {
            return 0;
        }
        do {
            drv_track_spec_t* t;
            if (r->nb_tracks >= DRV_MAX_TRACKS) {
                return -1;
            }
            t = &r->tracks[r->nb_tracks++];
            memset(t, 0, sizeof(*t));
            if (jobject(c, track_member, t) != 0) {
                return -1;
            }
        } while (jlit(c, ','));
        return jlit(c, ']') ? 0 : -1;
    }
    return jskip(c, 0);
}

int drv_parse_request(const char* s, size_t len, drv_request_t* req, char* err, size_t err_len)
{
    jcur_t c = { s, s + len };
    memset(req, 0, sizeof(*req));
    req->is_bulk = -2;
    if (jobject(&c, request_member, req) != 0) {
        snprintf(err, err_len, "malformed request");
        return -1;
    }
    if (req->version != 1) {
        snprintf(err, err_len, "unsupported version");
        return -1;
    }
    if (req->is_bulk < 0) {
        snprintf(err, err_len, "mode must be media or bulk");
        return -1;
    }
    if (!req->is_bulk) {
        if (req->nb_tracks == 0) {
            snprintf(err, err_len, "media request without tracks");
            return -1;
        }
        for (int i = 0; i < req->nb_tracks; i++) {
            drv_track_spec_t* t = &req->tracks[i];
            if (!(t->objects_per_s > 0 && t->objects_per_s <= 100000) || t->objects_per_group < 1 ||
                !(t->rate_bps >= 0 && t->rate_bps / 8 / t->objects_per_s < 1e9)) {
                snprintf(err, err_len, "track %d: invalid rate_bps, objects_per_s or objects_per_group", i);
                return -1;
            }
        }
    }
    return 0;
}

typedef struct {
    int ok;
    char* err;
    size_t err_len;
} answer_t;

static int answer_member(jcur_t* c, const char* key, void* ctx)
{
    answer_t* a = (answer_t*)ctx;
    if (strcmp(key, "ok") == 0) {
        char w[8];
        if (jword(c, w, sizeof(w)) != 0) {
            return -1;
        }
        a->ok = (strcmp(w, "true") == 0);
        return 0;
    }
    if (strcmp(key, "error") == 0) {
        return jstr(c, a->err, a->err_len);
    }
    return jskip(c, 0);
}

int drv_parse_answer(const char* s, size_t len, int* ok, char* err, size_t err_len)
{
    jcur_t c = { s, s + len };
    answer_t a = { 0, err, err_len };
    err[0] = 0;
    if (jobject(&c, answer_member, &a) != 0) {
        snprintf(err, err_len, "malformed answer");
        return -1;
    }
    *ok = a.ok;
    return 0;
}

size_t drv_payload_size(const drv_track_spec_t* t)
{
    long p = lround(t->rate_bps / 8.0 / t->objects_per_s) - DRV_HDR;
    return (p > 0) ? (size_t)p : 0;
}

void drv_put_header(uint8_t* h, uint64_t id, uint64_t send_ns, uint32_t len, uint16_t track)
{
    for (int i = 0; i < 8; i++) {
        h[i] = (uint8_t)(id >> (56 - 8 * i));
        h[8 + i] = (uint8_t)(send_ns >> (56 - 8 * i));
    }
    for (int i = 0; i < 4; i++) {
        h[16 + i] = (uint8_t)(len >> (24 - 8 * i));
    }
    h[20] = (uint8_t)(track >> 8);
    h[21] = (uint8_t)track;
    h[22] = 0;
    h[23] = 0;
}

uint64_t drv_get_be64(const uint8_t* p)
{
    uint64_t v = 0;
    for (int i = 0; i < 8; i++) {
        v = (v << 8) | p[i];
    }
    return v;
}

uint32_t drv_get_be32(const uint8_t* p)
{
    return ((uint32_t)p[0] << 24) | ((uint32_t)p[1] << 16) | ((uint32_t)p[2] << 8) | p[3];
}

uint64_t drv_realtime_ns(void)
{
    struct timespec ts;
    clock_gettime(CLOCK_REALTIME, &ts);
    return (uint64_t)ts.tv_sec * 1000000000ull + (uint64_t)ts.tv_nsec;
}

void drv_cpu(double* user_s, double* sys_s)
{
    struct rusage ru;
    getrusage(RUSAGE_SELF, &ru);
    *user_s = (double)ru.ru_utime.tv_sec + ru.ru_utime.tv_usec / 1e6;
    *sys_s = (double)ru.ru_stime.tv_sec + ru.ru_stime.tv_usec / 1e6;
}

void drv_hist_add(drv_hist_t* h, uint64_t us)
{
    size_t i;
    if (us < DRV_HIST_LINEAR) {
        i = (size_t)us;
    }
    else {
        int e = 63 - __builtin_clzll(us);
        if (e > 37) {
            e = 37;
            us = (2ull << 37) - 1;
        }
        i = DRV_HIST_LINEAR + (size_t)(e - 10) * 128 + (size_t)((us >> (e - 7)) & 127);
    }
    h->bins[i]++;
    h->n++;
    if (us > h->max_us) {
        h->max_us = us;
    }
}

static double hist_bin_us(size_t i)
{
    size_t k;
    int e;
    if (i < DRV_HIST_LINEAR) {
        return (double)i;
    }
    k = i - DRV_HIST_LINEAR;
    e = 10 + (int)(k / 128);
    return (double)((128 + k % 128) << (e - 7)) + (double)(1ull << (e - 7)) / 2;
}

static double hist_pct_ms(const drv_hist_t* h, double p)
{
    uint64_t rank = (uint64_t)ceil(p * (double)h->n);
    uint64_t sum = 0;
    if (rank < 1) {
        rank = 1;
    }
    for (size_t i = 0; i < DRV_HIST_BINS; i++) {
        sum += h->bins[i];
        if (sum >= rank) {
            double us = hist_bin_us(i);
            return ((us < (double)h->max_us) ? us : (double)h->max_us) / 1000.0;
        }
    }
    return (double)h->max_us / 1000.0;
}

void drv_hist_merge(drv_hist_t* dst, const drv_hist_t* src)
{
    for (size_t i = 0; i < DRV_HIST_BINS; i++) {
        dst->bins[i] += src->bins[i];
    }
    dst->n += src->n;
    if (src->max_us > dst->max_us) {
        dst->max_us = src->max_us;
    }
}

void drv_hist_print(FILE* f, const drv_hist_t* h, double worst_viewer_p90_ms, double worst_viewer_p95_ms)
{
    if (h->n == 0) {
        fputs("null", f);
        return;
    }
    fprintf(f,
        "{\"p50\": %.3f, \"p90\": %.3f, \"p99\": %.3f, \"max\": %.3f, \"worst_viewer_p90\": %.3f"
        ", \"worst_viewer_p95\": %.3f}",
        hist_pct_ms(h, 0.50), hist_pct_ms(h, 0.90), hist_pct_ms(h, 0.99), (double)h->max_us / 1000.0,
        worst_viewer_p90_ms, worst_viewer_p95_ms);
}

void drv_vhist_add(drv_vhist_t* h, uint64_t us)
{
    size_t i;
    if (us < 64) {
        i = (size_t)us;
    }
    else {
        int e = 63 - __builtin_clzll(us);
        if (e > 37) {
            e = 37;
            us = (2ull << 37) - 1;
        }
        i = 64 + (size_t)(e - 6) * 16 + (size_t)((us >> (e - 4)) & 15);
    }
    h->bins[i]++;
    h->n++;
}

double drv_vhist_pct_ms(const drv_vhist_t* h, double p)
{
    uint64_t rank = (uint64_t)ceil(p * (double)h->n);
    uint64_t sum = 0;
    for (size_t i = 0; i < DRV_VHIST_BINS; i++) {
        sum += h->bins[i];
        if (sum >= rank && sum > 0) {
            size_t k;
            int e;
            if (i < 64) {
                return (double)i / 1000.0;
            }
            k = i - 64;
            e = 6 + (int)(k / 16);
            return ((double)((16 + k % 16) << (e - 4)) + (double)(1ull << (e - 4)) / 2) / 1000.0;
        }
    }
    return 0;
}

void drv_transport_settings(picoquic_quic_t* quic, size_t max_payload)
{
    picoquic_tp_t tp = *picoquic_get_default_tp(quic);
    tp.initial_max_stream_data_bidi_local = DRV_STREAM_WINDOW;
    tp.initial_max_stream_data_bidi_remote = DRV_STREAM_WINDOW;
    tp.initial_max_stream_data_uni = DRV_STREAM_WINDOW;
    tp.initial_max_data = DRV_CNX_WINDOW;
    tp.initial_max_streams_uni = DRV_MAX_UNI_STREAMS;
    picoquic_set_default_tp(quic, &tp);
    /* picoquic then keeps the connection window this far ahead of the data received. */
    picoquic_set_max_data_control(quic, DRV_CNX_WINDOW);
    /* picoquic advertises mtu_max as max_udp_payload_size; it must not cap max_payload. */
    picoquic_set_mtu_max(quic, (uint32_t)max_payload + 28);
    picoquic_set_default_pmtud_policy(quic, picoquic_pmtud_blocked);
    /* Odd priorities are served first in, first out. */
    picoquic_set_default_priority(quic, PICOQUIC_DEFAULT_STREAM_PRIORITY);
    picoquic_set_cookie_mode(quic, 0);
    picoquic_set_max_half_open_retry_threshold(quic, UINT32_MAX);
}

void drv_socket_buffers(int af, int* snd, int* rcv)
{
    int size = DRV_SOCKET_BUFFER;
    socklen_t len = sizeof(int);
    int fd = socket(af, SOCK_DGRAM, IPPROTO_UDP);
    *snd = *rcv = 0;
    if (fd < 0) {
        return;
    }
    (void)setsockopt(fd, SOL_SOCKET, SO_SNDBUF, &size, sizeof(size));
    (void)setsockopt(fd, SOL_SOCKET, SO_RCVBUF, &size, sizeof(size));
    (void)getsockopt(fd, SOL_SOCKET, SO_SNDBUF, snd, &len);
    len = sizeof(int);
    (void)getsockopt(fd, SOL_SOCKET, SO_RCVBUF, rcv, &len);
    close(fd);
}

size_t drv_packet_size_target(picoquic_cnx_t* cnx, size_t max_payload)
{
    picoquic_tp_t const* rtp = picoquic_get_transport_parameters(cnx, 0);
    if (rtp != NULL && rtp->max_packet_size > 0 && rtp->max_packet_size < max_payload) {
        return rtp->max_packet_size;
    }
    return max_payload;
}

int drv_hold_packet_size(picoquic_cnx_t* cnx, size_t mtu)
{
    int was_below = 0;
    for (int i = 0; i < cnx->nb_paths; i++) {
        if (cnx->path[i]->send_mtu < mtu) {
            cnx->path[i]->send_mtu = mtu;
            cnx->path[i]->send_mtu_max_tried = mtu;
            was_below = 1;
        }
    }
    return was_below;
}

void drv_add_cnx_counts(picoquic_cnx_t* cnx, drv_cnx_counts_t* c)
{
    c->datagrams += cnx->nb_packets_sent;
    for (int i = 0; i < cnx->nb_paths; i++) {
        c->bytes += cnx->path[i]->bytes_sent;
        c->lost += cnx->path[i]->nb_losses_found;
    }
    if (cnx->max_mtu_sent > c->max_sent) {
        c->max_sent = cnx->max_mtu_sent;
    }
    if (cnx->max_mtu_received > c->max_received) {
        c->max_received = cnx->max_mtu_received;
    }
}

int drv_stream_done(picoquic_cnx_t* cnx, uint64_t stream_id)
{
    picoquic_stream_head_t* stream = picoquic_find_stream(cnx, stream_id);
    return stream == NULL || (stream->fin_sent && picoquic_is_cnx_backlog_empty(cnx));
}

const char* drv_optarg(int argc, char** argv, int* i)
{
    if (*i + 1 >= argc) {
        fprintf(stderr, "%s needs a value\n", argv[*i]);
        exit(2);
    }
    return argv[++*i];
}
