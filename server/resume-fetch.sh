#!/bin/sh
# resume-fetch.sh - start slsk_fetch.py in the background unless it is already running.
# Used by cron at boot (see crontab.example) so an interrupted run carries on by itself.
# Edit LIST if your song list has a different name.
DIR="$(cd "$(dirname "$0")" && pwd)"
LIST="library-master.json"

cd "$DIR" || exit 1
pgrep -f "python3 -u slsk_fetch.py" >/dev/null && exit 0
nohup python3 -u slsk_fetch.py "$LIST" >> fetch.log 2>&1 &
