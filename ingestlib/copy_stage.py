"""Etapa 1: offload/copia de cartao/pasta para o HD com sha256+xxh128 obrigatorios.

Copia TUDO (recursivo, sidecars/RAW/ocultos), retomavel, nunca sobrescreve
arquivo bom, grava receipt em .ingest/copy.json, nunca da cartao como OK
parcial. Layout novo: DAY_<date>/<CARD>/... e DAY_<date>/AUDIO/<tape>/...
"""
from __future__ import annotations
import csv, hashlib, os, shutil, time
from datetime import datetime
from pathlib import Path

from . import ui
from .ui import Abort, Log, Bar, colorize, ask, ask_yes, print_box, stage_banner
from .hashutil import sha256_file, xxh128_file, hashes_of_file
from .common import (
    HOME, DEFAULT_MEDIA_DEST, DayLock, human, human_dur, fsync_dir, save_json, load_json,
    free_bytes, list_disks, print_disks, register_known_day, safe_name,
    is_video_file, is_raw_file, list_files_recursive, list_video_files, media_kind_dir,
    detect_date_from_sources, valid_date, copy_json_path, day_video_cards,
    resolve_card_dir, day_audio_dirs, default_project, log_path, write_result,
    RESERVED_DAY_DIRS, RAW_EXTS, VIDEO_EXTS, CARD_RE,
    Cancelled, check_cancel, is_cancelled,
)


def empty_copy_doc(day_dir, project):
    return {"version": 2, "day": Path(day_dir).name.replace("DAY_", ""),
            "day_dir": str(day_dir), "project": project, "updated": datetime.now().isoformat(timespec="seconds"),
            "cards": {}}


def ensure_copy_json(day_dir):
    """Carrega copy.json; se nao existe, tenta migrar do state.json legado (v1)."""
    day_dir = Path(day_dir)
    cj_path = copy_json_path(day_dir)
    doc = load_json(cj_path)
    if isinstance(doc, dict) and "cards" in doc:
        return doc
    st = load_json(day_dir / ".ingest" / "state.json") or {}
    project = safe_name(st.get("project") or day_dir.parent.name)
    doc = empty_copy_doc(day_dir, project)
    files = st.get("files") or {}
    for rel, ent in sorted(files.items()):
        parts = Path(rel).parts
        if len(parts) < 2:
            continue
        if parts[0] == "VIDEO":
            kind, name = "video", parts[1]
            dest_subdir = f"VIDEO/{name}"
            inner = Path(*parts[2:]).as_posix()
        elif parts[0] == "AUDIO":
            kind, name = "audio", parts[1]
            dest_subdir = f"AUDIO/{name}"
            inner = Path(*parts[2:]).as_posix()
        else:
            continue
        key = f"{kind}/{name}"
        card = doc["cards"].setdefault(key, {
            "kind": kind, "name": name, "dest_subdir": dest_subdir,
            "source": None, "card_id": None, "status": "ok",
            "migrated_from_state": True, "files": {},
            "started": st.get("phases", {}).get("copy", {}).get("finished"),
            "finished": st.get("phases", {}).get("copy", {}).get("finished"),
            "errors": [],
        })
        card["files"][inner] = {
            "size": ent.get("size"), "mtime": ent.get("mtime"),
            "sha256": ent.get("sha256"), "xxh128": ent.get("xxh128"),
            "status": "ok", "src": ent.get("src"),
        }
    if doc["cards"]:
        save_json(cj_path, doc)
    return doc


def card_fingerprint(src: Path):
    """id determinístico do cartão + lista de arquivos com size/mtime."""
    src = Path(src)
    files = list_files_recursive(src)
    rows = []
    total = 0
    h = hashlib.sha256()
    for p in files:
        try:
            st = p.stat()
        except OSError:
            continue
        rel = p.relative_to(src).as_posix()
        rows.append((rel, p, st.st_size, int(st.st_mtime)))
        total += st.st_size
        h.update(f"{rel}\0{st.st_size}\0{int(st.st_mtime)}\n".encode("utf-8", "replace"))
    return h.hexdigest(), rows, total


def _receipt_csv(day_dir, card_key, card):
    rdir = Path(day_dir) / ".ingest" / "receipts"
    rdir.mkdir(parents=True, exist_ok=True)
    date = Path(day_dir).name.replace("DAY_", "")
    kind = card.get("kind", "card")
    safe_key = card_key.replace("/", "_")
    path = rdir / f"DAY_{date}_{safe_key}.csv"
    tmp = path.with_name(path.name + f".tmp-{os.getpid()}")
    with open(tmp, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["path", "size", "mtime", "sha256", "xxh128", "status"])
        for rel, info in sorted(card.get("files", {}).items()):
            w.writerow([rel, info.get("size"), info.get("mtime"), info.get("sha256"),
                        info.get("xxh128"), info.get("status")])
    os.replace(tmp, path)
    fsync_dir(rdir)
    return path


def _quarantine(day_dir, path: Path, rel_tag):
    qroot = Path(day_dir) / ".ingest" / "quarantine"
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    dst = qroot / rel_tag / f"{path.name}.{stamp}"
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        shutil.move(str(path), str(dst))
        return dst
    except Exception:
        return None


def choose_dest_name(day_dir, kind, base_name, card_id, log):
    doc = ensure_copy_json(day_dir)
    for idx in range(1, 1000):
        cand = base_name if idx == 1 else f"{base_name}_{idx}"
        key = f"{kind}/{cand}"
        if kind == "audio":
            d = Path(day_dir) / "AUDIO" / cand
        else:
            d = Path(day_dir) / cand
        if key in doc["cards"]:
            if doc["cards"][key].get("card_id") in (card_id, None):
                return cand, False
            continue
        if d.exists() and any(d.iterdir()):
            # diretorio ja existe sem receipt nosso: nao sobrescreve, cria sufixo
            log.line(colorize(f"  ATENCAO: {d} ja existe sem receipt — usando '{cand}_{idx}' ou proximo sufixo", "yellow"))
            continue
        return cand, idx > 1
    raise Abort(f"nao consegui achar nome livre para {kind}/{base_name}")


def copy_source_to_day(day_dir, src, kind, dest_name, card_id, rows, total, project,
                       log, label_suffix=""):
    """Copia (ou retoma) uma origem para um dia. rows = [(rel, path, size, mtime)]."""
    day_dir = Path(day_dir)
    doc = ensure_copy_json(day_dir)
    if doc.get("project") in (None, ""):
        doc["project"] = project
    key = f"{kind}/{dest_name}"
    dest_subdir = (f"AUDIO/{dest_name}" if kind == "audio" else dest_name)
    dest_root = day_dir / dest_subdir
    existing = doc["cards"].get(key)
    if existing and existing.get("card_id") not in (None, card_id):
        log.line(colorize(f"✖ colisao: {key} ja copiado com outro card_id em {day_dir}", "red", "bold"))
        return False
    card = existing or {
        "kind": kind, "name": dest_name, "dest_subdir": dest_subdir,
        "source": str(src), "card_id": card_id, "status": "partial",
        "started": datetime.now().isoformat(timespec="seconds"), "finished": None,
        "files": {}, "errors": [], "bytes_total": total, "files_total": len(rows),
    }
    card.update({"kind": kind, "name": dest_name, "dest_subdir": dest_subdir,
                 "source": str(src), "card_id": card_id,
                 "bytes_total": total, "files_total": len(rows)})
    card.setdefault("files", {})
    card.setdefault("errors", [])
    card["errors"] = []
    doc["cards"][key] = card
    doc["updated"] = datetime.now().isoformat(timespec="seconds")

    def save():
        doc["updated"] = datetime.now().isoformat(timespec="seconds")
        save_json(copy_json_path(day_dir), doc)

    save()
    bar = Bar(log, f"Copy {dest_name}{label_suffix}", total, "B", "bcyan")
    bar.update(0, extra="iniciando...", force=True)
    done_bytes = 0
    source_missing = False
    for rel, srcp, size, mtime in rows:
        check_cancel()
        if not srcp.is_file():
            source_missing = True
            last_err = FileNotFoundError(f"origem sumiu durante a copia: {srcp}")
            card["files"][rel] = {"size": size, "mtime": mtime, "status": "failed",
                                  "error": str(last_err)}
            card["errors"].append(f"origem sumiu durante a copia ({rel}); cartao NAO liberado")
            save()
            log.line(colorize(f"  ✖ origem sumiu durante a copia: {srcp}", "red", "bold"))
            bar.update(done_bytes, extra=f"falhou {rel}", force=True)
            break
        dst = dest_root / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        part = dst.with_name(dst.name + ".ingest-part")
        part.unlink(missing_ok=True)
        ent = card["files"].get(rel)
        # arquivo ja copiado em execucao anterior: confere hash do destino
        if ent and ent.get("status") == "ok" and dst.is_file() and dst.stat().st_size == size:
            try:
                sha_d, xxh_d = hashes_of_file(dst)
                if sha_d == ent.get("sha256") and (not ent.get("xxh128") or xxh_d == ent.get("xxh128")):
                    done_bytes += size
                    bar.update(done_bytes, extra=f"{rel} (ja OK)")
                    log.record(f"[{key}] SKIP {rel}")
                    continue
            except Exception:
                pass
            q = _quarantine(day_dir, dst, f"{kind}_{dest_name}")
            log.line(colorize(f"  AVISO: destino corrompido/quarentena: {rel} -> {q}", "yellow"))
        elif dst.is_file() and not ent:
            # existe sem receipt: se hash bate com origem, adota; senao quarentena
            try:
                sha_s, xxh_s = hashes_of_file(srcp)
                if dst.stat().st_size == size:
                    sha_d, xxh_d = hashes_of_file(dst)
                    if sha_s == sha_d:
                        card["files"][rel] = {"size": size, "mtime": mtime, "sha256": sha_s,
                                              "xxh128": xxh_s, "status": "ok",
                                              "verified_at": datetime.now().isoformat(timespec="seconds")}
                        save()
                        done_bytes += size
                        bar.update(done_bytes, extra=f"{rel} (adotado)")
                        continue
            except Exception:
                pass
            q = _quarantine(day_dir, dst, f"{kind}_{dest_name}")
            log.line(colorize(f"  AVISO: arquivo existente diferente/quarentena: {rel} -> {q}", "yellow"))

        ok = False
        last_err = None
        dst.parent.mkdir(parents=True, exist_ok=True)
        for attempt in (1, 2):
            try:
                check_cancel()
                # copia streaming com sha256 + xxh128 na mesma leitura
                import hashlib as _hl
                from .hashutil import XXH128
                hs = _hl.sha256(); hx = XXH128(); written = 0
                with open(srcp, "rb") as fi, open(part, "wb") as fo:
                    while True:
                        if is_cancelled():
                            raise Cancelled()
                        b = fi.read(8 << 20)
                        if not b:
                            break
                        hs.update(b); hx.update(b); fo.write(b)
                        written += len(b)
                        bar.update(done_bytes + written, extra=rel, force=False)
                    fo.flush(); os.fsync(fo.fileno())
                sha_s = hs.hexdigest(); xxh_s = hx.hexdigest()
                hx.close()
                try:
                    os.utime(part, (mtime, mtime))
                except Exception:
                    pass
                os.replace(part, dst); fsync_dir(dst.parent)
                sha_d, xxh_d = hashes_of_file(dst)
                if sha_d != sha_s or xxh_d != xxh_s:
                    raise RuntimeError(f"hash do destino nao confere (origem {sha_s[:12]}… destino {sha_d[:12]}…)")
                card["files"][rel] = {
                    "size": size, "mtime": mtime, "sha256": sha_s, "xxh128": xxh_s,
                    "status": "ok", "verified_at": datetime.now().isoformat(timespec="seconds"),
                    "src": str(srcp),
                }
                save()
                done_bytes += size
                bar.update(done_bytes, extra=f"{rel} OK", force=True)
                log.record(f"[{key}] OK {rel} ({human(size)})")
                ok = True
                break
            except Cancelled:
                try:
                    part.unlink(missing_ok=True)
                except Exception:
                    pass
                raise
            except KeyboardInterrupt:
                try:
                    part.unlink(missing_ok=True)
                except Exception:
                    pass
                raise
            except FileNotFoundError as e:
                last_err = e
                try:
                    part.unlink(missing_ok=True)
                except Exception:
                    pass
                source_missing = True
                break
            except Exception as e:
                last_err = e
                try:
                    part.unlink(missing_ok=True)
                except Exception:
                    pass
                if attempt == 1:
                    time.sleep(1)
        if not ok and source_missing:
            card["files"][rel] = {"size": size, "mtime": mtime, "status": "failed",
                                  "error": str(last_err)}
            card["errors"].append(f"origem sumiu durante a copia ({rel}); cartao NAO liberado")
            save()
            log.line(colorize(f"  ✖ origem sumiu durante a copia: {rel}: {last_err}", "red", "bold"))
            bar.update(done_bytes, extra=f"falhou {rel}", force=True)
            break
        if not ok:
            card["files"][rel] = {"size": size, "mtime": mtime, "status": "failed",
                                  "error": str(last_err)}
            card["errors"].append(f"{rel}: {last_err}")
            save()
            log.line(colorize(f"  ✖ FALHOU {rel}: {last_err}", "red", "bold"))
            bar.update(done_bytes, extra=f"falhou {rel}", force=True)

    # confere se o cartao mudou durante a copia (arquivo novo/alterado)
    if not source_missing:
        new_id, new_rows, _ = card_fingerprint(src)
        if new_id != card_id:
            card["errors"].append("conteudo do cartao mudou durante a copia (arquivo novo/alterado); refaca")
            log.line(colorize("  ✖ origem mudou durante a copia — carta NAO liberado", "red", "bold"))

    files_ok = [v for v in card["files"].values() if v.get("status") == "ok"]
    complete = (len(files_ok) == len(rows) and not card["errors"])
    card["status"] = "ok" if complete else "failed"
    card["finished"] = datetime.now().isoformat(timespec="seconds") if complete else None
    card["files_ok"] = len(files_ok)
    save()
    if complete:
        _receipt_csv(day_dir, key, card)
        bar.finish(extra=f"{len(rows)}/{len(rows)} arquivos · {human(total)} · sha256+xxh128 OK · {human_dur(time.time()-bar.start)}", color="green")
        kind_lbl = "AUDIO" if kind == "audio" else "CARTAO"
        log.line(colorize(f"✔ {dest_name}: {kind_lbl} OK — {len(rows)} arquivos, {human(total)}, 100% verificado (sha256+xxh128) — pode ejetar", "bold", "green"))
        return True
    else:
        bar.fail(extra=f"{len(files_ok)}/{len(rows)} arquivos · {len(card['errors'])} erro(s)")
        kind_lbl = "AUDIO" if kind == "audio" else "CARTAO"
        log.line(colorize(f"✖ {dest_name}: {kind_lbl} NAO LIBERADO — {len(card['errors'])} erro(s)", "bold", "red"))
        for e in card["errors"][:20]:
            log.line(colorize(f"  - {e}", "red"))
        return False


def _expand_origin(kind, p):
    """Se a origem for uma pasta que contem cartoes/tapecs (ex DAY_001/A001,A002
    ou pasta com 210226,220226), expande; senao devolve a propria pasta."""
    p = Path(p)
    if kind == "video":
        direct = [x for x in p.iterdir() if x.is_file() and (is_video_file(x) or is_raw_file(x))]
        if direct:
            return [p]
        subs = [d for d in sorted(p.iterdir())
                if d.is_dir() and CARD_RE.match(d.name) and media_kind_dir(d) in ("video", "raw")]
        if subs:
            return subs
        return [p]
    else:
        if list(p.glob("*.WAV")) or list(p.glob("*.wav")):
            return [p]
        subs = [d for d in sorted(p.iterdir()) if d.is_dir() and media_kind_dir(d) == "audio"]
        if subs:
            return subs
        return [p]


def _build_sources(args, log):
    sources = []
    if args.source:
        for s in args.source:
            p = Path(s).expanduser().resolve()
            if not p.is_dir():
                raise Abort(f"origem nao existe: {p}")
            # auto-detecta: pasta so com WAV (sem video/RAW) e audio, mesmo passada em --source
            kind = "audio" if media_kind_dir(p) == "audio" else "video"
            for q in _expand_origin(kind, p):
                sources.append((kind, q))
    if args.audio:
        for s in args.audio:
            p = Path(s).expanduser().resolve()
            if not p.is_dir():
                raise Abort(f"pasta de audio nao existe: {p}")
            for q in _expand_origin("audio", p):
                sources.append(("audio", q))
    if not sources:
        print_disks(log)
        s = ask("Origem (pasta do cartao ou pasta de audio; varias com ';')")
        for part in [x.strip() for x in s.split(";") if x.strip()]:
            p = Path(part).expanduser().resolve()
            if not p.is_dir():
                raise Abort(f"origem nao existe: {p}")
            k = media_kind_dir(p)
            for q in _expand_origin("audio" if k == "audio" else "video", p):
                sources.append(("audio" if k == "audio" else "video", q))
    return sources


def run_copy(args):
    log = Log(echo=True)
    locks = []
    day_dir = None
    res = {"timestamp": datetime.now().isoformat(timespec="seconds"), "command": "copy",
           "status": "FAIL", "day": None, "project": None, "errors": [], "warnings": [],
           "cards": {}, "paths": {}, "write": False}
    try:
        sources = _build_sources(args, log)
        if not sources:
            raise Abort("nenhuma origem informada")
        # identifica cada origem e o tipo
        prepared = []
        for kind, src in sources:
            card_id, rows, total = card_fingerprint(src)
            if not rows:
                raise Abort(f"origem vazia (sem arquivos): {src}")
            raws = [p for p in list_files_recursive(src) if is_raw_file(p)]
            prepared.append({"kind": kind, "src": src, "card_id": card_id, "rows": rows,
                             "total": total, "raws": raws})
            log.line(f"Origem {('cartao' if kind == 'video' else 'audio')}: {src} — {len(rows)} arquivos, {human(total)}")
            if raws:
                exts = sorted({p.suffix.lower() for p in raws})
                log.line(colorize(f"  (inclui {len(raws)} RAW {', '.join(exts)} — copiados como backup; transcode nao decodifica RAW)", "yellow"))

        # destino
        if args.day:
            day_dir = Path(args.day).expanduser().resolve()
            date = day_dir.name.replace("DAY_", "")
            dest_root = day_dir.parent
            why = "--day informado"
        else:
            if args.dest:
                dest_root = Path(args.dest).expanduser().resolve()
            else:
                disks = print_disks(log)
                while True:
                    s = ask("HD de destino dos originais (numero do disco ou caminho)")
                    import re as _re
                    m = _re.match(r"^(\d+)(?::(.*))?$", s or "")
                    if m and disks:
                        idx = int(m.group(1)) - 1
                        if 0 <= idx < len(disks):
                            dest_root = disks[idx]["path"]
                            if m.group(2):
                                dest_root = dest_root / m.group(2).lstrip("/")
                            dest_root = dest_root.expanduser()
                            break
                    pl = Path(s).expanduser().resolve() if s else None
                    if pl and (pl.exists() or pl.parent.exists()):
                        dest_root = pl
                        break
                    log.line("  caminho invalido")
            if dest_root.name.startswith("DAY_"):
                day_dir = dest_root
                date = day_dir.name.replace("DAY_", "")
                dest_root = day_dir.parent
                why = "pasta DAY_ informada como destino"
            else:
                det, why = detect_date_from_sources(sources)
                date = valid_date(args.date) if args.date else None
                if not date:
                    if not args.yes and ui.sys.stdin.isatty():
                        log.line(f"Data detectada: {det} ({why})")
                        while True:
                            v = valid_date(ask("Data do dia (YYYY-MM-DD)", default=det))
                            if v:
                                date = v; break
                            log.line("  data invalida, use YYYY-MM-DD")
                    else:
                        date = det
                day_dir = dest_root / f"DAY_{date}"

        project = safe_name(args.project or dest_root.name)
        res.update({"day": date, "project": project, "day_dir": str(day_dir),
                    "paths": {"day_dir": str(day_dir)},
                    "cards": {}})
        mirrors = []
        mirror_fail = {}
        for m in (args.mirror or []):
            mroot = Path(m).expanduser().resolve()
            if not mroot.is_dir():
                mirror_fail[str(mroot)] = "ponto de montagem/HD2 ausente"
                log.line(colorize(f"  AVISO: espelho {mroot} ausente — seguindo sem espelho", "yellow", "bold"))
                continue
            mirrors.append(mroot / day_dir.name)
        day_dirs = [day_dir] + mirrors
        usable = []
        for dd in day_dirs:
            try:
                dd.mkdir(parents=True, exist_ok=True)
                (dd / ".ingest" / "manifests").mkdir(parents=True, exist_ok=True)
                (dd / ".ingest" / "receipts").mkdir(parents=True, exist_ok=True)
                usable.append(dd)
            except OSError as e:
                if dd == day_dir:
                    raise Abort(f"nao consegui preparar o destino {dd}: {e}")
                mirror_fail[str(dd)] = str(e)
                log.line(colorize(f"  AVISO: espelho {dd} inacessivel ({e}) — seguindo sem espelho", "yellow", "bold"))
        day_dirs = usable
        if mirror_fail:
            res["warnings"].extend(f"espelho {k}: {v}" for k, v in mirror_fail.items())
        # locks (ordem determinística)
        for dd in sorted(day_dirs):
            lk = DayLock(dd, "copy")
            lk.acquire(); locks.append(lk)
        log = Log(log_path(day_dir, "copy"))
        res["write"] = True
        # projeto: preserva o do copy.json existente, a nao ser que --project seja informado
        for dd in day_dirs:
            doc0 = ensure_copy_json(dd)
            if args.project or not doc0.get("cards"):
                doc0["project"] = project
                save_json(copy_json_path(dd), doc0)
            elif dd == day_dir:
                project = doc0.get("project") or project
        res["project"] = project
        stage_banner(log, f"COPY · {project} · DAY_{date}", "bcyan")
        rows_plan = [("Origem(s)", ", ".join(f"{k}:{s.name}" for k, s in sources)),
                     ("Destino", str(day_dir))]
        if mirrors:
            rows_plan.append(("Espelho(s)", ", ".join(str(m) for m in mirrors)))
        for p in prepared:
            rows_plan.append((f"{p['kind']}/{p['src'].name}",
                              f"{len(p['rows'])} arquivos · {human(p['total'])}"
                              + (f" · {len(p['raws'])} RAW (so backup)" if p['raws'] else "")))
        rows_plan.append(("Checksum", "sha256 + xxh128 obrigatorios (copia 100% verificada)"))
        print_box(log, f"COPY  ·  {project}  ·  DAY_{date}", rows_plan, "bcyan")
        if args.dry_run:
            res["status"] = "DRY_RUN"
            res["write"] = False
            write_result(None, res, as_json=args.json, log=log)
            log.line(colorize("DRY-RUN: nada copiado/alterado.", "yellow", "bold"))
            return 0
        if not args.yes and not ask_yes("Iniciar copia (todos os arquivos, com checksum)?", default=True):
            log.line("Cancelado.")
            res["status"] = "CANCELLED"
            return 0

        all_ok = True
        chosen = []
        # 1) cartao sempre -> HD1 (day_dir), com checksum
        for p in prepared:
            src = p["src"]
            kind = p["kind"]
            dest_name, renamed = choose_dest_name(day_dir, kind, src.name, p["card_id"], log)
            if renamed:
                log.line(colorize(f"  AVISO: {src.name} ja existe com outro conteudo -> gravando como {dest_name}", "yellow"))
            ok = copy_source_to_day(day_dir, src, kind, dest_name, p["card_id"], p["rows"], p["total"],
                                    project, log)
            if ok:
                _receipt_csv(day_dir, f"{kind}/{dest_name}", ensure_copy_json(day_dir)["cards"][f"{kind}/{dest_name}"])
            else:
                all_ok = False
            res["cards"].setdefault(dest_name, {})[str(day_dir)] = "ok" if ok else "failed"
            chosen.append((p, dest_name))

        # 2) se HD1 100% OK e ha espelho: HD1 (ja verificado) -> HD2, conferindo de novo o hash
        if all_ok and len(day_dirs) > 1:
            pdoc = ensure_copy_json(day_dir)
            for dd in day_dirs[1:]:
                label = dd.parent.name or str(dd)
                log.line(colorize(f"Espelho: copiando do HD1 verificado para {dd}", "bold", "bcyan"))
                for p, dest_name in chosen:
                    key = f"{p['kind']}/{dest_name}"
                    pent = pdoc["cards"].get(key, {})
                    sub = pent.get("dest_subdir") or (f"AUDIO/{dest_name}" if p["kind"] == "audio" else dest_name)
                    src_dir = day_dir / sub
                    rows = []; total = 0; bad = []
                    for rel, fi in sorted((pent.get("files") or {}).items()):
                        fp = src_dir / rel
                        if not fp.is_file() or fp.stat().st_size != fi.get("size"):
                            bad.append(rel); continue
                        rows.append((rel, fp, fi.get("size"), int(fi.get("mtime") or fp.stat().st_mtime)))
                        total += fi.get("size") or 0
                    if bad:
                        log.line(colorize(f"  ✖ espelho {label}: HD1 incompleto/corrompido ({bad[:3]})", "red", "bold"))
                        all_ok = False
                        res["cards"].setdefault(dest_name, {})[str(dd)] = "failed"
                        continue
                    ok = copy_source_to_day(dd, src_dir, p["kind"], dest_name, p["card_id"],
                                            rows, total, project, log, label_suffix=f" → {label}")
                    if ok:
                        _receipt_csv(dd, key, ensure_copy_json(dd)["cards"][key])
                    else:
                        all_ok = False
                    res["cards"].setdefault(dest_name, {})[str(dd)] = "ok" if ok else "failed"
        register_known_day(day_dir)
        day_res = {"status": "OK" if all_ok else "FAIL",
                   "cards": res["cards"],
                   "objetos": len(prepared)}
        res["status"] = "OK" if all_ok else "FAIL"
        if not all_ok:
            res["errors"] = ["uma ou mais copias falharam — cartao NAO liberado"]
        log.line("")
        status_col = "green" if all_ok else "red"
        log.line(colorize(f"RESUMO: {'OK' if all_ok else 'FAIL'} · {day_dir.name} · {len(prepared)} origem(ns) · {sum(len(p['rows']) for p in prepared)} arquivos · {human(sum(p['total'] for p in prepared))}", "bold", status_col))
        if all_ok:
            log.line(colorize("COPIA 100% VERIFICADA. Cartao(oes) seguro(s) para ejetar.", "bold", "green"))
        write_result(day_dir, res, as_json=args.json, log=log)

        if all_ok and getattr(args, "then_transcode", False):
            log.line("")
            log.line(colorize("--then-transcode: disparando transcode do dia agora...", "bold", "bmagenta"))
            try:
                from .transcode_stage import run_transcode_for_day
                ok_t = run_transcode_for_day(day_dir, log=log, profile=getattr(args, "profile", "36"),
                                             media_dest=getattr(args, "media_dest", None),
                                             do_video=True, do_audio=True, json_out=False)
                if not ok_t:
                    res["status"] = "FAIL"
            except Exception as e:
                log.line(colorize(f"FALHOU transcode automatico: {e}", "red", "bold"))
                res["status"] = "FAIL"
        return 0 if res["status"] == "OK" else 1
    except Cancelled:
        log.line("")
        log.line(colorize("CANCELADO pelo usuario — progresso salvo no copy.json; rode Copy de novo para retomar.", "bold", "yellow"))
        log.line(colorize(f"RESUMO: CANCELADO · {day_dir.name if day_dir else ''} · retomavel", "bold", "yellow"))
        res["status"] = "CANCELLED"; res["errors"] = ["cancelado pelo usuario"]
        return 130
    except Abort as e:
        log.line(colorize(f"FALHOU: {e}", "red", "bold"))
        res["status"] = "FAIL"; res["errors"] = [str(e)]
        log.line(colorize(f"RESUMO: FAIL · {e}", "bold", "red"))
        return 1
    except OSError as e:
        log.line(colorize(f"FALHOU: erro de sistema: {e}", "red", "bold"))
        res["status"] = "FAIL"; res["errors"] = [str(e)]
        log.line(colorize(f"RESUMO: FAIL · erro de sistema: {e}", "bold", "red"))
        return 1
    except KeyboardInterrupt:
        log.line(colorize("\nInterrompido. Rode 'ingest copy' de novo: retoma de onde parou (cartao NAO liberado ate 100%).", "yellow"))
        res["status"] = "INTERRUPTED"; res["errors"] = ["interrompido pelo usuario"]
        return 130
    finally:
        for lk in locks:
            lk.release()
        if res.get("write") and res.get("status") != "DRY_RUN":
            try:
                write_result(day_dir, res, as_json=False, log=None)
            except Exception:
                pass
        log.close()
