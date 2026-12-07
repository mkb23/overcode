"""Tests for pure helpers in overcode.cli.split.

The full `overcode tmux` command reaches deep into tmux state and can only
be exercised in an integration test. These tests target the helpers that
can be unit-tested without a live tmux server: the setup lock, the toggle-
key picker, the linked-session name derivation, the overcode-bin discovery,
the split-window parsers, the split-window unzoom, and the resize-ratio cycle.
"""

import os
import shutil
import subprocess
from unittest.mock import MagicMock, patch

import pytest
import typer

from overcode.cli import split as split_mod


@pytest.fixture(autouse=True)
def _private_config(tmp_path, monkeypatch):
    """tmux.layout and the sidebar width are config: each test its own."""
    from overcode import config
    monkeypatch.setattr(config, "CONFIG_PATH", tmp_path / "config.yaml")


class TestAcquireSetupLock:

    def test_fresh_acquire(self, tmp_path, monkeypatch):
        monkeypatch.setenv("OVERCODE_DIR", str(tmp_path / ".overcode"))
        assert split_mod._acquire_setup_lock() is True
        lock_path = tmp_path / ".overcode" / "tmux-setup.lock"
        assert lock_path.exists()
        # Holder PID recorded so stale-lock checks can probe it.
        assert lock_path.read_text().strip() == str(os.getpid())

    def test_second_acquire_blocked_when_holder_alive(self, tmp_path, monkeypatch):
        monkeypatch.setenv("OVERCODE_DIR", str(tmp_path / ".overcode"))
        split_mod._acquire_setup_lock()
        # Current process is alive → second acquire should refuse.
        assert split_mod._acquire_setup_lock() is False

    def test_stale_lock_is_reclaimed(self, tmp_path, monkeypatch):
        monkeypatch.setenv("OVERCODE_DIR", str(tmp_path / ".overcode"))
        lock_path = tmp_path / ".overcode" / "tmux-setup.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        # PID 1 exists but we'll force-trigger the stale path by writing a
        # clearly-dead PID (ridiculously high).
        lock_path.write_text("99999999")

        # Use a PID that os.kill(pid, 0) treats as dead — mock os.kill for that.
        def fake_kill(pid, sig):
            raise ProcessLookupError()
        monkeypatch.setattr(split_mod.os, "kill", fake_kill)

        assert split_mod._acquire_setup_lock() is True
        assert lock_path.read_text().strip() == str(os.getpid())

    def test_release_removes_lock(self, tmp_path, monkeypatch):
        monkeypatch.setenv("OVERCODE_DIR", str(tmp_path / ".overcode"))
        split_mod._acquire_setup_lock()
        split_mod._release_setup_lock()
        assert not (tmp_path / ".overcode" / "tmux-setup.lock").exists()

    def test_release_idempotent_when_missing(self, tmp_path, monkeypatch):
        monkeypatch.setenv("OVERCODE_DIR", str(tmp_path / ".overcode"))
        # No lock to begin with — release should not raise.
        split_mod._release_setup_lock()

    def test_release_leaves_foreign_lock_alone(self, tmp_path, monkeypatch):
        monkeypatch.setenv("OVERCODE_DIR", str(tmp_path / ".overcode"))
        lock_path = tmp_path / ".overcode" / "tmux-setup.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        other_pid = str(os.getpid() + 1)
        lock_path.write_text(other_pid)
        split_mod._release_setup_lock()
        assert lock_path.read_text() == other_pid


class TestExecTmuxAttach:

    def test_lock_released_before_exec(self, tmp_path, monkeypatch):
        """Regression: exec replaces the process, so the lock must be
        released *before* it. Otherwise the lock outlives setup and pins the
        PID of the attached tmux client, blocking later `overcode tmux`."""
        monkeypatch.setenv("OVERCODE_DIR", str(tmp_path / ".overcode"))
        monkeypatch.delenv("OVERCODE_TMUX_SOCKET", raising=False)
        lock_path = tmp_path / ".overcode" / "tmux-setup.lock"
        assert split_mod._acquire_setup_lock() is True
        assert lock_path.exists()

        seen = {}

        def fake_execvp(file, args):
            seen["file"] = file
            seen["args"] = list(args)
            seen["lock_present_at_exec"] = lock_path.exists()
            raise SystemExit(0)  # stand-in for "never returns"

        monkeypatch.setattr(split_mod.os, "execvp", fake_execvp)
        with pytest.raises(SystemExit):
            split_mod._exec_tmux_attach("overcode")

        assert seen["file"] == "tmux"
        assert seen["args"] == ["tmux", "attach-session", "-t", "overcode"]
        assert seen["lock_present_at_exec"] is False
        assert not lock_path.exists()

    def test_failed_exec_does_not_release_another_processes_lock(self, tmp_path, monkeypatch):
        """Regression: the helper releases the lock and then exec raises, so
        `_tmux_layout`'s `finally:` releases a second time. If another
        `overcode tmux` acquired the lock in between, that second release
        must leave it in place."""
        monkeypatch.setenv("OVERCODE_DIR", str(tmp_path / ".overcode"))
        monkeypatch.delenv("OVERCODE_TMUX_SOCKET", raising=False)
        lock_path = tmp_path / ".overcode" / "tmux-setup.lock"
        other_pid = str(os.getpid() + 1)
        assert split_mod._acquire_setup_lock() is True

        def fake_execvp(file, args):
            assert not lock_path.exists()  # released before exec
            lock_path.write_text(other_pid)  # a second invocation grabs it...
            raise FileNotFoundError("tmux")  # ...then exec fails

        monkeypatch.setattr(split_mod.os, "execvp", fake_execvp)
        with pytest.raises(FileNotFoundError):
            try:
                split_mod._exec_tmux_attach("overcode")
            finally:
                split_mod._release_setup_lock()  # mirrors _tmux_layout's finally
        assert lock_path.read_text() == other_pid

    def test_respects_tmux_socket_env(self, tmp_path, monkeypatch):
        monkeypatch.setenv("OVERCODE_DIR", str(tmp_path / ".overcode"))
        monkeypatch.setenv("OVERCODE_TMUX_SOCKET", "oc-test")
        seen = {}

        def fake_execvp(file, args):
            seen["args"] = list(args)
            raise SystemExit(0)

        monkeypatch.setattr(split_mod.os, "execvp", fake_execvp)
        with pytest.raises(SystemExit):
            split_mod._exec_tmux_attach("agents")
        assert seen["args"] == ["tmux", "-L", "oc-test", "attach-session", "-t", "agents"]


class TestOvercodesServer:
    """Every split command reaches the server the agents live on (OVERCODE_TMUX_SOCKET)."""

    def test_tmux_commands_carry_the_socket(self, monkeypatch):
        monkeypatch.setenv("OVERCODE_TMUX_SOCKET", "ocx")
        run = MagicMock(return_value=subprocess.CompletedProcess([], 0, "", ""))
        monkeypatch.setattr(split_mod.subprocess, "run", run)
        split_mod._tmux("has-session", "-t", "agents")
        assert run.call_args.args[0] == ["tmux", "-L", "ocx", "has-session", "-t", "agents"]

    def test_the_bottom_pane_attaches_to_the_same_server(self, monkeypatch):
        monkeypatch.setenv("OVERCODE_TMUX_SOCKET", "ocx")
        cmd = split_mod._bottom_pane_command("oc-linked-agents")
        assert cmd == "sh -c 'unset TMUX; exec tmux -L ocx attach-session -t oc-linked-agents'"

    def test_without_a_socket_the_default_server(self, monkeypatch):
        monkeypatch.delenv("OVERCODE_TMUX_SOCKET", raising=False)
        cmd = split_mod._bottom_pane_command("oc-linked-agents")
        assert cmd == "sh -c 'unset TMUX; exec tmux attach-session -t oc-linked-agents'"


class TestLinkedSessionName:

    def test_prefix_and_session(self):
        assert split_mod._linked_session_name("agents") == "oc-view-agents"
        assert split_mod._linked_session_name("my-proj") == "oc-view-my-proj"


class TestFindOvercodeCmd:

    def test_prefers_local_venv_bin(self, tmp_path, monkeypatch):
        # Build a fake file layout where cli/split.py lives inside a venv-like
        # tree: .../venv/lib/python/site-packages/overcode/cli/split.py with
        # .../venv/bin/overcode alongside.
        venv = tmp_path / "venv"
        (venv / "bin").mkdir(parents=True)
        (venv / "bin" / "overcode").write_text("#!/bin/sh\n")
        (venv / "bin" / "overcode").chmod(0o755)

        fake_file = venv / "lib" / "python" / "site-packages" / "overcode" / "cli" / "split.py"
        fake_file.parent.mkdir(parents=True)
        fake_file.write_text("# fake module\n")

        monkeypatch.setattr(split_mod, "__file__", str(fake_file))
        result = split_mod._find_overcode_cmd()
        assert result == str(venv / "bin" / "overcode")

    def test_falls_back_to_path(self, tmp_path, monkeypatch):
        # No nearby bin/overcode — ensure fallback goes through shutil.which.
        fake_file = tmp_path / "nowhere" / "overcode" / "cli" / "split.py"
        fake_file.parent.mkdir(parents=True)
        fake_file.write_text("")
        monkeypatch.setattr(split_mod, "__file__", str(fake_file))

        with patch("shutil.which", return_value="/usr/local/bin/overcode"):
            assert split_mod._find_overcode_cmd() == "/usr/local/bin/overcode"

        with patch("shutil.which", return_value=None):
            # Last-resort literal — acceptable since tmux will then search PATH.
            assert split_mod._find_overcode_cmd() == "overcode"


class TestToggleKeyPicker:

    @pytest.fixture(autouse=True)
    def _stub_change_toggle_key(self, monkeypatch):
        # Isolate from real config writes.
        monkeypatch.setattr(split_mod, "change_toggle_key", lambda key: False)

    def test_default_on_empty_input(self, monkeypatch, capsys):
        monkeypatch.setattr("builtins.input", lambda prompt="": "")
        chosen = split_mod.run_toggle_key_picker(current_key=None)
        assert chosen == "Tab"

    def test_numeric_choice(self, monkeypatch):
        monkeypatch.setattr("builtins.input", lambda prompt="": "2")
        chosen = split_mod.run_toggle_key_picker(current_key=None)
        # Index 2 corresponds to C-] in TOGGLE_KEY_CHOICES.
        assert chosen == "C-]"

    def test_invalid_input_falls_back_to_default(self, monkeypatch):
        monkeypatch.setattr("builtins.input", lambda prompt="": "banana")
        chosen = split_mod.run_toggle_key_picker(current_key=None)
        assert chosen == "Tab"

    def test_out_of_range_falls_back_to_default(self, monkeypatch):
        monkeypatch.setattr("builtins.input", lambda prompt="": "99")
        chosen = split_mod.run_toggle_key_picker(current_key=None)
        assert chosen == "Tab"

    def test_eof_returns_none(self, monkeypatch):
        def _raise(_):
            raise EOFError()
        monkeypatch.setattr("builtins.input", _raise)
        chosen = split_mod.run_toggle_key_picker(current_key=None)
        assert chosen is None

    def test_keyboard_interrupt_returns_none(self, monkeypatch):
        def _raise(_):
            raise KeyboardInterrupt()
        monkeypatch.setattr("builtins.input", _raise)
        chosen = split_mod.run_toggle_key_picker(current_key=None)
        assert chosen is None

    def test_current_tag_shown(self, monkeypatch, capsys):
        monkeypatch.setattr("builtins.input", lambda prompt="": "")
        split_mod.run_toggle_key_picker(current_key="C-Space")
        out = capsys.readouterr().out
        assert "current" in out


class TestChangeToggleKey:

    def test_saves_config_when_no_bindings(self, monkeypatch):
        saved = {}

        def _set(key):
            saved["key"] = key

        monkeypatch.setattr("overcode.config.set_tmux_toggle_key", _set)
        monkeypatch.setattr(split_mod, "_are_keybindings_installed", lambda: False)
        remove_called = MagicMock()
        setup_called = MagicMock()
        monkeypatch.setattr(split_mod, "_remove_keybindings", remove_called)
        monkeypatch.setattr(split_mod, "_setup_keybindings", setup_called)

        reinstalled = split_mod.change_toggle_key("C-]")

        assert saved["key"] == "C-]"
        assert reinstalled is False
        # Must not touch tmux when nothing was installed.
        remove_called.assert_not_called()
        setup_called.assert_not_called()

    def test_reinstalls_when_bindings_present(self, monkeypatch):
        saved = {}
        monkeypatch.setattr(
            "overcode.config.set_tmux_toggle_key",
            lambda key: saved.setdefault("key", key),
        )
        monkeypatch.setattr(split_mod, "_are_keybindings_installed", lambda: True)
        remove_called = MagicMock()
        setup_called = MagicMock()
        monkeypatch.setattr(split_mod, "_remove_keybindings", remove_called)
        monkeypatch.setattr(split_mod, "_setup_keybindings", setup_called)

        reinstalled = split_mod.change_toggle_key("C-Space", linked_session="oc-view-agents")

        assert reinstalled is True
        assert saved["key"] == "C-Space"
        remove_called.assert_called_once()
        setup_called.assert_called_once_with(
            linked_session="oc-view-agents", toggle_key="C-Space",
        )


class TestSplitWindowParsers:
    """Exercise the helpers that parse `tmux list-windows`-style output."""

    @staticmethod
    def _cp(stdout="", returncode=0):
        return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout)

    def test_find_existing_split_window_hit(self, monkeypatch):
        # Includes a decoy "overc-tmux" window — must only match the exact
        # SPLIT_WINDOW_NAME ("overcode-tmux") to avoid substring false positives.
        out = "other-window @1\noverc-tmux @99\novercode-tmux @42\n"
        monkeypatch.setattr(
            split_mod, "_tmux",
            lambda *a, **kw: TestSplitWindowParsers._cp(out),
        )
        assert split_mod._find_existing_split_window("agents") == "@42"

    def test_find_existing_split_window_miss(self, monkeypatch):
        monkeypatch.setattr(
            split_mod, "_tmux",
            lambda *a, **kw: TestSplitWindowParsers._cp("main @1\nother @2\n"),
        )
        assert split_mod._find_existing_split_window("agents") is None

    def test_find_existing_split_window_tmux_failed(self, monkeypatch):
        monkeypatch.setattr(
            split_mod, "_tmux",
            lambda *a, **kw: TestSplitWindowParsers._cp("", returncode=1),
        )
        assert split_mod._find_existing_split_window("agents") is None

    def test_find_any_session_hit(self, monkeypatch):
        out = "work main @1\nwork overcode-tmux @7\nagents overcode-tmux @12\n"
        monkeypatch.setattr(
            split_mod, "_tmux",
            lambda *a, **kw: TestSplitWindowParsers._cp(out),
        )
        # First match wins; order is whatever tmux returned.
        result = split_mod._find_existing_split_window_any_session()
        assert result == ("work", "@7")

    def test_find_any_session_none(self, monkeypatch):
        monkeypatch.setattr(
            split_mod, "_tmux",
            lambda *a, **kw: TestSplitWindowParsers._cp("work main @1\n"),
        )
        assert split_mod._find_existing_split_window_any_session() is None

    def test_get_first_agent_window(self, monkeypatch):
        monkeypatch.setattr(
            split_mod, "_tmux",
            lambda *a, **kw: TestSplitWindowParsers._cp("alpha\nbeta\n"),
        )
        assert split_mod._get_first_agent_window("agents") == "alpha"

    def test_get_first_agent_window_empty(self, monkeypatch):
        monkeypatch.setattr(
            split_mod, "_tmux",
            lambda *a, **kw: TestSplitWindowParsers._cp(""),
        )
        assert split_mod._get_first_agent_window("agents") is None


class TestIsSplitWindowHealthy:

    @staticmethod
    def _cp(stdout="", returncode=0):
        return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout)

    def test_two_panes_monitor_running(self, monkeypatch):
        monkeypatch.setattr(
            split_mod, "_tmux",
            lambda *a, **kw: TestIsSplitWindowHealthy._cp("python\nzsh\n"),
        )
        assert split_mod._is_split_window_healthy("@42") is True

    def test_top_pane_is_bare_shell_is_unhealthy(self, monkeypatch):
        # If monitor died, top pane drops back to zsh — this is the signal
        # that the pane needs to be rebuilt.
        monkeypatch.setattr(
            split_mod, "_tmux",
            lambda *a, **kw: TestIsSplitWindowHealthy._cp("zsh\nzsh\n"),
        )
        assert split_mod._is_split_window_healthy("@42") is False

    def test_wrong_pane_count(self, monkeypatch):
        monkeypatch.setattr(
            split_mod, "_tmux",
            lambda *a, **kw: TestIsSplitWindowHealthy._cp("python\n"),
        )
        assert split_mod._is_split_window_healthy("@42") is False

    def test_tmux_failure(self, monkeypatch):
        monkeypatch.setattr(
            split_mod, "_tmux",
            lambda *a, **kw: TestIsSplitWindowHealthy._cp("", returncode=1),
        )
        assert split_mod._is_split_window_healthy("@42") is False


class TestRatioCycle:
    """Exercise the resize-ratio selection logic inside tmux_resize."""

    @staticmethod
    def _cp(stdout="", returncode=0):
        return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout)

    def _invoke_with_ratio(self, monkeypatch, current_pct, win_h=100):
        """Run tmux_resize and capture the `-y` argument passed to resize-pane."""
        calls = []
        pane_h = current_pct  # win_h = 100 makes these directly equivalent

        def fake_tmux(*args, **kwargs):
            if args and args[0] == "display-message":
                return TestRatioCycle._cp(f"{pane_h}:{win_h}")
            calls.append(args)
            return TestRatioCycle._cp()

        monkeypatch.setattr(split_mod, "_tmux", fake_tmux)
        monkeypatch.setattr(
            split_mod, "_tmux_output",
            lambda *a, **kw: f"{pane_h}:{win_h}",
        )
        monkeypatch.setattr(split_mod, "get_pane_base_index", lambda: 0)

        split_mod.tmux_resize()

        for call in calls:
            if call and call[0] == "resize-pane":
                # Structure: ("resize-pane", "-t", target, "-y", "<height>")
                return int(call[-1])
        return None

    def test_cycle_25_to_33(self, monkeypatch):
        assert self._invoke_with_ratio(monkeypatch, 25) == 33

    def test_cycle_33_to_50(self, monkeypatch):
        assert self._invoke_with_ratio(monkeypatch, 33) == 50

    def test_cycle_50_wraps_to_25(self, monkeypatch):
        assert self._invoke_with_ratio(monkeypatch, 50) == 25

    def test_minimum_height_floor(self, monkeypatch):
        # win_h small enough that 25% rounds below 5 should floor at 5.
        applied = self._invoke_with_ratio(monkeypatch, 33, win_h=10)
        assert applied is not None
        assert applied >= 5

    def test_malformed_info_is_noop(self, monkeypatch):
        calls = []

        def fake_tmux(*args, **kwargs):
            calls.append(args)
            return TestRatioCycle._cp()

        monkeypatch.setattr(split_mod, "_tmux", fake_tmux)
        monkeypatch.setattr(split_mod, "_tmux_output", lambda *a, **kw: "")
        split_mod.tmux_resize()
        # Should not have called resize-pane.
        assert not any(c and c[0] == "resize-pane" for c in calls)

    def test_zero_window_height_is_noop(self, monkeypatch):
        calls = []

        def fake_tmux(*args, **kwargs):
            calls.append(args)
            return TestRatioCycle._cp()

        monkeypatch.setattr(split_mod, "_tmux", fake_tmux)
        monkeypatch.setattr(split_mod, "_tmux_output", lambda *a, **kw: "10:0")
        split_mod.tmux_resize()
        assert not any(c and c[0] == "resize-pane" for c in calls)


class TestAreKeybindingsInstalled:

    def test_sentinel_present(self, monkeypatch):
        out = (
            "bind-key    -T root M-j if-shell -F "
            "'#{...}' 'send-keys -t overcode:overcode-tmux.0 j' ...\n"
        )
        monkeypatch.setattr(
            split_mod, "_tmux",
            lambda *a, **kw: subprocess.CompletedProcess(
                args=[], returncode=0, stdout=out,
            ),
        )
        assert split_mod._are_keybindings_installed() is True

    def test_sentinel_absent(self, monkeypatch):
        out = "bind-key -T root C-b send-prefix\n"
        monkeypatch.setattr(
            split_mod, "_tmux",
            lambda *a, **kw: subprocess.CompletedProcess(
                args=[], returncode=0, stdout=out,
            ),
        )
        assert split_mod._are_keybindings_installed() is False

    def test_tmux_failure(self, monkeypatch):
        monkeypatch.setattr(
            split_mod, "_tmux",
            lambda *a, **kw: subprocess.CompletedProcess(
                args=[], returncode=1, stdout="",
            ),
        )
        assert split_mod._are_keybindings_installed() is False


class TestScrollKeybindings:
    """The bottom-pane scroll bindings must route by what the agent draws.

    Claude Code draws inline, so its transcript lives in tmux scrollback and
    the wheel/PageUp must enter copy mode on the linked session. opencode is
    a full-screen TUI on the alternate screen (tmux keeps no history for it)
    that scrolls its own transcript from mouse events, so the same gestures
    must be handed to the program instead — forcing copy mode there shows an
    empty, frozen buffer and swallows input.
    """

    LINKED = "oc-view-agents"
    OWNS_SCREEN = "#{||:#{alternate_on},#{mouse_any_flag}}"
    # Releases a stale copy mode; a no-op (no error) outside any mode.
    RELEASE = f"copy-mode -q -t {LINKED}"

    @pytest.fixture
    def bindings(self, monkeypatch):
        calls = {}

        def _tmux(*args, capture=True):
            if args[:2] == ("bind-key", "-n"):
                calls[args[2]] = args[3:]
            return MagicMock(returncode=0, stdout="")

        monkeypatch.setattr(split_mod, "_tmux", _tmux)
        monkeypatch.setattr(split_mod, "get_pane_base_index", lambda: 0)
        split_mod._setup_keybindings(linked_session=self.LINKED, toggle_key="Tab")
        return calls

    @staticmethod
    def _local_branch(binding):
        """The command run for a local (non-SSH-proxy) agent in the bottom pane."""
        # bind-key -n KEY if-shell -F <in_bottom> <bottom_cmd> <other_cmd>
        assert binding[:2] == ("if-shell", "-F")
        bottom_cmd = binding[3]
        # bottom_cmd: if-shell "<ssh check>" "<ssh branch>" "<local branch>"
        assert bottom_cmd.startswith('if-shell "tmux show-window-option')
        return bottom_cmd.rsplit('" "', 1)[1].rstrip('"')

    def test_wheel_up_passes_through_to_full_screen_program(self, bindings):
        local = self._local_branch(bindings["WheelUpPane"])
        assert local == (
            f"if-shell -t {self.LINKED} -F '{self.OWNS_SCREEN}' "
            f"'{self.RELEASE} ; send-keys -M' "
            f"'copy-mode -t {self.LINKED} -e ; "
            f"send-keys -t {self.LINKED} -X -N 3 scroll-up'"
        )

    def test_wheel_down_scrolls_copy_mode_else_passes_through(self, bindings):
        local = self._local_branch(bindings["WheelDownPane"])
        assert local == (
            f"if-shell -t {self.LINKED} -F "
            "'#{&&:#{pane_in_mode},#{==:#{alternate_on},0}}' "
            f"'send-keys -t {self.LINKED} -X -N 3 scroll-down' "
            f"'{self.RELEASE} ; send-keys -M'"
        )
        # The old fallback delivered a PageDown keystroke to the agent; a
        # full-screen program would page its transcript on every wheel tick.
        assert "NPage" not in local

    def test_page_up_passes_through_to_full_screen_program(self, bindings):
        local = self._local_branch(bindings["PPage"])
        assert local == (
            f"if-shell -t {self.LINKED} -F '{self.OWNS_SCREEN}' "
            f"'{self.RELEASE} ; send-keys -t {self.LINKED} PPage' "
            f"'copy-mode -t {self.LINKED} -u'"
        )

    def test_default_branches_keep_tmux_semantics_outside_split(self, bindings):
        # Outside the split window the wheel behaves as stock tmux: pass the
        # event to a mouse-aware program, else enter copy mode.
        assert bindings["WheelUpPane"][4] == (
            "if-shell -F '#{||:#{pane_in_mode},#{mouse_any_flag}}' "
            "'send-keys -M' 'copy-mode -e'"
        )
        assert bindings["WheelDownPane"][4] == "send-keys -M"
        assert bindings["PPage"][4] == "send-keys PPage"

    @pytest.mark.requires_tmux
    @pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux not installed")
    def test_bindings_parse_in_real_tmux(self, monkeypatch, tmp_path):
        """tmux parses a binding's command at bind time, so a quoting slip in
        the nested if-shell strings surfaces here rather than on first scroll."""
        socket = f"overcode-test-{os.getpid()}"
        base = ["tmux", "-L", socket, "-f", "/dev/null"]
        failures = []

        def _tmux(*args, capture=True):
            result = subprocess.run(base + list(args), capture_output=True, text=True)
            if args[:1] == ("bind-key",) and result.returncode != 0:
                failures.append((args[2], result.stderr.strip()))
            return result

        subprocess.run(base + ["new-session", "-d", "-s", "scratch"], capture_output=True)
        try:
            monkeypatch.setattr(split_mod, "_tmux", _tmux)
            monkeypatch.setattr(split_mod, "get_pane_base_index", lambda: 0)
            split_mod._setup_keybindings(linked_session=self.LINKED, toggle_key="Tab")
            listed = subprocess.run(
                base + ["list-keys", "-T", "root"], capture_output=True, text=True,
            ).stdout
        finally:
            subprocess.run(base + ["kill-server"], capture_output=True)

        assert failures == []
        for key in ("WheelUpPane", "WheelDownPane", "PPage", "NPage"):
            assert f"-T root {key}" in listed.replace("  ", " ") or key in listed


class TestUnzoomSplitWindow:
    """Relaunching onto an existing split must clear a leftover pane zoom.

    The TUI zooms its pane while a dialog or sister view is open; if the
    monitor exits (or is respawned) in that state the zoom survives and the
    relaunched split shows only the monitor, hiding the bottom terminal pane.
    """

    @staticmethod
    def _fake_tmux(zoomed_flag: str):
        calls = []

        def _tmux(*args, capture=True):
            calls.append(args)
            stdout = f"{zoomed_flag}\n" if args[0] == "display-message" else ""
            return subprocess.CompletedProcess(args=[], returncode=0, stdout=stdout)

        return _tmux, calls

    def test_unzooms_zoomed_split_window(self, monkeypatch):
        fake, calls = self._fake_tmux("1")
        monkeypatch.setattr(split_mod, "_tmux", fake)
        split_mod._unzoom_split_window("overcode")
        resizes = [c for c in calls if c[0] == "resize-pane"]
        assert len(resizes) == 1
        assert "-Z" in resizes[0]
        assert f"overcode:{split_mod.SPLIT_WINDOW_NAME}" in resizes[0]

    def test_leaves_unzoomed_window_alone(self, monkeypatch):
        # resize-pane -Z toggles, so running it blindly would zoom a healthy
        # split and cause the very bug this guards against.
        fake, calls = self._fake_tmux("0")
        monkeypatch.setattr(split_mod, "_tmux", fake)
        split_mod._unzoom_split_window("overcode")
        assert not [c for c in calls if c[0] == "resize-pane"]

    def test_tolerates_missing_window(self, monkeypatch):
        # display-message fails (empty stdout) when the window is gone.
        def _tmux(*args, capture=True):
            return subprocess.CompletedProcess(args=[], returncode=1, stdout="")
        monkeypatch.setattr(split_mod, "_tmux", _tmux)
        split_mod._unzoom_split_window("overcode")  # must not raise


class TestSplitWindowNeverInAgentsGroup:
    """#565: the split window inside the agents group let the bottom pane's
    nested client display itself; one PageDown then looped until the tmux
    server was OOM-killed, taking every agent with it."""

    def _record(self, monkeypatch, outputs=None):
        calls = []

        def fake_tmux(*args, **_kw):
            calls.append(args)
            return MagicMock(returncode=0, stdout=(outputs or {}).get(args[0], ""))

        monkeypatch.setattr(split_mod, "_tmux", fake_tmux)
        return calls

    def test_existing_linked_session_gets_the_guard(self, monkeypatch):
        calls = self._record(monkeypatch)
        monkeypatch.setattr(split_mod, "_tmux_check", lambda *a: True)
        assert split_mod._setup_linked_session("agents") == "oc-view-agents"
        hooks = [c for c in calls if c[:4] == ("set-hook", "-t", "oc-view-agents", "session-window-changed")]
        assert len(hooks) == 1 and "overcode-tmux" in hooks[0][4] and "last-window" in hooks[0][4]

    def test_new_linked_session_gets_the_guard(self, monkeypatch):
        calls = self._record(monkeypatch)
        monkeypatch.setattr(split_mod, "_tmux_check", lambda *a: False)
        split_mod._setup_linked_session("agents")
        assert any(c[3:4] == ("session-window-changed",) for c in calls)

    def test_linked_copy_is_unlinked_from_the_group(self, monkeypatch):
        calls = self._record(monkeypatch, {"list-windows": "a1 @1 0\novercode-tmux @9 2\n"})
        monkeypatch.setattr(split_mod, "_find_existing_split_window", lambda s: "@9")
        split_mod._evict_split_window_from_group("agents")
        assert ("unlink-window", "-t", "agents:2") in calls
        assert not [c for c in calls if c[0] == "kill-window"]

    def test_moved_split_window_is_killed(self, monkeypatch):
        calls = self._record(monkeypatch, {"list-windows": "a1 @1 0\novercode-tmux @9 2\n"})
        monkeypatch.setattr(split_mod, "_find_existing_split_window", lambda s: None)
        split_mod._evict_split_window_from_group("agents")
        assert ("kill-window", "-t", "@9") in calls

    def test_agents_without_split_window_untouched(self, monkeypatch):
        calls = self._record(monkeypatch, {"list-windows": "a1 @1 0\na2 @2 1\n"})
        monkeypatch.setattr(split_mod, "_find_existing_split_window", lambda s: "@9")
        split_mod._evict_split_window_from_group("agents")
        assert [c[0] for c in calls] == ["list-windows"]

    @pytest.mark.requires_tmux
    @pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux not installed")
    def test_in_real_tmux(self, monkeypatch):
        socket = f"overcode-test-565-{os.getpid()}"
        base = ["tmux", "-L", socket, "-f", "/dev/null"]

        def _tmux(*args, capture=True):
            return subprocess.run(base + list(args), capture_output=True, text=True)

        def windows(session):
            return _tmux("list-windows", "-t", session, "-F", "#W").stdout.split()

        monkeypatch.setattr(split_mod, "_tmux", _tmux)
        _tmux("new-session", "-d", "-s", "agents", "-n", "a1", "sleep 600")
        try:
            linked = split_mod._setup_linked_session("agents")
            _tmux("new-session", "-d", "-s", "overcode", "-n", "overcode-tmux", "sleep 600")
            _tmux("link-window", "-s", "overcode:overcode-tmux", "-t", "agents:")
            _tmux("select-window", "-t", f"{linked}:=overcode-tmux")
            shown = _tmux("display-message", "-p", "-t", linked, "#W").stdout.strip()
            split_mod._evict_split_window_from_group("agents")
            after = windows("agents"), windows(linked), windows("overcode")
        finally:
            _tmux("kill-server")

        assert shown == "a1"
        assert after == (["a1"], ["a1"], ["overcode-tmux"])


class TestSidebarLayout:
    """#564: the split as a slim monitor on the left, the agent on the right."""

    def _record(self, monkeypatch):
        calls = []

        def fake_tmux(*args, **_kw):
            calls.append(args)
            return MagicMock(returncode=0, stdout="")

        monkeypatch.setattr(split_mod, "_tmux", fake_tmux)
        monkeypatch.setattr(split_mod, "get_pane_base_index", lambda: 0)
        return calls

    def test_stacked_splits_below_at_the_ratio(self, monkeypatch):
        calls = self._record(monkeypatch)
        split_mod._split_agent_pane("stacked", 25, "attach")
        assert calls == [("split-window", "-v", "-t", "overcode:overcode-tmux", "-l", "75%", "attach")]

    def test_sidebar_splits_beside_and_pins_the_width(self, monkeypatch):
        calls = self._record(monkeypatch)
        from overcode import config
        config.set_tmux_sidebar_width(30)
        split_mod._split_agent_pane("sidebar", 25, "attach")
        assert calls[0] == ("split-window", "-h", "-t", "overcode:overcode-tmux", "attach")
        assert ("set-hook", "-w", "-t", "overcode:overcode-tmux", "window-resized",
                "resize-pane -t overcode:overcode-tmux.0 -x 30") in calls
        assert calls[-1] == ("resize-pane", "-t", "overcode:overcode-tmux.0", "-x", "30")

    @pytest.mark.parametrize("at_bottom, layout", [("1", "sidebar"), ("0", "stacked"), ("", "stacked")])
    def test_layout_of_the_existing_split(self, monkeypatch, at_bottom, layout):
        monkeypatch.setattr(split_mod, "_tmux_output", lambda *a: at_bottom)
        monkeypatch.setattr(split_mod, "get_pane_base_index", lambda: 0)
        assert split_mod._split_layout_of("overcode") == layout

    def test_unknown_layout_is_refused(self, monkeypatch):
        monkeypatch.setattr(split_mod, "open_split", lambda *a, **k: pytest.fail("opened"))
        with pytest.raises(typer.Exit):
            split_mod.tmux_layout(layout="sideways")

    def test_layout_option_is_saved(self, monkeypatch):
        from overcode import config
        opened = []
        monkeypatch.setattr(split_mod, "open_split", lambda *a, **k: opened.append(a))
        split_mod.tmux_layout(layout="sidebar")
        assert config.get_tmux_layout() == "sidebar" and opened


class TestSidebarConfig:
    def test_defaults(self):
        from overcode import config
        assert config.get_tmux_layout() == "stacked"
        assert config.get_tmux_sidebar_width() == config.SIDEBAR_WIDTH_DEFAULT

    def test_width_is_kept_in_range(self):
        from overcode import config
        config.set_tmux_sidebar_width(3)
        assert config.get_tmux_sidebar_width() == config.SIDEBAR_WIDTH_RANGE[0]
        config.set_tmux_sidebar_width(999)
        assert config.get_tmux_sidebar_width() == config.SIDEBAR_WIDTH_RANGE[1]

    def test_bad_values_fall_back(self, monkeypatch):
        from overcode import config
        values = {"tmux.layout": "diagonal", "tmux.sidebar_width": "wide"}
        monkeypatch.setattr(config, "_get_config_value", lambda key, default=None: values.get(key, default))
        assert config.get_tmux_layout() == "stacked"
        assert config.get_tmux_sidebar_width() == config.SIDEBAR_WIDTH_DEFAULT


class TestRelaunchSwitchesCallerClient:
    """`overcode tmux` re-run from inside tmux while the split is healthy.

    The caller's client must be switched to the split window whenever its
    TTY is known and is not one of the split window's own panes, regardless
    of whether another real client is already attached to ``overcode``.
    """

    SPLIT_PANE_TTYS = ["/dev/pts/20", "/dev/pts/21"]  # top monitor, nested bottom

    def _run(self, monkeypatch, *, caller_tty: str, clients: list[str],
             terminal_features: str = "xterm*:clipboard\n"):
        calls: list[tuple[str, ...]] = []
        printed: list[str] = []

        def fake_tmux(*args, **_kw):
            calls.append(args)
            return MagicMock(returncode=0)

        def fake_tmux_output(*args):
            if args[0] == "list-panes":
                return "\n".join(self.SPLIT_PANE_TTYS) + "\n"
            if args[0] == "list-clients":
                return "\n".join(clients) + ("\n" if clients else "")
            if args[0] == "display-message":
                return caller_tty
            if args[:3] == ("show", "-gv", "terminal-features"):
                return terminal_features
            raise AssertionError(f"unexpected _tmux_output{args}")

        monkeypatch.setenv("TMUX", "/tmp/tmux-1000/default,1,0")
        monkeypatch.setattr(split_mod, "_tmux", fake_tmux)
        monkeypatch.setattr(split_mod, "_tmux_output", fake_tmux_output)
        monkeypatch.setattr(split_mod, "_setup_linked_session", lambda s: "oc-view-agents")
        monkeypatch.setattr(split_mod, "_setup_keybindings", lambda **_kw: None)
        monkeypatch.setattr(split_mod, "_get_first_agent_window", lambda s: None)
        monkeypatch.setattr(split_mod, "_find_overcode_cmd", lambda: "overcode")
        monkeypatch.setattr(split_mod, "_find_existing_split_window", lambda s: "@7")
        monkeypatch.setattr(split_mod, "_is_split_window_healthy", lambda w: True)
        monkeypatch.setattr(split_mod, "_unzoom_split_window", lambda s: None)
        monkeypatch.setattr(split_mod, "_split_layout_of", lambda s: self.split_layout)
        monkeypatch.setattr(split_mod, "get_pane_base_index", lambda: 0)
        monkeypatch.setattr(split_mod.time, "sleep", lambda _s: None)

        split_mod._tmux_layout_locked("agents", 33, printed.append)
        return calls, printed

    split_layout = "stacked"

    @staticmethod
    def _switches(calls):
        return [c for c in calls if c[0] == "switch-client"]

    @staticmethod
    def _respawns(calls):
        return [c for c in calls if c[0] == "respawn-pane"]

    def test_caller_on_other_window_of_overcode_is_switched(self, monkeypatch):
        # A real client (the caller) is already on the overcode session, plus
        # the nested bottom-pane client. Caller must still be moved to the
        # split *window*.
        calls, printed = self._run(
            monkeypatch,
            caller_tty="/dev/pts/13\n",
            clients=["/dev/pts/13", "/dev/pts/21"],
        )
        assert self._switches(calls) == [
            ("switch-client", "-c", "/dev/pts/13", "-t", "overcode:overcode-tmux"),
        ]
        assert len(self._respawns(calls)) == 1
        assert any("Switched to existing" in p for p in printed)

    def test_caller_from_agents_session_is_switched(self, monkeypatch):
        # No real client on overcode yet (only the nested one).
        calls, _ = self._run(
            monkeypatch,
            caller_tty="/dev/pts/13",
            clients=["/dev/pts/21"],
        )
        assert self._switches(calls) == [
            ("switch-client", "-c", "/dev/pts/13", "-t", "overcode:overcode-tmux"),
        ]

    def test_caller_inside_nested_pane_is_left_alone(self, monkeypatch):
        # Caller's client TTY is the bottom pane's TTY — switching it would
        # nest overcode inside itself (#387).
        calls, _ = self._run(
            monkeypatch,
            caller_tty="/dev/pts/21",
            clients=["/dev/pts/13", "/dev/pts/21"],
        )
        assert self._switches(calls) == []
        assert len(self._respawns(calls)) == 1

    def test_split_of_the_other_layout_is_rebuilt(self, monkeypatch):
        # tmux.layout says stacked; the running split is a sidebar (#564)
        self.split_layout = "sidebar"
        calls, printed = self._run(monkeypatch, caller_tty="/dev/pts/13", clients=[])
        assert ("kill-window", "-t", "@7") in calls
        assert any("Rebuilding" in p and "stacked" in p for p in printed)

    def test_unknown_client_without_real_client_prints_hint(self, monkeypatch):
        calls, printed = self._run(monkeypatch, caller_tty="", clients=["/dev/pts/21"])
        assert self._switches(calls) == []
        assert self._respawns(calls) == []
        assert any("switch-client -t overcode" in p for p in printed)

    @staticmethod
    def _sync_appends(calls):
        return [c for c in calls if c[:3] == ("set", "-as", "terminal-features")]

    def test_sync_feature_appended_when_missing(self, monkeypatch):
        calls, _ = self._run(monkeypatch, caller_tty="/dev/pts/13", clients=[])
        assert self._sync_appends(calls) == [("set", "-as", "terminal-features", ",*:sync")]

    def test_sync_feature_not_appended_again(self, monkeypatch):
        # `set -as` adds a new array entry on every call; re-running
        # `overcode tmux` must not pile up duplicate *:sync entries.
        calls, _ = self._run(
            monkeypatch, caller_tty="/dev/pts/13", clients=[],
            terminal_features="xterm*:clipboard\n*:sync\n",
        )
        assert self._sync_appends(calls) == []


class TestFitWindow:
    """Selecting an agent fits its window to the bottom pane, never the TUI's own size."""

    def test_fit_goes_through_the_bottom_pane_resize(self):
        from types import SimpleNamespace
        from overcode.tui_split import make_split

        app = MagicMock()
        app.size = SimpleNamespace(width=200, height=10)  # the TUI's top pane
        split = make_split(app, "agents-linked")
        split._tmux = MagicMock()
        widget = SimpleNamespace(session=SimpleNamespace(
            is_remote=False, source_ssh=None, name="a", tmux_window="a-1234"))
        split.fit_window(widget)
        app._resize_agent_windows_async.assert_called_once_with(["a-1234"])
        split._tmux.resize_window.assert_not_called()
