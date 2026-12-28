"""Dedicated, operator-owned passive ledger. Never opens a legacy ledger for writing."""
from __future__ import annotations

import json
import os
import sqlite3
import stat
import tempfile
from contextlib import closing, contextmanager
from pathlib import Path

from gateforge.contracts.local import digest, require
from gateforge.core.decision import last_review

# Old readers reserve versions 0/1 for delivery and 2 for offline migration.
_APP = 0x47464C43
_VERSION = 3
_SCHEMA = (
    """CREATE TABLE tasks (
           name TEXT NOT NULL, revision INTEGER NOT NULL, contract TEXT UNIQUE NOT NULL,
           spec TEXT NOT NULL, workspace TEXT, revoked INTEGER NOT NULL DEFAULT 0,
           PRIMARY KEY(name,revision))""",
    """CREATE TABLE entries (
           contract TEXT NOT NULL REFERENCES tasks(contract), receipt TEXT NOT NULL, body TEXT NOT NULL,
           origin TEXT UNIQUE, outcome TEXT, accepted INTEGER NOT NULL, sequence INTEGER PRIMARY KEY AUTOINCREMENT,
           UNIQUE(contract,receipt))""",
    """CREATE TABLE decisions (contract TEXT NOT NULL REFERENCES tasks(contract),
           decision TEXT PRIMARY KEY, snapshot TEXT NOT NULL)""",
)


def _private(path, directory=False):
    info = path.lstat()
    require(stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1,
            "Expected a private local ledger")
    if os.name == "posix":
        require(info.st_uid == os.getuid() and not info.st_mode & 0o077, "Private ledger permissions required")
    return info


def _verify(db):
    require(db.execute("PRAGMA application_id").fetchone()[0] == _APP
            and db.execute("PRAGMA user_version").fetchone()[0] == _VERSION,
            "Not a passive ledger. Use a separate new state root")
    actual = {row[0] for row in db.execute("SELECT sql FROM sqlite_master WHERE sql IS NOT NULL "
                                            "AND name NOT LIKE 'sqlite_%'")}
    require(actual == set(_SCHEMA), "Unexpected local schema")


@contextmanager
def ledger(root: Path, *, write=False, create=False):
    require(root is not None, "Local tasks require an explicit --state-root")
    root = Path(root).absolute()
    # macOS aliases /tmp and /var. Resolve the parent but never the final component.
    root = root.parent.resolve() / root.name
    if create and not root.exists():
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
    _private(root, directory=True)
    path = root / "state.db"
    if create and not path.exists():
        require(write and not any(root.iterdir()), "New passive ledger needs an empty directory")
        # Publish only a complete first transaction. Never overwrite an
        # existing, unknown or concurrently created database.
        with tempfile.TemporaryDirectory(dir=root) as staging:
            staged = Path(staging) / "state.db"
            staged.touch(mode=0o600, exist_ok=False)
            with _open(staged, True, True) as db:
                yield db
            require(list(root.iterdir()) == [Path(staging)], "State directory changed")
            os.link(staged, path)
        return
    with _open(path, write, False) as db:
        yield db


@contextmanager
def _open(path, write, fresh):
    root = path.parent
    stamp = _private(path)
    require(all(p.name in ("state.db", "state.db-journal") for p in root.iterdir()),
            "Unexpected contents in passive state directory")
    journal = root / "state.db-journal"
    if journal.exists() or journal.is_symlink():
        _private(journal)
    if not fresh:
        # Check identity before any writable SQLite open. Do not replay journals
        # or create sidecars while deciding whether a file is ours.
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as check:
            check.execute("PRAGMA trusted_schema=OFF")
            _verify(check)
            require(check.execute("PRAGMA journal_mode").fetchone()[0] == "delete",
                    "Unexpected ledger journal mode")
    require(os.path.samestat(stamp, _private(path)), "Ledger changed")
    uri = path.as_uri() + ("?mode=rw" if write else "?mode=ro")
    with closing(sqlite3.connect(uri, isolation_level=None, uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        if fresh:
            for statement in _SCHEMA:
                db.execute(statement)
            db.execute(f"PRAGMA application_id={_APP}")
            db.execute(f"PRAGMA user_version={_VERSION}")
        _verify(db)
        yield db
        require(os.path.samestat(stamp, _private(path)), "Ledger replaced during operation")
        db.commit()


def current(db, task):
    row = db.execute("SELECT * FROM tasks WHERE name=? ORDER BY revision DESC LIMIT 1", (task,)).fetchone()
    require(row, "Unknown local task")
    spec = json.loads(row["spec"])
    require(digest([spec, row["workspace"]]) == row["contract"] and spec["task"] == task
            and spec["revision"] == row["revision"], "Stored contract drift")
    entries = db.execute("SELECT body FROM entries WHERE contract=? AND accepted=1 ORDER BY sequence",
                         (row["contract"],))
    return row, spec, [json.loads(r[0]) for r in entries]


def register(db, task, workspace, contract, previous, carry_review):
    carry = None
    old = db.execute("SELECT * FROM tasks WHERE name=? ORDER BY revision DESC LIMIT 1",
                     (task["task"],)).fetchone()
    if old and old["contract"] == contract:
        require(not old["revoked"], "Approval revoked")
        return
    require(task["revision"] == (old["revision"] + 1 if old else 1)
            and previous == (old["contract"] if old else None), "Revision or predecessor mismatch")
    if old:
        _, original, history = current(db, task["task"])
        review = last_review(history)
        if review and review["issues"]:
            require(old["revoked"] and carry_review == digest(history)
                    and original["author"] == task["author"], "Reauthorize the exact open review")
            owner = next((h for h in reversed(history) if h["type"] == "artifact"), history[0])
            materials = [h["facts"]["material"] for h in history if h["type"] == "artifact"]
            carry = dict(type="carry", round=0, blocker=review, instance=owner["instance"], session=owner["session"],
                         materials=materials + history[0].get("materials", []))
        require(original["project"] == task["project"] and original["kind"] == task["kind"]
                and (not original.get("bugfix") or task.get("bugfix"))
                and (not original.get("policy") or task.get("policy") == original["policy"]),
                "Cannot drop original constraints")
        if "scope" in original:
            for key in ("required", "deny"):
                require(set(original["scope"][key]) <= set(task["scope"][key]), "Cannot drop path safeguards")
        require(all(c in task["criteria"] for c in original["criteria"]), "Cannot drop required checks")
    require(carry or carry_review is None, "No blockers to carry")
    db.execute("INSERT INTO tasks(name,revision,contract,spec,workspace) VALUES(?,?,?,?,?)",
               (task["task"], task["revision"], contract, json.dumps(task, sort_keys=True), workspace))
    if carry:
        db.execute("INSERT INTO entries(contract,receipt,body,accepted) VALUES(?,?,?,1)",
                   (contract, ":carry", json.dumps(carry, sort_keys=True)))


def record(db, contract, entry, accepted):
    key = entry["id"] if entry["type"] != "rework" else ":" + entry["id"]
    body = json.dumps(entry, sort_keys=True)
    existing = db.execute("SELECT * FROM entries WHERE contract=? AND receipt=?", (contract, key)).fetchone()
    if existing:
        require(existing["body"] == body, "Conflicting receipt ID")
        if existing["accepted"] or not accepted:
            return False
        db.execute("DELETE FROM entries WHERE contract=? AND receipt=?", (contract, key))
    origin = None
    if accepted and entry["type"] != "rework" and entry["turn"] is not None:
        origin = digest([entry[k] for k in ("instance", "session", "turn")])
    try:
        db.execute("INSERT INTO entries(contract,receipt,body,origin,accepted) VALUES(?,?,?,?,?)",
                   (contract, key, body, origin, int(accepted)))
    except sqlite3.IntegrityError:
        raise ValueError("Original turn already bound") from None
    return True


def receipt_outcome(db, entry, outcome, changed):
    key = entry["id"] if entry["type"] != "rework" else ":" + entry["id"]
    params = (entry["contract"], key)
    if changed:
        db.execute("UPDATE entries SET outcome=? WHERE contract=? AND receipt=?",
                   (json.dumps(outcome, sort_keys=True), *params))
    else:
        stored = db.execute("SELECT outcome FROM entries WHERE contract=? AND receipt=?", params).fetchone()
        original = json.loads(stored[0])
        if original != outcome:
            outcome["original_receipt"] = original


def complete(db, outcome):
    if outcome["state"] == "complete":
        db.execute("INSERT OR IGNORE INTO decisions VALUES(?,?,?)",
                   (outcome["contract"], outcome["decision"], json.dumps(outcome, sort_keys=True)))
