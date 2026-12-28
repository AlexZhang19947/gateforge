"""Passive application boundary. The local operator, never the sender, attests provenance."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
from contextlib import closing

from gateforge.contracts.local import digest, envelope, fields, require, token, validate_task
from gateforge.core.decision import candidate, decide, last_review, validate_entry
from gateforge.storage.local import complete, current, ledger, receipt_outcome, record, register


def _read(path, limit=8_388_608):
    require(path and path.is_file() and not path.is_symlink(), "Expected a regular input file")
    with os.fdopen(os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                           | getattr(os, "O_NONBLOCK", 0)), "rb") as stream:
        info = os.fstat(stream.fileno())
        require(stat.S_ISREG(info.st_mode) and 0 < info.st_size <= limit, "Invalid material size")
        content = stream.read(limit + 1)
        require(len(content) == info.st_size and os.path.samestat(os.stat(path, follow_symlinks=False), info)
                and os.fstat(stream.fileno()).st_mtime_ns == info.st_mtime_ns,
                "Unstable material")
        return content


def _decode(content):
    def unique(pairs):
        result = dict(pairs)
        require(len(pairs) == len(result), "Duplicate JSON field")
        return result
    return json.loads(content.decode(), object_pairs_hook=unique)


def _json(path):
    return _decode(_read(path, 262144))


def _proof(entry, path, history):
    content = _read(path)
    require(hashlib.sha256(content).hexdigest() == entry["proof"], "Proof does not match")
    bundle = _decode(content)
    fields(bundle, ("receipt", "evidence"))
    require(digest(bundle["receipt"]) == digest({k:v for k,v in entry.items() if k != "proof"}),
            "Proof is for a different receipt")
    evidence = bundle["evidence"]
    if entry["type"] == "repro":
        fields(evidence, ("method", "red", "green"))
        for key, value in evidence.items():
            require(isinstance(value, str) and value.strip() and digest(value) == entry[key],
                    "Missing or incorrect reproduction evidence")
    elif entry["type"] == "review":
        fields(evidence, ("observations", "resolutions"))
        require(isinstance(evidence["observations"], str) and evidence["observations"].strip(),
                "Review observations missing")
        resolutions = evidence["resolutions"]
        fields(resolutions, entry["resolved"])
        previous = last_review([h for h in history if h["round"] < entry["round"]])
        for key, detail in resolutions.items():
            fields(detail, ("review", "candidate", "observation"))
            require(previous and key in previous["issues"] and detail["review"] == digest(previous)
                    and detail["candidate"] == entry["candidate"]
                    and isinstance(detail["observation"], str) and detail["observation"].strip() not in ("", key)
                    and digest(detail) == entry["resolved"][key], "Resolution proof mismatch")
    else:
        require(isinstance(evidence, str) and evidence.strip(), "Missing evidence")


def _plan(args):
    task = validate_task(_json(args.contract))
    workspace = None
    if task["kind"] != "report":
        from gateforge.observers.git import workspace as identify
        workspace = identify(args.workspace, args.state_root)
    else:
        require(not args.workspace, "No workspace for reports")
    contract = digest([task, workspace])
    if args.command == "plan":
        return dict(decide(task, contract, []), state="draft", next="register", actor="operator",
                    proposal=task, workspace=workspace)
    require((task["revision"] == 1) == (args.previous is None), "Unexpected predecessor")
    require(args.approve == contract, "Approval does not match this proposal")
    with ledger(args.state_root, create=task["revision"] == 1, write=True) as db:
        register(db, task, workspace, contract, args.previous, args.carry_review)
        return _project(db, task["task"])


def _project(db, name):
    row, task, history = current(db, name)
    out = decide(task, row["contract"], history, revoked=row["revoked"])
    if row["revision"] > 1:
        out["invalidated_revisions"] = list(range(1, row["revision"]))
    return out


def _prepare(args, row, task, history):
    entry = _json(args.input)
    envelope(entry, row["contract"])
    if entry["type"] == "artifact" and task["kind"] == "report":
        require(not args.workspace, "Unexpected workspace")
        report = _read(args.artifact)
        require(report.decode().strip() and b"\0" not in report, "Expected a text report")
        entry["facts"] = dict(material=hashlib.sha256(report).hexdigest(), paths=[])
    elif entry["type"] == "artifact":
        from gateforge.observers.git import observe
        require(bool(args.artifact) == (task["kind"] == "patch"), "Only patches take a file")
        patch = _read(args.artifact) if args.artifact else None
        entry["facts"] = observe(args.workspace, row["workspace"], task["scope"], patch)
    else:
        _proof(entry, args.artifact, history)
        if task["kind"] == "commit" and args.attest:
            from gateforge.observers.git import observe
            active = candidate(history)
            require(active and observe(args.workspace, row["workspace"], task["scope"]) == active["facts"],
                    "Current workspace differs from candidate")
    if entry["type"] == "artifact":
        entry["candidate"] = digest(entry)
    return entry


def handle(args):
    if args.command in ("plan", "register"):
        return _plan(args)
    name = token(args.task)
    root = args.state_root
    if args.command in ("assess", "status", "run", "drive", "verify", "open-pr"):
        with ledger(root) as db:
            project = getattr(args, "project", None)
            require(project is None or current(db, name)[1]["project"] == project, "Project mismatch")
            return _project(db, name)
    if args.command == "receive":
        with ledger(root) as db:
            row, task, history = current(db, name)
            require(not row["revoked"], "Revoked")
        entry = _prepare(args, row, task, history)
        if args.attest is not None:
            require(args.attest == digest(entry), "Attestation mismatch")
    with ledger(root, write=True) as db:
        row, task, history = current(db, name)
        contract = row["contract"]
        if args.command == "revoke":
            require(args.approve == contract, "Wrong approval")
            db.execute("UPDATE tasks SET revoked=1 WHERE contract=?", (contract,))
            return _project(db, name)
        require(not row["revoked"], "Revoked")
        if args.command == "rework":
            active = candidate(history)
            require(active, "No candidate")
            entry = dict(id="rework-"+str(active["round"]), type="rework", contract=contract,
                         candidate=active["candidate"], round=active["round"], review=args.approve)
        require(contract == entry["contract"], "Superseded contract")
        accepted = args.command == "rework" or args.attest is not None
        changed = record(db, contract, entry, accepted)
        if changed and accepted:
            validate_entry(task, history, entry)
        result = _project(db, name)
        if accepted:
            receipt_outcome(db, entry, result, changed)
            if changed:
                complete(db, result)
        if not accepted:
            result.update(reference=digest(entry), observed=entry)
        return result


def run(args):
    try:
        print(json.dumps(handle(args), sort_keys=True))
        return 0
    except (OSError, sqlite3.Error, subprocess.SubprocessError, UnicodeError, RecursionError, OverflowError):
        error = "Unable to verify local files, Git or ledger"
    except (RuntimeError, ValueError) as exc:
        error = str(exc)
    print(json.dumps({"ok": False, "error": error}), file=sys.stderr)
    return 1


def add_commands(sub):
    for cmd in ("plan", "register", "receive", "assess", "revoke", "rework"):
        parser = sub.add_parser(cmd, help=f"{cmd.capitalize()} a local task (no dispatch)")
        if cmd in ("plan", "register"):
            parser.add_argument("--contract", required=True, type=Path)
        else:
            parser.add_argument("task")
        if cmd in ("plan", "register", "receive"):
            parser.add_argument("--workspace", type=Path, help="Canonical absolute working directory for code")
        if cmd == "register":
            parser.add_argument("--carry-review", help="Reauthorize open blockers after revocation")
            parser.add_argument("--previous", help="Previous contract digest for a new revision")
        if cmd in ("register", "revoke", "rework"):
            parser.add_argument("--approve", required=True, help="Exact contract (or blocking review) digest")
        if cmd == "receive":
            parser.add_argument("--input", required=True, type=Path, help="Untrusted JSON envelope")
            parser.add_argument("--artifact", type=Path, help="Report, patch or proof file")
            parser.add_argument("--attest", help="Operator confirmation of exact content, origin and eligibility")


def route(args, root):
    if args.command in ("plan", "register", "receive", "assess", "revoke", "rework"):
        return run(args)
    if getattr(args, "task", None) is not None:
        require(args.command == "status" or args.dry_run, "Passive tasks cannot execute")
        return run(args)
    if args.command == "invocation":
        # Historical resolution rejects --apply before touching any file.
        return None
    path = root / "state.db"
    if path.is_symlink() or not path.is_file():
        return None
    try:
        with closing(sqlite3.connect(path.absolute().as_uri()+"?mode=ro&immutable=1", uri=True)) as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
    except sqlite3.Error:
        raise ValueError("Unable to identify ledger. Manual review required") from None
    if version != 3:
        return None
    if args.command in ("drive", "verify", "open-pr") and args.dry_run:
        args.task = args.run_id
        return run(args)
    raise ValueError("Passive ledger: use status --task ID or assess ID. Execution is disabled")
