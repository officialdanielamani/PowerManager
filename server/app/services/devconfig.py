"""Meter configuration: defaults, form parsing/validation, and the document sent to the device.

The server keeps a UI-level config in Device.cfg. `to_device()` turns it into the protocol
config (docs/protocol.md §3), e.g. converting the daily reset time to a UTC minute-of-day.
"""
import re

from . import auxcfg, settings

# Notification options per meter and user, in the groups of the page. opts: ch = can be limited to channels (independent mode),
# param = (unit, min, max, default) threshold, needs = hardware the meter must report (caps), mc = multi-channel meters only.
NOTIFY_GROUPS = [
    ("Limits", [
        ("session_renew", "Session renewed", {"ch": True}),
        ("session_end", "Session ended", {"ch": True}),
        ("kwh_exceeded", "Exceeded kWh limit", {"ch": True}),
        ("kwh_remaining", "Remaining % of the session kWh", {"ch": True, "param": ("%", 1, 99, 10)}),
        ("time_remaining", "Remaining time of the session", {"ch": True, "param": ("hh:mm", 1, 1440 * 30, 60)}),
        ("max_amp", "Max amp (trip)", {"ch": True}),
        ("voltage_range", "Voltage out of range", {}),
    ]),
    ("Device Info", [
        ("panel_open", "Panel open", {"needs": "tamper"}),
        ("ups", "UPS power", {"needs": "ups"}),
        ("battery_low", "Battery percentage below", {"needs": "battery", "param": ("%", 1, 99, 20)}),
        ("temp_high", "Temperature above", {"needs": "temp", "param": ("°C", -40, 125, 50)}),
        ("sensor_error", "Sensor error", {}),
        ("no_voltage", "No voltage", {}),
        ("board_fault", "Board without voltage (loose / cut voltage wire)", {"mc": True}),
    ]),
    ("Device Status", [
        ("meter_status", "Change of device status", {}),
        ("channel_status", "Change of a channel in the device status", {"mc": True}),
        ("reboot_pending", "Device restart (hardware change / firmware update)", {}),
        ("fw_schedule", "Schedule Firmware Update", {}),
        ("disconnected", "Device disconnected for", {"param": ("min", 1, 1440, 5)}),
        ("reconnected", "Device reconnected", {}),
    ]),
]
NOTIFY_TYPES = [(t, label) for _g, items in NOTIFY_GROUPS for t, label, _o in items]
NOTIFY_OPTS = {t: o for _g, items in NOTIFY_GROUPS for t, _l, o in items}
# Types that are on for every account until the account switches them off.
NOTIFY_DEFAULT_ON = {"board_fault", "meter_status", "channel_status", "temp_high", "ups", "reboot_pending", "fw_schedule"}
NOTIFY_LABELS = dict(NOTIFY_TYPES)
DISCONNECTED_DEFAULT_MIN = 5
MIN_FW = (1, 2, 12)  # oldest meter firmware this server works with (both sketches); older ones are only shown as "update needed"


def fw_outdated(device):
    """True when the meter reported a firmware older than MIN_FW: it must be updated (no support for it)."""
    m = re.match(r"(\d+)\.(\d+)\.(\d+)", device.fw or "")
    return bool(m) and tuple(int(x) for x in m.groups()) < MIN_FW

REPORT_MIN, REPORT_MAX = 10, 3600   # send to the server every ... s
READ_MIN = 1                        # record a reading every ... s (read <= send)
DRDY_SEND_MAX, DRDY_SEND_DEFAULT = 90, 15  # DRDY data mode (every ~100 ms window recorded): send every 1-90 s

# What a meter does when a limit / protection triggers. Same three choices everywhere.
#   run  - session runs as usual (only an event + notification)
#   hold - relay off, the session continues (kWh: until the session ends or is renewed;
#          voltage / tamper: until the condition clears)
#   end  - end the session now (relay off until renewed / auto renew at the next scheduled time)
KWH_ACTIONS = {
    "warn": "Session run as usual",
    "hold": "Off relay, but session continue",
    "end": "End session",
}
PROTECT_ACTIONS = {
    "run": "Session run as usual",
    "hold": "Off relay, but session continue",
    "end": "End session",
}
DEFAULT_KWH_ACTION = "hold"
DEFAULT_PROTECT_ACTION = "hold"
VOLT_MIN, VOLT_MAX = 0, 400
SENSOR_TIMEOUT_DEFAULT, SENSOR_TIMEOUT_MAX = 10, 3600


def kwh_action(ch_cfg):
    a = ch_cfg.get("kwh_action")
    if a in KWH_ACTIONS:
        return a
    return DEFAULT_KWH_ACTION


SESSION_MODES = ("none", "duration", "daily", "weekly")
WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
WEEKDAY_NAMES = {"mon": "Monday", "tue": "Tuesday", "wed": "Wednesday", "thu": "Thursday", "fri": "Friday", "sat": "Saturday", "sun": "Sunday"}


def _hhmm(raw):
    """'8:5' / '08:05' -> '08:05', None when it is not a time."""
    try:
        h, m = str(raw or "").strip().split(":")[:2]
        if 0 <= int(h) <= 23 and 0 <= int(m) <= 59:
            return f"{int(h):02d}:{int(m):02d}"
    except ValueError:
        pass
    return None


def parse_week(form, sfx, errors, label, needed):
    """Days of the week with their own reset time: checkbox wk_<day><sfx> + time wk_<day>_at<sfx> -> {"mon": "08:00", ...}."""
    week = {}
    for d in WEEKDAYS:
        if form.get(f"wk_{d}{sfx}") not in ("on", "1", "true", True):
            continue
        t = _hhmm(form.get(f"wk_{d}_at{sfx}"))
        if t is None:
            errors.append(f"{label}{WEEKDAY_NAMES[d]}: time must be HH:MM")
            t = "00:00"
        week[d] = t
    if needed and not week:
        errors.append(f"{label}Pick at least one day of the week")
    return week


def week_utc_minutes(week):
    """{"mon": "08:00"} in the display time zone -> sorted UTC minutes of the week (Monday 00:00 UTC = 0) for the meter."""
    out = set()
    for i, d in enumerate(WEEKDAYS):
        t = _hhmm((week or {}).get(d))
        if t:
            out.add(settings.local_week_to_utc(i, t))
    return sorted(out)


def channel_count(device):
    try:
        return max(1, min(16, int((device.caps or {}).get("channels", 1))))
    except (TypeError, ValueError):
        return 1


def amp_rating(device):
    try:
        return float((device.caps or {}).get("amp_rating", 100))
    except (TypeError, ValueError):
        return 100.0


def default_cfg(n_channels=1):
    return {
        "report_s": 60,
        "read_s": 60,
        "offline_off": False,
        "offline_off_min": 3,
        "sess_mode": "none",
        "dur_min": 1440,
        "daily_at": "00:00",
        "week": {},
        "auto": False,
        "keep": False,
        "ch": [{"kwh_max": 0.0, "kwh_action": DEFAULT_KWH_ACTION, "amp_max": 0.0} for _ in range(n_channels)],
        "volt_min": 0.0,           # 0 = no lower limit
        "volt_max": 0.0,           # 0 = no upper limit
        "volt_action": DEFAULT_PROTECT_ACTION,
        "tamper_protect": False,
        "tamper_action": DEFAULT_PROTECT_ACTION,
        "tare_limits": True,       # the meter uses tared values (per channel) for the kWh limit and max current
        "sensor_to_s": SENSOR_TIMEOUT_DEFAULT,  # no valid reading for this long = sensor error; 0 = off
        "sensor_action": DEFAULT_PROTECT_ACTION,
        "summary": False,          # "Core data only": no interval readings, only the session summary
        "temp_max": 0.0,           # over-temperature (any DS18B20 sensor); 0 = off
        "temp_action": DEFAULT_PROTECT_ACTION,
    }


MC_MODES = ("shared", "independent")


def hw_signature(caps):
    """Meter type as reported by its firmware: AC / DC, single-channel PZEM or rbAmp with N channels.
    A change means different hardware on the same ESP32 (same Device ID)."""
    caps = caps or {}
    kind = "dc" if caps.get("kind") == "dc" else "ac"
    if caps.get("mc"):
        try:
            n = int(caps["channels"])
        except (KeyError, TypeError, ValueError):
            return None  # module not found yet: channel count unknown, do not decide anything
        return f"{kind}-mc{n}"
    return f"{kind}-1"


def hw_label(sig):
    """'AC (PZEM-004T)', 'DC (PZEM-017)', 'AC multi-channel, 2 ch' ..."""
    sig = sig or "ac-1"
    if "-mc" in sig:
        return f"{sig.split('-')[0].upper()} multi-channel, {sig.split('-mc')[1]} ch"
    return "DC (PZEM-017)" if sig.startswith("dc") else "AC (PZEM-004T)"


def _mc_channel_default():
    return {"name": "", "amp_max": 0.0, "kwh_max": 0.0, "kwh_action": DEFAULT_KWH_ACTION,
            "sess_mode": "none", "dur_min": 1440, "daily_at": "00:00", "week": {}, "auto": False, "keep": False, "disabled": False}


def default_for(device):
    """Default config of a meter (multi-channel meters get the shared / independent fields)."""
    n = channel_count(device)
    cfg = default_cfg(n)
    if device.is_mc:
        cfg.update({"mode": "shared", "drdy": False, "kwh_max": 0.0, "kwh_action": DEFAULT_KWH_ACTION})
        cfg["ch"] = [_mc_channel_default() for _ in range(n)]
    if aux_count(device):
        cfg["aux"] = auxcfg.fit([], aux_count(device))
    return cfg


def aux_count(device):
    """AUX relays of a meter: relay outputs no measured channel uses (caps.aux, both firmwares)."""
    try:
        return min(16, max(0, int((device.caps or {}).get("aux", 0) or 0)))
    except (TypeError, ValueError):
        return 0


def fit_aux(device):
    """The meter reported a different number of AUX relays: pad / trim the AUX config. True if changed."""
    n = aux_count(device)
    cfg = dict(device.cfg or default_for(device))
    have = cfg.get("aux") or []
    if len(have) == n and all("mode" in a for a in have):
        return False
    cfg["aux"] = auxcfg.fit(have, n)
    if not n:
        cfg.pop("aux", None)
    device.cfg = cfg
    return True


def fit_channels(device):
    """A multi-channel meter reported a different channel count: pad / trim the per-channel config.
    Returns True if the config changed."""
    if not device.is_mc:
        return False
    n = channel_count(device)
    cfg = dict(device.cfg or default_for(device))
    chans = list(cfg.get("ch") or [])
    if len(chans) == n and "mode" in cfg:
        return fit_aux(device)
    if "mode" not in cfg:  # config made before the meter said it is multi-channel
        base = default_for(device)
        base.update({k: v for k, v in cfg.items() if k != "ch"})
        cfg = base
        chans = [dict(_mc_channel_default(), **{k: c.get(k) for k in ("amp_max", "kwh_max", "kwh_action", "disabled") if k in c})
                 for c in chans]
    chans = (chans + [_mc_channel_default() for _ in range(n)])[:n]
    cfg["ch"] = chans
    cfg["aux"] = auxcfg.fit(cfg.get("aux"), aux_count(device))
    device.cfg = cfg
    from . import calib
    calib.prune(device)  # channels that no longer exist lose their zero / tare
    return True


def _num(form, key, cast, lo, hi, label, errors, default=0):
    raw = (form.get(key) or "").strip()
    if raw == "":
        return default
    try:
        value = cast(raw)
    except ValueError:
        errors.append(f"{label}: not a number")
        return default
    if not lo <= value <= hi:
        errors.append(f"{label}: must be between {lo} and {hi}")
        return default
    return value


def _parse_sess(form, sfx, errors, label):
    """Session time limit fields (shared: no suffix, independent: _<i>)."""
    out = {}
    mode = form.get("sess_mode" + sfx, "none")
    out["sess_mode"] = mode if mode in SESSION_MODES else "none"
    days = _num(form, "dur_d" + sfx, int, 0, 365, f"{label}Days", errors)
    hours = _num(form, "dur_h" + sfx, int, 0, 23, f"{label}Hours", errors)
    mins = _num(form, "dur_m" + sfx, int, 0, 59, f"{label}Minutes", errors)
    dur = days * 1440 + hours * 60 + mins
    if out["sess_mode"] == "duration" and dur < 1:
        errors.append(f"{label}Session duration must be at least 1 minute")
    out["dur_min"] = max(1, dur)
    daily = (form.get("daily_at" + sfx) or "00:00").strip()
    try:
        h, m = daily.split(":")
        assert 0 <= int(h) <= 23 and 0 <= int(m) <= 59
        out["daily_at"] = f"{int(h):02d}:{int(m):02d}"
    except (ValueError, AssertionError):
        errors.append(f"{label}Daily reset time must be HH:MM")
        out["daily_at"] = "00:00"
    out["week"] = parse_week(form, sfx, errors, label, out["sess_mode"] == "weekly")
    out["auto"] = form.get("auto" + sfx) == "on"
    out["keep"] = form.get("keep" + sfx) == "on"
    return out


def drdy_info(device):
    """Can the DRDY data mode be chosen on this meter? Returns {"usable": bool, "why": text, "live": True | False | None}.
    No DRDY pin in config.h (caps) = no; a meter that reports "drdy_live" false (no signal arriving on the pin: wire missing or
    not connected) = no, because every window would wait for a signal that never comes. Unknown (older firmware, never reported)
    stays usable. A meter that is already in DRDY mode keeps the option so it can be switched back."""
    caps = device.caps or {}
    live = (device.last_state or {}).get("drdy_live")
    now_on = bool((device.cfg or {}).get("drdy"))
    if not caps.get("drdy", True):
        return {"usable": now_on, "live": None, "why": "This meter has no DRDY pin (PIN_DRDY is -1 in its config.h)."}
    if live is False:
        return {"usable": now_on, "live": False,
                "why": "No DRDY signal arrives from the rbAmp: the DRDY wire is missing or not connected (config.h PIN_DRDY)."}
    return {"usable": True, "live": live, "why": ""}


def _parse_mc(form, device, cfg, errors):
    """Multi-channel fields: mode, DRDY, shared total limit, per-channel names / limits / sessions."""
    mode = form.get("mode", "shared")
    cfg["mode"] = mode if mode in MC_MODES else "shared"
    cfg["drdy"] = form.get("drdy") == "on" and drdy_info(device)["usable"]
    cfg["kwh_max"] = _num(form, "kwh_max", float, 0, 100000, "Max kWh (all channels)", errors, 0.0)
    a = form.get("kwh_action", DEFAULT_KWH_ACTION)
    cfg["kwh_action"] = a if a in KWH_ACTIONS else DEFAULT_KWH_ACTION
    rating = amp_rating(device)
    chans = []
    for i in range(channel_count(device)):
        label = f"CH{i + 1}: "
        c = _mc_channel_default()
        c["name"] = (form.get(f"name_{i}") or "").strip()[:20]
        if any(ch in c["name"] for ch in "<>\"'&"):
            errors.append(f"{label}name: letters, numbers and spaces only")
            c["name"] = ""
        c["disabled"] = form.get(f"ch_off_{i}") == "on"   # channel disabled (docs/protocol.md §15)
        c["amp_max"] = _num(form, f"amp_max_{i}", float, 0, rating, f"{label}max A", errors, 0.0)
        c["kwh_max"] = _num(form, f"kwh_max_{i}", float, 0, 100000, f"{label}max kWh", errors, 0.0)
        a = form.get(f"kwh_action_{i}", DEFAULT_KWH_ACTION)
        c["kwh_action"] = a if a in KWH_ACTIONS else DEFAULT_KWH_ACTION
        c.update(_parse_sess(form, f"_{i}", errors, label))
        c["rsched"] = auxcfg.parse_channel_sched(form, i, errors, label[:-2])   # relay schedule of the channel (session and limits stay in charge)
        prev = ((device.cfg or {}).get("ch") or [])
        if i < len(prev) and prev[i].get("next"):
            c["next"] = prev[i]["next"]   # a scheduled next session is not part of this form: keep it
        chans.append(c)
    cfg["ch"] = chans
    cfg["tare_limits"] = form.get("tare_limits") == "on"


def parse_form(form, device):
    """Return (cfg, errors) from the Configure form."""
    errors = []
    cfg = default_for(device)
    drdy = device.is_mc and form.get("drdy") == "on" and drdy_info(device)["usable"]
    if drdy:
        # DRDY data mode: every measurement window is recorded (no read interval); send every 1-90 s.
        cfg["report_s"] = _num(form, "report_s_drdy", int, 1, DRDY_SEND_MAX, "Send every (s)", errors, DRDY_SEND_DEFAULT)
        cfg["read_s"] = _num(form, "read_s", int, READ_MIN, REPORT_MAX, "Read data every (s)", [], 60)  # kept for Normal
    else:
        cfg["report_s"] = _num(form, "report_s", int, REPORT_MIN, REPORT_MAX, "Send data every (s)", errors, 60)
        cfg["read_s"] = _num(form, "read_s", int, READ_MIN, REPORT_MAX, "Read data every (s)", errors, cfg["report_s"])
        if cfg["read_s"] > cfg["report_s"]:
            errors.append("Read data every: must not be longer than Send every")
    cfg["offline_off"] = form.get("offline_off") == "on"
    cfg["offline_off_min"] = _num(form, "offline_off_min", int, 1, 1440, "Offline minutes", errors, 3)

    mode = form.get("sess_mode", "none")
    cfg["sess_mode"] = mode if mode in SESSION_MODES else "none"
    days = _num(form, "dur_d", int, 0, 365, "Days", errors)
    hours = _num(form, "dur_h", int, 0, 23, "Hours", errors)
    mins = _num(form, "dur_m", int, 0, 59, "Minutes", errors)
    dur = days * 1440 + hours * 60 + mins
    if cfg["sess_mode"] == "duration" and dur < 1:
        errors.append("Session duration must be at least 1 minute")
    cfg["dur_min"] = max(1, dur)
    daily = (form.get("daily_at") or "00:00").strip()
    try:
        h, m = daily.split(":")
        assert 0 <= int(h) <= 23 and 0 <= int(m) <= 59
        cfg["daily_at"] = f"{int(h):02d}:{int(m):02d}"
    except (ValueError, AssertionError):
        errors.append("Daily reset time must be HH:MM")
    cfg["week"] = parse_week(form, "", errors, "", cfg["sess_mode"] == "weekly")
    cfg["auto"] = form.get("auto") == "on"
    cfg["keep"] = form.get("keep") == "on"

    rating = amp_rating(device)
    for i, ch in enumerate([] if device.is_mc else cfg["ch"]):
        ch["kwh_max"] = _num(form, f"kwh_max_{i}", float, 0, 100000, f"CH{i+1} max kWh", errors, 0.0)
        action = form.get(f"kwh_action_{i}", DEFAULT_KWH_ACTION)
        ch["kwh_action"] = action if action in KWH_ACTIONS else DEFAULT_KWH_ACTION
        ch["amp_max"] = _num(form, f"amp_max_{i}", float, 0, rating, f"CH{i+1} max A", errors, 0.0)
        ch["rsched"] = auxcfg.parse_channel_sched(form, i, errors, f"CH{i+1}")

    cfg["volt_min"] = _num(form, "volt_min", float, VOLT_MIN, VOLT_MAX, "Min voltage", errors, 0.0)
    cfg["volt_max"] = _num(form, "volt_max", float, VOLT_MIN, VOLT_MAX, "Max voltage", errors, 0.0)
    if cfg["volt_min"] and cfg["volt_max"] and cfg["volt_min"] >= cfg["volt_max"]:
        errors.append("Operating voltage: Min must be lower than Max")
    a = form.get("volt_action", DEFAULT_PROTECT_ACTION)
    cfg["volt_action"] = a if a in PROTECT_ACTIONS else DEFAULT_PROTECT_ACTION
    cfg["tare_limits"] = form.get("tare_limits") == "on"
    cfg["tamper_protect"] = form.get("tamper_protect") == "on"
    a = form.get("tamper_action", DEFAULT_PROTECT_ACTION)
    cfg["tamper_action"] = a if a in PROTECT_ACTIONS else DEFAULT_PROTECT_ACTION
    cfg["sensor_to_s"] = _num(form, "sensor_to_s", int, 0, SENSOR_TIMEOUT_MAX, "Sensor timeout (s)", errors,
                              SENSOR_TIMEOUT_DEFAULT)
    if 0 < cfg["sensor_to_s"] < 3:
        errors.append("Sensor timeout: at least 3 s (or 0 = off)")
    a = form.get("sensor_action", DEFAULT_PROTECT_ACTION)
    cfg["sensor_action"] = a if a in PROTECT_ACTIONS else DEFAULT_PROTECT_ACTION
    cfg["summary"] = form.get("summary") == "on"
    cfg["temp_max"] = _num(form, "temp_max", float, 0, 125, "Max temperature", errors, 0.0)
    a = form.get("temp_action", DEFAULT_PROTECT_ACTION)
    cfg["temp_action"] = a if a in PROTECT_ACTIONS else DEFAULT_PROTECT_ACTION
    if device.is_mc:
        _parse_mc(form, device, cfg, errors)
    if aux_count(device):
        cfg["aux"] = auxcfg.parse_form(form, aux_count(device), errors, device)
    prev_next = (device.cfg or {}).get("next")
    if prev_next:
        cfg["next"] = prev_next   # a scheduled next session (single channel / shared mode) is not part of this form: keep it
    return cfg, errors


def _sess_doc(c):
    sess_mode = c.get("sess_mode", "none")
    wk = week_utc_minutes(c.get("week")) if sess_mode == "weekly" else []
    if sess_mode == "weekly" and not wk:
        sess_mode = "none"
    sess = {"mode": sess_mode, "auto": bool(c.get("auto")), "keep": bool(c.get("keep"))}
    if sess_mode == "weekly":
        sess["wk"] = wk
    if sess_mode == "daily":
        sess["daily_utc_min"] = settings.local_hhmm_to_utc_minute(c.get("daily_at", "00:00"))
    if sess_mode == "duration":
        sess["dur_min"] = int(c.get("dur_min", 1440))
    return sess


def next_doc(n, amp=True):
    """Schedule Next Session for the meter (docs/protocol.md §3): when (epoch) and the settings that replace the current ones."""
    if not n or not n.get("at"):
        return None
    doc = {"at": int(n["at"]), "kwh_max": float(n.get("kwh_max", 0) or 0), "kwh_action": n.get("kwh_action", DEFAULT_KWH_ACTION),
           "sess": _sess_doc(n)}
    if amp:
        doc["amp_max"] = float(n.get("amp_max", 0) or 0)
    if n.get("on_end"):
        doc["on_end"] = True   # `at` is then only an id; the meter applies it when the running session ends
    return doc


def _with_next(doc, n, amp=True):
    nd = next_doc(n, amp)
    if nd:
        doc["next"] = nd
    return doc


def _calib_doc(calib, i):
    """zero / tare of channel i for the meter (absent = none)."""
    c = (calib or {}).get(str(i)) or {}
    out = {}
    for k in ("zero", "tare"):
        v = c.get(k) or {}
        a, w = float(v.get("a") or 0), float(v.get("w") or 0)
        if a or w:
            out[k] = {"a": a, "w": w}
    return out


def to_device(cfg, ver, calib=None):
    """The config document for the meter. `calib` = Device.calib: zero / tare of each channel (docs/protocol.md §13)."""
    if "mode" in cfg:  # multi-channel meter (docs/multichannel.md)
        return {"ver": ver, "cfg": {
            "report_s": int(cfg.get("report_s", 60)),
            "read_s": int(cfg.get("read_s", cfg.get("report_s", 60))),
            "read_ms": int(cfg.get("read_s", cfg.get("report_s", 60))) * 1000,
            "drdy": bool(cfg.get("drdy")),
            "offline_off_min": int(cfg.get("offline_off_min", 3)) if cfg.get("offline_off") else 0,
            "mode": cfg.get("mode", "shared"),
            "sess": _sess_doc(cfg),
            "kwh_max": float(cfg.get("kwh_max", 0) or 0),
            "kwh_action": cfg.get("kwh_action", DEFAULT_KWH_ACTION),
            "volt": {"min": float(cfg.get("volt_min", 0) or 0), "max": float(cfg.get("volt_max", 0) or 0),
                     "action": cfg.get("volt_action", DEFAULT_PROTECT_ACTION)},
            "tamper": {"protect": bool(cfg.get("tamper_protect")),
                       "action": cfg.get("tamper_action", DEFAULT_PROTECT_ACTION)},
            "sensor": {"timeout_s": int(cfg.get("sensor_to_s", SENSOR_TIMEOUT_DEFAULT)),
                       "action": cfg.get("sensor_action", DEFAULT_PROTECT_ACTION)},
            "temp": {"max": float(cfg.get("temp_max", 0) or 0), "action": cfg.get("temp_action", DEFAULT_PROTECT_ACTION)},
            "summary": bool(cfg.get("summary")),
            "ch": [{"i": i, "name": c.get("name", ""), "amp_max": float(c.get("amp_max", 0) or 0),
                    "kwh_max": float(c.get("kwh_max", 0) or 0), "kwh_action": c.get("kwh_action", DEFAULT_KWH_ACTION),
                    "dis": bool(c.get("disabled")), "sess": _sess_doc(c), **_calib_doc(calib, i),
                    **({"rsched": rs} if (rs := auxcfg.channel_sched_doc(c.get("rsched"))) else {}),
                    **({"next": nd} if (nd := next_doc(c.get("next"))) else {})} for i, c in enumerate(cfg.get("ch", []))],
            "tare_limits": bool(cfg.get("tare_limits", True)),
            "aux": auxcfg.to_device(cfg.get("aux")),
            "tz_min": auxcfg.tz_minutes(),
            **({"next": nd} if (nd := next_doc(cfg.get("next"), amp=False)) else {}),
        }}
    sess = _sess_doc(cfg)
    return {
        "ver": ver,
        "cfg": {
            "report_s": int(cfg.get("report_s", 60)),
            "read_s": int(cfg.get("read_s", cfg.get("report_s", 60))),
            "offline_off_min": int(cfg.get("offline_off_min", 3)) if cfg.get("offline_off") else 0,
            "sess": sess,
            "volt": {"min": float(cfg.get("volt_min", 0) or 0), "max": float(cfg.get("volt_max", 0) or 0),
                     "action": cfg.get("volt_action", DEFAULT_PROTECT_ACTION)},
            "tare_limits": bool(cfg.get("tare_limits", True)),
            "tamper": {"protect": bool(cfg.get("tamper_protect")),
                       "action": cfg.get("tamper_action", DEFAULT_PROTECT_ACTION)},
            "sensor": {"timeout_s": int(cfg.get("sensor_to_s", SENSOR_TIMEOUT_DEFAULT)),
                       "action": cfg.get("sensor_action", DEFAULT_PROTECT_ACTION)},
            "temp": {"max": float(cfg.get("temp_max", 0) or 0), "action": cfg.get("temp_action", DEFAULT_PROTECT_ACTION)},
            "summary": bool(cfg.get("summary")),
            "ch": [
                {"i": i, "kwh_max": float(c.get("kwh_max", 0)), "kwh_action": kwh_action(c),
                 "amp_max": float(c.get("amp_max", 0)), **_calib_doc(calib, i),
                 **({"rsched": rs} if (rs := auxcfg.channel_sched_doc(c.get("rsched"))) else {})}
                for i, c in enumerate(cfg.get("ch", []))
            ],
            "aux": auxcfg.to_device(cfg.get("aux")),
            "tz_min": auxcfg.tz_minutes(),
            **({"next": nd} if (nd := next_doc(cfg.get("next"))) else {}),
        },
    }


def describe_session(cfg):
    mode = cfg.get("sess_mode", "none")
    if mode == "weekly":
        w = cfg.get("week") or {}
        times = {w[d] for d in WEEKDAYS if d in w}
        if len(times) == 1:
            return ("Every day" if len(w) == 7 else ", ".join(d.capitalize() for d in WEEKDAYS if d in w)) + f" at {times.pop()}"
        return ", ".join(f"{d.capitalize()} {w[d]}" for d in WEEKDAYS if d in w) or "No time limit"
    if mode == "daily":
        return f"Every day at {cfg.get('daily_at', '00:00')}"
    if mode == "duration":
        d, rest = divmod(int(cfg.get("dur_min", 0)), 1440)
        h, m = divmod(rest, 60)
        parts = [f"{d}d" if d else "", f"{h}h" if h else "", f"{m}m" if m else ""]
        return "Every " + " ".join(p for p in parts if p) + " from session start"
    return "No time limit"
