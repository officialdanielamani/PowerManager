"""Handle messages from a connected meter (docs/protocol.md §2)."""
import copy
import logging
import math

from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from ..extensions import db
from ..models import Channel, Device, Event, Incident, Measurement, RawMeasurement, RelayLog, RollupDirty, Session, Temperature, WifiSample, now
from . import calib, commands, devconfig, direction, energyguard, hwprofile, incidents, notify, repair, settings
from . import firmware as firmware_svc

log = logging.getLogger(__name__)

MAX_FUTURE_S = 300
FIELDS = ("v", "a", "w", "pf", "hz", "e")
# Physically possible ranges; anything outside is stored as "no value" (bad sensor read or
# a misbehaving client). Generous on purpose.
# AC: PZEM-004T (up to 260 V / 100 A); DC: PZEM-017 (up to 300 V / 300 A shunt).
# Power and PF are signed on the rbAmp (negative = clamp reversed, or export): keep them.
LIMITS = {"v": (0, 400), "a": (-400, 400), "w": (-150000, 150000), "pf": (-1.0001, 1.0001), "hz": (0, 70),
          "e": (0, 10_000_000)}


# ---------------------------------------------------------------- helpers

def _r4(x):
    """Meters store limits as 32-bit floats (0.05 arrives as 0.050000001): round for storage / display."""
    return round(x, 4) if isinstance(x, float) else x


def _f(value):
    try:
        return None if value is None else float(value)
    except (TypeError, ValueError):
        return None


MAX_KWH = 10_000_000   # a kWh value above this (or negative, NaN, infinite) is garbage from a glitching sensor read


def _kwh(value):
    """A kWh number from the meter, or None when it is not credible (a corrupt counter must not reach sessions or the pages)."""
    f = _f(value)
    return f if f is not None and math.isfinite(f) and 0 <= f <= MAX_KWH else None


def repair_bad_numbers():
    """Sessions that already hold a garbage kWh value (1e30 ...) are set to 0. Safe to run at every start."""
    n = Session.query.filter((Session.kwh_used > MAX_KWH) | (Session.kwh_used < 0)).update({"kwh_used": 0.0}, synchronize_session=False)
    for d in Device.query.all():   # the last state shown on the pages (Info page, dashboard)
        st = copy.deepcopy(d.last_state or {})   # edit a copy: an in-place change of a JSON column is not noticed
        blocks = [st.get("sess")] + list(st.get("sessions") or [])
        fixed = False
        for blk in blocks:
            if isinstance(blk, dict):
                for k in ("kwh", "kwh_t"):
                    if k in blk and _kwh(blk[k]) is None:
                        blk[k] = 0.0
                        fixed = True
        if fixed:
            d.last_state = st
            n += 1
    if n:
        db.session.commit()
        log.warning("repaired %d sessions / states with an impossible kWh value", n)
    return n


def resolve_ts(conn, item):
    """Return (ts, estimated) for an item that may have been recorded without valid time."""
    t = now()
    try:
        ts = int(item.get("ts", 0))
    except (TypeError, ValueError):
        return t, True
    if item.get("tv", 1):
        if ts <= 0 or ts > t + MAX_FUTURE_S:
            return t, True
        return ts, False
    # ts holds uptime seconds of boot `boot`
    if conn is not None and conn.boot_epoch is not None and item.get("boot") == conn.boot:
        return min(conn.boot_epoch + ts, t), True
    return t, True


def _mark_dirty(device_pk, ch, ts):
    hour = ts - ts % 3600
    day = ts - ts % 86400
    stmt = sqlite_insert(RollupDirty).values([
        {"device_fk": device_pk, "ch": ch, "period": "h", "bucket_start": hour},
        {"device_fk": device_pk, "ch": ch, "period": "d", "bucket_start": day},
    ]).on_conflict_do_nothing()
    db.session.execute(stmt)


def server_event(device, etype, data=None, ts=None):
    ev = Event(device_fk=device.id, gen=device.pair_gen, seq=None, ts=ts or now(), type=etype,
               data=data or {})
    db.session.add(ev)
    db.session.flush()
    return ev


def _bump_seq(device, seq):
    try:
        seq = int(seq)
    except (TypeError, ValueError):
        return
    if seq > device.last_seq:
        device.last_seq = seq


# ---------------------------------------------------------------- connect / disconnect

_nodata_logged = {}
_pending_off = {}   # device id -> (start, reason): lost, but not yet longer than the grace time


def grace_s(device):
    """Meter Configuration -> Connection: an Offline event starts only after the meter was gone this long (0 = at once)."""
    return max(0, settings.get_int(f"offline_grace_s.{device.id}", 0))


def _open_offline(device, start, reason, t):
    ev = server_event(device, "disconnected", {"reason": reason}, ts=start)
    incidents.open_incident(device.id, "offline", start, event=ev, detail={"cause": reason})
    merge_power_into_offline(device)


def flush_pending_offline():
    """Scheduler: meters that are still gone after the grace time get their Offline event (it starts when they were lost)."""
    if not _pending_off:
        return
    t = now()
    for pk, (start, reason) in list(_pending_off.items()):
        device = db.session.get(Device, pk)
        g = grace_s(device) if device is not None else 0
        if device is None or device.online:
            _pending_off.pop(pk, None)
        elif t - start >= g:
            _pending_off.pop(pk, None)
            if not (device.removed_at or device.disabled_at) and incidents.find_open(device.id, "offline") is None:
                _open_offline(device, start, reason, t)
    db.session.commit()


def on_connect(device, conn):
    t = now()
    from . import infolog
    infolog.on_connect(device)   # Debug Mode: save the meter info some time after a reconnect
    if device.disabled_at:  # read-only meter: no incidents
        device.online, device.last_seen_at = True, t
        db.session.commit()
        return
    was_short = _pending_off.pop(device.id, None) is not None  # back within the grace time: no Offline event at all
    was_offline = incidents.find_open(device.id, "offline") is not None
    device.online = True
    device.last_seen_at = t
    if was_short:
        db.session.commit()
        return
    ev = server_event(device, "reconnected" if was_offline else "connected", ts=t)
    inc = incidents.close_incident(device.id, "offline", t, event=ev)
    if inc is not None:
        notify.notify(device, "reconnected",
                      f"Reconnected after {incidents.fmt_duration(inc.duration_s)} offline")
    db.session.commit()


def on_disconnect(device, reason="connection_lost"):
    t = now()
    device.online = False
    if device.removed_at or device.disabled_at:
        db.session.commit()
        return
    # A timeout means the device went silent after its last message; a closed socket is "now".
    start = (device.last_seen_at or t) if reason == "ping_timeout" else t
    if grace_s(device) > 0 and incidents.find_open(device.id, "offline") is None:
        _pending_off.setdefault(device.id, (start, reason))
        db.session.commit()
        return
    _open_offline(device, start, reason, t)
    db.session.commit()


MERGE_WINDOW_S = 60


def merge_power_into_offline(device):
    """No Power and Offline starting within a minute of each other = the whole meter lost power
    (its UPS ran out). Close the No Power incident; the Offline incident covers it."""
    off = incidents.find_open(device.id, "offline")
    pwr = incidents.find_open(device.id, "power")
    if off is None or pwr is None or abs(pwr.started_at - off.started_at) > MERGE_WINDOW_S:
        return
    incidents.close_incident(device.id, "power", max(off.started_at, pwr.started_at),
                             detail={"closed_by": "offline", "note": "meter lost power (offline at the same time)"})
    off.detail = {**(off.detail or {}), "power_lost": True}


# ---------------------------------------------------------------- dispatcher

def handle(conn, device, msg):
    """Process one message. Returns nothing; replies go through conn.send()."""
    t = msg.get("t")
    device.last_seen_at = now()
    if device.disabled_at and t in ("tel", "evt"):
        # Disabled = read-only: acknowledge so the meter empties its buffer, but store nothing.
        seqs = [i.get("seq") for i in (msg.get("items") or []) if isinstance(i, dict)] if t == "tel" else [msg.get("seq")]
        for sq in seqs:
            _bump_seq(device, sq)
        conn.send({"t": "ack", "last_seq": device.last_seq, "time": now()})
        db.session.commit()
        return
    handler = HANDLERS.get(t)
    if handler is None:
        return  # unknown types are ignored (forward compatibility)
    handler(conn, device, msg)
    db.session.commit()


def h_ping(conn, device, msg):
    conn.send({"t": "pong", "time": now()})


_WIFI_EVERY_S = 60
_wifi_stored = {}  # device pk -> ts of the last stored sample


def _note_wifi(device, msg, hello=False):
    """`wf` = Wi-Fi signal (dBm) of a meter that is on Wi-Fi (in hello and with every batch of readings). A hello without it
    (mesh leaf, older firmware) clears it. Kept in last_state["wifi"]; `at` of the state is not touched."""
    v = msg.get("wf")
    st = device.last_state or {}
    cur = (st.get("wifi") or {}).get("rssi")
    if isinstance(v, (int, float)) and not isinstance(v, bool) and -127 <= v <= -1:
        if cur != int(v):
            device.last_state = {**st, "wifi": {"rssi": int(v)}}
        t = now()
        if t - _wifi_stored.get(device.id, 0) >= _WIFI_EVERY_S:  # the history of the signal: one sample a minute
            _wifi_stored[device.id] = t
            db.session.execute(sqlite_insert(WifiSample).values(device_fk=device.id, ts=t, rssi=int(v)).on_conflict_do_nothing())
    elif hello and "wifi" in st:
        device.last_state = {k: x for k, x in st.items() if k != "wifi"}


def h_hello(conn, device, msg):
    _note_wifi(device, msg, hello=True)
    try:
        up = int(msg.get("up", 0))
    except (TypeError, ValueError):
        up = 0
    conn.boot = msg.get("boot")
    conn.boot_epoch = now() - up
    device.fw = str(msg.get("fw", device.fw or ""))[:32]
    try:
        device.proto = int(msg.get("proto", 1))
    except (TypeError, ValueError):
        device.proto = 1
    if isinstance(msg.get("caps"), dict):
        new_sig = devconfig.hw_signature(msg["caps"])
        # A new channel count that comes from a hardware profile sent by the server is not other hardware.
        same_kind = bool(device.hw_sig and new_sig and "-mc" in device.hw_sig and "-mc" in new_sig
                         and device.hw_sig.split("-")[0] == new_sig.split("-")[0] and msg["caps"].get("hw_cfg"))
        profile_change = hwprofile.profile_change_expected(device, msg.get("hwp"), same_kind)
        if device.hw_sig and new_sig and new_sig != device.hw_sig and not profile_change:
            # Other hardware / firmware type on this ESP32: archive the old history, start clean.
            from . import lifecycle
            lifecycle.hardware_changed(device, msg["caps"], new_sig)
        else:
            caps = dict(device.caps or {})
            caps.update(msg["caps"])
            device.caps = caps
            device.hw_sig = new_sig or device.hw_sig
        if devconfig.fit_channels(device):  # multi-channel meter: channel count known / changed
            device.cfg_ver_wanted = (device.cfg_ver_wanted or 0) + 1
            have = {c.idx for c in device.channels}
            for i in range(devconfig.channel_count(device)):
                if i not in have:
                    device.channels.append(Channel(idx=i, label=f"CH{i + 1}"))
        elif not device.is_mc and devconfig.fit_aux(device):  # single-channel meter: AUX relays known / changed
            device.cfg_ver_wanted = (device.cfg_ver_wanted or 0) + 1
    state = msg.get("state")
    if isinstance(state, dict):
        _apply_state(device, state)
        _reconcile_incidents(device, state)
    hwprofile.on_hello(device, msg.get("hwp"))
    firmware_svc.on_hello(device, msg)  # fw_type, OTA state (docs/protocol.md §14)
    try:
        dev_ver = int(msg.get("cfg_ver", 0))
    except (TypeError, ValueError):
        dev_ver = 0
    if dev_ver == device.cfg_ver_wanted:
        device.cfg_ver_applied = dev_ver
    conn.send({"t": "welcome", "time": now(), "cfg_ver": device.cfg_ver_wanted,
               "last_seq": device.last_seq})
    if not device.link_key and getattr(conn, "direct", True):
        import secrets
        device.link_key = secrets.token_hex(16)  # mesh signing key for meters paired before 0.4
        device.link_up = 0
    if getattr(conn, "direct", True) and device.link_key:
        conn.send({"t": "link_key", "key": device.link_key})  # meter stores it (needed for mesh)
    if dev_ver != device.cfg_ver_wanted:
        conn.send({"t": "cfg", **devconfig.to_device(device.cfg, device.cfg_ver_wanted, device.calib)})
    commands.flush_pending(device, conn)


def _ms(item):
    """Milliseconds of a sub-second reading (meters reading on DRDY), else None."""
    try:
        ms = int(item.get("ms"))
    except (TypeError, ValueError):
        return None
    return ms if 0 <= ms <= 999 else None


RAW_KEEP_S = 30 * 86400   # the pre-zero readings are kept 30 days
_raw_pruned = [0]


def _prune_raw():
    if now() - _raw_pruned[0] < 3600:
        return
    _raw_pruned[0] = now()
    db.session.execute(RawMeasurement.__table__.delete().where(RawMeasurement.ts < now() - RAW_KEEP_S))


def _tel_item(conn, device, item, seq):
    """Store one telemetry item. -> (ts, est, rows, temps)"""
    ts, est = resolve_ts(conn, item)
    rows, raw_e, raws = [], {}, []
    if isinstance(item.get("fr"), list):  # DRDY data mode: one reading per measurement window
        rows, ts = _frame_rows(device, item, seq, ts, est)
    for ch in [] if rows else (item.get("ch") or []):
        if not isinstance(ch, dict):
            continue
        try:
            idx = int(ch.get("i", 0))
        except (TypeError, ValueError):
            continue
        row = {"device_fk": device.id, "gen": device.pair_gen, "ch": idx, "seq": seq, "ts": ts, "time_estimated": est,
               "ms": _ms(item)}
        raw_e[idx] = _f(ch.get("e"))
        for f in FIELDS:
            val = _f(ch.get(f))
            lo, hi = LIMITS[f]
            row[f] = val if val is not None and lo <= val <= hi else None
        rate = repair.rating(device, idx) if device.is_mc else None
        if rate is not None and row["a"] is not None and row["a"] > rate * repair.RATING_MARGIN:
            row["a"] = row["w"] = row["pf"] = None  # far above the clamp's rating: a glitching read, only this reading's values go
        rows.append(row)
        ra, rw = _f(ch.get("ra")), _f(ch.get("rw"))
        if ra is not None or rw is not None:  # the meter sends the pre-zero values of a channel that has a zero
            raws.append({"device_fk": device.id, "gen": device.pair_gen, "ch": idx, "seq": seq, "ts": ts, "a": ra, "w": rw})
    if raws:
        db.session.execute(sqlite_insert(RawMeasurement).values(raws).on_conflict_do_nothing())
        _prune_raw()
    if rows:
        _check_reversed(device, rows)  # before "positive watt only" hides the sign
    if rows:   # Direction (Configuration -> General): negative power as 0 / as positive / unchanged
        direction.apply(direction.get(device), rows)
    if rows:
        res = db.session.execute(sqlite_insert(Measurement).values(rows).on_conflict_do_nothing())
        if res.rowcount is not None and 0 <= res.rowcount < len(rows):
            log.warning("%s: telemetry seq %s: %d of %d readings were already stored (same sequence number), the new ones are ignored; "
                        "last_seq on the server is %s", device.device_id, seq, len(rows) - res.rowcount, len(rows), device.last_seq)
        for ch, ts0 in {(row["ch"], row["ts"] - row["ts"] % 3600) for row in rows}:  # once per channel-hour
            _mark_dirty(device.id, ch, ts0)
    if raw_e:
        energyguard.observe(device, raw_e, conn)  # a corrupted counter: restore it from the last good one
    temps = _store_temps(device, item, ts)
    return ts, est, rows, temps


def h_tel(conn, device, msg):
    """Stores the items. An item that fails is skipped (and acknowledged): else the meter sends the same batch again and again."""
    skip, cur = set(), [None]
    for _ in range(6):
        try:
            return _h_tel(conn, device, msg, skip, cur)
        except Exception:
            if cur[0] is None or cur[0] in skip:
                raise
            log.exception("%s: telemetry item seq %s could not be stored, skipped", device.device_id, cur[0])
            skip.add(cur[0])
            db.session.rollback()
    raise RuntimeError("too many failing telemetry items")


def _h_tel(conn, device, msg, skip, cur):
    _note_wifi(device, msg)
    items = msg.get("items") or []
    newest, latest_t = None, None
    for item in items[:200]:
        if not isinstance(item, dict) or "seq" not in item:
            continue
        try:
            seq = int(item["seq"])
        except (TypeError, ValueError):
            continue
        if seq in skip:
            _bump_seq(device, seq)
            continue
        cur[0] = seq
        ts, est, rows, temps = _tel_item(conn, device, item, seq)
        cur[0] = None
        if not rows and now() - _nodata_logged.get(device.id, 0) > 300:  # (not for every item)
            _nodata_logged[device.id] = now()
            log.info("%s: telemetry seq %s has no channel data (%s)", device.device_id, seq, item.get("se") or "no AC / no values")
        if temps is not None and (latest_t is None or ts >= latest_t[1]):
            latest_t = (temps[0], ts, temps[1])
        _bump_seq(device, seq)
        if newest is None or ts >= newest["ts"]:
            last = [r for r in rows if r["seq"] == rows[-1]["seq"]] if rows else []  # (DRDY: the last window)
            newest = {"ts": ts, "est": est, "ch": [
                {"i": r["ch"], **{f: r[f] for f in FIELDS}} for r in last]}
            if not rows:  # no channel data: sensor error, or no AC
                newest["err"] = str(item.get("se") or "no_ac")[:10]
    prev = device.last_reading or {}
    if newest is not None:  # temperatures come every TEMP_READ_MS only: keep the latest ones
        if latest_t is not None and latest_t[1] >= prev.get("t_ts", 0):
            newest["t"], newest["t_ts"] = latest_t[0], latest_t[1]
            if latest_t[2] is not None:
                newest["rh"] = latest_t[2]
        elif prev.get("t") is not None:
            newest["t"], newest["t_ts"] = prev["t"], prev.get("t_ts")
            if prev.get("rh") is not None:
                newest["rh"] = prev["rh"]
    if newest is not None and newest["ts"] >= prev.get("ts", 0):
        if not newest["ch"]:
            # Show that there is no current reading (not the old values), and keep when the last good one was.
            newest["last_ok_ts"] = prev.get("ts") if prev.get("ch") else prev.get("last_ok_ts")
        device.last_reading = newest
    _session_progress(device, items)
    _log_tel(device, items, newest)
    conn.send({"t": "ack", "last_seq": device.last_seq, "time": now()})


_tel_logged = {}


def _log_tel(device, items, newest):
    """One line a minute per meter about what arrives (what a stuck meter sends is otherwise invisible in the log)."""
    if now() - _tel_logged.get(device.id, 0) < 60:
        return
    _tel_logged[device.id] = now()
    seqs = [i.get("seq") for i in items if isinstance(i, dict) and isinstance(i.get("seq"), int)]
    tss = [i.get("ts") for i in items if isinstance(i, dict) and isinstance(i.get("ts"), (int, float))]
    log.info("%s: telemetry %d item(s), seq %s..%s, ts %s..%s (server time %s), newest reading ts %s, last_seq now %s", device.device_id,
             len(items), min(seqs, default="-"), max(seqs, default="-"), min(tss, default="-"), max(tss, default="-"), now(),
             (newest or {}).get("ts", "-"), device.last_seq)


# Reversed current clamp: clear negative power with real current for a while (thresholds: Configuration -> General -> Wrong-way clamp).


def _check_reversed(device, rows):
    """A clamp fitted the wrong way round reads negative power (e.g. -660 W) and the rbAmp counts no kWh
    for it, so its kWh limit never triggers. Flag the channel (dashboard / Info badge + one Meter status
    notification) whatever Direction says, when the option "Wrong-way clamp" is on; clear positive power clears the flag. Small
    negatives with no load (noise) are ignored."""
    st = dict(device.last_state or {})
    cc = direction.clamp_cfg(device)
    rev_w, rev_a, rev_s = -cc["w"], cc["a"], cc["s"]
    if not cc["on"]:   # Configuration -> General -> Wrong-way clamp (default off)
        if st.get("clamp_rev"):
            st.pop("clamp_rev")
            device.last_state = st
        return
    rev = {k: dict(v) for k, v in (st.get("clamp_rev") or {}).items()}
    changed = False
    for r in sorted(rows, key=lambda x: (x["ts"], x.get("ms") or 0)):
        w, a = r["w"], r["a"]
        if w is None:
            continue
        key = str(r["ch"])
        cur = rev.get(key) or {}
        if w <= rev_w and (a is None or abs(a) >= rev_a):
            if cur.get("since") is None:
                cur["since"] = r["ts"]
            cur["w"] = round(w, 1)
            if not cur.get("flag") and r["ts"] - cur["since"] >= rev_s:
                cur["flag"] = True
                name = device.channel_name(r["ch"]) if device.is_mc else "Meter"
                notify.notify(device, "meter_status",
                              f"{name}: negative power ({w:.0f} W). The current clamp may be fitted the wrong way "
                              "round: turn it over. Its kWh is not counted until then, so its kWh limit cannot trigger.")
                server_event(device, "clamp_reversed", {"ch": r["ch"], "w": round(w, 1)})
            rev[key] = cur
            changed = True
        elif w > -rev_w and cur:
            if cur.get("flag"):
                server_event(device, "clamp_ok", {"ch": r["ch"], "w": round(w, 1)})
            rev.pop(key, None)
            changed = True
    if changed:
        st["clamp_rev"] = rev
        device.last_state = st


def _store_temps(device, item, ts):
    """Telemetry item "t": [T1, T2 ...] degC (null = sensor not readable). Returns the list, or None."""
    t = item.get("t")
    if not isinstance(t, list):
        return None
    vals = []
    for v in t[:8]:
        c = _f(v)
        vals.append(c if c is not None and -60 <= c <= 130 else None)
    hum = item.get("rh") if isinstance(item.get("rh"), list) else []
    rhs = [(_f(hum[i]) if i < len(hum) else None) for i in range(len(vals))]
    rhs = [h if h is not None and 0 <= h <= 100 else None for h in rhs]
    rows = [{"device_fk": device.id, "idx": i, "ts": ts, "c": c, "rh": rhs[i]} for i, c in enumerate(vals) if c is not None]
    if rows:  # a re-sent item (no ack yet) is stored once
        db.session.execute(sqlite_insert(Temperature).values(rows).on_conflict_do_nothing())
    return vals, (rhs if any(h is not None for h in rhs) else None)


FRAMES_PER_ITEM = 64


def _frame_rows(device, item, seq, ts, est):
    """DRDY data mode item: {"ts", "hz", "e": [kWh per channel], "fr": [[ms after ts, V, A1, W1, PF1, A2, ...], ...]}.
    Returns (rows, ts of the last window). Each window gets its own (negative) seq so it is stored once and
    never collides with the seq of a normal item; the order comes from ts + ms."""
    rows, last_ts = [], ts
    frames = [f for f in item["fr"][:FRAMES_PER_ITEM] if isinstance(f, list) and len(f) >= 2]
    energies = item.get("e") if isinstance(item.get("e"), list) else []
    hz = _f(item.get("hz"))
    for k, fr in enumerate(frames):
        try:
            off = max(0, int(fr[0]))
        except (TypeError, ValueError):
            continue
        t, ms = ts + off // 1000, off % 1000
        n = (len(fr) - 2) // 3
        for i in range(n):
            vals = {"v": _f(fr[1]), "a": _f(fr[2 + 3 * i]), "w": _f(fr[3 + 3 * i]), "pf": _f(fr[4 + 3 * i]), "hz": hz,
                    "e": _f(energies[i]) if k == len(frames) - 1 and i < len(energies) else None}
            row = {"device_fk": device.id, "gen": device.pair_gen, "ch": i, "seq": -(seq * FRAMES_PER_ITEM + k),
                   "ts": t, "ms": ms, "time_estimated": est}
            for f in FIELDS:
                lo, hi = LIMITS[f]
                row[f] = vals[f] if vals[f] is not None and lo <= vals[f] <= hi else None
            rows.append(row)
        last_ts = t
    return rows, last_ts


def _session_progress(device, items):
    """Telemetry items carry {"s": {"sid", "kwh"}}: keep "session used" current between state messages.
    Multi-channel meters in independent mode send {"ss": [{"ch", "sid", "kwh"}, ...]}."""
    latest_ss = None
    for item in items[:200]:
        if isinstance(item, dict) and isinstance(item.get("ss"), list):
            latest_ss = item["ss"]
    if latest_ss is not None:
        st = dict(device.last_state or {})
        known = {s.get("ch"): dict(s) for s in st.get("sessions") or [] if isinstance(s, dict)}
        for p in latest_ss:
            if not isinstance(p, dict) or not isinstance(p.get("sid"), int) or _kwh(p.get("kwh")) is None:
                continue
            cur = known.get(p.get("ch"))
            if cur is None or cur.get("sid") != p["sid"]:
                continue  # a session we have no state for yet: the next state message brings it
            cur["kwh"] = _kwh(p["kwh"])
            if p.get("kwh_t") is not None:  # the meter's own tared value (its limit), docs/protocol.md §13.5
                cur["kwh_t"] = _kwh(p["kwh_t"])
            s = Session.query.filter_by(device_fk=device.id, gen=device.pair_gen, sid=p["sid"]).first()
            if s is not None and s.ended_at is None:
                s.kwh_used = cur["kwh"]
        st["sessions"] = [known[k] for k in sorted(known, key=lambda x: -1 if x is None else x)]
        device.last_state = st
        return
    latest = None
    for item in items[:200]:
        if isinstance(item, dict) and isinstance(item.get("s"), dict) and isinstance(item["s"].get("sid"), int):
            latest = item["s"]
    if latest is None:
        return
    kwh = _kwh(latest.get("kwh"))
    st = dict(device.last_state or {})
    sess = dict(st.get("sess") or {})
    if kwh is None or sess.get("sid") not in (None, latest["sid"]):
        return  # older session than the one we know: ignore
    sess["sid"], sess["kwh"] = latest["sid"], kwh
    if latest.get("kwh_t") is not None:
        sess["kwh_t"] = _kwh(latest.get("kwh_t"))
    st["sess"] = sess
    device.last_state = st
    s = Session.query.filter_by(device_fk=device.id, gen=device.pair_gen, sid=latest["sid"]).first()
    if s is not None and s.ended_at is None:
        s.kwh_used = kwh


def _relay_log(conn, device, msg, seq):
    """Event "rl": {"r": relay number (0 = all off after a restart), "s": 0 | 1, "w": reason number}."""
    try:
        relay, state, why = int(msg.get("r")), int(msg.get("s")), int(msg.get("w", 0))
    except (TypeError, ValueError):
        return   # a malformed entry is acknowledged and dropped (it must not block the meter's queue)
    if relay < 0 or relay > 255 or state not in (0, 1):
        return
    if RelayLog.query.filter_by(device_fk=device.id, gen=device.pair_gen, seq=seq).first() is not None:
        return
    ts, est = resolve_ts(conn, msg)
    detail = "".join(ch for ch in str(msg.get("x") or "") if ch.isprintable())[:40] or None
    db.session.add(RelayLog(device_fk=device.id, gen=device.pair_gen, seq=seq, ts=ts, relay=relay, state=bool(state),
                            why=why, detail=detail, time_estimated=est))


def h_evt(conn, device, msg):
    if "seq" not in msg:
        return
    try:
        seq = int(msg["seq"])
    except (TypeError, ValueError):
        return
    if msg.get("e") == "rl":   # relay log: its own table (a short row per change), not the event list
        _relay_log(conn, device, msg, seq)
        _bump_seq(device, seq)
        conn.send({"t": "ack", "last_seq": device.last_seq, "time": now()})
        return
    exists = Event.query.filter_by(device_fk=device.id, gen=device.pair_gen, seq=seq).first()
    if exists is None:
        ts, est = resolve_ts(conn, msg)
        data = {k: v for k, v in msg.items() if k not in ("t", "id", "seq", "ts", "tv", "e", "ch", "boot")}
        ch = msg.get("ch")
        ev = Event(device_fk=device.id, gen=device.pair_gen, seq=seq, ts=ts, type=str(msg.get("e", "unknown"))[:32],
                   ch=ch if isinstance(ch, int) else None, data=data, time_estimated=est)
        db.session.add(ev)
        db.session.flush()
        try:
            process_event(device, ev)
        except Exception:  # the event stays stored; a failing side effect must not block the meter's queue
            log.exception("%s: event %s (seq %s) could not be processed, skipped", device.device_id, ev.type, seq)
            db.session.rollback()
            device = db.session.get(Device, device.id)
            ev = Event(device_fk=device.id, gen=device.pair_gen, seq=seq, ts=ts, type=str(msg.get("e", "unknown"))[:32],
                       ch=ch if isinstance(ch, int) else None, data=data, time_estimated=est)
            db.session.add(ev)
            db.session.flush()
    _bump_seq(device, seq)
    conn.send({"t": "ack", "last_seq": device.last_seq, "time": now()})


def h_state(conn, device, msg):
    _apply_state(device, msg)


def h_cfg_ack(conn, device, msg):
    try:
        ver = int(msg.get("ver", 0))
    except (TypeError, ValueError):
        return
    if msg.get("ok"):
        if ver >= device.cfg_ver_applied:
            device.cfg_ver_applied = ver
        device.cfg_error = None
        server_event(device, "config_applied", {"ver": ver})
    else:
        device.cfg_error = str(msg.get("err", "rejected"))[:200]
        server_event(device, "config_rejected", {"ver": ver, "err": device.cfg_error})


def h_info(conn, device, msg):
    """Answer to "Get meter info"."""
    keep = ("ip", "ssid", "rssi", "mac", "heap", "heap_min", "psram", "psram_free", "fw", "hw", "hw_info",
            "bat_v", "bat_pct", "uptime", "boot", "core", "chip", "flash", "outbox", "time_src",
            "link", "gateway", "mesh_ch", "leaves", "stack", "reset", "boot_reset", "reset_kept", "prev_up", "sensor", "kind", "clock", "rtc", "relay_sw", "i2c_recov", "sensor_detail", "relay_board", "clamps",
            "sensor_boards", "temp_sensors", "transport", "mqtt", "wifi_net", "wifi2", "cfgh", "tx", "fw_sha", "ota", "nvs")
    device.last_info = {k: msg[k] for k in keep if k in msg}
    device.last_info_at = now()


def h_cmd_ack(conn, device, msg):
    res = msg.get("res") if isinstance(msg.get("res"), dict) else None
    if res is not None and msg.get("detail"):
        res = dict(res, detail=str(msg["detail"])[:80])
    elif res is None and msg.get("detail"):
        res = {"detail": str(msg["detail"])[:80]}
    cmd = commands.ack(device, msg.get("ref"), msg.get("ok"), msg.get("err"), res)
    if cmd is not None and cmd.c in ("hw_profile", "hw_cancel"):
        hwprofile.on_ack(device, cmd, msg.get("ok"), msg.get("err"), res)
    elif cmd is not None and cmd.c == "sensor_check":
        calib.on_ack(device, cmd, msg.get("ok"), msg.get("err"))
    elif cmd is not None and cmd.c == "ota":
        firmware_svc.on_cmd_ack(device, cmd)
        if msg.get("ok") and getattr(conn, "direct", True):
            # Close the meter's connection right after it accepted the update: a meter with an older firmware keeps it open while it
            # downloads (two TLS sessions at once, little free memory: it restarted instead). Without it the download has the memory.
            conn.close(1000)


HANDLERS = {
    "ping": h_ping,
    "hello": h_hello,
    "tel": h_tel,
    "evt": h_evt,
    "state": h_state,
    "cfg_ack": h_cfg_ack,
    "cmd_ack": h_cmd_ack,
    "info": h_info,
}


# ---------------------------------------------------------------- state / events

def _apply_state(device, state):
    keys = ("relay", "tripped", "tamper", "ups", "ac", "sess", "volt_out", "sensor_err", "mode", "sessions", "no_sensor", "aux",
            "temp_high", "bat", "board_lost", "drdy_live")
    clean = {k: state[k] for k in keys if k in state}
    for key in ("sess", "sessions"):   # kWh values that are not credible are shown as 0 (see _kwh)
        blocks = clean.get(key)
        for blk in ([blocks] if isinstance(blocks, dict) else blocks if isinstance(blocks, list) else []):
            if isinstance(blk, dict):
                for k in ("kwh", "kwh_t"):
                    if k in blk and _kwh(blk[k]) is None:
                        blk[k] = 0.0
    merged = dict(device.last_state or {})
    if "relay" in state:  # a full state: flags that are only sent while true are cleared when missing
        for k in ("volt_out", "sensor_err", "no_sensor", "aux", "temp_high", "board_lost"):
            merged.pop(k, None)
        if "mode" in state:  # multi-channel: shared sends "sess", independent "sessions"
            merged.pop("sess", None)
            merged.pop("sessions", None)
    merged.update(clean)
    merged["at"] = now()
    device.last_state = merged
    sessions = [clean.get("sess")] + list(clean.get("sessions") or [])
    for sess in sessions:
        if isinstance(sess, dict) and isinstance(sess.get("sid"), int) and sess["sid"] > 0:
            s = _session(device, sess["sid"], sess.get("ch"))
            if s.ended_at is not None and device.is_mc:
                continue  # ended: its numbers come from session_end (a slot may now count differently)
            if sess.get("start"):
                s.started_at = s.started_at or int(sess["start"])
            s.kwh_used = _kwh(sess.get("kwh")) or 0.0
            s.kwh_max = _r4(_f(sess.get("max"))) or 0.0
            if s.ended_at is None:  # the meter's current session: older open ones of this slot are over
                close_older_sessions(device, s, s.started_at)


def _session_stats(raw):
    out = {}
    try:
        out["n"] = int(raw.get("n") or 0)
    except (TypeError, ValueError):
        out["n"] = 0
    for k in ("v", "a", "w"):
        vals = raw.get(k)
        if isinstance(vals, list) and len(vals) == 3:
            nums = [_f(x) for x in vals]
            if all(x is not None for x in nums):
                out[k] = nums
    return out


def close_older_sessions(device, cur, at):
    """A meter runs one session per slot (the whole meter, or one channel in independent mode). When session N
    starts, an older one of the same slot that is still open lost its session_end on the way: close it at the
    start of N (its kWh stays the last value received)."""
    q = Session.query.filter(Session.device_fk == device.id, Session.gen == device.pair_gen,
                             Session.sid < cur.sid, Session.ended_at.is_(None))
    q = q.filter(Session.ch.is_(None)) if cur.ch is None else q.filter(Session.ch == cur.ch)
    n = 0
    for old in q.all():
        old.ended_at = max(at or now(), old.started_at or 0)
        old.end_reason = "next"
        n += 1
    if n:
        log.info("%s: closed %d session(s) without a session_end before session %s", device.device_id, n, cur.sid)
    return n


def _session(device, sid, ch=None, authoritative=False):
    """The session record. `ch` (multi-channel independent mode) is taken when the record is created
    or from session_start (authoritative); a state report may list an old shared session under a slot."""
    s = Session.query.filter_by(device_fk=device.id, gen=device.pair_gen, sid=sid).first()
    new = s is None
    if new:
        s = Session(device_fk=device.id, gen=device.pair_gen, sid=sid)
        db.session.add(s)
        db.session.flush()
    if device.is_mc and (new or authoritative):
        s.ch = ch if isinstance(ch, int) else None
    return s


def _reconcile_incidents(device, state):
    """Close incidents whose end event was lost; open ones whose start was missed."""
    t = now()
    checks = []
    if "tamper" in state:
        checks.append(("tamper", bool(state["tamper"])))
    if "ups" in state:
        checks.append(("ups", bool(state["ups"])))
    if "ac" in state:
        checks.append(("power", state["ac"] is False))
    relays = state.get("relay") or []
    if relays and all(isinstance(r, dict) and "tripped" in r for r in relays):  # multi-channel: per channel
        for r in relays:
            checks.append(("trip", bool(r.get("tripped")), r.get("i")))
    elif "tripped" in state:
        checks.append(("trip", bool(state["tripped"])))
    if "relay" in state:  # full state message: sensor_err is only sent while there is one
        checks.append(("sensor", bool(state.get("sensor_err"))))
        checks.append(("board", bool(state.get("board_lost"))))
    for check in checks:
        itype, active, ch = check[0], check[1], (check[2] if len(check) > 2 else None)
        open_inc = incidents.find_open(device.id, itype, ch)
        if active and open_inc is None:
            incidents.open_incident(device.id, itype, t, ch=ch, detail={"opened_by": "state_sync"})
        elif not active and open_inc is not None:
            incidents.close_incident(device.id, itype, t, ch=ch, detail={"closed_by": "state_sync"})


def _chp(device, ev):
    """'CH1 Kitchen: ' for events of one channel of a multi-channel meter, else ''."""
    return f"{device.channel_name(ev.ch)}: " if device.is_mc and isinstance(ev.ch, int) else ""


def process_event(device, ev):
    d = ev.data or {}
    est = ev.time_estimated
    e = ev.type
    mch = ev.ch if device.is_mc and isinstance(ev.ch, int) else None  # per-channel incidents (multi-channel)
    if e == "overcurrent":
        incidents.open_incident(device.id, "trip", ev.ts, ch=mch, event=ev, estimated=est,
                                detail={"a": d.get("val"), "limit": _r4(_f(d.get("limit"))), "ch": ev.ch})
        notify.notify(device, "max_amp", f"{_chp(device, ev)}Over-current trip: {d.get('val')} A", ch=ev.ch)
    elif e == "trip_reset":
        incidents.close_incident(device.id, "trip", ev.ts, ch=mch, event=ev, estimated=est,
                                 detail={"reset_by": d.get("by"), "reset_src": d.get("src")})
    elif e == "reboot_pending":   # a reboot asked on the Configuration page (General): countdown running
        notify.notify(device, "reboot_pending", f"Meter restarts in {int(d.get('in_s') or 0)} s (reboot requested)")
    elif e == "reboot_cancelled":
        notify.notify(device, "reboot_pending", "The requested reboot was cancelled")
    elif e in ("hw_reboot_pending", "hw_active", "hw_rollback"):
        hwprofile.on_event(device, ev)
    elif e in ("ota_progress", "ota_failed", "ota_ok"):  # firmware update over the air (docs/protocol.md §14)
        firmware_svc.on_event(device, ev)
    elif e == "sensor_check":  # result of a sensor check (Zero & Tare wizard)
        calib.on_event(device, ev)
    elif e == "relay_error":
        notify.notify(device, "sensor_error", "Relay board not answering on I2C: the relays cannot be switched")
    elif e == "relay_ok":
        notify.notify(device, "sensor_error", "Relay board answering again")
    elif e == "tamper_open":
        act = d.get("action")  # only when Tamper Protection is enabled on the meter
        incidents.open_incident(device.id, "tamper", ev.ts, event=ev, estimated=est,
                                detail={"action": act} if act else None)
        what = {"end": ": session ended", "hold": ": relay off until closed"}.get(act, "")
        notify.notify(device, "panel_open", f"Panel opened (tamper switch){what}")
    elif e == "tamper_close":
        incidents.close_incident(device.id, "tamper", ev.ts, event=ev, estimated=est)
    elif e == "ups_on":  # UPS signal input of the meter (firmware UPS_ENABLE)
        incidents.open_incident(device.id, "ups", ev.ts, event=ev, estimated=est)
        notify.notify(device, "ups", "Mains failed: running on UPS power")
    elif e == "ups_off":
        incidents.close_incident(device.id, "ups", ev.ts, event=ev, estimated=est)
        notify.notify(device, "ups", "Mains is back: no longer on UPS power")
    elif e == "voltage_out":
        def num(x):
            return f"{float(x):g}" if x not in (None, "", 0, 0.0) else "–"
        lim = f"{num(d.get('min'))}–{num(d.get('max'))} V"
        incidents.open_incident(device.id, "voltage", ev.ts, event=ev, estimated=est,
                                detail={"v": d.get("v"), "dir": d.get("dir"), "range": lim, "action": d.get("action")})
        what = {"end": "session ended", "hold": "relay off until back in range"}.get(d.get("action"), "power kept on")
        notify.notify(device, "voltage_range",
                      f"Voltage {'too low' if d.get('dir') == 'low' else 'too high'}: {d.get('v')} V "
                      f"(range {lim}): {what}")
    elif e == "sensor_error":
        kind = d.get("kind")
        incidents.open_incident(device.id, "sensor", ev.ts, event=ev, estimated=est,
                                detail={"kind": kind, "after_s": d.get("after_s"), "action": d.get("action")})
        why = ("garbled replies (wiring / noise)" if kind == "bad"
               else "sensor not responding (sensor or wiring fault)" if device.is_mc
               else "sensor not responding (sensor or wiring fault, or no "
               + ("DC supply" if device.kind == "dc" else "AC power") + ")")
        what = {"end": "session ended", "hold": "relay off until readings return"}.get(d.get("action"), "power kept on")
        notify.notify(device, "sensor_error", f"Sensor error: no valid reading for {d.get('after_s', '?')} s, {why}: {what}")
    elif e == "sensor_ok":
        incidents.close_incident(device.id, "sensor", ev.ts, event=ev, estimated=est)
    elif e == "wifi_change":  # answer to the server's set_wifi command
        if d.get("ok"):
            notify.notify(device, "meter_status", f"Wi-Fi changed: the meter is now on '{d.get('ssid', '?')}'")
        else:
            notify.notify(device, "meter_status",
                          f"Wi-Fi change failed (could not connect): the meter stays on '{d.get('ssid', '?')}'")
    elif e == "wifi_backup":  # the meter moved to its backup Wi-Fi, or back to the main one
        if d.get("on"):
            notify.notify(device, "meter_status", f"Main Wi-Fi not reachable: the meter is on its backup Wi-Fi '{d.get('ssid', '?')}'")
        else:
            notify.notify(device, "meter_status", f"The meter is back on its main Wi-Fi '{d.get('ssid', '?')}'")
    elif e == "temp_high":
        incidents.open_incident(device.id, "temp", ev.ts, event=ev, estimated=est,
                                detail={"i": d.get("i"), "c": d.get("c"), "max": d.get("max"), "action": d.get("action")})
        what = {"end": "session ended", "hold": "relay off until it cools down"}.get(d.get("action"), "power kept on")
        sensor = f"T{int(d['i']) + 1}" if str(d.get("i", "")).isdigit() else "A sensor"
        notify.notify(device, "temp_high", f"Temperature too high: {sensor} {d.get('c')} °C (limit {d.get('max')} °C): {what}")
    elif e == "temp_ok":
        incidents.close_incident(device.id, "temp", ev.ts, event=ev, estimated=est, detail={"c_back": d.get("c")})
    elif e == "voltage_ok":
        incidents.close_incident(device.id, "voltage", ev.ts, event=ev, estimated=est, detail={"v_back": d.get("v")})
    elif e == "board_fault":  # rbAmp boards share one supply: a board without voltage (wire loose / cut)
        try:
            mask = int(d.get("lost") or 0) & 0xFF
        except (TypeError, ValueError):
            mask = 0
        names = ", ".join(f"B{i + 1}" for i in range(8) if mask >> i & 1)
        if mask:
            inc = incidents.open_incident(device.id, "board", ev.ts, event=ev, estimated=est, detail={"boards": names})
            if inc is None:  # already open: the set of boards changed
                cur = incidents.find_open(device.id, "board")
                if cur is not None:
                    cur.detail = {**(cur.detail or {}), "boards": names}
            notify.notify(device, "board_fault",
                          f"Board {names} has no voltage (loose or cut voltage wire): no readings for its channels")
        else:
            incidents.close_incident(device.id, "board", ev.ts, event=ev, estimated=est)
            notify.notify(device, "board_fault", "All boards have voltage again")
    elif e == "ac_lost":
        incidents.open_incident(device.id, "power", ev.ts, event=ev, estimated=est)
        merge_power_into_offline(device)
        notify.notify(device, "no_voltage", "No voltage (DC supply lost)" if device.kind == "dc" else "No voltage (AC power lost)")
    elif e == "ac_restored":
        incidents.close_incident(device.id, "power", ev.ts, event=ev, estimated=est)
    elif e == "quota":
        # action: end (power off, session ends now) | hold (power off, session ends at its time
        # limit) | warn (power stays on).
        action = d.get("action") or "end"
        kwh = d.get("kwh", "?")
        pre = _chp(device, ev)
        if action == "end":
            # Close the session record here as well, so it ends at the limit even if the
            # meter's session_end arrives late or never.
            sid = commands.session_state(device, mch).get("sid")
            if isinstance(sid, int):
                s = _session(device, sid)
                if s.ended_at is None:
                    s.ended_at, s.end_reason = ev.ts, "quota"  # kWh used: from session_end (raw)
            notify.notify(device, "kwh_exceeded", f"{pre}Session kWh limit reached ({kwh} kWh): power off, session ended", ch=ev.ch)
        elif action == "hold":
            notify.notify(device, "kwh_exceeded",
                          f"{pre}Session kWh limit reached ({kwh} kWh): power off until the session ends or is renewed", ch=ev.ch)
        else:
            notify.notify(device, "kwh_exceeded", f"{pre}Session kWh limit exceeded ({kwh} kWh): power kept on", ch=ev.ch)
    elif e == "next_session":
        # The meter carried out its Schedule Next Session itself (it may have been offline at that time): see services/nextsession.py
        from . import nextsession
        nextsession.device_applied(device, mch if device.is_mc and device.mc_mode == "independent" else None, d.get("at"))
    elif e == "session_start":
        sid = d.get("sid")
        if isinstance(sid, int):
            s = _session(device, sid, mch, authoritative=True)
            s.started_at = ev.ts
            s.auto = bool(d.get("auto"))
            cur, price = settings.price(device)
            if price is not None and s.price_per_kwh is None:
                s.price_per_kwh, s.currency = price, cur
            s.kwh_max = _r4(_f(d.get("max"))) or s.kwh_max
            close_older_sessions(device, s, ev.ts)
        first = sid == 1 or (device.is_mc and isinstance(sid, int) and sid <= devconfig.channel_count(device)
                             and not d.get("auto") and Session.query.filter_by(device_fk=device.id, gen=device.pair_gen)
                             .filter(Session.ended_at.isnot(None)).count() == 0)
        if not first:  # the very first session(s) after pairing are not a "renew"
            notify.notify(device, "session_renew",
                          _chp(device, ev) + ("Session auto-renewed" if d.get("auto") else "Session renewed"), ch=ev.ch)
    elif e == "session_end":
        sid = d.get("sid")
        if isinstance(sid, int):
            s = _session(device, sid, mch)
            if s.ended_at is None:  # keep the first end (e.g. the kWh limit), not a later Renew
                s.ended_at = ev.ts
                s.end_reason = str(d.get("reason", ""))[:16] or None
            if d.get("kwh") is not None:  # always the raw kWh
                s.kwh_used = _kwh(d.get("kwh")) or 0.0
            if isinstance(d.get("sum"), dict):  # min / max / avg of the session
                s.stats = _session_stats(d["sum"])
        reason = str(d.get("reason", ""))
        if reason not in ("manual", "next", "auto", "daily"):  # a renew ends the old session too: that has its own notification
            label = {"quota": "kWh limit reached", "expired": "time limit reached", "voltage": "voltage out of range",
                     "tamper": "panel opened", "sensor": "sensor error", "temp": "temperature too high", "stopped": "ended by a user",
                     "mode": "mode changed", "disabled": "meter disabled", "ch_disabled": "channel disabled",
                     "hw_change": "hardware change", "restart": "restart"}.get(reason, reason or "ended")
            kwh = d.get("kwh")
            notify.notify(device, "session_end", f"{_chp(device, ev)}Session ended ({label})" + (f": {kwh} kWh" if kwh is not None else ""), ch=ev.ch)
    elif e == "server_back":
        g = grace_s(device)
        since = d.get("since")
        if g > 0 and isinstance(since, (int, float)) and 0 <= ev.ts - since < g:
            # The meter could not reach the server only briefly: drop both its events (no spam)
            lost = (Event.query.filter_by(device_fk=device.id, type="server_lost")
                    .filter(Event.ts >= since - 5).order_by(Event.id.desc()).first())
            if lost is not None:
                db.session.delete(lost)
            db.session.delete(ev)
            return
        last_off = (Incident.query
                    .filter_by(device_fk=device.id, type="offline")
                    .order_by(Incident.id.desc()).first())
        if last_off is not None:
            detail = dict(last_off.detail or {})
            detail["device_back_at"] = ev.ts
            if d.get("since"):
                detail["device_lost_at"] = d.get("since")
            last_off.detail = detail


def mark_all_offline_on_startup():
    """Server just started: devices marked online lost their connection while we were down."""
    t = now()
    for device in Device.query.filter(Device.online.is_(True)).all():
        device.online = False
        ev = server_event(device, "disconnected", {"reason": "server_down"}, ts=t)
        incidents.open_incident(device.id, "offline", device.last_seen_at or t, event=ev,
                                detail={"cause": "server_down"})
    db.session.commit()
