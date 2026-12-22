"""Small, dependency-free terminal styling for installer output."""

from __future__ import annotations

import errno
import os
import sys
from contextlib import suppress
from typing import TextIO

_STYLES = {
    "stage": "\033[1;36m",
    "command": "\033[2m",
    "success": "\033[1;32m",
    "warning": "\033[33m",
    "error": "\033[1;31m",
}
_RESET = "\033[0m"
# A reader that ended, and a terminal that hung up: nobody is left to tell.
_GONE = (errno.EPIPE, errno.EIO)
# Why output that somebody may still read was lost, for example a full disk.
_lost: list[str] = []


def paint(text: str, kind: str, *, fd: int = 1) -> str:
    """Return restrained ANSI styling when the selected stream is a terminal."""
    style = _STYLES.get(kind)
    if (
        style is None
        or not os.isatty(fd)
        or "NO_COLOR" in os.environ
        or os.environ.get("TERM") == "dumb"
    ):
        return text
    return f"{style}{text}{_RESET}"


def emit(text: str, stream: TextIO | None = None) -> None:
    """Print a line. A closed pipe or a hung-up terminal is not a failure.

    What the installer does never depends on being watched: the command log
    and the record hold the same facts, and a signal is what stops it.
    """
    stream = stream or sys.stdout
    try:
        print(text, file=stream, flush=True)
    except OSError as error:
        _silence(stream, error)


def settle_output(stream: TextIO | None) -> None:
    """Flush what plain prints left buffered, so that exit cannot fail on it."""
    if stream is None:
        return
    try:
        stream.flush()
    except OSError as error:
        _silence(stream, error)


def take_lost_output() -> str | None:
    """Why output was lost since the last call, if not to a reader that left."""
    reason = _lost[0] if _lost else None
    _lost.clear()
    return reason


def _silence(stream: TextIO, error: OSError) -> None:
    """Send the rest of a dead stream, its unwritten buffer too, to /dev/null."""
    if error.errno not in _GONE:
        _lost.append(error.strerror or str(error))
    with suppress(OSError, ValueError):
        null = os.open(os.devnull, os.O_WRONLY)
        try:
            os.dup2(null, stream.fileno())
        finally:
            os.close(null)


def features_label(semantic: bool, garden: bool) -> str:
    """One operator-facing feature summary shared by status, listing and summaries."""
    label = "Attic plus semantic search" if semantic else "Attic only"
    if garden:
        label += "; Garden"
    return label
