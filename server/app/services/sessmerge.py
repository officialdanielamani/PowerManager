"""Merge a running session into the previous session of the same channel (admin; independent multi-channel meters).

Example: CH3 #113 ended with 3.2 kWh, #117 is running with 0.2 kWh. After the merge there is one running session shown as
#113 (started when #113 started, 3.4 kWh so far, the limit and end time of the running one). The meter is told to count the
old kWh into its session (command add_energy with e = 0: the energy counter does not change), so its kWh limit works on
the sum and the relay goes off when the sum reaches it. The meter's own session numbers go on counting; the server shows
the later ones one lower (`shown`), so the freed number is used again.
"""
import re

from ..extensions import db
from ..models import Session, SessionMerge, now
from . import commands, ingest

MIN_FW = (1, 2, 5)   # add_energy with a session credit and no counter change


def shown(device):
    """Function: the meter's session number -> the number shown here."""
    rows = SessionMerge.query.filter_by(device_fk=device.id, gen=device.pair_gen).all()
    if not rows:
        return lambda sid: sid
    into = {r.from_sid: r.into_sid for r in rows}
    freed = sorted(into)

    def f(sid):
        if not isinstance(sid, int):
            return sid
        seen = 0
        while sid in into and seen < 50:
            sid, seen = into[sid], seen + 1
        return sid - sum(1 for x in freed if x < sid)
    return f


def target(device, run):
    """The session `run` could be merged into: the latest ended one of its channel before it, or None."""
    if run is None or run.ended_at is not None or run.ch is None:
        return None
    return (Session.query.filter(Session.device_fk == device.id, Session.gen == device.pair_gen, Session.ch == run.ch,
                                 Session.ended_at.isnot(None), Session.sid < run.sid)
            .order_by(Session.sid.desc()).first())


def _combine(a, b):
    """Summary (n, v/a/w = min, max, avg) of two sessions."""
    if not isinstance(a, dict) or not isinstance(b, dict):
        return a if isinstance(a, dict) and not b else (b if isinstance(b, dict) and not a else None)
    na, nb = a.get("n") or 0, b.get("n") or 0
    if na + nb <= 0:
        return None
    out = {"n": na + nb}
    for k in ("v", "a", "w"):
        x, y = a.get(k), b.get(k)
        if not (isinstance(x, list) and isinstance(y, list) and len(x) == 3 and len(y) == 3):
            continue
        try:
            out[k] = [min(x[0], y[0]), max(x[1], y[1]), round((x[2] * na + y[2] * nb) / (na + nb), 3)]
        except (TypeError, ValueError):
            pass
    return out


def merge(device, run, user=None):
    """-> (ok, message)"""
    if not (device.is_mc and device.mc_mode == "independent"):
        return False, "Only for multi-channel meters in independent mode (sessions per channel)."
    m = re.match(r"(\d+)\.(\d+)\.(\d+)", device.fw or "")
    if not m or tuple(int(x) for x in m.groups()) < MIN_FW:
        return False, "Merging needs meter firmware 1.2.5 or newer (the meter keeps the kWh limit of the merged session). Update the meter first."
    if run.ended_at is not None or run.ch is None or run.device_fk != device.id or run.gen != device.pair_gen:
        return False, "Only a running session of a channel can be merged."
    prev = target(device, run)
    if prev is None:
        return False, "This channel has no earlier session to merge into."
    credit = prev.kwh_used or 0.0
    if not (0 <= credit < ingest.MAX_KWH):
        return False, "The earlier session has no valid kWh value."
    rid = now() % 4_000_000_000 or 1
    cmd, err = commands.issue(device, "add_energy", {"ch": run.ch, "e": 0, "used": round(credit, 4), "rid": rid}, None)
    if cmd is None:
        return False, {"offline": "The meter is offline: it must receive the kWh of the earlier session now."}.get(err, f"Could not send to the meter ({err}).")
    old_sid = prev.sid
    # The running record becomes the merged session
    run.started_at = prev.started_at
    run.auto = prev.auto
    if prev.price_per_kwh is not None:
        run.price_per_kwh, run.currency = prev.price_per_kwh, prev.currency
    run.kwh_used = (run.kwh_used or 0.0) + credit
    run.stats = _combine(prev.stats, run.stats)
    f = shown(device)
    from_label = f(run.sid)
    db.session.delete(prev)
    db.session.flush()
    db.session.add(SessionMerge(device_fk=device.id, gen=device.pair_gen, ch=run.ch, from_sid=run.sid, into_sid=old_sid,
                                by=getattr(user, "username", None)))
    db.session.flush()
    ingest.server_event(device, "sessions_merged", {"ch": run.ch, "from": from_label, "into": shown(device)(run.sid),
                                                    "kwh_added": round(credit, 4), "by": getattr(user, "username", None)})
    db.session.commit()
    return True, f"Merged into session #{shown(device)(run.sid)}: {run.kwh_used:.3f} kWh so far. The meter now counts the earlier {credit:.3f} kWh in its limit."
