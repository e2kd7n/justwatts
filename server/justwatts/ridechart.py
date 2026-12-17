"""Server-side ride chart PNG for uploads that run with no page open (Garmin photo).

Standard library only (zlib + struct), so no new dependency: workout targets as blocks coloured by power
zone, the ride's power as a line (5 s average), heart rate as a thin red line on its own scale, and a
dashed FTP line. No text: Garmin shows the numbers beside the photo.

Samples are rows [wall_ms, elapsed_s, power_w, cadence, hr, ...]; steps are {d, a, b, u} (a/b fractions
of FTP for u "%", watts for "w") or {d, free}.
"""
from __future__ import annotations

import struct
import zlib

W, H = 1200, 500
PAD_L, PAD_R, PAD_T, PAD_B = 30, 30, 30, 30
BG = (12, 14, 17)
GRID = (40, 45, 52)
FTP_C = (139, 149, 164)
POWER_C = (233, 237, 242)
HR_C = (239, 68, 68)
FREE_C = (55, 60, 68)
# Coggan zones by fraction of FTP: upper bound, colour
ZONES = [(0.55, (100, 116, 139)), (0.75, (56, 189, 248)), (0.90, (34, 197, 94)), (1.05, (234, 179, 8)),
         (1.20, (249, 115, 22)), (1.50, (239, 68, 68)), (99.0, (168, 85, 247))]


def _zone(frac: float) -> tuple[int, int, int]:
    for top, c in ZONES:
        if frac <= top:
            return c
    return ZONES[-1][1]


class _Canvas:
    def __init__(self, w: int, h: int, bg: tuple[int, int, int]):
        self.w, self.h = w, h
        self.px = bytearray(bytes(bg) * (w * h))

    def put(self, x: int, y: int, c: tuple[int, int, int], alpha: float = 1.0) -> None:
        if 0 <= x < self.w and 0 <= y < self.h:
            i = (y * self.w + x) * 3
            if alpha >= 1:
                self.px[i:i + 3] = bytes(c)
            else:
                for k in range(3):
                    self.px[i + k] = int(self.px[i + k] * (1 - alpha) + c[k] * alpha)

    def rect(self, x0: int, y0: int, x1: int, y1: int, c, alpha: float = 1.0) -> None:
        x0, x1 = max(0, min(x0, x1)), min(self.w, max(x0, x1))
        y0, y1 = max(0, min(y0, y1)), min(self.h, max(y0, y1))
        if alpha >= 1:
            row = bytes(c) * (x1 - x0)
            for y in range(y0, y1):
                i = (y * self.w + x0) * 3
                self.px[i:i + len(row)] = row
        else:
            for y in range(y0, y1):
                for x in range(x0, x1):
                    self.put(x, y, c, alpha)

    def line(self, x0: float, y0: float, x1: float, y1: float, c, width: int = 2) -> None:
        n = max(1, int(max(abs(x1 - x0), abs(y1 - y0))))
        r = width // 2
        for i in range(n + 1):
            x = round(x0 + (x1 - x0) * i / n)
            y = round(y0 + (y1 - y0) * i / n)
            for dx in range(-r, width - r):
                for dy in range(-r, width - r):
                    self.put(x + dx, y + dy, c)

    def png(self) -> bytes:
        raw = b"".join(b"\x00" + bytes(self.px[y * self.w * 3:(y + 1) * self.w * 3]) for y in range(self.h))

        def chunk(tag: bytes, data: bytes) -> bytes:
            return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

        return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", self.w, self.h, 8, 2, 0, 0, 0))
                + chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b""))


def _smooth(vals: list[float], n: int = 5) -> list[float]:
    out, acc = [], 0.0
    for i, v in enumerate(vals):
        acc += v
        if i >= n:
            acc -= vals[i - n]
        out.append(acc / min(i + 1, n))
    return out


def render(ride: dict) -> bytes | None:
    """PNG bytes of the ride chart, or None when the ride has too little data to draw."""
    samples = ride.get("samples") or []
    if len(samples) < 10:
        return None
    ftp = float(ride.get("ftp") or 0) or 200.0
    k = float(ride.get("k") or 1)
    t = [float(s[1]) for s in samples]
    p = _smooth([float(s[2] or 0) for s in samples])
    hr = [float(s[4] or 0) for s in samples]
    steps = ride.get("steps") or []

    def target_w(s: dict, frac: float) -> float:
        v = s["a"] + (s["b"] - s["a"]) * frac
        return (v * ftp if s.get("u", "%") == "%" else v) * k

    total = max(t[-1], sum(float(s.get("d", 0)) for s in steps)) or 1.0
    peak = max(max(p), ftp * 1.3, *(target_w(s, f) for s in steps if not s.get("free") for f in (0, 1)), 1.0)
    top = peak * 1.08
    cv = _Canvas(W, H, BG)
    x0, x1, y0, y1 = PAD_L, W - PAD_R, PAD_T, H - PAD_B

    def X(sec: float) -> float:
        return x0 + (x1 - x0) * sec / total

    def Y(w: float) -> float:
        return y1 - (y1 - y0) * min(w, top) / top

    for frac in (0.5, 0.75, 1.25):  # light grid at fractions of FTP
        y = round(Y(ftp * frac))
        cv.rect(x0, y, x1, y + 1, GRID)

    at = 0.0
    for s in steps:  # targets: ramps drawn as thin columns
        d = float(s.get("d", 0))
        if d <= 0:
            continue
        if s.get("free"):
            cv.rect(round(X(at)), round(Y(ftp * 0.35)), round(X(at + d)), y1, FREE_C, 0.6)
        else:
            cols = max(1, round(X(at + d)) - round(X(at)))
            for i in range(cols):
                f = (i + 0.5) / cols
                w = target_w(s, f)
                xa = round(X(at)) + i
                cv.rect(xa, round(Y(w)), xa + 1, y1, _zone(w / ftp), 0.55)
        at += d

    yf = round(Y(ftp))  # dashed FTP line
    for x in range(x0, x1, 16):
        cv.rect(x, yf, min(x + 8, x1), yf + 2, FTP_C)

    step = max(1, len(t) // (x1 - x0))  # about one point per pixel
    hv = [h for h in hr if h > 0]
    if hv:
        hs = _smooth(hr, 10)
        lo, hi = min(hv) - 5, max(hv) + 5
        prev = None
        for i in range(0, len(t), step):
            if hr[i] <= 0:
                prev = None
                continue
            pt = (X(t[i]), y1 - (y1 - y0) * (hs[i] - lo) / (hi - lo))
            if prev:
                cv.line(*prev, *pt, HR_C, 1)
            prev = pt

    prev = None
    for i in range(0, len(t), step):
        pt = (X(t[i]), Y(p[i]))
        if prev:
            cv.line(*prev, *pt, POWER_C, 2)
        prev = pt
    return cv.png()
