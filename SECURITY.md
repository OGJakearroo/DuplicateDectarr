# Security

## Reporting a problem

Please don't open a public issue. Use **Report a vulnerability** on the
[Security page](https://github.com/OGJakearroo/DuplicateDectarr/security) of this repository, so that only the maintainer
sees it. Only the newest version gets fixes.

## What it is made for

DuplicateDectarr can move and delete your media, so treat it like Radarr or Sonarr: keep it on your home network, behind a VPN, or
behind a reverse proxy with its own login. Don't open its port to the internet.

## What it does to stay safe

- **Login:** the first one needs a set-up code from the container's log. Passwords are stored as a salted hash, and guessing is
  slowed down.
- **Other sites and apps:** requests from other websites are refused, and the login cookie alone isn't enough, because browsers
  also send that to other apps on the same server.
- **Files:** it only moves files that are in `SCAN_FOLDERS`: to a `_DuplicateQuarantine` folder on the same disk and back,
  and, if you choose **Fix**, season folders to the folder that Sonarr uses. It only deletes files from the quarantine. It
  only reads `PROTECTED_FOLDERS`. It runs as the user you choose.
- **API keys** of Radarr, Sonarr and Seerr are never shown, logged, or sent to another address.
- **Pages** can only load things from the app itself. Nothing is sent to anyone else: no statistics, no update checks.

## Known vulnerabilities

Every change, and every Monday the newest code, is scanned for known vulnerabilities in the image and its packages. The build
fails if there is one of medium severity or higher that a new version fixes. The few that are left out on purpose are in
[.grype.yaml](.grype.yaml), each with the reason.

If you scan the image yourself, you may also see reports about SQLite's full-text search (FTS5) that have no fix yet. This app
doesn't use that part of SQLite, and only opens databases it made itself.
