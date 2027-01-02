"""The map maker with no model: a robot that opens every control of the app once.

Usage: python3 scripts/android/crawl.py <results dir> --app-id <package> --persona <id>
                                       [--taps 150] [--minutes 15] [--depth 8]

It uses the tools an agent uses, so its taps are written as ECR traces the same way:
screen.py to look, adb (through scripts/android/shim/adb) to tap, type.py to type.
On each screen it fills the empty fields once with test values, then taps each control
not tried yet, depth first. A screen is new when it shares under 60% of its controls with
every screen seen (the dashboard's measure). To come back it presses Back; when Back does
not lead where it should, it starts the app again from a clean state and taps the way back.

Each start of the app is one folder, map-01, map-02... with its screens and its trace.json:
every trace starts with launchApp (clean state), so each one replays with no model.
At the top: findings.json ({"mode": "map", "robot": true, "screens_found": [...],
"blocked": [...]}) and report.md. "blocked" lists the screens with fields from which no
tap led anywhere and which answered only with an error, or not at all: a form the robot
could not pass (scripts/android/run_agent.sh can hand those to an agent, map=robot+agent).

It never taps a control whose name says it deletes, pays, buys or signs out, and it does
not scroll: a control below the fold is not opened (the agent can go further).
"""
import argparse
import json
import os
import re
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
from dashboard import similarity, screen_elements, title_of  # noqa: E402
from ecr_trace import parse_xml_bytes  # noqa: E402

SAME = 0.6
DANGER = re.compile(
    r"\b(delete|remove|supprimer|effacer|retirer|pay|payer|buy|acheter|purchase|checkout|order|commander|"
    r"log ?out|sign ?out|d[ée]connexion|se d[ée]connecter|reset|erase|unsubscribe|close account|report|signaler|"
    r"block|bloquer|uninstall|wipe)\b", re.I)
DANGER_EXACT = {"x", "×", "✕", "✖", "🗑"}
SKIP_FIELD = re.compile(r"search|recherch|find|filter|filtr", re.I)
SYSTEM = {"com.android.systemui"}
ERROR = re.compile(r"error|invalid|wrong|required|failed|incorrect|erreur|invalide|obligatoire|[ée]chec|incorrect", re.I)


def value_for(field):
    """A test value chosen from what a field says it wants. Search fields are left empty."""
    said = re.sub(r"([a-z])([A-Z])", r"\1 \2", f"{field['label']} {field['id']}")
    if field["password"] or re.search(r"(?<![a-z])pass|mot de passe|(?<![a-z])pin\b|pincode", said, re.I):
        return "Map-test-123"
    if re.search(r"mail", said, re.I):
        return "map@example.com"
    if SKIP_FIELD.search(said):
        return None
    if re.search(r"phone|(?<![a-z])t[ée]l|mobile", said, re.I):
        return "0612345678"
    if re.search(r"zip|postal|postcode|barcode|(?<![a-z])code|(?<![a-z])age\b|number|num[ée]ro|amount|montant|qty|quantit|year|ann[ée]e", said, re.I):
        return "42"
    if re.search(r"name|nom|pr[ée]nom", said, re.I):
        return "Map Tester"
    return "Test"


def read_view(xml_text):
    """What the robot sees on a screen tree: its packages, its fields and the controls it can tap."""
    raw = xml_text[xml_text.find("<"):].encode("utf-8") if "<" in xml_text else b""
    root = parse_xml_bytes(raw) if raw else None
    if root is None:
        root = ET.Element("hierarchy")
    packages, fields, controls = set(), [], []

    def label_of(node):
        own = (node.get("text") or "").strip() or (node.get("content-desc") or "").strip()
        if own:
            return own.replace("\n", " ")   # a Flutter tab, "Send\nTab 2 of 3", read on one line as Maestro does
        for child in node.iter("node"):
            inner = (child.get("text") or "").strip() or (child.get("content-desc") or "").strip()
            if inner:
                return inner.replace("\n", " ")
        return ""

    for node in root.iter("node"):
        package = node.get("package") or ""
        if package in SYSTEM:
            continue
        if package:
            packages.add(package)
        bounds = [int(v) for v in re.findall(r"-?\d+", node.get("bounds", ""))]
        if len(bounds) != 4 or bounds[2] <= bounds[0] or bounds[3] <= bounds[1]:
            continue
        item = {"label": label_of(node)[:120], "id": (node.get("resource-id") or "").strip(),
                "centre": ((bounds[0] + bounds[2]) // 2, (bounds[1] + bounds[3]) // 2),
                "password": node.get("password") == "true"}
        if node.get("class", "").endswith("EditText"):
            fields.append(item)
        elif node.get("clickable") == "true":
            controls.append(item)
    # the same name more than once (a list of "x"): which one, counted top to bottom
    seen = {}
    for c in sorted(controls, key=lambda c: (c["centre"][1], c["centre"][0])):
        name = c["label"] or c["id"]
        c["which"] = seen.get(name, 0)
        seen[name] = c["which"] + 1
    return packages, fields, controls


def signature(fields, controls):
    """What identifies a screen for the robot: ids and names of its controls, and how many fields it has.
    A field's text is left out: it changes when the robot types."""
    found = {f"field:{i}" for i in range(len(fields))}
    for f in fields:
        if f["id"]:
            found.add("id:" + f["id"])
    for c in controls:
        if c["id"]:
            found.add("id:" + c["id"])
        if c["label"] and len(c["label"]) <= 40 and c["label"].strip("0123456789 :.,%"):
            found.add("label:" + c["label"])
    return found


def control_key(c):
    return (c["label"], c["id"], c["which"]) if (c["label"] or c["id"]) else ("", "", c["centre"])


def dangerous(c):
    name = c["label"].strip()
    ident = re.sub(r"([a-z])([A-Z])", r"\1 \2", c["id"].replace("_", " "))
    return name.lower() in DANGER_EXACT or bool(DANGER.search(name)) or bool(DANGER.search(ident))


class Phone:
    """The real emulator, through the same tools as an agent. Taps go through the adb shim,
    which notes them in $ECR_ACTION_LOG (set for each start of the app)."""

    def __init__(self, app_id):
        self.app_id = app_id

    def adb(self, *args, quiet=False):
        env = dict(os.environ, **({"ECR_SHIM_QUIET": "1"} if quiet else {}))
        done = subprocess.run(["adb", *args], cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              text=True, errors="replace", check=False, timeout=120)
        return done.stdout or ""

    def look(self, folder, number):
        done = subprocess.run([sys.executable, "scripts/android/screen.py", str(folder), number], cwd=ROOT,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace", check=False, timeout=180)
        return done.stdout or ""

    def tap(self, x, y):
        self.adb("shell", "input", "tap", str(x), str(y))
        time.sleep(1.5)

    def back(self):
        self.adb("shell", "input", "keyevent", "KEYCODE_BACK")
        time.sleep(1.5)

    def type(self, text):
        subprocess.run([sys.executable, "scripts/android/type.py", text], cwd=ROOT, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, check=False, timeout=120)

    def hide_keyboard(self):
        if "mInputShown=true" in self.adb("shell", "dumpsys", "input_method", quiet=True):
            self.back()

    def restart(self):
        """A clean start, as launchApp with clearState does in the replay (and it allows every permission)."""
        self.adb("shell", "am", "force-stop", self.app_id, quiet=True)
        self.adb("shell", "pm", "clear", self.app_id, quiet=True)
        dump = self.adb("shell", "dumpsys", "package", self.app_id, quiet=True)
        wanted = re.search(r"requested permissions:(.*?)(?:install permissions:|runtime permissions:|\n\s*\n)", dump, re.S)
        for permission in re.findall(r"(android\.permission\.[A-Z_]+)", wanted.group(1) if wanted else ""):
            self.adb("shell", "pm", "grant", self.app_id, permission, quiet=True)
        self.adb("shell", "monkey", "-p", self.app_id, "-c", "android.intent.category.LAUNCHER", "1", quiet=True)
        for _ in range(15):   # a first start can take a while (a splash screen, a JavaScript bundle to load)
            time.sleep(3)
            self.adb("shell", "uiautomator", "dump", "/data/local/tmp/crawl.xml", quiet=True)
            packages, fields, controls = read_view(self.adb("exec-out", "cat", "/data/local/tmp/crawl.xml", quiet=True))
            if self.app_id in packages and (fields or controls):
                break


class Crawler:
    def __init__(self, phone, results, app_id, taps=150, minutes=15.0, depth=8, clock=time.monotonic):
        self.phone, self.results, self.app_id = phone, Path(results), app_id
        self.budget, self.depth, self.clock = taps, depth, clock
        self.began = clock()
        self.deadline = self.began + minutes * 60
        self.screens, self.issues, self.left_app = [], [], []
        self.taps, self.starts, self.number = 0, 0, 0
        self.folder, self.filled, self.view, self.here = None, set(), None, None

    # ---------- seeing ----------
    def look(self):
        self.number += 1
        number = f"{self.number:02d}"
        printed = self.phone.look(self.folder, number)
        xml_path = self.folder / f"{number}.xml"
        try:
            xml_text = xml_path.read_text(encoding="utf-8")
        except OSError:
            xml_text = ""
        packages, fields, controls = read_view(xml_text)
        if "ERRORS SINCE LAST SCREENSHOT" in printed:
            self.issues.append({"title": "An error or a crash was logged", "severity": "major",
                                "screens": [f"{self.folder.name}/{number}"], "folder": self.folder.name})
        texts = set(re.findall(r'text="([^"]+)"', xml_text))
        self.view = {"number": number, "packages": packages, "fields": fields, "controls": controls, "texts": texts,
                     "signature": signature(fields, controls), "xml": xml_path}
        return self.view

    def in_app(self, view=None):
        view = view or self.view
        return self.app_id in view["packages"]

    def match(self, view=None):
        view = view or self.view
        best, score = None, 0.0
        for screen in self.screens:
            s = similarity(view["signature"], screen["signature"])
            if s > score:
                best, score = screen, s
        return best if score >= SAME else None

    def add(self, parent, step):
        view = self.view
        name = title_of(screen_elements(view["xml"])) or next((c["label"] for c in view["controls"] if c["label"]), "")
        name = name or f"Screen {len(self.screens) + 1}"
        if any(s["name"] == name for s in self.screens):
            name = f"{name} ({len(self.screens) + 1})"
        screen = {"index": len(self.screens), "name": name, "signature": view["signature"], "parent": parent,
                  "path": (parent["path"] + [step]) if parent else [], "tried": set(), "done": False,
                  "fields": len(view["fields"]), "leads": set(), "pending": None, "answered": False, "seen": [f"{self.folder.name}/{view['number']}"]}
        self.screens.append(screen)
        return screen

    def arrive(self, parent=None, step=None):
        """Which screen the robot is on now, added when it is new and not too deep."""
        if not self.in_app():
            self.here = None
            return None
        screen = self.match()
        if screen is None and (parent is None or len(parent["path"]) < self.depth):
            screen = self.add(parent, step)
        elif screen is not None:
            where = f"{self.folder.name}/{self.view['number']}"
            if where not in screen["seen"]:
                screen["seen"].append(where)
        self.here = screen
        return screen

    # ---------- acting ----------
    def out_of_budget(self):
        return self.taps >= self.budget or self.clock() >= self.deadline

    def tap(self, control):
        self.taps += 1
        self.phone.tap(*control["centre"])

    def start(self):
        """A new start of the app from a clean state: a new folder and a new trace."""
        self.starts += 1
        self.folder = self.results / f"map-{self.starts:02d}"
        self.folder.mkdir(parents=True, exist_ok=True)
        os.environ["ECR_ACTION_LOG"] = str(self.folder / "actions.tsv")
        (self.folder / "actions.tsv").write_text("", encoding="utf-8")
        self.number, self.filled = 0, set()
        self.phone.restart()
        self.look()

    def fill(self, screen):
        """The empty fields of this screen, once per start of the app, with test values."""
        self.filled.add(screen["index"])
        typed = False
        for field in self.view["fields"]:
            value = value_for(field)
            if value is None:
                continue
            self.tap(field)
            self.phone.type(value)
            self.phone.hide_keyboard()
            typed = True
        if typed:
            self.look()
            self.arrive(screen["parent"], screen["path"][-1] if screen["path"] else None)

    def find(self, step):
        same = [c for c in self.view["controls"] if control_key(c) == step["key"]]
        if same:
            return same[0]
        named = [c for c in self.view["controls"] if step["label"] and c["label"] == step["label"]]
        return named[0] if named else None

    def go_to(self, target):
        """Back while it leads up towards the target, else a clean start and the target's path."""
        ancestors, s = [], self.here
        while s is not None:
            ancestors.append(s)
            s = s["parent"]
        if target in ancestors and self.here is not target:
            for _ in range(ancestors.index(target) + 1):
                self.phone.back()
                self.look()
                if not self.in_app() or self.match() is None:
                    break
                self.arrive()
                if self.here is target:
                    return True
        if self.here is target:
            return True
        self.start()
        self.arrive()
        for step in target["path"]:
            if self.here is None or self.out_of_budget():
                return False
            if self.here["index"] not in self.filled and self.here["fields"]:
                self.fill(self.here)
            control = self.find(step)
            if control is None:
                return False
            self.tap(control)
            self.look()
            self.arrive()
        if self.here is target and target["index"] not in self.filled and target["fields"]:
            self.fill(target)
        return self.here is target

    def next_target(self):
        """The nearest screen not finished: an ancestor first, then any other one."""
        for screen in self.screens:   # every control seen on it was opened: no need to go back there
            if screen["pending"] == 0 and screen is not self.here:
                screen["done"] = True
        s = self.here["parent"] if self.here else None
        while s is not None:
            if not s["done"]:
                return s
            s = s["parent"]
        left = [s for s in self.screens if not s["done"]]
        return min(left, key=lambda s: len(s["path"])) if left else None

    def run(self):
        self.start()
        self.arrive()
        if self.here is None:
            if not self.view.get("packages"):
                # Nothing could be read off the screen: the device's own UI may
                # have failed, and that is not the app failing to open.
                self.issues.append({"title": "The screen could not be read, so the run stopped",
                                    "severity": "major",
                                    "screens": [f"{self.folder.name}/{self.view['number']}"]})
                return
            self.issues.append({"title": "The app did not open on a screen of its own", "severity": "critical",
                                "screens": [f"{self.folder.name}/{self.view['number']}"]})
            return
        while not self.out_of_budget():
            screen = self.here
            if screen is None:   # outside the app, or a screen too deep to keep
                target = self.next_target()
                if target is None or not self.go_to(target):
                    if target is not None:
                        target["done"] = True
                    if target is None:
                        break
                continue
            if screen["index"] not in self.filled and self.view["fields"]:
                self.fill(screen)
                if self.here is not screen:
                    continue
            control = next((c for c in self.view["controls"]
                            if control_key(c) not in screen["tried"] and not dangerous(c)), None)
            if control is None:
                screen["done"] = True
                target = self.next_target()
                if target is None:
                    break
                if not self.go_to(target):
                    target["done"] = True
                    if self.here is None:
                        self.start()
                        self.arrive()
                continue
            key = control_key(control)
            screen["tried"].add(key)
            screen["pending"] = sum(1 for c in self.view["controls"] if control_key(c) not in screen["tried"] and not dangerous(c))
            step = {"key": key, "label": control["label"], "id": control["id"]}
            before = self.view["texts"]
            self.tap(control)
            self.look()
            appeared = self.view["texts"] - before
            if appeared and not any(ERROR.search(t) for t in appeared):
                screen["answered"] = True   # the screen took the tap (a task added, a message sent): not a dead end
            if not self.in_app():
                self.left_app.append({"screen": screen["name"], "control": control["label"] or control["id"] or "unnamed"})
                self.phone.back()
                self.look()
            reached = self.arrive(screen, step)
            if reached is not None and reached is not screen:
                screen["leads"].add(reached["index"])

    # ---------- writing ----------
    def report(self, persona):
        def path_of(screen):
            names, s = [], screen["parent"]
            while s is not None:
                names.append(s["name"])
                s = s["parent"]
            return " > ".join(reversed(names)) or "(launch)"

        # a form the robot could not pass: no tap led anywhere, and the screen only answered with errors, or not at all
        blocked = [s for s in self.screens if s["fields"] and not s["leads"] and not s["answered"]]
        found = [{"name": s["name"], "screens": s["seen"], "path": path_of(s)} for s in self.screens]
        summary = {"mode": "map", "robot": True, "issues": self.issues, "screens_found": found,
                   "blocked": [{"name": s["name"], "path": path_of(s), "screens": s["seen"]} for s in blocked],
                   "left_app": self.left_app, "taps": self.taps, "starts": self.starts,
                   "finished": not self.out_of_budget(), "seconds": round(self.clock() - self.began)}
        (self.results / "findings.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        for n in range(1, self.starts + 1):   # each start of the app is a map maker's path on the map
            folder = self.results / f"map-{n:02d}"
            own = [dict(f, screens=[x.split("/", 1)[1] for x in f["screens"] if x.startswith(folder.name + "/")]) for f in found]
            (folder / "findings.json").write_text(json.dumps({
                "mode": "map", "robot": True,
                "issues": [dict(i, screens=[x.split("/", 1)[1] for x in i["screens"]]) for i in self.issues if i.get("folder") == folder.name],
                "screens_found": [f for f in own if f["screens"]]}, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        lines = [f"# Map of the app, by the robot ({persona})", "",
                 f"{len(self.screens)} screens found with {self.taps} taps and {self.starts} starts of the app"
                 + ("." if summary["finished"] else ", before the budget ran out: some controls were not opened."), "",
                 "## Screens", ""]
        lines += [f"- **{f['name']}**: from {f['path']}, seen on {', '.join(f['screens'])}" for f in found]
        if blocked:
            lines += ["", "## Forms the robot could not pass", "",
                      "With test values in every field, no control of these screens led anywhere:", ""]
            lines += [f"- **{b['name']}**: from {b['path']}" for b in summary["blocked"]]
        if self.left_app:
            lines += ["", "## Controls that leave the app", ""]
            lines += [f"- {x['control']} on {x['screen']}" for x in self.left_app]
        if self.issues:
            lines += ["", "## Errors", ""] + [f"- {i['title']} ({', '.join(i['screens'])})" for i in self.issues]
        lines += ["", "Not opened by design: controls that delete, pay, buy or sign out, and anything below the fold (no scrolling)."]
        (self.results / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
        return summary


# ---------- the download checks: the one thing the app is for ----------
# The map proves the screens open. This proves the app downloads, resumes and
# cancels, against a local fixture server (scripts/android/fixture_download.py)
# that honours Range: a persona that only maps would pass an app whose transfer
# dies the moment a real download starts, which is exactly what happened.

MEDIA_URIS = ("content://media/external/video/media", "content://media/external/audio/media")


def controls(phone):
    """Every named control on the screen now, as dicts with a centre in real pixels."""
    phone.adb("shell", "uiautomator", "dump", "/data/local/tmp/dlcheck.xml", quiet=True)
    xml = phone.adb("exec-out", "cat", "/data/local/tmp/dlcheck.xml", quiet=True)
    root = parse_xml_bytes(xml.encode("utf-8", "replace"))
    if root is None:
        return []
    size = re.search(r"(\d+)x(\d+)", phone.adb("shell", "wm", "size", quiet=True))
    width, height = (int(size.group(1)), int(size.group(2))) if size else (1080, 2400)
    found = []
    for node in root.iter("node"):
        text = " ".join((node.get("text") or "").split())
        desc = " ".join((node.get("content-desc") or "").split())
        edit = (node.get("class") or "").endswith("EditText")
        if not (text or desc or edit):
            continue
        box = re.findall(r"-?\d+", node.get("bounds") or "")
        if len(box) != 4:
            continue
        x1, y1, x2, y2 = map(int, box)
        if x2 <= x1 or y2 <= y1:
            continue
        cx, cy = (x1 + x2) // 2, (y1 + y2) // 2
        if not (0 <= cx <= width and 0 <= cy <= height):
            continue
        kind = "field" if edit else ("button" if node.get("clickable") == "true" else "text")
        found.append({"kind": kind, "text": (text or desc)[:70], "x": cx, "y": cy})
    return found


def find(items, *texts, kind=None):
    for item in items:
        if kind and item["kind"] != kind:
            continue
        if any(text and text in item["text"] for text in texts):
            return item
    return None


def wait_for(phone, wanted, seconds=90, every=3.0):
    """Poll the screen until `wanted(items)` returns something true."""
    deadline = time.monotonic() + seconds
    items = controls(phone)
    while time.monotonic() < deadline:
        answer = wanted(items)
        if answer:
            return answer
        time.sleep(every)
        items = controls(phone)
    return None


def finished(phone, before, want, seconds=180):
    """Did a file of exactly this size appear, or does a row say it is done?

    The file on the device is the outcome the user cares about; the row's word is
    the app's own claim. Either one counts here, and the caller checks the size
    itself: a check that only looks for a button on one screen fails when the app
    moves to another screen after finishing.
    """
    deadline = time.monotonic() + seconds
    while True:
        for name, size in published_files(phone).items():
            if name not in before and size == want:
                return True
        items = controls(phone)
        if any(re.fullmatch(r"تم", item["text"].strip()) for item in items):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(3)


def percent_of(items):
    for item in items:
        match = re.search(r"(\d{1,3})%", item["text"])
        if match:
            return int(match.group(1))
    return None


def published_files(phone):
    """name -> size of every file the app has published, as the device's own media index sees it.

    Read through MediaStore, not through a folder: the tools never touch the shared
    storage, and this is the list the user's gallery and Downloads app show.
    """
    sizes = {}
    for uri in MEDIA_URIS:
        rows = phone.adb("shell", "content", "query", "--uri", uri,
                         "--projection", "_display_name:_size", quiet=True)
        for name, size in re.findall(r"_display_name=([^,\s]+).*?_size=(\d+)", rows):
            try:
                sizes[name] = int(size)
            except ValueError:
                continue
    return sizes


def on_disk(phone, names):
    """name -> bytes actually on the volume, read through the provider's own path.

    MediaStore's _size is what the index believes and it can lag a file written
    through a descriptor. The real size comes from the row's own _data path, so the
    tools never name the shared storage themselves (the harness must not put files
    where the app can see them, and a literal path here is exactly what that rule
    forbids) - they only ask the provider where its file is and stat that.
    """
    found = {}
    wanted = set(names)
    if not wanted:
        return found
    for uri in MEDIA_URIS:
        rows = phone.adb("shell", "content", "query", "--uri", uri,
                         "--projection", "_display_name:_data", quiet=True)
        for name, path in re.findall(r"_display_name=([^,\s]+),\s*_data=([^\s,]+)", rows):
            if name not in wanted or not path:
                continue
            size = phone.adb("shell", "stat", "-c", "%s", path, quiet=True).strip()
            if size.isdigit():
                found[name] = max(found.get(name, 0), int(size))
    return found


def capture(phone, folder, name):
    """A screenshot and the screen's own words at this step.

    A finding that says "no تم" and nothing else costs a whole emulator run to
    understand: the picture and the control list are what say why.
    """
    folder.mkdir(parents=True, exist_ok=True)
    shot = subprocess.run(["adb", "exec-out", "screencap", "-p"], cwd=ROOT, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, check=False, timeout=120)
    (folder / (name + ".png")).write_bytes(shot.stdout or b"")
    items = controls(phone)
    (folder / (name + ".txt")).write_text(
        "\n".join("%-7s %-4d %-4d %s" % (i["kind"], i["x"], i["y"], i["text"]) for i in items) + "\n",
        encoding="utf-8")
    return items


def app_log(phone, folder, name):
    """The app's own log lines, kept beside the picture.

    The app logs its transfer and its class lookup; a stalled download says why
    there, not on a row that has not changed.
    """
    folder.mkdir(parents=True, exist_ok=True)
    pid = phone.adb("shell", "pidof", phone.app_id, quiet=True).strip().split()
    lines = phone.adb("logcat", "-d", "-v", "time", *(("--pid", pid[0]) if pid else ()), quiet=True)
    own = app_log_text(phone)
    (folder / (name + ".log")).write_text(lines + "\n\n===== the app's own log =====\n" + own,
                                          encoding="utf-8")
    return lines


SESSION_COOKIE = "nazel_session"


def app_port(phone):
    """The port the app serves its own page on, taken from its own log line.

    The app answers on 127.0.0.1 at a port it picks; `adb forward` on that port
    lets the checks ask the app what it thinks it is doing, instead of inferring
    it from a page that may not have redrawn.
    """
    # The app's own port file first: it writes files/port.txt and keeps its mtime
    # fresh, and ShareActivity reads the same file. This is the contract.
    written = phone.adb("shell", "run-as", phone.app_id, "cat", "files/port.txt",
                        quiet=True).strip()
    if re.fullmatch(r"[1-9]\d{3,4}", written or ""):
        return written
    # Then the log. A "port=0" line (logged before the socket is bound) used to win
    # as the last match and every /api call went to port 0, which reads exactly like
    # "the app has no jobs and no saved files".
    lines = app_log_text(phone)
    found = [port for port in re.findall(r"service-answered[^\n]*?port=(\d+)", lines)
             if int(port) > 1024]
    if not found:
        found = [port for port in re.findall(r"127\.0\.0\.1:(\d{4,5})/boot", lines)
                 if int(port) > 1024]
    if not found:
        dump = phone.adb("logcat", "-d", "-v", "brief", quiet=True)
        found = [port for port in re.findall(r"service-answered[^\n]*?port=(\d+)", dump)
                 if int(port) > 1024]
    return found[-1] if found else ""


def app_log_text(phone, lines=2000):
    """The app's own log file, which survives a logcat clear and carries its reasons."""
    text = ""
    for name in ("nazel.log.1", "nazel.log"):
        part = phone.adb("shell", "run-as", phone.app_id, "cat", "files/" + name, quiet=True)
        if part:
            text += part
    return "\n".join(text.splitlines()[-lines:])


def app_token(phone):
    """The loopback secret, from the app's own private file (a debug build allows it).

    Every /api call needs this cookie: without it the app answers 403 and a check
    would read that as "no jobs" when it never asked successfully.
    """
    value = phone.adb("shell", "run-as", phone.app_id, "cat", "files/session.token", quiet=True).strip()
    return value if re.fullmatch(r"[A-Za-z0-9_\-]{16,}", value or "") else ""


def app_api(phone, path, port="", token=""):
    """One GET against the app's own HTTP API, through adb forward."""
    port = port or app_port(phone)
    token = token or app_token(phone)
    if not port or not token:
        return None, "port=%r token=%s" % (port, "found" if token else "missing")
    phone.adb("forward", "tcp:%s" % port, "tcp:%s" % port, quiet=True)
    done = subprocess.run(["curl", "-s", "--max-time", "5", "-H",
                           "Cookie: %s=%s" % (SESSION_COOKIE, token),
                           "http://127.0.0.1:%s%s" % (port, path)],
                          cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                          check=False, timeout=20)
    body = done.stdout or ""
    try:
        return json.loads(body), ""
    except ValueError:
        return None, "curl said %r" % body[:200]


def probe(phone, folder, name, port=""):
    """The app's own account of its jobs, its state and its saved files.

    A probe that fails says so in the file: reading a failed probe as "the app
    listed no jobs" is exactly the kind of plausible evidence this run is for.
    """
    folder.mkdir(parents=True, exist_ok=True)
    token = app_token(phone)
    port = port or app_port(phone)
    out = {"port": port, "token": "found" if token else "missing", "api": {}, "errors": {}}
    for path in ("/api/jobs", "/api/state", "/api/downloads"):
        body, error = app_api(phone, path, port, token)
        out["api"][path] = body
        if error:
            out["errors"][path] = error
    (folder / (name + ".api.json")).write_text(
        json.dumps(out, indent=2, ensure_ascii=False)[:200000], encoding="utf-8")
    return out


def job_states(probe_result):
    """The jobs the app says it has, or None when the probe could not ask."""
    jobs = ((probe_result or {}).get("api", {}).get("/api/jobs") or {}).get("jobs")
    if jobs is None:
        return None
    return [str(job.get("state")) for job in jobs]


def job_words(probe_result):
    """The job states as a finding can print them, saying so when it could not ask."""
    states = job_states(probe_result)
    if states is None:
        return "the app's own jobs could not be read (%s)" % (
            (probe_result or {}).get("errors", {}).get("/api/jobs") or "no answer",)
    return "the app's own jobs said %r" % (states,)


def api_timeline(phone, folder, name, seconds=90, every=2.0):
    """The app's own numbers, second by second, beside what the screen shows.

    A page that does not redraw and an engine that is not moving look the same in a
    screenshot. The app's /api/state version and progress, and its /api/jobs states,
    say which one it is.
    """
    folder.mkdir(parents=True, exist_ok=True)
    port, token = app_port(phone), app_token(phone)
    rows, began = [], time.monotonic()
    while time.monotonic() - began < seconds:
        state, _ = app_api(phone, "/api/state", port, token)
        jobs, _ = app_api(phone, "/api/jobs", port, token)
        # A picture at the same moment as the numbers: the control list can lag the
        # pixels in a WebView, and then a page that is drawing looks frozen.
        shot = subprocess.run(["adb", "exec-out", "screencap", "-p"], cwd=ROOT,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              check=False, timeout=60)
        (folder / ("%s-%02d.png" % (name, len(rows)))).write_bytes(shot.stdout or b"")
        rows.append({
            "t": round(time.monotonic() - began, 1),
            "version": (state or {}).get("version"),
            "progress": (state or {}).get("progress"),
            "busy": (state or {}).get("busy"),
            "jobs": [(j.get("state"), j.get("percent")) for j in ((jobs or {}).get("jobs") or [])],
            "screen": [i["text"] for i in controls(phone) if re.search(r"\d{1,3}%|شغال|إيقاف|استكمال", i["text"])][:6],
        })
        time.sleep(every)
    (folder / (name + ".timeline.json")).write_text(
        json.dumps(rows, indent=2, ensure_ascii=False)[:400000], encoding="utf-8")
    return rows


def screen_words(phone):
    """Every word on the screen now, in order, so a finding carries what the phone showed."""
    words = [item["text"] for item in controls(phone) if item["text"]]
    return " | ".join(words[:25])


def watch(phone, folder, name, seconds=24, every=2.0):
    """Sample the screen for a while and keep every sample: the row's own story."""
    folder.mkdir(parents=True, exist_ok=True)
    lines, deadline = [], time.monotonic() + seconds
    while time.monotonic() < deadline:
        items = controls(phone)
        lines.append("%4.0fs  %s" % (seconds - max(0.0, deadline - time.monotonic()),
                                     " | ".join(i["text"] for i in items if i["text"])[:400]))
        time.sleep(every)
    (folder / (name + ".txt")).write_text("\n".join(lines) + "\n", encoding="utf-8")
    return lines


ROW_BUTTONS = ("تحميل", "استكمال", "إعادة", "تم")


def back_to_link(phone, seconds=120):
    """Wait for the screen with the link box, tapping the download tab until it comes.

    A cold WebView can take minutes on a loaded emulator. Restarting the app before
    the checks looked tidy and cost five personas their run: the check then pressed
    at a splash screen that only said "Nazel". Waiting for the screen is the honest
    version, and the row-scoped press is what keeps a leftover row from being pressed.
    """
    deadline = time.monotonic() + seconds
    while True:
        items = controls(phone)
        if link_field(items) is not None:
            return True
        tab = find(items, "التحميل", kind="button")
        if tab is not None:
            phone.tap(tab["x"], tab["y"])
        if time.monotonic() >= deadline:
            return False
        time.sleep(3)


def row_pill(items, url):
    """The pill of the row that belongs to this link, not whatever button is first.

    A finished check leaves its row on the screen with its own word on it; pressing
    the first pill then presses that row, and the next check reports a download that
    never started. The app titles a row with the file's own name, so the row is found
    by that name and the pill is the first button after it.
    """
    name = url.rstrip("/").rsplit("/", 1)[-1].split("?")[0]
    stem = name.rsplit(".", 1)[0] if "." in name else name
    index = next((i for i, item in enumerate(items)
                  if item["text"].strip().lower() == stem.lower()), None)
    if index is None:
        return None
    for item in items[index:]:
        if item["kind"] == "button" and item["text"].strip() in ROW_BUTTONS:
            return item
    return None


def type_link(phone, url, tries=3):
    """Put the link in the link box and prove it landed as typed.

    A prefix check let a mangled link through: the page rewrites the field from its
    own state, and typing at the same time produced "http://127http://127.0.80123/
    clip.mp4.1", the scan failed with "مفيش اتصال بالإنترنت", and the check reported
    a download that never happened. Only the whole link counts, and a field that will
    not hold it is said out loud instead of being scanned.
    """
    for attempt in range(tries):
        items = controls(phone)
        field = link_field(items)
        if field is None:
            return False, items, "no link box on the screen"
        clear = find(items, "مسح الرابط")
        if clear:
            phone.tap(clear["x"], clear["y"])
        phone.tap(field["x"], field["y"])
        phone.type(url)
        phone.hide_keyboard()
        typed = controls(phone)
        got = next((item["text"] for item in typed
                    if item["kind"] == "field" and (url[:8] in item["text"] or item["text"] in url)), "")
        if got == url:
            return True, typed, ""
        last = got or "(the field is empty)"
        time.sleep(2)
    return False, controls(phone), "the field holds %r, not the link" % (last,)


def start_download(phone, url):
    """Paste the link, scan it, and press the first download button.

    Returns (pressed, items, what): items is the screen at the moment it gave up, so the
    reason the row never appeared is in the finding rather than in a guess; what is the
    words on the button that was pressed (or that was already over and was not pressed).
    """
    # The map leaves the app wherever it stopped, usually the downloads tab: come
    # back to the screen with the link field before looking for it.
    items = controls(phone)
    field = link_field(items)
    for _ in range(3):
        if field is not None:
            break
        tab = find(items, "التحميل", kind="button")
        if tab is None:
            break
        phone.tap(tab["x"], tab["y"])
        items = controls(phone)
        field = link_field(items)
    if field is None:
        return False, items, ""
    landed, typed, why = type_link(phone, url)
    if not landed:
        # The link did not land as typed: say so with the field's own text, rather
        # than waiting two minutes for a row that cannot come.
        return False, typed, why
    scan = find(typed, "فحص الرابط", "بحث")
    if scan is None:
        scan = find(items, "فحص الرابط")
    if scan:
        phone.tap(scan["x"], scan["y"])
    row = wait_for(phone, lambda i: row_pill(i, url) or find(i, *ROW_BUTTONS, kind="button"), seconds=120)
    if not row:
        return False, controls(phone), ""
    if row["text"].startswith(("إعادة", "تم")):
        # The row is already over: the scan worked and the download did not.
        return True, controls(phone), row["text"] + " (already over, not pressed)"
    phone.tap(row["x"], row["y"])
    return True, controls(phone), row["text"]


def link_field(items):
    """The link box, not the search box: the first field after the link label."""
    label = next((index for index, item in enumerate(items)
                  if "رابط التحميل" in item["text"] or "https://" in item["text"]), None)
    if label is not None:
        for item in items[label:]:
            if item["kind"] == "field":
                return item
    fields = [item for item in items if item["kind"] == "field"]
    # No label on this screen: the link box is the wider one, the search box is a pill.
    return max(fields, key=lambda item: item["x"]) if len(fields) > 1 else (fields[0] if fields else None)


def reason_on_screen(items):
    """The row's own words, so a failure carries the app's reason and not just ours."""
    for item in items:
        if "فشل" in item["text"] or "خطأ" in item["text"]:
            return item["text"]
    return ""


def app_post(phone, path, payload, port="", token=""):
    """POST to the app's own API, the same call its buttons make."""
    port = port or app_port(phone)
    token = token or app_token(phone)
    if not port or not token:
        return None, "port=%r token=%s" % (port, "found" if token else "missing")
    phone.adb("forward", "tcp:%s" % port, "tcp:%s" % port, quiet=True)
    done = subprocess.run(["curl", "-s", "--max-time", "10", "-H",
                           "Cookie: %s=%s" % (SESSION_COOKIE, token),
                           "-H", "Content-Type: application/json", "-X", "POST",
                           "--data", json.dumps(payload),
                           "http://127.0.0.1:%s%s" % (port, path)],
                          cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                          check=False, timeout=20)
    try:
        return json.loads(done.stdout or "null"), ""
    except ValueError:
        return None, "curl said %r" % (done.stdout or "")[:200]


def app_jobs(phone, port="", token=""):
    body, _ = app_api(phone, "/api/jobs", port, token)
    return ((body or {}).get("jobs") or []) if body else []


def app_state(phone, port="", token=""):
    body, _ = app_api(phone, "/api/state", port, token)
    return body or {}


def newest_job(phone, port, token, known):
    """The job that was not there before this press."""
    fresh = [job for job in app_jobs(phone, port, token) if job.get("id") not in known]
    return max(fresh, key=lambda job: job.get("created_at") or 0) if fresh else None


def wait_file(phone, name, want, seconds=180):
    """Wait until a file of exactly this size is in MediaStore, the way the user sees it."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if published_files(phone).get(name) == want:
            return True
        time.sleep(2)
    return False


def press_link(phone, url):
    """Type the link, scan, press its download pill. True when the pill was pressed."""
    if not back_to_link(phone):
        return False
    landed, items, why = type_link(phone, url)
    if not landed:
        return False
    scan = find(controls(phone), "فحص الرابط", "بحث")
    if scan:
        phone.tap(scan["x"], scan["y"])
    row = wait_for(phone, lambda i: row_pill(i, url), seconds=180)
    if row is None:
        return False
    phone.tap(row["x"], row["y"])
    return True


def download_checks(crawler):
    """Finish, progress, pause and resume, and cancel — measured on the app, not on a screen tree.

    Every earlier version of this read the page through uiautomator, and on 20270102
    that tree came back empty while the screenshot showed 49% with a pause and a
    cancel button: the findings were about the instrument, not the app. Progress and
    the two controls are now read and driven through the app's own API — the same
    /api/jobs calls the buttons make — with a screenshot at each step as the record.
    """
    url = os.environ.get("FIXTURE_URL")
    slow = os.environ.get("FIXTURE_SLOW_URL")
    stop_url = os.environ.get("FIXTURE_CANCEL_URL") or slow
    want = int(os.environ.get("FIXTURE_SIZE") or 0)
    want_slow = int(os.environ.get("FIXTURE_SLOW_SIZE") or 0)
    if not (url and want):
        return
    phone = crawler.phone
    checks = []
    folder = crawler.results / "download-checks"
    folder.mkdir(parents=True, exist_ok=True)
    port, token = app_port(phone), app_token(phone)

    def flush():
        (folder / "checks.json").write_text(json.dumps(checks, indent=2, ensure_ascii=False) + "\n",
                                            encoding="utf-8")

    def issue(title, severity, detail):
        checks.append({"title": title, "severity": severity, "screens": ["download-checks"],
                       "detail": detail})
        flush()

    def good(title, detail):
        checks.append({"title": title, "severity": "info", "screens": ["download-checks"],
                       "detail": detail})
        flush()

    if not port or not token:
        issue("The app's own API could not be reached", "major",
              "port=%r token=%s: without it progress and the two controls cannot be measured"
              % (port, "found" if token else "missing"))
        crawler.issues.extend(checks)
        return

    # 1. one download that finishes, at the exact size the device reports
    before = published_files(phone)
    known = {job.get("id") for job in app_jobs(phone, port, token)}
    if not press_link(phone, url):
        issue("A download could not be started", "critical",
              "finish: the link was not typed or no row appeared; the screen said %r"
              % (screen_words(phone),))
    else:
        job = None
        for _ in range(15):
            job = newest_job(phone, port, token, known)
            if job is not None:
                break
            time.sleep(2)
        if job is None:
            issue("A download could not be started", "critical",
                  "finish: the press produced no job in the app's own list (%r)"
                  % ([j.get("state") for j in app_jobs(phone, port, token)],))
        elif wait_file(phone, "clip.mp4", want, 240):
            capture(phone, folder, "01-finished")
            good("A download finished at the right size", "%d bytes in MediaStore" % want)
        else:
            capture(phone, folder, "01-stuck")
            app_log(phone, folder, "01-stuck")
            issue("A download did not finish", "critical",
                  "no %d byte file after 240s; the job said %r; the screen said %r"
                  % (want, job.get("state"), screen_words(phone)))

    # 2. progress, then pause and resume, on the slow link
    if slow and want_slow:
        known = {job.get("id") for job in app_jobs(phone, port, token)}
        if not press_link(phone, slow):
            issue("A download could not be started", "critical", "resume: no row for the slow link")
        else:
            job = None
            for _ in range(15):
                job = newest_job(phone, port, token, known)
                if job is not None:
                    break
                time.sleep(2)
            seen, paused_at = [], None
            deadline = time.monotonic() + 120
            while job is not None and time.monotonic() < deadline:
                state = app_state(phone, port, token)
                percent = int(state.get("progress") or 0)
                seen.append(percent)
                if 3 < percent < 95:
                    capture(phone, folder, "02-progress-%d" % percent)
                if paused_at is None and percent >= 8:
                    answer, _ = app_post(phone, "/api/jobs/pause", {"id": job["id"]}, port, token)
                    paused_at = answer
                    time.sleep(3)
                    after = {j.get("id"): j for j in app_jobs(phone, port, token)}.get(job["id"], {})
                    if str(after.get("state")) == "paused":
                        capture(phone, folder, "02-paused")
                        break
                time.sleep(2)
            moved = [p for p in seen if 3 < p < 95]
            if moved:
                good("Progress moved while the download ran", "saw %r%%" % (moved[:8],))
            else:
                issue("Progress never moved", "major", "percent samples: %r" % (seen[:20],))
            if paused_at is None:
                issue("A running download could not be paused", "major",
                      "no job to pause; percent samples %r" % (seen[:20],))
            else:
                answer, _ = app_post(phone, "/api/jobs/resume", {"id": job["id"]}, port, token)
                if wait_file(phone, "slow.mp4", want_slow, 240):
                    capture(phone, folder, "02-resumed")
                    good("Pause and resume finished the file whole",
                         "%d bytes after pausing at %s%%" % (want_slow, moved[-1] if moved else "?"))
                else:
                    capture(phone, folder, "02-resume-stuck")
                    app_log(phone, folder, "02-resume-stuck")
                    issue("A resumed download did not finish", "critical",
                          "no %d byte file after the resume; the job said %r"
                          % (want_slow, {j.get("id"): j.get("state")
                                         for j in app_jobs(phone, port, token)}.get(job["id"])))

    # 3. cancel: no file, and the app says cancelled
    if stop_url:
        known = {job.get("id") for job in app_jobs(phone, port, token)}
        before = published_files(phone)
        if not press_link(phone, stop_url):
            issue("A download could not be started", "critical", "cancel: no row for the third link")
        else:
            job = None
            for _ in range(15):
                job = newest_job(phone, port, token, known)
                if job is not None:
                    break
                time.sleep(2)
            cancelled = None
            if job is not None:
                deadline = time.monotonic() + 60
                while time.monotonic() < deadline:
                    percent = int(app_state(phone, port, token).get("progress") or 0)
                    if percent >= 5:
                        break
                    time.sleep(2)
                capture(phone, folder, "03-before-cancel")
                cancelled, _ = app_post(phone, "/api/jobs/cancel", {"id": job["id"]}, port, token)
                time.sleep(3)
            state = {j.get("id"): j.get("state") for j in app_jobs(phone, port, token)}.get(
                job["id"] if job else "", None)
            time.sleep(4)
            after = published_files(phone)
            new = [name for name in after if name not in before]
            if new:
                issue("Cancel left a finished file", "critical", "files after the cancel: %r" % new)
            elif state != "cancelled":
                capture(phone, folder, "03-not-cancelled")
                issue("The app did not cancel the download", "major",
                      "the job said %r after /api/jobs/cancel answered %r" % (state, cancelled))
            else:
                capture(phone, folder, "03-cancelled")
                good("Cancel stopped the download and left no file", "job cancelled, no new file")

    flush()
    crawler.issues.extend([c for c in checks if c["severity"] != "info"])
    crawler.download_checks = checks
    print("download checks: %d run, %d findings"
          % (len(checks), len([c for c in checks if c["severity"] != "info"])))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("results")
    parser.add_argument("--app-id", required=True)
    parser.add_argument("--persona", required=True)
    parser.add_argument("--taps", type=int, default=150)
    parser.add_argument("--minutes", type=float, default=15)
    parser.add_argument("--depth", type=int, default=8)
    args = parser.parse_args(argv)
    results = Path(args.results)
    results.mkdir(parents=True, exist_ok=True)
    crawler = Crawler(Phone(args.app_id), results, args.app_id, args.taps, args.minutes, args.depth)
    crawler.run()
    try:
        download_checks(crawler)
    except Exception as error:   # a check that breaks must not lose the map
        crawler.issues.append({"title": "The download checks could not run", "severity": "major",
                               "screens": ["download-checks"], "detail": repr(error)})
    summary = crawler.report(args.persona)
    for n in range(1, crawler.starts + 1):
        subprocess.run([sys.executable, "scripts/ecr_trace.py", str(results / f"map-{n:02d}"), "--persona", args.persona,
                        "--app-id", args.app_id], cwd=ROOT, check=False)
    # public log: counts only, no screen names (they may come from a private app)
    print(f"map: {len(summary['screens_found'])} screens, {summary['taps']} taps, {summary['starts']} starts of the app, "
          f"{len(summary['blocked'])} forms not passed{'' if summary['finished'] else ', budget used up'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
