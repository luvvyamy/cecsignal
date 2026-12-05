"""
The sync data track's line code.

From CyberamicControlCenter (faq.txt + docs/transport.txt): 4800 baud async
serial, 8N1, LSB first, carried as a biphase signal. The level flips at the
start of every bit cell; a "0" also flips mid-cell, a "1" (= idle/mark) doesn't.
(That's biphase-space / FM0, so polarity doesn't matter.) The transport
board turns each flip into a pulse and decides 0 vs 1 from the spacing
(0 ~104 us, 1 ~208 us), and the controller's SCC (68HC11 version: Z8530
channel B, WR4 = 0x04 -> 1 stop bit) frames the bytes.

    one byte = start(0) d0..d7 stop(1)   -> 10 bit cells, ~2.083 ms
    60 fps frame = 80 bit cells          -> at most 8 bytes per frame
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np

BAUD = 4800


# ---------------------------------------------------------------------------
# transmit side
# ---------------------------------------------------------------------------

@dataclass
class Schedule:
    """A list of transmit operations:
       ('at', t)       - start no earlier than t seconds (if the line is still
                         busy at t, the bytes just queue up, like a UART FIFO)
       ('idle', secs)  - leave the line idle for this long
       ('bytes', b)    - send these bytes back to back
    """
    ops: list = field(default_factory=list)

    def at(self, t: float):
        self.ops.append(("at", float(t)))
        return self

    def idle(self, secs: float):
        self.ops.append(("idle", float(secs)))
        return self

    def send(self, data: bytes):
        if data:
            self.ops.append(("bytes", bytes(data)))
        return self


@dataclass
class BitStream:
    bits: np.ndarray          # uint8, one entry per bit cell (1 = mark/idle)
    byte_times: list          # (cell index of start bit, byte) for every byte sent
    late_cells: int           # total cells bytes had to wait past their 'at' time
    max_late_cells: int


def schedule_to_bits(sched: Schedule, baud: int = BAUD, stop_bits: int = 1,
                     tail_secs: float = 0.0, lead_cells: int = 4) -> BitStream:
    """`lead_cells` of idle always go first: a receiver needs to see the line
    idle (and some edges) before a start bit, so a byte can't start at t=0.
    At least as many go last, so the final stop bit gets its closing edge."""
    chunks: list[np.ndarray] = []
    cursor = 0
    byte_times = []
    late = 0
    max_late = 0
    eps = 1e-9

    def idle_cells(n):
        nonlocal cursor
        if n > 0:
            chunks.append(np.ones(n, dtype=np.uint8))
            cursor += n

    idle_cells(lead_cells)
    want = None
    for op, arg in sched.ops:
        if op == "at":
            want = int(math.ceil(arg * baud - eps))
            if want > cursor:
                idle_cells(want - cursor)
        elif op == "idle":
            idle_cells(int(round(arg * baud)))
        elif op == "bytes":
            if want is not None and cursor > want:
                lag = cursor - want
                late += lag
                max_late = max(max_late, lag)
            want = None
            n = len(arg)
            frame_len = 1 + 8 + stop_bits
            block = np.ones((n, frame_len), dtype=np.uint8)
            block[:, 0] = 0
            arr = np.frombuffer(arg, dtype=np.uint8)
            for i in range(8):
                block[:, 1 + i] = (arr >> i) & 1
            for k, b in enumerate(arg):
                byte_times.append((cursor + k * frame_len, b))
            chunks.append(block.reshape(-1))
            cursor += n * frame_len
        else:
            raise ValueError(op)
    # same at the end: a stop bit is only seen once the next cell's edge comes,
    # so a byte right at the end of the file would be lost without some idle
    idle_cells(max(lead_cells, int(round(tail_secs * baud))))
    bits = np.concatenate(chunks) if chunks else np.ones(0, dtype=np.uint8)
    return BitStream(bits, byte_times, late, max_late)


def render_biphase(bits: np.ndarray, sample_rate: int, baud: int = BAUD,
                   amplitude: float = 0.25, chunk_cells: int = 1 << 16):
    """Yield float32 sample blocks of the biphase waveform.

    Each sample is the exact average of the ideal square wave over that
    sample's time span (box-filtered), so the timing is right at any sample rate
    (at 48 kHz, 10 samples per cell, it's a clean square wave).
    """
    n = len(bits)
    if n == 0:
        return
    zeros_before = np.concatenate(([0], np.cumsum(bits == 0, dtype=np.int64)))
    cell = 1.0 / baud
    sr = float(sample_rate)
    # level just after the edge at t=0 is +1
    prevF = 0.0          # integral of the level from 0 to sample boundary n_next / sr
    n_next = 0           # next sample whose left boundary's integral is known
    F0 = 0.0             # integral from 0 to the start of the current chunk
    for c0 in range(0, n, chunk_cells):
        c1 = min(n, c0 + chunk_cells)
        k = np.arange(c0, c1, dtype=np.int64)
        b = bits[c0:c1]
        # edges in this chunk: one at every cell start, one mid-cell for zeros
        t_start = k * cell
        mids = (b == 0)
        edges = np.concatenate((t_start, (k[mids] + 0.5) * cell))
        edges.sort(kind="mergesort")
        # level after each edge: edges before cell c0 = c0 + zeros_before[c0]
        n_before = c0 + int(zeros_before[c0])
        first_level = 1.0 if n_before % 2 == 0 else -1.0
        levels = first_level * np.where(np.arange(len(edges)) % 2 == 0, 1.0, -1.0)
        t_end = c1 * cell
        seg_end = np.append(edges[1:], t_end)
        seg_int = levels * (seg_end - edges)
        Fk = F0 + np.concatenate(([0.0], np.cumsum(seg_int)))   # F at edges..., t_end
        tk = np.append(edges, t_end)
        # sample boundaries within (prev, t_end]
        n_last = int(math.floor(t_end * sr + 1e-9))
        if n_last > n_next:
            nb = np.arange(n_next + 1, n_last + 1, dtype=np.int64)
            Fb = np.interp(nb / sr, tk, Fk)
            Fall = np.concatenate(([prevF], Fb))
            samples = np.diff(Fall) * sr * amplitude
            yield samples.astype(np.float32)
            prevF = float(Fb[-1])
            n_next = n_last
        F0 = float(Fk[-1])


# ---------------------------------------------------------------------------
# receive side
# ---------------------------------------------------------------------------

@dataclass
class DecodedByte:
    t: float        # seconds: middle of the stop bit (when the SCC hands it over)
    value: int
    framing_ok: bool


@dataclass
class DemodStats:
    edges: int = 0
    cell_samples: float = 0.0
    biphase_errors: int = 0
    carrier_gaps: int = 0
    framing_errors: int = 0
    bytes: int = 0


def find_edges(x: np.ndarray, hysteresis: float) -> np.ndarray:
    """Schmitt-trigger zero crossings (like the transport board's +-0.12 V
    window comparator), returned as fractional sample positions."""
    pos = x > hysteresis
    neg = x < -hysteresis
    state = np.zeros(len(x), dtype=np.int8)
    state[pos] = 1
    state[neg] = -1
    idx = np.flatnonzero(state)
    if len(idx) < 2:
        return np.zeros(0)
    s = state[idx]
    flip = np.flatnonzero(s[1:] != s[:-1]) + 1
    q = idx[flip]                  # first sample past the threshold on the new side
    new = s[flip].astype(np.float64)
    x0 = x[q - 1].astype(np.float64)
    x1 = x[q].astype(np.float64)
    level = new * hysteresis
    with np.errstate(divide="ignore", invalid="ignore"):
        frac = np.where(x1 != x0, (level - x0) / (x1 - x0), 1.0)
    frac = np.clip(frac, 0.0, 1.0)
    # these are threshold crossings, not zero crossings; on a symmetric signal
    # the offset is the same for every edge, so the intervals are unaffected
    return (q - 1) + frac


def demodulate(x: np.ndarray, sample_rate: int, baud: int = BAUD,
               hysteresis_ratio: float = 0.15, stats: DemodStats | None = None) -> list[DecodedByte]:
    st = stats if stats is not None else DemodStats()
    x = np.asarray(x, dtype=np.float32)
    if len(x) == 0:
        return []
    amp = float(np.percentile(np.abs(x), 99.5))
    if amp <= 0:
        return []
    edges = find_edges(x, max(amp * hysteresis_ratio, 1e-6))
    st.edges = len(edges)
    if len(edges) < 4:
        return []
    T = sample_rate / baud
    d = np.diff(edges)
    # refine the cell length (tape speed / clock drift): median of "full" intervals
    full = d[(d > 0.75 * T) & (d < 1.4 * T)]
    if len(full) > 20:
        est = float(np.median(full))
        if 0.85 * T < est < 1.15 * T:
            T = est
    st.cell_samples = T

    # biphase -> bits. kinds: 0 = half, 1 = full, 2 = gap/garbage
    out: list[DecodedByte] = []
    Tl = T
    half_pending = False
    # UART state
    nbits = -1       # -1 = waiting for start bit, 0..7 data, 8 = stop
    value = 0
    edges_l = edges.tolist()
    d_l = d.tolist()
    for i, di in enumerate(d_l):
        r = di / Tl
        if r < 0.25 or r > 1.5:
            # glitch or carrier gap: lose sync
            if r > 1.5:
                st.carrier_gaps += 1
            else:
                st.biphase_errors += 1
            half_pending = False
            if nbits >= 0:
                st.framing_errors += 1
            nbits = -1
            continue
        if r < 0.75:
            if not half_pending:
                half_pending = True
                continue
            half_pending = False
            bit = 0
            cell_start = edges_l[i - 1]
            Tl += 0.02 * ((edges_l[i + 1] - cell_start) - Tl)
        else:
            if half_pending:
                # a lone half cell: drop it and treat this as a fresh "1"
                st.biphase_errors += 1
                half_pending = False
                if nbits >= 0:
                    st.framing_errors += 1
                    nbits = -1
            bit = 1
            cell_start = edges_l[i]
            Tl += 0.02 * (di - Tl)
        # UART
        if nbits < 0:
            if bit == 0:
                nbits = 0
                value = 0
            continue
        if nbits < 8:
            value |= bit << nbits
            nbits += 1
            continue
        # stop bit
        t = (cell_start + 0.5 * Tl) / sample_rate
        if bit == 1:
            out.append(DecodedByte(t, value, True))
            st.bytes += 1
        else:
            # framing error: the SCC flags it and Cyberstar drops the byte (L8869)
            st.framing_errors += 1
        nbits = -1
    return out
