"""Update Device I/O pages (Firmware): access, scan, apply, cancel, address change, generator start-from-meter."""
import copy

import pytest

from app.extensions import db
from app.models import Command, Device, User, now
from app.services import hub, hwprofile, ingest

from .conftest import FakeConn
from .test_access import VPW, _login, _meter
from .test_hwprofile import CAPS, DEFAULT, NEW, hello
from .test_manager import MPW, _account
from .test_pairing import _code


@pytest.fixture()
def mc(app, admin):
    r = admin.post("/api/v1/pair", json={"code": _code(admin), "device_id": "HWIO0001", "fw": "1.2.3", "proto": 1, "caps": CAPS})
    assert r.status_code == 200
    with app.app_context():  # (not kept open around the requests: flask-login would reuse the cached user)
        d = Device.query.filter_by(device_id="HWIO0001").one()
        hello(d, CAPS, "default", 0)
        db.session.commit()
        return d.id


@pytest.fixture()
def online(monkeypatch):
    sent = []
    monkeypatch.setattr(hub, "is_online", lambda pk: True)
    monkeypatch.setattr(hub, "send", lambda pk, msg: sent.append(msg) or 1)
    return sent


def test_firmware_page_has_the_button(app, admin):
    html = admin.get("/firmware").get_data(as_text=True)
    assert "Update Device I/O" in html and "Generate config.h" in html


def test_page_lists_meters_and_renders_the_editor(app, admin, mc):
    html = admin.get("/firmware/io").get_data(as_text=True)
    assert "Select meter" in html and "HWIO0001" in html and 'id="io"' not in html
    html = admin.get(f"/firmware/io?meter={mc}").get_data(as_text=True)
    assert 'id="io"' in html and "Scan Address" in html and "Update Clamp Model" in html and "Save &amp; Apply" in html
    assert "SCT-013-100 (100 A)" in html and "MCP23017" in html


def test_old_firmware_gets_a_hint(app, admin):
    old = {k: v for k, v in CAPS.items() if k != "hw_cfg"}
    assert admin.post("/api/v1/pair", json={"code": _code(admin), "device_id": "HWIO0002", "fw": "1.0.0", "proto": 1,
                                            "caps": old}).status_code == 200
    with app.app_context():
        pk = Device.query.filter_by(device_id="HWIO0002").one().id
    assert "does not report hardware profile support" in admin.get(f"/firmware/io?meter={pk}").get_data(as_text=True)


def test_status_apply_cancel(app, admin, mc, online):
    s = admin.get(f"/firmware/io/{mc}/status").get_json()
    assert s["ok"] and s["hw_cfg"] and s["state"] == "" and s["current"]["ch"] == DEFAULT["ch"] and s["online"]
    bad = admin.post(f"/firmware/io/{mc}/apply", json={"mode": "reboot", "profile": {"boards": [0x60]}})
    assert bad.status_code == 400 and bad.get_json()["errors"]
    assert admin.post(f"/firmware/io/{mc}/apply", json={"mode": "x", "profile": NEW}).status_code == 400
    # more than clamps changed: "live" is refused
    assert admin.post(f"/firmware/io/{mc}/apply", json={"mode": "live", "profile": NEW}).status_code == 400
    ok = admin.post(f"/firmware/io/{mc}/apply", json={"mode": "reboot", "profile": NEW, "delay_s": 30}).get_json()
    assert ok["ok"] and ok["mode"] == "reboot" and ok["ver"] == 1 and not ok["queued"]
    assert online[-1]["c"] == "hw_profile" and online[-1]["delay_s"] == 30 and online[-1]["profile"]["ch"] == NEW["ch"]
    assert admin.get(f"/firmware/io/{mc}/status").get_json()["state"] == "queued"
    with app.app_context():
        d = db.session.get(Device, mc)
        cmd = Command.query.filter_by(c="hw_profile").one()
        ingest.handle(FakeConn(), d, {"t": "cmd_ack", "ref": cmd.id, "ok": True, "res": {"state": "pending", "in_s": 30}})
        db.session.commit()
    s = admin.get(f"/firmware/io/{mc}/status").get_json()
    assert s["state"] == "pending" and 0 < s["due_in"] <= 30
    assert admin.post(f"/firmware/io/{mc}/cancel").get_json()["ok"]
    assert online[-1]["c"] == "hw_cancel"


def test_live_clamp_update_from_the_page(app, admin, mc, online):
    p = copy.deepcopy(DEFAULT)
    p["ch"][1]["a"] = 100
    r = admin.post(f"/firmware/io/{mc}/apply", json={"mode": "live", "profile": p}).get_json()
    assert r["ok"] and r["mode"] == "live" and "delay_s" not in online[-1]


def test_scan_and_address_wizard(app, admin, mc, online):
    r = admin.post(f"/firmware/io/{mc}/scan").get_json()
    assert r["ok"] and online[-1]["c"] == "i2c_scan"
    with app.app_context():
        d = db.session.get(Device, mc)
        cmd = db.session.get(Command, r["cmd"])
        ingest.handle(FakeConn(), d, {"t": "cmd_ack", "ref": cmd.id, "ok": True, "res": {"found": [32, 80], "rbamp": [80]}})
        db.session.commit()
    c = admin.get(f"/firmware/io/{mc}/cmd/{r['cmd']}").get_json()
    assert c["done"] and c["success"] and c["res"]["rbamp"] == [80]
    assert admin.post(f"/firmware/io/{mc}/addr", json={"from": 80, "to": 81}).get_json()["ok"]
    assert online[-1]["c"] == "rbamp_addr" and online[-1]["to"] == 81
    bad = admin.post(f"/firmware/io/{mc}/addr", json={"from": 80, "to": 80})
    assert bad.status_code == 409 and "same" in bad.get_json()["error"]
    assert admin.post(f"/firmware/io/{mc}/addr", json={"from": "x"}).status_code == 400
    assert admin.get(f"/firmware/io/{mc}/cmd/999").status_code == 404


def test_scan_needs_an_online_meter(app, admin, mc):
    r = admin.post(f"/firmware/io/{mc}/scan")
    assert r.status_code == 409 and "offline" in r.get_json()["error"]


def test_access_rules(app, admin, mc):
    with app.app_context():
        plain = _meter("Single", "SING0001")  # not multi-channel
    assert admin.get(f"/firmware/io/{plain}/status").status_code == 404
    # a viewer cannot use any of it, a manager only for its own meters
    _account(app, admin, "tenant", "viewer", [mc])
    v = _login(app, "tenant")
    assert v.get("/firmware/io").status_code == 403
    assert v.get(f"/firmware/io/{mc}/status").status_code == 403
    assert v.post(f"/firmware/io/{mc}/scan").status_code == 403
    adam = _account(app, admin, "adam", "manager")
    m = _login(app, "adam", MPW)
    assert m.get("/firmware/io").status_code == 200 and "HWIO0001" not in m.get("/firmware/io").get_data(as_text=True)
    assert m.get(f"/firmware/io/{mc}/status").status_code == 404   # not visible to adam
    assert m.post(f"/firmware/io/{mc}/apply", json={"mode": "reboot", "profile": NEW}).status_code == 404
    with app.app_context():
        db.session.get(Device, mc).owner_fk = adam
        db.session.commit()
    assert m.get(f"/firmware/io/{mc}/status").status_code == 200
    assert "HWIO0001" in m.get("/firmware/io").get_data(as_text=True)


def test_generator_starts_from_the_meter(app, admin, mc):
    assert admin.get(f"/firmware/config/from-meter/{mc}").get_json()["ok"]
    with app.app_context():
        d = db.session.get(Device, mc)
        d.hw_current = dict(NEW, ver=3)
        db.session.commit()
    j = admin.get(f"/firmware/config/from-meter/{mc}").get_json()
    assert j["boards"] == ["0x50", "0x51"]
    assert j["relays"] == [{"driver": "RELAY_MCP23017", "addr": "0x21", "n": 8, "high": True}] and j["renumbered"] is False
    assert j["channels"][0] == {"board": 1, "input": 1, "clamp": "SCT_10A", "relay_board": 1, "relay_out": 1}
    assert j["channels"][5]["clamp"] == "SCT_100A" and len(j["channels"]) == 7
    html = admin.get("/firmware/config").get_data(as_text=True)
    assert 'id="gFrom"' in html and "Start from a meter" in html
    # the generated config.h really takes those values
    from app.services import cfggen
    form = {"meter": "rbamp", "pin_sda": 8, "pin_scl": 9, "pin_led": 48, "pin_drdy": 5, "drdy": True, "tamper": True, "pin_tamper": 4,
            "net_ws": True, "net_mqtt": True, "mesh": True, "ap_pass_id": True, **{k: j[k] for k in ("boards", "relays", "channels")}}
    text, errors, _ = cfggen.generate(form)
    assert not errors and "{ 0x50, 0x51 }" in text and "{RELAY_MCP23017, 0x21, 8, 1}" in text and "SCT_100A" in text


def test_no_profile_known_yet(app, admin):
    """Nothing known (offline, no info, no profile): the form keeps its defaults."""
    assert admin.post("/api/v1/pair", json={"code": _code(admin), "device_id": "HWIO0003", "fw": "1.2.3", "proto": 1,
                                            "caps": CAPS}).status_code == 200
    with app.app_context():
        pk = Device.query.filter_by(device_id="HWIO0003").one().id
    j = admin.get(f"/firmware/config/from-meter/{pk}").get_json()
    assert j["ok"] and j["source"] == "default" and j["pin_sda"] == 8 and j["mesh"] is True and j["net_mqtt"] is True
    r = admin.get(f"/firmware/io/{pk}/config.h")
    assert r.status_code == 409 and "has not reported" in r.get_json()["errors"][0]


CFGH = {"pin_sda": 7, "pin_scl": 9, "i2c_hz": 50000, "pin_led": 48, "led": 40, "rtc": True, "tamper": True, "pin_tamper": 4, "ups": True,
        "pin_ups": 2, "ups_level": "HIGH", "ds18b20": False, "pin_temp": 6, "ds_max": 4, "sht": [{"type": "SHT_3X", "addr": 68}],
        "battery": True, "pin_battery": 1, "bat_div": 2.0, "bat_empty": 3.3, "bat_full": 4.2, "net_ws": True, "net_mqtt": False,
        "mesh": False, "ap_pass_id": True, "read_s": 30, "report_s": 60, "hw_info": "Limpahan", "pin_drdy": 5, "drdy": True,
        "relays": [{"driver": "RELAY_MCP23017", "addr": 32, "n": 16, "high": True}], "gpio_pins": ""}


def test_generator_follows_the_info_of_the_meter(app, admin, mc, monkeypatch):
    """MQTT / mesh off, SDA 7: the form and the downloaded config.h follow what the meter reported (cfgh in its info message)."""
    import re
    with app.app_context():
        d = db.session.get(Device, mc)
        d.hw_current = dict(NEW, ver=3)
        d.last_info = {"fw": "1.2.3", "cfgh": CFGH}
        d.last_info_at = now()
        db.session.commit()
    j = admin.get(f"/firmware/config/from-meter/{mc}").get_json()
    assert j["source"] == "last" and j["meter"] == "rbamp"                  # offline: the last info
    assert (j["pin_sda"], j["mesh"], j["net_mqtt"], j["rtc"], j["ups_level"], j["read_s"]) == (7, False, False, True, "HIGH", 30)
    assert j["sht"] == [{"type": "SHT_3X", "addr": "0x44"}] and j["boards"] == ["0x50", "0x51"]    # boards / channels: the hardware profile
    r = admin.get(f"/firmware/io/{mc}/config.h")
    assert r.status_code == 200 and "attachment" in r.headers["Content-Disposition"]
    text = r.get_data(as_text=True)
    assert re.search(r"#define PIN_I2C_SDA 7\b", text) and re.search(r"#define MESH_ENABLE 0\b", text) and re.search(r"#define NET_MQTT 0\b", text)
    assert re.search(r"#define I2C_FREQ_HZ 50000\b", text) and "{ 0x50, 0x51 }" in text and "SHT_3X, 0x44" in text and 'HW_INFO "Limpahan"' in text
    assert re.search(r"#define DEFAULT_READ_S 30\b", text)


def test_generator_asks_the_online_meter(app, admin, mc, monkeypatch):
    from app.services import commands, hub
    monkeypatch.setattr(hub, "is_online", lambda pk: True)
    asked = []

    def fake_issue(device, c, params, user=None):
        asked.append(c)
        device.last_info = {"fw": "1.2.3", "cfgh": dict(CFGH, pin_sda=11)}
        device.last_info_at = (device.last_info_at or 0) + 1
        db.session.commit()
        return None, None
    monkeypatch.setattr(commands, "issue", fake_issue)
    j = admin.get(f"/firmware/config/from-meter/{mc}").get_json()
    assert asked == ["get_info"] and j["source"] == "live" and j["pin_sda"] == 11



def test_generator_relay_boards_a_and_b(app, admin):
    """Channels pick a relay board (A, B ...) and an output on it; config.h gets the 5-column CHANNELS table."""
    from app.services import cfggen
    form = {"meter": "rbamp", "pin_sda": 8, "pin_scl": 9, "pin_led": 48, "pin_drdy": 5, "drdy": True, "tamper": True, "pin_tamper": 4,
            "net_ws": True, "net_mqtt": True, "mesh": True, "ap_pass_id": True, "boards": ["0x50", "0x51"],
            "relays": [{"driver": "RELAY_XL9535", "addr": "0x20", "n": 2, "high": True},
                       {"driver": "RELAY_MCP23017", "addr": "0x21", "n": 8, "high": True}],
            "channels": [{"board": 1, "input": 1, "clamp": "SCT_100A", "relay_board": 1, "relay_out": 2},
                         {"board": 2, "input": 1, "clamp": "SCT_30A", "relay_board": 2, "relay_out": 8},
                         {"board": 2, "input": 2, "clamp": "SCT_30A", "relay_board": 0, "relay_out": 0}]}
    text, errors, notes = cfggen.generate(form)
    assert not errors
    assert "{  1,     1,     SCT_100A, 1,           2 },   /* CH1 */" in text
    assert "{  2,     1,     SCT_30A,  2,           8 },   /* CH2 */" in text and "{  2,     2,     SCT_30A,  0,           0 }" in text
    assert any("relay 2 = CH1" in n and "relay 10 = CH2" in n for n in notes)
    for bad, msg in (({"relay_board": 3, "relay_out": 1}, "relay board"), ({"relay_board": 1, "relay_out": 3}, "relay output"),
                     ({"relay_board": 1, "relay_out": 0}, "choose the output"), ({"relay_board": 1, "relay_out": 2}, "already used")):
        f = copy.deepcopy(form)
        f["channels"][2].update(bad)
        assert any(msg in e for e in cfggen.generate(f)[1]), (bad, msg)
    # the generated file still has the shape the firmware's CHANNELS table expects
    import re
    assert re.search(r"#define CHANNELS \{ \\\n  /\* board  input  clamp     relay board  output \*/ \\\n", text)


def test_old_firmware_is_outdated(app):
    from app.services import devconfig
    assert devconfig.MIN_FW == (1, 2, 12)

    class D:
        fw = "1.1.0"
    assert devconfig.fw_outdated(D)
    D.fw = "1.2.11"
    assert devconfig.fw_outdated(D)
    D.fw = "1.2.12"
    assert not devconfig.fw_outdated(D)


def test_generator_closes_the_gap_of_a_removed_board(app, admin, mc):
    """The profile keeps Board B as B; config.h counts relay boards by position, so the generator renumbers."""
    prof = copy.deepcopy(DEFAULT)
    prof["relays"] = [{"id": 2, "drv": "mcp23017", "addr": 0x21, "n": 8, "hi": 1}]   # Board A removed
    prof["ch"] = [{"b": 1, "i": 1, "a": 30, "rb": 2, "ro": 5}, {"b": 1, "i": 2, "a": 30, "rb": 0, "ro": 0}]
    with app.app_context():
        d = db.session.get(Device, mc)
        d.hw_current = dict(prof, ver=4)
        db.session.commit()
    j = admin.get(f"/firmware/config/from-meter/{mc}").get_json()
    assert j["renumbered"] is True
    assert j["channels"][0]["relay_board"] == 1 and j["channels"][0]["relay_out"] == 5 and j["channels"][1]["relay_board"] == 0
    # and the page keeps the letters: the editor is given the profile with its ids
    html = admin.get(f"/firmware/io?meter={mc}").get_data(as_text=True)
    assert '"id": 2' in html or '"id":2' in html


def test_status_and_apply_keep_the_ids(app, admin, mc, online):
    prof = copy.deepcopy(NEW)
    prof["relays"] = [{"id": 2, "drv": "mcp23017", "addr": 0x21, "n": 8, "hi": 1}]
    for c in prof["ch"]:
        c["rb"] = 2
    ok = admin.post(f"/firmware/io/{mc}/apply", json={"mode": "reboot", "profile": prof}).get_json()
    assert ok["ok"] and online[-1]["profile"]["relays"][0]["id"] == 2 and online[-1]["profile"]["ch"][0]["rb"] == 2
    bad = copy.deepcopy(prof)
    bad["ch"][0]["rb"] = 1   # Board A does not exist in this profile
    r = admin.post(f"/firmware/io/{mc}/apply", json={"mode": "reboot", "profile": bad})
    assert r.status_code == 400 and any("no such relay board" in e for e in r.get_json()["errors"])
