"""Exact Music Room intervals over the native MCP read and synthetic upstream HTTP."""

import pytest

from tests.test_mcp_music_availability import DAY, invoke, music_api  # noqa: F401


def exact(**arguments):
    return invoke({"day": DAY, "time_from": "15:00", "time_to": "16:00", **arguments})


@pytest.mark.parametrize(("generic", "remote"), [(False, False), (True, True)])
def test_exact_interval_derives_duration_and_never_returns_alternatives(music_api, generic, remote):
    result = invoke({"day": DAY, "time_from": "15:00", "time_to": "16:00"},
                    generic=generic, remote=remote)
    assert not result.is_error
    assert result.data["duration_minutes"] == 60
    assert result.data["requested_interval"] == {
        "starts_at": DAY + "T15:00:00+03:00", "ends_at": DAY + "T16:00:00+03:00",
    }
    assert result.data["windows"] == [
        {"start": "15:00", "end": "16:00", "latest_start": "15:00", "max_duration_minutes": 60},
    ]
    assert result.data["reason"] is None


@pytest.mark.parametrize("begin,end,occupied", [
    ("14:00", "15:00", False),
    ("15:59", "16:30", True),
])
def test_exact_overlap_uses_half_open_actual_booking_intervals(music_api, begin, end, occupied):
    music_api["bookings"] = [{
        "time_start": DAY + "T" + begin + ":00", "time_end": DAY + "T" + end + ":00",
        "name": "private-booker", "user_id": "private-user", "id": 444,
    }]
    data = exact().data
    assert bool(data["windows"]) is not occupied
    assert data["reason"] == ("room_occupied" if occupied else None)
    assert "private" not in str(data) and "444" not in str(data)
    assert "bookings" not in data and "occupied" not in data
    if occupied:
        assert data["occupied_intervals"] == [{
            "starts_at": DAY + "T" + max(begin, "15:00") + ":00+03:00",
            "ends_at": DAY + "T" + min(end, "16:00") + ":00+03:00",
        }]
    else:
        assert "occupied_intervals" not in data


def test_unrelated_occupancy_does_not_exclude_requested_time_or_leak_data(music_api):
    music_api["bookings"] = [
        {"time_start": DAY + "T07:00:00", "time_end": DAY + "T15:00:00", "name": "private-morning"},
        {"time_start": DAY + "T16:00:00", "time_end": DAY + "T22:30:00", "name": "private-evening"},
    ]
    data = exact().data
    assert data["windows"][0]["start"] == "15:00"
    assert "private" not in str(data)
    assert "07:00:00" not in str(data) and "22:30:00" not in str(data)


@pytest.mark.parametrize("daily,weekly", [(0.5, 2)])
def test_exact_quota_failure_is_not_room_occupancy(music_api, daily, weekly):
    music_api.update(daily=daily, weekly=weekly)
    data = exact().data
    assert data["windows"] == [] and data["reason"] == "insufficient_quota"
    assert data["duration_minutes"] == 60


def test_exact_overlapping_booking_evidence_is_clipped_merged_and_identity_free(music_api):
    music_api["bookings"] = [
        {"time_start": DAY + "T14:00:00", "time_end": DAY + "T15:30:00", "name": "private-one"},
        {"time_start": DAY + "T15:15:00", "time_end": DAY + "T17:00:00", "name": "private-two"},
        {"time_start": DAY + "T08:00:00", "time_end": DAY + "T09:00:00", "name": "private-other"},
    ]
    data = exact().data
    assert data["reason"] == "room_occupied" and data["windows"] == []
    assert data["occupied_intervals"] == [{
        "starts_at": DAY + "T15:00:00+03:00", "ends_at": DAY + "T16:00:00+03:00",
    }]
    assert "private" not in str(data)


@pytest.mark.parametrize("begin,end", [("06:30", "07:30")])
def test_exact_closed_hours_are_not_reported_as_occupied(music_api, begin, end):
    data = exact(time_from=begin, time_to=end).data
    assert data["windows"] == [] and data["reason"] == "outside_opening_hours"
    assert music_api["requests"] == []


@pytest.mark.parametrize("arguments", [
    {"time_from": "15:00"},
])
def test_exact_invalid_pair_grid_order_or_duration_is_rejected_before_io(music_api, arguments):
    result = invoke({"day": DAY, **arguments})
    assert result.data["code"] == "invalid_arguments"
    assert music_api["requests"] == []


@pytest.mark.parametrize("value", ["25:00"])
def test_exact_native_clock_format_is_strict_before_io(music_api, value):
    assert exact(time_from=value).is_error
    assert music_api["requests"] == []


@pytest.mark.parametrize("day,begin,end,reason", [
    ("2026-11-09", "12:00", "13:00", "past"),
    ("2026-11-16", "12:30", "13:30", "outside_booking_horizon"),
])
def test_exact_past_and_rolling_horizon_have_specific_reasons(music_api, day, begin, end, reason):
    data = exact(day=day, time_from=begin, time_to=end).data
    assert data["windows"] == [] and data["reason"] == reason
    assert music_api["requests"] == []


def test_exact_banned_access_retains_interval_without_other_reads(music_api):
    music_api["profile"] = {"status": "banned"}
    data = exact().data
    assert data["windows"] == [] and data["reason"] == "access_denied"
    assert data["requested_interval"]["starts_at"] == DAY + "T15:00:00+03:00"
    assert len(music_api["requests"]) == 1


def test_exact_unknown_occupancy_never_becomes_room_occupied(music_api):
    music_api["bookings"] = [{}]
    result = exact()
    assert result.is_error and result.data is None
