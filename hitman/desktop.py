"""Run Hitman as a macOS app: the same server, shown in a window of its own.

This is the entry point of ``Hitman.app`` (see ``packaging/macos``). The
terminal command in ``hitman.cli`` is unchanged and does not need anything this
module imports: pywebview is only imported inside ``main``, so the rest of the
project, its tests included, run without it.

What differs from the terminal command, and why:

- **The database lives in ~/Library/Application Support/Hitman.** An app opened
  from Finder starts in ``/``, which is read-only, so the terminal's
  ``data/hitman.db`` relative to the working directory cannot work here.
  ``HITMAN_DB`` still overrides it.
- **The port is chosen, not configured.** There is no command line to pass
  ``--port`` on, and the app must not collide with a ``hitman`` already
  running in a terminal on 8765.
- **Closing the window stops the server.** Nothing is left listening after the
  app is gone.
"""

from __future__ import annotations

import errno
import html
import logging
import os
import socket
import sys
import threading
import time
from pathlib import Path
from typing import TextIO

import uvicorn

from hitman.cli import HOST

APP_NAME = "Hitman"

# The page's origin includes its port, and the origin is what localStorage is
# keyed on — so a port that changed on every launch would forget the sidebar
# width each time. A fixed port keeps it; when that port is taken the app still
# starts, on whichever port the OS hands out. Distinct from the terminal's 8765
# and from the 8766 its "port in use" message suggests.
PREFERRED_PORT = 18765

# The app's own background, so the window does not flash white before the page
# has painted. Matches --bg in app.css.
BACKGROUND = "#16181d"

LOG_LIMIT_BYTES = 1_000_000

logger = logging.getLogger("hitman.desktop")


def data_dir() -> Path:
    return Path.home() / "Library" / "Application Support" / APP_NAME


def database_path() -> Path:
    override = os.environ.get("HITMAN_DB")
    return Path(override).expanduser() if override else data_dir() / "hitman.db"


def log_path() -> Path:
    # Not hitman.log: a launchd job running the terminal command may already
    # send its output there, and this file is deleted when it grows too long.
    return Path.home() / "Library" / "Logs" / APP_NAME / "app.log"


def loopback_socket(preferred_port: int = PREFERRED_PORT) -> socket.socket:
    """A socket bound to the loopback interface, ready to hand to uvicorn.

    Bound here rather than by uvicorn so the port is known before the server
    starts and nothing can take it in between.
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    # Matches how uvicorn binds, so a socket of the previous launch lingering
    # in TIME_WAIT does not push the app off its preferred port.
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind((HOST, preferred_port))
    except OSError as error:
        if error.errno != errno.EADDRINUSE:
            sock.close()
            raise
        sock.bind((HOST, 0))
    return sock


class Server:
    """The Hitman web app, served from a background thread.

    The window toolkit needs the main thread, so the server cannot have it.
    """

    def __init__(self, app, sock: socket.socket) -> None:
        self._sock = sock
        port = sock.getsockname()[1]
        self.url = f"http://{HOST}:{port}/"
        # log_config=None leaves uvicorn's loggers to the root logger, which
        # main points at the log file: a Finder-launched app has no terminal.
        config = uvicorn.Config(app, log_level="warning", log_config=None)
        self._server = uvicorn.Server(config)
        self._thread = threading.Thread(
            target=self._server.run,
            kwargs={"sockets": [sock]},
            name="hitman-server",
            daemon=True,
        )

    def start(self, timeout: float = 15.0) -> None:
        self._thread.start()
        deadline = time.monotonic() + timeout
        while not self._server.started:
            if not self._thread.is_alive():
                raise RuntimeError("the server stopped while starting; see the log for why")
            if time.monotonic() > deadline:
                raise RuntimeError(f"the server did not start within {timeout:.0f} seconds")
            time.sleep(0.05)

    def stop(self) -> None:
        """Shut down as Ctrl+C would, so performance tests in flight stop
        and the database is closed. Safe to call more than once."""
        self._server.should_exit = True
        if self._thread.is_alive():
            self._thread.join(timeout=10)
        self._sock.close()


class NativeBridge:
    """Exposed to the page as ``window.pywebview.api``.

    Only what the page cannot do for itself inside a WebKit view belongs here.
    """

    def copy_text(self, text: str) -> None:
        # WebKit allows a clipboard write only as part of the click that asked
        # for it, and "Copy as curl" writes after a round trip to the server.
        from AppKit import NSPasteboard, NSPasteboardTypeString

        board = NSPasteboard.generalPasteboard()
        board.clearContents()
        board.setString_forType_(text, NSPasteboardTypeString)


def error_page(problem: str, log: Path) -> str:
    """What the window shows when the server could not be started."""
    return f"""<!doctype html>
<html><head><meta charset="utf-8"><style>
  body {{ font: 14px -apple-system, sans-serif; background: {BACKGROUND}; color: #e6e8eb;
         margin: 0; padding: 48px; }}
  h1 {{ font-size: 18px; color: #f85149; margin-top: 0; }}
  code {{ background: #1e2127; padding: 2px 6px; border-radius: 4px; user-select: all; }}
</style></head><body>
  <h1>{APP_NAME} could not start</h1>
  <p>{html.escape(problem)}</p>
  <p>The details are in <code>{html.escape(str(log))}</code>.</p>
</body></html>"""


def _open_log() -> TextIO:
    """Send logging, and stderr when there is no terminal, to a file.

    Kept to the last megabyte or so: it only receives warnings, so it grows
    slowly, but nothing else ever trims it.
    """
    path = log_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and path.stat().st_size > LOG_LIMIT_BYTES:
        path.unlink()
    # Open for the life of the process, which is what closes it.
    stream = open(path, "a", encoding="utf-8", buffering=1)  # noqa: SIM115
    logging.basicConfig(
        stream=stream,
        level=logging.WARNING,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    if getattr(sys, "frozen", False):
        sys.stdout = sys.stderr = stream
    return stream


def main() -> None:
    import webview  # here, not at the top: only the app needs it

    _open_log()
    webview.settings["ALLOW_DOWNLOADS"] = True  # "Export CSV" is a download

    server = None
    try:
        from hitman.web.app import create_app

        server = Server(create_app(database_path()), loopback_socket())
        server.start()
    except Exception as error:
        logger.exception("Hitman could not start")
        if server is not None:
            server.stop()
        webview.create_window(
            APP_NAME,
            html=error_page(str(error), log_path()),
            width=640,
            height=320,
            background_color=BACKGROUND,
        )
        webview.start()
        return

    window = webview.create_window(
        APP_NAME,
        server.url,
        js_api=NativeBridge(),
        width=1400,
        height=900,
        min_size=(900, 600),
        background_color=BACKGROUND,
        # pywebview's default makes page text unselectable, which would leave
        # no way to copy part of a response body.
        text_select=True,
        zoomable=True,
    )
    # Runs on the main thread before the window goes, for the close button and
    # for Quit alike. Quit ends the process without returning from start(), so
    # this is the one place a clean shutdown can happen.
    window.events.closing += server.stop
    # Not private: localStorage keeps the sidebar width between launches.
    # Links that open in a new tab (the printable report, Export PDF) go to the
    # default browser, which can reach the server for as long as the app is open.
    webview.start(private_mode=False)
    server.stop()


if __name__ == "__main__":
    main()
