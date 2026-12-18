import os
import secrets
import socket
import sys
import time
from pathlib import Path

from ..dev import _check_vault

KEY_FILE = Path("/tmp/ucho-web-key")


def main():
    os.environ["UCHO_DEV_WEB"] = "1"
    from ..config import DEBUG

    if not DEBUG:
        if sys.argv[1:] == ["login"]:
            raise SystemExit("Веб-чат выключен. Укажите DEBUG=true в .env.dev и пересоздайте web.")
        return
    if sys.argv[1:] == ["login"]:
        for _ in range(150):
            if KEY_FILE.is_file() and (key := KEY_FILE.read_text().strip()):
                print("http://127.0.0.1:8080/#key=" + key)
                return
            time.sleep(.1)
        raise SystemExit("Стенд ещё не готов. Проверьте состояние сервиса web.")
    _check_vault()
    from aiohttp import web

    from ..services.apples import PUBLICATION
    from .apples import create_app
    from .devices import LAN_PORT, wifi_address

    wifi = wifi_address(os.environ.get("UCHO_WEB_LAN_IP"))
    key = secrets.token_urlsafe(32)
    KEY_FILE.write_text(key)
    KEY_FILE.chmod(0o600)
    app = create_app(key, Path("/history/apples"), wifi=wifi,
                     history_path=Path("/history/chats.sqlite3"), publication=PUBLICATION)
    extra = socket.create_server(("0.0.0.0", LAN_PORT)) if wifi else None
    web.run_app(app, host="0.0.0.0", port=8080, sock=extra, access_log=None, print=None)


if __name__ == "__main__":
    main()
