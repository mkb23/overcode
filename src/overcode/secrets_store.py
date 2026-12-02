"""File-based secrets: ``~/.overcode/secrets/`` (under ``OVERCODE_DIR``).

No shell profile, no platform key store, no prompts: a headless devcontainer
works the same as a laptop.

* **The store.** One file per secret in ``secrets/`` (the directory 0700,
  each file 0600), written atomically. The spend gateway's admin secret
  (``gateway-admin``) is generated there on first use; ``overcode gateway
  setup --key-from-env`` imports an upstream key there once
  (``gateway-upstream``).
* **A mounted file.** Any secret can instead come from a path in config
  (``key_file: /run/secrets/aigw``, the Docker/devcontainer pattern). The
  file is read on each use and never copied.
* **The environment.** A ``*_env`` name in config still works, but nothing in
  the default setup needs one.

A value is never logged or printed: errors name the file or variable, never
what it holds. ``permission_problems`` is ``overcode doctor``'s check.
"""

from __future__ import annotations

import os
import secrets as _secrets
import stat
from pathlib import Path
from typing import List, Mapping, Optional, Tuple

DIR_NAME = "secrets"
GATEWAY_ADMIN = "gateway-admin"
GATEWAY_UPSTREAM = "gateway-upstream"
_NAME_OK = set("abcdefghijklmnopqrstuvwxyz0123456789-_.")


class SecretError(RuntimeError):
    """A secret that is missing or unreadable (the message never holds its value)."""


def secrets_dir() -> Path:
    from .paths import overcode_dir
    return Path(overcode_dir()) / DIR_NAME


def _check_name(name: str) -> str:
    if not name or not set(name) <= _NAME_OK or name.startswith("."):
        raise ValueError(f"not a secret name: {name!r}")
    return name


def _ensure_dir() -> Path:
    path = secrets_dir()
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        if stat.S_IMODE(path.stat().st_mode) != 0o700:
            os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def path_of(name: str) -> Path:
    return secrets_dir() / _check_name(name)


def read(name: str) -> Optional[str]:
    """The stored secret ``name``, or None when there is none."""
    try:
        value = path_of(name).read_text().strip()
    except FileNotFoundError:
        return None
    except OSError as e:
        raise SecretError(f"cannot read secret {name!r} ({path_of(name)}): {e.strerror}") from None
    return value or None


def write(name: str, value: str) -> Path:
    """Store ``value`` as ``name`` (0600, atomic); returns its path."""
    value = (value or "").strip()
    if not value:
        raise SecretError(f"refusing to store an empty secret {name!r}")
    directory = _ensure_dir()
    target = directory / _check_name(name)
    tmp = directory / f".{name}.{os.getpid()}.{_secrets.token_hex(4)}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w") as f:
            f.write(value + "\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return target


def ensure(name: str) -> str:
    """The stored secret ``name``, generated (48 hex digits) when there is none.

    Two processes generating at once agree: the file is created exclusively,
    and the loser reads the winner's value.
    """
    value = read(name)
    if value:
        return value
    directory = _ensure_dir()
    target = directory / _check_name(name)
    fresh = _secrets.token_hex(24)
    try:
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        value = read(name)
        if value:
            return value
        write(name, fresh)  # an empty file left by a crash
        return fresh
    with os.fdopen(fd, "w") as f:
        f.write(fresh + "\n")
        f.flush()
        os.fsync(f.fileno())
    return fresh


def read_file(path) -> str:
    """A secret held in a file of its own (a mounted ``/run/secrets/…``)."""
    p = Path(os.path.expanduser(str(path)))
    try:
        value = p.read_text().strip()
    except FileNotFoundError:
        raise SecretError(f"secret file {p} does not exist") from None
    except OSError as e:
        raise SecretError(f"cannot read secret file {p}: {e.strerror}") from None
    if not value:
        raise SecretError(f"secret file {p} is empty")
    return value


def resolve(*, file: Optional[str] = None, env: Optional[str] = None,
            store: Optional[str] = None, generate: bool = False,
            environ: Optional[Mapping[str, str]] = None) -> Tuple[Optional[str], str]:
    """``(value, where)`` from the first source that has one.

    The order is ``file`` (a configured path: it must work, else
    SecretError), then the variable ``env`` when it is set, then the store's
    ``store`` (generated when ``generate``). ``where`` names the source
    (``file:/path``, ``env:NAME``, ``store:name``) and never holds the value;
    ``(None, "none")`` when nothing has one.
    """
    if file:
        return read_file(file), f"file:{file}"
    environ = os.environ if environ is None else environ
    if env and (environ.get(env) or "").strip():
        return environ[env].strip(), f"env:{env}"
    if store:
        value = ensure(store) if generate else read(store)
        if value:
            return value, f"store:{store}"
    return None, "none"


def permission_problems() -> List[str]:
    """What ``overcode doctor`` should flag about the store: modes too open, wrong owner."""
    directory = secrets_dir()
    if not directory.exists():
        return []
    problems = []
    try:
        st = directory.stat()
    except OSError as e:
        return [f"{directory}: {e.strerror}"]
    if stat.S_IMODE(st.st_mode) & 0o077:
        problems.append(f"{directory} is mode {stat.S_IMODE(st.st_mode):o} "
                        f"(should be 700): chmod 700 {directory}")
    if hasattr(os, "getuid") and st.st_uid != os.getuid():
        problems.append(f"{directory} belongs to another user (uid {st.st_uid})")
    for entry in sorted(directory.iterdir()):
        if entry.name.startswith(".") or not entry.is_file():
            continue
        mode = stat.S_IMODE(entry.stat().st_mode)
        if mode & 0o077:
            problems.append(f"{entry} is mode {mode:o} (should be 600): chmod 600 {entry}")
    return problems
