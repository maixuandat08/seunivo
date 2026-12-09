"""Camera placement and time-based PPE requirements."""
import json
import re
from contextlib import closing
from datetime import datetime, timedelta, timezone
from reporting import LABELS, add_audit, connect


SITE = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
CLOCK = re.compile(r"(?:[01]\d|2[0-3]):[0-5]\d")
VN = timezone(timedelta(hours=7))


def local_minute(timestamp):
    local = datetime.fromtimestamp(timestamp, VN)
    return local.hour * 60 + local.minute


def minute(clock):
    if not isinstance(clock, str) or not CLOCK.fullmatch(clock):
        raise ValueError("Giờ phải có dạng HH:MM.")
    return 60 * int(clock[:2]) + int(clock[3:])


def covers(start, end, current):
    return start <= current < end if start < end else current >= start or current < end


def read_profile(db, camera):
    row = db.execute("SELECT revision,site,kitchen,zones FROM camera_profiles WHERE camera_id=?", (camera,)).fetchone()
    if row:
        return {**dict(row), "zones": json.loads(row["zones"])}
    return {"revision": 0, "site": "", "kitchen": "", "zones": []}


def camera_profile(path, camera):
    with closing(connect(path)) as db:
        return read_profile(db, camera)


def profiles_by_camera(db):
    return {row[0]: (row[1], row[2]) for row in db.execute(
        "SELECT camera_id,site,kitchen FROM camera_profiles")}


def name(value):
    if (not isinstance(value, str) or not 1 <= len(value.strip()) <= 64
            or not value.strip().isprintable() or value.strip()[0] in "=+-@"):
        raise ValueError("Tên bếp, khu vực hoặc ca không hợp lệ.")
    return value.strip()


def required(value):
    if (not isinstance(value, list) or not all(isinstance(v, str) and v in LABELS for v in value)
            or len(value) != len(set(value))):
        raise ValueError("Danh sách bảo hộ không hợp lệ.")
    return [key for key in LABELS if key in value]


def equipment_policy(data):
    enabled = required(data.get("enabled"))
    observed = required(data.get("observe_only", []))
    if set(observed) - set(enabled):
        raise ValueError("Chỉ có thể tắt cảnh báo cho nhóm trang bị được chọn trong vùng hoặc ca.")
    return {"enabled": enabled, "observe_only": observed}


def clean_profile(site, kitchen, zones):
    if not isinstance(site, str) or not SITE.fullmatch(site):
        raise ValueError("Mã trường dùng chữ thường, số và dấu gạch ngang.")
    kitchen = name(kitchen)
    cleaned = []
    if not isinstance(zones, list) or len(zones) > 12:
        raise ValueError("Mỗi camera có tối đa 12 khu vực.")
    for zone in zones:
        if not isinstance(zone, dict):
            raise ValueError("Dữ liệu khu vực không hợp lệ.")
        zone_name = name(zone.get("name"))
        if any(z["name"].casefold() == zone_name.casefold() for z in cleaned):
            raise ValueError("Tên khu vực phải khác nhau.")
        rect = zone.get("rect")
        if (not isinstance(rect, list) or len(rect) != 4
                or not all(type(v) is int and 0 <= v <= 100 for v in rect)
                or rect[0] >= rect[2] or rect[1] >= rect[3]):
            raise ValueError("Vùng cần tọa độ trái, trên, phải, dưới từ 0 đến 100%.")
        if any(max(rect[0], a[0]) < min(rect[2], a[2]) and max(rect[1], a[1]) < min(rect[3], a[3])
               for a in (z["rect"] for z in cleaned)):
            raise ValueError("Hai vùng của cùng một camera không được chồng nhau.")
        shifts = zone.get("shifts", [])
        if not isinstance(shifts, list) or len(shifts) > 8:
            raise ValueError("Mỗi khu vực có tối đa 8 ca.")
        schedule = []
        occupied = set()
        for shift in shifts:
            if not isinstance(shift, dict):
                raise ValueError("Dữ liệu ca không hợp lệ.")
            start, end = minute(shift.get("start")), minute(shift.get("end"))
            portion = {i for i in range(1440) if covers(start, end, i)}
            if occupied & portion:
                raise ValueError("Lịch ca trong cùng khu vực bị trùng giờ.")
            occupied.update(portion)
            schedule.append({"name": name(shift.get("name")), "start": shift["start"], "end": shift["end"],
                             **equipment_policy(shift)})
        cleaned.append({"name": zone_name, "rect": rect, **equipment_policy(zone), "shifts": schedule})
    return site, kitchen, cleaned


def save_profile(path, camera, revision, site, kitchen, zones, *, actor=None):
    if type(revision) is not int or not 0 <= revision < 2**63 - 1:
        raise ValueError("Phiên bản hồ sơ không hợp lệ.")
    site, kitchen, zones = clean_profile(site, kitchen, zones)
    with closing(connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        old = read_profile(db, camera)
        if old["revision"] != revision:
            return None
        if old["site"] != site:
            # Samples and their schedules are local to the school. Historical events retain their former site.
            db.execute("DELETE FROM uniform_schedules WHERE camera_id=?", (camera,))
            if old["site"]:
                db.execute("DELETE FROM camera_policies WHERE camera_id=?", (camera,))
                db.execute("DELETE FROM camera_tile_plans WHERE camera_id=?", (camera,))
        db.execute("""INSERT INTO camera_profiles(camera_id,revision,site,kitchen,zones) VALUES (?,?,?,?,?)
                   ON CONFLICT(camera_id) DO UPDATE SET revision=excluded.revision,site=excluded.site,
                   kitchen=excluded.kitchen,zones=excluded.zones""",
                   (camera, revision + 1, site, kitchen, json.dumps(zones)))
        if actor:
            add_audit(db, actor, "profile.save", site, camera)
        return read_profile(db, camera)


def active_zones(profile, at_minute, enabled, *, alerting=False):
    zones = []
    for zone in profile["zones"]:
        current = next((s for s in zone["shifts"] if covers(minute(s["start"]), minute(s["end"]), at_minute)), None)
        policy = current or zone
        gear = enabled.intersection(policy["enabled"])
        if alerting:
            gear.difference_update(policy.get("observe_only", ()))
        zones.append((zone["rect"], zone["name"], current["name"] if current else None, gear))
    return zones


def locate(box, shape, zones):
    height, width = shape[:2]
    left, top, right, bottom = box
    x = min((left + right) * 50 / width, 99.9999)
    y = min(bottom * 100 / height, 99.9999)
    return next(((name, shift, enabled) for (l, t, r, b), name, shift, enabled in zones
                 if l <= x < r and t <= y < b), (None, None, set()))


def audit(path, actor, action, site, target):
    with closing(connect(path)) as db, db:
        add_audit(db, actor, action, site, target)
