"""Path handling for local drives, mapped drives and UNC shares.

Internally every path is kept in "display form" (C:\\x, Z:\\x or \\\\server\\share\\x).
Every filesystem call goes through :func:`to_long`, which adds the
extended-length prefix (\\\\?\\ or \\\\?\\UNC\\) so paths longer than 260 characters
work without the LongPathsEnabled registry setting.
"""
from __future__ import annotations

import ctypes
import ntpath
import os
import re
import sys

WINDOWS = True
SEP = "\\"
LONG_PREFIX = "\\\\?\\"
LONG_UNC_PREFIX = "\\\\?\\UNC\\"
_DRIVE_RE = re.compile(r"^[A-Za-z]:\\")


def is_unc(p: str) -> bool:
    return p.startswith("\\\\") and not p.startswith(LONG_PREFIX)


def to_display(p: str) -> str:
    """Strip an extended-length prefix."""
    if p.startswith(LONG_UNC_PREFIX):
        return "\\\\" + p[len(LONG_UNC_PREFIX):]
    if p.startswith(LONG_PREFIX):
        return p[len(LONG_PREFIX):]
    return p


def normalize(p: str) -> str:
    """Turn a typed, dropped or browsed path into absolute display form."""
    p = p.strip().strip('"').strip()
    if p.lower().startswith("file:"):
        p = re.sub(r"^file:/*", "", p, flags=re.I)
        p = ("\\\\" + p) if not re.match(r"^[A-Za-z]:", p) else p
    p = to_display(p.replace("/", "\\"))
    if re.match(r"^[A-Za-z]:$", p):
        p += "\\"
    if not (is_unc(p) or _DRIVE_RE.match(p)):
        p = os.path.abspath(p)
    p = ntpath.normpath(p)
    if re.match(r"^[A-Za-z]:$", p):
        p += "\\"
    if is_unc(p):
        # \\server\share must keep a trailing separator only at the share root
        parts = p[2:].split("\\")
        if len(parts) == 2 and parts[1] == "":
            p = p.rstrip("\\")
    return p


def to_long(p: str) -> str:
    """Extended-length form of an absolute display path."""
    if p.startswith(LONG_PREFIX):
        return p
    if p.startswith("\\\\"):
        return LONG_UNC_PREFIX + p[2:]
    return LONG_PREFIX + p


def key(p: str) -> str:
    """Case-insensitive identity key for a display path."""
    return to_display(p).replace("/", "\\").rstrip("\\").casefold()


def join(*parts: str) -> str:
    return ntpath.join(*parts)


def parent(p: str) -> str:
    return ntpath.dirname(p.rstrip("\\")) if not p.endswith(":\\") else p


def name(p: str) -> str:
    return ntpath.basename(p.rstrip("\\"))


def share_root(p: str) -> str:
    r"""\\server\share\ for UNC paths, X:\ for drive paths."""
    drive, _ = ntpath.splitdrive(to_display(p))
    return drive.rstrip("\\") + "\\"


def rel_to_share(p: str) -> str:
    p = to_display(p)
    drive, rest = ntpath.splitdrive(p)
    return rest.lstrip("\\")


def is_within(child: str, folder: str) -> bool:
    """True if ``child`` is inside ``folder`` (not equal to it)."""
    c, f = key(child), key(folder)
    return c.startswith(f + "\\") and len(c) > len(f) + 1


def is_same_or_within(child: str, folder: str) -> bool:
    return key(child) == key(folder) or is_within(child, folder)


# --- Windows drive helpers -------------------------------------------------

DRIVE_REMOTE = 4


def drive_type(p: str) -> int:
    if sys.platform != "win32" or is_unc(p):
        return 0
    try:
        return ctypes.windll.kernel32.GetDriveTypeW(share_root(p))
    except Exception:
        return 0


def is_network_path(p: str) -> bool:
    return is_unc(to_display(p)) or drive_type(p) == DRIVE_REMOTE


def mapped_drive_target(letter_path: str) -> str | None:
    r"""\\server\share[\sub] behind a mapped drive letter, or the folder behind a subst drive."""
    if sys.platform != "win32":
        return None
    p = to_display(letter_path)
    if not re.match(r"^[A-Za-z]:", p):
        return None
    drive = p[:2]
    try:
        from ctypes import wintypes
        buf = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(len(buf))
        mpr = ctypes.WinDLL("mpr")
        if mpr.WNetGetConnectionW(drive, buf, ctypes.byref(size)) == 0 and buf.value:
            return buf.value.rstrip("\\")
        # subst drives: QueryDosDevice returns \??\C:\folder
        n = ctypes.windll.kernel32.QueryDosDeviceW(drive, buf, len(buf))
        if n and buf.value.startswith("\\??\\"):
            return buf.value[4:].rstrip("\\")
    except Exception:
        return None
    return None


def canonical(p: str) -> str:
    r"""Best-effort physical location key: resolves mapped and subst drives to their target.

    Used to detect the same folder added twice (Z:\Movies and \\nas\media\Movies).
    """
    p = normalize(p)
    target = mapped_drive_target(p)
    if target:
        rest = p[2:].lstrip("\\")
        p = target + ("\\" + rest if rest else "")
    return key(p)


def quarantine_root(p: str, folder_name: str, override: str = "") -> str:
    r"""Quarantine folder for a file.

    Default: <share or drive root>\<folder_name>, so the move is a rename on the
    same share. With an override, files go to <override>\<share id>\... instead.
    """
    if override:
        return join(normalize(override), share_id(p))
    return join(share_root(p), folder_name)


def share_id(p: str) -> str:
    """Folder-safe name for a share or drive, used under an override location."""
    root = share_root(p).strip("\\")
    return re.sub(r"[\\/:*?\"<>|]+", "_", root).strip("_") or "root"


def quarantine_dest(p: str, folder_name: str, override: str = "") -> str:
    return join(quarantine_root(p, folder_name, override), rel_to_share(p))


def exists(p: str) -> bool:
    return os.path.exists(to_long(p))


def is_dir(p: str) -> bool:
    return os.path.isdir(to_long(p))


def rel_parts(p: str, root: str) -> list[str]:
    """Path components below ``root`` (all components if ``p`` is not inside it)."""
    rel = to_display(p)[len(to_display(root)):] if is_within(p, root) else p
    return rel.strip("\\").split("\\")


def is_pseudo_mount(p: str) -> bool:
    return False


def resolve_root(p: str) -> str:
    return p


def covers(outer: str, inner: str) -> bool:
    """Is ``inner`` the same folder as ``outer`` or inside it, also through a mapped drive?"""
    a, b = canonical(outer), canonical(inner)
    return b == a or b.startswith(a + "\\")


def probe_share(root: str) -> bool:
    return is_dir(root)


def rename(src: str, dst: str) -> None:
    """Rename that raises FileExistsError instead of replacing ``dst`` (what Windows does anyway)."""
    os.rename(to_long(src), to_long(dst))
