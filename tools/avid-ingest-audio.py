#!/usr/bin/env python3
"""avid-ingest-audio.py -- audios externos BWF (WAV) -> MXF OP-Atom de audio
nativo do Avid (bmx -t avid), um MXF por canal, com TC do BWF (time_reference).

Le os manifestos de video (para marcar quais WAVs sobrepoem algum clipe em TC)
e converte TODOS os WAVs das pastas dadas (mesmo os que nao sobrepoem nada: o
syncmap inclui tudo). Material package = nome do WAV (ex 210226_001.WAV),
physical source = TAPE do BWF (ex 210226); grava audio.manifest.json.
Retomavel: pula WAVs cujos MXFs ja existem e conferem; refaz o que quebrou.

Uso:
  avid-ingest-audio.py --video-manifest A001_nosso.manifest.json \
      --audio-dir "<pasta dos WAV>" --mxf-dir "<MXF/3>" --out-manifest A001_audio.manifest.json
"""
from __future__ import annotations
import argparse, hashlib, json, os, re, shutil, signal, subprocess, sys, time
from pathlib import Path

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


DEFAULT_PROJECT = os.environ.get("INGEST_PROJECT") or "INGEST"
STAGE_DEFAULT = os.environ.get("AVID_STAGE_DEFAULT") or str(_default_avid_root() / ".ingest-staging")
RAW2BMX = os.environ.get("RAW2BMX") or shutil.which("raw2bmx") or str(Path.home() / ".local/bin/raw2bmx")
_LOCAL_LIB = str(Path(os.environ.get("RAW2BMX_LIB") or (Path.home() / ".local/lib")).expanduser())
if os.path.isdir(_LOCAL_LIB) and _LOCAL_LIB not in os.environ.get("LD_LIBRARY_PATH", "").split(":"):
    os.environ["LD_LIBRARY_PATH"] = _LOCAL_LIB + (":" + os.environ["LD_LIBRARY_PATH"] if os.environ.get("LD_LIBRARY_PATH") else "")
FPS = 24
SPF = 48000 // FPS  # 2000 samples/frame


def run(cmd):
    r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if r.returncode != 0:
        raise RuntimeError(f"cmd falhou ({r.returncode}): {' '.join(map(str,cmd))}\n{r.stderr.decode(errors='replace')[-1200:]}")
    return r.stdout


def probe(path):
    return json.loads(run(["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)]))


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
        try: os.fsync(fd)
        finally: os.close(fd)
    except Exception:
        pass


def write_json_atomic(path, obj):
    path = Path(path)
    tmp = path.with_name(path.name + f".tmp-{os.getpid()}")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(json.dumps(obj, indent=2, ensure_ascii=False))
        f.flush(); os.fsync(f.fileno())
    os.replace(tmp, path)
    fsync_dir(path.parent)


def tc_frames(tc):
    h, mi, s, f = map(int, tc.split(":"))
    return ((h * 60 + mi) * 60 + s) * FPS + f


def tc_from_frames(n):
    n = int(n)
    return f"{n // (FPS*3600):02d}:{(n // (FPS*60)) % 60:02d}:{(n // FPS) % 60:02d}:{n % FPS:02d}"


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
        tracks.append({"slot": d.get("SlotID"), "name": d.get("SlotName"), "rate": str(d.get("EditRate")), "ptn": d.get("PhysicalTrackNumber")})
    return {"name": mat.data.get("Name"), "mat": mobid_hex(mat.mob_id),
            "sources": [{"name": p.data.get("Name"), "id": mobid_hex(p.mob_id)} for p in src], "tracks": tracks}


def wav_info(path):
    p = probe(path)
    st = next(s for s in p["streams"] if s["codec_type"] == "audio")
    fmt = p["format"]; tags = fmt.get("tags", {})
    tc_warning = None
    tr_raw = tags.get("time_reference")
    start = 0
    if tr_raw is None or str(tr_raw).strip() == "":
        tc_warning = "time_reference ausente (WAV nao-BWF?) -> usando TC 00:00:00:00"
    else:
        try:
            tr = int(tr_raw)
            start = int(round(tr / SPF))
        except Exception:
            tc_warning = f"time_reference invalido ({tr_raw!r}) -> usando TC 00:00:00:00"
    samples = int(st.get("duration_ts") or round(float(fmt["duration"]) * int(st["sample_rate"])))
    frames = int(round(float(fmt["duration"]) * FPS))
    comment = tags.get("comment", "")
    tape = ""
    m = re.search(r"TAPE=([^\r\n]+)", comment)
    if m: tape = m.group(1).strip()
    return {"name": path.name, "path": str(path), "source_dir": str(path.parent),
            "tc": start, "tc_str": tc_from_frames(start), "tc_warning": tc_warning,
            "frames": frames, "samples": samples, "channels": int(st["channels"]),
            "sample_rate": int(st["sample_rate"]), "tape": tape or path.stem.split("_")[0]}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--video-manifest", action="append", default=[], help="0+ manifestos de video (um por cartao); sem video = audio-only")
    ap.add_argument("--audio-dir", action="append", required=True, help="pasta de WAVs BWF (pode repetir)")
    ap.add_argument("--mxf-dir", required=True)
    ap.add_argument("--out-manifest", required=True)
    ap.add_argument("--stage", default=STAGE_DEFAULT)
    ap.add_argument("--project", default=DEFAULT_PROJECT)
    args = ap.parse_args()
    try:
        signal.signal(signal.SIGINT, _sig_handler)
        signal.signal(signal.SIGTERM, _sig_handler)
    except Exception:
        pass

    vranges = []
    reserved = set()
    for mpath in args.video_manifest:
        vm = json.loads(Path(mpath).read_text())
        vranges += [(tc_frames(c["tc"]), tc_frames(c["tc"]) + c["frames"]) for c in vm["clips"]]
        for c in vm.get("clips", []):
            for o in c.get("outputs", []):
                if o.get("file"):
                    reserved.add(Path(o["file"]).name)
    mxf_dir = Path(args.mxf_dir); stage = Path(args.stage)
    mxf_dir.mkdir(parents=True, exist_ok=True); stage.mkdir(parents=True, exist_ok=True)
    out_path = Path(args.out_manifest); out_path.parent.mkdir(parents=True, exist_ok=True)

    t_all = time.time()
    man = {"source_dir": args.audio_dir[0], "source_dirs": args.audio_dir, "mxf_dir": str(mxf_dir),
           "fps": FPS, "started": time.strftime("%Y-%m-%dT%H:%M:%S"), "audio": []}
    done = {}
    if out_path.exists():
        try:
            old = json.loads(out_path.read_text())
            if old.get("fps") == FPS:
                done = {a["path"]: a for a in old.get("audio", []) if isinstance(a, dict) and a.get("path")}
                if old.get("started"):
                    man["started"] = old["started"]
        except Exception as e:
            print(f"  AVISO: manifesto existente ilegivel ({e}) -> refazendo tudo")

    def existing_audio_ok(entry):
        outs = entry.get("outputs") or []
        if len(outs) != entry.get("channels") or len(entry.get("bytes") or []) != len(outs):
            return False
        for p, sz in zip(outs, entry["bytes"]):
            pp = Path(p)
            try:
                if not pp.is_file() or pp.stat().st_size != sz:
                    return False
                sm = mxf_summary(pp)
                if sm["name"] != entry["name"] or sm["mat"] != entry.get("umid_mat"):
                    return False
            except Exception:
                return False
        return True

    wavs = []
    for adir in args.audio_dir:
        d = Path(adir)
        if not d.is_dir():
            raise RuntimeError(f"pasta de audio nao existe: {d}")
        wavs += sorted(list(d.glob("*.WAV")) + list(d.glob("*.wav")))

    errors = []
    pre = []
    seen_paths = set()
    for w in wavs:
        if str(w) in seen_paths:
            continue
        seen_paths.add(str(w))
        try:
            a = wav_info(w)
        except Exception as e:
            errors.append(f"{w.name}: ilegivel/erro: {e}")
            print(f"  AVISO: {w.name}: ilegivel/erro ({e}) — pulando", flush=True)
            continue
        pre.append((w, a))

    planned = []
    by_stem = {}
    for w, a in pre:
        stem = w.stem
        if stem in by_stem and by_stem[stem] != str(w):
            errors.append(f"{w.name}: colisao de stem '{stem}' com {by_stem[stem]} — pulando")
            print(f"  AVISO: {w.name}: colisao de nome '{stem}' — pulando", flush=True)
            continue
        names = [f"A{i+1:02d}_{stem}.mxf" for i in range(a["channels"])]
        collide = [n for n in names if n in reserved]
        if collide:
            errors.append(f"{w.name}: MXF colidiria com video ({collide}) — pulando para nao sobrescrever")
            print(f"  AVISO: {w.name}: colidiria com MXF de video ({collide}) — pulando", flush=True)
            continue
        by_stem[stem] = str(w)
        planned.append((w, a))

    out = []
    by_stem_done = {}
    for w, a in planned:
        overlaps = any(a["tc"] < ve and vs < a["tc"] + a["frames"] for vs, ve in vranges)
        a["overlaps_video"] = overlaps
        if a.get("tc_warning"):
            print(f"  AVISO: {a['name']}: {a['tc_warning']}", flush=True)
        if not overlaps:
            print(f"  AVISO: {a['name']} TC {a['tc_str']} nao sobrepoe nenhum video (entra no syncmap mesmo assim)")
        prev = done.get(str(w))
        stem = w.stem
        if prev and existing_audio_ok(prev):
            # atualiza metadados leves sem reprocessar
            prev.update({k: a.get(k) for k in ("tc", "tc_str", "tc_warning", "frames", "samples", "channels",
                                               "sample_rate", "tape", "overlaps_video", "source_dir")})
            by_stem_done[stem] = str(w)
            out.append(prev)
            write_json_atomic(out_path, {**man, "audio": out})
            print(f"  {a['name']} ja OK (skip)")
            continue
        if prev:
            print(f"  {a['name']} incompleto/corrompido -> refazendo")
            for p in prev.get("outputs") or []:
                try: Path(p).unlink(missing_ok=True)
                except Exception: pass
        if by_stem_done.get(stem, str(w)) != str(w):
            raise RuntimeError(f"colisao de nome de audio: {stem} em duas pastas")

        t0 = time.time()
        digest = sha256_file(w)
        # limpa sobras de staging
        for i in range(a["channels"]):
            (stage / f"{stem}.ch{i+1}.wav").unlink(missing_ok=True)
            (stage / f"{stem}_a{i+1}.mxf").unlink(missing_ok=True)
        # 1) split em N WAVs mono
        chs = []
        _CURRENT_STAGE_FILES[:] = [stage / f"{stem}.ch{ch+1}.wav" for ch in range(a["channels"])]
        _CURRENT_STAGE_FILES.extend(stage / f"{stem}_a{i+1}.mxf" for i in range(a["channels"]))
        for ch in range(a["channels"]):
            dst = stage / f"{stem}.ch{ch+1}.wav"
            run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-i", str(w),
                 "-af", f"pan=mono|c0=c{ch}", "-c:a", "pcm_s24le", "-ar", "48000", str(dst)])
            chs.append(dst)
        # 2) raw2bmx -t avid (audio-only, N tracks)
        prefix = stage / stem
        cmd = [RAW2BMX, "-t", "avid", "-o", str(prefix), "--project", args.project,
               "--tape", a["tape"], "--clip", a["name"], "-f", str(FPS), "-y", a["tc_str"]]
        for c in chs: cmd += ["--wave", str(c)]
        run(cmd)
        # 3) validar e mover (A01_<stem>.mxf ..)
        files = []; sizes = []; mats = set()
        for i in range(a["channels"]):
            p = stage / f"{stem}_a{i+1}.mxf"
            sm = mxf_summary(p)
            if sm["name"] != a["name"]:
                raise RuntimeError(f"{a['name']}: material pkg {sm['name']!r}")
            exp = [(j+1, f"A{j+1}", "48000/1") for j in range(a["channels"])]
            got = [(t["slot"], t["name"], t["rate"]) for t in sm["tracks"]]
            if got != exp:
                raise RuntimeError(f"{a['name']}: tracks {got} != {exp}")
            if not any(s["name"] == a["tape"] for s in sm["sources"]):
                raise RuntimeError(f"{a['name']}: tape {a['tape']} nao achado nas sources {sm['sources']}")
            mats.add(sm["mat"])
            dst = mxf_dir / f"A{i+1:02d}_{stem}.mxf"
            if dst.name in reserved:
                raise RuntimeError(f"{a['name']}: {dst.name} colide com MXF de video — nao sobrescrevo")
            os.replace(p, dst)
            files.append(str(dst)); sizes.append(dst.stat().st_size)
        fsync_dir(mxf_dir)
        if len(mats) != 1:
            raise RuntimeError(f"{a['name']}: material UMID diferente entre canais")
        for c in chs: c.unlink(missing_ok=True)
        cleanup_current_stage()
        a["outputs"] = files
        a["bytes"] = sizes
        a["umid_mat"] = next(iter(mats))
        a["sha256"] = digest
        a["seconds"] = round(time.time() - t0, 1)
        by_stem_done[stem] = str(w)
        out.append(a)
        write_json_atomic(out_path, {**man, "audio": out})  # progresso salvo por WAV
        print(f"  {a['name']}: TC {a['tc_str']} {a['frames']}f {a['channels']}ch tape={a['tape']} -> {len(files)} MXF ({time.time()-t0:.0f}s)")

    man["audio"] = out
    if errors:
        man["errors"] = errors
    man["finished"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    man["seconds"] = round(time.time() - t_all, 1)
    write_json_atomic(out_path, man)
    sem = sum(1 for a in out if not a.get("overlaps_video"))
    print(f"OK: {len(out)} WAV -> {sum(len(a['outputs']) for a in out)} MXF em {mxf_dir} | {out_path} | sem sobreposicao de video: {sem}")
    if errors:
        for e in errors:
            print(f"ERRO AUDIO: {e}", flush=True)
        print(f"FALHOU: {len(errors)} WAV(s) com erro (os demais foram processados e salvos)", flush=True)
        sys.exit(1)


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
