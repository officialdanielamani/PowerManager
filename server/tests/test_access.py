from app.extensions import db
from app.models import Device, Notification, NotificationRule, User
from app.routes.device_api import ensure_device_defaults
from app.services import ingest, settings

from .conftest import ADMIN_PW, FakeConn

VPW = "Vi3wer!Passw0rd"


def _meter(name, device_id):
    d = Device(device_id=device_id, name=name, caps={"channels": 1}, cfg={}, pair_gen=1)
    db.session.add(d)
    db.session.flush()
    ensure_device_defaults(d, reset=True)
    db.session.commit()
    return d.id


def _viewer(admin, name, meters=(), view_all=False):
    data = {"what": "add", "username": name, "password": VPW, "confirm": VPW,
            "meters": [str(m) for m in meters]}
    if view_all:
        data["view_all"] = "on"
    assert admin.post("/settings/users", data=data).status_code == 302


def _login(app, name, pw=VPW):
    c = app.test_client()
    c.post("/login", data={"username": name, "password": pw})
    return c


def test_viewer_sees_only_linked_meters(app, admin):
    with app.app_context():
        a, b = _meter("Dryer A", "AAAA1111"), _meter("Washer B", "BBBB2222")
    _viewer(admin, "tenant1", [a])
    _viewer(admin, "boss2", view_all=True)
    t = _login(app, "tenant1")
    names = [m["name"] for m in t.get("/api/ui/meters").get_json()["meters"]]
    assert names == ["Dryer A"]
    assert t.get(f"/meters/{a}").status_code == 200
    for path in (f"/meters/{b}", f"/meters/{b}/live", f"/meters/{b}/history", f"/meters/{b}/export.csv",
                 f"/meters/{b}/notifications"):
        assert t.get(path).status_code == 404, path
    assert t.get(f"/meters/{a}/configure").status_code == 403
    boss = _login(app, "boss2")
    assert len(boss.get("/api/ui/meters").get_json()["meters"]) == 2


def test_link_from_meter_configuration(app, admin):
    with app.app_context():
        a = _meter("Dryer A", "AAAA1111")
    _viewer(admin, "tenant1")
    with app.app_context():
        uid = User.query.filter_by(username="tenant1").one().id
    form = {"name": "Dryer A", "info": "", "report_s": "60", "sess_mode": "none", "kwh_max_0": "0",
            "amp_max_0": "0", "daily_at": "00:00", "viewers": [str(uid)]}
    admin.post(f"/meters/{a}/configure", data=form)
    t = _login(app, "tenant1")
    assert t.get(f"/meters/{a}").status_code == 200


def test_notifications_are_per_user(app, admin):
    with app.app_context():
        a = _meter("Dryer A", "AAAA1111")
    _viewer(admin, "tenant1", [a])
    # admin: only panel open + no voltage; viewer: everything
    admin.post(f"/meters/{a}/notifications", data={"notify_panel_open": "on", "notify_no_voltage": "on",
                                                    "notify_disconnected_min": "5"})
    t = _login(app, "tenant1")
    all_on = {f"notify_{k}": "on" for k in ("kwh_exceeded", "session_renew", "max_amp", "panel_open",
                                             "no_voltage", "disconnected", "reconnected")}
    t.post(f"/meters/{a}/notifications", data={**all_on, "notify_disconnected_min": "5"})
    with app.app_context():
        d = db.session.get(Device, a)
        conn = FakeConn()
        ingest.handle(conn, d, {"t": "evt", "seq": 1, "ts": 1790000000, "tv": 1, "e": "tamper_open"})
        ingest.handle(conn, d, {"t": "evt", "seq": 2, "ts": 1790000010, "tv": 1, "e": "quota", "kwh": 2.0})
        admin_id = User.query.filter_by(username="admin").one().id
        viewer_id = User.query.filter_by(username="tenant1").one().id
        assert {n.type for n in Notification.query.filter_by(user_fk=admin_id)} == {"panel_open"}
        assert {n.type for n in Notification.query.filter_by(user_fk=viewer_id)} == {"panel_open", "kwh_exceeded"}
    # each user only sees their own list
    assert b"Session kWh limit" in t.get("/notifications").data
    assert b"Session kWh limit" not in admin.get("/notifications").data


def test_unlinked_viewer_gets_no_notifications(app, admin):
    with app.app_context():
        a = _meter("Dryer A", "AAAA1111")
    _viewer(admin, "tenant1", [a])
    t = _login(app, "tenant1")
    t.post(f"/meters/{a}/notifications", data={"notify_panel_open": "on", "notify_disconnected_min": "5"})
    with app.app_context():
        uid = User.query.filter_by(username="tenant1").one().id
    admin.post("/settings/users", data={"what": "access", "user_id": uid})  # unlink everything
    with app.app_context():
        assert NotificationRule.query.filter_by(user_fk=uid).count() == 0
        d = db.session.get(Device, a)
        ingest.handle(FakeConn(), d, {"t": "evt", "seq": 1, "ts": 1790000000, "tv": 1, "e": "tamper_open"})
        assert Notification.query.filter_by(user_fk=uid).count() == 0


def test_viewer_lockout_and_unlock(app, admin):
    _viewer(admin, "tenant1")
    with app.app_context():
        settings.set_many({"login_max_attempts": "3", "login_lock_minutes": "0"})
    c = app.test_client()
    for _ in range(3):
        c.post("/login", data={"username": "tenant1", "password": "wrong"})
    r = c.post("/login", data={"username": "tenant1", "password": VPW})
    assert b"locked" in r.data
    with app.app_context():
        u = User.query.filter_by(username="tenant1").one()
        assert u.locked_until == -1
        uid = u.id
    admin.post("/settings/users", data={"what": "unlock", "user_id": uid})
    r = c.post("/login", data={"username": "tenant1", "password": VPW})
    assert r.status_code == 302


def test_admin_is_never_locked(app, admin):
    with app.app_context():
        settings.set_many({"login_max_attempts": "2"})
    c = app.test_client()
    for _ in range(4):
        c.post("/login", data={"username": "admin", "password": "wrong"})
    assert c.post("/login", data={"username": "admin", "password": ADMIN_PW}).status_code == 302


def test_bulk_disable_all_logs_viewers_out(app, admin):
    _viewer(admin, "tenant1")
    _viewer(admin, "tenant2")
    t = _login(app, "tenant1")
    assert t.get("/").status_code == 200
    admin.post("/settings/users", data={"what": "bulk", "scope": "all", "action": "disable"})
    assert t.get("/").status_code == 302
    with app.app_context():
        assert User.query.filter_by(role="viewer", is_enabled=True).count() == 0
        assert User.query.filter_by(role="admin", is_enabled=True).count() == 1


def test_out_of_range_readings_are_dropped(app):
    with app.app_context():
        a = _meter("Dryer A", "AAAA1111")
        d = db.session.get(Device, a)
        ingest.handle(FakeConn(), d, {"t": "tel", "items": [
            {"seq": 1, "ts": 1790000000, "tv": 1, "ch": [{"i": 0, "v": 9999, "a": 5, "w": 1150, "pf": 3, "e": 1}]}]})
        from app.models import Measurement
        m = Measurement.query.one()
        assert m.v is None and m.pf is None and m.a == 5


def test_csv_and_price_permissions(app, admin):
    with app.app_context():
        a = _meter("Dryer A", "AAAA1111")
        d = db.session.get(Device, a)
        d.currency, d.price_per_kwh = "MYR", 0.21
        d.last_state = {"sess": {"sid": 1, "kwh": 10.0, "status": "active"}}
        db.session.commit()
    _viewer(admin, "tenant1", [a])
    t = _login(app, "tenant1")
    assert t.get(f"/meters/{a}/export.csv").status_code == 403
    assert t.get(f"/meters/{a}/incidents.csv").status_code == 403
    assert t.get(f"/meters/{a}/live").get_json()["cost"] is None
    page = t.get(f"/meters/{a}").data
    assert b"Export CSV" not in page and b"Session cost" not in page
    assert admin.get(f"/meters/{a}/live").get_json()["cost"] == "MYR 2.10"  # admin always
    with app.app_context():
        uid = User.query.filter_by(username="tenant1").one().id
    admin.post("/settings/users", data={"what": "access", "user_id": uid, "meters": [str(a)],
                                        "can_csv": "on", "show_price": "on"})
    assert t.get(f"/meters/{a}/export.csv").status_code == 200
    assert t.get(f"/meters/{a}/live").get_json()["cost"] == "MYR 2.10"


def test_notifications_of_a_meter_the_user_cannot_see_are_hidden(app, admin):
    """A notification of a meter the account has no access to (lost since, e.g. the owner changed) is not listed, not counted,
    and its meter name is not offered in the filter."""
    with app.app_context():
        a, b = _meter("Dryer A", "AAAA1111"), _meter("Secret JPM", "JPMEZR8Q")
    _viewer(admin, "tenant1", [a])
    with app.app_context():
        u = User.query.filter_by(username="tenant1").one()
        db.session.add_all([Notification(device_fk=a, user_fk=u.id, type="meter_status", message="[Dryer A] hello"),
                            Notification(device_fk=b, user_fk=u.id, type="meter_status", message="[Secret JPM] removed")])
        db.session.commit()
    t = _login(app, "tenant1")
    html = t.get("/notifications").get_data(as_text=True)
    assert "Dryer A" in html and "Secret JPM" not in html and "JPMEZR8Q" not in html
    assert 'badge' not in html or ">2<" not in html
    # new ones: a meter the account cannot see never creates one (also for the default-on "meter removed")
    with app.app_context():
        from app.services import notify
        dev = db.session.get(Device, b)
        before = Notification.query.filter_by(user_fk=User.query.filter_by(username="tenant1").one().id).count()
        notify.notify(dev, "meter_status", "Meter removed by admin")
        db.session.commit()
        assert Notification.query.filter_by(user_fk=User.query.filter_by(username="tenant1").one().id).count() == before
    # admin sees every notification of its own
    with app.app_context():
        adm = User.query.filter_by(role="admin").first()
        db.session.add(Notification(device_fk=b, user_fk=adm.id, type="meter_status", message="[Secret JPM] x"))
        db.session.commit()
    assert "Secret JPM" in admin.get("/notifications").get_data(as_text=True)


def test_history_full_view_page_and_buttons(app, admin):
    """Historical data: [Full View] [Download Graph] and [Reset Option] [Save Option] on the Meter page; the Full View page is the same card."""
    with app.app_context():
        a, b = _meter("Dryer A", "AAAA1111"), _meter("Secret B", "BBBB2222")
    _viewer(admin, "tenant1", [a])
    html = admin.get(f"/meters/{a}").get_data(as_text=True)
    for text in ("Full View", "Download Graph", "Reset Option", "Save Option", "Export CSV"):
        assert text in html
    assert html.index("Full View") < html.index("Download Graph") < html.index("Export CSV")
    assert "Delete data" not in html and "Repair data" not in html     # on the Meter page they are in the Full View only
    full = admin.get(f"/meters/{a}/history/view")
    assert full.status_code == 200
    page = full.get_data(as_text=True)
    for text in ("Pick two points", "Colours", "Show / hide", "Download Graph", "Reset Option", "Save Option", "history.js", "html2canvas"):
        assert text in page
    assert "Full View" not in page and "Delete data..." not in page and "Delete data…" in page   # a manager (admin) can delete / repair here
    for text in ("Relays", "Relay (Channel)", "Relay (AUX)"):
        assert text in page
    t = _login(app, "tenant1")
    tp = t.get(f"/meters/{a}/history/view")
    assert tp.status_code == 200 and b"Delete data" not in tp.data and b"Repair data" not in tp.data   # a viewer has no management buttons
    assert t.get(f"/meters/{b}/history/view").status_code == 404      # not their meter


def test_history_channel_picker_shows_the_channel_names(app, admin):
    with app.app_context():
        a = _meter("Panel", "PANEL001")
        d = db.session.get(Device, a)
        d.caps = {"channels": 2, "mc": True, "kind": "ac"}
        d.cfg = {"mode": "shared", "ch": [{"name": "Kitchen"}, {}]}
        from app.models import Channel
        d.channels = [Channel(idx=0, label="CH1"), Channel(idx=1, label="CH2")]
        db.session.commit()
    html = admin.get(f"/meters/{a}").get_data(as_text=True)
    assert "CH1 Kitchen</label>" in html and "CH2</label>" in html


def test_web_notification_settings_and_feed(app, admin):
    with app.app_context():
        a = _meter("Dryer A", "AAAA1111")
    _viewer(admin, "tenant9", [a])
    t = _login(app, "tenant9")
    # every user has the Notifications tab with Web Notification; "My notifications" is no longer on the Account tab
    page = t.get("/settings/?tab=notifications").get_data(as_text=True)
    assert "Web Notification" in page and "webNotifToggle" in page and "Automatically delete unread" in page
    assert "Bot token" not in page
    acct = t.get("/settings/?tab=account").get_data(as_text=True)
    assert "My notifications" not in acct and "Automatically delete unread" not in acct
    admin_page = admin.get("/settings/?tab=notifications").get_data(as_text=True)
    assert "Web Notification" in admin_page and "Bot token" in admin_page
    r = t.post("/settings/account/notifications", data={"del_unread_days": "30", "del_read_days": "2"})
    assert r.status_code == 302 and "tab=notifications" in r.headers["Location"]
    # feed: without ?after only the newest id; with it the newer notifications of this user only
    with app.app_context():
        u = User.query.filter_by(username="tenant9").one()
        db.session.add(Notification(device_fk=a, user_fk=u.id, type="meter_status", message="[Dryer A] hello"))
        db.session.commit()
    j = t.get("/api/ui/notifications/feed").get_json()
    assert j["items"] == [] and j["last"] >= 1 and j["unread"] == 1
    first = j["last"]
    assert t.get(f"/api/ui/notifications/feed?after={first}").get_json()["items"] == []
    items = t.get(f"/api/ui/notifications/feed?after={first - 1}").get_json()["items"]
    assert len(items) == 1 and items[0]["message"] == "[Dryer A] hello" and items[0]["meter"] == "Dryer A"
    assert admin.get("/api/ui/notifications/feed?after=0").get_json()["items"] == []   # another user's notification is not in it
    assert app.test_client().get("/api/ui/notifications/feed").status_code in (302, 401)


def test_dashboard_offline_card_is_grey_and_has_get_data_button(app, admin):
    with app.app_context():
        _meter("Quiet", "QQQQ0001")
    page = admin.get("/").get_data(as_text=True)
    assert "pm-offline" in page and "data-getnow" in page
