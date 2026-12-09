"""Associate PPE detections with visible wrists in original camera pixels."""
from dataclasses import dataclass
from math import hypot


@dataclass(frozen=True)
class Wrist:
    person: tuple
    side: int
    x: float
    y: float
    radius: float


def visible_wrists(person, points, offset):
    x, y = offset
    height = person[3] - person[1]
    wrists = []
    for side in (0, 1):
        wx, wy, wc = points[9 + side]
        ex, ey, ec = points[7 + side]
        if wc < .60:
            continue
        # The detector boxes cover the hand beyond the wrist joint.
        dx, dy = (wx-ex, wy-ey) if ec >= .55 else (0, 0)
        scale = min(.26, .045 * height / max(1, hypot(dx, dy)))
        wrists.append(Wrist(person, side, wx+x+scale*dx, wy+y+scale*dy,
                            max(9, min(48, height*.061))))
    return wrists


@dataclass(frozen=True)
class HandVerdict:
    status: str
    reason: str
    # Only unambiguous, wrist-localized detector hits are retained.
    gloves: tuple = ()
    bare: tuple = ()
    conflict: bool = False


def wrist_evidence(people, wrists, hits, ambiguous):
    """A body-view proposal may include the forearm. Localize evidence around its wrist."""
    evidence = {w: {} for w in wrists}
    for hit in hits:
        l, t, r, b = hit.box
        width, height = r-l, b-t
        if min(width, height) < 7 or hit.confidence < .25:
            continue
        choices = []
        for w in wrists:
            if max(width, height) > 6.2*w.radius or min(width,height) > 3.3*w.radius:
                continue
            gap = hypot(max(0,l-w.x,w.x-r),max(0,t-w.y,w.y-b)) / w.radius
            distance = hypot((l+r)/2-w.x,(t+b)/2-w.y) / w.radius
            if gap <= .40 and distance <= 2.45:
                choices.append((gap + .45*distance, w))
        choices.sort(key=lambda pair: pair[0])
        if not choices:
            continue
        if len(choices) > 1 and choices[1][0]-choices[0][0] < .24:
            ambiguous.update(w for d,w in choices if d-choices[0][0] < .24)
            continue
        wrist = choices[0][1]
        if any(p.box != wrist.person and p.box[0] <= wrist.x <= p.box[2] and p.box[1] <= wrist.y <= p.box[3]
               for p in people):
            ambiguous.add(wrist)
            continue
        prev = evidence[wrist].get(hit.name)
        if prev is None or hit.confidence > prev.confidence:
            evidence[wrist][hit.name] = hit
    return evidence


def assess_hands(people, wrists, hits, *, closeups=(), blue_gloves=(), pair_gloves=(), contextual=False, audit=None):
    ambiguous = set()
    wide = wrist_evidence(people, wrists, hits, ambiguous)
    detail = wrist_evidence(people, wrists, closeups, ambiguous)
    blue = wrist_evidence(people, wrists, blue_gloves, ambiguous)
    pair_ambiguous = set()
    paired = wrist_evidence(people, wrists, pair_gloves, pair_ambiguous)
    verdicts = {}
    for p in people:
        gloved, bare = [], []
        visible = [w for w in wrists if w.person == p.box]
        if audit is not None:
            evidence = audit.setdefault(p.box, {"wrists": len(visible), "bare_proposal": False})
            if any("bare hand" in wide[w] or "bare hand" in detail[w] for w in visible):
                evidence["bare_proposal"] = True
        corroborated_pair = len(visible) == 2 and all(
            paired[w].get("rubber glove") and w not in pair_ambiguous for w in visible)
        conflict = False
        for wrist in visible:
            # Two nearly coincident pose joints do not establish two distinct hands.
            if any(w is not wrist and hypot(w.x-wrist.x,w.y-wrist.y) < .8*wrist.radius for w in wrists):
                conflict = True
                continue
            labels = wide[wrist].keys() | detail[wrist].keys()
            positive_glove = blue[wrist].get("rubber glove")
            if corroborated_pair:
                positive_glove = positive_glove or paired[wrist]["rubber glove"]
            if positive_glove and wrist not in ambiguous:
                competing = [v["bare hand"].confidence for v in (wide[wrist],detail[wrist]) if "bare hand" in v]
                if max(competing, default=0) < .50:
                    gloved.append(positive_glove)
                    continue
                conflict = True
                continue
            if wrist in ambiguous or len(labels) > 1:
                conflict = True
                continue
            for label in labels:
                candidates = [ev[wrist][label] for ev in (wide,detail) if label in ev[wrist]]
                best = max(candidates,key=lambda hit: hit.confidence)
                is_bare = label == "bare hand"
                threshold = .60 if is_bare else .46
                # A weak second view is useful only alongside a strong detection.
                supported = len(candidates) == 2 and min(h.confidence for h in candidates) >= .30
                if not supported:
                    threshold = .76
                if contextual and is_bare:
                    if not supported or min(h.confidence for h in candidates) < .35:
                        continue
                    (l1, t1, r1, b1), (l2, t2, r2, b2) = (hit.box for hit in candidates)
                    overlap = max(0, min(r1, r2) - max(l1, l2)) * max(0, min(b1, b2) - max(t1, t2))
                    union = (r1 - l1) * (b1 - t1) + (r2 - l2) * (b2 - t2) - overlap
                    if overlap < .40 * union:
                        continue
                    threshold = .58
                if best.confidence < threshold:
                    continue
                region = min(candidates, key=lambda h: (h.box[2]-h.box[0])*(h.box[3]-h.box[1]))
                l,t,r,b = region.box
                if min(r-l,b-t) < 10:
                    continue
                (bare if is_bare else gloved).append(region)
        if bare:
            status, reason = "bare", "Thấy bàn tay có dấu hiệu để trần"
        elif len(gloved) == 2:
            status, reason = "pair", "Đã thấy găng trên cả hai tay"
        elif conflict:
            status, reason = "unclear", "Hai tay chồng lấp hoặc nhãn găng và tay trần mâu thuẫn"
        elif gloved:
            status, reason = "unclear", "Đã thấy một găng, tay còn lại chưa đủ rõ"
        elif not visible:
            status, reason = "unclear", "Chưa định vị rõ cổ tay trên người này"
        else:
            status, reason = "unclear", "Thấy cổ tay, chưa phân biệt được găng với tay trần"
        verdicts[p.box] = HandVerdict(status, reason, tuple(gloved), tuple(bare), conflict)
    return verdicts
