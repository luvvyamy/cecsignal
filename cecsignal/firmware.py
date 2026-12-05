"""
Emulation of the Cyberstar 1.6/1.7 (68HC11) sync-data handling, plus an
encoder that plans bytes against it.

Everything here comes from palazzol/CyberamicControlCenter
firmware/MC68HC11/Cyberstar1.7/cyberstar17.asm (labels in brackets):

* every received byte goes through the parser in the SCC/SCI interrupt [L8896]
  - bit 7 is ignored (`anda #0x7F`)
  - '$' and '%' both count as escape characters [L88E0]
  - ' ' and anything < 0x30 are ignored and do NOT reset the escape count
  - after >= 2 escapes, the next byte >= 0x30 is a COMMAND (SYNCCMD) [L88B9]
  - otherwise, if movement is disabled (MOVEENA == 0) the byte is dropped
  - 0x30-0x3F: board byte, only stored (SYNCBRD). bit 0 = on/off,
    bits 1-3 = board 1..8
  - 0x40-0x5F: channel byte, stored (SYNCCHAN), then the (board, channel)
    pair is carried out [L88E5]
  - >= 0x60: dropped
* carrying out a pair [L88E5]:
  - CNR mode (NVRAM 0x045C != 0) and board byte 0x3C-0x3F: the channel
    indexes a ROM table of (port A mask, port B mask) pairs [L8993]
  - pairs 0x3048/0x344D/0x364D (off) and 0x3148/0x354D/0x374D (on) switch
    board1 B0, board3 B5 and board4 B5 together [L8961/L897A]
  - channel >= 0x50: ignored
  - else board (b>>1)&7, port A for 0x40-0x47, port B for 0x48-0x4F,
    bit = chan & 7, on if the board byte is odd
* commands are run by the main loop [L844D]; the ones that touch outputs
  or MOVEENA are modelled, the rest are just reported.
* '1'/'T' and '2' read up to 14 raw bytes of text for LCD line 1/2, ending
  at '$' [L8D42/L8D35]; movement is turned off while it reads [LA326].
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .cards import SYNC_BOARDS, TIED_GROUP

N_BOARDS = 10  # L86C4 resets 10 PIAs (0x1080..0x10A4)

# ROM bytes 0xF780..0xF7DF: the two CNR tables, plus what the table lookup
# reads past their end for channels 0x50-0x5F (LF7C0, then the 0xFF gap).
_TABLES = bytes.fromhex(
    "570b000000000800000020000000800000000000000400000010000000000000"  # LF780
    "4012200980240200401220098024040000000000000000000000000008000000"  # LF7A0
)
ROM_TABLE_AREA = {
    # LF7C0 is 0x01 in 1.7 (factory init selects CNR), 0x00 in 1.6
    "1.7": _TABLES + bytes([0x01]) + b"\xff" * 31,
    "1.6": _TABLES + bytes([0x00]) + b"\xff" * 31,
}
ROM_TABLE_BASE = 0xF780

TIED_ON = (0x3148, 0x354D, 0x374D)
TIED_OFF = (0x3048, 0x344D, 0x364D)
TIED_MASKS = ((0, 0x0100), (2, 0x2000), (3, 0x2000))  # (board, mask) = b1 B0, b3 B5, b4 B5

HELEN_DIMMER = (4, 0x0100)  # LA313/LA31E: 0x1092 bit 0

TEXT_COMMANDS = {0x31: 1, 0x54: 1, 0x32: 2}  # '1', 'T' -> line 1, '2' -> line 2
TEXT_LEN = 14

COMMAND_NAMES = {
    "S": "show start (movement on, Helen dimmer on)",
    "E": "show end (movement off, all boards reset)",
    "X": "abort (movement off, all boards reset)",
    "M": "movement off, board 8 / random motions reset",
    "Z": "stop (Helen dimmer off, back to idle)",
    "B": "birthday/break sequence (depends on front panel state)",
    "J": "like B, flagged",
    "N": "Pasqually B1 on (0x108A |= 0x02)",
    "Q": "Pasqually B2 on (0x108A |= 0x04)",
    "F": "A/V latch bit 2 off",
    "G": "A/V latch bit 2 on",
    "H": "A/V latch bit 3 off",
    "I": "A/V latch bit 3 on",
    "A": "tape type A (1.7: no-op showtape check stub)",
    "K": "tape type K (1.7: no-op showtape check stub)",
    "O": "tape type O (1.7: no-op showtape check stub)",
    "P": "tape type P (1.7: no-op showtape check stub)",
    "L": "showtape revalidation L",
    "R": "showtape revalidation R",
    "D": "NVRAM routine D",
    "U": "flag 0x00B6 = 1",
    "Y": "flag 0x0078 = 1",
    "W": "wait for ENTER (blinks lights, up to 50 min)",
    "1": "LCD line 1 text",
    "T": "LCD line 1 text",
    "2": "LCD line 2 text",
}


@dataclass
class Event:
    t: float
    kind: str  # 'command' | 'lcd' | 'note'
    data: dict = field(default_factory=dict)


class Cyberstar:
    """Byte-at-a-time model of the controller's sync-data side."""

    def __init__(self, mode: str = "r12", rom: str = "1.7", movement_enabled: bool = True):
        if mode not in ("r12", "cnr"):
            raise ValueError("mode must be 'r12' or 'cnr'")
        if rom not in ROM_TABLE_AREA:
            raise ValueError(f"rom must be one of {sorted(ROM_TABLE_AREA)}")
        self.cnr = mode == "cnr"
        self.rom = rom
        self.table = ROM_TABLE_AREA[rom]
        self.out = [0] * N_BOARDS  # 16 bits per board: port A = low byte, port B = high byte
        self.esc = 0
        self.brd: int | None = None
        self.chan: int | None = None
        self.moveena = movement_enabled
        self._text: dict | None = None
        self.events: list[Event] = []
        self.ignored_while_disabled = 0
        # pairs that only do something in CNR mode (board 7/8 + channel 0x50-0x5F),
        # seen while running in R12 mode: a strong hint the data is CNR
        self.cnr_only_pairs = 0
        self._pending: int | None = None  # SYNCCMD

    # ------------------------------------------------------------------ state
    def frame_mask(self) -> int:
        mask = 0
        for b, v in enumerate(self.out):
            mask |= v << (b * 16 + 1)
        return mask

    def copy_state(self) -> tuple:
        return (tuple(self.out), self.esc, self.brd, self.chan, self.moveena)

    # ------------------------------------------------------------------ input
    def feed(self, raw: int, t: float = 0.0) -> None:
        raw &= 0xFF
        self._irq(raw, t)
        if self._text is not None:
            self._text_byte(raw, t)
        elif self._pending is not None:
            cmd, self._pending = self._pending, None
            self._command(cmd, t)

    def feed_bytes(self, data, t: float = 0.0) -> None:
        for b in data:
            self.feed(b, t)

    # [L8896]
    def _irq(self, raw: int, t: float) -> None:
        a = raw & 0x7F
        if a in (0x24, 0x25):
            self.esc = (self.esc + 1) & 0xFF
            return
        if a < 0x30:  # includes ' '
            return
        if self.esc >= 2:
            self.esc = 0
            self._pending = a  # SYNCCMD (last one wins)
            return
        if not self.moveena:
            self.ignored_while_disabled += 1
            return
        if a < 0x40:
            self.brd = a
            self.esc = 0
            return
        if a >= 0x60:
            return
        self.chan = a
        self.esc = 0
        self._movement()

    # [L88E5]
    def _movement(self) -> None:
        brd, chan = self.brd, self.chan
        if brd is None:  # no board byte since power-up: model as "nothing"
            return
        if self.cnr and 0x3C <= brd <= 0x3F:
            base = 0x00 if brd <= 0x3D else 0x20  # LF780 / LF7A0
            off = base + (chan - 0x40) * 2
            mask = self.table[off] | (self.table[off + 1] << 8)
            board = 6 if brd <= 0x3D else 7
            if brd & 1:
                self.out[board] |= mask
            else:
                self.out[board] &= ~mask & 0xFFFF
            return
        if 0x3C <= brd <= 0x3F and chan >= 0x50:
            self.cnr_only_pairs += 1
        pair = (brd << 8) | chan
        if pair in TIED_OFF:
            for b, m in TIED_MASKS:
                self.out[b] &= ~m & 0xFFFF
            return
        if pair in TIED_ON:
            for b, m in TIED_MASKS:
                self.out[b] |= m
            return
        if chan >= 0x50:
            return
        board = (brd - 0x30) >> 1
        bit = (chan - 0x40) & 0x07
        if chan > 0x47:
            bit += 8
        if brd & 1:
            self.out[board] |= 1 << bit
        else:
            self.out[board] &= ~(1 << bit) & 0xFFFF

    # [L844D]
    def _command(self, a: int, t: float) -> None:
        c = chr(a)
        self.events.append(Event(t, "command", {"cmd": c, "what": COMMAND_NAMES.get(c, "unknown (ignored)")}))
        if a in TEXT_COMMANDS:
            self._text = {"line": TEXT_COMMANDS[a], "chars": bytearray(), "count": 15,
                          "saved": self.moveena, "t": t}
            self.moveena = False  # LA326
            return
        hb, hm = HELEN_DIMMER
        if c == "S":
            self.moveena = True
            self.out[hb] |= hm
        elif c in ("E", "X"):
            self.moveena = False
            self.out = [0] * N_BOARDS  # LA31E + L86C4 + L9C51
        elif c == "M":
            self.moveena = False
            self.out[7] = 0  # L9C51 clears board 8
        elif c == "Z":
            self.out[hb] &= ~hm & 0xFFFF
        elif c == "N":
            self.out[2] |= 0x0200
        elif c == "Q":
            self.out[2] |= 0x0400
        elif c in ("B", "J"):
            self.out[2] &= ~0x0600 & 0xFFFF

    # [L8D63]
    def _text_byte(self, raw: int, t: float) -> None:
        tx = self._text
        if raw == 0:  # SYNCBYTE == 0 looks like "nothing received"
            return
        tx["count"] -= 1
        if tx["count"] == 0 or raw == 0x24:
            text = tx["chars"].decode("latin-1").ljust(TEXT_LEN)
            self.events.append(Event(tx["t"], "lcd", {"line": tx["line"], "text": text}))
            self.moveena = tx["saved"]
            self._text = None
            if self._pending is not None:
                cmd, self._pending = self._pending, None
                self._command(cmd, t)
            return
        tx["chars"].append(raw)


# ---------------------------------------------------------------------------
# encoder
# ---------------------------------------------------------------------------

def _popcount(x: int) -> int:
    return bin(x).count("1")


@dataclass
class PlanStats:
    frames: int = 0
    bytes: int = 0
    tied_conflicts: int = 0        # frames where the 3 tied outputs disagreed
    unreachable_frames: int = 0    # frames whose target couldn't be reached exactly
    unreachable_bits: int = 0
    unaddressable_frames: int = 0  # frames using boards 9/10 or junk bit numbers
    skipped_owned: int = 0


class Encoder:
    """Turns target output states into sync bytes, checking each byte
    against a `Cyberstar` model."""

    def __init__(self, mode: str = "r12", rom: str = "1.7", owned: tuple = (HELEN_DIMMER,),
                 sim: Cyberstar | None = None):
        self.mode = mode
        self.sim = sim or Cyberstar(mode, rom, movement_enabled=True)
        self.owned = {b: 0 for b in range(N_BOARDS)}
        for b, m in owned:
            self.owned[b] |= m
        self.stats = PlanStats()
        self._cnr_entries = self._build_cnr_entries() if mode == "cnr" else None

    def _build_cnr_entries(self):
        tab = self.sim.table
        out = {}
        for board, base, sel in ((6, 0x00, 0x3C), (7, 0x20, 0x3E)):
            seen = {}
            for chan in range(0x40, 0x60):
                off = base + (chan - 0x40) * 2
                mask = tab[off] | (tab[off + 1] << 8)
                if mask and mask not in seen:
                    seen[mask] = chan
            out[board] = (sel, [(m, c) for m, c in seen.items()])
        return out

    # ------------------------------------------------------------------ helpers
    def _emit(self, buf: bytearray, b: int) -> None:
        buf.append(b)
        self.sim.feed(b)

    def _emit_pair(self, buf: bytearray, sel: int, chan: int) -> None:
        # the board byte sticks (SYNCBRD), so only send it when it changes
        if self.sim.brd != sel:
            self._emit(buf, sel)
        self._emit(buf, chan)

    # ------------------------------------------------------------------ main
    def frame_bytes(self, target_mask: int) -> bytes:
        """Bytes that take the model from its current state to `target_mask`."""
        st = self.stats
        st.frames += 1
        sim = self.sim
        buf = bytearray()

        tgt = [(target_mask >> (b * 16 + 1)) & 0xFFFF for b in range(N_BOARDS)]
        if target_mask >> (N_BOARDS * 16 + 1) or target_mask & 1:
            st.unaddressable_frames += 1

        # keep firmware-owned outputs as they are
        for b in range(N_BOARDS):
            if self.owned[b]:
                tgt[b] = (tgt[b] & ~self.owned[b]) | (sim.out[b] & self.owned[b])

        # unreachable boards (9, 10): keep their current state
        if any(tgt[b] != sim.out[b] for b in range(SYNC_BOARDS, N_BOARDS)):
            st.unaddressable_frames += 1
        for b in range(SYNC_BOARDS, N_BOARDS):
            tgt[b] = sim.out[b]

        # tied group: hardware can only have all three on or all off
        tied_vals = [bool(tgt[b] & m) for b, m in TIED_MASKS]
        if len(set(tied_vals)) > 1:
            st.tied_conflicts += 1
        want_tied = any(tied_vals)
        for b, m in TIED_MASKS:
            tgt[b] = (tgt[b] | m) if want_tied else (tgt[b] & ~m & 0xFFFF)
        cur_tied = bool(sim.out[0] & 0x0100)
        if want_tied != cur_tied:
            on = 1 if want_tied else 0
            # any of the three pairs works; reuse the current board byte if we can
            choices = [(0x30 | on, 0x48), (0x34 | on, 0x4D), (0x36 | on, 0x4D)]
            sel, chan = next(((s, c) for s, c in choices if sim.brd == s), choices[0])
            self._emit_pair(buf, sel, chan)

        # plain boards
        groups: list[tuple[int, list[int]]] = []
        cnr_boards = (6, 7) if self.mode == "cnr" else ()
        tied_bits = {b: 0 for b in range(N_BOARDS)}
        for b, m in TIED_MASKS:
            tied_bits[b] |= m
        for b in range(SYNC_BOARDS):
            if b in cnr_boards:
                continue
            diff = (sim.out[b] ^ tgt[b]) & ~tied_bits[b]
            if not diff:
                continue
            on_bits = diff & tgt[b]
            off_bits = diff & ~tgt[b]
            if off_bits:
                groups.append((0x30 + 2 * b, [0x40 + i for i in range(16) if off_bits >> i & 1]))
            if on_bits:
                groups.append((0x31 + 2 * b, [0x40 + i for i in range(16) if on_bits >> i & 1]))
        # start with the group that matches the board byte the controller already has
        groups.sort(key=lambda g: g[0] != sim.brd)
        for sel, chans in groups:
            for chan in chans:
                self._emit_pair(buf, sel, chan)

        # CNR light boards
        for b in cnr_boards:
            if sim.out[b] != tgt[b]:
                for sel, chan in self._cnr_plan(b, sim.out[b], tgt[b]):
                    self._emit_pair(buf, sel, chan)

        # verify against the model
        miss = 0
        for b in range(N_BOARDS):
            miss += _popcount(sim.out[b] ^ tgt[b])
        if miss:
            st.unreachable_frames += 1
            st.unreachable_bits += miss
        st.bytes += len(buf)
        return bytes(buf)

    def _cnr_plan(self, board: int, cur: int, tgt: int) -> list[tuple[int, int]]:
        sel_off, entries = self._cnr_entries[board]
        sel_on = sel_off + 1
        masks = [m for m, _ in entries]
        chan_of = {m: c for m, c in entries}

        def cover(need: int, allowed: list[int], avoid: int = 0):
            ops, rem = [], need
            while rem:
                best = max(allowed, key=lambda m: (_popcount(m & rem) * 16 - _popcount(m & avoid)), default=None)
                if best is None or not best & rem:
                    break
                ops.append(best)
                rem &= ~best
            return ops

        plans = []
        # A: only touch bits that need it (safe off, then safe on)
        # B: off with any mask, then safe on
        # C: on with any mask, then safe off
        for kind in "ABC":
            state, ops = cur, []
            if kind in "AB":
                allowed = [m for m in masks if not m & tgt] if kind == "A" else masks
                for m in cover(state & ~tgt, allowed, avoid=tgt & state):
                    ops.append((sel_off, m))
                    state &= ~m
                for m in cover(tgt & ~state, [m for m in masks if not m & ~tgt]):
                    ops.append((sel_on, m))
                    state |= m
            else:
                for m in cover(tgt & ~state, masks, avoid=~tgt & ~state & 0xFFFF):
                    ops.append((sel_on, m))
                    state |= m
                for m in cover(state & ~tgt, [m for m in masks if not m & tgt]):
                    ops.append((sel_off, m))
                    state &= ~m
            plans.append((_popcount(state ^ tgt), len(ops), ops))
        err, _, ops = min(plans, key=lambda p: (p[0], p[1]))
        return [(sel, chan_of[m]) for sel, m in ops]


# ---------------------------------------------------------------------------
# text / command helpers for the encoder
# ---------------------------------------------------------------------------

def sanitize_text(text: str, warn=None, max_len: int = TEXT_LEN) -> bytes:
    """LCD text the firmware will show exactly: printable ASCII, no '$'
    (ends the text) and no '%' (counts as an escape and can turn the
    next byte into a command), at most `max_len` characters (14 on Cyberamic)."""
    out = bytearray()
    for ch in text:
        o = ord(ch)
        if ch in "$%" or not 0x20 <= o <= 0x7E:
            if warn:
                warn(f"LCD text {text!r}: replaced {ch!r} with a space")
            o = 0x20
        out.append(o)
    if len(out) > max_len:
        if warn:
            warn(f"LCD text {text!r} is {len(out)} chars; the firmware shows only {max_len} - truncating")
        out = out[:max_len]
    return bytes(out)
