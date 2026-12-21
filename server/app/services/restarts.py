"""Why did the meter restart? The meter only reports "restart" (software reset). The server knows when it asked for one:
a Reboot from Configuration -> General, or a firmware update (the meter restarts to install it). Each such request is
noted (settings table, key "restart.<meter id>", the last 10) and a saved Get Meter Info (tab Meter Info) says which one
it was, or that the server did not ask. Server side only: nothing is sent to the meter."""
import json
import time

from ..models import User, now
from ..extensions import db
from . import settings

KEEP = 10
BEFORE_S = 180          # the boot may be this much earlier than the request (clock differences)
AFTER_REBOOT_S = 900    # after the countdown
AFTER_UPDATE_S = 3600   # a download on a weak connection takes long


def _key(device):
    return f"restart.{device.id}"


def _load(device):
    try:
        v = json.loads(settings.get(_key(device)) or "[]")
    except ValueError:
        v = []
    return v if isinstance(v, list) else []


def who_when(user=None):
    """"admin 2026-12-21 14:02": who asked and when (server time zone), at most 47 characters; the meter shows it in "Last reset"."""
    name = (getattr(user, "username", None) or "server")[:24]
    return f"{name} {settings.fmt_ts(now(), with_seconds=False)}"


def note(device, kind, user=None, **detail):
    """A restart asked by the server: kind "reboot" (detail delay_s) or "update" (detail ver_from, ver_to)."""
    rows = _load(device)
    rows.append(dict(detail, ts=now(), kind=kind, by=user.username if isinstance(user, User) else (getattr(user, "username", None) or None)))
    settings.set_many({_key(device): json.dumps(rows[-KEEP:])})


def cause(device, info, at):
    """Text for the restart that the Get Meter Info `info` (received at `at`) shows: its last reset is "restart" -> who asked.
    None for any other reset (power on, crash, brownout ...: the reset text says it)."""
    info = info or {}
    reset = info.get("boot_reset") or info.get("reset") or ""   # firmware 1.2.16+: boot_reset = this boot only, reset = the error that stays
    if reset.startswith(("Firmware update", "Get reboot server")):   # the meter itself knows who asked
        return f"Asked by the server: {reset}"
    up = info.get("uptime")
    if reset != "restart" or not isinstance(up, int) or not at:
        return None
    boot = at - up
    for r in reversed(_load(device)):
        ts, kind = r.get("ts", 0), r.get("kind")
        after = (r.get("delay_s") or 0) + AFTER_REBOOT_S if kind == "reboot" else AFTER_UPDATE_S
        if ts - BEFORE_S <= boot <= ts + after:
            who = f" by {r['by']}" if r.get("by") else " (scheduled / automatic)"
            if kind == "reboot":
                return f"Restart command from the server{who}, {settings.fmt_ts(ts)}" + (f", countdown {r['delay_s']} s" if r.get("delay_s") else "")
            return f"Firmware update from the server{who}, {settings.fmt_ts(ts)}" + (f" ({r['ver_from']} to {r['ver_to']})" if r.get("ver_to") else "")
    return "Not asked by the server (the meter restarted itself, e.g. its scheduled reboot, or the cause is unknown)"
