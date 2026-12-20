"""Etapa 3: AAF syncmap por TC + conferencia completa/quick."""
from __future__ import annotations
import json, os, re, subprocess, sys, time
from datetime import datetime
from pathlib import Path

import aaf2
from aaf2 import mxf as amxf
from aaf2.mobs import MasterMob, CompositionMob

from . import ui
from .ui import Abort, Log, Bar, colorize, print_box, stage_banner
from .hashutil import sha256_file
from .common import (
    AVID_AAF, DEFAULT_MEDIA_DEST, DayLock, human, human_dur, copy_file_atomic, load_json, save_json,
    choose_day, find_manifests, default_project, report_path, log_path, write_result,
    child_env, set_active_child, stop_active_child, day_video_cards, resolve_card_dir,
    list_video_files, is_video_file, Cancelled, is_cancelled, check_cancel, start_cancel_watcher,
)


def _cancel_cb(_n):
    if is_cancelled():
        raise Cancelled()


def _mobid_hex(mid):
    s = str(mid)
    if s.startswith("urn:smpte:umid:"):
        s = s[len("urn:smpte:umid:"):]
    return s.replace(".", "").lower().replace("-", "")


def _mxf_summary(path):
    m = amxf.MXFFile(str(path))
    pkgs = list(m.packages())
    mat = next(p for p in pkgs if isinstance(p, amxf.MXFMaterialPackage))
    return {"name": mat.data.get("Name"), "mat": _mobid_hex(mat.mob_id)}


def run_aaf(args):
    log = Log(echo=True)
    lock = None
    day_dir = None
    res = {"timestamp": datetime.now().isoformat(timespec="seconds"), "command": "aaf",
           "status": "FAIL", "day": None, "project": None, "errors": [], "warnings": [],
           "counts": {}, "paths": {}, "quick": bool(getattr(args, "quick", False)), "write": False}
    quick = bool(getattr(args, "quick", False))
    json_out = bool(getattr(args, "json", False))
    try:
        day_arg = getattr(args, "day", None)
        day_dir = choose_day(day_arg, log)
        date = day_dir.name.replace("DAY_", "")
        res["day"] = date
        res["paths"]["day_dir"] = str(day_dir)
        lock = DayLock(day_dir, "aaf")
        lock.acquire()
        log = Log(log_path(day_dir, "aaf"))
        res["write"] = True
        state = load_json(day_dir / ".ingest" / "state.json", {}) or {}
        project = state.get("project") or default_project(day_dir)
        dest_path = Path(getattr(args, "media_dest", None)).expanduser() if getattr(args, "media_dest", None) else DEFAULT_MEDIA_DEST
        ale_dir = dest_path / "ALE"
        mxf_dir = dest_path / "Avid MediaFiles" / "MXF" / date.replace("-", "")

        vids, aud = find_manifests(day_dir, ale_dir)
        if not vids and not (aud and aud.is_file()):
            raise Abort(f"nenhum manifesto de ingestao/transcode em {day_dir}/.ingest/manifests nem em {ale_dir} — rode 'ingest transcode' primeiro")

        log.line("")
        print_box(log, f"AAF / SYNC  ·  {project}  ·  {day_dir.name}",
                  [("Pasta do dia", str(day_dir)), ("Projeto", project)], "cyan")
        log.record(f"=== AAF {day_dir.name} === {datetime.now().isoformat(timespec='seconds')}")

        vmanifests = []
        for vp in vids:
            m = load_json(vp, {})
            if not m or "clips" not in m:
                raise Abort(f"manifesto invalido: {vp}")
            vmanifests.append((vp, m))
        amanifest = aud if (aud and aud.is_file()) else None
        am = load_json(aud, {}) if amanifest else None

        # ---- gate: nao gerar AAF parcial se o dia tem video e o transcode nao terminou ----
        # usa os manifests do dia/ALE e confere contra os cartoes copiados
        cards_on_disk = {}
        for card in day_video_cards(day_dir):
            cdir = resolve_card_dir(day_dir, card)
            n = len(list_video_files(cdir)) if cdir else 0
            if n:
                cards_on_disk[card] = n
        if cards_on_disk:
            vmap = {(m.get("card") or vp.name): (vp, m) for vp, m in vmanifests}
            probs = []
            for card, n_vid in cards_on_disk.items():
                if card not in vmap:
                    partial = ale_dir / f"DAY_{date}_{card}.manifest.json"
                    done = 0
                    if partial.is_file():
                        x = load_json(partial, {})
                        if x and "clips" in x:
                            done = len(x["clips"])
                    probs.append(f"{card}: {done}/{n_vid} clipes — transcode nao concluido (falta manifesto final + ALE)")
                    continue
                vp, m = vmap[card]
                done = len(m.get("clips", []))
                ale_ok = ((ale_dir / f"DAY_{date}_{card}.ale").is_file()
                          or (day_dir / ".ingest" / "manifests" / f"DAY_{date}_{card}.ale").is_file())
                why = []
                if done < n_vid:
                    why.append(f"{done}/{n_vid} clipes")
                if not m.get("finished"):
                    why.append("cartao nao finalizado")
                if not ale_ok:
                    why.append("ALE ausente")
                if why:
                    probs.append(f"{card}: " + ", ".join(why))
            if probs:
                raise Abort("transcode de video INCOMPLETO — nao vou gerar AAF com o dia pela metade:\n  - "
                            + "\n  - ".join(probs)
                            + "\nRode 'ingest transcode' para completar; depois 'ingest aaf'.")

        log.line(colorize("SYNC 1/2 · GERANDO AAF", "bold", "byellow"))
        warnings_path = day_dir / ".ingest" / "sync_warnings.json"
        warnings_path.unlink(missing_ok=True)
        tmp_aaf = day_dir / ".ingest" / f".{day_dir.name}_syncmap.tmp.aaf"
        tmp_aaf.unlink(missing_ok=True)
        aaf_cmd = [sys.executable, str(AVID_AAF)]
        for vp, _ in vmanifests:
            aaf_cmd += ["--manifest", str(vp)]
        if amanifest:
            aaf_cmd += ["--audio-manifest", str(amanifest)]
        aaf_cmd += ["--out", str(tmp_aaf), "--name", f"{day_dir.name}_SYNCMAP",
                    "--warnings-out", str(warnings_path)]
        total_items = sum(len(m.get("clips", [])) for _, m in vmanifests) + (len(am.get("audio", [])) if am else 0)
        t_aaf0 = time.time()
        bar = Bar(log, "AAF", max(1, total_items), "item", "byellow")
        bar.update(0, extra="iniciando...", force=True)
        log.record("$ " + " ".join(map(str, aaf_cmd)))
        check_cancel()
        p = subprocess.Popen(aaf_cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             text=True, bufsize=1, env=child_env(), start_new_session=True)
        set_active_child(p)
        start_cancel_watcher(p)
        tail = []
        for line in p.stdout:
            if is_cancelled():
                break
            line = line.rstrip("\n")
            log.record(line)
            tail.append(line); tail = tail[-80:]
            mp = re.match(r"^PROGRESS (\d+)/(\d+) (\S+) (.*)$", line)
            if mp:
                bar.update(int(mp.group(1)), extra=f"{mp.group(3)} {mp.group(4)}")
            elif line.startswith(("FALHOU", "Traceback")):
                log.line(colorize("  " + line, "red", "bold"))
        rc = p.wait()
        set_active_child(None)
        if is_cancelled():
            tmp_aaf.unlink(missing_ok=True)
            raise Cancelled()
        aaf_info_lines = [l for l in tail if l.startswith(("AAF ", "  TRACK", "AVISOS", "  AVISO"))]
        if rc != 0 or not tmp_aaf.is_file():
            bar.fail(extra="falhou ao gerar o AAF")
            log.line(colorize("✖ SYNC 1/2 · AAF FALHOU:", "bold", "red"))
            for l in tail[-25:]:
                log.line(colorize("  " + l, "red"))
            tmp_aaf.unlink(missing_ok=True)
            res["errors"] = [l.strip() for l in tail if l.strip().startswith(("FALHOU", "Traceback"))][-5:] or [f"AAF falhou (codigo {rc})"]
            return 1
        bar.finish(extra=f"{total_items} itens (video+audio) · {human_dur(time.time()-t_aaf0)}", color="byellow")
        log.line(colorize(f"✔ SYNC 1/2 · AAF GERADO — {total_items} itens", "bold", "green"))
        ale_dir.mkdir(parents=True, exist_ok=True)
        aaf_out = ale_dir / f"{day_dir.name}_syncmap.aaf"
        copy_file_atomic(tmp_aaf, aaf_out)
        tmp_aaf.unlink(missing_ok=True)
        copy_file_atomic(aaf_out, day_dir / ".ingest" / aaf_out.name)

        warnings = load_json(warnings_path, []) or []
        errors = res["errors"]

        def err(msg):
            errors.append(msg)

        def resolve_mxf(pstr):
            p = Path(pstr)
            if p.is_file():
                return p
            alt = Path(mxf_dir) / p.name
            return alt if alt.is_file() else p

        stage_banner(log, "SYNC 2/2 · CONFERÊNCIA — originais (sha256), MXF/UMID, ALE, AAF", "bgreen")
        if quick:
            log.line(colorize("  MODO --quick: sha256 dos originais SERA PULADO (so existencia/tamanho); MXF/UMID/ALE/AAF conferidos normalmente", "yellow", "bold"))
        clips = []
        for vp, m in vmanifests:
            card = m.get("card") or vp.name
            for c in m["clips"]:
                clips.append({**c, "card": card})
        n = len(clips)
        if n:
            bar = Bar(log, "Originais video" + (" (quick)" if quick else ""), n, "arq", "cyan")
            bar.update(0, extra="iniciando...", force=True)
            for i, c in enumerate(clips, 1):
                check_cancel()
                p = Path(c.get("source", ""))
                if not p.is_file():
                    err(f"original de video ausente: {p}")
                elif p.stat().st_size != c.get("size"):
                    err(f"tamanho do original de video mudou: {p}")
                elif quick:
                    pass
                elif c.get("sha256"):
                    try:
                        if sha256_file(p, cb=_cancel_cb) != c["sha256"]:
                            err(f"sha256 NAO confere no original de video: {p}")
                    except OSError as e:
                        err(f"erro lendo original {p}: {e}")
                else:
                    warnings.append(f"original sem sha256 no manifesto: {p}")
                bar.update(i, extra=Path(c.get("source", "")).name)
            bar.finish(extra=(f"{n} originais (quick: so tamanho)" if quick else f"{n} originais conferidos"),
                       color="green" if not errors else "yellow")
        naudio = 0
        if am:
            alist = am.get("audio", [])
            if alist:
                bar = Bar(log, "Originais audio" + (" (quick)" if quick else ""), len(alist), "arq", "blue")
                bar.update(0, extra="iniciando...", force=True)
                for i, a in enumerate(alist, 1):
                    check_cancel()
                    naudio += 1
                    p = Path(a.get("path", ""))
                    if not p.is_file():
                        err(f"original de audio ausente: {p}")
                    elif quick:
                        pass
                    elif a.get("sha256"):
                        try:
                            if sha256_file(p, cb=_cancel_cb) != a["sha256"]:
                                err(f"sha256 NAO confere no original de audio: {p}")
                        except OSError as e:
                            err(f"erro lendo original {p}: {e}")
                    else:
                        warnings.append(f"audio original sem sha256 no manifesto: {p}")
                    bar.update(i, extra=p.name)
                bar.finish(extra=(f"{len(alist)} WAVs (quick: so tamanho)" if quick else f"{len(alist)} WAVs conferidos"),
                           color="green" if not errors else "yellow")

        mxf_v = 0
        if n:
            bar = Bar(log, "MXF video", n, "arq", "magenta")
            bar.update(0, extra="iniciando...", force=True)
            for i, c in enumerate(clips, 1):
                for o in c.get("outputs", []):
                    p = resolve_mxf(o.get("file", ""))
                    if not p.is_file():
                        err(f"MXF de video ausente: {p}"); continue
                    if p.stat().st_size != o.get("bytes"):
                        err(f"tamanho do MXF mudou: {p}"); continue
                    try:
                        sm = _mxf_summary(p)
                    except Exception as e:
                        err(f"MXF ilegivel {p}: {e}"); continue
                    if sm["mat"] != (o.get("umid") or {}).get("mat"):
                        err(f"UMID do MXF nao bate com o manifesto: {p}")
                    elif sm["name"] != c.get("clip"):
                        err(f"nome do material package nao bate: {p} ({sm['name']!r} != {c.get('clip')!r})")
                    mxf_v += 1
                bar.update(i, extra=c.get("clip", ""))
            bar.finish(extra=f"{mxf_v} MXF conferidos", color="green" if not errors else "yellow")
        mxf_a = 0
        if am:
            alist = am.get("audio", [])
            if alist:
                bar = Bar(log, "MXF audio", len(alist), "arq", "yellow")
                bar.update(0, extra="iniciando...", force=True)
                for i, a in enumerate(alist, 1):
                    outs = a.get("outputs", []); sizes = a.get("bytes", [])
                    if len(outs) != len(sizes):
                        err(f"manifesto de audio inconsistente (sem lista de bytes): {a.get('name')}")
                    for idx, pstr in enumerate(outs):
                        p = resolve_mxf(pstr)
                        if not p.is_file():
                            err(f"MXF de audio ausente: {p}"); continue
                        if idx < len(sizes) and p.stat().st_size != sizes[idx]:
                            err(f"tamanho do MXF de audio mudou: {p}"); continue
                        try:
                            sm = _mxf_summary(p)
                        except Exception as e:
                            err(f"MXF de audio ilegivel {p}: {e}"); continue
                        if sm["mat"] != a.get("umid_mat"):
                            err(f"UMID do MXF de audio nao bate: {p}")
                        elif sm["name"] != a.get("name"):
                            err(f"nome do material package de audio nao bate: {p} ({sm['name']!r} != {a.get('name')!r})")
                        mxf_a += 1
                    bar.update(i, extra=a.get("name", ""))
                bar.finish(extra=f"{mxf_a} MXF de audio conferidos", color="green" if not errors else "yellow")
        if mxf_dir.is_dir():
            listed = set()
            for _, m in vmanifests:
                for c in m["clips"]:
                    for o in c.get("outputs", []):
                        listed.add(Path(o["file"]).name)
            if am:
                for a in am.get("audio", []):
                    for pstr in a.get("outputs", []):
                        listed.add(Path(pstr).name)
            actual = {p.name for p in mxf_dir.iterdir() if p.is_file() and p.suffix.lower() == ".mxf"}
            extra = actual - listed
            if extra:
                warnings.append(f"MXF na pasta {mxf_dir} nao referenciados por este dia: {len(extra)}")
        else:
            err(f"pasta MXF nao existe: {mxf_dir}")

        t_ale0 = time.time()
        ale_bar = Bar(log, "ALE + AAF", max(1, len(vmanifests) + 1), "etapa", "green")
        ale_bar.update(0, extra="iniciando...", force=True)
        ale_checked = 0
        ale_done = 0
        for vp, m in vmanifests:
            card = m.get("card") or vp.name
            ale_name = f"DAY_{date}_{card}.ale"
            candidates = [ale_dir / ale_name, day_dir / ".ingest" / "manifests" / ale_name]
            ap = next((x for x in candidates if x.is_file()), None)
            if ap is None:
                err(f"ALE ausente para {card}: {ale_dir / ale_name}")
                ale_done += 1; ale_bar.update(ale_done, extra=card); continue
            try:
                raw = ap.read_text(encoding="utf-8", errors="replace").splitlines()
            except Exception as e:
                err(f"erro lendo ALE {ap}: {e}")
                ale_done += 1; ale_bar.update(ale_done, extra=card); continue
            okh = True
            if not raw or raw[0].strip() != "Heading": okh = False
            if len(raw) < 9 or "FIELD_DELIM\tTABS" not in raw[1]: okh = False
            if "Column" not in raw or "Data" not in raw:
                okh = False
            else:
                ci = raw.index("Column"); di = raw.index("Data")
                cols = raw[ci + 1].split("\t") if ci + 1 < len(raw) else []
                if len(cols) < 40: okh = False
                rows = [l for l in raw[di + 1:] if l.strip()]
                expected_names = {Path(c["source"]).name for c in m["clips"]}
                got_names = {l.split("\t")[0] for l in rows}
                if len(rows) != len(m["clips"]):
                    err(f"ALE {ap.name}: {len(rows)} linhas, esperado {len(m['clips'])}")
                missing = expected_names - got_names
                if missing:
                    err(f"ALE {ap.name}: faltam clipes: {sorted(missing)[:3]}...")
            if not okh:
                err(f"ALE {ap.name}: cabecalho/colunas fora do formato do Resolve")
            ale_checked += 1
            ale_done += 1
            ale_bar.update(ale_done, extra=card)

        ale_bar.update(ale_done, extra="AAF", force=True)
        info = []
        aaf_tracks = []
        try:
            expected = {}
            for c in clips:
                outs = {o["track"]: o for o in c.get("outputs", [])}
                v = outs.get("V01", {})
                name = Path(c.get("source", c["clip"])).name
                expected[("video", name)] = (v.get("umid") or {}).get("mat")
            if am:
                for a in am.get("audio", []):
                    expected[("audio", a["name"])] = a.get("umid_mat")
            with aaf2.open(str(aaf_out), "r") as f:
                mobs = list(f.content.mobs)
                masters = [m for m in mobs if isinstance(m, MasterMob)]
                comps = [m for m in mobs if isinstance(m, CompositionMob)]
                got_masters = {}
                for m in masters:
                    got_masters.setdefault(str(m.name), []).append(_mobid_hex(m.mob_id))
                exp_count = len(clips) + (len(am.get("audio", [])) if am else 0)
                if len(masters) != exp_count:
                    err(f"AAF: {len(masters)} MasterMobs, esperado {exp_count}")
                for (kind, name), umid in expected.items():
                    if name not in got_masters:
                        err(f"AAF: MasterMob ausente para {kind} {name}")
                    elif umid and umid not in got_masters[name]:
                        err(f"AAF: UMID do MasterMob {name} nao bate com o MXF")
                comp_name = f"{day_dir.name}_SYNCMAP"
                comp = next((m for m in comps if str(m.name) == comp_name), None)
                if comp is None:
                    err(f"AAF: CompositionMob '{comp_name}' nao encontrado")
                else:
                    slots = list(comp.slots)
                    info.append(f"AAF CompositionMob '{comp_name}': {len(slots)} slots (1 TC + trilhas)")
                    for s in slots:
                        try:
                            nm = str(s.name) if getattr(s, "name", None) else ""
                        except Exception:
                            nm = ""
                        if nm:
                            aaf_tracks.append(nm)
        except Exception as e:
            err(f"erro abrindo/verificando o AAF {aaf_out}: {e}")
        ale_bar.update(len(vmanifests) + 1, extra="AAF", force=True)
        ale_bar.finish(extra=f"{ale_checked} ALEs + AAF · {human_dur(time.time()-t_ale0)}", color="green" if not errors else "yellow")

        if clips:
            info.append(f"Video: {len(clips)} clipes, {len(vmanifests)} cartoes; MXF video OK: {mxf_v}")
        else:
            info.append("Video: nenhum cartao (audio-only); MXF video OK: 0")
        if am:
            info.append(f"Audio externo: {len(am.get('audio', []))} WAV ({naudio} originais "
                        + ("so existencia/tamanho (quick)" if quick else "verificados")
                        + f"), MXF audio OK: {mxf_a}")
        else:
            info.append("Audio externo: nenhum manifesto de audio neste dia")
        info.append(f"ALE conferidos: {ale_checked}" + ("" if clips else " (sem video)"))
        if errors:
            log.line(colorize(f"✖ SYNC 2/2 · CONFERÊNCIA FALHOU — {len(errors)} erro(s), {len(warnings)} aviso(s)", "bold", "red"))
        else:
            log.line(colorize(f"✔ SYNC 2/2 · CONFERÊNCIA CONCLUÍDA — {len(errors)} erros, {len(warnings)} avisos", "bold", "green"))

        report = []
        report.append(f"Relatorio de sync - {day_dir.name}")
        report.append(f"Gerado em {datetime.now().isoformat(timespec='seconds')}")
        report.append(f"Pasta do dia: {day_dir}")
        report.append(f"AAF: {aaf_out}")
        report.append(f"MXF: {mxf_dir}")
        if quick:
            report.append("MODO --quick: sha256 dos originais foi PULADO (conferido apenas existencia/tamanho).")
        report.append("")
        report.extend(info)
        if aaf_info_lines:
            report.append("")
            report.append("-- AAF --")
            report.extend(aaf_info_lines)
        report.append("")
        report.append(f"AVISOS ({len(warnings)}):")
        for w in warnings:
            report.append(f"  - {w}")
        report.append("")
        report.append(f"ERROS ({len(errors)}):")
        for e in errors:
            report.append(f"  - {e}")
        report.append("")
        result = "PASS" if not errors else "FAIL"
        report.append("RESULTADO: " + result)
        rep_path = report_path(day_dir)
        tmp = rep_path.with_name(rep_path.name + f".tmp-{os.getpid()}")
        tmp.write_text("\n".join(report) + "\n", encoding="utf-8")
        os.replace(tmp, rep_path)

        log.line("")
        if quick:
            info.insert(0, "MODO --quick: sha256 dos originais pulado (so existencia/tamanho)")
        for line in info:
            log.line(colorize("  • " + line, "white"))
        for line in aaf_info_lines:
            if line.startswith("AAF "):
                log.line(colorize("  " + line, "bold", "cyan"))
            elif line.startswith("  TRACK"):
                log.line(colorize("    " + line.strip(), "cyan"))
        if warnings:
            log.line("")
            log.line(colorize(f"AVISOS ({len(warnings)}):", "bold", "yellow"))
            for w in warnings:
                log.line(colorize("  ⚠ " + w, "yellow"))
        if errors:
            log.line("")
            log.line(colorize(f"ERROS ({len(errors)}):", "bold", "red"))
            for e in errors:
                log.line(colorize("  ✖ " + e, "red"))
        log.line("")
        rows = [("AAF", str(aaf_out)), ("Relatorio", str(rep_path)),
                ("Video", (f"{len(clips)} clipes · {mxf_v} MXF conferidos" if clips else "nenhum (audio-only)")),
                ("Audio", (f"{len(am.get('audio', []))} WAV · {mxf_a} MXF conferidos" if am else "sem audio externo")),
                ("Avisos", f"{len(warnings)}" + ("  (ver relatorio)" if warnings else ""))]
        print_box(log, f"RESULTADO  ·  {result}", rows, "green" if not errors else "red")
        log.line(colorize(f"RESUMO: {result} · {day_dir.name} · {len(clips)} clipes · {mxf_v} MXF video · {len(am.get('audio', [])) if am else 0} WAV · {mxf_a} MXF audio · {len(warnings)} avisos · {len(errors)} erros", "bold", "green" if not errors else "red"))
        res.update({
            "status": result, "errors": list(errors), "warnings": list(warnings),
            "counts": {"clipes": len(clips), "cartoes": len(vmanifests), "mxf_video": mxf_v,
                       "audio_wavs": len(am.get("audio", [])) if am else 0, "mxf_audio": mxf_a,
                       "ale": ale_checked, "aaf_items": total_items},
            "paths": {**res.get("paths", {}), "aaf": str(aaf_out), "report": str(rep_path),
                      "mxf_dir": str(mxf_dir), "ale_dir": str(ale_dir)},
        })
        write_result(day_dir, res, as_json=json_out, log=log)
        res["_written"] = True
        return 0 if not errors else 1
    except Cancelled:
        log.line("")
        log.line(colorize("CANCELADO pelo usuario — rode 'ingest aaf' de novo; nada ficou pela metade.", "bold", "yellow"))
        log.line(colorize(f"RESUMO: CANCELADO · {day_dir.name if day_dir else ''} · retomavel", "bold", "yellow"))
        res["status"] = "CANCELLED"; res["errors"] = ["cancelado pelo usuario"]
        return 130
    except Abort as e:
        log.line(colorize(f"FALHOU: {e}", "red", "bold"))
        res["status"] = "FAIL"; res["errors"] = [str(e)]
        log.line(colorize(f"RESUMO: FAIL · {e}", "bold", "red"))
        return 1
    except KeyboardInterrupt:
        stop_active_child()
        log.line(colorize("\nInterrompido. Pode rodar 'ingest aaf' de novo; nada ficou pela metade.", "yellow"))
        res["status"] = "INTERRUPTED"; res["errors"] = ["interrompido pelo usuario"]
        return 130
    finally:
        if lock:
            lock.release()
        if res.get("write") and not res.get("_written") and day_dir is not None:
            try:
                write_result(day_dir, res, as_json=json_out, log=log)
            except Exception:
                pass
        log.close()
