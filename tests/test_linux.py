"""Linux behaviour: mounts, case-sensitive names, renames that must not overwrite, odd file names.

Run these as a normal user: root ignores folder permissions, so those tests are skipped.
"""
import errno
import json
import os
import shutil
import stat
import subprocess
import sys

import pytest

if sys.platform == "win32":
    pytest.skip("Linux only", allow_module_level=True)

from fakemkv import FakeVideo, write_fake_mkv

from dupdetect.engine import export, paths, paths_posix as pp, quarantine
from dupdetect.engine.cache import Cache
from dupdetect.engine.config import Settings, app_data_dir
from dupdetect.engine.grouping import FLAG_SAME_FILE
from dupdetect.engine.ioutil import Watch, describe_error, is_network_error, is_transient
from dupdetect.engine.quarantine import (SCOPE_FOLDER, ActionLog, QuarantineManager, Selection, build_plan,
                                         is_unmounted, move_path)
from dupdetect.engine.scanner import Scanner

MB = 1024 * 1024
HD = FakeVideo(1920, 1080, "hevc", 100.0)
SD = FakeVideo(1280, 720, "h264", 100.0)
not_root = pytest.mark.skipif(os.getuid() == 0, reason="root ignores folder permissions")


def mk(path, size_mb=5, video=HD, seed=1):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    write_fake_mkv(str(path), int(size_mb * MB), video, seed)
    return str(path)


def add_mount(monkeypatch, point, dev="0:77", root="/", fstype="cifs", source="//nas/share"):
    before = pp.mount_table
    m = pp.Mount(str(point), dev, root, fstype, source)
    monkeypatch.setattr(pp, "mount_table", lambda: before() + [m])


def scan(tmp_path, *roots, **settings):
    cache = Cache(str(tmp_path / "cache.sqlite"))
    try:
        s = Settings(**{"min_video_mb": 1, **settings})
        return Scanner(s, cache).run([str(r) for r in roots]), s
    finally:
        cache.close()


def pick(result, path):
    for g in result.groups:
        for i, c in enumerate(g.copies):
            if c.video.path == str(path):
                return Selection(g, i)
    raise KeyError(path)


# --- Paths ---------------------------------------------------------------------------

def test_normalize():
    assert paths.normalize("  '/mnt/nas/Movies/' ") == "/mnt/nas/Movies"
    assert paths.normalize("file:///mnt/My%20Films") == "/mnt/My Films"
    assert paths.normalize("//mnt/nas/../nas") == "/mnt/nas"
    assert paths.normalize("~/Videos") == os.path.expanduser("~/Videos")
    assert paths.normalize("/") == "/"
    assert paths.normalize("/mnt/a\\b") == "/mnt/a\\b"      # a backslash is an ordinary character
    with pytest.raises(ValueError):
        paths.normalize("   ")


def test_share_urls_become_the_mounted_folder(monkeypatch):
    add_mount(monkeypatch, "/mnt/share", source="//192.168.1.10/Share")
    add_mount(monkeypatch, "/mnt/tv", source="//192.168.1.10/media/TV Shows")
    want = "/mnt/share/My Films"
    assert paths.normalize("smb://192.168.1.10/Share/My%20Films/") == want
    assert paths.normalize("smb://me@192.168.1.10:445/share/My Films") == want
    assert paths.normalize("\\\\192.168.1.10\\Share\\My Films") == want
    assert paths.normalize("//192.168.1.10/Share") == "/mnt/share"
    assert paths.normalize("smb://192.168.1.10/media/TV Shows/Lost") == "/mnt/tv/Lost"
    with pytest.raises(ValueError, match="not mounted"):
        paths.normalize("smb://192.168.1.10/media/Movies")


def test_names_are_case_sensitive():
    assert paths.key("/m/Movie.mkv") != paths.key("/m/movie.mkv")
    assert not paths.is_within("/M/a.mkv", "/m")
    assert paths.is_within("/a", "/") and not paths.is_within("/mnt/ab/c", "/mnt/a")


def test_mount_table_parsing(monkeypatch):
    table = pp.parse_mountinfo(
        "22 1 8:1 / / rw,relatime shared:1 - ext4 /dev/sda1 rw\n"
        "50 22 0:45 / /mnt/My\\040Films rw,relatime shared:2 master:1 - cifs //nas/films rw,vers=3.1.1\n"
        "51 22 8:1 /srv/data /export rw - ext4 /dev/sda1 rw\n"
        "garbage\n")
    assert [m.point for m in table] == ["/", "/mnt/My Films", "/export"]
    monkeypatch.setattr(pp, "mount_table", lambda: table)
    assert paths.share_root("/mnt/My Films/Heat/heat.mkv") == "/mnt/My Films/"
    assert paths.rel_to_share("/mnt/My Films/Heat/heat.mkv") == "Heat/heat.mkv"
    assert paths.share_root("/mnt/My Films 2/x") == "/"
    assert paths.is_network_path("/mnt/My Films/x") and not paths.is_network_path("/export/x")
    assert paths.share_id("/mnt/My Films/x") == "mnt_My Films" and paths.share_id("/x") == "root"


def test_real_mount_table_is_readable():
    assert any(m.point == "/" for m in pp.mount_table())
    assert paths.is_pseudo_mount("/proc")


# --- Rename never overwrites ---------------------------------------------------------------

@pytest.mark.parametrize("native_call", [True, False])
def test_rename_refuses_to_replace(tmp_path, monkeypatch, native_call):
    if not native_call:
        monkeypatch.setattr(pp, "_renameat2", None)     # NFS and others: check first
    a, b = tmp_path / "a", tmp_path / "b"
    a.write_text("a")
    b.write_text("b")
    with pytest.raises(FileExistsError):
        paths.rename(str(a), str(b))
    assert a.read_text() == "a" and b.read_text() == "b"
    (tmp_path / "d1").mkdir()
    (tmp_path / "d2").mkdir()
    with pytest.raises(FileExistsError):                # os.rename would replace an empty folder
        paths.rename(str(tmp_path / "d1"), str(tmp_path / "d2"))
    os.symlink("/nowhere", tmp_path / "link")
    with pytest.raises(FileExistsError):
        paths.rename(str(a), str(tmp_path / "link"))
    paths.rename(str(a), str(tmp_path / "c"))
    assert (tmp_path / "c").read_text() == "a" and not a.exists()


def test_rename_error_has_errno(tmp_path):
    with pytest.raises(FileNotFoundError) as e:
        paths.rename(str(tmp_path / "missing"), str(tmp_path / "x"))
    assert e.value.errno == errno.ENOENT


# --- Scan roots ------------------------------------------------------------------------------

def test_same_folder_added_twice_is_scanned_once(tmp_path, monkeypatch):
    real = tmp_path / "real"
    mk(real / "Movies" / "Heat (1995)" / "Heat (1995).mkv")
    os.symlink(real, tmp_path / "link")
    result, _ = scan(tmp_path, tmp_path / "link" / "Movies", real, real / "Movies")
    assert result.roots == [str(real)]
    assert result.stats["videos"] == 1


def test_lookalike_mounts_are_both_scanned(tmp_path, monkeypatch):
    """Two NFS exports can show the same device and root; only the file IDs tell them apart."""
    for n in ("one", "two"):
        (tmp_path / n).mkdir()
        add_mount(monkeypatch, tmp_path / n, dev="0:50", fstype="nfs4", source=f"nas:/{n}")
    assert not paths.covers(str(tmp_path / "one"), str(tmp_path / "two"))


def test_system_and_trash_folders_are_not_scanned(tmp_path, monkeypatch):
    mk(tmp_path / "m" / "Heat (1995).mkv")
    mk(tmp_path / "m" / ".Trash-1000" / "files" / "Heat (1995) old.mkv", seed=2)
    mk(tmp_path / "m" / "proc" / "Heat (1995) x.mkv", seed=3)
    add_mount(monkeypatch, tmp_path / "m" / "proc", fstype="proc", source="proc")
    result, _ = scan(tmp_path, tmp_path / "m")
    assert result.stats["videos"] == 1


def test_symlinks_inside_the_library_are_not_followed(tmp_path):
    a = mk(tmp_path / "m" / "Heat (1995)" / "Heat (1995).mkv")
    os.symlink(a, tmp_path / "m" / "Heat (1995) link.mkv")
    result, _ = scan(tmp_path, tmp_path / "m")
    assert result.stats["videos"] == 1 and not result.groups


# --- Quarantine ---------------------------------------------------------------------------------

@pytest.fixture
def share(tmp_path, monkeypatch):
    """A folder that looks like a mounted share, with one movie in two qualities."""
    root = tmp_path / "nas"
    good = mk(root / "Movies" / "Heat (1995)" / "Heat (1995).mkv", 9, HD, 1)
    bad = mk(root / "Movies" / "Heat.1995.720p" / "Heat.1995.720p.mkv", 4, SD, 2)
    add_mount(monkeypatch, root)
    return root, good, bad


def test_quarantine_goes_to_the_mount_root_and_back(share, tmp_path):
    root, good, bad = share
    result, s = scan(tmp_path, root / "Movies")
    mgr = QuarantineManager(s, ActionLog(str(tmp_path / "logs")))
    plan = build_plan([pick(result, bad)], result.folders)
    assert mgr.destinations([bad, good]) == [str(root / "_DuplicateQuarantine")]
    (r,) = mgr.quarantine(plan)
    assert r.ok, r.message
    assert r.dest == str(root / "_DuplicateQuarantine/Movies/Heat.1995.720p/Heat.1995.720p.mkv")
    assert os.path.exists(r.dest) and not os.path.exists(bad)
    assert (root / "_DuplicateQuarantine" / "_quarantine_log.jsonl").exists()
    again, _ = scan(tmp_path, root)
    assert not again.groups                                             # quarantine isn't scanned
    (rr,) = mgr.restore(ActionLog(str(tmp_path / "logs")).active())     # as after a restart
    assert rr.ok and os.path.exists(bad)
    assert not (root / "_DuplicateQuarantine" / "Movies").exists()      # empty folders tidied up


@not_root
def test_quarantine_uses_the_highest_writable_folder(share, tmp_path):
    root, good, bad = share
    os.chmod(root, 0o555)
    try:
        assert paths.quarantine_root(bad, "_Q") == str(root / "Movies" / "_Q")
        assert paths.quarantine_dest(bad, "_Q") == str(root / "Movies/_Q/Heat.1995.720p/Heat.1995.720p.mkv")
        os.chmod(root, 0o755)
        (root / "_Q").mkdir(mode=0o555)                 # exists, but belongs to someone else
        assert paths.quarantine_root(bad, "_Q") == str(root / "Movies" / "_Q")
    finally:
        os.chmod(root, 0o755)


def test_nothing_goes_directly_under_the_filesystem_root(monkeypatch):
    monkeypatch.setattr(pp, "mount_table", lambda: [pp.Mount("/", "8:1", "/", "ext4", "/dev/sda1")])
    monkeypatch.setattr(pp, "_can_hold_quarantine", lambda folder, name: True)      # as if root
    home = os.path.realpath(os.path.expanduser("~"))
    if os.stat(home).st_dev != os.stat("/").st_dev or home.count("/") < 2:
        pytest.skip("needs a home folder on the root filesystem")
    assert paths.quarantine_root(home + "/x.mkv", "_Q") == "/" + home.split("/")[1] + "/_Q"


@not_root
def test_permission_denied_is_reported_and_others_continue(tmp_path, monkeypatch):
    root = tmp_path / "nas"
    add_mount(monkeypatch, root)
    for t, n in (("Heat (1995)", 1), ("Ronin (1998)", 3)):
        mk(root / "good" / t / f"{t}.mkv", 9, HD, n)
        mk(root / t / f"{t} 720p.mkv", 4, SD, n + 1)
    result, s = scan(tmp_path, root)
    locked, free = root / "Heat (1995)" / "Heat (1995) 720p.mkv", root / "Ronin (1998)" / "Ronin (1998) 720p.mkv"
    os.chmod(locked.parent, 0o555)
    try:
        res = QuarantineManager(s, ActionLog(str(tmp_path / "logs"))).quarantine(
            build_plan([pick(result, locked), pick(result, free)], result.folders))
    finally:
        os.chmod(locked.parent, 0o755)
    by = {r.path: r for r in res}
    assert not by[str(locked)].ok and "Permission denied" in by[str(locked)].message
    assert locked.exists() and by[str(free)].ok


def test_unmounted_share_is_not_mistaken_for_deleted_files(share, tmp_path, monkeypatch):
    root, good, bad = share
    result, s = scan(tmp_path, root)
    log = ActionLog(str(tmp_path / "logs"))
    mgr = QuarantineManager(s, log)
    assert mgr.quarantine(build_plan([pick(result, bad)], result.folders))[0].ok
    (e,) = log.active()
    assert not is_unmounted(e)
    os.rename(root, tmp_path / "away")          # umount: an empty folder is left behind
    root.mkdir()
    monkeypatch.setattr(pp, "mount_table", lambda: [pp.Mount("/", "8:1", "/", "ext4", "/dev/sda1")])
    assert is_unmounted(e)
    (r,) = mgr.restore([e])
    assert not r.ok and "not mounted" in r.message
    assert len(log.active()) == 1


def test_names_differing_only_in_case_are_two_files(tmp_path, monkeypatch):
    root = tmp_path / "nas"
    add_mount(monkeypatch, root)
    a = mk(root / "Heat (1995)" / "Heat (1995).mkv", 9, HD, 1)
    b = mk(root / "Heat (1995)" / "heat (1995).mkv", 4, SD, 2)
    result, s = scan(tmp_path, root)
    (g,) = result.groups
    assert {c.video.path for c in g.copies} == {a, b}
    assert QuarantineManager(s, ActionLog(str(tmp_path / "logs"))).quarantine(
        build_plan([pick(result, b)], result.folders))[0].ok
    assert os.path.exists(a) and not os.path.exists(b)


def test_hard_links_are_recognised(tmp_path):
    a = mk(tmp_path / "m" / "Movies" / "Heat (1995)" / "Heat (1995).mkv")
    b = tmp_path / "m" / "Downloads" / "Heat.1995.mkv"
    b.parent.mkdir()
    os.link(a, b)
    result, _ = scan(tmp_path, tmp_path / "m")
    (g,) = result.groups
    assert FLAG_SAME_FILE in g.flags and g.reclaimable == 0
    assert all(c.suggestion != "DELETE" for c in g.copies)


@not_root
def test_failed_delete_leaves_permissions_alone(tmp_path):
    """The Windows code clears a read-only flag and retries. Here that would change the mode of
    every hard link to the file."""
    d = tmp_path / "d"
    d.mkdir()
    f = d / "x.mkv"
    f.write_text("x")
    os.chmod(f, 0o640)
    os.chmod(d, 0o555)
    try:
        for remove, p in ((quarantine._remove_file, f), (quarantine._rmtree, d)):
            with pytest.raises(PermissionError):
                remove(str(p))
        assert stat.S_IMODE(os.stat(f).st_mode) == 0o640 and stat.S_IMODE(os.stat(d).st_mode) == 0o555
    finally:
        os.chmod(d, 0o755)


def test_file_name_that_is_not_utf8(tmp_path, monkeypatch):
    """Old files can have Latin-1 names. They must stay trackable once moved."""
    root = tmp_path / "nas"
    add_mount(monkeypatch, root)
    good = mk(root / "Amelie (2001)" / "Amelie (2001).mkv", 9, HD, 1)
    bad = os.fsdecode(os.fsencode(str(root)) + b"/Old/Am\xe9lie/Amelie.2001.720p.mkv")
    try:
        mk(bad, 4, SD, 2)
    except OSError:
        pytest.skip("this filesystem only allows UTF-8 names")
    for _ in range(2):                          # the second scan reads the cache
        result, s = scan(tmp_path, root)
    assert not [i for i in result.issues if i.kind == "error"]
    assert result.stats["cache_hits"] >= 1 and result.stats.get("names_parsed", 0) == 0
    assert export.write_csv(str(tmp_path / "out.csv"), result.groups) == 2
    log = ActionLog(str(tmp_path / "logs"))
    mgr = QuarantineManager(s, log)
    (r,) = mgr.quarantine(build_plan([pick(result, bad)], result.folders))
    assert r.ok, r.message
    (e,) = ActionLog(str(tmp_path / "logs")).active()
    assert e.original == bad and os.path.exists(e.qpath)
    (rr,) = mgr.restore([e])
    assert rr.ok and os.path.exists(bad) and os.path.exists(good)


# --- Moving to another disk ------------------------------------------------------------------------

@pytest.fixture
def other_disk(tmp_path):
    d = f"/dev/shm/dupdetect-test-{os.getpid()}"
    if not os.path.isdir("/dev/shm") or os.stat("/dev/shm").st_dev == os.stat(tmp_path).st_dev:
        pytest.skip("needs /dev/shm as a second filesystem")
    os.makedirs(d)
    yield d
    shutil.rmtree(d, ignore_errors=True)


def test_other_disk_is_refused_without_an_override(tmp_path, other_disk):
    f = tmp_path / "a.mkv"
    f.write_bytes(b"x" * 1000)
    with pytest.raises(OSError) as e:
        move_path(str(f), other_disk + "/a.mkv", allow_copy=False, w=Watch())
    assert "different disks" in describe_error(e.value) and f.exists()


def test_override_on_another_disk_copies_files_and_folders(share, tmp_path, other_disk):
    root, good, bad = share
    os.symlink("/nowhere", os.path.join(os.path.dirname(bad), "dangling"))
    os.chmod(bad, 0o640)
    os.utime(bad, (1_000_000_000, 1_000_000_000))
    result, s = scan(tmp_path, root, quarantine_override=other_disk)
    sel = pick(result, bad)
    sel.scope = SCOPE_FOLDER
    log = ActionLog(str(tmp_path / "logs"))
    mgr = QuarantineManager(s, log)
    (r,) = mgr.quarantine(build_plan([sel], result.folders))
    assert r.ok, r.message
    moved = os.path.join(r.dest, os.path.basename(bad))
    st = os.stat(moved)
    assert st.st_size == 4 * MB and stat.S_IMODE(st.st_mode) == 0o640 and st.st_mtime == 1_000_000_000
    assert os.path.islink(os.path.join(r.dest, "dangling")) and not os.path.exists(os.path.dirname(bad))
    (rr,) = mgr.restore(log.active())
    assert rr.ok, rr.message
    assert os.path.getsize(bad) == 4 * MB and not os.path.exists(moved)


def test_failed_copy_keeps_the_original_and_cleans_up(tmp_path, other_disk):
    src = tmp_path / "pack"
    src.mkdir()
    for n in "abc":
        (src / f"{n}.mkv").write_bytes(b"x" * 9 * MB)

    class Full(Watch):
        def tick(self, nbytes=0):
            super().tick(nbytes)
            if self.bytes > 12 * MB:
                raise OSError(errno.ENOSPC, "No space left on device")
    with pytest.raises(OSError):
        move_path(str(src), other_disk + "/pack", allow_copy=True, w=Full())
    assert sorted(os.listdir(src)) == ["a.mkv", "b.mkv", "c.mkv"]
    assert os.listdir(other_disk) == []


# --- Errors, app data, desktop -----------------------------------------------------------------------

def test_error_messages_and_classes():
    def err(code):
        return OSError(code, os.strerror(code), "/x")
    assert "mounted read-only" in describe_error(err(errno.EROFS))
    assert "Permission denied" in describe_error(err(errno.EACCES))
    assert "not found" in describe_error(err(errno.ENOENT))
    for code in (errno.EHOSTDOWN, errno.ESTALE, errno.ENOTCONN, errno.EIO):
        assert is_network_error(err(code)) and is_transient(err(code))
    for code in (errno.EACCES, errno.ENOENT, errno.ENOSPC):
        assert not is_network_error(err(code)) and not is_transient(err(code))


def test_app_data_dir_follows_xdg(tmp_path, monkeypatch):
    monkeypatch.delenv("DUPDETECT_DATA_DIR")
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    assert app_data_dir() == str(tmp_path / "xdg" / "DuplicateDectarr")
    monkeypatch.delenv("XDG_DATA_HOME")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    assert app_data_dir() == str(tmp_path / "home/.local/share/DuplicateDectarr")


def test_command_line_scan(share, tmp_path):
    root, good, bad = share
    top = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    rep = tmp_path / "r.json"
    r = subprocess.run([sys.executable, "-m", "dupdetect", "--scan", str(root), "--min-mb", "1",
                        "--report", str(rep), "--csv", str(tmp_path / "r.csv")],
                       env={**os.environ, "DUPDETECT_DATA_DIR": str(tmp_path / "d")}, capture_output=True, text=True,
                       timeout=60, cwd=top)
    assert r.returncode == 0 and "1 duplicate groups" in r.stdout, r.stderr
    sugg = {c["path"]: c["suggestion"] for c in json.loads(rep.read_text())["groups"][0]["copies"]}
    assert sugg == {good: "KEEP", bad: "DELETE"}
