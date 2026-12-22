import csv
import io
import logging
import json
import secrets
from datetime import datetime, timezone

import qrcode
import qrcode.image.svg
from flask import (Blueprint, Response, abort, flash, jsonify, redirect, render_template, request,
                   stream_with_context, url_for)
from flask_login import current_user, login_required

from ..extensions import db
from ..models import (Command, Device, Event, Incident, InfoLog, Measurement, MeterViewer, Notification,
                      NotificationRule, User,
                      PairingCode, RawMeasurement, RelayLog, Rollup, RollupDirty, Session, Temperature, WifiSample, now)
from ..services import access, auxcfg, commands, devconfig, direction, infolog, restarts, mqtt_bridge, history, hub, incidents, ingest, lifecycle, notify, relaylog, sessmerge, settings, validation
from ..services import calib as calib_svc
from ..services import nextsession
from ..services import repair as repair_svc
from ..services import tare as tare_svc
from .decorators import admin_required, staff_required
from .device_api import ensure_device_defaults
from .main import _relay_label, meter_summary

bp = Blueprint("meters", __name__, url_prefix="/meters")
log = logging.getLogger(__name__)

PAIRING_TTL_S = 600
CODE_ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"


def _device(pk, allow_removed=False):
    """Management pages: the admin (any meter) or the manager that owns it. Shared pages use
    access.device_for_current_user()."""
    return access.device_for_manager(pk, allow_removed)


# ------------------------------------------------------------------ add / pairing

def _qr_svg(payload):
    img = qrcode.make(payload, image_factory=qrcode.image.svg.SvgPathImage, box_size=12, border=2)
    return img.to_string(encoding="unicode")


@bp.get("/add")
@staff_required
def add():
    PairingCode.query.filter(PairingCode.expires_at < now() - 86400).delete()
    code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(8))
    pc = PairingCode(code=code, expires_at=now() + PAIRING_TTL_S, created_by=current_user.id)
    db.session.add(pc)
    db.session.commit()
    host, port, tls, configured = settings.public_server(request)
    payload = json.dumps({"pm": 1, "h": host, "p": port, "s": 1 if tls else 0, "c": code},
                         separators=(",", ":"))
    return render_template("meters/add.html", code=code, code_display=f"{code[:4]}-{code[4:]}",
                           host=host, port=port, tls=tls, configured=configured,
                           qr_svg=_qr_svg(payload), payload=payload, ttl=PAIRING_TTL_S,
                           expires_at=pc.expires_at)


@bp.get("/pairing/<code>/status")
@staff_required
def pairing_status(code):
    pc = db.session.get(PairingCode, code)
    if pc is None or (not current_user.is_admin and pc.created_by != current_user.id):
        return jsonify(status="unknown")
    if pc.used_at and pc.device_fk:
        return jsonify(status="paired", url=url_for("meters.configure", pk=pc.device_fk, new=1))
    if pc.expires_at < now():
        return jsonify(status="expired")
    return jsonify(status="pending", remaining=pc.expires_at - now())


# ------------------------------------------------------------------ zero & tare (docs/protocol.md §13)

def _calib_limits():
    return {"min_readings": calib_svc.MIN_READINGS, "min_secs": calib_svc.MIN_SECS,
            "zero_max_a": calib_svc.ZERO_MAX_A, "zero_max_w": calib_svc.ZERO_MAX_W}


@bp.get("/<int:pk>/calibration/status")
@staff_required
def calibration_status(pk):
    device = _device(pk)
    return jsonify(ok=True, online=hub.is_online(device.id), server_time=now(), channels=calib_svc.view(device),
                   cfg_synced=device.synced)


@bp.post("/<int:pk>/calibration/check")
@staff_required
def calibration_check(pk):
    device = _device(pk)
    body = request.get_json(silent=True) or {}
    cmd, err = calib_svc.start_check(device, body.get("ch", 0), body.get("kind"), current_user)
    if err:
        msg = {"offline": "The meter is offline: a sensor check needs a connected meter.", "bad_channel": "No such channel."}.get(err, err)
        return jsonify(ok=False, error=msg), 409
    return jsonify(ok=True)


@bp.post("/<int:pk>/calibration/apply")
@staff_required
def calibration_apply(pk):
    device = _device(pk)
    body = request.get_json(silent=True) or {}
    vals, errors = calib_svc.apply(device, body.get("ch", 0), body.get("kind"), current_user)
    if errors:
        return jsonify(ok=False, errors=errors), 400
    return jsonify(ok=True, **vals)


@bp.post("/<int:pk>/calibration/apply-all")
@staff_required
def calibration_apply_all(pk):
    """[Set Zero] / [Set Tare] for every channel whose last check is good: X of N."""
    device = _device(pk)
    body = request.get_json(silent=True) or {}
    done, total, results = calib_svc.apply_all(device, body.get("kind"), current_user)
    if not total:
        return jsonify(ok=False, errors=["Zero or Tare?"]), 400
    return jsonify(ok=True, done=done, total=total, results=results)


@bp.post("/<int:pk>/calibration/manual")
@admin_required
def calibration_manual(pk):
    """Admin: type a zero (A, W) in by hand."""
    device = _device(pk)
    body = request.get_json(silent=True) or {}
    vals, errors = calib_svc.set_manual(device, body.get("ch", 0), body.get("a"), body.get("w"), current_user)
    if errors:
        return jsonify(ok=False, errors=errors), 400
    return jsonify(ok=True, **vals)


def _raw_rows(device, ch, limit, since=None):
    q = RawMeasurement.query.filter_by(device_fk=device.id, gen=device.pair_gen)
    if ch is not None:
        q = q.filter_by(ch=ch)
    if since:
        q = q.filter(RawMeasurement.ts >= since)
    return q.order_by(RawMeasurement.ts.desc(), RawMeasurement.ch).limit(limit).all()


@bp.get("/<int:pk>/calibration/raw")
@admin_required
def calibration_raw(pk):
    """Admin: the latest pre-zero readings (A, W as the sensor gave them) next to the calibrated ones."""
    device = _device(pk)
    ch = request.args.get("ch", type=int)
    rows = _raw_rows(device, ch, min(request.args.get("limit", 200, type=int), 2000))
    return jsonify(ok=True, rows=[{"ch": r.ch, "ts": r.ts, "a": r.a, "w": r.w} for r in rows])


@bp.get("/<int:pk>/calibration/raw.csv")
@admin_required
def calibration_raw_csv(pk):
    """Admin: the pre-zero readings as CSV (last 30 days kept), with the calibrated values of the same reading."""
    import csv
    import io
    device = _device(pk)
    ch = request.args.get("ch", type=int)
    rows = _raw_rows(device, ch, 200000, now() - int(request.args.get("days", 30, type=int)) * 86400)
    cal = {}
    if rows:
        lo, hi = min(r.ts for r in rows), max(r.ts for r in rows)
        for m in Measurement.query.filter(Measurement.device_fk == device.id, Measurement.gen == device.pair_gen,
                                          Measurement.ts >= lo, Measurement.ts <= hi):
            cal[(m.ch, m.seq)] = (m.a, m.w)
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["time_utc", "unix_ts", "channel", "raw_A_before_zero", "raw_W_before_zero", "A_after_zero", "W_after_zero"])
    for r in sorted(rows, key=lambda r: (r.ts, r.ch)):
        ca, cw = cal.get((r.ch, r.seq), (None, None))
        w.writerow([datetime.fromtimestamp(r.ts, timezone.utc).strftime("%Y-%m-%d %H:%M:%S"), r.ts, r.ch + 1, r.a, r.w, ca, cw])
    return Response(out.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="raw_{device.device_id}.csv"'})


@bp.post("/<int:pk>/calibration/clear")
@staff_required
def calibration_clear(pk):
    device = _device(pk)
    body = request.get_json(silent=True) or {}
    if not calib_svc.clear(device, body.get("ch", 0), body.get("what", "all"), current_user):
        return jsonify(ok=False, errors=["No such channel"]), 400
    return jsonify(ok=True)


# ------------------------------------------------------------------ configure

@bp.post("/<int:pk>/next-session")
@staff_required
def next_session(pk):
    """Schedule Next Session of a channel or of the whole meter (Configuration): action set | clear."""
    device = _device(pk)
    body = request.get_json(silent=True) or {}
    ch = body.get("ch")
    ch = int(ch) if str(ch).isdigit() else None   # none = the whole meter (single channel / Shared mode)
    if body.get("action") == "clear":
        return jsonify(ok=True, cleared=nextsession.clear(device, ch))
    info, errors = nextsession.schedule(device, ch, body, current_user)
    if errors:
        return jsonify(ok=False, errors=errors), 400
    return jsonify(ok=True, next=info, server_time=now())


def _push_config(device):
    msg = {"t": "cfg", **devconfig.to_device(device.cfg, device.cfg_ver_wanted, device.calib)}
    return hub.send(device.id, msg) is not None


def _rules(device, user):
    """The notification page: groups of options with this user's choices. Options for hardware the meter does not have are left out
    (the page shows them disabled), channel limits only for independent multi-channel meters."""
    rules = {r.type: r for r in NotificationRule.query.filter_by(device_fk=device.id, user_fk=user.id).all()}
    caps = device.caps or {}
    have = {"tamper": bool(caps.get("tamper")), "ups": bool(caps.get("ups")), "battery": bool(caps.get("battery")),
            "temp": bool(caps.get("temp")) or bool((device.last_reading or {}).get("t"))}
    indep = device.is_mc and device.mc_mode == "independent"
    allowed = access.allowed_channels(user, device)
    chans = [(i, device.channel_name(i)) for i in range(devconfig.channel_count(device)) if allowed is None or i in allowed] if indep else []
    groups = []
    for gname, items in devconfig.NOTIFY_GROUPS:
        rows = []
        for ntype, label, opts in items:
            if opts.get("mc") and not device.is_mc:
                continue
            r = rules.get(ntype)
            on = bool(r.enabled) if r else ntype in devconfig.NOTIFY_DEFAULT_ON
            unit, lo, hi, dflt = opts.get("param", (None, 0, 0, 0))
            param = r.param if r and r.param else dflt
            needs = opts.get("needs")
            rows.append({"type": ntype, "label": label, "enabled": on, "param": param, "unit": unit, "lo": lo, "hi": hi,
                         "hhmm": f"{int(param) // 60}:{int(param) % 60:02d}" if unit == "hh:mm" else None,
                         "supported": have.get(needs, True) if needs else True,
                         "channels": chans if (opts.get("ch") and chans) else [],
                         "picked": [c for c, _n in chans] if (r is None or r.channels is None) else [int(c) for c in r.channels]})
        groups.append({"name": gname, "rows": rows})
    return groups


def _viewers():
    """View-only accounts the current user may link: admin -> all, manager -> its own."""
    return access.managed_users(current_user).filter(User.role == "viewer").order_by(User.username).all()


def _set_viewers(device, user_ids, channels=None):
    """Replace the links of `device` to the viewers the current user manages (links of other
    viewers stay). channels: {user id: [channel indexes]} (missing / empty = the whole meter)."""
    channels = channels or {}
    scope = {u.id for u in _viewers()}
    existing = {v.user_fk: v for v in MeterViewer.query.filter_by(device_fk=device.id)}
    for uid, link in existing.items():
        if uid in scope and uid not in user_ids:
            db.session.delete(link)
    for uid in user_ids:
        if uid not in scope:
            continue
        link = existing.get(uid)
        if link is None:
            link = MeterViewer(device_fk=device.id, user_fk=uid)
            db.session.add(link)
        if uid in channels:
            link.channels = channels[uid] or None
    db.session.flush()
    _drop_unseen_rules(device)


def _drop_unseen_rules(device):
    """Notification rules of users who can no longer see the meter are dropped."""
    for r in NotificationRule.query.filter_by(device_fk=device.id).all():
        u = db.session.get(User, r.user_fk)
        if u is not None and not access.can_view(u, device):
            db.session.delete(r)


def _viewer_channels(form, device):
    """Per-viewer channel selection of a multi-channel meter (Configuration -> Linked users)."""
    if not device.is_mc:
        return {}
    n = devconfig.channel_count(device)
    out = {}
    for u in _viewers():
        if form.get(f"vch_set_{u.id}") is not None:
            out[u.id] = sorted({int(x) for x in form.getlist(f"vch_{u.id}") if x.isdigit() and int(x) < n})
            if len(out[u.id]) == n:
                out[u.id] = []  # every channel = the whole meter
    return out


def _parse_price(form):
    """(currency, price or None, error) from the Configuration form."""
    currency = (form.get("currency") or "").strip().upper()
    if len(currency) > 8 or any(c in currency for c in "<>\"'&"):
        return currency, None, "Currency: up to 8 characters, e.g. MYR"
    raw = (form.get("price_per_kwh") or "").strip()
    if not raw:
        return currency, None, None
    try:
        price = float(raw)
        if not 0 <= price <= 1000:
            raise ValueError
    except ValueError:
        return currency, None, "Price per kWh must be a number between 0 and 1000, e.g. 0.25"
    return currency, round(price, 4), None


def transfer_owner(device, new_owner_id):
    """Give the meter to a manager (or back to the admin: None). Links of the old manager's viewers
    are dropped (they belong to the old manager); the admin's own viewers keep theirs."""
    old = device.owner_fk
    if old == new_owner_id:
        return False
    device.owner_fk = new_owner_id
    if old is not None:
        for link in MeterViewer.query.filter_by(device_fk=device.id).all():
            u = db.session.get(User, link.user_fk)
            if u is not None and u.manager_fk == old:
                db.session.delete(link)
    db.session.flush()
    _drop_unseen_rules(device)
    return True


@bp.route("/<int:pk>/configure", methods=["GET", "POST"])
@staff_required
def configure(pk):
    device = _device(pk)
    if device.disabled_at:
        flash("This meter is disabled (read-only). Enable it to change its configuration.", "warning")
        return redirect(url_for("meters.info", pk=pk))
    errors = []
    waiting = False
    if request.method == "POST":
        form = request.form
        name, err = validation.text(form.get("name"), "Nick Name", 1, 40)
        errors += [err] if err else []
        info, err = validation.text(form.get("info"), "Info", 0, 200)
        errors += [err] if err else []
        cfg, cfg_errors = devconfig.parse_form(form, device)
        errors += cfg_errors
        currency, price, err = _parse_price(form)
        errors += [err] if err else []
        debug_cfg, debug_errors = infolog.parse_form(form, infolog.get(device))
        errors += debug_errors
        clamp_cfg, clamp_errors = direction.parse_clamp(form, direction.clamp_cfg(device))
        errors += clamp_errors
        owner = device.owner_fk
        if current_user.is_admin and "owner" in form:
            oid = form.get("owner", type=int)
            mgr = db.session.get(User, oid) if oid else None
            if oid and (mgr is None or mgr.role != "manager"):
                errors.append("Unknown manager")
            owner = mgr.id if mgr else None
        retention = {}
        for key, label in (("sessions", "Sessions"), ("events", "Historical events"), ("data", "Historical data")):
            raw = (form.get(f"{key}_autodel_days") or "120").strip()
            if not raw.isdigit() or not 1 <= int(raw) <= 3650:
                errors.append(f"{label} auto-delete: days must be 1–3650")
            else:
                retention[key] = (form.get(f"{key}_autodel") == "on", int(raw))
        if not errors:
            infolog.save(device, debug_cfg)
            device.data_autodel, device.data_autodel_days = retention["data"]
            device.sessions_autodel, device.sessions_autodel_days = retention["sessions"]
            device.events_autodel, device.events_autodel_days = retention["events"]
            device.name, device.info = name, info
            device.currency, device.price_per_kwh = currency, price
            if "direction" in form:
                direction.save_clamp(device, clamp_cfg)
                direction.save(device, form.get("direction"))
            else:   # an older form: the checkbox "Positive watt only"
                direction.save(device, "positive" if form.get("positive_only") == "on" else "none")
            config_changed = cfg != device.cfg
            was_off = {i for i, c in enumerate((device.cfg or {}).get("ch") or []) if c.get("disabled")}
            device.cfg = cfg
            for i, c in enumerate(cfg.get("ch") or []):   # a channel was disabled / enabled: "channel status" notification
                if bool(c.get("disabled")) != (i in was_off):
                    notify.notify(device, "channel_status",
                                  f"{device.channel_name(i)} {'disabled' if c.get('disabled') else 'enabled'} by {current_user.username}", ch=i)
            if owner != device.owner_fk:
                old = db.session.get(User, device.owner_fk) if device.owner_fk else None
                transfer_owner(device, owner)
                ingest.server_event(device, "owner_changed", {"by": current_user.username,
                                                              "from": old.username if old else None,
                                                              "to": mgr.username if owner else None})
                flash(f"Meter transferred from manager {old.username} to manager {mgr.username}." if old and owner else
                      f"Manager {mgr.username} can now manage this meter." if owner else
                      f"Manager {old.username} no longer manages this meter (admin only).", "success")
            _set_viewers(device, {int(x) for x in form.getlist("viewers") if x.isdigit()},
                         _viewer_channels(form, device))
            if config_changed or not device.synced:
                if config_changed:
                    device.cfg_ver_wanted += 1
                device.cfg_error = None
                db.session.commit()
                _push_config(device)
                waiting = True
            else:
                db.session.commit()
                flash("Saved.", "success")
                return redirect(url_for("meters.configure", pk=device.id))   # stay on the configuration (same tab)
    cfg = device.cfg or devconfig.default_for(device)
    dur = int(cfg.get("dur_min", 1440))
    debug_cfg = debug_cfg if errors and request.method == "POST" else infolog.get(device)
    every_n, every_unit = infolog.split_every(debug_cfg["every_s"])
    return render_template("meters/configure.html", d=device, m=meter_summary(device), cfg=cfg, errors=errors, drdy=devconfig.drdy_info(device),
                           debug=debug_cfg, debug_every=(every_n, every_unit), direction=direction.get(device), clamp=direction.clamp_cfg(device), directions=direction.MODES, debug_days=infolog.DAYS, tz_now=settings.utc_offset_str(), debug_limits=infolog,
                           waiting=waiting, online=hub.is_online(device.id), kwh_actions=devconfig.KWH_ACTIONS,
                           protect_actions=devconfig.PROTECT_ACTIONS, kwh_action_of=devconfig.kwh_action,
                           viewers=_viewers(), linked={v.user_fk: v for v in MeterViewer.query.filter_by(device_fk=device.id)},
                           managers=access.managers() if current_user.is_admin else [],
                           aux_relays={a.get("i"): _relay_label(device, a.get("relay")) for a in (device.last_state or {}).get("aux") or []
                                       if isinstance(a, dict) and a.get("relay")},
                           n_temp=auxcfg.temp_count(device), aux_sched_max=auxcfg.SCHED_MAX, fw_old=devconfig.fw_outdated(device),
                           mqtt_meter=mqtt_bridge.meter_config(), offline_grace_s=settings.get_int(f"offline_grace_s.{device.id}", 0),
                           aux_sources=auxcfg.sources(device), aux_relay_list=auxcfg.relays(device), aux_ev_max=auxcfg.EV_MAX, aux_flags=auxcfg.FLAGS, aux_modes=auxcfg.MODES, aux_days=auxcfg.DAYS,
                           aux_cfg=auxcfg.fit(cfg.get("aux"), devconfig.aux_count(device)),
                           n_channels=devconfig.channel_count(device),
                           dur_d=dur // 1440, dur_h=(dur % 1440) // 60, dur_m=dur % 60,
                           new=request.args.get("new") == "1", amp_rating=devconfig.amp_rating(device),
                           server_time=now(),
                           calib_view=calib_svc.view(device), calib_online=hub.is_online(device.id), calib_limits=_calib_limits(),
                           form=request.form if errors else None)


@bp.post("/<int:pk>/connection")
@staff_required
def connection(pk):
    """Meter Configuration -> Connection: send new Wi-Fi details, or choose the MQTT broker of this meter."""
    device = _device(pk)
    f = request.form
    back = redirect(url_for("meters.configure", pk=pk) + "#connection")
    if f.get("what") == "offline_grace":  # server-side only: nothing is sent to the meter
        try:
            n = max(0, min(3600, int(f.get("offline_grace_s") or 0)))
        except ValueError:
            flash("Enter a number of seconds.", "danger")
            return back
        settings.set_many({f"offline_grace_s.{device.id}": n})
        flash(f"Offline event starts after {n} s without the meter." if n else "Every drop of the connection is an Offline event.", "success")
        return back
    if not (device.caps or {}).get("mqtt") and f.get("what") == "mqtt":
        flash("This meter's firmware was built without MQTT (NET_MQTT 0).", "warning")
        return back
    if f.get("what") == "wifi2":  # backup Wi-Fi: saved on the meter as it is; empty name = remove it
        ssid, pw = (f.get("ssid") or "").strip(), f.get("wifi_pass") or ""
        if f.get("remove") == "1":
            ssid, pw = "", ""
        elif not 1 <= len(ssid.encode()) <= 32:
            flash("Backup Wi-Fi name (SSID): 1–32 characters", "danger")
            return back
        elif pw and not 8 <= len(pw) <= 63:
            flash("Wi-Fi password: 8–63 characters (empty for an open network)", "danger")
            return back
        cmd, err = commands.issue(device, "set_wifi", {"slot": "backup", "ssid": ssid, "pass": pw}, current_user)
        ingest.server_event(device, "wifi_backup_requested", {"by": current_user.username, "ssid": ssid})
        net = dict(device.net or {})
        net["wifi2"] = ssid
        device.net = net
        db.session.commit()
        what = f"Backup Wi-Fi '{ssid}'" if ssid else "Removing the backup Wi-Fi"
        flash(f"{what} sent to the meter." if cmd is not None and cmd.sent_at else
              f"The meter is offline: {what[0].lower() + what[1:]} is sent when it reconnects.", "success")
        return back
    if f.get("what") == "wifi":
        ssid, pw = (f.get("ssid") or "").strip(), f.get("wifi_pass") or ""
        if not 1 <= len(ssid.encode()) <= 32:
            flash("Wi-Fi name (SSID): 1–32 characters", "danger")
        elif pw and not 8 <= len(pw) <= 63:
            flash("Wi-Fi password: 8–63 characters (empty for an open network)", "danger")
        else:
            cmd, err = commands.issue(device, "set_wifi", {"ssid": ssid, "pass": pw}, current_user)
            ingest.server_event(device, "wifi_change_requested", {"by": current_user.username, "ssid": ssid})
            db.session.commit()
            flash(f"New Wi-Fi '{ssid}' sent to the meter. It tries it for 20 s and keeps it only if it connects; "
                  "otherwise it returns to the current network. A Meter status notification tells the result."
                  if cmd is not None and cmd.sent_at else
                  f"The meter is offline: the new Wi-Fi '{ssid}' is sent when it reconnects.", "success")
        return back
    if f.get("what") == "mqtt":
        mode = f.get("mqtt_mode") if f.get("mqtt_mode") in ("server", "off", "custom") else "server"
        net = {"mqtt": mode}
        if (device.net or {}).get("wifi2"):
            net["wifi2"] = device.net["wifi2"]  # the backup Wi-Fi name is kept here too
        if mode == "custom":
            host = (f.get("host") or "").strip()
            for pre in ("wss://", "ws://", "https://", "http://"):
                host = host.removeprefix(pre)
            host = host.rstrip("/")
            port = (f.get("port") or "").strip()
            prefix = (f.get("prefix") or "").strip().strip("/")
            old = device.net or {}
            if not host or len(host) > 100 or any(c in host for c in " /?#@"):
                flash("Broker address: a host name or IP only", "danger")
                return back
            if port and (not port.isdigit() or not 1 <= int(port) <= 65535):
                flash("Port must be 1–65535 or empty", "danger")
                return back
            if prefix and (len(prefix) > 48 or any(c in prefix for c in "#+ ")):
                flash("Topic prefix: up to 48 characters, no spaces, # or +", "danger")
                return back
            tls = f.get("tls") == "on"
            path = (f.get("path") or "/").strip() or "/"
            net.update({"host": host, "port": int(port) if port else (443 if tls else 80), "tls": tls,
                        "path": path if path.startswith("/") else "/" + path, "user": (f.get("user") or "").strip()[:64],
                        # empty password = keep the one saved for this meter
                        "pass": (f.get("pass") or "")[:128] or (old.get("pass", "") if old.get("mqtt") == "custom" else ""),
                        "prefix": prefix})
        device.net = net
        db.session.commit()
        doc = mqtt_bridge.device_mqtt_doc(device)
        cmd, err = commands.issue(device, "set_mqtt", doc, current_user)
        what = {"server": "the server's broker" if doc.get("enabled") else "the WebSocket (the server has no broker set)",
                "off": "the WebSocket only", "custom": f"its own broker {net.get('host', '')}"}[mode]
        flash(f"This meter now uses {what}." + ("" if cmd is not None and cmd.sent_at else
                                                " It is offline: the change is sent when it reconnects."), "success")
        return back
    abort(400)


@bp.route("/<int:pk>/notifications", methods=["GET", "POST"])
@login_required
def notifications(pk):
    """Each account (admin or viewer) picks its own notifications for this meter."""
    device = access.device_for_current_user(pk)
    if request.method == "POST":
        form = request.form
        errors = []
        indep = device.is_mc and device.mc_mode == "independent"
        allowed = access.allowed_channels(current_user, device)
        n_ch = devconfig.channel_count(device)
        for ntype, _label, opts in [(t, l, o) for _g, items in devconfig.NOTIFY_GROUPS for t, l, o in items]:
            r = db.session.get(NotificationRule, (device.id, current_user.id, ntype))
            if r is None:
                r = NotificationRule(device_fk=device.id, user_fk=current_user.id, type=ntype)
                db.session.add(r)
            r.enabled = form.get(f"notify_{ntype}") == "on"
            if "param" in opts:
                unit, lo, hi, dflt = opts["param"]
                raw = (form.get(f"notify_{ntype}_param") or "").strip()
                try:
                    if not raw:
                        val = r.param or dflt   # not sent: keep the value
                    elif unit == "hh:mm":
                        h, m = raw.split(":")
                        val = int(h) * 60 + int(m)
                    else:
                        val = int(raw)
                    if not lo <= val <= hi:
                        raise ValueError
                except (ValueError, TypeError):
                    if r.enabled:
                        errors.append(f"{_label}: enter a value from {lo} to {hi} {unit if unit != 'hh:mm' else '(hh:mm, at least 0:01)'}")
                    val = r.param or dflt
                if val != r.param:
                    r.fired = {}   # a new threshold: the notification can be sent again
                r.param = val
            if opts.get("ch") and indep:
                picked = [int(c) for c in form.getlist(f"notify_{ntype}_ch") if str(c).isdigit() and int(c) < n_ch
                          and (allowed is None or int(c) in allowed)]
                every = [i for i in range(n_ch) if allowed is None or i in allowed]
                r.channels = None if sorted(picked) == every else sorted(picked)
        if errors:
            db.session.rollback()
            for e in errors:
                flash(e, "danger")
            return redirect(url_for("meters.notifications", pk=pk))
        db.session.commit()
        flash("Your notification options for this meter were saved.", "success")
        return redirect(url_for("meters.notifications", pk=pk))
    return render_template("meters/notifications.html", d=device, m=meter_summary(device), groups=_rules(device, current_user),
                           telegram=settings.get("telegram_enabled") == "1",
                           has_chat=bool(current_user.telegram_chat_id))


@bp.get("/<int:pk>/sync-status")
@login_required
def sync_status(pk):
    d = access.device_for_current_user(pk)
    return jsonify(synced=d.synced, online=hub.is_online(d.id), error=d.cfg_error,
                   wanted=d.cfg_ver_wanted, applied=d.cfg_ver_applied)


@bp.post("/<int:pk>/resync")
@staff_required
def resync(pk):
    """Re-paired hardware that was unsynced before: continue its history, or start as a new meter."""
    device = _device(pk)
    if not device.resync_pending:
        return redirect(url_for("meters.configure", pk=pk))
    if request.form.get("choice") == "new":
        archived = lifecycle.resync_as_new(device)
        flash(f"Started as a new meter. The old history is kept as '{archived.name}' under unsynced meters.", "success")
    else:
        device.resync_pending = False
        db.session.commit()
        flash(f"Continuing as '{device.name}' with its history.", "success")
    return redirect(url_for("meters.configure", pk=pk, new=1))


@bp.get("/<int:pk>/device-info")
@staff_required
def device_info(pk):
    d = _device(pk)
    return jsonify(at=d.last_info_at, at_local=settings.fmt_ts(d.last_info_at), info=_info_view(d.last_info, d, d.last_info_at), online=hub.is_online(d.id))


def _info_view(raw, device=None, at=None):
    """The info of a meter for the page: the meter clock / DS3231 time are also shown in the server's display time zone."""
    info = dict(raw or {})
    if device is not None:
        why = restarts.cause(device, info, at)
        if why:
            info["restart_cause"] = why
    for k in ("clock", "rtc"):
        if isinstance(info.get(k), int):
            info[k + "_local"] = settings.fmt_ts(info[k]) if info[k] else None
    return info


@bp.post("/<int:pk>/infolog/clear")
@staff_required
def infolog_clear(pk):
    """Meter Configuration -> General -> Debug Mode -> [Clear Last reset]: save the info, then clear the error on the meter."""
    device = _device(pk)
    ok, message = infolog.clear_last_reset(device, current_user)
    return jsonify(ok=ok, message=message), 200


@bp.post("/<int:pk>/infolog/save")
@staff_required
def infolog_save(pk):
    """Meter Configuration -> General -> Debug Mode -> [Save the Get Meter Info Now]."""
    device = _device(pk)
    ok, message = infolog.save_now(device)
    return jsonify(ok=ok, message=message), 200


def _infolog_rows(device, ids=None):
    q = InfoLog.query.filter(InfoLog.device_fk == device.id)
    if ids is not None:
        q = q.filter(InfoLog.id.in_(ids or [-1]))
    return q.order_by(InfoLog.ts.desc(), InfoLog.id.desc())


@bp.get("/<int:pk>/infolog/<int:eid>")
@staff_required
def infolog_one(pk, eid):
    device = _device(pk, allow_removed=True)
    row = InfoLog.query.filter_by(id=eid, device_fk=device.id).first_or_404()
    return jsonify(at=row.ts, at_local=settings.fmt_ts(row.ts), source=row.source, ok=row.ok, tries=row.tries, error=row.error, info=_info_view(row.info))


@bp.post("/<int:pk>/infolog/delete")
@staff_required
def infolog_delete(pk):
    device = _device(pk, allow_removed=True)
    body = request.get_json(silent=True) or {}
    ids = [int(i) for i in body.get("ids", []) if str(i).isdigit()]
    n = InfoLog.query.filter(InfoLog.device_fk == device.id, InfoLog.id.in_(ids or [-1])).delete(synchronize_session=False)
    db.session.commit()
    return jsonify(ok=True, deleted=n, message=f"Deleted {n} saved Meter Info entr{'y' if n == 1 else 'ies'}")


CSV_INFO = [("fw", "Firmware"), ("hw", "Hardware"), ("link", "Connection"), ("ssid", "Wi-Fi"), ("rssi", "Signal dBm"), ("ip", "IP"), ("heap", "Free heap B"),
            ("heap_min", "Lowest heap B"), ("uptime", "Uptime s"), ("prev_up", "Previous run s"), ("reset", "Last reset"), ("restart_cause", "Restart cause"), ("boot", "Boot count"), ("outbox", "Waiting to send"),
            ("stack", "Memory"), ("flash", "Flash"), ("nvs", "NVS"), ("time_src", "Time source")]


@bp.get("/<int:pk>/infolog/download")
@staff_required
def infolog_download(pk):
    """Selected entries (or all) of the Meter Info log as JSON (everything the meter sent) or CSV (the main fields + the whole info as JSON)."""
    device = _device(pk, allow_removed=True)
    ids = [int(i) for i in (request.args.get("ids") or "").split(",") if i.strip().isdigit()] if request.args.get("ids") else None
    rows = list(reversed(_infolog_rows(device, ids).all()))   # oldest first
    name = f"meter-info-{device.device_id}"
    if request.args.get("fmt") == "json":
        data = [{"time": settings.fmt_ts(r.ts), "ts": r.ts, "source": r.source, "ok": r.ok, "tries": r.tries, "error": r.error, "info": _info_view(r.info)} for r in rows]
        return Response(json.dumps(data, indent=1, ensure_ascii=False), mimetype="application/json",
                        headers={"Content-Disposition": f'attachment; filename="{name}.json"'})
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["time_utc", f"time_local ({settings.get('timezone')})", "source", "result", "tries", "error"] + [c[1] for c in CSV_INFO] + ["info_json"])
    for r in rows:
        info = r.info or {}
        w.writerow([datetime.fromtimestamp(r.ts, timezone.utc).strftime("%Y-%m-%d %H:%M:%S"), settings.fmt_ts(r.ts), infolog.SOURCES.get(r.source, r.source),
                    "ok" if r.ok else "failed", r.tries, r.error or ""] + [info.get(c[0], "") if not isinstance(info.get(c[0]), (dict, list)) else json.dumps(info.get(c[0]))
                                                                           for c in CSV_INFO] + [json.dumps(info, ensure_ascii=False) if info else ""])
    return Response(out.getvalue(), mimetype="text/csv", headers={"Content-Disposition": f'attachment; filename="{name}.csv"'})


@bp.post("/<int:pk>/incidents/delete")
@staff_required
def incidents_delete(pk):
    device = _device(pk, allow_removed=True)
    body = request.get_json(silent=True) or {}
    ids = [int(i) for i in body.get("ids", []) if str(i).isdigit()]
    n = (Incident.query.filter(Incident.device_fk == device.id, Incident.id.in_(ids or [-1]))
         .delete(synchronize_session=False))
    db.session.commit()
    return jsonify(ok=True, deleted=n, message=f"Deleted {n} event(s)")


@bp.post("/<int:pk>/sessions/<int:sid>/merge")
@admin_required
def session_merge(pk, sid):
    """Admin: merge a running session into the previous session of its channel (services/sessmerge.py)."""
    device = _device(pk)
    run = db.session.get(Session, sid)
    if run is None or run.device_fk != device.id:
        abort(404)
    ok, msg = sessmerge.merge(device, run, current_user)
    return jsonify(ok=ok, message=msg), (200 if ok else 409)


@bp.post("/<int:pk>/archive/delete")
@admin_required
def archive_delete(pk):
    """Admin: delete the archive of a hardware change with all its history. The live meter keeps running untouched."""
    device = _device(pk, allow_removed=True)
    live = ((device.last_state or {}).get("archive") or {}).get("live")
    err = lifecycle.delete_archive(device)
    if err:
        return jsonify(ok=False, message=err), 409
    flash("Archive deleted.", "success")
    return jsonify(ok=True, redirect=url_for("meters.info", pk=live) if live else url_for("main.dashboard"))


@bp.post("/<int:pk>/sessions/renumber")
@admin_required
def sessions_renumber(pk):
    """Admin: close the gaps in the shown session numbers (services/sessmerge.py)."""
    ok, msg = sessmerge.renumber(_device(pk), current_user)
    return jsonify(ok=ok, message=msg), (200 if ok else 409)


@bp.post("/<int:pk>/sessions/merge")
@admin_required
def sessions_merge(pk):
    """Admin: merge several running sessions, each into the previous session of its channel."""
    device = _device(pk)
    body = request.get_json(silent=True) or {}
    ids = [int(i) for i in body.get("ids", []) if str(i).isdigit()]
    done, failed = [], []
    for run in Session.query.filter(Session.device_fk == device.id, Session.id.in_(ids or [-1])).order_by(Session.sid).all():
        label = f"{device.channel_name(run.ch) if run.ch is not None else 'All'}"
        ok, msg = sessmerge.merge(device, run, current_user)
        (done if ok else failed).append(label if ok else f"{label}: {msg}")
    if not done and not failed:
        return jsonify(ok=False, message="Nothing selected."), 409
    msg = (f"Merged {len(done)} session(s): " + ", ".join(done) + ". ") if done else ""
    if failed:
        msg += "Not merged: " + " | ".join(failed)
    return jsonify(ok=bool(done), message=msg.strip()), (200 if done else 409)


@bp.post("/<int:pk>/sessions/delete")
@staff_required
def sessions_delete(pk):
    """Delete selected session records (ended ones only). Session numbers are not renumbered and
    the power readings are kept."""
    device = _device(pk, allow_removed=True)
    body = request.get_json(silent=True) or {}
    ids = [int(i) for i in body.get("ids", []) if str(i).isdigit()]
    n = (Session.query.filter(Session.device_fk == device.id, Session.id.in_(ids or [-1]),
                              Session.ended_at.isnot(None))
         .delete(synchronize_session=False))
    db.session.commit()
    return jsonify(ok=True, deleted=n, message=f"Deleted {n} session record(s)")


# ------------------------------------------------------------------ actions

def _delete_history(device):
    for model in (Measurement, Temperature, WifiSample, RelayLog, Rollup, RollupDirty, Session, Incident, Command, Notification,
                  NotificationRule, MeterViewer):
        model.query.filter_by(device_fk=device.id).delete(synchronize_session=False)
    PairingCode.query.filter_by(device_fk=device.id).update({"device_fk": None})
    Event.query.filter_by(device_fk=device.id).delete(synchronize_session=False)


@bp.post("/<int:pk>/action")
@staff_required
def action(pk):
    device = _device(pk)
    body = request.get_json(silent=True) or request.form
    act = body.get("action")
    ch = body.get("ch")  # multi-channel meters: the channel (absent = all / the shared session)
    ch = int(ch) if str(ch).isdigit() and device.is_mc else None
    if act in ("relay_on", "relay_off"):
        params = {"on": act == "relay_on"}
        if device.is_mc:
            params["ch"] = ch or 0
        cmd, err = commands.issue(device, "relay", params, current_user)
    elif act in ("aux_on", "aux_off", "aux_auto"):  # AUX relay (relay outputs no measured channel uses)
        i = body.get("i")
        if not str(i).isdigit() or int(i) >= devconfig.aux_count(device):
            return jsonify(ok=False, error="bad_aux", message="No such AUX relay."), 400
        a = ((device.cfg or {}).get("aux") or [{}] * (int(i) + 1))[int(i)] or {}
        if a.get("mode", "manual") != "manual" and not a.get("override"):
            return jsonify(ok=False, error="automation",
                           message="This AUX relay runs on its schedule / event. Tick \"Enable override\" in its configuration "
                                   "to switch it by hand."), 409
        if act == "aux_auto":  # end the manual override: back to the schedule / event
            if a.get("mode", "manual") == "manual" or not a.get("override"):
                return jsonify(ok=False, error="automation",
                               message="Auto only applies to a scheduled / event AUX relay with \"Enable override\" ticked."), 409
            cmd, err = commands.issue(device, "aux", {"i": int(i), "auto": True}, current_user)
        else:
            cmd, err = commands.issue(device, "aux", {"i": int(i), "on": act == "aux_on"}, current_user)
    elif act in ("renew", "end", "reset_trip", "send_now"):
        params = {"by": current_user.username} if act == "reset_trip" else {}
        if ch is not None and act != "send_now":
            params["ch"] = ch
        cmd, err = commands.issue(device, act, params, current_user)
    elif device.disabled_at and act not in ("send_now", "enable", "disable", "unsync", "remove", "get_info"):
        return jsonify(ok=False, error="disabled", message="This meter is disabled (read-only). Enable it first."), 409
    elif act in ("reboot", "reboot_cancel"):
        params = {}
        if act == "reboot":
            try:
                params["delay_s"] = int(body.get("delay_s", 60))
            except (TypeError, ValueError):
                params["delay_s"] = -1
            if not 0 <= params["delay_s"] <= 3600:
                return jsonify(ok=False, error="bad_delay", message="Seconds: 0 to 3600."), 400
        cmd, err = commands.issue(device, act, params, current_user)
        if err:
            return jsonify(ok=False, error=err, message="The meter is offline."), 409
        return jsonify(ok=True, message=(f"The meter restarts in {params['delay_s']} s" if act == "reboot" else "Reboot cancelled"))
    elif act == "set_default":
        device.cfg = devconfig.default_for(device)
        ensure_device_defaults(device, reset=True)
        device.cfg_ver_wanted += 1
        device.cfg_error = None
        ingest.server_event(device, "set_default", {"by": current_user.username})
        db.session.commit()
        _push_config(device)
        return jsonify(ok=True, message="Config reset to defaults" +
                       ("" if hub.is_online(device.id) else " (will apply when the device reconnects)"))
    elif act in ("disable", "enable", "unsync", "remove"):
        if act == "remove" and str(body.get("confirm", "")).strip().upper() != device.device_id:
            return jsonify(ok=False, error="confirm", message=f"Type the Device ID ({device.device_id}) to confirm."), 400
        if act == "enable" and not device.disabled_at:
            return jsonify(ok=False, error="not_disabled", message="This meter is not disabled."), 409
        getattr(lifecycle, act)(device, current_user)
        msgs = {"disable": "Meter disabled: session ended, relay off, history is read-only.",
                "enable": "Meter enabled. No session is running: press Renew Now to start one.",
                "unsync": "Meter unsynced: it will factory reset. History is kept.",
                "remove": "Meter removed: it will factory reset and all its data was deleted."}
        flash(msgs[act], "success")
        dest = url_for("meters.info", pk=device.id) if act in ("disable", "enable") else url_for("main.dashboard")
        return jsonify(ok=True, redirect=dest)
    elif act == "get_info":
        cmd, err = commands.issue(device, "get_info", {}, current_user)
        if err or (cmd is not None and not cmd.sent_at):
            if cmd is not None:
                cmd.cancelled = True
                db.session.commit()
            return jsonify(ok=False, error="offline", message="The meter is offline."), 409
        return jsonify(ok=True, message="Asked the meter for its info")
    else:
        return jsonify(ok=False, error="unknown_action"), 400
    if err:
        messages = {
            "disabled": "This meter is disabled (read-only). Enable it first.",
            "quota_exceeded": "Relay ON blocked: kWh quota for this session is used up. Renew the session first.",
            "session_expired": "Relay ON blocked: session ended. Renew the session first.",
            "no_session": "Relay ON blocked: no session yet. Press Renew Now to start one.",
            "tripped": "Relay ON blocked: over-current trip. Reset the trip first.",
            "ch_disabled": "This channel is disabled (Configuration → Channels): no session, no relay.",
            "offline": "The device is offline.",
        }
        return jsonify(ok=False, error=err, message=messages.get(err, err)), 409
    sent = cmd.sent_at is not None
    return jsonify(ok=True, queued=not sent,
                   message="Sent to device" if sent else "Device offline: queued, will be sent on reconnect")


# ------------------------------------------------------------------ info / live / history

def _incident_filters():
    types = [t for t in request.args.getlist("type") if t in incidents.TYPES] or list(incidents.TYPES)
    start = settings.local_to_epoch(request.args.get("from", ""))
    end = settings.local_to_epoch(request.args.get("to", ""))
    return types, start, end


def _incident_query(device, types, start, end):
    q = Incident.query.filter(Incident.device_fk == device.id, Incident.type.in_(types))
    allowed = access.allowed_channels(current_user, device)
    if allowed is not None:
        q = q.filter((Incident.ch.is_(None)) | (Incident.ch.in_(allowed)))
    if start:
        q = q.filter((Incident.ended_at.is_(None)) | (Incident.ended_at >= start))
    if end:
        q = q.filter(Incident.started_at <= end)
    return q.order_by(Incident.ended_at.is_(None).desc(), Incident.started_at.desc())  # ongoing ones first


def incident_detail_text(inc):
    d = inc.detail or {}
    parts = []
    if inc.type == "trip":
        if d.get("a") is not None:
            parts.append(f"{d.get('a')} A > {d.get('limit')} A" if d.get("limit") else f"{d.get('a')} A")
        if d.get("reset_by") or d.get("reset_src"):
            parts.append(f"reset by {d.get('reset_by') or '?'} ({d.get('reset_src') or '?'})")
    if inc.type == "offline":
        if d.get("cause") == "server_down":
            parts.append("server was down")
        elif d.get("cause") == "ping_timeout":
            parts.append("no reply (timeout)")
    if inc.type == "voltage":
        if d.get("v") is not None:
            parts.append(f"{d.get('v')} V ({'low' if d.get('dir') == 'low' else 'high'}), range {d.get('range', '?')}")
        if d.get("action"):
            parts.append({"end": "session ended", "hold": "relay off", "run": "power kept on"}.get(d["action"], d["action"]))
    if inc.type == "sensor":
        if d.get("kind"):
            parts.append({"bad": "garbled replies", "no_reply": "no reply"}.get(d["kind"], d["kind"]))
        if d.get("after_s"):
            parts.append(f"after {d['after_s']} s")
        if d.get("action"):
            parts.append({"end": "session ended", "hold": "relay off", "run": "power kept on"}.get(d["action"], d["action"]))
    if inc.type == "temp":
        if d.get("c") is not None:
            sensor = f"T{int(d['i']) + 1} " if str(d.get("i", "")).isdigit() else ""
            parts.append(f"{sensor}{d.get('c')} °C > {d.get('max')} °C")
        if d.get("action"):
            parts.append({"end": "session ended", "hold": "relay off", "run": "power kept on"}.get(d["action"], d["action"]))
    if inc.type == "tamper" and d.get("action"):
        parts.append({"end": "session ended", "hold": "relay off", "run": "power kept on"}.get(d["action"], d["action"]))
    if d.get("opened_by") == "state_sync" or d.get("closed_by") == "state_sync":
        parts.append("time from state sync")
    return " · ".join(parts) or "–"


@bp.get("/<int:pk>")
@login_required
def info(pk):
    device = access.device_for_current_user(pk, allow_removed=True)
    types, start, end = _incident_filters()
    page = request.args.get("page", 1, type=int)
    pagination = _incident_query(device, types, start, end).paginate(page=page, per_page=25, error_out=False)
    allowed = access.allowed_channels(current_user, device)
    q = Session.query.filter_by(device_fk=device.id)
    if allowed is not None:  # a viewer limited to some channels: their sessions, and the shared ones
        q = q.filter((Session.ch.is_(None)) | (Session.ch.in_(allowed)))
    sessions = q.order_by(Session.started_at.desc()).limit(500).all()
    owner = db.session.get(User, device.owner_fk) if device.owner_fk else None
    sid_shown = sessmerge.shown(device)
    merge_into = ({s.id: sid_shown(t.sid) for s in sessions if s.ended_at is None and (t := sessmerge.target(device, s)) is not None}
                  if current_user.is_admin and device.is_mc and device.mc_mode == "independent" else {})
    return render_template("meters/info.html", d=device, sid_shown=sid_shown, merge_into=merge_into, m=meter_summary(device), manage=access.can_manage(current_user, device),
                           manager_name=owner.username if owner else None,
                           pagination=pagination, incident_types=incidents.TYPES, sel_types=types,
                           f_from=request.args.get("from", ""), f_to=request.args.get("to", ""),
                           detail_text=incident_detail_text, sessions=sessions, now=now(), tz_offset_s=_tz_offset_s(),
                           info_rows=_infolog_rows(device).limit(1000).all() if access.can_manage(current_user, device) else [], info_sources=infolog.SOURCES,
                           cfg=device.cfg or {}, allowed=allowed,
                           channels=[c for c in device.channels if allowed is None or c.idx in allowed],
                           price=settings.price(device) if access.can_price(current_user) else (None, None),
                           money=settings.money, can_csv=access.can_csv(current_user),
                           tare_kwh=lambda sess: (round(tare_svc.kwh(sess.kwh_used or 0, (sess.ended_at or now()) - sess.started_at,
                                                                     _session_tare(device, sess)), 4)
                                                  if _session_tare(device, sess) and sess.started_at else None))


def _session_tare(device, sess):
    """The tare that applies to a session: its channel's (independent), or all channels together (shared / single)."""
    if isinstance(sess.ch, int):
        return tare_svc.offsets(device, sess.ch)
    return tare_svc.total(device, range(calib_svc.channel_count(device)))


_last_refresh = {}  # meter pk -> time of last "Get Data Now" (any user)


@bp.post("/<int:pk>/refresh")
@login_required
def refresh(pk):
    """Ask the meter for a fresh reading now ("Get Data Now"). Viewers may use it too."""
    device = access.device_for_current_user(pk)
    if not hub.is_online(device.id):
        return jsonify(ok=False, error="offline", message="The meter is offline."), 409
    if now() - _last_refresh.get(device.id, 0) < 5:
        return jsonify(ok=True, message="Already requested")
    _last_refresh[device.id] = now()
    cmd, err = commands.issue(device, "send_now", {}, current_user)
    if err:
        return jsonify(ok=False, error=err, message="The meter is offline."), 409
    return jsonify(ok=True, message="Requested")


@bp.get("/<int:pk>/live")
@login_required
def live(pk):
    return jsonify(meter_summary(access.device_for_current_user(pk, allow_removed=True)))


def _range_args(device):
    rng = request.args.get("range", "1d")
    # Exact epoch range (e.g. "Historical" on a session row) wins over the minute-precision inputs.
    start_ts, end_ts = request.args.get("start_ts", type=int), request.args.get("end_ts", type=int)
    if rng == "last":   # the time buttons of the Historical data gear: the past N seconds
        secs = max(10, min(3650 * 86400, request.args.get("secs", 86400, type=int) or 86400))
        t = now()
        return t - secs, t
    if rng == "custom" and start_ts and end_ts and start_ts < end_ts:
        return start_ts, end_ts
    start = settings.local_to_epoch(request.args.get("from", ""))
    end = settings.local_to_epoch(request.args.get("to", ""))
    return history.resolve_range(device.id, rng, start, end)


DELETE_UNITS = {"minutes": 60, "hours": 3600, "days": 86400}


@bp.post("/<int:pk>/history/repair")
@admin_required
def history_repair(pk):
    """Admin only. Repair Historical Data of one channel and range: remove ONLY the impossible values of single readings and work the
    kWh of a corrupted counter out from the power (see services/repair.py). mode "scan" shows what would change."""
    device = _device(pk, allow_removed=True)
    b = request.get_json(silent=True) or {}
    ch = b.get("ch", 0)
    if not isinstance(ch, int) or not 0 <= ch < max(1, devconfig.channel_count(device)):
        return jsonify(ok=False, error="bad", message="Pick a channel."), 400
    if b.get("mode") == "suggest":
        return jsonify(ok=True, limits=repair_svc.suggested(device, ch))
    start, end = history.resolve_range(device.id, b.get("range") or "all", settings.local_to_epoch(b.get("from") or ""),
                                       settings.local_to_epoch(b.get("to") or ""))
    if b.get("range") == "custom" and not (settings.local_to_epoch(b.get("from") or "") and settings.local_to_epoch(b.get("to") or "")):
        return jsonify(ok=False, error="bad", message="Pick a start and an end (end after start)."), 400
    limits = b.get("limits") if isinstance(b.get("limits"), dict) else None
    if b.get("mode") == "apply":
        res = repair_svc.apply(device, ch, start, end, points=bool(b.get("points", True)), kwh=bool(b.get("kwh", True)), limits=limits)
        if res.get("ok"):
            ingest.server_event(device, "data_repaired", {"by": current_user.username, "ch": ch, "points": res["points_removed"],
                                                          "kwh_rows": res["kwh_rows"]})
            db.session.commit()
            log.info("Historical data of %s channel %d repaired by %s: %s", device.device_id, ch, current_user.username, res)
    else:
        res = repair_svc.scan(device, ch, start, end, limits=limits)
    if not res.get("ok"):
        return jsonify(ok=False, error=res.get("error", "bad"), message=res.get("message", "")), 400
    for p in res.get("points", []):
        p["at"] = settings.fmt_ts(p["ts"])
    for x in res.get("resets", []):
        x["from_at"], x["to_at"] = settings.fmt_ts(x["from"]), settings.fmt_ts(x["to"])
    return jsonify(res)


@bp.post("/<int:pk>/history/delete")
@staff_required
def history_delete(pk):
    """Delete Historical Data (power readings and their summaries): a date range, the last N
    minutes / hours / days, or everything (with confirmation). Sessions and events stay."""
    device = _device(pk, allow_removed=True)
    b = request.get_json(silent=True) or {}
    mode, t = b.get("mode"), now()
    if mode == "all":
        if b.get("confirm") is not True:
            return jsonify(ok=False, error="confirm", message="Tick the confirmation first."), 400
        start, end, what = 0, 2 ** 31 - 1, "all historical data"
    elif mode == "last":
        n, unit = str(b.get("n", "")), b.get("unit")
        if not n.isdigit() or not 1 <= int(n) <= 100000 or unit not in DELETE_UNITS:
            return jsonify(ok=False, error="bad", message="Enter a number and pick minutes, hours or days."), 400
        start, end, what = t - int(n) * DELETE_UNITS[unit], t + 3600, f"the last {n} {unit}"
    elif mode == "range":
        start = settings.local_to_epoch(b.get("from") or "")
        end = settings.local_to_epoch(b.get("to") or "")
        if not start or not end or start >= end:
            return jsonify(ok=False, error="bad", message="Pick a start and an end (end after start)."), 400
        what = f"{settings.fmt_ts(start)} → {settings.fmt_ts(end)}"
    else:
        return jsonify(ok=False, error="bad"), 400
    n = history.delete_range(device.id, start, end)
    ingest.server_event(device, "data_deleted", {"by": current_user.username, "what": what, "readings": n})
    db.session.commit()
    log.info("Historical data of %s deleted (%s, %d readings) by %s", device.device_id, what, n, current_user.username)
    return jsonify(ok=True, deleted=n, message=f"Deleted {n} reading(s): {what}")


@bp.get("/<int:pk>/history/view")
@login_required
def history_view(pk):
    """Full View: only the Historical data card, big (colours, show / hide, two-point picker, picture)."""
    device = access.device_for_current_user(pk, allow_removed=True)
    allowed = access.allowed_channels(current_user, device)
    return render_template("meters/history_full.html", d=device, m=meter_summary(device),
                           channels=[c for c in device.channels if allowed is None or c.idx in allowed],
                           can_csv=access.can_csv(current_user), manage=access.can_manage(current_user, device),
                           tz_offset_s=_tz_offset_s())


@bp.get("/<int:pk>/history")
@login_required
def history_json(pk):
    device = access.device_for_current_user(pk, allow_removed=True)
    start, end = _range_args(device)
    chs = _channels_arg(device)
    want_total = request.args.get("total") == "1"
    ch = chs[0]
    tared = request.args.get("tared") == "1"
    if len(chs) > 1 or want_total:   # several channels and / or their total (multi-channel Info page)
        series, datas = [], []
        for c in chs:
            one = history.query(device.id, c, start, end)
            if tared:
                one = history.apply_tare(one, tare_svc.offsets(device, c))
            datas.append(one)
            k = one["stats"].get("kwh")
            cur_, pr_ = settings.price(device)
            series.append({"ch": c, "name": device.channel_name(c), "points": one["points"], "stats": one["stats"],
                           "cost": settings.money(k * pr_, cur_) if access.can_price(current_user) and pr_ is not None and k is not None else None})
        data = {"multi": True, "source": datas[0]["source"], "start": start, "end": end, "series": series,
                "total": history.combine(datas) if want_total else None, "points": [], "stats": {}}
        kw = [d["stats"].get("kwh") for d in datas if d["stats"].get("kwh") is not None]
        data["stats"] = {"kwh": round(sum(kw), 4) if kw else None}
    else:
        data = history.query(device.id, ch, start, end)
        if tared:
            data = history.apply_tare(data, tare_svc.offsets(device, ch))
    data["temps"] = history.temps(device.id, start, end)
    data["wifi"] = history.wifi(device.id, start, end)
    data["relay"] = relaylog.payload(device, start, end, access.allowed_channels(current_user, device))
    data["start_local"] = settings.fmt_ts(start, False)
    data["end_local"] = settings.fmt_ts(end, False)
    data["tz_offset_s"] = _tz_offset_s()
    currency, price = settings.price(device)
    kwh = data["stats"].get("kwh")
    data["cost"] = (settings.money(kwh * price, currency)
                    if access.can_price(current_user) and price is not None and kwh is not None else None)
    return jsonify(data)


def _channels_arg(device):
    """?ch=0,2,3 of the history request: the channels (a viewer limited to some channels gets only those)."""
    allowed = access.allowed_channels(current_user, device)
    n = max(1, devconfig.channel_count(device))
    chs = []
    for part in str(request.args.get("ch", "")).split(","):
        if part.strip().isdigit() and int(part) < n and int(part) not in chs:
            chs.append(int(part))
    if allowed is not None:
        chs = [c for c in chs if c in allowed]
        if not chs:
            chs = [min(allowed)] if not request.args.get("ch") else []
        if not chs:
            abort(404)
    return chs or [0]


def _channel_arg(device):
    """?ch= of history / CSV requests; a viewer limited to some channels gets only those."""
    allowed = access.allowed_channels(current_user, device)
    ch = request.args.get("ch", type=int)
    if ch is None:
        ch = min(allowed) if allowed else 0
    if allowed is not None and ch not in allowed:
        abort(404)
    return ch


def _tz_offset_s():
    from datetime import datetime, timezone
    return int(datetime.now(timezone.utc).astimezone(settings.tz()).utcoffset().total_seconds())


def _utc(ts):
    from datetime import datetime, timezone
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _csv_tare(device, source, header, rows):
    """When a tare is set, add tared current/power columns next to the raw ones (raw data only)."""
    tare = tare_svc.offsets(device)
    if not tare or source != "raw":
        return header, rows
    ia, iw = header.index("A"), header.index("W")
    out = ((ts, list(vals) + [None if vals[ia] is None else round(tare_svc.amps(vals[ia], tare), 3),
                              None if vals[iw] is None else round(tare_svc.watts(vals[iw], tare), 1)])
           for ts, vals in rows)
    return header + [f"A_tared (-{tare[0]:g})", f"W_tared (-{tare[1]:g})"], out


def _csv_wide_tare(device, source, header, rows):
    """Multi-channel CSV: for every channel that has a tare, tared current / power columns at the end (raw data only)."""
    if source != "raw":
        return header, rows
    cols = []   # (index of A, index of W, tare, channel name)
    for i in range(calib_svc.channel_count(device)):
        t = tare_svc.offsets(device, i)
        nm = device.channel_name(i)
        if t and f"{nm} A" in header and f"{nm} W" in header:
            cols.append((header.index(f"{nm} A"), header.index(f"{nm} W"), t, nm))
    if not cols:
        return header, rows
    out = ((ts, list(vals) + [x for ia, iw, t, _ in cols
                              for x in (None if vals[ia] is None else round(tare_svc.amps(vals[ia], t), 3),
                                        None if vals[iw] is None else round(tare_svc.watts(vals[iw], t), 1))])
           for ts, vals in rows)
    return header + [f"{nm} {k}_tared" for _, _, _, nm in cols for k in ("A", "W")], out


def _csv_decimals(h):
    """Decimals for a CSV column, the same as on screen: A 3, W 1, PF 2, V / Hz 1, kWh 4."""
    if "kWh" in h:
        return 4
    t = h.split()[-1]
    if t.startswith("PF"):
        return 2
    if t == "A" or t.startswith("A_"):
        return 3
    if t[:1] in ("W", "V") or t.startswith("Hz"):
        return 1
    return None


def _csv_response(filename, header, rows):
    """Streamed CSV: rows (any iterable, usually a generator reading the database in batches) are
    written out as they come, so a large export never sits in memory as a whole."""
    dec = [_csv_decimals(h) for h in header]

    def gen():
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(header)
        for k, r in enumerate(rows):
            w.writerow([f"{v:.{dec[i]}f}" if isinstance(v, float) and i < len(dec) and dec[i] is not None else v
                        for i, v in enumerate(r)])
            if k % 2000 == 1999:
                yield buf.getvalue()
                buf.seek(0)
                buf.truncate()
        yield buf.getvalue()
    return Response(stream_with_context(gen()), mimetype="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{filename}"'})


def _ts_cols(ts, _cache={}):
    """(UTC, local) time strings of a reading; cached because DRDY has ~10 readings per second."""
    key = (ts, settings.get("timezone"))
    hit = _cache.get(key)
    if hit is None:
        if len(_cache) > 4096:
            _cache.clear()
        hit = _cache[key] = [_utc(ts), settings.fmt_ts(ts)]
    return hit


def _fname_ts(ts):
    return settings.fmt_ts(ts, False).replace(" ", "_").replace(":", "")


def _csv_kind(device, header, rows):
    """DC meters have no power factor / frequency: leave those (always empty) columns out."""
    if device.kind != "dc":
        return header, rows
    keep = [i for i, h in enumerate(header) if not h.startswith(("PF", "Hz"))]
    return [header[i] for i in keep], ((ts, [vals[i] for i in keep]) for ts, vals in rows)


def _add_raw(device, source, header, rows, start, end, ch=None):
    """Admin ("Include raw" ticked): add the pre-zero A and W of every reading (blank where no zero was set: raw = the value).
    ch None = wide CSV (every channel side by side), else the single channel `ch`."""
    if source != "raw" or not (request.args.get("raw") and current_user.is_admin):
        return header, rows
    lookup = {(r.ch, r.ts): (r.a, r.w) for r in RawMeasurement.query.filter(
        RawMeasurement.device_fk == device.id, RawMeasurement.ts >= start, RawMeasurement.ts <= end).yield_per(5000)}
    if ch is None:
        n = devconfig.channel_count(device)
        header = list(header) + [f"{device.channel_name(i)} {c} raw (before zero)" for i in range(n) for c in ("A", "W")]
        return header, ((ts, list(vals) + [x for i in range(n) for x in lookup.get((i, ts), (None, None))]) for ts, vals in rows)
    return list(header) + ["A_raw (before zero)", "W_raw (before zero)"], (
        (ts, list(vals) + list(lookup.get((ch, ts), (None, None)))) for ts, vals in rows)


@bp.get("/<int:pk>/export.csv")
@login_required
def export_csv(pk):
    device = access.device_for_current_user(pk, allow_removed=True)
    if not access.can_csv(current_user):
        abort(403)
    ch = _channel_arg(device)
    allowed = access.allowed_channels(current_user, device)
    sess_id = request.args.get("session", type=int)
    if sess_id:  # one session: from its start to its end (or now, if still running)
        sess = db.session.get(Session, sess_id)
        if sess is None or sess.device_fk != device.id or not sess.started_at:
            abort(404)
        if allowed is not None and sess.ch is not None and sess.ch not in allowed:
            abort(404)
        start, end = sess.started_at, sess.ended_at or now()
        if device.is_mc or devconfig.channel_count(device) > 1:  # every channel side by side
            source, header, rows = history.csv_wide(device, start, end, allowed)
            header, rows = _csv_wide_tare(device, source, header, rows)
            header, rows = _add_raw(device, source, header, rows, start, end)
            header, rows = relaylog.csv_columns(device, source, header, rows, start, end, allowed)
            out = (_ts_cols(ts) + [("" if v is None else v) for v in vals] for ts, vals in rows)
            hdr = ["time_utc", f"time_local ({settings.get('timezone')})"] + header
            return _csv_response(f"{device.device_id}_session{sessmerge.shown(device)(sess.sid)}_{_fname_ts(start)}.csv", hdr, out)
        source, header, rows = history.csv_rows(device.id, ch, start, end)
        header, rows = _csv_tare(device, source, header, rows)
        header, rows = _csv_kind(device, header, rows)
        header, rows = _add_raw(device, source, header, rows, start, end, ch)
        header, rows = relaylog.csv_columns(device, source, header, rows, start, end, allowed)
        out = (_ts_cols(ts) + [ch + 1] + [("" if v is None else v) for v in vals] for ts, vals in rows)
        hdr = ["time_utc", f"time_local ({settings.get('timezone')})", "channel"] + header
        return _csv_response(f"{device.device_id}_session{sessmerge.shown(device)(sess.sid)}_{_fname_ts(start)}.csv", hdr, out)
    start, end = _range_args(device)
    if device.is_mc or devconfig.channel_count(device) > 1:  # every channel side by side
        source, header, rows = history.csv_wide(device, start, end, allowed)
        header, rows = _csv_wide_tare(device, source, header, rows)
        header, rows = _add_raw(device, source, header, rows, start, end)
        header, rows = relaylog.csv_columns(device, source, header, rows, start, end, allowed)
        out = (_ts_cols(ts) + [("" if v is None else v) for v in vals] for ts, vals in rows)
        hdr = ["time_utc", f"time_local ({settings.get('timezone')})"] + header
        return _csv_response(f"{device.device_id}_{_fname_ts(start)}_{_fname_ts(end)}.csv", hdr, out)
    source, header, rows = history.csv_rows(device.id, ch, start, end)
    header, rows = _csv_tare(device, source, header, rows)
    header, rows = _csv_kind(device, header, rows)
    header, rows = _add_raw(device, source, header, rows, start, end, ch)
    header, rows = relaylog.csv_columns(device, source, header, rows, start, end, allowed)
    out = (_ts_cols(ts) + [ch + 1] + [("" if v is None else v) for v in vals] for ts, vals in rows)
    hdr = ["time_utc", f"time_local ({settings.get('timezone')})", "channel"] + header
    return _csv_response(f"{device.device_id}_{_fname_ts(start)}_{_fname_ts(end)}.csv", hdr, out)


def _picked_ids():
    return sorted({int(x) for x in str(request.args.get("ids", "")).split(",") if x.strip().isdigit()})[:5000]


def _hms(secs):
    if secs is None:
        return ""
    secs = max(0, int(secs))
    return f"{secs // 3600}:{secs % 3600 // 60:02d}:{secs % 60:02d}"


END_REASONS = {"quota": "kWh limit", "expired": "Time limit", "manual": "Renew Now", "voltage": "Voltage out of range",
               "tamper": "Tamper", "sensor": "Sensor error", "temp": "Temperature too high", "next": "Next session started",
               "disabled": "Disabled", "ch_disabled": "Channel disabled", "stopped": "End", "mode": "Mode changed", "hardware": "Hardware changed"}


@bp.get("/<int:pk>/sessions/summary.csv")
@login_required
def sessions_summary(pk):
    """Selected session rows as a summary (one line per session), not the raw readings."""
    device = access.device_for_current_user(pk, allow_removed=True)
    if not access.can_csv(current_user):
        abort(403)
    allowed = access.allowed_channels(current_user, device)
    q = Session.query.filter(Session.device_fk == device.id, Session.id.in_(_picked_ids() or [-1]))
    if allowed is not None:
        q = q.filter((Session.ch.is_(None)) | (Session.ch.in_(allowed)))
    sessions = q.order_by(Session.started_at).all()
    show_price = access.can_price(current_user)
    cur, price = settings.price(device)
    t = now()
    hdr = ["session"] + (["channel"] if device.is_mc else []) + [
        "started_utc", f"started_local ({settings.get('timezone')})", "ended_utc", "ended_local", "duration",
        "duration_s", "kWh used"] + (["cost", "currency", "price per kWh"] if show_price else []) + [
        "kWh limit", "end reason", "auto renew",
        "V min", "V max", "V avg", "A min", "A max", "A avg", "W min", "W max", "W avg", "readings"]
    sid_shown = sessmerge.shown(device)
    rows = []
    for x in sessions:
        dur = ((x.ended_at or t) - x.started_at) if x.started_at else None
        shared_hidden = allowed is not None and x.ch is None  # whole-meter kWh: not for a per-channel viewer
        kwh = None if shared_hidden else round(x.kwh_used or 0, 4)
        p = x.price_per_kwh if x.price_per_kwh is not None else price
        c = x.currency if x.price_per_kwh is not None else cur
        st = x.stats or {}
        row = [sid_shown(x.sid)] + ([device.channel_name(x.ch) if x.ch is not None else "All"] if device.is_mc else []) + [
            _utc(x.started_at) if x.started_at else "", settings.fmt_ts(x.started_at) if x.started_at else "",
            _utc(x.ended_at) if x.ended_at else "", settings.fmt_ts(x.ended_at) if x.ended_at else "Active",
            _hms(dur), dur if dur is not None else ""]
        row.append("" if kwh is None else kwh)
        if show_price:
            row += ["" if (kwh is None or p is None) else round(kwh * p, 2), c or "", "" if p is None else p]
        row += [x.kwh_max or "", END_REASONS.get(x.end_reason, x.end_reason or ""), "yes" if x.auto else "no"]
        for k in ("v", "a", "w"):
            vals = st.get(k) if not shared_hidden else None
            row += list(vals) if vals else ["", "", ""]
        row.append(st.get("n", "") if st and not shared_hidden else "")
        rows.append(row)
    return _summary_response(f"{device.device_id}_sessions_summary.csv", hdr, rows)


@bp.get("/<int:pk>/incidents/summary.csv")
@login_required
def incidents_summary(pk):
    """Selected historical events (one line per event)."""
    device = access.device_for_current_user(pk, allow_removed=True)
    if not access.can_csv(current_user):
        abort(403)
    allowed = access.allowed_channels(current_user, device)
    q = Incident.query.filter(Incident.device_fk == device.id, Incident.id.in_(_picked_ids() or [-1]))
    if allowed is not None:
        q = q.filter((Incident.ch.is_(None)) | (Incident.ch.in_(allowed)))
    t = now()
    hdr = ["type"] + (["channel"] if device.is_mc else []) + [
        "started_utc", f"started_local ({settings.get('timezone')})", "ended_utc", "ended_local", "duration",
        "duration_s", "time_estimated", "details"]
    rows = []
    for inc in q.order_by(Incident.started_at).all():
        dur = inc.duration_s if inc.duration_s is not None else t - inc.started_at
        rows.append([incidents.TYPES.get(inc.type, inc.type)] +
                    ([device.channel_name(inc.ch) if inc.ch is not None else "All"] if device.is_mc else []) +
                    [_utc(inc.started_at), settings.fmt_ts(inc.started_at),
                     _utc(inc.ended_at) if inc.ended_at else "", settings.fmt_ts(inc.ended_at) if inc.ended_at else "ongoing",
                     _hms(dur), dur, int(inc.time_estimated), incident_detail_text(inc)])
    return _summary_response(f"{device.device_id}_events_summary.csv", hdr, rows)


def _summary_response(filename, header, rows):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(header)
    w.writerows(rows)
    return Response(buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@bp.get("/<int:pk>/incidents.csv")
@login_required
def incidents_csv(pk):
    device = access.device_for_current_user(pk, allow_removed=True)
    if not access.can_csv(current_user):
        abort(403)
    types, start, end = _incident_filters()
    rows = []
    for inc in _incident_query(device, types, start, end).all():
        rows.append([incidents.TYPES.get(inc.type, inc.type),
                     _utc(inc.started_at), settings.fmt_ts(inc.started_at),
                     _utc(inc.ended_at) if inc.ended_at else "", settings.fmt_ts(inc.ended_at) if inc.ended_at else "ongoing",
                     inc.duration_s if inc.duration_s is not None else now() - inc.started_at,
                     int(inc.time_estimated), incident_detail_text(inc)])
    hdr = ["type", "started_utc", "started_local", "ended_utc", "ended_local", "duration_s",
           "time_estimated", "details"]
    return _csv_response(f"{device.device_id}_events.csv", hdr, rows)


# ------------------------------------------------------------------ bulk actions (dashboard)

def _bulk_devices(ids):
    devices = [d for d in (db.session.get(Device, i) for i in ids)
               if d is not None and not d.removed_at and access.can_manage(current_user, d)]
    return sorted(devices, key=lambda d: d.name.lower())


def _ids_arg(raw):
    return sorted({int(x) for x in str(raw or "").split(",") if x.strip().isdigit()})[:500]


@bp.post("/bulk/renew")
@staff_required
def bulk_renew():
    body = request.get_json(silent=True) or {}
    devices = _bulk_devices([int(i) for i in body.get("ids", []) if str(i).isdigit()])
    if not devices:
        return jsonify(ok=False, error="No meters selected"), 400
    sent = queued = 0
    for d in devices:
        cmd, err = commands.issue(d, "renew", {}, current_user)
        if cmd is not None and cmd.sent_at:
            sent += 1
        elif cmd is not None:
            queued += 1
    msg = f"Renew sent to {sent} meter(s)"
    if queued:
        msg += f"; {queued} offline meter(s) will renew when they reconnect"
    return jsonify(ok=True, message=msg, sent=sent, queued=queued)


# Settings that Bulk Configuration can change, each applied only when its "Change" switch is on.
BULK_GROUPS = {
    "report": "Read / send data",
    "kwh": "kWh limit",
    "amp": "Max current",
    "session": "Session time limit & auto renew",
    "offline": "Relay off when offline",
    "voltage": "Operating Voltage Range",
    "tamper": "Tamper Protection",
    "sensor": "Sensor Timeout",
    "price": "Electricity price",
    "viewers": "Linked users",
}


def _bulk_apply(cfg, new, groups):
    """Copy only the chosen groups of `new` into a meter's existing `cfg`."""
    out = dict(cfg)
    out["ch"] = [dict(c) for c in cfg.get("ch", [])]
    if "report" in groups:
        out["report_s"], out["read_s"] = new["report_s"], new["read_s"]
    if "session" in groups:
        for k in ("sess_mode", "dur_min", "daily_at", "week", "auto", "keep"):
            out[k] = new[k]
    if "offline" in groups:
        out["offline_off"], out["offline_off_min"] = new["offline_off"], new["offline_off_min"]
    if "voltage" in groups:
        for k in ("volt_min", "volt_max", "volt_action"):
            out[k] = new[k]
    if "tamper" in groups:
        out["tamper_protect"], out["tamper_action"] = new["tamper_protect"], new["tamper_action"]
    if "sensor" in groups:
        out["sensor_to_s"], out["sensor_action"] = new["sensor_to_s"], new["sensor_action"]
    for c in out["ch"]:  # the same limits for every channel of every selected meter
        if "kwh" in groups:
            c["kwh_max"], c["kwh_action"] = new["ch"][0]["kwh_max"], new["ch"][0]["kwh_action"]
        if "amp" in groups:
            c["amp_max"] = new["ch"][0]["amp_max"]
    return out


def _differs(devices, fn):
    vals = {repr(fn(d.cfg or {})) for d in devices}
    return len(vals) > 1


@bp.route("/bulk/configure", methods=["GET", "POST"])
@staff_required
def bulk_configure():
    devices = _bulk_devices(_ids_arg(request.values.get("ids")))
    mc = [d for d in devices if d.is_mc]
    if mc:  # multi-channel meters have per-channel settings: configure them one by one
        devices = [d for d in devices if not d.is_mc]
        if request.method == "GET":
            flash("Skipped multi-channel meter(s) " + ", ".join(d.name for d in mc) +
                  ": configure them on their own Configuration page.", "info")
    if not devices:
        flash("Select at least one meter on the dashboard first.", "warning")
        return redirect(url_for("main.dashboard"))
    first = devices[0]
    rating = min(devconfig.amp_rating(d) for d in devices)
    errors, results = [], None
    if request.method == "POST":
        form = request.form
        groups = {g for g in BULK_GROUPS if form.get(f"apply_{g}") == "on"}
        if not groups:
            errors.append("Switch on at least one section to change.")
        # Validate with a one-channel stand-in limited to the lowest current rating.
        probe = Device(device_id="BULK", name="bulk", caps={"channels": 1, "amp_rating": rating}, cfg={})
        new, cfg_errors = devconfig.parse_form(form, probe)
        errors += [e.replace("CH1 ", "") for e in cfg_errors]
        currency, price, err = _parse_price(form)
        if err and "price" in groups:
            errors.append(err)
        if not errors:
            viewer_mode = form.get("viewer_mode", "add")
            viewer_ids = {int(x) for x in form.getlist("viewers") if x.isdigit()}
            results = []
            for d in devices:
                cfg = _bulk_apply(d.cfg or devconfig.default_for(d), new, groups)
                changed = cfg != d.cfg
                if changed:
                    d.cfg = cfg
                    d.cfg_ver_wanted += 1
                    d.cfg_error = None
                if "price" in groups:
                    d.currency, d.price_per_kwh = currency, price
                if "viewers" in groups:
                    current = {v.user_fk for v in MeterViewer.query.filter_by(device_fk=d.id)}
                    target = (current | viewer_ids if viewer_mode == "add" else
                              current - viewer_ids if viewer_mode == "remove" else viewer_ids)
                    _set_viewers(d, target)
                db.session.commit()
                if changed:
                    _push_config(d)
                results.append({"id": d.id, "name": d.name, "device_id": d.device_id, "changed": changed})
            group_names = ", ".join(sorted(BULK_GROUPS[g] for g in groups))
            log.info("Bulk configuration (%s) applied to %d meter(s) by %s", group_names, len(devices),
                     current_user.username)
    cfg = first.cfg or devconfig.default_for(first)
    dur = int(cfg.get("dur_min", 1440))
    ch0 = (cfg.get("ch") or [{}])[0]
    differs = {
        "report": _differs(devices, lambda c: (c.get("read_s", c.get("report_s")), c.get("report_s"))),
        "kwh": _differs(devices, lambda c: [(x.get("kwh_max"), devconfig.kwh_action(x)) for x in c.get("ch", [])]),
        "amp": _differs(devices, lambda c: [x.get("amp_max") for x in c.get("ch", [])]),
        "session": _differs(devices, lambda c: (c.get("sess_mode"), c.get("dur_min"), c.get("daily_at"), c.get("week"), c.get("auto"), c.get("keep"))),
        "offline": _differs(devices, lambda c: (c.get("offline_off"), c.get("offline_off_min"))),
        "voltage": _differs(devices, lambda c: (c.get("volt_min", 0), c.get("volt_max", 0), c.get("volt_action", "hold"))),
        "tamper": _differs(devices, lambda c: (bool(c.get("tamper_protect")), c.get("tamper_action", "hold"))),
        "sensor": _differs(devices, lambda c: (c.get("sensor_to_s", 10), c.get("sensor_action", "hold"))),
        "price": len({(d.currency, d.price_per_kwh) for d in devices}) > 1,
    }
    return render_template("meters/bulk.html", devices=devices, ids=",".join(str(d.id) for d in devices),
                           cfg=cfg, ch0=ch0, dur_d=dur // 1440, dur_h=(dur % 1440) // 60, dur_m=dur % 60,
                           amp_rating=rating, kwh_actions=devconfig.KWH_ACTIONS, groups=BULK_GROUPS,
                           protect_actions=devconfig.PROTECT_ACTIONS, kwh_action_of=devconfig.kwh_action,
                           differs=differs, errors=errors, results=results, viewers=_viewers(),
                           form=request.form if errors else None)
