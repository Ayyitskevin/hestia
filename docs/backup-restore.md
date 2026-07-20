# Backups & restore

Hestia's state is one SQLite file (`hestia.db`) plus the media directory, both on
the `hestia-data` volume. Backups are automatic; restores require a compressed DB,
its recovery-manifest sidecar, and the referenced media bytes. Production-path
refusal, integrity checks, and DB↔media verification all run before the live DB moves.

## How backups run

- The `backup` service in `docker-compose.yml` runs `scripts/backup.sh` once at
  start and then daily. It uses SQLite's online-backup API via python3 — safe
  against the live WAL database, no CLI dependency, no app downtime.
- Backups land on the shared volume at `/data/backups/hestia-<stamp>.db.gz`,
  with a mandatory `.db.gz.manifest.json` sidecar. The newest
  `HESTIA_BACKUP_KEEP` artifact+sidecar pairs are kept (default 14).
- One backup holds an exclusive lock on the output directory through snapshot,
  publication, orphan cleanup, and rotation; a concurrent backup refuses rather
  than racing. It publishes the artifact first and the manifest last, so the
  sidecar is the commit marker for a usable recovery set. An interrupted orphan
  artifact is retained as evidence, but restore refuses it without its manifest.
  The configured output pathname must continue to name the locked directory at
  publication and completion; rename/replacement drift fails the run.
- The manifest binds the compressed DB checksum to the exact original/thumbnail
  files referenced by that DB snapshot. Declared counts, byte totals, paths,
  checksums, and schema version are validated. A missing media mount, changed file,
  missing DB reference, or inventory above the bounded limit refuses publication.
- **Evidence boundary:** the manifest records one DB snapshot and the referenced
  local-media bytes observed while it was built. It does not copy media, freeze all
  application writes, or make the later off-site copy atomic. Destination versioning
  and verification remain required.
- **Failure is loud**: a failed backup (missing DB/media, bad data dir, unsupported
  schema, or incomplete inventory) crash-loops the
  container. If `docker compose ps` shows `backup` restarting, investigate — do
  not ignore it.
- Recovery-manifest generation currently supports `HESTIA_STORAGE_BACKEND=local`.
  It refuses S3/R2 rather than pretending a local scan proves provider-held objects;
  provider-native versioned snapshot evidence remains required before S3 recovery
  can be called complete.
- Host path to the artifacts:
  `docker volume inspect <project>_hestia-data` → `Mountpoint`, then `backups/`.

## Manual backup right now

```sh
docker compose exec hestia bash /app/scripts/backup.sh
```

Bare-metal (systemd/deploy.sh installs): `HESTIA_DATA_DIR=/srv/hestia/data bash scripts/backup.sh`.

## Read-only migration-state audit

The migration audit diagnoses the known 0065 history split and source/ledger drift. It
never applies, records, or repairs a migration.

Use only an **isolated, sidecar-free snapshot** produced by SQLite's online Backup API
or restored from a Hestia backup artifact. Do not point it at the live app path and do
not copy only `hestia.db` from a WAL database: committed state may still live in
`-wal`. SQLite documents the WAL copy boundary in its
[WAL guide](https://www.sqlite.org/wal.html#the_wal_file); Hestia's `backup.sh` already
uses the [Online Backup API](https://sqlite.org/backup.html).

For a compressed Hestia backup, create a private scratch copy and audit it from the
release candidate:

```sh
umask 077
AUDIT_DIR="$(mktemp -d "${TMPDIR:-/tmp}/hestia-audit.XXXXXX")"
trap 'rm -rf -- "$AUDIT_DIR"' EXIT HUP INT TERM
AUDIT_DB="$AUDIT_DIR/hestia.db"
gzip -dc /data/backups/hestia-<stamp>.db.gz > "$AUDIT_DB"
chmod 600 "$AUDIT_DB"
python -m hestia.migration_audit "$AUDIT_DB"
python -m hestia.migration_audit "$AUDIT_DB" --json
```

The unpredictable private directory prevents a pre-existing file or symlink from
capturing production bytes. The trap removes this task-owned scratch copy when the shell
exits; preserve a copy only under an explicit incident-artifact retention decision.

| Exit | Meaning |
|---:|---|
| 0 | Exact current source, ledger, and 0065 schema evidence observed |
| 1 | Recognized historical/pre-0065 or pending state needs a human decision |
| 2 | Partial DDL, schema/ledger drift, unknown/gapped migrations, or source checksum drift |
| 3 | Unsafe/missing input, journal sidecar, malformed manifest, unreadable/non-Hestia DB, or audit-time change |

The command refuses any `-wal`, `-shm`, or `-journal` sidecar, opens the snapshot
with SQLite `mode=ro&immutable=1`, holds one read transaction, and verifies its SHA-256,
size, mtime, inode, and sidecar state before and after inspection. Exit 0 is evidence,
not proof of the SQL bytes historically applied: today's ledger stores no checksum, so
`database_applied_sha256` is deliberately `null`. Do not wire this command into
`/readyz` or use it to authorize schema normalization until D4 in
[`HUMAN-DECISIONS.md`](HUMAN-DECISIONS.md) is approved.


## Off-site copies (DB **and** media)

One machine is zero backups — and for a photography product the media directory (the
client galleries) is the irreplaceable half. The daily `backup` service snapshots the
**database** to `backups/`; the **media** blobs are not in those artifacts, so an
off-site copy must carry both.

`scripts/offsite-sync.sh` pushes `backups/` (DB artifacts and their manifest
sidecars) *and*, for local storage, the media directory to an rclone remote:

```sh
# one-time: configure the remote (S3, B2, R2, Drive, SFTP…)
rclone config

# then cron it a few minutes after the daily backup:
HESTIA_OFFSITE_REMOTE="s3:my-bucket/hestia" bash scripts/offsite-sync.sh
```

`rclone copy` is non-deleting: it preserves destination-only objects, but a changed
object at the same path can replace prior remote bytes. D5 therefore requires
destination-side versioning, object lock, or equivalent same-path retention in addition
to remote verification and a freshness receipt. With **S3/R2 storage**, media already
lives off-box, but `backup.sh` currently refuses to produce a recovery manifest for
that backend because it cannot prove provider object versions. Current preflight accepts
a remote or `HESTIA_MEDIA_DURABILITY_ACK`, but that configuration acknowledgment is
not D5 launch evidence. Losing every gallery to a dead disk is not a footnote.

## Production-path refusal (do not skip)

`scripts/restore.sh` and `python -m hestia.recovery check-target` refuse to write into
paths that look like a live production data directory:

- `./data` / `data` relative to the current working directory
- `/data`, `/srv/hestia/data`, `/var/lib/hestia/data`
- whatever `HESTIA_PRODUCTION_DATA_DIR` names, if set

A deliberate live restore requires **both** a conscious operator action and one of:

```sh
# flag form (preferred — visible in shell history)
HESTIA_DATA_DIR=/srv/hestia/data bash scripts/restore.sh /path/to/hestia-….db.gz --allow-production

# or env form (for automation that already gates on a change ticket)
HESTIA_ALLOW_PRODUCTION_RESTORE=1 HESTIA_DATA_DIR=/srv/hestia/data \
  bash scripts/restore.sh /path/to/hestia-….db.gz
```

Scratch and staging restores never need the override. The automated drill
(`scripts/restore-drill.sh`) proves the refusal path on every CI run.

## Restore procedure (live or staging)

1. Stop the app (leave caddy up; it will 502 briefly):
   ```sh
   docker compose stop hestia
   ```
2. Retrieve the DB artifact, its exact `.manifest.json` sidecar, and the protected
   media objects. Confirm their remote object/version identities.
3. Restore media into the target media directory **before** running `restore.sh`.
   The script will not swap the DB until every DB-referenced media byte matches the
   manifest. Keep the application and every other media writer stopped throughout:
   the script pins the media directory and re-hashes the complete manifest-bound set
   after installation, but it cannot atomically lock an arbitrary media filesystem.
4. Restore:
   ```sh
   docker compose run --rm --no-deps --entrypoint bash backup \
     /app/scripts/restore.sh /data/backups/hestia-<stamp>.db.gz --allow-production
   ```
   Safety rails, in order:
   - production-path refusal (see above); the data directory must already exist and
     its final component cannot be a symlink
   - resolves and pins the canonical target directory by file descriptor, takes an
     exclusive restore lock, and refuses inode/path drift or a concurrent restore
   - refuses while the app looks live (`hestia.db-wal` present), checking both before
     and after manifest hashing, unless the explicit `--force-live-wal` override;
     ambiguous `--force` is rejected
   - missing / unreadable backup → exit non-zero, **live DB untouched**
   - missing, malformed, count-inconsistent, or checksum-invalid manifest → exit
     non-zero, **live DB untouched**
   - corrupt gzip → exit non-zero, **live DB untouched**
   - empty backup / bare SQLite that passes `PRAGMA integrity_check` but is not Hestia
     (no `schema_migrations`) → refused **before** any live entry changes
   - the complete migration ledger must be a recognized contiguous prefix with the
     exact shipped migration names; unknown rows, gaps, name drift, and future
     versions are refused **before** any live entry changes
     (`assert_restorable_backup` / `python -m hestia.recovery gate-backup`)
   - the unpacked DB's exact original/thumbnail reference set must equal the manifest;
     target media files must match every declared size and SHA-256
   - after the candidate inode is pinned, every early refusal removes only this
     run's inode-matched temporary candidate;
     a replaced pathname is preserved as forensic evidence instead of being deleted
   - disk preflight: refuses when free space cannot hold the unpacked backup + safety copy
   - unpacks into an O_EXCL, mode-0600, randomized same-filesystem candidate; pins its
     identity and rechecks identity, manifest hash, integrity, and schema immediately
     at the swap boundary; the exact pinned inode is hard-linked into place or the
     operation aborts and rolls back if its pathname was replaced
   - pre-restore safety copies always live under `$HESTIA_DATA_DIR/backups/` (same FS
     as the live DB), use collision-proof names, and are created with a non-overwriting
     hard link even when `HESTIA_BACKUP_DIR` points at an off-box archive tree; the
     safety directory is descriptor-pinned and identity-checked at each boundary.
     The safety DB's identity, checksum, integrity, and schema are fingerprinted
     before swap and must still match before and after an automatic relink
   - after initial DB/media validation, writes a unique
     `.restore-in-progress.<random>` marker before any live entry changes; final
     boundary gates still run afterward. Final verification is the commit boundary:
     rollback traps are disabled before a successful run removes only its own marker,
     so a late signal cannot undo a verified restore without a marker. If marker
     deletion is interrupted, the stale marker remains forensic evidence. Marker
     content stores the artifact basename only (no client path leakage)
   - post-swap DB identity/hash/integrity/schema and full artifact/manifest/media
     verification are fatal; a failure removes the candidate and relinks the
     pre-restore DB only when that safety fingerprint still verifies. Invalid
     rollback evidence records `phase=rollback-failed` and is never reported as
     a successful rollback
   - `HUP`, `INT`, and `TERM` after swap use that same rollback path and record
     the reason in the marker. `SIGKILL` and power loss are uncatchable: do not start
     Hestia after either event until an operator has reconciled any
     `.restore-in-progress.*` marker, `hestia.db`, and `pre-restore-*.db`
   - every run prints a `correlation_id=` you can grep in logs
5. Verify before opening the door:
   ```sh
   python -m hestia.recovery verify /data/hestia.db \
     --media-dir /data/media \
     --backup /data/backups/hestia-<stamp>.db.gz \
     --require-media \
     --json-out /tmp/hestia-verify.json
   ```
   Success looks like: `integrity_check=ok`, `ok=true`, empty `missing_blobs`, a
   `representative_gallery` with `first_blob_present=true`, and printed
   `elapsed_ms` / `artifact_age_s` fields labelled with their measurement kind.
6. Start and smoke:
   ```sh
   docker compose start hestia
   curl -sf "https://$HESTIA_DOMAIN/healthz"
   curl -sf "https://$HESTIA_DOMAIN/readyz"
   ```
7. Log in, open one known gallery, confirm bytes and client access.

Bare-metal: use the same `restore.sh` with `HESTIA_DATA_DIR` pointing at the data dir
(and the production override only when that path is live). Run it as the Hestia service
account, or explicitly restore the expected owner/group before restart: the installed
mode-0600 DB is owned by the restore caller.

## Automated scratch drill

CI exercises backup → media copy → restore → verify against disposable state on every
change:

```sh
bash scripts/restore-drill.sh
# optional: keep the verification JSON
HESTIA_DRILL_REPORT=/tmp/drill-report.json bash scripts/restore-drill.sh
```

The drill:

1. Seeds a migrated source DB **with a published gallery and real JPEG media**.
2. Takes an online backup and copies the compressed artifact plus mandatory manifest.
3. Proves `HESTIA_DATA_DIR=./data` is **refused** without an override.
4. Restores over different scratch state and keeps a pre-restore safety copy.
5. Runs `python -m hestia.recovery verify` (SQLite integrity, schema support, tenant
   ownership, DB↔media consistency, representative gallery blob presence).
6. Prints `restore drill OK` with `synthetic_elapsed_ms`, `artifact_age_s`,
   `generation_manifest=ok`, and `correlation_id`.

It deliberately ignores your configured `HESTIA_DATA_DIR` and cannot touch live data.
This synthetic proof catches script and schema compatibility regressions. It does not
replace the quarterly drill below, which must use a real off-site artifact.

### Failure modes the tooling must fail loud on

| Scenario | Expected behavior |
|----------|-------------------|
| Missing backup file | exit ≠ 0; target DB unchanged |
| Missing/malformed/count-inconsistent manifest | exit ≠ 0; target DB unchanged |
| Missing local media root with DB image references | backup refuses; no final artifact published |
| Media inventory exceeds its bound | backup refuses; never emits a partial manifest |
| Concurrent backup | second operation refuses; the first recovery set remains paired |
| Configured backup directory renamed/replaced | backup refuses before publication or success; no false path claim |
| Empty `.db` / empty `.db.gz` | exit ≠ 0; target DB unchanged (never install 0-byte) |
| Corrupt gzip | exit ≠ 0; target DB unchanged |
| Gzip of non-SQLite garbage | integrity/schema gate fails; target DB unchanged |
| Non-Hestia SQLite (integrity ok, no ledger) | schema gate refuses; target DB unchanged |
| Unknown/gapped/name-drifted/future migration ledger | restore + verify refuse; target DB unchanged |
| Partial media (DB row, missing blob) | `verify` → `ok=false`, `missing_blobs` listed |
| Size mismatch (truncated blob) | `verify` → `ok=false`, `size_mismatches` listed |
| Checksum mismatch vs source inventory | `verify --expected-checksums` → `checksum_mismatches` |
| Interrupted restore (`.restore-in-progress.*`) | marker is retained per attempt; operator inspects before cleanup |
| Concurrent restore | second operation refuses on the target-directory lock |
| Candidate changes after manifest validation | swap-boundary identity/hash gate refuses; live DB unchanged |
| Candidate path renamed/replaced after its boundary gate | restore rolls back and preserves mismatched path evidence |
| Manifest-bound media changes during restore | final full-set verification fails and the previous DB is relinked |
| `HUP` / `INT` / `TERM` after swap, before the final commit boundary | fingerprint-valid previous DB is relinked; marker records the signal reason |
| Signal after the final commit boundary | verified restored DB remains installed; marker deletion may be incomplete, so reconcile any retained marker |
| Safety DB changed before rollback | no false success; marker records `rollback-failed` for operator recovery |
| `SIGKILL` / power loss | no automatic guarantee; operator reconciles marker, live DB, and safety copy before restart |
| Fatal post-swap verification | valid safety DB is relinked; otherwise rollback fails loud; exit ≠ 0 |
| Insufficient disk (preflight) | exit ≠ 0 before any live rename |
| Accidental `./data` / `/data` target | refused without `--allow-production` |

Pytest covers these under `tests/test_disaster_recovery.py` and side-effect
idempotency under `tests/test_dr_idempotency.py`.

## Post-restore verification (operators)

```sh
# Full report (JSON to stdout + optional file)
python -m hestia.recovery verify "$HESTIA_DATA_DIR/hestia.db" \
  --media-dir "$HESTIA_DATA_DIR/media" \
  --backup /path/to/hestia-<stamp>.db.gz \
  --require-media \
  --json-out ./verify-report.json

# Consistency only
python -m hestia.recovery consistency "$HESTIA_DATA_DIR/hestia.db" "$HESTIA_DATA_DIR/media"

# Path safety only
python -m hestia.recovery check-target "$HESTIA_DATA_DIR"
```

### Interpreting diagnostics

Structured lines use logger `hestia.recovery` with fields:

- `action` — e.g. `recovery.restore.begin`, `recovery.verify.complete`,
  `recovery.restore.refused_production`, `recovery.disk.insufficient`
- `correlation_id` / `request_id` — 12-hex id tying shell + Python steps (also printed
  by `restore.sh` / the drill)
- counts: `tenant_count`, `gallery_count`, `image_count`, `elapsed_ms`, `rpo_seconds`
- **never** client tokens, passwords, secrets, or email bodies

### RPO / RTO fields (do not confuse CI timings with incident recovery)

| Field | Meaning |
|-------|---------|
| `rpo_seconds` / drill `artifact_age_s` | Age of the **local backup file** at verification time (wall clock − mtime). Useful as an artifact freshness signal, not a guarantee of off-site RPO. |
| `elapsed_ms` / drill `synthetic_elapsed_ms` | Wall-clock duration of **this process only** (verify or scratch drill). |
| `measurement_kind` | `operator_verify` for real ops; `synthetic_scratch_drill` for CI/`restore-drill.sh`. |
| `timing_disclaimer` | Always present in the JSON report — synthetic numbers are **not** production RTO/RPO. |

**CI / `restore-drill.sh` timings are synthetic.** A green drill with
`synthetic_elapsed_ms≈500` proves the scripts and schema path work; it does **not**
mean a real outage recovers in half a second. Real incident RTO includes operator
decision time, stopping the app, pulling off-site media, DNS/TLS, and client checks.

Honest **planning** targets for a single-node SQLite deploy (tune with quarterly
drill evidence on real artifact sizes):

- **RPO**: ≤ 24 h when daily backup + verified off-site sync are green (bounded by backup cadence + last successful off-site receipt).
- **RTO**: tens of minutes for DB restore + verify on a staging box; add media transfer time for large local galleries.

## Rollback after a failed deploy

App/image rollback (code only — data already migrated forward may not reverse):

```sh
# 1. Note the running image / compose digest before changing anything
docker compose images
# 2. Redeploy the previous known-good commit/image
git -C /path/to/deploy fetch && git -C /path/to/deploy checkout <good-sha>
docker compose up -d --build
# 3. Confirm
bash scripts/hosted-preflight.sh --url "https://$HESTIA_DOMAIN"
curl -sf "https://$HESTIA_DOMAIN/readyz"
```

Data rollback (when a bad migration or bad write corrupted state):

```sh
docker compose stop hestia
# Use a known-good artifact + matching manifest + already-restored media.
bash scripts/restore.sh /data/backups/hestia-<good>.db.gz --allow-production
python -m hestia.recovery verify /data/hestia.db --media-dir /data/media --require-media
docker compose start hestia
```

`pre-restore-*.db` remains valuable DB-only forensic/safety evidence, but it has no
media sidecar and is not accepted by the default restore path. Do not present it as a
complete recovery set. Reusing it requires separately reconstructing and independently
reviewing matching media evidence.

Forward-only migrations never rewrite history: if the bad release applied a new
`NNNN_*.sql`, rolling the image back without a data restore leaves the ledger ahead of
the code. Prefer **restore-to-known-good backup** over hand-editing `schema_migrations`.

## Escalation

| Severity | Trigger | Action |
|----------|---------|--------|
| Page | `backup` container crash-looping; off-site sync stale > 48 h; `/readyz` red | Page on-call; restore from last good off-site artifact onto **staging** first |
| High | `verify` reports `missing_blobs` after restore; media/DB mismatch | Stop serving galleries if needed; pull media from off-site; do not invent blobs |
| High | migration audit exit 2–3 on a candidate release | Hold deploy; see D4 in `HUMAN-DECISIONS.md` |
| Medium | climbing failed jobs / dead-letter | Requeue only after root-cause fix (`/admin/system`); handlers are at-least-once |
| Info | restore drill or CI red | Fix before merge — do not ship a broken recovery path |

## Quarterly drill checklist

- [ ] Select and download a real versioned DB artifact from the approved **remote**
      destination together with its exact manifest sidecar; record both remote
      object/version identities. A live-volume or local `/data/backups` file is not
      the quarterly D5 source.
- [ ] Restore that downloaded artifact on a scratch `HESTIA_DATA_DIR` (or staging) —
      never make production your first restore under pressure.
- [ ] Recover required media from the same remote protection set and verify one known
      gallery's bytes/rendering, not only its database rows
      (`python -m hestia.recovery verify … --require-media`).
- [ ] Confirm `healthz` / `readyz` green, `integrity_check` is `ok`, and the known
      client/gallery is present.
- [ ] Run `python -m hestia.migration_audit` against the restored scratch DB.
- [ ] Record observed `rpo_seconds` and wall-clock RTO in the incident/ops log.
- [ ] Review any `pre-restore-*.db` safety copies under the owner-approved retention
      policy; do not delete recovery evidence automatically.
