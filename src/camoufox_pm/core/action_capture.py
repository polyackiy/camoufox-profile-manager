"""Bounded, authenticated input for the disabled interactive-capture feasibility gate.

No HTTP endpoint or normal profile launch uses this module. A native host signs
messages with a per-launch key that never enters extension/page storage. The
caller must additionally verify native-host ancestry and current browser identity.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import struct
import time
from collections.abc import Callable
from typing import BinaryIO, Protocol

MAX_MESSAGE_BYTES = 4096
MAX_SCROLL_MOVEMENT = 2000


class CaptureRejected(ValueError):
    """Fixed diagnostic: never include event content or launch credentials."""

    def __init__(self) -> None:
        super().__init__("Capture channel is no longer valid")


def _pairs(items):
    result = {}
    for key, value in items:
        if key in result:
            raise CaptureRejected()
        result[key] = value
    return result


def _finite(value):
    if isinstance(value, float) and not math.isfinite(value):
        raise CaptureRejected()
    if isinstance(value, dict):
        for item in value.values():
            _finite(item)
    if isinstance(value, list):
        for item in value:
            _finite(item)


def decode_message(payload: bytes) -> dict:
    try:
        if not 0 < len(payload) <= MAX_MESSAGE_BYTES:
            raise CaptureRejected()
        value = json.loads(payload, object_pairs_hook=_pairs)
        if not isinstance(value, dict):
            raise CaptureRejected()
        _finite(value)
        return value
    except (ValueError, UnicodeError, RecursionError):
        raise CaptureRejected() from None


def encode_message(value: dict) -> bytes:
    try:
        payload = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
        if not 0 < len(payload) <= MAX_MESSAGE_BYTES:
            raise CaptureRejected()
        return payload
    except (TypeError, ValueError, RecursionError):
        raise CaptureRejected() from None


class _ByteReader(Protocol):
    def read(self, size: int, /) -> bytes: ...


def _read(stream: _ByteReader, length: int) -> bytes:
    result = bytearray()
    while len(result) < length:
        chunk = stream.read(length - len(result))
        if not chunk:
            raise CaptureRejected()
        result.extend(chunk)
    return bytes(result)


def read_message(stream: _ByteReader) -> dict:
    length = struct.unpack("=I", _read(stream, 4))[0]
    if not 0 < length <= MAX_MESSAGE_BYTES:
        raise CaptureRejected()
    return decode_message(_read(stream, length))


def write_message(stream: BinaryIO, value: dict) -> None:
    payload = encode_message(value)
    stream.write(struct.pack("=I", len(payload)) + payload)
    stream.flush()


def message_proof(key: bytes, challenge: str, value: dict) -> str:
    return hmac.new(key, challenge.encode() + encode_message(value), hashlib.sha256).hexdigest()


def validate_arm_ack(value: dict, generation: str, tab: int) -> None:
    if (
        value != {"kind": "armed", "generation": generation, "tab": tab}
        or type(value.get("tab")) is not int
    ):
        raise CaptureRejected()


def _validate_scroll(value: dict) -> None:
    mode = value["delta_mode"]
    if type(mode) is not int or mode not in (0, 1):
        raise CaptureRejected()
    limit = 2000 if mode == 0 else 60
    for name in ("delta_x", "delta_y"):
        delta = value[name]
        if type(delta) not in (int, float) or not -limit <= delta <= limit:
            raise CaptureRejected()
    if not value["delta_x"] and not value["delta_y"]:
        raise CaptureRejected()

    size = value["scroll_size"]
    if (
        type(size) is not list
        or len(size) != 4
        or any(type(entry) is not int or not 0 < entry <= 1_000_000 for entry in size)
    ):
        raise CaptureRejected()
    width, height, scroll_width, scroll_height = size
    limits = (scroll_width - width, scroll_height - height)
    rect = value["scroll_rect"]
    if (
        type(rect) is not list
        or len(rect) != 4
        or any(type(entry) is not int or abs(entry) > 1_000_000 for entry in rect)
        or min(rect[2:]) <= 0
    ):
        raise CaptureRejected()
    positions = (value["scroll_before"], value["scroll_after"])
    for position in positions:
        if (
            type(position) is not list
            or len(position) != 2
            or any(
                type(offset) not in (int, float) or not 0 <= offset <= maximum
                for offset, maximum in zip(position, limits, strict=True)
            )
        ):
            raise CaptureRejected()
    before, after = positions
    if before == after:
        raise CaptureRejected()
    for start, end, delta in zip(before, after, (value["delta_x"], value["delta_y"]), strict=True):
        movement = end - start
        if abs(movement) > MAX_SCROLL_MOVEMENT or (movement != 0 and movement * delta <= 0):
            raise CaptureRejected()


class CaptureGate:
    """One generation, one top-level tab/origin/viewport, no retries or resumption."""

    def __init__(
        self,
        key: bytes,
        generation: str,
        challenge: str,
        *,
        tab: int,
        origin: str,
        width: int,
        height: int,
        expires_at: float,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._key = key
        self._generation = generation
        self._challenge = challenge
        self._binding = {"tab": tab, "origin": origin, "width": width, "height": height}
        self._expires_at = expires_at
        self._clock = clock
        self._sequence = 0
        self._stopped = False

    def stop(self) -> None:
        self._stopped = True
        self._key = b""

    def accept(self, value: dict, proof: str) -> dict:
        try:
            if self._stopped or self._clock() >= self._expires_at:
                raise CaptureRejected()
            if not isinstance(proof, str) or not hmac.compare_digest(
                message_proof(self._key, self._challenge, value), proof
            ):
                raise CaptureRejected()
            common = {
                "generation",
                "sequence",
                "kind",
                "tab",
                "origin",
                "width",
                "height",
                "x",
                "y",
            }
            kind = value.get("kind")
            if kind == "scroll":
                common |= {
                    "delta_x",
                    "delta_y",
                    "delta_mode",
                    "scroll_before",
                    "scroll_after",
                    "scroll_size",
                    "scroll_rect",
                }
                _validate_scroll(value)
            elif kind != "click":
                raise CaptureRejected()
            if set(value) != common:
                raise CaptureRejected()
            if value["generation"] != self._generation or value["sequence"] != self._sequence + 1:
                raise CaptureRejected()
            for name, expected in self._binding.items():
                if type(value[name]) is not type(expected) or value[name] != expected:
                    raise CaptureRejected()
            for name, bound in (("x", value["width"]), ("y", value["height"])):
                if type(value[name]) is not int or not 0 <= value[name] < bound:
                    raise CaptureRejected()
            if type(value["sequence"]) is not int:
                raise CaptureRejected()
            self._sequence += 1
            return value.copy()
        except (ValueError, TypeError, KeyError):
            self.stop()
            raise CaptureRejected() from None
