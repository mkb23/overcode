#!/usr/bin/env python3
"""Check the tracked tree for personal paths and secret-like strings.

overcode is public. Fixtures, docs and comments must not carry a real
home directory, a real shell prompt or a credential. This scans
``git ls-files`` for:

- home paths whose user is not a placeholder (``/Users/<name>/``,
  ``/home/<name>/``, their ``-Users-<name>-`` and ``%2FUsers%2F<name>``
  encodings, and ``<name>@<host> ... %`` shell prompts);
- secret-like strings (cloud and API key shapes, private-key blocks);
- any extra patterns listed, one regex per line, in the file named by
  ``$OVERCODE_PRIVACY_DENYLIST``. Keep that file outside the repo: it
  names the private things (people, companies, hosts) the public tree
  must not mention, so committing it would leak them.

Exit status 1 and one ``file:line: kind`` per hit (never the matched
text, so a real secret is not echoed into a CI log). Run it by hand, or
through ``tests/unit/test_privacy_check.py`` in the unit suite.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

# Placeholder users that fixtures and docs may use freely.
PLACEHOLDER_USERS = {
    "user", "dev", "test", "tester", "x", "u", "me", "you", "name", "someone",
    "alice", "bob", "carol", "example", "node", "runner", "overcode", "ubuntu",
    "username", "yourname", "foo", "bar", "linuxbrew", "shared", "admin",
}

_USER = r"([A-Za-z][A-Za-z0-9_.-]*)"
HOME_PATTERNS = [
    ("home path", re.compile(r"/(?:Users|home)/" + _USER + r"/")),
    ("encoded home path", re.compile(r"-(?:Users|home)-([A-Za-z][A-Za-z0-9_]*)-")),
    ("percent-encoded home path", re.compile(r"%2F(?:Users|home)%2F" + _USER + r"%2F")),
    # zsh-style prompt captured in a pane fixture: "name@host dir %"
    ("shell prompt", re.compile(r"(?m)^" + _USER + r"@[A-Za-z0-9-]+ [^\n%]{0,80}%")),
]

SECRET_PATTERNS = [
    ("AWS access key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("GitHub token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}\b")),
    ("GitHub fine-grained token", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{60,}")),
    ("Anthropic key", re.compile(r"\bsk-ant-[A-Za-z0-9_-]{30,}")),
    ("OpenAI-style key", re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9]{32,}")),
    ("Slack token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}")),
    ("Google API key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    ("xAI key", re.compile(r"\bxai-[A-Za-z0-9]{40,}")),
    ("private key", re.compile(r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |PGP )?PRIVATE KEY")),
]

# Files that hold detection patterns or deliberately fake secrets.
SKIP_FILES = {
    "scripts/privacy_check.py",
    "tests/unit/test_privacy_check.py",
}
SKIP_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".pdf", ".ico", ".zst", ".gz")


def tracked_files(root: Path) -> list[str]:
    out = subprocess.run(["git", "ls-files", "-z"], cwd=root, capture_output=True, check=True)
    return [p for p in out.stdout.decode().split("\0") if p]


def extra_patterns() -> list[tuple[str, re.Pattern[str]]]:
    path = os.environ.get("OVERCODE_PRIVACY_DENYLIST")
    if not path or not Path(path).is_file():
        return []
    pats = []
    for line in Path(path).read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            pats.append(("denylisted term", re.compile(line, re.IGNORECASE)))
    return pats


def scan_text(text: str, extra=()) -> list[tuple[int, str]]:
    """``(line, kind)`` for each hit in ``text``."""
    hits = []
    for kind, pat in HOME_PATTERNS:
        for m in pat.finditer(text):
            if m.group(1).lower() not in PLACEHOLDER_USERS:
                hits.append((text.count("\n", 0, m.start()) + 1, kind))
    for kind, pat in [*SECRET_PATTERNS, *extra]:
        for m in pat.finditer(text):
            hits.append((text.count("\n", 0, m.start()) + 1, kind))
    return sorted(set(hits))


def scan(root: Path) -> list[str]:
    extra = extra_patterns()
    problems = []
    for rel in tracked_files(root):
        if rel in SKIP_FILES or rel.lower().endswith(SKIP_SUFFIXES):
            continue
        try:
            text = (root / rel).read_text(encoding="utf-8")
        except (UnicodeDecodeError, FileNotFoundError, IsADirectoryError):
            continue
        problems += [f"{rel}:{line}: {kind}" for line, kind in scan_text(text, extra)]
    return problems


def main() -> int:
    root = Path(__file__).resolve().parent.parent
    problems = scan(root)
    for p in problems:
        print(p)
    if problems:
        print(f"{len(problems)} privacy hit(s). Use placeholders (/home/user, user@host, "
              "example.com) and never commit a real credential.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
