#!/usr/bin/env bash
# Restore the Hestia database from a backup produced by scripts/backup.sh.
#
#   HESTIA_DATA_DIR=/path/to/scratch bash scripts/restore.sh <backup.db[.gz]> [--allow-production]
#
# Safety rails, in order:
#   0. refuses symlinked data dirs; production-like paths require explicit override
#   1. pins + exclusively locks the canonical target directory end-to-end
#   2. refuses app WAL activity both before and after potentially long validation
#   3. requires and validates the artifact + manifest + referenced media
#   4. unpacks to an O_EXCL mode-0600 same-FS candidate and pins its identity
#   5. rechecks target inode + candidate identity/hash/integrity/schema at swap boundary
#   6. creates unique non-overwriting marker + pre-restore safety evidence
#   7. hard-links the exact pinned inode into place, then revalidates the full set
#   8. relinks only fingerprint-verified rollback evidence on failure or signal
# Full drill: docs/backup-restore.md · automated: scripts/restore-drill.sh
set -euo pipefail

REQUESTED_DATA_DIR="${HESTIA_DATA_DIR:-./data}"
REQUESTED_MEDIA_DIR="${HESTIA_MEDIA_DIR:-$REQUESTED_DATA_DIR/media}"
CORRELATION_ID="${HESTIA_RECOVERY_CORRELATION_ID:-$(python3 -c 'import uuid; print(uuid.uuid4().hex[:12])')}"
export HESTIA_RECOVERY_CORRELATION_ID="$CORRELATION_ID"

CANONICAL_DATA_DIR=""
PINNED_DATA_DIR=""
DATA_DIR=""
DB=""
SAFETY_DIR=""
MEDIA_DIR=""
MEDIA_DISPLAY=""
MEDIA_ID=""
TMP=""
MARKER=""
SAFETY=""
SAFETY_ID=""
SAFETY_COPY_ID=""
SAFETY_COPY_SHA256=""
MARKER_DISPLAY=""
SAFETY_DISPLAY=""
CANDIDATE_ID=""
CANDIDATE_INODE_ID=""
CANDIDATE_BASENAME=""
LIVE_MOVED=0
CANDIDATE_INSTALLED=0

SRC=""
FORCE_LIVE_WAL=""
ALLOW_PRODUCTION=""
MANIFEST="${HESTIA_BACKUP_MANIFEST:-}"
args=("$@")
i=0
while [ "$i" -lt "${#args[@]}" ]; do
  arg="${args[$i]}"
  case "$arg" in
    --force)
      echo "ERROR: --force is not accepted; stop the app or explicitly pass --force-live-wal" >&2
      exit 2
      ;;
    --force-live-wal) FORCE_LIVE_WAL="--force-live-wal" ;;
    --allow-production) ALLOW_PRODUCTION="--allow-production" ;;
    --manifest)
      i=$((i + 1))
      if [ "$i" -ge "${#args[@]}" ]; then
        echo "ERROR: --manifest requires a path" >&2
        exit 2
      fi
      MANIFEST="${args[$i]}"
      ;;
    --manifest=*) MANIFEST="${arg#--manifest=}" ;;
    -*)
      echo "ERROR: unknown flag $arg" >&2
      exit 2
      ;;
    *)
      if [ -z "$SRC" ]; then SRC="$arg"
      else
        echo "ERROR: unexpected argument $arg" >&2
        exit 2
      fi
      ;;
  esac
  i=$((i + 1))
done

[ -n "$SRC" ] || { echo "usage: restore.sh <backup.db[.gz]> [--allow-production] [--force-live-wal] [--manifest PATH]" >&2; exit 2; }
[ -f "$SRC" ] || { echo "ERROR: no backup at $SRC (correlation_id=$CORRELATION_ID)" >&2; exit 1; }
[ -r "$SRC" ] || { echo "ERROR: backup not readable: $SRC (correlation_id=$CORRELATION_ID)" >&2; exit 1; }
if [ -z "$MANIFEST" ]; then
  MANIFEST="$SRC.manifest.json"
fi
[ -f "$MANIFEST" ] || {
  echo "ERROR: mandatory recovery manifest missing at $MANIFEST — live database untouched (correlation_id=$CORRELATION_ID)" >&2
  exit 1
}
[ -r "$MANIFEST" ] || {
  echo "ERROR: recovery manifest not readable: $MANIFEST — live database untouched (correlation_id=$CORRELATION_ID)" >&2
  exit 1
}

# Resolve once, refuse a retargetable data-dir symlink, and then operate through
# an open directory descriptor. The canonical pathname is checked again at each
# swap boundary so a renamed/replaced target cannot be mistaken for the locked one.
if ! CANONICAL_DATA_DIR="$(python3 - "$REQUESTED_DATA_DIR" "$ALLOW_PRODUCTION" "$CORRELATION_ID" <<'PY'
import sys
from hestia.recovery import RecoveryError, assert_stable_restore_target, structured_diag

data_dir, allow_flag, cid = sys.argv[1], sys.argv[2], sys.argv[3]
try:
    target = assert_stable_restore_target(
        data_dir,
        allow_production=(allow_flag == "--allow-production"),
        correlation_id=cid,
    )
except RecoveryError as exc:
    print(f"ERROR: {exc} (correlation_id={cid})", file=sys.stderr)
    sys.exit(2)
structured_diag("recovery.restore.begin", correlation_id=cid, data_dir=str(target))
print(target)
PY
)"; then
  exit 2
fi
DATA_DIR="$CANONICAL_DATA_DIR"
echo "restore target accepted: $CANONICAL_DATA_DIR (correlation_id=$CORRELATION_ID)"

# fd 9 is a read-only handle to the selected directory. A child applies the
# advisory flock to the inherited open-file description; the parent keeps fd 9
# open until the script exits, so the lock spans validation, swap, and verification.
exec 9<"$CANONICAL_DATA_DIR"
if ! TARGET_ID="$(python3 - "$CANONICAL_DATA_DIR" "$CORRELATION_ID" <<'PY'
import fcntl
import os
import stat
import sys

path, cid = sys.argv[1], sys.argv[2]
try:
    fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    print(f"ERROR: another restore holds the target lock for {path} (correlation_id={cid})", file=sys.stderr)
    sys.exit(1)
opened = os.fstat(9)
current = os.stat(path, follow_symlinks=False)
if not stat.S_ISDIR(current.st_mode) or (opened.st_dev, opened.st_ino) != (current.st_dev, current.st_ino):
    print(f"ERROR: restore target inode changed before lock acquisition (correlation_id={cid})", file=sys.stderr)
    sys.exit(1)
print(f"{opened.st_dev}:{opened.st_ino}")
PY
)"; then
  exec 9<&-
  exit 1
fi
echo "restore lock acquired (correlation_id=$CORRELATION_ID)"

PINNED_DATA_DIR="/proc/self/fd/9"
DB="$PINNED_DATA_DIR/hestia.db"
if [ "${HESTIA_MEDIA_DIR+x}" = "x" ]; then
  MEDIA_DIR="$REQUESTED_MEDIA_DIR"
else
  MEDIA_DIR="$PINNED_DATA_DIR/media"
fi

MEDIA_DISPLAY="$MEDIA_DIR"
assert_target_stable() {
  python3 - "$CANONICAL_DATA_DIR" "$TARGET_ID" "$CORRELATION_ID" <<'PY'
import os
import stat
import sys

path, expected, cid = sys.argv[1], sys.argv[2], sys.argv[3]
try:
    opened = os.fstat(9)
    current = os.stat(path, follow_symlinks=False)
except OSError as exc:
    print(f"ERROR: restore target became unavailable ({type(exc).__name__}) (correlation_id={cid})", file=sys.stderr)
    sys.exit(1)
actual = f"{opened.st_dev}:{opened.st_ino}"
if not stat.S_ISDIR(current.st_mode) or actual != expected or (current.st_dev, current.st_ino) != (opened.st_dev, opened.st_ino):
    print(f"ERROR: restore target inode/path drift detected (correlation_id={cid})", file=sys.stderr)
    sys.exit(1)
PY
}

assert_media_stable() {
  python3 - "$MEDIA_DISPLAY" "$MEDIA_ID" "$CORRELATION_ID" <<'PY'
import os
import stat
import sys

path, expected, cid = sys.argv[1], sys.argv[2], sys.argv[3]
try:
    opened = os.fstat(6)
    current = os.stat(path)
except OSError as exc:
    print(f"ERROR: recovery media directory became unavailable ({type(exc).__name__}) (correlation_id={cid})", file=sys.stderr)
    sys.exit(1)
actual = f"{opened.st_dev}:{opened.st_ino}"
if (
    not stat.S_ISDIR(current.st_mode)
    or actual != expected
    or (current.st_dev, current.st_ino) != (opened.st_dev, opened.st_ino)
):
    print(f"ERROR: recovery media directory drift detected (correlation_id={cid})", file=sys.stderr)
    sys.exit(1)
PY
}

# A WAL sidecar means the app is running or died mid-write. Stop it first.
if [ -e "$DB-wal" ] && [ "$FORCE_LIVE_WAL" != "--force-live-wal" ]; then
  echo "ERROR: $CANONICAL_DATA_DIR/hestia.db-wal exists — the app looks live. Stop it first, or pass --force-live-wal. (correlation_id=$CORRELATION_ID)" >&2
  exit 1
fi

# Pin the same-filesystem safety directory too; a symlink here could redirect the
# only rollback copy away from the locked data volume.
mkdir -p "$PINNED_DATA_DIR/backups"
if [ -L "$PINNED_DATA_DIR/backups" ]; then
  echo "ERROR: refusing symlinked safety directory $CANONICAL_DATA_DIR/backups (correlation_id=$CORRELATION_ID)" >&2
  exit 1
fi
exec 8<"$PINNED_DATA_DIR/backups"
if ! SAFETY_ID="$(python3 - "$PINNED_DATA_DIR/backups" "$CORRELATION_ID" <<'PY'
import os
import stat
import sys

path, cid = sys.argv[1], sys.argv[2]
opened = os.fstat(8)
current = os.stat(path, follow_symlinks=False)
target = os.fstat(9)
if (
    not stat.S_ISDIR(opened.st_mode)
    or not stat.S_ISDIR(current.st_mode)
    or opened.st_dev != target.st_dev
    or (opened.st_dev, opened.st_ino) != (current.st_dev, current.st_ino)
):
    print(f"ERROR: safety directory changed while being pinned (correlation_id={cid})", file=sys.stderr)
    sys.exit(1)
print(f"{opened.st_dev}:{opened.st_ino}")
PY
)"; then
  exec 8<&-
  exit 1
fi
SAFETY_DIR="/proc/self/fd/8"

assert_safety_dir_stable() {
  python3 - "$PINNED_DATA_DIR/backups" "$SAFETY_ID" "$CORRELATION_ID" <<'PY'
import os
import stat
import sys

path, expected, cid = sys.argv[1], sys.argv[2], sys.argv[3]
try:
    opened = os.fstat(8)
    current = os.stat(path, follow_symlinks=False)
    target = os.fstat(9)
except OSError as exc:
    print(f"ERROR: safety directory became unavailable ({type(exc).__name__}) (correlation_id={cid})", file=sys.stderr)
    sys.exit(1)
actual = f"{opened.st_dev}:{opened.st_ino}"
if (
    not stat.S_ISDIR(current.st_mode)
    or actual != expected
    or opened.st_dev != target.st_dev
    or (current.st_dev, current.st_ino) != (opened.st_dev, opened.st_ino)
):
    print(f"ERROR: safety directory inode/path drift detected (correlation_id={cid})", file=sys.stderr)
    sys.exit(1)
PY
}

remove_candidate_if_owned() {
  [ -n "$TMP" ] || return 0
  python3 - "$CANDIDATE_BASENAME" "$CANDIDATE_INODE_ID" "$CORRELATION_ID" <<'PY'
import os
import stat
import sys

name, expected, cid = sys.argv[1:]
try:
    current = os.stat(name, dir_fd=9, follow_symlinks=False)
except FileNotFoundError:
    sys.exit(0)
actual = f"{current.st_dev}:{current.st_ino}"
if not stat.S_ISREG(current.st_mode) or actual != expected:
    print(
        f"ERROR: candidate cleanup refused pathname drift; preserving evidence "
        f"(correlation_id={cid})",
        file=sys.stderr,
    )
    sys.exit(1)
os.unlink(name, dir_fd=9)
PY
}

candidate_exit_cleanup() {
  local rc=$?
  local cleanup_rc=0
  trap - EXIT
  set +e
  remove_candidate_if_owned || cleanup_rc=$?
  if [ "$rc" -eq 0 ] && [ "$cleanup_rc" -ne 0 ]; then
    rc="$cleanup_rc"
  fi
  exit "$rc"
}

# mktemp creates the candidate with O_EXCL and mode 0600 on the target filesystem.
TMP="$(mktemp "$PINNED_DATA_DIR/.restore-candidate.XXXXXXXX.db")"
chmod 600 "$TMP"
exec 7<>"$TMP"
CANDIDATE_FD_PATH="/proc/self/fd/7"
CANDIDATE_BASENAME="$(basename -- "$TMP")"
CANDIDATE_INODE_ID="$(python3 - <<'PY'
import os

info = os.fstat(7)
print(f"{info.st_dev}:{info.st_ino}")
PY
)"
trap candidate_exit_cleanup EXIT
STAMP="$(date +%Y%m%d-%H%M%S)"

database_fingerprint() {
  python3 - "$1" "$2" "$3" "$CORRELATION_ID" <<'PY'
import sqlite3
import sys

from hestia.recovery import RecoveryError, verified_database_fingerprint

path, expected_identity, expected_sha256, cid = sys.argv[1:]
try:
    result = verified_database_fingerprint(
        path,
        expected_identity=expected_identity or None,
        expected_sha256=expected_sha256 or None,
        correlation_id=cid,
    )
except (OSError, RecoveryError, sqlite3.Error) as exc:
    print(
        f"ERROR: recovery database fingerprint refused ({exc}) "
        f"(correlation_id={cid})",
        file=sys.stderr,
    )
    sys.exit(1)
print(f"{result['identity']}|{result['sha256']}")
PY
}

rollback_failed() {
  local observed_rc=$?
  local rc="${1:-$observed_rc}"
  local reason="${2:-error}"
  local rollback_ok=0
  local marker_phase="aborted-before-swap"
  trap - ERR HUP INT TERM
  set +e
  if [ "$CANDIDATE_INSTALLED" -eq 1 ]; then
    rm -f -- "$DB" "$DB-wal" "$DB-shm"
    marker_phase="post-swap-aborted"
  fi
  if [ "$LIVE_MOVED" -eq 1 ]; then
    if [ -e "$DB" ] && [ "$CANDIDATE_INSTALLED" -eq 0 ]; then
      if database_fingerprint "$DB" "$SAFETY_COPY_ID" "$SAFETY_COPY_SHA256" >/dev/null; then
        rollback_ok=1
      fi
    elif [ -n "$SAFETY" ] && [ -f "$SAFETY" ] && [ ! -e "$DB" ]; then
      if database_fingerprint "$SAFETY" "$SAFETY_COPY_ID" "$SAFETY_COPY_SHA256" >/dev/null; then
        if ln -- "$SAFETY" "$DB"; then
          if database_fingerprint "$DB" "$SAFETY_COPY_ID" "$SAFETY_COPY_SHA256" >/dev/null; then
            rollback_ok=1
            echo "restore failed after live swap; previous database rolled back from $SAFETY_DISPLAY (correlation_id=$CORRELATION_ID)" >&2
          else
            rm -f -- "$DB"
          fi
        fi
      fi
    fi
    if [ "$rollback_ok" -eq 1 ]; then
      marker_phase="rolled-back"
    else
      marker_phase="rollback-failed"
      echo "CRITICAL: automatic restore rollback failed; inspect $SAFETY_DISPLAY and $MARKER_DISPLAY (correlation_id=$CORRELATION_ID)" >&2
    fi
  fi
  if [ -n "$MARKER" ] && [ -f "$MARKER" ]; then
    printf '%s\n' "phase=$marker_phase" "exit_code=$rc" "reason=$reason" >> "$MARKER"
  fi
  exit "$rc"
}
trap rollback_failed ERR
trap 'rollback_failed 129 signal-hup' HUP
trap 'rollback_failed 130 signal-int' INT
trap 'rollback_failed 143 signal-term' TERM

# Disk preflight: prefer gzip's reported uncompressed size (3× compressed can under-estimate).
NEED="$(python3 - "$SRC" "$DB" <<'PY'
import struct
import sys
from pathlib import Path

src = Path(sys.argv[1])
db = Path(sys.argv[2])
raw = src.stat().st_size
need = raw * 3 + 1_048_576
if src.suffix == ".gz" or str(src).endswith(".db.gz"):
    # gzip footer holds ISIZE (uncompressed mod 2^32) — good enough for preflight.
    try:
        with open(src, "rb") as fh:
            fh.seek(-4, 2)
            isize = struct.unpack("<I", fh.read(4))[0]
        if isize > 0:
            need = max(need, isize + raw + 1_048_576)
    except OSError:
        pass
if db.is_file():
    need += db.stat().st_size
print(need)
PY
)"
python3 - "$DATA_DIR" "$NEED" "$CORRELATION_ID" <<'PY'
import sys
from hestia.recovery import RecoveryError, assert_sufficient_disk

data_dir, need, cid = sys.argv[1], int(sys.argv[2]), sys.argv[3]
try:
    free = assert_sufficient_disk(data_dir, need, correlation_id=cid)
except RecoveryError as exc:
    print(f"ERROR: {exc} (correlation_id={cid})", file=sys.stderr)
    sys.exit(1)
print(f"disk preflight ok: free={free} need={need} (correlation_id={cid})")
PY

case "$SRC" in
  *.gz)
    if ! gunzip -c "$SRC" >&7 2>/dev/null; then
      echo "ERROR: failed to decompress backup (corrupt gzip?) — live database untouched (correlation_id=$CORRELATION_ID)" >&2
      exit 1
    fi
    ;;
  *)
    cp "$SRC" "$CANDIDATE_FD_PATH"
    ;;
esac

# The candidate was pinned before unpacking; every validator reads that exact fd.
chmod 600 "$CANDIDATE_FD_PATH"
CANDIDATE_ID="$(python3 -m hestia.recovery candidate-pin "$CANDIDATE_FD_PATH")"

# Integrity + Hestia schema gate BEFORE any live rename. Empty files, bare SQLite
# files that pass PRAGMA integrity_check, and unsupported schema versions all refuse here.
if ! python3 - "$CANDIDATE_FD_PATH" "$CORRELATION_ID" <<'PY'
import sqlite3
import sys
from hestia.recovery import RecoveryError, assert_restorable_backup

path, cid = sys.argv[1], sys.argv[2]
try:
    version = assert_restorable_backup(path, correlation_id=cid)
except (OSError, RecoveryError, sqlite3.Error) as exc:
    print(f"integrity_check / schema gate: refused ({exc})")
    sys.exit(1)
print(f"integrity_check: ok schema={version}")
PY
then
  echo "ERROR: backup failed integrity/schema gate — live database untouched (correlation_id=$CORRELATION_ID)" >&2
  exit 1
fi

# Only require and pin media after the unpacked DB has passed its own corruption
# and schema gates. This preserves precise early failures for malformed artifacts
# while still pinning media before any recovery-set verification or live swap.
[ -d "$MEDIA_DIR" ] || {
  echo "ERROR: recovery media directory missing: $MEDIA_DISPLAY (correlation_id=$CORRELATION_ID)" >&2
  exit 1
}
exec 6<"$MEDIA_DIR"
if ! MEDIA_ID="$(python3 - "$MEDIA_DIR" "$CORRELATION_ID" <<'PY'
import os
import stat
import sys

path, cid = sys.argv[1], sys.argv[2]
opened = os.fstat(6)
current = os.stat(path)
if (
    not stat.S_ISDIR(opened.st_mode)
    or not stat.S_ISDIR(current.st_mode)
    or (opened.st_dev, opened.st_ino) != (current.st_dev, current.st_ino)
):
    print(
        f"ERROR: recovery media directory changed while being pinned (correlation_id={cid})",
        file=sys.stderr,
    )
    sys.exit(1)
print(f"{opened.st_dev}:{opened.st_ino}")
PY
)"; then
  exec 6<&-
  exit 1
fi
MEDIA_DIR="/proc/self/fd/6"

# Mandatory recovery-set gate. The manifest structure, DB artifact hash, exact
# DB media-reference set, and every referenced media byte must agree before the
# live database is moved aside.
if ! python3 -m hestia.recovery manifest-verify "$SRC" "$MANIFEST" \
    --media-dir "$MEDIA_DIR" \
    --unpacked-db "$CANDIDATE_FD_PATH" \
    --correlation-id "$CORRELATION_ID"; then
  echo "ERROR: recovery manifest verification refused — live database untouched (correlation_id=$CORRELATION_ID)" >&2
  exit 1
fi
echo "recovery manifest OK (correlation_id=$CORRELATION_ID)"
assert_media_stable

# A unique O_EXCL marker records only this operation; stale markers from earlier
# attempts remain available for operator inspection and cannot be overwritten.
MARKER="$(mktemp "$PINNED_DATA_DIR/.restore-in-progress.XXXXXXXX")"
chmod 600 "$MARKER"
MARKER_DISPLAY="$CANONICAL_DATA_DIR/$(basename -- "$MARKER")"
printf '%s\n' \
  "correlation_id=$CORRELATION_ID" \
  "stamp=$STAMP" \
  "src_basename=$(basename -- "$SRC")" \
  "started=$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
  "phase=pre-swap" > "$MARKER"

# Recheck liveness after potentially long media hashing. The app must remain
# stopped for the checkpoint/safety-link/swap sequence.
if [ -e "$DB-wal" ] && [ "$FORCE_LIVE_WAL" != "--force-live-wal" ]; then
  echo "ERROR: app activity resumed during restore validation; refusing swap (correlation_id=$CORRELATION_ID)" >&2
  false
fi

if [ -f "$DB" ]; then
  assert_safety_dir_stable
  python3 -c "import sqlite3, sys
conn = sqlite3.connect(sys.argv[1])
conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')
conn.close()" "$DB"
  python3 - "$DB" "$SAFETY_DIR" "$CORRELATION_ID" <<'PY'
import sys
from pathlib import Path
from hestia.recovery import same_filesystem

db, safety, cid = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
if not same_filesystem(db, safety):
    print(
        f"ERROR: safety dir is on a different filesystem than the live DB "
        f"(correlation_id={cid})",
        file=sys.stderr,
    )
    sys.exit(1)
print(f"safety copy filesystem ok (correlation_id={cid})")
PY
fi

# Exact swap-boundary gate: canonical target inode, candidate name/inode, manifest
# hash, SQLite integrity, and supported schema must all still match.
assert_target_stable
assert_media_stable
assert_safety_dir_stable
python3 -m hestia.recovery candidate-verify "$TMP" "$MANIFEST" \
  --identity "$CANDIDATE_ID" \
  --correlation-id "$CORRELATION_ID"
echo "restore candidate boundary verification OK (correlation_id=$CORRELATION_ID)"

if [ -f "$DB" ]; then
  SAFETY_TOKEN="$(python3 -c 'import secrets; print(secrets.token_hex(8))')"
  SAFETY_BASENAME="pre-restore-$STAMP-$SAFETY_TOKEN.db"
  SAFETY="$SAFETY_DIR/$SAFETY_BASENAME"
  SAFETY_DISPLAY="$CANONICAL_DATA_DIR/backups/$SAFETY_BASENAME"
  # Hard-link then unlink is same-filesystem and non-overwriting: ln fails if a
  # collision exists, while a crash between the steps leaves the live DB intact.
  assert_safety_dir_stable
  ln -- "$DB" "$SAFETY"
  if ! SAFETY_FINGERPRINT="$(database_fingerprint "$SAFETY" "" "")"; then
    echo "ERROR: pre-restore safety copy failed fingerprint validation (correlation_id=$CORRELATION_ID)" >&2
    false
  fi
  SAFETY_COPY_ID="${SAFETY_FINGERPRINT%%|*}"
  SAFETY_COPY_SHA256="${SAFETY_FINGERPRINT#*|}"
  if [ -z "$SAFETY_COPY_ID" ] || [ -z "$SAFETY_COPY_SHA256" ] || [ "$SAFETY_COPY_ID" = "$SAFETY_FINGERPRINT" ]; then
    echo "ERROR: pre-restore safety fingerprint was incomplete (correlation_id=$CORRELATION_ID)" >&2
    false
  fi
  LIVE_MOVED=1
  rm -- "$DB"
  rm -f -- "$DB-wal" "$DB-shm"
  printf '%s\n' \
    "correlation_id=$CORRELATION_ID" \
    "stamp=$STAMP" \
    "src_basename=$(basename -- "$SRC")" \
    "started=$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
    "phase=live-removed" \
    "pre_restore=$SAFETY_DISPLAY" > "$MARKER"
fi

# Install the exact fd-7 inode with a non-overwriting hard link. The helper
# checks the descriptor identity immediately before linking, proves the installed
# directory entry is that inode, and then validates SQLite through the stable
# installed name before removing this run's randomized candidate name. If the
# candidate was unlinked after its boundary check, linking fails and rollback wins.
CANDIDATE_INSTALLED=1
python3 - "$(basename -- "$TMP")" "$CANDIDATE_ID" "$MANIFEST" "$CORRELATION_ID" <<'PY'
import os
import sqlite3
import stat
import sys

from hestia.recovery import (
    RecoveryError,
    regular_file_identity,
    verify_unpacked_restore_candidate,
)

candidate_name, identity, manifest, cid = sys.argv[1:]
try:
    if regular_file_identity("/proc/self/fd/7") != identity:
        raise RecoveryError("restore_candidate.identity_changed")
    os.link(
        "/proc/self/fd/7",
        "hestia.db",
        dst_dir_fd=9,
        follow_symlinks=True,
    )
    pinned = os.fstat(7)
    installed = os.stat("hestia.db", dir_fd=9, follow_symlinks=False)
    if (
        not stat.S_ISREG(installed.st_mode)
        or (pinned.st_dev, pinned.st_ino) != (installed.st_dev, installed.st_ino)
    ):
        os.unlink("hestia.db", dir_fd=9)
        raise RecoveryError("restore_candidate.install_identity_mismatch")
    verify_unpacked_restore_candidate(
        "/proc/self/fd/9/hestia.db",
        manifest,
        pinned_identity=identity,
        correlation_id=cid,
    )
    named = os.stat(candidate_name, dir_fd=9, follow_symlinks=False)
    if (
        not stat.S_ISREG(named.st_mode)
        or (pinned.st_dev, pinned.st_ino) != (named.st_dev, named.st_ino)
    ):
        raise RecoveryError("restore_candidate.path_drift_after_boundary")
    os.unlink(candidate_name, dir_fd=9)
except (OSError, RecoveryError, sqlite3.Error) as exc:
    print(
        f"ERROR: exact restore candidate install refused ({exc}) "
        f"(correlation_id={cid})",
        file=sys.stderr,
    )
    sys.exit(1)
PY
TMP=""

# Post-swap verification is fatal. DB identity/integrity/schema and the complete
# manifest-bound media set must still match before the restore can report success.
# Any failure invokes the ERR trap and relinks the pre-restore safety inode.
python3 -m hestia.recovery candidate-verify "$DB" "$MANIFEST" \
  --identity "$CANDIDATE_ID" \
  --correlation-id "$CORRELATION_ID"
python3 -m hestia.recovery manifest-verify "$SRC" "$MANIFEST" \
  --media-dir "$MEDIA_DIR" \
  --unpacked-db "$DB" \
  --correlation-id "$CORRELATION_ID"
assert_target_stable
assert_media_stable
assert_safety_dir_stable
RESTORE_SUMMARY="$(python3 - "$DB" "$CORRELATION_ID" <<'PY'
import sqlite3
import sys

conn = sqlite3.connect(sys.argv[1])
try:
    version = conn.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0]
    tenants = conn.execute("SELECT COUNT(*) FROM tenants").fetchone()[0]
finally:
    conn.close()
print(f"restored schema at migration {version}, tenants: {tenants} (correlation_id={sys.argv[2]})")
PY
)"
echo "$RESTORE_SUMMARY"

# Final verification is the commit boundary. Disable rollback before marker
# deletion so a late signal cannot undo a verified restore without recording it.
# If deletion itself is interrupted, the stale marker remains forensic evidence.
trap - ERR HUP INT TERM
rm -f -- "$MARKER"
trap - EXIT
if [ -n "$SAFETY_DISPLAY" ]; then
  echo "restored $SRC -> $CANONICAL_DATA_DIR/hestia.db (previous database kept at $SAFETY_DISPLAY) correlation_id=$CORRELATION_ID"
else
  echo "restored $SRC -> $CANONICAL_DATA_DIR/hestia.db (no previous database) correlation_id=$CORRELATION_ID"
fi
