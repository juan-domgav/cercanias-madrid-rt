# RB-022 — Renfe omite `delay` en `trip_updates.json` y sólo publica `arrival.time` / `departure.time`

## Síntoma

- `snapshot.json` → `health.delay_coverage` en `critical` con `0/N (0.0%)` retrasos publicados (o caída brusca en `historico/<día>.parquet` de `% paradas medidas`), mientras `vehicle_positions`, `boards.json` y la API siguen frescos y los viajes **no** son `CANCELED` (a diferencia de [RB-015](RB-015-delay-coverage-cancelados.md)).
- Con la mitigación de PR #33 activa, `health.delay_coverage` sigue en `ok` pero publica `n_derivados > 0` y el detalle indica `(N derivados de horario)`.

## Causa

Desde el 18/12/2026 (parcial) y 19–20/12/2026 (100 %), `https://gtfsrt.renfe.com/trip_updates.json` dejó de incluir el campo `delay` y empezó a emitir únicamente marcas Unix absolutas en `stopTimeUpdate[].arrival.time` / `departure.time` (como cadenas numéricas de protobuf JSON, p. ej. `{"arrival":{"time":"1797783662"},"stopId":"19002"}`).

## Comprobación rápida

```bash
# 1. Estado publicado en snapshot.json (n_derivados > 0 indica fallback activo)
curl -sS https://storage.googleapis.com/cercanias-madrid-rt-web/snapshot.json | jq '.health.delay_coverage'

# 2. Inspeccionar si Renfe envía delay explícito o sólo time en Madrid (10*)
curl -sS https://gtfsrt.renfe.com/trip_updates.json | jq '[.entity[] | select(.tripUpdate.trip.tripId | startswith("10")) | {has_delay: (.tripUpdate.delay != null or any(.tripUpdate.stopTimeUpdate[]?; (.arrival.delay != null or .departure.delay != null))), has_time: any(.tripUpdate.stopTimeUpdate[]?; (.arrival.time != null or .departure.time != null))}] | {total: length, with_delay: (map(select(.has_delay)) | length), with_time: (map(select(.has_time)) | length)}'
```

## Comportamiento del fallback (PR #33)

- `parse_trip_updates` mantiene prioridad estricta: `stopTimeUpdate.{arrival,departure}.delay` > `tripUpdate.delay` > derivado de `time - hora_programada` usando `horarios/<servicio>.json` (con caché perezosa por tick en `cloud_tick.py`).
- Si Renfe restaura `delay`, `n_derivados` vuelve a `0` automáticamente sin lecturas extra a GCS.
- Soporta cruce de medianoche (`24:xx:xx` y `23:58`↔`00:05`) y cambios de hora DST en `Europe/Madrid`; ignora `CANCELED`, paradas `SKIPPED`, epochs inválidos y desfases `>= 12 h`.
- Si `delay_coverage` volviera a caer a `critical` incluso con `has_time > 0`, comprobar primero si falta `horarios/<servicio>.json` ([RB-001](RB-001-empty-boards-missing-horarios.md)) o si cambió el formato de `tripId` / `stopId`.

## Verificación

```bash
curl -sS https://storage.googleapis.com/cercanias-madrid-rt-web/snapshot.json | jq '{generated_at, degraded, delay_coverage: .health.delay_coverage}'
curl -sS https://storage.googleapis.com/cercanias-madrid-rt-web/boards.json | jq '{generated_at, service, live_deps: ([.stations[].departures[] | select(.delay_source == "live")] | length)}'
```

## Nota sobre histórico

`archivo/` guarda `delay_seconds` ya resuelto (no el `trip_updates.json` crudo). Cualquier jornada archivada con `delay_seconds = null` antes de desplegar PR #33 (18–20/12/2026) no es reconstruible desde `archivo/` y debe excluirse de backtests y reentrenamiento.

## Rollback

Volver a la imagen previa de `cercanias-ingesta` (generación 28, PR #31) si la derivación introdujera algún problema:

```bash
gcloud run jobs update cercanias-ingesta \
  --region europe-southwest1 --project cercanias-en-hora \
  --image europe-southwest1-docker.pkg.dev/cercanias-en-hora/cloud-run-source-deploy/cercanias-ingesta@sha256:86fbb07a3eadd693a4bc87367791b46aa2bcb5e247b2f64c558a9fb6cb58e36d
```
