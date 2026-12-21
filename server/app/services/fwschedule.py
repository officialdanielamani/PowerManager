"""Schedule Firmware Update: an OTA update of a meter planned for a date and time (docs/server-ui.md, docs/protocol.md §14).

At the time the server does what [Upload the Firmware to Meter] does (services/firmware.start). A meter that is offline then is
tried again every 30 s for GRACE_S; after that the schedule is "missed". The users who switched on "Schedule Firmware Update"
(Notifications, Device Status) hear about every step."""
from ..extensions import db
from ..models import Device, Firmware, FirmwareSchedule, User, now
from . import firmware as fw_svc, notify, settings

MIN_AHEAD_S = 300
MAX_AHEAD_S = 366 * 86400
GRACE_S = 3600


def _when(body, errors):
    """The date and time (display time zone) from the request: ISO local 'YYYY-MM-DDTHH:MM'."""
    at = settings.local_to_epoch(str(body.get("date") or ""))
    if at is None:
        errors.append("Pick the date and time.")
        return None
    t = now()
    if at < t + MIN_AHEAD_S:
        errors.append("The time must be at least 5 minutes in the future.")
        return None
    if at > t + MAX_AHEAD_S:
        errors.append("The time is too far ahead (a year at most).")
        return None
    return at


def pending_for(device):
    return FirmwareSchedule.query.filter_by(device_fk=device.id, state="pending").first()


def create(fw, device, body, user):
    """-> (schedule, errors)"""
    errors = []
    at = _when(body, errors)
    v = fw_svc.verdict(fw, device, scheduling=True)
    errors += v["blocked"]
    if pending_for(device):
        errors.append("This meter already has a scheduled update: change or cancel it in Pending Update.")
    if errors:
        return None, errors
    s = FirmwareSchedule(device_fk=device.id, firmware_fk=fw.id, fw_title=fw.title, fw_version=fw.version, run_at=at,
                         created_by=user.id if user else None)
    db.session.add(s)
    db.session.commit()
    notify.notify(device, "fw_schedule", f"Firmware update scheduled: {fw.title} {fw.version} on {settings.fmt_ts(at, with_seconds=False)}")
    db.session.commit()
    return s, []


def edit(s, body, user):
    errors = []
    if s.state != "pending":
        return ["This schedule is not pending any more."]
    at = _when(body, errors)
    if errors:
        return errors
    s.run_at, s.updated_at = at, now()
    d = db.session.get(Device, s.device_fk)
    notify.notify(d, "fw_schedule", f"Firmware update changed: {s.fw_title} {s.fw_version} on {settings.fmt_ts(at, with_seconds=False)}")
    db.session.commit()
    return []


def cancel(s, why="cancelled"):
    if s.state != "pending":
        return False
    s.state, s.note, s.updated_at = "cancelled", why[:200], now()
    d = db.session.get(Device, s.device_fk)
    if d is not None:
        notify.notify(d, "fw_schedule", f"Scheduled firmware update cancelled: {s.fw_title} {s.fw_version}"
                      + ("" if why == "cancelled" else f" ({why})"))
    db.session.commit()
    return True


def cancel_for_firmware(fid):
    """The firmware was deleted: its schedules cannot run."""
    for s in FirmwareSchedule.query.filter_by(firmware_fk=fid, state="pending").all():
        cancel(s, "the firmware was deleted")


def run():
    """Scheduler job (every 30 s): start the updates that are due."""
    from . import hub
    t = now()
    for s in FirmwareSchedule.query.filter(FirmwareSchedule.state == "pending", FirmwareSchedule.run_at <= t).all():
        d = db.session.get(Device, s.device_fk)
        fw = db.session.get(Firmware, s.firmware_fk) if s.firmware_fk else None
        if d is None or d.removed_at or fw is None:
            s.state, s.note, s.updated_at = "failed", "the meter or the firmware is gone", t
            continue
        if t > s.run_at + GRACE_S:   # the time is long gone (the server was down, e.g. during an update): never start it late
            s.state, s.note, s.updated_at = "missed", "the server was not running at the set time", t
            notify.notify(d, "fw_schedule", f"Scheduled firmware update missed: {s.fw_title} {s.fw_version} (the set time was more than an hour ago)")
            continue
        if not hub.is_online(d.id):
            if t > s.run_at + GRACE_S:
                s.state, s.note, s.updated_at = "missed", "the meter was offline for an hour after the set time", t
                notify.notify(d, "fw_schedule", f"Scheduled firmware update missed: {s.fw_title} {s.fw_version} (the meter was offline)")
            continue
        user = db.session.get(User, s.created_by) if s.created_by else None
        job, err = fw_svc.start(fw, d, user)
        if err:
            s.state, s.note, s.updated_at = "failed", err[:200], t
            notify.notify(d, "fw_schedule", f"Scheduled firmware update could not start: {err}")
        else:
            s.state, s.note, s.updated_at = "started", f"job {job.id}", t
            notify.notify(d, "fw_schedule", f"Firmware update started: {s.fw_title} {s.fw_version}")
    db.session.commit()


def view(s):
    d = db.session.get(Device, s.device_fk)
    return {"id": s.id, "device_id": d.device_id if d else "", "name": d.name if d else "", "meter": s.device_fk,
            "firmware": s.firmware_fk, "title": s.fw_title, "version": s.fw_version, "run_at": s.run_at,
            "run_at_local": settings.fmt_ts(s.run_at, with_seconds=False),
            "date": settings.epoch_to_local_input(s.run_at),
            "state": s.state, "note": s.note or ""}
