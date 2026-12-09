import argparse
import hashlib
import json
import os
import signal
import sqlite3
from threading import BoundedSemaphore, Lock
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from time import time
from urllib.parse import parse_qs, urlsplit

from access_control import Accounts, LOCAL, public_origin
from camera_control import CameraBusy, CameraFleet
from kitchen_profiles import audit, camera_profile, profiles_by_camera, save_profile
from uniforms import (AppearanceEncoder, MAX_UPLOAD, MIMES, add_sample, label, save_schedule, schedule)
from reporting import (
    DEFAULT_DB, IMAGE_LIMIT, LABELS, REVIEW_LABELS, SAMPLE_SECONDS, connect, initialize, list_events, live_cameras, read_image, read_settings,
    report_csv, review_item, site_filter, summarize, write_settings,
)


ASSETS = Path(__file__).resolve().parent / "dashboard"
STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/dashboard.css": ("dashboard.css", "text/css; charset=utf-8"),
    "/tokens.css": ("tokens.css", "text/css; charset=utf-8"),
    "/base.css": ("base.css", "text/css; charset=utf-8"),
    "/dashboard.js": ("dashboard.js", "text/javascript; charset=utf-8"),
    "/uniforms.js": ("uniforms.js", "text/javascript; charset=utf-8"),
    "/profiles.js": ("profiles.js", "text/javascript; charset=utf-8"),
}
ROOT = Path(__file__).resolve().parent


def selection(query):
    params = parse_qs(query)
    now = int(time())
    start = int(params.get("start", [now - 86400])[0])
    end = int(params.get("end", [now + 1])[0])
    session = int(params["session"][0]) if "session" in params else None
    if not 0 <= start < end <= 253402300799 or (session is not None and not 0 < session < 2**63):
        raise ValueError("Khoảng thời gian hoặc phiên không hợp lệ.")
    camera = params.get("camera", [None])[0]
    return start, end, session, camera


class DashboardHandler(BaseHTTPRequestHandler):
    def reply(self, status, content, kind, *, download=None, etag=None):
        self.send_response(status)
        self.send_header("Content-Type", kind)
        if status != 304:
            self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "private, no-cache" if etag else "no-store")
        if etag:
            self.send_header("ETag", etag)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; img-src 'self' blob:; frame-ancestors 'none'; base-uri 'none'")
        if download:
            self.send_header("Content-Disposition", f'attachment; filename="{download}"')
        if status == 401:
            self.send_header("WWW-Authenticate", 'Basic realm="SEUNIVO", charset="UTF-8"')
        self.end_headers()
        self.wfile.write(content)

    def json_reply(self, status, payload):
        self.reply(status, json.dumps(payload, ensure_ascii=False).encode(), "application/json; charset=utf-8")

    def local_host(self):
        host = self.headers.get("Host", "")
        if host.split(":", 1)[0] not in {"localhost", "127.0.0.1"} and host != self.server.public_host:
            self.json_reply(403, {"error": "Tên miền dashboard chưa được cấu hình."})
            return False
        return True

    def authorize(self):
        if not self.server.accounts:
            self.account = LOCAL
        else:
            self.account = self.server.accounts.authenticate(self.headers.get("Authorization"))
            if self.account is None:
                self.json_reply(401, {"error": "Cần đăng nhập SEUNIVO."})
                return False
        return True

    def get_camera(self, key, *, by_source=False):
        if by_source:
            key = next((row["id"] for row in self.server.camera.snapshots()
                        if row["source_id"] == key and row["configured"]), None)
        camera = self.server.camera.get(key)
        profile = camera_profile(self.server.database, camera.source_id)
        if not self.account.allows(profile["site"]):
            raise ValueError("Camera đã chọn không tồn tại.")
        return camera, profile

    def denied(self):
        self.json_reply(403, {"error": "Tài khoản này không có quyền thực hiện thao tác."})

    def audit(self, action, site, target):
        audit(self.server.database, self.account.username, action, site, target)

    def do_GET(self):
        if not self.local_host():
            return
        address = urlsplit(self.path)
        if address.path == "/healthz":
            self.json_reply(200, {"status": "ok"})
            return
        if address.path == "/readyz":
            requested = [row for row in self.server.camera.snapshots() if row["requested"]]
            ready = sum(row["state"] == "running" and row["frame_age_s"] is not None and
                        row["frame_age_s"] <= 12 for row in requested)
            try:
                with closing(connect(self.server.database)) as db:
                    db.execute("SELECT revision FROM detection_settings WHERE id=1").fetchone()
                operational = ready == len(requested)
            except sqlite3.Error:
                operational = False
            self.json_reply(200 if operational else 503, {"ready": operational, "requested": len(requested), "running": ready})
            return
        if not self.authorize():
            return
        sites = self.account.sites
        if address.path in STATIC:
            name, kind = STATIC[address.path]
            data = (ASSETS / name).read_bytes()
            etag = '"' + hashlib.sha256(data).hexdigest() + '"'
            if self.headers.get("If-None-Match") == etag:
                self.reply(304, b"", kind, etag=etag)
            else:
                self.reply(200, data, kind, etag=etag)
        elif address.path == "/api/me":
            self.json_reply(200, {"username": self.account.username, "role": self.account.role, "sites": sites,
                                  "protected": self.server.accounts is not None})
        elif address.path == "/api/version":
            manifest = ROOT / "release.sha256"
            self.json_reply(200, {"build": hashlib.sha256(manifest.read_bytes()).hexdigest() if manifest.is_file() else None})
        elif address.path == "/api/profile":
            try:
                _, profile = self.get_camera(parse_qs(address.query).get("camera", [None])[0], by_source=True)
                self.json_reply(200, {**profile, "labels": LABELS})
            except ValueError:
                self.json_reply(404, {"error": "Không tìm thấy camera đã cấu hình."})
            except sqlite3.Error:
                self.json_reply(503, {"error": "Chưa đọc được hồ sơ khu vực."})
        elif address.path == "/api/audit":
            try:
                params = []
                scope = site_filter(sites, "site", params)
                with closing(connect(self.server.database)) as db:
                    rows = db.execute(f"SELECT * FROM operator_audit WHERE {scope} ORDER BY id DESC LIMIT 200", params)
                    self.json_reply(200, {"actions": [dict(row) for row in rows]})
            except sqlite3.Error:
                self.json_reply(503, {"error": "Chưa đọc được nhật ký thao tác."})
        elif address.path in {"/api/uniforms", "/api/uniforms/thumbnail", "/api/uniforms/original"}:
            params = parse_qs(address.query)
            try:
                with closing(connect(self.server.database)) as db:
                    if address.path == "/api/uniforms":
                        camera = params.get("camera", [None])[0]
                        media_sites = sites
                        if camera:
                            _, profile = self.get_camera(camera, by_source=True)
                            if self.server.accounts:
                                media_sites = (profile["site"],)
                        args = []
                        scope = site_filter(media_sites, "site", args)
                        library = [dict(r) for r in db.execute(
                            f"SELECT id,name,mime,views FROM uniform_samples WHERE {scope} ORDER BY id DESC", args)]
                        self.json_reply(200, {**schedule(db, camera), "samples": library})
                    else:
                        thumb = address.path.endswith("/thumbnail")
                        column = "thumbnail" if thumb else "original"
                        args = [params.get("id", [""])[0]]
                        scope = site_filter(sites, "site", args)
                        row = db.execute(f"SELECT mime,{column} FROM uniform_samples WHERE id=? AND {scope}", args).fetchone()
                        if row:
                            self.reply(200, row[column], "image/jpeg" if thumb else row["mime"])
                        else:
                            self.json_reply(404, {"error":"Không tìm thấy mẫu."})
            except ValueError:
                self.json_reply(404, {"error": "Không tìm thấy camera đã cấu hình."})
            except sqlite3.Error:
                self.json_reply(503, {"error":"Chưa đọc được thư viện đồng phục."})
        elif address.path == "/api/cameras":
            try:
                with closing(connect(self.server.database)) as db:
                    placements = profiles_by_camera(db)
                    rows = []
                    for row in self.server.camera.snapshots():
                        site, kitchen = placements.get(row["source_id"], ("", ""))
                        if self.account.allows(site):
                            rows.append({**row, "site": site, "kitchen": kitchen})
                    payload = {"cameras": rows}
                    if parse_qs(address.query).get("live") == ["1"]:
                        payload.update(live_by_camera=live_cameras(db, sites=sites), sample_seconds=SAMPLE_SECONDS)
            except sqlite3.Error:
                self.json_reply(503, {"error": "Tạm thời chưa đọc được chỉ số camera."})
                return
            self.json_reply(200, payload)
        elif address.path in {"/api/camera", "/api/camera/frame"}:
            try:
                camera, _ = self.get_camera(parse_qs(address.query).get("id", ["default"])[0])
            except ValueError:
                self.json_reply(404, {"error": "Không tìm thấy camera."})
                return
            except sqlite3.Error:
                self.json_reply(503, {"error": "Tạm thời chưa đọc được cấu hình camera."})
                return
            if address.path.endswith("/frame"):
                jpeg = camera.frame()
                self.reply(200 if jpeg else 204, jpeg or b"", "image/jpeg")
            else:
                self.json_reply(200, camera.snapshot())
        elif address.path.startswith("/api/events/") and address.path.endswith("/image"):
            try:
                image_id = int(address.path.removeprefix("/api/events/").removesuffix("/image"))
                if not 0 < image_id < 2**63:
                    raise ValueError()
                jpeg = read_image(self.server.database, image_id, sites=sites)
            except ValueError:
                jpeg = None
            except sqlite3.Error:
                self.json_reply(503, {"error": "Tạm thời chưa đọc được ảnh."})
                return
            if jpeg:
                self.reply(200, jpeg, "image/jpeg")
            else:
                self.json_reply(404, {"error": "Ảnh sự kiện không có hoặc đã hết thời hạn lưu."})
        elif address.path == "/api/events":
            try:
                params = parse_qs(address.query)
                before = params.get("before", [None])[0]
                gear = params.get("gear", [None])[0]
                if gear is not None and gear not in LABELS:
                    raise ValueError()
                outcome = params.get("outcome", [None])[0]
                if outcome is not None and outcome not in {"pending", *REVIEW_LABELS}:
                    raise ValueError()
                if before is not None:
                    before = int(before)
                    if not 0 < before < 2**63:
                        raise ValueError()
                self.json_reply(200, list_events(self.server.database, *selection(address.query), before=before,
                                                  gear=gear, outcome=outcome, sites=sites))
            except ValueError:
                self.json_reply(400, {"error": "Kiểm tra lại ngày, phiên và trang bị để xem cảnh báo."})
            except sqlite3.Error:
                self.json_reply(503, {"error": "Tạm thời chưa đọc được các cảnh báo."})
        elif address.path == "/api/settings":
            try:
                target = parse_qs(address.query).get("camera", [None])[0]
                if target and sites is not None:
                    self.get_camera(target, by_source=True)
                self.json_reply(200, {**read_settings(self.server.database, target), "labels": LABELS})
            except ValueError:
                self.json_reply(404, {"error": "Không tìm thấy camera đã cấu hình."})
            except sqlite3.Error:
                self.json_reply(503, {"error": "Tạm thời chưa đọc được cấu hình nhận diện."})
        elif address.path in {"/api/summary", "/api/report.csv", "/api/verified.csv"}:
            verified = address.path == "/api/verified.csv"
            try:
                report = summarize(self.server.database, *selection(address.query),
                                   include_events=address.path.endswith(".csv"), verified_only=verified, sites=sites)
            except ValueError:
                self.json_reply(400, {"error": "Kiểm tra lại ngày bắt đầu, ngày kết thúc và phiên đã chọn."})
                return
            except sqlite3.Error:
                self.json_reply(503, {"error": "Cơ sở dữ liệu tạm thời chưa đọc được. Hãy làm mới báo cáo."})
                return
            if address.path.endswith(".csv"):
                filename = "vi-pham-da-xac-minh.csv" if verified else "bao-cao-ppe.csv"
                self.reply(200, report_csv(report, verified_only=verified), "text/csv; charset=utf-8", download=filename)
            else:
                self.json_reply(200, report)
        else:
            self.json_reply(404, {"error": "Không tìm thấy trang."})

    def write_allowed(self, accepted=("application/json",)):
        if not self.local_host() or not self.authorize():
            return False
        host = self.headers["Host"]
        origin = self.server.origin if host == self.server.public_host else f"http://{host}"
        if self.headers.get("Origin") != origin:
            self.json_reply(403, {"error": "Hãy điều khiển từ đúng địa chỉ của dashboard."})
            return False
        if self.account.role == "viewer":
            self.denied()
            return False
        if self.headers.get_content_type() not in accepted:
            self.json_reply(415, {"error": "Định dạng gửi lên không được hỗ trợ."})
            return False
        return True

    def read_payload(self, limit=4096):
        size = int(self.headers.get("Content-Length", 0))
        if not 0 < size <= limit:
            raise ValueError()
        self.connection.settimeout(5)
        payload = json.loads(self.rfile.read(size))
        if not isinstance(payload, dict):
            raise ValueError()
        return payload

    def do_POST(self):
        address = urlsplit(self.path)
        if address.path == "/api/uniforms/capture":
            if not self.write_allowed():
                return
            try:
                data = self.read_payload()
                camera, _ = self.get_camera(data.get("id"))
                if camera.source_id != data.get("source_id"):
                    raise ValueError("Nguồn camera đã thay đổi. Chọn lại camera.")
                self.reply(200, camera.sample_frame(), "image/jpeg")
            except (TypeError, ValueError) as err:
                self.json_reply(400, {"error":str(err) or "Chọn một camera đang chạy."})
            except (TimeoutError, sqlite3.Error):
                self.json_reply(503, {"error":"Chưa nhận được khung mới. Hãy chụp lại."})
            return
        if address.path == "/api/uniforms":
            if not self.write_allowed(MIMES):
                return
            if not self.server.uniform_slot.acquire(blocking=False):
                self.json_reply(429, {"error":"Đang xử lý một mẫu khác. Vui lòng thử lại."})
                return
            try:
                size = int(self.headers.get("Content-Length", 0))
                if not 0 < size <= MAX_UPLOAD:
                    self.json_reply(413, {"error":"Tệp phải có dung lượng từ 1 byte đến 32 MiB."})
                    return
                params = parse_qs(address.query)
                name = label(params.get("name", [""])[0])
                site = ""
                if self.server.accounts:
                    _, profile = self.get_camera(params.get("camera", [None])[0], by_source=True)
                    site = profile["site"]
                    if not site:
                        raise ValueError("Gán camera vào một trường trước khi lưu mẫu.")
                self.connection.settimeout(45)
                raw = self.rfile.read(size)
                if len(raw) != size:
                    raise ValueError("Tệp chưa tải xong.")
                if self.server.uniform_encoder is None:
                    self.server.uniform_encoder = AppearanceEncoder()
                sample = add_sample(self.server.database, name, raw, self.headers.get_content_type(),
                                    params.get("framing", ["person"])[0], self.server.uniform_encoder, site=site)
                self.audit("uniform.upload", site, sample["id"])
                self.json_reply(201, sample)
            except (ValueError, TimeoutError) as err:
                self.json_reply(400, {"error":str(err) or "Tệp không hợp lệ."})
            except (OSError, sqlite3.Error, RuntimeError) as err:
                self.json_reply(503, {"error":"Không thể xử lý hoặc lưu mẫu ngay lúc này."})
            finally:
                self.server.uniform_slot.release()
            return
        if not self.write_allowed():
            return
        if self.path != "/api/camera":
            self.json_reply(404, {"error": "Không tìm thấy trang."})
            return
        try:
            payload = self.read_payload()
            action = payload.get("action")
            url = payload.get("url")
            show = payload.get("preview", True)
            if (url is not None and not isinstance(url, str)) or type(show) is not bool:
                raise ValueError()
            if not isinstance(action, str):
                raise ValueError()
            if self.account.role != "admin" and (action not in {"start", "stop", "preview"}
                                                  or url is not None or payload.get("name") is not None):
                self.denied()
                return
            key = payload.get("id", "default")
            with self.server.operations:
                site = self.get_camera(key)[1]["site"] if action != "add" else ""
                state = self.server.camera.operate(action, key, url=url, name=payload.get("name"), preview=show)
                self.audit("camera." + action, site, state["source_id"])
        except CameraBusy as error:
            self.json_reply(409, {"error": str(error)})
            return
        except (ValueError, TimeoutError) as error:
            message = str(error) if type(error) is ValueError and str(error).startswith(("URL camera", "Hãy nhập URL", "Tên camera", "Camera đã chọn", "Luồng RTSP")) else "Kiểm tra URL RTSP và thao tác đã chọn."
            self.json_reply(400, {"error": message})
            return
        except (OSError, sqlite3.Error):
            self.json_reply(503, {"error": "Không ghi được cấu hình camera. Kiểm tra quyền ghi và dung lượng thư mục dữ liệu."})
            return
        self.json_reply(200, state)

    def do_PUT(self):
        if not self.write_allowed():
            return
        if self.path == "/api/profile":
            self.save_profile()
            return
        if self.path == "/api/uniforms/schedule":
            try:
                data = self.read_payload(32768)
                key = data.get("camera")
                with self.server.operations:
                    _, profile = self.get_camera(key, by_source=True)
                    site = profile["site"] if self.server.accounts else None
                    saved = save_schedule(self.server.database, key, data.get("revision"), data.get("shifts"), site=site)
                    if saved is not None:
                        self.audit("uniform.schedule", profile["site"], key)
                if saved is None:
                    self.json_reply(409, {"error":"Lịch đã thay đổi ở cửa sổ khác. Bấm Đọc lại lịch trước khi chỉnh sửa."})
                else:
                    self.json_reply(200, saved)
            except (ValueError, TimeoutError) as err:
                self.json_reply(400, {"error":str(err) or "Lịch ca không hợp lệ."})
            except sqlite3.Error:
                self.json_reply(503, {"error":"Chưa lưu được lịch ca."})
            return
        if self.path == "/api/review":
            try:
                data = self.read_payload()
                event_id = data.get("event_id")
                # Old clients can complete only the first version of evidence.
                version = data.get("evidence_revision", 1)
                if type(version) is not int or not 0 < version < 2**63:
                    raise ValueError()
                revision = review_item(self.server.database, event_id, data.get("gear"), data.get("outcome"),
                                       data.get("previous"), evidence_revision=version, actor=self.account.username,
                                       sites=self.account.sites)
                if revision is None:
                    self.json_reply(409, {"error": "Ảnh, nhận định AI hoặc kết luận đã thay đổi. Hãy mở lại sự kiện."})
                else:
                    self.json_reply(200, revision)
            except (ValueError, TimeoutError):
                self.json_reply(400, {"error": "Mục hoặc kết luận đối soát không hợp lệ."})
            except sqlite3.Error:
                self.json_reply(503, {"error": "Chưa lưu được đối soát."})
            return
        if self.path != "/api/settings":
            self.json_reply(404, {"error": "Không tìm thấy trang."})
            return
        if self.account.role != "admin":
            self.denied()
            return
        try:
            payload = self.read_payload()
            target = payload.get("camera")
            if "enabled" not in payload:
                raise ValueError()
            tile_plan = {"tile_plan": payload["tile_plan"]} if "tile_plan" in payload else {}
            with self.server.operations:
                site = self.get_camera(target, by_source=True)[1]["site"] if target is not None else ""
                settings = write_settings(self.server.database, payload["enabled"], payload.get("revision"), target, **tile_plan)
                if settings is not None:
                    self.audit("policy.save", site, target or "global")
            if settings is None:
                fresh = read_settings(self.server.database, target)
                self.json_reply(409, {**fresh, "error": "Cấu hình vừa được thay đổi. Hãy chọn lại các nhóm cần bật."})
                return
        except (ValueError, TimeoutError) as error:
            self.json_reply(400, {"error": str(error) or "Cấu hình nhận diện không hợp lệ."})
            return
        except sqlite3.Error:
            self.json_reply(503, {"error": "Tạm thời chưa lưu được cấu hình nhận diện."})
            return
        self.json_reply(200, settings)

    def save_profile(self):
        try:
            data = self.read_payload(65536)
            key, site, kitchen = (data.get(field) for field in ("camera", "site", "kitchen"))
            with self.server.operations:
                camera, old = self.get_camera(key, by_source=True)
                moving = site != old["site"] or kitchen != old["kitchen"]
                if moving and self.account.role != "admin":
                    self.denied()
                    return
                state = camera.snapshot()
                if moving and (state["requested"] or state["state"] in {"running", "starting", "waiting", "stopping"}):
                    self.json_reply(409, {"error": "Dừng camera trước khi đổi trường hoặc bếp."})
                    return
                saved = save_profile(self.server.database, key, data.get("revision"), site, kitchen, data.get("zones"),
                                     actor=self.account.username)
            if saved is None:
                self.json_reply(409, {"error": "Hồ sơ vừa thay đổi. Hãy đọc lại trước khi lưu."})
            else:
                self.json_reply(200, {**saved, "labels": LABELS})
        except (ValueError, TimeoutError) as err:
            self.json_reply(400, {"error": str(err) or "Hồ sơ khu vực không hợp lệ."})
        except sqlite3.Error:
            self.json_reply(503, {"error": "Chưa lưu được hồ sơ khu vực."})

    def log_request(self, *_):
        pass


class DashboardServer(ThreadingHTTPServer):
    def server_close(self):
        if hasattr(self, "camera"):
            self.camera.close()
        super().server_close()


def create_server(database, port, *, bind="127.0.0.1", device="auto", detail="auto", image_limit=IMAGE_LIMIT,
                  auth_file=None, origin=None):
    auth_file = auth_file or os.getenv("PPE_AUTH_FILE")
    public = public_origin(origin or os.getenv("PPE_PUBLIC_ORIGIN"))
    if public and not auth_file:
        raise ValueError("Cần cấu hình PPE_AUTH_FILE khi công bố dashboard qua HTTPS.")
    accounts = Accounts(auth_file) if auth_file else None
    initialize(database)
    server = DashboardServer((bind, port), DashboardHandler)
    server.database = database
    server.accounts = accounts
    server.origin, server.public_host = public or (None, None)
    server.operations = Lock()
    server.uniform_slot = BoundedSemaphore(1)
    server.uniform_encoder = None
    server.camera = CameraFleet(database, device, detail, image_limit)
    server.camera.resume()
    return server


def main():
    parser = argparse.ArgumentParser(description="Dashboard quan sát đồng phục bếp.")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB, help="Tệp SQLite dùng chung với app.py.")
    parser.add_argument("--port", type=int, default=8765, help="Cổng dashboard, mặc định 8765.")
    parser.add_argument("--bind", choices=("127.0.0.1", "0.0.0.0"), default="127.0.0.1")
    parser.add_argument("--device", default="auto")
    parser.add_argument("--detail", choices=("auto", "standard", "far"), default="auto")
    parser.add_argument("--image-limit", type=int, default=IMAGE_LIMIT)
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("--port phải nằm trong khoảng từ 1 đến 65535.")
    if args.image_limit < 0:
        parser.error("--image-limit phải từ 0 trở lên.")
    def terminate(*_):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, terminate)
    try:
        with create_server(args.db, args.port, bind=args.bind, device=args.device,
                           detail=args.detail, image_limit=args.image_limit) as server:
            print(f"Dashboard: http://127.0.0.1:{args.port}", flush=True)
            print(f"Dữ liệu: {args.db}", flush=True)
            server.serve_forever()
    except KeyboardInterrupt:
        return 0
    except (OSError, ValueError, sqlite3.Error) as error:
        parser.exit(1, f"Lỗi mở dashboard: {error}\n")


if __name__ == "__main__":
    raise SystemExit(main())
