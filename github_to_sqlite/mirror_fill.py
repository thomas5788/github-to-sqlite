"""Дозаполнение зеркала GitHub тем, чего не приносит github-to-sqlite.

Три дырки, каждую закрываем своим проходом после основного синка:

- **строки кода PR** — списочная ручка REST их не отдаёт, детальная стоит запрос на PR; берём
  GraphQL, полсотни PR за запрос, и только там, где значения ещё нет;
- **родитель подзадачи** — в зеркале лежит только сводка у родителя (`sub_issues_summary`),
  обратной ссылки нет, а без неё подзадачу некуда вложить;
- **ветки PR** — в зеркале от них остались только SHA, а по именам видно служебный PR: мерж
  `master` → `dev` и обратно — это не работа над задачей, и в статистику он идти не должен;
- **следы переезда** — перенесённая задача исчезает из старого репозитория, но синк оттуда её
  не удаляет (он видит только то, что есть), и задача осталась бы в зеркале дважды;
- **переезды между вехами** — задача, которую не успели в спринте, переезжает в следующий. В
  зеркале видно только последнюю веху, а сам факт переноса живёт в ленте задачи парой событий
  `Demilestoned` → `Milestoned`;
- **история колонок** — текущий статус карточки есть только у живых карточек, а вся её дорога по
  доске (включая финальный `REJECTED`) живёт в ленте событий задачи. По ней же видно, висела ли
  задача в работе весь спринт и уехала в следующий;
- **память доски** — карточку, снятую с доски или заархивированную, github-to-sqlite из
  `project_items` удаляет, а вместе с ней исчезает оценка (story points). Сами карточки при этом
  живы: GraphQL отдаёт их по `archivedStates: [ARCHIVED]`, и оценки за прошлые спринты забираются
  оттуда. Свою копию всё равно держим — из архива карточку можно и удалить совсем.

Свои таблицы держим с префиксом `hl_`, чтобы не путались с тем, что ведёт тула.

Запуск: `python3 mirror_fill.py [путь-к-базе]`, токен — в `GITHUB_TOKEN`.
"""
import json
import os
import sqlite3
import sys
import urllib.error
import urllib.request

GRAPHQL = "https://api.github.com/graphql"
PR_BATCH = 50  # столько PR в одном запросе: GitHub считает сложность, а не число алиасов
ISSUE_PAGE = 100  # максимум страницы GraphQL
BOARD_PAGE = 100
# Поля доски, которые нам нужны: оценка задачи и колонка, в которой она осела.
BOARD_FIELDS = ("Estimate", "Status")
STATUS_BATCH = 25  # лента событий вложена в запрос, поэтому пачка меньше, чем у плоских полей
DB_DEFAULT = os.path.expanduser("~/.local/share/github-to-sqlite/github.db")

PARENTS_QUERY = """
query($owner: String!, $name: String!, $cursor: String) {
  repository(owner: $owner, name: $name) {
    issues(first: %d, after: $cursor) {
      pageInfo { hasNextPage endCursor }
      nodes { number parent { number repository { nameWithOwner } } }
    }
  }
}
""" % ISSUE_PAGE


class RepositoryNotFound(Exception):
    """GitHub no longer has a mirrored repository, so its rows cannot be enriched."""


def query(token, body, variables=None):
    """Raises RepositoryNotFound for a deleted repository and ValueError for any other error;
    a deleted issue or PR inside a batch comes back as a null node."""
    request = urllib.request.Request(
        GRAPHQL, data=json.dumps({"query": body, "variables": variables or {}}).encode(),
        headers={"Authorization": f"bearer {token}", "Content-Type": "application/json",
                 "User-Agent": "agentek-lab"})
    with urllib.request.urlopen(request, timeout=60) as response:
        result = json.loads(response.read().decode())
    errors = result.get("errors") or []
    missing = [error for error in errors
               if error.get("type") == "NOT_FOUND" and (error.get("path") or [None])[0] == "repository"]
    if any(error.get("path") == ["repository"] for error in missing):
        raise RepositoryNotFound()
    if len(missing) < len(errors) or not isinstance(result.get("data"), dict):
        raise ValueError("GitHub enrichment query did not return complete data")
    return result


def repos_with(con, table):
    return [row[0] for row in con.execute(
        f"select distinct r.full_name from {table} t join repos r on r.id = t.repo")]


def fill_pr_lines(con, token):
    """Строки кода смерженных PR, у которых их ещё нет."""
    missing = {}
    for full_name, number in con.execute("""
        select r.full_name, p.number from pull_requests p join repos r on r.id = p.repo
        where p.merged_at is not null and p.additions is null order by p.merged_at desc
    """):
        missing.setdefault(full_name, []).append(number)

    filled = 0
    for full_name, numbers in missing.items():
        owner, name = full_name.split("/")
        for start in range(0, len(numbers), PR_BATCH):
            chunk = numbers[start:start + PR_BATCH]
            fields = " ".join(f"p{number}: pullRequest(number: {number}) "
                              "{ number additions deletions changedFiles }" for number in chunk)
            try:
                data = query(token, f'query {{ repository(owner: "{owner}", name: "{name}") {{ {fields} }} }}')
            except RepositoryNotFound:
                print(f"mirror-fill: {full_name} no longer exists on GitHub, skipped")
                break
            except (urllib.error.URLError, ValueError, OSError) as e:
                print(f"mirror-fill: {full_name} pr lines failed: {e}")
                raise
            pulls = [pull for pull in ((data.get("data") or {}).get("repository") or {}).values()
                     if isinstance(pull, dict) and pull.get("number")]
            con.executemany("""
                update pull_requests set additions = ?, deletions = ?, changed_files = ?
                where number = ? and repo = (select id from repos where full_name = ?)
            """, [(pull["additions"], pull["deletions"], pull["changedFiles"], pull["number"], full_name)
                  for pull in pulls])
            con.commit()
            filled += len(pulls)
    return filled


def fill_pr_branches(con, token):
    """Имена веток PR: по ним отличается синк долгоживущих веток от работы над задачей."""
    con.execute("""
        create table if not exists hl_pr_branches (
            repo text, number integer, head text, base text, primary key (repo, number))
    """)
    missing = {}
    for full_name, number in con.execute("""
        select r.full_name, p.number from pull_requests p join repos r on r.id = p.repo
        where p.merged_at is not null and not exists (
            select 1 from hl_pr_branches b where b.repo = r.full_name and b.number = p.number)
    """):
        missing.setdefault(full_name, []).append(number)

    filled = 0
    for full_name, numbers in missing.items():
        owner, name = full_name.split("/")
        for start in range(0, len(numbers), PR_BATCH):
            chunk = numbers[start:start + PR_BATCH]
            fields = " ".join(f"p{number}: pullRequest(number: {number}) "
                              "{ number headRefName baseRefName }" for number in chunk)
            try:
                data = query(token, f'query {{ repository(owner: "{owner}", name: "{name}") {{ {fields} }} }}')
            except RepositoryNotFound:
                print(f"mirror-fill: {full_name} no longer exists on GitHub, skipped")
                break
            except (urllib.error.URLError, ValueError, OSError) as e:
                print(f"mirror-fill: {full_name} pr branches failed: {e}")
                raise
            pulls = [pull for pull in ((data.get("data") or {}).get("repository") or {}).values()
                     if isinstance(pull, dict) and pull.get("number")]
            con.executemany("insert or replace into hl_pr_branches values (?, ?, ?, ?)",
                            [(full_name, pull["number"], pull["headRefName"], pull["baseRefName"])
                             for pull in pulls])
            con.commit()
            filled += len(pulls)
    return filled


def fill_pr_merged_by(con, token):
    """Кто принял PR. Единственная зацепка за человека там, где автор — сервисная учётка."""
    con.execute("""
        create table if not exists hl_pr_merged_by (
            repo text, number integer, login text, primary key (repo, number))
    """)
    missing = {}
    for full_name, number in con.execute("""
        select r.full_name, p.number from pull_requests p join repos r on r.id = p.repo
        where p.merged_at is not null and not exists (
            select 1 from hl_pr_merged_by m where m.repo = r.full_name and m.number = p.number)
    """):
        missing.setdefault(full_name, []).append(number)

    filled = 0
    for full_name, numbers in missing.items():
        owner, name = full_name.split("/")
        for start in range(0, len(numbers), PR_BATCH):
            chunk = numbers[start:start + PR_BATCH]
            fields = " ".join(f"p{number}: pullRequest(number: {number}) "
                              "{ number mergedBy { login } }" for number in chunk)
            try:
                data = query(token, f'query {{ repository(owner: "{owner}", name: "{name}") {{ {fields} }} }}')
            except RepositoryNotFound:
                print(f"mirror-fill: {full_name} no longer exists on GitHub, skipped")
                break
            except (urllib.error.URLError, ValueError, OSError) as e:
                print(f"mirror-fill: {full_name} pr merged_by failed: {e}")
                raise
            pulls = [pull for pull in ((data.get("data") or {}).get("repository") or {}).values()
                     if isinstance(pull, dict) and pull.get("number")]
            con.executemany("insert or replace into hl_pr_merged_by values (?, ?, ?)",
                            [(full_name, pull["number"], (pull.get("mergedBy") or {}).get("login"))
                             for pull in pulls])
            con.commit()
            filled += len(pulls)
    return filled


def fill_issue_parents(con, token):
    """Связь подзадача → родитель. Перечитываем целиком: родителя меняют, и снятую связь надо забыть."""
    con.execute("""
        create table if not exists hl_issue_parents (
            repo text, number integer, parent_repo text, parent_number integer,
            primary key (repo, number))
    """)
    rows = []
    for full_name in repos_with(con, "issues"):
        owner, name = full_name.split("/")
        cursor = None
        while True:
            try:
                data = query(token, PARENTS_QUERY, {"owner": owner, "name": name, "cursor": cursor})
            except RepositoryNotFound:
                print(f"mirror-fill: {full_name} no longer exists on GitHub, skipped")
                break
            except (urllib.error.URLError, ValueError, OSError) as e:
                print(f"mirror-fill: {full_name} parents failed: {e}")
                raise
            issues = ((data.get("data") or {}).get("repository") or {}).get("issues")
            if not issues:
                raise ValueError("GitHub issue parent coverage is unavailable")
            for issue in issues["nodes"]:
                parent = issue.get("parent")
                if parent:
                    rows.append((full_name, issue["number"],
                                 parent["repository"]["nameWithOwner"], parent["number"]))
            if not issues["pageInfo"]["hasNextPage"]:
                break
            cursor = issues["pageInfo"]["endCursor"]
    con.execute("delete from hl_issue_parents")
    con.executemany("insert or replace into hl_issue_parents values (?, ?, ?, ?)", rows)
    con.commit()
    return len(rows)


def fill_board_history(con, token):
    """Вся дорога карточки по доске из ленты событий задачи.

    Живую доску мы и так видим, но снятая или заархивированная карточка историю уносит с собой —
    а по ней видно и чем кончилось (`REJECTED` против `Done`), и в каком спринте задача реально
    была в работе. В ленте задачи это остаётся навсегда."""
    con.execute("""
        create table if not exists hl_board_status (
            repo text, number integer, at text, status text, primary key (repo, number, at))
    """)
    con.execute("""
        create table if not exists hl_board_memory (
            repo text, number integer, estimate real, status text, assignees text,
            first_seen text, last_seen text, primary key (repo, number))
    """)
    if "status_at" not in {row[1] for row in con.execute("pragma table_info(hl_board_memory)")}:
        con.execute("alter table hl_board_memory add column status_at text")
    con.commit()

    stale = {}
    for full_name, number in con.execute("""
        select r.full_name, i.number from issues i join repos r on r.id = i.repo
        where i.type = 'issue' and not exists (
            select 1 from hl_board_memory b
            where b.repo = r.full_name and b.number = i.number and b.status_at >= i.updated_at)
    """):
        stale.setdefault(full_name, []).append(number)

    filled = 0
    for full_name, numbers in stale.items():
        owner, name = full_name.split("/")
        for start in range(0, len(numbers), STATUS_BATCH):
            chunk = numbers[start:start + STATUS_BATCH]
            fields = " ".join(
                f"i{number}: issue(number: {number}) {{ number timelineItems(first: 60, "
                "itemTypes: [PROJECT_V2_ITEM_STATUS_CHANGED_EVENT]) { nodes { "
                "... on ProjectV2ItemStatusChangedEvent { createdAt status } } } }"
                for number in chunk)
            try:
                data = query(token, f'query {{ repository(owner: "{owner}", name: "{name}") {{ {fields} }} }}')
            except RepositoryNotFound:
                print(f"mirror-fill: {full_name} no longer exists on GitHub, skipped")
                break
            except (urllib.error.URLError, ValueError, OSError) as e:
                print(f"mirror-fill: {full_name} board history failed: {e}")
                raise
            for issue in ((data.get("data") or {}).get("repository") or {}).values():
                if not isinstance(issue, dict) or not issue.get("number"):
                    continue
                events = [event for event in (issue.get("timelineItems") or {}).get("nodes") or []
                          if event.get("status")]
                if not events:
                    continue
                con.executemany("insert or replace into hl_board_status values (?, ?, ?, ?)",
                                [(full_name, issue["number"], event["createdAt"], event["status"])
                                 for event in events])
                last = events[-1]
                con.execute("""
                    insert into hl_board_memory (repo, number, status, status_at, first_seen, last_seen)
                    values (?, ?, ?, ?, ?, ?)
                    on conflict (repo, number) do update set
                        status = excluded.status, status_at = excluded.status_at
                """, (full_name, issue["number"], last["status"], last["createdAt"],
                      last["createdAt"], last["createdAt"]))
                filled += 1
            con.commit()
    return filled


BOARD_QUERY = """
query($login: String!, $number: Int!, $cursor: String, $states: [ProjectV2ItemArchivedState!]) {
  organization(login: $login) { projectV2(number: $number) {
    items(first: %d, after: $cursor, archivedStates: $states) {
      pageInfo { hasNextPage endCursor }
      nodes {
        updatedAt
        content { ... on Issue { number repository { nameWithOwner } } }
        fieldValues(first: 25) { nodes {
          ... on ProjectV2ItemFieldNumberValue { number field { ... on ProjectV2FieldCommon { name } } }
          ... on ProjectV2ItemFieldSingleSelectValue { name field { ... on ProjectV2FieldCommon { name } } }
        } } } } } } }
""" % BOARD_PAGE


def board_projects(token, login):
    data = query(token, 'query($login: String!) { organization(login: $login) '
                        '{ projectsV2(first: 20) { nodes { number } } } }', {"login": login})
    return [node["number"] for node in
            (((data.get("data") or {}).get("organization") or {}).get("projectsV2") or {}).get("nodes", [])]


def fill_board_archive(con, token, login="windbit"):
    """Оценки и колонки карточек, включая заархивированные: за прошлые спринты они только там."""
    con.execute("""
        create table if not exists hl_board_memory (
            repo text, number integer, estimate real, status text, assignees text,
            first_seen text, last_seen text, primary key (repo, number))
    """)
    con.commit()
    filled = 0
    for project in board_projects(token, login):
        for states in (["ARCHIVED"], ["NOT_ARCHIVED"]):
            cursor = None
            while True:
                try:
                    data = query(token, BOARD_QUERY, {"login": login, "number": project,
                                                      "cursor": cursor, "states": states})
                except (urllib.error.URLError, ValueError, OSError) as e:
                    print(f"mirror-fill: board {project} {states[0]} failed: {e}")
                    raise
                items = (((data.get("data") or {}).get("organization") or {})
                         .get("projectV2") or {}).get("items")
                if not items:
                    break
                for node in items["nodes"]:
                    content = node.get("content") or {}
                    if not content.get("number"):
                        continue
                    values = {}
                    for value in node["fieldValues"]["nodes"]:
                        name = (value.get("field") or {}).get("name")
                        if name in BOARD_FIELDS:
                            values[name] = value.get("number", value.get("name"))
                    con.execute("""
                        insert into hl_board_memory (repo, number, estimate, status, first_seen, last_seen)
                        values (?, ?, ?, ?, ?, ?)
                        on conflict (repo, number) do update set
                            estimate = coalesce(excluded.estimate, hl_board_memory.estimate),
                            status = coalesce(excluded.status, hl_board_memory.status),
                            last_seen = excluded.last_seen
                    """, (content["repository"]["nameWithOwner"], content["number"],
                          values.get("Estimate"), values.get("Status"),
                          node["updatedAt"], node["updatedAt"]))
                    filled += 1
                con.commit()
                if not items["pageInfo"]["hasNextPage"]:
                    break
                cursor = items["pageInfo"]["endCursor"]
    return filled


def fill_milestone_moves(con, token):
    """Переносы задачи между вехами: пара соседних вех в ленте = задачу не успели в спринте."""
    con.execute("""
        create table if not exists hl_milestone_moves (
            repo text, number integer, at text, moved_from text, moved_to text,
            primary key (repo, number, at))
    """)
    con.commit()
    targets = {}
    for full_name, number in con.execute("""
        select r.full_name, i.number from issues i join repos r on r.id = i.repo
        where i.type = 'issue' and i.milestone is not null
          and exists (select 1 from milestones m where m.repo = r.id)
    """):
        targets.setdefault(full_name, []).append(number)

    found = 0
    for full_name, numbers in targets.items():
        owner, name = full_name.split("/")
        con.execute("delete from hl_milestone_moves where repo = ?", (full_name,))
        for start in range(0, len(numbers), STATUS_BATCH):
            chunk = numbers[start:start + STATUS_BATCH]
            fields = " ".join(
                f"i{number}: issue(number: {number}) {{ number timelineItems(first: 30, "
                "itemTypes: [MILESTONED_EVENT]) { nodes { "
                "... on MilestonedEvent { createdAt milestoneTitle } } } }" for number in chunk)
            try:
                data = query(token, f'query {{ repository(owner: "{owner}", name: "{name}") {{ {fields} }} }}')
            except RepositoryNotFound:
                print(f"mirror-fill: {full_name} no longer exists on GitHub, skipped")
                break
            except (urllib.error.URLError, ValueError, OSError) as e:
                print(f"mirror-fill: {full_name} milestone moves failed: {e}")
                raise
            for issue in ((data.get("data") or {}).get("repository") or {}).values():
                if not isinstance(issue, dict) or not issue.get("number"):
                    continue
                events = issue["timelineItems"]["nodes"]
                for before, after in zip(events, events[1:]):
                    if before["milestoneTitle"] == after["milestoneTitle"]:
                        continue
                    con.execute("insert or replace into hl_milestone_moves values (?, ?, ?, ?, ?)",
                                (full_name, issue["number"], after["createdAt"],
                                 before["milestoneTitle"], after["milestoneTitle"]))
                    found += 1
            con.commit()
    return found


def remember_board(con):
    """Оценки и статусы карточек доски — на случай, когда карточку с доски снимут."""
    con.execute("""
        create table if not exists hl_board_memory (
            repo text, number integer, estimate real, status text, assignees text,
            first_seen text, last_seen text, primary key (repo, number))
    """)
    seen = 0
    for repo, number, fields, status, assignees, updated in con.execute(
            "select repo, number, fields, status, assignees, updated_at from project_items "
            "where repo is not null and number is not null"):
        estimate = json.loads(fields or "{}").get("Estimate")
        con.execute("""
            insert into hl_board_memory (repo, number, estimate, status, assignees, first_seen, last_seen)
            values (?, ?, ?, ?, ?, ?, ?)
            on conflict (repo, number) do update set
                estimate = coalesce(excluded.estimate, hl_board_memory.estimate),
                status = excluded.status, assignees = excluded.assignees, last_seen = excluded.last_seen
        """, (repo, number, estimate, status, assignees, updated, updated))
        seen += 1
    con.commit()
    return seen


def drop_transferred(con):
    """Убрать из зеркала задачи, уехавшие в другой репозиторий: на GitHub их там больше нет."""
    if not con.execute("select name from sqlite_master where name = 'hl_transfers'").fetchone():
        return 0
    moved = con.execute("select from_repo, from_number from hl_transfers").fetchall()
    dropped = 0
    for repo, number in moved:
        ids = [row[0] for row in con.execute(
            "select i.id from issues i join repos r on r.id = i.repo "
            "where r.full_name = ? and i.number = ? and i.type = 'issue'", (repo, number))]
        for issue_id in ids:
            con.execute("delete from issue_comments where issue = ?", (issue_id,))
            con.execute("delete from issues where id = ?", (issue_id,))
            dropped += 1
    con.commit()
    return dropped


def main(db=None):
    db = db or (sys.argv[1] if len(sys.argv) > 1 else DB_DEFAULT)
    token = os.environ.get("GITHUB_TOKEN")
    if not token:
        raise SystemExit("mirror-fill: no GITHUB_TOKEN")
    con = sqlite3.connect(db)
    print(f"mirror-fill: pr lines {fill_pr_lines(con, token)}, "
          f"pr branches {fill_pr_branches(con, token)}, "
          f"pr merged_by {fill_pr_merged_by(con, token)}, "
          f"subtask parents {fill_issue_parents(con, token)}, "
          f"board cards {remember_board(con)}, "
          f"board archive {fill_board_archive(con, token)}, "
          f"board history {fill_board_history(con, token)}, "
          f"milestone moves {fill_milestone_moves(con, token)}, "
          f"transferred away {drop_transferred(con)}")


if __name__ == "__main__":
    main()
