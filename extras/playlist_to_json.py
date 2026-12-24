#!/usr/bin/env python3
"""Turn an Apple Music playlist into a clean JSON list of {artist, title, ...}.

Accepts any of these as input:
  * a PDF printed/saved from music.apple.com (the playlist page)
  * text copied from music.apple.com (title / artist / duration lines)
  * a tab-separated export from the Apple Music / iTunes app (has a "Name" and "Artist" header)

Usage:
  python3 playlist_to_json.py INPUT [INPUT ...] -o playlist.json
Multiple inputs are merged and de-duplicated (handy when a long playlist is saved in several parts).
"""
import argparse, json, re, subprocess, sys
from pathlib import Path

DURATION = re.compile(r"^\d{1,2}:\d{2}(:\d{2})?$")
STOP = re.compile(r"^\d[\d,]* songs?,", re.I)

def read_text(path: Path) -> str:
    if path.suffix.lower() == ".pdf":
        try:
            from pypdf import PdfReader
            return "\n".join(p.extract_text() or "" for p in PdfReader(str(path)).pages)
        except ImportError:
            return subprocess.run(["pdftotext", str(path), "-"], capture_output=True, text=True).stdout
    for enc in ("utf-8-sig", "utf-16", "latin-1"):
        try:
            return path.read_text(encoding=enc)
        except UnicodeError:
            continue
    return path.read_text(errors="ignore")

def parse_tsv(text):
    lines = [l for l in text.splitlines() if l.strip()]
    header = [h.strip().lower() for h in lines[0].split("\t")]
    i_name, i_artist = header.index("name"), header.index("artist")
    i_album = header.index("album") if "album" in header else None
    i_time = header.index("time") if "time" in header else None
    out = []
    for l in lines[1:]:
        c = l.split("\t")
        if len(c) <= max(i_name, i_artist): continue
        t = {"artist": c[i_artist].strip(), "title": c[i_name].strip()}
        if i_album is not None and i_album < len(c) and c[i_album].strip(): t["album"] = c[i_album].strip()
        if i_time is not None and i_time < len(c) and c[i_time].strip(): t["duration"] = c[i_time].strip()
        out.append(t)
    return out

def parse_web(text):
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    out = []
    for i, l in enumerate(lines):
        if STOP.match(l): break
        m = re.match(r"^(.*\S)\s+(\d{1,2}:\d{2}(?::\d{2})?)$", l)
        if m and not DURATION.match(l) and i >= 1:
            title, artist = lines[i - 1], m.group(1)
            if not DURATION.match(title):
                out.append({"artist": artist, "title": title, "duration": m.group(2)})
            continue
        if DURATION.match(l) and i >= 2:
            title, artist = lines[i - 2], lines[i - 1]
            if DURATION.match(title) or DURATION.match(artist): continue
            out.append({"artist": artist, "title": title, "duration": l})
    return out

def parse(path: Path):
    text = read_text(path)
    first = text.lstrip().splitlines()[0] if text.strip() else ""
    if "\t" in first and "name" in first.lower() and "artist" in first.lower():
        return parse_tsv(text)
    return parse_web(text)

def clean(s):
    return (s.replace("\u02bc", "'").replace("\u2019", "'").replace("\u2018", "'").replace("\u201c", '"')
             .replace("\u201d", '"').replace("\u00a0", " ").strip())

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("inputs", nargs="+")
    ap.add_argument("-o", "--output", default="playlist.json")
    a = ap.parse_args()
    tracks, seen = [], set()
    for p in a.inputs:
        for t in parse(Path(p)):
            t = {k: clean(v) for k, v in t.items()}
            key = (t["artist"].lower(), t["title"].lower())
            if key in seen: continue
            seen.add(key); tracks.append(t)
    Path(a.output).write_text(json.dumps(tracks, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"{len(tracks)} tracks -> {a.output}")
    for t in tracks: print(f"  {t['artist']} - {t['title']}")

if __name__ == "__main__":
    main()
