"""Passive handoffs. Data here never grants execution or remote permissions."""
from __future__ import annotations

import hashlib
import json
import re

from gateforge.core.redactor import contains_secret


def require(condition, message):
    if not condition:
        raise ValueError(message)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     allow_nan=False).encode()).hexdigest()


def fields(value, required, optional=()):
    require(isinstance(value, dict) and set(required) <= value.keys()
            and value.keys() <= set(required) | set(optional), "Invalid or unexpected fields")


def token(value):
    require(isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,95}", value)
            and not contains_secret(value), "Invalid identifier")
    return value


def sha(value):
    require(isinstance(value, str) and re.fullmatch("[a-f0-9]{64}", value)
            and value != "0" * 64, "Expected SHA-256 digest")
    return value


def description(value):
    require(isinstance(value, str) and 0 < len(value.strip()) <= 512
            and not contains_secret(value) and value.isprintable(), "Invalid or sensitive description")


def paths(items):
    require(isinstance(items, list) and len(items) <= 4096, "Invalid path list")
    for p in items:
        require(isinstance(p, str) and p and len(p) <= 1024 and p.isprintable()
                and not contains_secret(p) and "\\" not in p and ":" not in p
                and all(part.casefold() not in ("", ".", "..", ".git") for part in p.removesuffix("/").split("/")),
                "Invalid relative path")
    require(len(set(items)) == len(items), "Duplicate path")


def matches(path, rule):
    return path == rule or (rule.endswith("/") and path.startswith(rule))


def verify_paths(scope, changed, history):
    paths(changed)
    paths(history)
    require(changed and not any(p.endswith("/") for p in history + changed), "Empty or ambiguous change")
    for p in history + changed:
        require(any(matches(p, r) for r in scope["allow"])
                and not any(matches(p.casefold(), r.casefold()) for r in scope["deny"]), "Outside approved scope")
    for r in scope["required"]:
        require(any(matches(p, r) for p in changed), "Missing required change")
    if scope["expected"]:
        require(any(matches(p, r) for p in changed for r in scope["expected"]), "Disjoint expected scope")


def validate_task(task):
    fields(task, ("task", "revision", "project", "goal", "kind", "endpoint", "author", "criteria"),
           ("scope", "policy", "bugfix"))
    for k in ("task", "project", "author"):
        token(task[k])
    require(not task["task"].startswith("probe_"), "Reserved task name")
    description(task["goal"])
    require(type(task["revision"]) is int and 1 <= task["revision"] < 2**31, "Invalid revision")
    kind = task["kind"]
    require(kind in ("report", "patch", "commit") and task["endpoint"] in (kind, "review"),
            "Only local endpoints are supported")
    if "policy" in task:
        sha(task["policy"])
    criteria = task["criteria"]
    require(isinstance(criteria, list) and 1 <= len(criteria) <= 64, "Expected acceptance criteria")
    seen = set()
    sources = set()
    for c in criteria:
        fields(c, ("id", "standard", "source"), ("by", "waiver_by"))
        key = token(c["id"])
        require(key not in seen, "Duplicate criterion")
        seen.add(key)
        description(c["standard"])
        source = c["source"]
        require(source in ("artifact", "scope", "manual", "check", "repro", "review"), "Unsupported source")
        if source in ("scope", "artifact"):
            require("by" not in c and source not in sources, "Redundant automatic criterion")
        else:
            require(token(c.get("by")).casefold() != task["author"].casefold(), "Self certification")
        require(source != "review" or source not in sources, "Only one review seat is supported")
        if "waiver_by" in c:
            require(source == "repro" and token(c["waiver_by"]).casefold() != task["author"].casefold(),
                    "Unauthorized waiver role")
        sources.add(source)
    require(type(task.get("bugfix", False)) is bool and (not task.get("bugfix") or "repro" in sources),
            "Bugfix needs independent reproduction")
    require(("review" in sources) == (task["endpoint"] == "review"), "Review endpoint mismatch")
    if kind == "report":
        require("artifact" in sources, "Report requires an artifact criterion")
        require("scope" not in task and not (sources & {"scope", "repro"}), "Report cannot assert Git facts")
    else:
        require("scope" in sources, "Code requires scope evidence")
        scope = task.get("scope")
        fields(scope, ("repo", "base", "branch", "allow", "deny", "expected", "required"))
        token(scope["repo"])
        require(isinstance(scope["base"], str) and re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?",scope["base"])
                and scope["base"].strip("0"), "Invalid base commit")
        paths([scope["branch"]])
        for k in ("allow", "deny", "expected", "required"):
            paths(scope[k])
        require(scope["allow"], "Missing authorization boundary")
        for p in scope["required"]:
            require(any(matches(p, r) or matches(r, p) for r in scope["allow"])
                    and not any(matches(p.casefold(), r.casefold()) for r in scope["deny"]), "Conflicting required path")
    return task


def envelope(data, contract):
    """Check the wire shape before accepting even a reference. No paths to open here."""
    common = ("id", "contract", "round", "actor", "instance", "session", "turn", "type")
    extra = {
        "artifact": (),
        "waiver": ("candidate", "criterion", "proof", "reason"),
        "manual": ("candidate", "criterion", "proof", "result"),
        "check": ("candidate", "criterion", "proof", "result", "check_id", "attempt", "base", "head"),
        "repro": ("candidate", "criterion", "proof", "result", "method", "base", "head", "red", "green",
                  "base_exit", "head_exit"),
        "review": ("candidate", "criterion", "proof", "result", "material", "covered",
                   "isolated", "read_only", "issues", "resolved"),
    }
    require(isinstance(data, dict) and data.get("type") in tuple(extra), "Unknown handoff type")
    kind = data["type"]
    fields(data, common + extra[kind])
    require(sha(data["contract"]) == contract, "Stale contract")
    for k in ("id", "actor"):
        token(data[k])
    origin = [data[k] for k in ("instance", "session", "turn")]
    if any(v is not None for v in origin):
        for v in origin:
            token(v)
    require(type(data["round"]) is int and 1 <= data["round"] < 2**31, "Invalid round")
    if kind == "artifact":
        return
    token(data["criterion"])
    sha(data["candidate"])
    sha(data["proof"])
    if kind == "waiver":
        description(data["reason"])
        return
    require(data["result"] in ("pass", "fail"), "Invalid outcome")
    if kind == "review":
        sha(data["material"])
        paths(data["covered"])
        require(type(data["read_only"]) is bool and type(data["isolated"]) is bool, "Invalid review boundary")
        for key in ("issues", "resolved"):
            items = data[key]
            require(isinstance(items, dict) and len(items) <= 100, "Invalid issue map")
            for name, value in items.items():
                token(name)
                if key == "issues":
                    description(value)
                else:
                    sha(value)
        require(bool(data["issues"]) == (data["result"] == "fail"), "Review outcome contradicts issues")
    if kind == "check":
        token(data["check_id"])
        require(type(data["attempt"]) is int and 0 < data["attempt"] < 2**31, "Invalid check attempt")
    if kind == "repro":
        require(type(data["base_exit"]) is int and type(data["head_exit"]) is int
                and data["base_exit"] == 1 and data["head_exit"] in (0, 1)
                and (data["head_exit"] == 0) == (data["result"] == "pass"), "Inconclusive reproduction")
        for key in ("method", "red", "green"):
            sha(data[key])
        require(data["red"] != data["green"], "Distinct baseline and candidate evidence required")
    if kind in ("repro", "check"):
        for field in ("base", "head"):
            token(data[field])
