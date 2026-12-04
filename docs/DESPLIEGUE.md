# Despliegue

## GCP — en producción

| Recurso | Valor |
|---|---|
| Proyecto | `cercanias-en-hora` |
| Web + snapshot | `gs://cercanias-madrid-rt-web` (público) |
| URL | https://storage.googleapis.com/cercanias-madrid-rt-web/index.html |
| Ingesta | Cloud Run job `cercanias-ingesta` (`europe-southwest1`) |
| Planificador | Cloud Scheduler `cercanias-tick`, `* * * * *` (`europe-west1`) |
| Horarios | Cloud Run job `cercanias-horarios` (`europe-southwest1`), misma imagen |
| Planificador horarios | Cloud Scheduler `cercanias-horarios-nightly`, `17 5 * * *` Europe/Madrid (`europe-west1`) |
| Presupuesto | 10 EUR con avisos al 50 %, 90 % y 100 % |

### Por qué el planificador está en otra región

Cloud Scheduler **no existe en `europe-southwest1`** (Madrid). El job vive en
Madrid, cerca del origen de datos, y el planificador en `europe-west1` lo invoca
por HTTP. No es un despiste: es la única combinación posible hoy.

### Flujo

```
Cloud Scheduler (cada minuto)
   -> Cloud Run job: 3 pasadas separadas 20 s (C-7)
        -> sondea vehicle_positions y trip_updates
        -> evalúa invariantes de negocio (WP-1)
        -> publica snapshot.json en el bucket
        -> notifica por Telegram si procede, con enfriamiento persistido
   -> index.html (estático) lee snapshot.json cada 30 s
```

La posición del usuario **no interviene**: el navegador calcula las estaciones
cercanas con el catálogo local. La ruta de lectura es un fichero estático, así
que el coste no crece con el número de usuarios (C-7).

### Cachés

| Objeto | `max-age` | Motivo |
|---|---|---|
| `snapshot.json` | 30 s | Se regenera cada minuto; 30 s permite cachear sin servir datos de dos generaciones |
| `estaciones.json` | 1 h | Cambia unas pocas veces al año |
| `index.html` | 60 s | Permite corregir la app sin esperar un día |

### Compresión

`snapshot.json`, `boards.json`, `horarios/*.json` y `ops/inbox.json` se suben
comprimidos (`Content-Encoding: gzip`, `Content-Type: application/json`).
Cloud Storage los sirve comprimidos a quien manda `Accept-Encoding: gzip`
(navegadores; `fetch` + `r.json()` lo descomprime solo) y descomprimidos al
resto (`curl` sin `--compressed`, `jq`...). Los lectores Python
(`GcsSnapshotPublisher.read`) devuelven siempre JSON en claro y aceptan objetos
viejos sin comprimir. **Nunca** añadir `no-transform` al `Cache-Control` de
estos objetos (por eso no se usa `gcloud storage cp --gzip-local`, que lo pone):
los clientes sin gzip recibirían bytes comprimidos. `estaciones.json` e
`index.html` se suben a mano y siguen en claro.

## Telegram en la nube

El token **no está en el repositorio ni en la configuración del job**. Para
activarlo, desde una shell que tenga la variable:

```bash
printf '%s' "$TELEGRAM_BOT_TOKEN" | gcloud secrets create telegram-bot-token \
  --project cercanias-en-hora --data-file=- --replication-policy=automatic

gcloud run jobs update cercanias-ingesta \
  --region europe-southwest1 --project cercanias-en-hora \
  --set-secrets "TELEGRAM_BOT_TOKEN=telegram-bot-token:latest" \
  --update-env-vars "TELEGRAM_CHAT_ID=@cercanias_madrid_rt"
```

Sin el secreto, el job funciona igual y Telegram queda en `dry-run`: publica el
snapshot y registra lo que habría enviado. Los lectores importan más que los
suscriptores, así que un fallo de notificación nunca invalida el snapshot ya
publicado.

## Operación

```bash
# forzar una ejecución
gcloud run jobs execute cercanias-ingesta --region europe-southwest1

# ver ejecuciones
gcloud run jobs executions list --job cercanias-ingesta --region europe-southwest1

# logs de la última
gcloud run jobs executions logs read <EXECUTION_ID> --region europe-southwest1

# parar el gasto sin borrar nada
gcloud scheduler jobs pause cercanias-tick --location europe-west1
```

### Desplegar cambios

```bash
# app web / catálogo
gcloud storage cp apps/web/index.html gs://cercanias-madrid-rt-web/index.html \
  --cache-control="public, max-age=60" --content-type="text/html"

# ingesta
gcloud run jobs deploy cercanias-ingesta --source . --region europe-southwest1
```

## Horarios: regeneración nocturna

Los tablones dependen de `horarios/<servicio>.json` en el bucket web, un fichero
por día de servicio (`1085X`, `1086J`…; el índice rota a diario, ADR-012). El
GTFS estático de Renfe sólo publica **~30 días por delante**, así que los
horarios hay que regenerarlos continuamente. En agosto de 2026 se subieron a
mano una vez, caducaron hacia el 29/08 y los tablones salieron vacíos durante
semanas sin que el job fallara.

Desde el 14/10/2026 lo hace un job nocturno con la **misma imagen** que la
ingesta:

```bash
# job (descarga el GTFS de ssl.renfe.com y publica horarios/*.json)
gcloud run jobs deploy cercanias-horarios \
  --image <MISMA_IMAGEN_QUE_cercanias-ingesta> \
  --region europe-southwest1 --project cercanias-en-hora \
  --command uv --args run,--frozen,--no-sync,regenerate-schedules \
  --set-env-vars SNAPSHOT_BUCKET_GCS=cercanias-madrid-rt-web \
  --memory 1Gi --task-timeout 600s --max-retries 1

# planificador: 05:17 hora de Madrid, tras la actualización de Renfe (~04:08)
gcloud scheduler jobs create http cercanias-horarios-nightly \
  --location europe-west1 --project cercanias-en-hora \
  --schedule "17 5 * * *" --time-zone "Europe/Madrid" \
  --http-method POST \
  --uri "https://run.googleapis.com/v2/projects/cercanias-en-hora/locations/europe-southwest1/jobs/cercanias-horarios:run" \
  --oauth-service-account-email <SA_CON_roles/run.invoker>

# ejecutar a mano / ver resultado
gcloud run jobs execute cercanias-horarios --region europe-southwest1 --wait
gcloud run jobs executions list --job cercanias-horarios --region europe-southwest1
```

La cuenta de servicio del job necesita escribir objetos en el bucket web. La de
`cercanias-ingesta` necesita además **listar** (`storage.objects.list`) para
calcular `health.schedule_days_left`; sin ese permiso el campo sale `null` y no
falla nada.

### Presupuesto de tiempo del tick

Cada invocación hace 3 pasadas con ~20 s entre ellas. Los GET a Renfe usan
timeout 15 s (posiciones) y 30 s (trip updates). Hay hasta 2 reintentos ante
5xx y errores de conexión. Ante timeout, **posiciones reintenta una sola vez**
(1 s de espera; `DEFAULT_TIMEOUT_RETRIES` en `gtfs_rt_client.py`) y trip updates
no reintenta. Peor caso por invocación: 3×((15+1+15)+30) + 2×20 s ≈ 223 s, por
debajo de 300 s. Si posiciones sigue sin responder, la pasada no tiene datos y se
conserva el último bueno (ADR-011, RB-002); no cae el job. Mantener
`--task-timeout` de `cercanias-ingesta` en **≥ 300 s** (600 s da margen).

### Señales de fallo

- `regenerate-schedules` termina con **código 2** y una línea `severity=ERROR`
  si salen menos de `MIN_SERVICE_DAYS` (25) días: publica lo que hay, pero la
  ejecución queda marcada como fallida.
- `cloud-tick` escribe líneas JSON `severity=ERROR` con `alert=schedule_missing`
  o `alert=no_departures`, y `boards.json` lleva un bloque `health`
  (`schedule_missing`, `schedule_days_left`, `no_departures`). Sigue saliendo con
  0 a propósito: el snapshot ya se ha publicado y marcar la ejecución como fallida
  cada minuto sólo añadiría reintentos inútiles; la alerta va por logs.

Alerta recomendada (Cloud Monitoring, política basada en logs):

```
resource.type="cloud_run_job"
resource.labels.job_name=("cercanias-ingesta" OR "cercanias-horarios")
severity>=ERROR
```

## Bot de operaciones por Telegram

Job `cercanias-telegram-ops` (misma imagen) que cada minuto lee los mensajes del
bot de ops y responde con comandos de guion (`estado`, `horarios`, `regenerar`,
`ayuda`). Detalle, privacidad del buzón y fallos: [RB-005](runbooks/RB-005-telegram-ops-bot.md).

Desde la PR del webhook, el bot puede entrar por `POST /telegram/ops-webhook`
de `cercanias-api` (misma lógica) y el planificador queda en pausa: ver
«Modo webhook» y «Paso a webhook» en RB-005 (pasos, comprobaciones y rollback).
Los pasos de abajo siguen valiendo para el sondeo, que es el rollback.

> **Privacidad:** los mensajes no reconocidos se guardan en
> `gs://cercanias-madrid-rt-web/ops/inbox.json`, bucket **público**, porque
> Wall-E lo lee sin credenciales. Solo `ts`, `update_id` y `text` (sin chat_id ni
> nombre), últimos 20. El texto lo puede leer cualquiera.

```bash
# 1. secreto (desde una shell con la variable; el token no va al repo)
printf '%s' "$TELEGRAM_OPS_BOT_TOKEN" | gcloud secrets create telegram-ops-bot-token \
  --project cercanias-en-hora --data-file=- --replication-policy=automatic
gcloud secrets add-iam-policy-binding telegram-ops-bot-token --project cercanias-en-hora \
  --member serviceAccount:549278575802-compute@developer.gserviceaccount.com \
  --role roles/secretmanager.secretAccessor

# 2. getUpdates no funciona con webhook activo (HTTP 409): quitarlo una vez
curl -s "https://api.telegram.org/bot$TELEGRAM_OPS_BOT_TOKEN/deleteWebhook"

# 3. job
gcloud run jobs deploy cercanias-telegram-ops \
  --image <MISMA_IMAGEN_QUE_cercanias-ingesta> \
  --region europe-southwest1 --project cercanias-en-hora \
  --service-account 549278575802-compute@developer.gserviceaccount.com \
  --command uv --args run,--frozen,--no-sync,telegram-ops-poll \
  --set-secrets "TELEGRAM_OPS_BOT_TOKEN=telegram-ops-bot-token:latest" \
  --set-env-vars "ALLOWED_CHAT_IDS=5830900654,SNAPSHOT_BUCKET_GCS=cercanias-madrid-rt-web,PRIVATE_BUCKET=cercanias-madrid-rt-privado" \
  --memory 512Mi --task-timeout 60s --max-retries 0

# 4. planificador cada minuto
gcloud scheduler jobs create http cercanias-telegram-ops-tick \
  --location europe-west1 --project cercanias-en-hora \
  --schedule "* * * * *" --time-zone "Europe/Madrid" \
  --http-method POST \
  --uri "https://run.googleapis.com/v2/projects/cercanias-en-hora/locations/europe-southwest1/jobs/cercanias-telegram-ops:run" \
  --oauth-service-account-email 549278575802-compute@developer.gserviceaccount.com

# probar a mano
gcloud run jobs execute cercanias-telegram-ops --region europe-southwest1 --wait
```

La SA necesita leer y escribir objetos en ambos buckets y listar
`horarios/` en el web (igual que la ingesta), y `roles/run.invoker` para el
planificador. `--max-retries 0`: un reintento duplicaría respuestas; el minuto
siguiente ya recoge lo pendiente.

## Coste esperado

Todo escala a cero salvo el almacenamiento, que son unos pocos cientos de KB.
Con ~1.440 invocaciones al día de menos de 90 s y 512 MiB, la ingesta cae dentro
o muy cerca del nivel gratuito de Cloud Run. El presupuesto de 10 EUR con avisos
está para enterarse si esa suposición falla, no porque se espere gastarlo.

**No hay balanceador HTTPS ni Cloud CDN.** §16.2 avisa de que introducen un coste
fijo mensual; servir directo desde el bucket lo evita. El precio es que no hay
dominio propio ni CDN de borde, cosa que no hace falta para probar.

## AWS — pendiente

No desplegado. La imagen y los adaptadores ya son portables: `S3SnapshotPublisher`
existe y se selecciona con `SNAPSHOT_BUCKET_S3`, así que el mismo contenedor vale.
Falta el Terraform (Lambda OCI, EventBridge Scheduler, S3, CloudFront, Secrets
Manager, presupuesto) y la comparativa de rendimiento.

**Aviso pendiente:** la cuenta de AWS sigue usando credenciales de root. El plan
acordado es que el primer `terraform apply` cree un usuario IAM `cercanias-deploy`
con alcance acotado para que los siguientes no necesiten root.

## Limitaciones conocidas de esta primera versión

- **El rumbo no sobrevive a la invocación.** Con 3 pasadas hay 2 oportunidades de
  calcularlo, pero al arrancar en frío cada minuto la cadena se reinicia. Es el
  riesgo R-3; lo correcto es un estado externo (WP-3).
- **El sentido sólo es seguro** para los trenes cuya próxima parada es la estación
  consultada. Para el resto la interfaz dice «sentido no confirmado» en vez de
  adivinar.
- **No hay hora estimada de llegada.** Requiere `stop_times.txt` y propagación del
  retraso (R-5).
- **El catálogo tiene 51 estaciones**, las observadas en una captura, no la red
  completa (R-7).
