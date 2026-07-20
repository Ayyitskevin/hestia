#!/usr/bin/env bash
# Daily SQLite backup with 14-day rotation. Uses SQLite's online-backup API via
# python3 (safe against a live WAL database — never copy the file directly, and
# no sqlite3 CLI needed, so it runs unchanged inside the app container).
#
#   HESTIA_DATA_DIR=/srv/hestia/data bash scripts/backup.sh
#
# Hosted (docker compose): the `backup` service in docker-compose.yml runs this
# daily against the shared data volume. See docs/backup-restore.md.
set -euo pipefail

DATA_DIR="${HESTIA_DATA_DIR:-./data}"
DB="$DATA_DIR/hestia.db"
OUT_DIR="${HESTIA_BACKUP_DIR:-$DATA_DIR/backups}"
REQUESTED_OUT_DIR="$OUT_DIR"
MEDIA_DIR="${HESTIA_MEDIA_DIR:-$DATA_DIR/media}"
STORAGE_BACKEND="${HESTIA_STORAGE_BACKEND:-local}"
KEEP="${HESTIA_BACKUP_KEEP:-14}"

# Fail LOUDLY when the DB isn't where we expect — a silent exit-0 here would let a
# data-dir misconfiguration masquerade as "backups green" while nothing is backed up.
[ -f "$DB" ] || { echo "ERROR: no database at $DB — check HESTIA_DATA_DIR" >&2; exit 1; }
[ "$STORAGE_BACKEND" = "local" ] || {
  echo "ERROR: recovery manifests currently require local media inventory; storage backend '$STORAGE_BACKEND' needs provider-native snapshot evidence" >&2
  exit 1
}
[[ "$KEEP" =~ ^[1-9][0-9]*$ ]] || {
  echo "ERROR: HESTIA_BACKUP_KEEP must be a positive integer" >&2
  exit 2
}
mkdir -p "$OUT_DIR"

# Serialize publication, orphan cleanup, and rotation per output directory. The
# child acquires flock on fd 9's inherited open-file description; this shell keeps
# fd 9 open and uses it as the pinned output directory until the backup exits.
exec 9<"$OUT_DIR"
if ! OUT_DIR_LOCK_INFO="$(python3 - "$REQUESTED_OUT_DIR" <<'PY'
import fcntl
import os
import stat
import sys

path = sys.argv[1]
try:
    fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    print(f"ERROR: another backup holds the output lock for {path}", file=sys.stderr)
    sys.exit(1)
opened = os.fstat(9)
current = os.stat(path)
if (
    not stat.S_ISDIR(opened.st_mode)
    or not stat.S_ISDIR(current.st_mode)
    or (opened.st_dev, opened.st_ino) != (current.st_dev, current.st_ino)
):
    print(
        f"ERROR: backup output directory changed during lock acquisition: {path}",
        file=sys.stderr,
    )
    sys.exit(1)
print(os.path.realpath(path))
print(f"{opened.st_dev}:{opened.st_ino}")
PY
)"; then
  exec 9<&-
  exit 1
fi
CANONICAL_OUT_DIR="${OUT_DIR_LOCK_INFO%%$'\n'*}"
OUT_DIR_ID="${OUT_DIR_LOCK_INFO#*$'\n'}"
[ -n "$CANONICAL_OUT_DIR" ] && [ -n "$OUT_DIR_ID" ] || {
  echo "ERROR: backup output lock identity was incomplete" >&2
  exit 1
}
OUT_DIR="/proc/self/fd/9"

assert_output_dir_stable() {
  python3 - "$REQUESTED_OUT_DIR" "$OUT_DIR_ID" <<'PY'
import os
import stat
import sys

path, expected = sys.argv[1], sys.argv[2]
try:
    opened = os.fstat(9)
    current = os.stat(path)
except OSError as exc:
    print(
        f"ERROR: backup output directory became unavailable ({type(exc).__name__})",
        file=sys.stderr,
    )
    sys.exit(1)
actual = f"{opened.st_dev}:{opened.st_ino}"
if (
    not stat.S_ISDIR(opened.st_mode)
    or not stat.S_ISDIR(current.st_mode)
    or actual != expected
    or (opened.st_dev, opened.st_ino) != (current.st_dev, current.st_ino)
):
    print(
        "ERROR: backup output directory inode/path drift detected",
        file=sys.stderr,
    )
    sys.exit(1)
PY
}

STAMP="$(date +%Y%m%d-%H%M%S)-$$"
TARGET="$OUT_DIR/hestia-$STAMP.db"
ARTIFACT="$TARGET.gz"
MANIFEST="$ARTIFACT.manifest.json"
[ ! -e "$ARTIFACT" ] && [ ! -e "$MANIFEST" ] || {
  echo "ERROR: refusing to overwrite an existing recovery set for stamp $STAMP" >&2
  exit 1
}

TMP_DB=""
TMP_ARTIFACT=""
TMP_MANIFEST=""
cleanup() {
  local rc=$?
  trap - EXIT
  set +e
  if [ -n "$TMP_DB" ]; then
    rm -f -- "$TMP_DB"
  fi
  if [ -n "$TMP_ARTIFACT" ]; then
    rm -f -- "$TMP_ARTIFACT"
  fi
  if [ -n "$TMP_MANIFEST" ]; then
    rm -f -- "$TMP_MANIFEST"
  fi
  exit "$rc"
}
trap cleanup EXIT

# Exclusive randomized staging names prevent a stale temp or symlink from
# redirecting SQLite/gzip/manifest writes.
TMP_DB="$(mktemp "$OUT_DIR/.hestia-db.XXXXXXXX.tmp")"
TMP_ARTIFACT="$(mktemp "$OUT_DIR/.hestia-artifact.XXXXXXXX.tmp")"
TMP_MANIFEST="$(mktemp "$OUT_DIR/.hestia-manifest.XXXXXXXX.tmp")"
chmod 600 "$TMP_DB" "$TMP_ARTIFACT" "$TMP_MANIFEST"

python3 - "$DB" "$TMP_DB" <<'PY'
import sqlite3
import sys

src = sqlite3.connect(sys.argv[1])
dst = sqlite3.connect(sys.argv[2])
with dst:
    src.backup(dst)
dst.close()
src.close()
PY
gzip -c "$TMP_DB" > "$TMP_ARTIFACT"

# The final .db.gz is not published until its mandatory manifest has validated
# the DB snapshot and every local original/thumbnail referenced by that snapshot.
python3 -m hestia.recovery manifest-build "$TMP_ARTIFACT" "$TMP_DB" \
  --media-dir "$MEDIA_DIR" \
  --artifact-filename "$(basename -- "$ARTIFACT")" \
  --max-files 500000 \
  --json-out "$TMP_MANIFEST"

# Publish with non-overwriting hard links while the output-directory lock is
# held. The artifact appears first and the manifest last, so the sidecar is the
# commit marker for a complete recovery set. An interrupted artifact without a
# sidecar is retained as source evidence but restore will refuse it.
assert_output_dir_stable
ln -- "$TMP_ARTIFACT" "$ARTIFACT"
rm -- "$TMP_ARTIFACT"
TMP_ARTIFACT=""
ln -- "$TMP_MANIFEST" "$MANIFEST"
rm -- "$TMP_MANIFEST"
TMP_MANIFEST=""
assert_output_dir_stable

# Clean final sidecars whose artifacts were never published, including debris
# left by an interrupted older run. Never remove an artifact merely for lacking
# a sidecar; restore remains fail-closed and operators retain the source bytes.
shopt -s nullglob
for orphan_manifest in "$OUT_DIR"/hestia-*.db.gz.manifest.json; do
  paired_artifact="${orphan_manifest%.manifest.json}"
  if [ ! -f "$paired_artifact" ]; then
    rm -f -- "$orphan_manifest"
  fi
done
shopt -u nullglob

# Rotate artifact + sidecar pairs together.
mapfile -t expired < <(
  ls -1t "$OUT_DIR"/hestia-*.db.gz 2>/dev/null | tail -n "+$((KEEP + 1))"
)
for old_artifact in "${expired[@]}"; do
  rm -f -- "$old_artifact" "$old_artifact.manifest.json"
done

assert_output_dir_stable
[ -f "$ARTIFACT" ] && [ -f "$MANIFEST" ] || {
  echo "ERROR: backup publication incomplete; recovery set is not usable" >&2
  exit 1
}
shopt -s nullglob
kept_artifacts=("$OUT_DIR"/hestia-*.db.gz)
kept="${#kept_artifacts[@]}"
shopt -u nullglob
echo "backed up → $CANONICAL_OUT_DIR/$(basename -- "$ARTIFACT") + $CANONICAL_OUT_DIR/$(basename -- "$MANIFEST") ($kept recovery sets kept)"
