"""SQLite persistence for saved requests and send history.

The request is stored as one JSON column rather than spread across typed
columns, so adding a field to :class:`Request` needs no schema migration.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path

from hitman.core.loadtest import LoadResult, LoadTest
from hitman.core.models import KeyValue, Request, Response, normalize
from hitman.core.postman_import import FOLDER_SEPARATOR, ParsedCollection
from hitman.core.scenarios import Scenario, ScenarioResult
from hitman.core.variables import substitute

ACTIVE_ENVIRONMENT = "active_environment"
BACKFILLED_SUCCESS = "last_success_backfilled"

HISTORY_LIMIT = 500
STORED_BODY_LIMIT = 256 * 1024

# A run stores a full response per step, so it is capped harder than history
# and kept for fewer entries: twenty steps of 256 KB is a 5 MB row.
SCENARIO_RUN_LIMIT = 100
RUN_BODY_LIMIT = 64 * 1024

LOAD_RUN_LIMIT = 100

_SCHEMA = """
-- request_json is the checkpoint: the state as of the last explicit update.
-- draft_json is the working copy, written automatically while you edit, and
-- NULL when there is nothing unsaved. Rolling back is deleting the draft.
CREATE TABLE IF NOT EXISTS saved_requests (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  name         TEXT NOT NULL,
  folder       TEXT NOT NULL DEFAULT '',
  request_json TEXT NOT NULL,
  draft_json   TEXT,
  created_at   TEXT NOT NULL,
  updated_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS environments (
  id             INTEGER PRIMARY KEY AUTOINCREMENT,
  name           TEXT NOT NULL,
  variables_json TEXT NOT NULL,
  created_at     TEXT NOT NULL,
  updated_at     TEXT NOT NULL
);

-- One row per remembered preference. There is no session or user, so the
-- active environment is application state and belongs in the database.
CREATE TABLE IF NOT EXISTS settings (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

-- name and folder are mirrored out of scenario_json so the list can be
-- ordered in SQL, the same bargain the saved_requests table makes.
CREATE TABLE IF NOT EXISTS scenarios (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  name          TEXT NOT NULL,
  folder        TEXT NOT NULL DEFAULT '',
  scenario_json TEXT NOT NULL,
  created_at    TEXT NOT NULL,
  updated_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS scenario_runs (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  scenario_id   INTEGER,
  name          TEXT NOT NULL,
  engine        TEXT NOT NULL,
  environment   TEXT NOT NULL DEFAULT '',
  passed        INTEGER NOT NULL,
  passed_count  INTEGER NOT NULL DEFAULT 0,
  failed_count  INTEGER NOT NULL DEFAULT 0,
  skipped_count INTEGER NOT NULL DEFAULT 0,
  elapsed_ms    REAL,
  result_json   TEXT NOT NULL,
  created_at    TEXT NOT NULL
);

-- Performance tests. name and folder are mirrored out of test_json, as above.
CREATE TABLE IF NOT EXISTS load_tests (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  name       TEXT NOT NULL,
  folder     TEXT NOT NULL DEFAULT '',
  test_json  TEXT NOT NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

-- A run stores only its summary - counts, percentiles, the timeline - never a
-- response, so a row stays small however long the test ran.
CREATE TABLE IF NOT EXISTS load_runs (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  load_test_id INTEGER,
  name         TEXT NOT NULL,
  requests     INTEGER NOT NULL DEFAULT 0,
  failed       INTEGER NOT NULL DEFAULT 0,
  elapsed_ms   REAL,
  result_json  TEXT NOT NULL,
  created_at   TEXT NOT NULL
);

-- saved_request_id records which saved request a send came from, so the
-- history list can show its name. Deliberately not a foreign key: history
-- outlives the requests it came from, and a deleted one simply stops
-- resolving to a name.
CREATE TABLE IF NOT EXISTS history (
  id                    INTEGER PRIMARY KEY AUTOINCREMENT,
  saved_request_id      INTEGER,
  request_json          TEXT NOT NULL,
  engine                TEXT NOT NULL,
  status                INTEGER,
  reason                TEXT,
  elapsed_ms            REAL,
  size_bytes            INTEGER,
  content_type          TEXT,
  error                 TEXT,
  curl_exit_code        INTEGER,
  body_truncated        INTEGER NOT NULL DEFAULT 0,
  response_headers_json TEXT,
  response_body         TEXT,
  created_at            TEXT NOT NULL
);

-- The last 2xx response each saved request produced, kept as its own row
-- rather than as a pointer into history. History is trimmed to the most
-- recent HISTORY_LIMIT sends and can be cleared outright, and the whole point
-- of this table is to be able to read the body you got without sending the
-- request again — a copy that an unrelated burst of traffic can evict would
-- not do that. One row per saved request, replaced on each success, so the
-- cost is bounded by how many requests you have saved rather than by how
-- often you send them.
CREATE TABLE IF NOT EXISTS last_success (
  saved_request_id      INTEGER PRIMARY KEY,
  request_json          TEXT NOT NULL,
  engine                TEXT NOT NULL,
  status                INTEGER,
  reason                TEXT,
  elapsed_ms            REAL,
  size_bytes            INTEGER,
  content_type          TEXT,
  body_truncated        INTEGER NOT NULL DEFAULT 0,
  response_headers_json TEXT,
  response_body         TEXT,
  created_at            TEXT NOT NULL
);
"""


@dataclass
class SuccessSummary:
    """What a list can say about a saved request's last good send.

    The summary and the response are read separately on purpose: the sidebar is
    re-rendered on every action, and joining in a body of up to
    ``STORED_BODY_LIMIT`` per saved request to show a status badge would make
    every click pay for bodies nobody asked to see.
    """

    status: int | None
    reason: str
    elapsed_ms: float
    size_bytes: int
    created_at: str


@dataclass
class LastSuccess:
    """A saved request's last 2xx send, request and response both."""

    saved_request_id: int
    request: Request
    response: Response
    created_at: str


@dataclass
class SavedRequest:
    id: int
    name: str
    folder: str
    request: Request
    draft: Request | None
    created_at: str
    updated_at: str
    # None until the request has been sent successfully at least once. Carries
    # no response body; ``Store.last_success`` fetches that on demand.
    last_success: SuccessSummary | None = None

    @property
    def dirty(self) -> bool:
        """Whether there is work that the last update does not contain."""
        return self.draft is not None

    @property
    def editing(self) -> Request:
        """What the builder should show: the draft when there is one.

        Loading a request has to give you back what you were doing, not what
        you last committed — otherwise switching away to check another endpoint
        is the same as discarding your edits, which is the whole problem.
        """
        return self.draft if self.draft is not None else self.request


@dataclass
class Environment:
    id: int
    name: str
    variables: list[KeyValue]
    created_at: str
    updated_at: str

    def as_mapping(self) -> dict[str, str]:
        """Enabled variables only — a disabled row is not defined."""
        return {row.key: row.value for row in self.variables if row.enabled and row.key}


@dataclass
class SavedScenario:
    id: int
    scenario: Scenario
    created_at: str
    updated_at: str

    @property
    def name(self) -> str:
        return self.scenario.name

    @property
    def folder(self) -> str:
        return self.scenario.folder


@dataclass
class ScenarioRun:
    id: int
    scenario_id: int | None
    result: ScenarioResult
    created_at: str

    @property
    def passed(self) -> bool:
        return self.result.passed


@dataclass
class SavedLoadTest:
    id: int
    test: LoadTest
    created_at: str
    updated_at: str

    @property
    def name(self) -> str:
        return self.test.name

    @property
    def folder(self) -> str:
        return self.test.folder


@dataclass
class LoadRunRecord:
    """A finished performance test, as stored. The one in flight is a LoadRun."""

    id: int
    load_test_id: int | None
    result: LoadResult
    created_at: str


@dataclass
class HistoryEntry:
    id: int
    request: Request
    response: Response
    created_at: str
    saved_request_id: int | None = None
    # Read back through a join, so a request renamed after the fact shows its
    # current name, and a deleted one falls back to the URL.
    saved_name: str | None = None

    @property
    def label(self) -> str:
        """What the history list calls this send."""
        return self.saved_name or self.request.url


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Store:
    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        # check_same_thread=False because FastAPI runs sync endpoints on a
        # worker threadpool; the lock below serialises every access.
        self._conn = sqlite3.connect(self.path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._conn.executescript(_SCHEMA)
            self._migrate()
            self._conn.commit()

    def _migrate(self) -> None:
        """Bring an existing database up to the current schema and content.

        CREATE TABLE IF NOT EXISTS is a no-op on a table that already exists,
        so a column added after someone started using the app has to be
        applied here or their saved requests break on read.
        """
        columns = {
            row["name"] for row in self._conn.execute("PRAGMA table_info(saved_requests)")
        }
        if "folder" not in columns:
            self._conn.execute(
                "ALTER TABLE saved_requests ADD COLUMN folder TEXT NOT NULL DEFAULT ''"
            )
        if "draft_json" not in columns:
            # Nullable with no default: an existing request has no unsaved work.
            self._conn.execute("ALTER TABLE saved_requests ADD COLUMN draft_json TEXT")

        history_columns = {
            row["name"] for row in self._conn.execute("PRAGMA table_info(history)")
        }
        if "saved_request_id" not in history_columns:
            self._conn.execute("ALTER TABLE history ADD COLUMN saved_request_id INTEGER")

        scenario_columns = {
            row["name"] for row in self._conn.execute("PRAGMA table_info(scenarios)")
        }
        if "folder" not in scenario_columns:
            self._conn.execute(
                "ALTER TABLE scenarios ADD COLUMN folder TEXT NOT NULL DEFAULT ''"
            )

        self._backfill_successes()

    def _backfill_successes(self) -> None:
        """Seed last_success from history, once, for a database that predates it.

        History already holds successful responses; without this, every saved
        request would have to be sent once more before it had anything to show,
        which is the exact chore the table exists to remove. Only the newest
        2xx per saved request is taken, and only where the send recorded which
        request it came from — the content match history uses for naming
        depends on the active environment, and a guess is not worth keeping.

        Guarded by a settings flag rather than by the table being empty, so
        responses deleted on purpose do not come back at the next startup.
        """
        done = self._conn.execute(
            "SELECT 1 FROM settings WHERE key = ?", (BACKFILLED_SUCCESS,)
        ).fetchone()
        if done:
            return
        self._conn.execute(
            "INSERT OR IGNORE INTO last_success (saved_request_id, request_json,"
            " engine, status, reason, elapsed_ms, size_bytes, content_type,"
            " body_truncated, response_headers_json, response_body, created_at)"
            " SELECT h.saved_request_id, h.request_json, h.engine, h.status,"
            " h.reason, h.elapsed_ms, h.size_bytes, h.content_type,"
            " h.body_truncated, h.response_headers_json, h.response_body,"
            " h.created_at"
            " FROM history h"
            # The join drops entries whose saved request has since been deleted.
            " JOIN saved_requests s ON s.id = h.saved_request_id"
            " WHERE h.status BETWEEN 200 AND 299 AND h.error IS NULL"
            # Highest id wins: one row per saved request, the most recent one.
            " AND h.id = (SELECT MAX(h2.id) FROM history h2"
            "   WHERE h2.saved_request_id = h.saved_request_id"
            "   AND h2.status BETWEEN 200 AND 299 AND h2.error IS NULL)"
        )
        self._conn.execute(
            "INSERT INTO settings (key, value) VALUES (?, '1')"
            " ON CONFLICT(key) DO NOTHING",
            (BACKFILLED_SUCCESS,),
        )

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # --- saved requests -------------------------------------------------

    def save_request(self, name: str, request: Request, folder: str = "") -> int:
        payload = json.dumps(normalize(request).to_dict())
        stamp = _now()
        with self._lock:
            cursor = self._conn.execute(
                "INSERT INTO saved_requests (name, folder, request_json, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (name, folder.strip(), payload, stamp, stamp),
            )
            self._conn.commit()
            return int(cursor.lastrowid)

    def update_request(
        self, request_id: int, name: str, request: Request, folder: str = ""
    ) -> None:
        """Move the checkpoint to this state. The draft is now moot, so it goes."""
        with self._lock:
            self._conn.execute(
                "UPDATE saved_requests SET name = ?, folder = ?, request_json = ?,"
                " draft_json = NULL, updated_at = ? WHERE id = ?",
                (
                    name,
                    folder.strip(),
                    json.dumps(normalize(request).to_dict()),
                    _now(),
                    request_id,
                ),
            )
            self._conn.commit()

    def save_draft(self, request_id: int, request: Request) -> bool:
        """Record unsaved work against a saved request. Returns whether it kept one.

        Stored **verbatim**, unlike the checkpoint, which goes through
        ``normalize``. Normalising a draft would drop the rows you had just
        toggled off and fold a half-typed query string into the params table —
        it would edit the very thing whose job is to come back exactly as you
        left it.

        A draft identical to the checkpoint is deleted rather than stored, so
        typing a character and deleting it again does not leave the request
        looking permanently unsaved. The test is exact equality: anything the
        checkpoint cannot express — a disabled header, say — counts as unsaved,
        because the safe direction to fail in is keeping work, not dropping it.
        """
        current = self.get_request(request_id)
        if current is None:
            return False
        if request == current.request:
            self.clear_draft(request_id)
            return False
        with self._lock:
            self._conn.execute(
                "UPDATE saved_requests SET draft_json = ? WHERE id = ?",
                (json.dumps(request.to_dict()), request_id),
            )
            self._conn.commit()
        return True

    def clear_draft(self, request_id: int) -> None:
        """Discard unsaved work, leaving the checkpoint as the only state."""
        with self._lock:
            self._conn.execute(
                "UPDATE saved_requests SET draft_json = NULL WHERE id = ?", (request_id,)
            )
            self._conn.commit()

    def duplicate_request(self, request_id: int) -> int | None:
        """Copy a saved request, into the same folder, under a free name."""
        original = self.get_request(request_id)
        if original is None:
            return None
        taken = {item.name for item in self.list_requests() if item.folder == original.folder}
        name = f"{original.name} (copy)"
        suffix = 2
        while name in taken:
            name = f"{original.name} (copy {suffix})"
            suffix += 1
        return self.save_request(name, original.request, original.folder)

    def list_folders(self) -> list[str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT DISTINCT folder FROM saved_requests WHERE folder <> ''"
                " ORDER BY folder"
            ).fetchall()
        return [row["folder"] for row in rows]

    def grouped_requests(self) -> list[tuple[str, list[SavedRequest]]]:
        """Saved requests as (folder, items), folders first and unfiled last."""
        groups: dict[str, list[SavedRequest]] = {}
        for item in self.list_requests():
            groups.setdefault(item.folder, []).append(item)
        return sorted(groups.items(), key=lambda pair: (pair[0] == "", pair[0]))

    def get_request(self, request_id: int) -> SavedRequest | None:
        with self._lock:
            row = self._conn.execute(
                _SAVED_SELECT + " WHERE r.id = ?", (request_id,)
            ).fetchone()
        return _row_to_saved(row) if row else None

    def list_requests(self) -> list[SavedRequest]:
        with self._lock:
            rows = self._conn.execute(
                # Folders first, then unfiled; alphabetical within each.
                _SAVED_SELECT + " ORDER BY (r.folder = '') ASC, r.folder ASC, r.name ASC"
            ).fetchall()
        return [_row_to_saved(row) for row in rows]

    def last_success(self, request_id: int) -> LastSuccess | None:
        """The last 2xx send of a saved request, body included.

        Read on demand rather than with the list: this is the one call that
        carries a response body.
        """
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM last_success WHERE saved_request_id = ?", (request_id,)
            ).fetchone()
        return _row_to_last_success(row) if row else None

    def forget_success(self, request_id: int) -> None:
        """Drop the kept response, leaving the saved request itself alone."""
        with self._lock:
            self._conn.execute(
                "DELETE FROM last_success WHERE saved_request_id = ?", (request_id,)
            )
            self._conn.commit()

    def delete_request(self, request_id: int) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM saved_requests WHERE id = ?", (request_id,))
            # No foreign key to cascade through, and ids are reused by
            # AUTOINCREMENT only after the table is emptied — but a stale row
            # here would attach an old response to a future request, so it goes.
            self._conn.execute(
                "DELETE FROM last_success WHERE saved_request_id = ?", (request_id,)
            )
            self._conn.commit()

    def import_collection(self, collection: ParsedCollection) -> tuple[str, int | None]:
        """Save a parsed collection. Returns its folder and its environment, if any.

        One transaction, so a failure halfway leaves nothing behind to clean
        up by hand. Importing the same file twice files the second copy under
        a new folder name: mixed into the first, the two could not be told
        apart, and requests you had since edited would sit beside their
        originals.
        """
        stamp = _now()
        with self._lock, self._conn:
            taken = {
                row["name"]
                for row in self._conn.execute(
                    "SELECT folder AS name FROM saved_requests"
                    " UNION SELECT name FROM environments"
                )
            }
            label = collection.name
            suffix = 2
            while any(
                name == label or name.startswith(label + FOLDER_SEPARATOR) for name in taken
            ):
                label = f"{collection.name} ({suffix})"
                suffix += 1

            self._conn.executemany(
                "INSERT INTO saved_requests (name, folder, request_json, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?)",
                [
                    (
                        item.name,
                        FOLDER_SEPARATOR.join(part for part in (label, item.folder) if part),
                        json.dumps(normalize(item.request).to_dict()),
                        stamp,
                        stamp,
                    )
                    for item in collection.requests
                ],
            )
            if not collection.variables:
                return label, None
            cursor = self._conn.execute(
                "INSERT INTO environments (name, variables_json, created_at, updated_at)"
                " VALUES (?, ?, ?, ?)",
                (label, _dump_vars(collection.variables), stamp, stamp),
            )
            return label, int(cursor.lastrowid)

    # --- environments ---------------------------------------------------

    def save_environment(self, name: str, variables: list[KeyValue]) -> int:
        stamp = _now()
        with self._lock:
            cursor = self._conn.execute(
                "INSERT INTO environments (name, variables_json, created_at, updated_at)"
                " VALUES (?, ?, ?, ?)",
                (name, _dump_vars(variables), stamp, stamp),
            )
            self._conn.commit()
            return int(cursor.lastrowid)

    def update_environment(self, env_id: int, name: str, variables: list[KeyValue]) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE environments SET name = ?, variables_json = ?, updated_at = ?"
                " WHERE id = ?",
                (name, _dump_vars(variables), _now(), env_id),
            )
            self._conn.commit()

    def get_environment(self, env_id: int) -> Environment | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM environments WHERE id = ?", (env_id,)
            ).fetchone()
        return _row_to_env(row) if row else None

    def list_environments(self) -> list[Environment]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM environments ORDER BY name").fetchall()
        return [_row_to_env(row) for row in rows]

    def delete_environment(self, env_id: int) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM environments WHERE id = ?", (env_id,))
            # Deleting the active environment must not leave a dangling id.
            self._conn.execute(
                "DELETE FROM settings WHERE key = ? AND value = ?",
                (ACTIVE_ENVIRONMENT, str(env_id)),
            )
            self._conn.commit()

    def set_active_environment(self, env_id: int | None) -> None:
        with self._lock:
            if env_id is None:
                self._conn.execute("DELETE FROM settings WHERE key = ?", (ACTIVE_ENVIRONMENT,))
            else:
                self._conn.execute(
                    "INSERT INTO settings (key, value) VALUES (?, ?)"
                    " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (ACTIVE_ENVIRONMENT, str(env_id)),
                )
            self._conn.commit()

    def active_environment(self) -> Environment | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM settings WHERE key = ?", (ACTIVE_ENVIRONMENT,)
            ).fetchone()
        if row is None:
            return None
        # The row may point at an environment deleted by another route.
        return self.get_environment(int(row["value"]))

    # --- scenarios ------------------------------------------------------

    def save_scenario(self, scenario: Scenario) -> int:
        stamp = _now()
        scenario = replace(scenario, folder=scenario.folder.strip())
        with self._lock:
            cursor = self._conn.execute(
                "INSERT INTO scenarios (name, folder, scenario_json, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (
                    scenario.name,
                    scenario.folder,
                    json.dumps(scenario.to_dict()),
                    stamp,
                    stamp,
                ),
            )
            self._conn.commit()
            return int(cursor.lastrowid)

    def update_scenario(self, scenario_id: int, scenario: Scenario) -> None:
        scenario = replace(scenario, folder=scenario.folder.strip())
        with self._lock:
            self._conn.execute(
                "UPDATE scenarios SET name = ?, folder = ?, scenario_json = ?,"
                " updated_at = ? WHERE id = ?",
                (
                    scenario.name,
                    scenario.folder,
                    json.dumps(scenario.to_dict()),
                    _now(),
                    scenario_id,
                ),
            )
            self._conn.commit()

    def get_scenario(self, scenario_id: int) -> SavedScenario | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM scenarios WHERE id = ?", (scenario_id,)
            ).fetchone()
        return _row_to_scenario(row) if row else None

    def list_scenarios(self) -> list[SavedScenario]:
        with self._lock:
            rows = self._conn.execute(
                # Folders first, then unfiled; alphabetical within each.
                "SELECT * FROM scenarios ORDER BY (folder = '') ASC, folder ASC, name ASC"
            ).fetchall()
        return [_row_to_scenario(row) for row in rows]

    def list_scenario_folders(self) -> list[str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT DISTINCT folder FROM scenarios WHERE folder <> '' ORDER BY folder"
            ).fetchall()
        return [row["folder"] for row in rows]

    def grouped_scenarios(self) -> list[tuple[str, list[SavedScenario]]]:
        """Scenarios as (folder, items), folders first and unfiled last."""
        groups: dict[str, list[SavedScenario]] = {}
        for item in self.list_scenarios():
            groups.setdefault(item.folder, []).append(item)
        return sorted(groups.items(), key=lambda pair: (pair[0] == "", pair[0]))

    def delete_scenario(self, scenario_id: int) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM scenarios WHERE id = ?", (scenario_id,))
            # Past runs outlive the scenario: they are a record of what
            # happened, and losing them would rewrite history. Only the link
            # back to a scenario that no longer exists is cleared.
            self._conn.execute(
                "UPDATE scenario_runs SET scenario_id = NULL WHERE scenario_id = ?",
                (scenario_id,),
            )
            self._conn.commit()

    def duplicate_scenario(self, scenario_id: int) -> int | None:
        original = self.get_scenario(scenario_id)
        if original is None:
            return None
        taken = {
            item.scenario.name
            for item in self.list_scenarios()
            if item.folder == original.folder
        }
        name = f"{original.scenario.name} (copy)"
        suffix = 2
        while name in taken:
            name = f"{original.scenario.name} (copy {suffix})"
            suffix += 1
        return self.save_scenario(replace(original.scenario, name=name))

    # --- scenario runs --------------------------------------------------

    def add_scenario_run(self, scenario_id: int | None, result: ScenarioResult) -> int:
        payload = json.dumps(_trim_run(result).to_dict())
        with self._lock:
            cursor = self._conn.execute(
                "INSERT INTO scenario_runs (scenario_id, name, engine, environment, passed,"
                " passed_count, failed_count, skipped_count, elapsed_ms, result_json,"
                " created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    scenario_id,
                    result.name,
                    result.engine,
                    result.environment,
                    int(result.passed),
                    result.count("passed"),
                    result.count("failed"),
                    result.count("skipped"),
                    result.elapsed_ms,
                    payload,
                    _now(),
                ),
            )
            run_id = int(cursor.lastrowid)
            self._conn.execute(
                "DELETE FROM scenario_runs WHERE id NOT IN"
                " (SELECT id FROM scenario_runs ORDER BY id DESC LIMIT ?)",
                (SCENARIO_RUN_LIMIT,),
            )
            self._conn.commit()
            return run_id

    def list_scenario_runs(self, limit: int = 20) -> list[ScenarioRun]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM scenario_runs ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [_row_to_run(row) for row in rows]

    def get_scenario_run(self, run_id: int) -> ScenarioRun | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM scenario_runs WHERE id = ?", (run_id,)
            ).fetchone()
        return _row_to_run(row) if row else None

    def clear_scenario_runs(self) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM scenario_runs")
            self._conn.commit()

    # --- performance tests ----------------------------------------------

    def save_load_test(self, test: LoadTest) -> int:
        stamp = _now()
        test = replace(test, folder=test.folder.strip())
        with self._lock:
            cursor = self._conn.execute(
                "INSERT INTO load_tests (name, folder, test_json, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (test.name, test.folder, json.dumps(test.to_dict()), stamp, stamp),
            )
            self._conn.commit()
            return int(cursor.lastrowid)

    def update_load_test(self, load_test_id: int, test: LoadTest) -> None:
        test = replace(test, folder=test.folder.strip())
        with self._lock:
            self._conn.execute(
                "UPDATE load_tests SET name = ?, folder = ?, test_json = ?, updated_at = ?"
                " WHERE id = ?",
                (test.name, test.folder, json.dumps(test.to_dict()), _now(), load_test_id),
            )
            self._conn.commit()

    def get_load_test(self, load_test_id: int) -> SavedLoadTest | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM load_tests WHERE id = ?", (load_test_id,)
            ).fetchone()
        return _row_to_load_test(row) if row else None

    def list_load_tests(self) -> list[SavedLoadTest]:
        with self._lock:
            rows = self._conn.execute(
                # Folders first, then unfiled; alphabetical within each.
                "SELECT * FROM load_tests ORDER BY (folder = '') ASC, folder ASC, name ASC"
            ).fetchall()
        return [_row_to_load_test(row) for row in rows]

    def list_load_test_folders(self) -> list[str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT DISTINCT folder FROM load_tests WHERE folder <> '' ORDER BY folder"
            ).fetchall()
        return [row["folder"] for row in rows]

    def grouped_load_tests(self) -> list[tuple[str, list[SavedLoadTest]]]:
        """Performance tests as (folder, items), folders first and unfiled last."""
        groups: dict[str, list[SavedLoadTest]] = {}
        for item in self.list_load_tests():
            groups.setdefault(item.folder, []).append(item)
        return sorted(groups.items(), key=lambda pair: (pair[0] == "", pair[0]))

    def delete_load_test(self, load_test_id: int) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM load_tests WHERE id = ?", (load_test_id,))
            # Past runs outlive the test, as scenario runs outlive scenarios.
            self._conn.execute(
                "UPDATE load_runs SET load_test_id = NULL WHERE load_test_id = ?",
                (load_test_id,),
            )
            self._conn.commit()

    def duplicate_load_test(self, load_test_id: int) -> int | None:
        original = self.get_load_test(load_test_id)
        if original is None:
            return None
        taken = {item.name for item in self.list_load_tests() if item.folder == original.folder}
        name = f"{original.name} (copy)"
        suffix = 2
        while name in taken:
            name = f"{original.name} (copy {suffix})"
            suffix += 1
        return self.save_load_test(replace(original.test, name=name))

    def add_load_run(self, load_test_id: int | None, result: LoadResult) -> int:
        with self._lock:
            cursor = self._conn.execute(
                "INSERT INTO load_runs (load_test_id, name, requests, failed, elapsed_ms,"
                " result_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    load_test_id,
                    result.name,
                    result.requests,
                    result.failed,
                    result.elapsed_ms,
                    json.dumps(result.to_dict()),
                    _now(),
                ),
            )
            run_id = int(cursor.lastrowid)
            self._conn.execute(
                "DELETE FROM load_runs WHERE id NOT IN"
                " (SELECT id FROM load_runs ORDER BY id DESC LIMIT ?)",
                (LOAD_RUN_LIMIT,),
            )
            self._conn.commit()
            return run_id

    def list_load_runs(self, limit: int = 20) -> list[LoadRunRecord]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM load_runs ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [_row_to_load_run(row) for row in rows]

    def get_load_run(self, run_id: int) -> LoadRunRecord | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM load_runs WHERE id = ?", (run_id,)
            ).fetchone()
        return _row_to_load_run(row) if row else None

    def clear_load_runs(self) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM load_runs")
            self._conn.commit()

    # --- history --------------------------------------------------------

    def add_history(
        self, request: Request, response: Response, saved_request_id: int | None = None
    ) -> int:
        """Record a send, and keep it as the saved request's last good response.

        The second part only happens for a 2xx sent from a saved request, and
        is what makes a successful body readable later without sending again.
        It rides along here rather than being a second call from the route so
        that there is exactly one write path for "a send happened", and so the
        two rows land in one transaction.
        """
        with self._lock:
            cursor = self._conn.execute(
                "INSERT INTO history (saved_request_id, request_json, engine, status,"
                " reason, elapsed_ms, size_bytes, content_type, error, curl_exit_code,"
                " body_truncated, response_headers_json, response_body, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    saved_request_id,
                    json.dumps(normalize(request).to_dict()),
                    response.engine,
                    response.status,
                    response.reason,
                    response.elapsed_ms,
                    response.size_bytes,
                    response.content_type,
                    response.error,
                    response.curl_exit_code,
                    int(response.body_truncated),
                    json.dumps([list(pair) for pair in response.headers]),
                    response.body[:STORED_BODY_LIMIT],
                    _now(),
                ),
            )
            entry_id = int(cursor.lastrowid)
            if saved_request_id is not None and response.ok:
                self._keep_success(saved_request_id, request, response)
            # Keep the database from growing without bound.
            self._conn.execute(
                "DELETE FROM history WHERE id NOT IN"
                " (SELECT id FROM history ORDER BY id DESC LIMIT ?)",
                (HISTORY_LIMIT,),
            )
            self._conn.commit()
            return entry_id

    def _keep_success(
        self, saved_request_id: int, request: Request, response: Response
    ) -> None:
        """Replace the saved request's kept response. The lock must be held.

        An upsert, not an append: only the latest success is of interest, and
        a row per success would reintroduce the unbounded growth that history
        is trimmed to avoid.
        """
        body = response.body[:STORED_BODY_LIMIT]
        self._conn.execute(
            "INSERT INTO last_success (saved_request_id, request_json, engine,"
            " status, reason, elapsed_ms, size_bytes, content_type,"
            " body_truncated, response_headers_json, response_body, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(saved_request_id) DO UPDATE SET"
            " request_json = excluded.request_json, engine = excluded.engine,"
            " status = excluded.status, reason = excluded.reason,"
            " elapsed_ms = excluded.elapsed_ms, size_bytes = excluded.size_bytes,"
            " content_type = excluded.content_type,"
            " body_truncated = excluded.body_truncated,"
            " response_headers_json = excluded.response_headers_json,"
            " response_body = excluded.response_body,"
            " created_at = excluded.created_at",
            (
                saved_request_id,
                json.dumps(normalize(request).to_dict()),
                response.engine,
                response.status,
                response.reason,
                response.elapsed_ms,
                response.size_bytes,
                response.content_type,
                # Truncated for display if the engine said so, or if storing it
                # just now cost it its tail.
                int(response.body_truncated or len(response.body) > len(body)),
                json.dumps([list(pair) for pair in response.headers]),
                body,
                _now(),
            ),
        )

    def list_history(self, limit: int = 100) -> list[HistoryEntry]:
        with self._lock:
            rows = self._conn.execute(
                _HISTORY_SELECT + " ORDER BY h.id DESC LIMIT ?", (limit,)
            ).fetchall()
        return self._named([_row_to_history(row) for row in rows])

    def get_history(self, entry_id: int) -> HistoryEntry | None:
        with self._lock:
            row = self._conn.execute(
                _HISTORY_SELECT + " WHERE h.id = ?", (entry_id,)
            ).fetchone()
        if row is None:
            return None
        return self._named([_row_to_history(row)])[0]

    def _named(self, entries: list[HistoryEntry]) -> list[HistoryEntry]:
        """Fill in a name for entries that carry no link to a saved request.

        The link is only recorded for sends made from a loaded saved request.
        A send typed by hand, imported from curl, or replayed still deserves the
        name if it is, in substance, a request you have saved — which is the
        question the history list is really answering.

        Matching is on the fully resolved request, so a saved
        ``{{base_url}}/users`` is compared as what it would actually send. That
        makes the match depend on the active environment: switch environments
        and an old entry stops resolving to a name, which is correct, because
        under this environment it is no longer that request.
        """
        unlinked = [entry for entry in entries if entry.saved_name is None]
        if not unlinked:
            return entries  # every entry already knows its name

        # Outside the lock above, deliberately: threading.Lock is not
        # reentrant and both calls below take it.
        table = self._saved_signatures()
        for entry in unlinked:
            entry.saved_name = table.get(_signature(entry.request))
        return entries

    def _saved_signatures(self) -> dict[str, str]:
        """Resolved-request signature -> name, for every saved request."""
        environment = self.active_environment()
        variables = environment.as_mapping() if environment else {}
        table: dict[str, str] = {}
        for item in self.list_requests():
            resolved = substitute(item.request, variables).request if variables else item.request
            # First wins: list_requests is ordered, so two saved requests with
            # identical content always resolve to the same one of their names.
            table.setdefault(_signature(resolved), item.name)
        return table

    def clear_history(self) -> None:
        """Empty the history list.

        Deliberately leaves ``last_success`` alone: clearing a long list of
        sends is housekeeping, and it should not cost you the one response per
        saved request that you kept in order to read it later.
        """
        with self._lock:
            self._conn.execute("DELETE FROM history")
            self._conn.commit()


def _trim_run(result: ScenarioResult) -> ScenarioResult:
    """Cap the stored body of every step without touching the caller's copy."""
    steps = []
    for step in result.steps:
        if step.response is not None and len(step.response.body) > RUN_BODY_LIMIT:
            step = replace(
                step,
                response=replace(
                    step.response,
                    body=step.response.body[:RUN_BODY_LIMIT],
                    body_truncated=True,
                ),
            )
        steps.append(step)
    return replace(result, steps=steps)


def _row_to_scenario(row: sqlite3.Row) -> SavedScenario:
    return SavedScenario(
        id=row["id"],
        scenario=Scenario.from_dict(json.loads(row["scenario_json"])),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _row_to_run(row: sqlite3.Row) -> ScenarioRun:
    return ScenarioRun(
        id=row["id"],
        scenario_id=row["scenario_id"],
        result=ScenarioResult.from_dict(json.loads(row["result_json"])),
        created_at=row["created_at"],
    )


def _row_to_load_test(row: sqlite3.Row) -> SavedLoadTest:
    return SavedLoadTest(
        id=row["id"],
        test=LoadTest.from_dict(json.loads(row["test_json"])),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _row_to_load_run(row: sqlite3.Row) -> LoadRunRecord:
    return LoadRunRecord(
        id=row["id"],
        load_test_id=row["load_test_id"],
        result=LoadResult.from_dict(json.loads(row["result_json"])),
        created_at=row["created_at"],
    )


def _dump_vars(variables: list[KeyValue]) -> str:
    return json.dumps([{"key": v.key, "value": v.value, "enabled": v.enabled} for v in variables])


def _row_to_env(row: sqlite3.Row) -> Environment:
    return Environment(
        id=row["id"],
        name=row["name"],
        variables=[KeyValue(**item) for item in json.loads(row["variables_json"])],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


# LEFT JOIN, so a request that has never succeeded still comes back - just
# without a summary. The last_success columns are aliased because the two
# tables both have status-of-the-row timestamps named created_at.
_SAVED_SELECT = (
    "SELECT r.*, k.status AS ok_status, k.reason AS ok_reason,"
    " k.elapsed_ms AS ok_elapsed_ms, k.size_bytes AS ok_size_bytes,"
    " k.created_at AS ok_created_at"
    " FROM saved_requests r"
    " LEFT JOIN last_success k ON k.saved_request_id = r.id"
)


def _row_to_saved(row: sqlite3.Row) -> SavedRequest:
    draft = row["draft_json"]
    keys = row.keys()
    # The summary is absent, not empty, for a request that has never returned
    # 2xx - and absent too for a caller that selected the table on its own.
    summary = None
    if "ok_created_at" in keys and row["ok_created_at"]:
        summary = SuccessSummary(
            status=row["ok_status"],
            reason=row["ok_reason"] or "",
            elapsed_ms=row["ok_elapsed_ms"] or 0.0,
            size_bytes=row["ok_size_bytes"] or 0,
            created_at=row["ok_created_at"],
        )
    return SavedRequest(
        id=row["id"],
        name=row["name"],
        folder=row["folder"],
        request=Request.from_dict(json.loads(row["request_json"])),
        draft=Request.from_dict(json.loads(draft)) if draft else None,
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        last_success=summary,
    )


def _row_to_last_success(row: sqlite3.Row) -> LastSuccess:
    return LastSuccess(
        saved_request_id=row["saved_request_id"],
        request=Request.from_dict(json.loads(row["request_json"])),
        response=Response(
            engine=row["engine"],
            status=row["status"],
            reason=row["reason"] or "",
            # JSON has no tuples; restore them so Response compares equal.
            headers=[tuple(pair) for pair in json.loads(row["response_headers_json"] or "[]")],
            body=row["response_body"] or "",
            body_truncated=bool(row["body_truncated"]),
            size_bytes=row["size_bytes"] or 0,
            elapsed_ms=row["elapsed_ms"] or 0.0,
            content_type=row["content_type"] or "",
        ),
        created_at=row["created_at"],
    )


def _signature(request: Request) -> str:
    """A comparable form of a request, for asking "are these the same send?".

    normalize is what makes it comparable at all: it splits a query string out
    of the URL, drops disabled rows and spells out an implied Content-Type, so
    two requests that differ only in how they were typed compare equal.
    """
    return json.dumps(normalize(request).to_dict(), sort_keys=True)


# LEFT JOIN, so an entry whose saved request was deleted still comes back —
# just without a name.
_HISTORY_SELECT = (
    "SELECT h.*, s.name AS saved_name FROM history h"
    " LEFT JOIN saved_requests s ON s.id = h.saved_request_id"
)


def _row_to_history(row: sqlite3.Row) -> HistoryEntry:
    return HistoryEntry(
        id=row["id"],
        saved_request_id=row["saved_request_id"],
        saved_name=row["saved_name"],
        request=Request.from_dict(json.loads(row["request_json"])),
        response=Response(
            engine=row["engine"],
            status=row["status"],
            reason=row["reason"] or "",
            # JSON has no tuples; restore them so Response compares equal.
            headers=[tuple(pair) for pair in json.loads(row["response_headers_json"] or "[]")],
            body=row["response_body"] or "",
            body_truncated=bool(row["body_truncated"]),
            size_bytes=row["size_bytes"] or 0,
            elapsed_ms=row["elapsed_ms"] or 0.0,
            content_type=row["content_type"] or "",
            error=row["error"],
            curl_exit_code=row["curl_exit_code"],
        ),
        created_at=row["created_at"],
    )
