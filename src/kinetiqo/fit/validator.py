"""Round-trip FIT structural & CRC-16 validator before outbound Garmin upload."""

from __future__ import annotations

from kinetiqo.fit.parser import FitActivity, FitParseError, parse_fit


class FitValidationError(ValueError):
    """Raised when an encoded or downloaded FIT file fails pre-upload validation."""


def validate_fit_bytes(data: bytes, *, require_records: bool = False) -> FitActivity:
    """Validate FIT binary structure, CRCs, session summary, and monotonic records."""
    try:
        parsed = parse_fit(data, verify_crc=True)
    except FitParseError as exc:
        raise FitValidationError(str(exc)) from exc

    if parsed.file_type != 4:
        raise FitValidationError(f"Expected FIT file_type=4 (activity), got {parsed.file_type}.")
    if not parsed.session_raw:
        raise FitValidationError("FIT file is missing mandatory session message.")
    if not parsed.activity_raw:
        raise FitValidationError("FIT file is missing mandatory activity message.")
    if parsed.sport is None:
        raise FitValidationError("FIT session message is missing sport code.")
    if parsed.start_time is None:
        raise FitValidationError("FIT activity is missing start_time.")

    if require_records and not parsed.records:
        raise FitValidationError("FIT file contains zero stream records.")

    prev_ts: float | None = None
    for idx, rec in enumerate(parsed.records):
        cur_ts = rec.timestamp.timestamp()
        if prev_ts is not None and cur_ts < prev_ts:
            raise FitValidationError(f"Non-monotonic FIT record timestamp at index {idx}.")
        prev_ts = cur_ts

    return parsed
