"""The HTTP side: login, the JSON API under /api/v1, and the static pages.

Like the Arr apps: log in with a browser, or send X-Api-Key. Moves only accept ids of results the
server itself found, never paths.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import os
import secrets
import tempfile
import threading
import time
import urllib.parse

from flask import Flask, Response, g, jsonify, request
from werkzeug.exceptions import HTTPException
from werkzeug.security import check_password_hash, generate_password_hash

from .. import __version__
from ..engine import export, ranking
from ..engine.config import Settings
from . import arr
from .jobs import Job, JobFailed, Runner
from .library import Library
from .store import Config

log = logging.getLogger("dupdetect.web")

COOKIE = "dupdetect_session"
SESSION_DAYS = 30
OPEN = {"/ping", "/api/v1/session", "/api/v1/setup", "/api/v1/login"}      # reachable without a login

# Engine settings that can be changed, with their limits.
NUMBERS = {"workers": (1, 16), "min_video_mb": (0, 100_000), "runtime_tolerance_min": (0, 120),
           "bitrate_tolerance_pct": (0, 90)}
LISTS = ("ignore_keywords", "extras_folders", "skip_folders", "video_extensions")


class Problem(Exception):
    def __init__(self, text: str, status: int = 400) -> None:
        super().__init__(text)
        self.status = status


class Throttle:
    """After a few wrong passwords, each further try from the same address has to wait."""

    def __init__(self, free: int = 5, wait: float = 15.0) -> None:
        self.free, self.wait = free, wait
        self._lock = threading.Lock()
        self._fails: dict[str, tuple[int, float]] = {}      # address -> how often, and when last

    def check(self, who: str) -> None:
        """Counts every try as a wrong one until ``ok``, so that many at once don't get more of them."""
        with self._lock:
            now = time.monotonic()
            n, last = self._fails.get(who, (0, now))
            if n >= self.free and now - last < self.wait:
                raise Problem(f"Too many wrong passwords. Try again in {self.wait:.0f} seconds.", 429)
            self._fails.pop(who, None)
            self._fails[who] = (n + 1 if now - last < 900 else 1, now)
            while len(self._fails) > 1000:
                del self._fails[next(iter(self._fails))]        # the oldest

    def ok(self, who: str) -> None:
        with self._lock:
            self._fails.pop(who, None)


def _secret(v) -> str | None:
    """A password or code that was sent, or None if it can't be one."""
    try:
        return v if isinstance(v, str) and len(v.encode()) <= 800 and len(v) <= 200 else None
    except UnicodeEncodeError:
        return None


def _body() -> dict:
    try:
        d = request.get_json(silent=True)
    except RecursionError:
        d = None
    if not isinstance(d, dict):
        raise Problem("Send a JSON object")
    return d


def _text(d: dict, k: str, limit: int = 500, required: bool = True) -> str:
    v = d.get(k, "")
    if not isinstance(v, str) or len(v) > limit or (required and not v.strip()):
        raise Problem(f"'{k}' is missing or not valid")
    return v.strip()


def _list_of(d: dict, k: str, kind: type, limit: int = 20_000) -> list:
    v = d.get(k)
    if not isinstance(v, list) or not v or not all(isinstance(x, kind) for x in v):
        raise Problem(f"'{k}' should be a list that isn't empty")
    if len(v) > limit:
        raise Problem(f"That is too many at once. Select at most {limit:,}")
    return v


def create_app(cfg: Config, lib: Library, runner: Runner) -> Flask:
    app = Flask(__name__, static_folder="static", static_url_path="/static")
    app.config["MAX_CONTENT_LENGTH"] = 4 * 1024 * 1024
    throttle = Throttle()
    auth_lock = threading.Lock()        # a login may not slip through while the password is being changed
    # Only who can read the log can create the login, not just anyone on the network who is first.
    app.setup_code = f"{secrets.token_hex(2)}-{secrets.token_hex(2)}"
    if not cfg.data["auth"]["password"]:
        # Whatever LOG_LEVEL is: without this code nobody gets in
        log.log(max(logging.WARNING, log.getEffectiveLevel()),
                "There is no login yet. Open the app and enter this set-up code: %s", app.setup_code)

    # --- who may do what --------------------------------------------------------------------
    def digest(token: str) -> str:
        return hashlib.sha256(token.encode("utf-8", "replace")).hexdigest()

    def page_key(token: str) -> str:
        """Browsers send a cookie to every port of a server, so also to other apps there. This, only our own page knows."""
        return hmac.new(cfg.data["auth"]["api_key"].encode(), token.encode("utf-8", "replace"), "sha256").hexdigest()

    def logged_in() -> bool:
        token = request.cookies.get(COOKIE)
        return (bool(token) and bool(cfg.data["auth"]["password"])
                and hmac.compare_digest(request.headers.get("X-Page-Key", "").encode(), page_key(token).encode())
                and lib.index.has_session(digest(token)))

    @app.before_request
    def guard():
        g.by_key = False
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            origin = request.headers.get("Origin")
            try:
                same = not origin or urllib.parse.urlsplit(origin).netloc == request.host
            except ValueError:
                same = False
            if not same:
                raise Problem("This request seems to come from another site. If you use a reverse proxy, let it pass on the "
                              "Host header unchanged (see docs/SETTINGS.md)", 403)
        if not request.path.startswith("/api/"):
            return
        key = request.headers.get("X-Api-Key")
        if key is not None:
            if not hmac.compare_digest(key.encode(), cfg.data["auth"]["api_key"].encode()):
                raise Problem("Wrong API key", 401)
            g.by_key = True
            return
        # Browsers don't let other sites send this header without asking first, which is never allowed here.
        if request.method not in ("GET", "HEAD", "OPTIONS") and request.headers.get("X-Requested-With") != "dupdetect":
            raise Problem("Missing X-Requested-With header", 403)
        if request.path not in OPEN and not logged_in():
            raise Problem("Please log in", 401)

    @app.after_request
    def headers(r: Response) -> Response:
        r.headers["Content-Security-Policy"] = ("default-src 'self'; img-src 'self' data:; object-src 'none'; "
                                                "base-uri 'none'; form-action 'self'; frame-ancestors 'none'")
        r.headers["X-Content-Type-Options"] = "nosniff"
        r.headers["Referrer-Policy"] = "no-referrer"
        r.headers.setdefault("Cache-Control", "no-store" if request.path.startswith("/api/") else "no-cache")
        return r

    @app.errorhandler(Problem)
    def on_problem(e: Problem):
        return jsonify(error=str(e)), e.status

    @app.errorhandler(HTTPException)
    def on_http(e: HTTPException):
        return jsonify(error=e.description), e.code

    @app.errorhandler(Exception)
    def on_error(e: Exception):
        log.exception("%s %r failed", request.method, request.path)
        return jsonify(error="Something went wrong. The details are in the log."), 500

    @app.get("/")
    def index():
        return app.send_static_file("index.html")

    @app.get("/ping")
    def ping():
        ok = runner.alive()
        return jsonify(status="OK" if ok else "Error"), 200 if ok else 500

    # --- login ---------------------------------------------------------------------------------
    def new_session(**answer) -> Response:
        token = secrets.token_urlsafe(32)
        r = jsonify(**answer, key=page_key(token))
        lib.index.add_session(digest(token), time.time() + SESSION_DAYS * 86400)
        https = request.is_secure or request.headers.get("X-Forwarded-Proto") == "https"
        r.set_cookie(COOKIE, token, max_age=SESSION_DAYS * 86400, httponly=True, samesite="Strict", secure=https)
        return r

    def new_password(d: dict) -> str:
        p = _secret(d.get("password"))
        if p is None or len(p) < 8:
            raise Problem("The password needs at least 8 characters")
        return generate_password_hash(p)

    def new_user(d: dict) -> str:
        user = _text(d, "username", 100)
        if _secret(user) is None:
            raise Problem("'username' is not valid")
        return user

    def confirm(d: dict) -> None:
        """Things that matter need the current password again."""
        who, p = request.remote_addr or "", _secret(d.get("current"))
        throttle.check(who)
        if p is None or not cfg.data["auth"]["password"] or not check_password_hash(cfg.data["auth"]["password"], p):
            raise Problem("The current password is wrong", 403)
        throttle.ok(who)

    @app.get("/api/v1/session")
    def session():
        return jsonify(setup=not cfg.data["auth"]["password"], user=cfg.data["auth"]["username"] if logged_in() else None,
                       version=__version__)

    @app.post("/api/v1/setup")
    def setup():
        d = _body()
        with auth_lock:
            if cfg.data["auth"]["password"]:
                raise Problem("The login has already been set", 403)
            who, code = request.remote_addr or "", _secret(d.get("code")) or ""
            throttle.check(who)
            if not hmac.compare_digest(code.strip().lower().encode(), app.setup_code.encode()):
                raise Problem("The set-up code is wrong. It is in the log of the container, and changes when that restarts", 403)
            throttle.ok(who)
            user, pw = new_user(d), new_password(d)
            lib.index.drop_session()        # after a forgotten password: old logins must not come back to life
            cfg.update(lambda c: c["auth"].update(username=user, password=pw, api_key=secrets.token_hex(16)))
            log.info("The login was created")
            return new_session(user=user)

    @app.post("/api/v1/login")
    def login():
        d, who = _body(), request.remote_addr or ""
        name, stored = cfg.data["auth"]["username"], cfg.data["auth"]["password"]
        if "X-Page-Key" not in request.headers:         # it couldn't use the answer, and would just ask again
            raise Problem("This page is from an older version of the app. Reload it and log in again")
        throttle.check(who)
        user, pw = _secret(d.get("username")), _secret(d.get("password"))
        good = (bool(stored) and user is not None and pw is not None
                and check_password_hash(stored, pw)
                and hmac.compare_digest(user.strip().casefold().encode(), name.casefold().encode()))
        if not good:
            log.warning("Failed login from %s", who)
            raise Problem("Wrong user name or password", 401)
        with auth_lock:
            if cfg.data["auth"]["password"] != stored:
                raise Problem("The password was just changed. Log in again", 401)
            throttle.ok(who)
            return new_session(user=name)

    @app.post("/api/v1/logout")
    def logout():
        lib.index.drop_session(digest(request.cookies.get(COOKIE, "")))
        r = jsonify(ok=True)
        r.delete_cookie(COOKIE)
        return r

    @app.post("/api/v1/password")
    def password():
        d = _body()
        with auth_lock:
            confirm(d)
            pw, user = new_password(d), new_user(d)
            cfg.update(lambda c: c["auth"].update(username=user, password=pw))
            lib.index.drop_session()            # log out everywhere else
            return new_session(ok=True)

    @app.post("/api/v1/apikey")
    def new_api_key():
        """The old one stops working at once. Page keys depend on it, so this also logs out everywhere else."""
        d = _body()
        with auth_lock:
            confirm(d)
            cfg.update(lambda c: c["auth"].update(api_key=secrets.token_hex(16)))
            lib.index.drop_session()
            log.info("A new API key was made")
            return new_session(api_key=cfg.data["auth"]["api_key"])

    # --- status and jobs ---------------------------------------------------------------------------
    def start_check() -> Job:
        return runner.submit("check", "Library check", lib.check, once=True)

    @app.get("/api/v1/status")
    def status():
        view, hidden = lib.view, set(cfg.data["hidden"])
        shown = [x for x in view.groups if x["id"] not in hidden] if view else []
        stats = view.result.stats if view else {}
        pending = runner.pending()
        return jsonify(
            version=__version__, configured=bool(lib.scan), ready=view is not None,
            last_check=lib.last_check, next_check=None if any(j.kind == "check" for j in pending) else lib.next_check,
            waiting=lib.waiting, problems=list(lib.problems.values()), jobs=[j.to_json() for j in pending],
            groups=len(shown), reclaimable=sum(x["reclaimable"] for x in shown),
            videos=stats.get("videos", 0), files=stats.get("files", 0),
            folder_pairs=sum(1 for p in view.pairs.values() if p.other) if view else 0,
            silent=sum(map(ranking.silent, view.result.videos)) if view else 0,
            view=f"{view.stamp}.{lib.new_requests}" if view else None)

    @app.post("/api/v1/check")
    def check():
        return jsonify(start_check().to_json()), 202

    @app.get("/api/v1/jobs")
    def jobs():
        return jsonify(running=[j.to_json() for j in runner.pending()], finished=lib.index.jobs())

    @app.get("/api/v1/jobs/<job_id>")
    def job(job_id: str):
        j = runner.find(job_id)
        if j is None:
            raise Problem("No such job", 404)
        return jsonify(j.to_json())

    @app.post("/api/v1/jobs/<job_id>/cancel")
    def cancel(job_id: str):
        j = runner.find(job_id)
        if j is None:
            raise Problem("No such job", 404)
        j.cancel.set()
        return jsonify(ok=True)

    @app.get("/api/v1/issues")
    def issues():
        return jsonify(issues=lib.issues, ignored=[
            {"path": p, "size": s, "reason": r} for p, s, r in (lib.view.result.ignored if lib.view else [])][:5000])

    # --- duplicates ---------------------------------------------------------------------------------
    def chosen() -> list[dict]:
        a = request.args
        hidden, q = set(cfg.data["hidden"]), a.get("q", "").casefold()
        kind, only = a.get("kind", ""), a.get("only", "")
        tests = {
            "": lambda x: True, "hidden": lambda x: True,
            "suggested": lambda x: any(c["suggestion"] == "DELETE" for c in x["copies"]),
            "check": lambda x: not any(c["suggestion"] == "DELETE" for c in x["copies"]),
            "exact": lambda x: "exact" in x["flags"],
            "edition": lambda x: "edition" in x["flags"],
            "same_folder": lambda x: "same_folder" in x["flags"],
        }
        if only not in tests:
            raise Problem("Unknown filter")
        out = [x for x in (lib.view.groups if lib.view else [])
               if (x["id"] in hidden) == (only == "hidden") and kind in ("", x["kind"]) and tests[only](x)
               and (not q or q in x["title"].casefold() or any(q in c["path"].casefold() for c in x["copies"]))]
        orders = {"reclaimable": lambda x: (-x["reclaimable"], x["title"].casefold()),
                  "size": lambda x: (-x["size"], x["title"].casefold()),
                  "copies": lambda x: (-len(x["copies"]), x["title"].casefold()),
                  "title": lambda x: x["title"].casefold()}
        out.sort(key=orders.get(a.get("sort", ""), orders["reclaimable"]))
        return out

    @app.get("/api/v1/groups")
    def groups():
        found = chosen()
        start, n = request.args.get("offset", 0, int), min(max(request.args.get("limit", 50, int), 1), 500)
        return jsonify(total=len(found), reclaimable=sum(x["reclaimable"] for x in found),
                       groups=found[max(start, 0):max(start, 0) + n])

    @app.get("/api/v1/groups/suggested")
    def suggested():
        return jsonify(copies=[{"id": c["id"], "size": c["size"]} for x in chosen() for c in x["copies"]
                               if c["suggestion"] == "DELETE"])

    @app.post("/api/v1/groups/<gid>/hide")
    @app.post("/api/v1/groups/<gid>/show", defaults={"hide": False})
    def hide(gid: str, hide: bool = True):
        if hide and not any(x["id"] == gid for x in (lib.view.groups if lib.view else [])):
            raise Problem("No such group", 404)
        cfg.update(lambda c: c.update(hidden=[h for h in c["hidden"] if h != gid] + ([gid] if hide else [])))
        return jsonify(ok=True)

    @app.get("/api/v1/export.csv")
    def export_csv():
        fd, tmp = tempfile.mkstemp(dir=lib.folder, suffix=".csv")
        os.close(fd)
        try:
            export.write_csv(tmp, lib.view.result.groups if lib.view else [])
            with open(tmp, "rb") as f:
                data = f.read()
        finally:
            os.remove(tmp)
        return Response(data, mimetype="text/csv",
                        headers={"Content-Disposition": "attachment; filename=duplicates.csv"})

    @app.get("/api/v1/folders")
    def folders():
        v = lib.view
        return jsonify(pairs=[v.pair_json(i) for i in v.pairs] if v else [])

    @app.get("/api/v1/untracked")
    def untracked():
        return jsonify(lib.untracked())

    @app.post("/api/v1/untracked/plan")
    def plan_fixes():
        try:
            groups = lib.plan_fixes(_list_of(_body(), "ids", str, 2000))
        except JobFailed as e:
            raise Problem(str(e), 409)
        except arr.ArrError as e:
            raise Problem(str(e))
        return jsonify(mark=arr.MARK, groups=[{
            "app": g["app"], "name": g["name"], "profiles": g["have"]["profiles"], "profile": g["have"]["profile"],
            "tags": sorted(g["have"]["tags"], key=str.casefold),
            "rows": [{**{k: r[k] for k in ("id", "title", "files", "folder", "problem", "action", "was", "note", "plan")},
                      "moves": [arr.to_remote(src, g["conn"]["mappings"]) for src, _ in r["moves"]],
                      "tags": [{"label": t, "by": n, "new": t not in g["have"]["tags"]} for t, n in r["tags"].items()]}
                     for r in g["rows"]],
        } for g in groups])

    def plans_of(d: dict) -> dict[str, str]:
        plans = d.get("plans")
        if not isinstance(plans, dict) or not 0 < len(plans) <= 2000 or not all(isinstance(p, str) for p in plans.values()):
            raise Problem("'plans' is not valid")
        return plans

    def then_check(job: Job, fn) -> str:
        message = fn()
        try:
            start_check()       # also after Stop: some may have been done
        except JobFailed:
            pass                # the app is being stopped, and checks again when it starts
        return message

    @app.get("/api/v1/silent")
    def silent():
        return jsonify(lib.silent())

    @app.post("/api/v1/silent/plan")
    def plan_again():
        try:
            groups = lib.plan_again(_list_of(_body(), "ids", str, 2000))
        except JobFailed as e:
            raise Problem(str(e), 409)
        except arr.ArrError as e:
            raise Problem(str(e))
        return jsonify(groups=[{"name": g["name"], "rows": [
            {**{k: r[k] for k in ("id", "title", "path", "action", "problem", "note", "was", "plan")},
             "quality": r["quality"] and r["quality"]["name"]} for r in g["rows"]]} for g in groups])

    @app.post("/api/v1/silent/again")
    def get_again():
        plans = plans_of(_body())
        return jsonify(runner.submit("again", f"New copies of {len(plans)} silent video(s)", lambda job: then_check(
            job, lambda: lib.get_again(job, plans))).to_json()), 202

    @app.post("/api/v1/untracked/fix")
    def fix_titles():
        d = _body()
        plans = plans_of(d)
        how: dict = {"monitor": d.get("monitor") is True, "mark": d.get("mark") is True}
        for k in ("sonarr", "radarr"):
            x = d.get(k) or {}
            tags = x.get("tags", []) if isinstance(x, dict) else None
            if not isinstance(tags, list) or not all(isinstance(t, str) for t in tags):
                raise Problem(f"'{k}' is not valid")
            how[k] = {"profile": x.get("profile"), "tags": tags}

        return jsonify(runner.submit("fix", f"Fix {len(plans)} title(s)", lambda job: then_check(
            job, lambda: lib.fix_titles(job, plans, how))).to_json()), 202

    # --- decisions -----------------------------------------------------------------------------------
    def make_plan(d: dict):
        tracked = d.get("allow_tracked") is True
        try:
            if "folders" in d:
                return lib.plan_folders(_list_of(d, "folders", dict), d.get("allow_unique") is True, tracked)
            return lib.plan_copies(_list_of(d, "copies", dict), d.get("allow_all") is True, tracked)
        except (KeyError, TypeError):
            raise Problem("The results have changed since this page was loaded. Look at them again first.", 409)

    def plan_json(plan) -> dict:
        return {"problems": plan.problems, "notes": plan.notes, "size": plan.total_size, "files": plan.entry_count,
                "items": [{"title": i.group_title, "scope": i.scope, "size": i.total_size,
                           "entries": [{"path": e.src, "size": e.size, "kind": e.kind} for e in i.entries],
                           "keeps": [p for p, _, _ in i.keepers[:20]]} for i in plan.items]}

    @app.post("/api/v1/plan")
    def plan():
        p = make_plan(_body())
        return jsonify({**plan_json(p), "destinations": [] if p.problems else lib.destinations(p)})

    @app.post("/api/v1/quarantine")
    def quarantine():
        d = _body()
        p = make_plan(d)
        if p.problems:
            return jsonify(error=p.problems[0], **plan_json(p)), 409
        tracked = d.get("allow_tracked") is True
        j = runner.submit("quarantine", f"Quarantine {p.entry_count} file(s)",
                          lambda job: lib.quarantine(job, p, tracked))
        return jsonify(j.to_json()), 202

    @app.get("/api/v1/quarantine")
    def in_quarantine():
        return jsonify(items=lib.items_json())

    def known_items(d: dict) -> list[str]:
        ids, have = list(dict.fromkeys(_list_of(d, "items", str))), lib.items()
        if any(i not in have for i in ids):
            raise Problem("The quarantine has changed since this page was loaded. Look at it again first.", 409)
        return ids

    @app.post("/api/v1/quarantine/restore")
    def restore():
        ids = known_items(_body())
        j = runner.submit("restore", f"Restore {len(ids)} item(s)", lambda job: lib.restore(job, ids))
        return jsonify(j.to_json()), 202

    @app.post("/api/v1/quarantine/delete")
    def delete():
        d = _body()
        ids = known_items(d)
        if d.get("confirm") != "delete permanently":
            raise Problem("Permanent deletion needs \"confirm\": \"delete permanently\"")
        j = runner.submit("delete", f"Permanently delete {len(ids)} item(s)", lambda job: lib.delete(job, ids))
        return jsonify(j.to_json()), 202

    @app.post("/api/v1/quarantine/forget-missing")
    def forget():
        ids = known_items(_body())
        return jsonify(runner.submit("forget", "Tidy up the quarantine list",
                                     lambda job: lib.forget_missing(job, ids)).to_json()), 202

    @app.get("/api/v1/history")
    def history():
        return jsonify(records=lib.history())

    # --- settings ---------------------------------------------------------------------------------------
    def settings_json() -> dict:
        c, s = cfg.data, lib.settings()
        return {"username": c["auth"]["username"], "api_key": c["auth"]["api_key"],
                "folders": [{"path": p, "protected": p in lib.protected} for p in lib.scan]
                + [{"path": p, "protected": True} for p in lib.protected if p not in lib.scan],
                "schedule": c["schedule"],
                "engine": {k: getattr(s, k) for k in (*NUMBERS, *LISTS, "full_hash")},
                "connections": [{**{k: v for k, v in x.items() if k != "api_key"}, "has_key": bool(x["api_key"])}
                                for x in c["connections"]]}

    @app.get("/api/v1/settings")
    def settings():
        return jsonify(settings_json())

    @app.put("/api/v1/settings")
    def save_settings():
        d, new = _body(), {}
        if "schedule" in d:
            s = d["schedule"] if isinstance(d["schedule"], dict) else {}
            new["schedule"] = {"interval_min": number(s, "interval_min", 5, 10_080),
                               "settle_min": number(s, "settle_min", 1, 1440)}
        if "engine" in d:
            new["engine"] = check_engine(d["engine"])
        cfg.update(lambda c: c.update(new))
        if "engine" in d:
            start_check()
        elif "schedule" in d and lib.last_check:
            lib.next_check = lib.last_check + new["schedule"]["interval_min"] * 60
            runner.wake()
        return jsonify(settings_json())

    def number(d: dict, k: str, low: float, high: float):
        v = d.get(k)
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not low <= v <= high:
            raise Problem(f"'{k}' should be a number from {low} to {high}")
        return v

    def check_engine(v) -> dict:
        if not isinstance(v, dict):
            raise Problem("'engine' should be an object")
        out = dict(cfg.data["engine"])
        for k, (low, high) in NUMBERS.items():
            if k in v:
                out[k] = number(v, k, low, high)
        for k in LISTS:
            if k in v:
                if not isinstance(v[k], list) or not all(isinstance(x, str) and len(x) <= 200 for x in v[k]):
                    raise Problem(f"'{k}' should be a list of words")
                out[k] = list(dict.fromkeys(x.strip().lower() for x in v[k] if x.strip()))
        if "full_hash" in v:
            out["full_hash"] = v["full_hash"] is True
        Settings.from_dict(out)
        return out

    # --- Radarr and Sonarr -----------------------------------------------------------------------------------
    def connection(d: dict, old: dict | None) -> dict:
        kind = _text(d, "type", 20)
        if kind not in arr.NAMES:
            raise Problem("The type should be radarr, sonarr or seerr")
        try:
            url = arr.check_url(_text(d, "url", 500))
        except ValueError as e:
            raise Problem(str(e))
        key = _text(d, "api_key", 200, required=False)
        if not key:
            if not old or old["url"] != url:        # never send a stored key to a new address
                raise Problem("Enter the API key" + (" again, because the address changed" if old else ""))
            key = old["api_key"]
        if not key.isascii() or not key.isprintable():
            raise Problem("That isn't a valid API key")
        maps = d.get("mappings") or []
        if not isinstance(maps, list) or len(maps) > 50 or not all(isinstance(m, dict) for m in maps):
            raise Problem("'mappings' should be a list")
        maps = [{"remote": _text(m, "remote", 4000), "local": _text(m, "local", 4000)} for m in maps]
        return {"id": old["id"] if old else secrets.token_hex(4), "type": kind,
                "name": _text(d, "name", 50, required=False) or arr.NAMES[kind], "url": url, "api_key": key,
                "enabled": d.get("enabled", True) is True, "mappings": maps}

    def find_connection(cid) -> dict | None:
        return next((c for c in cfg.data["connections"] if c["id"] == cid), None)

    @app.post("/api/v1/connections")
    def add_connection():
        c = connection(_body(), None)
        cfg.update(lambda x: x["connections"].append(c))
        start_check()
        return jsonify(settings_json()), 201

    @app.put("/api/v1/connections/<cid>")
    def change_connection(cid: str):
        old = find_connection(cid)
        if old is None:
            raise Problem("No such connection", 404)
        c = connection(_body(), old)
        told = lib.shrunk.pop(cid, None)
        if any(c[k] != old[k] for k in ("type", "url", "api_key")):     # perhaps another server: that gets its own warning
            lib.renewed.pop(cid, None)
        elif told is not None:                                          # only a yes from someone who was told about it
            lib.renewed[cid] = told
        cfg.update(lambda x: x.update(connections=[c if o["id"] == cid else o for o in x["connections"]]))
        start_check()
        return jsonify(settings_json())

    @app.delete("/api/v1/connections/<cid>")
    def remove_connection(cid: str):
        cfg.update(lambda x: x.update(connections=[o for o in x["connections"] if o["id"] != cid]))
        start_check()
        return jsonify(settings_json())

    @app.post("/api/v1/connections/test")
    def test_connection():
        d = _body()
        c = connection(d, find_connection(d.get("id")))
        try:
            a = arr.Arr(c, timeout=15)
            version = a.version()
            answer = a.tracked()
            files = [f["path"] for f in answer["files"]]
        except arr.ArrError as e:
            raise Problem(str(e))
        have = arr.Names(f.path for x in lib.dirs.values() for f in x.files)
        found = arr.detect_mappings(files, have.exact)

        def hits(maps: list[dict]) -> int:
            return sum(have.find(arr.to_local(p, maps)) is not None for p in files)
        return jsonify(app=a.app, version=version, requests=len(answer.get("requests", [])),
                       files=len(files), indexed=len(have.exact), matched=hits(c["mappings"]),
                       suggested=found, suggested_matched=hits(found), example=files[0] if files else None)

    return app
