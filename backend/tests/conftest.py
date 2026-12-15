import os


def pytest_sessionstart(session):
    # Legacy API tests predate player session tokens and exercise business
    # handlers directly with actor ids.  Security tests opt in to strict mode
    # with monkeypatch.setenv("IF_AUTH_REQUIRED", "1") in their own fixtures.
    os.environ.setdefault("IF_AUTH_REQUIRED", "0")
