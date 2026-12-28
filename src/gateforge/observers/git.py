"""Only observe explicitly selected local repositories. Never run project tests."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
import subprocess
from threading import Timer

from gateforge.adapters.local_git import check_local_git, local_git_env
from gateforge.contracts.local import digest, require, verify_paths


def workspace(repo, state=None):
    require(repo and repo.is_absolute() and repo.resolve(strict=True) == repo and repo.is_dir(),
            "Use the canonical absolute working directory")
    git = repo / ".git"
    require(not git.is_symlink() and (git.is_dir() or git.is_file()), "Unknown worktree")
    def pointer(file):
        require(file.is_file() and not file.is_symlink() and file.stat().st_size <= 4096,
                "Unsupported Git pointer")
        return file.read_text().removesuffix("\n")

    control = git
    if git.is_file():
        target = pointer(git)
        require(target.startswith("gitdir: "), "Malformed Git pointer")
        control = (repo / target[8:]).resolve(strict=True)
    common = control
    if (control/"commondir").exists():
        common = (control / pointer(control/"commondir")).resolve(strict=True)
    require(control.is_dir() and common.is_dir(), "Unknown Git directory")
    if state:
        require(not any(state.resolve().is_relative_to(p) for p in (repo, control, common)),
                "Keep state outside project and Git directories")
    return digest([(str(p), p.stat().st_dev, p.stat().st_ino) for p in (repo, git, control, common)])


def _patch_paths(patch, git):
    # Narrow, unambiguous text subset. Reject quoted paths, mode-only, renames,
    # symlinks and binary patches instead of silently omitting either endpoint.
    headers = []
    differences = []
    in_hunk = False
    for line in patch.decode().removesuffix("\n").split("\n"):
        if line.startswith("diff --git "):
            match = re.fullmatch(r"diff --git a/([a-zA-Z0-9_./-]+) b/\1", line)
            require(match, "Unsupported patch header")
            headers.append(match[1])
            differences.append(([], []))
            in_hunk = False
        elif line.startswith("@@ "):
            require(headers, "Hunk missing header")
            in_hunk = True
        elif in_hunk:
            require(headers and line.startswith((" ", "-", "+", "\\ No newline")), "Unsupported hunk")
            for side, marker in zip(differences[-1], ("-", "+")):
                if line.startswith((marker, " ")):
                    side.append(line[1:])
        elif line.startswith(("--- ", "+++ ")):
            require(headers and line[4:] in ("/dev/null", ("a/" if line[0] == "-" else "b/") + headers[-1]),
                    "Ambiguous patch paths")
        else:
            require(re.fullmatch(r"index [0-9a-f]+\.\.[0-9a-f]+( 100(644|755))?", line)
                    or re.fullmatch(r"(new file|deleted file) mode 100(644|755)", line),
                    "Unsupported patch record")
    require(headers and b"\x00" not in patch, "Empty or binary patch")
    require(all(before != after for before, after in differences), "Patch contains unchanged files")
    stats = git("apply", "--cached", "--check", "--numstat", "-z", "-", data=patch)
    observed = []
    for row in stats.decode().split("\0")[:-1]:
        parts = row.split("\t")
        require(len(parts) == 3 and all(n.isdecimal() for n in parts[:2])
                and int(parts[0]) + int(parts[1]) > 0, "Invalid patch statistics")
        observed.append(parts[2])
    require(observed == headers, "Patch coverage mismatch")
    return sorted(headers)


def observe(repo: Path, identity, scope, patch=None):
    require(workspace(repo) == identity, "Wrong workspace")
    env = dict(local_git_env(), GIT_OPTIONAL_LOCKS="0", GIT_NO_REPLACE_OBJECTS="1",
               GIT_ALLOW_PROTOCOL="", LC_ALL="C")
    require(all(os.path.isabs(p) for p in env.get("PATH", "").split(os.pathsep)), "Unsafe executable path")

    def git(*args, data=b""):
        command = ["git", "--no-pager", "-C", str(repo), *args]
        with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, env=env) as child:
            deadline = Timer(30, child.kill)
            deadline.start()
            try:
                if data:
                    child.stdin.write(data)
                child.stdin.close()
                output = child.stdout.read(8_388_609)
                if len(output) > 8_388_608:
                    child.kill()
                    raise ValueError("Git output limit exceeded")
                require(child.wait() == 0, "Git could not verify material")
                return output
            finally:
                deadline.cancel()

    check_local_git(repo, observer=git)

    def line(*args):
        return git(*args).decode().removesuffix("\n")

    keys = git("config", "--name-only", "--list", "--null").lower().split(b"\0")
    require(not any(k.startswith((b"extensions.partialclone", b"core.worktree", b"core.sparsecheckout",
                                  b"core.ignorestat", b"core.splitindex", b"core.untrackedcache"))
                    or k.endswith(b".promisor") for k in keys), "Unsupported repository configuration")
    require(line("rev-parse", "--show-toplevel") == str(repo)
            and line("rev-parse", "--is-shallow-repository") == "false", "Incomplete repository")
    common = Path(line("rev-parse", "--path-format=absolute", "--git-common-dir"))
    require(not any((common / f).exists() for f in ("info/grafts", "objects/info/alternates")),
            "Non-local or rewritten history")

    def snapshot():
        require(line("symbolic-ref", "HEAD") == "refs/heads/" + scope["branch"], "Wrong branch")
        require(not git("status", "--porcelain=v1", "--untracked-files=all", "--ignored", "--ignore-submodules=all", "-z"),
                "Uncommitted residue")
        require(all(row.startswith(b"H ") for row in git("ls-files", "-v", "-z").split(b"\0")[:-1]),
                "Hidden index entries")
        require(b"160000 " not in git("ls-files", "--stage", "-z"), "Submodules are unsupported")
        return line("rev-parse", "--verify", "HEAD")

    base = scope["base"]
    require(line("rev-parse", "--verify", base + "^{commit}") == base, "Unknown baseline")
    head = snapshot()
    if patch is not None:
        require(head == base, "Patch requires a clean baseline")
        changed = _patch_paths(patch, git)
        verify_paths(scope, changed, changed)
        facts = dict(base=base, paths=changed, material=hashlib.sha256(patch).hexdigest())
    else:
        def changes(before, after):
            raw = git("diff-tree", "-r", "--no-commit-id", "--name-only", "--no-renames",
                      "--ignore-submodules=none", "-z", before, after, "--")
            return sorted(raw.decode().split("\0")[:-1])

        history, chain = set(), []
        parent = base
        for row in line("rev-list", "--parents", "--reverse", "--max-count=257", base+".."+head).splitlines():
            parts = row.split()
            require(len(chain) < 256 and parts[1:] == [parent], "Nonlinear or excessive history")
            history.update(changes(parent, parts[0]))
            parent = parts[0]
            chain.append(parent)
        require(chain and parent == head, "Candidate does not descend from baseline")
        changed = changes(base, head)
        verify_paths(scope, changed, sorted(history))
        facts = dict(base=base, head=head, tree=line("rev-parse", head+"^{tree}"), chain=chain,
                     paths=sorted(history), final_paths=changed)
        facts["material"] = digest(facts)
    require(snapshot() == head and workspace(repo) == identity, "Workspace changed during observation")
    return facts
