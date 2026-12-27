"""Versioned reconstruction from independently retained evidence, never live files."""
from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from hashlib import sha256
from pathlib import PurePosixPath

from gateforge.core.model_invocation import digest
from gateforge.core.resolution import number, packet, reference, require


C8 = "c8dd102b8716f94166b8a35fb8f7cd41d9175d71"
V769 = "769f517e0eb5c5320f38c559b7cfde23e042e60f"
_PLUGINS = {
    C8: "7cfee4a726f914802a98c65ec9d0751374badc475b0b6973463d535c335e1393",
    V769: "c94839f7dd275afe7c2b31e864e6d4eee8f6489137b8ef977a58cdbe0a90c3a3",
}


@dataclass(frozen=True)
class CustodyView:
    """Only opaque references may leave the independent custodian."""
    root: str
    attempt: str
    holder: str
    native: str
    session: str
    snapshot: str
    account: str
    principal: str
    workspace: str
    generation: int
    observed: int
    expires: int

    @property
    def ref(self):
        return digest(["custody-view.v1", asdict(self)])

    def check(self, root, attempt, now):
        for value in (self.holder, self.native, self.session, self.snapshot, self.account, self.principal, self.workspace):
            reference(value)
        require(self.root == root and self.attempt == attempt and number(self.generation) > 0
                and number(self.observed) <= now < number(self.expires) <= self.observed + 300,
                "CUSTODY_LOST")


@dataclass(frozen=True)
class Candidate:
    request: str
    session: str
    model: str
    effort: str


def _verify_policy(slot, role):
    # These two writers share the same compiler. Rebuild from the retained
    # fields alone. Missing defaults in a supposedly frozen slot must fail.
    from gateforge.routing.policy import RoutingPolicyError, build_frozen_routing_snapshot
    try:
        pool = {k:slot[k] for k in ("provider", "family", "engine", "subscription_policy")}
        spec = {k:slot[k] for k in ("pool", "effort", "model")}
        frozen = build_frozen_routing_snapshot(
            models_cfg={"pools":{spec["pool"]:pool}, "slots":{role:spec}},
            profile={"project_id":"offline", "data_tier":"public"}, track="standard")
        require(digest(frozen["frozen_slots"][role]) == digest(slot), "HISTORICAL_POLICY_INVALID")
    except (RoutingPolicyError, KeyError, TypeError, AttributeError):
        require(False, "HISTORICAL_POLICY_INVALID")


@dataclass(frozen=True)
class Origin:
    """Test protocol for the archive held outside the submitted resolution."""
    revision: str
    claim_sha256: str | None
    project: str
    directory: str
    device: int
    inode: int
    binary: str
    binary_sha256: str
    proof: str
    plugin: str
    request: str
    captured_ms: int
    session: str
    snapshot: str
    unique_roots: int
    view: CustodyView
    candidates: tuple[Candidate, ...]
    slot_ref: str
    route_ref: str
    original_binding: str

    @property
    def ref(self):
        return digest(["probe-origin.v1", asdict(self)])

    def reconstruct(self, slot):
        require(type(self.revision) is str and self.revision in _PLUGINS and type(self.plugin) is str
                and sha256(self.plugin.encode()).hexdigest() == _PLUGINS[self.revision], "ORIGIN_UNVERIFIED")
        if self.revision == C8 or self.claim_sha256 is not None:
            require(self.claim_sha256 == sha256(self.revision.encode()).hexdigest(), "CLAIM_UNVERIFIED")
        policy = slot["subscription_policy"]
        for path in (self.directory, self.binary):
            require(type(path) is str and PurePosixPath(path).is_absolute()
                    and str(PurePosixPath(path)) == path and ".." not in PurePosixPath(path).parts,
                    "ORIGIN_UNVERIFIED")
        require(PurePosixPath(self.directory).parts[-2:] == ("go", policy["runtime_id"])
                and number(self.inode) > 0, "ORIGIN_UNVERIFIED")
        db = (number(self.device), self.inode)
        proof = packet(self.proof.encode()) if type(self.proof) is str else {}
        require(proof.get("binary_sha256") == reference(self.binary_sha256)
                and proof.get("project_id") == self.project
                and all(proof.get(k) == policy[k] for k in ("account_ref", "workspace_ref"))
                and all(proof.get(k) is False for k in ("allow_paid_fallback", "use_balance", "auto_purchase")),
                "PROOF_UNVERIFIED")
        start, end = number(proof.get("checked_at")), number(proof.get("expires_at"))
        require(start <= number(self.captured_ms)//1000 < end <= start + 86400, "PROOF_UNVERIFIED")
        inputs = [slot, self.project, "probe", self.directory, db, self.binary,
                  self.binary_sha256, proof, self.plugin, "standalone"]
        if self.revision == C8:
            binding = suffix = digest(inputs)
        else:
            binding = digest([*inputs, "GateForge"])
            suffix = digest(["go-probe-v1", self.project, policy["account_ref"], policy["workspace_ref"], start])
        return "probe_" + suffix, binding

    def verify(self, subject, slot, root, now):
        require(subject.frozen_route and self.route_ref == subject.route_ref and self.slot_ref == digest(slot),
                "FROZEN_ROUTE_MISMATCH")
        _verify_policy(slot, subject.role)
        run, binding = self.reconstruct(slot)
        require(binding == self.original_binding, "ORIGIN_MISMATCH")
        require(subject.epoch == 1 and slot["model"] == "opencode-go/deepseek-v4.1-flash"
                and (subject.run, subject.binding, subject.project_ref, subject.request)
                == (run, binding, digest(self.project), self.request), "ORIGIN_MISMATCH")
        view = self.view
        require(type(view) is CustodyView, "CUSTODY_LOST")
        view.check(root, subject.attempt, now)
        policy = slot["subscription_policy"]
        require(subject.start_ms <= self.captured_ms <= subject.end_ms <= view.observed*1000 + 999
                and number(self.unique_roots) == 1
                and (view.session, view.snapshot, view.native, view.account, view.workspace) ==
                (self.session, self.snapshot, digest(["native.v1", self.device, self.inode]),
                 policy["account_ref"], policy["workspace_ref"]), "SESSION_UNVERIFIED")
        # A session narrows the search, never the independent send/outcome verdict.
        require(type(self.candidates) is tuple and len(self.candidates) <= 1000, "INVALID_CANDIDATES")
        seen, hits = set(), 0
        for item in self.candidates:
            require(type(item) is Candidate and reference(item.request) not in seen, "INVALID_CANDIDATES")
            seen.add(item.request)
            if reference(item.session) == view.session:
                require(item.model == slot["model"] and item.effort == slot["effort"], "SESSION_UNVERIFIED")
                hits += 1
        require(hits <= 1, "MULTIPLE_REQUESTS")
        return replace(subject, origin=self.ref, native=view.native, session=view.session,
                       view_ref=view.ref, generation=view.generation, provider=digest([asdict(c) for c in self.candidates]),
                       matches=hits)
