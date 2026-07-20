"""Disaster-recovery verification: post-restore integrity, media consistency, safety rails.

Pure helpers that shell drills and pytest can drive against scratch trees. Nothing here
touches a live production volume unless an operator deliberately points paths at one —
and even then :func:`assert_safe_restore_target` refuses known production locations
without an explicit override flag.

Diagnostics are privacy-safe: no client tokens, no email bodies, no secrets — only
counts, checksums, statuses, timings, and correlation identifiers.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import stat
import sys
import time
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

from .obs import new_request_id

log = logging.getLogger("hestia.recovery")

# Absolute paths that always look like live production data directories.
_PRODUCTION_ABS_MARKERS = (
    Path("/data"),
    Path("/srv/hestia/data"),
    Path("/var/lib/hestia/data"),
)

MANIFEST_FORMAT_VERSION = 1
MANIFEST_FILENAME_SUFFIX = ".manifest.json"
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_GENERATION_RE = re.compile(r"[0-9a-f]{64}")


def _cwd_default_data_paths() -> tuple[Path, ...]:
    """Resolve the repo-default ``./data`` against the *current* working directory.

    Evaluated at call time so import order / chdir cannot pin a stale absolute path.
    """
    out: list[Path] = []
    for rel in ("./data", "data"):
        try:
            out.append(Path(rel).resolve())
        except OSError:
            continue
    return tuple(out)


class RecoveryError(RuntimeError):
    """A restore or verification step refused to proceed or found fatal damage."""


@dataclass
class MediaBlob:
    """One on-disk media object relative to the media root."""

    relative_path: str
    size_bytes: int
    sha256: str


@dataclass
class DbMediaRef:
    """One images-row storage key (and optional thumb) the DB expects on disk."""

    image_id: int
    tenant_id: str
    gallery_id: int
    storage_key: str
    thumb_key: str | None
    bytes: int | None


@dataclass
class ConsistencyReport:
    """DB ↔ media consistency after a restore or sync."""

    image_rows: int = 0
    media_files: int = 0
    missing_blobs: list[str] = field(default_factory=list)
    missing_thumbs: list[str] = field(default_factory=list)
    orphan_blobs: list[str] = field(default_factory=list)
    size_mismatches: list[dict[str, Any]] = field(default_factory=list)
    checksum_mismatches: list[dict[str, Any]] = field(default_factory=list)
    query_errors: list[str] = field(default_factory=list)
    tenant_ids: list[str] = field(default_factory=list)
    gallery_count: int = 0
    published_gallery_count: int = 0

    @property
    def ok(self) -> bool:
        return (
            not self.missing_blobs
            and not self.size_mismatches
            and not self.checksum_mismatches
            and not self.query_errors
        )

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["ok"] = self.ok
        return d


@dataclass
class RestoreVerification:
    """Full post-restore verification payload (structured, privacy-safe)."""

    correlation_id: str
    db_path: str
    media_dir: str | None
    integrity_check: str
    schema_version: str | None
    tenant_count: int
    tenant_ids: list[str]
    gallery_count: int
    published_gallery_count: int
    image_count: int
    representative_gallery: dict[str, Any] | None
    consistency: ConsistencyReport | None
    backup_mtime_iso: str | None
    elapsed_ms: int
    rpo_seconds: float | None
    ok: bool
    failures: list[str] = field(default_factory=list)
    # How to read elapsed_ms / rpo_seconds — never treat CI drill numbers as incident RTO.
    measurement_kind: str = "operator_verify"
    timing_disclaimer: str = (
        "elapsed_ms and rpo_seconds are local wall-clock measurements for this run only; "
        "synthetic scratch drills are not real-incident RTO/RPO. Real recovery adds "
        "operator decision time, off-site media pull, DNS/TLS, and client verification."
    )

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        if self.consistency is not None:
            d["consistency"] = self.consistency.to_dict()
        return d


def new_correlation_id() -> str:
    """Short correlation id for a recovery/verification operation (privacy-safe)."""
    return new_request_id()


def structured_diag(
    action: str,
    *,
    correlation_id: str | None = None,
    level: int = logging.INFO,
    **fields: Any,
) -> dict[str, Any]:
    """Emit and return a privacy-safe structured diagnostic line.

    Never include tokens, secrets, email bodies, or client PII. Prefer counts,
    statuses, paths that are already operator-owned, and checksums.
    """
    cid = correlation_id or new_correlation_id()
    payload = {
        "action": action,
        "correlation_id": cid,
        "ts": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        **fields,
    }
    # Drop anything that looks credential-ish if a caller slipped.
    for banned in ("token", "password", "secret", "authorization", "cookie", "api_key"):
        payload.pop(banned, None)
    log.log(
        level,
        action,
        extra={
            "action": action,
            "request_id": cid,
            **{k: v for k, v in fields.items() if k not in ("token", "password", "secret")},
        },
    )
    return payload


def normalize_data_path(path: str | Path) -> Path:
    return Path(path).expanduser().resolve()


def is_production_data_path(path: str | Path) -> bool:
    """True when *path* matches a known live/production data directory pattern.

    Resolution uses :meth:`Path.resolve` so a symlink whose *final* target is a
    production path is refused even when the operator-facing path looks like
    scratch (``/tmp/link`` → ``/srv/hestia/data``).
    """
    resolved = normalize_data_path(path)
    markers = list(_PRODUCTION_ABS_MARKERS) + list(_cwd_default_data_paths())
    for marker in markers:
        try:
            if resolved == marker.resolve():
                return True
        except OSError:
            continue
    # Absolute deploy-style paths commonly used in bare-metal / compose installs.
    text = str(resolved)
    if text == "/data" or text.startswith("/data/"):
        return True
    if "/srv/hestia" in text or "/var/lib/hestia" in text:
        return True
    # Layout ``…/hestia/data`` (e.g. /opt/hestia/data) even when cwd is elsewhere.
    parts = resolved.parts
    if len(parts) >= 2 and parts[-1] == "data" and parts[-2] == "hestia":
        return True
    env_dir = os.environ.get("HESTIA_PRODUCTION_DATA_DIR", "").strip()
    if env_dir:
        try:
            if resolved == Path(env_dir).expanduser().resolve():
                return True
        except OSError:
            pass
    return False


def assert_safe_restore_target(
    data_dir: str | Path,
    *,
    allow_production: bool = False,
    correlation_id: str | None = None,
) -> Path:
    """Refuse restores that would target a production data path by accident.

    Pass ``allow_production=True`` (or env ``HESTIA_ALLOW_PRODUCTION_RESTORE=1``)
    only for a deliberate, documented operator restore of a live volume.
    """
    cid = correlation_id or new_correlation_id()
    target = normalize_data_path(data_dir)
    env_allow = os.environ.get("HESTIA_ALLOW_PRODUCTION_RESTORE", "").strip() in (
        "1",
        "true",
        "yes",
        "YES",
        "TRUE",
    )
    if is_production_data_path(target) and not (allow_production or env_allow):
        structured_diag(
            "recovery.restore.refused_production",
            correlation_id=cid,
            level=logging.ERROR,
            data_dir=str(target),
            reason="production_path_without_override",
        )
        raise RecoveryError(
            f"refusing restore into production-like data dir {target}: "
            "pass --allow-production or set HESTIA_ALLOW_PRODUCTION_RESTORE=1 "
            "only for a deliberate live restore (see docs/backup-restore.md)"
        )
    return target


def assert_stable_restore_target(
    data_dir: str | Path,
    *,
    allow_production: bool = False,
    correlation_id: str | None = None,
) -> Path:
    """Resolve a restore target that can be pinned safely for the whole operation.

    The restore entry point refuses a data-dir symlink instead of validating its
    current destination and then continuing through a retargetable pathname. The
    directory must already exist so taking the restore lock has no create/write side
    effect. Parent-directory aliases are collapsed into the returned canonical path;
    the shell then pins that directory by file descriptor and checks its inode again
    at the swap boundary.
    """
    requested = Path(data_dir).expanduser()
    try:
        requested_stat = requested.lstat()
    except OSError as exc:
        raise RecoveryError(f"restore target is unavailable: {requested}") from exc
    if stat.S_ISLNK(requested_stat.st_mode):
        raise RecoveryError(
            f"refusing symlinked restore data dir {requested}: use its canonical directory path"
        )
    if not stat.S_ISDIR(requested_stat.st_mode):
        raise RecoveryError(f"restore target is not a directory: {requested}")
    return assert_safe_restore_target(
        requested,
        allow_production=allow_production,
        correlation_id=correlation_id,
    )


def free_space_bytes(path: str | Path) -> int:
    """Bytes free on the filesystem that holds *path*.

    Does **not** create directories: a missing path walks up to an existing ancestor
    so a disk probe cannot mkdir a production data dir as a side effect.
    """
    p = Path(path).expanduser()
    probe = p
    while not probe.exists():
        parent = probe.parent
        if parent == probe:
            break
        probe = parent
    if not probe.exists():
        probe = Path.cwd()
    usage = shutil.disk_usage(probe)
    return int(usage.free)


def same_filesystem(a: str | Path, b: str | Path) -> bool:
    """True when both paths share a device id (after resolving existing ancestors)."""

    def _stat_path(path: Path) -> os.stat_result:
        p = path.expanduser()
        while not p.exists():
            parent = p.parent
            if parent == p:
                p = Path.cwd()
                break
            p = parent
        return p.stat()

    return _stat_path(Path(a)).st_dev == _stat_path(Path(b)).st_dev


def assert_sufficient_disk(
    path: str | Path,
    need_bytes: int,
    *,
    correlation_id: str | None = None,
    free_bytes: int | None = None,
) -> int:
    """Refuse when free space is below *need_bytes*. Returns observed free bytes.

    ``free_bytes`` is injectable so tests can force the failure without filling a disk.
    """
    cid = correlation_id or new_correlation_id()
    free = free_space_bytes(path) if free_bytes is None else int(free_bytes)
    if free < need_bytes:
        structured_diag(
            "recovery.disk.insufficient",
            correlation_id=cid,
            level=logging.ERROR,
            path=str(path),
            free_bytes=free,
            need_bytes=need_bytes,
        )
        raise RecoveryError(f"insufficient disk space at {path}: free={free} need={need_bytes}")
    return free


def file_sha256(path: Path, *, chunk: int = 1024 * 1024) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            block = fh.read(chunk)
            if not block:
                break
            h.update(block)
    return h.hexdigest()


def media_inventory(media_dir: str | Path, *, max_files: int = 500_000) -> list[MediaBlob]:
    """Walk *media_dir* and return relative paths with size + sha256.

    Missing roots and inventories larger than ``max_files`` are refusals. Returning
    a partial list would let an incomplete media backup masquerade as complete.
    """
    root = Path(media_dir)
    if not root.is_dir():
        raise RecoveryError(f"media_inventory.root_missing:{root}")
    if max_files < 1:
        raise ValueError("max_files must be positive")
    out: list[MediaBlob] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        if len(out) >= max_files:
            raise RecoveryError(f"media_inventory.limit_exceeded:{max_files}")
        rel = str(path.relative_to(root)).replace("\\", "/")
        out.append(
            MediaBlob(
                relative_path=rel,
                size_bytes=path.stat().st_size,
                sha256=file_sha256(path),
            )
        )
    return out


def db_media_refs(conn: sqlite3.Connection) -> list[DbMediaRef]:
    """All image storage keys the database expects to find in media storage.

    A missing or malformed expected table is fatal. An empty list is reserved for
    a successfully queried database that genuinely has no image rows.
    """
    try:
        rows = conn.execute(
            "SELECT id, tenant_id, gallery_id, storage_key, thumb_key, bytes "
            "FROM images ORDER BY id"
        ).fetchall()
    except sqlite3.Error as exc:
        raise RecoveryError(f"schema_query:images:{type(exc).__name__}") from exc
    refs: list[DbMediaRef] = []
    for r in rows:
        d = dict(r)
        key = (d.get("storage_key") or "").strip()
        if not key:
            raise RecoveryError("schema_data:images.storage_key_missing")
        thumb = d.get("thumb_key")
        refs.append(
            DbMediaRef(
                image_id=int(d["id"]),
                tenant_id=str(d["tenant_id"]),
                gallery_id=int(d["gallery_id"]),
                storage_key=key,
                thumb_key=(str(thumb) if thumb else None),
                bytes=(int(d["bytes"]) if d.get("bytes") is not None else None),
            )
        )
    return refs


def media_checksum_map(media_dir: str | Path, *, max_files: int = 500_000) -> dict[str, str]:
    """Relative path → sha256 for every file under *media_dir* (empty if missing)."""
    return {
        blob.relative_path: blob.sha256 for blob in media_inventory(media_dir, max_files=max_files)
    }


def check_db_media_consistency(
    conn: sqlite3.Connection,
    media_dir: str | Path,
    *,
    checksum: bool = False,
    expected_checksums: dict[str, str] | None = None,
) -> ConsistencyReport:
    """Compare image rows to on-disk blobs under *media_dir* (local storage only).

    Missing blobs, size mismatches, and (when requested) checksum mismatches are
    fatal for a recovery claim. Orphan blobs (on disk, not in DB) are reported but
    do not flip ``ok`` — they are recoverable waste, not lost client assets.
    Missing thumbs are reported separately.

    When ``checksum=True``, *expected_checksums* is required: a map of relative
    path → sha256 (typically from :func:`media_checksum_map` of the source tree
    before restore). Each present referenced blob is hashed and compared.
    """
    if checksum and expected_checksums is None:
        raise ValueError("checksum=True requires expected_checksums (use media_checksum_map)")

    root = Path(media_dir)
    report = ConsistencyReport()
    try:
        refs = db_media_refs(conn)
    except RecoveryError as exc:
        refs = []
        report.query_errors.append(str(exc))
    report.image_rows = len(refs)

    try:
        tenants = [r[0] for r in conn.execute("SELECT id FROM tenants ORDER BY id")]
        report.tenant_ids = [str(t) for t in tenants]
        report.gallery_count = int(conn.execute("SELECT COUNT(*) FROM galleries").fetchone()[0])
        report.published_gallery_count = int(
            conn.execute("SELECT COUNT(*) FROM galleries WHERE status = 'published'").fetchone()[0]
        )
    except sqlite3.Error as exc:
        report.query_errors.append(f"schema_query:tenants_or_galleries:{type(exc).__name__}")

    expected_keys: set[str] = set()
    keys_to_hash: list[str] = []
    for ref in refs:
        expected_keys.add(ref.storage_key)
        blob = root / ref.storage_key
        if not blob.is_file():
            report.missing_blobs.append(ref.storage_key)
            continue
        size = blob.stat().st_size
        if ref.bytes is not None and ref.bytes > 0 and size != ref.bytes:
            report.size_mismatches.append(
                {
                    "storage_key": ref.storage_key,
                    "db_bytes": ref.bytes,
                    "disk_bytes": size,
                }
            )
        keys_to_hash.append(ref.storage_key)
        if ref.thumb_key:
            expected_keys.add(ref.thumb_key)
            thumb_path = root / ref.thumb_key
            if not thumb_path.is_file():
                report.missing_thumbs.append(ref.thumb_key)
            else:
                keys_to_hash.append(ref.thumb_key)

    if checksum and expected_checksums is not None:
        for key in keys_to_hash:
            path = root / key
            if not path.is_file():
                continue
            actual = file_sha256(path)
            expected = expected_checksums.get(key)
            if expected is None:
                report.checksum_mismatches.append(
                    {
                        "storage_key": key,
                        "reason": "no_expected_checksum",
                        "actual_sha256": actual,
                    }
                )
            elif actual != expected:
                report.checksum_mismatches.append(
                    {
                        "storage_key": key,
                        "expected_sha256": expected,
                        "actual_sha256": actual,
                    }
                )

    if root.is_dir():
        on_disk: list[str] = []
        for path in root.rglob("*"):
            if path.is_file():
                on_disk.append(str(path.relative_to(root)).replace("\\", "/"))
        report.media_files = len(on_disk)
        report.orphan_blobs = sorted(set(on_disk) - expected_keys)
    return report


def sqlite_integrity_ok(db_path: str | Path) -> str:
    """Run ``PRAGMA integrity_check``; return the first result string (``ok`` or error)."""
    path = Path(db_path)
    if not path.is_file():
        return "missing"
    if path.stat().st_size == 0:
        return "empty"
    conn = sqlite3.connect(str(path))
    try:
        return str(conn.execute("PRAGMA integrity_check").fetchone()[0])
    finally:
        conn.close()


def schema_version(conn: sqlite3.Connection) -> str | None:
    try:
        row = conn.execute("SELECT MAX(version) FROM schema_migrations").fetchone()
        return None if row is None or row[0] is None else str(row[0])
    except sqlite3.Error:
        return None


def has_schema_migrations(conn: sqlite3.Connection) -> bool:
    """True when the connection's DB has a ``schema_migrations`` table."""
    try:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
        ).fetchone()
        return row is not None
    except sqlite3.Error:
        return False


def assert_supported_schema(
    conn: sqlite3.Connection,
    *,
    known_versions: set[str] | None = None,
    correlation_id: str | None = None,
) -> str:
    """Refuse a restore whose ledger claims a version this codebase has never shipped.

    When *known_versions* is omitted, the local ``hestia/migrations`` directory is
    the source of truth. Missing ``schema_migrations`` is always a refusal.
    """
    cid = correlation_id or new_correlation_id()
    if not has_schema_migrations(conn):
        structured_diag(
            "recovery.schema.missing_table",
            correlation_id=cid,
            level=logging.ERROR,
        )
        raise RecoveryError(
            "not a Hestia database: missing schema_migrations table — refuse restore"
        )
    try:
        rows = conn.execute(
            "SELECT version, name FROM schema_migrations ORDER BY version"
        ).fetchall()
    except sqlite3.Error as exc:
        structured_diag(
            "recovery.schema.ledger_unreadable",
            correlation_id=cid,
            level=logging.ERROR,
            error_type=type(exc).__name__,
        )
        raise RecoveryError("migration ledger is unreadable — refuse restore") from exc
    if not rows:
        structured_diag(
            "recovery.schema.missing",
            correlation_id=cid,
            level=logging.ERROR,
        )
        raise RecoveryError(
            "database has an empty schema_migrations ledger — not a usable Hestia backup"
        )

    if known_versions is None:
        from .db import discover_migrations

        discovered = discover_migrations()
        known_order = [version for version, _name, _path in discovered]
        known_names = {version: name for version, name, _path in discovered}
    else:
        known_order = sorted(known_versions)
        known_names = None
    known_set = set(known_order)

    applied: list[tuple[str, str]] = []
    for row in rows:
        raw_version, raw_name = row[0], row[1]
        if (
            not isinstance(raw_version, str)
            or not raw_version
            or not isinstance(raw_name, str)
            or not raw_name
        ):
            raise RecoveryError("migration ledger contains a malformed row — refuse restore")
        applied.append((raw_version, raw_name))

    applied_versions = [version for version, _name in applied]
    if len(applied_versions) != len(set(applied_versions)):
        raise RecoveryError("migration ledger contains duplicate versions — refuse restore")
    unknown = sorted(set(applied_versions) - known_set)
    if unknown:
        structured_diag(
            "recovery.schema.unsupported",
            correlation_id=cid,
            level=logging.ERROR,
            unknown_count=len(unknown),
            known_count=len(known_order),
        )
        raise RecoveryError(
            "unsupported schema version in migration ledger: this release only knows "
            f"{len(known_order)} migration versions; refuse restore rather than "
            "silently run against an unknown schema"
        )

    index_by_version = {version: index for index, version in enumerate(known_order)}
    head_index = max(index_by_version[version] for version in applied_versions)
    expected_prefix = known_order[: head_index + 1]
    missing_prefix = [version for version in expected_prefix if version not in applied_versions]
    if missing_prefix:
        structured_diag(
            "recovery.schema.ledger_gap",
            correlation_id=cid,
            level=logging.ERROR,
            missing_count=len(missing_prefix),
        )
        raise RecoveryError("migration ledger gap below its applied head — refuse restore")

    if known_names is not None:
        mismatches = [
            version
            for version, name in applied
            if known_names.get(version) is not None and known_names[version] != name
        ]
        if mismatches:
            structured_diag(
                "recovery.schema.name_mismatch",
                correlation_id=cid,
                level=logging.ERROR,
                mismatch_count=len(mismatches),
            )
            raise RecoveryError("migration ledger name mismatch — refuse restore")

    return known_order[head_index]


def assert_restorable_backup(
    db_path: str | Path,
    *,
    correlation_id: str | None = None,
    known_versions: set[str] | None = None,
) -> str:
    """Gate a candidate backup *before* any live database is moved aside.

    Refuses empty files, non-SQLite payloads, integrity failures, non-Hestia DBs
    (no ``schema_migrations``), empty ledgers, and unsupported schema versions.
    Returns the supported schema version string on success.
    """
    cid = correlation_id or new_correlation_id()
    path = Path(db_path)
    if not path.is_file():
        structured_diag(
            "recovery.backup.missing",
            correlation_id=cid,
            level=logging.ERROR,
            path=str(path),
        )
        raise RecoveryError(f"no backup file at {path}")
    size = path.stat().st_size
    if size == 0:
        structured_diag(
            "recovery.backup.empty",
            correlation_id=cid,
            level=logging.ERROR,
            path=str(path),
        )
        raise RecoveryError(f"empty backup file at {path} — refuse restore")

    integrity = sqlite_integrity_ok(path)
    if integrity != "ok":
        structured_diag(
            "recovery.backup.integrity_failed",
            correlation_id=cid,
            level=logging.ERROR,
            path=str(path),
            integrity_check=integrity,
        )
        raise RecoveryError(f"backup failed integrity_check ({integrity}) — refuse restore")

    conn = sqlite3.connect(str(path))
    try:
        version = assert_supported_schema(conn, known_versions=known_versions, correlation_id=cid)
    finally:
        conn.close()

    structured_diag(
        "recovery.backup.accepted",
        correlation_id=cid,
        schema_version=version,
        size_bytes=size,
    )
    return version


# ── Recovery manifest (DB snapshot bound to referenced local media) ─────────


def manifest_path_for_backup(backup_path: str | Path) -> Path:
    """Return the mandatory sidecar path for *backup_path*."""
    path = Path(backup_path)
    return path.with_name(path.name + MANIFEST_FILENAME_SUFFIX)


def _valid_nonnegative_int(value: Any) -> bool:
    return type(value) is int and value >= 0


def _media_path(root: Path, relative_path: str) -> Path:
    """Resolve one manifest/DB media key without permitting root escape."""
    if not isinstance(relative_path, str) or not relative_path or "\\" in relative_path:
        raise RecoveryError("manifest.corrupt:media_path")
    pure = PurePosixPath(relative_path)
    if pure.is_absolute() or any(part in ("", ".", "..") for part in pure.parts):
        raise RecoveryError("manifest.corrupt:media_path")
    resolved_root = root.resolve()
    resolved = (resolved_root / Path(*pure.parts)).resolve()
    try:
        resolved.relative_to(resolved_root)
    except ValueError as exc:
        raise RecoveryError("manifest.corrupt:media_path") from exc
    return resolved


def _stable_file_record(path: Path, *, reason: str) -> dict[str, Any]:
    """Hash a regular file and refuse if it changed while being read."""
    if not path.is_file():
        raise RecoveryError(f"{reason}.missing")
    before = path.stat()
    digest = file_sha256(path)
    after = path.stat()
    identity_before = (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
    identity_after = (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
    if identity_before != identity_after:
        raise RecoveryError(f"{reason}.changed_during_inventory")
    return {"sha256": digest, "size_bytes": int(after.st_size)}


def _db_referenced_media(
    db_path: str | Path,
) -> tuple[str, dict[str, int | None]]:
    """Return supported schema and exact original/thumbnail keys from a DB snapshot."""
    path = Path(db_path)
    schema = assert_restorable_backup(path)
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    try:
        refs = db_media_refs(conn)
    finally:
        conn.close()

    keys: dict[str, int | None] = {}
    for ref in refs:
        previous = keys.get(ref.storage_key)
        if previous is not None and ref.bytes is not None and previous != ref.bytes:
            raise RecoveryError("manifest.db_conflicting_media_size")
        keys[ref.storage_key] = ref.bytes
        if ref.thumb_key:
            keys.setdefault(ref.thumb_key, None)
    return schema, keys


def _generation_id(
    db_sha256: str,
    unpacked_db_sha256: str,
    media_files: dict[str, Any],
) -> str:
    evidence = json.dumps(
        {
            "db_sha256": db_sha256,
            "unpacked_db_sha256": unpacked_db_sha256,
            "media_files": media_files,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(evidence).hexdigest()


def build_backup_manifest(
    *,
    db_artifact: str | Path,
    unpacked_db: str | Path,
    media_dir: str | Path,
    artifact_filename: str | None = None,
    max_files: int = 500_000,
    correlation_id: str | None = None,
) -> dict[str, Any]:
    """Build fail-closed evidence for a DB snapshot and its referenced local media.

    This binds the compressed DB bytes to every original/thumbnail referenced by
    that DB snapshot. It does not copy media or claim an atomic off-site snapshot.
    A file that disappears, changes while hashing, or exceeds the inventory bound
    aborts the backup before its final artifact is published.
    """
    cid = correlation_id or new_correlation_id()
    artifact = Path(db_artifact)
    if not artifact.is_file():
        raise RecoveryError("manifest.db_missing")
    if artifact.stat().st_size <= 0:
        raise RecoveryError("manifest.db_empty")
    root = Path(media_dir)
    if not root.is_dir():
        raise RecoveryError("manifest.media_root_missing")
    if max_files < 1:
        raise ValueError("max_files must be positive")

    schema, expected = _db_referenced_media(unpacked_db)
    if len(expected) > max_files:
        raise RecoveryError(f"manifest.media_limit_exceeded:{max_files}")

    files: dict[str, dict[str, Any]] = {}
    for key in sorted(expected):
        media_path = _media_path(root, key)
        record = _stable_file_record(media_path, reason="manifest.media")
        db_size = expected[key]
        if db_size is not None and db_size > 0 and record["size_bytes"] != db_size:
            raise RecoveryError("manifest.media_size_mismatch")
        files[key] = record

    db_record = _stable_file_record(artifact, reason="manifest.db")
    unpacked_record = _stable_file_record(Path(unpacked_db), reason="manifest.unpacked_db")
    filename = artifact_filename or artifact.name
    if Path(filename).name != filename or filename in ("", ".", ".."):
        raise RecoveryError("manifest.corrupt:db.filename")
    manifest: dict[str, Any] = {
        "format_version": MANIFEST_FORMAT_VERSION,
        "generation_id": _generation_id(
            db_record["sha256"],
            unpacked_record["sha256"],
            files,
        ),
        "created_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "schema_version": schema,
        "evidence_scope": "db_snapshot_and_referenced_local_media",
        "db": {
            "filename": filename,
            "unpacked_sha256": unpacked_record["sha256"],
            "unpacked_size_bytes": unpacked_record["size_bytes"],
            **db_record,
        },
        "media": {
            "storage_backend": "local",
            "snapshot_kind": "db_referenced_files",
            "file_count": len(files),
            "total_bytes": sum(item["size_bytes"] for item in files.values()),
            "files": files,
        },
    }
    validate_backup_manifest(manifest)
    structured_diag(
        "recovery.manifest.built",
        correlation_id=cid,
        generation_id=manifest["generation_id"],
        schema_version=schema,
        media_file_count=len(files),
        db_size_bytes=db_record["size_bytes"],
        evidence_scope=manifest["evidence_scope"],
    )
    return manifest


def validate_backup_manifest(manifest: Any) -> dict[str, Any]:
    """Validate all manifest fields and internal counts; return the same dict."""
    if not isinstance(manifest, dict):
        raise RecoveryError("manifest.corrupt:not_object")
    if manifest.get("format_version") != MANIFEST_FORMAT_VERSION:
        raise RecoveryError("manifest.unsupported_format")
    for key in (
        "generation_id",
        "created_at",
        "schema_version",
        "evidence_scope",
        "db",
        "media",
    ):
        if key not in manifest:
            raise RecoveryError(f"manifest.incomplete:{key}")

    generation = manifest["generation_id"]
    if not isinstance(generation, str) or _GENERATION_RE.fullmatch(generation) is None:
        raise RecoveryError("manifest.corrupt:generation_id")
    created_at = manifest["created_at"]
    if not isinstance(created_at, str):
        raise RecoveryError("manifest.corrupt:created_at")
    try:
        parsed_created = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
    except ValueError as exc:
        raise RecoveryError("manifest.corrupt:created_at") from exc
    if parsed_created.tzinfo is None:
        raise RecoveryError("manifest.corrupt:created_at")
    if not isinstance(manifest["schema_version"], str) or not manifest["schema_version"]:
        raise RecoveryError("manifest.corrupt:schema_version")
    if manifest["evidence_scope"] != "db_snapshot_and_referenced_local_media":
        raise RecoveryError("manifest.corrupt:evidence_scope")

    db = manifest["db"]
    media = manifest["media"]
    if not isinstance(db, dict) or not isinstance(media, dict):
        raise RecoveryError("manifest.corrupt:db_or_media_not_object")
    for key in (
        "filename",
        "sha256",
        "size_bytes",
        "unpacked_sha256",
        "unpacked_size_bytes",
    ):
        if key not in db:
            raise RecoveryError(f"manifest.incomplete:db.{key}")
    filename = db["filename"]
    if not isinstance(filename, str) or Path(filename).name != filename or not filename:
        raise RecoveryError("manifest.corrupt:db.filename")
    if not isinstance(db["sha256"], str) or _SHA256_RE.fullmatch(db["sha256"]) is None:
        raise RecoveryError("manifest.corrupt:db.sha256")
    if (
        not isinstance(db["unpacked_sha256"], str)
        or _SHA256_RE.fullmatch(db["unpacked_sha256"]) is None
    ):
        raise RecoveryError("manifest.corrupt:db.unpacked_sha256")
    if not _valid_nonnegative_int(db["size_bytes"]) or db["size_bytes"] == 0:
        raise RecoveryError("manifest.corrupt:db.size_bytes")
    if not _valid_nonnegative_int(db["unpacked_size_bytes"]) or db["unpacked_size_bytes"] == 0:
        raise RecoveryError("manifest.corrupt:db.unpacked_size_bytes")

    if media.get("storage_backend") != "local":
        raise RecoveryError("manifest.unsupported_media_backend")
    if media.get("snapshot_kind") != "db_referenced_files":
        raise RecoveryError("manifest.corrupt:media.snapshot_kind")
    files = media.get("files")
    if not isinstance(files, dict):
        raise RecoveryError("manifest.incomplete:media.files")
    if not _valid_nonnegative_int(media.get("file_count")):
        raise RecoveryError("manifest.corrupt:media.file_count")
    if not _valid_nonnegative_int(media.get("total_bytes")):
        raise RecoveryError("manifest.corrupt:media.total_bytes")

    computed_total = 0
    for relative_path, record in files.items():
        _media_path(Path("/manifest-validation-root"), relative_path)
        if not isinstance(record, dict):
            raise RecoveryError("manifest.corrupt:media_entry")
        if (
            not isinstance(record.get("sha256"), str)
            or _SHA256_RE.fullmatch(record["sha256"]) is None
        ):
            raise RecoveryError("manifest.corrupt:media.sha256")
        if not _valid_nonnegative_int(record.get("size_bytes")):
            raise RecoveryError("manifest.corrupt:media.size_bytes")
        computed_total += record["size_bytes"]
    if media["file_count"] != len(files):
        raise RecoveryError(
            f"manifest.corrupt:media.file_count:declared={media['file_count']}:actual={len(files)}"
        )
    if media["total_bytes"] != computed_total:
        raise RecoveryError(
            "manifest.corrupt:media.total_bytes:"
            f"declared={media['total_bytes']}:actual={computed_total}"
        )
    expected_generation = _generation_id(
        db["sha256"],
        db["unpacked_sha256"],
        files,
    )
    if generation != expected_generation:
        raise RecoveryError("manifest.corrupt:generation_id_mismatch")
    return manifest


def load_backup_manifest(path: str | Path) -> dict[str, Any]:
    """Read and structurally validate a recovery manifest."""
    manifest_path = Path(path)
    if not manifest_path.is_file():
        raise RecoveryError(f"manifest.missing:{manifest_path.name}")
    if manifest_path.stat().st_size == 0:
        raise RecoveryError(f"manifest.empty:{manifest_path.name}")
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise RecoveryError(f"manifest.corrupt:{type(exc).__name__}") from exc
    return validate_backup_manifest(data)


def write_backup_manifest(manifest: dict[str, Any], path: str | Path) -> Path:
    """Validate and write a deterministic JSON manifest."""
    validate_backup_manifest(manifest)
    output = Path(path)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return output


def verify_backup_set(
    *,
    db_artifact: str | Path,
    manifest: dict[str, Any] | str | Path,
    media_dir: str | Path,
    unpacked_db: str | Path | None = None,
    correlation_id: str | None = None,
) -> dict[str, Any]:
    """Verify a DB artifact, manifest, and referenced local media before restore."""
    cid = correlation_id or new_correlation_id()
    document = (
        validate_backup_manifest(manifest)
        if isinstance(manifest, dict)
        else load_backup_manifest(manifest)
    )
    artifact = Path(db_artifact)
    actual_db = _stable_file_record(artifact, reason="manifest.db")
    if actual_db["size_bytes"] != document["db"]["size_bytes"]:
        raise RecoveryError("manifest.db_size_mismatch")
    if actual_db["sha256"] != document["db"]["sha256"]:
        raise RecoveryError("manifest.db_checksum_mismatch")

    root = Path(media_dir)
    if not root.is_dir():
        raise RecoveryError("manifest.media_root_missing")
    for relative_path, expected in document["media"]["files"].items():
        actual = _stable_file_record(
            _media_path(root, relative_path),
            reason="manifest.media",
        )
        if actual["size_bytes"] != expected["size_bytes"]:
            raise RecoveryError("manifest.media_size_mismatch")
        if actual["sha256"] != expected["sha256"]:
            raise RecoveryError("manifest.media_checksum_mismatch")

    if unpacked_db is not None:
        actual_unpacked = _stable_file_record(
            Path(unpacked_db),
            reason="manifest.unpacked_db",
        )
        if actual_unpacked["size_bytes"] != document["db"]["unpacked_size_bytes"]:
            raise RecoveryError("manifest.unpacked_db_size_mismatch")
        if actual_unpacked["sha256"] != document["db"]["unpacked_sha256"]:
            raise RecoveryError("manifest.unpacked_db_checksum_mismatch")
        schema, expected_keys = _db_referenced_media(unpacked_db)
        manifest_keys = set(document["media"]["files"])
        if set(expected_keys) != manifest_keys:
            raise RecoveryError("manifest.db_media_reference_set_mismatch")
        if schema != document["schema_version"]:
            raise RecoveryError("manifest.schema_version_mismatch")
        for key, db_size in expected_keys.items():
            if (
                db_size is not None
                and db_size > 0
                and document["media"]["files"][key]["size_bytes"] != db_size
            ):
                raise RecoveryError("manifest.db_media_size_mismatch")

    summary = {
        "ok": True,
        "generation_id": document["generation_id"],
        "schema_version": document["schema_version"],
        "media_file_count": document["media"]["file_count"],
        "evidence_scope": document["evidence_scope"],
        "correlation_id": cid,
    }
    structured_diag(
        "recovery.manifest.verified",
        correlation_id=cid,
        generation_id=summary["generation_id"],
        schema_version=summary["schema_version"],
        media_file_count=summary["media_file_count"],
        evidence_scope=summary["evidence_scope"],
        ok=True,
    )
    return summary


def regular_file_identity(path: str | Path) -> str:
    """Return a stable identity token for one regular file."""
    candidate = Path(path)
    try:
        info = candidate.stat()
    except OSError as exc:
        raise RecoveryError("restore_candidate.missing") from exc
    if not stat.S_ISREG(info.st_mode):
        raise RecoveryError("restore_candidate.not_regular")
    return f"{info.st_dev}:{info.st_ino}:{info.st_size}:{info.st_mtime_ns}"


def verified_database_fingerprint(
    db_path: str | Path,
    *,
    expected_identity: str | None = None,
    expected_sha256: str | None = None,
    correlation_id: str | None = None,
) -> dict[str, Any]:
    """Fingerprint one valid Hestia DB and refuse identity/content drift."""
    cid = correlation_id or new_correlation_id()
    path = Path(db_path)
    before_identity = regular_file_identity(path)
    if expected_identity is not None and before_identity != expected_identity:
        raise RecoveryError("recovery_database.identity_changed")
    record = _stable_file_record(path, reason="recovery_database")
    if expected_sha256 is not None and record["sha256"] != expected_sha256:
        raise RecoveryError("recovery_database.checksum_changed")
    version = assert_restorable_backup(path, correlation_id=cid)
    after_identity = regular_file_identity(path)
    if after_identity != before_identity:
        raise RecoveryError("recovery_database.changed_during_verification")
    if expected_identity is not None and after_identity != expected_identity:
        raise RecoveryError("recovery_database.identity_changed")
    return {
        "identity": after_identity,
        "sha256": record["sha256"],
        "size_bytes": record["size_bytes"],
        "schema_version": version,
    }


def verify_unpacked_restore_candidate(
    db_path: str | Path,
    manifest: dict[str, Any] | str | Path,
    *,
    pinned_identity: str | None = None,
    correlation_id: str | None = None,
) -> dict[str, Any]:
    """Revalidate the exact unpacked DB immediately before and after its swap."""
    cid = correlation_id or new_correlation_id()
    document = (
        validate_backup_manifest(manifest)
        if isinstance(manifest, dict)
        else load_backup_manifest(manifest)
    )
    before_identity = regular_file_identity(db_path)
    if pinned_identity is not None and before_identity != pinned_identity:
        raise RecoveryError("restore_candidate.identity_changed")
    actual = _stable_file_record(Path(db_path), reason="restore_candidate")
    if actual["size_bytes"] != document["db"]["unpacked_size_bytes"]:
        raise RecoveryError("restore_candidate.size_mismatch")
    if actual["sha256"] != document["db"]["unpacked_sha256"]:
        raise RecoveryError("restore_candidate.checksum_mismatch")
    version = assert_restorable_backup(db_path, correlation_id=cid)
    if version != document["schema_version"]:
        raise RecoveryError("restore_candidate.schema_version_mismatch")
    after_identity = regular_file_identity(db_path)
    if after_identity != before_identity:
        raise RecoveryError("restore_candidate.changed_during_verification")
    if pinned_identity is not None and after_identity != pinned_identity:
        raise RecoveryError("restore_candidate.identity_changed")
    return {
        "ok": True,
        "identity": after_identity,
        "sha256": actual["sha256"],
        "size_bytes": actual["size_bytes"],
        "schema_version": version,
        "correlation_id": cid,
    }


def tenant_ownership_ok(conn: sqlite3.Connection) -> list[str]:
    """Return codes for cross-tenant ownership violations (empty = clean)."""
    failures: list[str] = []
    checks = [
        (
            "images.gallery_tenant_mismatch",
            """
            SELECT COUNT(*) FROM images i
            LEFT JOIN galleries g ON g.id = i.gallery_id AND g.tenant_id = i.tenant_id
            WHERE g.id IS NULL
            """,
        ),
        (
            "galleries.orphan_tenant",
            """
            SELECT COUNT(*) FROM galleries g
            LEFT JOIN tenants t ON t.id = g.tenant_id
            WHERE t.id IS NULL
            """,
        ),
    ]
    for code, sql in checks:
        try:
            n = int(conn.execute(sql).fetchone()[0])
        except sqlite3.Error as exc:
            failures.append(f"schema_query:{code}:{type(exc).__name__}")
            continue
        if n:
            failures.append(f"{code}:{n}")
    return failures


def representative_gallery_access(
    conn: sqlite3.Connection,
    media_dir: str | Path | None,
) -> dict[str, Any] | None:
    """Pick one published (else any) gallery and confirm its rows + first blob exist."""
    row = conn.execute(
        "SELECT id, tenant_id, slug, title, status FROM galleries "
        "ORDER BY CASE status WHEN 'published' THEN 0 ELSE 1 END, id LIMIT 1"
    ).fetchone()
    if not row:
        return None
    g = dict(row)
    images = conn.execute(
        "SELECT id, storage_key, access_token FROM images "
        "WHERE gallery_id = ? AND tenant_id = ? ORDER BY position, id",
        (g["id"], g["tenant_id"]),
    ).fetchall()
    first_blob_ok = None
    if images and media_dir:
        key = images[0]["storage_key"]
        first_blob_ok = bool(key) and (Path(media_dir) / key).is_file()
    return {
        "gallery_id": g["id"],
        "tenant_id": g["tenant_id"],
        "slug": g["slug"],
        "status": g["status"],
        "image_count": len(images),
        # access_token is intentionally NOT returned (privacy)
        "first_blob_present": first_blob_ok,
    }


def verify_restored_database(
    db_path: str | Path,
    *,
    media_dir: str | Path | None = None,
    backup_path: str | Path | None = None,
    require_media: bool = False,
    allow_unsupported_schema: bool = False,
    expected_checksums: dict[str, str] | None = None,
    correlation_id: str | None = None,
    started_at: float | None = None,
    measurement_kind: str = "operator_verify",
) -> RestoreVerification:
    """Post-restore verification: integrity, schema, ownership, media, RPO/RTO fields.

    When *expected_checksums* is provided (path → sha256), media content is
    deep-verified against that inventory in addition to presence/size checks.

    ``measurement_kind`` labels timing fields so synthetic CI drills are not
    mistaken for production incident RTO/RPO (use ``synthetic_scratch_drill``).
    """
    cid = correlation_id or new_correlation_id()
    t0 = started_at if started_at is not None else time.monotonic()
    path = Path(db_path)
    failures: list[str] = []

    integrity = sqlite_integrity_ok(path)
    if integrity != "ok":
        failures.append(f"integrity_check:{integrity}")

    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    try:
        version: str | None
        try:
            if allow_unsupported_schema:
                version = schema_version(conn) if has_schema_migrations(conn) else None
            else:
                version = assert_supported_schema(conn, correlation_id=cid)
        except RecoveryError as exc:
            version = schema_version(conn) if has_schema_migrations(conn) else None
            failures.append(str(exc))

        try:
            tenant_count = int(conn.execute("SELECT COUNT(*) FROM tenants").fetchone()[0])
            tenant_ids = [str(r[0]) for r in conn.execute("SELECT id FROM tenants ORDER BY id")]
            gallery_count = int(conn.execute("SELECT COUNT(*) FROM galleries").fetchone()[0])
            published = int(
                conn.execute("SELECT COUNT(*) FROM galleries WHERE status='published'").fetchone()[
                    0
                ]
            )
            image_count = int(conn.execute("SELECT COUNT(*) FROM images").fetchone()[0])
        except sqlite3.Error as exc:
            failures.append(f"schema_query:{exc}")
            tenant_count = gallery_count = published = image_count = 0
            tenant_ids = []

        for code in tenant_ownership_ok(conn):
            failures.append(code)

        consistency: ConsistencyReport | None = None
        rep = representative_gallery_access(conn, media_dir)
        if media_dir is not None:
            do_checksum = expected_checksums is not None
            consistency = check_db_media_consistency(
                conn,
                media_dir,
                checksum=do_checksum,
                expected_checksums=expected_checksums,
            )
            if not consistency.ok:
                if consistency.missing_blobs:
                    failures.append(f"missing_blobs:{len(consistency.missing_blobs)}")
                if consistency.size_mismatches:
                    failures.append(f"size_mismatches:{len(consistency.size_mismatches)}")
                if consistency.checksum_mismatches:
                    failures.append(f"checksum_mismatches:{len(consistency.checksum_mismatches)}")
            if require_media and image_count > 0 and consistency and consistency.missing_blobs:
                failures.append("require_media:unsatisfied")
        elif require_media:
            failures.append("require_media:no_media_dir")
    finally:
        conn.close()

    backup_mtime_iso = None
    rpo_seconds = None
    if backup_path and Path(backup_path).is_file():
        mtime = Path(backup_path).stat().st_mtime
        backup_mtime_iso = datetime.fromtimestamp(mtime, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        rpo_seconds = max(0.0, time.time() - mtime)

    elapsed_ms = int((time.monotonic() - t0) * 1000)
    ok = not failures and integrity == "ok"
    result = RestoreVerification(
        correlation_id=cid,
        db_path=str(path),
        media_dir=str(media_dir) if media_dir else None,
        integrity_check=integrity,
        schema_version=version,
        tenant_count=tenant_count,
        tenant_ids=tenant_ids,
        gallery_count=gallery_count,
        published_gallery_count=published,
        image_count=image_count,
        representative_gallery=rep,
        consistency=consistency,
        backup_mtime_iso=backup_mtime_iso,
        elapsed_ms=elapsed_ms,
        rpo_seconds=rpo_seconds,
        ok=ok,
        failures=failures,
        measurement_kind=measurement_kind,
    )
    structured_diag(
        "recovery.verify.complete",
        correlation_id=cid,
        level=logging.INFO if ok else logging.ERROR,
        integrity_check=integrity,
        schema_version=version,
        tenant_count=tenant_count,
        gallery_count=gallery_count,
        image_count=image_count,
        elapsed_ms=elapsed_ms,
        rpo_seconds=rpo_seconds,
        measurement_kind=measurement_kind,
        ok=ok,
        failure_count=len(failures),
    )
    return result


def write_verification_report(result: RestoreVerification, out_path: str | Path) -> Path:
    path = Path(out_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(result.to_dict(), indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return path


# ── CLI (operator entry: python -m hestia.recovery) ─────────────────────────


def _cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Hestia recovery verification (scratch/staging; never production by default).",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    v = sub.add_parser("verify", help="Post-restore verification of a database (+ optional media)")
    v.add_argument("db_path", type=Path)
    v.add_argument("--media-dir", type=Path, default=None)
    v.add_argument("--backup", type=Path, default=None, help="Backup artifact for RPO measurement")
    v.add_argument("--require-media", action="store_true")
    v.add_argument("--allow-unsupported-schema", action="store_true")
    v.add_argument(
        "--expected-checksums",
        type=Path,
        default=None,
        help="JSON object of relative media path → sha256 for content verify",
    )
    v.add_argument("--json-out", type=Path, default=None)
    v.add_argument("--correlation-id", default=None)
    v.add_argument(
        "--measurement-kind",
        default="operator_verify",
        help="Label for timing fields (use synthetic_scratch_drill for CI drills)",
    )

    s = sub.add_parser("check-target", help="Refuse if data dir looks like production")
    s.add_argument("data_dir", type=Path)
    s.add_argument("--allow-production", action="store_true")

    g = sub.add_parser(
        "gate-backup",
        help="Refuse empty/non-Hestia/unsupported backups (pre-restore gate)",
    )
    g.add_argument("db_path", type=Path)
    g.add_argument("--correlation-id", default=None)

    c = sub.add_parser("consistency", help="DB↔media consistency report only")
    c.add_argument("db_path", type=Path)
    c.add_argument("media_dir", type=Path)
    c.add_argument(
        "--expected-checksums",
        type=Path,
        default=None,
        help="JSON object of relative media path → sha256",
    )
    c.add_argument("--json-out", type=Path, default=None)

    mb = sub.add_parser(
        "manifest-build",
        help="Build mandatory DB + referenced-local-media recovery evidence",
    )
    mb.add_argument("db_artifact", type=Path)
    mb.add_argument("unpacked_db", type=Path)
    mb.add_argument("--media-dir", type=Path, required=True)
    mb.add_argument("--artifact-filename", default=None)
    mb.add_argument("--max-files", type=int, default=500_000)
    mb.add_argument("--json-out", type=Path, required=True)
    mb.add_argument("--correlation-id", default=None)

    mv = sub.add_parser(
        "manifest-verify",
        help="Verify DB artifact, manifest, DB references, and local media",
    )
    mv.add_argument("db_artifact", type=Path)
    mv.add_argument("manifest", type=Path)
    mv.add_argument("--media-dir", type=Path, required=True)
    mv.add_argument("--unpacked-db", type=Path, default=None)
    mv.add_argument("--correlation-id", default=None)

    pin = sub.add_parser(
        "candidate-pin",
        help="Print a regular-file identity token for an unpacked restore candidate",
    )
    pin.add_argument("db_path", type=Path)

    candidate = sub.add_parser(
        "candidate-verify",
        help="Verify unpacked DB hash, identity, integrity, and schema at the swap boundary",
    )
    candidate.add_argument("db_path", type=Path)
    candidate.add_argument("manifest", type=Path)
    candidate.add_argument("--identity", default=None)
    candidate.add_argument("--correlation-id", default=None)

    args = parser.parse_args(argv)
    cid = getattr(args, "correlation_id", None) or new_correlation_id()

    if args.cmd == "candidate-pin":
        try:
            identity = regular_file_identity(args.db_path)
        except (OSError, RecoveryError) as exc:
            print(f"REFUSED: {exc}", file=sys.stderr)
            return 1
        print(identity)
        return 0

    if args.cmd == "candidate-verify":
        try:
            result = verify_unpacked_restore_candidate(
                args.db_path,
                args.manifest,
                pinned_identity=args.identity,
                correlation_id=cid,
            )
        except (OSError, RecoveryError, sqlite3.Error, ValueError) as exc:
            print(f"REFUSED: {exc}", file=sys.stderr)
            return 1
        print(json.dumps(result, sort_keys=True))
        return 0

    if args.cmd == "manifest-build":
        try:
            manifest = build_backup_manifest(
                db_artifact=args.db_artifact,
                unpacked_db=args.unpacked_db,
                media_dir=args.media_dir,
                artifact_filename=args.artifact_filename,
                max_files=args.max_files,
                correlation_id=cid,
            )
            write_backup_manifest(manifest, args.json_out)
        except (OSError, RecoveryError, sqlite3.Error, ValueError) as exc:
            print(f"REFUSED: {exc}", file=sys.stderr)
            return 1
        print(
            json.dumps(
                {
                    "ok": True,
                    "generation_id": manifest["generation_id"],
                    "media_file_count": manifest["media"]["file_count"],
                    "evidence_scope": manifest["evidence_scope"],
                    "correlation_id": cid,
                },
                sort_keys=True,
            )
        )
        return 0

    if args.cmd == "manifest-verify":
        try:
            result = verify_backup_set(
                db_artifact=args.db_artifact,
                manifest=args.manifest,
                media_dir=args.media_dir,
                unpacked_db=args.unpacked_db,
                correlation_id=cid,
            )
        except (OSError, RecoveryError, sqlite3.Error, ValueError) as exc:
            print(f"REFUSED: {exc}", file=sys.stderr)
            return 1
        print(json.dumps(result, sort_keys=True))
        return 0

    if args.cmd == "check-target":
        try:
            assert_safe_restore_target(
                args.data_dir,
                allow_production=args.allow_production,
                correlation_id=cid,
            )
        except RecoveryError as exc:
            print(f"REFUSED: {exc}", file=sys.stderr)
            return 2
        print(
            json.dumps(
                {
                    "ok": True,
                    "data_dir": str(normalize_data_path(args.data_dir)),
                    "correlation_id": cid,
                }
            )
        )
        return 0

    if args.cmd == "gate-backup":
        try:
            version = assert_restorable_backup(args.db_path, correlation_id=cid)
        except RecoveryError as exc:
            print(f"REFUSED: {exc}", file=sys.stderr)
            return 1
        print(json.dumps({"ok": True, "schema_version": version, "correlation_id": cid}))
        return 0

    if args.cmd == "consistency":
        expected = None
        if args.expected_checksums:
            expected = json.loads(Path(args.expected_checksums).read_text(encoding="utf-8"))
        conn = sqlite3.connect(str(args.db_path))
        conn.row_factory = sqlite3.Row
        try:
            report = check_db_media_consistency(
                conn,
                args.media_dir,
                checksum=expected is not None,
                expected_checksums=expected,
            )
        finally:
            conn.close()
        payload = report.to_dict()
        payload["correlation_id"] = cid
        if args.json_out:
            Path(args.json_out).write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(payload, indent=2, sort_keys=True))
        return 0 if report.ok else 1

    if args.cmd == "verify":
        expected = None
        if args.expected_checksums:
            expected = json.loads(Path(args.expected_checksums).read_text(encoding="utf-8"))
        result = verify_restored_database(
            args.db_path,
            media_dir=args.media_dir,
            backup_path=args.backup,
            require_media=args.require_media,
            allow_unsupported_schema=args.allow_unsupported_schema,
            expected_checksums=expected,
            correlation_id=cid,
            measurement_kind=args.measurement_kind,
        )
        if args.json_out:
            write_verification_report(result, args.json_out)
        print(json.dumps(result.to_dict(), indent=2, sort_keys=True))
        if result.ok:
            print(
                f"recovery verify OK correlation_id={result.correlation_id} "
                f"integrity={result.integrity_check} schema={result.schema_version} "
                f"tenants={result.tenant_count} galleries={result.gallery_count} "
                f"images={result.image_count} elapsed_ms={result.elapsed_ms} "
                f"artifact_age_s={result.rpo_seconds} "
                f"measurement_kind={result.measurement_kind}",
                file=sys.stderr,
            )
            return 0
        print(
            f"recovery verify FAILED correlation_id={result.correlation_id} "
            f"failures={result.failures}",
            file=sys.stderr,
        )
        return 1

    return 2


def main(argv: list[str] | None = None) -> None:
    raise SystemExit(_cli(argv))


if __name__ == "__main__":
    main()
