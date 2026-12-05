# cecsignal ✨

Converts **RR Engine showtapes ⇄ Cyberstar sync-data audio**, in Python:

* **Cyberamic** (`.cshw` ⇄ 68HC11 Cyberstar 1.6/1.7): `to-wav` / `to-cshw`
* **3-Stage** (`.rshw` ⇄ 6502 3-Stage Cyberstar "3.9 RAND"): `rshw-to-wav` / `wav-to-rshw`.
  It's a separate mode with its own emulator, so the Cyberamic code is untouched.

A rewrite of [luvvyamy/CECSignalTools](https://github.com/luvvyamy/CECSignalTools). The protocol
rules come from [palazzol/CyberamicControlCenter](https://github.com/palazzol/CyberamicControlCenter),
mostly the **Cyberstar 1.7 disassembly** (`firmware/MC68HC11/Cyberstar1.7/cyberstar17.asm`). Labels
like `[L8896]` below point into that listing.

* No .NET and no `BinaryFormatter`: `.cshw` files are read and written by a byte-exact
  MS-NRBF record parser (`cecsignal/nrbf.py`).
* Decoding runs every byte through an **emulator of the controller's parser** (`cecsignal/firmware.py`),
  so the frames you get are what the PIAs would actually output.
* Encoding plans bytes against the same emulator and checks every frame against it.
* Only dependency: `numpy`.

## Install / run

```
pip install -e .            # gives you the `cecsig` command
# or just
python -m cecsignal --help
```

## Usage

```
# what's in a showtape (frame rate, audio, which outputs it uses + firmware notes)
cecsig info SHOW.cshw

# .cshw -> sync data (like the old `convert-to-signals`)
cecsig to-wav SHOW.cshw                          # SHOW.wav + SHOW-start.wav + SHOW-end.wav
cecsig to-wav SHOW.cshw --layout inline --with-audio    # one file: data left, show audio right
cecsig to-wav SHOW.cshw --title1 "MY SHOW" --title2 "2026" --end-text "INTERMEDIO"

# sync data -> .cshw (like the old `convert-to-rshw`; the template gives audio + metadata)
cecsig to-cshw SIGNAL.wav -t SHOW.cshw -o OUT.cshw
cecsig to-cshw SIGNAL.wav -t SHOW.cshw --audio NEW_AUDIO.wav --events lcd.json

# look inside a capture: LCD text, commands, raw bytes
cecsig decode CAPTURE.wav --bytes

cecsig extract-audio SHOW.cshw

# 3-Stage
cecsig info SHOW.rshw                            # bit names from the 3-Stage map
cecsig rshw-to-wav SHOW.rshw --with-audio        # SHOW.wav + -start + -end
cecsig wav-to-rshw SIGNAL.wav -t SHOW.rshw -o OUT.rshw
cecsig decode CAPTURE.wav --system 3stage
```

Useful flags: `--mode r12|cnr` (`auto` when decoding), `--rom 1.6|1.7`, `--channel auto|left|right`,
`--offset SECONDS`, `--sample-rate`, `--amplitude`, `--drive-dimmer`.

## The protocol, as the firmware does it

**Line code** (faq.txt, docs/transport.txt): 4800 baud async 8N1, LSB first, biphase. The level flips at
the start of every bit cell, and a `0` also flips mid-cell (idle/`1` doesn't). The controller's SCC is set to
1 stop bit (`WR4 = 0x04`), so a byte is 10 cells and a 60 fps frame (80 cells) fits **8 bytes**.

**Parser** (`[L8896]`, runs on every byte):

| byte (bit 7 ignored) | what happens |
|---|---|
| `$` or `%` | escape count + 1 |
| space, anything `< 0x30` | ignored (doesn't reset the escape count) |
| any `≥ 0x30` after ≥ 2 escapes | becomes **the command** (`SYNCCMD`) |
| — when movement is off (`MOVEENA = 0`) | everything below is **dropped** |
| `0x30–0x3F` | board byte, only stored: bits 1–3 = board 1–8, bit 0 = on/off |
| `0x40–0x5F` | channel byte: carries out (stored board, this channel) |
| `≥ 0x60` | ignored |

**Carrying out a pair** (`[L88E5]`):

1. **CNR mode** + board byte `0x3C–0x3F`: the channel indexes a ROM table of (port A mask, port B mask)
   (`LF780` for board 7, `LF7A0` for board 8), so one code can switch several lights.
   Channels `0x50–0x5F` read past the tables into `LF7C0` and the `0xFF` gap. On 1.7, board 8 with
   `0x51–0x5F` switches all 16 lights.
2. `0x3048 / 0x344D / 0x364D` (off) and `0x3148 / 0x354D / 0x374D` (on) switch **ChuckE b8, Pasqually b13 and
   Munch b13 together** (`[L8961]/[L897A]`).
3. Channel `≥ 0x50`: ignored.
4. Otherwise: PIA of board N, port A for `0x40–0x47`, port B for `0x48–0x4F`, bit = channel & 7.

**Commands** (`[L844D]`) that matter here: `S` turns movement on and Helen b8 on. `E`/`X` turn movement off and
reset **all** boards. `M` turns movement off and clears board 8. `N`/`Q` set Pasqually b9/b10, which
`B`/`J` clear. `F G H I` drive the A/V latch. `1`/`T` and `2` read **up to 14** raw bytes of LCD text,
ending at `$`, with movement off while they read (`[L8D42]`, `[LA326]`). In 1.7, `A K O P` are a no-op
stub (`[L9D18]`).

## Misconceptions in CECSignalTools that this fixes

1. **Tied outputs.** ChuckE.FlowerMouth (b8), Pasqually.FlowerMouth (b13) and Munch.FlowerMouth (b13) are one
   output as far as sync data is concerned. Switching any of them switches all three. The decoder reports all three,
   and the encoder sends them as one (on if any is on) and warns when the show wants them different.
2. **R12 vs CNR.** Cyberstar has two protocol modes, and in CNR mode the light boards (7/8) go through the
   multi-light tables. The 1.7 init setup ('D' at boot) puts the controller in **CNR** (`LF7C0 = 0x01`; 1.6 used R12).
   CECSignalTools only knew R12. Encoding defaults to R12 (every light reachable) and reminds you to set the
   controller to it. `--mode cnr` encodes with the tables. Decoding auto-detects CNR from codes that only
   mean something in CNR.
3. **Movement gating.** Board and channel bytes are dropped unless a show is running (`$$S` … `$$E`).
   `$$E`/`$$X` reset every board. The old reader turned every byte into a movement.
4. **Escapes.** `%` is an escape just like `$`, and spaces in between don't break `$ $S`. A command is
   **one** character.
5. **`$$A900` isn't a command with a 3-char argument.** `A` is the tape-type command (a stub on 1.7). On 1.6,
   `900` were 3 code bytes read separately. On 1.7 they're just board bytes, dropped because movement is off.
6. **`$$M` isn't "display message".** It turns movement off and resets board 8 / the random motions. The text
   commands are `1`/`T` (line 1) and `2` (line 2).
7. **LCD text is 14 characters.** `IVY-ISI-2025-MAR` (16) showed as `IVY-ISI-2025-M`. The 15th byte is
   swallowed and the 16th goes to the movement parser. Text is now cleaned up (no `$`/`%`) and cut to 14 chars,
   with a warning.
8. **Firmware-owned outputs.** Helen b8 ("Dimmer") is switched by `$$S`/`$$E`, and Pasqually b9/b10 (named
   `Unused9/10` in the old enums) by `$$N`/`$$Q`. The encoder leaves the dimmer to the firmware unless you pass
   `--drive-dimmer`.
9. **Boards 9/10 can't be reached**: board bytes only cover 1–8. The old writer turned signals > 128 into
   junk (card 8 → byte `0x41`, a *channel* byte). Now they're skipped with a warning.

…and these plain bugs:

* Bit 15 of every board was sent to the wrong place. The writer computed the card as `bit / 16` on 1-based numbers,
  so b15 became byte `0x3F` ("board 8 on") instead of a channel.
* `1 / 60` is integer division in C# (`= 0`), and frame time built up float drift. Frames are now
  `floor`-exact: frame f is the state after every byte received before `(f+1)/fps`.
* The writer dropped the last frame, and the reader dropped every frame after the last change.
* The reader assumed 48 kHz timestamps, 16-bit stereo and the left channel, didn't check stop bits, and lost
  sync for good after one glitch. The new demodulator uses a hysteresis comparator (like the transport
  board's window comparator), sub-sample edge timing and clock-drift tracking. It resyncs after errors and drops
  framing-error bytes like the firmware does (`[L8869]`). It handles any sample rate, PCM 8/16/24/32 or float,
  any channel (or auto), inverted polarity and ±10 % speed.
* The writer sent board bytes in random `HashSet` order (lots of extra board bytes) and used 2 stop bits.
  It now groups by board, skips board bytes the controller already has, uses 1 stop bit, and queues
  overflow like a UART FIFO.
* `.cshw` writing spliced the old file's bytes up to the first `"RIFF"`. Now the NRBF record graph is edited
  directly: class/assembly names, metadata and anything else in the file stay as they were, byte-for-byte.

## 3-Stage mode

From the PDF "CEC 3 Stage Cyberstar ASCII values" and a disassembly of the EPROM `3-stage_3.9_RAND_27C256.BIN`
(65C02, "(c) 2005 db"). Addresses like `[$C60B]` point into it. Everything lives in `cecsignal/threestage.py`.

**Same as Cyberamic:** line code, 8 bytes per frame, and the parser `[$C2A8]`. That covers `$`/`%` escapes,
a command after ≥ 2 escapes, movement gating, board byte `0x30–0x3F`, and channel byte `0x40–0x5F`.

**Different:**

* **32 outputs per header.** The pair `(board, chan)` lands on output `X = ((board-0x30) & 0xFE)·16 + (0x5F - chan)`
  `[$C60B]`. Headers 1–4 are the top drawer (RR bits `TD 1–96`) and 5–8 the bottom (`BD` = 150 + bit). The refresher
  `[$C2FA]` drives both drawers from one 128-entry table. The map was checked against the EPROM's diagnostics menu
  names (Chuck mouth = `X 10`, Helen mouth = `X B2`, …).
* **No tied outputs, no R12/CNR, no light tables.** Every output is one board/channel pair.
* **Curtains** (header 1 `R`–`W`) are pulses. "On" starts a 30-tick timer (120 ticks/s, so **0.25 s**), and "off" is
  ignored `[$C62E]`. The `.rshw` holds them as levels (CS Close is on for an hour in the April 2014 show), so
  the encoder sends one pulse on each **rising edge**. When decoding, `--curtains latch` (default) keeps a curtain bit on
  until the opposite curtain is pulsed, like the `.rshw` does. `--curtains pulse` shows the real 0.25 s.
* **Commands are different.** `M`, `X` and `V` turn movement **on**, and `E`/`Z` turn it off. All of them clear every output.
  `A` is not a command on its own. `$$S` runs a tape check `[$E1A1]`: it waits up to 30 s for `$$A` (or `$$K`)
  plus 3 code bytes. A code starting with `9` always passes, and anything else only prints "Invalid tape #". So the
  start is `$$S`, then `$$A`, then `900`. On 1.7 Cyberamic, `$$A900` is sent before `$$S`.
* **LCD text is 16 characters**, and when it's done the firmware turns **movement on** whatever it was before
  `[$D02B]`. So the end sequence is text first, then `$$E`. A Cyberamic-style `$$E $$M` would leave a 3-Stage moving.

**Notes on the map:**

* The PDF's Pasqually Spot channel `/` is a typo. `/` (0x2F) is below 0x30 and gets ignored. It's `\`, which is
  diagnostics entry `X 03`, between Munch and PizzaCam spot.
* Not in the PDF but used by the real April 2014 show. These are placed by each header's linear wiring
  (`bit = channel index + 17` on header 2, etc.):
  * `TD 40` = header 2 `H`, Props Dual Pressure (diagnostics `X 37`)
  * `TD 36`/`TD 37` = header 2 `L`/`K` (no name)
  * `TD 48` = header 3 `P`, PizzaCam Hands (diagnostics `X 4F`)
* With those, every bit the April 2014 `.rshw` uses has a header/channel.

**Real-show check (April 2014, 2 h 34 min):** encode → WAV → decode gives back all 370,768 movement and light
changes. 2.3 % arrive one frame (16.7 ms) late because the line only fits 8 bytes per frame, and 4 one-frame
light blips are merged away. It takes about 30 s each way.

## Things this does NOT model

* The random-motion engine (it starts after 12 s without sync data, if enabled in NVRAM) and the board-8 bits
  that `L9C51` sets from the random-enable config.
* 3-Stage: the tape-code check itself (only "9xx passes" is modelled), and what `B`/`D`/`R`/`L`/`W`
  do on the panel/VCR side. They are reported as events.
* What `B`/`J`/`W`/`Z` do beyond the outputs listed above (it depends on the front panel). They are reported as
  events.
* How long the main loop takes to notice a command (assumed instant). To be safe, the encoder leaves 50 ms
  between `$$1`/`$$2` and the text.

## Tests

```
python -m unittest discover -s tests -v
```

They cover NRBF round trips on a hand-built `rshwFormat` stream (inline structs, `ClassWithId`, null runs,
`BinaryArray`), the parser rules above, exact R12 and CNR round trips, a rough channel
(44.1 kHz, inverted, noisy, 0.7 % fast), overflow, and the full file pipeline. They were also checked against a
port of the old C# writer and reader: the old writer's output decodes here, and this writer's output decodes
with the old reader.
