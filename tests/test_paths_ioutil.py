import threading
import time

import pytest

from dupdetect.engine import paths, paths_win
from dupdetect.engine.ioutil import Cancelled, IOTimeout, ShareHealth, describe_error, run_io, run_io_retry


def test_long_path_forms():
    assert paths_win.to_long("C:\\x\\y.mkv") == "\\\\?\\C:\\x\\y.mkv"
    assert paths_win.to_long("\\\\server\\share\\x.mkv") == "\\\\?\\UNC\\server\\share\\x.mkv"
    assert paths_win.to_display("\\\\?\\UNC\\server\\share\\x.mkv") == "\\\\server\\share\\x.mkv"
    assert paths_win.to_display("\\\\?\\Z:\\x.mkv") == "Z:\\x.mkv"


def test_normalize():
    assert paths_win.normalize("//server/share/Movies/") == "\\\\server\\share\\Movies"
    assert paths_win.normalize('"Z:\\Movies\\"') == "Z:\\Movies"
    assert paths_win.normalize("Z:") == "Z:\\"
    assert paths_win.normalize("file://server/share/Movies") == "\\\\server\\share\\Movies"
    assert paths_win.normalize("\\\\?\\UNC\\server\\share\\a\\..\\b") == "\\\\server\\share\\b"


def test_share_root_and_quarantine_dest():
    p = "\\\\server\\movies\\Action\\Matrix (1999)\\movie.mkv"
    assert paths_win.share_root(p) == "\\\\server\\movies\\"
    assert paths_win.quarantine_dest(p, "_DuplicateQuarantine") == \
        "\\\\server\\movies\\_DuplicateQuarantine\\Action\\Matrix (1999)\\movie.mkv"
    assert paths_win.quarantine_dest("Z:\\Movies\\x.mkv", "_DuplicateQuarantine") == "Z:\\_DuplicateQuarantine\\Movies\\x.mkv"
    assert paths_win.quarantine_dest(p, "_Q", "D:\\Quarantine") == "D:\\Quarantine\\server_movies\\Action\\Matrix (1999)\\movie.mkv"


def test_is_within_is_case_insensitive():
    assert paths_win.is_within("\\\\S\\M\\a\\b.mkv", "\\\\s\\m\\A")
    assert not paths_win.is_within("\\\\s\\m\\Ab\\b.mkv", "\\\\s\\m\\A")
    assert not paths_win.is_within("\\\\s\\m\\A", "\\\\s\\m\\A")


def test_run_io_returns_and_raises():
    assert run_io(lambda w: 42, stall_timeout=5) == 42
    with pytest.raises(ZeroDivisionError):
        run_io(lambda w: 1 / 0, stall_timeout=5)


def test_stall_timeout_fires_quickly():
    t = time.monotonic()
    with pytest.raises(IOTimeout):
        run_io(lambda w: time.sleep(10), stall_timeout=0.3)
    assert time.monotonic() - t < 2


def test_progress_ticks_keep_a_slow_call_alive():
    def slow(w):
        for _ in range(8):
            time.sleep(0.1)
            w.tick()
        return "done"
    assert run_io(slow, stall_timeout=0.3) == "done"


def test_cancel_is_immediate():
    cancel = threading.Event()
    threading.Timer(0.2, cancel.set).start()
    t = time.monotonic()
    with pytest.raises(Cancelled):
        run_io(lambda w: time.sleep(10), stall_timeout=30, cancel=cancel)
    assert time.monotonic() - t < 1


def test_retry_once_on_transient_error():
    calls = []

    def flaky(w):
        calls.append(1)
        if len(calls) == 1:
            e = OSError("blip")
            e.winerror = 64
            raise e
        return "ok"
    assert run_io_retry(flaky, stall_timeout=5, retries=1, delay=0.01) == "ok"
    assert len(calls) == 2


def test_no_retry_on_permanent_error():
    calls = []

    def missing(w):
        calls.append(1)
        raise FileNotFoundError("gone")
    with pytest.raises(FileNotFoundError):
        run_io_retry(missing, stall_timeout=5, retries=1, delay=0.01)
    assert len(calls) == 1


def test_share_marked_down_after_repeated_network_failures(monkeypatch):
    monkeypatch.setattr(paths, "probe_share", lambda root: False)
    h = ShareHealth(probe_timeout=1, threshold=2)
    p = "\\\\nonexistent-server-xyz\\share\\a.mkv"
    e = OSError("lost")
    e.winerror = 64
    h.record_failure(p, e)
    h.record_failure(p, e)
    with pytest.raises(OSError):
        h.check("\\\\nonexistent-server-xyz\\share\\b.mkv")


def test_describe_error():
    e = OSError("x")
    e.winerror = 32
    assert "locked" in describe_error(e)
    e.winerror = 5
    assert "Permission denied" in describe_error(e)
    e.winerror = 64
    assert "disconnected" in describe_error(e)
