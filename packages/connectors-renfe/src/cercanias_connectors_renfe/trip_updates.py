"""WP-5 — conector de ``trip_updates`` (retrasos).

Hecho medido el 31/07/2026 sobre el feed real, y que condiciona todo lo que se
pueda construir encima:

- Madrid (núcleo 1010): 101 entidades ``tripUpdate``, 98 con ``stopTimeUpdate``
  (97,0 %). El retraso existe y su cobertura es buena.
- **Cada viaje trae UN SOLO ``stopTimeUpdate``**: 98 entidades → 98 valores de
  ``delay``. El feed informa del retraso respecto a la *próxima* parada, no de
  la secuencia completa del trayecto.

La consecuencia es de producto, no sólo técnica: no se puede responder
directamente «¿cuándo llega mi tren a MI estación?» si el usuario está diez
paradas más allá. Ese cálculo hay que derivarlo de ``stop_times.txt`` y marcarlo
como estimación (ver R-5 en la arquitectura v2).

Desde el 18/12/2026 Renfe empezó a omitir el campo ``delay`` y a publicar solo
marcas absolutas ``arrival.time`` / ``departure.time`` (Unix epoch en segundos).
Cuando el feed no trae ``delay`` explícito pero se aporta una consulta al
horario estático (``scheduled_time_lookup``), este módulo deriva el retraso como
``time - hora_programada`` para ese ``(trip_id, stop_id)`` y lo marca con
``derived=True``. Un ``delay`` explícito siempre tiene prioridad.

El rango observado de retrasos fue de -120 s a +12 180 s (3 h 23 min).
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, TypeGuard
from zoneinfo import ZoneInfo

import httpx

from cercanias_connectors_renfe.http_retry import get_with_retries

DEFAULT_TRIP_UPDATES_URL = "https://gtfsrt.renfe.com/trip_updates.json"
DEFAULT_TIMEOUT_SECONDS = 30.0

#: Tope de tamaño de respuesta. El feed medido pesa ~115 KB; 25 MiB deja margen
#: de sobra sin permitir que un origen comprometido agote la memoria.
MAX_RESPONSE_BYTES = 25 * 1024 * 1024

MADRID_TZ = ZoneInfo("Europe/Madrid")

#: Epoch mínimo aceptado para marcas ``time`` (2000-01-01T00:00:00Z): descarta
#: ceros o valores corruptos sin depender del reloj actual.
_MIN_VALID_EPOCH = 946_684_800

#: Ningún tren va 12 h tarde ni adelantado (mismo umbral que ``historico.py``).
#: Un desfase igual o mayor indica una marca corrupta o un día incompatible.
_MAX_DERIVED_DELAY_SECONDS = 12 * 3600

_HOURS_PER_DAY = 24
_MAX_GTFS_HOURS = 48
_MAX_MINUTE_OR_SECOND = 60
_HHMMSS_PARTS = 3

#: Consulta de hora programada ``HH:MM:SS`` (admite ``24:xx:xx``) para un
#: ``(trip_id, stop_id)`` concreto, o ``None`` si no está en el horario.
ScheduledTimeLookup = Callable[[str, str], str | None]


class TripUpdatesFetchError(RuntimeError):
    """El feed de trip_updates no respondió o devolvió un cuerpo inesperado."""


@dataclass(frozen=True)
class TripDelay:
    """Retraso publicado para un viaje, en su próxima parada.

    ``delay_seconds`` es positivo si va con retraso y negativo si se adelanta
    (se observaron valores de hasta -120 s).
    """

    trip_id: str
    stop_id: str | None
    stop_sequence: int | None
    delay_seconds: int
    #: ``True`` si el retraso proviene de ``arrival``; ``False`` si de ``departure``.
    from_arrival: bool
    #: ``True`` si el retraso se derivó de ``time`` - horario estático al faltar ``delay``.
    derived: bool = False


@dataclass(frozen=True)
class TripUpdatesResult:
    total_entities: int
    matched_nucleo: int
    with_delay: int
    delays: tuple[TripDelay, ...]
    skipped_malformed: int
    #: Viajes con ``scheduleRelationship = CANCELED``. El feed SI publica las
    #: supresiones; durante bastante tiempo se dio por hecho que no y se
    #: construyeron rodeos para adivinarlas.
    cancelled_trips: frozenset[str] = frozenset()
    #: Paradas que un viaje NO va a efectuar (``SKIPPED``), por viaje. Es la
    #: senal de un tren que se queda corto: si la cabecera de destino aparece
    #: aqui, el tren no llega hasta alli aunque el horario diga lo contrario.
    skipped_stops: dict[str, frozenset[str]] = field(default_factory=dict)

    @property
    def cancelled_with_delay(self) -> int:
        """Suprimidos que aun así traen ``delay`` (cuentan en ``with_delay``).

        ``health.delay_coverage`` los resta del numerador al excluir los
        suprimidos del denominador (RB-015).
        """
        return sum(1 for d in self.delays if d.trip_id in self.cancelled_trips)

    @property
    def derived_delays(self) -> int:
        """Retrasos derivados de ``arrival.time``/``departure.time`` y el horario."""
        return sum(1 for d in self.delays if d.derived)

    @property
    def delay_coverage(self) -> float:
        return self.with_delay / self.matched_nucleo if self.matched_nucleo else 0.0

    def by_trip_id(self) -> dict[str, TripDelay]:
        return {d.trip_id: d for d in self.delays}


def fetch_trip_updates_payload(
    url: str = DEFAULT_TRIP_UPDATES_URL,
    *,
    client: httpx.Client | None = None,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Descarga ``trip_updates.json`` con tope de tamaño y errores traducidos.

    A diferencia del cliente original de posiciones, aquí se traduce también el
    JSON inválido: un origen accesible pero corrupto debe activar el mismo
    camino de fallback que un origen caído, no escapar como ``JSONDecodeError``.
    """
    owns_client = client is None
    http_client = client or httpx.Client(timeout=timeout_seconds)
    try:
        response = get_with_retries(http_client, url)
        if len(response.content) > MAX_RESPONSE_BYTES:
            raise TripUpdatesFetchError(
                f"{url} devolvio {len(response.content)} bytes, por encima del tope de {MAX_RESPONSE_BYTES}"
            )
        payload = response.json()
    except httpx.HTTPError as exc:
        raise TripUpdatesFetchError(f"Fallo al descargar {url}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise TripUpdatesFetchError(f"{url} no devolvio JSON valido: {exc}") from exc
    finally:
        if owns_client:
            http_client.close()

    if not isinstance(payload, dict):
        raise TripUpdatesFetchError(
            f"{url} devolvio un JSON de tipo {type(payload).__name__}, se esperaba un objeto"
        )
    return payload


def _is_strict_int(value: Any) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def _parse_epoch(value: Any) -> int | None:
    """Parsea un Unix epoch en segundos (entero o cadena numérica de protobuf JSON)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        ts = value
    elif isinstance(value, str):
        stripped = value.strip()
        if not stripped.isdigit():
            return None
        ts = int(stripped)
    else:
        return None
    return ts if ts >= _MIN_VALID_EPOCH else None


def _header_reference_time(payload: dict[str, Any]) -> datetime | None:
    header = payload.get("header")
    if not isinstance(header, dict):
        return None
    ts = _parse_epoch(header.get("timestamp"))
    return datetime.fromtimestamp(ts, tz=UTC) if ts is not None else None


def _extract_delay(stop_time_update: dict[str, Any]) -> tuple[int, bool] | None:
    """Retraso explícito de un ``stopTimeUpdate``, priorizando ``arrival`` sobre ``departure``."""
    for key, from_arrival in (("arrival", True), ("departure", False)):
        block = stop_time_update.get(key)
        if isinstance(block, dict):
            delay = block.get("delay")
            if _is_strict_int(delay):
                return delay, from_arrival
    return None


def _extract_time(stop_time_update: dict[str, Any]) -> tuple[int, bool] | None:
    """Marca Unix ``time`` de un ``stopTimeUpdate``, priorizando ``arrival`` sobre ``departure``."""
    for key, from_arrival in (("arrival", True), ("departure", False)):
        block = stop_time_update.get(key)
        if isinstance(block, dict):
            ts = _parse_epoch(block.get("time"))
            if ts is not None:
                return ts, from_arrival
    return None


def _parse_gtfs_hhmmss(value: str) -> tuple[int, int, int] | None:
    parts = value.strip().split(":")
    if len(parts) != _HHMMSS_PARTS or not all(p.isdigit() for p in parts):
        return None
    hour, minute, second = int(parts[0]), int(parts[1]), int(parts[2])
    if not (
        0 <= hour < _MAX_GTFS_HOURS
        and 0 <= minute < _MAX_MINUTE_OR_SECOND
        and 0 <= second < _MAX_MINUTE_OR_SECOND
    ):
        return None
    return hour, minute, second


def _derive_delay_seconds(
    obs_epoch: int,
    scheduled_hhmmss: str,
    *,
    reference_dt: datetime | None,
) -> int | None:
    """Diferencia ``obs_epoch - hora_programada`` en ``Europe/Madrid``, robusta a medianoche y DST.

    Las horas del horario estático pueden expresarse tanto como ``00:17:00`` como
    ``24:36:00``. Comparar la hora de reloj (``hour % 24``) en los tres días
    calendario alrededor de la referencia (ayer, hoy y mañana) y en ambos
    ``fold`` de cambio de hora selecciona sin ambigüedad la ocurrencia real más
    cercana y descarta cualquier desfase ``>= 12 h``.
    """
    parsed = _parse_gtfs_hhmmss(scheduled_hhmmss)
    if parsed is None:
        return None
    hour, minute, second = parsed
    wall_hour = hour % _HOURS_PER_DAY
    anchor = (
        reference_dt.astimezone(MADRID_TZ).date()
        if reference_dt is not None
        else datetime.fromtimestamp(obs_epoch, tz=MADRID_TZ).date()
    )

    best_diff: int | None = None
    for delta_days in (-1, 0, 1):
        day = anchor + timedelta(days=delta_days)
        for fold in (0, 1):
            candidate = datetime(
                day.year, day.month, day.day, wall_hour, minute, second,
                tzinfo=MADRID_TZ, fold=fold,
            )
            diff = obs_epoch - int(candidate.timestamp())
            if best_diff is None or abs(diff) < abs(best_diff):
                best_diff = diff

    if best_diff is None or abs(best_diff) >= _MAX_DERIVED_DELAY_SECONDS:
        return None
    return best_diff


def _entity_trip_id(entity: Any) -> str | None:
    """``tripId`` de una entidad, o ``None`` si la entidad no tiene forma valida."""
    if not isinstance(entity, dict):
        return None
    trip_update = entity.get("tripUpdate")
    if not isinstance(trip_update, dict):
        return None
    trip = trip_update.get("trip")
    if not isinstance(trip, dict):
        return None
    trip_id = trip.get("tripId")
    if not isinstance(trip_id, str) or not trip_id:
        return None
    return trip_id


def _derive_from_updates(
    updates: list[dict[str, Any]],
    trip_id: str,
    scheduled_time_lookup: ScheduledTimeLookup,
    reference_dt: datetime | None,
) -> TripDelay | None:
    """Deriva el retraso desde ``arrival.time``/``departure.time`` usando el horario."""
    for update in updates:
        if update.get("scheduleRelationship") == "SKIPPED":
            continue
        stop_id = update.get("stopId")
        if not isinstance(stop_id, str) or not stop_id:
            continue
        extracted_time = _extract_time(update)
        if extracted_time is None:
            continue
        obs_epoch, from_arrival = extracted_time
        scheduled_hhmmss = scheduled_time_lookup(trip_id, stop_id)
        if not isinstance(scheduled_hhmmss, str) or not scheduled_hhmmss:
            continue
        delay_seconds = _derive_delay_seconds(
            obs_epoch, scheduled_hhmmss, reference_dt=reference_dt
        )
        if delay_seconds is None:
            continue
        stop_sequence = update.get("stopSequence")
        return TripDelay(
            trip_id=trip_id,
            stop_id=stop_id,
            stop_sequence=stop_sequence if _is_strict_int(stop_sequence) else None,
            delay_seconds=delay_seconds,
            from_arrival=from_arrival,
            derived=True,
        )
    return None


def _delay_for_trip(
    trip_update: dict[str, Any],
    trip_id: str,
    *,
    cancelled: bool = False,
    scheduled_time_lookup: ScheduledTimeLookup | None = None,
    reference_dt: datetime | None = None,
) -> tuple[TripDelay | None, int]:
    """Retraso de un viaje y cuantos ``stopTimeUpdate`` malformados se descartaron.

    Orden de precedencia:
    1. ``delay`` explícito en ``stopTimeUpdate`` (``arrival`` antes que ``departure``);
    2. ``tripUpdate.delay`` a nivel de viaje (segunda fuente observada el 31/07/2026);
    3. derivado de ``stopTimeUpdate.{arrival,departure}.time`` menos el horario
       estático, solo para viajes no suprimidos cuando se pasa ``scheduled_time_lookup``.
    """
    malformed = 0
    valid_updates: list[dict[str, Any]] = []
    updates = trip_update.get("stopTimeUpdate")
    if isinstance(updates, list):
        for update in updates:
            if not isinstance(update, dict):
                malformed += 1
                continue
            valid_updates.append(update)
            if update.get("scheduleRelationship") == "SKIPPED":
                continue
            extracted = _extract_delay(update)
            if extracted is None:
                continue
            delay_seconds, from_arrival = extracted
            stop_id = update.get("stopId")
            stop_sequence = update.get("stopSequence")
            return (
                TripDelay(
                    trip_id=trip_id,
                    stop_id=stop_id if isinstance(stop_id, str) else None,
                    stop_sequence=stop_sequence if _is_strict_int(stop_sequence) else None,
                    delay_seconds=delay_seconds,
                    from_arrival=from_arrival,
                ),
                malformed,
            )

    trip_level = trip_update.get("delay")
    if _is_strict_int(trip_level):
        return (
            TripDelay(
                trip_id=trip_id,
                stop_id=None,
                stop_sequence=None,
                delay_seconds=trip_level,
                from_arrival=False,
            ),
            malformed,
        )

    if not cancelled and scheduled_time_lookup is not None and valid_updates:
        derived = _derive_from_updates(
            valid_updates, trip_id, scheduled_time_lookup, reference_dt
        )
        if derived is not None:
            return derived, malformed

    return None, malformed


def parse_trip_updates(
    payload: dict[str, Any],
    *,
    nucleo_prefixes: tuple[str, ...],
    scheduled_time_lookup: ScheduledTimeLookup | None = None,
    reference_time: datetime | None = None,
) -> TripUpdatesResult:
    """Extrae los retrasos del núcleo indicado.

    Si el feed omite ``delay`` y solo publica ``arrival.time`` / ``departure.time``,
    deriva el retraso contra ``scheduled_time_lookup`` cuando se proporciona.

    Parseo defensivo POR ENTIDAD (R-8): una entidad malformada se descarta y se
    cuenta, nunca tumba el lote entero.
    """
    entities = payload.get("entity")
    if not isinstance(entities, list):
        raise TripUpdatesFetchError(f"'entity' es {type(entities).__name__}, se esperaba una lista")

    effective_ref = reference_time if reference_time is not None else _header_reference_time(payload)

    matched = 0
    skipped = 0
    delays: list[TripDelay] = []
    cancelados: set[str] = set()
    omitidas: dict[str, frozenset[str]] = {}

    for entity in entities:
        trip_id = _entity_trip_id(entity)
        if trip_id is None:
            skipped += 1
            continue
        if not trip_id.startswith(nucleo_prefixes):
            continue

        matched += 1
        trip_update = entity["tripUpdate"]

        is_cancelled = (trip_update.get("trip") or {}).get("scheduleRelationship") == "CANCELED"
        if is_cancelled:
            cancelados.add(trip_id)
        saltadas = {
            s["stopId"]
            for s in (trip_update.get("stopTimeUpdate") or [])
            if isinstance(s, dict)
            and s.get("scheduleRelationship") == "SKIPPED"
            and isinstance(s.get("stopId"), str)
        }
        if saltadas:
            omitidas[trip_id] = frozenset(saltadas)
        delay, malformed = _delay_for_trip(
            trip_update,
            trip_id,
            cancelled=is_cancelled,
            scheduled_time_lookup=scheduled_time_lookup,
            reference_dt=effective_ref,
        )
        skipped += malformed
        if delay is not None:
            delays.append(delay)

    return TripUpdatesResult(
        total_entities=len(entities),
        matched_nucleo=matched,
        with_delay=len(delays),
        delays=tuple(delays),
        skipped_malformed=skipped,
        cancelled_trips=frozenset(cancelados),
        skipped_stops=omitidas,
    )
