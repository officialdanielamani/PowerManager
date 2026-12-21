"""Direction of the power (Meter Configuration -> General -> Data Option). Server side: the meter always sends the readings
as it measured them (power and PF with their sign); the server applies the mode when it stores them.

  positive  Positive watt only (default): a negative power is stored as 0
  abs       Positive & negative as positive: -2.3 is stored as 2.3
  none      No change: stored as measured (-2.3 stays -2.3)
  bidir     Bi-directional: reserved for a later version (stored like "none")
The mode is kept in the settings table (key "direction.<meter id>"); `Device.positive_only` mirrors "positive"."""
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


def clamp_warn(device):
    """Wrong-way clamp warning (default off): flag a channel whose power / current stays negative."""
    return settings.get(clamp_key(device)) == "1"


def save_clamp_warn(device, on):
    settings.set_many({clamp_key(device): "1" if on else "0"})
