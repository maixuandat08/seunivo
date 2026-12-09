import json
import os
import re
from concurrent.futures import Future
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Event, Lock, Thread
from time import monotonic
from types import SimpleNamespace
from urllib.parse import urlsplit
from uuid import uuid4

from app import run, validate_rtsp
from reporting import IMAGE_LIMIT


class CameraBusy(RuntimeError):
    pass


class CameraController:
    def __init__(self, database, device="auto", detail="auto", image_limit=IMAGE_LIMIT, runner=run, *, camera_id="default"):
        self.id = camera_id
        self.source_id = uuid4().hex if camera_id == "default" else camera_id
        self.name = "Camera 1" if camera_id == "default" else "Camera"
        self.image_limit = image_limit
        self._args = SimpleNamespace(db=database, device=device, detail=detail, image_limit=image_limit,
                                     model=None, confidence=0.25, ppe_confidence=None,
                                     no_display=True, max_frames=None)
        self._runner = runner
        self._lock = Lock()
        self._worker = None
        self._stop = Event()
        suffix = ".rtsp" if camera_id == "default" else f".{camera_id}.rtsp"
        self._source_file = Path(str(database) + suffix)
        self._url = None
        self._source = None
        self._desired = False
        self._show = True
        self._state = "stopped"
        self._frame_at = 0.0
        self._input_at = 0.0
        self._reconnects = 0
        self._retry_at = 0.0
        self._preview_at = 0.0
        self._jpeg = None
        self._sample = None
        self._error = None
        try:
            saved = self._source_file.read_text(encoding="utf-8").strip()
            self.source_id = camera_id
            if saved.startswith("{"):
                record = json.loads(saved)
                self.name = camera_name(record["name"])
                self.source_id = record.get("source_id", camera_id)
                if self.source_id != "default" and not re.fullmatch("[a-f0-9]{32}", self.source_id):
                    raise ValueError()
                saved = record["url"]
                self._desired = record.get("running") is True
                self._show = record.get("preview") is not False
            self._source = saved
            self._url = resolve_source(saved)
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            self._error = "Không đọc được luồng đã lưu. Kiểm tra quyền thư mục dữ liệu hoặc lưu lại URL RTSP."

    def _require_stopped(self):
        if self._worker is not None and self._worker.is_alive():
            raise CameraBusy("Hãy dừng camera đang chạy trước khi đổi nguồn hoặc chạy lại.")

    def _save_source(self, source, name, *, running=False, preview=True, state_only=False):
        url = self._url if state_only else resolve_source(source)
        source_id = self.source_id
        if not state_only and self._url and stream_key(self._url) != stream_key(url):
            source_id = uuid4().hex
        # Close the private file before replacing it, including on Windows.
        stream = NamedTemporaryFile(mode="w", encoding="utf-8", dir=self._source_file.parent,
                                    prefix=".camera-", suffix=".rtsp", delete=False)
        try:
            with stream:
                json.dump({"name": name, "url": source, "source_id": source_id,
                           "running": running, "preview": preview}, stream, ensure_ascii=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(stream.name, self._source_file)
        finally:
            Path(stream.name).unlink(missing_ok=True)
        self._source, self._url, self.name = source, url, name
        self._desired, self._show, self.source_id = running, preview, source_id

    def configure(self, url, name=None):
        name = camera_name(name) if name is not None else self.name
        with self._lock:
            self._require_stopped()
            self._save_source(url, name, preview=self._show)
            self._error = None
            self._state = "stopped"

    def forget(self):
        with self._lock:
            self._require_stopped()
            self._source_file.unlink(missing_ok=True)
            self._url = None
            self._source = None
            self._desired = False
            if self.id == "default":
                self.source_id = uuid4().hex
                self.name = "Camera 1"
            self._error = None
            self._state = "stopped"

    def start(self, url=None, *, preview=True, name=None):
        with self._lock:
            self._require_stopped()
            source = self._source if url is None else url
            if source is None:
                raise ValueError("Hãy nhập URL RTSP trước khi bắt đầu.")
            self._save_source(source, camera_name(name) if name is not None else self.name, running=True, preview=preview)
            self._launch()

    def _launch(self):
        self._stop = Event()
        self._state = "starting"
        self._frame_at = self._input_at = 0.0
        self._started_at = monotonic()
        self._preview_at = 0.0
        self._jpeg = None
        self._error = None
        self._args.camera_id, self._args.camera_name = self.source_id, self.name
        self._worker = Thread(target=self._capture, args=(self._url, self._stop), daemon=True)
        self._worker.start()

    def restore_if_requested(self):
        with self._lock:
            if (not self._desired or not self._source or monotonic() < self._retry_at
                    or (self._worker and self._worker.is_alive())):
                return
            try:
                self._url = resolve_source(self._source)
            except (ValueError, OSError):
                self._state = "error"
                self._error = "Chưa mở được cấu hình nguồn camera."
                self._retry_at = monotonic() + 12
                return
            self._launch()

    def _capture(self, url, stop):
        error = None
        try:
            self._runner(self._args, url, stop=stop, preview=self)
        except Exception as exc:
            print(f"Camera worker exited with {type(exc).__name__}.", flush=True)
            if not stop.is_set():
                error = "Không khởi động được phân tích. Kiểm tra GPU, mô hình và nhật ký container."
        with self._lock:
            self._error = error
            self._state = "error" if error else "stopped"
            self._retry_at = monotonic() + 12
            self._jpeg = None

    def stop(self, *, persist=True):
        with self._lock:
            if persist and self._desired and self._source:
                self._save_source(self._source, self.name, preview=self._show, state_only=True)
            if self._worker is not None and self._worker.is_alive():
                self._state = "stopping"
                self._stop.set()
            self._jpeg = None

    def close(self, timeout=15):
        self.stop(persist=False)
        with self._lock:
            worker = self._worker
        if worker is not None:
            worker.join(timeout=timeout)

    def set_preview(self, enabled):
        with self._lock:
            if self._source:
                self._save_source(self._source, self.name, running=self._desired, preview=enabled, state_only=True)
            else:
                self._show = enabled
            if not enabled:
                self._jpeg = None
                self._preview_at = 0.0

    def frame_received(self):
        with self._lock:
            if not self._stop.is_set():
                self._state = "running"
                self._frame_at = monotonic()

    def input_received(self):
        with self._lock:
            self._input_at = monotonic()

    def input_retry(self):
        with self._lock:
            self._reconnects += 1

    def sample_frame(self):
        with self._lock:
            if self._state != "running" or self._stop.is_set():
                raise ValueError("Bật camera và chờ có hình trước khi lấy mẫu.")
            if self._sample is None:
                self._sample = Future()
            request = self._sample
        try:
            return request.result(timeout=8)
        finally:
            with self._lock:
                if self._sample is request:
                    self._sample = None

    def supply_sample(self, frame):
        with self._lock:
            request = self._sample
            if request is None or request.done():
                return
        import cv2
        ok, jpeg = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 94])
        if ok:
            with self._lock:
                if self._sample is request and not request.done():
                    request.set_result(jpeg.tobytes())

    def wants_frame(self):
        with self._lock:
            return self._show and not self._stop.is_set() and monotonic() - self._preview_at >= 0.25

    def publish(self, jpeg):
        with self._lock:
            if self._show and not self._stop.is_set():
                self._jpeg = jpeg
                self._preview_at = monotonic()

    def frame(self):
        with self._lock:
            return self._jpeg if self._show and monotonic() - self._preview_at < 5 else None

    def snapshot(self):
        with self._lock:
            now = monotonic()
            frame_age = now - self._frame_at if self._frame_at else None
            input_age = now - self._input_at if self._input_at else None
            stale = now - (self._frame_at or getattr(self, "_started_at", now)) >= 7
            state = "waiting" if stale and self._state in {"starting", "running"} else self._state
            return {"id": self.id, "source_id": self.source_id, "name": self.name, "state": state,
                    "configured": self._source is not None, "preview": self._show, "requested": self._desired,
                    "frame_age_s": round(frame_age, 1) if frame_age is not None else None,
                    "input_age_s": round(input_age, 1) if input_age is not None else None,
                    "reconnects": self._reconnects,
                    "has_frame": self._jpeg is not None and now - self._preview_at < 5,
                    "error": self._error, "image_limit": self.image_limit}


def resolve_source(source):
    if not isinstance(source, str):
        raise ValueError("URL camera không hợp lệ.")
    if source.startswith("secret://"):
        key = source.removeprefix("secret://")
        location = os.getenv("PPE_SECRET_DIR")
        if location and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", key):
            directory = Path(location).resolve()
            file = (directory / key).resolve()
            if file.parent == directory:
                try:
                    url = file.read_text(encoding="utf-8-sig").strip()
                except OSError:
                    raise ValueError("URL camera không đọc được từ thư mục bí mật.") from None
                return validate_rtsp(url)
        raise ValueError("URL camera tham chiếu bí mật không hợp lệ.")
    return validate_rtsp(source)


def camera_name(value):
    if (not isinstance(value, str) or not 1 <= len(value.strip()) <= 64
            or not value.strip().isprintable() or value.strip()[0] in "=+-@" or "://" in value):
        raise ValueError("Tên camera không hợp lệ.")
    return value.strip()


def stream_key(url):
    parts = urlsplit(url)
    return parts.scheme, parts.hostname, parts.port or (554 if parts.scheme == "rtsp" else 322), parts.path or "/", parts.query


class CameraFleet:
    def __init__(self, database, device="auto", detail="auto", image_limit=IMAGE_LIMIT, runner=run):
        self._options = (database, device, detail, image_limit, runner)
        self._lock = Lock()
        self._shutdown = Event()
        self._supervisor = None
        self._cameras = {"default": CameraController(*self._options)}
        for path in database.parent.glob(database.name + ".*.rtsp"):
            identifier = path.name[len(database.name) + 1:-5]
            if re.fullmatch(r"[a-f0-9]{32}", identifier):
                self._cameras[identifier] = CameraController(*self._options, camera_id=identifier)

    def _get(self, identifier):
        if not isinstance(identifier, str) or identifier not in self._cameras:
            raise ValueError("Camera đã chọn không tồn tại.")
        return self._cameras[identifier]

    def get(self, identifier):
        with self._lock:
            return self._get(identifier)

    def snapshots(self):
        with self._lock:
            return [camera.snapshot() for camera in self._cameras.values()]

    def operate(self, action, identifier="default", *, url=None, name=None, preview=True):
        with self._lock:
            if action == "add":
                name = camera_name(name)
                primary = self._cameras["default"]
                camera = primary if not primary._source and not primary._error else CameraController(*self._options, camera_id=uuid4().hex)
            else:
                camera = self._get(identifier)
            if action in {"add", "configure", "start"}:
                source = url if url is not None else camera._source
                name = camera_name(name) if name is not None else camera.name
                if not source:
                    raise ValueError("Hãy nhập URL RTSP trước khi bắt đầu.")
                resolved = resolve_source(source)
                if camera.id != "default" and name.casefold() == "camera 1":
                    raise ValueError("Tên camera này được dành cho nguồn đầu tiên.")
                for other in self._cameras.values():
                    if other is camera:
                        continue
                    if name.casefold() == other.name.casefold():
                        raise ValueError("Tên camera đã được sử dụng.")
                    if other._url and stream_key(resolved) == stream_key(other._url):
                        raise ValueError("Luồng RTSP này đã được lưu cho camera khác.")
                if action == "start":
                    camera.start(url, preview=preview, name=name)
                else:
                    camera.configure(source, name)
                    if action == "add":
                        self._cameras[camera.id] = camera
            elif action == "forget":
                camera.forget()
                if camera.id != "default":
                    del self._cameras[camera.id]
            elif action == "stop":
                camera.stop()
            elif action == "preview":
                camera.set_preview(preview)
            else:
                raise ValueError()
            return camera.snapshot()

    def resume(self):
        def supervise():
            while not self._shutdown.is_set():
                with self._lock:
                    for camera in self._cameras.values():
                        camera.restore_if_requested()
                self._shutdown.wait(2)
        self._supervisor = Thread(target=supervise, name="camera-supervisor", daemon=True)
        self._supervisor.start()

    def close(self):
        self._shutdown.set()
        if self._supervisor:
            self._supervisor.join(timeout=4)
        with self._lock:
            cameras = list(self._cameras.values())
        for camera in cameras:
            camera.stop(persist=False)
        deadline = monotonic() + 28
        for camera in cameras:
            camera.close(timeout=max(0, deadline - monotonic()))
