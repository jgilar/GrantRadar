# Despliegue y operación

[← Volver al README](../README.es.md)

Cómo se instala en un servidor, cómo se actualiza y cómo se opera. Para probarlo en local basta con la puesta en marcha del README.

## Requisitos

- Python 3.12+
- `uv` (https://docs.astral.sh/uv/)
- Cuenta SMTP (Gmail con app password recomendado)
- API key Tavily (tier gratis 1k/mes en https://tavily.com)
- Al menos una API key de modelo, de la capa gratuita: Gemini o Groq

## Comandos

```bash
# Inicializa la DB
uv run grant-radar init-db

# Test de email (envía notificación de prueba al destinatario)
uv run grant-radar notify-test

# Crawl aislado, read-only (no persiste, solo imprime)
uv run grant-radar crawl --source bdns
uv run grant-radar crawl --source boe --date 2026-04-15

# Rellena hacia atrás el archivo de sumarios del DOCM. Es lo que permite
# responder «¿qué día se publicó esto?» sin buscar en internet: sin archivo, un
# plazo «15 días hábiles desde su publicación en el DOCM» se cuenta desde el
# alta en BDNS, que va días antes. Un GET por día, secuencial y espaciado; lo ya
# archivado se salta, así que repetirlo no cuesta ni una petición.
uv run grant-radar docm-backfill                      # 180 días hacia atrás
uv run grant-radar docm-backfill --desde 2026-06-01 --hasta 2026-06-30

# Pipeline completo (descubre, pre-filtra, evalúa, persiste, notifica)
uv run grant-radar run-once
uv run grant-radar run-once --no-notify       # solo persistir
uv run grant-radar run-once --dry-run         # ni persiste ni notifica (necesita una clave de modelo)
uv run grant-radar run-once --search          # fuerza el search web (cadencia: GRANT_SEARCH_DAYS)

# Re-evalúa lo que ya está en la DB con el pipeline actual. NUNCA envía correo:
# renderiza a fichero para comparar el antes/después antes de tocar producción.
uv run grant-radar reevaluate --render-before /tmp/antes.txt \
                                  --render-email /tmp/despues.txt

# Servidor con /health y /metrics
uv run grant-radar serve --port 8000
```

## Tests

```bash
uv run pytest tests/ -q          # los tests `llm` quedan fuera por defecto
uv run ruff check src/ tests/

# Golden del gate contra los modelos REALES. Consume cuota free (~12 requests).
# Correrlo siempre que se toque el prompt del gate.
uv run pytest tests/integration/test_gate_golden_live.py -m llm -q
```

La suite se pasa sin conexión: `tests/conftest.py` corta las conexiones salientes, ignora los proxies del entorno y hace fallar al test que intente salir. El estilo y la misma suite se pasan en GitHub Actions en cada push (`.github/workflows/tests.yml`).

## Despliegue en producción (Oracle Cloud, ARM64)

**Destino**: un servidor ARM64 en Oracle Cloud, sin GPU. Modelo de despliegue **canónico: Docker Compose**, gestionado por una systemd unit minimalista que solo ejecuta `docker compose up -d` al boot.

`deploy.sh` detecta el SO y soporta las dos familias: **Debian/Ubuntu** (apt + ufw) y
**Oracle Linux / RHEL** (dnf + firewalld). El servidor de producción usa
Oracle Linux (alias SSH `grant-radar`); Docker CE se instala desde el
repo oficial `linux/centos`.

### Pre-requisitos en el host

- Acceso SSH como usuario con `sudo`.
- Conexión saliente a internet (pull de imágenes + pings al BOE / Tavily).
- (Opcional) Tailscale, para publicar el panel con Funnel (`sudo tailscale funnel --bg 8000`). Su URL va en `GRANT_DASHBOARD_BASE_URL`, y entonces `GRANT_API_TOKEN` es obligatorio: sin contraseña el panel responde 503.

### Deploy en 4 pasos (~5 minutos)

Los YAML con los datos de la entidad y la taxonomía del corpus no están en el
repositorio (git-ignored por RGPD), así que el bootstrap se hace por **rsync desde el PC de dev**,
no por `git clone`:

```bash
# 1. Preparar el directorio canónico (en el server, una vez)
ssh grant-radar 'sudo mkdir -p /opt/grant-radar && sudo chown -R opc:opc /opt/grant-radar'
ssh grant-radar 'sudo dnf -y install rsync'   # las imágenes mínimas de OCI no lo traen

# 2. Subir el código (desde el PC de dev). rsync SÍ copia los YAML git-ignored.
./scripts/sync-to-oracle.sh --no-restart

# 3. Subir secretos (nunca van por rsync)
scp .env grant-radar:/opt/grant-radar/.env
ssh grant-radar 'chmod 600 /opt/grant-radar/.env'

# 4. Deploy idempotente (Docker, swap, firewall, systemd, build, migra DB, levanta)
ssh grant-radar 'cd /opt/grant-radar && sudo bash scripts/deploy.sh'
```

El script `deploy.sh` es idempotente — puedes ejecutarlo otra vez para re-aplicar cambios. Hace todo lo siguiente sin pedirte nada:

1. Instala Docker engine + compose plugin (oficial, repo Docker).
2. Crea swap de 2 GB como red de seguridad, si el servidor no tiene ya.
3. Configura `ufw` con SSH allow + deny incoming. La API queda en `127.0.0.1:8000`; el panel se publica aparte con Tailscale Funnel.
4. Crea los directorios persistentes con permisos correctos.
5. Instala la systemd unit (`grant-radar.service`).
6. Construye la imagen Docker, aplica migraciones SQLite, levanta el stack.
7. Verifica `/health` antes de salir.

### Updates incrementales desde el PC de dev (post-instalación)

Tras la instalación inicial, los cambios al código se despliegan con `scripts/sync-to-oracle.sh` desde tu máquina local. Pre-requisito: alias SSH `grant-radar` en `~/.ssh/config` apuntando al server.

```bash
# cambio en YAML/config (no toca código Python) — sin rebuild
./scripts/sync-to-oracle.sh

# cambio en código Python (src/) — rebuild de la imagen Docker
./scripts/sync-to-oracle.sh --build

# solo subir, no reiniciar (útil para diagnóstico)
./scripts/sync-to-oracle.sh --no-restart
```

El script:
1. Hace `rsync` del repo al server (excluye `data/`, `.env`, `.venv`, caches — los datos del server no se tocan).
2. Si pasas `--build`, lanza `docker compose build app` en remoto.
3. Reinicia `grant-radar.service`.
4. Verifica `/health` antes de salir; falla si el stack queda en `degraded`.

### Sync del corpus desde el PC de la usuaria

Tras el primer arranque hay dos canales activos:

**WebDAV** — para subidas puntuales (acceso vía Tailscale):
- En el servidor está disponible en `http://<IP_TAILSCALE>:8080`.
- En su PC Windows: Explorador → Asignar unidad de red → URL `http://<IP_TAILSCALE>:8080`, usuario `GRANT_WEBDAV_USER`, password generada por `deploy.sh` (visible en logs).
- En macOS: Finder → Conectar al servidor (`Cmd+K`) → mismas credenciales.
- Requisito: Tailscale activo en el PC de la usuaria y añadida a la red.

**Syncthing** — para sync auto (acceso vía Tailscale):
- En el servidor, abre la UI en `http://<IP_TAILSCALE>:8384` desde cualquier dispositivo de la red Tailscale.
- En la primera visita configura una contraseña de admin.
- En el PC de la usuaria: instala Syncthing desde https://syncthing.net/downloads/, arráncalo, copia el Device ID desde su UI web local.
- En la UI del servidor (accedida vía Tailscale), haz clic en "Add Remote Device", pega el Device ID y acepta.
- En el PC de la usuaria, marca su carpeta `Documentos/Solicitudes presentadas` como compartida con el servidor.
- Acepta la carpeta en la UI del servidor, mapéala a `/var/syncthing/Sync` (montado al volumen `corpus_inbox`).
- Modo recomendado: **"Send Only"** desde el PC de la usuaria → "Receive Only" en el servidor. Así el servidor solo lee y nunca puede borrar nada en su PC.
- La sincronización viaja cifrada por la red Tailscale (WireGuard). No se expone ningún puerto al exterior.

Cualquier fichero PDF/DOCX/ODT que llegue al volumen `corpus_inbox` (vía cualquiera de los dos canales) lo detecta `inbox_watcher` con inotify, lo copia a `data/corpus/`, y dispara reindexación FTS5 en segundos.

### Operación

```bash
# Estado del servicio
systemctl status grant-radar

# Logs en vivo (toda la stack)
cd /opt/grant-radar && docker compose logs -f

# Logs de un container concreto
docker compose logs -f app
docker compose logs -f inbox_watcher
docker compose logs -f syncthing

# Health
curl http://127.0.0.1:8000/health

# Test de email
docker compose run --rm app python -m grant_radar.cli notify-test

# Pipeline completo manual
docker compose run --rm app python -m grant_radar.cli run-once

# Restart / stop
systemctl restart grant-radar
systemctl stop grant-radar

# Actualizar: desde el PC de dev, con ./scripts/sync-to-oracle.sh --build
```

### Ejecución periódica — la hace el scheduler, NO cron

El scheduler (APScheduler) arranca dentro de `grant-radar-app`. **No añadas un
cron**: duplicaría cada run y con él el consumo de la cuota de Tavily.

Jobs registrados (`src/grant_radar/scheduler/jobs.py`, timezone Europe/Madrid):

| Job | Cuándo | Qué hace |
|---|---|---|
| `discovery_daily` | 02:30 | `run_once` completo: descubre, filtra, persiste y notifica |
| `tracker_check` | 03:30 | sondea `url_template` de trackers; inerte mientras todas sean `null` |
| `backup_daily` | 04:30 | backup de la DB |
| `pending_retry` | 07:00 | reintenta lo que quedó sin evaluar; si algo encaja, manda un segundo correo |

Comprueba que está vivo con `curl http://127.0.0.1:8000/health` → `scheduler_running: true`.

### Reproducibilidad

- `uv.lock` committeado garantiza versiones idénticas dev/prod.
- `.python-version` pinea Python 3.12 (el `Dockerfile` también).
- `Dockerfile` usa `uv sync --frozen --no-dev`: instala exactamente lo que fija `uv.lock`.
- La imagen base es `python:3.12-slim-bookworm`, que existe para arm64.
