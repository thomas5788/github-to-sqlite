import json
from types import SimpleNamespace
import sqlite3

import pytest
from github_to_sqlite import sync as pipeline
from github_to_sqlite import mirror_fill


def test_failed_stage_preserves_last_complete_sync(tmp_path, monkeypatch):
    path = tmp_path / "last.json"
    path.write_text(json.dumps({"lastSuccessfulCompleteSync": "2026-01-01T00:00:00+00:00"}))
    monkeypatch.setattr(pipeline.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(returncode=1))
    assert pipeline.run_stages(tmp_path / "mirror.db", path, {"repositories": ["test/repo"]}) is False
    receipt = json.loads(path.read_text())
    assert receipt["lastSuccessfulCompleteSync"] == "2026-01-01T00:00:00+00:00"
    assert len(receipt["failed"]) == len(pipeline.REPOSITORY_SECTIONS)


def test_successful_stages_publish_complete_coverage(tmp_path, monkeypatch):
    path = tmp_path / "last.json"
    monkeypatch.setattr(pipeline.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(returncode=0))
    configuration = {"repositories": ["test/repo"], "enrichment": True}
    assert pipeline.run_stages(tmp_path / "mirror.db", path, configuration) is True
    receipt = json.loads(path.read_text())
    assert receipt["lastSuccessfulCompleteSync"] == receipt["finished"]
    assert receipt["coverage"] == configuration
    assert receipt["stages"][-1]["arguments"][0] == "enrich"


def test_second_sync_cannot_enter_while_writer_lock_is_held(tmp_path, monkeypatch):
    database = tmp_path / "mirror.db"
    config = tmp_path / "sync.json"
    config.write_text(json.dumps({"repositories": ["test/repo"]}))
    monkeypatch.setenv("GITHUB_TOKEN", "fixture")
    with open(str(database) + ".sync.lock", "a") as lock:
        pipeline.fcntl.flock(lock, pipeline.fcntl.LOCK_EX | pipeline.fcntl.LOCK_NB)
        with pytest.raises(BlockingIOError):
            pipeline.sync(database, {"config": config, "state_path": tmp_path / "last.json"})
    assert not (tmp_path / "last.json").exists()


def test_failed_parent_query_does_not_clear_existing_links(monkeypatch):
    connection = sqlite3.connect(":memory:")
    connection.executescript("""
      create table repos(id integer, full_name text);
      create table issues(repo integer);
      create table hl_issue_parents(repo text, number integer, parent_repo text, parent_number integer, primary key(repo,number));
      insert into repos values(1,'test/repo');
      insert into issues values(1);
      insert into hl_issue_parents values('test/repo',2,'test/repo',1);
    """)
    def unavailable(*args):
        raise ValueError("fixture: GraphQL unavailable")
    monkeypatch.setattr(mirror_fill, "query", unavailable)
    with pytest.raises(ValueError):
        mirror_fill.fill_issue_parents(connection, "fixture")
    assert connection.execute("select count(*) from hl_issue_parents").fetchone()[0] == 1
    connection.close()


@pytest.mark.parametrize("configuration", [
    [],
    {"repositories": []},
    {"repositories": ["test/repo"], "owners": "test"},
    {"repositories": ["test/repo"], "commitRepositories": ["--help"]},
    {"repositories": ["test/repo"], "enrichment": "false"},
    {"repositories": ["test/repo"], "unrecognizedCoverage": ["test/other"]},
])
def test_invalid_coverage_cannot_start_writer_or_publish_receipt(tmp_path, monkeypatch, configuration):
    config = tmp_path / "sync.json"
    config.write_text(json.dumps(configuration))
    monkeypatch.setenv("GITHUB_TOKEN", "fixture")
    def unexpected_process(*args, **kwargs):
        raise AssertionError("Invalid coverage must not start an importer")
    monkeypatch.setattr(pipeline.subprocess, "run", unexpected_process)
    with pytest.raises(ValueError):
        pipeline.sync(tmp_path / "mirror.db", {"config": config, "state_path": tmp_path / "last.json"})
    assert not (tmp_path / "last.json").exists()
