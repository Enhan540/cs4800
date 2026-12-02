"""Recurring weekly availability matching, independent from Flask and MongoDB."""

from collections import defaultdict
from datetime import date, datetime, timedelta

from services.availability_service import effective_availability_for_date

DAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


def parse_date(value):
    if isinstance(value, date):
        return value
    return datetime.strptime(value, "%Y-%m-%d").date()


def parse_time(value):
    """Convert HH:MM into minutes after midnight."""
    if not value or len(value) != 5 or value[2] != ":":
        raise ValueError("Time must use HH:MM format.")
    hour, minute = (int(part) for part in value.split(":"))
    if hour not in range(24) or minute not in range(60):
        raise ValueError("Time must use HH:MM format.")
    return hour * 60 + minute


def format_time(minutes):
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _merged_intervals(member_ids, availability_records):
    allowed_ids = {str(member_id) for member_id in member_ids}
    intervals = defaultdict(list)
    for record in availability_records:
        member_id = str(record.get("user_id", ""))
        day = record.get("day")
        if member_id not in allowed_ids or day not in DAYS or record.get("status", "available") != "available":
            continue
        try:
            start = parse_time(record.get("start_time"))
            end = parse_time(record.get("end_time"))
        except (TypeError, ValueError):
            continue
        if end > start:
            intervals[(member_id, day)].append((start, end))

    for key, blocks in intervals.items():
        merged = []
        for start, end in sorted(blocks):
            if merged and start <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], end))
            else:
                merged.append((start, end))
        intervals[key] = merged
    return intervals


def _make_result(current, start, end, available_ids, all_members, requested_duration, is_exact, window_end=None):
    available_set = set(available_ids)
    return {
        "window_minutes": (window_end if window_end is not None else end) - start,
        "date": current.isoformat(),
        "day": current.strftime("%A"),
        "start_time": format_time(start),
        "end_time": format_time(end),
        "available_duration_minutes": end - start,
        "requested_duration_minutes": requested_duration,
        "is_exact": is_exact,
        "attendance_count": len(available_ids),
        "total_members": len(all_members),
        "available_member_ids": available_ids,
        "unavailable_member_ids": [member for member in all_members if member not in available_set],
    }


def _effective_blocks(member_id, current, intervals, busy_intervals_by_member, timezone_name):
    """Return recurring daily blocks minus cached date-specific conflicts."""
    records = [
        {
            "user_id": member_id,
            "day": current.strftime("%A"),
            "start_time": f"{start // 60:02d}:{start % 60:02d}",
            "end_time": f"{end // 60:02d}:{end % 60:02d}",
        }
        for start, end in intervals.get((str(member_id), current.strftime("%A")), [])
    ]
    day_start = datetime.combine(current, datetime.min.time())
    effective = effective_availability_for_date(
        records,
        member_id,
        current,
        calendar_busy_intervals=(busy_intervals_by_member or {}).get(str(member_id), []),
        timezone_name=timezone_name,
    )
    return [
        (int((start - day_start).total_seconds() // 60), int((end - day_start).total_seconds() // 60))
        for start, end in effective
    ]


def _exact_matches_for_day(
    current, members, effective_by_member, earliest, latest, duration_minutes, minimum_attendance,
):
    latest_start = latest - duration_minutes
    if latest_start < earliest:
        return []

    candidate_starts = {earliest}
    for member_id in members:
        for block_start, _block_end in effective_by_member[member_id]:
            if earliest <= block_start <= latest_start:
                candidate_starts.add(block_start)

    matches = []
    for candidate_start in sorted(candidate_starts):
        candidate_end = candidate_start + duration_minutes
        available_ids = [
            member_id
            for member_id in members
            if any(
                block_start <= candidate_start and block_end >= candidate_end
                for block_start, block_end in effective_by_member[member_id]
            )
        ]
        if len(available_ids) >= minimum_attendance:
            # How long everyone attending stays free from this start, so "longest window" can rank it.
            window_end = min(
                max(block_end for block_start, block_end in effective_by_member[member_id]
                    if block_start <= candidate_start and block_end >= candidate_end)
                for member_id in available_ids
            )
            matches.append(
                _make_result(
                    current, candidate_start, candidate_end, available_ids, members, duration_minutes, True,
                    window_end=min(window_end, latest),
                )
            )
    return matches


def _alternative_matches_for_day(
    current, members, effective_by_member, earliest, latest, duration_minutes, minimum_attendance,
):
    """Find maximal shorter windows for stable attendee sets on one weekday."""
    candidate_starts = {earliest}
    for member_id in members:
        for block_start, _block_end in effective_by_member[member_id]:
            if earliest <= block_start < latest:
                candidate_starts.add(block_start)

    matches = []
    seen = set()
    for candidate_start in sorted(candidate_starts):
        available_until = {}
        for member_id in members:
            ends = [
                min(block_end, latest)
                for block_start, block_end in effective_by_member[member_id]
                if block_start <= candidate_start < block_end and min(block_end, latest) > candidate_start
            ]
            if ends:
                available_until[member_id] = max(ends)

        if len(available_until) < minimum_attendance:
            continue

        for candidate_end in sorted(set(available_until.values()), reverse=True):
            available_ids = [
                member_id for member_id in members if available_until.get(member_id, -1) >= candidate_end
            ]
            available_duration = candidate_end - candidate_start
            if len(available_ids) < minimum_attendance or not 0 < available_duration < duration_minutes:
                continue
            key = (candidate_start, candidate_end, tuple(available_ids))
            if key in seen:
                continue
            seen.add(key)
            matches.append(
                _make_result(
                    current, candidate_start, candidate_end, available_ids, members, duration_minutes, False
                )
            )
    return matches


def find_matching_times(
    *, member_ids, availability_records, start_date, end_date, duration_minutes,
    earliest_time=None, latest_time=None, minimum_attendance=1, max_results=10,
    increment_minutes=30, busy_intervals_by_member=None, timezone_name="UTC", sort="people",
):
    """Return full-duration matches, or the best shorter alternatives if none exist."""
    start = parse_date(start_date)
    end = parse_date(end_date)
    members = [str(member_id) for member_id in member_ids]
    if end < start:
        raise ValueError("End date must be on or after the start date.")
    if not isinstance(duration_minutes, int) or isinstance(duration_minutes, bool) or duration_minutes <= 0:
        raise ValueError("Meeting duration must be a positive number of minutes.")
    if minimum_attendance < 1 or minimum_attendance > len(members):
        raise ValueError("Minimum attendance must be between one and the group size.")
    if increment_minutes <= 0:
        raise ValueError("Search increment must be greater than zero.")

    earliest = parse_time(earliest_time) if earliest_time else 0
    latest = parse_time(latest_time) if latest_time else 24 * 60
    if latest <= earliest:
        raise ValueError("Latest allowed time must be later than earliest allowed time.")

    intervals = _merged_intervals(members, availability_records)
    exact_matches = []
    alternatives = []
    current = start
    while current <= end:
        effective_by_member = {
            member_id: _effective_blocks(
                member_id, current, intervals, busy_intervals_by_member, timezone_name
            )
            for member_id in members
        }
        exact_matches.extend(
            _exact_matches_for_day(
                current, members, effective_by_member, earliest, latest, duration_minutes,
                minimum_attendance,
            )
        )
        if not exact_matches:
            alternatives.extend(
                _alternative_matches_for_day(
                    current, members, effective_by_member, earliest, latest,
                    duration_minutes, minimum_attendance,
                )
            )
        current += timedelta(days=1)

    results = exact_matches if exact_matches else alternatives
    orderings = {
        "people": lambda match: (
            -match["attendance_count"],
            -match["available_duration_minutes"] if not match["is_exact"] else 0,
            match["date"], match["start_time"],
        ),
        "longest": lambda match: (
            -match["window_minutes"], -match["attendance_count"], match["date"], match["start_time"],
        ),
        "soonest": lambda match: (
            match["date"], match["start_time"], -match["attendance_count"],
        ),
    }
    results.sort(key=orderings.get(sort, orderings["people"]))
    return results[:max_results]
