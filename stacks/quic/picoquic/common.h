/* Shared by the picoquic driver's server and client (stacks/quic/PROTOCOL.md). */
#ifndef DRV_COMMON_H
#define DRV_COMMON_H

#include <stddef.h>
#include <stdint.h>
#include <stdio.h>

#define DRV_ALPN "moq-stack-bench"
#define DRV_HDR 24
#define DRV_MAX_TRACKS 16
#define DRV_MAX_LINE 4096
#define DRV_DEFAULT_PAYLOAD 1452
#define DRV_DEFAULT_CC "bbr"
#define DRV_MAX_CNX 65536
#define DRV_QUIC_V1 0x00000001u
#define DRV_SOCKET_BUFFER (8 << 20)
#define DRV_STREAM_WINDOW (16ull << 20)
#define DRV_CNX_WINDOW (64ull << 20)
#define DRV_MAX_UNI_STREAMS 10000

typedef struct {
    char name[64];
    double rate_bps;
    double objects_per_s;
    uint64_t objects_per_group;
} drv_track_spec_t;

typedef struct {
    int version;
    int is_bulk;
    int nb_tracks;
    drv_track_spec_t tracks[DRV_MAX_TRACKS];
} drv_request_t;

/* Both return 0 on success, else -1 with a reason in err. */
int drv_parse_request(const char* s, size_t len, drv_request_t* req, char* err, size_t err_len);
int drv_parse_answer(const char* s, size_t len, int* ok, char* err, size_t err_len);

/* Object payload bytes: round(rate / 8 / objects_per_s) - 24, at least 0. */
size_t drv_payload_size(const drv_track_spec_t* t);

void drv_put_header(uint8_t* h, uint64_t id, uint64_t send_ns, uint32_t len, uint16_t track);
uint64_t drv_get_be64(const uint8_t* p);
uint32_t drv_get_be32(const uint8_t* p);

uint64_t drv_realtime_ns(void);
void drv_cpu(double* user_s, double* sys_s);

/* Delay histogram in microseconds: exact below 1024 us, then 128 bins per octave (< 1 % error). */
#define DRV_HIST_LINEAR 1024
#define DRV_HIST_BINS (DRV_HIST_LINEAR + 28 * 128)
typedef struct {
    uint64_t n;
    uint64_t max_us;
    uint64_t bins[DRV_HIST_BINS];
} drv_hist_t;

void drv_hist_add(drv_hist_t* h, uint64_t us);
void drv_hist_merge(drv_hist_t* dst, const drv_hist_t* src);
/* Prints "delay_ms": p50, p90, p99, max, worst_viewer_p90 and worst_viewer_p95 in ms, or null if empty. */
void drv_hist_print(FILE* f, const drv_hist_t* h, double worst_viewer_p90_ms, double worst_viewer_p95_ms);

/* Compact per-viewer delay histogram: exact below 64 us, then 16 bins per octave (< 4 % error). */
#define DRV_VHIST_BINS (64 + 32 * 16)
typedef struct {
    uint32_t n;
    uint32_t bins[DRV_VHIST_BINS];
} drv_vhist_t;

void drv_vhist_add(drv_vhist_t* h, uint64_t us);
/* Percentile p (0..1) in ms. */
double drv_vhist_pct_ms(const drv_vhist_t* h, double p);

struct st_picoquic_quic_t;
struct st_picoquic_cnx_t;

/* Transport settings of PROTOCOL.md: flow control, packet size, FIFO streams, no Retry or tokens. */
void drv_transport_settings(struct st_picoquic_quic_t* quic, size_t max_payload);

/* Socket buffer sizes (as getsockopt reports them) of a UDP socket that asks for DRV_SOCKET_BUFFER. */
void drv_socket_buffers(int af, int* snd, int* rcv);

/* Packet size held for the whole connection. picoquic has no public setter, and it lowers the size
 * after timer-based losses and never raises it again with path MTU discovery off. */
size_t drv_packet_size_target(struct st_picoquic_cnx_t* cnx, size_t max_payload);
/* Puts every path back to mtu; returns 1 if one was below it. */
int drv_hold_packet_size(struct st_picoquic_cnx_t* cnx, size_t mtu);

/* picoquic's own per-connection counters, summed over its paths. */
typedef struct {
    uint64_t datagrams;
    uint64_t bytes;
    uint64_t lost;
    size_t max_sent;
    size_t max_received;
} drv_cnx_counts_t;
void drv_add_cnx_counts(struct st_picoquic_cnx_t* cnx, drv_cnx_counts_t* c);

/* True once the stream's FIN was sent and everything sent on the connection is acknowledged. */
int drv_stream_done(struct st_picoquic_cnx_t* cnx, uint64_t stream_id);

/* Value of the option at argv[*i], advancing *i; exits on a missing value. */
const char* drv_optarg(int argc, char** argv, int* i);

#endif
