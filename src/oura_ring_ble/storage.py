from __future__ import annotations

import sqlite3
from pathlib import Path

from .crypto import normalize_auth_key
from .models import StoredAuthKey


def _coerce_sqlite_blob(value: object) -> bytes | None:
    if value is None:
        return None
    if isinstance(value, memoryview):
        return bytes(value)
    if isinstance(value, bytes):
        return value
    if isinstance(value, str):
        return normalize_auth_key(value)
    raise TypeError(f"unsupported auth_key column type: {type(value)!r}")


def extract_auth_keys_from_sqlite(sqlite_path: str | Path) -> list[StoredAuthKey]:
    path = Path(sqlite_path)
    connection = sqlite3.connect(path)
    try:
        rows = connection.execute(
            "SELECT id, auth_key FROM ringconfiguration"
        ).fetchall()
    finally:
        connection.close()
    results: list[StoredAuthKey] = []
    for row in rows:
        raw_auth_key = _coerce_sqlite_blob(row[1])
        if raw_auth_key in (None, b""):
            continue
        results.append(
            StoredAuthKey(
                source=path,
                ring_id=str(row[0]),
                auth_key=normalize_auth_key(raw_auth_key),
            )
        )
    return results


def _backup_file_path(backup_root: Path, file_id: str) -> Path:
    sharded = backup_root / file_id[:2] / file_id
    if sharded.exists():
        return sharded
    return backup_root / file_id


def extract_auth_keys_from_manifest_backup(backup_root: str | Path) -> list[StoredAuthKey]:
    root = Path(backup_root)
    manifest = root / "Manifest.db"
    if not manifest.exists():
        return []

    try:
        connection = sqlite3.connect(manifest)
        try:
            rows = connection.execute(
                """
                SELECT fileID, domain, relativePath
                FROM Files
                WHERE domain LIKE 'AppDomain-com.ouraring.oura%'
                  AND (
                    relativePath = 'assa.sqlite'
                    OR relativePath LIKE '%/assa.sqlite'
                  )
                """
            ).fetchall()
        finally:
            connection.close()
    except sqlite3.Error:
        return []

    results: list[StoredAuthKey] = []
    for file_id, _domain, _relative_path in rows:
        db_path = _backup_file_path(root, str(file_id))
        if not db_path.exists():
            continue
        try:
            results.extend(extract_auth_keys_from_sqlite(db_path))
        except sqlite3.Error:
            continue
    return results


def extract_auth_keys_from_ios_backup(root: str | Path) -> list[StoredAuthKey]:
    base = Path(root)
    results: list[StoredAuthKey] = []

    if (base / "Manifest.db").exists():
        results.extend(extract_auth_keys_from_manifest_backup(base))

    for manifest in sorted(base.rglob("Manifest.db")):
        if manifest.parent == base:
            continue
        results.extend(extract_auth_keys_from_manifest_backup(manifest.parent))

    for sqlite_path in sorted(base.rglob("assa.sqlite")):
        try:
            results.extend(extract_auth_keys_from_sqlite(sqlite_path))
        except sqlite3.Error:
            continue

    return results
