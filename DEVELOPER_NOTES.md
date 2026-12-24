# Developer notes

How the pieces fit together, what each file stores, and where to change behaviour. Every script also has a header and block comments explaining its own code.

## Data flow

```
apple_music_export.js
   ├─► library-master.json      [{artist, title, album, duration, playlist}]   unique songs
   └─► apple-playlists.json     [{name, description, songs:[{artist,title,album,duration}]}]

slsk_fetch.py  library-master.json
   ├─ reads / writes  library-master.progress.json
   │     queued : {fetch_key: {user, file, at, status?}}   file = the peer's full remote path
   │     missing: {fetch_key: search text | "failed downloads"}
   │     tried  : {fetch_key: [peers that failed]}
   ├─ reads + empties redo.txt
   └─ talks to slskd  →  slskd writes finished files to SLSKD_DOWNLOADS_DIR/<remote parent folder>/<file>

slsk_organize.py
   ├─ reads organize.conf, library-master.json, apple-playlists.json, library-master.progress.json
   ├─ reads / writes organize-state.json
   │     songs    : {dedupe_key: "Artist/Album/NN - Title.ext"}   (relative to library)
   │     sources  : {dedupe_key: remote path it came from}         (spots redo replacements)
   │     artists  : {norm(artist): {folder, id}}                   (Lidarr lookups cache)
   │     playlists: {playlist name: [Jellyfin item ids]}           (skip unchanged playlists)
   ├─ Lidarr API  (add artist unmonitored, RefreshArtist)
   ├─ Jellyfin API (Library/Refresh, read items, re-create playlists)
   └─ writes m3u_dir/<playlist>.m3u8
```

## The three song IDs (keep them in step)

| ID | Defined in | Rule | Used for |
|---|---|---|---|
| **fetch_key** | `key()` in slsk_fetch.py, `fetch_key()` in slsk_organize.py | `norm(artist) + " \| " + norm(title)` | progress file, redo.txt |
| **dedupe_key** | `akey/tkey` in the export JS, `dedupe_key()` in slsk_organize.py | first artist (no "The") + title without `(…)`/`[…]` | removing duplicates across playlists; mapping playlist entries to files |
| **Jellyfin tail** | `audio_by_tail()` | last 3 path parts, lower case | matching library files to Jellyfin items whatever the container path |

If you change `norm()`, `primary_artist()` / `main_artist()` or the title clean-up in one file, change the others too. Otherwise playlists won't find their songs, or songs get downloaded twice.

## Tuning the downloader (`slsk_fetch.py`)

| What | Where | Default |
|---|---|---|
| Downloads running at once | `--max-active` | 20 |
| Wait between searches | `--pause` | 10 s |
| Give up on a peer that never starts | `--stall-minutes` | 30 |
| Peers to try per song | `--max-tries` | 3 |
| Minimum confidence to download | `MIN_SCORE` | 60 |
| Words that mark wrong versions | `BAD_WORDS` (file name) and `BAD_PATH` (folder path) | see file |
| Scoring weights | `score()`; each rule is commented | |

**Search strategy.** It searches `artist title` first, then `title` alone if that finds nothing. Matching is strict: the title must be in the file name, and every artist word must be somewhere in the path. When a real match is filed in a folder without the artist's name, it's skipped on purpose, because a wrong song is worse than a missing one.

**Finding a file after download.** slskd saves a remote `@@share\Music\Album\01 Song.mp3` as `<downloads>/Album/01 Song.mp3`. `find_local()` looks the file up by name and prefers a matching parent folder. If two peers had identically named files in identically named folders, the first one found wins.

## Organizer details (`slsk_organize.py`)

- **Album folder.** This is the Apple album with release noise removed (see `NOISE`). If the artist already has a folder for the same album (compared without years), that folder is reused, so Lidarr's own folders are respected.
- **Track number.** Taken from the file's own tag first, then from the file name patterns in `track_number()`.
- **Tags written.** `artist` (all artists), `albumartist` (primary artist), `album`, `title`, `tracknumber`. Other tags in the file are left alone.
- **Lidarr matching.** The artist is matched by exact normalised name only, to avoid adding the wrong band. Artists not found on MusicBrainz get a plain folder and stay out of Lidarr; Jellyfin still plays them.
- **Lidarr "unmapped files".** Lidarr imports per album/release. Singles taken from soundtracks or compilations often won't map to a release. That's harmless.
- **Jellyfin playlists.** Jellyfin only appends to playlists, so the organizer deletes and re-creates a playlist when its contents change, to keep Apple's order. That changes the playlist's internal ID, so a phone app that had it open may need a refresh.
- **Ownership.** Moved files and new folders are `chown`ed to `owner_uid:owner_gid`, so the containers (often running as 1000:1000) can manage them.

## Re-running and recovering

- Both scripts are **idempotent**. Running them again only does what's left.
- To **start the downloads over**, delete `library-master.progress.json`. Files already downloaded stay where they are; the organizer recognises filed songs by `organize-state.json`.
- To **rebuild all playlists**, delete the `playlists` section of `organize-state.json` (or the whole file, but then files already in place are only re-recorded as each download is seen again).
- **A new export from Apple** simply replaces the two JSON files. Songs already done are skipped because the IDs stay the same.

## Security

- No secrets are stored in the scripts.
- `organize.conf` holds the Lidarr and Jellyfin API keys, and `.slskd_api_key` holds the slskd key. Keep both readable only by the user running the scripts (`chmod 600`), and don't commit them to git.
- The slskd API key example allows any address (`cidr: 0.0.0.0/0`). Narrow it to your LAN or Docker network if slskd's port is reachable from elsewhere.

## Ideas for extending

- **Lyrics or extra art.** Add steps in `write_tags()` (mutagen can embed cover art).
- **Other sources.** Any tool that produces `[{artist,title,album,duration}]` can feed `slsk_fetch.py`; for example, a Spotify export converted to that shape.
- **Notifications.** Parse the `Finished` line in `fetch.log`, or the organizer's `Moved N file(s)`, and send a push notification.
