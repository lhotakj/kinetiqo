"""Pure-Python Garmin FIT binary file encoder.

Supports both full-telemetry activities (with 1 Hz stream records) and
summary-only activities without fabricating sensor streams.
"""

from __future__ import annotations

import struct
from datetime import datetime, timezone
from typing import Any, Sequence

from kinetiqo.fit.parser import (
    MESG_ACTIVITY,
    MESG_EVENT,
    MESG_FILE_ID,
    MESG_LAP,
    MESG_RECORD,
    MESG_SESSION,
    datetime_to_fit_ts,
    fit_crc16,
)

DEGREES_TO_SEMICIRCLES: float = 2147483648.0 / 180.0


def _parse_ts(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _write_definition(
    buf: bytearray,
    local_num: int,
    global_mesg: int,
    fields: Sequence[tuple[int, int, int]],
) -> None:
    buf.append(0x40 | (local_num & 0x0F))
    buf.append(0x00)  # reserved
    buf.append(0x00)  # little-endian
    buf.extend(struct.pack("<H", global_mesg))
    buf.append(len(fields))
    for fnum, fsize, btype in fields:
        buf.extend((fnum & 0xFF, fsize & 0xFF, btype & 0xFF))


def _clamp_int(val: Any, min_v: int, max_v: int) -> int:
    return max(min_v, min(max_v, int(round(float(val)))))


def _normalize_stream_samples(
    streams: Sequence[dict[str, Any]] | dict[str, Any] | None,
    start_dt: datetime,
) -> list[dict[str, Any]]:
    if not streams:
        return []
    if isinstance(streams, list):
        return [s for s in streams if isinstance(s, dict) and s.get("ts") is not None]

    # Strava-style dict of arrays
    time_arr = (streams.get("time") or {}).get("data") or []
    latlng_arr = (streams.get("latlng") or {}).get("data") or []
    alt_arr = (streams.get("altitude") or {}).get("data") or []
    hr_arr = (streams.get("heartrate") or {}).get("data") or []
    cad_arr = (streams.get("cadence") or {}).get("data") or []
    spd_arr = (streams.get("velocity_smooth") or streams.get("speed") or {}).get("data") or []
    dist_arr = (streams.get("distance") or {}).get("data") or []
    watts_arr = (streams.get("watts") or {}).get("data") or []
    temp_arr = (streams.get("temp") or {}).get("data") or []
    grade_arr = (streams.get("grade_smooth") or {}).get("data") or []
    moving_arr = (streams.get("moving") or {}).get("data") or []

    out: list[dict[str, Any]] = []
    from datetime import timedelta

    for idx, t in enumerate(time_arr):
        lat, lng = latlng_arr[idx] if idx < len(latlng_arr) else (None, None)
        out.append({
            "ts": start_dt + timedelta(seconds=int(t)),
            "lat": lat,
            "lng": lng,
            "altitude": alt_arr[idx] if idx < len(alt_arr) else None,
            "heartrate": hr_arr[idx] if idx < len(hr_arr) else None,
            "cadence": cad_arr[idx] if idx < len(cad_arr) else None,
            "speed": spd_arr[idx] if idx < len(spd_arr) else None,
            "distance": dist_arr[idx] if idx < len(dist_arr) else None,
            "watts": watts_arr[idx] if idx < len(watts_arr) else None,
            "temp": temp_arr[idx] if idx < len(temp_arr) else None,
            "grade_smooth": grade_arr[idx] if idx < len(grade_arr) else None,
            "moving": moving_arr[idx] if idx < len(moving_arr) else None,
        })
    return out


def encode_fit(
    activity: dict[str, Any],
    streams: Sequence[dict[str, Any]] | dict[str, Any] | None = None,
    *,
    garmin_sport: int = 2,
    garmin_sub_sport: int = 0,
    manufacturer: int = 255,  # development / Kinetiqo bridge
    product: int = 1,
) -> bytes:
    """Encode an activity (and optional streams) into a valid binary FIT file."""
    start_dt = _parse_ts(activity["start_date"])
    start_fit_ts = datetime_to_fit_ts(start_dt)

    samples = _normalize_stream_samples(streams, start_dt)

    elapsed_s = float(activity.get("elapsed_time") or activity.get("moving_time") or 0.0)
    moving_s = float(activity.get("moving_time") or elapsed_s or 0.0)
    if samples:
        last_sample_ts = datetime_to_fit_ts(_parse_ts(samples[-1]["ts"]))
        if elapsed_s <= 0:
            elapsed_s = float(max(1, last_sample_ts - start_fit_ts))
        if moving_s <= 0:
            moving_s = elapsed_s
    end_fit_ts = start_fit_ts + max(0, int(round(elapsed_s)))

    body = bytearray()

    # 1. file_id (local 0)
    file_id_fields = (
        (0, 1, 0x00),  # type (4 = activity)
        (1, 2, 0x84),  # manufacturer
        (2, 2, 0x84),  # product
        (3, 4, 0x8C),  # serial_number (uint32z)
        (4, 4, 0x86),  # time_created
    )
    _write_definition(body, 0, MESG_FILE_ID, file_id_fields)
    serial = max(1, int(activity.get("id") or 1) & 0xFFFFFFFF)
    body.append(0x00)
    body.extend(struct.pack("<BHHII", 4, manufacturer, product, serial, start_fit_ts))

    # 2. event (local 1) - timer start/stop
    event_fields = (
        (253, 4, 0x86),  # timestamp
        (0, 1, 0x00),    # event (0 = timer)
        (1, 1, 0x00),    # event_type (0 = start, 4 = stop_all)
    )
    _write_definition(body, 1, MESG_EVENT, event_fields)
    body.append(0x01)
    body.extend(struct.pack("<IBB", start_fit_ts, 0, 0))

    # 3. records (local 2) - only emitted when streams are actually present
    if samples:
        has_latlng = any(s.get("lat") is not None and s.get("lng") is not None for s in samples)
        has_alt = any(s.get("altitude") is not None for s in samples)
        has_hr = any(s.get("heartrate") is not None for s in samples)
        has_cad = any(s.get("cadence") is not None for s in samples)
        has_dist = any(s.get("distance") is not None for s in samples)
        has_spd = any(s.get("speed") is not None for s in samples)
        has_watts = any(s.get("watts") is not None for s in samples)
        has_temp = any(s.get("temp") is not None for s in samples)

        rec_fields: list[tuple[int, int, int]] = [(253, 4, 0x86)]
        if has_latlng:
            rec_fields.extend([(0, 4, 0x85), (1, 4, 0x85)])
        if has_alt:
            rec_fields.append((78, 4, 0x86))
        if has_hr:
            rec_fields.append((3, 1, 0x02))
        if has_cad:
            rec_fields.append((4, 1, 0x02))
        if has_dist:
            rec_fields.append((5, 4, 0x86))
        if has_spd:
            rec_fields.append((73, 4, 0x86))
        if has_watts:
            rec_fields.append((7, 2, 0x84))
        if has_temp:
            rec_fields.append((13, 1, 0x01))

        _write_definition(body, 2, MESG_RECORD, rec_fields)

        for sample in samples:
            s_ts = datetime_to_fit_ts(_parse_ts(sample["ts"]))
            body.append(0x02)
            body.extend(struct.pack("<I", s_ts))
            if has_latlng:
                lat = sample.get("lat")
                lng = sample.get("lng")
                if lat is not None and lng is not None:
                    lat_sc = _clamp_int(float(lat) * DEGREES_TO_SEMICIRCLES, -0x7FFFFFFE, 0x7FFFFFFE)
                    lng_sc = _clamp_int(float(lng) * DEGREES_TO_SEMICIRCLES, -0x7FFFFFFE, 0x7FFFFFFE)
                else:
                    lat_sc, lng_sc = 0x7FFFFFFF, 0x7FFFFFFF
                body.extend(struct.pack("<ii", lat_sc, lng_sc))
            if has_alt:
                alt = sample.get("altitude")
                alt_enc = _clamp_int((float(alt) + 500.0) * 5.0, 0, 0xFFFFFFFE) if alt is not None else 0xFFFFFFFF
                body.extend(struct.pack("<I", alt_enc))
            if has_hr:
                hr = sample.get("heartrate")
                hr_enc = _clamp_int(hr, 0, 254) if hr is not None else 0xFF
                body.extend(struct.pack("<B", hr_enc))
            if has_cad:
                cad = sample.get("cadence")
                cad_enc = _clamp_int(cad, 0, 254) if cad is not None else 0xFF
                body.extend(struct.pack("<B", cad_enc))
            if has_dist:
                dist = sample.get("distance")
                dist_enc = _clamp_int(float(dist) * 100.0, 0, 0xFFFFFFFE) if dist is not None else 0xFFFFFFFF
                body.extend(struct.pack("<I", dist_enc))
            if has_spd:
                spd = sample.get("speed")
                spd_enc = _clamp_int(float(spd) * 1000.0, 0, 0xFFFFFFFE) if spd is not None else 0xFFFFFFFF
                body.extend(struct.pack("<I", spd_enc))
            if has_watts:
                watts = sample.get("watts")
                watts_enc = _clamp_int(watts, 0, 0xFFFE) if watts is not None else 0xFFFF
                body.extend(struct.pack("<H", watts_enc))
            if has_temp:
                temp = sample.get("temp")
                temp_enc = _clamp_int(temp, -128, 126) if temp is not None else 0x7F
                body.extend(struct.pack("<b", temp_enc))

    # Stop event at end
    body.append(0x01)
    body.extend(struct.pack("<IBB", end_fit_ts, 0, 4))

    distance_cm = _clamp_int(float(activity.get("distance") or 0.0) * 100.0, 0, 0xFFFFFFFE)
    elapsed_ms = _clamp_int(elapsed_s * 1000.0, 0, 0xFFFFFFFE)
    timer_ms = _clamp_int(moving_s * 1000.0, 0, 0xFFFFFFFE)
    ascent_m = _clamp_int(activity.get("total_elevation_gain") or 0.0, 0, 0xFFFE)
    calories = (
        _clamp_int(activity["calories"], 0, 0xFFFE)
        if activity.get("calories") is not None
        else 0xFFFF
    )
    avg_spd = (
        _clamp_int(float(activity["average_speed"]) * 1000.0, 0, 0xFFFE)
        if activity.get("average_speed") is not None
        else 0xFFFF
    )
    max_spd = (
        _clamp_int(float(activity["max_speed"]) * 1000.0, 0, 0xFFFE)
        if activity.get("max_speed") is not None
        else 0xFFFF
    )
    avg_hr = (
        _clamp_int(activity["average_heartrate"], 0, 254)
        if activity.get("average_heartrate") is not None
        else 0xFF
    )
    max_hr = (
        _clamp_int(activity["max_heartrate"], 0, 254)
        if activity.get("max_heartrate") is not None
        else 0xFF
    )
    avg_cad = (
        _clamp_int(activity["average_cadence"], 0, 254)
        if activity.get("average_cadence") is not None
        else 0xFF
    )
    avg_watts = (
        _clamp_int(activity["average_watts"], 0, 0xFFFE)
        if activity.get("average_watts") is not None
        else 0xFFFF
    )
    max_watts = (
        _clamp_int(activity["max_watts"], 0, 0xFFFE)
        if activity.get("max_watts") is not None
        else 0xFFFF
    )
    np_watts = (
        _clamp_int(activity["weighted_average_watts"], 0, 0xFFFE)
        if activity.get("weighted_average_watts") is not None
        else 0xFFFF
    )

    # 4. lap (local 3)
    lap_fields = (
        (253, 4, 0x86),  # timestamp
        (2, 4, 0x86),    # start_time
        (7, 4, 0x86),    # total_elapsed_time
        (8, 4, 0x86),    # total_timer_time
        (9, 4, 0x86),    # total_distance
        (11, 2, 0x84),   # total_calories
        (15, 1, 0x02),   # avg_heart_rate
        (16, 1, 0x02),   # max_heart_rate
        (17, 1, 0x02),   # avg_cadence
        (19, 2, 0x84),   # avg_power
        (20, 2, 0x84),   # max_power
        (21, 2, 0x84),   # total_ascent
    )
    _write_definition(body, 3, MESG_LAP, lap_fields)
    body.append(0x03)
    body.extend(
        struct.pack(
            "<IIIIIHBBBHHH",
            end_fit_ts,
            start_fit_ts,
            elapsed_ms,
            timer_ms,
            distance_cm,
            calories,
            avg_hr,
            max_hr,
            avg_cad,
            avg_watts,
            max_watts,
            ascent_m,
        )
    )

    # 5. session (local 4)
    session_fields = (
        (253, 4, 0x86),  # timestamp
        (2, 4, 0x86),    # start_time
        (5, 1, 0x00),    # sport
        (6, 1, 0x00),    # sub_sport
        (7, 4, 0x86),    # total_elapsed_time
        (8, 4, 0x86),    # total_timer_time
        (9, 4, 0x86),    # total_distance
        (11, 2, 0x84),   # total_calories
        (14, 2, 0x84),   # avg_speed
        (15, 2, 0x84),   # max_speed
        (16, 1, 0x02),   # avg_heart_rate
        (17, 1, 0x02),   # max_heart_rate
        (18, 1, 0x02),   # avg_cadence
        (20, 2, 0x84),   # avg_power
        (21, 2, 0x84),   # max_power
        (22, 2, 0x84),   # total_ascent
        (34, 2, 0x84),   # normalized_power
        (25, 2, 0x84),   # first_lap_index
        (26, 2, 0x84),   # num_laps
    )
    _write_definition(body, 4, MESG_SESSION, session_fields)
    body.append(0x04)
    body.extend(
        struct.pack(
            "<IIBBIIIHHHBBBHHHHHH",
            end_fit_ts,
            start_fit_ts,
            garmin_sport & 0xFF,
            garmin_sub_sport & 0xFF,
            elapsed_ms,
            timer_ms,
            distance_cm,
            calories,
            avg_spd,
            max_spd,
            avg_hr,
            max_hr,
            avg_cad,
            avg_watts,
            max_watts,
            ascent_m,
            np_watts,
            0,
            1,
        )
    )

    # 6. activity (local 5)
    activity_fields = (
        (253, 4, 0x86),  # timestamp
        (0, 4, 0x86),    # total_timer_time
        (1, 2, 0x84),    # num_sessions
        (2, 1, 0x00),    # type (0 = manual)
        (3, 1, 0x00),    # event (26 = activity)
        (4, 1, 0x00),    # event_type (1 = stop)
    )
    _write_definition(body, 5, MESG_ACTIVITY, activity_fields)
    body.append(0x05)
    body.extend(struct.pack("<IIHBBB", end_fit_ts, timer_ms, 1, 0, 26, 1))

    # 14-byte FIT header + CRC
    data_size = len(body)
    header_wo_crc = struct.pack("<BBHI4s", 14, 0x20, 0x0834, data_size, b".FIT")
    hdr_crc = fit_crc16(header_wo_crc)
    header = header_wo_crc + struct.pack("<H", hdr_crc)

    payload_for_crc = header + bytes(body)
    file_crc = fit_crc16(payload_for_crc)
    return payload_for_crc + struct.pack("<H", file_crc)
