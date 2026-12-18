"""P0.1 — mandatory test database isolation for the legacy + current test suite.

Why this module exists
----------------------

The backend derives its SQLite save location from ``db.py``'s ``__file__``
(``backend/data``) and the global studio database from ``IF_GLOBAL_STUDIO_DB``
(default relative ``global_studio.db``).  Historically several "old" tests
(``test_contracts.py``, ``test_room_isolation.py``, ``test_contract_atomic.py``
and friends) deleted rows / rooms from the *real* development save.  Merely
changing the working directory is not enough.

This module installs a process-wide isolation layer **before** test modules are
collected and before the application initialises:

* a unique temporary session root (one per pytest process, so parallel pytest
  processes never share it), with ``_baseline`` / ``tests`` subdirectories and
  an ``ISOLATION.json`` marker;
* ``IF_ROOM_DATA_ROOT`` / ``IF_GLOBAL_STUDIO_DB`` point at that temporary root
  (the production-supported override added in ``b74307c``), while
  ``IF_AUTH_REQUIRED=0`` keeps the legacy default behaviour;
* defensive wrappers around ``db._get_db_path``, ``room_meta.get_*`` and
  ``api._get_global_news_db_conn``: even if a test unsets/changes the env or
  hard-codes the real path, the target is redirected to the current temporary
  test root;
* a CPython audit hook that *rejects* (raises ``IsolationViolation``) any
  ``sqlite3.connect`` / ``open`` / write / delete / rename against the real
  ``backend/data``, ``backend/global_studio.db``, repo-root ``global_studio.db``
  and ``backend/ifrontier.db``;
* a per-test temporary data root seeded from a session baseline image
  (``RoomEngine("default").initialize_db()`` + global studio initialisation run
  once), so tests that use a module-level ``TestClient(app)`` without lifespan
  and expect base schema / seed data keep working while being independent;
* real-data fingerprints (file size/mtime, directory set, SHA-256 for the
  primary databases, read-only SQLite table set + row counts) captured before
  any test and compared after every test (light) and at session end (full).
  Nothing is restored afterwards: the real save is never written in the first
  place, and any external modification is reported loudly.

Cleanup policy
--------------

Per-test roots are removed at test teardown.  The session root is removed at
session finish (or via ``atexit`` on normal/KeyboardInterrupt exits).  On a
hard kill (``os._exit`` / SIGKILL) teardown cannot run; the leftover directory
is confined to ``$PYTEST_DEBUG_TEMPROOT`` / ``IF_PYTEST_ISOLATION_ROOT`` /
system temp (never the real save) and is safe to delete.  Set
``IF_PYTEST_KEEP_TEMP=1`` to keep roots for debugging, or
``IF_PYTEST_ISOLATION_ROOT=<dir>`` to choose the parent directory (must be an
existing writable directory outside the real save).

Test-only simulation switches (used by ``test_db_isolation.py``):
``IF_PYTEST_FAIL_INIT=1`` makes baseline initialisation fail so the hard-abort
path can be verified; ``IF_PYTEST_FAIL_VERIFY=1`` injects a synthetic real-data
difference so the teardown guard can be verified without touching real files.

This module is imported by ``backend/tests/conftest.py``; it must not import
pytest at import time and must not connect to the real save.
"""
from __future__ import annotations

import atexit
import contextlib
import contextvars
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import urllib.parse
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Mapping
from uuid import uuid4

# ---------------------------------------------------------------------------

from db_isolation_guard import (
    BACKEND_ROOT,
    ENV_CURRENT_ROOT,
    ENV_DATA_ROOT,
    ENV_FAIL_INIT,
    ENV_FAIL_VERIFY,
    ENV_GLOBAL_DB,
    ENV_ISOLATION_ROOT,
    ENV_KEEP_TEMP,
    ENV_SESSION_ROOT,
    ENV_TEMP_PARENT,
    PRIMARY_DB_PATHS,
    PROTECTED_ROOTS,
    REPO_ROOT,
    REAL_DATA_DIR,
    REAL_GLOBAL_DB,
    REAL_IFRONTIER_DB,
    REPO_GLOBAL_DB,
    REPO_IFRONTIER_DB,
    REQUIRED_BASELINE_TABLES,
    _ISOLATION_MARKER,
    _audit_hook,
    _is_under_any,
    _norm,
    _rel,
    _sha256,
    _time_now,
    _under,
    drain_violations,
    guard_installed,
    guard_roots,
    guard_suspended,
    install_audit_guard,
    is_protected_path,
    set_current_test,
    violation_count,
)
from db_isolation_guard import IsolationViolation  # noqa: F401  (public re-export)
from db_isolation_snapshot import (  # noqa: F401  (public re-export)
    _quick_real_snapshot,
    diff_snapshots,
    snapshot_real_data,
)

# Environment bootstrap / wrappers
# ---------------------------------------------------------------------------

@dataclass
class IsolationState:
    session_root: Path
    baseline_dir: Path
    tests_dir: Path
    base_temp_parent: Path
    session_id: str
    keep_temp: bool = False
    current_root: Path | None = None
    test_root: Path | None = None
    baseline_files: list[Path] = field(default_factory=list)
    baseline_ready: bool = False
    test_index: int = 0
    real_before: dict[str, Any] = field(default_factory=dict)
    real_quick_before: dict[str, Any] = field(default_factory=dict)
    original_env: dict[str, str | None] = field(default_factory=dict)
    leftover_roots: list[str] = field(default_factory=list)
    cleaned: bool = False
    preserve_temp: bool = False


_STATE: IsolationState | None = None
_WRAPPERS_INSTALLED = False
_API_WRAPPER_INSTALLED = False
_EXTRA_SAFE_TEMP_ROOTS: list[Path] = []
_BASELINE_SENTINEL = "__ifrontier_pytest_baseline__"


def _active_root() -> Path:
    state = _STATE
    if state is not None and state.current_root is not None:
        return state.current_root
    if state is not None:
        return state.session_root
    return REPO_ROOT


def _safe_temp_roots() -> list[Path]:
    roots: list[Path] = []
    state = _STATE
    if state is not None:
        roots.extend([state.session_root, state.base_temp_parent])
    override = (os.environ.get(ENV_ISOLATION_ROOT) or "").strip()
    if override:
        roots.append(Path(override))
    debug_root = (os.environ.get("PYTEST_DEBUG_TEMPROOT") or "").strip()
    if debug_root:
        roots.append(Path(debug_root))
    roots.append(Path(tempfile.gettempdir()))
    roots.extend(_EXTRA_SAFE_TEMP_ROOTS)
    resolved: list[Path] = []
    for root in roots:
        try:
            resolved.append(root.resolve(strict=False))
        except Exception:
            continue
    return resolved


def _is_safe_temp_path(path: Any) -> bool:
    norm = _norm(path)
    if norm is None:
        return False
    for root in _safe_temp_roots():
        if _under(norm, os.path.normcase(str(root))):
            return True
    return False


def register_temp_root(path: Any) -> None:
    """Allow an extra pytest temp root (e.g. --basetemp) as a safe target."""

    if path is None:
        return
    try:
        resolved = Path(path).resolve(strict=False)
    except Exception:
        return
    if not _is_under_any(resolved, PROTECTED_ROOTS) and resolved not in _EXTRA_SAFE_TEMP_ROOTS:
        _EXTRA_SAFE_TEMP_ROOTS.append(resolved)


def _path_for_room(root: Path, room_id: str) -> Path:
    if room_id == "default":
        data_dir = root
    else:
        data_dir = root / "rooms" / str(room_id)
    data_dir.mkdir(parents=True, exist_ok=True)
    return data_dir / "ledger.db"


def _meta_path_for_room(root: Path, room_id: str) -> Path:
    if room_id == "default":
        return root / "meta.json"
    return root / "rooms" / str(room_id) / "meta.json"


def _idle_root() -> Path:
    """Throwaway root used between tests so lingering objects never touch baseline."""

    state = _STATE
    if state is None:
        return REPO_ROOT
    root = state.session_root / "_idle"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _force_close_temp_connections() -> int:
    """Close raw sqlite3 connections still open on any session temp database.

    A per-request ``TestClient`` portal that starts the default room's
    schedulers can leave a raw sqlite3 connection alive inside an internal
    cache even after the test returned and no worker thread remains.  On
    Windows that open handle prevents deleting the per-test root (and could
    let a cancelled task keep using an old save).  Only connections whose main
    database lives under this session's temporary root are touched; the real
    save is never opened or closed here.
    """

    state = _STATE
    if state is None:
        return 0
    base_norm = os.path.normcase(str(state.session_root.resolve(strict=False)))
    try:
        import gc

        objects = gc.get_objects()
    except Exception:
        return 0
    closed = 0
    for obj in objects:
        if not isinstance(obj, sqlite3.Connection):
            continue
        try:
            rows = obj.execute("PRAGMA database_list").fetchall()
        except Exception:
            continue
        for row in rows:
            path = row[2] if len(row) > 2 else None
            if not path:
                continue
            try:
                norm = os.path.normcase(os.path.abspath(str(path)))
            except Exception:
                continue
            if _under(norm, base_norm):
                try:
                    obj.close()
                    closed += 1
                except Exception:
                    pass
                break
    return closed


def _install_db_wrapper() -> None:
    from ifrontier.infra.sqlite import db as sqlite_db

    if getattr(sqlite_db, "_if_pytest_original_get_db_path", None) is not None:
        return

    original = sqlite_db._get_db_path
    sqlite_db._if_pytest_original_get_db_path = original

    def _wrapped_get_db_path(room_id: str) -> Path:
        try:
            resolved = original(room_id)
        except Exception:
            resolved = None
        if resolved is not None and _is_safe_temp_path(resolved):
            return Path(resolved)
        # The env was unset, pointed at the real save, or at an unexpected
        # non-temp location: redirect to the current isolated root.
        return _path_for_room(_active_root(), room_id)

    sqlite_db._get_db_path = _wrapped_get_db_path


def _install_room_meta_wrappers() -> None:
    from ifrontier.app import room_meta as room_meta_module

    if getattr(room_meta_module, "_if_pytest_original_funcs", None) is not None:
        return

    names = ("get_data_root", "get_rooms_dir", "get_legacy_db_path", "get_room_meta_path")
    originals: dict[str, Any] = {}
    for name in names:
        fn = getattr(room_meta_module, name, None)
        if callable(fn):
            originals[name] = fn
    room_meta_module._if_pytest_original_funcs = originals

    def _redirect(name: str, result: Any, room_id: str | None = None) -> Path:
        if result is not None and _is_safe_temp_path(result):
            return Path(result)
        active = _active_root()
        if name == "get_data_root":
            return active
        if name == "get_rooms_dir":
            return active / "rooms"
        if name == "get_legacy_db_path":
            return active / "ledger.db"
        if name == "get_room_meta_path":
            return _meta_path_for_room(active, str(room_id or "default"))
        return Path(result)

    if "get_data_root" in originals:
        original_data_root = originals["get_data_root"]

        def get_data_root() -> Path:
            try:
                result = original_data_root()
            except Exception:
                result = None
            return _redirect("get_data_root", result)

        room_meta_module.get_data_root = get_data_root

    if "get_rooms_dir" in originals:
        original_rooms_dir = originals["get_rooms_dir"]

        def get_rooms_dir() -> Path:
            try:
                result = original_rooms_dir()
            except Exception:
                result = None
            return _redirect("get_rooms_dir", result)

        room_meta_module.get_rooms_dir = get_rooms_dir

    if "get_legacy_db_path" in originals:
        original_legacy = originals["get_legacy_db_path"]

        def get_legacy_db_path() -> Path:
            try:
                result = original_legacy()
            except Exception:
                result = None
            return _redirect("get_legacy_db_path", result)

        room_meta_module.get_legacy_db_path = get_legacy_db_path

    if "get_room_meta_path" in originals:
        original_meta_path = originals["get_room_meta_path"]

        def get_room_meta_path(room_id: str) -> Path:
            try:
                result = original_meta_path(room_id)
            except Exception:
                result = None
            return _redirect("get_room_meta_path", result, room_id=room_id)

        room_meta_module.get_room_meta_path = get_room_meta_path


def _install_api_wrapper() -> None:
    """Keep the global studio DB on the current temporary root.

    ``api._get_global_news_db_conn`` reads ``IF_GLOBAL_STUDIO_DB`` directly and
    falls back to a cwd-relative ``global_studio.db``.  If a test unsets or
    changes that env to a real path, redirect it; if it points at another temp
    path (e.g. the formal-room harness), honour it and reset the module's
    one-shot schema-init flag so the new file is initialised.
    """

    global _API_WRAPPER_INSTALLED
    if _API_WRAPPER_INSTALLED:
        return
    from ifrontier.app import api as api_module

    original = getattr(api_module, "_get_global_news_db_conn", None)
    if original is None or getattr(api_module, "_if_pytest_original_global_conn", None) is not None:
        _API_WRAPPER_INSTALLED = True
        return
    api_module._if_pytest_original_global_conn = original

    def _wrapped_get_global_news_db_conn():
        raw = (os.environ.get(ENV_GLOBAL_DB) or "").strip()
        if not raw or not _is_safe_temp_path(raw):
            target = _active_root() / "global_studio.db"
            os.environ[ENV_GLOBAL_DB] = str(target)
        else:
            target = Path(os.path.abspath(raw))
        marker = str(target.resolve(strict=False))
        last = getattr(api_module, "_if_pytest_last_global_db", None)
        if last != marker:
            api_module._global_news_db_initialized = False
            api_module._if_pytest_last_global_db = marker
        return original()

    api_module._get_global_news_db_conn = _wrapped_get_global_news_db_conn
    _API_WRAPPER_INSTALLED = True


def _install_wrappers() -> None:
    global _WRAPPERS_INSTALLED
    if _WRAPPERS_INSTALLED:
        return
    _install_db_wrapper()
    _install_room_meta_wrappers()
    _WRAPPERS_INSTALLED = True


def _choose_temp_parent() -> Path:
    override = (os.environ.get(ENV_ISOLATION_ROOT) or "").strip()
    if override:
        parent = Path(override).expanduser()
        if not parent.exists() or not parent.is_dir():
            raise RuntimeError(
                f"P0.1 isolation: {ENV_ISOLATION_ROOT}={override!r} must be an existing directory"
            )
        if _is_under_any(parent, PROTECTED_ROOTS):
            raise RuntimeError(
                f"P0.1 isolation: {ENV_ISOLATION_ROOT}={override!r} overlaps the real save"
            )
        return parent.resolve()
    candidates: list[Path] = []
    debug_root = (os.environ.get("PYTEST_DEBUG_TEMPROOT") or "").strip()
    if debug_root:
        candidates.append(Path(debug_root))
    candidates.append(Path(tempfile.gettempdir()))
    for candidate in candidates:
        try:
            candidate.mkdir(parents=True, exist_ok=True)
        except OSError:
            continue
        if not candidate.is_dir():
            continue
        if _is_under_any(candidate, PROTECTED_ROOTS):
            continue
        try:
            probe = candidate / f".ifrontier-isolation-probe-{uuid4().hex[:8]}"
            probe.mkdir()
            probe.rmdir()
        except OSError:
            continue
        return candidate.resolve()
    raise RuntimeError("P0.1 isolation: no writable temporary parent directory found")


def bootstrap_environment() -> IsolationState:
    """Create the process-unique root, point env at it and install hard guards.

    Called at ``conftest.py`` import time, i.e. before test modules (and thus
    the FastAPI app) are imported.  Raises on any failure so pytest reports a
    collection error instead of running tests against the real save.
    """

    global _STATE
    if _STATE is not None:
        return _STATE

    parent = _choose_temp_parent()
    session_id = f"ifrontier-pytest-{os.getpid()}-{uuid4().hex[:10]}"
    session_root = Path(tempfile.mkdtemp(prefix=session_id + "-", dir=str(parent)))
    session_root = session_root.resolve()
    if _is_under_any(session_root, PROTECTED_ROOTS):
        raise RuntimeError(f"P0.1 isolation: session root {session_root} overlaps the real save")
    for protected in PROTECTED_ROOTS:
        if _under(os.path.normcase(str(protected)), os.path.normcase(str(session_root))):
            raise RuntimeError(
                f"P0.1 isolation: real save {protected} lies inside session root {session_root}"
            )

    baseline_dir = session_root / "_baseline"
    tests_dir = session_root / "tests"
    baseline_dir.mkdir(parents=True, exist_ok=True)
    tests_dir.mkdir(parents=True, exist_ok=True)
    if (REAL_DATA_DIR / "ledger.db").exists():
        session_anchor = REAL_DATA_DIR / "ledger.db"
    else:
        session_anchor = None

    original_env = {
        key: os.environ.get(key)
        for key in (
            ENV_DATA_ROOT,
            ENV_GLOBAL_DB,
            ENV_SESSION_ROOT,
            ENV_CURRENT_ROOT,
            ENV_TEMP_PARENT,
            "IF_AUTH_REQUIRED",
            "PYTEST_DEBUG_TEMPROOT",
        )
    }
    keep_temp = str(os.environ.get(ENV_KEEP_TEMP) or "").strip().lower() in {"1", "true", "yes"}
    state = IsolationState(
        session_root=session_root,
        baseline_dir=baseline_dir,
        tests_dir=tests_dir,
        base_temp_parent=parent,
        session_id=session_id,
        keep_temp=keep_temp,
        original_env=original_env,
    )
    _STATE = state

    # Point the production env overrides at temp before anything imports app
    # code.  IF_ROOM_DATA_ROOT initially targets the session root (not the
    # baseline) so accidental import-time writes never corrupt the baseline.
    state.current_root = session_root
    os.environ[ENV_DATA_ROOT] = str(session_root)
    os.environ[ENV_GLOBAL_DB] = str(session_root / "global_studio.db")
    os.environ[ENV_SESSION_ROOT] = str(session_root)
    os.environ[ENV_CURRENT_ROOT] = str(session_root)
    os.environ[ENV_TEMP_PARENT] = str(parent)
    os.environ.setdefault("IF_AUTH_REQUIRED", "0")

    marker = {
        "schema": 1,
        "session_id": session_id,
        "pid": os.getpid(),
        "created_at": _time_now(),
        "cwd": os.getcwd(),
        "argv": list(sys.argv),
        "repo_root": str(REPO_ROOT),
        "backend_root": str(BACKEND_ROOT),
        "session_root": str(session_root),
        "baseline_dir": str(baseline_dir),
        "tests_dir": str(tests_dir),
        "temp_parent": str(parent),
        "original_env": original_env,
        "real_anchor": str(session_anchor) if session_anchor else None,
    }
    (session_root / _ISOLATION_MARKER).write_text(
        json.dumps(marker, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    # Snapshot real save before any test/app code can run.
    state.real_before = snapshot_real_data(include_content=True)
    state.real_quick_before = _quick_real_snapshot()

    # Install redirect wrappers and the hard audit guard.  Importing db and
    # room_meta only defines functions (no DB connections).
    _install_wrappers()
    install_audit_guard()
    return state


def self_check() -> list[str]:
    """Verify the isolation invariant; returns a list of problems (empty = ok)."""

    state = _STATE
    problems: list[str] = []
    if state is None:
        return ["isolation state was not bootstrapped"]
    if not state.session_root.exists():
        problems.append(f"session root missing: {state.session_root}")
    if _is_under_any(state.session_root, PROTECTED_ROOTS):
        problems.append(f"session root overlaps real save: {state.session_root}")
    if not guard_installed():
        problems.append("audit guard is not installed")

    env_root = (os.environ.get(ENV_DATA_ROOT) or "").strip()
    if not env_root:
        problems.append(f"{ENV_DATA_ROOT} is not set")
    else:
        resolved_env = Path(env_root).resolve(strict=False)
        if not _is_safe_temp_path(resolved_env):
            problems.append(f"{ENV_DATA_ROOT} does not point at a temp root: {env_root}")
        if not _is_under_any(resolved_env, [state.session_root]):
            problems.append(
                f"{ENV_DATA_ROOT}={resolved_env} is outside the session root {state.session_root}"
            )

    env_global = (os.environ.get(ENV_GLOBAL_DB) or "").strip()
    if not env_global:
        problems.append(f"{ENV_GLOBAL_DB} is not set")
    elif not _is_safe_temp_path(env_global):
        problems.append(f"{ENV_GLOBAL_DB} does not point at a temp root: {env_global}")

    try:
        from ifrontier.infra.sqlite import db as sqlite_db

        db_default = Path(sqlite_db._get_db_path("default")).resolve(strict=False)
        if not _is_safe_temp_path(db_default):
            problems.append(f"db._get_db_path('default') escapes temp: {db_default}")
        if not _is_under_any(db_default, [state.session_root]):
            problems.append(
                f"db._get_db_path('default')={db_default} is outside {state.session_root}"
            )
    except Exception as exc:
        problems.append(f"db._get_db_path check failed: {exc!r}")

    try:
        from ifrontier.app import room_meta as room_meta_module

        checks = {
            "get_rooms_dir": room_meta_module.get_rooms_dir(),
            "get_legacy_db_path": room_meta_module.get_legacy_db_path(),
            "get_room_meta_path('default')": room_meta_module.get_room_meta_path("default"),
            "get_room_meta_path('probe-room')": room_meta_module.get_room_meta_path("probe-room"),
        }
        for label, value in checks.items():
            resolved = Path(value).resolve(strict=False)
            if not _is_safe_temp_path(resolved):
                problems.append(f"room_meta.{label} escapes temp: {resolved}")
            if not _is_under_any(resolved, [state.session_root]):
                problems.append(
                    f"room_meta.{label}={resolved} is outside {state.session_root}"
                )
    except Exception as exc:
        problems.append(f"room_meta path checks failed: {exc!r}")

    if not state.real_before:
        problems.append("real-data baseline snapshot is empty")
    elif "files" not in state.real_before or not state.real_before.get("files"):
        problems.append("real-data baseline file fingerprint is empty")
    return problems


# ---------------------------------------------------------------------------
# Baseline image + per-test roots
# ---------------------------------------------------------------------------

def _cleanup_root(root: Path, *, attempts: int = 1, close_between: bool = False) -> bool:
    """Best-effort removal of a temp root.

    A cancellable scheduler tick may still hold the SQLite handle of a just
    finished test's database for a moment; per-test teardown therefore tries
    once and defers failures to session cleanup, which closes room connections
    between retries.  Nothing outside the temporary session root is ever
    removed here.
    """

    for attempt in range(max(1, attempts)):
        if not root.exists():
            return True
        if close_between and attempt > 0:
            try:
                _reset_runtime_state()
            except Exception:
                pass
        try:
            shutil.rmtree(root)
            return True
        except Exception:
            if attempt + 1 < attempts:
                time.sleep(0.05)
    return not root.exists()


def _baseline_files(baseline_dir: Path) -> list[Path]:
    files: list[Path] = []
    for entry in sorted(baseline_dir.iterdir()):
        if not entry.is_file():
            continue
        name = entry.name
        if name.endswith("-shm") or name == _ISOLATION_MARKER:
            continue
        if name.endswith("-wal") and entry.stat().st_size == 0:
            continue
        files.append(entry)
    return files


def initialize_baseline() -> None:
    """Build the session baseline image once (before collection)."""

    state = _STATE
    if state is None:
        raise RuntimeError("P0.1 isolation: bootstrap_environment() was not called")
    if state.baseline_ready:
        return
    if str(os.environ.get(ENV_FAIL_INIT) or "").strip().lower() in {"1", "true", "yes"}:
        raise RuntimeError(f"P0.1 isolation: simulated baseline failure ({ENV_FAIL_INIT}=1)")

    baseline = state.baseline_dir
    baseline.mkdir(parents=True, exist_ok=True)
    state.current_root = baseline
    os.environ[ENV_DATA_ROOT] = str(baseline)
    os.environ[ENV_GLOBAL_DB] = str(baseline / "global_studio.db")
    os.environ[ENV_CURRENT_ROOT] = str(baseline)

    from ifrontier.app import api as api_module
    from ifrontier.app.room_engine import RoomEngine
    from ifrontier.infra.sqlite import db as sqlite_db
    from ifrontier.infra.sqlite.db import close_room_connections, room_id_var

    _install_api_wrapper()

    token = room_id_var.set("default")
    try:
        RoomEngine("default").initialize_db()
        # Checkpoint the default save so the baseline copy is a single file
        # (plus a non-empty WAL only if SQLite kept one).
        try:
            conn = sqlite_db.get_connection()
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            conn.commit()
        finally:
            close_room_connections("default")
        # Global studio schema + default template on the baseline root.
        global_conn = api_module._get_global_news_db_conn()
        try:
            global_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            global_conn.commit()
        except Exception:
            pass
        finally:
            try:
                global_conn.close()
            except Exception:
                pass
    finally:
        room_id_var.reset(token)
        for room in ("default",):
            try:
                close_room_connections(room)
            except Exception:
                pass

    files = _baseline_files(baseline)
    state.baseline_files = files
    names = {p.name for p in files}
    if "ledger.db" not in names:
        raise RuntimeError(
            f"P0.1 isolation: baseline did not create ledger.db in {baseline} (files={sorted(names)})"
        )
    if "global_studio.db" not in names:
        raise RuntimeError(
            f"P0.1 isolation: baseline did not create global_studio.db in {baseline} "
            f"(files={sorted(names)})"
        )

    # Verify the baseline has the schema legacy tests expect.
    try:
        conn = sqlite3.connect(
            (baseline / "ledger.db").resolve().as_uri() + "?mode=ro", uri=True, timeout=10.0
        )
        try:
            tables = {
                str(row[0])
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
        finally:
            conn.close()
    except Exception as exc:
        raise RuntimeError(f"P0.1 isolation: baseline ledger.db is unreadable: {exc!r}") from exc
    missing = sorted(REQUIRED_BASELINE_TABLES - tables)
    if missing:
        raise RuntimeError(
            f"P0.1 isolation: baseline ledger.db is missing required tables {missing}"
        )

    state.baseline_ready = True
    # Between tests (and during module collection) point at a throwaway idle
    # root, never the baseline image: any import-time or cancelled-task write
    # must not corrupt the baseline copied into later tests.
    idle = _idle_root()
    state.current_root = idle
    os.environ[ENV_DATA_ROOT] = str(idle)
    os.environ[ENV_GLOBAL_DB] = str(idle / "global_studio.db")
    os.environ[ENV_CURRENT_ROOT] = str(idle)

    problems = self_check()
    if problems:
        raise RuntimeError(
            "P0.1 isolation self-check failed after baseline init:\n  - " + "\n  - ".join(problems)
        )


def _reset_runtime_state() -> None:
    """Close all DB connections / room engines between tests."""

    from ifrontier.infra.sqlite import db as sqlite_db

    room_ids: set[str] = {"default"}
    registry = getattr(sqlite_db, "_CONN_REGISTRY", None)
    if isinstance(registry, dict):
        room_ids.update(str(k) for k in list(registry.keys()))
    try:
        from ifrontier.app.room_engine import room_manager

        room_ids.update(str(rid) for rid in room_manager.get_active_rooms())
    except Exception:
        pass

    for room in list(room_ids):
        try:
            sqlite_db.close_room_connections(room)
        except Exception:
            pass
    tls = getattr(sqlite_db, "_TLS", None)
    conns = getattr(tls, "conns", None) if tls is not None else None
    if isinstance(conns, dict):
        for room in list(conns.keys()):
            try:
                sqlite_db.close_room_connections(room)
            except Exception:
                pass
    # Close raw connections that escaped the room registry (e.g. held by a
    # per-request portal's cache) so the per-test root can be removed.
    _force_close_temp_connections()

    try:
        from ifrontier.app import room_engine as room_engine_module

        manager = room_engine_module.room_manager
        manager._rooms.clear()
        manager._lock = room_engine_module.asyncio.Lock()
    except Exception:
        pass

    try:
        from ifrontier.app import api as api_module

        api_module._global_news_db_initialized = False
        api_module._if_pytest_last_global_db = None
    except Exception:
        pass
    try:
        from ifrontier.app import main as main_module

        main_module._last_room_activate_at = 0.0
    except Exception:
        pass
    try:
        from ifrontier.infra.sqlite import db as sqlite_db2

        sqlite_db2.room_id_var.set("default")
        sqlite_db2._transaction_active.set(False)
    except Exception:
        pass


def _slug(nodeid: str) -> str:
    base = nodeid.rsplit("::", 1)[-1] if "::" in nodeid else nodeid
    safe = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in base)
    return safe[:48] or "test"


def prepare_test(nodeid: str) -> Path:
    """Create a fresh per-test root copied from the baseline image."""

    state = _STATE
    if state is None or not state.baseline_ready:
        raise RuntimeError("P0.1 isolation: baseline image is not ready")

    _reset_runtime_state()
    state.test_index += 1
    root = state.tests_dir / f"t{state.test_index:04d}-{uuid4().hex[:8]}-{_slug(nodeid)}"
    root.mkdir(parents=True, exist_ok=True)
    for source in state.baseline_files:
        target = root / source.name
        shutil.copy2(source, target)

    state.test_root = root
    state.current_root = root
    os.environ[ENV_DATA_ROOT] = str(root)
    os.environ[ENV_GLOBAL_DB] = str(root / "global_studio.db")
    os.environ[ENV_CURRENT_ROOT] = str(root)
    set_current_test(nodeid)

    accounts_ok = (root / "ledger.db").is_file()
    if not accounts_ok:
        raise RuntimeError(f"P0.1 isolation: per-test ledger.db was not prepared in {root}")
    if not _is_under_any(root, [state.session_root]):
        raise RuntimeError(f"P0.1 isolation: per-test root {root} escaped session root")
    return root


def finish_test(nodeid: str) -> list[str]:
    """Cleanup a test root and verify the real save (light fingerprint)."""

    state = _STATE
    errors: list[str] = []
    if state is None:
        return ["isolation state missing at test teardown"]
    if str(os.environ.get(ENV_FAIL_VERIFY) or "").strip().lower() in {"1", "true", "yes"}:
        errors.append(f"P0.1 isolation: simulated real-data difference ({ENV_FAIL_VERIFY}=1)")
    else:
        try:
            after = _quick_real_snapshot()
            changes = diff_snapshots(state.real_quick_before, after, content=False)
            if changes:
                errors.append(
                    "P0.1 isolation: real save changed during test "
                    f"{nodeid}:\n  - " + "\n  - ".join(changes[:20])
                )
        except Exception as exc:
            errors.append(f"P0.1 isolation: real-data check failed during {nodeid}: {exc!r}")

    root = state.test_root
    _reset_runtime_state()
    state.test_root = None
    fallback = _idle_root() if state.baseline_ready else state.session_root
    state.current_root = fallback
    os.environ[ENV_DATA_ROOT] = str(fallback)
    os.environ[ENV_GLOBAL_DB] = str(fallback / "global_studio.db")
    os.environ[ENV_CURRENT_ROOT] = str(fallback)
    set_current_test("")

    if root is not None and not state.keep_temp:
        if not _cleanup_root(root):
            state.leftover_roots.append(str(root))
    return errors


def verify_session_real_data(*, full: bool = True) -> list[str]:
    """Full real-save verification used at session teardown."""

    state = _STATE
    if state is None:
        return ["isolation state missing at session teardown"]
    errors: list[str] = []
    if str(os.environ.get(ENV_FAIL_VERIFY) or "").strip().lower() in {"1", "true", "yes"}:
        errors.append(f"P0.1 isolation: simulated real-data difference ({ENV_FAIL_VERIFY}=1)")
    else:
        try:
            after = snapshot_real_data(include_content=full)
            changes = diff_snapshots(state.real_before, after, content=full)
            if changes:
                errors.append(
                    "P0.1 isolation: real save changed during the test session:\n  - "
                    + "\n  - ".join(changes[:40])
                    + (f"\n  - ... ({len(changes) - 40} more)" if len(changes) > 40 else "")
                )
        except Exception as exc:
            errors.append(f"P0.1 isolation: session real-data check failed: {exc!r}")
    violations = drain_violations()
    if violations:
        errors.append(
            "P0.1 isolation: blocked attempts to access the real save (unexpected):\n  - "
            + "\n  - ".join(
                f"{v['event']} {v['target']} ({v['test']})" for v in violations[:20]
            )
        )
    return errors


def cleanup_session(*, preserve: bool = False) -> bool:
    """Remove the session temp root (unless kept / preserved).

    Leftover per-test roots that could not be removed immediately (a lingering
    worker thread held the file) are retried here after closing room
    connections between attempts.  Returns ``True`` if the session root is
    gone (or intentionally kept), ``False`` if the OS still holds files.
    """

    state = _STATE
    if state is None or state.cleaned:
        return True
    keep = state.keep_temp or preserve or state.preserve_temp
    if keep:
        state.preserve_temp = True
        state.cleaned = True
        return True
    ok = True
    for leftover in list(state.leftover_roots):
        if _cleanup_root(Path(leftover), attempts=6, close_between=True):
            try:
                state.leftover_roots.remove(leftover)
            except ValueError:
                pass
        else:
            ok = False
    if not _cleanup_root(state.session_root, attempts=10, close_between=True):
        ok = False
        state.preserve_temp = True
    state.cleaned = ok
    return ok


def _atexit_cleanup() -> None:
    state = _STATE
    if state is None or state.cleaned:
        return
    cleanup_session(preserve=state.preserve_temp)


atexit.register(_atexit_cleanup)


# ---------------------------------------------------------------------------
# Public helpers for tests / hooks
# ---------------------------------------------------------------------------

def assert_real_data_unchanged(
    before: Mapping[str, Any] | None = None,
    *,
    full: bool = True,
    label: str = "session",
) -> None:
    """Verify the real save still matches ``before`` (default: session start)."""

    state = _STATE
    baseline = before if before is not None else (state.real_before if state else None)
    if baseline is None:
        raise AssertionError("P0.1 isolation: no real-data baseline snapshot available")
    after = snapshot_real_data(include_content=full)
    changes = diff_snapshots(baseline, after, content=full)
    if changes:
        raise AssertionError(
            f"P0.1 isolation: real save changed during {label}:\n  - "
            + "\n  - ".join(changes[:40])
            + ("\n  - ... (%d more)" % (len(changes) - 40) if len(changes) > 40 else "")
        )


# ---------------------------------------------------------------------------


def session_root() -> Path:
    state = _STATE
    if state is None:
        raise RuntimeError("P0.1 isolation not bootstrapped")
    return state.session_root


def baseline_root() -> Path:
    state = _STATE
    if state is None:
        raise RuntimeError("P0.1 isolation not bootstrapped")
    return state.baseline_dir


def current_test_root() -> Path:
    state = _STATE
    if state is None:
        raise RuntimeError("P0.1 isolation not bootstrapped")
    return state.test_root or _active_root()


def isolation_marker() -> dict[str, Any]:
    state = _STATE
    if state is None:
        raise RuntimeError("P0.1 isolation not bootstrapped")
    path = state.session_root / _ISOLATION_MARKER
    return json.loads(path.read_text(encoding="utf-8"))


def active_temp_root() -> Path:
    return _active_root()


def is_isolation_active() -> bool:
    return _STATE is not None and _STATE.baseline_ready


def assert_isolated_path(path: Any, *, label: str = "path") -> Path:
    """Hard assertion for dangerous test cleanup/reset helpers.

    Raises ``AssertionError`` unless ``path`` is inside the current temporary
    test root and outside every real save path.  Used by legacy tests that
    delete rows/rooms so they fail loudly instead of touching the real save if
    the conftest isolation layer is ever missing.
    """

    target = Path(path).resolve(strict=False)
    root = _active_root().resolve(strict=False)
    if not _under(os.path.normcase(str(target)), os.path.normcase(str(root))):
        raise AssertionError(
            f"P0.1 isolation: refusing to use {label}={target}; it is outside the "
            f"current temporary test root {root} (cwd={os.getcwd()})"
        )
    if is_protected_path(target):
        raise AssertionError(
            f"P0.1 isolation: refusing to use {label}={target}; it targets the real save"
        )
    return target


def isolation_info() -> dict[str, Any]:
    state = _STATE
    if state is None:
        return {"active": False}
    return {
        "active": state.baseline_ready,
        "session_id": state.session_id,
        "pid": os.getpid(),
        "session_root": str(state.session_root),
        "baseline_dir": str(state.baseline_dir),
        "tests_dir": str(state.tests_dir),
        "current_root": str(_active_root()),
        "test_root": str(state.test_root) if state.test_root else None,
        "test_index": state.test_index,
        "guard_installed": guard_installed(),
        "keep_temp": state.keep_temp,
        "leftover_roots": list(state.leftover_roots),
        "baseline_files": [p.name for p in state.baseline_files],
        "temp_parent": str(state.base_temp_parent),
        "original_env": dict(state.original_env),
        "violation_count": violation_count(),
        "marker": str(state.session_root / _ISOLATION_MARKER),
    }


def baseline_table_counts() -> dict[str, int]:
    """Row counts of the current default DB (debug helper)."""

    from ifrontier.infra.sqlite.db import get_connection

    conn = get_connection()
    tables = [
        str(r[0])
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
        ).fetchall()
    ]
    out: dict[str, int] = {}
    for table in tables:
        quoted = table.replace('"', '""')
        out[table] = int(conn.execute(f'SELECT COUNT(*) FROM "{quoted}"').fetchone()[0])
    return out


def list_safe_temp_roots() -> list[str]:
    return [str(p) for p in _safe_temp_roots()]


__all__ = [
    "BACKEND_ROOT",
    "ENV_CURRENT_ROOT",
    "ENV_DATA_ROOT",
    "ENV_FAIL_INIT",
    "ENV_FAIL_VERIFY",
    "ENV_GLOBAL_DB",
    "ENV_ISOLATION_ROOT",
    "ENV_KEEP_TEMP",
    "ENV_SESSION_ROOT",
    "IsolationViolation",
    "PRIMARY_DB_PATHS",
    "PROTECTED_ROOTS",
    "REAL_DATA_DIR",
    "REQUIRED_BASELINE_TABLES",
    "REPO_ROOT",
    "_audit_hook",
    "_is_safe_temp_path",
    "active_temp_root",
    "assert_isolated_path",
    "assert_real_data_unchanged",
    "baseline_root",
    "bootstrap_environment",
    "cleanup_session",
    "current_test_root",
    "diff_snapshots",
    "drain_violations",
    "finish_test",
    "guard_installed",
    "guard_suspended",
    "initialize_baseline",
    "install_audit_guard",
    "is_isolation_active",
    "is_protected_path",
    "isolation_info",
    "isolation_marker",
    "list_safe_temp_roots",
    "prepare_test",
    "register_temp_root",
    "self_check",
    "session_root",
    "snapshot_real_data",
    "verify_session_real_data",
    "violation_count",
]
