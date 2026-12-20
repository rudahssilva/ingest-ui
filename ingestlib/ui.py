"""UI terminal: cores ANSI, caixas, barras estilo IDrive, log em arquivo."""
from __future__ import annotations
import os, shutil, sys, time

from . import i18n

USE_COLOR = sys.stdout.isatty() and not os.environ.get("NO_COLOR")
INLINE = sys.stdout.isatty() or os.environ.get("INGEST_FORCE_TUI") == "1"
JSON_OUT = False
_INLINE_ACTIVE = False
_SINK = None


def set_sink(sink):
    global _SINK
    _SINK = sink


_ANSI = {
    "reset": "\x1b[0m", "bold": "\x1b[1m", "dim": "\x1b[2m", "italic": "\x1b[3m",
    "red": "\x1b[31m", "green": "\x1b[32m", "yellow": "\x1b[33m", "blue": "\x1b[34m",
    "magenta": "\x1b[35m", "cyan": "\x1b[36m", "white": "\x1b[37m", "gray": "\x1b[90m",
    "bred": "\x1b[91m", "bgreen": "\x1b[92m", "byellow": "\x1b[93m", "bblue": "\x1b[94m",
    "bcyan": "\x1b[96m", "bmagenta": "\x1b[95m",
}


def colorize(text, *styles):
    if not USE_COLOR:
        return str(text)
    codes = "".join(_ANSI.get(s, "") for s in styles)
    return codes + str(text) + _ANSI["reset"]


def term_width(default=100):
    try:
        return shutil.get_terminal_size((default, 24)).columns
    except Exception:
        return default


def clear_inline():
    global _INLINE_ACTIVE
    if _INLINE_ACTIVE and INLINE:
        sys.stdout.write("\r\x1b[2K")
        sys.stdout.flush()
        _INLINE_ACTIVE = False


class Log:
    def __init__(self, path=None, echo=True):
        self.fh = None
        self.echo = echo
        if path:
            from pathlib import Path
            path = Path(path)
            path.parent.mkdir(parents=True, exist_ok=True)
            self.fh = open(path, "a", encoding="utf-8", buffering=1)

    def record(self, msg=""):
        if self.fh:
            self.fh.write(str(msg) + "\n")
            self.fh.flush()

    def line(self, msg="", console=True, style=None):
        msg = i18n.localize_output(msg)
        text = colorize(msg, *style) if style else msg
        if console and self.echo:
            if _SINK is not None:
                _SINK.line(text)
            else:
                clear_inline()
                print(text, flush=True)
        self.record(msg)

    def close(self):
        if self.fh:
            try:
                self.fh.close()
            except Exception:
                pass
            self.fh = None


def print_box(log, title, rows, color="cyan", console=True):
    """rows = [(label, value) | (None, texto)]"""
    if _SINK is not None:
        _SINK.box(title, rows, color)
        return
    plain_rows = []
    for k, v in rows:
        plain_rows.append(str(v) if k is None else f"{k}: {v}")
    width = max([len(title) + 2] + [len(r) + 2 for r in plain_rows])
    width = max(30, min(width, term_width() - 2))
    log.line(colorize("╭" + "─" * width + "╮", color), console=console)
    t = title[:width - 2].ljust(width - 2)
    log.line(colorize("│ ", color) + colorize(t, "bold", color) + colorize(" │", color), console=console)
    log.line(colorize("├" + "─" * width + "┤", color), console=console)
    for (k, v), plain in zip(rows, plain_rows):
        if k is None:
            txt = plain[:width - 2]
            pad = " " * max(0, width - 2 - len(txt))
            log.line(colorize("│ ", color) + colorize(txt, "bold", color) + pad + colorize(" │", color), console=console)
        else:
            kk = str(k); vv = str(v)
            maxv = max(0, width - 2 - len(kk) - 2)
            vv2 = vv[:maxv]
            pad = " " * max(0, width - 2 - (len(kk) + 2 + len(vv2)))
            log.line(colorize("│ ", color) + colorize(kk + ":", "bold", "cyan") + " " +
                     colorize(vv2, "white") + pad + colorize(" │", color), console=console)
    log.line(colorize("╰" + "─" * width + "╯", color), console=console)


def stage_banner(log, text, color="cyan"):
    log.line("")
    log.line(colorize("━━━ " + text + " ━━━", "bold", color))


class Bar:
    def __init__(self, log, label, total, unit="B", color="cyan"):
        self.log = log
        self.label = label
        self.total = max(1, int(total))
        self.unit = unit
        self.color = color
        self.start = time.time()
        self.last = 0.0
        self.done = 0
        self.finished = False

    def _plain(self, done, extra=""):
        done = max(0, min(int(done), self.total))
        pct = done * 100.0 / self.total
        cols = term_width()
        width = max(8, min(34, cols - 62))
        filled = int(round(width * pct / 100.0))
        bar = "█" * filled + "░" * (width - filled)
        elapsed = max(1e-6, time.time() - self.start)
        speed = done / elapsed
        if self.unit == "B":
            from .common import human
            info = f"{human(done)}/{human(self.total)} {human(speed)}/s"
        else:
            sp = f"{speed:.1f}" if speed < 10 else f"{speed:.0f}"
            info = f"{done}/{self.total} {self.unit}  {sp}/{self.unit}/s"
        eta = (self.total - done) / speed if speed > 0 else 0
        if done >= self.total:
            etas = "00:00"
        elif eta < 3600:
            etas = f"{int(eta//60):02d}:{int(eta%60):02d}"
        else:
            etas = f"{int(eta//3600)}h{int((eta%3600)//60):02d}"
        plain = f"{self.label} [{bar}] {pct:3.0f}% {info} ETA {etas}"
        if extra:
            plain += f"  {extra}"
        if len(plain) > cols - 1:
            plain = plain[:max(10, cols - 2)] + "…"
        return plain

    def update(self, done, extra="", force=False):
        self.done = done
        if _SINK is not None:
            _SINK.bar(self.label, self.total, done, self.unit, extra, self.color, None)
            return
        if not INLINE:
            return
        now = time.time()
        if not force and now - self.last < 0.1 and done < self.total:
            return
        self.last = now
        plain = self._plain(done, extra)
        global _INLINE_ACTIVE
        sys.stdout.write("\r\x1b[2K" + colorize(plain, "bold", self.color))
        sys.stdout.flush()
        _INLINE_ACTIVE = True

    def finish(self, extra="", color="green", done=None):
        if self.finished:
            return
        self.finished = True
        if done is None:
            done = self.total
        self.done = done
        if _SINK is not None:
            _SINK.bar(self.label, self.total, done, self.unit, extra, color, "ok")
            self.log.record(f"{self.label}: {done}/{self.total} {self.unit} {extra}")
            return
        plain = self._plain(done, extra)
        if INLINE:
            global _INLINE_ACTIVE
            sys.stdout.write("\r\x1b[2K" + colorize(plain, "bold", color) + "\n")
            sys.stdout.flush()
            _INLINE_ACTIVE = False
        self.log.record(plain)

    def fail(self, extra=""):
        if self.finished:
            return
        self.finished = True
        if _SINK is not None:
            _SINK.bar(self.label, self.total, self.done, self.unit, extra, "red", "fail")
            self.log.record(f"{self.label}: FALHOU {extra}")
            return
        plain = self._plain(self.done, extra)
        if INLINE:
            global _INLINE_ACTIVE
            sys.stdout.write("\r\x1b[2K" + colorize(plain, "bold", "red") + "\n")
            sys.stdout.flush()
            _INLINE_ACTIVE = False
        self.log.record(plain)


def ask(msg, default=None):
    d = f" [{default}]" if default not in (None, "") else ""
    prompt = f"{msg}{d}: "
    if USE_COLOR:
        prompt = colorize(prompt, "bold", "cyan")
    try:
        ans = input(prompt).strip()
    except EOFError:
        raise Abort("entrada interrompida (sem terminal interativo)")
    if not ans and default is not None:
        return default
    return ans


def ask_yes(msg, default=True):
    ans = ask(f"{msg} [{'S/n' if default else 's/N'}]", default="S" if default else "N")
    return ans.strip().lower() in ("s", "sim", "y", "yes", "1")


class Abort(Exception):
    pass
