#!/usr/bin/env python3
"""avid-ingest.py -- simula o ingest do set: cartao -> MXF OP-Atom (Avid nativo) + ALE.

Fluxo (tudo offline, sem abrir Avid/Resolve):
  ffmpeg: ProRes -> DNxHD cru (rawvideo) + 2 WAV mono 24/48
  raw2bmx (bmx, -t avid): gera os 3 MXF OP-Atom no perfil "Avid native MXF OPAtom"
      (Material Package com V1/A1/A2 compartilhado entre os 3 arquivos,
       FileSourcePackage por arquivo, PhysicalSourcePackage com nome = tape)
  confere estrutura (aaf2.mxf) + ffprobe + move para <AVID>/Avid MediaFiles/MXF/1
  ALE do cartao + manifesto (sha256 da fonte, timecodes, UMIDs)

Uso:
  avid-ingest.py --card /caminho/A001 --limit 5 --card-name A001
"""
from __future__ import annotations
import argparse, hashlib, json, os, re, shutil, signal, subprocess, sys, time
from fractions import Fraction
from pathlib import Path

VIDEO_EXTS = {".mov", ".mp4", ".m4v", ".mxf", ".mkv", ".avi", ".mts", ".m2ts",
              ".ts", ".mpg", ".mpeg", ".webm", ".wmv", ".flv", ".3gp"}
RAW_EXTS = {".braw", ".r3d", ".ari", ".arx", ".crm", ".nev", ".dng", ".cin", ".x3f"}

_CURRENT_STAGE_FILES = []


def cleanup_current_stage():
    for x in _CURRENT_STAGE_FILES:
        try:
            Path(x).unlink(missing_ok=True)
        except Exception:
            pass
    _CURRENT_STAGE_FILES.clear()


def _sig_handler(signum, frame):
    cleanup_current_stage()
    raise KeyboardInterrupt

from aaf2 import mxf as amxf


def _default_avid_root():
    if os.environ.get("INGEST_AVID"):
        return Path(os.environ["INGEST_AVID"]).expanduser()
    media = (Path(os.environ["INGEST_MEDIA_ROOT"]).expanduser() if os.environ.get("INGEST_MEDIA_ROOT")
             else Path("/run/media") / (os.environ.get("USER") or Path.home().name))
    return media / "AVID"


_AVID_ROOT = _default_avid_root()
DEFAULT_PROJECT = os.environ.get("INGEST_PROJECT") or "INGEST"
MXF_DEFAULT = os.environ.get("AVID_MXF_DEFAULT") or str(_AVID_ROOT / "Avid MediaFiles" / "MXF" / "1")
ALE_DEFAULT = os.environ.get("AVID_ALE_DEFAULT") or str(_AVID_ROOT / "ALE")
STAGE_DEFAULT = os.environ.get("AVID_STAGE_DEFAULT") or str(_AVID_ROOT / ".ingest-staging")
RAW2BMX = os.environ.get("RAW2BMX") or shutil.which("raw2bmx") or str(Path.home() / ".local/bin/raw2bmx")
_LOCAL_LIB = str(Path(os.environ.get("RAW2BMX_LIB") or (Path.home() / ".local/lib")).expanduser())
if os.path.isdir(_LOCAL_LIB) and _LOCAL_LIB not in os.environ.get("LD_LIBRARY_PATH", "").split(":"):
    os.environ["LD_LIBRARY_PATH"] = _LOCAL_LIB + (":" + os.environ["LD_LIBRARY_PATH"] if os.environ.get("LD_LIBRARY_PATH") else "")


def die(msg):
    print(f"ERRO: {msg}", file=sys.stderr); sys.exit(1)


def run(cmd):
    r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if r.returncode != 0:
        raise RuntimeError(f"cmd falhou ({r.returncode}): {' '.join(map(str,cmd))}\n{r.stderr.decode(errors='replace')[-1500:]}")
    return r.stdout


def probe(path):
    out = run(["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)])
    return json.loads(out)


def parse_tc(tc, fps=24):
    m = re.match(r"^(\d\d):(\d\d):(\d\d)[:;](\d\d)$", tc or "")
    if not m:
        return 0
    h, mi, s, f = map(int, m.groups())
    return ((h * 60 + mi) * 60 + s) * fps + f


def tc_from_frames(n, fps=24):
    n = int(n)
    ff = n % fps; ss = (n // fps) % 60; mm = (n // (fps * 60)) % 60; hh = n // (fps * 3600)
    return f"{hh:02d}:{mm:02d}:{ss:02d}:{ff:02d}"


def sha256_file(path, bufsize=8 << 20):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(bufsize)
            if not b: break
            h.update(b)
    return h.hexdigest()


def fsync_dir(path):
    try:
        fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except Exception:
        pass


def write_text_atomic(path, text):
    path = Path(path)
    tmp = path.with_name(path.name + f".tmp-{os.getpid()}")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    fsync_dir(path.parent)


def write_json_atomic(path, obj):
    write_text_atomic(path, json.dumps(obj, indent=2, ensure_ascii=False))


def clip_info(path, fps=24):
    p = probe(path)
    v = next(s for s in p["streams"] if s["codec_type"] == "video")
    a = [s for s in p["streams"] if s["codec_type"] == "audio"]
    tags = p["format"].get("tags", {})
    tc = tags.get("timecode")
    if not tc:
        for s in p["streams"]:
            tc = s.get("tags", {}).get("timecode")
            if tc: break
    tc = tc or "00:00:00:00"
    dur = float(p["format"]["duration"])
    frames = int(v.get("nb_frames") or round(dur * fps))
    return {
        "path": str(path), "name": path.stem,
        "codec": v.get("codec_name"), "profile": v.get("profile"),
        "width": int(v["width"]), "height": int(v["height"]),
        "fps": v.get("r_frame_rate"), "pix_fmt": v.get("pix_fmt"),
        "frames": frames, "duration": dur, "tc": tc,
        "audio_channels": sum(int(x.get("channels", 0)) for x in a),
        "first_audio_channels": int(a[0].get("channels", 0)) if a else 0,
        "audio_streams": len(a),
        "size": int(p["format"]["size"]),
        "creation_time": tags.get("creation_time", ""),
        "camera": tags.get("com.blackmagic-design.camera.cameraType", ""),
        "encoder": tags.get("encoder", ""),
        "tags": tags,
    }


# ---------- MXF (bmx) ----------

def mobid_hex(mid):
    s = str(mid)
    if s.startswith("urn:smpte:umid:"):
        s = s[len("urn:smpte:umid:"):]
    return s.replace(".", "").lower()


def mxf_summary(path):
    m = amxf.MXFFile(str(path))
    pkgs = list(m.packages())
    mat = next(p for p in pkgs if isinstance(p, amxf.MXFMaterialPackage))
    src = [p for p in pkgs if isinstance(p, amxf.MXFSourcePackage)]
    tracks = []
    for t in mat.iter_strong_refs("Slots"):
        d = t.data
        tracks.append({"slot": d.get("SlotID"), "name": d.get("SlotName"),
                       "rate": str(d.get("EditRate")), "ptn": d.get("PhysicalTrackNumber")})
    return {
        "name": mat.data.get("Name"), "mat": mobid_hex(mat.mob_id),
        "sources": [{"name": p.data.get("Name"), "id": mobid_hex(p.mob_id)} for p in src],
        "tracks": tracks,
    }


def encode_video_raw(src: Path, dst: Path, w, h, bitrate, pix_fmt):
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
           "-i", str(src), "-an",
           "-vf", f"scale={w}:{h}:flags=lanczos,format={pix_fmt}",
           "-c:v", "dnxhd", "-b:v", bitrate, "-pix_fmt", pix_fmt,
           "-f", "rawvideo", str(dst)]
    run(cmd)


def encode_audio_wav(src: Path, dst: Path, ch: int):
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
           "-i", str(src), "-vn", "-map", "0:a:0",
           "-af", f"pan=mono|c0=c{ch}",
           "-c:a", "pcm_s24le", "-ar", "48000", "-f", "wav", str(dst)]
    run(cmd)


def mux_avid(stage: Path, clip: str, src: Path, tc: str, fps: int, vc3opt: str, project: str, tape: str, has_audio: bool = True):
    prefix = stage / clip
    cmd = [RAW2BMX, "-t", "avid",
           "-o", str(prefix),
           "--project", project, "--tape", tape, "--clip", clip,
           "--import", str(src),
           "-f", str(fps), "-y", tc,
           vc3opt, str(stage / f"{clip}.dnxhd")]
    if has_audio:
        cmd += ["--wave", str(stage / f"{clip}.a1.wav"),
                "--wave", str(stage / f"{clip}.a2.wav")]
    run(cmd)
    out = {"V01": stage / f"{clip}_v1.mxf"}
    if has_audio:
        out.update({"A01": stage / f"{clip}_a1.mxf", "A02": stage / f"{clip}_a2.mxf"})
    for k, p in out.items():
        if not p.exists():
            raise RuntimeError(f"raw2bmx nao gerou {p} (esperado {k})")
    return out


# ---------- ALE (formato do "Export ALE" do Resolve: colunas numa linha so, separadas por TAB) ----------

RESOLVE_COLS = ["Name", "Tracks", "Start", "End", "Take", "Tape", "UNC", "FPS", "Reel", "Scene",
                "Shoot date", "Manufacturer", "Source Resolution", "Source Bit Depth", "DESCRIPT",
                "Comments", "Audio SR", "Audio Bit Depth", "Sound TC", "Auxiliary TC1", "KN Start",
                "Source File Path", "Display Name", "Sync Audio", "Sync Audio OffsetMs", "Camera ID",
                "Camera FPS", "ISO", "Camera Type", "Camera Firmware", "LUT Used", "ND Filter",
                "Camera #", "Camera Manufacturer", "White Point (Kelvin)", "Shutter Angle", "Tag",
                "Safe Area", "Clip Number", "Environment", "Day / Night", "Color Space Notes",
                "Gamma Notes", "White Balance Tint", ""]


def ale_row(info, clip, card):
    tags = info.get("tags", {})
    frames = info["frames"]; start = info["tc"]
    end_tc = tc_from_frames(parse_tc(start) + frames)  # Resolve: End = Start + Duration (exclusivo)
    fname = Path(info["path"]).name
    ct = info.get("creation_time") or ""
    shoot_date = ct[:10].replace("-", ":") if len(ct) >= 10 else ""
    depth = 10 if "10" in (info.get("pix_fmt") or "") else 8
    cam_type = tags.get("com.blackmagic-design.camera.cameraType", info.get("camera", ""))
    g = lambda k, d="": tags.get(k, d)
    row = {
        "Name": fname,
        "Tracks": "VA1A2" if info.get("first_audio_channels", 0) > 0 else "V",
        "Start": start,
        "End": end_tc,
        "Take": g("com.apple.proapps.shot"),
        "Tape": card,
        "UNC": str(info["path"]),
        "FPS": "24",
        "Reel": g("com.apple.proapps.reel"),
        "Scene": g("com.apple.proapps.scene"),
        "Shoot date": shoot_date,
        "Manufacturer": "ffmpeg/bmx",
        "Source Resolution": f"{info['width']}x{info['height']}",
        "Source Bit Depth": str(depth),
        "Audio SR": "48000",
        "Audio Bit Depth": "24",
        "Sound TC": start,
        "Auxiliary TC1": start,
        "Source File Path": str(info["path"]),
        "Display Name": fname,
        "Camera ID": g("com.blackmagic-design.camera.uuid"),
        "Camera FPS": g("com.blackmagic-design.camera.projectFPS", "24"),
        "ISO": g("com.blackmagic-design.camera.iso"),
        "Camera Type": cam_type,
        "Camera Firmware": g("com.blackmagic-design.camera.firmware"),
        "LUT Used": g("com.blackmagic-design.camera.look.LUTName"),
        "ND Filter": g("com.blackmagic-design.camera.ndFilter"),
        "Camera Manufacturer": g("com.apple.proapps.manufacturer"),
        "White Point (Kelvin)": g("com.blackmagic-design.camera.whiteBalanceKelvin"),
        "Shutter Angle": g("com.blackmagic-design.camera.shutterAngle"),
        "Tag": "0",
        "Safe Area": g("com.blackmagic-design.camera.guides.safeArea"),
        "Clip Number": g("com.apple.proapps.clipID", clip),
        "Environment": g("com.blackmagic-design.camera.environment"),
        "Day / Night": g("com.blackmagic-design.camera.dayNight"),
        "Color Space Notes": cam_type,
        "Gamma Notes": g("com.apple.proapps.customgamma"),
        "White Balance Tint": g("com.blackmagic-design.camera.whiteBalanceTint"),
    }
    return "\t".join(row.get(c, "") for c in RESOLVE_COLS)


def write_ale(path: Path, rows, card):
    out = ["Heading",
           "FIELD_DELIM\tTABS",
           "VIDEO_FORMAT\t1080",
           "AUDIO_FORMAT\t48khz",
           "FPS\t24",
           "",
           "Column",
           "\t".join(RESOLVE_COLS),
           "",
           "Data"] + rows
    write_text_atomic(path, "\r\n".join(out) + "\r\n")


# ---------- main ----------

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--card", required=True)
    ap.add_argument("--card-name", default=None)
    ap.add_argument("--limit", type=int, default=5)
    ap.add_argument("--mxf-dir", default=MXF_DEFAULT)
    ap.add_argument("--ale-dir", default=ALE_DEFAULT)
    ap.add_argument("--ale-name", default=None, help="nome do .ale/.manifest (default = card)")
    ap.add_argument("--stage", default=STAGE_DEFAULT)
    ap.add_argument("--profile", default="36", choices=["36", "145", "175x"])
    ap.add_argument("--width", type=int, default=1920)
    ap.add_argument("--height", type=int, default=1080)
    ap.add_argument("--fps", type=int, default=24)
    ap.add_argument("--project", default=DEFAULT_PROJECT)
    ap.add_argument("--no-hash", action="store_true")
    args = ap.parse_args()
    try:
        signal.signal(signal.SIGINT, _sig_handler)
        signal.signal(signal.SIGTERM, _sig_handler)
    except Exception:
        pass

    if not Path(RAW2BMX).exists():
        die(f"raw2bmx nao encontrado ({RAW2BMX})")

    card_dir = Path(args.card)
    card = args.card_name or card_dir.name
    if not card_dir.is_dir(): die(f"cartao nao existe: {card_dir}")
    all_files = sorted([p for p in card_dir.iterdir() if p.is_file() and not p.name.startswith(".")])
    raws = [p for p in all_files if p.suffix.lower() in RAW_EXTS]
    if raws:
        exts = sorted({p.suffix.lower() for p in raws})
        print(f"  AVISO: {len(raws)} arquivo(s) RAW ({', '.join(exts)}) em {card_dir}: "
              f"serao copiados no backup, mas NAO sao transcodificados (ffmpeg nao decodifica RAW)", flush=True)
    clips = sorted([p for p in all_files if p.suffix.lower() in VIDEO_EXTS])[:args.limit]
    if not clips:
        if raws:
            die(f"so ha arquivos RAW ({', '.join(sorted({p.suffix.lower() for p in raws}))}) em {card_dir} — "
                f"pipeline ffmpeg nao decodifica; transcreva para ProRes/DNxHD/MOV (Resolve/Lightworks) antes")
        die("nenhum arquivo de video suportado encontrado")

    profiles = {
        "36":  ("36M",  "yuv422p",   "--vc3_1080p_1253"),
        "145": ("145M", "yuv422p",   "--vc3_1080p_1237"),
        "175x": ("175M", "yuv422p10le", "--vc3_1080p_1235"),
    }
    bitrate, pix_fmt, vc3opt = profiles[args.profile]
    fps = args.fps

    mxf_dir = Path(args.mxf_dir); ale_dir = Path(args.ale_dir); stage = Path(args.stage)
    mxf_dir.mkdir(parents=True, exist_ok=True); ale_dir.mkdir(parents=True, exist_ok=True)
    stage.mkdir(parents=True, exist_ok=True)

    ale_name = args.ale_name or card
    mpath = ale_dir / f"{ale_name}.manifest.json"

    t_all = time.time()
    print(f"[{card}] {len(clips)} clipes de {card_dir} -> {mxf_dir}")
    manifest = {"card": card, "source_dir": str(card_dir), "started": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "profile": args.profile, "raster": f"{args.width}x{args.height}", "fps": fps,
                "tool": "ffmpeg+raw2bmx(-t avid)", "clips": []}
    done = {}
    path_changed = False
    if mpath.exists():
        try:
            old = json.loads(mpath.read_text())
            if (old.get("card") == card
                    and old.get("profile") == args.profile and old.get("fps") == fps
                    and old.get("raster") == f"{args.width}x{args.height}"):
                done = {c["clip"]: c for c in old.get("clips", []) if isinstance(c, dict) and c.get("clip")}
                path_changed = old.get("source_dir") != str(card_dir)
                if old.get("started"):
                    manifest["started"] = old["started"]
        except Exception as e:
            print(f"  AVISO: manifesto existente ilegivel ({e}) -> refazendo tudo")

    def existing_clip_ok(entry):
        outs = entry.get("outputs") or []
        if len(outs) not in (1, 3):
            return False
        for o in outs:
            p = Path(o.get("file", ""))
            try:
                if not p.is_file() or p.stat().st_size != o.get("bytes"):
                    return False
                sm = mxf_summary(p)
                if sm["name"] != entry.get("clip") or sm["mat"] != (o.get("umid") or {}).get("mat"):
                    return False
            except Exception:
                return False
        return True

    rows = []
    for idx, src in enumerate(clips, 1):
        t0 = time.time()
        clip = src.stem
        prev = done.get(clip)
        if prev:
            ok_prev = existing_clip_ok(prev)
            if ok_prev and path_changed:
                # cartao remontado em outro caminho: confere tamanho/sha do arquivo atual
                try:
                    if src.stat().st_size != prev.get("size"):
                        ok_prev = False
                    elif prev.get("sha256") and sha256_file(src) != prev["sha256"]:
                        ok_prev = False
                except Exception:
                    ok_prev = False
            if ok_prev:
                if path_changed:
                    prev["source"] = str(src)
                    prev["size"] = src.stat().st_size
                    prev["ale_row"] = ale_row(clip_info(src, fps), clip, card)
                elif not prev.get("ale_row"):
                    prev["ale_row"] = ale_row(clip_info(src, fps), clip, card)
                rows.append(prev["ale_row"])
                manifest["clips"].append(prev)
                print(f"  [{idx}/{len(clips)}] {clip} ja OK (skip)")
                continue
            else:
                print(f"  [{idx}/{len(clips)}] {clip} incompleto/corrompido -> refazendo")
                for o in prev.get("outputs") or []:
                    try:
                        Path(o.get("file", "")).unlink(missing_ok=True)
                    except Exception:
                        pass

        # limpa sobras de staging de uma tentativa interrompida
        for fn in (f"{clip}.dnxhd", f"{clip}.a1.wav", f"{clip}.a2.wav",
                   f"{clip}_v1.mxf", f"{clip}_a1.mxf", f"{clip}_a2.mxf"):
            (stage / fn).unlink(missing_ok=True)

        info = clip_info(src, fps)
        if info["frames"] <= 0: die(f"{clip}: frames invalidos")
        try:
            actual_fps = float(Fraction(info.get("fps") or f"{fps}/1"))
        except Exception:
            actual_fps = None
        if actual_fps is not None and abs(actual_fps - fps) > 0.005:
            raise RuntimeError(f"{clip}: fps {info.get('fps')} ({actual_fps:.3f}) != {fps}/1 — "
                               f"pipeline atual (MXF/ALE/AAF) so suporta {fps} fps; transcreva/conforme para {fps}p antes")
        first_ch = info.get("first_audio_channels", 0)
        has_audio = info.get("audio_streams", 0) > 0 and first_ch > 0
        if has_audio and (info.get("audio_streams", 0) > 1 or first_ch not in (1, 2)):
            print(f"  AVISO: {clip}: {info['audio_streams']} stream(s) / {info['audio_channels']} canal(is) de audio; "
                  f"usando o primeiro stream ({first_ch}ch)", flush=True)
        elif not has_audio:
            print(f"  AVISO: {clip}: sem audio (MOS) -> gerando apenas video (V01)", flush=True)
        print(f"  processando [{idx}/{len(clips)}] {clip}", flush=True)
        digest = None if args.no_hash else sha256_file(src)
        t_hash = time.time() - t0

        # 1) raw essence
        vraw = stage / f"{clip}.dnxhd"
        a1w = stage / f"{clip}.a1.wav"; a2w = stage / f"{clip}.a2.wav"
        _CURRENT_STAGE_FILES[:] = [vraw, a1w, a2w]
        encode_video_raw(src, vraw, args.width, args.height, bitrate, pix_fmt)
        if has_audio:
            if first_ch >= 2:
                encode_audio_wav(src, a1w, 0); encode_audio_wav(src, a2w, 1)
            else:
                # mono: duplica o canal 0 em A01/A02 (mantem estrutura de 2 trilhas)
                encode_audio_wav(src, a1w, 0); encode_audio_wav(src, a2w, 0)

        # 2) mux Avid OPAtom (1 ou 3 arquivos)
        outs = mux_avid(stage, clip, src, info["tc"], fps, vc3opt, args.project, card, has_audio=has_audio)
        _CURRENT_STAGE_FILES.extend(outs.values())

        # 3) conferir + mover
        results = []
        mat_ids = set()
        track_list = ("V01", "A01", "A02") if has_audio else ("V01",)
        expected_tracks = [{"slot": 1, "name": "V1", "rate": f"{fps}/1"}]
        if has_audio:
            expected_tracks += [
                {"slot": 2, "name": "A1", "rate": "48000/1"},
                {"slot": 3, "name": "A2", "rate": "48000/1"},
            ]
        for track in track_list:
            p = outs[track]
            sm = mxf_summary(p)
            if sm["name"] != clip:
                raise RuntimeError(f"{clip} {track}: material pkg name {sm['name']!r} != {clip}")
            tr = sm["tracks"]
            if len(tr) != len(expected_tracks) or [ (t["slot"], t["name"], t["rate"]) for t in tr ] != [(e["slot"], e["name"], e["rate"]) for e in expected_tracks]:
                raise RuntimeError(f"{clip} {track}: tracks inesperadas {tr}")
            mat_ids.add(sm["mat"])
            if not any(s["name"] == card for s in sm["sources"]):
                raise RuntimeError(f"{clip} {track}: physical source (tape) sem name={card}: {sm['sources']}")

            pr = probe(p)
            if track == "V01":
                st = next(s for s in pr["streams"] if s.get("codec_name") == "dnxhd")
                fr = int(st.get("nb_frames") or round(float(st["duration"]) * fps))
                if fr != info["frames"]:
                    raise RuntimeError(f"{clip}: frames {fr} != fonte {info['frames']}")
                if (int(st["width"]), int(st["height"])) != (args.width, args.height):
                    raise RuntimeError(f"{clip}: raster {st['width']}x{st['height']}")
                row = {"codec": st["codec_name"], "pix_fmt": st.get("pix_fmt"), "frames": fr}
            else:
                st = next(s for s in pr["streams"] if s.get("codec_name") == "pcm_s24le")
                if int(st["channels"]) != 1 or int(st["sample_rate"]) != 48000:
                    raise RuntimeError(f"{clip} {track}: audio {st.get('channels')}ch {st.get('sample_rate')}")
                if abs(float(st["duration"]) - info["duration"]) > 0.01:
                    raise RuntimeError(f"{clip} {track}: duracao {st['duration']} != {info['duration']}")
                row = {"codec": st["codec_name"], "channels": int(st["channels"]), "frame": 0}
            final = mxf_dir / f"{track}_{clip}.mxf"
            os.replace(p, final)
            results.append({"track": track, "file": str(final), "bytes": final.stat().st_size,
                            "umid": {"mat": sm["mat"], "sources": sm["sources"]}, **row})
        fsync_dir(mxf_dir)
        if len(mat_ids) != 1:
            raise RuntimeError(f"{clip}: UMID de material diferente entre V/A1/A2: {mat_ids}")

        row = ale_row(info, clip, card)
        rows.append(row)
        manifest["clips"].append({
            "clip": clip, "source": str(src), "size": info["size"], "sha256": digest,
            "tc": info["tc"], "frames": info["frames"], "duration": info["duration"],
            "width": info["width"], "height": info["height"], "fps": info["fps"],
            "codec": info["codec"], "profile": info["profile"], "pix_fmt": info["pix_fmt"],
            "audio_channels": info["audio_channels"], "first_audio_channels": first_ch,
            "has_audio": has_audio, "creation_time": info["creation_time"],
            "outputs": results, "seconds": round(time.time() - t0, 1), "ale_row": row,
        })
        write_json_atomic(mpath, manifest)  # progresso salvo por clipe (retomada apos crash)
        for tmp in (vraw, a1w, a2w):
            tmp.unlink(missing_ok=True)
        cleanup_current_stage()
        mb = sum(o["bytes"] for o in results) / 1048576
        print(f"  [{idx}/{len(clips)}] {clip}  {info['frames']}f TC {info['tc']}  "
              f"-> {len(results)} MXF {mb:.0f} MB  ({time.time()-t0:.0f}s, hash {t_hash:.0f}s)")

    ale_path = ale_dir / f"{ale_name}.ale"
    write_ale(ale_path, rows, card)
    manifest["ale"] = str(ale_path)
    manifest["tape"] = card
    manifest["finished"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    manifest["seconds"] = round(time.time() - t_all, 1)
    write_json_atomic(mpath, manifest)

    tot = sum(o["bytes"] for c in manifest["clips"] for o in c["outputs"])
    n_mxf = sum(len(c["outputs"]) for c in manifest["clips"])
    print(f"[{card}] OK: {len(manifest['clips'])} clipes, {n_mxf} MXF, "
          f"{tot/1073741824:.2f} GiB em {mxf_dir} | ALE {ale_path} | {manifest['seconds']}s")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        cleanup_current_stage()
        print("Interrompido.", file=sys.stderr)
        sys.exit(130)
    except Exception as e:
        cleanup_current_stage()
        print(f"FALHOU: {e}", file=sys.stderr)
        sys.exit(1)
