"""What Zivo Browser switches off: every Firefox feature the gateway never uses.

Written into each profile's `user.js` before launch, so a profile can never
drift back to the defaults. Grouped by why it is off; anything a site can
observe (WebGL, canvas, fonts, the user agent) stays stock, because Google's
reCAPTCHA scores the browser and a missing API reads as a bot.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

# One content process per browser (fission gave a Flow browser ~7, ~700 MB on
# lab server, 2026-10-03), no prelaunched spare, and the remote agent on BiDi only.
PROCESS_PREFS: dict[str, Any] = {
    "fission.autostart": False,
    "fission.webContentIsolationStrategy": 0,
    "dom.ipc.processCount": 1,
    "dom.ipc.processCount.webIsolated": 1,
    "dom.ipc.processPrelaunch.enabled": False,
    "dom.ipc.keepProcessesAlive.web": 0,
    "browser.tabs.remote.separatePrivilegedContentProcess": False,
    "browser.tabs.remote.separatePrivilegedMozillaWebContentProcess": False,
    # Fewer helper processes: media is blocked (nothing to decode out of
    # process), and networking and utilities run in the parent. Measured
    # 7 -> 4 processes, ~50 MB less, 2026-10-31.
    "network.process.enabled": False,
    "network.http.network_access_on_socket_process.enabled": False,
    "media.rdd-process.enabled": False,
    "media.utility-process.enabled": False,
    "dom.ipc.forkserver.enable": False,
    # Built-in extensions run in the parent rather than a process of their own:
    # one process and ~27 MB less (measured on one core, 2026-10-31). Nothing a
    # page can observe; there are no system add-ons left to isolate (install.py).
    "extensions.webextensions.remote": False,
    "remote.active-protocols": 1,  # 1 = WebDriver BiDi only, no CDP
    "remote.prefs.recommended": True,
}

# Memory: small in-memory caches, nothing on disk (the lab server's disk is the scarce
# one), no back/forward page cache, no session store churn.
MEMORY_PREFS: dict[str, Any] = {
    "browser.cache.disk.enable": False,
    "browser.cache.disk.smart_size.enabled": False,
    "browser.cache.memory.enable": True,
    "browser.cache.offline.enable": False,
    "media.memory_cache_max_size": 16384,
    "browser.sessionhistory.max_total_viewers": 0,
    "browser.sessionhistory.max_entries": 5,
    "browser.sessionstore.max_tabs_undo": 0,
    "browser.sessionstore.max_windows_undo": 0,
    "browser.sessionstore.resume_from_crash": False,
    "browser.sessionstore.interval": 3_600_000,
    "browser.sessionstore.restore_on_demand": True,
    "image.mem.decode_bytes_at_a_time": 65536,
    "javascript.options.mem.high_water_mark": 64,
    "browser.low_commit_space_threshold_mb": 400,
}

# Background services that phone home or run timers: none of it is the page's.
BACKGROUND_PREFS: dict[str, Any] = {
    "app.update.enabled": False,
    "app.update.auto": False,
    "app.update.service.enabled": False,
    "app.normandy.enabled": False,
    "app.shield.optoutstudies.enabled": False,
    "datareporting.healthreport.uploadEnabled": False,
    "datareporting.policy.dataSubmissionEnabled": False,
    "toolkit.telemetry.enabled": False,
    "toolkit.telemetry.unified": False,
    "toolkit.telemetry.archive.enabled": False,
    "browser.ping-centre.telemetry": False,
    "browser.newtabpage.enabled": False,
    "browser.newtabpage.activity-stream.feeds.telemetry": False,
    "browser.newtabpage.activity-stream.feeds.topsites": False,
    "browser.newtabpage.activity-stream.feeds.section.topstories": False,
    "browser.startup.page": 0,
    "browser.startup.homepage": "about:blank",
    "browser.startup.homepage_override.mstone": "ignore",
    "startup.homepage_welcome_url": "",
    "startup.homepage_welcome_url.additional": "",
    "browser.aboutwelcome.enabled": False,
    "browser.shell.checkDefaultBrowser": False,
    "browser.safebrowsing.malware.enabled": False,
    "browser.safebrowsing.phishing.enabled": False,
    "browser.safebrowsing.downloads.enabled": False,
    "browser.safebrowsing.blockedURIs.enabled": False,
    "browser.safebrowsing.provider.google4.updateURL": "",
    "browser.safebrowsing.provider.mozilla.updateURL": "",
    "extensions.update.enabled": False,
    "extensions.getAddons.cache.enabled": False,
    "extensions.pocket.enabled": False,
    "extensions.screenshots.disabled": True,
    "extensions.formautofill.addresses.enabled": False,
    "extensions.formautofill.creditCards.enabled": False,
    "identity.fxaccounts.enabled": False,
    "services.sync.engine.addons": False,
    "network.captive-portal-service.enabled": False,
    "network.connectivity-service.enabled": False,
    "network.prefetch-next": False,
    "network.dns.disablePrefetch": True,
    "network.predictor.enabled": False,
    "browser.search.suggest.enabled": False,
    "browser.urlbar.suggest.searches": False,
    "browser.urlbar.speculativeConnect.enabled": False,
    "browser.places.speculativeConnect.enabled": False,
    "browser.discovery.enabled": False,
    "browser.region.update.enabled": False,
    "geo.enabled": False,
    "dom.push.enabled": False,
    "dom.webnotifications.enabled": False,
    "signon.rememberSignons": False,
    "signon.autofillForms": False,
    "accessibility.force_disabled": 1,
    "layout.spellcheckDefault": 0,
    "media.gmp-manager.updateEnabled": False,
    "media.gmp-gmpopenh264.enabled": False,
    "browser.download.manager.addToRecentDocs": False,
    "browser.download.useDownloadDir": True,
    "browser.download.always_ask_before_handling_new_types": False,
    "browser.tabs.warnOnClose": False,
    "browser.warnOnQuit": False,
    "dom.disable_beforeunload": True,
    "toolkit.cosmeticAnimations.enabled": False,
    "ui.prefersReducedMotion": 1,
}

# Media is where a Flow render's ~1.5 cores went: the grid's preview tiles
# decoding. Nothing is played on purpose; finished files are fetched over HTTP.
MEDIA_PREFS: dict[str, Any] = {
    "media.autoplay.default": 5,  # block audible and inaudible
    "media.autoplay.blocking_policy": 2,
    "media.preload.default": 0,
    "media.preload.auto": 0,
    "media.videocontrols.picture-in-picture.enabled": False,
    "media.navigator.enabled": False,
    "media.webspeech.synth.enabled": False,
    "dom.gamepad.enabled": False,
    "dom.vr.enabled": False,
}


# For a browser a person watches (the live view): video decoders run in their own
# processes again (with them off, VP9 and AV1 report unsupported and YouTube cannot
# play), and a click may start playback. Audible autoplay stays blocked, so pages
# Claude merely visits do not spend the CPU playing video.
PLAYBACK_PREFS: dict[str, Any] = {
    "media.rdd-process.enabled": True,
    "media.utility-process.enabled": True,
    "media.autoplay.default": 1,  # block audible autoplay only
    "media.autoplay.blocking_policy": 0,  # any click on the page counts as permission
}

# Measured 2026-10-31, four accounts on Wikipedia → YouTube → GitHub pinned to
# two cores: 24.7 s / 378 MB an account before, 20.5 s / 360 MB after. Code is
# compiled later (a page's one-off scripts never reach the optimiser), heaps
# grow more slowly between collections, and the image and memory caches are
# small: a page we drive is read once, not scrolled back through.
PERFORMANCE_PREFS: dict[str, Any] = {
    "javascript.options.baselinejit.threshold": 200,
    "javascript.options.ion.threshold": 5000,
    "javascript.options.mem.gc_high_frequency_heap_growth_max": 150,
    "javascript.options.mem.gc_low_frequency_heap_growth": 120,
    "browser.cache.memory.capacity": 8192,
    "image.mem.surfacecache.max_size_kb": 16384,
    # The services that no page needs and that run in the main process.
    "browser.translations.enable": False,
    "browser.ml.enable": False,
    "browser.urlbar.quicksuggest.enabled": False,
    "browser.newtabpage.activity-stream.enabled": False,
    "browser.pagethumbnails.capturing_disabled": True,
    "extensions.webcompat-reporter.enabled": False,
    "extensions.formautofill.enabled": False,
    "extensions.experiments.enabled": False,
    "browser.startup.preXulSkeletonUI": False,
    "places.history.enabled": False,  # no history, no bookmarks database growth
    "browser.bookmarks.max_backups": 0,
    "browser.tabs.unloadOnLowMemory": True,
}


# CPU, measured 2026-10-31: two idle accounts on YouTube and GitHub, two cores,
# 14.3 % of a core at Firefox's defaults, 8.4 % with these. The page is painted
# 30 times a second rather than 60 (a battery-saving laptop does the same, so it
# reads as a person's machine), animated images play once, offscreen
# animations and iframes are throttled, and canvas stays on the CPU path a
# headless browser has anyway.
CPU_PREFS: dict[str, Any] = {
    # Firefox's own strict tracking protection, the setting privacy-minded
    # people switch on: ad and analytics scripts never run. Measured in the
    # gateway container with Flow + ChatGPT open: idle 0.126 -> 0.101 cores.
    "browser.contentblocking.category": "strict",
    "privacy.trackingprotection.enabled": True,
    "privacy.trackingprotection.socialtracking.enabled": True,
    "privacy.trackingprotection.cryptomining.enabled": True,
    "layout.frame_rate": 30,
    "layout.throttled_frame_rate": 1,
    "dom.animations.offscreen-throttling": True,
    "image.animation_mode": "once",
    "gfx.canvas.accelerated": False,
}


# Paint rate. 15 loaded Flow + ChatGPT in 0.8 s against 1.2 s at 30, but a page
# can time its own repaints and 15 is rare on a person's machine: raise it on
# one Flow account first and watch for flags before the rest.
FRAME_RATE_ENV = "ZIVO_BROWSER_FRAME_RATE"


def engine_prefs(*, block_media: bool = True) -> dict[str, Any]:
    """Every pref Zivo Browser sets. `block_media=False` for a page that must play."""
    prefs = {**PROCESS_PREFS, **MEMORY_PREFS, **BACKGROUND_PREFS, **PERFORMANCE_PREFS, **CPU_PREFS}
    if (rate := os.getenv(FRAME_RATE_ENV, "").strip()).isdigit() and 5 <= int(rate) <= 60:
        prefs["layout.frame_rate"] = int(rate)
    if block_media:
        prefs.update(MEDIA_PREFS)
    else:
        prefs.update(PLAYBACK_PREFS)
    return prefs


def user_js(prefs: dict[str, Any]) -> str:
    return "".join(f"user_pref({json.dumps(k)}, {json.dumps(v)});\n" for k, v in sorted(prefs.items()))


def write_user_js(profile_dir: Path, prefs: dict[str, Any]) -> None:
    """Overwrite the profile's `user.js`: read on every start, it wins over prefs.js."""
    profile_dir.mkdir(parents=True, exist_ok=True)
    (profile_dir / "user.js").write_text(user_js(prefs), encoding="utf-8")
