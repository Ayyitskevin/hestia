"""Fail-closed recovery-manifest regressions.

All shell entry points run only against disposable ``tmp_path`` trees.
"""

from __future__ import annotations

import gzip
import io
import json
import os
import sqlite3
import subprocess
from pathlib import Path

import pytest
from PIL import Image

from hestia.db import connect, init_db
from hestia.galleries import add_image, create_gallery
from hestia.recovery import (
    RecoveryError,
    check_db_media_consistency,
    load_backup_manifest,
    manifest_path_for_backup,
    media_inventory,
)
from hestia.storage import LocalStorage
from hestia.tenants import create_tenant

REPO = Path(__file__).resolve().parents[1]
BACKUP_SH = REPO / "scripts" / "backup.sh"
RESTORE_SH = REPO / "scripts" / "restore.sh"


def _seed_hestia(db_path: Path, media_dir: Path, *, with_image: bool = True) -> None:
    media_dir.mkdir(parents=True, exist_ok=True)
    init_db(db_path)
    conn = connect(db_path)
    tenant = create_tenant(conn, name="Recovery Manifest", shoot_type="wedding")
    gallery = create_gallery(
        conn,
        tenant_id=tenant["id"],
        title="Recovery Gallery",
        client_name="Test Client",
    )
    if with_image:
        image = io.BytesIO()
        Image.new("RGB", (16, 12), color=(20, 40, 60)).save(image, format="JPEG")
        image.seek(0)
        assert add_image(
            conn,
            LocalStorage(media_dir),
            tenant_id=tenant["id"],
            gallery_id=gallery["id"],
            filename="frame.jpg",
            fileobj=image,
            content_type="image/jpeg",
        )
    conn.commit()
    conn.close()


def _quiesce(db_path: Path) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()
    Path(f"{db_path}-wal").unlink(missing_ok=True)
    Path(f"{db_path}-shm").unlink(missing_ok=True)


def _run_backup(data_dir: Path, backup_dir: Path) -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        "HESTIA_DATA_DIR": str(data_dir),
        "HESTIA_MEDIA_DIR": str(data_dir / "media"),
        "HESTIA_BACKUP_DIR": str(backup_dir),
        "HESTIA_STORAGE_BACKEND": "local",
    }
    return subprocess.run(
        ["bash", str(BACKUP_SH)],
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
    )


def _make_backup(tmp_path: Path, *, with_image: bool = True) -> tuple[Path, Path, Path]:
    source = tmp_path / "source"
    source.mkdir()
    _seed_hestia(source / "hestia.db", source / "media", with_image=with_image)
    _quiesce(source / "hestia.db")
    backup_dir = tmp_path / "backups"
    result = _run_backup(source, backup_dir)
    assert result.returncode == 0, result.stdout + result.stderr
    artifacts = sorted(backup_dir.glob("hestia-*.db.gz"))
    assert len(artifacts) == 1
    artifact = artifacts[0]
    manifest = manifest_path_for_backup(artifact)
    assert manifest.is_file()
    return source, artifact, manifest


def _target_with_tenant(tmp_path: Path) -> tuple[Path, bytes]:
    target = tmp_path / "target"
    target.mkdir()
    _seed_hestia(target / "hestia.db", target / "media", with_image=False)
    _quiesce(target / "hestia.db")
    return target, (target / "hestia.db").read_bytes()


def _run_restore(
    target: Path,
    artifact: Path,
    *,
    media_dir: Path | None = None,
    manifest: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        "HESTIA_DATA_DIR": str(target),
        "HESTIA_MEDIA_DIR": str(media_dir if media_dir is not None else target / "media"),
        "HESTIA_BACKUP_DIR": str(target / "archives"),
    }
    args = ["bash", str(RESTORE_SH), str(artifact)]
    if manifest is not None:
        args.extend(["--manifest", str(manifest)])
    return subprocess.run(args, cwd=REPO, env=env, capture_output=True, text=True)


def test_restore_refuses_missing_manifest_by_default_without_touching_target(tmp_path):
    _source, artifact, manifest = _make_backup(tmp_path, with_image=False)
    manifest.unlink()
    target, before = _target_with_tenant(tmp_path)

    result = _run_restore(target, artifact)

    assert result.returncode != 0
    assert "manifest" in (result.stdout + result.stderr).lower()
    assert (target / "hestia.db").read_bytes() == before
    assert not list((target / "backups").glob("pre-restore-*.db"))
    assert not list(target.glob(".restore-in-progress.*"))


def test_backup_refuses_missing_local_media_root_when_db_references_media(tmp_path):
    data = tmp_path / "source"
    data.mkdir()
    _seed_hestia(data / "hestia.db", data / "media")
    _quiesce(data / "hestia.db")
    moved = tmp_path / "media-unmounted"
    (data / "media").rename(moved)
    backup_dir = tmp_path / "backups"

    result = _run_backup(data, backup_dir)

    assert result.returncode != 0
    assert "media" in (result.stdout + result.stderr).lower()
    assert not list(backup_dir.glob("hestia-*.db.gz"))
    assert not list(backup_dir.glob("hestia-*.manifest.json"))


def test_restore_refuses_missing_media_tree_for_manifest_references(tmp_path):
    _source, artifact, manifest = _make_backup(tmp_path)
    target, before = _target_with_tenant(tmp_path)
    missing_media = tmp_path / "not-restored-media"

    result = _run_restore(target, artifact, media_dir=missing_media, manifest=manifest)

    assert result.returncode != 0
    assert "media" in (result.stdout + result.stderr).lower()
    assert (target / "hestia.db").read_bytes() == before
    assert not list((target / "backups").glob("pre-restore-*.db"))
    assert not list(target.glob(".restore-in-progress.*"))


@pytest.mark.parametrize(
    "mutate, expected",
    [
        (lambda body: body["media"].__setitem__("file_count", 999), "file_count"),
        (lambda body: body["media"].__setitem__("total_bytes", 999), "total_bytes"),
        (
            lambda body: next(iter(body["media"]["files"].values())).__setitem__(
                "sha256", "not-a-sha"
            ),
            "sha256",
        ),
        (lambda body: body.pop("generation_id"), "generation_id"),
    ],
)
def test_load_manifest_refuses_malformed_or_count_inconsistent_documents(
    tmp_path, mutate, expected
):
    _source, _artifact, manifest = _make_backup(tmp_path)
    body = json.loads(manifest.read_text(encoding="utf-8"))
    mutate(body)
    malformed = tmp_path / "malformed.manifest.json"
    malformed.write_text(json.dumps(body), encoding="utf-8")

    with pytest.raises(RecoveryError, match=expected):
        load_backup_manifest(malformed)


def test_restore_refuses_count_inconsistent_manifest_without_touching_target(tmp_path):
    source, artifact, manifest = _make_backup(tmp_path)
    body = json.loads(manifest.read_text(encoding="utf-8"))
    body["media"]["file_count"] += 1
    manifest.write_text(json.dumps(body), encoding="utf-8")
    target, before = _target_with_tenant(tmp_path)
    target_media = target / "media"
    for source_file in (source / "media").rglob("*"):
        if source_file.is_file():
            destination = target_media / source_file.relative_to(source / "media")
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(source_file.read_bytes())

    result = _run_restore(target, artifact, manifest=manifest)

    assert result.returncode != 0
    assert "file_count" in (result.stdout + result.stderr)
    assert (target / "hestia.db").read_bytes() == before
    assert not list((target / "backups").glob("pre-restore-*.db"))


def test_manifest_rejects_media_path_traversal(tmp_path):
    _source, _artifact, manifest = _make_backup(tmp_path)
    body = json.loads(manifest.read_text(encoding="utf-8"))
    _path, record = body["media"]["files"].popitem()
    body["media"]["files"]["../escape.jpg"] = record
    malformed = tmp_path / "path-traversal.manifest.json"
    malformed.write_text(json.dumps(body), encoding="utf-8")

    with pytest.raises(RecoveryError, match="media_path"):
        load_backup_manifest(malformed)


def test_plain_force_flag_is_rejected_without_touching_target(tmp_path):
    _source, artifact, _manifest = _make_backup(tmp_path, with_image=False)
    target, before = _target_with_tenant(tmp_path)
    (target / "hestia.db-wal").write_bytes(b"looks-live")
    env = {
        **os.environ,
        "HESTIA_DATA_DIR": str(target),
        "HESTIA_MEDIA_DIR": str(target / "media"),
    }

    result = subprocess.run(
        ["bash", str(RESTORE_SH), str(artifact), "--force"],
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
    )

    assert result.returncode != 0
    assert "force-live-wal" in (result.stdout + result.stderr)
    assert (target / "hestia.db").read_bytes() == before


def test_media_inventory_refuses_silent_truncation(tmp_path):
    media = tmp_path / "media"
    media.mkdir()
    (media / "one.bin").write_bytes(b"1")
    (media / "two.bin").write_bytes(b"2")

    with pytest.raises(RecoveryError, match="limit"):
        media_inventory(media, max_files=1)


def test_schema_query_failure_is_not_an_empty_clean_consistency_report(tmp_path):
    db = tmp_path / "broken.db"
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE tenants (id TEXT PRIMARY KEY)")
    conn.execute("CREATE TABLE galleries (id INTEGER, tenant_id TEXT, status TEXT)")
    conn.commit()
    media = tmp_path / "media"
    media.mkdir()

    report = check_db_media_consistency(conn, media)

    conn.close()
    assert report.ok is False
    assert report.query_errors
    assert any("images" in error for error in report.query_errors)


def test_blank_db_storage_key_is_not_silently_omitted_from_manifest_evidence(tmp_path):
    data = tmp_path / "source"
    data.mkdir()
    _seed_hestia(data / "hestia.db", data / "media")
    conn = connect(data / "hestia.db")
    conn.execute("UPDATE images SET storage_key = ''")
    conn.commit()

    report = check_db_media_consistency(conn, data / "media")

    conn.close()
    assert report.ok is False
    assert any("storage_key_missing" in error for error in report.query_errors)


def test_manual_gzip_without_manifest_is_never_accepted_as_a_default_restore(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    _seed_hestia(source / "hestia.db", source / "media", with_image=False)
    _quiesce(source / "hestia.db")
    artifact = tmp_path / "manual.db.gz"
    with gzip.open(artifact, "wb") as out:
        out.write((source / "hestia.db").read_bytes())
    target, before = _target_with_tenant(tmp_path)

    result = _run_restore(target, artifact)

    assert result.returncode != 0
    assert "manifest" in (result.stdout + result.stderr).lower()
    assert (target / "hestia.db").read_bytes() == before
