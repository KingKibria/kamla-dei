"""Voice+screen agent: spoken/typed command -> screen actions.

Original Kamla Dei module (stdlib only). Three layers:

  1. Instant commands — parsed locally, no model call, no screenshot:
     scroll / click / type / press / open / stop
     (English + common Banglish/Bengali variants).
  2. Planner — screenshot + vision model through the existing Brain
     Router, one action per line in a strict grammar:
         click x y | type <text> | press <keys> | scroll <dir> <amount>
         open <target> | wait <seconds> | done <message>
     Invalid lines are dropped and logged, never executed.
  3. Safety gate — click/scroll/wait = green (auto in live mode),
     type/open/press = yellow (explicit approval first), deny-list
     matches (existing DENY_PATTERNS / BLOCKED_SHELL plus password /
     payment / delete / send-type keywords in typed text or targets)
     are blocked outright. Dry-run NEVER executes anything.

Executor: Windows via ctypes SendInput + GDI screenshot (PowerShell
fallback), image kept in memory only. Anywhere else the executor is
"unavailable" and the planner still answers in dry-run. FakeExecutor
records actions for tests.

Vision config (owner sets in kamla.env, never in chat):
    KAMLA_VISION_MODEL     vision-capable model name on a configured
                           provider (required for the planner path)
    KAMLA_VISION_PROVIDER  optional: groq | xkiro (pin the provider;
                           default: heavy routing, Xkiro first)
    KAMLA_SCREEN_EXECUTOR  optional: fake (tests/dev only)
"""
import base64
import json
import os
import platform
import re
import secrets
import struct
import subprocess
import threading
import time
import webbrowser
import zlib
from datetime import datetime, timezone

from .brain import BrainError, RouterBrain
from .loop import DENY_PATTERNS
from .tools import BLOCKED_SHELL

MAX_STEPS = 10
MAX_TYPE_CHARS = 500
MAX_SCROLL = 50
MAX_WAIT = 10.0
APPROVAL_TTL = 600          # pending approval expires after 10 min
SCREENSHOT_MAX_WIDTH = 1280

# Typed text / open targets containing these are blocked outright,
# even with approval — the agent never handles credentials or money.
BLOCKED_KEYWORDS = [
    r"password", r"passwd", r"পাসওয়ার্ড", r"\botp\b", r"verification code",
    r"payment", r"pay now", r"পেমেন্ট", r"credit card", r"card number",
    r"\bcvv\b", r"bank account", r"bkash pin", r"বিকাশ পিন",
    r"transfer money", r"টাকা পাঠা",
    r"delete", r"ডিলিট", r"মুছে ফেল", r"remove account",
    r"\bsend\b", r"পাঠিয়ে দাও", r"পাঠাও",
]
_BLOCKED_KW_RE = re.compile("|".join(BLOCKED_KEYWORDS), re.IGNORECASE)

# Open targets that must never be launched by the agent.
_BLOCKED_OPEN_EXT = (".exe", ".bat", ".cmd", ".ps1", ".msi", ".scr",
                     ".vbs", ".js", ".jar", ".dll", ".reg")
_BLOCKED_OPEN_SCHEME = ("javascript:", "data:", "file:", "vbscript:")

GREEN_ACTIONS = ("click", "scroll", "wait", "done", "stop")
YELLOW_ACTIONS = ("type", "open", "press")


# ---------------------------------------------------------------- audit
class AuditLog:
    """Append-only JSON-lines audit log (one event per line)."""

    def __init__(self, path=None):
        if path is None:
            base = os.path.dirname(os.path.dirname(
                os.path.dirname(os.path.abspath(__file__))))
            path = os.path.join(base, "data", "audit.log")
        self.path = path
        self._lock = threading.Lock()

    def log(self, event, **fields):
        rec = {"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
               "event": event}
        rec.update(fields)
        line = json.dumps(rec, ensure_ascii=False)
        with self._lock:
            try:
                os.makedirs(os.path.dirname(self.path), exist_ok=True)
                with open(self.path, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
            except OSError:
                pass          # audit must never break the agent
        return rec


# ------------------------------------------------------- instant parsing
_STOP_WORDS = {"stop", "থামো", "থাম", "বন্ধ করো", "বন্ধ", "stop koro",
               "thamo", "tham", "bondho koro", "cancel"}
_SCROLL_DIRS = {"up": "up", "down": "down", "উপরে": "up", "নিচে": "down",
                "upore": "up", "niche": "down", "উপর": "up", "নিচ": "down"}


def _clean(text):
    return re.sub(r"\s+", " ", (text or "").strip()).strip(" .!।")


def parse_instant(text):
    """Local parse, no model. Returns an action dict or None."""
    t = _clean(text)
    if not t:
        return None
    low = t.lower()

    if low in _STOP_WORDS:
        return {"action": "stop"}

    # scroll: "scroll down", "scroll down 5", "নিচে স্ক্রল করো",
    #         "scroll niche", "down scroll"
    m = re.match(r"^(?:scroll|স্ক্রল)(?:\s+(?:koro|করো))?\s+"
                 r"(up|down|উপরে|নিচে|upore|niche|উপর|নিচ)"
                 r"(?:\s+(\d{1,2}))?$", low)
    if not m:
        m = re.match(r"^(up|down|উপরে|নিচে|upore|niche|উপর|নিচ)\s+"
                     r"(?:scroll|স্ক্রল)(?:\s+(?:koro|করো))?"
                     r"(?:\s+(\d{1,2}))?$", low)
    if m:
        amount = int(m.group(2)) if m.group(2) else 3
        return {"action": "scroll", "direction": _SCROLL_DIRS[m.group(1)],
                "amount": max(1, min(amount, MAX_SCROLL))}

    # click: "click", "ক্লিক করো", "click koro", "click 500 300"
    m = re.match(r"^(?:click|ক্লিক)(?:\s+(?:koro|করো))?"
                 r"(?:\s+(\d{1,5})\s+(\d{1,5}))?$", low)
    if m:
        act = {"action": "click"}
        if m.group(1):
            act["x"], act["y"] = int(m.group(1)), int(m.group(2))
        return act

    # type / press / open with a leading verb (keep original casing)
    m = re.match(r"^(?:type|লেখো|লিখো|লেখ|lekho|likho)\s+(.+)$", t,
                 re.IGNORECASE)
    if m:
        return {"action": "type", "text": m.group(1).strip()}
    m = re.match(r"^(?:press|চাপো|chapo)\s+(.+)$", t, re.IGNORECASE)
    if m:
        return {"action": "press", "keys": m.group(1).strip().lower()}
    m = re.match(r"^(?:open|খোলো|খুলো|খোল|kholo|khulo)\s+(.+)$", t,
                 re.IGNORECASE)
    if m and "খুলে" not in m.group(1) and "khule" not in m.group(1).lower():
        return {"action": "open", "target": m.group(1).strip()}

    # "<target> খোলো" / "<target> kholo" — single target only; a longer
    # sentence ("Chrome খুলে Gmail-এ যাও") belongs to the planner.
    m = re.match(r"^(\S+(?:\s\S+)?)\s+(?:খোলো|খুলো|kholo|khulo)$", t,
                 re.IGNORECASE)
    if m and "খুলে" not in t and "khule" not in low:
        return {"action": "open", "target": m.group(1).strip()}

    return None


# ------------------------------------------------------- planner parsing
def parse_plan_lines(text):
    """Strict grammar, one action per line.

    Returns (actions, invalid_lines). Invalid lines are dropped here;
    the caller logs them. They are never executed.
    """
    actions, invalid = [], []
    for raw in (text or "").splitlines():
        line = raw.strip().strip("`")
        if not line:
            continue
        line = re.sub(r"^(?:[-*•]\s+|\d+[.)]\s+)", "", line)
        act = _parse_plan_line(line)
        if act is None:
            invalid.append(raw.strip())
        elif len(actions) < MAX_STEPS:
            actions.append(act)
        else:
            invalid.append(raw.strip() + "  [over step limit]")
    return actions, invalid


def _parse_plan_line(line):
    m = re.match(r"^click\s+(\d{1,5})\s+(\d{1,5})$", line, re.IGNORECASE)
    if m and int(m.group(1)) <= 20000 and int(m.group(2)) <= 20000:
        return {"action": "click", "x": int(m.group(1)),
                "y": int(m.group(2))}
    m = re.match(r"^scroll\s+(up|down)(?:\s+(\d{1,2}))?$", line,
                 re.IGNORECASE)
    if m:
        amount = int(m.group(2)) if m.group(2) else 3
        return {"action": "scroll", "direction": m.group(1).lower(),
                "amount": max(1, min(amount, MAX_SCROLL))}
    m = re.match(r"^type\s+(.+)$", line, re.IGNORECASE)
    if m:
        return {"action": "type", "text": m.group(1).strip()}
    m = re.match(r"^press\s+([a-z0-9_+.\- ]+)$", line, re.IGNORECASE)
    if m:
        keys = re.sub(r"\s*\+\s*", "+", m.group(1).strip().lower())
        keys = keys.replace(" ", "+")
        return {"action": "press", "keys": keys}
    m = re.match(r"^open\s+(.+)$", line, re.IGNORECASE)
    if m:
        return {"action": "open", "target": m.group(1).strip()}
    m = re.match(r"^wait\s+(\d+(?:\.\d+)?)$", line, re.IGNORECASE)
    if m:
        return {"action": "wait",
                "seconds": max(0.0, min(float(m.group(1)), MAX_WAIT))}
    m = re.match(r"^done(?:\s+(.+))?$", line, re.IGNORECASE)
    if m:
        return {"action": "done", "message": (m.group(1) or "").strip()}
    return None


# ------------------------------------------------------------ safety gate
def safety_gate(action):
    """Returns (level, reason): level is green | yellow | blocked."""
    kind = action.get("action")
    if kind not in GREEN_ACTIONS + YELLOW_ACTIONS:
        return "blocked", "অজানা অ্যাকশন: %s" % kind

    payload = ""
    if kind == "type":
        payload = action.get("text") or ""
        if len(payload) > MAX_TYPE_CHARS:
            return "blocked", "লেখা অনেক লম্বা (%d অক্ষরের বেশি)" % MAX_TYPE_CHARS
    elif kind == "open":
        payload = action.get("target") or ""
    elif kind == "press":
        payload = action.get("keys") or ""

    low = payload.lower()
    for pat in DENY_PATTERNS:
        if pat in low:
            return "blocked", "deny-list-এ আছে: %s" % pat
    for pat in BLOCKED_SHELL:
        if re.search(pat, payload):
            return "blocked", "নিষিদ্ধ shell প্যাটার্ন"
    if kind in YELLOW_ACTIONS and _BLOCKED_KW_RE.search(payload):
        return "blocked", ("password/payment/delete/send জাতীয় কাজ "
                           "এজেন্ট করবে না — এটা নিজে করো")
    if kind == "open":
        target = low.strip()
        if target.startswith(_BLOCKED_OPEN_SCHEME):
            return "blocked", "এই ধরনের লিংক খোলা যাবে না"
        if target.split("?")[0].endswith(_BLOCKED_OPEN_EXT):
            return "blocked", "প্রোগ্রাম ফাইল সরাসরি চালানো যাবে না"
        if re.search(r"[;&|`$<>]", payload):
            return "blocked", "target-এ shell অক্ষর আছে"
    if kind == "click":
        for axis in ("x", "y"):
            v = action.get(axis)
            if v is not None and not (0 <= int(v) <= 20000):
                return "blocked", "click-এর অবস্থান সীমার বাইরে"

    if kind in GREEN_ACTIONS:
        return "green", ""
    return "yellow", "অনুমতি লাগবে"


def describe_action(action):
    kind = action.get("action")
    if kind == "click":
        if "x" in action:
            return "click (%s, %s)" % (action["x"], action["y"])
        return "click (মাউস যেখানে আছে)"
    if kind == "scroll":
        return "scroll %s ×%s" % (action.get("direction"),
                                  action.get("amount"))
    if kind == "type":
        return "type: %s" % (action.get("text") or "")[:120]
    if kind == "press":
        return "press %s" % action.get("keys")
    if kind == "open":
        return "open %s" % action.get("target")
    if kind == "wait":
        return "wait %ss" % action.get("seconds")
    if kind == "done":
        return "done: %s" % (action.get("message") or "")
    return str(kind)


# -------------------------------------------------------------- executors
class ExecutorError(Exception):
    pass


class FakeExecutor:
    """Records actions instead of performing them (tests/dev)."""
    kind = "fake"

    def __init__(self, screenshot_png=None, size=(1280, 720)):
        self.actions = []
        self.screenshot_calls = 0
        self._png = screenshot_png or _tiny_png()
        self._size = size

    def available(self):
        return True

    def screenshot(self):
        self.screenshot_calls += 1
        return self._png, "image/png", self._size[0], self._size[1]

    def execute(self, action):
        self.actions.append(dict(action))
        return "fake: %s" % describe_action(action)


class UnavailableExecutor:
    kind = "unavailable"

    def available(self):
        return False

    def screenshot(self):
        raise ExecutorError("এই প্ল্যাটফর্মে স্ক্রিন ধরা যায় না "
                            "(Windows লাগবে)")

    def execute(self, action):
        raise ExecutorError("এই প্ল্যাটফর্মে মাউস/কীবোর্ড চালানো যায় না "
                            "(Windows লাগবে)")


def _tiny_png():
    """1x1 transparent PNG, for FakeExecutor screenshots."""
    return _bgra_to_png(1, 1, b"\x00\x00\x00\xff", top_down=True)


def _downscale_factor(width, max_width=SCREENSHOT_MAX_WIDTH):
    return max(1, -(-width // max_width))   # ceil(width / max_width)


def _bgra_to_png(width, height, bgra, top_down=False,
                 max_width=SCREENSHOT_MAX_WIDTH):
    """Encode a BGRA pixel buffer as PNG bytes (stdlib zlib only).

    GDI gives bottom-up rows; pass top_down=False for those. Wide
    screens are nearest-neighbour downscaled to max_width so the
    vision payload stays small.
    """
    scale = _downscale_factor(width, max_width)
    out_w, out_h = width // scale, height // scale
    stride = width * 4
    raw = bytearray()
    for oy in range(out_h):
        sy = oy * scale
        row = sy if top_down else (height - 1 - sy)
        base = row * stride
        raw.append(0)                       # PNG filter: none
        for ox in range(out_w):
            i = base + (ox * scale) * 4
            raw += bytes((bgra[i + 2], bgra[i + 1], bgra[i]))

    def chunk(tag, data):
        c = struct.pack(">I", len(data)) + tag + data
        return c + struct.pack(">I", zlib.crc32(tag + data) & 0xffffffff)

    ihdr = struct.pack(">IIBBBBB", out_w, out_h, 8, 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", zlib.compress(bytes(raw), 6))
            + chunk(b"IEND", b""))


_OPEN_ALIASES = {
    "chrome": "chrome", "google chrome": "chrome",
    "gmail": "https://mail.google.com",
    "youtube": "https://www.youtube.com",
    "facebook": "https://www.facebook.com",
    "google": "https://www.google.com",
    "whatsapp": "https://web.whatsapp.com",
    "notepad": "notepad", "calculator": "calc", "calc": "calc",
    "explorer": "explorer", "file explorer": "explorer",
    "vscode": "code", "vs code": "code",
}


def resolve_open_target(target):
    t = (target or "").strip()
    low = t.lower()
    if low in _OPEN_ALIASES:
        return _OPEN_ALIASES[low]
    if re.match(r"^https?://", low):
        return t
    if re.match(r"^[\w-]+(\.[\w-]+)+(/\S*)?$", t):   # bare domain
        return "https://" + t
    return t


class WindowsExecutor:
    """Mouse/keyboard via ctypes SendInput; screenshot via GDI with a
    PowerShell fallback. Windows-only; import-safe elsewhere."""
    kind = "windows"

    def __init__(self):
        if os.name != "nt":
            raise ExecutorError("WindowsExecutor শুধু Windows-এ")
        import ctypes
        self._ct = ctypes
        self._user32 = ctypes.windll.user32
        self._gdi32 = ctypes.windll.gdi32
        self._coord_scale = 1   # screenshot px -> real screen px
        # DPI-aware so coordinates match the screenshot pixels.
        try:
            self._user32.SetProcessDPIAware()
        except Exception:
            pass

    def available(self):
        return True

    # -- screenshot ----------------------------------------------------
    def screenshot(self):
        try:
            return self._screenshot_gdi()
        except Exception:
            return self._screenshot_powershell()

    def _screenshot_gdi(self):
        ct, user32, gdi32 = self._ct, self._user32, self._gdi32
        width = user32.GetSystemMetrics(0)      # SM_CXSCREEN
        height = user32.GetSystemMetrics(1)     # SM_CYSCREEN
        if width <= 0 or height <= 0:
            raise ExecutorError("স্ক্রিনের মাপ পাওয়া যায়নি")
        hdc = user32.GetDC(0)
        mem_dc = gdi32.CreateCompatibleDC(hdc)
        bmp = gdi32.CreateCompatibleBitmap(hdc, width, height)
        old = gdi32.SelectObject(mem_dc, bmp)
        try:
            if not gdi32.BitBlt(mem_dc, 0, 0, width, height, hdc,
                                0, 0, 0x00CC0020):   # SRCCOPY
                raise ExecutorError("BitBlt ব্যর্থ")

            class BITMAPINFOHEADER(ct.Structure):
                _fields_ = [("biSize", ct.c_uint32),
                            ("biWidth", ct.c_int32),
                            ("biHeight", ct.c_int32),
                            ("biPlanes", ct.c_uint16),
                            ("biBitCount", ct.c_uint16),
                            ("biCompression", ct.c_uint32),
                            ("biSizeImage", ct.c_uint32),
                            ("biXPelsPerMeter", ct.c_int32),
                            ("biYPelsPerMeter", ct.c_int32),
                            ("biClrUsed", ct.c_uint32),
                            ("biClrImportant", ct.c_uint32)]

            hdr = BITMAPINFOHEADER()
            hdr.biSize = ct.sizeof(BITMAPINFOHEADER)
            hdr.biWidth, hdr.biHeight = width, height   # bottom-up
            hdr.biPlanes, hdr.biBitCount = 1, 32
            buf = ct.create_string_buffer(width * height * 4)
            lines = gdi32.GetDIBits(mem_dc, bmp, 0, height, buf,
                                    ct.byref(hdr), 0)  # DIB_RGB_COLORS
            if lines != height:
                raise ExecutorError("GetDIBits ব্যর্থ")
            png = _bgra_to_png(width, height, buf.raw, top_down=False)
            # The model sees the downscaled image and answers in its
            # pixels; clicks are scaled back up in execute().
            self._coord_scale = _downscale_factor(width)
            return (png, "image/png", width // self._coord_scale,
                    height // self._coord_scale)
        finally:
            gdi32.SelectObject(mem_dc, old)
            gdi32.DeleteObject(bmp)
            gdi32.DeleteDC(mem_dc)
            user32.ReleaseDC(0, hdc)

    def _screenshot_powershell(self):
        ps = (
            "Add-Type -AssemblyName System.Windows.Forms,System.Drawing; "
            "$b = [System.Windows.Forms.Screen]::PrimaryScreen.Bounds; "
            "$bmp = New-Object System.Drawing.Bitmap $b.Width, $b.Height; "
            "$g = [System.Drawing.Graphics]::FromImage($bmp); "
            "$g.CopyFromScreen($b.Location, [System.Drawing.Point]::Empty, "
            "$b.Size); "
            "$ms = New-Object System.IO.MemoryStream; "
            "$bmp.Save($ms, [System.Drawing.Imaging.ImageFormat]::Png); "
            "[Console]::Out.Write([Convert]::ToBase64String($ms.ToArray())"
            " + '|' + $b.Width + 'x' + $b.Height)"
        )
        p = subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                           capture_output=True, text=True, timeout=30)
        if p.returncode != 0 or "|" not in p.stdout:
            raise ExecutorError("স্ক্রিনশট নেওয়া যায়নি")
        b64, dims = p.stdout.strip().rsplit("|", 1)
        w, h = dims.split("x")
        self._coord_scale = 1   # fallback PNG is full-size
        return base64.b64decode(b64), "image/png", int(w), int(h)

    # -- input ---------------------------------------------------------
    def _send(self, inputs):
        ct = self._ct

        class MOUSEINPUT(ct.Structure):
            _fields_ = [("dx", ct.c_long), ("dy", ct.c_long),
                        ("mouseData", ct.c_ulong), ("dwFlags", ct.c_ulong),
                        ("time", ct.c_ulong), ("dwExtraInfo", ct.c_void_p)]

        class KEYBDINPUT(ct.Structure):
            _fields_ = [("wVk", ct.c_ushort), ("wScan", ct.c_ushort),
                        ("dwFlags", ct.c_ulong), ("time", ct.c_ulong),
                        ("dwExtraInfo", ct.c_void_p)]

        class INPUT(ct.Structure):
            class _U(ct.Union):
                _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT)]
            _anonymous_ = ("u",)
            _fields_ = [("type", ct.c_ulong), ("u", _U)]

        arr = (INPUT * len(inputs))()
        for i, (kind, data) in enumerate(inputs):
            arr[i].type = kind                  # 0 mouse, 1 keyboard
            if kind == 0:
                arr[i].mi = MOUSEINPUT(*data)
            else:
                arr[i].ki = KEYBDINPUT(*data)
        sent = self._user32.SendInput(len(inputs), arr, ct.sizeof(INPUT))
        if sent != len(inputs):
            raise ExecutorError("SendInput ব্যর্থ (%d/%d)" % (sent,
                                                             len(inputs)))

    def _mouse(self, flags, data=0):
        self._send([(0, (0, 0, data, flags, 0, None))])

    def _key(self, vk, up=False, scan=0, unicode=False):
        flags = 0x0002 if up else 0             # KEYEVENTF_KEYUP
        if unicode:
            flags |= 0x0004                     # KEYEVENTF_UNICODE
        self._send([(1, (vk, scan, flags, 0, None))])

    def execute(self, action):
        kind = action.get("action")
        if kind == "click":
            if "x" in action:
                self._user32.SetCursorPos(
                    int(action["x"]) * self._coord_scale,
                    int(action["y"]) * self._coord_scale)
                time.sleep(0.05)
            self._mouse(0x0002)                 # LEFTDOWN
            self._mouse(0x0004)                 # LEFTUP
            return "clicked"
        if kind == "scroll":
            delta = 120 * int(action.get("amount") or 3)
            if action.get("direction") == "down":
                delta = -delta
            self._mouse(0x0800, delta & 0xFFFFFFFF)   # WHEEL
            return "scrolled"
        if kind == "type":
            for ch in action.get("text") or "":
                if ch == "\n":
                    self._key(0x0D); self._key(0x0D, up=True)
                else:
                    self._key(0, scan=ord(ch), unicode=True)
                    self._key(0, up=True, scan=ord(ch), unicode=True)
                time.sleep(0.01)
            return "typed"
        if kind == "press":
            vks = [_vk_for(k) for k in
                   (action.get("keys") or "").split("+") if k]
            if not vks or any(v is None for v in vks):
                raise ExecutorError("অজানা key: %s" % action.get("keys"))
            for vk in vks:
                self._key(vk)
            for vk in reversed(vks):
                self._key(vk, up=True)
            return "pressed"
        if kind == "open":
            target = resolve_open_target(action.get("target"))
            if re.match(r"^https?://", target):
                webbrowser.open(target)
            else:
                os.startfile(target)            # noqa: S606 (Windows)
            return "opened %s" % target
        if kind == "wait":
            time.sleep(min(float(action.get("seconds") or 0), MAX_WAIT))
            return "waited"
        if kind in ("done", "stop"):
            return kind
        raise ExecutorError("অজানা অ্যাকশন: %s" % kind)


_VK = {
    "enter": 0x0D, "return": 0x0D, "esc": 0x1B, "escape": 0x1B,
    "tab": 0x09, "space": 0x20, "backspace": 0x08, "delete": 0x2E,
    "del": 0x2E, "insert": 0x2D, "home": 0x24, "end": 0x23,
    "pageup": 0x21, "pagedown": 0x22, "up": 0x26, "down": 0x28,
    "left": 0x25, "right": 0x27, "ctrl": 0x11, "control": 0x11,
    "alt": 0x12, "shift": 0x10, "win": 0x5B, "meta": 0x5B,
    "capslock": 0x14, "-": 0xBD, "=": 0xBB, ",": 0xBC, ".": 0xBE,
    "/": 0xBF, ";": 0xBA, "'": 0xDE, "[": 0xDB, "]": 0xDD, "\\": 0xDC,
    "`": 0xC0,
}


def _vk_for(key):
    k = (key or "").strip().lower()
    if k in _VK:
        return _VK[k]
    if len(k) == 1 and k.isalnum():
        return ord(k.upper())
    m = re.match(r"^f(\d{1,2})$", k)
    if m and 1 <= int(m.group(1)) <= 12:
        return 0x70 + int(m.group(1)) - 1
    return None


def make_executor():
    """Pick the executor for this machine (env override for tests)."""
    forced = (os.environ.get("KAMLA_SCREEN_EXECUTOR") or "").strip().lower()
    if forced == "fake":
        return FakeExecutor()
    if forced == "unavailable":
        return UnavailableExecutor()
    if os.name == "nt":
        try:
            return WindowsExecutor()
        except Exception:
            return UnavailableExecutor()
    return UnavailableExecutor()


# ------------------------------------------------------------- the agent
_PLANNER_SYSTEM = """You control the user's Windows PC screen from a screenshot.
Reply with actions ONLY, one per line, using exactly this grammar:
click x y
type <text>
press <keys>            (e.g. press enter, press ctrl+l)
scroll up <amount>      (or: scroll down <amount>)
open <target>           (app name or URL)
wait <seconds>
done <message>
Coordinates are screenshot pixels. Never type passwords, OTPs or payment
details, never delete anything, never press send/submit on the user's
behalf — if the task needs that, reply: done <explain in Bengali>.
No explanation, no markdown, actions only."""


class ScreenAgent:
    def __init__(self, executor=None, brain=None, audit=None,
                 vision_model=None, vision_provider=None):
        self.executor = executor if executor is not None else make_executor()
        self.brain = brain if brain is not None else RouterBrain()
        if audit is None:
            audit = AuditLog()
        self._audit = audit.log if hasattr(audit, "log") else audit
        self.vision_model = (vision_model
                             or os.environ.get("KAMLA_VISION_MODEL") or "")
        self.vision_provider = (
            vision_provider
            or os.environ.get("KAMLA_VISION_PROVIDER") or "") or None
        self._lock = threading.Lock()
        self._pending = None        # approval awaiting a decision
        self._stop = threading.Event()

    # -- status ---------------------------------------------------------
    def vision_configured(self):
        return bool(self.vision_model and self.brain.configured())

    def status(self):
        return {
            "ok": True,
            "available": bool(self.executor.available()),
            "platform": platform.system().lower() or os.name,
            "executor": self.executor.kind,
            "vision": "configured" if self.vision_configured() else "missing",
        }

    # -- helpers --------------------------------------------------------
    def _log(self, event, **fields):
        try:
            self._audit(event, **fields)
        except Exception:
            pass

    @staticmethod
    def _with_level(action):
        level, reason = safety_gate(action)
        out = dict(action)
        out["level"] = level
        if reason and level == "blocked":
            out["reason"] = reason
        return out

    def _execute(self, action, executed, user_id=None):
        result = self.executor.execute(action)
        rec = dict(action)
        rec["result"] = result
        executed.append(rec)
        self._log("screen.executed", user=user_id,
                  action=describe_action(action), result=str(result)[:200])
        return rec

    def _new_approval(self, action, context, user_id):
        approval = {
            "id": secrets.token_hex(6),
            "summary": describe_action(action),
            "action": action,
            "context": context,
            "user_id": user_id,
            "ts": time.time(),
        }
        with self._lock:
            self._pending = approval
        self._log("screen.approval_requested", user=user_id,
                  approval=approval["id"], action=approval["summary"])
        return {"id": approval["id"], "summary": approval["summary"]}

    # -- command --------------------------------------------------------
    def command(self, text, mode="dry-run", user_id=None):
        text = (text or "").strip()
        mode = "live" if mode == "live" else "dry-run"
        if not text:
            return {"ok": False, "message": "খালি কমান্ড", "plan": [],
                    "executed": [], "approval": None}
        self._stop.clear()
        self._log("screen.command", user=user_id, mode=mode,
                  text=text[:300])

        instant = parse_instant(text)
        if instant is not None and instant["action"] == "stop":
            self.stop(user_id=user_id)
            return {"ok": True, "message": "থামানো হয়েছে",
                    "plan": [self._with_level(instant)], "executed": [],
                    "approval": None}
        if instant is not None:
            return self._run_actions([instant], mode, user_id,
                                     context=None, instant=True)
        return self._run_planner(text, mode, user_id, steps_used=0,
                                 plan=[], executed=[])

    def _run_actions(self, actions, mode, user_id, context, instant=False):
        """Gate + (maybe) execute a fixed list of actions."""
        plan, executed = [], []
        for action in actions:
            if self._stop.is_set():
                self._log("screen.stopped", user=user_id)
                return {"ok": True, "message": "থামানো হয়েছে",
                        "plan": plan, "executed": executed,
                        "approval": None}
            level, reason = safety_gate(action)
            plan.append(self._with_level(action))
            self._log("screen.gate", user=user_id,
                      action=describe_action(action), level=level,
                      reason=reason)
            if level == "blocked":
                self._log("screen.blocked", user=user_id,
                          action=describe_action(action), reason=reason)
                return {"ok": False,
                        "message": "ব্লক করা হয়েছে: %s" % reason,
                        "plan": plan, "executed": executed,
                        "approval": None}
            if mode == "dry-run":
                continue
            if level == "yellow":
                approval = self._new_approval(action, context, user_id)
                return {"ok": True,
                        "message": "অনুমতি লাগবে: %s"
                                   % describe_action(action),
                        "plan": plan, "executed": executed,
                        "approval": approval}
            try:
                self._execute(action, executed, user_id)
            except ExecutorError as e:
                return {"ok": False, "message": str(e), "plan": plan,
                        "executed": executed, "approval": None}
        if mode == "dry-run":
            msg = "dry-run: কিছুই চালানো হয়নি, শুধু প্ল্যান"
        elif executed:
            msg = "হয়ে গেছে: %s" % describe_action(executed[-1])
        else:
            msg = "কিছু করার ছিল না"
        return {"ok": True, "message": msg, "plan": plan,
                "executed": executed, "approval": None}

    # -- planner --------------------------------------------------------
    def _planner_once(self, text, dry_run, history, user_id):
        """One screenshot + one model call. Returns (actions, size)."""
        shot = None
        width = height = None
        if self.executor.available():
            try:
                shot, mime, width, height = self.executor.screenshot()
            except ExecutorError as e:
                if not dry_run:
                    raise
                self._log("screen.screenshot_failed", user=user_id,
                          error=str(e))
        elif not dry_run:
            raise ExecutorError("এই প্ল্যাটফর্মে স্ক্রিন চালানো যায় না "
                                "(Windows লাগবে)")

        if dry_run:
            ask = ("Give the full plan for this task, at most %d lines."
                   % MAX_STEPS)
        else:
            ask = "Give ONLY the single next action (one line)."
        prompt = "Task: %s\n%s" % (text, ask)
        if width:
            prompt += "\nScreenshot size: %dx%d pixels." % (width, height)
        else:
            prompt += ("\nNo screenshot is available on this platform; "
                       "plan from the task text alone and avoid click "
                       "coordinates you cannot know.")
        if history:
            prompt += "\nAlready done: %s" % "; ".join(
                describe_action(a) for a in history)

        content = [{"type": "text", "text": prompt}]
        if shot:
            content.append({
                "type": "image_url",
                "image_url": {"url": "data:%s;base64,%s" % (
                    mime, base64.b64encode(shot).decode())},
            })
        messages = [{"role": "system", "content": _PLANNER_SYSTEM},
                    {"role": "user", "content": content}]
        msg = self.brain.chat(messages, tools=None, heavy=True,
                              model_override=self.vision_model,
                              provider=self.vision_provider)
        reply = msg.get("content") or ""
        actions, invalid = parse_plan_lines(reply)
        for line in invalid:
            self._log("screen.plan_invalid_line", user=user_id,
                      line=line[:200])
        return actions

    def _run_planner(self, text, mode, user_id, steps_used, plan,
                     executed):
        if not self.vision_configured():
            self._log("screen.vision_missing", user=user_id)
            return {"ok": False,
                    "message": ("vision model সেটআপ নেই — kamla.env-তে "
                                "KAMLA_VISION_MODEL আর provider-এর key "
                                "বসালে এই কমান্ডটা চলবে। instant কমান্ড "
                                "(scroll/click/type/press/open/stop) "
                                "এখনই চলবে।"),
                    "plan": plan, "executed": executed, "approval": None}
        dry_run = mode == "dry-run"
        while steps_used < MAX_STEPS:
            if self._stop.is_set():
                self._log("screen.stopped", user=user_id)
                return {"ok": True, "message": "থামানো হয়েছে",
                        "plan": plan, "executed": executed,
                        "approval": None}
            try:
                actions = self._planner_once(text, dry_run, executed,
                                             user_id)
            except (BrainError, ExecutorError) as e:
                self._log("screen.planner_error", user=user_id,
                          error=str(e)[:300])
                return {"ok": False, "message": str(e), "plan": plan,
                        "executed": executed, "approval": None}
            if not actions:
                return {"ok": False,
                        "message": "মডেল বোধগম্য কোনো অ্যাকশন দেয়নি",
                        "plan": plan, "executed": executed,
                        "approval": None}

            if dry_run:
                for action in actions:
                    level, reason = safety_gate(action)
                    plan.append(self._with_level(action))
                    self._log("screen.gate", user=user_id,
                              action=describe_action(action), level=level,
                              reason=reason)
                note = ""
                if not self.executor.available():
                    note = (" (এই প্ল্যাটফর্মে executor নেই — Windows PC-তে "
                            "live চলবে)")
                return {"ok": True,
                        "message": "dry-run প্ল্যান তৈরি%s" % note,
                        "plan": plan, "executed": executed,
                        "approval": None}

            # live: one action per screenshot, then look again
            action = actions[0]
            steps_used += 1
            level, reason = safety_gate(action)
            plan.append(self._with_level(action))
            self._log("screen.gate", user=user_id,
                      action=describe_action(action), level=level,
                      reason=reason)
            if level == "blocked":
                self._log("screen.blocked", user=user_id,
                          action=describe_action(action), reason=reason)
                return {"ok": False,
                        "message": "ব্লক করা হয়েছে: %s" % reason,
                        "plan": plan, "executed": executed,
                        "approval": None}
            if action["action"] == "done":
                return {"ok": True,
                        "message": action.get("message") or "হয়ে গেছে",
                        "plan": plan, "executed": executed,
                        "approval": None}
            if level == "yellow":
                context = {"kind": "planner", "text": text,
                           "steps_used": steps_used, "plan": plan,
                           "executed": executed}
                approval = self._new_approval(action, context, user_id)
                return {"ok": True,
                        "message": "অনুমতি লাগবে: %s"
                                   % describe_action(action),
                        "plan": plan, "executed": executed,
                        "approval": approval}
            try:
                self._execute(action, executed, user_id)
            except ExecutorError as e:
                return {"ok": False, "message": str(e), "plan": plan,
                        "executed": executed, "approval": None}
        return {"ok": True,
                "message": "সর্বোচ্চ %d ধাপ হয়ে গেছে — থামছি" % MAX_STEPS,
                "plan": plan, "executed": executed, "approval": None}

    # -- approve / stop ---------------------------------------------------
    def approve(self, approval_id, decision, user_id=None):
        with self._lock:
            pending = self._pending
            if pending and pending["id"] == approval_id:
                self._pending = None
            else:
                pending = None
        if pending is None:
            return {"ok": False, "message": "এই approval আর নেই "
                                            "(মেয়াদ শেষ বা বাতিল)",
                    "executed": [], "approval": None, "plan": []}
        if time.time() - pending["ts"] > APPROVAL_TTL:
            self._log("screen.approval_expired", user=user_id,
                      approval=approval_id)
            return {"ok": False, "message": "approval-এর মেয়াদ শেষ",
                    "executed": [], "approval": None, "plan": []}
        action = pending["action"]
        if decision != "allow":
            self._log("screen.approval_denied", user=user_id,
                      approval=approval_id,
                      action=describe_action(action))
            return {"ok": True, "message": "বাতিল করা হয়েছে: %s"
                                           % describe_action(action),
                    "executed": [], "approval": None, "plan": []}
        self._log("screen.approval_allowed", user=user_id,
                  approval=approval_id, action=describe_action(action))
        # Re-check the gate at execution time (defense in depth).
        level, reason = safety_gate(action)
        if level == "blocked":
            self._log("screen.blocked", user=user_id,
                      action=describe_action(action), reason=reason)
            return {"ok": False, "message": "ব্লক করা হয়েছে: %s" % reason,
                    "executed": [], "approval": None, "plan": []}
        executed = []
        try:
            self._execute(action, executed, user_id)
        except ExecutorError as e:
            return {"ok": False, "message": str(e), "executed": executed,
                    "approval": None, "plan": []}

        context = pending.get("context")
        if context and context.get("kind") == "planner":
            plan = context["plan"]
            all_executed = context["executed"] + executed
            # _run_planner appends to all_executed in place.
            return self._run_planner(context["text"], "live", user_id,
                                     context["steps_used"], plan,
                                     all_executed)
        return {"ok": True, "message": "হয়ে গেছে: %s"
                                       % describe_action(action),
                "executed": executed, "approval": None,
                "plan": [self._with_level(action)]}

    def stop(self, user_id=None):
        self._stop.set()
        with self._lock:
            had = self._pending is not None
            self._pending = None
        self._log("screen.stop", user=user_id, cancelled_approval=had)
        return {"ok": True}
