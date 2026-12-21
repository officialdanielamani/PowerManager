"""Debug Mode: save "Get Meter Info" into the log of the meter (tab "Meter Info" of the Info page). Server side only.

Settings (Meter Configuration -> General -> Debug Mode), one JSON per meter in the settings table (key "debug.<meter id>"):
  periodic / every_s       save the info every N seconds (30 s .. 1 day) while the meter is online
  recon / recon_s          save it N seconds (1 .. 1800) after the meter reconnected
  sched / sched_at / sched_days   save it at HH:MM (the server's time zone) on the chosen weekdays (0 = Monday .. 6 = Sunday)
  retries / retry_s        an answer that does not come: try again this many times (0 .. 10), this many seconds apart (10 .. 900)
A try that fails every time is logged as "Get Meter Info failed". The jobs live in memory (the server is one process, like the hub)."""
import json
import logging
import time
from datetime import datetime, timezone

from ..extensions import db
from ..models import Command, Device, InfoLog, Setting, now
from . import commands, hub, restarts, settings

log = logging.getLogger(__name__)

DEFAULTS = {"periodic": False, "every_s": 60, "recon": False, "recon_s": 30, "sched": False, "sched_at": "00:00", "sched_days": [0, 1, 2, 3, 4, 5, 6], "retries": 3, "retry_s": 30, "del_on": False, "del_days": 120}
EVERY_MIN, EVERY_MAX = 30, 86400
RECON_MIN, RECON_MAX = 1, 1800
RETRIES_MAX = 10
RETRY_MIN, RETRY_MAX = 10, 900
DEL_MAX = 3650
ANSWER_WAIT_S = 20          # how long the meter gets to answer one try
MAX_ENTRIES = 5000          # per meter: the oldest go
UNITS = {"sec": 1, "min": 60, "hours": 3600}
SOURCES = {"manual": "Manual", "clear": "Before clear", "periodic": "Every N", "reconnect": "Reconnect", "scheduled": "Scheduled"}
SCHED_WINDOW_S = 600        # a scheduled save that is later than this (server was down) is skipped for that day
DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]

JOBS = {}                   # (device pk, source) -> {"due", "left", "tries", "sent_at", "before"}
_last_sched = {}            # device pk -> the local date (text) of the last scheduled round
_last_periodic = {}         # device pk -> when the last periodic round started


def key(device):
    return f"debug.{device.id}"


def get(device):
    try:
        raw = json.loads(settings.get(key(device)) or "{}")
    except ValueError:
        raw = {}
    out = dict(DEFAULTS)
    if isinstance(raw, dict):
        for k, dv in DEFAULTS.items():
            v = raw.get(k)
            if isinstance(dv, bool):
                out[k] = bool(v) if v is not None else dv
            elif isinstance(dv, str):
                if isinstance(v, str) and _hhmm(v):
                    out[k] = v
            elif isinstance(dv, list):
                if isinstance(v, list) and all(isinstance(x, int) and 0 <= x <= 6 for x in v):
                    out[k] = sorted(set(v))
            elif isinstance(v, int) and not isinstance(v, bool):
                out[k] = v
    return out


def _hhmm(text):
    try:
        h, m = text.split(":")
        return len(m) == 2 and 0 <= int(h) <= 23 and 0 <= int(m) <= 59
    except (ValueError, AttributeError):
        return False


def save(device, cfg):
    settings.set_many({key(device): json.dumps(cfg)})


def split_every(seconds):
    """30 -> (30, 'sec'), 120 -> (2, 'min'), 7200 -> (2, 'hours'): the largest unit that divides it."""
    for unit in ("hours", "min", "sec"):
        if seconds % UNITS[unit] == 0:
            return seconds // UNITS[unit], unit
    return seconds, "sec"


def _int(form, name, label, lo, hi, errors, unit="s"):
    raw = (form.get(name) or "").strip()
    try:
        v = int(raw)
    except ValueError:
        errors.append(f"Debug Mode: {label} must be a whole number")
        return None
    if not lo <= v <= hi:
        errors.append(f"Debug Mode: {label} must be {lo}-{hi} {unit}")
        return None
    return v


def parse_form(form, current=None):
    """(settings, errors) from the form of Meter Configuration (General: Debug Mode, Data: automatic delete). A group whose number
    field is not in the form (an older form) keeps its value in `current`."""
    errors, out = [], dict(DEFAULTS)
    if current:
        out.update(current)
    if "dbg_every_n" in form:
        out["periodic"] = form.get("dbg_periodic") == "on"
        unit = form.get("dbg_every_unit", "min")
        if unit not in UNITS:
            unit = "min"
        n = _int(form, "dbg_every_n", "the time between two saves", 1, EVERY_MAX, errors, unit)
        if n is not None:
            secs = n * UNITS[unit]
            if not EVERY_MIN <= secs <= EVERY_MAX:
                errors.append("Debug Mode: save every 30 seconds to 1 day")
            else:
                out["every_s"] = secs
    if "dbg_sched_at" in form:
        out["sched"] = form.get("dbg_sched") == "on"
        at = (form.get("dbg_sched_at") or "").strip()
        if _hhmm(at):
            out["sched_at"] = at if len(at) == 5 else f"{int(at[:2]):02d}:{at[3:]}"
        else:
            errors.append("Debug Mode: the time of the daily save must be hh:mm")
        raw_days = form.getlist("dbg_sched_day") if hasattr(form, "getlist") else form.get("dbg_sched_day") or []
        if isinstance(raw_days, str):
            raw_days = [raw_days]
        days = sorted({int(x) for x in raw_days if str(x).isdigit() and 0 <= int(x) <= 6})
        if out["sched"] and not days:
            errors.append("Debug Mode: choose at least one day for the scheduled save")
        out["sched_days"] = days or out["sched_days"]
    if "dbg_recon_n" in form:
        out["recon"] = form.get("dbg_recon") == "on"
        r = _int(form, "dbg_recon_n", "the wait after a reconnect", RECON_MIN, RECON_MAX, errors)
        if r is not None:
            out["recon_s"] = r
    if "dbg_retries" in form:
        t = _int(form, "dbg_retries", "the number of retries", 0, RETRIES_MAX, errors, "times")
        if t is not None:
            out["retries"] = t
        i = _int(form, "dbg_retry_n", "the retry interval", RETRY_MIN, RETRY_MAX, errors)
        if i is not None:
            out["retry_s"] = i
    if "dbg_del_n" in form:
        out["del_on"] = form.get("dbg_del") == "on"
        d = _int(form, "dbg_del_n", "Get Meter Info Data auto-delete", 1, DEL_MAX, errors, "days")
        if d is not None:
            out["del_days"] = d
    return out, errors


def cleanup():
    """Daily (services/scheduler.cleanup): delete the entries older than the days chosen in Configuration -> Storage."""
    t = now()
    for row in Setting.query.filter(Setting.key.like("debug.%")).all():
        try:
            pk = int(row.key.split(".", 1)[1])
        except ValueError:
            continue
        device = db.session.get(Device, pk)
        if device is None:
            continue
        cfg = get(device)
        if cfg["del_on"]:
            InfoLog.query.filter(InfoLog.device_fk == pk, InfoLog.ts < t - cfg["del_days"] * 86400).delete(synchronize_session=False)
    db.session.commit()


# ---------------------------------------------------------------- the log
def record(device, source, ok, tries=1, error=None, extra=None):
    """One entry: the info the meter sent last (ok) or the reason there is none."""
    info = dict(device.last_info or {}) if ok else {}
    if ok:
        info.update(extra or {})
        why = restarts.cause(device, info, device.last_info_at)   # "restart": did the server ask for it?
        if why:
            info["restart_cause"] = why
    row = InfoLog(device_fk=device.id, ts=now(), source=source, ok=ok, tries=tries,
                  info=info, error=None if ok else (error or "Get Meter Info failed")[:200])
    db.session.add(row)
    db.session.flush()
    Command.query.filter(Command.device_fk == device.id, Command.c == "get_info", Command.created_at < now() - 3600).delete(synchronize_session=False)   # (one per save would pile up)
    extra = InfoLog.query.filter_by(device_fk=device.id).count() - MAX_ENTRIES
    if extra > 0:
        old = (InfoLog.query.filter_by(device_fk=device.id).order_by(InfoLog.ts, InfoLog.id).limit(extra).all())
        for r in old:
            db.session.delete(r)
    db.session.commit()
    return row


def save_now(device, wait_s=10.0, source="manual", extra=None):
    """[Save the Get Meter Info Now]: ask the meter, wait for its answer, store it. -> (ok, message)"""
    if not hub.is_online(device.id):
        record(device, source, False, 1, "The meter is offline")
        return False, "The meter is offline: Get Meter Info failed (saved in the log)."
    before = device.last_info_at
    cmd, err = commands.issue(device, "get_info", {}, None)
    if err is not None:
        record(device, source, False, 1, f"The command was refused ({err})")
        return False, f"Get Meter Info failed ({err}); saved in the log."
    end = time.time() + wait_s
    while time.time() < end:
        time.sleep(0.4)
        db.session.rollback()   # see what the connection thread of the meter committed
        db.session.refresh(device)
        if device.last_info_at != before:
            record(device, source, True, extra=extra)
            return True, "Get Meter Info saved in the log (tab Meter Info)."
    record(device, source, False, 1, "The meter did not answer")
    return False, "The meter did not answer: Get Meter Info failed (saved in the log)."


def clear_last_reset(device, user):
    """[Clear Last reset]: save the Get Meter Info first (the error is kept in the log), then tell the meter to clear it. -> (ok, message)"""
    who = restarts.who_when(user)
    ok, msg = save_now(device, source="clear", extra={"cleared_by": who})
    if not ok:
        return False, "Not cleared: " + msg
    cmd, err = commands.issue(device, "clear_reset", {}, user)
    if err is not None:
        return False, f"The info was saved, but the meter was not told to clear it ({err})."
    return True, f"Get Meter Info saved in the log, then the meter was told to clear its Last reset ({who})."


# ---------------------------------------------------------------- the jobs (every 5 s, services/scheduler.py)
def on_connect(device):
    """The meter is back: save its info after the wait the user chose."""
    cfg = get(device)
    if cfg["recon"]:
        JOBS[(device.id, "reconnect")] = {"due": now() + cfg["recon_s"], "left": 1 + cfg["retries"], "tries": 0, "sent_at": None, "before": None}


def _fail_try(device, source, job, cfg, why):
    job["sent_at"] = None
    job["left"] -= 1
    if job["left"] > 0:
        job["due"] = now() + cfg["retry_s"]
        return
    JOBS.pop((device.id, source), None)
    record(device, source, False, job["tries"], f"Get Meter Info failed: {why}")
    log.info("Get Meter Info of %s failed after %d tries (%s): %s", device.device_id, job["tries"], source, why)


def _work(device, source, job, cfg):
    t = now()
    if job["sent_at"] is not None:   # waiting for the answer
        db.session.refresh(device)
        if device.last_info_at != job["before"]:
            JOBS.pop((device.id, source), None)
            if source == "periodic":
                _last_periodic[device.id] = t
            record(device, source, True, job["tries"])
        elif t - job["sent_at"] >= ANSWER_WAIT_S:
            _fail_try(device, source, job, cfg, "the meter did not answer")
        return
    if job["due"] > t:
        return
    job["tries"] += 1
    if not hub.is_online(device.id):
        _fail_try(device, source, job, cfg, "the meter is offline")
        return
    job["before"] = device.last_info_at
    cmd, err = commands.issue(device, "get_info", {}, None)
    if err is not None:
        _fail_try(device, source, job, cfg, f"the command was refused ({err})")
        return
    job["sent_at"] = t


def run():
    """Start the periodic rounds that are due and carry every running job one step on."""
    rows = Setting.query.filter(Setting.key.like("debug.%")).all()
    wanted = {}
    for row in rows:
        try:
            pk = int(row.key.split(".", 1)[1])
        except ValueError:
            continue
        wanted[pk] = row
    for pk in list(wanted):
        device = db.session.get(Device, pk)
        if device is None or device.removed_at or device.purged:
            continue
        cfg = get(device)
        t = now()
        if cfg["periodic"] and (pk, "periodic") not in JOBS and hub.is_online(pk) and t - _last_periodic.get(pk, 0) >= cfg["every_s"]:
            _last_periodic[pk] = t
            JOBS[(pk, "periodic")] = {"due": t, "left": 1 + cfg["retries"], "tries": 0, "sent_at": None, "before": None}
        if cfg["sched"] and (pk, "scheduled") not in JOBS:
            local = datetime.fromtimestamp(t, timezone.utc).astimezone(settings.tz())
            hh, mm = cfg["sched_at"].split(":")
            late = (local.hour * 60 + local.minute) * 60 + local.second - (int(hh) * 60 + int(mm)) * 60
            today = local.date().isoformat()
            if local.weekday() in cfg["sched_days"] and 0 <= late < SCHED_WINDOW_S and _last_sched.get(pk) != today:
                _last_sched[pk] = today
                JOBS[(pk, "scheduled")] = {"due": t, "left": 1 + cfg["retries"], "tries": 0, "sent_at": None, "before": None}
        for source in ("periodic", "reconnect", "scheduled"):
            job = JOBS.get((pk, source))
            if job is None:
                continue
            if (source == "periodic" and not cfg["periodic"]) or (source == "reconnect" and not cfg["recon"]) \
                    or (source == "scheduled" and not cfg["sched"]):
                JOBS.pop((pk, source), None)
                continue
            _work(device, source, job, cfg)
    for k in [k for k in JOBS if k[0] not in wanted]:   # settings gone (meter removed)
        JOBS.pop(k, None)
