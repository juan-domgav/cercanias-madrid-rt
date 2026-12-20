"""Contrato del conector de trip_updates (WP-5).

El fixture ``trip_updates_sin_madrid.json`` es una captura REAL del feed del
31/07/2026 en un momento en que el núcleo de Madrid había desaparecido por
completo del feed (ver ADR-011). Se usa aquí por partida doble: para probar el
parser contra estructura real usando otro núcleo (3010, Sevilla), y como fixture
adversarial del caso "el núcleo pedido no está".
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from cercanias_connectors_renfe.trip_updates import (
    TripUpdatesFetchError,
    parse_trip_updates,
)

FIXTURES = Path(__file__).resolve().parents[3] / "fixtures"


def _sin_madrid() -> dict:
    with (FIXTURES / "trip_updates_sin_madrid.json").open(encoding="utf-8") as f:
        return json.load(f)  # type: ignore[no-any-return]


def test_extrae_retrasos_de_estructura_real() -> None:
    """Sobre captura real, con el núcleo que sí está presente."""
    result = parse_trip_updates(_sin_madrid(), nucleo_prefixes=("3010",))
    assert result.matched_nucleo > 0
    assert result.with_delay > 0
    delay = result.delays[0]
    assert delay.trip_id.startswith("3010")
    assert isinstance(delay.delay_seconds, int)


def test_nucleo_ausente_devuelve_cero_sin_reventar() -> None:
    """La anomalía real capturada: Madrid no está en el payload.

    El parser NO debe fallar: devolver cero es correcto. Detectar que cero es
    anómalo es responsabilidad de los invariantes de negocio (health), no del
    parser. Confundir ambas capas es lo que hace que R-1 sea invisible.
    """
    result = parse_trip_updates(_sin_madrid(), nucleo_prefixes=("1010",))
    assert result.matched_nucleo == 0
    assert result.with_delay == 0
    assert result.delays == ()
    assert result.total_entities > 0, "el payload SÍ traía entidades, solo que de otros núcleos"
    assert result.delay_coverage == 0.0


def test_un_solo_stop_time_update_por_viaje() -> None:
    """Hecho medido: el feed publica una parada por viaje, no la secuencia."""
    result = parse_trip_updates(_sin_madrid(), nucleo_prefixes=("3010",))
    trip_ids = [d.trip_id for d in result.delays]
    assert len(trip_ids) == len(set(trip_ids)), "no debe haber mas de un retraso por trip_id"


def test_retraso_a_nivel_de_viaje_como_segunda_fuente() -> None:
    """`tripUpdate.delay` cubre entidades sin stopTimeUpdate."""
    payload = {
        "entity": [
            {"id": "x", "tripUpdate": {"trip": {"tripId": "1010V1C1"}, "delay": 300}},
        ]
    }
    result = parse_trip_updates(payload, nucleo_prefixes=("1010",))
    assert result.with_delay == 1
    assert result.delays[0].delay_seconds == 300
    assert result.delays[0].stop_id is None


def test_retraso_negativo_se_conserva() -> None:
    """Se observaron adelantos de hasta -120 s; no deben truncarse a cero."""
    payload = {
        "entity": [
            {
                "id": "x",
                "tripUpdate": {
                    "trip": {"tripId": "1010V1C1"},
                    "stopTimeUpdate": [{"arrival": {"delay": -120}, "stopId": "17000"}],
                },
            }
        ]
    }
    result = parse_trip_updates(payload, nucleo_prefixes=("1010",))
    assert result.delays[0].delay_seconds == -120


@pytest.mark.parametrize(
    "entidad",
    [
        "no soy un dict",
        {"id": "x"},
        {"id": "x", "tripUpdate": []},
        {"id": "x", "tripUpdate": {"trip": []}},
        {"id": "x", "tripUpdate": {"trip": {"tripId": None}}},
        {"id": "x", "tripUpdate": {"trip": {"tripId": ""}}},
    ],
)
def test_entidad_malformada_se_descarta_sin_tumbar_el_lote(entidad: object) -> None:
    """R-8: una entidad mala se cuenta y se descarta; el resto se procesa."""
    buena = {
        "id": "ok",
        "tripUpdate": {
            "trip": {"tripId": "1010V9C1"},
            "stopTimeUpdate": [{"arrival": {"delay": 60}, "stopId": "17000"}],
        },
    }
    result = parse_trip_updates({"entity": [entidad, buena]}, nucleo_prefixes=("1010",))
    assert result.with_delay == 1, "la entidad buena debe sobrevivir a la mala"
    assert result.skipped_malformed >= 1


@pytest.mark.parametrize("entity_value", [{}, "texto", 42, None])
def test_sobre_invalido_falla_explicitamente(entity_value: object) -> None:
    """Si el sobre no tiene forma, se rechaza el feed entero (no se adivina)."""
    with pytest.raises(TripUpdatesFetchError):
        parse_trip_updates({"entity": entity_value}, nucleo_prefixes=("1010",))


def test_delay_no_entero_se_ignora() -> None:
    payload = {
        "entity": [
            {
                "id": "x",
                "tripUpdate": {
                    "trip": {"tripId": "1010V1C1"},
                    "stopTimeUpdate": [{"arrival": {"delay": "120"}, "stopId": "17000"}],
                },
            }
        ]
    }
    result = parse_trip_updates(payload, nucleo_prefixes=("1010",))
    assert result.with_delay == 0, "un delay string no debe colarse como entero"


# --- supresiones y paradas omitidas -------------------------------------------
# El feed SI publica estas dos cosas. Durante un tiempo se asumio que no y se
# construyeron rodeos para adivinarlas; estos tests fijan lo contrario.


def test_detecta_viajes_suprimidos() -> None:
    payload = {"entity": [
        {"id": "a", "tripUpdate": {"trip": {"tripId": "1010V1C1", "scheduleRelationship": "CANCELED"}}},
        {"id": "b", "tripUpdate": {"trip": {"tripId": "1010V2C1", "scheduleRelationship": "SCHEDULED"}}},
    ]}
    r = parse_trip_updates(payload, nucleo_prefixes=("1010",))
    assert r.cancelled_trips == frozenset({"1010V1C1"})


def test_detecta_paradas_omitidas() -> None:
    """Un tren que se queda corto marca SKIPPED las paradas que no hara.

    Si la estacion de destino aparece ahi, el tren no llega hasta alli por mucho
    que lo diga el horario.
    """
    payload = {"entity": [{"id": "a", "tripUpdate": {
        "trip": {"tripId": "1010V1C4b"},
        "stopTimeUpdate": [
            {"stopId": "17004", "arrival": {"delay": 120}},
            {"stopId": "17005", "scheduleRelationship": "SKIPPED"},
        ],
    }}]}
    r = parse_trip_updates(payload, nucleo_prefixes=("1010",))
    assert r.skipped_stops["1010V1C4b"] == frozenset({"17005"})
    assert r.delays[0].delay_seconds == 120, "el retraso de la parada que si hace sigue leyendose"


def test_el_fixture_real_YA_traia_una_supresion() -> None:
    """Prueba de que el feed publica supresiones desde siempre.

    Esta captura es del 31/07 y lleva meses en el repositorio. Contiene
    3010V36112C3 marcado CANCELED. Durante bastante tiempo se afirmo que las
    supresiones no se podian conocer y se construyeron rodeos para adivinarlas,
    con el dato delante.
    """
    r = parse_trip_updates(_sin_madrid(), nucleo_prefixes=("3010",))
    assert "3010V36112C3" in r.cancelled_trips


def test_un_viaje_suprimido_no_aporta_retraso_utilizable() -> None:
    """Un tren suprimido no "va con retraso": no va."""
    r = parse_trip_updates(_sin_madrid(), nucleo_prefixes=("3010",))
    for d in r.delays:
        assert d.trip_id not in r.cancelled_trips


def test_cuenta_suprimidos_con_retraso_y_no_confunde_acortados() -> None:
    """RB-015: health necesita saber cuantos suprimidos traen ``delay``.

    Un viaje con paradas SKIPPED sigue circulando: NO es suprimido y su
    cobertura de retraso cuenta como la de cualquier otro.
    """
    payload = {
        "entity": [
            {"id": "a", "tripUpdate": {"trip": {"tripId": "1010V1C1", "scheduleRelationship": "CANCELED"}}},
            {
                "id": "b",
                "tripUpdate": {
                    "trip": {"tripId": "1010V2C1", "scheduleRelationship": "CANCELED"},
                    "delay": 60,
                },
            },
            {
                "id": "c",
                "tripUpdate": {
                    "trip": {"tripId": "1010V3C3"},
                    "stopTimeUpdate": [{"stopId": "17005", "scheduleRelationship": "SKIPPED"}],
                },
            },
        ]
    }
    result = parse_trip_updates(payload, nucleo_prefixes=("1010",))
    assert result.cancelled_trips == frozenset({"1010V1C1", "1010V2C1"})
    assert result.cancelled_with_delay == 1
    assert "1010V3C3" not in result.cancelled_trips


# --- derivacion de retrasos desde arrival.time / departure.time ---------------


MADRID = ZoneInfo("Europe/Madrid")


def _madrid_epoch(iso: str, *, fold: int = 0) -> int:
    return int(datetime.fromisoformat(iso).replace(tzinfo=MADRID, fold=fold).timestamp())


def test_deriva_retraso_desde_arrival_time_string_renfe_dic_2026() -> None:
    """Formato real de Renfe desde el 18/12/2026: sin ``delay``, solo ``arrival.time`` string."""
    obs_on_time = _madrid_epoch("2026-12-20T17:34:00")
    obs_late = _madrid_epoch("2026-12-20T17:00:00")
    obs_early = _madrid_epoch("2026-12-20T17:07:00")
    header_ts = _madrid_epoch("2026-12-20T16:59:42")

    payload = {
        "header": {"gtfsRealtimeVersion": "2.0", "timestamp": str(header_ts)},
        "entity": [
            {
                "id": "TUUPDATE_1053D27280C4a",
                "tripUpdate": {
                    "trip": {"tripId": "1053D27280C4a", "scheduleRelationship": "SCHEDULED"},
                    "stopTimeUpdate": [{"arrival": {"time": str(obs_on_time)}, "stopId": "19002"}],
                },
            },
            {
                "id": "TUUPDATE_1053D76509C5",
                "tripUpdate": {
                    "trip": {"tripId": "1053D76509C5", "scheduleRelationship": "SCHEDULED"},
                    "stopTimeUpdate": [{"arrival": {"time": str(obs_late)}, "stopId": "35610"}],
                },
            },
            {
                "id": "TUUPDATE_1053D27054C3",
                "tripUpdate": {
                    "trip": {"tripId": "1053D27054C3", "scheduleRelationship": "SCHEDULED"},
                    "stopTimeUpdate": [{"arrival": {"time": str(obs_early)}, "stopId": "60200"}],
                },
            },
        ],
    }
    horario = {
        ("1053D27280C4a", "19002"): "17:34:00",
        ("1053D76509C5", "35610"): "16:58:00",
        ("1053D27054C3", "60200"): "17:08:00",
    }

    r = parse_trip_updates(
        payload,
        nucleo_prefixes=("10",),
        scheduled_time_lookup=lambda tid, sid: horario.get((tid, sid)),
    )
    assert r.with_delay == 3
    assert r.derived_delays == 3
    by_trip = r.by_trip_id()
    assert by_trip["1053D27280C4a"].delay_seconds == 0
    assert by_trip["1053D76509C5"].delay_seconds == 120
    assert by_trip["1053D27054C3"].delay_seconds == -60
    assert all(d.derived and d.from_arrival for d in r.delays)


def test_deriva_desde_departure_time_entero_cuando_falta_arrival() -> None:
    obs = _madrid_epoch("2026-12-20T10:15:00")
    payload = {
        "header": {"timestamp": obs},
        "entity": [
            {
                "id": "a",
                "tripUpdate": {
                    "trip": {"tripId": "1053D10001C1"},
                    "stopTimeUpdate": [{"departure": {"time": obs}, "stopId": "18000", "stopSequence": 3}],
                },
            }
        ],
    }
    r = parse_trip_updates(
        payload,
        nucleo_prefixes=("10",),
        scheduled_time_lookup=lambda _t, _s: "10:12:00",
    )
    assert r.with_delay == 1
    assert r.derived_delays == 1
    d = r.delays[0]
    assert d.delay_seconds == 180
    assert d.from_arrival is False
    assert d.stop_sequence == 3
    assert d.derived is True


def test_delay_explicito_tiene_prioridad_sobre_time_derivado() -> None:
    """Tanto ``stopTimeUpdate.delay`` como ``tripUpdate.delay`` ganan a la derivacion."""
    obs = _madrid_epoch("2026-12-20T17:10:00")
    calls: list[tuple[str, str]] = []

    def lookup(tid: str, sid: str) -> str | None:
        calls.append((tid, sid))
        return "17:00:00"

    payload = {
        "header": {"timestamp": obs},
        "entity": [
            {
                "id": "a",
                "tripUpdate": {
                    "trip": {"tripId": "1053D1C1"},
                    "stopTimeUpdate": [{"arrival": {"delay": 90, "time": str(obs)}, "stopId": "18000"}],
                },
            },
            {
                "id": "b",
                "tripUpdate": {
                    "trip": {"tripId": "1053D2C1"},
                    "delay": 45,
                    "stopTimeUpdate": [{"arrival": {"time": str(obs)}, "stopId": "18000"}],
                },
            },
        ],
    }
    r = parse_trip_updates(payload, nucleo_prefixes=("10",), scheduled_time_lookup=lookup)
    assert r.with_delay == 2
    assert r.derived_delays == 0
    assert r.by_trip_id()["1053D1C1"].delay_seconds == 90
    assert r.by_trip_id()["1053D2C1"].delay_seconds == 45
    assert calls == [], "con delay explicito no hace falta consultar el horario"


@pytest.mark.parametrize(
    ("sched", "obs_iso", "ref_iso", "expected"),
    [
        # Horario GTFS > 24:00 (24:36 -> 00:36 del dia siguiente), 4 min tarde.
        ("24:36:00", "2026-12-21T00:40:00", "2026-12-21T00:35:00", 240),
        # Salida a las 23:58 retrasada pasando medianoche a las 00:05 (+7 min).
        ("23:58:00", "2026-12-21T00:05:00", "2026-12-21T00:02:00", 420),
        # Salida a las 00:01 adelantada antes de medianoche a las 23:59 (-2 min).
        ("00:01:00", "2026-12-20T23:59:00", "2026-12-20T23:55:00", -120),
        # Salida 24:05 adelantada 2 min vista a las 23:55 del dia anterior.
        ("24:05:00", "2026-12-21T00:03:00", "2026-12-20T23:55:00", -120),
    ],
)
def test_deriva_cruce_de_medianoche(
    sched: str,
    obs_iso: str,
    ref_iso: str,
    expected: int,
) -> None:
    obs = _madrid_epoch(obs_iso)
    ref = _madrid_epoch(ref_iso)
    payload = {
        "header": {"timestamp": str(ref)},
        "entity": [
            {
                "id": "m",
                "tripUpdate": {
                    "trip": {"tripId": "1053D99999C5"},
                    "stopTimeUpdate": [{"arrival": {"time": str(obs)}, "stopId": "18000"}],
                },
            }
        ],
    }
    r = parse_trip_updates(
        payload,
        nucleo_prefixes=("10",),
        scheduled_time_lookup=lambda _t, _s: sched,
    )
    assert r.with_delay == 1
    assert r.delays[0].delay_seconds == expected
    assert r.delays[0].derived is True


def test_deriva_en_cambio_de_hora_dst_madrid() -> None:
    """Robusto tanto en primavera (02:00->03:00) como en otono (02:xx duplicada)."""
    # Primavera 2026-03-29: 01:55 CET + 10 min reales = 03:05 CEST.
    obs_spring = _madrid_epoch("2026-03-29T03:05:00")
    ref_spring = _madrid_epoch("2026-03-29T03:00:00")
    r_spring = parse_trip_updates(
        {
            "header": {"timestamp": str(ref_spring)},
            "entity": [{
                "id": "s",
                "tripUpdate": {
                    "trip": {"tripId": "1010D1C1"},
                    "stopTimeUpdate": [{"arrival": {"time": str(obs_spring)}, "stopId": "18000"}],
                },
            }],
        },
        nucleo_prefixes=("10",),
        scheduled_time_lookup=lambda _t, _s: "01:55:00",
    )
    assert r_spring.delays[0].delay_seconds == 600

    # Otono 2026-10-25: 02:32 en fold=1 (CET) frente a programada 02:30 (fold=1) = +120 s.
    obs_fall = _madrid_epoch("2026-10-25T02:32:00", fold=1)
    ref_fall = _madrid_epoch("2026-10-25T02:30:00", fold=1)
    r_fall = parse_trip_updates(
        {
            "header": {"timestamp": str(ref_fall)},
            "entity": [{
                "id": "f",
                "tripUpdate": {
                    "trip": {"tripId": "1010D2C1"},
                    "stopTimeUpdate": [{"arrival": {"time": str(obs_fall)}, "stopId": "18000"}],
                },
            }],
        },
        nucleo_prefixes=("10",),
        scheduled_time_lookup=lambda _t, _s: "02:30:00",
    )
    assert r_fall.delays[0].delay_seconds == 120


def test_deriva_fallbacks_seguros_sin_horario_suprimidos_skipped_y_tiempos_corruptos() -> None:
    obs = _madrid_epoch("2026-12-20T17:05:00")
    ref = _madrid_epoch("2026-12-20T17:00:00")
    payload = {
        "header": {"timestamp": str(ref)},
        "entity": [
            {
                "id": "missing",
                "tripUpdate": {
                    "trip": {"tripId": "1053D1C1"},
                    "stopTimeUpdate": [{"arrival": {"time": str(obs)}, "stopId": "99999"}],
                },
            },
            {
                "id": "canc",
                "tripUpdate": {
                    "trip": {"tripId": "1053D2C1", "scheduleRelationship": "CANCELED"},
                    "stopTimeUpdate": [{"arrival": {"time": str(obs)}, "stopId": "18000"}],
                },
            },
            {
                "id": "skip",
                "tripUpdate": {
                    "trip": {"tripId": "1053D3C1"},
                    "stopTimeUpdate": [
                        {"stopId": "18000", "scheduleRelationship": "SKIPPED", "arrival": {"time": str(obs)}},
                        {"stopId": "18001", "arrival": {"time": str(obs)}},
                    ],
                },
            },
            {
                "id": "bad1",
                "tripUpdate": {
                    "trip": {"tripId": "1053D4C1"},
                    "stopTimeUpdate": [{"arrival": {"time": "0"}, "stopId": "18000"}],
                },
            },
            {
                "id": "bad2",
                "tripUpdate": {
                    "trip": {"tripId": "1053D5C1"},
                    "stopTimeUpdate": [{"arrival": {"time": "no-es-epoch"}, "stopId": "18000"}],
                },
            },
            {
                "id": "bad3",
                "tripUpdate": {
                    "trip": {"tripId": "1053D6C1"},
                    "stopTimeUpdate": [{"arrival": {"time": True}, "stopId": "18000"}],
                },
            },
            {
                "id": "bad4",
                "tripUpdate": {
                    "trip": {"tripId": "1053D7C1"},
                    "stopTimeUpdate": [{"arrival": {"time": "1000000000"}, "stopId": "18000"}],
                },
            },
        ],
    }
    horario = {
        ("1053D2C1", "18000"): "17:00:00",
        ("1053D3C1", "18000"): "16:50:00",
        ("1053D3C1", "18001"): "17:03:00",
        ("1053D4C1", "18000"): "17:00:00",
        ("1053D5C1", "18000"): "17:00:00",
        ("1053D6C1", "18000"): "17:00:00",
        ("1053D7C1", "18000"): "17:00:00",
    }

    r_sin = parse_trip_updates(payload, nucleo_prefixes=("10",))
    assert r_sin.with_delay == 0

    r = parse_trip_updates(
        payload,
        nucleo_prefixes=("10",),
        scheduled_time_lookup=lambda tid, sid: horario.get((tid, sid)),
    )
    assert r.with_delay == 1
    assert r.derived_delays == 1
    assert r.delays[0].trip_id == "1053D3C1"
    assert r.delays[0].stop_id == "18001"
    assert r.delays[0].delay_seconds == 120
    assert r.cancelled_trips == frozenset({"1053D2C1"})
    assert r.skipped_stops == {"1053D3C1": frozenset({"18000"})}
