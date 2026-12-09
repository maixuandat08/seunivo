import argparse
import os
import sqlite3
import sys
from collections import Counter, defaultdict, deque
from dataclasses import dataclass, field
from getpass import getpass
from math import isfinite
from pathlib import Path
from threading import Event, Lock, Thread
from time import perf_counter, sleep, time
from urllib.parse import urlsplit
from uuid import uuid4

from camera_metrics import CameraLoadMetrics, measure
from far_tiles import FarTileSchedule, TILE_IDS
from reporting import DEFAULT_DB, LABELS, SAMPLE_SECONDS, ObservationLog, initialize, read_settings
from gloves import assess_hands, visible_wrists
from kitchen_profiles import active_zones, camera_profile, locate, local_minute
from uniforms import UniformMatcher, torso_box, usable


ROOT = Path(__file__).resolve().parent
PREPARED_MODEL = ROOT / "models" / "kitchen-yoloe-expanded.pt"
APRON_MODEL = ROOT / "models" / "kitchen-apron.pt"
POSE_MODEL = ROOT / "models" / "yolo26n-pose.pt"
GARMENT_PROMPTS = ROOT / "models" / "garment-prompts.npz"
GLOVE_MODEL = ROOT / "models" / "glove-yolov8s.pt"
WINDOW = "Kiem tra dong phuc bep"
GEAR = {
    "chef jacket": "Ao",
    "chef coat": "Ao",
    "food processing smock": "Ao",
    "white work coat": "Ao",
    "chef hat": "Mu",
    "hairnet": "Mu",
    "hair net": "Mu",
    "bouffant cap": "Mu",
    "disposable hair cap": "Mu",
    "face mask": "Khau trang",
    "surgical mask": "Khau trang",
    "medical face mask": "Khau trang",
    "rubber boot": "Ung",
    "disposable glove": "Gang tay",
    "rubber glove": "Gang tay",
    "blue nitrile glove": "Gang tay",
    "surgical gloves": "Gang tay",
    "apron": "Tap de",
    "kitchen apron": "Tap de",
    "plastic apron": "Tap de",
    "safety goggles": "Kinh",
    "protective eyewear": "Kinh",
    "face shield": "Tam che mat",
    "clear face shield": "Tam che mat",
    "medical face shield": "Tam che mat",
    "disposable shoe cover": "Bao giay",
    "protective shoe cover": "Bao giay",
    "shoe wrapped in plastic": "Bao giay",
}
ITEMS = tuple(dict.fromkeys(GEAR.values()))
BARE_HAND = "bare hand"
GLOVE_GROUP = "Gang tay"
CONTEXT_LABELS = {
    "bare head", "baseball cap", "dress shirt", "flat cap",
    "ordinary glasses", "shoes", "sneaker", "t-shirt", "white collared shirt",
}
ORDINARY_SHIRTS = {"t-shirt", "dress shirt", "white collared shirt"}
WAIST_APRONS = {"waist apron", "black waist apron", "short apron", "apron tied around waist"}
LOWER_CLOTHES = {"black trousers", "black skirt"}
HEAD_GEAR = {"Mu", "Khau trang", "Kinh", "Tam che mat"}
FOOT_GEAR = {"Ung", "Bao giay"}
GARMENTS = {"Ao", "Tap de"}
ALERT_SECONDS = 2
MIN_OBSERVATIONS = 3
MAX_EVIDENCE_GAP = 2.5
TRACK_HOLD_SECONDS = 6
REACQUIRE_SECONDS = 20
REPORTED_HOLD_SECONDS = 90
GARMENT_PRESENT_HOLD_SECONDS = 30
LIVE_REVIEW_SECONDS = 8
LIVE_DIRECT_SECONDS = 4
LIVE_MIN_OBSERVATIONS = 6
LIVE_MIN_PERSON_WIDTH = 42
LIVE_MIN_PERSON_HEIGHT = 140
BODY_CROP_RECHECK_SECONDS = .75
PPE_SCANS = {
    320: (
        (HEAD_GEAR, (-0.10, -0.08, 1.10, 0.30)),
        (FOOT_GEAR, (-0.12, 0.54, 1.12, 1.12)),
    ),
    480: (({"Ao", "Gang tay", "Tap de"}, (-0.15, 0.16, 1.15, 0.84)),),
}
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}


@dataclass(frozen=True)
class Detection:
    name: str
    box: tuple[int, int, int, int]
    confidence: float = 1.0


def equipment_group(name):
    return GLOVE_GROUP if name == BARE_HAND else GEAR.get(name)


def selected_classes(names, classes, enabled):
    allowed = {None, *enabled}
    return [index for index in classes if equipment_group(names[index]) in allowed]


def tile_regions(image_shape):
    height, width = image_shape[:2]
    tile_width, tile_height = (width * 5 + 7) // 8, (height * 5 + 7) // 8
    return [(x, y, x + tile_width, y + tile_height)
            for y in (0, height - tile_height) for x in (0, width - tile_width)]


def equipment_owners(item, people):
    gear = equipment_group(item.name)
    x1, y1, x2, y2 = item.box
    x, y = (x1 + x2) / 2, (y1 + y2) / 2
    matches = []
    for i, person in enumerate(people):
        left, top, right, bottom = person.box
        height, width = bottom - top, right - left
        if gear in HEAD_GEAR:
            top, bottom = top - 0.10 * height, top + 0.45 * height
        elif gear == GLOVE_GROUP:
            # A hand can extend past the person detector's box.
            left, right = left - 0.16 * width, right + 0.16 * width
        elif gear in GARMENTS:
            top, bottom = top + 0.12 * height, top + 0.86 * height
        elif gear in FOOT_GEAR:
            left, right = left - 0.12 * width, right + 0.12 * width
            if gear == "Bao giay":
                # Plastic on the counter or well beyond the sole is not a worn cover.
                if y < top + 0.74 * height or y2 > bottom + 0.07 * height:
                    continue
            elif height >= 1.6 * width and y2 - y1 > 0.42 * height:
                # A box spanning the full trouser leg is too large for a kitchen boot.
                continue
            top, bottom = top + 0.52 * height, bottom + 0.12 * height
        if left <= x <= right and top <= y <= bottom:
            matches.append(i)
    return matches


def equipment_counts(detections, people, ambiguous=None, reliable_garments=None):
    observed = [Counter() for _ in people]
    for item in detections:
        if item.name in GEAR and GEAR[item.name] != GLOVE_GROUP:
            owners = equipment_owners(item, people)
            if len(owners) == 1:
                gear = GEAR[item.name]
                observed[owners[0]][gear] += 1
                if reliable_garments is not None and gear in GARMENTS and item.confidence >= 0.55:
                    reliable_garments[owners[0]].add(gear)
            elif ambiguous is not None:
                for owner in owners:
                    ambiguous[owner].add(GEAR[item.name])
    return observed


def observed_equipment(detections, hands=None):
    people = [item for item in detections if item.name == "person"]
    observations = [set(counts) for counts in equipment_counts(detections, people)]
    for person, seen in zip(people, observations):
        if hands and hands[person.box].status == "pair":
            seen.add(GLOVE_GROUP)
    return observations


def zoned_equipment(detections, hands, requirements):
    observed = observed_equipment(detections, hands)
    if requirements is None:
        return observed, None
    people = [item for item in detections if item.name == "person"]
    applicable = []
    eligible = Counter()
    for person, seen in zip(people, observed):
        zone, _, needs = requirements[person.box]
        applicable.append(seen & needs if zone is not None else set())
        if zone is not None:
            eligible.update(needs)
    return applicable, eligible


def compare_uniforms(frame, detections, matcher, unresolved, reasons=None):
    """With an active schedule only a reference match supplies positive shirt evidence."""
    people = [item for item in detections if item.name == "person"]
    kept = [item for item in detections if GEAR.get(item.name) != "Ao"]
    aprons = [item for item in kept if GEAR.get(item.name) == "Tap de"]
    crops, owners = [], []
    verdicts = {person.box: ("unclear", None) for person in people}
    height, width = frame.shape[:2]
    for index, person in enumerate(people):
        x, y, r, b = person.box
        chest = torso_box(person.box)
        area = max(1, (chest[2]-chest[0]) * (chest[3]-chest[1]))
        covered = any(max(0, min(chest[2], a.box[2])-max(chest[0], a.box[0])) *
                      max(0, min(chest[3], a.box[3])-max(chest[1], a.box[1])) > .20*area for a in aprons)
        if min(chest[2]-chest[0], chest[3]-chest[1]) < 32:
            reason = "Vùng áo dưới 32 px"
        elif x <= 1 or y <= 1 or r >= width-1 or b >= height-1:
            reason = "Người bị cắt ở mép hình"
        elif person.confidence < .55:
            reason = "Điểm nhận diện người thấp"
        elif covered:
            reason = "Tạp dề che vùng áo"
        elif (equipment_owners(Detection("chef coat", chest), people) != [index] or
              any(other is not person and box_iou(person.box, other.box) > .13 for other in people)):
            reason = "Khung người chồng lấn"
        else:
            reason = None
        if reason:
            if reasons is not None:
                reasons[person.box] = reason
            continue
        x, y, r, b = chest
        crop = frame[y:b,x:r]
        if usable(crop):
            crops.append(crop)
            owners.append(person)
        elif reasons is not None:
            reasons[person.box] = "Vùng áo quá tối hoặc cháy sáng"
    if crops:
        for person, verdict in zip(owners, matcher.compare(crops)):
            verdicts[person.box] = verdict
            if verdict[0] == "unclear" and reasons is not None:
                reasons[person.box] = "Độ giống mẫu chưa đủ phân biệt"
            if verdict[0] == "match":
                kept.append(Detection("chef coat", torso_box(person.box)))
    for box, (verdict, _) in verdicts.items():
        if verdict == "unclear":
            unresolved.add((box, "Ao"))
    return kept, verdicts


def region_box(person_box, region, image_shape):
    left, top, right, bottom = person_box
    width, height = right - left, bottom - top
    frame_height, frame_width = image_shape[:2]
    x1, y1, x2, y2 = region
    return (
        max(0, round(left + x1 * width)),
        max(0, round(top + y1 * height)),
        min(frame_width, round(left + x2 * width)),
        min(frame_height, round(top + y2 * height)),
    )


def box_iou(first, second):
    ax1, ay1, ax2, ay2 = first
    bx1, by1, bx2, by2 = second
    width = max(0, min(ax2, bx2) - max(ax1, bx1))
    height = max(0, min(ay2, by2) - max(ay1, by1))
    intersection = width * height
    union = (ax2 - ax1) * (ay2 - ay1) + (bx2 - bx1) * (by2 - by1) - intersection
    return intersection / union if union > 0 else 0


def distinct_person_boxes(detections):
    kept = []
    redundant = set()
    for i in sorted((i for i, hit in enumerate(detections) if hit.name == "person"),
                    key=lambda i: -detections[i].confidence):
        box = detections[i].box
        if any(box_iou(box, other) >= .90 for other in kept):
            redundant.add(i)
        else:
            kept.append(box)
    return [hit for i, hit in enumerate(detections) if i not in redundant]


@dataclass
class GearCheck:
    unseen_since: float | None = None
    observations: int = 0

    def interrupt(self):
        self.unseen_since = None
        self.observations = 0

    def evaluate(self, now, enough, bare_hand, wait, reported, *, observations):
        if enough:
            self.interrupt()
            return None
        self.observations += 1
        if self.unseen_since is None:
            self.unseen_since = now
        if wait and (now - self.unseen_since < wait or self.observations < observations):
            return None
        if bare_hand and reported != "missing":
            return "missing"
        if reported is None:
            return "review"
        return None


@dataclass
class PersonTrack:
    box: tuple[int, int, int, int]
    seen: float
    started: float = field(init=False)
    hand_votes: deque = field(default_factory=deque)
    last_bare: float | None = None
    checks: dict[str, GearCheck] = field(default_factory=dict)
    reported: dict[str, str] = field(default_factory=dict)
    episode_key: str | None = None
    photo_score: int = -1
    colours: tuple | None = None
    views: deque = field(default_factory=lambda: deque(maxlen=5))
    next_view: float = 0
    garment_seen: dict[str, float] = field(default_factory=dict)
    evidence_at: float | None = None
    velocity: tuple[float, float] = (0.0, 0.0)
    height_velocity: float = 0.0
    motion_samples: int = 0
    context: tuple = (None, None)
    station_views: deque = field(default_factory=lambda: deque(maxlen=8))

    def __post_init__(self):
        self.started = self.seen

    def predict(self, now):
        dt = min(MAX_EVIDENCE_GAP, max(0.0, now - self.seen))
        dx, dy = self.velocity[0] * dt, self.velocity[1] * dt
        x1, y1, x2, y2 = self.box
        return x1 + dx, y1 + dy, x2 + dx, y2 + dy

    def observe(self, box, now):
        dt = now - self.seen
        if dt > 0:
            vx = (box[0] + box[2] - self.box[0] - self.box[2]) / (2 * dt)
            vy = (box[1] + box[3] - self.box[1] - self.box[3]) / (2 * dt)
            dh = ((box[3] - box[1]) - (self.box[3] - self.box[1])) / dt
            if dt <= MAX_EVIDENCE_GAP:
                self.height_velocity = dh if not self.motion_samples else (self.height_velocity + dh) / 2
                self.motion_samples += 1
            else:
                self.height_velocity, self.motion_samples = 0.0, 0
            self.velocity = (vx, vy)
        self.box, self.seen = box, now

    def interrupt(self):
        self.evidence_at = None
        self.hand_votes.clear()
        self.last_bare = None
        for check in self.checks.values():
            check.interrupt()

    def mark_reported(self, items):
        self.reported.update(items)

    def confirmed_bare(self, hand, now, duration, confirmations):
        if not hand or hand.status == "pair" or (hand.status != "bare" and (hand.conflict or hand.gloves)):
            self.hand_votes.clear()
            self.last_bare = None
            return False
        direct = hand.status == "bare"
        if self.last_bare is None or now - self.last_bare > 1.5:
            self.hand_votes.clear()
        while self.hand_votes and now - self.hand_votes[0][0] > duration + 2.5:
            self.hand_votes.popleft()
        while self.hand_votes and not self.hand_votes[0][1]:
            self.hand_votes.popleft()
        if direct or self.hand_votes:
            self.hand_votes.append((now, direct))
        if not direct:
            return False
        self.last_bare = now
        votes = sum(positive for _, positive in self.hand_votes)
        return (votes >= confirmations and votes * 3 >= 2 * len(self.hand_votes)
                and now - self.hand_votes[0][0] >= duration)


def clothing_colours(frame, box):
    """Two coarse colour histograms of the torso and waist, held only in memory."""
    import numpy as np
    bins = []
    for top, bottom in ((0.32, 0.54), (0.57, 0.77)):
        x1, y1, x2, y2 = region_box(box, (0.28, top, 0.72, bottom), frame.shape)
        if min(x2 - x1, y2 - y1) < 8:
            return None
        patch = frame[y1:y2:max(1, (y2 - y1) // 12), x1:x2:max(1, (x2 - x1) // 12), :3] >> 6
        indexes = patch[:, :, 0] * 16 + patch[:, :, 1] * 4 + patch[:, :, 2]
        # Unit-length square-root histograms make overlap less sensitive to exposure and pose.
        bins.append(np.sqrt(np.bincount(indexes.ravel(), minlength=64) / indexes.size))
    return tuple(bins)


def same_head_partial(short, full):
    x, y, r, b = short
    l, t, right, bottom = full
    width, height = min(r - x, right - l), bottom - t
    return (width > 0 and 0 < b - y <= .68 * height and abs(y - t) <= .055 * height
            and min(r, right) - max(x, l) >= .72 * width
            and abs(x + r - l - right) <= .44 * width)


def returns_to_station(track, person, colours, now, provisional_start):
    if colours is None or now - track.seen > 14:
        return False
    if track.seen >= provisional_start:
        height = person.box[3] - person.box[1]
        if (not same_head_partial(track.box, person.box)
                or any(at >= provisional_start and box[3] - box[1] >= .80 * height
                       for box, _, at in track.station_views)):
            return False
    # A truncated box changes where both clothing strips are sampled. Compare to the
    # recent, steady views, including positions before a brief move within the station.
    for anchor, reference, captured in track.station_views:
        if (now - captured > 32 or box_iou(anchor, person.box) < .62
                or (now - track.seen > TRACK_HOLD_SECONDS and reference[0] @ reference[1] > .93)):
            continue
        similarity = [before @ after for before, after in zip(reference, colours)]
        if min(similarity) >= .86 and sum(similarity) >= 1.80:
            return True
    return False


def remember_station(track, person, colours, now):
    if not track.reported or colours is None or track.colours is None:
        return
    if box_iou(track.box, person.box) < .67 or now - track.seen > MAX_EVIDENCE_GAP:
        return
    if sum(before @ after for before, after in zip(track.colours, colours)) < 1.70:
        return
    # Refresh one matching view without crowding out an earlier clear part of the station.
    for index, (anchor, reference, _) in enumerate(track.station_views):
        if box_iou(anchor, person.box) >= .82 and min(before @ after for before, after in zip(reference, colours)) >= .88:
            track.station_views[index] = (anchor, reference, now)
            return
    track.station_views.append((person.box, colours, now))


def remove_truncated_duplicates(people):
    # A full-frame detection and a crop of the same head must not start two tracks.
    return [person for person in people if not any(other.confidence >= .55 and same_head_partial(person.box, other.box)
                                                   for other in people if other is not person)]


def plausible_return(track, person, colours, now):
    if colours is None or track.colours is None:
        return False
    a, b = track.box, person.box
    w, h = a[2] - a[0], a[3] - a[1]
    if min(w, h) <= 0:
        return False
    gap = now - track.seen
    bw, bh = b[2] - b[0], b[3] - b[1]
    dx = (b[0] + b[2] - a[0] - a[2]) / 2
    dy = (b[1] + b[3] - a[1] - a[3]) / 2
    nearby = (0.64 * w <= bw <= 1.56 * w and 0.70 * h <= bh <= 1.43 * h
              and abs(dx) <= 0.8 * w and abs(dy) <= 0.4 * h)
    if not nearby:
        # After a brief occlusion on an aisle, require the observed scale AND motion to continue.
        if not (0 < gap <= TRACK_HOLD_SECONDS and track.motion_samples >= 3 and track.reported
                and colours[0] @ colours[1] <= 0.93
                and 0.45 * h <= bh <= 1.8 * h and abs(bh - h - track.height_velocity * gap) <= 0.15 * h
                and abs(bw / w - bh / h) <= 0.20 and abs(dx - track.velocity[0] * gap) <= 0.35 * w
                and abs(dy - track.velocity[1] * gap) <= 0.20 * h):
            return False
    if gap > TRACK_HOLD_SECONDS and box_iou(a, b) < (0.50 if gap > REACQUIRE_SECONDS else 0.32):
        return False
    # After a longer absence a plain, uniform-coloured silhouette is not distinctive.
    if gap > REACQUIRE_SECONDS and (not track.reported or colours[0] @ colours[1] > 0.93):
        return False
    for view in (track.colours, *track.views):
        similarities = [before @ after for before, after in zip(view, colours)]
        if min(similarities) >= 0.90 and sum(similarities) >= 1.855:
            return True
    return False


class PPEAlerts:
    def __init__(self, *, strict=False):
        self.strict = strict
        self.tracks = []
        self.photo_candidates = []

    def update(self, detections, enabled, now, *, still_image=False, frame_shape=None, unresolved=None, frame=None,
               fresh_evidence=True, uncovered_aprons=None, visible_torsos=None, hands=None, requirements=None):
        self.photo_candidates = []
        if not enabled and not self.tracks:
            return []
        people = remove_truncated_duplicates([item for item in detections if item.name == "person"])
        colours = [clothing_colours(frame, p.box) if frame is not None and p.confidence >= 0.55 else None for p in people]
        ambiguous = [set() for _ in people]
        reliable_garments = [set() for _ in people]
        counts = equipment_counts(detections, people, ambiguous, reliable_garments)
        wait = 0 if still_image else ALERT_SECONDS
        confirmations = 1 if still_image else MIN_OBSERVATIONS
        if self.strict:
            wait, confirmations = LIVE_REVIEW_SECONDS, LIVE_MIN_OBSERVATIONS
        active = [track for track in self.tracks if now - track.seen <=
                  (TRACK_HOLD_SECONDS if track.colours is None else
                   REPORTED_HOLD_SECONDS if track.reported else REACQUIRE_SECONDS)]
        # At a crossing the next clear frame is better evidence than assigning a violation by a tie.
        uncertain = set()
        for left, first in enumerate(people):
            for right in range(left + 1, len(people)):
                if box_iou(first.box, people[right].box) >= 0.65:
                    uncertain.update((left, right))
        matches = []
        scores_by_person = defaultdict(list)
        for candidate, track in enumerate(active):
            if now - track.seen > TRACK_HOLD_SECONDS:
                continue
            predicted = track.predict(now)
            for index, person in enumerate(people):
                if now - track.seen > MAX_EVIDENCE_GAP and track.colours is not None:
                    continue  # Reacquire from position and clothing after an interruption.
                score = max(box_iou(predicted, person.box), 0.8 * box_iou(track.box, person.box))
                if score >= 0.3:
                    if track.colours is not None and colours[index] is not None:
                        # Two people can exchange the same box at a workstation.
                        if all(a @ b < 0.50 for a, b in zip(track.colours, colours[index])):
                            continue
                    matches.append((score, index, candidate))
                    scores_by_person[index].append(score)
        for index, scores in scores_by_person.items():
            scores.sort(reverse=True)
            if len(scores) > 1 and scores[0] - scores[1] < 0.08:
                uncertain.add(index)
        matches.sort(reverse=True)
        used = set()
        current = {}
        # Match by position within this camera only. A long absence starts a new track.
        for overlap, index, candidate in matches:
            if index not in uncertain and index not in current and candidate not in used:
                used.add(candidate)
                current[index] = active[candidate]
        # A return must be plausible in both directions. Similar uniforms alone are insufficient.
        returns = defaultdict(list)
        contenders = Counter()
        for index, person in enumerate(people):
            if index in current or index in uncertain:
                continue
            for candidate, track in enumerate(active):
                if candidate not in used and plausible_return(track, person, colours[index], now):
                    returns[index].append(candidate)
                    contenders[candidate] += 1
        for index, candidates in returns.items():
            if len(candidates) == 1 and contenders[candidates[0]] == 1:
                used.add(candidates[0])
                current[index] = active[candidates[0]]
            else:
                uncertain.add(index)

        # A provisional track can start while clothing is obscured. Reattach its event
        # when a later clear view agrees. An independently visible second person is ineligible.
        retired = set()
        dormant = [(k, tr) for k, tr in enumerate(active) if k not in used and tr.reported]
        if dormant:
            links = {}
            demand = Counter()
            for i, tr in current.items():
                if tr.episode_key or now - tr.started < MAX_EVIDENCE_GAP:
                    continue
                candidates = [k for k, old in dormant
                              if (old.seen < tr.started and plausible_return(old, people[i], colours[i], now))
                              or returns_to_station(old, people[i], colours[i], now, tr.started)]
                links[i] = candidates
                demand.update(candidates)
            for i, candidates in links.items():
                if not candidates:
                    continue
                if len(candidates) > 1 or demand[candidates[0]] > 1:
                    current[i].interrupt()
                    uncertain.add(i)
                    continue
                k = candidates[0]
                old, tr = active[k], current[i]
                tr.episode_key, tr.reported = old.episode_key, old.reported.copy()
                tr.photo_score = old.photo_score
                tr.station_views = old.station_views.copy()
                for gear, seen in old.garment_seen.items():
                    tr.garment_seen[gear] = max(seen, tr.garment_seen.get(gear, seen))
                retired.add(k)
        for index, track in enumerate(active):
            if GLOVE_GROUP not in enabled:
                track.hand_votes.clear()
                track.last_bare = None
            for gear in track.checks.keys() - enabled:
                del track.checks[gear]
            for gear in track.garment_seen.keys() - enabled:
                del track.garment_seen[gear]
            if index not in used or now - track.seen > MAX_EVIDENCE_GAP:
                track.interrupt()
        events = []
        for index, person in enumerate(people):
            if index in uncertain:
                continue
            track = current.get(index)
            if track is None:
                track = PersonTrack(person.box, now)
                active.append(track)
            if now >= track.next_view:
                remember_station(track, person, colours[index], now)
            track.observe(person.box, now)
            zone, shift, needed = requirements.get(person.box, (None, None, set())) if requirements is not None else (None, None, enabled)
            if track.context != (zone, shift):
                track.interrupt()
                track.garment_seen.clear()
                track.context = (zone, shift)
            if GLOVE_GROUP not in needed:
                track.hand_votes.clear()
                track.last_bare = None
            for gear in track.checks.keys() - needed:
                del track.checks[gear]
            if colours[index] is not None:
                track.colours = colours[index]
                if now >= track.next_view:
                    track.views.append(track.colours)
                    track.next_view = now + 1
            if track.evidence_at is not None and now - track.evidence_at > MAX_EVIDENCE_GAP:
                track.interrupt()
            if not fresh_evidence:
                continue
            track.evidence_at = now
            x1, y1, x2, y2 = person.box
            if person.confidence >= 0.55:
                for gear in reliable_garments[index] & needed:
                    track.garment_seen[gear] = now
            if self.strict and (person.confidence < 0.55 or x2 - x1 < LIVE_MIN_PERSON_WIDTH
                                or y2 - y1 < LIVE_MIN_PERSON_HEIGHT):
                track.interrupt()
                continue
            items = {}
            supported = {}
            for gear in ITEMS:
                if gear not in needed:
                    continue
                if gear == GLOVE_GROUP:
                    hand = hands.get(person.box) if hands else None
                    duration = LIVE_DIRECT_SECONDS if self.strict else wait
                    if track.confirmed_bare(hand, now, duration, confirmations):
                        supported[gear] = "missing"
                        if track.reported.get(gear) != "missing":
                            items[gear] = "missing"
                    continue
                enough = counts[index][gear] >= (2 if gear in FOOT_GEAR else 1)
                if gear not in track.checks:
                    track.checks[gear] = GearCheck()
                apron_missing = False
                if gear in GARMENTS and not enough and (self.strict or visible_torsos is not None):
                    recent = gear in track.garment_seen and now - track.garment_seen[gear] <= GARMENT_PRESENT_HOLD_SECONDS
                    if (person.box not in (visible_torsos or ())
                            or recent or (gear == "Ao" and counts[index]["Tap de"])):
                        track.checks[gear].interrupt()
                        continue
                if gear == "Tap de" and (self.strict or uncovered_aprons is not None):
                    apron_missing = person.box in (uncovered_aprons or ())
                    if not enough and not apron_missing:
                        track.checks[gear].interrupt()
                        continue
                clipped = frame_shape is not None and (
                    (gear in HEAD_GEAR and person.box[1] <= 1)
                    or (gear in FOOT_GEAR and person.box[3] >= frame_shape[0] - 1)
                )
                if self.strict and frame_shape is not None:
                    height, width = frame_shape[:2]
                    side_cut = x1 <= 2 or x2 >= width - 2
                    clipped |= ((gear in FOOT_GEAR and (y2 >= height - 3 or y2 - y1 < 1.6 * (x2 - x1)))
                                or (gear in GARMENTS and side_cut))
                inconclusive = unresolved and (person.box, gear) in unresolved
                if not enough and (clipped or gear in ambiguous[index] or inconclusive):
                    track.checks[gear].interrupt()
                    continue
                status = track.checks[gear].evaluate(now, enough, apron_missing, wait,
                                                     None, observations=confirmations)
                if status:
                    previous = track.reported.get(gear)
                    if previous != "missing" or status == "missing":
                        supported[gear] = status
                    if previous is None or (status == "missing" and previous != status):
                        items[gear] = status
            box = person.box
            if GLOVE_GROUP in supported:
                for hit in hands[person.box].bare:
                    l,t,r,b = hit.box
                    box = (min(box[0],l),min(box[1],t),max(box[2],r),max(box[3],b))
            if items:
                if track.episode_key is None:
                    track.episode_key = uuid4().hex
                events.append((track, box, items))
            if supported and track.episode_key:
                self.photo_candidates.append((track, box, supported))
        self.tracks = [tr for k, tr in enumerate(active) if k not in retired] if retired else active
        return events


def merge_equipment(detections):
    kept = [item for item in detections if item.name not in GEAR]
    gear = sorted((item for item in detections if item.name in GEAR), key=lambda item: -item.confidence)
    for item in gear:
        if not any(GEAR.get(other.name) == GEAR[item.name] and box_iou(other.box, item.box) >= 0.45
                   for other in kept):
            kept.append(item)
    return kept


def filter_headwear_confusions(detections, people, unresolved=None):
    """Suppress an accessory box almost entirely on the same person's cap."""
    hats = defaultdict(list)
    for item in detections:
        if GEAR.get(item.name) == "Mu":
            owners = equipment_owners(item, people)
            if len(owners) == 1:
                hats[owners[0]].append(item.box)
    kept = []
    for item in detections:
        gear = GEAR.get(item.name)
        if gear in {"Kinh", "Tam che mat"}:
            owners = equipment_owners(item, people)
            if len(owners) == 1:
                left, top, right, bottom = item.box
                area = (right - left) * (bottom - top)
                for l, t, r, b in hats[owners[0]]:
                    overlap = max(0, min(right, r) - max(left, l)) * max(0, min(bottom, b) - max(top, t))
                    if area > 0 and overlap >= .68 * area and bottom <= b + .22 * (b - t):
                        if unresolved is not None:
                            unresolved.add((people[owners[0]].box, gear))
                        break
                else:
                    kept.append(item)
                continue
        kept.append(item)
    return kept


def resolve_garments(detections, people, unresolved=None):
    garments = [(item, equipment_owners(item, people)) for item in detections if GEAR.get(item.name) in GARMENTS]
    rejected = {item for item, owners in garments if not owners}
    for item, owners in garments:
        if GEAR[item.name] != "Ao" or len(owners) != 1 or item.confidence >= 0.50:
            continue
        box = people[owners[0]].box
        if box[2] - box[0] < 52 or box[3] - box[1] < 160:
            rejected.add(item)
            if unresolved is not None:
                unresolved.add((box, "Ao"))
    garments = [(item, owners) for item, owners in garments if item not in rejected]
    for i, (item, owners) in enumerate(garments):
        if len(owners) != 1:
            continue
        for other, other_owners in garments[i + 1:]:
            if owners != other_owners or GEAR[item.name] == GEAR[other.name]:
                continue
            if box_iou(item.box, other.box) < 0.75:
                continue
            # One region cannot independently establish both garments. Abstain on close scores.
            if abs(item.confidence - other.confidence) <= 0.10:
                rejected.update((item, other))
                if unresolved is not None:
                    unresolved.update((people[owners[0]].box, gear) for gear in GARMENTS)
            else:
                weaker = min((item, other), key=lambda hit: hit.confidence)
                rejected.add(weaker)
                if unresolved is not None:
                    unresolved.add((people[owners[0]].box, GEAR[weaker.name]))
    return [item for item in detections if item not in rejected]


def read_detections(result, offset=(0, 0)):
    if result.boxes is None:
        return []
    x, y = offset
    return [
        Detection(result.names[int(label)], (int(left) + x, int(top) + y,
                                             int(right) + x, int(bottom) + y), confidence)
        for left, top, right, bottom, confidence, label in result.boxes.data.cpu().tolist()
    ]


def apron_verdict(hits, people, index):
    """A partial, contradictory or shared result cannot establish an uncovered torso."""
    left, top, right, bottom = people[index].box
    w, h = right - left, bottom - top
    positive = None
    negative = 0.0
    for hit in hits:
        if equipment_owners(Detection("apron", hit.box), people) != [index]:
            continue
        x1, y1, x2, y2 = hit.box
        if hit.name == "apron" and (positive is None or hit.confidence > positive.confidence):
            positive = hit
        elif hit.name == "no_apron":
            cx = ((x1 + x2) * 0.5 - left) / w
            if (0.34 <= cx <= 0.66 and x2 - x1 >= 0.45 * w and y2 - y1 >= 0.40 * h
                    and y1 <= top + 0.50 * h <= y2):
                negative = max(negative, hit.confidence)
    present = positive.confidence if positive else 0
    if present >= 0.55 and present - negative >= 0.20:
        return positive, False
    return None, negative >= 0.72 and present < 0.28


class ApronVerifier:
    def __init__(self):
        self.model = load_model(APRON_MODEL)
        self.classes = [i for i, name in self.model.names.items() if name in {"apron", "no_apron"}]
        if {self.model.names[i] for i in self.classes} != {"apron", "no_apron"}:
            raise ValueError("Mô hình kiểm tra tạp dề thiếu nhãn apron hoặc no_apron.")

    def check(self, frame, detections, device, half):
        people = [item for item in detections if item.name == "person"]
        observed = equipment_counts(detections, people)
        jobs = []
        for i, p in enumerate(people):
            x1, y1, x2, y2 = region_box(p.box, (0, 0, 1, 1), frame.shape)
            if not observed[i]["Tap de"] and p.confidence >= 0.55 and x2 - x1 >= 24 and y2 - y1 >= 72:
                jobs.append((i, x1, y1, x2, y2))
        positives, uncovered, waist_jobs = [], set(), []
        for start in range(0, len(jobs), 6):
            batch = jobs[start:start + 6]
            crops = [frame[y1:y2, x1:x2] for _, x1, y1, x2, y2 in batch]
            results = self.model.predict(crops, conf=0.20, classes=self.classes, device=device,
                                         imgsz=416, half=half, verbose=False)
            for result, (i, x, y, right, bottom) in zip(results, batch):
                apron, missing = apron_verdict(read_detections(result, (x, y)), people, i)
                distant = right - x < 42 or bottom - y < 140
                if apron is not None and (not distant or apron.confidence >= 0.65):
                    positives.append(apron)
                else:
                    waist = region_box(people[i].box, (-.10,.24,1.10,.86), frame.shape)
                    if min(waist[2] - waist[0], waist[3] - waist[1]) >= 24:
                        waist_jobs.append((i, waist))
                    if missing and not distant:
                        uncovered.add(people[i].box)
        # A short apron seen from the side can occupy only the bottom half of the crop.
        # The second view can verify presence or withhold an absence, never confirm missing.
        for start in range(0, len(waist_jobs), 6):
            batch = waist_jobs[start:start + 6]
            crops = [frame[y:b, x:r] for _, (x, y, r, b) in batch]
            results = self.model.predict(crops, conf=.25, classes=self.classes, device=device, imgsz=416,
                                         half=half, verbose=False)
            for result, (i, (x, y, _, _)) in zip(results, batch):
                person = people[i]
                apron, _ = apron_verdict(read_detections(result, (x, y)), people, i)
                if apron is not None and apron.confidence >= .64:
                    positives.append(apron)
                    uncovered.discard(person.box)
        return positives, uncovered


def clear_torso(points, width, height):
    # COCO left/right are anatomical. A frontal torso shows its left shoulder on the image right.
    if len(points) < 13 or width < 52 or height < 160:
        return False
    nose, left, right, hip_l, hip_r = (points[i] for i in (0, 5, 6, 11, 12))
    if min(point[2] for point in (nose, left, right, hip_l, hip_r)) < 0.65:
        return False
    shoulder_y = (left[1] + right[1]) / 2
    return (left[0] - right[0] >= max(22, 0.24 * width)
            and hip_l[0] > hip_r[0] and nose[1] < shoulder_y
            and (hip_l[1] + hip_r[1]) / 2 - shoulder_y >= max(42, 0.20 * height))


def clear_waist(crop, points):
    """A cropped waist or a featureless hip region cannot rule out a waist apron."""
    import cv2
    import numpy as np
    height, width = crop.shape[:2]
    left, right, knee_l, knee_r = points[11:15]
    hip_y = (left[1] + right[1]) / 2
    if (min(knee_l[2], knee_r[2]) < 0.60 or min(knee_l[1], knee_r[1]) - hip_y < 0.12 * height
            or hip_y > 0.72 * height):
        return False
    center = (left[0] + right[0]) / 2
    radius = 0.29 * abs(points[5][0] - points[6][0])
    waist = crop[max(0, round(hip_y)-4):min(height, round(hip_y+height*0.16)),
                 max(0, round(center-radius)):min(width, round(center+radius))]
    if min(waist.shape[:2]) < 12:
        return False
    low, high = np.percentile(cv2.cvtColor(waist, cv2.COLOR_BGR2GRAY), (10, 90))
    return high - low >= 12


class GarmentVisibility:
    def __init__(self):
        from ultralytics import YOLO
        self.model = YOLO(str(POSE_MODEL), task="pose")

    def check(self, frame, detections, enabled, uncovered, device, half, *, wrists=None):
        people = [hit for hit in detections if hit.name == "person"]
        counts = equipment_counts(detections, people)
        jobs = []
        for person, items in zip(people, counts):
            needs_shirt = "Ao" in enabled and not (items["Ao"] or items["Tap de"])
            if wrists is None and not needs_shirt and person.box not in uncovered:
                continue
            x, y, r, b = region_box(person.box, (0, 0, 1, 1), frame.shape)
            minimum = (LIVE_MIN_PERSON_WIDTH, LIVE_MIN_PERSON_HEIGHT) if wrists is not None else (52, 160)
            if r-x >= minimum[0] and b-y >= minimum[1] and person.confidence >= 0.55:
                jobs.append((person, x, y, r, b))
        visible, confirmed_uncovered = set(), set()
        for start in range(0, len(jobs), 6):
            batch = jobs[start:start+6]
            crops = [frame[y:b, x:r] for _, x, y, r, b in batch]
            results = self.model.predict(crops, imgsz=320, conf=0.45, device=device, half=half, verbose=False)
            for crop, result, (person, x, y, r, b) in zip(crops, results, batch):
                if result.keypoints is None:
                    continue
                boxes = result.boxes.xyxy.cpu().tolist()
                poses = result.keypoints.data.cpu().tolist()
                # A second pose inside this crop makes ownership of the visible clothing uncertain.
                if len(boxes) != 1 or len(poses) != 1 or box_iou(boxes[0], (0, 0, r-x, b-y)) < .55:
                    continue
                if wrists is not None:
                    wrists.extend(visible_wrists(person.box, poses[0], (x, y)))
                if clear_torso(poses[0], r-x, b-y):
                    visible.add(person.box)
                    if person.box in uncovered and clear_waist(crop, poses[0]):
                        confirmed_uncovered.add(person.box)
        return visible, confirmed_uncovered


class GloveVerifier:
    def __init__(self, weights=None):
        import torch
        from ultralytics import YOLO
        from ultralytics.nn.tasks import DetectionModel
        self.model = YOLO("yolov8s.yaml", task="detect")
        net = DetectionModel("yolov8s.yaml", nc=2, verbose=False)
        net.load_state_dict(torch.load(weights or GLOVE_MODEL, map_location="cpu", weights_only=True))
        net.names = {0: "rubber glove", 1: BARE_HAND}
        self.model.model = net.eval()

    def scan(self, frame, jobs, size, device, half):
        hits = []
        for start in range(0, len(jobs), 8):
            batch = jobs[start:start+8]
            crops = [frame[t:b,l:r] for l,t,r,b in batch]
            results = self.model.predict(crops, imgsz=size, conf=.22, device=device, half=half, verbose=False)
            for result, (l,t,_,_) in zip(results, batch):
                hits.extend(read_detections(result, (l,t)))
        return hits

    def check(self, frame, detections, wrists, device, half, *, audit=None):
        import cv2
        import numpy as np
        people = [hit for hit in detections if hit.name == "person"]
        with_wrists = {w.person for w in wrists}
        bodies = [region_box(p.box, (-.22,.08,1.22,.93), frame.shape) for p in people if p.box in with_wrists]
        height, width = frame.shape[:2]
        def wrist_crop(wrist, scale):
            pad = scale * wrist.radius
            l, t = max(0,round(wrist.x-pad)), max(0,round(wrist.y-pad))
            r, b = min(width,round(wrist.x+pad)), min(height,round(wrist.y+pad))
            if min(r-l,b-t) >= pad:
                return l, t, r, b
            return None

        crops = [crop for wrist in wrists if (crop := wrist_crop(wrist, 2.7)) is not None]
        body_hits = self.scan(frame, bodies, 416, device, half)
        hand_hits = self.scan(frame, crops, 320, device, half)
        blue_gloves = []
        paired_candidates = []
        for hit in detections:
            if GEAR.get(hit.name) != GLOVE_GROUP or hit.confidence < .65:
                continue
            paired_candidates.append(Detection("rubber glove", hit.box, hit.confidence))
            x,y,r,b = region_box(hit.box, (.15,.15,.85,.85), frame.shape)
            if min(r-x,b-y) < 10:
                continue
            hsv = cv2.cvtColor(frame[y:b,x:r], cv2.COLOR_BGR2HSV)
            blue = cv2.inRange(hsv, np.array([89,60,50]), np.array([125,255,255]))
            if cv2.countNonZero(blue) >= blue.size * .38:
                blue_gloves.append(Detection("rubber glove", hit.box, hit.confidence))
        verdicts = assess_hands(people, wrists, body_hits, closeups=hand_hits, blue_gloves=blue_gloves,
                                pair_gloves=paired_candidates, audit=audit)
        # On small hands, the arm plus a little context can be clearer than a very tight crop.
        # Recheck unconfirmed distant wrists, keeping the same two-view/ownership rules.
        retry = {w.person for w in wrists if 140 <= w.person[3] - w.person[1] < 480
                 and verdicts[w.person].status == "unclear" and not verdicts[w.person].conflict
                 and any(hit.name == BARE_HAND and hit.confidence >= .58
                         and hit.box[0] - w.radius * .3 <= w.x <= hit.box[2] + w.radius * .3
                         and hit.box[1] - w.radius * .3 <= w.y <= hit.box[3] + w.radius * .3 for hit in body_hits)}
        if retry:
            contextual = [crop for wrist in wrists if wrist.person in retry
                          and (crop := wrist_crop(wrist, 3.7)) is not None]
            close = self.scan(frame, contextual, 320, device, half)
            verified = assess_hands(people, wrists, body_hits, closeups=close, blue_gloves=blue_gloves,
                                    pair_gloves=paired_candidates, contextual=True, audit=audit)
            verdicts.update((box, verified[box]) for box in retry if verified[box].status == "bare")
        return verdicts


def crop_garment(hit, hits, person_box, needed, confidence):
    left, top, right, bottom = person_box
    width, height = right - left, bottom - top
    if hit.name in WAIST_APRONS and "Tap de" in needed:
        x1, y1, x2, y2 = hit.box
        if not (0.27 * height <= y1 - top <= 0.59 * height and y2 - top >= 0.52 * height
                and x2 - x1 >= 0.30 * width):
            return None
        name, threshold, alternatives = "apron", 0.39, LOWER_CLOTHES
    elif (hit.name == "white chef uniform" or GEAR.get(hit.name) == "Ao") and "Ao" in needed:
        name, alternatives = "chef coat", ORDINARY_SHIRTS
        threshold = 0.35 if hit.name == "white chef uniform" else 0.50
    else:
        return None
    if height < 160 or width < 52:
        threshold = max(0.55, threshold)
    if hit.confidence < max(confidence, threshold):
        return None
    if any(other.name in alternatives and box_iou(other.box, hit.box) >= 0.4
           and other.confidence + 0.10 >= hit.confidence for other in hits):
        return None
    return Detection(name, hit.box, hit.confidence)


class GarmentCropDetector:
    """Use extra offline text prompts only on clothing crops, preserving the main detector's classes."""
    def __init__(self):
        import numpy as np
        import torch
        self.model = load_model(None)
        with np.load(GARMENT_PROMPTS, allow_pickle=False) as saved:
            names = list(self.model.names.values()) + saved["names"].tolist()
            original = self.model.model.pe
            extra = torch.from_numpy(saved["embeddings"]).to(original)
            self.model.model.set_classes(names, torch.cat((original, extra), dim=1))
        prompts = WAIST_APRONS | LOWER_CLOTHES | ORDINARY_SHIRTS | {"white chef uniform"}
        self.classes = [i for i, name in self.model.names.items() if name in prompts or GEAR.get(name) == "Ao"]

    def check(self, frame, detections, people, enabled, device, half, confidence):
        jobs = []
        for i, counts in enumerate(equipment_counts(detections, people)):
            needed = enabled - set(counts)
            if not needed:
                continue
            x, y, r, b = region_box(people[i].box, (0, 0.05, 1, 0.65), frame.shape)
            if r - x >= 24 and b - y >= 40:
                jobs.append((i, needed, x, y, r, b))
        extra = []
        for start in range(0, len(jobs), 6):
            batch = jobs[start:start + 6]
            crops = [frame[y:b, x:r] for _, _, x, y, r, b in batch]
            results = self.model.predict(crops, imgsz=480, conf=min(confidence, 0.2), classes=self.classes,
                                         device=device, half=half, verbose=False)
            for result, (i, needed, x, y, _, _) in zip(results, batch):
                hits = read_detections(result, (x, y))
                for hit in hits:
                    garment = crop_garment(hit, hits, people[i].box, needed, confidence)
                    if garment is not None and equipment_owners(garment, people) == [i]:
                        extra.append(garment)
        return extra


def confirmed_crop_gear(detections, people, confidence, *, views=()):
    """Gear supported by current pixels and assigned unambiguously to one person."""
    pending = set()
    stable = resolve_garments(merge_equipment(detections), people, pending)
    stable = filter_headwear_confusions(stable, people, pending)
    evidence = [defaultdict(list) for _ in people]
    for hit in stable:
        gear = GEAR.get(hit.name)
        if gear is None or gear == GLOVE_GROUP:
            continue
        owners = equipment_owners(hit, people)
        if len(owners) != 1:
            pending.update((people[index].box, gear) for index in owners)
        else:
            clear = hit.confidence >= max(.55, confidence)
            if not clear and gear in HEAD_GEAR and hit.confidence >= max(.45, confidence):
                votes = sum(any(GEAR.get(other.name) == gear and other.confidence >= max(.32, confidence)
                                and box_iou(hit.box, other.box) >= .50 and equipment_owners(other, people) == owners
                                for other in view) for view in views)
                clear = votes >= 2
            if clear:
                evidence[owners[0]][gear].append(hit.box)
    return [{gear for gear, boxes in items.items() if (person.box, gear) not in pending
             and (gear not in FOOT_GEAR or any(box_iou(first, second) < .1
                  for i, first in enumerate(boxes) for second in boxes[i + 1:]))}
            for person, items in zip(people, evidence)]


def scan_equipment(model, frame, people, classes, device, confidence, *, far=False, half=False, confirmed=None, stats=None):
    labels = {equipment_group(model.names[index]) for index in classes}
    by_size = defaultdict(list)
    for size, regions in PPE_SCANS.items():
        for index, person in enumerate(people):
            left, top, right, bottom = person.box
            for gear, region in regions:
                # A wide, short person box can be a torso close-up without feet in view.
                if not gear & labels or (gear == FOOT_GEAR and bottom - top < 1.6 * (right - left)):
                    continue
                if far and "Tap de" in gear and gear & labels & GARMENTS and (right-left < 85 or bottom-top < 200):
                    # Keep the collar, sleeves and apron hem together in the distant crop.
                    region = (-0.15, 0.04, 1.15, 0.98)
                x1, y1, x2, y2 = region_box(person.box, region, frame.shape)
                if x2 - x1 >= 16 and y2 - y1 >= 16:
                    small = min(x2 - x1, y2 - y1) < 100
                    zoom = 416 if far and small and size == 320 else size
                    by_size[zoom].append((index, gear, (x1, y1, x2, y2)))
    extra = []
    for size, jobs in by_size.items():
        for start in range(0, len(jobs), 6):
            batch = jobs[start:start + 6]
            # Keep the original batch's padding when filtering it down to equal-sized crops.
            rectangular = len({(x2 - x1, y2 - y1) for _, _, (x1, y1, x2, y2) in batch}) == 1
            eligible = len(batch)
            if confirmed is not None:
                batch = [(i, gear, box) for i, gear, box in batch if not (gear & labels) <= confirmed[i]]
            if stats is not None:
                stats["eligible"] = stats.get("eligible", 0) + eligible
                stats["skipped"] = stats.get("skipped", 0) + eligible - len(batch)
            if not batch:
                continue
            crops = [frame[y1:y2, x1:x2] for _, _, (x1, y1, x2, y2) in batch]
            results = model.predict(crops, conf=confidence, device=device, classes=classes,
                                    imgsz=size, half=half, rect=rectangular, verbose=False)
            for result, (index, gear, (x1, y1, _, _)) in zip(results, batch):
                for item in read_detections(result, (x1, y1)):
                    if equipment_group(item.name) in gear and equipment_owners(item, people) == [index]:
                        extra.append(item)
    return extra


def scan_tiles(model, frame, classes, device, confidence, half, regions):
    height, width = frame.shape[:2]
    crops = [frame[y1:y2, x1:x2] for x1, y1, x2, y2 in regions]
    results = model.predict(crops, conf=confidence, device=device, classes=classes,
                            imgsz=960 if half else 640, half=half, verbose=False)
    by_tile = []
    for result, (x1, y1, x2, y2) in zip(results, regions):
        detections = []
        for item in read_detections(result, (x1, y1)):
            left, top, right, bottom = item.box
            # An overlapping tile can recover a box cut by an internal edge.
            if ((x1 > 0 and left <= x1 + 2) or (y1 > 0 and top <= y1 + 2)
                    or (x2 < width and right >= x2 - 2) or (y2 < height and bottom >= y2 - 2)):
                continue
            detections.append(item)
        by_tile.append(detections)
    return by_tile


def detect_frame(model, frame, classes, device, confidence, ppe_confidence, *, far=False, half=False, unresolved=None,
                 garment_crops=None, timings=None, tile_schedule=None, frame_time=0,
                 skip_confirmed_crops=False, crop_stats=None):
    with measure(timings, "primary"):
        result = model.predict(frame, conf=confidence, device=device, classes=classes,
                               imgsz=640, half=half, verbose=False)[0]
        detections = distinct_person_boxes(read_detections(result))
    views = [tuple(detections)] if skip_confirmed_crops else []
    if far and model.task == "detect" and result.boxes is not None and min(frame.shape[:2]) >= 320:
        people = [item for item in detections if item.name == "person"]
        tile_ids = TILE_IDS if tile_schedule is None else tile_schedule.select(frame_time, frame.shape[:2])
        by_tile = []
        if tile_ids:
            regions = tile_regions(frame.shape)
            with measure(timings, "tiles"):
                by_tile = scan_tiles(model, frame, classes, device, confidence, half,
                                     [regions[index] for index in tile_ids])
            if skip_confirmed_crops:
                views.extend(by_tile)
        tile_hits = [item for group in by_tile for item in group]
        for item in sorted(tile_hits, key=lambda hit: -hit.confidence):
            if item.name != "person":
                detections.append(item)
            elif not any(box_iou(item.box, other.box) >= 0.45 for other in people):
                people.append(item)
        if tile_schedule is not None:
            tile_schedule.observe(frame_time, (index for index, hits in zip(tile_ids, by_tile)
                if any(item.name == "person" or (equipment_group(item.name) and equipment_owners(item, people))
                       for item in hits)))
        detections = people + [item for item in detections if item.name != "person"]
    body_detections = [item for item in detections if item.name != "person"]
    people = remove_truncated_duplicates([item for item in detections if item.name == "person"])
    detections = people + body_detections
    gear_classes = [index for index in classes if equipment_group(result.names[index]) is not None]
    if result.boxes is not None and (gear_classes or far) and model.task == "detect":
        # Suppress footwear detections on objects outside plausible foot regions.
        detections = [item for item in detections if GEAR.get(item.name) not in FOOT_GEAR
                      or equipment_owners(item, people)]
        extra = []
        if people and gear_classes:
            with measure(timings, "body_crops"):
                confirmed = (confirmed_crop_gear(detections, people, ppe_confidence, views=views)
                             if skip_confirmed_crops else None)
                extra = scan_equipment(model, frame, people, gear_classes, device, ppe_confidence,
                                       far=far, half=half, confirmed=confirmed, stats=crop_stats)
        garments = GARMENTS & {equipment_group(result.names[i]) for i in gear_classes}
        if garment_crops is not None and people and garments:
            with measure(timings, "garment_crops"):
                extra.extend(garment_crops.check(frame, detections + extra, people, garments, device, half, ppe_confidence))
        detections = resolve_garments(merge_equipment(detections + extra), people, unresolved)
        detections = filter_headwear_confusions(detections, people, unresolved)
        name_to_index = {name: index for index, name in result.names.items()}
        rows = [[*item.box, item.confidence, name_to_index[item.name]] for item in detections]
        result.update(boxes=result.boxes.data.new_tensor(rows).reshape(-1, 6))
    return result, detections


def validate_rtsp(value):
    value = value.strip()
    try:
        url = urlsplit(value)
        port = url.port
        if (
            url.scheme in {"rtsp", "rtsps"}
            and url.hostname
            and not url.fragment
            and port != 0
            and all(not char.isspace() for char in value)
        ):
            return value
    except ValueError:
        pass
    raise ValueError("URL camera không hợp lệ. Dùng rtsp:// hoặc rtsps:// và mã hoá ký tự đặc biệt.")


def rtsp_frames(cv2, source, stop, *, keep_retrying=False, metrics=None, on_input=None, on_retry=None):
    latest = deque(maxlen=1)
    buffer_lock = Lock()

    def capture():
        failed = 0
        while (keep_retrying or failed < 3) and not stop.is_set():
            camera = cv2.VideoCapture()
            try:
                # An RTSP connection may succeed before the next decodable keyframe arrives.
                # Give reconnects a longer window, without slowing the normal first attempt.
                wait_for_keyframe = keep_retrying and failed >= 1
                camera.open(source, cv2.CAP_FFMPEG, [
                    cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, 24000 if wait_for_keyframe else 5000,
                    cv2.CAP_PROP_READ_TIMEOUT_MSEC, 24000 if wait_for_keyframe else 3000,
                ])
                while camera.isOpened() and not stop.is_set():
                    ok, frame = camera.read()
                    if not ok:
                        break
                    received = perf_counter()
                    if on_input is not None:
                        on_input()
                    with buffer_lock:
                        if metrics is not None:
                            metrics.received(received, dropped=bool(latest))
                        latest.append((frame, received))
                    failed = 0
            except cv2.error:
                pass
            finally:
                camera.release()
            if stop.is_set():
                return
            failed += 1
            if keep_retrying or failed < 3:
                if on_retry is not None:
                    on_retry()
                if failed <= 2 or failed % 10 == 0:
                    print("Mất kết nối hoặc chưa nhận được hình. Đang thử lại…", flush=True)
                stop.wait(2)

    worker = Thread(target=capture, daemon=True)
    worker.start()
    try:
        while not stop.is_set() and (worker.is_alive() or latest):
            with buffer_lock:
                frame = latest.popleft() if latest else None
            if frame is None:
                sleep(0.03)
            yield frame
    finally:
        stop.set()
        worker.join(timeout=26)


def file_frames(cv2, np, path):
    if path.suffix.lower() in IMAGE_EXTENSIONS:
        image_data = path.read_bytes()
        image = cv2.imdecode(np.frombuffer(image_data, dtype=np.uint8), cv2.IMREAD_COLOR) if image_data else None
        if image is None:
            raise OSError("Không đọc được ảnh đã chọn.")
        yield image, perf_counter()
        return

    video = cv2.VideoCapture(str(path), cv2.CAP_FFMPEG)
    try:
        if not video.isOpened():
            raise OSError("Không mở được video đã chọn.")
        fps = video.get(cv2.CAP_PROP_FPS)
        interval = 1 / fps if isfinite(fps) and fps > 0 else 1 / 25
        previous = -interval
        while True:
            ok, frame = video.read()
            if not ok:
                return
            timestamp = video.get(cv2.CAP_PROP_POS_MSEC) / 1000
            if not isfinite(timestamp) or timestamp <= previous:
                timestamp = previous + interval
            yield frame, timestamp
            previous = timestamp
    finally:
        video.release()


def load_model(custom_path):
    from ultralytics import YOLO, YOLOE

    if custom_path or PREPARED_MODEL.is_file():
        return YOLO(str(custom_path or PREPARED_MODEL), task="detect")
    model = YOLOE("yoloe-26s.yaml").load("yoloe-26s-seg.pt")
    model.set_classes(["person", *GEAR, *sorted(CONTEXT_LABELS)])
    return model


def draw_result(cv2, result, detections, *, verified_aprons=(), uniform_verdicts=None, hands=None):
    hidden = ({GLOVE_GROUP} if hands is not None else set()) | ({"Ao"} if uniform_verdicts is not None else set())
    if hidden and result.boxes is not None:
        keep = [i for i, cls in enumerate(result.boxes.cls.tolist()) if equipment_group(result.names[int(cls)]) not in hidden]
        result = result[keep]
    image = result.plot()
    for apron in verified_aprons:
        x, y, right, bottom = apron.box
        cv2.rectangle(image, (x, y), (right, bottom), (60, 185, 90), 2)
        cv2.putText(image, f"Tap de {apron.confidence:.2f}", (x, max(y-3, 14)),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.5, (60, 185, 90), 1, cv2.LINE_AA)
    people = [item for item in detections if item.name == "person"]
    for i, person in enumerate(people, start=1):
        x, y = person.box[:2]
        cv2.putText(image, f"#{i}", (max(3, x + 4), min(y + 23, image.shape[0] - 4)),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.65, (45, 235, 255), 2, cv2.LINE_AA)
        if hands is not None:
            hand = hands[person.box]
            for hit in (*hand.gloves, *hand.bare):
                l,t,r,b = hit.box
                color = (0,140,255) if hit.name == BARE_HAND else (60,185,90)
                cv2.rectangle(image, (l,t), (r,b), color, 2)
    return image


def wants_exit(cv2):
    if (cv2.waitKey(1) & 0xFF) in (27, ord("q"), ord("Q")):
        return True
    try:
        return cv2.getWindowProperty(WINDOW, cv2.WND_PROP_VISIBLE) < 1
    except cv2.error:
        return True


def encode_jpeg(cv2, annotated):
    height, width = annotated.shape[:2]
    ratio = min(1, 1280 / max(height, width))
    if ratio < 1:
        annotated = cv2.resize(annotated, (max(1, round(width * ratio)), max(1, round(height * ratio))),
                               interpolation=cv2.INTER_AREA)
    ok, jpeg = cv2.imencode(".jpg", annotated, [cv2.IMWRITE_JPEG_QUALITY, 80])
    return jpeg.tobytes() if ok else None


def evidence_quality(frame, box, supported, *, bare=()):
    """Rank photos that still show this person's confirmed findings."""
    import cv2
    import numpy as np
    l, t, r, b = region_box(box, (0, 0, 1, 1), frame.shape)
    crop = frame[t:b,l:r]
    if not crop.size:
        return -1, crop
    gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
    h, w = gray.shape
    scaled = cv2.resize(gray, (min(w,160), min(h,320)), interpolation=cv2.INTER_AREA)
    focus = []
    for gear in supported:
        if gear == GLOVE_GROUP and bare:
            values = []
            for hit in bare:
                x,y,right,bottom = hit.box
                roi = gray[max(0,y-t):bottom-t,max(0,x-l):right-l]
                if roi.size:
                    sharp = min(1., float(cv2.Laplacian(roi,cv2.CV_32F).var())**.5 / 40)
                    values.append(sharp * min(1., min(roi.shape)/30) * hit.confidence)
            focus.append(max(values, default=0.))
            continue
        lo, hi = (0,.34) if gear in HEAD_GEAR else (.58,1) if gear in FOOT_GEAR else (.15,.78)
        roi = scaled[int(lo*len(scaled)):max(int(hi*len(scaled)),1)]
        sharp = min(1., float(cv2.Laplacian(roi,cv2.CV_32F).var())**.5 / 40)
        exposed = float(np.mean((roi > 12) & (roi < 246)))
        focus.append(sharp * exposed)
    intact = l > 1 and t > 1 and r < frame.shape[1]-1 and b < frame.shape[0]-1
    detail = round(1000*(.60*sum(focus)/len(focus) + .25*min(1.,min(w/160,h/400)) + .15*intact))
    priority = 100000 if "missing" in supported.values() else 0
    if bare:
        # Keep the recorded wrist visible when other equipment is added to the episode.
        priority += 25000
        crop = crop.copy()
        for hit in bare:
            x,y,right,bottom = hit.box
            cv2.rectangle(crop,(x-l-2,y-t-2),(right-l+2,bottom-t+2),(0,140,255),2)
    return priority + 2000*len(supported) + detail, crop


def run(args, source, *, stop=None, preview=None, frame_observer=None, episode_observer=None, live_rules=False,
        replay_frames=None, evidence_observer=None):
    stop = stop if stop is not None else Event()
    # FFmpeg's native diagnostics can include the complete URL and credentials.
    os.environ["OPENCV_LOG_LEVEL"] = "SILENT"
    os.environ["OPENCV_FFMPEG_LOGLEVEL"] = "-8"
    os.environ.setdefault("OPENCV_FFMPEG_CAPTURE_OPTIONS", "rtsp_transport;tcp")
    os.environ.setdefault("YOLO_AUTOINSTALL", "false")
    if "YOLO_CONFIG_DIR" not in os.environ:
        config_dir = ROOT / ".yolo-config"
        config_dir.mkdir(exist_ok=True)
        os.environ["YOLO_CONFIG_DIR"] = str(config_dir)

    import cv2
    import numpy as np
    import torch

    device = ("0" if torch.cuda.is_available() else "cpu") if args.device == "auto" else args.device
    cuda_index = "0" if device == "cuda" else device.removeprefix("cuda:")
    use_cuda = torch.cuda.is_available() and cuda_index.isdigit()
    device_label = f"CUDA ({torch.cuda.get_device_name(int(cuda_index))})" if use_cuda else device.upper()
    if device == "cpu":
        torch.set_num_threads(min(4, torch.get_num_threads()))
    print(f"Thiết bị xử lý: {device_label}.", flush=True)
    print("Đang nạp mô hình…", flush=True)
    model = load_model(args.model)
    names = model.names
    model_classes = [index for index, name in names.items() if args.model or name not in CONTEXT_LABELS]
    available_gear = {GEAR[names[index]] for index in model_classes if names[index] in GEAR}
    settings = {"revision": -1, "enabled": []}
    camera_id = getattr(args, "camera_id", None)
    profile = {"revision": 0, "site": "", "kitchen": "", "zones": []}
    try:
        initialize(args.db)
        settings = read_settings(args.db, camera_id)
        if camera_id:
            profile = camera_profile(args.db, camera_id)
    except (OSError, sqlite3.Error) as error:
        print(f"Không mở được dữ liệu dashboard: {error}", file=sys.stderr)
    body_mode = getattr(args, "body_crops", None) or os.getenv("PPE_BODY_CROPS", "all")
    if body_mode not in {"all", "evidence"}:
        raise ValueError("PPE_BODY_CROPS phải là all hoặc evidence.")
    next_full_body = float("-inf")
    body_stats = {"eligible": 0, "skipped": 0}
    body_rechecks = 0
    tile_plan = settings.get("tile_plan")
    tile_schedule = FarTileSchedule(tile_plan) if tile_plan is not None else None
    enabled_gear = available_gear & set(settings["enabled"])
    local = local_minute(time())
    zones = active_zones(profile, local, enabled_gear)
    alert_zones = active_zones(profile, local, enabled_gear, alerting=True)
    if zones:
        enabled_gear = set().union(*(z[3] for z in zones))
    classes = selected_classes(names, model_classes, enabled_gear)
    visible_items = tuple(item for item in ITEMS if item in enabled_gear)
    print("Nhãn đang dùng: " + ", ".join(names[index] for index in classes), flush=True)
    ppe_confidence = args.ppe_confidence if args.ppe_confidence is not None else args.confidence
    if model.task == "detect" and enabled_gear:
        print(f"Quét PPE theo vùng cơ thể, ngưỡng {ppe_confidence:g}.", flush=True)

    is_live = isinstance(source, str)
    is_image = not is_live and source.suffix.lower() in IMAGE_EXTENSIONS
    source_kind = "rtsp" if is_live else "image" if is_image else "video"
    metrics = CameraLoadMetrics() if is_live else None
    online = getattr(preview, "input_received", None)
    reconnect = getattr(preview, "input_retry", None)
    if replay_frames is not None:
        frames = replay_frames
    elif is_live:
        frames = rtsp_frames(cv2, source, stop, keep_retrying=preview is not None, metrics=metrics,
                             **({"on_input": online, "on_retry": reconnect} if online else {}))
    else:
        frames = file_frames(cv2, np, source)
    processed = 0
    last_frame = 0.0
    counts = Counter()
    log = None
    strict = is_live or (live_rules and not is_image)
    alerts = PPEAlerts(strict=strict)
    matcher = UniformMatcher(args.db, camera_id, device)
    apron_verifier = None
    glove_verifier = None
    garment_visibility = None
    garment_crops = None
    previous_signature = None
    next_sample = 0.0
    next_settings_check = 0
    finished = deque(maxlen=30)
    frame_mode = None
    try:
        if not args.no_display:
            cv2.namedWindow(WINDOW, cv2.WINDOW_NORMAL)
            cv2.resizeWindow(WINDOW, 1000, 680)
        if is_live:
            print("Đang kết nối camera RTSP…", flush=True)
            waiting = np.full((360, 640, 3), 24, dtype=np.uint8)
            cv2.putText(waiting, "Dang cho hinh tu camera...   Q / Esc: Thoat", (24, 180),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.65, (245, 245, 245), 1, cv2.LINE_AA)

        for packet in frames:
            if stop.is_set():
                break
            if packet is not None:
                frame, received = packet
                work_started = perf_counter()
                timings = {"queue": (work_started - received) * 1000} if metrics is not None else None
                if preview is not None and hasattr(preview, "supply_sample"):
                    preview.supply_sample(frame)
                now = perf_counter()
                if now >= next_settings_check:
                    next_settings_check = now + 1
                    try:
                        latest_settings = read_settings(args.db, camera_id)
                        if camera_id:
                            profile = camera_profile(args.db, camera_id)
                        if latest_settings["revision"] != settings["revision"]:
                            if latest_settings["tile_plan"] != settings.get("tile_plan"):
                                tile_plan = latest_settings["tile_plan"]
                                tile_schedule = FarTileSchedule(tile_plan) if tile_plan is not None else None
                            settings = latest_settings
                        base_enabled = available_gear & set(settings["enabled"])
                        local = local_minute(time())
                        zones = active_zones(profile, local, base_enabled)
                        alert_zones = active_zones(profile, local, base_enabled, alerting=True)
                        needed = set().union(*(z[3] for z in zones)) if zones else base_enabled
                        if needed != enabled_gear:
                            enabled_gear = needed
                            classes = selected_classes(names, model_classes, enabled_gear)
                            visible_items = tuple(item for item in ITEMS if item in enabled_gear)
                            print(f"Đã áp dụng cấu hình PPE #{settings['revision']}, {len(visible_items)} nhóm đang bật.", flush=True)
                        if matcher.refresh("Ao" in enabled_gear):
                            for track in alerts.tracks:
                                track.garment_seen.pop("Ao", None)
                                track.checks.pop("Ao", None)
                    except sqlite3.Error as error:
                        print(f"Chưa đọc được cấu hình mới: {error}", file=sys.stderr)
                        next_settings_check = now + 5
                height, width = frame.shape[:2]
                far = (args.detail == "far" or (args.detail == "auto" and use_cuda and min(width, height) >= 720
                                                 and max(width, height) >= 1280)) and min(width, height) >= 320
                mode = (width, height, far)
                if mode != frame_mode:
                    print(f"Luồng {width} × {height}, {'quét góc xa' if far else 'quét theo vùng PPE'}.", flush=True)
                    frame_mode = mode
                    next_full_body = float("-inf")
                skip_confirmed = body_mode == "evidence" and received < next_full_body
                if body_mode == "evidence" and not skip_confirmed:
                    next_full_body = received + BODY_CROP_RECHECK_SECONDS
                    body_rechecks += 1
                unresolved = set()
                if garment_crops is None and args.model is None and enabled_gear & GARMENTS:
                    garment_crops = GarmentCropDetector()
                result, detections = detect_frame(model, frame, classes, device, args.confidence, ppe_confidence,
                                                  far=far, half=use_cuda, unresolved=unresolved,
                                                  garment_crops=garment_crops, timings=timings,
                                                  tile_schedule=tile_schedule, frame_time=received,
                                                  skip_confirmed_crops=skip_confirmed, crop_stats=body_stats)
                uncovered_aprons = None
                positives = []
                if "Tap de" in enabled_gear:
                    if apron_verifier is None:
                        apron_verifier = ApronVerifier()
                    with measure(timings, "apron"):
                        positives, uncovered_aprons = apron_verifier.check(frame, detections, device, use_cuda)
                    detections.extend(positives)
                verdicts = {}
                reasons = {}
                advisory = bool(matcher.shift and matcher.shift.get("observe_only"))
                original_hits = detections
                if advisory:
                    original_unresolved = unresolved
                    unresolved = set(unresolved)
                if matcher.shift and "Ao" in enabled_gear:
                    with measure(timings, "uniform"):
                        detections, verdicts = compare_uniforms(frame, detections, matcher, unresolved, reasons)
                visible_torsos = set()
                wrists = [] if GLOVE_GROUP in enabled_gear else None
                if enabled_gear & (GARMENTS | {GLOVE_GROUP}) and any(hit.name == "person" for hit in detections):
                    if garment_visibility is None:
                        garment_visibility = GarmentVisibility()
                    pose_hits = [d for d in detections if GEAR.get(d.name) != "Ao"] if advisory else detections
                    with measure(timings, "pose"):
                        visible_torsos, uncovered_aprons = garment_visibility.check(
                            frame, pose_hits, enabled_gear, uncovered_aprons or set(), device, use_cuda, wrists=wrists)
                hands = None
                hand_audit = {} if evidence_observer is not None else None
                if wrists is not None:
                    if glove_verifier is None:
                        weights = getattr(args, "glove_model", None)
                        glove_verifier = GloveVerifier(weights) if weights is not None else GloveVerifier()
                    with measure(timings, "gloves"):
                        hands = glove_verifier.check(frame, detections, wrists, device, use_cuda,
                                                     **({"audit": hand_audit} if hand_audit is not None else {}))
                uniform_status = None
                if matcher.shift and "Ao" in enabled_gear:
                    for box, (verdict, _) in verdicts.items():
                        if verdict == "different" and (box not in visible_torsos or (box,"Ao") in unresolved):
                            verdicts[box] = ("unclear", None)
                            reasons[box] = ("Chưa phân biệt được áo với trang phục khác" if (box,"Ao") in unresolved
                                            else "Chưa thấy rõ mặt trước thân áo")
                    uniform_status = {
                        "shift": matcher.shift["name"],
                        "matches": [name for verdict, name in verdicts.values() if verdict == "match"],
                        "review": sum(v[0] == "different" for v in verdicts.values()),
                        "people": len(verdicts),
                        "observe_only": advisory,
                        "unclear": [{"person": n, "reason": reasons[box]}
                                    for n, (box, value) in enumerate(verdicts.items(), 1) if value[0] == "unclear"],
                    }
                if advisory:
                    # The trial comparison must not create or suppress operational PPE evidence.
                    detections, unresolved = original_hits, original_unresolved
                requirements = ({hit.box: locate(hit.box, frame.shape, zones)
                                 for hit in detections if hit.name == "person"} if zones else None)
                alerting = {row[1]: row[3] for row in alert_zones}
                alert_requirements = ({box: (zone, shift, alerting.get(zone, set()))
                                       for box, (zone, shift, _) in requirements.items()} if requirements is not None else None)
                counts.update(item.name for item in detections)
                processed += 1
                completed = perf_counter()
                if completed - last_frame > 5:
                    finished.clear()
                last_frame = completed
                finished.append(last_frame)
                if preview is not None:
                    preview.frame_received()
                sampling = received >= next_sample
                show_preview = preview is not None and preview.wants_frame()
                if show_preview or not args.no_display:
                    with measure(timings, "preview"):
                        annotated = draw_result(cv2, result, detections, verified_aprons=positives,
                                                uniform_verdicts=verdicts if uniform_status else None, hands=hands)
                        if show_preview:
                            jpeg = encode_jpeg(cv2, annotated)
                            if jpeg is not None:
                                preview.publish(jpeg)
                if sampling:
                    try:
                        captured = int(time())
                        if log is None:
                            log = ObservationLog(args.db, source_kind, available_gear, started=captured,
                                                 image_limit=args.image_limit, camera_id=camera_id,
                                                 camera_name=getattr(args, "camera_name", None),
                                                 site=profile["site"], kitchen=profile["kitchen"])
                            print(f"Ghi thống kê phiên #{log.session_id} vào {args.db}", flush=True)
                        fps = (len(finished) - 1) / (finished[-1] - finished[0]) if len(finished) > 1 and finished[-1] > finished[0] else None
                        runtime = {
                            "fps": round(fps, 1) if fps is not None else None,
                            "load": metrics.snapshot(perf_counter()),
                            "latency_ms": round((last_frame - received) * 1000), "device": device_label,
                            "width": width, "height": height, "detail": "far" if far else "standard",
                            "far_tiles": tile_schedule.snapshot() if far and tile_schedule is not None else None,
                            "body_crops": {"mode": body_mode, **body_stats, "full_rechecks": body_rechecks},
                            "revision": settings["revision"], "enabled": list(visible_items),
                            "profile": profile["revision"],
                            "zones": [{"name": name, "shift": shift, "enabled": sorted(needs),
                                       "observe_only": sorted(needs - alerting[name]),
                                       "people": sum(context[0] == name for context in requirements.values())}
                                      for _, name, shift, needs in zones],
                            "uniform": uniform_status,
                            "gloves": [dict(person=i, status=h.status, reason=h.reason)
                                       for i,h in enumerate(hands.values(), 1)] if hands is not None else None,
                        } if is_live else None
                        with measure(timings, "sample_write"):
                            matches, eligible = zoned_equipment(detections, hands, requirements)
                            log.record(captured, matches, enabled=enabled_gear, runtime=runtime, eligible=eligible)
                        next_sample = received + SAMPLE_SECONDS
                    except (OSError, sqlite3.Error) as error:
                        print(f"Không lưu được thống kê: {error}", file=sys.stderr)
                        next_sample = received + SAMPLE_SECONDS
                fresh_evidence = False
                if log is not None:
                    with measure(timings, "tracking"):
                        signature = cv2.resize(frame, (64, 48), interpolation=cv2.INTER_AREA).tobytes() if strict else None
                        fresh_evidence = not strict or signature != previous_signature
                        events = alerts.update(
                            detections, enabled_gear, received, still_image=is_image, frame_shape=frame.shape,
                            unresolved=unresolved, frame=None if is_image else frame,
                            uncovered_aprons=uncovered_aprons, visible_torsos=visible_torsos,
                            hands=hands, fresh_evidence=fresh_evidence, requirements=alert_requirements)
                        previous_signature = signature
                    photos = {}
                    improved = []
                    if args.image_limit and alerts.photo_candidates:
                        with measure(timings, "event_photo"):
                            for track, box, supported in alerts.photo_candidates:
                                bare = hands[track.box].bare if GLOVE_GROUP in supported else ()
                                score, crop = evidence_quality(frame, box, supported, bare=bare)
                                if score > track.photo_score:
                                    ok, jpeg = cv2.imencode(".jpg", crop, [cv2.IMWRITE_JPEG_QUALITY, 92])
                                    if ok:
                                        photos[track.episode_key] = (score, jpeg.tobytes(), list(supported))
                                        improved.append((track, score))
                    if events or photos:
                        records = [(track.episode_key, items, None) for track, _, items in events]
                        try:
                            with measure(timings, "event_write"):
                                log.record_events(int(time()), records, uniform_shift=None if advisory else matcher.shift,
                                                  photos=photos, contexts={tr.episode_key: tr.context for tr, _, _ in events})
                            for track, _, items in events:
                                track.mark_reported(items)
                            for track, score in improved:
                                track.photo_score = score
                        except (OSError, sqlite3.Error) as error:
                            print(f"Không lưu được cảnh báo bảo hộ: {error}", file=sys.stderr)
                if metrics is not None:
                    done = perf_counter()
                    timings["frame_age"] = (done - received) * 1000
                    timings["frame_work"] = (done - work_started) * 1000
                    metrics.finished(done, timings, fresh=fresh_evidence,
                                     people=sum(item.name == "person" for item in detections))
                if frame_observer is not None:
                    frame_observer(received, detections, hands)
                if evidence_observer is not None:
                    evidence_observer(received, frame.shape, detections, hands, hand_audit)
                if episode_observer is not None:
                    episode_observer([track for track in alerts.tracks if track.seen == received])
                if not args.no_display:
                    cv2.imshow(WINDOW, annotated)
            elif not args.no_display and perf_counter() - last_frame > 2:
                cv2.imshow(WINDOW, waiting)

            if not args.no_display and wants_exit(cv2):
                break
            if args.max_frames == processed:
                break
            if is_image and not args.no_display:
                while not wants_exit(cv2):
                    sleep(0.03)
        else:
            if is_live and not stop.is_set():
                raise OSError("Không duy trì được luồng RTSP sau ba lần thử. Kiểm tra URL và kết nối mạng tới camera.")
            if not is_live and not processed:
                raise OSError("Không đọc được khung hình từ tệp đã chọn.")
    finally:
        frames.close()
        if not args.no_display:
            cv2.destroyAllWindows()
        if log is not None:
            try:
                log.close()
            except sqlite3.Error as error:
                print(f"Không ghi được thời điểm kết thúc phiên: {error}", file=sys.stderr)

    print(f"Đã xử lý {processed} khung hình. Lượt phát hiện: {dict(counts)}")
    return 0


def main():
    parser = argparse.ArgumentParser(description="Thử nhận diện đồng phục bếp từ RTSP, ảnh hoặc video.")
    parser.add_argument("--source", type=Path, help="Tệp ảnh/video. Bỏ qua để nhập URL RTSP ẩn.")
    parser.add_argument("--model", type=Path, help="Tệp trọng số YOLO .pt từ nguồn tin cậy.")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB, help="Tệp SQLite dùng chung với dashboard.")
    parser.add_argument("--device", default="auto", help="auto (mặc định), cpu hoặc chỉ số GPU CUDA, ví dụ 0.")
    parser.add_argument("--detail", choices=("auto", "standard", "far"), default="auto",
                        help="far quét các ô chồng nhau. auto bật quét góc xa cho luồng HD rộng khi có CUDA.")
    parser.add_argument("--body-crops", choices=("all", "evidence"), help="evidence bỏ vùng đã có bằng chứng PPE rõ.")
    parser.add_argument("--confidence", type=float, default=0.25, help="Ngưỡng nhận diện, mặc định 0.25.")
    parser.add_argument("--ppe-confidence", type=float, help="Ngưỡng riêng cho lượt quét PPE theo vùng.")
    parser.add_argument("--no-display", action="store_true", help="Chỉ in kết quả tóm tắt, không mở cửa sổ.")
    parser.add_argument("--image-limit", type=int, default=0, help="Số ảnh sự kiện gần nhất cần lưu, mặc định 0 ở chế độ dòng lệnh.")
    parser.add_argument("--max-frames", type=int, help="Giới hạn số khung hình để chạy thử.")
    args = parser.parse_args()
    if not 0 < args.confidence <= 1:
        parser.error("--confidence phải lớn hơn 0 và không quá 1.")
    if args.ppe_confidence is not None and not 0 < args.ppe_confidence <= 1:
        parser.error("--ppe-confidence phải lớn hơn 0 và không quá 1.")
    if args.max_frames is not None and args.max_frames < 1:
        parser.error("--max-frames phải là số nguyên dương.")
    if args.image_limit < 0:
        parser.error("--image-limit phải từ 0 trở lên.")
    if args.model and (args.model.suffix.lower() != ".pt" or not args.model.is_file()):
        parser.error("--model phải trỏ đến một tệp .pt có sẵn.")
    if args.source is not None and not args.source.is_file():
        parser.error("--source phải trỏ đến một tệp ảnh hoặc video có sẵn.")
    try:
        source = args.source
        if source is None:
            url = os.getenv("KITCHEN_RTSP_URL") or getpass("Nhập URL RTSP (nội dung được ẩn): ")
            source = validate_rtsp(url)
        return run(args, source)
    except (ImportError, OSError, ValueError) as error:
        print(f"Lỗi: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
