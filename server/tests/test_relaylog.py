"""Relay log: the meter's "rl" events are stored in their own table and come back in the Historical data JSON, the CSV and
the retention; the labels ("Board A relay 2") and the reasons with their numbers are made on the server."""
from app.extensions import db
from app.models import Device, Event, Measurement, RelayLog, now
from app.services import history, ingest, relaylog, rollup

from .conftest import FakeConn
from .test_multichannel import CAPS, _pair_mc
from .test_pairing import _code
import pytest

PROFILE = {"boards": [{"addr": 80}], "relays": [{"id": 1, "drv": "mcp23017", "addr": 32, "n": 4, "hi": 1}],
           "ch": [{"b": 1, "i": 1, "a": 0, "rb": 1, "ro": 1}, {"b": 1, "i": 2, "a": 0, "rb": 1, "ro": 2}]}


@pytest.fixture()
def mc(app, admin):
    assert _pair_mc(admin, _code(admin), "MCRL0001").status_code == 200
    with app.app_context():
        d = Device.query.filter_by(device_id="MCRL0001").one()
        d.caps = dict(CAPS, relays=4)
        d.hw_current = PROFILE
        db.session.commit()
        yield d.id


def rl(seq, ts, r, s, w, x=None):
    m = {"t": "evt", "seq": seq, "ts": ts, "tv": 1, "e": "rl", "r": r, "s": s, "w": w}
    if x is not None:
        m["x"] = x
    return m


def test_stored_not_as_event_and_deduplicated(app, mc):
    d = db.session.get(Device, mc)
    conn = FakeConn()
    t = now() - 600
    msg = rl(1, t, 2, 1, 1)
    ingest.handle(conn, d, msg)
    ingest.handle(conn, d, msg)                       # resent after a lost ack
    ingest.handle(conn, d, rl(2, t + 5, 2, 0, 19, "3.2kWh"))
    ingest.handle(conn, d, {"t": "evt", "seq": 3, "ts": t + 6, "tv": 1, "e": "rl", "r": "x", "s": 1, "w": 1})   # malformed: dropped
    ingest.handle(conn, d, rl(4, t + 7, 3, 7, 1))                                                              # state must be 0 / 1
    assert RelayLog.query.filter_by(device_fk=mc).count() == 2
    assert Event.query.filter_by(device_fk=mc, type="rl").count() == 0
    assert conn.sent[-1]["t"] == "ack" and conn.sent[-1]["last_seq"] == 4          # all acknowledged, the queue is never blocked
    row = RelayLog.query.filter_by(device_fk=mc, seq=2).one()
    assert (row.relay, row.state, row.why, row.detail) == (2, False, 19, "3.2kWh")


def test_labels_and_reasons(app, mc):
    d = db.session.get(Device, mc)
    table = relaylog.relay_table(d)
    assert table[2]["label"] == "Board A relay 2" and table[2]["ch"] == 1 and table[3]["ch"] is None
    assert relaylog.why_text(19, "3.2kWh") == "kWh limit 3.2kWh reached"
    assert relaylog.why_text(6, "T1 32.3C >= 30.0C") == "AUX rule: T1 32.3C >= 30.0C"
    assert relaylog.why_text(3, "ON 14:15-16:00") == "Schedule: set ON 14:15-16:00"
    assert relaylog.why_text(1) == "Server (user)" and relaylog.why_text(99) == "Reason 99" and relaylog.why_text(17, "12.3A>10.0A") == "Over-current trip 12.3A>10.0A"


def _seed(d):
    conn = FakeConn()
    t = now() - 3000
    for i, args in enumerate([(0, 0, 4), (1, 1, 1), (2, 1, 1), (3, 1, 6, "T1 32.3C >= 30.0C"), (2, 0, 19, "3.2kWh"), (3, 0, 6, "T1 28.9C <= 29.0C")]):
        ingest.handle(conn, d, rl(i + 1, t + i * 100, *args))
    return t


def test_history_json_has_the_relay_log(app, admin, mc):
    d = db.session.get(Device, mc)
    t = _seed(d)
    db.session.commit()
    data = admin.get(f"/meters/{mc}/history?range=1d&ch=0").get_json()
    r = data["relay"]
    assert [x["label"] for x in r["relays"]] == ["Board A relay 1", "Board A relay 2", "Board A relay 3"]
    assert r["relays"][1]["owner"].startswith("CH2")
    assert len(r["ev"]) == 6 and r["ev"][0][1] == -1 and r["ev"][0][2] == 0     # the restart: all relays off
    texts = [r["reasons"][e[3]] for e in r["ev"]]
    assert "kWh limit 3.2kWh reached" in texts and "AUX rule: T1 32.3C >= 30.0C" in texts and "Meter restarted" in texts
    # the state at the start of a later range comes from what happened before it (relay 3 only comes on at t+300)
    late = admin.get(f"/meters/{mc}/history?range=custom&start_ts={t + 250}&end_ts={t + 1000}&ch=0&from=x&to=y").get_json()["relay"]
    assert late["init"] == [1, 1, 0] and len(late["ev"]) == 3
    # after the restart entry every relay is off again
    after = admin.get(f"/meters/{mc}/history?range=custom&start_ts={t + 50}&end_ts={t + 60}&ch=0&from=x&to=y").get_json()["relay"]
    assert after["init"] == [0, 0, 0] and after["ev"] == []


def test_csv_gets_state_columns_and_changes(app, admin, mc):
    d = db.session.get(Device, mc)
    t = _seed(d)
    for k in range(6):   # one reading every 100 s over the same time
        ingest.handle(FakeConn(), d, {"t": "tel", "items": [{"seq": 100 + k, "ts": t + k * 100 + 1, "tv": 1,
                                                              "ch": [{"i": 0, "v": 230, "a": 1, "w": 230, "pf": 1}, {"i": 1, "v": 230, "a": 1, "w": 230, "pf": 1}]}]})
    db.session.commit()
    lines = admin.get(f"/meters/{mc}/export.csv?range=1d").get_data(as_text=True).splitlines()
    head = lines[0].split(",")
    assert "Board A relay 2 state" in head and head[-1] == "Relay changes"
    body = "\n".join(lines[1:])
    assert "Board A relay 2 OFF (kWh limit 3.2kWh reached)" in body and "Board A relay 3 ON (AUX rule: T1 32.3C >= 30.0C)" in body
    assert "All relays OFF (Meter restarted)" in body
    k = head.index("Board A relay 2 state")
    states = [row.split(",")[k] for row in lines[1:]]
    assert states == ["0", "0", "1", "1", "0", "0"]       # off after the restart, on at t+200, off at the kWh limit (t+400)


def test_a_meter_without_relay_log_has_the_csv_as_before(app, admin, mc):
    lines = admin.get(f"/meters/{mc}/export.csv?range=1d").get_data(as_text=True).splitlines()
    assert "Relay changes" not in lines[0]
    assert admin.get(f"/meters/{mc}/history?range=1d&ch=0").get_json()["relay"] is None


def test_retention_and_delete(app, mc):
    d = db.session.get(Device, mc)
    ingest.handle(FakeConn(), d, rl(1, now() - 200 * 86400, 1, 1, 1))
    ingest.handle(FakeConn(), d, rl(2, now() - 60, 1, 0, 1))
    db.session.commit()
    rollup.retention()                                  # 90 days by default
    assert RelayLog.query.filter_by(device_fk=mc).count() == 1
    history.delete_range(mc, now() - 3600, now())
    assert RelayLog.query.filter_by(device_fk=mc).count() == 0


def test_a_viewer_limited_to_channel_1_does_not_see_relay_2_or_aux(app, mc):
    d = db.session.get(Device, mc)
    _seed(d)
    db.session.commit()
    relays, init, events = relaylog.collect(d, now() - 5000, now(), allowed={0})
    assert [r["n"] for r in relays] == [1]
    assert all(e[1] in (0, 1) for e in events)
