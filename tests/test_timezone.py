from datetime import datetime, timezone
import pytest

from app.schemas import local_to_utc


def test_local_to_utc_asia_kolkata():
    result = local_to_utc(datetime(2026, 12, 23, 18, 30), "Asia/Kolkata")
    assert result == datetime(2026, 12, 23, 13, 0, tzinfo=timezone.utc)


def test_local_to_utc_aware_datetime_converts_cleanly():
    aware = datetime.fromisoformat("2026-12-23T08:00:00-05:00")
    assert local_to_utc(aware, "UTC") == datetime(2026, 12, 23, 13, 0, tzinfo=timezone.utc)


def test_local_to_utc_invalid_timezone_raises():
    with pytest.raises(ValueError, match="Unknown timezone"):
        local_to_utc(datetime(2026, 12, 23, 12, 0), "Mars/Olympus")
