"""stream_compare: the shadow-vs-live verdict per hour of record time. Pure, no database."""

from datetime import UTC, datetime

import stream_compare as sc


def hour(h):
    return datetime(2026, 11, 29, h, tzinfo=UTC)


def test_window_is_the_last_full_hours_ending_ten_minutes_ago():
    start, end = sc.window(datetime(2026, 11, 29, 12, 5, tzinfo=UTC), hours=6)

    assert (start, end) == (hour(5), hour(11))


def test_window_moves_on_once_ten_minutes_of_the_hour_have_passed():
    assert sc.window(datetime(2026, 11, 29, 12, 10, tzinfo=UTC), hours=2) == (hour(10), hour(12))


def test_hours_within_tolerance_pass():
    live = {hour(9): 100_000, hour(10): 200_000}
    shadow = {hour(9): 99_950, hour(10): 200_900}

    result = sc.compare(live, shadow, stream_start=hour(8), tolerance=0.005)

    assert result.ok
    assert [(r.hour, r.live, r.shadow) for r in result.hours] == [
        (hour(9), 100_000, 99_950),
        (hour(10), 200_000, 200_900),
    ]
    assert result.hours[0].diff == -0.0005


def test_one_hour_beyond_tolerance_fails():
    result = sc.compare(
        {hour(9): 100_000, hour(10): 100_000},
        {hour(9): 100_000, hour(10): 99_000},
        stream_start=hour(8),
        tolerance=0.005,
    )

    assert not result.ok
    assert [r.ok for r in result.hours] == [True, False]


def test_hours_before_the_stream_started_are_not_compared():
    # The stream's first record fell mid-way through 09:00, so 09:00 is partial: skipped.
    live = {hour(8): 100, hour(9): 100, hour(10): 100}
    shadow = {hour(9): 40, hour(10): 100}

    result = sc.compare(live, shadow, stream_start=hour(9).replace(minute=30), tolerance=0.005)

    assert [r.hour for r in result.hours] == [hour(10)]
    assert result.ok


def test_an_hour_missing_from_the_shadow_counts_as_zero():
    result = sc.compare({hour(9): 100}, {}, stream_start=hour(8), tolerance=0.005)

    assert not result.ok
    assert result.hours[0].shadow == 0


def test_no_comparable_hour_is_not_a_pass():
    assert not sc.compare({hour(9): 100}, {}, stream_start=None, tolerance=0.005).ok
    assert not sc.compare(
        {hour(9): 100}, {hour(9): 100}, stream_start=hour(11), tolerance=0.005
    ).ok


def test_report_prints_one_line_per_hour_and_the_verdict():
    result = sc.compare({hour(9): 1000}, {hour(9): 999}, stream_start=hour(8), tolerance=0.005)

    text = sc.report(result)

    assert "2026-11-29 09:00" in text and "1000" in text and "999" in text
    assert text.splitlines()[-1].startswith("compare: PASS")
