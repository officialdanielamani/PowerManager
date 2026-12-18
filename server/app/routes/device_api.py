"""Meter-facing endpoints: pairing (HTTPS) and runtime WebSocket (docs/protocol.md)."""
import json
import os
import logging
import re
import secrets
import time

from flask import Blueprint, Response, abort, current_app, jsonify, request
from simple_websocket import ConnectionClosed

from ..extensions import db, limiter, sock
from ..models import Channel, Device, PairingCode, User, now
from ..services import devconfig, firmware as fw_svc, hub, ingest, mesh, notify

bp = Blueprint("device_api", __name__)
log = logging.getLogger(__name__)

DEVICE_ID_RE = re.compile(r"^[A-Z0-9]{4,16}$")
OFFLINE_AFTER_S = 75
WS_PATH = "/ws/device"


def normalize_code(code):
    return re.sub(r"[^A-Z0-9]", "", (code or "").upper())


def ensure_device_defaults(device, reset=False):
    """Channels and config for a (re)paired device. Notification options are per user."""
    n = devconfig.channel_count(device)
    existing = {c.idx for c in device.channels}
    for i in range(n):
        if i not in existing:
            device.channels.append(Channel(idx=i, label=f"CH{i + 1}"))
    if reset or not device.cfg or len(device.cfg.get("ch", [])) != n:
        device.cfg = devconfig.default_for(device)


def pair_device(body):
    """Pair a meter. Used by the HTTPS endpoint and by gateways (mesh). Returns (status, dict)."""
    if not isinstance(body, dict):
        return 400, {"err": "bad_request"}
    code = normalize_code(body.get("code"))
    device_id = str(body.get("device_id", "")).strip().upper()
    if not DEVICE_ID_RE.match(device_id) or len(code) != 8:
        return 400, {"err": "bad_request"}

    pc = db.session.get(PairingCode, code)
    if pc is None or pc.used_at is not None or pc.expires_at < now():
        return 404, {"err": "invalid_code"}

    device = Device.query.filter_by(device_id=device_id).first()
    if device is not None and device.removed_at is None:
        return 409, {"err": "already_paired"}

    caps = body.get("caps") if isinstance(body.get("caps"), dict) else {}
    if device is None:
        device = Device(device_id=device_id, name=device_id, caps=caps, cfg={}, pair_gen=1,
                        cfg_ver_wanted=1)
        db.session.add(device)
        db.session.flush()
    else:  # re-pairing hardware that was unsynced or removed earlier
        if device.purged:  # removed with all data: a brand-new meter
            device.name, device.info, device.cfg = device_id, "", {}
            device.purged = False
            device.data_autodel = device.events_autodel = device.sessions_autodel = False
            device.resync_pending = False
        else:  # unsynced, history kept: the admin chooses "continue" or "new meter"
            device.resync_pending = True
        device.removed_at = None
        device.disabled_at = None
        device.pair_gen = (device.pair_gen or 1) + 1
        device.caps = caps
        device.cfg_ver_wanted = (device.cfg_ver_wanted or 0) + 1
        device.last_state = {}
        device.last_seq = 0

    device.hw_sig = devconfig.hw_signature(caps)
    # Owner: the manager who made the pairing code (an admin's code = the admin's meter).
    creator = db.session.get(User, pc.created_by) if pc.created_by else None
    new_owner = creator.id if creator is not None and creator.role == "manager" else None
    if device.owner_fk != new_owner:
        if device.owner_fk is not None:  # hardware of another owner paired again: its viewers lose it
            from ..models import MeterViewer
            for link in MeterViewer.query.filter_by(device_fk=device.id).all():
                u = db.session.get(User, link.user_fk)
                if u is not None and u.manager_fk == device.owner_fk:
                    db.session.delete(link)
        device.owner_fk = new_owner
    secret = secrets.token_urlsafe(32)
    device.set_secret(secret)
    device.link_key = secrets.token_hex(16)  # mesh signing key (32 hex chars)
    device.link_up = 0
    device.fw = str(body.get("fw", ""))[:32]
    device.hw = str(body.get("hw", ""))[:64]
    try:
        device.proto = int(body.get("proto", 1))
    except (TypeError, ValueError):
        device.proto = 1
    device.paired_at = now()
    device.cfg_ver_applied = 0
    device.cfg_error = None
    ensure_device_defaults(device, reset=True)
    pc.used_at = now()
    pc.device_fk = device.id
    ingest.server_event(device, "paired", {"fw": device.fw, "via": body.get("_via")})
    if device.resync_pending:  # hardware that was unsynced paired again
        notify.notify(device, "meter_status", "Meter synced again (paired after unsync): "
                                              "choose continue or new meter in its Configuration")
    db.session.commit()
    log.info("Device %s paired%s", device_id, f" via {body.get('_via')}" if body.get("_via") else "")
    from ..services import mqtt_bridge
    device.net = {}  # a (re)paired meter follows the server's broker again
    db.session.commit()
    return 200, {"secret": secret, "link_key": device.link_key, "ws": WS_PATH, "time": now(),
                 "config": devconfig.to_device(device.cfg, device.cfg_ver_wanted, device.calib),
                 # "auto link": the MQTT broker for this meter (null = use the WebSocket)
                 "mqtt": mqtt_bridge.meter_config()}


@bp.post("/api/v1/pair")
@limiter.limit("10 per minute")
def pair():
    status, body = pair_device(request.get_json(silent=True))
    return jsonify(body), status


def _auth_device():
    """Return (device, close_code)."""
    header = request.headers.get("Authorization", "")
    if not header.startswith("Bearer ") or "." not in header:
        return None, 4401
    device_id, _, secret = header[7:].strip().partition(".")
    device = Device.query.filter_by(device_id=device_id.upper()).first()
    if device is None:
        return None, 4401
    if device.removed_at is not None:
        return device, 4403
    if not device.check_secret(secret):
        return None, 4401
    return device, None


_bad_logged = {}
_NONFINITE = re.compile(r"(?<![\w\"])-?(?:nan|inf(?:inity)?)(?![\w\"])", re.I)


def _repair_frame(data, device_id):
    """A frame that is not valid JSON (a cut-off message, or nan/inf written as text). It used to be dropped without a word, so a
    meter that kept sending the same broken batch looked connected but stored nothing. Now: log it (once a minute), read what can
    be read (non-finite numbers become null; a cut-off telemetry message keeps its complete items) and answer as usual."""
    text = data.decode("utf-8", "replace") if isinstance(data, (bytes, bytearray)) else str(data)
    msg = None
    try:
        msg = json.loads(_NONFINITE.sub("null", text))
        how = "non-finite numbers read as null"
    except ValueError:
        how = None
    if msg is None and text.startswith('{"t":"tel"') and '"items":[' in text:
        head, _, rest = text.partition('"items":[')
        items, pos, dec = [], 0, json.JSONDecoder()
        while True:
            rest_s = rest[pos:].lstrip(" ,")
            pos = len(rest) - len(rest_s)
            try:
                it, end = dec.raw_decode(rest_s)
            except ValueError:
                break
            if not isinstance(it, dict):
                break
            items.append(it)
            pos += end
        if items:
            msg, how = {"t": "tel", "items": items}, f"cut-off message: kept {len(items)} complete item(s)"
    if time.monotonic() - _bad_logged.get(device_id, -999) > 60:
        _bad_logged[device_id] = time.monotonic()
        log.warning("%s: a message of %d bytes is not valid JSON (%s); start %r end %r", device_id, len(text),
                    how or "dropped", text[:60], text[-60:])
    return msg if isinstance(msg, dict) else None


@sock.route(WS_PATH, bp=bp)
def device_ws(ws):
    device, close_code = _auth_device()
    if close_code is not None:
        log.info("WS rejected (%s) for %s", close_code,
                 device.device_id if device else request.headers.get("Authorization", "")[:20])
        # The close code is not visible in every WebSocket client library (the ESP32 one hides
        # it), so say it in a message first (docs/protocol.md §2).
        try:
            ws.send(json.dumps({"t": "bye", "code": close_code}))
        except ConnectionClosed:
            pass
        ws.close(reason=close_code, message="removed" if close_code == 4403 else "unauthorized")
        return
    # A meter stays connected for hours. Never keep a database connection checked out while
    # waiting for its next message: load the device per message and release the session after.
    device_pk, device_id = device.id, device.device_id
    conn = hub.Connection(device_pk, ws)
    hub.register(conn)
    ingest.on_connect(device, conn)
    db.session.remove()
    log.info("Device %s connected", device_id)
    last_rx = last_sweep = time.monotonic()
    reason = "connection_lost"
    try:
        while not conn.closed.is_set() and not hub.SHUTDOWN.is_set():
            while not conn.outbox.empty():
                ws.send(conn.outbox.get_nowait())
            if getattr(conn, "leaves", None) and time.monotonic() - last_sweep > 2:
                last_sweep = time.monotonic()
                mesh.sweep(conn)  # leaves (mesh) that went silent
            data = ws.receive(timeout=0.5)
            if data is None:
                if time.monotonic() - last_rx > OFFLINE_AFTER_S:
                    reason = "ping_timeout"
                    break
                continue
            last_rx = time.monotonic()
            try:
                msg = json.loads(data)
            except (TypeError, ValueError):
                msg = _repair_frame(data, device_id)
                if msg is None:
                    continue
            if not isinstance(msg, dict):
                continue
            try:
                device = db.session.get(Device, device_pk)
                if device is None or device.removed_at is not None:
                    conn.send({"t": "bye", "code": 4403})
                    conn.close(4403)
                    continue
                if not mesh.handle(conn, device, msg):  # messages relayed for leaf meters
                    ingest.handle(conn, device, msg)
            except Exception:
                log.exception("Error handling %s from %s", msg.get("t"), device_id)
                db.session.rollback()
            finally:
                db.session.remove()  # give the connection back to the pool
        while not conn.outbox.empty():  # flush (e.g. the `remove` command)
            ws.send(conn.outbox.get_nowait())
    except ConnectionClosed:
        pass
    finally:
        if getattr(conn, "leaves", None):
            mesh.gateway_gone(conn)
        replaced = conn.close_code == 4000
        # On server shutdown the device stays marked online; the next start records an
        # "offline (server down)" incident from last_seen (ingest.mark_all_offline_on_startup).
        if hub.unregister(conn) and not replaced and not hub.SHUTDOWN.is_set():
            try:
                fresh = db.session.get(Device, device_pk)
                if fresh is not None:
                    ingest.on_disconnect(fresh, reason)
            except Exception:
                log.exception("Error recording disconnect of %s", device_id)
                db.session.rollback()
            finally:
                db.session.remove()
        log.info("Device %s disconnected (%s)", device_id, reason)
        if conn.close_code and conn.close_code != 1000:
            try:
                ws.close(reason=conn.close_code)
            except Exception:
                pass


@bp.get("/api/v1/ota/<token>")
@limiter.limit("600 per minute")
def ota_download(token):
    """The firmware image for a meter: the one-time token of the update job is the only credential (docs/protocol.md §14.3).
    Only `Range: bytes=a-b` / `a-` is served (206): the meter fetches it in small pieces and resumes after a break. A request
    without a valid Range is refused (416): firmware before 1.2.8 that loaded the whole file in one go is not supported."""
    rng = (request.headers.get("Range") or "").strip()
    m = re.fullmatch(r"bytes=(\d+)-(\d*)", rng)
    if not m:
        abort(416)
    start, end = int(m.group(1)), (int(m.group(2)) if m.group(2) else None)
    job, fw = fw_svc.download(token, start)
    if job is None:
        abort(404)
    path = fw_svc.file_path(fw, fw.files["app"])
    if path is None:
        abort(404)
    total = os.path.getsize(path)
    if end is None or end >= total:
        end = total - 1
    if start >= total or end < start:
        resp = Response(status=416)
        resp.headers["Content-Range"] = f"bytes */{total}"
        return resp
    length = end - start + 1
    job_id, app = job.id, current_app._get_current_object()
    last = end == total - 1

    def body():  # streamed here (not send_file) to know when the whole file has gone out
        left = length
        with open(path, "rb") as fh:
            fh.seek(start)
            while left > 0:
                chunk = fh.read(min(16384, left))
                if not chunk:
                    break
                left -= len(chunk)
                yield chunk
        if last and left == 0:
            with app.app_context():  # also when the meter's own events do not arrive: the job follows the download itself
                fw_svc.download_done(job_id)
                db.session.remove()
    resp = Response(body(), status=206, mimetype="application/octet-stream")
    resp.headers["Content-Length"] = str(length)
    resp.headers["Accept-Ranges"] = "bytes"
    resp.headers["Content-Range"] = f"bytes {start}-{end}/{total}"
    resp.headers["Cache-Control"] = "no-store"
    return resp
