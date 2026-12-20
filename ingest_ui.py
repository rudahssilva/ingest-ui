#!/usr/bin/env python3
"""ingest-ui — TUI em dois painéis (estilo Midnight Commander) para o ingestlib.

Offload de cartões/áudio com checksum obrigatório (sha256+xxh128), espelho opcional
em HD2, auto-eject, transcode para DNxHD/MXF/ALE + áudio externo e AAF syncmap.
Lê o tema/skin do Midnight Commander (~/.config/mc/ini) quando existir.
"""
from __future__ import annotations
import argparse, curses, configparser, json, locale, os, re, subprocess, sys, threading, time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ingestlib import ui as iui  # noqa: E402
from ingestlib import common as icommon  # noqa: E402
from ingestlib.common import human as _human, request_cancel, clear_cancel, is_cancelled  # noqa: E402

locale.setlocale(locale.LC_ALL, "")

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def _strip_ansi(s):
    return _ANSI_RE.sub("", str(s))


class TUISink:
    """Recebe Log/Bar do ingestlib (rodando em thread) e expoe snapshot p/ curses."""
    def __init__(self):
        self.lock = threading.Lock()
        self.lines = []
        self.stage = ""
        self._bar = None
        self.stage_done = 0.0
        self.stage_unit = None

    def line(self, text):
        clean = _strip_ansi(text).rstrip()
        if not clean:
            return
        with self.lock:
            self.lines.append(clean)
            if len(self.lines) > 300:
                self.lines = self.lines[-300:]
            m = re.search(r"━━━\s*(.*?)\s*━━━", clean)
            if m:
                self.stage = m.group(1)
                self._bar = None

    def box(self, title, rows, color):
        with self.lock:
            self.lines.append(_strip_ansi(title).strip())
            for k, v in rows:
                self.lines.append(_strip_ansi(str(v) if k is None else f"{k}: {v}"))
            if len(self.lines) > 300:
                self.lines = self.lines[-300:]

    def raw(self, text):
        pass

    def bar(self, label, total, done, unit, extra, color, state):
        now = time.time()
        with self.lock:
            if self._bar is None or self._bar["label"] != label or (total and self._bar["total"] != max(1, int(total))):
                self._bar = {"label": label, "total": max(1, int(total)), "done": 0,
                             "unit": unit, "extra": "", "state": state, "start": now,
                             "t0": now, "d0": 0, "_counted": False}
            b = self._bar
            if unit == "B":
                b["total"] = max(1, int(total)); b["done"] = max(0, int(done)); b["unit"] = unit
            else:
                b["total"] = max(1, int(total)); b["done"] = max(0, int(done)); b["unit"] = unit
            b["extra"] = extra or b.get("extra", "")
            b["state"] = state
            if state in ("ok", "fail"):
                b["done"] = b["total"]
                if state == "ok" and not b.get("_counted"):
                    self.stage_done += b["total"]
                    self.stage_unit = unit
                    b["_counted"] = True
                    self.lines.append(f"{label}: OK {extra}".strip())
                elif state == "fail":
                    self.lines.append(f"{label}: FALHOU {extra}".strip())

    def snapshot(self):
        with self.lock:
            b = dict(self._bar) if self._bar else None
            if b:
                el = max(0.05, time.time() - b["start"])
                sp = (b["done"] - b["d0"]) / el
                b["speed"] = sp
                rem = max(0, b["total"] - b["done"])
                b["eta"] = rem / sp if sp > 0 else 0
            return {"bar": b, "stage": self.stage, "lines": list(self.lines),
                    "stage_done": self.stage_done,
                    "last": self.lines[-1] if self.lines else ""}


def _fmt_eta(sec):
    sec = int(max(0, sec))
    if sec >= 3600:
        return f"{sec//3600}:{(sec%3600)//60:02d}:{sec%60:02d}"
    return f"{sec//60:02d}:{sec%60:02d}"


def _fmt_speed(sp, unit):
    if unit == "B":
        return f"{_human(sp)}/s"
    return f"{sp:.1f}/{unit}/s"

# ---------------- tema do MC ----------------
DEFAULT_SKIN = {
    "core": {"_default_": "color250;color234", "selected": "color253;color88", "marked": "color228",
             "header": "color180;;bold", "reverse": "color234;color250", "disabled": "color244;color250",
             "gauge": "white;black"},
    "dialog": {"_default_": "black;color250", "dtitle": "color235;;bold", "dfocus": "black;color73",
               "dhotnormal": "color88;;", "dhotfocus": "color88;color73"},
    "error": {"_default_": "white;red", "errdtitle": "yellow;red;bold", "errdfocus": "black;lightgray",
              "errdhotnormal": "yellow;red"},
    "menu": {"_default_": "black;color250", "menusel": "black;color73", "menuhot": "color88;;"},
    "buttonbar": {"button": "black;color250", "hotkey": "color88;color181;bold"},
    "statusbar": {"_default_": "black;color250"},
    "Lines": {"horiz": "─", "vert": "│", "lefttop": "┌", "righttop": "┐", "leftbottom": "└",
              "rightbottom": "┘", "leftmiddle": "├", "rightmiddle": "┤"},
    "widget-scrollbar": {"current-char": "■", "background-char": "▒"},
}
NAMED = {"black": 0, "red": 1, "green": 2, "yellow": 3, "blue": 4, "magenta": 5, "cyan": 6,
         "white": 7, "lightgray": 7, "gray": 8, "darkgray": 8, "lightred": 9, "lightgreen": 10,
         "lightyellow": 11, "lightblue": 12, "lightmagenta": 13, "lightcyan": 14}
ACCENT = {"cyan": 37, "magenta": 127, "blue": 25, "yellow": 130, "green": 28}


def load_skin():
    skin_name = "default"
    ini = Path.home() / ".config" / "mc" / "ini"
    try:
        for line in ini.read_text(errors="replace").splitlines():
            if line.startswith("skin="):
                skin_name = line.split("=", 1)[1].strip(); break
    except Exception:
        pass
    data = {sec: dict(vals) for sec, vals in DEFAULT_SKIN.items()}
    candidates = [Path.home() / ".local/share/mc/skins" / f"{skin_name}.ini",
                  Path("/usr/share/mc/skins") / f"{skin_name}.ini"]
    path = next((p for p in candidates if p.is_file()), None)
    if path:
        cp = configparser.ConfigParser(interpolation=None, strict=False)
        try:
            cp.read(path, encoding="utf-8")
            for sec in cp.sections():
                data.setdefault(sec, {}).update(dict(cp.items(sec)))
        except Exception:
            pass
    classic = True
    try:
        for line in ini.read_text(errors="replace").splitlines():
            if line.startswith("classic_progressbar="):
                classic = line.split("=", 1)[1].strip().lower() in ("true", "1"); break
    except Exception:
        pass
    return data, classic


def parse_col(name):
    name = (name or "").strip()
    if not name:
        return -1
    if name.startswith("color"):
        try:
            return int(name[5:])
        except ValueError:
            return -1
    if name in NAMED:
        return NAMED[name]
    return -1


class Theme:
    def __init__(self, data, classic):
        self.data = data
        self.classic = classic
        self.pairs = {}
        self.cache = {}

    def spec(self, sec, key):
        v = self.data.get(sec, {}).get(key)
        if v is None and sec == "error" and key.startswith("err"):
            v = self.data.get(sec, {}).get(key[3:])
        return v or self.data.get(sec, {}).get("_default_") or "white;black"

    def pair(self, fg, bg):
        key = (fg, bg)
        if key in self.pairs:
            return self.pairs[key]
        if not curses.has_colors():
            self.pairs[key] = 0; return 0
        fg2, bg2 = fg, bg
        if fg2 >= curses.COLORS: fg2 = 7
        if bg2 >= curses.COLORS: bg2 = 0
        pid = len(self.pairs) + 1
        try:
            curses.init_pair(pid, fg2, bg2)
        except curses.error:
            pid = 0
        self.pairs[key] = pid
        return pid

    def style(self, sec, key, force=False):
        ck = (sec, key, force)
        if not force and ck in self.cache:
            return self.cache[ck]
        raw = self.spec(sec, key)
        parts = raw.split(";")
        fg = parse_col(parts[0]) if len(parts) > 0 else -1
        bg = parse_col(parts[1]) if len(parts) > 1 else -1
        # bg vazio no skin do MC herda o fundo da secao (ex: dialog.dtitle
        # "color235;;bold" fica sobre o color250 do dialog, nao preto)
        if bg < 0:
            dparts = self.spec(sec, "_default_").split(";")
            dbg = parse_col(dparts[1]) if len(dparts) > 1 else -1
            if dbg >= 0:
                bg = dbg
        attrs = parts[2] if len(parts) > 2 else ""
        pair = self.pair(fg, bg)
        try:
            st = curses.color_pair(pair)
        except Exception:
            st = 0
        if "bold" in attrs: st |= curses.A_BOLD
        if "underline" in attrs: st |= curses.A_UNDERLINE
        if "reverse" in attrs: st |= curses.A_REVERSE
        self.cache[ck] = st
        return st

    def accent(self, name):
        return curses.color_pair(self.pair(ACCENT.get(name, 7), parse_col(self.spec("dialog", "_default_").split(";")[1])))

    def bg_of(self, sec):
        parts = self.spec(sec, "_default_").split(";")
        bg = parse_col(parts[1]) if len(parts) > 1 else -1
        return bg if bg >= 0 else 0

    def fg_on(self, sec, color, bold=False, underline=False):
        try:
            st = curses.color_pair(self.pair(int(color), self.bg_of(sec)))
        except Exception:
            st = 0
        if bold:
            st |= curses.A_BOLD
        if underline:
            st |= curses.A_UNDERLINE
        return st


# ---------------- painéis ----------------
def human(n):
    n = float(n)
    for u in ("B", "K", "M", "G", "T"):
        if abs(n) < 1024 or u == "T":
            return f"{n:.0f}{u}" if u == "B" else f"{n:.1f}{u}"
        n /= 1024


class Panel:
    def __init__(self, path):
        self.cwd = Path(path).expanduser().resolve()
        if not self.cwd.is_dir():
            self.cwd = Path.home()
        self.entries = []
        self.sel = 0
        self.off = 0
        self.reload()

    def reload(self, keep=None):
        old = keep if keep is not None else (self.entries[self.sel]["name"] if self.entries and self.sel < len(self.entries) else None)
        ents = []
        if self.cwd.parent != self.cwd:
            ents.append({"name": "..", "is_dir": True, "size": 0, "mtime": 0, "parent": True})
        try:
            items = []
            with os.scandir(self.cwd) as it:
                for e in it:
                    try:
                        st = e.stat(follow_symlinks=False)
                        isdir = e.is_dir(follow_symlinks=True)
                        items.append({"name": e.name, "is_dir": isdir, "size": 0 if isdir else st.st_size,
                                      "mtime": st.st_mtime, "link": e.is_symlink()})
                    except OSError:
                        pass
            items.sort(key=lambda x: (not x["is_dir"], x["name"].lower()))
            ents.extend(items)
        except OSError:
            pass
        self.entries = ents
        self.sel = 0
        if old:
            for i, e in enumerate(ents):
                if e["name"] == old:
                    self.sel = i; break
        self.fix()

    def fix(self):
        self.sel = max(0, min(self.sel, max(0, len(self.entries) - 1)))

    def selected(self):
        return self.entries[self.sel] if self.entries and 0 <= self.sel < len(self.entries) else None

    def enter(self):
        e = self.selected()
        if not e:
            return False
        if e["is_dir"]:
            if e["name"] == "..":
                self.up()
                return True
            tgt = self.cwd / e["name"]
            if tgt.is_dir():
                self.cwd = tgt.resolve()
                self.reload()
            return True
        return False

    def up(self):
        if self.cwd.parent == self.cwd:
            return
        child = self.cwd.name
        self.cwd = self.cwd.parent
        # ao voltar para a pasta mae, cursor fica na pasta que acabamos de deixar
        self.reload(keep=child)


class IngestUI:
    def __init__(self, stdscr, left, right):
        self.scr = stdscr
        self.skin, self.classic = load_skin()
        self.th = Theme(self.skin, self.classic)
        self.panels = [Panel(left), Panel(right)]
        self.active = 0
        self.t0 = time.time()
        self.demo = None
        self.msg = None
        self.choice = None
        self.confirm = None
        self.cancelling = False
        self.worker = None
        self.worker_result = [1]
        self.worker_meta = {}
        self.sink = None
        self.day_hint = None
        self.cfg = self._load_cfg()
        self.menu = None
        self.menu_title_hits = []
        self.menu_rect = (0, 0, 0, 0)
        self.running = True
        self.init_curses()

    def _cfg_path(self):
        return Path.home() / ".config" / "ingest-ui.json"

    def _load_cfg(self):
        try:
            return json.loads(self._cfg_path().read_text())
        except Exception:
            return {}

    def _save_cfg(self):
        try:
            p = self._cfg_path()
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps(self.cfg, indent=2, ensure_ascii=False))
        except Exception:
            pass

    def init_curses(self):
        curses.curs_set(0)
        self.scr.keypad(True)
        self.scr.timeout(100)
        try:
            curses.start_color()
            if curses.has_colors():
                curses.use_default_colors()
        except curses.error:
            pass
        try:
            curses.mousemask(curses.ALL_MOUSE_EVENTS | curses.REPORT_MOUSE_POSITION)
        except Exception:
            pass

    # ---------- desenho ----------
    def put(self, y, x, text, attr, maxw=None):
        h, w = self.scr.getmaxyx()
        if y < 0 or y >= h or x < 0 or x >= w:
            return
        if maxw is not None:
            text = text[:max(0, min(maxw, w - x))]
        try:
            self.scr.addstr(y, x, text, attr)
        except curses.error:
            pass

    MENU_TITLES = ("Left", "File", "Command", "Options", "Right")

    def draw_chrome(self, h, w):
        # menu superior (estilo MC)
        menu_attr = self.th.style("menu", "_default_")
        hot = self.th.style("menu", "menuhot")
        menusel = self.th.style("menu", "menusel")
        x = 0
        self.menu_title_hits = []
        for i, item in enumerate(self.MENU_TITLES):
            text = " " + item
            active_mi = bool(self.menu and self.menu.get("idx") == i)
            tattr = menusel if active_mi else menu_attr
            self.put(0, x, " ", tattr)
            self.put(0, x + 1, item[0], tattr if active_mi else hot)
            self.put(0, x + 2, item[1:], tattr)
            self.menu_title_hits.append((x, x + len(text) - 1, i))
            x += len(text) + 3
        self.put(0, x, " " * max(0, w - x), menu_attr)
        # barra de botões
        by = h - 2
        bb = self.th.style("buttonbar", "button")
        hk = self.th.style("buttonbar", "hotkey")
        self.put(by, 0, " " * w, bb)
        labels = [("1", "Help"), ("2", "Doctor"), ("3", "View"), ("4", "Edit"), ("5", "Copy"),
                  ("6", "Transcode"), ("7", "AAF"), ("8", "Verify"), ("9", "Menu"), ("10", "Quit")]
        x = 1
        for num, name in labels:
            if x + len(num) + len(name) + 2 >= w:
                break
            self.put(by, x, num, hk)
            self.put(by, x + len(num), name, bb)
            x += len(num) + len(name) + 2
        # statusbar
        sy = h - 1
        sb = self.th.style("statusbar", "_default_")
        self.put(sy, 0, " " * w, sb)
        hd2 = self.cfg.get("hd2")
        hdtxt = Path(hd2).name if hd2 and Path(hd2).is_dir() else "nenhum"
        ejtxt = "ON" if self.cfg.get("auto_eject", True) else "OFF"
        if self.worker is not None:
            info = "Executando — aguarde (nao feche)..."
        else:
            info = (f"setas/Enter/Tab · ← sobe · → entra · i info · F5 copy · F6 transc · F7 AAF · "
                    f"F8 verify · F9 menu · H opcoes (HD2:{hdtxt} auto-eject:{ejtxt}) · F10 sai")
        self.put(sy, 1, info, sb, w - 2)

    def draw_panel(self, pidx, h, pw, x0, y0=1):
        p = self.panels[pidx]
        active = self.active == pidx
        core = self.th.style("core", "_default_")
        sel = self.th.style("core", "selected")
        hdr = self.th.style("core", "header")
        rev = self.th.style("core", "reverse")
        lines = self.skin.get("Lines", {})
        ch = lambda k, d: lines.get(k, d) or d
        horiz, vert = ch("horiz", "─"), ch("vert", "│")
        lt, rt, lb, rb = ch("lefttop", "┌"), ch("righttop", "┐"), ch("leftbottom", "└"), ch("rightbottom", "┘")
        for yy in range(y0, y0 + h):
            self.put(yy, x0, " " * pw, core)
        # borda superior com path (abrevia ~ como o MC)
        try:
            home = str(Path.home())
            path_txt = str(p.cwd)
            if path_txt == home:
                path_txt = "~"
            elif path_txt.startswith(home + "/"):
                path_txt = "~" + path_txt[len(home):]
        except Exception:
            path_txt = str(p.cwd)
        tag = "«─ " + path_txt + " "
        room = pw - 2
        if len(tag) > room - 8:
            tag = tag[:room - 9] + "…"
        top_inner = tag + horiz * max(0, room - len(tag) - 5) + "•[^]»"
        top_inner = top_inner[:room].ljust(room, horiz)
        self.put(y0, x0, lt, core)
        self.put(y0, x0 + 1, top_inner, hdr if active else core)
        self.put(y0, x0 + pw - 1, rt, core)
        # linhas
        inner_w = pw - 2
        hdr_y = y0 + 1
        self.put(hdr_y, x0, vert, core)
        name_w = max(8, inner_w - 21)
        col_hdr = ("↓n " + "Name".ljust(name_w - 3))[:name_w] + "│ Size  │" + "Modify time".ljust(12)
        self.put(hdr_y, x0 + 1, col_hdr[:inner_w].ljust(inner_w), hdr)
        self.put(hdr_y, x0 + pw - 1, vert, core)
        rows = h - 4  # rows y0+2 .. y0+h-3 inclusive? top border y0, header y0+1, bottom y0+h-1
        if p.sel < p.off: p.off = p.sel
        if p.sel >= p.off + rows: p.off = p.sel - rows + 1
        p.off = max(0, min(p.off, max(0, len(p.entries) - rows)))
        for r in range(rows):
            idx = p.off + r
            yy = y0 + 2 + r
            self.put(yy, x0, vert, core)
            if idx < len(p.entries):
                e = p.entries[idx]
                selected = (idx == p.sel)
                attr = sel if (selected and active) else (rev if selected else core)
                if not selected:
                    if e["is_dir"]:
                        attr |= curses.A_BOLD
                    elif e.get("link"):
                        attr = self.th.fg_on("core", 180)
                    else:
                        # arquivos em verde (como no MC: filehighlight executable/media)
                        attr = self.th.fg_on("core", 114)
                name_space = name_w
                name = e["name"]
                if e.get("parent"):
                    name_disp = "/.."
                elif e["is_dir"]:
                    name_disp = "/" + name
                else:
                    name_disp = " " + name
                name_disp = name_disp[:name_space].ljust(name_space)
                if e.get("parent"):
                    size = "UP--DIR"
                elif e["is_dir"]:
                    size = "4096"
                elif e["size"] >= 1024 * 1024:
                    size = f"{round(e['size'] / (1024 * 1024))}M"
                else:
                    size = str(e["size"])
                size = size.rjust(7)[:7]
                if e.get("parent"):
                    tm = "            "
                else:
                    tm = time.strftime("%b %d %H:%M", time.localtime(e["mtime"]))
                rowtxt = name_disp + "│" + size + "│" + tm
                rowtxt = rowtxt[:inner_w].ljust(inner_w)
                self.put(yy, x0 + 1, rowtxt, attr)
            self.put(yy, x0 + pw - 1, vert, core)
        # linha de informacao do item selecionado (como o MC)
        info_y = y0 + h - 2
        self.put(info_y, x0, vert, core)
        se = p.selected()
        if se:
            info = "UP--DIR" if se.get("parent") else (" " + se["name"])
        else:
            info = ""
        self.put(info_y, x0 + 1, info[:inner_w].ljust(inner_w), core)
        self.put(info_y, x0 + pw - 1, vert, core)
        # borda inferior com espaco livre (como o MC: 250G / 476G (52%))
        by = y0 + h - 1
        self.put(by, x0, lb, core)
        free_txt = ""
        try:
            st = os.statvfs(p.cwd)
            units = st.f_frsize
            avail = st.f_bavail * units
            total = st.f_blocks * units
            if total > 0:
                if total >= 10 * 1024**3:
                    free_txt = f" {round(avail/1024**3)}G / {round(total/1024**3)}G ({round(100*avail/total)}%) "
                else:
                    free_txt = f" {round(avail/1024**2)}M / {round(total/1024**2)}M ({round(100*avail/total)}%) "
        except Exception:
            pass
        inner = pw - 2
        if free_txt:
            left = max(1, (inner - len(free_txt)) // 2)
            line = horiz * left + free_txt + horiz * max(0, inner - left - len(free_txt))
        else:
            line = horiz * inner
        self.put(by, x0 + 1, line[:inner].ljust(inner, horiz), core)
        self.put(by, x0 + pw - 1, rb, core)

    def draw(self):
        self.scr.erase()
        h, w = self.scr.getmaxyx()
        self.draw_chrome(h, w)
        ph = h - 3
        lw = w // 2
        rw = w - lw
        self.draw_panel(0, ph, lw, 0)
        self.draw_panel(1, ph, rw, lw)
        if self.confirm is not None:
            self.draw_confirm(h, w)
        elif self.choice is not None:
            self.draw_choice(h, w)
        elif self.worker is not None:
            self.draw_worker(h, w)
        elif self.demo is not None:
            self.draw_progress(h, w)
        elif self.msg is not None:
            self.draw_msg(h, w)
        if self.menu is not None:
            self.draw_menu(h, w)
        self.scr.refresh()

    def box(self, h, w, bh, bw, title, err=False):
        y = max(1, (h - bh) // 2)
        x = max(0, (w - bw) // 2)
        sec = "error" if err else "dialog"
        base = self.th.style(sec, "_default_")
        title_a = self.th.style(sec, "errdtitle" if err else "dtitle")
        lines = self.skin.get("Lines", {})
        ch = lambda k, d: lines.get(k, d) or d
        horiz, vert = ch("horiz", "─"), ch("vert", "│")
        lt, rt, lb, rb = ch("lefttop", "┌"), ch("righttop", "┐"), ch("leftbottom", "└"), ch("rightbottom", "┘")
        for yy in range(y, y + bh):
            self.put(yy, x, " " * bw, base)
        for yy in range(y + 1, y + bh - 1):
            self.put(yy, x, vert, base); self.put(yy, x + bw - 1, vert, base)
        self.put(y, x, lt, base); self.put(y, x + bw - 1, rt, base)
        self.put(y + bh - 1, x, lb, base); self.put(y + bh - 1, x + bw - 1, rb, base)
        inner = bw - 2
        if title:
            t = (" " + title + " ")
            t = t[:max(0, inner - 2)]
            # MC: titulo centralizado na borda superior: ─── Title ───
            left_n = max(0, (inner - len(t)) // 2)
            right_n = max(0, inner - left_n - len(t))
            self.put(y, x + 1, horiz * inner, base)
            self.put(y, x + 1 + left_n, t, title_a)
        else:
            self.put(y, x + 1, horiz * inner, base)
        return y, x, base

    def _dialog_colors(self, sec="dialog"):
        base = self.th.style(sec, "_default_")
        if sec == "error":
            return {"base": base,
                    "label": self.th.style("error", "errdhotnormal"),
                    "head": self.th.style("error", "errdtitle"),
                    "ok": self.th.style("error", "errdhotnormal"),
                    "warn": self.th.style("error", "errdhotnormal"),
                    "err": self.th.style("error", "errdtitle"),
                    "dim": base}
        return {"base": base,
                "label": self.th.fg_on("dialog", 88, bold=True),
                "head": self.th.fg_on("dialog", 130, bold=True),
                "ok": self.th.fg_on("dialog", 28, bold=True),
                "warn": self.th.fg_on("dialog", 130, bold=True),
                "err": self.th.fg_on("dialog", 160, bold=True),
                "dim": self.th.fg_on("dialog", 240)}

    @staticmethod
    def _severity(text):
        u = str(text).upper()
        if any(k in u for k in ("✖", "FALHOU", "FAIL", "TAMPER", "NAO CONFERE", "NÃO CONFERE", "ABORTADO")):
            return "err"
        if any(k in u for k in ("⚠", "AVISO", "CANCELAD")):
            return "warn"
        if (any(k in u for k in ("✔", "RESUMO: OK", "PASS", "CONCLU", "CONCLUÍ"))
                or " OK " in u or u.rstrip().endswith(" OK") or u.startswith("OK ")):
            return "ok"
        return None

    def _draw_styled_lines(self, y, x, lines, maxw, sec="dialog", base=None, start_row=1):
        col = self._dialog_colors(sec)
        base = base if base is not None else col["base"]
        for i, ln in enumerate(lines):
            yy = y + start_row + i
            if isinstance(ln, (tuple, list)):
                label = str(ln[0]) if len(ln) > 0 and ln[0] is not None else ""
                value = str(ln[1]) if len(ln) > 1 and ln[1] is not None else ""
                kind = ln[2] if len(ln) > 2 else None
                if kind == "head":
                    txt = (label + ": ") if label else ""
                    self.put(yy, x, txt[:maxw], col["head"])
                    if value:
                        self.put(yy, x + len(txt), value[:max(0, maxw - len(txt))], base)
                else:
                    val_attr = col.get(kind, base) if kind in ("ok", "warn", "err") else base
                    txt = label + ": " if label else ""
                    self.put(yy, x, txt[:maxw], col["label"] if label else base)
                    if value:
                        self.put(yy, x + len(txt), value[:max(0, maxw - len(txt))], val_attr)
            else:
                s = str(ln)
                sev = self._severity(s)
                val_attr = col.get(sev, base) if sev else base
                if ": " in s:
                    lab, rest = s.split(": ", 1)
                    if 0 < len(lab) <= 34 and not lab.startswith("  "):
                        lab_attr = col["label"]
                        if sev and (lab.upper() in ("AVISO", "ERRO", "RESUMO", "OK", "FALHOU", "CANCELADO")
                                    or lab[:1] in "✔⚠✖"):
                            lab_attr = val_attr
                        self.put(yy, x, (lab + ": ")[:maxw], lab_attr)
                        self.put(yy, x + len(lab) + 2, rest[:max(0, maxw - len(lab) - 2)], val_attr)
                        continue
                self.put(yy, x, s[:maxw], val_attr if sev else base)

    def draw_msg(self, h, w):
        title, lines, err = self.msg
        sec = "error" if err else "dialog"
        bw = min(w - 6, 80)
        bh = min(h - 4, len(lines) + 5)
        y, x, base = self.box(h, w, bh, bw, title, err)
        self._draw_styled_lines(y, x + 2, lines[:bh - 4], bw - 4, sec, base, start_row=1)
        btn = "[< OK >]"
        bx = x + max(1, (bw - len(btn)) // 2)
        self.put(y + bh - 2, bx, btn, self.th.style(sec, "dfocus" if sec == "dialog" else "errdfocus"))

    def draw_gauge(self, row, gx, gauge_len, frac, base, num=None, den=None):
        """Gauge idêntico ao lib/widget/gauge.c do MC: '[' + espacos na cor
        core.gauge (white;black) + espacos na cor do dialog + '] NNN%'."""
        if den:
            done, total = num, max(1, den)
            columns = int((2 * gauge_len * done / total + 1) // 2)
            percentage = int((200 * done / total + 1) // 2)
        else:
            frac = max(0.0, min(1.0, frac))
            columns = int(round(gauge_len * frac))
            percentage = int((200 * frac + 1) // 2)
        columns = max(0, min(gauge_len, columns))
        gspec = self.th.spec("core", "gauge").split(";")
        fg_g = parse_col(gspec[0] if len(gspec) > 0 else "")
        bg_g = parse_col(gspec[1] if len(gspec) > 1 else "")
        if bg_g < 0:
            bg_g = 0
        fill_attr = curses.color_pair(self.th.pair(fg_g, bg_g))
        self.put(row, gx, "[", base)
        self.put(row, gx + 1, " " * columns, fill_attr)
        self.put(row, gx + 1 + columns, " " * (gauge_len - columns), base)
        self.put(row, gx + 1 + gauge_len, f"] {percentage:3d}%", base)

    def draw_progress(self, h, w, data=None):
        d = data if data is not None else self.demo
        bw = min(w - 6, 74)
        bh = min(h - 4, 14)
        y, x, base = self.box(h, w, bh, bw, d["title"])
        inner = bw - 2
        cx = x + 2
        put = lambda row, txt, attr=base: self.put(y + row, cx, str(txt)[:inner - 2].ljust(inner - 2), attr)
        lines_ch = self.skin.get("Lines", {})
        horiz = lines_ch.get("horiz", "─") or "─"
        lm = lines_ch.get("leftmiddle", "├") or "├"
        rm = lines_ch.get("rightmiddle", "┤") or "┤"
        put(1, " Source")
        put(2, " " + d["src_file"])
        put(3, " Target")
        put(4, " " + d["tgt_file"])
        gx = x + 5
        gauge_len = max(20, inner - 12)
        # gauge do arquivo atual (como MC)
        self.draw_gauge(y + 5, gx, gauge_len, d["file_frac"], base, d.get("file_num"), d.get("file_den"))
        put(6, " " + d.get("eta_txt", ""))
        # hline Total: xx / yy (como MC em copia multi-arquivo)
        tot_txt = d.get("total_txt", "")
        if tot_txt:
            t = f" {tot_txt} "
            l = max(0, (inner - 2 - len(t)) // 2)
            r = max(0, inner - 2 - l - len(t))
            put(7, (horiz * l + t + horiz * r), base)
            self.draw_gauge(y + 8, gx, gauge_len, d["total_frac"], base, d.get("total_num"), d.get("total_den"))
            put(9, " " + d.get("files_txt", ""))
        else:
            put(7, horiz * (inner - 2), base)
        # separador interno com ├ ┤
        hy = y + 11
        self.put(hy, x, lm, base)
        self.put(hy, x + 1, horiz * inner, base)
        self.put(hy, x + bw - 1, rm, base)
        btn = d.get("buttons", "[ Skip ] [ Suspend ] [ Abort ]")
        bx = x + max(1, (bw - len(btn)) // 2)
        self.put(y + 12, bx, btn, base)
        put(10, d.get("hint", " DEMO visual — motor real na Fase 1 (sha256+xxh128, transcode, AAF)"))

    # ---------- worker real / escolhas / pager ----------
    def ask_confirm(self, title, lines, fn):
        self.msg = None; self.choice = None; self.confirm = None
        self.confirm = {"title": title, "lines": list(lines), "fn": fn}

    def draw_confirm(self, h, w):
        c = self.confirm
        lines = c["lines"]
        bw = min(w - 6, 86)
        bh = min(h - 4, len(lines) + 5)
        y, x, base = self.box(h, w, bh, bw, c["title"])
        self._draw_styled_lines(y, x + 2, lines[:bh - 4], bw - 4, "dialog", base, start_row=1)
        btn_ok = "[< OK >]"
        btn_no = "[ Cancel ]"
        bx = x + max(1, (bw - (len(btn_ok) + 4 + len(btn_no))) // 2)
        self.put(y + bh - 2, bx, btn_ok, self.th.style("dialog", "dfocus"))
        self.put(y + bh - 2, bx + len(btn_ok) + 4, btn_no,
                 self.th.style("dialog", "dhotnormal"))
        tip = "Enter/O = OK · Esc/C = Cancelar"
        self.put(y + bh - 3, x + max(1, (bw - len(tip)) // 2), tip, base)

    def draw_choice(self, h, w):
        c = self.choice
        opts = c["opts"]
        bw = min(w - 6, 74)
        bh = min(h - 4, len(opts) + 5)
        y, x, base = self.box(h, w, bh, bw, c["title"])
        hot = self.th.style("dialog", "dhotnormal")
        for i, (key, label, _fn) in enumerate(opts[:bh - 4]):
            ktag = "[Esc] " if key == "esc" else f"[{key.upper()}] "
            self.put(y + 1 + i, x + 2, ktag, hot if key != "esc" else base)
            self.put(y + 1 + i, x + 2 + len(ktag), label[:bw - 6 - len(ktag)], base)
        btn = "[ Esc cancela ]"
        self.put(y + bh - 2, x + max(1, (bw - len(btn)) // 2), btn, self.th.style("dialog", "dfocus"))

    def draw_worker(self, h, w):
        snap = self.sink.snapshot() if self.sink else {"bar": None, "stage": "", "lines": [], "last": ""}
        meta = self.worker_meta
        if snap["bar"] is None:
            # operacoes sem barra (doctor/status): caixa com ultimas linhas
            lines = snap["lines"][-10:]
            bw = min(w - 6, 84); bh = min(h - 4, max(8, len(lines) + 5))
            y, x, base = self.box(h, w, bh, bw, meta.get("title", "Executando"))
            self._draw_styled_lines(y, x + 2, lines[:bh - 4], bw - 4, "dialog", base, start_row=1)
            btn = "[ cancelando... ]" if is_cancelled() else "[ Cancelar (Esc) ]"
            self.put(y + bh - 2, x + max(1, (bw - len(btn)) // 2), btn, self.th.style("dialog", "dfocus"))
            return
        bar = snap["bar"]
        frac = bar["done"] / bar["total"] if bar["total"] else 0.0
        sp = bar.get("speed", 0.0)
        eta = bar.get("eta", 0.0)
        eta_txt = (f"Time left {_fmt_eta(eta)} ({_fmt_speed(sp, bar['unit'])})"
                   if sp > 0 else "iniciando...")
        work_total = meta.get("work_total") or 0
        if work_total:
            wunit = meta.get("work_unit", bar["unit"])
            cur = 0 if bar.get("state") == "ok" else bar["done"]
            done_total = min(work_total, snap.get("stage_done", 0.0) + cur)
            if wunit == "B":
                total_txt = f"Total: {_human(done_total)} / {_human(work_total)}"
            else:
                total_txt = f"Total: {int(done_total)} / {int(work_total)} {meta.get('work_label', 'itens')}"
            total_frac = done_total / work_total if work_total else 0.0
            total_num, total_den = done_total, work_total
        else:
            total_txt = snap["stage"] or bar["label"]
            total_frac, total_num, total_den = frac, 1, 1
        d = {
            "title": meta.get("title", "Ingest"),
            "src_file": meta.get("src", ""),
            "tgt_file": meta.get("dst", ""),
            "file_frac": frac, "file_num": None, "file_den": None,
            "eta_txt": eta_txt,
            "total_txt": total_txt,
            "total_frac": total_frac, "total_num": total_num, "total_den": total_den,
            "files_txt": f"{bar['label']}: {bar['done']}/{bar['total']} {bar['unit']}"
                         + (f" · {bar['extra']}" if bar.get("extra") else ""),
            "hint": " Cancelando... aguarde" if is_cancelled() else " " + snap["last"][:70],
            "buttons": "[ cancelando... aguarde ]" if is_cancelled() else "[ Cancelar (Esc) ]",
        }
        self.draw_progress(h, w, data=d)

    def refresh_panels(self):
        for p in self.panels:
            p.reload()

    def selected_dir(self, idx):
        p = self.panels[idx]
        e = p.selected()
        if e and e["is_dir"] and e["name"] not in ("..", "."):
            return (p.cwd / e["name"]).resolve()
        return p.cwd

    def resolve_day(self):
        for p in self.panels:
            if p.cwd.name.startswith("DAY_"):
                return p.cwd
        for p in self.panels:
            e = p.selected()
            if e and e["is_dir"] and e["name"].startswith("DAY_"):
                c = p.cwd / e["name"]
                if c.is_dir():
                    return c
        if self.day_hint and Path(self.day_hint).is_dir():
            return Path(self.day_hint)
        cands = set()
        for p in self.panels:
            try:
                for d in p.cwd.iterdir():
                    if d.is_dir() and d.name.startswith("DAY_"):
                        cands.add(d)
            except OSError:
                pass
        if len(cands) == 1:
            return next(iter(cands))
        return None

    def show_info(self, path: Path):
        try:
            st = path.stat()
        except OSError as e:
            self.msg = ("Info", [str(e)], True); return
        size_txt = f"{st.st_size} bytes ({st.st_size/1048576:.2f} MB)" if path.is_file() else "diretorio"
        lines = [
            ("Nome", path.name),
            ("Caminho", str(path)),
            ("Tipo", "diretorio" if path.is_dir() else "arquivo"),
            ("Tamanho", size_txt),
            ("Modificado", time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(st.st_mtime))),
        ]
        if path.is_file():
            try:
                r = subprocess.run(["ffprobe", "-v", "error", "-print_format", "json",
                                    "-show_format", "-show_streams", "--", str(path)],
                                   capture_output=True, text=True, timeout=10)
                info = json.loads(r.stdout) if r.stdout.strip() else {}
            except Exception as e:
                info = {}
            fmt = info.get("format") or {}
            streams = info.get("streams") or []
            if fmt:
                dur = float(fmt.get("duration") or 0)
                bps = int(fmt.get("bit_rate") or 0)
                hh = int(dur // 3600); mm = int((dur % 3600) // 60); ss = dur % 60
                lines += [("Duracao", f"{hh:02d}:{mm:02d}:{ss:06.3f}  ({dur:.2f}s)"),
                          ("Container", fmt.get("format_name", "?")),
                          ("Bitrate", f"{bps/1e6:.2f} Mbps" if bps else "?")]
                has_video = False
                for idx, s in enumerate(streams):
                    ct = s.get("codec_type")
                    if ct == "video" and not has_video:
                        has_video = True
                        rf = s.get("r_frame_rate", "?")
                        try:
                            a, b = rf.split("/"); fps = float(a) / float(b or 1)
                            fps_txt = f"{fps:.3f} fps ({rf})"
                        except Exception:
                            fps_txt = str(rf)
                        res = f"{s.get('width')}x{s.get('height')}"
                        tc = (s.get("tags") or {}).get("timecode") or (fmt.get("tags") or {}).get("timecode")
                        vb = int(s.get("bit_rate") or 0)
                        lines.append(("Video", f"{s.get('codec_name')} {s.get('profile') or ''}".strip(), "head"))
                        lines.append(("  Resolucao", f"{res} @ {fps_txt}"))
                        lines.append(("  Formato", f"pix_fmt {s.get('pix_fmt')} · {s.get('nb_frames','?')} frames"))
                        if vb:
                            lines.append(("  Bitrate video", f"{vb/1e6:.1f} Mbps"))
                        if tc:
                            lines.append(("  Timecode", str(tc)))
                        csp = [s.get(k) for k in ("color_space", "color_transfer", "color_primaries") if s.get(k)]
                        if csp:
                            lines.append(("  Color", "/".join(str(x) for x in csp)))
                    elif ct == "audio":
                        ab = s.get("bit_rate")
                        lines.append((f"Audio #{idx}",
                                      f"{s.get('codec_name')} {s.get('channels')}ch "
                                      f"{s.get('channel_layout') or ''} {s.get('sample_rate')} Hz"
                                      + (f" {int(ab)/1000:.0f} kbps" if ab else ""), "head"))
            else:
                lines.append(("Info", "(ffprobe nao reconheceu como midia)"))
        self.msg = (f"Info — {path.name}", lines, False)

    def auto_eject_source(self, src: Path):
        if not self.cfg.get("auto_eject", True):
            return None
        try:
            r = subprocess.run(["findmnt", "-no", "SOURCE,FSTYPE,TARGET", "--target", str(src)],
                               capture_output=True, text=True, timeout=5)
            rows = [l.split() for l in r.stdout.strip().splitlines() if l.strip()]
            if not rows or len(rows[0]) < 3:
                return None
            dev, fstype, target = rows[0][0], rows[0][1], rows[0][2]
            # so cartoes removiveis (FAT/exFAT) montados direto em MEDIA_ROOT/<label>
            if fstype not in ("vfat", "exfat", "msdos"):
                return None
            tp = Path(target)
            if tp.parent != icommon.MEDIA_ROOT:
                return None
            if tp.name.upper() == "AVID":
                return None
            r = subprocess.run(["udisksctl", "unmount", "-b", dev], capture_output=True, text=True, timeout=30)
            if r.returncode != 0:
                msg = (r.stderr or r.stdout).strip().splitlines()
                return [f"AVISO: nao consegui ejetar {dev}: {msg[-1][:80] if msg else 'erro'}"]
            for p in self.panels:
                try:
                    if tp == p.cwd or tp in p.cwd.parents:
                        p.cwd = icommon.MEDIA_ROOT if icommon.MEDIA_ROOT.is_dir() else Path.home()
                        p.reload()
                except Exception:
                    pass
            return [f"✔ Disco Ejetado: {dev} ({tp}) — pode retirar o cartao com seguranca"]
        except Exception:
            return None

    def start_worker(self, title, func, ns, src_desc, dst_desc, after=None, work=None):
        self.msg = None
        self.choice = None
        self.confirm = None
        self.cancelling = False
        clear_cancel()
        self.worker_meta = {"title": title, "src": str(src_desc), "dst": str(dst_desc),
                            "after": after, "t0": time.time()}
        if work:
            self.worker_meta.update(work)
        self.sink = TUISink()
        self.worker_result = [1]
        iui.set_sink(self.sink)

        def target():
            rc = 1
            try:
                rc = func(ns)
            except BaseException as e:
                self.sink.line(f"FALHOU: {e!r}")
            finally:
                self.worker_result[0] = rc
        self.worker = threading.Thread(target=target, daemon=True)
        self.worker.start()

    def poll_worker(self):
        if self.worker is None or self.worker.is_alive():
            return
        self.worker.join(timeout=1)
        rc = self.worker_result[0]
        self.worker = None
        self.cancelling = False
        clear_cancel()
        snap = self.sink.snapshot() if self.sink else {"lines": []}
        iui.set_sink(None)
        lines = snap["lines"][-18:] if snap["lines"] else []
        meta = self.worker_meta
        title = meta.get("title", "Ingest")
        extra = []
        if rc == 0 and meta.get("after"):
            try:
                extra = meta["after"](rc, snap) or []
            except Exception:
                extra = []
        self.refresh_panels()
        lines = list(lines) + list(extra)
        status = "OK" if rc == 0 else ("CANCELADO" if rc == 130 else "FALHOU")
        self.msg = (f"{title} — {status}",
                    lines or [("Concluido OK" if rc == 0 else "Cancelado/Falhou")],
                    rc not in (0, 130))

    def _do_copy(self):
        src = self.selected_dir(0)   # painel esquerdo = origem (cartao/audio/pasta)
        dst = self.panels[1].cwd     # painel direito = destino
        if not src.is_dir() or not dst.is_dir():
            self.msg = ("Copy", ["Painel esquerdo precisa ser a origem e o direito o destino."], True)
            return
        mirrors = []
        hd2 = self.cfg.get("hd2")
        if hd2 and Path(hd2).is_dir():
            try:
                if Path(hd2).resolve() != dst.resolve():
                    mirrors = [str(Path(hd2))]
            except Exception:
                pass
        kind = "audio" if icommon.media_kind_dir(src) == "audio" else "video"
        nfiles = total = nraw = 0
        try:
            files = icommon.list_files_recursive(src)
            nfiles = len(files)
            total = sum(p.stat().st_size for p in files)
            nraw = sum(1 for p in files if p.suffix.lower() in icommon.RAW_EXTS)
        except Exception:
            pass
        if dst.name.startswith("DAY_"):
            day_txt = str(dst); datetxt = dst.name.replace("DAY_", "")
        else:
            det, why = icommon.detect_date_from_sources([(kind, src)])
            day_txt = str(dst / f"DAY_{det}"); datetxt = f"{det} ({why})"
        ej = "LIGADO" if self.cfg.get("auto_eject", True) else "DESLIGADO"
        lines = [
            "Acao: Copy/Ingest - copiar TODOS os arquivos com checksum",
            f"Origem ({'audio' if kind == 'audio' else 'cartao'}/{src.name}): {src}",
            f"  {nfiles} arquivo(s), {_human(total)}" + (f", {nraw} RAW (so copia)" if nraw else ""),
            f"Destino HD1: {day_txt}",
            f"Data detectada: {datetxt}",
            f"HD2 (espelho): {mirrors[0] if mirrors else 'nenhum (skip)'}",
            "Checksum: sha256 + xxh128 obrigatorios; copia 100% verificada",
            f"Auto-eject apos OK: {ej} (so cartao removivel FAT/exFAT)",
        ]
        ns = argparse.Namespace(source=[str(src)], audio=None, dest=str(dst), day=None, date=None,
                                project=None, mirror=mirrors or None, then_transcode=False, profile="36",
                                avid=None, yes=True, dry_run=False, json=False, color=False, no_color=True)
        from ingestlib.copy_stage import run_copy

        def after(rc, snap):
            out_lines = []
            if rc == 0:
                try:
                    days = [d for d in dst.iterdir() if d.is_dir() and d.name.startswith("DAY_")]
                    if days:
                        self.day_hint = str(max(days, key=lambda d: d.stat().st_mtime))
                except OSError:
                    pass
                ejl = self.auto_eject_source(src)
                if ejl:
                    out_lines.extend(ejl)
            return out_lines

        def go():
            work = {"work_total": max(1, total) * (1 + len(mirrors)), "work_unit": "B",
                    "work_label": "bytes"}
            self.start_worker("Copy" + (" + HD2" if mirrors else ""), run_copy, ns, src,
                              dst if not mirrors else f"{dst}  +HD2:{mirrors[0]}", after=after, work=work)
        self.ask_confirm("Resumo — Copy/Ingest (F5)", lines, go)

    def _do_transcode(self):
        day = self.resolve_day()
        if not day:
            self.msg = ("Transcode", ["Selecione/navegue para uma pasta DAY_YYYY-MM-DD (ou copie um cartao primeiro)."], True)
            return
        cards = icommon.day_video_cards(day)
        clips = sum(len(icommon.list_video_files(icommon.resolve_card_dir(day, c))) for c in cards)
        adirs = icommon.day_audio_dirs(day)
        wavs = sum(len(list(d.glob("*.WAV"))) + len(list(d.glob("*.wav"))) for d in adirs)
        lines = ["Acao: Transcode do dia (video + audio externo)",
                 f"Dia: {day}",
                 f"Video: {len(cards)} cartao(oes), {clips} clipes -> DNxHD 36 MXF OP-Atom + ALE",
                 f"Audio externo: {len(adirs)} pasta(s), {wavs} WAV -> MXF OP-Atom (1/canal)",
                 f"Destino: {icommon.DEFAULT_AVID}/Avid MediaFiles/MXF/... + ALE",
                 "Retomavel: clipes/WAV ja prontos sao pulados; incompletos refeitos"]
        ns = argparse.Namespace(day=str(day), only_video=False, only_audio=False, profile="36",
                                project=None, avid=None, yes=True, json=False, color=False, no_color=True)
        from ingestlib.transcode_stage import run_transcode

        def go():
            work = {"work_total": clips + wavs, "work_unit": "item", "work_label": "itens"} if (clips + wavs) else None
            self.start_worker("Transcode", run_transcode, ns, day, "AVID (MXF/ALE)", work=work)
        self.ask_confirm("Resumo — Transcode (F6)", lines, go)

    def _do_aaf(self, quick=False):
        day = self.resolve_day()
        if not day:
            self.msg = ("AAF", ["Selecione/navegue para uma pasta DAY_YYYY-MM-DD."], True)
            return
        mode = "RAPIDO (--quick: pula sha256 dos originais)" if quick else "COMPLETO (sha256 de todos os originais)"
        lines = ["Acao: Gerar AAF syncmap + conferencia",
                 f"Dia: {day}",
                 f"Modo: {mode}",
                 "Confere: MXF/tamanho/UMID, ALE, MasterMobs/CompositionMob do AAF",
                 f"AAF: {icommon.DEFAULT_AVID}/ALE/{day.name}_syncmap.aaf"]
        ns = argparse.Namespace(day=str(day), quick=quick, avid=None, json=False, color=False, no_color=True)
        from ingestlib.aaf_stage import run_aaf

        def go():
            self.start_worker("AAF" + (" (rapido)" if quick else ""), run_aaf, ns, day, "AVID/ALE syncmap")
        self.ask_confirm("Resumo — AAF (F7)", lines, go)

    def _do_verify(self, full=False):
        day = self.resolve_day()
        if not day:
            self.msg = ("Verify", ["Selecione/navegue para uma pasta DAY_YYYY-MM-DD."], True)
            return
        mode = "FULL (sha256 de todos os originais, lento)" if full else "QUICK (tamanho/mtime + xxh128)"
        lines = ["Acao: reconferir copias do dia contra copy.json",
                 f"Dia: {day}",
                 f"Modo: {mode}",
                 "Le os arquivos do HD e compara com os hashes do receipt"]
        ns = argparse.Namespace(day=str(day), full=full, quick=not full, json=False, color=False, no_color=True)
        from ingestlib.verify_stage import run_verify

        def go():
            self.start_worker("Verify" + (" (full)" if full else " (quick)"), run_verify, ns, day, "copy.json")
        self.ask_confirm("Resumo — Verify (F8)", lines, go)

    def _do_status(self):
        day = self.resolve_day()
        lines = ["Acao: mostrar status do dia" if day else "Acao: mostrar status dos dias conhecidos",
                 f"Dia: {day if day else '(lista de dias conhecidos)'}",
                 "Mostra copy / transcode / audio / AAF"]
        ns = argparse.Namespace(day=str(day) if day else None, avid=None, json=False, color=False, no_color=True)
        from ingestlib.status_stage import run_status

        def go():
            self.start_worker("Status", run_status, ns, str(day) if day else "dias conhecidos", "")
        self.ask_confirm("Resumo — Status", lines, go)

    def _do_doctor(self):
        lines = ["Acao: Doctor", "Checa ffmpeg/ffprobe/raw2bmx/libs/aaf2/libxxhash, SSD AVID, discos e caminhos dos dias"]
        ns = argparse.Namespace(color=False, no_color=True)
        from ingestlib.doctor import run_doctor

        def go():
            self.start_worker("Doctor", run_doctor, ns, "dependencias/discos/dias", "")
        self.ask_confirm("Resumo — Doctor (F2)", lines, go)

    def open_choice(self, title, opts):
        self.choice = {"title": title, "opts": opts}

    def _set_cfg_hd2(self, path):
        self.cfg["hd2"] = path
        self._save_cfg()
        self.msg = ("Opcoes", [f"HD2 (espelho) = {path or 'nenhum (sem espelho)'}",
                               "A copia fara HD1 (cartao->HD1 com checksum) e depois HD1->HD2."], False)

    def _toggle_auto_eject(self):
        self.cfg["auto_eject"] = not bool(self.cfg.get("auto_eject", True))
        self._save_cfg()
        self.msg = ("Opcoes", [f"Auto-eject apos checksum: {'LIGADO' if self.cfg['auto_eject'] else 'DESLIGADO'}"], False)

    def _copy_options(self):
        opts = [("n", "Nenhum HD2 (sem espelho)", lambda: self._set_cfg_hd2(None))]
        base = icommon.MEDIA_ROOT
        if base.is_dir():
            disks = sorted([p for p in base.iterdir()
                            if p.is_dir() and p.name.upper() != "AVID"], key=lambda p: p.name)
            for i, d in enumerate(disks[:8], 1):
                mark = " (atual)" if str(self.cfg.get("hd2")) == str(d) else ""
                opts.append((str(i), f"HD2: {d}{mark}", lambda d=d: self._set_cfg_hd2(str(d))))
        ej = "LIGADO" if self.cfg.get("auto_eject", True) else "DESLIGADO"
        opts.append(("a", f"Alternar auto-eject (agora: {ej})", self._toggle_auto_eject))
        opts.append(("esc", "Cancelar", lambda: None))
        return opts

    def suspend_run(self, cmd):
        curses.def_prog_mode()
        curses.endwin()
        try:
            subprocess.run(cmd)
        except Exception:
            pass
        try:
            curses.reset_prog_mode()
            self.scr.keypad(True)
            self.scr.timeout(100)
            self.scr.clear()
            curses.curs_set(0)
        except Exception:
            pass

    def open_file(self, path: Path):
        ext = path.suffix.lower()
        media = {".mov", ".mp4", ".m4v", ".mkv", ".avi", ".webm", ".wmv", ".flv", ".mpg", ".mpeg",
                 ".mxf", ".ts", ".m2ts", ".mp3", ".wav", ".flac", ".aac", ".m4a", ".ogg", ".opus"}
        if ext in media and (path.is_file()):
            self.suspend_run(["mpv", "--", str(path)])
        elif path.is_file():
            try:
                subprocess.Popen(["xdg-open", str(path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except Exception as e:
                self.msg = ("Abrir", [str(e)], True)

    EDIT_EXTS = {
        ".txt", ".md", ".markdown", ".rst", ".org", ".log", ".csv", ".tsv", ".nfo",
        ".json", ".yaml", ".yml", ".toml", ".ini", ".conf", ".cfg", ".env",
        ".xml", ".html", ".htm", ".css", ".scss", ".js", ".jsx", ".ts", ".tsx",
        ".py", ".sh", ".bash", ".zsh", ".c", ".h", ".cpp", ".hpp", ".rs", ".go",
        ".java", ".sql", ".ale", ".srt", ".vtt", ".tex", ".lua",
    }
    OPENDOC_EXTS = {".pdf", ".docx", ".doc", ".odt", ".rtf", ".xlsx", ".xls", ".pptx", ".ods", ".odp"}

    def edit_file(self, path: Path):
        ext = path.suffix.lower()
        self.msg = None
        if ext in self.OPENDOC_EXTS:
            try:
                subprocess.Popen(["xdg-open", str(path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except Exception as e:
                self.msg = ("Editar", [str(e)], True)
            return
        if ext not in self.EDIT_EXTS:
            self.msg = ("Editar", [
                "F4 so edita documentos de texto (txt, md, html, json, ale, ...).",
                f"'{path.name}' ({ext or 'sem extensao'}) nao e documento editavel.",
                "Use Enter para abrir com mpv/xdg-open ou i para ver a informacao.",
            ], False)
            return
        try:
            if b"\x00" in path.read_bytes()[:4096]:
                self.msg = ("Editar", [f"'{path.name}' parece binario — nao vou abrir no editor."], False)
                return
        except OSError as e:
            self.msg = ("Editar", [str(e)], True)
            return
        ed = os.environ.get("EDITOR") or "vi"
        self.suspend_run([ed, str(path)])

    def view_file(self, path: Path):
        try:
            data = path.read_bytes()[:2_000_000]
        except OSError as e:
            self.msg = ("Ver", [str(e)], True); return
        if b"\x00" in data:
            self.msg = ("Ver", ["Arquivo binario — Enter abre com mpv/xdg-open, F4 edita."], False); return
        lines = data.decode("utf-8", "replace").splitlines()
        off = 0
        while True:
            self.scr.erase()
            h, w = self.scr.getmaxyx()
            core = self.th.style("core", "_default_")
            hdr = self.th.style("core", "header")
            sb = self.th.style("statusbar", "_default_")
            for y in range(h):
                self.put(y, 0, " " * w, core)
            title = f" {path}"
            self.put(0, 0, title[:w - 1], hdr)
            rows = h - 2
            for i in range(rows):
                if off + i >= len(lines):
                    break
                txt = f"{off+i+1:5d} {lines[off+i]}".replace("\t", "    ")
                self.put(1 + i, 0, txt[:w - 1], core)
            st = f" {path.name} · {len(lines)} linhas · setas/PgUp/PgDn/Home/End · q/Esc sai"
            self.put(h - 1, 0, st[:w - 1].ljust(w - 1), sb)
            self.scr.refresh()
            k = self.scr.getch()
            if k == -1:
                continue
            if k in (ord('q'), 27):
                break
            if k in (curses.KEY_DOWN, ord('j')):
                off = min(max(0, len(lines) - 1), off + 1)
            elif k in (curses.KEY_UP, ord('k')):
                off = max(0, off - 1)
            elif k == curses.KEY_NPAGE:
                off = min(max(0, len(lines) - 1), off + rows)
            elif k == curses.KEY_PPAGE:
                off = max(0, off - rows)
            elif k == curses.KEY_HOME:
                off = 0
            elif k == curses.KEY_END:
                off = max(0, len(lines) - rows)
            elif k == 27:
                break

    # ---------- demo F5 (layout Copy do MC) ----------
    def _mc_dialog(self, title, src_file, tgt_file, file_frac, eta_txt, total_txt,
                   total_frac, files_txt, file_num=None, file_den=None,
                   total_num=None, total_den=None):
        return {"title": title, "src_file": src_file, "tgt_file": tgt_file,
                "file_frac": file_frac, "file_num": file_num, "file_den": file_den,
                "eta_txt": eta_txt, "total_txt": total_txt, "total_frac": total_frac,
                "total_num": total_num, "total_den": total_den, "files_txt": files_txt}

    def start_demo(self):
        p = self.panels[0]
        e = p.selected()
        origin = (p.cwd / e["name"]) if (e and e["is_dir"] and e["name"] not in ("..", ".")) else p.cwd
        dest = self.panels[1].cwd
        card = origin.name if origin.name else "A001"
        date = time.strftime("%Y-%m-%d")
        self.demo = {
            "_st": self._mc_dialog("Copy", "", "", 0.0, "", "", 0.0, ""),
            "t0": time.time(), "origin": origin, "dest": dest / f"DAY_{date}",
            "card": card, "dur": [4.5, 3.0, 2.0],
        }

    def update_demo(self):
        d = self.demo
        if d is None:
            return
        el = time.time() - d["t0"]
        b1, b2, b3 = d["dur"]
        card = d["card"]
        o, dst = d["origin"], d["dest"]
        if el < b1:
            p = el / b1
            idx = min(48, int(p * 48) + 1)
            fname = f"{card}_0221{idx:04d}_C{idx:03d}.mov"
            ff = (p * 48) % 1.0 if idx < 48 else 1.0
            tdone = 63.8e9 * p
            s = self._mc_dialog(
                "Copy",
                str(o / fname) if (o / fname).exists() else str(o / fname),
                str(dst / card / fname), ff,
                f"Time left 00:{max(0, int((1-p)*22)):02d} (73.5 MB/s)",
                f"Total: {round(tdone/1e9,1)}G / 63.8G", p,
                f"Files processed: {idx} / 48", None, None, int(tdone), 63800000000)
            d.update(s)
        elif el < b1 + b2:
            p = (el - b1) / b2
            idx = min(48, int(p * 48) + 1)
            clip = f"{card}_0221{idx:04d}_C{idx:03d}"
            ff = (p * 48) % 1.0 if idx < 48 else 1.0
            s = self._mc_dialog(
                "Transcode", str(o / (clip + ".mov")),
                f"{icommon.DEFAULT_AVID}/Avid MediaFiles/MXF/20261219/V01_{clip}.mxf", ff,
                f"Time left 00:{max(0, int((1-p)*9)):02d} (0.05 clipes/s)",
                f"Total: {int(p*48)} / 48 clipes", p,
                f"Files processed: {idx} / 48", None, None, int(p*48), 48)
            d.update(s)
        elif el < b1 + b2 + b3:
            p = (el - b1 - b2) / b3
            idx = min(83, int(p * 83) + 1)
            wav = f"210226_{idx:03d}.WAV"
            ff = (p * 83) % 1.0 if idx < 83 else 1.0
            s = self._mc_dialog(
                "Audio", str(dst / "AUDIO" / "210226" / wav),
                f"{icommon.DEFAULT_AVID}/Avid MediaFiles/MXF/20261219/A01_210226_{idx:03d}.mxf", ff,
                f"Time left 00:{max(0, int((1-p)*6)):02d} (1.4 WAV/s)",
                f"Total: {int(p*83)} / 83 WAV", p,
                f"Files processed: {idx} / 83", None, None, int(p*83), 83)
            d.update(s)
        else:
            self.demo = None
            self.msg = ("Ingest (DEMO)", [
                "TUDO PRONTO · CARD OK — pode ejetar",
                "",
                "92 clipes · 276 MXF vídeo · 83 WAV · 266 MXF áudio · 4 avisos · 0 erros",
                "Copia 100% verificada (sha256+xxh128) · transcode OK · AAF gerado",
                "",
            ], False)

    # ---------- navegação ----------
    def prompt_input(self, label):
        buf = ""
        h, w = self.scr.getmaxyx()
        sb = self.th.style("statusbar", "_default_")
        while True:
            self.put(h - 1, 0, (" " + label + ": " + buf + "_")[:w - 1].ljust(w - 1), sb)
            self.scr.refresh()
            k = self.scr.getch()
            if k == -1:
                continue
            if k in (10, 13, curses.KEY_ENTER):
                return buf
            if k == 27:
                return None
            if k in (curses.KEY_BACKSPACE, 127, 8):
                buf = buf[:-1]
            elif 32 <= k < 127:
                buf += chr(k)
            elif k == curses.KEY_RESIZE:
                h, w = self.scr.getmaxyx()

    def _search_match(self, p, ql, start):
        n = len(p.entries)
        if not n or not ql:
            return None
        # prioridade: prefixo; senao contem; comeca depois da selecao original e da a volta
        for mode in ("prefix", "contains"):
            for i in range(1, n + 1):
                idx = (start + i) % n
                e = p.entries[idx]
                if e["name"] in ("..", "."):
                    continue
                nm = e["name"].lower()
                if (mode == "prefix" and nm.startswith(ql)) or (mode == "contains" and ql in nm):
                    return idx
        return None

    def do_search(self):
        p = self.panels[self.active]
        orig_sel, orig_off = p.sel, p.off
        buf = ""
        h, w = self.scr.getmaxyx()
        sb = self.th.style("statusbar", "_default_")
        while True:
            ql = buf.lower()
            matched = False
            if not buf:
                p.sel, p.off = orig_sel, orig_off
            else:
                idx = self._search_match(p, ql, orig_sel)
                if idx is not None:
                    p.sel = idx
                    matched = True
            p.fix()
            self.draw()
            h, w = self.scr.getmaxyx()
            cur = p.selected()
            if buf and not matched:
                tail = f"  (nada encontrado em {p.cwd.name})"
            elif matched:
                tail = f"  → {cur['name'] if cur else ''}"
            else:
                tail = "  (nao recursivo — pasta atual)"
            line = f" /{buf}_  Enter aceita · Esc cancela · Backspace apaga{tail}"
            self.put(h - 1, 0, line[:w - 1].ljust(w - 1), sb)
            self.scr.refresh()
            k = self.scr.getch()
            if k == -1:
                continue
            if k in (10, 13, curses.KEY_ENTER):
                return
            if k == 27:
                p.sel, p.off = orig_sel, orig_off
                return
            if k in (curses.KEY_BACKSPACE, 127, 8):
                buf = buf[:-1]
            elif 32 <= k < 127:
                buf += chr(k)
            elif k == curses.KEY_RESIZE:
                h, w = self.scr.getmaxyx()

    def _panel_cmd(self, idx, action):
        p = self.panels[idx]
        if action == "up":
            p.up()
        elif action == "enter":
            e = p.selected()
            if e and e["is_dir"]:
                p.enter()
        elif action == "reload":
            p.reload()
        elif action == "info":
            e = p.selected()
            if e:
                self.show_info(p.cwd / e["name"])

    def _show_help(self):
        self.msg = ("Ajuda — ingest-ui", [
            "Setas ↑↓/PgUp/PgDn/Home/End · ← sobe pasta · → entra · Tab troca painel · Backspace sobe",
            "Enter entra pasta / abre (video/audio=mpv, resto=xdg-open)",
            "/ = pesquisar na pasta atual (incremental: seleciona enquanto digita; Esc restaura)",
            "i = info do arquivo (duracao, fps, codec, resolucao, audio, TC...)",
            "H = opcoes de copia: HD2 espelho (opcional) e auto-eject liga/desliga",
            "TODA acao mostra RESUMO antes: Enter/O = OK · Esc/C = Cancelar",
            "F5 Copy sha256+xxh128 (se HD2: HD1 verificado -> HD2)",
            "F6 Transcode · F7 AAF (completo/rapido) · F8 Verify (quick/full) · F9 menu (Status, Doctor...)",
            "Menu superior: F9 abre, setas navegam, Enter executa, Esc fecha; clique do mouse tambem funciona",
            "Durante a execucao: Esc ou C = Cancelar (progresso salvo; F5/F6 retomam incompletos)",
            "F3 viewer · F4 edita so documentos de texto (txt, md, html, json...) · F1 Ajuda · F10 sai",
        ], False)

    def _open_aaf_choice(self):
        self.open_choice("AAF syncmap do dia", [
            ("f", "Completo — sha256 de todos os originais (lento)", lambda: self._do_aaf(False)),
            ("q", "Rapido (--quick) — so existencia/tamanho dos originais", lambda: self._do_aaf(True)),
            ("esc", "Cancelar", lambda: None),
        ])

    def _open_verify_choice(self):
        self.open_choice("Verify — reconferir copias do dia", [
            ("q", "Quick (default) — tamanho/mtime + xxh128", lambda: self._do_verify(False)),
            ("f", "Full — sha256 de todos os originais (lento)", lambda: self._do_verify(True)),
            ("esc", "Cancelar", lambda: None),
        ])

    def _open_copy_options(self):
        self.open_choice("Opcoes de copia — HD2 (espelho) / auto-eject", self._copy_options())

    def _menu_defs(self):
        return [
            ("Left", [
                ("Ir para a pasta mae", "←", lambda: self._panel_cmd(0, "up")),
                ("Entrar na pasta", "→", lambda: self._panel_cmd(0, "enter")),
                ("Recarregar painel esquerdo", "", lambda: self._panel_cmd(0, "reload")),
                ("Info do arquivo", "i", lambda: self._panel_cmd(0, "info")),
            ]),
            ("File", [
                ("Copy / Ingest", "F5", self._do_copy),
                ("Transcode", "F6", self._do_transcode),
                ("Gerar AAF syncmap...", "F7", self._open_aaf_choice),
                ("Verify...", "F8", self._open_verify_choice),
                ("Status", "", self._do_status),
                ("Doctor", "F2", self._do_doctor),
                ("Opcoes de copia (HD2 / eject)", "H", self._open_copy_options),
                ("Sair", "F10", self._menu_quit),
            ]),
            ("Command", [
                ("Copy / Ingest", "F5", self._do_copy),
                ("Transcode", "F6", self._do_transcode),
                ("Gerar AAF syncmap...", "F7", self._open_aaf_choice),
                ("Verify...", "F8", self._open_verify_choice),
                ("Status", "", self._do_status),
                ("Doctor", "F2", self._do_doctor),
                ("Info do arquivo", "i", lambda: self._panel_cmd(self.active, "info")),
                ("Pesquisar na pasta", "/", self.do_search),
            ]),
            ("Options", [
                ("Opcoes de copia (HD2 / eject)", "H", self._open_copy_options),
                ("Ajuda", "F1", self._show_help),
            ]),
            ("Right", [
                ("Ir para a pasta mae", "←", lambda: self._panel_cmd(1, "up")),
                ("Entrar na pasta", "→", lambda: self._panel_cmd(1, "enter")),
                ("Recarregar painel direito", "", lambda: self._panel_cmd(1, "reload")),
                ("Info do arquivo", "i", lambda: self._panel_cmd(1, "info")),
            ]),
        ]

    def _menu_quit(self):
        self.running = False

    def _activate_menu_item(self, idx, sel):
        try:
            items = self._menu_defs()[idx][1]
        except Exception:
            self.menu = None
            return
        self.menu = None
        if 0 <= sel < len(items):
            try:
                items[sel][2]()
            except Exception as e:
                self.msg = ("Menu", [str(e)], True)

    def _handle_menu_key(self, k):
        if self.menu is None:
            return
        menus = self._menu_defs()
        idx = self.menu["idx"]
        sel = self.menu["sel"]
        items = menus[idx][1]
        if k in (27, ord('q'), ord('Q'), curses.KEY_F9):
            self.menu = None
        elif k in (curses.KEY_LEFT, curses.KEY_RIGHT):
            step = -1 if k == curses.KEY_LEFT else 1
            self.menu = {"idx": (idx + step) % len(menus), "sel": 0}
        elif k in (curses.KEY_UP, ord('k')):
            self.menu["sel"] = (sel - 1) % max(1, len(items))
        elif k in (curses.KEY_DOWN, ord('j')):
            self.menu["sel"] = (sel + 1) % max(1, len(items))
        elif k == curses.KEY_HOME:
            self.menu["sel"] = 0
        elif k == curses.KEY_END:
            self.menu["sel"] = max(0, len(items) - 1)
        elif k in (10, 13, curses.KEY_ENTER, 32):
            self._activate_menu_item(idx, sel)

    def draw_menu(self, h, w):
        menus = self._menu_defs()
        if not self.menu or not (0 <= self.menu.get("idx", -1) < len(menus)):
            return
        idx = self.menu["idx"]
        sel = self.menu["sel"]
        _title, items = menus[idx]
        if not items:
            return
        base = self.th.style("menu", "_default_")
        selattr = self.th.style("menu", "menusel")
        mw = max(24, max(len(lab) + (len(kt) + 2 if kt else 0) for lab, kt, _ in items) + 5)
        mw = min(mw, w - 4)
        bx = self.menu_title_hits[idx][0] if idx < len(self.menu_title_hits) else 1
        bx = max(0, min(bx, w - mw - 1))
        by = 1
        bh = len(items) + 2
        for yy in range(by, by + bh):
            self.put(yy, bx, " " * mw, base)
        self.put(by, bx, "┌" + "─" * (mw - 2) + "┐", base)
        self.put(by + bh - 1, bx, "└" + "─" * (mw - 2) + "┘", base)
        for yy in range(by + 1, by + bh - 1):
            self.put(yy, bx, "│", base)
            self.put(yy, bx + mw - 1, "│", base)
        for i, (lab, kt, _fn) in enumerate(items):
            y = by + 1 + i
            attr = selattr if i == sel else base
            self.put(y, bx + 1, " " * (mw - 2), attr)
            self.put(y, bx + 2, lab[:mw - 4], attr)
            if kt:
                keytxt = " " + kt + " "
                kx = bx + mw - 1 - len(keytxt)
                if kx > bx + 2 + len(lab) + 1:
                    self.put(y, kx, keytxt, attr)
        self.menu_rect = (bx, by, mw, bh)

    def handle_mouse(self):
        try:
            _id, mx, my, _z, bstate = curses.getmouse()
        except curses.error:
            return
        if not (bstate & curses.BUTTON1_CLICKED):
            return
        if self.worker is not None or self.confirm is not None or self.choice is not None or self.msg is not None:
            return
        if my == 0 and self.menu_title_hits:
            for x0, x1, mi in self.menu_title_hits:
                if x0 <= mx <= x1:
                    if self.menu and self.menu.get("idx") == mi:
                        self.menu = None
                    else:
                        self.menu = {"idx": mi, "sel": 0}
                    return
        if self.menu is None:
            return
        bx, by, mw, bh = self.menu_rect
        if bx <= mx < bx + mw and by < my < by + bh - 1:
            self._activate_menu_item(self.menu["idx"], my - (by + 1))
        else:
            self.menu = None

    def handle_key(self, k):
        if self.worker is not None:
            if k in (27, ord('c'), ord('C')) and not is_cancelled():
                request_cancel()
                self.cancelling = True
            return
        if self.menu is not None:
            self._handle_menu_key(k)
            return
        if self.confirm is not None:
            if k in (10, 13, 32, ord('o'), ord('O')):
                fn = self.confirm["fn"]
                self.confirm = None
                fn()
            elif k in (27, ord('c'), ord('C'), ord('n'), ord('N')):
                self.confirm = None
            return
        if self.choice is not None:
            if k == 27:
                self.choice = None
                return
            ch = chr(k).lower() if 0 <= k < 256 else ""
            for key, label, fn in self.choice["opts"]:
                if key == ch or (key == "esc" and k == 27):
                    self.choice = None
                    fn()
                    return
            return
        if self.msg is not None:
            self.msg = None
            return
        p = self.panels[self.active]
        if k == curses.KEY_LEFT:
            p.up()
        elif k == curses.KEY_RIGHT:
            e = p.selected()
            if e and e["is_dir"]:
                p.enter()
        elif k in (ord('i'), ord('I')):
            e = p.selected()
            if e:
                self.show_info(p.cwd / e["name"])
        elif k in (ord('h'), ord('H')):
            self._open_copy_options()
        elif k == ord('/'):
            self.do_search()
        elif k in (curses.KEY_UP, ord('k')):
            p.sel -= 1; p.fix()
        elif k in (curses.KEY_DOWN, ord('j')):
            p.sel += 1; p.fix()
        elif k == curses.KEY_PPAGE:
            p.sel -= 20; p.fix()
        elif k == curses.KEY_NPAGE:
            p.sel += 20; p.fix()
        elif k == curses.KEY_HOME:
            p.sel = 0; p.fix()
        elif k == curses.KEY_END:
            p.sel = len(p.entries) - 1; p.fix()
        elif k == 9:  # Tab
            self.active = 1 - self.active
        elif k in (10, 13, curses.KEY_ENTER):
            if not p.enter():
                e = p.selected()
                if e:
                    path = p.cwd / e["name"]
                    self.open_file(path)
        elif k in (curses.KEY_BACKSPACE, 127, 8):
            p.up()
        elif k == curses.KEY_F1:
            self._show_help()
        elif k == curses.KEY_F2:
            self._do_doctor()
        elif k == curses.KEY_F3:
            e = p.selected()
            if e and not e["is_dir"]:
                self.view_file(p.cwd / e["name"])
            elif e and e["is_dir"]:
                self.msg = ("Ver", ["Selecione um arquivo de texto (nao pasta)."], False)
        elif k == curses.KEY_F4:
            e = p.selected()
            if e and not e["is_dir"]:
                self.edit_file(p.cwd / e["name"])
            else:
                self.msg = ("Editar", ["Selecione um arquivo."], False)
        elif k == curses.KEY_F5:
            self._do_copy()
        elif k == curses.KEY_F6:
            self._do_transcode()
        elif k == curses.KEY_F7:
            self._open_aaf_choice()
        elif k == curses.KEY_F8:
            self._open_verify_choice()
        elif k == curses.KEY_F9:
            self.menu = {"idx": 0, "sel": 0}
        elif k == curses.KEY_F10 or k in (ord('q'),):
            self.running = False
        elif k == curses.KEY_RESIZE:
            curses.update_lines_cols()

    def run(self):
        while self.running:
            try:
                self.poll_worker()
                self.draw()
                k = self.scr.getch()
                if k != -1:
                    if k == curses.KEY_MOUSE:
                        self.handle_mouse()
                    else:
                        self.handle_key(k)
            except KeyboardInterrupt:
                self.running = False
        return 0


def main():
    import argparse
    ap = argparse.ArgumentParser(description="ingest-ui (protótipo visual MC-like)")
    ap.add_argument("left", nargs="?", help="pasta origem (painel esquerdo)")
    ap.add_argument("right", nargs="?", help="pasta destino (painel direito)")
    args = ap.parse_args()
    base = icommon.MEDIA_ROOT if icommon.MEDIA_ROOT.is_dir() else Path.cwd()
    left = Path(args.left).expanduser() if args.left else base
    right = Path(args.right).expanduser() if args.right else base
    os.environ.setdefault("ESCDELAY", "25")
    return curses.wrapper(lambda scr: IngestUI(scr, left, right).run())


if __name__ == "__main__":
    try:
        sys.exit(main() or 0)
    except KeyboardInterrupt:
        sys.exit(130)
