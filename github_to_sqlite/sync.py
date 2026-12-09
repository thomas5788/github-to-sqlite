"""One-shot configured mirror sync; Compose or a host scheduler owns recurrence."""
import datetime
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import sys

REPOSITORY_SECTIONS = ("issues", "pull-requests", "branches", "issue-comments", "reviews")
STAGE_TIMEOUT_SECONDS = 1800
TIMEOUT_EXIT_CODE = 124
REVIEW_PAGES = "2"
OWNER_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
REPOSITORY_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*")
COVERAGE_LISTS = {"owners": OWNER_PATTERN, "projectOwners": OWNER_PATTERN,
                  "repositories": REPOSITORY_PATTERN, "commitRepositories": REPOSITORY_PATTERN}


def sync(database, options):
    configuration = json.loads(Path(options["config"]).read_text())
    validate_coverage(configuration)
    if not os.environ.get("GITHUB_TOKEN"):
        raise ValueError("GITHUB_TOKEN is required for synchronization")
    database = Path(database).resolve()
    database.parent.mkdir(parents=True, exist_ok=True)
    with open(str(database) + ".sync.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return run_stages(database, options["state_path"], configuration)


def validate_coverage(configuration):
    if not isinstance(configuration, dict) or set(configuration) - (COVERAGE_LISTS.keys() | {"enrichment"}):
        raise ValueError("Invalid mirror coverage configuration")
    for section, pattern in COVERAGE_LISTS.items():
        entries = configuration.get(section, [])
        if not isinstance(entries, list) or any(not isinstance(entry, str) or not pattern.fullmatch(entry)
                                                for entry in entries):
            raise ValueError("Invalid mirror coverage entries")
    if not configuration.get("repositories") or not isinstance(configuration.get("enrichment", False), bool):
        raise ValueError("Mirror coverage requires repositories and a boolean enrichment setting")


def run_stages(database, state_path, configuration):
    receipt = {"started": utc_now(), "finished": None, "failed": [], "stages": [],
               "coverage": configuration, "lastSuccessfulCompleteSync": last_complete_sync(state_path)}
    store_receipt(state_path, receipt)
    for arguments in stages(database, configuration):
        stage = run_import_stage(arguments)
        receipt["stages"].append(stage)
        if stage["exitCode"]:
            receipt["failed"].append(arguments)
        store_receipt(state_path, receipt)
    receipt["finished"] = utc_now()
    if not receipt["failed"]:
        receipt["lastSuccessfulCompleteSync"] = receipt["finished"]
    store_receipt(state_path, receipt)
    return not receipt["failed"]


def last_complete_sync(state_path):
    try:
        return json.loads(Path(state_path).read_text()).get("lastSuccessfulCompleteSync")
    except FileNotFoundError:
        return None


def run_import_stage(arguments):
    stage = {"arguments": arguments, "started": utc_now()}
    try:
        completed = subprocess.run([sys.executable, "-m", "github_to_sqlite", *arguments],
                                   timeout=STAGE_TIMEOUT_SECONDS, check=False)
        stage["exitCode"] = completed.returncode
    except subprocess.TimeoutExpired:
        stage["exitCode"] = TIMEOUT_EXIT_CODE
    stage["finished"] = utc_now()
    return stage


def stages(database, configuration):
    for owner in configuration.get("owners", []):
        yield ["repos", str(database), owner]
    for owner in configuration.get("projectOwners", []):
        yield ["projects", str(database), owner]
    for repository in configuration["repositories"]:
        for section in REPOSITORY_SECTIONS:
            arguments = [section, str(database), repository]
            if section == "reviews":
                arguments += ["--pages", REVIEW_PAGES]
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
