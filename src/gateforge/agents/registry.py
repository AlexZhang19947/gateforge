"""Dynamic, vendor-neutral agent registry.

Adding a new agent never requires modifying core decision logic, the SQLite
schema, existing adapters, or CLI argument enums. Adapters can be registered
directly at runtime or discovered via Python entry points (`gateforge.agents`).
"""

from __future__ import annotations

import importlib
from importlib.metadata import entry_points
from typing import Callable

from gateforge.agents.protocol import AgentAdapter, AgentCapability

BUILTIN_ADAPTER_SPECS: tuple[tuple[str, str], ...] = (
    ("codex", "gateforge.agents.codex:create_adapter"),
    ("opencode", "gateforge.agents.opencode:create_adapter"),
    ("agy", "gateforge.agents.agy:create_adapter"),
)

ENTRY_POINT_GROUP = "gateforge.agents"


class AgentNotFoundError(KeyError):
    """Raised when an agent name is not registered."""


class AgentRegistry:
    """Lazy registry mapping agent names to adapter factories."""

    def __init__(self) -> None:
        self._factories: dict[str, Callable[[], AgentAdapter]] = {}
        self._instances: dict[str, AgentAdapter] = {}

    def register(
        self,
        name: str,
        factory: Callable[[], AgentAdapter] | AgentAdapter,
        *,
        replace: bool = False,
    ) -> None:
        key = name.strip().lower()
        if not key:
            raise ValueError("Agent name must be non-empty")
        if key in self._factories and not replace:
            raise ValueError(f"Agent {key!r} is already registered")
        if callable(factory):
            self._factories[key] = factory
            self._instances.pop(key, None)
        else:
            if factory.capability.name.lower() != key:
                raise ValueError(
                    f"Adapter capability name {factory.capability.name!r} does not match {key!r}"
                )
            self._factories[key] = lambda adapter=factory: adapter
            self._instances[key] = factory

    def register_spec(self, name: str, spec: str, *, replace: bool = False) -> None:
        """Lazily register an adapter from a 'module.path:factory' import string."""
        module_name, sep, attr = spec.partition(":")
        if not sep or not module_name.strip() or not attr.strip():
            raise ValueError(f"Invalid adapter spec: {spec!r}")

        def _load() -> AgentAdapter:
            mod = importlib.import_module(module_name.strip())
            factory = getattr(mod, attr.strip())
            adapter = factory() if callable(factory) else factory
            return adapter

        self.register(name, _load, replace=replace)

    def discover_entry_points(self, group: str = ENTRY_POINT_GROUP) -> list[str]:
        """Register any installed third-party adapters exposing entry points."""
        loaded: list[str] = []
        for ep in entry_points(group=group):
            key = ep.name.strip().lower()
            if key in self._factories:
                continue

            def _load(entry=ep) -> AgentAdapter:
                target = entry.load()
                return target() if callable(target) else target

            self.register(key, _load)
            loaded.append(key)
        return loaded

    def names(self) -> list[str]:
        return sorted(self._factories.keys())

    def get(self, name: str) -> AgentAdapter:
        key = name.strip().lower()
        if key in self._instances:
            return self._instances[key]
        if key not in self._factories:
            raise AgentNotFoundError(
                f"Unknown agent {name!r}; registered: {', '.join(self.names()) or '(none)'}"
            )
        adapter = self._factories[key]()
        self._instances[key] = adapter
        return adapter

    def capabilities(self) -> list[AgentCapability]:
        return [self.get(name).capability for name in self.names()]

    def supports(self, name: str, action: str) -> bool:
        return self.get(name).capability.supports(action)


def default_registry(*, include_entry_points: bool = True) -> AgentRegistry:
    """Return a registry populated lazily with built-in and optional external adapters."""
    registry = AgentRegistry()
    for name, spec in BUILTIN_ADAPTER_SPECS:
        registry.register_spec(name, spec)
    if include_entry_points:
        registry.discover_entry_points()
    return registry
