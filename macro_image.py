"""
Macro Image - auto clicker berbasis pengenalan gambar (template matching).

Setiap loop: screenshot layar -> cari gambar target -> jika cocok, klik.
Berhenti otomatis jika: mouse digerakkan user, durasi (menit) habis,
jumlah loop tercapai, atau tombol F8 ditekan.

Kebutuhan: Python 3, opencv-python, numpy, pillow  (Windows)
"""

import ctypes
import json
import os
import queue
import shutil
import sys
import threading
import time
import zipfile
from ctypes import wintypes

import cv2
import numpy as np
import tkinter as tk
from tkinter import ttk, filedialog, messagebox
import customtkinter as ctk
from PIL import Image, ImageGrab, ImageTk

# --------------------------------------------------------------------------
# Windows helpers
# --------------------------------------------------------------------------
try:
    ctypes.windll.shcore.SetProcessDpiAwareness(2)  # koordinat = pixel fisik
except Exception:
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass

user32 = ctypes.windll.user32

VK_F7 = 0x76
VK_F8 = 0x77
VK_F9 = 0x78
CAPTURE_DELAY = 5  # detik, untuk ambil gambar dropdown / menu
SMALL_TPL = 45  # px; gambar lebih kecil dari ini hanya dicari di ukuran 0.9x-1.1x
IF_GRACE = 3.0  # detik: cek gambar OR dulu sebelum scroll pertama (halaman mungkin masih memuat)
IF_GAP = 2.5  # detik: jeda setelah tiap scroll sebelum boleh scroll lagi
TRANS_SETTLE = 2.0  # detik tunggu setelah pemicu muncul, sebelum klik step transisi

MOUSE_FLAGS = {
    "Left": (0x0002, 0x0004),
    "Right": (0x0008, 0x0010),
    "Middle": (0x0020, 0x0040),
}
# nilai lama (config versi bahasa Indonesia) -> nilai baru
OLD_BUTTONS = {"Kiri": "Left", "Kanan": "Right", "Tengah": "Middle"}
OLD_HUD_POS = {"Kiri atas": "Top left", "Kanan atas": "Top right", "Kanan bawah": "Bottom right"}

if getattr(sys, "frozen", False):  # dijalankan sebagai .exe (PyInstaller)
    APP_DIR = os.path.dirname(os.path.abspath(sys.executable))
else:
    APP_DIR = os.path.dirname(os.path.abspath(__file__))
TEMPLATE_DIR = os.path.join(APP_DIR, "templates")
CONFIG_PATH = os.path.join(APP_DIR, "config.json")


def get_cursor():
    pt = wintypes.POINT()
    user32.GetCursorPos(ctypes.byref(pt))
    return pt.x, pt.y


def set_cursor(x, y):
    user32.SetCursorPos(int(x), int(y))


def mouse_click(x, y, button="Left", double=False):
    down, up = MOUSE_FLAGS.get(OLD_BUTTONS.get(button, button), MOUSE_FLAGS["Left"])
    # hover dulu seperti orang: situs (TikTok/FB/YouTube) sering butuh mouse "lewat" di atas
    # tombol sebelum klik diterima
    if get_cursor() != (int(x), int(y)):
        set_cursor(x - 3, y - 2)
        time.sleep(0.04)
        set_cursor(x, y)
        time.sleep(0.15)
    for _ in range(2 if double else 1):
        user32.mouse_event(down, 0, 0, 0, 0)
        time.sleep(0.06)
        user32.mouse_event(up, 0, 0, 0, 0)
        time.sleep(0.06)


def hover(x, y):
    set_cursor(x - 3, y - 2)
    time.sleep(0.04)
    set_cursor(x, y)
    time.sleep(0.25)


def grab_patch(cx, cy, w, h):
    """Screenshot kecil di sekitar tombol (untuk cek klik masuk atau tidak)."""
    px, py = max(w // 2, 12), max(h // 2, 12)
    box = (int(cx - w // 2 - px), int(cy - h // 2 - py), int(cx + w // 2 + px), int(cy + h // 2 + py))
    img, _, _ = grab(box)
    return np.asarray(img, dtype=np.int16)


VERIFY_WATCH = 3.0  # detik: pantau tombol setelah klik (deteksi follow/like yang batal sendiri)
VERIFY_TOL = 4.0    # beda rata-rata piksel yang masih dianggap "sama persis"


def patch_same(a, b, tol=3.0):
    return a is not None and b is not None and a.shape == b.shape and float(np.abs(a - b).mean()) < tol


def mouse_scroll(x, y, notches=3, down=True):
    """Putar roda mouse di (x, y). 1 notch = 1 'klik' roda."""
    set_cursor(x, y)
    time.sleep(0.05)
    delta = -120 if down else 120
    for _ in range(max(1, int(notches))):
        user32.mouse_event(0x0800, 0, 0, delta, 0)  # MOUSEEVENTF_WHEEL
        time.sleep(0.04)


def is_scroll(t):
    return t.get("type") == "scroll"


def next_img_step(loaded, step, n):
    """Step bergambar berikutnya sesudah `step` (lewati step scroll); None kalau tidak ada.
    Tidak memutar ke step 1 (step terakhir sudah punya cek sendiri)."""
    for i in range(step + 1, n):
        t, g = loaded[i]
        if g and not is_scroll(t):
            return t, g
    return None


def key_pressed(vk):
    return bool(user32.GetAsyncKeyState(vk) & 0x8000)


def virtual_screen():
    """(left, top, width, height) semua monitor."""
    return (
        user32.GetSystemMetrics(76),
        user32.GetSystemMetrics(77),
        user32.GetSystemMetrics(78),
        user32.GetSystemMetrics(79),
    )


def system_dpi():
    try:
        return int(user32.GetDpiForSystem()) or 96
    except Exception:
        return 96


def screen_info():
    """Layar komputer ini: ukuran semua monitor + DPI (96 = skala Windows 100%, 120 = 125%, 144 = 150%)."""
    l, t, w, h = virtual_screen()
    return {"l": l, "t": t, "w": w, "h": h, "dpi": system_dpi()}


# Gambar & koordinat dari versi lama (tanpa info layar) dibuat di PC asal: 1920x1200, skala 100%.
LEGACY_SCREEN = {"l": 0, "t": 0, "w": 1920, "h": 1200, "dpi": 96}


def same_screen(a, b):
    a, b = a or LEGACY_SCREEN, b or LEGACY_SCREEN
    return all(int(a.get(k, 0)) == int(b.get(k, 0)) for k in ("l", "t", "w", "h", "dpi"))


def screen_text(s):
    s = s or LEGACY_SCREEN
    return f"{s['w']}×{s['h']} @ {round(int(s['dpi']) / 96 * 100)}%"


_DPI_CACHE = {}


def image_dpi(path):
    """DPI layar saat gambar ini di-capture (disimpan di file PNG). None = gambar versi lama."""
    try:
        key = (path, os.path.getmtime(path))
    except OSError:
        return None
    if key not in _DPI_CACHE:
        v = None
        try:
            with Image.open(path) as im:
                v = int(im.info.get("macroimage_dpi") or 0) or None
        except Exception:
            v = None
        _DPI_CACHE[key] = v
    return _DPI_CACHE[key]


def save_png(img, path):
    """Simpan capture + catat DPI layar sekarang, supaya di PC lain ukurannya bisa disesuaikan."""
    from PIL import PngImagePlugin
    info = PngImagePlugin.PngInfo()
    info.add_text("macroimage_dpi", str(system_dpi()))
    img.save(path, pnginfo=info)


def grab(bbox=None):
    """Screenshot dalam koordinat layar absolut. Return (PIL.Image, left, top)."""
    if bbox is None:
        l, t, w, h = virtual_screen()
        bbox = (l, t, l + w, t + h)
    img = ImageGrab.grab(bbox=bbox, all_screens=True)
    return img, bbox[0], bbox[1]


def imread_unicode(path):
    data = np.fromfile(path, dtype=np.uint8)
    return cv2.imdecode(data, cv2.IMREAD_COLOR)


# --------------------------------------------------------------------------
# Matching
# --------------------------------------------------------------------------
class GrayImg(np.ndarray):
    """Gambar grayscale yang tetap membawa versi warnanya (.color) untuk cek warna."""
    color = None


def prep(img_bgr, grayscale):
    if not grayscale:
        return img_bgr
    g = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2GRAY).view(GrayImg)
    g.color = img_bgr
    return g


def color_of(img):
    c = getattr(img, "color", None)
    if c is not None:
        return c
    return img if img.ndim == 3 else None


# Cek warna: bentuk sama tapi warna beda (mis. hati putih = belum like, hati merah = sudah like)
# -> jangan diklik. Bandingkan "corak warna" tiap piksel (warna dikurangi terangnya), jadi
# perubahan terang/gelap (hover) tetap lolos, tapi putih -> merah ditolak.
COLOR_DIFF = 45      # beda corak warna per piksel yang dianggap "beda warna"
COLOR_MAX_FRAC = 0.20  # maksimal porsi piksel beda warna


def chroma(img):
    f = cv2.GaussianBlur(img, (3, 3), 0).astype(np.float32)
    return f - f.mean(axis=2, keepdims=True)


def color_diff_frac(hay_color, x, y, ndl_color):
    th, tw = ndl_color.shape[:2]
    patch = hay_color[y:y + th, x:x + tw]
    if patch.shape[:2] != (th, tw):
        return 0.0
    d = np.abs(chroma(patch) - chroma(ndl_color)).max(axis=2)
    return float((d > COLOR_DIFF).mean())


def color_ok(hay, ndl, x, y):
    hc, nc = color_of(hay), color_of(ndl)
    if hc is None or nc is None:
        return True
    return color_diff_frac(hc, x, y, nc) <= COLOR_MAX_FRAC


class Scaled(list):
    """List (scale, img) satu gambar. relax = akurasi diturunkan sedikit (gambar dari layar berskala lain)."""
    relax = 0.0


def build_scaled(tpl, multiscale=False, scale_min=0.7, scale_max=1.3, steps=7, extra=()):
    """Buat versi template dalam beberapa ukuran. extra = ukuran yang wajib ikut. Return list (scale, img)."""
    scales = set(round(float(s), 3) for s in extra)
    if multiscale and steps >= 2 and scale_min < scale_max:
        scales |= set(np.round(np.linspace(scale_min, scale_max, int(steps)), 3).tolist())
        if scale_min <= 1.0 <= scale_max and not extra:
            scales.add(1.0)
    if not scales:
        return [(1.0, tpl)]
    th, tw = tpl.shape[:2]
    out = []
    for s in sorted(scales):
        w, h = int(round(tw * s)), int(round(th * s))
        if w < 6 or h < 6:
            continue
        interp = cv2.INTER_AREA if s < 1 else cv2.INTER_CUBIC
        if s == 1.0:
            out.append((s, tpl))
            continue
        r = cv2.resize(tpl, (w, h), interpolation=interp)
        if getattr(tpl, "color", None) is not None:
            r = r.view(GrayImg)
            r.color = cv2.resize(tpl.color, (w, h), interpolation=interp)
        out.append((s, r))
    return out or [(1.0, tpl)]


WIDE_RATIO = 5.0  # gambar selebar >= 5x tingginya (kotak dropdown / baris menu)


def core_crop(img_bgr):
    """
    Kotak lebar (mis. dropdown "Instagram Likes        ⌄"): lebarnya ikut lebar jendela browser,
    jadi di PC lain tidak cocok walau tulisannya sama. Ambil bagian isinya saja (tulisan utama),
    buang ruang kosong & ikon kecil di ujung. Return potongan BGR atau None kalau tidak perlu.
    """
    h, w = img_bgr.shape[:2]
    if h < 10 or w < WIDE_RATIO * h:
        return None
    g = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2GRAY).astype(np.float32)
    bg = np.median(np.concatenate([g[0], g[-1], g[:, 0], g[:, -1]]))
    ink = np.abs(g - bg) > 40  # piksel tulisan / ikon
    cols = ink.sum(axis=0) > 0
    if cols.sum() < 4:
        return None
    # kelompok kolom berisi, dipisah celah >= tinggi gambar
    groups, start, gap = [], None, 0
    for x, on in enumerate(cols):
        if on:
            if start is None:
                start = x
            gap, last = 0, x
        elif start is not None:
            gap += 1
            if gap >= h:
                groups.append((start, last))
                start = None
    if start is not None:
        groups.append((start, last))
    x0, x1 = max(groups, key=lambda a: a[1] - a[0])  # kelompok terlebar = tulisan
    if x1 - x0 < 2 * h * 0.6 or (x1 - x0) > 0.85 * w:
        return None  # isinya sudah memenuhi kotak / terlalu sedikit
    rows = np.where(ink[:, x0:x1 + 1].sum(axis=1) > 0)[0]
    y0, y1 = int(rows.min()), int(rows.max())
    m = max(3, h // 6)
    crop = img_bgr[max(0, y0 - m):min(h, y1 + m + 1), max(0, x0 - m):min(w, x1 + m + 1)]
    return crop.copy() if crop.shape[0] >= 8 and crop.shape[1] >= 12 else None


COLOR_REJECTS = []  # [(waktu, skor, posisi)] kecocokan yang ditolak karena warnanya beda


def find_matches(hay, scaled, threshold, find_all=False, max_hits=20, check_color=True):
    """
    hay    : screenshot (sudah di-prep: gray/BGR)
    scaled : list (scale, template) dari build_scaled
    Return list (x, y, w, h, score, scale) relatif terhadap screenshot, skor tertinggi dulu.
    Kecocokan yang bentuknya sama tapi warnanya beda (mis. hati sudah merah) dibuang.
    """
    hits = []
    check_color = check_color and threshold >= 0
    for s, ndl in scaled:
        th, tw = ndl.shape[:2]
        if th > hay.shape[0] or tw > hay.shape[1]:
            continue
        res = cv2.matchTemplate(hay, ndl, cv2.TM_CCOEFF_NORMED)
        if not find_all and not check_color:
            _, max_val, _, max_loc = cv2.minMaxLoc(res)
            if max_val >= threshold:
                hits.append((max_loc[0], max_loc[1], tw, th, float(max_val), s))
            continue
        found = 0
        for _ in range(max_hits * 2):
            _, max_val, _, max_loc = cv2.minMaxLoc(res)
            if max_val < threshold:
                break
            x, y = max_loc
            # tekan area sekitar agar tidak terdeteksi dobel
            x0, y0 = max(0, x - tw // 2), max(0, y - th // 2)
            res[y0:y + th // 2 + 1, x0:x + tw // 2 + 1] = -1
            if check_color and not color_ok(hay, ndl, x, y):
                COLOR_REJECTS.append((time.time(), float(max_val), (x + tw // 2, y + th // 2)))
                del COLOR_REJECTS[:-50]
                continue
            hits.append((x, y, tw, th, float(max_val), s))
            found += 1
            if not find_all or found >= max_hits:
                break

    # buang deteksi yang tumpang tindih (beda skala, objek sama)
    hits.sort(key=lambda h: h[4], reverse=True)
    kept = []
    for h in hits:
        cx, cy = h[0] + h[2] / 2, h[1] + h[3] / 2
        if any(abs(cx - (k[0] + k[2] / 2)) < k[2] / 2 and abs(cy - (k[1] + k[3] / 2)) < k[3] / 2
               for k in kept):
            continue
        kept.append(h)
        if not find_all or len(kept) >= max_hits:
            break
    return kept


# --------------------------------------------------------------------------
# Worker
# --------------------------------------------------------------------------
def step_images(t):
    """Semua file gambar 1 step: gambar utama + alternatif (OR)."""
    return [p for p in [t.get("path")] + list(t.get("alts", [])) if p]


def group_count(group):
    """Jumlah gambar asli di 1 step (versi 'tulisan saja' tidak dihitung)."""
    return len({getattr(s, "src", i) for i, s in enumerate(group)})


def alt_no(group, k):
    """Nomor gambar asli (0 = gambar utama) untuk hasil find_group dengan alt_index k."""
    return getattr(group[k], "src", k)


def alt_tag(group, k, word="OR image"):
    n = alt_no(group, k)
    core = " text only" if getattr(group[k], "core", False) else ""
    if group_count(group) > 1:
        return f" [{word} {n + 1}{',' if core else ''}{core}]"
    return f" [{core.strip()}]" if core else ""


def find_group(screen, group, threshold, find_all=False):
    """
    Cari 1 step yang punya beberapa gambar alternatif (OR).
    group: list hasil build_scaled per gambar.
    Return list (x, y, w, h, score, scale, alt_index), skor tertinggi dulu.
    """
    hits = []
    for k, scaled in enumerate(group):
        thr = threshold
        if threshold >= 0 and getattr(scaled, "relax", 0):
            thr = max(min(threshold, 0.75), threshold - scaled.relax)
        for h in find_matches(screen, scaled, thr, find_all=find_all):
            hits.append(h + (k,))
    hits.sort(key=lambda h: h[4], reverse=True)
    if not find_all:
        return hits[:1]
    kept = []
    for h in hits:  # buang yang tumpang tindih antar alternatif
        cx, cy = h[0] + h[2] / 2, h[1] + h[3] / 2
        if any(abs(cx - (k[0] + k[2] / 2)) < k[2] / 2 and abs(cy - (k[1] + k[3] / 2)) < k[3] / 2
               for k in kept):
            continue
        kept.append(h)
    return kept


class MacroWorker(threading.Thread):
    """
    Menjalankan 1 flow biasa, atau motherflow (gabungan beberapa flow).

    mother: None untuk flow biasa, atau list tahap:
      {"flow": nama, "templates": [...], "settings": {...},
       "trigger": [path gambar pemicu (sama untuk semua tahap)], "trigger_click": bool,
       "max_min": menit, "max_rounds": putaran,
       "trans_templates": [step yang diklik sebelum pindah], "trans_settings": {...},
       "after_templates": [gambar yang diklik dulu (IF ada) saat pemicu ketemu, sebelum step pindah],
       "after_settings": {...}}
    """

    def __init__(self, templates, settings, log, on_done, mother=None):
        super().__init__(daemon=True)
        self.templates = templates
        self.s = settings
        self.mother = mother
        self.log = log
        self.on_done = on_done
        self.stop_event = threading.Event()
        self.last_pos = None
        self.tot_clicks = 0
        self.tot_loops = 0
        self.last_click = None
        self.avoid_group = None   # gambar "jangan diklik" (motherflow)
        self._avoid_logged = {}   # posisi -> waktu log terakhir (cegah log berulang)
        self.state = {"phase": "loading"}  # dibaca GUI untuk panel info

    def set_state(self, **kw):
        st = dict(self.state)
        st.update(kw)
        self.state = st  # ganti utuh (aman dibaca thread lain)

    def stop(self):
        self.stop_event.set()

    # cek kondisi berhenti; return alasan atau None
    def check_stop(self, start):
        if self.stop_event.is_set():
            return "dihentikan"
        if key_pressed(VK_F8):
            return "F8 pressed"
        if self.s["stop_on_move"] and self.last_pos is not None:
            x, y = get_cursor()
            if abs(x - self.last_pos[0]) > self.s["move_tolerance"] or \
               abs(y - self.last_pos[1]) > self.s["move_tolerance"]:
                return "mouse moved"
        if self.s["mode"] == "duration" and start is not None:
            if time.time() - start >= self.s["duration_min"] * 60:
                return f"duration of {self.s['duration_min']:g} min finished"
        return None

    def wait(self, seconds, start):
        end = time.time() + seconds
        while time.time() < end:
            reason = self.check_stop(start)
            if reason:
                return reason
            time.sleep(min(0.02, max(0, end - time.time())))
        return None

    # ---------------- persiapan gambar ----------------
    def build_group(self, paths, fs, multi_src=None, core=True):
        ms = multi_src or fs
        group = []
        for p in paths:
            img = imread_unicode(p)
            if img is None:
                self.log(f"[!] Failed to read image: {p}")
                continue
            # skala layar: gambar di-capture di skala Windows X%, sekarang Y% -> ukuran di layar = Y/X
            cur = system_dpi()
            src = image_dpi(p)
            facs = sorted({1.0, round(cur / 96, 3)}) if src is None else [round(cur / src, 3)]
            if src is None and cur == 96:
                facs = [1.0]
            zoom = getattr(self, "zoom", 1.0) or 1.0  # zoom halaman yang terukur di layar ini
            facs = sorted({round(f * zoom, 3) for f in facs})
            smin, smax, steps = ms["scale_min"], ms["scale_max"], ms["scale_steps"]
            if max(img.shape[:2]) < SMALL_TPL:
                # ikon kecil (mis. hati / ×): kalau diperkecil jadi mirip banyak bentuk lain
                # -> salah klik. Batasi ke ukuran hampir sama: 0.9x / 1.0x / 1.1x (dikali skala layar)
                extra = [f * k for f in facs for k in ((0.9, 1.0, 1.1) if ms["multiscale"] else (1.0,))]
                sc = Scaled(build_scaled(prep(img, fs["grayscale"]), False, extra=extra))
            else:
                extra = list(facs)
                lo, hi = min(facs), max(facs)
                sc = Scaled(build_scaled(prep(img, fs["grayscale"]), ms["multiscale"], smin * lo, smax * hi,
                                         steps, extra=extra))
            if any(abs(f - 1.0) > 0.03 for f in facs):
                sc.relax = 0.05  # gambar diperbesar/diperkecil tidak 100% identik -> akurasi -5%
            sc.src = len(group)
            group.append(sc)
            cimg = core_crop(img) if core else None
            if cimg is not None:
                # versi "tulisan saja" untuk kotak lebar: ukuran tulisan tetap, jadi dikunci 0.9x-1.1x
                cs = Scaled(build_scaled(prep(cimg, fs["grayscale"]), False,
                                         extra=[f * k for f in facs for k in (0.9, 1.0, 1.1)]))
                cs.relax, cs.core, cs.src = sc.relax, True, sc.src
                group.append(cs)
        return group

    def load_steps(self, templates, fs):
        loaded = []
        for t in templates:
            if t.get("enabled", True) and is_scroll(t):
                loaded.append((t, []))  # step scroll: tanpa gambar
            elif t.get("enabled", True):
                group = self.build_group(step_images(t), fs)
                if group:
                    loaded.append((t, group))
        return loaded

    def do_scroll(self, t, down=True):
        """Scroll di titik pilihan step, atau di bawah titik klik sebelumnya."""
        if t.get("scroll_pos"):
            x, y, how = self.scroll_point(t)
            if how and getattr(self, "_scroll_how", {}).get(id(t)) != how:
                self._scroll_how = getattr(self, "_scroll_how", {})
                self._scroll_how[id(t)] = how
                self.log(f"   scroll area was picked on another screen -> scrolling at ({x},{y}){how}")
        elif self.last_click:
            x, y = self.last_click[0], self.last_click[1] + int(t.get("scroll_dy", 0) or 0)
        else:
            x, y = get_cursor()
        mouse_scroll(x, y, int(t.get("scroll_amount", 3) or 3), down)
        self.last_pos = get_cursor()
        return x, y

    # ---------------- jalankan 1 flow ----------------
    def run_flow(self, loaded, fs, start, trigger=None, trigger_click=False, once=False,
                 max_s=0.0, max_rounds=0, count_limit=None, label="", retry=True, optional=False,
                 armed_start=False, priority=None):
        """
        Jalankan step-step 1 flow sampai:
          - kondisi berhenti global (F8, mouse, durasi)      -> return (alasan_stop, None)
          - count_limit tercapai (flow biasa, mode jumlah)   -> return (alasan_stop, None)
          - gambar pemicu (trigger) ketemu / batas tahap / 1 putaran selesai (once)
                                                             -> return (None, alasan_selesai)
        """
        n = len(loaded)
        seq = bool(fs["sequence"] or once)
        # pemicu baru "aktif" setelah sempat hilang dari layar, atau setelah flow ini sudah klik,
        # supaya gambar pemicu yang masih tampil dari tahap sebelumnya tidak langsung memindah lagi
        # armed_start=True: pemicu langsung berlaku (halaman sudah ganti lewat step dropdown),
        # jadi kalau platform ini tidak ada tugas -> langsung pindah tanpa mengerjakan flow-nya
        armed, my_clicks = bool(armed_start), 0
        step, step_since, cycles, loops = 0, time.time(), 0, 0
        t0 = time.time()
        step_timeout = float(fs["step_timeout"])
        self.set_state(seq=seq, steps=n, names=[t["name"] for t, _ in loaded],
                       alts=[len(g) for _, g in loaded], step=0, step_since=step_since,
                       step_timeout=step_timeout, cycles=0, action="Searching…",
                       stage_since=t0, stage_max_s=max_s, stage_max_rounds=max_rounds,
                       trig=len(trigger) if trigger else 0)
        if n and seq:
            self.log("Step order" + (f" '{label}'" if label else "") + ": " + " -> ".join(
                f"{i + 1}.{t['name']}" + (f" (OR {group_count(g)} images)" if group_count(g) > 1 else "")
                for i, (t, g) in enumerate(loaded)))

        scrolls = 0  # berapa kali sudah scroll di step ini
        if_wait = {"since": None, "last": 0.0}  # step IF scroll: kapan mulai dicek & kapan terakhir scroll
        # step "klik dulu sebelum pindah" (once): kalau step ke-2 dst tidak muncul
        # (mis. dropdown tertutup lagi karena halaman refresh), ulang dari step 1
        retries, MAX_RETRY, RETRY_AFTER = 0, 3, 8.0
        pri_last = {}  # posisi -> waktu klik terakhir gambar prioritas (cegah klik berulang di titik sama)

        def next_step(why):
            nonlocal step, step_since, cycles, scrolls
            scrolls = 0
            if_wait["since"], if_wait["last"] = None, 0.0
            step = (step + 1) % n
            step_since = time.time()
            if step == 0:
                cycles += 1
                if not once:
                    self.log(f"Round {cycles} finished" + (f" ('{label}')" if label else "") + ", restarting from step 1")
            self.set_state(step=step, step_since=step_since, cycles=cycles, action=why)

        def check_trigger(screen, ox, oy):
            """Cek gambar pemicu (prioritas utama). Return (stop, end) atau None."""
            nonlocal armed
            if not trigger:
                return None
            th = find_group(screen, trigger, float(self.s["threshold"]))
            if not armed and (not th or my_clicks > 0):
                armed = True
            if not (th and armed):
                return None
            # pastikan bukan sekilas (halaman sedang ganti): cek sekali lagi
            r = self.wait(0.3, start)
            if r:
                return r, None
            img2, ox, oy = grab(fs.get("region"))
            th2 = find_group(prep(cv2.cvtColor(np.array(img2), cv2.COLOR_RGB2BGR), fs["grayscale"]),
                             trigger, float(self.s["threshold"]))
            if not th2:
                return None
            x, y, w, h, score, scale, k = th2[0]
            cx, cy = ox + x + w // 2, oy + y + h // 2
            alt = alt_tag(trigger, k, "image")
            self.log(f"Trigger image{alt} found {score:.0%} at ({cx},{cy}) -> switching")
            if trigger_click:
                mouse_click(cx, cy, self.s["button"], self.s["double"])
                self.last_click = (cx, cy)
                self.tot_clicks += 1
                self.last_pos = get_cursor()
                self.set_state(clicks=self.tot_clicks)
                r = self.wait(fs["click_delay"] / 1000.0, start)
                if r:
                    return r, None
            return None, "trigger image found"

        while True:
            if count_limit is not None:
                done = cycles if seq else loops
                if done >= count_limit:
                    return f"{done} {'rounds' if seq else 'loops'} finished", None
            r = self.check_stop(start)
            if r:
                return r, None
            if once and (cycles >= 1 or n == 0):
                return None, "all transition steps finished"
            if max_rounds and cycles >= max_rounds:
                return None, f"{cycles} rounds done"
            if max_s and time.time() - t0 >= max_s:
                return None, f"time limit {max_s / 60:g} min"

            if retry and once and n > 1 and step > 0 and retries < MAX_RETRY:
                lim = step_timeout if is_scroll(loaded[step][0]) else min(step_timeout or RETRY_AFTER, RETRY_AFTER)
                if lim > 0 and time.time() - step_since > lim:
                    retries += 1
                    self.log(f"Step {step + 1} '{loaded[step][0]['name']}' did not appear within {lim:g} s "
                             f"(dropdown closed?) -> restarting from step 1 [try {retries + 1}/{MAX_RETRY + 1}]")
                    step, step_since, scrolls = 0, time.time(), 0
                    self.set_state(step=0, step_since=step_since,
                                   action=f"Restart from step 1 (try {retries + 1}/{MAX_RETRY + 1})")
                    continue

            if n and seq and step_timeout > 0 and time.time() - step_since > step_timeout:
                if optional:
                    self.log(f"  '{loaded[step][0]['name']}' did not appear within {step_timeout:g} s -> skipped")
                    self.log_miss(loaded[step], fs, label)
                    next_step("Not shown, skipped")
                    continue
                self.log(f"Step {step + 1} '{loaded[step][0]['name']}' not found within "
                         f"{step_timeout:g} s -> jumping to the next step")
                self.log_miss(loaded[step], fs, label)
                next_step("Skipped (time out)")
                continue  # cek lagi kondisi jumlah putaran

            # step scroll (tanpa gambar): langsung scroll lalu lanjut
            if n and seq and is_scroll(loaded[step][0]) and loaded[step][0].get("scroll_if") and n > 1 \
                    and not is_scroll(loaded[(step + 1) % n][0]):
                # IF: scroll hanya jika gambar step berikutnya belum terlihat, ulangi sampai terlihat
                t = loaded[step][0]
                nt, ng = loaded[(step + 1) % n]
                img, ox, oy = grab(fs.get("region"))
                scr = prep(cv2.cvtColor(np.array(img), cv2.COLOR_RGB2BGR), fs["grayscale"])
                res = check_trigger(scr, ox, oy)
                if res:
                    return res
                if find_group(scr, ng, tpl_threshold(nt, fs["threshold"])):
                    if scrolls:
                        self.log(f"Step {step + 1}: '{nt['name']}' visible after {scrolls}x scroll")
                    next_step("Visible ✓")
                    continue
                # jangan terburu-buru: cek SEMUA gambar OR berulang dulu (halaman/popup mungkin masih
                # memuat). Scroll hanya jika semua OR tetap tidak ada selama IF_GRACE detik, dan
                # beri jeda IF_GAP detik setelah tiap scroll supaya halaman sempat diam.
                now = time.time()
                if if_wait["since"] is None:
                    if_wait["since"] = now
                waited = now - if_wait["since"]
                if waited < IF_GRACE or now - if_wait["last"] < IF_GAP:
                    self.set_state(action=f"Checking {group_count(ng)} OR images of '{nt['name']}' first…" if group_count(ng) > 1
                                   else f"Checking '{nt['name']}' first…")
                    r = self.wait(0.3, start)
                    if r:
                        return r, None
                    continue
                mx = int(t.get("scroll_max", 0) or 0)
                if mx and scrolls >= mx:
                    self.log(f"Step {step + 1}: scroll limit {mx}x reached, continuing")
                    next_step("Scroll limit")
                    continue
                scrolls += 1
                down = t.get("scroll_dir", "down") != "up"
                x, y = self.do_scroll(t, down)
                if_wait["last"] = time.time()
                self.set_state(action=f"IF '{nt['name']}' not found → scroll {'⇣' if down else '⇡'} ({scrolls}x)")
                self.log(f"Step {step + 1}: {'all ' + str(group_count(ng)) + ' OR images of ' if group_count(ng) > 1 else ''}"
                         f"'{nt['name']}' not present -> scroll "
                         f"{'down' if down else 'up'} at ({x},{y}) [{scrolls}x]")
                r = self.wait(fs["interval"] / 1000.0, start)
                if r:
                    return r, None
                continue

            if n and seq and is_scroll(loaded[step][0]):
                if trigger:
                    img, ox, oy = grab(fs.get("region"))
                    res = check_trigger(prep(cv2.cvtColor(np.array(img), cv2.COLOR_RGB2BGR), fs["grayscale"]), ox, oy)
                    if res:
                        return res
                t = loaded[step][0]
                down = t.get("scroll_dir", "down") != "up"
                x, y = self.do_scroll(t, down)
                self.log(f"Step {step + 1}: scroll {'down' if down else 'up'} "
                         f"{int(t.get('scroll_amount', 3))} notch at ({x},{y})")
                next_step("Scroll ✓")
                r = self.wait(fs["interval"] / 1000.0, start)
                if r:
                    return r, None
                continue

            img, ox, oy = grab(fs.get("region"))
            color = cv2.cvtColor(np.array(img), cv2.COLOR_RGB2BGR)
            screen = prep(color, fs["grayscale"])
            loops += 1
            self.tot_loops += 1

            # IF prioritas (mis. Get Credits): kalau ada -> klik dulu, sebelum pemicu & step flow
            if priority:
                r = self.click_priority(priority, screen, ox, oy, fs, start, loaded, step, seq, n, pri_last)
                if r == "clicked":
                    continue
                if r:
                    return r, None

            # gambar pemicu pindah flow (motherflow)
            res = check_trigger(screen, ox, oy)
            if res:
                return res

            clicked_this_loop = False
            found_ids = set()
            debug_boxes = []
            stop_reason = None
            candidates = ([loaded[step]] if seq else [x for x in loaded if not is_scroll(x[0])]) if n else []

            for t, group in candidates:
                if stop_reason or (clicked_this_loop and fs["first_only"]):
                    break
                thr = tpl_threshold(t, fs["threshold"])
                hits = find_group(screen, group, thr, find_all=fs["click_all"])
                hits = self.filter_avoid(screen, hits, t["name"], ox, oy, fs)
                if hits:
                    found_ids.add(id(t))

                if self.s["debug"]:
                    best = find_group(screen, group, -1.0)
                    if best:
                        b = best[0]
                        debug_boxes.append((t["name"], b, b[4] >= thr))
                        self.log(f"  [record] loop {self.tot_loops} '{t['name']}' image#{alt_no(group, b[6]) + 1}: best score "
                                 f"{b[4]:.0%} @{b[5]:.2f}x at ({ox + b[0] + b[2] // 2},{oy + b[1] + b[3] // 2})"
                                 f" {'>= ' if b[4] >= thr else '< '}{thr:.0%}")

                if hits and fs["stable"]:
                    self.set_state(action="Found, waiting until stable…")
                    hits, stop_reason = self.confirm_stable(hits, group, thr, t["name"], start, fs)
                    if stop_reason:
                        break

                for (x, y, w, h, score, scale, k) in hits:
                    stop_reason = self.check_stop(start)
                    if stop_reason:
                        break
                    cx = ox + x + w // 2 + int(round(int(t.get("offset_x", 0)) * scale))
                    cy = oy + y + h // 2 + int(round(int(t.get("offset_y", 0)) * scale))
                    before = get_cursor()
                    # cek klik masuk: foto area tombol sebelum klik (sudah di-hover), bandingkan sesudahnya
                    verify = (seq and step > 0 and n > 1 and len(hits) == 1 and not fs["click_all"]
                              and not fs["double"])
                    pre = None
                    nxt = None
                    if verify:
                        # step gambar berikutnya (mis. menu "Repost" di dropdown): catat apakah sudah
                        # terlihat SEBELUM klik; kalau baru muncul sesudah klik = klik masuk
                        nxt = next_img_step(loaded, step, n)
                        if nxt:
                            nxt = (nxt[0], nxt[1], bool(find_group(screen, nxt[1],
                                                                   tpl_threshold(nxt[0], fs["threshold"]))))
                        hover(cx, cy)
                        try:
                            pre = grab_patch(cx, cy, w, h)
                        except Exception:
                            pre = None
                    mouse_click(cx, cy, fs["button"], fs["double"])
                    self.tot_clicks += 1
                    my_clicks += 1
                    clicked_this_loop = True
                    alt = alt_tag(group, k)
                    where = f"Step {step + 1}" if seq else f"Loop {loops}"
                    self.log(f"{where}: '{t['name']}'{alt} match {score:.0%} "
                             f"(scale {scale:.2f}x) -> click ({cx},{cy})")
                    self.set_state(clicks=self.tot_clicks, action=f"Click ✓  {score:.0%}{alt}")
                    self.last_click = (cx, cy)
                    if fs["return_mouse"]:
                        set_cursor(*before)
                    self.last_pos = get_cursor()
                    if pre is not None:
                        # jeda klik dipakai sekaligus untuk memantau hasil klik
                        stop_reason = self.verify_click(pre, cx, cy, w, h, t, loaded, step, n, fs, start,
                                                        trigger, nxt)
                        if stop_reason:
                            break
                    elif fs["click_delay"] > 0:
                        stop_reason = self.wait(fs["click_delay"] / 1000.0, start)
                        if stop_reason:
                            break

            if self.s["debug"]:
                self.save_debug_image(color, debug_boxes, self.tot_loops)
            if stop_reason:
                return stop_reason, None
            self.set_state(loops=self.tot_loops)
            if not seq and n:
                # tanpa mode step: scroll jika gambar yang ditandai ⇣ belum terlihat
                sc_t = next((t for t, _ in loaded if t.get("scroll") and not is_scroll(t)
                             and id(t) not in found_ids), None)
                if sc_t is None:
                    scrolls = 0
                else:
                    mx = int(sc_t.get("scroll_max", 10) or 0)
                    if not mx or scrolls < mx:
                        scrolls += 1
                        self.do_scroll(sc_t)
                        self.set_state(action=f"'{sc_t['name']}' not found → scroll ⇣ ({scrolls}x)")
            if seq and clicked_this_loop:
                next_step("Next ✓")
            elif not clicked_this_loop:
                self.set_state(action="Searching…")
                if fs["log_miss"]:
                    self.log(f"Loop {loops}: no image found")
                # tidak ketemu -> scroll ke bawah sedikit lalu cari lagi (mis. pilihan di dropdown panjang)
                if seq and n and loaded[step][0].get("scroll"):
                    t = loaded[step][0]
                    mx = int(t.get("scroll_max", 10) or 0)
                    if not mx or scrolls < mx:
                        scrolls += 1
                        x, y = self.do_scroll(t)
                        self.set_state(action=f"Not found → scroll ⇣ ({scrolls}x)")
                        self.log(f"Step {step + 1} '{t['name']}' not visible -> scroll down "
                                 f"{int(t.get('scroll_amount', 3))} notch at ({x},{y}) [{scrolls}x]")
                elif not seq:
                    for t, _ in loaded:  # flow tanpa mode step: step scroll jalan saat tidak ada yang ketemu
                        if is_scroll(t):
                            down = t.get("scroll_dir", "down") != "up"
                            self.do_scroll(t, down)
                            self.set_state(action=f"Scroll {'⇣' if down else '⇡'}")

            r = self.wait(fs["interval"] / 1000.0, start)
            if r:
                return r, None

    # ---------------- utama ----------------
    def run(self):
        reason = "finished"
        start = None
        try:
            self.adapt_screen()

            def load_all():
                """Siapkan semua gambar (ukurannya ikut skala layar & zoom halaman yang terukur)."""
                if self.mother is None:
                    return self.load_steps(self.templates, self.s), None
                stages = []
                for st in self.mother:
                    fs = st["settings"]
                    stage = dict(st)
                    stage["loaded"] = self.load_steps(st["templates"], fs)
                    stage["trig_group"] = self.build_group(st.get("trigger", []), fs, multi_src=self.s, core=False)
                    stage["trans_loaded"] = (self.load_steps(st["trans_templates"], st["trans_settings"])
                                             if st.get("trans_templates") else [])
                    stage["after_loaded"] = (self.load_steps(st["after_templates"], st["after_settings"])
                                             if st.get("after_templates") else [])
                    stage["avoid_group"] = self.build_group(st.get("avoid", []), fs, multi_src=self.s, core=False)
                    stages.append(stage)
                return None, stages

            loaded, stages = load_all()
            if self.mother is None:
                if not loaded:
                    self.log("[!] No active target images.")
                    return
                first_names = [t["name"] for t, _ in loaded]
                self.set_state(m_on=False)
            else:
                first_names = [t["name"] for t, _ in stages[0]["loaded"]]
                self.set_state(m_on=True, m_total=len(stages), m_stage=0, m_kind="flow",
                               m_label=stages[0]["flow"], m_round=0)

            self.set_state(phase="countdown", seq=True if self.mother else self.s["sequence"],
                           steps=len(first_names), names=first_names, step=0, mode=self.s["mode"],
                           duration_s=self.s["duration_min"] * 60, loop_count=self.s["loop_count"],
                           cycles=0, clicks=0, loops=0, action="", countdown_end=time.time())

            if self.s["debug"]:
                d = os.path.join(APP_DIR, "debug")
                if os.path.isdir(d):
                    for f in os.listdir(d):
                        if f.startswith("loop_"):
                            os.remove(os.path.join(d, f))
                l, tp, w, h = virtual_screen()
                self.log(f"[record] virtual screen ({l},{tp}) {w}x{h}, area={self.s.get('region')}, "
                         f"settings={ {k: v for k, v in self.s.items() if k != 'region'} }")

            # hitung mundur
            delay = self.s["start_delay"]
            if delay > 0:
                self.set_state(countdown_end=time.time() + delay, countdown_total=float(delay))
                self.log(f"Starting in {delay} seconds...")
                if self.stop_event.wait(delay):
                    reason = "cancelled"
                    return

            # zoom halaman diukur setelah hitung mundur (halaman web sudah terlihat)
            if self.measure_zoom() != 1.0:
                loaded, stages = load_all()
            if self.stop_event.is_set():
                reason = "cancelled"
                return

            start = time.time()
            self.last_pos = get_cursor()
            self.set_state(phase="running", start=start)
            self.log("Macro running. Press F8 / move the mouse to stop.")

            if self.mother is None:
                count = self.s["loop_count"] if self.s["mode"] == "count" else None
                r, end = self.run_flow(loaded, self.s, start, count_limit=count)
                reason = r or end or reason
                extra = ""
            else:
                reason = self.run_mother(stages, start)
                extra = f", {self.state.get('m_round', 0)} motherflow rounds"

            elapsed = time.time() - start
            self.log(f"Stopped: {reason}. Total {self.tot_loops} loops, {self.tot_clicks} clicks{extra}, "
                     f"{elapsed:.1f} seconds.")
        except Exception:
            import traceback
            self.log("[ERROR]\n" + traceback.format_exc())
        finally:
            self.set_state(phase="done")
            self.on_done()

    def adapt_screen(self):
        """Sesuaikan dengan layar komputer ini (pindah PC / resolusi / skala Windows berbeda)."""
        cur = screen_info()
        self.screen = cur
        self.log(f"🖥 This screen: {screen_text(cur)}")
        paths = [p for t in (self.templates or []) for p in step_images(t)]
        for st in self.mother or []:
            for key in ("templates", "trans_templates", "after_templates"):
                paths += [p for t in st.get(key) or [] for p in step_images(t)]
            paths += list(st.get("trigger") or []) + list(st.get("avoid") or [])
        other = sorted({image_dpi(p) or 96 for p in paths} - {cur["dpi"]})
        if other:
            self.log(f"   Some images were captured at {', '.join(f'{round(d / 96 * 100)}%' for d in other)} "
                     f"Windows scale -> they are searched at the matching size here "
                     f"({', '.join(f'{cur['dpi'] / d:.2f}x' for d in other)}), accuracy -5%")
        fss = [self.s] + [st.get(k) for st in (self.mother or [])
                          for k in ("settings", "trans_settings", "after_settings")]
        dropped = False
        for fs in fss:
            if not fs or not fs.get("region") or same_screen(fs.get("region_screen"), cur):
                continue
            l, t, r, b = fs["region"]
            fits = (l >= cur["l"] and t >= cur["t"] and r <= cur["l"] + cur["w"] and b <= cur["t"] + cur["h"])
            if fs.get("region_screen") is None and fits:
                continue  # area versi lama (tanpa info layar) yang muat di layar ini: tetap dipakai
            dropped = fs.get("region_screen") or LEGACY_SCREEN
            fs["region"] = None
        if dropped:
            self.log(f"   ⚠ The search area was picked on another screen ({screen_text(dropped)}) "
                     f"-> searching the FULL screen. Tip: pick the area again on this PC (📍 Pick area).")

    def measure_zoom(self):
        """Zoom halaman (mis. zoom browser 90%): diukur dari layar sekarang. Return faktor zoom."""
        self.zoom = 1.0
        self.set_state(action="Measuring page zoom…")
        t0 = time.time()
        z = self.calibrate_zoom([p for t in (self.templates or []) for p in step_images(t)] +
                                [p for st in (self.mother or []) for key in ("templates", "trans_templates",
                                                                              "after_templates")
                                 for t in st.get(key) or [] for p in step_images(t)] +
                                [p for st in (self.mother or []) for p in st.get("trigger") or []])
        if z != 1.0:
            self.zoom = z
            self.log(f"   🔍 Page zoom here is about {z:.0%} of the captured images "
                     f"(browser zoom?) -> searching at {z:.2f}x size, accuracy -5%. "
                     f"Tip: set the browser zoom to the same as the PC where the images were taken (Ctrl+0 = 100%).")
        self._zoom_secs = time.time() - t0
        return self.zoom

    BROWSER_ZOOMS = (0.5, 0.67, 0.75, 0.8, 0.9, 1.0, 1.1, 1.25, 1.5, 1.75, 2.0)

    def calibrate_zoom(self, paths):
        """
        Ukur zoom halaman di layar sekarang (mis. zoom browser 90% di laptop lain): cari beberapa gambar
        di banyak ukuran; kalau >= 2 gambar sepakat di ukuran yang sama -> itu zoom-nya. Return faktor (1.0 = sama).
        """
        cur = system_dpi()
        cands = []
        for p in dict.fromkeys(paths):
            img = imread_unicode(p)
            # gambar lebar/besar lebih jelas ukurannya daripada ikon kecil
            if img is None or img.shape[1] < 60 or img.shape[0] < 14 or max(img.shape[:2]) > 700:
                continue
            cands.append((cv2.cvtColor(img, cv2.COLOR_BGR2GRAY), cur / (image_dpi(p) or 96)))
        cands.sort(key=lambda c: c[0].shape[1] * c[0].shape[0], reverse=True)
        cands = cands[:40]  # yang terbesar dulu (paling jelas ukurannya)
        if len(cands) < 2:
            return 1.0
        shot, _, _ = grab(self.s.get("region") if self.s.get("region") else None)
        scr = cv2.cvtColor(np.array(shot), cv2.COLOR_RGB2GRAY)
        half = cv2.resize(scr, None, fx=0.5, fy=0.5, interpolation=cv2.INTER_AREA)

        def score(img, tg, s):
            w, h = int(round(tg.shape[1] * s)), int(round(tg.shape[0] * s))
            if w < 8 or h < 6 or w >= img.shape[1] or h >= img.shape[0]:
                return 0.0, (0, 0)
            r = cv2.matchTemplate(img, cv2.resize(tg, (w, h), interpolation=cv2.INTER_AREA if s < 1 else
                                                  cv2.INTER_CUBIC), cv2.TM_CCOEFF_NORMED)
            _, mx, _, loc = cv2.minMaxLoc(r)
            return mx, loc

        found = []
        for tg, base in cands:
            if self.stop_event.is_set():
                return 1.0
            # kasar: setengah resolusi, langkah 6%
            coarse = (0.0, 1.0, (0, 0))
            for z in np.arange(0.66, 1.53, 0.06):
                mx, loc = score(half, tg, base * z * 0.5)
                if mx > coarse[0]:
                    coarse = (mx, z, loc)
            if coarse[0] < 0.6:
                continue
            # halus: resolusi penuh, hanya di sekitar posisi hasil kasar
            th, tw = tg.shape[:2]
            zc = coarse[1]
            mgx, mgy = int(tw * base * 0.15) + 24, int(th * base * 0.15) + 24
            x0, y0 = max(0, coarse[2][0] * 2 - mgx), max(0, coarse[2][1] * 2 - mgy)
            x1 = min(scr.shape[1], coarse[2][0] * 2 + int(tw * base * (zc + 0.08)) + mgx)
            y1 = min(scr.shape[0], coarse[2][1] * 2 + int(th * base * (zc + 0.08)) + mgy)
            win = scr[y0:y1, x0:x1]
            fine = max((score(win, tg, base * z)[0], z) for z in np.arange(zc - 0.06, zc + 0.061, 0.01))
            if fine[0] >= 0.82:
                found.append(fine)
                zs_ = sorted(z for _, z in found)
                if sum(1 for z in zs_ if abs(z - fine[1]) <= 0.03) >= 3:
                    break  # 3 gambar sudah sepakat
        if len(found) < 2:
            return 1.0
        zs = sorted(z for _, z in found)
        med = zs[len(zs) // 2]
        agree = [z for z in zs if abs(z - med) <= 0.03]
        if len(agree) < 2:
            return 1.0
        z = float(np.mean(agree))
        snap = min(self.BROWSER_ZOOMS, key=lambda b: abs(b - z))
        z = snap if abs(snap - z) <= 0.025 else round(z, 3)
        return 1.0 if abs(z - 1.0) <= 0.03 else z

    def scroll_point(self, t):
        """
        Titik scroll untuk step ini. Kalau areanya dipilih di layar lain (pindah PC),
        cari lagi area itu di layar sekarang lewat fotonya (scroll_img).
        """
        x, y = t["scroll_pos"]
        cur = getattr(self, "screen", None) or screen_info()
        if same_screen(t.get("scroll_screen"), cur) and (getattr(self, "zoom", 1.0) or 1.0) == 1.0:
            return x, y, ""
        key = id(t)
        found = self.locate_area(t.get("scroll_img"), t.get("scroll_screen"), getattr(self, "zoom", 1.0) or 1.0)
        if found:
            self._scroll_found = getattr(self, "_scroll_found", {})
            self._scroll_found[key] = found
            return found[0], found[1], " (area found by its picture)"
        prev = getattr(self, "_scroll_found", {}).get(key)
        if prev:
            return prev[0], prev[1], " (area found earlier)"
        if t.get("scroll_screen") is None and cur["l"] <= x < cur["l"] + cur["w"] and cur["t"] <= y < cur["t"] + cur["h"]:
            return x, y, ""  # titik versi lama yang masih di dalam layar ini
        if self.last_click:
            area = t.get("scroll_area")
            down = 120
            if area:
                down = int(min(250, (area[3] - area[1]) / 2 * cur["dpi"] / int((t.get("scroll_screen") or LEGACY_SCREEN)["dpi"])))
            return self.last_click[0], self.last_click[1] + down, " (below the previous click)"
        return x, y, ""

    @staticmethod
    def locate_area(img_path, src_screen, zoom=1.0):
        """Cari foto area scroll di layar sekarang. Return (x, y) tengah area, atau None."""
        if not img_path or not os.path.exists(img_path):
            return None
        tpl = imread_unicode(img_path)
        if tpl is None:
            return None
        shot, ox, oy = grab()
        scr = cv2.cvtColor(np.array(shot), cv2.COLOR_RGB2GRAY)
        tg = cv2.cvtColor(tpl, cv2.COLOR_BGR2GRAY)
        k = 0.5  # cari di setengah resolusi supaya cepat
        scr = cv2.resize(scr, None, fx=k, fy=k, interpolation=cv2.INTER_AREA)
        f0 = system_dpi() / int((src_screen or LEGACY_SCREEN).get("dpi", 96)) * zoom
        best = None
        for f in sorted({round(f0 * m, 3) for m in (0.85, 0.92, 1.0, 1.08, 1.15)} | {1.0}):
            w, h = int(tg.shape[1] * f * k), int(tg.shape[0] * f * k)
            if w < 12 or h < 12 or w >= scr.shape[1] or h >= scr.shape[0]:
                continue
            r = cv2.matchTemplate(scr, cv2.resize(tg, (w, h), interpolation=cv2.INTER_AREA), cv2.TM_CCOEFF_NORMED)
            _, mx, _, loc = cv2.minMaxLoc(r)
            if best is None or mx > best[0]:
                best = (mx, loc, w, h)
        if best and best[0] >= 0.55:
            mx, (x, y), w, h = best
            return ox + int((x + w / 2) / k), oy + int((y + h / 2) / k)
        return None

    def click_priority(self, priority, screen, ox, oy, fs, start, loaded, step, seq, n, pri_last):
        """Klik gambar IF prioritas (mis. Get Credits) kalau terlihat. Return 'clicked', alasan stop, atau None."""
        for pt, pg in priority:
            hits = find_group(screen, pg, tpl_threshold(pt, fs["threshold"]))
            hits = self.filter_avoid(screen, hits, pt["name"], ox, oy, fs)
            if not hits:
                continue
            x, y, w, h, score, scale, k = hits[0]
            cx = ox + x + w // 2 + int(pt.get("offset_x", 0))
            cy = oy + y + h // 2 + int(pt.get("offset_y", 0))
            # kalau step flow yang sedang ditunggu memang gambar ini di titik ini -> biar step itu yang klik
            if seq and n and loaded[step][1]:
                for sx, sy, sw, sh, *_ in find_group(screen, loaded[step][1],
                                                     tpl_threshold(loaded[step][0], fs["threshold"])):
                    if abs(ox + sx + sw // 2 - cx) < 25 and abs(oy + sy + sh // 2 - cy) < 25:
                        return None
            key = (cx // 20, cy // 20)
            if time.time() - pri_last.get(key, 0) < 8:
                continue  # baru saja diklik di sini, beri waktu halaman berubah
            if fs.get("stable"):
                st_hits, r = self.confirm_stable(hits, pg, tpl_threshold(pt, fs["threshold"]), pt["name"], start, fs)
                if r:
                    return r
                if not st_hits:
                    continue
                x, y, w, h = st_hits[0][:4]
                cx = ox + x + w // 2 + int(pt.get("offset_x", 0))
                cy = oy + y + h // 2 + int(pt.get("offset_y", 0))
            self.log(f"IF '{pt['name']}' present {score:.0%} -> clicking it first ({cx},{cy})")
            mouse_click(cx, cy, self.s["button"], self.s["double"])
            pri_last[key] = time.time()
            self.last_click = (cx, cy)
            self.tot_clicks += 1
            self.last_pos = get_cursor()
            self.set_state(clicks=self.tot_clicks, action=f"IF {pt['name']} → click first")
            r = self.wait(fs["click_delay"] / 1000.0, start)
            return r or "clicked"
        return None

    def filter_avoid(self, screen, hits, name, ox, oy, fs):
        """
        Buang kecocokan yang sebenarnya gambar 'Jangan diklik' (mis. 'Subscribed' saat step 'Subscribe'):
        gambar jangan-klik terlihat menutupi titik klik DAN kemiripannya >= kemiripan step -> dilewati.
        """
        if not hits or not self.avoid_group:
            return hits
        av = find_group(screen, self.avoid_group, max(0.80, float(fs["threshold"]) - 0.05), find_all=True)
        if not av:
            return hits
        kept = []
        for h in hits:
            x, y, w, hh, score = h[:5]
            cx, cy = x + w / 2, y + hh / 2
            block = next((a for a in av
                          if a[0] - 6 <= cx <= a[0] + a[2] + 6 and a[1] - 6 <= cy <= a[1] + a[3] + 6
                          and a[4] >= score - 0.02), None)
            if block is None:
                kept.append(h)
                continue
            key = (int(cx) // 20, int(cy) // 20)
            if time.time() - self._avoid_logged.get(key, 0) > 10:
                self._avoid_logged[key] = time.time()
                self.log(f"  🚫 '{name}' at ({ox + int(cx)},{oy + int(cy)}) = DO-NOT-CLICK image "
                         f"#{alt_no(self.avoid_group, block[6]) + 1} ({block[4]:.0%}) -> not clicked")
                self.set_state(action="🚫 Do not click → skipped")
        return kept

    def verify_click(self, pre, cx, cy, w, h, t, loaded, step, n, fs, start, trigger=None, nxt=None):
        """
        Klik sudah dilakukan. Pantau area tombol selama jeda klik (min. VERIFY_WATCH detik):
          - berubah dan tetap berubah (Following / Liked / popup tertutup) -> klik masuk, selesai
          - tidak pernah berubah                         -> klik belum masuk  -> klik ulang 1x
          - sempat berubah lalu KEMBALI persis seperti sebelum klik (mis. Following -> Follow lagi,
            follow tidak tersimpan)                      -> klik ulang 1x
        Klik ulang hanya jika tombol kembali SAMA PERSIS dengan sebelum klik (masih "belum"),
        jadi tidak mungkin membatalkan follow/like yang sudah tersimpan.
        Return alasan stop atau None.
        """
        delay = fs["click_delay"] / 1000.0
        watch = max(delay, VERIFY_WATCH)
        t0 = time.time()
        changed_ever, same_run, diff_since = False, 0, None
        post = pre
        while True:
            r = self.wait(0.35, start)
            if r:
                return r
            try:
                post = grab_patch(cx, cy, w, h)
            except Exception:
                return self.wait(max(0.0, delay - (time.time() - t0)), start)
            el = time.time() - t0
            if patch_same(pre, post, VERIFY_TOL):
                same_run += 1
                diff_since = None
            else:
                changed_ever = True
                same_run = 0
                diff_since = diff_since or time.time()
                # sudah berubah stabil >= 1.5 dtk dan jeda klik sudah lewat -> klik masuk
                if el >= delay and time.time() - diff_since >= 1.5:
                    return None
            if el >= watch:
                break
        if same_run < 2:
            return None  # di akhir pantauan tampilan berbeda dari sebelum klik -> klik masuk
        img, ox, oy = grab(fs.get("region"))
        scr = prep(cv2.cvtColor(np.array(img), cv2.COLOR_RGB2BGR), fs["grayscale"])
        if nxt and not nxt[2] and find_group(scr, nxt[1], tpl_threshold(nxt[0], fs["threshold"])):
            # tombol sendiri tidak berubah, tapi step berikutnya (dropdown/popup) baru muncul -> klik masuk
            self.log(f"  '{t['name']}' button looks the same, but '{nxt[0]['name']}' has appeared "
                     f"-> click registered, no re-click")
            return None
        if (step + 1) % n == 0:
            # step terakhir (mis. Get Credits): kalau step 1 tugas berikutnya sudah tampil -> lanjut
            nt, ng = loaded[0]
            if ng and find_group(scr, ng, tpl_threshold(nt, fs["threshold"])):
                return None
        if trigger and find_group(scr, trigger, float(self.s["threshold"])):
            return None
        why = ("changed, then went BACK to how it was before the click (not saved)" if changed_ever
               else "nothing changed after the click (click not registered)")
        self.log(f"  '{t['name']}' {why} -> re-click once")
        self.save_reclick(pre, post, t["name"])
        self.set_state(action="Click not registered → re-click")
        mouse_click(cx, cy, fs["button"], False)
        self.tot_clicks += 1
        self.last_click = (cx, cy)
        self.last_pos = get_cursor()
        self.set_state(clicks=self.tot_clicks)
        if fs["click_delay"] > 0:
            return self.wait(fs["click_delay"] / 1000.0, start)
        return None

    def save_reclick(self, pre, post, name):
        """Simpan foto tombol sebelum & sesudah klik ke folder 'klik_ulang' (untuk dicek)."""
        try:
            d = os.path.join(APP_DIR, "reclicks")
            os.makedirs(d, exist_ok=True)
            for f in sorted(x for x in os.listdir(d) if x.endswith(".png"))[:-29]:
                os.remove(os.path.join(d, f))
            a = cv2.cvtColor(pre.astype(np.uint8), cv2.COLOR_RGB2BGR)
            b = cv2.cvtColor(post.astype(np.uint8), cv2.COLOR_RGB2BGR)
            gap = np.full((a.shape[0], 6, 3), (0, 0, 255), np.uint8)
            img = np.hstack([a, gap, b])
            safe = "".join(c if c.isalnum() else "_" for c in name)[:30]
            ok, buf = cv2.imencode(".png", img)
            if ok:
                buf.tofile(os.path.join(d, time.strftime("%H%M%S") + f"_{safe}.png"))
        except Exception:
            pass

    def log_miss(self, item, fs, label=""):
        """Step tidak ketemu: catat skor tertinggi + simpan screenshot ke folder 'tidak_ketemu'."""
        t, group = item
        if not group:
            return
        try:
            img, ox, oy = grab(fs.get("region"))
            color = cv2.cvtColor(np.array(img), cv2.COLOR_RGB2BGR)
            best = find_group(prep(color, fs["grayscale"]), group, -1.0)
            thr = tpl_threshold(t, fs["threshold"])
            if best:
                x, y, w, h, score, scale, k = best[0]
                note = ""
                ndl = next((n for s_, n in group[k] if s_ == scale), None)
                nc = color_of(ndl) if ndl is not None else None
                if nc is not None:
                    frac = color_diff_frac(color, x, y, nc)
                    if frac > COLOR_MAX_FRAC:
                        note = f" — same shape but DIFFERENT COLOR ({frac:.0%} of pixels), deliberately not clicked"
                self.log(f"    best score '{t['name']}' {score:.0%} (needs {thr:.0%}) "
                         f"at ({ox + x + w // 2},{oy + y + h // 2}) scale {scale:.2f}x{note}")
                cv2.rectangle(color, (x, y), (x + w, y + h), (0, 0, 255), 2)
                cv2.putText(color, f"{score:.0%}", (x, max(12, y - 4)), cv2.FONT_HERSHEY_SIMPLEX, 0.5,
                            (0, 0, 255), 1)
            d = os.path.join(APP_DIR, "not_found")
            os.makedirs(d, exist_ok=True)
            old = sorted(f for f in os.listdir(d) if f.endswith(".png"))
            for f in old[:-29]:  # simpan 30 terakhir saja
                os.remove(os.path.join(d, f))
            safe = "".join(c if c.isalnum() else "_" for c in f"{label}_{t['name']}")[:50]
            fn = os.path.join(d, time.strftime("%H%M%S") + f"_{safe}.png")
            ok, buf = cv2.imencode(".png", color)
            if ok:
                buf.tofile(fn)
        except Exception as e:
            self.log(f"    (failed to save info: {e})")

    def run_mother(self, stages, start):
        n = len(stages)
        rounds = 0
        self.log("Motherflow: " + " -> ".join(
            f"{i + 1}.{st['flow']}" + (f" (click {len(st['trans_loaded'])} steps before switching)"
                                       if st.get("trans_loaded") else "")
            for i, st in enumerate(stages)) + " -> repeat")
        if stages and stages[0].get("avoid_group"):
            self.log(f"🚫 Do not click: {len(stages[0]['avoid_group'])} images (applies to all flows)")
        rg = stages[0]["settings"].get("region") if stages else None
        self.log("Search area for all flows: " + (f"{rg[2] - rg[0]}x{rg[3] - rg[1]} px @ ({rg[0]},{rg[1]})"
                                              if rg else "full screen"))
        changed_page = True  # saat mulai: pemicu langsung berlaku
        while True:
            if self.s["mode"] == "count" and rounds >= self.s["loop_count"]:
                return f"{rounds} motherflow rounds finished"
            for i, st in enumerate(stages):
                self.avoid_group = st.get("avoid_group") or None
                self.set_state(m_stage=i, m_kind="flow", m_label=st["flow"])
                self.log(f"▶ Stage {i + 1}/{n}: flow '{st['flow']}'")
                r, end = self.run_flow(st["loaded"], st["settings"], start, trigger=st["trig_group"],
                                       trigger_click=st.get("trigger_click", False),
                                       max_s=float(st.get("max_min", 0) or 0) * 60,
                                       max_rounds=int(st.get("max_rounds", 0) or 0), label=st["flow"],
                                       armed_start=changed_page, priority=st.get("after_loaded") or None)
                if r:
                    return r
                self.log(f"Stage {i + 1} '{st['flow']}' finished: {end}")
                # ada step dropdown/klik sebelum pindah -> halaman ganti -> tahap berikut boleh langsung pindah.
                # tanpa step itu, halaman masih sama -> pemicu harus hilang dulu (cegah lompat beruntun)
                changed_page = bool(st.get("trans_loaded") or st.get("after_loaded"))
                nxt = stages[(i + 1) % n]["flow"]
                if st.get("trans_loaded") or st.get("after_loaded"):
                    self.set_state(m_kind="trans", m_label=f"to {nxt}")
                    # tunggu halaman tenang dulu (sering masih refresh saat pemicu muncul)
                    self.set_state(action="Waiting for the page to settle…")
                    r = self.wait(TRANS_SETTLE, start)
                    if r:
                        return r
                if st.get("after_loaded"):
                    # IF: gambar ini (mis. Get Credits) ada -> klik dulu; tidak ada -> lanjut
                    self.log(f"✅ IF present -> click first before switching ({len(st['after_loaded'][0][1])} image variants)")
                    r, end = self.run_flow(st["after_loaded"], st["after_settings"], start, once=True,
                                           retry=False, optional=True, label="click first (IF)")
                    if r:
                        return r
                if st.get("trans_loaded"):
                    self.log(f"↪ Steps before switching to '{nxt}' ({len(st['trans_loaded'])} steps)")
                    r, end = self.run_flow(st["trans_loaded"], st["trans_settings"], start, once=True,
                                           label=f"before {nxt}")
                    if r:
                        return r
                    self.log(f"Steps before switching done -> continuing to '{nxt}'")
            rounds += 1
            self.set_state(m_round=rounds)
            self.log(f"Motherflow round {rounds} finished, restarting from stage 1")

    def confirm_stable(self, hits, group, thr, name, start, fs=None):
        """
        Tunggu sampai gambar berhenti bergerak / membesar (mis. popup animasi zoom dari tengah).
        Screenshot ulang beberapa kali; hanya klik jika posisi & ukuran sama di 2 frame berturut-turut.
        Return (hits_stabil, stop_reason).
        """
        fs = fs or self.s
        tol = 3
        prev = hits
        deadline = time.time() + max(0.5, fs.get("stable_max_ms", 4000) / 1000.0)
        while time.time() < deadline:
            r = self.wait(fs["stable_ms"] / 1000.0, start)
            if r:
                return [], r
            img, _, _ = grab(fs.get("region"))
            screen = prep(cv2.cvtColor(np.array(img), cv2.COLOR_RGB2BGR), fs["grayscale"])
            cur = find_group(screen, group, thr, find_all=fs["click_all"])
            stable = [c for c in cur if any(
                abs(c[0] - p[0]) <= tol and abs(c[1] - p[1]) <= tol and
                abs(c[2] - p[2]) <= tol and abs(c[3] - p[3]) <= tol for p in prev)]
            if stable:
                return stable, None
            if not cur:
                self.log(f"  '{name}' disappeared before it was stable, click cancelled")
                return [], None
            prev = cur  # masih bergerak/membesar, cek lagi
        self.log(f"  '{name}' never became stable, click cancelled")
        return [], None

    def save_debug_image(self, color, boxes, loop_no):
        try:
            d = os.path.join(APP_DIR, "debug")
            os.makedirs(d, exist_ok=True)
            img = color.copy()
            for name, hit, ok in boxes:
                x, y, w, h, score, scale = hit[:6]
                col = (0, 200, 0) if ok else (0, 0, 255)
                cv2.rectangle(img, (x, y), (x + w, y + h), col, 3)
                cv2.putText(img, f"{name[-10:]} {score:.0%} {scale:.2f}x", (x, max(15, y - 6)),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.6, col, 2)
            if img.shape[1] > 1920:
                f = 1920 / img.shape[1]
                img = cv2.resize(img, None, fx=f, fy=f, interpolation=cv2.INTER_AREA)
            ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 80])
            if ok:
                buf.tofile(os.path.join(d, f"loop_{loop_no:05d}.jpg"))
            # simpan maksimal 300 gambar terakhir
            files = sorted(f for f in os.listdir(d) if f.startswith("loop_"))
            for old in files[:-300]:
                os.remove(os.path.join(d, old))
        except Exception as e:
            self.log(f"[record] failed to save image: {e}")


# --------------------------------------------------------------------------
# Region selector overlay
# --------------------------------------------------------------------------
class RegionSelector:
    """Overlay layar penuh untuk drag memilih area. callback(pil_crop, (l,t,r,b)) / None."""

    def __init__(self, root, callback, title="Drag to select an area  |  Esc = cancel", delay=0):
        self.root = root
        self.callback = callback
        self.title = title
        self.root.withdraw()
        if delay > 0:
            self.root.after(300, lambda: self._countdown(delay))
        else:
            self.root.after(350, self._open)

    # --- mode timer: beri waktu user membuka dropdown / menu dulu, baru layar difoto
    def _countdown(self, delay):
        self.t_end = time.time() + delay
        t = self.toast = tk.Toplevel(self.root)
        t.overrideredirect(True)
        t.attributes("-topmost", True)
        t.configure(bg="#7C5CFF")
        box = tk.Frame(t, bg="#171A23")
        box.pack(padx=2, pady=2)
        self.t_big = tk.Label(box, text="", bg="#171A23", fg="#FCD34D", font=("Segoe UI", 15, "bold"))
        self.t_big.pack(padx=22, pady=(10, 0))
        tk.Label(box, text="Open the dropdown / menu now (don't click the option)\n"
                 "The screen is captured automatically — press F9 when ready", bg="#171A23", fg="#E8EAF0",
                 font=("Segoe UI", 10), justify="center").pack(padx=22, pady=(2, 12))
        t.update_idletasks()
        rect = wintypes.RECT()
        user32.SystemParametersInfoW(48, 0, ctypes.byref(rect), 0)
        x = (rect.left + rect.right - t.winfo_reqwidth()) // 2
        t.geometry(f"+{x}+{rect.top + 20}")
        t.update_idletasks()
        try:
            hwnd = user32.GetAncestor(t.winfo_id(), 2)
            user32.SetWindowDisplayAffinity(hwnd, 0x11)  # tidak ikut terfoto
            ex = user32.GetWindowLongW(hwnd, -20)
            # tembus klik + tidak mencuri fokus (agar dropdown tidak tertutup)
            user32.SetWindowLongW(hwnd, -20, ex | 0x80000 | 0x20 | 0x80 | 0x08000000)
        except Exception:
            pass
        self._tick()

    def _tick(self):
        left = self.t_end - time.time()
        if left <= 0 or key_pressed(VK_F9):
            self.toast.destroy()
            self.root.after(120, self._open)
            return
        self.t_big.configure(text=f"⏱  Capturing screen in {int(left + 0.999)} s")
        self.root.after(50, self._tick)

    def _open(self):
        l, t, w, h = virtual_screen()
        self.vl, self.vt = l, t
        self.shot = ImageGrab.grab(bbox=(l, t, l + w, t + h), all_screens=True)
        dim = Image.blend(self.shot, Image.new("RGB", self.shot.size, (0, 0, 0)), 0.35)

        self.win = tk.Toplevel(self.root)
        self.win.overrideredirect(True)
        self.win.geometry(f"{w}x{h}{l:+d}{t:+d}")
        self.win.attributes("-topmost", True)
        self.canvas = tk.Canvas(self.win, width=w, height=h, highlightthickness=0, cursor="cross")
        self.canvas.pack()
        self.tkimg = ImageTk.PhotoImage(dim)
        self.canvas.create_image(0, 0, anchor="nw", image=self.tkimg)
        self.canvas.create_text(20, 20, anchor="nw", text=self.title, fill="yellow",
                                font=("Segoe UI", 16, "bold"))
        self.rect = None
        self.sx = self.sy = 0
        self.canvas.bind("<ButtonPress-1>", self._press)
        self.canvas.bind("<B1-Motion>", self._drag)
        self.canvas.bind("<ButtonRelease-1>", self._release)
        self.win.bind("<Escape>", lambda e: self._finish(None))
        self.win.focus_force()

    def _press(self, e):
        self.sx, self.sy = e.x, e.y
        if self.rect:
            self.canvas.delete(self.rect)
        self.rect = self.canvas.create_rectangle(e.x, e.y, e.x, e.y, outline="red", width=2)

    def _drag(self, e):
        self.canvas.coords(self.rect, self.sx, self.sy, e.x, e.y)

    def _release(self, e):
        x0, x1 = sorted((self.sx, e.x))
        y0, y1 = sorted((self.sy, e.y))
        if x1 - x0 < 4 or y1 - y0 < 4:
            return
        crop = self.shot.crop((x0, y0, x1, y1))
        self._finish((crop, (x0 + self.vl, y0 + self.vt, x1 + self.vl, y1 + self.vt)))

    def _finish(self, result):
        self.win.destroy()
        self.root.deiconify()
        self.callback(result)



# --------------------------------------------------------------------------
# GUI  (CustomTkinter)
# --------------------------------------------------------------------------
APP_NAME = "Macro Image"
BRAND = "THXPLAY"
APP_VERSION = "1.1.2"


# ---------------- auto update ----------------
# Sumber update = folder (mis. flashdisk / folder bersama / OneDrive) atau URL, berisi:
#   version.json  {"version": "1.2.0", "file": "MacroImage.exe", "sha256": "...", "notes": "..."}
#   MacroImage.exe
UPDATE_MANIFEST = "version.json"
# sumber update bawaan: rilis terbaru di GitHub (repo publik thxplay/MacroImage)
DEFAULT_UPDATE_SOURCE = "https://github.com/thxplay/MacroImage/releases/latest/download/version.json"


def version_tuple(v):
    out = []
    for part in str(v).strip().lstrip("vV").split("."):
        num = "".join(ch for ch in part if ch.isdigit())
        out.append(int(num) if num else 0)
    return tuple(out + [0] * (3 - len(out)))


def _is_url(src):
    return str(src).lower().startswith(("http://", "https://"))


def read_update_manifest(source):
    """Baca version.json dari sumber update. Return dict (version, file, sha256, notes, _file_ref)."""
    import urllib.request
    import urllib.parse
    src = str(source).strip().strip('"')
    if _is_url(src):
        url = src if src.lower().endswith(".json") else src.rstrip("/") + "/" + UPDATE_MANIFEST
        req = urllib.request.Request(url, headers={"User-Agent": "MacroImage-updater"})
        with urllib.request.urlopen(req, timeout=8) as r:
            data = json.loads(r.read().decode("utf-8-sig"))
        f = data.get("file") or "MacroImage.exe"
        data["_file_ref"] = f if _is_url(f) else urllib.parse.urljoin(url, f)
    else:
        path = src if src.lower().endswith(".json") else os.path.join(src, UPDATE_MANIFEST)
        with open(path, encoding="utf-8-sig") as fh:
            data = json.load(fh)
        f = data.get("file") or "MacroImage.exe"
        data["_file_ref"] = f if (_is_url(f) or os.path.isabs(f)) else os.path.join(os.path.dirname(path), f)
    if not data.get("version"):
        raise ValueError("version.json has no version")
    return data


def fetch_update_file(manifest, dest, prog=None):
    """Unduh / salin exe baru ke dest, cek ukuran & sha256. prog: dict diisi got/total (byte). Raise kalau gagal."""
    import hashlib
    import urllib.request
    ref = manifest["_file_ref"]
    tmp = dest + ".part"
    prog = prog if prog is not None else {}
    if _is_url(ref):
        req = urllib.request.Request(ref, headers={"User-Agent": "MacroImage-updater"})
        src = urllib.request.urlopen(req, timeout=60)
        prog["total"] = int(src.headers.get("Content-Length") or 0)
    else:
        src = open(ref, "rb")
        prog["total"] = os.path.getsize(ref)
    prog["got"] = 0
    with src, open(tmp, "wb") as f:
        for chunk in iter(lambda: src.read(1 << 18), b""):
            f.write(chunk)
            prog["got"] += len(chunk)
    if os.path.getsize(tmp) < 1_000_000:
        os.remove(tmp)
        raise ValueError("the downloaded file is too small to be the app")
    want = str(manifest.get("sha256") or "").lower()
    if want:
        h = hashlib.sha256()
        with open(tmp, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        if h.hexdigest() != want:
            os.remove(tmp)
            raise ValueError("checksum does not match (file damaged or incomplete)")
    os.replace(tmp, dest)


def write_update_script(bat, exe, new, pid):
    """Skrip kecil: tunggu app (pid) tertutup, ganti exe lama dengan yang baru, buka lagi, hapus diri sendiri."""
    script = "\r\n".join([
        "@echo off",
        f'cd /d "{os.path.dirname(exe)}"',
        ":wait",
        f'"%SystemRoot%\\System32\\tasklist.exe" /FI "PID eq {pid}" /NH 2>nul | "%SystemRoot%\\System32\\find.exe" " {pid} " >nul',
        'if not errorlevel 1 ("%SystemRoot%\\System32\\ping.exe" -n 2 127.0.0.1 >nul & goto wait)',
        "set n=0",
        ":retry",
        f'move /Y "{new}" "{exe}" >nul 2>&1',
        "if not errorlevel 1 goto ok",
        "set /a n+=1",
        "if %n% geq 30 goto ok",
        '"%SystemRoot%\\System32\\ping.exe" -n 2 127.0.0.1 >nul',
        "goto retry",
        ":ok",
        f'start "" "{exe}"',
        '(goto) 2>nul & del "%~f0"',
        ""])
    with open(bat, "w", encoding="mbcs", errors="replace") as f:
        f.write(script)

BG = "#0F1117"
CARD = "#171A23"
CARD2 = "#1F2330"
BORDER = "#2A2F3D"
TEXT = "#E8EAF0"
MUTED = "#8B93A7"
ACCENT = "#7C5CFF"
ACCENT_H = "#6847F0"
GREEN = "#16A34A"
GREEN_H = "#15803D"
RED = "#DC2626"
RED_H = "#B91C1C"

MODE_LABELS = {"infinite": "Continuous", "duration": "Duration", "count": "Loop count"}
MODE_KEYS = {v: k for k, v in MODE_LABELS.items()}


def resource_path(name):
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, name)


def tpl_threshold(t, global_thr):
    """Akurasi gambar: pakai akurasi khusus jika diaktifkan, selain itu akurasi utama."""
    if t.get("custom_threshold"):
        return float(t.get("threshold", global_thr))
    return float(global_thr)


def set_icon(win):
    path = resource_path("icon.ico")
    if os.path.exists(path):
        # CustomTkinter memasang ikon bawaannya ~200ms setelah dibuat, jadi timpa sesudahnya
        def apply():
            try:
                if win.winfo_exists():
                    win.iconbitmap(path)
            except tk.TclError:
                pass
        win.after(260, apply)


def center_on(win, parent, w, h):
    parent.update_idletasks()
    x = parent.winfo_rootx() + (parent.winfo_width() - w) // 2
    y = parent.winfo_rooty() + (parent.winfo_height() - h) // 3
    win.geometry(f"{w}x{h}+{max(0, x)}+{max(0, y)}")


def font(size, weight="normal", family="Segoe UI"):
    return ctk.CTkFont(family=family, size=size, weight=weight)


class InputDialog:
    """Dialog input teks bergaya CTk (dengan nilai awal)."""

    def __init__(self, root, title, label, initial=""):
        self.value = None
        w = self.w = ctk.CTkToplevel(root, fg_color=BG)
        w.title(title)
        w.resizable(False, False)
        w.transient(root)
        set_icon(w)
        center_on(w, root, 360, 170)
        ctk.CTkLabel(w, text=label, font=font(13), text_color=TEXT).pack(anchor="w", padx=20, pady=(18, 6))
        self.var = tk.StringVar(value=initial)
        self.entry = ctk.CTkEntry(w, textvariable=self.var, height=36, fg_color=CARD2,
                                  border_color=BORDER, font=font(13))
        self.entry.pack(fill="x", padx=20)
        btns = ctk.CTkFrame(w, fg_color="transparent")
        btns.pack(fill="x", padx=20, pady=16)
        ctk.CTkButton(btns, text="OK", width=96, fg_color=ACCENT, hover_color=ACCENT_H,
                      command=self.ok).pack(side="right")
        ctk.CTkButton(btns, text="Cancel", width=96, fg_color=CARD2, hover_color=BORDER,
                      command=w.destroy).pack(side="right", padx=8)
        w.bind("<Return>", lambda e: self.ok())
        w.bind("<Escape>", lambda e: w.destroy())
        w.after(150, self._focus)
        root.wait_window(w)

    def _focus(self):
        try:
            self.w.grab_set()
            self.entry.focus_set()
        except tk.TclError:
            pass

    def ok(self):
        self.value = self.var.get().strip()
        self.w.destroy()


class StepHUD:
    """Panel info melayang saat macro berjalan: step, countdown, sisa waktu.
    Tidak ikut ter-screenshot (jadi tidak mengganggu deteksi) dan tembus klik."""

    W, H = 330, 176
    EXCLUDE_FROM_CAPTURE = True

    def __init__(self, root, position="Top right", mother=False):
        self.root = root
        self.mother = mother
        if mother:
            self.H = 204
        self._n_dots = -1
        w = self.w = ctk.CTkToplevel(root, fg_color=BORDER)
        w.overrideredirect(True)
        w.attributes("-topmost", True)
        w.attributes("-alpha", 0.94)
        self._place(position)

        box = ctk.CTkFrame(w, fg_color=CARD, corner_radius=0)
        box.pack(fill="both", expand=True, padx=1, pady=1)
        top = ctk.CTkFrame(box, fg_color="transparent")
        top.pack(fill="x", padx=14, pady=(10, 0))
        self.l_dot = ctk.CTkLabel(top, text="●", font=font(12), text_color="#F59E0B")
        self.l_dot.pack(side="left")
        self.l_title = ctk.CTkLabel(top, text="PREPARING…", font=font(11, "bold"), text_color=MUTED)
        self.l_title.pack(side="left", padx=6)
        ctk.CTkLabel(top, text="F8 = stop", font=font(10), text_color=MUTED).pack(side="right")
        self.l_stage = self.l_cond = None
        if mother:
            self.stage_box = ctk.CTkFrame(box, fg_color="#2A2350", corner_radius=6, height=24)
            self.stage_box.pack(fill="x", padx=12, pady=(4, 0))
            self.l_stage = ctk.CTkLabel(self.stage_box, text="", font=font(11, "bold"), text_color="#C4B5FD",
                                        anchor="w", height=22)
            self.l_stage.pack(side="left", padx=(8, 0))
            self.l_cond = ctk.CTkLabel(self.stage_box, text="", font=font(10), text_color="#C4B5FD", height=22)
            self.l_cond.pack(side="right", padx=(0, 8))

        self.l_big = ctk.CTkLabel(box, text="", font=font(26, "bold"), text_color=TEXT, anchor="w")
        self.l_big.pack(fill="x", padx=14)
        self.l_name = ctk.CTkLabel(box, text="", font=font(12), text_color=TEXT, anchor="w")
        self.l_name.pack(fill="x", padx=14)
        self.dots = ctk.CTkFrame(box, fg_color="transparent", height=10)
        self.dots.pack(fill="x", padx=14, pady=(4, 2))
        self.bar = ctk.CTkProgressBar(box, height=6, progress_color=ACCENT, fg_color=CARD2)
        self.bar.pack(fill="x", padx=14, pady=(4, 2))
        self.bar.set(0)
        self.l_info = ctk.CTkLabel(box, text="", font=font(11), text_color=MUTED, anchor="w")
        self.l_info.pack(fill="x", padx=14)
        self.l_foot = ctk.CTkLabel(box, text="", font=font(10), text_color=MUTED, anchor="w")
        self.l_foot.pack(fill="x", padx=14, pady=(0, 8))
        w.after(60, self._win32_tweaks)

    def _place(self, position):
        # area kerja monitor utama (tanpa taskbar), dalam pixel fisik
        rect = wintypes.RECT()
        user32.SystemParametersInfoW(48, 0, ctypes.byref(rect), 0)
        try:
            sc = ctk.ScalingTracker.get_window_scaling(self.w)
        except Exception:
            sc = 1.0
        L, T, R, B = (v / sc for v in (rect.left, rect.top, rect.right, rect.bottom))
        m = 16
        x = L + m if "left" in position.lower() or "Kiri" in position else R - self.W - m
        y = B - self.H - m if ("bottom" in position.lower() or "bawah" in position) else T + m
        self.w.geometry(f"{self.W}x{self.H}+{int(x)}+{int(y)}")

    def _win32_tweaks(self):
        try:
            hwnd = user32.GetAncestor(self.w.winfo_id(), 2)  # GA_ROOT
            if self.EXCLUDE_FROM_CAPTURE:
                user32.SetWindowDisplayAffinity(hwnd, 0x11)  # WDA_EXCLUDEFROMCAPTURE (Win10 2004+)
            GWL_EXSTYLE = -20
            ex = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            # layered + tembus klik + tidak muncul di taskbar + tidak mencuri fokus
            user32.SetWindowLongW(hwnd, GWL_EXSTYLE, ex | 0x80000 | 0x20 | 0x80 | 0x08000000)
        except Exception:
            pass

    def _set_dots(self, n, cur, seq):
        n = min(n, 14)
        if n != self._n_dots:
            for c in self.dots.winfo_children():
                c.destroy()
            self._dot_w = [ctk.CTkFrame(self.dots, width=16, height=6, corner_radius=3, fg_color=BORDER)
                           for _ in range(n)]
            for d in self._dot_w:
                d.pack(side="left", padx=2)
            self._n_dots = n
        for i, d in enumerate(self._dot_w):
            if not seq:
                col = ACCENT
            else:
                col = ACCENT if i == cur else ("#4C3FA0" if i < cur else BORDER)
            d.configure(fg_color=col)

    @staticmethod
    def _mmss(sec):
        sec = max(0, int(sec))
        return f"{sec // 60}:{sec % 60:02d}"

    def update(self, st):
        if not self.w.winfo_exists():
            return
        now = time.time()
        ph = st.get("phase", "loading")
        n = st.get("steps", 0)
        seq = st.get("seq", False)
        step = st.get("step", 0)
        names = st.get("names", [])
        alts = st.get("alts", [])

        if ph == "loading":
            self.l_title.configure(text="PREPARING…", text_color=MUTED)
            return
        if ph == "countdown":
            left = st.get("countdown_end", now) - now
            self.l_dot.configure(text_color="#F59E0B")
            self.l_title.configure(text="STARTING IN", text_color="#F59E0B")
            self.l_big.configure(text=f"{max(1, int(left + 0.999))} s" if left > 0 else "Go!")
            first = names[0] if names else ""
            if st.get("m_on"):
                self.l_stage.configure(text=f"STAGE 1/{st.get('m_total', 1)}  ·  {st.get('m_label', '')[:24]}")
            self.l_name.configure(text=(f"First: Step 1 · {first}" if (seq and n) else f"{n} images will be searched"))
            self.l_info.configure(text="Let go of the mouse, don't move it")
            tot = st.get("countdown_total") or 1
            self.bar.configure(progress_color="#F59E0B")
            self.bar.set(max(0.0, min(1.0, left / tot)))
            self._set_dots(n, 0, seq)
            self.l_foot.configure(text="")
            return

        # running / done
        self.l_dot.configure(text_color="#22C55E" if ph == "running" else MUTED)
        self.l_title.configure(text="RUNNING" if ph == "running" else "FINISHED",
                               text_color="#22C55E" if ph == "running" else MUTED)
        action = st.get("action", "")
        m_on = st.get("m_on")
        if m_on and self.l_stage is not None:
            lbl = st.get("m_label", "")[:22]
            if st.get("m_kind") == "trans":
                self.stage_box.configure(fg_color="#3A2E12")
                self.l_stage.configure(text=f"🎯 TRIGGER FOUND  ·  click first", text_color="#FCD34D")
                self.l_cond.configure(text=f"then {lbl}"[:26], text_color="#FCD34D")
            else:
                self.stage_box.configure(fg_color="#2A2350")
                self.l_stage.configure(text=f"STAGE {st.get('m_stage', 0) + 1}/{st.get('m_total', 1)}  ·  {lbl}",
                                       text_color="#C4B5FD")
                # syarat pindah tahap
                bits = []
                if st.get("trig"):
                    bits.append("trigger")
                if st.get("stage_max_s"):
                    bits.append(self._mmss(st["stage_max_s"] - (now - st.get("stage_since", now))))
                if st.get("stage_max_rounds"):
                    bits.append(f"{st.get('cycles', 0)}/{st['stage_max_rounds']}x")
                self.l_cond.configure(text=("switch: " + " / ".join(bits)) if bits else "", text_color="#C4B5FD")
        if seq and n:
            self.l_big.configure(text=f"Step {step + 1} / {n}")
            nm = names[step] if step < len(names) else ""
            k = alts[step] if step < len(alts) else 1
            self.l_name.configure(text=nm + (f"   ·   {k} images (OR)" if k > 1 else ""))
            to = st.get("step_timeout", 0) or 0
            waited = now - st.get("step_since", now)
            if to > 0:
                left = to - waited
                self.bar.configure(progress_color="#F59E0B" if left < min(5, to / 3) else ACCENT)
                self.bar.set(max(0.0, min(1.0, left / to)))
                self.l_info.configure(text=f"{action}   ·   next step in {max(0, int(left + 0.999))} s")
            else:
                self.bar.configure(progress_color=ACCENT)
                self.bar.set(0)
                self.l_info.configure(text=f"{action}   ·   waiting {int(waited)} s (no limit)")
        elif not n:
            self.l_big.configure(text="Waiting…")
            self.l_name.configure(text="Only looking for the trigger image")
            self.bar.set(0)
            self.l_info.configure(text=action)
        else:
            self.l_big.configure(text="All images")
            self.l_name.configure(text=f"{n} images searched every loop")
            self.bar.set(0)
            self.l_info.configure(text=action)
        self._set_dots(n, step, seq)

        parts = []
        if m_on:
            parts.append(f"Mother round {st.get('m_round', 0) + 1}")
        elif seq:
            parts.append(f"Round {st.get('cycles', 0) + 1}")
        parts.append(f"{st.get('clicks', 0)} clicks")
        mode = st.get("mode")
        if mode == "duration":
            parts.append(f"left {self._mmss(st.get('duration_s', 0) - (now - st.get('start', now)))}")
        elif mode == "count":
            if m_on:
                parts.append(f"{st.get('m_round', 0)}/{st.get('loop_count', 0)}")
            else:
                done = st.get("cycles", 0) if seq else st.get("loops", 0)
                parts.append(f"{done}/{st.get('loop_count', 0)} {'rounds' if seq else 'loops'}")
        else:
            parts.append(f"elapsed {self._mmss(now - st.get('start', now))}")
        self.l_foot.configure(text="   ·   ".join(parts))

    def close(self):
        try:
            self.w.destroy()
        except Exception:
            pass


class App:
    def __init__(self, root):
        self.root = root
        root.title(f"{APP_NAME}  —  by {BRAND}")
        self.base_h = 1120
        self._fit_to_screen(self.base_h)
        root.geometry(f"560x{self.base_h}")
        root.minsize(520, 640)
        root.configure(fg_color=BG)
        set_icon(root)
        os.makedirs(TEMPLATE_DIR, exist_ok=True)

        self.templates = []
        self.stages = []          # tahap-tahap motherflow
        self.mother_trigger = []  # gambar pemicu pindah (sama untuk semua tahap)
        self.mother_after = []  # IF: diklik dulu kalau ada saat pemicu ketemu (semua tahap)
        self.mother_after_wait = 5.0
        self.mother_avoid = []  # gambar yang TIDAK BOLEH diklik (semua tahap)
        self._athumbs = []
        self._vthumbs = []
        self._mthumbs = []
        self.is_mother = False
        self._sthumbs = []
        self.flows = {}
        self.current_flow = None
        self.worker = None
        self.logq = queue.Queue()
        self.region = None
        self.region_screen = None
        self._thumbs = []
        self._f7_was_down = False
        self._adv = None
        self._logwin = None
        self.log_lines = []
        self.hud = None
        self.app_cfg = {"update_source": DEFAULT_UPDATE_SOURCE, "auto_update": True}

        root.report_callback_exception = self.on_tk_error
        self._build_vars()
        self._build_ui()
        self.default_settings = self.collect_settings()  # untuk flow baru
        self.load_config()
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.root.after(100, self._poll)
        self.root.after(2500, lambda: self.check_update(manual=False))

    def _fit_to_screen(self, need_h):
        """Kecilkan skala UI jika layar (mis. laptop 125%) tidak cukup tinggi."""
        try:
            rect = wintypes.RECT()
            user32.SystemParametersInfoW(48, 0, ctypes.byref(rect), 0)
            dpi = ctk.ScalingTracker.get_window_scaling(self.root)
            avail = (rect.bottom - rect.top) / max(dpi, 0.5) - 45
            if need_h > avail:
                f = max(0.7, avail / need_h)
                ctk.set_widget_scaling(f)
                ctk.set_window_scaling(f)
        except Exception:
            pass

    # ---------------- variables ----------------
    def _build_vars(self):
        self.v_threshold = tk.DoubleVar(value=0.85)
        self.v_interval = tk.IntVar(value=1000)
        self.v_click_delay = tk.IntVar(value=3000)
        self.v_start_delay = tk.IntVar(value=3)
        self.v_mode = tk.StringVar(value="infinite")
        self.v_duration = tk.DoubleVar(value=5)
        self.v_count = tk.IntVar(value=100)
        self.v_stop_move = tk.BooleanVar(value=True)
        self.v_move_tol = tk.IntVar(value=15)
        self.v_button = tk.StringVar(value="Left")
        self.v_double = tk.BooleanVar(value=False)
        self.v_return = tk.BooleanVar(value=False)
        self.v_gray = tk.BooleanVar(value=True)
        self.v_click_all = tk.BooleanVar(value=False)
        self.v_first_only = tk.BooleanVar(value=False)
        self.v_log_miss = tk.BooleanVar(value=False)
        self.v_minimize = tk.BooleanVar(value=True)
        self.v_debug = tk.BooleanVar(value=False)
        self.v_stable = tk.BooleanVar(value=True)
        self.v_stable_ms = tk.IntVar(value=150)
        self.v_sequence = tk.BooleanVar(value=True)
        self.v_step_timeout = tk.DoubleVar(value=15)
        self.v_hud = tk.BooleanVar(value=True)
        self.v_hud_pos = tk.StringVar(value="Top right")
        self.v_multiscale = tk.BooleanVar(value=True)
        self.v_scale_min = tk.DoubleVar(value=0.6)
        self.v_scale_max = tk.DoubleVar(value=1.5)
        self.v_scale_steps = tk.IntVar(value=10)
        self.v_region_text = tk.StringVar(value="Full screen")
        self.v_flow = tk.StringVar()
        self.v_mode_ui = tk.StringVar(value=MODE_LABELS["infinite"])

        self.v_threshold.trace_add("write", lambda *a: self._update_acc_label())
        self.v_mode.trace_add("write", lambda *a: self._sync_mode_ui())
        self.v_stop_move.trace_add("write", lambda *a: self._sync_mode_ui())
        self.v_sequence.trace_add("write", lambda *a: self._on_seq_changed())

    # ---------------- layout ----------------
    def _card(self, parent, title, subtitle=None):
        card = ctk.CTkFrame(parent, fg_color=CARD, corner_radius=14, border_width=1, border_color=BORDER)
        card.pack(fill="x", padx=16, pady=(0, 12))
        head = ctk.CTkFrame(card, fg_color="transparent")
        head.pack(fill="x", padx=16, pady=(12, 4))
        box = ctk.CTkFrame(head, fg_color="transparent")
        box.pack(side="left")
        ctk.CTkLabel(box, text=title, font=font(15, "bold"), text_color=TEXT).pack(anchor="w")
        if subtitle:
            ctk.CTkLabel(box, text=subtitle, font=font(11), text_color=MUTED).pack(anchor="w")
        return card, head

    def _build_ui(self):
        root = self.root

        # ---- header
        hdr = ctk.CTkFrame(root, fg_color=CARD, corner_radius=0, height=72)
        hdr.pack(fill="x")
        hdr.pack_propagate(False)
        try:
            ico = Image.open(resource_path("icon.ico")).convert("RGBA")
            self._logo = ctk.CTkImage(light_image=ico, dark_image=ico, size=(42, 42))
            ctk.CTkLabel(hdr, text="", image=self._logo).pack(side="left", padx=(18, 12))
        except Exception:
            logo = ctk.CTkFrame(hdr, width=42, height=42, corner_radius=12, fg_color=ACCENT)
            logo.pack(side="left", padx=(18, 12))
        tb = ctk.CTkFrame(hdr, fg_color="transparent")
        tb.pack(side="left")
        ctk.CTkLabel(tb, text=APP_NAME, font=font(19, "bold"), text_color=TEXT).pack(anchor="w")
        ctk.CTkLabel(tb, text=f"Image-based auto clicker  ·  v{APP_VERSION}", font=font(11), text_color=MUTED).pack(anchor="w")
        badge = ctk.CTkFrame(hdr, fg_color=CARD2, corner_radius=10, border_width=1, border_color=BORDER)
        badge.pack(side="right", padx=18)
        ctk.CTkLabel(badge, text="by ", font=font(11), text_color=MUTED).pack(side="left", padx=(10, 0), pady=4)
        ctk.CTkLabel(badge, text=BRAND, font=font(11, "bold"), text_color=ACCENT).pack(side="left", padx=(0, 10), pady=4)

        # ---- footer (dipasang dulu supaya selalu di bawah)
        foot = ctk.CTkFrame(root, fg_color="transparent")
        foot.pack(side="bottom", fill="x", padx=16, pady=(0, 10))
        ctk.CTkButton(foot, text="⚙  Settings", width=10, height=30, fg_color="transparent",
                      hover_color=CARD2, text_color=TEXT, font=font(12),
                      command=self.open_advanced).pack(side="left")
        ctk.CTkButton(foot, text="📋  Log", width=10, height=30, fg_color="transparent",
                      hover_color=CARD2, text_color=TEXT, font=font(12),
                      command=self.open_log).pack(side="left", padx=4)
        ctk.CTkButton(foot, text="💾  Save config", width=10, height=30, fg_color="transparent",
                      hover_color=CARD2, text_color=TEXT, font=font(12),
                      command=self.export_config).pack(side="left", padx=(0, 4))
        ctk.CTkButton(foot, text="📂  Load config", width=10, height=30, fg_color="transparent",
                      hover_color=CARD2, text_color=TEXT, font=font(12),
                      command=self.import_config).pack(side="left")
        cr = ctk.CTkFrame(foot, fg_color="transparent")
        cr.pack(side="right")
        ctk.CTkLabel(cr, text="created by ", font=font(11), text_color=MUTED).pack(side="left")
        ctk.CTkLabel(cr, text=BRAND, font=font(11, "bold"), text_color=ACCENT).pack(side="left")

        body = ctk.CTkFrame(root, fg_color="transparent")
        body.pack(fill="both", expand=True)

        # ---- flow
        fr = ctk.CTkFrame(body, fg_color="transparent")
        fr.pack(fill="x", padx=16, pady=(14, 12))
        self.l_flow_kind = ctk.CTkLabel(fr, text="FLOW", font=font(11, "bold"), text_color=MUTED, width=86,
                                        anchor="w")
        self.l_flow_kind.pack(side="left")
        self.flow_menu = ctk.CTkOptionMenu(
            fr, variable=self.v_flow, values=[""], command=self.on_flow_selected, height=36,
            fg_color=CARD2, button_color=CARD2, button_hover_color=BORDER, text_color=TEXT,
            dropdown_fg_color=CARD2, dropdown_hover_color=ACCENT, dropdown_text_color=TEXT,
            font=font(13, "bold"), dropdown_font=font(13), dynamic_resizing=False)
        self.flow_menu.pack(side="left", padx=10, fill="x", expand=True)
        self.flow_add = ctk.CTkButton(fr, text="＋", width=36, height=36, fg_color=ACCENT, hover_color=ACCENT_H,
                                      font=font(16, "bold"), command=self.show_add_menu)
        self.flow_add.pack(side="left")
        self.flow_more = ctk.CTkButton(fr, text="⋯", width=36, height=36, fg_color=CARD2,
                                       hover_color=BORDER, font=font(16, "bold"), command=self.show_flow_menu)
        self.flow_more.pack(side="left", padx=(6, 0))

        # ---- 1. gambar
        card, head = self._card(body, "Steps & images", "⏱ = capture dropdown  ·  ⇣ = scroll step")
        self.card_steps = card
        ctk.CTkButton(head, text="📁", width=34, height=32, fg_color=CARD2, hover_color=BORDER,
                      command=self.add_file).pack(side="right")
        ctk.CTkButton(head, text="⇣", width=34, height=32, fg_color=CARD2, hover_color=BORDER, font=font(15, "bold"),
                      command=self.add_scroll_step).pack(side="right", padx=(6, 0))
        ctk.CTkButton(head, text="⏱", width=34, height=32, fg_color=CARD2, hover_color=BORDER, font=font(14),
                      command=lambda: self.capture_template(CAPTURE_DELAY)).pack(side="right", padx=(6, 0))
        ctk.CTkButton(head, text="＋ New Step", height=32, fg_color=ACCENT, hover_color=ACCENT_H,
                      font=font(12, "bold"), command=self.capture_template).pack(side="right", padx=6)
        self.list_frame = ctk.CTkScrollableFrame(card, height=196, fg_color=CARD2, corner_radius=10,
                                                 scrollbar_button_color=BORDER)
        self.list_frame.pack(fill="x", padx=12, pady=(6, 6))
        sw = dict(progress_color=ACCENT, font=font(12), text_color=TEXT)
        ctk.CTkSwitch(card, text="Step mode  (in order 1 → 2 → 3, no skipping)", variable=self.v_sequence,
                      onvalue=True, offvalue=False, **sw).pack(anchor="w", padx=16, pady=(4, 2))
        self.step_to_row = ctk.CTkFrame(card, fg_color="transparent")
        ctk.CTkLabel(self.step_to_row, text="Jump to the next step if not found within",
                     font=font(11), text_color=MUTED).pack(side="left")
        ctk.CTkEntry(self.step_to_row, textvariable=self.v_step_timeout, width=52, height=28, fg_color=CARD2,
                     border_color=BORDER, justify="center").pack(side="left", padx=6)
        ctk.CTkLabel(self.step_to_row, text="sec", font=font(11), text_color=MUTED).pack(side="left")
        self.step_to_hint = ctk.CTkLabel(card, text="0 = keep waiting until the image appears",
                                         font=font(10), text_color=MUTED)
        self.step_pad = ctk.CTkFrame(card, fg_color="transparent", height=8)
        self.step_pad.pack()

        # ---- 1b. motherflow (gabungan flow) -- menggantikan kartu step jika flow = motherflow
        card, head = self._card(body, "⛓  Motherflow", "Combines flows that run one after another")
        self.card_mother = card
        ctk.CTkButton(head, text="＋ Add Flow", height=32, fg_color=ACCENT, hover_color=ACCENT_H,
                      font=font(12, "bold"), command=lambda: self.edit_stage(None)).pack(side="right")
        tr = ctk.CTkFrame(card, fg_color="#211C3D", corner_radius=10, border_width=1, border_color="#3B2F7A")
        tr.pack(fill="x", padx=12, pady=(2, 0))
        trh = ctk.CTkFrame(tr, fg_color="transparent")
        trh.pack(fill="x", padx=10, pady=(5, 0))
        ctk.CTkLabel(trh, text="🎯  Switch trigger image", font=font(12, "bold"), text_color="#C4B5FD").pack(side="left")
        ctk.CTkLabel(trh, text="  same for all flows", font=font(10), text_color=MUTED).pack(side="left")
        self.mtrig_add = ctk.CTkButton(trh, text="＋", width=30, height=24, fg_color=ACCENT, hover_color=ACCENT_H,
                                       font=font(13, "bold"))
        self.mtrig_add.configure(command=lambda: self.add_mtrig_menu(self.mtrig_add))
        self.mtrig_add.pack(side="right")
        self.mtrig_box = ctk.CTkFrame(tr, fg_color="transparent", height=30)
        self.mtrig_box.pack(fill="x", padx=10, pady=(2, 5))
        # IF: saat pemicu ketemu, gambar ini (mis. Get Credits) diklik dulu kalau ada, baru step dropdown
        af = ctk.CTkFrame(card, fg_color="#14302A", corner_radius=10, border_width=1, border_color="#1F5C4A")
        af.pack(fill="x", padx=12, pady=(5, 0))
        afh = ctk.CTkFrame(af, fg_color="transparent")
        afh.pack(fill="x", padx=10, pady=(5, 0))
        ctk.CTkLabel(afh, text="IF", width=22, height=18, corner_radius=4, fg_color="#78350F", text_color="#FCD34D",
                     font=font(10, "bold")).pack(side="left", padx=(0, 6))
        ctk.CTkLabel(afh, text="Click first if present", font=font(12, "bold"), text_color="#6EE7B7").pack(side="left")
        ctk.CTkLabel(afh, text="  priority · all flows", font=font(10), text_color=MUTED).pack(side="left")
        self.mafter_add = ctk.CTkButton(afh, text="＋", width=30, height=24, fg_color=GREEN, hover_color="#15803D",
                                        font=font(13, "bold"))
        self.mafter_add.configure(command=lambda: self.add_mafter_menu(self.mafter_add))
        self.mafter_add.pack(side="right")
        ctk.CTkLabel(afh, text="s", font=font(10), text_color=MUTED).pack(side="right", padx=(2, 8))
        self.v_after_wait = tk.StringVar(value="5")
        e = ctk.CTkEntry(afh, textvariable=self.v_after_wait, width=36, height=24, font=font(11), justify="center")
        e.pack(side="right")
        e.bind("<FocusOut>", lambda _e: self._after_wait_changed())
        e.bind("<Return>", lambda _e: self._after_wait_changed())
        ctk.CTkLabel(afh, text="wait", font=font(10), text_color=MUTED).pack(side="right", padx=(0, 4))
        self.mafter_box = ctk.CTkFrame(af, fg_color="transparent", height=30)
        self.mafter_box.pack(fill="x", padx=10, pady=(2, 5))
        # JANGAN DIKLIK: gambar yang mirip step tapi tidak boleh diklik (mis. Subscribed / Following)
        vf = ctk.CTkFrame(card, fg_color="#3A1416", corner_radius=10, border_width=1, border_color="#7F1D1D")
        vf.pack(fill="x", padx=12, pady=(5, 0))
        vfh = ctk.CTkFrame(vf, fg_color="transparent")
        vfh.pack(fill="x", padx=10, pady=(5, 0))
        ctk.CTkLabel(vfh, text="🚫  Do not click", font=font(12, "bold"), text_color="#FCA5A5").pack(side="left")
        ctk.CTkLabel(vfh, text="  all flows", font=font(10), text_color=MUTED).pack(side="left")
        self.mavoid_add = ctk.CTkButton(vfh, text="＋", width=30, height=24, fg_color=RED, hover_color="#991B1B",
                                        font=font(13, "bold"))
        self.mavoid_add.configure(command=lambda: self.add_mavoid_menu(self.mavoid_add))
        self.mavoid_add.pack(side="right")
        self.mavoid_box = ctk.CTkFrame(vf, fg_color="transparent", height=30)
        self.mavoid_box.pack(fill="x", padx=10, pady=(2, 5))
        self.stage_frame = ctk.CTkScrollableFrame(card, height=96, fg_color=CARD2, corner_radius=10,
                                                  scrollbar_button_color=BORDER)
        self.stage_frame.pack(fill="x", padx=12, pady=(6, 6))
        ctk.CTkLabel(card, text="↻  After the last flow, go back to flow 1 (repeats forever)", font=font(11),
                     text_color=MUTED).pack(anchor="w", padx=16, pady=(0, 4))
        # area cari untuk SEMUA tahap motherflow (menimpa area masing-masing flow)
        ar = ctk.CTkFrame(card, fg_color="#123A2E", corner_radius=8)
        ar.pack(fill="x", padx=12, pady=(0, 12))
        ctk.CTkLabel(ar, text="🧭 Search area, all flows:", font=font(11, "bold"),
                     text_color="#6EE7B7").pack(side="left", padx=(10, 4), pady=5)
        ctk.CTkLabel(ar, textvariable=self.v_region_text, font=font(11, "bold"),
                     text_color=TEXT).pack(side="left", pady=5)
        ctk.CTkButton(ar, text="Full screen", width=92, height=26, font=font(11), fg_color=CARD2,
                      hover_color=BORDER, command=self.clear_region).pack(side="right", padx=(4, 8), pady=5)
        ctk.CTkButton(ar, text="📍 Pick area", width=92, height=26, font=font(11), fg_color=ACCENT,
                      hover_color=ACCENT_H, command=self.pick_region).pack(side="right", pady=5)
        card.pack_forget()

        # ---- 2. berapa lama
        card, head = self._card(body, "How long?")
        self.card_dur = card
        self.mode_seg = ctk.CTkSegmentedButton(
            card, values=list(MODE_LABELS.values()), variable=self.v_mode_ui, command=self._on_mode_ui,
            height=34, font=font(12), selected_color=ACCENT, selected_hover_color=ACCENT_H,
            unselected_color=CARD2, unselected_hover_color=BORDER, fg_color=CARD2)
        self.mode_seg.pack(fill="x", padx=16, pady=(4, 6))
        self.mode_extra = ctk.CTkFrame(card, fg_color="transparent", height=1)
        self.mode_extra.pack(fill="x", padx=16)
        self.e_duration = ctk.CTkEntry(self.mode_extra, textvariable=self.v_duration, width=90, height=32,
                                       fg_color=CARD2, border_color=BORDER, justify="center")
        self.e_count = ctk.CTkEntry(self.mode_extra, textvariable=self.v_count, width=90, height=32,
                                    fg_color=CARD2, border_color=BORDER, justify="center")
        self.l_unit = ctk.CTkLabel(self.mode_extra, text="", font=font(12), text_color=MUTED)
        self.l_stop_hint = ctk.CTkLabel(card, text="", font=font(11), text_color=MUTED, justify="left")
        self.l_stop_hint.pack(anchor="w", padx=16, pady=(2, 12))

        # ---- 3. deteksi
        card, head = self._card(body, "Detection")
        self.l_acc = ctk.CTkLabel(head, text="85%", font=font(15, "bold"), text_color=ACCENT)
        self.l_acc.pack(side="right")
        ctk.CTkLabel(head, text="Accuracy  ", font=font(12), text_color=MUTED).pack(side="right")
        ctk.CTkSlider(card, from_=0.5, to=1.0, number_of_steps=50, variable=self.v_threshold,
                      progress_color=ACCENT, button_color=ACCENT, button_hover_color=ACCENT_H,
                      fg_color=CARD2).pack(fill="x", padx=16, pady=(4, 0))
        sc = ctk.CTkFrame(card, fg_color="transparent")
        sc.pack(fill="x", padx=16)
        ctk.CTkLabel(sc, text="Loose (similar is enough)", font=font(10), text_color=MUTED).pack(side="left")
        ctk.CTkLabel(sc, text="Strict (must be exact)", font=font(10), text_color=MUTED).pack(side="right")
        ctk.CTkSwitch(card, text="Detect even if the image size is different",
                      variable=self.v_multiscale, onvalue=True, offvalue=False, **sw).pack(anchor="w", padx=16, pady=(8, 12))

        # ---- tombol mulai
        self.btn_start = ctk.CTkButton(body, text="▶   START", height=54, corner_radius=14,
                                       font=font(17, "bold"), fg_color=GREEN, hover_color=GREEN_H,
                                       command=self.toggle_run)
        self.btn_start.pack(fill="x", padx=16, pady=(2, 6))
        self.status = ctk.CTkLabel(body, text="Ready  ·  F7 start  ·  F8 stop", font=font(11),
                                   text_color=MUTED, wraplength=500)
        self.status.pack(padx=16)

        self._sync_mode_ui()
        self._update_acc_label()
        self._on_seq_changed()

    # ---------------- UI helpers ----------------
    def _on_seq_changed(self):
        if not hasattr(self, "step_to_row"):
            return
        self.step_to_row.pack_forget()
        self.step_to_hint.pack_forget()
        if self.v_sequence.get():
            self.step_to_row.pack(anchor="w", padx=16, pady=(4, 0), before=self.step_pad)
            self.step_to_hint.pack(anchor="w", padx=16, before=self.step_pad)
        self._sync_mode_ui()
        self.refresh_list()

    def _update_acc_label(self):
        try:
            self.l_acc.configure(text=f"{self.v_threshold.get():.0%}")
        except (tk.TclError, AttributeError):
            pass

    def _on_mode_ui(self, label):
        self.v_mode.set(MODE_KEYS.get(label, "infinite"))

    def _sync_mode_ui(self):
        if not hasattr(self, "mode_extra"):
            return
        mode = self.v_mode.get()
        self.v_mode_ui.set(MODE_LABELS.get(mode, MODE_LABELS["infinite"]))
        for w in (self.e_duration, self.e_count, self.l_unit):
            w.pack_forget()
        if mode == "duration":
            self.e_duration.pack(side="left", pady=(2, 2))
            self.l_unit.configure(text="minutes")
            self.l_unit.pack(side="left", padx=8)
        elif mode == "count":
            self.e_count.pack(side="left", pady=(2, 2))
            if self.is_mother:
                self.l_unit.configure(text="motherflow rounds (all flows)")
            else:
                self.l_unit.configure(text="rounds (all steps)" if self.v_sequence.get() else "loops")
            self.l_unit.pack(side="left", padx=8)
        stop = "move the mouse or press F8" if self.v_stop_move.get() else "press F8"
        self.l_stop_hint.configure(text=f"⏹  To stop at any time: {stop}")

    def open_log(self):
        if self._logwin is not None and self._logwin.winfo_exists():
            self._logwin.lift()
            return
        w = self._logwin = ctk.CTkToplevel(self.root, fg_color=BG)
        w.title("Activity log")
        set_icon(w)
        center_on(w, self.root, 620, 420)
        bar = ctk.CTkFrame(w, fg_color="transparent")
        bar.pack(fill="x", padx=12, pady=(10, 4))
        ctk.CTkLabel(bar, text="Activity log", font=font(14, "bold"), text_color=TEXT).pack(side="left")
        txt = ctk.CTkTextbox(w, fg_color=CARD, border_width=1, border_color=BORDER, corner_radius=10,
                             font=font(11, family="Consolas"), text_color="#C9CFDB", wrap="word")
        txt.pack(fill="both", expand=True, padx=12, pady=(0, 12))

        def clear():
            self.log_lines.clear()
            txt.delete("1.0", "end")
        ctk.CTkButton(bar, text="Clear", width=90, height=28, fg_color=CARD2, hover_color=BORDER,
                      command=clear).pack(side="right")
        ctk.CTkButton(bar, text="Open folder", width=100, height=28, fg_color=CARD2, hover_color=BORDER,
                      command=lambda: os.startfile(APP_DIR)).pack(side="right", padx=6)
        txt.insert("end", "\n".join(self.log_lines) + ("\n" if self.log_lines else ""))
        txt.see("end")
        w.txt = txt

    def show_flow_menu(self):
        m = tk.Menu(self.root, tearoff=0, bg=CARD2, fg=TEXT, activebackground=ACCENT,
                    activeforeground="white", bd=0, font=("Segoe UI", 10))
        m.add_command(label="  🖱  New flow", command=self.new_flow)
        m.add_command(label="  ⛓  New motherflow (combined flows)", command=lambda: self.new_flow(mother=True))
        m.add_command(label="  Duplicate this flow", command=self.duplicate_flow)
        m.add_command(label="  Rename", command=self.rename_flow)
        m.add_separator()
        m.add_command(label="  💾  Save config (all flows + images)…", command=self.export_config)
        m.add_command(label="  📂  Load config…", command=self.import_config)
        m.add_separator()
        m.add_command(label="  Delete this flow", command=self.delete_flow)
        b = self.flow_more
        try:
            m.tk_popup(b.winfo_rootx(), b.winfo_rooty() + b.winfo_height())
        finally:
            m.grab_release()

    def show_add_menu(self):
        m = tk.Menu(self.root, tearoff=0, bg=CARD2, fg=TEXT, activebackground=ACCENT,
                    activeforeground="white", bd=0, font=("Segoe UI", 10))
        m.add_command(label="  🖱  Regular flow  (image steps)", command=self.new_flow)
        m.add_command(label="  ⛓  Motherflow  (combines several flows)", command=lambda: self.new_flow(mother=True))
        b = self.flow_add
        try:
            m.tk_popup(b.winfo_rootx(), b.winfo_rooty() + b.winfo_height())
        finally:
            m.grab_release()

    def _update_kind_ui(self):
        if not hasattr(self, "card_mother"):
            return
        if self.is_mother:
            self.card_steps.pack_forget()
            self.card_mother.pack(fill="x", padx=16, pady=(0, 12), before=self.card_dur)
            self.refresh_mtrig()
            self.refresh_mafter()
            self.refresh_mavoid()
            self.refresh_stages()
        else:
            self.card_mother.pack_forget()
            self.card_steps.pack(fill="x", padx=16, pady=(0, 12), before=self.card_dur)
        self._sync_mode_ui()

    # ---------------- logging ----------------
    def log(self, msg):
        line = f"[{time.strftime('%H:%M:%S')}] {msg}"
        self.logq.put(line)
        try:  # selalu simpan juga ke file
            with open(os.path.join(APP_DIR, "macro_log.txt"), "a", encoding="utf-8") as f:
                f.write(time.strftime("%Y-%m-%d ") + line + "\n")
        except Exception:
            pass

    def on_tk_error(self, exc, val, tb):
        import traceback
        self.log("[ERROR GUI]\n" + "".join(traceback.format_exception(exc, val, tb)))

    def _poll(self):
        self._drain()
        down = key_pressed(VK_F7)  # hotkey F7 untuk mulai
        if down and not self._f7_was_down and self.worker is None:
            self.start()
        self._f7_was_down = down
        self.root.after(80, self._poll)

    def _drain(self):
        last = None
        try:
            while True:
                line = self.logq.get_nowait()
                self.log_lines.append(line)
                if self._logwin is not None and self._logwin.winfo_exists():
                    self._logwin.txt.insert("end", line + "\n")
                last = line
        except queue.Empty:
            pass
        if len(self.log_lines) > 3000:
            del self.log_lines[:1000]
        if last:
            if self._logwin is not None and self._logwin.winfo_exists():
                self._logwin.txt.see("end")
            if self.worker is not None and "[record]" not in last:
                self.status.configure(text=last.split("] ", 1)[-1].split("\n")[0][:110])

    # ---------------- daftar gambar ----------------
    def _thumb(self, path, box=(64, 24), store=None):
        try:
            im = Image.open(path).convert("RGB")
            im.thumbnail(box)
            img = ctk.CTkImage(light_image=im, dark_image=im, size=im.size)
            (self._thumbs if store is None else store).append(img)
            return img
        except Exception:
            return None

    def refresh_list(self):
        if not hasattr(self, "list_frame"):
            return
        for w in self.list_frame.winfo_children():
            w.destroy()
        self._thumbs = []
        if not self.templates:
            ctk.CTkLabel(self.list_frame, text="No steps yet.\nClick  “＋ New Step”  and draw a box around "
                         "the button to click.", font=font(12), text_color=MUTED,
                         justify="center").pack(pady=56)
            return
        seq = self.v_sequence.get()
        n = len(self.templates)
        for i, t in enumerate(self.templates):
            on = t.get("enabled", True)
            row = ctk.CTkFrame(self.list_frame, fg_color=CARD, corner_radius=10)
            row.pack(fill="x", pady=3, padx=2)

            ctk.CTkLabel(row, text=str(i + 1), width=26, height=26, corner_radius=13,
                         fg_color=ACCENT if (seq and on) else BORDER, text_color="white",
                         font=font(11, "bold")).pack(side="left", padx=(8, 6), pady=8, anchor="n")
            col = ctk.CTkFrame(row, fg_color="transparent")
            col.pack(side="left", fill="x", expand=True, pady=(6, 6))

            # baris 1: nama + kontrol
            l1 = ctk.CTkFrame(col, fg_color="transparent")
            l1.pack(fill="x")
            btn = dict(width=26, height=26, fg_color="transparent", hover_color=BORDER,
                       text_color=MUTED, font=font(13))
            ctk.CTkButton(l1, text="🗑", command=lambda k=i: self.remove_template(k), **btn).pack(side="right", padx=(0, 4))
            ctk.CTkButton(l1, text="✎", command=lambda k=i: self.edit_template(k), **btn).pack(side="right")
            if not is_scroll(t):
                son = bool(t.get("scroll"))
                ctk.CTkButton(l1, text="⇣", command=lambda k=i: self.edit_step_scroll(k),
                              **dict(btn, text_color="#6EE7B7" if son else MUTED,
                                     fg_color="#123A2E" if son else "transparent",
                                     font=font(14, "bold"))).pack(side="right", padx=2)
            ctk.CTkButton(l1, text="▼", state="normal" if i < n - 1 else "disabled",
                          command=lambda k=i: self.move_template(k, 1), **btn).pack(side="right")
            ctk.CTkButton(l1, text="▲", state="normal" if i > 0 else "disabled",
                          command=lambda k=i: self.move_template(k, -1), **btn).pack(side="right")
            sv = tk.BooleanVar(value=on)
            ctk.CTkSwitch(l1, text="", variable=sv, onvalue=True, offvalue=False, width=44,
                          switch_width=34, switch_height=17, progress_color=ACCENT,
                          command=lambda k=i, v=sv: self.toggle_template(k, v.get())).pack(side="right", padx=2)
            ctk.CTkLabel(l1, text=t["name"], font=font(12, "bold"),
                         text_color=TEXT if on else MUTED, anchor="w").pack(side="left")
            sub = []
            if not on:
                sub.append("nonaktif")
            if t.get("custom_threshold"):
                sub.append(f"accuracy {t.get('threshold', 0.85):.0%}")
            if t.get("offset_x") or t.get("offset_y"):
                sub.append(f"offset {t.get('offset_x', 0)},{t.get('offset_y', 0)}")

            if sub:
                ctk.CTkLabel(l1, text="  ·  " + "  ·  ".join(sub), font=font(10), text_color=MUTED,
                             anchor="w").pack(side="left")

            # baris 2: gambar-gambar (OR)
            l2 = ctk.CTkFrame(col, fg_color="transparent")
            l2.pack(fill="x", pady=(4, 0))
            if is_scroll(t):
                self.if_chip(l2, t, short=True).pack(side="left")
                continue
            imgs = step_images(t)
            for k, pth in enumerate(imgs[:4]):
                if k:
                    ctk.CTkLabel(l2, text="OR", width=24, height=18, corner_radius=4, fg_color="#3B2F7A",
                                 text_color="#C4B5FD", font=font(9, "bold")).pack(side="left", padx=4)
                img = self._thumb(pth)
                box = ctk.CTkFrame(l2, width=70, height=28, fg_color=CARD2, corner_radius=6)
                box.pack(side="left")
                box.pack_propagate(False)
                ctk.CTkLabel(box, text="" if img else "?", image=img).pack(expand=True)
            if len(imgs) > 4:
                ctk.CTkLabel(l2, text=f"+{len(imgs) - 4}", font=font(10), text_color=MUTED).pack(side="left", padx=4)
            orb = ctk.CTkButton(l2, text="＋ OR", width=46, height=24, fg_color="transparent", border_width=1,
                                border_color=BORDER, hover_color=BORDER, text_color=MUTED, font=font(10, "bold"))
            orb.configure(command=lambda k=i, b=orb: self.alt_menu(k, b))
            orb.pack(side="left", padx=(8, 0))
            if t.get("scroll"):
                self.if_chip(col, t, short=True).pack(fill="x", pady=(4, 0))

    def alt_menu(self, i, widget):
        m = tk.Menu(self.root, tearoff=0, bg=CARD2, fg=TEXT, activebackground=ACCENT,
                    activeforeground="white", bd=0, font=("Segoe UI", 10))
        m.add_command(label="  📷  Capture alternative image from screen", command=lambda: self.add_alt_capture(i))
        m.add_command(label=f"  ⏱  Capture with {CAPTURE_DELAY} s timer  (for dropdowns / menus)",
                      command=lambda: self.add_alt_capture(i, delay=CAPTURE_DELAY))
        m.add_command(label="  📁  Alternative image from file", command=lambda: self.add_alt_file(i))
        try:
            m.tk_popup(widget.winfo_rootx(), widget.winfo_rooty() + widget.winfo_height())
        finally:
            m.grab_release()

    def _save_capture(self, crop):
        fname = time.strftime("target_%Y%m%d_%H%M%S")
        path = os.path.join(self.flow_template_dir(), fname + ".png")
        k = 1
        while os.path.exists(path):
            path = os.path.join(self.flow_template_dir(), f"{fname}_{k}.png")
            k += 1
        save_png(crop, path)
        return path

    def add_alt_capture(self, i, on_done=None, hide=(), delay=0):
        for w in hide:
            w.withdraw()

        def done(res):
            for w in hide:
                if w.winfo_exists():
                    w.deiconify()
            if not res:
                return
            path = self._save_capture(res[0])
            if on_done:
                on_done(path)
            else:
                self.templates[i].setdefault("alts", []).append(path)
                self.refresh_list()
                self.save_config()
            self.log(f"Alternative image (OR) added to step {i + 1}")
        RegionSelector(self.root, done, f"Step {i + 1}: draw a box around the ALTERNATIVE image (OR)   |   Esc = cancel", delay)

    def add_alt_file(self, i, on_done=None):
        paths = filedialog.askopenfilenames(
            title=f"Alternative image for step {i + 1}",
            filetypes=[("Images", "*.png *.jpg *.jpeg *.bmp"), ("All files", "*.*")])
        for pth in paths:
            if on_done:
                on_done(pth)
            else:
                self.templates[i].setdefault("alts", []).append(pth)
        if paths and not on_done:
            self.refresh_list()
            self.save_config()

    def toggle_template(self, i, value):
        self.templates[i]["enabled"] = bool(value)
        self.refresh_list()
        self.save_config()

    def move_template(self, i, d):
        j = i + d
        if 0 <= j < len(self.templates):
            self.templates[i], self.templates[j] = self.templates[j], self.templates[i]
            self.refresh_list()
            self.save_config()

    def remove_template(self, i):
        t = self.templates[i]
        if not messagebox.askyesno(APP_NAME, f"Remove image '{t['name']}' from this flow?"):
            return
        del self.templates[i]
        self.refresh_list()
        self.save_config()

    def add_template(self, path, name=None):
        self.templates.append({
            "path": path,
            "name": name or os.path.splitext(os.path.basename(path))[0],
            "enabled": True,
            "custom_threshold": False,
            "alts": [],
            "threshold": round(float(self.v_threshold.get()), 3),
            "offset_x": 0,
            "offset_y": 0,
        })
        self.refresh_list()
        self.save_config()

    def add_file(self):
        paths = filedialog.askopenfilenames(
            title="Choose target image",
            filetypes=[("Images", "*.png *.jpg *.jpeg *.bmp"), ("All files", "*.*")])
        for p in paths:
            self.add_template(p)

    def capture_template(self, delay=0):
        def done(res):
            if not res:
                return
            crop, _ = res
            name = f"Step {len(self.templates) + 1}"
            path = self._save_capture(crop)
            self.add_template(path, name)
            self.log(f"Target image saved: {path}")
        RegionSelector(self.root, done, f"Step {len(self.templates) + 1}: draw a box around the button / image to "
                                        "click   |   Esc = cancel", delay)

    # ---------------- scroll ----------------
    SCROLL_KEYS = ("scroll", "scroll_amount", "scroll_max", "scroll_pos", "scroll_dy", "scroll_dir",
                   "scroll_area", "scroll_img", "scroll_if", "scroll_screen")

    @staticmethod
    def scroll_desc(t):
        amt = int(t.get("scroll_amount", 3) or 3)
        if t.get("scroll_area"):
            l, tp, rr, b = t["scroll_area"]
            pos = f"in area {rr - l}×{b - tp}"
        elif t.get("scroll_pos"):
            pos = "at point ({}, {})".format(*t["scroll_pos"])
        else:
            dy = int(t.get("scroll_dy", 0) or 0)
            pos = f"{dy} px below the previous click" if dy else "at the previous click point"
        arrow = "⇡ up" if t.get("scroll_dir") == "up" else "⇣ down"
        if is_scroll(t) and not t.get("scroll_if"):
            return f"Always scroll {arrow} {amt} notch  ·  {pos}"
        mx = int(t.get("scroll_max", 0 if is_scroll(t) else 10) or 0)
        until = f"max {mx}x" if mx else "until found"
        if is_scroll(t):
            return f"next step not found → scroll {arrow} {amt} notch, {until}  ·  {pos}"
        return f"not found → scroll ⇣ {amt} notch, {until}  ·  {pos}"

    def if_chip(self, parent, t, short=False):
        """Baris 'IF … → scroll' yang jelas terlihat."""
        f = ctk.CTkFrame(parent, fg_color="transparent")
        cond = t.get("scroll_if") or not is_scroll(t)
        ctk.CTkLabel(f, text="IF" if cond else "⇣", width=24, height=20, corner_radius=4,
                     fg_color="#78350F" if cond else "#123A2E", text_color="#FCD34D" if cond else "#6EE7B7",
                     font=font(10, "bold")).pack(side="left")
        txt = self.scroll_desc(t)
        if short:
            txt = txt.split("  ·  ")[0].replace(", until found", " until found")
        ctk.CTkLabel(f, text="  " + txt, font=font(10 if short else 11), text_color="#6EE7B7",
                     anchor="w").pack(side="left")
        if t.get("scroll_img"):
            ctk.CTkLabel(f, text="  in", font=font(10), text_color=MUTED).pack(side="left")
            self._img_box(f, t["scroll_img"], self._thumbs, (48, 18), (52, 22)).pack_configure(padx=(4, 0))
        elif not t.get("scroll_pos"):
            ctk.CTkLabel(f, text="  ⚠ no area picked", font=font(10, "bold"),
                         text_color="#FBBF24").pack(side="left")
        return f

    @staticmethod
    def new_scroll_step():
        return {"type": "scroll", "name": "Scroll", "path": "", "alts": [], "enabled": True,
                "scroll_dir": "down", "scroll_amount": 3, "scroll_pos": None, "scroll_dy": 0,
                "scroll_if": True, "scroll_max": 0}

    def scroll_dialog(self, t, on_save, parents=()):
        """Atur scroll. t = step gambar (scroll jika tidak ketemu) atau step scroll (type='scroll')."""
        action = is_scroll(t)
        d = dict(t)
        w = ctk.CTkToplevel(self.root, fg_color=BG)
        w.title("Scroll Step" if action else "Scroll if not found")
        w.resizable(False, False)
        w.transient(self.root)
        set_icon(w)
        center_on(w, self.root, 460, 650 if action else 590)
        c = ctk.CTkFrame(w, fg_color=CARD, corner_radius=12, border_width=1, border_color=BORDER)
        c.pack(fill="x", padx=18, pady=(16, 0))

        v_on = tk.BooleanVar(value=bool(d.get("scroll")))
        v_dir = tk.StringVar(value="Up" if d.get("scroll_dir") == "up" else "Down")
        v_if = tk.StringVar(value="IF not found" if d.get("scroll_if") else "Always")
        v_amt = tk.StringVar(value=str(int(d.get("scroll_amount", 3) or 3)))
        v_max = tk.StringVar(value=str(int(d["scroll_max"] if d.get("scroll_max") is not None
                                           else (0 if action else 10))))
        v_dy = tk.StringVar(value=str(int(d.get("scroll_dy", 0 if action else 100) or 0)))

        if action:
            r = ctk.CTkFrame(c, fg_color="transparent")
            r.pack(fill="x", padx=14, pady=(12, 3))
            ctk.CTkLabel(r, text="When to scroll", font=font(12, "bold"), text_color=TEXT).pack(side="left")
            ctk.CTkSegmentedButton(r, values=["IF not found", "Always"], variable=v_if, selected_color=ACCENT,
                                   selected_hover_color=ACCENT_H, unselected_color=CARD2,
                                   fg_color=CARD2).pack(side="right")
            ctk.CTkLabel(c, text="IF = scroll only while the NEXT STEP image is not visible, repeated\n"
                         "until it is visible (then the next step is clicked).  Always = scroll once, then continue.",
                         font=font(10), text_color=MUTED, justify="left").pack(anchor="w", padx=14)
            r = ctk.CTkFrame(c, fg_color="transparent")
            r.pack(fill="x", padx=14, pady=3)
            ctk.CTkLabel(r, text="Direction", font=font(12), text_color=TEXT).pack(side="left")
            ctk.CTkSegmentedButton(r, values=["Down", "Up"], variable=v_dir, selected_color=ACCENT,
                                   selected_hover_color=ACCENT_H, unselected_color=CARD2,
                                   fg_color=CARD2).pack(side="right")
        else:
            ctk.CTkSwitch(c, text="If the image is not visible yet,\nscroll down a little and search again",
                          variable=v_on, onvalue=True, offvalue=False, progress_color=ACCENT,
                          font=font(12, "bold")).pack(anchor="w", padx=14, pady=(12, 6))
            ctk.CTkLabel(c, text="Useful for dropdown options / long lists that need scrolling first.",
                         font=font(10), text_color=MUTED).pack(anchor="w", padx=14)

        def row(label, var, unit):
            r = ctk.CTkFrame(c, fg_color="transparent")
            r.pack(fill="x", padx=14, pady=3)
            ctk.CTkLabel(r, text=label, font=font(12), text_color=TEXT).pack(side="left")
            ctk.CTkLabel(r, text=unit, font=font(11), text_color=MUTED).pack(side="right")
            ctk.CTkEntry(r, textvariable=var, width=60, height=28, fg_color=CARD2, border_color=BORDER,
                         justify="center").pack(side="right", padx=6)
        row("Amount per scroll", v_amt, "notches (wheel clicks)")
        row("Max scrolls", v_max, "times  (0 = no limit)")
        ctk.CTkFrame(c, fg_color="transparent", height=8).pack()

        # ---- area scroll (paling atas)
        area = {"p": d.get("scroll_pos"), "rect": d.get("scroll_area"), "img": d.get("scroll_img"),
                "screen": d.get("scroll_screen")}
        c2 = ctk.CTkFrame(w, fg_color=CARD, corner_radius=12, border_width=1, border_color=BORDER)
        c2.pack(fill="x", padx=18, pady=(16, 0), before=c)
        c.pack_configure(pady=(12, 0))
        ctk.CTkLabel(c2, text="①  Area to scroll", font=font(13, "bold"),
                     text_color=TEXT).pack(anchor="w", padx=14, pady=(12, 0))
        ctk.CTkLabel(c2, text="Draw a box around the part that should scroll (e.g. a dropdown list / the page).\n"
                     "The mouse moves to the center of this area, then the wheel is turned.", font=font(10),
                     text_color=MUTED, justify="left").pack(anchor="w", padx=14)
        pv = ctk.CTkFrame(c2, fg_color=CARD2, corner_radius=8, height=84)
        pv.pack(fill="x", padx=14, pady=(8, 4))
        pv.pack_propagate(False)
        l_pos = ctk.CTkLabel(c2, text="", font=font(11, "bold"), text_color=ACCENT)
        l_pos.pack(anchor="w", padx=14)
        br = ctk.CTkFrame(c2, fg_color="transparent")
        br.pack(fill="x", padx=14, pady=(6, 4))
        dyr = ctk.CTkFrame(c2, fg_color="transparent")
        ctk.CTkLabel(dyr, text="No area: scroll below the previous click point", font=font(11),
                     text_color=MUTED).pack(side="left")
        ctk.CTkLabel(dyr, text="px", font=font(11), text_color=MUTED).pack(side="right")
        ctk.CTkEntry(dyr, textvariable=v_dy, width=54, height=26, fg_color=CARD2, border_color=BORDER,
                     justify="center").pack(side="right", padx=6)
        pad = ctk.CTkFrame(c2, fg_color="transparent", height=8)
        pad.pack()
        pv_img = []

        def upd():
            for x in pv.winfo_children():
                x.destroy()
            pv_img.clear()
            if area["p"]:
                im = None
                if area["img"] and os.path.exists(area["img"]):
                    try:
                        pim = Image.open(area["img"]).convert("RGB")
                        pim.thumbnail((380, 76))
                        im = ctk.CTkImage(light_image=pim, dark_image=pim, size=pim.size)
                        pv_img.append(im)
                    except Exception:
                        im = None
                ctk.CTkLabel(pv, text="" if im else "📍", image=im, font=font(22)).pack(expand=True)
                if area["rect"]:
                    l, tp, rr, b = area["rect"]
                    l_pos.configure(text=f"✅ Area {rr - l}×{b - tp} px — scrolls at its center "
                                         f"({area['p'][0]}, {area['p'][1]})", text_color="#4ADE80")
                else:
                    l_pos.configure(text="✅ Point ({}, {})".format(*area["p"]), text_color="#4ADE80")
                dyr.pack_forget()
            else:
                ctk.CTkLabel(pv, text="No area yet — click  📍 Pick area", font=font(12),
                             text_color="#FBBF24").pack(expand=True)
                l_pos.configure(text="⚠ Not picked (for now: around the previous click point)",
                                text_color="#FBBF24")
                dyr.pack(fill="x", padx=14, pady=(0, 2), before=pad)

        def pick(delay):
            hide = [w, *parents]
            for x in hide:
                x.withdraw()

            def done(res):
                for x in reversed(hide):
                    if x.winfo_exists():
                        x.deiconify()
                        x.lift()
                if res:
                    crop, (l, tp, rr, b) = res
                    area.update(p=[(l + rr) // 2, (tp + b) // 2], rect=[l, tp, rr, b], img=self._save_capture(crop),
                                screen=screen_info())
                    upd()
            RegionSelector(self.root, done, "Draw a box around the AREA to scroll (e.g. a dropdown list) — the mouse "
                           "scrolls at its center   |   Esc = cancel", delay)

        def test_scroll():
            if not area["p"]:
                messagebox.showinfo(APP_NAME, "Pick the scroll area first.", parent=w)
                return
            try:
                amt = max(1, int(v_amt.get()))
            except ValueError:
                amt = 3
            hide = [self.root, w, *parents]
            for x in hide:
                x.withdraw()
            old = get_cursor()

            def go():
                mouse_scroll(area["p"][0], area["p"][1], amt, v_dir.get() != "Up")
                self.root.after(900, back)

            def back():
                set_cursor(*old)
                for x in hide:
                    if x.winfo_exists():
                        x.deiconify()
                w.lift()
            self.root.after(450, go)

        ctk.CTkButton(br, text="📍 Pick area", width=100, height=30, fg_color=ACCENT, hover_color=ACCENT_H,
                      font=font(12, "bold"), command=lambda: pick(0)).pack(side="left")
        ctk.CTkButton(br, text=f"⏱ {CAPTURE_DELAY} s", width=64, height=30, fg_color=CARD2, hover_color=BORDER,
                      font=font(11), command=lambda: pick(CAPTURE_DELAY)).pack(side="left", padx=6)
        ctk.CTkButton(br, text="🧪 Test scroll", width=90, height=30, fg_color=CARD2, hover_color=BORDER,
                      font=font(11), command=test_scroll).pack(side="left")
        ctk.CTkButton(br, text="✕", width=28, height=30, fg_color="transparent", hover_color=RED,
                      text_color=MUTED, command=lambda: (area.update(p=None, rect=None, img=None), upd())
                      ).pack(side="right")
        ctk.CTkLabel(c2, text=f"⏱ = for dropdowns: open the dropdown within {CAPTURE_DELAY} s, then draw the box "
                     "daftarnya", font=font(10), text_color=MUTED).pack(anchor="w", padx=14, before=pad)
        upd()

        def save():
            try:
                amt = max(1, int(v_amt.get()))
                mx = max(0, int(v_max.get() or 0))
                dy = int(v_dy.get() or 0)
            except ValueError:
                messagebox.showerror(APP_NAME, "Scroll values must be numbers.", parent=w)
                return
            if not area["p"] and (action or v_on.get()):
                if not messagebox.askyesno(APP_NAME, "No scroll area picked.\n\nWithout an area the macro scrolls "
                                           "around the previous click point (may be the wrong place).\n\nSave anyway?",
                                           parent=w):
                    return
            d.update(scroll_amount=amt, scroll_pos=area["p"], scroll_area=area["rect"], scroll_img=area["img"],
                         scroll_screen=area.get("screen") if area["p"] else None,
                     scroll_dy=dy)
            if action:
                cond = v_if.get().startswith("IF")
                d.update(scroll_dir="up" if v_dir.get() == "Up" else "down", scroll_if=cond, scroll_max=mx,
                         name=("IF not found → scroll " if cond else "Scroll ") +
                              ("up" if v_dir.get() == "Up" else "down"))
            else:
                d.update(scroll=v_on.get(), scroll_max=mx)
            on_save(d)
            w.destroy()

        btns = ctk.CTkFrame(w, fg_color="transparent")
        btns.pack(side="bottom", fill="x", padx=18, pady=14)
        ctk.CTkButton(btns, text="Save", width=110, height=36, fg_color=ACCENT, hover_color=ACCENT_H,
                      font=font(13, "bold"), command=save).pack(side="right")
        ctk.CTkButton(btns, text="Cancel", width=90, height=36, fg_color=CARD2, hover_color=BORDER,
                      command=w.destroy).pack(side="right", padx=8)
        w.after(200, w.lift)

    def edit_step_scroll(self, i):
        """Tombol ⇣ di baris step: scroll terus jika gambar step ini belum ketemu."""
        def done(d):
            self.templates[i] = d
            self.refresh_list()
            self.save_config()
            if d.get("scroll") and self.v_sequence.get() and float(self.v_step_timeout.get() or 0) > 0 \
                    and not int(d.get("scroll_max", 10) or 0):
                self.log("Info: unlimited scrolling still stops when the 'jump to next step' time runs out "
                         "(set it to 0 to keep scrolling until found).")
        self.scroll_dialog(dict(self.templates[i], scroll=True) if not self.templates[i].get("scroll")
                           else self.templates[i], done)

    def add_scroll_step(self):
        def done(d):
            self.templates.append(d)
            self.refresh_list()
            self.save_config()
        self.scroll_dialog(self.new_scroll_step(), done)

    # ---------------- motherflow ----------------
    def regular_flows(self):
        return [k for k, v in self.flows.items() if v.get("kind") != "mother" and k != self.current_flow]

    @staticmethod
    def _new_step(path, name):
        return {"path": path, "name": name, "enabled": True, "custom_threshold": False, "alts": [],
                "threshold": 0.85, "offset_x": 0, "offset_y": 0}

    def _img_box(self, parent, path, store, box=(60, 22), size=(64, 26)):
        img = self._thumb(path, box, store=store)
        f = ctk.CTkFrame(parent, width=size[0], height=size[1], fg_color=CARD2, corner_radius=6)
        f.pack(side="left")
        f.pack_propagate(False)
        ctk.CTkLabel(f, text="" if img else "?", image=img).pack(expand=True)
        return f

    def _pick_image(self, hide, title, on_path):
        """Return (ambil_dari_layar(delay=0), dari_file). on_path(path) dipanggil per gambar."""
        def cap(delay=0):
            for x in hide:
                x.withdraw()

            def done(res):
                for x in hide:
                    if x.winfo_exists():
                        x.deiconify()
                        x.lift()
                if res:
                    on_path(self._save_capture(res[0]))
            RegionSelector(self.root, done, title + "   |   Esc = cancel", delay)

        def from_file():
            for pth in filedialog.askopenfilenames(parent=hide[0] if hide else self.root, title="Choose images",
                                                   filetypes=[("Images", "*.png *.jpg *.jpeg *.bmp"), ("All files", "*.*")]):
                on_path(pth)
        return cap, from_file

    # --- gambar pemicu (sama untuk semua tahap)
    def refresh_mtrig(self):
        if not hasattr(self, "mtrig_box"):
            return
        for w in self.mtrig_box.winfo_children():
            w.destroy()
        self._mthumbs = []
        if not self.mother_trigger:
            ctk.CTkLabel(self.mtrig_box, text="None yet — click  ＋  and draw a box around the image",
                         font=font(11), text_color="#FBBF24").pack(side="left")
            return
        for k, pth in enumerate(self.mother_trigger[:4]):
            if k:
                ctk.CTkLabel(self.mtrig_box, text="OR", width=24, height=18, corner_radius=4, fg_color="#3B2F7A",
                             text_color="#C4B5FD", font=font(9, "bold")).pack(side="left", padx=3)
            self._img_box(self.mtrig_box, pth, self._mthumbs, (74, 24), (78, 28))
            ctk.CTkButton(self.mtrig_box, text="✕", width=18, height=18, fg_color="transparent", hover_color=RED,
                          text_color=MUTED, font=font(10),
                          command=lambda kk=k: self.remove_mtrig(kk)).pack(side="left", padx=(1, 0))
        if len(self.mother_trigger) > 4:
            ctk.CTkLabel(self.mtrig_box, text=f"+{len(self.mother_trigger) - 4}", font=font(10),
                         text_color=MUTED).pack(side="left", padx=4)

    def add_mtrig_menu(self, widget):
        def add(pth):
            self.mother_trigger.append(pth)
            self.refresh_mtrig()
            self.refresh_stages()
            self.save_config()
        cap, ff = self._pick_image([], "Draw a box around the TRIGGER IMAGE (when it appears -> switch flow)", add)
        m = tk.Menu(self.root, tearoff=0, bg=CARD2, fg=TEXT, activebackground=ACCENT,
                    activeforeground="white", bd=0, font=("Segoe UI", 10))
        m.add_command(label="  📷  Capture trigger image from screen", command=cap)
        m.add_command(label=f"  ⏱  Capture with {CAPTURE_DELAY} s timer  (for dropdowns / menus)",
                      command=lambda: cap(CAPTURE_DELAY))
        m.add_command(label="  📁  Trigger image from file", command=ff)
        if self.mother_trigger:
            m.add_separator()
            m.add_command(label="  🔍  Test: find the trigger image now", command=self.test_mtrig)
        try:
            m.tk_popup(widget.winfo_rootx(), widget.winfo_rooty() + widget.winfo_height())
        finally:
            m.grab_release()

    # --- gambar "klik dulu sebelum pindah" (IF, semua tahap)
    def refresh_mafter(self):
        if not hasattr(self, "mafter_box"):
            return
        for w in self.mafter_box.winfo_children():
            w.destroy()
        self._athumbs = []
        self.v_after_wait.set(f"{self.mother_after_wait:g}")
        if not self.mother_after:
            ctk.CTkLabel(self.mafter_box, text="Optional — e.g. “Get Credits”: clicked first whenever it is visible",
                         font=font(10), text_color=MUTED).pack(side="left")
            return
        ctk.CTkLabel(self.mafter_box, text="present → click first · absent → continue", font=font(10),
                     text_color="#FCD34D").pack(side="right")
        for k, pth in enumerate(self.mother_after[:4]):
            if k:
                ctk.CTkLabel(self.mafter_box, text="OR", width=24, height=18, corner_radius=4, fg_color="#1F5C4A",
                             text_color="#6EE7B7", font=font(9, "bold")).pack(side="left", padx=3)
            self._img_box(self.mafter_box, pth, self._athumbs, (74, 24), (78, 28))
            ctk.CTkButton(self.mafter_box, text="✕", width=18, height=18, fg_color="transparent", hover_color=RED,
                          text_color=MUTED, font=font(10),
                          command=lambda kk=k: self.remove_mafter(kk)).pack(side="left", padx=(1, 0))
        if len(self.mother_after) > 4:
            ctk.CTkLabel(self.mafter_box, text=f"+{len(self.mother_after) - 4}", font=font(10),
                         text_color=MUTED).pack(side="left", padx=4)

    def add_mafter_menu(self, widget):
        def add(pth):
            self.mother_after.append(pth)
            self.refresh_mafter()
            self.save_config()
        cap, ff = self._pick_image([], "Draw a box around the image to click first before switching (e.g. Get Credits)", add)
        m = tk.Menu(self.root, tearoff=0, bg=CARD2, fg=TEXT, activebackground=ACCENT,
                    activeforeground="white", bd=0, font=("Segoe UI", 10))
        m.add_command(label="  📷  Capture image from screen", command=cap)
        m.add_command(label=f"  ⏱  Capture with {CAPTURE_DELAY} s timer  (for dropdowns / menus)",
                      command=lambda: cap(CAPTURE_DELAY))
        m.add_command(label="  📁  Image from file", command=ff)
        try:
            m.tk_popup(widget.winfo_rootx(), widget.winfo_rooty() + widget.winfo_height())
        finally:
            m.grab_release()

    def refresh_mavoid(self):
        if not hasattr(self, "mavoid_box"):
            return
        for w in self.mavoid_box.winfo_children():
            w.destroy()
        self._vthumbs = []
        if not self.mother_avoid:
            ctk.CTkLabel(self.mavoid_box, text="Optional — e.g. “Subscribed”, “Following”: looks like a step but must not be clicked",
                         font=font(10), text_color=MUTED).pack(side="left")
            return
        ctk.CTkLabel(self.mavoid_box, text="visible → not clicked", font=font(10),
                     text_color="#FCA5A5").pack(side="right")
        for k, pth in enumerate(self.mother_avoid[:5]):
            self._img_box(self.mavoid_box, pth, self._vthumbs, (64, 24), (68, 28))
            ctk.CTkButton(self.mavoid_box, text="✕", width=18, height=18, fg_color="transparent", hover_color=RED,
                          text_color=MUTED, font=font(10),
                          command=lambda kk=k: self.remove_mavoid(kk)).pack(side="left", padx=(1, 4))
        if len(self.mother_avoid) > 5:
            ctk.CTkLabel(self.mavoid_box, text=f"+{len(self.mother_avoid) - 5}", font=font(10),
                         text_color=MUTED).pack(side="left", padx=4)

    def add_mavoid_menu(self, widget):
        def add(pth):
            self.mother_avoid.append(pth)
            self.refresh_mavoid()
            self.save_config()
        cap, ff = self._pick_image([], "Draw a box around the image that must NOT be clicked (e.g. Subscribed / Following)", add)
        m = tk.Menu(self.root, tearoff=0, bg=CARD2, fg=TEXT, activebackground=ACCENT,
                    activeforeground="white", bd=0, font=("Segoe UI", 10))
        m.add_command(label="  📷  Capture image from screen", command=cap)
        m.add_command(label=f"  ⏱  Capture with {CAPTURE_DELAY} s timer  (for dropdowns / menus)",
                      command=lambda: cap(CAPTURE_DELAY))
        m.add_command(label="  📁  Image from file", command=ff)
        try:
            m.tk_popup(widget.winfo_rootx(), widget.winfo_rooty() + widget.winfo_height())
        finally:
            m.grab_release()

    def remove_mavoid(self, k):
        del self.mother_avoid[k]
        self.refresh_mavoid()
        self.save_config()

    def remove_mafter(self, k):
        del self.mother_after[k]
        self.refresh_mafter()
        self.save_config()

    def _after_wait_changed(self):
        try:
            v = max(0.5, min(120.0, float(self.v_after_wait.get().replace(",", "."))))
        except ValueError:
            v = self.mother_after_wait
        if v != self.mother_after_wait:
            self.mother_after_wait = v
            self.save_config()
        self.v_after_wait.set(f"{v:g}")

    def remove_mtrig(self, k):
        del self.mother_trigger[k]
        self.refresh_mtrig()
        self.refresh_stages()
        self.save_config()

    def test_mtrig(self):
        t = {"name": "Trigger image", "path": self.mother_trigger[0], "alts": self.mother_trigger[1:]}
        ok, msg = self.test_template(t)
        (messagebox.showinfo if ok else messagebox.showwarning)(APP_NAME, ("✅ " if ok else "❌ ") + msg)

    # --- daftar tahap
    def refresh_stages(self):
        if not hasattr(self, "stage_frame"):
            return
        for w in self.stage_frame.winfo_children():
            w.destroy()
        self._sthumbs = []
        if not self.stages:
            ctk.CTkLabel(self.stage_frame, text="No flows yet.\nClick  “＋ Add Flow”  to build the order.",
                         font=font(12), text_color=MUTED, justify="center").pack(pady=60)
            return
        n = len(self.stages)
        has_trig = bool(self.mother_trigger)
        for i, st in enumerate(self.stages):
            fname = st.get("flow", "")
            fl = self.flows.get(fname)
            ok = fl is not None and fl.get("kind") != "mother"
            row = ctk.CTkFrame(self.stage_frame, fg_color=CARD, corner_radius=10)
            row.pack(fill="x", pady=3, padx=2)
            ctk.CTkLabel(row, text=str(i + 1), width=26, height=26, corner_radius=13, fg_color=ACCENT,
                         text_color="white", font=font(11, "bold")).pack(side="left", padx=(8, 6), pady=8, anchor="n")
            col = ctk.CTkFrame(row, fg_color="transparent")
            col.pack(side="left", fill="x", expand=True, pady=(6, 6))

            l1 = ctk.CTkFrame(col, fg_color="transparent")
            l1.pack(fill="x")
            btn = dict(width=26, height=26, fg_color="transparent", hover_color=BORDER,
                       text_color=MUTED, font=font(13))
            ctk.CTkButton(l1, text="🗑", command=lambda k=i: self.remove_stage(k), **btn).pack(side="right", padx=(0, 4))
            ctk.CTkButton(l1, text="✎", command=lambda k=i: self.edit_stage(k), **btn).pack(side="right")
            ctk.CTkButton(l1, text="▼", state="normal" if i < n - 1 else "disabled",
                          command=lambda k=i: self.move_stage(k, 1), **btn).pack(side="right")
            ctk.CTkButton(l1, text="▲", state="normal" if i > 0 else "disabled",
                          command=lambda k=i: self.move_stage(k, -1), **btn).pack(side="right")
            ctk.CTkLabel(l1, text=fname if ok else f"{fname or '?'}  (flow missing)", font=font(12, "bold"),
                         text_color=TEXT if ok else "#F87171", anchor="w").pack(side="left")
            if ok:
                k_on = sum(1 for t in fl.get("templates", []) if t.get("enabled", True))
                ctk.CTkLabel(l1, text=f"  ·  {k_on} steps", font=font(10), text_color=MUTED).pack(side="left")

            # pemicu -> klik dulu -> pindah
            l2 = ctk.CTkFrame(col, fg_color="transparent")
            l2.pack(fill="x", pady=(4, 0))
            steps = st.get("trans_steps", [])
            nxt = self.stages[(i + 1) % n].get("flow", "") if n > 1 else fname
            ctk.CTkLabel(l2, text="🎯 →", font=font(11), text_color="#C4B5FD").pack(side="left", padx=(0, 4))
            if steps:
                for k, t in enumerate(steps[:4]):
                    if k:
                        ctk.CTkLabel(l2, text="→", font=font(11), text_color=MUTED).pack(side="left", padx=2)
                    if is_scroll(t):
                        ctk.CTkLabel(l2, text="⇡" if t.get("scroll_dir") == "up" else "⇣", width=30, height=26,
                                     corner_radius=6, fg_color="#123A2E", text_color="#6EE7B7",
                                     font=font(13, "bold")).pack(side="left")
                    else:
                        self._img_box(l2, t["path"], self._sthumbs)
                if len(steps) > 4:
                    ctk.CTkLabel(l2, text=f"+{len(steps) - 4}", font=font(10), text_color=MUTED).pack(side="left", padx=3)
                ctk.CTkLabel(l2, text=f"  → {nxt}", font=font(10), text_color=MUTED).pack(side="left")
            else:
                ctk.CTkLabel(l2, text=f"switches straight to {nxt}", font=font(10), text_color=MUTED).pack(side="left")

            extra = []
            if st.get("trigger_click"):
                extra.append("trigger is clicked too")
            if st.get("max_min"):
                extra.append(f"fallback: switch after {float(st['max_min']):g} min")
            if st.get("max_rounds"):
                extra.append(f"fallback: switch after {int(st['max_rounds'])} rounds")
            if not has_trig and not st.get("max_min") and not st.get("max_rounds"):
                extra = ["⚠ no trigger image yet"]
            if extra:
                ctk.CTkLabel(col, text="  ·  ".join(extra), font=font(10),
                             text_color="#FBBF24" if extra[0].startswith("⚠") else MUTED,
                             anchor="w").pack(fill="x", pady=(3, 0))

    def move_stage(self, i, d):
        j = i + d
        if 0 <= j < len(self.stages):
            self.stages[i], self.stages[j] = self.stages[j], self.stages[i]
            self.refresh_stages()
            self.save_config()

    def remove_stage(self, i):
        if not messagebox.askyesno(APP_NAME, f"Remove stage {i + 1} ('{self.stages[i].get('flow', '')}') "
                                   "from this motherflow?"):
            return
        del self.stages[i]
        self.refresh_stages()
        self.save_config()

    def edit_stage(self, i):
        regular = self.regular_flows()
        if not regular:
            messagebox.showinfo(APP_NAME, "Create at least 1 regular flow to combine first.")
            return
        st = dict(self.stages[i]) if i is not None else {
            "flow": regular[0], "trans_steps": [], "trans_timeout": 15, "trigger_click": False,
            "max_min": 0, "max_rounds": 0}
        steps = [dict(t) for t in st.get("trans_steps", [])]

        w = ctk.CTkToplevel(self.root, fg_color=BG)
        w.title("Add Flow to Motherflow" if i is None else f"Edit Stage {i + 1}")
        w.resizable(False, False)
        w.transient(self.root)
        set_icon(w)
        center_on(w, self.root, 470, 740)

        def card(title, sub=None):
            c = ctk.CTkFrame(w, fg_color=CARD, corner_radius=12, border_width=1, border_color=BORDER)
            c.pack(fill="x", padx=20, pady=(12, 0))
            h = ctk.CTkFrame(c, fg_color="transparent")
            h.pack(fill="x", padx=14, pady=(10, 2))
            ctk.CTkLabel(h, text=title, font=font(13, "bold"), text_color=TEXT).pack(side="left")
            if sub:
                ctk.CTkLabel(c, text=sub, font=font(10), text_color=MUTED, justify="left",
                             wraplength=380).pack(anchor="w", padx=14)
            return c, h

        # 1. flow
        c, _ = card("1.  Run flow", "This flow's steps repeat until the trigger image 🎯 appears.")
        v_flow = tk.StringVar(value=st["flow"] if st.get("flow") in regular else regular[0])
        ctk.CTkOptionMenu(c, variable=v_flow, values=regular, height=34, fg_color=CARD2, button_color=CARD2,
                          button_hover_color=BORDER, text_color=TEXT, dropdown_fg_color=CARD2,
                          dropdown_hover_color=ACCENT, dropdown_text_color=TEXT, font=font(13, "bold"),
                          dropdown_font=font(12), dynamic_resizing=False).pack(fill="x", padx=14, pady=(6, 12))

        # 2. step sebelum pindah
        c, h = card("2.  Then click these first",
                    "Clicked in order (1 → 2 → 3), each one waits until its image appears, "
                    "then it switches to the next flow.\nDropdown options: click ⏱ Dropdown, open the dropdown "
                    f"within {CAPTURE_DELAY} s (or press F9), then draw a box around the option.\n"
                    "⇣ on a step row = scroll if the option is not visible.  ⇣ above = scroll step.")
        sl = ctk.CTkScrollableFrame(c, height=150, fg_color=CARD2, corner_radius=8, scrollbar_button_color=BORDER)
        sl.pack(fill="x", padx=14, pady=(6, 4))
        thumbs = []

        def draw():
            for x in sl.winfo_children():
                x.destroy()
            thumbs.clear()
            if not steps:
                ctk.CTkLabel(sl, text="No steps — switches as soon as the trigger appears.\n"
                             "Click  “＋ From screen”  to add a click step.", font=font(10),
                             text_color=MUTED, justify="center").pack(pady=40)
                return
            for k, t in enumerate(steps):
                r = ctk.CTkFrame(sl, fg_color=CARD, corner_radius=8)
                r.pack(fill="x", pady=2)
                ctk.CTkLabel(r, text=str(k + 1), width=22, height=22, corner_radius=11, fg_color=ACCENT,
                             text_color="white", font=font(10, "bold")).pack(side="left", padx=8, pady=4)
                b = dict(width=24, height=24, fg_color="transparent", hover_color=BORDER, text_color=MUTED)
                if is_scroll(t):
                    ctk.CTkLabel(r, text="IF" if t.get("scroll_if") else "⇣", width=24, height=20, corner_radius=4,
                                 fg_color="#78350F" if t.get("scroll_if") else "#123A2E",
                                 text_color="#FCD34D" if t.get("scroll_if") else "#6EE7B7",
                                 font=font(10, "bold")).pack(side="left", pady=4)
                    ctk.CTkLabel(r, text=" not found → scroll" if t.get("scroll_if") else " scroll",
                                 font=font(10), text_color="#6EE7B7").pack(side="left")
                else:
                    im = self._thumb(t["path"], (130, 28), store=thumbs)
                    ctk.CTkLabel(r, text="" if im else os.path.basename(t["path"]), image=im,
                                 text_color=MUTED).pack(side="left", pady=4)
                    if t.get("scroll"):
                        ctk.CTkLabel(r, text="IF", width=22, height=18, corner_radius=4, fg_color="#78350F",
                                     text_color="#FCD34D", font=font(9, "bold")).pack(side="left", padx=(6, 0))
                        ctk.CTkLabel(r, text=" ⇣", font=font(10), text_color="#6EE7B7").pack(side="left")
                ctk.CTkButton(r, text="✕", command=lambda kk=k: (steps.pop(kk), draw()),
                              **dict(b, hover_color=RED)).pack(side="right", padx=(0, 6))
                on = t.get("scroll") or is_scroll(t)
                ctk.CTkButton(r, text="⇣", command=lambda kk=k: edit_scroll(kk),
                              **dict(b, text_color="#6EE7B7" if on else MUTED,
                                     fg_color="#123A2E" if on else "transparent",
                                     font=font(13, "bold"))).pack(side="right", padx=2)
                ctk.CTkButton(r, text="▼", state="normal" if k < len(steps) - 1 else "disabled",
                              command=lambda kk=k: mv(kk, 1), **b).pack(side="right")
                ctk.CTkButton(r, text="▲", state="normal" if k else "disabled",
                              command=lambda kk=k: mv(kk, -1), **b).pack(side="right")

        def mv(k, d):
            steps[k], steps[k + d] = steps[k + d], steps[k]
            draw()

        def edit_scroll(k):
            def done(d):
                steps[k] = d
                draw()
            self.scroll_dialog(steps[k], done, parents=[w])

        def add_scroll():
            def done(d):
                steps.append(d)
                draw()
            self.scroll_dialog(self.new_scroll_step(), done, parents=[w])

        def add(pth):
            steps.append(self._new_step(pth, f"Click {len(steps) + 1}"))
            draw()
        cap, ff = self._pick_image([w], "Draw a box around the button to click BEFORE switching flow",
                                   add)
        ctk.CTkButton(h, text="📁", width=30, height=26, fg_color=CARD2, hover_color=BORDER,
                      command=lambda: (ff(), w.lift())).pack(side="right")
        ctk.CTkButton(h, text="⇣", width=30, height=26, fg_color=CARD2, hover_color=BORDER, font=font(14, "bold"),
                      command=add_scroll).pack(side="right", padx=(6, 0))
        ctk.CTkButton(h, text="⏱ Dropdown", width=84, height=26, fg_color=CARD2, hover_color=BORDER,
                      font=font(11, "bold"), command=lambda: cap(CAPTURE_DELAY)).pack(side="right", padx=(6, 0))
        ctk.CTkButton(h, text="＋ From screen", width=90, height=26, fg_color=ACCENT, hover_color=ACCENT_H,
                      font=font(11, "bold"), command=cap).pack(side="right", padx=(6, 0))
        draw()

        v_to = tk.StringVar(value=f"{float(st.get('trans_timeout', 15) or 0):g}")
        r = ctk.CTkFrame(c, fg_color="transparent")
        r.pack(fill="x", padx=14, pady=2)
        ctk.CTkLabel(r, text="Wait for each step at most", font=font(12), text_color=TEXT).pack(side="left")
        ctk.CTkEntry(r, textvariable=v_to, width=56, height=28, fg_color=CARD2, border_color=BORDER,
                     justify="center").pack(side="left", padx=8)
        ctk.CTkLabel(r, text="seconds  (0 = wait forever)", font=font(11), text_color=MUTED).pack(side="left")
        v_click = tk.BooleanVar(value=bool(st.get("trigger_click")))
        ctk.CTkSwitch(c, text="Also click the trigger image first", variable=v_click, onvalue=True, offvalue=False,
                      progress_color=ACCENT, font=font(12)).pack(anchor="w", padx=14, pady=(6, 12))

        # 3. cadangan
        c, _ = card("3.  Fallback  (optional)", "Also switch if the trigger never appears.  0 = off.")
        v_min = tk.StringVar(value=f"{float(st.get('max_min', 0) or 0):g}")
        v_rounds = tk.StringVar(value=str(int(st.get("max_rounds", 0) or 0)))
        r = ctk.CTkFrame(c, fg_color="transparent")
        r.pack(fill="x", padx=14, pady=(6, 12))
        ctk.CTkLabel(r, text="After", font=font(12), text_color=TEXT).pack(side="left")
        ctk.CTkEntry(r, textvariable=v_min, width=52, height=28, fg_color=CARD2, border_color=BORDER,
                     justify="center").pack(side="left", padx=6)
        ctk.CTkLabel(r, text="minutes   or", font=font(12), text_color=MUTED).pack(side="left")
        ctk.CTkEntry(r, textvariable=v_rounds, width=52, height=28, fg_color=CARD2, border_color=BORDER,
                     justify="center").pack(side="left", padx=6)
        ctk.CTkLabel(r, text="flow rounds", font=font(12), text_color=MUTED).pack(side="left")

        def save():
            try:
                to = max(0.0, float((v_to.get() or "0").replace(",", ".")))
                mm = max(0.0, float((v_min.get() or "0").replace(",", ".")))
                rr = max(0, int(v_rounds.get() or 0))
            except ValueError:
                messagebox.showerror(APP_NAME, "Seconds / minutes / rounds must be numbers.", parent=w)
                return
            new = {"flow": v_flow.get(), "trans_steps": steps, "trans_timeout": to,
                   "trigger_click": v_click.get(), "max_min": mm, "max_rounds": rr}
            if i is None:
                self.stages.append(new)
            else:
                self.stages[i] = new
            self.refresh_stages()
            self.save_config()
            w.destroy()

        btns = ctk.CTkFrame(w, fg_color="transparent")
        btns.pack(side="bottom", fill="x", padx=20, pady=14)
        ctk.CTkButton(btns, text="Save", width=110, height=36, fg_color=ACCENT, hover_color=ACCENT_H,
                      font=font(13, "bold"), command=save).pack(side="right")
        ctk.CTkButton(btns, text="Cancel", width=90, height=36, fg_color=CARD2, hover_color=BORDER,
                      command=w.destroy).pack(side="right", padx=8)
        w.after(200, w.lift)

    def flow_settings(self, name):
        s = dict(self.default_settings)
        s.update(self.flows[name].get("settings", {}))
        s["region"] = tuple(s["region"]) if s.get("region") else None
        s.setdefault("stable_max_ms", 4000)
        return s

    def build_mother_plan(self):
        """Susun data tahap untuk worker. Return (plan, pesan_error)."""
        self.snapshot_flow()
        if not self.stages:
            return None, "This motherflow is still empty.\n\nClick  “＋ Add Flow”  to build the flow order."
        trig = [p for p in self.mother_trigger if p]
        # area cari motherflow berlaku untuk semua tahap (None = seluruh layar),
        # supaya daftar dropdown yang terbuka ke bawah tidak terpotong area flow
        m_region = tuple(self.region) if self.region else None
        # semua gambar di kotak IF = variasi (OR): mana pun yang terlihat -> klik dulu
        ap = [pth for pth in self.mother_after if pth]
        after_tpls = []
        if ap:
            t0 = self._new_step(ap[0], "Get Credits" if "get_credits" in os.path.basename(ap[0]).lower() else "Click first")
            t0["alts"] = ap[1:]
            after_tpls = [t0]
        plan = []
        for i, st in enumerate(self.stages):
            name = st.get("flow", "")
            fl = self.flows.get(name)
            if not fl or fl.get("kind") == "mother":
                return None, f"Stage {i + 1}: flow '{name}' not found."
            mm, rr = float(st.get("max_min", 0) or 0), int(st.get("max_rounds", 0) or 0)
            tpls = [dict(t) for t in fl.get("templates", [])]
            if not any(t.get("enabled", True) for t in tpls) and not trig:
                return None, f"Stage {i + 1}: flow '{name}' has no active steps."
            if not trig and not mm and not rr:
                return None, ("Trigger image 🎯 is not set.\n\nClick the  ＋  button on the “Switch trigger image” row and "
                              "draw a box around the image that means it is time to switch flow.")
            ts = self.flow_settings(name)
            ts.update(sequence=True, step_timeout=float(st.get("trans_timeout", 15) or 0), region=m_region,
                      region_screen=self.region_screen)
            aset = dict(ts, step_timeout=float(self.mother_after_wait or 5))
            fs = self.flow_settings(name)
            fs["region"] = m_region
            fs["region_screen"] = self.region_screen
            plan.append({"flow": name, "templates": tpls, "settings": fs, "trigger": trig,
                         "trigger_click": bool(st.get("trigger_click")), "max_min": mm, "max_rounds": rr,
                         "trans_templates": [dict(t) for t in st.get("trans_steps", [])], "trans_settings": ts,
                         "after_templates": after_tpls, "after_settings": aset,
                         "avoid": [p for p in self.mother_avoid if p]})
        return plan, None

    # ---------------- dialog edit gambar ----------------
    def edit_template(self, i):
        t = self.templates[i]
        if is_scroll(t):
            def done(d):
                self.templates[i] = d
                self.refresh_list()
                self.save_config()
            self.scroll_dialog(t, done)
            return
        w = ctk.CTkToplevel(self.root, fg_color=BG)
        w.title(f"Edit Step {i + 1}")
        w.resizable(False, False)
        w.transient(self.root)
        set_icon(w)
        center_on(w, self.root, 440, 690)
        alts = list(t.get("alts", []))

        pv = ctk.CTkFrame(w, fg_color=CARD2, corner_radius=12, height=110)
        pv.pack(fill="x", padx=20, pady=(16, 10))
        pv.pack_propagate(False)
        try:
            im = Image.open(t["path"]).convert("RGB")
            im.thumbnail((380, 90))
            if im.width < 120 and im.height < 50:  # gambar kecil -> perbesar agar jelas
                f = min(120 / im.width, 50 / im.height)
                im = im.resize((int(im.width * f), int(im.height * f)), Image.NEAREST)
            big = ctk.CTkImage(light_image=im, dark_image=im, size=im.size)
            ctk.CTkLabel(pv, text="", image=big).pack(expand=True)
            w._img = big
        except Exception as e:
            ctk.CTkLabel(pv, text=f"Failed to open image\n{e}", text_color=MUTED).pack(expand=True)

        frm = ctk.CTkFrame(w, fg_color=CARD, corner_radius=12, border_width=1, border_color=BORDER)
        frm.pack(fill="x", padx=20)
        v_name = tk.StringVar(value=t["name"])
        v_on = tk.BooleanVar(value=t.get("enabled", True))
        v_custom = tk.BooleanVar(value=bool(t.get("custom_threshold")))
        v_thr = tk.DoubleVar(value=float(t.get("threshold", self.v_threshold.get())))
        v_ox = tk.StringVar(value=str(t.get("offset_x", 0)))
        v_oy = tk.StringVar(value=str(t.get("offset_y", 0)))

        ctk.CTkLabel(frm, text="Name", font=font(11), text_color=MUTED).pack(anchor="w", padx=14, pady=(10, 0))
        ctk.CTkEntry(frm, textvariable=v_name, height=34, fg_color=CARD2, border_color=BORDER).pack(fill="x", padx=14)
        ctk.CTkSwitch(frm, text="Enabled", variable=v_on, onvalue=True, offvalue=False, progress_color=ACCENT,
                      font=font(12)).pack(anchor="w", padx=14, pady=(10, 4))

        accrow = ctk.CTkFrame(frm, fg_color="transparent")
        accrow.pack(fill="x", padx=14, pady=(4, 0))
        l_thr = ctk.CTkLabel(accrow, text="", font=font(13, "bold"), text_color=ACCENT)
        slider = ctk.CTkSlider(frm, from_=0.5, to=1.0, number_of_steps=50, variable=v_thr,
                               progress_color=ACCENT, button_color=ACCENT, button_hover_color=ACCENT_H)

        def upd(*_):
            on = v_custom.get()
            l_thr.configure(text=f"{v_thr.get():.0%}" if on else f"main {self.v_threshold.get():.0%}",
                            text_color=ACCENT if on else MUTED)
            slider.configure(state="normal" if on else "disabled",
                             progress_color=ACCENT if on else BORDER,
                             button_color=ACCENT if on else MUTED)
        ctk.CTkSwitch(accrow, text="Custom accuracy for this image", variable=v_custom, onvalue=True,
                      offvalue=False, progress_color=ACCENT, font=font(12), command=upd).pack(side="left")
        l_thr.pack(side="right")
        slider.pack(fill="x", padx=14, pady=(6, 8))
        v_thr.trace_add("write", upd)
        upd()

        off = ctk.CTkFrame(frm, fg_color="transparent")
        off.pack(fill="x", padx=14, pady=(2, 12))
        ctk.CTkLabel(off, text="Click point offset", font=font(12), text_color=TEXT).pack(side="left")
        ctk.CTkEntry(off, textvariable=v_oy, width=58, height=30, fg_color=CARD2, border_color=BORDER,
                     justify="center").pack(side="right")
        ctk.CTkLabel(off, text="Y", text_color=MUTED).pack(side="right", padx=4)
        ctk.CTkEntry(off, textvariable=v_ox, width=58, height=30, fg_color=CARD2, border_color=BORDER,
                     justify="center").pack(side="right")
        ctk.CTkLabel(off, text="X", text_color=MUTED).pack(side="right", padx=4)
        ctk.CTkLabel(frm, text="0, 0 = click exactly at the image center", font=font(10),
                     text_color=MUTED).pack(anchor="w", padx=14, pady=(0, 4))
        sc = {k: t[k] for k in self.SCROLL_KEYS if k in t}
        scr = ctk.CTkFrame(frm, fg_color="transparent")
        scr.pack(fill="x", padx=14, pady=(0, 10))
        l_sc = ctk.CTkLabel(scr, text="", font=font(11), text_color=MUTED)

        def upd_sc():
            l_sc.configure(text=("Scroll if not found:  " + self.scroll_desc(sc)) if sc.get("scroll")
                           else "Scroll if not found:  off",
                           text_color="#6EE7B7" if sc.get("scroll") else MUTED)

        def set_sc(d):
            sc.clear()
            sc.update({k: d[k] for k in self.SCROLL_KEYS if k in d})
            upd_sc()
        ctk.CTkButton(scr, text="⇣ Set…", width=70, height=26, fg_color=CARD2, hover_color=BORDER,
                      command=lambda: self.scroll_dialog(dict(t, **sc), set_sc, parents=[w])).pack(side="right")
        l_sc.pack(side="left")
        upd_sc()

        # ---- gambar alternatif (OR)
        af = ctk.CTkFrame(w, fg_color=CARD, corner_radius=12, border_width=1, border_color=BORDER)
        af.pack(fill="x", padx=20, pady=(10, 0))
        ah = ctk.CTkFrame(af, fg_color="transparent")
        ah.pack(fill="x", padx=14, pady=(8, 2))
        ctk.CTkLabel(ah, text="Alternative images (OR)", font=font(12, "bold"), text_color=TEXT).pack(side="left")
        alt_list = ctk.CTkFrame(af, fg_color="transparent")
        alt_list.pack(fill="x", padx=14, pady=(0, 8))
        thumbs = []

        def draw_alts():
            for c in alt_list.winfo_children():
                c.destroy()
            thumbs.clear()
            if not alts:
                ctk.CTkLabel(alt_list, text="None yet. This step matches when the main image above appears.",
                             font=font(10), text_color=MUTED).pack(anchor="w")
                return
            for k, pth in enumerate(alts):
                r = ctk.CTkFrame(alt_list, fg_color=CARD2, corner_radius=8)
                r.pack(fill="x", pady=2)
                ctk.CTkLabel(r, text="OR", width=26, height=18, corner_radius=4, fg_color="#3B2F7A",
                             text_color="#C4B5FD", font=font(9, "bold")).pack(side="left", padx=8)
                try:
                    im = Image.open(pth).convert("RGB")
                    im.thumbnail((150, 28))
                    ci = ctk.CTkImage(light_image=im, dark_image=im, size=im.size)
                    thumbs.append(ci)
                    ctk.CTkLabel(r, text="", image=ci).pack(side="left", pady=4)
                except Exception:
                    ctk.CTkLabel(r, text=os.path.basename(pth), text_color=MUTED).pack(side="left")
                ctk.CTkButton(r, text="✕", width=26, height=24, fg_color="transparent", hover_color=RED,
                              text_color=MUTED, command=lambda kk=k: (alts.pop(kk), draw_alts())).pack(side="right", padx=6)

        def add_alt(pth):
            alts.append(pth)
            draw_alts()
        ctk.CTkButton(ah, text="📁", width=30, height=26, fg_color=CARD2, hover_color=BORDER,
                      command=lambda: (self.add_alt_file(i, on_done=add_alt), w.lift())).pack(side="right")
        ctk.CTkButton(ah, text="＋ From screen", width=90, height=26, fg_color=ACCENT, hover_color=ACCENT_H,
                      font=font(11, "bold"),
                      command=lambda: self.add_alt_capture(i, on_done=add_alt, hide=[w])).pack(side="right", padx=6)
        draw_alts()

        result = ctk.CTkLabel(w, text="", font=font(11), text_color=MUTED, wraplength=400, justify="left")

        def current():
            try:
                ox, oy = int(v_ox.get() or 0), int(v_oy.get() or 0)
            except ValueError:
                messagebox.showerror(APP_NAME, "Offset X / Y must be numbers.", parent=w)
                return None
            return dict(t, **sc, name=v_name.get().strip() or t["name"], enabled=v_on.get(),
                        custom_threshold=v_custom.get(), threshold=round(float(v_thr.get()), 3),
                        offset_x=ox, offset_y=oy, alts=list(alts))

        def do_test():
            c = current()
            if c:
                ok, msg = self.test_template(c, hide=[w])
                result.configure(text=("✅ " if ok else "❌ ") + msg, text_color="#4ADE80" if ok else "#F87171")

        def save():
            c = current()
            if c:
                self.templates[i] = c
                self.refresh_list()
                self.save_config()
                w.destroy()

        ctk.CTkButton(w, text="🔍  Test: find on screen now", height=34, fg_color=CARD2, hover_color=BORDER,
                      font=font(12), command=do_test).pack(fill="x", padx=20, pady=(12, 4))
        result.pack(anchor="w", padx=22)
        btns = ctk.CTkFrame(w, fg_color="transparent")
        btns.pack(side="bottom", fill="x", padx=20, pady=16)
        ctk.CTkButton(btns, text="Save", width=110, height=36, fg_color=ACCENT, hover_color=ACCENT_H,
                      font=font(13, "bold"), command=save).pack(side="right")
        ctk.CTkButton(btns, text="Cancel", width=90, height=36, fg_color=CARD2, hover_color=BORDER,
                      command=w.destroy).pack(side="right", padx=8)
        w.after(200, w.lift)

    def test_template(self, t, hide=()):
        """Cari 1 gambar di layar saat ini. Return (ketemu, pesan)."""
        tpls = [imread_unicode(pth) for pth in step_images(t)]
        if all(x is None for x in tpls):
            return False, "Failed to read the image file."
        wins = [self.root, *hide]
        for x in wins:
            x.withdraw()
        self.root.update()
        time.sleep(0.35)
        try:
            reg = self.region if same_screen(self.region_screen, screen_info()) else None
            img, ox, oy = grab(reg)
        finally:
            for x in reversed(wins):
                x.deiconify()
        s = self.collect_settings()
        screen = prep(cv2.cvtColor(np.array(img), cv2.COLOR_RGB2BGR), s["grayscale"])
        group = MacroWorker([], s, lambda m: None, lambda: None).build_group(
            [p for p, x in zip(step_images(t), tpls) if x is not None], s)
        thr = tpl_threshold(t, s["threshold"])
        t0 = time.time()
        hits = find_group(screen, group, thr, find_all=True)
        dt = time.time() - t0
        if hits:
            x, y, w, h, sc, k, alt = hits[0]
            which = alt_tag(group, alt).replace("[", "(").replace("]", ")")
            msg = (f"Found{which}. Similarity {sc:.0%} (size {k:.2f}x) at "
                   f"({ox + x + w // 2}, {oy + y + h // 2}). Search time {dt:.2f} s.")
            self.log(f"Test '{t['name']}': {msg}")
            return True, msg
        best = find_group(screen, group, -1.0)
        b = f"{best[0][4]:.0%}" if best else "-"
        msg = (f"Not found. Best similarity {b}, needs {thr:.0%}. "
               "Try lowering the accuracy, or make sure the image is currently on screen.")
        self.log(f"Test '{t['name']}': {msg}")
        return False, msg

    # ---------------- pengaturan lanjutan ----------------
    def open_advanced(self):
        if self._adv is not None and self._adv.winfo_exists():
            self._adv.lift()
            self._adv.focus()
            return
        w = self._adv = ctk.CTkToplevel(self.root, fg_color=BG)
        w.title("Settings")
        w.transient(self.root)
        set_icon(w)
        center_on(w, self.root, 480, 680)

        def close():
            self.save_config()
            self.refresh_list()
            w.destroy()

        w.protocol("WM_DELETE_WINDOW", close)
        bottom = ctk.CTkFrame(w, fg_color="transparent")
        bottom.pack(side="bottom", fill="x", padx=16, pady=12)
        ctk.CTkButton(bottom, text="Done", height=36, fg_color=ACCENT, hover_color=ACCENT_H,
                      font=font(13, "bold"), command=close).pack(fill="x")

        sf = ctk.CTkScrollableFrame(w, fg_color="transparent", scrollbar_button_color=BORDER)
        sf.pack(fill="both", expand=True, padx=8, pady=(10, 0))

        def section(title):
            c = ctk.CTkFrame(sf, fg_color=CARD, corner_radius=12, border_width=1, border_color=BORDER)
            c.pack(fill="x", padx=6, pady=6)
            ctk.CTkLabel(c, text=title, font=font(13, "bold"), text_color=TEXT).pack(anchor="w", padx=14, pady=(10, 4))
            return c

        def num(parent, label, var, unit="", width=80):
            r = ctk.CTkFrame(parent, fg_color="transparent")
            r.pack(fill="x", padx=14, pady=3)
            ctk.CTkLabel(r, text=label, font=font(12), text_color=TEXT).pack(side="left")
            if unit:
                ctk.CTkLabel(r, text=unit, font=font(11), text_color=MUTED, width=34).pack(side="right")
            ctk.CTkEntry(r, textvariable=var, width=width, height=30, fg_color=CARD2, border_color=BORDER,
                         justify="center").pack(side="right", padx=4)

        def switch(parent, label, var):
            ctk.CTkSwitch(parent, text=label, variable=var, onvalue=True, offvalue=False,
                          progress_color=ACCENT, font=font(12), text_color=TEXT).pack(anchor="w", padx=14, pady=4)

        def end(c):
            ctk.CTkFrame(c, fg_color="transparent", height=6).pack()

        c = section("⏱  Timing")
        num(c, "Delay between loops", self.v_interval, "ms")
        num(c, "Delay after click", self.v_click_delay, "ms")
        num(c, "Countdown before start", self.v_start_delay, "sec")
        end(c)

        c = section("🖱  Click")
        r = ctk.CTkFrame(c, fg_color="transparent")
        r.pack(fill="x", padx=14, pady=3)
        ctk.CTkLabel(r, text="Mouse button", font=font(12), text_color=TEXT).pack(side="left")
        ctk.CTkSegmentedButton(r, values=list(MOUSE_FLAGS), variable=self.v_button, selected_color=ACCENT,
                               selected_hover_color=ACCENT_H, unselected_color=CARD2,
                               fg_color=CARD2).pack(side="right")
        switch(c, "Double click", self.v_double)
        switch(c, "Return the mouse to where it was after clicking", self.v_return)
        switch(c, "Click every match (not just the best one)", self.v_click_all)
        switch(c, "Only 1 image per loop", self.v_first_only)
        end(c)

        c = section("🔍  Detection")
        switch(c, "Wait until the image is stable (for animations / popups)", self.v_stable)
        num(c, "Stability check every", self.v_stable_ms, "ms")
        switch(c, "Grayscale mode (faster)", self.v_gray)
        ctk.CTkLabel(c, text="Size range (when 'different size' is on)", font=font(11),
                     text_color=MUTED).pack(anchor="w", padx=14, pady=(6, 0))
        num(c, "Smallest size", self.v_scale_min, "x")
        num(c, "Largest size", self.v_scale_max, "x")
        num(c, "Number of size steps", self.v_scale_steps, "")
        end(c)

        c = section("🧭  Search area")
        r = ctk.CTkFrame(c, fg_color="transparent")
        r.pack(fill="x", padx=14, pady=3)
        ctk.CTkLabel(r, textvariable=self.v_region_text, font=font(12, "bold"), text_color=ACCENT).pack(side="left")
        ctk.CTkButton(r, text="Full screen", width=100, height=30, fg_color=CARD2, hover_color=BORDER,
                      command=self.clear_region).pack(side="right")
        ctk.CTkButton(r, text="Pick area", width=90, height=30, fg_color=ACCENT, hover_color=ACCENT_H,
                      command=self.pick_region).pack(side="right", padx=6)
        ctk.CTkLabel(c, text="Smaller area = faster search", font=font(10),
                     text_color=MUTED).pack(anchor="w", padx=14)
        end(c)

        c = section("⏹  Stopping")
        switch(c, "Stop when the mouse is moved", self.v_stop_move)
        num(c, "Mouse movement tolerance", self.v_move_tol, "px")
        end(c)

        c = section("📟  Info panel while running")
        switch(c, "Show step & countdown on screen", self.v_hud)
        r = ctk.CTkFrame(c, fg_color="transparent")
        r.pack(fill="x", padx=14, pady=3)
        ctk.CTkLabel(r, text="Position", font=font(12), text_color=TEXT).pack(side="left")
        ctk.CTkSegmentedButton(r, values=["Top left", "Top right", "Bottom right"], variable=self.v_hud_pos,
                               selected_color=ACCENT, selected_hover_color=ACCENT_H, unselected_color=CARD2,
                               fg_color=CARD2).pack(side="right")
        ctk.CTkLabel(c, text="The panel is not captured in screenshots & clicks pass through it", font=font(10),
                     text_color=MUTED).pack(anchor="w", padx=14)
        end(c)

        c = section("🧰  Other")
        switch(c, "Minimize the window while running", self.v_minimize)
        switch(c, "Log loops that find no image", self.v_log_miss)
        switch(c, "🔴 Record mode (screenshots + log to the debug folder)", self.v_debug)
        end(c)

        c = section("🔄  Updates")
        ctk.CTkLabel(c, text=f"This version: {APP_VERSION}", font=font(12), text_color=TEXT).pack(anchor="w", padx=14)
        ctk.CTkLabel(c, text="Update source — a folder (flash drive / shared folder) or a URL that holds\n"
                             "version.json + MacroImage.exe", font=font(10), text_color=MUTED,
                     justify="left").pack(anchor="w", padx=14, pady=(6, 2))
        v_src = tk.StringVar(value=self.app_cfg.get("update_source", ""))
        v_auto = tk.BooleanVar(value=bool(self.app_cfg.get("auto_update", True)))
        v_src.trace_add("write", lambda *_: self.app_cfg.update(update_source=v_src.get().strip()))
        v_auto.trace_add("write", lambda *_: self.app_cfg.update(auto_update=bool(v_auto.get())))
        r = ctk.CTkFrame(c, fg_color="transparent")
        r.pack(fill="x", padx=14, pady=3)

        def browse():
            d = filedialog.askdirectory(parent=w, title="Folder that holds version.json + MacroImage.exe")
            if d:
                v_src.set(os.path.normpath(d))
        ctk.CTkButton(r, text="Browse…", width=80, height=30, fg_color=CARD2, hover_color=BORDER,
                      command=browse).pack(side="right")
        ctk.CTkEntry(r, textvariable=v_src, height=30, fg_color=CARD2, border_color=BORDER,
                     placeholder_text="e.g. D:\\MacroImage\\updates").pack(side="left", fill="x", expand=True, padx=(0, 6))
        switch(c, "Check for updates when the app starts", v_auto)
        ctk.CTkButton(c, text="🔄  Check for updates now", height=32, fg_color=ACCENT, hover_color=ACCENT_H,
                      command=lambda: self.check_update(manual=True, parent=w)).pack(fill="x", padx=14, pady=(4, 2))
        end(c)

    def pick_region(self):
        adv = self._adv if (self._adv is not None and self._adv.winfo_exists()) else None
        if adv:
            adv.withdraw()

        def done(res):
            if adv and adv.winfo_exists():
                adv.deiconify()
            if not res:
                return
            self.region = res[1]
            self.region_screen = screen_info()
            self._update_region_text()
            self.save_config()
        RegionSelector(self.root, done, "Drag the area where images will be searched   |   Esc = cancel")

    def clear_region(self):
        self.region = None
        self.region_screen = None
        self._update_region_text()
        self.save_config()

    def _update_region_text(self):
        if self.region:
            l, t, r, b = self.region
            self.v_region_text.set(f"{r - l} x {b - t} px  @ ({l}, {t})")
        else:
            self.v_region_text.set("Full screen")

    # ---------------- run control ----------------
    def collect_settings(self):
        return {
            "threshold": float(self.v_threshold.get()),
            "interval": max(0, int(self.v_interval.get())),
            "click_delay": max(0, int(self.v_click_delay.get())),
            "start_delay": max(0, int(self.v_start_delay.get())),
            "mode": self.v_mode.get(),
            "duration_min": float(self.v_duration.get()),
            "loop_count": int(self.v_count.get()),
            "stop_on_move": self.v_stop_move.get(),
            "move_tolerance": int(self.v_move_tol.get()),
            "button": self.v_button.get(),
            "double": self.v_double.get(),
            "return_mouse": self.v_return.get(),
            "grayscale": self.v_gray.get(),
            "click_all": self.v_click_all.get(),
            "first_only": self.v_first_only.get(),
            "log_miss": self.v_log_miss.get(),
            "minimize": self.v_minimize.get(),
            "debug": self.v_debug.get(),
            "stable": self.v_stable.get(),
            "stable_ms": max(10, int(self.v_stable_ms.get())),
            "stable_max_ms": 4000,
            "sequence": self.v_sequence.get(),
            "step_timeout": max(0.0, float(self.v_step_timeout.get())),
            "multiscale": self.v_multiscale.get(),
            "scale_min": float(self.v_scale_min.get()),
            "scale_max": float(self.v_scale_max.get()),
            "scale_steps": max(2, int(self.v_scale_steps.get())),
            "hud": self.v_hud.get(),
            "hud_pos": self.v_hud_pos.get(),
            "region": self.region,
            "region_screen": self.region_screen if self.region else None,
        }

    def toggle_run(self):
        if self.worker is None:
            self.start()
        else:
            self.stop()

    def start(self):
        if self.worker is not None:
            return
        plan = None
        if self.is_mother:
            plan, err = self.build_mother_plan()
            if err:
                messagebox.showwarning(APP_NAME, err)
                return
        elif not any(t.get("enabled", True) for t in self.templates):
            messagebox.showwarning(APP_NAME, "Add at least 1 enabled step first.\n\n"
                                   "Click  “＋ New Step”  and draw a box around the button to click.")
            return
        try:
            s = self.collect_settings()
        except (tk.TclError, ValueError):
            messagebox.showerror(APP_NAME, "Some setting values are not valid.\n"
                                 "Check duration / loop count / Settings.")
            return
        self.save_config()
        self.btn_start.configure(text="■   STOP", fg_color=RED, hover_color=RED_H)
        self.status.configure(text="Running…  move the mouse or press F8 to stop", text_color="#4ADE80")
        self.flow_menu.configure(state="disabled")
        if s["minimize"]:
            self.root.iconify()
        self.worker = MacroWorker([dict(t) for t in self.templates], s, self.log,
                                  lambda: self.root.after(0, self._on_worker_done), mother=plan)
        if s["hud"]:
            try:
                self.hud = StepHUD(self.root, s["hud_pos"], mother=plan is not None)
            except Exception as e:
                self.hud = None
                self.log(f"[!] Failed to create the info panel: {e}")
        self.worker.start()
        self._hud_tick()

    def _hud_tick(self):
        if self.worker is None:
            return
        if self.hud is not None:
            try:
                self.hud.update(self.worker.state)
            except Exception:
                pass
        self.root.after(100, self._hud_tick)

    def stop(self):
        if self.worker:
            self.worker.stop()

    def _on_worker_done(self):
        self.worker = None
        self._drain()
        if self.hud is not None:
            self.hud.close()
            self.hud = None
        self.btn_start.configure(text="▶   START", fg_color=GREEN, hover_color=GREEN_H)
        self.flow_menu.configure(state="normal")
        # tampilkan ringkasan terakhir
        last = ""
        last = next((l for l in reversed(self.log_lines[-50:])
                     if "Stopped:" in l or "ERROR" in l or "[!]" in l), "")
        self.status.configure(text=(last.split("] ", 1)[-1] if last else "Ready") + "   ·   F7 to start again",
                              text_color=MUTED)
        if self.v_minimize.get():
            self.root.deiconify()
            self.root.lift()

    # ---------------- config ----------------
    VAR_MAP = {
        "threshold": "v_threshold", "interval": "v_interval", "click_delay": "v_click_delay",
        "start_delay": "v_start_delay", "mode": "v_mode", "duration_min": "v_duration",
        "loop_count": "v_count", "stop_on_move": "v_stop_move", "move_tolerance": "v_move_tol",
        "button": "v_button", "double": "v_double", "return_mouse": "v_return",
        "grayscale": "v_gray", "click_all": "v_click_all", "first_only": "v_first_only",
        "log_miss": "v_log_miss", "minimize": "v_minimize",
        "debug": "v_debug", "stable": "v_stable", "stable_ms": "v_stable_ms",
        "sequence": "v_sequence", "step_timeout": "v_step_timeout",
        "multiscale": "v_multiscale", "scale_min": "v_scale_min",
        "scale_max": "v_scale_max", "scale_steps": "v_scale_steps",
        "hud": "v_hud", "hud_pos": "v_hud_pos",
    }

    # ---------------- flow (profil) ----------------
    def flow_template_dir(self):
        safe = "".join(c if c.isalnum() or c in " -_" else "_" for c in self.current_flow).strip() or "flow"
        d = os.path.join(TEMPLATE_DIR, safe)
        os.makedirs(d, exist_ok=True)
        return d

    def snapshot_flow(self):
        """Simpan state GUI saat ini ke self.flows[current_flow]."""
        try:
            s = self.collect_settings()
        except (tk.TclError, ValueError):
            s = self.flows.get(self.current_flow, {}).get("settings", {})
        if self.is_mother:
            self.flows[self.current_flow] = {"kind": "mother", "settings": s, "templates": [],
                                             "trigger": list(self.mother_trigger),
                                             "after": list(self.mother_after),
                                             "after_wait": self.mother_after_wait,
                                             "avoid": list(self.mother_avoid),
                                             "stages": json.loads(json.dumps(self.stages))}
        else:
            self.flows[self.current_flow] = {"settings": s, "templates": [dict(t) for t in self.templates]}

    def apply_flow(self, name):
        """Tampilkan flow `name` di GUI."""
        self.current_flow = name
        data = self.flows.setdefault(name, {"settings": dict(self.default_settings), "templates": []})
        s = dict(self.default_settings)
        s.update(data.get("settings", {}))
        s["button"] = OLD_BUTTONS.get(s.get("button"), s.get("button") or "Left")
        s["hud_pos"] = OLD_HUD_POS.get(s.get("hud_pos"), s.get("hud_pos") or "Top right")
        for key, attr in self.VAR_MAP.items():
            if key in s:
                try:
                    getattr(self, attr).set(s[key])
                except tk.TclError:
                    pass
        self.region = tuple(s["region"]) if s.get("region") else None
        self.region_screen = s.get("region_screen") or (dict(LEGACY_SCREEN) if self.region else None)
        self._update_region_text()
        self.templates = [dict(t) for t in data.get("templates", [])]
        self.is_mother = data.get("kind") == "mother"
        self.stages = json.loads(json.dumps(data.get("stages", [])))
        self.mother_trigger = list(data.get("trigger", []))
        self.mother_after = list(data.get("after", []))
        self.mother_after_wait = float(data.get("after_wait", 5) or 5)
        self.mother_avoid = list(data.get("avoid", []))
        self.refresh_list()
        self._update_kind_ui()
        self.refresh_flow_list()
        self._sync_mode_ui()
        self._update_acc_label()
        self.root.title(f"{APP_NAME}  —  {name}  ·  by {BRAND}")

    FLOW_ICON, MOTHER_ICON = "🖱", "⛓"

    def _flow_label(self, name):
        """Nama flow di dropdown, dengan ikon jenisnya: 🖱 flow biasa, ⛓ motherflow."""
        mother = self.flows.get(name, {}).get("kind") == "mother"
        return f"{self.MOTHER_ICON if mother else self.FLOW_ICON}   {name}"

    def _flow_from_label(self, label):
        return getattr(self, "_flow_labels", {}).get(label, label)

    def refresh_flow_list(self):
        self._flow_labels = {self._flow_label(n): n for n in self.flows}
        self.flow_menu.configure(values=list(self._flow_labels))
        self.v_flow.set(self._flow_label(self.current_flow))
        mother = getattr(self, "is_mother", False)
        self.l_flow_kind.configure(text="MOTHERFLOW" if mother else "FLOW",
                                   text_color="#C4B5FD" if mother else MUTED)
        self.flow_menu.configure(fg_color="#2A2350" if mother else CARD2,
                                 button_color="#2A2350" if mother else CARD2)

    def on_flow_selected(self, _=None):
        name = self._flow_from_label(self.v_flow.get())
        if name == self.current_flow or self.worker is not None:
            self.v_flow.set(self._flow_label(self.current_flow))
            return
        self.snapshot_flow()
        self.apply_flow(name)
        self.save_config()
        self.log(f"Switched to flow '{name}'" + (f" (motherflow, {len(self.stages)} stages)" if self.is_mother
                                               else f" ({len(self.templates)} images)"))

    def _ask_flow_name(self, title, initial=""):
        name = InputDialog(self.root, title, "Flow name:", initial).value
        if not name:
            return None
        if name in self.flows:
            messagebox.showerror(APP_NAME, f"Flow '{name}' already exists.")
            return None
        return name

    def new_flow(self, mother=False):
        if self.worker is not None:
            return
        if mother and not any(v.get("kind") != "mother" for v in self.flows.values()):
            messagebox.showinfo(APP_NAME, "Create at least 1 regular flow to combine first.")
            return
        name = self._ask_flow_name("New Motherflow" if mother else "New Flow",
                                   "Motherflow" if mother and "Motherflow" not in self.flows else "")
        if not name:
            return
        self.snapshot_flow()
        if mother:
            self.flows[name] = {"kind": "mother", "settings": dict(self.default_settings),
                                "templates": [], "stages": []}
        else:
            self.flows[name] = {"settings": dict(self.default_settings), "templates": []}
        self.apply_flow(name)
        self.save_config()
        self.log(f"Motherflow '{name}' created. Click '＋ Add Flow' to build the order." if mother
                 else f"New flow '{name}' created. Add images.")

    def duplicate_flow(self):
        if self.worker is not None:
            return
        name = self._ask_flow_name("Duplicate Flow", self.current_flow + " (copy)")
        if not name:
            return
        self.snapshot_flow()
        self.flows[name] = json.loads(json.dumps(self.flows[self.current_flow]))
        self.apply_flow(name)
        self.save_config()
        self.log(f"Flow '{name}' created as a copy.")

    def rename_flow(self):
        if self.worker is not None:
            return
        name = self._ask_flow_name("Rename Flow", self.current_flow)
        if not name:
            return
        self.snapshot_flow()
        old = self.current_flow
        self.flows = {(name if k == old else k): v for k, v in self.flows.items()}
        for v in self.flows.values():  # perbarui referensi di motherflow
            for st in v.get("stages", []):
                if st.get("flow") == old:
                    st["flow"] = name
                if st.get("transition") == old:
                    st["transition"] = name
        self.apply_flow(name)
        self.save_config()

    def delete_flow(self):
        if self.worker is not None:
            return
        if len(self.flows) <= 1:
            messagebox.showinfo(APP_NAME, "There must be at least 1 flow.")
            return
        old = self.current_flow
        users = [k for k, v in self.flows.items() if k != old and any(
            st.get("flow") == old or st.get("transition") == old for st in v.get("stages", []))]
        warn = (f"\n\nThis flow is used in motherflow: {', '.join(users)}.\n"
                "The stages that use it will be removed too.") if users else ""
        if not messagebox.askyesno(APP_NAME, f"Delete flow '{old}'?{warn}\n\n"
                                   "(Image files in the templates folder are not deleted)"):
            return
        del self.flows[old]
        for v in self.flows.values():
            if "stages" in v:
                v["stages"] = [st for st in v["stages"] if st.get("flow") != old]
                for st in v["stages"]:
                    if st.get("transition") == old:
                        st["transition"] = ""
        self.apply_flow(next(iter(self.flows)))
        self.save_config()

    # ---------------- simpan / muat ----------------
    @staticmethod
    def _rel(path):
        try:
            rel = os.path.relpath(path, APP_DIR)
            return path if rel.startswith("..") else rel
        except ValueError:
            return path

    def save_config(self):
        if not getattr(self, "current_flow", None):
            return
        self.snapshot_flow()
        flows = {}
        for name, data in self.flows.items():
            tpls = []
            for t in data["templates"]:
                t2 = dict(t)
                t2["path"] = self._rel(t2["path"]) if t2.get("path") else ""
                if t2.get("scroll_img"):
                    t2["scroll_img"] = self._rel(t2["scroll_img"])
                t2["alts"] = [self._rel(a) for a in t2.get("alts", [])]
                tpls.append(t2)
            flows[name] = {"settings": data["settings"], "templates": tpls}
            if data.get("kind") == "mother":
                flows[name]["kind"] = "mother"
                flows[name]["trigger"] = [self._rel(a) for a in data.get("trigger", [])]
                flows[name]["after"] = [self._rel(a) for a in data.get("after", [])]
                flows[name]["after_wait"] = data.get("after_wait", 5)
                flows[name]["avoid"] = [self._rel(a) for a in data.get("avoid", [])]
                flows[name]["stages"] = [dict(st, trans_steps=[dict(t, path=self._rel(t["path"]) if t.get("path") else "",
                                                                    scroll_img=self._rel(t["scroll_img"]) if t.get("scroll_img") else None,
                                                                    alts=[self._rel(a) for a in t.get("alts", [])])
                                                             for t in st.get("trans_steps", [])])
                                         for st in data.get("stages", [])]
        tmp = CONFIG_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"current_flow": self.current_flow, "app": self.app_cfg, "flows": flows}, f, indent=2)
        os.replace(tmp, CONFIG_PATH)

    def load_config(self):
        self.flows = {}
        current = None
        if os.path.exists(CONFIG_PATH):
            try:
                with open(CONFIG_PATH, encoding="utf-8") as f:
                    data = json.load(f)
            except Exception as e:
                self.log(f"Failed to read config: {e}")
                data = {}
            if isinstance(data.get("app"), dict):
                self.app_cfg.update(data["app"])
            if not (self.app_cfg.get("update_source") or "").strip():
                self.app_cfg["update_source"] = DEFAULT_UPDATE_SOURCE
            if "flows" in data:
                self.flows = data["flows"]
                current = data.get("current_flow")
            elif "settings" in data or "templates" in data:
                # format lama (1 setup) -> jadikan flow "Instagram Follower"
                self.flows = {"Instagram Follower": {"settings": data.get("settings", {}),
                                                     "templates": data.get("templates", [])}}
                current = "Instagram Follower"
                self.log("Old setup moved to flow 'Instagram Follower'.")
        self._normalize_flows(self.flows)
        if not self.flows:
            self.flows = {"Flow 1": {"settings": dict(self.default_settings), "templates": []}}
        if current not in self.flows:
            current = next(iter(self.flows))
        self.apply_flow(current)
        self.log(f"Config loaded: {len(self.flows)} flows. Active: '{current}'.")

    @staticmethod
    def _normalize_flows(flows):
        """Lengkapi data flow hasil baca JSON: path relatif -> absolut, data versi lama -> versi baru."""
        old_names = {"IF belum ketemu → scroll bawah": "IF not found → scroll down",
                     "IF belum ketemu → scroll atas": "IF not found → scroll up",
                     "Scroll bawah": "Scroll down", "Scroll atas": "Scroll up",
                     "Klik dulu": "Click first", "Gambar pemicu": "Trigger image"}

        def en_name(t):  # nama otomatis versi bahasa Indonesia -> bahasa Inggris
            nm = t.get("name", "")
            if nm in old_names:
                t["name"] = old_names[nm]
            elif nm.startswith("Klik ") and nm[5:].isdigit():
                t["name"] = "Click " + nm[5:]
        for fl in flows.values():
            for t in fl.get("templates", []):
                en_name(t)
            for st in fl.get("stages", []):
                for t in st.get("trans_steps", []):
                    en_name(t)
        for fl in flows.values():
            fl.setdefault("settings", {})
            fl.setdefault("templates", [])
            ab = lambda a: a if os.path.isabs(a) else os.path.join(APP_DIR, a)
            if fl.get("kind") == "mother":
                fl["trigger"] = [ab(a) for a in fl.get("trigger", [])]
                fl["after"] = [ab(a) for a in fl.get("after", [])]
                fl["avoid"] = [ab(a) for a in fl.get("avoid", [])]
            for st in fl.get("stages", []):
                # versi lama: pemicu per tahap -> jadikan pemicu bersama
                for a in st.pop("trigger", []):
                    if ab(a) not in fl.setdefault("trigger", []):
                        fl["trigger"].append(ab(a))
                st.setdefault("trans_steps", [])
                for t in st["trans_steps"]:
                    t["path"] = ab(t["path"]) if t.get("path") else ""
                    if t.get("scroll_img"):
                        t["scroll_img"] = ab(t["scroll_img"])
                    t["alts"] = [ab(a) for a in t.get("alts", [])]
                st.setdefault("trans_timeout", 15)
            g = float(fl["settings"].get("threshold", 0.85))
            for k, t in enumerate(fl["templates"]):
                # nama otomatis lama (target_YYYYMMDD_HHMMSS) -> "Gambar N" agar mudah dibaca
                nm = t.get("name", "")
                if nm.startswith("target_") and nm[7:].replace("_", "").isdigit():
                    t["name"] = f"Step {k + 1}"
                if t.get("path") and not os.path.isabs(t["path"]):
                    t["path"] = os.path.join(APP_DIR, t["path"])
                if t.get("scroll_img") and not os.path.isabs(t["scroll_img"]):
                    t["scroll_img"] = os.path.join(APP_DIR, t["scroll_img"])
                t["alts"] = [a if os.path.isabs(a) else os.path.join(APP_DIR, a) for a in t.get("alts", [])]
                if "custom_threshold" not in t:  # data lama: anggap khusus jika beda dari akurasi utama
                    t["custom_threshold"] = abs(float(t.get("threshold", g)) - g) > 1e-6
        for fl in flows.values():
            for st in fl.get("stages", []):
                tr = st.pop("transition", "")
                if tr and not st["trans_steps"] and tr in flows:
                    st["trans_steps"] = [dict(t) for t in flows[tr].get("templates", [])]

    # ---------------- save config / load config (file .zip berisi config + semua gambar) ----------------
    EXPORT_JSON = "macroimage_config.json"

    @staticmethod
    def _map_flow_paths(flows, fn):
        """Ganti setiap path gambar di semua flow dengan fn(path) (in place)."""
        def step(t):
            if t.get("path"):
                t["path"] = fn(t["path"])
            if t.get("scroll_img"):
                t["scroll_img"] = fn(t["scroll_img"])
            t["alts"] = [fn(a) for a in t.get("alts", []) if a]
        for fl in flows.values():
            for t in fl.get("templates", []):
                step(t)
            for key in ("trigger", "after", "avoid"):
                if fl.get(key):
                    fl[key] = [fn(a) for a in fl[key] if a]
            for st in fl.get("stages", []):
                for key in ("trigger",):  # data versi lama
                    if st.get(key):
                        st[key] = [fn(a) for a in st[key] if a]
                for t in st.get("trans_steps", []):
                    step(t)

    def export_config(self):
        if self.worker is not None:
            messagebox.showinfo(APP_NAME, "Stop the macro first.")
            return
        self.snapshot_flow()
        path = filedialog.asksaveasfilename(
            parent=self.root, title="Save config (all flows + images)", defaultextension=".zip",
            initialfile=f"MacroImage_config_{time.strftime('%Y%m%d_%H%M')}.zip",
            filetypes=[("MacroImage config", "*.zip")])
        if not path:
            return
        flows = json.loads(json.dumps(self.flows))
        files, used, missing = {}, set(), []

        def arc(p):
            ap = os.path.abspath(p)
            key = os.path.normcase(ap)
            if key in files:
                return files[key][1]
            if not os.path.isfile(ap):
                missing.append(p)
                return self._rel(p).replace("\\", "/")
            try:
                rel = os.path.relpath(ap, APP_DIR)
            except ValueError:
                rel = ".."
            if rel.startswith(".."):  # gambar di luar folder aplikasi
                rel = "templates/_imported/" + os.path.basename(ap)
            rel = rel.replace("\\", "/")
            base, ext = os.path.splitext(rel)
            k = 1
            while rel.lower() in used:
                rel = f"{base}_{k}{ext}"
                k += 1
            used.add(rel.lower())
            files[key] = (ap, rel)
            return rel

        self._map_flow_paths(flows, arc)
        data = {"format": "MacroImage", "version": 1, "current_flow": self.current_flow, "flows": flows}
        tmp = path + ".tmp"
        try:
            with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
                z.writestr(self.EXPORT_JSON, json.dumps(data, indent=2, ensure_ascii=False))
                for ap, rel in files.values():
                    z.write(ap, rel)
            os.replace(tmp, path)
        except Exception as e:
            try:
                os.remove(tmp)
            except OSError:
                pass
            messagebox.showerror(APP_NAME, f"Could not save the config:\n{e}")
            return
        self.log(f"💾 Config saved: {len(flows)} flows, {len(files)} images -> {path}")
        msg = f"Saved {len(flows)} flows and {len(files)} images to:\n{path}"
        if missing:
            msg += f"\n\n⚠ {len(missing)} image files were missing and are not included:\n" + \
                   "\n".join(os.path.basename(m) for m in missing[:8])
        messagebox.showinfo(APP_NAME, msg)

    def import_config(self):
        if self.worker is not None:
            messagebox.showinfo(APP_NAME, "Stop the macro first.")
            return
        path = filedialog.askopenfilename(
            parent=self.root, title="Load config",
            filetypes=[("MacroImage config", "*.zip *.json"), ("All files", "*.*")])
        if not path:
            return
        z = None
        try:
            if zipfile.is_zipfile(path):
                z = zipfile.ZipFile(path)
                names = {n.replace("\\", "/"): n for n in z.namelist()}
                jname = next((names[n] for n in (self.EXPORT_JSON, "config.json") if n in names), None)
                if not jname:
                    raise ValueError("this zip file has no MacroImage config inside")
                data = json.loads(z.read(jname).decode("utf-8"))
            else:
                names = {}
                with open(path, encoding="utf-8") as f:
                    data = json.load(f)
            flows = data.get("flows")
            if not isinstance(flows, dict) or not flows or not all(isinstance(v, dict) for v in flows.values()):
                raise ValueError("no flows found in this file")
        except Exception as e:
            if z:
                z.close()
            messagebox.showerror(APP_NAME, f"Could not load the config:\n{e}")
            return

        ans = messagebox.askyesnocancel(
            APP_NAME, f"This file has {len(flows)} flows:\n" + ", ".join(list(flows)[:12]) +
            ("…" if len(flows) > 12 else "") +
            "\n\nYes  =  REPLACE all current flows\nNo  =  ADD them next to the current flows\nCancel  =  do nothing")
        if ans is None:
            if z:
                z.close()
            return
        replace = bool(ans)

        # cadangan config sekarang sebelum diubah
        if os.path.exists(CONFIG_PATH):
            self.save_config()
            shutil.copy2(CONFIG_PATH, os.path.join(APP_DIR, f"config_backup_before_load_{time.strftime('%Y%m%d_%H%M%S')}.json"))

        src_dir = os.path.dirname(os.path.abspath(path))
        done, n_img, missing = {}, [0], []

        def place(p):
            """Path gambar di file config -> path gambar di komputer ini (gambar dari zip disalin ke folder app)."""
            if p in done:
                return done[p]
            rel = p.replace("\\", "/").lstrip("/")
            parts = [s for s in rel.split("/") if s not in ("", ".")]
            out = None
            if z is not None and rel in names and ".." not in parts and ":" not in rel:
                blob = z.read(names[rel])
                target = os.path.join(APP_DIR, *parts)
                base, ext = os.path.splitext(target)
                k = 1
                while os.path.exists(target):
                    with open(target, "rb") as f:
                        if f.read() == blob:
                            break  # gambar yang sama sudah ada
                    target = f"{base}_imp{k}{ext}"
                    k += 1
                else:
                    os.makedirs(os.path.dirname(target), exist_ok=True)
                    with open(target, "wb") as f:
                        f.write(blob)
                n_img[0] += 1
                out = target
            elif os.path.isabs(p):
                out = p
            else:
                for cand in (os.path.join(src_dir, *parts), os.path.join(APP_DIR, *parts)):
                    if os.path.isfile(cand):
                        out = cand
                        break
                out = out or os.path.join(APP_DIR, *parts)
            if not os.path.isfile(out):
                missing.append(p)
            done[p] = out
            return out

        try:
            self._map_flow_paths(flows, place)
        except Exception as e:
            messagebox.showerror(APP_NAME, f"Could not copy the images:\n{e}")
            return
        finally:
            if z:
                z.close()
        self._normalize_flows(flows)

        if replace:
            self.flows = flows
            current = data.get("current_flow") if data.get("current_flow") in flows else next(iter(flows))
        else:
            self.snapshot_flow()
            rename = {}
            for name in flows:
                new, k = name, 1
                while new in self.flows or new in rename.values():
                    new = f"{name} (imported{'' if k == 1 else ' ' + str(k)})"
                    k += 1
                rename[name] = new
            for name, fl in flows.items():
                for st in fl.get("stages", []):
                    st["flow"] = rename.get(st.get("flow"), st.get("flow"))
                self.flows[rename[name]] = fl
            current = self.current_flow
        self.apply_flow(current)
        self.save_config()
        self.log(f"📂 Config loaded from {path}: {len(flows)} flows, {n_img[0]} images "
                 f"({'replaced' if replace else 'added'})")
        msg = f"Loaded {len(flows)} flows and {n_img[0]} images."
        if missing:
            msg += f"\n\n⚠ {len(missing)} images could not be found:\n" + \
                   "\n".join(os.path.basename(m) for m in missing[:8])
        messagebox.showinfo(APP_NAME, msg)

    # ---------------- auto update ----------------
    def check_update(self, manual=False, parent=None):
        src = (self.app_cfg.get("update_source") or "").strip()
        if not src:
            if manual:
                messagebox.showinfo(APP_NAME, "Set the update source first (a folder or URL that holds "
                                              "version.json + MacroImage.exe).", parent=parent or self.root)
            return
        if not manual and not self.app_cfg.get("auto_update", True):
            return

        def work():
            try:
                res = ("ok", read_update_manifest(src))
            except Exception as e:
                res = ("err", e)
            try:
                self.root.after(0, lambda: self._update_result(res, manual, parent))
            except Exception:
                pass
        threading.Thread(target=work, daemon=True).start()

    def _update_result(self, res, manual, parent):
        par = parent if (parent is not None and parent.winfo_exists()) else self.root
        kind, val = res
        if kind == "err":
            self.log(f"🔄 Update check failed: {val}")
            if manual:
                messagebox.showerror(APP_NAME, f"Could not check for updates:\n{val}", parent=par)
            return
        new = str(val.get("version"))
        if version_tuple(new) <= version_tuple(APP_VERSION):
            self.log(f"🔄 Up to date (v{APP_VERSION})")
            if manual:
                messagebox.showinfo(APP_NAME, f"You have the latest version ({APP_VERSION}).", parent=par)
            return
        self.log(f"🔄 New version available: v{new} (this is v{APP_VERSION})")
        if self.worker is not None:
            return  # jangan ganggu macro yang sedang jalan; dicek lagi saat app dibuka
        notes = str(val.get("notes") or "").strip()
        if not messagebox.askyesno(APP_NAME, f"Version {new} is available (you have {APP_VERSION})."
                                   + (f"\n\nWhat's new:\n{notes[:600]}" if notes else "")
                                   + "\n\nUpdate now? The app will restart. Your flows and images are kept.",
                                   parent=par):
            return
        self.install_update(val, par)

    def install_update(self, manifest, parent=None):
        import subprocess
        par = parent or self.root
        if not getattr(sys, "frozen", False):
            messagebox.showinfo(APP_NAME, "Running from source (.py): replace macro_image.py by hand.", parent=par)
            return
        if getattr(self, "_updating", False):
            return
        self._updating = True
        exe = os.path.abspath(sys.executable)
        new = os.path.join(os.path.dirname(exe), "MacroImage_update.exe")
        prog = {"got": 0}
        self.btn_start.configure(state="disabled")
        self.log(f"🔄 Downloading v{manifest.get('version')}…")

        def work():  # unduh di thread terpisah supaya jendela tidak "Not Responding"
            try:
                fetch_update_file(manifest, new, prog)
                res = None
            except Exception as e:
                res = e
            self.root.after(0, lambda: finish(res))

        def tick():
            if not getattr(self, "_updating", False):
                return
            mb = prog["got"] / 1048576
            tot = prog.get("total") or 0
            pct = f" {prog['got'] * 100 // tot}%" if tot else ""
            self.status.configure(text=f"🔄 Downloading update…{pct}  ({mb:.0f} MB)", text_color="#C4B5FD")
            self.root.after(300, tick)

        def finish(err):
            self._updating = False
            self.btn_start.configure(state="normal")
            if err is not None:
                self.log(f"🔄 Update failed: {err}")
                self.status.configure(text="Ready  ·  F7 start  ·  F8 stop", text_color=MUTED)
                messagebox.showerror(APP_NAME, f"Update failed:\n{err}", parent=self.root)
                return
            self._finish_update(manifest, exe, new)

        threading.Thread(target=work, daemon=True).start()
        tick()

    def _finish_update(self, manifest, exe, new):
        import subprocess
        bat = os.path.join(os.path.dirname(exe), "_macroimage_update.cmd")
        write_update_script(bat, exe, new, os.getpid())
        self.log(f"🔄 Installing v{manifest.get('version')} — restarting…")
        subprocess.Popen(["cmd", "/c", bat], cwd=os.path.dirname(exe),
                         creationflags=0x08000000 | 0x00000200)  # CREATE_NO_WINDOW | NEW_PROCESS_GROUP
        self.on_close()

    def on_close(self):
        if self.worker:
            self.worker.stop()
        try:
            self.save_config()
        finally:
            self.root.destroy()


def main():
    ctk.set_appearance_mode("dark")
    root = ctk.CTk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
