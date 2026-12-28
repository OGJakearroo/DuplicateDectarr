# Contributing

Bug reports, ideas and pull requests are welcome.

## Reporting a bug

Open an [issue](https://github.com/OGJakearroo/DuplicateDectarr/issues) with:

- what you did, what you expected, and what happened
- the version, at the bottom left of the page
- the lines around it from `docker logs duplicatedectarr`

If two videos are grouped wrongly, or aren't grouped, the full folder and file names are what helps most. Take out anything
private first. Never post your `config.json`: it holds the API keys of Radarr and Sonarr.

Found a security problem? See [SECURITY.md](SECURITY.md) instead.

## Changing the code

You only need Docker. Run your own version by replacing the `image:` line in `compose.yaml` with `build: .`, and then
`docker compose up -d --build`.

Run the tests, on the same Python and MediaInfo as the real image:

```bash
docker build --target test -t duplicatedectarr-test .
docker run --rm duplicatedectarr-test
```

- `tools/make_fixtures.py` builds a sample library with fake videos, so you never have to test on your own.
- `tools/ui_check.py` drives the pages in a real browser. This one also needs Playwright and Chromium; the top of the file
  says how to start it.
- `python -m dupdetect --scan <folder>` does a single scan on the command line. It changes nothing.

[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) shows where everything is, and the rules the app is built on.

## Pull requests

- One change per pull request, with a test that fails without it.
- Anything that touches files must keep to the rules in the architecture page: nothing without a click, nothing overwritten, and
  written down first.
- Tests and a scan for known vulnerabilities run by themselves. Both have to pass.
