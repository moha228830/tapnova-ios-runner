#!/usr/bin/env python3
"""The Tapnova iOS check, on a GitHub macOS runner. Python 3 standard library only.

It asks Tapnova for one run's work (the app's files, its saved scenarios, the devices), builds the app for the iOS Simulator,
replays every scenario on every device, and sends back a picture after every step and the result.

It holds no secret. Every call to Tapnova carries the identity token GitHub signs for this job (OIDC), which names this
repository, this workflow file and this run; Tapnova checks it against the run it sent here.
"""
import base64, http.client, http.cookiejar, http.server, json, os, re, shutil, signal, socketserver, subprocess, sys, threading, time, traceback, urllib.error, urllib.parse, urllib.request

RUN = os.environ.get("TAPNOVA_RUN", "")
API = os.environ.get("TAPNOVA_API", "").rstrip("/")
if not re.fullmatch(r"ios_[0-9a-f]{20}", RUN) or not re.fullmatch(r"https://[a-z0-9.-]+", API):
    sys.exit("bad inputs: this workflow is started by Tapnova, not by hand")
BASE = API + "/account/ios-run/" + RUN
WORK = os.path.abspath("work")
APP_DIR = os.path.join(WORK, "app")
SHOTS = os.path.join(WORK, "shots")
EXPECT_WAIT = 8.0


class Fault(Exception):
    """A failure with who it belongs to: platform (ours) or app (the customer's)."""

    def __init__(self, msg, platform):
        super().__init__(msg)
        self.platform = platform


def sh(args, timeout=900, cwd=None, check=False, stdin=None):
    try:
        p = subprocess.run(args, cwd=cwd, timeout=timeout, input=stdin, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace")
        out, rc = p.stdout or "", p.returncode
    except subprocess.TimeoutExpired as e:
        out, rc = (e.stdout or "") if isinstance(e.stdout, str) else "", 124
    if check and rc != 0:
        raise RuntimeError("%s failed (%d): %s" % (args[0:3], rc, out[-600:]))
    return rc, out


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def identity():
    """GitHub's signed token for this job, made for Tapnova's address only."""
    url = os.environ["ACTIONS_ID_TOKEN_REQUEST_URL"] + "&audience=" + urllib.request.quote(API, safe="")
    req = urllib.request.Request(url, headers={"Authorization": "Bearer " + os.environ["ACTIONS_ID_TOKEN_REQUEST_TOKEN"]})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)["value"]


def call(path, body=None, tries=3):
    data = json.dumps(body if body is not None else {}).encode()
    last = None
    for i in range(tries):
        req = urllib.request.Request(BASE + path, data=data, method="POST",
                                     headers={"Authorization": "Bearer " + identity(), "Content-Type": "application/json", "User-Agent": "tapnova-ios-runner"})
        try:
            with urllib.request.urlopen(req, timeout=90) as r:
                text = r.read().decode("utf-8", "replace")
                try:
                    return r.status, json.loads(text)
                except Exception:  # an answer that is not Tapnova's (a proxy's page)
                    return 502, {"message": "not Tapnova's answer: " + text[:200]}
        except urllib.error.HTTPError as e:
            text = e.read().decode("utf-8", "replace")
            try:
                msg = json.loads(text)
            except Exception:
                msg = {"message": text[:300]}
            if e.code < 500:
                return e.code, msg
            last = (e.code, msg)
        except Exception as e:  # the network: once more
            last = (0, {"message": str(e)})
        time.sleep(3 * (i + 1))
    return last


# ---- the simulator ----

def simulators():
    _, out = sh(["xcrun", "simctl", "list", "devices", "available", "-j"])
    devs = []
    for runtime, lst in json.loads(out)["devices"].items():
        if "iOS" not in runtime:
            continue
        for d in lst:
            devs.append((runtime, d["name"], d["udid"]))
    devs.sort()
    return devs


def pick_simulator(prefixes):
    devs = simulators()
    for p in prefixes:
        hit = [d for d in devs if d[1].startswith(p)]
        if hit:
            return hit[-1]  # the newest iOS that has it
    return None


class Phone:
    def __init__(self, udid):
        self.udid = udid

    def axe(self, *args, timeout=60):
        return sh(["axe", *args, "--udid", self.udid], timeout=timeout)

    def tree(self):
        rc, out = self.axe("describe-ui")
        if rc != 0:
            return []
        try:
            start = out.index("[") if "[" in out else 0
            return flat(json.loads(out[start:]))
        except Exception:
            return []

    def texts(self):
        return [t for n in self.tree() for t in (n["label"], n["value"]) if t]

    def find(self, text, fields=False):
        """The node that shows text, matched as Tapnova's Android phones match it (pickElement): Arabic folded (fold), then
        the whole label first, then one line of it (a tab reads "Cart\nTab 2 of 4": its line "Cart" is an exact match, which
        a card's "Add to cart" must not beat), then a label that contains it. In each, a control before a plain text, and the
        smallest (the control, not its group)."""
        nodes = [n for n in self.tree() if n["w"] > 0 and n["h"] > 0 and n["type"] != "Application"]
        if fields:
            nodes = [n for n in nodes if n["type"] in ("TextField", "SecureTextField", "TextArea", "SearchField")] or nodes
        w = fold(text)
        if not w:
            return None
        whole = lambda n: fold(n["label"]) == w or fold(n["value"]) == w
        line = lambda n: any(fold(x) == w for x in (n["label"] + "\n" + n["value"]).split("\n"))
        part = lambda n: w in fold(n["label"]) or w in fold(n["value"])
        for match in (whole, line, part):
            hit = [n for n in nodes if match(n)]
            if hit:
                return min(hit, key=lambda n: (n["type"] in PASSIVE, n["w"] * n["h"]))
        return None

    def tap(self, n):
        return self.axe("tap", "-x", str(int(n["x"] + n["w"] / 2)), "-y", str(int(n["y"] + n["h"] / 2)))

    def screen_size(self):
        for n in self.tree():
            if n["type"] == "Application":
                return n["w"], n["h"]
        return 390, 800

    def shot(self, path):
        png = path + ".png"
        rc, out = sh(["xcrun", "simctl", "io", self.udid, "screenshot", png], timeout=60)
        if rc != 0:
            return None
        # a JPEG the report can hold: at most 1100 px tall
        rc, _ = sh(["sips", "-s", "format", "jpeg", "-s", "formatOptions", "55", "-Z", "1100", png, "--out", path], timeout=60)
        return path if rc == 0 and os.path.getsize(path) < 390 * 1024 else None


PASSIVE = ("StaticText", "Image", "Other", "Group")  # what shows, not what is pressed


def fold(s):
    """Text as Tapnova's Android phones compare it (foldText): Arabic marks and the tatweel gone, a letter written several
    ways made one (أ إ آ ٱ -> ا, ى ئ -> ي, ة -> ه, ؤ -> و), spaces collapsed, lower case."""
    out = []
    for ch in str(s or ""):
        c = ord(ch)
        if 0x064B <= c <= 0x065F or c in (0x0670, 0x0640):
            continue
        out.append({"أ": "ا", "إ": "ا", "آ": "ا", "ٱ": "ا", "ى": "ي", "ئ": "ي", "ة": "ه", "ؤ": "و"}.get(ch, ch))
    return " ".join("".join(out).split()).lower()


def flat(tree):
    out = []

    def walk(n):
        if isinstance(n, list):
            for x in n:
                walk(x)
        elif isinstance(n, dict):
            f = n.get("frame") or {}
            out.append({"type": n.get("type") or "", "label": n.get("AXLabel") or "", "value": n.get("AXValue") or "",
                        "x": f.get("x", 0), "y": f.get("y", 0), "w": f.get("width", 0), "h": f.get("height", 0)})
            walk(n.get("children") or [])

    walk(tree)
    return out


# ---- a scenario's steps, the same ones Tapnova's own phones run ----

def describe(step):
    if len(step) != 1:
        return "+".join(sorted(step))
    k = next(iter(step))
    return k + " " + json.dumps(step[k], ensure_ascii=False)[:80]


PASTE_ALLOW = ("Allow Paste", "السماح باللصق")
PASTE_MENU = ("Paste", "لصق")


def field_has(phone, text):
    """True when a text field on the screen holds text (what was typed is read back, never assumed)."""
    for n in phone.tree():
        if n["type"] in ("TextField", "SecureTextField", "TextArea", "SearchField") and text in n["value"]:
            return True
    return False


def allow_paste(phone):
    """iOS asks before an app reads what another put on the pasteboard: the check says yes, as a person would."""
    for _ in range(6):
        n = next((phone.find(t) for t in PASTE_ALLOW if phone.find(t)), None)
        if n:
            phone.tap(n)
            return
        time.sleep(0.4)


def paste_text(phone, text, field):
    """Text a US keyboard cannot type (Arabic, emoji): put on the simulator's pasteboard and pasted into the focused field,
    first with the keyboard's Cmd+V, else with the field's own Paste menu; then read back from the field."""
    rc, out = sh(["xcrun", "simctl", "pbcopy", phone.udid], timeout=30, stdin=str(text))
    if rc != 0:
        return "the pasteboard could not be set: " + out[-200:]
    phone.axe("key-combo", "--modifiers", "227", "--key", "25")  # Cmd (227) + V (25), HID codes
    allow_paste(phone)
    if wait_for(lambda: field_has(phone, text), 3):
        return ""
    if field:  # the field's menu: a long press, then Paste
        cx, cy = str(int(field["x"] + field["w"] / 2)), str(int(field["y"] + field["h"] / 2))
        phone.axe("touch", "-x", cx, "-y", cy, "--down", "--up", "--delay", "1.2")
        menu = wait_for(lambda: next((phone.find(t) for t in PASTE_MENU if phone.find(t)), None), 4)
        if menu:
            phone.tap(menu)
            allow_paste(phone)
            if wait_for(lambda: field_has(phone, text), 3):
                return ""
    return TYPING_LIMIT + ": neither the keyboard nor the field's Paste put %r in the field" % (str(text)[:40],)


def type_text(phone, text, field=None):
    text = str(text)
    if not text.isascii():
        return paste_text(phone, text, field)
    rc, out = phone.axe("type", text)
    if rc != 0:
        return TYPING_LIMIT + " (it types what a US keyboard has): " + out[-200:]
    return ""


def scroll(phone, direction):
    w, h = phone.screen_size()
    x = str(int(w / 2))
    a, b = (str(int(h * 0.70)), str(int(h * 0.30))) if direction != "up" else (str(int(h * 0.30)), str(int(h * 0.70)))
    return phone.axe("swipe", "--start-x", x, "--start-y", a, "--end-x", x, "--end-y", b)


KEY_NAMES = {}  # what each key a scenario names showed on Tapnova's Android phone: an iOS accessibility tree has no keys


def find_named(phone, text, fields=False):
    """The control a step names: by what it shows; else, when the step names a Flutter key, by the name that key showed on the
    Android phone (its first line: a card's lines are joined differently on iOS)."""
    n = phone.find(text, fields)
    if n or text not in KEY_NAMES:
        return n
    name = KEY_NAMES[text]
    return phone.find(name, fields) or phone.find(name.split("\n")[0].strip(), fields)


def run_step(phone, step):
    """'' when the step held, else why not."""
    if len(step) != 1:
        return "a step has exactly one action"
    kind, arg = next(iter(step.items()))
    if kind == "tap_text":
        n = wait_for(lambda: find_named(phone, str(arg)), 5)
        if not n:
            return "%r is not on the screen%s: %s" % (arg, no_key_name(arg), " | ".join(phone.texts())[:400])
        rc, out = phone.tap(n)
        return "" if rc == 0 else "the tap failed: " + out[-200:]
    if kind == "fill":
        for f in arg if isinstance(arg, list) else []:
            n = wait_for(lambda: find_named(phone, str(f.get("label", "")), fields=True), 5)
            if not n:
                return "the field %r is not on the screen: %s" % (f.get("label"), " | ".join(phone.texts())[:400])
            phone.tap(n)
            time.sleep(0.8)
            why = type_text(phone, f.get("text", ""), n)
            if why:
                return why
        return ""
    if kind == "type_text":
        return type_text(phone, arg)
    if kind == "scroll_to":
        for _ in range(10):
            if find_named(phone, str(arg)):
                return ""
            scroll(phone, "down")
            time.sleep(0.7)
        return "%r was not reached by scrolling down" % (arg,)
    if kind == "back":
        n = phone.find("Back")
        if n:
            phone.tap(n)
        else:  # iOS has no Back key: the swipe from the left edge
            w, h = phone.screen_size()
            phone.axe("swipe", "--start-x", "2", "--start-y", str(int(h / 2)), "--end-x", str(int(w * 0.8)), "--end-y", str(int(h / 2)))
        return ""
    if kind == "wait_ms":
        time.sleep(min(max(float(arg or 0), 0), 10000) / 1000)
        return ""
    if kind == "set_device":
        return ""  # the device's settings are the iOS device's own here
    if kind in ("expect_text", "expect_no_text"):
        want_no = kind == "expect_no_text"
        end = time.time() + EXPECT_WAIT
        last = ""
        while True:
            last = " | ".join(phone.texts())
            if (str(arg) in last) != want_no:
                return ""
            if time.time() > end:
                break
            time.sleep(0.5)
        return ("%r is still on the screen: %s" if want_no else "%r is not on the screen: %s") % (arg, last[:500])
    return "unknown step (tap_text, fill, type_text, scroll_to, back, wait_ms, set_device, expect_text, expect_no_text)"


KEY_LIKE = re.compile(r"^[a-z0-9]+([_-][a-z0-9]+)+$")


def no_key_name(arg):
    """When a step's text looks like a Flutter key Tapnova has no name for yet: said, so it is not read as the app's bug."""
    a = str(arg)
    if a in KEY_NAMES or not KEY_LIKE.match(a):
        return ""
    return " (%r looks like a Flutter key, which an iOS Simulator does not show; run the scenarios once on Tapnova's Android phone (run_scenarios) so the name it shows is learned)" % a


def wait_for(fn, seconds):
    end = time.time() + seconds
    while True:
        v = fn()
        if v or time.time() > end:
            return v
        time.sleep(0.5)


# ---- a website in a phone browser ----

class WebFrames:
    """Frames.take for a browser page."""

    def __init__(self, frames):
        self.frames = frames

    def take(self, page, device, caption, ok):
        f = self.frames
        if f.n >= f.limit:
            return -1
        path = os.path.join(SHOTS, "%d.jpg" % f.n)
        try:
            page.screenshot(path=path, type="jpeg", quality=70, timeout=15000)
        except Exception:
            return -1
        code, _ = call("/frame", {"n": f.n, "jpeg": base64.b64encode(open(path, "rb").read()).decode()})
        if code != 200:
            return -1
        f.list.append({"n": f.n, "device": device, "caption": caption[:160], "ok": ok})
        f.n += 1
        return f.n - 1


def web_setup():
    """The browsers, installed on the machine for this run."""
    rc, out = sh([sys.executable, "-m", "pip", "install", "--quiet", "--break-system-packages", "playwright"], timeout=600)
    if rc != 0:
        rc, out = sh([sys.executable, "-m", "pip", "install", "--quiet", "--user", "playwright"], timeout=600)
    if rc != 0:
        raise Fault("the browser driver could not be installed on the machine: " + out[-300:], platform=True)
    rc, out = sh([sys.executable, "-m", "playwright", "install", "webkit", "chromium"], timeout=900)
    if rc != 0:
        raise Fault("the browsers could not be installed on the machine: " + out[-300:], platform=True)


def web_find(page, text, fields=False):
    """The element that shows text: a field by its label or placeholder; otherwise an exact text first, then one that contains it."""
    tries = []
    if fields:
        tries += [page.get_by_label(text, exact=True), page.get_by_placeholder(text, exact=True), page.get_by_label(text), page.get_by_placeholder(text)]
    else:
        tries += [page.get_by_role("button", name=text, exact=True), page.get_by_role("link", name=text, exact=True),
                  page.get_by_text(text, exact=True), page.get_by_text(text)]
    for loc in tries:
        try:
            n = loc.count()
            for i in range(min(n, 5)):
                if loc.nth(i).is_visible():
                    return loc.nth(i)
        except Exception:
            pass
    return None


def web_text(page):
    try:
        return " | ".join(t.strip() for t in page.inner_text("body", timeout=5000).splitlines() if t.strip())
    except Exception:
        return ""


def web_step(page, step):
    """One step of a scenario in the browser: "" when it held, the reason when it did not."""
    if not isinstance(step, dict) or len(step) != 1:
        return "a step has exactly one action"
    kind, arg = next(iter(step.items()))
    try:
        if kind == "tap_text":
            el = wait_for(lambda: web_find(page, str(arg)), 5)
            if not el:
                return "%r is not on the page: %s" % (arg, web_text(page)[:400])
            el.click(timeout=8000)
            return ""
        if kind == "fill":
            for f in arg if isinstance(arg, list) else []:
                el = wait_for(lambda: web_find(page, str(f.get("label", "")), fields=True), 5)
                if not el:
                    return "the field %r is not on the page: %s" % (f.get("label"), web_text(page)[:400])
                el.fill(str(f.get("text", "")), timeout=8000)
            return ""
        if kind == "type_text":
            page.keyboard.type(str(arg))
            return ""
        if kind == "scroll_to":
            el = wait_for(lambda: web_find(page, str(arg)), 5)
            if not el:
                return "%r is not on the page" % (arg,)
            el.scroll_into_view_if_needed(timeout=8000)
            return ""
        if kind == "back":
            page.go_back(timeout=15000)
            return ""
        if kind == "wait_ms":
            time.sleep(min(max(float(arg or 0), 0), 10000) / 1000)
            return ""
        if kind == "set_device":
            return ""  # the device is the browser's own here
        if kind in ("expect_text", "expect_no_text"):
            want_no = kind == "expect_no_text"
            end = time.time() + EXPECT_WAIT
            last = ""
            while True:
                last = web_text(page)
                if (str(arg) in last) != want_no:
                    return ""
                if time.time() > end:
                    break
                time.sleep(0.5)
            return ("%r is still on the page: %s" if want_no else "%r is not on the page: %s") % (arg, last[:500])
    except Exception as e:
        return "the step failed in the browser: " + str(e).splitlines()[0][:300]
    return "unknown step (tap_text, fill, type_text, scroll_to, back, wait_ms, set_device, expect_text, expect_no_text)"


def run_web_device(pw, dev, url, scenarios, frames):
    """The scenarios on the site at url, in one phone browser. Every scenario starts with a clean browser (no cookies kept)."""
    web = dev["web"]
    out = {"key": dev["key"], "label": dev["label"], "passed": False, "scenarios": []}
    try:
        browser = getattr(pw, web["engine"]).launch()
    except Exception as e:
        out["problem"] = "the browser did not start: " + str(e).splitlines()[0][:200]
        return out, True
    shots = WebFrames(frames)
    try:
        opts = dict(pw.devices.get(web.get("profile", ""), {}))
        opts.pop("default_browser_type", None)
        if not opts:
            opts = {"viewport": {"width": 390, "height": 844}, "device_scale_factor": 3, "is_mobile": web["engine"] != "firefox", "has_touch": True}
        if dev.get("locale"):
            opts["locale"] = dev["locale"]
        if dev.get("dark"):
            opts["color_scheme"] = "dark"
        all_ok = True
        for sc in scenarios:
            ctx = browser.new_context(**opts)
            page = ctx.new_page()
            steps, passed = [], True
            try:
                try:
                    resp = page.goto(url, wait_until="load", timeout=45000)
                    opened = "" if resp is None or resp.status < 400 else "the site answered %d" % resp.status
                except Exception as e:
                    opened = "the site did not open: " + str(e).splitlines()[0][:200]
                time.sleep(1.0)
                n = shots.take(page, dev["key"], sc["name"] + ": opened", opened == "")
                if opened:
                    steps.append({"step": 0, "do": "open " + url, "ok": False, "detail": opened, "frame": n})
                    passed = False
                for i, step in enumerate(sc["steps"] if passed else []):
                    why = web_step(page, step)
                    time.sleep(0.6)
                    ok = why == ""
                    do = describe(step)
                    n = shots.take(page, dev["key"], "%s: %s" % (sc["name"], do), ok)
                    steps.append({"step": i + 1, "do": do, "ok": ok, "detail": why[:600], "frame": n})
                    log(" ", sc["name"], i + 1, do, "ok" if ok else "FAILED: " + why[:200])
                    if not ok:
                        passed = False
                        break
            finally:
                ctx.close()
            out["scenarios"].append({"name": sc["name"], "passed": passed, "steps": steps})
            all_ok = all_ok and passed
        out["passed"] = all_ok
        return out, False
    finally:
        browser.close()


# ---- the project's API, served on the Mac where the app looks for it ----

API_PORT = 3001  # where the app calls its API in the project's sandbox (127.0.0.1:3001)
HOP = {"connection", "keep-alive", "proxy-connection", "transfer-encoding", "te", "trailer", "upgrade", "host", "content-length"}


class SandboxAPI:
    """127.0.0.1:3001 on this Mac, forwarded to the project's own sandbox through the link Tapnova gave the run: the iOS
    Simulator shares the Mac's loopback, so the app reaches the same API and data as on the Android phones of the test.
    Requests are served in parallel over a shared pool of open HTTPS connections (no new handshake per call: about 170 ms a
    call instead of about 410 ms measured from Kuwait).
    The link is a credential: it is never printed (a public runner repository's logs are public)."""

    scheme, connect = "https", http.client.HTTPSConnection  # (a test serves a fake sandbox over plain HTTP)

    def __init__(self, link):
        u = urllib.parse.urlsplit(link)
        if u.scheme != self.scheme or not u.hostname:
            raise ValueError("the sandbox link is not an https address")
        self.link, self.host, self.port = link, u.hostname, u.port
        self.lock = threading.Lock()
        self.pool = []  # idle open connections to the sandbox, shared by every request
        self.cookie = ""
        self.server = None

    def sign_in(self):
        """Opens the link once: the sandbox answers with its session cookie, kept here (never given to the app)."""
        jar = http.cookiejar.CookieJar()
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
        try:
            r = opener.open(urllib.request.Request(self.link, headers={"User-Agent": "tapnova-ios-runner"}), timeout=60)
            final = r.geturl()
            r.read(1)
        except urllib.error.HTTPError as e:
            final = e.geturl()  # the cookie is set before the page answers; a page error says nothing about the API
        host = urllib.parse.urlsplit(final).hostname or self.host  # the sandbox's own address, where the link lands
        got = "; ".join("%s=%s" % (c.name, c.value) for c in jar if c.domain.lstrip(".") == host)
        if not got:
            raise RuntimeError("the sandbox gave no session for the link (it may have expired)")
        with self.lock:
            if host != self.host:
                self.host = host
                for c in self.pool:  # connections to the old address are not reused
                    c.close()
                self.pool = []
            self.cookie = got

    POOL_MAX = 16

    def take(self, fresh=False):
        with self.lock:
            if self.pool and not fresh:
                return self.pool.pop()
            host = self.host
        port = self.port
        return self.connect(host, port, timeout=60) if port else self.connect(host, timeout=60)

    def give_back(self, c):
        with self.lock:
            if c.host == self.host and len(self.pool) < self.POOL_MAX:
                self.pool.append(c)
                return
        c.close()

    def forward(self, method, path, headers, body):
        """(status, headers, body) of the sandbox's answer. A dropped keep-alive connection is opened again once; a session the
        sandbox no longer knows is signed in again once."""
        for attempt in range(3):
            h = {k: v for k, v in headers if k.lower() not in HOP and k.lower() != "cookie"}
            own = [v for k, v in headers if k.lower() == "cookie"]
            with self.lock:
                h["Cookie"] = "; ".join(own + [self.cookie])
            h["Host"] = self.host
            # one stable name toward the sandbox: Cloudflare refuses some clients by their name (error 1010), and a check
            # must not pass or fail by the name of the app's HTTP library
            h["User-Agent"] = "tapnova-ios-runner"
            c = self.take(fresh=attempt > 0)
            try:
                c.request(method, path, body=body, headers=h)
                r = c.getresponse()
                data = r.read()
            except (http.client.HTTPException, OSError):
                c.close()  # a connection the sandbox closed while idle: once more on a new one
                if attempt == 2:
                    raise
                continue
            if r.will_close:
                c.close()
            else:
                self.give_back(c)
            if r.status == 401 and b"through the link" in data[:300] and attempt < 2:
                self.sign_in()
                continue
            out = [(k, v) for k, v in r.getheaders() if k.lower() not in HOP and not (k.lower() == "set-cookie" and v.startswith("__Host-tnv"))]
            return r.status, out, data
        raise RuntimeError("unreachable")

    def start(self):
        self.sign_in()
        api = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"  # the app's client keeps its connection too

            def handle_any(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n) if n > 0 else None
                try:
                    status, headers, data = api.forward(self.command, self.path, self.headers.items(), body)
                except Exception as e:
                    status, headers, data = 502, [("Content-Type", "application/json")], json.dumps({"error": "tapnova check: the sandbox did not answer: %s" % str(e)[:200]}).encode()
                self.send_response(status)
                for k, v in headers:
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(data)

            do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = do_OPTIONS = handle_any

            def log_message(self, *a):
                pass  # no request is printed

        class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
            daemon_threads = True
            allow_reuse_address = True

        self.server = Server(("127.0.0.1", API_PORT), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def warm(self, seconds=180):
        """Waits until the sandbox's API runs: a sleeping sandbox starts on the first call and answers 502 until its API is up."""
        end = time.time() + seconds
        while True:
            try:
                status, _, data = self.forward("GET", "/api/", [], None)
                why = data[:160].decode("utf-8", "replace")
                if why.startswith("error code:"):  # Cloudflare's own refusal, not the API's answer: waiting does not help
                    return "the sandbox's address refused the check (%d %s)" % (status, why.strip())
                if status not in (502, 503, 504):
                    return ""
            except Exception as e:
                why = str(e)[:160]
            if time.time() > end:
                return "the project's API did not start in its sandbox within %d s: %s" % (seconds, why)
            time.sleep(3)

    def stop(self):
        if self.server:
            self.server.shutdown()
            self.server.server_close()
        with self.lock:
            for c in self.pool:
                c.close()
            self.pool = []


def start_sandbox_api(work):
    """The API the app calls, on this Mac; (api, "") when it answers, (None, why) when not."""
    link = work.get("sandbox_link") or ""
    if not link:
        return None, "Tapnova could not give this run a link to the project's sandbox"
    try:
        api = SandboxAPI(link)
        api.start()
    except Exception as e:
        return None, "the project's API could not be served on the Mac: " + str(e)[:200]
    why = api.warm()
    if why:
        api.stop()
        return None, why
    log("the project's API answers on 127.0.0.1:%d (forwarded to its sandbox)" % API_PORT)
    return api, ""


# ---- the run ----

class Frames:
    def __init__(self, limit):
        self.n, self.limit, self.list = 0, limit, []

    def take(self, phone, device, caption, ok):
        if self.n >= self.limit:
            return -1
        path = phone.shot(os.path.join(SHOTS, "%d.jpg" % self.n))
        if not path:
            return -1
        code, _ = call("/frame", {"n": self.n, "jpeg": base64.b64encode(open(path, "rb").read()).decode()})
        if code != 200:
            return -1
        self.list.append({"n": self.n, "device": device, "caption": caption[:160], "ok": ok})
        self.n += 1
        return self.n - 1


def mp4_brand(path):
    """The file's major brand: "qt  " for a QuickTime film (what the simulator writes), "isom" or "mp42" for an MP4."""
    try:
        with open(path, "rb") as f:
            head = f.read(12)
        return head[8:12].decode("latin-1") if head[4:8] == b"ftyp" else ""
    except OSError:
        return ""


def playable(path):
    """The simulator's film is a QuickTime file named .mp4: Chrome plays it, Firefox and some phones do not. The same
    pictures are put in an MP4 box (no new encoding: seconds), with the index first so a browser starts playing at once.
    ffmpeg when the machine has it, else macOS's own avconvert; the original when neither gives an MP4."""
    out = path[:-4] + ".web.mp4"
    tries = []
    if shutil.which("ffmpeg"):
        tries.append(["ffmpeg", "-y", "-loglevel", "error", "-i", path, "-c", "copy", "-movflags", "+faststart", "-brand", "mp42", out])
    if shutil.which("avconvert"):
        tries.append(["avconvert", "--preset", "PresetPassthrough", "--source", path, "--output", out, "--replace"])
    for cmd in tries:
        try:
            subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=120)
        except Exception as e:
            log("the film could not be put in an MP4 box:", e)
            continue
        if os.path.exists(out) and os.path.getsize(out) > 0 and mp4_brand(out) not in ("", "qt  "):
            log("film:", mp4_brand(path), "->", mp4_brand(out), "with", cmd[0])
            return out
    log("film kept as", repr(mp4_brand(path)))
    return path


class Film:
    """The screen of one device recorded for the whole of its scenarios, then sent straight to Tapnova's storage."""

    def __init__(self, udid, device):
        self.device, self.path = device, os.path.join(SHOTS, device + ".mp4")
        self.proc = subprocess.Popen(["xcrun", "simctl", "io", udid, "recordVideo", "--codec", "h264", "--force", self.path],
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def send(self):
        """True when the film is stored."""
        try:
            self.proc.send_signal(signal.SIGINT)
            self.proc.wait(timeout=60)
            self.path = playable(self.path)
            size = os.path.getsize(self.path)
            if size <= 0 or size > 40 * 1024 * 1024:
                return False
            code, out = call("/video", {"device": self.device, "size": size})
            if code != 200:
                return False
            with open(self.path, "rb") as f:
                req = urllib.request.Request(out["url"], data=f.read(), method="PUT", headers={"Content-Type": "video/mp4"})
            with urllib.request.urlopen(req, timeout=300) as r:
                return r.status < 300
        except Exception as e:
            log("the film was not stored:", e)
            return False


def build(work):
    os.makedirs(APP_DIR, exist_ok=True)
    for rel, text in work["files"].items():
        write(rel, text.encode())
    for rel, b64 in (work.get("bin") or {}).items():
        write(rel, base64.b64decode(b64))
    # the project has no ios/ folder: it is made here, for this run only
    rc, out = sh(["flutter", "create", "--platforms", "ios", "--org", "dev.tapnova.check", "."], cwd=APP_DIR, timeout=300)
    if rc != 0:
        raise Fault("the iOS project could not be made from the app: " + out[-500:], platform=False)
    rc, out = sh(["flutter", "pub", "get"], cwd=APP_DIR, timeout=600)
    if rc != 0:
        raise Fault("flutter pub get failed: " + out[-700:], platform=False)
    rc, out = sh(["flutter", "build", "ios", "--simulator", "--debug"], cwd=APP_DIR, timeout=1200)
    log(out[-1500:])
    if rc != 0:
        raise Fault("the app does not build for iOS: " + out[-900:], platform=False)
    root = os.path.join(APP_DIR, "build", "ios", "iphonesimulator")
    apps = [os.path.join(root, d) for d in os.listdir(root) if d.endswith(".app")] if os.path.isdir(root) else []
    if not apps:
        raise Fault("the build made no app", platform=True)
    _, bid = sh(["/usr/libexec/PlistBuddy", "-c", "Print :CFBundleIdentifier", os.path.join(apps[0], "Info.plist")])
    return apps[0], bid.strip()


def write(rel, data):
    rel = rel.replace("\\", "/")
    if rel.startswith("/") or ".." in rel.split("/"):
        return
    path = os.path.join(APP_DIR, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)


TYPING_LIMIT = "the text could not be typed on the simulator's keyboard"
API_LIMIT = "the app calls its API in the project's sandbox (127.0.0.1:3001), which could not be served on the Mac for this run"


def device_limit(out, api_missing):
    """Why Tapnova could not check this device, when its failures come from a limit of the check and not from the app.
    api_missing: the app needs its sandbox's API and the run could not serve it ("" when it was served or not needed)."""
    if out["passed"] or out.get("problem"):
        return ""
    failed = [st for sc in out["scenarios"] for st in sc["steps"] if not st["ok"]]
    typing = [st for st in failed if st["detail"].startswith(TYPING_LIMIT) or "looks like a Flutter key" in st["detail"]]
    reasons = []
    if api_missing:
        reasons.append(API_LIMIT + ": " + api_missing)  # any step may need the API: none can be told apart from a bug here
    elif len(typing) < len(failed):
        return ""  # a failure the limits do not explain: the app's, said as such
    if typing:
        reasons.append("a step could not be done on the simulator (text not typed, or a Flutter key whose name is not learned yet)")
    return "; ".join(reasons)


def run_device(dev, app, bundle, scenarios, frames, videos, api_missing=""):
    out = {"key": dev["key"], "label": dev["label"], "passed": False, "scenarios": []}
    film = None
    sim = pick_simulator(dev["simulator"])
    if not sim:
        out["problem"] = "this machine has no such simulator"
        return out, True
    udid = sim[2]
    log("device", dev["key"], "on", sim[1], sim[0].split(".")[-1])
    phone = Phone(udid)
    rc, o = sh(["xcrun", "simctl", "bootstatus", udid, "-b"], timeout=420)
    if rc != 0:
        out["problem"] = "the simulator did not start"
        return out, True
    try:
        if dev.get("dark"):
            sh(["xcrun", "simctl", "ui", udid, "appearance", "dark"], timeout=240)
        if dev.get("text_size"):
            sh(["xcrun", "simctl", "ui", udid, "content_size", dev["text_size"]], timeout=120)
        film = Film(udid, dev["key"])
        launch = ["xcrun", "simctl", "launch", udid, bundle]
        if dev.get("locale"):
            launch += ["-AppleLanguages", "(%s)" % dev["locale"], "-AppleLocale", dev["locale"]]
        all_ok = True
        for sc in scenarios:
            # every scenario starts from a fresh install: no state left by the one before
            sh(["xcrun", "simctl", "terminate", udid, bundle], timeout=60)
            sh(["xcrun", "simctl", "uninstall", udid, bundle], timeout=120)
            rc, o = sh(["xcrun", "simctl", "install", udid, app], timeout=300)
            if rc != 0:
                out["problem"] = "the app could not be installed on the simulator: " + o[-300:]
                return out, True
            rc, o = sh(launch, timeout=120)
            if rc != 0:
                out["problem"] = "the app did not start: " + o[-300:]
                return out, False
            wait_for(lambda: len(phone.texts()) > 0, 20)
            time.sleep(1.5)
            steps, passed = [], True
            frames.take(phone, dev["key"], sc["name"] + ": opened", True)
            for i, step in enumerate(sc["steps"]):
                why = run_step(phone, step)
                time.sleep(0.6)
                ok = why == ""
                do = describe(step)
                n = frames.take(phone, dev["key"], "%s: %s" % (sc["name"], do), ok)
                steps.append({"step": i + 1, "do": do, "ok": ok, "detail": why[:600], "frame": n})
                log(" ", sc["name"], i + 1, do, "ok" if ok else "FAILED: " + why[:200])
                if not ok:
                    passed = False
                    break
            out["scenarios"].append({"name": sc["name"], "passed": passed, "steps": steps})
            all_ok = all_ok and passed
        out["passed"] = all_ok
        limit = device_limit(out, api_missing)
        if limit:
            out["limit"] = limit
        return out, False
    finally:
        if film and film.send():
            videos.append(dev["key"])
        sh(["xcrun", "simctl", "shutdown", udid], timeout=120)


def main():
    os.makedirs(SHOTS, exist_ok=True)
    code, work = call("/claim")
    if code != 200:
        sys.exit("Tapnova did not give this job the run (%s): %s" % (code, work.get("message")))
    KEY_NAMES.update({str(k): str(v) for k, v in (work.get("key_names") or {}).items()})
    log("run", RUN, "app", work.get("app"), "devices", [d["key"] for d in work["devices"]], "scenarios", [s["name"] for s in work["scenarios"]])
    frames = Frames(int(work.get("max_frames", 120)))
    result = {"devices": [], "frames": frames.list, "videos": []}
    try:
        if work.get("site"):
            run_site(work, frames, result)
        elif not work["scenarios"]:
            raise Fault("the project has no saved scenario to replay", platform=False)
        else:
            run_app(work, frames, result)
    except Fault as e:
        result["error"], result["fault"] = str(e)[:900], "platform" if e.platform else "app"
    except Exception as e:
        traceback.print_exc()
        result["error"], result["fault"] = "the runner failed: " + str(e)[:600], "platform"
    code, out = call("/result", result)
    log("result sent:", code, out)
    if code != 200:
        sys.exit(1)


def run_site(work, frames, result):
    """A site check: the site's scenarios in each phone browser."""
    if not work["scenarios"]:
        raise Fault("the project has no site scenario to replay (.tapnova/site-scenarios/<name>.json)", platform=False)
    web_setup()
    from playwright.sync_api import sync_playwright
    ours = 0
    with sync_playwright() as pw:
        for dev in work["devices"]:
            log("browser", dev["key"], dev["web"]["engine"], "on", work["site"])
            d, platform_fault = run_web_device(pw, dev, work["site"], work["scenarios"], frames)
            ours += platform_fault
            result["devices"].append(d)
    if ours and ours == len(result["devices"]):
        raise Fault(result["devices"][0].get("problem", "the browsers did not start"), platform=True)


def run_app(work, frames, result):
    """An iOS check: the app built for the simulator, its scenarios on each device."""
    app, bundle = build(work)
    rc, out = sh(["brew", "install", "cameroncooke/axe/axe"], timeout=600)
    if rc != 0:
        raise Fault("the screen reader could not be installed on the machine: " + out[-300:], platform=True)
    api, api_missing = None, ""
    if work.get("sandbox_api"):
        api, api_missing = start_sandbox_api(work)
        if api_missing:
            log("the project's API is not served:", api_missing)
    ours = 0
    try:
        for dev in work["devices"]:
            d, platform_fault = run_device(dev, app, bundle, work["scenarios"], frames, result["videos"], api_missing)
            ours += platform_fault
            result["devices"].append(d)
    finally:
        if api:
            api.stop()
    if ours and ours == len(result["devices"]):
        raise Fault(result["devices"][0].get("problem", "the simulators did not start"), platform=True)


if __name__ == "__main__":
    main()
