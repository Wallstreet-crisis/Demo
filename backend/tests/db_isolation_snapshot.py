"""P0.1 real-save fingerprinting: read-only file/directory snapshots plus
SHA-256, SQLite table set and row counts for the primary databases.

Kept separate from ``db_isolation_support`` so every module stays reviewable
(<1200 lines).  All access here happens with the audit guard suspended and
uses ``mode=ro`` (plus ``immutable=1`` when the WAL is empty), never writes.
"""
from __future__ import annotations

import hashlib
import os
import sqlite3
from pathlib import Path
from typing import Any, Mapping

from db_isolation_guard import (
    PRIMARY_DB_PATHS,
    PROTECTED_ROOTS,
    REAL_DATA_DIR,
    REAL_GLOBAL_DB,
    REAL_IFRONTIER_DB,
    REPO_GLOBAL_DB,
    REPO_IFRONTIER_DB,
    REPO_ROOT,
    _rel,
    _time_now,
    guard_suspended,
)

# Real save fingerprint (read-only)
# ---------------------------------------------------------------------------


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _walk_real_files_and_dirs() -> tuple[dict[str, dict[str, int]], list[str]]:
    """One traversal for both the file fingerprint and the directory set.

    Ephemeral SQLite ``-shm`` files and zero-byte ``-wal`` files are skipped:
    a concurrent read-only open may create/remove them without changing
    database content.  Non-empty WAL files are content and are fingerprinted.
    """

    files: dict[str, dict[str, int]] = {}
    dirs: list[str] = []
    if REAL_DATA_DIR.exists():
        for dirpath, dirnames, filenames in os.walk(REAL_DATA_DIR):
            base = Path(dirpath)
            for name in dirnames:
                dirs.append(_rel(base / name))
            for name in filenames:
                if name.endswith("-shm"):
                    continue
                path = base / name
                try:
                    st = path.stat()
                except OSError:
                    continue
                if name.endswith("-wal") and st.st_size == 0:
                    continue
                files[_rel(path)] = {
                    "size": int(st.st_size),
                    "mtime_ns": int(st.st_mtime_ns),
                }
    for path in (REAL_GLOBAL_DB, REPO_GLOBAL_DB, REAL_IFRONTIER_DB, REPO_IFRONTIER_DB):
        if not path.exists():
            continue
        try:
            st = path.stat()
        except OSError:
            continue
        files[_rel(path)] = {"size": int(st.st_size), "mtime_ns": int(st.st_mtime_ns)}
    return files, sorted(set(dirs))


def _quick_real_snapshot() -> dict[str, Any]:
    """Cheap per-test check: primary databases + room-directory membership.

    A full walk of ``backend/data`` (hundreds of room directories on the
    current save) takes ~0.3-0.8 s here; doing it after every test dominated
    teardown.  The per-test check therefore watches the primary databases and
    the top-level/rooms directory *membership*; the full walk + content
    fingerprint still runs at session start/end.  Any attempted write/deletion
    to a real room path is additionally blocked immediately by the audit hook.
    """

    with guard_suspended():
        files: dict[str, dict[str, int]] = {}
        candidates: list[Path] = list(PRIMARY_DB_PATHS)
        for path in PRIMARY_DB_PATHS:
            wal = Path(str(path) + "-wal")
            if wal.exists() and wal.stat().st_size > 0:
                candidates.append(wal)
        for path in candidates:
            if not path.exists():
                continue
            try:
                st = path.stat()
            except OSError:
                continue
            files[_rel(path)] = {"size": int(st.st_size), "mtime_ns": int(st.st_mtime_ns)}
        dirs: list[str] = []
        if REAL_DATA_DIR.exists():
            try:
                for entry in os.scandir(REAL_DATA_DIR):
                    if entry.is_dir():
                        dirs.append(_rel(Path(entry.path)))
            except OSError:
                pass
            rooms_dir = REAL_DATA_DIR / "rooms"
            if rooms_dir.is_dir():
                try:
                    for entry in os.scandir(rooms_dir):
                        if entry.is_dir():
                            dirs.append(_rel(Path(entry.path)))
                except OSError:
                    pass
        return {"schema": 1, "quick": True, "files": files, "dirs": sorted(set(dirs))}


def _sqlite_content(path: Path) -> dict[str, Any]:
    """Read-only table set + row counts for a primary database."""

    info: dict[str, Any] = {"exists": path.exists()}
    if not path.exists():
        return info
    size = path.stat().st_size
    info["size"] = int(size)
    if size == 0:
        info["empty"] = True
        info["tables"] = []
        info["row_counts"] = {}
        return info
    info["empty"] = False
    wal = Path(str(path) + "-wal")
    wal_size = wal.stat().st_size if wal.exists() else 0
    query = "mode=ro&immutable=1" if wal_size == 0 else "mode=ro"
    uri = path.resolve().as_uri() + "?" + query
    conn = sqlite3.connect(uri, uri=True, timeout=10.0)
    try:
        tables = [
            str(row[0])
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
            ).fetchall()
        ]
        counts: dict[str, int] = {}
        for table in tables:
            quoted = table.replace('"', '""')
            try:
                counts[table] = int(conn.execute(f'SELECT COUNT(*) FROM "{quoted}"').fetchone()[0])
            except sqlite3.Error as exc:  # pragma: no cover - broken DB is itself notable
                counts[table] = f"ERROR:{exc}"
        info["tables"] = tables
        info["row_counts"] = counts
    finally:
        conn.close()
    return info


def snapshot_real_data(*, include_content: bool = True) -> dict[str, Any]:
    """Fingerprint the real save without writing to it.

    ``include_content=False`` records size/mtime of every real file plus the
    directory set (used for session-level verification).  Per-test checks use
    the cheaper :func:`_quick_real_snapshot`.  ``include_content=True`` adds
    SHA-256 of the primary databases (and their non-empty WAL) plus read-only
    table/row counts.
    """

    with guard_suspended():
        files, dirs = _walk_real_files_and_dirs()
        snapshot: dict[str, Any] = {
            "schema": 1,
            "generated_at": _time_now(),
            "repo_root": str(REPO_ROOT),
            "protected_paths": [str(p) for p in PROTECTED_ROOTS],
            "files": files,
            "dirs": dirs,
        }
        if include_content:
            content: dict[str, Any] = {}
            for path in PRIMARY_DB_PATHS:
                if not path.exists():
                    content[_rel(path)] = {"exists": False}
                    continue
                entry: dict[str, Any] = {
                    "exists": True,
                    "sha256": _sha256(path),
                }
                wal = Path(str(path) + "-wal")
                if wal.exists() and wal.stat().st_size > 0:
                    entry["wal_sha256"] = _sha256(wal)
                entry["sqlite"] = _sqlite_content(path)
                content[_rel(path)] = entry
            snapshot["content"] = content
        return snapshot


def diff_snapshots(
    before: Mapping[str, Any],
    after: Mapping[str, Any],
    *,
    content: bool = True,
) -> list[str]:
    """Return human-readable differences between two real-data snapshots."""

    changes: list[str] = []
    before_files = before.get("files", {})
    after_files = after.get("files", {})
    for name in sorted(set(after_files) - set(before_files)):
        changes.append(f"file added: {name} {after_files[name]}")
    for name in sorted(set(before_files) - set(after_files)):
        changes.append(f"file removed: {name} (was {before_files[name]})")
    for name in sorted(set(before_files) & set(after_files)):
        if before_files[name] != after_files[name]:
            changes.append(
                f"file changed: {name} {before_files[name]} -> {after_files[name]}"
            )
    before_dirs = set(before.get("dirs", []))
    after_dirs = set(after.get("dirs", []))
    for name in sorted(after_dirs - before_dirs):
        changes.append(f"directory added: {name}")
    for name in sorted(before_dirs - after_dirs):
        changes.append(f"directory removed: {name}")
    if content:
        before_content = before.get("content", {})
        after_content = after.get("content", {})
        for name in sorted(set(before_content) | set(after_content)):
            old = before_content.get(name, {})
            new = after_content.get(name, {})
            if old == new:
                continue
            if old.get("sha256") != new.get("sha256"):
                changes.append(
                    f"sqlite content hash changed: {name} "
                    f"{old.get('sha256')} -> {new.get('sha256')}"
                )
            if old.get("wal_sha256") != new.get("wal_sha256"):
                changes.append(
                    f"sqlite WAL hash changed: {name} "
                    f"{old.get('wal_sha256')} -> {new.get('wal_sha256')}"
                )
            old_sql = old.get("sqlite", {})
            new_sql = new.get("sqlite", {})
            if old_sql.get("tables") != new_sql.get("tables"):
                changes.append(f"sqlite table set changed: {name}")
            if old_sql.get("row_counts") != new_sql.get("row_counts"):
                changes.append(f"sqlite row counts changed: {name}")
    return changes


