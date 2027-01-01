#!/usr/bin/env python3
"""A local file server for the download checks.

The personas press download against this, never against a third-party site: it
is the same machine, it always answers, and its slow mode is what makes pause,
resume and cancel reachable inside a run. Range is honoured, so the resume path
the app uses on a phone is the path exercised here.

Usage: python3 scripts/android/fixture_download.py <folder> <port>
Writes the files it serves into <folder> and prints the port it bound to.
"""
import os
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

SIZE = 4 * 1024 * 1024
SLOW_SIZE = 2 * 1024 * 1024
SLOW_RATE = 160 * 1024          # bytes a second: a couple of seconds to pause in
CHUNK = 16 * 1024

FILES = {"clip.mp4": SIZE, "slow.mp4": SLOW_SIZE}


def payload(size):
    """The bytes of one fixture: a pattern, so a wrong offset shows up as wrong bytes."""
    block = bytes(range(256))
    return (block * (size // len(block) + 1))[:size]


def make(folder):
    folder.mkdir(parents=True, exist_ok=True)
    for name, size in FILES.items():
        path = folder / name
        if not path.exists() or path.stat().st_size != size:
            path.write_bytes(payload(size))
    return folder


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):   # quiet: the run log is for the checks
        pass

    def do_HEAD(self):
        self.serve(head=True)

    def do_GET(self):
        self.serve(head=False)

    def serve(self, head=False):
        name = self.path.split("?")[0].lstrip("/")
        size = FILES.get(name)
        if size is None:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        slow = name.startswith("slow")
        start, end = 0, size - 1
        partial = False
        header = (self.headers.get("Range") or "").strip()
        match = re.match(r"bytes=(\d*)-(\d*)$", header)
        if match and (match.group(1) or match.group(2)):
            if match.group(1):
                start = int(match.group(1))
                end = min(int(match.group(2)) if match.group(2) else size - 1, size - 1)
            else:
                start = max(0, size - int(match.group(2)))
            if start >= size or start > end:
                self.send_response(416)
                self.send_header("Content-Range", "bytes */%d" % size)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            partial = True
        length = end - start + 1
        self.send_response(206 if partial else 200)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if partial:
            self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
        self.end_headers()
        if head:
            return
        data = payload(size)
        sent = 0
        began = time.monotonic()
        try:
            while sent < length:
                piece = data[start + sent:start + sent + min(CHUNK, length - sent)]
                self.wfile.write(piece)
                sent += len(piece)
                if slow:                       # a rate a phone can be paused inside
                    behind = sent / SLOW_RATE - (time.monotonic() - began)
                    if behind > 0:
                        time.sleep(min(behind, 0.5))
        except (BrokenPipeError, ConnectionResetError):
            pass                               # the app cancelled or went away


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    folder = make(Path(argv[0]) if argv else Path("results/fixture-download"))
    port = int(argv[1]) if len(argv) > 1 else 8123
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    server.daemon_threads = True
    print(server.server_address[1], flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
