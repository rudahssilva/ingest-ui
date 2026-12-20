"""Constantes, utilidades de arquivo/estado, locks, datas e descoberta de midia."""
from __future__ import annotations
import json, os, re, shutil, signal, subprocess, sys, threading, time
from datetime import datetime
from pathlib import Path

_CANCEL = threading.Event()


class Cancelled(Exception):
    pass


def request_cancel():
    _CANCEL.set()


def clear_cancel():
    _CANCEL.clear()


def is_cancelled():
    return _CANCEL.is_set()


def check_cancel():
    if _CANCEL.is_set():
        raise Cancelled()

from . import ui
from .ui import Abort, Log, colorize, ask, ask_yes, Bar, print_box, stage_banner

HOME = Path.home()
REPO_ROOT = Path(__file__).resolve().parent.parent
TOOLS = Path(os.environ.get("INGEST_TOOLS_DIR") or (REPO_ROOT / "tools")).expanduser()
AVID_INGEST = TOOLS / "avid-ingest.py"
AVID_AUDIO = TOOLS / "avid-ingest-audio.py"
AVID_AAF = TOOLS / "avid-day-aaf.py"
RAW2BMX = Path(os.environ.get("RAW2BMX") or shutil.which("raw2bmx") or (HOME / ".local/bin/raw2bmx")).expanduser()
RAW2BMX_LIB = Path(os.environ.get("RAW2BMX_LIB") or (HOME / ".local/lib")).expanduser()


def _media_root():
    if os.environ.get("INGEST_MEDIA_ROOT"):
        return Path(os.environ["INGEST_MEDIA_ROOT"]).expanduser()
    user = os.environ.get("USER") or os.environ.get("LOGNAME") or HOME.name
    return Path("/run/media") / user


MEDIA_ROOT = _media_root()
DEFAULT_MEDIA_DEST = Path(os.environ.get("INGEST_MEDIA_DEST") or (HOME / "ingest-media")).expanduser()
STATE_HOME = Path(os.environ.get("INGEST_STATE_HOME") or (HOME / ".local/state/ingest")).expanduser()
KNOWN_PATH = STATE_HOME / "days.json"

VIDEO_EXTS = {".mov", ".mp4", ".m4v", ".mxf", ".mkv", ".avi", ".mts", ".m2ts",
              ".ts", ".mpg", ".mpeg", ".webm", ".wmv", ".flv", ".3gp"}
RAW_EXTS = {".braw", ".r3d", ".ari", ".arx", ".crm", ".nev", ".dng", ".cin",
            ".x3f", ".ufraw"}
RESERVED_DAY_DIRS = {"AUDIO", ".ingest", "VIDEO", "QUARANTINE"}
CARD_RE = re.compile(r"^[A-Za-z]{1,4}\d{1,4}(_\d+)?$")

_ACTIVE_CHILD = None


def human(n):
    n = float(n)
    for u in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or u == "TB":
            return f"{n:.1f}{u}" if u != "B" else f"{int(n)}B"
        n /= 1024


def human_dur(sec):
    sec = int(round(sec))
    if sec < 60:
        return f"{sec}s"
    if sec < 3600:
        return f"{sec//60}m{sec%60:02d}s"
    return f"{sec//3600}h{(sec%3600)//60:02d}m{sec%60:02d}s"


def fsync_dir(path):
    try:
        fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except Exception:
        pass


def save_json(path, obj):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp-{os.getpid()}")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(json.dumps(obj, indent=2, ensure_ascii=False))
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    fsync_dir(path.parent)


def load_json(path, default=None):
    try:
        return json.loads(Path(path).read_text())
    except Exception:
        return default


def copy_file_atomic(src, dst):
    dst = Path(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(dst.name + f".tmp-{os.getpid()}")
    with open(src, "rb") as fi, open(tmp, "wb") as fo:
        shutil.copyfileobj(fi, fo, 8 << 20)
        fo.flush()
        os.fsync(fo.fileno())
    os.replace(tmp, dst)
    fsync_dir(dst.parent)


def free_bytes(path):
    p = Path(path)
    while not p.exists():
        if p.parent == p:
            break
        p = p.parent
    st = os.statvfs(p)
    return st.f_bavail * st.f_frsize


def list_disks():
    out = []
    if MEDIA_ROOT.exists():
        for p in sorted(MEDIA_ROOT.iterdir()):
            if p.is_dir():
                try:
                    out.append({"name": p.name, "path": p, "free": free_bytes(p)})
                except Exception:
                    pass
    return out


def print_disks(log):
    disks = list_disks()
    log.line(colorize("Discos montados:", "bold"))
    for i, d in enumerate(disks, 1):
        log.line(colorize(f"  {i}) {d['name']:<16} {d['path']}   {human(d['free'])} livres", "cyan"))
    return disks


class DayLock:
    """Lock exclusivo por (dia, etapa). stage='copy'|'transcode'|'aaf'|'day'."""
    def __init__(self, day_dir, stage="day", wait=False):
        self.path = Path(day_dir) / ".ingest" / "locks" / f"{stage}.lock"
        self.fd = None
        self.wait = wait

    def acquire(self):
        import fcntl
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.fd = open(self.path, "a+")
        try:
            if self.wait:
                fcntl.flock(self.fd.fileno(), fcntl.LOCK_EX)
            else:
                fcntl.flock(self.fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.fd.close(); self.fd = None
            raise Abort(f"ja existe outra execucao desta etapa rodando ({self.path})")
        try:
            self.fd.seek(0); self.fd.truncate()
            self.fd.write(f"{os.getpid()} {datetime.now().isoformat(timespec='seconds')}\n")
            self.fd.flush()
        except Exception:
            pass

    def release(self):
        if self.fd:
            try:
                import fcntl
                fcntl.flock(self.fd.fileno(), fcntl.LOCK_UN)
            except Exception:
                pass
            try:
                self.fd.close()
            except Exception:
                pass
            self.fd = None


def set_active_child(p):
    global _ACTIVE_CHILD
    _ACTIVE_CHILD = p


def stop_active_child():
    global _ACTIVE_CHILD
    p = _ACTIVE_CHILD
    if p is not None and p.poll() is None:
        try:
            p.send_signal(signal.SIGINT)
        except Exception:
            pass
        try:
            p.wait(timeout=10)
        except Exception:
            try:
                p.kill(); p.wait(timeout=5)
            except Exception:
                pass
    _ACTIVE_CHILD = None


def start_cancel_watcher(p):
    """Thread que mata o grupo do filho (start_new_session=True) quando _CANCEL sobe."""
    def _w():
        while p.poll() is None:
            if _CANCEL.is_set():
                try:
                    os.killpg(os.getpgid(p.pid), signal.SIGINT)
                except Exception:
                    try:
                        p.send_signal(signal.SIGINT)
                    except Exception:
                        pass
                try:
                    p.wait(timeout=5)
                except Exception:
                    try:
                        p.kill()
                    except Exception:
                        pass
                return
            time.sleep(0.2)
    t = threading.Thread(target=_w, daemon=True)
    t.start()
    return t


def child_env():
    env = dict(os.environ)
    env["PYTHONUNBUFFERED"] = "1"
    return env


def write_result(day_dir, payload, as_json=False, log=None):
    out = {k: v for k, v in payload.items() if k != "write" and not k.startswith("_")}
    if day_dir is not None:
        try:
            save_json(Path(day_dir) / ".ingest" / "result.json", out)
        except Exception:
            pass
    if as_json:
        line = json.dumps(out, ensure_ascii=False)
        if log is not None:
            log.line(line)
        else:
            print(line, flush=True)


def safe_name(name):
    return re.sub(r"[^A-Za-z0-9._ -]+", "_", str(name)).strip() or "PROJETO"


def register_known_day(day_dir):
    STATE_HOME.mkdir(parents=True, exist_ok=True)
    days = load_json(KNOWN_PATH, []) or []
    s = str(day_dir)
    if s not in days:
        days.append(s)
        save_json(KNOWN_PATH, days)


def known_days():
    return [Path(x) for x in (load_json(KNOWN_PATH, []) or []) if Path(x).is_dir()]


# ---------------- midia ----------------

def is_video_file(p: Path):
    return p.is_file() and not p.name.startswith(".") and p.suffix.lower() in VIDEO_EXTS


def is_raw_file(p: Path):
    return p.is_file() and not p.name.startswith(".") and p.suffix.lower() in RAW_EXTS


def list_video_files(d: Path):
    d = Path(d)
    return sorted([p for p in d.iterdir() if is_video_file(p)]) if d.is_dir() else []


def list_files_recursive(root: Path):
    """todos os arquivos regulares (inclui sidecars, RAW, ocultos; ignora symlinks)"""
    root = Path(root)
    out = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort(); filenames.sort()
        for fn in filenames:
            p = Path(dirpath) / fn
            if p.is_symlink():
                continue
            if p.is_file():
                out.append(p)
    return out


def media_kind_dir(d: Path):
    """Classifica pasta: 'video' se tem video suportado, 'audio' se tem WAV, 'raw' se tem RAW."""
    d = Path(d)
    files = list_files_recursive(d)
    if any(p.suffix.lower() in VIDEO_EXTS for p in files):
        return "video"
    if any(p.suffix.lower() in (".wav",) for p in files):
        return "audio"
    if any(p.suffix.lower() in RAW_EXTS for p in files):
        return "raw"
    return "other"


def day_video_cards(day_dir: Path):
    """cartoes com video no dia: layout novo DAY/<card>/ e legado DAY/VIDEO/<card>/"""
    day_dir = Path(day_dir)
    names = set()
    legacy = day_dir / "VIDEO"
    if legacy.is_dir():
        for d in legacy.iterdir():
            if d.is_dir() and list_video_files(d):
                names.add(d.name)
    if day_dir.is_dir():
        for d in day_dir.iterdir():
            if d.is_dir() and d.name not in RESERVED_DAY_DIRS and list_video_files(d):
                names.add(d.name)
    return sorted(names)


def resolve_card_dir(day_dir: Path, card: str):
    day_dir = Path(day_dir)
    for cand in (day_dir / card, day_dir / "VIDEO" / card):
        if cand.is_dir():
            return cand
    return None


def card_dir_layout(day_dir: Path, card: str):
    """retorna o diretorio onde uma copia NOVA do cartao deve ficar (layout novo DAY/<card>)"""
    return Path(day_dir) / card


def day_audio_dirs(day_dir: Path):
    day_dir = Path(day_dir)
    found = {}
    ad = day_dir / "AUDIO"
    if ad.is_dir():
        for d in ad.iterdir():
            if d.is_dir() and (list(d.glob("*.WAV")) or list(d.glob("*.wav"))):
                found[d.name] = d
    # compatibilidade: pasta de audio copiada como origem "video" na raiz do dia
    # (ex DAY/210226/*.WAV sem nenhum arquivo de video dentro)
    if day_dir.is_dir():
        for d in day_dir.iterdir():
            if not d.is_dir() or d.name in RESERVED_DAY_DIRS:
                continue
            if d.name in found:
                continue
            has_wav = bool(list(d.glob("*.WAV")) or list(d.glob("*.wav")))
            print_dir = list_files_recursive(d)
            has_wav = has_wav or any(p.suffix.lower() == ".wav" for p in print_dir)
            if has_wav and not list_video_files(d) and not any(p.suffix.lower() in RAW_EXTS for p in print_dir):
                found[d.name] = d
    return [found[k] for k in sorted(found)]


def default_project(day_dir: Path):
    cj = load_json(Path(day_dir) / ".ingest" / "copy.json", {}) or {}
    st = load_json(Path(day_dir) / ".ingest" / "state.json", {}) or {}
    return safe_name(cj.get("project") or st.get("project") or Path(day_dir).parent.name)


# ---------------- datas ----------------

def ffprobe_creation_date(path):
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format_tags=creation_time",
                        "-of", "default=nw=1:nk=1", str(path)], capture_output=True, text=True)
    val = r.stdout.strip()
    m = re.match(r"(\d{4}-\d{2}-\d{2})", val)
    return m.group(1) if m else None


def detect_date_from_sources(sources):
    """sources: lista de (kind, Path). kind='video' card ou 'audio' pasta."""
    votes = {}
    for kind, src in sources:
        src = Path(src)
        if kind == "video":
            vids = list_video_files(src) if src.is_dir() else []
            if not vids and src.is_dir():
                # cartao pode ter subpastas
                vids = [p for p in list_files_recursive(src) if p.suffix.lower() in VIDEO_EXTS][:1]
            if vids:
                d = ffprobe_creation_date(vids[0])
                if d:
                    votes[d] = votes.get(d, 0) + 1
    if votes:
        return max(votes, key=lambda k: votes[k]), "data de criacao do clipe (metadata)"
    for kind, src in sources:
        src = Path(src)
        if kind == "video" and src.is_dir():
            for p in list_files_recursive(src):
                m = re.search(r"_(\d{2})(\d{2})\d{4}_", p.name)
                if m:
                    mm, dd = int(m.group(1)), int(m.group(2))
                    year = datetime.fromtimestamp(p.stat().st_mtime).year
                    try:
                        return datetime(year, mm, dd).strftime("%Y-%m-%d"), "nome do arquivo + mtime"
                    except Exception:
                        pass
        if kind == "audio":
            m = re.match(r"^(\d{2})(\d{2})(\d{2})$", src.name)
            if m:
                dd, mm, yy = map(int, m.groups())
                try:
                    return datetime(2000 + yy, mm, dd).strftime("%Y-%m-%d"), "nome da pasta de audio (DDMMYY)"
                except Exception:
                    pass
    return datetime.now().strftime("%Y-%m-%d"), "data do sistema (fallback)"


def valid_date(s):
    try:
        return datetime.strptime(s, "%Y-%m-%d").strftime("%Y-%m-%d")
    except Exception:
        return None


# ---------------- manifestos ----------------

def state_path(day_dir):
    return Path(day_dir) / ".ingest" / "state.json"


def copy_json_path(day_dir):
    return Path(day_dir) / ".ingest" / "copy.json"


def log_path(day_dir, name):
    return Path(day_dir) / ".ingest" / "logs" / f"{name}.log"


def find_manifests(day_dir, ale_dir=None):
    day_dir = Path(day_dir)
    mdir = day_dir / ".ingest" / "manifests"
    vids, aud = [], None
    if mdir.is_dir():
        for p in sorted(mdir.glob("*.manifest.json")):
            if p.name.endswith("_audio.manifest.json"):
                aud = p
            else:
                vids.append(p)
    date = day_dir.name.replace("DAY_", "")
    ale = Path(ale_dir) if ale_dir else DEFAULT_MEDIA_DEST / "ALE"
    if ale.is_dir():
        if not vids:
            for p in sorted(ale.glob(f"DAY_{date}_*.manifest.json")):
                if not p.name.endswith("_audio.manifest.json") and p.name != f"DAY_{date}_audio.manifest.json":
                    vids.append(p)
        if aud is None:
            ap = ale / f"DAY_{date}_audio.manifest.json"
            if ap.is_file():
                aud = ap
    return vids, aud


def report_path(day_dir):
    return Path(day_dir) / "sync_report.txt"


def choose_day(path_arg, log, prompt_label="Pasta do dia (numero ou caminho da pasta DAY_...)"):
    if path_arg:
        p = Path(path_arg).expanduser().resolve()
        if p.is_dir() and ((p / ".ingest").is_dir() or (p / "VIDEO").is_dir() or p.name.startswith("DAY_")):
            return p
        if p.is_dir():
            ds = sorted([d for d in p.iterdir() if d.is_dir() and d.name.startswith("DAY_")])
            if len(ds) == 1:
                return ds[0]
        raise Abort(f"pasta do dia invalida: {p}")
    days = known_days()
    if days:
        log.line(colorize("Dias conhecidos:", "bold"))
        for i, d in enumerate(days, 1):
            log.line(colorize(f"  {i}) {d}", "cyan"))
    while True:
        s = ask(prompt_label)
        if s.isdigit() and days and 1 <= int(s) <= len(days):
            return days[int(s) - 1]
        p = Path(s).expanduser().resolve()
        if p.is_dir():
            if (p / ".ingest").is_dir() or (p / "VIDEO").is_dir() or p.name.startswith("DAY_"):
                return p
            ds = sorted([d for d in p.iterdir() if d.is_dir() and d.name.startswith("DAY_")])
            if len(ds) == 1:
                return ds[0]
        log.line("  pasta do dia invalida")
