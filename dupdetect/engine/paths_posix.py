"""Path handling for Linux: local disks and mounted shares (CIFS/SMB, NFS, FUSE).

The counterpart of paths_win.py; ``paths`` exports one or the other. Differences that matter:

- Names are compared **case-sensitively**: ``Movie.mkv`` and ``movie.mkv`` are two files.
- A "share" is a **mount point**. It is looked up in /proc/self/mountinfo, which never touches
  the share itself, so the lookup can't hang when a server is down.
- ``os.rename`` silently replaces an existing target on Linux; :func:`rename` never does.
"""
from __future__ import annotations

import ctypes
import errno
import os
import stat
import posixpath
import re
import threading
import time
from typing import NamedTuple
from urllib.parse import unquote

WINDOWS = False
SEP = "/"

NETWORK_FS = {"cifs", "smb3", "smbfs", "nfs", "nfs4", "afs", "9p", "ceph", "glusterfs", "davfs",
              "fuse.sshfs", "fuse.rclone", "fuse.gvfsd-fuse", "fuse.davfs2", "fuse.glusterfs", "fuse.smbnetfs"}
# Kernel interfaces, not storage. Never scanned (someone may add "/" as a folder).
PSEUDO_FS = {"proc", "sysfs", "devtmpfs", "devpts", "cgroup", "cgroup2", "securityfs", "debugfs", "tracefs",
             "configfs", "pstore", "bpf", "mqueue", "hugetlbfs", "fusectl", "binfmt_misc", "efivarfs", "nsfs",
             "fuse.portal", "fuse.lxcfs"}


class Mount(NamedTuple):
    point: str      # where it is mounted
    dev: str        # "major:minor", the same for every mount of one filesystem
    root: str       # folder inside the filesystem that is mounted (not "/" for bind mounts)
    fstype: str
    source: str     # e.g. //nas/media or /dev/sda1


# --- Mount table ------------------------------------------------------------

_MOUNTS_TTL = 2.0
_mounts_lock = threading.Lock()
_mounts_cache: tuple[float, list[Mount]] = (-1e9, [])


def _unescape(s: str) -> str:
    """mountinfo writes space, tab, newline and backslash as \\040, \\011, \\012 and \\134."""
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), s)


def parse_mountinfo(text: str) -> list[Mount]:
    out = []
    for line in text.splitlines():
        left, sep, right = line.partition(" - ")
        a, b = left.split(" "), right.split(" ")
        if not sep or len(a) < 5 or len(b) < 2:
            continue
        out.append(Mount(_unescape(a[4]), a[2], _unescape(a[3]), b[0], _unescape(b[1])))
    return out


def mount_table() -> list[Mount]:
    global _mounts_cache
    now = time.monotonic()
    with _mounts_lock:
        if now - _mounts_cache[0] < _MOUNTS_TTL:
            return _mounts_cache[1]
        try:
            with open("/proc/self/mountinfo", encoding="utf-8", errors="surrogateescape") as f:
                table = parse_mountinfo(f.read())
        except OSError:
            table = []
        _mounts_cache = (now, table)
        return table


def mount_of(p: str) -> Mount:
    """The mount that holds ``p``. Of several mounts on one point the last one is on top."""
    best = Mount("/", "", "/", "", "")
    for m in mount_table():
        if (p == m.point or m.point == "/" or p.startswith(m.point + "/")) and len(m.point) >= len(best.point):
            best = m
    return best


def is_pseudo_mount(p: str) -> bool:
    m = mount_of(p)
    return m.point == p and m.fstype in PSEUDO_FS


# --- Forms --------------------------------------------------------------------

def is_unc(p: str) -> bool:
    return False


def to_display(p: str) -> str:
    return p


def to_long(p: str) -> str:
    """Linux has no 260-character limit, so there is no extended-length form."""
    return p


def _split_share_url(p: str) -> tuple[str, str, str] | None:
    r"""(server, share, rest) of smb://server/share/rest, \\server\share\rest or //server/share/rest."""
    m = re.match(r"^(?:smb|cifs)://(?:[^/@]*@)?([^/]+)/([^/]+)/?(.*)$", p, flags=re.I)
    if m:
        host = re.sub(r":\d+$", "", m.group(1))
        return unquote(host), unquote(m.group(2)), unquote(m.group(3))
    if p.startswith("\\\\"):
        p = p.replace("\\", "/")
    m = re.match(r"^//([^/]+)/([^/]+)/?(.*)$", p)
    return (m.group(1), m.group(2), m.group(3)) if m else None


def find_mounted_share(server: str, share: str, rest: str = "") -> str | None:
    """Local path of \\\\server\\share\\rest, if mounted (mount.cifs/fstab, or opened in a file manager)."""
    rest_parts = [c for c in rest.split("/") if c]
    want = [server, share] + rest_parts
    for m in reversed(mount_table()):
        if m.fstype not in ("cifs", "smb3", "smbfs"):
            continue
        # The source is //server/share, or //server/share/folder if only a sub-folder is mounted.
        src = [c for c in m.source.replace("\\", "/").split("/") if c]
        if len(src) >= 2 and [c.casefold() for c in want[:len(src)]] == [c.casefold() for c in src]:
            return posixpath.join(m.point, *want[len(src):])
    # GNOME, Cinnamon etc. mount smb:// folders here.
    gvfs = f"/run/user/{os.getuid()}/gvfs"
    try:
        for d in os.listdir(gvfs):
            if d.casefold().startswith("smb-share:"):
                opts = dict(kv.split("=", 1) for kv in d[len("smb-share:"):].split(",") if "=" in kv)
                if (unquote(opts.get("server", "")).casefold() == server.casefold()
                        and unquote(opts.get("share", "")).casefold() == share.casefold()):
                    return posixpath.join(gvfs, d, *rest_parts)
    except OSError:
        pass
    return None


def normalize(p: str) -> str:
    """Turn a typed, dropped or browsed path into an absolute path.

    smb://server/share, \\\\server\\share and //server/share are translated to the folder where
    that share is mounted; ValueError if it isn't mounted.
    """
    p = p.strip()
    if len(p) >= 2 and p[0] == p[-1] and p[0] in "\"'":
        p = p[1:-1].strip()
    if not p:
        raise ValueError("The path is empty")
    if p.lower().startswith("file:"):
        p = "/" + re.sub(r"^file:(//localhost)?/*", "", unquote(p), flags=re.I)
    share = _split_share_url(p)
    if share:
        server, name_, rest = share
        local = find_mounted_share(server, name_, rest)
        if local:
            p = local
        elif not p.startswith("//"):
            raise ValueError(f"The share \\\\{server}\\{name_} is not mounted on this computer. Mount it first, "
                             "then add the folder where it is mounted.")
    p = posixpath.normpath(posixpath.abspath(posixpath.expanduser(p)))
    return "/" + p.lstrip("/")          # POSIX lets "//x" keep both slashes


def key(p: str) -> str:
    """Identity key for a path. Case-sensitive, unlike on Windows."""
    return p.rstrip("/")


def join(*parts: str) -> str:
    return posixpath.join(*parts)


def parent(p: str) -> str:
    return posixpath.dirname(p.rstrip("/")) or "/"


def name(p: str) -> str:
    return posixpath.basename(p.rstrip("/"))


def is_within(child: str, folder: str) -> bool:
    """True if ``child`` is inside ``folder`` (not equal to it)."""
    c, f = key(child), key(folder)
    return c.startswith(f + "/") and len(c) > len(f) + 1


def is_same_or_within(child: str, folder: str) -> bool:
    return key(child) == key(folder) or is_within(child, folder)


def rel_parts(p: str, root: str) -> list[str]:
    """Path components below ``root`` (all components if ``p`` is not inside it)."""
    rel = key(p)[len(key(root)):] if is_within(p, root) else p
    return rel.strip("/").split("/")


# --- Shares (mount points) ------------------------------------------------------

def share_root(p: str) -> str:
    """The mount point that holds ``p``, with a trailing slash."""
    return mount_of(p).point.rstrip("/") + "/"


def share_identity(p: str) -> str:
    """What is mounted there. In a container the mount point exists even if the share behind it doesn't."""
    m = mount_of(p)
    return f"{m.fstype}|{m.source}|{m.root}"


def rel_to_share(p: str) -> str:
    return p[len(share_root(p)):] if is_within(p, share_root(p)) else ""


def share_id(p: str) -> str:
    """Folder-safe name for a mount, used under a quarantine override location."""
    return re.sub(r"[\\/:*?\"<>|]+", "_", share_root(p).strip("/")).strip("_") or "root"


def is_network_path(p: str) -> bool:
    return mount_of(p).fstype in NETWORK_FS


def probe_share(root: str) -> bool:
    """Does the filesystem answer? statvfs asks the server; a plain stat may come from the cache."""
    try:
        os.statvfs(root)
        return True
    except OSError:
        return False


# --- Scan roots ---------------------------------------------------------------------

def resolve_root(p: str) -> str:
    """Follow symlinks in a scan root, so its files are seen on the mount they really live on."""
    return os.path.realpath(p)


def _device_key(p: str) -> str:
    m = mount_of(p)
    return key(f"{m.dev}:{posixpath.join(m.root, rel_to_share(p))}")


def covers(outer: str, inner: str) -> bool:
    """Is ``inner`` the same folder as ``outer`` or inside it? Sees through symlinks and bind mounts."""
    a, b = os.path.realpath(outer), os.path.realpath(inner)
    if is_same_or_within(b, a):
        return True
    same_place = a
    ka, kb = _device_key(a), _device_key(b)
    if is_same_or_within(kb, ka):
        same_place = a + kb[len(ka):]   # where b should be visible inside a, if this is a bind mount
    try:
        # Always confirmed with the file IDs: two NFS exports can look alike in the mount table.
        # Also catches Movies and movies on a case-insensitive share.
        return os.path.samefile(same_place, b)
    except OSError:
        return False


# --- Quarantine location --------------------------------------------------------------

def _existing(p: str) -> str:
    while p != "/" and not os.path.isdir(p):
        p = parent(p)
    return p


def _can_hold_quarantine(folder: str, folder_name: str) -> bool:
    q = posixpath.join(folder, folder_name)
    return os.access(q if os.path.isdir(q) else folder, os.W_OK | os.X_OK)


def quarantine_root(p: str, folder_name: str, override: str = "") -> str:
    """Quarantine folder for a file.

    Default: the highest folder above the file that is on the same filesystem and that this user
    can write to: the root of a mounted share if possible, otherwise e.g. the home folder. Moving
    there is a rename. "/" itself is only used for files directly in it. With an override, files
    go to <override>/<mount name>/... instead.
    """
    if override:
        return join(normalize(override), share_id(p))
    start = _existing(parent(p))
    top = share_root(start).rstrip("/") or "/"
    dev = os.stat(start).st_dev
    best = start
    cur = start
    while cur != top and cur != "/":
        cur = parent(cur)
        if cur == "/" or os.stat(cur).st_dev != dev:    # the latter: a btrfs subvolume
            break
        if _can_hold_quarantine(cur, folder_name):
            best = cur
    return join(best, folder_name)


def quarantine_dest(p: str, folder_name: str, override: str = "") -> str:
    qroot = quarantine_root(p, folder_name, override)
    if override:
        return join(qroot, rel_to_share(p))
    return join(qroot, *rel_parts(p, parent(qroot)))


# --- Filesystem calls --------------------------------------------------------------------

def exists(p: str) -> bool:
    """Raises OSError if the share can't tell; os.path.exists would say False, and invite an overwrite."""
    try:
        os.lstat(p)                 # a dangling symlink is something that must not be overwritten
        return True
    except OSError as e:
        if e.errno in (errno.ENOENT, errno.ENOTDIR, errno.ENAMETOOLONG):
            return False
        raise


def is_dir(p: str) -> bool:
    return os.path.isdir(p)


_RENAME_NOREPLACE = 1
_AT_FDCWD = -100
try:
    _renameat2 = ctypes.CDLL(None, use_errno=True).renameat2
    _renameat2.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    _renameat2.restype = ctypes.c_int
except (OSError, AttributeError):
    _renameat2 = None


def _link_rename(src: str, dst: str) -> bool:
    """Rename a file by giving it the new name first. False if that isn't possible here.

    The server itself refuses if ``dst`` exists. Looking first isn't enough on NFS: the answer can
    come from a cache that doesn't know yet about a file another computer just put there.
    """
    try:
        os.link(src, dst, follow_symlinks=False)
    except OSError as e:
        if e.errno in (errno.EPERM, errno.EACCES, errno.EINVAL, errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS,
                       errno.EMLINK):
            return False
        raise
    try:
        os.unlink(src)
    except FileNotFoundError:
        pass                        # the answer to the first request got lost, but it worked
    except OSError as e:
        # Only a clear refusal means that the old name is still there. After any other error it may be
        # gone, and then the new name is the only one left. Both names are fine: that is settled later.
        if e.errno in (errno.EACCES, errno.EPERM, errno.EROFS, errno.EBUSY):
            os.unlink(dst)
        raise
    return True


def rename(src: str, dst: str) -> None:
    """Rename that raises FileExistsError instead of replacing ``dst``."""
    if _renameat2 is not None:
        if _renameat2(_AT_FDCWD, os.fsencode(src), _AT_FDCWD, os.fsencode(dst), _RENAME_NOREPLACE) == 0:
            return
        e = ctypes.get_errno()
        # Some filesystems (NFS, several FUSE ones) don't know the flag: check, then rename.
        if e not in (errno.EINVAL, errno.ENOSYS, errno.ENOTSUP):
            raise OSError(e, os.strerror(e), src, None, dst)
    if not stat.S_ISDIR(os.lstat(src).st_mode) and _link_rename(src, dst):
        return
    if exists(dst):
        raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), src, None, dst)
    os.rename(src, dst)
