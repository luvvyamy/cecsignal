"""
Driver boards and their output names.

Each driver board is one 6821 PIA. Signal bit n of a board (0..15) is
PIA port A bit n for n < 8, and port B bit (n-8) for n >= 8. That's exactly how
Cyberstar 1.7 maps the channel byte 0x40+n (see L88FB..L8954 in
cyberstar17.asm), so "bit n" here is a physical output, not an abstract track.

In the .cshw signal data, board b (0-based) bit n is signal number b*16 + n + 1.

Names come from CECSignalTools' CardsEnums.cs. Where the firmware tells us
something about an output, there's a note.
"""

from __future__ import annotations

BOARD_NAMES = [
    "ChuckE",        # board 1  (sync board byte 0x30/0x31, PIA @ 0x1080)
    "Jasper",        # board 2  (0x32/0x33, 0x1084)
    "Pasqually",     # board 3  (0x34/0x35, 0x1088)
    "Munch",         # board 4  (0x36/0x37, 0x108C)
    "Helen",         # board 5  (0x38/0x39, 0x1090)
    "AVController",  # board 6  (0x3A/0x3B, 0x1094)
    "Lights1",       # board 7  (0x3C/0x3D, 0x1098) - CNR table 1 in CNR mode
    "Lights2",       # board 8  (0x3E/0x3F, 0x109C) - CNR table 2 in CNR mode
    "Board9",        # board 9  (0x10A0) - the sync protocol can't reach it
    "Board10",       # board 10 (0x10A4) - the sync protocol can't reach it
]

SYNC_BOARDS = 8          # boards the sync data can address (board bytes 0x30-0x3F)
BITS_PER_BOARD = 16

_U = None
BIT_NAMES: list[list[str | None]] = [
    # ChuckE
    ["Mouth", "HeadL", "HeadR", "HeadUp", "EyesR", "Eyelids", "Hand", "EyesL",
     "FlowerMouth", "Wink", _U, _U, _U, _U, _U, _U],
    # Jasper
    ["Mouth", "HeadL", "HeadR", "HeadUp", "EyesR", "Eyelids", "Hand", "EyesL",
     "CurtainOpenOne", "CurtainCloseOne", "CurtainOpenCEC", "CurtainCloseCEC",
     "CurtainOpenMunch", "CurtainCloseMunch", _U, _U],
    # Pasqually
    ["Mouth", "HeadL", "HeadR", "LeftArm", "EyesR", "Eyelids", "RightArm", "EyesL",
     "FlowerSpot", "Cmd$$N", "Cmd$$Q", _U, _U, "FlowerMouth", _U, _U],
    # Munch
    ["Mouth", "HeadL", "HeadR", "LeftArm", "EyesR", "Eyelids", "RightArm", "EyesL",
     "TurntableMech", "TurntableLive", "Fog", _U, _U, "FlowerMouth", _U, _U],
    # Helen
    ["Mouth", "HeadL", "HeadR", "HeadUp", "EyesR", "Eyelids", "Hand", "EyesL",
     "Dimmer", "USAFlagJ", "ConfederateFlag", "StateFlag", "CECFlag", "ItalianFlag", _U, _U],
    # AVController
    ["AudSelect1", "AudSelect2", _U, _U, _U, _U, _U, "VidSelect1",
     "VidSelect2", _U, _U, _U, _U, _U, _U, _U],
    # Lights1
    ["LiveFlood", "LiveStrobe", "PasquallyDrum", "PasquallySpot", "OrganLegOuter",
     "HelenSpot", "CECStar", "ChuckSpot", "CECFiberSign", "OrganLegMiddle",
     "JasperSpot", "OrganFace2", "MunchSpot", "OrganFace1", "OrganLegInner", _U],
    # Lights2
    ["AmberBackdrop", "RedBackdrop", "BlueBackdrop", "AmberBackdropCEC", "AmberOverhead",
     "RedOverhead", "BlueOverhead", "RedBackdropCEC", "FiberCurtain", "Helicopter",
     "WinkSpot", "CECGobo", "JukeboxTopSpare", "MunchSign", "BlueBackdropCEC", _U],
    [_U] * 16,
    [_U] * 16,
]

# Firmware facts about particular outputs (Cyberstar 1.6/1.7)
NOTES: dict[tuple[int, int], str] = {
    (0, 8): "tied: board-1 channel 0x48 also switches Pasqually b13 + Munch b13 (L8961/L897A)",
    (2, 13): "tied: 0x34/0x35+0x4D also switches ChuckE b8 + Munch b13",
    (3, 13): "tied: 0x36/0x37+0x4D also switches ChuckE b8 + Pasqually b13",
    (2, 9): "set by the $$N command, cleared by $$B/$$J (0x108A bit 1)",
    (2, 10): "set by the $$Q command, cleared by $$B/$$J (0x108A bit 2)",
    (4, 8): "turned on by $$S (LA313) and off by $$E/$$X/$$Z (LA31E)",
    (1, 8): "pulsed 0.5 s by the firmware's 'open curtains' routine (LA32E)",
    (1, 10): "pulsed 0.5 s by the firmware's 'open curtains' routine (LA32E)",
    (1, 12): "pulsed 0.5 s by the firmware's 'open curtains' routine (LA32E)",
}

# The three outputs the firmware always switches together.
TIED_GROUP = ((0, 8), (2, 13), (3, 13))


def signal_number(board: int, bit: int) -> int:
    return board * BITS_PER_BOARD + bit + 1


def board_bit(signal: int) -> tuple[int, int]:
    """1-based signal number -> (board, bit)."""
    if signal < 1:
        raise ValueError("signal numbers start at 1")
    return divmod(signal - 1, BITS_PER_BOARD)


def describe(board: int, bit: int) -> str:
    bname = BOARD_NAMES[board] if board < len(BOARD_NAMES) else f"Board{board + 1}"
    names = BIT_NAMES[board] if board < len(BIT_NAMES) else [None] * 16
    n = names[bit] or f"bit{bit}"
    port = "A" if bit < 8 else "B"
    return f"{bname}.{n} (board {board + 1} PIA {port}{bit & 7})"
