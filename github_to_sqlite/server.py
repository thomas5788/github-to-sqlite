"""Authenticated read-only HTTP interface for the GitHub mirror."""
import hmac
import json
import logging
import re
import sqlite3
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from github_to_sqlite.query import read_issue

MAX_REQUEST_TARGET = 2048
ISSUE_ROUTE = re.compile(r"^/issues/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/([1-9][0-9]{0,9})$")
LOGGER = logging.getLogger(__name__)


class MirrorServer(HTTPServer):
    request_queue_size = 16

    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(5)
        return connection, address

    def __init__(self, address, configuration):
        self.configuration = configuration
        super().__init__(address, MirrorHandler)


class MirrorHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.connection.settimeout(5)
        if not self.authorized():
            self.respond(401, {"error": "unauthorized"})
            return
        if len(self.path) > MAX_REQUEST_TARGET:
            self.respond(414, {"error": "request-too-large"})
            return
        target = urlsplit(self.path)
        match = ISSUE_ROUTE.fullmatch(target.path)
        if not match or target.query or target.fragment:
            self.respond(404, {"error": "not-found"})
            return
        owner, repository, number = match.groups()
        config = self.server.configuration
        try:
            response = read_issue(config["database"], config["state"], f"{owner}/{repository}", int(number))
        except (sqlite3.Error, OSError, ValueError):
            LOGGER.exception("Mirror query failed")
            self.respond(503, {"error": "mirror-unavailable"})
            return
        self.respond(200 if response["availability"] == "available" else 503, response)

    def authorized(self):
        supplied = self.headers.get("Authorization", "").encode()
        expected = b"Bearer " + self.server.configuration["token"]
        return hmac.compare_digest(supplied, expected)

    def respond(self, status, response):
        encoded = json.dumps(response, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(encoded)

    def log_message(self, _format, *_arguments):
        # Request targets and headers are not an audit log of authorization.
        return


def serve(database, options):
    token = Path(options["token_file"]).read_bytes().strip()
    if len(token) < 32:
        raise ValueError("Mirror credential must contain at least 32 bytes")
    configuration = {"database": Path(database),
                     "state": Path(options["state_path"]), "token": token}
    with MirrorServer((options["host"], options["port"]), configuration) as server:
        server.serve_forever()
