"""
`overcode tmux` — tmux-native split layout.

Creates (or re-attaches to) a tmux window with two panes:
  - Top pane: the overcode TUI (`overcode monitor --sync-target <linked>`)
  - Bottom pane: linked tmux session showing the focused agent's terminal

Navigating agents in the TUI switches the linked session's window, so the
bottom pane follows. This is the only TUI layout: `overcode` and
`overcode monitor` open it too (open_split).
Tab toggles focus between the nav (top) and terminal (bottom) panes.

Idempotent: running `overcode tmux` again will switch to the existing
split window rather than creating a duplicate.

Global tmux side effects
~~~~~~~~~~~~~~~~~~~~~~~~
This command installs keybindings in tmux's root key table and sets
some global server options. All keybindings are scoped with if-shell
checks so they only activate inside the ``overcode-tmux`` window and
pass through normally elsewhere. However, custom user bindings for the
same keys (Tab, PageUp/PageDown, WheelUp/WheelDown, M-j, M-k) in the
root table will be overridden. Global options set: ``focus-events on``
and ``terminal-features *:sync``.

Use ``overcode tmux --uninstall`` to remove all overcode keybindings
and restore tmux defaults.
"""

import os
import subprocess
import time
from pathlib import Path
from typing import Annotated, Optional

import typer
from rich import print as rprint

from ._shared import app, SessionOption
from ..tmux_utils import _build_tmux_cmd, get_pane_base_index


def _setup_lock_path() -> Path:
    """The lockfile serialising `overcode tmux` setups."""
    from ..paths import overcode_dir
    return overcode_dir() / "tmux-setup.lock"


def _acquire_setup_lock() -> bool:
    """Acquire an exclusive lock to prevent concurrent `overcode tmux` runs.

    Uses a lockfile in the overcode directory. Returns True if lock acquired,
    False if another instance is already setting up.
    """
    lock_path = _setup_lock_path()
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        # O_CREAT | O_EXCL: atomic create-if-not-exists
        fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(fd, str(os.getpid()).encode())
        os.close(fd)
        return True
    except FileExistsError:
        # Check if the holding process is still alive (stale lock)
        try:
            pid = int(lock_path.read_text().strip())
            os.kill(pid, 0)  # signal 0 = check if alive
            return False  # Process is alive — genuine lock
        except (ValueError, ProcessLookupError, PermissionError, OSError):
            # Stale lock — remove and retry
            lock_path.unlink(missing_ok=True)
            try:
                fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(fd, str(os.getpid()).encode())
                os.close(fd)
                return True
            except FileExistsError:
                return False  # Another process beat us


def _release_setup_lock() -> None:
    """Release the setup lock, but only if this process still owns it.

    Release is ownership-aware because it can legitimately run twice: once in
    `_exec_tmux_attach` just before exec, and again from the outer `finally:`
    in `_tmux_layout` if that exec raises. Between the two, another
    `overcode tmux` may have acquired the lock; unlinking unconditionally
    would delete *its* lock and let a third invocation run setup concurrently.
    """
    lock_path = _setup_lock_path()
    try:
        holder = lock_path.read_text().strip()
    except FileNotFoundError:
        return  # already released, or never acquired
    if holder == str(os.getpid()):
        lock_path.unlink(missing_ok=True)


def _exec_tmux_attach(oc_session: str) -> None:
    """Release the setup lock, then replace this process with `tmux attach`.

    `os.execvp` never returns, so any `finally:` that would normally release
    the lock is skipped. Worse, the PID recorded in the lock file becomes the
    long-lived tmux client, so the stale-lock check treats it as a genuine
    holder for as long as the client stays attached and every later
    `overcode tmux` is refused. Always go through this helper to exec.

    If exec itself fails, the caller's `finally:` releases again; that is
    safe because `_release_setup_lock` only removes a lock this PID owns.
    """
    from ..tmux_utils import _build_tmux_cmd

    _release_setup_lock()
    _cmd = [*_build_tmux_cmd(), "attach-session", "-t", oc_session]
    os.execvp("tmux", _cmd)


def _find_overcode_cmd() -> str:
    """Find the overcode command to use in spawned tmux panes.

    Locates the `overcode` binary in the same venv as this package.
    Falls back to `overcode` on PATH.
    """
    import shutil
    from pathlib import Path

    # Find the venv bin dir: walk up from this file to find bin/overcode
    pkg_file = Path(__file__).resolve()
    for ancestor in pkg_file.parents:
        candidate = ancestor / "bin" / "overcode"
        if candidate.is_file():
            return str(candidate)
        # Also check .venv/bin/overcode (for src-layout projects)
        candidate = ancestor / ".venv" / "bin" / "overcode"
        if candidate.is_file():
            return str(candidate)

    # Fallback: whatever is on PATH
    return shutil.which("overcode") or "overcode"


# The split lives in its own session, in one window: SESSION:WINDOW
SPLIT_SESSION_NAME = "overcode"
SPLIT_WINDOW_NAME = "overcode-tmux"
LINKED_SESSION_PREFIX = "oc-view"

# Choices for the pane-toggle key (displayed label → tmux key name)
TOGGLE_KEY_CHOICES: list[tuple[str, str]] = [
    ("Tab", "Tab"),
    ("Ctrl+]", "C-]"),
    ("Ctrl+Space", "C-Space"),
    ("§ (section)", "§"),
    ("` (backtick)", "`"),
]
DEFAULT_TOGGLE_KEY = "Tab"


def run_toggle_key_picker(current_key: str | None) -> str | None:
    """Run the interactive toggle-key picker.

    Prints choices, reads input, applies via change_toggle_key (reinstalling
    keybindings if needed). Returns the chosen tmux key name, or None if cancelled.
    """
    rprint("\n[bold]overcode tmux[/bold] — choose a key to toggle between panes:\n")
    for i, (label, _tmux_key) in enumerate(TOGGLE_KEY_CHOICES, 1):
        tags = []
        if _tmux_key == DEFAULT_TOGGLE_KEY:
            tags.append("default")
        if current_key and _tmux_key == current_key:
            tags.append("current")
        tag = f" [dim]({', '.join(tags)})[/dim]" if tags else ""
        rprint(f"  [cyan]{i}[/cyan]) {label}{tag}")
    rprint("")
    try:
        choice = input("  Choice [1]: ").strip()
    except (EOFError, KeyboardInterrupt):
        rprint("")
        return None
    if choice == "":
        idx = 0
    elif choice.isdigit() and 1 <= int(choice) <= len(TOGGLE_KEY_CHOICES):
        idx = int(choice) - 1
    else:
        rprint("[dim]Invalid choice — using default (Tab).[/dim]")
        idx = 0
    chosen_label, chosen_key = TOGGLE_KEY_CHOICES[idx]
    reinstalled = change_toggle_key(chosen_key)
    rprint(f"\n  Saved [cyan]{chosen_label}[/cyan] as toggle key in ~/.overcode/config.yaml")
    if reinstalled:
        rprint("  [dim]Re-installed tmux keybindings with new toggle key.[/dim]\n")
    else:
        rprint("  [dim]Run 'overcode tmux' to install keybindings.[/dim]\n")
    return chosen_key


def change_toggle_key(new_key: str, linked_session: str = "") -> bool:
    """Change the toggle key in config and reinstall keybindings if present.

    Returns True if tmux keybindings were reinstalled, False if only config was saved.
    """
    from ..config import set_tmux_toggle_key

    had_bindings = _are_keybindings_installed()
    if had_bindings:
        _remove_keybindings()
    set_tmux_toggle_key(new_key)
    if had_bindings:
        _setup_keybindings(linked_session=linked_session, toggle_key=new_key)
    return had_bindings


def _linked_session_name(agents_session: str) -> str:
    """Name for the linked session used by the bottom pane."""
    return f"{LINKED_SESSION_PREFIX}-{agents_session}"


# A wedged tmux server never answers; `overcode tmux` is how a person
# recovers, so it must fail rather than hang with them
SPLIT_TMUX_TIMEOUT_SECONDS = 10.0


def _tmux(*args: str, capture: bool = True) -> subprocess.CompletedProcess:
    """Run a tmux command on overcode's server (``OVERCODE_TMUX_SOCKET``, if set)."""
    cmd = [*_build_tmux_cmd(), *args]
    try:
        return subprocess.run(cmd, capture_output=capture, text=True,
                              timeout=SPLIT_TMUX_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(
            cmd, 1, "", f"tmux did not answer in {SPLIT_TMUX_TIMEOUT_SECONDS:g}s: {' '.join(args[:2])}")


def _bottom_pane_command(linked: str) -> str:
    """The split's bottom pane: a nested attach to the linked session.

    $TMUX is unset because tmux refuses to attach from inside a session, so
    overcode's server is named explicitly: without $TMUX a bare tmux reaches
    the default server, not the OVERCODE_TMUX_SOCKET one the agents live on.
    """
    import shlex

    attach = shlex.join([*_build_tmux_cmd(), "attach-session", "-t", linked])
    return f"sh -c {shlex.quote('unset TMUX; exec ' + attach)}"


def _tmux_check(*args: str) -> bool:
    """Run a tmux command and return whether it succeeded."""
    return _tmux(*args).returncode == 0


def _tmux_output(*args: str) -> str:
    """Run a tmux command and return stdout, stripped."""
    return _tmux(*args).stdout.strip()


def _setup_linked_session(agents_session: str) -> str:
    """Create (or reuse) a linked session for the bottom pane.

    Returns the linked session name.
    """
    linked = _linked_session_name(agents_session)

    # Check if linked session already exists
    if _tmux_check("has-session", "-t", linked):
        _guard_linked_session(linked)
        return linked

    # Create linked session sharing the agents window group
    result = _tmux(
        "new-session", "-d", "-s", linked, "-t", agents_session,
    )
    if result.returncode != 0:
        raise typer.Exit(1)

    # Strip chrome from linked session, generous scrollback.
    # window-size smallest: shared windows size to the nested client's
    # viewport, preventing re-wrapping jitter from wider stale sizes.
    _tmux("set", "-t", linked, "status", "off")
    _tmux("set", "-t", linked, "history-limit", "50000")

    # Resize shared windows to match the nested client and keep them
    # in sync when the terminal is resized. window-size smallest alone
    # doesn't reliably trigger resizes for linked session window groups,
    # so we use a client-resized hook to force it.
    _tmux(
        "set-hook", "-t", linked, "client-resized",
        "run-shell 'for w in $(tmux list-windows -t " + linked +
        " -F \"#{window_id}\"); do tmux resize-window -t $w -A 2>/dev/null; done'",
    )
    # Also resize now for any stale sizes
    result = _tmux("list-windows", "-t", linked, "-F", "#{window_id}")
    if result.returncode == 0:
        for win_id in result.stdout.strip().splitlines():
            _tmux("resize-window", "-t", win_id, "-A")

    _guard_linked_session(linked)
    return linked


def _guard_linked_session(linked: str) -> None:
    """Never let the linked session show the split window (#565).

    If the split window ends up in the agents group (a manual link-window
    or move-window), selecting it in the linked session makes the bottom
    pane's nested client display itself. A scroll key in that pane is then
    sent to itself forever and the tmux server grows until it is OOM-killed,
    taking every agent with it. The hook steps straight back off it.
    Installed on every run, not only at creation, so older linked sessions
    get it too.
    """
    _tmux(
        "set-hook", "-t", linked, "session-window-changed",
        f"if-shell -F '#{{==:#{{window_name}},{SPLIT_WINDOW_NAME}}}' 'last-window'",
    )


def _evict_split_window_from_group(agents_session: str) -> None:
    """Take a split window out of the agents session group (#565).

    It belongs only in the ``overcode`` session. Linked into the agents
    group as well, it is unlinked there; moved there outright, it is killed
    and the layout below builds a fresh one.
    """
    result = _tmux(
        "list-windows", "-t", agents_session,
        "-F", "#{window_name} #{window_id} #{window_index}",
    )
    if result.returncode != 0:
        return
    ours = _find_existing_split_window(SPLIT_SESSION_NAME)
    for line in result.stdout.strip().splitlines():
        parts = line.split()
        if len(parts) != 3 or parts[0] != SPLIT_WINDOW_NAME:
            continue
        _name, window_id, index = parts
        if window_id == ours:
            _tmux("unlink-window", "-t", f"{agents_session}:{index}")
        else:
            _tmux("kill-window", "-t", window_id)


def _are_keybindings_installed() -> bool:
    """Check if overcode keybindings are already installed."""
    # Check for our M-j binding as a sentinel — look for the exact
    # send-keys target rather than a substring match on the window name,
    # to avoid false positives from unrelated bindings (#384).
    result = _tmux("list-keys", "-T", "root")
    if result.returncode != 0:
        return False
    return f"send-keys -t overcode:{SPLIT_WINDOW_NAME}." in result.stdout


def _remove_keybindings() -> None:
    """Remove all overcode keybindings from tmux's root key table."""
    from ..config import get_tmux_toggle_key

    toggle_key = get_tmux_toggle_key() or DEFAULT_TOGGLE_KEY
    keys = [toggle_key, "M-j", "M-k", "M-b", "PPage", "NPage", "WheelUpPane", "WheelDownPane"]
    # Also unbind Tab if toggle_key changed away from it (stale binding)
    if toggle_key != "Tab":
        keys.append("Tab")
    for key in keys:
        _tmux("unbind-key", "-n", key)
    # Restore tmux defaults for mouse scroll
    _tmux(
        "bind-key", "-n", "WheelUpPane",
        "if-shell", "-F", "#{||:#{pane_in_mode},#{mouse_any_flag}}",
        "send-keys -M", "copy-mode -e",
    )


def _setup_keybindings(linked_session: str = "", toggle_key: str = "") -> None:
    """Set up split-window keybindings (toggle key, PageUp/PageDown, etc.).

    Uses -n (root table) bindings scoped to the split window via
    if-shell checking the current window name. Outside the split
    window, keys pass through normally.

    Args:
        linked_session: Name of the linked tmux session for scrollback bindings.
        toggle_key: tmux key name for pane toggle (default from config or "Tab").
    """
    if not toggle_key:
        from ..config import get_tmux_toggle_key
        toggle_key = get_tmux_toggle_key() or DEFAULT_TOGGLE_KEY

    # Toggle key switches focus between panes, but only in our split window.
    # Note: -F must be a separate argument from the format string.
    _tmux(
        "bind-key", "-n", toggle_key,
        "if-shell", "-F",
        f"#{{==:#{{window_name}},{SPLIT_WINDOW_NAME}}}",
        "select-pane -t :.+",  # cycle to next pane (toggles between 2)
        f"send-keys {toggle_key}",  # pass key through in other windows
    )
    # --- Agent navigation from the bottom (terminal) pane ---
    # Option+J / Option+K (Meta+j/k) cycle agents by sending j/k
    # to the monitor pane, which navigates and syncs the terminal.
    _base = get_pane_base_index()
    _in_bottom = (
        f"#{{&&:#{{==:#{{window_name}},{SPLIT_WINDOW_NAME}}},"
        f"#{{!=:#{{pane_index}},{_base}}}}}"
    )
    _tmux(
        "bind-key", "-n", "M-j",
        "if-shell", "-F", _in_bottom,
        f"send-keys -t overcode:{SPLIT_WINDOW_NAME}.{_base} j",
        "send-keys M-j",
    )
    _tmux(
        "bind-key", "-n", "M-k",
        "if-shell", "-F", _in_bottom,
        f"send-keys -t overcode:{SPLIT_WINDOW_NAME}.{_base} k",
        "send-keys M-k",
    )
    # Option+B: navigate to bell (next agent needing attention)
    _tmux(
        "bind-key", "-n", "M-b",
        "if-shell", "-F", _in_bottom,
        f"send-keys -t overcode:{SPLIT_WINDOW_NAME}.{_base} b",
        "send-keys M-b",
    )

    # --- Scrollback for the nested tmux in the bottom pane ---
    # The bottom pane runs a nested tmux client. The outer tmux
    # intercepts the prefix key, so copy-mode can't be entered
    # normally.
    #
    # For local agents: use `copy-mode -t` to directly enter copy mode
    # in the inner session via the tmux API (the linked session shares
    # the actual agent panes, so scrollback is real).
    #
    # For SSH proxy windows (name starts with "ssh:"): the linked
    # session pane is an SSH+tmux-attach client whose local scrollback
    # is just rendering frames. Instead, forward PageUp/scroll through
    # to the remote tmux which has the actual agent scrollback.
    if linked_session:
        # PageUp: enter copy mode + scroll up, but only when in the
        # bottom pane (pane_index != base) of the split window.
        # Top pane (Textual TUI) and other windows get normal PageUp.
        #
        # For SSH proxy windows: forward PageUp through the SSH pane
        # so the *remote* tmux enters copy mode (the local proxy pane
        # has no real scrollback — just rendered inner-tmux frames).
        # For local agents: enter copy mode directly on the linked
        # session which shares the real agent pane.
        #
        # Detection uses the @is_ssh_proxy window option (set by
        # create_ssh_proxy_window) via a shell-based if-shell — this
        # avoids tmux format expansion issues in stored bindings.
        _ssh_check = (
            f"tmux show-window-option -t {linked_session} -v @is_ssh_proxy "
            "2>/dev/null | grep -q on"
        )
        # Not every backend leaves its transcript in tmux's scrollback.
        # Claude Code draws inline, so tmux history holds the trace and
        # copy mode is the way to review it. opencode (and other
        # full-screen TUIs) run on the alternate screen — tmux keeps no
        # history for it — and scroll their own message list, asking
        # tmux for mouse events to do so. Forcing such a pane into copy
        # mode shows an empty, frozen buffer and swallows input until
        # something cancels the mode. So the local branches below first
        # ask the linked session's active pane whether its program owns
        # scrolling (`alternate_on` / `mouse_any_flag`, the same signals
        # tmux's own default WheelUpPane binding consults) and, if so,
        # hand the gesture to the program instead of to copy mode.
        #
        # The pass-through is prefixed with `copy-mode -q` so a pane
        # that was already stuck in copy mode (a scroll before these
        # bindings were installed, or a stray prefix-[) is released
        # first — `alternate_on` stays true inside copy mode, while
        # `mouse_any_flag` reports the copy-mode screen and drops to 0.
        # `-q` is a no-op outside a mode, unlike `send-keys -X cancel`,
        # which errors and paints the status line (#454).
        _pane_owns_screen = (
            "#{||:#{alternate_on},#{mouse_any_flag}}"
        )
        _release = f"copy-mode -q -t {linked_session}"
        _tmux(
            "bind-key", "-n", "PPage",
            "if-shell", "-F",
            f"#{{&&:#{{==:#{{window_name}},{SPLIT_WINDOW_NAME}}},#{{!=:#{{pane_index}},{_base}}}}}",
            # SSH proxy: send prefix + PPage so the REMOTE tmux enters
            # copy mode (the remote's root-table PPage is overridden by
            # overcode, but prefix PPage still maps to copy-mode -u).
            # Local: full-screen program → deliver PPage to it (opencode
            # maps PageUp to messages_page_up); otherwise enter copy mode
            # directly on the linked session.
            f'if-shell "{_ssh_check}" '
            f'"send-keys -t {linked_session} C-b ; '
            f'send-keys -t {linked_session} PPage" '
            f'"if-shell -t {linked_session} -F \'{_pane_owns_screen}\''
            f' \'{_release} ; send-keys -t {linked_session} PPage\''
            f' \'copy-mode -t {linked_session} -u\'"',
            "send-keys PPage",
        )
        # PageDown in the inner session's copy mode
        # (send-keys works for both local and SSH proxy — for local it
        # controls copy mode, for SSH proxy it forwards to remote tmux)
        _tmux(
            "bind-key", "-n", "NPage",
            "if-shell", "-F",
            f"#{{&&:#{{==:#{{window_name}},{SPLIT_WINDOW_NAME}}},#{{!=:#{{pane_index}},{_base}}}}}",
            f"send-keys -t {linked_session} NPage",
            "send-keys NPage",
        )
        # Mouse scroll: redirect to inner tmux copy mode.
        # Without this, scrolling enters copy mode in the outer pane
        # which has no scrollback (just rendered inner tmux frames).
        #
        # For local agents: enter copy mode in the inner session then
        # send scroll commands — unless the program owns its screen (see
        # `_pane_owns_screen`), in which case `send-keys -M` passes the
        # mouse event through to the nested tmux client. That client is
        # on this same server, so the event re-enters this root table;
        # its window is the agent's, not the split window, so it falls
        # to the default branch below, whose `mouse_any_flag` test hands
        # the wheel to the program (opencode scrolls its transcript).
        # For SSH proxies: forward mouse events to the remote tmux
        # through the pane.
        _in_bottom = (
            f"#{{&&:#{{==:#{{window_name}},{SPLIT_WINDOW_NAME}}},"
            f"#{{!=:#{{pane_index}},{_base}}}}}"
        )
        _tmux(
            "bind-key", "-n", "WheelUpPane",
            "if-shell", "-F", _in_bottom,
            # SSH proxy: send prefix+PPage to enter copy mode on remote
            # (no-op if already in copy mode, then PPage scrolls up).
            # Local: program owns screen → pass the mouse event through;
            # otherwise enter copy mode + scroll up directly.
            f'if-shell "{_ssh_check}" '
            f'"send-keys -t {linked_session} C-b ; '
            f'send-keys -t {linked_session} PPage" '
            f'"if-shell -t {linked_session} -F \'{_pane_owns_screen}\''
            f' \'{_release} ; send-keys -M\''
            f' \'copy-mode -t {linked_session} -e ; '
            f'send-keys -t {linked_session} -X -N 3 scroll-up\'"',
            # Default behaviour for other contexts
            "if-shell -F '#{||:#{pane_in_mode},#{mouse_any_flag}}' "
            "'send-keys -M' 'copy-mode -e'",
        )
        # Wheel-down on the bottom pane. We want to mirror wheel-up's
        # 3-lines-per-tick rate while still exiting cleanly when the user
        # scrolls back to the bottom.
        #
        # `send-keys -X -N 3 scroll-down` only works inside copy mode; out
        # of copy mode it errors with "not in a mode" and tmux paints the
        # status line, leaving the client looking frozen (#454). So for
        # the local branch we gate on the linked session's pane: in copy
        # mode over real scrollback (not alternate screen) → scroll-down
        # 3 lines (matches wheel-up); otherwise → release any copy mode
        # and `send-keys -M`, which passes the wheel to the nested
        # client. A program that asked for mouse events (opencode)
        # scrolls its own transcript; one that didn't (Claude Code,
        # already at the bottom) never sees it — tmux drops mouse events
        # for panes without a mouse mode, so it's as harmless as the
        # plain NPage keystroke this branch used to send.
        #
        # SSH proxy branch keeps the unconditional NPage: we can't
        # observe the remote tmux's mode from here, and NPage is safe in
        # both states (page-down in remote copy mode, passthrough
        # otherwise).
        _tmux(
            "bind-key", "-n", "WheelDownPane",
            "if-shell", "-F", _in_bottom,
            f'if-shell "{_ssh_check}" '
            f'"send-keys -t {linked_session} NPage" '
            f'"if-shell -t {linked_session} -F '
            f'\'#{{&&:#{{pane_in_mode}},#{{==:#{{alternate_on}},0}}}}\''
            f' \'send-keys -t {linked_session} -X -N 3 scroll-down\''
            f' \'{_release} ; send-keys -M\'"',
            "send-keys -M",
        )


def _get_first_agent_window(agents_session: str) -> str | None:
    """Get the name of the first agent window, if any."""
    result = _tmux(
        "list-windows", "-t", agents_session, "-F", "#{window_name}",
    )
    if result.returncode != 0 or not result.stdout.strip():
        return None
    return result.stdout.strip().splitlines()[0]


def _hold_wrapper(launch_cmd: str, relaunch_cmd: str) -> str:
    """Wrap the monitor command so the pane survives the TUI exiting.

    Pressing ``q`` in the TUI exits the viewer process (freeing the CPU it
    spends rendering) rather than detaching the tmux client. Without this
    wrapper the pane's command would then end and tmux would close the pane,
    collapsing the split. Instead we run the monitor and, when it exits, hold
    the pane at a one-key relaunch prompt — idle cost is a shell blocked on
    ``read`` (~0% CPU). The monitor daemon is a separate process and keeps
    collecting stats throughout.

    ``launch_cmd`` runs first (may include ``--restart``); ``relaunch_cmd``
    omits ``--restart`` so returning to the view doesn't needlessly bounce the
    daemon. tmux runs the returned string via ``sh -c``; it contains only
    single-quoted literals (no single quotes in the overcode commands), so the
    quoting stays flat.
    """
    msg = (
        "\\n  overcode monitor stopped (daemon still running)."
        "\\n  Press Enter to relaunch, or Ctrl-C to close this pane... "
    )
    return (
        f"{launch_cmd}; "
        f"while :; do printf '{msg}'; read _ || exit 0; {relaunch_cmd}; done"
    )


def _is_split_window_healthy(window_id: str) -> bool:
    """Check that the split window has 2 panes with the expected processes.

    Returns False if the monitor pane died (leaving a bare shell) or
    the window lost a pane entirely.
    """
    result = _tmux(
        "list-panes", "-t", window_id,
        "-F", "#{pane_current_command}\t#{pane_start_command}",
    )
    if result.returncode != 0:
        return False
    panes = result.stdout.strip().splitlines()
    if len(panes) != 2:
        return False
    top_cur, _, top_start = panes[0].partition("\t")
    # The monitor pane is launched via _hold_wrapper, whose wrapping shell is
    # reported as pane_current_command even while the monitor runs (or holds at
    # the relaunch prompt) — so a bare shell name no longer means it died.
    # Trust the pane's start command: if it's our monitor launch, the pane is
    # ours. A dead pane instead shows up as the pane-count check above.
    if "monitor --session" in top_start:
        return True
    # Legacy / unwrapped launch: fall back to the old "bare shell = dead" check.
    if top_cur.strip() in {"zsh", "bash", "sh", "fish"}:
        return False
    return True


def _kill_split_window(window_id: str) -> None:
    """Kill a stale split window so it can be recreated."""
    _tmux("kill-window", "-t", window_id)


def _unzoom_split_window(oc_session: str) -> None:
    """Clear a leftover pane zoom on the split window so both panes show.

    The TUI zooms its pane to hide the bottom terminal while a dialog or
    sister view is open (``tui.py`` ``_dialog_will_open``). If the monitor
    exits or is killed while zoomed — ``q`` from a dialog, a crash, or the
    ``respawn-pane -k`` relaunch below — tmux keeps the zoom, and the
    relaunched split shows only the monitor: the integrated terminal pane is
    still there but hidden. ``resize-pane -Z`` toggles, so only run it when
    the window really is zoomed.
    """
    target = f"{oc_session}:{SPLIT_WINDOW_NAME}"
    zoomed = _tmux_output("display-message", "-p", "-t", target, "#{window_zoomed_flag}")
    if zoomed == "1":
        _tmux("resize-pane", "-Z", "-t", target)


def _split_layout_of(oc_session: str) -> str:
    """The shape the split window has now: "sidebar" when the monitor pane
    reaches the window's bottom (the agent is beside it), else "stacked"."""
    at_bottom = _tmux_output(
        "display-message", "-p", "-t", f"{oc_session}:{SPLIT_WINDOW_NAME}.{get_pane_base_index()}",
        "#{pane_at_bottom}",
    )
    return "sidebar" if at_bottom == "1" else "stacked"


def _split_agent_pane(layout: str, ratio: int, attach_cmd: str) -> subprocess.CompletedProcess:
    """Add the agent pane to the split window: below the monitor (stacked,
    the monitor keeps ``ratio`` percent of the height) or beside it
    (sidebar, the monitor keeps tmux.sidebar_width columns, #564)."""
    target = f"{SPLIT_SESSION_NAME}:{SPLIT_WINDOW_NAME}"
    if layout != "sidebar":
        return _tmux("split-window", "-v", "-t", target, "-l", f"{100 - ratio}%", attach_cmd)
    result = _tmux("split-window", "-h", "-t", target, attach_cmd)
    if result.returncode == 0:
        from ..config import get_tmux_sidebar_width
        pin_sidebar_width(get_tmux_sidebar_width())
    return result


def pin_sidebar_width(width: int) -> None:
    """Hold the sidebar at ``width`` columns. tmux shares a terminal resize
    out between the panes, which would squash or widen the slim monitor
    pane: the split window's window-resized hook puts it back each time
    (client-resized fires before the window has its new size)."""
    window = f"{SPLIT_SESSION_NAME}:{SPLIT_WINDOW_NAME}"
    pane = f"{window}.{get_pane_base_index()}"
    _tmux("set-hook", "-w", "-t", window, "window-resized",
          f"resize-pane -t {pane} -x {width}")
    _tmux("resize-pane", "-t", pane, "-x", str(width))


def _find_existing_split_window(tmux_session: str) -> str | None:
    """Find the split window in a tmux session, if it exists.

    Returns the window ID (e.g. '@3') or None.
    """
    result = _tmux(
        "list-windows", "-t", tmux_session,
        "-F", "#{window_name} #{window_id}",
    )
    if result.returncode != 0:
        return None
    for line in result.stdout.strip().splitlines():
        parts = line.split(None, 1)
        if len(parts) == 2 and parts[0] == SPLIT_WINDOW_NAME:
            return parts[1]
    return None


def _find_existing_split_window_any_session() -> tuple[str, str] | None:
    """Find the split window across all tmux sessions.

    Returns (session_name, window_id) or None.
    """
    result = _tmux(
        "list-windows", "-a",
        "-F", "#{session_name} #{window_name} #{window_id}",
    )
    if result.returncode != 0:
        return None
    for line in result.stdout.strip().splitlines():
        parts = line.split(None, 2)
        if len(parts) == 3 and parts[1] == SPLIT_WINDOW_NAME:
            return (parts[0], parts[2])
    return None


RATIO_CYCLE = [25, 33, 50]  # Percentages to cycle through for top pane


@app.command("tmux-resize", hidden=True)
def tmux_resize():
    """Cycle the split ratio (internal, called by R keybinding)."""
    target = f"overcode:{SPLIT_WINDOW_NAME}"
    # Get current top pane height and window height
    info = _tmux_output(
        "display-message", "-t", target,
        "-p", "#{pane_height}:#{window_height}",
    )
    if not info or ":" not in info:
        return
    try:
        pane_h, win_h = info.split(":")
        current_pct = round(int(pane_h) / int(win_h) * 100)
    except (ValueError, ZeroDivisionError):
        return

    # Find the next ratio in the cycle
    next_ratio = RATIO_CYCLE[0]
    for i, r in enumerate(RATIO_CYCLE):
        if current_pct <= r + 3:  # within 3% tolerance
            next_ratio = RATIO_CYCLE[(i + 1) % len(RATIO_CYCLE)]
            break

    # Apply the new ratio
    new_height = max(int(int(info.split(":")[1]) * next_ratio / 100), 5)
    _tmux("resize-pane", "-t", f"{target}.{get_pane_base_index()}", "-y", str(new_height))


@app.command("tmux")
def tmux_layout(
    session: SessionOption = "agents",
    ratio: Annotated[
        int, typer.Option("--ratio", "-r", help="Percentage of height for the monitor pane (top)")
    ] = 25,
    layout: Annotated[
        Optional[str], typer.Option(
            "--layout",
            help="stacked: monitor on top, agent below. sidebar: a slim monitor on the "
                 "left (tmux.sidebar_width columns), agent on the right. Saved as tmux.layout.")
    ] = None,
    uninstall: Annotated[
        bool, typer.Option("--uninstall", help="Remove overcode tmux keybindings and exit")
    ] = False,
    restart: Annotated[
        bool, typer.Option("--restart", help="Restart the monitor daemon and API server on launch")
    ] = False,
    yes: Annotated[
        bool, typer.Option("--yes", "-y", help="Skip the first-run confirmation prompt")
    ] = False,
):
    """Open the tmux split layout: monitor on top, agent terminal on bottom.

    Creates the layout if it doesn't exist, or switches to it if it does.
    The top pane runs the overcode TUI, driving the bottom pane. The bottom
    pane shows the focused agent's terminal natively — full speed, full
    color, full scrollback.

    Navigation: use j/k in the top pane to browse agents. The bottom pane
    follows automatically. Press Tab to toggle focus between panes.
    When the bottom pane has focus, all keys go directly to the agent's
    terminal.

    This command installs keybindings in tmux's global root key table.
    All bindings are scoped to the overcode-tmux window and pass through
    normally elsewhere, but they do override any custom user bindings for
    the same keys. Use --uninstall to remove them.
    """
    # --- Uninstall mode ---
    if uninstall:
        removed_anything = False

        if _are_keybindings_installed():
            _remove_keybindings()
            rprint("[green]Keybindings removed.[/green]")
            removed_anything = True

        # Kill the split window and overcode session
        existing = _find_existing_split_window_any_session()
        if existing:
            sess, win_id = existing
            _tmux("kill-window", "-t", win_id)
            # If the session is now empty, kill it too
            result = _tmux("list-windows", "-t", sess)
            if result.returncode != 0 or not result.stdout.strip():
                _tmux("kill-session", "-t", sess)
                rprint(f"[green]Killed session '{sess}'.[/green]")
            else:
                rprint(f"[green]Killed split window in '{sess}'.[/green]")
            removed_anything = True

        # Kill any linked sessions (oc-view-*)
        result = _tmux("list-sessions", "-F", "#{session_name}")
        if result.returncode == 0:
            for sess_name in result.stdout.strip().splitlines():
                if sess_name.startswith(LINKED_SESSION_PREFIX + "-"):
                    _tmux("kill-session", "-t", sess_name)
                    rprint(f"[green]Killed linked session '{sess_name}'.[/green]")
                    removed_anything = True

        if not removed_anything:
            rprint("[dim]No overcode tmux state found.[/dim]")

        rprint("")
        rprint("[dim]Note: global tmux options (focus-events on, terminal-features *:sync)")
        rprint("are left in place as they are generally harmless. To remove them:[/dim]")
        rprint("  tmux set -g focus-events off")
        rprint("  tmux set -g terminal-features ''")
        return

    if layout is not None:
        from ..config import TMUX_LAYOUTS, set_tmux_layout
        if layout not in TMUX_LAYOUTS:
            rprint(f"[red]Unknown layout '{layout}': one of {', '.join(TMUX_LAYOUTS)}[/red]")
            raise typer.Exit(1)
        set_tmux_layout(layout)

    open_split(session, ratio, restart=restart, yes=yes)


def open_split(session: str = "agents", ratio: int = 25, *, restart: bool = False,
               yes: bool = False, monitor_args: str = "") -> None:
    """Create or switch to the split (the body of `overcode tmux`).

    Also what `overcode` with no command and `overcode monitor` run.
    monitor_args: extra flags for the monitor pane (e.g. ``--jobs``).
    """
    # 0.5 data waiting to be converted: explain, suggest a backup, ask first
    from ..upgrade_consent import confirm_or_exit
    confirm_or_exit(rprint, assume_yes=yes)

    # Create agents session if it doesn't exist (#397)
    if not _tmux_check("has-session", "-t", session):
        rprint(f"[dim]Creating tmux session '{session}'...[/dim]")
        _tmux("new-session", "-d", "-s", session)

    # --- Toggle key selection (runs if not yet configured) ---
    from ..config import get_tmux_toggle_key, set_tmux_toggle_key

    configured_key = get_tmux_toggle_key()

    if not yes and not configured_key:
        run_toggle_key_picker(current_key=None)
    elif not configured_key:
        # --yes passed but no key configured: save the default silently
        set_tmux_toggle_key(DEFAULT_TOGGLE_KEY)

    # --- First-run keybinding confirmation ---
    if not yes and not _are_keybindings_installed():
        toggle_key = get_tmux_toggle_key() or DEFAULT_TOGGLE_KEY
        chosen_label = next(
            (label for label, k in TOGGLE_KEY_CHOICES if k == toggle_key),
            toggle_key,
        )

        rprint("[bold]overcode tmux[/bold] will install keybindings in tmux's global root key table:\n")
        rprint(f"  [cyan]{chosen_label}[/cyan]{'  ' if len(chosen_label) < 8 else ' '}Toggle monitor/terminal pane focus")
        rprint("  [cyan]Option+J/K[/cyan]   Cycle agents from terminal pane")
        rprint("  [cyan]PageUp/Down[/cyan]  Scrollback in nested terminal")
        rprint("  [cyan]WheelUp/Down[/cyan] Mouse scroll in nested terminal")
        rprint("\n  All bindings are scoped to the [bold]overcode-tmux[/bold] window and")
        rprint("  pass through normally elsewhere. Custom bindings for these")
        rprint("  keys in the root table will be overridden.\n")
        rprint("  Global options set: [dim]focus-events on, terminal-features *:sync[/dim]")
        rprint("  Run [dim]overcode tmux --uninstall[/dim] to remove.\n")
        try:
            confirm = input("  Proceed? [Y/n] ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            rprint("")
            raise typer.Exit(0)
        if confirm and confirm != "y":
            rprint("[dim]Aborted.[/dim]")
            raise typer.Exit(0)
        rprint("")

    # Prevent concurrent `overcode tmux` invocations from racing
    if not _acquire_setup_lock():
        rprint("[yellow]Another `overcode tmux` is already setting up. Try again in a moment.[/yellow]")
        raise typer.Exit(1)

    try:
        _tmux_layout_locked(session, ratio, rprint, restart=restart, monitor_args=monitor_args)
    finally:
        _release_setup_lock()


def _tmux_layout_locked(session: str, ratio: int, rprint, *, restart: bool = False,
                        monitor_args: str = "") -> None:
    """Create or re-attach to the tmux split layout. Called under setup lock."""
    in_tmux = os.environ.get("TMUX")

    _tmux("set", "-g", "focus-events", "on")
    # Enable synchronized output (DEC mode 2026) — batches screen updates
    # so the terminal renders them atomically, preventing mid-redraw tearing.
    # `set -as` appends a new array entry on every call, so only add it once.
    if "*:sync" not in _tmux_output("show", "-gv", "terminal-features"):
        _tmux("set", "-as", "terminal-features", ",*:sync")

    # Create (or find) the linked session for the bottom pane
    linked = _setup_linked_session(session)
    _evict_split_window_from_group(session)

    # Always ensure keybindings are set up (idempotent, needs linked session name)
    _setup_keybindings(linked_session=linked)

    # Select a window in the linked session (first agent, or whatever's current)
    first_window = _get_first_agent_window(session)
    if first_window:
        _tmux("select-window", "-t", f"{linked}:={first_window}")

    # --- Check if split window already exists ---

    # --- The split layout always lives in a dedicated "overcode" session ---
    # This is critical: if the split window were inside the "agents" session,
    # the monitor's tmux sync (which switches windows on the linked session)
    # would also navigate the outer window away from the split view.
    oc_session = SPLIT_SESSION_NAME

    # Build the monitor command early — needed for both fresh creation
    # and respawning the top pane on relaunch.
    overcode_cmd = _find_overcode_cmd()
    monitor_cmd = f"{overcode_cmd} monitor --session {session} --sync-target {linked}"
    if monitor_args:
        monitor_cmd += f" {monitor_args}"
    relaunch_cmd = monitor_cmd  # without --restart, for in-pane relaunch
    if restart:
        monitor_cmd += " --restart"
    # Pressing `q` in the TUI exits the viewer process (freeing CPU) instead of
    # just detaching; wrap the launch so the pane holds at a one-key relaunch
    # prompt rather than collapsing the split. The monitor daemon is a separate
    # process and keeps collecting stats regardless.
    monitor_cmd = _hold_wrapper(monitor_cmd, relaunch_cmd)

    from ..config import get_tmux_layout
    layout = get_tmux_layout()

    # Check if the split window already exists in the overcode session
    existing = _find_existing_split_window(oc_session)
    if existing:
        # A split of the other shape (tmux.layout changed) is rebuilt like a
        # stale one. Unzoomed first: a zoomed monitor reaches the bottom.
        healthy = _is_split_window_healthy(existing)
        if healthy:
            _unzoom_split_window(oc_session)
            healthy = _split_layout_of(oc_session) == layout
        if healthy:
            # Whatever path we take below, the relaunch must show both panes;
            # a zoom left behind by the previous monitor would hide the
            # bottom terminal pane.
            _unzoom_split_window(oc_session)
            if in_tmux:
                # Move the caller's own client to the split window — but
                # never the bottom pane's nested client. Switching that one
                # from oc-view-agents to overcode creates a recursive display
                # that collapses the window.
                #
                # Detect nested clients by comparing client TTYs against
                # pane TTYs (#387). A nested tmux client's TTY matches one
                # of the pane TTYs. Every pane on the server, not only the
                # split window's: a nested client left showing another
                # window is just as recursive (#565).
                pane_ttys = {
                    tty.strip()
                    for tty in _tmux_output(
                        "list-panes", "-a", "-F", "#{pane_tty}",
                    ).splitlines()
                    if tty.strip()
                }
                oc_clients = _tmux_output(
                    "list-clients", "-t", oc_session,
                    "-F", "#{client_tty}",
                )
                has_real_client = any(
                    tty.strip() not in pane_ttys
                    for tty in oc_clients.splitlines()
                    if tty.strip()
                )
                client_tty = _tmux_output(
                    "display-message", "-p", "#{client_tty}",
                ).strip()
                if client_tty and client_tty not in pane_ttys:
                    # The caller may already be attached to the overcode
                    # session but sitting on another window (e.g. an agent
                    # window opened there), so always target the split
                    # window explicitly rather than just the session.
                    _tmux("switch-client", "-c", client_tty,
                          "-t", f"{oc_session}:{SPLIT_WINDOW_NAME}")
                elif client_tty:
                    # Caller is inside the nested bottom pane — it's already
                    # looking at the split; leave the client alone.
                    pass
                elif not has_real_client:
                    # Can't determine client — tell user how to get there
                    rprint("[green]Split layout is running.[/green] Switch to it with:")
                    rprint(f"  tmux switch-client -t {oc_session}")
                    return
            else:
                # Respawn before attach — exec replaces this process
                _tmux("respawn-pane", "-k",
                      "-t", f"{oc_session}:{SPLIT_WINDOW_NAME}.{get_pane_base_index()}",
                      monitor_cmd)
                rprint(f"[green]Attaching to existing {SPLIT_WINDOW_NAME} window (monitor restarted)...[/green]")
                time.sleep(0.2)
                _exec_tmux_attach(oc_session)
            # Always restart the monitor so code changes take effect
            _tmux("respawn-pane", "-k",
                  "-t", f"{oc_session}:{SPLIT_WINDOW_NAME}.{get_pane_base_index()}",
                  monitor_cmd)
            rprint(f"[green]Switched to existing {SPLIT_WINDOW_NAME} window (monitor restarted)[/green]")
            return
        else:
            # Monitor died, or the layout changed — kill the window and
            # recreate. Switch the client back to agents first, because
            # killing the only window in the overcode session destroys it
            # and would detach the client.
            rprint(f"[yellow]Rebuilding the {SPLIT_WINDOW_NAME} window ({layout} layout)...[/yellow]")
            if in_tmux:
                client_tty = _tmux_output("display-message", "-p", "#{client_tty}")
                if client_tty:
                    _tmux("switch-client", "-c", client_tty, "-t", session)
                else:
                    _tmux("switch-client", "-t", session)
            _kill_split_window(existing)
            # Also kill the overcode + linked sessions so they're cleanly recreated
            _tmux("kill-session", "-t", oc_session)
            _tmux("kill-session", "-t", linked)
            # Re-setup linked session (was killed above)
            linked = _setup_linked_session(session)
            if first_window:
                _tmux("select-window", "-t", f"{linked}:={first_window}")

    # --- Create the split layout ---

    attach_cmd = _bottom_pane_command(linked)

    # If an "overcode" session exists but has no split window, it might be:
    # (a) a stale session from a previous overcode run, or
    # (b) a user's own session that happens to share the name.
    # Only kill it if it has exactly one window (likely stale from us).
    # If it has multiple windows, add our split window to it instead.
    if _tmux_check("has-session", "-t", oc_session):
        existing = _find_existing_split_window(oc_session)
        if not existing:
            win_count = _tmux_output(
                "list-windows", "-t", oc_session, "-F", "#{window_id}",
            )
            if win_count.count("\n") == 0 and win_count.strip():
                # Single window — safe to assume it's a stale overcode session
                _tmux("kill-session", "-t", oc_session)
            # If multiple windows, leave it alone — we'll add our window to it

    need_new_session = not _tmux_check("has-session", "-t", oc_session)

    if in_tmux:
        # --- Inside tmux ---
        # Get the actual client dimensions so we create the session at
        # the right size. Creating detached at a wrong size and then
        # switch-client causes pane collapse.
        size_str = _tmux_output("display-message", "-p", "#{client_width}x#{client_height}")
        try:
            w, h = size_str.split("x")
            client_width, client_height = int(w), int(h)
        except (ValueError, AttributeError):
            client_width, client_height = 200, 50

        if need_new_session:
            result = _tmux(
                "new-session", "-d", "-s", oc_session,
                "-n", SPLIT_WINDOW_NAME,
                "-x", str(client_width), "-y", str(client_height),
                monitor_cmd,
            )
            if result.returncode != 0:
                rprint(f"[red]Failed to create session: {result.stderr}[/red]")
                raise typer.Exit(1)
        else:
            # Session exists but no split window — add one
            result = _tmux(
                "new-window", "-t", oc_session,
                "-n", SPLIT_WINDOW_NAME, "-P", "-F", "#{pane_id}",
                monitor_cmd,
            )
            if result.returncode != 0:
                rprint(f"[red]Failed to create split window: {result.stderr}[/red]")
                raise typer.Exit(1)

        # No status bar — the Textual TUI has its own header.
        # detach-on-destroy off: if the session dies, move the client
        # to another session instead of detaching the user's terminal.
        # window-size largest: the bottom pane's nested tmux creates a
        # small client on this session; "largest" ensures the real
        # terminal (the largest client) always determines window size.
        _tmux("set", "-t", oc_session, "status", "off")
        _tmux("set", "-t", oc_session, "detach-on-destroy", "off")
        _tmux("set", "-t", oc_session, "window-size", "largest")

        # Identify the current client explicitly so switch-client
        # doesn't accidentally target the bottom pane's nested client.
        client_tty = _tmux_output("display-message", "-p", "#{client_tty}")

        # Switch the client BEFORE splitting. This ensures:
        # 1. The window resizes to the real client terminal size
        # 2. The split-window creates panes at the correct dimensions
        if client_tty:
            _tmux("switch-client", "-c", client_tty,
                  "-t", f"{oc_session}:{SPLIT_WINDOW_NAME}")
        else:
            _tmux("switch-client", "-t", f"{oc_session}:{SPLIT_WINDOW_NAME}")

        # Split for bottom pane (client is now viewing this window at
        # the correct size, so pane heights will be correct)
        result = _split_agent_pane(layout, ratio, attach_cmd)
        if result.returncode != 0:
            rprint(f"[red]Failed to create bottom pane: {result.stderr}[/red]")
            raise typer.Exit(1)

        # Focus top pane
        _tmux("select-pane", "-t", f"{oc_session}:{SPLIT_WINDOW_NAME}.{get_pane_base_index()}")

        rprint("[green]Split layout ready.[/green] Tab toggles panes.")

    else:
        # --- Outside tmux: create detached, split, then attach ---
        if need_new_session:
            # Use actual terminal size (fall back to 200x50 if unavailable)
            try:
                term_size = os.get_terminal_size()
                term_x, term_y = str(term_size.columns), str(term_size.lines)
            except OSError:
                term_x, term_y = "200", "50"
            result = _tmux(
                "new-session", "-d", "-s", oc_session,
                "-n", SPLIT_WINDOW_NAME,
                "-x", term_x, "-y", term_y,
                monitor_cmd,
            )
            if result.returncode != 0:
                rprint(f"[red]Failed to create session: {result.stderr}[/red]")
                raise typer.Exit(1)
        else:
            result = _tmux(
                "new-window", "-t", oc_session,
                "-n", SPLIT_WINDOW_NAME, "-P", "-F", "#{pane_id}",
                monitor_cmd,
            )
            if result.returncode != 0:
                rprint(f"[red]Failed to create split window: {result.stderr}[/red]")
                raise typer.Exit(1)

        # No status bar — the Textual TUI has its own header
        _tmux("set", "-t", oc_session, "status", "off")
        _tmux("set", "-t", oc_session, "detach-on-destroy", "off")
        _tmux("set", "-t", oc_session, "window-size", "largest")

        # Split for bottom pane
        _split_agent_pane(layout, ratio, attach_cmd)

        # Focus top pane
        _tmux("select-pane", "-t", f"{oc_session}:{SPLIT_WINDOW_NAME}.{get_pane_base_index()}")

        # Attach to the session (replaces this process)
        rprint("[green]Attaching to split layout...[/green]")
        time.sleep(0.2)
        _exec_tmux_attach(oc_session)
