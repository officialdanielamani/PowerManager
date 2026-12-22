"""Debug Mode: Get Meter Info saved to the log (Meter Info tab), the Historical button of the events, the time buttons (gear)."""
import json

import pytest

from app.extensions import db
from app.models import Device, Incident, InfoLog, now
from app.services import hub, infolog

from .test_access import _meter


def form(**kw):
    f = {"dbg_every_n": "1", "dbg_every_unit": "min", "dbg_recon_n": "30", "dbg_retries": "3", "dbg_retry_n": "30"}
    f.update(kw)
    return f


def test_settings_defaults_and_validation(app):
    with app.app_context():
        pk = _meter("Dbg", "DBG00001")
        d = db.session.get(Device, pk)
        assert infolog.get(d) == {"periodic": False, "every_s": 60, "recon": False, "recon_s": 30, "sched": False, "sched_at": "00:00", "sched_days": [0, 1, 2, 3, 4, 5, 6], "retries": 3, "retry_s": 30, "del_on": False, "del_days": 120}
        cfg, err = infolog.parse_form(form(dbg_periodic="on", dbg_every_n="2", dbg_every_unit="hours", dbg_recon="on", dbg_recon_n="60", dbg_retries="0", dbg_retry_n="10"))
        assert not err and cfg == {"periodic": True, "every_s": 7200, "recon": True, "recon_s": 60, "sched": False, "sched_at": "00:00", "sched_days": [0, 1, 2, 3, 4, 5, 6], "retries": 0, "retry_s": 10, "del_on": False, "del_days": 120}
        infolog.save(d, cfg)
        assert infolog.get(d) == cfg and infolog.split_every(7200) == (2, "hours") and infolog.split_every(90) == (90, "sec") and infolog.split_every(120) == (2, "min")
        for bad in (form(dbg_every_n="10", dbg_every_unit="sec"), form(dbg_every_n="2", dbg_every_unit="hours", dbg_retries="11"), form(dbg_recon_n="0"),
                    form(dbg_recon_n="1801"), form(dbg_retry_n="9"), form(dbg_retry_n="901"), form(dbg_every_n="x"), form(dbg_every_n="25", dbg_every_unit="hours")):
            assert infolog.parse_form(bad)[1], bad


@pytest.fixture()
def meter(app, monkeypatch):
    with app.app_context():
        pk = _meter("Dbg", "DBG00002")
        d = db.session.get(Device, pk)
        sent = []
        monkeypatch.setattr(hub, "is_online", lambda _pk: True)
        monkeypatch.setattr(infolog.commands, "issue", lambda dev, c, params=None, user=None: (sent.append(c), (None, None))[1])
        yield d, sent


def answer(d, **info):
    d.last_info = dict({"fw": "1.2.15", "reset": "restart", "heap": 150000, "heap_min": 100000, "uptime": 60}, **info)
    d.last_info_at = (d.last_info_at or 0) + 1
    db.session.commit()


def test_periodic_saves_and_retries_then_logs_the_failure(app, meter, monkeypatch):
    d, sent = meter
    infolog.save(d, dict(infolog.DEFAULTS, periodic=True, every_s=60, retries=2, retry_s=10))
    clock = [now()]
    monkeypatch.setattr(infolog, "now", lambda: clock[0])
    infolog.run()                                     # first round starts at once
    assert sent == ["get_info"] and InfoLog.query.count() == 0
    answer(d)                                         # the meter answers
    infolog.run()
    row = InfoLog.query.one()
    assert row.ok and row.source == "periodic" and row.info["fw"] == "1.2.15" and row.tries == 1
    clock[0] += 30
    infolog.run()
    assert sent == ["get_info"]                       # not yet 60 s
    clock[0] += 31
    infolog.run()                                     # next round, nobody answers: 3 tries 10 s apart (+ 20 s waiting each)
    for _ in range(30):
        if InfoLog.query.filter_by(ok=False).count():
            break
        clock[0] += 21
        infolog.run()
    assert len(sent) == 4                             # the first round + this one (1 + 2 retries)
    bad = InfoLog.query.filter_by(ok=False).one()
    assert bad.tries == 3 and "failed" in bad.error and bad.source == "periodic"


def test_reconnect_waits_then_saves(app, meter, monkeypatch):
    d, sent = meter
    infolog.save(d, dict(infolog.DEFAULTS, recon=True, recon_s=60))
    clock = [now()]
    monkeypatch.setattr(infolog, "now", lambda: clock[0])
    infolog.on_connect(d)
    infolog.run()
    assert sent == []                                 # the 60 s are not over
    clock[0] += 61
    infolog.run()
    assert sent == ["get_info"]
    answer(d)
    infolog.run()
    row = InfoLog.query.one()
    assert row.ok and row.source == "reconnect"
    infolog.save(d, dict(infolog.DEFAULTS))           # off: nothing is started
    infolog.on_connect(d)
    assert (d.id, "reconnect") not in infolog.JOBS


def test_offline_meter_is_a_failed_try(app, meter, monkeypatch):
    d, sent = meter
    monkeypatch.setattr(hub, "is_online", lambda _pk: False)
    ok, msg = infolog.save_now(d)
    assert not ok and "offline" in msg
    r = InfoLog.query.one()
    assert (r.source, r.ok) == ("manual", False)


def test_tab_download_delete_and_config(app, admin, monkeypatch):
    with app.app_context():
        pk = _meter("Dbg", "DBG00003")
        d = db.session.get(Device, pk)
        t = now()
        db.session.add_all([InfoLog(device_fk=pk, ts=t - 100, source="manual", ok=True, info={"fw": "1.2.15", "reset": "CRASH (task watchdog)", "heap_min": 90000, "rssi": -80}),
                            InfoLog(device_fk=pk, ts=t - 50, source="periodic", ok=False, tries=4, info={}, error="Get Meter Info failed: the meter did not answer")])
        db.session.add(Incident(device_fk=pk, type="offline", started_at=t - 3000, ended_at=t - 2990, duration_s=10))
        db.session.commit()
        ids = [r.id for r in InfoLog.query.order_by(InfoLog.ts).all()]
    page = admin.get(f"/meters/{pk}").get_data(as_text=True)
    assert "Meter Info" in page and "CRASH (task watchdog)" in page and "Get Meter Info failed" in page and "ilTable" in page
    assert page.index("Historical Events") < page.index("Sessions") < page.index("tabInfoLog")
    assert 'data-hist-label="Event offline (±5 min)"' in page                    # the Historical button of an event (a short one gets 5 minutes around it)
    csv_text = admin.get(f"/meters/{pk}/infolog/download?fmt=csv&ids={ids[0]}").get_data(as_text=True)
    assert "Last reset" in csv_text and "CRASH (task watchdog)" in csv_text and "Get Meter Info failed" not in csv_text
    data = json.loads(admin.get(f"/meters/{pk}/infolog/download?fmt=json").get_data(as_text=True))
    assert len(data) == 2 and data[0]["info"]["fw"] == "1.2.15" and data[1]["ok"] is False
    one = admin.get(f"/meters/{pk}/infolog/{ids[0]}").get_json()
    assert one["info"]["reset"].startswith("CRASH") and one["ok"]
    r = admin.post(f"/meters/{pk}/infolog/delete", json={"ids": [ids[1]]}).get_json()
    assert r["ok"] and r["deleted"] == 1
    with app.app_context():
        assert InfoLog.query.filter_by(device_fk=pk).count() == 1
    # Meter Configuration -> General -> Debug Mode is saved with the form
    cfgpage = admin.get(f"/meters/{pk}/configure").get_data(as_text=True)
    assert "Debug Mode" in cfgpage and "Save the Get Meter Info Now" in cfgpage


def test_range_last_is_the_past_n_seconds(app, admin):
    with app.app_context():
        pk = _meter("Dbg", "DBG00004")
    j = admin.get(f"/meters/{pk}/history?range=last&secs=5400&ch=0").get_json()
    assert 5390 <= j["end"] - j["start"] <= 5410
    j = admin.get(f"/meters/{pk}/history?range=last&secs=1&ch=0").get_json()
    assert 9 <= j["end"] - j["start"] <= 11            # at least 10 seconds


def test_configure_saves_and_rejects_debug_mode(app, admin):
    from .test_manager import _cfg_form
    with app.app_context():
        pk = _meter("Dbg", "DBG00005")
    f = _cfg_form("Dbg")
    f.update(form(dbg_periodic="on", dbg_every_n="5", dbg_every_unit="min", dbg_recon="on", dbg_recon_n="45", dbg_retries="2", dbg_retry_n="20"))
    assert admin.post(f"/meters/{pk}/configure", data=f).status_code in (200, 302)
    with app.app_context():
        assert infolog.get(db.session.get(Device, pk)) == {"periodic": True, "every_s": 300, "recon": True, "recon_s": 45, "sched": False, "sched_at": "00:00", "sched_days": [0, 1, 2, 3, 4, 5, 6], "retries": 2, "retry_s": 20, "del_on": False, "del_days": 120}
    page = admin.get(f"/meters/{pk}/configure").get_data(as_text=True)
    assert 'name="dbg_every_n" value="5"' in page and '<option value="min" selected>' in page
    f2 = dict(f, dbg_retries="11")
    r = admin.post(f"/meters/{pk}/configure", data=f2)
    assert r.status_code == 200 and "number of retries must be 0-10" in r.get_data(as_text=True)
    with app.app_context():
        assert infolog.get(db.session.get(Device, pk))["retries"] == 2     # not saved
    f3 = _cfg_form("Dbg")                                                      # a form without the fields keeps them
    assert admin.post(f"/meters/{pk}/configure", data=f3).status_code in (200, 302)
    with app.app_context():
        assert infolog.get(db.session.get(Device, pk))["every_s"] == 300


def test_auto_delete_of_old_entries(app, admin):
    from .test_manager import _cfg_form
    with app.app_context():
        pk = _meter("Dbg", "DBG00006")
        t = now()
        db.session.add_all([InfoLog(device_fk=pk, ts=t - 130 * 86400, info={}), InfoLog(device_fk=pk, ts=t - 10 * 86400, info={})])
        db.session.commit()
        infolog.save(db.session.get(Device, pk), dict(infolog.DEFAULTS))
        infolog.cleanup()
        assert InfoLog.query.filter_by(device_fk=pk).count() == 2           # off by default
    f = _cfg_form("Dbg", dbg_del="on", dbg_del_n="120")
    assert admin.post(f"/meters/{pk}/configure", data=f).status_code in (200, 302)
    page = admin.get(f"/meters/{pk}/configure").get_data(as_text=True)
    assert "Get Meter Info Data more than" in page and 'name="dbg_del_n" value="120"' in page
    with app.app_context():
        infolog.cleanup()
        assert InfoLog.query.filter_by(device_fk=pk).count() == 1           # the 130-day-old one is gone
    assert admin.post(f"/meters/{pk}/configure", data=_cfg_form("Dbg", dbg_del="on", dbg_del_n="0")).status_code == 200


def test_scheduled_save_at_time_on_chosen_days(app, meter, monkeypatch):
    from datetime import datetime, timezone
    d, sent = meter
    with app.app_context():
        cfg, err = infolog.parse_form(form(dbg_sched="on", dbg_sched_at="08:30", dbg_sched_day=["0", "2"]))
        assert not err and cfg["sched"] and cfg["sched_at"] == "08:30" and cfg["sched_days"] == [0, 2]
        assert infolog.parse_form(form(dbg_sched="on", dbg_sched_at="8:3x"))[1]
        assert infolog.parse_form(form(dbg_sched="on", dbg_sched_at="08:30"))[1]   # no day chosen
        infolog.save(d, cfg)
        infolog.JOBS.clear(); infolog._last_sched.clear()
        monkeypatch.setattr(infolog.settings, "tz", lambda: timezone.utc)
        def at(y, m, dd, h, mi):
            return int(datetime(y, m, dd, h, mi, tzinfo=timezone.utc).timestamp())
        monday = (2026, 12, 21)   # a Monday
        for ts, expect in ((at(*monday, 8, 29), False), (at(*monday, 8, 31), True)):
            infolog.JOBS.clear(); infolog._last_sched.clear()
            monkeypatch.setattr(infolog, "now", lambda ts=ts: ts)
            infolog.run()
            assert ((d.id, "scheduled") in infolog.JOBS) is expect
        monkeypatch.setattr(infolog, "now", lambda: at(*monday, 8, 32))
        infolog.JOBS.clear()
        infolog.run()
        assert (d.id, "scheduled") not in infolog.JOBS   # once a day
        infolog.JOBS.clear(); infolog._last_sched.clear()
        monkeypatch.setattr(infolog, "now", lambda: at(2026, 12, 22, 8, 31))   # Tuesday: not chosen
        infolog.run()
        assert (d.id, "scheduled") not in infolog.JOBS
        monkeypatch.setattr(infolog, "now", lambda: at(2026, 12, 23, 9, 45))   # Wednesday, 75 min late: skipped
        infolog.run()
        assert (d.id, "scheduled") not in infolog.JOBS
        infolog.JOBS.clear()


def test_restart_cause_from_the_server(app, meter, monkeypatch):
    """A saved Get Meter Info says whether the "restart" was asked by the server (reboot command / firmware update) or not."""
    from app.services import restarts
    d, sent = meter
    with app.app_context():
        t = int(__import__("time").time())
        monkeypatch.setattr(restarts, "now", lambda: t - 300)
        restarts.note(d, "reboot", None, delay_s=60)
        monkeypatch.setattr(restarts, "now", lambda: t - 7200)
        restarts.note(d, "update", None, ver_from="1.2.14", ver_to="1.2.15")
        info = {"reset": "restart", "uptime": 200}
        assert "Restart command from the server" in restarts.cause(d, info, t) and "countdown 60 s" in restarts.cause(d, info, t)
        assert "Firmware update from the server" in restarts.cause(d, {"reset": "restart", "uptime": 7000}, t) and "1.2.14 to 1.2.15" in restarts.cause(d, {"reset": "restart", "uptime": 7000}, t)
        assert restarts.cause(d, {"reset": "restart", "uptime": 40000}, t).startswith("Not asked by the server")   # an older boot
        assert restarts.cause(d, {"reset": "CRASH (task watchdog)", "uptime": 200}, t) is None
        assert restarts.cause(d, {"reset": "power on", "uptime": 200}, t) is None
        answer(d, reset="restart", uptime=200)
        d.last_info_at = t
        db.session.commit()
        row = infolog.record(d, "manual", True)
        assert "Restart command from the server" in row.info["restart_cause"]


def test_clear_last_reset_saves_first_then_clears(app, meter, monkeypatch):
    d, sent = meter
    with app.app_context():
        from types import SimpleNamespace
        admin_u = SimpleNamespace(username="admin", id=None)
        d = db.session.get(Device, d.id)
        monkeypatch.setattr(infolog.time, "sleep", lambda s: None)
        issued = []
        monkeypatch.setattr(infolog.commands, "issue", lambda dev, c, params=None, user=None: (issued.append((c, user)), answer(dev, reset="CRASH (task watchdog) [up 20 s]", uptime=900) if c == "get_info" else None, (None, None))[2])
        ok, msg = infolog.clear_last_reset(d, admin_u)
        assert ok and [c for c, _ in issued] == ["get_info", "clear_reset"], msg
        row = InfoLog.query.filter_by(device_fk=d.id, source="clear").one()
        assert row.ok and "CRASH" in row.info["reset"] and row.info["cleared_by"].startswith("admin ")
        issued.clear()
        monkeypatch.setattr(hub, "is_online", lambda _pk: False)   # offline: nothing is cleared (the error would be lost)
        ok, msg = infolog.clear_last_reset(d, admin_u)
        assert not ok and msg.startswith("Not cleared") and not [c for c, _ in issued if c == "clear_reset"]


def test_command_notes_who_and_when(app, meter):
    from app.services import commands, restarts
    from types import SimpleNamespace
    d, sent = meter
    with app.app_context():
        u = SimpleNamespace(username="admin")
        d = db.session.get(Device, d.id)
        assert restarts.who_when(u).startswith("admin 20") and len(restarts.who_when(None)) <= 47 and restarts.who_when(None).startswith("server ")
        assert restarts.cause(d, {"reset": "CRASH", "boot_reset": "Firmware update (admin 2026-12-21 14:02)", "uptime": 5}, 1000) == "Asked by the server: Firmware update (admin 2026-12-21 14:02)"


def test_info_keeps_this_boot_kept_error_and_previous_run(app, meter):
    """The meter's boot_reset / reset_kept / prev_up must not be dropped on the way in: the page shows "This boot" and how long the
    previous run lasted, and the restart cause is decided from this boot's reason, not from an error that is kept from earlier."""
    from app.services import ingest, restarts
    d, sent = meter
    with app.app_context():
        d = db.session.get(Device, d.id)
        ingest.h_info(None, d, {"uptime": 40, "reset": "LR:7 CRASH (task watchdog) [up 6 h 12 min (22320 s), heap min 90000 B]", "reset_kept": True,
                                "boot_reset": "Firmware update (admin 2026-12-21 14:02)", "prev_up": 22320})
        info = d.last_info
        assert info["boot_reset"].startswith("Firmware update") and info["reset_kept"] is True and info["prev_up"] == 22320
        assert restarts.cause(d, info, 1000) == "Asked by the server: Firmware update (admin 2026-12-21 14:02)"
        row = infolog.record(d, "manual", True)
        db.session.commit()
        assert row.info["prev_up"] == 22320


def test_stale_reboot_hardware_profile_is_not_sent_after_days(app, meter):
    """A hardware profile that restarts the meter waited offline for days: it is cancelled when the meter is back, a fresh one is sent."""
    from app.models import Command
    from app.services import commands
    d, sent = meter
    with app.app_context():
        d = db.session.get(Device, d.id)
        old = Command(device_fk=d.id, c="hw_profile", params={"ver": 1, "mode": "reboot", "delay_s": 60}, created_at=now() - 2 * 86400)
        fresh = Command(device_fk=d.id, c="hw_profile", params={"ver": 2, "mode": "reboot", "delay_s": 60})
        live = Command(device_fk=d.id, c="hw_profile", params={"ver": 3, "mode": "live"}, created_at=now() - 2 * 86400)
        db.session.add_all([old, fresh, live])
        db.session.commit()
        got = []
        conn = type("C", (), {"send": lambda self, m: got.append(m)})()
        commands.flush_pending(d, conn)
        assert [m["ver"] for m in got] == [2, 3] and old.cancelled and not fresh.cancelled


def test_aux_relay_name_in_the_relay_list(app, meter):
    from app.services import auxcfg
    d, _ = meter
    with app.app_context():
        d = db.session.get(Device, d.id)
        d.caps = {"relay_n": 4, "ch_relay": 1}
        d.cfg = dict(d.cfg or {}, aux=[{"name": ""}, {"name": ""}, {"name": "Fan"}])
        owners = {r["n"]: r["owner"] for r in auxcfg.relays(d)}
        assert owners[1] == "the measured line" and owners[4] == "AUX3 Fan" and owners[2] == "AUX1"
