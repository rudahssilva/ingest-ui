"""Status consolidado de um dia ou da lista de dias conhecidos."""
from __future__ import annotations
import json
from datetime import datetime
from pathlib import Path

from . import ui
from .ui import Log, colorize, print_box, stage_banner
from .common import (
    DEFAULT_MEDIA_DEST, known_days, choose_day, load_json, default_project,
    day_video_cards, resolve_card_dir, list_video_files, day_audio_dirs,
    find_manifests, copy_json_path, human, report_path, safe_name,
)
from .copy_stage import ensure_copy_json


def _status_rows(day_dir, media_dest=None):
    day_dir = Path(day_dir)
    date = day_dir.name.replace("DAY_", "")
    dest_path = Path(media_dest).expanduser() if media_dest else DEFAULT_MEDIA_DEST
    ale_dir = dest_path / "ALE"
    rows = []
    doc = ensure_copy_json(day_dir)
    cards_copy = doc.get("cards", {})
    if cards_copy:
        ok = sum(1 for c in cards_copy.values() if c.get("status") == "ok")
        files_ok = sum(sum(1 for f in c.get("files", {}).values() if f.get("status") == "ok") for c in cards_copy.values())
        rows.append(("Copy", f"{ok}/{len(cards_copy)} cartao(oes) OK · {files_ok} arquivos verificados (sha256+xxh128)"))
    else:
        rows.append(("Copy", "sem copy.json (rode ingest copy)"))
    # video
    cards = day_video_cards(day_dir)
    vids_man, aud_man = find_manifests(day_dir, ale_dir)
    manif_by_card = {}
    for vp in vids_man:
        m = load_json(vp, {}) or {}
        card = m.get("card") or vp.name
        manif_by_card[card] = m
    if cards:
        for card in cards:
            cdir = resolve_card_dir(day_dir, card)
            n = len(list_video_files(cdir)) if cdir else 0
            m = manif_by_card.get(card)
            done = len(m.get("clips", [])) if m else 0
            ale_ok = ((ale_dir / f"DAY_{date}_{card}.ale").is_file()
                      or (day_dir / ".ingest" / "manifests" / f"DAY_{date}_{card}.ale").is_file())
            if m and m.get("finished") and done >= n and ale_ok:
                n_mxf = sum(len(c.get("outputs", [])) for c in m.get("clips", []))
                st = f"✔ TRANSCODADO ({done}/{n} clipes, {n_mxf} MXF + ALE)"
            elif m and done:
                st = f"… PENDENTE ({done}/{n} clipes)" + ("" if ale_ok else " · sem ALE")
            else:
                st = f"— copiado, transcode pendente ({n} clipes)"
            rows.append((f"Video {card}", st))
    else:
        rows.append(("Video", "nenhum cartao com video copiado"))
    adirs = day_audio_dirs(day_dir)
    if adirs or aud_man:
        am = load_json(aud_man, {}) if aud_man else None
        n_wav = sum(len(list(d.glob("*.WAV"))) + len(list(d.glob("*.wav"))) for d in adirs)
        if am:
            na = len(am.get("audio", []))
            nma = sum(len(a.get("outputs", [])) for a in am.get("audio", []))
            fin = bool(am.get("finished"))
            rows.append(("Audio externo", f"{'✔ TRANSCODADO' if fin else '… PENDENTE'} ({na} WAV → {nma} MXF)"))
        else:
            rows.append(("Audio externo", f"— copiado, transcode pendente ({n_wav} WAV)"))
    else:
        rows.append(("Audio externo", "— nenhum WAV copiado"))
    # AAF
    aaf_avid = ale_dir / f"{day_dir.name}_syncmap.aaf"
    aaf_day = day_dir / ".ingest" / f"{day_dir.name}_syncmap.aaf"
    aaf_exists = aaf_avid.is_file() or aaf_day.is_file()
    rep = report_path(day_dir)
    rep_res = ""
    if rep.is_file():
        try:
            for line in reversed(rep.read_text(encoding="utf-8", errors="replace").splitlines()):
                if line.startswith("RESULTADO:"):
                    rep_res = line.split(":", 1)[1].strip(); break
        except Exception:
            pass
    if aaf_exists:
        rows.append(("AAF syncmap", f"✔ GERADO {aaf_avid}" + (f" · relatorio {rep_res}" if rep_res else " · sem relatorio")))
    elif (vids_man or aud_man):
        rows.append(("AAF syncmap", "— pendente (rode ingest aaf)"))
    else:
        rows.append(("AAF syncmap", "— aguardando transcode"))
    return rows


def run_status(args):
    log = Log(echo=True)
    days = []
    if getattr(args, "day", None):
        days = [choose_day(args.day, log)]
    else:
        days = known_days()
        if not days:
            # tenta a pasta atual se for um dia
            cwd = Path.cwd()
            if cwd.name.startswith("DAY_"):
                days = [cwd]
    if not days:
        log.line(colorize("Nenhum dia conhecido. Use: ingest status /caminho/DAY_YYYY-MM-DD", "yellow"))
        return 1
    json_out = bool(getattr(args, "json", False))
    out = {}
    for d in days:
        rows = _status_rows(d, getattr(args, "media_dest", None))
        title = f"STATUS · {default_project(d)} · {d.name}"
        print_box(log, title, rows, "cyan")
        log.line(colorize(f"  {d}", "gray"))
        out[d.name] = {k: v for k, v in rows}
    if len(days) == 1:
        log.line(colorize(f"RESUMO: STATUS · {days[0].name}", "bold", "cyan"))
    if json_out:
        log.line(json.dumps(out, ensure_ascii=False))
    return 0
