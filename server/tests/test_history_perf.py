"""History with many raw readings (DRDY): SQL bucketing / roll-ups give the same numbers as row by row."""
import random

from app.extensions import db
from app.models import Measurement, Rollup
from app.services import history, rollup
from app.services.rollup import energy_kwh

from .test_ingest import device  # noqa: F401 (fixture)


def _fill(device, start, n, step_ms=100):
    random.seed(1)
    rows, e = [], 10.0
    for k in range(n):
        off = k * step_ms
        e += 0.00005
        if k == n // 2:
            e = 0.0  # register reset: ignored, not a negative step
        rows.append(dict(device_fk=device.id, ch=0, gen=1, seq=-(k + 1), ts=start + off // 1000, ms=off % 1000,
                         v=230 + random.random(), hz=50.0 + (k % 3) * 0.1, pf=0.9 + (k % 2) * 0.05, a=random.random() * 10, w=random.random() * 2000,
                         e=round(e, 5) if k % 10 == 9 else None, time_estimated=False))
    db.session.execute(Measurement.__table__.insert(), rows)
    db.session.commit()
    return [type("R", (), r) for r in rows]


def test_raw_buckets_match_row_by_row(app, device):
    start = 1_700_000_000
    rows = _fill(device, start, 20_000)  # 2000 s of 100 ms windows
    end = start + 2000
    data = history.query(device.id, 0, start, end)
    assert data["source"] == "raw" and len(data["points"]) <= history.MAX_POINTS
    st = data["stats"]
    ws = [r.w for r in rows]
    assert st["n"] == 20_000
    assert st["w"]["min"] == round(min(ws), 3) and st["w"]["max"] == round(max(ws), 3)
    assert abs(st["w"]["avg"] - sum(ws) / len(ws)) < 0.01
    assert abs(st["kwh"] - energy_kwh([r.e for r in rows])) < 1e-4
    assert data["points"][-1]["kwh_cum"] == st["kwh"]


def test_rollups_sql_and_daily_from_hourly(app, device):
    start = 1_700_006_400 - 1_700_006_400 % 86400  # a day start
    rows = _fill(device, start + 3000, 50_000, step_ms=200)  # ~2.8 h across 3-4 hours
    for h in range(0, 5):
        rollup.build_bucket(device.id, 0, "h", start + h * 3600)
    rollup.build_bucket(device.id, 0, "d", start)
    db.session.commit()
    day = db.session.get(Rollup, (device.id, 0, "d", start))
    ws = [r.w for r in rows]
    assert day.n == 50_000 and abs(day.w_avg - sum(ws) / len(ws)) < 0.01
    assert day.w_max == max(ws) and day.w_min == min(ws)
    assert abs(day.kwh - energy_kwh([r.e for r in rows])) < 1e-6
    hours = Rollup.query.filter_by(device_fk=device.id, period="h").all()
    assert sum(h.n for h in hours) == 50_000
    assert history.first_ts(device.id) == start


def test_history_has_frequency(app, device):
    start = 1_700_000_000
    _fill(device, start, 50)                       # few readings: row by row
    st = history.query(device.id, 0, start, start + 10)["stats"]
    assert st["hz"] == {"min": 50.0, "max": 50.2, "avg": st["hz"]["avg"]} and 50.0 < st["hz"]["avg"] < 50.2
    p = history.query(device.id, 0, start, start + 10)["points"][0]
    assert "hz" in p
    Measurement.query.delete()
    db.session.commit()
    start2 = start + 100_000
    _fill(device, start2, 20_000)                  # many readings: SQL buckets
    st = history.query(device.id, 0, start2, start2 + 2000)["stats"]
    assert st["hz"]["min"] == 50.0 and st["hz"]["max"] == 50.2
    assert st["pf"]["min"] == 0.9 and st["pf"]["max"] == 0.95


def test_repair_removes_only_the_impossible_values_and_works_out_lost_kwh(app, device):
    from app.services import repair
    device.caps = dict(device.caps or {}, ratings=[100], amp_rating=100)
    start = 1_700_000_000
    rows = []
    e = 40.0
    for k in range(120):                                   # a minute apart, 600 W steady = 0.01 kWh per minute
        if k < 60:
            e += 0.01
            ev = round(e, 4)
        elif k < 70:
            ev = None                                      # garbage (stored as no value)
        else:
            ev = round(0.02 + (k - 70) * 0.01, 4)          # the meter started again at 0
        rows.append(dict(device_fk=device.id, ch=0, gen=1, seq=k + 1, ts=start + k * 60, ms=None, v=230.0,
                         a=195.263 if k == 30 else 2.6, w=600.0, pf=0.9, hz=50.0, e=ev, time_estimated=False))
    db.session.execute(Measurement.__table__.insert(), rows)
    db.session.commit()
    end = start + 120 * 60
    assert repair.suggested(device, 0)["a_max"] == 125.0
    res = repair.scan(device, 0, start, end)
    assert res["n_points"] == 1 and res["points"][0]["ts"] == start + 30 * 60 and "195" in res["points"][0]["why"]
    assert len(res["resets"]) == 1 and 0.05 < res["resets"][0]["est_kwh"] < 0.2
    out = repair.apply(device, 0, start, end)
    assert out["points_removed"] == 1
    bad = Measurement.query.filter_by(device_fk=device.id, seq=31).one()
    assert bad.a is None and bad.w is None and bad.pf is None and bad.v == 230.0   # only that reading's values
    assert Measurement.query.filter(Measurement.device_fk == device.id, Measurement.a.is_(None)).count() == 1
    es = [r.e for r in Measurement.query.filter_by(device_fk=device.id).order_by(Measurement.ts)]
    assert all(es[i + 1] >= es[i] for i in range(len(es) - 1))                    # continuous again
    assert abs(energy_kwh(es) - (es[-1] - es[0])) < 1e-6 and 41.0 < es[-1] < 42.0


def test_repair_limits_can_be_changed(app, device):
    from app.services import repair
    device.caps = dict(device.caps or {}, ratings=[100])
    start = 1_700_000_000
    rows = [dict(device_fk=device.id, ch=0, gen=1, seq=k + 1, ts=start + k * 60, ms=None, v=230.0, a=a, w=a * 200, pf=0.9, hz=50.0,
                 e=None, time_estimated=False) for k, a in enumerate([2.0, 150.0, 3000.0, 2.0])]
    db.session.execute(Measurement.__table__.insert(), rows)
    db.session.commit()
    end = start + 600
    assert repair.scan(device, 0, start, end)["n_points"] == 2                       # suggested: above 125 A
    assert repair.scan(device, 0, start, end, {"a_max": 2000, "w_max": 0})["n_points"] == 1   # admin: only above 2000 A
    assert repair.scan(device, 0, start, end, {"a_max": 0, "w_max": 0})["n_points"] == 0       # checks off
    repair.apply(device, 0, start, end, limits={"a_max": 2000, "w_max": 0})
    assert [r.a for r in Measurement.query.filter_by(device_fk=device.id).order_by(Measurement.ts)] == [2.0, 150.0, None, 2.0]
