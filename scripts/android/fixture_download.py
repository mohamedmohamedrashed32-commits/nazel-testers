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

HERE = Path(__file__).resolve().parent / "fixtures"
# The fixtures are real media, not a byte pattern: the app checks what it received
# is video, and a pattern file fails with "not valid video or audio" after the
# transfer has already worked, which hides the thing under test.
# cancel.mp4 is a third name so the cancel check starts a row of its own: the app
# remembers a row per link, and a second press on a row that already says تم does
# nothing (which is exactly how the cancel check found no running download).
NAMES = ("clip.mp4", "slow.mp4", "cancel.mp4")
SLOW_RATE = 1024                # bytes a second per connection: long enough to pause or
                                # cancel inside even when the app opens several connections
CHUNK = 4 * 1024
CHUNK_SLOW = 1024               # a smaller piece, so the rate is the rate and not a burst


def sizes():
    """The exact size of each fixture, so the check compares against the real file."""
    return {name: (HERE / name).stat().st_size for name in NAMES}


SIZE = sizes()["clip.mp4"]
SLOW_SIZE = sizes()["slow.mp4"]
FILES = sizes()


def payload(size=None):
    """The bytes of the fast fixture, as one blob the handler slices per range."""
    return (HERE / "clip.mp4").read_bytes()


def make(folder):
    """Copy the fixtures where the server serves them from."""
    folder.mkdir(parents=True, exist_ok=True)
    for name in NAMES:
        target = folder / name
        if not target.exists() or target.stat().st_size != (HERE / name).stat().st_size:
            target.write_bytes((HERE / name).read_bytes())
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
        slow = name.startswith(("slow", "cancel"))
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
            piece_size = CHUNK_SLOW if slow else CHUNK
            while sent < length:
                piece = data[start + sent:start + sent + min(piece_size, length - sent)]
                self.wfile.write(piece)
                sent += len(piece)
                if slow:
                    # Wait out the rate with no ceiling: a capped sleep turns the slow
                    # file into a fast one, and then pause and cancel have no window.
                    behind = sent / SLOW_RATE - (time.monotonic() - began)
                    if behind > 0:
                        time.sleep(behind)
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
