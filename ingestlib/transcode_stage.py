"""Etapa 2: transcode video -> DNxHD36 MXF OP-Atom + ALE e audio BWF -> MXF OP-Atom.

Le SO das copias no HD (nao precisa do cartao). Retomavel por clipe/WAV.
"""
from __future__ import annotations
import re, subprocess, sys, time
from datetime import datetime
from pathlib import Path

from . import ui
from .ui import Abort, Log, Bar, colorize, ask, ask_yes, print_box, stage_banner
from .common import (
    AVID_INGEST, AVID_AUDIO, DEFAULT_MEDIA_DEST, DayLock, human, human_dur,
    copy_file_atomic, save_json, load_json, choose_day, register_known_day,
    day_video_cards, resolve_card_dir, day_audio_dirs, list_video_files,
    find_manifests, default_project, log_path, write_result, child_env,
    set_active_child, stop_active_child, is_video_file, is_raw_file, list_files_recursive,
    copy_json_path, Cancelled, is_cancelled, check_cancel, start_cancel_watcher,
)
from .copy_stage import ensure_copy_json


def _run_child_with_bar(cmd, log, bar, parse_mode, abort_on_signal=None):
    import os, signal
    child_env_ = child_env()
    log.record("$ " + " ".join(map(str, cmd)))
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         text=True, bufsize=1, env=child_env_, start_new_session=True)
    set_active_child(p)
    start_cancel_watcher(p)
    tail = []
    avisos = 0
    for line in p.stdout:
        if is_cancelled():
            break
        line = line.rstrip("\n")
        log.record(line)
        tail.append(line); tail = tail[-80:]
        if parse_mode == "video":
            mw = re.match(r"^\s*processando \[(\d+)/(\d+)\]\s+(\S+)", line)
            mc = re.match(r"^\s*\[(\d+)/(\d+)\]\s+(\S+)", line)
            if mw:
                bar.update(bar.done, extra=f"{mw.group(3)} (processando...)", force=True)
            elif mc:
                bar.update(int(mc.group(1)), extra=mc.group(3) + (" (ja OK)" if "ja OK" in line else ""))
            elif "AVISO:" in line:
                avisos += 1
                log.line(colorize("  ⚠ " + line.strip(), "yellow"))
            elif line.startswith("FALHOU"):
                log.line(colorize("  " + line, "red", "bold"))
        else:  # audio
            if "AVISO:" in line:
                avisos += 1
                log.line(colorize("  ⚠ " + line.strip(), "yellow"))
            m = re.match(r"^\s+(\S+\.(?:WAV|wav))(?::|\s)", line)
            if m and "AVISO" not in line:
                bar.update(bar.done + 1, extra=m.group(1) + (" (ja OK)" if "ja OK" in line else ""))
            elif line.startswith("FALHOU"):
                log.line(colorize("  " + line, "red", "bold"))
    rc = p.wait()
    set_active_child(None)
    if is_cancelled():
        raise Cancelled()
    return rc, tail, avisos


def _transcode_core(day_dir, log, profile="36", media_dest=None, do_video=True, do_audio=True,
                    project=None, json_out=False):
    day_dir = Path(day_dir)
    date = day_dir.name.replace("DAY_", "")
    project = project or default_project(day_dir)
    dest_path = Path(media_dest).expanduser() if media_dest else DEFAULT_MEDIA_DEST
    if not dest_path.is_dir():
        raise Abort(f"destino de midia nao encontrado/montado em {dest_path}")
    mxf_dir = dest_path / "Avid MediaFiles" / "MXF" / date.replace("-", "")
    ale_dir = dest_path / "ALE"
    mxf_dir.mkdir(parents=True, exist_ok=True)
    ale_dir.mkdir(parents=True, exist_ok=True)

    res = {"timestamp": datetime.now().isoformat(timespec="seconds"), "command": "transcode",
           "status": "FAIL", "day": date, "project": project, "errors": [], "warnings": [],
           "cards": {}, "audio": {}, "paths": {"day_dir": str(day_dir),
                                               "mxf_dir": str(mxf_dir), "ale_dir": str(ale_dir)}}
    cj = ensure_copy_json(day_dir)
    cards = day_video_cards(day_dir)
    adirs = day_audio_dirs(day_dir)
    # exige receipt de copia ok antes de transcodificar
    if cj.get("cards"):
        for card in cards:
            key = f"video/{card}"
            ent = cj["cards"].get(key)
            if ent is None:
                # tenta card com sufixo / legado
                matches = [v for k, v in cj["cards"].items() if v.get("kind") == "video" and v.get("name") == card]
                ent = matches[0] if matches else None
            if ent is None or ent.get("status") != "ok":
                raise Abort(f"copia do cartao {card} nao esta OK no copy.json — rode 'ingest copy' primeiro")
        if adirs and do_audio:
            for ad in adirs:
                key = f"audio/{ad.name}"
                ent = cj["cards"].get(key)
                if ent is None:
                    # audio copiado como "video" (bug antigo / pasta 210226 na raiz)
                    ent = next((v for k, v in cj["cards"].items()
                                if k.endswith("/" + ad.name) or v.get("name") == ad.name), None)
                if ent is not None and ent.get("status") != "ok":
                    raise Abort(f"copia do audio {ad.name} nao esta OK no copy.json — rode 'ingest copy' primeiro")
    else:
        raise Abort("nenhum receipt de copia (copy.json) neste dia — rode 'ingest copy' primeiro")

    errors = res["errors"]
    all_ok = True
    raw_cards = []
    for card in cards:
        check_cancel()
        cdir = resolve_card_dir(day_dir, card)
        vids = list_video_files(cdir) if cdir else []
        raws = [p for p in list_files_recursive(cdir) if is_raw_file(p)] if cdir else []
        if raws:
            exts = sorted({p.suffix.lower() for p in raws})
            msg = f"{card}: {len(raws)} RAW ({', '.join(exts)}) copiado(s) mas NAO transcodificado(s) (ffmpeg nao decodifica RAW)"
            res["warnings"].append(msg)
            raw_cards.append(card)
            log.line(colorize("  ⚠ " + msg, "yellow"))
        if not vids:
            continue
        if not do_video:
            continue
        ale_name = f"DAY_{date}_{card}"
        stage_banner(log, f"TRANSCODE · VÍDEO {card} — DNxHD {profile} + MXF OP-Atom + ALE ({len(vids)} clipes)", "bmagenta")
        cmd = [sys.executable, str(AVID_INGEST), "--card", str(cdir), "--card-name", card,
               "--limit", "999999", "--mxf-dir", str(mxf_dir), "--ale-dir", str(ale_dir),
               "--ale-name", ale_name, "--project", project, "--profile", profile,
               "--stage", str(dest_path / ".ingest-staging")]
        t0 = time.time()
        bar = Bar(log, f"Video · {card}", len(vids), "clipe", "bmagenta")
        bar.update(0, extra="iniciando...", force=True)
        rc, tail, avisos = _run_child_with_bar(cmd, log, bar, "video")
        if rc != 0:
            bar.fail(extra=f"falhou em {card}")
            for l in tail[-15:]:
                log.line(colorize("  " + l, "red"))
            log.line(colorize(f"✖ TRANSCODE · VÍDEO {card} FALHOU", "bold", "red"))
            errors.append(f"video {card}: " + (tail[-1] if tail else f"codigo {rc}"))
            res["cards"][card] = "failed"
            all_ok = False
            continue
        mpath = ale_dir / f"{ale_name}.manifest.json"
        apath = ale_dir / f"{ale_name}.ale"
        if not mpath.is_file() or not apath.is_file():
            bar.fail(extra=f"falhou em {card}")
            errors.append(f"video {card}: manifesto/ALE nao encontrados")
            res["cards"][card] = "failed"
            all_ok = False
            continue
        copy_file_atomic(mpath, day_dir / ".ingest" / "manifests" / mpath.name)
        copy_file_atomic(apath, day_dir / ".ingest" / "manifests" / apath.name)
        m = load_json(mpath, {})
        n_mxf = sum(len(c.get("outputs", [])) for c in m.get("clips", []))
        finished = m.get("finished") is not None
        bar.finish(extra=f"{len(m.get('clips', []))}/{len(vids)} clipes · {n_mxf} MXF"
                   + (f" · {avisos} avisos" if avisos else "") + f" · {human_dur(time.time()-t0)}",
                   color="green" if finished else "yellow")
        if finished:
            log.line(colorize(f"✔ TRANSCODE · VÍDEO {card} CONCLUÍDO — {len(m.get('clips', []))}/{len(vids)} clipes → {n_mxf} MXF · ALE {apath.name}", "bold", "green"))
            res["cards"][card] = "ok"
        else:
            log.line(colorize(f"✖ TRANSCODE · VÍDEO {card} INCOMPLETO — manifesto sem finished", "bold", "red"))
            errors.append(f"video {card}: manifesto incompleto")
            res["cards"][card] = "failed"
            all_ok = False

    if raw_cards and not cards:
        pass

    # ---- audio externo ----
    if do_audio:
        check_cancel()
        if adirs:
            audio_manifest = ale_dir / f"DAY_{date}_audio.manifest.json"
            total_wavs = sum(len(list(ad.glob("*.WAV"))) + len(list(ad.glob("*.wav"))) for ad in adirs)
            stage_banner(log, f"TRANSCODE · ÁUDIO EXTERNO — WAV → MXF OP-Atom ({total_wavs} WAV)", "bblue")
            vmanifests, _ = find_manifests(day_dir, ale_dir)
            cmd = [sys.executable, str(AVID_AUDIO)]
            for mp in vmanifests:
                cmd += ["--video-manifest", str(mp)]
            for ad in adirs:
                cmd += ["--audio-dir", str(ad)]
            cmd += ["--mxf-dir", str(mxf_dir), "--out-manifest", str(audio_manifest),
                    "--project", project, "--stage", str(dest_path / ".ingest-staging")]
            t0 = time.time()
            bar = Bar(log, "Audio ext", total_wavs, "wav", "bblue")
            bar.update(0, extra="iniciando...", force=True)
            rc, tail, avisos = _run_child_with_bar(cmd, log, bar, "audio")
            if rc != 0:
                bar.fail(extra="falhou")
                for l in tail[-15:]:
                    log.line(colorize("  " + l, "red"))
                log.line(colorize("✖ TRANSCODE · ÁUDIO EXTERNO FALHOU", "bold", "red"))
                errs = [l.strip() for l in tail if l.strip().startswith(("ERRO AUDIO:", "FALHOU:"))][-20:]
                errors.extend(errs or [f"audio: " + (tail[-1] if tail else f"codigo {rc}")])
                res["audio"] = "failed"
                all_ok = False
            else:
                copy_file_atomic(audio_manifest, day_dir / ".ingest" / "manifests" / audio_manifest.name)
                am = load_json(audio_manifest, {})
                nma = sum(len(a.get("outputs", [])) for a in am.get("audio", []))
                bar.finish(extra=f"{len(am.get('audio', []))} WAV → {nma} MXF" + (f" · {avisos} avisos" if avisos else "") + f" · {human_dur(time.time()-t0)}", color="green")
                log.line(colorize(f"✔ TRANSCODE · ÁUDIO EXTERNO CONCLUÍDO — {len(am.get('audio', []))} WAV → {nma} MXF", "bold", "green"))
                res["audio"] = "ok"
        else:
            stage_banner(log, "TRANSCODE · ÁUDIO EXTERNO — PULADO (sem WAV copiado no dia)", "bblue")
            res["audio"] = "skipped"
    else:
        res["audio"] = "skipped"

    if raw_cards:
        log.line(colorize(f"AVISO: RAW nao transcodificado: {', '.join(raw_cards)} — copiado/verificado; transcreva no Resolve/Lightworks se precisar.", "yellow"))

    if not cards and not adirs:
        stage_banner(log, "TRANSCODE — nada para transcodificar (nem video nem audio no dia)", "yellow")
        all_ok = False
        errors.append("nada para transcodificar")

    res["status"] = "OK" if all_ok else "FAIL"
    log.line("")
    log.line(colorize(f"RESUMO: {'OK' if all_ok else 'FAIL'} · transcode {day_dir.name} · "
                      + f"{len(cards)} cartao(oes) · {len(adirs)} audio(s) · {len(errors)} erro(s)", "bold", "green" if all_ok else "red"))
    write_result(day_dir, res, as_json=json_out, log=log)
    return all_ok


def run_transcode_for_day(day_dir, log=None, profile="36", media_dest=None,
                          do_video=True, do_audio=True, json_out=False):
    day_dir = Path(day_dir)
    own_log = log is None
    if log is None:
        log = Log(log_path(day_dir, "transcode"))
    lock = DayLock(day_dir, "transcode")
    try:
        lock.acquire()
        return _transcode_core(day_dir, log, profile=profile, media_dest=media_dest,
                               do_video=do_video, do_audio=do_audio, json_out=json_out)
    except Cancelled:
        log.line(colorize("CANCELADO pelo usuario — retoma de onde parou com 'ingest transcode'.", "bold", "yellow"))
        return False
    except Abort as e:
        log.line(colorize(f"FALHOU: {e}", "red", "bold"))
        return False
    finally:
        lock.release()
        if own_log:
            log.close()


def run_transcode(args):
    log = Log(echo=True)
    lock = None
    res = {"timestamp": datetime.now().isoformat(timespec="seconds"), "command": "transcode",
           "status": "FAIL", "errors": [], "warnings": [], "write": False}
    day_dir = None
    try:
        day_dir = choose_day(getattr(args, "day", None), log)
        res["day"] = day_dir.name.replace("DAY_", "")
        res["paths"] = {"day_dir": str(day_dir)}
        lock = DayLock(day_dir, "transcode")
        lock.acquire()
        log = Log(log_path(day_dir, "transcode"))
        res["write"] = True
        do_video = not getattr(args, "audio_only", False)
        do_audio = not getattr(args, "video_only", False)
        # flags --video/--audio/--all
        if getattr(args, "only_video", False):
            do_audio = False
        if getattr(args, "only_audio", False):
            do_video = False
        ok = _transcode_core(day_dir, log, profile=getattr(args, "profile", "36"),
                             media_dest=getattr(args, "media_dest", None), do_video=do_video, do_audio=do_audio,
                             project=getattr(args, "project", None),
                             json_out=getattr(args, "json", False))
        return 0 if ok else 1
    except Cancelled:
        log.line(colorize("CANCELADO pelo usuario — progresso por clipe/WAV salvo; rode Transcode de novo para retomar.", "bold", "yellow"))
        log.line(colorize(f"RESUMO: CANCELADO · {day_dir.name} · retomavel", "bold", "yellow"))
        return 130
    except Abort as e:
        log.line(colorize(f"FALHOU: {e}", "red", "bold"))
        res["errors"] = [str(e)]
        log.line(colorize(f"RESUMO: FAIL · {e}", "bold", "red"))
        return 1
    except KeyboardInterrupt:
        stop_active_child()
        log.line(colorize("\nInterrompido. Rode 'ingest transcode' de novo para retomar.", "yellow"))
        return 130
    finally:
        if lock:
            lock.release()
        log.close()
