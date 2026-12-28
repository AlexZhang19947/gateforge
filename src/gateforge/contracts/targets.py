"""Static command vocabulary, shared with legacy drive."""

ALLOWED_DRIVE_UNTIL: tuple[str, ...] = (
    "scout",
    "route_pre_review",
    "implement",
    "verify",
    "pr",
    "merge",
    "staging",
    "done",
)
DEFAULT_MAX_STEPS = 12
