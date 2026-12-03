"""Contrato: un timeout de ``vehicle_positions`` conserva el ultimo bueno. Ver RB-002.

Incidencia del 01/12/2026 (Madrid): Renfe tardo mas de 15 s en responder,
``run_cycle`` sustituyo la descarga fallida por ``{"entity": []}`` (sin cabecera),
el parser lo rechazo con ``ValueError: header.timestamp ausente`` y el proceso
salio con codigo 1 SIN llegar a la logica de ultimo bueno (ADR-011). Dos
ejecuciones seguidas asi dejaban snapshot y tablones por encima del limite de 7
minutos. Estos tests recorren ``cloud_tick.main`` entero con la descarga real
fallando por timeout (``httpx.ReadTimeout``), no con un ``GtfsRtFetchError``
fabricado.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from cercanias_connectors_renfe import gtfs_rt_client
from cercanias_connectors_renfe.gtfs_rt_client import (
    GtfsRtFetchError,
    fetch_vehicle_positions_payload,
    normalize_feed_payload,
)
from cercanias_domain.nucleo_filter import build_nucleo_filter
from cercanias_notifiers_telegram.telegram_notifier import TelegramNotifier, TelegramOptions
from cercanias_persistence.in_memory_state_repository import InMemoryCurrentStateRepository
from cercanias_storage.publishers import LocalSnapshotPublisher
from cercanias_worker import cloud_tick, mvp
from cercanias_worker.config import WorkerConfig

FIXTURES = Path(__file__).resolve().parents[3] / "fixtures"
URL = "https://example.test/vehicle_positions.json"


def _cliente(handler: Any) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def _timeout(_request: httpx.Request) -> httpx.Response:
    raise httpx.ReadTimeout("The read operation timed out")


class _Entorno:
    """``cloud_tick.main`` contra disco local, con el feed de posiciones guionizado."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        self.web = tmp_path / "web"
        self.pub = LocalSnapshotPublisher(self.web)
        self.descargas = 0
        self.guion: list[bool] = []  # True = descarga bien, False = timeout
        self.peticiones_http = 0
        self.vp = json.loads((FIXTURES / "vehicle_positions_madrid.json").read_text())
        monkeypatch.setattr(mvp, "fetch_vehicle_positions_payload", self._fetch)
        monkeypatch.setattr(mvp, "fetch_trip_updates_payload", lambda: {"entity": []})
        monkeypatch.setattr(cloud_tick, "publisher_from_env", lambda: self.pub)
        monkeypatch.setattr(cloud_tick, "PRIVATE_BUCKET", "")
        monkeypatch.setattr(cloud_tick, "ARCHIVE_ENABLED", True)
        monkeypatch.setattr(cloud_tick, "PASSES_PER_INVOCATION", 3)
        monkeypatch.setattr(cloud_tick, "SECONDS_BETWEEN_PASSES", 0.0)
        monkeypatch.setattr(cloud_tick.time, "sleep", lambda _s: None)
        monkeypatch.setattr(cloud_tick, "fetch_alerts_payload", lambda: {"entity": []})
        monkeypatch.setattr(
            cloud_tick, "_build_notifier",
            lambda: TelegramNotifier(token=None, chat_id=None, options=TelegramOptions(dry_run=True)),
        )

    def _fetch(self, url: str) -> dict[str, Any]:
        """Descarga REAL (cliente httpx con transporte simulado): el timeout es un
        ``httpx.ReadTimeout`` que atraviesa ``get_with_retries``, no una excepcion
        de dominio fabricada."""
        bien = self.guion[min(self.descargas, len(self.guion) - 1)]
        self.descargas += 1

        def handler(request: httpx.Request) -> httpx.Response:
            self.peticiones_http += 1
            if not bien:
                raise httpx.ReadTimeout("The read operation timed out")
            return httpx.Response(200, json=self.vp)

        return fetch_vehicle_positions_payload(
            url, client=_cliente(handler), timeout_backoff_seconds=0.0
        )

    def tick(self, *guion: bool) -> int:
        self.guion = list(guion)
        self.descargas = 0
        return cloud_tick.main()

    def leer(self, clave: str) -> dict[str, Any]:
        datos: dict[str, Any] = json.loads((self.web / clave).read_bytes())
        return datos

    def envejecer_snapshot(self, segundos: float) -> str:
        datos = self.leer(cloud_tick.SNAPSHOT_KEY)
        marca = (datetime.now(tz=UTC) - timedelta(seconds=segundos)).isoformat()
        datos["generated_at"] = marca
        (self.web / cloud_tick.SNAPSHOT_KEY).write_text(json.dumps(datos))
        return marca

    def objetos_de_archivo(self) -> list[Path]:
        return sorted((self.web / cloud_tick.ARCHIVE_PREFIX).glob("*/*.json"))


def _logs(stderr: str) -> list[dict[str, Any]]:
    salida: list[dict[str, Any]] = []
    for linea in stderr.splitlines():
        if linea.startswith("{"):
            salida.append(json.loads(linea))
    return salida


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> _Entorno:
    return _Entorno(monkeypatch, tmp_path)


# --- La causa: timeout -> stub sin cabecera -> ValueError -------------------------


def test_el_stub_sin_cabecera_sigue_siendo_rechazado_por_el_parser() -> None:
    """Es la mitad del bug: el parser hace bien en rechazar un payload sin cabecera.

    El arreglo no es relajar el parser, sino no fabricarle ese payload.
    """
    with pytest.raises(ValueError, match=r"header\.timestamp ausente"):
        normalize_feed_payload(
            {"entity": []}, nucleo_filter=build_nucleo_filter(("10",)), static_index=None
        )


def test_run_cycle_con_timeout_no_lanza_y_no_inventa_trenes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def descarga(url: str) -> dict[str, Any]:
        return fetch_vehicle_positions_payload(url, client=_cliente(_timeout), timeout_backoff_seconds=0)

    monkeypatch.setattr(mvp, "fetch_vehicle_positions_payload", descarga)
    monkeypatch.setattr(mvp, "fetch_trip_updates_payload", lambda: {"entity": []})
    store = mvp.SnapshotStore(tmp_path / "snapshot.json")

    ciclo = mvp.run_cycle(WorkerConfig(), store, InMemoryCurrentStateRepository())

    assert ciclo.vp_fetch_error is not None
    assert "timed out" in ciclo.vp_fetch_error
    assert ciclo.madrid_vehicles == 0
    assert ciclo.published is True  # sin ultimo bueno previo: degradado y etiquetado
    assert "ERROR posiciones" in capsys.readouterr().err


# --- main(): el ultimo bueno se conserva ------------------------------------------


def test_main_con_timeout_en_todas_las_pasadas_conserva_el_ultimo_bueno(
    env: _Entorno, capsys: pytest.CaptureFixture[str]
) -> None:
    assert env.tick(True) == 0
    bueno = env.leer(cloud_tick.SNAPSHOT_KEY)
    assert bueno["vehicles"]
    marca = env.envejecer_snapshot(60)
    archivados = len(env.objetos_de_archivo())
    capsys.readouterr()
    env.peticiones_http = 0

    codigo = env.tick(False)
    salida = capsys.readouterr()

    assert codigo == 0, "los artefactos se escriben desde el ultimo bueno: no es un fallo del job"
    snap = env.leer(cloud_tick.SNAPSHOT_KEY)
    assert snap["vehicles"] == bueno["vehicles"]
    assert snap["generated_at"] == marca, "la edad de los datos NO se refresca"
    assert snap["stale_since"]
    assert "degraded" not in snap, "60 s < STALE_WARNING_SECONDS: aun sirve"
    assert snap["feed_fetch_error"].startswith("Fallo al descargar")
    boards = env.leer(cloud_tick.BOARDS_KEY)
    assert boards["health"]["vehicle_positions_fetch_failed"] is True
    assert 55 <= boards["health"]["vehicle_positions_age_seconds"] <= 90
    assert boards["stations"]
    # Reintento tras timeout: 2 peticiones por pasada x 3 pasadas.
    assert env.peticiones_http == 6
    # No se inventan observaciones en archivo/ a partir del ultimo bueno repetido.
    assert "pasadas archivadas: 0" in salida.out
    assert len(env.objetos_de_archivo()) == archivados

    logs = _logs(salida.err)
    por_pasada = [e for e in logs if e.get("alert") == "vehicle_positions_fetch_failed"]
    assert [e["pasada"] for e in por_pasada] == [1, 2, 3]
    assert all(e["severity"] == "ERROR" and "timed out" in e["error"] for e in por_pasada)
    final = [e for e in logs if e.get("alert") == "vehicle_positions_stale"]
    assert len(final) == 1
    assert final[0]["severity"] == "ERROR"
    assert final[0]["degraded"] is False


def test_main_con_timeout_marca_degradado_cuando_los_datos_ya_no_sirven(env: _Entorno) -> None:
    """Dos ticks seguidos fallidos (6+ min): el aviso sale, igual que con ADR-011."""
    assert env.tick(True) == 0
    marca = env.envejecer_snapshot(6 * 60)

    assert env.tick(False) == 0

    snap = env.leer(cloud_tick.SNAPSHOT_KEY)
    assert snap["generated_at"] == marca
    assert snap["degraded"] is True
    assert snap["reason"].startswith("fallo al descargar vehicle_positions de Renfe")
    assert "6 min" in snap["reason"]
    boards = env.leer(cloud_tick.BOARDS_KEY)
    assert boards["health"]["vehicle_positions_age_seconds"] >= 6 * 60


def test_main_sin_ultimo_bueno_falla_visiblemente_y_no_publica_nada(
    env: _Entorno, capsys: pytest.CaptureFixture[str]
) -> None:
    codigo = env.tick(False)
    salida = capsys.readouterr()

    assert codigo == cloud_tick.EXIT_NO_DATA
    assert not (env.web / cloud_tick.SNAPSHOT_KEY).exists()
    assert not (env.web / cloud_tick.BOARDS_KEY).exists()
    assert env.objetos_de_archivo() == []
    alertas = [e["alert"] for e in _logs(salida.err) if "alert" in e]
    assert "vehicle_positions_no_last_good" in alertas


def test_main_con_timeout_solo_en_la_primera_pasada_se_recupera_en_la_misma_invocacion(
    env: _Entorno, capsys: pytest.CaptureFixture[str]
) -> None:
    """Antes la primera pasada mataba el proceso: las otras dos nunca se intentaban."""
    assert env.tick(True) == 0
    env.envejecer_snapshot(200)
    archivados = len(env.objetos_de_archivo())
    capsys.readouterr()

    assert env.tick(False, True, True) == 0
    salida = capsys.readouterr()

    snap = env.leer(cloud_tick.SNAPSHOT_KEY)
    assert "degraded" not in snap and "stale_since" not in snap
    assert "feed_fetch_error" not in snap
    assert datetime.fromisoformat(snap["generated_at"]) > datetime.now(tz=UTC) - timedelta(seconds=60)
    boards = env.leer(cloud_tick.BOARDS_KEY)
    assert "vehicle_positions_fetch_failed" not in boards["health"]
    # Las claves de archivo son hhmmss: sin esperas reales dos pasadas pisarian el
    # mismo objeto, asi que se cuenta lo que main() informa haber archivado.
    assert "pasadas archivadas: 2" in salida.out, "solo las 2 con datos reales"
    assert len(env.objetos_de_archivo()) >= archivados
    logs = _logs(salida.err)
    assert [e["pasada"] for e in logs if e.get("alert") == "vehicle_positions_fetch_failed"] == [1]
    assert not [e for e in logs if e.get("alert") == "vehicle_positions_stale"]


def test_main_sano_no_cambia_nada(env: _Entorno, capsys: pytest.CaptureFixture[str]) -> None:
    assert env.tick(True) == 0
    salida = capsys.readouterr()
    boards = env.leer(cloud_tick.BOARDS_KEY)
    assert "vehicle_positions_fetch_failed" not in boards["health"]
    assert "feed_fetch_error" not in env.leer(cloud_tick.SNAPSHOT_KEY)
    assert env.peticiones_http == 3, "sin timeouts no hay reintentos"
    assert not [e for e in _logs(salida.err) if str(e.get("alert", "")).startswith("vehicle_positions")]


# --- Reintento acotado ante timeout ---------------------------------------------------


def test_un_timeout_aislado_se_recupera_con_un_reintento() -> None:
    llamadas: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        llamadas.append(1)
        if len(llamadas) == 1:
            raise httpx.ReadTimeout("lento")
        return httpx.Response(200, json={"header": {"timestamp": "1"}, "entity": []})

    payload = fetch_vehicle_positions_payload(URL, client=_cliente(handler), timeout_backoff_seconds=0)
    assert payload["header"]["timestamp"] == "1"
    assert len(llamadas) == 2


def test_timeout_persistente_se_reintenta_una_sola_vez_y_sale_como_error_de_dominio() -> None:
    llamadas: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        llamadas.append(1)
        raise httpx.ReadTimeout("The read operation timed out")

    with pytest.raises(GtfsRtFetchError, match="timed out"):
        fetch_vehicle_positions_payload(URL, client=_cliente(handler), timeout_backoff_seconds=0)
    assert len(llamadas) == 2


def test_el_timeout_por_defecto_sigue_siendo_15_segundos() -> None:
    assert gtfs_rt_client.DEFAULT_TIMEOUT_SECONDS == 15.0
    assert gtfs_rt_client.DEFAULT_TIMEOUT_RETRIES == 1


def test_cuerpo_que_no_es_json_sale_como_error_de_dominio() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"<html>mantenimiento</html>")

    with pytest.raises(GtfsRtFetchError, match="JSON"):
        fetch_vehicle_positions_payload(URL, client=_cliente(handler))
