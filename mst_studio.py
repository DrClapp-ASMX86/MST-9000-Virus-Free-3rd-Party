"""
MST Studio - a modern replacement for the MST-9000 "ECU Laboratorial Equipment" software.

  * Build crank / cam patterns from presets (Ford 6.0/6.4 60-2 + cam, 36-1, ...) or custom settings
  * See the waveform for all 5 MST outputs, zoom and scroll, gap and cam marked
  * Write / Read / Verify the MST directly over USB (WCH CH341 -> 24C16 EEPROM),
    no vendor software needed
  * Live feedback from the Siglent SDS1104X-E: RPM from the crank tooth rate,
    cam rate cross-check, signal amplitude

File format: see project doc claude/mst9000-bin-format.md
  2048 bytes, [0]=0xFF, [1..899] one byte per phase (active-low bits),
  [0x384..0x385] end phase big-endian, rest 0xFF.
  bit0 CH1, bit1 CH2, bit2/3 CH3 +/-, bit4/5 CH4 +/-, bit6/7 CH5 +/-

Needs:  pip install customtkinter
For MST USB access: WCH's official CH341PAR driver (from wch.cn), which provides CH341DLLA64.DLL.
"""
import ctypes
import math
import os
import queue
import socket
import statistics
import sys
import threading
import time
import tkinter as tk
from tkinter import filedialog

try:
    import customtkinter as ctk
except ImportError:
    print("MST Studio needs CustomTkinter:  python -m pip install customtkinter")
    raise

APP_NAME = "MST Studio"
VERSION = "1.0"

# ----------------------------------------------------------------------------
# Pattern model / MST file format
# ----------------------------------------------------------------------------
SIZE = 2048
MAX_PHASE = 899
END_OFS = 0x384
HEADER = 0xFF
CHANNELS = ["CH1", "CH2", "CH3", "CH4", "CH5"]
DIGITAL = {"CH1", "CH2"}
BITS = {"CH1": 0, "CH2": 1, "CH3+": 2, "CH3-": 3, "CH4+": 4, "CH4-": 5, "CH5+": 6, "CH5-": 7}


class Pattern:
    """phases[n] (n = 1..count) is a set of active outputs, e.g. {'CH1', 'CH3+'}."""

    def __init__(self, count):
        self.count = count
        self.on = [set() for _ in range(count + 1)]
        self.meta = {}

    def to_bytes(self):
        b = bytearray([0xFF] * SIZE)
        b[0] = HEADER
        for p in range(1, self.count + 1):
            v = 0xFF
            for o in self.on[p]:
                v &= ~(1 << BITS[o]) & 0xFF
            b[p] = v
        b[END_OFS] = (self.count >> 8) & 0xFF
        b[END_OFS + 1] = self.count & 0xFF
        return bytes(b)

    @staticmethod
    def from_bytes(data):
        if len(data) < END_OFS + 2:
            raise ValueError("file too short (%d bytes)" % len(data))
        count = (data[END_OFS] << 8) | data[END_OFS + 1]
        if not 1 <= count <= MAX_PHASE:
            raise ValueError("end phase %d is out of range" % count)
        p = Pattern(count)
        for n in range(1, count + 1):
            for name, bit in BITS.items():
                if not (data[n] >> bit) & 1:
                    p.on[n].add(name)
        return p

    def level(self, ch, n):
        """+1 / -1 / 0 for AC channels, 1 / 0 for digital."""
        s = self.on[n]
        if ch in DIGITAL:
            return 1 if ch in s else 0
        if ch + "+" in s:
            return 1
        if ch + "-" in s:
            return -1
        return 0

    def set_level(self, ch, n, lv):
        s = self.on[n]
        s.discard(ch); s.discard(ch + "+"); s.discard(ch + "-")
        if ch in DIGITAL:
            if lv:
                s.add(ch)
        elif lv > 0:
            s.add(ch + "+")
        elif lv < 0:
            s.add(ch + "-")

    def resize(self, count):
        count = max(2, min(MAX_PHASE, int(count)))
        if count > self.count:
            self.on += [set() for _ in range(count - self.count)]
        else:
            self.on = self.on[:count + 1]
        self.count = count

    def shift(self, ch, k):
        lv = [self.level(ch, n) for n in range(1, self.count + 1)]
        k %= self.count
        lv = lv[-k:] + lv[:-k] if k else lv
        for n, v in enumerate(lv, 1):
            self.set_level(ch, n, v)

    def copy(self):
        q = Pattern.from_bytes(self.to_bytes())
        q.meta = dict(self.meta or {})
        return q

    def used_channels(self):
        return [c for c in CHANNELS if any(self.level(c, n) for n in range(1, self.count + 1))]


def build_pattern(teeth, missing, crank_ch, cam_ch, cam_tooth, cam_width, invert):
    """Crank wheel `teeth`-`missing`; one cam pulse per 720 deg if cam_ch is set.
    Each tooth slot = 2 phases. Tooth 1 = first tooth after the gap.
    AC (CH3-5): + half then - half per tooth (VR sensor); the cam's +/- crossing sits on cam_tooth.
    Digital (CH1/2): 50% square per tooth; cam high for cam_width teeth, falling edge after cam_tooth."""
    teeth, missing = int(teeth), int(missing)
    if teeth < 4 or not 0 <= missing < teeth:
        raise ValueError("check teeth / missing teeth")
    revs = 2 if cam_ch else 1
    count = teeth * 2 * revs
    if count > MAX_PHASE:
        raise ValueError("%d phases needed, the MST holds %d" % (count, MAX_PHASE))
    real = teeth - missing
    p = Pattern(count)
    pos, neg = ("+", "-") if not invert else ("-", "+")

    def tooth_phase(rev, tooth):  # first phase of a tooth slot
        return rev * teeth * 2 + (tooth - 1) * 2 + 1

    for rev in range(revs):
        for t in range(1, real + 1):
            ph = tooth_phase(rev, t)
            if crank_ch in DIGITAL:
                p.on[ph].add(crank_ch)
            else:
                p.on[ph].add(crank_ch + pos)
                p.on[ph + 1].add(crank_ch + neg)
    if cam_ch:
        cam_tooth = int(cam_tooth)
        if not 1 <= cam_tooth <= real:
            raise ValueError("cam tooth must be 1..%d" % real)
        ph = tooth_phase(0, cam_tooth)
        if cam_ch in DIGITAL:
            w = max(1, int(cam_width))
            start = ph + 1 - (w * 2 - 1)
            for k in range(start, ph + 2):
                kk = (k - 1) % count + 1
                p.on[kk].add(cam_ch)
        else:
            p.on[ph].add(cam_ch + pos)
            p.on[ph + 1].add(cam_ch + neg)
    p.meta = dict(teeth=teeth, missing=missing, revs=revs, crank=crank_ch, cam=cam_ch,
                  cam_tooth=int(cam_tooth) if cam_ch else None)
    return p


PRESETS = {
    "Ford 6.0 / 6.4 diesel  (60-2 + cam, VR)": dict(
        teeth=60, missing=2, crank="CH3", cam="CH4", cam_tooth=48, cam_width=1, invert=False,
        note="Original engine. CH3 -> PCM 80/81 (CKP), CH4 -> PCM 7/8 (CMP). "
             "Cam edge on tooth 48 = 11th tooth before the gap."),
    "Ford 6.4  square / Hall style  (CH1 + CH2)": dict(
        teeth=60, missing=2, crank="CH1", cam="CH2", cam_tooth=48, cam_width=3, invert=False,
        note="Square-wave version, like the swap-helper output. CH1 = crank, CH2 = cam."),
    "60-2 crank only": dict(
        teeth=60, missing=2, crank="CH3", cam="", cam_tooth=1, cam_width=1, invert=False,
        note="Crank wheel only, no cam."),
    "36-1 crank + cam": dict(
        teeth=36, missing=1, crank="CH3", cam="CH4", cam_tooth=20, cam_width=1, invert=False,
        note="Generic 36-1 with one cam pulse per 720 deg."),
    "36-1 crank only": dict(
        teeth=36, missing=1, crank="CH3", cam="", cam_tooth=1, cam_width=1, invert=False,
        note="Generic 36-1 crank wheel."),
    "Custom": None,
}

# ----------------------------------------------------------------------------
# MST USB access (WCH CH341 in I2C/EEPROM mode)
# ----------------------------------------------------------------------------
ID_24C16 = 4  # EEPROM_TYPE enum in CH341DLL.H: 24C01=0, 24C02, 24C04, 24C08, 24C16=4


class MST:
    def __init__(self):
        self.dll = None
        self.error = ""
        self.dev_index = 0
        names = ["CH341DLLA64.DLL", "CH341DLL.DLL"] if sys.maxsize > 2 ** 32 else ["CH341DLL.DLL"]
        here = os.path.dirname(os.path.abspath(__file__))
        if os.name != "nt":
            self.error = "USB access needs Windows"
            return
        for n in names:
            for path in (os.path.join(here, n), n):
                try:
                    self.dll = ctypes.WinDLL(path)
                    break
                except OSError:
                    continue
            if self.dll:
                break
        if not self.dll:
            self.error = ("CH341 driver library not found. Install WCH's CH341PAR driver "
                          "(wch.cn), or put CH341DLLA64.DLL next to mst_studio.py.")
            return
        d = self.dll
        d.CH341OpenDevice.restype = ctypes.c_void_p
        d.CH341OpenDevice.argtypes = [ctypes.c_ulong]
        d.CH341CloseDevice.argtypes = [ctypes.c_ulong]
        for fn in (d.CH341ReadEEPROM, d.CH341WriteEEPROM):
            fn.restype = ctypes.c_int  # Windows BOOL
            fn.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong, ctypes.c_ulong,
                           ctypes.POINTER(ctypes.c_ubyte)]

    def _open(self):
        if not self.dll:
            raise RuntimeError(self.error)
        h = self.dll.CH341OpenDevice(self.dev_index)
        if h is None or h == ctypes.c_void_p(-1).value:
            raise RuntimeError("MST not found on USB (CH341 device #%d). Plugged into THIS PC (not the VM), MST connected, and CH341PAR driver installed?" % self.dev_index)

    def inputs(self):
        """Read the CH341's pin states (read-only). Bits per CH341DLL.H:
        0-7 D0-D7, 8 ERR#, 9 PEMP, 10 INT#, 11 SLCT, 13 WAIT#, 14 DATAS#, 15 ADDRS#, 23 SDA."""
        self._open()
        try:
            st = ctypes.c_ulong(0)
            self.dll.CH341GetInput.restype = ctypes.c_int
            self.dll.CH341GetInput.argtypes = [ctypes.c_ulong, ctypes.POINTER(ctypes.c_ulong)]
            if not self.dll.CH341GetInput(self.dev_index, ctypes.byref(st)):
                raise RuntimeError("pin read failed")
            return st.value
        finally:
            self.dll.CH341CloseDevice(self.dev_index)

    def present(self):
        try:
            self._open()
            self.dll.CH341CloseDevice(self.dev_index)
            return True
        except Exception:
            return False

    def read(self):
        self._open()
        try:
            buf = (ctypes.c_ubyte * SIZE)()
            if not self.dll.CH341ReadEEPROM(self.dev_index, ID_24C16, 0, SIZE, buf):
                raise RuntimeError("EEPROM read failed")
            return bytes(buf)
        finally:
            self.dll.CH341CloseDevice(self.dev_index)

    def scan(self, n=4):
        """Return which CH341 device numbers (0..n-1) have a device present."""
        found = []
        if not self.dll:
            return found
        for i in range(n):
            h = self.dll.CH341OpenDevice(i)
            if not (h is None or h == ctypes.c_void_p(-1).value):
                found.append(i)
                self.dll.CH341CloseDevice(i)
        return found

    def write(self, data):
        if len(data) != SIZE:
            raise ValueError("image must be %d bytes" % SIZE)
        self._open()
        try:
            buf = (ctypes.c_ubyte * SIZE).from_buffer_copy(data)
            if not self.dll.CH341WriteEEPROM(self.dev_index, ID_24C16, 0, SIZE, buf):
                raise RuntimeError("EEPROM write failed")
        finally:
            self.dll.CH341CloseDevice(self.dev_index)


# ----------------------------------------------------------------------------
# Siglent scope (SCPI over raw socket, port 5025)
# ----------------------------------------------------------------------------
class Scope:
    def __init__(self, host, port=5025):
        self.host, self.port = host, port

    def query(self, cmd, timeout=2.0):
        with socket.create_connection((self.host, self.port), timeout=timeout) as s:
            s.settimeout(timeout)
            s.sendall((cmd + "\n").encode())
            data = b""
            while not data.endswith(b"\n"):
                chunk = s.recv(4096)
                if not chunk:
                    break
                data += chunk
            return data.decode(errors="replace").strip()

    @staticmethod
    def _num(resp):
        # e.g. "C1:PAVA FREQ,7.995E+02Hz"  or  "C1:PAVA PKPK,4.12E+00V"
        try:
            v = resp.split(",")[-1]
            v = "".join(ch for ch in v if ch in "0123456789.-+Ee")
            x = float(v)
            return None if abs(x) > 1e30 else x
        except Exception:
            return None

    def freq(self, ch):
        return self._num(self.query("%s:PAVA? FREQ" % ch))

    def pkpk(self, ch):
        return self._num(self.query("%s:PAVA? PKPK" % ch))


# ----------------------------------------------------------------------------
# GUI
# ----------------------------------------------------------------------------
BG = "#0f1115"
PANEL = "#171a21"
CARD = "#1e222b"
BORDER = "#2a2f3a"
TEXT = "#e6e9ef"
MUTED = "#8a93a6"
ACCENT = "#4f8cff"
GOOD = "#2ecc71"
WARN = "#f5a524"
BAD = "#ff5d5d"
LANE_COLORS = {"CH1": "#ffd166", "CH2": "#ff8fab", "CH3": "#4fd1c5", "CH4": "#a78bfa", "CH5": "#60a5fa"}
GAP_FILL = "#3a1f24"
CAM_LINE = "#ff6b6b"


class Card(ctk.CTkFrame):
    def __init__(self, master, title, **kw):
        super().__init__(master, fg_color=CARD, corner_radius=14, border_width=1, border_color=BORDER, **kw)
        ctk.CTkLabel(self, text=title.upper(), text_color=MUTED,
                     font=ctk.CTkFont(size=11, weight="bold")).pack(anchor="w", padx=16, pady=(12, 4))


class Waveform(ctk.CTkFrame):
    LANE_H = 64
    TOP = 34
    LEFT = 64

    def __init__(self, master, on_hover=None, on_edit=None, on_edit_done=None):
        super().__init__(master, fg_color=PANEL, corner_radius=14, border_width=1, border_color=BORDER)
        self.pattern = None
        self.zoom = 4.0
        self.on_hover = on_hover
        self.on_edit = on_edit
        self.on_edit_done = on_edit_done
        self.edit_mode = False
        self.lanes_geo = []   # (ch, y0, y1)
        self.hover_n = None
        self.canvas = tk.Canvas(self, bg=PANEL, highlightthickness=0, bd=0)
        self.scroll = ctk.CTkScrollbar(self, orientation="horizontal", command=self.canvas.xview)
        self.canvas.configure(xscrollcommand=self.scroll.set)
        self.canvas.pack(fill="both", expand=True, padx=8, pady=(8, 0))
        self.scroll.pack(fill="x", padx=12, pady=(0, 8))
        self.canvas.bind("<Configure>", lambda e: self.redraw())
        self.canvas.bind("<Motion>", self._motion)
        self.canvas.bind("<MouseWheel>", self._wheel)            # Windows
        self.canvas.bind("<Shift-MouseWheel>", self._shift_wheel)
        self.canvas.bind("<ButtonPress-1>", lambda e: self._edit(e, 1, True))
        self.canvas.bind("<B1-Motion>", lambda e: self._edit(e, 1, False))
        self.canvas.bind("<ButtonRelease-1>", self._edit_done)
        self.canvas.bind("<ButtonPress-3>", lambda e: self._edit(e, 3, True))
        self.canvas.bind("<B3-Motion>", lambda e: self._edit(e, 3, False))
        self.canvas.bind("<ButtonRelease-3>", self._edit_done)
        self.canvas.bind("<Button-4>", lambda e: self._zoom_by(1.15, e.x))  # Linux
        self.canvas.bind("<Button-5>", lambda e: self._zoom_by(1 / 1.15, e.x))

    def set_pattern(self, p):
        self.pattern = p
        self.redraw()

    def set_zoom(self, z):
        self.zoom = max(1.0, min(40.0, float(z)))
        self.redraw()

    def _zoom_by(self, f, x=None):
        self.set_zoom(self.zoom * f)

    def _wheel(self, e):
        if e.state & 0x0004:  # Ctrl+wheel = zoom
            self._zoom_by(1.15 if e.delta > 0 else 1 / 1.15)
        else:
            self.canvas.xview_scroll(-1 if e.delta > 0 else 1, "units")

    def _shift_wheel(self, e):
        self.canvas.xview_scroll(-3 if e.delta > 0 else 3, "units")

    def _phase_at(self, x):
        if not self.pattern:
            return None
        cx = self.canvas.canvasx(x) - self.LEFT
        n = int(cx // self.zoom) + 1
        return n if 1 <= n <= self.pattern.count else None

    def _lane_at(self, y):
        cy = self.canvas.canvasy(y)
        for ch, y0, y1 in self.lanes_geo:
            if y0 <= cy < y1:
                return ch, (1 if cy < (y0 + y1) / 2 else -1)
        return None, 0

    def _motion(self, e):
        n = self._phase_at(e.x)
        if self.on_hover:
            self.on_hover(n)
        if self.edit_mode and n != self.hover_n:
            self.hover_n = n
            self._draw_cursor()

    def _draw_cursor(self):
        c = self.canvas
        c.delete("cursor")
        if self.hover_n and self.pattern and self.lanes_geo:
            x0 = self.LEFT + (self.hover_n - 1) * self.zoom
            c.create_rectangle(x0, self.lanes_geo[0][1], x0 + max(self.zoom, 1),
                               self.lanes_geo[-1][2], outline="", fill="#2b3550", tags="cursor")
            c.tag_lower("cursor")

    def _edit(self, e, button, press):
        if not (self.edit_mode and self.pattern and self.on_edit):
            return
        n = self._phase_at(e.x)
        if press:
            self._edit_ch, self._edit_sign = self._lane_at(e.y)
        if n and getattr(self, "_edit_ch", None):
            self.on_edit(self._edit_ch, n, button, self._edit_sign, press)

    def _edit_done(self, e):
        if self.edit_mode and getattr(self, "_edit_ch", None) and self.on_edit_done:
            self.on_edit_done()
        self._edit_ch = None

    def redraw(self):
        c = self.canvas
        c.delete("all")
        p = self.pattern
        h = max(c.winfo_height(), 200)
        if not p:
            c.create_text(c.winfo_width() // 2, h // 2, text="Pick a preset and press Build",
                          fill=MUTED, font=("Segoe UI", 14))
            return
        lanes = CHANNELS
        z = self.zoom
        width = self.LEFT + p.count * z + 20
        lane_h = max(44, min(self.LANE_H * 1.6, (h - self.TOP - 10) / len(lanes)))
        c.configure(scrollregion=(0, 0, width, h))
        m = p.meta or {}
        teeth = m.get("teeth")
        # gap bands
        if teeth:
            real = teeth - m.get("missing", 0)
            for rev in range(m.get("revs", 1)):
                a = rev * teeth * 2 + real * 2 + 1
                b = rev * teeth * 2 + teeth * 2
                x0 = self.LEFT + (a - 1) * z
                x1 = self.LEFT + b * z
                c.create_rectangle(x0, self.TOP - 8, x1, h - 4, fill=GAP_FILL, outline="")
                c.create_text((x0 + x1) / 2, self.TOP - 18, text="GAP", fill=BAD,
                              font=("Segoe UI", 9, "bold"))
            # rev boundary
            if m.get("revs", 1) == 2:
                xr = self.LEFT + teeth * 2 * z
                c.create_line(xr, self.TOP - 8, xr, h - 4, fill=BORDER, dash=(4, 4))
                c.create_text(xr + 4, h - 14, text="360° · rev 2", fill=MUTED, anchor="w",
                              font=("Segoe UI", 9))
        # tooth ticks every 10 teeth
        if teeth:
            for rev in range(m.get("revs", 1)):
                for t in range(1, teeth - m.get("missing", 0) + 1):
                    if t == 1 or t % 10 == 0:
                        x = self.LEFT + (rev * teeth * 2 + (t - 1) * 2) * z
                        c.create_line(x, self.TOP - 4, x, self.TOP, fill=MUTED)
                        if z >= 2.5 or t == 1:
                            c.create_text(x + 2, self.TOP - 6, text=str(t), fill=MUTED, anchor="sw",
                                          font=("Segoe UI", 8))
        # lanes
        self.lanes_geo = [(ch, self.TOP + i * lane_h, self.TOP + (i + 1) * lane_h)
                          for i, ch in enumerate(lanes)]
        if self.edit_mode:
            self._draw_cursor()
        for i, ch in enumerate(lanes):
            y0 = self.TOP + i * lane_h
            mid = y0 + lane_h / 2
            amp = lane_h * 0.36
            col = LANE_COLORS[ch]
            used = any(p.level(ch, n) for n in range(1, p.count + 1))
            c.create_line(self.LEFT, mid, width - 10, mid, fill="#232733")
            lbl = ch + ("  AC" if ch not in DIGITAL else "  DC")
            c.create_text(10, mid, text=lbl, anchor="w", fill=col if used else "#4a5163",
                          font=("Segoe UI", 10, "bold"))
            pts = []
            if ch in DIGITAL:
                prev = None
                for n in range(1, p.count + 1):
                    lv = p.level(ch, n)
                    y = mid - amp if lv else mid + amp
                    x0 = self.LEFT + (n - 1) * z
                    if prev is not None and prev != y:
                        pts += [x0, prev]
                    pts += [x0, y, x0 + z, y]
                    prev = y
            else:
                steps = max(2, min(12, int(z / 1.5)))
                for n in range(1, p.count + 1):
                    lv = p.level(ch, n)
                    x0 = self.LEFT + (n - 1) * z
                    for k in range(steps + 1):
                        f = k / steps
                        y = mid - lv * amp * math.sin(math.pi * f)
                        pts += [x0 + f * z, y]
            if len(pts) >= 4 and used:
                c.create_line(*pts, fill=col, width=1.6 if z > 3 else 1.2)
            elif not used:
                c.create_line(self.LEFT, mid, width - 10, mid, fill="#2c3240")
        # cam marker
        if m.get("cam") and m.get("cam_tooth"):
            ph = (m["cam_tooth"] - 1) * 2 + 1
            x = self.LEFT + ph * z
            c.create_line(x, self.TOP - 8, x, h - 4, fill=CAM_LINE, width=1.5, dash=(6, 3))
            c.create_text(x + 6, h - 32, text="CAM edge · tooth %d" % m["cam_tooth"], fill=CAM_LINE,
                          anchor="w", font=("Segoe UI", 9, "bold"))


class App(ctk.CTk):
    def __init__(self):
        ctk.set_appearance_mode("dark")
        ctk.set_default_color_theme("blue")
        super().__init__()
        self.title("%s  ·  MST-9000 pattern generator" % APP_NAME)
        self.geometry("1500x860")
        self.minsize(1180, 720)
        self.configure(fg_color=BG)
        self.pattern = None
        self.mst = MST()
        self.uiq = queue.Queue()
        self.live_on = False
        self._build_ui()
        self.apply_preset(list(PRESETS)[0])
        self.build()
        self.after(100, self._pump)
        self.after(600, self.check_mst)

    # ---------------- layout ----------------
    def _build_ui(self):
        f_title = ctk.CTkFont(size=20, weight="bold")
        # header
        hdr = ctk.CTkFrame(self, fg_color=BG, height=56)
        hdr.pack(fill="x", padx=18, pady=(14, 6))
        ctk.CTkLabel(hdr, text="◆", text_color=ACCENT, font=ctk.CTkFont(size=22)).pack(side="left")
        ctk.CTkLabel(hdr, text=" " + APP_NAME, font=f_title, text_color=TEXT).pack(side="left")
        ctk.CTkLabel(hdr, text="   MST-9000 crank / cam simulator", text_color=MUTED,
                     font=ctk.CTkFont(size=13)).pack(side="left", pady=(4, 0))
        self.pill_scope = self._pill(hdr, "Scope: idle", MUTED)
        self.pill_scope.pack(side="right", padx=(8, 0))
        self.pill_mst = self._pill(hdr, "MST: checking…", MUTED)
        self.pill_mst.pack(side="right")
        ctk.CTkButton(hdr, text="Save .bin", width=96, height=30, fg_color="#262b36",
                      hover_color="#323846", command=self.save_bin).pack(side="right", padx=(0, 16))
        ctk.CTkButton(hdr, text="Open .bin", width=96, height=30, fg_color="#262b36",
                      hover_color="#323846", command=self.open_bin).pack(side="right", padx=(0, 8))

        body = ctk.CTkFrame(self, fg_color=BG)
        body.pack(fill="both", expand=True, padx=18, pady=(0, 16))
        body.grid_columnconfigure(1, weight=1)
        body.grid_rowconfigure(0, weight=1)

        # ---- left: pattern
        left = ctk.CTkScrollableFrame(body, fg_color=BG, width=320)
        left.grid(row=0, column=0, sticky="ns", padx=(0, 12))
        pc = Card(left, "Pattern")
        pc.pack(fill="x", pady=(0, 12))
        self.preset = ctk.CTkOptionMenu(pc, values=list(PRESETS), command=self.apply_preset,
                                        dynamic_resizing=False, width=280, height=34,
                                        fg_color="#262b36", button_color="#2f3542",
                                        button_hover_color="#394052")
        self.preset.pack(fill="x", padx=16, pady=(4, 6))
        self.note = ctk.CTkLabel(pc, text="", text_color=MUTED, wraplength=280, justify="left",
                                 font=ctk.CTkFont(size=12))
        self.note.pack(fill="x", padx=16, pady=(0, 10))

        wc = Card(left, "Crank wheel")
        wc.pack(fill="x", pady=(0, 12))
        self.v_teeth = self._field(wc, "Teeth (incl. missing)", "60")
        self.v_missing = self._field(wc, "Missing teeth", "2")
        self.v_crank = self._choice(wc, "Crank output", CHANNELS, "CH3")
        self.v_invert = ctk.CTkSwitch(wc, text="Invert AC polarity", progress_color=ACCENT,
                                      command=self._custom)
        self.v_invert.pack(anchor="w", padx=16, pady=(4, 14))

        cc = Card(left, "Cam")
        cc.pack(fill="x", pady=(0, 12))
        self.v_cam = self._choice(cc, "Cam output", ["none"] + CHANNELS, "CH4")
        self.v_camtooth = self._field(cc, "Cam edge on crank tooth", "48")
        self.v_camwidth = self._field(cc, "Cam width, teeth (square only)", "1")

        self.btn_build = ctk.CTkButton(left, text="Build pattern", height=42, corner_radius=10,
                                       fg_color=ACCENT, hover_color="#3d74e0",
                                       font=ctk.CTkFont(size=14, weight="bold"), command=self.build)
        self.btn_build.pack(fill="x", pady=(0, 10))

        # ---- center: waveform
        center = ctk.CTkFrame(body, fg_color=BG)
        center.grid(row=0, column=1, sticky="nsew")
        center.grid_rowconfigure(1, weight=1)
        center.grid_columnconfigure(0, weight=1)
        stats = ctk.CTkFrame(center, fg_color=BG)
        stats.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        self.s_phases = self._stat(stats, "Phases", "—")
        self.s_teeth = self._stat(stats, "Teeth / rev", "—")
        self.s_cycle = self._stat(stats, "Cycle", "—")
        self.s_cam = self._stat(stats, "Cam edge", "—")
        self.s_used = self._stat(stats, "Memory used", "—")
        self.wave = Waveform(center, on_hover=self._hover)
        self.wave.grid(row=1, column=0, sticky="nsew")
        self.wave.on_edit = self.edit_at
        self.wave.on_edit_done = self.edit_done
        tb = ctk.CTkFrame(center, fg_color=CARD, corner_radius=12, border_width=1, border_color=BORDER)
        tb.grid(row=2, column=0, sticky="ew", pady=(8, 0))
        r1 = ctk.CTkFrame(tb, fg_color=CARD)
        r1.pack(fill="x", padx=10, pady=(8, 4))
        self.edit_sw = ctk.CTkSwitch(r1, text="Edit", progress_color=WARN, command=self.toggle_edit,
                                     font=ctk.CTkFont(weight="bold"))
        self.edit_sw.pack(side="left", padx=(4, 10))
        self.brush = ctk.CTkSegmentedButton(r1, values=["Cycle", "+", "−", "Erase"],
                                            selected_color=WARN, selected_hover_color="#d98e14",
                                            text_color="#ffffff")
        self.brush.set("Cycle")
        self.brush.pack(side="left")
        self._sep(r1)
        self.btn_undo = ctk.CTkButton(r1, text="↶ Undo", width=74, height=28, fg_color="#262b36",
                                      hover_color="#323846", command=self.undo)
        self.btn_undo.pack(side="left")
        self.btn_redo = ctk.CTkButton(r1, text="↷ Redo", width=74, height=28, fg_color="#262b36",
                                      hover_color="#323846", command=self.redo)
        self.btn_redo.pack(side="left", padx=(6, 0))
        self._sep(r1)
        ctk.CTkLabel(r1, text="Phases", text_color=MUTED).pack(side="left", padx=(0, 6))
        self.v_phases = ctk.CTkEntry(r1, width=64, height=28, fg_color="#14171d", border_color=BORDER)
        self.v_phases.pack(side="left")
        self.v_phases.bind("<Return>", lambda e: self.set_phases())
        ctk.CTkButton(r1, text="Set", width=44, height=28, fg_color="#262b36", hover_color="#323846",
                      command=self.set_phases).pack(side="left", padx=(6, 0))
        r2 = ctk.CTkFrame(tb, fg_color=CARD)
        r2.pack(fill="x", padx=10, pady=(0, 8))
        ctk.CTkLabel(r2, text="Channel", text_color=MUTED).pack(side="left", padx=(4, 6))
        self.tool_ch = ctk.CTkOptionMenu(r2, values=CHANNELS, width=74, height=28,
                                         fg_color="#262b36", button_color="#2f3542")
        self.tool_ch.set("CH4")
        self.tool_ch.pack(side="left")
        ctk.CTkButton(r2, text="◀ 1", width=48, height=28, fg_color="#262b36", hover_color="#323846",
                      command=lambda: self.shift_lane(-1)).pack(side="left", padx=(8, 0))
        ctk.CTkButton(r2, text="1 ▶", width=48, height=28, fg_color="#262b36", hover_color="#323846",
                      command=lambda: self.shift_lane(1)).pack(side="left", padx=(6, 0))
        ctk.CTkButton(r2, text="◀ tooth", width=66, height=28, fg_color="#262b36",
                      hover_color="#323846",
                      command=lambda: self.shift_lane(-2)).pack(side="left", padx=(6, 0))
        ctk.CTkButton(r2, text="tooth ▶", width=66, height=28, fg_color="#262b36",
                      hover_color="#323846",
                      command=lambda: self.shift_lane(2)).pack(side="left", padx=(6, 0))
        ctk.CTkButton(r2, text="Clear", width=60, height=28, fg_color="#3a2328", hover_color="#4a2a31",
                      text_color="#ffb3b3", command=self.clear_lane).pack(side="left", padx=(8, 0))
        self._sep(r2)
        ctk.CTkLabel(r2, text="Zoom", text_color=MUTED).pack(side="left", padx=(0, 6))
        self.zoom = ctk.CTkSlider(r2, from_=1, to=40, number_of_steps=78, width=150,
                                  command=lambda v: self.wave.set_zoom(v), progress_color=ACCENT)
        self.zoom.set(4)
        self.zoom.pack(side="left")
        ctk.CTkButton(r2, text="Fit", width=44, height=28, fg_color="#262b36", hover_color="#323846",
                      command=self.fit).pack(side="left", padx=(8, 0))
        self.hover_lbl = ctk.CTkLabel(center, text="Ctrl + wheel to zoom · wheel to scroll · "
                                      "turn on Edit to draw", text_color=MUTED)
        self.hover_lbl.grid(row=3, column=0, sticky="e", pady=(6, 0))
        self.bind_all("<Control-z>", lambda e: self.undo())
        self.bind_all("<Control-y>", lambda e: self.redo())
        self.undo_stack, self.redo_stack = [], []

        # ---- right: device + live + log
        right = ctk.CTkFrame(body, fg_color=BG, width=330)
        right.grid(row=0, column=2, sticky="ns", padx=(12, 0))
        right.grid_propagate(False)
        dc = Card(right, "MST-9000 over USB")
        dc.pack(fill="x", pady=(0, 12))
        dev_row = ctk.CTkFrame(dc, fg_color=CARD)
        dev_row.pack(fill="x", padx=16, pady=(4, 4))
        ctk.CTkLabel(dev_row, text="CH341 device #", text_color=MUTED).pack(side="left")
        self.dev_pick = ctk.CTkOptionMenu(dev_row, values=["0", "1", "2", "3"], width=60, height=28,
                                          fg_color="#262b36", button_color="#2f3542",
                                          command=self.set_dev_index)
        self.dev_pick.set("0")
        self.dev_pick.pack(side="right")
        ctk.CTkButton(dev_row, text="Scan", width=52, height=28, fg_color="#262b36",
                      hover_color="#323846",
                      command=lambda: self.run_bg(self.do_scan)).pack(side="right", padx=(0, 6))
        self.btn_write = ctk.CTkButton(dc, text="Write to MST", height=42, corner_radius=10,
                                       fg_color=GOOD, hover_color="#27ae60", text_color="#06210f",
                                       font=ctk.CTkFont(size=14, weight="bold"),
                                       command=lambda: self.run_bg(self.do_write))
        self.btn_write.pack(fill="x", padx=16, pady=(4, 8))
        r2 = ctk.CTkFrame(dc, fg_color=CARD)
        r2.pack(fill="x", padx=16)
        ctk.CTkButton(r2, text="Read", height=34, fg_color="#262b36", hover_color="#323846",
                      command=lambda: self.run_bg(self.do_read)).pack(side="left", expand=True,
                                                                     fill="x", padx=(0, 5))
        ctk.CTkButton(r2, text="Verify", height=34, fg_color="#262b36", hover_color="#323846",
                      command=lambda: self.run_bg(self.do_verify)).pack(side="left", expand=True,
                                                                       fill="x", padx=(5, 0))
        ctk.CTkButton(dc, text="Probe pins (watch for 10 s)", height=30, fg_color="#262b36",
                      hover_color="#323846",
                      command=lambda: self.run_bg(self.do_probe)).pack(fill="x", padx=16, pady=(8, 0))
        ctk.CTkButton(dc, text="Dump raw EEPROM → .bin", height=30, fg_color="#262b36",
                      hover_color="#323846",
                      command=lambda: self.run_bg(self.do_dump)).pack(fill="x", padx=16, pady=(6, 0))
        self.progress = ctk.CTkProgressBar(dc, progress_color=ACCENT, height=6)
        self.progress.set(0)
        self.progress.pack(fill="x", padx=16, pady=(12, 6))
        self.dev_status = ctk.CTkLabel(dc, text="", text_color=MUTED, wraplength=290, justify="left")
        self.dev_status.pack(fill="x", padx=16, pady=(0, 14))

        lc = Card(right, "Live · Siglent scope")
        lc.pack(fill="x", pady=(0, 12))
        self.rpm_lbl = ctk.CTkLabel(lc, text="— —", font=ctk.CTkFont(size=44, weight="bold"),
                                    text_color=TEXT)
        self.rpm_lbl.pack(anchor="w", padx=16)
        ctk.CTkLabel(lc, text="RPM from crank tooth rate", text_color=MUTED,
                     font=ctk.CTkFont(size=12)).pack(anchor="w", padx=16, pady=(0, 8))
        self.live_rows = {}
        for key, label in (("tooth", "Tooth rate"), ("camrpm", "RPM from cam"),
                           ("sync", "Crank / cam ratio"), ("vpp", "Crank amplitude")):
            r = ctk.CTkFrame(lc, fg_color=CARD)
            r.pack(fill="x", padx=16, pady=1)
            ctk.CTkLabel(r, text=label, text_color=MUTED).pack(side="left")
            v = ctk.CTkLabel(r, text="—", text_color=TEXT, font=ctk.CTkFont(weight="bold"))
            v.pack(side="right")
            self.live_rows[key] = v
        cfg = ctk.CTkFrame(lc, fg_color=CARD)
        cfg.pack(fill="x", padx=16, pady=(10, 4))
        self.v_ip = ctk.CTkEntry(cfg, width=130, height=30)
        self.v_ip.insert(0, "192.168.128.185")
        self.v_ip.pack(side="left")
        self.v_sc_crank = ctk.CTkOptionMenu(cfg, values=["C1", "C2", "C3", "C4"], width=62, height=30,
                                            fg_color="#262b36", button_color="#2f3542")
        self.v_sc_crank.set("C1")
        self.v_sc_crank.pack(side="left", padx=6)
        self.v_sc_cam = ctk.CTkOptionMenu(cfg, values=["C1", "C2", "C3", "C4", "off"], width=62,
                                          height=30, fg_color="#262b36", button_color="#2f3542")
        self.v_sc_cam.set("C2")
        self.v_sc_cam.pack(side="left")
        ctk.CTkLabel(lc, text="scope IP · crank ch · cam ch", text_color=MUTED,
                     font=ctk.CTkFont(size=11)).pack(anchor="w", padx=16)
        self.live_switch = ctk.CTkSwitch(lc, text="Live readout", progress_color=GOOD,
                                         command=self.toggle_live)
        self.live_switch.pack(anchor="w", padx=16, pady=(8, 14))

        gc = Card(right, "Log")
        gc.pack(fill="both", expand=True)
        self.log_box = ctk.CTkTextbox(gc, fg_color="#14171d", text_color="#c9cfdb",
                                      font=ctk.CTkFont(family="Consolas", size=11), wrap="word")
        self.log_box.pack(fill="both", expand=True, padx=12, pady=(0, 12))

    def _pill(self, master, text, color):
        return ctk.CTkLabel(master, text="●  " + text, text_color=color, fg_color=PANEL,
                            corner_radius=12, padx=12, height=28)

    def _set_pill(self, pill, text, color):
        pill.configure(text="●  " + text, text_color=color)

    def _field(self, master, label, default):
        ctk.CTkLabel(master, text=label, text_color=MUTED, font=ctk.CTkFont(size=12)).pack(
            anchor="w", padx=16)
        e = ctk.CTkEntry(master, height=32, fg_color="#14171d", border_color=BORDER)
        e.insert(0, default)
        e.pack(fill="x", padx=16, pady=(2, 8))
        e.bind("<KeyRelease>", lambda ev: self._custom())
        return e

    def _choice(self, master, label, values, default):
        ctk.CTkLabel(master, text=label, text_color=MUTED, font=ctk.CTkFont(size=12)).pack(
            anchor="w", padx=16)
        seg = ctk.CTkSegmentedButton(master, values=values, selected_color=ACCENT,
                                     selected_hover_color="#3d74e0", command=lambda v: self._custom())
        seg.set(default)
        seg.pack(fill="x", padx=16, pady=(2, 8))
        return seg

    def _stat(self, master, label, value):
        f = ctk.CTkFrame(master, fg_color=CARD, corner_radius=12, border_width=1, border_color=BORDER)
        f.pack(side="left", expand=True, fill="x", padx=(0, 8))
        ctk.CTkLabel(f, text=label, text_color=MUTED, font=ctk.CTkFont(size=11)).pack(
            anchor="w", padx=12, pady=(8, 0))
        v = ctk.CTkLabel(f, text=value, text_color=TEXT, font=ctk.CTkFont(size=18, weight="bold"))
        v.pack(anchor="w", padx=12, pady=(0, 8))
        return v

    # ---------------- helpers ----------------
    def log(self, msg, color=None):
        ts = time.strftime("%H:%M:%S")
        self.log_box.insert("end", "%s  %s\n" % (ts, msg))
        self.log_box.see("end")

    def _pump(self):
        try:
            while True:
                fn = self.uiq.get_nowait()
                fn()
        except queue.Empty:
            pass
        self.after(80, self._pump)

    def ui(self, fn):
        self.uiq.put(fn)

    def run_bg(self, fn):
        threading.Thread(target=fn, daemon=True).start()

    def _custom(self):
        if self.preset.get() != "Custom" and not getattr(self, "_applying", False):
            self.preset.set("Custom")
            self.note.configure(text="Custom settings. Press Build to see them.")

    def apply_preset(self, name):
        cfg = PRESETS.get(name)
        if not cfg:
            return
        self._applying = True
        for entry, val in ((self.v_teeth, cfg["teeth"]), (self.v_missing, cfg["missing"]),
                           (self.v_camtooth, cfg["cam_tooth"]), (self.v_camwidth, cfg["cam_width"])):
            entry.delete(0, "end")
            entry.insert(0, str(val))
        self.v_crank.set(cfg["crank"])
        self.v_cam.set(cfg["cam"] or "none")
        if cfg["invert"]:
            self.v_invert.select()
        else:
            self.v_invert.deselect()
        self.preset.set(name)
        self.note.configure(text=cfg["note"])
        self._applying = False
        if self.pattern is not None:
            self.build()

    def build(self):
        try:
            cam = self.v_cam.get()
            p = build_pattern(self.v_teeth.get(), self.v_missing.get(), self.v_crank.get(),
                              "" if cam == "none" else cam, self.v_camtooth.get() or 1,
                              self.v_camwidth.get() or 1, bool(self.v_invert.get()))
            if cam != "none" and cam == self.v_crank.get():
                raise ValueError("crank and cam can't share one output")
        except Exception as e:
            self.log("Build: %s" % e)
            self.dev_status.configure(text=str(e), text_color=BAD)
            return
        self.set_pattern(p, "Built: %s" % self.preset.get())

    def set_pattern(self, p, msg):
        if self.pattern is not None:
            self.push_undo()
        self.pattern = p
        self.wave.set_pattern(p)
        self._update_stats()
        self.log(msg + "  (%d phases)" % p.count)
        self.fit()

    def _update_stats(self):
        p = self.pattern
        m = p.meta or {}
        self.s_phases.configure(text=str(p.count))
        self.v_phases.delete(0, "end")
        self.v_phases.insert(0, str(p.count))
        if m.get("teeth"):
            self.s_teeth.configure(text="%d-%d" % (m["teeth"], m["missing"]))
            self.s_cycle.configure(text="%d°" % (360 * m["revs"]))
        else:
            self.s_teeth.configure(text="—")
            self.s_cycle.configure(text="—")
        self.s_cam.configure(text=("tooth %d" % m["cam_tooth"]) if m.get("cam_tooth") else "—")
        self.s_used.configure(text="%d%%" % round(100 * p.count / MAX_PHASE))
        if m.get("cam_tooth"):  # keep the builder settings in step with hand edits
            self.v_camtooth.delete(0, "end")
            self.v_camtooth.insert(0, str(m["cam_tooth"]))

    def fit(self):
        if not self.pattern:
            return
        w = max(self.wave.canvas.winfo_width(), 600) - Waveform.LEFT - 30
        z = max(1.0, min(40.0, w / self.pattern.count))
        self.zoom.set(z)
        self.wave.set_zoom(z)
        self.wave.canvas.xview_moveto(0)

    def _hover(self, n):
        p = self.pattern
        if not n or not p:
            return
        m = p.meta or {}
        txt = "phase %d" % n
        if m.get("teeth"):
            slot = (n - 1) // 2
            rev, t = divmod(slot, m["teeth"])
            real = m["teeth"] - m["missing"]
            where = ("tooth %d" % (t + 1)) if t < real else "gap"
            txt += "  ·  rev %d  ·  %s  ·  %.1f°" % (rev + 1, where, (n - 1) * 360.0 / (m["teeth"] * 2))
        self.hover_lbl.configure(text=txt)

    # ---------------- editing ----------------
    def _sep(self, master):
        ctk.CTkFrame(master, width=1, height=22, fg_color=BORDER).pack(side="left", padx=12)

    def toggle_edit(self):
        on = bool(self.edit_sw.get())
        self.wave.edit_mode = on
        self.wave.canvas.configure(cursor="pencil" if on else "")
        self.hover_lbl.configure(text="Edit: click / drag to draw · right-click erases · Ctrl+Z undo"
                                 if on else "Ctrl + wheel to zoom · wheel to scroll · turn on Edit to draw")
        self.wave.redraw()

    def push_undo(self):
        if self.pattern:
            self.undo_stack.append(self.pattern.copy())
            self.undo_stack = self.undo_stack[-100:]
            self.redo_stack.clear()

    def undo(self):
        if self.undo_stack and self.pattern:
            self.redo_stack.append(self.pattern.copy())
            self._restore(self.undo_stack.pop(), "Undo")

    def redo(self):
        if self.redo_stack and self.pattern:
            self.undo_stack.append(self.pattern.copy())
            self._restore(self.redo_stack.pop(), "Redo")

    def _restore(self, p, what):
        self.pattern = p
        self.wave.set_pattern(p)
        self._update_stats()
        self.log(what)

    def _mark_edited(self):
        if not self.preset.get().startswith("Custom"):
            self.preset.set("Custom")
        self.note.configure(text="Edited by hand. Save .bin to keep it.")

    def edit_at(self, ch, n, button, sign, press):
        p = self.pattern
        if press:
            self.push_undo()
            self._last_cycle = None
            cur = p.level(ch, n)
            brush = "Erase" if button == 3 else self.brush.get()
            if ch in DIGITAL:
                self._target = 0 if button == 3 else (0 if brush in ("−", "Erase") else
                                                      (1 if brush == "+" else (0 if cur else 1)))
            else:
                if brush == "Cycle":
                    self._target = "uncycle" if cur else "cycle"
                elif brush == "+":
                    self._target = 1
                elif brush == "−":
                    self._target = -1
                else:
                    self._target = 0
        t = self._target
        if ch in DIGITAL:
            p.set_level(ch, n, t)
        elif t == "cycle":
            if self._last_cycle is None or abs(n - self._last_cycle) >= 2:
                p.set_level(ch, n, 1)
                if n < p.count:
                    p.set_level(ch, n + 1, -1)
                self._last_cycle = n
        elif t == "uncycle":
            p.set_level(ch, n, 0)
            if n < p.count and p.level(ch, n + 1) < 0:
                p.set_level(ch, n + 1, 0)
        else:
            p.set_level(ch, n, t)
        self.wave.redraw()

    def edit_done(self):
        if self.pattern:
            self.pattern.meta = guess_meta(self.pattern)
            self._mark_edited()
            self.wave.redraw()
            self._update_stats()

    def set_phases(self):
        if not self.pattern:
            return
        try:
            n = int(self.v_phases.get())
        except ValueError:
            return
        self.push_undo()
        self.pattern.resize(n)
        self.pattern.meta = guess_meta(self.pattern)
        self._mark_edited()
        self.wave.set_pattern(self.pattern)
        self._update_stats()
        self.log("Phases set to %d" % self.pattern.count)

    def shift_lane(self, k):
        if not self.pattern:
            return
        ch = self.tool_ch.get()
        self.push_undo()
        self.pattern.shift(ch, k)
        self.pattern.meta = guess_meta(self.pattern)
        self._mark_edited()
        self.wave.redraw()
        self._update_stats()
        self.log("%s shifted %+d phase%s" % (ch, k, "" if abs(k) == 1 else "s"))

    def clear_lane(self):
        if not self.pattern:
            return
        ch = self.tool_ch.get()
        self.push_undo()
        for n in range(1, self.pattern.count + 1):
            self.pattern.set_level(ch, n, 0)
        self.pattern.meta = guess_meta(self.pattern)
        self._mark_edited()
        self.wave.redraw()
        self._update_stats()
        self.log("%s cleared" % ch)

    # ---------------- files ----------------
    def open_bin(self):
        path = filedialog.askopenfilename(filetypes=[("MST pattern", "*.bin"), ("All files", "*.*")])
        if not path:
            return
        try:
            p = Pattern.from_bytes(open(path, "rb").read())
            p.meta = guess_meta(p)
            self.preset.set("Custom")
            self.note.configure(text="Loaded " + os.path.basename(path))
            self.set_pattern(p, "Opened %s" % os.path.basename(path))
        except Exception as e:
            self.log("Open failed: %s" % e)

    def save_bin(self):
        if not self.pattern:
            return
        path = filedialog.asksaveasfilename(defaultextension=".bin",
                                            filetypes=[("MST pattern", "*.bin")],
                                            initialfile="pattern.bin")
        if path:
            open(path, "wb").write(self.pattern.to_bytes())
            self.log("Saved %s" % path)

    # ---------------- MST device ----------------
    def check_mst(self):
        def work():
            ok = self.mst.present()
            self.ui(lambda: self._set_pill(self.pill_mst, "MST: connected" if ok else
                                           ("MST: no driver" if not self.mst.dll else "MST: not found"),
                                           GOOD if ok else (WARN if not self.mst.dll else MUTED)))
            if not self.mst.dll and self.mst.error:
                self.ui(lambda: self.log(self.mst.error))
        self.run_bg(work)
        self.after(5000, self.check_mst)

    def _dev(self, text, color=MUTED, prog=None):
        def f():
            self.dev_status.configure(text=text, text_color=color)
            if prog is not None:
                self.progress.set(prog)
        self.ui(f)

    def set_dev_index(self, val):
        try:
            self.mst.dev_index = int(val)
        except (ValueError, TypeError):
            self.mst.dev_index = 0
        self.log("CH341 device # set to %d" % self.mst.dev_index)

    def do_scan(self):
        self._dev("Scanning CH341 devices 0-3\u2026", ACCENT, 0.3)
        found = self.mst.scan()
        if found:
            self.mst.dev_index = found[0]
            self.ui(lambda: self.dev_pick.set(str(found[0])))
            self._dev("CH341 found at #%s \u2014 using #%d" % (", ".join(map(str, found)), found[0]), GOOD, 1.0)
        else:
            self._dev("No CH341 found (0-3). Check USB cable + CH341PAR driver.", BAD, 1.0)

    def do_write(self):
        if not self.pattern:
            return
        data = self.pattern.to_bytes()
        try:
            self._dev("Writing %d phases…" % self.pattern.count, ACCENT, 0.2)
            self.mst.write(data)
            self._dev("Verifying…", ACCENT, 0.7)
            time.sleep(0.6)  # let the 24C16 finish its write cycle before read-back (kills false verify fails)
            back = self.mst.read()
            if back[:END_OFS + 2] == data[:END_OFS + 2]:
                self._dev("Written and verified ✓  On the MST: F1 → READ → OUT", GOOD, 1.0)
                self.ui(lambda: self.log("MST write OK, verified"))
            else:
                bad = sum(1 for a, b in zip(back[:END_OFS + 2], data[:END_OFS + 2]) if a != b)
                self._dev("Verify FAILED (%d bytes differ)" % bad, BAD, 1.0)
                self.ui(lambda: self.log("MST verify failed: %d bytes differ" % bad))
        except Exception as e:
            msg = str(e)
            self._dev(msg, BAD, 0)
            self.ui(lambda: self.log("Write: " + msg))

    def do_read(self):
        try:
            self._dev("Reading MST…", ACCENT, 0.4)
            data = self.mst.read()
            p = Pattern.from_bytes(data)
            p.meta = guess_meta(p)
            self._dev("Read %d phases from the MST" % p.count, GOOD, 1.0)
            self.ui(lambda: (self.preset.set("Custom"),
                             self.note.configure(text="Pattern read from the MST"),
                             self.set_pattern(p, "Read from MST")))
        except Exception as e:
            msg = str(e)
            self._dev(msg, BAD, 0)
            self.ui(lambda: self.log("Read: " + msg))

    def do_dump(self):
        """Read all 2048 EEPROM bytes exactly as stored (no re-encoding) and save them,
        so the raw chip contents can be inspected byte-for-byte."""
        try:
            self._dev("Dumping raw EEPROM…", ACCENT, 0.4)
            data = self.mst.read()
            out = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                               "eeprom_dump_%s.bin" % time.strftime("%H%M%S"))
            with open(out, "wb") as f:
                f.write(data)
            nonff = sum(1 for b in data if b != 0xFF)
            self._dev("Raw dump saved: %s (%d/%d bytes non-FF)" % (os.path.basename(out),
                      nonff, len(data)), GOOD, 1.0)
            self.ui(lambda: self.log("Raw EEPROM dump -> %s  (%d bytes, %d non-FF)"
                                     % (out, len(data), nonff)))
        except Exception as e:
            msg = str(e)
            self._dev(msg, BAD, 0)
            self.ui(lambda: self.log("Dump: " + msg))

    def do_verify(self):
        if not self.pattern:
            return
        try:
            self._dev("Comparing…", ACCENT, 0.5)
            back = self.mst.read()
            data = self.pattern.to_bytes()
            same = back[:END_OFS + 2] == data[:END_OFS + 2]
            self._dev("MST matches this pattern ✓" if same else "MST holds a DIFFERENT pattern",
                      GOOD if same else WARN, 1.0)
            self.ui(lambda: self.log("Verify: " + ("match" if same else "different")))
        except Exception as e:
            msg = str(e)
            self._dev(msg, BAD, 0)
            self.ui(lambda: self.log("Verify: " + msg))

    PIN_NAMES = {0: "D0", 1: "D1", 2: "D2", 3: "D3", 4: "D4", 5: "D5", 6: "D6", 7: "D7",
                 8: "ERR#", 9: "PEMP", 10: "INT#", 11: "SLCT", 13: "WAIT#", 14: "DATAS#",
                 15: "ADDRS#", 23: "SDA"}

    def do_probe(self):
        """Read-only: sample the CH341 pins for 10 s and report which ones are wired / change.
        Press MST buttons or turn the knob while it runs."""
        try:
            self._dev("Probing pins… press MST buttons / turn the knob", ACCENT, 0)
            first = self.mst.inputs()
            seen_hi, seen_lo = 0, 0xFFFFFFFF
            t0 = time.time()
            while time.time() - t0 < 10:
                v = self.mst.inputs()
                seen_hi |= v
                seen_lo &= v
                self._dev("Probing… %d s" % (10 - int(time.time() - t0)), ACCENT, (time.time() - t0) / 10)
                time.sleep(0.05)
            changed = seen_hi ^ seen_lo
            lines = []
            for bit, name in self.PIN_NAMES.items():
                state = "toggles" if changed >> bit & 1 else ("high" if first >> bit & 1 else "low")
                lines.append("%s=%s" % (name, state))
            txt = "Pins: " + ", ".join(lines)
            self.ui(lambda: self.log(txt))
            n = bin(changed & 0x80EFFF).count("1")
            self._dev("Done. %d pin(s) changed while probing (see log)" % n, GOOD, 1.0)
        except Exception as e:
            msg = str(e)
            self._dev(msg, BAD, 0)
            self.ui(lambda: self.log("Probe: " + msg))

    # ---------------- live scope ----------------
    def toggle_live(self):
        self.live_on = bool(self.live_switch.get())
        if self.live_on:
            self.log("Live readout from scope %s" % self.v_ip.get())
            self.run_bg(self._live_loop)
        else:
            self._set_pill(self.pill_scope, "Scope: idle", MUTED)

    def _live_loop(self):
        hist = []
        while self.live_on:
            ip = self.v_ip.get().strip()
            crank_ch, cam_ch = self.v_sc_crank.get(), self.v_sc_cam.get()
            m = (self.pattern.meta if self.pattern else {}) or {}
            teeth = m.get("teeth") or 60
            try:
                sc = Scope(ip)
                f = sc.freq(crank_ch)
                vpp = sc.pkpk(crank_ch)
                fc = sc.freq(cam_ch) if cam_ch != "off" else None
                rpm = f * 60.0 / teeth if f else None
                if rpm and not 5 <= rpm <= 20000:   # outside any engine speed: noise / no signal
                    rpm, f = None, None
                    hist = []
                if rpm:
                    hist = (hist + [rpm])[-5:]
                    rpm = statistics.median(hist)
                cam_rpm = fc * 120.0 if fc else None
                if cam_rpm and not 5 <= cam_rpm <= 20000:
                    cam_rpm = None
                ratio = None
                if rpm and cam_rpm:
                    ratio = cam_rpm / rpm

                def upd(rpm=rpm, f=f, vpp=vpp, cam_rpm=cam_rpm, ratio=ratio):
                    self._set_pill(self.pill_scope, "Scope: live", GOOD)
                    self.rpm_lbl.configure(text=("%0.0f" % rpm) if rpm else "no signal",
                                           text_color=TEXT if rpm else MUTED)
                    self.live_rows["tooth"].configure(text=("%0.1f Hz" % f) if f else "—")
                    self.live_rows["camrpm"].configure(text=("%0.0f" % cam_rpm) if cam_rpm else "—")
                    if ratio:
                        ok = abs(ratio - 1) < 0.05
                        self.live_rows["sync"].configure(text=("%0.2f  ✓" % ratio) if ok else
                                                         ("%0.2f  check" % ratio),
                                                         text_color=GOOD if ok else WARN)
                    else:
                        self.live_rows["sync"].configure(text="—", text_color=TEXT)
                    self.live_rows["vpp"].configure(text=("%0.2f Vpp" % vpp) if vpp else "—")
                self.ui(upd)
            except Exception as e:
                err = str(e)
                def off():
                    self._set_pill(self.pill_scope, "Scope: offline", BAD)
                    self.rpm_lbl.configure(text="— —", text_color=MUTED)
                    for v in self.live_rows.values():
                        v.configure(text="—", text_color=TEXT)
                self.ui(off)
                hist = []
                time.sleep(1.5)
            time.sleep(0.6)


def guess_meta(p):
    """Recover wheel info from a pattern made of 2-phase tooth slots (for display only)."""
    meta = {}
    for ch in CHANNELS:
        starts = [n for n in range(1, p.count + 1)
                  if p.level(ch, n) > 0 and (n == 1 or p.level(ch, n - 1) <= 0)]
        if len(starts) > 20:
            gaps = [b - a for a, b in zip(starts, starts[1:])]
            gaps.append(starts[0] + p.count - starts[-1])  # wrap-around (gap at the end)
            big = [g for g in gaps if g > 2]
            if big:
                slots = p.count // 2
                revs = max(1, len(big))
                teeth = slots // revs
                missing = max(1, big[0] // 2 - 1)
                meta = dict(teeth=teeth, missing=missing, revs=revs, crank=ch, cam=None, cam_tooth=None)
                break
    if meta:
        for ch in CHANNELS:
            if ch == meta["crank"]:
                continue
            hits = [n for n in range(1, p.count + 1) if p.level(ch, n)]
            if hits and len(hits) < 20:
                meta["cam"] = ch
                first = hits[0] if ch not in DIGITAL else hits[-1] - 1
                meta["cam_tooth"] = (first - 1) // 2 + 1
                break
    return meta


if __name__ == "__main__":
    app = App()
    if "--screenshot" in sys.argv:
        out = sys.argv[sys.argv.index("--screenshot") + 1]

        def snap():
            from PIL import ImageGrab
            app.update()
            x, y = app.winfo_rootx(), app.winfo_rooty()
            w, h = app.winfo_width(), app.winfo_height()
            ImageGrab.grab(bbox=(x, y, x + w, y + h)).save(out)
            app.destroy()
        app.after(2500, snap)
    app.mainloop()
