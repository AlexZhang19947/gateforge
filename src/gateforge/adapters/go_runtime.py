"""Dedicated OpenCode 2.x service, metadata-only preflight and bound invocation."""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
from dataclasses import replace
import hashlib
import json
import os
import re
import secrets
import shutil
import tempfile
import time
from pathlib import Path

from gateforge.adapters.isolation import IsolationError, clean_env, sandbox
from gateforge.adapters.opencode_cli import GO_TITLE, OpenCodeCliAdapter
from gateforge.adapters.process_utils import run_in_process_group
from gateforge.core.metering import HOOK_DENIALS
from gateforge.core.native_snapshot import require_quiescent_native
from gateforge.core.model_invocation import active_dispatch, digest
from gateforge.routing.quota import check_capacity
from gateforge.routing.config import load_models_config, load_project_profile
from gateforge.routing.policy import RoutingPolicyError, build_frozen_routing_snapshot


def require(condition, error):
    if not condition:
        raise RoutingPolicyError(error)


def reference(identifier):
    require(isinstance(identifier, str) and bool(identifier.strip()), "IDENTITY_UNKNOWN")
    return hashlib.sha256(identifier.encode()).hexdigest()


def zero_budget(current, now):
    """2.6.7 returns the active member's budgets. A rule is not a settlement receipt."""
    rows = current.get("budgets")
    require(isinstance(rows, list), "ZERO_BUDGET_UNVERIFIED")
    seen = set()
    eligible = []
    for row in rows:
        require(isinstance(row, dict), "ZERO_BUDGET_UNVERIFIED")
        key = row.get("id")
        require(isinstance(key, str) and key.strip() and key not in seen, "ZERO_BUDGET_UNVERIFIED")
        seen.add(key)
        if (row.get("coverage") == "all" and row.get("per") == "set"
                and row.get("scope") == "each" and row.get("shared") is False
                and type(row.get("limit")) in (float, int) and row["limit"] == 0
                and row.get("models") == [] and row.get("vendors") == []
                and row.get("picked") is False and "inputPriceAtLeast" not in row
                and type(row.get("resetsAt")) is int and row["resetsAt"] > now * 1000):
            eligible.append(reference(key))
    require(eligible, "ZERO_BUDGET_UNVERIFIED")
    return sorted(eligible)[0]


def _access(slot, auth, usage, attestation, now):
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
    require(isinstance(go, dict) and go.get("active") is True, "GO_UNAVAILABLE")
    windows = {}
    for name in ("rolling", "weekly", "monthly"):
        window = go.get(name) or {}
        used = window.get("percent")
        require(type(used) in (int, float) and 0 <= used <= 100 and window.get("limited") is False
                and 100 - used >= policy["min_remaining_pct"], "QUOTA_BLOCKED_" + name.upper())
        windows[name] = used
    start, end = attestation.get("checked_at"), attestation.get("expires_at")
    require(type(start) is int and type(end) is int and start <= now < end <= start + 86400
            and attestation.get("account_ref") == account and attestation.get("workspace_ref") == workspace
            and attestation.get("allow_paid_fallback") is False and attestation.get("auto_purchase") is False
            and attestation.get("use_balance") is False, "BILLING_UNVERIFIED")
    for settings in (current, go):
        for key in ("useBalance", "allowPaidFallback", "autoPurchase"):
            require(key in settings, "BILLING_UNVERIFIED")
            require(settings[key] is False, "PAID_FALLBACK_ENABLED")
    budget = zero_budget(current, now)
    reset = next(b["resetsAt"] for b in current["budgets"] if reference(b["id"]) == budget)
    return {"account_ref": account, "workspace_ref": workspace, "used_pct": windows,
            "zero_budget_ref": budget, "budget_reset_ms": reset,
            "billing_source": "provider_controls_and_attestation", "settlement": "UNKNOWN",
            "checked_at": start, "expires_at": end}


def evaluate(slot, auth, usage, catalog, attestation, now):
    report = _access(slot, auth, usage, attestation, now)
    matches = [m for m in catalog["data"] if m.get("providerID") == "opencode-go"
               and m.get("id") == slot["model_id"]]
    require(len(matches) == 1, "GO_MODEL_UNAVAILABLE")
    variants = matches[0].get("variants", {})
    if isinstance(variants, list):
        ids = [v["id"] for v in variants]
        require(len(ids) == len(set(ids)), "VARIANT_AMBIGUOUS")
        variants = dict(zip(ids, variants))
    require(isinstance(variants, dict) and isinstance(variants.get(slot["effort"]), dict)
            and variants[slot["effort"]].get("disabled", False) is False, "VARIANT_UNAVAILABLE")
    return report


def _private(path):
    st = path.lstat()
    require(path.is_file() and not path.is_symlink() and st.st_uid == os.getuid()
            and st.st_nlink == 1 and not (st.st_mode & 0o077), "PRIVATE_RUNTIME_FILE_REQUIRED")
    return (st.st_dev, st.st_ino)


# No shell, subagent, external directory, web, MCP or mutable project policy.
_PLUGIN = """
import {writeFileSync,readFileSync} from 'node:fs'
import {createHash} from 'node:crypto'
import {execFileSync} from 'node:child_process'
const sha = text => createHash('sha256').update(text).digest('hex')
export default {
  id: 'gateforge-constraints',
  async setup(ctx) {
    const dispatch = !!process.env.GF_PRIMARY && !process.env.GF_CATALOG
    const deny = (code = 'HOOK_DENIED') => {
      // Only this dispatch can write its private, first-failure marker.
      if (dispatch) {
        try {
          writeFileSync(process.env.GF_PRIMARY + '.denied', code, {mode: 0o600, flag: 'wx'})
        } catch {}
      }
      process.exit(76)
    }
    const probe = process.env.GF_MODE === 'probe'
    let count = 0, requests = 0, transfers = 0, approved = false, session, message
    const operation = process.env.GF_OPERATION
    const observed = new Set()
    const mark = (path, action, step) => {
      if (!/^[a-f0-9]{64}$/.test(operation) || !/^ses_[A-Za-z0-9_-]+$/.test(session)
          || typeof message !== 'string' || !message.trim()) deny()
      const body = JSON.stringify([operation, session, step, message, action])
      writeFileSync(path, body, {mode: 0o600, flag: 'wx'})
    }
    const limit = probe ? 1 : Number(process.env.GF_REQUEST_LIMIT)
    await ctx.session.hook('retry', () => deny('RETRY_DENIED'))
    await ctx.session.hook('title', e => { e.result = 'GateForge' })
    await ctx.session.hook('compaction', () => deny('AUXILIARY_REQUEST_DENIED'))
    await ctx.session.hook('generate', () => deny('AUXILIARY_REQUEST_DENIED'))
    const check = async () => {
        const env = process.env
        const integrations = (await ctx.integration.list()).data
        const connections = integrations.filter(i => i.id === 'opencode').flatMap(i => i.connections)
        // Usage is a server API, absent from the 2.6 plugin SDK. Ask the same
        // approved executable under the inherited sandbox and isolated DB.
        const current = JSON.parse(execFileSync(process.execPath,
          ['api','experimental.usage.limits','--standalone','--log-level','none'], {
            timeout: 12000, maxBuffer: 65536, stdio: ['ignore','pipe','ignore'],
            env: {...env, GF_CATALOG: '', GF_PRIMARY: '', GF_HTTP: '', GF_OPERATION: '',
                  GF_SESSIONS: '', GF_SESSIONS_HASH: ''}
          })).data
        if (connections.length !== 1 || connections[0].type !== 'credential' ||
            connections[0].method !== 'oauth' ||
            sha(connections[0].credentialID || connections[0].id) !== env.GF_ACCOUNT) deny('ACCOUNT_MISMATCH')
        if (sha(current.workspace.id) !== env.GF_WORKSPACE) deny('WORKSPACE_MISMATCH')
        if (current.go?.active !== true) deny('GO_UNAVAILABLE')
        const budgets = current.budgets
        if (!Array.isArray(budgets) || new Set(budgets.map(b => b.id)).size !== budgets.length ||
            !budgets.every(b => typeof b.id === 'string' && b.id.trim()) ||
            !budgets.some(b => b.coverage === 'all' && b.per === 'set' && b.scope === 'each' &&
              b.shared === false && b.limit === 0 && b.picked === false && !('inputPriceAtLeast' in b) &&
              Array.isArray(b.models) && b.models.length === 0 && Array.isArray(b.vendors) && !b.vendors.length &&
              Number.isSafeInteger(b.resetsAt) && b.resetsAt > Date.now() && b.resetsAt === Number(env.GF_RESET) &&
              sha(b.id) === env.GF_BUDGET)) deny('ZERO_BUDGET_UNVERIFIED')
        for (const settings of [current,current.go]) {
          for (const key of ['useBalance','allowPaidFallback','autoPurchase'])
            if (settings[key] !== false) deny('BILLING_UNVERIFIED')
        }
        for (const key of ['rolling','weekly','monthly']) {
          const w = current.go[key]
          if (w.limited !== false || !Number.isFinite(w.percent) || w.percent < 0 ||
              100 - w.percent < Number(env.GF_MIN_REMAINING)) deny('QUOTA_BLOCKED_' + key.toUpperCase())
        }
        if (!(Date.now() < Number(env.GF_EXPIRY) * 1000) ||
            sha(readFileSync(env.GF_PROOF)) !== env.GF_PROOF_HASH) deny('BILLING_UNVERIFIED')
    }
    const primary = e => e.kind === 'primary' && e.model.providerID === 'opencode-go' &&
        e.model.id === process.env.GF_MODEL && e.model.variant === process.env.GF_VARIANT
    await ctx.session.hook('model.request', async e => {
      try {
        const env = process.env
        if (e.kind === 'title') deny('TITLE_REQUEST_DENIED')
        if (e.kind !== 'primary') deny('AUXILIARY_REQUEST_DENIED')
        if (!dispatch || !primary(e) || !session || session !== e.sessionID ||
            !Number.isSafeInteger(limit) || limit < 1 || ++requests > limit ||
            requests !== count || transfers !== requests - 1) deny('PRIMARY_REQUEST_DENIED')
        if (observed.has(e.messageID)) deny('PRIMARY_REQUEST_DENIED')
        observed.add(e.messageID)
        const prior = readFileSync(env.GF_SESSIONS)
        if (sha(prior) !== env.GF_SESSIONS_HASH || JSON.parse(prior).includes(sha(session)))
          deny('PRIMARY_REQUEST_DENIED')
        await check()
        const marker = requests === 1 ? env.GF_PRIMARY : env.GF_PRIMARY + '.' + requests
        message = e.messageID
        mark(marker, 'primary', requests)
        approved = true
      } catch { deny() }
    })
    await ctx.session.hook('http.request', async e => {
      try {
        if (!dispatch || !approved || !primary(e) || session !== e.sessionID ||
            message !== e.messageID) deny('HTTP_REQUEST_DENIED')
        approved = false
        await check()
        if (++transfers !== requests) deny('HTTP_REQUEST_DENIED')
        const marker = transfers === 1 ? process.env.GF_HTTP : process.env.GF_HTTP + '.' + transfers
        mark(marker, 'http', transfers)
      } catch { deny() }
    })
    await ctx.session.hook('context', e => {
      if (!dispatch || !e.sessionID || (session && session !== e.sessionID)) deny('CONTEXT_DENIED')
      if (++count > limit || count !== transfers + 1) deny('CONTEXT_DENIED')
      if (probe) {
        e.system.length = 0
        e.options.maxTokens = 128
      }
      const tools = probe ? [] : ['read','glob','grep']
      if (process.env.GF_MODE === 'implement') tools.push('write','edit','apply_patch')
      for (const k of Object.keys(e.tools)) if (!tools.includes(k)) delete e.tools[k]
      if (probe && (Object.keys(e.tools).length || e.system.length || e.options.maxTokens !== 128)) deny('CONTEXT_DENIED')
      if (probe) {
        try {
          writeFileSync(process.env.GF_PRIMARY + '.context', 'context', {mode: 0o600, flag: 'wx'})
        } catch { deny() }
      }
      approved = false
      session = e.sessionID
    })
    if (process.env.GF_CATALOG) {
      try {
        await check()
        const models = (await ctx.model.list()).data
          .filter(m => m.providerID === 'opencode-go' && m.id === process.env.GF_MODEL)
          .map(({providerID,id,variants}) => ({providerID,id,variants}))
        writeFileSync(process.env.GF_CATALOG, JSON.stringify({data: models}), {mode: 0o600, flag: 'wx'})
      } catch { deny() }
    }
  }
}
"""


def require_host_custody():
    """This distribution has no independently managed host identity or launch service.

    A fresh directory, a billing file and the offline ledger are not host evidence.
    There is intentionally no runtime option, callback or environment override.
    """
    raise RoutingPolicyError("GO_HOST_CUSTODY_UNAVAILABLE")


def _native_inventory(path):
    """Read only session ownership and message counts, never message bodies."""
    from gateforge.core.snapshot import snapshot
    from gateforge.core.native_snapshot import NATIVE_TABLES
    with snapshot(path, NATIVE_TABLES, private=True) as db:
        sessions = {}
        for (sid,) in db.execute("SELECT id FROM session_v2"):
            require(isinstance(sid, str) and sid and sid not in sessions, "RUNTIME_DRIFT")
            sessions[sid] = {}
        for sid, kind, count in db.execute(
                "SELECT session_id,type,count(type) FROM session_message GROUP BY session_id,type"):
            require(sid in sessions and kind and count > 0, "RUNTIME_DRIFT")
            sessions[sid][kind] = count
        return sessions


def require_route_custody(run, role):
    slot = (run.get("routing_snapshot") or {}).get("frozen_slots", {}).get(role) or {}
    if (slot.get("subscription_policy") is not None or slot.get("provider_id") == "opencode-go"
            or str(slot.get("model", "")).startswith("opencode-go/")):
        require_host_custody()


@contextmanager
def native_reservation(root, workspace, runtime):
    """Local exclusion only. Host custody and durable dispatch claims remain mandatory."""
    if os.name != "posix":
        raise IsolationError("UNSUPPORTED: native reservations require POSIX")
    import fcntl
    import stat
    import sys
    root = root.absolute()
    if sys.platform == "darwin" and root.parts[1:2] in (("tmp",), ("var",)):
        root = Path("/private", *root.parts[1:])
    require(root.resolve() == root, "UNSAFE_RESERVATION_DIRECTORY")
    directory = root / "native-locks"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    require(directory.resolve() == directory.absolute() and directory.stat().st_uid == os.getuid()
            and not directory.stat().st_mode & 0o077, "UNSAFE_RESERVATION_DIRECTORY")
    with ExitStack() as stack:
        for kind, value in (("workspace", workspace), ("runtime", runtime)):
            path = directory / (digest([kind, value]) + ".lock")
            fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
            stack.callback(os.close, fd)
            info = os.fstat(fd)
            require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == os.getuid()
                    and not info.st_mode & 0o077, "INVALID_RESERVATION")
            deadline = time.monotonic() + 2
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise RoutingPolicyError("GO_CONCURRENCY_LIMIT") from None
                    time.sleep(0.02)
            require(os.path.samestat(info, path.lstat()), "RESERVATION_CHANGED")
        yield


class GoRuntime:
    engine_name = "opencode_cli"

    def __init__(self, slot, config_root, project, role, *, probe=False, state_root=None):
        require(slot.get("subscription_policy"), "GO_BINDING_REQUIRED")
        self.state_root = Path(state_root) if state_root is not None else None
        self.slot, self.root, self.project, self.role = slot, Path(config_root).resolve(), project, role
        self.mode = "probe" if probe else ("review" if role == "slot:auditor" else "implement")
        self.directory = self.root / "go" / slot["subscription_policy"]["runtime_id"]
        self.db = self.directory / "opencode.db"
        self.approval = self.directory / "billing.json"
        self._launch_context = None
        self.identity = None
        self.report = {}

    def _guard(self):
        require(self.state_root is not None, "GO_STATE_ROOT_REQUIRED")
        owner = active_dispatch()
        if owner:
            require(owner.store.db_path.resolve() == (self.state_root / "state.db").resolve(),
                    "GO_DISPATCH_NOT_BOUND")
            state, data = owner.read()
            inputs = data["input"]
            require(state == "DISPATCHED" and self.identity and
                    self.identity == inputs.get("runtime_binding", inputs.get("binding")), "GO_DISPATCH_NOT_BOUND")
        check_capacity(self.state_root, self.slot["subscription_policy"], owner=owner)
        require_host_custody()

    def _policy(self):
        current = build_frozen_routing_snapshot(
            models_cfg=load_models_config(self.root), profile=load_project_profile(self.project, config_root=self.root),
            track="standard")["frozen_slots"].get(self.role)
        require(current == self.slot, "ROUTING_CHANGED")

    def _binding(self):
        self._guard()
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
        raw = self.approval.read_bytes()
        from gateforge.core.metering import unique_fields
        proof = json.loads(raw, object_pairs_hook=unique_fields)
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
                           str(binary), binary_id, proof, _PLUGIN, "standalone", GO_TITLE])
        require(self.identity in (None, identity), "RUNTIME_DRIFT")
        return binary, proof, identity, hashlib.sha256(raw).hexdigest()

    def _verify_native(self, args, stdout):
        # A selected login before/after execution is not evidence of which credential produced the response.
        allowed = {"probe": set(), "review": {"read", "glob", "grep"},
                   "implement": {"read", "glob", "grep", "write", "edit", "apply_patch"}}[self.mode]
        if args[1] == "run":
            for line in stdout.splitlines():
                if line.strip():
                    event = json.loads(line)
                    if event["type"] == "tool_use":
                        require(event["part"]["tool"] in allowed, "UNAUTHORIZED_STREAM_TOOL")
            return
        require("session.message.list" in args, "UNSUPPORTED_LOOKUP")
        for row in json.loads(stdout)["data"]:
            require(reference(row.get("credentialID")) == self.report["account_ref"], "NATIVE_ACCOUNT_MISMATCH")
            for part in row["content"]:
                require(part["type"] in ("reasoning", "text", "tool"), "UNKNOWN_NATIVE_CONTENT")
                if part["type"] == "tool":
                    require(part["name"] in allowed, "UNAUTHORIZED_NATIVE_TOOL")

    def _environment(self, home, work):
        self._guard()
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
        if self.mode != "probe":
            _, proof, _, _ = self._binding()
            limit = proof.get("max_model_requests")
            require(type(limit) is int and 1 <= limit <= 128, "REQUEST_LIMIT_REQUIRED")
            env["GF_REQUEST_LIMIT"] = str(limit)
        env.update(OPENCODE_DB=str(self.db), OPENCODE_CONFIG_DIR=str(home / "config"),
                   OPENCODE_CONFIG_CONTENT=json.dumps(config), OPENCODE_DISABLE_AUTOUPDATE="true",
                   OPENCODE_DISABLE_PROJECT_CONFIG="true", OPENCODE_DISABLE_CLAUDE_CODE="true",
                   OPENCODE_DISABLE_FILEWATCHER="true", OPENCODE_DISABLE_FREE_MODELS="true",
                   GF_MODE=self.mode, GF_MODEL=self.slot["model_id"],
                   GF_VARIANT=self.slot["effort"])
        self._launch_context = (home, work, env.copy())
        return env

    def _run(self, args, home, env, cwd, timeout):
        # The physical boundary rechecks the admission and accepts only the
        # operations built by this runtime, even if reached without _checked.
        require(self._launch_context is not None, "NATIVE_CONTEXT_REQUIRED")
        expected_home, expected_work, base = self._launch_context
        require((home, cwd) == (expected_home, expected_work)
                and (home / "guard" / "index.js").read_text() == _PLUGIN, "NATIVE_CONTEXT_REQUIRED")
        executable, proof, _, proof_hash = self._binding()
        require(args[0] == str(executable), "UNAPPROVED_EXECUTABLE")
        dynamic = {"GF_OPERATION", "GF_SESSIONS", "GF_SESSIONS_HASH", "GF_BUDGET", "GF_RESET", "GF_EXPIRY",
                   "GF_PROOF", "GF_PROOF_HASH", "GF_ACCOUNT", "GF_WORKSPACE",
                   "GF_MIN_REMAINING", "GF_PRIMARY", "GF_HTTP", "GF_CATALOG"}
        require({k: v for k, v in env.items() if k not in dynamic} == base, "NATIVE_CONTEXT_REQUIRED")
        metadata = (["auth", "list", "--format", "json"], ["api", "experimental.usage.limits"], ["models"])
        tail = ["--standalone", "--log-level", "none"]
        prompt = None
        if args[1] == "run":
            require(env.get("GF_BUDGET") == self.report.get("zero_budget_ref") and env.get("GF_BUDGET")
                    and env.get("GF_RESET") == str(self.report["budget_reset_ms"]),
                    "ZERO_BUDGET_UNVERIFIED")
            require(active_dispatch() is not None and self.identity and env.get("GF_PRIMARY")
                    and env.get("GF_HTTP") and not env.get("GF_CATALOG"), "GO_DISPATCH_NOT_BOUND")
            owner = active_dispatch()
            nonce = Path(env["GF_PRIMARY"]).name.removeprefix("primary-")
            require(re.fullmatch("[a-f0-9]{32}", nonce)
                    and env["GF_PRIMARY"] == str(home / ("primary-" + nonce))
                    and env["GF_HTTP"] == str(home / ("http-" + nonce))
                    and env.get("GF_SESSIONS") == str(home / ("sessions-" + nonce))
                    and env.get("GF_OPERATION") == digest([owner.request_id, owner.attempt_id, self.identity, nonce]),
                    "GO_DISPATCH_NOT_BOUND")
            require(env.get("GF_PROOF_HASH") == proof_hash and time.time() < proof["expires_at"],
                    "RUNTIME_DRIFT")
            expected = OpenCodeCliAdapter(binary=args[0]).build_command(
                prompt=args[-1], model=self.slot["model"], effort=self.slot["effort"])
            require(args == expected and (self.mode != "probe" or args[-1] == "Reply with OK only."),
                    "INVALID_INVOCATION")
            args, prompt = args[:-2], args[-1]
        else:
            require(not env.get("GF_PRIMARY") and not env.get("GF_HTTP"), "METADATA_SCOPE_CONFLICT")
            lookup = (len(args) == 12 and args[1:7] == ["api", *tail, "session.message.list", "--param"]
                      and re.fullmatch(r"sessionID=ses_[\w-]+", args[7])
                      and args[8:] == ["--param", "type=assistant", "--param", "order=asc"])
            require((args[-3:] == tail and args[1:-3] in metadata)
                    or (lookup and active_dispatch() is not None), "INVALID_INVOCATION")
        require_quiescent_native(self.db)
        mode = self.mode if args[1] == "run" else "metadata"
        cmd = sandbox(args, home=home, work=cwd, mode=mode, db=self.db)
        self._guard()
        return run_in_process_group(cmd, cwd=str(cwd), env=env, timeout_seconds=timeout, input_text=prompt)

    def _checked(self, args, home, env, work, timeout):
        # Only the invocation process may authorize inference. Metadata, including
        # the post-run assistant lookup, cannot create evidence for this dispatch.
        nonce = secrets.token_hex(16)
        primary, http = home / ("primary-" + nonce), home / ("http-" + nonce)
        if args[1] == "run":
            # An earlier option terminator or a second title can defeat pre-naming.
            model = f"opencode-go/{self.slot['model_id']}#{self.slot['effort']}"
            require(args[1:-1] == ["run", "--standalone", "--format", "json", "--model", model,
                                   "--title", GO_TITLE, "--"], "FIXED_TITLE_REQUIRED")
            owner = active_dispatch()
            require(owner is not None, "GO_DISPATCH_NOT_BOUND")
            self._guard()
            operation = digest([owner.request_id, owner.attempt_id, self.identity, nonce])
            sessions = home / ("sessions-" + nonce)
            prior = json.dumps(sorted(reference(sid) for sid in _native_inventory(self.db))).encode()
            sessions.touch(mode=0o600, exist_ok=False)
            sessions.write_bytes(prior)
            env = {**env, "GF_PRIMARY": str(primary), "GF_HTTP": str(http), "GF_OPERATION": operation,
                   "GF_SESSIONS": str(sessions), "GF_SESSIONS_HASH": hashlib.sha256(prior).hexdigest()}
        else:
            require(not env.get("GF_PRIMARY") and not env.get("GF_HTTP"), "METADATA_SCOPE_CONFLICT")
        self._guard()
        require_quiescent_native(self.db)
        result = self._run(args, home, env, work, timeout)
        if args[1] == "run":
            # The primary stream can arrive before process, native and quota checks.
            from gateforge.adapters.base import EngineInvocationResult
            from gateforge.adapters.opencode_runtime import observed_events
            from gateforge.core.metering import stream_meter
            from gateforge.core.model_invocation import retain_observation
            retain_observation(EngineInvocationResult(
                1, "", "", self.slot["model"], None, meter=stream_meter(result.stdout),
                observed_events=observed_events(result.stdout)), self.report.get("before_pct", {}))
        cleanup = result.cleanup_receipt or {}
        require(cleanup.get("reaped") is True and cleanup.get("process_group_terminated") is True,
                "PROCESS_GROUP_UNRESOLVED")
        if args[1] == "run":
            denied = primary.with_suffix(".denied")
            if denied.exists() or denied.is_symlink():
                _private(denied)
                with denied.open("rb") as stream:
                    code = stream.read(64).decode("ascii", errors="replace")
                # An auxiliary request can arrive after a measured primary step.
                # A nonzero result keeps only observed counters and skips native lookup.
                self.report = {**self.report, "diagnostic": code if code in HOOK_DENIALS else "HOOK_DENIED"}
                return replace(result, exit_code=1, exit_reason="unknown", stderr="")
            markers = [(primary, "PRIMARY_HOOK_UNVERIFIED")]
            if self.mode == "probe":
                markers.insert(0, (primary.with_suffix(".context"), "CONTEXT_UNVERIFIED"))
            markers.append((http, "HTTP_HOOK_UNVERIFIED"))
            if self.mode != "probe" and result.exit_code == 0:
                steps = observed_events(result.stdout).get("step_start", 0)
                require(1 <= steps <= int(env["GF_REQUEST_LIMIT"]), "PRIMARY_REQUEST_DENIED")
                for number in range(2, steps + 1):
                    markers.extend([(primary.with_suffix(f".{number}"), "PRIMARY_HOOK_UNVERIFIED"),
                                    (http.with_suffix(f".{number}"), "HTTP_HOOK_UNVERIFIED")])
                require(not primary.with_suffix(f".{steps + 1}").exists()
                        and not http.with_suffix(f".{steps + 1}").exists(), "HTTP_REQUEST_DENIED")
            for marker, reason in markers:
                require(marker.is_file(), reason)
                _private(marker)
            if result.exit_code == 0 and not result.timed_out:
                from gateforge.adapters.opencode_runtime import parse_stream
                session, messages, _ = parse_stream(result.stdout)
                require(self.mode != "probe" or len(messages) == 1, "PRIMARY_REQUEST_DENIED")
                for step, mid in enumerate(messages, 1):
                    for path, action, reason in ((primary, "primary", "PRIMARY_HOOK_UNVERIFIED"),
                                                 (http, "http", "HTTP_HOOK_UNVERIFIED")):
                        marker = path if step == 1 else path.with_suffix(f".{step}")
                        expected = json.dumps([operation, session, step, mid, action],
                                              ensure_ascii=False, separators=(",", ":")).encode()
                        require(marker.stat().st_size == len(expected) and marker.read_bytes() == expected, reason)
        return result

    def _inspect(self, home, env, work):
        binary, proof, binding, proof_hash = self._binding()
        def metadata(*args):
            raw = self._checked([str(binary), *args, "--standalone", "--log-level", "none"], home, env, work, 20)
            require(not raw.timed_out and raw.exit_code == 0, "METADATA_UNAVAILABLE")
            from gateforge.core.metering import unique_fields
            return json.loads(raw.stdout, object_pairs_hook=unique_fields)
        auth = metadata("auth", "list", "--format", "json")
        usage = metadata("api", "experimental.usage.limits")
        access = _access(self.slot, auth, usage, proof, time.time())
        budget = access["zero_budget_ref"]
        reset = access["budget_reset_ms"]
        require(self.report.get("zero_budget_ref", budget) == budget
                and self.report.get("budget_reset_ms", reset) == reset, "ZERO_BUDGET_UNVERIFIED")
        env["GF_BUDGET"] = budget
        env["GF_RESET"] = str(reset)
        policy = self.slot["subscription_policy"]
        env.update(GF_EXPIRY=str(proof["expires_at"]), GF_PROOF=str(self.approval), GF_PROOF_HASH=proof_hash,
                   GF_ACCOUNT=policy["account_ref"], GF_WORKSPACE=policy["workspace_ref"],
                   GF_MIN_REMAINING=str(policy["min_remaining_pct"]))
        # A cold api model.list can return before plugins have registered. The
        # models command waits for activation. Verify its output and the plugin
        # catalog from this exact process, including the requested variant.
        path = home / ("catalog-" + secrets.token_hex(12))
        raw = self._checked([str(binary), "models", "--standalone", "--log-level", "none"], home,
                        {**env, "GF_CATALOG": str(path)}, work, 25)
        require(not raw.timed_out and raw.exit_code == 0 and path.is_file(), "CATALOG_HOOK_UNAVAILABLE")
        _private(path)
        catalog = json.loads(path.read_bytes())
        report = evaluate(self.slot, auth, usage, catalog, proof, time.time())
        require(raw.stdout.splitlines().count("opencode-go/" + self.slot["model_id"]) == 1,
                "GO_MODEL_UNAVAILABLE")
        self.identity = binding
        self.report = {**report, "binding": binding, "service": "standalone", "mode": self.mode}
        return str(binary)

    @contextmanager
    def _reservation(self):
        self._guard()
        policy = self.slot["subscription_policy"]
        # A rejected static snapshot must not even create a new lock directory.
        self._binding()
        require_quiescent_native(self.db)
        with native_reservation(self.state_root, policy["workspace_ref"], policy["runtime_id"]):
            self._guard()
            yield

    def preflight(self):
        self._guard()
        try:
            with self._reservation(), tempfile.TemporaryDirectory(prefix="gf-runtime-") as root:
                home = Path(root).resolve()
                self._inspect(home, self._environment(home, home), home)
            return self.report
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            raise RoutingPolicyError("RUNTIME_EVIDENCE_UNAVAILABLE") from None

    def invoke(self, *, prompt, cwd, model, effort, read_only=False, timeout_seconds=600):
        # The earlier preflight reading can never be treated as a post-call reading.
        if "used_pct" in self.report:
            self.report["before_pct"] = self.report.pop("used_pct")
        self._guard()
        require(active_dispatch() is not None, "GO_DISPATCH_NOT_BOUND")
        require(self.identity and model == self.slot["model"] and effort == self.slot["effort"]
                and read_only == (self.mode == "review"), "RUNTIME_NOT_BOUND")
        with self._reservation(), tempfile.TemporaryDirectory(prefix="gf-call-") as root:
            home = Path(root).resolve()
            work = home if self.mode == "probe" else Path(cwd).resolve(strict=True)
            if work != home:
                require(not self.directory.is_relative_to(work) and not work.is_relative_to(self.directory),
                        "UNSAFE_RUNTIME_PATH")
                require(not any((work / f).exists() for f in (".opencode", "opencode.json", "opencode.jsonc")),
                        "PROJECT_CONFIG_FORBIDDEN")
            env = self._environment(home, work)
            binary = self._inspect(home, env, work)
            before = self.report.pop("used_pct")
            self.report["before_pct"] = before
            inventory = _native_inventory(self.db)
            def guarded(args, *, timeout_seconds, **kwargs):
                current, proof, _, proof_hash = self._binding()
                require(str(current) == binary and time.time() < proof["expires_at"]
                        and proof_hash == env["GF_PROOF_HASH"], "RUNTIME_DRIFT")
                raw = self._checked(args, home, env, work, timeout_seconds)
                if not raw.timed_out and raw.exit_code == 0:
                    self._verify_native(args, raw.stdout)
                    if args[1] == "run":
                        from gateforge.adapters.opencode_runtime import parse_stream
                        session, messages, _ = parse_stream(raw.stdout)
                        require(session not in inventory, "RUNTIME_DRIFT")
                        inventory[session] = {"user": 1, "assistant": len(messages)}
                    require(_native_inventory(self.db) == inventory, "RUNTIME_DRIFT")
                return replace(raw, stderr="")
            protocol = OpenCodeCliAdapter(binary=binary).protocol(
                prompt=prompt, model=model, effort=effort, timeout_seconds=timeout_seconds)
            args, limit = next(protocol)
            while True:
                reply = guarded(args, timeout_seconds=limit)
                try:
                    args, limit = protocol.send(reply)
                except StopIteration as done:
                    result = done.value
                    break
            from gateforge.core.model_invocation import retain_observation
            retain_observation(result, before)
            if "diagnostic" in self.report:
                # Stop immediately. The preflight snapshot is not a post-call reading.
                self.report.pop("used_pct", None)
            else:
                self._inspect(home, env, work)
            self.report["before_pct"] = before
            if not result.native_steps:
                # Preserve only the observed counters. No success, output or retry authority.
                return replace(result, exit_code=1, exit_reason="unknown", stdout="", stderr="",
                               session_id=None, actual_model=None, cleanup_receipt=None)
            return result
