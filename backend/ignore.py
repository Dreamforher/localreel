"""Directory-local ignore files shared by catalog walks and watcher snapshots."""
from fnmatch import fnmatch
import os
from pathlib import Path
import stat

LIMIT = 64 * 1024
SOURCES = (".stashignore", ".rasboraignore")


def read_rules(path):
    try:
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_size > LIMIT
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            return
        with path.open("rb") as stream:
            if not os.path.samestat(info, os.fstat(stream.fileno())):
                return
            data = stream.read(LIMIT + 1)
        if len(data) > LIMIT:
            return
        lines = data.decode("utf-8-sig").splitlines()
    except (FileNotFoundError, UnicodeDecodeError):
        return
    for line in lines:
        pattern = line.strip()
        if not pattern or pattern.startswith("#"):
            continue
        exclude = not pattern.startswith("!")
        pattern = pattern.removeprefix("!").strip()
        directory = pattern.endswith("/")
        pattern = pattern.rstrip("/")
        if pattern:
            # A slash anchors the pattern to the containing directory.
            yield path.parent if "/" in pattern else None, pattern.lstrip("/"), directory, exclude


def ignored(path, rules, *, directory=False):
    for base, pattern, dirs_only, exclude in reversed(rules):
        if dirs_only and not directory:
            continue
        if fnmatch(path.relative_to(base).as_posix() if base else path.name, pattern):
            return exclude
    return False


def walk(base):
    """Last match wins. Local rules override inherited rules, Rasbora overrides Stash."""
    def fail(error):
        raise error

    stack = []
    for folder, children, names in os.walk(base, onerror=fail):
        path = Path(folder)
        while stack and stack[-1][0] != path.parent:
            stack.pop()
        rules = stack[-1][1] if stack else ()
        for source in SOURCES:
            if source in names:
                rules += tuple(read_rules(path / source))
        stack.append((path, rules))
        yield path, children, names, rules
