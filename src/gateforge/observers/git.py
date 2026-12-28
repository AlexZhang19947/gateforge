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
    """Accept exact text hunks only. Git checks applicability without applying."""
    require(b"\0" not in patch and patch.endswith(b"\n"), "Expected a text patch")
    stats = git("apply", "--cached", "--check", "--numstat", "-z", "-", data=patch)
    observed = []
    for row in stats.decode().split("\0")[:-1]:
        parts = row.split("\t")
        require(len(parts) == 3 and all(n.isdecimal() for n in parts[:2])
                and int(parts[0]) + int(parts[1]) > 0, "Invalid patch statistics")
        observed.append(parts[2])
    require(0 < len(observed) <= 256, "Empty or excessive patch")
    blocks = patch.decode().removesuffix("\n").split("\ndiff --git ")
    require(len(blocks) == len(observed) and blocks[0].startswith("diff --git "), "Patch coverage mismatch")
    blocks[0] = blocks[0].removeprefix("diff --git ")
    for name, block in zip(observed, blocks):
        lines = iter(block.split("\n"))
        require(re.fullmatch(r"[a-zA-Z0-9_./-]+", name) and next(lines) == f"a/{name} b/{name}",
                "Unsupported patch header")
        line = next(lines, "")
        if re.fullmatch(r"(new file|deleted file) mode 100(644|755)", line):
            line = next(lines, "")
        if re.fullmatch(r"index [0-9a-f]+\.\.[0-9a-f]+( 100(644|755))?", line):
            line = next(lines, "")
        require(line in ("--- /dev/null", "--- a/" + name)
                and next(lines, "") in ("+++ /dev/null", "+++ b/" + name), "Ambiguous patch paths")
        tree_entry = git("ls-tree", "-z", "HEAD", "--", name)
        if line == "--- /dev/null":
            require(not tree_entry, "Patch addition already exists")
            base = ""
        else:
            require(tree_entry.startswith((b"100644 blob ", b"100755 blob ")), "Expected a regular baseline file")
            base = git("cat-file", "blob", "HEAD:" + name).decode()
        old = base.split("\n")
        old = [s + "\n" for s in old[:-1]] + ([old[-1]] if old[-1] else [])
        output, cursor = [], 0
        line = next(lines, None)
        while line is not None:
            header = re.fullmatch(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@.*", line)
            require(header, "Unexpected patch trailer")
            removed, added = int(header[2] or 1), int(header[4] or 1)
            start = int(header[1]) - int(removed > 0)
            require(cursor <= start <= len(old), "Unexpected hunk offset")
            output.extend(old[cursor:start])
            require(int(header[3]) - int(added > 0) == len(output), "Unexpected output offset")
            before, after = [], []
            line = next(lines, None)
            while len(before) < removed or len(after) < added:
                require(line and line[0] in " +-", "Truncated hunk")
                marker, text = line[0], line[1:]
                line = next(lines, None)
                if line == "\\ No newline at end of file":
                    line = next(lines, None)
                else:
                    text += "\n"
                if marker != "+":
                    before.append(text)
                if marker != "-":
                    after.append(text)
            cursor = start + removed
            require(len(before) == removed and len(after) == added and old[start:cursor] == before,
                    "Hunk differs from baseline")
            output.extend(after)
        require("".join(output + old[cursor:]) != base, "Unchanged file")
    return sorted(observed)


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
