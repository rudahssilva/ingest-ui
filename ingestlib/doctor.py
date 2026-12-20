"""ingest doctor: dependencias, discos e caminhos do estado dos dias."""
from __future__ import annotations
import os, shutil, subprocess
from pathlib import Path

from .ui import Log, colorize, print_box
from .common import (
    HOME, AVID_INGEST, AVID_AUDIO, AVID_AAF, RAW2BMX, RAW2BMX_LIB, DEFAULT_MEDIA_DEST,
    known_days, state_path, load_json, free_bytes, list_disks, human,
)


def run_doctor(args=None):
    log = Log(echo=True)
    problems = []

    def chk(desc, ok, detail=""):
        tag = colorize(" OK ", "bold", "green") if ok else colorize("FALHA", "bold", "red")
        log.line(f"{colorize('[', 'gray')}{tag}{colorize(']', 'gray')} {desc}" +
                 (colorize(f": {detail}", "gray") if detail else ""))
        if not ok:
            problems.append(desc)

    log.line("")
    print_box(log, "DOCTOR  ·  ingest v2", [("Checando", "dependencias, bibliotecas, discos e caminhos")], "cyan")
    for tool in ("ffmpeg", "ffprobe"):
        p = shutil.which(tool)
        chk(tool, bool(p), p or "")
    chk("raw2bmx", RAW2BMX.is_file() and os.access(RAW2BMX, os.X_OK), str(RAW2BMX))
    chk("lib raw2bmx", RAW2BMX_LIB.is_dir(), str(RAW2BMX_LIB))
    try:
        env = dict(os.environ)
        if RAW2BMX_LIB.is_dir():
            lib = str(RAW2BMX_LIB)
            env["LD_LIBRARY_PATH"] = lib + (":" + env["LD_LIBRARY_PATH"] if env.get("LD_LIBRARY_PATH") else "")
        r = subprocess.run([str(RAW2BMX), "--help"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env, timeout=10)
        chk("raw2bmx executa (LD_LIBRARY_PATH)", r.returncode == 0, f"rc={r.returncode}")
    except Exception as e:
        chk("raw2bmx executa (LD_LIBRARY_PATH)", False, str(e))
    for s in (AVID_INGEST, AVID_AUDIO, AVID_AAF):
        chk(f"script {s.name}", s.is_file() and os.access(s, os.X_OK), str(s))
    try:
        import aaf2 as _a
        chk("python aaf2", True, str(getattr(_a, "__file__", "")))
    except Exception as e:
        chk("python aaf2", False, str(e))
    try:
        from .hashutil import XXH128, sha256_file  # noqa
        chk("libxxhash (xxh128 via ctypes)", True, "ok")
    except Exception as e:
        chk("libxxhash (xxh128 via ctypes)", False, str(e))
    chk("destino de midia montado", DEFAULT_MEDIA_DEST.is_dir(), str(DEFAULT_MEDIA_DEST))
    if DEFAULT_MEDIA_DEST.is_dir():
        chk("destino de midia gravavel", os.access(DEFAULT_MEDIA_DEST, os.W_OK), f"{human(free_bytes(DEFAULT_MEDIA_DEST))} livres")

    known = known_days()
    if known:
        log.line(colorize("Dias conhecidos (estado real):", "bold"))
        for d in known[-10:]:
            cj = load_json(d / ".ingest" / "copy.json") or {}
            cards = cj.get("cards", {})
            if cards:
                ok = sum(1 for c in cards.values() if c.get("status") == "ok")
                log.line(colorize(f"  • {d.name}: {ok}/{len(cards)} copia(s) OK — {d}", "cyan"))
            else:
                log.line(colorize(f"  • {d.name}: sem copy.json (rode ingest verify para migrar dos dados legados) — {d}", "yellow"))
            st = load_json(state_path(d), {}) or {}
            for k, key in (("mxf_dir", "MXF do estado"), ("ale_dir", "ALE do estado")):
                if st.get(k):
                    chk(f"{d.name}: {key}", Path(st[k]).is_dir(), st[k])

    log.line(colorize("Discos montados:", "bold"))
    for d in list_disks():
        log.line(colorize(f"  • {d['name']:<10} {d['path']}  ({human(d['free'])} livres)", "cyan"))
    log.line("")
    log.line(colorize("RESULTADO: " + ("OK" if not problems else f"FALHOU ({len(problems)} problemas)"),
                      "bold", "green" if not problems else "red"))
    return 0 if not problems else 1
