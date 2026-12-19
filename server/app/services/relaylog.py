"""Relay log: every real change of a relay output (event "rl", docs/protocol.md "Relay log").

The meter sends the relay number (across all relay boards), the new state and a reason number; the labels
("Board A relay 2 · CH2 Kitchen") and the reason texts are made here, so the event stays short."""
from sqlalchemy import func

from ..extensions import db
from ..models import RelayLog
from . import auxcfg, settings

WHY = {
    1: "Server (user)", 2: "Meter's own page", 3: "Schedule", 4: "Meter restarted", 5: "Block ended", 6: "AUX rule", 7: "AUX manual",
    10: "Meter disabled", 11: "Panel open (tamper)", 12: "Voltage out of range", 13: "Sensor error", 14: "Temperature too high",
    15: "Server unreachable (offline limit)", 16: "Channel disabled", 17: "Over-current trip", 18: "No session", 19: "kWh limit",
    20: "Session time ran out", 21: "Session ended",
}
MAX_EVENTS = 20000      # per chart request
MAX_LOG_ROWS = 500      # rows of the table under the graph (the newest)


# Reason + the meter's numbers: "kWh limit 3.2kWh reached", "AUX rule: T1 32.3C >= 30.0C", "Schedule: set ON 14:15-16:00".
DETAIL = {3: "Schedule: set {x}", 6: "AUX rule: {x}", 19: "kWh limit {x} reached", 17: "Over-current trip {x}",
          20: "Session time {x} reached", 12: "Voltage {x}", 14: "Temperature {x}", 15: "Server unreachable for {x}"}


def why_text(code, detail=None):
    base = WHY.get(code, "Unknown" if not code else f"Reason {code}")
    if not detail:
        return base
    return DETAIL[code].format(x=detail) if code in DETAIL else f"{base} ({detail})"


def relay_table(device):
    """{relay number: {"label": "Board A relay 2", "owner": "CH2 Kitchen" | "AUX1" | "", "ch": channel index or None}}."""
    from . import hwprofile
    out = {}
    for r in auxcfg.relays(device):
        out[r["n"]] = {"label": r["label"], "owner": r["owner"], "ch": None}
    prof = device.hw_current if (device.hw_current or {}).get("relays") else None
    if prof:
        for i, c in enumerate(prof.get("ch") or []):
            if c.get("rb"):
                n = hwprofile.relay_number(prof, c.get("rb"), c.get("ro"))
                if n in out:
                    out[n]["ch"] = i
    else:
        line = int((device.caps or {}).get("ch_relay") or 0)
        if line in out:
            out[line]["ch"] = 0
    return out


def _visible(info, allowed):
    """A viewer limited to some channels sees the relays of those channels only (and no AUX relays)."""
    return allowed is None or (info is not None and info["ch"] is not None and info["ch"] in allowed)


def collect(device, start, end, allowed=None):
    """(relays, init, events) of a time range.
    relays: [{"n", "label", "owner", "aux"}] of every relay the log knows (in the range or before it), in number order;
    init: {n: 1 | 0} state at `start` (a relay with no entry before it is not in init);
    events: [(ts, n, state, why, detail)] in time order, n = 0 for "all relays off (restart)"."""
    q = RelayLog.query.filter(RelayLog.device_fk == device.id)
    if q.first() is None:
        return [], {}, []
    table = relay_table(device)
    known = sorted({n for (n,) in db.session.query(RelayLog.relay).filter(RelayLog.device_fk == device.id).distinct() if n})
    known = [n for n in known if _visible(table.get(n), allowed)]
    # state at the start: the newest entry before it, of the relay itself or a restart
    last_restart = (RelayLog.query.filter(RelayLog.device_fk == device.id, RelayLog.relay == 0, RelayLog.ts < start)
                    .order_by(RelayLog.ts.desc(), RelayLog.seq.desc()).first())
    init = {}
    for n in known:
        row = (RelayLog.query.filter(RelayLog.device_fk == device.id, RelayLog.relay == n, RelayLog.ts < start)
               .order_by(RelayLog.ts.desc(), RelayLog.seq.desc()).first())
        if row is not None and (last_restart is None or (row.ts, row.seq) >= (last_restart.ts, last_restart.seq)):
            init[n] = int(row.state)
        elif last_restart is not None:
            init[n] = 0
    rows = (RelayLog.query.filter(RelayLog.device_fk == device.id, RelayLog.ts >= start, RelayLog.ts <= end)
            .order_by(RelayLog.ts, RelayLog.seq).limit(MAX_EVENTS).all())
    events = [(r.ts, r.relay, int(r.state), r.why, r.detail) for r in rows if r.relay == 0 or r.relay in known]
    relays = [{"n": n, "label": table.get(n, {}).get("label") or f"Relay {n}", "owner": table.get(n, {}).get("owner") or "",
               "aux": table.get(n, {}).get("ch") is None}   # an AUX relay (not the relay of a channel)
              for n in known]
    return relays, init, events


def payload(device, start, end, allowed=None):
    """What the Historical data chart needs: the relays, their state at the start, the changes and the reason texts."""
    relays, init, events = collect(device, start, end, allowed)
    if not relays:
        return None
    idx = {r["n"]: i for i, r in enumerate(relays)}
    reasons, rix, ev = [], {}, []   # the texts once, each change points to its text
    for t, n, s, w, x in events:
        text = why_text(w, x)
        if text not in rix:
            rix[text] = len(reasons)
            reasons.append(text)
        ev.append([t, idx.get(n, -1), s, rix[text]])
    return {"relays": relays, "init": [init.get(r["n"]) for r in relays], "ev": ev, "reasons": reasons,
            "truncated": len(events) >= MAX_EVENTS}


def _text(label_of, n, s, w, x=None):
    if n == 0:
        return f"All relays OFF ({why_text(w, x)})"
    return f"{label_of.get(n, f'Relay {n}')} {'ON' if s else 'OFF'} ({why_text(w, x)})"


def csv_columns(device, source, header, rows, start, end, allowed=None):
    """Merge the relay log into the readings CSV: one state column per relay (1 = ON, 0 = OFF, empty = not known yet) and
    "Relay changes" (what switched since the previous row, with its time and reason). Raw rows take the changes up to
    their time, hourly / daily rows those inside their bucket. No relay log = the CSV is left as it is."""
    relays, init, events = collect(device, start, end, allowed)
    if not relays:
        return header, rows
    label_of = {r["n"]: r["label"] for r in relays}
    order = [r["n"] for r in relays]
    bucket = {"h": 3600, "d": 86400}.get(source, 0)
    new_header = list(header) + [f"{label_of[n]} state" for n in order] + ["Relay changes"]

    def gen():
        state = dict(init)
        i = 0
        for ts, vals in rows:
            limit = ts + bucket if bucket else ts + 1
            changes = []
            while i < len(events) and events[i][0] < limit:
                t, n, s, w, x = events[i]
                i += 1
                if n == 0:
                    for k in state:
                        state[k] = 0
                    for k in order:
                        state.setdefault(k, 0)
                else:
                    state[n] = s
                txt = _text(label_of, n, s, w, x)
                changes.append(txt if (not bucket and abs(t - ts) <= 1) else f"{settings.fmt_ts(t)} {txt}")
            yield ts, list(vals) + [state.get(n, "") for n in order] + ["; ".join(changes)]
    return new_header, gen()
