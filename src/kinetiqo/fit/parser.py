"""Pure-Python Garmin FIT binary file parser."""

from __future__ import annotations

import struct
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

# Seconds between Unix epoch (1970-01-01T00:00:00Z) and FIT epoch (1989-12-31T00:00:00Z)
FIT_EPOCH_OFFSET: int = 631065600

SEMICIRCLES_TO_DEGREES: float = 180.0 / 2147483648.0

_CRC_TABLE: tuple[int, ...] = (
    0x0000, 0xCC01, 0xD801, 0x1400,
    0xF001, 0x3C00, 0x2800, 0xE401,
    0xA001, 0x6C00, 0x7800, 0xB401,
    0x5000, 0x9C01, 0x8801, 0x4400,
)

# base_type & 0x1F -> (struct_code, unit_size, invalid_sentinel)
_BASE_TYPES: dict[int, tuple[str, int, Any]] = {
    0x00: ("B", 1, 0xFF),          # enum
    0x01: ("b", 1, 0x7F),          # sint8
    0x02: ("B", 1, 0xFF),          # uint8
    0x03: ("h", 2, 0x7FFF),        # sint16
    0x04: ("H", 2, 0xFFFF),        # uint16
    0x05: ("i", 4, 0x7FFFFFFF),    # sint32
    0x06: ("I", 4, 0xFFFFFFFF),    # uint32
    0x07: ("s", 1, None),          # string
    0x08: ("f", 4, None),          # float32
    0x09: ("d", 8, None),          # float64
    0x0A: ("B", 1, 0x00),          # uint8z
    0x0B: ("H", 2, 0x0000),        # uint16z
    0x0C: ("I", 4, 0x00000000),    # uint32z
    0x0D: ("B", 1, 0xFF),          # byte
    0x0E: ("q", 8, 0x7FFFFFFFFFFFFFFF),
    0x0F: ("Q", 8, 0xFFFFFFFFFFFFFFFF),
    0x10: ("Q", 8, 0x0000000000000000),
}

# Global FIT message numbers
MESG_FILE_ID = 0
MESG_SPORT = 12
MESG_SESSION = 18
MESG_LAP = 19
MESG_RECORD = 20
MESG_EVENT = 21
MESG_ACTIVITY = 34


class FitParseError(ValueError):
    """Raised when a FIT byte stream is malformed or fails integrity checks."""


def fit_crc16(data: bytes, initial: int = 0) -> int:
    """Compute FIT CRC-16 over *data* starting from *initial*."""
    crc = initial & 0xFFFF
    for byte in data:
        tmp = _CRC_TABLE[crc & 0x0F]
        crc = (crc >> 4) & 0x0FFF
        crc = crc ^ tmp ^ _CRC_TABLE[byte & 0x0F]

        tmp = _CRC_TABLE[crc & 0x0F]
        crc = (crc >> 4) & 0x0FFF
        crc = crc ^ tmp ^ _CRC_TABLE[(byte >> 4) & 0x0F]
    return crc & 0xFFFF


def fit_ts_to_datetime(fit_ts: int) -> datetime:
    """Convert FIT timestamp integer (seconds since 1989-12-31T00:00:00Z) to UTC datetime."""
    return datetime.fromtimestamp(int(fit_ts) + FIT_EPOCH_OFFSET, tz=timezone.utc)


def datetime_to_fit_ts(dt: datetime) -> int:
    """Convert aware/naive UTC datetime to FIT timestamp integer."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return max(0, int(round(dt.timestamp())) - FIT_EPOCH_OFFSET)


@dataclass
class FitRecord:
    """Single decoded FIT record sample."""

    timestamp: datetime
    lat: float | None = None
    lng: float | None = None
    altitude: float | None = None
    heartrate: int | None = None
    cadence: int | None = None
    speed: float | None = None
    distance: float | None = None
    watts: float | None = None
    temp: float | None = None
    grade_smooth: float | None = None


@dataclass
class FitEvent:
    """Decoded FIT timer/activity event message."""

    timestamp: datetime
    event: int | None = None
    event_type: int | None = None
    data: int | None = None


@dataclass
class FitActivity:
    """Structured decoded FIT file container."""

    file_type: int | None = None
    manufacturer: int | None = None
    product: int | None = None
    time_created: datetime | None = None
    sport: int | None = None
    sub_sport: int | None = None
    sport_name: str | None = None
    start_time: datetime | None = None
    total_elapsed_time: float | None = None
    total_timer_time: float | None = None
    total_distance: float | None = None
    total_ascent: float | None = None
    total_calories: float | None = None
    avg_speed: float | None = None
    max_speed: float | None = None
    avg_heartrate: int | None = None
    max_heartrate: int | None = None
    avg_cadence: float | None = None
    avg_watts: float | None = None
    max_watts: float | None = None
    normalized_power: float | None = None
    training_stress_score: float | None = None
    records: list[FitRecord] = field(default_factory=list)
    events: list[FitEvent] = field(default_factory=list)
    laps: list[dict[str, Any]] = field(default_factory=list)
    session_raw: dict[int, Any] = field(default_factory=dict)
    activity_raw: dict[int, Any] = field(default_factory=dict)


@dataclass
class _FieldDef:
    field_def_num: int
    size: int
    base_type: int


@dataclass
class _MesgDef:
    global_mesg_num: int
    endian: str  # "<" or ">"
    fields: list[_FieldDef]
    dev_fields: list[_FieldDef]


def _decode_raw_field(chunk: bytes, base_type: int, endian: str) -> Any:
    bt_num = base_type & 0x1F
    spec = _BASE_TYPES.get(bt_num)
    if spec is None:
        return None
    fmt_char, unit_size, invalid = spec
    if fmt_char == "s":
        raw_str = chunk.split(b"\x00", 1)[0]
        if not raw_str:
            return None
        return raw_str.decode("utf-8", errors="replace")

    if len(chunk) < unit_size:
        return None
    count = len(chunk) // unit_size
    if count <= 0:
        return None
    if count == 1:
        val = struct.unpack(f"{endian}{fmt_char}", chunk[:unit_size])[0]
        if invalid is not None and val == invalid:
            return None
        if bt_num in (0x08, 0x09) and val != val:
            return None
        return val

    vals = struct.unpack(f"{endian}{count}{fmt_char}", chunk[: count * unit_size])
    cleaned = [v for v in vals if not (invalid is not None and v == invalid)]
    return cleaned[0] if len(cleaned) == 1 else (cleaned or None)


def _scaled(val: Any, scale: float, offset: float = 0.0) -> float | None:
    if val is None or isinstance(val, list):
        return None
    return (float(val) / scale) - offset


def parse_fit(data: bytes, *, verify_crc: bool = True) -> FitActivity:
    """Parse raw FIT bytes into a :class:`FitActivity`."""
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise FitParseError("FIT payload must be bytes.")
    raw = bytes(data)
    if len(raw) < 14:
        raise FitParseError(f"FIT payload too short ({len(raw)} bytes).")

    header_size = raw[0]
    if header_size not in (12, 14) or len(raw) < header_size + 2:
        raise FitParseError(f"Invalid FIT header size {header_size}.")
    if raw[8:12] != b".FIT":
        raise FitParseError("Missing .FIT header signature.")

    data_size = struct.unpack_from("<I", raw, 4)[0]
    expected_total = header_size + data_size + 2
    if len(raw) != expected_total:
        raise FitParseError(
            f"FIT length mismatch: got {len(raw)} bytes, expected {expected_total}."
        )

    if verify_crc:
        if header_size >= 14:
            hdr_crc = struct.unpack_from("<H", raw, 12)[0]
            if hdr_crc != 0 and fit_crc16(raw[:12]) != hdr_crc:
                raise FitParseError("FIT header CRC-16 verification failed.")
        file_crc = struct.unpack_from("<H", raw, header_size + data_size)[0]
        if fit_crc16(raw[: header_size + data_size]) != file_crc:
            raise FitParseError("FIT file CRC-16 verification failed.")

    result = FitActivity()
    local_defs: dict[int, _MesgDef] = {}
    pos = header_size
    end = header_size + data_size
    last_timestamp: int | None = None

    while pos < end:
        rec_header = raw[pos]
        pos += 1

        if rec_header & 0x80:
            # Compressed timestamp header
            local_num = (rec_header >> 5) & 0x03
            time_offset = rec_header & 0x1F
            mesg_def = local_defs.get(local_num)
            if mesg_def is None:
                raise FitParseError(f"Compressed message uses undefined local type {local_num}.")
            if last_timestamp is None:
                raise FitParseError("Compressed timestamp encountered before reference timestamp.")
            last_timestamp += (time_offset - (last_timestamp & 0x1F)) & 0x1F
            explicit_ts = last_timestamp
        elif rec_header & 0x40:
            # Definition message
            has_dev_data = bool(rec_header & 0x20)
            local_num = rec_header & 0x0F
            if pos + 5 > end:
                raise FitParseError("Truncated FIT definition message header.")
            _reserved = raw[pos]
            arch = raw[pos + 1]
            endian = ">" if arch == 1 else "<"
            global_mesg_num = struct.unpack_from(f"{endian}H", raw, pos + 2)[0]
            num_fields = raw[pos + 4]
            pos += 5
            if pos + (num_fields * 3) > end:
                raise FitParseError("Truncated FIT field definitions.")
            fields: list[_FieldDef] = []
            for _ in range(num_fields):
                f_num, f_size, f_type = raw[pos], raw[pos + 1], raw[pos + 2]
                pos += 3
                fields.append(_FieldDef(f_num, f_size, f_type))

            dev_fields: list[_FieldDef] = []
            if has_dev_data:
                if pos >= end:
                    raise FitParseError("Truncated developer field count.")
                num_dev = raw[pos]
                pos += 1
                if pos + (num_dev * 3) > end:
                    raise FitParseError("Truncated developer field definitions.")
                for _ in range(num_dev):
                    d_num, d_size, d_idx = raw[pos], raw[pos + 1], raw[pos + 2]
                    pos += 3
                    dev_fields.append(_FieldDef(d_num, d_size, d_idx))

            local_defs[local_num] = _MesgDef(
                global_mesg_num=global_mesg_num,
                endian=endian,
                fields=fields,
                dev_fields=dev_fields,
            )
            continue
        else:
            local_num = rec_header & 0x0F
            mesg_def = local_defs.get(local_num)
            if mesg_def is None:
                raise FitParseError(f"Data message uses undefined local type {local_num}.")
            explicit_ts = None

        values: dict[int, Any] = {}
        for fdef in mesg_def.fields:
            if pos + fdef.size > end:
                raise FitParseError("Truncated FIT data message.")
            chunk = raw[pos : pos + fdef.size]
            pos += fdef.size
            decoded = _decode_raw_field(chunk, fdef.base_type, mesg_def.endian)
            if decoded is not None:
                values[fdef.field_def_num] = decoded

        for ddef in mesg_def.dev_fields:
            if pos + ddef.size > end:
                raise FitParseError("Truncated FIT developer data.")
            pos += ddef.size

        if 253 in values and isinstance(values[253], int):
            last_timestamp = values[253]
        ts_int = values.get(253) if isinstance(values.get(253), int) else explicit_ts
        ts_dt = fit_ts_to_datetime(ts_int) if ts_int is not None else None

        gnum = mesg_def.global_mesg_num
        if gnum == MESG_FILE_ID:
            result.file_type = values.get(0)
            result.manufacturer = values.get(1)
            result.product = values.get(2)
            if isinstance(values.get(4), int):
                result.time_created = fit_ts_to_datetime(values[4])
        elif gnum == MESG_SPORT:
            result.sport = values.get(0) if values.get(0) is not None else result.sport
            result.sub_sport = values.get(1) if values.get(1) is not None else result.sub_sport
            if values.get(3):
                result.sport_name = str(values[3])
        elif gnum == MESG_EVENT and ts_dt is not None:
            result.events.append(
                FitEvent(
                    timestamp=ts_dt,
                    event=values.get(0),
                    event_type=values.get(1),
                    data=values.get(3) if isinstance(values.get(3), int) else values.get(2),
                )
            )
        elif gnum == MESG_RECORD and ts_dt is not None:
            lat_raw = values.get(0)
            lng_raw = values.get(1)
            lat = float(lat_raw) * SEMICIRCLES_TO_DEGREES if isinstance(lat_raw, int) else None
            lng = float(lng_raw) * SEMICIRCLES_TO_DEGREES if isinstance(lng_raw, int) else None

            # Prefer enhanced_altitude (78) over legacy altitude (2)
            alt_raw = values.get(78) if 78 in values else values.get(2)
            altitude = _scaled(alt_raw, 5.0, 500.0)

            # Prefer enhanced_speed (73) over legacy speed (6)
            spd_raw = values.get(73) if 73 in values else values.get(6)
            speed = _scaled(spd_raw, 1000.0)

            cadence = values.get(4)
            frac_cad = values.get(53)
            if cadence is not None and isinstance(cadence, int) and isinstance(frac_cad, int):
                cadence = int(round(cadence + (frac_cad / 128.0)))

            result.records.append(
                FitRecord(
                    timestamp=ts_dt,
                    lat=lat,
                    lng=lng,
                    altitude=altitude,
                    heartrate=int(values[3]) if isinstance(values.get(3), int) else None,
                    cadence=int(cadence) if isinstance(cadence, int) else None,
                    speed=speed,
                    distance=_scaled(values.get(5), 100.0),
                    watts=float(values[7]) if isinstance(values.get(7), (int, float)) else None,
                    temp=float(values[13]) if isinstance(values.get(13), (int, float)) else None,
                    grade_smooth=_scaled(values.get(9), 100.0),
                )
            )
        elif gnum == MESG_LAP:
            lap_dict: dict[str, Any] = {
                "timestamp": ts_dt.isoformat() if ts_dt else None,
                "start_time": fit_ts_to_datetime(values[2]).isoformat() if isinstance(values.get(2), int) else None,
                "total_elapsed_time": _scaled(values.get(7), 1000.0),
                "total_timer_time": _scaled(values.get(8), 1000.0),
                "total_distance": _scaled(values.get(9), 100.0),
                "total_calories": values.get(11),
                "avg_heartrate": values.get(15),
                "max_heartrate": values.get(16),
                "avg_cadence": values.get(17),
                "avg_watts": values.get(19),
                "max_watts": values.get(20),
                "total_ascent": values.get(21),
            }
            result.laps.append(lap_dict)
        elif gnum == MESG_SESSION:
            result.session_raw = dict(values)
            if isinstance(values.get(2), int):
                result.start_time = fit_ts_to_datetime(values[2])
            if values.get(5) is not None:
                result.sport = int(values[5])
            if values.get(6) is not None:
                result.sub_sport = int(values[6])
            result.total_elapsed_time = _scaled(values.get(7), 1000.0)
            result.total_timer_time = _scaled(values.get(8), 1000.0)
            result.total_distance = _scaled(values.get(9), 100.0)
            if isinstance(values.get(11), (int, float)):
                result.total_calories = float(values[11])
            spd = values.get(124) if 124 in values else values.get(14)
            mspd = values.get(125) if 125 in values else values.get(15)
            result.avg_speed = _scaled(spd, 1000.0)
            result.max_speed = _scaled(mspd, 1000.0)
            result.avg_heartrate = int(values[16]) if isinstance(values.get(16), int) else None
            result.max_heartrate = int(values[17]) if isinstance(values.get(17), int) else None
            if isinstance(values.get(18), (int, float)):
                result.avg_cadence = float(values[18])
            if isinstance(values.get(20), (int, float)):
                result.avg_watts = float(values[20])
            if isinstance(values.get(21), (int, float)):
                result.max_watts = float(values[21])
            if isinstance(values.get(22), (int, float)):
                result.total_ascent = float(values[22])
            if isinstance(values.get(34), (int, float)):
                result.normalized_power = float(values[34])
            if isinstance(values.get(35), (int, float)):
                result.training_stress_score = _scaled(values.get(35), 10.0)
        elif gnum == MESG_ACTIVITY:
            result.activity_raw = dict(values)
            if result.total_timer_time is None and 0 in values:
                result.total_timer_time = _scaled(values.get(0), 1000.0)

    if result.start_time is None:
        if result.records:
            result.start_time = result.records[0].timestamp
        elif result.time_created:
            result.start_time = result.time_created

    return result
