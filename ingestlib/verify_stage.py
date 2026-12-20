"""Reconferencia independente das copias do HD contra o copy.json."""
from __future__ import annotations
import time
from datetime import datetime
from pathlib import Path

from . import ui
from .ui import Abort, Log, Bar, colorize, print_box, stage_banner
from .common import (
    DayLock, human, human_dur, load_json, save_json, choose_day, log_path,
    write_result, copy_json_path, default_project, list_files_recursive,
    Cancelled, is_cancelled, check_cancel,
)
from .hashutil import sha256_file, xxh128_file, hashes_of_file
from .copy_stage import ensure_copy_json


def run_verify(args):
    log = Log(echo=True)
    lock = None
    day_dir = None
    res = {"timestamp": datetime.now().isoformat(timespec="seconds"), "command": "verify",
           "status": "FAIL", "errors": [], "warnings": [], "cards": {}, "paths": {}, "write": False}
    try:
        day_dir = choose_day(getattr(args, "day", None), log)
        res["day"] = day_dir.name.replace("DAY_", "")
        res["paths"]["day_dir"] = str(day_dir)
        lock = DayLock(day_dir, "copy")
        lock.acquire()  # impede verify concorrente com copia ativa
        log = Log(log_path(day_dir, "verify"))
        res["write"] = True
        full = bool(getattr(args, "full", False))
        mode = "FULL (sha256)" if full else "QUICK (tamanho/mtime + xxh128)"
        doc = ensure_copy_json(day_dir)
        if not doc.get("cards"):
            raise Abort(f"nenhum receipt de copia em {copy_json_path(day_dir)} — rode 'ingest copy' primeiro")

        stage_banner(log, f"VERIFY {day_dir.name} · {mode}", "bcyan")
        # total de bytes para a barra
        total_bytes = 0
        for ent in doc["cards"].values():
            for f in ent.get("files", {}).values():
                total_bytes += f.get("size") or 0
        bar = Bar(log, "Verify", max(1, total_bytes), "B", "bcyan")
        bar.update(0, extra="iniciando...", force=True)
        done_bytes = 0
        errors = res["errors"]
        warnings = res["warnings"]
        def _cb(_n):
            if is_cancelled():
                raise Cancelled()

        for key, ent in sorted(doc["cards"].items()):
            check_cancel()
            sub = ent.get("dest_subdir") or ("AUDIO/" + ent["name"] if ent.get("kind") == "audio" else ent.get("name"))
            root = day_dir / sub
            card_err = []
            if ent.get("status") != "ok":
                card_err.append(f"status do receipt nao esta ok ({ent.get('status')})")
            listed = set()
            for rel, info in sorted(ent.get("files", {}).items()):
                listed.add(rel)
                p = root / rel
                size = info.get("size")
                if not p.is_file():
                    card_err.append(f"ausente: {rel}")
                    continue
                try:
                    st = p.stat()
                except OSError as e:
                    card_err.append(f"erro stat {rel}: {e}"); continue
                if size is not None and st.st_size != size:
                    card_err.append(f"tamanho mudou: {rel} ({st.st_size} != {size})")
                    continue
                if info.get("status") != "ok":
                    card_err.append(f"arquivo marcado {info.get('status')} no receipt: {rel}")
                    continue
                try:
                    if full:
                        if not info.get("sha256"):
                            card_err.append(f"sem sha256 no receipt: {rel}")
                            continue
                        h = sha256_file(p, cb=_cb)
                        if h != info["sha256"]:
                            card_err.append(f"sha256 NAO confere: {rel}")
                    else:
                        if info.get("xxh128"):
                            h = xxh128_file(p, cb=_cb)
                            if h != info["xxh128"]:
                                card_err.append(f"xxh128 NAO confere: {rel}")
                        else:
                            # legado sem xxh128: confere mtime (se gravado) + tamanho
                            mt = info.get("mtime")
                            if mt is not None and abs(st.st_mtime - float(mt)) > 2.0:
                                card_err.append(f"mtime mudou: {rel}")
                except OSError as e:
                    card_err.append(f"erro lendo {rel}: {e}")
                done_bytes += size or 0
                bar.update(done_bytes, extra=f"{ent.get('name')}/{rel}")
            # arquivos extras na pasta do cartao (nao estavam no receipt)
            if root.is_dir():
                actual = {p.relative_to(root).as_posix() for p in list_files_recursive(root)}
                extra = actual - listed
                if extra:
                    warnings.append(f"{key}: {len(extra)} arquivo(s) na pasta nao constam no receipt: {sorted(extra)[:3]}")
            res["cards"][key] = "ok" if not card_err else "failed"
            for e in card_err:
                errors.append(f"{key}: {e}")
        ok = not errors
        bar.finish(extra=f"{len(doc['cards'])} cartao(oes) · {human(total_bytes)} · {'0 erros' if ok else str(len(errors))+' erros'}", color="green" if ok else "red")
        color = "green" if ok else "red"
        log.line("")
        rows = [("Dia", str(day_dir)), ("Modo", mode),
                ("Cartoes", ", ".join(f"{k}={v}" for k, v in sorted(res["cards"].items())))]
        if warnings:
            rows.append(("Avisos", f"{len(warnings)} (ver log)"))
        print_box(log, f"VERIFY  ·  {'PASS' if ok else 'FAIL'}", rows, color)
        for w in warnings[:20]:
            log.line(colorize("  ⚠ " + w, "yellow"))
        for e in errors[:30]:
            log.line(colorize("  ✖ " + e, "red"))
        log.line(colorize(f"RESUMO: {'PASS' if ok else 'FAIL'} · verify {day_dir.name} · {len(doc['cards'])} cartao(oes) · {len(errors)} erros · {len(warnings)} avisos", "bold", color))
        res["status"] = "PASS" if ok else "FAIL"
        write_result(day_dir, res, as_json=bool(getattr(args, "json", False)), log=log)
        res["_written"] = True
        return 0 if ok else 1
    except Cancelled:
        log.line(colorize("CANCELADO pelo usuario — verify pode ser rodado de novo a qualquer momento.", "bold", "yellow"))
        log.line(colorize(f"RESUMO: CANCELADO · verify · retomavel", "bold", "yellow"))
        res["status"] = "CANCELLED"; res["errors"] = ["cancelado pelo usuario"]
        return 130
    except Abort as e:
        log.line(colorize(f"FALHOU: {e}", "red", "bold"))
        res["errors"] = [str(e)]
        log.line(colorize(f"RESUMO: FAIL · {e}", "bold", "red"))
        return 1
    except KeyboardInterrupt:
        log.line(colorize("\nInterrompido.", "yellow"))
        res["status"] = "INTERRUPTED"
        return 130
    finally:
        if lock:
            lock.release()
        if res.get("write") and not res.get("_written") and day_dir is not None:
            try:
                write_result(day_dir, res, as_json=bool(getattr(args, "json", False)), log=log)
            except Exception:
                pass
        log.close()
