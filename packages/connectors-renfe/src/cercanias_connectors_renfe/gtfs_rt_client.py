"""Cliente GTFS-RT de Renfe (vehicle_positions.json) — E4.

Consume JSON (preferencia de diagnóstico) en vez de Protocol Buffers: el
``.pb`` no está verificado campo a campo (Anexo A.9, ADR-002); el JSON sí
(Anexo A completo). Se conserva la posibilidad de cambiar de formato sin
tocar el dominio, ya que este módulo solo produce ``RawVehicleEntity``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import httpx

from cercanias_connectors_renfe.http_retry import get_with_retries
from cercanias_connectors_renfe.raw_feed import (
    FeedParseResult,
    SkippedEntity,
    parse_vehicle_positions_payload,
)
from cercanias_domain.bearing import DEFAULT_MIN_DISPLACEMENT_METERS
from cercanias_domain.models import VehicleObservation
from cercanias_domain.normalize import normalize_entity
from cercanias_domain.nucleo_filter import NucleoFilter
from cercanias_domain.ports import CurrentStateRepository, StaticScheduleIndex

DEFAULT_VEHICLE_POSITIONS_URL = "https://gtfsrt.renfe.com/vehicle_positions.json"
DEFAULT_TIMEOUT_SECONDS = 15.0
#: Un solo reintento tras un timeout (RB-002, 01/12/2026: Renfe tardo mas de 15 s
#: en ~14 ejecuciones en 12 h). Peor caso por pasada: 15 + 1 + 15 = 31 s, que
#: con 3 pasadas deja la invocacion muy por debajo de ``--task-timeout``.
DEFAULT_TIMEOUT_RETRIES = 1
DEFAULT_TIMEOUT_BACKOFF_SECONDS = 1.0


class GtfsRtFetchError(RuntimeError):
    """El feed GTFS-RT no respondió o devolvió un cuerpo inesperado."""


def fetch_vehicle_positions_payload(
    url: str = DEFAULT_VEHICLE_POSITIONS_URL,
    *,
    client: httpx.Client | None = None,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    timeout_retries: int = DEFAULT_TIMEOUT_RETRIES,
    timeout_backoff_seconds: float = DEFAULT_TIMEOUT_BACKOFF_SECONDS,
) -> dict[str, Any]:
    """Descarga y parsea como JSON el feed de posiciones de vehículos.

    Cualquier fallo de descarga (timeout tras ``timeout_retries`` reintentos,
    HTTP, red, cuerpo que no es JSON) sale como ``GtfsRtFetchError``: el llamante
    decide si conserva el último bueno; no debe recibir un payload inventado.
    """
    owns_client = client is None
    http_client = client or httpx.Client(timeout=timeout_seconds)
    try:
        response = get_with_retries(
            http_client,
            url,
            timeout_retries=timeout_retries,
            backoff_seconds=timeout_backoff_seconds,
        )
        payload: dict[str, Any] = response.json()
        return payload
    except httpx.HTTPError as exc:
        raise GtfsRtFetchError(f"Fallo al descargar {url}: {exc}") from exc
    except ValueError as exc:  # JSON invalido: mismo camino que un origen caido
        raise GtfsRtFetchError(f"{url} no devolvio JSON valido: {exc}") from exc
    finally:
        if owns_client:
            http_client.close()


@dataclass(frozen=True)
class NormalizedFeedResult:
    header_timestamp_raw: str
    observations: list[VehicleObservation]
    skipped_raw: list[SkippedEntity]
    unparseable_trip_ids: list[str]
    total_entities_in_payload: int
    madrid_entities_after_filter: int


def normalize_feed_payload(
    payload: dict[str, Any],
    *,
    nucleo_filter: NucleoFilter,
    static_index: StaticScheduleIndex | None = None,
    state_repository: CurrentStateRepository | None = None,
    min_displacement_meters: float = DEFAULT_MIN_DISPLACEMENT_METERS,
) -> NormalizedFeedResult:
    """Pipeline completo: parseo crudo -> filtro de núcleo -> normalización.

    Aplica, en este orden: A.1 (parsing defensivo), A.2/C-3 (filtro de
    núcleo, nunca por etiqueta de línea), A.4-A.7 (normalización completa por
    entidad vía ``cercanias_domain.normalize.normalize_entity``).
    """
    parsed: FeedParseResult = parse_vehicle_positions_payload(payload)
    madrid_entities = [e for e in parsed.entities if nucleo_filter.matches(e.trip_id)]

    observations: list[VehicleObservation] = []
    unparseable: list[str] = []
    for entity in madrid_entities:
        observation = normalize_entity(
            entity,
            static_index=static_index,
            state_repository=state_repository,
            min_displacement_meters=min_displacement_meters,
        )
        if observation is None:
            unparseable.append(entity.trip_id)
            continue
        observations.append(observation)

    return NormalizedFeedResult(
        header_timestamp_raw=parsed.header_timestamp_raw,
        observations=observations,
        skipped_raw=parsed.skipped,
        unparseable_trip_ids=unparseable,
        total_entities_in_payload=len(payload.get("entity", [])),
        madrid_entities_after_filter=len(madrid_entities),
    )
