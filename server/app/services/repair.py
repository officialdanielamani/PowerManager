"""Repair of Historical Data after glitching sensor reads.

scan() looks for two kinds of damage in one channel and time range:
  * points: a reading whose current / power cannot be right (far above the clamp's rating): only THOSE values of THAT
    reading are removed (set to "no value"); every other reading, and the session, stay;
  * kwh: the kWh counter went to garbage and the meter started again at 0: the energy of that stretch is worked out
    from the power readings (power x time) and the later counter values are shifted so the line is continuous.
apply() does the same for real, then rebuilds the hourly / daily summaries of the hours it touched.
"""
from sqlalchemy import update

from ..extensions import db
from ..models import Measurement
from . import rollup

MAX_ROWS = 3_000_000     # a longer range (DRDY meters: ~860,000 readings a day) has to be repaired in parts
GAP_CAP_S = 900          # no power integration across a hole longer than this (no readings = unknown)
RESET_DROP_KWH = 0.001   # a counter that goes down by more than this restarted
RATING_MARGIN = 1.25


def rating(device, ch):
    caps = device.caps or {}
    r = caps.get("ratings")
    if isinstance(r, list) and 0 <= ch < len(r) and isinstance(r[ch], (int, float)) and r[ch] > 0:
        return float(r[ch])
    ar = caps.get("amp_rating")
    return float(ar) if isinstance(ar, (int, float)) and ar > 0 else None


def suggested(device, ch):
    """The limits the repair uses unless an admin changes them: None = that check is off (no clamp rating known)."""
    r = rating(device, ch)
    dc = device.kind == "dc"
    return {"a_max": round(r * RATING_MARGIN, 1) if r else None,
            "w_max": round((300 if dc else 260) * r * RATING_MARGIN) if r else None,
            "v_max": 400.0 if dc else 300.0}


def _limits(device, ch, limits):
    out = suggested(device, ch)
    for k in out:
        v = (limits or {}).get(k)
        if k in (limits or {}):
            out[k] = float(v) if isinstance(v, (int, float)) and v > 0 else None
    return out


def _count(device_pk, ch, start, end):
    return (Measurement.query.filter(Measurement.device_fk == device_pk, Measurement.ch == ch,
                                     Measurement.ts >= start, Measurement.ts <= end).count())


def _rows(device_pk, ch, start, end):
    q = (Measurement.query.with_entities(Measurement.id, Measurement.ts, Measurement.ms, Measurement.v, Measurement.a,
                                         Measurement.w, Measurement.e)
         .filter(Measurement.device_fk == device_pk, Measurement.ch == ch, Measurement.ts >= start, Measurement.ts <= end)
         .order_by(Measurement.ts, Measurement.ms, Measurement.seq))
    return q.yield_per(5000)


def _tt(r):
    return r.ts + (r.ms or 0) / 1000.0


def _find(device, ch, start, end, limits=None):
    """-> (points, kwh): points = [{"id", "ts", "why", "a", "w"}], kwh = [{"from", "to", "last_e", "new_e", "est_kwh", "ids": [...]...}]
    plus the per-row plan (offset / filled counters) used by apply()."""
    lim = _limits(device, ch, limits)
    points, resets, fills, shifts = [], [], {}, {}   # fills: id -> estimated e; shifts: id -> adjusted e
    last_t = last_w = None
    acc = 0.0                       # kWh worked out from the power since the last valid counter
    last_adj = last_raw = last_valid_t = None
    offset = 0.0
    pending = []                    # rows without counter since the last valid one: (id, acc at that row)
    for r in _rows(device.id, ch, start, end):
        t = _tt(r)
        w = r.w if r.w is not None else last_w
        bad = False
        if lim["a_max"] is not None and r.a is not None and r.a > lim["a_max"]:
            points.append({"id": r.id, "ts": r.ts, "fields": ["a", "w", "pf"], "why": f"current {r.a:g} A (limit {lim['a_max']:g} A)"})
            bad = True
        elif lim["w_max"] is not None and r.w is not None and abs(r.w) > lim["w_max"]:
            points.append({"id": r.id, "ts": r.ts, "fields": ["a", "w", "pf"], "why": f"power {r.w:g} W (limit {lim['w_max']:g} W)"})
            bad = True
        if lim["v_max"] is not None and r.v is not None and r.v > lim["v_max"]:
            points.append({"id": r.id, "ts": r.ts, "fields": ["v"], "why": f"voltage {r.v:g} V (limit {lim['v_max']:g} V)"})
        if bad:
            w = last_w   # the bad value is not used for the energy either
        if last_t is not None and w is not None and t - last_t <= GAP_CAP_S and t > last_t:
            acc += max(w, 0.0) * (t - last_t) / 3.6e6
        last_t = t
        last_w = w if w is not None else last_w
        if r.e is None:
            pending.append((r.id, acc))
            continue
        e = float(r.e)
        if last_raw is not None and e < last_raw - RESET_DROP_KWH:       # the counter restarted below the last good one
            new_off = last_adj + acc - e
            if new_off > 0:
                resets.append({"from": last_valid_t, "to": t, "last_e": round(last_adj, 3), "new_e": round(e, 3), "est_kwh": round(acc, 3)})
                for rid, a_at in pending:
                    fills[rid] = round(last_adj + a_at, 4)
                offset = new_off
        elif last_raw is not None and offset and e - last_raw > acc + 0.5 + 2 * (acc):   # a restore (add_energy) put the real value back
            offset = 0.0
        adj = e + offset
        if offset:
            shifts[r.id] = round(adj, 4)
        last_raw, last_adj, last_valid_t, acc, pending = e, adj, t, 0.0, []
    return points, resets, fills, shifts


def _too_big(device, ch, start, end):
    if _count(device.id, ch, start, end) > MAX_ROWS:
        return {"error": "range", "message": "Too many readings in this range (DRDY data): pick a shorter range and repair in parts."}
    return None


def scan(device, ch, start, end, limits=None):
    big = _too_big(device, ch, start, end)
    if big:
        return big
    points, resets, fills, shifts = _find(device, ch, start, end, limits)
    return {"ok": True, "limits": _limits(device, ch, limits), "points": points[:200], "n_points": len(points), "resets": resets,
            "n_kwh_rows": len(fills) + len(shifts), "est_kwh": round(sum(x["est_kwh"] for x in resets), 3)}


def apply(device, ch, start, end, points=True, kwh=True, limits=None):
    big = _too_big(device, ch, start, end)
    if big:
        return big
    pts, resets, fills, shifts = _find(device, ch, start, end, limits)
    touched = set()
    n_points = n_kwh = 0
    if points and pts:
        by_fields = {}
        for p in pts:
            by_fields.setdefault(tuple(p["fields"]), []).append(p["id"])
        for fields, ids in by_fields.items():
            for k in range(0, len(ids), 500):
                db.session.execute(update(Measurement).where(Measurement.id.in_(ids[k:k + 500])).values({f: None for f in fields}))
        n_points = len({p["id"] for p in pts})
        touched.update(p["ts"] for p in pts)
    if kwh and resets:
        ts_of = {}
        for r in _rows(device.id, ch, start, end):
            if r.id in fills or r.id in shifts:
                ts_of[r.id] = r.ts
        for rid, val in {**fills, **shifts}.items():
            db.session.execute(update(Measurement).where(Measurement.id == rid).values(e=val))
        n_kwh = len(ts_of)
        touched.update(ts_of.values())
    hours = {t - t % 3600 for t in touched}
    for h in hours:
        rollup.build_bucket(device.id, ch, "h", h)
    for d in {h - h % 86400 for h in hours}:
        rollup.build_bucket(device.id, ch, "d", d)
    db.session.commit()
    return {"ok": True, "points_removed": n_points, "kwh_rows": n_kwh, "est_kwh": round(sum(x["est_kwh"] for x in resets), 3) if kwh else 0}
