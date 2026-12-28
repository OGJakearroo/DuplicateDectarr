import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))


@pytest.fixture(autouse=True)
def _isolated_app_data(tmp_path, monkeypatch):
    """Never touch the real app data folder from tests."""
    monkeypatch.setenv("DUPDETECT_DATA_DIR", str(tmp_path / "appdata"))


@pytest.fixture(autouse=True)
def _fake_shares(monkeypatch):
    """Linux: the name tests use /nas/media etc. Pretend those are mounted shares."""
    if sys.platform == "win32":
        return
    from dupdetect.engine import paths_posix as pp
    real = pp.mount_table
    fake = [pp.Mount(f"/nas/{s}", f"0:9{i}", "/", "cifs", f"//nas/{s}")
            for i, s in enumerate(("media", "Torrents", "tv"))]
    monkeypatch.setattr(pp, "mount_table", lambda: real() + fake)


@pytest.fixture(scope="session")
def library(tmp_path_factory):
    """The fake library from tools/make_fixtures.py, built once per test session."""
    import make_fixtures
    dest = tmp_path_factory.mktemp("library")
    named = make_fixtures.build(str(dest))
    return str(dest), named
