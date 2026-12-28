# Settings

Folders and the user that reads them are in the compose file. Everything else is on the Settings page.

## In the compose file

| Setting | Meaning |
|---|---|
| `SCAN_FOLDERS` | Folders to scan, separated by commas. Use the paths inside the container. |
| `PROTECTED_FOLDERS` | Folders that are compared with the rest, but that nothing is ever removed from. Meant for downloads that are still seeding. A copy in here is also no reason to remove a copy somewhere else. |
| `PUID`, `PGID` | The user that reads and moves the files. |
| `TZ` | Your time zone, such as `Europe/London`. |
| `UMASK` | Which rights new folders get. `022` normally. Use `002` if other users in the group have to write to them. |
| `PORT` | Only if the app should listen on another port than 8585 inside the container. |
| `LOG_LEVEL` | `INFO` normally. `DEBUG` shows more. |
| `TRUSTED_PROXY` | Only behind a reverse proxy: its IP address, as this container sees it. Wrong passwords are then counted for each visitor, and not for everyone together. |
| `/config` volume | Settings, login, library index, logs and the list of what is in quarantine. Back this up. |
| Media volume | Mount the folder **above** all your libraries once, not one volume per library. Linux treats separate volumes as separate disks. Each library would then get its own quarantine folder inside it, and season folders can't be moved between them. |

## Radarr, Sonarr and Seerr

Add them under Settings with their address and API key. You find that key in Radarr and Sonarr under Settings > General.
Seerr can also be Jellyseerr or Overseerr.

If Radarr sees your films at another path than this container does, **Test** notices that and suggests a path mapping.
Such as: Radarr says `/movies`, this app says `/media/Movies`.

The keys are kept in `config.json` in the config folder. They are never shown again, and never sent to another address
than the one you entered them for.

## Behind a reverse proxy

DuplicateDectarr is made for a home network. Don't open its port to the internet; use a VPN, or a reverse proxy with its own
login. The proxy has to pass on the `Host` header unchanged, or every button gives an error. In nginx:

    proxy_set_header Host $http_host;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_set_header X-Forwarded-For $remote_addr;

Caddy and Traefik do this by themselves.
