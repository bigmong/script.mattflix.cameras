"""Pure logic for MattFlix Cameras -- no xbmc/xbmcgui imports here on purpose, so it can be
unit tested outside a Kodi runtime. All Kodi-specific glue lives in default.py.
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass
from typing import Mapping
from urllib.parse import parse_qsl, quote

# Addon windows (xbmcgui.WindowDialog) always lay out controls in a 1280x720 coordinate space,
# whatever the real screen resolution -- Kodi scales it to fit.
SCREEN_W, SCREEN_H = 1280, 720
MARGIN = 32  # gap from the screen edge, in the same 1280x720 space

CORNERS = ("top_left", "top_right", "bottom_left", "bottom_right")
DEFAULT_CORNER = "top_right"

TIME_FORMATS = ("kodi", "12h", "24h")

# camera=test shows the bundled test card instead of a live feed: needs no Home Assistant,
# so a trigger can be tried end to end without a camera.
TEST_CAMERA = "test"

# Camera snapshots from Home Assistant are 16:9 for every camera seen so far. The image
# control scales to fit (keeping aspect) anyway, so a different ratio only letterboxes.
ASPECT = 16 / 9

# How long a running popup's heartbeat stays believable. It's refreshed every loop (at most
# REFRESH_MAX + the fetch timeout apart), so anything older means that copy of the script
# died without clearing its window properties.
HEARTBEAT_STALE_S = 15

DURATION_MIN, DURATION_MAX, DURATION_DEFAULT = 5, 300, 20
REFRESH_MIN, REFRESH_MAX, REFRESH_DEFAULT = 0.5, 5.0, 1.0
WIDTH_MIN, WIDTH_MAX, WIDTH_DEFAULT = 15, 60, 30


def parse_args(argv: list[str]) -> dict[str, str]:
    """Turns the script's arguments into a dict, accepting every shape Kodi delivers them in.

    JSON-RPC Addons.ExecuteAddon with "params" as an object or an array arrives as one
    "key=value" per argv entry; RunScript(id,?a=1&b=2) or a plain string arrives as a query
    string. Keys are lower-cased; anything without an "=" is ignored.
    """
    out: dict[str, str] = {}
    for arg in argv:
        arg = (arg or "").strip()
        if not arg:
            continue
        if arg.startswith("?") or "&" in arg:
            for key, value in parse_qsl(arg.lstrip("?"), keep_blank_values=True):
                out[key.strip().lower()] = value.strip()
        elif "=" in arg:
            key, value = arg.split("=", 1)
            out[key.strip().lower()] = value.strip()
    return out


def _number(value, default, lo, hi, cast):
    """Parses value and clamps it to [lo, hi]; anything unparseable -> default. Goes through
    float first so a whole number written as "45.0", which HA templates produce, still counts."""
    try:
        number = cast(float(str(value).strip()))
    except (TypeError, ValueError, OverflowError):
        return default
    return max(lo, min(hi, number))


@dataclass(frozen=True)
class PopupOptions:
    ha_url: str
    token: str
    camera: str
    duration: int  # seconds the popup stays up (a re-trigger extends it)
    refresh: float  # seconds between snapshots
    corner: str
    width_pct: int  # popup width as a % of screen width
    show_label: bool
    title: str  # shown before the time in the label; empty = time only
    reason: str = ""  # why it popped up ("Person", "Car", "Manual test"), shown after the title
    time_format: str = "kodi"  # "kodi" (regional setting), "12h" or "24h"

    @property
    def is_test(self) -> bool:
        return self.camera == TEST_CAMERA

    def problem(self) -> str | None:
        """What's missing before a popup can work, or None if it's good to go."""
        if not self.camera:
            return "no camera given"
        if self.is_test:
            return None  # the test card needs nothing from Home Assistant
        if not self.ha_url:
            return "no Home Assistant URL set"
        if not self.token:
            return "no access token set"
        if not self.camera.startswith("camera."):
            return f"'{self.camera}' is not a camera entity (should start with camera.)"
        return None


def resolve_options(args: Mapping[str, str], settings: Mapping[str, str]) -> PopupOptions:
    """Merges the call's arguments over the addon settings. Arguments win, so one automation
    can ask for a different duration or corner without touching the box's settings. The camera
    only ever comes from the call (HA names it; the menu picker fills it in), and the URL and
    token only ever come from settings -- never from a JSON-RPC call."""

    def pick(key: str) -> str:
        value = args.get(key, "")
        return value if value != "" else str(settings.get(key, "") or "")

    corner = pick("corner").lower()
    show_label = pick("show_label").lower()
    return PopupOptions(
        ha_url=str(settings.get("ha_url", "") or "").strip().rstrip("/"),
        token=str(settings.get("ha_token", "") or "").strip(),
        camera=args.get("camera", "").strip(),
        duration=_number(pick("duration"), DURATION_DEFAULT, DURATION_MIN, DURATION_MAX, int),
        refresh=_number(pick("refresh"), REFRESH_DEFAULT, REFRESH_MIN, REFRESH_MAX, float),
        corner=corner if corner in CORNERS else DEFAULT_CORNER,
        width_pct=_number(pick("width"), WIDTH_DEFAULT, WIDTH_MIN, WIDTH_MAX, int),
        show_label=show_label not in ("false", "0", "no", "off"),
        time_format=pick("time_format").lower() if pick("time_format").lower() in TIME_FORMATS else "kodi",
        title=args.get("title", "").strip(),
        reason=clean_reason(args.get("reason", "")),
    )


# UniFi Protect names each stream "<camera> High/Medium/Low resolution channel"; the popup
# only wants the camera part.
_STREAM_SUFFIX = re.compile(r"\s*\b(high|medium|low)\s+resolution\s+channel\s*$", re.IGNORECASE)


def clean_camera_name(friendly_name: str) -> str:
    """'Driveway South Medium resolution channel' -> 'Driveway South'."""
    return _STREAM_SUFFIX.sub("", friendly_name or "").strip()


# Protect offers each camera at several resolutions; when more than one is enabled in HA the
# picker lists the camera once, using medium -- plenty for a corner popup, and quick to fetch.
_STREAM_RANK = {"medium": 0, "high": 1, "low": 2}


def _stream_rank(friendly_name: str) -> int:
    match = _STREAM_SUFFIX.search(friendly_name or "")
    return _STREAM_RANK.get(match.group(1).lower(), 3) if match else 3


def camera_choices(states: list) -> list[tuple[str, str]]:
    """(name, entity_id) for every usable camera in HA's /api/states, sorted by name, one
    entry per camera. Unavailable cameras are left out."""
    best: dict[str, tuple[int, str]] = {}
    for state in states:
        entity = state.get("entity_id", "")
        if not entity.startswith("camera.") or state.get("state") in ("unavailable", "unknown"):
            continue
        friendly = (state.get("attributes") or {}).get("friendly_name") or entity
        name = clean_camera_name(friendly) or entity
        rank = _stream_rank(friendly)
        if name not in best or rank < best[name][0]:
            best[name] = (rank, entity)
    return sorted(((name, entity) for name, (_, entity) in best.items()), key=lambda c: c[0].lower())


REASON_MAX = 30  # characters; the label is one line under a 30%-wide picture


def clean_reason(reason: str) -> str:
    """Trims a trigger's reason to one short line."""
    reason = " ".join((reason or "").split())
    return reason if len(reason) <= REASON_MAX else reason[: REASON_MAX - 1].rstrip() + "\u2026"


def label_heading(title: str, reason: str) -> str:
    """'Driveway', 'Person' -> 'Driveway \u2013 Person'. Either part may be empty."""
    return " \u2013 ".join(part for part in (title, reason) if part)


def label_time_format(choice: str, kodi_region_time: str) -> str:
    """strftime format for the label's clock. "kodi" uses Kodi's regional setting -- what
    xbmc.getRegion("time") returns, e.g. "%I:%M:%S %p" for Australia (12h) -- and falls back
    to 24-hour if Kodi gives nothing."""
    if choice == "12h":
        return "%I:%M:%S %p"
    if choice == "24h":
        return "%H:%M:%S"
    return kodi_region_time or "%H:%M:%S"


def format_clock(fmt: str, when) -> str:
    """strftime, minus the leading zero a 12-hour hour gets ("09:15:02 PM" -> "9:15:02 PM")."""
    text = time.strftime(fmt, when)
    if fmt.startswith("%I") and text.startswith("0"):
        text = text[1:]
    return text


def states_url(ha_url: str) -> str:
    """Home Assistant's endpoint listing every entity's state."""
    return f"{ha_url.rstrip('/')}/api/states"


def state_url(ha_url: str, entity: str) -> str:
    """Home Assistant's state endpoint for one entity (has attributes.friendly_name)."""
    return f"{ha_url.rstrip('/')}/api/states/{quote(entity, safe='._')}"


def snapshot_url(ha_url: str, camera: str) -> str:
    """Home Assistant's camera proxy: returns the camera's latest still as image/jpeg."""
    return f"{ha_url.rstrip('/')}/api/camera_proxy/{quote(camera, safe='._')}"


def popup_geometry(corner: str, width_pct: int) -> tuple[int, int, int, int]:
    """(x, y, width, height) of the picture in the 1280x720 window space."""
    width = round(SCREEN_W * width_pct / 100)
    height = round(width / ASPECT)
    x = MARGIN if corner.endswith("left") else SCREEN_W - MARGIN - width
    y = MARGIN if corner.startswith("top") else SCREEN_H - MARGIN - height
    return x, y, width, height


def _as_float(value: str) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def is_running(heartbeat: str, now: float) -> bool:
    """True if another copy of the script is showing a popup right now. Kodi runs every
    trigger in its own interpreter, so they can only see each other through window
    properties; the heartbeat keeps a crashed copy from blocking popups forever.

    A heartbeat well in the future is stale too: the clock was moved back since it was
    written. A slightly future one is normal, as the other copy may beat just after `now`."""
    beat = _as_float(heartbeat)
    return beat > 0 and abs(now - beat) < HEARTBEAT_STALE_S


def extended_deadline(current_until: str, now: float, duration: int) -> float:
    """A re-trigger keeps the popup up for at least `duration` more seconds, and never
    shortens one that was already going to stay up longer."""
    return max(_as_float(current_until), now + duration)
