"""Shared conventions for Zivo tools: annotations and error handling.

Every tool returns compact text (or text plus an image), says in its
description when to use it, and fails with a `ToolError` whose message tells
Claude what to do next instead of a stack trace.
"""

from __future__ import annotations

import functools
import logging
from collections.abc import Awaitable, Callable

from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations

log = logging.getLogger(__name__)

READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=False)
READ_ONLY_WEB = ToolAnnotations(read_only_hint=True, open_world_hint=True)
LOCAL = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False)
LOCAL_RISKY = ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=False)
ACTS = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=True)
ACTS_RISKY = ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=True)


def friendly_errors[**P, R](fn: Callable[P, Awaitable[R]]) -> Callable[P, Awaitable[R]]:
    """Expected failures (`ToolError`, `LookupError`, `ValueError`) pass through as their message; anything else is logged."""

    @functools.wraps(fn)
    async def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        try:
            return await fn(*args, **kwargs)
        except ToolError:
            raise
        except (LookupError, ValueError, PermissionError) as exc:
            raise ToolError(str(exc).strip("'\"")) from exc
        except Exception as exc:
            log.exception("tool %s failed", fn.__name__)
            raise ToolError(f"{type(exc).__name__}: {exc}") from exc

    return wrapper


def human_size(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} GB"
