#!/usr/bin/env python3
"""Minimal single-process multi-client UDP forwarder (std-lib only).
Usage: udp-forward.py <bind_ip> <bind_port> <target_ip> <target_port> [idle_timeout_s]
"""
import selectors
import socket
import sys
import time


def main() -> None:
    if len(sys.argv) < 5:
        sys.exit(f"usage: {sys.argv[0]} <bind_ip> <bind_port> <target_ip> <target_port> [idle_timeout_s]")

    bind_ip = sys.argv[1]
    bind_port = int(sys.argv[2])
    target = (sys.argv[3], int(sys.argv[4]))
    idle_timeout = float(sys.argv[5]) if len(sys.argv) > 5 else 120.0

    sel = selectors.DefaultSelector()
    front = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    front.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    front.bind((bind_ip, bind_port))
    front.setblocking(False)
    sel.register(front, selectors.EVENT_READ, data=None)

    # client_addr -> [back_sock, last_seen]
    sessions: dict[tuple[str, int], list] = {}
    last_sweep = time.monotonic()

    while True:
        for key, _ in sel.select(timeout=15.0):
            now = time.monotonic()
            if key.data is None:
                while True:
                    try:
                        data, addr = front.recvfrom(65535)
                    except BlockingIOError:
                        break
                    sess = sessions.get(addr)
                    if sess is None:
                        back = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                        back.connect(target)
                        back.setblocking(False)
                        sel.register(back, selectors.EVENT_READ, data=addr)
                        sess = [back, now]
                        sessions[addr] = sess
                    else:
                        sess[1] = now
                    try:
                        sess[0].send(data)
                    except OSError:
                        pass
            else:
                addr = key.data
                back = key.fileobj
                sess = sessions.get(addr)
                while True:
                    try:
                        data = back.recv(65535)
                    except BlockingIOError:
                        break
                    except OSError:
                        break
                    if sess is not None:
                        sess[1] = now
                    try:
                        front.sendto(data, addr)
                    except OSError:
                        pass

        now = time.monotonic()
        if now - last_sweep >= 15.0:
            last_sweep = now
            expired = [a for a, s in sessions.items() if now - s[1] > idle_timeout]
            for addr in expired:
                back, _ = sessions.pop(addr)
                try:
                    sel.unregister(back)
                except KeyError:
                    pass
                back.close()


if __name__ == "__main__":
    main()
