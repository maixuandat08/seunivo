"""Optional local accounts. Terminate public HTTPS at a trusted reverse proxy."""
import argparse
import base64
import binascii
import hashlib
import hmac
import json
import re
import secrets
from collections import OrderedDict
from dataclasses import dataclass
from getpass import getpass
from pathlib import Path
from threading import BoundedSemaphore, Lock
from time import monotonic
from urllib.parse import urlsplit

from kitchen_profiles import SITE


ITERATIONS = 210_000
USERNAME = re.compile(r"[A-Za-z0-9_.@-]{1,64}")
ROLES = {"admin", "operator", "viewer"}


@dataclass(frozen=True)
class Account:
    username: str
    role: str
    sites: tuple | None

    def allows(self, site):
        return self.sites is None or site in self.sites


LOCAL = Account("local", "admin", None)


def public_origin(value):
    if not value:
        return None
    try:
        parts = urlsplit(value)
        if (parts.scheme == "https" and parts.hostname and parts.username is None and parts.port != 0
                and not (parts.path or parts.query or parts.fragment) and not any(c.isspace() for c in value)):
            return value, parts.netloc
    except ValueError:
        pass
    raise ValueError("PPE_PUBLIC_ORIGIN phải là nguồn HTTPS đầy đủ, không có đường dẫn.")


def digest(password, salt):
    return hashlib.pbkdf2_hmac("sha256", password, salt, ITERATIONS)


def make_record(username, role, sites, password):
    if not 12 <= len(password) <= 256:
        raise ValueError("Mật khẩu cần từ 12 đến 256 ký tự.")
    salt = secrets.token_bytes(16)
    record = {"username": username, "role": role, "sites": list(sites), "salt": salt.hex(),
              "digest": digest(password.encode(), salt).hex()}
    read_record(record)
    return record


def read_record(record):
    if not isinstance(record, dict):
        raise ValueError("Danh sách tài khoản không hợp lệ.")
    username, role, sites = (record.get(k) for k in ("username", "role", "sites"))
    if (not isinstance(username, str) or not USERNAME.fullmatch(username)
            or not isinstance(role, str) or role not in ROLES or not isinstance(sites, list)
            or len(sites) > 200 or not all(isinstance(v, str) and SITE.fullmatch(v) for v in sites)
            or (role != "admin" and not sites) or (role == "admin" and sites)):
        raise ValueError("Tên, vai trò hoặc danh sách trường của tài khoản không hợp lệ.")
    try:
        salt = bytes.fromhex(record["salt"])
        expected = bytes.fromhex(record["digest"])
    except (KeyError, TypeError, ValueError):
        raise ValueError("Tài khoản cần mã băm và salt hợp lệ.") from None
    if len(salt) != 16 or len(expected) != 32:
        raise ValueError("Tài khoản cần mã băm và salt hợp lệ.")
    return Account(username, role, None if role == "admin" else tuple(sorted(set(sites)))), salt, expected


class Accounts:
    def __init__(self, path):
        raw = json.loads(Path(path).read_text(encoding="utf-8-sig"))
        if not isinstance(raw, list) or not 1 <= len(raw) <= 500:
            raise ValueError("Tệp tài khoản cần chứa danh sách từ 1 đến 500 tài khoản.")
        records = [read_record(r) for r in raw]
        self.users = {a.username: (a, salt, expected) for a, salt, expected in records}
        if len(self.users) != len(records) or not any(a.role == "admin" for a, _, _ in records):
            raise ValueError("Tài khoản phải khác tên và cần ít nhất một quản trị viên.")
        self.cache = OrderedDict()
        self.cache_lock = Lock()
        self.verifiers = BoundedSemaphore(4)

    def authenticate(self, header):
        if not header or not header.startswith("Basic ") or len(header) > 1600:
            return None
        try:
            raw = base64.b64decode(header[6:], validate=True)
            username, sep, password = raw.partition(b":")
            username = username.decode("utf-8")
        except (binascii.Error, UnicodeError):
            return None
        if not sep or not password or username not in self.users:
            return None
        key = hashlib.sha256(raw).digest()
        now = monotonic()
        with self.cache_lock:
            cached = self.cache.pop(key, None)
            if cached and cached[1] > now:
                self.cache[key] = cached
                return cached[0]
        account, salt, expected = self.users[username]
        if not self.verifiers.acquire(blocking=False):
            return None
        try:
            if not hmac.compare_digest(digest(password, salt), expected):
                return None
        finally:
            self.verifiers.release()
        with self.cache_lock:
            self.cache[key] = (account, now + 240)
            if len(self.cache) > 256:
                self.cache.popitem(last=False)
        return account


def main():
    parser = argparse.ArgumentParser(description="Tạo một dòng tài khoản đã băm cho danh sách SEUNIVO.")
    parser.add_argument("username")
    parser.add_argument("role", choices=sorted(ROLES))
    parser.add_argument("sites", nargs="*")
    args = parser.parse_args()
    try:
        password = getpass("Mật khẩu: ")
        if password != getpass("Nhập lại: "):
            raise ValueError("Hai lần nhập mật khẩu không khớp.")
        print(json.dumps(make_record(args.username, args.role, args.sites, password)))
    except ValueError as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
