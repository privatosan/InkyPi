"""Read a Tuya BLE v4 sensor (GATT service 0000fd50, characteristics …07d0).

Frame layout follows Tuya's public BLE SDK: login key MD5(local_key[:6]),
session key MD5(local_key[:6] + pair-rand), AES-128-CBC with zero padding,
and datapoint reports 0x8006 / 0x8007.
"""

from __future__ import annotations

import asyncio
import hashlib
import secrets
import struct
import sys
import time
from typing import Any

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

MTU = 20

CMD_DEVICE_INFO = 0x0000
CMD_PAIR = 0x0001
CMD_STATUS = 0x0003
CMD_DP = 0x8001
CMD_DP_TIME = 0x8003
CMD_DP_V4 = 0x8006
CMD_DP_TIME_V4 = 0x8007
CMD_UNIX_TIME = 0x8011
CMD_LOCAL_TIME = 0x8012

RESPONSE_TIMEOUT = 20.0
REPORT_TIMEOUT = 20.0


class TuyaV4Error(Exception):
    pass


def pack_varint(value: int) -> bytes:
    out = bytearray()
    while True:
        piece = value & 0x7F
        value >>= 7
        if value:
            out.append(piece | 0x80)
        else:
            out.append(piece)
            return bytes(out)


def unpack_varint(data: bytes, pos: int) -> tuple[int, int]:
    result = 0
    for offset in range(5):
        index = pos + offset
        if index >= len(data):
            raise TuyaV4Error("truncated varint")
        piece = data[index]
        result |= (piece & 0x7F) << (offset * 7)
        if not piece & 0x80:
            return result, index + 1
    raise TuyaV4Error("varint too long")


def crc16(data: bytes) -> int:
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc


def aes_cbc(key: bytes, iv: bytes, data: bytes, *, encrypt: bool) -> bytes:
    cipher = Cipher(algorithms.AES(key), modes.CBC(iv))
    transform = cipher.encryptor() if encrypt else cipher.decryptor()
    return transform.update(data) + transform.finalize()


def parse_klv(data: bytes, *, two_byte_len: bool) -> dict[int, Any]:
    points: dict[int, Any] = {}
    pos = 0
    while True:
        header = 4 if two_byte_len else 3
        if pos + header > len(data):
            break
        dp_id = data[pos]
        data_type = data[pos + 1]
        if data_type > 5:
            break
        if two_byte_len:
            length = (data[pos + 2] << 8) | data[pos + 3]
            pos += 4
        else:
            length = data[pos + 2]
            pos += 3
        raw = data[pos : pos + length]
        if len(raw) < length:
            break
        pos += length
        if data_type == 2:
            points[dp_id] = int.from_bytes(raw, "big", signed=True)
        elif data_type == 1:
            points[dp_id] = int.from_bytes(raw, "big") != 0
        elif data_type == 4:
            points[dp_id] = int.from_bytes(raw, "big")
        elif data_type == 3:
            points[dp_id] = raw.decode("utf-8", "replace")
        else:
            points[dp_id] = raw.hex()
    return points


def parse_report(code: int, data: bytes) -> dict[int, Any]:
    if code in (CMD_DP, CMD_DP_TIME):
        payload = data
        if code == CMD_DP_TIME and data:
            payload = _skip_timestamp(data)
        return parse_klv(payload, two_byte_len=False)
    if code == CMD_DP_TIME_V4 and len(data) >= 12:
        data = data[5:]
    found = parse_klv(data[7:], two_byte_len=True) if len(data) >= 7 else {}
    if found:
        return found
    best: dict[int, Any] = {}
    for two_byte_len in (True, False):
        for start in range(0, min(9, max(0, len(data) - 2))):
            candidate = parse_klv(data[start:], two_byte_len=two_byte_len)
            if len(candidate) > len(best):
                best = candidate
    return best


def _skip_timestamp(data: bytes) -> bytes:
    kind = data[0]
    if kind == 0 and len(data) >= 14:
        return data[14:]
    if kind == 1 and len(data) >= 5:
        return data[5:]
    return data


def v4_characteristics(client: Any) -> tuple[str, str] | None:
    notify = write = None
    for service in client.services:
        if "fd50" not in service.uuid.lower():
            continue
        for characteristic in service.characteristics:
            uuid = characteristic.uuid.lower()
            props = {item.lower() for item in characteristic.properties}
            if uuid.startswith("00000002-") and props & {"notify", "indicate"}:
                notify = characteristic.uuid
            if uuid.startswith("00000001-") and props & {"write", "write-without-response"}:
                write = characteristic.uuid
    if notify and write:
        return notify, write
    return None


class V4Session:
    def __init__(self, device_id: str, local_key: str, uuid: str) -> None:
        self.device_id = device_id
        self.uuid = uuid
        self.login_key_text = local_key[:6].encode()
        self.login_key = hashlib.md5(self.login_key_text).digest()
        self.session_key: bytes | None = None
        self.protocol_version = 4
        self.seq = 1
        self.points: dict[int, Any] = {}
        self._client: Any = None
        self._notify = ""
        self._write = ""
        self._loop: asyncio.AbstractEventLoop | None = None
        self._responses: dict[int, asyncio.Event] = {}
        self._frag_len = 0
        self._frags: dict[int, bytes] = {}
        self._frag_active = False
        self._failure: TuyaV4Error | None = None

    async def read(self, client: Any, notify: str, write: str) -> dict[int, Any]:
        self._client = client
        self._notify = notify
        self._write = write
        self._loop = asyncio.get_running_loop()
        await client.start_notify(notify, self._on_notify)
        await self._request(CMD_DEVICE_INFO, struct.pack(">H", 20))
        if self.session_key is None:
            raise TuyaV4Error("device info did not yield a session key; check the local key")
        payload = bytearray(self.uuid.encode())
        payload += self.login_key_text
        payload += self.device_id.encode()
        if len(payload) < 44:
            payload += b"\x00" * (44 - len(payload))
        await self._request(CMD_PAIR, bytes(payload))
        await self._request(CMD_STATUS, b"", wait=False)
        await self._wait_for_points()
        return self.points

    def _build(self, code: int, data: bytes, response_to: int) -> tuple[list[bytes], int]:
        if code == CMD_DEVICE_INFO:
            key, flag = self.login_key, 0x04
        else:
            if self.session_key is None:
                raise TuyaV4Error("session key is not ready")
            key, flag = self.session_key, 0x05
        sequence = self.seq
        self.seq += 1
        raw = bytearray(struct.pack(">IIHH", sequence, response_to, code, len(data)))
        raw += data
        raw += struct.pack(">H", crc16(bytes(raw)))
        if len(raw) % 16:
            raw += b"\x00" * (16 - len(raw) % 16)
        iv = secrets.token_bytes(16)
        payload = bytes([flag]) + iv + aes_cbc(key, iv, bytes(raw), encrypt=True)
        packets: list[bytes] = []
        number = 0
        pos = 0
        while pos < len(payload):
            packet = bytearray(pack_varint(number))
            if number == 0:
                packet += pack_varint(len(payload))
                packet += bytes([(self.protocol_version << 4) | (sequence & 0x0F)])
            chunk = payload[pos : pos + MTU - len(packet)]
            packet += chunk
            packets.append(bytes(packet))
            pos += len(chunk)
            number += 1
        return packets, sequence

    async def _request(self, code: int, data: bytes, *, wait: bool = True) -> None:
        packets, sequence = self._build(code, data, 0)
        event = asyncio.Event()
        if wait:
            self._responses[sequence] = event
        for packet in packets:
            await self._client.write_gatt_char(self._write, packet, response=False)
        if not wait:
            return
        try:
            await asyncio.wait_for(event.wait(), RESPONSE_TIMEOUT)
        except TimeoutError as exc:
            self._responses.pop(sequence, None)
            raise TuyaV4Error(
                f"no reply to command {code:#06x}. Check device id, uuid, and local key, "
                "and make sure the phone app is not connected to the sensor."
            ) from exc
        if self._failure is not None:
            failure = self._failure
            self._failure = None
            raise failure

    def _reading_ready(self) -> bool:
        keys = set(self.points)
        has_temp = bool(keys & {1, 8, 101})
        has_humidity = bool(keys & {2, 102})
        return has_temp and has_humidity

    async def _wait_for_points(self) -> None:
        deadline = time.monotonic() + REPORT_TIMEOUT
        partial_since = None
        while time.monotonic() < deadline:
            if self._reading_ready():
                return
            if self.points:
                if partial_since is None:
                    partial_since = time.monotonic()
                elif time.monotonic() - partial_since >= 0.4:
                    return
            await asyncio.sleep(0.05)
        if self.points:
            return
        raise TuyaV4Error("the sensor answered but sent no temperature datapoints")

    def _on_notify(self, _characteristic: Any, data: bytearray) -> None:
        try:
            number, pos = unpack_varint(data, 0)
        except TuyaV4Error:
            self._clear_fragments()
            return
        if number == 0:
            try:
                self._frag_len, pos = unpack_varint(data, pos)
            except TuyaV4Error:
                self._clear_fragments()
                return
            pos += 1
            self._frags = {0: bytes(data[pos:])}
            self._frag_active = True
        elif self._frag_active:
            self._frags[number] = bytes(data[pos:])
        else:
            return
        self._assemble()

    def _assemble(self) -> None:
        if not self._frag_active:
            return
        buffer = bytearray()
        index = 0
        while index in self._frags:
            buffer += self._frags[index]
            index += 1
        if len(buffer) < self._frag_len:
            return
        self._frag_active = False
        try:
            self._parse_frame(bytes(buffer[: self._frag_len]))
        except TuyaV4Error:
            self._clear_fragments()

    def _clear_fragments(self) -> None:
        self._frags = {}
        self._frag_len = 0
        self._frag_active = False

    def _parse_frame(self, frame: bytes) -> None:
        flag = frame[0]
        key = self.login_key if flag == 4 else self.session_key if flag == 5 else None
        if key is None or len(frame) < 17:
            raise TuyaV4Error(f"cannot decrypt security flag {flag}")
        raw = aes_cbc(key, frame[1:17], frame[17:], encrypt=False)
        sequence, response_to, code, length = struct.unpack(">IIHH", raw[:12])
        end = 12 + length
        if len(raw) < end + 2 or struct.unpack(">H", raw[end : end + 2])[0] != crc16(raw[:end]):
            raise TuyaV4Error(f"bad checksum on command {code:#06x}")
        data = raw[12:end]
        self._handle(code, sequence, response_to, data)

    def _handle(self, code: int, sequence: int, response_to: int, data: bytes) -> None:
        if code == CMD_DEVICE_INFO:
            if len(data) < 12:
                raise TuyaV4Error("device info reply is too short")
            self.protocol_version = data[2] or 4
            self.session_key = hashlib.md5(self.login_key_text + data[6:12]).digest()
        elif code == CMD_PAIR:
            if not data or data[0] not in (0, 2):
                result = data[0] if data else None
                self._failure = TuyaV4Error(
                    f"pairing rejected ({result}). Check device id, uuid, and local key."
                )
        elif code in (CMD_UNIX_TIME, CMD_LOCAL_TIME):
            self._reply_time(code, sequence)
        elif code in (CMD_DP, CMD_DP_TIME, CMD_DP_V4, CMD_DP_TIME_V4):
            self.points.update(parse_report(code, data))
            self._schedule_ack(code, sequence)
        if response_to:
            event = self._responses.pop(response_to, None)
            if event is not None:
                event.set()

    def _reply_time(self, code: int, sequence: int) -> None:
        offset = -int(time.timezone // 3600)
        if code == CMD_UNIX_TIME:
            payload = str(time.time_ns() // 1_000_000).encode() + struct.pack(">h", offset)
        else:
            now = time.localtime()
            payload = struct.pack(
                ">BBBBBBBh",
                now.tm_year % 100,
                now.tm_mon,
                now.tm_mday,
                now.tm_hour,
                now.tm_min,
                now.tm_sec,
                now.tm_wday,
                offset,
            )
        self._schedule_ack(code, sequence, payload)

    def _schedule_ack(self, code: int, sequence: int, payload: bytes = b"") -> None:
        if self._loop is None:
            return
        task = self._loop.create_task(self._ack(code, sequence, payload))
        task.add_done_callback(self._ack_done)

    @staticmethod
    def _ack_done(task: asyncio.Task[None]) -> None:
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            print(f"BLE ack failed: {error}", file=sys.stderr)

    async def _ack(self, code: int, sequence: int, payload: bytes) -> None:
        packets, _ = self._build(code, payload, sequence)
        for packet in packets:
            await self._client.write_gatt_char(self._write, packet, response=False)


async def read_v4(client: Any, device_id: str, local_key: str, uuid: str) -> dict[str, Any]:
    found = v4_characteristics(client)
    if found is None:
        raise TuyaV4Error("sensor has no fd50 write/notify characteristics")
    notify, write = found
    points = await V4Session(device_id, local_key, uuid).read(client, notify, write)
    return {str(identifier): value for identifier, value in points.items()}
