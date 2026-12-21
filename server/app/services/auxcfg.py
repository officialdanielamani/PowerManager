"""AUX relay configuration: name + automation (manual / schedule / event) per AUX relay.

Stored in device.cfg["aux"] in display form (local "HH:MM", day list) and sent to the meter as minutes of
the local day + a day bit mask, with "tz_min" (UTC offset of the display time zone) so the meter evaluates
schedules in local time on its own, also offline. See docs/protocol.md (config "aux").
"""
from datetime import date, datetime, timezone

from . import settings

MODES = {"manual": "Manual (ON / OFF buttons)", "schedule": "Schedule", "event": "Event"}
SOURCES = {"temp": "Temperature", "hum": "Humidity", "amp": "Current (A)", "watt": "Power (W)",
           "kwh": "kWh balance", "session": "Session", "tamper": "Tamper", "trip": "Over-current trip",
           "volt": "Voltage protection", "wifi": "No Wi-Fi", "server": "No server / internet",
           "ups": "UPS power (mains failed)", "bat": "Battery %", "reboot": "Wait for reboot (hardware change)",
           "relay": "Another relay (mirror)"}
UNITS = {"temp": "°C", "hum": "%RH", "amp": "A", "watt": "W", "kwh": "kWh", "bat": "%"}
FLAGS = ("tamper", "trip", "volt", "wifi", "server", "ups", "reboot")  # on / off conditions ("active" or "not active")
DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
SCHED_MAX = 14
EV_MAX = 3   # conditions per AUX relay in event mode, OR-ed (docs/protocol.md §8)
TOTAL = 255  # amp / watt of all channels together
ANY = 254    # any channel


def temp_count(device):
    if device is None:
        return 1
    return max(int((device.caps or {}).get("temp") or 0), len((device.last_reading or {}).get("t") or []))


def aux_name(device, j):
    """The name given to AUX relay j (Configuration -> AUX relays), or ""."""
    conf = (device.cfg or {}).get("aux") or []
    return (conf[j].get("name") or "") if 0 <= j < len(conf) and isinstance(conf[j], dict) else ""


def relays(device):
    """The relays of the meter an AUX relay can mirror: [{"n": relay number, "label": "Board A relay 2", "owner": "CH2 Kitchen" |
    "AUX2" | "the measured line", "aux": index of the AUX relay or None}]. rbAmp meters: from the hardware profile; the single-channel
    meter reports the number of its relays (caps.relay_n) and the relay of the measured line (caps.ch_relay) and its AUX relays say
    their relay numbers in the state."""
    from . import hwprofile
    if device is None:
        return []
    caps = device.caps or {}
    prof = device.hw_current if (device.hw_current or {}).get("relays") else None
    ch_of, aux_no = {}, []
    if prof:
        total = hwprofile.relay_total(prof)
        for i, c in enumerate(prof.get("ch") or []):
            if c.get("rb"):
                ch_of[hwprofile.relay_number(prof, c.get("rb"), c.get("ro"))] = device.channel_name(i)
        aux_no = hwprofile.aux_numbers(prof)
        label = lambda n: hwprofile.relay_label(prof, n)   # noqa: E731
    else:
        aux_no = [int(a["relay"]) for a in (device.last_state or {}).get("aux") or []
                  if isinstance(a, dict) and isinstance(a.get("relay"), int)]
        total = max([int(caps.get("relay_n") or 0)] + aux_no)
        if "ch_relay" in caps:   # single-channel meter: every relay except the measured line's is an AUX relay
            line = int(caps.get("ch_relay") or 0)
            if line:
                ch_of[line] = "the measured line"
            aux_no = [n for n in range(1, total + 1) if n != line]
        label = lambda n: f"Relay {n}"   # noqa: E731
    out = []
    for n in range(1, total + 1):
        j = aux_no.index(n) if n in aux_no else None
        out.append({"n": n, "label": label(n), "aux": j,
                    "owner": ch_of.get(n) or (f"AUX{j + 1}" + (f" {aux_name(device, j)}" if aux_name(device, j) else "") if j is not None else "")})
    return out


def sources(device):
    """Event sources this meter can use: only what its firmware was built with (hello.caps) - no
    temperature / humidity without the sensor, no tamper / UPS / battery without that part."""
    if device is None:
        return dict(SOURCES)
    caps = device.caps or {}
    need = {"temp": temp_count(device), "hum": temp_count(device) and caps.get("hum"), "tamper": caps.get("tamper"),
            "volt": caps.get("voltage") is not False, "ups": caps.get("ups"), "bat": caps.get("battery"), "reboot": caps.get("hw_cfg"),
            "relay": len(relays(device)) > 1}
    return {k: label for k, label in SOURCES.items() if need.get(k, True)}


def default():
    return {"name": "", "mode": "manual", "override": False, "else": "off", "sched": [], "events": [], "ev_on": True,
            "hide": False}


def norm(a):
    """One stored AUX entry: missing keys get their defaults, at most EV_MAX event conditions."""
    a = dict(default(), **(a or {}))
    a["events"] = [e for e in (a.get("events") or []) if isinstance(e, dict)][:EV_MAX]
    return a


def fit(items, n):
    """Pad / trim a stored AUX list to n relays."""
    return [norm(a) for a in (list(items or []) + [None] * n)[:n]]


def _hhmm(raw):
    try:
        h, m = str(raw or "").strip().split(":")[:2]
        h, m = int(h), int(m)
        return f"{h:02d}:{m:02d}" if 0 <= h <= 23 and 0 <= m <= 59 else None
    except ValueError:
        return None


def _minutes(hhmm):
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def _date(raw):
    try:
        d = date.fromisoformat(str(raw or "").strip())
        return d if 2020 <= d.year <= 2199 else None
    except ValueError:
        return None


def parse_sched(form, pref, j, errors, label):
    """Schedule rows of the form (fields <pref>_s<k>_use_<j> ...): an AUX relay ("aux") or the relay of a channel ("chr")."""
    rows = []
    for k in range(SCHED_MAX):
        if form.get(f"{pref}_s{k}_use_{j}") != "on":
            continue
        start, end = _hhmm(form.get(f"{pref}_s{k}_start_{j}")), _hhmm(form.get(f"{pref}_s{k}_end_{j}"))
        if not start or not end:
            errors.append(f"{label} schedule {k + 1}: enter a start and an end time")
            continue
        row = {"on": form.get(f"{pref}_s{k}_on_{j}", "on") == "on", "start": start, "end": end}
        if form.get(f"{pref}_s{k}_kind_{j}") == "date":
            d = _date(form.get(f"{pref}_s{k}_date_{j}"))
            if not d:
                errors.append(f"{label} schedule {k + 1}: pick a date")
                continue
            row["date"] = d.isoformat()
            row["yearly"] = form.get(f"{pref}_s{k}_yearly_{j}") == "on"
        else:
            days = sorted({int(d) for d in form.getlist(f"{pref}_s{k}_days_{j}") if str(d).isdigit() and int(d) < 7})
            if not days:
                errors.append(f"{label} schedule {k + 1}: pick at least one day")
                continue
            row["days"] = days
        rows.append(row)
    return rows


def sched_doc(rows):
    """Schedule rows as the meter wants them (minutes of the local day, week day bits / [year, month, day])."""
    out = []
    for s in (rows or [])[:SCHED_MAX]:
        if not (_hhmm(s.get("start")) and _hhmm(s.get("end"))):
            continue
        row = {"on": bool(s.get("on", True)), "start": _minutes(s["start"]), "end": _minutes(s["end"])}
        d = _date(s.get("date"))
        if d:
            row["date"] = [0 if s.get("yearly") else d.year, d.month, d.day]
        else:
            row["days"] = sum(1 << int(x) for x in s.get("days") or [])
        out.append(row)
    return out


def parse_channel_sched(form, j, errors, label):
    """The relay schedule of a measured channel: {"mode": "manual" | "schedule", "else": "off" | "on", "sched": [...]}."""
    mode = "schedule" if form.get(f"chr_mode_{j}") == "schedule" else "manual"
    rows = parse_sched(form, "chr", j, errors, label + " relay")
    if mode == "schedule" and not rows:
        errors.append(f"{label} relay: add at least one schedule (or choose Manual)")
    return {"mode": mode, "else": "on" if form.get(f"chr_else_{j}") == "on" else "off", "sched": rows}


def channel_sched_doc(rs):
    """ch[].rsched for the meter (absent = manual)."""
    if not rs or rs.get("mode") != "schedule" or not rs.get("sched"):
        return None
    return {"else": rs.get("else", "off"), "sched": sched_doc(rs["sched"])}


def describe_channel_sched(rs):
    """'Relay schedule: ON Every day 08:00-20:00 (otherwise OFF)' for the Info page, '' when manual."""
    if not rs or rs.get("mode") != "schedule" or not rs.get("sched"):
        return ""
    return describe({"mode": "schedule", "sched": rs["sched"], "else": rs.get("else", "off")}).replace("Schedule:", "Relay schedule:", 1)


def parse_form(form, n, errors, device=None):
    """AUX relays from the Configuration form (field names: aux_<field>_<j>, schedule rows aux_s<k>_...)."""
    out = []
    relay_list = relays(device)
    for j in range(n):
        label = f"AUX{j + 1}"
        a = default()
        name = (form.get(f"aux_name_{j}") or "").strip()[:20]
        if any(ch in name for ch in "<>\"'&"):
            errors.append(f"{label}: name: letters, numbers and spaces only")
            name = ""
        a["name"] = name
        mode = form.get(f"aux_mode_{j}", "manual")
        a["mode"] = mode if mode in MODES else "manual"
        a["override"] = form.get(f"aux_override_{j}") == "on"
        a["hide"] = form.get(f"aux_hide_{j}") == "on"   # not shown on the Info page (server only)
        a["else"] = "on" if form.get(f"aux_else_{j}") == "on" else "off"
        a["sched"] = parse_sched(form, "aux", j, errors, label)
        allowed = sources(device)
        for k in range(EV_MAX):   # condition 1 uses the plain field names, 2 and 3 a suffix _1 / _2 (and a "use" box)
            sfx = "" if k == 0 else f"_{k}"
            if k and form.get(f"aux_ev_use_{j}{sfx}") != "on":
                continue
            src = form.get(f"aux_ev_src_{j}{sfx}", "")
            if src not in allowed:
                if a["mode"] == "event":
                    errors.append(f"{label} condition {k + 1}: choose what the relay reacts to")
                continue
            idx = form.get(f"aux_ev_idx_{j}{sfx}", "0")
            if src == "relay":   # the number of the relay to mirror (1-based, across all boards)
                idx = int(idx) if str(idx).isdigit() else 0
                mine = next((r for r in relay_list if r["n"] == idx), None)
                if mine is None:
                    errors.append(f"{label} condition {k + 1}: choose the relay to follow")
                    continue
                if mine["aux"] == j:
                    errors.append(f"{label} condition {k + 1}: a relay cannot follow itself ({mine['label']} is {label})")
                    continue
            else:
                idx = int(idx) if str(idx).isdigit() and (int(idx) < 16 or int(idx) == TOTAL or int(idx) == ANY) else 0
            if src in ("tamper", "volt", "wifi", "server", "ups", "bat"):
                idx = 0
            ev = {"src": src, "idx": idx}
            if src == "relay":
                ev["active"] = form.get(f"aux_ev_ron_{j}{sfx}", "on") == "on"   # that relay is ON (True) / OFF
            elif src == "session":
                ev["running"] = form.get(f"aux_ev_running_{j}{sfx}", "running") == "running"
            elif src in FLAGS:
                ev["active"] = form.get(f"aux_ev_active_{j}{sfx}", "active") == "active"
            else:
                ev["cmp"] = "under" if form.get(f"aux_ev_cmp_{j}{sfx}") == "under" else "over"
                raw = (form.get(f"aux_ev_value_{j}{sfx}") or "").strip()
                try:
                    ev["value"] = round(float(raw), 3)
                    if not -1000000 <= ev["value"] <= 1000000:
                        raise ValueError
                except ValueError:
                    ev["value"] = 0.0
                    if a["mode"] == "event":
                        errors.append(f"{label} condition {k + 1}: enter a number for the value")
            if ev not in a["events"]:
                a["events"].append(ev)
        a["ev_on"] = form.get(f"aux_ev_on_{j}", "on") == "on"
        if a["mode"] == "event" and not a["events"] and not any(e.startswith(f"{label} condition") for e in errors):
            errors.append(f"{label} event: choose what the relay reacts to")
        if a["mode"] == "schedule" and not a["sched"]:
            errors.append(f"{label}: add at least one schedule (or choose Manual)")
        out.append(a)
    _check_mirror_loops(out, relay_list, errors)
    return out


def _check_mirror_loops(items, relay_list, errors):
    """AUX relays that follow each other in a circle (AUX1 follows AUX2 follows AUX1) never settle: refuse."""
    aux_of = {r["n"]: r["aux"] for r in relay_list if r["aux"] is not None}
    follows = {j: {aux_of[e["idx"]] for e in a.get("events") or [] if e.get("src") == "relay" and e.get("idx") in aux_of}
               for j, a in enumerate(items) if a.get("mode") == "event"}
    for start in follows:
        seen, todo = set(), list(follows[start])
        while todo:
            x = todo.pop()
            if x == start:
                errors.append(f"AUX{start + 1}: the relays follow each other in a circle (AUX{start + 1} -> ... -> AUX{start + 1}): "
                              "choose a different relay")
                break
            if x in seen:
                continue
            seen.add(x)
            todo.extend(follows.get(x, ()))
        else:
            continue
        break


def to_device(items):
    """The AUX list as the meter wants it."""
    out = []
    for j, a in enumerate(items or []):
        a = norm(a)
        doc = {"i": j, "name": a.get("name", ""), "mode": a["mode"], "override": bool(a.get("override")),
               "else": a.get("else", "off")}
        if a["mode"] == "schedule":
            doc["sched"] = sched_doc(a.get("sched"))
        if a["mode"] == "event" and a.get("events"):
            doc["events"] = [{k: e[k] for k in ("src", "idx", "cmp", "value", "running", "active") if k in e} for e in a["events"]]
            doc["ev_on"] = bool(a.get("ev_on", True))
        out.append(doc)
    return out


def tz_minutes():
    """UTC offset of the display time zone now, in minutes (the meter evaluates schedules in local time)."""
    return int(datetime.now(timezone.utc).astimezone(settings.tz()).utcoffset().total_seconds() // 60)


def describe(a, device=None, live=False):
    """One line for the Info page: 'Schedule: ON Every day 18:00-23:59; ON Sat 01:00-02:00'. live: an event condition shows the latest
    value of what it watches: 'Event: ON while Temperature T1 27.3 °C ≥ 28.0 °C'."""
    a = norm(a)
    if a["mode"] == "schedule":
        parts = []
        for s in a.get("sched") or []:
            days = s.get("days") or []
            if s.get("date"):
                d = (s["date"][5:] + " every year") if s.get("yearly") else s["date"]
            else:
                d = "Every day" if len(days) == 7 else ", ".join(DAYS[i] for i in days)
            parts.append(f"{'ON' if s.get('on', True) else 'OFF'} {d} {s.get('start')}-{s.get('end')}")
        return "Schedule: " + "; ".join(parts) + f" (otherwise {a.get('else', 'off').upper()})"
    if a["mode"] == "event" and a.get("events"):
        what = "ON" if a.get("ev_on", True) else "OFF"
        return "Event: " + f"{what} while " + " OR ".join(_describe_event(e, device, live) for e in a["events"])
    return "Manual"


def live_value(ev, device):
    """The latest value of what a numeric condition watches (the meter's last reading), None when there is none."""
    if device is None:
        return None
    src, idx = ev.get("src"), int(ev.get("idx") or 0)
    rd = device.last_reading or {}
    try:
        if src in ("temp", "hum"):
            vals = rd.get("t" if src == "temp" else "rh") or []
            return vals[idx] if idx < len(vals) and vals[idx] is not None else None
        if src == "bat":
            v = (device.last_state or {}).get("bat_pct")
            return v if isinstance(v, (int, float)) else None
        if src in ("amp", "watt"):
            f = "a" if src == "amp" else "w"
            chs = [c for c in rd.get("ch") or [] if isinstance(c.get(f), (int, float))]
            if not chs:
                return None
            if idx == TOTAL:
                return sum(c[f] for c in chs)
            if idx == ANY:   # the channel closest to tripping the condition
                return (max if ev.get("cmp", "over") == "over" else min)(c[f] for c in chs)
            one = [c for c in chs if c.get("i") == idx]
            return one[0][f] if one else None
    except (TypeError, ValueError, IndexError):
        return None
    return None


# The meter releases a condition this far back from its limit (firmware auxrelay.cpp HYST): temperature, humidity, current, power, energy, battery.
HYSTERESIS = {"temp": (1.0, "°C", "Temperature"), "hum": (2.0, "%RH", "Humidity"), "amp": (0.1, "A", "Current"),
              "watt": (10.0, "W", "Power"), "kwh": (0.01, "kWh", "Energy"), "bat": (2.0, "%", "Battery")}


def hysteresis_notes(a):
    """The explanation lines of an event rule: 'Built-in hysteresis 1 °C gap for Temperature' (one per kind of value used)."""
    if not a or a.get("mode") != "event":
        return []
    out = []
    for ev in a.get("events") or []:
        h = HYSTERESIS.get(ev.get("src"))
        if h:
            text = f"Built-in hysteresis {h[0]:g} {h[1]} gap for {h[2]}"
            if text not in out:
                out.append(text)
    return out


def _describe_event(ev, device=None, live=False):
    """One condition: 'Tamper', 'the session is running', 'Temperature T1 ≥ 50 °C' ... With live, the latest value is in it:
    'Temperature T1 27.3 °C ≥ 50.0 °C'."""
    mc = bool(device and device.is_mc)
    src = ev.get("src")
    if src == "relay":
        r = next((r for r in relays(device) if r["n"] == ev.get("idx")), None)
        what = (r["label"] + (f" ({r['owner']})" if r["owner"] else "")) if r else f"relay {ev.get('idx')}"
        return f"{what} is {'ON' if ev.get('active', True) else 'OFF'}"
    if src in FLAGS:
        who = ""
        if src == "trip" and mc:
            who = " (any channel)" if ev.get("idx") == ANY else f" ({device.channel_name(ev.get('idx', 0))})"
        state = "" if ev.get("active", True) else " is clear"
        return f"{SOURCES[src]}{who}{state}"
    if src == "session":
        who = "the session" if not device or not device.is_mc or device.mc_mode != "independent" else \
            ("any session" if ev.get("idx") == ANY else f"the session of {device.channel_name(ev.get('idx', 0))}")
        return f"{who} is {'running' if ev.get('running', True) else 'ended'}"
    if src in ("temp", "hum"):
        who = f"T{int(ev.get('idx', 0)) + 1}"
    elif src == "bat":
        who = ""
    elif src in ("amp", "watt"):
        who = "all channels" if ev.get("idx") == TOTAL else "any channel" if ev.get("idx") == ANY else (device.channel_name(ev.get("idx", 0)) if device and device.is_mc else "the line")
    else:
        who = "the session" if not device or not device.is_mc or device.mc_mode != "independent" else \
            ("any session" if ev.get("idx") == ANY else device.channel_name(ev.get("idx", 0)))
    cmp = "≥" if ev.get("cmp", "over") == "over" else "≤"
    unit = UNITS.get(src, "")
    now_txt = ""
    if live and src in ("temp", "hum", "amp", "watt", "bat"):
        v = live_value(ev, device)
        dec = {"temp": 1, "hum": 1, "amp": 2, "watt": 0, "bat": 0}[src]
        now_txt = f"{v:.{dec}f} {unit}" if v is not None else "– (no value)"
    thr = ev.get("value")
    if isinstance(thr, (int, float)) and src in ("temp", "hum"):
        thr = f"{thr:.1f}"
    return " ".join(f"{SOURCES.get(src, src)} {who} {now_txt} {cmp} {thr} {unit}".split())
