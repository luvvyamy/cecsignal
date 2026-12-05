"""Small WAV reader/writer (numpy only). Reads PCM 8/16/24/32-bit, IEEE float
and WAVE_FORMAT_EXTENSIBLE; writes 16-bit PCM in a streaming way."""

from __future__ import annotations

import struct
from dataclasses import dataclass
from pathlib import Path

import numpy as np


class WavError(Exception):
    pass


@dataclass
class Wav:
    sample_rate: int
    channels: int
    bits: int
    fmt: str                 # 'pcm' or 'float'
    _raw: np.ndarray         # interleaved raw samples (memmap or array)
    frames: int

    @property
    def duration(self) -> float:
        return self.frames / self.sample_rate

    def channel(self, ch: int, start: int = 0, stop: int | None = None) -> np.ndarray:
        """One channel as float32 in [-1, 1]."""
        if not 0 <= ch < self.channels:
            raise WavError(f"channel {ch} out of range (file has {self.channels})")
        stop = self.frames if stop is None else min(stop, self.frames)
        if self.bits == 24:
            raw = self._raw[start * self.channels * 3:stop * self.channels * 3]
            b = np.asarray(raw, dtype=np.uint8).reshape(-1, self.channels, 3)[:, ch, :].astype(np.int32)
            v = (b[:, 0] | (b[:, 1] << 8) | (b[:, 2] << 16))
            v = np.where(v & 0x800000, v - 0x1000000, v)
            return (v / 8388608.0).astype(np.float32)
        x = np.asarray(self._raw[start * self.channels + ch:stop * self.channels:self.channels])
        if self.fmt == "float":
            return x.astype(np.float32)
        if self.bits == 8:
            return ((x.astype(np.float32) - 128.0) / 128.0)
        if self.bits == 16:
            return x.astype(np.float32) / 32768.0
        return (x.astype(np.float64) / 2147483648.0).astype(np.float32)


def read_wav(source) -> Wav:
    """`source` is a path or the bytes of a WAV file."""
    if isinstance(source, (bytes, bytearray, memoryview)):
        buf = np.frombuffer(bytes(source), dtype=np.uint8)
    else:
        # read it all: a memmap would keep the file locked on Windows
        buf = np.fromfile(Path(source), dtype=np.uint8)
    head = bytes(buf[:12])
    if len(head) < 12 or head[:4] not in (b"RIFF", b"RF64") or head[8:12] != b"WAVE":
        raise WavError("not a RIFF/WAVE file")
    pos = 12
    fmt = None
    data_off = data_len = None
    n = len(buf)
    while pos + 8 <= n:
        cid = bytes(buf[pos:pos + 4])
        clen = struct.unpack("<I", bytes(buf[pos + 4:pos + 8]))[0]
        body = pos + 8
        if cid == b"fmt ":
            fmt = bytes(buf[body:body + clen])
        elif cid == b"data":
            data_off = body
            data_len = min(clen, n - body)  # tolerate truncated / streaming headers
            if clen == 0xFFFFFFFF or clen == 0:
                data_len = n - body
            break
        pos = body + clen + (clen & 1)
    if fmt is None or data_off is None:
        raise WavError("missing fmt or data chunk")
    tag, channels, rate, _brate, align, bits = struct.unpack("<HHIIHH", fmt[:16])
    if tag == 0xFFFE and len(fmt) >= 26:
        tag = struct.unpack("<H", fmt[24:26])[0]
    if tag == 1:
        kind = "pcm"
    elif tag == 3:
        kind = "float"
    else:
        raise WavError(f"unsupported WAV encoding (format tag {tag:#x})")
    if channels < 1:
        raise WavError("no channels")
    bps = bits // 8
    if align != channels * bps or bits not in (8, 16, 24, 32, 64):
        raise WavError(f"unsupported sample layout ({bits} bits, align {align})")
    frames = data_len // align
    region = buf[data_off:data_off + frames * align]
    if bits == 24:
        raw = region
    else:
        dt = {("pcm", 8): np.uint8, ("pcm", 16): "<i2", ("pcm", 32): "<i4",
              ("float", 32): "<f4", ("float", 64): "<f8"}.get((kind, bits))
        if dt is None:
            raise WavError(f"unsupported {kind} {bits}-bit")
        raw = region.view(dt)
    return Wav(rate, channels, bits, kind, raw, frames)


class WavWriter:
    """Streaming 16-bit PCM writer. `write(block)` takes float32 of shape
    (n, channels) in [-1, 1]."""

    def __init__(self, path, sample_rate: int, channels: int):
        self.path = Path(path)
        self.f = open(self.path, "wb")
        self.sr = sample_rate
        self.ch = channels
        self.frames = 0
        self.clipped = 0
        self._header()

    def _header(self):
        data_bytes = self.frames * self.ch * 2
        self.f.write(b"RIFF" + struct.pack("<I", 36 + data_bytes) + b"WAVE")
        self.f.write(b"fmt " + struct.pack("<IHHIIHH", 16, 1, self.ch, self.sr,
                                           self.sr * self.ch * 2, self.ch * 2, 16))
        self.f.write(b"data" + struct.pack("<I", data_bytes))

    def write(self, block: np.ndarray):
        block = np.asarray(block, dtype=np.float32)
        if block.ndim == 1:
            block = block[:, None]
        if block.shape[1] != self.ch:
            raise WavError("channel count mismatch")
        over = np.abs(block) > 1.0
        if over.any():
            self.clipped += int(over.sum())
        pcm = np.clip(np.round(block * 32767.0), -32768, 32767).astype("<i2")
        self.f.write(pcm.tobytes())
        self.frames += block.shape[0]

    def close(self):
        if self.f.closed:
            return
        if self.frames * self.ch * 2 > 0xFFFFFFFF - 36:
            self.f.close()
            raise WavError("output too big for a WAV file (> 4 GiB)")
        self.f.seek(0)
        self._header()
        self.f.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
