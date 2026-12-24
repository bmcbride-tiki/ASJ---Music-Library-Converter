#!/usr/bin/env python3
"""
slsk_fetch.py  -  STEP 2 of the pipeline: download every song on your list from Soulseek.
===========================================================================================

WHAT IT DOES
  Reads library-master.json (made by browser/apple_music_export.js). For each song it:
    1. Searches the Soulseek network through your slskd server ("artist title").
    2. Scores every file that comes back (right song? right length? good quality? is the
       other user online with a free slot?) and queues the best one in slskd.
    3. Keeps at most --max-active downloads running at once (default 20) and waits
       --pause seconds (default 10) between searches so it doesn't hammer the network.
    4. Every 2 minutes checks slskd's download list:
         - finished      -> marked done
         - failed        -> (TimedOut / Rejected / Errored ...) re-searched from a different peer
         - stuck         -> not started after --stall-minutes (30) -> cancelled, re-searched
         - after --max-tries (3) different peers the song goes on the "not found" list
    5. Watches downloads until the last one finishes, then exits.
  Progress is saved after every song in <list>.progress.json, so you can stop it
  (Ctrl+C, reboot, power cut) and run the same command again to carry on.

WHAT YOU NEED TO FILL IN  (nothing is stored in this file)
  * slskd must be running and reachable at --url (default http://localhost:5030).
  * An slskd API key - pick ONE way to give it to the script:
      a) put it in a file called  .slskd_api_key  next to this script  (recommended)
      b) or set an environment variable:  export SLSKD_API_KEY=YOUR_KEY
    The key itself is created in slskd's settings - see setup/slskd-api-key.yml.
  * (Fallback only) if there is no API key the script logs in with the slskd web
    username/password: --user, plus SLSKD_PASS env var, or it asks you to type it.

USAGE
  python3 slsk_fetch.py library-master.json                  # everything, max 20 at once
  python3 slsk_fetch.py library-master.json --limit 5        # just 5 songs (testing)
  python3 slsk_fetch.py library-master.json --dry-run        # search + show picks, download nothing
  python3 slsk_fetch.py library-master.json --status         # counts + list of songs not found
  python3 slsk_fetch.py library-master.json --retry-missing  # try the not-found songs again
  Run it in the background:
  nohup python3 -u slsk_fetch.py library-master.json > fetch.log 2>&1 &

FIXING A BAD PICK
  Add a line "Artist - Title" to redo.txt (next to this script). Within 2 minutes the
  running script fetches that song again from a different peer; slsk_organize.py then
  replaces the old file with the new one.

INPUT FORMAT (library-master.json)
  [ {"artist": "Artist", "title": "Song", "album": "Album", "duration": 215}, ... ]
  duration is in seconds and is used to reject wrong versions (live, extended, remix...).

Only uses the Python standard library (Python 3.8+).
"""
import argparse, getpass, json, os, re, sys, time, unicodedata, uuid
import urllib.request, urllib.error

# ---------------------------------------------------------------------------------------
# SETTINGS
#   DEFAULT_URL : where slskd's web/API answers. If slskd runs in another container or
#                 machine, use --url http://IP:5030 instead of editing this.
#   COMPOSE     : (fallback login only) a docker-compose file to read SLSKD_PASSWORD from.
#                 Set SLSKD_COMPOSE_FILE to point elsewhere, or ignore if you use an API key.
#   AUDIO_EXT   : file types we accept, and how much we like each (x5 points).
#   BAD_WORDS   : words in a FILE NAME that usually mean the wrong version. Each costs 40
#                 points unless the Apple title has the same word (e.g. a real "Remix").
#   BAD_PATH    : words in the FOLDER PATH that mean DJ packs, stream rips, foreign-language
#                 releases... Each costs 35 points unless the Apple title/album has it.
# ---------------------------------------------------------------------------------------
DEFAULT_URL = "http://localhost:5030"
COMPOSE = os.environ.get("SLSKD_COMPOSE_FILE", "/path/to/docker-compose.yml")
AUDIO_EXT = {"mp3": 3, "flac": 3, "m4a": 2, "ogg": 1, "opus": 1, "wav": 0}
BAD_WORDS = ["karaoke", "instrumental", "remix", "cover", "acapella", "a cappella",
             "8-bit", "8 bit", "tribute", "nightcore", "slowed", "sped up", "reverb",
             "edit", "mashup", "bootleg", "rework", "transition", "trans", "bpm", "intro",
             "extended", "dub", "vip", "clean", "radio rip", "ringtone", "lullaby", "piano version"]
# words in the folder path that usually mean a DJ pack, stream rip or foreign-language release
BAD_PATH = ["dj tools", "dj pack", "djcity", "twitch", "youtube", "karaoke", "tribute", "mashup",
            "bootleg", "remixes", "german", "deutsch", "der konig", "francais", "espanol", "italiano",
            "kidz bop", "ringtones", "8 bit", "lullaby", "piano tribute", "sped up"]


# ---------------- slskd API ----------------
# ---------------------------------------------------------------------------------------
# slskd API CLIENT
#   A tiny wrapper around slskd's REST API (https://github.com/slskd/slskd).
#   Calls used:  POST /api/v0/searches                    start a search
#                GET  /api/v0/searches/{id}               is it finished?
#                GET  /api/v0/searches/{id}/responses     the files peers offered
#                POST /api/v0/transfers/downloads/{user}  queue a download
#                GET  /api/v0/transfers/downloads         state of every download
#                DELETE .../downloads/{user}/{id}         cancel / clear one
#   Auth: X-API-Key header (preferred) or a session token from username/password.
# ---------------------------------------------------------------------------------------
class SlskdError(Exception):
    pass


class Slskd:
    def __init__(self, url, user=None, password=None, api_key=None):
        self.url = url.rstrip("/")
        self.token = None
        self.api_key = api_key
        if api_key:
            self.call("GET", "/api/v0/application")   # check the key works
        else:
            r = self.call("POST", "/api/v0/session", {"username": user, "password": password})
            self.token = r["token"]

    def call(self, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.url + path, data=data, method=method)
        req.add_header("Content-Type", "application/json")
        if self.api_key:
            req.add_header("X-API-Key", self.api_key)
        elif self.token:
            req.add_header("Authorization", "Bearer " + self.token)
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                raw = resp.read()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")[:500]
            raise SlskdError(f"{method} {path} -> HTTP {e.code}: {body}") from None

    # Start a search, poll until slskd says it's complete (about 15 s), collect the
    # responses, then delete the search so slskd's search list doesn't fill up.
    def search(self, text, timeout_ms=15000):
        sid = str(uuid.uuid4())
        self.call("POST", "/api/v0/searches",
                  {"id": sid, "searchText": text, "searchTimeout": timeout_ms,
                   "responseLimit": 100, "fileLimit": 10000})
        deadline = time.time() + timeout_ms / 1000 + 20
        while time.time() < deadline:
            time.sleep(2)
            s = self.call("GET", f"/api/v0/searches/{sid}")
            if s and "Completed" in str(s.get("state", "")):
                break
        resp = self.call("GET", f"/api/v0/searches/{sid}/responses") or []
        try:
            self.call("DELETE", f"/api/v0/searches/{sid}")
        except Exception:
            pass
        return resp

    # Used to enforce --max-active. Files waiting in the OTHER user's queue ("Queued,
    # Remotely") are not counted: they use no bandwidth and can sit there for hours.
    def download_counts(self):
        """(active, remote_queued). Active = anything not finished and not waiting in the
        other user's queue (those use no bandwidth)."""
        active = remote = 0
        for u in self.call("GET", "/api/v0/transfers/downloads") or []:
            for d in u.get("directories", []):
                for f in d.get("files", []):
                    st = str(f.get("state", ""))
                    if st.startswith("Completed"):
                        continue
                    if "Remotely" in st:
                        remote += 1
                    else:
                        active += 1
        return active, remote

    def list_downloads(self):
        out = []
        for u in self.call("GET", "/api/v0/transfers/downloads") or []:
            for d in u.get("directories", []):
                for f in d.get("files", []):
                    f.setdefault("username", u.get("username"))
                    out.append(f)
        return out

    # Cancel (first call) and then clear from the list (?remove=true). Errors are ignored
    # because a finished transfer can't be cancelled and a cleared one can't be removed.
    def remove(self, username, tid):
        base = "/api/v0/transfers/downloads/" + urllib.request.quote(username, safe="") + "/" + tid
        for q in ("", "?remove=true"):
            try:
                self.call("DELETE", base + q)
            except Exception:
                pass

    def download(self, username, filename, size):
        path = "/api/v0/transfers/downloads/" + urllib.request.quote(username, safe="")
        self.call("POST", path, [{"filename": filename, "size": size}])


# ---------------- matching ----------------
# ---------------------------------------------------------------------------------------
# MATCHING - decide which offered file is really the song we want
# ---------------------------------------------------------------------------------------
# norm(): compare names loosely. "Don't Stop Believin'" == "dont stop believin".
def norm(s):
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()
    s = s.replace("&", " and ")
    s = re.sub(r"[^a-z0-9]+", " ", s)
    return " ".join(s.split())

# clean_title(): drop release noise before searching: "(2016 Remastered)", "[Bonus Track]",
# "(feat. X)" - Soulseek file names rarely contain these, so they'd hide good results.
def clean_title(t):
    # drop "(2016 Remastered)", "[Bonus Track]", "(feat. X)", "(Explicit)" for searching/matching
    t = re.sub(r"[\(\[][^\)\]]*(remaster|bonus|explicit|version|feat\.|ft\.|mix\)|original)[^\)\]]*[\)\]]", "", t, flags=re.I)
    return " ".join(t.split())

# main_artist(): first artist only. "mgk, YUNGBLUD & Travis Barker" -> "mgk".
# Very short first parts mean the comma is part of a band name ("Up, Bustle & Out").
def main_artist(a):
    first = re.split(r",| & | feat\. | ft\. | x ", a, flags=re.I)[0].strip()
    if len(first) <= 2:     # band names with commas, e.g. "Up, Bustle & Out"
        first = re.split(r" feat\. | ft\. ", a, flags=re.I)[0].strip()
    return first

# query_for(): the text sent to Soulseek. Leading "The" is dropped because many people
# file "The Offspring" as "Offspring".
def query_for(song):
    a = re.sub(r"^the\s+", "", main_artist(song["artist"]), flags=re.I)
    t = clean_title(song["title"])
    q = norm(f"{a} {t}")
    return q

# score(): points for one offered file. None = not this song at all.
#   Hard rules : must be an audio file; the title must appear in the file name; every word
#                of the artist must appear somewhere in the path (folder or file name).
#   Start at 50, then:
#     + up to 15  preferred format (FLAC/MP3 best)
#     - 40 each   BAD_WORDS in the file name (karaoke, remix, edit, ...)
#     - 25        "live" when the Apple title isn't live
#     - 35 each   BAD_PATH words in the folder path (DJ packs, German release, ...)
#     - 30        "Artist x Artist" mash-ups
#     + 25 / +15  length within 3 s / 8 s of Apple's; - 40 if more than 20 s off
#     + up to 10  MP3 bitrate (320 best); -15 for low bitrate
#     + 5         the Apple album name appears in the path
#     + 25 / -15  peer has / hasn't a free upload slot right now
#     - 2 each    file already waiting in that peer's queue (max -40)
#     + up to 15  peer's upload speed
#   Anything under MIN_SCORE (60) is treated as "not found" rather than risk a wrong file.
def score(song, f, resp):
    name = f.get("filename", "")
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    if ext not in AUDIO_EXT:
        return None
    path_n = norm(name.replace("\\", "/"))
    base_n = norm(name.replace("\\", "/").rsplit("/", 1)[-1])
    title_n = norm(clean_title(song["title"]))
    artist_n = norm(re.sub(r"^the\s+", "", main_artist(song["artist"]), flags=re.I))
    if not title_n or title_n not in base_n:
        return None
    if artist_n and not all(w in path_n for w in artist_n.split()):
        return None
    s = 50
    s += AUDIO_EXT[ext] * 5
    want_live = "live" in norm(song["title"])
    for w in BAD_WORDS:
        if w in base_n and w not in norm(song["title"]):
            s -= 40
    if "live" in base_n.split() and not want_live:
        s -= 25
    ctx = norm(song["title"] + " " + song.get("album", ""))
    for w in BAD_PATH:
        if w in path_n and w not in ctx:
            s -= 35
    # "Aqua x Nicki Minaj ..." style collabs the Apple track doesn't have
    if re.search(r"\bx\b", base_n) and not re.search(r"\bx\b", norm(song["artist"] + " " + song["title"])):
        s -= 30
    if ext in ("opus", "ogg"):
        s -= 10
    # duration match
    L, D = f.get("length"), song.get("duration")
    if L and D:
        diff = abs(L - D)
        s += 25 if diff <= 3 else 15 if diff <= 8 else 0 if diff <= 20 else -40
    # bitrate
    br = f.get("bitRate") or 0
    if ext == "mp3":
        s += 10 if br >= 320 else 6 if br >= 256 else 2 if br >= 192 else -15 if br else 0
    # album folder bonus
    if song.get("album") and norm(clean_title(song["album"]))[:12] in path_n:
        s += 5
    # peer quality
    if resp.get("hasFreeUploadSlot"):
        s += 25
    else:
        s -= 15
    s -= min(resp.get("queueLength", 0) * 2, 40)
    s += min((resp.get("uploadSpeed", 0) or 0) / 100000, 15)
    return s

MIN_SCORE = 60      # below this the match is too doubtful (wrong length, odd release...)


# best_matches(): best file from each peer, best peer first. Peers in skip_users (already
# failed for this song) are ignored. fetch_one() walks down this list if a peer is offline.
def best_matches(song, responses, skip_users=(), limit=5):
    """Best file per peer, best first, only confident matches."""
    per_user = {}
    for r in responses:
        u = r.get("username")
        if u in skip_users:
            continue
        for f in r.get("files", []):
            sc = score(song, f, r)
            if sc is not None and sc >= MIN_SCORE and (u not in per_user or sc > per_user[u][0]):
                per_user[u] = (sc, u, f)
    return sorted(per_user.values(), key=lambda x: -x[0])[:limit]


def best_match(song, responses, skip_users=()):
    m = best_matches(song, responses, skip_users, 1)
    return m[0] if m else None


# ---------------- helpers ----------------
# ---------------------------------------------------------------------------------------
# HELPERS
# ---------------------------------------------------------------------------------------
# password_from_compose(): fallback only - reads SLSKD_PASSWORD=... from a compose file.
def password_from_compose():
    try:
        for line in open(COMPOSE):
            m = re.search(r"SLSKD_PASSWORD=(.+)", line)
            if m:
                return m.group(1).strip().strip('"').strip("'")
    except OSError:
        pass
    return None

# key(): the ID used in the progress file for one song: "artist | title" (normalised).
def key(song):
    return norm(song["artist"]) + " | " + norm(song["title"])

# Progress file layout (<list>.progress.json):
#   "queued":  {key: {"user", "file", "at", "status": "ok" once finished}}
#   "missing": {key: search text or "failed downloads"}
#   "tried":   {key: [peers that failed for this song]}
# save_progress() writes to a .tmp file then renames, so a crash never leaves half a file.
def load_progress(path):
    if os.path.exists(path):
        return json.load(open(path))
    return {"queued": {}, "missing": {}}

def save_progress(path, prog):
    tmp = path + ".tmp"
    json.dump(prog, open(tmp, "w"), indent=1, ensure_ascii=False)
    os.replace(tmp, path)


# ---------------------------------------------------------------------------------------
# MAIN - read options, work out what's left to do, connect to slskd, run.
# ---------------------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("playlist")
    ap.add_argument("--limit", type=int, default=0, help="only do this many songs (0 = all)")
    ap.add_argument("--max-active", type=int, default=20, help="max downloads running at once")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--retry-missing", action="store_true")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--pause", type=int, default=10, help="seconds between searches")
    ap.add_argument("--stall-minutes", type=int, default=30,
                    help="give up on a peer if the file hasn't started after this long")
    ap.add_argument("--max-tries", type=int, default=3, help="different peers to try per song")
    ap.add_argument("--no-watch", action="store_true",
                    help="exit after queueing instead of watching downloads to the end")
    ap.add_argument("--url", default=DEFAULT_URL)
    ap.add_argument("--user", default="admin")
    ap.add_argument("--ask-password", action="store_true", help="type the slskd password instead of reading it from the compose file")
    args = ap.parse_args()

    songs = json.load(open(args.playlist, encoding="utf-8"))
    prog_path = os.path.splitext(args.playlist)[0] + ".progress.json"
    prog = load_progress(prog_path)

    prog.setdefault("tried", {})
    if args.retry_missing:
        for k in list(prog["missing"]):
            prog["tried"].pop(k, None)
    todo = [s for s in songs if key(s) not in prog["queued"] and
            (args.retry_missing or key(s) not in prog["missing"])]
    print(f"Playlist: {len(songs)} songs | queued: {len(prog['queued'])} | "
          f"not found: {len(prog['missing'])} | remaining: {len(todo)}")
    if args.status or not todo:
        if prog["missing"]:
            print("\nNot found so far:")
            for k in prog["missing"]:
                print("  -", k)
        return

    key_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".slskd_api_key")
    api_key = os.environ.get("SLSKD_API_KEY") or (open(key_file).read().strip() if os.path.exists(key_file) else None)
    if api_key and not args.ask_password:
        try:
            api = Slskd(args.url, api_key=api_key)
            print("Connected to slskd with API key OK\n")
        except SlskdError as e:
            sys.exit(f"API key rejected: {e}")
    else:
        api = login(args)
    batch = todo[:args.limit] if args.limit > 0 else todo
    try:
        run(args, api, batch, todo, prog, prog_path)
    except KeyboardInterrupt:
        save_progress(prog_path, prog)
        print("\nStopped. Progress saved - run the same command again to continue.")


# login(): fallback when no API key is set - username/password session with slskd.
def login(args):
    pw = None if args.ask_password else (os.environ.get("SLSKD_PASS") or password_from_compose())
    if pw:
        print(f"Logging in to slskd as '{args.user}' using the saved password "
              f"({len(pw)} characters)")
    try:
        api = Slskd(args.url, args.user, pw or getpass.getpass("slskd web password: "))
    except SlskdError as e:
        print("Login failed:", e)
        pw = getpass.getpass("Type the slskd web password (the one you use at :5030): ")
        try:
            api = Slskd(args.url, args.user, pw)
        except SlskdError as e2:
            sys.exit(f"Login failed again: {e2}")
    print("Logged in to slskd OK\n")
    return api


# ---------------------------------------------------------------------------------------
# DOWNLOAD WATCHING, RETRIES AND REDO REQUESTS
# ---------------------------------------------------------------------------------------
# slskd states that mean "this download is dead" (they appear as "Completed, TimedOut" etc.)
FAILED = ("TimedOut", "Errored", "Rejected", "Cancelled", "Aborted", "Failed")


REDO = os.path.join(os.path.dirname(os.path.abspath(__file__)), "redo.txt")


# take_redo_requests(): reads and empties redo.txt. The current peer for each listed song
# is added to that song's "tried" list so the re-search picks someone else.
def take_redo_requests(api, args, prog, by_key, lookup):
    """redo.txt: one 'Artist - Title' per line. Each listed song is re-fetched from a
    different peer (the organizer then swaps the bad file for the new one)."""
    if not os.path.exists(REDO):
        return []
    lines = [l.strip() for l in open(REDO, encoding="utf-8") if l.strip() and not l.startswith("#")]
    open(REDO, "w").close()
    out = []
    for line in lines:
        a, _, t = line.partition(" - ")
        want_a, want_t = norm(a), norm(t)
        hit = [k for k, s in by_key.items()
               if norm(s["artist"]) == want_a and (norm(s["title"]) == want_t or norm(clean_title(s["title"])) == want_t)]
        if not hit:
            hit = [k for k, s in by_key.items() if want_a in norm(s["artist"]) and want_t in norm(s["title"])]
        if not hit:
            print(f"   REDO: couldn't find '{line}' in the playlist - check the spelling")
            continue
        k = hit[0]
        q = prog["queued"].pop(k, None)
        if q:
            f = lookup.get((q.get("user"), q.get("file")))
            if f and not str(f.get("state", "")).startswith("Completed"):
                api.remove(q["user"], f.get("id", ""))
            prog["tried"].setdefault(k, []).append(q["user"])
        prog["missing"].pop(k, None)
        print(f"   REDO  {k}  - will fetch from a different peer")
        out.append(by_key[k])
    return out


# check_transfers(): runs every 2 minutes. Compares the progress file with slskd's
# download list and sorts each song into done / still going / retry / give up.
def check_transfers(api, args, prog, prog_path, by_key):
    """Look at slskd's download list. Mark finished songs done; pull failed or stalled
    ones out so they get re-searched with a different peer. Returns (#pending, retry list)."""
    try:
        files = api.list_downloads()
    except (SlskdError, urllib.error.URLError) as e:
        print("   couldn't read download list:", e)
        return None, []
    lookup = {(f.get("username"), f.get("filename")): f for f in files}
    now, pending, retry = time.time(), 0, []
    retry += take_redo_requests(api, args, prog, by_key, lookup)
    for k, q in list(prog["queued"].items()):
        if q.get("status") == "ok":
            continue
        f = lookup.get((q.get("user"), q.get("file")))
        q.setdefault("at", now)
        if f is None:
            # slskd no longer lists it (cleared by hand or restarted) - assume done if it was ok before
            continue
        st = str(f.get("state", ""))
        if st.startswith("Completed") and "Succeeded" in st:
            q["status"] = "ok"
            continue
        failed = st.startswith("Completed") and any(w in st for w in FAILED)
        stalled = (not st.startswith("Completed") and "InProgress" not in st and
                   now - q["at"] > args.stall_minutes * 60)
        if failed or stalled:
            why = st if failed else f"no start after {args.stall_minutes} min ({st})"
            api.remove(q["user"], f.get("id", ""))
            prog["tried"].setdefault(k, []).append(q["user"])
            del prog["queued"][k]
            song = by_key.get(k)
            if song and len(prog["tried"][k]) < args.max_tries:
                print(f"   RETRY  {k}  - {why}")
                retry.append(song)
            else:
                print(f"   GAVE UP  {k}  - {why} (tried {len(prog['tried'][k])} peers)")
                prog["missing"][k] = "failed downloads"
        else:
            pending += 1
    save_progress(prog_path, prog)
    return pending, retry


# wait_for_slot(): blocks while --max-active downloads are already running.
def wait_for_slot(api, max_active):
    shown = False
    while True:
        try:
            active, remote = api.download_counts()
        except (SlskdError, urllib.error.URLError) as e:
            print("   couldn't read download list, retrying in 60s:", e)
            time.sleep(60)
            continue
        if active < max_active:
            return
        if not shown:
            print(f"   {active} downloads running (max {max_active}), "
                  f"{remote} waiting in other users' queues - pausing until one finishes...")
            shown = True
        time.sleep(30)


# fetch_one(): search for one song (artist + title, then title alone as a fallback),
# pick the best peers, and queue the download with the first one that accepts it.
# Returns True (queued), False (not found), None (error - will be tried again later).
def fetch_one(api, args, song, prog, prog_path):
    k = key(song)
    skip = set(prog["tried"].get(k, []))
    q = query_for(song)
    tries = f" (try {len(skip) + 1})" if skip else ""
    print(f"[{time.strftime('%H:%M')}] {song['artist']} - {song['title']}{tries}  (search: '{q}')")
    try:
        responses = api.search(q)
    except (SlskdError, urllib.error.URLError) as e:
        print("   search error:", e)
        return None
    cands = best_matches(song, responses, skip)
    if not cands:
        q2 = norm(clean_title(song["title"]))
        if q2 and q2 != q and len(q2) >= 6:
            print(f"   no match, trying title only: '{q2}'")
            time.sleep(args.pause)
            try:
                cands = best_matches(song, api.search(q2), skip)
            except (SlskdError, urllib.error.URLError) as e:
                print("   search error:", e)
    if not cands:
        print(f"   NOT FOUND" + (" from a new peer" if skip else ""))
        prog["missing"][k] = q
        if not args.dry_run:
            save_progress(prog_path, prog)
        return False
    for sc, user, f in cands:                       # next-best peer if one is offline
        fname = f["filename"].replace("\\", "/").rsplit("/", 1)[-1]
        info = f"{f.get('bitRate')}kbps" if f.get("bitRate") else ""
        print(f"   PICK  score {sc:.0f}  {user}: {fname} {info}")
        if args.dry_run:
            return True
        try:
            api.download(user, f["filename"], f["size"])
            prog["queued"][k] = {"user": user, "file": f["filename"], "at": time.time()}
            prog["missing"].pop(k, None)
            save_progress(prog_path, prog)
            return True
        except (SlskdError, urllib.error.URLError) as e:
            print("   download error:", str(e)[:120], "- trying next peer")
    print("   all candidate peers failed - will retry on the next run")
    return None

# run(): the main loop. Search/queue songs one by one (retries jump to the front of the
# queue), check transfers every 2 minutes, then keep watching until nothing is pending.
def run(args, api, batch, todo, prog, prog_path):
    by_key = {key(s): s for s in json.load(open(args.playlist, encoding="utf-8"))}
    queue = list(batch)
    got = miss = 0
    last_check = 0
    while True:
        if not args.dry_run and time.time() - last_check > 120:
            pending, retry = check_transfers(api, args, prog, prog_path, by_key)
            queue = retry + queue
            last_check = time.time()
        else:
            pending = None
        if queue:
            song = queue.pop(0)
            if not args.dry_run:
                wait_for_slot(api, args.max_active)
            r = fetch_one(api, args, song, prog, prog_path)
            got += r is True
            miss += r is False
            if queue:
                time.sleep(args.pause)
            continue
        if args.dry_run or args.no_watch:
            break
        if pending is None:
            pending, retry = check_transfers(api, args, prog, prog_path, by_key)
            queue = retry + queue
            last_check = time.time()
        if queue:
            continue
        if not pending:
            break
        print(f"[{time.strftime('%H:%M')}] all searched - watching {pending} download(s) still going...")
        time.sleep(120)

    ok = sum(1 for q in prog["queued"].values() if q.get("status") == "ok")
    print(f"\n[{time.strftime('%H:%M')}] Finished. Picks this run: {got} | not found: {miss}"
          + (" (dry run - nothing downloaded)" if args.dry_run else
             f" | downloaded OK overall: {ok} | gave up / not found overall: {len(prog['missing'])}"))


if __name__ == "__main__":
    main()
