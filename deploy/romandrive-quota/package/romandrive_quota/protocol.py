"""Portable, strict framing for the fixed-scope quota broker protocol."""

from __future__ import annotations

import json

MAX_REQUEST_BYTES = 512
MAX_CONFIGURED_BYTES = 1_000_000_000_000


class ProtocolError(ValueError):
    """Malformed or unauthorized protocol operation."""


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ProtocolError("duplicate request fields are not allowed")
        result[key] = value
    return result


def parse_request(raw: bytes) -> dict[str, object]:
    if not isinstance(raw, bytes) or len(raw) > MAX_REQUEST_BYTES or not raw.endswith(b"\n"):
        raise ProtocolError("request framing is invalid")
    try:
        request = json.loads(raw[:-1].decode("ascii"), object_pairs_hook=_unique_object)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ProtocolError("request is not valid ASCII JSON") from exc
    if not isinstance(request, dict) or not isinstance(request.get("op"), str):
        raise ProtocolError("request schema is invalid")
    if request["op"] == "status" and set(request) == {"op"}:
        return request
    if request["op"] == "set_quota" and set(request) == {"op", "configured_bytes"}:
        value = request["configured_bytes"]
        if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= MAX_CONFIGURED_BYTES:
            raise ProtocolError("quota request byte count is invalid")
        return request
    if request["op"] == "reserve_write" and set(request) == {"op", "reserved_bytes"}:
        value = request["reserved_bytes"]
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_CONFIGURED_BYTES:
            raise ProtocolError("write reservation byte count is invalid")
        return request
    if request["op"] == "reserve_all_write" and set(request) == {"op"}:
        return request
    if request["op"] == "release_write" and set(request) == {"op", "lease_id"}:
        lease_id = request["lease_id"]
        if not isinstance(lease_id, str) or len(lease_id) != 32 or any(char not in "0123456789abcdef" for char in lease_id):
            raise ProtocolError("write reservation lease is invalid")
        return request
    if request["op"] == "renew_write" and set(request) == {"op", "lease_id"}:
        lease_id = request["lease_id"]
        if not isinstance(lease_id, str) or len(lease_id) != 32 or any(char not in "0123456789abcdef" for char in lease_id):
            raise ProtocolError("write reservation lease is invalid")
        return request
    raise ProtocolError("operation or fields are not allowed")
