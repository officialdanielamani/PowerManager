"""What kind of device this is: a small vocabulary that is ready for more than the meters of today.

    device class   meter  (later: logger, plug, ...)                      caps.class       default "meter"
    supply         ac | dc                                                caps.kind        (already reported)
    phases         1 | 3  (DC has none)                                   caps.phases      default 1
    system         AC-1P | AC-3P | DC     = supply + phases, the short code shown to people
    sensor         PZEM | RB-AMP | INA | JSY   the measuring part         caps.sensor      (already reported; the server maps it)
    channels       measured channels of the device                        caps.channels

Today: Meter AC-1P PZEM, Meter DC PZEM, Meter AC-1P RB-AMP (1 to 16 channels). Everything is derived from the
caps a meter already sends (hello), so nothing is stored and no database change is needed; a newer firmware may send
`class`, `phases` (and a `sensor` string of its own) and the server uses them. See docs/device-model.md.
"""

CLASSES = {"meter": "Meter"}   # later: "logger": "Data Logger", "plug": "Plug", ...
# caps.sensor (what the firmware reports) -> sensor family shown to people
SENSORS = {"pzem004t": "PZEM", "pzem017": "PZEM", "pzem": "PZEM", "rbamp": "RB-AMP", "ina": "INA", "jsy": "JSY"}


def _sensor(caps):
    raw = str(caps.get("sensor") or "").lower().replace("-", "").replace("_", "")
    for key, fam in SENSORS.items():
        if raw.startswith(key):
            return fam
    return "RB-AMP" if caps.get("mc") else "PZEM"   # firmware that does not name its sensor yet: the two that exist


def describe(caps):
    """{"class", "class_label", "supply", "phases", "system", "sensor", "channels", "label"} from a meter's caps."""
    caps = caps or {}
    cls = caps.get("class") if caps.get("class") in CLASSES else "meter"
    supply = "dc" if caps.get("kind") == "dc" else "ac"
    try:
        phases = 3 if int(caps.get("phases") or 1) == 3 else 1
    except (TypeError, ValueError):
        phases = 1
    system = "DC" if supply == "dc" else f"AC-{phases}P"
    sensor = _sensor(caps)
    try:
        channels = max(1, int(caps.get("channels") or 1))
    except (TypeError, ValueError):
        channels = 1
    label = f"{CLASSES[cls]} · {system} · {sensor}" + (f" · {channels} ch" if channels > 1 else "")
    return {"class": cls, "class_label": CLASSES[cls], "supply": supply, "phases": 0 if supply == "dc" else phases,
            "system": system, "sensor": sensor, "channels": channels, "label": label}
