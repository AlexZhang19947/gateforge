"""Pure decisions for local work. No client, store or platform dependencies."""
from __future__ import annotations

from gateforge.contracts.local import digest, require


def candidate(history):
    return next((h for h in reversed(history) if h["type"] == "artifact"), None)


def last_review(history):
    for h in reversed(history):
        if h["type"] == "review":
            return h
        if h["type"] == "carry":
            return h["blocker"]
    return None


def validate_entry(task, history, entry):
    """Only called for an operator-confirmed observation, never on a bare import."""
    active = candidate(history)
    previous = last_review(history)
    current = active["round"] if active else 0
    if entry["type"] == "artifact":
        require(task["endpoint"] != "review" or entry["session"], "Review needs implementation identity")
        require(entry["actor"] == task["author"], "Wrong author")
        require(entry["round"] == current + 1, "Unexpected candidate round")
        if history and history[0]["type"] == "carry":
            carry = history[0]
            require((entry["instance"],entry["session"]) == (carry["instance"],carry["session"])
                    and entry["facts"]["material"] not in carry["materials"], "Outstanding review needs new work")
        if active:
            require(history[-1]["type"] == "rework", "Rework requires an approved decision")
            require((entry["instance"],entry["session"]) == (active["instance"],active["session"]),
                    "Original implementation session required")
            require(all(h["facts"]["material"] != entry["facts"]["material"]
                        for h in history if h["type"] == "artifact"), "Replayed candidate")
        return
    require(active and entry["candidate"] == active["candidate"] and entry["round"] == current,
            "Wrong candidate or round")
    require(history[-1]["type"] != "rework", "Awaiting next candidate")
    if entry["type"] == "rework":
        require(previous and previous["contract"] == entry["contract"] and previous["round"] == current and previous["result"] == "fail"
                and entry["review"] == digest(history), "Rework must name the current blocking review")
        return
    criterion = next((c for c in task["criteria"] if c["id"] == entry["criterion"]), None)
    waiver = entry["type"] == "waiver"
    require(criterion and criterion["source"] == ("repro" if waiver else entry["type"])
            and entry["actor"] == criterion.get("waiver_by" if waiver else "by"),
            "Unexpected evidence source")
    prior = [h for h in history if h["round"] == current and h.get("criterion") == entry["criterion"]]
    if prior and entry["type"] == "check":
        require(all(h["check_id"] == entry["check_id"] for h in prior), "Check identity changed")
    elif prior and entry["type"] == "review":
        require(not previous["issues"] and entry["issues"], "One review seat per round")
    require(entry["type"] != "review" or (entry["session"] and active["session"]),
            "Review requires identifiable independent sessions")
    require(not entry["session"] or (entry["instance"],entry["session"]) != (active["instance"],active["session"]),
            "Evidence is not independent")
    facts = active["facts"]
    if entry["type"] in ("check", "repro"):
        require(entry["base"] == facts.get("base", "none")
                and entry["head"] == facts.get("head", facts["material"]), "Wrong check revision")
    if entry["type"] == "review":
        require(entry["isolated"] and entry["read_only"], "Review isolation unconfirmed")
        require(entry["material"] == facts["material"] and sorted(entry["covered"]) == facts["paths"],
                "Incomplete or stale review materials")
        unresolved = set(previous["issues"]) if previous else set()
        if previous:
            require((entry["instance"],entry["session"]) == (previous["instance"],previous["session"]),
                    "Original review session required")
        require(set(entry["resolved"]) == unresolved - entry["issues"].keys(),
                "Every previous blocker needs evidence or must remain open")
        require(len(set(entry["resolved"].values())) == len(entry["resolved"]), "Repeated resolution proof")


def decide(task, contract, history, *, revoked=False):
    """One projection for previews, receipt writes and status. Never sends a message."""
    active = candidate(history)
    number = active["round"] if active else 0
    bound = [h for h in history if h["round"] == number and "criterion" in h]
    results = []
    for c in task["criteria"]:
        observations = [h for h in bound if h["criterion"] == c["id"]]
        if observations and c["source"] == "check":
            latest = max(h["attempt"] for h in observations)
            observations = [h for h in observations if h["attempt"] == latest]
        found = observations[-1] if observations else None
        item = {"id": c["id"], "standard": c["standard"], "source": c["source"], "by": c.get("by", task["author"]), "state":"pending"}
        if active and c["source"] in ("artifact", "scope"):
            item.update(state="pass", evidence=active["facts"]["material"])
        elif len(observations) > 1 and c["source"] != "review":
            item.update(state="conflict", receipts=[digest(h) for h in observations])
        elif found and found["type"] == "waiver":
            item.update(state="waived", by=found["actor"], reason=found["reason"], evidence=found["proof"])
        elif found:
            item.update(state=found["result"], evidence=found["proof"], receipt=digest(found))
        results.append(item)
    passed = sum(i["state"] == "pass" for i in results)
    review = last_review(history)
    pending = [i for i in results if i["state"] == "pending"]
    failures = [i for i in results if i["state"] in ("fail", "conflict")]
    out = {"task": task["task"], "project": task["project"], "kind": task["kind"], "revision": task["revision"], "contract": contract,
           "endpoint": task["endpoint"], "round": number, "criteria": results,
           "passed": passed, "total": len(results), "external_authority": False,
           "waived": sum(i["state"] == "waived" for i in results),
           "requires": sorted({c["source"] for c in task["criteria"]} | {task["kind"]}),
           "invalidated_rounds": [h["round"] for h in history if h["type"] == "artifact" and h != active],
           "actor": task["author"], "basis": "local_operator_attestation"}
    if active:
        out.update(candidate=active["candidate"], facts=active["facts"])
    if history and history[-1]["type"] == "rework":
        out["handoff"] = {"candidate": active["candidate"], "review": history[-1]["review"],
                          "blocking_receipt": digest(review), "observations": results,
                          "actor": active["actor"], "session": active["session"], "instance": active["instance"],
                          "round": number+1, "criteria": task["criteria"], "issues": review["issues"]}
    if review and review["issues"]:
        out["open_review"] = {"blocking_receipt": digest(review), "issues": review["issues"]}
    if revoked:
        if review and review["issues"]:
            out["carry_review"] = digest(history)
        out.pop("handoff", None)
        out.update(state="revoked", next="stop", actor=None)
    elif not active:
        out.update(state="awaiting_material", next="receive")
    elif history[-1]["type"] == "rework":
        out.update(state="awaiting_rework", next="receive", issues=review["issues"])
    elif review and review["contract"] == contract and review["round"] == number and review["issues"]:
        out.update(state="changes_requested", next="approve_rework", actor="operator",
                   issues=review["issues"], review=digest(history))
    elif failures:
        out.update(state="blocked", next="resolve_failure", actor=failures[0]["by"])
    elif pending:
        out.update(state="awaiting_evidence", next="receive", actor=pending[0]["by"], missing=[i["id"] for i in pending])
    else:
        out.update(state="complete", next="none", actor=None,
                   decision=digest([contract, active["candidate"], results]))
    return out
