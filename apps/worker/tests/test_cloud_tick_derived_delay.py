"""Integracion: ``cloud_tick`` deriva retrasos desde ``arrival.time`` + ``horarios/<svc>.json``."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from cercanias_persistence.in_memory_state_repository import InMemoryCurrentStateRepository
from cercanias_worker import cloud_tick, mvp
from cercanias_worker.config import WorkerConfig

MADRID = ZoneInfo("Europe/Madrid")


class _FakePublisher:
    def __init__(self, files: dict[str, bytes]) -> None:
        self._files = files
        self.reads: list[str] = []

    def read(self, key: str) -> bytes | None:
        self.reads.append(key)
        return self._files.get(key)


def _epoch(hour: int, minute: int) -> int:
    return int(datetime(2026, 12, 20, hour, minute, 0, tzinfo=MADRID).timestamp())


def test_run_cycle_deriva_retrasos_con_horario_cacheado(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    now_dt = datetime(2026, 12, 20, 17, 0, 0, tzinfo=MADRID)
    schedule_payload = {
        "service": "1053D",
        "stations": {
            "18000": [
                {
                    "trip": "1053D76509C5",
                    "t": "16:58:00",
                    "seq": 1,
                    "dest": "Mostoles-El Soto",
                    "route": "C5",
                    "terminates": False,
                },
                {
                    "trip": "1053D27280C4a",
                    "t": "17:04:00",
                    "seq": 2,
                    "dest": "Alcobendas",
                    "route": "C4a",
                    "terminates": False,
                },
            ]
        },
    }
    pub = _FakePublisher(
        {"horarios/1053D.json": json.dumps(schedule_payload).encode("utf-8")}
    )
    lookup = cloud_tick._build_schedule_time_lookup(pub)

    vp: dict[str, Any] = {
        "header": {"gtfsRealtimeVersion": "2.0", "timestamp": str(int(now_dt.timestamp()))},
        "entity": [
            {
                "id": "v1",
                "vehicle": {
                    "trip": {"tripId": "1053D76509C5"},
                    "position": {"latitude": 40.4065, "longitude": -3.6895},
                    "currentStatus": "INCOMING_AT",
                    "stopId": "18000",
                    "vehicle": {"id": "76509", "label": "C5-76509"},
                },
            },
            {
                "id": "v2",
                "vehicle": {
                    "trip": {"tripId": "1053D27280C4a"},
                    "position": {"latitude": 40.4070, "longitude": -3.6900},
                    "currentStatus": "IN_TRANSIT_TO",
                    "stopId": "18000",
                    "vehicle": {"id": "27280", "label": "C4a-27280"},
                },
            },
        ],
    }
    tu: dict[str, Any] = {
        "header": {"gtfsRealtimeVersion": "2.0", "timestamp": str(int(now_dt.timestamp()))},
        "entity": [
            {
                "id": "tu1",
                "tripUpdate": {
                    "trip": {"tripId": "1053D76509C5", "scheduleRelationship": "SCHEDULED"},
                    "stopTimeUpdate": [{"arrival": {"time": str(_epoch(17, 1))}, "stopId": "18000"}],
                },
            },
            {
                "id": "tu2",
                "tripUpdate": {
                    "trip": {"tripId": "1053D27280C4a", "scheduleRelationship": "SCHEDULED"},
                    "stopTimeUpdate": [{"arrival": {"time": str(_epoch(17, 3))}, "stopId": "18000"}],
                },
            },
        ],
    }

    monkeypatch.setattr(mvp, "fetch_vehicle_positions_payload", lambda _url: vp)
    monkeypatch.setattr(mvp, "fetch_trip_updates_payload", lambda: tu)

    class _FakeDt(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            return now_dt.astimezone(tz) if tz is not None else now_dt

    monkeypatch.setattr(mvp, "datetime", _FakeDt)

    store = mvp.SnapshotStore(tmp_path / "s.json")
    state = InMemoryCurrentStateRepository()
    r1 = mvp.run_cycle(WorkerConfig(), store, state, scheduled_time_lookup=lookup)
    r2 = mvp.run_cycle(WorkerConfig(), store, state, scheduled_time_lookup=lookup)

    assert r1.madrid_delays == 2
    assert r2.madrid_delays == 2
    assert pub.reads == ["horarios/1053D.json"], "el horario debe cachearse entre pasadas"

    snap = json.loads((tmp_path / "s.json").read_text())
    delays_by_trip = {v["trip_id"]: v["delay_seconds"] for v in snap["vehicles"]}
    assert delays_by_trip == {"1053D76509C5": 180, "1053D27280C4a": -60}
    cov = snap["health"]["delay_coverage"]
    assert cov["severity"] == "ok"
    assert cov["n_derivados"] == 2
    assert "2 derivados de horario" in cov["detail"]


def test_lookup_ignora_especiales_y_cachea_horarios_ausentes() -> None:
    pub = _FakePublisher({})
    lookup = cloud_tick._build_schedule_time_lookup(pub)

    assert lookup("SPECIAL_10_999", "18000") is None
    assert pub.reads == []

    assert lookup("1099L12345C1", "18000") is None
    assert lookup("1099L67890C1", "18000") is None
    assert pub.reads == ["horarios/1099L.json"], "un horario ausente tambien se cachea"
