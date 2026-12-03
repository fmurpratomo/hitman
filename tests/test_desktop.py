"""The macOS app's entry point, minus the window.

pywebview is not a dependency of the project, so nothing here may need it.
"""

import socket
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from hitman import desktop


def test_importing_the_module_does_not_need_pywebview():
    """The terminal command and the test suite must run without it installed."""
    probe = "import sys, hitman.desktop; print('webview' in sys.modules)"
    out = subprocess.run(
        [sys.executable, "-c", probe], capture_output=True, text=True, check=True
    ).stdout
    assert out.strip() == "False"


def test_the_database_lives_in_application_support(monkeypatch, tmp_path):
    """Finder starts an app in /, so a path relative to it cannot be written."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("HITMAN_DB", raising=False)
    assert desktop.database_path() == (
        tmp_path / "Library" / "Application Support" / "Hitman" / "hitman.db"
    )


def test_hitman_db_still_overrides_the_database(monkeypatch, tmp_path):
    monkeypatch.setenv("HITMAN_DB", str(tmp_path / "elsewhere.db"))
    assert desktop.database_path() == tmp_path / "elsewhere.db"


def test_the_log_lives_in_library_logs(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    assert desktop.log_path() == tmp_path / "Library" / "Logs" / "Hitman" / "app.log"


def test_the_log_is_not_the_one_a_launchd_job_would_use():
    """The app trims its log by deleting it; it must never take another's."""
    assert desktop.log_path().name != "hitman.log"


def test_the_socket_is_bound_to_loopback_only(closed_port):
    sock = desktop.loopback_socket(closed_port)
    try:
        assert sock.getsockname() == ("127.0.0.1", closed_port)
    finally:
        sock.close()


def test_a_taken_port_falls_back_to_any_free_one():
    """A terminal hitman, or a second copy, must not stop the app starting."""
    holder = socket.socket()
    holder.bind(("127.0.0.1", 0))
    holder.listen(1)
    taken = holder.getsockname()[1]
    try:
        sock = desktop.loopback_socket(taken)
        try:
            host, port = sock.getsockname()
            assert host == "127.0.0.1"
            assert port not in (taken, 0)
        finally:
            sock.close()
    finally:
        holder.close()


def test_the_preferred_port_is_not_the_terminals():
    from hitman.cli import build_parser

    terminal_default = build_parser().parse_args([]).port
    # 8766 is what the terminal's "port in use" message suggests trying.
    assert desktop.PREFERRED_PORT not in (terminal_default, terminal_default + 1)


@pytest.fixture
def server(tmp_path):
    from hitman.web.app import create_app

    running = desktop.Server(create_app(tmp_path / "app.db"), desktop.loopback_socket(0))
    yield running
    running.stop()


def test_the_server_serves_the_app_and_stops(server):
    server.start()
    assert server.url.startswith("http://127.0.0.1:")
    assert httpx.get(server.url).status_code == 200

    server.stop()
    with pytest.raises(httpx.ConnectError):
        httpx.get(server.url, timeout=2)


def test_stopping_twice_is_harmless(server):
    """The window's closing handler and the end of main both stop it."""
    server.start()
    server.stop()
    server.stop()


def test_a_server_that_dies_while_starting_is_reported(tmp_path):
    from hitman.web.app import create_app

    app = create_app(tmp_path / "app.db")
    sock = desktop.loopback_socket(0)
    broken = desktop.Server(app, sock)
    sock.close()  # uvicorn cannot serve on a closed socket
    with pytest.raises(RuntimeError):
        broken.start(timeout=5)


def test_the_error_page_escapes_the_problem():
    page = desktop.error_page("<script>alert(1)</script>", Path("/tmp/<x>.log"))
    assert "<script>alert(1)" not in page
    assert "&lt;script&gt;" in page
    assert "/tmp/&lt;x&gt;.log" in page
