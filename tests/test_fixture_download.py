"""The download fixture: the file the personas download, served with Range.

A persona that only maps screens passes an app whose transfer dies the moment a
real download starts. This server is what makes the download checks real, so its
Range answers are pinned here: a wrong range or a missing 416 would make the
checks pass for the wrong reason.
"""
import importlib.util
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

spec = importlib.util.spec_from_file_location("fixture_download", ROOT / "scripts" / "android" / "fixture_download.py")
fixture = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixture)


class FixtureServerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import tempfile
        cls.folder = Path(tempfile.mkdtemp())
        fixture.make(cls.folder)
        cls.server = fixture.ThreadingHTTPServer(("127.0.0.1", 0), fixture.Handler)
        cls.server.daemon_threads = True
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.base = "http://127.0.0.1:%d" % cls.server.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def get(self, path, range_header=None):
        headers = {"Accept-Encoding": "identity"}
        if range_header:
            headers["Range"] = range_header
        request = urllib.request.Request(self.base + path, headers=headers)
        try:
            return urllib.request.urlopen(request, timeout=20)
        except urllib.error.HTTPError as error:
            return error

    def test_the_whole_file_arrives_with_its_exact_size(self):
        response = self.get("/clip.mp4")
        self.assertEqual(response.status, 200)
        self.assertEqual(response.headers["Accept-Ranges"], "bytes")
        body = response.read()
        self.assertEqual(len(body), fixture.SIZE)
        self.assertEqual(len(body), int(response.headers["Content-Length"]))

    def test_a_range_is_honoured_so_resume_can_be_exercised(self):
        response = self.get("/clip.mp4", "bytes=1000-1999")
        self.assertEqual(response.status, 206)
        self.assertEqual(response.headers["Content-Range"], "bytes 1000-1999/%d" % fixture.SIZE)
        self.assertEqual(len(response.read()), 1000)

    def test_a_start_past_the_file_is_refused(self):
        response = self.get("/clip.mp4", "bytes=%d-" % fixture.SIZE)
        self.assertEqual(response.status, 416)
        self.assertEqual(response.headers["Content-Range"], "bytes */%d" % fixture.SIZE)

    def test_the_slow_file_is_slower_than_the_fast_one(self):
        # The checks pause and cancel mid-download, which needs a file that is
        # still moving a couple of seconds in.
        self.assertLess(fixture.SLOW_RATE, fixture.SLOW_SIZE / 2)
        self.assertGreater(fixture.SLOW_SIZE, fixture.SLOW_RATE)

    def test_the_cancel_file_is_a_third_slow_link(self):
        # The cancel check needs a link of its own: the app keeps one row per link,
        # and a row that already says تم cannot be started again.
        self.assertIn("cancel.mp4", fixture.NAMES)
        self.assertLessEqual(fixture.SLOW_RATE, 2 * 1024)
        # A read of the whole slow file is still going after three seconds: that is
        # the window the pause and cancel checks need. A capped sleep used to make
        # the slow file arrive as fast as the quick one.
        done = {}

        def read_all():
            done["body"] = self.get("/cancel.mp4").read()

        thread = threading.Thread(target=read_all, daemon=True)
        thread.start()
        thread.join(3.0)
        self.assertNotIn("body", done)
        self.assertGreater(fixture.SLOW_SIZE / fixture.SLOW_RATE, 10)

    def test_an_unknown_name_is_a_404(self):
        self.assertEqual(self.get("/nothing.mp4").status, 404)
