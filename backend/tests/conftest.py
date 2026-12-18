"""P0.1 — global pytest bootstrap for mandatory test database isolation.

Importing this conftest (which happens before test modules are collected)
creates a process-unique temporary data root, points ``IF_ROOM_DATA_ROOT`` /
``IF_GLOBAL_STUDIO_DB`` at it, installs redirect wrappers around the production
path helpers and a CPython audit hook that rejects any access to the real
``backend/data`` / ``global_studio.db`` saves.  See ``db_isolation_support.py``
for the full design, cleanup policy and test-only simulation switches.

Every test gets its own temporary data root (copied from a session baseline
image built once from ``RoomEngine("default").initialize_db()`` plus the global
studio schema), so the legacy suite's module-level ``TestClient(app)`` and
direct ``get_connection()`` resets stay valid without sharing state or touching
the real save.  Real-data fingerprints are checked after every test (file
size/mtime + directory set) and at session end (adds SHA-256, table set and
row counts for the primary databases).  A mismatch fails the run; nothing is
restored after the fact.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

_TESTS_DIR = Path(__file__).resolve().parent
_SRC_DIR = _TESTS_DIR.parent / "src"
for _path in (str(_SRC_DIR), str(_TESTS_DIR)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import db_isolation_support as _iso  # noqa: E402

try:
    _ISO_STATE = _iso.bootstrap_environment()
except Exception as _exc:  # hard abort: never fall back to the real save
    raise pytest.UsageError(
        "P0.1 test database isolation could not be initialised: " f"{_exc}"
    ) from _exc


# ---------------------------------------------------------------------------
# Pytest hooks
# ---------------------------------------------------------------------------

def pytest_configure(config) -> None:
    basetemp = getattr(config.option, "basetemp", None)
    if basetemp:
        # Tests may point their own temp DBs at --basetemp; treat it as a safe
        # temp location but never allow the real save.
        _iso.register_temp_root(basetemp)
    problems = _iso.self_check()
    if problems:
        raise pytest.UsageError(
            "P0.1 test database isolation self-check failed (refusing to run tests):\n  - "
            + "\n  - ".join(problems)
        )


def pytest_sessionstart(session) -> None:
    try:
        _iso.initialize_baseline()
    except Exception as exc:
        # Abort immediately: no test may run without a verified baseline and
        # active isolation.  Keep the temp root for diagnostics.
        state = _iso._STATE
        if state is not None:
            state.preserve_temp = True
        try:
            _iso.cleanup_session(preserve=True)
        except Exception:
            pass
        pytest.exit(
            "P0.1 test database isolation failed to initialise the baseline; "
            f"aborting before collection. Reason: {exc}",
            returncode=3,
        )


def pytest_sessionfinish(session, exitstatus) -> None:
    errors: list[str] = []
    state = _iso._STATE
    try:
        if state is not None and state.baseline_ready:
            errors = _iso.verify_session_real_data(full=True)
    except Exception as exc:  # pragma: no cover - defensive
        errors = [f"P0.1 isolation: session teardown check crashed: {exc!r}"]
    if errors:
        if state is not None:
            state.preserve_temp = True
        message = "\n".join(errors)
        print("\n" + "=" * 78, file=sys.stderr)
        print("P0.1 TEST DATABASE ISOLATION FAILURE", file=sys.stderr)
        print(message, file=sys.stderr)
        if state is not None:
            print(f"Session temp root kept for diagnostics: {state.session_root}", file=sys.stderr)
        print("=" * 78, file=sys.stderr)
        try:
            session.exitstatus = 1
        except Exception:
            pass
    try:
        _iso.cleanup_session(preserve=bool(errors))
    except Exception as exc:  # pragma: no cover - defensive
        print(f"P0.1 isolation: session cleanup failed: {exc!r}", file=sys.stderr)


def pytest_unconfigure(config) -> None:
    try:
        _iso.cleanup_session(preserve=False)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture(scope="session", autouse=True)
def _p0_1_real_save_session_guard():
    """Verify the real save before/after the whole session."""

    yield
    errors = _iso.verify_session_real_data(full=True)
    if errors:
        state = _iso._STATE
        if state is not None:
            state.preserve_temp = True
        raise AssertionError("\n".join(errors))


@pytest.fixture(autouse=True)
def _p0_1_per_test_data_isolation(request):
    """Each test runs against a fresh temporary data root."""

    nodeid = request.node.nodeid
    _iso.prepare_test(nodeid)
    try:
        yield
    finally:
        errors = _iso.finish_test(nodeid)
        if errors:
            raise AssertionError("\n".join(errors))
