"""CLI v2 do ingest: subcomandos copy/transcode/aaf/verify/status/doctor/eject."""
from __future__ import annotations
import argparse, json, os, signal, subprocess, sys
from pathlib import Path

from . import ui
from .ui import Log, colorize, ask, ask_yes


def _add_ui(p):
    p.add_argument("--color", action="store_true", help="forca cores")
    p.add_argument("--no-color", action="store_true", help="desliga cores")
    p.add_argument("--json", action="store_true", help="imprime JSON final")


def build_parser():
    ap = argparse.ArgumentParser(
        prog="ingest",
        description="Offload/ingest multi-etapas para Avid: copy (checksum) -> transcode -> aaf/syncmap")
    sub = ap.add_subparsers(dest="cmd")

    pc = sub.add_parser("copy", help="copia cartao/audio para o HD com sha256 obrigatorio (NAO transcodifica)")
    pc.add_argument("--source", "-s", action="append", help="pasta de cartao (video/RAW/sidecars); pode repetir")
    pc.add_argument("--audio", "-a", action="append", help="pasta de audio externo (WAV); pode repetir")
    pc.add_argument("--dest", "-d", help="pasta raiz no HD (cria DAY_YYYY-MM-DD dentro)")
    pc.add_argument("--day", help="pasta DAY_... existente (para adicionar cartao/audio depois)")
    pc.add_argument("--date", help="data YYYY-MM-DD (default: detecta)")
    pc.add_argument("--project", help="nome do projeto (default: nome da pasta mae)")
    pc.add_argument("--mirror", action="append", help="destino espelho (opcional; copia e confere tambem)")
    pc.add_argument("--then-transcode", "-t", action="store_true", help="se a copia terminar OK, roda transcode do dia em seguida")
    pc.add_argument("--profile", default="36", choices=["36", "145", "175x"])
    pc.add_argument("--media-dest", help="raiz do destino de midia (Avid MediaFiles/ e ALE/)")
    pc.add_argument("--yes", "-y", action="store_true", help="nao pergunta confirmacao")
    pc.add_argument("--dry-run", action="store_true", help="mostra o plano sem copiar")
    _add_ui(pc)

    pt = sub.add_parser("transcode", help="transcodifica copias do HD -> MXF/ALE (video) e MXF audio")
    pt.add_argument("day", nargs="?", help="pasta DAY_... (default: escolher)")
    pt.add_argument("--video", dest="only_video", action="store_true", help="so video")
    pt.add_argument("--audio", dest="only_audio", action="store_true", help="so audio externo")
    pt.add_argument("--profile", default="36", choices=["36", "145", "175x"])
    pt.add_argument("--project")
    pt.add_argument("--media-dest", dest="media_dest")
    pt.add_argument("--yes", "-y", action="store_true")
    _add_ui(pt)

    pa = sub.add_parser("aaf", help="gera AAF syncmap + conferencia (ex-sync)")
    pa.add_argument("day", nargs="?", help="pasta DAY_... (default: escolher)")
    pa.add_argument("--quick", action="store_true", help="pula sha256 dos originais (so existencia/tamanho)")
    pa.add_argument("--media-dest", dest="media_dest")
    _add_ui(pa)

    pv = sub.add_parser("verify", help="reconfere as copias do HD contra o copy.json")
    pv.add_argument("day", nargs="?", help="pasta DAY_... (default: escolher)")
    pv.add_argument("--full", action="store_true", help="sha256 completo dos originais")
    pv.add_argument("--quick", action="store_true", help="default: tamanho/mtime + xxh128")
    _add_ui(pv)

    ps = sub.add_parser("status", help="mostra copiado/transcodado/AAF por dia")
    ps.add_argument("day", nargs="?", help="pasta DAY_... (default: dias conhecidos)")
    ps.add_argument("--media-dest", dest="media_dest")
    _add_ui(ps)

    pd = sub.add_parser("doctor", help="checa dependencias, discos e caminhos dos dias")
    _add_ui(pd)

    pe = sub.add_parser("eject", help="desmonta/ejecta a origem SO se todas as copias dela estiverem 100%% verificadas")
    pe.add_argument("target", nargs="?", help="ponto de montagem/cartao (ex /run/media/$USER/SDCARD)")
    pe.add_argument("--yes", "-y", action="store_true")
    _add_ui(pe)

    pm = sub.add_parser("mount", help="monta um disco conectado (lsblk/udisksctl) ou lista os disponíveis")
    pm.add_argument("target", nargs="?", help="dispositivo (/dev/sdb1), rotulo, UUID ou número da lista")
    pm.add_argument("--list", "-l", action="store_true", help="apenas lista os discos conectados")
    _add_ui(pm)
    return ap


def _tty_prompt(msg):
    """Lê uma linha do terminal mesmo quando o stdin foi redirecionado (ex.: MC)."""
    try:
        sys.stdout.write(msg)
        sys.stdout.flush()
        with open("/dev/tty", "r", encoding="utf-8", errors="replace") as t:
            line = t.readline()
        if line == "":
            return None
        return line.strip()
    except Exception:
        try:
            return input(msg).strip()
        except Exception:
            return None


def _run_mount(args):
    from . import mounts
    log = Log(echo=True)
    try:
        devs = mounts.list_block_devices()
    except Exception as e:
        log.line(colorize(f"FALHOU: não consegui listar discos: {e}", "red", "bold"))
        return 1
    if not devs:
        log.line(colorize("Nenhum disco com sistema de arquivos encontrado.", "yellow"))
        return 0
    target = getattr(args, "target", None)
    if not target:
        log.line(colorize("Discos conectados:", "bold"))
        nums = {}
        for i, d in enumerate(devs, 1):
            label = d["label"] or d["uuid"][:8] or "—"
            st = f"montado em {d['mountpoint']}" if d["mounted"] else "desmontado"
            log.line(f"  {i:2d}) {d['dev']:<12} {label:<16} {d['fstype']:<8} {d['size_txt']:>8}  {st}")
            if not d["mounted"] and d["mountable"]:
                nums[str(i)] = d["dev"]
        if getattr(args, "list", False):
            return 0
        if not nums:
            log.line(colorize("Nenhum disco conectado desmontado para montar.", "yellow"))
            return 0
        if not (sys.stdin.isatty() or Path("/dev/tty").exists()):
            return 0
        ans = _tty_prompt("Número ou dispositivo para montar (vazio = sair): ")
        if not ans:
            return 0
        target = nums.get(ans, ans)
    else:
        if target.isdigit():
            try:
                target = devs[int(target) - 1]["dev"]
            except Exception:
                pass
    ok, dev, mp, msg = mounts.mount_device(target)
    if ok:
        extra = f" em {mp}" if mp else ""
        if "já está montado" in msg:
            log.line(colorize(f"Disco {dev} já está montado{extra}.", "yellow", "bold"))
        else:
            log.line(colorize(f"✔ Disco montado: {dev}{extra}", "green", "bold"))
        return 0
    log.line(colorize(f"FALHOU: {dev}: {msg}", "red", "bold"))
    return 1


def _run_eject(args):
    log = Log(echo=True)
    from .common import known_days, copy_json_path, load_json, MEDIA_ROOT
    if not args.target:
        log.line(colorize(f"Use: ingest eject {MEDIA_ROOT}/<CARTAO>", "yellow"))
        return 1
    target = Path(args.target).expanduser().resolve()
    if not target.is_dir():
        log.line(colorize(f"FALHOU: nao existe: {target}", "red", "bold"))
        return 1
    found, unsafe = [], []
    for d in known_days():
        cj = load_json(copy_json_path(d)) or {}
        for key, card in (cj.get("cards") or {}).items():
            src = card.get("source")
            if not src:
                continue
            try:
                sp = Path(src).resolve()
            except Exception:
                continue
            if sp == target or target in sp.parents:
                found.append((d, key, card))
                if card.get("status") != "ok" or card.get("errors"):
                    unsafe.append(f"{d.name} {key}: {card.get('status')}")
    if not found:
        log.line(colorize(f"Nenhuma copia registrada com origem em {target} — nao sei se esta tudo verificado.", "red", "bold"))
        return 1
    if unsafe:
        log.line(colorize("FALHOU: ha copias incompletas/falhas dessa origem:", "red", "bold"))
        for u in unsafe:
            log.line(colorize("  - " + u, "red"))
        return 1
    log.line(colorize(f"OK: {len(found)} copia(s) registradas dessa origem estao 100% verificadas.", "green", "bold"))
    try:
        dev = subprocess.run(["findmnt", "-no", "SOURCE", "--target", str(target)],
                             capture_output=True, text=True).stdout.strip()
    except Exception:
        dev = ""
    if not dev:
        log.line(colorize("FALHOU: nao consegui achar o dispositivo (findmnt).", "red"))
        return 1
    if not args.yes and not ask_yes(f"Desmontar/ejectar {target} ({dev})?", default=True):
        log.line("Cancelado.")
        return 0
    r = subprocess.run(["udisksctl", "unmount", "-b", dev], capture_output=True, text=True)
    log.line((r.stdout or r.stderr).strip())
    return 0 if r.returncode == 0 else 1


def main(argv=None):
    if argv is None:
        argv = sys.argv[1:]
    else:
        argv = list(argv)
    commands = {"copy", "transcode", "aaf", "verify", "status", "doctor", "eject", "mount"}
    # aliases/legado
    if "--sync" in argv:
        rest = [a for a in argv if a != "--sync"]
        if not rest or rest[0] not in commands:
            argv = ["aaf"] + rest
    if "--doctor" in argv and (not argv or argv[0] != "doctor"):
        rest = [a for a in argv if a != "--doctor"]
        if not rest or rest[0] not in commands:
            argv = ["doctor"] + rest
    if not argv:
        argv = ["copy"]
    elif argv[0] not in commands and argv[0] not in ("-h", "--help", "--version"):
        argv = ["copy"] + argv

    ap = build_parser()
    args = ap.parse_args(argv)

    # flags globais de UI
    json_flag = bool(getattr(args, "json", False))
    ui.JSON_OUT = json_flag
    if getattr(args, "no_color", False) or os.environ.get("NO_COLOR"):
        ui.USE_COLOR = False
    elif getattr(args, "color", False):
        ui.USE_COLOR = True
    if json_flag:
        if not getattr(args, "color", False):
            ui.USE_COLOR = False
        if os.environ.get("INGEST_FORCE_TUI") != "1":
            ui.INLINE = False

    def _on_term(signum, frame):
        raise KeyboardInterrupt
    try:
        signal.signal(signal.SIGTERM, _on_term)
    except Exception:
        pass

    cmd = args.cmd
    if cmd == "copy":
        from .copy_stage import run_copy
        return run_copy(args)
    if cmd == "transcode":
        from .transcode_stage import run_transcode
        return run_transcode(args)
    if cmd == "aaf":
        from .aaf_stage import run_aaf
        return run_aaf(args)
    if cmd == "verify":
        from .verify_stage import run_verify
        return run_verify(args)
    if cmd == "status":
        from .status_stage import run_status
        return run_status(args)
    if cmd == "doctor":
        from .doctor import run_doctor
        return run_doctor(args)
    if cmd == "eject":
        return _run_eject(args)
    if cmd == "mount":
        return _run_mount(args)
    ap.print_help()
    return 0
