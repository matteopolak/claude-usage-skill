"""Guarantee a modern-enough interpreter before anything else is imported.

This module runs *before* we know which Python we are on, so it must stay
parseable and runnable all the way back to Python 3.8. Keep it boring: no
f-string ``=`` specifiers, no walrus in comprehensions, no ``match``, no
``X | Y`` outside of quoted annotations.

The rest of the package targets 3.11+ (``datetime.UTC``, ``StrEnum``,
``fromisoformat`` accepting a ``Z`` suffix, ``slots=True`` dataclasses). If the
interpreter that launched us is older, we re-exec into a newer one rather than
failing later with a confusing ``ValueError`` deep inside a timestamp parse.
"""

import os
import shutil
import sys

MIN_VERSION = (3, 11)

# Newest first — we want the best available, not merely an adequate one.
_CANDIDATE_NAMES = ("python3.14", "python3.13", "python3.12", "python3.11")

# Directories worth checking even when they are absent from PATH. Homebrew's
# bin is the common case on macOS: python3.14 is installed but /opt/homebrew/bin
# never made it into the shell's PATH, so `python3` still resolves to the
# ancient /usr/bin/python3.
_EXTRA_DIRS = ("/opt/homebrew/bin", "/usr/local/bin", "/opt/local/bin")

# Set before re-exec so a misconfigured interpreter cannot loop forever.
_GUARD_ENV = "CLAUDE_USAGE_REEXEC_GUARD"

_TOO_OLD_EXIT = 1


def _version_string():
    return "%d.%d.%d" % sys.version_info[:3]


def find_modern_interpreter():
    """Return a path to a >=3.11 interpreter, or None."""
    for name in _CANDIDATE_NAMES:
        found = shutil.which(name)
        if found:
            return found
        for directory in _EXTRA_DIRS:
            candidate = os.path.join(directory, name)
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return candidate
    return None


def _die_too_old():
    sys.stderr.write(
        "claude-usage requires Python %d.%d or newer (running %s).\n\n"
        "No suitable interpreter was found. Install one with:\n"
        "    brew install python@3.13\n\n"
        "If Homebrew Python is already installed, its bin directory is probably\n"
        "missing from PATH. Add this to your shell profile:\n"
        '    export PATH="/opt/homebrew/bin:$PATH"\n'
        % (MIN_VERSION[0], MIN_VERSION[1], _version_string())
    )
    raise SystemExit(_TOO_OLD_EXIT)


def require_modern_python():
    """Re-exec into a newer interpreter when necessary. Returns on success."""
    if sys.version_info >= MIN_VERSION:
        return

    if os.environ.get(_GUARD_ENV):
        # We already re-exec'd once and still landed somewhere too old.
        _die_too_old()

    interpreter = find_modern_interpreter()
    if interpreter is None:
        _die_too_old()

    env = dict(os.environ)
    env[_GUARD_ENV] = "1"
    # sys.argv is [script, *args]; prepend the interpreter to build argv.
    os.execve(interpreter, [interpreter] + sys.argv, env)


require_modern_python()
