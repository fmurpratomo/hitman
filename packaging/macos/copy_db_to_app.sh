#!/usr/bin/env bash
# Copy the terminal Hitman's database into Hitman.app.
#
#   packaging/macos/copy_db_to_app.sh [-y] [SOURCE]
#
# SOURCE defaults to data/hitman.db in this project. The copy goes to
# ~/Library/Application Support/Hitman/hitman.db, where Hitman.app keeps its
# data. Anything the app had there is kept beside it as hitman.db.bak-<time>,
# never deleted. -y replaces it without asking.
#
# Hitman.app must be closed. A terminal hitman, or the launchd job, can keep
# running: the copy is taken with SQLite's backup command rather than cp, so it
# is a consistent snapshot even if a write lands while it is being made.
set -euo pipefail

usage() { sed -n '2,13p' "$0" | sed 's/^# \{0,1\}//'; }
die() { echo "error: $*" >&2; exit 1; }

assume_yes=false
while getopts ":yh" opt; do
  case $opt in
    y) assume_yes=true ;;
    h) usage; exit 0 ;;
    *) usage >&2; exit 2 ;;
  esac
done
shift $((OPTIND - 1))
[[ $# -le 1 ]] || { usage >&2; exit 2; }

ROOT=$(cd "$(dirname "$0")/../.." && pwd)
SOURCE=${1:-$ROOT/data/hitman.db}
DEST_DIR="$HOME/Library/Application Support/Hitman"
DEST="$DEST_DIR/hitman.db"
STAMP=$(date +%Y%m%d-%H%M%S)
BACKUP="$DEST.bak-$STAMP"
INCOMING="$DEST_DIR/.hitman.db.incoming"

command -v sqlite3 >/dev/null || die "sqlite3 not found (macOS ships it as /usr/bin/sqlite3)"
[[ -f "$SOURCE" ]] || die "no database at $SOURCE"
SOURCE="$(cd "$(dirname "$SOURCE")" && pwd)/$(basename "$SOURCE")"
[[ -e "$DEST" && "$SOURCE" -ef "$DEST" ]] && die "$SOURCE already is the app's database"

if pgrep -f "Hitman.app/Contents/MacOS/Hitman" >/dev/null; then
  die "Hitman.app is running. Quit it (Cmd+Q) and run this again."
fi

# Any SQLite file would copy; only a Hitman one is worth copying.
tables=$(sqlite3 -readonly "$SOURCE" \
  "select count(*) from sqlite_master where type = 'table'
   and name in ('saved_requests', 'history')" 2>/dev/null) \
  || die "$SOURCE is not a readable SQLite database"
[[ "$tables" == 2 ]] || die "$SOURCE does not look like a Hitman database"

# "12 saved requests, 340 history, ..." for whichever tables the file has.
summary() {
  local parts=() name count
  for name in saved_requests history environments scenarios load_runs; do
    count=$(sqlite3 -readonly "$1" "select count(*) from $name" 2>/dev/null) || continue
    parts+=("$count ${name//_/ }")
  done
  # macOS's bash 3.2 calls an empty array unbound under set -u.
  [[ ${#parts[@]} -gt 0 ]] || { echo "(could not be read)"; return; }
  local IFS=,
  echo "${parts[*]}" | sed 's/,/, /g'
}

echo "From: $SOURCE"
echo "      $(summary "$SOURCE")"
echo "To:   $DEST"
if [[ -f "$DEST" ]]; then
  echo "      $(summary "$DEST")"
  echo "      This will be replaced, and kept as $(basename "$BACKUP")."
  if ! $assume_yes; then
    answer=""
    read -r -p "Replace the app's data? [y/N] " answer || true
    [[ "$answer" == [yY]* ]] || { echo "Nothing copied."; exit 1; }
  fi
else
  echo "      (the app has no data yet)"
fi

mkdir -p "$DEST_DIR"
rm -f "$INCOMING"
trap 'rm -f "$INCOMING"' EXIT
sqlite3 -cmd ".timeout 5000" "$SOURCE" ".backup '$INCOMING'"
check=$(sqlite3 "$INCOMING" "pragma integrity_check")
[[ "$check" == ok ]] || die "the copy failed SQLite's integrity check: $check"

if [[ -f "$DEST" ]]; then
  mv "$DEST" "$BACKUP"
fi
# A journal left beside the old file would be replayed into the new one.
for side in -journal -wal -shm; do
  if [[ -e "$DEST$side" ]]; then
    mv "$DEST$side" "$BACKUP$side"
  fi
done
mv "$INCOMING" "$DEST"

echo "Copied. Hitman.app now has: $(summary "$DEST")"
