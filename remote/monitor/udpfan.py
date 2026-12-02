#!/usr/bin/env python3
"""Copy every datagram received on HOST:PORT to each OUT.

  udpfan.py 127.0.0.1:5000 127.0.0.1:5001 127.0.0.1:5002 ...
"""
import socket
import sys


def addr(spec):
    host, _, port = spec.rpartition(':')
    return host, int(port)


def main(argv):
    outs = [addr(a) for a in argv[2:]]
    rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    rx.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 8 << 20)
    rx.bind(addr(argv[1]))
    tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    tx.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 8 << 20)
    buf = bytearray(65536)
    view = memoryview(buf)
    while True:
        n = rx.recv_into(buf)
        for out in outs:
            try:
                tx.sendto(view[:n], out)
            except OSError:
                pass  # a reader not up yet must not stop the others
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv))
