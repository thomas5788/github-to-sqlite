import io
import json
import sqlite3

import pytest

from github_to_sqlite import mirror_fill


def answer_with(responder):
    def urlopen(request, timeout):
        payload = json.loads(request.data)
        return io.BytesIO(json.dumps(responder(payload)).encode())
    return urlopen


@pytest.fixture
def con():
    con = sqlite3.connect(":memory:")
    con.executescript("""
        create table repos (id integer primary key, full_name text);
        create table issues (id integer primary key, repo integer, number integer);
        create table pull_requests (id integer primary key, repo integer, number integer,
            merged_at text, additions integer, deletions integer, changed_files integer);
        insert into repos values (1, 'troman29/deleted'), (2, 'troman29/live');
        insert into issues values (10, 1, 1), (20, 2, 1);
    """)
    return con


def test_deleted_repository_is_skipped_and_other_repositories_are_enriched(con, monkeypatch):
    def respond(payload):
        if payload["variables"]["name"] == "deleted":
            return {"data": {"repository": None},
                    "errors": [{"type": "NOT_FOUND", "path": ["repository"]}]}
        return {"data": {"repository": {"issues": {
            "pageInfo": {"hasNextPage": False, "endCursor": None},
            "nodes": [{"number": 1, "parent": {"number": 7,
                                                "repository": {"nameWithOwner": "troman29/live"}}}],
        }}}}
    monkeypatch.setattr(mirror_fill.urllib.request, "urlopen", answer_with(respond))

    assert mirror_fill.fill_issue_parents(con, "token") == 1
    assert con.execute("select * from hl_issue_parents").fetchall() == [
        ("troman29/live", 1, "troman29/live", 7)]


def test_missing_item_in_a_batch_keeps_the_rest_of_the_batch(con, monkeypatch):
    con.execute("insert into pull_requests values (1, 2, 1, '2026-01-01', null, null, null)")
    con.execute("insert into pull_requests values (2, 2, 2, '2026-01-02', null, null, null)")
    monkeypatch.setattr(mirror_fill.urllib.request, "urlopen", answer_with(lambda payload: {
        "data": {"repository": {"p1": {"number": 1, "additions": 5, "deletions": 1, "changedFiles": 2},
                                "p2": None}},
        "errors": [{"type": "NOT_FOUND", "path": ["repository", "p2"]}],
    }))

    assert mirror_fill.fill_pr_lines(con, "token") == 1
    assert con.execute("select number, additions from pull_requests order by number").fetchall() == [
        (1, 5), (2, None)]


def test_other_graphql_errors_still_fail_the_pass(con, monkeypatch):
    monkeypatch.setattr(mirror_fill.urllib.request, "urlopen", answer_with(lambda payload: {
        "data": {"repository": None},
        "errors": [{"type": "RATE_LIMITED", "path": ["repository"]}],
    }))

    with pytest.raises(ValueError):
        mirror_fill.fill_issue_parents(con, "token")
