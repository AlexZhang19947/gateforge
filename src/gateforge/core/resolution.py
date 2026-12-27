"""Pure, strict historical probe adjudication. No grant or transport APIs."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Protocol

from gateforge.core.metering import unique_fields
from gateforge.core.model_invocation import digest

NOT_SENT = "CONFIRMED_NOT_SENT"
TERMINAL = "CONFIRMED_TERMINAL"
RISK = "TERMINAL_UNATTRIBUTED"
BLOCKED = "STILL_UNRESOLVED"
DECISIONS = (NOT_SENT, TERMINAL, RISK)
MAX_PACKET = 16384
DYNAMIC_SECONDS = 300
APPROVAL_SECONDS = 900


class Refused(ValueError):
    """Only fixed codes may cross this boundary."""


def require(condition, reason="INVALID_RESOLUTION_INPUT"):
    if not condition:
        raise Refused(reason)


def reference(value):
    require(type(value) is str and re.fullmatch("[0-9a-f]{64}", value))
    return value


def exact(obj, keys):
    require(type(obj) is dict and obj.keys() == set(keys))


def number(value):
    require(type(value) is int and 0 <= value < 2**63)
    return value


def packet(raw: bytes) -> dict:
    require(type(raw) is bytes and len(raw) <= MAX_PACKET)
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_fields)
    except (ValueError, RecursionError):
        raise Refused("INVALID_RESOLUTION_INPUT") from None
    require(type(data) is dict)
    return data


# A manifest contains references to the separately held, authenticated
# evidence. A file, a billing receipt or a hash alone cannot establish trust.
_REFS = ("target", "origin", "session", "native", "provider", "transport", "isolation", "process")
_ENUMS = {
    "schema": ("probe-evidence.v1",),
    "attribution": ("CONTINUOUS", "UNVERIFIED"),
    "execution": ("STOPPED", "LIVE", "UNKNOWN"),
    "native_state": ("IDLE", "SUSPENDED", "UNKNOWN"),
    "custody": ("CLEAN_NATIVE", "SEALED_NATIVE", "UNVERIFIED"),
    "coverage": ("COMPLETE", "DELAYED", "TRUNCATED", "EXPIRED", "AGGREGATE", "UNKNOWN"),
    "send": ("NONE_CONFIRMED", "AT_MOST_ONE", "ONE_CONFIRMED", "UNKNOWN", "MULTIPLE"),
    "outcome": ("NOT_RECEIVED", "TERMINAL", "UNATTRIBUTED", "NO_MATCH", "PENDING", "CONFLICT"),
    "remote_queue": ("SETTLED", "ACTIVE", "UNKNOWN"),
    "billing": ("NO_CHARGE_OBSERVED", "UNKNOWN", "DISPUTED", "PAID_FALLBACK"),
    "policy": ("CLEAR", "VIOLATION", "UNKNOWN"),
}
_TIMES = ("window_start_ms", "window_end_ms", "observed_at", "expires_at", "generation")


def evidence(raw, *, target, start_ms, end_ms):
    data = packet(raw)
    exact(data, (*_REFS, *_ENUMS, *_TIMES))
    for key in _REFS:
        reference(data[key])
    for key, options in _ENUMS.items():
        require(data[key] in options)
    for key in _TIMES:
        number(data[key])
    require(data["generation"] > 0, "INVALID_CUSTODY_GENERATION")
    require(data["target"] == reference(target), "EVIDENCE_TARGET_MISMATCH")
    require(data["window_start_ms"] <= start_ms <= end_ms <= data["window_end_ms"]
            <= data["observed_at"] * 1000 + 999, "INCOMPLETE_WINDOW")
    require(0 < data["expires_at"] - data["observed_at"] <= DYNAMIC_SECONDS, "INVALID_EVIDENCE_TTL")
    return data


def classify(data):
    """Ordered rules for validated assertions, not a trust or billing decision."""
    if (data["attribution"] != "CONTINUOUS" or data["execution"] != "STOPPED"
            or data["coverage"] != "COMPLETE" or data["remote_queue"] != "SETTLED"
            or data["policy"] != "CLEAR" or data["billing"] in ("PAID_FALLBACK", "DISPUTED")):
        return BLOCKED
    if data["native_state"] == "UNKNOWN" or data["custody"] == "UNVERIFIED":
        return BLOCKED
    if data["native_state"] == "SUSPENDED" and data["custody"] != "SEALED_NATIVE":
        return BLOCKED
    send, result = data["send"], data["outcome"]
    if result == "NOT_RECEIVED" and send in ("NONE_CONFIRMED", "AT_MOST_ONE"):
        return NOT_SENT
    if send == "NONE_CONFIRMED" and result == "NO_MATCH":
        return NOT_SENT
    if result == "TERMINAL" and send == "ONE_CONFIRMED":
        return TERMINAL
    if send in ("AT_MOST_ONE", "ONE_CONFIRMED") and result in ("UNATTRIBUTED", "NO_MATCH"):
        return RISK
    return BLOCKED


@dataclass(frozen=True)
class Approval:
    purpose: str
    serial: str
    subject: str
    issuer: str
    issued_at: int
    expires_at: int
    signature: bytes

    def claims(self):
        return {"schema": "resolution-approval.v1", "purpose": self.purpose, "serial": self.serial,
                "subject": self.subject, "issuer": self.issuer, "issued_at": self.issued_at,
                "expires_at": self.expires_at}


class Verifier(Protocol):
    """The implementation pins issuers by purpose outside the submitted packet."""
    def verify(self, issuer: str, purpose: str, claims_ref: str, signature: bytes) -> bool: ...


def validate_approval(item, purpose, subject, verifier, now):
    require(type(item) is Approval and item.purpose == purpose and item.subject == subject, "APPROVAL_MISMATCH")
    for ref in (item.issuer, item.serial, item.subject):
        reference(ref)
    require(type(item.signature) is bytes and 0 < len(item.signature) <= 4096)
    lifetime = DYNAMIC_SECONDS if purpose in ("ATTEST_EVIDENCE", "LIMIT_PROOF") else APPROVAL_SECONDS
    require(number(item.issued_at) <= now < number(item.expires_at) <= item.issued_at + lifetime,
            "APPROVAL_EXPIRED")
    claims_ref = digest(item.claims())
    require(verifier.verify(item.issuer, purpose, claims_ref, item.signature) is True, "UNTRUSTED_APPROVAL")
    return claims_ref
