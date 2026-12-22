"""Multi-channel AC meter (rbAmp firmware): config, sessions per mode, per-channel commands and display."""
import pytest

from app.extensions import db
from app.models import Command, Device, Incident, Measurement, Notification, NotificationRule, Session, User, now
from app.services import devconfig, ingest

from .conftest import FakeConn
from .test_pairing import _code

CAPS = {"kind": "ac", "mc": True, "sensor": "rbamp", "variant": "UI2", "channels": 2, "relays": 2,
        "voltage": True, "drdy": True, "amp_rating": 34.8, "ratings": [30, 30]}


def _pair_mc(client, code, device_id="MCM00001"):
    return client.post("/api/v1/pair", json={"code": code, "device_id": device_id, "fw": "0.7.0", "proto": 1, "caps": CAPS})


@pytest.fixture()
def mc(app, admin):
    r = _pair_mc(admin, _code(admin))
    assert r.status_code == 200
    cfg = r.get_json()["config"]["cfg"]
    assert cfg["mode"] == "shared" and len(cfg["ch"]) == 2  # Shared is the default
    with app.app_context():
        yield Device.query.filter_by(device_id="MCM00001").one().id


def _form(**kw):
    base = {"name": "Panel", "report_s": "60", "read_s": "60", "sess_mode": "none", "daily_at": "00:00"}
    base.update(kw)
    return base


def test_config_form_independent(app, admin, mc):
    r = admin.post(f"/meters/{mc}/configure", data=_form(
        mode="independent", drdy="on", read_s="1", name_0="Kitchen", name_1="Tenant B", amp_max_0="16", amp_max_1="20",
        kwh_max_0="8", kwh_action_0="end", kwh_max_1="12", sess_mode_1="daily", daily_at_1="06:00", auto_1="on"))
    assert r.status_code in (200, 302)
    with app.app_context():
        d = db.session.get(Device, mc)
        assert d.mc_mode == "independent" and d.channel_name(1) == "CH2 Tenant B"
        doc = devconfig.to_device(d.cfg, 1)["cfg"]
    assert doc["mode"] == "independent" and doc["drdy"] is True and doc["read_s"] == 1
    assert doc["ch"][0]["kwh_max"] == 8 and doc["ch"][0]["kwh_action"] == "end" and doc["ch"][0]["amp_max"] == 16
    assert doc["ch"][1]["sess"]["mode"] == "daily" and doc["ch"][1]["sess"]["auto"] is True
    assert admin.get(f"/meters/{mc}/configure").status_code == 200


def test_read_interval_limits(app, admin, mc):
    with app.app_context():
        d = db.session.get(Device, mc)
        _, errors = devconfig.parse_form(_form(read_s="1"), d)
        assert not errors  # Normal mode: 1 s for every meter
        _, errors = devconfig.parse_form(_form(read_s="0.5"), d)
        assert errors
        cfg, errors = devconfig.parse_form(_form(drdy="on", report_s_drdy="15"), d)
        assert not errors  # DRDY mode: no read interval, send 1-90 s
        doc = devconfig.to_device(cfg, 1)["cfg"]
        assert doc["drdy"] is True and doc["report_s"] == 15
        _, errors = devconfig.parse_form(_form(drdy="on", report_s_drdy="91"), d)
        assert any("Send every" in e for e in errors)
        cfg, errors = devconfig.parse_form(_form(drdy="off", read_s="5", report_s="60"), d)  # Normal mode again
        assert not errors and cfg["drdy"] is False and cfg["report_s"] == 60


def test_drdy_frames_and_wide_csv(app, admin, mc):
    from app.models import Measurement
    with app.app_context():
        d = db.session.get(Device, mc)
        t = now() - 30
        frames = [[k * 100, 230.0 + k, 1.0, 230.0, 0.99, 2.0, 460.0 + k, 0.98] for k in range(12)]  # 12 windows, 1.2 s
        ingest.handle(FakeConn(), d, {"t": "tel", "items": [{"seq": 50, "ts": t, "tv": 1, "hz": 50, "e": [1.5, 3.25],
                                                              "fr": frames, "s": {"sid": 0, "kwh": 0}}]})
        rows = Measurement.query.filter_by(device_fk=d.id).order_by(Measurement.ts, Measurement.ms, Measurement.ch).all()
        assert len(rows) == 24  # 12 windows x 2 channels
        assert (rows[-1].ts, rows[-1].ms) == (t + 1, 100) and rows[-1].w == 471.0 and rows[-1].e == 3.25
        assert d.last_reading["ch"][1]["w"] == 471.0  # latest data = the last window
        d.cfg = dict(d.cfg, ch=[dict(d.cfg["ch"][0], name="Kitchen"), d.cfg["ch"][1]])
        db.session.commit()
    csv = admin.get(f"/meters/{mc}/export.csv?range=1d").get_data(as_text=True).splitlines()
    header = csv[0].split(",")
    assert "CH1 Kitchen A" in header and "CH2 W" in header and "channel" not in header
    assert len(csv) == 1 + 12  # one row per window, both channels side by side
    assert ",1.000,230.0,0.99," in csv[1]  # same decimals as on screen (A 3, W 1, PF 2)


def test_negative_power_positive_only(app, admin, mc):
    """Default "Positive watt only": negative W is stored as 0; switched off, it is kept."""
    from app.models import Measurement
    with app.app_context():
        d = db.session.get(Device, mc)
        assert d.positive_only
        ingest.handle(FakeConn(), d, {"t": "tel", "items": [{"seq": 70, "ts": now() - 5, "tv": 1,
                                      "ch": [{"i": 0, "v": 230, "a": 0.5, "w": -110.5, "pf": -0.96}]}]})
        m = Measurement.query.filter_by(device_fk=d.id, seq=70).one()
        assert m.w == 0.0 and m.pf == -0.96 and d.last_reading["ch"][0]["w"] == 0.0
        d.positive_only = False
        ingest.handle(FakeConn(), d, {"t": "tel", "items": [{"seq": 71, "ts": now() - 4, "tv": 1,
                                      "ch": [{"i": 0, "v": 230, "a": 0.5, "w": -110.5, "pf": -0.96}]}]})
        assert Measurement.query.filter_by(device_fk=d.id, seq=71).one().w == -110.5


def test_direction_modes(app, admin, mc):
    """Direction: positive watt only / negative as positive / no change; the setting is kept per meter and mirrors positive_only."""
    from app.models import Measurement
    from app.services import direction
    with app.app_context():
        d = db.session.get(Device, mc)
        assert direction.get(d) == "positive"
        for n, (mode, w, a) in enumerate((("abs", 110.5, 2.3), ("none", -110.5, -2.3), ("positive", 0.0, 0.0), ("bidir", -110.5, -2.3))):
            direction.save(d, "none" if mode == "bidir" else mode)   # bidir is not selectable
            ingest.handle(FakeConn(), d, {"t": "tel", "items": [{"seq": 90 + n, "ts": now() - 20 + n, "tv": 1,
                                          "ch": [{"i": 0, "v": 230, "a": -2.3, "w": -110.5, "pf": -0.96}]}]})
            m = Measurement.query.filter_by(device_fk=d.id, seq=90 + n).one()
            if mode != "bidir":
                assert (m.w, m.a) == (w, a), mode
            assert d.positive_only == (mode == "positive")
        assert direction.save(d, "bogus") == "positive" and direction.get(d) == "positive"


def test_independent_sessions_quota_and_display(app, admin, mc):
    from app.routes.main import meter_summary
    with app.app_context():
        d = db.session.get(Device, mc)
        d.cfg = dict(d.cfg, mode="independent")
        u = User.query.filter_by(username="admin").one()
        db.session.add(NotificationRule(device_fk=d.id, user_fk=u.id, type="kwh_exceeded", enabled=True))
        db.session.commit()
        conn, t = FakeConn(), now() - 100
        ingest.handle(conn, d, {"t": "evt", "seq": 1, "ts": t, "tv": 1, "e": "session_start", "sid": 3, "ch": 0, "max": 8})
        ingest.handle(conn, d, {"t": "evt", "seq": 2, "ts": t, "tv": 1, "e": "session_start", "sid": 4, "ch": 1, "max": 12})
        ingest.handle(conn, d, {"t": "state", "mode": "independent", "tripped": False, "tamper": False, "ac": True,
                                "relay": [{"i": 0, "on": True, "want": True, "block": None, "tripped": False},
                                          {"i": 1, "on": False, "want": True, "block": "quota", "tripped": False}],
                                "sessions": [{"ch": 0, "sid": 3, "kwh": 1.5, "max": 8, "status": "active", "ended": False},
                                             {"ch": 1, "sid": 4, "kwh": 12.01, "max": 12, "status": "quota", "ended": True}]})
        ingest.handle(conn, d, {"t": "evt", "seq": 3, "ts": t + 50, "tv": 1, "e": "quota", "ch": 1, "kwh": 12.01,
                                "action": "end", "end": True})
        ingest.handle(conn, d, {"t": "tel", "items": [{"seq": 4, "ts": t + 60, "tv": 1,
                               "ch": [{"i": 0, "v": 231, "a": 2.1, "w": 480, "pf": 0.99, "hz": 50, "e": 3.2},
                                      {"i": 1, "v": 231, "a": 0, "w": 0, "pf": 0, "hz": 50, "e": 15.0}],
                               "ss": [{"ch": 0, "sid": 3, "kwh": 1.75}, {"ch": 1, "sid": 4, "kwh": 12.01}]}]})
        s3 = Session.query.filter_by(sid=3).one()
        s4 = Session.query.filter_by(sid=4).one()
        assert (s3.ch, s4.ch) == (0, 1) and s4.ended_at == t + 50 and s4.end_reason == "quota"
        assert s3.kwh_used == 1.75
        n = Notification.query.filter_by(type="kwh_exceeded").one()
        assert "CH2" in n.message
        with app.test_request_context():
            m = meter_summary(d, show_price=False)
        assert m["mc"] and m["mode"] == "independent" and len(m["channels"]) == 2
        c0, c1 = m["channels"]
        assert c0["relay_on"] and c0["w"] == 480 and c0["status"] == "active" and c0["kwh"] == 1.75
        assert c1["status"] == "quota" and not c1["relay_on"]
        assert m["kwh"] == 13.76 and m["kwh_max"] == 20


def test_channel_commands(app, admin, mc):
    with app.app_context():
        d = db.session.get(Device, mc)
        d.last_state = {"mode": "shared", "relay": [{"i": 0, "tripped": False}, {"i": 1, "tripped": True}],
                        "sess": {"sid": 1, "status": "active"}}
        db.session.commit()
    ok = admin.post(f"/meters/{mc}/action", json={"action": "relay_on", "ch": 0}).get_json()
    assert ok["ok"]
    blocked = admin.post(f"/meters/{mc}/action", json={"action": "relay_on", "ch": 1}).get_json()
    assert not blocked["ok"] and blocked["error"] == "tripped"
    assert admin.post(f"/meters/{mc}/action", json={"action": "end"}).get_json()["ok"]
    assert admin.post(f"/meters/{mc}/action", json={"action": "renew", "ch": 1}).get_json()["ok"]
    with app.app_context():
        cmds = [(c.c, c.params) for c in Command.query.order_by(Command.id)]
    assert ("relay", {"on": True, "ch": 0}) in cmds and ("end", {}) in cmds and ("renew", {"ch": 1}) in cmds


def test_trip_incidents_per_channel(app, admin, mc):
    with app.app_context():
        d = db.session.get(Device, mc)
        conn, t = FakeConn(), now() - 60
        ingest.handle(conn, d, {"t": "evt", "seq": 1, "ts": t, "tv": 1, "e": "overcurrent", "ch": 1, "val": 21.0, "limit": 20})
        ingest.handle(conn, d, {"t": "evt", "seq": 2, "ts": t + 10, "tv": 1, "e": "overcurrent", "ch": 0, "val": 17.0, "limit": 16})
        ingest.handle(conn, d, {"t": "evt", "seq": 3, "ts": t + 30, "tv": 1, "e": "trip_reset", "ch": 1, "src": "server"})
        assert Incident.query.filter_by(type="trip", ch=1).one().duration_s == 30
        assert Incident.query.filter_by(type="trip", ch=0, ended_at=None).count() == 1


def test_pages_render_and_bulk_skips_mc(app, admin, mc):
    html = admin.get("/").get_data(as_text=True)
    assert 'data-field="mc-mini"' in html
    html = admin.get(f"/meters/{mc}").get_data(as_text=True)
    assert 'id="mcChannels"' in html and "Renew Now" in html and "End session" in html
    r = admin.get(f"/meters/bulk/configure?ids={mc}", follow_redirects=True).get_data(as_text=True)
    assert "Skipped multi-channel" in r


def test_telegram_lists_channels(app, admin, mc):
    from app.services import telegram_bot as bot
    with app.app_context(), app.test_request_context():
        d = db.session.get(Device, mc)
        d.cfg = dict(d.cfg, ch=[dict(d.cfg["ch"][0], name="Kitchen"), d.cfg["ch"][1]])
        d.last_reading = {"ts": now(), "ch": [{"i": 0, "v": 230, "a": 1.0, "w": 230}, {"i": 1, "v": 230, "a": 0.5, "w": 115}]}
        d.last_state = {"relay": [{"i": 0, "on": True}, {"i": 1, "on": False}], "sess": {"sid": 1, "kwh": 0.3}}
        txt = bot.reading_text(d, User.query.filter_by(username="admin").one())
    assert "CH1 Kitchen: 230.0 W" in txt and "CH2: 115.0 W" in txt and "OFF" in txt


def test_subsecond_readings_keep_ms(app, admin, mc):
    from app.models import Measurement
    from app.services import history
    with app.app_context():
        d = db.session.get(Device, mc)
        t = now() - 30
        items = [{"seq": 10 + k, "ts": t, "ms": k * 200, "tv": 1, "ch": [{"i": 0, "v": 230, "a": 1, "w": 230 + k}]}
                 for k in range(5)]
        ingest.handle(FakeConn(), d, {"t": "tel", "items": items})
        rows = Measurement.query.filter_by(device_fk=d.id).order_by(Measurement.seq).all()
        assert [r.ms for r in rows] == [0, 200, 400, 600, 800]
        _, header, out = history.csv_rows(d.id, 0, t - 5, t + 5)
        assert header[-1] == "ms" and [r[1][-1] for r in out] == [0, 200, 400, 600, 800]


def test_aux_relays(app, admin):
    from app.routes.main import meter_summary
    caps = dict(CAPS, aux=2)  # 2 channels on a 4-relay board: relays 3 and 4 are AUX relays
    assert _pair_mc(admin, _code(admin), "MCAUX001").status_code == 200
    with app.app_context():
        d = Device.query.filter_by(device_id="MCAUX001").one()
        d.caps = caps
        assert devconfig.fit_channels(d) and len(d.cfg["aux"]) == 2
        db.session.commit()
        pk = d.id
    r = admin.post(f"/meters/{pk}/configure", data=_form(aux_name_0="Pump", aux_name_1="Fan"))
    assert r.status_code in (200, 302)
    assert admin.post(f"/meters/{pk}/action", json={"action": "aux_on", "i": 1}).get_json()["ok"]
    assert admin.post(f"/meters/{pk}/action", json={"action": "aux_on", "i": 2}).status_code == 400  # no AUX3
    with app.app_context():
        d = db.session.get(Device, pk)
        assert [(a["i"], a["name"], a["mode"]) for a in devconfig.to_device(d.cfg, 1)["cfg"]["aux"]] == [(0, "Pump", "manual"), (1, "Fan", "manual")]
        assert ("aux", {"i": 1, "on": True}) in [(c.c, c.params) for c in Command.query.filter_by(device_fk=pk)]
        ingest.handle(FakeConn(), d, {"t": "state", "mode": "shared", "relay": [{"i": 0, "on": False, "tripped": False}],
                                      "sess": {"sid": 0, "status": "active"},
                                      "aux": [{"i": 0, "relay": 3, "on": False}, {"i": 1, "relay": 4, "on": True}]})
        with app.test_request_context():
            m = meter_summary(d, show_price=False)
        assert {k: m["aux"][1][k] for k in ("i", "relay", "on", "name", "mode")} == {"i": 1, "relay": 4, "on": True, "name": "AUX2 Fan", "mode": "manual"}
        assert m["status"] == "none"  # paired, no session until Renew


def test_no_session_blocks_relay_on(app, admin, mc):
    with app.app_context():
        d = db.session.get(Device, mc)
        d.last_state = {"mode": "shared", "relay": [{"i": 0, "tripped": False}], "sess": {"sid": 0, "status": "active"}}
        db.session.commit()
    r = admin.post(f"/meters/{mc}/action", json={"action": "relay_on", "ch": 0}).get_json()
    assert not r["ok"] and r["error"] == "no_session" and "Renew" in r["message"]


def test_reversed_clamp_warning(app, admin, mc):
    """Clear negative power with real current for a minute flags the channel once (even with
    "Positive watt only" on); positive power clears it; no-load noise is ignored."""
    from app.routes.main import meter_summary
    with app.app_context():
        d = db.session.get(Device, mc)
        t = now() - 300
        from app.services import direction
        assert not direction.clamp_warn(d)   # default off
        direction.save_clamp_warn(d, True)

        def tel(seq, ts, w, a=2.8, ch=1):
            ingest.handle(FakeConn(), d, {"t": "tel", "items": [{"seq": seq, "ts": ts, "tv": 1,
                                          "ch": [{"i": 0, "v": 230, "a": 0.0, "w": -1.7}, {"i": ch, "v": 230, "a": a, "w": w}]}]})
        tel(1, t, -660)
        tel(2, t + 30, -655)
        assert not d.last_state["clamp_rev"]["1"].get("flag")
        tel(3, t + 61, -662)
        assert d.last_state["clamp_rev"]["1"]["flag"] and "0" not in d.last_state["clamp_rev"]  # CH1 noise ignored
        notes = Notification.query.filter(Notification.message.like("%wrong way round%")).all()
        assert notes and "CH2" in notes[0].message
        n = len(notes)
        tel(4, t + 120, -650)
        assert Notification.query.filter(Notification.message.like("%wrong way round%")).count() == n  # once
        m = admin.get(f"/meters/{mc}/live").get_json()
        assert m["clamp_rev"] == ["CH2"] and m["channels"][1]["reversed"] and not m["channels"][0]["reversed"]
        assert Measurement.query.filter_by(device_fk=d.id, seq=4, ch=1).one().w == 0.0  # still stored as 0
        tel(5, t + 180, 640)  # turned over
        assert "1" not in d.last_state["clamp_rev"]
        assert admin.get(f"/meters/{mc}/live").get_json()["clamp_rev"] == []


def test_disable_channel(app, admin, mc):
    """A channel disabled by an admin / manager (not the whole meter): config to the meter, blocked commands, Info badge."""
    r = admin.post(f"/meters/{mc}/configure", data=_form(mode="independent", ch_off_1="on"))
    assert r.status_code in (200, 302)
    with app.app_context():
        d = db.session.get(Device, mc)
        assert d.cfg["ch"][1]["disabled"] is True and not d.cfg["ch"][0]["disabled"]
        doc = devconfig.to_device(d.cfg, 1)["cfg"]
        assert doc["ch"][1]["dis"] is True and doc["ch"][0]["dis"] is False
        d.last_state = {"mode": "independent", "relay": [{"i": 0}, {"i": 1}], "sessions": [{"ch": 0, "sid": 1, "status": "active"}, {"ch": 1, "sid": 2, "status": "active"}]}
        db.session.commit()
    # relay ON and Renew of the disabled channel are refused; the other channel works
    on = admin.post(f"/meters/{mc}/action", json={"action": "relay_on", "ch": 1}).get_json()
    assert not on["ok"] and on["error"] == "ch_disabled"
    rn = admin.post(f"/meters/{mc}/action", json={"action": "renew", "ch": 1}).get_json()
    assert not rn["ok"] and rn["error"] == "ch_disabled"
    assert admin.post(f"/meters/{mc}/action", json={"action": "renew", "ch": 0}).get_json()["ok"]
    assert admin.post(f"/meters/{mc}/action", json={"action": "relay_off", "ch": 1}).get_json()["ok"]   # OFF is harmless
    # every user who sees the meter gets the flag (Info badge)
    chs = admin.get(f"/api/ui/meters").get_json()["meters"][0]["channels"]
    assert chs[1]["disabled"] is True and chs[0]["disabled"] is False
    # enabled again
    admin.post(f"/meters/{mc}/configure", data=_form(mode="independent"))
    with app.app_context():
        assert not db.session.get(Device, mc).cfg["ch"][1]["disabled"]
    assert admin.post(f"/meters/{mc}/action", json={"action": "renew", "ch": 1}).get_json()["ok"]


def test_history_several_channels_and_total(app, admin, mc):
    t = now() - 600
    with app.app_context():
        pk = mc
        for k in range(5):
            for ch, (a, w) in enumerate(((1.0, 230.0), (2.0, 460.0))):
                db.session.add(Measurement(device_fk=pk, ch=ch, gen=1, seq=k + 1, ts=t + k * 60, v=230.0, a=a, w=w, e=10.0 * (ch + 1) + k * 0.1))
        db.session.commit()
    # one channel: the old answer
    one = admin.get(f"/meters/{mc}/history?range=1h&ch=1").get_json()
    assert not one.get("multi") and one["stats"]["w"]["avg"] == 460.0
    # two channels + their total
    d = admin.get(f"/meters/{mc}/history?range=1h&ch=0,1&total=1").get_json()
    assert d["multi"] and [s["ch"] for s in d["series"]] == [0, 1]
    assert d["series"][0]["stats"]["w"]["avg"] == 230.0 and d["series"][1]["stats"]["w"]["avg"] == 460.0
    tot = d["total"]
    assert len(tot["points"]) == 5 and tot["points"][0]["w"] == 690.0 and tot["points"][0]["a"] == 3.0 and tot["points"][0]["v"] == 230.0
    assert tot["stats"]["w"]["avg"] == 690.0 and tot["stats"]["kwh"] == pytest.approx(0.4 + 0.4, abs=0.01)
    # channels without the total, and a bad / out of range list falls back to channel 0
    d2 = admin.get(f"/meters/{mc}/history?range=1h&ch=0,1").get_json()
    assert d2["multi"] and d2["total"] is None
    assert not admin.get(f"/meters/{mc}/history?range=1h&ch=9,x").get_json().get("multi")
    # the Info page offers the picker
    html = admin.get(f"/meters/{mc}").get_data(as_text=True)
    assert 'id="chPick"' in html and "Total of selected channels only" in html


def test_device_type_vocabulary():
    """Meter / supply / phases / system code / sensor family, derived from the caps a meter sends (services/devicetype.py)."""
    from app.services import devicetype
    d = devicetype.describe({"kind": "ac", "sensor": "pzem004t", "channels": 1})
    assert (d["class"], d["system"], d["sensor"], d["label"]) == ("meter", "AC-1P", "PZEM", "Meter · AC-1P · PZEM")
    d = devicetype.describe({"kind": "dc", "sensor": "pzem017", "channels": 1})
    assert (d["system"], d["sensor"], d["phases"]) == ("DC", "PZEM", 0)
    d = devicetype.describe({"kind": "ac", "mc": True, "sensor": "rbamp", "channels": 4})
    assert (d["system"], d["sensor"], d["label"]) == ("AC-1P", "RB-AMP", "Meter · AC-1P · RB-AMP · 4 ch")
    # what a newer firmware may send: three phases, other sensors, another class (unknown class = meter)
    assert devicetype.describe({"kind": "ac", "phases": 3, "sensor": "jsy-mk-333"})["system"] == "AC-3P"
    assert devicetype.describe({"sensor": "ina226", "kind": "dc"})["sensor"] == "INA"
    assert devicetype.describe({"class": "plug"})["class"] == "meter"
    assert devicetype.describe(None)["system"] == "AC-1P"


def test_corrupted_kwh_counter_is_restored_from_the_server(app, admin, mc):
    """A counter that went to garbage is given back to the meter ("add_energy") when it starts again: the session keeps its kWh."""
    from app.services import energyguard  # noqa: F401
    d = db.session.get(Device, mc)
    cfg = dict(d.cfg or {})
    cfg["mode"] = "independent"
    d.cfg = cfg
    db.session.commit()
    assert d.mc_mode == "independent"
    conn = FakeConn()
    d.last_state = {"sessions": [{"ch": 0, "sid": 5, "kwh": 2.2, "max": 2.5, "status": "active"}]}
    db.session.commit()

    def tel(seq, e):
        ingest.handle(conn, d, {"t": "tel", "items": [{"seq": seq, "ts": now() - 100 + seq, "tv": 1,
                                                       "ch": [{"i": 0, "v": 230, "a": 1, "w": 200, "pf": 0.9, "hz": 50, "e": e}]}]})
    tel(1, 41.5)
    assert d.last_state["egood"]["0"] == {"e": 41.5, "used": 2.2}
    tel(2, 5.7e30)                      # garbage: remembered, not restored yet
    assert "0" in d.last_state["ebad"] and Command.query.filter_by(device_fk=mc, c="add_energy").count() == 0
    tel(3, 0.02)                        # the meter started again at 0: give it back what it lost
    cmd = Command.query.filter_by(device_fk=mc, c="add_energy").one()
    rid = cmd.params.pop("rid")
    assert rid and cmd.params == {"ch": 0, "e": 41.5, "used": 2.2}
    assert "0" not in (d.last_state.get("ebad") or {}) and d.last_state["erest"]["0"]["cmd"] == cmd.id   # kept until confirmed
    tel(4, 41.6)                        # normal again: no second command
    assert Command.query.filter_by(device_fk=mc, c="add_energy").count() == 1
    # sent, but the link dropped before the answer: sent again after a minute (same rid: the meter adds it once)
    cmd.sent_at = now() - 120
    db.session.commit()
    conn.sent.clear()
    tel(5, 41.7)
    again = [m for m in conn.sent if m.get("c") == "add_energy"]
    assert len(again) == 1 and again[0]["rid"] == rid and again[0]["ref"] == cmd.id
    # confirmed: forgotten
    from app.services import commands
    commands.ack(d, cmd.id, True)
    db.session.commit()
    conn.sent.clear()
    tel(6, 41.8)
    assert not [m for m in conn.sent if m.get("t") == "cmd"] and "0" not in (d.last_state.get("erest") or {})


def test_repair_route_suggest_scan_and_admin_limits(app, admin, mc):
    d = db.session.get(Device, mc)
    d.caps = dict(d.caps or {}, ratings=[100, 100])
    db.session.commit()
    url = f"/meters/{mc}/history/repair"
    r = admin.post(url, json={"mode": "suggest", "ch": 0}).get_json()
    assert r["ok"] and r["limits"]["a_max"] == 125.0 and r["limits"]["v_max"] == 300.0
    t = now() - 600
    db.session.add(Measurement(device_fk=mc, ch=0, gen=d.pair_gen, seq=1, ts=t, v=230, a=500.0, w=1000, pf=0.9, hz=50))
    db.session.commit()
    r = admin.post(url, json={"mode": "scan", "ch": 0, "range": "all"}).get_json()
    assert r["ok"] and r["n_points"] == 1 and r["limits"]["a_max"] == 125.0
    r = admin.post(url, json={"mode": "scan", "ch": 0, "range": "all", "limits": {"a_max": 2000, "w_max": 0, "v_max": 0}}).get_json()
    assert r["ok"] and r["n_points"] == 0 and r["limits"]["a_max"] == 2000.0
    assert admin.post(url, json={"mode": "scan", "ch": 9}).status_code == 400
    assert admin.post(url, json={"mode": "scan", "ch": 0, "range": "custom"}).status_code == 400


def test_merge_running_session_into_previous(app, admin, mc):
    from app.models import SessionMerge
    from app.services import sessmerge, hub
    with app.app_context():
        d = db.session.get(Device, mc)
        d.cfg = dict(d.cfg, mode="independent")
        d.fw = "1.2.5"
        conn, t = FakeConn(), now() - 5000
        ingest.handle(conn, d, {"t": "evt", "seq": 1, "ts": t, "tv": 1, "e": "session_start", "sid": 3, "ch": 1, "max": 5})
        ingest.handle(conn, d, {"t": "evt", "seq": 2, "ts": t + 100, "tv": 1, "e": "session_end", "sid": 3, "ch": 1, "kwh": 3.2, "reason": "manual"})
        ingest.handle(conn, d, {"t": "evt", "seq": 3, "ts": t + 100, "tv": 1, "e": "session_start", "sid": 4, "ch": 1, "max": 4})
        ingest.handle(conn, d, {"t": "evt", "seq": 4, "ts": t + 3000, "tv": 1, "e": "session_start", "sid": 5, "ch": 0, "max": 4})
        db.session.commit()
        run = Session.query.filter_by(sid=4).one()
        run.kwh_used = 0.2
        db.session.commit()
        assert sessmerge.target(d, run).sid == 3
        ok, msg = sessmerge.merge(d, run)
        assert ok, msg
        run = Session.query.filter_by(sid=4).one()
        assert Session.query.filter_by(sid=3).count() == 0
        assert run.started_at == t and abs(run.kwh_used - 3.4) < 1e-9 and run.ended_at is None
        cmd = Command.query.filter_by(device_fk=d.id, c="add_energy").one()
        assert cmd.params["e"] == 0 and cmd.params["used"] == 3.2 and cmd.params["ch"] == 1
        f = sessmerge.shown(d)
        assert f(4) == 3 and f(5) == 4 and f(2) == 2   # the freed number is used again
        assert SessionMerge.query.count() == 1


def test_bulk_merge_admin_only(app, admin, mc):
    with app.app_context():
        d = db.session.get(Device, mc)
        d.cfg = dict(d.cfg, mode="independent")
        d.fw = "1.2.5"
        conn, t = FakeConn(), now() - 5000
        for seq, (sid, ch) in enumerate([(3, 0), (4, 1)], 1):
            ingest.handle(conn, d, {"t": "evt", "seq": seq, "ts": t, "tv": 1, "e": "session_start", "sid": sid, "ch": ch, "max": 5})
            ingest.handle(conn, d, {"t": "evt", "seq": seq + 10, "ts": t + 60, "tv": 1, "e": "session_end", "sid": sid, "ch": ch, "kwh": 1.0, "reason": "manual"})
        ingest.handle(conn, d, {"t": "evt", "seq": 20, "ts": t + 100, "tv": 1, "e": "session_start", "sid": 5, "ch": 0, "max": 4})
        ingest.handle(conn, d, {"t": "evt", "seq": 21, "ts": t + 100, "tv": 1, "e": "session_start", "sid": 6, "ch": 1, "max": 4})
        db.session.commit()
        ids = [s.id for s in Session.query.filter(Session.sid.in_([5, 6])).all()]
    r = admin.post(f"/meters/{mc}/sessions/merge", json={"ids": ids})
    assert r.status_code == 200 and "Merged 2" in r.get_json()["message"]
    with app.app_context():
        assert Session.query.count() == 2 and all(s.ended_at is None for s in Session.query.all())
    assert admin.get(f"/meters/{mc}").status_code == 200


def test_reversed_clamp_warning_default_off(app, admin, mc):
    with app.app_context():
        d = db.session.get(Device, mc)
        t = now() - 300
        for i, ts in enumerate((t, t + 40, t + 80)):
            ingest.handle(FakeConn(), d, {"t": "tel", "items": [{"seq": 200 + i, "ts": ts, "tv": 1,
                                          "ch": [{"i": 1, "v": 230, "a": 2.8, "w": -660}]}]})
        assert not (d.last_state or {}).get("clamp_rev")


def test_reversed_clamp_thresholds(app, admin, mc):
    from app.services import direction
    with app.app_context():
        d = db.session.get(Device, mc)
        f = {"clamp_warn": "on", "clamp_w": "100", "clamp_a": "1", "clamp_s": "20"}
        cfg, err = direction.parse_clamp(f, direction.clamp_cfg(d))
        assert not err and cfg == {"on": True, "w": 100.0, "a": 1.0, "s": 20}
        for bad in ({"clamp_w": "0"}, {"clamp_a": "x"}, {"clamp_s": "5"}):
            assert direction.parse_clamp(dict(f, **bad), direction.clamp_cfg(d))[1]
        direction.save_clamp(d, cfg)
        assert direction.clamp_cfg(d) == cfg
        t = now() - 300
        for i, (ts, w) in enumerate(((t, -50), (t + 40, -50), (t + 60, -150), (t + 90, -150))):   # -50 W is below the limit: noise
            ingest.handle(FakeConn(), d, {"t": "tel", "items": [{"seq": 300 + i, "ts": ts, "tv": 1,
                                          "ch": [{"i": 1, "v": 230, "a": 2.8, "w": w}]}]})
        flag = ((d.last_state or {}).get("clamp_rev") or {}).get("1") or {}
        assert flag.get("flag") and flag["since"] == t + 60


def test_drdy_option_greyed_out_without_a_signal(app, admin, mc):
    d = db.session.get(Device, mc)   # (the fixture's app context is the one the requests use too)
    assert devconfig.drdy_info(d)["usable"] is True              # older firmware / not reported yet: allowed
    ingest.handle(FakeConn(), d, {"t": "state", "relay": [], "drdy_live": True})
    assert d.last_state["drdy_live"] is True and devconfig.drdy_info(d)["usable"]
    ingest.handle(FakeConn(), d, {"t": "state", "relay": [], "drdy_live": False})
    assert d.last_state["drdy_live"] is False
    info = devconfig.drdy_info(d)
    assert info["usable"] is False and "DRDY" in info["why"]
    cfg, errors = devconfig.parse_form(_form(drdy="on", report_s_drdy="15", read_s="5"), d)   # forced on: refused, Normal mode
    assert not errors and cfg["drdy"] is False
    db.session.commit()
    page = admin.get(f"/meters/{mc}/configure").get_data(as_text=True)
    assert "DRDY is not available" in page and "disabled" in page.split('id="dm_drdy"', 1)[1].split(">", 1)[0]
    d.cfg = {**(d.cfg or {}), "drdy": True}                       # a meter already in DRDY mode keeps the option (to switch back)
    db.session.commit()
    info = devconfig.drdy_info(d)
    assert info["usable"] is True and info["live"] is False
    page = admin.get(f"/meters/{mc}/configure").get_data(as_text=True)
    assert "no DRDY signal arrives" in page and "disabled" not in page.split('id="dm_drdy"', 1)[1].split(">", 1)[0]
    d.cfg = {**(d.cfg or {}), "drdy": False}                      # no DRDY pin at all (config.h): greyed out too
    d.caps = {**d.caps, "drdy": False}
    db.session.commit()
    assert devconfig.drdy_info(d)["usable"] is False and "no DRDY pin" in devconfig.drdy_info(d)["why"]
