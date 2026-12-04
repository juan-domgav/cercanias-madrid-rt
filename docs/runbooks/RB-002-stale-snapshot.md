# RB-002 — Snapshot viejo o degradado

## Sintoma
`snapshot.json` con `generated_at` >5 min, o `degraded: true` /
`stale_since` presente. La web muestra «datos no actualizados».

## Firma: timeout de `vehicle_positions` (visto el 01/12/2026)
Ejecuciones de `cercanias-ingesta` en `Failed` por parejas (Cloud Run reintenta una
vez y vuelve a fallar) y en logs:
```
ERROR posiciones: Fallo al descargar https://gtfsrt.renfe.com/vehicle_positions.json: The read operation timed out
ValueError: header.timestamp ausente: el feed no tiene la forma esperada (Anexo A.1)
```
**Causa (antes del arreglo):** el timeout se convertía en un payload `{"entity": []}`
sin cabecera, el parser lo rechazaba y el proceso salía con código 1 SIN llegar a
la lógica de último bueno (ADR-011). Con dos ejecuciones fallidas seguidas
(~12:12 y 12:15; 23:39 y 23:42 Madrid) `snapshot.json` y `boards.json` superaban
los 7 min del vigilante. ~14 ejecuciones fallidas en 12 h.

**Con el arreglo (draft PR, hasta que se despliegue la imagen nueva sigue la firma
de arriba):**
- `vehicle_positions` reintenta **una vez** tras un timeout (1 s); si falla, la
  pasada se marca sin datos y se conserva el último bueno. Las otras pasadas de la
  invocación (a 20 s) siguen intentándolo.
- La ejecución termina en **0** si hay último bueno; el snapshot lleva
  `stale_since` y `feed_fetch_error`, y `degraded: true` + `reason: "fallo al
  descargar vehicle_positions de Renfe; ultimo bueno de hace N min"` solo cuando
  los datos superan `STALE_WARNING_SECONDS` (240 s). `generated_at` NO se refresca.
- `boards.json` → `health.vehicle_positions_fetch_failed: true` y
  `health.vehicle_positions_age_seconds` (solo aparecen si falló la descarga).
- Logs `severity=ERROR`: `alert=vehicle_positions_fetch_failed` (una por pasada
  fallida) y `alert=vehicle_positions_stale` (una por invocación, con
  `age_seconds` y `degraded`). Nada se archiva en `archivo/` de las pasadas sin descarga.
- Sin ningún último bueno que conservar: `alert=vehicle_positions_no_last_good`,
  no se publica nada y la ejecución sale con código **4**.
- Si Renfe sigue caído >7 min, el vigilante seguirá avisando de dato viejo: es
  correcto, los datos lo son. Lo que cambia es el diagnóstico y que un timeout
  aislado ya no tumba el tick.

```bash
gcloud logging read 'resource.labels.job_name="cercanias-ingesta" jsonPayload.alert=~"vehicle_positions_"' \
  --limit=20 --project=cercanias-en-hora
```

## Checks
```bash
curl -s "$WEB/snapshot.json" | jq '{generated_at,degraded,reason,stale_since,n:(.vehicles|length)}'
gcloud run jobs executions list --job=cercanias-ingesta --region=europe-southwest1 --limit=5
gcloud scheduler jobs describe cercanias-tick --location=europe-west1
curl -sI -m 20 https://gtfsrt.renfe.com/vehicle_positions.json | head -2
curl -sI -m 20 https://gtfsrt.renfe.com/trip_updates.json | head -2
gcloud logging read 'resource.labels.job_name="cercanias-ingesta" severity>=ERROR' \
  --limit=10 --project=cercanias-en-hora
```

## Fix
```bash
# planificador pausado → reanudar
gcloud scheduler jobs resume cercanias-tick --location=europe-west1
# forzar un tick
gcloud run jobs execute cercanias-ingesta --region=europe-southwest1
# si Renfe cae: esperar; el tick conserva el último bueno (ADR-011) hasta STALE_WARNING_SECONDS
```

## Verify
Nuevo `generated_at` reciente, sin `degraded`, `vehicles.length` > 0 en hora de servicio.

## Rollback
`gcloud scheduler jobs pause cercanias-tick --location=europe-west1` detiene gasto
sin borrar datos; el último snapshot sigue sirviéndose.
