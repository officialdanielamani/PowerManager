"""Commands from the server to a meter, queued while it is offline (docs/protocol.md §2.3)."""
from ..extensions import db
from ..models import Command, User, now
from . import hub, restarts

KNOWN = {"relay", "aux", "renew", "end", "send_now", "reset_trip", "get_state", "remove", "disable", "enable", "get_info",
         "set_mqtt", "set_wifi", "hw_profile", "hw_cancel", "i2c_scan", "rbamp_addr", "sensor_check", "ota", "reboot", "reboot_cancel", "add_energy", "clear_reset"}
NEEDS_WATCHER = {"i2c_scan", "rbamp_addr", "sensor_check", "ota", "reboot", "reboot_cancel", "clear_reset"}  # only useful while someone waits for the answer: never queued
SECRET = {"set_mqtt", "set_wifi"}  # carry a password: wiped from the stored command once it is acknowledged
QUEUE_MAX_AGE_S = 7 * 86400
HW_REBOOT_MAX_AGE_S = 86400   # a hardware profile that restarts the meter is only sent if it is at most a day old


def session_state(device, ch=None):
    """The meter's session for channel `ch` (multi-channel independent mode), else the meter's session."""
    st = device.last_state or {}
    if ch is not None and device.mc_mode == "independent":
        for s in st.get("sessions") or []:
            if s.get("ch") == ch:
                return s
        return {}
    return st.get("sess") or {}


def channel_disabled(device, ch):
    """The channel is disabled by an admin / manager (Configuration -> Channels), different from a disabled meter."""
    try:
        c = ((device.cfg or {}).get("ch") or [])[int(ch)]
    except (TypeError, ValueError, IndexError):
        return False
    return bool(c.get("disabled"))


def relay_block_reason(device, ch=None):
    """Why relay ON is not allowed right now (server-side check), or None."""
    if device.disabled_at:
        return "disabled"
    st = device.last_state or {}
    if ch is not None and device.is_mc and channel_disabled(device, ch):
        return "ch_disabled"
    if ch is not None and device.is_mc:
        relays = [r for r in st.get("relay") or [] if r.get("i") == ch]
        if relays and relays[0].get("tripped"):
            return "tripped"
    elif st.get("tripped"):
        return "tripped"
    sess = session_state(device, ch)
    if st and sess and not sess.get("sid"):
        return "no_session"
    status = sess.get("status")
    if status == "quota":
        return "quota_exceeded"
    if status in ("expired", "ended"):
        return "session_expired"
    return None


def _scrub(params):
    return {k: ("" if k == "pass" else v) for k, v in (params or {}).items()}


def _message(cmd):
    msg = {"t": "cmd", "c": cmd.c, "ref": cmd.id}
    msg.update(cmd.params or {})
    return msg


def issue(device, c, params=None, user=None):
    """Create a command and send it if the device is connected.

    Returns (command, error). error is a short code for the UI."""
    if c not in KNOWN:
        return None, "unknown_cmd"
    params = params or {}
    if device.disabled_at and c in ("renew", "end", "relay", "aux", "reset_trip"):
        if c not in ("relay", "aux") or params.get("on"):
            return None, "disabled"
    if c == "relay" and params.get("on"):
        reason = relay_block_reason(device, params.get("ch"))
        if reason:
            return None, reason
    if c == "renew" and params.get("ch") is not None and device.is_mc and device.mc_mode == "independent" \
            and channel_disabled(device, params.get("ch")):
        return None, "ch_disabled"
    online = hub.is_online(device.id)
    if (c == "send_now" or c in NEEDS_WATCHER) and not online:
        return None, "offline"
    if c in ("hw_profile", "hw_cancel"):  # only the newest hardware profile matters
        for old in Command.query.filter_by(device_fk=device.id, sent_at=None, cancelled=False).filter(
                Command.c.in_(("hw_profile", "hw_cancel"))).all():
            old.cancelled = True
    if c == "relay":
        # Only the latest relay command matters.
        for old in Command.query.filter_by(device_fk=device.id, c="relay", sent_at=None, cancelled=False).all():
            if (old.params or {}).get("ch") == params.get("ch"):  # per channel on multi-channel meters
                old.cancelled = True
    if c == "aux":  # only the latest command per AUX relay matters
        for old in Command.query.filter_by(device_fk=device.id, c="aux", sent_at=None, cancelled=False).all():
            if (old.params or {}).get("i") == params.get("i"):
                old.cancelled = True
    if c in SECRET:  # only the latest settings matter
        for old in Command.query.filter_by(device_fk=device.id, c=c, sent_at=None, cancelled=False).all():
            if (old.params or {}).get("slot") != params.get("slot"):  # main and backup Wi-Fi are separate
                continue
            old.cancelled = True
            old.params = _scrub(old.params)
    if c in ("reboot", "ota", "clear_reset"):   # the meter keeps who and when in its "Last reset" (firmware 1.2.16 and newer)
        params = dict(params, note=restarts.who_when(user))
    cmd = Command(device_fk=device.id, c=c, params=params,
                  created_by=user.id if user else None)
    db.session.add(cmd)
    db.session.flush()
    if online and hub.send(device.id, _message(cmd)) is not None:
        cmd.sent_at = now()
        if c == "hw_profile" and params.get("mode") == "reboot":
            restarts.note(device, "reboot", user, delay_s=params.get("delay_s"))
        if c in ("reboot", "ota"):   # the meter restarts because the server asked: noted for Get Meter Info (services/restarts.py)
            restarts.note(device, "reboot" if c == "reboot" else "update", user, delay_s=params.get("delay_s") if c == "reboot" else None,
                          ver_from=device.fw if c == "ota" else None, ver_to=params.get("ver") if c == "ota" else None)
    db.session.commit()
    return cmd, None


def flush_pending(device, conn):
    """Send queued commands after (re)connect."""
    pending = (Command.query
               .filter(Command.device_fk == device.id, Command.sent_at.is_(None),
                       Command.cancelled.is_(False),
                       Command.created_at >= now() - QUEUE_MAX_AGE_S)
               .order_by(Command.id).all())
    for cmd in pending:
        if cmd.c == "send_now" or cmd.c in NEEDS_WATCHER:
            cmd.cancelled = True
            continue
        if cmd.c == "hw_profile" and (cmd.params or {}).get("mode") == "reboot":
            if now() - cmd.created_at > HW_REBOOT_MAX_AGE_S:   # a restart asked long ago must not surprise the meter when it is back
                cmd.cancelled = True
                device.hw_state = "active" if device.hw_active_ver else ""
                continue
            restarts.note(device, "reboot", db.session.get(User, cmd.created_by) if cmd.created_by else None, delay_s=(cmd.params or {}).get("delay_s"))
        conn.send(_message(cmd))
        cmd.sent_at = now()


def ack(device, ref, ok, err=None, res=None):
    cmd = db.session.get(Command, ref) if isinstance(ref, int) else None
    if cmd is None or cmd.device_fk != device.id:
        return None
    cmd.acked_at = now()
    cmd.ok = bool(ok)
    if cmd.c in SECRET:
        cmd.params = _scrub(cmd.params)
    cmd.err = (err or None) and str(err)[:40]
    if isinstance(res, dict):
        cmd.res = res
    return cmd
