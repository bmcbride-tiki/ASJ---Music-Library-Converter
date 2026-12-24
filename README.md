# ASJ---Music-Library-Converter

Note: This is my first public project

Transition from Apple Music to SoulSeek to Jellyfin through code &amp; automation
# Apple Music → Soulseek → Lidarr → Jellyfin

Turn your Apple Music playlists into a music library you own, organised the way Lidarr expects, with the same playlists rebuilt in Jellyfin. You can then play it on your phone much like the Apple Music app.

```
 Apple Music (web)          Soulseek network            Your server                         Your phone
 ─────────────────          ────────────────            ───────────                          ──────────
 apple_music_export.js ──►  slsk_fetch.py (via slskd) ──► slsk_organize.py               ──► Lidarr Finamp /
 library-master.json        searches, scores, queues      tags + Artist/Album/(covers,       Jellyfin app
 apple-playlists.json       retries failed peers          Lidarr add/refresh metadata)   ◄── Jellyfin
                                                          Jellyfin playlists             ──► Jellyfin ──┘
```

> Only download music you are entitled to, and check the copyright rules where you live. Soulseek is a file-sharing network, and slskd shares your library folder with other users by default.

---

## What's in the folder

| Path | What it is |
|---|---|
| `browser/apple_music_export.js` | **Step 1.** Paste into the browser console on music.apple.com. Saves `library-master.json` and `apple-playlists.json`. |
| `server/slsk_fetch.py` | **Step 2.** Downloads every song through slskd. Retries failures, caps simultaneous downloads, resumes where it stopped. |
| `server/slsk_organize.py` | **Step 3.** Tags and moves the files to `Artist/Album/NN - Title`, adds the artists to Lidarr, and rebuilds the playlists in Jellyfin. |
| `server/organize.conf.example` | The settings for step 3. Copy it to `organize.conf` and fill it in. |
| `server/resume-fetch.sh`, `server/crontab.example` | Automation: run the organizer every 30 minutes and resume downloading after a reboot. |
| `server/redo.txt.example` | How to re-fetch a song that came down wrong. |
| `setup/slskd-compose-snippet.yml` | Example slskd service running behind a Gluetun VPN container. |
| `setup/slskd-api-key.yml` | How to give the download script its own slskd API key. |
| `samples/` | Example files (made-up playlists) showing every file format. |
| `extras/playlist_to_json.py` | Fallback converter. Turns a playlist saved as PDF, copied text or an Apple Music app export into the same JSON. |
| `DEVELOPER_NOTES.md` | How the scripts work inside, and what to change. |

**Placeholders.** Anything written as `PASTE_…` or `<…>` must be replaced with your own value. No passwords or keys are included anywhere in this folder.

---

## What you need before you start

- **A Linux server or container** with Docker and Python 3.8+. All the server commands below run here.
- **slskd** (the Soulseek client with a web UI), ideally behind a VPN (`setup/slskd-compose-snippet.yml`). You'll also need a Soulseek username and password. The account is created automatically the first time slskd logs in with a new name.
- **Lidarr**, with a root folder set to your music library (Settings → Media Management → Root Folders).
- **Jellyfin**, with a Music library pointing at the same music folder.
- **A computer with Chrome or Edge** for step 1.

In the examples below, the server scripts live in `/opt/music-sync` and the library is `/data/music/library`. Change these to suit your setup.

---

## Step 1: Export your Apple Music playlists

1. On a computer, open **https://music.apple.com** in Chrome or Edge and **sign in**.
2. Click **All Playlists** in the left sidebar.
3. Press **F12** to open Developer Tools, then open the **Console** tab.
4. Open `browser/apple_music_export.js` in a text editor, copy all of it, paste it into the console and press **Enter**.
   - If Chrome says it won't paste, type `allow pasting`, press Enter, and paste again.
5. Watch the console. It lists each playlist and its song count, then saves two files to your **Downloads** folder:
   - `library-master.json`: every song, with duplicates removed. This is the download list.
   - `apple-playlists.json`: every playlist, with songs in Apple's order.
6. **Only one file saved?** Chrome blocked the second download. Click the small download icon with a red ✕ at the right of the address bar, choose **Always allow music.apple.com to download multiple files**, and run the script again.

**Tip:** to export only some playlists, edit `ONLY_PLAYLISTS` or `SKIP_PLAYLISTS` at the top of the script before you paste it.

**Why not copy/paste or Print to PDF?** Apple's web player only draws the rows currently on screen, so those methods capture a few dozen songs at most. The script reads the full lists through the web player's own signed-in library connection.

---

## Step 2: Set up and run the downloader

### 2a. Copy the scripts to the server

Copy the `server/` files and your two JSON files into one folder, for example `/opt/music-sync`.

### 2b. Give the script an slskd API key

Follow `setup/slskd-api-key.yml`:

1. Generate a random key.
2. Add it to `slskd.yml`.
3. Restart slskd.
4. Save the key next to the script:

```
cd /opt/music-sync
echo 'YOUR_RANDOM_KEY' > .slskd_api_key
chmod 600 .slskd_api_key
```

### 2c. Test with 5 songs (dry run, nothing is downloaded)

```
cd /opt/music-sync
python3 slsk_fetch.py library-master.json --dry-run --limit 5
```

Each song should show a `PICK` line with the right artist and title, or `NOT FOUND`.

### 2d. Start the full run in the background

```
cd /opt/music-sync
nohup python3 -u slsk_fetch.py library-master.json > fetch.log 2>&1 &
```

| To… | Run |
|---|---|
| Watch it (Ctrl+C stops watching, not the script) | `tail -f /opt/music-sync/fetch.log` |
| Check progress and see songs not found | `python3 slsk_fetch.py library-master.json --status` |
| Stop it (progress is kept) | `pkill -f slsk_fetch.py` |
| Retry the not-found songs, after the log says **Finished** | `python3 slsk_fetch.py library-master.json --retry-missing` |
| Fix a wrong download | add `Artist - Title` to `redo.txt` (see `redo.txt.example`) |

**What you'll see in the log:**
- `PICK` means a file was queued.
- `RETRY` means a peer failed and the song is being fetched from someone else.
- `GAVE UP` means 3 peers failed.
- `pausing until one finishes…` means 20 downloads are already running.

Roughly 25–30 seconds per song plus download time. Allow about a day for 2,500+ songs.

---

## Step 3: Organise into Lidarr's layout and rebuild playlists in Jellyfin

### 3a. Install the tagging library

```
apt-get install -y python3-mutagen
```

### 3b. Create the settings file

```
cd /opt/music-sync
cp organize.conf.example organize.conf
nano organize.conf
```

Fill in your library paths and the two API keys:

| Setting | Where to get it |
|---|---|
| `lidarr_api_key` | Lidarr → Settings → General → Security → **API Key** |
| `jellyfin_api_key` | Jellyfin → Dashboard → **API Keys** → **+** |
| `library` | Your music library folder (Lidarr's root folder), as seen on this server |
| `soulseek_dir` | slskd's downloads folder, as seen on this server |
| `m3u_dir` | Any folder **outside** the library, for `.m3u8` playlist copies |

> **Careful when pasting keys in nano.** If a key picks up a line break or a tab, the file breaks with `Invalid control character`. Keep each key on one line, inside its quotes.

### 3c. Dry run (nothing moves)

```
cd /opt/music-sync
python3 slsk_organize.py --dry-run
```

Each finished download is listed with an arrow to its new home, for example:

```
(dry) Rumours (1977) [MP3]/05 Go Your Own Way.mp3
   -> Fleetwood Mac/Rumours/05 - Go Your Own Way.mp3
   (dry run) would add to Lidarr: Bill Withers
```

### 3d. Run it for real

```
cd /opt/music-sync
python3 slsk_organize.py
```

- Files are tagged and moved to `library/Artist/Album/NN - Title.ext`.
- New artists are added to Lidarr with **Monitor: None**, so Lidarr won't download anything on its own. Lidarr then fetches artist info and album covers.
- Jellyfin is told to rescan. Playlists are built on the **next** run, once Jellyfin knows the new songs.

### 3e. Automate it

```
cd /opt/music-sync
chmod +x resume-fetch.sh
crontab -e
```

Paste the two lines from `crontab.example`, changing `/opt/music-sync` if needed. From then on:
- the organizer runs **every 30 minutes**;
- the downloader **resumes about 3 minutes after every boot**.

---

## Step 4: Check the result

**Lidarr:**
- The **Artists** page shows the new artists, unmonitored, with artwork after a few minutes.
- Songs from soundtracks or compilations may show as **unmapped** in Lidarr. That's normal, because Lidarr thinks in whole albums. They still play in Jellyfin.

**Jellyfin:**
- Music → **Playlists** has one playlist per Apple playlist, in the same order.
- They fill in as downloads arrive. A song shows up about one or two organizer runs after it finishes downloading.

---

## Step 5: Listen on your phone, like the Apple Music app

Jellyfin streams to its own apps. For music specifically, a dedicated music player gives the closest Apple Music feel.

| App | Platforms | Why |
|---|---|---|
| **Finamp** | iOS (App Store), Android (Google Play / F-Droid) | Free, music-only Jellyfin player. Playlists, albums and artists; **downloads for offline listening**; gapless playback. |
| **Jellyfin** (official) | iOS, Android | Plays everything, including video. Fine for music, but less music-focused. |

**Set up Finamp:**
1. Install **Finamp** and open it.
2. Enter your server address, e.g. `http://SERVER_IP:8096`.
3. Sign in with your Jellyfin user. Use the one named in `jellyfin_user`, or the admin if you left it blank.
4. Pick your **Music** library.
5. Open the **Playlists** tab to find your Apple playlists. Tap the download icon on a playlist to keep it on the phone for offline listening.

**Listening away from home:** your phone needs to reach the server.
- **Easiest and safest:** a private VPN such as **Tailscale** or **WireGuard**. Install it on the server and the phone, then use the server's VPN address in Finamp.
- **Alternatively:** a reverse proxy with HTTPS (Nginx Proxy Manager, Caddy, Traefik) and a domain name.
- **Avoid** forwarding Jellyfin's port straight to the internet without HTTPS.

**Adding new music later:** add songs to your Apple playlists, run step 1 again, and replace the two JSON files on the server. The downloader skips songs it already has, and the organizer adds the new songs to the existing Jellyfin playlists.

---

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `slskd` keeps restarting: *"Incomplete field specifies a non-existent directory"* | The incomplete-downloads folder was deleted. Recreate it (`mkdir -p …/soulseek/incomplete && chown 1000:1000 …`) and restart slskd. Don't delete it when clearing downloads. |
| Lots of `Completed, TimedOut` downloads | Your VPN probably doesn't forward a port to slskd, so peers who are also firewalled can't connect. The script retries other peers automatically. |
| `HTTP 500 "A validation error has occurred"` at login | The script is using password login. Set up the API key (step 2b). |
| Organizer: `Jellyfin rejected the API key (401)` | Wrong or deleted key. Make a new one in Jellyfin → Dashboard → API Keys. |
| `JSONDecodeError … Invalid control character` | `organize.conf` has a line break inside a key. Fix the key so it sits on one line inside its quotes. |
| Wrong version downloaded (live, remix, other language) | Add `Artist - Title` to `redo.txt`. |
| A playlist is missing songs | They're either not found yet (`--status`), or Jellyfin hasn't scanned them yet. Wait one more organizer run. |
