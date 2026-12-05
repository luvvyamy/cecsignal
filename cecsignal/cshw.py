"""
.cshw / .rshw showtape files (RR Engine `rshwFormat` / legacy `rshwFile`).

signalData layout (as the RR Engine writes it): a flat int32 list where every
`0` starts a new frame and the numbers after it are the 1-based bit numbers
that are ON during that frame:

    0, 3, 17,   0,   0, 3,  ...
    ^frame 0    ^f1  ^frame 2

We turn that into one Python int per frame, used as a bitmask
(bit n set <=> signal number n is on).
"""

from __future__ import annotations

from array import array
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from . import nrbf
from .nrbf import (ArraySinglePrimitive, ClassRecord, MemberReference, ObjectNull,
                   PT, Primitive)

DEFAULT_FPS = 60.0


class CshwError(Exception):
    pass


def frames_from_signal(signal) -> tuple[list[int], int]:
    """signalData -> (frames, junk) where junk counts values that were ignored
    (anything before the first 0, and negative numbers)."""
    sig = np.asarray(signal, dtype=np.int64)
    zeros = np.flatnonzero(sig == 0)
    if len(zeros) == 0:
        return [], int(len(sig))
    junk = int(zeros[0])
    frames: list[int] = []
    bounds = list(zeros) + [len(sig)]
    for a, b in zip(bounds[:-1], bounds[1:]):
        mask = 0
        for v in sig[a + 1:b].tolist():
            if v > 0:
                mask |= 1 << v
            else:
                junk += 1
        frames.append(mask)
    return frames, junk


def signal_from_frames(frames) -> array:
    out = array("i")
    for mask in frames:
        out.append(0)
        n = 0
        m = mask >> 1  # bit 0 is never used (0 is the frame marker)
        while m:
            n += 1
            if m & 1:
                out.append(n)
            m >>= 1
    return out


@dataclass
class ShowInfo:
    class_name: str
    library: str | None
    showtape_name: str | None
    stage_type: int | None
    sub_type: int | None
    framerate: float
    framerate_from_file: bool
    frames: int
    audio_bytes: int


class ShowFile:
    """A parsed showtape. Edit `frames` / `audio_wav`, then `save()`."""

    def __init__(self, doc: nrbf.Document):
        self.doc = doc
        root = doc.root()
        if not isinstance(root, ClassRecord):
            raise CshwError("root object is not a class")
        if not (root.has("signalData") and root.has("audioData")):
            raise CshwError(f"root class {root.name!r} has no signalData/audioData - not a showtape?")
        self.root = root

    # -- io -------------------------------------------------------------------
    @classmethod
    def load(cls, path) -> "ShowFile":
        data = Path(path).read_bytes()
        if not data:
            raise CshwError(f"{path}: empty file")
        try:
            return cls(nrbf.Document.parse(data))
        except nrbf.NrbfError as e:
            raise CshwError(f"{path}: {e}") from e

    def to_bytes(self) -> bytes:
        return self.doc.to_bytes()

    def save(self, path) -> None:
        Path(path).write_bytes(self.to_bytes())

    # -- helpers --------------------------------------------------------------
    def _array(self, member: str) -> ArraySinglePrimitive | None:
        v = self.doc.resolve(self.root.get(member))
        if isinstance(v, ObjectNull) or v is None:
            return None
        if not isinstance(v, ArraySinglePrimitive):
            raise CshwError(f"{member} is a {type(v).__name__}, expected a primitive array")
        return v

    def _set_array(self, member: str, ptype: int, values) -> None:
        arr = self._array(member)
        if arr is not None:
            if arr.ptype != ptype:
                raise CshwError(f"{member} has element type {arr.ptype}, expected {ptype}")
            arr.values = values
            return
        oid = self.doc.next_object_id()
        self.doc.add_top_level(ArraySinglePrimitive(oid, ptype, values))
        self.root.set(member, MemberReference(oid))

    def _metadata(self) -> ClassRecord | None:
        if not self.root.has("MetaData"):
            return None
        md = self.doc.resolve(self.root.get("MetaData"))
        return md if isinstance(md, ClassRecord) else None

    @staticmethod
    def _field(rec: ClassRecord | None, name: str):
        if rec is None or not rec.has(name):
            return None
        v = rec.get(name)
        if isinstance(v, Primitive):
            return v.value
        if isinstance(v, nrbf.BinaryObjectString):
            return v.value
        return None

    # -- public api -----------------------------------------------------------
    @property
    def framerate(self) -> float:
        fr = self._field(self._metadata(), "framerate")
        if isinstance(fr, (int, float)) and 1.0 <= fr <= 1000.0:
            return float(fr)
        return DEFAULT_FPS

    @property
    def signal_data(self) -> array:
        arr = self._array("signalData")
        if arr is None:
            return array("i")
        return arr.values if isinstance(arr.values, array) else array("i", arr.values)

    @signal_data.setter
    def signal_data(self, values) -> None:
        self._set_array("signalData", PT.Int32, array("i", values))

    @property
    def frames(self) -> list[int]:
        return frames_from_signal(self.signal_data)[0]

    @frames.setter
    def frames(self, frames) -> None:
        self.signal_data = signal_from_frames(frames)

    @property
    def audio_wav(self) -> bytes:
        arr = self._array("audioData")
        return bytes(arr.values) if arr is not None else b""

    @audio_wav.setter
    def audio_wav(self, data: bytes) -> None:
        self._set_array("audioData", PT.Byte, bytes(data))

    def info(self) -> ShowInfo:
        md = self._metadata()
        libs = self.doc.libraries()
        fr_raw = self._field(md, "framerate")
        return ShowInfo(
            class_name=self.root.name,
            library=libs.get(self.root.library_id) if self.root.library_id is not None else None,
            showtape_name=self._field(md, "showtapeName"),
            stage_type=self._field(md, "stageType"),
            sub_type=self._field(md, "subType"),
            framerate=self.framerate,
            framerate_from_file=isinstance(fr_raw, (int, float)) and 1.0 <= fr_raw <= 1000.0,
            frames=len(self.frames),
            audio_bytes=len(self.audio_wav),
        )
