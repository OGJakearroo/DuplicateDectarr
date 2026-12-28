"""The server, through its HTTP API, with stand-ins for Radarr and Sonarr."""
import http.server
import json
import os
import re
import threading
import time
import urllib.parse

import pytest
from fakemkv import FakeVideo
from test_linux import HD, SD, add_mount, mk

from dupdetect.engine import paths, walker
from dupdetect.server import arr
from dupdetect.server.jobs import Runner
from dupdetect.engine.ioutil import Cancelled
from dupdetect.server.library import Library, _distinct, _names_of, parse_folders
from dupdetect.server.store import Config
from dupdetect.server.web import create_app

H = {"X-Requested-With": "dupdetect"}
OLD = time.time() - 86400


def old(path):
    """A file that was finished yesterday."""
    os.utime(path, (OLD, OLD))
    return path


class Server:
    def __init__(self, tmp_path):
        self.tmp, self.root = tmp_path, tmp_path / "nas"
        self.conf = tmp_path / "config"
        self.conf.mkdir(exist_ok=True)
        self.scan = [], []
        self.start()

    def start(self):
        self.cfg = Config(str(self.conf))
        if not self.cfg.data["engine"]:
            self.cfg.update(lambda d: d.update(engine={"min_video_mb": 1, "io_timeout_s": 5}))
        self.lib = Library(self.cfg, str(self.conf), *self.scan)
        self.runner = Runner(self.lib.index, lambda: None, lambda: None)
        self.web = create_app(self.cfg, self.lib, self.runner).test_client()
        self.key = {"X-Api-Key": self.cfg.data["auth"]["api_key"]}
        self.runner.start()
        self.wait(self.runner.submit("startup", "Start", self.lib.startup).id)

    def restart(self):
        assert self.runner.stop(10)
        self.lib.close()
        self.start()

    def get(self, url, code=200):
        r = self.web.get("/api/v1/" + url, headers=self.key)
        assert r.status_code == code, r.get_json()
        return r.get_json()

    def post(self, url, body=None, code=202, method="post"):
        r = getattr(self.web, method)("/api/v1/" + url, headers=self.key, json=body or {})
        assert r.status_code == code, r.get_json()
        return r.get_json()

    def wait(self, job_id, state="done"):
        j = self.runner.find(job_id)
        assert j.done.wait(20), "job didn't finish"
        assert j.state == state, j.message
        return j

    def check(self, state="done"):
        return self.wait(self.post("check")["id"], state)

    def folders(self, *names, protected=()):
        def text(which):
            return ",".join(str(self.root / n) for n in which)
        self.scan = self.lib.scan, self.lib.protected = parse_folders(text(names), text(protected), str(self.conf))
        return self.check()

    def groups(self, **q):
        return self.get("groups?" + urllib.parse.urlencode(q))["groups"]

    def fixing(self, ids, state="done", **how):
        """What the page does: look at what the titles need, and agree."""
        plans = {r["id"]: r["plan"] for g in self.post("untracked/plan", {"ids": ids}, 200)["groups"] for r in g["rows"]}
        return self.wait(self.post("untracked/fix", {"plans": plans, **how})["id"], state)

    def copy(self, path):
        return next(c for g in self.groups() for c in g["copies"] if c["path"] == str(path))

    def move(self, *files, code=202, **more):
        body = {"copies": [{"copy": self.copy(p)["id"]} for p in files], **more}
        r = self.post("quarantine", body, code)
        return self.wait(r["id"]) if code == 202 else r


@pytest.fixture
def srv(tmp_path, monkeypatch):
    root = tmp_path / "nas"
    add_mount(monkeypatch, root)
    s = Server(tmp_path)
    s.good = old(mk(root / "Movies" / "Heat (1995)" / "Heat (1995).mkv", 9, HD, 1))
    s.bad = old(mk(root / "Movies" / "Heat.1995.720p" / "Heat.1995.720p.mkv", 4, SD, 2))
    old(mk(root / "TV" / "Show" / "Season 01" / "Show - S01E01.mkv", 5, HD, 3))
    yield s
    s.runner.stop(10)


# --- login ------------------------------------------------------------------------------------------

ME = {"username": "Jo", "password": "correct horse"}
L = {**H, "X-Page-Key": ""}         # what the login page sends


def set_up(srv, **more):
    return srv.web.post("/api/v1/setup", headers=H, json={**ME, "code": srv.web.application.setup_code, **more})


def page(r):
    """What our own page sends along with the cookie."""
    return {**H, "X-Page-Key": r.get_json()["key"]}


def cookie_of(r):
    return r.headers["Set-Cookie"].split(";")[0].split("=", 1)[1]


def test_nothing_works_before_login(srv):
    c = srv.web
    assert c.get("/ping").get_json() == {"status": "OK"}
    assert c.get("/api/v1/session").get_json()["setup"] is True
    for rule in srv.web.application.url_map.iter_rules():
        url = rule.rule.replace("<job_id>", "x").replace("<gid>", "x").replace("<cid>", "x")
        if not url.startswith("/api/") or url.split("/")[-1] in ("session", "setup", "login"):
            continue
        for m in rule.methods - {"HEAD", "OPTIONS"}:
            assert c.open(url, method=m, headers=H, json={}).status_code == 401, (m, url)


def test_setup_login_and_logout(srv):
    c, me = srv.web, ME
    assert set_up(srv, password="short").status_code == set_up(srv, username="\ud800").status_code == 400
    r = set_up(srv)
    cookie, key = r.headers["Set-Cookie"], page(r)
    assert r.status_code == 200 and "HttpOnly" in cookie and "SameSite=Strict" in cookie and "Secure" not in cookie
    assert c.get("/api/v1/status", headers=key).status_code == 200
    assert c.get("/api/v1/session", headers=key).get_json()["user"] == "Jo"
    assert set_up(srv).status_code == 403       # only once
    stored = (srv.conf / "config.json").read_text()
    assert "correct horse" not in stored and os.stat(srv.conf / "config.json").st_mode & 0o077 == 0
    srv.restart()
    c2 = srv.web
    c2.set_cookie("dupdetect_session", cookie_of(r))
    assert c2.get("/api/v1/status", headers=key).status_code == 200             # still logged in after an update
    assert c2.get("/api/v1/status").status_code == 401                          # the cookie alone, as another app on this server gets it
    assert c2.get("/api/v1/session").get_json()["user"] is None
    c2.post("/api/v1/logout", headers=key)
    assert c2.get("/api/v1/status", headers=key).status_code == 401
    assert c2.post("/api/v1/login", headers=L, json={**me, "password": "wrong"}).status_code == 401
    r = c2.post("/api/v1/login", headers={**L, "X-Forwarded-Proto": "https"}, json={**me, "username": "jo"})
    assert r.status_code == 200 and "Secure" in r.headers["Set-Cookie"]
    r = c2.post("/api/v1/login", headers=H, json=me)            # a tab that was still open during the update
    assert r.status_code == 400 and "Reload" in r.get_json()["error"]


def test_login_while_the_password_changes(srv, monkeypatch):
    from dupdetect.server import web
    set_up(srv)
    real = web.check_password_hash

    def slow(stored, pw):
        good = real(stored, pw)
        srv.cfg.update(lambda c: c["auth"].update(password=web.generate_password_hash("a new one")))
        return good
    monkeypatch.setattr(web, "check_password_hash", slow)
    r = srv.web.post("/api/v1/login", headers=L, json=ME)
    assert r.status_code == 401 and "Set-Cookie" not in r.headers


def test_setup_code_is_shown_at_every_log_level(tmp_path, caplog):
    import logging
    caplog.set_level(logging.CRITICAL, "dupdetect")
    s = Server(tmp_path)
    assert any(s.web.application.setup_code in r.getMessage() for r in caplog.records)
    s.runner.stop(10)


def test_only_who_reads_the_log_can_create_the_login(tmp_path, caplog):
    s = Server(tmp_path)
    (line,) = [r.getMessage() for r in caplog.records if "set-up code" in r.getMessage()]
    assert line.endswith(s.web.application.setup_code)
    codes = [set_up(s, code=c).status_code for c in (None, "", 5, "\ud800", "0000-0000", "0000-0001")]
    assert codes == [403] * 5 + [429] and not s.cfg.data["auth"]["password"]
    r = s.web.post("/api/v1/setup", headers=H, json={**ME, "code": f" {s.web.application.setup_code.upper()} "}, environ_base={"REMOTE_ADDR": "10.0.0.9"})
    assert r.status_code == 200
    caplog.clear()
    s.restart()
    assert not any("set-up code" in x.getMessage() for x in caplog.records)
    s.runner.stop(10)


def test_new_api_key(srv):
    old_key, first = srv.key["X-Api-Key"], page(set_up(srv))
    assert srv.cfg.data["auth"]["api_key"] != old_key           # whoever was here before the set-up is out
    srv.get("status", 401)
    srv.key = {"X-Api-Key": srv.cfg.data["auth"]["api_key"]}
    srv.get("status")
    assert srv.web.post("/api/v1/apikey", headers=first, json={"current": "nope"}).status_code == 403
    r = srv.web.post("/api/v1/apikey", headers=first, json={"current": ME["password"]})
    srv.get("status", 401)
    assert srv.web.get("/api/v1/status", headers=first).status_code == 401
    assert srv.web.get("/api/v1/status", headers=page(r)).status_code == 200
    assert srv.web.get("/api/v1/status", headers={"X-Api-Key": r.get_json()["api_key"]}).status_code == 200


def test_broken_requests_dont_get_into_the_log(srv, caplog):
    set_up(srv)
    c = srv.web
    assert c.post("/x%0Afake%20line", headers={**H, "Origin": "http://["}).status_code == 403
    assert c.post("/api/v1/login", headers={**L, "Content-Type": "application/json"}, data="[" * 200_000).status_code == 400
    assert c.post("/api/v1/login", headers=L, json={**ME, "password": "\ud800"}).status_code == 401
    assert c.post("/api/v1/login", headers=L, json={**ME, "username": "\ud800"}).status_code == 401
    assert not [r for r in caplog.records if r.exc_info]


def test_log_lines_cant_be_faked():
    pytest.importorskip("fcntl")
    import logging
    from dupdetect.server.__main__ import OneLine
    r = logging.LogRecord("x", logging.INFO, "", 0, "Moved %s", ("a\n2026 INFO fake\x1b[2J.mkv",), None)
    assert OneLine("%(message)s").format(r) == r"Moved a\n2026 INFO fake\x1b[2J.mkv"


def test_password_guessing_is_slowed_down(srv):
    me = ME
    set_up(srv)
    codes = [srv.web.post("/api/v1/login", headers=L, json={**me, "password": "x" * 8}).status_code for _ in range(7)]
    assert codes == [401] * 5 + [429] * 2
    r = srv.web.post("/api/v1/login", headers=L, json=me, environ_base={"REMOTE_ADDR": "10.0.0.9"})
    assert r.status_code == 200                     # somebody else's mistakes don't lock everybody out


def test_new_login_after_a_forgotten_password_ends_the_old_ones(srv):
    first = set_up(srv)
    srv.cfg.update(lambda c: c["auth"].update(password=""))
    second = set_up(srv, password="another one")
    assert srv.web.get("/api/v1/status", headers=page(second)).status_code == 200
    srv.web.set_cookie("dupdetect_session", cookie_of(first))
    assert srv.web.get("/api/v1/status", headers=page(first)).status_code == 401


def test_other_sites_cant_use_the_login(srv):
    c, ours = srv.web, page(set_up(srv))
    assert c.post("/api/v1/check").status_code == 403
    assert c.post("/api/v1/check", headers={**ours, "Origin": "https://evil.example"}).status_code == 403
    assert c.post("/api/v1/check", headers={**ours, "Origin": "http://localhost"}).status_code == 202
    assert c.get("/api/v1/status", headers={"X-Api-Key": "wrong"}).status_code == 401
    assert "frame-ancestors 'none'" in c.get("/ping").headers["Content-Security-Policy"]


def test_damaged_settings_dont_open_the_app(tmp_path):
    (tmp_path / "config.json").write_text('{"auth": {"pass')
    with pytest.raises(SystemExit):
        Config(str(tmp_path))
    assert (tmp_path / "config.json").read_text() == '{"auth": {"pass'


# --- index ---------------------------------------------------------------------------------------------

def shape(srv):
    return [(g["id"], [(c["id"], c["suggestion"]) for c in g["copies"]]) for g in srv.groups()]


def test_check_finds_duplicates_and_reads_files_once(srv, monkeypatch):
    j = srv.folders("Movies", "TV")
    (g,) = srv.groups()
    assert g["title"] == "Heat (1995)" and srv.copy(srv.good)["suggestion"] == "KEEP"
    assert srv.copy(srv.bad)["suggestion"] == "DELETE"
    before = shape(srv)

    def no_reading(*a, **k):
        raise AssertionError("nothing changed, so nothing should be read")
    monkeypatch.setattr("dupdetect.engine.media.probe", no_reading)
    monkeypatch.setattr("dupdetect.engine.hashing.partial_hash", no_reading)
    view = srv.lib.view
    assert "nothing changed" in srv.check().message and srv.lib.view is view
    monkeypatch.setattr(walker, "_list_dir", no_reading)
    srv.restart()                                   # results are there at once, from the index alone
    assert shape(srv) == before and srv.lib.last_check and not srv.get("status")["problems"]
    assert j.state == "done"


def test_index_keeps_odd_names_and_big_inodes(srv):
    from dupdetect.engine.walker import DirListing, FileEntry
    p = os.fsdecode(b"/m/Am\xe9lie")
    n = os.fsdecode(b"\xe9.mkv")
    f = FileEntry(f"{p}/{n}", n, 5, 7, 3, 2 ** 64 - 5, 1.5)
    srv.lib.index.save({p: DirListing(p, "/m", [f], []), "/m": DirListing("/m", "/m", [], [p])})
    got = srv.lib.index.load()
    assert got[p].files == [f] and got["/m"].subdirs == [p]


def test_new_file_waits_until_it_is_finished(srv, monkeypatch):
    srv.folders("Movies")
    srv.move(srv.bad)
    new = mk(srv.root / "Movies" / "Heat (1995)" / "Heat (1995) 720p.mkv", 5, SD, 7)       # being copied right now
    assert "1 still being written" in srv.check().message
    assert srv.groups() == [] and srv.lib.next_check - time.time() < 700
    old(new)                                                  # finished, with its original date (like FileFlows)
    srv.check()
    assert srv.groups() == [] and srv.get("status")["waiting"] == 1
    monkeypatch.setattr("dupdetect.server.library.time.time", lambda t=time.time: t() + 700)
    srv.check()
    assert len(srv.groups()) == 1 and srv.get("status")["waiting"] == 0


@pytest.mark.parametrize("how", ["missing", "empty"])
def test_unmounted_share_doesnt_wipe_the_index(srv, how):
    srv.folders("Movies", "TV")
    before = shape(srv)
    os.rename(srv.root / "Movies", srv.tmp / "away")
    if how == "empty":
        (srv.root / "Movies").mkdir()
    srv.check()                                     # TV can still be read
    assert shape(srv) == before
    assert "kept" in srv.get("status")["problems"][0]
    os.rename(srv.root / "TV", srv.tmp / "away2")
    srv.check("failed")
    assert shape(srv) == before
    srv.restart()
    assert shape(srv) == before
    if how == "empty":
        (srv.root / "Movies").rmdir()
    os.rename(srv.tmp / "away", srv.root / "Movies")
    os.rename(srv.tmp / "away2", srv.root / "TV")
    srv.check()
    assert shape(srv) == before and srv.get("status")["problems"] == []


def test_unreadable_folder_keeps_its_files(srv, monkeypatch):
    srv.folders("Movies", "TV")
    before, real = shape(srv), walker._list_dir

    def listing(p, root, w):
        if p == os.path.dirname(srv.bad):
            raise OSError(13, "Permission denied")
        return real(p, root, w)
    monkeypatch.setattr(walker, "_list_dir", listing)
    srv.check()
    assert shape(srv) == before and srv.get("issues")["issues"][0]["path"] == os.path.dirname(srv.bad)
    monkeypatch.setattr(walker, "_list_dir", real)
    os.remove(srv.bad)
    os.rmdir(os.path.dirname(srv.bad))
    srv.check()
    assert srv.groups() == []


def test_removed_library_folder_leaves_the_index(srv):
    srv.folders("Movies", "TV")
    srv.folders("TV")
    assert srv.groups() == [] and {d.root for d in srv.lib.dirs.values()} == {str(srv.root / "TV")}


# --- moving ------------------------------------------------------------------------------------------------

def test_quarantine_restore_and_delete(srv):
    srv.folders("Movies")
    plan = srv.post("plan", {"copies": [{"copy": srv.copy(srv.bad)["id"], "scope": "folder"}]}, 200)
    assert plan["destinations"] == [str(srv.root / "_DuplicateQuarantine")] and plan["items"][0]["keeps"] == [srv.good]
    j = srv.move(srv.bad)
    assert j.results[0]["ok"] and not os.path.exists(srv.bad) and srv.groups() == []
    (item,) = srv.get("quarantine")["items"]
    assert item["original"] == srv.bad and item["state"] == "ok"
    srv.wait(srv.post("quarantine/restore", {"items": [item["id"]]})["id"])
    assert os.path.exists(srv.bad) and srv.get("quarantine")["items"] == []
    srv.lib.cfg.update(lambda d: d["schedule"].update(settle_min=0))
    srv.check()
    assert len(srv.groups()) == 1
    srv.move(srv.bad)
    (item,) = srv.get("quarantine")["items"]
    srv.post("quarantine/delete", {"items": [item["id"]]}, 400)                 # needs the confirmation
    assert os.path.exists(item["qpath"])
    srv.wait(srv.post("quarantine/delete", {"items": [item["id"]], "confirm": "delete permanently"})["id"])
    assert not os.path.exists(item["qpath"]) and srv.get("quarantine")["items"] == [] and os.path.exists(srv.good)
    assert [r["action"] for r in srv.get("history")["records"]] == ["delete", "quarantine", "restore", "quarantine"]


def test_every_copy_needs_an_extra_yes(srv):
    srv.folders("Movies")
    r = srv.move(srv.bad, srv.good, code=409)
    assert "Every copy" in r["error"] and os.path.exists(srv.good)
    assert all(x["ok"] for x in srv.move(srv.bad, srv.good, allow_all=True).results)


def test_old_page_cant_move_a_new_file(srv):
    srv.folders("Movies")
    cid = srv.copy(srv.bad)["id"]
    old(mk(srv.bad, 5, HD, 8))
    srv.lib.cfg.update(lambda d: d["schedule"].update(settle_min=0))
    srv.check()
    srv.post("quarantine", {"copies": [{"copy": cid}]}, 409)
    for bad in ([], "x", [{}], [{"copy": "/etc/passwd"}], [1]):
        assert srv.web.post("/api/v1/quarantine", headers=srv.key, json={"copies": bad}).status_code in (400, 409)


def test_protected_folder(srv):
    dl = old(mk(srv.root / "Downloads" / "Heat.1995.480p.mkv", 3, SD, 5))
    srv.folders("Movies", "Downloads", protected=["Downloads"])
    c = srv.copy(dl)
    assert c["protected"] and c["suggestion"] is None and srv.copy(srv.bad)["suggestion"] == "DELETE"
    assert "protected" in srv.move(dl, code=409)["error"] and os.path.exists(dl)


def test_changed_folder_needs_a_new_decision(srv):
    for e in (1, 2):
        old(mk(srv.root / "TV" / "Lost" / "Season 01" / f"Lost - S01E0{e}.mkv", 9, HD, 10 + e))
        old(mk(srv.root / "TV" / "Lost.S01.720p" / f"Lost.S01E0{e}.720p.mkv", 4, SD, 20 + e))
    srv.lib.cfg.update(lambda d: d["schedule"].update(settle_min=0))
    srv.folders("TV")
    (before,) = srv.lib.view.pairs
    assert not srv.lib.plan_folders([{"pair": before}]).problems
    old(mk(srv.root / "TV" / "Lost" / "Season 01" / "Lost - S01E02.mkv", 8, HD, 33))
    srv.check()
    assert len(srv.lib.view.pairs) == 1
    with pytest.raises(KeyError):
        srv.lib.plan_folders([{"pair": before}])


def test_protected_folder_that_doesnt_match_is_reported(srv):
    srv.folders("Movies", protected=["Movies/heat.1995.720P"])
    assert "protects nothing" in srv.get("status")["problems"][0]
    os.symlink(os.path.dirname(srv.bad), srv.root / "Movies" / "keep")
    srv.folders("Movies", protected=["Movies/keep"])
    assert srv.copy(srv.bad)["protected"] and srv.copy(srv.bad)["suggestion"] is None
    assert not [p for p in srv.get("status")["problems"] if "keep" in p]


def test_hard_link_of_a_protected_copy_frees_nothing(srv):
    (srv.root / "Downloads").mkdir()
    os.link(srv.bad, srv.root / "Downloads" / "Heat.1995.720p.mkv")
    srv.folders("Movies", "Downloads", protected=["Downloads"])
    c = srv.copy(srv.bad)
    assert c["suggestion"] is None and "hard link" in c["reason"] and srv.groups()[0]["reclaimable"] == 0


def test_hidden_group(srv):
    srv.folders("Movies")
    (g,) = srv.groups()
    srv.post(f"groups/{g['id']}/hide", code=200)
    assert srv.groups() == [] and len(srv.groups(only="hidden")) == 1 and srv.get("status")["groups"] == 0
    srv.post(f"groups/{g['id']}/show", code=200)
    assert len(srv.groups()) == 1


def test_settings_are_checked(srv):

    for e in ({"workers": 99}, {"min_video_mb": "5"}, {"full_hash": 1, "workers": True}, {"skip_folders": "x"}):
        srv.post("settings", {"engine": e}, 400, "put")
    srv.post("settings", {"schedule": {"interval_min": 1, "settle_min": 10}}, 400, "put")
    r = srv.post("settings", {"engine": {"skip_folders": [" Foo ", "foo"], "quarantine_folder_name": "../x"}}, 200, "put")
    assert r["engine"]["skip_folders"] == ["foo"]
    assert srv.lib.settings().quarantine_folder_name == "_DuplicateQuarantine"


def test_folders_from_the_compose_file():
    def parse(scan, protected=""):
        return parse_folders(scan, protected, "/config")
    assert parse("/m/Movies, /m/TV/ ,") == (["/m/Movies", "/m/TV"], [])
    assert parse("\n/m/Movies, 4K\n/m/TV\n") == (["/m/Movies, 4K", "/m/TV"], [])
    assert parse('"/m/a,/m/a,/m/b"') == (["/m/a", "/m/b"], [])
    assert parse("/m/a", "/m/a/Keep,/dl") == (["/m/a", "/dl"], ["/m/a/Keep", "/dl"])
    assert parse("") == ([], [])
    for bad in ("/", "Movies", "../x", "/config", "/config/x", "/m/_DuplicateQuarantine", "/x/../config"):
        with pytest.raises(ValueError):
            parse(bad)


def test_folder_that_isnt_there_is_reported(srv):
    srv.folders("Movies", "Nope")
    assert "volumes" in srv.get("status")["problems"][0] and len(srv.groups()) == 1
    assert [f["path"] for f in srv.get("settings")["folders"]] == [str(srv.root / "Movies"), str(srv.root / "Nope")]


def test_download_is_no_reason_to_remove_the_library_copy(srv):
    """The better copy is in the downloads folder, which gets emptied sooner or later."""
    best = old(mk(srv.root / "Downloads" / "Heat.1995.1080p.mkv", 20, HD, 5))
    os.remove(srv.good)
    srv.folders("Movies", "Downloads", protected=["Downloads"])
    lib_copy, dl = srv.copy(srv.bad), srv.copy(best)
    assert lib_copy["suggestion"] == "KEEP" and "outside the protected" in lib_copy["reason"]
    assert dl["suggestion"] is None and "better" in dl["reason"]
    plan = srv.post("plan", {"copies": [{"copy": lib_copy["id"]}]}, 200)
    assert not plan["problems"] and "may not stay" in plan["notes"][0]


def test_dead_server_doesnt_pile_up_calls(srv, monkeypatch):
    monkeypatch.setattr("dupdetect.server.library.stuck_calls", lambda: 21)
    srv.lib.scan = [str(srv.root / "Movies")]
    assert "doesn't answer" in srv.check("failed").message


# --- Radarr and Sonarr -----------------------------------------------------------------------------------------

class FakeArr:
    """Answers like Radarr or Sonarr, and remembers what it was asked."""

    def __init__(self, app):
        self.app, self.asked, self.movies, self.series, self.episodes = app, [], [], [], {}
        self.redirect, self.numbers, self.requests = None, {}, []
        self.tags, self.roots, self.found, self.posted, self.scanned, self.refuse = [], ["/tv", "/movies"], {}, [], [], None
        self.on_scan = lambda: None         # what it finds when it looks again
        self.did = lambda body: None        # what a command does
        self.queue, self.history, self.running, self.broken = [], [], [], []
        low = {"quality": {"id": 0, "name": "Unknown"}, "items": [], "allowed": False}
        self.profiles = [{"id": n, "name": name, "upgradeAllowed": True, "items": [low, {"name": "Fine", "allowed": True, "items": [
            {"quality": {"id": 7, "name": "Bluray-1080p"}}]}]} for n, name in ((1, "Any"), (4, "HD"))]
        me = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                u = urllib.parse.urlsplit(self.path)
                me.asked.append((self.command, self.path, self.headers.get("X-Api-Key")))
                if me.redirect:
                    self.send_response(302)
                    self.send_header("Location", me.redirect)
                    self.end_headers()
                    return
                if self.headers.get("X-Api-Key") != "secret":
                    self.send_response(401)
                    self.end_headers()
                    return
                q = urllib.parse.parse_qs(u.query)
                one = re.fullmatch(r"/api/v3/(series|movie)/(\d+)", u.path)
                part = re.fullmatch(r"/api/v3/(moviefile|episodefile|command)/(\d+)", u.path)
                if part:
                    i = int(part[2])
                    body = (lambda: {"id": i, "status": "started" if i in me.running else "failed" if i in me.broken else "completed"}) if part[1] == \
                        "command" else \
                        lambda: next(f for f in me.files() if f["id"] == i)
                else:
                    body = (lambda: next(x for x in (me.series if one[1] == "series" else me.movies) if x["id"] == int(one[2]))) if one else {
                        "/api/v1/status": lambda: {"version": "3.5.2", "commitTag": "x"},
                        "/api/v1/request": lambda: {"results": me.requests[int(q["skip"][0]):][:int(q["take"][0])]},
                        "/api/v3/system/status": lambda: {"appName": me.app, "version": "7.0.3"},
                        "/api/v3/movie": lambda: me.movies, "/api/v3/series": lambda: me.series,
                        "/api/v3/qualityprofile": lambda: me.profiles, "/api/v3/queue/details": lambda: me.queue,
                        "/api/v3/history/movie": lambda: me.history, "/api/v3/history/series": lambda: me.history,
                        "/api/v3/tag": lambda: me.tags, "/api/v3/rootfolder": lambda: [{"path": r} for r in me.roots],
                        "/api/v3/series/lookup": lambda: [me.found.get(q["term"][0].split(":")[1], {})],
                        "/api/v3/movie/lookup/tmdb": lambda: me.found.get(q["tmdbId"][0], {}),
                        "/api/v3/command": lambda: [], "/api/v3/moviefile": lambda: me.scanned,
                        "/api/v3/episodefile": lambda: me.episodes[int(q["seriesId"][0])],
                        "/api/v3/episode": lambda: me.numbers.get(int(q["seriesId"][0]), [])}[u.path]
                body = body()
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(body).encode())

            def do_PUT(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                me.posted.append((self.path.removeprefix("/api/v3/"), body))
                if me.refuse == "hang up":
                    return
                every = me.series if "series" in self.path else me.movies
                self.send_response(400 if me.refuse else 202)
                self.end_headers()
                if me.refuse:
                    self.wfile.write(json.dumps([{"errorMessage": me.refuse}]).encode())
                    return
                if "file/" in self.path:
                    next(f for f in me.files() if f["id"] == body["id"]).update(body)
                else:
                    every[:] = [body if x["id"] == body["id"] else x for x in every]
                self.wfile.write(json.dumps(body).encode())

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                what = self.path.split("/")[-1]
                me.posted.append((what, body))
                if me.refuse == "hang up" and what != "tag":
                    return
                refuse = me.refuse if what != "tag" else None
                self.send_response(400 if refuse else 201)
                self.end_headers()
                body["id"] = 100 + len(me.posted)
                if refuse:
                    body = [{"propertyName": "Path", "errorMessage": refuse}]
                elif what == "tag":
                    me.tags.append(body)
                elif what == "command":
                    me.on_scan()
                    me.did(body)
                elif what == "series":
                    me.series.append({**body, "statistics": {"episodeFileCount": len(me.scanned), "sizeOnDisk": 5}})
                    me.episodes[body["id"]] = me.scanned
                self.wfile.write(json.dumps(body).encode())
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def files(self):
        return [m["movieFile"] for m in self.movies if m.get("movieFile")] + [f for fs in self.episodes.values() for f in fs]

    def conn(self, **more):
        return {"type": self.app.lower(), "url": self.url, "api_key": "secret", "mappings": [], **more}

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def radarr():
    f = FakeArr("Radarr")
    yield f
    f.close()


@pytest.fixture
def sonarr():
    f = FakeArr("Sonarr")
    yield f
    f.close()


@pytest.fixture
def seerr():
    f = FakeArr("Seerr")
    yield f
    f.close()


def movie(path, tmdb=949, title="Heat"):
    return {"id": 1, "title": title, "year": 1995, "path": os.path.dirname(path), "tmdbId": tmdb, "imdbId": "tt0113277",
            "hasFile": True, "movieFile": {"id": 5, "relativePath": os.path.basename(path), "path": path}}


def test_tracked_copy_is_never_suggested_for_removal(srv, radarr):
    radarr.movies = [movie("/movies/Heat.1995.720p/Heat.1995.720p.mkv")]
    srv.folders("Movies")
    t = srv.post("connections/test", radarr.conn(), 200)
    assert t["version"] == "7.0.3" and t["files"] == 1 and t["matched"] == 0
    assert t["suggested"] == [{"remote": "/movies", "local": str(srv.root / "Movies")}] and t["suggested_matched"] == 1
    s = srv.post("connections", radarr.conn(mappings=t["suggested"]), 201)
    assert "secret" not in json.dumps(s) and "secret" not in json.dumps(srv.get("settings"))
    srv.check()
    c = srv.copy(srv.bad)
    assert c["tracked"] == {"app": "Radarr", "title": "Heat (1995)"} and c["suggestion"] is None
    assert "Manual Import" in c["reason"] and srv.copy(srv.good)["suggestion"] == "KEEP"
    assert "may download it again" in srv.move(srv.bad, code=409)["error"] and os.path.exists(srv.bad)
    assert srv.move(srv.bad, allow_tracked=True).results[0]["ok"]
    assert {m for m, _, _ in radarr.asked} == {"GET"}


def test_tracked_copy_wins_at_equal_quality(srv, radarr):
    twin = old(mk(srv.root / "Movies" / "Heat" / "heat.1995.x264.mkv", 9, HD, 1))
    radarr.movies = [movie("/movies/Heat/heat.1995.x264.mkv")]
    srv.folders("Movies")
    assert srv.copy(srv.good)["suggestion"] == "KEEP" and srv.copy(twin)["suggestion"] == "DELETE"
    srv.post("connections", radarr.conn(mappings=[{"remote": "/movies/", "local": str(srv.root / "Movies")}]), 201)
    srv.check()
    assert srv.copy(twin)["suggestion"] == "KEEP" and "Radarr" in srv.copy(twin)["reason"]
    assert srv.copy(srv.good)["suggestion"] == "DELETE"


def test_newly_tracked_file_isnt_moved(srv, radarr):
    """Radarr switched to the other copy after the last check."""
    srv.folders("Movies")
    srv.post("connections", radarr.conn(mappings=[{"remote": "/movies", "local": str(srv.root / "Movies")}]), 201)
    srv.check()
    radarr.movies = [movie("/movies/Heat.1995.720p/Heat.1995.720p.mkv")]
    (r,) = srv.move(srv.bad).results
    assert not r["ok"] and "tracks this file now" in r["message"] and os.path.exists(srv.bad)


def test_ids_match_files_with_different_names(srv, sonarr):
    a = old(mk(srv.root / "TV" / "Money Heist" / "Season 01" / "Money Heist - S01E02.mkv", 9, HD, 21))
    b = old(mk(srv.root / "TV" / "La Casa de Papel" / "La.Casa.de.Papel.S01E02.mkv", 4, SD, 22))
    (srv.root / "TV" / "La Casa de Papel" / "tvshow.nfo").write_text(
        "<tvshow><title>x</title><uniqueid type='tvdb'>327417</uniqueid></tvshow>")
    srv.folders("TV")
    assert srv.groups() == []
    sonarr.series = [{"id": 7, "title": "Money Heist", "year": 2017, "path": "/tv/Money Heist", "tvdbId": 327417,
                      "statistics": {"episodeFileCount": 1, "sizeOnDisk": 5}},
                     {"id": 8, "title": "Empty", "path": "/tv/Empty", "statistics": {"episodeFileCount": 0}}]
    sonarr.episodes = {7: [{"id": 1, "path": "/tv/Money Heist/Season 01/Money Heist - S01E02.mkv"}]}
    srv.post("connections", sonarr.conn(mappings=[{"remote": "/tv", "local": str(srv.root / "TV")}]), 201)
    srv.check()
    (g,) = srv.groups()
    assert {c["path"] for c in g["copies"]} == {a, b} and "id" in g["matched_by"]
    n = sum("episodefile" in p for _, p, _ in sonarr.asked)
    srv.check()
    assert sum("episodefile" in p for _, p, _ in sonarr.asked) == n             # unchanged shows aren't asked again


def test_episode_numbers_come_from_sonarr(srv, sonarr):
    """The name of the library's file says nothing useful, and the download has the same number but another title."""
    a = old(mk(srv.root / "TV" / "Lost" / "Season 03" / "Lost - 07 - Not in Portland.mkv", 9, HD, 41))
    b = old(mk(srv.root / "TV" / "Lost.S03E07.720p" / "Lost.S03E07.720p.mkv", 4, SD, 42))
    c = old(mk(srv.root / "TV" / "Lost" / "Season 03" / "Lost - S03E08 - Flashes Before Your Eyes.mkv", 9, HD, 43))
    d = old(mk(srv.root / "TV" / "Lost.S03E08" / "Lost.S03E08.Tricia.Tanaka.Is.Dead.720p.mkv", 4, SD, 44))
    sonarr.series = [{"id": 7, "title": "Lost", "path": "/tv/Lost", "tvdbId": 73739,
                      "statistics": {"episodeFileCount": 2, "sizeOnDisk": 5}}]
    sonarr.episodes = {7: [{"id": i, "path": "/tv" + p[len(str(srv.root / "TV")):]} for i, p in ((1, a), (2, c))]}
    sonarr.numbers = {7: [{"episodeFileId": 1, "seasonNumber": 3, "episodeNumber": 7, "title": "Not in Portland"},
                          {"episodeFileId": 2, "seasonNumber": 3, "episodeNumber": 8, "title": "Flashes Before Your Eyes"},
                          {"episodeFileId": 0, "seasonNumber": 3, "episodeNumber": 9, "title": "Missing"}]}
    srv.folders("TV")
    srv.post("connections", sonarr.conn(mappings=[{"remote": "/tv", "local": str(srv.root / "TV")}]), 201)
    srv.check()
    by = {frozenset(x["path"] for x in g["copies"]): g for g in srv.groups()}
    assert set(by) == {frozenset((a, b)), frozenset((c, d))}
    assert srv.copy(a)["suggestion"] == "KEEP" and srv.copy(b)["suggestion"] == "DELETE"
    g = by[frozenset((c, d))]
    assert "episode_titles" in g["flags"] and all(x["suggestion"] is None for x in g["copies"])


def test_untracked_files_with_date_and_requester(srv, radarr, sonarr, seerr):
    def ask(name, kind, status=2, seasons=(), **ids):
        return {"type": kind, "status": status, "createdAt": "2024-03-01T08:00:00.000Z", "requestedBy": {"displayName": name},
                "media": ids, "seasons": [{"seasonNumber": n} for n in seasons]}
    nfo = os.path.splitext(srv.bad)[0] + ".nfo"
    with open(nfo, "w") as f:
        f.write("<movie><dateadded>2024-03-07 10:00:00</dateadded><tmdbid>949</tmdbid></movie>")
    srv.folders("Movies", "TV")
    assert srv.get("untracked") == {"apps": {"radarr": None, "sonarr": None, "seerr": None}, "items": []}
    movies, tv = str(srv.root / "Movies"), str(srv.root / "TV")
    radarr.movies = [movie("/movies" + srv.good[len(movies):])]
    srv.post("connections", radarr.conn(mappings=[{"remote": "/movies", "local": movies}]), 201)
    srv.check()
    (x,) = srv.get("untracked")["items"]                        # shows are left out until Sonarr is there
    assert [f["path"] for f in x["files"]] == [srv.bad] and x["title"] == "Heat (1995)" and x["known"] == "Radarr"
    assert time.strftime("%Y-%m-%d", time.localtime(x["first"])) == "2024-03-07" and x["by"] == []

    sonarr.series = [{"id": 7, "title": "Show", "year": 2015, "path": "/tv/Show", "tvdbId": 55,
                      "statistics": {"episodeFileCount": 0, "sizeOnDisk": 0}}]
    seerr.requests = [ask("Filler", "movie", tmdbId=10_000 + n) for n in range(300)] + [
        ask("Robin", "movie", tmdbId=949), ask("Sam", "movie", 3, tmdbId=949), ask("Wrong", "tv", tmdbId=949),
        ask("mo@example.com", "tv", seasons=[1], tmdbId=1, tvdbId=55), ask("Later", "tv", seasons=[2], tmdbId=1, tvdbId=55)]
    srv.post("connections", sonarr.conn(mappings=[{"remote": "/tv", "local": tv}]), 201)
    t = srv.post("connections/test", seerr.conn(), 200)
    assert t["version"] == "3.5.2" and t["requests"] == 304
    assert "API key" in srv.post("connections/test", seerr.conn(api_key="nope"), 400)["error"]
    before = srv.get("status")["view"]
    srv.post("connections", seerr.conn(), 201)
    srv.check()
    assert srv.get("status")["view"] != before
    got = {x["kind"]: x for x in srv.get("untracked")["items"]}
    assert [b["name"] for b in got["movie"]["by"]] == ["Robin"] and got["movie"]["files"][0]["by"] == ["Robin"]
    assert [b["name"] for b in got["episode"]["by"]] == ["mo"]  # not who asked for season 2, and no mail address
    assert got["episode"]["known"] == "Sonarr" and got["episode"]["title"] == "Show (2015)"
    assert abs(got["episode"]["last"] - OLD) < 2 and {m for m, _, _ in seerr.asked} == {"GET"}
    assert not srv.get("status")["problems"]

    # An .nfo that an older version read, and that can't be read now
    st = os.stat(nfo)
    srv.lib.cache.put_nfo(nfo, st.st_size, st.st_mtime_ns, {"root": "movie", "ids": {"tmdb": "949"}, "season": None, "episode": None})
    os.rename(nfo, nfo + ".away")
    srv.restart()
    got = {x["kind"]: x for x in srv.get("untracked")["items"]}
    assert [b["name"] for b in got["movie"]["by"]] == ["Robin"] and abs(got["movie"]["first"] - OLD) < 2
    os.rename(nfo + ".away", nfo)
    srv.restart()
    got = {x["kind"]: x for x in srv.get("untracked")["items"]}
    assert time.strftime("%Y", time.localtime(got["movie"]["first"])) == "2024"


def test_tag_of_the_requester():
    """As Seerr makes them, but an old tag with the same number and another name is someone else's."""
    old_tags = ["1 - admin", "6 - sam", "3 - robin", "12 - robin", "huntarr-processed", "5-jamie"]
    assert [arr.user_tag(u, n, old_tags) for u, n in ((1, "Alex"), (6, "Riley"), (3, "Robin"), (5, "Jamie"))] == \
        ["1 - admin", "6-riley", "3 - robin", "5-jamie"]
    assert arr.user_tag(7, " José  O'Brien ", []) == "7-jose-obrien" and arr.user_tag(8, "яна", []) == "8"
    assert arr.user_tag(2, "Robin", old_tags) == "2-robin"
    assert arr.user_tag(9, "mo@example.com", ["9 - mo@example.com"]) == "9 - mo@example.com"


def test_how_many_files_sonarr_can_link():
    """It keeps one for each episode, so second copies don't count."""
    assert _distinct([(1, (1,)), (1, (1,)), (1, (2,)), (2, (1,)), (None, ()), (None, ())]) == 5
    assert _distinct([(1, (1,)), (1, (1, 2)), (1, (3,))]) == 2 and _distinct([("2024-01-02", ()), ("2024-01-02", ())]) == 1


def test_is_it_the_same_title():
    def same(title, year, names, years, **more):
        return arr.differs({"title": title, "year": year, **more}, names, years) is None
    assert same("Archer (2009)", 2009, ["Archer"], [2009]) and same("Archer (2009)", 2009, ["Archer (2009) (2009)"], [])
    assert not same("The Blacklist (2014)", 2014, ["The Blacklist"], [2013])        # another show with that name
    assert not same("The Blacklist (2014)", 2014, ["The Blacklist"], [2013, 2014])  # files named after the wrong one
    assert same("Lost", 2004, ["Lost"], [2004, 2010])
    assert same("Lupin", 2021, ["Lupin"], [2020]) and not same("Lupin", 1971, ["Lupin"], [2021])
    assert same("Pluribus", 2025, ["PLUR1BUS", "Pluribus"], []) and not same("Dragon Ball", 1986, ["All Her Fault"], [])
    assert same("Money Heist", 2017, ["La Casa de Papel"], [2017], alternateTitles=[{"title": "La casa de papel"}])
    assert not same("Blade Runner 2049", 2017, ["Blade Runner (1982)"], [1982])
    assert same("Show", 2015, ["Show (2015) {tvdb-55}"], []) and same("Heat", 1995, ["Heat (1995) [tmdbid-949] {edition-Uncut}"], [])
    assert not same("Film", 2008, ["Film"], [2010]) and same("Film", 2008, ["Film"], [2010], secondaryYear=2010)


@pytest.fixture
def lost_show(srv, sonarr, seerr, monkeypatch):
    """A show Sonarr doesn't know, requested by a user whose number an old tag also has."""
    monkeypatch.setattr(arr, "PAUSE", 0.01)
    tv = str(srv.root / "TV")
    (srv.root / "TV" / "Show" / "tvshow.nfo").write_text("<tvshow><title>Show</title><tvdbid>55</tvdbid></tvshow>")
    old(mk(srv.root / "TV" / "Other (2001)" / "Other - S01E01.mkv", 5, HD, 81))
    sonarr.series = [{"id": 1, "title": "Kept", "year": 2000, "path": "/tv/Kept", "tvdbId": 9, "qualityProfileId": 4,
                      "statistics": {"episodeFileCount": 0}}]
    sonarr.tags = [{"id": 5, "label": "6 - sam"}, {"id": 8, "label": "kids"}]
    sonarr.found = {"55": {"title": "Show", "year": 2015, "tvdbId": 55, "id": 0, "rootFolderPath": "/x",
                           "seasons": [{"seasonNumber": 1, "monitored": True}]}}
    sonarr.scanned = [{"id": 3, "path": "/tv/Show/Season 01/Show - S01E01.mkv"}]
    seerr.requests = [{"type": "tv", "status": 5, "createdAt": "2024-03-01T08:00:00.000Z", "media": {"tvdbId": 55},
                       "requestedBy": {"id": 6, "displayName": "Riley"}, "seasons": [{"seasonNumber": 1}]}]
    srv.folders("TV")
    srv.post("connections", sonarr.conn(mappings=[{"remote": "/tv", "local": tv}]), 201)
    srv.post("connections", seerr.conn(), 201)
    srv.check()
    srv.ids = {x["title"]: x["id"] for x in srv.get("untracked")["items"]}
    srv.how = {"mark": True, "sonarr": {"profile": 4, "tags": ["kids"]}}
    return srv


def test_add_an_untracked_show(lost_show, sonarr):
    srv = lost_show
    p = srv.post("untracked/plan", {"ids": list(srv.ids.values())}, 200)
    (g,) = p["groups"]
    rows = {r["title"]: r for r in g["rows"]}
    assert g["profile"] == 4 and rows["Show"]["folder"] == "/tv/Show" and rows["Show"]["problem"] is None
    assert rows["Show"]["tags"] == [{"label": "6-riley", "by": "Riley", "new": True}]
    assert "ID isn't known" in rows["Other (2001)"]["problem"]
    assert sonarr.posted == []                                  # looking changes nothing

    j = srv.fixing(list(srv.ids.values()), **srv.how)
    assert j.message == "1 of 2 titles added" and [r["ok"] for r in j.results] == [False, True]
    assert "found 1 of 1 file." in j.results[1]["message"]
    labels = {t["id"]: t["label"] for t in sonarr.tags}
    (body,) = [b for w, b in sonarr.posted if w == "series"]
    assert body["path"] == "/tv/Show" and "rootFolderPath" not in body and body["qualityProfileId"] == 4
    assert [labels[t] for t in body["tags"]] == ["6-riley", "kids", "duplicatedectarr"]
    assert body["monitored"] is False and body["monitorNewItems"] == "none" and body["seasonFolder"] is True
    assert body["addOptions"] == {"monitor": "none", "searchForMissingEpisodes": False, "searchForCutoffUnmetEpisodes": False}
    assert not any(s["monitored"] for s in body["seasons"])
    srv.check()
    assert [x["title"] for x in srv.get("untracked")["items"]] == ["Other (2001)"]      # it is tracked now
    srv.post("untracked/plan", {"ids": [srv.ids["Show"]]}, 409)


def test_what_isnt_added(lost_show, sonarr):
    srv, one = lost_show, [lost_show.ids["Show"]]

    def try_it(state="done", **more):
        return srv.fixing(one, state, **{**srv.how, **more})
    sonarr.found["55"]["title"] = "Something Else"              # the wrong ID in the .nfo file
    j = try_it()
    assert "belongs to Something Else (2015)" in j.results[0]["message"] and sonarr.posted == []
    sonarr.found["55"]["title"], sonarr.refuse = "Show", "Path is already configured"
    assert "Path is already configured" in try_it().results[0]["message"]
    sonarr.refuse = None
    sonarr.series[0]["path"] = "/tv/show/"
    assert "uses its folder for another title" in try_it().results[0]["message"]
    sonarr.series[0]["path"], sonarr.roots = "/tv/Kept", ["/elsewhere"]
    assert "root folder" in try_it().results[0]["message"]
    sonarr.roots = ["/tv"]
    for bad in ({"profile": 99, "tags": []}, {"profile": 4, "tags": ["no such tag"]}):
        try_it("failed", sonarr=bad)
    srv.post("untracked/fix", {"plans": {one[0]: "x"}, "sonarr": {"profile": 4, "tags": "kids"}}, 400)
    for bad in (None, {}, one, {one[0]: 1}):
        srv.post("untracked/fix", {"plans": bad, **srv.how}, 400)
    assert "has changed since you looked" in srv.wait(srv.post("untracked/fix", {"plans": {one[0]: "x"}, **srv.how})["id"]).results[0]["message"]
    assert not [b for w, b in sonarr.posted if w == "series" and b["path"] != "/tv/Show"]
    j = try_it(monitor=True, mark=False)
    body = sonarr.posted[-1][1]
    assert j.results[0]["ok"] and body["monitored"] and body["addOptions"]["monitor"] == "existing"
    assert not body["addOptions"]["searchForMissingEpisodes"]


def test_folder_that_isnt_its_own(lost_show, sonarr):
    srv, tv = lost_show, lost_show.root / "TV"
    srv.lib.cfg.update(lambda d: d["schedule"].update(settle_min=0))
    for season in ("Season 01", ""):            # Sonarr would get /tv/Anime as the folder of this one show
        old(mk(tv / "Anime" / "Only One" / season / f"Only One - S0{len(season) // 9 + 1}E01.mkv", 5, HD, 83 + len(season)))
    (tv / "Anime" / "Only One" / "tvshow.nfo").write_text("<tvshow><tvdbid>77</tvdbid></tvshow>")
    srv.check()
    (g,) = srv.post("untracked/plan", {"ids": ["episode:tvdb:77"]}, 200)["groups"]
    assert "/tv/Anime doesn't look like the folder of this show alone" in g["rows"][0]["problem"]

    old(mk(tv / "Unsorted" / "Lost.S01E01 {tvdb-79}.mkv", 5, HD, 85))      # nothing says that this folder is only for Lost
    srv.check()
    (g,) = srv.post("untracked/plan", {"ids": ["episode:tvdb:79"]}, 200)["groups"]
    assert "/tv/Unsorted doesn't look like the folder of this show alone" in g["rows"][0]["problem"]

    sonarr.found["79"] = {"title": "Lost", "year": 2004, "tvdbId": 79}         # nor does Sonarr say so
    assert "folder of this show alone" in srv.post("untracked/plan", {"ids": ["episode:tvdb:79"]}, 200)["groups"][0]["rows"][0]["problem"]
    sonarr.found["79"]["alternateTitles"] = [{"title": "Unsorted"}]            # but if that is its name, it's fine
    assert srv.post("untracked/plan", {"ids": ["episode:tvdb:79"]}, 200)["groups"][0]["rows"][0]["problem"] is None
    del sonarr.found["79"]["alternateTitles"]
    (tv / "Unsorted" / "tvshow.nfo").write_text("<tvshow><tvdbid>79</tvdbid></tvshow>")        # or if it is a show's folder
    srv.check()
    assert srv.post("untracked/plan", {"ids": ["episode:tvdb:79"]}, 200)["groups"][0]["rows"][0]["problem"] is None

    srv.lib.cfg.update(lambda d: d["schedule"].update(settle_min=60))
    late = mk(tv / "Show" / "Season 01" / "Dark - S01E01.mkv", 5, HD, 86)       # being copied right now
    srv.check()
    (g,) = srv.post("untracked/plan", {"ids": [srv.ids["Show"]]}, 200)["groups"]
    assert "still being written" in g["rows"][0]["problem"]
    os.unlink(late)
    srv.lib.cfg.update(lambda d: d["schedule"].update(settle_min=0))

    sonarr.series[0]["statistics"]["episodeFileCount"] = 1      # another show's file is in this folder
    sonarr.episodes[1] = [{"id": 9, "path": "/tv/Show/Season 01/Kept - S01E01.mkv"}]
    srv.check()
    j = srv.fixing([srv.ids["Show"]], **srv.how)
    assert j.results[0]["message"] == "Not added. Its folder also holds files of another title." and sonarr.posted == []


def test_second_copy_and_a_sonarr_that_stops_answering(lost_show, sonarr):
    srv, tv = lost_show, lost_show.root / "TV"
    srv.lib.cfg.update(lambda d: d["schedule"].update(settle_min=0))
    old(mk(tv / "Show" / "Season 01" / "Show - S01E01 720p.mkv", 5, HD, 84))
    old(mk(tv / "Next" / "Next - S01E01.mkv", 5, HD, 85))
    (tv / "Next" / "tvshow.nfo").write_text("<tvshow><tvdbid>78</tvdbid></tvshow>")
    sonarr.found["78"] = {"title": "Next", "year": 2016, "tvdbId": 78}
    srv.check()
    ids = [srv.ids["Show"], "episode:tvdb:78"]
    sonarr.refuse = "hang up"
    first, second = srv.fixing(ids, **srv.how).results
    assert first["message"].startswith("It isn't known whether this was added, so look in Sonarr. ")
    assert second["message"] == "Not tried. Sonarr stopped answering before this one."
    assert len([1 for w, _ in sonarr.posted if w == "series"]) == 1
    sonarr.refuse = None
    (r,) = srv.fixing(ids[:1], **srv.how).results
    assert r["ok"] and r["message"] == "Added. Sonarr found 1 of 1 file. It keeps one file for each episode or movie. Other copies, still untracked: 1."
    srv.post("untracked/plan", {"ids": ["x"] * 2001}, 400)


def test_add_an_untracked_movie(srv, radarr, monkeypatch):
    monkeypatch.setattr(arr, "PAUSE", 0.01)
    movies = str(srv.root / "Movies")
    with open(os.path.splitext(srv.bad)[0] + ".nfo", "w") as f:
        f.write("<movie><tmdbid>949</tmdbid></movie>")
    radarr.movies = [{"id": 1, "title": "Kept", "year": 2000, "path": "/movies/Kept (2000)", "tmdbId": 9, "qualityProfileId": 1,
                      "minimumAvailability": "released"}]
    radarr.found = {"949": {"title": "Heat", "year": 1995, "tmdbId": 949}}
    radarr.scanned = [{"id": 1, "path": "/movies/Heat.1995.720p/Heat.1995.720p.mkv"}]
    srv.folders("Movies")
    srv.post("connections", radarr.conn(mappings=[{"remote": "/movies", "local": movies}]), 201)
    srv.check()
    ids = [x["id"] for x in srv.get("untracked")["items"] if x["add_id"]]
    j = srv.fixing(ids, mark=True, radarr={"profile": 1, "tags": []})
    (body,) = [b for w, b in radarr.posted if w == "movie"]
    assert body["path"] == "/movies/Heat.1995.720p" and body["minimumAvailability"] == "released" and not body["monitored"]
    assert body["addOptions"] == {"monitor": "none", "searchForMovie": False} and j.results[0]["ok"]


@pytest.fixture
def known_show(srv, sonarr, monkeypatch):
    """Sonarr has the show, but in another folder than the files are in."""
    monkeypatch.setattr(arr, "PAUSE", 0.01)
    srv.tv = srv.root / "TV"
    sonarr.tags = [{"id": 8, "label": "kids"}]
    sonarr.series = [{"id": 7, "title": "Show", "year": 2015, "path": "/tv/Show (2015)", "tvdbId": 55, "tags": [8], "monitored": True,
                      "rootFolderPath": "/tv", "seasons": [{"seasonNumber": 1, "monitored": True}], "statistics": {"episodeFileCount": 0}}]
    sonarr.episodes = {7: []}
    sonarr.numbers = {7: [{"seasonNumber": s, "episodeNumber": 1, "hasFile": False, "episodeFileId": 0} for s in (1, 2)]}

    def found(*names):
        def fn():
            sonarr.episodes[7] = [{"id": i, "path": f"/tv/{n}"} for i, n in enumerate(names, 1)]
            sonarr.series[0]["statistics"] = {"episodeFileCount": len(names), "sizeOnDisk": 5}
        return fn
    srv.found = found
    srv.folders("TV")
    srv.lib.cfg.update(lambda d: d["schedule"].update(settle_min=0))
    srv.post("connections", sonarr.conn(mappings=[{"remote": "/tv", "local": str(srv.tv)}]), 201)
    srv.check()

    def plan():
        (x,) = [x for x in srv.get("untracked")["items"] if x["known"]]
        srv.id = x["id"]
        return srv.post("untracked/plan", {"ids": [srv.id]}, 200)["groups"][0]["rows"][0]
    srv.plan = plan
    srv.fix = lambda: srv.fixing([srv.id], mark=True)
    return srv


def test_point_sonarr_to_the_right_folder(known_show, sonarr):
    srv = known_show
    r = srv.plan()
    assert (r["action"], r["was"], r["folder"], r["problem"]) == ("link", "/tv/Show (2015)", "/tv/Show", None) and sonarr.posted == []
    sonarr.on_scan = srv.found("Show/Season 01/Show - S01E01.mkv")
    j = srv.fix()
    assert j.message == "1 of 1 title fixed" and j.results[0] == {
        "path": "Show (2015)", "ok": True, "message": "Sonarr now uses /tv/Show. Sonarr found 1 of 1 file."}
    (_, tag), (where, body), (_, command) = sonarr.posted
    assert tag["label"] == "duplicatedectarr" and where == "series/7?moveFiles=false"
    assert body["path"] == "/tv/Show" and body["tags"][0] == 8 and len(body["tags"]) == 2 and "rootFolderPath" not in body
    assert body["monitored"] is True and body["seasons"] == [{"seasonNumber": 1, "monitored": True}]
    assert command == {"name": "RescanSeries", "seriesId": 7, "id": command["id"]}
    srv.check()
    assert srv.get("untracked")["items"] == []


def test_what_isnt_linked(known_show, sonarr):
    srv, tv, show = known_show, known_show.tv, sonarr.series[0]
    show["path"] = "/anime/Show"                                # a folder this app doesn't see
    assert "isn't in the folders this app can see" in srv.plan()["problem"]
    show["path"] = "/tv/show"                                   # only the capitals are wrong
    r = srv.plan()
    assert (r["action"], r["folder"], r["problem"]) == ("link", "/tv/Show", None)
    show["path"] = "/tv/Show (2015)"

    srv.plan()
    new = mk(tv / "Show (2015)" / "Season 03" / "Show - S03E01.mkv", 5, HD, 97)     # after the last check
    assert srv.fix().results[0]["message"] == "Not fixed. There may be videos in /tv/Show (2015) by now. Check the library first."
    os.unlink(new)
    srv.check()                                                 # a fix is followed by a check: wait for that one
    os.rename(tv / "Show" / "Season 01", tv / "Show" / "Season 1")
    assert "isn't there any more" in srv.fix().results[0]["message"]
    os.rename(tv / "Show" / "Season 1", tv / "Show" / "Season 01")
    srv.check()
    assert [w for w, _ in sonarr.posted] == ["tag"]

    seen = srv.plan()                                           # Sonarr puts another episode in its own folder
    old(mk(tv / "Show (2015)" / "Season 02" / "Show - S02E01.mkv", 5, HD, 91))
    srv.found("Show (2015)/Season 02/Show - S02E01.mkv")()
    srv.check()
    assert srv.plan()["action"] == "move"
    (r,) = srv.wait(srv.post("untracked/fix", {"plans": {srv.id: seen["plan"]}})["id"]).results
    assert r["message"].startswith("Not fixed. What it needs has changed") and os.path.exists(tv / "Show" / "Season 01")
    assert [w for w, _ in sonarr.posted] == ["tag"]


def test_wrong_id_of_a_known_show(known_show, sonarr):
    """The .nfo file of Show has the ID of Dragon Ball, which Sonarr has."""
    srv, tv = known_show, known_show.tv
    (tv / "Show" / "tvshow.nfo").write_text("<tvshow><title>Show</title><tvdbid>55</tvdbid></tvshow>")
    sonarr.series[0].update(title="Dragon Ball", year=1986, path="/tv/Dragon Ball")
    srv.check()
    r = srv.plan()
    assert r["action"] == "link" and "belongs to Dragon Ball (1986), but the files look like something else" in r["problem"]
    old(mk(tv / "Dragon Ball" / "Season 02" / "Dragon Ball - S02E01.mkv", 5, HD, 91))
    srv.found("Dragon Ball/Season 02/Dragon Ball - S02E01.mkv")()
    srv.check()
    r = srv.plan()
    assert r["action"] == "move" and "/tv/Show looks like the folder of another show" in r["problem"]
    assert srv.fix().results[0]["ok"] is False and sonarr.posted == []


def test_files_that_sonarr_found_by_itself(known_show, sonarr):
    srv, tv = known_show, known_show.tv
    srv.plan()
    sonarr.series[0]["path"] = "/tv/Show"                       # since the last check
    srv.found("Show/Season 01/Show - S01E01.mkv")()
    sonarr.numbers[7][0]["hasFile"] = True
    (r,) = srv.post("untracked/plan", {"ids": [srv.id]}, 200)["groups"][0]["rows"]
    assert r["problem"] == "Sonarr tracks its files by now. Check the library first"

    srv.check()                                                 # one second copy, and one it doesn't know
    for n in ("Show - S01E01 720p", "Show - S01E99"):
        old(mk(tv / "Show" / "Season 01" / f"{n}.mkv", 5, HD, 100 + len(n)))
    srv.check()
    assert srv.plan()["problem"] == "Sonarr doesn't know S01E99; Sonarr already has another file for S01E01"
    old(mk(tv / "Show" / "Season 02" / "Show - S02E01.mkv", 5, HD, 98))
    srv.check()
    r = srv.plan()
    assert r["problem"] is None and r["action"] == "rescan" and "already has another file for S01E01" in r["note"]


def test_what_cant_be_used_doesnt_decide(known_show, sonarr):
    """Season 02 only needs another look. That season 01 elsewhere has no sound doesn't change that."""
    srv, tv = known_show, known_show.tv
    os.unlink(tv / "Show" / "Season 01" / "Show - S01E01.mkv")
    old(mk(tv / "Show" / "Season 01" / "Show - S01E01.mkv", 6, FakeVideo(1920, 1080, "hevc", 100.0, audio=[]), 94))
    old(mk(tv / "Show (2015)" / "Season 02" / "Show - S02E01.mkv", 5, HD, 91))
    srv.check()
    r = srv.plan()
    assert (r["action"], r["moves"], r["problem"]) == ("rescan", [], None) and "no sound" in r["note"]


def test_episodes_by_date(known_show, sonarr):
    srv, tv = known_show, known_show.tv
    os.unlink(tv / "Show" / "Season 01" / "Show - S01E01.mkv")
    old(mk(tv / "Show" / "Season 01" / "Show.2024.01.02.720p.mkv", 5, HD, 90))
    old(mk(tv / "Show (2015)" / "Season 02" / "Show - S02E01.mkv", 5, HD, 91))
    srv.found("Show (2015)/Season 02/Show - S02E01.mkv")()
    sonarr.numbers[7][0].update(hasFile=True, airDate="2024-01-02")
    srv.check()
    assert srv.plan()["problem"] == "Sonarr already has another file for 2024-01-02. Remove one of the two first"
    sonarr.numbers[7][0]["hasFile"] = False
    assert srv.plan()["action"] == "move" and srv.plan()["problem"] is None
    # Two episodes on one day, and a name with both the number and the date
    os.rename(tv / "Show" / "Season 01" / "Show.2024.01.02.720p.mkv", tv / "Show" / "Season 01" / "Show - S01E02 - 2024-01-02.mkv")
    sonarr.numbers[7][0]["hasFile"] = True
    sonarr.numbers[7].append({"seasonNumber": 1, "episodeNumber": 2, "airDate": "2024-01-02", "hasFile": False, "episodeFileId": 0})
    srv.check()
    r = srv.plan()
    assert r["action"] == "move" and r["problem"] is None
    many = [{"number": n} for n in ((10, (1,)), (2, (1,)), ("2024-01-02", ()), (1, (1, 2)))]
    assert _names_of(many) == "S01E01, S01E02, S02E01 and 2 more" and _names_of(many[:3]) == "S02E01, S10E01, 2024-01-02"


def test_split_show_with_extras_and_a_spare_copy(known_show, sonarr):
    """Neither a sample next to the lost episodes nor a second copy in the right folder is in the way."""
    srv, tv = known_show, known_show.tv
    for n, size in (("Show - S02E01", 5), ("Show - S02E01 720p", 4)):
        old(mk(tv / "Show (2015)" / "Season 02" / f"{n}.mkv", size, HD, 90 + size))
    srv.found("Show (2015)/Season 02/Show - S02E01.mkv")()
    sonarr.numbers[7][1]["hasFile"] = True
    old(mk(tv / "Show" / "Season 01" / "Show - S01E01-sample.mkv", 2, HD, 97))
    srv.check()
    r = srv.plan()
    assert (r["action"], r["moves"], r["problem"]) == ("move", ["/tv/Show/Season 01"], None)
    assert r["note"] == "Sonarr already has another file for S02E01"
    sonarr.on_scan = srv.found("Show (2015)/Season 02/Show - S02E01.mkv", "Show (2015)/Season 01/Show - S01E01.mkv")
    assert srv.fix().results[0]["ok"] and len(os.listdir(tv / "Show (2015)" / "Season 01")) == 2


@pytest.mark.parametrize("split", [False, True])
def test_a_show_with_its_country(known_show, sonarr, split):
    srv, tv = known_show, known_show.tv
    os.unlink(tv / "Show" / "Season 01" / "Show - S01E01.mkv")
    old(mk(tv / "The Office" / "Season 01" / "The Office (US) - S01E01.mkv", 5, HD, 90))
    (tv / "The Office" / "tvshow.nfo").write_text("<tvshow><tvdbid>55</tvdbid></tvshow>")
    sonarr.series[0].update(title="The Office (US)", year=2005, path="/tv/The Office (US) (2005)")
    srv.check()
    if not split:
        r = srv.plan()
        assert (r["action"], r["problem"]) == ("link", None)
        return
    os.rename(tv / "The Office", tv / "The Office (US)")
    old(mk(tv / "The Office (US) (2005)" / "Season 02" / "The Office (US) - S02E01.mkv", 5, HD, 91))
    srv.found("The Office (US) (2005)/Season 02/The Office (US) - S02E01.mkv")()
    sonarr.numbers[7][1]["hasFile"] = True
    srv.check()
    r = srv.plan()
    assert (r["action"], r["moves"], r["problem"]) == ("move", ["/tv/The Office (US)/Season 01"], None)


def test_a_second_sonarr(known_show, sonarr):
    """What only the second one has can't be fixed from here. Then don't say that it is gone."""
    srv, two = known_show, FakeArr("Sonarr")
    try:
        two.series, sonarr.series = sonarr.series, [{**sonarr.series[0], "id": 1, "title": "Kept", "tvdbId": 9, "path": "/tv/Kept"}]
        srv.post("connections", two.conn(name="Anime", mappings=[{"remote": "/tv", "local": str(srv.tv)}]), 201)
        srv.check()
        (x,) = srv.get("untracked")["items"]
        name = next(c["name"] for c in srv.lib.cfg.data["connections"] if c["url"] == two.url)
        assert x["known"] == name and srv.plan()["problem"].startswith(f"It is in {name}. ")
    finally:
        two.close()


def test_wrong_path_mapping_is_pointed_out_again(srv, sonarr):
    sonarr.series = [{"id": 7, "title": "Show", "year": 2015, "path": "/data/Show", "tvdbId": 55,
                      "statistics": {"episodeFileCount": 1, "sizeOnDisk": 5}}]
    sonarr.episodes = {7: [{"id": 1, "path": "/data/Show/Season 01/Show - S01E01.mkv"}]}
    srv.folders("TV")
    srv.post("connections", sonarr.conn(mappings=[{"remote": "/data", "local": "/nowhere"}]), 201)
    srv.check()
    assert "path mapping" in srv.get("status")["problems"][0]
    srv.lib.cfg.update(lambda d: d["connections"][0].update(mappings=[{"remote": "/data", "local": str(srv.root / "TV")}]))
    old(mk(srv.root / "TV" / "New" / "New - S01E01.mkv", 5, HD, 99))
    srv.lib.cfg.update(lambda d: d["schedule"].update(settle_min=0))
    srv.check()
    assert srv.get("status")["problems"] == [] and all(v.media for v in srv.lib.view.result.videos)


def test_stopped_while_listening(known_show, monkeypatch):
    """The view is new by then, so the state before it has to be looked at again."""
    srv = known_show
    new = old(mk(srv.tv / "New" / "New - S01E01.mkv", 5, HD, 99))

    def stop(*a):
        raise Cancelled()
    with monkeypatch.context() as m:
        m.setattr(srv.lib, "_listen", stop)
        assert srv.runner.find(srv.post("check")["id"]).done.wait(20)
    assert any(v.path == new for v in srv.lib.view.result.videos)
    os.unlink(new)
    os.rmdir(srv.tv / "New")
    srv.check()
    assert not any(v.path == new for v in srv.lib.view.result.videos)


def test_move_lost_seasons_to_the_show(known_show, sonarr):
    srv, tv = known_show, known_show.tv
    old(mk(tv / "Show (2015)" / "Season 02" / "Show - S02E01.mkv", 5, HD, 91))
    (tv / "Show" / "Season 01" / "Show - S01E01.nfo").write_text("<episodedetails/>")
    (tv / "Show" / "poster.jpg").write_text("x")
    srv.found("Show (2015)/Season 02/Show - S02E01.mkv")()
    sonarr.numbers[7][1]["hasFile"] = True
    srv.check()
    r = srv.plan()
    assert (r["action"], r["moves"], r["folder"]) == ("move", ["/tv/Show/Season 01"], "/tv/Show (2015)") and sonarr.posted == []

    late = mk(tv / "Show" / "Season 01" / "Show - S01E02.mkv", 5, HD, 92)       # after the last check
    j = srv.fix()
    assert "Not fixed. Season 01 was not moved: " in j.results[0]["message"] and os.path.exists(late)
    assert [w for w, _ in sonarr.posted] == ["tag"]
    os.unlink(late)
    srv.check()
    sonarr.on_scan = srv.found("Show (2015)/Season 02/Show - S02E01.mkv", "Show (2015)/Season 01/Show - S01E01.mkv")
    j = srv.fix()
    assert j.results[0]["message"] == "Moved Season 01 to /tv/Show (2015). Sonarr found 1 of 1 file." and j.results[0]["ok"]
    assert sorted(os.listdir(tv / "Show (2015)" / "Season 01")) == ["Show - S01E01.mkv", "Show - S01E01.nfo"]
    assert os.listdir(tv / "Show") == ["poster.jpg"] and sonarr.series[0]["path"] == "/tv/Show (2015)"
    last = srv.get("history")["records"][0]
    assert last["action"] == "move" and last["result"] == "ok" and last["dest"] == str(tv / "Show (2015)" / "Season 01")
    assert srv.get("quarantine")["items"] == []
    srv.check()
    assert srv.get("untracked")["items"] == []


def test_seasons_that_arent_moved(known_show, sonarr):
    srv, tv = known_show, known_show.tv
    two = old(mk(tv / "Show (2015)" / "Season 02" / "Show - S02E01.mkv", 5, HD, 91))
    srv.found("Show (2015)/Season 02/Show - S02E01.mkv")()
    (tv / "Show (2015)" / "Season 01").mkdir()
    srv.check()
    assert "already has a folder called Season 01" in srv.plan()["problem"]
    os.rmdir(tv / "Show (2015)" / "Season 01")
    sonarr.numbers[7][0]["hasFile"] = True                      # it has another file for S01E01
    srv.check()
    assert "already has another file for S01E01" in srv.plan()["problem"]
    sonarr.numbers[7][0].update(hasFile=False, episodeNumber=5)
    assert "doesn't know S01E01 of this show" in srv.plan()["problem"]
    sonarr.numbers[7][0]["episodeNumber"] = 1
    other = old(mk(tv / "Show" / "Season 01" / "Different - S01E01.mkv", 5, HD, 93))
    srv.check()
    assert "also holds other videos" in srv.plan()["problem"]
    os.unlink(other)
    sonarr.series.append({"id": 8, "title": "Else", "path": "/tv/Show", "tvdbId": 9, "statistics": {"episodeFileCount": 0}})
    srv.check()
    assert "for another title" in srv.plan()["problem"]
    assert srv.fix().results[0]["message"].startswith("Not fixed. ") and sonarr.posted == [] and os.path.exists(two)


def test_interrupted_move_of_a_season(known_show, sonarr):
    """The app was stopped between the rename and the note about it."""
    srv, tv = known_show, known_show.tv
    src, dest = str(tv / "Show" / "Season 01"), str(tv / "Show (2015)" / "Season 01")
    srv.lib.log.append({"action": "move", "src": src, "dest": dest, "size": 1, "kind": "folder", "group": "Show", "copied": False,
                        "mount": paths.share_root(src), "fs": paths.share_identity(src), "result": "started"})
    os.makedirs(os.path.dirname(dest))
    os.rename(src, dest)
    srv.restart()
    assert srv.lib.log.unfinished() == [] and srv.get("history")["records"][0]["result"] == "ok"

    os.makedirs(src)                                # stopped before the rename, and Sonarr made that folder itself
    srv.lib.log.append({"action": "move", "src": src, "dest": dest, "size": 1, "kind": "folder", "group": "Show", "copied": False,
                        "mount": paths.share_root(src), "fs": paths.share_identity(src), "result": "started"})
    srv.restart()
    last = json.dumps(srv.get("history")["records"][0])
    assert "something else is at" in last and "incomplete copy" not in last


def test_video_without_sound(known_show, sonarr):
    srv, tv = known_show, known_show.tv
    os.unlink(tv / "Show" / "Season 01" / "Show - S01E01.mkv")
    old(mk(tv / "Show" / "Season 01" / "Show - S01E01.mkv", 6, FakeVideo(1920, 1080, "hevc", 100.0, audio=[]), 94))
    srv.check()
    (x,) = srv.get("untracked")["items"]
    assert x["silent"] == 1 and x["files"][0]["silent"] is True
    assert srv.plan()["problem"].startswith("Its file has no sound, so Sonarr refuses it")
    assert srv.fix().results[0]["ok"] is False and sonarr.posted == []
    old(mk(tv / "Show" / "Season 02" / "Show - S02E01.mkv", 6, HD, 95))
    srv.check()
    r = srv.plan()
    assert r["action"] == "link" and r["problem"] is None and r["note"].startswith("1 of its files has no sound")
    sonarr.on_scan = srv.found("Show/Season 02/Show - S02E01.mkv")
    assert "Sonarr found 1 of 1 file. 1 of its files has no sound" in srv.fix().results[0]["message"]


def test_radarr_that_lost_its_database(srv, radarr):
    """An empty answer must not take the protection off the files it had."""
    films = [str(old(mk(srv.root / "Movies" / f"Film {n} (2001)" / f"Film {n} (2001).mkv", 2, SD, 100 + n))) for n in range(24)]
    radarr.movies = [{**movie(p), "id": n, "tmdbId": 5000 + n} for n, p in enumerate(films, 1)]
    srv.folders("Movies")
    srv.post("connections", radarr.conn(), 201)
    srv.check()
    assert srv.get("status")["problems"] == [] and srv.lib.view.tracked.get(paths.key(films[0]))
    every, radarr.movies = radarr.movies, []
    srv.check()
    (p,) = srv.get("status")["problems"]
    assert "It tracks 0 files now, and it was 24" in p and srv.lib.view.tracked.get(paths.key(films[0]))
    r = srv.post("quarantine", {"copies": [{"copy": srv.copy(srv.bad)["id"]}]})
    assert "isn't known which files Radarr tracks" in srv.wait(r["id"], "failed").message and os.path.exists(srv.bad)
    (c,) = srv.lib.cfg.data["connections"]
    srv.post(f"connections/{c['id']}", {**radarr.conn(), "api_key": ""}, 200, "put")        # it is right
    srv.check()
    assert srv.get("status")["problems"] == [] and not srv.lib.view.tracked
    radarr.movies = every
    srv.check()
    assert len(srv.lib.view.tracked) == 24


def test_saving_a_connection_is_only_a_yes_after_the_warning(srv, radarr):
    """A Radarr that was installed again has no files, and also a new key, which has to be entered first."""
    films = [str(old(mk(srv.root / "Movies" / f"Film {n} (2001)" / f"Film {n} (2001).mkv", 2, SD, 100 + n))) for n in range(24)]
    every = radarr.movies = [{**movie(p), "id": n, "tmdbId": 5000 + n} for n, p in enumerate(films, 1)]
    srv.folders("Movies")
    srv.post("connections", radarr.conn(), 201)
    srv.check()
    (c,) = srv.lib.cfg.data["connections"]

    def save(**more):
        srv.post(f"connections/{c['id']}", {**radarr.conn(), "api_key": "", **more}, 200, "put")
        srv.check()
        return srv.get("status")["problems"]
    radarr.movies = []
    assert "It tracks 0 files now" in save()[0] and len(srv.lib.view.tracked) == 24
    other = {"url": radarr.url.replace("127.0.0.1", "localhost"), "api_key": "secret"}
    assert "It tracks 0 files now" in save(**other)[0] and len(srv.lib.view.tracked) == 24     # another address isn't a yes
    assert save(**other) == [] and not srv.lib.view.tracked
    radarr.movies = every
    assert save(api_key="secret") == [] and len(srv.lib.view.tracked) == 24
    # The yes was for 5 files, not for none
    radarr.movies = every[:5]
    srv.check()
    srv.lib.renewed[c["id"]] = srv.lib.shrunk.pop(c["id"])
    radarr.movies = []
    srv.check()
    assert "It tracks 0 files now, and it was 5" in srv.get("status")["problems"][0] and len(srv.lib.view.tracked) == 24
    assert save() == [] and not srv.lib.view.tracked
    # Losing them in steps, or the last of only a few
    for n in (24, 13):
        radarr.movies = every[:n]
        srv.check()
        assert srv.get("status")["problems"] == [] and len(srv.lib.view.tracked) == n
    radarr.movies = every[:7]
    srv.check()
    assert "It tracks 7 files now, and it was 24" in srv.get("status")["problems"][0] and len(srv.lib.view.tracked) == 13
    assert save() == [] and len(srv.lib.view.tracked) == 7
    radarr.movies = []
    srv.check()
    assert "It tracks 0 files now, and it was 7" in srv.get("status")["problems"][0] and len(srv.lib.view.tracked) == 7


@pytest.mark.parametrize("answer,text", [(b"[" * 300_000, "doesn't come from Radarr"), (b'{"a": 1', "broke off"), (b"{} ", "doesn't come from Radarr")])
def test_hostile_answers(answer, text):
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", str(len(answer) + (5 if text == "broke off" else 0)))
            if answer == b"{} ":
                self.send_header("Content-Length", "2")     # which one is it?
            self.end_headers()
            self.wfile.write(answer)
    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler) as s:
        threading.Thread(target=s.serve_forever, daemon=True).start()
        with pytest.raises(arr.ArrError, match=text):
            arr.Arr({"type": "radarr", "url": f"http://127.0.0.1:{s.server_port}", "api_key": "x"}).get("movie")
        s.shutdown()


def test_answer_that_takes_too_much_memory(radarr, monkeypatch):
    monkeypatch.setattr(arr, "MAX_VALUES", 1000)
    radarr.movies = [[]] * 400
    assert len(arr.Arr(radarr.conn()).get("movie")) == 400
    radarr.movies = [[]] * 600
    with pytest.raises(arr.ArrError, match="too large"):
        arr.Arr(radarr.conn()).get("movie")


def test_long_reason_in_pieces():
    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(500)
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            for piece in (b'{"message": "Disk is full", "description": "', b"x" * 5000, b'"}', b""):
                self.wfile.write(b"%x\r\n%s\r\n" % (len(piece), piece))
                self.wfile.flush()
                time.sleep(0.02)
    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler) as s:
        s.daemon_threads = True
        threading.Thread(target=s.serve_forever, daemon=True).start()
        with pytest.raises(arr.ArrRefused, match="error 500: Disk is full"):
            arr.Arr({"type": "radarr", "url": f"http://127.0.0.1:{s.server_port}", "api_key": "x"})._call("command", {})
        s.shutdown()


@pytest.mark.parametrize("headers", [True, False])
def test_answer_that_drips_in(monkeypatch, headers):
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            self.send_response(200)
            if headers:
                self.end_headers()
            else:
                self.flush_headers()
                self.wfile.write(b"X-Slow: ")
            try:
                while True:
                    self.wfile.write(b" ")
                    time.sleep(0.02)
            except OSError:
                pass
    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler) as s:
        threading.Thread(target=s.serve_forever, daemon=True).start()
        conn = {"type": "radarr", "url": f"http://127.0.0.1:{s.server_port}", "api_key": "x"}
        monkeypatch.setattr(arr, "MAX_WAIT", 0.2)
        with pytest.raises(arr.ArrError, match="in time"):
            arr.Arr(conn).get("movie")
        monkeypatch.setattr(arr, "MAX_WAIT", 30.0)
        with pytest.raises(Cancelled):
            arr.Arr(conn, stopped=lambda: True).get("movie")
        s.shutdown()


# --- the No sound page -------------------------------------------------------------------------------

MUTE = FakeVideo(1920, 1080, "hevc", 100.0, audio=[])
FINE = {"quality": {"id": 7, "name": "Bluray-1080p"}, "revision": {"version": 1}}


@pytest.fixture
def mute(srv, radarr, monkeypatch):
    """Two silent films. Radarr tracks Heat, and refuses Leo, although that is in the right folder."""
    monkeypatch.setattr(arr, "PAUSE", 0.01)
    os.unlink(srv.bad)
    srv.heat = old(mk(srv.good, 9, MUTE, 1))
    srv.leo = old(mk(srv.root / "Movies" / "Leo (2023)" / "Leo (2023).mkv", 8, MUTE, 2))
    old(mk(srv.root / "Movies" / "Paul (2011)" / "Paul (2011).mkv", 7, HD, 3))
    heat = {**movie("/movies/Heat (1995)/Heat (1995).mkv"), "monitored": True, "qualityProfileId": 1, "tags": []}
    heat["movieFile"]["quality"] = FINE
    leo = {"id": 2, "title": "Leo", "year": 2023, "path": "/movies/Leo (2023)", "tmdbId": 10, "monitored": False, "qualityProfileId": 1}
    radarr.movies = [heat, leo]

    def did(body):
        radarr.scanned = [m["movieFile"] for m in radarr.movies if m.get("movieFile")]
        if body["name"] == "ManualImport" and radarr.takes:
            f = body["files"][0]
            m = next(m for m in radarr.movies if m["id"] == f["movieId"])
            m["movieFile"] = {"id": 60, "path": f["path"], "quality": f["quality"]}
            radarr.scanned = [m["movieFile"]]
        if body["name"] == "MoviesSearch" and radarr.release:
            radarr.history.append({"id": 90 + len(radarr.history), "eventType": "grabbed", "sourceTitle": radarr.release, "movieId": body["movieIds"][0]})
    radarr.did, radarr.takes, radarr.release = did, True, "Film.1080p-GRP"
    radarr.history = [{"id": 3, "eventType": "grabbed", "sourceTitle": "Old.One"}, {"id": 4, "eventType": "downloadFolderImported"}]
    srv.folders("Movies")
    srv.lib.cfg.update(lambda d: d["schedule"].update(settle_min=0))
    srv.post("connections", radarr.conn(mappings=[{"remote": "/movies", "local": str(srv.root / "Movies")}]), 201)
    srv.check()

    def item(path):
        return next(i for i in srv.get("silent")["items"] if i["path"] == str(path))

    def plan(*files):
        return [r for g in srv.post("silent/plan", {"ids": [item(f)["id"] for f in files]}, 200)["groups"] for r in g["rows"]]

    def again(*files, state="done"):
        return srv.wait(srv.post("silent/again", {"plans": {r["id"]: r["plan"] for r in plan(*files)}})["id"], state)
    srv.item, srv.plan, srv.again = item, plan, again
    return srv


def test_silent_videos_are_listed(mute):
    d = mute.get("silent")
    assert [(i["title"], i["tracked"], i["why"], i["asked"]) for i in d["items"]] == [("Heat (1995)", "Radarr", None, None), ("Leo (2023)", None, None, None)]
    assert d["unread"] == 0 and mute.get("status")["silent"] == 2
    mute.post("silent/plan", {"ids": ["nope"]}, 409)
    mute.post("silent/plan", {"ids": []}, 400)
    mute.post("silent/again", {"plans": ["x"]}, 400)
    assert mute.get("history")["records"] == []


def test_silent_videos_without_radarr(srv):
    old(mk(srv.good, 9, MUTE, 1))
    srv.folders("Movies")
    (i,) = srv.get("silent")["items"]
    assert i["why"] == "Connect Radarr in Settings first" and srv.get("status")["silent"] == 1
    srv.post("silent/plan", {"ids": [i["id"]]}, 409)


def test_new_copy_of_a_tracked_film(mute, radarr):
    (r,) = mute.plan(mute.heat)
    assert (r["action"], r["was"], r["quality"], r["problem"], r["note"]) == ("replace", "Bluray-1080p", "Unknown", None, None) and radarr.posted == []
    j = mute.again(mute.heat)
    assert j.message == "1 of 1 new copy is being downloaded"
    assert j.results[0]["message"] == "Radarr is downloading Film.1080p-GRP. The silent file stays until that arrives."
    (put, body), (cmd, search) = radarr.posted
    assert put == "moviefile/5" and body["quality"]["quality"] == {"id": 0, "name": "Unknown"} and body["path"] == "/movies/Heat (1995)/Heat (1995).mkv"
    assert cmd == "command" and search["name"] == "MoviesSearch" and search["movieIds"] == [1]
    assert os.path.getsize(mute.heat) == 9 << 20 and mute.item(mute.heat)["asked"]["found"] == "Film.1080p-GRP"

    radarr.posted, radarr.release = [], None                    # asked again: its quality is what it should be by now
    j = mute.again(mute.heat)
    assert [b["name"] for _, b in radarr.posted] == ["MoviesSearch"] and not j.results[0]["ok"]
    assert j.results[0]["message"] == "Nothing was found that Radarr accepts. Radarr keeps looking for one."
    assert mute.item(mute.heat)["asked"]["found"] is None

    page = mute.item(mute.heat)["id"], mute.plan(mute.heat)[0]["plan"]
    old(mk(mute.heat, 11, HD, 8))                               # the new copy arrives, with the same name
    radarr.posted = []
    j = mute.wait(mute.post("silent/again", {"plans": dict([page])})["id"])
    assert "The file has changed since the last check" in j.results[0]["message"] and radarr.posted == []
    mute.check()
    assert [i["title"] for i in mute.get("silent")["items"]] == ["Leo (2023)"] and mute.lib.index.meta("again") == {}


def test_new_copy_of_a_film_that_radarr_refuses(mute, radarr):
    (r,) = mute.plan(mute.leo)
    assert (r["action"], r["was"], r["note"]) == ("take in", None, "Radarr doesn't monitor it, so it looks only this once")
    radarr.takes = False
    j = mute.again(mute.leo)
    assert "Radarr didn't take in the silent file" in j.results[0]["message"] and [b["name"] for _, b in radarr.posted] == ["ManualImport"]
    radarr.posted, radarr.takes = [], True
    j = mute.again(mute.leo, mute.heat)
    assert j.message == "2 of 2 new copies are being downloaded"
    names = [b.get("name") for _, b in radarr.posted]           # either film can be first
    assert names in (["ManualImport", "MoviesSearch", None, "MoviesSearch"], [None, "MoviesSearch", "ManualImport", "MoviesSearch"])
    f = radarr.posted[names.index("ManualImport")][1]["files"][0]
    assert (f["path"], f["folderName"], f["movieId"], f["quality"]["quality"]["id"]) == ("/movies/Leo (2023)/Leo (2023).mkv", "Leo (2023)", 2, 0)
    mute.wait(mute.post("check")["id"])
    assert mute.item(mute.leo)["tracked"] == "Radarr" and mute.item(mute.leo)["asked"]


def test_no_new_copy(mute, radarr):
    heat, leo = radarr.movies

    def problem(f=mute.heat):
        mute.check()
        r = mute.plan(f)[0]
        assert not mute.again(f).results[0]["ok"]
        mute.check()                                            # the one that follows by itself
        return r["problem"]
    (mute.root / "Movies" / "Leo (2023)" / "movie.nfo").write_text("<movie><tmdbid>10</tmdbid></movie>")
    radarr.queue = [{"movieId": 1, "title": "x"}, {"title": "something else"}]
    assert problem() == "Radarr is downloading a new copy already"
    radarr.queue = []
    radarr.profiles[0]["upgradeAllowed"] = False
    assert "Any, doesn't allow upgrades" in problem()
    radarr.profiles[0].update(upgradeAllowed=True, items=[{**radarr.profiles[0]["items"][0], "allowed": True}])
    assert "accepts even the lowest quality" in problem()
    radarr.profiles[0]["items"] = radarr.profiles[1]["items"]
    leo["path"] = "/movies/Leo"
    assert "Radarr uses the folder /movies/Leo for this title" in problem(mute.leo)
    leo["path"] = "/movies/Leo (2023)"
    leo["title"] = "Something else"
    assert "belongs to Something else (2023)" in problem(mute.leo)
    leo["title"] = "Leo"
    old(mk(mute.root / "Movies" / "Leo (2023)" / "Other.mkv", 7, HD, 5))
    leo["movieFile"] = {"id": 8, "path": "/movies/Leo (2023)/Other.mkv", "quality": FINE}
    mute.check()
    assert "Radarr already has another file for it, /movies/Leo (2023)/Other.mkv" in problem(mute.leo)
    os.unlink(mute.root / "Movies" / "Leo (2023)" / "Other.mkv")            # it can remember a file that is gone
    mute.check()
    assert mute.plan(mute.leo)[0]["problem"] is None
    was = heat["movieFile"]                                                 # changes that the last check hasn't seen
    heat["movieFile"] = {"id": 9, "path": "/movies/Heat (1995)/New.mkv", "quality": FINE}
    assert mute.plan(mute.heat)[0]["problem"] == "Radarr doesn't track it any more. Check the library first"
    heat["movieFile"] = was
    radarr.movies = [leo]
    assert mute.plan(mute.heat)[0]["problem"] == "Radarr doesn't have it any more. Check the library first"
    assert radarr.posted == []


def test_there_is_a_copy_with_sound_already(mute, radarr):
    """Radarr tracks neither of them."""
    good = old(mk(mute.root / "Movies" / "Leo (2023)" / "Leo (2023) 1080p.mkv", 7, HD, 5))
    mute.check()
    r = mute.plan(mute.leo)[0]
    assert r["problem"].startswith(f"You already have a copy with sound: {good}. Let Radarr track that one")
    assert not mute.again(mute.leo).results[0]["ok"] and radarr.posted == []


def test_search_that_fails_or_isnt_needed(mute, radarr):
    did, radarr.release = radarr.did, None
    radarr.did = lambda body: (did(body), radarr.broken.append(body["id"]) if body["name"] == "MoviesSearch" else None)
    assert "The search in Radarr failed" in mute.again(mute.heat).results[0]["message"]
    assert mute.item(mute.heat)["asked"] is None                # so it doesn't say that nothing was found
    plans = {r["id"]: r["plan"] for r in mute.plan(mute.heat)}
    real = mute.lib.plan_again

    def later(ids):                                             # it starts downloading right after the plan was made
        out = real(ids)
        radarr.queue, radarr.posted = [{"movieId": 1}], []
        return out
    mute.lib.plan_again = later
    j = mute.wait(mute.post("silent/again", {"plans": plans})["id"])
    assert j.results[0]["message"] == "Not done. Radarr is downloading a new copy already." and radarr.posted == []


def test_no_sound_page_before_the_first_check(srv):
    assert srv.get("silent") == {"items": [], "ready": False, "unread": 0, "unreadable": 0}


def test_video_types_can_be_changed(srv):
    assert ".mkv" in srv.get("settings")["engine"]["video_extensions"]
    srv.post("settings", {"engine": {"video_extensions": ["ISO", ".mkv"]}}, 200, "put")
    assert srv.lib.settings().video_extensions == [".iso", ".mkv"]
    srv.post("settings", {"engine": {"video_extensions": []}}, 200, "put")
    assert ".mp4" in srv.lib.settings().video_extensions


def test_new_copy_and_a_radarr_that_stops_answering(mute, radarr):
    radarr.refuse = "hang up"
    j = mute.again(mute.leo, mute.heat)
    texts = [r["message"] for r in j.results]
    assert "Look in Radarr how far it got" in texts[0] and texts[1] == "Not done. Radarr stopped answering before this one."
    radarr.refuse = "Nope"
    assert mute.again(mute.heat).results[0]["message"] == "Not done. Radarr answered with error 400: Nope."


def test_stop_during_a_search(mute, radarr):
    did = radarr.did

    def slow(body):
        did(body)
        if body["name"] == "MoviesSearch":
            radarr.running.append(body["id"])
    radarr.did, radarr.release = slow, None
    plans = {r["id"]: r["plan"] for r in mute.plan(mute.heat, mute.leo)}
    j = mute.runner.find(mute.post("silent/again", {"plans": plans})["id"])
    until = time.time() + 10
    while not radarr.running and time.time() < until:
        time.sleep(0.02)
    j.cancel.set()
    assert j.done.wait(10) and len(j.results) == 1 and "still searching" in j.results[0]["message"]
    assert "then stopped" in j.message


def test_protected_silent_film(srv, radarr):
    old(mk(srv.good, 9, MUTE, 1))
    radarr.movies = [{**movie(srv.good), "monitored": True, "qualityProfileId": 1}]
    radarr.movies[0]["movieFile"]["quality"] = FINE
    srv.folders("Movies", protected=["Movies/Heat (1995)"])
    srv.post("connections", radarr.conn(), 201)
    srv.check()
    (i,) = srv.get("silent")["items"]
    assert "protected folder" in srv.post("silent/plan", {"ids": [i["id"]]}, 200)["groups"][0]["rows"][0]["problem"]


def test_new_copies_of_episodes(known_show, sonarr):
    """S01E01 is tracked, S01E02 isn't. Both are in the folder that Sonarr uses."""
    srv, tv = known_show, known_show.tv
    os.unlink(tv / "Show" / "Season 01" / "Show - S01E01.mkv")
    one, two, odd = (old(mk(tv / "Show (2015)" / "Season 01" / f"Show - S01E0{n}.mkv", 6, MUTE, 90 + n)) for n in (1, 2, 9))
    sonarr.series[0].update(qualityProfileId=4, statistics={"episodeFileCount": 1, "sizeOnDisk": 5})
    sonarr.episodes[7] = [{"id": 31, "path": "/tv/Show (2015)/Season 01/Show - S01E01.mkv", "quality": FINE}]
    sonarr.numbers[7] = [{"id": 70 + n, "seasonNumber": 1, "episodeNumber": n, "hasFile": n == 1, "episodeFileId": 31 if n == 1 else 0,
                          "monitored": True} for n in (1, 2, 3)]

    def did(body):
        if body["name"] == "ManualImport":
            f = body["files"][0]
            sonarr.episodes[7].append({"id": 32, "path": f["path"], "quality": f["quality"]})
        if body["name"] == "EpisodeSearch" and body["episodeIds"] == [72]:
            sonarr.history += [{"id": 5, "eventType": "grabbed", "sourceTitle": "Show.S01E02-GRP", "episodeId": 72},
                               {"id": 6, "eventType": "grabbed", "sourceTitle": "Show.S01E03-GRP", "episodeId": 73}]
    sonarr.did = did
    srv.check()
    items = {i["path"]: i for i in srv.get("silent")["items"]}
    assert [(items[p]["episode"], items[p]["tracked"]) for p in (one, two, odd)] == [("S01E01", "Sonarr"), ("S01E02", None), ("S01E09", None)]
    rows = {r["path"]: r for r in srv.post("silent/plan", {"ids": [i["id"] for i in items.values()]}, 200)["groups"][0]["rows"]}
    assert (rows[one]["action"], rows[two]["action"]) == ("replace", "take in") and rows[odd]["problem"] == "Sonarr doesn't know S01E09 of this show"
    j = srv.wait(srv.post("silent/again", {"plans": {r["id"]: r["plan"] for r in rows.values()}})["id"])
    by = {r["path"]: r["message"] for r in j.results}
    assert by[one].startswith("Nothing was found") and by[two].startswith("Sonarr is downloading Show.S01E02-GRP.") and by[odd].startswith("Not done.")
    took = next(b for _, b in sonarr.posted if b.get("name") == "ManualImport")["files"][0]
    assert (took["seriesId"], took["episodeIds"], took["releaseType"]) == (7, [72], "singleEpisode")
    assert sonarr.episodes[7][0]["quality"]["quality"]["name"] == "Unknown"


def test_fix_a_known_movie(srv, radarr, monkeypatch):
    monkeypatch.setattr(arr, "PAUSE", 0.01)
    x = {**movie("/movies/Heat (1995) Remux/Heat.mkv"), "tags": []}         # Radarr still thinks it has a file
    radarr.movies = [x]
    os.unlink(srv.bad)
    srv.folders("Movies")
    srv.post("connections", radarr.conn(mappings=[{"remote": "/movies", "local": str(srv.root / "Movies")}]), 201)
    srv.check()
    (i,) = srv.get("untracked")["items"]
    (r,) = srv.post("untracked/plan", {"ids": [i["id"]]}, 200)["groups"][0]["rows"]
    assert (r["action"], r["folder"]) == ("link", "/movies/Heat (1995)")
    radarr.scanned = [{"id": 1, "path": "/movies/Heat (1995)/Heat (1995).mkv"}]
    radarr.refuse = "Path is already configured"
    j = srv.fixing([i["id"]])
    assert j.results[0]["message"] == "Not fixed. Radarr answered with error 400: Path is already configured."
    radarr.refuse, radarr.posted = None, []
    j = srv.fixing([i["id"]])
    assert j.results[0]["ok"] and [w for w, _ in radarr.posted] == ["movie/1?moveFiles=false", "command"]
    assert radarr.posted[1][1]["name"] == "RescanMovie"

    radarr.movies = [x]                                                     # and now with a video in that folder
    old(mk(srv.root / "Movies" / "Heat (1995) Remux" / "Heat.mkv", 7, HD, 96))
    srv.lib.cfg.update(lambda d: d["schedule"].update(settle_min=0))
    srv.check()

    def problem():
        return srv.post("untracked/plan", {"ids": [i["id"]]}, 200)["groups"][0]["rows"][0]["problem"]
    assert problem() == "Radarr already has another file for it: /movies/Heat (1995) Remux/Heat.mkv. Remove one of the two first"
    radarr.movies = [{k: v for k, v in x.items() if k != "movieFile"}]      # it doesn't know that one either
    srv.check()
    assert "already another video in /movies/Heat (1995) Remux" in problem()
    remux = srv.root / "Movies" / "Heat (1995) Remux"
    os.rename(remux / "Heat.mkv", remux / "Heat-trailer.mkv")
    srv.check()
    assert "still holds Heat-trailer.mkv, which isn't the movie itself" in problem()
    os.rename(remux / "Heat-trailer.mkv", remux / "Heat.mkv")
    x["path"] = "/movies/Heat (1995)"                                       # a second copy next to the one it has
    x["movieFile"] = {"path": "/movies/Heat (1995)/Heat (1995).mkv"}
    os.rename(srv.root / "Movies" / "Heat (1995) Remux" / "Heat.mkv", srv.root / "Movies" / "Heat (1995)" / "Heat 720p.mkv")
    radarr.movies = [x]
    srv.check()
    assert "already has another file for it: /movies/Heat (1995)/Heat (1995).mkv" in problem()
    x["movieFile"] = {"path": "/movies/Heat (1995)/Heat 720p.mkv"}          # it switched since the last check
    assert problem() == "Radarr tracks it by now. Check the library first"


def test_other_titles_and_the_second_year(srv, radarr):
    """What Radarr calls the Philosopher's Stone (2001) is the Sorcerer's Stone (2002) elsewhere."""
    d = srv.root / "Movies"
    lib = old(mk(d / "Harry Potter and the Philosopher's Stone (2001)" / "Harry Potter and the Philosopher's Stone (2001).mkv", 9, HD, 51))
    dl = old(mk(d / "HP" / "Harry.Potter.and.the.Sorcerers.Stone.2002.720p.mkv", 4, SD, 52))
    far = old(mk(d / "HP2" / "Harry.Potter.and.the.Sorcerers.Stone.1980.720p.mkv", 4, SD, 53))
    two = [old(mk(d / n / f"{n}.2010.mkv", 4, SD, 54 + i)) for i, n in enumerate(("Shared.Name", "First.Film"))]
    radarr.movies = [
        {**movie("/movies" + lib[len(str(d)):], 671, "Harry Potter and the Philosopher's Stone"), "year": 2001,
         "secondaryYear": 2002, "alternateTitles": [{"title": "Harry Potter and the Sorcerer's Stone"}]},
        *({"id": i, "title": t, "year": 2010, "tmdbId": i, "alternateTitles": [{"title": "Shared Name"}]}
          for i, t in ((8, "First Film"), (9, "Second Film")))]
    srv.folders("Movies")
    assert len(srv.groups()) == 1
    srv.post("connections", radarr.conn(mappings=[{"remote": "/movies", "local": str(d)}]), 201)
    srv.check()
    g = next(g for g in srv.groups() if lib in {c["path"] for c in g["copies"]})
    assert {c["path"] for c in g["copies"]} == {lib, dl} and g["matched_by"] == ["title"]
    assert "names_differ" not in g["flags"] and "another title" in " ".join(g["notes"])
    assert srv.copy(lib)["suggestion"] == "KEEP" and srv.copy(dl)["suggestion"] == "DELETE"
    loose = {c["path"] for x in srv.groups() for c in x["copies"]}
    assert far not in loose and not loose & set(two)            # wrong year, and a title that two films share


def test_other_titles_of_a_show(srv, sonarr):
    a = old(mk(srv.root / "TV" / "Money Heist" / "Season 01" / "Money Heist - S01E02.mkv", 9, HD, 61))
    b = old(mk(srv.root / "TV" / "x" / "La.Casa.de.Papel.S01E02.720p.mkv", 4, SD, 62))
    c = old(mk(srv.root / "TV" / "y" / "Money.Heist.Two.S01E02.720p.mkv", 4, SD, 63))
    sonarr.series = [{"id": 7, "title": "Money Heist", "year": 2017, "path": "/tv/Money Heist", "tvdbId": 327417,
                      "statistics": {"episodeFileCount": 1, "sizeOnDisk": 5},
                      "alternateTitles": [{"title": "La Casa de Papel", "seasonNumber": -1},
                                          {"title": "Money Heist Two", "seasonNumber": 2}]}]
    sonarr.episodes = {7: [{"id": 1, "path": "/tv" + a[len(str(srv.root / "TV")):]}]}
    srv.folders("TV")
    srv.post("connections", sonarr.conn(mappings=[{"remote": "/tv", "local": str(srv.root / "TV")}]), 201)
    srv.check()
    (g,) = srv.groups()
    assert {x["path"] for x in g["copies"]} == {a, b} and c not in {x["path"] for x in g["copies"]}
    assert srv.copy(b)["suggestion"] == "DELETE"


def test_same_file_under_two_tracked_names_still_gets_no_suggestion(srv, sonarr):
    """A wrong import: byte-identical, but Sonarr has it under two shows."""
    a = old(mk(srv.root / "TV" / "All Her Fault" / "All Her Fault - S01E07.mkv", 9, HD, 71))
    b = srv.root / "TV" / "Dragon Ball" / "Dragon Ball - S01E07.mkv"
    b.parent.mkdir()
    b.write_bytes(open(a, "rb").read())
    old(str(b))
    sonarr.series = [{"id": i, "title": t, "path": f"/tv/{t}", "tvdbId": i, "statistics": {"episodeFileCount": 1, "sizeOnDisk": 5}}
                     for i, t in ((1, "All Her Fault"), (2, "Dragon Ball"))]
    sonarr.episodes = {1: [{"id": 1, "path": "/tv/All Her Fault/All Her Fault - S01E07.mkv"}],
                       2: [{"id": 2, "path": "/tv/Dragon Ball/Dragon Ball - S01E07.mkv"}]}
    srv.folders("TV")
    srv.post("connections", sonarr.conn(mappings=[{"remote": "/tv", "local": str(srv.root / "TV")}]), 201)
    srv.check()
    (g,) = srv.groups()
    assert "names_differ" in g["flags"] and all(c["suggestion"] is None for c in g["copies"])


def test_saved_answer_of_an_older_version_is_asked_again(srv, sonarr):
    sonarr.series = [{"id": 7, "title": "Lost", "path": "/tv/Lost", "statistics": {"episodeFileCount": 1, "sizeOnDisk": 5}}]
    sonarr.episodes = {7: [{"id": 1, "path": "/tv/Lost/a.mkv"}]}
    before = {"series": {"7": [["/tv/Lost", 1, 5], ["/tv/Lost/a.mkv"], "Lost", {}]}}
    r = arr.Arr(sonarr.conn()).tracked(before, None, lambda p: True)
    assert r["files"] == [{"path": "/tv/Lost/a.mkv", "title": "Lost", "kind": "episode", "ids": {}, "numbers": None}]


def test_episodes_renamed_by_sonarr_are_still_recognised(srv, sonarr):
    """Same number of files, same size: only the names differ."""
    d = srv.root / "TV" / "Show" / "Season 01"
    a, b = str(d / "Show - S01E01.mkv"), str(d / "Show - S01E01 - Pilot.mkv")
    sonarr.series = [{"id": 7, "title": "Show", "path": "/tv/Show", "tvdbId": 5,
                      "statistics": {"episodeFileCount": 1, "sizeOnDisk": 5}}]
    sonarr.episodes = {7: [{"id": 1, "path": "/tv/Show/Season 01/Show - S01E01.mkv"}]}
    srv.folders("TV")
    srv.post("connections", sonarr.conn(mappings=[{"remote": "/tv", "local": str(srv.root / "TV")}]), 201)
    srv.check()
    assert paths.key(a) in srv.lib.view.tracked
    os.rename(a, b)
    sonarr.episodes = {7: [{"id": 1, "path": "/tv/Show/Season 01/Show - S01E01 - Pilot.mkv"}]}
    srv.check()
    assert paths.key(b) in srv.lib.view.tracked and paths.key(a) not in srv.lib.view.tracked


def test_other_spelling_of_the_same_path_is_recognised(srv, radarr):
    radarr.movies = [movie("/movies/HEAT.1995.720p/heat.1995.720p.MKV")]         # as seen over SMB
    srv.folders("Movies")
    srv.post("connections", radarr.conn(mappings=[{"remote": "/movies", "local": str(srv.root / "Movies")}]), 201)
    srv.check()
    assert srv.copy(srv.bad)["tracked"] and srv.copy(srv.bad)["suggestion"] is None
    assert arr.Names(["/m/Am\u00e9lie.mkv"]).find("/m/Ame\u0301lie.mkv") == "/m/Am\u00e9lie.mkv"


def test_nothing_is_moved_while_radarr_doesnt_answer(srv, radarr):
    srv.folders("Movies")
    srv.post("connections", radarr.conn(), 201)
    srv.check()
    radarr.close()
    body = {"copies": [{"copy": srv.copy(srv.bad)["id"]}]}
    j = srv.wait(srv.post("quarantine", body)["id"], "failed")
    assert "nothing was moved" in j.message and os.path.exists(srv.bad)
    assert srv.move(srv.bad, allow_tracked=True).results[0]["ok"]


def test_radarr_offline_keeps_the_last_answer(srv, radarr):
    radarr.movies = [movie("/movies/Heat.1995.720p/Heat.1995.720p.mkv")]
    srv.folders("Movies")
    srv.post("connections", radarr.conn(mappings=[{"remote": "/movies", "local": str(srv.root / "Movies")}]), 201)
    srv.check()
    radarr.close()
    srv.check()
    assert "last known files" in srv.get("status")["problems"][0] and srv.copy(srv.bad)["suggestion"] is None
    srv.restart()
    assert srv.copy(srv.bad)["tracked"]


def test_wrong_mapping_is_pointed_out(srv, radarr):
    radarr.movies = [movie("/movies/Heat.1995.720p/Heat.1995.720p.mkv")]
    srv.folders("Movies")
    srv.post("connections", radarr.conn(), 201)
    srv.check()
    assert "path mapping" in srv.get("status")["problems"][0]


def test_connection_errors_and_the_key(srv, radarr, sonarr):
    def error(**c):
        return srv.post("connections/test", radarr.conn(**c), 400)["error"]
    assert "did not accept the API key" in error(api_key="nope")
    assert "This is Radarr, not Sonarr" in error(type="sonarr")
    assert "can't be reached" in error(url="http://127.0.0.1:1")
    for bad in ("ftp://x", "nope", "http://user:pw@host", "http://h/?a=b", "http://h:abc", "http://h:99999"):
        assert "should look like" in error(url=bad)
    radarr.redirect = sonarr.url + "/api/v3/system/status"
    assert "redirects to" in error() and sonarr.asked == []         # the key isn't sent along
    radarr.redirect = None
    cid = srv.post("connections", radarr.conn(), 201)["connections"][0]["id"]
    srv.post(f"connections/{cid}", radarr.conn(api_key="", name="Films"), 200, "put")
    r = srv.post(f"connections/{cid}", radarr.conn(api_key="", url=sonarr.url), 400, "put")
    assert "again" in r["error"] and sonarr.asked == []


@pytest.mark.parametrize("reply", [b"SSH-2.0-OpenSSH_9.2\r\n",
                                   b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n10\r\nabc"])
def test_strange_answer_doesnt_stop_the_checks(srv, reply):
    import socket
    s = socket.create_server(("127.0.0.1", 0))

    def answer():
        while True:
            try:
                c, _ = s.accept()
            except OSError:
                return
            with c:
                c.recv(4096)
                c.sendall(reply)
    threading.Thread(target=answer, daemon=True).start()
    srv.post("connections", {"type": "radarr", "url": f"http://127.0.0.1:{s.getsockname()[1]}", "api_key": "secret",
                             "mappings": []}, 201)
    srv.folders("Movies")
    assert len(srv.groups()) == 1 and "Radarr" in srv.get("status")["problems"][0]
    s.close()


def test_path_translation():
    maps = [{"remote": "/tv", "local": "/mnt/media/Sonarr/"}, {"remote": "/tv/4k/", "local": "/mnt/uhd"}]
    assert arr.to_local("/tv/Show/a.mkv", maps) == "/mnt/media/Sonarr/Show/a.mkv"
    assert arr.to_local("/tv/4k/Show/a.mkv", maps) == "/mnt/uhd/Show/a.mkv"
    assert arr.to_local("/tvshows/a.mkv", maps) == "/tvshows/a.mkv"
    same = [f"/mnt/media/Radarr/M{i}/m{i}.mkv" for i in range(9)]
    assert all(arr.to_local(p, arr.detect_mappings(same, same)) == p for p in same)
    assert arr.detect_mappings(["/movies/A/a.mkv"], ["/x/B/b.mkv"]) == []


# --- jobs ----------------------------------------------------------------------------------------------------------

def test_stopping_finishes_the_current_file(srv, monkeypatch):
    more = [old(mk(srv.root / "Movies" / f"Ronin {i}" / f"Ronin (1998) {i}.mkv", 4 + i, SD, 30 + i)) for i in range(3)]
    srv.folders("Movies")
    real, begun = paths.rename, threading.Event()

    def slow(a, b):
        begun.set()
        time.sleep(0.4)
        real(a, b)
    monkeypatch.setattr(paths, "rename", slow)
    copies = [{"copy": c["id"]} for g in srv.groups() for c in g["copies"] if c["path"] != srv.good]
    j = srv.runner.find(srv.post("quarantine", {"copies": copies, "allow_all": True})["id"])
    assert begun.wait(10)
    assert srv.runner.stop(10)
    ok = [r["path"] for r in j.results if r["ok"]]
    assert len(ok) == 1 and not os.path.exists(ok[0]) and len(srv.lib.log.active()) == 1
    assert not srv.lib.log.unfinished() and sum(map(os.path.exists, [*more, srv.bad])) == 3


def test_move_is_reported_even_if_the_refresh_is_stopped(srv, monkeypatch):
    from dupdetect.engine.ioutil import Cancelled
    srv.folders("Movies")

    def stopped(job):
        raise Cancelled()
    monkeypatch.setattr(srv.lib, "_analyse", stopped)
    assert "1 file or folder moved" in srv.move(srv.bad).message and srv.lib.next_check == 0.0


def test_waiting_move_is_reported_when_the_app_stops(srv):
    srv.runner.submit("x", "Busy", lambda job: str(job.cancel.wait(10)))
    j = srv.runner.submit("quarantine", "Move", lambda job: "moved")
    assert srv.runner.stop(10) and j.done.is_set() and j.state == "cancelled"
    assert any("Not started" in x["message"] for x in srv.lib.index.jobs())


def test_schedule_changed_during_a_check(srv, monkeypatch):
    def check(job):
        srv.cfg.update(lambda d: d["schedule"].update(interval_min=5))
        return "ok"
    monkeypatch.setattr(srv.lib, "_check", check)
    srv.check()
    assert srv.lib.next_check - time.time() < 301


def test_scheduled_check_runs(srv):
    ran = threading.Event()
    due = [time.time() + 0.2]
    r = Runner(srv.lib.index, lambda: due[0], lambda: (ran.set(), due.__setitem__(0, None)))
    r.start()
    assert ran.wait(5) and r.stop(5)
