"""Direction of the power (Meter Configuration -> General -> Data Option). Server side: the meter always sends the readings
as it measured them (power and PF with their sign); the server applies the mode when it stores them.

  positive  Positive watt only (default): a negative power is stored as 0
  abs       Positive & negative as positive: -2.3 is stored as 2.3
  none      No change: stored as measured (-2.3 stays -2.3)
  bidir     Bi-directional: reserved for a later version (stored like "none")
The mode is kept in the settings table (key "direction.<meter id>"); `Device.positive_only` mirrors "positive"."""
import json

from . import settings

MODES = {"positive": "Positive watt only", "abs": "Positive & negative as positive", "none": "No change value", "bidir": "Bi-directional"}
DEFAULT = "positive"
SELECTABLE = ("positive", "abs", "none")


def key(device):
    return f"direction.{device.id}"


def get(device):
    v = settings.get(key(device))
    if v in MODES:
        return v
    return DEFAULT if device.positive_only else "none"   # a meter set before this option: its old checkbox


def save(device, mode):
    mode = mode if mode in SELECTABLE else DEFAULT
    settings.set_many({key(device): mode})
    device.positive_only = mode == "positive"
    return mode


def apply(mode, rows):
    """Change the signs of the rows (dicts with w / a / pf) in place."""
    if mode == "none" or mode == "bidir":
        return
    for r in rows:
        for f in ("w", "a"):
            v = r.get(f)
            if v is not None and v < 0:
                r[f] = 0.0 if mode == "positive" else -v
        if mode == "abs" and r.get("pf") is not None and r["pf"] < 0:
            r["pf"] = -r["pf"]


def clamp_key(device):
    return f"clampwarn.{device.id}"


CLAMP_DEFAULT = {"on": False, "w": 30.0, "a": 0.3, "s": 60}
CLAMP_LIMITS = {"w": (1.0, 10000.0), "a": (0.0, 400.0), "s": (10, 3600)}


def clamp_cfg(device):
    """Wrong-way clamp warning (default off): on, minimum negative watt, minimum ampere, seconds it must last."""
    raw = settings.get(clamp_key(device))
    out = dict(CLAMP_DEFAULT)
    if raw == "1":   # the first version stored just "1" / "0"
        out["on"] = True
    elif raw and raw != "0":
        try:
            d = json.loads(raw)
        except ValueError:
            d = {}
        if isinstance(d, dict):
            out["on"] = bool(d.get("on"))
            for k, (lo, hi) in CLAMP_LIMITS.items():
                v = d.get(k)
                if isinstance(v, (int, float)) and not isinstance(v, bool) and lo <= v <= hi:
                    out[k] = type(CLAMP_DEFAULT[k])(v)
    return out


def clamp_warn(device):
    return clamp_cfg(device)["on"]


def parse_clamp(form, current):
    """(settings, errors) from the form; a form without the fields keeps `current`."""
    out, errors = dict(current), []
    if "clamp_w" not in form:
        return out, errors
    out["on"] = form.get("clamp_warn") == "on"
    for k, label, unit in (("w", "minimum power", "W"), ("a", "minimum current", "A"), ("s", "time", "s")):
        lo, hi = CLAMP_LIMITS[k]
        try:
            v = float((form.get(f"clamp_{k}") or "").strip())
        except ValueError:
            errors.append(f"Wrong-way clamp: {label} must be a number")
            continue
        if not lo <= v <= hi:
            errors.append(f"Wrong-way clamp: {label} must be {lo:g}-{hi:g} {unit}")
        else:
            out[k] = int(v) if k == "s" else round(v, 3)
    return out, errors


def save_clamp(device, cfg):
    settings.set_many({clamp_key(device): json.dumps(cfg)})


def save_clamp_warn(device, on):
    save_clamp(device, dict(clamp_cfg(device), on=bool(on)))
