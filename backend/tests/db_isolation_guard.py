"""P0.1 isolation core: real-save paths, protected-path classification and the
CPython audit guard.

Kept separate from ``db_isolation_support`` so every module stays reviewable
(<1200 lines).  This module is imported by the snapshot and runtime layers;
it never connects to any database.
"""
from __future__ import annotations

import contextlib
import contextvars
import hashlib
import os
import sys
import threading
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

# Real paths and constants
# ---------------------------------------------------------------------------

TESTS_DIR = Path(__file__).resolve().parent
BACKEND_ROOT = TESTS_DIR.parent
REPO_ROOT = BACKEND_ROOT.parent
REAL_DATA_DIR = BACKEND_ROOT / "data"
REAL_GLOBAL_DB = BACKEND_ROOT / "global_studio.db"
REPO_GLOBAL_DB = REPO_ROOT / "global_studio.db"
REAL_IFRONTIER_DB = BACKEND_ROOT / "ifrontier.db"
REPO_IFRONTIER_DB = REPO_ROOT / "ifrontier.db"

#: Paths the test process must never touch.  Directories protect every child;
#: files protect themselves only.
PROTECTED_ROOTS: tuple[Path, ...] = tuple(
    p.resolve(strict=False)
    for p in (
        REAL_DATA_DIR,
        REAL_GLOBAL_DB,
        REPO_GLOBAL_DB,
        REAL_IFRONTIER_DB,
        REPO_IFRONTIER_DB,
    )
)

#: Primary databases whose content (hash + tables + row counts) is part of the
#: session fingerprint.  Every other file under backend/data is covered by
#: size/mtime in the file-level fingerprint.
PRIMARY_DB_PATHS: tuple[Path, ...] = (
    REAL_DATA_DIR / "ledger.db",
    REAL_GLOBAL_DB,
    REPO_GLOBAL_DB,
    REAL_IFRONTIER_DB,
    REPO_IFRONTIER_DB,
)

#: Shared fixture tables legacy tests rely on; verified on the baseline image.
REQUIRED_BASELINE_TABLES = frozenset(
    {
        "accounts",
        "orders",
        "positions",
        "ledger_entries",
        "contracts",
        "events",
        "news",
        "news_deliveries",
        "chat_messages",
        "chat_threads",
        "game_meta",
        "securities",
    }
)

ENV_DATA_ROOT = "IF_ROOM_DATA_ROOT"
ENV_GLOBAL_DB = "IF_GLOBAL_STUDIO_DB"
ENV_SESSION_ROOT = "IF_PYTEST_SESSION_ROOT"
ENV_CURRENT_ROOT = "IF_PYTEST_CURRENT_ROOT"
ENV_TEMP_PARENT = "IF_PYTEST_TEMP_PARENT"
ENV_ISOLATION_ROOT = "IF_PYTEST_ISOLATION_ROOT"
ENV_KEEP_TEMP = "IF_PYTEST_KEEP_TEMP"
ENV_FAIL_INIT = "IF_PYTEST_FAIL_INIT"
ENV_FAIL_VERIFY = "IF_PYTEST_FAIL_VERIFY"

_ISOLATION_MARKER = "ISOLATION.json"


class IsolationViolation(RuntimeError):
    """Raised when test code attempts to access the real database paths."""


# ---------------------------------------------------------------------------
# Path helpers
# ---------------------------------------------------------------------------

def _norm(path: Any) -> str | None:
    """Normalise a filesystem target (path-like or SQLite URI) for comparison."""

    if isinstance(path, bytes):
        try:
            path = os.fsdecode(path)
        except Exception:
            return None
    elif isinstance(path, os.PathLike):
        try:
            path = os.fspath(path)
        except Exception:
            return None
    if not isinstance(path, str):
        return None
    text = path.strip()
    if not text or text == ":memory:":
        return None
    if text.startswith("file:"):
        parsed = urllib.parse.urlparse(text)
        query = parsed.query or ""
        if "mode=memory" in query:
            return None
        target = urllib.parse.unquote(parsed.path or "")
        if parsed.netloc and parsed.netloc not in ("", "localhost"):
            target = "//" + parsed.netloc + target
        if target.startswith("/") and len(target) > 2 and target[2] == ":":
            target = target[1:]
        if not target or target == ":memory:":
            return None
        text = target
    try:
        text = os.path.expanduser(text)
        if not os.path.isabs(text):
            text = os.path.abspath(text)
        return os.path.normcase(os.path.normpath(text))
    except Exception:
        return None


def _under(norm_path: str, prefix: str) -> bool:
    return norm_path == prefix or norm_path.startswith(prefix + os.sep)


def _is_under_any(path: Any, roots: tuple[Path, ...] | list[Path]) -> bool:
    norm = _norm(path)
    if norm is None:
        return False
    return any(_under(norm, os.path.normcase(str(root.resolve(strict=False)))) for root in roots)


def is_protected_path(path: Any) -> bool:
    """True if ``path`` targets (or lives under) the real save locations."""

    norm = _norm(path)
    if norm is None:
        return False
    return any(_under(norm, os.path.normcase(str(root))) for root in PROTECTED_ROOTS)


def _rel(path: Path) -> str:
    try:
        return path.relative_to(REPO_ROOT).as_posix()
    except ValueError:
        return path.as_posix()


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _time_now() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# Guards: contextvar suspension + audit hook
# ---------------------------------------------------------------------------

_GUARD_SUSPENDED: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "ifrontier_pytest_guard_suspended", default=False
)
_GUARD_INSTALLED = False
_VIOLATION_LOCK = threading.Lock()
_VIOLATIONS: list[dict[str, Any]] = []
_CURRENT_TEST: str = ""

#: Events that mutate the filesystem.  ``open`` and ``sqlite3.connect`` are
#: handled separately; read-only directory listing/stat remains allowed so the
#: existing real-data snapshot helpers (``room_scenario_utils``) keep working.
_WRITE_EVENTS = frozenset(
    {
        "os.mkdir",
        "os.rmdir",
        "os.remove",
        "os.rename",
        "os.replace",
        "os.link",
        "os.symlink",
        "os.truncate",
        "os.chmod",
        "os.chown",
        "os.utime",
        "shutil.rmtree",
        "shutil.move",
        "shutil.copyfile",
        "shutil.copymode",
        "shutil.copystat",
        "shutil.copytree",
        "shutil.make_archive",
    }
)


def _record_violation(event: str, target: Any) -> None:
    record = {
        "event": event,
        "target": str(target),
        "test": _CURRENT_TEST,
        "at": _time_now(),
    }
    with _VIOLATION_LOCK:
        _VIOLATIONS.append(record)
    raise IsolationViolation(
        "P0.1 isolation guard blocked access to real save path: "
        f"event={event} target={target!r} test={_CURRENT_TEST or '<outside test>'}. "
        "Tests must use the temporary IF_ROOM_DATA_ROOT / IF_GLOBAL_STUDIO_DB "
        "(or monkeypatch db._get_db_path); real backend/data is read-only for "
        "the session fingerprint only."
    )


def _audit_hook(event: str, args: tuple[Any, ...]) -> None:
    """CPython audit hook: hard-block access to the real save locations."""

    if _GUARD_SUSPENDED.get():
        return
    if event == "sqlite3.connect":
        if args and is_protected_path(args[0]):
            _record_violation(event, args[0])
        return
    if event == "open":
        # Any open (read or write) of a real save path is a test-isolation
        # failure.  The conftest's own fingerprints suspend this guard.
        if args and is_protected_path(args[0]):
            _record_violation(event, args[0])
        return
    if event in _WRITE_EVENTS:
        for arg in args:
            if isinstance(arg, (str, bytes, os.PathLike)):
                if is_protected_path(arg):
                    _record_violation(event, arg)


def install_audit_guard() -> None:
    global _GUARD_INSTALLED
    if _GUARD_INSTALLED:
        return
    sys.addaudithook(_audit_hook)
    _GUARD_INSTALLED = True


def guard_installed() -> bool:
    return _GUARD_INSTALLED


@contextlib.contextmanager
def guard_suspended() -> Iterator[None]:
    """Temporarily suspend the audit guard for the conftest's own fingerprints."""

    token = _GUARD_SUSPENDED.set(True)
    try:
        yield
    finally:
        _GUARD_SUSPENDED.reset(token)


def drain_violations() -> list[dict[str, Any]]:
    """Return and clear recorded blocked-access attempts (for tests/teardown)."""

    with _VIOLATION_LOCK:
        items = list(_VIOLATIONS)
        _VIOLATIONS.clear()
    return items


def violation_count() -> int:
    with _VIOLATION_LOCK:
        return len(_VIOLATIONS)


# ---------------------------------------------------------------------------


@contextlib.contextmanager
def guard_roots(extra: "list[Path] | tuple[Path, ...]") -> Iterator[None]:
    """Temporarily treat ``extra`` paths as protected (used by guard tests).

    Lets tests exercise the real audit hook against a disposable trap
    directory without ever pointing it at the real save.
    """

    global PROTECTED_ROOTS
    previous = PROTECTED_ROOTS
    PROTECTED_ROOTS = tuple(previous) + tuple(
        Path(p).resolve(strict=False) for p in extra
    )
    try:
        yield
    finally:
        PROTECTED_ROOTS = previous


def set_current_test(nodeid: str) -> None:
    """Record the running test node id for violation reports."""

    global _CURRENT_TEST
    _CURRENT_TEST = str(nodeid or "")
