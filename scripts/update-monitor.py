"""Watch the public Soulmask Linux server depot and coordinate updates."""

import json
import os
from pathlib import Path
import re
import socket
import time
from urllib.parse import urlencode
from urllib.request import urlopen
from uuid import uuid4
import zlib

APP_ID = "3017300"
DEPOT_ID = 3017301
STATE = Path("/update-state/pending")
BACKUPS = Path("/world-backups")
DEPOT_CONFIG = Path("/server-files/.depotdownloader/depot.config")
POLL_SECONDS = 15 * 60
RETRY_SECONDS = 30 * 60
HOST = "soulmask-map1"


def protobuf_varint(data, start):
    value = 0
    for shift in range(0, 64, 7):
        byte = data[start]
        start += 1
        value |= (byte & 127) << shift
        if byte < 128:
            return value, start
    raise ValueError("Invalid DepotDownloader varint")


def protobuf_fields(data):
    offset = 0
    while offset < len(data):
        tag, offset = protobuf_varint(data, offset)
        value, offset = protobuf_varint(data, offset)
        if tag & 7 == 0:
            yield tag >> 3, value
        elif tag & 7 == 2 and offset + value <= len(data):
            yield tag >> 3, data[offset:offset + value]
            offset += value
        else:
            raise ValueError("Unexpected DepotDownloader config field")


def installed_manifest():
    # DepotDownloader 3.4 stores a raw DEFLATE protobuf map of depot to manifest ID.
    config = zlib.decompress(DEPOT_CONFIG.read_bytes(), wbits=-15)
    for field, entry in protobuf_fields(config):
        if field == 1 and isinstance(entry, bytes):
            pair = dict(protobuf_fields(entry))
            manifest = pair.get(2)
            if pair.get(1) == DEPOT_ID and isinstance(manifest, int):
                if 0 < manifest < (1 << 64) - 1:
                    return manifest
    raise ValueError("Installed Linux depot manifest unavailable")


def public_build():
    with urlopen(f"https://api.steamcmd.net/v1/info/{APP_ID}", timeout=15) as response:
        depots = json.load(response)["data"][APP_ID]["depots"]
    build = depots["branches"]["public"]["buildid"]
    manifest = depots[str(DEPOT_ID)]["manifests"]["public"]
    manifest = int(manifest["gid"] if isinstance(manifest, dict) else manifest)
    build = int(build)
    if build <= 0 or not 0 < manifest < (1 << 64) - 1:
        raise ValueError("Steam returned an invalid public build or manifest")
    return build, manifest


def player_count():
    port = int(os.getenv("QUERY_PORT", "27015"))
    request = b"\xff\xff\xff\xffTSource Engine Query\0"
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as connection:
        connection.settimeout(5)
        connection.connect((HOST, port))
        connection.send(request)
        response = connection.recv(65535)
        if len(response) == 9 and response.startswith(b"\xff\xff\xff\xffA"):
            connection.send(request + response[5:])
            response = connection.recv(65535)
    if not response.startswith(b"\xff\xff\xff\xffI"):
        raise ValueError("Unexpected Steam A2S_INFO response")
    # After protocol version come four strings, a uint16 app ID and the player count.
    offset = 6
    for _ in range(4):
        offset = response.index(0, offset) + 1
    if len(response) < offset + 9:
        raise ValueError("Truncated Steam A2S_INFO response")
    return response[offset + 2]


def telegram(message, token, chat):
    try:
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        payload = urlencode({"chat_id": chat, "text": message}).encode()
        with urlopen(url, data=payload, timeout=15) as response:
            if json.load(response).get("ok"):
                return
    except (OSError, ValueError):
        # HTTP errors may include the token in the request URL.
        pass
    raise ValueError("Telegram delivery failed; will retry")


def telegram_config():
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    chat = os.getenv("TELEGRAM_CHAT_ID")
    return (token, chat) if token and chat else None


def deliver_notifications():
    config = telegram_config()
    if config:
        for notice in sorted(STATE.parent.glob("*.telegram")):
            telegram(notice.read_text(), *config)
            notice.unlink()


def atomic_write(path, contents):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(contents)
    temporary.replace(path)


def check_for_update():
    installed = installed_manifest()
    if STATE.exists():
        update_id, payload = STATE.read_text().split("\n", 1)
        if not re.fullmatch(r"[0-9a-f]{32}", update_id):
            raise ValueError("Invalid pending update ID")
        pending = json.loads(payload)
        backup = BACKUPS / f"pre-update-{update_id}.tar.gz"
        if installed == pending["previous"]:
            if time.time() - pending["requested"] >= RETRY_SECONDS:
                player_count()
                print("The previous build is still serving after 30 minutes. Will retry on the next check.")
                STATE.unlink()
            return

        if not backup.is_file():
            raise ValueError("The installed manifest changed without the expected world backup")
        confirmed_build = pending["build"]
        if installed != pending["target"]:
            confirmed_build, latest = public_build()
            if installed != latest:
                return

        player_count()
        message = f"Soulmask is back online on Steam build {confirmed_build}. World backup: {backup.name}"
        if telegram_config():
            atomic_write(STATE.with_name(f"{update_id}.telegram"), message)
        print(message)
        STATE.unlink()
        return

    build, latest = public_build()
    if installed == latest:
        return

    players = player_count()
    # Soulmask displays the quit countdown to all connected players.
    delay = 300 if players else 30
    port = int(os.getenv("ECHO_PORT", "18888"))
    with socket.create_connection((HOST, port), timeout=5) as console:
        pending = {"requested": time.time(), "previous": installed, "target": latest, "build": build}
        atomic_write(STATE, f"{uuid4().hex}\n{json.dumps(pending)}\n")
        console.sendall(f"quit {delay}\r\n".encode("ascii"))
    print(f"Steam build {build} available. Requested shutdown in {delay}s ({players} players online).")


def main():
    if os.getenv("UPDATE_ON_START", "true") != "true":
        print("Update monitor is idle because UPDATE_ON_START is disabled.")
        while True:
            time.sleep(POLL_SECONDS)
    if not telegram_config():
        print("Telegram delivery is disabled until TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID are set.")
    print("Checking the Soulmask public Linux depot every 15 minutes.")
    while True:
        deadline = time.monotonic() + POLL_SECONDS
        try:
            check_for_update()
        except (OSError, ValueError, TypeError, KeyError, IndexError, zlib.error) as error:
            print(f"Update check incomplete: {error}")
        try:
            deliver_notifications()
        except (OSError, ValueError) as error:
            print(error)
        time.sleep(max(0, deadline - time.monotonic()))


if __name__ == "__main__":
    main()
