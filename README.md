<div align="center">

<img src="dupdetect/server/static/icon.svg" alt="DuplicateDectarr logo" width="140" height="140">

# DuplicateDectarr

**Finds duplicates, lost videos and silent videos in your *arr libraries**

[![Stars](https://img.shields.io/github/stars/OGJakearroo/DuplicateDectarr?style=flat&logo=github)](https://github.com/OGJakearroo/DuplicateDectarr/stargazers)
[![Issues](https://img.shields.io/github/issues/OGJakearroo/DuplicateDectarr?style=flat&logo=github)](https://github.com/OGJakearroo/DuplicateDectarr/issues)
[![Build](https://github.com/OGJakearroo/DuplicateDectarr/actions/workflows/build.yaml/badge.svg)](https://github.com/OGJakearroo/DuplicateDectarr/actions/workflows/build.yaml)
[![License](https://img.shields.io/github/license/OGJakearroo/DuplicateDectarr?style=flat)](LICENSE)
[![Python 3.15](https://img.shields.io/badge/Python-3.15-blue?style=flat&logo=python)](https://www.python.org)
[![Docker](https://img.shields.io/badge/Docker-ghcr.io-blue?style=flat&logo=docker)](https://github.com/OGJakearroo/DuplicateDectarr/pkgs/container/duplicatedectarr)

</div>

## 🎯 What is DuplicateDectarr?

DuplicateDectarr keeps a movie and TV library tidy. It runs in Docker next to Radarr and Sonarr, looks at the files themselves,
and shows what is wrong in a web page. It doesn't need Plex or Jellyfin, and works without Radarr and Sonarr too.

### The problem

Radarr and Sonarr look after the files they know about. Over the years, a library also fills up with files they don't:

- the same film twice, under two names or in two libraries
- a season that was copied by hand, or left behind when a show was moved
- videos that no app tracks, so they never get an upgrade
- videos that lost their sound in a conversion, which nobody notices until movie night

### The solution

DuplicateDectarr finds them, tells you what it would do and why, and does it when you say so:

- ✅ **Duplicates** move to a quarantine folder, and can be put back until you delete them there
- ✅ **Untracked videos** are added to Radarr or Sonarr, or their folder is put right
- ✅ **Silent videos** are downloaded again. The old file stays until the new one is there, and then Radarr or Sonarr deletes it

**Nothing is ever moved, changed or deleted by itself.** You choose, and it does.

## ✨ Features

- 🔍 **Finds duplicates by name, ID and content** - also with different names, in different folders, or in another language
- 🏆 **Suggests which copy to keep** - by sound, resolution, HDR, codec and more, and says what decided it
- 🛡️ **Leaves tracked files alone** - it never suggests removing a file that Radarr or Sonarr tracks
- ♻️ **Quarantine instead of delete** - duplicates can be put back, and every move is checked again right before it happens
- 🧭 **Untracked page** - what Radarr and Sonarr don't know about, since when, and who requested it in Seerr
- 🔇 **No sound page** - every video without an audio track, with a button to download it again
- 📁 **Folders page** - whole folders that hold the same videos
- 🌱 **Protected folders** - for downloads that are still seeding: compared with the rest, never touched
- ⚡ **Quick after the first time** - it keeps an index, and only reads files that are new or changed
- 🔒 **Private** - no accounts, no statistics, nothing is sent anywhere

## 📸 Screenshots

**Duplicates** - which copies there are, which one to keep, and why

![Duplicates](docs/screenshots/duplicates.png)

**Untracked** - what Radarr and Sonarr don't know about

![Untracked](docs/screenshots/untracked.png)

**No sound** - videos without an audio track

![No sound](docs/screenshots/no-sound.png)

**Settings** - connect Radarr, Sonarr and Seerr

![Settings](docs/screenshots/settings.png)

## 🏗️ Architecture

- **Backend:** Python 3.15, Flask and Waitress
- **Frontend:** plain HTML, CSS and JavaScript, with no build step
- **Database:** SQLite, in the config folder
- **Media info:** MediaInfo and guessit
- **Image:** Alpine Linux, about 90 MB, for Intel/AMD and ARM

More in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## 🚀 Quick start

### What you need

- Docker with Docker Compose
- Radarr and Sonarr (optional: without them it only finds duplicates and silent videos)
- Seerr, Jellyseerr or Overseerr (optional: shows who requested what)

### Installation

1. Save this as `compose.yaml` in a folder of its own:

   ```yaml
   services:
     duplicatedectarr:
       image: ghcr.io/ogjakearroo/duplicatedectarr:latest
       container_name: duplicatedectarr
       environment:
         - PUID=1000                                # the user that owns your media
         - PGID=1000
         - TZ=Etc/UTC
         - SCAN_FOLDERS=/media/Movies,/media/TV     # paths inside the container
         - PROTECTED_FOLDERS=                       # such as /media/Downloads
       volumes:
         - ./config:/config
         - /path/to/media:/media                    # one folder that holds all your libraries
       ports:
         - 8585:8585
       stop_grace_period: 2m
       restart: unless-stopped
   ```

   The [compose.yaml](compose.yaml) in this repository also sets limits for memory and logs.

2. Change `/path/to/media` and `SCAN_FOLDERS` to your own folders, and `PUID` and `PGID` to the user that owns the files.

3. Start it:

   ```bash
   docker compose up -d
   ```

Portainer, Komodo, Dockge and similar work too: paste the file as a new stack, and change `./config` to a full path.

> **Mount one folder, not one per library.** Linux treats separate volumes as separate disks. Each library would then get a
> quarantine folder of its own inside it, where Plex or Jellyfin can see it, and season folders can't be moved between them.

### First set-up

1. **Get the set-up code.** Only someone who can read the log can create the login:

   ```bash
   docker logs duplicatedectarr
   ```

2. **Open** `http://<server>:8585`, enter that code, and choose a user name and password.
3. **Connect** Radarr, Sonarr and Seerr under Settings, with their address and API key. **Test** checks if it sees the same files,
   and suggests a path mapping if they use other paths.
4. **Wait for the first check.** It reads a small part of every video, which can take a while with a large library. Later
   checks only look at what changed.
5. **Look at Duplicates,** tick what can go, and choose **Move to quarantine**. Happy with the result? Then delete it
   on the Quarantine page to get the space back.

### Updating

```bash
docker compose pull && docker compose up -d
```

## 📖 Documentation

- [How it works](docs/HOW-IT-WORKS.md) - what it does with your files, step by step, and what to do if something goes wrong
- [Settings](docs/SETTINGS.md) - everything in the compose file, connections, and reverse proxies
- [API](docs/API.md) - for scripts and dashboards
- [Architecture](docs/ARCHITECTURE.md) - how the code is put together
- [Security](SECURITY.md) - what it does to stay safe, and how to report a problem

## 🤝 Contributing

Contributions are welcome. [CONTRIBUTING.md](CONTRIBUTING.md) explains how to run your own version and the tests. In short:

```bash
git clone https://github.com/OGJakearroo/DuplicateDectarr.git
cd DuplicateDectarr
docker build --target test -t duplicatedectarr-test .
docker run --rm duplicatedectarr-test
```

## License

MIT, see [LICENSE](LICENSE). The image also contains other open source packages, each under its own licence, such as guessit
(LGPL-3.0) and MediaInfo (BSD-2-Clause).

## 💬 Community

[Issues](https://github.com/OGJakearroo/DuplicateDectarr/issues) - ask a question, report a bug or suggest something

DuplicateDectarr isn't part of the Radarr, Sonarr or Seerr projects.
