"""systemd socket-activated AF_UNIX protocol server."""

from __future__ import annotations

import json
import os
import socket
import struct
from typing import Any

from .host import APP_UID, BrokerError, QuotaService, parse_request

def _peer_uid(connection: socket.socket) -> int:
    raw = connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    _, uid, _ = struct.unpack("3i", raw)
    return uid


def handle_connection(connection: socket.socket, service: QuotaService) -> None:
    try:
        peer_uid = _peer_uid(connection)
        connection.settimeout(2.0)
        raw = bytearray()
        while len(raw) <= 512:
            chunk = connection.recv(513 - len(raw))
            if not chunk:
                break
            raw.extend(chunk)
            if b"\n" in chunk:
                break
        request = parse_request(bytes(raw))
        if peer_uid != APP_UID and not (peer_uid == 0 and request["op"] == "status"):
            raise BrokerError("peer is not authorized for this RomanDrive quota operation")
        if request["op"] == "status":
            result = service.status()
        elif request["op"] == "set_quota":
            result = service.set_configured_quota(request["configured_bytes"])
        elif request["op"] == "reserve_write":
            result = service.reserve_write(request["reserved_bytes"])
        elif request["op"] == "reserve_all_write":
            # Compatibility with rollback to clients that expect a full lease.
            result = service.reserve_all_write()
        elif request["op"] == "grow_write":
            result = service.grow_write(request["lease_id"], request["additional_bytes"])
        elif request["op"] == "consume_write":
            result = service.consume_write(request["lease_id"], request["consumed_bytes"])
        elif request["op"] == "renew_write":
            result = service.renew_write(request["lease_id"])
        else:
            result = service.release_write(request["lease_id"])
        response: dict[str, Any] = {"ok": True, "status": result}
    except (BrokerError, OSError, ValueError) as exc:
        response = {"ok": False, "error": str(exc)[:120]}
    except Exception:
        response = {"ok": False, "error": "broker operation failed"}
    try:
        connection.sendall((json.dumps(response, separators=(",", ":")) + "\n").encode("ascii"))
    except OSError:
        pass
    finally:
        connection.close()


def systemd_listener() -> socket.socket:
    if os.environ.get("LISTEN_PID") != str(os.getpid()) or os.environ.get("LISTEN_FDS") != "1":
        raise BrokerError("broker requires one systemd socket activation descriptor")
    listener = socket.socket(fileno=3)
    if listener.family != socket.AF_UNIX or listener.type & socket.SOCK_STREAM == 0:
        raise BrokerError("systemd socket descriptor is not the approved AF_UNIX stream")
    return listener


def serve() -> None:
    listener = systemd_listener()
    service = QuotaService()
    while True:
        connection, _ = listener.accept()
        # The protocol is local and admin-only. Sequential handling bounds
        # worker count and QuotaService serializes filesystem decisions.
        handle_connection(connection, service)
