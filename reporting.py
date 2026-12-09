import csv
import io
import json
import sqlite3
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
from itertools import groupby
from operator import itemgetter
from pathlib import Path
from time import time

from far_tiles import KEEP_TILE_PLAN, validate_tile_plan


DEFAULT_DB = Path(__file__).resolve().parent / "data" / "ppe.sqlite3"
SAMPLE_SECONDS = 2
IMAGE_LIMIT = 2000
IMAGE_PAGE_SIZE = 24
LABELS = {
    "Ao": "Áo đồng phục", "Mu": "Mũ trùm đầu", "Khau trang": "Khẩu trang",
    "Ung": "Ủng", "Gang tay": "Găng tay", "Tap de": "Tạp dề",
    "Kinh": "Kính bảo hộ", "Tam che mat": "Tấm che mặt", "Bao giay": "Bao giày",
}
ALERT_LABELS = {"missing": "Thiếu", "review": "Cần kiểm tra"}
REVIEW_LABELS = {"present": "Có trang bị", "missing": "Thiếu trang bị", "unclear": "Ảnh chưa đủ rõ"}
REVIEW_JOIN = """LEFT JOIN ppe_reviews r ON r.id = (
    SELECT MAX(v.id) FROM ppe_reviews v WHERE v.event_id = i.event_id AND v.gear = i.gear
      AND v.evidence_revision = i.evidence_revision
)"""
SOURCES = {"rtsp": "Camera RTSP", "image": "Ảnh", "video": "Video"}
SCHEMA = """
CREATE TABLE IF NOT EXISTS capture_sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    started INTEGER NOT NULL,
    ended INTEGER
);
CREATE TABLE IF NOT EXISTS samples (
    id INTEGER PRIMARY KEY,
    session_id INTEGER NOT NULL REFERENCES capture_sessions(id),
    captured INTEGER NOT NULL,
    people INTEGER NOT NULL CHECK(people >= 0)
);
CREATE INDEX IF NOT EXISTS samples_by_time ON samples(captured);
CREATE INDEX IF NOT EXISTS samples_by_session ON samples(session_id, captured);
CREATE TABLE IF NOT EXISTS sample_equipment (
    sample_id INTEGER NOT NULL REFERENCES samples(id),
    gear TEXT NOT NULL,
    found INTEGER NOT NULL CHECK(found >= 0),
    PRIMARY KEY(sample_id, gear)
);
CREATE TABLE IF NOT EXISTS ppe_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id INTEGER NOT NULL REFERENCES capture_sessions(id),
    captured INTEGER NOT NULL,
    jpeg BLOB
);
CREATE INDEX IF NOT EXISTS ppe_events_by_time ON ppe_events(captured);
CREATE INDEX IF NOT EXISTS ppe_event_photos ON ppe_events(id) WHERE jpeg IS NOT NULL;
CREATE TABLE IF NOT EXISTS ppe_event_items (
    event_id INTEGER NOT NULL REFERENCES ppe_events(id),
    gear TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('missing', 'review')),
    PRIMARY KEY(event_id, gear)
);
CREATE TABLE IF NOT EXISTS ppe_reviews (
    id INTEGER PRIMARY KEY,
    event_id INTEGER NOT NULL,
    gear TEXT NOT NULL,
    outcome TEXT NOT NULL CHECK(outcome IN ('present','missing','unclear')),
    reviewed_at INTEGER NOT NULL,
    FOREIGN KEY(event_id, gear) REFERENCES ppe_event_items(event_id, gear)
);
CREATE INDEX IF NOT EXISTS reviews_by_item ON ppe_reviews(event_id, gear, id);
CREATE TABLE IF NOT EXISTS detection_settings (
    id INTEGER PRIMARY KEY CHECK(id = 1),
    revision INTEGER NOT NULL,
    enabled TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS camera_policies (camera_id TEXT PRIMARY KEY, enabled TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS camera_tile_plans (camera_id TEXT PRIMARY KEY, plan TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS uniform_samples (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL, mime TEXT NOT NULL, views INTEGER NOT NULL,
    features BLOB NOT NULL, thumbnail BLOB NOT NULL, original BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS uniform_schedules (
    camera_id TEXT PRIMARY KEY, revision INTEGER NOT NULL, shifts TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS uniform_event_context (
    event_id INTEGER PRIMARY KEY REFERENCES ppe_events(id), shift TEXT NOT NULL, samples TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS event_photo_quality (
    event_id INTEGER PRIMARY KEY REFERENCES ppe_events(id), score INTEGER NOT NULL,
    revision INTEGER NOT NULL, captured INTEGER NOT NULL, gears TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS capture_runtime (
    session_id INTEGER PRIMARY KEY REFERENCES capture_sessions(id),
    updated INTEGER NOT NULL,
    metrics TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS session_cameras (
    session_id INTEGER PRIMARY KEY REFERENCES capture_sessions(id),
    camera_id TEXT NOT NULL,
    camera_name TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS sessions_by_camera ON session_cameras(camera_id, session_id);
CREATE TABLE IF NOT EXISTS camera_profiles (
    camera_id TEXT PRIMARY KEY, revision INTEGER NOT NULL, site TEXT NOT NULL,
    kitchen TEXT NOT NULL, zones TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS operator_audit (
    id INTEGER PRIMARY KEY, happened INTEGER NOT NULL, actor TEXT NOT NULL,
    action TEXT NOT NULL, site TEXT NOT NULL, target TEXT NOT NULL
);
"""


def connect(path):
    db = sqlite3.connect(path, timeout=5)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    return db


def initialize(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(connect(path)) as db:
        db.execute("PRAGMA journal_mode = WAL")
        db.executescript(SCHEMA)
        with db:
            db.execute("INSERT OR IGNORE INTO detection_settings VALUES (1, 0, ?)",
                       (json.dumps(list(LABELS)),))
            if db.execute("PRAGMA user_version").fetchone()[0] < 1:
                legacy = db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'glove_events'").fetchone()
                if legacy:
                    db.execute("INSERT INTO ppe_events (id, session_id, captured, jpeg) SELECT id, session_id, captured, jpeg FROM glove_events")
                    db.execute("INSERT INTO ppe_event_items(event_id, gear, status) "
                               "SELECT id, 'Gang tay', 'missing' FROM glove_events")
                db.execute("PRAGMA user_version = 1")
            if db.execute("PRAGMA user_version").fetchone()[0] < 2:
                db.execute("ALTER TABLE ppe_events ADD COLUMN episode_key TEXT")
                db.execute("ALTER TABLE ppe_event_items ADD COLUMN status_at INTEGER")
                db.execute("CREATE UNIQUE INDEX episode_per_session ON ppe_events(session_id, episode_key)")
                db.execute("PRAGMA user_version = 2")
            if db.execute("PRAGMA user_version").fetchone()[0] < 3:
                db.execute("ALTER TABLE ppe_event_items ADD COLUMN evidence_revision INTEGER NOT NULL DEFAULT 1")
                db.execute("ALTER TABLE ppe_event_items ADD COLUMN zone TEXT")
                db.execute("ALTER TABLE ppe_event_items ADD COLUMN shift TEXT")
                db.execute("ALTER TABLE ppe_reviews ADD COLUMN evidence_revision INTEGER NOT NULL DEFAULT 1")
                db.execute("ALTER TABLE ppe_reviews ADD COLUMN actor TEXT")
                db.execute("ALTER TABLE session_cameras ADD COLUMN site TEXT NOT NULL DEFAULT ''")
                db.execute("ALTER TABLE session_cameras ADD COLUMN kitchen TEXT NOT NULL DEFAULT ''")
                db.execute("ALTER TABLE sample_equipment ADD COLUMN eligible INTEGER")
                db.execute("ALTER TABLE uniform_samples ADD COLUMN site TEXT NOT NULL DEFAULT ''")
                db.execute("CREATE INDEX IF NOT EXISTS sessions_by_site ON session_cameras(site, session_id)")
                db.execute("PRAGMA user_version = 3")


def _settings(db, camera_id):
    row = db.execute("""SELECT d.revision, COALESCE(p.enabled, d.enabled) AS enabled, p.camera_id IS NULL AS inherited, t.plan
        FROM detection_settings d LEFT JOIN camera_policies p ON p.camera_id = :camera
        LEFT JOIN camera_tile_plans t ON t.camera_id = :camera WHERE d.id = 1""", {"camera": camera_id}).fetchone()
    return {"revision": row["revision"], "enabled": json.loads(row["enabled"]),
            "inherited": bool(camera_id and row["inherited"]),
            "tile_plan": json.loads(row["plan"]) if row["plan"] is not None else None}


def read_settings(path, camera_id=None):
    with closing(connect(path)) as db:
        return _settings(db, camera_id)


def write_settings(path, enabled, revision, camera_id=None, *, tile_plan=KEEP_TILE_PLAN):
    inherit = camera_id is not None and enabled is None
    if (type(revision) is not int or not 0 <= revision < 2**63 - 1 or (not inherit and
            (not isinstance(enabled, list) or any(not isinstance(key, str) or key not in LABELS for key in enabled)))):
        raise ValueError("Danh sách trang bị hoặc phiên bản cấu hình không hợp lệ.")
    if tile_plan is not KEEP_TILE_PLAN:
        if camera_id is None:
            raise ValueError("Chọn camera để cài vùng quét góc xa.")
        tile_plan = validate_tile_plan(tile_plan)
    value = None if inherit else json.dumps([key for key in LABELS if key in enabled])
    with closing(connect(path)) as db, db:
        if not db.execute("UPDATE detection_settings SET revision = revision + 1 WHERE id = 1 AND revision = ?", (revision,)).rowcount:
            return None
        if camera_id is None:
            db.execute("UPDATE detection_settings SET enabled = ? WHERE id = 1", (value,))
        elif inherit:
            db.execute("DELETE FROM camera_policies WHERE camera_id = ?", (camera_id,))
        else:
            db.execute("""INSERT INTO camera_policies VALUES (?, ?) ON CONFLICT(camera_id)
                          DO UPDATE SET enabled = excluded.enabled""", (camera_id, value))
        if tile_plan is None:
            db.execute("DELETE FROM camera_tile_plans WHERE camera_id = ?", (camera_id,))
        elif tile_plan is not KEEP_TILE_PLAN:
            db.execute("""INSERT INTO camera_tile_plans VALUES (?, ?) ON CONFLICT(camera_id)
                          DO UPDATE SET plan = excluded.plan""", (camera_id, json.dumps(tile_plan)))
        return _settings(db, camera_id)


class ObservationLog:
    def __init__(self, path, source, labels, *, started, image_limit=0, camera_id=None, camera_name=None,
                 site="", kitchen=""):
        initialize(path)
        self.path = path
        self.labels = sorted(set(labels) & LABELS.keys())
        self.image_limit = image_limit
        with closing(connect(path)) as db, db:
            self.session_id = db.execute(
                "INSERT INTO capture_sessions (source, started) VALUES (?, ?)",
                (source, started),
            ).lastrowid
            if camera_id is not None:
                db.execute("INSERT INTO session_cameras(session_id,camera_id,camera_name,site,kitchen) VALUES (?,?,?,?,?)",
                           (self.session_id, camera_id, camera_name, site, kitchen))

    def record(self, captured, people, *, enabled=None, runtime=None, eligible=None):
        counts = Counter(item for equipment in people for item in equipment)
        with closing(connect(self.path)) as db, db:
            sample_id = db.execute(
                "INSERT INTO samples (session_id, captured, people) VALUES (?, ?, ?)",
                (self.session_id, captured, len(people)),
            ).lastrowid
            db.executemany(
                "INSERT INTO sample_equipment(sample_id,gear,found,eligible) VALUES (?,?,?,?)",
                ((sample_id, label, counts[label], eligible.get(label, 0) if eligible is not None else None)
                 for label in self.labels if enabled is None or label in enabled),
            )
            if runtime is not None:
                db.execute("""
                    INSERT INTO capture_runtime VALUES (?, ?, ?)
                    ON CONFLICT(session_id) DO UPDATE SET updated = excluded.updated, metrics = excluded.metrics
                """, (self.session_id, captured, json.dumps(runtime)))

    def record_events(self, captured, records, *, uniform_shift=None, photos=None, contexts=None):
        with closing(connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            created = set()
            for episode_key, items, photo in records:
                existing = db.execute("SELECT id FROM ppe_events WHERE session_id = ? AND episode_key = ?",
                                      (self.session_id, episode_key)).fetchone()
                event_id = existing["id"] if existing else db.execute("""
                    INSERT INTO ppe_events (session_id, episode_key, captured, jpeg) VALUES (?, ?, ?, ?)
                """, (self.session_id, episode_key, captured, photo if self.image_limit else None)).lastrowid
                if not existing:
                    created.add(episode_key)
                zone, shift = (contexts or {}).get(episode_key, (None, None))
                for gear, status in items.items():
                    changed = db.execute("""
                        INSERT INTO ppe_event_items(event_id,gear,status,status_at,zone,shift) VALUES (?,?,?,?,?,?)
                        ON CONFLICT(event_id, gear) DO UPDATE SET status=excluded.status, status_at=excluded.status_at,
                        evidence_revision=ppe_event_items.evidence_revision+1, zone=excluded.zone, shift=excluded.shift
                        WHERE ppe_event_items.status = 'review' AND excluded.status = 'missing'
                    """, (event_id, gear, status, captured, zone, shift)).rowcount
                    if changed and gear == "Ao" and uniform_shift and status == "review":
                        db.execute("INSERT OR IGNORE INTO uniform_event_context VALUES (?,?,?)",
                                   (event_id, uniform_shift["name"], json.dumps(uniform_shift["samples"])))
                    if changed and status == "missing" and photo and self.image_limit:
                        previous_photo = db.execute(
                            "SELECT jpeg IS NOT NULL FROM ppe_events WHERE id=?", (event_id,)).fetchone()[0]
                        db.execute("UPDATE ppe_events SET jpeg = ? WHERE id = ?", (photo, event_id))
                        if previous_photo:
                            db.execute("UPDATE ppe_event_items SET evidence_revision=evidence_revision+1 "
                                       "WHERE event_id=? AND gear<>?", (event_id, gear))
            if self.image_limit:
                for key, (score, jpeg, gears) in (photos or {}).items():
                    event = db.execute("SELECT id, jpeg IS NOT NULL FROM ppe_events WHERE session_id=? AND episode_key=?",
                                       (self.session_id, key)).fetchone()
                    if not event or (not event[1] and key not in created):
                        continue
                    old = db.execute("SELECT gears FROM event_photo_quality WHERE event_id=?", (event[0],)).fetchone()
                    improved = db.execute("""INSERT INTO event_photo_quality VALUES (?,?,1,?,?)
                        ON CONFLICT(event_id) DO UPDATE SET score=excluded.score, revision=revision+1,
                        captured=excluded.captured, gears=excluded.gears WHERE excluded.score > score""",
                        (event[0], score, captured, json.dumps(gears))).rowcount
                    if improved:
                        db.execute("UPDATE ppe_events SET jpeg=? WHERE id=?", (jpeg, event[0]))
                        if old or (event[1] and key not in created):
                            # Before ranked photos existed the image could support any item on the event.
                            prior = (json.loads(old["gears"]) if old else
                                     [row[0] for row in db.execute("SELECT gear FROM ppe_event_items WHERE event_id=?", (event[0],))])
                            affected = set(prior) | set(gears)
                            db.executemany("UPDATE ppe_event_items SET evidence_revision=evidence_revision+1 "
                                           "WHERE event_id=? AND gear=?", ((event[0], gear) for gear in affected))
                db.execute("""
                    UPDATE ppe_events SET jpeg = NULL WHERE jpeg IS NOT NULL AND id < (
                        SELECT id FROM ppe_events WHERE jpeg IS NOT NULL ORDER BY id DESC LIMIT 1 OFFSET ?
                    )
                """, (self.image_limit - 1,))

    def close(self):
        with closing(connect(self.path)) as db, db:
            db.execute("UPDATE capture_sessions SET ended = ? WHERE id = ? AND ended IS NULL",
                       (int(time()), self.session_id))

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


def site_filter(sites, column, params):
    if sites is None:
        return "1"
    params.extend(sites)
    return f"{column} IN ({','.join('?' for _ in sites)})" if sites else "0"


def add_audit(db, actor, action, site, target):
    db.execute("INSERT INTO operator_audit(happened,actor,action,site,target) VALUES (?,?,?,?,?)",
               (int(time()), actor, action, site or "", str(target)))


def review_item(path, event_id, gear, outcome, previous, *, evidence_revision=None, actor=None, sites=None):
    if (type(event_id) is not int or not 0 < event_id < 2**63 or not isinstance(gear, str) or gear not in LABELS
            or not isinstance(outcome, str) or outcome not in REVIEW_LABELS or type(previous) is not int or previous < 0):
        raise ValueError()
    with closing(connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        params = [event_id, gear]
        scope = site_filter(sites, "c.site", params)
        item = db.execute(f"""SELECT i.evidence_revision, c.site FROM ppe_event_items i
            JOIN ppe_events e ON e.id=i.event_id LEFT JOIN session_cameras c ON c.session_id=e.session_id
            WHERE i.event_id=? AND i.gear=? AND {scope}""", params).fetchone()
        if not item:
            raise ValueError()
        version = item["evidence_revision"]
        if evidence_revision is not None and (type(evidence_revision) is not int or evidence_revision != version):
            return None
        latest = db.execute("SELECT id,outcome,reviewed_at FROM ppe_reviews WHERE event_id=? AND gear=? "
                            "AND evidence_revision=? ORDER BY id DESC LIMIT 1", (event_id, gear, version)).fetchone()
        if latest and latest["outcome"] == outcome:
            return {"review_id": latest["id"], "reviewed_at": latest["reviewed_at"]}
        if previous != (latest["id"] if latest else 0):
            return None
        reviewed_at = int(time())
        revision = db.execute(
            "INSERT INTO ppe_reviews(event_id,gear,outcome,reviewed_at,evidence_revision,actor) VALUES (?,?,?,?,?,?)",
            (event_id, gear, outcome, reviewed_at, version, actor)).lastrowid
        if actor:
            add_audit(db, actor, "event.review", item["site"], f"{event_id}/{gear}")
        return {"review_id": revision, "reviewed_at": reviewed_at}


def list_events(path, start, end, session_id=None, camera_id=None, *, before=None, gear=None, outcome=None, sites=None):
    filters = ["s.captured >= ?", "s.captured < ?"]
    params = [start, end]
    filters.append(site_filter(sites, "c.site", params))
    if camera_id is not None:
        filters.append("c.camera_id = ?")
        params.append(camera_id)
    if session_id is not None:
        filters.append("s.session_id = ?")
        params.append(session_id)
    if before is not None:
        filters.append("s.id < ?")
        params.append(before)
    if gear is not None or outcome is not None:
        item_filters = ["i.event_id = s.id"]
        if gear is not None:
            item_filters.append("i.gear = ?")
            params.append(gear)
        if outcome == "pending":
            item_filters.append("r.id IS NULL")
        elif outcome is not None:
            item_filters.append("r.outcome = ?")
            params.append(outcome)
        join = REVIEW_JOIN if outcome is not None else ""
        filters.append(f"EXISTS (SELECT 1 FROM ppe_event_items i {join} WHERE {' AND '.join(item_filters)})")
    with closing(connect(path)) as db, db:
        db.execute("BEGIN")
        rows = [dict(row) for row in db.execute(f"""
            SELECT s.id, s.session_id, s.captured, s.jpeg IS NOT NULL AS has_photo, c.camera_id, c.camera_name,
                   c.site, c.kitchen,
                   q.captured AS photo_at, q.revision AS photo_revision, q.gears AS photo_gears
            FROM ppe_events s LEFT JOIN session_cameras c ON c.session_id = s.session_id
            LEFT JOIN event_photo_quality q ON q.event_id = s.id
            WHERE {' AND '.join(filters)} ORDER BY s.id DESC LIMIT ?
        """, (*params, IMAGE_PAGE_SIZE + 1))]
        page = rows[:IMAGE_PAGE_SIZE]
        if page:
            by_id = {row["id"]: row for row in page}
            for row in page:
                row["photo_gears"] = json.loads(row["photo_gears"] or "[]")
                row["items"] = []
            placeholders = ",".join("?" for _ in by_id)
            for item in db.execute(f"""SELECT i.*, r.id AS review_id, r.outcome, r.reviewed_at, r.actor,
                u.shift AS uniform_shift, u.samples, EXISTS (SELECT 1 FROM ppe_reviews previous
                    WHERE previous.event_id=i.event_id AND previous.gear=i.gear
                      AND previous.evidence_revision<i.evidence_revision) AS previous_review
                FROM ppe_event_items i {REVIEW_JOIN}
                LEFT JOIN uniform_event_context u ON u.event_id=i.event_id AND i.gear='Ao'
                WHERE i.event_id IN ({placeholders}) ORDER BY i.gear""", tuple(by_id)):
                key, status = item["gear"], item["status"]
                by_id[item["event_id"]]["items"].append({"gear": key, "label": LABELS[key], "status": status,
                                                         "status_at": item["status_at"] or by_id[item["event_id"]]["captured"],
                                                         "status_label": ALERT_LABELS[status], "outcome": item["outcome"],
                                                         "review_id": item["review_id"] or 0, "reviewed_at": item["reviewed_at"],
                                                         "reviewer": item["actor"], "zone": item["zone"], "shift": item["shift"],
                                                         "evidence_revision": item["evidence_revision"],
                                                         "previous_review": bool(item["previous_review"] and not item["review_id"])})
                if item["uniform_shift"]:
                    by_id[item["event_id"]]["items"][-1]["uniform"] = {
                        "shift": item["uniform_shift"], "samples": json.loads(item["samples"])}
    return {"events": page, "next_before": page[-1]["id"] if len(rows) > IMAGE_PAGE_SIZE else None}


def read_image(path, image_id, *, sites=None):
    with closing(connect(path)) as db:
        params = [image_id]
        scope = site_filter(sites, "c.site", params)
        row = db.execute(f"SELECT e.jpeg FROM ppe_events e LEFT JOIN session_cameras c ON c.session_id=e.session_id "
                         f"WHERE e.id=? AND {scope}", params).fetchone()
    return row["jpeg"] if row is not None else None


def live_cameras(db, *, sites=None):
    params = []
    scope = site_filter(sites, "m.site", params)
    rows = db.execute(f"""
        SELECT r.session_id, r.updated, r.metrics, m.camera_id, m.camera_name
        FROM capture_runtime r JOIN capture_sessions c ON c.id = r.session_id
        LEFT JOIN session_cameras m ON m.session_id = c.id
        WHERE c.source = 'rtsp' AND c.ended IS NULL AND {scope}
        ORDER BY r.updated DESC, r.session_id DESC
    """, params)
    cameras = {}
    for row in rows:
        if row["camera_id"] not in cameras:
            cameras[row["camera_id"]] = {**json.loads(row["metrics"]), "session_id": row["session_id"],
                                         "updated": row["updated"], "camera_name": row["camera_name"]}
    return cameras


def summarize(path, start, end, session_id=None, camera_id=None, *, include_events=False, verified_only=False, sites=None):
    where = "s.captured >= ? AND s.captured < ?"
    window = (start, end)
    params = window
    if session_id is not None:
        where += " AND s.session_id = ?"
        params = (*window, session_id)
    if camera_id is not None:
        where += " AND s.session_id IN (SELECT session_id FROM session_cameras WHERE camera_id = ?)"
        params = (*params, camera_id)
    scoped = []
    if sites is not None:
        scope = site_filter(sites, "site", scoped)
        where += f" AND s.session_id IN (SELECT session_id FROM session_cameras WHERE {scope})"
        params = (*params, *scoped)
    step = max(3600, ((end - start + 43199) // 43200) * 3600)
    with closing(connect(path)) as db, db:
        db.execute("BEGIN")  # Read every metric from the same snapshot during a live capture.
        totals = dict(db.execute(f"""
            SELECT COUNT(*) AS samples, COALESCE(SUM(s.people), 0) AS people,
                   COUNT(DISTINCT s.session_id) AS sessions FROM samples s WHERE {where}
        """, params).fetchone())
        event_count, photo_revision = db.execute(f"""SELECT COUNT(*), COALESCE(SUM(q.revision),0)
            FROM ppe_events s LEFT JOIN event_photo_quality q ON q.event_id=s.id WHERE {where}""", params).fetchone()
        alert_stats = db.execute(f"""
            SELECT i.gear, COUNT(*) AS total, SUM(i.status = 'missing') AS confirmed
                 , COUNT(r.id) AS reviewed, COUNT(CASE WHEN r.outcome = 'present' THEN 1 END) AS present
                 , COUNT(CASE WHEN r.outcome = 'missing' THEN 1 END) AS missing
                 , SUM(i.evidence_revision) AS versions, MAX((SELECT MAX(history.id) FROM ppe_reviews history
                     WHERE history.event_id=i.event_id AND history.gear=i.gear)) AS latest_review
            FROM ppe_events s JOIN ppe_event_items i ON i.event_id = s.id {REVIEW_JOIN}
            WHERE {where} GROUP BY i.gear
        """, params).fetchall()
        alert_counts = {row["gear"]: row["total"] for row in alert_stats}
        event_revision = photo_revision + sum(row["versions"] + (row["latest_review"] or 0) for row in alert_stats)
        reviews = {row["gear"]: {"pending": row["total"] - row["reviewed"], "present": row["present"],
                                 "missing": row["missing"], "unclear": row["reviewed"] - row["present"] - row["missing"]}
                   for row in alert_stats}
        events = [dict(row) for row in db.execute(f"""
            SELECT s.id, s.session_id, s.captured, s.jpeg IS NOT NULL AS has_photo, i.gear, i.status,
                   COALESCE(i.status_at, s.captured) AS status_at, r.outcome, r.reviewed_at,
                   c.camera_id, c.camera_name, c.site, c.kitchen, i.zone, i.shift, r.actor AS reviewer
            FROM ppe_events s JOIN ppe_event_items i ON i.event_id = s.id {REVIEW_JOIN}
            LEFT JOIN session_cameras c ON c.session_id = s.session_id
            WHERE {where} {"AND r.outcome = 'missing'" if verified_only else ""} ORDER BY s.captured, s.id, i.gear
        """, params)] if include_events else []
        by_gear = {row["gear"]: row for row in db.execute(f"""
            SELECT e.gear, SUM(COALESCE(e.eligible,s.people)) AS people, SUM(e.found) AS found
            FROM samples s JOIN sample_equipment e ON e.sample_id = s.id
            WHERE {where} GROUP BY e.gear
        """, params)}
        trend = dict(db.execute(f"""
            SELECT (s.captured - ?) / ? AS bucket, SUM(s.people) AS people
            FROM samples s WHERE {where} GROUP BY bucket
        """, (start, step, *params)))
        session_params = list(window)
        session_scope = site_filter(sites, "m.site", session_params)
        sessions = [dict(row) for row in db.execute(f"""
            SELECT c.id, c.source, c.started, c.ended, m.camera_id, m.camera_name, m.site, m.kitchen, MAX(s.captured) AS last_sample,
                   COUNT(s.id) AS samples, SUM(s.people) AS people
            FROM samples s JOIN capture_sessions c ON c.id = s.session_id
            LEFT JOIN session_cameras m ON m.session_id = c.id
            WHERE s.captured >= ? AND s.captured < ? AND {session_scope}
            GROUP BY c.id ORDER BY last_sample DESC, c.id DESC
        """, session_params)]
        live_by_camera = live_cameras(db, sites=sites)
    camera_names = {}
    for row in sessions:
        if row["camera_id"]:
            camera_names.setdefault(row["camera_id"], row["camera_name"])
    equipment = [
        {"key": key, "label": label, "people": by_gear[key]["people"] if key in by_gear else 0,
         "found": by_gear[key]["found"] if key in by_gear else 0}
        for key, label in LABELS.items() if key in by_gear or key in alert_counts
    ]
    totals["found"] = sum(row["found"] for row in equipment)
    return {
        "start": start, "end": end, "session_id": session_id, "camera_id": camera_id, "cameras": camera_names,
        "totals": totals, "equipment": equipment,
        "event_count": event_count, "event_revision": event_revision, "alert_counts": alert_counts,
        "event_labels": LABELS, "events": events, "reviews": reviews, "review_labels": REVIEW_LABELS,
        "timeline": [{"start": timestamp, "people": trend.get(i, 0)}
                     for i, timestamp in enumerate(range(start, end, step))],
        "sessions": [{**row, "label": row["camera_name"] or SOURCES[row["source"]]} for row in sessions
                     if camera_id is None or row["camera_id"] == camera_id],
        "live": next(iter(live_by_camera.values()), None), "live_by_camera": live_by_camera,
        "sample_seconds": SAMPLE_SECONDS,
    }


def report_csv(report, *, verified_only=False):
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    # summarize orders each event's items together by captured, ID and gear.
    groups = groupby(report["events"], key=itemgetter("id"))
    if verified_only:
        writer.writerow(["Vi phạm đã xác minh", "Từ (UTC)", "Đến (UTC, không gồm)", "Camera", "Phiên"])
        writer.writerow(["", datetime.fromtimestamp(report["start"], timezone.utc).isoformat(),
                         datetime.fromtimestamp(report["end"], timezone.utc).isoformat(),
                         report["cameras"].get(report["camera_id"], report["camera_id"] or "Tất cả"), report["session_id"] or "Tất cả"])
        writer.writerow(["Mã sự kiện", "Camera", "Phiên", "Thời điểm (UTC)", "Trang bị thiếu", "Đối soát gần nhất (UTC)",
                         "Trường", "Bếp", "Khu vực", "Ca", "Người đối soát"])
        for event_id, items in groups:
            missing = [item for item in items if item["outcome"] == "missing"]
            if missing:
                row = missing[0]
                writer.writerow([event_id, row["camera_name"] or "Chưa gán", row["session_id"],
                                 datetime.fromtimestamp(row["captured"], timezone.utc).isoformat(),
                                 " | ".join(LABELS[item["gear"]] for item in missing),
                                 datetime.fromtimestamp(max(item["reviewed_at"] for item in missing), timezone.utc).isoformat(),
                                 row["site"] or "—", row["kitchen"] or "—", *context_columns(missing)])
        return output.getvalue().encode("utf-8-sig")
    writer.writerow(["Báo cáo quan sát bảo hộ"])
    for key, label in (("start", "Bắt đầu (UTC)"), ("end", "Kết thúc (UTC)")):
        writer.writerow([label, datetime.fromtimestamp(report[key], timezone.utc).isoformat()])
    writer.writerow(["Phiên", report["session_id"] or "Tất cả"])
    writer.writerow(["Camera", report["cameras"].get(report["camera_id"], report["camera_id"] or "Tất cả")])
    writer.writerow(["Khung đã lấy mẫu", report["totals"]["samples"]])
    writer.writerow(["Lượt quan sát người", report["totals"]["people"]])
    writer.writerow(["Sự kiện cảnh báo bảo hộ", report["event_count"]])
    writer.writerow([])
    writer.writerow(["Đối soát theo trang bị", "Cảnh báo", "Chờ đối soát", "Có trang bị", "Thiếu trang bị", "Ảnh chưa đủ rõ"])
    for key, label in LABELS.items():
        counts = report["reviews"].get(key, {})
        writer.writerow([label, report["alert_counts"].get(key, 0), counts.get("pending", 0),
                         counts.get("present", 0), counts.get("missing", 0), counts.get("unclear", 0)])
    writer.writerow([])
    writer.writerow(["Trang bị", "Lượt quan sát", "Phát hiện", "Chưa xác nhận", "Cảnh báo"])
    for row in report["equipment"]:
        writer.writerow([row["label"], row["people"], row["found"], row["people"] - row["found"],
                         report["alert_counts"].get(row["key"], 0)])
    writer.writerow([])
    writer.writerow(["Phiên", "Nguồn", "Mẫu gần nhất (UTC)", "Khung đã lấy mẫu", "Lượt quan sát"])
    for row in report["sessions"]:
        if report["session_id"] in (None, row["id"]):
            last_sample = datetime.fromtimestamp(row["last_sample"], timezone.utc).isoformat()
            writer.writerow([row["id"], row["label"], last_sample, row["samples"], row["people"]])
    writer.writerow([])
    writer.writerow(["Mã sự kiện", "Phiên", "Mở sự kiện (UTC)", "Trang bị", "Cảnh báo", "Ảnh trên dashboard", "Cập nhật món (UTC)",
                     "Kết luận đối soát", "Đối soát lúc (UTC)", "Camera", "Trường", "Bếp", "Khu vực", "Ca", "Người đối soát"])
    for event_id, entries in groups:
        items = list(entries)
        row = items[0]
        captured = datetime.fromtimestamp(row["captured"], timezone.utc).isoformat()
        writer.writerow([event_id, row["session_id"], captured, " | ".join(LABELS[item["gear"]] for item in items),
                         " | ".join(ALERT_LABELS[item["status"]] for item in items), "Có" if row["has_photo"] else "Không",
                         " | ".join(datetime.fromtimestamp(item["status_at"], timezone.utc).isoformat() for item in items),
                         " | ".join(REVIEW_LABELS.get(item["outcome"], "Chờ đối soát") for item in items),
                         " | ".join(datetime.fromtimestamp(item["reviewed_at"], timezone.utc).isoformat() if item["reviewed_at"] else "—" for item in items),
                         row["camera_name"] or "Chưa gán", row["site"] or "—", row["kitchen"] or "—", *context_columns(items)])
    writer.writerow([])
    writer.writerow(["Một người có thể được ghi nhận nhiều lần. Chưa xác nhận có thể do góc quay hoặc vật bị che."])
    return output.getvalue().encode("utf-8-sig")


def context_columns(items):
    return [" | ".join(row[field] or "—" for row in items) for field in ("zone", "shift", "reviewer")]
