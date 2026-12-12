"""Gitar kanalini stereo konumuna gore ikiye boler: orta ve yanlar.

SOLO / RITIM AYIRICI DEGIL. Model yok; iki kulakta ayni gelen ses "orta",
gerisi "yanlar" olur. Solo ortada, ritimler sag-solda kaydedilmisse ikisi
solo ve ritme denk gelir. Iki gitar da ortadaysa hicbir sey ayrilmaz; o
durumda kind alaniyla arayuz uyariliyor.

BELLEK
  Sarki ~5 sn'lik bloklar halinde okunup yaziliyor. Her blok iki yanindan
  bir pencere pay aliyor ve STFT kareleri sarki basina hizali, yani sonuc
  tek seferde islenmisle ayni.

Iki ciktinin toplami gitar kanalinin kendisi (yanlar = gitar - orta).
"""
from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Iterator

import numpy as np

VERSION = 1
N = 4096
HOP = 1024
BLOCK = 216 * HOP          # ~5 sn; HOP'un kati olmali (kare hizasi)
PARTS = ("orta", "yanlar")
META = "gitar-yayilim.json"

_lock = threading.Lock()


def part_path(folder: Path, part: str) -> Path:
    return folder / f"gitar-{part}.mp3"


def center(x: np.ndarray, sr: int) -> np.ndarray:
    """Iki kanalda ayni fazda ve ayni guctekini birak (tek kanal doner)."""
    from scipy import signal
    opts = {"fs": sr, "nperseg": N, "noverlap": N - HOP}
    _, _, left = signal.stft(x[:, 0], **opts)
    _, _, right = signal.stft(x[:, 1], **opts)
    g = np.clip(1 - np.abs(left - right) / (np.abs(left) + np.abs(right) + 1e-9), 0, 1)
    _, out = signal.istft(g * (left + right) / 2, **opts)
    return out[: len(x)]


def blocks(src) -> Iterator[tuple[np.ndarray, np.ndarray]]:
    """(gitar, orta) bloklari, ikisi de stereo ve ornek ornek hizali."""
    def read(n: int) -> np.ndarray:
        x = src.read(n, dtype="float32", always_2d=True)
        return np.repeat(x, 2, axis=1) if x.shape[1] == 1 else x[:, :2]

    sr = src.samplerate
    before = np.zeros((0, 2), np.float32)
    buf = read(BLOCK + N)
    while len(buf):
        cur = buf[:BLOCK]
        win = np.concatenate([before, buf])
        if len(win) < N:                    # bir pencereden kisa dosya
            win = np.pad(win, ((0, N - len(win)), (0, 0)))
        c = center(win, sr)[len(before): len(before) + len(cur)]
        yield cur, np.stack([c, c], axis=1).astype(np.float32)
        before = cur[-N:]
        buf = buf[BLOCK:]
        if len(cur) == BLOCK:
            buf = np.concatenate([buf, read(BLOCK)])


def measure(x: np.ndarray, c: np.ndarray) -> tuple[float, float, float]:
    """Bir blok icin (guc, stereo genislik, ortanin payi).

    Genislik, L/R kovaryansinin kucuk ozdegerinin payi: tek bir kaynak
    nereye panlanmis olursa olsun 0, sag ve solda farkli calis 0.5'e yakin.
    """
    left, right = x[:, 0].astype(np.float64), x[:, 1].astype(np.float64)
    ll, rr, lr = left @ left, right @ right, left @ right
    total = ll + rr
    if total <= 0:
        return 0.0, 0.0, 0.0
    big = (total + np.sqrt((ll - rr) ** 2 + 4 * lr * lr)) / 2
    cp, sp = float((c.astype(np.float64) ** 2).sum()), float(((x - c).astype(np.float64) ** 2).sum())
    return float(total / len(x)), float(1 - big / total), cp / (cp + sp + 1e-12)


def _signature(guitar: Path) -> list[int]:
    st = guitar.stat()
    return [VERSION, st.st_mtime_ns, st.st_size]


def ensure(folder: Path) -> dict:
    """Parcalar hazir degilse uret (4 dk sarkida ~10 sn), bilgisini dondur.

    Sarki yeniden ayrilirsa gitar.mp3'un damgasi degisir ve yenilenir.
    """
    guitar = folder / "gitar.mp3"
    with _lock:
        sig = _signature(guitar)
        try:
            meta = json.loads((folder / META).read_text(encoding="utf-8"))
            if meta["sig"] == sig and all(part_path(folder, p).exists() for p in PARTS):
                return meta
        except (OSError, ValueError, KeyError):
            pass
        meta = {"sig": sig, **_write(guitar, folder)}
        (folder / META).write_text(json.dumps(meta), encoding="utf-8")
        return meta


def _write(guitar: Path, folder: Path) -> dict:
    import soundfile as sf
    tmp = {p: folder / f"gitar-{p}.tmp" for p in PARTS}
    stats = []
    try:
        with sf.SoundFile(guitar) as src:
            kw = {"mode": "w", "samplerate": src.samplerate, "channels": 2,
                  "format": "MP3", "subtype": "MPEG_LAYER_III",
                  "bitrate_mode": "CONSTANT", "compression_level": MP3_LEVEL}
            with sf.SoundFile(tmp["orta"], **kw) as mid, sf.SoundFile(tmp["yanlar"], **kw) as side:
                for x, c in blocks(src):
                    mid.write(np.clip(c, -1, 1))
                    side.write(np.clip(x - c, -1, 1))
                    stats.append(measure(x, c))
        for p in PARTS:
            os.replace(tmp[p], part_path(folder, p))
    finally:
        for t in tmp.values():
            t.unlink(missing_ok=True)
    return classify(stats)


# libsndfile CBR: 0.4 = 192 kbps (kanallarla ayni)
MP3_LEVEL = 0.4

# Esikler olcumle secildi (5 sn'lik bloklarin ortancasi):
#   tek gitar, kuru (nereye panlanmis olursa)   genislik 0.00
#   tek gitar, yankili                           0.03 - 0.07
#   Tarantula (tek gitar)                        0.05
#   solo orta + ritim yari acik (3.8 dB)         0.07
#   solo orta + ritim tam acik (8.4 dB)          0.25
#   yalniz cift kayit ritim                      0.42, ortanin payi 0.05
# 0.06 - 0.15 arasinda yanki ile zayif ayrim birbirine karisiyor: "belki".
NARROW = 0.06
CLEAR = 0.15
EMPTY_CENTER = 0.12
SILENT = 1e-5


def classify(stats: list[tuple[float, float, float]]) -> dict:
    """kind: ok | weak (belki) | narrow (bolunmez) | no_center | silent."""
    p = np.array([s[0] for s in stats]) if stats else np.zeros(1)
    if p.max() < SILENT:
        return {"kind": "silent", "width": 0.0, "center": 0.0}
    loud = p > 0.05 * p.mean()              # sessiz bolumler sonucu cekmesin
    w = np.array([s[1] for s in stats])[loud]
    c = np.array([s[2] for s in stats])[loud]
    width = float(np.median(w))
    if np.percentile(c, 90) < EMPTY_CENTER:
        kind = "no_center"
    elif width >= CLEAR:
        kind = "ok"
    elif width >= NARROW or np.percentile(w, 90) >= CLEAR:
        kind = "weak"                       # ya da yalniz bazi bolumlerde acik
    else:
        kind = "narrow"
    return {"kind": kind, "width": round(width, 3), "center": round(float(np.median(c)), 3)}
