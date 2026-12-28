# How it works

## Checks

- **Once an hour** it lists all folders and compares them with its index. Only files that are new or changed are read, and
  only a small part of each.
- **Files that are still changing** are left alone until they haven't changed for 10 minutes, so that downloads and tools
  such as FileFlows or Tdarr can finish.
- **If the share isn't mounted,** the index is kept and a message is shown. If the share was mounted after the container
  started, restart the container.

## Which videos belong together

Names are compared after tidying them up, so `The.Matrix.1999.720p.BluRay.x264-GRP.mkv` and `Matrix (1999)/movie.mkv` are the
same film. IDs from `.nfo` files and folder names count too, and so do the other titles that Radarr and Sonarr know.
Of files with the same size, the first, middle and last 4 MB are compared. Turn on **Compare full content** in Settings to
compare every byte, which is slow.

You don't get a suggestion if something is odd: running times that differ, different editions, a file that can't be
read, one file under two titles, or an ID that doesn't fit: on films from different years, or on shows with different names.
Those groups say why, and you decide. A film with another name but the same ID and year is taken for a translated title.

## Which copy it suggests to keep

The first of these that differs decides: sound or none, resolution, codec, bitrate, HDR, and the number of audio and subtitle
tracks. If all of that is the same, it keeps the copy that Radarr or Sonarr tracks, or else the one with an `.nfo` file or
artwork, a tidier name and folder, or the larger file. Every suggestion says what decided it. A copy that Radarr or Sonarr
tracks is never suggested for removal.

## Moving to quarantine

- **Right before a move** it checks again that the file and the copies that stay are still there and unchanged, and that Radarr
  and Sonarr don't track the file. If anything is different, that file is left alone, and the result says why. If Radarr or
  Sonarr doesn't answer, nothing is moved at all.
- **Quarantine** is the folder `_DuplicateQuarantine` at the top of the media volume, if `PUID` can write there. If not, or if
  your libraries are separate disks or datasets, it is in the highest folder where it can be. You see where before you
  confirm. Tell Plex or Jellyfin to skip that folder if it is inside a library.
- **Files there still take up space** until you delete them on the Quarantine page. Until then you can put them back.
- **If the container is stopped** during a move, that file is finished first. After a crash or power cut, the next start
  finds out what happened to the file and corrects the list.

## Untracked

This page lists the videos that Radarr and Sonarr don't know about, with the date they were downloaded. If you also add Seerr,
it shows who requested them. Tick titles and choose **Fix**. It shows what each one needs before anything happens:

- **Add:** Sonarr or Radarr doesn't have the title. It is added with the folder it is in, and nothing is downloaded for it
  unless you choose to monitor it.
- **Point to the right folder:** the app has the title, but looks in a folder without videos.
- **Move season folders:** the app's own folder holds other seasons, so these are moved there. This is a rename on the
  same disk, it never replaces anything, and Activity shows where each folder came from.
- **Look again:** the files are already in the right folder.

Fixed titles get the tag Seerr uses for the person who requested them (such as `3-robin`), and `duplicatedectarr`. A title is
left out, with the reason, if its ID belongs to something else, its folder isn't its own, or there is already another file for
the same episode.

## No sound

This page lists every video without an audio track, whether Radarr and Sonarr track it or not. The first check after
installing reads the start of every video to find them, which takes a few minutes. Tick videos and choose **Download again**:

- Radarr or Sonarr is told that the silent file is of the lowest quality, usually Unknown. Otherwise it would refuse to
  download what it already has. A silent file it doesn't track yet is taken in first, because it would block the new one.
- Then it searches, and downloads the best copy that fits its quality profile. If it finds nothing and the title is
  monitored, it keeps looking.
- The silent file stays until the new one arrives. Then Radarr or Sonarr **deletes** it. It doesn't go to the quarantine of
  this app, so set a recycling bin in Radarr and Sonarr if you want to be able to get it back.

## If something goes wrong

- **Forgot the password:** stop the container, open `config.json` in the config folder, empty `password` under `auth`, and
  start it again. You can then set a new one, with the set-up code from the log. This also makes a new API key.
- **"It tracks 0 files now":** Radarr or Sonarr tracks nothing any more, or less than half of what it did. The old list stays
  in use, so that its files stay protected. If the new number is right, open the connection in Settings and save it again.
- **Log:** `docker logs duplicatedectarr`, or `logs/app.log` in the config folder.
- **Every move, restore and delete** is also written to `logs` in the config folder.
