"""Trial analysis business logic.

Pairing rule
------------
For a trial with maximum lag ``L`` (1..30 minutes), a moisture reading at minute
``t`` is usable only when steam-flow readings exist for every minute
``t, t-1, ..., t-L``.  The sample is the tuple

    (moisture[t], steam[t], steam[t-1], ..., steam[t-L])

so every lag uses exactly the same set of moisture minutes: the shared sample
count.  A reading that is marked missing counts as absent, exactly like a
minute with no record.

Mutation rule
-------------
Backfill, value change and mark-as-missing all go through ``apply_readings``.
For every mutated minute ``t`` only the raw records in ``[t - 1h, t + 1h]`` are
re-read (merged across a batch).  A steam reading at ``t`` can affect sample
minutes ``t..t+L``; a moisture reading only affects its own minute.  With
``L <= 30`` every raw minute those candidates need lies inside the one-hour
neighbourhood, so no wider raw scan is required.  The derived ``sample_points``
table is then refreshed for those candidates and the summary is recomputed from
it.  All of this happens in one transaction: if anything fails, the previous
readings and summary stay in force.

Legacy summaries
----------------
Summaries written by older builds carry ``summary_fixed = 0``.  Their
coefficients may come from the buggy constant-column check, so they must not be
served.  ``analyze`` repairs such a summary lazily, from the trial's own
existing ``sample_points`` (never from ``readings``): it recomputes the
coefficients in memory, then commits with a compare-and-swap that only updates
rows still marked ``summary_fixed = 0``.  If a concurrent backfill/edit on the
same trial commits first, it sets the flag itself and the late repair result is
discarded instead of overwriting the newer summary.  If the repair itself fails,
the query raises: the stored summary and readings are untouched and the next
query retries.  Once repaired, queries serve the stored summary only, and the
flag survives a restart because it lives in the database.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Sequence

from .analytics import summarize
from .db import MOISTURE, SERIES, STEAM, Store

MINUTE_FMT = "%Y-%m-%dT%H:%M:00+00:00"
NEIGHBOURHOOD = timedelta(hours=1)


class TrialNotFound(Exception):
    pass


class TrialExists(Exception):
    pass


class SummaryRepairFailed(Exception):
    """An unfixed legacy summary could not be repaired; the query must fail."""


@dataclass(frozen=True)
class Reading:
    minute: datetime  # UTC, minute-aligned
    value: float | None
    missing: bool

    def __post_init__(self) -> None:
        minute = self.minute
        if minute.tzinfo is None:
            minute = minute.replace(tzinfo=timezone.utc)
        minute = minute.astimezone(timezone.utc)
        if minute.second or minute.microsecond:
            raise ValueError("minute must be aligned to the minute")
        object.__setattr__(self, "minute", minute)

    @property
    def key(self) -> str:
        return format_minute(self.minute)


def format_minute(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime(MINUTE_FMT)


def _now() -> str:
    return datetime.now(timezone.utc).strftime(MINUTE_FMT)


def create_trial(store: Store, trial_id: str, max_lag: int) -> dict[str, Any]:
    now = _now()
    with store.transaction() as conn:
        if store.fetch_trial(conn, trial_id) is not None:
            raise TrialExists(trial_id)
        store.insert_trial(conn, trial_id, max_lag, now)
    return {"trial_id": trial_id, "max_lag": max_lag, "created_at": now}


def get_trial(store: Store, trial_id: str) -> dict[str, Any]:
    with store.snapshot() as conn:
        row = store.fetch_trial(conn, trial_id)
    if row is None:
        raise TrialNotFound(trial_id)
    return {"trial_id": row["trial_id"], "max_lag": row["max_lag"],
            "created_at": row["created_at"]}


def _merge_windows(minutes: Iterable[datetime]) -> list[tuple[datetime, datetime]]:
    """Union of [minute - 1h, minute + 1h] neighbourhoods, merged."""
    intervals = sorted(
        (minute - NEIGHBOURHOOD, minute + NEIGHBOURHOOD) for minute in minutes
    )
    merged: list[list[datetime]] = []
    for start, end in intervals:
        if merged and start <= merged[-1][1] + timedelta(minutes=1):
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return [(start, end) for start, end in merged]


def _read_neighbourhood_raw(
    store: Store,
    conn,
    trial_id: str,
    minutes: set[datetime],
) -> dict[str, dict[str, float | None]]:
    raw: dict[str, dict[str, float | None]] = {STEAM: {}, MOISTURE: {}}
    for start, end in _merge_windows(minutes):
        chunk = store.read_raw_window(
            conn, trial_id, format_minute(start), format_minute(end)
        )
        for series in SERIES:
            raw[series].update(chunk[series])
    return raw


def _candidate_sample_minutes(
    mutations: dict[str, set[datetime]], max_lag: int
) -> set[datetime]:
    """Sample minutes whose completeness may have changed."""
    candidates: set[datetime] = set()
    for minute in mutations[MOISTURE]:
        candidates.add(minute)
    for minute in mutations[STEAM]:
        for offset in range(max_lag + 1):
            candidates.add(minute + timedelta(minutes=offset))
    return candidates


def _rebuild_sample_points(
    store: Store,
    conn,
    trial_id: str,
    raw: dict[str, dict[str, float | None]],
    candidates: set[datetime],
    max_lag: int,
    now: str,
) -> None:
    if not candidates:
        return
    ordered = sorted(candidates)
    store.delete_sample_points(conn, trial_id, [format_minute(m) for m in ordered])
    step = timedelta(minutes=1)
    for minute in ordered:
        moisture = raw[MOISTURE].get(format_minute(minute))
        if moisture is None:  # absent record or explicitly missing
            continue
        steam_values: list[float] = []
        complete = True
        for lag in range(max_lag + 1):
            steam = raw[STEAM].get(format_minute(minute - lag * step))
            if steam is None:
                complete = False
                break
            steam_values.append(steam)
        if not complete:
            continue
        store.insert_sample_point(
            conn, trial_id, format_minute(minute), moisture, steam_values, now
        )


def _recompute_summary(
    store: Store, conn, trial_id: str, max_lag: int, now: str
) -> dict[str, Any]:
    rows = store.list_sample_points(conn, trial_id)
    samples = [(row["moisture"], json.loads(row["steam_json"])) for row in rows]
    count, correlations = summarize(samples, max_lag)
    store.update_summary(conn, trial_id, count, correlations, now)
    return {
        "sample_count": count,
        "correlations": [
            {"lag": lag, "pearson": value} for lag, value in enumerate(correlations)
        ],
        "updated_at": now,
    }


def apply_readings(
    store: Store,
    trial_id: str,
    steam_flow: Sequence[Reading],
    moisture: Sequence[Reading],
) -> dict[str, Any]:
    """Apply a batch of backfills / edits / missing marks atomically.

    Raises ``TrialNotFound`` when the trial does not exist.  On any exception
    the transaction rolls back, leaving both readings and summary untouched.
    """
    now = _now()
    mutations: dict[str, set[datetime]] = {STEAM: set(), MOISTURE: set()}
    with store.transaction() as conn:
        trial = store.fetch_trial(conn, trial_id)
        if trial is None:
            raise TrialNotFound(trial_id)
        max_lag = int(trial["max_lag"])

        for series, readings in ((STEAM, steam_flow), (MOISTURE, moisture)):
            for reading in readings:
                store.upsert_reading(
                    conn,
                    trial_id,
                    series,
                    reading.key,
                    None if reading.missing else reading.value,
                    reading.missing,
                    now,
                )
                mutations[series].add(reading.minute)

        # Candidates are computed before the raw window is read so that the
        # one-hour read always covers every candidate's full lag window.
        candidates = _candidate_sample_minutes(mutations, max_lag)
        all_minutes = mutations[STEAM] | mutations[MOISTURE]
        raw = _read_neighbourhood_raw(store, conn, trial_id, all_minutes)
        _rebuild_sample_points(store, conn, trial_id, raw, candidates, max_lag, now)
        summary = _recompute_summary(store, conn, trial_id, max_lag, now)

    return {
        "trial_id": trial_id,
        "max_lag": max_lag,
        "applied": {
            "steam_flow": len(steam_flow),
            "moisture": len(moisture),
        },
        **summary,
    }


def _summary_payload(
    trial_id: str, max_lag: int, summary, correlations: list[float | None]
) -> dict[str, Any]:
    return {
        "trial_id": trial_id,
        "max_lag": max_lag,
        "sample_count": int(summary["sample_count"]),
        "correlations": [
            {"lag": lag, "pearson": None if value is None else float(value)}
            for lag, value in enumerate(correlations)
        ],
        "updated_at": summary["updated_at"],
    }


def _repair_legacy_summary(store: Store, trial_id: str, max_lag: int) -> dict[str, Any]:
    """Recompute an unfixed legacy summary from that trial's sample points.

    The raw readings are deliberately not consulted: the stored
    ``sample_points`` are the trial's own existing derived detail.  Only the
    coefficient rule is reapplied.  The detail is read in a plain read
    transaction (WAL readers do not block other writers, so other trials can
    still be queried and backfilled while a large trial is reconciled), then
    the result is committed in a short write transaction.  That write is a
    compare-and-swap on ``summary_fixed = 0``; a concurrent ``apply_readings``
    on the same trial commits a corrected summary first and this repair then
    becomes a no-op instead of overwriting it.
    """
    try:
        with store.snapshot() as conn:
            trial = store.fetch_trial(conn, trial_id)
            summary = store.fetch_summary(conn, trial_id)
            if trial is None or summary is None:
                raise TrialNotFound(trial_id)
            if int(summary["summary_fixed"]):
                # Another writer already fixed it; serve the committed row.
                return _summary_payload(
                    trial_id,
                    max_lag,
                    summary,
                    json.loads(summary["correlations_json"]),
                )
            rows = store.list_sample_points(conn, trial_id)
            samples = [
                (row["moisture"], json.loads(row["steam_json"])) for row in rows
            ]
        count, correlations = summarize(samples, max_lag)

        now = _now()
        with store.transaction() as conn:
            swapped = store.update_summary_if_unfixed(
                conn, trial_id, count, correlations, now
            )
            if swapped:
                return {
                    "trial_id": trial_id,
                    "max_lag": max_lag,
                    "sample_count": count,
                    "correlations": [
                        {"lag": lag, "pearson": value}
                        for lag, value in enumerate(correlations)
                    ],
                    "updated_at": now,
                }
            # A concurrent mutation on this trial has already committed a
            # corrected summary; that one wins and is served instead.
            current = store.fetch_summary(conn, trial_id)
            if current is None:
                raise TrialNotFound(trial_id)
            return _summary_payload(
                trial_id,
                max_lag,
                current,
                json.loads(current["correlations_json"]),
            )
    except TrialNotFound:
        raise
    except Exception as exc:
        raise SummaryRepairFailed(trial_id) from exc


def analyze(store: Store, trial_id: str) -> dict[str, Any]:
    """Read the committed summary only; never touches the raw readings.

    An unfixed legacy summary is repaired from ``sample_points`` first; a
    failed repair raises instead of serving the suspect numbers.
    """
    with store.snapshot() as conn:
        trial = store.fetch_trial(conn, trial_id)
        if trial is None:
            raise TrialNotFound(trial_id)
        summary = store.fetch_summary(conn, trial_id)
    if summary is None:  # defensive: a trial always has a summary row
        raise TrialNotFound(trial_id)
    max_lag = int(trial["max_lag"])
    if not int(summary["summary_fixed"]):
        return _repair_legacy_summary(store, trial_id, max_lag)
    correlations = json.loads(summary["correlations_json"])
    return _summary_payload(trial_id, max_lag, summary, correlations)
