"""Bounded read-only GitHub mirror queries; the importer owns all writes."""
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

FRESHNESS_SECONDS = 7200
MAX_STATE_BYTES = 1024 * 1024
MAX_BODY_CHARS = 16000


def read_issue(database: Path, state_path: Path, repository: str, number: int) -> dict:
    if number < 1 or len(repository.split("/")) != 2:
        raise ValueError("Invalid issue reference")
    freshness = read_freshness(state_path)
    try:
        with sqlite3.connect(f"file:{quote(str(database.resolve()))}?mode=ro", uri=True, timeout=0.1) as connection:
            connection.row_factory = sqlite3.Row
            rows = connection.execute(
                "select i.id, i.number, i.title, substr(i.body, 1, ?) as body, "
                "i.state, i.updated_at, r.full_name as repository "
                "from issues i join repos r on r.id = i.repo "
                "where r.full_name = ? and i.number = ? and i.pull_request is null limit 1",
                (MAX_BODY_CHARS, repository, number),
            ).fetchall()
    except sqlite3.OperationalError:
        return {"availability": "unavailable", "reason": "mirror-unavailable", "freshness": freshness}
    return {"availability": "available", "items": [dict(row) for row in rows], "freshness": freshness}


def read_freshness(path: Path) -> dict:
    try:
        with path.open("rb") as stream:
            encoded = stream.read(MAX_STATE_BYTES + 1)
        if len(encoded) > MAX_STATE_BYTES:
            return {"status": "unknown"}
        receipt = json.loads(encoded)
        completed = receipt.get("lastSuccessfulCompleteSync")
        if not completed:
            return {"status": "unknown"}
        timestamp = datetime.fromisoformat(completed.replace("Z", "+00:00"))
        if timestamp.tzinfo is None:
            return {"status": "unknown"}
        age = (datetime.now(timezone.utc) - timestamp).total_seconds()
        if age < 0:
            return {"status": "unknown"}
    except (OSError, ValueError, TypeError, AttributeError):
        return {"status": "unknown"}
    return {"status": "stale" if age > FRESHNESS_SECONDS or receipt.get("failed") else "fresh",
            "lastSuccessfulCompleteSync": completed, "ageSeconds": age,
            "coverage": receipt.get("coverage", [])}
