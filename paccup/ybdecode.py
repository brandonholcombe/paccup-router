"""Decoder for the YB Tracking ``AllPositions3`` binary track format.

This is a faithful Python port of the community C decoder
`rahra/decyb <https://github.com/rahra/decyb>`_ (``cli/decyb.c``), which is
itself a transcription of the ``PositionParser`` JS used by the yb.tl viewer.
Porting (rather than shelling out to the C build) keeps ingest single-language
and drops the C toolchain from the container image.

The binary layout, all big-endian:

    header:  u8 flags, u32 base_time
             flags bits -> 1: alt, 2: dtf(+lap if 4), 8: pc
    per boat (repeated until EOF):
             u16 boat_id, u16 n_moments, then n_moments records
    record:  first byte's top bit (0x80) selects the encoding.
             set  -> delta record (deltas vs. previous moment)
             clear-> full record  (absolute values)

Positions are stored as integers and divided by 1e5 to yield degrees, exactly
as the reference decoder does. Moments come out newest-first (as the wire
delivers them); callers that want chronological order should sort by ``at``.
"""
from __future__ import annotations

import struct
from dataclasses import dataclass
from typing import List


@dataclass
class Moment:
    """One position fix for a boat.

    ``lat``/``lon`` are decimal degrees. ``at`` is a Unix epoch second.
    ``dtf`` is the tracker's distance-to-finish counter (raw units, only
    meaningful relatively). ``lap``/``alt``/``pc`` are decoded when the race's
    header flags enable them; ``pc`` (percent/progress) stays experimental,
    matching the C decoder's "unknown" note.
    """

    at: int
    lat: float
    lon: float
    dtf: int = 0
    lap: int = 0
    alt: int = 0
    pc: float = 0.0


@dataclass
class BoatTrack:
    id: int
    moments: List[Moment]


class _Reader:
    """Big-endian cursor over the byte buffer, mirroring decyb.c's read* fns."""

    __slots__ = ("buf", "pos")

    def __init__(self, buf: bytes):
        self.buf = buf
        self.pos = 0

    def peek_u8(self) -> int:
        return self.buf[self.pos]

    def u8(self) -> int:
        v = self.buf[self.pos]
        self.pos += 1
        return v

    def u16(self) -> int:
        v = struct.unpack_from(">H", self.buf, self.pos)[0]
        self.pos += 2
        return v

    def u32(self) -> int:
        v = struct.unpack_from(">I", self.buf, self.pos)[0]
        self.pos += 4
        return v

    def i16(self) -> int:
        v = struct.unpack_from(">h", self.buf, self.pos)[0]
        self.pos += 2
        return v

    def i32(self) -> int:
        v = struct.unpack_from(">i", self.buf, self.pos)[0]
        self.pos += 4
        return v


def decode(buf: bytes) -> List[BoatTrack]:
    """Decode an ``AllPositions3`` payload into per-boat tracks."""
    if len(buf) < 5:
        return []

    r = _Reader(buf)
    flags = r.u8()
    has_alt = bool(flags & 1)
    has_dtf = bool(flags & 2)
    has_lap = bool(flags & 4)
    has_pc = bool(flags & 8)
    base_time = r.u32()

    boats: List[BoatTrack] = []
    n = len(buf)
    while r.pos < n:
        boat_id = r.u16()
        count = r.u16()

        moments: List[Moment] = []
        # Per-boat running reference; the first record is normally a full one,
        # but the reference decoder still zero-initialises this each boat.
        prev = Moment(at=0, lat=0.0, lon=0.0, dtf=0, pc=0.0)
        # We keep lat/lon as raw integers while accumulating deltas, then scale.
        prev_lat_raw = 0
        prev_lon_raw = 0

        for _ in range(count):
            first = r.peek_u8()
            alt = 0
            lap = 0
            pc = 0.0
            if first & 0x80:
                w = r.u16()
                dlat = r.i16()
                dlon = r.i16()
                if has_alt:
                    alt = r.i16()
                dtf = prev.dtf
                if has_dtf:
                    dtf = prev.dtf + r.i16()
                    if has_lap:
                        lap = r.u8()
                if has_pc:
                    pc = r.i16() / 32e3
                w &= 0x7FFF
                lat_raw = prev_lat_raw + dlat
                lon_raw = prev_lon_raw + dlon
                at = prev.at - w
                pc = prev.pc + pc
            else:
                t = r.u32()
                lat_raw = r.i32()
                lon_raw = r.i32()
                if has_alt:
                    alt = r.i16()
                dtf = 0
                if has_dtf:
                    dtf = r.i32()
                    if has_lap:
                        lap = r.u8()
                if has_pc:
                    pc = r.i32() / 21e6
                at = base_time + t

            m = Moment(
                at=at,
                lat=lat_raw / 1e5,
                lon=lon_raw / 1e5,
                dtf=dtf,
                lap=lap,
                alt=alt,
                pc=pc,
            )
            moments.append(m)
            prev = m
            prev_lat_raw = lat_raw
            prev_lon_raw = lon_raw

        boats.append(BoatTrack(id=boat_id, moments=moments))

    return boats


def decode_file(path: str) -> List[BoatTrack]:
    with open(path, "rb") as f:
        return decode(f.read())
