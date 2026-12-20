"""AUX relay automation (both firmwares): schedule / event / override, config to the meter, time zone."""
from app.extensions import db
from app.models import Command, Device
from app.services import auxcfg, devconfig, ingest, settings

from .conftest import FakeConn
from .test_access import _meter
from .test_multichannel import CAPS, _pair_mc
from .test_pairing import _code


def _form(**kw):
    base = {"name": "Panel", "report_s": "60", "read_s": "60", "sess_mode": "none", "daily_at": "00:00", "price_per_kwh": "0.25"}
    base.update(kw)
    return base


def _mc_with_aux(app, admin):
    caps = dict(CAPS, aux=3, temp=2)
    r = admin.post("/api/v1/pair", json={"code": _code(admin), "device_id": "MCAUX777", "fw": "0.8.1", "proto": 1, "caps": caps})
    assert r.status_code == 200
    with app.app_context():
        return Device.query.filter_by(device_id="MCAUX777").one().id


def test_schedule_and_event_config(app, admin):
    pk = _mc_with_aux(app, admin)
    with app.app_context():
        settings.set_many({"timezone": "Asia/Kuala_Lumpur"})
    form = _form(**{
        "aux_name_0": "Desk Lamp", "aux_mode_0": "schedule",
        "aux_s0_use_0": "on", "aux_s0_on_0": "on", "aux_s0_start_0": "18:00", "aux_s0_end_0": "23:59",
        "aux_s0_days_0": [str(d) for d in range(7)],
        "aux_s1_use_0": "on", "aux_s1_on_0": "on", "aux_s1_start_0": "01:00", "aux_s1_end_0": "02:00", "aux_s1_days_0": ["5"],
        "aux_name_1": "Exhaust Fan", "aux_mode_1": "event", "aux_ev_src_1": "temp", "aux_ev_idx_1": "1",
        "aux_ev_cmp_1": "over", "aux_ev_value_1": "50", "aux_ev_on_1": "on",
        "aux_name_2": "Pump", "aux_mode_2": "manual"})
    r = admin.post(f"/meters/{pk}/configure", data=form)
    assert r.status_code in (200, 302)
    with app.app_context():
        d = db.session.get(Device, pk)
        doc = devconfig.to_device(d.cfg, 1)["cfg"]
        assert doc["tz_min"] == 480
        a0, a1, a2 = doc["aux"]
        assert a0["mode"] == "schedule" and a0["sched"] == [{"on": True, "start": 1080, "end": 1439, "days": 127},
                                                             {"on": True, "start": 60, "end": 120, "days": 32}]
        assert a0["override"] is False and a0["else"] == "off"
        assert a1["events"] == [{"src": "temp", "idx": 1, "cmp": "over", "value": 50.0}] and a1["ev_on"] is True
        assert a2["mode"] == "manual"
        assert auxcfg.describe(d.cfg["aux"][1], d) == "Event: ON while Temperature T2 ≥ 50.0 °C"
        assert "Every day 18:00-23:59" in auxcfg.describe(d.cfg["aux"][0], d)
    # override not enabled: the buttons are refused for the automated relays, fine for the manual one
    r = admin.post(f"/meters/{pk}/action", json={"action": "aux_on", "i": 1})
    assert r.status_code == 409 and r.get_json()["error"] == "automation"
    assert admin.post(f"/meters/{pk}/action", json={"action": "aux_on", "i": 2}).get_json()["ok"]
    # "Auto" (end the override) only exists for an automated relay with override enabled
    for i in (1, 2):
        r = admin.post(f"/meters/{pk}/action", json={"action": "aux_auto", "i": i})
        assert r.status_code == 409 and r.get_json()["error"] == "automation"
    page = admin.get(f"/meters/{pk}/configure").get_data(as_text=True)
    assert "Exhaust Fan" in page and 'name="aux_s0_start_0" value="18:00"' in page


def test_schedule_errors(app, admin):
    pk = _mc_with_aux(app, admin)
    r = admin.post(f"/meters/{pk}/configure", data=_form(**{"aux_mode_0": "schedule", "aux_s0_use_0": "on",
                                                              "aux_s0_start_0": "18:00", "aux_s0_end_0": "23:00"}))
    html = r.get_data(as_text=True)
    assert "AUX1 schedule 1: pick at least one day" in html


def test_pzem_meter_gets_aux_relays(app, admin):
    r = admin.post("/api/v1/pair", json={"code": _code(admin), "device_id": "PZAUX001", "fw": "0.6.7", "proto": 1,
                                         "caps": {"kind": "ac", "channels": 1, "relays": 1, "aux": 3}})
    assert r.status_code == 200
    with app.app_context():
        d = Device.query.filter_by(device_id="PZAUX001").one()
        assert len(d.cfg["aux"]) == 3 and d.cfg["aux"][0]["mode"] == "manual"
        assert len(devconfig.to_device(d.cfg, 1)["cfg"]["aux"]) == 3
        ingest._apply_state(d, {"relay": [{"i": 0, "on": False}], "aux": [{"i": 0, "relay": 2, "on": True, "mode": "manual"}]})
        db.session.commit()
        pk = d.id
    m = admin.get(f"/meters/{pk}/live").get_json()
    assert m["aux"][0]["on"] and m["aux"][0]["relay"] == 2
    assert admin.post(f"/meters/{pk}/action", json={"action": "aux_off", "i": 0}).get_json()["ok"]
    with app.app_context():
        assert Command.query.filter_by(device_fk=pk, c="aux").count() == 1
    assert 'id="auxBox"' in admin.get(f"/meters/{pk}").get_data(as_text=True)


def test_timezone_change_repushes_schedules(app, admin):
    pk = _mc_with_aux(app, admin)
    admin.post(f"/meters/{pk}/configure", data=_form(**{"aux_mode_0": "schedule", "aux_s0_use_0": "on",
                                                          "aux_s0_start_0": "18:00", "aux_s0_end_0": "23:00",
                                                          "aux_s0_days_0": ["0"]}))
    with app.app_context():
        before = db.session.get(Device, pk).cfg_ver_wanted
    admin.post("/settings/server", data={"timezone": "Asia/Tokyo", "raw_retention_days": "90"})
    with app.app_context():
        assert db.session.get(Device, pk).cfg_ver_wanted == before + 1
        assert devconfig.to_device(db.session.get(Device, pk).cfg, 1)["cfg"]["tz_min"] == 540


def test_aux_dates_any_channel_and_flags(app, admin):
    """14 schedules, by date, 'any channel', tamper / Wi-Fi events; event
    sources follow the sensors the meter has."""
    pk = _mc_with_aux(app, admin)
    with app.app_context():
        d = db.session.get(Device, pk)
        assert "tamper" not in auxcfg.sources(d)  # no tamper input on this meter
        d.caps = dict(d.caps, tamper=True, temp=0)
        d.last_reading = {}
        db.session.commit()
        src = auxcfg.sources(d)
        assert "temp" not in src and "hum" not in src and {"tamper", "trip", "volt", "wifi", "server"} <= set(src)
    form = {"aux_mode_0": "schedule", "aux_mode_1": "event", "aux_ev_src_1": "watt", "aux_ev_idx_1": "254",
            "aux_ev_cmp_1": "over", "aux_ev_value_1": "100", "aux_ev_on_1": "on",
            "aux_mode_2": "event", "aux_ev_src_2": "server", "aux_ev_active_2": "active", "aux_ev_on_2": "off"}
    for k in range(13):
        form.update({f"aux_s{k}_use_0": "on", f"aux_s{k}_start_0": "08:00", f"aux_s{k}_end_0": "09:00",
                     f"aux_s{k}_days_0": [str(k % 7)]})
    form.update({"aux_s13_use_0": "on", "aux_s13_kind_0": "date", "aux_s13_date_0": "2026-12-25",
                 "aux_s13_yearly_0": "on", "aux_s13_start_0": "20:00", "aux_s13_end_0": "02:00"})
    r = admin.post(f"/meters/{pk}/configure", data=_form(**form))
    assert r.status_code in (200, 302) and "alert-danger" not in r.get_data(as_text=True)
    with app.app_context():
        d = db.session.get(Device, pk)
        a0, a1, a2 = devconfig.to_device(d.cfg, 1)["cfg"]["aux"]
        assert len(a0["sched"]) == 14 and a0["sched"][13] == {"on": True, "start": 1200, "end": 120, "date": [0, 12, 25]}
        assert a1["events"] == [{"src": "watt", "idx": 254, "cmp": "over", "value": 100.0}] and a1["ev_on"] is True
        assert a2["events"] == [{"src": "server", "idx": 0, "active": True}] and a2["ev_on"] is False
        assert "12-25 every year" in auxcfg.describe(d.cfg["aux"][0], d)
        assert "any channel" in auxcfg.describe(d.cfg["aux"][1], d)
        assert auxcfg.describe(d.cfg["aux"][2], d) == "Event: OFF while No server / internet"
    page = admin.get(f"/meters/{pk}/configure").get_data(as_text=True)
    assert 'name="aux_s13_date_0" value="2026-12-25"' in page and "Any channel" in page
    # temperature is not offered (no sensor), and choosing it anyway is refused
    assert '<option value="temp"' not in page
    r = admin.post(f"/meters/{pk}/configure", data=_form(**{"aux_mode_0": "event", "aux_ev_src_0": "temp",
                                                              "aux_ev_value_0": "30"}))
    assert r.status_code == 200 and "choose what the relay reacts to" in r.get_data(as_text=True)


def test_ups_input_and_battery_event(app, admin):
    """UPS signal input (firmware UPS_ENABLE): notification + historical event; UPS / battery % as AUX events
    only when the firmware has them."""
    from app.models import Incident, Notification
    from app.services import cfggen
    pk = _mc_with_aux(app, admin)
    with app.app_context():
        d = db.session.get(Device, pk)
        assert "ups" not in auxcfg.sources(d) and "bat" not in auxcfg.sources(d)
        d.caps = dict(d.caps, ups=True, battery=True)
        db.session.commit()
        assert {"ups", "bat"} <= set(auxcfg.sources(d))
        conn = FakeConn()
        ingest.handle(conn, d, {"t": "evt", "seq": 1, "ts": 1700000000, "e": "ups_on"})
        db.session.commit()
        inc = Incident.query.filter_by(device_fk=pk, type="ups").one()
        assert inc.ended_at is None
        assert any("UPS" in n.message for n in Notification.query.all())
        ingest.handle(conn, d, {"t": "evt", "seq": 2, "ts": 1700000600, "e": "ups_off"})
        db.session.commit()
        assert Incident.query.filter_by(device_fk=pk, type="ups").one().ended_at == 1700000600
    r = admin.post(f"/meters/{pk}/configure", data=_form(**{
        "aux_mode_0": "event", "aux_ev_src_0": "ups", "aux_ev_active_0": "active", "aux_ev_on_0": "on",
        "aux_mode_1": "event", "aux_ev_src_1": "bat", "aux_ev_cmp_1": "under", "aux_ev_value_1": "20", "aux_ev_on_1": "off"}))
    assert "alert-danger" not in r.get_data(as_text=True)
    with app.app_context():
        d = db.session.get(Device, pk)
        a0, a1, _ = devconfig.to_device(d.cfg, 1)["cfg"]["aux"]
        assert a0["events"] == [{"src": "ups", "idx": 0, "active": True}] and a0["ev_on"] is True
        assert a1["events"] == [{"src": "bat", "idx": 0, "cmp": "under", "value": 20.0}] and a1["ev_on"] is False
        assert auxcfg.describe(d.cfg["aux"][1], d) == "Event: OFF while Battery % ≤ 20.0 %"
    text, errors, _ = cfggen.generate({"meter": "pzem_ac", "pin_sda": 8, "pin_scl": 9, "pin_led": 48, "pin_pzem_rx": 5,
                                       "pin_pzem_tx": 6, "ups": True, "pin_ups": 2, "ups_level": "HIGH"})
    assert not errors and "#define UPS_ENABLE 1" in text and "#define UPS_ACTIVE_LEVEL HIGH" in text


def test_event_or_conditions(app, admin):
    """Up to 3 conditions per AUX relay, OR-ed, one ON / OFF action; the old single "event" is converted."""
    from app.services import auxcfg
    with app.app_context():
        pk = _meter("Dryer A", "AAAA1111")
        db.session.get(Device, pk).caps = {"channels": 1, "aux": 2, "tamper": True, "temp": 1}
        db.session.commit()
    form = _form(**{"aux_mode_0": "event", "aux_ev_on_0": "on",
                    "aux_ev_src_0": "wifi", "aux_ev_active_0": "active",
                    "aux_ev_use_0_1": "on", "aux_ev_src_0_1": "tamper", "aux_ev_active_0_1": "active",
                    "aux_ev_use_0_2": "on", "aux_ev_src_0_2": "session", "aux_ev_running_0_2": "ended",
                    "aux_ev_src_0_3": "temp"})   # a 4th set of fields is ignored
    assert admin.post(f"/meters/{pk}/configure", data=form).status_code in (200, 302)
    with app.app_context():
        d = db.session.get(Device, pk)
        a0 = d.cfg["aux"][0]
        assert a0["events"] == [{"src": "wifi", "idx": 0, "active": True}, {"src": "tamper", "idx": 0, "active": True},
                                {"src": "session", "idx": 0, "running": False}]
        doc = auxcfg.to_device(d.cfg["aux"])[0]
        assert doc["events"] == a0["events"] and doc["ev_on"] is True and "event" not in doc
        assert auxcfg.describe(a0, d) == "Event: ON while No Wi-Fi OR Tamper OR the session is ended"
    # the second box unticked: it is removed
    form = _form(**{"aux_mode_0": "event", "aux_ev_src_0": "wifi", "aux_ev_active_0": "active", "aux_ev_on_0": "off",
                    "aux_ev_src_0_1": "tamper"})
    admin.post(f"/meters/{pk}/configure", data=form)
    with app.app_context():
        a0 = db.session.get(Device, pk).cfg["aux"][0]
        assert len(a0["events"]) == 1 and a0["ev_on"] is False
    # an event relay needs a condition
    r = admin.post(f"/meters/{pk}/configure", data=_form(**{"aux_mode_0": "event", "aux_ev_src_0": ""}))
    assert b"choose what the relay reacts to" in r.data


def test_save_returns_to_configuration(app, admin):
    with app.app_context():
        pk = _meter("Dryer A", "AAAA1111")
    admin.post(f"/meters/{pk}/configure", data=_form())          # a change: the page waits for the meter, then goes back to itself
    with app.app_context():
        d = db.session.get(Device, pk)
        d.cfg_ver_applied = d.cfg_ver_wanted                    # the meter confirmed it
        db.session.commit()
    r = admin.post(f"/meters/{pk}/configure", data=_form())      # nothing changed
    assert r.status_code == 302 and r.headers["Location"].endswith(f"/meters/{pk}/configure")


def test_aux_hide(app, admin):
    from app.routes.main import _aux_summary
    pk = _mc_with_aux(app, admin)
    form = _form(**{"aux_name_0": "Lamp", "aux_hide_0": "on", "aux_name_1": "Fan"})
    assert admin.post(f"/meters/{pk}/configure", data=form).status_code in (200, 302)
    with app.app_context():
        d = db.session.get(Device, pk)
        assert d.cfg["aux"][0]["hide"] is True and d.cfg["aux"][1]["hide"] is False
        st = {"aux": [{"i": 0, "relay": 13, "on": False, "mode": "manual"}, {"i": 1, "relay": 14, "on": False, "mode": "manual"}]}
        assert [x["name"] for x in _aux_summary(d, st)] == ["AUX2 Fan"]            # AUX1 is hidden on the Info page
        assert "hide" not in auxcfg.to_device(d.cfg["aux"])[0]                    # server only: not sent to the meter
    html = admin.get(f"/meters/{pk}/configure").get_data(as_text=True)
    assert 'name="aux_hide_0"' in html and "aux_link" not in html                  # an AUX relay is independent of channels and sessions


def test_channel_relay_schedule(app, admin):
    """Relay schedule of a measured channel: part of the config (ch[].rsched); the session and limits stay in charge (meter side)."""
    pk = _mc_with_aux(app, admin)
    form = _form(**{"mode": "independent", "chr_mode_0": "schedule", "chr_else_0": "off", "chr_s0_use_0": "on", "chr_s0_on_0": "on",
                    "chr_s0_start_0": "08:00", "chr_s0_end_0": "20:00", "chr_s0_days_0": ["0", "1", "2", "3", "4"], "chr_mode_1": "manual"})
    assert admin.post(f"/meters/{pk}/configure", data=form).status_code in (200, 302)
    with app.app_context():
        d = db.session.get(Device, pk)
        assert d.cfg["ch"][0]["rsched"]["mode"] == "schedule" and d.cfg["ch"][1]["rsched"]["mode"] == "manual"
        chs = devconfig.to_device(d.cfg, 1)["cfg"]["ch"]
        r = chs[0]["rsched"]
        assert r["else"] == "off" and r["sched"][0] == {"on": True, "start": 480, "end": 1200, "days": 31}
        assert "rsched" not in chs[1]                                               # manual: nothing sent
        assert auxcfg.describe_channel_sched(d.cfg["ch"][0]["rsched"]).startswith("Relay schedule: ON")
        assert auxcfg.describe_channel_sched(d.cfg["ch"][1]["rsched"]) == ""
    # a schedule needs a window
    bad = _form(**{"mode": "independent", "chr_mode_0": "schedule"})
    r = admin.post(f"/meters/{pk}/configure", data=bad)
    assert b"add at least one schedule" in r.data
    html = admin.get(f"/meters/{pk}/configure").get_data(as_text=True)
    assert 'name="chr_mode_0"' in html and "session and limits stay in charge" in html


def _pzem_with_relays(app, admin):
    """Single-channel meter with 4 relays: relay 1 switches the measured line, relays 2..4 are AUX1..AUX3."""
    r = admin.post("/api/v1/pair", json={"code": _code(admin), "device_id": "PZMIR001", "fw": "1.2.3", "proto": 1,
                                         "caps": {"kind": "ac", "channels": 1, "relays": 1, "aux": 3, "relay_n": 4, "ch_relay": 1}})
    assert r.status_code == 200
    with app.app_context():
        return Device.query.filter_by(device_id="PZMIR001").one().id


def test_aux_mirrors_another_relay(app, admin):
    pk = _pzem_with_relays(app, admin)
    with app.app_context():
        rel = auxcfg.relays(db.session.get(Device, pk))
        assert [(r["n"], r["aux"], r["owner"]) for r in rel] == [(1, None, "the measured line"), (2, 0, "AUX1"), (3, 1, "AUX2"), (4, 2, "AUX3")]
        assert "relay" in auxcfg.sources(db.session.get(Device, pk))
    # AUX2 is OFF while the measured line's relay (1) is ON; AUX3 is ON while AUX1 (relay 2) is ON
    form = _form(**{"aux_mode_1": "event", "aux_ev_src_1": "relay", "aux_ev_idx_1": "1", "aux_ev_ron_1": "on", "aux_ev_on_1": "off",
                    "aux_mode_2": "event", "aux_ev_src_2": "relay", "aux_ev_idx_2": "2", "aux_ev_ron_2": "on", "aux_ev_on_2": "on"})
    assert admin.post(f"/meters/{pk}/configure", data=form).status_code in (200, 302)
    with app.app_context():
        d = db.session.get(Device, pk)
        a1, a2 = devconfig.to_device(d.cfg, 1)["cfg"]["aux"][1:3]
        assert a1["events"] == [{"src": "relay", "idx": 1, "active": True}] and a1["ev_on"] is False
        assert a2["events"] == [{"src": "relay", "idx": 2, "active": True}] and a2["ev_on"] is True
        assert auxcfg.describe(d.cfg["aux"][1], d) == "Event: OFF while Relay 1 (the measured line) is ON"
        assert auxcfg.describe(d.cfg["aux"][2], d) == "Event: ON while Relay 2 (AUX1) is ON"
    page = admin.get(f"/meters/{pk}/configure").get_data(as_text=True)
    assert "Another relay (mirror)" in page and 'name="aux_ev_ron_1"' in page


def test_aux_mirror_refuses_itself_and_loops(app, admin):
    pk = _pzem_with_relays(app, admin)
    # AUX2 is relay 3: it cannot follow itself
    r = admin.post(f"/meters/{pk}/configure", data=_form(**{"aux_mode_1": "event", "aux_ev_src_1": "relay", "aux_ev_idx_1": "3"}))
    assert "AUX2 condition 1: a relay cannot follow itself" in r.get_data(as_text=True)
    # AUX1 follows AUX2 (relay 3) and AUX2 follows AUX1 (relay 2): a circle
    r = admin.post(f"/meters/{pk}/configure", data=_form(**{
        "aux_mode_0": "event", "aux_ev_src_0": "relay", "aux_ev_idx_0": "3", "aux_ev_on_0": "on",
        "aux_mode_1": "event", "aux_ev_src_1": "relay", "aux_ev_idx_1": "2", "aux_ev_on_1": "off"}))
    assert "follow each other in a circle" in r.get_data(as_text=True)
    # a longer circle through a third relay, and a relay that does not exist
    r = admin.post(f"/meters/{pk}/configure", data=_form(**{
        "aux_mode_0": "event", "aux_ev_src_0": "relay", "aux_ev_idx_0": "3",
        "aux_mode_1": "event", "aux_ev_src_1": "relay", "aux_ev_idx_1": "4",
        "aux_mode_2": "event", "aux_ev_src_2": "relay", "aux_ev_idx_2": "2"}))
    assert "follow each other in a circle" in r.get_data(as_text=True)
    r = admin.post(f"/meters/{pk}/configure", data=_form(**{"aux_mode_0": "event", "aux_ev_src_0": "relay", "aux_ev_idx_0": "9"}))
    assert "AUX1 condition 1: choose the relay to follow" in r.get_data(as_text=True)
    # a chain without a circle is fine
    r = admin.post(f"/meters/{pk}/configure", data=_form(**{
        "aux_mode_0": "event", "aux_ev_src_0": "relay", "aux_ev_idx_0": "3",
        "aux_mode_1": "event", "aux_ev_src_1": "relay", "aux_ev_idx_1": "1"}))
    assert r.status_code in (200, 302) and "follow each other" not in r.get_data(as_text=True)
    with app.app_context():
        assert db.session.get(Device, pk).cfg["aux"][0]["events"] == [{"src": "relay", "idx": 3, "active": True}]


def test_aux_auto_button_ends_override(app, admin):
    pk = _mc_with_aux(app, admin)
    form = _form(**{"aux_name_1": "Fan", "aux_mode_1": "event", "aux_ev_src_1": "temp", "aux_ev_idx_1": "1",
                    "aux_ev_cmp_1": "over", "aux_ev_value_1": "30", "aux_ev_on_1": "on", "aux_override_1": "on"})
    assert admin.post(f"/meters/{pk}/configure", data=form).status_code in (200, 302)
    r = admin.post(f"/meters/{pk}/action", json={"action": "aux_auto", "i": 1})
    assert r.get_json()["ok"], r.get_json()
    with app.app_context():
        from app.models import Command
        cmd = Command.query.filter_by(device_fk=pk, c="aux").order_by(Command.id.desc()).first()
        assert cmd.params == {"i": 1, "auto": True}


def test_event_description_shows_the_latest_value():
    """The Info page line of an event relay carries the live value: 'Temperature T1 27.3 °C ≥ 28.0 °C'."""
    from app.services import auxcfg

    class D:
        is_mc = False
        mc_mode = "shared"
        caps = {}
        hw_current = {}
        last_reading = {"t": [27.34], "ch": [{"i": 0, "a": 1.234, "w": 283.0}]}
        last_state = {}

    a = {"mode": "event", "ev_on": True, "events": [{"src": "temp", "idx": 0, "cmp": "over", "value": 28},
                                                    {"src": "watt", "idx": 0, "cmp": "under", "value": 100}]}
    assert auxcfg.describe(a, D(), live=True) == "Event: ON while Temperature T1 27.3 °C ≥ 28.0 °C OR Power (W) the line 283 W ≤ 100 W"
    assert "27.3" not in auxcfg.describe(a, D())                      # the configuration page text has no live value
    D.last_reading = {}
    assert "– (no value) ≥ 28.0 °C" in auxcfg.describe(a, D(), live=True)
    assert auxcfg.hysteresis_notes(a) == ["Built-in hysteresis 1 °C gap for Temperature", "Built-in hysteresis 10 W gap for Power"]
    assert auxcfg.hysteresis_notes({"mode": "event", "events": [{"src": "tamper"}]}) == []      # a flag has no gap
    assert auxcfg.hysteresis_notes({"mode": "manual", "events": [{"src": "temp"}]}) == []
