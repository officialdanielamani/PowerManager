from flask import Blueprint, jsonify, render_template, request, url_for
from flask_login import current_user, login_required

from ..extensions import db
from ..models import Device, Incident, Notification, Session, now
from ..services import access, auxcfg, devconfig, hub, mesh, nextsession, notify, sessmerge, settings, tare as tare_svc, userprefs

bp = Blueprint("main", __name__)


@bp.get("/healthz")
def healthz():
    return jsonify(ok=True)


def meter_summary(d, show_price=None, user=None):
    """Data for a dashboard card / live update (shared with meters.live). A viewer limited to some
    channels of a multi-channel meter only gets those channels (and no whole-meter kWh / cost)."""
    user = user if user is not None else current_user
    allowed = access.allowed_channels(user, d)
    st = d.last_state or {}
    sess = st.get("sess") or {}
    reading = d.last_reading or {}
    chans = reading.get("ch") or []
    if allowed is not None:
        chans = [c for c in chans if c.get("i", 0) in allowed]
    w_total = sum((c.get("w") or 0) for c in chans) if chans else None
    relays = st.get("relay") or []
    open_inc = Incident.query.filter_by(device_fk=d.id, ended_at=None).all()
    ongoing = [i.type for i in open_inc]
    board_names = next(((i.detail or {}).get("boards") for i in open_inc if i.type == "board"), None)
    if d.disabled_at:
        status = "disabled"
    elif st.get("tripped"):
        status = "tripped"
    else:
        status = sess.get("status") or "unknown"
        if status == "ended":  # session ended by the voltage or tamper protection
            status = "ended_" + str(sess.get("end_reason") or "")
        if status == "active" and sess.get("over"):
            status = "over"  # kWh limit passed but "End session when kWh limit is reached" is off
        if sess and not sess.get("sid"):
            status = "none"  # paired, the first session is started with Renew
    # Current session for the timer: start from the meter, end from our session record.
    cur = None
    if isinstance(sess.get("sid"), int):
        cur = Session.query.filter_by(device_fk=d.id, gen=d.pair_gen, sid=sess["sid"]).first()
    sess_start = sess.get("start") or (cur.started_at if cur else None)
    if show_price is None:
        show_price = access.can_price(user)
    currency, price = settings.price(d)
    kwh_now = sess.get("kwh")
    if cur is not None and cur.price_per_kwh is not None:
        currency, price = cur.currency or "", cur.price_per_kwh
    cost = round(float(kwh_now) * price, 4) if show_price and price is not None and kwh_now is not None else None
    sess_end = cur.ended_at if cur and cur.ended_at else None
    # Tared view (own consumption subtracted); raw values stay in the normal fields.
    if d.is_mc:  # per channel (independent of each other); the whole-meter tare is their sum
        seen = [i for i in range(devconfig.channel_count(d)) if allowed is None or i in allowed]
        tare = tare_svc.total(d, seen)
        chans_t = [tare_svc.reading(c, tare_svc.offsets(d, c.get("i", 0))) for c in chans]
    else:
        tare = tare_svc.offsets(d)
        chans_t = [tare_svc.reading(c, tare) for c in chans]
    w_t = sum((c.get("w") or 0) for c in chans_t) if chans_t else None
    kwh_t = None
    if tare and sess.get("kwh_t") is not None:
        kwh_t = round(float(sess["kwh_t"]), 4)  # the meter's own tared value, used for its limit
    elif kwh_now is not None:
        secs = ((sess_end or now()) - sess_start) if sess_start else 0
        kwh_t = round(tare_svc.kwh(float(kwh_now), secs, tare), 4)
    cost_t = round(kwh_t * price, 4) if show_price and price is not None and kwh_t is not None else None
    rev = sorted(int(k) for k, v in (st.get("clamp_rev") or {}).items()
                 if v.get("flag") and (allowed is None or int(k) in allowed))
    tvals = reading.get("t") or []
    out = {
        "temps": [{"name": f"T{i + 1}", "c": c,
                   "rh": (reading.get("rh") or [])[i] if i < len(reading.get("rh") or []) else None}
                  for i, c in enumerate(tvals)],
        "temps_at": settings.fmt_ts(reading.get("t_ts")) if reading.get("t_ts") else None,
        "temp_high": bool(st.get("temp_high")),
        "clamp_rev": [d.channel_name(i) if d.is_mc else "" for i in rev],  # channels with a reversed clamp
        "clamp_rev_idx": rev,
        "tare": {"a": tare[0], "w": tare[1]} if tare else None,
        "reading_tared": chans_t,
        "w_tared": round(w_t, 1) if w_t is not None else None,
        "kwh_tared": kwh_t,
        "cost_tared": settings.money(cost_t, currency) if cost_t is not None else None,
        "id": d.id,
        "device_id": d.device_id,
        "kind": d.kind,                 # "ac" / "dc"
        "system": d.type_info["system"],      # AC-1P / AC-3P / DC (services/devicetype.py)
        "type_label": d.type_info["label"],   # "Meter · AC-1P · RB-AMP · 4 ch"
        "sensor": d.sensor_name,
        "name": d.name,
        "info": d.info,
        "online": hub.is_online(d.id),
        "wifi_rssi": ((d.last_state or {}).get("wifi") or {}).get("rssi") if hub.is_online(d.id) else None,
        "last_seen": settings.fmt_ts(d.last_seen_at),
        "relay_on": bool(relays and relays[0].get("on")),
        "relay_block": relays[0].get("block") if relays else None,
        "w": round(w_total, 1) if w_total is not None else None,
        "reading": chans,
        "reading_at": settings.fmt_ts(reading.get("ts")),
        "kwh": sess.get("kwh"),
        "kwh_max": round(float(sess["max"]), 4) if isinstance(sess.get("max"), (int, float)) else sess.get("max"),
        "status": status,
        "next_reset": settings.fmt_ts(sess.get("next_reset"), with_seconds=False) if sess.get("next_reset") else None,
        "next_reset_ts": sess.get("next_reset"),
        "sess_start_ts": sess_start,
        "sess_start": settings.fmt_ts(sess_start) if sess_start else None,
        "sess_end_ts": sess_end,
        "sess_mode": (d.cfg or {}).get("sess_mode", "none"),
        "server_time": now(),
        "reading_ts": reading.get("ts"),
        "reading_err": reading.get("err"),  # no channel data in the latest telemetry: no_reply / bad / no_ac
        "reading_ok_at": settings.fmt_ts(reading.get("last_ok_ts")) if reading.get("last_ok_ts") else None,
        "sess_ended": bool(sess_end) or sess.get("status") in ("expired", "ended") or bool(sess.get("ended")),
        "block": relays[0].get("block") if relays else None,
        "disabled": bool(d.disabled_at),
        "via": mesh.via_name(d),  # gateway name when connected through the mesh
        "cost": settings.money(cost, currency) if cost is not None else None,
        "synced": d.synced,
        "ongoing": [i for i in ongoing if i != "offline"],
        "board_names": (board_names or "").replace(", ", ","),
        "session_desc": devconfig.describe_session(d.cfg or {}),
        "next_at_local": (nextsession.when_text((d.cfg or {}).get("next"))
                          if (d.cfg or {}).get("next") and not (d.is_mc and d.mc_mode == "independent") else None),
        "auto": bool((d.cfg or {}).get("auto")),
    }
    out["aux"] = _aux_summary(d, st) if allowed is None else []
    if d.is_mc:
        out.update(_mc_summary(d, out, show_price, allowed))
        if allowed is not None and d.mc_mode != "independent":  # whole-meter session totals: hidden
            out.update({"kwh": None, "kwh_max": None, "kwh_tared": None, "cost": None, "cost_tared": None})
    return out


def _relay_label(d, number):
    """"Board B relay 3" from the meter's hardware profile (else "relay N")."""
    from ..services import hwprofile
    if not isinstance(number, int):
        return ""
    prof = d.hw_current if (d.hw_current or {}).get("relays") else {}
    return hwprofile.relay_label(prof, number)


def _aux_summary(d, st):
    """AUX relays (both firmwares): live state from the meter + name / automation from the config."""
    conf = (d.cfg or {}).get("aux") or []
    out = []
    for a in st.get("aux") or []:
        if not isinstance(a, dict) or not isinstance(a.get("i"), int):
            continue
        c = conf[a["i"]] if a["i"] < len(conf) else {}
        if c.get("hide"):   # "Hide" in the AUX configuration: not shown on the Info page
            continue
        mode = a.get("mode") or c.get("mode") or "manual"
        out.append({"i": a["i"], "relay": a.get("relay"), "relay_label": _relay_label(d, a.get("relay")), "on": bool(a.get("on")),
                    "name": f"AUX{a['i'] + 1}" + (f" {c.get('name')}" if c.get("name") else ""),
                    "mode": mode, "override": bool(a.get("override")),
                    "can_override": mode == "manual" or bool(c.get("override", a.get("can_override"))),
                    "desc": auxcfg.describe(c, d, live=True) if c else "", "hyst": auxcfg.hysteresis_notes(c)})
    return out


def _mc_summary(d, base, show_price, allowed=None):
    """Multi-channel meter: one entry per channel (reading, relay, and in independent mode its session)."""
    st = d.last_state or {}
    cfg = d.cfg or {}
    ccfg = cfg.get("ch") or []
    indep = d.mc_mode == "independent"
    readings = {c.get("i"): c for c in (d.last_reading or {}).get("ch") or []}
    relays = {r.get("i"): r for r in st.get("relay") or []}
    sessions = {s.get("ch"): s for s in st.get("sessions") or []} if indep else {}
    shown_sid = sessmerge.shown(d)
    t = now()
    channels, totals, costs, maxes = [], 0.0, [], []
    totals_t, costs_t = 0.0, []
    for i in range(devconfig.channel_count(d)):
        if allowed is not None and i not in allowed:
            continue
        rd, rl = readings.get(i) or {}, relays.get(i) or {}
        tr = tare_svc.offsets(d, i)  # this channel's tare (independent of the other channels)
        c = {"i": i, "name": d.channel_name(i), "label": (ccfg[i].get("name") if i < len(ccfg) else "") or "",
             "w": rd.get("w"), "a": rd.get("a"), "pf": rd.get("pf"), "e": rd.get("e"),
             "relay_on": bool(rl.get("on")), "relay_block": rl.get("block"), "tripped": bool(rl.get("tripped")),
             "amp_max": (ccfg[i].get("amp_max") if i < len(ccfg) else 0) or 0,
             "disabled": bool(ccfg[i].get("disabled")) if i < len(ccfg) else False,
             "relay_sched": auxcfg.describe_channel_sched(ccfg[i].get("rsched")) if i < len(ccfg) else "",
             "next_at": ((ccfg[i].get("next") or {}).get("at") if i < len(ccfg) else None),
             "next_at_local": nextsession.when_text(ccfg[i].get("next")) if i < len(ccfg) and (ccfg[i].get("next") or {}).get("at") else None,
             "next_on_end": bool(i < len(ccfg) and (ccfg[i].get("next") or {}).get("on_end")),
             "reversed": bool(((st.get("clamp_rev") or {}).get(str(i)) or {}).get("flag")),
             "tare": {"a": tr[0], "w": tr[1]} if tr else None,
             "a_tared": round(tare_svc.amps(rd.get("a"), tr), 3) if tr and rd.get("a") is not None else rd.get("a"),
             "w_tared": round(tare_svc.watts(rd.get("w"), tr), 1) if tr and rd.get("w") is not None else rd.get("w")}
        if indep:
            ss = sessions.get(i) or {}
            rec = None
            if isinstance(ss.get("sid"), int) and ss["sid"] > 0:
                rec = Session.query.filter_by(device_fk=d.id, gen=d.pair_gen, sid=ss["sid"]).first()
            status = ss.get("status") or ("none" if not ss.get("sid") else "unknown")
            if status == "ended":
                status = "ended_" + str(ss.get("end_reason") or "")
            if status == "active" and ss.get("over"):
                status = "over"
            if not ss.get("sid"):
                status = "none"
            kwh = ss.get("kwh")
            cur, price = settings.price(d)
            if rec is not None and rec.price_per_kwh is not None:
                cur, price = rec.currency or "", rec.price_per_kwh
            cost = round(float(kwh) * price, 4) if show_price and price is not None and kwh is not None else None
            start = (rec.started_at if rec and rec.started_at else ss.get("start"))  # a merged session starts with the earlier one
            secs = ((rec.ended_at if rec and rec.ended_at else t) - start) if start else 0
            kwh_t = None
            if kwh is not None:  # the meter's own tared value (its limit) wins, else computed from the tare
                kwh_t = round(float(ss["kwh_t"]), 4) if tr and ss.get("kwh_t") is not None else round(tare_svc.kwh(float(kwh), secs, tr), 4)
            cost_t = round(kwh_t * price, 4) if show_price and price is not None and kwh_t is not None else None
            c.update({"sid": shown_sid(ss.get("sid")), "status": status, "kwh": kwh, "kwh_max": ss.get("max") or 0,
                      "kwh_tared": kwh_t, "cost_tared": settings.money(cost_t, cur) if cost_t is not None else None,
                      "cost": settings.money(cost, cur) if cost is not None else None,
                      "sess_start_ts": start, "sess_start": settings.fmt_ts(start) if start else None,
                      "sess_end_ts": rec.ended_at if rec and rec.ended_at else None,
                      "next_reset": settings.fmt_ts(ss.get("next_reset"), with_seconds=False) if ss.get("next_reset") else None,
                      "next_reset_ts": ss.get("next_reset"),
                      "sess_mode": (ccfg[i].get("sess_mode") if i < len(ccfg) else "none") or "none",
                      "sess_ended": status not in ("active", "over"),
                      "session_desc": devconfig.describe_session(ccfg[i] if i < len(ccfg) else {})})
            if kwh is not None:
                totals += float(kwh)
                totals_t += kwh_t if kwh_t is not None else float(kwh)
                if cost_t is not None:
                    costs_t.append((cost_t, cur))
            if cost is not None:
                costs.append((cost, cur))
            maxes.append(float(ss.get("max") or 0))
        channels.append(c)
    out = {"mc": True, "mode": d.mc_mode, "channels": channels, "drdy": bool(cfg.get("drdy")),
           "limited": allowed is not None,
           "relay_on": any(c["relay_on"] for c in channels)}
    if indep:
        statuses = {c["status"] for c in channels}
        out.update({
            "status": "active" if statuses <= {"active"} else ("independent_mixed" if "active" in statuses else
                                                              next(iter(statuses)) if len(statuses) == 1 else "independent_mixed"),
            "kwh": round(totals, 4), "kwh_tared": round(totals_t, 4),
            "cost_tared": settings.money(sum(c for c, _ in costs_t), costs_t[0][1]) if costs_t else None,
            "kwh_max": round(sum(maxes), 4) if maxes and all(m > 0 for m in maxes) else 0,
            "cost": settings.money(sum(c for c, _ in costs), costs[0][1]) if costs else None,
            "sess_start": None, "next_reset": None, "session_desc": "Per channel (independent)",
        })
    return out


@bp.get("/")
@login_required
def dashboard():
    devices = access.visible_devices(current_user).all()
    removed = access.visible_devices(current_user, removed=True).all()
    return render_template("dashboard.html", meters=[meter_summary(d) for d in devices],
                           removed=removed)


@bp.get("/api/ui/meters")
@login_required
def meters_json():
    devices = access.visible_devices(current_user).all()
    return jsonify(meters=[meter_summary(d) for d in devices])


@bp.get("/notifications")
@login_required
def notifications():
    """Own notifications. Filter and sort are saved per user: a request that carries them stores them, otherwise the saved ones are used."""
    view = userprefs.get(current_user, "notif_view", userprefs.VIEW_DEFAULT)
    args = request.args
    if "reset" in args:
        view = dict(userprefs.VIEW_DEFAULT)
        userprefs.put(current_user, "notif_view", view)
        db.session.commit()
    elif any(k in args for k in ("status", "meter", "type", "sort")):
        st, so = args.get("status", "all"), args.get("sort", "new")
        view = {"status": st if st in userprefs.STATUSES else "all", "meter": args.get("meter", 0, type=int) or 0,
                "type": (args.get("type") or "")[:20], "sort": so if so in userprefs.SORTS else "new"}
        userprefs.put(current_user, "notif_view", view)
        db.session.commit()
    mine = notify.own(current_user)
    names = {d.id: d.name for d in Device.query.all()}
    meters = sorted({n.device_fk for n in mine.with_entities(Notification.device_fk).distinct() if n.device_fk}, key=lambda i: (names.get(i) or "").lower())
    present = sorted({r[0] for r in mine.with_entities(Notification.type).distinct()})
    q = mine
    if view["status"] == "unread":
        q = q.filter(Notification.read.is_(False))
    elif view["status"] == "read":
        q = q.filter(Notification.read.is_(True))
    if view["meter"]:
        q = q.filter(Notification.device_fk == view["meter"])
    if view["type"]:
        q = q.filter(Notification.type == view["type"])
    order = {"new": [Notification.ts.desc()], "old": [Notification.ts.asc()],
             "unread": [Notification.read.asc(), Notification.ts.desc()],
             "meter": [Notification.device_fk.asc(), Notification.ts.desc()]}[view["sort"]]
    page = request.args.get("page", 1, type=int)
    pagination = q.order_by(*order, Notification.id.desc()).paginate(page=page, per_page=50, error_out=False)
    c = userprefs.cleanup(current_user)
    keep = [f"unread {c['del_unread_days']} days" if c["del_unread"] else "", f"read {c['del_read_days']} days" if c["del_read"] else ""]
    return render_template("notifications.html", pagination=pagination, names=names, view=view,
                           filter_meters=[(i, names.get(i, "?")) for i in meters],
                           filter_types=[(t, devconfig.NOTIFY_LABELS.get(t, t)) for t in present],
                           cleanup_note=" · ".join(f"auto-deleted: {k}" for k in keep if k) or "kept until deleted",
                           filtered=view != userprefs.VIEW_DEFAULT)


@bp.get("/api/ui/notifications/feed")
@login_required
def notifications_feed():
    """New notifications for the browser notifications of this user (Settings -> Notifications -> Web Notification): everything
    after the id the browser has seen (at most 10, oldest first). Without ?after only the newest id is returned."""
    mine = notify.own(current_user)
    last = mine.with_entities(db.func.max(Notification.id)).scalar() or 0
    after = request.args.get("after", type=int)
    items = []
    if after is not None:
        names = {d.id: d.name for d in Device.query.all()}
        for n in mine.filter(Notification.id > after).order_by(Notification.id.asc()).limit(10):
            items.append({"id": n.id, "type": devconfig.NOTIFY_LABELS.get(n.type, n.type), "message": n.message,
                          "meter": names.get(n.device_fk, ""), "ts": n.ts})
    unread = mine.filter(Notification.read.is_(False)).count()
    if len(items) == 10:   # more waiting: the next poll fetches the rest
        last = items[-1]["id"]
    return jsonify(last=last, unread=unread, items=items, url=url_for("main.notifications"))


@bp.post("/notifications/delete")
@login_required
def notifications_delete():
    """Delete selected (ids) or all of the current user's notifications."""
    body = request.get_json(silent=True) or {}
    q = Notification.query.filter_by(user_fk=current_user.id)
    if not body.get("all"):
        ids = [int(i) for i in body.get("ids", []) if str(i).isdigit()]
        q = q.filter(Notification.id.in_(ids or [-1]))
    n = q.delete(synchronize_session=False)
    db.session.commit()
    return jsonify(ok=True, deleted=n, message=f"Deleted {n} notification(s)")


@bp.post("/notifications/read-all")
@login_required
def notifications_read_all():
    Notification.query.filter_by(user_fk=current_user.id, read=False).update({"read": True})
    db.session.commit()
    return jsonify(ok=True)


@bp.get("/firmware")
@login_required
def firmware():
    if not current_user.is_staff:
        from flask import abort
        abort(403)
    outdated = sum(1 for d in access.visible_devices(current_user) if devconfig.fw_outdated(d))
    from ..models import Firmware
    return render_template("firmware.html", outdated=outdated, min_fw=".".join(map(str, devconfig.MIN_FW)),
                           items=Firmware.query.order_by(Firmware.title, Firmware.id.desc()).all())


@bp.get("/firmware/config")
@login_required
def firmware_config_page():
    if not current_user.is_staff:
        from flask import abort
        abort(403)
    from ..services import cfggen
    meter = request.args.get("meter")
    # meters whose hardware profile is known: the form can start from it
    known = [d for d in access.managed_devices(current_user).all() if not d.removed_at]
    return render_template("firmware_config.html", gen=cfggen, meter=meter if meter in cfggen.METERS else "rbamp",
                           known_meters=known)


@bp.post("/firmware/config")
@login_required
def firmware_config():
    """config.h generator: the chosen hardware -> the firmware's config.h as text."""
    if not current_user.is_staff:
        from flask import abort
        abort(403)
    from ..services import cfggen
    text, errors, notes = cfggen.generate(request.get_json(silent=True) or {})
    return jsonify(ok=text is not None, text=text, errors=errors, notes=notes)
