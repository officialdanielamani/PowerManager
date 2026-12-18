"""Per-user settings kept in the UserPref table (a new table needs no database migration)."""
from ..extensions import db
from ..models import User, UserPref

CLEANUP_DEFAULT = {"del_unread": False, "del_unread_days": 120, "del_read": False, "del_read_days": 7}
VIEW_DEFAULT = {"status": "all", "meter": 0, "type": "", "sort": "new"}
STATUSES = ("all", "unread", "read")
SORTS = ("new", "old", "unread", "meter")
DAYS_MIN, DAYS_MAX = 1, 3650


def _row(user_id, key):
    return db.session.get(UserPref, (user_id, key))


def get(user, key, default):
    r = _row(user.id, key)
    out = dict(default)
    if r and isinstance(r.value, dict):
        out.update({k: v for k, v in r.value.items() if k in default})
    return out


def put(user, key, value):
    r = _row(user.id, key)
    if r:
        r.value = dict(value)
    else:
        db.session.add(UserPref(user_fk=user.id, key=key, value=dict(value)))


def cleanup(user):
    """Clean-up options of the user. A user who saved nothing yet keeps the old single option (both kinds, same days)."""
    if _row(user.id, "notif_cleanup") is None and user.notif_autodel:
        d = max(DAYS_MIN, min(DAYS_MAX, int(user.notif_autodel_days or 30)))
        return {"del_unread": True, "del_unread_days": d, "del_read": True, "del_read_days": d}
    return get(user, "notif_cleanup", CLEANUP_DEFAULT)


def parse_days(raw):
    raw = (raw or "").strip()
    if not raw.isdigit() or not DAYS_MIN <= int(raw) <= DAYS_MAX:
        return None
    return int(raw)


def users_with_cleanup():
    """Users whose notifications may be deleted by the daily job, with their options."""
    out = []
    for u in User.query.all():
        c = cleanup(u)
        if c["del_unread"] or c["del_read"]:
            out.append((u, c))
    return out
