"""One .gitignore/.scryignore matcher for the scan, the sweep and the watcher.

Follows git's rules (gitignore(5)):

- a path is ignored when any of its parent directories is ignored, so a file
  cannot be re-included from under an ignored directory;
- otherwise the last matching pattern in the nearest ignore file decides.

A pattern is tested against the path itself, never against its parents (they
are decided first).  pathspec merges the two, which gets ``*`` + ``!*/`` and
``dir/**`` + ``!dir/file`` wrong in one direction or the other.

``.scryignore`` uses the same syntax and is evaluated on its own: a path is
skipped when either kind of file ignores it.
"""
from __future__ import annotations

import os
import re
from functools import lru_cache
from typing import Iterable

IGNORE_FILENAMES = (".gitignore", ".scryignore")

# (compiled regex, ignore?, directories only?)
_Rule = "tuple[re.Pattern[str], bool, bool]"

_POSIX_CLASSES = {
    "alnum": "a-zA-Z0-9", "alpha": "a-zA-Z", "blank": " \\t", "digit": "0-9",
    "lower": "a-z", "space": "\\s", "upper": "A-Z", "xdigit": "0-9a-fA-F",
}


def _bracket(pattern: str, i: int) -> "tuple[str, int] | None":
    """Translate the ``[...]`` at *i*; return (regex, next index) or None."""
    j = i + 1
    negate = j < len(pattern) and pattern[j] in "!^"
    if negate:
        j += 1
    out = ""
    first = True
    while j < len(pattern) and (first or pattern[j] != "]"):
        first = False
        if pattern.startswith("[:", j):
            end = pattern.find(":]", j)
            if end > 0:
                name = pattern[j + 2:end]
                if name not in _POSIX_CLASSES:
                    return None
                out += _POSIX_CLASSES[name]
                j = end + 2
                continue
        ch = pattern[j]
        if ch == "\\" and j + 1 < len(pattern):
            j += 1
            out += re.escape(pattern[j])
        elif ch == "-":
            out += "-" if out and j + 1 < len(pattern) and pattern[j + 1] != "]" else "\\-"
        else:
            out += re.escape(ch)
        j += 1
    if j >= len(pattern):
        return None  # unclosed: git matches nothing
    return f"(?!/)[{'^' if negate else ''}{out}]", j + 1


def _compile(line: str) -> "_Rule | None":
    """Compile one ignore-file line; None for blanks, comments, bad patterns."""
    line = line.rstrip("\r\n")
    while line.endswith(" ") and not line.endswith("\\ "):
        line = line[:-1]
    if not line or line.startswith("#"):
        return None
    ignore = not line.startswith("!")
    if not ignore:
        line = line[1:]
    dir_only = line.endswith("/")
    if dir_only:
        line = line[:-1]
    if not line:
        return None
    anchored = "/" in line
    if line.startswith("/"):
        line = line[1:]
    regex = "" if anchored else "(?:.*/)?"
    i = 0
    while i < len(line):
        ch = line[i]
        if ch == "*":
            j = i
            while j < len(line) and line[j] == "*":
                j += 1
            # "**" is special only as a whole path component.
            whole = j - i == 2 and anchored and (i == 0 or line[i - 1] == "/")
            if whole and j == len(line):
                regex += ".+" if i else ".*"
            elif whole and line[j] == "/":
                regex += "(?:.*/)?"
                j += 1
            else:
                regex += "[^/]*"
            i = j
        elif ch == "?":
            regex += "[^/]"
            i += 1
        elif ch == "[":
            translated = _bracket(line, i)
            if translated is None:
                return None
            regex += translated[0]
            i = translated[1]
        elif ch == "\\":
            if i + 1 == len(line):
                return None  # trailing backslash never matches
            regex += re.escape(line[i + 1])
            i += 2
        else:
            regex += re.escape(ch)
            i += 1
    try:
        return re.compile(regex, re.DOTALL), ignore, dir_only
    except re.error:
        return None


@lru_cache(maxsize=1024)
def _parse(text: str) -> "tuple[_Rule, ...]":
    """Rules in *text*, last first."""
    rules = [_compile(line) for line in text.split("\n")]
    return tuple(r for r in reversed(rules) if r is not None)


def _load(path: str) -> "tuple[_Rule, ...]":
    # Cached by content, not mtime: two quick edits can share a timestamp.
    try:
        with open(path, encoding="utf-8", errors="replace", newline="") as fh:
            return _parse(fh.read())
    except OSError:
        return ()


class IgnoreRules:
    """Ignore decisions for paths under *root*.

    Ignore files above *root* are not consulted.  Files and directory
    decisions are remembered, so use one instance per walk (or per event) and
    make a new one to see edits.

    *opt_in* lists directories (relative to *root*) that the user asked scry to
    index.  Each is its own ignore root: only ignore files at and below it
    apply inside it.
    """

    def __init__(
        self, root: "str | os.PathLike[str]", opt_in: Iterable[str] = ()
    ) -> None:
        self._root = os.fspath(root)
        self._opt_in = tuple(sorted(opt_in, key=len, reverse=True))
        self._files: dict[tuple[str, str], tuple] = {}
        self._dirs: dict[str, bool] = {"": False}

    def ignored(self, rel: str, is_dir: bool = False) -> bool:
        """True if *rel* ('/'-separated, relative to the root) is ignored."""
        if is_dir:
            known = self._dirs.get(rel)
            if known is None:
                known = self._dirs[rel] = self._decide(rel, True)
            return known
        return self._decide(rel, False)

    def prune(self, rel: str) -> bool:
        """True if a walk can skip directory *rel*: ignored, no opt-in below."""
        return self.ignored(rel, is_dir=True) and not any(
            o.startswith(rel + "/") for o in self._opt_in
        )

    def _decide(self, rel: str, is_dir: bool) -> bool:
        if rel in self._opt_in:
            return False
        parent = rel.rpartition("/")[0]
        if self.ignored(parent, True):
            return True
        return any(self._matches(name, rel, parent, is_dir) for name in IGNORE_FILENAMES)

    def _matches(self, name: str, rel: str, parent: str, is_dir: bool) -> bool:
        base = parent
        floor = next((o for o in self._opt_in if rel.startswith(o + "/")), "")
        while True:
            key = (name, base)
            rules = self._files.get(key)
            if rules is None:
                rules = self._files[key] = _load(os.path.join(self._root, base, name))
            if rules:
                sub = rel[len(base) + 1:] if base else rel
                for regex, ignore, dir_only in rules:
                    if (is_dir or not dir_only) and regex.fullmatch(sub):
                        return ignore
            if base == floor:
                return False
            base = base.rpartition("/")[0]
