"""Drives the web pages in a real browser, against a throwaway app with a sample library.

    python tools/ui_check.py <folder for screenshots> <media folder>

Needs playwright, a Chromium at $CHROMIUM, and the set-up code from the app's log in $SETUP_CODE. The app must be
fresh (no login yet) and reachable at http://127.0.0.1:8585; a stand-in for Radarr is started on port 7878.
"""
import http.server
import json
import os
import re
import sys
import threading
import time

from playwright.sync_api import expect, sync_playwright

OUT, MEDIA = sys.argv[1], sys.argv[2]
URL = "http://127.0.0.1:8585/"
trouble: list[str] = []
added: list[dict] = []


class Radarr(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        good = self.headers.get("X-Api-Key") == "test-key"
        movies = []
        for d in sorted(os.listdir(f"{MEDIA}/Movies")):
            vids = [f for f in sorted(os.listdir(f"{MEDIA}/Movies/{d}")) if f.endswith(".mkv")] \
                if os.path.isdir(f"{MEDIA}/Movies/{d}") else []
            if vids and re.search(r"\(\d{4}\)$", d) and d != "Matrix (1999)":       # added from the Untracked page
                movies.append({"title": d[:-7], "year": int(d[-5:-1]), "path": f"/movies/{d}",
                               "movieFile": {"path": f"/movies/{d}/{vids[0]}"}})
        body = {"appName": "Radarr", "version": "7.0.3"} if self.path.endswith("status") else movies
        what = self.path.split("?")[0].removeprefix("/api/v3/")
        body = {"qualityprofile": [{"id": 1, "name": "Any"}, {"id": 2, "name": "HD"}], "rootfolder": [{"path": "/movies"}],
                "tag": [{"id": 1, "label": "3 - joe"}, {"id": 2, "label": "kids"}], "command": [],
                "moviefile": [{"id": n, "path": f"/movies/Matrix (1999)/{f}"} for n, f in enumerate(os.listdir(f"{MEDIA}/Movies/Matrix (1999)"))],
                "movie/lookup/tmdb": {"title": "The Matrix", "year": 1999, "tmdbId": 603}}.get(what, body)
        if self.path.startswith("/api/v1/"):            # the same address also plays Seerr
            body = {"version": "3.5.2", "commitTag": "x"} if self.path.endswith("status") else {"results": [
                {"type": "movie", "status": 2, "createdAt": "2024-03-01T08:00:00.000Z", "media": {"tmdbId": 603},
                 "requestedBy": {"id": 3, "displayName": "Robin"}}]}
        self.send_response(200 if good else 401)
        self.end_headers()
        self.wfile.write(json.dumps(body).encode() if good else b"")

    def do_POST(self):
        added.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
        self.send_response(201)
        self.end_headers()
        self.wfile.write(json.dumps({"id": 50 + len(added)}).encode())


threading.Thread(target=http.server.ThreadingHTTPServer(("127.0.0.1", 7878), Radarr).serve_forever, daemon=True).start()

with sync_playwright() as p:
    browser = p.chromium.launch(executable_path=os.environ["CHROMIUM"], args=["--no-sandbox"])
    ctx = browser.new_context(viewport={"width": 1360, "height": 900}, color_scheme="dark",
                              device_scale_factor=float(os.environ.get("SCALE", 1)))
    page = ctx.new_page()
    page.set_default_timeout(15_000)
    expect.set_options(timeout=15_000)
    page.on("console", lambda m: trouble.append(f"console {m.type}: {m.text}") if m.type in ("error", "warning") else None)
    page.on("pageerror", lambda e: trouble.append(f"script error: {e}"))
    page.on("dialog", lambda d: (trouble.append(f"dialog: {d.message}"), d.dismiss()))
    page.on("response", lambda r: trouble.append(f"{r.status} {r.request.method} {r.url}") if r.status >= 400 else None)

    def shot(name, full=False):
        page.screenshot(path=f"{OUT}/{name}.png", full_page=full)

    def go(name):
        page.get_by_role("navigation").get_by_role("link", name=re.compile("^" + name)).click()
        expect(page.get_by_role("heading", level=1, name=name)).to_be_visible()

    def toast(text):
        expect(page.locator(".toast", has_text=text).last).to_be_visible(timeout=30_000)

    # First visit
    page.goto(URL)
    page.get_by_label("Set-up code").fill("0000-0000")
    page.get_by_label("User name").fill("tester")
    page.get_by_label("Password", exact=True).fill("test password")
    page.get_by_label("Password again").fill("something else")
    page.get_by_role("button", name="Create login").click()
    expect(page.get_by_role("alert")).to_contain_text("not the same")
    page.get_by_label("Password again").fill("test password")
    page.get_by_role("button", name="Create login").click()
    expect(page.get_by_role("alert")).to_contain_text("set-up code is wrong")
    page.get_by_label("Set-up code").fill("1a2b-3c4d")
    shot("01-setup")
    page.get_by_label("Set-up code").fill(os.environ["SETUP_CODE"])
    page.get_by_role("button", name="Create login").click()

    # Duplicates
    expect(page.locator(".group").first).to_be_visible(timeout=60_000)
    expect(page.locator(".group", has_text="onerror").first).to_be_attached()       # a hostile file name is only text
    groups = page.locator(".group").count()
    shot("02-duplicates")
    with page.expect_download() as got:
        page.get_by_role("button", name="Export CSV").click()
    assert "group_title" in open(got.value.path(), encoding="utf-8-sig").readline()
    page.get_by_label("Search").fill("expanse")
    expect(page.locator(".group h3", has_text="Matrix")).to_have_count(0)
    page.get_by_label("Search").fill("")
    expect(page.locator(".group")).to_have_count(groups)
    page.get_by_label("Filter").select_option("edition")
    expect(page.locator(".group").first).to_contain_text("Different edition")
    page.get_by_label("Filter").select_option("")
    page.get_by_role("button", name="Select all suggested").click()
    expect(page.locator(".selection")).to_contain_text("selected")
    chosen = int(re.search(r"\d+", page.locator(".selection").inner_text()).group())
    shot("03-selected")
    page.get_by_role("button", name="Move to quarantine...").click()
    move = page.get_by_role("dialog").get_by_role("button", name="Move to quarantine")
    expect(move).to_be_enabled()
    shot("04-plan")
    move.click()
    toast("moved to quarantine")
    expect(page.locator(".selection")).to_be_hidden()
    left = page.locator(".group").count()
    print(f"{groups} groups, {chosen} copies moved, {left} groups left")
    assert left < groups

    # Every copy of a group: needs an extra tick
    first = page.locator(".group").filter(has_not=page.locator(".copy > input[type=checkbox]:disabled")).first
    for box in first.locator(".copy > input[type=checkbox]").all():
        box.check()
    page.get_by_role("button", name="Move to quarantine...").click()
    expect(page.get_by_role("dialog").locator(".notice.bad").first).to_contain_text("Every copy")
    expect(move).to_be_disabled()
    page.get_by_role("dialog").get_by_label("Allow removing every copy of a group").check()
    expect(move).to_be_enabled()
    shot("05-every-copy")
    page.get_by_role("dialog").get_by_role("button", name="Cancel").click()
    page.get_by_role("button", name="Clear").click()

    # Quarantine: restore everything
    go("Quarantine")
    page.get_by_label("Select everything").check()
    shot("06-quarantine")
    page.get_by_role("button", name="Delete permanently...").click()
    expect(page.get_by_role("dialog").get_by_role("button", name="Delete permanently")).to_be_disabled()
    page.get_by_role("dialog").get_by_role("button", name="Cancel").click()
    page.get_by_role("button", name="Restore").click()
    toast("restored")
    expect(page.locator(".empty")).to_contain_text("The quarantine is empty")
    go("Duplicates")
    expect(page.locator(".group")).to_have_count(groups, timeout=30_000)

    # Hide and show
    title = page.locator(".group h3").first.inner_text()
    page.locator(".group").first.get_by_role("button", name="Hide").click()
    expect(page.locator(".group")).to_have_count(groups - 1)
    page.get_by_label("Filter").select_option("hidden")
    expect(page.locator(".group h3")).to_have_text([title])
    page.get_by_role("button", name="Show again").click()
    page.get_by_label("Filter").select_option("")
    expect(page.locator(".group")).to_have_count(groups)

    # Folders
    go("Folders")
    expect(page.locator(".side").first).to_be_visible()
    shot("07-folders", True)
    page.get_by_role("button", name="Move this folder to quarantine...").first.click()
    expect(page.get_by_role("dialog")).to_contain_text("the whole folder")
    shot("08-folder-plan")
    page.get_by_role("dialog").get_by_role("button", name="Move to quarantine").click()
    toast("moved to quarantine")

    # Radarr
    go("Settings")
    page.get_by_role("button", name="Add Radarr").click()
    d = page.get_by_role("dialog")
    d.get_by_label("Address").fill("http://127.0.0.1:7878")
    d.get_by_label("API key").fill("wrong")
    d.get_by_role("button", name="Test").click()
    expect(d.locator(".notice")).to_contain_text("did not accept the API key")
    d.get_by_label("API key").fill("test-key")
    d.get_by_role("button", name="Test").click()
    expect(d.locator(".notice")).to_contain_text("Connected to Radarr 7.0.3")
    expect(d.get_by_label("Path in Radarr")).to_have_value("/movies")
    shot("09-radarr")
    d.get_by_role("button", name="Save").click()
    toast("Saved")
    expect(page.locator("main")).to_contain_text("http://127.0.0.1:7878")
    shot("10-settings", True)
    page.get_by_label("Check every (minutes)").fill("30")
    page.locator("form", has_text="Schedule").get_by_role("button", name="Save").click()
    toast("Saved")
    go("Duplicates")
    expect(page.locator(".tag.app").first).to_be_visible(timeout=30_000)
    for i in page.locator(".copy", has=page.locator(".tag.app")).all():
        assert i.locator(".tag.remove").count() == 0, "a tracked copy is suggested for removal"

    # Untracked
    go("Untracked")
    expect(page.locator("main")).to_contain_text("Shows are left out")
    go("Settings")
    page.get_by_role("button", name="Add Seerr").click()
    d.get_by_label("Address").fill("http://127.0.0.1:7878")
    d.get_by_label("API key").fill("test-key")
    expect(d).not_to_contain_text("Paths")
    d.get_by_role("button", name="Test").click()
    expect(d.locator(".notice")).to_contain_text("It has 1 request.")
    shot("15-seerr")
    d.get_by_role("button", name="Save").click()
    toast("Saved")
    go("Untracked")
    expect(page.get_by_label("Requested by")).to_be_visible(timeout=30_000)
    titles = page.locator("button.show")
    n = titles.count()
    assert n > 0
    titles.first.click()
    expect(page.locator(".more:not([hidden]) td.path").first).to_be_visible()
    shot("16-untracked", True)
    page.get_by_label("Select Matrix (1999)", exact=True).check()
    page.get_by_role("button", name="Fix...").click()
    expect(d).to_contain_text("3-robin (new)")
    expect(d).to_contain_text("/movies/Matrix (1999)")
    shot("17-add")
    d.get_by_text("More tags for all of these").click()
    d.get_by_label("kids").check()
    d.get_by_role("button", name="Fix 1 title").click()
    toast("1 of 1 title added")
    expect(page.locator(".selection")).to_be_hidden()
    assert [b.get("label") for b in added] == ["3-robin", "duplicatedectarr", None], added
    assert added[2]["path"] == "/movies/Matrix (1999)" and added[2]["monitored"] is False and 2 in added[2]["tags"], added
    # Every kind of fix, with a made-up plan
    def row(title, action, **more):
        return {"id": title, "title": title, "files": 9, "folder": f"/tv/{title}", "problem": None, "action": action, "was": f"/tv/{title}",
                "note": None, "moves": [], "tags": [], **more}
    page.route("**/untracked/plan", lambda r: r.fulfill(json={"mark": "duplicatedectarr", "groups": [{
        "app": "sonarr", "name": "Sonarr", "profiles": [{"id": 1, "name": "Any"}], "profile": 1, "tags": ["kids"], "rows": [
            row("Severance", "link", was="/tv/Severance", folder="/tv/Severance (2022)", tags=[{"label": "6-sam", "by": "Sam", "new": False}]),
            row("The Bear", "move", moves=[f"/tv/The Bear (2022)/Season {n}" for n in (1, 2)], note="1 of its files has no sound, so Sonarr refuses that"),
            row("Andor", "rescan"), row("Silo", "add", problem="Its file has no sound, so Sonarr refuses it. It has to be downloaded again")]}]}))
    page.get_by_label("Select Matrix (1999)", exact=True).check()
    page.get_by_role("button", name="Fix...").click()
    for text in ("Move 2 season folders", "Point Sonarr to the right folder", "will look there again", "Will be left out", "Only the season folders"):
        expect(d).to_contain_text(text)
    expect(d).not_to_contain_text("Titles that are added")
    expect(d.get_by_role("button", name="Fix 3 titles")).to_be_enabled()
    shot("18-fix")
    d.get_by_role("button", name="Cancel").click()
    page.get_by_role("button", name="Clear").click()
    page.unroute("**/untracked/plan")
    page.get_by_label("Search").fill("no such title")
    expect(page.locator("main")).to_contain_text("Nothing matches.")
    page.get_by_label("Search").fill("")
    expect(titles).to_have_count(n)
    page.set_viewport_size({"width": 390, "height": 844})
    wide = page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")
    assert wide <= 0, f"the Untracked page is {wide} px too wide on a phone"
    page.set_viewport_size({"width": 1360, "height": 900})

    # No sound
    go("No sound")
    expect(page.locator("tbody")).to_contain_text("Quiet (2020)")
    expect(page.locator("tbody .tag.app")).to_have_text("In Radarr")
    shot("19-no-sound")
    page.route("**/silent/plan", lambda r: r.fulfill(json={"groups": [{"name": "Radarr", "rows": [
        {"id": "a", "title": "Quiet (2020)", "path": "/m/Quiet (2020).mkv", "action": "replace", "was": "Bluray-1080p", "quality": "Unknown", "problem": None, "note": None, "plan": "p1"},
        {"id": "b", "title": "Leo (2023)", "path": "/m/Leo (2023).mkv", "action": "take in", "was": None, "quality": "Unknown", "problem": None,
         "note": "Radarr doesn't monitor it, so it looks only this once", "plan": "p2"},
        {"id": "c", "title": "Cars (2006)", "path": "/m/Cars (2006).mkv", "action": "replace", "was": "HDTV-720p", "quality": "Unknown", "note": None,
         "problem": "Radarr is downloading a new copy already", "plan": "p3"}]}]}))
    sent = []
    page.route("**/silent/again", lambda r: (sent.append(r.request.post_data_json), r.fulfill(status=202, json={"id": "made-up"})))
    page.route("**/jobs/made-up", lambda r: r.fulfill(json={"state": "done", "message": "1 of 2 new copies are being downloaded",
                                                            "results": [{"path": "/m/Leo (2023).mkv", "ok": False, "message": "Nothing was found that Radarr accepts."}]}))
    page.get_by_label("Select Quiet (2020)").check()
    page.get_by_role("button", name="Download again...").click()
    for text in ("changes from Bluray-1080p to Unknown", "first takes this file in as Unknown", "Will be left out", "looks only this once", "until the new one arrives"):
        expect(d).to_contain_text(text)
    shot("20-download-again")
    d.get_by_role("button", name="Download 2 new copies").click()
    toast("1 of 2 new copies are being downloaded")
    expect(d).to_contain_text("1 item to look at")
    d.get_by_role("button", name="Close").click()
    expect(page.locator(".selection")).to_be_hidden()
    assert sent == [{"plans": {"a": "p1", "b": "p2"}}], sent
    page.set_viewport_size({"width": 390, "height": 844})
    wide = page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")
    assert wide <= 0, f"the No sound page is {wide} px too wide on a phone"
    page.set_viewport_size({"width": 1360, "height": 900})

    # The rest, in light colours and on a phone
    go("Activity")
    shot("11-activity")
    page.emulate_media(color_scheme="light")
    go("Problems")
    shot("12-problems-light")
    go("Duplicates")
    shot("13-duplicates-light")
    page.emulate_media(color_scheme="dark")
    page.set_viewport_size({"width": 390, "height": 844})
    page.locator(".copy > input[type=checkbox]:not(:disabled)").first.check()
    shot("14-phone")
    wide = page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")
    assert wide <= 0, f"the page is {wide} px too wide on a phone"
    for name in ("Folders", "Untracked", "No sound", "Quarantine", "Activity", "Problems", "Settings"):
        go(name)
        page.evaluate("document.querySelectorAll('main details').forEach(d => { d.open = true; })")
        wide = page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")
        assert wide <= 0, f"the {name} page is {wide} px too wide on a phone"
        thin = page.evaluate("""[...document.querySelectorAll('main .path')].filter(e => e.textContent.length > 40 && e.offsetParent
            && e.closest('td, div, section').getBoundingClientRect().width < 200).map(e => e.textContent)""")
        assert not thin, f"the {name} page squeezes long paths into a narrow column on a phone: {thin[:2]}"
        shot(f"21-phone-{name.lower().replace(' ', '-')}")
    page.set_viewport_size({"width": 1360, "height": 900})

    # API key
    go("Settings")
    page.get_by_role("button", name="New key...").click()
    d.get_by_label("Current password").fill("test password")
    d.get_by_role("button", name="Make a new key").click()
    toast("There is a new API key")
    page.reload()
    expect(page.get_by_role("heading", level=1, name="Settings")).to_be_visible()       # still logged in
    go("Duplicates")

    # Login
    page.get_by_role("button", name="Log out").click()
    page.get_by_label("User name").fill("tester")
    page.get_by_label("Password").fill("nope")
    page.get_by_role("button", name="Log in").click()
    expect(page.get_by_role("alert")).to_contain_text("Wrong user name or password")
    page.get_by_label("Password").fill("test password")
    page.get_by_role("button", name="Log in").click()
    expect(page.locator(".group").first).to_be_visible()
    browser.close()

expected = re.compile(r"401 POST .*/login|403 POST .*/setup|400 POST .*/connections/test|console error: Failed to load resource.*(401|400|403)")
rest = [t for t in trouble if not expected.search(t)]
print("\n".join(rest) or "no script errors, failed requests or blocked content")
sys.exit(1 if rest else 0)
