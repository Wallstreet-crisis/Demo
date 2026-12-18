"""P0.1 — automated verification of the mandatory test database isolation.

Covers:
* default pytest paths point at a process-unique temporary root and the
  per-test root is a fresh copy of the session baseline image;
* tampered/missing env and hard-coded real paths are redirected or rejected by
  the audit hook (using a disposable trap directory for destructive syscalls);
* the real save fingerprint (files/dirs at session start; SHA-256, table set and
  row counts for primary DBs) detects changes and matches at test time;
* old dangerous tests (test_contracts / test_contract_atomic /
  test_room_isolation) run safely and cleanly in child pytest processes;
* parallel pytest processes use distinct roots; clean exit removes the session
  root; abnormal exits (os._exit / KeyboardInterrupt / intentional failure)
  stay confined to the temporary root; failed baseline init aborts before
  collection; teardown verification failure fails the run.

The child-process probes are gated behind ``IF_P0_PROBE_MODE`` and skip in a
normal full-suite run.
"""
from __future__ import annotations

import copy
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

TESTS_DIR = Path(__file__).resolve().parent
BACKEND_ROOT = TESTS_DIR.parent
REPO_ROOT = BACKEND_ROOT.parent
SRC_DIR = BACKEND_ROOT / "src"
for _path in (str(SRC_DIR), str(TESTS_DIR)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import db_isolation_support as iso  # noqa: E402

PROBE_TEST = "backend/tests/test_db_isolation.py::test_child_abnormal_exit_probe"
PROBE_ACCOUNT = "user:p0-probe:"
LIGHT_FILES = (
    "backend/data/ledger.db",
    "backend/global_studio.db",
    "global_studio.db",
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _assert_real_untouched() -> None:
    """Cheap real-save check (session-start stats vs now); never opens real DB."""

    changes = iso.diff_snapshots(
        iso._STATE.real_quick_before, iso._quick_real_snapshot(), content=False
    )
    assert not changes, "real save changed:\n  - " + "\n  - ".join(changes[:20])


def _child_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    pythonpath = env.get("PYTHONPATH") or os.pathsep.join(
        [str(SRC_DIR), str(TESTS_DIR)]
    )
    env["PYTHONPATH"] = pythonpath
    for key in (
        "IF_PYTEST_SESSION_ROOT",
        "IF_PYTEST_CURRENT_ROOT",
        "IF_PYTEST_TEMP_PARENT",
        "IF_PYTEST_KEEP_TEMP",
        "IF_PYTEST_FAIL_INIT",
        "IF_PYTEST_FAIL_VERIFY",
        "IF_PYTEST_ISOLATION_ROOT",
        "IF_ROOM_DATA_ROOT",
        "IF_GLOBAL_STUDIO_DB",
        "IF_P0_PROBE_MODE",
    ):
        env.pop(key, None)
    env.update(extra or {})
    return env


def _pytest_args(args: list[str]) -> list[str]:
    return [sys.executable, "-m", "pytest", *args, "-q", "-p", "no:cacheprovider", "--tb=short"]


def _run_child(
    args: list[str],
    *,
    env_extra: dict[str, str] | None = None,
    timeout: int = 150,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        _pytest_args(args),
        cwd=str(REPO_ROOT),
        env=_child_env(env_extra),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def _isolation_roots(parent: Path) -> list[Path]:
    return sorted(p for p in parent.glob("ifrontier-pytest-*") if p.is_dir())


def _read_marker(root: Path) -> dict:
    import json

    return json.loads((root / "ISOLATION.json").read_text(encoding="utf-8"))


def _child_dbs(root: Path) -> list[Path]:
    return sorted(root.glob("tests/t*/ledger.db"))


def _query_accounts(db_path: Path) -> list[str]:
    conn = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=10.0)
    try:
        return [str(r[0]) for r in conn.execute("SELECT account_id FROM accounts").fetchall()]
    finally:
        conn.close()


def _cleanup_dedicated(parent: Path) -> None:
    if parent.exists():
        shutil.rmtree(parent, ignore_errors=True)


# ---------------------------------------------------------------------------
# In-process: default paths, baseline, env bypasses, audit guard, fingerprints
# ---------------------------------------------------------------------------

def test_default_paths_point_to_current_temp_root_and_baseline_is_seeded() -> None:
    info = iso.isolation_info()
    root = iso.current_test_root().resolve()
    session = iso.session_root().resolve()
    baseline = iso.baseline_root().resolve()

    assert info["active"] is True
    assert info["guard_installed"] is True
    assert root != repo_real_path(iso.REAL_DATA_DIR)
    assert root.is_relative_to(session), f"test root {root} outside session {session}"
    assert baseline.is_relative_to(session)
    assert Path(os.environ[iso.ENV_DATA_ROOT]).resolve() == root
    assert Path(os.environ[iso.ENV_GLOBAL_DB]).resolve() == root / "global_studio.db"
    assert Path(os.environ[iso.ENV_CURRENT_ROOT]).resolve() == root
    assert bool(os.environ.get(iso.ENV_SESSION_ROOT))
    assert info["test_index"] >= 1

    # IF_AUTH_REQUIRED=0 is preserved (or an explicitly pre-set value is kept).
    original_auth = info["original_env"].get("IF_AUTH_REQUIRED")
    assert os.environ.get("IF_AUTH_REQUIRED") == (original_auth or "0")

    from ifrontier.app import room_meta
    from ifrontier.infra.sqlite import db as sqlite_db

    assert sqlite_db._get_db_path("default").resolve() == root / "ledger.db"
    room = f"p0-iso-{uuid.uuid4().hex[:8]}"
    assert sqlite_db._get_db_path(room).resolve() == root / "rooms" / room / "ledger.db"
    assert room_meta.get_room_meta_path("default").resolve() == root / "meta.json"
    assert room_meta.get_room_meta_path(room).resolve() == root / "rooms" / room / "meta.json"
    assert room_meta.get_rooms_dir().resolve() == root / "rooms"
    assert room_meta.get_legacy_db_path().resolve() == root / "ledger.db"

    # Baseline image has the legacy fixture schema; the per-test root is a copy.
    base_db = baseline / "ledger.db"
    test_db = root / "ledger.db"
    assert base_db.is_file() and test_db.is_file()
    assert (baseline / "global_studio.db").is_file()
    assert (root / "global_studio.db").is_file()
    for label, db_path in (("baseline", base_db), ("test", test_db)):
        conn = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=10.0)
        try:
            tables = {
                str(r[0])
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
        finally:
            conn.close()
        missing = sorted(iso.REQUIRED_BASELINE_TABLES - tables)
        assert not missing, f"{label} DB is missing {missing}"

    # A module-level client creates its own TestClient without lifespan; the
    # default room still starts against this temp root on first request.
    from fastapi.testclient import TestClient
    from ifrontier.app.main import app

    client = TestClient(app)
    resp = client.get("/rooms")
    assert resp.status_code == 200
    assert sqlite_db._get_db_path("default").resolve() == root / "ledger.db"


def repo_real_path(path: Path) -> Path:
    return Path(path).resolve(strict=False)


def test_env_tampering_is_redirected_to_temp_root(monkeypatch: pytest.MonkeyPatch) -> None:
    from ifrontier.app import room_meta
    from ifrontier.infra.sqlite import db as sqlite_db

    root = iso.current_test_root().resolve()
    real_ledger = iso.REAL_DATA_DIR / "ledger.db"
    real_global = iso.REPO_ROOT / "global_studio.db"
    assert iso.is_protected_path(real_ledger)
    assert iso.is_protected_path(real_global)

    # 1) IF_ROOM_DATA_ROOT pointed at the real save: wrappers redirect.
    monkeypatch.setenv(iso.ENV_DATA_ROOT, str(iso.REAL_DATA_DIR))
    monkeypatch.setenv(iso.ENV_GLOBAL_DB, str(real_global))
    default_db = sqlite_db._get_db_path("default")
    assert default_db.resolve() == root / "ledger.db"
    assert not iso.is_protected_path(default_db)
    assert room_meta.get_room_meta_path("default").resolve() == root / "meta.json"
    assert room_meta.get_rooms_dir().resolve() == root / "rooms"
    assert room_meta.get_legacy_db_path().resolve() == root / "ledger.db"

    # Actual writes/reads still land in the temp root.
    from ifrontier.infra.sqlite.ledger import create_account, get_snapshot

    account = f"user:p0-env-tamper:{uuid.uuid4()}"
    create_account(account, owner_type="user", initial_cash=11.0)
    assert abs(float(get_snapshot(account).cash) - 11.0) < 1e-9
    assert _query_accounts(root / "ledger.db").count(account) == 1

    # 2) Global studio DB override to the real repo-root file is redirected.
    from ifrontier.app import api as api_module

    conn = api_module._get_global_news_db_conn()
    try:
        main_path = next(r[2] for r in conn.execute("PRAGMA database_list").fetchall() if r[2])
    finally:
        conn.close()
    assert Path(main_path).resolve() == root / "global_studio.db"
    assert not iso.is_protected_path(main_path)

    # 3) Missing env vars fall back to the current temp root, not backend/data.
    monkeypatch.delenv(iso.ENV_DATA_ROOT, raising=False)
    monkeypatch.delenv(iso.ENV_GLOBAL_DB, raising=False)
    assert sqlite_db._get_db_path("default").resolve() == root / "ledger.db"
    assert room_meta.get_room_meta_path("default").resolve() == root / "meta.json"
    _assert_real_untouched()


def test_real_path_access_is_rejected_by_audit_guard(tmp_path: Path) -> None:
    real_ledger = iso.REAL_DATA_DIR / "ledger.db"
    assert iso.is_protected_path(real_ledger)
    assert iso.is_protected_path(iso.REAL_GLOBAL_DB)
    assert iso.is_protected_path(iso.REPO_ROOT / "global_studio.db")

    # Read-only sqlite open of the real save is rejected before the syscall.
    uri = real_ledger.resolve().as_uri() + "?mode=ro&immutable=1"
    with pytest.raises(iso.IsolationViolation):
        sqlite3.connect(uri, uri=True)
    # Plain read of a real file is also rejected (the test process must not
    # touch the real save at all).
    with pytest.raises(iso.IsolationViolation):
        open(real_ledger, "rb")
    # Pure read-only operations that do not open the DB stay possible for the
    # existing snapshot helpers; writes/deletes/renames are rejected.
    for event, target in (
        ("shutil.rmtree", str(iso.REAL_DATA_DIR)),
        ("os.remove", str(real_ledger)),
        ("os.rename", str(real_ledger)),
        ("sqlite3.connect", str(real_ledger)),
    ):
        with pytest.raises(iso.IsolationViolation):
            iso._audit_hook(event, (target, None) if event == "shutil.rmtree" else (target,))
    violations = iso.drain_violations()
    assert len(violations) >= 6
    assert {v["event"] for v in violations} >= {"open", "sqlite3.connect", "os.remove", "shutil.rmtree"}
    _assert_real_untouched()


def test_audit_guard_blocks_destructive_ops_on_disposable_trap_root(tmp_path: Path) -> None:
    """Exercise real syscalls against a temporary trap root, never the real save."""

    trap = (tmp_path / "guard-trap").resolve()
    trap.mkdir()
    victim = trap / "victim.txt"
    victim.write_text("keep", encoding="utf-8")
    sub = trap / "sub"

    with iso.guard_roots([trap]):
        with pytest.raises(iso.IsolationViolation):
            sqlite3.connect(str(trap / "new.db"))
        with pytest.raises(iso.IsolationViolation):
            open(victim, "a")
        with pytest.raises(iso.IsolationViolation):
            os.remove(victim)
        with pytest.raises(iso.IsolationViolation):
            os.mkdir(sub)
        with pytest.raises(iso.IsolationViolation):
            shutil.rmtree(trap)

    # All destructive operations were stopped before touching the trap.
    assert trap.is_dir()
    assert victim.read_text(encoding="utf-8") == "keep"
    assert not (trap / "new.db").exists()
    assert not sub.exists()
    events = {v["event"] for v in iso.drain_violations()}
    assert {"sqlite3.connect", "open", "os.remove", "os.mkdir", "shutil.rmtree"} <= events
    _assert_real_untouched()


def test_isolated_path_assertions_reject_the_real_save() -> None:
    with pytest.raises(AssertionError):
        iso.assert_isolated_path(iso.REAL_DATA_DIR / "ledger.db")
    with pytest.raises(AssertionError):
        iso.assert_isolated_path(iso.REPO_ROOT / "global_studio.db")
    assert iso.assert_isolated_path(iso.current_test_root()) == iso.current_test_root().resolve()


def test_real_fingerprint_shape_and_change_detection() -> None:
    before = iso._STATE.real_before
    assert before and before.get("files") and before.get("dirs")
    assert "content" in before

    for rel in LIGHT_FILES:
        assert rel in before["files"], f"missing {rel} in real fingerprint"
        assert "backend/data/rooms" in before["dirs"]
        assert rel in before["content"]
        entry = before["content"][rel]
        assert entry.get("exists") is True
        assert entry.get("sha256")
        sqlite_info = entry.get("sqlite", {})
        assert sqlite_info.get("tables"), f"no table set for {rel}"
        assert sqlite_info.get("row_counts") is not None

    ledger = before["content"]["backend/data/ledger.db"]["sqlite"]
    assert "accounts" in ledger["tables"] and "events" in ledger["tables"]
    assert isinstance(ledger["row_counts"].get("accounts"), int)
    assert isinstance(ledger["row_counts"].get("events"), int)

    # Current state matches the session-start fingerprint (no real DB opened).
    _assert_real_untouched()
    iso.assert_real_data_unchanged(full=False, label="test_real_fingerprint_shape")

    # Synthetic mutation detection: mtime/size, new directory, hash, row count.
    mutated = copy.deepcopy(before)
    mutated["files"]["backend/data/ledger.db"]["mtime_ns"] += 1
    mutated["dirs"].append("backend/data/rooms/__injected__")
    mutated["content"]["backend/data/ledger.db"]["sha256"] = "deadbeef"
    mutated["content"]["backend/data/ledger.db"]["sqlite"]["row_counts"]["accounts"] += 1
    changes = iso.diff_snapshots(before, mutated, content=True)
    joined = "\n".join(changes)
    assert "file changed: backend/data/ledger.db" in joined
    assert "directory added: backend/data/rooms/__injected__" in joined
    assert "sqlite content hash changed: backend/data/ledger.db" in joined
    assert "sqlite row counts changed: backend/data/ledger.db" in joined

    # Quick fingerprint (per-test check) also detects primary mtime/size drift.
    quick = copy.deepcopy(iso._STATE.real_quick_before)
    quick["files"]["backend/data/ledger.db"]["size"] += 1
    quick_changes = iso.diff_snapshots(iso._STATE.real_quick_before, quick, content=False)
    assert any("file changed: backend/data/ledger.db" in c for c in quick_changes)


def test_static_audit_no_direct_real_save_helpers_remain_in_tests() -> None:
    """Regression guard for the dangerous patterns found during the audit."""

    isolation_modules = {
        "conftest.py",
        "db_isolation_guard.py",
        "db_isolation_snapshot.py",
        "db_isolation_support.py",
        "test_db_isolation.py",
    }
    forbidden: list[str] = []
    for path in sorted(TESTS_DIR.glob("*.py")):
        if path.name in isolation_modules:
            continue
        text = path.read_text(encoding="utf-8")
        for pattern, description in (
            (r"sqlite_db\.__file__", "sqlite_db.__file__ path derivation"),
            (r"parents\[4\]", "parents[4] real-data derivation"),
            (r"sqlite3\.connect\([^)\n]*(ledger\.db|global_studio|backend/data)", "direct real sqlite3.connect"),
        ):
            if re.search(pattern, text):
                forbidden.append(f"{path.name}: {description}")
    assert not forbidden, "dangerous direct real-save patterns: " + "; ".join(forbidden)

    # The three known dangerous legacy tests must carry explicit guards.
    for name in ("test_contracts.py", "test_room_isolation.py", "test_contract_atomic.py"):
        text = (TESTS_DIR / name).read_text(encoding="utf-8")
        assert "assert_isolated_path" in text, f"{name} lacks the P0.1 isolation assertion"
    # Direct shutil.rmtree in a test file must be guarded by assert_isolated_path.
    rmtree_files = [
        p.name
        for p in sorted(TESTS_DIR.glob("test_*.py"))
        if p.name != "test_db_isolation.py"
        and "shutil.rmtree(" in p.read_text(encoding="utf-8")
    ]
    assert rmtree_files == ["test_contract_atomic.py"], rmtree_files
    assert "assert_isolated_path" in (TESTS_DIR / rmtree_files[0]).read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# Child-process probes
# ---------------------------------------------------------------------------

def test_child_abnormal_exit_probe() -> None:
    """Gated child: write to the isolated DB, then exit abnormally on request."""

    mode = os.environ.get("IF_P0_PROBE_MODE")
    if not mode:
        pytest.skip("child-process probe; set IF_P0_PROBE_MODE by test_db_isolation.py")
    expected_parent = Path(os.environ[iso.ENV_ISOLATION_ROOT]).resolve()
    root = iso.current_test_root().resolve()
    session = iso.session_root().resolve()
    # Self-protecting guard: prove the root is temporary BEFORE writing anything,
    # so even a broken conftest cannot make this probe touch the real save.
    assert root.is_relative_to(expected_parent), f"{root} not under {expected_parent}"
    assert root.is_relative_to(session), f"{root} not under session {session}"
    assert iso._is_safe_temp_path(root)
    assert not iso.is_protected_path(root)

    from ifrontier.infra.sqlite.ledger import create_account, get_snapshot

    account = PROBE_ACCOUNT + uuid.uuid4().hex
    create_account(account, owner_type="user", initial_cash=7.0)
    assert abs(float(get_snapshot(account).cash) - 7.0) < 1e-9
    assert account in _query_accounts(root / "ledger.db")

    if mode == "os_exit":
        os._exit(17)
    if mode == "keyboard":
        raise KeyboardInterrupt("P0.1 KeyboardInterrupt probe")
    if mode == "fail":
        assert False, "P0.1 intentional failure probe"
    raise AssertionError(f"unknown probe mode: {mode!r}")


def test_single_file_run_isolated_and_clean_exit_removes_session_root(tmp_path: Path) -> None:
    parent = (tmp_path / "single-parent").resolve()
    parent.mkdir()
    try:
        result = _run_child(
            ["backend/tests/test_room_isolation.py"],
            env_extra={iso.ENV_ISOLATION_ROOT: str(parent)},
        )
        assert result.returncode == 0, (result.stdout + result.stderr)[-4000:]
        assert "5 passed" in result.stdout, result.stdout[-2000:]
        # Clean exit removes the whole session temp root.
        assert _isolation_roots(parent) == [], [str(p) for p in _isolation_roots(parent)]
        _assert_real_untouched()
    finally:
        _cleanup_dedicated(parent)


def test_combined_old_dangerous_tests_are_safe_and_leave_no_real_trace(tmp_path: Path) -> None:
    """The three previously-dangerous files run back-to-back in one child process."""

    parent = (tmp_path / "combined-parent").resolve()
    parent.mkdir()
    try:
        result = _run_child(
            [
                "backend/tests/test_contracts.py::test_contract_creator_only_trigger_policy_blocks_non_creator_activation",
                "backend/tests/test_contract_atomic.py::test_settle_event_failure_rolls_back_transfers_status_and_events",
                "backend/tests/test_room_isolation.py::test_room_ledger_data_does_not_leak_into_default_room",
            ],
            env_extra={iso.ENV_ISOLATION_ROOT: str(parent)},
        )
        assert result.returncode == 0, (result.stdout + result.stderr)[-6000:]
        assert "3 passed" in result.stdout, result.stdout[-2000:]
        assert _isolation_roots(parent) == []
        _assert_real_untouched()
    finally:
        _cleanup_dedicated(parent)


def test_parallel_pytest_processes_use_distinct_roots(tmp_path: Path) -> None:
    parent = (tmp_path / "parallel-parent").resolve()
    parent.mkdir()
    procs: list[subprocess.Popen[str]] = []
    try:
        env = _child_env(
            {
                iso.ENV_ISOLATION_ROOT: str(parent),
                iso.ENV_KEEP_TEMP: "1",
            }
        )
        args = [
            sys.executable,
            "-m",
            "pytest",
            "backend/tests/test_room_isolation.py::test_room_ledger_and_meta_paths_live_under_temp_root",
            "-q",
            "-p",
            "no:cacheprovider",
            "--tb=short",
        ]
        for _ in range(2):
            procs.append(
                subprocess.Popen(
                    args,
                    cwd=str(REPO_ROOT),
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                )
            )
        outputs = [p.communicate(timeout=150) for p in procs]
        for proc, (stdout, stderr) in zip(procs, outputs):
            assert proc.returncode == 0, (stdout + stderr)[-4000:]

        roots = _isolation_roots(parent)
        assert len(roots) == 2, [str(p) for p in roots]
        markers = [_read_marker(r) for r in roots]
        assert len({m["pid"] for m in markers}) == 2
        assert len({m["session_root"] for m in markers}) == 2
        assert len({m["session_id"] for m in markers}) == 2
        for root, marker in zip(roots, markers):
            assert Path(marker["session_root"]).resolve() == root.resolve()
            assert root.resolve().is_relative_to(parent)
            dbs = _child_dbs(root)
            assert len(dbs) == 1, [str(p) for p in dbs]
            # Each process wrote only inside its own root; the shared parent
            # contains no stray default data directory.
            assert not (parent / "ledger.db").exists()
            assert not (parent / "rooms").exists()
        _assert_real_untouched()
    finally:
        for proc in procs:
            if proc.poll() is None:
                proc.kill()
        _cleanup_dedicated(parent)


@pytest.mark.parametrize("mode", ["os_exit", "keyboard", "fail"])
def test_abnormal_exit_stays_in_temp_root_and_leaves_real_save_untouched(
    tmp_path: Path, mode: str
) -> None:
    parent = (tmp_path / f"abnormal-{mode}").resolve()
    parent.mkdir()
    try:
        result = _run_child(
            [PROBE_TEST],
            env_extra={
                iso.ENV_ISOLATION_ROOT: str(parent),
                iso.ENV_KEEP_TEMP: "1",
                "IF_P0_PROBE_MODE": mode,
            },
        )
        if mode == "os_exit":
            assert result.returncode == 17, (result.stdout + result.stderr)[-3000:]
        elif mode == "fail":
            assert result.returncode == 1, (result.stdout + result.stderr)[-3000:]
            assert "P0.1 intentional failure probe" in (result.stdout + result.stderr)
        else:  # KeyboardInterrupt
            assert result.returncode != 0, (result.stdout + result.stderr)[-3000:]

        roots = _isolation_roots(parent)
        assert len(roots) == 1, [str(p) for p in roots]
        root = roots[0]
        assert root.resolve().is_relative_to(parent)
        marker = _read_marker(root)
        assert Path(marker["session_root"]).resolve() == root.resolve()
        assert marker["pid"] != os.getpid()

        dbs = _child_dbs(root)
        assert len(dbs) == 1, [str(p) for p in dbs]
        # The probe's write is preserved inside the temp root...
        accounts = _query_accounts(dbs[0])
        assert any(a.startswith(PROBE_ACCOUNT) for a in accounts), accounts[-5:]
        # ...and the shared parent / real save contain no stray data.
        assert not (parent / "ledger.db").exists()
        _assert_real_untouched()
    finally:
        _cleanup_dedicated(parent)


def test_external_env_is_overridden_and_keep_temp_keeps_root(tmp_path: Path) -> None:
    parent = (tmp_path / "override-parent").resolve()
    parent.mkdir()
    bogus_data = (parent / "bogus-data").resolve()
    bogus_data.mkdir()
    bogus_global = (parent / "bogus-global.db").resolve()
    try:
        result = _run_child(
            ["backend/tests/test_room_isolation.py::test_room_ledger_and_meta_paths_live_under_temp_root"],
            env_extra={
                iso.ENV_ISOLATION_ROOT: str(parent),
                iso.ENV_KEEP_TEMP: "1",
                iso.ENV_DATA_ROOT: str(bogus_data),
                iso.ENV_GLOBAL_DB: str(bogus_global),
            },
        )
        assert result.returncode == 0, (result.stdout + result.stderr)[-4000:]
        roots = _isolation_roots(parent)
        assert len(roots) == 1, [str(p) for p in roots]
        root = roots[0]
        marker = _read_marker(root)
        # Conftest ignored the externally supplied paths and used its own root.
        assert marker["original_env"][iso.ENV_DATA_ROOT] == str(bogus_data)
        assert marker["original_env"][iso.ENV_GLOBAL_DB] == str(bogus_global)
        assert Path(marker["session_root"]).resolve() == root.resolve()
        assert Path(os.environ.get(iso.ENV_DATA_ROOT) or "") != bogus_data
        assert _child_dbs(root), "child did not create its DB under the temp root"
        assert not (bogus_data / "ledger.db").exists()
        assert not bogus_global.exists()
        # IF_PYTEST_KEEP_TEMP keeps the session root for inspection.
        assert (root / "ISOLATION.json").is_file()
        _assert_real_untouched()
    finally:
        _cleanup_dedicated(parent)


def test_failed_baseline_init_aborts_before_collection(tmp_path: Path) -> None:
    parent = (tmp_path / "initfail-parent").resolve()
    parent.mkdir()
    try:
        result = _run_child(
            ["backend/tests/test_room_isolation.py::test_room_ledger_and_meta_paths_live_under_temp_root"],
            env_extra={
                iso.ENV_ISOLATION_ROOT: str(parent),
                iso.ENV_FAIL_INIT: "1",
            },
        )
        combined = result.stdout + result.stderr
        assert result.returncode != 0, combined[-3000:]
        assert "P0.1 test database isolation failed to initialise the baseline" in combined
        assert "aborting before collection" in combined
        assert "passed" not in result.stdout.lower(), result.stdout[-2000:]
        # Session root is preserved for diagnostics; no test root was created.
        roots = _isolation_roots(parent)
        assert len(roots) == 1, [str(p) for p in roots]
        assert (roots[0] / "ISOLATION.json").is_file()
        assert list(roots[0].glob("tests/t*")) == []
        _assert_real_untouched()
    finally:
        _cleanup_dedicated(parent)


def test_teardown_verification_failure_fails_the_run(tmp_path: Path) -> None:
    parent = (tmp_path / "verifyfail-parent").resolve()
    parent.mkdir()
    try:
        result = _run_child(
            ["backend/tests/test_room_isolation.py::test_room_ledger_and_meta_paths_live_under_temp_root"],
            env_extra={
                iso.ENV_ISOLATION_ROOT: str(parent),
                iso.ENV_FAIL_VERIFY: "1",
            },
        )
        combined = result.stdout + result.stderr
        assert result.returncode != 0, combined[-3000:]
        assert "P0.1 TEST DATABASE ISOLATION FAILURE" in combined
        assert "simulated real-data difference" in combined
        # Failure preserves the session root for diagnostics.
        roots = _isolation_roots(parent)
        assert len(roots) == 1, [str(p) for p in roots]
        _assert_real_untouched()
    finally:
        _cleanup_dedicated(parent)
