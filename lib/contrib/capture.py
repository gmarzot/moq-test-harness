"""Packet captures: Ethernet IPv4/UDP pcaps, and the SRT and TS fields in their payloads. Standard library only."""
import gzip
from pathlib import Path
import struct

NS = 1_000_000_000
SEQ_MOD = 1 << 31


def opener(path):
    p = Path(path)
    for cand in (p, p.with_name(p.name + '.gz')):
        if cand.is_file():
            return cand
    return None


def read_bytes(path):
    with (gzip.open(path, 'rb') if str(path).endswith('.gz') else open(path, 'rb')) as f:
        return f.read()


def pcap(path):
    """(t_ns, src ip, dst ip, sport, dport, udp length, payload prefix) of each IPv4/UDP packet of an Ethernet pcap."""
    d = read_bytes(path)
    if len(d) < 24:
        return
    magic = d[:4]
    end = '<' if magic in (b'\xd4\xc3\xb2\xa1', b'\x4d\x3c\xb2\xa1') else '>'
    frac = 1 if magic in (b'\x4d\x3c\xb2\xa1', b'\xa1\xb2\x3c\x4d') else 1000
    hdr = struct.Struct(end + 'IIII')
    i = 24
    while i + 16 <= len(d):
        sec, sub, incl, _ = hdr.unpack_from(d, i)
        i += 16
        pkt = d[i:i + incl]
        i += incl
        if len(pkt) < 42 or pkt[12:14] != b'\x08\x00' or pkt[23] != 17:
            continue
        ihl = (pkt[14] & 15) * 4
        u = 14 + ihl
        if len(pkt) < u + 8:
            continue
        sport, dport, ulen = struct.unpack_from('>HHH', pkt, u)
        yield sec * NS + sub * frac, pkt[26:30], pkt[30:34], sport, dport, ulen, pkt[u + 8:]


def ip4(s):
    return bytes(int(x) for x in s.split('.'))


def forward_packets(run, links):
    """(src packets, dst packets, files read, files missing): each link's src-to-dst packets in both captures, by time."""
    src_ips = {ip4(ln['src_ip']) for ln in links}
    dst_ips = {ip4(ln['dst_ip']) for ln in links}
    out = {'src': [], 'dst': []}
    present, absent = [], []
    for ln in links:
        for side in ('src', 'dst'):
            p = opener(Path(run) / f'{side}{ln["k"]}.pcap')
            if p:
                out[side].extend(x for x in pcap(p) if x[1] in src_ips and x[2] in dst_ips)
                present.append(p.name)
            else:
                absent.append(f'{side}{ln["k"]}.pcap')
    out['src'].sort(key=lambda x: x[0])
    out['dst'].sort(key=lambda x: x[0])
    return out['src'], out['dst'], present, absent


def srt_data(pay):
    """(sequence number, retransmitted) of an SRT data packet; None for control and packet-filter (FEC) packets,
    which carry message number 0 with the R flag clear."""
    if len(pay) < 16 or pay[0] & 0x80:
        return None
    seq, word = struct.unpack_from('>II', pay)
    if word & 0x07FFFFFF == 0:
        return None
    return seq & 0x7FFFFFFF, (word >> 26) & 1


def ts_pcr(ts):
    """The 27 MHz PCR of a TS packet that starts with one, or None."""
    if len(ts) < 12 or ts[0] != 0x47 or not ts[3] & 0x20 or ts[4] < 7 or not ts[5] & 0x10:
        return None
    b = ts[6:12]
    return ((b[0] << 25) | (b[1] << 17) | (b[2] << 9) | (b[3] << 1) | (b[4] >> 7)) * 300 + (((b[4] & 1) << 8) | b[5])


def srt_front_pcrs(pkts):
    """(t, seq, pcr) of each first-copy SRT data packet whose payload starts with a PCR."""
    for t, _, _, _, _, _, pay in pkts:
        d = srt_data(pay)
        if d and not d[1]:
            pcr = ts_pcr(pay[16:])
            if pcr is not None:
                yield t, d[0], pcr


def anchor_pcr(src_pkts, ins):
    """(capture clock - tap clock, tap time): SRT carries TS in the clear, so a PCR at the front of a datagram leaves
    the sender just after the input tap saw it."""
    by_pcr = {pcr: t for (_, pcr), t in ins.items()}
    best = None
    for t, _, pcr in srt_front_pcrs(src_pkts):
        if pcr in by_pcr and (best is None or t - by_pcr[pcr] < best[0]):
            best = (t - by_pcr[pcr], by_pcr[pcr])
    return best
