import io
import random
import struct
import tempfile
import unittest
from pathlib import Path

import numpy as np

from cecsignal import modem, nrbf
from cecsignal.convert import EncodeOptions, decode_signal_wav, show_to_signal_wav
from cecsignal.cshw import ShowFile, frames_from_signal, signal_from_frames
from cecsignal.firmware import Cyberstar, Encoder, sanitize_text
from cecsignal.wavio import WavWriter, read_wav

LIB = "Assembly-CSharp, Version=0.0.0.0, Culture=neutral, PublicKeyToken=null"


# ---------------------------------------------------------------------------
# a hand-written BinaryFormatter stream shaped like the RR Engine's rshwFormat
# ---------------------------------------------------------------------------

def lps(s):
    b = s.encode()
    out = bytearray()
    n = len(b)
    while True:
        if n > 0x7F:
            out.append((n & 0x7F) | 0x80)
            n >>= 7
        else:
            out.append(n)
            break
    return bytes(out) + b


def i32(v):
    return struct.pack("<i", v)


def make_wav_bytes(seconds=0.5, sr=22050):
    buf = io.BytesIO()
    n = int(seconds * sr)
    t = np.arange(n) / sr
    pcm = (np.sin(2 * np.pi * 440 * t) * 8000).astype("<i2")
    data = pcm.tobytes()
    buf.write(b"RIFF" + struct.pack("<I", 36 + len(data)) + b"WAVE")
    buf.write(b"fmt " + struct.pack("<IHHIIHH", 16, 1, 1, sr, sr * 2, 2, 16))
    buf.write(b"data" + struct.pack("<I", len(data)) + data)
    return buf.getvalue()


def make_cshw(signal, audio, framerate=60.0):
    out = bytearray()
    out += bytes([0]) + i32(1) + i32(-1) + i32(1) + i32(0)               # header
    out += bytes([12]) + i32(2) + lps(LIB)                               # BinaryLibrary
    members = ["<MetaData>k__BackingField", "<NewRshw>k__BackingField",
               "<audioData>k__BackingField", "<signalData>k__BackingField",
               "<ExistingStage>k__BackingField", "<StudioC>k__BackingField",
               "<StudioCConversion>k__BackingField"]
    out += bytes([5]) + i32(1) + lps("rshwFormat") + i32(len(members))
    for m in members:
        out += lps(m)
    out += bytes([4, 0, 7, 7, 4, 4, 0])                                   # binary types
    out += lps("rshwFormat+RRMetaData") + i32(2)                          # Class
    out += bytes([1])                                                     # Primitive Boolean
    out += bytes([2])                                                     # PrimitiveArray Byte
    out += bytes([8])                                                     # PrimitiveArray Int32
    out += lps("rshwFormat+ExistingStageRR[]") + i32(2)
    out += lps("rshwFormat+StudioCRR[]") + i32(2)
    out += bytes([1])                                                     # Primitive Boolean
    out += i32(2)                                                         # library id
    # values
    # MetaData struct, inline
    out += bytes([5]) + i32(3) + lps("rshwFormat+RRMetaData") + i32(4)
    for m in ("showtapeName", "stageType", "subType", "framerate"):
        out += lps(m)
    out += bytes([1, 0, 0, 0]) + bytes([8, 8, 11]) + i32(2)
    out += bytes([6]) + i32(6) + lps("Test Show ✨") + i32(3) + i32(0) + struct.pack("<f", framerate)
    out += bytes([1])                                                     # NewRshw = true
    out += bytes([9]) + i32(4)                                            # audioData -> 4
    out += bytes([9]) + i32(5)                                            # signalData -> 5
    out += bytes([9]) + i32(7)                                            # ExistingStage -> 7
    out += bytes([10])                                                    # StudioC = null
    out += bytes([0])                                                     # StudioCConversion
    # queued objects
    out += bytes([15]) + i32(4) + i32(len(audio)) + bytes([2]) + audio
    out += bytes([15]) + i32(5) + i32(len(signal)) + bytes([8]) + b"".join(i32(v) for v in signal)
    # ExistingStageRR[2]: BinaryArray of structs; 2nd uses ClassWithId; LCD/Markers null
    out += bytes([7]) + i32(7) + bytes([0]) + i32(1) + i32(2) + bytes([4]) + lps("rshwFormat+ExistingStageRR") + i32(2)
    out += bytes([5]) + i32(-8) + lps("rshwFormat+ExistingStageRR") + i32(3)
    for m in ("birthdayData", "LCD", "Markers"):
        out += lps(m)
    out += bytes([7, 4, 4]) + bytes([8]) + lps("rshwFormat+LCDData[]") + i32(2) + lps("rshwFormat+MarkerData[]") + i32(2)
    out += i32(2)
    out += bytes([9]) + i32(9) + bytes([13, 2])                           # ref, ObjectNullMultiple256(2)
    out += bytes([1]) + i32(-10) + i32(-8) + bytes([10, 10, 10])          # ClassWithId, 3 nulls
    out += bytes([15]) + i32(9) + i32(3) + bytes([8]) + i32(1) + i32(2) + i32(3)
    out += bytes([11])                                                    # MessageEnd
    return bytes(out)


class TestNrbf(unittest.TestCase):
    def test_roundtrip_and_edit(self):
        audio = make_wav_bytes()
        frames = [0, (1 << 3) | (1 << 17), 0, 1 << 128]
        raw = make_cshw(list(signal_from_frames(frames)), audio, 30.0)
        doc = nrbf.Document.parse(raw)
        self.assertEqual(doc.to_bytes(), raw)  # byte-exact
        show = ShowFile(doc)
        self.assertEqual(show.frames, frames)
        self.assertEqual(show.audio_wav, audio)
        self.assertEqual(show.framerate, 30.0)
        info = show.info()
        self.assertEqual(info.showtape_name, "Test Show ✨")
        self.assertEqual(info.library, LIB)
        new = [1 << 5, 0, (1 << 1) | (1 << 160)]
        show.frames = new
        again = ShowFile(nrbf.Document.parse(show.to_bytes()))
        self.assertEqual(again.frames, new)
        self.assertEqual(again.audio_wav, audio)

    def test_signal_helpers(self):
        self.assertEqual(frames_from_signal([7, 0, 1, 2, 0, 0, 5]), ([0b110, 0, 1 << 5], 1))
        self.assertEqual(list(signal_from_frames([0b110, 0, 1 << 5])), [0, 1, 2, 0, 0, 5])


# ---------------------------------------------------------------------------
# firmware model
# ---------------------------------------------------------------------------

class TestFirmware(unittest.TestCase):
    def test_r12_basic(self):
        cs = Cyberstar("r12")
        cs.feed_bytes(b"\x31\x40\x45\x4f")       # board 1 on: A0, A5, B7
        self.assertEqual(cs.out[0], 0x8021)
        cs.feed_bytes(b"\x30\x45")               # board 1 off: A5
        self.assertEqual(cs.out[0], 0x8001)
        cs.feed_bytes(b"\x3f\x4e")               # board 8 on: B6
        self.assertEqual(cs.out[7], 0x4000)
        cs.feed_bytes(b"\x31\x55")               # 0x50-0x5F ignored in R12
        self.assertEqual(cs.out[0], 0x8001)
        cs.feed_bytes(b"\x31\xc6")               # bit 7 ignored -> 0x46
        self.assertEqual(cs.out[0], 0x8041)

    def test_tied_outputs(self):
        cs = Cyberstar("r12")
        cs.feed_bytes(b"\x35\x4d")
        self.assertEqual((cs.out[0], cs.out[2], cs.out[3]), (0x0100, 0x2000, 0x2000))
        cs.feed_bytes(b"\x30\x48")
        self.assertEqual((cs.out[0], cs.out[2], cs.out[3]), (0, 0, 0))

    def test_cnr_tables(self):
        cs = Cyberstar("cnr")
        cs.feed_bytes(b"\x3d\x40")                # table 1 entry 0: A=57 B=0B
        self.assertEqual(cs.out[6], 0x0B57)
        cs.feed_bytes(b"\x3f\x51")                # table 2 entry 17 = past the end -> FF FF
        self.assertEqual(cs.out[7], 0xFFFF)
        cs.feed_bytes(b"\x3e\x50")                # entry 16 = LF7C0 (01) + FF
        self.assertEqual(cs.out[7], 0x00FE)
        cs16 = Cyberstar("cnr", rom="1.6")
        cs16.feed_bytes(b"\x3f\x50")
        self.assertEqual(cs16.out[7], 0xFF00)

    def test_movement_gate_and_commands(self):
        cs = Cyberstar("r12", movement_enabled=False)
        cs.feed_bytes(b"\x31\x40")
        self.assertEqual(cs.out[0], 0)            # ignored, MOVEENA == 0
        cs.feed_bytes(b"$ %  S")                  # spaces don't reset the escape count
        self.assertTrue(cs.moveena)
        self.assertEqual(cs.out[4], 0x0100)       # $$S turns on Helen B0
        cs.feed_bytes(b"\x31\x40")
        self.assertEqual(cs.out[0], 1)
        cs.feed_bytes(b"$$E")
        self.assertFalse(cs.moveena)
        self.assertEqual(sum(cs.out), 0)

    def test_text(self):
        cs = Cyberstar("r12")
        cs.feed_bytes(b"$$1HELLO$")
        cs.feed_bytes(b"$$2ABCDEFGHIJKLMNOP$")    # 16 chars: firmware keeps 14
        lcd = [e.data for e in cs.events if e.kind == "lcd"]
        self.assertEqual(lcd[0], {"line": 1, "text": "HELLO".ljust(14)})
        self.assertEqual(lcd[1], {"line": 2, "text": "ABCDEFGHIJKLMN"})
        self.assertTrue(cs.moveena)
        # 'O' was eaten by the text reader, but 'P' is a live channel byte
        self.assertEqual(cs.chan, ord("P"))

    def test_sanitize_text(self):
        self.assertEqual(sanitize_text("50% $OFF"), b"50   OFF")
        self.assertEqual(len(sanitize_text("X" * 20)), 14)


# ---------------------------------------------------------------------------
# modem + encoder round trips
# ---------------------------------------------------------------------------

def random_frames(n, seed, boards=8, max_changes=3, allow_tied=True):
    rnd = random.Random(seed)
    cur = 0
    frames = []
    for _ in range(n):
        for _ in range(rnd.randint(0, max_changes)):
            b = rnd.randrange(boards)
            bit = rnd.randrange(16)
            if (b, bit) == (4, 8):
                continue  # Helen dimmer belongs to the firmware
            if not allow_tied and (b, bit) in ((0, 8), (2, 13), (3, 13)):
                continue
            cur ^= 1 << (b * 16 + bit + 1)
        frames.append(cur)
    return frames


def encode(frames, mode="r12", fps=60.0):
    enc = Encoder(mode)
    sched = modem.Schedule()
    expected = []
    for f, m in enumerate(frames):
        data = enc.frame_bytes(m)
        if data:
            sched.at(f / fps).send(data)
        expected.append(enc.sim.frame_mask())
    sched.at(len(frames) / fps)
    return modem.schedule_to_bits(sched), expected, enc


def decode_frames(x, sr, n, mode="r12", fps=60.0):
    got = modem.demodulate(x, sr)
    cs = Cyberstar(mode)
    out, i = [], 0
    for f in range(n):
        while i < len(got) and got[i].t < (f + 1) / fps:
            cs.feed(got[i].value)
            i += 1
        out.append(cs.frame_mask())
    return out, got


class TestRoundTrip(unittest.TestCase):
    def test_r12_exact(self):
        frames = random_frames(600, 1, allow_tied=False)
        bits, expected, enc = encode(frames)
        self.assertEqual(expected, frames)
        self.assertLessEqual(bits.max_late_cells, 4)  # only the lead-in idle at t=0
        x = np.concatenate(list(modem.render_biphase(bits.bits, 48000)))
        out, _ = decode_frames(x, 48000, len(frames))
        self.assertEqual(out, frames)

    def test_tied_normalised(self):
        frames = [1 << (2 * 16 + 13 + 1), 0, 1 << (0 * 16 + 8 + 1)]
        _, expected, enc = encode(frames)
        tied = (1 << 9) | (1 << (2 * 16 + 14)) | (1 << (3 * 16 + 14))
        self.assertEqual(expected, [tied, 0, tied])
        self.assertEqual(enc.stats.tied_conflicts, 2)

    def test_rough_channel(self):
        """44.1 kHz (non-integer cell), inverted, gain, noise, 0.7% speed error."""
        frames = random_frames(400, 2)
        bits, expected, _ = encode(frames)
        sr = 44100
        x = np.concatenate(list(modem.render_biphase(bits.bits, sr, amplitude=0.6)))
        n = int(len(x) * 1.007)
        x = np.interp(np.arange(n) / 1.007, np.arange(len(x)), x)
        rng = np.random.default_rng(3)
        x = -0.4 * x + rng.normal(0, 0.03, len(x))
        got = modem.demodulate(x.astype(np.float32), sr)
        ref = [b for t, b in bits.byte_times]
        self.assertEqual([g.value for g in got], ref)

    def test_cnr(self):
        # targets drawn from what CNR can express, for boards 7/8
        rnd = random.Random(4)
        cs = Cyberstar("cnr")
        frames = []
        for _ in range(300):
            for _ in range(rnd.randint(0, 2)):
                cs.feed(rnd.choice([0x3C, 0x3D, 0x3E, 0x3F]))
                cs.feed(rnd.randrange(0x40, 0x60))
            frames.append(cs.frame_mask())
        bits, expected, enc = encode(frames, "cnr")
        self.assertEqual(enc.stats.unreachable_bits, 0)
        self.assertEqual(expected, frames)
        x = np.concatenate(list(modem.render_biphase(bits.bits, 48000)))
        out, _ = decode_frames(x, 48000, len(frames), "cnr")
        self.assertEqual(out[-1], frames[-1])

    def test_overflow_queues(self):
        # one frame needing way more than 8 bytes: data queues up, nothing lost
        frames = [0, sum(1 << (b * 16 + i + 1) for b in range(4) for i in range(8)), 0, 0, 0, 0]
        frames += [frames[1]] * 10
        bits, expected, _ = encode(frames)
        self.assertGreater(bits.max_late_cells, 0)
        x = np.concatenate(list(modem.render_biphase(bits.bits, 48000)))
        out, _ = decode_frames(x, 48000, len(frames))
        self.assertEqual(out[-1], frames[-1])


class TestFiles(unittest.TestCase):
    def test_full_pipeline(self):
        frames = random_frames(240, 5)  # 4 s
        audio = make_wav_bytes(seconds=4.0, sr=48000)
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            (d / "show.cshw").write_bytes(make_cshw(list(signal_from_frames(frames)), audio))
            show = ShowFile.load(d / "show.cshw")
            opt = EncodeOptions(title1="HOLA", title2="MUNDO")
            res = show_to_signal_wav(show, d / "out", opt, layout="inline", with_audio=True)
            self.assertEqual(res.stats.unreachable_bits, 0)
            wav = read_wav(d / "out.wav")
            self.assertEqual(wav.sample_rate, 48000)
            pre = opt.start_len
            dec = decode_signal_wav(d / "out.wav", offset=pre, n_frames=len(frames))
            self.assertEqual(dec.channel, 0)
            self.assertFalse(dec.movement_start_enabled)  # $$S is in the file
            helen = 1 << (4 * 16 + 8 + 1)
            tied = (1 << 9) | (1 << (2 * 16 + 14)) | (1 << (3 * 16 + 14))

            def norm(m):
                return (m | tied) if m & tied else m

            self.assertEqual(dec.frames, [norm(m) | helen for m in frames])
            lcd = [e.data["text"].strip() for e in dec.events if e.kind == "lcd"]
            self.assertEqual(lcd, ["HOLA", "MUNDO", "INTERMEDIO"])
            # and into a .cshw
            show.frames = dec.frames
            show.save(d / "back.cshw")
            self.assertEqual(ShowFile.load(d / "back.cshw").frames, dec.frames)

    def test_separate_files(self):
        frames = random_frames(120, 6)
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            (d / "s.cshw").write_bytes(make_cshw(list(signal_from_frames(frames)), make_wav_bytes()))
            res = show_to_signal_wav(ShowFile.load(d / "s.cshw"), d / "s", EncodeOptions(), layout="separate")
            names = sorted(p.name for p in res.files)
            self.assertEqual(names, ["s-end.wav", "s-start.wav", "s.wav"])
            dec = decode_signal_wav(d / "s.wav", n_frames=len(frames))
            self.assertTrue(dec.movement_start_enabled)
            start = decode_signal_wav(d / "s-start.wav")
            cmds = [e.data["cmd"] for e in start.events if e.kind == "command"]
            self.assertEqual(cmds, ["A", "S", "1", "2"])


if __name__ == "__main__":
    unittest.main()


# ---------------------------------------------------------------------------
# 3-Stage
# ---------------------------------------------------------------------------

from cecsignal import threestage as ts  # noqa: E402
from cecsignal.threestage import ThreeStage, ThreeStageEncoder  # noqa: E402


class TestThreeStage(unittest.TestCase):
    def test_output_index(self):
        # checked against the EPROM's diagnostics menu
        self.assertEqual(ts.output_index(1, ord("O")), 0x10)   # Chuck mouth
        self.assertEqual(ts.output_index(2, ord("R")), 0x2D)   # Pasqually mouth
        self.assertEqual(ts.output_index(6, ord("M")), 0xB2)   # Helen mouth
        self.assertEqual(ts.output_index(1, ord("\\")), 0x03)  # Pasqually spot (PDF typo '/')
        self.assertEqual(ts.BY_BIT[1].name, "Mouth")
        self.assertEqual(ts.BY_BIT[150 + 35].name, "Mouth")    # Helen, bottom drawer

    def test_parser_and_commands(self):
        s = ThreeStage(movement_enabled=False)
        s.feed_bytes(b"\x31O")
        self.assertEqual(s.frame_mask(), 0)                     # movement off
        s.feed_bytes(b"$$S")
        s.feed_bytes(b"\x31O")
        self.assertEqual(s.frame_mask(), 0)                     # still in the tape check
        s.feed_bytes(b"$$A900")
        self.assertTrue(s.moveena)
        s.feed_bytes(b"\x31O\x3bM")                             # Chuck mouth, Helen mouth
        self.assertEqual(s.frame_mask(), (1 << 1) | (1 << 185))
        s.feed_bytes(b"\x30O")
        self.assertEqual(s.frame_mask(), 1 << 185)
        s.feed_bytes(b"$$E")
        self.assertEqual((s.frame_mask(), s.moveena), (0, False))
        s.feed_bytes(b"$$M")                                    # 3-Stage: M = movement ON
        self.assertTrue(s.moveena)

    def test_text_turns_movement_on(self):
        s = ThreeStage(movement_enabled=False)
        s.feed_bytes(b"$$1ABCDEFGHIJKLMNOPQR$")
        lcd = [e.data["text"] for e in s.events if e.kind == "lcd"]
        self.assertEqual(lcd, ["ABCDEFGHIJKLMNOP"])             # 16 chars, Q eaten
        self.assertTrue(s.moveena)

    def test_curtains(self):
        s = ThreeStage(curtains="pulse")
        s.feed(0x31, 1.0)
        s.feed(ord("T"), 1.0)                                    # CS close
        self.assertTrue(s.frame_mask(1.1) >> 92 & 1)
        self.assertFalse(s.frame_mask(1.0 + ts.CURTAIN_SECS + 0.01) >> 92 & 1)
        s.feed(0x30, 2.0)
        s.feed(ord("T"), 2.0)                                    # off: ignored
        lat = ThreeStage(curtains="latch")
        lat.feed_bytes(b"\x31T")
        self.assertTrue(lat.frame_mask(99.0) >> 92 & 1)
        lat.feed_bytes(b"\x31U")                                 # CS open releases CS close
        m = lat.frame_mask(99.0)
        self.assertEqual((m >> 92 & 1, m >> 91 & 1), (0, 1))

    def test_roundtrip(self):
        rnd = random.Random(11)
        plain = [o.bit for o in ts.OUTPUTS if o.x not in ts.CURTAIN_X]
        cur, frames = 0, []
        for _ in range(600):
            for _ in range(rnd.randint(0, 3)):
                cur ^= 1 << rnd.choice(plain)
            frames.append(cur)
        enc = ThreeStageEncoder()
        sched = modem.Schedule()
        for f, m in enumerate(frames):
            data = enc.frame_bytes(m, f / 60)
            if data:
                sched.at(f / 60).send(data)
        sched.at(len(frames) / 60)
        self.assertEqual(enc.stats.unreachable_bits, 0)
        bits = modem.schedule_to_bits(sched)
        x = np.concatenate(list(modem.render_biphase(bits.bits, 48000)))
        got = modem.demodulate(x, 48000)
        sim, out, i = ThreeStage(), [], 0
        for f in range(len(frames)):
            while i < len(got) and got[i].t < (f + 1) / 60:
                sim.feed(got[i].value, got[i].t)
                i += 1
            out.append(sim.frame_mask((f + 1) / 60))
        self.assertEqual(out, frames)

    def test_full_pipeline(self):
        rnd = random.Random(12)
        plain = [o.bit for o in ts.OUTPUTS if o.x not in ts.CURTAIN_X]
        cur, frames = 0, []
        for f in range(240):
            if f % 7 == 0:
                cur ^= 1 << rnd.choice(plain)
            frames.append(cur | ((1 << 92) if 60 <= f < 200 else 0))  # CS close held
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            (d / "s.rshw").write_bytes(make_cshw(list(signal_from_frames(frames)), make_wav_bytes(4.0, 48000)))
            opt = EncodeOptions(system="3stage", title1="3 STAGE", title2="CUSTOM SHOW OK!!")
            res = show_to_signal_wav(ShowFile.load(d / "s.rshw"), d / "o", opt, layout="inline", with_audio=True)
            self.assertEqual(res.stats.unreachable_bits, 0)
            dec = decode_signal_wav(d / "o.wav", system="3stage", offset=opt.start_len, n_frames=len(frames))
            cmds = [e.data["cmd"] for e in dec.events if e.kind == "command"]
            self.assertEqual(cmds, ["S", "A", "1", "2", "1", "E"])
            lcd = [e.data["text"].strip() for e in dec.events if e.kind == "lcd"]
            self.assertEqual(lcd, ["3 STAGE", "CUSTOM SHOW OK!!", "INTERMEDIO"])
            # latch view: CS close turns on at frame 60 and stays (no open pulse)
            want = [m & ~(1 << 92) | ((1 << 92) if f >= 60 else 0) for f, m in enumerate(frames)]
            self.assertEqual(dec.frames, want)


class TestLastByte(unittest.TestCase):
    def test_byte_at_the_very_end_survives(self):
        # the last stop bit needs an edge after it, or the final byte is lost
        bits = modem.schedule_to_bits(modem.Schedule().send(b"\x31O"))
        x = np.concatenate(list(modem.render_biphase(bits.bits, 48000)))
        self.assertEqual([b.value for b in modem.demodulate(x, 48000)], [0x31, ord("O")])
