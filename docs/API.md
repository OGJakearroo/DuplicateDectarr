# API

Everything on the pages goes through this API, so scripts and dashboards can do the same. The address starts with
`http://<server>:8585/api/v1/`, and all answers are JSON.

Send the API key from Settings as a header:

```bash
curl -H "X-Api-Key: $KEY" http://localhost:8585/api/v1/status
```

Send a body as JSON, and say so:

```bash
curl -H "X-Api-Key: $KEY" -H "Content-Type: application/json" -d '{"ids": ["<id>"]}' http://localhost:8585/api/v1/silent/plan
```

A mistake gives a code of 400 or higher and `{"error": "what is wrong"}`. Work that takes a while gives code 202 and a job.
Look at `jobs/<id>` to see how far it is.

## Status and jobs

| Request | What it does |
|---|---|
| `GET /ping` | Whether the app works. Needs no key, and has no `/api/v1` in front of it. |
| `GET status` | Numbers for a dashboard: `groups`, `reclaimable` (bytes), `videos`, `silent`, `problems`, `last_check`. |
| `POST check` | Check the library now. |
| `GET jobs`, `GET jobs/<id>` | What is running, and what has finished. |
| `POST jobs/<id>/cancel` | Stop a job. |
| `GET issues` | Files that couldn't be read, and files that were skipped. |

## Duplicates

| Request | What it does |
|---|---|
| `GET groups` | The duplicates. Filter with `q`, `kind` (`movie`, `episode`), `only` (`suggested`, `check`, `exact`, `edition`, `same_folder`, `hidden`), `sort` (`reclaimable`, `size`, `copies`, `title`), `offset` and `limit`. |
| `GET groups/suggested` | The copies it suggests to remove, with the same filters. |
| `POST groups/<id>/hide`, `POST groups/<id>/show` | Leave a group out of the list, or bring it back. |
| `GET folders` | Folders that hold the same videos. |
| `GET export.csv` | All groups as a CSV file. |

## Quarantine

| Request | What it does |
|---|---|
| `POST plan` | What would move, and where to: `{"copies": [{"copy": "<copy id>"}]}`. Changes nothing. |
| `POST quarantine` | Move it. Takes the same as `plan`. |
| `GET quarantine` | What is in quarantine. |
| `POST quarantine/restore` | Put files back: `{"items": ["<id>"]}`. |
| `POST quarantine/delete` | Delete for good: `{"items": ["<id>"], "confirm": "delete permanently"}`. |
| `POST quarantine/forget-missing` | Take files off the list that aren't there any more: `{"items": ["<id>"]}`. |
| `GET history` | The last 300 files and folders that were moved, put back or deleted. For what Fix and Download again did, see their job. |

Two extra switches are needed for risky moves: `"allow_all": true` to move every copy of a title, and `"allow_tracked": true` to
move a file that Radarr or Sonarr tracks.

## Untracked and No sound

Both work in two steps. The first gives a `plan` for each title. Send that back in the second, and if something else is needed by
then, that title is left alone.

| Request | What it does |
|---|---|
| `GET untracked` | Videos that Radarr and Sonarr don't track. |
| `POST untracked/plan` | What each title needs: `{"ids": ["<id>"]}`. |
| `POST untracked/fix` | Do it: `{"plans": {"<id>": "<plan>"}, "monitor": false, "mark": true, "sonarr": {"profile": 1, "tags": []}, "radarr": {"profile": 1, "tags": []}}`. A `profile` is needed for titles that are added; `untracked/plan` gives the choices. `mark` adds the tag `duplicatedectarr`. |
| `GET silent` | Videos without sound. |
| `POST silent/plan` | What would happen: `{"ids": ["<id>"]}`. |
| `POST silent/again` | Get new copies: `{"plans": {"<id>": "<plan>"}}`. |

## Settings

| Request | What it does |
|---|---|
| `GET settings`, `PUT settings` | Read or change the settings. Keys of Radarr, Sonarr and Seerr are never in the answer. |
| `POST connections`, `PUT connections/<id>`, `DELETE connections/<id>` | Add, change or remove Radarr, Sonarr or Seerr. |
| `POST connections/test` | Try a connection without saving it. |
| `POST apikey` | Make a new API key: `{"current": "<password>"}`. The old one stops working at once. |
