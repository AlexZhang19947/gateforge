"""Read a quiescent local SQLite view without recovery, locks on disk, or migrations."""
from __future__ import annotations

import os
import sqlite3
import stat
import sys
import threading
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path


class UnstableSnapshot(ValueError):
    pass


def _stamp(s):
    return (s.st_dev, s.st_ino, s.st_mode, s.st_uid, s.st_nlink,
            s.st_size, s.st_mtime_ns, s.st_ctime_ns)


def ledger_path(path: Path) -> Path:
    """Ordinary live SQLite access without POSIX ownership assumptions on Windows."""
    if os.name == "posix":
        return local_file(path)
    path = path.absolute()
    info = path.lstat()
    if (".." in path.parts or path.resolve(strict=True) != path
            or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or any(getattr(p.lstat(), "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                   for p in (path, *path.parents))):
        raise UnstableSnapshot
    return path


@contextmanager
def portable_business_reader(path: Path):
    """Accept a stable business-only view, without opening a writable WAL index."""
    def stamps():
        files = {}
        for suffix in ("", "-wal", "-shm", "-journal"):
            target = Path(str(path) + suffix)
            try:
                info = target.lstat()
            except FileNotFoundError:
                if not suffix:
                    raise
                continue
            ledger_path(target)
            if suffix in ("-wal", "-journal") and info.st_size:
                raise UnstableSnapshot
            files[suffix] = _stamp(info)
        return files

    path = ledger_path(path)
    before = stamps()
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro&immutable=1", uri=True, timeout=0)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA temp_store=MEMORY")
        db.execute("BEGIN")
        if db.execute("PRAGMA user_version").fetchone()[0] not in (0, 1) or db.execute(
                "SELECT 1 FROM runs WHERE substr(run_id,1,6)='probe_' OR repo_id='synthetic:probe' "
                "OR status='SEALED' LIMIT 1").fetchone():
            raise UnstableSnapshot
        if stamps() != before:
            raise UnstableSnapshot
        yield db
        if stamps() != before:
            raise UnstableSnapshot


def local_file(path: Path, *, private: bool = False) -> Path:
    """Reject remapping via parent links, including components hidden by '..'."""
    if ".." in path.parts:
        raise UnstableSnapshot
    path = path.absolute()
    if sys.platform == "darwin" and path.parts[1:2] in (("tmp",), ("var",)):
        # System-owned aliases on Darwin. Do not canonicalize any user component.
        path = Path("/private", *path.parts[1:])
    if path.resolve(strict=True) != path:
        raise UnstableSnapshot
    parent, info = path.parent.lstat(), path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_mode & (0o077 if private else 0o022)
            or parent.st_mode & 0o022 or not hasattr(os, "getuid")
            or parent.st_uid != os.getuid() or info.st_uid != os.getuid()):
        raise UnstableSnapshot
    return path


def _files(path, private):
    result = {}
    for suffix in ("", "-wal", "-shm", "-journal"):
        target = Path(str(path) + suffix)
        try:
            info = target.lstat()
        except FileNotFoundError:
            if not suffix:
                raise
            continue
        local_file(target, private=private)
        if suffix in ("-wal", "-journal") and info.st_size:
            raise UnstableSnapshot
        result[suffix] = _stamp(info)
    return result


def _exclude_local_handles(files):
    # Closing a second descriptor on POSIX can drop this process's existing
    # SQLite byte-range locks. Refuse before opening even a read descriptor.
    identities = {stamp[:2] for stamp in files.values()}
    for name in os.listdir("/dev/fd"):
        if not name.isdigit():
            continue
        try:
            info = os.fstat(int(name))
        except OSError:
            continue
        if (info.st_dev, info.st_ino) in identities:
            raise UnstableSnapshot


def _pin(stack, path, stamp, offset, length):
    # POSIX SQLite's pending/reserved bytes and WAL index locks. Never create
    # sidecars or attempt SQLite recovery. A snapshot remains observational.
    import fcntl
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    stack.callback(os.close, fd)
    if _stamp(os.fstat(fd)) != stamp:
        raise UnstableSnapshot
    fcntl.lockf(fd, fcntl.LOCK_SH | fcntl.LOCK_NB, length, offset)


# POSIX record locks are process-wide. Readers in the same interpreter must
# not close each other's descriptors. Ledger + native inspection is nested.
_reader_lock = threading.RLock()


@contextmanager
def snapshot(path: Path, tables: dict, *, private=False, version=None, extensions=None):
    """A bounded projection over plain tables in a static, operator-supplied view."""
    with pinned_connection(path, private=private) as (db, path, before):
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA temp_store=MEMORY")
        db.execute("PRAGMA query_only=ON")
        actual = db.execute("PRAGMA user_version").fetchone()[0]
        if version is not None and actual not in (version if isinstance(version, tuple) else (version,)):
            raise UnstableSnapshot
        if extensions is not None:
            tables = {**tables, **extensions.get(actual, {})}
        # Check only projected relations. Unrelated FTS tables may coexist.
        for name in tables:
            row = db.execute("SELECT type,sql FROM sqlite_master WHERE name=?", (name,)).fetchone()
            if not row and actual == 0 and version in ((0, 1), (0, 1, 2)) and name == "model_invocations":
                continue
            if not row or row[0] != "table" or not row[1].upper().startswith("CREATE TABLE "):
                raise UnstableSnapshot
            # A generated column can read an unlisted field without a separate
            # authorizer callback. Permit only physical columns in our projection.
            if any(col[6] and col[1] in tables[name] for col in db.execute(
                    "SELECT * FROM pragma_table_xinfo(?)", (name,))):
                raise UnstableSnapshot

        def authorize(action, table, column, schema, source):
            if not source:
                if (extensions is not None and action == sqlite3.SQLITE_PRAGMA
                        and table == "user_version" and column is None):
                    return sqlite3.SQLITE_OK
                if action == sqlite3.SQLITE_SELECT:
                    return sqlite3.SQLITE_OK
                if action == sqlite3.SQLITE_READ and table in tables and column in tables[table]:
                    return sqlite3.SQLITE_OK
                if action == sqlite3.SQLITE_FUNCTION and column in ("count", "typeof", "glob"):
                    return sqlite3.SQLITE_OK
            return sqlite3.SQLITE_DENY

        db.set_authorizer(authorize)
        if _files(path, private) != before:
            raise UnstableSnapshot
        yield db if extensions is None else (db, actual)


@contextmanager
def pinned_connection(path: Path, *, private=False):
    """Pin a static local SQLite file for immutable, sidecar-free reads."""
    if os.name != "posix":
        raise UnstableSnapshot
    path = local_file(path, private=private)
    with _reader_lock, ExitStack() as stack:
        before = _files(path, private)
        _exclude_local_handles(before)
        _pin(stack, path, before[""], 0x40000000, 2)
        if "-shm" in before:
            _pin(stack, Path(str(path) + "-shm"), before["-shm"], 120, 3)
        db = stack.enter_context(closing(sqlite3.connect(
            path.as_uri() + "?mode=ro&immutable=1", uri=True, timeout=0, isolation_level=None)))
        yield db, path, before
        if _files(path, private) != before:
            raise UnstableSnapshot
