"""Zivo Browser's errors, under the names the wrappers catch: `Error` and `TimeoutError`."""

from __future__ import annotations

import builtins


class BrowserError(Exception):
    """Anything Zivo Browser refuses or cannot do."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message

    def __str__(self) -> str:
        return self.message


class BrowserTimeoutError(BrowserError):
    """A wait ran out: an element never appeared, a page never loaded."""


class CommandTimeoutError(BrowserTimeoutError, builtins.TimeoutError):
    """Firefox did not answer one command in time - busy, not broken.

    Both a BrowserError (what the wrappers catch) and the built-in TimeoutError
    (what code around a timed send already catches). It used to surface as a
    bare built-in TimeoutError that no BrowserError handler saw: on a loaded
    two-core server one slow in-page read escaped the locator's own retry,
    and Flow's job layer read it as "Flow did not finish the video in time"
    40 s into a render (lab server, 2026-10-31).
    """


TimeoutError = BrowserTimeoutError  # noqa: A001 - the name callers import
Error = BrowserError
