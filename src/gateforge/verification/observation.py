"""Bind controller observations to one repository, candidate, check and attempt."""
import json

from gateforge.core.model_invocation import digest


def bind_ci(store, run, head, code, log, evidence, guard):
    item = {"repo_id": run["repo_id"], "candidate_id": run["active_candidate_id"],
            "head_sha": head, "exit_code": code, "log_digest": digest(log)}
    if evidence is None:
        return digest(item), {}
    if (not isinstance(evidence, dict) or any(evidence.get(k) != val for k, val in item.items())
            or any(not isinstance(evidence.get(k), str) or not evidence[k].strip()
                   for k in ("source", "check_run_id"))
            or type(evidence.get("attempt")) is not int or evidence["attempt"] < 1
            or type(evidence.get("exit_code")) is not int):
        raise ValueError("CI_EVIDENCE_STALE")
    flags = {k: evidence.get(k) for k in ("cancelled", "superseded", "baseline_also_failed")}
    if any(type(x) is not bool for x in flags.values()):
        raise ValueError("Missing structured CI outcome")
    item["reference"] = digest([item["repo_id"], evidence["source"], evidence["check_run_id"], evidence["attempt"]])
    item.update(flags)
    with store.transaction(run_id=run["run_id"]) as conn:
        guard(conn)
        rows = conn.execute("SELECT run_id,payload_json FROM receipts WHERE receipt_type='ci_observation'")
        for rid, raw in rows:
            prior = json.loads(raw)
            if prior.get("reference") == item["reference"]:
                if prior != item or rid != run["run_id"]:
                    raise ValueError("CI_EVIDENCE_STALE")
                return digest(item), flags
        conn.execute("INSERT INTO receipts(run_id,receipt_type,candidate_id,payload_json,created_at) "
                     "VALUES(?,'ci_observation',?,?,datetime('now'))",
                     (run["run_id"], item["candidate_id"], json.dumps(item, sort_keys=True)))
    return digest(item), flags
