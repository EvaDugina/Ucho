"""Раздельные сессии на компьютере и краткосрочное сопряжение по Wi-Fi."""
import hashlib
import secrets
import time
from ipaddress import IPv4Address, IPv4Network

import segno
from aiohttp import web

COOKIE = "ucho_dev_session"
LAN_PORT = 8081
PAIR_SECONDS = 180
OWNER_TTL = 30 * 86400
PHONE_TTL = 8 * 3600


def wifi_address(value):
    if not value:
        return ""
    address = IPv4Address(value)
    if not any(address in IPv4Network(net) for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")):
        raise ValueError("Укажите частный IPv4-адрес компьютера в сети Wi-Fi.")
    return f"{address}:{LAN_PORT}"


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


class Devices:
    def __init__(self, db, key, wifi=""):
        self.db = db
        self.key = key
        self.wifi = wifi
        self.phone = {}
        self.invitation = None
        with db:
            db.execute("CREATE TABLE IF NOT EXISTS devices (digest TEXT PRIMARY KEY, expires INTEGER NOT NULL)")
            db.execute("DELETE FROM devices WHERE expires <= ?", (time.time(),))

    def check_origin(self, request):
        # Номер слушающего сокета определяет границу доступа даже при подмене Host.
        addr = request.transport.get_extra_info("sockname")
        mobile = bool(self.wifi and addr[1] == LAN_PORT)
        if mobile:
            allowed = request.host == self.wifi
        else:
            host = request.host.partition(":")[0]
            allowed = host in {"localhost", "127.0.0.1"} and request.host in {host, f"{host}:{addr[1]}"}
        if not allowed:
            raise web.HTTPForbidden(text="Адрес не входит в список разрешённых.")
        request["mobile"] = mobile
        origin = request.headers.get("Origin")
        if origin and origin != f"http://{request.host}":
            raise web.HTTPForbidden(text="Откройте страницу стенда напрямую.")

    def authorized(self, request):
        hashed = digest(request.cookies.get(COOKIE, ""))
        if request["mobile"]:
            request["phone_id"] = hashed
            return self.phone.get(hashed, 0) > time.time()
        return self.db.execute("SELECT 1 FROM devices WHERE digest=? AND expires>?",
                               (hashed, time.time())).fetchone() is not None

    def invite(self):
        if not self.wifi:
            raise web.HTTPConflict(text="Доступ по Wi-Fi выключен.")
        code = f"{secrets.randbelow(10**8):08d}"
        self.invitation = (digest(code), time.monotonic() + PAIR_SECONDS, 5)
        url = f"http://{self.wifi}/"
        qr = segno.make_qr(url + "#pair=" + code, error="m")
        return {"url": url, "code": code, "expires": PAIR_SECONDS, "png": qr.png_data_uri(scale=7)}

    def expire_phones(self):
        now = time.time()
        self.phone = {key: end for key, end in self.phone.items() if end > now}

    def exchange(self, code):
        if not self.invitation:
            return False
        expected, end, attempts = self.invitation
        self.invitation = None
        if time.monotonic() >= end:
            return False
        if secrets.compare_digest(expected, digest(code)):
            return True
        if attempts > 1:
            self.invitation = (expected, end, attempts - 1)
        return False

    def login(self, request, data):
        mobile = request["mobile"]
        key = data.get("key")
        code = data.get("pair")
        if mobile:
            if not isinstance(code, str) or not self.exchange(code):
                raise web.HTTPUnauthorized(text="Код неверен или истёк. Покажите новый QR-код на компьютере.")
        elif not isinstance(key, str) or not secrets.compare_digest(self.key.encode(), key.encode()):
            raise web.HTTPUnauthorized(text="Откройте актуальную ссылку владельца на компьютере.")
        token = secrets.token_urlsafe(32)
        ttl = PHONE_TTL if mobile else OWNER_TTL
        if mobile:
            self.phone[digest(token)] = time.time() + ttl
        else:
            with self.db:
                self.db.execute("INSERT INTO devices VALUES(?,?)", (digest(token), int(time.time()) + ttl))
        response = web.json_response({"ok": True})
        response.set_cookie(COOKIE, token, max_age=ttl, httponly=True, samesite="Strict", path="/")
        return response

    def logout(self, request):
        hashed = digest(request.cookies.get(COOKIE, ""))
        if request["mobile"]:
            self.phone.pop(hashed, None)
        else:
            with self.db:
                self.db.execute("DELETE FROM devices WHERE digest=?", (hashed,))
        response = web.json_response({"ok": True})
        response.del_cookie(COOKIE, path="/")
        return response
