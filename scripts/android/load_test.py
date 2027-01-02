#!/usr/bin/env python3
"""Load test: how the app behaves with big files and several at once.

Two measurements on the emulator, against the local fixture server over adb reverse:

  1. one large file, pressed once: wall clock from the press to the file being in
     MediaStore, the average rate, whether progress ever showed, whether the app
     stayed alive, peak disk use and the final size;
  2. several files pressed together: total wall clock, each file's own time, how
     many actually ran at once (the app's own /api/jobs, sampled), and any refusal.

The speed measured is loopback on a runner: it says the app is stable and finishes
the file, not what the user's own network will do.

Usage: python3 scripts/android/load_test.py <results dir> --app-id <package>
       [--size 1G] [--parts 250M,250M,250M,250M]
"""
import argparse
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
sys.path.insert(0, str(HERE))
import crawl                      # noqa: E402
import fixture_download           # noqa: E402

MEDIA = ("content://media/external/video/media", "content://media/external/audio/media")
HEAD_BYTES = 262144               # a real mp4 header, then zeros: still valid media


def size_of(text):
    """'1G' -> 1024**3; '250M' -> 250 * 1024**2."""
    text = str(text).strip().upper()
    scale = {"K": 1024, "M": 1024 ** 2, "G": 1024 ** 3}
    if text and text[-1] in scale:
        return int(float(text[:-1]) * scale[text[-1]])
    return int(text)


def make_file(path, size):
    """A media file of exactly this size: the fixture's own header, then zeros."""
    if path.exists() and path.stat().st_size == size:
        return path
    header = (HERE / "fixtures" / "clip.mp4").read_bytes()[:HEAD_BYTES]
    with path.open("wb") as stream:
        stream.write(header)
        stream.truncate(size)     # sparse: written in a moment, read back as zeros
    return path


def disk_free(phone):
    """Bytes free on the volume the app downloads into."""
    text = phone.adb("shell", "df", "-k", "/data", quiet=True)
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 4 and parts[3].isdigit():
            return int(parts[3]) * 1024
    return None


def disk_used(phone):
    text = phone.adb("shell", "du", "-sk", "/data/data/" + phone.app_id, quiet=True)
    parts = text.split()
    return int(parts[0]) * 1024 if parts and parts[0].isdigit() else None


def files_now(phone):
    return crawl.published_files(phone)


def on_disk(phone, names):
    return crawl.on_disk(phone, names) if names else {}


def jobs_now(phone, port, token, note=None):
    """The app's own job list, and why it is empty when it is."""
    body, why = crawl.app_api(phone, "/api/jobs", port, token)
    if body is None and note is not None:
        note.append(why)
    return ((body or {}).get("jobs") or []) if body else []


def state_now(phone, port, token, note=None):
    body, why = crawl.app_api(phone, "/api/state", port, token)
    if body is None and note is not None:
        note.append(why)
    return body or {}


def crash_now(phone, folder, name):
    """The crash buffer and the app's own log, taken the moment the app is gone.

    Without these a run can only say the process died, not why; the first load
    run lost exactly that evidence.
    """
    folder.mkdir(parents=True, exist_ok=True)
    crash = phone.adb("logcat", "-b", "crash", "-d", "-v", "time", quiet=True)
    (folder / (name + "-crash.log")).write_text(crash or "could not be read\n", encoding="utf-8")
    crawl.app_log(phone, folder, name)
    return (folder / (name + "-crash.log")).read_text(encoding="utf-8")


def shot(phone, folder, name):
    folder.mkdir(parents=True, exist_ok=True)
    done = subprocess.run(["adb", "exec-out", "screencap", "-p"], cwd=ROOT, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, check=False, timeout=60)
    (folder / (name + ".png")).write_bytes(done.stdout or b"")


def alive(phone):
    return bool(phone.adb("shell", "pidof", phone.app_id, quiet=True).strip())


def start(phone, url, folder, tag):
    """Get the link onto the screen and press download. Returns True when pressed."""
    if not crawl.back_to_link(phone):
        shot(phone, folder, tag + "-no-link-screen")
        return False
    landed, items, why = crawl.type_link(phone, url)
    if not landed:
        shot(phone, folder, tag + "-link-not-typed")
        return False
    scan = crawl.find(crawl.controls(phone), "فحص الرابط", "بحث")
    if scan:
        phone.tap(scan["x"], scan["y"])
    row = crawl.wait_for(phone, lambda i: crawl.row_pill(i, url), seconds=180)
    if row is None:
        shot(phone, folder, tag + "-no-row")
        return False
    phone.tap(row["x"], row["y"])
    return True


def queue_links(phone, urls):
    """Type and scan every link first, so the presses can follow back to back.

    Pressing one link at a time meant the first file had already finished before
    the second was pressed, so the run could never show two transfers alive at
    once - the parallel question was answered by the harness, not by the app.
    """
    for url in urls:
        if not crawl.back_to_link(phone):
            return False
        landed, _items, _why = crawl.type_link(phone, url)
        if not landed:
            return False
        scan = crawl.find(crawl.controls(phone), "فحص الرابط", "بحث")
        if scan:
            phone.tap(scan["x"], scan["y"])
        crawl.wait_for(phone, lambda i, u=url: crawl.row_pill(i, u), seconds=180)
    return True


def press_rows(phone, urls, folder):
    """Press every queued row without waiting for the one before it."""
    pressed = []
    for url in urls:
        row = crawl.wait_for(phone, lambda i, u=url: crawl.row_pill(i, u), seconds=60)
        if row is None:
            pressed.append((url.rsplit("/", 1)[-1], False))
            continue
        phone.tap(row["x"], row["y"])
        pressed.append((url.rsplit("/", 1)[-1], True))
        time.sleep(0.4)
    return pressed


def watch(phone, folder, names, want, seconds, port, token, tag):
    """Poll the app and the device until every wanted file is in MediaStore."""
    began = time.monotonic()
    samples, done_at, peak_free, peak_app = [], {}, None, 0
    free = disk_free(phone)
    if free is not None:
        peak_free = free
    note, was_alive, crash_kept, dead_since = [], True, False, 0.0
    while time.monotonic() - began < seconds:
        now = files_now(phone)
        # Resolved per sample: the app may not have written its port file when the
        # run started, and a port captured once as "" silenced the whole run.
        live_port = port or crawl.app_port(phone)
        jobs = jobs_now(phone, live_port, token, note)
        state = state_now(phone, live_port, token, note)
        free = disk_free(phone)
        used = disk_used(phone)
        if used:
            peak_app = max(peak_app, used)
        if free is not None:
            peak_free = min(peak_free if peak_free is not None else free, free)
        if not was_alive and not crash_kept:
            crash_kept = True
            samples.append({"t": round(time.monotonic() - began, 1), "event": "app-gone",
                            "crash_log": crash_now(phone, folder, tag + "-app-gone")[-1500:]})
        running = [j for j in jobs if j.get("state") == "running"]
        samples.append({
            "t": round(time.monotonic() - began, 1),
            "progress": state.get("progress"),
            "jobs": [(j.get("title"), j.get("state"), j.get("percent")) for j in jobs],
            "running": len(running),
            "files": {name: size for name, size in now.items() if name in names},
            "disk": on_disk(phone, [n for n in names if n in now]),
            "free": free,
            "alive": was_alive,
            "port": live_port,
        })
        for name in names:
            if name not in done_at and now.get(name) == want[name]:
                done_at[name] = round(time.monotonic() - began, 1)
        if len(done_at) == len(names):
            break
        if was_alive and not alive(phone):
            was_alive = False
            dead_since = time.monotonic()
        if not was_alive and time.monotonic() - dead_since > 9:
            # Nothing more can happen: the process that would publish the file is
            # gone. Stop here instead of burning the rest of the window.
            samples.append({"t": round(time.monotonic() - began, 1), "event": "stopped",
                            "why": "the app process is gone"})
            break
        if len(samples) % 5 == 0:
            shot(phone, folder, "%s-%02d" % (tag, len(samples)))
        time.sleep(3)
    shot(phone, folder, tag + "-end")
    return {"samples": samples, "done_at": done_at, "seconds": round(time.monotonic() - began, 1),
            "peak_free": peak_free, "peak_app_bytes": peak_app,
            "api_note": sorted(set(note))[:5], "app_died": not was_alive}


class Sampler(threading.Thread):
    """Poll the app while the presses happen, not only after them.

    The four-at-once test used to start sampling after all four presses, and every
    job already read "done" by the first sample, so max_running was 0 and the
    parallel question could not be answered from the run. This thread starts
    before the first press and records /api/jobs, the media index and the disk
    until it is stopped.
    """

    def __init__(self, phone, port, token, names, every=2.0):
        super().__init__(daemon=True)
        self.phone, self.port, self.token, self.names = phone, port, token, names
        self.every = every
        self.samples = []
        self._stop = threading.Event()
        self.began = None

    def run(self):
        self.began = time.monotonic()
        while not self._stop.is_set():
            live_port = self.port or crawl.app_port(self.phone)
            jobs = jobs_now(self.phone, live_port, self.token, None)
            now = files_now(self.phone)
            self.samples.append({
                "t": round(time.monotonic() - self.began, 1),
                "jobs": [[j.get("title"), j.get("state"), j.get("percent")] for j in jobs],
                "running": len([j for j in jobs if j.get("state") == "running"]),
                "queued": len([j for j in jobs if j.get("state") == "queued"]),
                "files": {name: size for name, size in now.items() if name in self.names},
                "disk": crawl.on_disk(self.phone, [n for n in self.names if n in now]),
            })
            self._stop.wait(self.every)

    def stop(self):
        self._stop.set()
        self.join(5)
        return self.samples


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("results")
    parser.add_argument("--app-id", required=True)
    parser.add_argument("--size", default="1G")
    parser.add_argument("--parts", default="250M,250M,250M,250M")
    parser.add_argument("--seconds", type=float, default=1200)
    args = parser.parse_args(argv)

    results = Path(args.results) / "load"
    results.mkdir(parents=True, exist_ok=True)
    # The fixtures live outside the results folder: a gigabyte of test file must never
    # end up in the encrypted artifact this run uploads.
    folder = Path(tempfile.mkdtemp(prefix="nazel-load-"))
    print("fixtures in %s" % folder, flush=True)
    big = size_of(args.size)
    parts = [size_of(part) for part in args.parts.split(",") if part.strip()]

    names = {} if big <= 0 else {"load-big.mp4": big}
    for index, part in enumerate(parts):
        names["load-%d.mp4" % (index + 1)] = part
    for name, size in names.items():
        make_file(folder / name, size)
    fixture_download.make(folder)     # registers them with the server: without it, 404

    server = fixture_download.ThreadingHTTPServer(("127.0.0.1", 0), fixture_download.Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    phone = crawl.Phone(args.app_id)
    phone.adb("reverse", "tcp:%d" % port, "tcp:%d" % port, quiet=True)
    base = "http://127.0.0.1:%d" % port      # the fixture server, not the app
    # Wait for the app to be up before the first press: a fresh install answers the
    # first launch slowly, and the first run pressed into a page that was not there.
    ready = crawl.wait_for(phone, lambda i: crawl.find(i, "نزّل الفيديو أو الصوت") is not None,
                           seconds=120)
    app_port = crawl.app_port(phone)
    print("fixture on %s, the app answers on %r, token %s, ready %s" % (
        base, app_port, "found" if crawl.app_token(phone) else "missing",
        bool(ready)), flush=True)

    free_before = disk_free(phone)
    report = {"size": big, "parts": parts, "free_before": free_before,
              "app_port": app_port, "app_token": bool(crawl.app_token(phone)),
              "ceiling": "the emulator's own /data", "tests": {}}
    print("fixture on %s, free before: %s" % (base, free_before), flush=True)

    def save():
        """Write the numbers whatever happens: a run that dies with the app still
        has to hand over what it measured, and the disk sizes are the answer to
        the truncated-file question."""
        report["disk_at_end"] = crawl.on_disk(phone, list(names))
        report["media_at_end"] = files_now(phone)
        # The app's own log every time, not only when it dies: a job that ends
        # "failed" while its file is complete explains itself there and nowhere
        # else, and that run had no log to read.
        try:
            crawl.app_log(phone, results, "end")
        except Exception as error:
            print("could not read the app log: %r" % (error,), flush=True)
        (results / "load.json").write_text(
            json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    try:
        # 1. one big file, when there is one: the parallel-only run passes 0
        before = files_now(phone)
        try:
            started = big > 0 and start(phone, base + "/load-big.mp4", results, "big")
        except Exception as error:
            report["tests"]["one_big"] = {"error": repr(error), "disk": crawl.on_disk(
                phone, ["load-big.mp4"])}
            started = False
        if started:
            big_watch = watch(phone, results, ["load-big.mp4"], {"load-big.mp4": big},
                              args.seconds, "", crawl.app_token(phone), "big")
            after = files_now(phone)
            report["tests"]["one_big"] = dict(
                big_watch,
                file_size=after.get("load-big.mp4"),
                started_from={k: v for k, v in before.items() if k == "load-big.mp4"},
                mb_per_second=(round(big / (1024 ** 2) / big_watch["seconds"], 2)
                               if big_watch["seconds"] else None),
                progress_seen=any((s["progress"] or 0) > 0 for s in big_watch["samples"]),
                stayed_alive=all(s["alive"] for s in big_watch["samples"]),
            )
            print("one big: %s" % json.dumps({k: report["tests"]["one_big"][k] for k in
                  ("seconds", "done_at", "mb_per_second", "progress_seen", "stayed_alive",
                   "file_size", "peak_free")}), flush=True)
        elif "one_big" not in report["tests"]:
            report["tests"]["one_big"] = {"refused": True,
                                          "note": "the app or the harness never started the download"}

        # 2. several at once
        before = files_now(phone)
        pressed = []
        wanted_names = ["load-%d.mp4" % (i + 1) for i in range(len(parts))]
        sampler = Sampler(phone, "", crawl.app_token(phone), wanted_names)
        sampler.start()
        try:
            urls = [base + "/" + name for name in wanted_names]
            queued = queue_links(phone, urls)
            report["many_queued"] = queued
            if queued:
                pressed = press_rows(phone, urls, results)
            else:
                for name in wanted_names:
                    try:
                        pressed.append((name, start(phone, base + "/" + name, results,
                                                    "many-" + name)))
                    except Exception as error:
                        report.setdefault("many_errors", []).append([name, repr(error)])
                        pressed.append((name, False))
        finally:
            parallel_while_pressing = sampler.stop()
        wanted = {name: names[name] for name, ok in pressed if ok}
        if wanted:
            many_watch = watch(phone, results, list(wanted), wanted, args.seconds,
                               "", crawl.app_token(phone), "many")
            after = files_now(phone)
            report["tests"]["many"] = dict(
                many_watch,
                parallel_samples=parallel_while_pressing + [s for s in many_watch["samples"]
                                                            if s.get("jobs")],
                parallel_max_running=max((x["running"] for x in parallel_while_pressing), default=0),
                parallel_max_queued=max((x["queued"] for x in parallel_while_pressing), default=0),

                pressed=pressed,
                sizes={name: after.get(name) for name in wanted},
                max_running=max((s["running"] for s in many_watch["samples"]), default=0),
                stayed_alive=all(s["alive"] for s in many_watch["samples"]),
            )
            print("many: %s" % json.dumps({k: report["tests"]["many"][k] for k in
                  ("seconds", "done_at", "max_running", "stayed_alive", "sizes")}), flush=True)
        else:
            report["tests"]["many"] = {"refused": True, "pressed": pressed}

    finally:
        # Written whatever happened: a run that dies with the app still has to
        # hand over the disk sizes, which are the answer to the truncated-file
        # question.
        try:
            save()
        except Exception as error:
            print("could not write load.json: %r" % (error,), flush=True)
    report["free_after"] = disk_free(phone)
    server.shutdown()
    print("load test done: %s" % (results / "load.json"), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
