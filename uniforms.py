"""Local uniform reference library and daily camera schedules (Vietnam time)."""
import io
import json
import os
import re
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time

from reporting import connect

MAX_UPLOAD = 32 * 1024 * 1024
MIMES = {"image/jpeg", "image/png", "video/mp4"}
VN = timezone(timedelta(hours=7))
POSE_WEIGHTS = Path(__file__).with_name("models") / "yolo26n-pose.pt"


def label(value):
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= 64:
        raise ValueError("Tên mẫu hoặc tên ca phải có từ 1 đến 64 ký tự.")
    return value.strip()


def minute(value):
    if not isinstance(value, str) or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", value):
        raise ValueError("Giờ làm việc phải có dạng HH:MM.")
    return 60 * int(value[:2]) + int(value[3:])


def covers(start, end, current):
    return start <= current < end if start < end else current >= start or current < end


def active_shift(shifts, timestamp):
    local = datetime.fromtimestamp(timestamp, VN)
    return next((s for s in shifts if covers(minute(s["start"]), minute(s["end"]),
                                             local.hour * 60 + local.minute)), None)


def schedule(db, camera):
    row = db.execute("SELECT revision, shifts FROM uniform_schedules WHERE camera_id=?", (camera,)).fetchone()
    return {"revision": row[0], "shifts": json.loads(row[1])} if row else {"revision": 0, "shifts": []}


def save_schedule(path, camera, revision, shifts, *, site=None):
    if type(revision) is not int or not isinstance(shifts, list) or len(shifts) > 24:
        raise ValueError("Lịch không hợp lệ hoặc vượt quá 24 ca.")
    with closing(connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        if schedule(db, camera)["revision"] != revision:
            return None
        known = {r[0] for r in (db.execute("SELECT id FROM uniform_samples") if site is None
                              else db.execute("SELECT id FROM uniform_samples WHERE site=?", (site,)))}
        occupied, cleaned = set(), []
        for shift in shifts:
            if not isinstance(shift, dict):
                raise ValueError("Dữ liệu ca không hợp lệ.")
            name = label(shift.get("name"))
            start, end = minute(shift.get("start")), minute(shift.get("end"))
            ids = shift.get("samples")
            if (not isinstance(ids, list) or not 1 <= len(ids) <= 32 or
                    any(type(i) is not int or i not in known for i in ids) or len(set(ids)) != len(ids)):
                raise ValueError("Mỗi ca cần từ 1 đến 32 mẫu hợp lệ, mỗi mẫu chỉ chọn một lần.")
            if any(s["name"].casefold() == name.casefold() for s in cleaned):
                raise ValueError("Mỗi ca của camera cần có tên riêng.")
            minutes = {i for i in range(1440) if covers(start, end, i)}
            if occupied & minutes:
                raise ValueError("Các ca của cùng camera bị trùng giờ.")
            occupied.update(minutes)
            cleaned.append(dict(name=name, start=shift["start"], end=shift["end"], samples=ids))
            if type(shift.get("observe_only", False)) is not bool:
                raise ValueError("Chế độ quan sát của ca không hợp lệ.")
            if shift.get("observe_only"):
                cleaned[-1]["observe_only"] = True
        db.execute("INSERT INTO uniform_schedules VALUES (?,?,?) ON CONFLICT(camera_id) DO UPDATE SET "
                   "revision=excluded.revision, shifts=excluded.shifts", (camera, revision+1, json.dumps(cleaned)))
        return schedule(db, camera)


def torso_box(box):
    x, y, r, b = box
    w, h = r-x, b-y
    return (round(x+.20*w), round(y+.23*h), round(x+.80*w), round(y+.49*h))


def usable(patch):
    import numpy as np
    if min(patch.shape[:2]) < 32:
        return False
    level = np.max(patch, axis=2)
    return float((level < 15).mean()) < .88 and float((patch.min(axis=2) > 248).mean()) < .88


class AppearanceEncoder:
    """Early convolutional garment texture features plus Lab colour histograms."""
    def __init__(self, device="cpu"):
        os.environ.setdefault("YOLO_AUTOINSTALL", "false")
        import torch
        from ultralytics import YOLO
        self.device = "cuda:"+device if device.isdigit() else device
        if self.device == "cpu":
            torch.set_num_threads(min(4, torch.get_num_threads()))
        self.pose = YOLO(str(POSE_WEIGHTS), task="pose")
        from copy import deepcopy
        self.encoder = deepcopy(self.pose.model.model[:5]).to(self.device).eval()

    def encode(self, crops):
        import cv2
        import numpy as np
        import torch
        import torch.nn.functional as F
        images = np.stack([cv2.resize(c, (96, 96), interpolation=cv2.INTER_AREA) for c in crops])
        tensor = torch.from_numpy(images[:,:,:,::-1].copy()).to(self.device).permute(0,3,1,2).float().div_(255)
        with torch.inference_mode():
            maps = self.encoder(tensor)
            vectors = F.normalize(F.adaptive_avg_pool2d(maps, (2,2)).flatten(1)).cpu().numpy()
        output = []
        for image, vector in zip(images, vectors):
            lab = cv2.cvtColor(image, cv2.COLOR_BGR2LAB)
            channels = []
            for plane in cv2.split(lab):
                hist = np.histogram(plane, bins=16, range=(0,256))[0].astype(np.float32)
                hist = np.convolve(hist, [.2,.6,.2], mode="same")
                channels.append(np.sqrt(hist / max(1, hist.sum())))
            output.append(np.concatenate([*channels, vector]).astype(np.float32))
        return np.stack(output)

    def sample_patch(self, frame, framing):
        if framing == "torso":
            return frame
        result = self.pose.predict(frame, imgsz=512, conf=.5, device=self.device, verbose=False)[0]
        if len(result.boxes) != 1:
            return None
        x, y, r, b = torso_box(result.boxes.xyxy[0].tolist())
        return frame[y:b,x:r]


def media_frames(raw, mime):
    import cv2
    import numpy as np
    if mime.startswith("image/"):
        from PIL import Image, ImageOps
        from PIL.JpegImagePlugin import JpegImageFile
        from PIL.PngImagePlugin import PngImageFile
        jpeg = mime == "image/jpeg"
        signature = b"\xff\xd8\xff" if jpeg else b"\x89PNG\r\n\x1a\n"
        if not raw.startswith(signature):
            raise ValueError("Nội dung tệp không khớp định dạng ảnh đã chọn.")
        try:
            decoder = JpegImageFile if jpeg else PngImageFile
            with decoder(io.BytesIO(raw)) as img:
                if img.width * img.height > 12_000_000:
                    raise ValueError("Sai định dạng hoặc ảnh lớn hơn 12 megapixel.")
                yield cv2.cvtColor(np.asarray(ImageOps.exif_transpose(img).convert("RGB")), cv2.COLOR_RGB2BGR)
        except (OSError, SyntaxError, IndexError, Image.DecompressionBombError) as err:
            raise ValueError("Không đọc được ảnh JPEG hoặc PNG.") from err
        return
    if raw[4:8] != b"ftyp":
        raise ValueError("Tệp phải là video MP4.")
    with TemporaryDirectory() as folder:
        path = Path(folder)/"sample.mp4"
        path.write_bytes(raw)
        cap = cv2.VideoCapture(str(path), cv2.CAP_FFMPEG)
        try:
            count, fps, w, h = (cap.get(p) for p in (cv2.CAP_PROP_FRAME_COUNT, cv2.CAP_PROP_FPS,
                                                     cv2.CAP_PROP_FRAME_WIDTH, cv2.CAP_PROP_FRAME_HEIGHT))
            if not (cap.isOpened() and 1 <= count <= 18000 and .1 <= fps <= 240 and
                    count/fps <= 120 and 0 < w*h <= 8_400_000):
                raise ValueError("Video cần đọc được, dài tối đa 2 phút và độ phân giải tối đa 4K.")
            for i in np.linspace(0, int(count)-1, min(int(count), 8), dtype=int):
                cap.set(cv2.CAP_PROP_POS_FRAMES, int(i))
                ok, frame = cap.read()
                if ok:
                    yield frame
        finally:
            cap.release()


def add_sample(path, name, raw, mime, framing, encoder, *, site=""):
    import cv2
    import numpy as np
    name = label(name)
    if mime not in MIMES or framing not in {"person","torso"} or not 0 < len(raw) <= MAX_UPLOAD:
        raise ValueError("Chọn ảnh JPEG, PNG hoặc video MP4 tối đa 32 MiB và kiểu khung hình hợp lệ.")
    crops = []
    for frame in media_frames(raw, mime):
        crop = encoder.sample_patch(frame, framing)
        if crop is not None and usable(crop):
            crops.append(cv2.resize(crop, (144,144), interpolation=cv2.INTER_AREA))
    if not crops:
        raise ValueError("Không lấy được vùng áo đủ rõ. Hãy cắt cận vùng áo hoặc chọn khung có một người.")
    buf = io.BytesIO()
    np.save(buf, encoder.encode(crops), allow_pickle=False)
    _, thumb = cv2.imencode(".jpg", crops[0])
    with closing(connect(path)) as db, db:
        item = db.execute("INSERT INTO uniform_samples(name,mime,views,features,thumbnail,original,site) "
                          "VALUES (?,?,?,?,?,?,?)", (name, mime, len(crops), buf.getvalue(), thumb.tobytes(), raw, site))
        return dict(id=item.lastrowid, name=name, mime=mime, views=len(crops))


class UniformMatcher:
    def __init__(self, path, camera, device):
        self.path, self.camera, self.device = path, camera, device
        self.key = self.shift = self.encoder = None
        self.names, self.features = [], None

    def refresh(self, enabled, timestamp=None):
        import numpy as np
        shift, revision = None, 0
        if enabled and self.camera:
            with closing(connect(self.path)) as db:
                policy = schedule(db, self.camera)
                revision = policy["revision"]
                shift = active_shift(policy["shifts"], time() if timestamp is None else timestamp)
                key = (revision, shift["name"]) if shift else None
                if key != self.key and shift:
                    names, features = [], []
                    ids = shift["samples"]
                    params = ",".join("?" for _ in ids)
                    for row in db.execute(f"SELECT name,features FROM uniform_samples WHERE id IN ({params}) ORDER BY id", ids):
                        data = np.load(io.BytesIO(row["features"]), allow_pickle=False)
                        names.extend([row["name"]] * len(data))
                        features.append(data)
                    self.names, self.features = names, np.concatenate(features)
        key = (revision, shift["name"]) if shift else None
        changed = key != self.key
        self.key, self.shift = key, shift
        if not shift:
            self.names, self.features = [], None
        return changed

    def compare(self, crops):
        import numpy as np
        if self.encoder is None:
            self.encoder = AppearanceEncoder(self.device)
        results = []
        for offset in range(0, len(crops), 16):
            batch = self.encoder.encode(crops[offset:offset+16])
            colours = batch[:,:48] @ self.features[:,:48].T / 3
            textures = batch[:,48:] @ self.features[:,48:].T
            scores = .52 * colours + .48 * textures
            for color, texture, score in zip(colours, textures, scores):
                valid = (color >= .86) & (texture >= .80) & (score >= .89)
                if valid.any():
                    idx = int(np.argmax(np.where(valid, score, -1)))
                    results.append(("match", self.names[idx]))
                elif score.max() < .78:
                    results.append(("different", None))
                else:
                    results.append(("unclear", None))
        return results
