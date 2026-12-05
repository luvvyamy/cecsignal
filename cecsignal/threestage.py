"""
3-Stage Cyberstar: emulator, bit map and encoder.

Sources:
* "CEC 3 Stage Cyberstar ASCII values.pdf" (3 Stage Post 93): header / ASCII / RR bit per movement
* the 3-Stage Cyberstar EPROM "3-stage_3.9_RAND_27C256.BIN" (65C02 code, "(c) 2005 db"),
  disassembled here; addresses like [$C2A8] point into it.

It isn't the Cyberamic 68HC11 code, but the sync data is the same: same line code,
same parser rules [$C2A8]:
  bit 7 masked; '$'/'%' count as escapes; ' ' and < 0x30 ignored; after >= 2
  escapes the next byte >= 0x30 is the command ($40); without movement ($3F = 0)
  nothing else counts; 0x30-0x3F = board byte ($20); 0x40-0x5F = channel byte,
  stored as 0x9F - chan ($21), then carried out [$C60B].

Carrying out a pair [$C60B] is where 3-Stage differs:
  X = ((board - 0x30) & 0xFE) * 16 + (0x5F - chan)        (0..255)
so every header (board byte pair) owns 32 outputs, '_' = 0 ... '@' = 31.
The output table lives at $0400+X. The refresher [$C2FA] drives 128 hardware
addresses with two data lines each: line 1 = $0400+X (on if non-zero) for headers
1-4, line 2 = $0480+X (bit 0) for headers 5-8. In the RR Engine .rshw that's
the top drawer (TD bits 1-96) and the bottom drawer (BD = 150 + bit).

Special case: X = 8..13 (header 1 'W'..'R') are the curtains. "On" loads a
countdown of 0x1E ticks, "off" does nothing [$C62E/$C641]. The countdown runs in
the VIA timer IRQ [$C6D1]; the firmware's clock counts 120 of those ticks per
second [$C773], so the pulse is 0.25 s.

Commands [$C19D]: all of these clear the whole output table ($C5A1):
  S  wait for $$A or $$K + 3 tape-code bytes (code starting '9' always passes,
     anything else is checked; a bad code is only reported), then movement ON [$CE64/$E1A1]
  M, X, V  movement ON      E, Z  movement OFF       B  depends on the panel (reported)
  1/T, 2   LCD line 1/2, up to 16 chars, ends at '$' (bit 7 masked), and
           sets movement ON when done (even if it was off) [$CFE9]
  F G H I  A/V latch bits;  R L D W Y: other panel/VCR things (reported)
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .firmware import Event, PlanStats, _popcount

TEXT_LEN = 16
TICK = 1.0 / 120.0
CURTAIN_TICKS = 0x1E
CURTAIN_SECS = CURTAIN_TICKS * TICK
CURTAIN_X = range(8, 14)
BD = 150  # RR Engine bottom-drawer offset

HEADERS = 8

# (header 1-8, ASCII channel, RR bit (BD bits already +150), group, name, source)
# source: 'pdf' = the PDF; 'fw' = not in the PDF, from the firmware (see notes)
_RAW = """
1 _ 81 Spot Wink Spot
1 [ 85 Spot Munch Spot
1 ] 83 Spot PizzaCam Spot
1 @ 16 Chuck Body Lean
1 \\ 84 Spot Pasqually Spot
1 ^ 82 Spot Jasper Spot
1 A 15 Chuck Body Right
1 B 14 Chuck Body Left
1 C 13 Chuck Left Elbow
1 D 12 Chuck Left Arm Twist
1 E 11 Chuck Left Arm Raise
1 F 10 Chuck Right Ear
1 G 9 Chuck Left Ear
1 H 8 Chuck Head Up
1 I 7 Chuck Head Right
1 J 6 Chuck Head Left
1 K 5 Chuck Eyes Right
1 L 4 Chuck Eyes Left
1 M 3 Chuck Right Eyelid
1 N 2 Chuck Left Eyelid
1 O 1 Chuck Mouth
1 R 94 Curtains SL Close
1 S 93 Curtains SL Open
1 T 92 Curtains CS Close
1 U 91 Curtains CS Open
1 V 90 Curtains SR Close
1 W 89 Curtains SR Open
1 X 88 Spot Chuck E Spot
1 Y 87 Spot Helicopter Light
1 Z 86 Spot Helen Spot
2 _ 17 Chuck Right Arm Raise
2 [ 21 Pasqually Head Right
2 ] 19 Chuck Right Elbow
2 ^ 18 Chuck Right Arm Twist
2 H 40 Props Dual Pressure
2 I 39 Props Building Raise
2 J 38 Props Building Mouth
2 K 37 Props Unknown (inferred)
2 L 36 Props Unknown (inferred)
2 M 35 Pasqually Elbow L
2 N 34 Pasqually R Arm Swing
2 O 33 Pasqually L Arm Swing
2 P 32 Pasqually HiHat
2 Q 31 Pasqually Elbow R
2 R 30 Pasqually Mouth
2 S 29 Pasqually Eyes Right
2 T 28 Pasqually Eyes Left
2 U 27 Pasqually Right Eyelid
2 V 26 Pasqually Left Eyelid
2 W 25 Pasqually Head Left
2 X 24 Pasqually Flower Mouth?
2 Y 23 Pasqually Flower Mouth?
2 Z 22 Pasqually Head Up
3 @ 64 Pasqually Body Lean
3 A 63 Pasqually Kick Drum
3 B 62 Munch Body Lean
3 C 61 Munch Foot Tap
3 D 60 Munch Arm Raise
3 E 59 Munch Arm Raise
3 F 58 Munch Arm Swing
3 G 57 Munch Arm Swing
3 I 55 Munch Head Turn Right
3 J 54 Munch Head Turn Left
3 K 53 Munch Head Up
3 L 52 Munch Head Tip R
3 M 51 Munch Head Tip L
3 N 50 Props Munch Jr
3 O 49 Props Wink
3 P 48 PizzaCam Hands (inferred)
3 Q 47 Props Moon Raise
3 R 46 Props Moon Mouth
3 S 45 Munch Mouth
3 T 44 Munch Eyes Right
3 U 43 Munch Eyes Left
3 V 42 Munch Right Eyelid
3 W 41 Munch Left Eyelid
4 [ 69 Organ Organ Green
4 ] 67 Organ Organ Red
4 \\ 68 Organ Organ Amber
4 ^ 66 Organ Organ Blue
4 P 79 Sign Sign Strobe Cont.
4 Q 80 Sign Sign Strobe Flash
4 R 76 Sign Sign Inner
4 S 77 Sign Sign Middle
4 T 78 Sign Sign Outer
4 U 75 Organ Organ Strobe Flash
4 V 74 Organ Organ Strobe Cont.
4 W 73 Organ Organ Bottom
4 X 72 Organ Organ Middle
4 Y 71 Organ Organ Top
5 _ 231 S.E.Lights Green Background
5 [ 235 S.E.Lights Red Background
5 ] 233 S.E.Lights Amber (Sides of Sign)
5 @ 166 Jasper Mouth
5 \\ 234 S.E.Lights Blue Background
5 ^ 232 S.E.Lights Yellow (Side of Sign)
5 A 165 Jasper Body Lean
5 B 164 Jasper Right Wrist Out
5 C 163 Jasper Right Elbow Twist
5 D 162 Jasper Right Arm Twist
5 E 161 Jasper Right Arm Raise
5 F 160 Jasper Right Leg Kick
5 G 159 Jasper Left Leg Kick
5 H 158 Jasper Head Up
5 I 157 Jasper Head Turn Right
5 J 156 Jasper Head Turn Left
5 K 155 Jasper Guitar Raise
5 L 154 Jasper Guitar Hand Slide
5 M 153 Jasper Eyes Cross
5 N 152 Jasper Right Lid
5 O 151 Jasper Left Lid
5 P 246 S.E.Lights Guitar Spot
5 Q 245 S.E.Lights Star Tip/JukeBox
5 R 244 S.E.Lights Neon CEC Sign
5 S 243 S.E.Lights Blue Floor SL
5 T 242 S.E.Lights Red Floor SL
5 U 241 S.E.Lights Yellow Kick Drum
5 V 240 S.E.Lights Munch Jr / Gobo
5 W 239 S.E.Lights Moon Spot
5 X 238 S.E.Lights Building Spot
5 Y 237 S.E.Lights Blue-Yellow-Red
5 Z 236 S.E.Lights Red-Yellow-Red
6 _ 167 PizzaCam Mouth
6 [ 171 PizzaCam Head Turn Right
6 ] 169 Helen R Elbow
6 \\ 170 Helen R Arm Twist
6 ^ 168 Helen R Arm Raise
6 J 188 Helen Body Lean
6 K 187 Helen Body Turn Right
6 L 186 Helen Body Turn Left
6 M 185 Helen Mouth
6 N 184 Helen Eyes Right
6 O 183 Helen Eyes Left
6 P 182 Helen Right Eye Lid
6 Q 181 Helen Left Eye Lid
6 R 180 Helen Head Up
6 S 179 Helen Head Right
6 T 178 Helen Head Left
6 U 177 Helen Right Ear
6 V 176 Helen Left Ear
6 W 175 Helen L Arm Twist
6 X 174 Helen L Elbow
6 Y 173 Helen L Arm Raise
6 Z 172 PizzaCam Head Raise
7 U 193 PizzaCam Eyes Cross
7 V 192 PizzaCam Right Lid
7 W 191 PizzaCam Left Lid
8 [ 219 FloodLights Red Floods SR
8 ] 217 FloodLights Green Floods SR
8 \\ 218 FloodLights Amber Floods SR
8 ^ 216 FloodLights Blue Floods SR
8 P 230 S.E.Lights Red Snare
8 Q 229 FloodLights Red Floods SL
8 R 228 FloodLights Amber Floods SL
8 S 227 FloodLights Green Floods SL
8 T 226 FloodLights Blue Floods SL
8 U 225 S.E.Lights Fiber Optic Curtain
8 V 224 FloodLights Red Floods CS
8 W 223 FloodLights Amber Floods CS
8 X 222 FloodLights Green Floods CS
8 Y 221 FloodLights Blue Floods CS
8 Z 220 S.E.Lights Star Burst
"""


@dataclass(frozen=True)
class Output:
    header: int      # 1..8
    chan: int        # 0x40..0x5F
    x: int           # firmware output index 0..255
    bit: int         # RR Engine signal number
    group: str
    name: str

    @property
    def label(self) -> str:
        drawer = f"BD {self.bit - BD}" if self.bit > BD else f"TD {self.bit}"
        return f"{self.group} {self.name} (hdr {self.header} '{chr(self.chan)}', X={self.x:02X}, {drawer})"


def output_index(header: int, chan: int) -> int:
    """[$C613]: ((board byte - 0x30) & 0xFE) << 4 + (0x5F - chan)."""
    return 32 * (header - 1) + (0x5F - chan)


def _parse():
    outs = []
    for line in _RAW.strip().splitlines():
        h, ch, bit, group, name = line.split(" ", 4)
        ch = ch.replace("\\\\", "\\")
        c = ord(ch)
        outs.append(Output(int(h), c, output_index(int(h), c), int(bit), group, name))
    return outs


OUTPUTS: list[Output] = _parse()
BY_X: dict[int, Output] = {o.x: o for o in OUTPUTS}
BY_BIT: dict[int, Output] = {o.bit: o for o in OUTPUTS}
assert len(BY_X) == len(OUTPUTS) and len(BY_BIT) == len(OUTPUTS), "duplicate X or bit in the 3-Stage map"
for _o in OUTPUTS:  # drawer = data line: headers 1-4 -> TD, 5-8 -> BD
    assert (_o.x >= 128) == (_o.bit > BD), _o

# curtains: (open X, close X) pairs, used by the 'latch' decode option
CURTAIN_PAIRS = {(0x5F - ord(o_)): (0x5F - ord(c_)) for o_, c_ in (("S", "R"), ("U", "T"), ("W", "V"))}
CURTAIN_PAIRS.update({v: k for k, v in list(CURTAIN_PAIRS.items())})

KNOWN_MASK = 0
PLAIN_MASK = 0       # everything except the curtains
for _o in OUTPUTS:
    KNOWN_MASK |= 1 << _o.bit
    if _o.x not in CURTAIN_X:
        PLAIN_MASK |= 1 << _o.bit
CURTAINS = [o for o in OUTPUTS if o.x in CURTAIN_X]


COMMAND_NAMES = {
    "S": "show start (waits for $$A/$$K + 3-byte tape code, then movement on, outputs cleared)",
    "M": "movement on, outputs cleared",
    "X": "movement on, outputs cleared",
    "V": "movement on, outputs cleared (+ L)",
    "E": "show end (movement off, outputs cleared)",
    "Z": "stop (movement off, outputs cleared)",
    "B": "birthday/break sequence (depends on panel state)",
    "A": "tape type A (only means something right after $$S)",
    "K": "tape type K (only means something right after $$S)",
    "F": "A/V latch bit 0 off", "G": "A/V latch bit 0 on",
    "H": "A/V latch bit 1 off (if movement on)", "I": "A/V latch bit 1 on (if movement on)",
    "R": "A/V latch bit 7 off + timer", "L": "deck latch bit 0 off + timers",
    "D": "show program credits", "W": "wait for ENTER", "Y": "flag $4A = 1",
    "1": "LCD line 1 text", "T": "LCD line 1 text", "2": "LCD line 2 text",
}


class ThreeStage:
    """Byte-at-a-time model of the 3-Stage Cyberstar's sync-data side.
    Same interface as firmware.Cyberstar (feed, frame_mask, events, moveena...)."""

    def __init__(self, movement_enabled: bool = True, curtains: str = "pulse"):
        if curtains not in ("pulse", "latch"):
            raise ValueError("curtains must be 'pulse' or 'latch'")
        self.curtains = curtains
        self.table = [0] * 256
        self.mask = 0                      # RR bits of the non-curtain outputs that are on
        self.curtain_until = [0.0] * 256   # for X in CURTAIN_X: pulse end time
        self.latched = [0] * 256           # 'latch' view of the curtains
        self.esc = 0
        self.brd: int | None = None
        self.chan: int | None = None
        self.moveena = movement_enabled
        self.events: list[Event] = []
        self.ignored_while_disabled = 0
        self.unmapped_hits: dict[int, int] = {}
        self._pending: int | None = None
        self._text: dict | None = None
        self._tape: dict | None = None     # $$S in progress
        self.t = 0.0
        self.cnr_only_pairs = 0            # interface parity with Cyberstar

    # ------------------------------------------------------------------ state
    def on(self, x: int, t: float | None = None) -> bool:
        if x in CURTAIN_X:
            return (t if t is not None else self.t) < self.curtain_until[x]
        return bool(self.table[x]) if x < 128 else bool(self.table[x] & 1)

    def frame_mask(self, t: float | None = None) -> int:
        t = self.t if t is None else t
        mask = self.mask
        for o in CURTAINS:
            v = self.latched[o.x] if self.curtains == "latch" else t < self.curtain_until[o.x]
            if v:
                mask |= 1 << o.bit
        return mask

    def _clear(self):  # $C5A1
        self.table = [0] * 256
        self.mask = 0
        self.curtain_until = [0.0] * 256

    # ------------------------------------------------------------------ input
    def feed(self, raw: int, t: float = 0.0) -> None:
        raw &= 0xFF
        self.t = max(self.t, t)
        self._check_tape_timeout(t)
        self._irq(raw, t)
        if self._text is not None:
            self._text_byte(raw, t)
            return
        if self._tape is not None:
            self._tape_byte(raw, t)
            return
        if self._pending is not None:
            cmd, self._pending = self._pending, None
            self._command(cmd, t)

    def feed_bytes(self, data, t: float = 0.0) -> None:
        for b in data:
            self.feed(b, t)

    def _irq(self, raw: int, t: float) -> None:  # $C2A8
        a = raw & 0x7F
        if a in (0x24, 0x25):
            self.esc = (self.esc + 1) & 0xFF
            return
        if a < 0x30:
            return
        if self.esc >= 2:
            self.esc = 0
            self._pending = a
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
        self._movement(t)

    def _movement(self, t: float) -> None:  # $C60B
        if self.brd is None:
            return
        x = (((self.brd - 0x30) & 0xFE) << 4) + (0x5F - self.chan)
        x &= 0xFF
        on = self.brd & 1
        if x not in BY_X:
            self.unmapped_hits[x] = self.unmapped_hits.get(x, 0) + 1
        if x in CURTAIN_X:
            if on:
                self.table[x] = CURTAIN_TICKS
                self.curtain_until[x] = t + CURTAIN_SECS
                self.latched[x] = 1
                self.latched[CURTAIN_PAIRS[x]] = 0
            return
        if on:
            self.table[x] |= 1
        else:
            self.table[x] &= 0xFE
        o = BY_X.get(x)
        if o is not None:
            if self.on(x):
                self.mask |= 1 << o.bit
            else:
                self.mask &= ~(1 << o.bit)

    def _check_tape_timeout(self, t: float) -> None:
        if self._tape is not None and t - self._tape["t"] > 30.0:
            self.events.append(Event(t, "note", {"what": "$$S: no tape code within 30 s"}))
            self._start_show(t)

    def _start_show(self, t: float) -> None:  # $CE83
        self._tape = None
        self._pending = None
        self._clear()
        self.moveena = True

    def _tape_byte(self, raw: int, t: float) -> None:  # $E1C4 / $E1F9
        tp = self._tape
        if tp["code"] is None:
            if self._pending in (0x41, 0x4B):
                cmd, self._pending = self._pending, None
                self.events.append(Event(t, "command", {"cmd": chr(cmd), "what": COMMAND_NAMES[chr(cmd)]}))
                tp["code"] = bytearray()
            return
        if raw == 0:
            return
        tp["code"].append(raw & 0x3F)
        if len(tp["code"]) == 3:
            code = bytes(tp["code"])
            ok = code[0] == 0x39
            self.events.append(Event(t, "note", {"what": f"tape code {code!r}" + ("" if ok else " (not a 9xx code - firmware checks it, a bad one only shows 'Invalid tape #')")}))
            self._start_show(t)

    def _command(self, a: int, t: float) -> None:  # $C19D
        c = chr(a)
        self.events.append(Event(t, "command", {"cmd": c, "what": COMMAND_NAMES.get(c, "unknown (ignored)")}))
        if c in ("1", "T", "2"):
            self._text = {"line": 2 if c == "2" else 1, "chars": bytearray(), "count": 0x11, "t": t}
            self.moveena = False
            return
        if c == "S":
            self._tape = {"t": t, "code": None}
        elif c in ("M", "X", "V"):
            self._clear()
            self.moveena = True
        elif c in ("E", "Z"):
            self._clear()
            self.moveena = False

    def _text_byte(self, raw: int, t: float) -> None:  # $CFF7
        tx = self._text
        if raw == 0:
            return
        tx["count"] -= 1
        if tx["count"] == 0 or (raw & 0x7F) == 0x24:
            text = tx["chars"].decode("latin-1").ljust(TEXT_LEN)
            self.events.append(Event(tx["t"], "lcd", {"line": tx["line"], "text": text}))
            self.esc = 0
            self.moveena = True          # $D02B: always on afterwards
            self._text = None
            return
        tx["chars"].append(raw)


# ---------------------------------------------------------------------------
# encoder
# ---------------------------------------------------------------------------

def _bits(m: int):
    n = 0
    while m:
        if m & 1:
            yield n
        m >>= 1
        n += 1


class ThreeStageEncoder:
    def __init__(self, sim: ThreeStage | None = None):
        self.sim = sim or ThreeStage(movement_enabled=True)
        self.stats = PlanStats()
        self._prev_curtain_bits = 0
        self.unknown_bits: dict[int, int] = {}

    def _emit(self, buf: bytearray, b: int) -> None:
        buf.append(b)
        self.sim.feed(b, self.sim.t)

    def _emit_pair(self, buf: bytearray, sel: int, chan: int) -> None:
        if self.sim.brd != sel:
            self._emit(buf, sel)
        self._emit(buf, chan)

    def frame_bytes(self, target_mask: int, t: float | None = None) -> bytes:
        st = self.stats
        st.frames += 1
        sim = self.sim
        if t is not None:
            sim.t = max(sim.t, t)
        buf = bytearray()

        # bits the 3-Stage map doesn't know
        extra = target_mask & ~KNOWN_MASK
        if extra:
            st.unaddressable_frames += 1
            for n in _bits(extra):
                self.unknown_bits[n] = self.unknown_bits.get(n, 0) + 1

        groups: dict[int, list[int]] = {}               # board byte -> channels
        for n in _bits((target_mask ^ sim.mask) & PLAIN_MASK):
            o = BY_BIT[n]
            want = bool(target_mask >> n & 1)
            sel = 0x30 + 2 * (o.header - 1) + (1 if want else 0)
            groups.setdefault(sel, []).append(o.chan)
        # curtains: a rising edge sends one pulse; falling edges can't be sent
        curtain_bits = target_mask & ~PLAIN_MASK & KNOWN_MASK
        for n in _bits(curtain_bits & ~self._prev_curtain_bits):
            groups.setdefault(0x31, []).append(BY_BIT[n].chan)
        self._prev_curtain_bits = curtain_bits

        # one board byte per group, starting with the one the controller already
        # has. (Tried sending movements before lights: costs more board bytes
        # and makes the backlog worse. Fewest bytes wins.)
        for sel in sorted(groups, key=lambda s: (s != sim.brd, s)):
            for chan in groups[sel]:
                self._emit_pair(buf, sel, chan)

        miss = _popcount((target_mask ^ sim.mask) & PLAIN_MASK)
        if miss:
            st.unreachable_frames += 1
            st.unreachable_bits += miss
        st.bytes += len(buf)
        return bytes(buf)
