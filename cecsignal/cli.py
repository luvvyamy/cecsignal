"""cecsig - .cshw <-> Cyberamic/Cyberstar sync-data converter."""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from pathlib import Path

from . import __version__
from .cards import BOARD_NAMES, NOTES, describe, board_bit
from .convert import EncodeOptions, decode_signal_wav, show_to_signal_wav
from .cshw import CshwError, ShowFile
from .firmware import TEXT_LEN
from .wavio import WavError, read_wav

# ---------------------------------------------------------------- pretty output
_COLOR = sys.stdout.isatty() and os.environ.get("NO_COLOR") is None
if os.name == "nt":
    os.system("")  # turns on ANSI escape handling in old Windows consoles


def _c(code: str, s: str) -> str:
    return f"\x1b[{code}m{s}\x1b[0m" if _COLOR else s


def pink(s): return _c("38;5;213", s)
def cyan(s): return _c("38;5;87", s)
def lime(s): return _c("38;5;156", s)
def gold(s): return _c("38;5;221", s)
def dim(s): return _c("2", s)
def bold(s): return _c("1", s)


def banner():
    if _COLOR:
        bar = "".join(_c(f"38;5;{c}", "▀") for c in (201, 207, 213, 219, 225, 159, 123, 87, 51, 45) * 4)
        print(bar)
        print(" " + pink("★ cecsig ★") + dim(f" v{__version__}") + "  " + cyan("cshw ⇄ cyberstar sync data"))
        print(bar)


def info(msg): print(cyan("  ➜ ") + msg)
def ok(msg): print(lime("  ✔ ") + msg)
def warn(msg): print(gold("  ⚠ ") + msg, file=sys.stderr)
def fail(msg): print(_c("38;5;203", "  ✘ ") + msg, file=sys.stderr)


def _fmt_t(t: float) -> str:
    m, s = divmod(max(t, 0.0), 60)
    return f"{int(m):02d}:{s:06.3f}"


# ---------------------------------------------------------------- commands
def cmd_info(a):
    show = ShowFile.load(a.show)
    i = show.info()
    print(bold(Path(a.show).name))
    info(f"class {pink(i.class_name)}" + (dim(f"  [{i.library}]") if i.library else ""))
    if i.showtape_name is not None:
        info(f"showtape name: {i.showtape_name!r}  stage type {i.stage_type}  sub type {i.sub_type}")
    fr = f"{i.framerate:g} fps" + ("" if i.framerate_from_file else dim(" (default - not in file)"))
    info(f"{i.frames} frames @ {fr} = {_fmt_t(i.frames / i.framerate)}")
    if i.audio_bytes:
        try:
            w = read_wav(show.audio_wav)
            info(f"audio: {w.sample_rate} Hz, {w.channels} ch, {w.bits}-bit {w.fmt}, {_fmt_t(w.duration)}")
        except WavError as e:
            info(f"audio: {i.audio_bytes} bytes (not a WAV I can read: {e})")
    else:
        info("audio: none")
    frames = show.frames
    used: dict[int, int] = {}
    for m in frames:
        n = 0
        while m:
            if m & 1:
                used[n] = used.get(n, 0) + 1
            m >>= 1
            n += 1
    if used:
        print(bold("\n  signals in use:"))
        for sig in sorted(used):
            if sig == 0:
                continue
            b, bit = board_bit(sig)
            note = NOTES.get((b, bit))
            reach = "" if b < 8 else gold("  ← boards 9/10 can't be reached by sync data")
            print(f"   {sig:4d}  {describe(b, bit):48s} {dim(f'{used[sig]} frames')}{reach}")
            if note:
                print(dim(f"          ↳ {note}"))


def cmd_extract_audio(a):
    show = ShowFile.load(a.show)
    data = show.audio_wav
    if not data:
        fail("this showtape has no audio")
        return 1
    out = Path(a.output) if a.output else Path(a.show).with_name(Path(a.show).stem + "_audio.wav")
    out.write_bytes(data)
    ok(f"audio → {out}")


def cmd_to_wav(a):
    show = ShowFile.load(a.show)
    opt = EncodeOptions(mode=a.mode, rom=a.rom, tape_code=a.tape_code, title1=a.title1, title2=a.title2,
                        end_text=a.end_text, stop_bits=a.stop_bits, drive_dimmer=a.drive_dimmer)
    out = a.output or str(Path(a.show).with_suffix(""))
    data_ch = {"left": 0, "right": 1}.get(a.data_channel, None)
    if data_ch is None:
        data_ch = int(a.data_channel)
    info(f"encoding {len(show.frames)} frames for a Cyberstar in {pink(a.mode.upper())} mode")
    res = show_to_signal_wav(show, out, opt, sample_rate=a.sample_rate, amplitude=a.amplitude,
                             with_audio=a.with_audio, layout=a.layout, data_channel=data_ch,
                             channels=a.channels, fps=a.fps, warn=warn, info=info)
    st = res.stats
    info(f"{st.bytes} sync bytes, {st.bytes / max(st.frames, 1):.2f} per frame")
    lag_ms = res.late_cells_max / 4.8
    if lag_ms > 1000 / res.fps:
        warn(f"busy moments: data ran up to {lag_ms:.1f} ms behind ({res.late_cells_max} bit cells) - "
             f"the line only fits 8 bytes per 60 fps frame")
    if st.tied_conflicts:
        warn(f"{st.tied_conflicts} frames switch ChuckE.FlowerMouth / Pasqually b13 / Munch b13 differently - "
             f"the firmware ties them, so they were sent as ONE output (on if any is on)")
    if st.unreachable_frames:
        warn(f"{st.unreachable_frames} frames ({st.unreachable_bits} output bits) can't be produced exactly"
             + (" with the CNR light tables - use --mode r12" if a.mode == "cnr" else ""))
    if st.unaddressable_frames:
        warn(f"{st.unaddressable_frames} frames use signals beyond board 8 (> 128) - sync data can't reach those")
    if res.clipped:
        warn(f"{res.clipped} samples clipped (lower --amplitude or the audio)")
    for f in res.files:
        ok(f"wrote {f}")
    if a.mode == "r12":
        print(dim("  ✧ the controller must be in R12 mode. Its 'D' init setup resets to CNR (LF7C0 = 1 on 1.7);\n"
                  "    the R12/CNR menu flips it back."))


def cmd_to_cshw(a):
    tpl = ShowFile.load(a.template)
    fps = a.fps or tpl.framerate
    n_frames = a.frames
    if n_frames is None:
        dur = None
        src = tpl.audio_wav
        if a.audio:
            src = Path(a.audio).read_bytes()
        try:
            dur = read_wav(src).duration if src else None
        except WavError:
            dur = None
        if dur:
            n_frames = int(math.ceil(dur * fps))
    chan = None if a.channel == "auto" else {"left": 0, "right": 1}.get(a.channel, None)
    if a.channel not in ("auto", "left", "right"):
        chan = int(a.channel)
    res = decode_signal_wav(a.signal, mode=a.mode, rom=a.rom, channel=chan, fps=fps, offset=a.offset,
                            n_frames=n_frames, movement=a.movement, hysteresis=a.hysteresis, warn=warn)
    _report_decode(res, a.mode)
    tpl.frames = res.frames
    if a.audio:
        tpl.audio_wav = Path(a.audio).read_bytes()
        info(f"audio replaced with {a.audio}")
    out = Path(a.output) if a.output else Path(a.signal).with_name(Path(a.signal).stem + "-converted.cshw")
    tpl.save(out)
    ok(f"wrote {out}  ({len(res.frames)} frames @ {fps:g} fps)")
    if a.events:
        _write_events(res, a.events)


def _report_decode(res, asked_mode):
    st = res.stats
    info(f"channel {res.channel}: {st.edges} edges, bit cell {st.cell_samples:.3f} samples")
    info(f"{len(res.bytes)} bytes decoded" +
         (gold(f", {st.framing_errors} framing errors") if st.framing_errors else "") +
         (dim(f", {st.carrier_gaps} carrier gaps") if st.carrier_gaps else ""))
    if not res.bytes:
        warn("no sync data found - wrong channel? (try --channel left/right)")
    mode_note = f" (auto: {res.cnr_evidence} CNR-only codes seen)" if asked_mode == "auto" else ""
    info(f"mode {pink(res.mode.upper())}{mode_note}")
    if not res.movement_start_enabled:
        info("found $$S in the data: movement starts disabled until then, like the real controller")
    if res.ignored_while_disabled:
        info(dim(f"{res.ignored_while_disabled} movement bytes ignored while movement was off (MOVEENA = 0)"))
    for e in res.events:
        if e.kind == "lcd":
            print(f"   {dim(_fmt_t(e.t))}  {pink('LCD' + str(e.data['line']))} {e.data['text']!r}")
        elif e.kind == "command" and e.data["cmd"] not in "12T":
            print(f"   {dim(_fmt_t(e.t))}  {cyan('$$' + e.data['cmd'])}  {dim(e.data['what'])}")


def _write_events(res, path):
    doc = {
        "mode": res.mode,
        "channel": res.channel,
        "events": [{"t": round(e.t, 6), "kind": e.kind, **e.data} for e in res.events],
    }
    Path(path).write_text(json.dumps(doc, indent=2), encoding="utf-8")
    ok(f"events → {path}")


def cmd_decode(a):
    chan = None if a.channel == "auto" else {"left": 0, "right": 1}.get(a.channel, None)
    if a.channel not in ("auto", "left", "right"):
        chan = int(a.channel)
    res = decode_signal_wav(a.signal, mode=a.mode, rom=a.rom, channel=chan, fps=a.fps,
                            movement=a.movement, hysteresis=a.hysteresis, warn=warn)
    _report_decode(res, a.mode)
    if a.bytes:
        print(bold("\n  raw bytes:"))
        line = []
        last_t = None
        for b in res.bytes:
            if last_t is not None and b.t - last_t > 0.004:
                print(f"   {dim(_fmt_t(line[0][0]))}  " + " ".join(x[1] for x in line))
                line = []
            ch = chr(b.value & 0x7F)
            line.append((b.t, f"{b.value:02X}" + (dim(ch) if 0x20 < (b.value & 0x7F) < 0x7F else dim("·"))))
            last_t = b.t
        if line:
            print(f"   {dim(_fmt_t(line[0][0]))}  " + " ".join(x[1] for x in line))
    if a.events:
        _write_events(res, a.events)


# ---------------------------------------------------------------- argparse
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="cecsig", description=__doc__)
    p.add_argument("--version", action="version", version=__version__)
    sub = p.add_subparsers(dest="cmd", required=True)

    def common_fw(sp):
        sp.add_argument("--rom", choices=["1.7", "1.6"], default="1.7",
                        help="Cyberstar firmware (only changes one CNR table byte). default 1.7")

    s = sub.add_parser("info", help="show what's inside a .cshw")
    s.add_argument("show")
    s.set_defaults(fn=cmd_info)

    s = sub.add_parser("extract-audio", help="save the .cshw's audio as a .wav")
    s.add_argument("show")
    s.add_argument("-o", "--output")
    s.set_defaults(fn=cmd_extract_audio)

    s = sub.add_parser("to-wav", help=".cshw → sync data .wav (to play into the controller)")
    s.add_argument("show")
    s.add_argument("-o", "--output", help="output base name (default: next to the .cshw)")
    s.add_argument("--mode", choices=["r12", "cnr"], default="r12",
                   help="protocol mode the controller is set to (default r12: every light reachable)")
    common_fw(s)
    s.add_argument("--layout", choices=["separate", "inline", "none"], default="separate",
                   help="separate: show + -start + -end files (default); inline: all in one; none: show only")
    s.add_argument("--with-audio", action="store_true", help="put the show audio on the other channel")
    s.add_argument("--channels", type=int, default=2)
    s.add_argument("--data-channel", default="left", help="left/right/<index> (default left)")
    s.add_argument("--sample-rate", type=int, help="default 48000 (or the audio's rate with --with-audio)")
    s.add_argument("--amplitude", type=float, default=0.25, help="data level, 0-1 (default 0.25)")
    s.add_argument("--fps", type=float, help="override the file's frame rate")
    s.add_argument("--stop-bits", type=int, choices=[1, 2], default=1)
    s.add_argument("--tape-code", default="A900", help="command sent before $$S ('' = none). default A900")
    s.add_argument("--title1", default="CEC CUSTOM", help=f"LCD line 1 at start (max {TEXT_LEN} chars)")
    s.add_argument("--title2", default="SHOW", help=f"LCD line 2 at start (max {TEXT_LEN} chars)")
    s.add_argument("--end-text", default="INTERMEDIO", help="LCD line 1 at the end")
    s.add_argument("--drive-dimmer", action="store_true",
                   help="let the show control Helen.Dimmer (normally $$S/$$E own it)")
    s.set_defaults(fn=cmd_to_wav)

    def decode_opts(sp):
        sp.add_argument("--mode", choices=["auto", "r12", "cnr"], default="auto")
        common_fw(sp)
        sp.add_argument("--channel", default="auto", help="auto/left/right/<index>")
        sp.add_argument("--movement", choices=["auto", "on", "off"], default="auto",
                        help="movement enabled at the start? auto = off only if the data has a $$S")
        sp.add_argument("--hysteresis", type=float, default=0.15,
                        help="comparator window as a fraction of the peak level (default 0.15)")
        sp.add_argument("--events", help="write LCD text + commands to this .json")

    s = sub.add_parser("to-cshw", help="sync data .wav → .cshw (needs a template .cshw)")
    s.add_argument("signal")
    s.add_argument("-t", "--template", required=True, help=".cshw to take the audio + metadata from")
    s.add_argument("-o", "--output")
    s.add_argument("--audio", help="replace the audio with this .wav")
    s.add_argument("--fps", type=float, help="override the template's frame rate")
    s.add_argument("--frames", type=int, help="number of frames (default: audio length)")
    s.add_argument("--offset", type=float, default=0.0, help="seconds of signal before the show's t=0")
    decode_opts(s)
    s.set_defaults(fn=cmd_to_cshw)

    s = sub.add_parser("decode", help="just decode a sync data .wav and show what's in it")
    s.add_argument("signal")
    s.add_argument("--fps", type=float, default=60.0)
    s.add_argument("--bytes", action="store_true", help="dump the raw bytes too")
    decode_opts(s)
    s.set_defaults(fn=cmd_decode)
    return p


def main(argv=None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass
    args = build_parser().parse_args(argv)
    banner()
    try:
        return args.fn(args) or 0
    except (CshwError, WavError, FileNotFoundError, ValueError) as e:
        fail(str(e))
        return 1


if __name__ == "__main__":
    sys.exit(main())
