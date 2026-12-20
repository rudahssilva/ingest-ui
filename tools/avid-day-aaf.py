#!/usr/bin/env python3
"""avid-day-aaf.py -- gera o AAF do dia (syncmap por timecode) a partir dos
manifestos do ingest (video MXF OP-Atom) + audios externos (WAV BWF) opcionais.

- Videos: link_external_mxf (mob_id = UMID do material package do MXF do bmx).
- Audios externos: manifest de MXF OP-Atom de audio (--audio-manifest; ligados
  por UMID) ou WAVs via AMA (--audio-dir, legado). TODOS entram no syncmap,
  mesmo os que nao sobrepoem video nenhum.
- CompositionMob: Timecode + 1 trilha de video POR CAMERA (cartao/A001, A002...)
  + audio de camera por camera + audio externo por aparelho/canal. Nada e
  sobrescrito: se dois itens do mesmo grupo se sobrepoem em TC, o conflitante
  vai para uma trilha extra e gera AVISO. TC invalido/estranho gera AVISO e o
  item entra no lugar que o TC indica (mesmo que seja num lugar aleatorio).
"""
from __future__ import annotations
import argparse, json, os, re, signal, subprocess, sys
from pathlib import Path
from urllib.parse import quote

import aaf2
from aaf2 import ama
from aaf2.rational import AAFRational
from aaf2.mobs import MasterMob, SourceMob
from aaf2.components import SourceClip

RATE = AAFRational("24/1")
FPS = 24
SAMPLES_PER_FRAME = 48000 // FPS  # 2000

# locator dos WAVs (fallback legado AMA): no Avid/Wine o Audio precisa de um
# caminho Windows. Configure o mapeamento host->drive em INGEST_WIN_DRIVE_MAP,
# separado por ';': "/media/me/ATLAS=E:/;/media/me/AVID=I:/"
def _drive_pairs():
    pairs = []
    for item in (os.environ.get("INGEST_WIN_DRIVE_MAP") or "").split(";"):
        if "=" not in item:
            continue
        host, win = item.split("=", 1)
        host = os.path.expanduser(os.path.expandvars(host.strip()))
        win = win.strip()
        if not host or not win:
            continue
        if not host.endswith("/"):
            host += "/"
        if not win.endswith("/"):
            win += "/"
        pairs.append((host, win))
    return pairs


_DRIVE_PAIRS = _drive_pairs()


def _win_locator(f, absolute_path):
    p = str(absolute_path)
    for pref, drive in _DRIVE_PAIRS:
        if p.startswith(pref):
            p = drive + p[len(pref):]
            break
    n = f.create.NetworkLocator()
    n["URLString"].value = "file:///" + quote(p, safe="/")
    return n

ama.create_network_locator = _win_locator


def tc_frames(tc: str) -> int:
    h, mi, s, f = map(int, tc.split(":"))
    return ((h * 60 + mi) * 60 + s) * FPS + f


def tc_frames_safe(tc, label, warnings):
    try:
        return tc_frames(str(tc))
    except Exception:
        warnings.append(f"TC invalido/ilegivel em {label}: {tc!r} -> tratado como 00:00:00:00")
        return 0


def fad_frames(n: int) -> str:
    n = int(n)
    return f"{n // (FPS*3600):02d}:{(n // (FPS*60)) % 60:02d}:{(n // FPS) % 60:02d}:{n % FPS:02d}"


def wav_info(path: Path):
    meta = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)],
        capture_output=True, text=True).stdout)
    st = next(s for s in meta["streams"] if s["codec_type"] == "audio")
    fmt = meta["format"]
    tags = fmt.get("tags", {})
    tr = tags.get("time_reference")
    if tr is None:
        raise RuntimeError(f"{path.name}: sem time_reference no BWF")
    tr = int(tr)
    frames = int(round(float(fmt["duration"]) * FPS))
    start = int(round(tr / SAMPLES_PER_FRAME))
    samples = int(st.get("duration_ts") or round(float(fmt["duration"]) * int(st["sample_rate"])))
    return {"path": str(path), "name": path.name, "tc": start, "frames": frames,
            "channels": int(st["channels"]), "sample_rate": int(st["sample_rate"]),
            "samples": samples, "duration": float(fmt["duration"]), "meta": meta}


def allocate_lanes(items, warnings, group_label):
    """Coloca itens (st, length, ...) em trilhas que nunca se sobrepoem.
    Item que conflita com o que ja esta na trilha vai para uma trilha extra."""
    lanes = []  # {"end": int, "items": [...]}
    for it in sorted(items, key=lambda x: (x["st"], x.get("name", ""))):
        length = max(1, int(it["length"]))
        placed = False
        for li, lane in enumerate(lanes):
            if it["st"] >= lane["end"]:
                lane["items"].append(it)
                lane["end"] = it["st"] + length
                placed = True
                break
        if not placed:
            if lanes:
                warnings.append(
                    f"sobreposicao de TC em {group_label}: '{it.get('name')}' "
                    f"(TC {fad_frames(it['st'])}, {length}f) conflita com a trilha principal "
                    f"-> jogado para trilha extra")
            lanes.append({"end": it["st"] + length, "items": [it]})
    return [l["items"] for l in lanes]


def camera_key(card):
    """A001/A002 -> camera A; B001 -> camera B; nomes fora do padrao ficam separados"""
    m = re.match(r"^([A-Za-z])\d+$", str(card))
    return m.group(1).upper() if m else str(card)


def group_by_camera(by_card, info=None, only_with_audio=False):
    cams = {}
    for card in sorted(by_card):
        cs = by_card[card]
        if only_with_audio:
            cs = [c for c in cs if len(info[c["clip"]]["sound"]) > 0]
        if not cs:
            continue
        key = camera_key(card)
        g = cams.setdefault(key, {"cards": [], "clips": []})
        g["cards"].append(card)
        g["clips"].extend(cs)
    return cams


def camera_lanes(cams):
    """Agrupa cameras em trilhas: cameras que NUNCA se sobrepoem no TC podem
    dividir a mesma trilha; cameras que rodaram ao mesmo tempo ganham trilhas
    separadas (multicam)."""
    lanes = []
    order = sorted(cams.items(), key=lambda kv: min(c["tc_fr"] for c in kv[1]["clips"]))
    for key, g in order:
        ivs = [(c["tc_fr"], c["tc_fr"] + c["length"]) for c in g["clips"]]
        placed = False
        for lane in lanes:
            if all(not (a < d and c < b) for (a, b) in ivs for (c, d) in lane["ivs"]):
                lane["ivs"].extend(ivs)
                lane["keys"].append(key)
                placed = True
                break
        if not placed:
            lanes.append({"ivs": list(ivs), "keys": [key]})
    return lanes


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--manifest", action="append", default=[], help="manifestos de video (0+; sem video = audio-only)")
    ap.add_argument("--out", required=True)
    ap.add_argument("--name", default="DAY_001")
    ap.add_argument("--audio-dir", default=None, help="pasta de WAVs BWF externos (legado AMA; TODOS entram)")
    ap.add_argument("--audio-manifest", default=None, help="audio.manifest.json do avid-ingest-audio.py (MXF de audio por UMID)")
    ap.add_argument("--warnings-out", default=None, help="grava aqui a lista de avisos (json)")
    args = ap.parse_args()
    def _sig_handler(signum, frame):
        raise KeyboardInterrupt
    try:
        signal.signal(signal.SIGINT, _sig_handler)
        signal.signal(signal.SIGTERM, _sig_handler)
    except Exception:
        pass

    warnings = []
    clips = []
    for mpath in args.manifest:
        m = json.loads(Path(mpath).read_text())
        card = m.get("card") or Path(mpath).parent.name
        for c in m["clips"]:
            outs = {o["track"]: o["file"] for o in c["outputs"]}
            clips.append({**c, "card": card, "v": outs["V01"], "a1": outs.get("A01"), "a2": outs.get("A02")})
    clips.sort(key=lambda c: (tc_frames_safe(c.get("tc"), c.get("clip"), warnings), c.get("clip", "")))
    for c in clips:
        c["tc_fr"] = tc_frames_safe(c.get("tc"), c.get("clip"), warnings)
        if not c.get("frames") or int(c["frames"]) <= 0:
            warnings.append(f"video sem duracao valida: {c.get('clip')} frames={c.get('frames')}")
            c["length"] = 1
        else:
            c["length"] = int(c["frames"])

    # audios externos: manifesto de MXF de audio (preferido) ou WAVs (AMA link antigo)
    audio = []
    if args.audio_manifest:
        am = json.loads(Path(args.audio_manifest).read_text())
        audio = list(am["audio"])
    elif args.audio_dir:
        for w in sorted(list(Path(args.audio_dir).glob("*.WAV")) + list(Path(args.audio_dir).glob("*.wav"))):
            try:
                audio.append(wav_info(w))
            except Exception as e:
                warnings.append(f"WAV ignorado (sem TC valido/ilegivel): {w.name}: {e}")
    for a in audio:
        if a.get("frames") is None or int(a["frames"]) <= 0:
            warnings.append(f"audio sem duracao valida: {a.get('name')} frames={a.get('frames')}")
            a["length"] = 1
        else:
            a["length"] = int(a["frames"])
        if not isinstance(a.get("tc"), int) or a["tc"] < 0:
            warnings.append(f"TC invalido em audio {a.get('name')}: {a.get('tc')!r} -> 0")
            a["tc"] = 0
    audio.sort(key=lambda a: (a["tc"], a["name"]))
    if not clips and not audio:
        warnings.append("nenhum clipe de video nem audio externo no syncmap (AAF so com TC)")

    # ---- avisos de TC estranho / fora da janela do dia ----
    starts = [c["tc_fr"] for c in clips] + [a["tc"] for a in audio]
    if starts:
        s = sorted(starts)
        med = s[len(s)//2]
        limit = 9 * 3600 * FPS  # 9h do mediano
        for c in clips:
            if abs(c["tc_fr"] - med) > limit or c["tc_fr"] == 0:
                warnings.append(f"TC suspeito de video: {c['clip']} TC {c['tc']} (mediana do dia {fad_frames(med)})")
        for a in audio:
            if abs(a["tc"] - med) > limit or a["tc"] == 0:
                warnings.append(f"TC suspeito de audio: {a['name']} TC {fad_frames(a['tc'])} (mediana do dia {fad_frames(med)})")
    # ordem por nome do arquivo vs TC (dentro de cada cartao)
    by_card = {}
    for c in clips:
        by_card.setdefault(c["card"], []).append(c)
    for card, cs in sorted(by_card.items()):
        cs_fname = sorted(cs, key=lambda c: c.get("clip", ""))
        prev = None
        for c in cs_fname:
            if prev is not None and c["tc_fr"] < prev["tc_fr"]:
                warnings.append(f"TC fora de ordem no cartao {card}: {c['clip']} TC {c['tc']} vem depois de {prev['clip']} TC {prev['tc']} na ordem dos arquivos")
            prev = c
    # audio sem imagem
    vranges = [(c["tc_fr"], c["tc_fr"] + c["length"]) for c in clips]
    for a in audio:
        if not any(a["tc"] < ve and vs < a["tc"] + a["length"] for vs, ve in vranges):
            warnings.append(f"som sem imagem correspondente: {a['name']} TC {fad_frames(a['tc'])} {a['length']}f (entra no syncmap do mesmo jeito)")

    t0 = min([c["tc_fr"] for c in clips] + [a["tc"] for a in audio],
             default=0)

    total_items = len(clips) + len(audio)
    done_items = 0

    def report_progress(kind, name):
        nonlocal done_items
        done_items += 1
        if total_items:
            print(f"PROGRESS {done_items}/{total_items} {kind} {name}", flush=True)

    with aaf2.open(args.out, "w") as f:
        info = {}
        for c in clips:
            name = c["clip"]
            fname = Path(c["source"]).name if c.get("source") else name  # ex A001_..._C001.mov
            vmobs = f.content.link_external_mxf(c["v"])
            mm = next(m for m in vmobs if isinstance(m, MasterMob))
            mm.name = fname
            clip_mobs = list(vmobs)
            for key in ("a1", "a2"):
                if c.get(key):
                    clip_mobs.extend(f.content.link_external_mxf(c[key]))
            for m in clip_mobs:
                if isinstance(m, SourceMob) and (not m.name or m.name == "Mob"):
                    m.name = fname
            snd = [s for s in mm.slots if s.media_kind == "Sound"]
            if len(snd) > 2 or len([s for s in mm.slots if s.media_kind == "Picture"]) != 1:
                raise RuntimeError(f"{name}: slots inesperados no MasterMob {[(s.slot_id,str(s.media_kind)) for s in mm.slots]}")
            # Timecode do clipe no MasterMob (slot extra no fim)
            tcslot = mm.create_timeline_slot(RATE)
            tcomp = f.create.Timecode(fps=FPS, drop=False, length=c["length"])
            tcomp.start = c["tc_fr"]
            tcslot.segment = tcomp
            tcslot["PhysicalTrackNumber"].value = 1
            tcslot.name = "TC1"
            pic_slot = next(s for s in mm.slots if s.media_kind == "Picture")
            snd_slots = [s.slot_id for s in mm.slots if s.media_kind == "Sound"]
            info[name] = {"mob": mm, "pic": pic_slot.slot_id, "sound": snd_slots,
                          "frames": c["length"], "tc": c["tc_fr"], "file": c["source"],
                          "card": c["card"], "name": name}
            print(f"  {name}: mob {str(mm.mob_id)[-22:]} slots {[(s.slot_id, str(s.media_kind), str(s.edit_rate)) for s in mm.slots]} {c['frames']}f TC {c['tc']}")
            report_progress("video", name)

        # ---- audios externos ----
        ainfo = []
        for a in audio:
            if a.get("outputs"):
                # MXF OP-Atom de audio (bmx): link por UMID, igual ao video
                files = a["outputs"]
                vmobs = f.content.link_external_mxf(files[0])
                mm = next(m for m in vmobs if isinstance(m, MasterMob))
                mm.name = a["name"]
                amobs = list(vmobs)
                for extra in files[1:]:
                    amobs.extend(f.content.link_external_mxf(extra))
                for m in amobs:
                    if isinstance(m, SourceMob) and (not m.name or m.name == "Mob"):
                        m.name = a["name"]
                snd = [s for s in mm.slots if s.media_kind == "Sound"]
                if len(snd) != a["channels"]:
                    raise RuntimeError(f"{a['name']}: esperava {a['channels']} slots de som, veio {len(snd)}")
            else:
                # fallback antigo: AMA-link WAV
                res = f.content.create_ama_link(a["path"], a["meta"])
                mm = res[0]
                for m in res[1:]:
                    m.name = a["name"]
                for m in res:
                    for s in m.slots:
                        if s.media_kind == "Sound" and getattr(s.segment, "length", None) == 0:
                            s.segment.length = a["samples"]
                snd = [s for s in mm.slots if s.media_kind == "Sound"]
                if len(snd) != a["channels"]:
                    raise RuntimeError(f"{a['name']}: esperava {a['channels']} slots de som, veio {len(snd)}")
            tcslot = mm.create_timeline_slot(RATE)
            tcomp = f.create.Timecode(fps=FPS, drop=False, length=a["length"])
            tcomp.start = a["tc"]
            tcslot.segment = tcomp
            tcslot["PhysicalTrackNumber"].value = 1
            tcslot.name = "TC1"
            ainfo.append({"mob": mm, "channels": len(snd),
                          "slots": [s.slot_id for s in snd],
                          "frames": a["length"], "tc": a["tc"], "name": a["name"],
                          "tape": a.get("tape") or str(a["name"]).split("_")[0],
                          "source_dir": a.get("source_dir") or str(Path(a.get("path", "")).parent)})
            print(f"  AUDIO mob {a['name']}: slots {[(s.slot_id,str(s.media_kind),str(s.edit_rate)) for s in mm.slots]} TC {fad_frames(a['tc'])}")
            report_progress("audio", a["name"])

        # ---- composicao ----
        comp = f.create.CompositionMob()
        comp.name = args.name
        f.content.mobs.append(comp)
        total = max([v["tc"] - t0 + v["frames"] for v in info.values()] +
                    [a["tc"] - t0 + a["frames"] for a in ainfo], default=1)
        tc = f.create.Timecode(fps=FPS, drop=False, length=total)
        tc.start = t0
        tcslot = comp.create_timeline_slot(RATE, slot_id=1)
        tcslot.segment = tc
        tcslot["PhysicalTrackNumber"].value = 1

        def add_track(media_kind, track_num, items, slot_name=None):
            slot = comp.create_empty_sequence_slot(RATE, media_kind=media_kind)
            slot["PhysicalTrackNumber"].value = track_num
            if slot_name:
                slot["SlotName"].value = slot_name
            seg = slot.segment
            cur = 0
            for it in sorted(items, key=lambda x: x[0]):
                st, length, mob_id, slot_id = it
                if st > cur:
                    seg.components.append(f.create.Filler(media_kind=media_kind, length=st - cur))
                    cur = st
                elif st < cur:
                    raise RuntimeError(f"sobreposicao na trilha {slot_name}")
                sc = f.create.SourceClip(media_kind=media_kind, start=0, length=length,
                                         mob_id=mob_id, slot_id=slot_id)
                seg.components.append(sc)
                cur += length
            seg.length = total
            return slot

        track_map = []  # (tipo, numero, rotulo)
        # --- video: mesma camera (A001+A002) numa trilha; outra camera so ganha
        # trilha propria se o TC se sobrepoe (multicam). Conflito dentro da mesma
        # camera (TC errado/duplicado) vai para trilha extra + AVISO. ---
        vnum = 0
        cams = group_by_camera(by_card)
        for cam_lane in camera_lanes(cams):
            keys = sorted(cam_lane["keys"])
            cards_in = sorted([cd for k in keys for cd in cams[k]["cards"]])
            cs = [c for k in keys for c in cams[k]["clips"]]
            groups = [{"st": c["tc_fr"], "length": c["length"], "mob_id": info[c["clip"]]["mob"].mob_id,
                       "slot_id": info[c["clip"]]["pic"], "name": c["clip"]} for c in cs]
            lanes = allocate_lanes(groups, warnings, f"video/{'+'.join(keys)}")
            for li, lane in enumerate(lanes):
                vnum += 1
                label = f"V{vnum} ({'+'.join(cards_in)})" + (" extra" if li > 0 else "")
                add_track("picture", vnum, [(it["st"] - t0, it["length"], it["mob_id"], it["slot_id"]) for it in lane],
                          slot_name=f"V{vnum}")
                track_map.append(("picture", vnum, label))
        # --- audio camera: mesma regra do video (mesma camera compartilha
        # trilhas; outra camera so ganha par proprio se sobrepoe no TC) ---
        anum = 0
        cams_audio = group_by_camera(by_card, info=info, only_with_audio=True)
        for cam_lane in camera_lanes(cams_audio):
            keys = sorted(cam_lane["keys"])
            cards_in = sorted([cd for k in keys for cd in cams_audio[k]["cards"]])
            cs = [c for k in keys for c in cams_audio[k]["clips"]]
            for ch in (0, 1):
                with_ch = [c for c in cs if len(info[c["clip"]]["sound"]) > ch]
                if not with_ch:
                    continue
                groups = [{"st": c["tc_fr"], "length": c["length"], "mob_id": info[c["clip"]]["mob"].mob_id,
                           "slot_id": info[c["clip"]]["sound"][ch], "name": c["clip"]} for c in with_ch]
                lanes = allocate_lanes(groups, warnings, f"audio camera {'+'.join(keys)} ch{ch+1}")
                for li, lane in enumerate(lanes):
                    anum += 1
                    label = f"A{anum} (camera {'+'.join(cards_in)} ch{ch+1})" + (" extra" if li > 0 else "")
                    add_track("sound", anum, [(it["st"] - t0, it["length"], it["mob_id"], it["slot_id"]) for it in lane],
                              slot_name=f"A{anum}")
                    track_map.append(("sound", anum, label))
        # --- audio externo: agrupado por aparelho (tape + pasta) e por canal ---
        devices = {}
        for a in ainfo:
            key = (a["tape"], a["source_dir"])
            devices.setdefault(key, []).append(a)
        for key in sorted(devices, key=lambda k: (str(k[0]), str(k[1]))):
            dev = devices[key]
            maxch = max(a["channels"] for a in dev)
            for ch in range(maxch):
                groups = []
                for a in dev:
                    if ch < a["channels"]:
                        groups.append({"st": a["tc"], "length": a["frames"], "mob_id": a["mob"].mob_id,
                                       "slot_id": a["slots"][ch], "name": a["name"]})
                if not groups:
                    continue
                lanes = allocate_lanes(groups, warnings, f"audio externo {key[0]} ch{ch+1}")
                for li, lane in enumerate(lanes):
                    anum += 1
                    label = f"A{anum} (externo {key[0]} ch{ch+1})" + (" extra" if li > 0 else "")
                    add_track("sound", anum, [(it["st"] - t0, it["length"], it["mob_id"], it["slot_id"]) for it in lane],
                              slot_name=f"A{anum}")
                    track_map.append(("sound", anum, label))

        print(f"AAF {args.out}: {len(clips)} clipes de video ({len(cams) if by_card else 0} camera(s), {len(by_card)} cartao(oes)) + {len(ainfo)} audios externos, "
              f"timeline {total} frames ({total/FPS:.1f}s), TC inicial {fad_frames(t0)}, "
              f"{vnum} trilhas de video, {anum} trilhas de audio")
        for kind, num, label in track_map:
            print(f"  TRACK {('V' if kind == 'picture' else 'A')}{num}: {label}")
        print(f"AVISOS: {len(warnings)}")
        for w in warnings:
            print(f"  AVISO: {w}")

    if args.warnings_out:
        p = Path(args.warnings_out)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.name + ".tmp")
        tmp.write_text(json.dumps(warnings, indent=2, ensure_ascii=False))
        tmp.replace(p)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("Interrompido.", file=sys.stderr)
        sys.exit(130)
    except Exception as e:
        import traceback; traceback.print_exc()
        sys.exit(1)
