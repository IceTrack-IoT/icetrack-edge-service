# IceTrack Edge Service

Servicio local que recibe telemetría del ESP32, la guarda en SQLite y la sincroniza
con el backend de IceTrack cuando está habilitada la conexión cloud.

## Ejecutar en desarrollo

```powershell
cd D:\IoT-Code\icetrack-edge-service
.\.venv\Scripts\python.exe app.py
```

La configuración de desarrollo se encuentra en `.env.development`. El servicio se
inicia, por defecto, en `http://127.0.0.1:5000`.

### Desarrollo sin backend central

Con `SEED_EDGE_DEVICE=true`, además del dispositivo, el Edge crea una configuración
local (versión `0`) cuando todavía no ha descargado ninguna de la nube. Así evalúa
umbrales y autoriza comandos técnicos sin `CLOUD_API_BASE_URL`. La primera
configuración descargada de la nube la reemplaza.

| Variable | Por defecto | Uso |
| --- | --- | --- |
| `EDGE_SEED_MIN_CELSIUS` / `EDGE_SEED_MAX_CELSIUS` | `2` / `8` | Rango del equipo. |
| `EDGE_SEED_SUSTAINED_MINUTES` | `2` | Minutos fuera de rango para abrir la excursión. |
| `EDGE_SEED_TECHNICIAN_GRANT` | vacío | Grant local de técnico (en desarrollo: `local-development-technician-grant`). |
| `EDGE_SEED_DOOR_LIGHT_THRESHOLD_PERCENT` | `30` | Nivel de luz (1–100 %) a partir del cual la puerta se considera abierta; se calibra con el sensor real. |

La configuración sembrada se reescribe en cada arranque mientras siga siendo la versión `0`,
así que un umbral recalibrado se aplica con solo reiniciar el servicio. Una configuración
descargada de la nube nunca se sobrescribe.

La política de puerta (umbral de luz 30 %, alerta a los 3 min, debounce de 5 s) y el
desfase de calibración (0 °C) usan sus valores por defecto hasta que la nube envíe
`door_open_light_threshold_percent`, `door_open_alert_minutes`,
`light_debounce_seconds` y `calibration_offset_celsius` en `/api/v1/devices/me/config`.

### Conectar el ESP32

- **Wokwi a través de un túnel de Cloudflare**: `cloudflared tunnel --url http://localhost:5000`
  y usa la URL `https://<nombre>.trycloudflare.com` en el `Provisioning.h` del firmware.
- **ESP32 físico en la red local**: cambia `HOST=0.0.0.0`, permite el puerto 5000 en el
  firewall y usa `http://<IP LAN de esta PC>:5000` en el firmware.

## Ejecutar en modo producción (local, con Docker)

El modo producción usa gunicorn, que no funciona en Windows, y `app.py` solo arranca el
servidor de Flask en desarrollo; por eso en una PC Windows se ejecuta con Docker:

1. Empareja el dispositivo en la web y copia su clave `it_dev_...` (se muestra una sola vez).
2. Crea el archivo de configuración, ignorado por git:

   ```powershell
   Copy-Item .env.production.example .env.docker
   ```

3. En `.env.docker` completa `EDGE_DEVICE_API_KEY` con esa clave y revisa
   `EDGE_DEVICE_UID` (el mismo `DEVICE_ID` del firmware). Ya apunta al backend de
   producción con `SYNC_ENABLED=true`.
4. `docker compose up --build -d` y sigue el log con `docker compose logs -f`.

En producción no se siembra nada: el ESP32 se registra con `EDGE_DEVICE_UID` y
`EDGE_DEVICE_API_KEY` al arrancar, y el umbral, la política de puerta, la calibración y los
grants llegan de la nube en la primera sincronización. Si la clave se rota en la web,
reemplázala en `.env.docker` y en el firmware y ejecuta `docker compose up -d`: la clave
anterior deja de aceptarse.

La telemetría y los eventos se envían cada `SYNC_INTERVAL_SECONDS` (10 s). Entre esos envíos,
la configuración (umbral, política, calibración y grants) se consulta sola cada
`CONFIG_POLL_INTERVAL_SECONDS` (opcional, 5 s por defecto, nunca más que
`SYNC_INTERVAL_SECONDS`). La consulta envía `If-None-Match` con la versión en caché, así que
mientras no cambie nada la nube responde `304` sin cuerpo. Un umbral cambiado en la web llega
al Edge en unos 5 s más la duración de la consulta.

En cada consulta el Edge además:

- Recoge las órdenes que las apps dieron por la nube (`GET /api/v1/devices/me/commands`):
  mantenimiento, silenciar el zumbador y prueba de señal. Las aplica una sola vez por
  `command_uid` y responde con el estado resultante; el ESP32 las recibe con su siguiente lectura.
  El técnico y el dueño ya no necesitan estar en la red del local.
- Avisa `DEVICE_LINK_LOST` cuando el ESP32 no entrega lecturas durante
  `missed_sync_windows_for_offline` lecturas seguidas (unos 30 s); la nube marca el equipo
  desconectado al instante. La siguiente lectura lo devuelve a la normalidad.

Si ya tienes un `.env.docker`, actualiza en él `SYNC_INTERVAL_SECONDS=10` y
`CONFIG_POLL_INTERVAL_SECONDS=5`.

## Ejecutar con Docker

Esto permite instalar el Edge Service en otra laptop, mini-PC o Raspberry Pi que
esté en la misma red local que el ESP32.

1. Instala Docker Desktop (Windows/macOS) o Docker Engine (Linux/Raspberry Pi).
2. Copia la plantilla y configura una clave distinta para esa instalación:

   ```powershell
   Copy-Item .env.docker.example .env.docker
   ```

3. Edita `.env.docker` y reemplaza `EDGE_DEVICE_API_KEY` por una clave larga y
   secreta.
4. Construye e inicia el servicio:

   ```powershell
   docker compose up --build -d
   ```

5. Comprueba el estado con `http://localhost:5000/api/v1/status` o abre Swagger
   en `http://localhost:5000/docs/swagger`.

Docker conserva SQLite en el volumen `icetrack_edge_data`; reiniciar o actualizar
el contenedor no elimina la telemetría pendiente. Para detenerlo sin borrar datos:

```powershell
docker compose down
```

Desde el ESP32 no se utiliza `localhost`: configura como destino la dirección IP
local de la computadora/Raspberry Pi que ejecuta Docker, por ejemplo
`http://192.168.1.50:5000`.

La plantilla Docker es una configuración inicial para demostraciones porque crea
el dispositivo indicado en `EDGE_DEVICE_UID`. Antes de producción se deberá usar
un mecanismo de aprovisionamiento seguro y desactivar `SEED_EDGE_DEVICE`.

## Documentación interactiva

Con el servicio ejecutándose, abre:

- Swagger UI: `http://127.0.0.1:5000/docs/swagger`
- Especificación OpenAPI JSON: `http://127.0.0.1:5000/docs/openapi.json`

Para los endpoints locales protegidos, pulsa **Authorize**, ingresa únicamente el
valor de la clave del dispositivo (en desarrollo: `local-development-only-key`) y
confirma. Swagger enviará el header `X-Device-Key` en las solicitudes correspondientes.

## Endpoints principales

| Método | Ruta | Uso |
| --- | --- | --- |
| `GET` | `/api/v1/status` | Verifica que el servicio esté disponible. |
| `POST` | `/api/v1/iam/authentications` | Autentica localmente al ESP32. |
| `POST` | `/edge/api/v1/readings` | Guarda una lectura del contrato actual del ESP32. |
| `POST` | `/edge/api/v1/button-events` | Activa o cierra el modo mantenimiento mediante pulsación larga. |
| `POST` | `/edge/api/v1/maintenance` | Activa o cierra mantenimiento desde la aplicación técnica; requiere `X-Edge-Grant`. |
| `POST` | `/edge/api/v1/buzzer/mute` | Silencia o restaura el buzzer; requiere `X-Edge-Grant`. |
| `POST` | `/edge/api/v1/signal-tests` | Solicita una prueba de señal al ESP32; requiere `X-Edge-Grant`. |
| `GET` | `/edge/api/v1/devices/status` | Estado local de los dispositivos del grant (`?deviceId=` opcional); requiere `X-Edge-Grant`. 401 sin grant o inválido, 403 si es de otro equipo. |
| `GET` | `/api/v1/synchronization/status` | Consulta el estado de la cola local. |
| `POST` | `/api/v1/synchronization/attempts` | Ejecuta un intento manual de sincronización. |

No uses la clave de desarrollo fuera de tu entorno local. Para producción, define
las variables reales en el entorno de despliegue y conserva `SEED_EDGE_DEVICE=false`.

Los comandos técnicos son idempotentes: el cliente debe enviar un `commandUid`
único y reutilizarlo solamente al reintentar exactamente la misma solicitud. El
Edge valida `X-Edge-Grant` contra los hashes y fechas de expiración descargados
desde el backend central. Por ello, el Edge debe haberse sincronizado al menos
una vez antes de aceptar un comando técnico sin conexión a Internet.

## Evaluación local de cada lectura

Cada lectura aceptada se evalúa en el Edge, sin depender de Internet, y los cambios se
encolan en la Outbox para la nube:

| Evaluación | Regla | Eventos |
| --- | --- | --- |
| Excursión térmica | Temperatura calibrada fuera de rango durante `sustained_excursion_minutes`; cierre dentro del margen de histéresis el mismo tiempo. Si el propietario cambia el rango y la temperatura ya queda dentro del nuevo, la excursión abierta se cierra con la siguiente lectura; si la deja fuera, la excursión se abre con la siguiente lectura, sin esperar el tiempo sostenido. Las lecturas con `sensorValid=false` no se evalúan. | `THERMAL_EXCURSION_DETECTED`, `THERMAL_EXCURSION_NORMALIZED` |
| Mantenimiento | Ventana única por equipo (BUTTON 30 min, APP 2 h, máximo 3 del botón en 24 h). Una ventana del botón se cancela si la temperatura se aleja 5 °C más de lo que estaba al pulsar, de modo que una ventana abierta en plena excursión no se cancela sola. Las lecturas recibidas durante la ventana quedan marcadas. | `MAINTENANCE_WINDOW_STARTED`, `MAINTENANCE_WINDOW_ENDED`, `MAINTENANCE_BUTTON_LIMIT_REACHED` |
| Falla del sensor | 3 lecturas inválidas seguidas (`INVALID_READINGS`) o el mismo valor durante 180 lecturas mientras cambian la luz o la presencia (`FROZEN_VALUE`); se resuelve con 3 lecturas válidas. | `SENSOR_FAULT_DETECTED`, `SENSOR_FAULT_CLEARED` |
| Puerta | Luz sobre el umbral durante el debounce: apertura. Se informa si hubo presencia (`null` si el PIR no estuvo disponible) y si ocurrió durante mantenimiento. | `DOOR_OPENED`, `DOOR_OPEN_LIMIT_EXCEEDED`, `DOOR_CLOSED` |

La lectura original se conserva junto a la temperatura calibrada (`calibrated_temperature`)
y la versión de configuración aplicada en `telemetry_samples`.

## Pruebas

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests
```
