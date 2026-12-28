# Architecture

One container, one Python process, no build step for the pages.

```mermaid
flowchart LR
  B[Your browser] -->|pages and API| W[Web server<br>Flask + Waitress]
  W --> J[Job thread<br>one job at a time]
  J --> E[Engine<br>scan, group, rank]
  E --> M[(Your media)]
  J --> Q[Quarantine]
  Q --> M
  J <-->|API| A[Radarr, Sonarr, Seerr]
  E --> D[(SQLite<br>index and cache)]
```

| Folder | What is in it |
|---|---|
| `dupdetect/engine` | Finds, compares and moves files. Knows nothing about the web or about Radarr. |
| `dupdetect/engine/parsing.py`, `normalize.py` | From a file name to a title, year, season and episode. |
| `dupdetect/engine/scanner.py`, `media.py`, `hashing.py` | Read what is needed of each file, and remember it. |
| `dupdetect/engine/grouping.py`, `ranking.py` | Which files belong together, and which one is best. |
| `dupdetect/engine/quarantine.py` | Moves files, writes down every step first, and can undo it. |
| `dupdetect/server` | The app around it. |
| `dupdetect/server/library.py` | The checks, the results, and what Fix and Download again do. |
| `dupdetect/server/arr.py` | Talks to Radarr, Sonarr and Seerr. |
| `dupdetect/server/web.py` | Login and API. |
| `dupdetect/server/static` | The pages: plain HTML, CSS and JavaScript. |
| `tests`, `tools` | Tests, a maker of sample libraries, and a browser test. |

## Rules it is built on

- **Nothing happens to a file without a click,** and the server checks every request again, whatever the page showed.
- **One job at a time** changes files, so two moves can never get in each other's way.
- **A move is written down before it starts.** After a power cut the app reads that and knows what is where.
- **Never replace.** A move, restore or season folder never overwrites a file that is already there.
- **When in doubt, no suggestion.** If Radarr can't be reached, what it tracked last still counts.
- **File names are text.** They are never put in a page as HTML, or in a command.

## The image

`python:3.15-alpine` with MediaInfo and SQLite from Alpine. It starts as root only to become the user in `PUID` and `PGID`. The
Python packages are pinned in `requirements.txt`.
