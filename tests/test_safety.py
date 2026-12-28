"""Other programs change the library while this one runs, and a container can be stopped at any moment."""
import json
import os
import threading
import time

import pytest
from test_linux import HD, MB, SD, add_mount, mk, pick, scan

from dupdetect.engine import folders, paths, quarantine
from dupdetect.engine.cache import Cache
from dupdetect.engine.config import Settings
from dupdetect.engine.ioutil import ShareHealth
from dupdetect.engine.quarantine import (SCOPE_FOLDER, ActionLog, QuarantineManager, build_folder_plan, build_plan)
from dupdetect.engine.scanner import Scanner
from dupdetect.engine.walker import walk


class Lib:
    def __init__(self, tmp_path, monkeypatch):
        self.tmp, self.root = tmp_path, tmp_path / "nas"
        self.good = mk(self.root / "Movies" / "Heat (1995)" / "Heat (1995).mkv", 9, HD, 1)
        self.bad = mk(self.root / "Movies" / "Heat.1995.720p" / "Heat.1995.720p.mkv", 4, SD, 2)
        add_mount(monkeypatch, self.root)
        self.result, self.s = scan(tmp_path, self.root)
        self.mgr = self.restart()

    def restart(self):
        self.mgr = QuarantineManager(self.s, ActionLog(str(self.tmp / "logs")))
        return self.mgr

    def plan(self, scope=None):
        sel = pick(self.result, self.bad)
        sel.scope = scope or sel.scope
        return build_plan([sel], self.result.folders)

    def move(self, scope=None):
        return self.mgr.quarantine(self.plan(scope))[0]


@pytest.fixture
def lib(tmp_path, monkeypatch):
    return Lib(tmp_path, monkeypatch)


# --- Checked again right before a move ---------------------------------------------------------

def test_not_moved_if_the_kept_copy_is_gone(lib):
    os.remove(lib.good)
    r = lib.move()
    assert not r.ok and "copy to keep is gone" in r.message and os.path.exists(lib.bad)
    assert not lib.mgr.log.active() and not lib.mgr.log.unfinished()


@pytest.mark.parametrize("which", ["good", "bad"])
def test_not_moved_if_a_file_was_replaced(lib, which):
    p = getattr(lib, which)
    st = os.stat(p)
    mk(p, 6, SD, 9)
    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns))        # FileFlows can keep the old date
    r = lib.move()
    assert not r.ok and "changed since the scan" in r.message and os.path.exists(lib.bad)


def test_whole_folder_not_moved_if_a_video_was_added(lib):
    new = mk(os.path.join(os.path.dirname(lib.bad), "Ronin (1998).mkv"), 5, HD, 3)
    r = lib.move(SCOPE_FOLDER)
    assert not r.ok and "Ronin (1998).mkv" in r.message and os.path.exists(new) and os.path.exists(lib.bad)


def test_plan_with_problems_is_never_executed(lib):
    g = pick(lib.result, lib.bad).group
    plan = build_plan([quarantine.Selection(g, 0), quarantine.Selection(g, 1)], lib.result.folders)
    with pytest.raises(ValueError):
        lib.mgr.quarantine(plan)
    assert os.path.exists(lib.good) and os.path.exists(lib.bad)


def test_short_episodes_protect_a_folder(tmp_path, monkeypatch):
    """Videos under the size limit aren't compared, so nothing is known about other copies of them."""
    root = tmp_path / "nas"
    add_mount(monkeypatch, root)
    for e in (1, 2):
        mk(root / "TV" / "Show" / "Season 01" / f"Show - S01E0{e}.mkv", 9, HD, e)
        mk(root / "TV" / "Show.S01.720p" / f"Show.S01E0{e}.720p.mkv", 5, SD, 10 + e)
    result, _ = scan(tmp_path, root / "TV", min_video_mb=4)
    assert [p for p in result.folder_pairs if p.suggest]
    short = mk(root / "TV" / "Show.S01.720p" / "Show.S01E03.720p.mkv", 2, SD, 13)
    result, _ = scan(tmp_path, root / "TV", min_video_mb=4)
    pack = os.path.dirname(short)
    assert not [p for p in result.folder_pairs if p.suggest and p.folder == pack]
    plan = build_folder_plan([(pack, "x")], result.groups, result.folders)
    assert plan.problems and "S01E03" in plan.problems[0]


# --- Interrupted moves ------------------------------------------------------------------------------

class Killed(BaseException):
    pass


def test_killed_right_after_the_rename(lib, monkeypatch):
    real = lib.mgr.log.append

    def append(rec):
        if rec["result"] == "ok":
            raise Killed()
        return real(rec)
    monkeypatch.setattr(lib.mgr.log, "append", append)
    with pytest.raises(Killed):
        lib.move()
    assert not os.path.exists(lib.bad)
    mgr = lib.restart()
    assert mgr.log.active() == []                   # moved, but not in the log
    (note,) = mgr.reconcile()
    assert "completed" in note
    (e,) = mgr.log.active()
    assert e.original == lib.bad and mgr.restore([e])[0].ok and os.path.exists(lib.bad)
    assert not mgr.log.unfinished() and mgr.reconcile() == []


def test_killed_right_before_the_rename(lib, monkeypatch):
    def killed(*a, **k):
        raise Killed()
    monkeypatch.setattr(quarantine, "run_io_retry", killed)
    start = {"action": "quarantine", "src": lib.bad, "dest": str(lib.root / "_DuplicateQuarantine/x.mkv")}
    with pytest.raises(Killed):
        lib.mgr._tracked(start, lambda w: None, ShareHealth(), threading.Event())
    mgr = lib.restart()
    (note,) = mgr.reconcile()
    assert "still where it was" in note and mgr.log.active() == [] and not mgr.log.unfinished()


@pytest.mark.parametrize("action", ["restore", "delete"])
def test_killed_during_restore_or_delete(lib, monkeypatch, action):
    assert lib.move().ok
    (e,) = lib.mgr.log.active()
    real = lib.mgr.log.append

    def append(rec):
        if rec["result"] == "ok":
            raise Killed()
        return real(rec)
    monkeypatch.setattr(lib.mgr.log, "append", append)
    with pytest.raises(Killed):
        (lib.mgr.restore if action == "restore" else lib.mgr.delete_permanently)([e])
    mgr = lib.restart()
    assert len(mgr.log.active()) == 1
    assert len(mgr.reconcile()) == 1
    assert mgr.log.active() == [] and os.path.exists(lib.bad) == (action == "restore")


def test_share_hangs_during_the_rename(lib, monkeypatch):
    """The call can't be stopped, and goes through when the server is back."""
    real, go = paths.rename, threading.Event()

    def slow(src, dst):
        go.wait(20)
        real(src, dst)
    monkeypatch.setattr(paths, "rename", slow)
    lib.s.io_timeout_s = 0.3
    r = lib.move()
    assert not r.ok and "checked again later" in r.message
    assert len(lib.mgr.log.unfinished()) == 1
    assert lib.mgr.reconcile(min_age_s=600) == []               # too early to call it failed
    assert lib.mgr.reconcile(min_age_s=0.001) == [] and len(lib.mgr.log.unfinished()) == 1      # and still stuck
    again = lib.move()
    assert not again.ok and "isn't confirmed" in again.message
    go.set()
    end = time.monotonic() + 10
    while os.path.exists(lib.bad) and time.monotonic() < end:
        time.sleep(0.02)
    assert "completed" in lib.mgr.reconcile()[0]
    assert [e.original for e in lib.mgr.log.active()] == [lib.bad]


def test_nfs_reports_an_error_although_the_rename_worked(lib, monkeypatch):
    real = paths.rename

    def rename(src, dst):
        real(src, dst)
        raise FileNotFoundError(2, "No such file or directory", src)
    monkeypatch.setattr(paths, "rename", rename)
    r = lib.move()
    assert r.ok and os.path.exists(r.dest)
    assert [e.original for e in lib.mgr.log.active()] == [lib.bad]


def test_cancel_during_a_rename_doesnt_lose_the_file(lib, monkeypatch):
    real, cancel = paths.rename, threading.Event()

    def rename(src, dst):
        cancel.set()
        time.sleep(0.3)
        real(src, dst)
    monkeypatch.setattr(paths, "rename", rename)
    (r,) = lib.mgr.quarantine(lib.plan(), cancel=cancel)
    assert r.ok and len(lib.mgr.log.active()) == 1


def test_interrupted_delete_on_an_unmounted_share_is_left_open(lib, monkeypatch):
    from dupdetect.engine import paths_posix as pp
    assert lib.move().ok
    (e,) = lib.mgr.log.active()
    lib.mgr.log.append({"action": "delete", "src": e.qpath, "qpath": e.qpath, "mount": e.mount, "result": "started"})
    os.rename(lib.root, lib.tmp / "away")
    monkeypatch.setattr(pp, "mount_table", lambda: [pp.Mount("/", "8:1", "/", "ext4", "/dev/sda1")])
    assert lib.mgr.reconcile() == [] and len(lib.mgr.log.active()) == 1


def nfs(monkeypatch):
    """NFS doesn't know "rename, but don't replace"."""
    import ctypes
    import errno

    from dupdetect.engine import paths_posix as pp

    def refuse(*a):
        ctypes.set_errno(errno.EINVAL)
        return -1
    monkeypatch.setattr(pp, "_renameat2", refuse)
    return pp


def test_restore_on_nfs_never_replaces_a_file(lib, monkeypatch):
    pp = nfs(monkeypatch)
    assert lib.move().ok and lib.move(SCOPE_FOLDER).ok is False
    (e,) = lib.mgr.log.active()
    mk(lib.bad, 1, SD, 77)
    # The look before the move is answered from an old cache: "nothing there".
    monkeypatch.setattr(pp, "exists", lambda p: p != lib.bad and os.path.lexists(p))
    monkeypatch.setattr(paths, "exists", pp.exists)
    r = lib.mgr.restore([e])[0]
    assert not r.ok and os.path.getsize(lib.bad) < 2 * MB and os.path.exists(e.qpath)
    os.remove(lib.bad)
    assert lib.mgr.restore([e])[0].ok and os.path.getsize(lib.bad) >= 4 * MB and not os.path.exists(e.qpath)


def test_filesystem_without_hard_links(lib, monkeypatch):
    nfs(monkeypatch)

    def link(*a, **k):
        raise PermissionError(1, "Operation not permitted")
    monkeypatch.setattr(os, "link", link)
    assert lib.move().ok
    (e,) = lib.mgr.log.active()
    mk(lib.bad, 1, SD, 77)
    assert not lib.mgr.restore([e])[0].ok
    os.remove(lib.bad)
    assert lib.mgr.restore([e])[0].ok


def test_killed_while_the_file_has_both_names(lib, monkeypatch):
    nfs(monkeypatch)
    real = os.unlink

    def unlink(p, *a, **k):
        if p == lib.bad:
            raise Killed()
        return real(p, *a, **k)
    monkeypatch.setattr(os, "unlink", unlink)
    with pytest.raises(Killed):
        lib.move()
    assert os.path.exists(lib.bad)
    monkeypatch.setattr(os, "unlink", real)
    assert "completed" in lib.restart().reconcile()[0]
    (e,) = lib.mgr.log.active()
    assert not os.path.exists(lib.bad) and lib.mgr.restore([e])[0].ok and os.path.exists(lib.bad)


@pytest.mark.parametrize("done", [True, False])
def test_nfs_error_while_removing_the_old_name(lib, monkeypatch, done):
    """The new name may be the only one left, so it is never removed."""
    nfs(monkeypatch)
    real, calls = os.unlink, []

    def unlink(p, *a, **k):
        if p == lib.bad and not calls:
            calls.append(p)
            if done:
                real(p)
            raise OSError(5, "Input/output error")
        return real(p, *a, **k)
    monkeypatch.setattr(os, "unlink", unlink)
    assert lib.move().ok and calls
    (e,) = lib.mgr.log.active()
    assert os.path.getsize(e.qpath) >= 4 * MB and not os.path.exists(lib.bad)


def test_refused_removal_of_the_old_name_is_undone(lib, monkeypatch):
    nfs(monkeypatch)
    real = os.unlink

    def unlink(p, *a, **k):
        if p == lib.bad:
            raise PermissionError(13, "Permission denied")
        return real(p, *a, **k)
    monkeypatch.setattr(os, "unlink", unlink)
    assert not lib.move().ok and os.stat(lib.bad).st_nlink == 1 and not lib.mgr.log.unfinished()


def test_file_never_lands_inside_a_quarantined_folder(lib):
    """Deleting the folder for good would delete that file too."""
    assert lib.move(SCOPE_FOLDER).ok
    mk(lib.bad, 5, SD, 8)                                       # downloaded again
    lib.result, lib.s = scan(lib.tmp, lib.root)
    assert lib.move().ok
    second, first = sorted(lib.mgr.log.active(), key=lambda e: e.kind == "folder")
    assert first.kind == "folder" and lib.mgr.delete_permanently([first])[0].ok
    assert lib.mgr.restore([second])[0].ok and os.path.getsize(lib.bad) >= 5 * MB


def test_share_missing_behind_the_mount_point_of_the_container(lib, monkeypatch):
    from dupdetect.engine import paths_posix as pp
    assert lib.move().ok
    (e,) = lib.mgr.log.active()
    lib.mgr.log.append({"action": "delete", "src": e.qpath, "qpath": e.qpath, "mount": e.mount, "fs": e.fs,
                        "qroot": e.qroot, "result": "started"})
    os.rename(lib.root, lib.tmp / "away")
    lib.root.mkdir()
    monkeypatch.setattr(pp, "mount_table", lambda: [pp.Mount("/", "0:1", "/", "overlay", "overlay"), pp.Mount(
        str(lib.root), "8:1", "/mnt/media", "ext4", "/dev/sda1")])
    assert quarantine.is_unmounted(e) and lib.mgr.reconcile() == [] and len(lib.mgr.log.active()) == 1
    assert "not mounted" in lib.mgr.restore([e])[0].message
    os.rmdir(lib.root)
    os.rename(lib.tmp / "away", lib.root)                       # back, but at another address
    assert not quarantine.is_unmounted(e) and len(lib.mgr.reconcile()) == 1
    assert lib.mgr.restore(lib.mgr.log.active())[0].ok and os.path.exists(lib.bad)


def test_new_file_at_the_old_place_after_an_interruption(lib, monkeypatch):
    real = lib.mgr.log.append

    def append(rec):
        if rec["result"] == "ok":
            raise Killed()
        return real(rec)
    monkeypatch.setattr(lib.mgr.log, "append", append)
    with pytest.raises(Killed):
        lib.move()
    mk(lib.bad, 1, SD, 9)
    mgr = lib.restart()
    assert "completed" in mgr.reconcile()[0]
    (e,) = mgr.log.active()
    mgr.log.append({"action": "restore", "src": e.qpath, "dest": e.original, "copied": False, "result": "started"})
    assert "still in quarantine" in mgr.reconcile()[0] and len(mgr.log.active()) == 1 and os.path.exists(lib.bad)


def test_not_moved_while_the_kept_copy_has_an_unconfirmed_move(lib):
    lib.mgr.log.append({"action": "quarantine", "src": lib.good, "dest": "/x", "result": "started"})
    r = lib.move()
    assert not r.ok and "copy to keep" in r.message and os.path.exists(lib.bad)


def test_deleting_a_large_folder_takes_time_and_can_be_stopped(lib, monkeypatch):
    for i in range(8):
        with open(os.path.join(os.path.dirname(lib.bad), f"{i}.jpg"), "w") as f:
            f.write("x")
    os.symlink("/nowhere", os.path.join(os.path.dirname(lib.bad), "link"))
    os.symlink("/tmp", os.path.join(os.path.dirname(lib.bad), "folder link"))
    assert lib.move(SCOPE_FOLDER).ok
    (e,) = lib.mgr.log.active()
    real, cancel, done = os.unlink, threading.Event(), []

    def slow(*a, **k):
        time.sleep(0.1)
        done.append(a)
        if len(done) == 3:
            cancel.set()
        return real(*a, **k)
    monkeypatch.setattr(os, "unlink", slow)
    lib.s.io_timeout_s = 0.5
    r = lib.mgr.delete_permanently([e], cancel=cancel)[0]
    assert not r.ok and "halfway" in r.message and len(lib.mgr.log.active()) == 1 and len(done) == 3
    r = lib.mgr.delete_permanently([e])[0]
    assert r.ok and not os.path.exists(e.qpath) and not lib.mgr.log.active() and os.path.isdir("/tmp")


def test_subtitles_wait_for_their_video(lib):
    srt = os.path.splitext(lib.bad)[0] + ".en.srt"
    with open(srt, "w") as f:
        f.write("x")
    lib.result, lib.s = scan(lib.tmp, lib.root)
    assert lib.move().ok and not os.path.exists(srt)
    mk(lib.bad, 1, SD, 77)
    video, sub = lib.mgr.restore(lib.mgr.log.active())
    assert not video.ok and not sub.ok and "video itself" in sub.message and not os.path.exists(srt)


def test_shared_subtitles_stay_with_the_copy_that_stays(tmp_path, monkeypatch):
    """Heat.mp4 and Heat.mkv in one folder, for example after a conversion."""
    root = tmp_path / "nas"
    add_mount(monkeypatch, root)
    d = root / "Movies" / "Heat (1995)"
    a, b = mk(d / "Heat (1995).mp4", 4, SD, 1), mk(d / "Heat (1995).mkv", 9, HD, 2)
    for n in (".en.srt", ".nfo"):
        (d / f"Heat (1995){n}").write_text("x")
    result, _ = scan(tmp_path, root)
    for p in (a, b):
        (item,) = build_plan([pick(result, p)], result.folders).items
        assert [e.src for e in item.entries] == [p]
    both = build_plan([pick(result, a), pick(result, b)], result.folders, allow_all_copies=True)
    srcs = [e.src for i in both.items for e in i.entries]
    assert len(srcs) == len(set(srcs)) == 4


def test_whole_folder_ticked_for_two_copies_in_it(tmp_path, monkeypatch):
    root = tmp_path / "nas"
    add_mount(monkeypatch, root)
    mk(root / "Movies" / "Heat (1995)" / "Heat (1995).mkv", 9, HD, 1)
    two = [mk(root / "Movies" / "Heat.1995" / f"Heat.1995.{n}.mkv", 3 + n, SD, 5 + n) for n in (1, 2)]
    result, s = scan(tmp_path, root)
    picks = [pick(result, p) for p in two]
    for p in picks:
        p.scope = SCOPE_FOLDER
    plan = build_plan(picks, result.folders)
    assert len(plan.items) == 1 and len(plan.notes) == 1 and not plan.problems
    assert QuarantineManager(s, ActionLog(str(tmp_path / "logs"))).quarantine(plan)[0].ok
    assert not any(map(os.path.exists, two))


def test_different_episodes_are_not_copies(tmp_path):
    for n in (1, 2, 3):
        mk(tmp_path / "m" / "TV" / "Show.S01E01-E03.1080p" / f"Show.S01E0{n}.mkv", 5 + n, HD, n)
    for n, half in enumerate("ab"):
        mk(tmp_path / "m" / "TV" / "Other" / "Season 01" / f"Other - S01E05{half}.mkv", 5 + n, HD, 7 + n)
    result, _ = scan(tmp_path, tmp_path / "m")
    assert all("parts" in g.flags for g in result.groups) and len(result.groups) <= 1
    assert all(c.suggestion is None for g in result.groups for c in g.copies)


def test_cut_off_file_is_no_reason_to_remove_the_whole_one(tmp_path):
    """Its header still promises the best picture and the full runtime."""
    a = mk(tmp_path / "m" / "Heat (1995)" / "Heat (1995).mkv", 5, SD, 1)
    b = mk(tmp_path / "m" / "Heat.1995.1080p" / "Heat.1995.1080p.mkv", 20, HD, 2)
    result, _ = scan(tmp_path, tmp_path / "m")
    assert {c.video.path: c.suggestion for c in result.groups[0].copies} == {a: "DELETE", b: "KEEP"}
    os.truncate(b, 7 * MB)
    result, _ = scan(tmp_path, tmp_path / "m")
    (g,) = result.groups
    assert "truncated" in g.flags and all(c.suggestion is None for c in g.copies)


def test_titles_of_episodes():
    from dupdetect.engine.grouping import titles_differ
    assert titles_differ("Amazon Women in the Mood", "The Honking")
    for a, b in (("Pilot", "Pilot Part 1"), ("Episode 7", "Exodus"), (None, "Exodus"), ("The One With the Dog", "One with the Dog"),
                 ("Resurrection 'F'", "Resurrection F"), ("TBA", "The Honking"), ("Colour", "Color")):
        assert not titles_differ(a, b), (a, b)


def test_old_bitrate_of_a_reencoded_file_is_not_believed():
    from dupdetect.engine import ranking
    from dupdetect.engine.models import MediaFacts, VideoFile

    def video(name, size, video_bitrate):
        v = VideoFile(path=f"/m/{name}.mkv", size=size, mtime_ns=0, root="/m")
        v.media = MediaFacts(duration_s=1000, width=1920, height=1080, codec="HEVC", video_bitrate=video_bitrate,
                             overall_bitrate=size * 8 // 1000, audio_tracks=1)
        return v
    shrunk, better = video("a", 400_000_000, 10_000_000), video("b", 800_000_000, 6_000_000)
    assert shrunk.media.bitrate == 3_200_000
    assert ranking.compare(shrunk, better) == (-1, "bitrate")


def test_short_episodes_are_compared(tmp_path):
    for i, (name, size) in enumerate((("TV/Show/Season 01/Show - S01E01", 7), ("TV/Show.S01E01.720p", 6),
                                      ("Movies/Heat (1995)", 7), ("Movies/Heat.1995.720p", 6),
                                      ("TV/Show/Season 01/Show - S01E02", 3), ("TV/Show.S01E02.720p", 3))):
        mk(tmp_path / "m" / f"{name}.mkv", size, SD, i)
    result, _ = scan(tmp_path, tmp_path / "m", min_video_mb=100)
    assert [g.title for g in result.groups] == ["Show S01E01"]


def test_listing_many_folders_is_fast(tmp_path):
    for i in range(4000):
        (tmp_path / f"{i}").mkdir()
    t = time.monotonic()
    r = walk([str(tmp_path)], workers=8, timeout=5, retries=0, skip_names=set(), cancel=threading.Event())
    assert len(r.dirs) == 4001 and time.monotonic() - t < 8


@pytest.mark.parametrize("which", ["good", "bad"])
def test_not_moved_while_fileflows_replaces_a_copy(lib, which):
    p = getattr(lib, which)
    mk(os.path.splitext(p)[0] + ".mkv.fftemp", 1, SD, 9)
    r = lib.move()
    assert not r.ok and "FileFlows" in r.message and os.path.exists(lib.bad)


def test_given_up_calls_are_counted():
    from dupdetect.engine.ioutil import IOTimeout, run_io, stuck_calls
    go = threading.Event()
    with pytest.raises(IOTimeout):
        run_io(lambda w: go.wait(10), stall_timeout=0.1)
    assert stuck_calls() == 1
    go.set()
    end = time.monotonic() + 5
    while stuck_calls() and time.monotonic() < end:
        time.sleep(0.01)
    assert stuck_calls() == 0


def test_half_written_log_line(lib):
    assert lib.move().ok
    with open(lib.mgr.log.jsonl, "a") as f:
        f.write('{"id": "x", "action": "quar')              # power cut while writing
    mgr = lib.restart()
    (e,) = mgr.log.active()
    assert mgr.restore([e])[0].ok
    assert lib.restart().log.active() == []


def test_exists_raises_when_the_share_cant_tell(monkeypatch):
    def broken(p):
        raise OSError(5, "Input/output error")
    monkeypatch.setattr(os, "lstat", broken)
    with pytest.raises(OSError):
        paths.exists("/x")


def test_locked_cache_is_not_thrown_away(tmp_path, monkeypatch):
    import sqlite3
    db = str(tmp_path / "c.sqlite")
    Cache(db).close()

    def locked(self):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(Cache, "_open", locked)
    with pytest.raises(sqlite3.OperationalError):
        Cache(db)
    assert os.listdir(tmp_path) == ["c.sqlite"]


def test_quarantine_folder_name_cant_leave_the_share():
    for bad in ("", " ", ".", "..", "../x", "a/b", "a\\b", None, 5):
        assert Settings.from_dict({"quarantine_folder_name": bad}).quarantine_folder_name == "_DuplicateQuarantine"
    for good in ("_Q", ".dupes", "My Quarantine"):
        assert Settings.from_dict({"quarantine_folder_name": good}).quarantine_folder_name == good


# --- Working from an index ------------------------------------------------------------------------------

def shape(result):
    return [(g.title, sorted(g.badges), [(c.video.path, c.suggestion, c.reason) for c in g.copies])
            for g in result.groups], [(p.folder, p.other, p.relation, p.suggest) for p in result.folder_pairs]


def test_partial_listing_gives_the_same_result_as_a_full_scan(library, tmp_path):
    root, n = library
    top = os.path.join(root, "Movies")
    roots = [top, os.path.join(root, "TV")]
    cache = Cache(str(tmp_path / "c.sqlite"))
    full = Scanner(Settings(), cache).run(roots)
    dirs = Scanner(Settings(), cache).list_folders(roots).dirs
    part = os.path.dirname(n["matrix_1080"])
    listed = Scanner(Settings(), cache).list_folders([(part, top)])
    assert set(listed.dirs) == {k for k in dirs if paths.is_same_or_within(k, part)}
    assert all(d.root == top for d in listed.dirs.values())
    dirs.update(listed.dirs)
    again = Scanner(Settings(), cache).analyse(roots, dirs)
    cache.close()
    assert shape(again) == shape(full) and again.stats["media_read"] == 0


def test_walk_tells_gone_from_unreadable(tmp_path):
    (tmp_path / "here").mkdir()
    r = walk([(str(tmp_path / "here"), str(tmp_path)), (str(tmp_path / "gone"), str(tmp_path))], workers=2, timeout=5,
             retries=0, skip_names=set(), cancel=threading.Event())
    assert r.gone == [str(tmp_path / "gone")] and r.failed == [] and len(r.dirs) == 1


def test_dead_share_is_given_up_on(tmp_path, monkeypatch):
    """Not a timeout for each of thousands of folders."""
    from dupdetect.engine import walker
    for i in range(60):
        (tmp_path / f"d{i}").mkdir()
    real = walker._list_dir

    def listing(p, root, w):
        if p != str(tmp_path):
            raise OSError(5, "Input/output error")
        return real(p, root, w)
    monkeypatch.setattr(walker, "_list_dir", listing)
    monkeypatch.setattr(paths, "probe_share", lambda root: False)
    cancel = threading.Event()
    r = walk([str(tmp_path)], workers=2, timeout=5, retries=0, skip_names=set(), cancel=cancel,
             health=ShareHealth(cancel))
    assert len(r.failed) == 60 and len(r.errors) < 12 and not r.gone