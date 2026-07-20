"""Disaster-recovery verification: restore safety rails, media consistency, failure modes.

Drives the shipped ``hestia.recovery`` helpers and ``scripts/restore.sh`` against
scratch trees only. Never touches production client assets or live volumes.
"""

from __future__ import annotations

import gzip
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest
from PIL import Image

from hestia.db import connect, init_db
from hestia.galleries import add_image, create_gallery, publish_gallery
from hestia.recovery import (
    RecoveryError,
    assert_restorable_backup,
    assert_safe_restore_target,
    assert_sufficient_disk,
    check_db_media_consistency,
    is_production_data_path,
    media_checksum_map,
    media_inventory,
    structured_diag,
    verify_restored_database,
)
from hestia.storage import LocalStorage
from hestia.tenants import create_tenant

REPO = Path(__file__).resolve().parents[1]
RESTORE_SH = REPO / "scripts" / "restore.sh"
BACKUP_SH = REPO / "scripts" / "backup.sh"
DRILL_SH = REPO / "scripts" / "restore-drill.sh"


def _jpeg_bytes(size=(16, 12), color=(10, 20, 30)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color=color).save(buf, format="JPEG")
    return buf.getvalue()


def _seed_db_with_media(db_path: Path, media_dir: Path, *, name: str = "DR Studio") -> dict:
    media_dir.mkdir(parents=True, exist_ok=True)
    init_db(db_path)
    conn = connect(db_path)
    tenant = create_tenant(conn, name=name, shoot_type="wedding")
    g = create_gallery(conn, tenant_id=tenant["id"], title="DR Gallery", client_name="Client A")
    storage = LocalStorage(media_dir)
    img = add_image(
        conn,
        storage,
        tenant_id=tenant["id"],
        gallery_id=g["id"],
        filename="frame.jpg",
        fileobj=io.BytesIO(_jpeg_bytes()),
        content_type="image/jpeg",
    )
    assert img is not None
    assert publish_gallery(conn, tenant["id"], g["id"]) is True
    conn.commit()
    conn.close()
    return {
        "tenant_id": tenant["id"],
        "gallery_id": g["id"],
        "image_id": img["id"],
        "storage_key": img["storage_key"],
        "thumb_key": img.get("thumb_key"),
    }


def _quiesce_db(db_path: Path) -> None:
    """Checkpoint WAL and drop sidecars so restore.sh sees a stopped app."""
    if not db_path.is_file():
        return
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()
    for side in (f"{db_path}-wal", f"{db_path}-shm"):
        Path(side).unlink(missing_ok=True)


def _backup(data_dir: Path, backup_dir: Path) -> Path:
    backup_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "media").mkdir(parents=True, exist_ok=True)
    _quiesce_db(data_dir / "hestia.db")
    env = {
        **os.environ,
        "HESTIA_DATA_DIR": str(data_dir),
        "HESTIA_BACKUP_DIR": str(backup_dir),
        "HESTIA_BACKUP_KEEP": "5",
        "HESTIA_MEDIA_DIR": str(data_dir / "media"),
        "HESTIA_STORAGE_BACKEND": "local",
    }
    subprocess.run(["bash", str(BACKUP_SH)], cwd=REPO, env=env, check=True, capture_output=True)
    artifacts = sorted(backup_dir.glob("hestia-*.db.gz"))
    assert len(artifacts) >= 1
    return artifacts[-1]


def _restore(
    data_dir: Path,
    artifact: Path,
    *,
    backup_dir: Path | None = None,
    allow_production: bool = False,
    force: bool = False,
    manifest: Path | None = None,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "HESTIA_DATA_DIR": str(data_dir)}
    # Never inherit a production-restore override unless the test asks for it.
    env.pop("HESTIA_ALLOW_PRODUCTION_RESTORE", None)
    if allow_production:
        env["HESTIA_ALLOW_PRODUCTION_RESTORE"] = "1"
    if backup_dir is not None:
        env["HESTIA_BACKUP_DIR"] = str(backup_dir)
    if extra_env is not None:
        env.update(extra_env)
    args = ["bash", str(RESTORE_SH), str(artifact)]
    if force:
        args.append("--force")
    if allow_production:
        args.append("--allow-production")
    if manifest is not None:
        args.extend(["--manifest", str(manifest)])
    return subprocess.run(args, cwd=REPO, env=env, capture_output=True, text=True)


def _placeholder_manifest(artifact: Path) -> Path:
    """Readable sidecar that lets malformed DB fixtures reach their named early gate."""
    manifest = Path(f"{artifact}.manifest.json")
    manifest.write_text("{}\n", encoding="utf-8")
    return manifest


def _python_shim(tmp_path: Path, *, mode: str, sentinel: Path) -> dict[str, str]:
    """Intercept selected recovery CLI calls without adding production test hooks."""
    shim_dir = tmp_path / f"python-shim-{mode}"
    shim_dir.mkdir()
    shim = shim_dir / "python3"
    shim.write_text(
        f"""#!{sys.executable}
import os
from pathlib import Path
import sys
import time

args = sys.argv[1:]
mode = os.environ["HESTIA_TEST_SHIM_MODE"]
sentinel = Path(os.environ["HESTIA_TEST_SHIM_SENTINEL"])
is_candidate = args[:3] == ["-m", "hestia.recovery", "candidate-verify"]
if mode == "delay-boundary" and is_candidate and ".restore-candidate." in args[3]:
    sentinel.write_text("ready", encoding="utf-8")
    time.sleep(1.0)
elif mode == "delay-manifest" and args[:3] == ["-m", "hestia.recovery", "manifest-verify"]:
    sentinel.write_text("ready", encoding="utf-8")
    time.sleep(1.0)
elif mode == "delay-post-swap" and is_candidate and args[3].endswith("/hestia.db"):
    sentinel.write_text("ready", encoding="utf-8")
    time.sleep(1.0)
elif (
    mode == "delay-backup-snapshot"
    and len(args) == 3
    and args[0] == "-"
    and Path(args[1]).name == "hestia.db"
):
    sentinel.write_text("ready", encoding="utf-8")
    time.sleep(1.0)
elif (
    mode == "retarget-safety"
    and len(args) == 3
    and args[0] == "-"
    and Path(args[1]).name == "backups"
):
    safety = Path(args[1])
    safety.rename(safety.with_name("backups-pinned"))
    safety.mkdir()
    sentinel.write_text("ready", encoding="utf-8")
elif (
    mode in {"replace-after-boundary", "rename-after-boundary"}
    and is_candidate
    and ".restore-candidate." in args[3]
):
    import subprocess

    completed = subprocess.run(
        [os.environ["HESTIA_REAL_PYTHON"], *args],
        pass_fds=(6, 7, 8, 9),
    )
    if completed.returncode == 0:
        candidate = Path(args[3])
        if mode == "replace-after-boundary":
            candidate.unlink(missing_ok=True)
        else:
            candidate.rename(candidate.with_name(f"{{candidate.name}}.moved"))
        candidate.write_bytes(b"pathname replacement after successful boundary check")
        sentinel.write_text("ready", encoding="utf-8")
    raise SystemExit(completed.returncode)
elif mode == "fail-post-swap" and is_candidate and args[3].endswith("/hestia.db"):
    print("injected post-swap verification failure", file=sys.stderr)
    raise SystemExit(86)
os.execv(os.environ["HESTIA_REAL_PYTHON"], [os.environ["HESTIA_REAL_PYTHON"], *args])
""",
        encoding="utf-8",
    )
    shim.chmod(0o755)
    return {
        "PATH": f"{shim_dir}{os.pathsep}{os.environ['PATH']}",
        "HESTIA_REAL_PYTHON": sys.executable,
        "HESTIA_TEST_SHIM_MODE": mode,
        "HESTIA_TEST_SHIM_SENTINEL": str(sentinel),
    }


def _command_shim(
    tmp_path: Path,
    *,
    command: str,
    body: str,
    extra_env: dict[str, str] | None = None,
) -> dict[str, str]:
    """Install one disposable command ahead of the real tools on PATH."""
    shim_dir = tmp_path / f"{command}-shim"
    shim_dir.mkdir()
    shim = shim_dir / command
    shim.write_text(
        "#!/usr/bin/env bash\nset -eu\n" + body.rstrip() + "\n",
        encoding="utf-8",
    )
    shim.chmod(0o755)
    return {
        "PATH": f"{shim_dir}{os.pathsep}{os.environ['PATH']}",
        **(extra_env or {}),
    }


def _wait_for(path: Path, *, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists():
            return
        time.sleep(0.02)
    raise AssertionError(f"timed out waiting for {path}")


def _start_restore(
    data_dir: Path,
    artifact: Path,
    *,
    extra_env: dict[str, str],
) -> subprocess.Popen[str]:
    env = {**os.environ, "HESTIA_DATA_DIR": str(data_dir), **extra_env}
    env.pop("HESTIA_ALLOW_PRODUCTION_RESTORE", None)
    return subprocess.Popen(
        ["bash", str(RESTORE_SH), str(artifact)],
        cwd=REPO,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )


# ── production path refusal ─────────────────────────────────────────────────


def test_is_production_data_path_flags_default_and_deploy_paths(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "data").mkdir()
    assert is_production_data_path(tmp_path / "data") is True
    assert is_production_data_path(Path("/srv/hestia/data")) is True
    assert is_production_data_path(Path("/data")) is True
    # Layout …/hestia/data even when cwd is elsewhere (bare-metal style).
    nest = tmp_path / "opt" / "hestia" / "data"
    nest.mkdir(parents=True)
    assert is_production_data_path(nest) is True
    scratch = tmp_path / "scratch-restore"
    scratch.mkdir()
    assert is_production_data_path(scratch) is False
    # A directory merely named data under an unrelated parent is not production
    # unless it is the cwd default ./data (already covered above).
    other = tmp_path / "uploads" / "data"
    other.mkdir(parents=True)
    assert is_production_data_path(other) is False


def test_symlink_to_production_data_is_refused(tmp_path, monkeypatch):
    """Canonical resolve: scratch-looking symlink whose target is ./data must refuse."""
    monkeypatch.chdir(tmp_path)
    prod = tmp_path / "data"
    prod.mkdir()
    link = tmp_path / "looks-like-scratch"
    link.symlink_to(prod)
    assert is_production_data_path(link) is True
    with pytest.raises(RecoveryError, match="production"):
        assert_safe_restore_target(link)
    # Override still works on the resolved production path.
    assert assert_safe_restore_target(link, allow_production=True) == prod.resolve()


def test_assert_safe_restore_target_refuses_without_override(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    data = tmp_path / "data"
    data.mkdir()
    with pytest.raises(RecoveryError, match="production"):
        assert_safe_restore_target(data)
    # Explicit override is the only way through.
    assert assert_safe_restore_target(data, allow_production=True) == data.resolve()


def test_restore_sh_refuses_repo_data_dir(tmp_path, monkeypatch):
    """scripts/restore.sh must not accept HESTIA_DATA_DIR=./data without override."""
    monkeypatch.chdir(REPO)
    source = tmp_path / "src"
    source.mkdir()
    init_db(source / "hestia.db")
    conn = connect(source / "hestia.db")
    create_tenant(conn, name="Only DB", shoot_type="other")
    conn.commit()
    conn.close()
    artifact = _backup(source, tmp_path / "bak")
    # Point at the real repo ./data path — must refuse.
    result = _restore(REPO / "data", artifact)
    assert result.returncode != 0
    combined = result.stdout + result.stderr
    assert "refusing" in combined.lower() or "production" in combined.lower()
    # Live repo DB (if any) must still be the same file that was there — we never
    # require it to exist; we only require we did not write a new hestia.db via restore.
    # Prove refusal by checking no pre-restore safety copy was created under data/backups
    # for this run with our stamp pattern is hard; instead: exit non-zero is enough plus
    # the error text. Also: a missing backup file is a different code path tested below.


def test_restore_rejects_retargetable_data_dir_symlink(tmp_path):
    source = tmp_path / "source"
    _seed_target_with_tenant(source, name="Recovery Source")
    artifact = _backup(source, tmp_path / "backups")
    actual_target = tmp_path / "actual-target"
    before = _seed_target_with_tenant(actual_target)
    alias = tmp_path / "retargetable-alias"
    alias.symlink_to(actual_target, target_is_directory=True)

    result = _restore(alias, artifact)

    assert result.returncode != 0
    assert "symlinked restore data dir" in (result.stdout + result.stderr)
    assert (actual_target / "hestia.db").read_bytes() == before
    assert not list((actual_target / "backups").glob("pre-restore-*.db"))


# ── happy path verification ─────────────────────────────────────────────────


def test_verify_restored_database_success_with_media(tmp_path):
    data = tmp_path / "data"
    media = data / "media"
    seed = _seed_db_with_media(data / "hestia.db", media)
    artifact = _backup(data, tmp_path / "bak")
    # Restore into a different scratch tree that had different tenants.
    target = tmp_path / "target"
    target.mkdir()
    init_db(target / "hestia.db")
    conn = connect(target / "hestia.db")
    create_tenant(conn, name="Will Be Replaced", shoot_type="other")
    conn.commit()
    conn.close()
    media_dst = target / "media"
    shutil.copytree(media, media_dst)
    _quiesce_db(target / "hestia.db")
    # HESTIA_BACKUP_DIR off to the side must NOT receive the pre-restore copy —
    # safety stays same-FS under target/backups.
    offbox = tmp_path / "offbox-archives"
    offbox.mkdir()
    result = _restore(target, artifact, backup_dir=offbox)
    assert result.returncode == 0, result.stderr
    safety_copies = list((target / "backups").glob("pre-restore-*.db"))
    assert len(safety_copies) == 1, safety_copies
    assert list(offbox.glob("pre-restore-*.db")) == []
    report = verify_restored_database(
        target / "hestia.db",
        media_dir=media_dst,
        backup_path=artifact,
        require_media=True,
        measurement_kind="synthetic_scratch_drill",
    )
    assert report.ok is True, report.failures
    assert report.integrity_check == "ok"
    assert report.tenant_count >= 1
    assert report.image_count >= 1
    assert report.consistency is not None and report.consistency.ok
    assert report.consistency.missing_blobs == []
    assert seed["storage_key"] not in report.consistency.missing_blobs
    assert report.representative_gallery is not None
    assert report.representative_gallery["first_blob_present"] is True
    for banned in ("access_token", "email", "client_name", "password"):
        assert banned not in report.representative_gallery
    assert report.rpo_seconds is not None
    assert report.elapsed_ms >= 0
    assert report.correlation_id
    assert report.measurement_kind == "synthetic_scratch_drill"
    assert "incident" in report.timing_disclaimer.lower()


def test_media_inventory_and_consistency_detect_missing_and_orphan(tmp_path):
    data = tmp_path / "data"
    media = data / "media"
    seed = _seed_db_with_media(data / "hestia.db", media)
    conn = connect(data / "hestia.db")
    # Missing blob: delete the original file but leave the DB row.
    (media / seed["storage_key"]).unlink()
    report = check_db_media_consistency(conn, media)
    assert report.ok is False
    assert seed["storage_key"] in report.missing_blobs
    # Orphan: put an unexpected file on disk.
    orphan = media / "orphan-file.bin"
    orphan.parent.mkdir(parents=True, exist_ok=True)
    orphan.write_bytes(b"not-in-db")
    report2 = check_db_media_consistency(conn, media)
    assert any(p.endswith("orphan-file.bin") for p in report2.orphan_blobs)
    # Orphans alone do not make ok=False when blobs still missing — still false.
    assert report2.ok is False
    conn.close()
    inv = media_inventory(media)
    assert any(b.relative_path.endswith("orphan-file.bin") for b in inv)
    assert all(len(b.sha256) == 64 for b in inv)


def test_size_mismatch_is_reported(tmp_path):
    data = tmp_path / "data"
    media = data / "media"
    seed = _seed_db_with_media(data / "hestia.db", media)
    # Truncate the blob so size disagrees with images.bytes.
    path = media / seed["storage_key"]
    path.write_bytes(b"x")
    conn = connect(data / "hestia.db")
    report = check_db_media_consistency(conn, media)
    conn.close()
    assert report.ok is False
    assert report.size_mismatches
    assert report.size_mismatches[0]["storage_key"] == seed["storage_key"]


# ── failure modes: missing / corrupt / interrupted / schema / disk ──────────


def test_restore_missing_backup_leaves_target_untouched(tmp_path):
    target = tmp_path / "target"
    target.mkdir()
    db = target / "hestia.db"
    init_db(db)
    conn = connect(db)
    create_tenant(conn, name="Pre-existing", shoot_type="other")
    conn.commit()
    conn.close()
    before = db.read_bytes()
    result = _restore(target, tmp_path / "no-such-backup.db.gz")
    assert result.returncode != 0
    assert "no backup" in (result.stderr + result.stdout).lower()
    assert db.read_bytes() == before


def test_restore_corrupt_gzip_leaves_target_untouched(tmp_path):
    target = tmp_path / "target"
    target.mkdir()
    db = target / "hestia.db"
    init_db(db)
    conn = connect(db)
    create_tenant(conn, name="Pre-existing", shoot_type="other")
    conn.commit()
    conn.close()
    _quiesce_db(db)
    before = db.read_bytes()
    bogus = tmp_path / "bad.db.gz"
    bogus.write_bytes(b"not-a-gzip-stream-at-all")
    _placeholder_manifest(bogus)
    result = _restore(target, bogus)
    assert result.returncode != 0
    combined = result.stdout + result.stderr
    assert "failed to decompress backup" in combined
    assert db.read_bytes() == before
    # No half-applied main DB rename.
    assert not list(target.glob("pre-restore-*.db"))


def test_restore_corrupt_sqlite_payload_leaves_target_untouched(tmp_path):
    target = tmp_path / "target"
    target.mkdir()
    db = target / "hestia.db"
    init_db(db)
    conn = connect(db)
    create_tenant(conn, name="Pre-existing", shoot_type="other")
    conn.commit()
    conn.close()
    _quiesce_db(db)
    before = db.read_bytes()
    # Valid gzip wrapping non-SQLite garbage → integrity_check fails.
    artifact = tmp_path / "garbage.db.gz"
    with gzip.open(artifact, "wb") as fh:
        fh.write(b"SQLite format 3\x00this is not a real database payload" + b"\x00" * 200)
    _placeholder_manifest(artifact)
    result = _restore(target, artifact)
    assert result.returncode != 0
    combined = result.stdout + result.stderr
    assert "backup failed integrity/schema gate" in combined
    assert db.read_bytes() == before


def _seed_target_with_tenant(target: Path, name: str = "Pre-existing") -> bytes:
    target.mkdir(parents=True, exist_ok=True)
    (target / "media").mkdir(parents=True, exist_ok=True)
    db = target / "hestia.db"
    init_db(db)
    conn = connect(db)
    create_tenant(conn, name=name, shoot_type="other")
    conn.commit()
    conn.close()
    _quiesce_db(db)
    return db.read_bytes()


def test_missing_media_after_unpack_removes_owned_candidate(tmp_path):
    source = tmp_path / "source"
    _seed_target_with_tenant(source, name="Recovery Source")
    artifact = _backup(source, tmp_path / "backups")
    target = tmp_path / "target"
    before = _seed_target_with_tenant(target, name="Original Target")
    (target / "media").rmdir()

    result = _restore(target, artifact)

    assert result.returncode != 0
    assert "recovery media directory missing" in (result.stdout + result.stderr)
    assert (target / "hestia.db").read_bytes() == before
    assert not list(target.glob(".restore-candidate.*"))


def test_candidate_initialization_failure_removes_owned_candidate(tmp_path):
    source = tmp_path / "source"
    _seed_target_with_tenant(source, name="Recovery Source")
    artifact = _backup(source, tmp_path / "backups")
    target = tmp_path / "target"
    before = _seed_target_with_tenant(target, name="Original Target")
    extra_env = _command_shim(tmp_path, command="date", body="exit 7")

    result = _restore(target, artifact, extra_env=extra_env)

    assert result.returncode != 0
    assert (target / "hestia.db").read_bytes() == before
    assert not list(target.glob(".restore-candidate.*"))


def test_restore_empty_gzip_leaves_target_byte_identical(tmp_path):
    """Empty .db.gz must not replace the live DB (integrity_check alone would pass 0-byte unpack)."""
    target = tmp_path / "target"
    safety = tmp_path / "safety"
    before = _seed_target_with_tenant(target)
    empty_gz = tmp_path / "empty.db.gz"
    with gzip.open(empty_gz, "wb") as fh:
        fh.write(b"")
    _placeholder_manifest(empty_gz)
    result = _restore(target, empty_gz, backup_dir=safety)
    assert result.returncode != 0, result.stdout + result.stderr
    assert "empty backup file" in (result.stdout + result.stderr)
    assert (target / "hestia.db").read_bytes() == before
    assert not list(safety.glob("pre-restore-*.db"))
    # Gate failed early — no interrupted-restore marker and no safety move.
    assert not list(target.glob(".restore-in-progress.*"))
    assert (
        not list((target / "backups").glob("pre-restore-*.db"))
        if (target / "backups").exists()
        else True
    )


def test_restore_empty_raw_db_leaves_target_byte_identical(tmp_path):
    target = tmp_path / "target"
    safety = tmp_path / "safety"
    before = _seed_target_with_tenant(target)
    empty_db = tmp_path / "empty.db"
    empty_db.write_bytes(b"")
    _placeholder_manifest(empty_db)
    result = _restore(target, empty_db, backup_dir=safety)
    assert result.returncode != 0, result.stdout + result.stderr
    assert "empty backup file" in (result.stdout + result.stderr)
    assert (target / "hestia.db").read_bytes() == before
    assert not list(safety.glob("pre-restore-*.db"))
    assert not list(target.glob(".restore-in-progress.*"))


def test_restore_non_hestia_sqlite_leaves_target_byte_identical(tmp_path):
    """A pristine SQLite file passes PRAGMA integrity_check but has no schema_migrations."""
    target = tmp_path / "target"
    before = _seed_target_with_tenant(target)
    foreign = tmp_path / "foreign.db"
    conn = sqlite3.connect(foreign)
    conn.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT)")
    conn.execute("INSERT INTO notes (body) VALUES ('not hestia')")
    conn.commit()
    conn.close()
    # Confirm the trap: integrity is ok, but gate must still refuse.
    assert sqlite3.connect(foreign).execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    with pytest.raises(RecoveryError, match="schema_migrations"):
        assert_restorable_backup(foreign)

    artifact = tmp_path / "foreign.db.gz"
    with gzip.open(artifact, "wb") as fh:
        fh.write(foreign.read_bytes())
    _placeholder_manifest(artifact)
    result = _restore(target, artifact, backup_dir=tmp_path / "safety")
    assert result.returncode != 0, result.stdout + result.stderr
    combined = (result.stdout + result.stderr).lower()
    assert "schema_migrations" in combined
    assert (target / "hestia.db").read_bytes() == before
    assert not list((tmp_path / "safety").glob("pre-restore-*.db"))


def test_restore_rechecks_candidate_after_manifest_validation(tmp_path):
    source = tmp_path / "source"
    _seed_target_with_tenant(source, name="Recovery Source")
    artifact = _backup(source, tmp_path / "backups")
    target = tmp_path / "target"
    before = _seed_target_with_tenant(target)
    sentinel = tmp_path / "boundary-ready"
    extra_env = _python_shim(tmp_path, mode="delay-boundary", sentinel=sentinel)
    process = _start_restore(target, artifact, extra_env=extra_env)
    _wait_for(sentinel)
    candidates = list(target.glob(".restore-candidate.*.db"))
    assert len(candidates) == 1
    candidates[0].write_bytes(b"tampered after manifest verification")

    output, _ = process.communicate(timeout=10)

    assert process.returncode != 0
    assert "identity_changed" in output or "checksum_mismatch" in output
    assert (target / "hestia.db").read_bytes() == before
    assert not list((target / "backups").glob("pre-restore-*.db"))


def test_restore_lock_refuses_concurrent_operation(tmp_path):
    source = tmp_path / "source"
    _seed_target_with_tenant(source, name="Recovery Source")
    artifact = _backup(source, tmp_path / "backups")
    target = tmp_path / "target"
    _seed_target_with_tenant(target)
    sentinel = tmp_path / "manifest-running"
    extra_env = _python_shim(tmp_path, mode="delay-manifest", sentinel=sentinel)
    first = _start_restore(target, artifact, extra_env=extra_env)
    _wait_for(sentinel)

    second = _restore(target, artifact)
    first_output, _ = first.communicate(timeout=10)

    assert second.returncode != 0
    assert "another restore holds the target lock" in (second.stdout + second.stderr)
    assert first.returncode == 0, first_output
    assert len(list((target / "backups").glob("pre-restore-*.db"))) == 1


def test_backup_lock_serializes_publication_and_cleanup(tmp_path):
    source = tmp_path / "source"
    _seed_db_with_media(source / "hestia.db", source / "media")
    _quiesce_db(source / "hestia.db")
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()
    sentinel = tmp_path / "backup-snapshot-running"
    shim_env = _python_shim(
        tmp_path,
        mode="delay-backup-snapshot",
        sentinel=sentinel,
    )
    base_env = {
        **os.environ,
        "HESTIA_DATA_DIR": str(source),
        "HESTIA_BACKUP_DIR": str(backup_dir),
        "HESTIA_BACKUP_KEEP": "5",
        "HESTIA_MEDIA_DIR": str(source / "media"),
        "HESTIA_STORAGE_BACKEND": "local",
    }
    first = subprocess.Popen(
        ["bash", str(BACKUP_SH)],
        cwd=REPO,
        env={**base_env, **shim_env},
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    _wait_for(sentinel)

    second = subprocess.run(
        ["bash", str(BACKUP_SH)],
        cwd=REPO,
        env=base_env,
        capture_output=True,
        text=True,
    )
    first_output, _ = first.communicate(timeout=10)

    assert second.returncode != 0
    assert "another backup holds the output lock" in (second.stdout + second.stderr)
    assert first.returncode == 0, first_output
    artifacts = list(backup_dir.glob("hestia-*.db.gz"))
    assert len(artifacts) == 1
    assert Path(f"{artifacts[0]}.manifest.json").is_file()


def test_backup_refuses_configured_output_directory_drift(tmp_path):
    source = tmp_path / "source"
    _seed_db_with_media(source / "hestia.db", source / "media")
    _quiesce_db(source / "hestia.db")
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()
    renamed_dir = tmp_path / "backups-pinned"
    sentinel = tmp_path / "backup-snapshot-running"
    shim_env = _python_shim(
        tmp_path,
        mode="delay-backup-snapshot",
        sentinel=sentinel,
    )
    env = {
        **os.environ,
        **shim_env,
        "HESTIA_DATA_DIR": str(source),
        "HESTIA_BACKUP_DIR": str(backup_dir),
        "HESTIA_BACKUP_KEEP": "5",
        "HESTIA_MEDIA_DIR": str(source / "media"),
        "HESTIA_STORAGE_BACKEND": "local",
    }
    process = subprocess.Popen(
        ["bash", str(BACKUP_SH)],
        cwd=REPO,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    _wait_for(sentinel)
    backup_dir.rename(renamed_dir)
    backup_dir.mkdir()

    output, _ = process.communicate(timeout=10)

    assert process.returncode != 0
    assert "output directory inode/path drift" in output
    assert not list(backup_dir.iterdir())
    assert not list(renamed_dir.glob("hestia-*.db.gz"))
    assert not list(renamed_dir.glob("*.tmp"))


def test_restore_rejects_safety_directory_retarget_after_open(tmp_path):
    source = tmp_path / "source"
    _seed_target_with_tenant(source, name="Recovery Source")
    artifact = _backup(source, tmp_path / "backups")
    target = tmp_path / "target"
    before = _seed_target_with_tenant(target)
    sentinel = tmp_path / "safety-retargeted"
    extra_env = _python_shim(tmp_path, mode="retarget-safety", sentinel=sentinel)

    result = _restore(target, artifact, extra_env=extra_env)

    assert result.returncode != 0
    assert sentinel.is_file()
    assert "safety directory changed" in (result.stdout + result.stderr)
    assert (target / "hestia.db").read_bytes() == before
    assert not list((target / "backups-pinned").glob("pre-restore-*.db"))


def test_media_drift_after_initial_manifest_gate_rolls_back(tmp_path):
    source = tmp_path / "source"
    seed = _seed_db_with_media(source / "hestia.db", source / "media")
    artifact = _backup(source, tmp_path / "backups")
    target = tmp_path / "target"
    before = _seed_target_with_tenant(target)
    shutil.copytree(source / "media", target / "media", dirs_exist_ok=True)
    sentinel = tmp_path / "boundary-ready-for-media-drift"
    extra_env = _python_shim(tmp_path, mode="delay-boundary", sentinel=sentinel)
    process = _start_restore(target, artifact, extra_env=extra_env)
    _wait_for(sentinel)
    (target / "media" / seed["storage_key"]).unlink()

    output, _ = process.communicate(timeout=10)

    assert process.returncode != 0
    assert "media" in output.lower()
    assert (target / "hestia.db").read_bytes() == before
    assert "phase=rolled-back" in next(target.glob(".restore-in-progress.*")).read_text(
        encoding="utf-8"
    )


def test_sigterm_after_install_rolls_back_unverified_database(tmp_path):
    source = tmp_path / "source"
    _seed_target_with_tenant(source, name="Recovery Source")
    artifact = _backup(source, tmp_path / "backups")
    target = tmp_path / "target"
    before = _seed_target_with_tenant(target, name="Original Target")
    sentinel = tmp_path / "post-swap-running"
    extra_env = _python_shim(tmp_path, mode="delay-post-swap", sentinel=sentinel)
    process = _start_restore(target, artifact, extra_env=extra_env)
    _wait_for(sentinel)
    process.terminate()

    output, _ = process.communicate(timeout=10)

    assert process.returncode != 0
    assert "previous database rolled back" in output
    assert (target / "hestia.db").read_bytes() == before
    marker = next(target.glob(".restore-in-progress.*"))
    marker_text = marker.read_text(encoding="utf-8")
    assert "phase=rolled-back" in marker_text
    assert "reason=signal-term" in marker_text


def test_sigterm_after_commit_boundary_never_rolls_back_verified_database(tmp_path):
    source = tmp_path / "source"
    _seed_target_with_tenant(source, name="Recovery Source")
    artifact = _backup(source, tmp_path / "backups")
    target = tmp_path / "target"
    _seed_target_with_tenant(target, name="Original Target")
    sentinel = tmp_path / "marker-delete-started"
    real_rm = shutil.which("rm")
    assert real_rm is not None
    extra_env = _command_shim(
        tmp_path,
        command="rm",
        body="""
for arg in "$@"; do
  case "$arg" in
    *".restore-in-progress."*)
      : > "$HESTIA_TEST_SHIM_SENTINEL"
      sleep 1
      ;;
  esac
done
exec "$HESTIA_REAL_RM" "$@"
""",
        extra_env={
            "HESTIA_REAL_RM": real_rm,
            "HESTIA_TEST_SHIM_SENTINEL": str(sentinel),
        },
    )
    process = _start_restore(target, artifact, extra_env=extra_env)
    _wait_for(sentinel)
    process.terminate()

    output, _ = process.communicate(timeout=10)

    assert process.returncode != 0
    assert "previous database rolled back" not in output
    names = {
        row[0] for row in sqlite3.connect(target / "hestia.db").execute("SELECT name FROM tenants")
    }
    assert names == {"Recovery Source"}


def test_tampered_safety_copy_cannot_report_successful_rollback(tmp_path):
    source = tmp_path / "source"
    _seed_target_with_tenant(source, name="Recovery Source")
    artifact = _backup(source, tmp_path / "backups")
    target = tmp_path / "target"
    _seed_target_with_tenant(target, name="Original Target")
    sentinel = tmp_path / "post-swap-running"
    extra_env = _python_shim(tmp_path, mode="delay-post-swap", sentinel=sentinel)
    process = _start_restore(target, artifact, extra_env=extra_env)
    _wait_for(sentinel)
    safety = next((target / "backups").glob("pre-restore-*.db"))
    safety.write_bytes(b"tampered rollback bytes")
    process.terminate()

    output, _ = process.communicate(timeout=10)

    assert process.returncode != 0
    assert "previous database rolled back" not in output
    assert "automatic restore rollback failed" in output
    assert not (target / "hestia.db").exists()
    marker = next(target.glob(".restore-in-progress.*"))
    assert "phase=rollback-failed" in marker.read_text(encoding="utf-8")


def test_candidate_path_replacement_after_boundary_rolls_back(tmp_path):
    source = tmp_path / "source"
    _seed_target_with_tenant(source, name="Pinned Recovery Source")
    artifact = _backup(source, tmp_path / "backups")
    target = tmp_path / "target"
    before = _seed_target_with_tenant(target, name="Original Target")
    sentinel = tmp_path / "candidate-path-replaced"
    extra_env = _python_shim(
        tmp_path,
        mode="replace-after-boundary",
        sentinel=sentinel,
    )

    result = _restore(target, artifact, extra_env=extra_env)

    assert result.returncode != 0
    assert sentinel.is_file()
    assert "exact restore candidate install refused" in result.stderr
    assert (target / "hestia.db").read_bytes() == before
    evidence = list(target.glob(".restore-candidate.*.db"))
    assert len(evidence) == 1
    assert evidence[0].read_bytes() == b"pathname replacement after successful boundary check"
    marker = next(target.glob(".restore-in-progress.*"))
    assert "phase=rolled-back" in marker.read_text(encoding="utf-8")


def test_candidate_rename_and_replacement_preserves_evidence_and_rolls_back(tmp_path):
    source = tmp_path / "source"
    _seed_target_with_tenant(source, name="Recovery Source")
    artifact = _backup(source, tmp_path / "backups")
    target = tmp_path / "target"
    before = _seed_target_with_tenant(target, name="Original Target")
    sentinel = tmp_path / "candidate-renamed-and-replaced"
    extra_env = _python_shim(
        tmp_path,
        mode="rename-after-boundary",
        sentinel=sentinel,
    )

    result = _restore(target, artifact, extra_env=extra_env)

    assert result.returncode != 0
    assert sentinel.is_file()
    assert "path_drift_after_boundary" in result.stderr
    assert "preserving evidence" in result.stderr
    assert (target / "hestia.db").read_bytes() == before
    evidence = list(target.glob(".restore-candidate.*"))
    assert len(evidence) == 2
    assert any(path.suffix == ".moved" for path in evidence)
    assert any(
        path.read_bytes() == b"pathname replacement after successful boundary check"
        for path in evidence
    )
    marker = next(target.glob(".restore-in-progress.*"))
    assert "phase=rolled-back" in marker.read_text(encoding="utf-8")


def test_no_prior_database_post_swap_failure_is_labeled_accurately(tmp_path):
    source = tmp_path / "source"
    _seed_target_with_tenant(source, name="Recovery Source")
    artifact = _backup(source, tmp_path / "backups")
    target = tmp_path / "empty-target"
    target.mkdir()
    shutil.copytree(source / "media", target / "media")
    sentinel = tmp_path / "unused-post-swap"
    extra_env = _python_shim(tmp_path, mode="fail-post-swap", sentinel=sentinel)

    result = _restore(target, artifact, extra_env=extra_env)

    assert result.returncode != 0
    assert not (target / "hestia.db").exists()
    marker = next(target.glob(".restore-in-progress.*"))
    assert "phase=post-swap-aborted" in marker.read_text(encoding="utf-8")


def test_post_swap_verification_failure_rolls_back_previous_db(tmp_path):
    source = tmp_path / "source"
    _seed_target_with_tenant(source, name="Recovery Source")
    artifact = _backup(source, tmp_path / "backups")
    target = tmp_path / "target"
    before = _seed_target_with_tenant(target, name="Original Target")
    sentinel = tmp_path / "unused-post-swap"
    extra_env = _python_shim(tmp_path, mode="fail-post-swap", sentinel=sentinel)

    result = _restore(target, artifact, extra_env=extra_env)

    combined = result.stdout + result.stderr
    assert result.returncode != 0
    assert "injected post-swap verification failure" in combined
    assert "previous database rolled back" in combined
    assert (target / "hestia.db").read_bytes() == before
    assert len(list((target / "backups").glob("pre-restore-*.db"))) == 1
    markers = list(target.glob(".restore-in-progress.*"))
    assert len(markers) == 1
    assert "phase=rolled-back" in markers[0].read_text(encoding="utf-8")


def test_same_stamp_restores_never_overwrite_safety_copy(tmp_path):
    source = tmp_path / "source"
    _seed_target_with_tenant(source, name="Recovery Source")
    artifact = _backup(source, tmp_path / "backups")
    target = tmp_path / "target"
    before = _seed_target_with_tenant(target, name="Original Target")
    date_dir = tmp_path / "fixed-date-bin"
    date_dir.mkdir()
    date_shim = date_dir / "date"
    date_shim.write_text(
        f"""#!{sys.executable}
import os
import sys
if sys.argv[1:] == ["+%Y%m%d-%H%M%S"]:
    print("20000101-000000")
else:
    os.execv("/usr/bin/date", ["date", *sys.argv[1:]])
""",
        encoding="utf-8",
    )
    date_shim.chmod(0o755)
    extra_env = {"PATH": f"{date_dir}{os.pathsep}{os.environ['PATH']}"}

    first = _restore(target, artifact, extra_env=extra_env)
    assert first.returncode == 0, first.stdout + first.stderr
    first_safety = list((target / "backups").glob("pre-restore-20000101-000000-*.db"))
    assert len(first_safety) == 1
    assert first_safety[0].read_bytes() == before
    _quiesce_db(target / "hestia.db")

    second = _restore(target, artifact, extra_env=extra_env)

    assert second.returncode == 0, second.stdout + second.stderr
    all_safety = list((target / "backups").glob("pre-restore-20000101-000000-*.db"))
    assert len(all_safety) == 2
    assert first_safety[0].read_bytes() == before


def test_backup_rotation_removes_orphan_final_manifest(tmp_path):
    source = tmp_path / "source"
    _seed_target_with_tenant(source, name="Recovery Source")
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()
    orphan = backup_dir / "hestia-orphan.db.gz.manifest.json"
    orphan.write_text("{}\n", encoding="utf-8")

    _backup(source, backup_dir)

    assert not orphan.exists()


def test_backup_refuses_unsupported_schema_without_publishing_artifact(tmp_path):
    """A future ledger must not become a manifest-backed recovery artifact."""
    target = tmp_path / "target"
    before = _seed_target_with_tenant(target)

    source = tmp_path / "src"
    source.mkdir()
    init_db(source / "hestia.db")
    conn = connect(source / "hestia.db")
    create_tenant(conn, name="Future Schema", shoot_type="other")
    conn.execute(
        "INSERT INTO schema_migrations (version, name) VALUES (?, ?)",
        ("9999", "9999_from_the_future"),
    )
    conn.commit()
    conn.close()
    # The full-ledger gate rejects this row even if a later implementation stops
    # relying on lexicographic MAX(version).
    backup_dir = tmp_path / "bak"
    backup_dir.mkdir()
    (source / "media").mkdir()
    env = {
        **os.environ,
        "HESTIA_DATA_DIR": str(source),
        "HESTIA_MEDIA_DIR": str(source / "media"),
        "HESTIA_BACKUP_DIR": str(backup_dir),
        "HESTIA_STORAGE_BACKEND": "local",
    }
    result = subprocess.run(
        ["bash", str(BACKUP_SH)],
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0, result.stdout + result.stderr
    assert "unsupported" in (result.stdout + result.stderr).lower()
    assert (target / "hestia.db").read_bytes() == before
    assert not list(backup_dir.glob("hestia-*.db.gz"))
    assert not list(backup_dir.glob("hestia-*.manifest.json"))


def test_verify_refuses_unsupported_schema_version(tmp_path):
    db = tmp_path / "hestia.db"
    init_db(db)
    conn = connect(db)
    create_tenant(conn, name="Schema Canary", shoot_type="other")
    # Inject a future migration version the running code does not ship.
    conn.execute(
        "INSERT INTO schema_migrations (version, name) VALUES (?, ?)",
        ("9999", "9999_from_the_future"),
    )
    conn.commit()
    conn.close()
    report = verify_restored_database(db)
    assert report.ok is False
    assert any("unsupported schema" in f for f in report.failures)


@pytest.mark.parametrize(
    ("mutation", "expected"),
    [
        ("unknown-lower-version", "unsupported schema"),
        ("missing-intermediate-version", "ledger gap"),
        ("migration-name-drift", "name mismatch"),
    ],
)
def test_restore_gate_validates_complete_migration_ledger(tmp_path, mutation, expected):
    db = tmp_path / "hestia.db"
    init_db(db)
    conn = connect(db)
    if mutation == "unknown-lower-version":
        conn.execute(
            "INSERT INTO schema_migrations (version, name) VALUES (?, ?)",
            ("0000", "0000_unknown_rogue_migration"),
        )
    elif mutation == "missing-intermediate-version":
        conn.execute("DELETE FROM schema_migrations WHERE version = '0030'")
    else:
        conn.execute(
            "UPDATE schema_migrations SET name = ? WHERE version = '0030'",
            ("0030_wrong_name",),
        )
    conn.commit()
    conn.close()

    with pytest.raises(RecoveryError, match=expected):
        assert_restorable_backup(db)


def test_checksum_mismatch_fails_consistency(tmp_path):
    data = tmp_path / "data"
    media = data / "media"
    seed = _seed_db_with_media(data / "hestia.db", media)
    expected = media_checksum_map(media)
    # Tamper with the blob without changing size so only checksum catches it.
    path = media / seed["storage_key"]
    original = path.read_bytes()
    assert len(original) > 8
    path.write_bytes(b"\x00" * len(original))
    conn = connect(data / "hestia.db")
    # Size may still match images.bytes if we preserved length.
    report = check_db_media_consistency(conn, media, checksum=True, expected_checksums=expected)
    conn.close()
    assert report.ok is False
    assert report.checksum_mismatches
    assert report.checksum_mismatches[0]["storage_key"] == seed["storage_key"]
    assert report.checksum_mismatches[0]["actual_sha256"] != expected[seed["storage_key"]]


def test_checksum_true_requires_expected_map(tmp_path):
    data = tmp_path / "data"
    media = data / "media"
    _seed_db_with_media(data / "hestia.db", media)
    conn = connect(data / "hestia.db")
    with pytest.raises(ValueError, match="expected_checksums"):
        check_db_media_consistency(conn, media, checksum=True)
    conn.close()


def test_assert_restorable_backup_accepts_real_hestia_db(tmp_path):
    db = tmp_path / "hestia.db"
    init_db(db)
    conn = connect(db)
    create_tenant(conn, name="Good", shoot_type="other")
    conn.commit()
    conn.close()
    version = assert_restorable_backup(db)
    assert version is not None
    assert version.isdigit() or version  # non-empty supported version


def test_interrupted_restore_marker_and_live_db_intact(tmp_path):
    """A prior operation's unique marker is never overwritten by a later restore."""
    target = tmp_path / "target"
    target.mkdir()
    db = target / "hestia.db"
    init_db(db)
    conn = connect(db)
    create_tenant(conn, name="Live Before Crash", shoot_type="other")
    conn.commit()
    conn.close()
    before = db.read_bytes()
    stale_marker = target / ".restore-in-progress.stale"
    stale_marker.write_text("correlation_id=deadbeef\nstamp=interrupted\n", encoding="utf-8")
    (target / ".restore-candidate.stale.db").write_bytes(b"partial")
    assert stale_marker.is_file()
    assert db.read_bytes() == before
    # A later restore clears only its own marker and preserves prior forensic evidence.
    source = tmp_path / "src"
    source.mkdir()
    _seed_db_with_media(source / "hestia.db", source / "media", name="After Repair")
    artifact = _backup(source, tmp_path / "bak")
    shutil.copytree(source / "media", target / "media", dirs_exist_ok=True)
    _quiesce_db(target / "hestia.db")
    result = _restore(target, artifact, backup_dir=tmp_path / "safety")
    assert result.returncode == 0, result.stderr
    assert list(target.glob(".restore-in-progress.*")) == [stale_marker]
    names = {r[0] for r in sqlite3.connect(db).execute("SELECT name FROM tenants")}
    assert names == {"After Repair"}


def test_assert_sufficient_disk_fails_loud_when_injected(tmp_path):
    with pytest.raises(RecoveryError, match="insufficient disk"):
        assert_sufficient_disk(tmp_path, need_bytes=10**12, free_bytes=100)
    # Real free space on tmp should exceed a tiny need.
    free = assert_sufficient_disk(tmp_path, need_bytes=1)
    assert free >= 1


def test_structured_diag_is_privacy_safe_and_has_correlation():
    payload = structured_diag(
        "recovery.test",
        correlation_id="abc123def456",
        tenant_count=2,
        token="should-be-stripped",
        password="nope",
        secret="also-no",
        api_key="nope",
    )
    assert payload["correlation_id"] == "abc123def456"
    assert payload["action"] == "recovery.test"
    assert "token" not in payload
    assert "password" not in payload
    assert "secret" not in payload
    assert "api_key" not in payload
    assert payload["tenant_count"] == 2


def test_free_space_probe_does_not_mkdir_missing_leaf(tmp_path):
    """Disk preflight must not create a production-like path as a side effect."""
    missing = tmp_path / "never-created" / "data"
    assert not missing.exists()
    from hestia.recovery import free_space_bytes

    free = free_space_bytes(missing)
    assert free >= 0
    assert not missing.exists()
    assert not missing.parent.exists()


# ── shell drill (end-to-end entry point) ────────────────────────────────────


def test_restore_drill_script_green(tmp_path):
    report = tmp_path / "drill-report.json"
    env = {**os.environ, "HESTIA_DRILL_REPORT": str(report)}
    env.pop("HESTIA_ALLOW_PRODUCTION_RESTORE", None)
    result = subprocess.run(
        ["bash", str(DRILL_SH)],
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stdout + "\n" + result.stderr
    combined = result.stdout + result.stderr
    assert "restore drill OK" in combined
    assert "integrity=ok" in combined
    assert "generation_manifest=ok" in combined
    assert "correlation_id=" in combined
    assert "synthetic_elapsed_ms=" in combined
    assert "artifact_age_s=" in combined
    assert "SYNTHETIC" in combined
    assert "measurement_kind=synthetic_scratch_drill" in combined
    assert report.is_file()
    data = json.loads(report.read_text(encoding="utf-8"))
    assert data["ok"] is True
    assert data["integrity_check"] == "ok"
    assert data["image_count"] >= 1
    assert data["consistency"]["ok"] is True
    assert data["rpo_seconds"] is not None
    assert data["measurement_kind"] == "synthetic_scratch_drill"
    # Privacy: no client tokens or emails in the capturable report.
    blob = json.dumps(data)
    assert "access_token" not in blob
    assert "@" not in blob or "example" not in blob  # no email-shaped client fields


def test_recovery_cli_verify_and_check_target(tmp_path):
    data = tmp_path / "data"
    media = data / "media"
    _seed_db_with_media(data / "hestia.db", media)
    out = tmp_path / "report.json"
    proc = subprocess.run(
        [
            "python",
            "-m",
            "hestia.recovery",
            "verify",
            str(data / "hestia.db"),
            "--media-dir",
            str(media),
            "--require-media",
            "--json-out",
            str(out),
        ],
        cwd=REPO,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    assert out.is_file()
    body = json.loads(out.read_text(encoding="utf-8"))
    assert body["ok"] is True

    # check-target refuses ./data from repo root.
    refuse = subprocess.run(
        ["python", "-m", "hestia.recovery", "check-target", str(REPO / "data")],
        cwd=REPO,
        capture_output=True,
        text=True,
    )
    assert refuse.returncode == 2
    ok = subprocess.run(
        [
            "python",
            "-m",
            "hestia.recovery",
            "check-target",
            str(tmp_path / "scratch"),
            "--allow-production",
        ],
        cwd=REPO,
        capture_output=True,
        text=True,
    )
    # scratch may not exist yet — check-target only cares about the path identity.
    # Without allow it should still be fine for a non-production path.
    ok2 = subprocess.run(
        ["python", "-m", "hestia.recovery", "check-target", str(tmp_path / "scratch")],
        cwd=REPO,
        capture_output=True,
        text=True,
    )
    assert ok2.returncode == 0, ok2.stderr
    assert ok.returncode == 0
