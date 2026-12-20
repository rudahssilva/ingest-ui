"""Listar e montar discos/dispositivos de bloco conectados (lsblk + udisksctl)."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

from .common import human

_SKIP_FSTYPES = {
    "", "swap", "crypto_LUKS", "LVM2_member", "linux_raid_member",
}


def _run(cmd, timeout=10):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except Exception as e:
        return subprocess.CompletedProcess(cmd, 1, "", str(e))


def _lsblk_rows():
    """Retorna lista achatada de dispositivos de bloco via lsblk -J."""
    base = ["lsblk", "-J", "-b", "-o",
            "NAME,KNAME,PATH,LABEL,UUID,FSTYPE,SIZE,TYPE,MOUNTPOINTS,RM,HOTPLUG"]
    r = _run(base, timeout=5)
    if r.returncode != 0 or not r.stdout.strip():
        # lsblk mais antigo sem MOUNTPOINTS
        base[5] = "NAME,KNAME,PATH,LABEL,UUID,FSTYPE,SIZE,TYPE,MOUNTPOINT,RM,HOTPLUG"
        r = _run(base, timeout=5)
    if r.returncode != 0 or not r.stdout.strip():
        raise RuntimeError((r.stderr or "lsblk falhou").strip())
    data = json.loads(r.stdout)

    out = []

    def walk(devs, parent=None):
        for d in devs or []:
            mps = d.get("mountpoints")
            if mps is None:
                mp = d.get("mountpoint")
                mps = [mp] if mp else []
            mps = [str(m) for m in mps if m and str(m) != "[SWAP]" and not str(m).startswith("[")]
            fstype = (d.get("fstype") or "").strip()
            path = d.get("path") or f"/dev/{d.get('name') or d.get('kname', '')}"
            size = int(d.get("size") or 0)
            ent = {
                "name": d.get("name") or d.get("kname") or "",
                "dev": path,
                "label": d.get("label") or "",
                "uuid": d.get("uuid") or "",
                "fstype": fstype,
                "size": size,
                "size_txt": human(size) if size else "?",
                "type": d.get("type") or "",
                "mountpoints": mps,
                "mounted": bool(mps),
                "mountpoint": mps[0] if mps else "",
                "parent": parent or "",
                "rm": bool(d.get("rm")),
                "hotplug": bool(d.get("hotplug")),
                "mountable": (bool(fstype) and fstype not in _SKIP_FSTYPES
                              and bool(path) and os.path.exists(path)),
            }
            out.append(ent)
            walk(d.get("children") or [], parent=ent["dev"])
    walk(data.get("blockdevices") or [])
    return out


def list_block_devices():
    """Todos os dispositivos de bloco com sistema de arquivos (montados ou nao)."""
    return [d for d in _lsblk_rows()
            if d["mountable"] or d["mounted"] or (d["fstype"] and d["fstype"] not in _SKIP_FSTYPES)]


def list_mountable():
    """Dispositivos montaveis que estao desmontados."""
    return [d for d in list_block_devices() if d["mountable"] and not d["mounted"]]


def find_device(target):
    """Aceita /dev/sdX, /dev/disk/by-label/..., rotulo ou UUID."""
    s = str(target).strip()
    if s.startswith("/dev/"):
        p = Path(s)
        if p.exists():
            try:
                return str(p.resolve())
            except Exception:
                return s
    rows = list_block_devices()
    sl = s.lower()
    for d in rows:
        if d["label"] and d["label"].lower() == sl:
            return d["dev"]
        if d["uuid"] and d["uuid"].lower() == sl:
            return d["dev"]
        if d["name"].lower() == sl:
            return d["dev"]
    return None


def mount_device(target, interactive=True, timeout=30):
    """Monta via udisksctl (fallback pkexec se pedir autenticacao).

    Retorna (ok, dev, mountpoint, mensagem).
    """
    dev = find_device(target) if not str(target).startswith("/dev/") else str(Path(target).resolve() if Path(target).exists() else target)
    if not dev:
        return False, str(target), "", "dispositivo não encontrado"
    info = next((d for d in list_block_devices() if d["dev"] == dev), None)
    if info and info["mounted"]:
        return True, dev, info["mountpoint"], "já está montado"
    if not shutil.which("udisksctl"):
        return False, dev, "", "udisksctl não encontrado no PATH"
    r = _run(["udisksctl", "mount", "-b", dev], timeout=timeout)
    out = ((r.stdout or "") + (r.stderr or "")).strip()
    if r.returncode != 0 and interactive and shutil.which("pkexec") and any(
            k in out.lower() for k in ("authentication", "not authorized", "requires", "permission")):
        r = subprocess.run(["pkexec", "udisksctl", "mount", "-b", dev],
                           capture_output=True, text=True, timeout=timeout)
        out = ((r.stdout or "") + (r.stderr or "")).strip()
    if r.returncode != 0:
        return False, dev, "", (out.splitlines()[-1] if out else f"udisksctl rc={r.returncode}")
    after = next((d for d in list_block_devices() if d["dev"] == dev), None)
    mp = after["mountpoint"] if after and after["mounted"] else ""
    if not mp:
        r = _run(["findmnt", "-rn", "-o", "TARGET", "--source", dev], timeout=5)
        if r.returncode == 0 and r.stdout.strip():
            mp = r.stdout.strip().splitlines()[0]
    return True, dev, mp, out
