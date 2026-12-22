"""Redacted Content-Addressed Storage (CAS) for large command outputs and artifacts."""

from __future__ import annotations

import hashlib
import os
import tempfile
from pathlib import Path

from forge_harness.core.redactor import redact_text


class RedactedCAS:
    """Stores immutable UTF-8 blobs keyed by SHA-256 after mandatory redaction."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def _blob_path(self, sha256_hex: str) -> Path:
        if len(sha256_hex) != 64 or any(c not in "0123456789abcdef" for c in sha256_hex):
            raise ValueError(f"Invalid SHA-256 digest: {sha256_hex!r}")
        return self.root / sha256_hex[:2] / sha256_hex

    def put_text(self, content: str) -> str:
        """Redact content, atomically persist to CAS, and return its SHA-256 hex digest."""
        sanitized = redact_text(content)
        data = sanitized.encode("utf-8")
        digest = hashlib.sha256(data).hexdigest()
        dest = self._blob_path(digest)
        if dest.exists():
            return digest
        dest.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=str(dest.parent), prefix=".tmp_cas_")
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, dest)
        except Exception:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise
        return digest

    def get_text(self, sha256_hex: str, verify: bool = True) -> str:
        """Read a blob by SHA-256 digest, optionally verifying integrity."""
        path = self._blob_path(sha256_hex)
        data = path.read_bytes()
        if verify:
            actual = hashlib.sha256(data).hexdigest()
            if actual != sha256_hex:
                raise RuntimeError(f"CAS integrity mismatch: expected {sha256_hex}, got {actual}")
        return data.decode("utf-8")

    def exists(self, sha256_hex: str) -> bool:
        return self._blob_path(sha256_hex).exists()
