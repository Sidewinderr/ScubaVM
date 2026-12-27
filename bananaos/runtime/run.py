#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""ScubaVM BananaOS launcher & ScubaSaturn-sibling dual-screen library.

Layout:
  /data/banana/scubavm/{current,previous,runtime/<ver>,userdata/{config,saves,boxart,logs}}
Games: /data/roms/scummvm/ (auto-detected subdirectories)
"""
import ctypes as c
import datetime
import fcntl
import functools
import gzip
import json
import os
import re
import select
import struct
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path
import boxart

HERE = Path(__file__).resolve().parent
ROOT = Path(os.environ.get("SCUBAVM_ROOT", "/data/banana/scubavm"))
USER = ROOT / "userdata"
ROMS = Path("/data/roms/scummvm")
FONT_PATH = b"/usr/share/banana/banana/fonts/Inter-Regular.ttf"


def log_line(path: Path, text: str) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(text + "\n")
    except OSError:
        pass


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def save_json(path: Path, obj) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(obj, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def detect_theme() -> str:
    try:
        txt = Path("/data/banana/settings.conf").read_text(errors="replace")
        for line in txt.splitlines():
            s = line.replace(" ", "")
            if s.startswith("theme=light"):
                return "light"
            if s.startswith("theme=dark"):
                return "dark"
    except OSError:
        pass
    return "dark"


# BananaOS's named accents (Settings > Look & sound). Yellow, its default, is left out: that is ScubaVM's own.
BANANA_ACCENTS = {
    "orange": (240, 131, 44), "blue": (74, 159, 224), "red": (232, 87, 77),
    "green": (86, 191, 107), "purple": (160, 122, 230), "pink": (236, 111, 168),
}


def parse_color(value):
    """#rgb, #rrggbb or #rrggbbaa as (r, g, b), else None."""
    if not isinstance(value, str) or not re.fullmatch(r"#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})", value):
        return None
    h = value[1:] if len(value) > 4 else "".join(ch * 2 for ch in value[1:])
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


def contrast(a, b) -> float:
    def lum(rgb):
        r, g, b = ((v / 3294.6 if v <= 10 else ((v / 255 + 0.055) / 1.055) ** 2.4) for v in rgb)
        return 0.2126 * r + 0.7152 * g + 0.0722 * b + 0.05
    x, y = lum(a), lum(b)
    return max(x, y) / min(x, y)


def load_banana_theme(value: str) -> dict:
    """The BananaOS theme file for "user:<name>" or "file:<path>"; {} for a built-in one."""
    if value.startswith("file:"):
        paths = [Path(value[5:])]
    elif value.startswith("user:"):
        paths = [Path(d) / f"{value[5:]}.json" for d in ("/data/banana/themes", "/usr/share/banana/themes")]
    else:
        return {}
    for path in paths:
        try:
            txt = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        # these files may have comments and trailing commas
        txt = re.sub(r'("(?:\\.|[^"\\])*")|//[^\n]*|/\*.*?\*/', lambda m: m[1] or "", txt, flags=re.S)
        try:
            theme = json.loads(re.sub(r",(\s*[}\]])", r"\1", txt))
        except ValueError:
            return {}
        return theme if isinstance(theme, dict) else {}
    return {}


@functools.lru_cache(maxsize=1)
def detect_accent():
    """BananaOS's accent and the text colour on it, or None to keep ScubaVM's yellow."""
    conf = {}
    try:
        for line in Path("/data/banana/settings.conf").read_text(errors="replace").splitlines():
            key, eq, value = line.partition("=")
            if eq:
                conf[key.strip()] = value.strip()
    except OSError:
        return None
    name = conf.get("accent", "")
    theme = load_banana_theme(conf.get("theme", ""))
    own, shades = theme.get("accent"), theme.get("accents")
    # the order BananaOS uses: the theme's shade of the picked accent, the theme's accent, the picked accent
    accent = parse_color(shades.get(name)) if isinstance(shades, dict) else None
    if not accent:
        accent = parse_color(own.get("base") if isinstance(own, dict) else own)
    if not accent:
        accent = BANANA_ACCENTS.get(own if isinstance(own, str) and own else name)
    if not accent:
        return None
    dark, light = (23, 22, 28), (255, 255, 255)
    mode = conf.get("accent_text")
    if mode not in ("dark", "light"):
        mode = "dark" if contrast(accent, dark) >= contrast(accent, light) else "light"
    return accent, dark if mode == "dark" else light


def find_latest_save_slot(game_name: str, game_path: str = "") -> int:
    sdir = USER / "saves"
    if not sdir.is_dir():
        return -1
    norm_name = re.sub(r"[^a-z0-9]", "", game_name.lower())
    norm_path = re.sub(r"[^a-z0-9]", "", game_path.lower())
    best_t, best_slot = 0.0, -1
    for f in sdir.iterdir():
        if not f.is_file():
            continue
        low = f.name.lower()
        m = re.match(r"^(.+?)\.s(\d+)$", low)
        if not m:
            continue
        stem, slot_str = m.group(1), m.group(2)
        norm_stem = re.sub(r"[^a-z0-9]", "", stem)
        if len(norm_stem) < 3:
            continue
        # Match ScummVM target IDs (e.g. "atlantis", "monkey") against game name or resolved path
        if norm_stem in norm_name or norm_stem in norm_path:
            try:
                mt = f.stat().st_mtime
                if mt > best_t:
                    best_t = mt
                    best_slot = int(slot_str)
            except OSError:
                pass
    return best_slot


def extract_save_thumb_bmp(save_path: Path) -> tuple:
    """Parse ScummVM SCVM gzip container; return (date_str, bmp_path_or_None)."""
    tdir = USER / "cache" / "thumbs"
    date_str = ""
    bmp_path = tdir / f"{save_path.name}.bmp"
    try:
        raw = save_path.read_bytes()
        data = gzip.decompress(raw) if raw[:2] == b"\x1f\x8b" else raw
        if data[:4] != b"SCVM":
            return ("", None)
        d_raw = data[12:44].split(b"\x00", 1)[0]
        date_str = d_raw.decode("ascii", errors="replace").strip()
        if bmp_path.is_file() and bmp_path.stat().st_mtime >= save_path.stat().st_mtime:
            return (date_str, bmp_path)
        pos = data.find(b"THMB")
        if pos < 0 or pos + 22 > len(data):
            return (date_str, None)
        _magic, _sz = struct.unpack_from(">4sI", data, pos)
        _ver, w, h = struct.unpack_from("<HHB", data, pos + 8)
        pix_off = pos + 22
        if w <= 0 or h <= 0 or w > 640 or h > 480 or pix_off + w * h * 2 > len(data):
            return (date_str, None)
        # Convert big-endian/host RGB565 pixels to bottom-up 24-bit BMP
        row_pad = (4 - (w * 3) % 4) % 4
        img_sz = (w * 3 + row_pad) * h
        hdr = struct.pack("<2sIHHI", b"BM", 54 + img_sz, 0, 0, 54)
        dib = struct.pack("<IIIHHIIIIII", 40, w, h, 1, 24, 0, img_sz, 2835, 2835, 0, 0)
        rows = bytearray()
        for y in range(h - 1, -1, -1):
            base = pix_off + y * w * 2
            for x in range(w):
                p = (data[base + x * 2] << 8) | data[base + x * 2 + 1]
                r = ((p >> 11) & 0x1F) * 255 // 31
                g = ((p >> 5) & 0x3F) * 255 // 63
                b = (p & 0x1F) * 255 // 31
                rows.extend((b, g, r))
            if row_pad:
                rows.extend(b"\x00" * row_pad)
        tdir.mkdir(parents=True, exist_ok=True)
        bmp_path.write_bytes(hdr + dib + rows)
        return (date_str, bmp_path)
    except Exception:
        return (date_str, None)


def list_save_slots(game_name: str, game_path: str = "") -> list:
    sdir = USER / "saves"
    if not sdir.is_dir():
        return []
    norm_name = re.sub(r"[^a-z0-9]", "", game_name.lower())
    norm_path = re.sub(r"[^a-z0-9]", "", game_path.lower())
    out = []
    for f in sdir.iterdir():
        if not f.is_file():
            continue
        low = f.name.lower()
        m = re.match(r"^(.+?)\.s(\d+)$", low)
        if not m:
            continue
        stem, slot_str = m.group(1), m.group(2)
        norm_stem = re.sub(r"[^a-z0-9]", "", stem)
        if len(norm_stem) < 3:
            continue
        if norm_stem in norm_name or norm_stem in norm_path:
            try:
                mt = f.stat().st_mtime
                dstr, bmp = extract_save_thumb_bmp(f)
                out.append({"slot": int(slot_str), "date": dstr or datetime.datetime.fromtimestamp(mt).strftime("%Y-%m-%d %H:%M"), "thumb": bmp, "file": f, "mtime": mt})
            except OSError:
                pass
    out.sort(key=lambda x: -x["mtime"])
    return out


def list_screenshots() -> list:
    sdir = USER / "screenshots"
    if not sdir.is_dir():
        return []
    exts = {".png", ".bmp", ".jpg", ".jpeg"}
    files = [f for f in sdir.iterdir() if f.is_file() and f.suffix.lower() in exts]
    files.sort(key=lambda f: -f.stat().st_mtime)
    return files


def export_diagnostics_zip() -> str:
    ddir = USER / "diagnostics"
    ddir.mkdir(parents=True, exist_ok=True)
    ts = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    out = ddir / f"scubavm-diag-{ts}.zip"
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        for rel in (HERE / "VERSION", USER / "config" / "scummvm.ini", USER / "config" / "scubavm.json"):
            if rel.is_file():
                zf.write(rel, rel.name)
        ldir = USER / "logs"
        if ldir.is_dir():
            for lf in sorted(ldir.iterdir(), key=lambda p: -p.stat().st_mtime)[:3]:
                if lf.is_file():
                    zf.write(lf, f"logs/{lf.name}")
        info = [
            f"Timestamp: {ts}",
            f"Games dir exists: {ROMS.is_dir()}",
            f"Games found: {len(scan_games())}",
            f"MT-32 ROMs: {'Found' if has_mt32_roms() else 'Not found'}",
            f"Kernel: {os.uname().release if hasattr(os, 'uname') else 'unknown'}",
        ]
        zf.writestr("system_info.txt", "\n".join(info) + "\n")
    return f"Diagnostics saved -> {out.name}"


def restore_latest_saves_zip() -> str:
    bdir = USER / "backups"
    sdir = USER / "saves"
    if not bdir.is_dir():
        return "No backup ZIP found"
    zips = sorted([p for p in bdir.glob("saves-*.zip") if p.is_file()], key=lambda p: -p.stat().st_mtime)
    if not zips:
        return "No backup ZIP found"
    src = zips[0]
    sdir.mkdir(parents=True, exist_ok=True)
    n = 0
    with zipfile.ZipFile(src, "r") as zf:
        for info in zf.infolist():
            name = Path(info.filename).name
            if not name or name.startswith("."):
                continue
            dst = sdir / name
            tmp = sdir / (name + ".tmp")
            tmp.write_bytes(zf.read(info.filename))
            os.replace(tmp, dst)
            n += 1
    return f"Restored {n} saves <- {src.name}"


def backup_saves_zip() -> str:
    sdir = USER / "saves"
    bdir = USER / "backups"
    bdir.mkdir(parents=True, exist_ok=True)
    ts = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    out = bdir / f"saves-{ts}.zip"
    files = [f for f in sdir.iterdir() if f.is_file()] if sdir.is_dir() else []
    if not files:
        return "No saves to back up"
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        for f in files:
            zf.write(f, f.name)
    return f"Backed up {len(files)} saves -> {out.name}"


def has_mt32_roms() -> bool:
    for root in (Path("/data/bios"), ROMS):
        if not root.is_dir():
            continue
        for p in root.rglob("MT32_CONTROL.ROM"):
            if p.is_file():
                return True
    return False


def update_scummvm_ini(settings: dict) -> None:
    ini = USER / "config" / "scummvm.ini"
    ini.parent.mkdir(parents=True, exist_ok=True)
    txt = ini.read_text(encoding="utf-8", errors="replace") if ini.is_file() else "[scummvm]\n"
    vals = {
        "music_volume": str(int(settings.get("music_vol", 192))),
        "sfx_volume": str(int(settings.get("sfx_vol", 192))),
        "speech_volume": str(int(settings.get("speech_vol", 192))),
        "autosave_period": str(int(settings.get("autosave_period", 300))),
        "talkspeed": str(int(settings.get("talkspeed", 60))),
    }
    if "[scummvm]" not in txt:
        txt = "[scummvm]\n" + txt
    lines = txt.splitlines()
    out, in_sec, seen = [], False, set()
    for ln in lines:
        s = ln.strip()
        if s.startswith("[") and s.endswith("]"):
            if in_sec:
                for k, v in vals.items():
                    if k not in seen:
                        out.append(f"{k}={v}")
            in_sec = (s.lower() == "[scummvm]")
            out.append(ln)
            continue
        if in_sec and "=" in s:
            k = s.split("=", 1)[0].strip().lower()
            if k in vals:
                out.append(f"{k}={vals[k]}")
                seen.add(k)
                continue
        out.append(ln)
    if in_sec:
        for k, v in vals.items():
            if k not in seen:
                out.append(f"{k}={v}")
    ini.write_text("\n".join(out) + "\n", encoding="utf-8")


def show_error_screen(code: int, log_path: Path) -> None:
    try:
        tail = log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-6:]
    except OSError:
        tail = ["Could not read log file."]
    try:
        os.environ["SDL_VIDEODRIVER"] = "dummy"
        os.environ["SDL_BANANA_PANELS"] = "side"
        sdl = c.CDLL("libSDL2-2.0.so.0")
        ttf = c.CDLL("libSDL2_ttf-2.0.so.0")
        P, I = c.c_void_p, c.c_int

        class Color(c.Structure):
            _fields_ = [("r", c.c_uint8), ("g", c.c_uint8), ("b", c.c_uint8), ("a", c.c_uint8)]

        class Rect(c.Structure):
            _fields_ = [("x", I), ("y", I), ("w", I), ("h", I)]

        sdl.SDL_Init(0x20)
        ttf.TTF_Init()
        win = sdl.SDL_CreateWindow(b"ScubaVM Error", 0, 0, 1280, 480, 1)
        r = sdl.SDL_CreateRenderer(win, -1, 1) or sdl.SDL_CreateRenderer(win, -1, 0)
        ttf.TTF_OpenFont.restype = P
        font = ttf.TTF_OpenFont(FONT_PATH, 18)
        ttf.TTF_RenderUTF8_Blended.restype = P
        ttf.TTF_RenderUTF8_Blended.argtypes = [P, c.c_char_p, Color]
        sdl.SDL_CreateTextureFromSurface.restype = P
        sdl.SDL_SetRenderDrawColor(r, 24, 18, 22, 255)
        sdl.SDL_RenderClear(r)
        y = 80
        lines = [f"ScubaVM exited with code {code}", f"Log: {log_path}", ""] + [l[:70] for l in tail]
        for ln in lines:
            if not font or not ln:
                y += 28
                continue
            s = ttf.TTF_RenderUTF8_Blended(font, ln.encode("utf-8"), Color(244, 240, 231, 255))
            if s:
                t = sdl.SDL_CreateTextureFromSurface(r, s)
                sdl.SDL_FreeSurface(s)
                tw, th = I(), I()
                sdl.SDL_QueryTexture(t, None, None, c.byref(tw), c.byref(th))
                sdl.SDL_RenderCopy(r, t, None, c.byref(Rect(40, y, tw.value, th.value)))
                sdl.SDL_DestroyTexture(t)
            y += 30
        sdl.SDL_RenderPresent(r)
        time.sleep(3.0)
        ttf.TTF_Quit()
        sdl.SDL_Quit()
    except Exception:
        pass


def resolve_game_dir(folder: str) -> str:
    """Descend into nested subfolders if the top folder has no direct game data."""
    root = Path(folder)
    game_exts = {".000", ".001", ".lec", ".la0", ".sm0", ".sou", ".bun", ".sky", ".vga", ".dsk", ".lfl"}
    def has_data(d: Path) -> bool:
        try:
            for f in d.iterdir():
                if f.is_file() and not f.name.startswith(".") and f.suffix.lower() in game_exts:
                    return True
        except OSError:
            pass
        return False
    if has_data(root):
        return str(root)
    # BFS up to depth 3 (skips "scummvm" binary folders)
    queue = [(root, 0)]
    while queue:
        cur, depth = queue.pop(0)
        if depth >= 3:
            continue
        try:
            for sub in sorted(cur.iterdir()):
                if not sub.is_dir() or sub.name.startswith(".") or sub.name.lower() == "scummvm":
                    continue
                if has_data(sub):
                    return str(sub)
                queue.append((sub, depth + 1))
        except OSError:
            pass
    return str(root)


def scan_games() -> list:
    if not ROMS.is_dir():
        return []
    games = []
    for p in sorted(ROMS.iterdir()):
        if not p.is_dir() or p.name.startswith(".") or p.name.startswith("._"):
            continue
        games.append({
            "name": p.name,
            "path": resolve_game_dir(str(p)),
        })
    return games


class BacklightGuard:
    def __init__(self) -> None:
        self.saved = {}
        base = Path("/sys/class/backlight")
        for name in ("backlight0", "backlight1"):
            p = base / name / "brightness"
            try:
                self.saved[p] = p.read_text().strip()
            except OSError:
                pass

    def restore(self) -> None:
        for p, v in self.saved.items():
            try:
                p.write_text(v)
            except OSError:
                pass


class DualLibrary:
    """ScubaSaturn-sibling dual-screen ScummVM library with touch, D-pad & analog."""
    def __init__(self, games: list, state: dict, settings: dict) -> None:
        self.games = games
        self.state = state
        self.settings = settings
        self.tab = 0       # 0=All, 1=Recent, 2=Favorites
        self.view = 0 if state.get("tutorial_done") else 3  # 0=Library, 1=Settings, 2=SysInfo, 3=Tutorial, 4=CtrlTest, 5=Saves, 6=Gallery, 7=Search
        self.sel = 0
        self.page = 0
        self.set_sel = 0
        self.set_page = 0
        self.tabs = ["All", "Recent", "Favorites"]
        self.running = True
        self.chosen = None
        self.continue_slot = -1
        self.cover_cache = {}
        self.thumb_cache = {}
        self.cover_dirty = False
        self.update_status = ""
        self.update_busy = False
        self.search_query = ""
        self.save_sel = 0
        self.shot_sel = 0
        self.shot_list = []
        self.held_keys = set()
        self.last_btn_code = -1
        self.ax_x = 0.0
        self.ax_y = 0.0
        self.app_version = "0.1.0"
        try:
            self.app_version = (HERE / "VERSION").read_text().strip() or "0.1.0"
        except OSError:
            pass

        os.environ["SDL_VIDEODRIVER"] = "dummy"
        os.environ["SDL_BANANA_PANELS"] = "side"
        os.environ["SDL_BANANA_TOP"] = os.environ.get("BANANA_TOP", "DSI-2")

        self.sdl = c.CDLL("libSDL2-2.0.so.0")
        self.ttf = c.CDLL("libSDL2_ttf-2.0.so.0")
        try:
            self.img = c.CDLL("libSDL2_image-2.0.so.0")
            self.img_load_tex = self.img.IMG_LoadTexture
            self.img_load_tex.restype = c.c_void_p
            self.img_load_tex.argtypes = [c.c_void_p, c.c_char_p]
        except OSError:
            self.img = None
            self.img_load_tex = None

        P, I = c.c_void_p, c.c_int

        def api(lib, name, res, *args):
            f = getattr(lib, name)
            f.restype = res
            f.argtypes = list(args)
            return f

        class Color(c.Structure):
            _fields_ = [("r", c.c_uint8), ("g", c.c_uint8), ("b", c.c_uint8), ("a", c.c_uint8)]

        class Rect(c.Structure):
            _fields_ = [("x", I), ("y", I), ("w", I), ("h", I)]

        class DisplayMode(c.Structure):
            _fields_ = [("format", c.c_uint32), ("w", I), ("h", I), ("rate", I), ("data", P)]

        self.C, self.R = Color, Rect
        self.color = api(self.sdl, "SDL_SetRenderDrawColor", I, P, c.c_uint8, c.c_uint8, c.c_uint8, c.c_uint8)
        self.clear = api(self.sdl, "SDL_RenderClear", I, P)
        self.present = api(self.sdl, "SDL_RenderPresent", None, P)
        self.fill = api(self.sdl, "SDL_RenderFillRect", I, P, c.POINTER(Rect))
        self.outline = api(self.sdl, "SDL_RenderDrawRect", I, P, c.POINTER(Rect))
        self.poll_ev = api(self.sdl, "SDL_PollEvent", I, P)
        self.render_text = api(self.ttf, "TTF_RenderUTF8_Blended", P, P, c.c_char_p, Color)
        self.tex_from_surf = api(self.sdl, "SDL_CreateTextureFromSurface", P, P, P)
        self.free_surf = api(self.sdl, "SDL_FreeSurface", None, P)
        self.dtex = api(self.sdl, "SDL_DestroyTexture", None, P)
        self.qtex = api(self.sdl, "SDL_QueryTexture", I, P, P, P, c.POINTER(I), c.POINTER(I))
        self.rcopy = api(self.sdl, "SDL_RenderCopy", I, P, P, P, c.POINTER(Rect))
        self.quit_sdl = api(self.sdl, "SDL_Quit", None)
        self.quit_ttf = api(self.ttf, "TTF_Quit", None)

        api(self.sdl, "SDL_Init", I, c.c_uint32)(0x20)
        api(self.ttf, "TTF_Init", I)()
        mode = DisplayMode()
        api(self.sdl, "SDL_GetDesktopDisplayMode", I, I, c.POINTER(DisplayMode))(0, c.byref(mode))
        win_w = mode.w if mode.w > 0 else 1280
        win_h = mode.h if mode.h > 0 else 480
        win = api(self.sdl, "SDL_CreateWindow", P, c.c_char_p, I, I, I, I, c.c_uint32)(
            b"ScubaVM Library", 0, 0, win_w, win_h, 1
        )
        mk = api(self.sdl, "SDL_CreateRenderer", P, P, I, c.c_uint32)
        self.r = mk(win, -1, 1) or mk(win, -1, 0)
        # Logical 1280x480 scales 1:1 on RG DS (640x480x2) and 1.6x cleanly on RG DS Plus (1024x768x2)
        api(self.sdl, "SDL_RenderSetLogicalSize", I, P, I, I)(self.r, 1280, 480)
        self.w = 1280
        self.h = 480
        self.pw = 640
        open_font = api(self.ttf, "TTF_OpenFont", P, c.c_char_p, I)
        f_bold = b"/usr/share/banana/banana/fonts/Inter-SemiBold.ttf"
        f_med_p = b"/usr/share/banana/banana/fonts/Inter-Medium.ttf"
        self.f_title = open_font(f_bold, 20) or open_font(FONT_PATH, 20)
        self.f_med = open_font(f_med_p, 16) or open_font(FONT_PATH, 16)
        self.f_sm = open_font(FONT_PATH, 13)
        self.ttf_size = api(self.ttf, "TTF_SizeUTF8", I, P, c.c_char_p, c.POINTER(I), c.POINTER(I))

        self.ev_fd = None
        self.ax_min, self.ax_max = -32768, 32767
        self.ay_min, self.ay_max = -32768, 32767
        self.stick_u = self.stick_d = self.stick_l = self.stick_r = False
        for p in sorted(Path("/sys/class/input").glob("event*/device/phys")):
            try:
                if "rocknix-singleadc-joypad" in p.read_text():
                    ev_name = p.parent.parent.name
                    fd = os.open(f"/dev/input/{ev_name}", os.O_RDONLY | os.O_NONBLOCK)
                    buf = bytearray(24)
                    try:
                        fcntl.ioctl(fd, (2 << 30) | (24 << 16) | (ord("E") << 8) | 0x40, buf)
                        _v, mn, mx = struct.unpack_from("iii", buf, 0)
                        if mx > mn:
                            self.ax_min, self.ax_max = mn, mx
                        fcntl.ioctl(fd, (2 << 30) | (24 << 16) | (ord("E") << 8) | 0x41, buf)
                        _v, mn, mx = struct.unpack_from("iii", buf, 0)
                        if mx > mn:
                            self.ay_min, self.ay_max = mn, mx
                    except OSError:
                        pass
                    self.ev_fd = fd
                    break
            except OSError:
                pass

        # Read-only evdev bottom touchscreen for direct library touch
        self.ts_fd = None
        self.ts_min_x, self.ts_max_x = 0, 640
        self.ts_min_y, self.ts_max_y = 0, 480
        self.ts_x, self.ts_y = 320, 240
        self.ts_down = False
        self.ts_prev_down = False
        touch_bus = os.environ.get("BANANA_TOUCH", "fe5e0000.i2c")
        for p in sorted(Path("/sys/class/input").glob("event*/device")):
            try:
                if touch_bus not in os.path.realpath(str(p)):
                    continue
                ev_name = p.parent.name
                fd = os.open(f"/dev/input/{ev_name}", os.O_RDONLY | os.O_NONBLOCK)
                buf = bytearray(24)
                try:
                    fcntl.ioctl(fd, (2 << 30) | (24 << 16) | (ord("E") << 8) | (0x40 + 0x35), buf)
                    _v, mn, mx = struct.unpack_from("iii", buf, 0)
                    if mx > mn:
                        self.ts_min_x, self.ts_max_x = mn, mx
                    fcntl.ioctl(fd, (2 << 30) | (24 << 16) | (ord("E") << 8) | (0x40 + 0x36), buf)
                    _v, mn, mx = struct.unpack_from("iii", buf, 0)
                    if mx > mn:
                        self.ts_min_y, self.ts_max_y = mn, mx
                except OSError:
                    pass
                self.ts_fd = fd
                break
            except OSError:
                pass

        # Read-only evdev top touchscreen for direct 4x2 grid taps (RG DS only)
        self.top_fd = None
        self.top_min_x, self.top_max_x = 0, 640
        self.top_min_y, self.top_max_y = 0, 480
        self.top_x, self.top_y = 320, 240
        self.top_down = False
        self.top_prev_down = False
        top_bus = os.environ.get("BANANA_TOP_TOUCH", "fe5c0000")
        for p in sorted(Path("/sys/class/input").glob("event*/device")):
            try:
                if top_bus not in os.path.realpath(str(p)):
                    continue
                ev_name = p.parent.name
                fd = os.open(f"/dev/input/{ev_name}", os.O_RDONLY | os.O_NONBLOCK)
                buf = bytearray(24)
                try:
                    fcntl.ioctl(fd, (2 << 30) | (24 << 16) | (ord("E") << 8) | (0x40 + 0x35), buf)
                    _v, mn, mx = struct.unpack_from("iii", buf, 0)
                    if mx > mn:
                        self.top_min_x, self.top_max_x = mn, mx
                    fcntl.ioctl(fd, (2 << 30) | (24 << 16) | (ord("E") << 8) | (0x40 + 0x36), buf)
                    _v, mn, mx = struct.unpack_from("iii", buf, 0)
                    if mx > mn:
                        self.top_min_y, self.top_max_y = mn, mx
                except OSError:
                    pass
                self.top_fd = fd
                break
            except OSError:
                pass

        boxart.download_all_missing_async(games, on_done=lambda n: setattr(self, "cover_dirty", n > 0))

    def palette(self):
        th = self.settings.get("theme", "auto")
        if th == "auto":
            th = detect_theme()
        if th == "light":
            pal = {
                "bg": (236, 233, 224), "card": (255, 253, 248), "border": (196, 192, 182),
                "ink": (20, 26, 36), "dim": (98, 106, 118), "accent": (214, 144, 0),
                "accent_ink": (255, 255, 255), "ring": (14, 138, 196),
            }
        else:
            pal = {
                "bg": (11, 22, 34), "card": (19, 34, 52), "border": (38, 66, 94),
                "ink": (244, 246, 248), "dim": (142, 162, 184), "accent": (245, 184, 40),
                "accent_ink": (14, 22, 32), "ring": (56, 189, 248),
            }
        found = detect_accent()
        if found and contrast(found[0], pal["card"]) >= 1.5:  # else a selected card would not stand out
            pal["accent"], pal["accent_ink"] = found
        return pal

    def visible_games(self) -> list:
        favs = set(self.state.get("favorites", []))
        rec = self.state.get("recent", [])
        pt = self.state.get("playtime", {})
        if self.tab == 2:
            lst = [g for g in self.games if g["path"] in favs]
        elif self.tab == 1:
            by_path = {g["path"]: g for g in self.games}
            lst = [by_path[p] for p in rec if p in by_path]
        else:
            lst = list(self.games)
        if self.search_query:
            q = self.search_query.lower()
            lst = [g for g in lst if q in g["name"].lower()]
        so = self.settings.get("sort", "name")
        if so == "playtime" and self.tab != 1:
            lst.sort(key=lambda g: -int(pt.get(g["path"], 0)))
        elif so == "name" and self.tab != 1:
            lst.sort(key=lambda g: g["name"].lower())
        return lst

    def get_cover_tex(self, name: str):
        if self.cover_dirty:
            self.cover_cache.clear()
            self.cover_dirty = False
        if name in self.cover_cache:
            return self.cover_cache[name]
        tex = None
        if self.img_load_tex:
            p = boxart.cover_path(name)
            if p.is_file():
                tex = self.img_load_tex(self.r, str(p).encode("utf-8"))
        self.cover_cache[name] = tex
        return tex

    def get_img_tex(self, path: Path):
        if not path:
            return None
        key = str(path)
        if key in self.thumb_cache:
            return self.thumb_cache[key]
        tex = None
        if path.is_file():
            if path.suffix.lower() == ".bmp":
                try:
                    rw_fn = self.sdl.SDL_RWFromFile
                    rw_fn.restype = c.c_void_p
                    rw_fn.argtypes = [c.c_char_p, c.c_char_p]
                    bmp_fn = self.sdl.SDL_LoadBMP_RW
                    bmp_fn.restype = c.c_void_p
                    bmp_fn.argtypes = [c.c_void_p, c.c_int]
                    rw = rw_fn(str(path).encode("utf-8"), b"rb")
                    surf = bmp_fn(rw, 1) if rw else None
                    if surf:
                        tex = self.tex_from_surf(self.r, surf)
                        self.free_surf(surf)
                except Exception:
                    pass
            elif self.img_load_tex:
                tex = self.img_load_tex(self.r, str(path).encode("utf-8"))
        self.thumb_cache[key] = tex
        return tex

    def text_w(self, font, s: str) -> int:
        if not font or not s:
            return 0
        w, h = c.c_int(0), c.c_int(0)
        try:
            if self.ttf_size(font, s.encode("utf-8"), c.byref(w), c.byref(h)) == 0:
                return w.value
        except Exception:
            pass
        return len(s) * 8

    def fit_text(self, font, s: str, max_w: int) -> str:
        if not s or max_w <= 0 or self.text_w(font, s) <= max_w:
            return s
        cur = s
        while len(cur) > 1 and self.text_w(font, cur + "...") > max_w:
            cur = cur[:-1]
        return cur.rstrip() + "..."

    def wrap_two(self, font, s: str, max_w: int) -> tuple:
        # Strip noisy trailing parenthetical tags on small cards for cleaner titles
        clean = re.sub(r"\s*\([^)]*\)\s*", " ", s).strip() or s
        if self.text_w(font, clean) <= max_w:
            return (clean, "")
        words = clean.split()
        l1 = ""
        idx = 0
        while idx < len(words):
            cand = (l1 + " " + words[idx]).strip()
            if l1 and self.text_w(font, cand) > max_w:
                break
            l1 = cand
            idx += 1
        l2 = " ".join(words[idx:]).strip()
        return (self.fit_text(font, l1, max_w), self.fit_text(font, l2, max_w))

    def draw_text(self, font, s: str, x: int, y: int, rgb, max_w: int = 0) -> None:
        if not font or not s:
            return
        if max_w > 0:
            s = self.fit_text(font, s, max_w)
        surf = self.render_text(font, s.encode("utf-8"), self.C(*rgb, 255))
        if not surf:
            return
        tex = self.tex_from_surf(self.r, surf)
        self.free_surf(surf)
        if not tex:
            return
        tw, th = c.c_int(), c.c_int()
        self.qtex(tex, None, None, c.byref(tw), c.byref(th))
        self.rcopy(self.r, tex, None, c.byref(self.R(x, y, tw.value, th.value)))
        self.dtex(tex)

    def rect(self, x, y, w, h, rgb, fill=True, radius=8):
        self.color(self.r, *rgb, 255)
        if w <= 0 or h <= 0:
            return
        r = min(radius, w // 2, h // 2) if (h >= 16 and w >= 16) else 0
        if r <= 1:
            rc = self.R(x, y, w, h)
            if fill:
                self.fill(self.r, c.byref(rc))
            else:
                self.outline(self.r, c.byref(rc))
            return
        # Precompute symmetric inset per corner row using circle midpoint
        insets = []
        for dy in range(r):
            cy = r - dy - 0.5
            dx = int(round((max(0.0, r * r - cy * cy)) ** 0.5))
            insets.append(max(0, r - dx))
        if fill:
            self.fill(self.r, c.byref(self.R(x, y + r, w, h - 2 * r)))
            for dy, sx in enumerate(insets):
                sw = w - 2 * sx
                if sw > 0:
                    self.fill(self.r, c.byref(self.R(x + sx, y + dy, sw, 1)))
                    self.fill(self.r, c.byref(self.R(x + sx, y + h - 1 - dy, sw, 1)))
        else:
            self.fill(self.r, c.byref(self.R(x + r, y, w - 2 * r, 1)))
            self.fill(self.r, c.byref(self.R(x + r, y + h - 1, w - 2 * r, 1)))
            self.fill(self.r, c.byref(self.R(x, y + r, 1, h - 2 * r)))
            self.fill(self.r, c.byref(self.R(x + w - 1, y + r, 1, h - 2 * r)))
            for dy in range(r):
                s_cur = insets[dy]
                s_prev = r if dy == 0 else insets[dy - 1]
                sx_l = min(s_cur, s_prev)
                seg = max(1, abs(s_prev - s_cur))
                sx_r = w - sx_l - seg
                self.fill(self.r, c.byref(self.R(x + sx_l, y + dy, seg, 1)))
                self.fill(self.r, c.byref(self.R(x + sx_r, y + dy, seg, 1)))
                self.fill(self.r, c.byref(self.R(x + sx_l, y + h - 1 - dy, seg, 1)))
                self.fill(self.r, c.byref(self.R(x + sx_r, y + h - 1 - dy, seg, 1)))

    def settings_rows(self) -> list:
        ap = int(self.settings.get("autosave_period", 300))
        ap_lbl = "Off" if ap <= 0 else f"{ap // 60} min"
        return [
            ("Default Layout", "B (Game Bottom)" if self.settings.get("swap", False) else "A (Game Top)", "swap"),
            ("Theme", self.settings.get("theme", "auto").capitalize(), "theme"),
            ("Graphics Mode", self.settings.get("gfx_mode", "opengl").upper(), "gfx_mode"),
            ("Music Driver", self.settings.get("music_driver", "adlib").upper(), "music_driver"),
            ("Music Volume", f"{int(self.settings.get('music_vol', 192)) * 100 // 256}%", "music_vol"),
            ("SFX Volume", f"{int(self.settings.get('sfx_vol', 192)) * 100 // 256}%", "sfx_vol"),
            ("Speech Volume", f"{int(self.settings.get('speech_vol', 192)) * 100 // 256}%", "speech_vol"),
            ("Autosave Period", ap_lbl, "autosave_period"),
            ("Backup Saves (ZIP)", "Run", "backup_saves"),
            ("Restore Saves (ZIP)", "Latest", "restore_saves"),
            ("Sort Order", self.settings.get("sort", "name").capitalize(), "sort"),
            ("Subtitles", "On" if self.settings.get("subtitles", True) else "Off", "subtitles"),
            ("Subtitle Speed", str(int(self.settings.get("talkspeed", 60))), "talkspeed"),
            ("Aspect Ratio", "On (4:3)" if self.settings.get("aspect", True) else "Stretch", "aspect"),
            ("Filter", "Smooth" if self.settings.get("filtering", False) else "Sharp", "filtering"),
            ("Download Missing Covers", "Run", "dl_covers"),
            ("Controller Test", "Open", "ctrl_test"),
            ("Screenshots", "Open", "gallery"),
            ("First-Run Guide", "Open", "tutorial"),
            ("Export Diagnostics", "ZIP", "diag"),
            ("Check for Updates", "Busy..." if self.update_busy else ("Install!" if self.update_status.startswith("Update available") else (self.update_status[:16] if self.update_status else "GitHub")), "update"),
            ("System Info", "Open", "sys_info"),
            ("Reset to Default", "Run", "reset"),
        ]

    def draw(self) -> None:
        pal = self.palette()
        self.color(self.r, *pal["bg"], 255)
        self.clear(self.r)
        games = self.visible_games()
        if games:
            self.sel = max(0, min(self.sel, len(games) - 1))
            self.page = self.sel // 8
        else:
            self.sel = 0
            self.page = 0

        # === TOP PANEL (x=0): 4x2 game grid ===
        self.rect(12, 10, self.pw - 24, 50, pal["card"])
        self.rect(12, 10, self.pw - 24, 50, pal["border"], fill=False)
        self.rect(20, 18, 54, 34, pal["accent"])
        self.draw_text(self.f_med, "SVM", 28, 24, pal["accent_ink"])
        self.draw_text(self.f_title, "ScubaVM", 84, 19, pal["ink"])
        self.rect(198, 23, 62, 24, pal["bg"])
        self.rect(198, 23, 62, 24, pal["border"], fill=False)
        self.draw_text(self.f_sm, f"v{self.app_version}", 208, 27, pal["ring"])
        self.draw_text(self.f_sm, f"{len(games)} games", self.pw - 108, 27, pal["dim"])

        cols, cw, ch, gx, gy, sx, sy = 4, 142, 168, 12, 12, 16, 72
        favs = set(self.state.get("favorites", []))
        start = self.page * 8
        for i in range(8):
            idx = start + i
            if idx >= len(games):
                break
            g = games[idx]
            col, row = i % cols, i // cols
            cx, cy = sx + col * (cw + gx), sy + row * (ch + gy)
            sel = (idx == self.sel)
            self.rect(cx, cy, cw, ch, pal["card"])
            self.rect(cx, cy, cw, ch, pal["accent"] if sel else pal["border"], fill=False)
            if sel:
                self.rect(cx + 1, cy + 1, cw - 2, ch - 2, pal["accent"], fill=False)
            self.rect(cx + 10, cy + 10, cw - 20, 104, pal["bg"])
            ctex = self.get_cover_tex(g["name"])
            if ctex:
                self.rcopy(self.r, ctex, None, c.byref(self.R(cx + 10, cy + 10, cw - 20, 104)))
            else:
                self.draw_text(self.f_med, "SCUMM", cx + 38, cy + 50, pal["ring"])
            if g["path"] in favs:
                self.draw_text(self.f_sm, "*", cx + cw - 22, cy + 14, pal["accent"])
            l1, l2 = self.wrap_two(self.f_sm, g["name"], cw - 20)
            self.draw_text(self.f_sm, l1, cx + 10, cy + 122, pal["ink"])
            if l2:
                self.draw_text(self.f_sm, l2, cx + 10, cy + 140, pal["ink"])
        if not games:
            self.draw_text(self.f_med, "No games found in /data/roms/scummvm", 120, 220, pal["dim"])
        self.draw_text(self.f_sm, "D-pad / Stick: Select   L1/R1: Tab   Y: Favorite", 16, self.h - 26, pal["dim"])

        # === BOTTOM PANEL (x=self.pw) ===
        ox = self.pw
        if self.view == 1:
            self.draw_settings(ox, pal)
        elif self.view == 2:
            self.draw_sys_info(ox, pal)
        elif self.view == 3:
            self.draw_tutorial(ox, pal)
        elif self.view == 4:
            self.draw_ctrl_test(ox, pal)
        elif self.view == 5:
            self.draw_saves_grid(ox, pal, games)
        elif self.view == 6:
            self.draw_gallery(ox, pal)
        elif self.view == 7:
            self.draw_search(ox, pal)
        else:
            self.draw_details(ox, pal, games, favs)
        self.present(self.r)

    def draw_details(self, ox: int, pal: dict, games: list, favs: set) -> None:
        self.rect(ox + 16, 18, 96, 40, pal["accent"] if self.search_query else pal["card"])
        self.rect(ox + 16, 18, 96, 40, pal["border"], fill=False)
        self.draw_text(self.f_sm, "SEARCH" if not self.search_query else self.search_query[:8], ox + 28, 29, pal["accent_ink"] if self.search_query else pal["ink"])
        tx = ox + 120
        for ti, tname in enumerate(self.tabs):
            tw, bx = 130, tx + ti * 138
            active = (ti == self.tab)
            self.rect(bx, 18, tw, 40, pal["accent"] if active else pal["card"])
            self.draw_text(self.f_med, tname, bx + 28, 27, pal["accent_ink"] if active else pal["ink"])

        if games:
            g = games[self.sel]
            self.rect(ox + 16, 76, self.pw - 32, 134, pal["card"])
            self.rect(ox + 28, 90, 106, 106, pal["bg"])
            dtex = self.get_cover_tex(g["name"])
            if dtex:
                self.rcopy(self.r, dtex, None, c.byref(self.R(ox + 28, 90, 106, 106)))
            else:
                self.draw_text(self.f_med, "SCUMM", ox + 48, 130, pal["ring"])
            dl1, dl2 = self.wrap_two(self.f_title, g["name"], self.pw - 180)
            self.draw_text(self.f_title, dl1, ox + 148, 92, pal["ink"])
            if dl2:
                self.draw_text(self.f_title, dl2, ox + 148, 118, pal["ink"])
            secs = int(self.state.get("playtime", {}).get(g["path"], 0))
            self.draw_text(self.f_sm, f"Played: {secs // 60} min   |   Favorite: {'Yes' if g['path'] in favs else 'No'}", ox + 148, 152, pal["dim"])
            layout_lbl = "B (Game Bottom)" if self.settings.get("swap", False) else "A (Game Top)"
            self.draw_text(self.f_sm, f"Layout: {layout_lbl}   |   Music: {self.settings.get('music_driver', 'adlib').upper()}", ox + 148, 176, pal["ring"])

        slots = list_save_slots(games[self.sel]["name"], games[self.sel]["path"]) if games else []
        self.rect(ox + 16, 228, 192, 62, pal["card"])
        self.rect(ox + 16, 228, 192, 62, pal["border"], fill=False)
        self.draw_text(self.f_med, "X  SETTINGS", ox + 46, 248, pal["ink"])

        self.rect(ox + 220, 228, 192, 62, pal["card"])
        self.rect(ox + 220, 228, 192, 62, pal["border"], fill=False)
        self.draw_text(self.f_med, f"SAVES ({len(slots)})", ox + 266, 248, pal["ring"] if slots else pal["dim"])

        self.rect(ox + 424, 228, 200, 62, pal["card"])
        self.rect(ox + 424, 228, 200, 62, pal["border"], fill=False)
        self.draw_text(self.f_med, "L2  SWAP", ox + 474, 248, pal["ink"])

        latest_slot = slots[0]["slot"] if slots else -1
        if latest_slot >= 0:
            self.rect(ox + 16, 312, 296, 74, pal["card"])
            self.rect(ox + 16, 312, 296, 74, pal["accent"], fill=False)
            self.rect(ox + 17, 313, 294, 72, pal["accent"], fill=False)
            self.draw_text(self.f_title, f"CONTINUE (S{latest_slot:02d})", ox + 66, 334, pal["ink"])
            self.rect(ox + 328, 312, 296, 74, pal["accent"])
            self.draw_text(self.f_title, "A   PLAY GAME", ox + 394, 334, pal["accent_ink"])
        else:
            self.rect(ox + 16, 312, self.pw - 32, 74, pal["accent"])
            self.draw_text(self.f_title, "A   PLAY GAME", ox + self.pw // 2 - 84, 334, pal["accent_ink"])
        self.draw_text(self.f_sm, "B: Exit   X: Settings   L2: Swap   Y: Favorite", ox + 126, self.h - 28, pal["dim"])

    def draw_settings(self, ox: int, pal: dict) -> None:
        rows = self.settings_rows()
        per_page = 7
        total_pages = (len(rows) + per_page - 1) // per_page
        self.set_page = self.set_sel // per_page
        self.rect(ox + 16, 12, self.pw - 32, 46, pal["card"])
        self.draw_text(self.f_title, f"Settings ({self.set_page + 1}/{total_pages})", ox + 30, 19, pal["ink"])
        self.rect(ox + self.pw - 122, 18, 96, 34, pal["bg"])
        self.rect(ox + self.pw - 122, 18, 96, 34, pal["border"], fill=False)
        self.draw_text(self.f_sm, "B: BACK", ox + self.pw - 102, 26, pal["ink"])

        y0, rh = 68, 49
        start = self.set_page * per_page
        for vis in range(per_page):
            i = start + vis
            if i >= len(rows):
                break
            lbl, val, _k = rows[i]
            sel = (i == self.set_sel)
            ry = y0 + vis * rh
            pressed = self.ts_down and (y0 + vis * rh <= self.ts_y < y0 + (vis + 1) * rh)
            bg = pal["accent"] if (sel or pressed) else pal["card"]
            fg = pal["accent_ink"] if (sel or pressed) else pal["ink"]
            vfg = pal["accent_ink"] if (sel or pressed) else pal["accent"]
            self.rect(ox + 18, ry, self.pw - 36, rh - 5, bg)
            self.draw_text(self.f_med, lbl, ox + 32, ry + 11, fg)
            self.draw_text(self.f_med, val, ox + self.pw - 190, ry + 11, vfg, 170)

        if self.update_status:
            self.draw_text(self.f_sm, self.update_status, ox + 22, 400, pal["ring"], self.pw - 44)
        self.rect(ox + 18, 418, 290, 48, pal["card"])
        self.rect(ox + 18, 418, 290, 48, pal["border"], fill=False)
        self.draw_text(self.f_med, "<  PREV PAGE", ox + 96, 431, pal["ink"] if self.set_page > 0 else pal["dim"])
        self.rect(ox + 332, 418, 290, 48, pal["card"])
        self.rect(ox + 332, 418, 290, 48, pal["border"], fill=False)
        self.draw_text(self.f_med, "NEXT PAGE  >", ox + 408, 431, pal["ink"] if self.set_page + 1 < total_pages else pal["dim"])

    def draw_sys_info(self, ox: int, pal: dict) -> None:
        self.rect(ox + 16, 12, self.pw - 32, 46, pal["card"])
        self.draw_text(self.f_title, "System Info", ox + 30, 19, pal["ink"])
        self.rect(ox + self.pw - 122, 18, 96, 34, pal["bg"])
        self.rect(ox + self.pw - 122, 18, 96, 34, pal["border"], fill=False)
        self.draw_text(self.f_sm, "B: BACK", ox + self.pw - 102, 26, pal["ink"])
        rows = [
            ("Version", f"ScubaVM {self.app_version} (ScummVM 2026.4.0)"),
            ("Driver", "Panfrost GLES 3.1 / Zero-Copy SDL2"),
            ("Audio Codecs", "MP3 (libmad) + Ogg Vorbis + AdLib + MT-32"),
            ("MT-32 ROMs", "Found" if has_mt32_roms() else "Not found"),
            ("Games found", str(len(self.games))),
            ("ROMs Path", str(ROMS)),
            ("Userdata", str(USER)),
            ("License", "GPL-3.0-or-later"),
        ]
        self.rect(ox + 16, 72, self.pw - 32, 392, pal["card"])
        for i, (k, v) in enumerate(rows):
            ry = 88 + i * 44
            self.draw_text(self.f_sm, k, ox + 34, ry, pal["dim"])
            self.draw_text(self.f_sm, v, ox + 190, ry, pal["ink"], self.pw - 220)

    def draw_tutorial(self, ox: int, pal: dict) -> None:
        self.rect(ox + 16, 12, self.pw - 32, 46, pal["card"])
        self.draw_text(self.f_title, "Welcome to ScubaVM", ox + 30, 19, pal["ink"])
        self.rect(ox + 16, 70, self.pw - 32, 326, pal["card"])
        lines = [
            "1. Dual-Screen Layouts: Game on top, deck on bottom (SWAP anytime).",
            "2. Touch Deck: PAD (trackpad), KEYS (QWERTY), ACT (menu/FFWD),",
            "   NOTE (finger-draw notepad + walkthrough text viewer).",
            "3. Save / Options Menu: Press Start, F, or ACT -> GAME MENU.",
            "4. Direct Touch: Tap the game screen directly to point & click.",
            "5. Fast Forward: Tap ACT -> FAST FWD (1x / 2x / 3x).",
            "6. Put games in /data/roms/scummvm/ and notes in userdata/notes/.",
        ]
        for i, ln in enumerate(lines):
            self.draw_text(self.f_sm, ln, ox + 30, 92 + i * 40, pal["ink"], self.pw - 60)
        self.rect(ox + 16, 408, self.pw - 32, 56, pal["accent"])
        self.draw_text(self.f_title, "GOT IT  (PRESS A OR TAP)", ox + 164, 422, pal["accent_ink"])

    def draw_ctrl_test(self, ox: int, pal: dict) -> None:
        self.rect(ox + 16, 12, self.pw - 32, 46, pal["card"])
        self.draw_text(self.f_title, "Controller Test", ox + 30, 19, pal["ink"])
        self.rect(ox + self.pw - 122, 18, 96, 34, pal["bg"])
        self.rect(ox + self.pw - 122, 18, 96, 34, pal["border"], fill=False)
        self.draw_text(self.f_sm, "B: BACK", ox + self.pw - 102, 26, pal["ink"])
        btns = [
            (305, "A"), (304, "B"), (307, "X"), (308, "Y"),
            (310, "L1"), (311, "R1"), (312, "L2"), (313, "R2"),
            (544, "UP"), (545, "DN"), (546, "LT"), (547, "RT"),
            (314, "SEL"), (315, "STA"), (316, "F/HOME"),
        ]
        for i, (code, lbl) in enumerate(btns):
            col, row = i % 5, i // 5
            bx, by = ox + 20 + col * 122, 82 + row * 68
            on = code in self.held_keys
            self.rect(bx, by, 112, 56, pal["accent"] if on else pal["card"])
            self.rect(bx, by, 112, 56, pal["accent"] if on else pal["border"], fill=False)
            self.draw_text(self.f_med, lbl, bx + 28, by + 18, pal["accent_ink"] if on else pal["ink"])
        self.rect(ox + 20, 296, self.pw - 40, 150, pal["card"])
        self.draw_text(self.f_sm, f"Last button code: {self.last_btn_code}", ox + 36, 316, pal["ink"])
        self.draw_text(self.f_sm, f"Left Stick: X={self.ax_x:+.2f}   Y={self.ax_y:+.2f}", ox + 36, 348, pal["ring"])
        self.draw_text(self.f_sm, f"Bottom Touch: ({self.ts_x}, {self.ts_y}) {'DOWN' if self.ts_down else 'UP'}", ox + 36, 380, pal["dim"])
        self.draw_text(self.f_sm, f"Top Touch:    ({self.top_x}, {self.top_y}) {'DOWN' if self.top_down else 'UP'}", ox + 36, 412, pal["dim"])

    def draw_saves_grid(self, ox: int, pal: dict, games: list) -> None:
        self.rect(ox + 16, 12, self.pw - 32, 46, pal["card"])
        self.draw_text(self.f_title, "Save Slots", ox + 30, 19, pal["ink"])
        self.rect(ox + self.pw - 122, 18, 96, 34, pal["bg"])
        self.rect(ox + self.pw - 122, 18, 96, 34, pal["border"], fill=False)
        self.draw_text(self.f_sm, "B: BACK", ox + self.pw - 102, 26, pal["ink"])
        slots = list_save_slots(games[self.sel]["name"], games[self.sel]["path"]) if games else []
        if not slots:
            self.draw_text(self.f_med, "No save slots found for this game yet.", ox + 130, 230, pal["dim"])
            return
        for i, s in enumerate(slots[:6]):
            col, row = i % 3, i // 3
            cx, cy = ox + 18 + col * 206, 76 + row * 190
            sel = (i == self.save_sel)
            self.rect(cx, cy, 194, 174, pal["card"])
            self.rect(cx, cy, 194, 174, pal["accent"] if sel else pal["border"], fill=False)
            self.rect(cx + 10, cy + 10, 174, 108, pal["bg"])
            tt = self.get_img_tex(s["thumb"])
            if tt:
                self.rcopy(self.r, tt, None, c.byref(self.R(cx + 10, cy + 10, 174, 108)))
            else:
                self.draw_text(self.f_med, f"SLOT {s['slot']:02d}", cx + 58, cy + 52, pal["dim"])
            self.draw_text(self.f_med, f"Slot {s['slot']:02d}", cx + 12, cy + 126, pal["accent"] if sel else pal["ink"])
            self.draw_text(self.f_sm, s["date"][:19], cx + 12, cy + 148, pal["dim"], 170)

    def draw_gallery(self, ox: int, pal: dict) -> None:
        self.rect(ox + 16, 12, self.pw - 32, 46, pal["card"])
        self.draw_text(self.f_title, f"Screenshots ({len(self.shot_list)})", ox + 30, 19, pal["ink"])
        self.rect(ox + self.pw - 122, 18, 96, 34, pal["bg"])
        self.rect(ox + self.pw - 122, 18, 96, 34, pal["border"], fill=False)
        self.draw_text(self.f_sm, "B: BACK", ox + self.pw - 102, 26, pal["ink"])
        if not self.shot_list:
            self.rect(ox + 16, 76, self.pw - 32, 374, pal["card"])
            self.draw_text(self.f_med, "No screenshots yet.", ox + 220, 230, pal["dim"])
            self.draw_text(self.f_sm, "Folder: userdata/screenshots/", ox + 210, 266, pal["dim"])
            return
        self.shot_sel = max(0, min(self.shot_sel, len(self.shot_list) - 1))
        p = self.shot_list[self.shot_sel]
        self.rect(ox + 16, 72, self.pw - 32, 316, pal["card"])
        tex = self.get_img_tex(p)
        if tex:
            self.rcopy(self.r, tex, None, c.byref(self.R(ox + 60, 84, 520, 292)))
        self.draw_text(self.f_sm, p.name, ox + 24, 396, pal["ink"], self.pw - 48)
        self.rect(ox + 18, 422, 290, 44, pal["card"])
        self.draw_text(self.f_med, "<  PREV", ox + 124, 434, pal["ink"])
        self.rect(ox + 332, 422, 290, 44, pal["card"])
        self.draw_text(self.f_med, "NEXT  >", ox + 440, 434, pal["ink"])

    def draw_search(self, ox: int, pal: dict) -> None:
        self.rect(ox + 16, 12, self.pw - 32, 48, pal["card"])
        self.rect(ox + 16, 12, self.pw - 32, 48, pal["accent"], fill=False)
        self.draw_text(self.f_title, self.search_query or "Type to search...", ox + 30, 20, pal["ink"] if self.search_query else pal["dim"])
        rows = ["1234567890", "QWERTYUIOP", "ASDFGHJKL", "ZXCVBNM "]
        for ri, row in enumerate(rows):
            n = len(row)
            gap, pad = 4, 14
            kw = (self.pw - pad * 2 - gap * (n - 1)) // n
            ry = 80 + ri * 72
            for ci, ch in enumerate(row):
                kx = ox + pad + ci * (kw + gap)
                self.rect(kx, ry, kw, 60, pal["card"])
                self.rect(kx, ry, kw, 60, pal["border"], fill=False)
                self.draw_text(self.f_med, "SPC" if ch == " " else ch, kx + kw // 2 - 8, ry + 20, pal["ink"])
        self.rect(ox + 14, 378, 196, 76, pal["card"])
        self.draw_text(self.f_med, "CLEAR", ox + 80, 406, pal["ink"])
        self.rect(ox + 222, 378, 196, 76, pal["card"])
        self.draw_text(self.f_med, "BKSP", ox + 296, 406, pal["ink"])
        self.rect(ox + 430, 378, 196, 76, pal["accent"])
        self.draw_text(self.f_med, "DONE", ox + 502, 406, pal["accent_ink"])

    def adjust_setting(self, d: int) -> None:
        _l, _v, k = self.settings_rows()[self.set_sel]
        if k == "swap":
            self.settings["swap"] = not self.settings.get("swap", False)
        elif k == "theme":
            order = ["auto", "dark", "light"]
            cur = self.settings.get("theme", "auto")
            self.settings["theme"] = order[(order.index(cur) + d) % 3]
        elif k == "gfx_mode":
            self.settings["gfx_mode"] = "surfacesdl" if self.settings.get("gfx_mode", "opengl") == "opengl" else "opengl"
        elif k == "music_driver":
            order = ["adlib", "mt32", "auto"]
            cur = self.settings.get("music_driver", "adlib")
            self.settings["music_driver"] = order[(order.index(cur) + d) % 3]
        elif k in ("music_vol", "sfx_vol", "speech_vol"):
            self.settings[k] = max(0, min(256, int(self.settings.get(k, 192)) + d * 32))
        elif k == "autosave_period":
            opts = [0, 180, 300, 600, 900]
            cur = int(self.settings.get("autosave_period", 300))
            idx = opts.index(cur) if cur in opts else 2
            self.settings["autosave_period"] = opts[(idx + d) % len(opts)]
        elif k == "backup_saves":
            self.update_status = backup_saves_zip()
        elif k == "restore_saves":
            self.update_status = restore_latest_saves_zip()
        elif k == "sort":
            self.settings["sort"] = "playtime" if self.settings.get("sort", "name") == "name" else "name"
        elif k in ("subtitles", "aspect", "filtering"):
            self.settings[k] = not self.settings.get(k, True if k != "filtering" else False)
        elif k == "talkspeed":
            opts = [30, 60, 90, 120]
            cur = int(self.settings.get("talkspeed", 60))
            idx = opts.index(cur) if cur in opts else 1
            self.settings["talkspeed"] = opts[(idx + d) % len(opts)]
        elif k == "ctrl_test":
            self.view = 4
        elif k == "gallery":
            self.shot_list = list_screenshots()
            self.shot_sel = 0
            self.view = 6
        elif k == "tutorial":
            self.view = 3
        elif k == "diag":
            self.update_status = export_diagnostics_zip()
        elif k == "dl_covers":
            boxart.download_all_missing_async(self.games, on_done=lambda n: setattr(self, "cover_dirty", True))
        elif k == "update" and not self.update_busy:
            do_install = self.update_status.startswith("Update available")
            self.update_busy = True
            self.update_status = "Downloading & installing..." if do_install else "Checking GitHub..."
            flag = "--update" if do_install else "--check"
            tout = 180 if do_install else 20
            def wk():
                try:
                    r = subprocess.run([sys.executable, str(HERE / "scubavm_update.py"), flag], capture_output=True, text=True, timeout=tout)
                    out = (r.stdout or "").strip()
                    last = next((ln for ln in reversed(out.splitlines()) if ln.startswith("RESULT ")), "")
                    if last:
                        msg = last.split(" ", 3)[-1]
                        self.update_status = (msg + " (Restart app)") if do_install and "installed" in last else msg
                    else:
                        self.update_status = out[:50] or ("Update failed" if do_install else "Check failed")
                except Exception as e:
                    self.update_status = str(e)[:50]
                finally:
                    self.update_busy = False
            threading.Thread(target=wk, daemon=True).start()
        elif k == "sys_info":
            self.view = 2
        elif k == "reset":
            self.settings.clear()
            self.settings.update({"theme": "auto", "swap": False, "gfx_mode": "opengl", "music_driver": "adlib", "subtitles": True, "aspect": True})

    def handle_key(self, code: int, down: bool) -> None:
        if down:
            self.held_keys.add(code)
            self.last_btn_code = code
        else:
            self.held_keys.discard(code)
        if not down:
            return
        games = self.visible_games()
        if self.view == 3:
            if code in (305, 315, 304):
                self.state["tutorial_done"] = True
                self.view = 0
            return
        if self.view == 4:
            if code in (304, 315):
                if 314 in self.held_keys or code == 304:
                    self.view = 1
            return
        if self.view == 5:
            slots = list_save_slots(games[self.sel]["name"], games[self.sel]["path"]) if games else []
            if code in (304, 307): self.view = 0
            elif code == 546 and slots: self.save_sel = (self.save_sel - 1) % len(slots)
            elif code == 547 and slots: self.save_sel = (self.save_sel + 1) % len(slots)
            elif code == 544 and slots: self.save_sel = max(0, self.save_sel - 3)
            elif code == 545 and slots: self.save_sel = min(len(slots) - 1, self.save_sel + 3)
            elif code in (305, 315) and slots:
                self.continue_slot = slots[self.save_sel]["slot"]
                self.chosen = games[self.sel]["path"]
                self.running = False
            return
        if self.view == 6:
            if code in (304, 307): self.view = 1
            elif code == 546 and self.shot_list: self.shot_sel = (self.shot_sel - 1) % len(self.shot_list)
            elif code == 547 and self.shot_list: self.shot_sel = (self.shot_sel + 1) % len(self.shot_list)
            return
        if self.view == 7:
            if code in (304, 305, 315): self.view = 0
            return
        if self.view == 2:
            if code in (304, 305, 315):
                self.view = 1
            return
        if self.view == 1:
            rows = self.settings_rows()
            if code == 544: self.set_sel = (self.set_sel - 1) % len(rows)
            elif code == 545: self.set_sel = (self.set_sel + 1) % len(rows)
            elif code == 546: self.adjust_setting(-1)
            elif code in (547, 305, 315): self.adjust_setting(1)
            elif code in (304, 307): self.view = 0
            return
        if code == 310: self.tab = (self.tab + 2) % 3; self.sel = 0
        elif code == 311: self.tab = (self.tab + 1) % 3; self.sel = 0
        elif code == 546 and games: self.sel = (self.sel - 1) % len(games)
        elif code == 547 and games: self.sel = (self.sel + 1) % len(games)
        elif code == 544 and games: self.sel = max(0, self.sel - 4)
        elif code == 545 and games: self.sel = min(len(games) - 1, self.sel + 4)
        elif code == 308 and games:
            p = games[self.sel]["path"]
            favs = set(self.state.get("favorites", []))
            favs.remove(p) if p in favs else favs.add(p)
            self.state["favorites"] = sorted(favs)
        elif code == 307: self.view = 1
        elif code == 312: self.settings["swap"] = not self.settings.get("swap", False)
        elif code in (305, 315) and games: self.chosen = games[self.sel]["path"]; self.running = False
        elif code == 304: self.running = False

    def handle_touch_tap(self, px: int, py: int) -> None:
        games = self.visible_games()
        if self.view == 3:
            if py >= 390:
                self.state["tutorial_done"] = True
                self.view = 0
            return
        if self.view == 4:
            if py < 60: self.view = 1
            return
        if self.view == 5:
            if py < 60: self.view = 0; return
            slots = list_save_slots(games[self.sel]["name"], games[self.sel]["path"]) if games else []
            for i, s in enumerate(slots[:6]):
                col, row = i % 3, i // 3
                cx, cy = 18 + col * 206, 76 + row * 190
                if cx <= px < cx + 194 and cy <= py < cy + 174:
                    self.continue_slot = s["slot"]
                    self.chosen = games[self.sel]["path"]
                    self.running = False
                    return
            return
        if self.view == 6:
            if py < 60: self.view = 1; return
            if py >= 416 and self.shot_list:
                if px < 320: self.shot_sel = (self.shot_sel - 1) % len(self.shot_list)
                else: self.shot_sel = (self.shot_sel + 1) % len(self.shot_list)
            return
        if self.view == 7:
            if py >= 378:
                if px < 216: self.search_query = ""; self.sel = 0
                elif px < 424: self.search_query = self.search_query[:-1]; self.sel = 0
                else: self.view = 0
                return
            rows = ["1234567890", "QWERTYUIOP", "ASDFGHJKL", "ZXCVBNM "]
            ri = (py - 80) // 72
            if 0 <= ri < len(rows):
                row = rows[ri]
                n = len(row)
                gap, pad = 4, 14
                kw = (self.pw - pad * 2 - gap * (n - 1)) // n
                ci = (px - pad) // (kw + gap)
                if 0 <= ci < n:
                    self.search_query += row[ci]
                    self.sel = 0
            return
        if self.view == 2:
            if py < 60: self.view = 1
            return
        if self.view == 1:
            if py < 60: self.view = 0; return
            rows = self.settings_rows()
            per_page = 7
            total_pages = (len(rows) + per_page - 1) // per_page
            if py >= 416:
                if px < 320 and self.set_page > 0: self.set_page -= 1; self.set_sel = self.set_page * per_page
                elif px >= 320 and self.set_page + 1 < total_pages: self.set_page += 1; self.set_sel = self.set_page * per_page
                return
            vis = (py - 68) // 49
            idx = self.set_page * per_page + vis
            if 0 <= vis < per_page and 0 <= idx < len(rows):
                self.set_sel = idx
                self.adjust_setting(1)
            return
        if 18 <= py <= 58:
            if 16 <= px <= 112:
                self.view = 7; return
            for ti in range(3):
                if 120 + ti * 138 <= px <= 250 + ti * 138:
                    self.tab = ti; self.sel = 0; return
        if 228 <= py <= 290:
            if 16 <= px <= 208: self.view = 1; return
            if 220 <= px <= 412: self.save_sel = 0; self.view = 5; return
            if 424 <= px <= 624: self.settings["swap"] = not self.settings.get("swap", False); return
        if 312 <= py <= 386 and games:
            latest_slot = find_latest_save_slot(games[self.sel]["name"], games[self.sel]["path"])
            if latest_slot >= 0 and px < 320:
                self.continue_slot = latest_slot
            else:
                self.continue_slot = -1
            self.chosen = games[self.sel]["path"]
            self.running = False

    def handle_top_tap(self, px: int, py: int) -> None:
        games = self.visible_games()
        if not games:
            return
        cols, cw, ch, gx, gy, sx, sy = 4, 142, 168, 12, 12, 16, 72
        for i in range(8):
            idx = self.page * 8 + i
            if idx >= len(games):
                break
            col, row = i % cols, i // cols
            cx, cy = sx + col * (cw + gx), sy + row * (ch + gy)
            if cx <= px < cx + cw and cy <= py < cy + ch:
                if self.sel == idx:
                    self.chosen = games[idx]["path"]
                    self.running = False
                else:
                    self.sel = idx
                return

    def run(self):
        ev = c.create_string_buffer(64)
        while self.running:
            self.draw()
            while self.poll_ev(ev):
                pass
            fds = [fd for fd in (self.ev_fd, self.ts_fd, self.top_fd) if fd is not None]
            if fds:
                ready, _, _ = select.select(fds, [], [], 0.06)
                if self.ev_fd in ready:
                    data = os.read(self.ev_fd, 4096)
                    for off in range(0, len(data) - 23, 24):
                        _s, _u, etype, code, val = struct.unpack_from("qqHHi", data, off)
                        if etype == 1 and val in (0, 1):
                            self.handle_key(code, val == 1)
                        elif etype == 3 and code == 0x00:
                            cx, half = 0.5 * (self.ax_min + self.ax_max), 0.5 * (self.ax_max - self.ax_min)
                            nx = (val - cx) / half if half > 1.0 else 0.0
                            self.ax_x = nx
                            wl, wr = (nx < -0.45), (nx > 0.45)
                            if wl != self.stick_l: self.stick_l = wl; self.handle_key(546, wl)
                            if wr != self.stick_r: self.stick_r = wr; self.handle_key(547, wr)
                        elif etype == 3 and code == 0x01:
                            cy, half = 0.5 * (self.ay_min + self.ay_max), 0.5 * (self.ay_max - self.ay_min)
                            ny = (val - cy) / half if half > 1.0 else 0.0
                            self.ax_y = ny
                            wu, wd = (ny < -0.45), (ny > 0.45)
                            if wu != self.stick_u: self.stick_u = wu; self.handle_key(544, wu)
                            if wd != self.stick_d: self.stick_d = wd; self.handle_key(545, wd)
                if self.ts_fd in ready:
                    data = os.read(self.ts_fd, 4096)
                    for off in range(0, len(data) - 23, 24):
                        _s, _u, etype, code, val = struct.unpack_from("qqHHi", data, off)
                        if etype == 3:
                            if code in (0x35, 0x00) and self.ts_max_x > self.ts_min_x:
                                self.ts_x = max(0, min(639, (val - self.ts_min_x) * 640 // (self.ts_max_x - self.ts_min_x)))
                            elif code in (0x36, 0x01) and self.ts_max_y > self.ts_min_y:
                                self.ts_y = max(0, min(479, (val - self.ts_min_y) * 480 // (self.ts_max_y - self.ts_min_y)))
                            elif code == 0x39:
                                self.ts_down = (val >= 0)
                        elif etype == 1 and code == 330:
                            self.ts_down = (val != 0)
                        elif etype == 0 and code == 0:
                            if self.ts_prev_down and not self.ts_down:
                                self.handle_touch_tap(self.ts_x, self.ts_y)
                            self.ts_prev_down = self.ts_down
                if self.top_fd in ready:
                    data = os.read(self.top_fd, 4096)
                    for off in range(0, len(data) - 23, 24):
                        _s, _u, etype, code, val = struct.unpack_from("qqHHi", data, off)
                        if etype == 3:
                            if code in (0x35, 0x00) and self.top_max_x > self.top_min_x:
                                self.top_x = max(0, min(639, (val - self.top_min_x) * 640 // (self.top_max_x - self.top_min_x)))
                            elif code in (0x36, 0x01) and self.top_max_y > self.top_min_y:
                                self.top_y = max(0, min(479, (val - self.top_min_y) * 480 // (self.top_max_y - self.top_min_y)))
                            elif code == 0x39:
                                self.top_down = (val >= 0)
                        elif etype == 1 and code == 330:
                            self.top_down = (val != 0)
                        elif etype == 0 and code == 0:
                            if self.top_prev_down and not self.top_down:
                                self.handle_top_tap(self.top_x, self.top_y)
                            self.top_prev_down = self.top_down
            else:
                time.sleep(0.03)
        if self.ev_fd is not None: os.close(self.ev_fd)
        if self.ts_fd is not None: os.close(self.ts_fd)
        if self.top_fd is not None: os.close(self.top_fd)
        self.quit_ttf()
        self.quit_sdl()
        return self.chosen


def main() -> int:
    for sub in ("config", "saves", "boxart", "logs"):
        (USER / sub).mkdir(parents=True, exist_ok=True)
    log = USER / "logs" / ("run-" + datetime.datetime.now().strftime("%Y%m%d-%H%M%S") + ".log")
    settings_path = USER / "config" / "scubavm.json"
    state_path = USER / "config" / "library_state.json"
    settings = load_json(settings_path, {"theme": "auto", "swap": False, "gfx_mode": "opengl", "music_driver": "adlib", "subtitles": True, "aspect": True})
    state = load_json(state_path, {"recent": [], "favorites": [], "playtime": {}})
    bl = BacklightGuard()
    log_line(log, f"ScubaVM launch {datetime.datetime.now().isoformat()}")

    try:
        while True:
            games = scan_games()
            lib = DualLibrary(games, state, settings)
            chosen = lib.run()
            continue_slot = lib.continue_slot
            save_json(settings_path, settings)
            save_json(state_path, state)
            if not chosen:
                return 0
            rec = [p for p in state.get("recent", []) if p != chosen]
            rec.insert(0, chosen)
            state["recent"] = rec[:20]
            save_json(state_path, state)

            env = dict(os.environ)
            env["HOME"] = str(USER)
            env["SDL_VIDEODRIVER"] = "offscreen"
            env["SDL_BANANA_PANELS"] = "side"
            env["SDL_BANANA_TOP"] = os.environ.get("BANANA_TOP", "DSI-2")
            env["SDL_VIDEO_EGL_DRIVER"] = "libEGL.so.1"
            env["SDL_VIDEO_GL_DRIVER"] = "libGLESv2.so.2"
            if settings.get("swap", False):
                env["SCUBAVM_SWAP"] = "1"
            else:
                env.pop("SCUBAVM_SWAP", None)
            th = settings.get("theme", "auto")
            if th == "auto":
                th = detect_theme()
            env["SCUBAVM_THEME"] = th
            pal = lib.palette()
            env["SCUBAVM_ACCENT"] = "%02x%02x%02x" % pal["accent"]
            env["SCUBAVM_ACCENT_INK"] = "%02x%02x%02x" % pal["accent_ink"]
            env["SCUBAVM_GAME_NAME"] = Path(chosen).name

            update_scummvm_ini(settings)
            safe_mode = bool(state.get("last_crashed", False))
            if safe_mode:
                log_line(log, "SAFE MODE enabled after previous crash (using surfaces, no filtering)")
            gfx = "surfaces" if safe_mode else settings.get("gfx_mode", "opengl")
            cmd = [
                str(HERE / "scubavm"),
                f"--config={USER / 'config' / 'scummvm.ini'}",
                f"--savepath={USER / 'saves'}",
                f"--extrapath={HERE / 'share' / 'extra'}",
                f"--themepath={HERE / 'share' / 'themes'}",
                "--fullscreen",
                f"--gfx-mode={gfx}",
                f"--music-driver={settings.get('music_driver', 'adlib')}",
                "--subtitles" if settings.get("subtitles", True) else "--no-subtitles",
                "--aspect-ratio" if settings.get("aspect", True) else "--no-aspect-ratio",
                "--filtering" if (not safe_mode and settings.get("filtering", False)) else "--no-filtering",
                f"--path={chosen}",
                "--auto-detect",
            ]
            if continue_slot >= 0:
                cmd.append(f"--save-slot={continue_slot}")
            log_line(log, "Running: " + " ".join(cmd))
            t0 = time.time()
            with log.open("a", encoding="utf-8") as lf:
                proc = subprocess.run(cmd, env=env, stdout=lf, stderr=subprocess.STDOUT)
            el = max(0, int(time.time() - t0))
            pt = state.setdefault("playtime", {})
            pt[chosen] = int(pt.get(chosen, 0)) + el
            crashed = proc.returncode not in (0, -15, -2)
            state["last_crashed"] = crashed
            save_json(state_path, state)
            log_line(log, f"EXIT={proc.returncode} elapsed={el}s")
            if crashed:
                show_error_screen(proc.returncode, log)
    finally:
        bl.restore()


if __name__ == "__main__":
    sys.exit(main())
