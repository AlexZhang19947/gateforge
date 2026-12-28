"""Vendor-neutral agent protocol, capabilities, requests, and results."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Protocol, runtime_checkable

AGENT_ACTIONS: tuple[str, ...] = (
    "register",
    "receive",
    "query",
    "launch",
    "resume",
    "stop",
)

AGENT_RESULT_STATUSES: frozenset[str] = frozenset(
    {"completed", "failed", "timeout", "unknown", "cancelled"}
)


@dataclass(frozen=True)
class AgentCapability:
    """Honest capability declaration for a native agent CLI or host."""

    name: str
    display_name: str
    roles: tuple[str, ...] = ("implement",)
    supports_register: bool = True
    supports_receive: bool = True
    supports_query: bool = False
    supports_launch: bool = False
    supports_resume: bool = False
    supports_stop: bool = False
    supports_read_only: bool = False
    supports_structured_output: bool = False
    supports_ephemeral: bool = False
    notes: str = ""

    def __post_init__(self) -> None:
        if not self.name or not self.name.strip():
            raise ValueError("AgentCapability.name must be non-empty")
        if not self.display_name or not self.display_name.strip():
            raise ValueError("AgentCapability.display_name must be non-empty")

    def supports(self, action: str) -> bool:
        if action not in AGENT_ACTIONS:
            raise ValueError(f"Unknown agent action: {action!r}")
        return bool(getattr(self, f"supports_{action}"))

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "display_name": self.display_name,
            "roles": list(self.roles),
            "actions": {action: self.supports(action) for action in AGENT_ACTIONS},
            "supports_read_only": self.supports_read_only,
            "supports_structured_output": self.supports_structured_output,
            "supports_ephemeral": self.supports_ephemeral,
            "notes": self.notes,
        }


@dataclass(frozen=True)
class AgentRequest:
    """Bounded, immutable invocation request passed to an adapter."""

    task_id: str
    role: str
    prompt: str
    cwd: str
    permit_id: str
    owner_epoch: int
    revision: int = 1
    model: str | None = None
    effort: str | None = None
    read_only: bool = False
    session_id: str | None = None
    timeout_seconds: float = 600.0
    json_schema: str | None = None
    env: Mapping[str, str] | None = None
    options: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.task_id or not self.task_id.strip():
            raise ValueError("AgentRequest.task_id must be non-empty")
        if not self.role or not self.role.strip():
            raise ValueError("AgentRequest.role must be non-empty")
        if not self.permit_id or not self.permit_id.strip():
            raise ValueError("AgentRequest.permit_id must be non-empty")
        if type(self.owner_epoch) is not int or self.owner_epoch < 1:
            raise ValueError("AgentRequest.owner_epoch must be a positive integer")
        if type(self.revision) is not int or self.revision < 1:
            raise ValueError("AgentRequest.revision must be a positive integer")
        if self.timeout_seconds <= 0:
            raise ValueError("AgentRequest.timeout_seconds must be positive")


@dataclass(frozen=True)
class AgentResult:
    """Normalized outcome returned by an adapter without claiming approval."""

    agent: str
    status: str
    exit_code: int | None
    output: str
    stderr: str = ""
    declared_model: str | None = None
    actual_model: str | None = None
    session_id: str | None = None
    turn_id: str | None = None
    usage: dict[str, Any] | None = None
    raw_metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.status not in AGENT_RESULT_STATUSES:
            raise ValueError(f"Invalid AgentResult.status: {self.status!r}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "agent": self.agent,
            "status": self.status,
            "exit_code": self.exit_code,
            "output": self.output,
            "stderr": self.stderr,
            "declared_model": self.declared_model,
            "actual_model": self.actual_model,
            "session_id": self.session_id,
            "turn_id": self.turn_id,
            "usage": self.usage,
            "raw_metadata": dict(self.raw_metadata),
        }


def _clean_identity(value: Any) -> str | None:
    if isinstance(value, str):
        stripped = value.strip()
        if stripped:
            return stripped
    return None


def _clean_round(value: Any) -> int | None:
    if type(value) is int and value >= 1:
        return value
    return None


def evaluate_review_attestation(
    result: AgentResult,
    request: AgentRequest,
    *,
    expected_candidate: str | None = None,
    expected_round: int | None = None,
    expected_model: str | None = None,
) -> dict[str, Any]:
    """Evaluate whether a review result has verifiable native identity for M2 sign-off.

    Fail-closed: never uses declared_model, exit_code == 0 alone, or assistant output
    prose (such as 'PASS') as model identity or review sign-off evidence.
    """
    session_id = _clean_identity(result.session_id)
    actual_model = _clean_identity(result.actual_model)
    turn_id = _clean_identity(result.turn_id)

    missing_identity_fields: list[str] = []
    if session_id is None:
        missing_identity_fields.append("session_id")
    if actual_model is None:
        missing_identity_fields.append("actual_model")
    if turn_id is None:
        missing_identity_fields.append("turn_id")

    required_models = [
        m
        for m in (
            _clean_identity(expected_model),
            _clean_identity(request.model),
            _clean_identity(result.declared_model),
        )
        if m is not None
    ]
    if actual_model is not None and any(actual_model != m for m in required_models):
        identity_status = "MISMATCH"
    elif not missing_identity_fields:
        identity_status = "VERIFIED"
    else:
        identity_status = "UNVERIFIED"

    bound_candidate = _clean_identity(request.options.get("candidate"))
    raw_round = request.options.get("review_round")
    if raw_round is None and "round" in request.options:
        raw_round = request.options.get("round")
    bound_round = _clean_round(raw_round)

    reason = "ok"
    if request.role != "review":
        reason = "NOT_A_REVIEW_DISPATCH"
    elif result.status != "completed" or result.exit_code != 0:
        reason = "NON_COMPLETED_STATUS"
    elif request.read_only is not True:
        reason = "READ_ONLY_NOT_ENFORCED"
    elif identity_status == "MISMATCH":
        reason = "MODEL_IDENTITY_MISMATCH"
    elif missing_identity_fields:
        reason = "MISSING_NATIVE_IDENTITY:" + ",".join(missing_identity_fields)
    elif bound_candidate is None or bound_round is None:
        reason = "MISSING_CANDIDATE_OR_ROUND_BINDING"
    elif expected_candidate is not None and bound_candidate != _clean_identity(expected_candidate):
        reason = "CANDIDATE_MISMATCH"
    elif expected_round is not None and (type(expected_round) is not int or bound_round != expected_round):
        reason = "ROUND_MISMATCH"

    eligible = reason == "ok"
    return {
        "eligible": eligible,
        "mode": "attestable" if eligible else "unsigned_reference",
        "identity_status": identity_status,
        "missing_identity_fields": missing_identity_fields,
        "reason": reason,
        "task_id": request.task_id,
        "revision": request.revision,
        "candidate": bound_candidate,
        "round": bound_round,
        "session_id": session_id,
        "turn_id": turn_id,
        "actual_model": actual_model,
    }


@runtime_checkable
class AgentAdapter(Protocol):
    """Minimal contract for pluggable native agent adapters.

    Adapters own their CLI flags, output parsing, and auth discovery.
    The dispatch core never inspects vendor-specific databases or flags.
    """

    capability: AgentCapability

    def available(self) -> tuple[bool, str | None]:
        """Return (is_available, reason_if_unavailable) without calling any model."""
        ...

    def build_command(self, request: AgentRequest) -> list[str]:
        """Construct the argv list for launching or resuming this request."""
        ...

    def parse_output(
        self,
        *,
        stdout: str,
        stderr: str,
        exit_code: int | None,
        request: AgentRequest,
        timed_out: bool = False,
    ) -> AgentResult:
        """Decode raw CLI output into a normalized AgentResult."""
        ...

    def invoke(self, request: AgentRequest) -> AgentResult:
        """Execute the request (only permitted via DispatchGuard)."""
        ...
