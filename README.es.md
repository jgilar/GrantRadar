# GrantRadar

[English](./README.md) · **Español**

Sistema para una técnica de captación de fondos de una ONG española. Detecta nuevas convocatorias de subvenciones, decide cuáles son realmente solicitables, almacena el histórico y notifica por email.

Está hecho para una entidad de Castilla-La Mancha.

> **Estado:** en producción, corre cada noche. La redacción de borradores es experimental: está escrita y probada solo con un modelo simulado, nunca se ha usado en producción y está apagada. Ver [AGENTS.md](./AGENTS.md) para el encargo original.

## Arquitectura del descubrimiento

Tres flujos según la **naturaleza** de cada fuente, y un evaluador único que decide:

```mermaid
flowchart LR
  A["BDNS<br/>registro oficial"] --> P
  B["BOE y DOCM<br/>diarios estatal y autonómico"] --> P
  C["Watchers<br/>fundaciones privadas"] --> P
  D["Búsqueda web<br/>convocantes nuevos"] --> P
  P["Pre-filtro<br/>reglas, sin LLM"] --> G["Gate LLM<br/>veredictos en lotes"]
  G --> DL["Cálculo<br/>de plazos"]
  DL --> DB[("SQLite")]
  DB --> E["Correo diario"]
  DB --> W["Panel web"]
  W -- "aceptar, descartar, corregir fecha" --> DB
```

**Por qué así.** BDNS es un registro, no una web: por ley toda subvención estatal, autonómica y
local pasa por él con campos estructurados, así que el territorio, el tipo de beneficiario y el
plazo se resuelven consultando el API, no adivinando. Los financiadores privados no publican en
ningún boletín, pero su página de convocatorias cambia poco: vigilarla por hash cuesta una
petición HTTP y cero LLM. Y la búsqueda web solo aporta algo donde las otras dos no llegan —
encontrar convocantes que aún no conocemos—. La cadencia se elige con `GRANT_SEARCH_DAYS`.

**Los watchers se verifican solos.** La URL de `watchers.yaml` es una semilla: las convocatorias
cambian de dirección entre ediciones. Cuando un watcher falla dos runs seguidos, o lleva más de
200 días sin que cambie una coma, deja de fiarse de su URL y se re-localiza con una búsqueda
acotada a su propio dominio; los candidatos pasan por el gate como cualquier otra oportunidad y
la URL efectiva queda en `watcher_state.resolved_url`. Un watcher roto se nota, no enmudece.

**El gate.** El pre-filtro descarta sin coste lo que es objetivamente descartable (redes
sociales, material de años pasados, dominios oficiales de otras comunidades, temas fuera de
perfil). Lo que sobrevive se evalúa **siempre en lotes** de 6-18 items por llamada, nunca uno
por request: la cuota free limita las requests al día, y el tamaño del lote lo marca el tope de
tokens por minuto de cada proveedor. Cada item recibe un veredicto
estructurado (`gate/schema.py::GateVerdict`) y solo se notifica lo que es convocatoria abierta
**y** elegible para entidades sin ánimo de lucro **y** del territorio **y** con plazo vigente.
Las noticias que mencionan ayudas van a una sección aparte de "pistas". Los casos frontera se
vuelven a preguntar de uno en uno con un prompt distinto, más profundo.

La cascada de modelos se declara en `config/gate.yaml` (Gemini Flash-Lite → Groq → Gemma →
modelo autoalojado). Apuntar a un modelo propio es cambiar ese YAML, no el código. Si fallan
todas las patas se registra como error y el correo sale igualmente con lo verificado contra
BDNS, bajo un aviso visible: un fallo de cuota no puede traducirse en silencio.

## Mantenimiento

Una revisión de los resultados nocturnos en diciembre de 2026 encontró tres problemas, cada uno arreglado con tests que lo reproducen:

- **La cascada de modelos fallaba casi todas las noches.** El proveedor había retirado el modelo de reserva, y los lotes pensados para el modelo principal no cabían en los demás. Ahora se elige quién contesta antes de cortar el lote, y cada tipo de error tiene su respuesta: reintentar, partir el lote, aparcar el proveedor o descartarlo.
- **Las convocatorias sin evaluar no se volvían a mirar.** Ahora se reintentan esa misma mañana y la noche siguiente, y el correo dice cuántas quedan pendientes.
- **Había plazos equivocados.** El registro a veces reparte el plazo en dos casillas y solo se leía una, y las fechas aproximadas no se revisaban nunca. Ahora se leen las dos y las aproximadas se revisan cada noche.

Hecho con asistentes de IA para programar. Yo pongo los requisitos, decido qué se cambia y compruebo el resultado con los tests y en el sistema en marcha.

## Pre-requisitos

- Python 3.12+
- `uv` (https://docs.astral.sh/uv/)
- Cuenta SMTP (Gmail con app password recomendado)
- API key Tavily (tier gratis 1k/mes en https://tavily.com)
- Al menos una API key de modelo, de la capa gratuita: Gemini o Groq

## Setup

```bash
git clone https://github.com/jgilar/GrantRadar.git && cd GrantRadar
cp .env.example .env
cp src/grant_radar/config/ong_profile.example.yaml src/grant_radar/config/ong_profile.yaml
cp src/grant_radar/config/tracker.example.yaml src/grant_radar/config/tracker.yaml
cp src/grant_radar/config/sources.example.yaml src/grant_radar/config/sources.yaml
# Edita .env: GRANT_SMTP_*, GRANT_NOTIFY_TO, GRANT_TAVILY_API_KEY y una clave de
# modelo (GRANT_GEMINI_API_KEY o GRANT_GROQ_API_KEY)
uv sync --extra dev
uv run grant-radar init-db
```

Los tres YAML copiados no se versionan, porque dicen a qué se dedica la entidad: su perfil (`ong_profile.yaml`: temas, ámbito territorial, rango de importes, exclusiones), las convocatorias que pide cada año (`tracker.yaml`) y sus búsquedas web (`sources.yaml`). Los ejemplos son de una entidad inventada.

## Comandos disponibles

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

## Estructura

```
src/grant_radar/
├── cli.py                 # entrypoint typer
├── orchestrator.py        # discover → pre-filtro → gate → store → notify
├── config/                # settings + YAML (perfil ONG, fuentes, watchers, cascada del gate)
├── crawler/               # BDNS + BOE + DOCM + watchers + Tavily + dedupe + filtro ONG
├── gate/                  # contrato del veredicto, pre-filtro y evaluador en lotes
├── enrichment/            # cascada de providers LLM (agnóstica al proveedor)
├── deadline/              # plazos: registro, diario oficial, bases y respaldo LLM
├── recurrence/, tracker/  # convocatorias que se repiten cada año
├── corpus/, drafter/, starter/  # memorias previas y borradores (experimental, apagado)
├── storage/               # SQLite WAL + migrations + repos
├── scheduler/             # tareas nocturnas (APScheduler)
├── api/                   # panel web (FastAPI + htmx)
├── notifier/              # SMTP + plantillas jinja2
└── observability/         # logging structlog + metrics + health
```

## RGPD

Diseño *local-first* desde el primer milestone:
- El corpus de memorias previas no sale de la máquina.
- Las queries a Tavily son **plantillas YAML genéricas** — nunca construidas desde el contenido del corpus. Test en `tests/unit/test_rgpd_invariant.py` lo verifica.
- Lo que sí sale: cada petición a los proveedores de modelos lleva un perfil de la entidad sin su nombre (ámbito, temas y rango de importes) junto a los datos públicos de cada convocatoria. El mismo test comprueba que ni el nombre ni el CIF van en ese perfil.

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

## Alcance

Se escribió para una sola comunidad autónoma y solo se ha usado en ella. Las fuentes nacionales (BDNS y BOE), la cascada de modelos, el correo y el panel no dependen de ella, y el perfil de la entidad, las búsquedas y las fundaciones que se vigilan se cambian en los YAML. El rastreador del diario autonómico y los festivos autonómicos con los que se cuentan los días hábiles están en el código, así que otra comunidad obliga a tocarlo.

## Licencia

[MIT](./LICENSE).
