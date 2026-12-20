"""Hashes do ingestlib: sha256 (hashlib) + xxh128 (libxxhash via ctypes)."""
from __future__ import annotations
import ctypes, ctypes.util, hashlib

_libname = ctypes.util.find_library("xxhash") or "libxxhash.so.0"
_lib = ctypes.CDLL(_libname)

class _XXH128_t(ctypes.Structure):
    _fields_ = [("low64", ctypes.c_uint64), ("high64", ctypes.c_uint64)]

_lib.XXH3_createState.restype = ctypes.c_void_p
_lib.XXH3_freeState.argtypes = [ctypes.c_void_p]
_lib.XXH3_128bits_reset.argtypes = [ctypes.c_void_p]
_lib.XXH3_128bits_reset.restype = ctypes.c_int
_lib.XXH3_128bits_update.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t]
_lib.XXH3_128bits_update.restype = ctypes.c_int
_lib.XXH3_128bits_digest.argtypes = [ctypes.c_void_p]
_lib.XXH3_128bits_digest.restype = _XXH128_t


class XXH128:
    def __init__(self):
        self._st = _lib.XXH3_createState()
        if not self._st:
            raise RuntimeError("XXH3_createState falhou")
        _lib.XXH3_128bits_reset(self._st)

    def update(self, data: bytes):
        if not data:
            return
        # c_char_p aponta pros bytes; o tamanho explícito cobre zeros internos
        buf = ctypes.c_char_p(data)
        _lib.XXH3_128bits_update(self._st, buf, len(data))

    def hexdigest(self) -> str:
        h = _lib.XXH3_128bits_digest(self._st)
        return f"{h.high64:016x}{h.low64:016x}"

    def close(self):
        if getattr(self, "_st", None):
            _lib.XXH3_freeState(self._st)
            self._st = None

    def __del__(self):
        self.close()


def sha256_file(path, bufsize=8 << 20, cb=None):
    h = hashlib.sha256()
    read = 0
    with open(path, "rb") as f:
        while True:
            b = f.read(bufsize)
            if not b:
                break
            h.update(b)
            read += len(b)
            if cb:
                cb(read)
    return h.hexdigest()


def xxh128_file(path, bufsize=8 << 20, cb=None):
    h = XXH128()
    read = 0
    try:
        with open(path, "rb") as f:
            while True:
                b = f.read(bufsize)
                if not b:
                    break
                h.update(b)
                read += len(b)
                if cb:
                    cb(read)
        return h.hexdigest()
    finally:
        h.close()


def hashes_of_file(path, bufsize=8 << 20, cb=None):
    """sha256 e xxh128 numa única leitura."""
    hs = hashlib.sha256()
    hx = XXH128()
    read = 0
    try:
        with open(path, "rb") as f:
            while True:
                b = f.read(bufsize)
                if not b:
                    break
                hs.update(b)
                hx.update(b)
                read += len(b)
                if cb:
                    cb(read)
        return hs.hexdigest(), hx.hexdigest()
    finally:
        hx.close()
