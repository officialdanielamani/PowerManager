"""Restore a kWh counter that was corrupted on an rbAmp meter (a glitching read once added 1e30 kWh).

The server keeps the last good counter and the session usage of every channel (device.last_state["egood"]).
When a telemetry item carries a garbage counter the channel is marked (["ebad"]). When the meter then reports a small valid
counter again (its boot repair started it at 0) the server sends command "add_energy": the meter adds the lost counter and
gives the session its usage back, so the session continues instead of starting again at 0 (a kWh quota is not over-supplied).
Only for meters that count energy themselves (rbAmp); the meter keeps what it has counted since the reset (it adds).
"""
import logging

from ..extensions import db
from ..models import Command, now
from . import commands

log = logging.getLogger(__name__)
MAX_KWH = 10_000_000


def _ok(x):
    return isinstance(x, (int, float)) and x == x and 0 <= x <= MAX_KWH


def _session_used(state, ch, independent):
    blk = None
    if independent:
        for s in state.get("sessions") or []:
            if isinstance(s, dict) and s.get("ch") == ch:
                blk = s
    else:
        blk = state.get("sess")
    if isinstance(blk, dict) and not blk.get("ended") and _ok(blk.get("kwh")):
        return float(blk["kwh"])
    return None


def observe(device, raw_e, conn=None):
    """raw_e: {channel: counter as the meter sent it (not range checked)} of one telemetry item."""
    if not device.is_mc or device.type_info.get("sensor") != "RB-AMP":
        return
    st = dict(device.last_state or {})
    good = {k: dict(v) for k, v in (st.get("egood") or {}).items()}
    bad = {k: dict(v) for k, v in (st.get("ebad") or {}).items()}
    rest = {k: dict(v) for k, v in (st.get("erest") or {}).items()}
    independent = device.mc_mode == "independent"
    changed = _follow_up(device, rest, conn)
    for ch, e in raw_e.items():
        key = str(ch)
        if e is None:
            continue
        if _ok(e):
            g = bad.get(key)
            if g is not None:
                lost = g["good"]
                del bad[key]
                changed = True
                if e < lost["e"] - 0.001:  # the meter started again below the last good counter: give it back
                    used = lost.get("used")
                    params = {"ch": int(ch), "e": round(lost["e"], 4), "rid": now() % 4_000_000_000 or 1}
                    if used is not None and independent:
                        params["used"] = round(min(used, lost["e"]), 4)
                    cmd, err = commands.issue(device, "add_energy", params, None)
                    if cmd is not None:
                        rest[key] = {"cmd": cmd.id, "tries": 1}   # kept until the meter confirms it
                    log.warning("%s: CH%d counter was corrupted (last good %.3f kWh), restoring it: %s",
                                device.device_id, int(ch) + 1, lost["e"], err or "queued")
            gd = good.get(key)
            used = _session_used(st, int(ch), independent)
            new = {"e": float(e), "used": used if used is not None else (gd or {}).get("used")}
            if gd != new:
                good[key] = new
                changed = True
        elif key in good and key not in bad:
            bad[key] = {"good": dict(good[key])}
            changed = True
            log.warning("%s: CH%d sent a corrupted kWh counter (%r); last good %.3f kWh", device.device_id, int(ch) + 1, e, good[key]["e"])
    if changed:
        st["egood"], st["ebad"], st["erest"] = good, bad, rest
        device.last_state = st


RESEND_AFTER_S, MAX_TRIES = 60, 10


def _follow_up(device, rest, conn):
    """A restore command stays on the list until the meter confirms it; a command that was sent but not answered
    (the link dropped) is sent again. The meter remembers the id (rid) of the last one it applied, so a repeat is not added twice."""
    changed = False
    for key in list(rest):
        cmd = db.session.get(Command, rest[key]["cmd"])
        if cmd is None or cmd.cancelled or cmd.acked_at is not None:
            if cmd is not None and cmd.acked_at is not None and not cmd.ok:
                log.warning("%s: CH%s kWh restore refused by the meter: %s", device.device_id, int(key) + 1, cmd.err)
            del rest[key]
            changed = True
        elif conn is not None and cmd.sent_at is not None and now() - cmd.sent_at > RESEND_AFTER_S:
            if rest[key]["tries"] >= MAX_TRIES:
                log.warning("%s: CH%s kWh restore not confirmed after %d tries: giving up", device.device_id, int(key) + 1, MAX_TRIES)
                del rest[key]
            else:
                conn.send(commands._message(cmd))
                cmd.sent_at = now()
                rest[key]["tries"] += 1
            changed = True
    return changed
