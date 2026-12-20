"""The browser engine: a stock Firefox driven over WebDriver BiDi, with Playwright's method names.

No Playwright, no Node driver and no patched browser: one WebSocket to the
remote agent compiled into every Firefox. Extracted from the super-claude
gateway, where it drove signed-in accounts on sites that score bots.
"""

from .context import EngineContext, launch_persistent_context, engine_binary

BrowserContext = EngineContext  # the name the wrappers type their context with
from .errors import Error, BrowserError, BrowserTimeoutError, TimeoutError  # noqa: A004
from .page import Locator, Page

__all__ = [
    "BrowserContext", "Error", "Locator", "EngineContext", "BrowserError", "BrowserTimeoutError", "Page", "TimeoutError",
    "launch_persistent_context", "engine_binary",
]
