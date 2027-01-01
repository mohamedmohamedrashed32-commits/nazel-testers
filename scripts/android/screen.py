"""Screenshot of the emulator + list of visible elements.
Usage: python3 scripts/android/screen.py <dir> <NN>
Saves <dir>/<NN>.png at HALF size (cheaper to read) and prints each element
with its centre in REAL screen pixels, ready for `adb shell input tap X Y`.
Also prints crashes logged since the previous call, and an accessibility check
(controls with no name, touch targets under 48 dp) when the screen fails it."""
import io, os, re, subprocess, sys
import xml.etree.ElementTree as ET
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import a11y  # noqa: E402
import color_filter  # noqa: E402
import ecr_trace  # noqa: E402
import progress  # noqa: E402


def adb(*a, raw=False):
    r = subprocess.run(["adb", *a], capture_output=True, timeout=60)
    return r.stdout if raw else r.stdout.decode("utf-8", "replace")


def parse_tree(xml):
    """Parse a uiautomator XML dump through the shared screen-tree guard."""
    idx = xml.find("<")
    if idx < 0:
        return None, ""
    body = xml[idx:]
    root = ecr_trace.parse_xml_bytes(body.encode("utf-8"))
    return (root, body) if root is not None else (None, "")


def elements(root, w, h):
    """Visible elements of a uiautomator tree, one formatted line each, in real screen pixels."""
    out = []
    for n in root.iter("node"):
        text = " ".join((n.get("text") or "").split())
        desc = " ".join((n.get("content-desc") or "").split())
        edit = n.get("class", "").endswith("EditText")
        b = re.findall(r"-?\d+", n.get("bounds", ""))
        if not (text or desc or edit) or len(b) != 4:
            continue
        x1, y1, x2, y2 = map(int, b)
        if x2 <= x1 or y2 <= y1:
            continue
        cx, cy = (x1 + x2) // 2, (y1 + y2) // 2
        if not (0 <= cx <= w and 0 <= cy <= h):
            continue
        kind = "field" if edit else ("button" if n.get("clickable") == "true" else "text")
        out.append(f'- {kind} "{(text or desc)[:70]}" centre=({cx},{cy})')
    return out


def state(root):
    """What makes the content of a screen, without the system bars (the clock would make each one new)."""
    keys = ("text", "content-desc", "bounds", "checked", "selected", "focused")
    return [tuple(n.get(k, "") for k in keys) for n in root.iter("node") if n.get("package") != "com.android.systemui"]


def texts(root):
    """Every text on the screen, once, in document order."""
    found = (" ".join((n.get(k) or "").split()) for n in root.iter("node") for k in ("text", "content-desc"))
    return list(dict.fromkeys(t for t in found if t))


def own_errors(log, app_id):
    """The error lines that belong to this app: its own crash blocks, and any line naming it.

    The crash buffer and the ActivityManager lines hold every process on the
    device: an emulator whose own launcher stops responding, or whose System UI
    throws, is not this app's error and must not be reported as one. A line
    counts when it names the app or sits in a crash block whose Process line
    does.
    """
    if not app_id:
        return []
    kept, owner = [], None
    for line in (log or "").splitlines():
        if not line.strip() or line.startswith("-----"):
            continue
        if "FATAL EXCEPTION" in line or "beginning of" in line:
            owner = None            # a new crash block: its owner is named on a Process line
        process = re.search(r"\bProcess:\s*([^,\s]+)", line)
        if process:
            owner = process.group(1).split(":")[0]
        if owner == app_id or app_id in line:
            kept.append(line)
    return [x for x in kept if "ActivityManager" not in x or "ANR in" in x]


def main(argv=None):
    from PIL import Image

    args = sys.argv[1:] if argv is None else argv
    out, nn = Path(args[0]), args[1]
    stop = progress.stopped()
    if stop:
        print(stop)
        return
    out.mkdir(parents=True, exist_ok=True)
    png = adb("exec-out", "screencap", "-p", raw=True)
    png = png[png.find(b"\x89PNG"):] if b"\x89PNG" in png else png  # foldables print a warning first
    img = color_filter.apply(Image.open(io.BytesIO(png)).convert("RGB"))
    w, h = img.size
    img.resize((w // 2, h // 2)).save(out / f"{nn}.png")
    print(f"screenshot: {out}/{nn}.png (screen {w}x{h}; image is half size: multiply positions read on it by 2)")
    # Out of the shared storage: the app could show it in a file picker, and a path that picks it would not replay
    adb("shell", "uiautomator", "dump", "/data/local/tmp/ui.xml")
    xml = adb("exec-out", "cat", "/data/local/tmp/ui.xml")
    root, saved_xml = parse_tree(xml)
    if root is None:
        root = ET.Element("hierarchy")
    try:  # kept for scripts/ecr_trace.py, which turns the taps of this run into a replayable trace
        (out / f"{nn}.xml").write_text(saved_xml, encoding="utf-8")
        log = os.environ.get("ECR_ACTION_LOG")
        if log:
            with open(log, "a", encoding="utf-8") as f:
                f.write(f"0\tscreen\t{out / (nn + '.xml')}\t{w}\t{h}\n")
    except Exception:  # noting the screen must never break seeing it
        pass
    listed = elements(root, w, h)
    for line in listed:
        print(line)
    check = None
    try:
        memo = Path(os.environ.get("RUNNER_TEMP", "/tmp")) / "density_dpi"
        if not memo.exists():
            dpi = re.findall(r"\d+", adb("shell", "wm", "density"))
            memo.write_text(dpi[-1] if dpi else "160")  # last one = override, if any
        check = a11y.android(root, int(memo.read_text()), w, h)
        if check:
            print(check)
    except Exception:  # the check must never break seeing the screen
        pass
    crash = adb("logcat", "-d", "-b", "crash") + adb("logcat", "-d", "AndroidRuntime:E", "ReactNativeJS:E", "ActivityManager:E", "*:S")
    adb("logcat", "-c")
    lines = own_errors(crash, os.environ.get("APP_ID", ""))
    if lines:
        # Kept next to the screenshot: the run log is not enough to say what logged, and a finding
        # that cannot say which line it came from cannot be fixed.
        try:
            (out / f"{nn}.errors.txt").write_text("\n".join(lines[-40:]) + "\n", encoding="utf-8")
            print(f"errors kept: {out}/{nn}.errors.txt")
        except OSError:  # keeping the lines must never break seeing the screen
            pass
        print("ERRORS SINCE LAST SCREENSHOT:\n" + "\n".join(lines[-15:]))
    warning = progress.note(nn, state(root), texts(root), check, progress.android_problems(crash, os.environ.get("APP_ID", "")))
    if warning:
        print(warning)


if __name__ == "__main__":
    main()
