"""Dedicated OpenCode 2.x service, metadata-only preflight and bound invocation."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
import time
from pathlib import Path

from gateforge.adapters.isolation import clean_env, sandbox
from gateforge.adapters.opencode_cli import OpenCodeCliAdapter
from gateforge.adapters.process_utils import run_in_process_group
from gateforge.core.model_invocation import digest
from gateforge.routing.config import load_models_config, load_project_profile
from gateforge.routing.policy import RoutingPolicyError, build_frozen_routing_snapshot


def require(condition, error):
    if not condition:
        raise RoutingPolicyError(error)


def reference(identifier):
    require(isinstance(identifier, str) and bool(identifier.strip()), "IDENTITY_UNKNOWN")
    return hashlib.sha256(identifier.encode()).hexdigest()


def evaluate(slot, auth, usage, catalog, attestation, now):
    """Project only identifiers' hashes and bounded counters. Never echo provider output."""
    policy = slot["subscription_policy"]
    connections = [c for item in auth if item.get("id") == "opencode" for c in item["connections"]]
    require(len(connections) == 1 and connections[0].get("method") == "oauth"
            and connections[0].get("type") == "credential", "OAUTH_REQUIRED")
    account = reference(connections[0].get("credentialID") or connections[0].get("id"))
    require(account == policy["account_ref"], "ACCOUNT_MISMATCH")
    current = usage.get("data") or {}
    workspace = reference((current.get("workspace") or {}).get("id"))
    require(workspace == policy["workspace_ref"], "WORKSPACE_MISMATCH")
    go = current.get("go")
    require(isinstance(go, dict) and go.get("active", True) is True, "GO_UNAVAILABLE")
    windows = {}
    for name in ("rolling", "weekly", "monthly"):
        window = go.get(name) or {}
        used = window.get("percent")
        require(type(used) in (int, float) and 0 <= used <= 100 and window.get("limited") is False
                and 100 - used >= policy["min_remaining_pct"], "QUOTA_BLOCKED_" + name.upper())
        windows[name] = used
    matches = [m for m in catalog["data"] if m.get("providerID") == "opencode-go"
               and m.get("id") == slot["model_id"]]
    require(len(matches) == 1, "GO_MODEL_UNAVAILABLE")
    variants = matches[0].get("variants", {})
    if isinstance(variants, list):
        variants = {v["id"]: v for v in variants}
    require(isinstance(variants, dict) and isinstance(variants.get(slot["effort"]), dict)
            and variants[slot["effort"]].get("disabled", False) is False, "VARIANT_UNAVAILABLE")
    start, end = attestation.get("checked_at"), attestation.get("expires_at")
    require(type(start) is int and type(end) is int and start <= now < end <= start + 86400
            and attestation.get("account_ref") == account and attestation.get("workspace_ref") == workspace
            and attestation.get("allow_paid_fallback") is False and attestation.get("auto_purchase") is False
            and attestation.get("use_balance") is False, "BILLING_UNVERIFIED")
    for settings in (current, go):
        for key in ("useBalance", "allowPaidFallback", "autoPurchase"):
            require(settings.get(key, False) is False, "PAID_FALLBACK_ENABLED")
    return {"account_ref": account, "workspace_ref": workspace, "used_pct": windows,
            "billing_source": "operator_attestation", "expires_at": end}


def _private(path):
    st = path.lstat()
    require(path.is_file() and not path.is_symlink() and st.st_uid == os.getuid()
            and st.st_nlink == 1 and not (st.st_mode & 0o077), "PRIVATE_RUNTIME_FILE_REQUIRED")
    return (st.st_dev, st.st_ino)


# No shell, subagent, external directory, web, MCP or mutable project policy.
_PLUGIN = """
import {writeFileSync} from 'node:fs'
export default {
  id: 'gateforge-constraints',
  async setup(ctx) {
    const deny = () => process.exit(76)
    let count = 0
    await ctx.session.hook('retry', deny)
    await ctx.session.hook('title', e => { e.result = 'GateForge' })
    await ctx.session.hook('compaction', deny)
    await ctx.session.hook('generate', deny)
    await ctx.session.hook('model.request', e => {
      if (e.kind !== 'primary' || e.model.providerID !== 'opencode-go' ||
          e.model.id !== process.env.GF_MODEL || e.model.variant !== process.env.GF_VARIANT) deny()
      writeFileSync(process.env.GF_PRIMARY, 'primary', {mode: 0o600})
    })
    await ctx.session.hook('context', e => {
      const probe = process.env.GF_MODE === 'probe'
      if (probe) {
        if (++count > 1) deny()
        e.system.length = 0
        e.options.maxTokens = 128
      }
      const tools = probe ? [] : ['read','glob','grep']
      if (process.env.GF_MODE === 'implement') tools.push('write','edit','apply_patch')
      for (const k of Object.keys(e.tools)) if (!tools.includes(k)) delete e.tools[k]
    })
    writeFileSync(process.env.GF_READY, 'ready', {mode: 0o600})
  }
}
"""


class GoRuntime:
    engine_name = "opencode_cli"

    def __init__(self, slot, config_root, project, role, *, probe=False):
        require(slot.get("subscription_policy"), "GO_BINDING_REQUIRED")
        self.slot, self.root, self.project, self.role = slot, Path(config_root).resolve(), project, role
        self.mode = "probe" if probe else ("review" if role == "slot:auditor" else "implement")
        self.directory = self.root / "go" / slot["subscription_policy"]["runtime_id"]
        self.db = self.directory / "opencode.db"
        self.approval = self.directory / "billing.json"
        self.identity = None
        self.report = {}

    def _policy(self):
        current = build_frozen_routing_snapshot(
            models_cfg=load_models_config(self.root), profile=load_project_profile(self.project, config_root=self.root),
            track="standard")["frozen_slots"].get(self.role)
        require(current == self.slot, "ROUTING_CHANGED")

    def _binding(self):
        self._policy()
        require(self.directory.resolve() == self.directory and self.directory.is_dir()
                and self.directory.stat().st_uid == os.getuid() and not self.directory.stat().st_mode & 0o077,
                "DEDICATED_RUNTIME_REQUIRED")
        db_ref = _private(self.db)
        for suffix in ("-wal", "-shm", "-journal"):
            path = Path(str(self.db) + suffix)
            if path.exists() or path.is_symlink():
                _private(path)
        _private(self.approval)
        proof = json.loads(self.approval.read_text())
        require(proof.get("project_id") == self.project, "PROJECT_BINDING_REQUIRED")
        path = shutil.which("opencode")
        require(path, "OPENCODE_UNAVAILABLE")
        binary = Path(path).resolve(strict=True)
        h = hashlib.sha256()
        with binary.open("rb") as source:
            for chunk in iter(lambda: source.read(1024 * 1024), b""):
                h.update(chunk)
        binary_id = h.hexdigest()
        require(binary_id == proof.get("binary_sha256"), "UNAPPROVED_EXECUTABLE")
        identity = digest([self.slot, self.project, self.mode, str(self.directory), db_ref,
                           str(binary), binary_id, proof, _PLUGIN, "standalone"])
        require(self.identity in (None, identity), "RUNTIME_DRIFT")
        return binary, proof, identity

    def _environment(self, home, work):
        plugin = home / "guard"
        plugin.mkdir()
        (plugin / "index.js").write_text(_PLUGIN)
        rules = [{"action": "*", "resource": "*", "effect": "deny"}]
        if self.mode != "probe":
            for action in (["read", "edit"] if self.mode == "implement" else ["read"]):
                rules.append({"action": action, "resource": str(work / "*"), "effect": "allow"})
        config = {"enabled_providers": ["opencode-go"], "permissions": rules, "plugins": [str(plugin)],
                  "share": "disabled", "snapshot": False, "autoupdate": False, "mcp": {}}
        env = clean_env(home)
        env.update(OPENCODE_DB=str(self.db), OPENCODE_CONFIG_DIR=str(home / "config"),
                   OPENCODE_CONFIG_CONTENT=json.dumps(config), OPENCODE_DISABLE_AUTOUPDATE="true",
                   OPENCODE_DISABLE_PROJECT_CONFIG="true", OPENCODE_DISABLE_CLAUDE_CODE="true",
                   OPENCODE_DISABLE_FILEWATCHER="true", OPENCODE_DISABLE_FREE_MODELS="true",
                   GF_PRIMARY=str(home / "primary"), GF_READY=str(home / "ready"), GF_MODE=self.mode, GF_MODEL=self.slot["model_id"],
                   GF_VARIANT=self.slot["effort"])
        return env

    def _run(self, args, home, env, cwd, timeout):
        prompt = None
        if args[1] == "run":
            require(args[-2] == "--", "INVALID_INVOCATION")
            args, prompt = args[:-2], args[-1]
        cmd = sandbox(args, home=home, work=cwd, mode=self.mode, db=self.db)
        return run_in_process_group(cmd, cwd=str(cwd), env=env, timeout_seconds=timeout, input_text=prompt)

    def _inspect(self, home, env, work):
        binary, proof, binding = self._binding()
        def metadata(*args):
            raw = self._run([str(binary), *args, "--standalone", "--log-level", "none"], home, env, work, 20)
            require(not raw.timed_out and raw.exit_code == 0, "METADATA_UNAVAILABLE")
            return json.loads(raw.stdout)
        auth = metadata("auth", "list", "--format", "json")
        usage = metadata("api", "experimental.usage.limits")
        catalog = metadata("api", "model.list")
        require((home / "ready").is_file(), "UNSUPPORTED: runtime hooks unavailable")
        report = evaluate(self.slot, auth, usage, catalog, proof, time.time())
        self.identity = binding
        self.report = {**report, "binding": binding, "service": "standalone", "mode": self.mode}
        return str(binary)

    def preflight(self):
        try:
            with tempfile.TemporaryDirectory(prefix="gf-runtime-") as root:
                home = Path(root).resolve()
                self._inspect(home, self._environment(home, home), home)
            return self.report
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            raise RoutingPolicyError("RUNTIME_EVIDENCE_UNAVAILABLE") from None

    def invoke(self, *, prompt, cwd, model, effort, read_only=False, timeout_seconds=600):
        require(self.identity and model == self.slot["model"] and effort == self.slot["effort"]
                and read_only == (self.mode == "review"), "RUNTIME_NOT_BOUND")
        with tempfile.TemporaryDirectory(prefix="gf-call-") as root:
            home = Path(root).resolve()
            work = home if self.mode == "probe" else Path(cwd).resolve(strict=True)
            if work != home:
                require(not self.directory.is_relative_to(work) and not work.is_relative_to(self.directory),
                        "UNSAFE_RUNTIME_PATH")
                require(not any((work / f).exists() for f in (".opencode", "opencode.json", "opencode.jsonc")),
                        "PROJECT_CONFIG_FORBIDDEN")
            env = self._environment(home, work)
            binary = self._inspect(home, env, work)
            def guarded(args, *, timeout_seconds, **kwargs):
                current, proof, _ = self._binding()
                require(str(current) == binary and time.time() < proof["expires_at"], "RUNTIME_DRIFT")
                raw = self._run(args, home, env, work, timeout_seconds)
                if args[1] == "run":
                    require((home / "primary").is_file(), "PRIMARY_HOOK_UNVERIFIED")
                return raw
            result = OpenCodeCliAdapter(binary=binary, runner=guarded).invoke(
                prompt=prompt, cwd=str(work), model=model, effort=effort, timeout_seconds=timeout_seconds)
            self._inspect(home, env, work)
            return result
