"""The monitor daemon keeps the local spend gateway running (``billing.gateway: local``).

Each daemon tick calls ``GatewaySupervisor.tick`` with the current gateway
config (a cached read). With ``mode: local`` it:

* starts ``python -m overcode.gateway_server --supervised --parent-pid <daemon>``
  when no gateway serves the state dir (``serve.lock``), its output appended
  to ``gateway/serve.log``;
* restarts it when it exits: at once if it had run a minute, else after a
  backoff doubling from 1 s to 60 s;
* restarts it when the gateway settings change (the config fingerprint);
* leaves a gateway it did not start alone while it runs (another tmux
  session's daemon, or one run by hand), adopting one that ``gateway setup``
  started (``supervised`` in ``serve.json``): stopped with the daemon,
  restarted on a config change;
* stops its gateway when the daemon stops (``stop``) or the gateway is
  switched off. A daemon killed outright takes its gateway with it: the
  gateway watches its parent pid.

What it last did is in ``gateway/supervisor.json`` for ``gateway status``.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, List, Optional

SUPERVISOR_INFO = "supervisor.json"
SERVE_LOG = "serve.log"
LOG_MAX_BYTES = 2 * 1024 * 1024
MIN_BACKOFF = 1.0
MAX_BACKOFF = 60.0
HEALTHY_AFTER = 60.0


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def gateway_command(parent_pid: Optional[int]) -> List[str]:
    """The supervised gateway's argv."""
    argv = [sys.executable, "-m", "overcode.gateway_server", "--supervised"]
    if parent_pid:
        argv += ["--parent-pid", str(parent_pid)]
    return argv


def _alive(pid: Optional[int]) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _open_log(state_dir: Path):
    path = state_dir / SERVE_LOG
    try:
        if path.stat().st_size > LOG_MAX_BYTES:
            os.replace(path, path.with_suffix(".log.1"))
    except OSError:
        pass
    return open(path, "ab")


def spawn_gateway(state_dir: Path, parent_pid: Optional[int]) -> subprocess.Popen:
    """Start a gateway process in a session of its own (tmux's signals never reach it)."""
    state_dir.mkdir(parents=True, exist_ok=True)
    with _open_log(state_dir) as log:
        return subprocess.Popen(gateway_command(parent_pid), stdin=subprocess.DEVNULL,
                                stdout=log, stderr=subprocess.STDOUT, start_new_session=True)


def stop_pid(pid: int, timeout: float = 5.0) -> bool:
    """SIGTERM, then SIGKILL after ``timeout``; whether it was running."""
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return False
    end = time.time() + timeout
    while time.time() < end:
        if not _alive(pid):
            return True
        try:  # our own child: reap it
            if os.waitpid(pid, os.WNOHANG)[0] == pid:
                return True
        except ChildProcessError:
            pass
        time.sleep(0.05)
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    return True


def log_tail(state_dir: Path, lines: int = 3) -> str:
    try:
        with open(state_dir / SERVE_LOG, "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - 4096))
            text = f.read().decode("utf-8", "replace")
    except OSError:
        return ""
    return " | ".join(line.strip() for line in text.strip().splitlines()[-lines:])


def read_info(state_dir: Path) -> Optional[dict]:
    try:
        data = json.loads((Path(state_dir) / SUPERVISOR_INFO).read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


class GatewaySupervisor:
    """Keeps one local gateway running for a daemon (module docstring)."""

    def __init__(self, log, state_dir: Optional[Path] = None,
                 spawn: Optional[Callable[[Path, Optional[int]], object]] = None,
                 clock: Callable[[], float] = time.monotonic, stopper=stop_pid):
        self.log = log
        self._state_dir = Path(state_dir) if state_dir else None
        self.spawn = spawn or spawn_gateway
        self.clock = clock
        self.stopper = stopper
        self.proc = None
        self.started_at = 0.0
        self.fingerprint = ""
        self.adopted: Optional[int] = None
        self.failures = 0
        self.next_start = 0.0
        self.restarts = 0
        self.starts = 0
        self.last_exit: Optional[dict] = None

    @property
    def state_dir(self) -> Path:
        if self._state_dir is None:
            from .gateway_server import default_state_dir
            self._state_dir = default_state_dir()
        return self._state_dir

    # -- the tick -------------------------------------------------------

    def tick(self, cfg: Optional[dict]) -> None:
        from .gateway_server import (EXIT_ALREADY_SERVED, config_fingerprint, read_serve_info,
                                     serve_lock_held)

        if not cfg or cfg.get("mode") != "local":
            if self.proc is not None or self.adopted:
                self.log.info("Spend gateway switched off: stopping it")
                self.stop()
            return
        now = self.clock()
        fingerprint = config_fingerprint(cfg)
        if self.proc is not None:
            code = self.proc.poll()
            if code is None:
                if fingerprint == self.fingerprint:
                    return
                self.log.info("Spend gateway settings changed: restarting it")
                self._stop_child()
                self.next_start = now
            else:
                self.proc = None
                if code == EXIT_ALREADY_SERVED:
                    self.next_start = now  # another one serves: adopt it below
                else:
                    ran = now - self.started_at
                    self.failures = 0 if ran >= HEALTHY_AFTER else self.failures + 1
                    delay = 0.0 if not self.failures else min(
                        MAX_BACKOFF, MIN_BACKOFF * 2 ** (self.failures - 1))
                    self.next_start = now + delay
                    tail = log_tail(self.state_dir)
                    self.last_exit = {"t": _stamp(), "code": code, "ran_s": round(ran, 1),
                                      "log": tail}
                    self.log.warn(f"Spend gateway exited (code {code}) after {ran:.0f}s; "
                                  f"restarting in {delay:.0f}s" + (f": {tail}" if tail else ""))
                self._save()
        if self.adopted:
            if _alive(self.adopted) and serve_lock_held(self.state_dir):
                info = read_serve_info(self.state_dir) or {}
                if info.get("supervised") and info.get("fingerprint") != fingerprint:
                    self.log.info("Spend gateway settings changed: restarting it")
                    self.stopper(self.adopted)
                    self.adopted = None
                    self.next_start = now
                    self._save()
                return  # the next tick starts ours once its lock is free
            else:
                self.adopted = None
        if serve_lock_held(self.state_dir):
            info = read_serve_info(self.state_dir) or {}
            if info.get("supervised") and _alive(info.get("pid")):
                self.adopted = info["pid"]  # gateway setup started it: ours from now on
                self.log.info(f"Spend gateway (pid {self.adopted}) adopted")
                self._save()
            return  # another daemon's, or run by hand: not ours to touch
        if now < self.next_start:
            return
        try:
            self.proc = self.spawn(self.state_dir, os.getpid())
        except OSError as e:
            self.failures += 1
            self.next_start = now + min(MAX_BACKOFF, MIN_BACKOFF * 2 ** (self.failures - 1))
            self.last_exit = {"t": _stamp(), "code": None, "log": f"could not start: {e}"}
            self.log.warn(f"Spend gateway could not start: {e}")
            self._save()
            return
        if self.starts:
            self.restarts += 1
        self.starts += 1
        self.started_at = now
        self.fingerprint = fingerprint
        self.log.info(f"Spend gateway started (pid {self.proc.pid})")
        self._save()

    # -- stopping -------------------------------------------------------

    def _stop_child(self) -> None:
        proc, self.proc = self.proc, None
        if proc is None:
            return
        if proc.poll() is None:
            self.stopper(proc.pid)
        try:
            proc.wait(timeout=1)
        except Exception:
            pass

    def stop(self) -> None:
        """Stop the gateway this daemon runs (or adopted); the daemon is going."""
        self._stop_child()
        if self.adopted:
            self.stopper(self.adopted)
            self.adopted = None
        self._save()

    def _save(self) -> None:
        pid = self.proc.pid if self.proc is not None else self.adopted
        data = {"daemon_pid": os.getpid(), "gateway_pid": pid, "restarts": self.restarts,
                "failures": self.failures, "last_exit": self.last_exit, "t": _stamp()}
        try:
            self.state_dir.mkdir(parents=True, exist_ok=True)
            path = self.state_dir / SUPERVISOR_INFO
            tmp = path.with_name(f".{SUPERVISOR_INFO}.{os.getpid()}.tmp")
            tmp.write_text(json.dumps(data, sort_keys=True))
            os.replace(tmp, path)
        except OSError:
            pass
