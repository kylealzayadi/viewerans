"""
ViewerAnswer — Select a screen region, monitor it, and get Claude answers
for whatever appears.

Cross-platform (macOS / Windows / Linux). The screen-capture geometry is kept
in Tk *logical* coordinates everywhere; only the mss grab converts to physical
pixels via the detected display scale factor (2.0 on a Retina Mac, 1.0
otherwise), so region selection and capture line up on HiDPI displays.
"""

import sys
import os
import json
import ctypes
import tkinter as tk
from tkinter import ttk, scrolledtext
import mss
from PIL import Image, ImageTk
import numpy as np
import subprocess
import tempfile
import shutil
import threading
import time
import urllib.request
import urllib.parse
import urllib.error

# Per-monitor DPI awareness on Windows so Tk reports physical pixels there.
# On macOS/Linux `ctypes.windll` doesn't exist — the except swallows it.
try:
    ctypes.windll.shcore.SetProcessDpiAwareness(1)
except Exception:
    pass


CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "telegram_config.json")


def load_telegram_config():
    """Bot token + chat id, from env vars first then the local config file.

    Env vars TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID win if set; otherwise fall
    back to telegram_config.json sitting next to this script (gitignored).
    """
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        try:
            with open(CONFIG_PATH) as f:
                data = json.load(f)
            token = token or data.get("bot_token")
            chat_id = chat_id or data.get("chat_id")
        except Exception:
            pass
    return token, (str(chat_id) if chat_id else None)


def save_chat_id(chat_id):
    """Persist a discovered chat id back into the local config file."""
    try:
        data = {}
        try:
            with open(CONFIG_PATH) as f:
                data = json.load(f)
        except Exception:
            pass
        data["chat_id"] = str(chat_id)
        with open(CONFIG_PATH, "w") as f:
            json.dump(data, f, indent=2)
    except Exception:
        pass


def load_board_ip():
    """IP of the Arduino Uno R4 WiFi board, if one is configured.

    Env var VIEWER_BOARD_IP wins; otherwise the "board_ip" field in the local
    config file. Returns None when no board is set up — in that case the
    matrix-send below is skipped and the app runs exactly as before.
    """
    ip = os.environ.get("VIEWER_BOARD_IP")
    if not ip:
        try:
            with open(CONFIG_PATH) as f:
                ip = json.load(f).get("board_ip")
        except Exception:
            pass
    return (ip.strip() if ip else None) or None


class TelegramNotifier:
    """Minimal Telegram Bot API client over stdlib urllib (no extra deps).

    If no chat id is known yet, `discover_chat_id` polls getUpdates until the
    user sends any message to the bot, then captures and saves that chat id.
    """

    API = "https://api.telegram.org/bot{token}/{method}"

    def __init__(self, token, chat_id=None):
        self.token = token
        self.chat_id = chat_id

    def _call(self, method, params, timeout=15):
        url = self.API.format(token=self.token, method=method)
        data = urllib.parse.urlencode(params).encode()
        req = urllib.request.Request(url, data=data)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode())

    def send(self, text):
        if not self.token or not self.chat_id:
            return False
        try:
            self._call("sendMessage", {"chat_id": self.chat_id, "text": text})
            return True
        except Exception:
            return False

    def discover_chat_id(self, should_continue):
        """Long-poll getUpdates for the first incoming message; save its chat id.

        Runs until a chat id is found or `should_continue()` returns False.
        """
        offset = None
        while should_continue():
            params = {"timeout": 20}
            if offset is not None:
                params["offset"] = offset
            try:
                res = self._call("getUpdates", params, timeout=30)
            except Exception:
                time.sleep(3)
                continue
            for upd in res.get("result", []):
                offset = upd["update_id"] + 1
                msg = upd.get("message") or upd.get("channel_post") or {}
                chat = msg.get("chat") or {}
                cid = chat.get("id")
                if cid is not None:
                    self.chat_id = str(cid)
                    save_chat_id(self.chat_id)
                    return self.chat_id
        return None

    def poll_updates(self, handler, should_continue):
        """Long-poll getUpdates for the app's lifetime, dispatching each message.

        Captures/saves the chat id from the first message seen (so linking
        still works), then calls handler(text, chat_id) for every message —
        this is what makes bot commands like /start work even after linking.
        Runs until should_continue() returns False.
        """
        offset = None
        while should_continue():
            params = {"timeout": 20}
            if offset is not None:
                params["offset"] = offset
            try:
                res = self._call("getUpdates", params, timeout=30)
            except Exception:
                time.sleep(3)
                continue
            for upd in res.get("result", []):
                offset = upd["update_id"] + 1
                msg = upd.get("message") or upd.get("channel_post") or {}
                chat = msg.get("chat") or {}
                cid = chat.get("id")
                newly_linked = False
                if cid is not None and not self.chat_id:
                    self.chat_id = str(cid)
                    save_chat_id(self.chat_id)
                    newly_linked = True
                try:
                    handler((msg.get("text") or "").strip(),
                            str(cid) if cid is not None else None,
                            newly_linked)
                except Exception:
                    pass


def _truncate_words(text, n):
    """First `n` words of `text`, with an ellipsis if it was longer."""
    words = (text or "").strip().split()
    if not words:
        return ""
    if len(words) <= n:
        return " ".join(words)
    return " ".join(words[:n]) + "..."


def _letter_from_position(sections):
    """Derive the answer LETTER from the grid position the model reported.

    The model gives COLS (columns the options are laid out in) plus the ROW
    and COL of the correct option (1-based, from top-left). We compute the
    reading-order index (across each row, then down) ourselves so the letter
    is ALWAYS right — the model never has to do the error-prone
    position->letter mapping in its head. Returns "" if there's no usable
    position (e.g. an open-ended, optionless question).
    """
    def as_int(key):
        v = sections.get(key, "").strip().rstrip(".").upper()
        if not v or v == "NONE":
            return None
        digits = "".join(ch for ch in v if ch.isdigit())
        return int(digits) if digits else None

    row, col = as_int("ROW"), as_int("COL")
    if not row or not col:
        return ""
    cols = as_int("COLS") or 1
    if cols < 1:
        cols = 1
    idx = (row - 1) * cols + (col - 1)
    if idx < 0 or idx > 25:
        return ""
    return chr(ord("A") + idx)


def parse_response(text):
    """Split Claude's labelled reply into a dict keyed by section name.

    Recognises NUMBER / QUESTION / ANSWER / CHOICE / REASONING plus the grid
    position fields COLS / ROW / COL, from which the answer LETTER is derived
    deterministically (see _letter_from_position). The raw position fields are
    dropped from the result so only the finished LETTER surfaces.
    """
    keys = ("NUMBER:", "QUESTION:", "ANSWER:", "LETTER:", "CHOICE:",
            "REASONING:", "COLS:", "ROW:", "COL:")
    sections = {}
    current = None
    for line in text.split("\n"):
        matched = False
        for key in keys:
            if line.upper().startswith(key):
                current = key[:-1]
                sections[current] = line[len(key):].strip()
                matched = True
                break
        if not matched and current is not None:
            sections[current] += "\n" + line
    sections = {k: v.strip() for k, v in sections.items()}

    # Compute LETTER from the reported grid position, then hide the raw
    # position fields so they don't clutter the GUI/Telegram output.
    letter = _letter_from_position(sections)
    if letter:
        sections["LETTER"] = letter
    for k in ("COLS", "ROW", "COL"):
        sections.pop(k, None)
    return sections


def matrix_payload(text, n=None):
    """Shortest useful string to show on the R4's 12x8 LED matrix.

    Rule (matches the physical display: ~2 characters fit statically):
      * If there's a letter answer, prefer "<number><letter>" (e.g. "4A") but
        only when the whole thing is <= 2 chars, i.e. a single-digit number.
        Otherwise fall back to just the letter (e.g. "A").
      * If there's no letter (open-ended question), return the short answer
        text, which the board scrolls across.
    Returns "" when there's nothing worth showing.
    """
    parsed = parse_response(text)
    letter = parsed.get("LETTER", "").strip().rstrip(".").upper()
    if letter and letter != "NONE":
        onscreen = parsed.get("NUMBER", "").strip().rstrip(".")
        raw_num = onscreen if (onscreen and onscreen.upper() != "NONE") \
            else (str(n) if n is not None else "")
        num = "".join(ch for ch in raw_num if ch.isdigit())
        # Letter takes priority and comes first; append the LAST digit of the
        # question number so the whole thing is always 2 chars and fits
        # statically (e.g. 4 -> "A4", 23 -> "A3"). No number -> just the letter.
        return letter + (num[-1] if num else "")
    # No multiple-choice letter — scroll the short answer instead of blanking.
    return _truncate_words(parsed.get("CHOICE", "")
                           or parsed.get("ANSWER", ""), 3)


def virtual_screen_bounds(scale=1.0):
    """Bounding box of all monitors, in Tk logical coordinates."""
    try:
        with mss.MSS() as sct:
            mon = sct.monitors[0]  # index 0 = union of every monitor (physical px)
        return (
            int(mon["left"] / scale),
            int(mon["top"] / scale),
            int(mon["width"] / scale),
            int(mon["height"] / scale),
        )
    except Exception:
        return (0, 0, 1920, 1080)


class RegionSelector:

    def __init__(self, parent, callback, scale=1.0):
        self.callback = callback
        self.start_x = 0
        self.start_y = 0
        self.rect_id = None

        self.win = tk.Toplevel(parent)
        self.win.overrideredirect(True)
        self.win.attributes("-alpha", 0.25)
        self.win.attributes("-topmost", True)
        self.win.configure(bg="black")

        vs_x, vs_y, vs_w, vs_h = virtual_screen_bounds(scale)
        self.win.geometry(f"{vs_w}x{vs_h}+{vs_x}+{vs_y}")

        self.canvas = tk.Canvas(
            self.win, bg="black", highlightthickness=0, cursor="cross"
        )
        self.canvas.pack(fill="both", expand=True)
        self.canvas.create_text(
            vs_w // 2, 40,
            text="Drag to select the region to monitor  —  Escape to cancel",
            fill="white", font=("Helvetica", 14),
        )

        self.canvas.bind("<ButtonPress-1>", self._press)
        self.canvas.bind("<B1-Motion>", self._drag)
        self.canvas.bind("<ButtonRelease-1>", self._release)
        self.win.bind("<Escape>", lambda e: self._cancel())
        self.win.lift()
        self.win.focus_force()

    def _press(self, e):
        self.start_x, self.start_y = e.x, e.y
        if self.rect_id:
            self.canvas.delete(self.rect_id)
        self.rect_id = self.canvas.create_rectangle(
            e.x, e.y, e.x, e.y, outline="#00ff00", width=2
        )

    def _drag(self, e):
        if self.rect_id:
            self.canvas.coords(self.rect_id, self.start_x, self.start_y, e.x, e.y)

    def _release(self, e):
        rx = self.win.winfo_rootx()
        ry = self.win.winfo_rooty()
        x1 = rx + min(self.start_x, e.x)
        y1 = ry + min(self.start_y, e.y)
        x2 = rx + max(self.start_x, e.x)
        y2 = ry + max(self.start_y, e.y)
        self.win.destroy()
        if (x2 - x1) > 10 and (y2 - y1) > 10:
            self.callback((x1, y1, x2, y2))
        else:
            self.callback(None)

    def _cancel(self):
        self.win.destroy()
        self.callback(None)


class RegionOverlay:
    """Draggable + resizable on-screen border showing the monitored region.

    Built from four thin edge strips plus four corner handles (each its own
    borderless top-most window). The centre is empty, so clicks on the
    monitored content pass straight through — the cross-platform stand-in for
    Windows' `-transparentcolor` hollow window.
    """

    BORDER = 4
    HANDLE = 14
    COLOR = "#00ff00"
    MIN_SIZE = 40

    _CURSORS = {
        "top": "fleur", "bottom": "fleur", "left": "fleur", "right": "fleur",
        "nw": "top_left_corner", "ne": "top_right_corner",
        "sw": "bottom_left_corner", "se": "bottom_right_corner",
    }

    def __init__(self, parent, region, on_move=None):
        self.on_move = on_move
        self.parent = parent
        self.region = tuple(region)
        self._action = None
        self._start_root = (0, 0)
        self._orig_region = self.region

        self.wins = {}
        for name in ("top", "bottom", "left", "right", "nw", "ne", "sw", "se"):
            w = tk.Toplevel(parent)
            w.overrideredirect(True)
            w.attributes("-topmost", True)
            w.configure(bg=self.COLOR, cursor=self._CURSORS[name])
            action = "move" if name in ("top", "bottom", "left", "right") else name
            w.bind("<ButtonPress-1>", lambda e, a=action: self._press(e, a))
            w.bind("<B1-Motion>", self._motion)
            w.bind("<ButtonRelease-1>", self._release)
            self.wins[name] = w

        self._place(self.region)

    def _place(self, region):
        x1, y1, x2, y2 = region
        self.region = (x1, y1, x2, y2)
        b, hn = self.BORDER, self.HANDLE
        w, h = x2 - x1, y2 - y1

        geo = {
            "top":    (w + 2 * b, b, x1 - b, y1 - b),
            "bottom": (w + 2 * b, b, x1 - b, y2),
            "left":   (b, h, x1 - b, y1),
            "right":  (b, h, x2, y1),
        }
        corners = {"nw": (x1, y1), "ne": (x2, y1), "sw": (x1, y2), "se": (x2, y2)}
        for name, (cx, cy) in corners.items():
            geo[name] = (hn, hn, cx - hn // 2, cy - hn // 2)

        for name, (gw, gh, gx, gy) in geo.items():
            self.wins[name].geometry(f"{max(1, gw)}x{max(1, gh)}+{gx}+{gy}")

    def get_region(self):
        return self.region

    def _press(self, e, action):
        self._action = action
        self._start_root = (e.x_root, e.y_root)
        self._orig_region = self.region

    def _motion(self, e):
        if self._action is None:
            return
        dx = e.x_root - self._start_root[0]
        dy = e.y_root - self._start_root[1]
        x1, y1, x2, y2 = self._orig_region

        a = self._action
        if a == "move":
            x1 += dx; y1 += dy; x2 += dx; y2 += dy
        else:
            if "w" in a:
                x1 += dx
            if "e" in a:
                x2 += dx
            if "n" in a:
                y1 += dy
            if "s" in a:
                y2 += dy

        if (x2 - x1) < self.MIN_SIZE or (y2 - y1) < self.MIN_SIZE:
            return
        self._place((x1, y1, x2, y2))

    def _release(self, e):
        self._action = None
        if self.on_move:
            self.on_move(self.get_region())

    def hide(self):
        for w in self.wins.values():
            try:
                w.withdraw()
            except Exception:
                pass

    def show(self):
        for w in self.wins.values():
            try:
                w.deiconify()
            except Exception:
                pass

    def destroy(self):
        for w in self.wins.values():
            try:
                w.destroy()
            except Exception:
                pass
        self.wins = {}


class ScreenMonitor:

    SETTLE_TIME = 1.5
    FORCE_TIMEOUT = 8.0   # if the screen never stops moving, answer anyway

    def __init__(self, region, on_change, on_status=None, interval=1.0,
                 threshold=20.0, scale=1.0, busy_check=None, turbo=False):
        self.region = region
        self.on_change = on_change
        self.on_status = on_status
        self.interval = interval
        self.threshold = threshold
        self.scale = scale
        self.running = False
        self.baseline = None
        # Turbo: don't wait for the screen to stand still. The first frame that
        # differs from the baseline is answered immediately. Live-switchable —
        # the settle loop below bails out the moment this flips on.
        self.turbo = turbo
        # Returns True while the app is busy answering; the loop stands still
        # then so a question that appears mid-answer isn't silently adopted as
        # the new baseline (and thus never answered).
        self.busy_check = busy_check

    def capture(self):
        # Region is in Tk logical coords; mss grabs physical pixels.
        x1, y1, x2, y2 = self.region
        s = self.scale
        box = {
            "left": int(round(x1 * s)),
            "top": int(round(y1 * s)),
            "width": int(round((x2 - x1) * s)),
            "height": int(round((y2 - y1) * s)),
        }
        with mss.MSS() as sct:
            shot = sct.grab(box)
            return Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")

    def start(self):
        self.running = True
        self.baseline = self.capture()
        threading.Thread(target=self._loop, daemon=True).start()

    def stop(self):
        self.running = False

    def _differs(self, a, b):
        arr_a = np.array(a, dtype=np.float32)
        arr_b = np.array(b, dtype=np.float32)
        if arr_a.shape != arr_b.shape:
            return True
        return float(np.mean((arr_a - arr_b) ** 2)) > self.threshold

    def _loop(self):
        was_busy = False
        while self.running:
            time.sleep(self.interval)
            if self.busy_check and self.busy_check():
                was_busy = True
                continue
            # Just finished answering: adopt the current screen (including any
            # post-answer highlight/cursor/selection changes) as the new
            # baseline, so we don't immediately re-answer the SAME question.
            if was_busy:
                was_busy = False
                self.baseline = self.capture()
                continue
            frame = self.capture()
            if not self._differs(frame, self.baseline):
                continue

            settled_frame = frame
            if self.turbo:
                # Turbo: no settle wait at all — answer this frame as-is.
                self._report_status("Change detected — answering right away...")
            else:
                self._report_status(
                    "Something changed — waiting for it to stop moving...")
                settle_start = time.monotonic()
                while self.running and not self.turbo:
                    time.sleep(self.SETTLE_TIME)
                    if not self.running:
                        return
                    new_frame = self.capture()
                    if not self._differs(new_frame, settled_frame):
                        break  # screen went still — good to answer
                    settled_frame = new_frame
                    # Don't wait forever: if it's still moving after
                    # FORCE_TIMEOUT seconds, answer with the latest frame.
                    if time.monotonic() - settle_start >= self.FORCE_TIMEOUT:
                        self._report_status(
                            "Still moving after 8s — answering anyway...")
                        break
                    self._report_status("Still moving — waiting a moment more...")

            if not self.running:
                return
            if not self._differs(settled_frame, self.baseline):
                self._report_status("False alarm, nothing new — still watching...")
                continue

            self.baseline = settled_frame
            self.on_change(settled_frame)

    def _report_status(self, msg):
        if self.on_status:
            self.on_status(msg)


class App:

    AUTO_SHUTDOWN = 2 * 60 * 60   # seconds after launch before quitting itself

    def __init__(self):
        self.root = tk.Tk()
        self.root.title("ViewerAnswer")
        self.root.geometry("540x700")
        self.root.attributes("-topmost", True)
        self.root.configure(bg="#1a1a2e")
        self.root.resizable(True, True)

        self.monitor = None
        self.region = None
        self.overlay = None
        self.answering = False
        self.answer_count = 0
        self._photo = None
        # True while an autorun tick is already queued, so the 3s chain can
        # never fork into two loops answering in parallel.
        self._autorun_pending = False
        # Turbo mode: fire the moment anything appears, then hold a flat 3s
        # between reads regardless of what the screen does in between.
        self.turbo = False
        # Monotonic deadline of the turbo post-answer hold (see _is_busy).
        self._cooldown_until = 0.0
        self.scale = self._detect_scale()

        # Use the Claude Code CLI (billed to your Claude subscription) instead
        # of the pay-per-token Anthropic API. No API key involved.
        self.claude_bin = shutil.which("claude")

        token, chat_id = load_telegram_config()
        self.telegram = TelegramNotifier(token, chat_id) if token else None
        self._tg_discovering = False

        # Arduino Uno R4 WiFi LED-matrix output (optional). None = no board
        # configured, so _send_matrix becomes a no-op and nothing changes.
        self.board_ip = load_board_ip()

        self._build_ui()
        self.root.protocol("WM_DELETE_WINDOW", self._quit)
        self._init_telegram()
        # Shut itself down 2h after launch so it can't be left running all night.
        self.root.after(int(self.AUTO_SHUTDOWN * 1000), self._quit)

    def _init_telegram(self):
        """Report status and start listening for bot commands (e.g. /start).

        A single background poller runs for the app's lifetime: it links the
        chat on first contact AND answers the /start command any time after.
        """
        if not self.telegram:
            self._set_tg_status("Telegram: not configured (add token to "
                                "telegram_config.json)")
            return
        if self.telegram.chat_id:
            self._set_tg_status("Telegram: ready ✓")
        else:
            self._set_tg_status("Telegram: send /start to your bot to link it...")
        self._tg_discovering = True
        threading.Thread(target=self._telegram_listen, daemon=True).start()

    def _telegram_listen(self):
        """Handle incoming bot messages; reply to /start with a welcome."""
        def handler(text, chat_id, newly_linked):
            cmd = text.split()[0].lower() if text else ""
            if cmd == "/start":
                self.telegram.send(
                    "👋 ViewerAnswer is linked and running.\n"
                    "Each question I solve gets sent here automatically — "
                    "you'll see the question number and the answer.")
                self.root.after(0, lambda: self._set_tg_status(
                    "Telegram: linked ✓"))
            elif newly_linked:
                # First contact that wasn't /start still links + confirms.
                self.telegram.send(
                    "✅ ViewerAnswer linked. You'll get answers here.")
                self.root.after(0, lambda: self._set_tg_status(
                    "Telegram: linked ✓"))

        self.telegram.poll_updates(handler, lambda: self._tg_discovering)

    def _set_tg_status(self, text):
        if hasattr(self, "tg_status_var"):
            self.tg_status_var.set(text)

    def _detect_scale(self):
        """Physical-to-logical pixel ratio (2.0 on Retina, 1.0 otherwise)."""
        try:
            with mss.MSS() as sct:
                mons = sct.monitors
                phys_w = (mons[1]["width"] if len(mons) > 1 else mons[0]["width"])
            logical_w = self.root.winfo_screenwidth()
            if logical_w > 0:
                ratio = phys_w / logical_w
                return ratio if ratio > 1.05 else 1.0
        except Exception:
            pass
        return 1.0

    # ── UI ──────────────────────────────────────────────────

    def _build_ui(self):
        bg = "#1a1a2e"
        ui_font = "Helvetica" if sys.platform == "darwin" else "Segoe UI"
        style = ttk.Style()
        style.theme_use("clam")
        style.configure("TFrame", background=bg)
        style.configure("TLabel", background=bg, foreground="#e0e0e0",
                         font=(ui_font, 10))
        style.configure("Header.TLabel", background=bg, foreground="#e94560",
                         font=(ui_font, 16, "bold"))
        style.configure("Status.TLabel", background=bg, foreground="#888",
                         font=(ui_font, 9))
        style.configure("TButton", font=(ui_font, 10))
        style.configure("Turbo.TButton", font=(ui_font, 10, "bold"),
                         foreground="#a11a2e")
        self._ui_font = ui_font

        ttk.Label(self.root, text="ViewerAnswer", style="Header.TLabel").pack(
            pady=(12, 2)
        )

        self.status_var = tk.StringVar(value="Select a screen region to begin")
        ttk.Label(self.root, textvariable=self.status_var,
                  style="Status.TLabel").pack(pady=(0, 2))

        self.tg_status_var = tk.StringVar(value="")
        ttk.Label(self.root, textvariable=self.tg_status_var,
                  style="Status.TLabel").pack(pady=(0, 8))

        bf = ttk.Frame(self.root)
        bf.pack(pady=4)
        self.select_btn = ttk.Button(bf, text="Select Region",
                                      command=self._select_region)
        self.select_btn.pack(side="left", padx=4)
        self.toggle_btn = ttk.Button(bf, text="Pause",
                                      command=self._toggle, state="disabled")
        self.toggle_btn.pack(side="left", padx=4)
        self.copy_btn = ttk.Button(bf, text="Copy Answer",
                                    command=self._copy, state="disabled")
        self.copy_btn.pack(side="left", padx=4)
        # Fully shut the app down (same as closing the window) — so it's not
        # left running all night. Always enabled.
        self.quit_btn = ttk.Button(bf, text="Close App", command=self._quit)
        self.quit_btn.pack(side="left", padx=4)

        # Own row: one button flipping between Normal and Turbo, plus a hint
        # spelling out what the current mode does.
        mf = ttk.Frame(self.root)
        mf.pack(pady=(2, 4))
        self.mode_btn = ttk.Button(mf, text="Mode: Normal",
                                    command=self._toggle_mode)
        self.mode_btn.pack(side="left", padx=4)
        self.mode_hint_var = tk.StringVar(value="")
        ttk.Label(mf, textvariable=self.mode_hint_var,
                  style="Status.TLabel").pack(side="left", padx=4)
        self._apply_mode()

        pf = tk.Frame(self.root, bg="#16213e", relief="groove", bd=1)
        pf.pack(padx=14, pady=8, fill="x")
        self.preview_label = tk.Label(pf, bg="#16213e",
                                       text="No region selected",
                                       fg="#555", font=(ui_font, 9))
        self.preview_label.pack(padx=4, pady=4)

        ttk.Label(self.root, text="Claude's Answer:").pack(padx=14, anchor="w",
                                                            pady=(4, 0))
        self.answer_text = scrolledtext.ScrolledText(
            self.root, wrap="word", font=(ui_font, 11),
            bg="#16213e", fg="#e0e0e0", insertbackground="white",
            relief="flat", height=18, state="disabled", bd=0,
        )
        self.answer_text.pack(padx=14, pady=(4, 14), fill="both", expand=True)

        self.answer_text.tag_configure("heading",
                                        foreground="#e94560",
                                        font=(ui_font, 11, "bold"))

        if not self.claude_bin:
            self._set_status(
                "Claude Code CLI not found — install it and run 'claude' to log in",
                "#f44747")
            self.select_btn.configure(state="disabled")

    def _is_busy(self):
        """True while the monitor loop should stand still.

        Always true while an answer is in flight. In turbo mode it stays true
        through the 3s post-answer hold as well: that window belongs to the
        autorun chain, so motion between questions can't sneak in an extra
        read. Normal mode ignores the hold entirely (unchanged behaviour).
        """
        if self.answering:
            return True
        return self.turbo and time.monotonic() < self._cooldown_until

    def _toggle_mode(self):
        self.turbo = not self.turbo
        self._apply_mode()
        if self.turbo:
            self._set_status("Turbo mode — answering on sight, 3s between "
                             "reads, no Telegram", "#e94560")
        else:
            self._set_status("Normal mode — waiting for the screen to settle",
                             "#4ec9b0")

    def _apply_mode(self):
        """Sync the mode button/hint and push the flag to a live monitor."""
        if self.turbo:
            self.mode_btn.configure(text="Mode: TURBO ⚡", style="Turbo.TButton")
            self.mode_hint_var.set("on sight · flat 3s · no Telegram")
        else:
            self.mode_btn.configure(text="Mode: Normal", style="TButton")
            self.mode_hint_var.set("waits for the screen to stand still")
        if self.monitor:
            self.monitor.turbo = self.turbo

    def _set_status(self, text, color="#888"):
        self.status_var.set(text)

    def _set_answer(self, text, n=None):
        self.answer_text.configure(state="normal")
        self.answer_text.delete("1.0", "end")
        parsed = parse_response(text)

        # Build the answer line, prefixing the on-screen letter when available.
        # Fall back to CHOICE for the text: the model reports the option text
        # under CHOICE, so without this the GUI shows a bare letter and there's
        # no way to eyeball that it belongs to the question on screen.
        letter = parsed.get("LETTER", "").strip().rstrip(".").upper()
        answer_val = (parsed.get("ANSWER", "").strip()
                      or parsed.get("CHOICE", "").strip())
        if letter and letter != "NONE":
            answer_val = f"{letter}. {answer_val}" if answer_val else letter

        # Lead the question with the number that labels it ON SCREEN (never our
        # own answer counter) so it's obvious which question this answer is for.
        question_val = parsed.get("QUESTION", "").strip()
        onscreen = parsed.get("NUMBER", "").strip().rstrip(".")
        if onscreen and onscreen.upper() != "NONE":
            question_val = (f"#{onscreen} — {question_val}" if question_val
                            else f"#{onscreen}")

        display = [
            ("QUESTION", question_val),
            ("ANSWER", answer_val),
            ("REASONING", parsed.get("REASONING", "").strip()),
        ]

        if any(val for _, val in display):
            first = True
            for key, val in display:
                if not val:
                    continue
                if not first:
                    self.answer_text.insert("end", "\n\n")
                first = False
                self.answer_text.insert("end", key + ":\n", "heading")
                self.answer_text.insert("end", val)
        else:
            self.answer_text.insert("end", text)

        self.answer_text.configure(state="disabled")
        self.copy_btn.configure(state="normal")

    def _send_telegram(self, text, n=None):
        """Push a compact 'Question / Answer' summary to Telegram in a thread."""
        if not self.telegram or not self.telegram.chat_id:
            return
        parsed = parse_response(text)
        # Keep the question near-verbatim (was 5 words, which read as a
        # different question than the one on screen); cap only runaways.
        question = _truncate_words(parsed.get("QUESTION", ""), 20)
        letter = parsed.get("LETTER", "").strip().rstrip(".").upper()
        choice = _truncate_words(parsed.get("CHOICE", "")
                                 or parsed.get("ANSWER", ""), 6)

        if letter and letter != "NONE":
            answer_line = f"{letter}, {choice}" if choice else letter
        else:
            answer_line = choice

        # Prefer the question number actually shown on screen; fall back to
        # our own running counter only if the screen shows no number.
        onscreen = parsed.get("NUMBER", "").strip().rstrip(".")
        if onscreen and onscreen.upper() != "NONE":
            header = f"Question #{onscreen}"
        elif n is not None:
            header = f"Question #{n}"
        else:
            header = "Question"
        divider = "━━━━━━━━━━━━━━━"
        msg = (f"{divider}\n"
               f"{header}: {question}\n"
               f"Answer: {answer_line}\n"
               f"{divider}")
        threading.Thread(target=lambda: self.telegram.send(msg),
                         daemon=True).start()

    def _send_matrix(self, text, n=None, wait=False):
        """Push the short answer to the Arduino R4's LED matrix over WiFi.

        Sends an HTTP GET to the board (http://<ip>/?t=<payload>). With
        wait=True it blocks until the board acknowledges (so we can guarantee
        the board has shown the answer before notifying Telegram); otherwise
        it fires in a background thread. If no board is configured, or it's
        off/unreachable, this silently does nothing — never blocks or breaks
        the app (a stuck board just times out after a few seconds).
        """
        if not self.board_ip:
            return
        payload = matrix_payload(text, n)
        if not payload:
            return

        def worker():
            try:
                url = "http://%s/?t=%s" % (
                    self.board_ip, urllib.parse.quote(payload))
                urllib.request.urlopen(url, timeout=4).read()
            except Exception:
                pass  # board off / wrong IP / not on network → just skip

        if wait:
            worker()  # run in-line so the board updates before Telegram
        else:
            threading.Thread(target=worker, daemon=True).start()

    def _copy(self):
        self.root.clipboard_clear()
        self.root.clipboard_append(self.answer_text.get("1.0", "end").strip())

    # ── Region selection ────────────────────────────────────

    def _select_region(self):
        if self.monitor:
            self.monitor.stop()
            self.monitor = None
        if self.overlay:
            self.overlay.destroy()
            self.overlay = None
        self.root.withdraw()
        self.root.after(300, lambda: RegionSelector(
            self.root, self._on_region, scale=self.scale))

    def _on_region(self, region):
        self.root.deiconify()
        if region is None:
            if not self.monitor:
                self._set_status("Selection cancelled")
            return
        self.region = region
        x1, y1, x2, y2 = region
        self._set_status(
            f"Monitoring {x2 - x1}×{y2 - y1} at ({x1}, {y1})", "#4ec9b0"
        )
        self.toggle_btn.configure(state="normal", text="Pause")
        self.overlay = RegionOverlay(self.root, region, on_move=self._on_region_moved)
        self.monitor = ScreenMonitor(
            region, self._on_change, on_status=self._on_monitor_status,
            scale=self.scale, busy_check=self._is_busy, turbo=self.turbo,
        )
        self.monitor.start()
        self._tick_preview()
        # Kick the chain off straight away — if a question is already sitting
        # on screen, don't make the user wait for it to change.
        self._schedule_autorun()

    # ── Monitoring ──────────────────────────────────────────

    def _on_region_moved(self, new_region):
        self.region = new_region
        if self.monitor:
            self.monitor.stop()
        self.monitor = ScreenMonitor(
            new_region, self._on_change, on_status=self._on_monitor_status,
            scale=self.scale, busy_check=self._is_busy, turbo=self.turbo,
        )
        self.monitor.start()
        x1, y1, x2, y2 = new_region
        self._set_status(
            f"Box moved — reading the new spot in a moment...", "#dcdcaa"
        )
        if not self.answering:
            self.answering = True
            threading.Thread(target=self._delayed_capture, daemon=True).start()

    MOVE_SETTLE = 1.5        # let a box drag settle before reading
    MOVE_SETTLE_TURBO = 0.3  # turbo doesn't wait around for that either

    def _delayed_capture(self):
        time.sleep(self.MOVE_SETTLE_TURBO if self.turbo else self.MOVE_SETTLE)
        if not self.monitor or not self.monitor.running:
            self.answering = False
            return
        frame = self.monitor.capture()
        self.monitor.baseline = frame
        self.root.after(0, lambda: self._set_status(
            "Question submitted — Claude is generating an answer...", "#569cd6"
        ))
        self.root.after(0, lambda: self._show_preview(frame))
        self._ask(frame)
        self.answering = False

    def _on_monitor_status(self, msg):
        self.root.after(0, lambda: self._set_status(msg, "#dcdcaa"))

    def _toggle(self):
        if not self.monitor:
            return
        if self.monitor.running:
            self.monitor.stop()
            if self.overlay:
                self.overlay.hide()
            self.toggle_btn.configure(text="Resume")
            self._set_status("Paused", "#dcdcaa")
        else:
            self.monitor.start()
            if self.overlay:
                self.overlay.show()
            self.toggle_btn.configure(text="Pause")
            self._set_status("Monitoring...", "#4ec9b0")
            self._tick_preview()
            self._schedule_autorun()   # restart the 3s chain after a pause

    def _tick_preview(self):
        if self.monitor and self.monitor.running:
            try:
                img = self.monitor.capture()
                img.thumbnail((500, 120))
                self._photo = ImageTk.PhotoImage(img)
                self.preview_label.configure(image=self._photo, text="")
            except Exception:
                pass
            self.root.after(2000, self._tick_preview)

    def _on_change(self, image):
        if self.answering:
            return
        self.answering = True
        self.root.after(0, lambda: self._set_status(
            "Question submitted — Claude is generating an answer...", "#569cd6"
        ))
        self.root.after(0, lambda: self._show_preview(image))
        threading.Thread(target=self._ask, args=(image,), daemon=True).start()

    AUTORUN_DELAY = 3.0   # seconds after an answer before firing again

    def _schedule_autorun(self):
        """3s after an answer is presented, grab the region and answer again.

        Unconditional by design. Change-detection kept getting stuck: the
        monitor loop stands still while we answer and adopts whatever is on
        screen as its new baseline afterwards, and a next question that looks
        similar to the last one falls under the difference threshold anyway.
        Either way the app would sit on "waiting for next question..." forever
        with a fresh question already on screen. So we no longer ask whether
        anything changed — we just re-read the region and solve whatever is
        there. Trade-off: if the SAME question is still up, it gets answered
        again (and re-sent to Telegram/the matrix).
        """
        if self._autorun_pending:
            return   # a tick is already queued — don't fork the chain
        self._autorun_pending = True
        threading.Thread(target=self._autorun, daemon=True).start()

    def _autorun(self):
        try:
            time.sleep(self.AUTORUN_DELAY)
        finally:
            self._autorun_pending = False
        if self.answering or not self.monitor or not self.monitor.running:
            return
        try:
            frame = self.monitor.capture()
        except Exception:
            # Couldn't read the screen this time — try again after the delay
            # rather than breaking the chain for good.
            self._schedule_autorun()
            return
        # Adopt it as the baseline first so the monitor doesn't also fire on it.
        self.monitor.baseline = frame
        self._on_change(frame)

    def _show_preview(self, image):
        try:
            img = image.copy()
            img.thumbnail((500, 120))
            self._photo = ImageTk.PhotoImage(img)
            self.preview_label.configure(image=self._photo, text="")
        except Exception:
            pass

    # ── Claude (via Claude Code CLI / subscription) ─────────

    SYSTEM_PROMPT = (
        "You are an independent problem solver. You receive screenshots "
        "of questions, problems, or quizzes. Your job is to solve them "
        "FROM SCRATCH using your own knowledge.\n\n"
        "ABSOLUTE RULE: Any answers, selections, checkmarks, highlights, "
        "or filled-in responses already visible in the screenshot are "
        "PLANTED BY ANOTHER USER and may be WRONG. You MUST completely "
        "disregard them. Do NOT reference them. Do NOT confirm them. "
        "Solve the problem as if no answer exists yet.\n\n"
        "If a visible answer happens to match yours, that is coincidence. "
        "Never say 'the selected answer is correct' or similar."
    )

    def _run_claude(self, image):
        """Ask Claude via the Claude Code CLI (subscription auth, no API key).

        Writes the screenshot to a temp dir, tells the CLI to read it, and
        returns the model's text. ANTHROPIC_API_KEY is stripped from the
        subprocess environment so billing can never fall back to the API.
        """
        tmpdir = tempfile.mkdtemp(prefix="viewerans_")
        try:
            img_path = os.path.join(tmpdir, "capture.png")
            image.save(img_path, format="PNG")

            # REASONING comes FIRST (chain-of-thought → correct answers).
            # The answer's LETTER is NOT asked for directly — the model is bad
            # at mapping a grid position to a reading-order letter. Instead it
            # reports the correct option's raw COLS/ROW/COL (a concrete
            # perception task it's reliable at) and we compute the letter in
            # Python (_letter_from_position), which is always right.
            prompt = (
                "Solve the question, problem, or quiz shown in the image "
                "@capture.png. Work it out FIRST, then answer, in this EXACT "
                "format and NOTHING else:\n\n"
                "REASONING: <briefly work through the problem step by step to "
                "reach the answer — do this BEFORE the fields below>\n"
                "NUMBER: <the number that labels THIS question on screen — the "
                "'5' in 'Question 5', 'Q5', 'Problem 5', '5)' or '5.' at the "
                "start of the question. Ignore totals like the 20 in "
                "'5 of 20', and ignore any numbers that are part of the "
                "answer options or the question's content. Use ONLY a label "
                "that is actually visible in the image. If none is visible, "
                "write NONE.>\n"
                "COLS: <how many COLUMNS the answer options are laid out in — "
                "count the options across the top row. Use 1 if they are a "
                "single vertical list. Use NONE if there are no options.>\n"
                "ROW: <which ROW the CORRECT option is in, counting from the "
                "TOP starting at 1. NONE if there are no options.>\n"
                "COL: <which COLUMN the CORRECT option is in, counting from the "
                "LEFT starting at 1. NONE if there are no options.>\n"
                "CHOICE: <the exact text of the correct option, or your short "
                "answer if there are no options>\n"
                "QUESTION: <the question EXACTLY as it is written on screen — "
                "copy its wording word-for-word, all on ONE line. This MUST be "
                "the same question you answered above. Do NOT paraphrase, "
                "summarise, shorten or reword it. Leave out only the answer "
                "options themselves. If several questions are visible, copy "
                "the one you just answered.>\n\n"
                "If blank or no question, reply: [NO CONTENT]"
            )

            env = dict(os.environ)
            env.pop("ANTHROPIC_API_KEY", None)
            env.pop("ANTHROPIC_AUTH_TOKEN", None)

            args = [
                self.claude_bin, "-p", prompt,
                "--append-system-prompt", self.SYSTEM_PROMPT,
                "--model", "sonnet",
                # No tools: the image rides inline via the @capture.png mention
                # in the prompt, so the model answers in ONE turn instead of
                # spending a round-trip on the Read tool (~3s saved per answer,
                # and far less run-to-run variance).
                "--allowedTools", "",
                # Skip loading MCP servers (iMessage/Gmail/etc.) — shaves
                # several seconds of startup off every answer.
                "--strict-mcp-config",
            ]

            # Anthropic's output safety filter occasionally blocks a specific
            # answer (HTTP 400 "content filtering policy"). It keys off the
            # exact generated wording, so it's probabilistic — one retry
            # usually gets through. Retry ONLY that case; fail fast otherwise.
            last_err = "claude CLI failed"
            for attempt in range(2):
                proc = subprocess.run(
                    args, cwd=tmpdir, env=env,
                    stdin=subprocess.DEVNULL,   # else CLI waits ~3s on stdin
                    capture_output=True, text=True, timeout=180,
                )
                if proc.returncode == 0:
                    return proc.stdout.strip()
                last_err = (proc.stderr or proc.stdout
                            or "claude CLI failed").strip()
                if "content filter" not in last_err.lower():
                    break  # not a filter block — a retry won't help
            raise RuntimeError(last_err)
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    def _ask(self, image):
        try:
            answer = self._run_claude(image)
            if "[NO CONTENT]" not in answer:
                self.answer_count += 1
                n = self.answer_count

                # Strict order: GUI first, then the Arduino, then Telegram.
                # Telegram must never beat the local displays, so we (1) paint
                # the GUI and wait until it has actually rendered, (2) push to
                # the board and wait for its ack, and only then (3) notify
                # Telegram.
                gui_done = threading.Event()

                def show():
                    self._set_answer(answer, n)
                    self._set_status(
                        "Answer presented ✓ — next read in 3s...",
                        "#4ec9b0")
                    gui_done.set()

                self.root.after(0, show)
                gui_done.wait(timeout=5)        # 1) GUI painted
                if self.turbo:
                    # Turbo: local displays only — no Telegram push. Nothing
                    # has to land after the board either, so don't block on
                    # its ack; fire and move on to the next question.
                    self._send_matrix(answer, n)
                else:
                    self._send_matrix(answer, n, wait=True)   # 2) Arduino shown
                    self._send_telegram(answer, n)            # 3) Telegram last
            else:
                self.root.after(0, lambda: self._set_status(
                    "No content detected — waiting for next question...", "#4ec9b0"
                ))
        except Exception as e:
            msg = str(e)
            if "content filter" in msg.lower():
                # Anthropic blocked this specific answer; nothing's broken.
                shown = ("⚠️ This question's answer was blocked by a safety "
                         "filter (nothing's wrong with the app). Skipping it — "
                         "the next question will work normally.")
                status = "Answer filtered — waiting for next question..."
            else:
                shown = f"Error: {msg}"
                status = "Error — waiting for next question..."
            self.root.after(0, lambda t=shown: self._set_answer(t))
            self.root.after(0, lambda s=status: self._set_status(s, "#f44747"))
        finally:
            # Arm the turbo hold BEFORE clearing `answering`, so there's no gap
            # where the monitor loop could fire inside the 3s window.
            self._cooldown_until = time.monotonic() + self.AUTORUN_DELAY
            self.answering = False
            # Always keep the chain alive — even after a filtered/errored
            # answer the next question should still get picked up.
            self._schedule_autorun()

    # ── Lifecycle ───────────────────────────────────────────

    def _quit(self):
        self._tg_discovering = False
        if self.monitor:
            self.monitor.stop()
        if self.overlay:
            self.overlay.destroy()
        self.root.destroy()

    def run(self):
        self.root.mainloop()


if __name__ == "__main__":
    App().run()
