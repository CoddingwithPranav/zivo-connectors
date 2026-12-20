"""A virtual screen for Firefox so the live view can stream it: Xvfb plus x11vnc, kept running.

Turned on with ZIVO_BROWSER_DISPLAY=xvfb (the container does this). Firefox then
runs headed, full-screen (kiosk) on that screen - which also looks less like a
bot than --headless - and x11vnc serves it on 127.0.0.1:5900 for the bridge.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import shutil
from pathlib import Path

log = logging.getLogger(__name__)


class Display:
    def __init__(self, number: int = 99, width: int = 1280, height: int = 900, vnc_port: int = 5900) -> None:
        self.number = number
        self.width = width
        self.height = height
        self.vnc_port = vnc_port
        self._xvfb: asyncio.subprocess.Process | None = None
        self._vnc: asyncio.subprocess.Process | None = None
        self._watch: asyncio.Task[None] | None = None

    @property
    def name(self) -> str:
        return f":{self.number}"

    @staticmethod
    def available() -> bool:
        return bool(shutil.which("Xvfb") and shutil.which("x11vnc"))

    async def start(self) -> None:
        if not self.available():
            raise RuntimeError("ZIVO_BROWSER_DISPLAY=xvfb needs Xvfb and x11vnc installed")
        await self._start_xvfb()
        await self._start_vnc()
        os.environ["DISPLAY"] = self.name
        os.environ["ZIVO_BROWSER_KIOSK"] = "1"
        self._watch = asyncio.create_task(self._watchdog())
        log.info("display %s (%dx%d) with VNC on 127.0.0.1:%d", self.name, self.width, self.height, self.vnc_port)

    async def _start_xvfb(self) -> None:
        socket = Path(f"/tmp/.X11-unix/X{self.number}")
        self._xvfb = await asyncio.create_subprocess_exec(
            "Xvfb", self.name, "-screen", "0", f"{self.width}x{self.height}x24", "-nolisten", "tcp", "-ac",
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )  # fmt: skip
        for _ in range(100):
            if socket.exists():
                return
            await asyncio.sleep(0.05)
        raise RuntimeError("Xvfb did not start")

    async def _start_vnc(self) -> None:
        self._vnc = await asyncio.create_subprocess_exec(
            "x11vnc", "-display", self.name, "-localhost", "-rfbport", str(self.vnc_port), "-shared", "-forever",
            "-nopw", "-quiet", "-noxdamage", "-cursor", "arrow",
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )  # fmt: skip
        for _ in range(100):
            with contextlib.suppress(OSError):
                _, writer = await asyncio.open_connection("127.0.0.1", self.vnc_port)
                writer.close()
                return
            await asyncio.sleep(0.05)
        raise RuntimeError("x11vnc did not start")

    async def _watchdog(self) -> None:
        while True:
            await asyncio.sleep(5)
            try:
                if self._xvfb is None or self._xvfb.returncode is not None:
                    log.warning("Xvfb exited; restarting it")
                    await self._start_xvfb()
                if self._vnc is None or self._vnc.returncode is not None:
                    log.warning("x11vnc exited; restarting it")
                    await self._start_vnc()
            except Exception:
                log.exception("could not restart the display")

    async def stop(self) -> None:
        if self._watch:
            self._watch.cancel()
        for proc in (self._vnc, self._xvfb):
            if proc and proc.returncode is None:
                proc.terminate()
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(proc.wait(), 5)
