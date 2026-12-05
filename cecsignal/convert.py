"""High level conversions: showtape frames <-> Cyberstar sync-data audio.

system = 'cyberamic' (.cshw, 68HC11 Cyberstar 1.6/1.7) or '3stage' (.rshw,
6502 3-Stage Cyberstar; see threestage.py)."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from . import modem
from .cshw import ShowFile
from . import threestage
from .firmware import TEXT_LEN, Cyberstar, Encoder, Event, PlanStats, sanitize_text
from .threestage import ThreeStage, ThreeStageEncoder
from .wavio import WavWriter, read_wav, WavError


def _noop(msg: str) -> None:
    pass


# ---------------------------------------------------------------------------
# frames -> sync data
# ---------------------------------------------------------------------------

SYSTEMS = ("cyberamic", "3stage")


@dataclass
class EncodeOptions:
    system: str = "cyberamic"
    mode: str = "r12"
    rom: str = "1.7"
    tape_code: str = "A900"           # cyberamic: $$<code> before $$S; 3stage: $$<c0> + <rest> after $$S
    title1: str = "CEC CUSTOM"
    title2: str = "SHOW"
    end_text: str = "INTERMEDIO"
    lead_in: float = 1.0              # idle line before the first command
    cmd_gap: float = 0.025            # idle between commands
    text_gap: float = 0.05            # idle between $$1/$$2 and the text itself
    start_len: float = 8.0            # minimum length of the start sequence
    end_len: float = 8.0
    stop_bits: int = 1
    drive_dimmer: bool = False        # let the show drive Helen.Dimmer (firmware owns it)
    start_ack_gap: float = 0.1        # 3stage: idle after $$S so the main loop runs it before $$A arrives

    @property
    def text_len(self) -> int:
        return threestage.TEXT_LEN if self.system == "3stage" else TEXT_LEN


def _command_ops(sched: modem.Schedule, cmd: str, opt: EncodeOptions, warn):
    sched.send(b"$$" + cmd.encode("ascii"))
    sched.idle(opt.cmd_gap)


def _text_ops(sched: modem.Schedule, line: int, text: str, opt: EncodeOptions, warn):
    if not text:
        return
    sched.send(b"$$" + (b"1" if line == 1 else b"2"))
    # give the main loop time to pick up the command and start listening
    # before the first character arrives (L8D42 clears SYNCBYTE first)
    sched.idle(opt.text_gap)
    body = sanitize_text(text, warn, opt.text_len)
    # the firmware stops after 14 (cyberamic) / 16 (3stage) chars by eating
    # the next byte; a '$' ends it earlier. Either way the byte is gone, so
    # always send '$'.
    sched.send(body + b"$")
    sched.idle(opt.cmd_gap)


def start_schedule(opt: EncodeOptions, warn=_noop) -> modem.Schedule:
    s = modem.Schedule()
    s.idle(opt.lead_in)
    if opt.system == "3stage":
        # [$CE64] $$S runs the tape check [$E1A1]: it waits for $$A/$$K, then
        # takes the next 3 bytes as the tape code ('9..' always passes).
        # The gaps let the main loop pick up S (A would overwrite it in $40)
        # and finish printing '*' before the code bytes come ($E1F5 clears $41).
        s.send(b"$$S")
        s.idle(opt.start_ack_gap)
        code = opt.tape_code or "A900"
        s.send(b"$$" + code[:1].encode("ascii"))
        s.idle(opt.text_gap)
        s.send(code[1:].encode("ascii"))
        s.idle(opt.cmd_gap)
        _text_ops(s, 1, opt.title1, opt, warn)
        _text_ops(s, 2, opt.title2, opt, warn)
        return s
    if opt.tape_code:
        _command_ops(s, opt.tape_code, opt, warn)
    _command_ops(s, "S", opt, warn)
    _text_ops(s, 1, opt.title1, opt, warn)
    _text_ops(s, 2, opt.title2, opt, warn)
    return s


def end_schedule(opt: EncodeOptions, warn=_noop) -> modem.Schedule:
    s = modem.Schedule()
    s.idle(opt.cmd_gap)
    if opt.system == "3stage":
        # text first: on 3-Stage the text reader turns movement back ON [$D02B],
        # and $$M is "movement on", so neither may come after $$E
        _text_ops(s, 1, opt.end_text, opt, warn)
        _command_ops(s, "E", opt, warn)
        return s
    _command_ops(s, "E", opt, warn)
    _command_ops(s, "M", opt, warn)
    _text_ops(s, 1, opt.end_text, opt, warn)
    return s


def _run_schedule_through(sim, sched: modem.Schedule):
    for op, arg in sched.ops:
        if op == "bytes":
            sim.feed_bytes(arg)


@dataclass
class EncodeResult:
    files: list = field(default_factory=list)
    stats: PlanStats | None = None
    late_cells_max: int = 0
    frames: int = 0
    fps: float = 60.0
    clipped: int = 0
    unknown_bits: dict = field(default_factory=dict)   # 3stage: bits with no header/channel


def encode_frames(frames, fps: float, opt: EncodeOptions, include_start: bool, warn=_noop):
    """Plan the bytes for every frame. Returns (frame_schedule, encoder)."""
    if opt.system == "3stage":
        enc = ThreeStageEncoder()
    else:
        owned = () if opt.drive_dimmer else ((4, 0x0100),)
        enc = Encoder(opt.mode, opt.rom, owned=owned)
    sim = enc.sim
    if include_start:
        # the start sequence plays right before the show: run it through the
        # model so the encoder starts from the state it leaves behind
        sim.moveena = False
        _run_schedule_through(sim, start_schedule(opt))
        if not sim.moveena:
            warn("start sequence didn't enable movement?!")
    sched = modem.Schedule()
    three = opt.system == "3stage"
    for f, mask in enumerate(frames):
        data = enc.frame_bytes(mask, f / fps) if three else enc.frame_bytes(mask)
        if data:
            sched.at(f / fps)
            sched.send(data)
    return sched, enc


def _render(path: Path, bits: modem.BitStream, sr: int, amplitude: float,
            channels: int, data_ch: int, audio: np.ndarray | None, audio_delay: int) -> int:
    others = [c for c in range(channels) if c != data_ch]
    use_audio = audio is not None and others
    with WavWriter(path, sr, channels) as w:
        pos = 0
        for block in modem.render_biphase(bits.bits, sr, amplitude=amplitude):
            out = np.zeros((len(block), channels), dtype=np.float32)
            out[:, data_ch] = block
            if use_audio:
                a0 = pos - audio_delay
                seg = np.zeros(len(block), dtype=np.float32)
                lo, hi = max(a0, 0), min(a0 + len(block), len(audio))
                if hi > lo:
                    seg[lo - a0:hi - a0] = audio[lo:hi]
                out[:, others] = seg[:, None]
            w.write(out)
            pos += len(block)
        # audio runs longer than the data: finish it (data channel silent)
        if use_audio and audio_delay + len(audio) > pos:
            if pos >= audio_delay:
                rest = audio[pos - audio_delay:]
            else:
                rest = np.concatenate((np.zeros(audio_delay - pos, dtype=np.float32), audio))
            out = np.zeros((len(rest), channels), dtype=np.float32)
            out[:, others] = rest[:, None]
            w.write(out)
        return w.clipped


def _load_audio_mono(show: ShowFile, sr_out: int | None, warn):
    data = show.audio_wav
    if not data:
        warn("the showtape has no audio")
        return None, None
    try:
        wav = read_wav(data)
    except WavError as e:
        warn(f"can't read the showtape's audio ({e}); leaving the audio channel empty")
        return None, None
    mono = np.zeros(wav.frames, dtype=np.float32)
    for c in range(wav.channels):
        mono += wav.channel(c)
    mono /= wav.channels
    if sr_out is None or sr_out == wav.sample_rate:
        return mono, wav.sample_rate
    n_out = int(round(wav.frames * sr_out / wav.sample_rate))
    t = np.arange(n_out) * (wav.sample_rate / sr_out)
    return np.interp(t, np.arange(wav.frames), mono).astype(np.float32), sr_out


def show_to_signal_wav(show: ShowFile, out_base, opt: EncodeOptions, *, sample_rate: int | None = None,
                       amplitude: float = 0.25, with_audio: bool = False, layout: str = "separate",
                       data_channel: int = 0, channels: int = 2, fps: float | None = None,
                       warn=_noop, info=_noop) -> EncodeResult:
    """layout: 'separate' (<base>.wav + <base>-start.wav + <base>-end.wav, like
    CECSignalTools), 'inline' (one file: start, show, end) or 'none' (show only)."""
    out_base = Path(out_base)
    if out_base.suffix.lower() == ".wav":
        out_base = out_base.with_suffix("")
    fps = fps or show.framerate
    frames = show.frames
    res = EncodeResult(frames=len(frames), fps=fps)
    if not frames:
        warn("the showtape has no signal frames")
    if channels < 1 or not 0 <= data_channel < channels:
        raise ValueError("bad channel layout")
    if with_audio and channels < 2:
        raise ValueError("--with-audio needs at least 2 channels")

    audio = None
    if with_audio:
        audio, sr_a = _load_audio_mono(show, sample_rate, warn)
        if sample_rate is None and sr_a:
            sample_rate = sr_a
    sr = sample_rate or 48000

    include_start = layout != "none"
    frame_sched, enc = encode_frames(frames, fps, opt, include_start, warn)
    res.stats = enc.stats
    res.unknown_bits = getattr(enc, "unknown_bits", {})

    if layout == "inline":
        start = start_schedule(opt, warn)
        start_bits = modem.schedule_to_bits(start, stop_bits=opt.stop_bits)
        pre = max(len(start_bits.bits) / modem.BAUD, opt.start_len)
        sched = modem.Schedule()
        sched.ops.extend(start.ops)
        for op, arg in frame_sched.ops:
            sched.ops.append((op, arg + pre) if op == "at" else (op, arg))
        sched.at(pre + len(frames) / fps)
        sched.ops.extend(end_schedule(opt, warn).ops)
        bits = modem.schedule_to_bits(sched, stop_bits=opt.stop_bits, tail_secs=opt.end_len)
        res.late_cells_max = bits.max_late_cells
        delay = int(round(pre * sr))
        res.clipped += _render(out_base.with_suffix(".wav"), bits, sr, amplitude, channels,
                               data_channel, audio, delay)
        res.files.append(out_base.with_suffix(".wav"))
        info(f"show data starts at {pre:.3f} s into the file")
    else:
        frame_sched.at(len(frames) / fps)
        bits = modem.schedule_to_bits(frame_sched, stop_bits=opt.stop_bits)
        res.late_cells_max = bits.max_late_cells
        main = out_base.with_suffix(".wav")
        res.clipped += _render(main, bits, sr, amplitude, channels, data_channel, audio, 0)
        res.files.append(main)
        if layout == "separate":
            for suffix, sched, length in (("-start", start_schedule(opt, warn), opt.start_len),
                                          ("-end", end_schedule(opt, warn), opt.end_len)):
                b = modem.schedule_to_bits(sched, stop_bits=opt.stop_bits)
                pad = max(0.0, length - len(b.bits) / modem.BAUD)
                b = modem.schedule_to_bits(sched, stop_bits=opt.stop_bits, tail_secs=pad)
                p = out_base.with_name(out_base.name + suffix + ".wav")
                res.clipped += _render(p, b, sr, amplitude, channels, data_channel, None, 0)
                res.files.append(p)
    return res


# ---------------------------------------------------------------------------
# sync data -> frames
# ---------------------------------------------------------------------------

@dataclass
class DecodeResult:
    frames: list
    events: list
    bytes: list               # DecodedByte
    channel: int
    mode: str
    stats: modem.DemodStats
    movement_start_enabled: bool
    cnr_evidence: int
    ignored_while_disabled: int


def pick_channel(wav, warn=_noop, probe_secs: float = 30.0) -> int:
    best, best_score = 0, -1
    n = int(min(wav.frames, probe_secs * wav.sample_rate))
    for c in range(wav.channels):
        st = modem.DemodStats()
        got = modem.demodulate(wav.channel(c, 0, n), wav.sample_rate, stats=st)
        score = len(got) - st.framing_errors - st.biphase_errors
        if score > best_score:
            best, best_score = c, score
    if best_score <= 0 and n < wav.frames:
        # nothing at the start? try the whole file
        for c in range(wav.channels):
            st = modem.DemodStats()
            got = modem.demodulate(wav.channel(c), wav.sample_rate, stats=st)
            score = len(got) - st.framing_errors - st.biphase_errors
            if score > best_score:
                best, best_score = c, score
    return best


def decode_signal_wav(path, *, mode: str = "auto", rom: str = "1.7", channel: int | None = None,
                      fps: float = 60.0, offset: float = 0.0, n_frames: int | None = None,
                      movement: str = "auto", hysteresis: float = 0.15, system: str = "cyberamic",
                      curtains: str = "latch", warn=_noop) -> DecodeResult:
    wav = read_wav(path)
    ch = pick_channel(wav, warn) if channel is None else channel
    st = modem.DemodStats()
    decoded = modem.demodulate(wav.channel(ch), wav.sample_rate, hysteresis_ratio=hysteresis, stats=st)

    three = system == "3stage"
    # first pass: look for $$S and for CNR-only codes
    probe = ThreeStage(True) if three else Cyberstar("r12", rom, movement_enabled=True)
    for b in decoded:
        probe.feed(b.value, b.t)
    cnr_evidence = probe.cnr_only_pairs
    has_start = any(e.kind == "command" and e.data["cmd"] == "S" for e in probe.events)
    if three:
        mode = "3stage"
    elif mode == "auto":
        mode = "cnr" if cnr_evidence else "r12"
    if movement == "auto":
        start_enabled = not has_start
    else:
        start_enabled = movement == "on"

    if three:
        sim = ThreeStage(start_enabled, curtains=curtains)
    else:
        sim = Cyberstar(mode, rom, movement_enabled=start_enabled)
    total = n_frames if n_frames is not None else int(math.ceil(wav.duration * fps))
    frames = []
    i = 0
    nb = len(decoded)
    for f in range(total):
        t_end = (f + 1) / fps
        while i < nb and decoded[i].t - offset < t_end:
            sim.feed(decoded[i].value, decoded[i].t - offset)
            i += 1
        frames.append(sim.frame_mask(t_end) if three else sim.frame_mask())
    # anything after the last frame still counts for events
    while i < nb:
        sim.feed(decoded[i].value, decoded[i].t - offset)
        i += 1
    return DecodeResult(frames, sim.events, decoded, ch, mode, st, start_enabled,
                        cnr_evidence, sim.ignored_while_disabled)
