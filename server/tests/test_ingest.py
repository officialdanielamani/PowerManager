import pytest

from app.extensions import db
from app.models import Device, Incident, Measurement, now
from app.routes.device_api import ensure_device_defaults
from app.services import commands, devconfig, history, incidents, ingest, rollup, settings

from .conftest import FakeConn


@pytest.fixture()
def device(app):
    with app.app_context():
        d = Device(device_id="MTR1", name="Dryer", caps={"channels": 1}, cfg={}, pair_gen=1)
        db.session.add(d)
        db.session.flush()
        ensure_device_defaults(d, reset=True)
        db.session.commit()
        yield d


def tel(seq, ts, e, w=100.0):
    return {"seq": seq, "ts": ts, "tv": 1, "ch": [{"i": 0, "v": 230.0, "a": w / 230, "w": w, "pf": 1, "hz": 50, "e": e}]}


def test_telemetry_dedup_and_ack(app, device):
    conn = FakeConn()
    t = now() - 100
    msg = {"t": "tel", "items": [tel(1, t, 1.0), tel(2, t + 10, 1.1)]}
    ingest.handle(conn, device, msg)
    ingest.handle(conn, device, msg)  # resent after a lost ack
    assert Measurement.query.count() == 2
    assert conn.sent[-1]["t"] == "ack" and conn.sent[-1]["last_seq"] == 2


def test_time_estimation_from_uptime(app, device):
    conn = FakeConn()
    ingest.handle(conn, device, {"t": "hello", "up": 500, "boot": 3, "cfg_ver": 1})
    ingest.handle(conn, device, {"t": "tel", "items": [{"seq": 5, "ts": 400, "tv": 0, "boot": 3,
                                                        "ch": [{"i": 0, "w": 1}]}]})
    m = Measurement.query.one()
    assert m.time_estimated and abs(m.ts - (now() - 100)) <= 2


def test_incidents_from_events(app, device):
    conn = FakeConn()
    t = now() - 60
    ingest.handle(conn, device, {"t": "evt", "seq": 1, "ts": t, "tv": 1, "e": "overcurrent", "ch": 0, "val": 11.5, "limit": 10.2})
    ingest.handle(conn, device, {"t": "evt", "seq": 2, "ts": t + 30, "tv": 1, "e": "trip_reset", "src": "local", "by": "admin"})
    ingest.handle(conn, device, {"t": "evt", "seq": 3, "ts": t + 5, "tv": 1, "e": "tamper_open"})
    inc = Incident.query.filter_by(type="trip").one()
    assert inc.duration_s == 30 and inc.detail["reset_src"] == "local" and inc.detail["a"] == 11.5
    assert Incident.query.filter_by(type="tamper", ended_at=None).count() == 1


def test_state_sync_then_late_event_fixes_times(app, device):
    """Reconnect: hello says tamper closed before the buffered tamper_close event arrives."""
    conn = FakeConn()
    t = now() - 300
    ingest.handle(conn, device, {"t": "evt", "seq": 1, "ts": t, "tv": 1, "e": "tamper_open"})
    ingest.handle(conn, device, {"t": "hello", "up": 10, "cfg_ver": 1, "state": {"tamper": False, "ac": False}})
    inc = Incident.query.filter_by(type="tamper").one()
    assert inc.detail.get("closed_by") == "state_sync"
    ingest.handle(conn, device, {"t": "evt", "seq": 2, "ts": t + 60, "tv": 1, "e": "tamper_close"})
    ingest.handle(conn, device, {"t": "evt", "seq": 3, "ts": t + 20, "tv": 1, "e": "ac_lost"})
    inc = db.session.get(Incident, inc.id)
    assert inc.ended_at == t + 60 and inc.duration_s == 60
    power = Incident.query.filter_by(type="power").one()
    assert power.started_at == t + 20  # corrected from the state-sync time


def test_offline_incident_and_reconnect(app, device):
    conn = FakeConn()
    ingest.on_connect(device, conn)
    ingest.on_disconnect(device, "connection_lost")
    assert incidents.find_open(device.id, "offline") is not None
    ingest.on_connect(device, conn)
    assert incidents.find_open(device.id, "offline") is None


def test_offline_grace_hides_short_drops(app, device):
    from app.services import settings
    settings.set_many({f"offline_grace_s.{device.id}": "60"})
    conn = FakeConn()
    ingest.on_connect(device, conn)
    ingest.on_disconnect(device, "connection_lost")
    assert incidents.find_open(device.id, "offline") is None   # not yet
    ingest.on_connect(device, conn)                              # back after a moment
    ingest.flush_pending_offline()
    assert Incident.query.filter_by(type="offline").count() == 0
    # a long drop: the Offline event starts when the meter was lost
    ingest.on_disconnect(device, "connection_lost")
    lost = ingest._pending_off[device.id][0]
    ingest._pending_off[device.id] = (lost - 120, "connection_lost")
    ingest.flush_pending_offline()
    inc = incidents.find_open(device.id, "offline")
    assert inc is not None and inc.started_at == lost - 120


def test_hello_pushes_outdated_config(app, device):
    conn = FakeConn()
    device.cfg_ver_wanted = 3
    db.session.commit()
    ingest.handle(conn, device, {"t": "hello", "up": 1, "cfg_ver": 2})
    assert [m["t"] for m in conn.sent if m["t"] != "link_key"] == ["welcome", "cfg"]
    ingest.handle(conn, device, {"t": "cfg_ack", "ver": 3, "ok": True})
    assert device.synced


def test_daily_reset_converted_to_utc(app):
    with app.app_context():
        settings.set_many({"timezone": "Asia/Kuala_Lumpur"})
        cfg = devconfig.default_cfg(1)
        cfg.update(sess_mode="daily", daily_at="01:00", auto=True)
        doc = devconfig.to_device(cfg, 2)
    assert doc["cfg"]["sess"] == {"mode": "daily", "auto": True, "keep": False, "daily_utc_min": 17 * 60}


def test_rollups_and_history(app, device):
    conn = FakeConn()
    base = now() - now() % 3600 - 7200
    items = [tel(i + 1, base + i * 60, 1.0 + i * 0.01, w=600) for i in range(120)]
    ingest.handle(conn, device, {"t": "tel", "items": items[:100]})
    ingest.handle(conn, device, {"t": "tel", "items": items[100:]})
    while rollup.process_dirty():
        pass
    q = history.query(device.id, 0, base, base + 7200)
    assert q["source"] == "raw" and q["stats"]["kwh"] == pytest.approx(1.19, abs=1e-6)
    q = history.query(device.id, 0, base - 3 * 86400, base + 7200)
    assert q["source"] == "h" and q["stats"]["n"] == 120
    assert q["stats"]["kwh"] == pytest.approx(1.19, abs=1e-6)


def test_energy_ignores_resets():
    assert rollup.energy_kwh([5.0, 5.5, 0.1, 0.4], prev_e=4.9) == pytest.approx(0.9)


def test_session_progress_from_telemetry(app, device):
    """Session kWh comes with every reading, not only with (rare) state messages."""
    conn = FakeConn()
    t = now() - 30
    ingest.handle(conn, device, {"t": "evt", "seq": 1, "ts": t, "tv": 1, "e": "session_start", "sid": 4, "max": 2.0})
    ingest.handle(conn, device, {"t": "state", "sess": {"sid": 4, "kwh": 0.1, "max": 2.0, "status": "active"}})
    ingest.handle(conn, device, {"t": "tel", "items": [{**tel(2, t + 10, 5.0), "s": {"sid": 4, "kwh": 0.75}}]})
    assert device.last_state["sess"]["kwh"] == 0.75
    from app.models import Session
    assert Session.query.filter_by(sid=4).one().kwh_used == 0.75
    # telemetry from an older session is ignored
    ingest.handle(conn, device, {"t": "tel", "items": [{**tel(3, t + 11, 5.1), "s": {"sid": 3, "kwh": 9.9}}]})
    assert device.last_state["sess"]["kwh"] == 0.75


def test_kwh_action_option_reaches_device(app, device):
    with app.app_context():
        form = {"report_s": "60", "sess_mode": "duration", "dur_m": "5", "kwh_max_0": "2", "amp_max_0": "0",
                "daily_at": "00:00"}
        for action in ("end", "hold", "warn"):  # warn = "run as usual"
            cfg, errors = devconfig.parse_form({**form, "kwh_action_0": action}, device)
            ch = devconfig.to_device(cfg, 1)["cfg"]["ch"][0]
            assert not errors and ch["kwh_action"] == action and "kwh_end" not in ch
        cfg, _ = devconfig.parse_form(form, device)  # nothing chosen -> default "hold"
        assert devconfig.to_device(cfg, 1)["cfg"]["ch"][0]["kwh_action"] == "hold"


def _start(conn, device, sid, ts):
    ingest.handle(conn, device, {"t": "evt", "seq": sid * 10, "ts": ts, "tv": 1, "e": "session_start", "sid": sid, "max": 1.0})
    ingest.handle(conn, device, {"t": "state", "sess": {"sid": sid, "kwh": 0, "max": 1.0, "status": "active"}})


def test_server_ends_session_at_kwh_limit_even_without_session_end(app, device):
    """Older firmware only sent session_end on Renew; the session must still end at the limit."""
    from app.models import Session
    conn = FakeConn()
    t = now() - 600
    _start(conn, device, 1, t)
    ingest.handle(conn, device, {"t": "evt", "seq": 11, "ts": t + 120, "tv": 1, "e": "quota", "ch": 0, "kwh": 1.0})
    s = Session.query.filter_by(sid=1).one()
    assert s.ended_at == t + 120 and s.end_reason == "quota"
    # later Renew from old firmware sends session_end "manual": the kWh end is kept
    ingest.handle(conn, device, {"t": "evt", "seq": 12, "ts": t + 500, "tv": 1, "e": "session_end", "sid": 1, "reason": "manual"})
    s = Session.query.filter_by(sid=1).one()
    assert s.ended_at == t + 120 and s.end_reason == "quota"


def test_hold_action_keeps_session_open(app, device):
    from app.models import Session
    conn = FakeConn()
    t = now() - 600
    _start(conn, device, 2, t)
    ingest.handle(conn, device, {"t": "evt", "seq": 21, "ts": t + 60, "tv": 1, "e": "quota", "kwh": 1.0, "action": "hold"})
    assert Session.query.filter_by(sid=2).one().ended_at is None
    ingest.handle(conn, device, {"t": "evt", "seq": 22, "ts": t + 300, "tv": 1, "e": "session_end", "sid": 2, "reason": "expired"})
    assert Session.query.filter_by(sid=2).one().ended_at == t + 300


def test_session_price_locked_at_start(app, device):
    from app.models import Session
    device.currency, device.price_per_kwh = "MYR", 0.21
    conn = FakeConn()
    _start(conn, device, 3, now() - 100)
    ingest.handle(conn, device, {"t": "tel", "items": [{**tel(31, now() - 50, 5.0), "s": {"sid": 3, "kwh": 10.0}}]})
    device.price_per_kwh = 0.50  # price change does not touch a running session
    s = Session.query.filter_by(sid=3).one()
    assert s.price_per_kwh == 0.21 and s.currency == "MYR" and s.cost() == 2.1


def test_voltage_and_tamper_config(app, device):
    with app.app_context():
        base = {"report_s": "60", "sess_mode": "none", "daily_at": "00:00"}
        cfg, errors = devconfig.parse_form({**base, "volt_min": "200", "volt_max": "250", "volt_action": "end",
                                            "tamper_protect": "on", "tamper_action": "run"}, device)
        doc = devconfig.to_device(cfg, 1)["cfg"]
        assert not errors and doc["volt"] == {"min": 200.0, "max": 250.0, "action": "end"}
        assert doc["tamper"] == {"protect": True, "action": "run"}
        cfg, errors = devconfig.parse_form({**base, "volt_min": "250", "volt_max": "200"}, device)
        assert "Operating voltage: Min must be lower than Max" in errors
        cfg, _ = devconfig.parse_form(base, device)  # defaults
        doc = devconfig.to_device(cfg, 1)["cfg"]
        assert doc["volt"]["action"] == "hold" and doc["tamper"] == {"protect": False, "action": "hold"}


def test_voltage_incident_and_notification(app, device):
    from app.models import Incident, Notification, NotificationRule, User
    u = User(username="adm", role="admin")
    u.set_password("Str0ng!Passw0rd")
    db.session.add(u)
    db.session.flush()
    db.session.add(NotificationRule(device_fk=device.id, user_fk=u.id, type="voltage_range", enabled=True))
    db.session.commit()
    conn = FakeConn()
    t = now() - 100
    ingest.handle(conn, device, {"t": "evt", "seq": 1, "ts": t, "tv": 1, "e": "voltage_out", "v": 262.1,
                                 "min": 200, "max": 250, "dir": "high", "action": "hold"})
    ingest.handle(conn, device, {"t": "evt", "seq": 2, "ts": t + 40, "tv": 1, "e": "voltage_ok", "v": 231.0})
    inc = Incident.query.filter_by(type="voltage").one()
    assert inc.duration_s == 40 and inc.detail["dir"] == "high"
    n = Notification.query.filter_by(type="voltage_range").one()
    assert "too high" in n.message and "relay off" in n.message


def test_session_ended_by_protection(app, device):
    from app.routes.main import meter_summary
    conn = FakeConn()
    ingest.handle(conn, device, {"t": "state", "sess": {"sid": 5, "kwh": 0.2, "max": 0, "status": "ended",
                                                        "end_reason": "tamper", "ended": True},
                                 "relay": [{"i": 0, "on": False, "block": "ended"}]})
    with app.test_request_context():
        m = meter_summary(device, show_price=False)
    assert m["status"] == "ended_tamper" and m["sess_ended"] and m["relay_block"] == "ended"
    assert commands.relay_block_reason(device) == "session_expired"


def test_float_limit_from_meter_is_rounded(app, device):
    """Meters store limits as 32-bit floats: 0.05 arrives as 0.050000001."""
    from app.models import Session
    from app.routes.main import meter_summary
    conn = FakeConn()
    ingest.handle(conn, device, {"t": "evt", "seq": 1, "ts": now() - 10, "tv": 1, "e": "session_start",
                                 "sid": 2, "max": 0.050000001})
    ingest.handle(conn, device, {"t": "state", "sess": {"sid": 2, "kwh": 0.01, "max": 0.050000001, "status": "active"},
                                 "relay": [{"i": 0, "on": True, "block": None}]})
    assert Session.query.filter_by(sid=2).one().kwh_max == 0.05
    with app.test_request_context():
        assert meter_summary(device, show_price=False)["kwh_max"] == 0.05


def test_lost_session_end_is_closed_by_the_next_session(app, device):
    """A meter runs one session at a time: a session whose session_end never arrived is closed when the
    next one starts (end = that start), and a state message repairs older rows too."""
    from app.models import Session
    conn = FakeConn()
    t = now() - 7200
    ingest.handle(conn, device, {"t": "evt", "seq": 101, "ts": t, "tv": 1, "e": "session_start", "sid": 49, "max": 0.2})
    # session_end of 49 lost; 50 starts an hour later (auto renew)
    ingest.handle(conn, device, {"t": "evt", "seq": 103, "ts": t + 3600, "tv": 1, "e": "session_start", "sid": 50,
                                 "auto": True, "max": 0.2})
    s49 = Session.query.filter_by(sid=49).one()
    assert s49.ended_at == t + 3600 and s49.end_reason == "next"
    assert Session.query.filter_by(ended_at=None).count() == 1
    # old stuck rows (from before this fix) are closed by the next state message
    db.session.add(Session(device_fk=device.id, gen=device.pair_gen, sid=40, started_at=t - 9000))
    db.session.commit()
    ingest.handle(conn, device, {"t": "state", "relay": [{"i": 0, "on": True}],
                                 "sess": {"sid": 50, "start": t + 3600, "kwh": "0.05", "max": 0.2, "status": "active"}})
    assert [s.sid for s in Session.query.filter_by(ended_at=None).all()] == [50]


def test_session_summary_and_selected_csv(app, admin):
    """session_end carries min / max / avg ("sum"); the Sessions tab downloads the selected rows as a summary."""
    from app.models import Device, Session
    from .test_pairing import _code, _pair
    assert _pair(admin, _code(admin)).status_code == 200
    with app.app_context():
        d = Device.query.first()
        d.currency, d.price_per_kwh = "RM", 25
        conn, t = FakeConn(), now() - 3600
        ingest.handle(conn, d, {"t": "evt", "seq": 5, "ts": t, "tv": 1, "e": "session_start", "sid": 51, "max": 0.2})
        ingest.handle(conn, d, {"t": "evt", "seq": 6, "ts": t + 600, "tv": 1, "e": "session_end", "sid": 51,
                                "reason": "expired", "kwh": "0.1310",
                                "sum": {"n": 600, "v": ["253.3", "259.7", "255.6"], "a": ["0.000", "1.156", "0.546"],
                                        "w": ["0.0", "295.6", "135.2"]}})
        ingest.handle(conn, d, {"t": "evt", "seq": 7, "ts": t + 600, "tv": 1, "e": "session_start", "sid": 52, "max": 0.2})
        db.session.commit()
        s51 = Session.query.filter_by(sid=51).one()
        assert s51.stats == {"n": 600, "v": [253.3, 259.7, 255.6], "a": [0.0, 1.156, 0.546], "w": [0.0, 295.6, 135.2]}
        ids, pk = f"{s51.id},{Session.query.filter_by(sid=52).one().id}", d.id
    r = admin.get(f"/meters/{pk}/sessions/summary.csv?ids={ids}")
    lines = r.get_data(as_text=True).strip().splitlines()
    assert r.status_code == 200 and len(lines) == 3
    assert lines[0].startswith("session,started_utc") and "W avg" in lines[0]
    row = lines[1].split(",")
    assert row[0] == "51" and "0:10:00" in row and "0.131" in row and "3.28" in row and "Time limit" in row and "135.2" in row
    assert "Active" in lines[2]
    page = admin.get(f"/meters/{pk}").get_data(as_text=True)
    assert "Download selected summary" in page and "avg 135 W" in page


def test_events_summary_and_core_data_flag(app, admin):
    from app.models import Device, Incident
    from app.services import devconfig
    from .test_pairing import _code, _pair
    assert _pair(admin, _code(admin)).status_code == 200
    with app.app_context():
        d = Device.query.first()
        inc = Incident(device_fk=d.id, type="trip", started_at=now() - 120, ended_at=now() - 60, duration_s=60,
                       detail={"a": 12.5, "limit": 10})
        db.session.add(inc)
        db.session.commit()
        pk, iid = d.id, inc.id
        cfg, errors = devconfig.parse_form({"report_s": "60", "read_s": "60", "sess_mode": "none", "daily_at": "00:00",
                                             "kwh_max_0": "0", "amp_max_0": "0", "summary": "on"}, d)
        assert not errors and devconfig.to_device(cfg, 2)["cfg"]["summary"] is True
    lines = admin.get(f"/meters/{pk}/incidents/summary.csv?ids={iid}").get_data(as_text=True).strip().splitlines()
    assert lines[0].startswith("type,started_utc") and "Power trip" in lines[1] and "0:01:00" in lines[1]


def test_garbage_kwh_never_reaches_sessions_or_pages(app, device):
    """A glitching sensor read once put 5.7e30 kWh into a session: such values (and NaN / negative) count as 0, old rows are repaired."""
    from app.models import Session
    conn = FakeConn()
    ingest.handle(conn, device, {"t": "evt", "seq": 1, "ts": now() - 10, "tv": 1, "e": "session_start", "sid": 9, "max": 2})
    ingest.handle(conn, device, {"t": "state", "sess": {"sid": 9, "kwh": 5.675236172579944e30, "kwh_t": 1e31, "max": 2, "status": "active"},
                                 "relay": [{"i": 0, "on": True, "block": None}]})
    assert Session.query.filter_by(sid=9).one().kwh_used == 0.0
    assert device.last_state["sess"]["kwh"] == 0.0 and device.last_state["sess"]["kwh_t"] == 0.0
    ingest.handle(conn, device, {"t": "evt", "seq": 2, "ts": now() - 5, "tv": 1, "e": "session_end", "sid": 9, "reason": "stopped",
                                 "kwh": 5.675236172579944e30})
    assert Session.query.filter_by(sid=9).one().kwh_used == 0.0
    # a credible value still goes through
    ingest.handle(conn, device, {"t": "state", "sess": {"sid": 10, "kwh": 1.25, "max": 2, "status": "active"},
                                 "relay": [{"i": 0, "on": True, "block": None}]})
    assert Session.query.filter_by(sid=10).one().kwh_used == 1.25
    # rows that already hold garbage are repaired at start
    s = Session.query.filter_by(sid=10).one()
    s.kwh_used = 1.4e32
    db.session.commit()
    device.last_state = dict(device.last_state, sess={"sid": 10, "kwh": 1e30, "max": 2})   # garbage already on the pages
    db.session.commit()
    assert ingest.repair_bad_numbers() == 2 and Session.query.filter_by(sid=10).one().kwh_used == 0.0
    assert device.last_state["sess"]["kwh"] == 0.0
    assert ingest.repair_bad_numbers() == 0


def test_bad_telemetry_item_does_not_block_the_queue(app, device, monkeypatch):
    conn = FakeConn()
    ingest.on_connect(device, conn)
    real = ingest._store_temps
    def boom(dev, item, ts):
        if item.get("seq") == 2:
            raise RuntimeError("poison")
        return real(dev, item, ts)
    monkeypatch.setattr(ingest, "_store_temps", boom)
    t = now()
    items = [{"seq": s, "ts": t + s, "tv": 1, "ch": [{"i": 0, "v": 230, "a": 1, "w": 200, "pf": 0.9, "hz": 50, "e": 1.0 + s}]} for s in (1, 2, 3)]
    ingest.handle(conn, device, {"t": "tel", "items": items})
    acks = [m for m in conn.sent if m["t"] == "ack"]
    assert acks and acks[-1]["last_seq"] == 3
    assert Measurement.query.filter_by(device_fk=device.id).count() == 2


def test_broken_frames_are_read_as_far_as_possible():
    from app.routes.device_api import _repair_frame
    ok = '{"seq":5,"ts":1,"x":[1,2]}'
    cut = '{"t":"tel","items":[' + ok + ',{"seq":6,"ts":2,"x":[1,' 
    m = _repair_frame(cut, "T1")
    assert m["t"] == "tel" and [i["seq"] for i in m["items"]] == [5]
    m = _repair_frame('{"t":"tel","items":[{"seq":7,"v":nan,"w":-inf}]}', "T1")
    assert m["items"][0]["v"] is None and m["items"][0]["w"] is None
    assert _repair_frame("garbage", "T1") is None


def test_wifi_signal_from_hello_and_readings(app, device):
    """`wf` (dBm) in hello and in every batch of readings; a hello without it (mesh leaf, old firmware) clears it."""
    conn = FakeConn()
    rssi = lambda: ((device.last_state or {}).get("wifi") or {}).get("rssi")
    ingest.handle(conn, device, {"t": "hello", "up": 10, "cfg_ver": 1, "wf": -67})
    assert rssi() == -67
    ingest.handle(conn, device, {"t": "tel", "wf": -82, "items": [tel(1, now() - 50, 1.0)]})
    assert rssi() == -82
    ingest.handle(conn, device, {"t": "tel", "items": [tel(2, now() - 40, 1.1)]})    # no wf: kept
    assert rssi() == -82
    ingest.handle(conn, device, {"t": "tel", "wf": "bad", "items": [tel(3, now() - 30, 1.2)]})
    assert rssi() == -82
    ingest.handle(conn, device, {"t": "hello", "up": 20, "cfg_ver": 1})
    assert rssi() is None


def test_wifi_signal_history(app, device):
    """The signal is stored (at most one sample a minute) and comes back for the Historical data chart."""
    from app.models import WifiSample
    from app.services import history
    conn = FakeConn()
    ingest._wifi_stored.clear()
    t0 = now()
    ingest.handle(conn, device, {"t": "hello", "up": 10, "cfg_ver": 1, "wf": -60})
    ingest.handle(conn, device, {"t": "tel", "wf": -70, "items": [tel(1, t0 - 50, 1.0)]})   # same minute: not stored again
    assert WifiSample.query.filter_by(device_fk=device.id).count() == 1
    WifiSample.query.filter_by(device_fk=device.id).update({"ts": t0 - 120})               # that sample is a minute old
    db.session.commit()
    ingest._wifi_stored[device.id] = t0 - 120
    ingest.handle(conn, device, {"t": "tel", "wf": -80, "items": [tel(2, t0 - 40, 1.1)]})
    w = history.wifi(device.id, t0 - 3600, now() + 5)
    assert w["stats"]["n"] == 2 and w["stats"]["min"] == -80 and w["stats"]["max"] == -60 and w["stats"]["avg"] == -70.0
    assert len(w["t"]) == len(w["avg"]) == len(w["min"]) == len(w["max"]) >= 1
    assert history.wifi(device.id, t0 - 7200, t0 - 3600) is None
