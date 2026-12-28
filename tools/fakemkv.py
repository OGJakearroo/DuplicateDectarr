"""Write small but valid Matroska files that MediaInfo can read.

The fixtures need videos with real metadata (resolution, codec, HDR, track
counts, runtime) and realistic sizes (hundreds of MB to tens of GB) without
using real disk space. Each file is a valid Matroska header followed by an EBML
Void element that covers the rest of the file. The file is marked sparse on
NTFS, so the padding is not allocated on disk.
"""
from __future__ import annotations

import ctypes
import random
import struct
import sys
from dataclasses import dataclass, field

CODEC_IDS = {
    "hevc": "V_MPEGH/ISO/HEVC",
    "h264": "V_MPEG4/ISO/AVC",
    "av1": "V_AV1",
    "vp9": "V_VP9",
    "xvid": "V_MPEG4/ISO/ASP",
    "mpeg2": "V_MPEG2",
}
AUDIO_IDS = {"ac3": "A_AC3", "eac3": "A_EAC3", "dts": "A_DTS", "aac": "A_AAC", "truehd": "A_TRUEHD"}


def _vint_size(n: int) -> bytes:
    """Encode an EBML data size, always as 8 bytes (simple and valid)."""
    return bytes([0x01]) + n.to_bytes(7, "big")


def _id(i: int) -> bytes:
    return i.to_bytes((i.bit_length() + 7) // 8, "big")


def el(eid: int, payload: bytes) -> bytes:
    return _id(eid) + _vint_size(len(payload)) + payload


def uint(eid: int, v: int) -> bytes:
    return el(eid, v.to_bytes(max(1, (v.bit_length() + 7) // 8), "big"))


def flt(eid: int, v: float) -> bytes:
    return el(eid, struct.pack(">d", v))


def string(eid: int, v: str) -> bytes:
    return el(eid, v.encode("utf-8"))


@dataclass
class FakeVideo:
    width: int = 1920
    height: int = 1080
    codec: str = "h264"
    duration_min: float = 120.0
    hdr: bool = False
    audio: list[str] = field(default_factory=lambda: ["ac3"])
    subs: int = 0
    video_bps: int | None = None   # written as a BPS tag if given
    title: str = ""
    video_track: bool = True       # False = audio-only file


def build_header(v: FakeVideo, seed: int) -> bytes:
    rnd = random.Random(seed)
    ebml = el(0x1A45DFA3,
              uint(0x4286, 1) + uint(0x42F7, 1) + uint(0x42F2, 4) + uint(0x42F3, 8)
              + string(0x4282, "matroska") + uint(0x4287, 4) + uint(0x4285, 2))
    info = el(0x1549A966,
              uint(0x2AD7B1, 1_000_000)
              + flt(0x4489, v.duration_min * 60_000.0)
              + string(0x4D80, "fakemkv") + string(0x5741, "fakemkv")
              + el(0x73A4, bytes(rnd.getrandbits(8) for _ in range(16)))
              + (string(0x7BA9, v.title) if v.title else b""))
    colour = b""
    if v.hdr:
        colour = el(0x55B0, uint(0x55B1, 9) + uint(0x55B2, 10) + uint(0x55BA, 16) + uint(0x55BB, 9)
                    + el(0x55D0, flt(0x55D9, 1000.0) + flt(0x55DA, 0.005)))
    video = el(0xE0, uint(0xB0, v.width) + uint(0xBA, v.height) + colour)
    tracks = [el(0xAE, uint(0xD7, 1) + uint(0x73C5, 1) + uint(0x83, 1)
                 + string(0x86, CODEC_IDS[v.codec]) + video)] if v.video_track else []
    n = 2
    for a in v.audio:
        audio = el(0xE1, flt(0xB5, 48000.0) + uint(0x9F, 6))
        tracks.append(el(0xAE, uint(0xD7, n) + uint(0x73C5, n) + uint(0x83, 2)
                         + string(0x86, AUDIO_IDS[a]) + string(0x22B59C, "eng") + audio))
        n += 1
    for _ in range(v.subs):
        tracks.append(el(0xAE, uint(0xD7, n) + uint(0x73C5, n) + uint(0x83, 0x11)
                         + string(0x86, "S_TEXT/UTF8") + string(0x22B59C, "eng")))
        n += 1
    tracks_el = el(0x1654AE6B, b"".join(tracks))
    tags = b""
    if v.video_bps:
        tags = el(0x1254C367, el(0x7373,
                  el(0x63C0, uint(0x63C5, 1))
                  + el(0x67C8, string(0x45A3, "BPS") + string(0x4487, str(v.video_bps)))))
    # Some random bytes so files with the same size never share a partial hash.
    noise = el(0xEC, bytes(rnd.getrandbits(8) for _ in range(4096)))
    return ebml, info + tracks_el + tags + noise


def _set_sparse(f) -> None:
    if sys.platform != "win32":
        return
    import msvcrt
    from ctypes import wintypes
    handle = msvcrt.get_osfhandle(f.fileno())
    returned = wintypes.DWORD()
    FSCTL_SET_SPARSE = 0x900C4
    ok = ctypes.windll.kernel32.DeviceIoControl(
        wintypes.HANDLE(handle), FSCTL_SET_SPARSE, None, 0, None, 0, ctypes.byref(returned), None)
    if not ok:
        # Without sparse support the padding would really be written to disk (GBs per file).
        raise OSError("This drive does not support sparse files (needs NTFS or ReFS); "
                      "refusing to write gigabytes of padding.")


def write_fake_mkv(path: str, size: int, video: FakeVideo, seed: int) -> None:
    """Create a sparse Matroska file of exactly ``size`` bytes."""
    ebml, body = build_header(video, seed)
    seg_header_len = 4 + 8  # Segment ID + 8-byte size
    void_header_len = 1 + 8
    void_len = size - len(ebml) - seg_header_len - len(body) - void_header_len
    if void_len < 0:
        raise ValueError("size too small for header")
    segment_payload_len = len(body) + void_header_len + void_len
    with open(path, "wb") as f:
        _set_sparse(f)
        f.write(ebml)
        f.write(_id(0x18538067) + _vint_size(segment_payload_len))
        f.write(body)
        f.write(_id(0xEC) + _vint_size(void_len))
        # Do not use f.truncate(): on Windows the CRT extends files by writing
        # zeros, which allocates real disk space. Writing the last byte of a
        # sparse file leaves an unallocated hole instead.
        f.seek(size - 1)
        f.write(b"\0")
