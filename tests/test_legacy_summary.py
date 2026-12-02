"""Regression tests: constant columns and legacy (unfixed) summaries.

Covers the reported failure (three complete samples, steam always 2.95 and
moisture always 6.1, API returned Pearson -1), plus the lazy repair rules for
summaries written by older builds against an existing SQLite volume.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app import service
from app.analytics import pearson
from app.db import SCHEMA, Store
from app.main import create_app

START = datetime(2026, 1, 1, 8, 0, tzinfo=timezone.utc)
BASE_THREE = [
    (START + timedelta(minutes=i)).strftime("%Y-%m-%dT%H:%M:00+00:00")
    for i in range(3)
]


def minute(offset: int) -> str:
    return (START + timedelta(minutes=offset)).strftime("%Y-%m-%dT%H:%M:00Z")


def _make_legacy_db(path: str, *, values: list[tuple[float, list[float]]] | None = None,
                    correlations: str = "[-1.0, -1.0, -1.0]") -> None:
    """Create a DB with the pre-fix schema and a suspect stored summary."""
    conn = sqlite3.connect(path)
    try:
        conn.executescript(LEGACY_SCHEMA)
        conn.execute(
            "INSERT INTO trials VALUES ('old', 2, '2026-01-01T08:00:00+00:00')"
        )
        conn.execute(
            "INSERT INTO trial_summary VALUES ('old', 3, ?, "
            "'2026-01-01T08:00:00+00:00')",
            (correlations,),
        )
        values = values if values is not None else [(6.1, [2.95, 2.95, 2.95])] * 3
        for minute, (moisture, steam_values) in zip(BASE_THREE, values):
            conn.execute(
                "INSERT INTO sample_points VALUES ('old', ?, ?, ?, "
                "'2026-01-01T08:00:00+00:00')",
                (minute, moisture, json.dumps(steam_values)),
            )
        conn.commit()
    finally:
        conn.close()


LEGACY_SCHEMA = SCHEMA.replace(
    ",\n    summary_fixed     INTEGER NOT NULL DEFAULT 0 "
    "CHECK (summary_fixed IN (0, 1))",
    "",
)


@pytest.fixture()
def legacy_store(tmp_path):
    path = str(tmp_path / "legacy.db")
    _make_legacy_db(path)
    store = Store(path)
    yield store
    store.close()


@pytest.fixture()
def legacy_client(legacy_store):
    with TestClient(create_app(legacy_store)) as client:
        yield client


def _raw_summary(store: Store) -> sqlite3.Row:
    with store.snapshot() as conn:
        return conn.execute(
            "SELECT sample_count, correlations_json, updated_at, summary_fixed "
            "FROM trial_summary WHERE trial_id = 'old'"
        ).fetchone()


# ---------------------------------------------------------------------------
# reported constant-column bug
# ---------------------------------------------------------------------------


def test_three_complete_constant_samples_return_null(client):
    make = client.post("/trials", json={"trial_id": "constant", "max_lag": 2})
    assert make.status_code == 201
    steam = [
        {"minute": minute(i), "value": 2.95} for i in range(-2, 3)
    ]
    moisture = [
        {"minute": minute(i), "value": 6.1} for i in range(0, 3)
    ]
    response = client.put(
        "/trials/constant/readings",
        json={"steam_flow": steam, "moisture": moisture},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["sample_count"] == 3
    assert [c["lag"] for c in body["correlations"]] == [0, 1, 2]
    assert all(c["pearson"] is None for c in body["correlations"])
    assert client.get("/trials/constant/analysis").json() == {
        key: body[key] for key in ("trial_id", "max_lag", "sample_count",
                                   "correlations", "updated_at")
    }


def test_one_constant_column_nulls_all_lags_but_wobble_is_computed(client):
    make = client.post("/trials", json={"trial_id": "wobble", "max_lag": 1})
    assert make.status_code == 201
    # Steam has tiny but distinguishable fluctuations; moisture stays constant.
    steam = [
        {"minute": minute(-1), "value": 2.95},
        {"minute": minute(0), "value": 2.96},
        {"minute": minute(1), "value": 2.9501},
    ]
    moisture = [{"minute": minute(i), "value": 6.1} for i in range(0, 2)]
    client.put(
        "/trials/wobble/readings",
        json={"steam_flow": steam, "moisture": moisture},
    )
    body = client.get("/trials/wobble/analysis").json()
    assert body["sample_count"] == 2
    assert all(c["pearson"] is None for c in body["correlations"])

    # Now moisture varies too: the tiny steam fluctuation must be usable.
    client.put(
        "/trials/wobble/readings",
        json={
            "steam_flow": [
                {"minute": minute(-1), "value": 2.95},
                {"minute": minute(0), "value": 2.951},
                {"minute": minute(1), "value": 2.96},
            ],
            "moisture": [
                {"minute": minute(0), "value": 6.1},
                {"minute": minute(1), "value": 6.2},
            ],
        },
    )
    body = client.get("/trials/wobble/analysis").json()
    assert body["sample_count"] == 2
    assert all(c["pearson"] is not None for c in body["correlations"])


# ---------------------------------------------------------------------------
# old schema migration and lazy repair
# ---------------------------------------------------------------------------


def test_old_schema_is_migrated_and_flagged_unfixed(legacy_store):
    assert _raw_summary(legacy_store)["summary_fixed"] == 0


def test_legacy_query_repairs_from_existing_sample_points_only(legacy_client, legacy_store):
    # Deliberately leave readings empty: the repair must not need them.
    body = legacy_client.get("/trials/old/analysis").json()
    assert body["sample_count"] == 3
    assert body["correlations"] == [
        {"lag": 0, "pearson": None},
        {"lag": 1, "pearson": None},
        {"lag": 2, "pearson": None},
    ]
    summary = _raw_summary(legacy_store)
    assert summary["summary_fixed"] == 1
    assert json.loads(summary["correlations_json"]) == [None, None, None]


def test_legacy_repair_uses_stored_sample_values(tmp_path):
    path = str(tmp_path / "values.db")
    # Distinct, non-degenerate sample detail stored by the old build.
    _make_legacy_db(
        path,
        values=[(1.0, [1.0, 9.0, 8.0]), (2.0, [2.0, 8.0, 7.0]),
                (3.0, [3.0, 7.0, 6.0])],
    )
    store = Store(path)
    try:
        with TestClient(create_app(store)) as client:
            body = client.get("/trials/old/analysis").json()
        lag0 = pearson([1.0, 2.0, 3.0], [1.0, 2.0, 3.0])
        lag1 = pearson([9.0, 8.0, 7.0], [1.0, 2.0, 3.0])
        assert body["sample_count"] == 3
        assert body["correlations"][0]["pearson"] == pytest.approx(lag0)
        assert body["correlations"][1]["pearson"] == pytest.approx(lag1)
    finally:
        store.close()


def test_failed_legacy_repair_returns_500_and_keeps_old_state(
    legacy_store, monkeypatch
):
    before = _raw_summary(legacy_store)
    with TestClient(create_app(legacy_store), raise_server_exceptions=False) as client:

        def boom(*args, **kwargs):
            raise RuntimeError("recompute failed")

        monkeypatch.setattr(service, "summarize", boom)
        response = client.get("/trials/old/analysis")
        assert response.status_code == 500
        monkeypatch.undo()

    after = _raw_summary(legacy_store)
    assert after["summary_fixed"] == 0
    assert after["sample_count"] == before["sample_count"]
    assert after["correlations_json"] == before["correlations_json"]


def test_failed_legacy_repair_can_be_retried(legacy_store, monkeypatch):
    with TestClient(create_app(legacy_store), raise_server_exceptions=False) as client:

        def boom(*args, **kwargs):
            raise RuntimeError("recompute failed")

        monkeypatch.setattr(service, "summarize", boom)
        assert client.get("/trials/old/analysis").status_code == 500
        monkeypatch.undo()

        body = client.get("/trials/old/analysis").json()
        assert all(c["pearson"] is None for c in body["correlations"])
        assert _raw_summary(legacy_store)["summary_fixed"] == 1


def test_repair_of_one_trial_allows_other_trials(tmp_path):
    path = str(tmp_path / "multi.db")
    _make_legacy_db(path)
    store = Store(path)
    with store.transaction() as conn:
        conn.execute(
            "INSERT INTO trials VALUES ('other', 1, '2026-01-01T09:00:00+00:00')"
        )
        conn.execute(
            "INSERT INTO trial_summary VALUES "
            "('other', 0, '[null, null]', '2026-01-01T09:00:00+00:00', 1)"
        )
        # Corrupt only trial 'old' so its repair always fails.
        conn.execute(
            "UPDATE sample_points SET steam_json = 'not-json' "
            "WHERE trial_id = 'old'"
        )
    try:
        with TestClient(create_app(store), raise_server_exceptions=False) as client:
            assert client.get("/trials/old/analysis").status_code == 500
            assert client.get("/trials/other/analysis").status_code == 200
            response = client.put(
                "/trials/other/readings",
                json={
                    "steam_flow": [
                        {"minute": "2026-01-01T09:00:00Z", "value": 1.0},
                        {"minute": "2026-01-01T09:01:00Z", "value": 2.0},
                    ],
                    "moisture": [
                        {"minute": "2026-01-01T09:01:00Z", "value": 5.0},
                    ],
                },
            )
            assert response.status_code == 200
            assert client.get("/trials/other/analysis").json()["sample_count"] == 1
            # Fixing the legacy detail lets the same trial repair next time.
            with store.transaction() as conn:
                conn.execute(
                    "UPDATE sample_points SET steam_json = ? "
                    "WHERE trial_id = 'old'",
                    (json.dumps([2.95, 2.95, 2.95]),),
                )
            assert client.get("/trials/old/analysis").status_code == 200
    finally:
        store.close()


# ---------------------------------------------------------------------------
# backfill vs. late repair, and durability
# ---------------------------------------------------------------------------


def test_backfill_first_wins_and_late_repair_does_not_overwrite(
    legacy_store, monkeypatch
):
    # Raw readings behind the stored samples, so the incremental backfill has
    # the same detail a real legacy volume would have.
    with legacy_store.transaction() as conn:
        for offset in range(-2, 3):
            conn.execute(
                "INSERT INTO readings VALUES ('old', 'steam_flow', ?, 2.95, 0, "
                "'2026-01-01T08:00:00+00:00')",
                (minute(offset).replace("Z", "+00:00"),),
            )
        for offset in range(0, 3):
            conn.execute(
                "INSERT INTO readings VALUES ('old', 'moisture', ?, 6.1, 0, "
                "'2026-01-01T08:00:00+00:00')",
                (minute(offset).replace("Z", "+00:00"),),
            )
    with TestClient(create_app(legacy_store)) as client:
        # Backfill/edit on the still-unfixed trial: readings and the new
        # summary become visible together and the summary is now fixed.
        response = client.put(
            "/trials/old/readings",
            json={"steam_flow": [{"minute": "2026-01-01T07:58:00Z", "value": 99.0}]},
        )
        assert response.status_code == 200, response.text
        assert response.json()["applied"] == {"steam_flow": 1, "moisture": 0}
        summary = _raw_summary(legacy_store)
        assert summary["summary_fixed"] == 1

        # A repair that already computed a stale result must lose the CAS and
        # must not overwrite the newer summary.
        assert legacy_store.update_summary_if_unfixed(
            legacy_store._conn, "old", 3, [None, None, None], "stale"
        ) is False
        assert _raw_summary(legacy_store)["correlations_json"] == (
            summary["correlations_json"]
        )

        # A late analyze sees the fixed flag and serves the committed summary
        # without recomputing at all.
        def boom(*args, **kwargs):
            raise RuntimeError("late repair must not run")

        monkeypatch.setattr(service, "summarize", boom)
        body = client.get("/trials/old/analysis").json()
        monkeypatch.undo()
        assert body["updated_at"] == summary["updated_at"]
        assert body["sample_count"] == 3
    assert response.json()["sample_count"] == 3


def test_repaired_trial_is_read_only_and_survives_restart(tmp_path, monkeypatch):
    path = str(tmp_path / "restart.db")
    _make_legacy_db(path)
    store = Store(path)
    try:
        with TestClient(create_app(store)) as client:
            first = client.get("/trials/old/analysis").json()
        assert _raw_summary(store)["summary_fixed"] == 1
        # Wipe the raw and derived detail behind the service's back: a fixed
        # summary, like any ordinary summary, is served from its stored row.
        with store.transaction() as conn:
            conn.execute("DELETE FROM readings WHERE trial_id = 'old'")
            conn.execute("DELETE FROM sample_points WHERE trial_id = 'old'")
    finally:
        store.close()

    reopened = Store(path)
    try:

        def boom(*args, **kwargs):
            raise RuntimeError("must be served from the stored summary")

        monkeypatch.setattr(service, "summarize", boom)
        with TestClient(create_app(reopened), raise_server_exceptions=False) as client:
            second = client.get("/trials/old/analysis").json()
        monkeypatch.undo()
        assert second == first
        assert _raw_summary(reopened)["summary_fixed"] == 1
    finally:
        reopened.close()
