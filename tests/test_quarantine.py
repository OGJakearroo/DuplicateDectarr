"""Quarantine, restore and delete against a fresh fake library (local disk).

The real share-root behaviour over SMB is covered by test_unc.py.
"""
import ctypes
import os
from ctypes import wintypes

import pytest

import make_fixtures
from dupdetect.engine import paths, quarantine
from dupdetect.engine.cache import Cache
from dupdetect.engine.config import Settings
from dupdetect.engine.quarantine import (SCOPE_FILE, SCOPE_FOLDER, ActionLog, QuarantineManager, Selection,
                                         build_plan, folder_scope_check)
from dupdetect.engine.scanner import Scanner


@pytest.fixture
def lib(tmp_path):
    root = tmp_path / "lib"
    named = make_fixtures.build(str(root))
    s = Settings(quarantine_override=str(tmp_path / "Q"))
    cache = Cache(str(tmp_path / "cache.sqlite"))
    result = Scanner(s, cache).run([str(root / "Movies"), str(root / "TV")])
    cache.close()
    log = ActionLog(str(tmp_path / "logs"))
    return result, named, s, log, tmp_path


def find(result, path):
    for g in result.groups:
        for i, c in enumerate(g.copies):
            if paths.key(c.video.path) == paths.key(path):
                return g, i
    raise KeyError(path)


def exists(p):
    return os.path.exists(paths.to_long(p))


def test_block_quarantining_every_copy(lib):
    result, n, s, log, _ = lib
    g, _ = find(result, n["blade_dc"])
    sels = [Selection(g, i) for i in range(len(g.copies))]
    plan = build_plan(sels, result.folders)
    assert plan.problems and not plan.items
    plan = build_plan(sels, result.folders, allow_all_copies=True)
    assert not plan.problems and len(plan.items) == 2


def test_whole_folder_only_when_folder_has_no_other_videos(lib):
    result, n, *_ = lib
    g, i = find(result, n["matrix_1080"])          # Matrix (1999)/ has movie.mkv + an ignored trailer
    assert folder_scope_check(g, i, result.folders)[0]
    g, i = find(result, n["matrix_720"])           # has an ignored Sample/ subfolder
    assert folder_scope_check(g, i, result.folders)[0]
    g, i = find(result, n["bb_s01e02_sxe"])        # Season 01/ holds other episodes
    ok, why = folder_scope_check(g, i, result.folders)
    assert not ok and "other video" in why
    g, i = find(result, n["fast_and"])             # directly in the scan root
    assert not folder_scope_check(g, i, result.folders)[0]


def test_quarantine_restore_after_restart_and_delete(lib):
    result, n, s, log, tmp = lib
    g, i720 = find(result, n["matrix_720"])
    _, igarbled = find(result, n["matrix_garbled"])
    _, i1080 = find(result, n["matrix_1080"])
    plan = build_plan([Selection(g, i720, SCOPE_FOLDER), Selection(g, igarbled, SCOPE_FILE),
                       Selection(g, i1080, SCOPE_FILE)], result.folders)
    assert not plan.problems
    folder_720 = paths.parent(n["matrix_720"])
    assert plan.items[0].entries[0].src == folder_720
    # file + extras: movie.mkv, movie.nfo and movie.en.srt; poster.jpg/fanart.jpg stay.
    srcs_1080 = {paths.name(e.src) for e in plan.items[2].entries}
    assert srcs_1080 == {"movie.mkv", "movie.nfo", "movie.en.srt"}

    mgr = QuarantineManager(s, log)
    results = mgr.quarantine(plan)
    assert all(r.ok for r in results), [r.message for r in results if not r.ok]
    assert not exists(folder_720) and not exists(n["matrix_garbled"]) and not exists(n["matrix_1080"])
    assert exists(paths.join(paths.parent(n["matrix_1080"]), "poster.jpg"))
    for r in results:
        assert exists(r.dest)
        assert paths.is_within(r.dest, str(tmp / "Q"))
        # original relative structure kept
        assert r.dest.endswith(paths.rel_to_share(r.path))

    # "Restart": a new log object reading the same file.
    log2 = ActionLog(str(tmp / "logs"))
    active = log2.active()
    assert {paths.key(e.original) for e in active} == {paths.key(r.path) for r in results}
    restore = [e for e in active if paths.key(e.original) in (paths.key(folder_720), paths.key(n["matrix_garbled"]))]
    rr = QuarantineManager(s, log2).restore(restore)
    assert all(r.ok for r in rr)
    assert exists(n["matrix_720"]) and exists(n["matrix_garbled"])
    assert exists(paths.join(folder_720, "Sample", "sample-the.matrix.1999.720p.mkv"))

    # Permanently delete the rest.
    left = log2.active()
    assert {paths.key(e.original) for e in left} == {paths.key(e.src) for e in plan.items[2].entries}
    dr = QuarantineManager(s, log2).delete_permanently(left)
    assert all(r.ok for r in dr)
    assert log2.active() == []
    assert not exists(n["matrix_1080"])
    actions = [(r["action"], r["result"]) for r in log2.records()]
    assert actions.count(("quarantine", "ok")) == 5
    assert actions.count(("restore", "ok")) == 2
    assert actions.count(("delete", "ok")) == 3
    rec = next(r for r in log2.records() if r["action"] == "quarantine" and r["kind"] == "video"
               and paths.key(r["src"]) == paths.key(n["matrix_garbled"]))
    assert rec["hash"] and rec["size"] == os.path.getsize(paths.to_long(n["matrix_garbled"]))
    assert os.path.exists(os.path.join(str(tmp / "logs"), "actions.log"))


def test_restore_refuses_to_overwrite(lib):
    result, n, s, log, _ = lib
    g, i = find(result, n["rocky_digit"])
    mgr = QuarantineManager(s, log)
    assert all(r.ok for r in mgr.quarantine(build_plan([Selection(g, i)], result.folders)))
    with open(paths.to_long(n["rocky_digit"]), "wb") as f:
        f.write(b"new file in the old place")
    (r,) = mgr.restore(log.active())
    assert not r.ok and "not overwritten" in r.message
    assert len(log.active()) == 1


def _lock(path):
    """Open a file with no sharing, like a media player or a running copy would."""
    CreateFileW = ctypes.windll.kernel32.CreateFileW
    CreateFileW.restype = wintypes.HANDLE
    h = CreateFileW(paths.to_long(path), 0x80000000, 0, None, 3, 0x80, None)
    assert h != wintypes.HANDLE(-1).value
    return h


@pytest.mark.skipif(not paths.WINDOWS, reason="Linux moves files that are open in another program")
def test_locked_file_is_reported_and_others_continue(lib):
    result, n, s, log, _ = lib
    g, i_lock = find(result, n["inception_720"])
    g2, i_ok = find(result, n["amelie_720"])
    h = _lock(n["inception_720"])
    try:
        res = QuarantineManager(s, log).quarantine(
            build_plan([Selection(g, i_lock), Selection(g2, i_ok)], result.folders))
    finally:
        ctypes.windll.kernel32.CloseHandle(h)
    by = {paths.key(r.path): r for r in res}
    assert not by[paths.key(n["inception_720"])].ok
    assert "locked" in by[paths.key(n["inception_720"])].message
    assert by[paths.key(n["amelie_720"])].ok
    assert exists(n["inception_720"])
    failed = [r for r in log.records() if r["result"] == "failed"]
    assert failed and "locked" in failed[0]["error"]


def test_missing_file_is_reported(lib):
    result, n, s, log, _ = lib
    g, i = find(result, n["rocky_digit"])
    os.remove(paths.to_long(n["rocky_digit"]))
    (r,) = QuarantineManager(s, log).quarantine(build_plan([Selection(g, i)], result.folders))
    assert not r.ok and "not found" in r.message.lower()


def test_long_target_refused_by_server_uses_short_fallback(lib, monkeypatch):
    """Windows SMB servers refuse renames to ~540+ char targets with "access denied"."""
    result, n, s, log, tmp = lib
    real_rename = paths.rename
    monkeypatch.setattr(quarantine, "LONG_TARGET", 200)

    def picky_rename(src, dst):
        if len(dst) > 200 and "_long-paths" not in dst:
            raise PermissionError(13, "Access is denied")
        return real_rename(src, dst)

    monkeypatch.setattr(paths, "rename", picky_rename)
    g, i = find(result, n["inception_long"])
    mgr = QuarantineManager(s, log)
    res = mgr.quarantine(build_plan([Selection(g, i)], result.folders))
    assert all(r.ok for r in res), [r.message for r in res]
    assert all(f"{paths.SEP}_long-paths{paths.SEP}" in r.dest for r in res)
    assert not exists(n["inception_long"])
    (video,) = [r for r in res if r.path == n["inception_long"]]
    assert paths.name(video.dest) == "Inception (2010).mkv"
    monkeypatch.setattr(paths, "rename", real_rename)
    rr = QuarantineManager(s, ActionLog(log.folder)).restore(log.active())
    assert all(r.ok for r in rr)
    assert exists(n["inception_long"])


def test_folder_containing_a_kept_copy_is_blocked(lib):
    result, n, *_ = lib
    g, i = find(result, n["bb_s01e02_x"])
    plan = build_plan([Selection(g, i, SCOPE_FOLDER)], result.folders)
    assert plan.problems  # Season 1 holds other episodes
