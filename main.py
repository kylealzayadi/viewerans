"""
ViewerAnswer — Select a screen region, monitor it, and get Claude answers
for whatever appears.
"""

import ctypes
import tkinter as tk
from tkinter import ttk, scrolledtext
import mss
from PIL import Image, ImageTk
import numpy as np
import anthropic
import base64
import io
import threading
import time

try:
    ctypes.windll.shcore.SetProcessDpiAwareness(1)
except Exception:
    pass


class RegionSelector:

    def __init__(self, parent, callback):
        self.callback = callback
        self.start_x = 0
        self.start_y = 0
        self.rect_id = None

        self.win = tk.Toplevel(parent)
        self.win.overrideredirect(True)
        self.win.attributes("-alpha", 0.25)
        self.win.attributes("-topmost", True)
        self.win.configure(bg="black")

        user32 = ctypes.windll.user32
        vs_x = user32.GetSystemMetrics(76)
        vs_y = user32.GetSystemMetrics(77)
        vs_w = user32.GetSystemMetrics(78)
        vs_h = user32.GetSystemMetrics(79)
        self.win.geometry(f"{vs_w}x{vs_h}+{vs_x}+{vs_y}")

        self.canvas = tk.Canvas(
            self.win, bg="black", highlightthickness=0, cursor="cross"
        )
        self.canvas.pack(fill="both", expand=True)
        self.canvas.create_text(
            vs_w // 2, 40,
            text="Drag to select the region to monitor  —  Escape to cancel",
            fill="white", font=("Segoe UI", 14),
        )

        self.canvas.bind("<ButtonPress-1>", self._press)
        self.canvas.bind("<B1-Motion>", self._drag)
        self.canvas.bind("<ButtonRelease-1>", self._release)
        self.win.bind("<Escape>", lambda e: self._cancel())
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
    """Draggable + resizable on-screen border showing the monitored region."""

    BORDER = 6
    HANDLE = 14
    COLOR = "#00ff00"
    TRANSPARENT = "#010101"

    def __init__(self, parent, region, on_move=None):
        self.on_move = on_move
        self.parent = parent
        b = self.BORDER
        self._action = None
        self._drag_x = 0
        self._drag_y = 0

        self.win = tk.Toplevel(parent)
        self.win.overrideredirect(True)
        self.win.attributes("-topmost", True)
        self.win.attributes("-transparentcolor", self.TRANSPARENT)
        self.win.configure(bg=self.TRANSPARENT)

        self.canvas = tk.Canvas(self.win, bg=self.TRANSPARENT,
                                highlightthickness=0)
        self.canvas.pack(fill="both", expand=True)

        self._place(region)

        self.canvas.bind("<ButtonPress-1>", self._press)
        self.canvas.bind("<B1-Motion>", self._motion)
        self.canvas.bind("<ButtonRelease-1>", self._release)
        self.canvas.bind("<Motion>", self._update_cursor)

    def _place(self, region):
        b = self.BORDER
        x1, y1, x2, y2 = region
        self.region_w = x2 - x1
        self.region_h = y2 - y1
        w = self.region_w + 2 * b
        h = self.region_h + 2 * b
        self.win.geometry(f"{w}x{h}+{x1 - b}+{y1 - b}")
        self.canvas.configure(width=w, height=h)
        self.canvas.delete("all")
        self.canvas.create_rectangle(b, b, w - b, h - b,
                                     outline=self.COLOR, width=b)
        hn = self.HANDLE
        for cx, cy in self._handle_positions(w, h):
            self.canvas.create_rectangle(cx - hn // 2, cy - hn // 2,
                                         cx + hn // 2, cy + hn // 2,
                                         fill=self.COLOR, outline="")

    def _handle_positions(self, w, h):
        b = self.BORDER
        return [(b, b), (w - b, b), (b, h - b), (w - b, h - b)]

    def _hit_test(self, ex, ey):
        b = self.BORDER
        w = self.win.winfo_width()
        h = self.win.winfo_height()
        c = self.HANDLE + 6

        near_left = ex < c
        near_right = ex > w - c
        near_top = ey < c
        near_bottom = ey > h - c

        if near_top and near_left:     return "nw"
        if near_top and near_right:    return "ne"
        if near_bottom and near_left:  return "sw"
        if near_bottom and near_right: return "se"
        return "move"

    def _update_cursor(self, e):
        hit = self._hit_test(e.x, e.y)
        cursors = {
            "nw": "top_left_corner", "ne": "top_right_corner",
            "sw": "bottom_left_corner", "se": "bottom_right_corner",
            "move": "fleur",
        }
        self.canvas.configure(cursor=cursors.get(hit, "fleur"))

    def get_region(self):
        b = self.BORDER
        x = self.win.winfo_x() + b
        y = self.win.winfo_y() + b
        return (x, y, x + self.region_w, y + self.region_h)

    def _press(self, e):
        self._action = self._hit_test(e.x, e.y)
        self._drag_x = e.x_root
        self._drag_y = e.y_root
        self._orig_geo = (self.win.winfo_x(), self.win.winfo_y(),
                          self.win.winfo_width(), self.win.winfo_height())

    def _motion(self, e):
        dx = e.x_root - self._drag_x
        dy = e.y_root - self._drag_y
        ox, oy, ow, oh = self._orig_geo
        b = self.BORDER
        min_size = 30 + 2 * b

        if self._action == "move":
            self.win.geometry(f"+{ox + dx}+{oy + dy}")
            return

        nx, ny, nw, nh = ox, oy, ow, oh
        if "w" in self._action:
            nw = max(min_size, ow - dx)
            nx = ox + ow - nw
        if "e" in self._action:
            nw = max(min_size, ow + dx)
        if "n" in self._action:
            nh = max(min_size, oh - dy)
            ny = oy + oh - nh
        if "s" in self._action:
            nh = max(min_size, oh + dy)

        self.win.geometry(f"{nw}x{nh}+{nx}+{ny}")
        self.region_w = nw - 2 * b
        self.region_h = nh - 2 * b
        self.canvas.delete("all")
        self.canvas.create_rectangle(b, b, nw - b, nh - b,
                                     outline=self.COLOR, width=b)
        hn = self.HANDLE
        for cx, cy in self._handle_positions(nw, nh):
            self.canvas.create_rectangle(cx - hn // 2, cy - hn // 2,
                                         cx + hn // 2, cy + hn // 2,
                                         fill=self.COLOR, outline="")

    def _release(self, e):
        self._action = None
        if self.on_move:
            self.on_move(self.get_region())

    def destroy(self):
        try:
            self.win.destroy()
        except Exception:
            pass


class ScreenMonitor:

    SETTLE_TIME = 2.5

    def __init__(self, region, on_change, on_status=None, interval=1.0, threshold=8.0):
        self.region = region
        self.on_change = on_change
        self.on_status = on_status
        self.interval = interval
        self.threshold = threshold
        self.running = False
        self.baseline = None

    def capture(self):
        x1, y1, x2, y2 = self.region
        with mss.MSS() as sct:
            shot = sct.grab({"left": x1, "top": y1, "width": x2 - x1, "height": y2 - y1})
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
        while self.running:
            time.sleep(self.interval)
            frame = self.capture()
            if not self._differs(frame, self.baseline):
                continue

            self._report_status("Change detected — waiting 2.5s for content to settle...")
            settled_frame = frame
            while self.running:
                time.sleep(self.SETTLE_TIME)
                if not self.running:
                    return
                new_frame = self.capture()
                if self._differs(new_frame, settled_frame):
                    self._report_status("Still changing — waiting another 2.5s...")
                    settled_frame = new_frame
                else:
                    break

            if not self.running:
                return
            if not self._differs(settled_frame, self.baseline):
                self._report_status("Content reverted — monitoring...")
                continue

            self.baseline = settled_frame
            self.on_change(settled_frame)

    def _report_status(self, msg):
        if self.on_status:
            self.on_status(msg)


class App:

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
        self._photo = None

        try:
            self.client = anthropic.Anthropic()
        except Exception:
            self.client = None

        self._build_ui()
        self.root.protocol("WM_DELETE_WINDOW", self._quit)

    # ── UI ──────────────────────────────────────────────────

    def _build_ui(self):
        bg = "#1a1a2e"
        style = ttk.Style()
        style.theme_use("clam")
        style.configure("TFrame", background=bg)
        style.configure("TLabel", background=bg, foreground="#e0e0e0",
                         font=("Segoe UI", 10))
        style.configure("Header.TLabel", background=bg, foreground="#e94560",
                         font=("Segoe UI", 16, "bold"))
        style.configure("Status.TLabel", background=bg, foreground="#888",
                         font=("Segoe UI", 9))
        style.configure("TButton", font=("Segoe UI", 10))

        ttk.Label(self.root, text="ViewerAnswer", style="Header.TLabel").pack(
            pady=(12, 2)
        )

        self.status_var = tk.StringVar(value="Select a screen region to begin")
        ttk.Label(self.root, textvariable=self.status_var,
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

        pf = tk.Frame(self.root, bg="#16213e", relief="groove", bd=1)
        pf.pack(padx=14, pady=8, fill="x")
        self.preview_label = tk.Label(pf, bg="#16213e",
                                       text="No region selected",
                                       fg="#555", font=("Segoe UI", 9))
        self.preview_label.pack(padx=4, pady=4)

        ttk.Label(self.root, text="Claude's Answer:").pack(padx=14, anchor="w",
                                                            pady=(4, 0))
        self.answer_text = scrolledtext.ScrolledText(
            self.root, wrap="word", font=("Segoe UI", 11),
            bg="#16213e", fg="#e0e0e0", insertbackground="white",
            relief="flat", height=18, state="disabled", bd=0,
        )
        self.answer_text.pack(padx=14, pady=(4, 14), fill="both", expand=True)

        self.answer_text.tag_configure("heading",
                                        foreground="#e94560",
                                        font=("Segoe UI", 11, "bold"))

        if not self.client:
            self._set_status("Set ANTHROPIC_API_KEY env var and restart", "#f44747")
            self.select_btn.configure(state="disabled")

    def _set_status(self, text, color="#888"):
        self.status_var.set(text)

    def _set_answer(self, text):
        self.answer_text.configure(state="normal")
        self.answer_text.delete("1.0", "end")
        sections = {"QUESTION:": "", "ANSWER:": "", "REASONING:": ""}
        current_key = None
        other_lines = []
        for line in text.split("\n"):
            matched = False
            for key in sections:
                if line.startswith(key):
                    current_key = key
                    sections[key] = line[len(key):].strip()
                    matched = True
                    break
            if not matched:
                if current_key:
                    sections[current_key] += "\n" + line
                else:
                    other_lines.append(line)

        if any(sections.values()):
            for i, (key, val) in enumerate(sections.items()):
                if i > 0:
                    self.answer_text.insert("end", "\n\n")
                self.answer_text.insert("end", key + "\n", "heading")
                self.answer_text.insert("end", val.strip())
        else:
            self.answer_text.insert("end", text)

        self.answer_text.configure(state="disabled")
        self.copy_btn.configure(state="normal")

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
        self.root.after(300, lambda: RegionSelector(self.root, self._on_region))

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
            region, self._on_change, on_status=self._on_monitor_status
        )
        self.monitor.start()
        self._tick_preview()

    # ── Monitoring ──────────────────────────────────────────

    def _on_region_moved(self, new_region):
        self.region = new_region
        if self.monitor:
            self.monitor.stop()
        self.monitor = ScreenMonitor(
            new_region, self._on_change, on_status=self._on_monitor_status
        )
        self.monitor.start()
        x1, y1, x2, y2 = new_region
        self._set_status(
            f"Region moved — waiting 2.5s then answering...", "#dcdcaa"
        )
        if not self.answering:
            self.answering = True
            threading.Thread(target=self._delayed_capture, daemon=True).start()

    def _delayed_capture(self):
        time.sleep(2.5)
        if not self.monitor or not self.monitor.running:
            self.answering = False
            return
        frame = self.monitor.capture()
        self.monitor.baseline = frame
        self.root.after(0, lambda: self._set_status(
            "Asking Claude...", "#569cd6"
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
                self.overlay.win.withdraw()
            self.toggle_btn.configure(text="Resume")
            self._set_status("Paused", "#dcdcaa")
        else:
            self.monitor.start()
            if self.overlay:
                self.overlay.win.deiconify()
            self.toggle_btn.configure(text="Pause")
            self._set_status("Monitoring...", "#4ec9b0")
            self._tick_preview()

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
            "Content settled — asking Claude...", "#569cd6"
        ))
        self.root.after(0, lambda: self._show_preview(image))
        threading.Thread(target=self._ask, args=(image,), daemon=True).start()

    def _show_preview(self, image):
        try:
            img = image.copy()
            img.thumbnail((500, 120))
            self._photo = ImageTk.PhotoImage(img)
            self.preview_label.configure(image=self._photo, text="")
        except Exception:
            pass

    # ── Claude API ──────────────────────────────────────────

    def _ask(self, image):
        try:
            buf = io.BytesIO()
            image.save(buf, format="PNG")
            b64 = base64.standard_b64encode(buf.getvalue()).decode()

            resp = self.client.messages.create(
                model="claude-sonnet-4-6",
                max_tokens=2048,
                system=(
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
                ),
                messages=[{
                    "role": "user",
                    "content": [
                        {
                            "type": "image",
                            "source": {
                                "type": "base64",
                                "media_type": "image/png",
                                "data": b64,
                            },
                        },
                        {
                            "type": "text",
                            "text": (
                                "Solve this independently. Respond in this format:\n\n"
                                "QUESTION: <restate the question>\n"
                                "ANSWER: <your own answer>\n"
                                "REASONING: <step-by-step explanation>\n\n"
                                "If blank or no question, reply: [NO CONTENT]"
                            ),
                        },
                    ],
                }],
            )
            answer = resp.content[0].text
            if "[NO CONTENT]" not in answer:
                self.root.after(0, lambda: self._set_answer(answer))
                self.root.after(0, lambda: self._set_status(
                    "Answer ready — still monitoring...", "#4ec9b0"
                ))
            else:
                self.root.after(0, lambda: self._set_status(
                    "No content detected — monitoring...", "#4ec9b0"
                ))
        except Exception as e:
            self.root.after(0, lambda: self._set_answer(f"Error: {e}"))
            self.root.after(0, lambda: self._set_status(
                "API error — still monitoring...", "#f44747"
            ))
        finally:
            self.answering = False

    # ── Lifecycle ───────────────────────────────────────────

    def _quit(self):
        if self.monitor:
            self.monitor.stop()
        if self.overlay:
            self.overlay.destroy()
        self.root.destroy()

    def run(self):
        self.root.mainloop()


if __name__ == "__main__":
    App().run()
