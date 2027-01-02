#!/usr/bin/env python3
"""What the buttons on a finished file actually do, with a picture of each.

Three presses on the emulator, each kept as screenshots and as the screen's own
words: مشاركة on a finished file (the Android chooser, or nothing), فتح on the same
file (does the player open, is the video centred, is the name visible), and the X
on a running download (what the row says afterwards, and whether anything is left
in MediaStore). Also the other direction: a SEND intent into the app, to see whether
the quality sheet comes up over the sending app instead of the app itself.

Usage: python3 scripts/android/ui_probe.py <results dir> --app-id <package>
"""
import argparse
import json
import subprocess
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
sys.path.insert(0, str(HERE))
import crawl                      # noqa: E402
import fixture_download           # noqa: E402


def shot(phone, folder, name):
    folder.mkdir(parents=True, exist_ok=True)
    done = subprocess.run(["adb", "exec-out", "screencap", "-p"], cwd=ROOT, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, check=False, timeout=60)
    (folder / (name + ".png")).write_bytes(done.stdout or b"")
    return name + ".png"


def screen(phone, folder, name):
    """Screenshot plus the screen's own words, at one instant."""
    picture = shot(phone, folder, name)
    items = crawl.controls(phone)
    (folder / (name + ".txt")).write_text(
        "\n".join("%-7s %-4d %-4d %s" % (i["kind"], i["x"], i["y"], i["text"]) for i in items) + "\n",
        encoding="utf-8")
    return {"shot": picture, "words": [i["text"] for i in items if i["text"]][:30]}


def tap_row_button(phone, row_text, button_text):
    """Press a button that belongs to the row titled with this file's name."""
    items = crawl.controls(phone)
    title = next((i for i in items if i["text"].strip().startswith(row_text)), None)
    target = None
    if title is not None:
        under = [i for i in items if i["kind"] == "button" and button_text in i["text"]
                 and i["y"] > title["y"]]
        if under:
            target = min(under, key=lambda i: i["y"])
    if target is None:
        target = crawl.find(items, button_text, kind="button")
    if target is None:
        return False
    phone.tap(target["x"], target["y"])
    return True


def api(phone, path, payload=None):
    """Call the app's own endpoint — the same one its button posts to."""
    port, token = crawl.app_port(phone), crawl.app_token(phone)
    if not port or not token:
        return None
    if payload is None:
        body, _ = crawl.app_api(phone, path, port, token)
        return body
    body, _ = crawl.app_post(phone, path, payload, port, token)
    return body


def saved_file(phone, name="clip.mp4"):
    """The app's own record of a saved file, by its name."""
    body = api(phone, "/api/downloads") or {}
    for record in body.get("downloads") or []:
        if name in str(record.get("file_name") or record.get("title") or ""):
            return record
    return None


def foreground(phone):
    """Bring the app back to the front before a step: back() after a chooser exits it."""
    phone.adb("shell", "monkey", "-p", phone.app_id, "-c",
              "android.intent.category.LAUNCHER", "1", quiet=True)
    for _ in range(20):
        time.sleep(1.5)
        if crawl.find(crawl.controls(phone), "نزّل الفيديو أو الصوت", "الملفات المحفوظة") is not None:
            return True
    return False


def open_downloads(phone):
    """Get to the saved-files screen from wherever the app is."""
    for _ in range(4):
        items = crawl.controls(phone)
        tab = crawl.find(items, "التنزيلات", kind="button")
        if tab is not None:
            phone.tap(tab["x"], tab["y"])
            time.sleep(1.5)
            if crawl.find(crawl.controls(phone), "الملفات المحفوظة") is not None:
                return True
        else:
            phone.back()            # a chooser or a player on top: close it first
            time.sleep(1.2)
    return False


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("results")
    parser.add_argument("--app-id", required=True)
    args = parser.parse_args(argv)
    folder = Path(args.results) / "probe"
    folder.mkdir(parents=True, exist_ok=True)
    phone = crawl.Phone(args.app_id)
    report = {"steps": []}

    # a fixture of our own, so there is a finished file to press buttons on
    fixtures = Path("/tmp/nazel-probe-fixtures")
    fixtures.mkdir(parents=True, exist_ok=True)
    # A megabyte at the fixture's 1 KiB/s is over a quarter of an hour of transfer,
    # so the X is pressed on something that is genuinely still running: the small
    # slow.mp4 finished before the step could reach it and left nothing to cancel.
    (fixtures / "cancel-big.mp4").write_bytes(b"\0" * (1024 * 1024))
    fixture_download.make(fixtures)
    server = fixture_download.ThreadingHTTPServer(("127.0.0.1", 0), fixture_download.Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    phone.adb("reverse", "tcp:%d" % port, "tcp:%d" % port, quiet=True)
    base = "http://127.0.0.1:%d" % port
    want = fixture_download.SIZE

    if not crawl.back_to_link(phone):
        report["steps"].append({"step": "link-screen", "error": "the link screen never appeared"})
    elif not crawl.type_link(phone, base + "/clip.mp4")[0]:
        report["steps"].append({"step": "type-link", "error": "the link did not land"})
    else:
        scan = crawl.find(crawl.controls(phone), "فحص الرابط", "بحث")
        if scan:
            phone.tap(scan["x"], scan["y"])
        row = crawl.wait_for(phone, lambda i: crawl.row_pill(i, base + "/clip.mp4"), seconds=180)
        if row is None:
            report["steps"].append({"step": "scan", "error": "no row for the fixture"})
        else:
            phone.tap(row["x"], row["y"])
            report["finished"] = crawl.wait_file(phone, "clip.mp4", want, 240)

    # --- مشاركة and فتح, through the endpoints the two buttons post to
    # The app's own account of what it saved, kept whole: a probe that says "no
    # saved file" while the screen lists two has to show the answer it got.
    body, why = crawl.app_api(phone, "/api/downloads")
    report["downloads_answer"] = body if body is not None else "could not be read: " + str(why)
    report["app_port"] = crawl.app_port(phone)
    report["app_token"] = bool(crawl.app_token(phone))
    crawl.app_log(phone, folder, "before-share")
    record = saved_file(phone)
    if record is None:
        report["steps"].append({"step": "share", "error": "no saved file in the app's own list"})
        report["steps"].append({"step": "open", "error": "no saved file in the app's own list"})
    else:
        # The chooser is started from the app's own service, and a background
        # start is dropped silently: shared true with nothing on screen is the
        # same lie as فتح used to tell. So the app must actually be in front.
        front = foreground(phone)
        open_downloads(phone)
        front = front and crawl.find(crawl.controls(phone), "الملفات المحفوظة") is not None
        report["share_foreground"] = bool(front)
        answer = api(phone, "/api/downloads/share", {"id": record.get("id")})
        first = screen(phone, folder, "share-01-immediately")
        time.sleep(2.5)
        second = screen(phone, folder, "share-02-after-a-second")
        report["share_words"] = (second or {}).get("words")
        # The app's own log carries the exception behind a refused share: the
        # endpoint answers with one Arabic sentence for every reason.
        crawl.app_log(phone, folder, "share-log")
        report["steps"].append({"step": "share", "answer": answer, "record": {
            k: record.get(k) for k in ("id", "file_name", "uri", "path", "mime", "size", "missing")},
            "immediately": first, "after": second})
        phone.back()

        foreground(phone)
        open_downloads(phone)
        answer = api(phone, "/api/downloads/open", {"id": record.get("id")})
        first = screen(phone, folder, "open-01-immediately")
        time.sleep(2.5)
        second = screen(phone, folder, "open-02-after-2s")
        top = phone.adb("shell", "dumpsys", "activity", "top", quiet=True)
        playing = [line.strip() for line in top.splitlines()
                   if any(word in line.lower() for word in ("activ", "video", "player"))][:6]
        report["steps"].append({"step": "open", "answer": answer, "immediately": first,
                                "after": second, "top": playing})
        phone.back()

    time.sleep(1)

    # --- the X on a running download
    foreground(phone)
    if not crawl.back_to_link(phone):
        report["steps"].append({"step": "cancel", "error": "the link screen was not reachable"})
    else:
        slow = base + "/cancel-big.mp4"
        landed, _, _ = crawl.type_link(phone, slow)
        if not landed:
            report["steps"].append({"step": "cancel", "error": "the slow link did not land"})
        else:
            scan = crawl.find(crawl.controls(phone), "فحص الرابط", "بحث")
            if scan:
                phone.tap(scan["x"], scan["y"])
            row = crawl.wait_for(phone, lambda i: crawl.row_pill(i, slow), seconds=180)
            if row is not None:
                phone.tap(row["x"], row["y"])
                before = crawl.published_files(phone)
                # Wait for the row's own X, not for a progress number: the X is what
                # he presses, and it is there as soon as the transfer starts.
                cross, job, reached = None, None, 0
                deadline = time.monotonic() + 30
                while time.monotonic() < deadline:
                    items = crawl.controls(phone)
                    cross = crawl.find(items, "إلغاء التحميل")
                    job = next((j for j in crawl.app_jobs(phone)
                                if str(j.get("state")) in ("running", "queued")), None)
                    reached = int((job or {}).get("percent") or 0)
                    if cross is not None or job is not None:
                        break
                    time.sleep(2)
                running = screen(phone, folder, "cancel-01-running")
                if cross is not None:
                    phone.tap(cross["x"], cross["y"])
                    answer, how = {"tapped": "إلغاء التحميل"}, "the X on the row"
                else:
                    answer = api(phone, "/api/jobs/cancel", {"id": job.get("id")}) if job else None
                    how = "the endpoint, because the X was not in the control tree"
                pressed = answer is not None
                report["cancel_how"] = how
                time.sleep(1.0)
                just = screen(phone, folder, "cancel-02-pressed")
                time.sleep(4.0)
                after = screen(phone, folder, "cancel-03-after")
                jobs = {j.get("title"): j.get("state") for j in crawl.app_jobs(phone)}
                files = crawl.published_files(phone)
                partials = phone.adb("shell", "run-as", args.app_id, "find", "files/jobs",
                                     "-name", "*.parts", "-o", "-name", "*.part", quiet=True)
                report["steps"].append({"step": "cancel", "pressed": pressed, "how": how,
                                        "answer": answer, "before": before,
                                        "progress_when_pressed": reached, "running": running,
                                        "just_after": just, "after": after, "jobs": jobs,
                                        "media_files": files, "partials": partials.strip()[:400]})

    # --- the other direction: a SEND intent into the app
    uri = None
    for line in phone.adb("shell", "content", "query", "--uri",
                          "content://media/external/video/media",
                          "--projection", "_id:_display_name", quiet=True).splitlines():
        if "clip.mp4" in line:
            found = line.split("_id=")[-1].split(",")[0].strip()
            if found.isdigit():
                uri = "content://media/external/video/media/" + found
    if uri:
        phone.adb("shell", "am", "start", "-a", "android.intent.action.SEND", "-t", "video/mp4",
                  "--eu", "android.intent.extra.STREAM", uri, quiet=True)
        time.sleep(1.0)
        first = screen(phone, folder, "send-01-immediately")
        time.sleep(2.0)
        second = screen(phone, folder, "send-02-after")
        # The sheet scrolls: every target has to be looked at before saying the app
        # is not offered.
        targets = []
        for attempt in range(5):
            targets += [i["text"] for i in crawl.controls(phone) if i["text"]]
            phone.adb("shell", "input", "swipe", "540", "1500", "540", "700", "300", quiet=True)
            time.sleep(1.2)
        scrolled = screen(phone, folder, "send-03-scrolled")
        report["steps"].append({"step": "send-into-app", "uri": uri, "immediately": first,
                                "after": second, "scrolled": scrolled,
                                "targets": sorted(set(targets))[:60],
                                "nazel_offered": any("Nazel" in t for t in targets)})
    else:
        report["steps"].append({"step": "send-into-app", "error": "no media uri for clip.mp4"})

    (folder / "probe.json").write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n",
                                       encoding="utf-8")
    server.shutdown()
    print(json.dumps({s["step"]: {k: v for k, v in s.items() if k in ("pressed", "error", "finished")}
                      for s in report["steps"]}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
