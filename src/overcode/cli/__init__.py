"""
CLI interface for Overcode using Typer.

This package was split from a single cli.py module. All public names
are re-exported here for backward compatibility.
"""

# Import shared state (apps, options, utilities) — must come first
from ._shared import app, main_callback, _parse_duration, SessionOption  # noqa: F401

# Re-export for backward compat (tests patch overcode.cli.AgentLauncher)
from ..launcher import AgentLauncher  # noqa: F401

# Import submodules to register their commands with the Typer apps
from . import agent  # noqa: F401
from . import budget  # noqa: F401
from . import spend  # noqa: F401
from . import gateway  # noqa: F401
from . import hooks  # noqa: F401
from . import skills  # noqa: F401
from . import skill_profiles  # noqa: F401
from . import perms  # noqa: F401
from . import monitoring  # noqa: F401
from . import quota  # noqa: F401
from . import daemon  # noqa: F401
from . import sister  # noqa: F401
from . import config  # noqa: F401
from . import models  # noqa: F401
from . import split  # noqa: F401
from . import jobs  # noqa: F401
from . import shells  # noqa: F401
from . import wrappers  # noqa: F401
from . import doctor  # noqa: F401
from . import parallelism  # noqa: F401
from . import tags  # noqa: F401
from . import focal  # noqa: F401
from . import activity  # noqa: F401
from . import view  # noqa: F401
from . import lifecycle  # noqa: F401
from . import keys  # noqa: F401
from . import naming  # noqa: F401
from . import trip  # noqa: F401
from . import archive  # noqa: F401


def main():
    """Main entry point for the CLI."""
    from ..paths import mark_entry_point

    mark_entry_point()
    app()


if __name__ == "__main__":
    main()
