from datetime import date, datetime, timedelta, timezone

from unbroken.timeequiv import numbers_equivalent, parse_at, parse_time, strings_equivalent

IST = timezone(timedelta(hours=5, minutes=30))
MON = datetime(2026, 12, 14, 10, 0, 0, tzinfo=IST)
FRI = datetime(2026, 12, 18, 16, 41, 55, tzinfo=IST)


def iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def test_parse_time_handles_common_shapes():
    assert parse_time("2026-12-19") == date(2026, 12, 19)
    assert parse_time("2026-12-19T13:00:00Z") == datetime(2026, 12, 19, 13, 0, tzinfo=timezone.utc)
    assert parse_time("2026-12-19 13:00:00.123456789+0530").utcoffset() == timedelta(
        hours=5, minutes=30
    )
    assert parse_time("Sat, 19 Dec 2026 07:30:00 GMT") == datetime(
        2026, 12, 19, 7, 30, tzinfo=timezone.utc
    )
    assert parse_time("not a date") is None


def test_now_on_monday_equals_now_on_friday():
    assert strings_equivalent(iso(MON), MON, iso(FRI), FRI)


def test_same_offset_from_now_is_equivalent():
    later_a = MON + timedelta(days=30)
    later_b = FRI + timedelta(days=30)
    assert strings_equivalent(iso(later_a), MON, iso(later_b), FRI)


def test_different_offset_is_a_change():
    assert not strings_equivalent(
        iso(MON + timedelta(days=30)), MON, iso(FRI + timedelta(days=7)), FRI
    )


def test_fixed_dates_compare_literally():
    assert strings_equivalent("2024-05-01", MON, "2024-05-01", FRI)
    assert not strings_equivalent("2024-05-01", MON, "2024-05-02", FRI)


def test_dates_inside_text():
    a = f"Created {iso(MON)} by ved"
    b = f"Created {iso(FRI)} by ved"
    assert strings_equivalent(a, MON, b, FRI)
    assert not strings_equivalent(a, MON, b.replace("ved", "someone"), FRI)


def test_naive_local_and_naive_utc_timestamps():
    local_a = MON.replace(tzinfo=None).isoformat()
    local_b = FRI.replace(tzinfo=None).isoformat()
    assert strings_equivalent(local_a, MON, local_b, FRI)
    utc_a = MON.astimezone(timezone.utc).replace(tzinfo=None).isoformat()
    utc_b = FRI.astimezone(timezone.utc).replace(tzinfo=None).isoformat()
    assert strings_equivalent(utc_a, MON, utc_b, FRI)


def test_naive_versus_aware_is_a_format_change():
    assert not strings_equivalent(MON.replace(tzinfo=None).isoformat(), MON, FRI.isoformat(), FRI)


def test_date_only_values_relative_to_today():
    assert strings_equivalent(MON.date().isoformat(), MON, FRI.date().isoformat(), FRI)
    tomorrow_a = (MON + timedelta(days=1)).date().isoformat()
    assert not strings_equivalent(tomorrow_a, MON, FRI.date().isoformat(), FRI)


def test_epoch_numbers():
    assert numbers_equivalent(MON.timestamp(), MON, FRI.timestamp(), FRI)
    assert numbers_equivalent(int(MON.timestamp() * 1000), MON, int(FRI.timestamp() * 1000), FRI)
    assert not numbers_equivalent(int(MON.timestamp()), MON, int(FRI.timestamp() * 1000), FRI)
    assert not numbers_equivalent(42, MON, 43, FRI)


def test_without_reference_times_nothing_is_equivalent():
    assert not strings_equivalent(iso(MON), None, iso(FRI), FRI)


def test_parse_at_assumes_utc_when_naive():
    assert parse_at("2026-12-19T10:00:00").tzinfo is not None
    assert parse_at("") is None
