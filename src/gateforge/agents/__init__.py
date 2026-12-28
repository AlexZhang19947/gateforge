"""Pluggable native agent protocol, registry, and guarded dispatch boundary (M3).

Core modules in this package (`protocol`, `registry`, `dispatch`) use only the
Python standard library and never import vendor adapters, provider SDKs, or
legacy orchestration flows.
"""

from gateforge.agents.dispatch import (
    DispatchDeniedError,
    DispatchGuard,
    DispatchRecord,
)
from gateforge.agents.protocol import (
    AGENT_ACTIONS,
    AgentAdapter,
    AgentCapability,
    AgentRequest,
    AgentResult,
)
from gateforge.agents.registry import (
    AgentNotFoundError,
    AgentRegistry,
    default_registry,
)

__all__ = [
    "AGENT_ACTIONS",
    "AgentAdapter",
    "AgentCapability",
    "AgentNotFoundError",
    "AgentRegistry",
    "AgentRequest",
    "AgentResult",
    "DispatchDeniedError",
    "DispatchGuard",
    "DispatchRecord",
    "default_registry",
]
