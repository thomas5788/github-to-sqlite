import json
import sqlite3
import tempfile
import unittest
import threading
from http.client import HTTPConnection
from datetime import datetime, timedelta, timezone
from pathlib import Path

from github_to_sqlite.query import read_issue
from github_to_sqlite.server import MirrorServer


class MirrorQueryTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="cyrus-mirror-")
        self.addCleanup(self.directory.cleanup)
        self.database = Path(self.directory.name) / "github.db"
        self.state = Path(self.directory.name) / "last.json"

    def create_mirror(self):
        with sqlite3.connect(self.database) as connection:
            connection.executescript("""
                create table repos (id integer, full_name text);
                create table issues (id integer, repo integer, number integer, title text,
                                     body text, state text, updated_at text, pull_request text);
                insert into repos values (1, 'windbit/issues');
                insert into issues values (42, 1, 42, 'Existing task', 'Body', 'open', '2026-11-29', null);
            """)

    def test_http_requires_token_and_returns_existing_issue_without_writes(self):
        self.create_mirror()
        original = self.database.read_bytes()
        token = b"test-token-with-more-than-thirty-two-bytes"
        server = MirrorServer(("127.0.0.1", 0), {"database": self.database, "state": self.state, "token": token})
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        connection = HTTPConnection(*server.server_address, timeout=2)
        try:
            connection.request("GET", "/issues/windbit/issues/42")
            unauthorized = connection.getresponse()
            self.assertEqual(unauthorized.status, 401)
            unauthorized.read()
            connection.request("GET", "/issues/windbit/issues/42", headers={"Authorization": "Bearer " + token.decode()})
            accepted = connection.getresponse()
            self.assertEqual(accepted.status, 200)
            self.assertEqual(json.loads(accepted.read())["items"][0]["number"], 42)
            self.assertEqual(self.database.read_bytes(), original)
        finally:
            connection.close()
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_missing_database_is_unavailable_and_does_not_create_file(self):
        response = read_issue(self.database, self.state, "windbit/issues", 42)
        self.assertEqual(response["availability"], "unavailable")
        self.assertFalse(self.database.exists())

    def test_empty_query_is_available_with_unknown_freshness(self):
        self.create_mirror()
        self.state.write_text(json.dumps({"finished": datetime.now(timezone.utc).isoformat()}))
        response = read_issue(self.database, self.state, "windbit/issues", 99)
        self.assertEqual(response, {"availability": "available", "items": [], "freshness": {"status": "unknown"}})

    def test_existing_issue_and_old_complete_sync_are_reported_independently(self):
        self.create_mirror()
        self.state.write_text(json.dumps({"lastSuccessfulCompleteSync": (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()}))
        response = read_issue(self.database, self.state, "windbit/issues", 42)
        self.assertEqual(response["items"][0]["title"], "Existing task")
        self.assertEqual(response["freshness"]["status"], "stale")

    def test_locked_database_is_not_an_empty_result(self):
        self.create_mirror()
        connection = sqlite3.connect(self.database)
        self.addCleanup(connection.close)
        connection.execute("begin exclusive")
        response = read_issue(self.database, self.state, "windbit/issues", 42)
        self.assertEqual(response["availability"], "unavailable")


if __name__ == "__main__":
    unittest.main()
