"""One-shot configured mirror sync; Compose or a host scheduler owns recurrence."""
import datetime
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys

REPOSITORY_SECTIONS = ("issues", "pull-requests", "branches", "issue-comments", "reviews")
STAGE_TIMEOUT_SECONDS = 1800


def sync(database, options):
    configuration = json.loads(Path(options["config"]).read_text())
    repositories = configuration.get("repositories", [])
    if not repositories or any(not isinstance(repo, str) or len(repo.split("/")) != 2
                               or any(not part or part.startswith("-") for part in repo.split("/"))
                               for repo in repositories):
        raise ValueError("Sync configuration requires owner/repository entries")
    if not os.environ.get("GITHUB_TOKEN"):
        raise ValueError("GITHUB_TOKEN is required for synchronization")
    database = Path(database).resolve()
    database.parent.mkdir(parents=True, exist_ok=True)
    with open(str(database) + ".sync.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return run_stages(database, options["state_path"], configuration)


def run_stages(database, state_path, configuration):
    previous = {}
    try:
        previous = json.loads(Path(state_path).read_text())
    except FileNotFoundError:
        pass
    receipt = {"started": utc_now(), "finished": None, "failed": [], "stages": [],
               "coverage": configuration, "lastSuccessfulCompleteSync": previous.get("lastSuccessfulCompleteSync")}
    store_receipt(state_path, receipt)
    for arguments in stages(database, configuration):
        command = [sys.executable, "-m", "github_to_sqlite", *arguments]
        stage = {"arguments": arguments, "started": utc_now()}
        try:
            completed = subprocess.run(command, timeout=STAGE_TIMEOUT_SECONDS, check=False)
            stage["exitCode"] = completed.returncode
        except subprocess.TimeoutExpired:
            stage["exitCode"] = 124
        stage["finished"] = utc_now()
        receipt["stages"].append(stage)
        if stage["exitCode"]:
            receipt["failed"].append(arguments)
        store_receipt(state_path, receipt)
    receipt["finished"] = utc_now()
    if not receipt["failed"]:
        receipt["lastSuccessfulCompleteSync"] = receipt["finished"]
    store_receipt(state_path, receipt)
    return not receipt["failed"]


def stages(database, configuration):
    for owner in configuration.get("owners", []):
        yield ["repos", str(database), owner]
    for owner in configuration.get("projectOwners", []):
        yield ["projects", str(database), owner]
    for repository in configuration["repositories"]:
        for section in REPOSITORY_SECTIONS:
            arguments = [section, str(database), repository]
            if section == "reviews":
                arguments += ["--pages", "2"]
            yield arguments
    for repository in configuration.get("commitRepositories", []):
        yield ["commits", str(database), repository]
    if configuration.get("enrichment"):
        yield ["enrich", str(database)]


def store_receipt(path, receipt):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    with open(temporary, "w") as stream:
        json.dump(receipt, stream)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)
    descriptor = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def utc_now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()
