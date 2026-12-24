#!/usr/bin/env python3
"""
slsk_organize.py  -  STEP 3 of the pipeline: file the downloads like Lidarr would,
                     let Lidarr add artwork/metadata, and rebuild your playlists in Jellyfin.
===========================================================================================

WHAT EACH RUN DOES (safe to run every 30 minutes from cron)
  1. FIND   - looks at slsk_fetch.py's progress file for songs it queued, and finds the
              finished file in the Soulseek download folder. Unfinished downloads are not
              there yet (slskd keeps them in its "incomplete" folder), so they're skipped.
  2. TAG    - writes the Apple Music artist / album artist / album / title and the real
              track number into the file, with release noise removed
              ("Song (2016 Remastered)" -> "Song", "Album (Deluxe Edition)" -> "Album").
  3. MOVE   - to  <library>/<Artist>/<Album>/NN - Title.ext
              The artist folder name is the one LIDARR uses (it asks Lidarr), and an album
              folder that already exists for the same album is reused.
  4. LIDARR - adds any new artist with "Monitor: None" (so Lidarr never starts downloading
              their whole discography) and asks Lidarr to refresh them. Lidarr then fetches
              artist info and album covers from MusicBrainz.
  5. JELLYFIN - starts a library scan, then rebuilds each Apple playlist in Jellyfin in
              Apple's order, using the songs Jellyfin already knows. Songs moved in this run
              join their playlists on the NEXT run (after Jellyfin has scanned them).
  6. M3U8   - also writes a .m3u8 copy of every playlist to m3u_dir, usable by any player.

WHAT YOU NEED TO FILL IN  ->  organize.conf  (created on first run, or copy
                               organize.conf.example)
  master            name of the song list made by the browser export (library-master.json)
  playlists         name of the playlist file made by the browser export (apple-playlists.json)
  library           your music library root - Lidarr's root folder, as THIS machine sees it
  soulseek_dir      where slskd saves finished downloads, as THIS machine sees it
  m3u_dir           where to write .m3u8 playlist copies (keep it OUTSIDE the library folder,
                    or Jellyfin may import them as a second set of playlists)
  owner_uid/gid     the user that owns your media files (often 1000:1000)
  lidarr_url        e.g. http://localhost:8686
  lidarr_api_key    Lidarr -> Settings -> General -> Security -> API Key
  jellyfin_url      e.g. http://localhost:8096
  jellyfin_api_key  Jellyfin -> Dashboard -> API Keys -> +
  jellyfin_user     the Jellyfin user who should own the playlists ("" = first admin)

  Lidarr and Jellyfin may see the library under different paths inside their containers
  (e.g. /music) - that's fine: Lidarr paths are translated using Lidarr's root folder, and
  Jellyfin songs are matched by their last three path parts (Artist/Album/file).

USAGE
  python3 slsk_organize.py                     # do everything
  python3 slsk_organize.py --dry-run           # show what would move; change nothing
  python3 slsk_organize.py --no-lidarr         # skip Lidarr (plain artist folder names)
  python3 slsk_organize.py --no-jellyfin       # skip Jellyfin (still writes .m3u8 files)
  python3 slsk_organize.py --playlists-only    # just rebuild playlists

FILES IT KEEPS NEXT TO ITSELF
  organize.conf         your settings (contains API keys - keep it private)
  organize-state.json   which song went where, Lidarr artist cache, last playlist contents

NEEDS  Python 3.8+ and mutagen for tagging:  apt-get install -y python3-mutagen
       (or  pip install mutagen)
"""
import argparse, json, os, re, shutil, sys, time, unicodedata
import urllib.request, urllib.error, urllib.parse

# ---------------------------------------------------------------------------------------
# SETTINGS - defaults used to create organize.conf on the first run.
#   Edit organize.conf, not these lines. PASTE_... values must be replaced before use.
# ---------------------------------------------------------------------------------------
HERE = os.path.dirname(os.path.abspath(__file__))
CONF = os.path.join(HERE, "organize.conf")
STATE = os.path.join(HERE, "organize-state.json")
DEFAULT_CONF = {
    "master": "library-master.json",
    "playlists": "apple-playlists.json",
    "library": "/data/music/library",
    "soulseek_dir": "/data/music/library/Soulseek",
    "m3u_dir": "/data/music/playlists",
    "owner_uid": 1000,
    "owner_gid": 1000,
    "lidarr_url": "http://localhost:8686",
    "lidarr_api_key": "PASTE_LIDARR_API_KEY",
    "jellyfin_url": "http://localhost:8096",
    "jellyfin_api_key": "PASTE_JELLYFIN_API_KEY",
    "jellyfin_user": ""
}
AUDIO = {".mp3", ".flac", ".m4a", ".ogg", ".opus", ".wav", ".aac"}


# ---------------- name helpers (same rules as slsk_fetch.py) ----------------
# ---------------------------------------------------------------------------------------
# NAME HELPERS  (keep these in step with slsk_fetch.py and apple_music_export.js)
# ---------------------------------------------------------------------------------------
# norm(): loose comparison - lower case, no accents, "&" -> "and", no punctuation.
def norm(s):
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    s = s.replace("&", " and ")
    return " ".join(re.sub(r"[^a-z0-9]+", " ", s).split())

# fetch_key(): the ID slsk_fetch.py uses in its progress file ("artist | title").
def fetch_key(song):            # key used by slsk_fetch.py progress file
    return norm(song["artist"]) + " | " + norm(song["title"])

# primary_artist(): the artist the song is filed under - first name in "A, B & C feat. D".
def primary_artist(a):
    first = re.split(r",| & | feat\. | ft\. ", a or "", flags=re.I)[0].strip()
    if len(first) <= 2:     # band names with commas, e.g. "Up, Bustle & Out"
        first = re.split(r" feat\. | ft\. ", a or "", flags=re.I)[0].strip()
    return first or a

# dedupe_key(): one ID per song across playlists and releases (title without (...)/[...],
# first artist, no leading "The"). Used to find each playlist entry's file.
def dedupe_key(song):           # same song across playlists / versions
    t = re.sub(r"[\(\[].*?[\)\]]", "", song["title"] or "").strip()
    t = re.sub(r"\s'\d\d$", "", t)
    a = re.sub(r"^the ", "", norm(primary_artist(song["artist"])))
    return a + "|" + norm(t)

# Words that mark release noise inside (...) or [...]: removed from titles and album names.
NOISE = r"remaster|deluxe|reissue|expanded|edition|anniversary|bonus|version|collector|super deluxe|mono|stereo|edit\b|mix\b"

def clean_title(t):
    """Drop '(2024 Remaster)', '(Single Version)', '(7\" Mix)', '[Bonus Track]' etc. Keeps (feat. X), (Live)."""
    t = re.sub(r"\s*[\(\[][^\)\]]*(" + NOISE + r")[^\)\]]*[\)\]]", "", t or "", flags=re.I)
    t = re.sub(r"\s+-\s+(\d{4} )?remaster(ed)?( \d{4})?$", "", t, flags=re.I)
    return " ".join(t.split()) or "Unknown"

def clean_album(a):
    a = re.sub(r"\s*[\(\[][^\)\]]*(" + NOISE + r")[^\)\]]*[\)\]]", "", a or "", flags=re.I)
    return " ".join(a.split()) or "Singles"

# album_key(): compare album folder names ignoring a year ("2004 - X", "X (2004)").
def album_key(name):
    name = re.sub(r"^\(?\d{4}\)?\s*-\s*", "", name)          # "2004 - Breakaway"
    name = re.sub(r"\s*[\(\[]\d{4}[\)\]]\s*$", "", name)     # "Breakaway (2004)"
    return norm(clean_album(name))

# pick_album_folder(): reuse an existing folder for the same album (e.g. one Lidarr made)
# so one album never ends up split over two folders.
def pick_album_folder(artist_folder, album):
    """Reuse an album folder Lidarr (or an earlier run) already made for the same album."""
    want = album_key(album)
    try:
        for d in os.listdir(artist_folder):
            if os.path.isdir(os.path.join(artist_folder, d)) and album_key(d) == want:
                return d
    except OSError:
        pass
    return safe(album)

# track_number(): the file's own track tag first; otherwise read it from the file name:
#   "07 - Title", "1-07 Title" (disc 1, track 7), "Artist - Album - 14 - Title",
#   "Artist_Album_11_Title". None if nothing sensible is found.
def track_number(path):
    try:
        import mutagen
        f = mutagen.File(path, easy=True)
        v = (f.get("tracknumber") or [None])[0] if f else None
        if v:
            n = int(str(v).split("/")[0])
            if 0 < n < 100:
                return n
    except Exception:
        pass
    b = os.path.splitext(os.path.basename(path))[0]
    for pat in (r"^\s*\d{1,2}[-.](\d{2})\b",         # 1-07, 2.03, 01-10  (disc-track)
                r"^\s*(\d{1,2})(?:\D|$)",              # 07 - Title, 07. Title
                r"\s-\s(\d{1,2})\s-\s",                  # Artist - Album - 14 - Title
                r"[_\s](\d{2})[_\s]"):                  # Artist_Album_11_Title
        m = re.search(pat, b)
        if m and 0 < int(m.group(1)) < 100:
            return int(m.group(1))
    return None


# safe(): make a name safe for Windows/Samba shares too (no < > : " / \\ | ? * etc.).
def safe(name, maxlen=120):
    name = unicodedata.normalize("NFC", name or "Unknown")
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", name)
    name = re.sub(r"\s+", " ", name).strip().rstrip(". ")
    return (name or "Unknown")[:maxlen].rstrip(". ")


# ---------------- small HTTP client ----------------
# http(): minimal JSON HTTP client (standard library only).
def http(method, url, headers=None, body=None, timeout=60):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
        try:
            return json.loads(raw) if raw else None
        except ValueError:
            return None


# ---------------- tagging ----------------
# write_tags(): Apple Music tags via mutagen's "easy" interface (works for MP3, FLAC,
# M4A, OGG/Opus). artist = all artists, albumartist = primary artist (keeps albums together).
def write_tags(path, song, album, trackno, dry):
    if dry:
        return True
    try:
        import mutagen
    except ImportError:
        sys.exit("mutagen missing: run  apt-get install -y python3-mutagen")
    try:
        f = mutagen.File(path, easy=True)
        if f is None:
            return False
        if f.tags is None:
            f.add_tags()
        f["artist"] = song["artist"]
        f["albumartist"] = primary_artist(song["artist"])
        f["album"] = album
        f["title"] = clean_title(song["title"])
        if trackno:
            f["tracknumber"] = str(trackno)
        f.save()
        return True
    except Exception as e:
        print("   tag warning:", e)
        return False


# ---------------- Lidarr ----------------
# ---------------------------------------------------------------------------------------
# LIDARR (API v1)
#   GET  /api/v1/rootfolder        library root + default quality/metadata profiles
#   GET  /api/v1/artist            artists already in Lidarr
#   GET  /api/v1/artist/lookup     search MusicBrainz for an artist name
#   POST /api/v1/artist            add an artist (we use monitored=False, monitor "none",
#                                  no search - Lidarr will NOT download anything itself)
#   POST /api/v1/command           RefreshArtist -> rescan folder + fetch metadata/covers
# ---------------------------------------------------------------------------------------
class Lidarr:
    def __init__(self, url, key, local_root):
        self.url, self.h, self.local_root = url.rstrip("/"), {"X-Api-Key": key}, local_root.rstrip("/")
        roots = self.get("/api/v1/rootfolder")
        if not roots:
            raise RuntimeError("Lidarr has no root folder set")
        self.root = roots[0]
        self.lroot = self.root["path"].rstrip("/")
        self.qp = self.root.get("defaultQualityProfileId") or self.get("/api/v1/qualityprofile")[0]["id"]
        self.mp = self.root.get("defaultMetadataProfileId") or self.get("/api/v1/metadataprofile")[0]["id"]
        self.reload()

    def get(self, p):
        return http("GET", self.url + p, self.h)

    def reload(self):
        self.artists = {norm(a["artistName"]): a for a in self.get("/api/v1/artist") or []}

    def to_local(self, lidarr_path):
        rel = lidarr_path.rstrip("/")[len(self.lroot):].lstrip("/")
        return os.path.join(self.local_root, rel)

    # artist_folder(): where this artist's files go. Existing Lidarr artist -> its folder.
    # Otherwise look the name up on MusicBrainz (through Lidarr), add the exact match and
    # use the folder Lidarr would use. Not on MusicBrainz -> a plain folder, not in Lidarr.
    def artist_folder(self, name, cache, dry):
        """Return (local artist folder, artist id or None). Adds the artist if needed."""
        n = norm(name)
        if n in cache and (dry or not cache[n].get("dry")):
            c = cache[n]
            return os.path.join(self.local_root, c["folder"]), c.get("id")
        a = self.artists.get(n) or self.artists.get(re.sub(r"^the ", "", n))
        if not a:
            try:
                res = self.get("/api/v1/artist/lookup?term=" + urllib.parse.quote(name)) or []
            except Exception as e:
                print("   Lidarr lookup failed:", e)
                res = []
            time.sleep(1)
            match = next((r for r in res if norm(r.get("artistName")) == n), None) or \
                    next((r for r in res if re.sub(r"^the ", "", norm(r.get("artistName"))) == re.sub(r"^the ", "", n)), None)
            if match and norm(match["artistName"]) in self.artists:
                a = self.artists[norm(match["artistName"])]
            elif match and not dry:
                folder = safe(match["artistName"])
                body = dict(match)
                body.update({"qualityProfileId": self.qp, "metadataProfileId": self.mp,
                             "rootFolderPath": self.lroot, "path": self.lroot + "/" + folder,
                             "monitored": False, "monitorNewItems": "none",
                             "addOptions": {"monitor": "none", "searchForMissingAlbums": False}})
                try:
                    a = http("POST", self.url + "/api/v1/artist", self.h, body)
                    print(f"   + added to Lidarr: {a['artistName']}")
                    self.artists[norm(a["artistName"])] = a
                except urllib.error.HTTPError as e:
                    print("   Lidarr add failed:", e.code, e.read().decode()[:200])
                    a = None
            elif match:
                print(f"   (dry run) would add to Lidarr: {match['artistName']}")
                cache[n] = {"folder": safe(match["artistName"]), "id": None, "dry": True}
                return os.path.join(self.local_root, cache[n]["folder"]), None
        if a:
            local = self.to_local(a["path"])
            cache[n] = {"folder": os.path.relpath(local, self.local_root), "id": a["id"]}
            return local, a["id"]
        cache[n] = {"folder": safe(name), "id": None}       # not on MusicBrainz - plain folder
        return os.path.join(self.local_root, safe(name)), None

    def refresh(self, ids):
        if ids:
            http("POST", self.url + "/api/v1/command", self.h, {"name": "RefreshArtist", "artistIds": sorted(ids)})


# ---------------- Jellyfin ----------------
# ---------------------------------------------------------------------------------------
# JELLYFIN
#   Auth: "Authorization: MediaBrowser ..., Token=KEY" (required by Jellyfin 10.11+).
#   GET  /Users                    pick the playlist owner
#   POST /Library/Refresh          rescan libraries
#   GET  /Items?IncludeItemTypes=Audio&Fields=Path    every song + its path
#   GET  /Items?IncludeItemTypes=Playlist             existing playlists
#   POST /Playlists {Name, Ids, UserId, MediaType}    create a playlist in a given order
#   DELETE /Items/{id}             remove the old copy before re-creating it
# ---------------------------------------------------------------------------------------
class Jellyfin:
    def __init__(self, url, key, user):
        self.url = url.rstrip("/")
        # Jellyfin 10.11+ only accepts the Authorization header form
        self.h = {"Authorization": f'MediaBrowser Client="slsk_organize", Device="arr", DeviceId="slsk-organize", Version="1.0", Token="{key}"'}
        try:
            users = http("GET", self.url + "/Users", self.h) or []
        except urllib.error.HTTPError as e:
            if e.code == 401:
                sys.exit("Jellyfin rejected the API key (401). Check it in Dashboard -> API Keys "
                         "and re-run the key step.")
            raise
        u = next((x for x in users if user and x["Name"].lower() == user.lower()), None) or \
            next((x for x in users if x.get("Policy", {}).get("IsAdministrator")), None) or (users[0] if users else None)
        if not u:
            raise RuntimeError("no Jellyfin users found")
        self.uid, self.uname = u["Id"], u["Name"]

    def rescan(self):
        http("POST", self.url + "/Library/Refresh", self.h)

    # audio_by_tail(): map "artist/album/file" (lower case) -> Jellyfin item ID. Matching on
    # the last 3 path parts works whatever path Jellyfin's container uses for the library.
    def audio_by_tail(self):
        q = f"/Items?userId={self.uid}&Recursive=true&IncludeItemTypes=Audio&Fields=Path&EnableImages=false"
        items = (http("GET", self.url + q, self.h, timeout=300) or {}).get("Items", [])
        out = {}
        for it in items:
            p = (it.get("Path") or "").replace("\\", "/").split("/")
            if len(p) >= 3:
                out["/".join(p[-3:]).lower()] = it["Id"]
        return out

    def playlists(self):
        q = f"/Items?userId={self.uid}&Recursive=true&IncludeItemTypes=Playlist"
        return {i["Name"]: i["Id"] for i in (http("GET", self.url + q, self.h) or {}).get("Items", [])}

    # recreate(): Jellyfin can only append to a playlist, so to keep Apple's order we delete
    # and re-create it - but only when its contents actually changed.
    def recreate(self, name, ids, old_id):
        if old_id:
            http("DELETE", f"{self.url}/Items/{old_id}", self.h)
        r = http("POST", self.url + "/Playlists", self.h,
                 {"Name": name, "Ids": ids, "UserId": self.uid, "MediaType": "Audio"})
        return (r or {}).get("Id")


# ---------------- main steps ----------------
# ---------------------------------------------------------------------------------------
# FILE HELPERS
# ---------------------------------------------------------------------------------------
def load_json(path, default):
    return json.load(open(path, encoding="utf-8")) if os.path.exists(path) else default

def save_json(path, obj):
    tmp = path + ".tmp"
    json.dump(obj, open(tmp, "w", encoding="utf-8"), indent=1, ensure_ascii=False)
    os.replace(tmp, path)

def chown_tree(path, stop, uid, gid):
    while path and path.startswith(stop) and path != stop:
        try:
            os.chown(path, uid, gid)
        except OSError:
            pass
        path = os.path.dirname(path)

# index_soulseek(): one walk of the download folder -> {file name: [paths]} for fast lookup.
def index_soulseek(root):
    idx = {}
    for dp, _, files in os.walk(root):
        for f in files:
            idx.setdefault(f.lower(), []).append(os.path.join(dp, f))
            idx.setdefault(norm(os.path.splitext(f)[0]), []).append(os.path.join(dp, f))
    return idx

# find_local(): slskd saves "@@share\\Music\\Album\\01 Song.mp3" as
# <soulseek_dir>/Album/01 Song.mp3 - find that file (by name, preferring the same
# parent folder name). None = not downloaded yet.
def find_local(remote, idx):
    parts = remote.replace("\\", "/").split("/")
    base, parent = parts[-1], (parts[-2] if len(parts) > 1 else "")
    cands = idx.get(base.lower()) or idx.get(norm(os.path.splitext(base)[0])) or []
    cands = [c for c in cands if os.path.exists(c)]
    for c in cands:
        if os.path.basename(os.path.dirname(c)).lower() == parent.lower():
            return c
    return cands[0] if cands else None

# ---------------------------------------------------------------------------------------
# STEP A - ORGANIZE: tag + move every finished download, then refresh Lidarr artists.
#   A song is skipped if it was already filed from the same download. If slsk_fetch.py
#   re-fetched it (redo.txt), the old file is replaced by the new one.
# ---------------------------------------------------------------------------------------
def organize(conf, state, lidarr, dry):
    prog_path = os.path.splitext(os.path.join(HERE, conf["master"]))[0] + ".progress.json"
    prog = load_json(prog_path, {"queued": {}})
    pls = load_json(os.path.join(HERE, conf["playlists"]), [])
    master = load_json(os.path.join(HERE, conf["master"]), [])
    # every Apple song variant we know -> its metadata
    by_fetch = {}
    for s in master + [s for p in pls for s in p["songs"]]:
        by_fetch.setdefault(fetch_key(s), s)
    idx = index_soulseek(conf["soulseek_dir"])
    done = state.setdefault("songs", {})
    acache = state.setdefault("artists", {})
    srcs = state.setdefault("sources", {})
    refresh_ids, moved = set(), 0
    for fk, q in prog.get("queued", {}).items():
        song = by_fetch.get(fk)
        if not song:
            continue
        dk = dedupe_key(song)
        if dk in done and os.path.exists(os.path.join(conf["library"], done[dk])) \
                and srcs.get(dk, q["file"]) == q["file"]:
            continue                                    # already filed (and not redone)
        src = find_local(q["file"], idx)
        if not src:
            continue                                    # not finished downloading yet
        ext = os.path.splitext(src)[1].lower()
        if ext not in AUDIO:
            continue
        artist = primary_artist(song["artist"])
        if lidarr:
            afolder, aid = lidarr.artist_folder(artist, acache, dry)
        else:
            afolder, aid = os.path.join(conf["library"], safe(artist)), None
        album_tag = clean_album(song.get("album"))
        album_dir = pick_album_folder(afolder, album_tag)
        trackno = track_number(src)
        fname = (f"{trackno:02d} - " if trackno else "") + safe(clean_title(song["title"]), 150) + ext
        dst = os.path.join(afolder, album_dir, fname)
        rel = os.path.relpath(dst, conf["library"])
        print(f"{'(dry) ' if dry else ''}{os.path.relpath(src, conf['soulseek_dir'])}\n   -> {rel}")
        if dry:
            continue
        old = done.get(dk)
        replacing = old and srcs.get(dk) and srcs.get(dk) != q["file"]
        if replacing and os.path.exists(os.path.join(conf["library"], old)):
            os.remove(os.path.join(conf["library"], old))
            print("   replaced the earlier (redone) copy")
        elif os.path.exists(dst) and os.path.abspath(dst) != os.path.abspath(src):
            print("   already there - keeping existing file, leaving download in Soulseek folder")
            done[dk] = rel
            srcs[dk] = q["file"]
            continue
        write_tags(src, song, album_tag, trackno, dry)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.move(src, dst)
        os.chown(dst, conf["owner_uid"], conf["owner_gid"])
        chown_tree(os.path.dirname(dst), conf["library"], conf["owner_uid"], conf["owner_gid"])
        srcs[dk] = q["file"]
        done[dk] = rel
        moved += 1
        if aid:
            refresh_ids.add(aid)
        if moved % 25 == 0:
            save_json(STATE, state)
    # tidy empty folders left in the Soulseek folder
    if not dry:
        for dp, dirs, files in os.walk(conf["soulseek_dir"], topdown=False):
            if dp != conf["soulseek_dir"] and not os.listdir(dp):
                try:
                    os.rmdir(dp)
                except OSError:
                    pass
    print(f"\nMoved {moved} file(s). Library songs tracked: {len(done)}")
    if lidarr and refresh_ids and not dry:
        lidarr.refresh(refresh_ids)
        print(f"Lidarr: refreshing {len(refresh_ids)} artist(s) - metadata and covers will appear shortly")
    return moved

# ---------------------------------------------------------------------------------------
# STEP B - PLAYLISTS: for each Apple playlist, list the songs we have (Apple order),
#   write the .m3u8 copy, and (re)create the Jellyfin playlist if it changed.
# ---------------------------------------------------------------------------------------
def build_playlists(conf, state, jf, dry):
    pls = load_json(os.path.join(HERE, conf["playlists"]), [])
    done = state.get("songs", {})
    os.makedirs(conf["m3u_dir"], exist_ok=True)
    jitems = jf.audio_by_tail() if jf else {}
    jexisting = jf.playlists() if jf else {}
    pstate = state.setdefault("playlists", {})
    for p in pls:
        rels = []
        for s in p["songs"]:
            r = done.get(dedupe_key(s))
            if r and r not in rels:
                rels.append(r)
        name = p["name"]
        # m3u8 (relative paths from m3u_dir)
        if not dry:
            path = os.path.join(conf["m3u_dir"], safe(name) + ".m3u8")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("#EXTM3U\n")
                for r in rels:
                    fh.write(os.path.relpath(os.path.join(conf["library"], r), conf["m3u_dir"]) + "\n")
            os.chown(path, conf["owner_uid"], conf["owner_gid"])
        if not jf:
            continue
        ids = []
        for r in rels:
            tail = "/".join(r.replace("\\", "/").split("/")[-3:]).lower()
            if tail in jitems:
                ids.append(jitems[tail])
        if not ids:
            continue
        if pstate.get(name) == ids and name in jexisting:
            continue                                    # unchanged
        print(f"Jellyfin playlist '{name}': {len(ids)} of {len(p['songs'])} songs"
              + (" (dry run)" if dry else ""))
        if not dry:
            jf.recreate(name, ids, jexisting.get(name))
            pstate[name] = ids
    if jf and not dry:
        print(f"Jellyfin playlists are owned by user '{jf.uname}'")


# ---------------------------------------------------------------------------------------
# MAIN
# ---------------------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--no-lidarr", action="store_true")
    ap.add_argument("--no-jellyfin", action="store_true")
    ap.add_argument("--playlists-only", action="store_true")
    args = ap.parse_args()

    if not os.path.exists(CONF):
        json.dump(DEFAULT_CONF, open(CONF, "w"), indent=2)
        sys.exit(f"Created {CONF} - paste your Lidarr and Jellyfin API keys into it, then run again.")
    conf = dict(DEFAULT_CONF, **json.load(open(CONF)))
    state = load_json(STATE, {})
    print(time.strftime("[%Y-%m-%d %H:%M] slsk_organize"))

    lidarr = jf = None
    if not args.no_lidarr and not args.playlists_only:
        if "PASTE" in conf["lidarr_api_key"]:
            sys.exit("Put your Lidarr API key in organize.conf (or use --no-lidarr)")
        lidarr = Lidarr(conf["lidarr_url"], conf["lidarr_api_key"], conf["library"])
    if not args.no_jellyfin:
        if "PASTE" in conf["jellyfin_api_key"]:
            sys.exit("Put your Jellyfin API key in organize.conf (or use --no-jellyfin)")
        jf = Jellyfin(conf["jellyfin_url"], conf["jellyfin_api_key"], conf.get("jellyfin_user"))

    moved = 0
    if not args.playlists_only:
        moved = organize(conf, state, lidarr, args.dry_run)
        if not args.dry_run:
            save_json(STATE, state)
    if jf and moved and not args.dry_run:
        jf.rescan()
        print("Jellyfin: library rescan started - new songs join the playlists on the next run")
    build_playlists(conf, state, jf, args.dry_run)
    if not args.dry_run:
        save_json(STATE, state)


if __name__ == "__main__":
    main()
