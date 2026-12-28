# AGENTS.md

project_name: grant-radar
agent_name: GrantRadar
primary_language: python
deploy_target: mono
complexity_default: HIGH
force_cloud_only: false
files_analyzed: n/a (prompt-only)

## operational_contract
- runtime_entrypoint: langgraph_runtime.py:main
- run_task_contract: langgraph_runtime.py:run_task
- compile_mode: standalone_scaffold
- safety_profile: fail_closed

## operation
- local_run: AMO_TASK="health-check" python langgraph_runtime.py
- build: `cp .env.example .env && uv sync`
- docker_run: docker compose up --build
- expected_output: agent specific (see Original prompt below).

## Original prompt

> El encargo con el que empezó el proyecto, sin los detalles del servidor. Se
> conserva como contexto: varias piezas se resolvieron después de otra forma.

```
Sistema agéntico "GrantRadar" para asistir a una técnica de captación de fondos de una ONG en España. Objetivo: detectar nuevas convocatorias de subvenciones públicas y privadas dirigidas a ONGs, anticipar la apertura de plazos de convocatorias ya conocidas, y producir un borrador de la documentación de solicitud lo más completo posible, listo para revisión humana en cuanto se abra el plazo.

CONTEXTO DE NEGOCIO
- Usuaria única: una persona, no multi-tenant.
- La ONG tiene un corpus de ~varios cientos de memorias y solicitudes presentadas en años anteriores (PDF, DOCX, ODT). Ese corpus es la fuente principal de "estilo" y de párrafos reutilizables (misión, equipo, trayectoria, proyectos, presupuestos tipo).
- Los datos personales de beneficiarios y de la organización son confidenciales (RGPD). Ningún dato del corpus puede salir de la máquina hacia APIs externas. Las búsquedas web solo envían queries genéricas, nunca contenido del corpus.

DESPLIEGUE
- Target inicial: Oracle Cloud, instancia única ARM64, sin GPU. Linux.
- Sin Docker compose multi-host: todo en la misma máquina. Compose local aceptable para aislar servicios (LLM, vector DB, scheduler, API). Preferible mono-proceso si simplifica.
- Migración futura prevista a un servidor dedicado con GPU; el diseño debe permitir cambiar el backend del LLM (de llama.cpp local a vLLM/Ollama o incluso una API privada) sin reescribir la lógica agéntica.

COMPONENTES

1. Crawler/Discovery agent
   - Fuentes:
     a) Búsqueda web vía API de Perplexity (configurable, otra alternativa: Tavily o Brave Search API). Queries periódicas tipo "convocatoria subvención ONG [temática] 2026", "ayudas tercer sector [comunidad autónoma]".
     b) BOE: scraping del sumario diario filtrado por palabras clave (subvenciones, ayudas, ONG, tercer sector, infancia, etc.).
     c) BORME y boletines autonómicos relevantes (configurables vía YAML).
     d) RSS y páginas de fundaciones privadas conocidas (lista en YAML).
   - Frecuencia: 1 vez al día por defecto, configurable. Cron/APScheduler.
   - Deduplicación: SQLite con hash de URL + título normalizado.

2. Tracker de convocatorias conocidas
   - YAML/SQLite con convocatorias recurrentes (nombre, organismo, mes histórico de apertura, URL de la convocatoria del año pasado).
   - Cada día comprueba si la URL del año en curso ya está publicada (heurística: misma URL con año actual, o búsqueda dirigida en la web del organismo).
   - Cuando detecta apertura inminente (ventana configurable, ej. 7 días antes según histórico) o publicación, dispara el flujo de drafting con antelación.

3. Vector store del corpus histórico
   - Qdrant embebido o Chroma persistente en disco.
   - Ingesta inicial: parsea PDFs/DOCX (pypdf, python-docx, unstructured con backend ligero), trocea por secciones detectadas (memoria de actividades, justificación técnica, presupuesto, datos de la entidad, equipo, etc.) y embebe.
   - Embeddings: bge-m3 o multilingual-e5-large en CPU, vía sentence-transformers o llama.cpp embeddings.
   - Metadatos por chunk: año, convocatoria origen, tipo de sección, organismo, importe solicitado.

4. LLM local
   - llama.cpp server (ARM-NEON optimizado) sirviendo Qwen2.5-7B-Instruct Q4_K_M por defecto, con fallback configurable a Llama-3.1-8B-Instruct.
   - Endpoint OpenAI-compatible interno; el resto del sistema habla con él vía cliente OpenAI.
   - Prompt-cache habilitado para reutilizar el system prompt + ficha de la ONG entre drafts del mismo día.
   - Backend swappable: un único módulo `llm_client.py` que exponga `chat(messages, **kwargs)` y permita cambiar a Ollama, vLLM o API externa cambiando una variable de entorno.

5. Drafter agent
   - Recibe: ficha estructurada de la convocatoria (organismo, importe máx., líneas elegibles, plazos, requisitos específicos detectados por extracción del PDF de la convocatoria).
   - Pasos:
     a) Recupera del vector store los párrafos más relevantes de memorias anteriores para CADA sección estándar (entidad, misión, proyecto propuesto, justificación, presupuesto, equipo, impacto).
     b) Pide al LLM, sección por sección, que ensamble un borrador reutilizando los párrafos recuperados literalmente cuando aplique y solo generando puentes y adaptaciones a los requisitos específicos de la convocatoria.
     c) Marca con [REVISAR] o [PENDIENTE] los huecos que requieran datos que el LLM no puede inventar (cifras específicas del año, beneficiarios concretos, fechas).
     d) Exporta a DOCX (python-docx) usando una plantilla de la ONG si existe, o markdown limpio si no.
   - Filosofía: maximizar retrieval, minimizar generación. El LLM es pegamento estilístico, no autor.

6. Notificador
   - Email vía SMTP (Gmail con app password u otro servidor configurable).
   - Push vía ntfy.sh self-hosted o un topic público con autenticación; alternativa: Pushover.
   - Plantillas de notificación: "nueva convocatoria detectada" (con resumen, plazo, importe, link, y aviso de que ya hay borrador) y "plazo abierto hoy" (recordatorio + link al borrador).

7. Interfaz mínima de revisión
   - FastAPI con una ruta web simple: lista de convocatorias detectadas, estado del borrador, botón para descargar DOCX, botón para marcar "presentada" o "descartada" (feedback que se guarda para mejorar futuras búsquedas).
   - Auth básica HTTP o token único.
   - Servida solo en localhost o tras Cloudflare Tunnel/Tailscale; nunca expuesta directa a internet.

PERSISTENCIA
- SQLite (WAL) para convocatorias, drafts, estados, log de notificaciones.
- Ficheros: corpus original, borradores generados, plantillas DOCX en disco con backup diario a otra carpeta.

OBSERVABILIDAD
- Logging estructurado a fichero rotado.
- Métricas básicas: convocatorias detectadas/día, drafts generados, tokens consumidos por el LLM, latencia.
- Healthcheck endpoint.

CONFIGURACIÓN
- Toda la configuración no-secreta en YAML versionado (fuentes, palabras clave, lista de fundaciones, plantillas de prompt, modelo a usar).
- Secretos en .env (API keys de Perplexity/Tavily, SMTP, ntfy token).

RESTRICCIONES OPERATIVAS
- Memoria pico < 16 GB para dejar holgura al SO y a Qdrant. El LLM Q4 7B + embeddings + vector DB deben caber juntos.
- Generación de un borrador completo debe terminar en < 30 minutos en el servidor (objetivo, no garantía dura).
- El sistema debe tolerar reinicios: cualquier draft a medias debe poder retomarse.
- Sin telemetría hacia terceros. Sin envío del corpus a APIs externas, ni siquiera para embeddings.

DELIVERABLES DEL SCAFFOLD
- Servicio Python async, entrypoint con CLI (typer o click) para: ingest-corpus, run-once, serve, notify-test.
- systemd unit para arranque al boot.
- Script de bootstrap que descargue el modelo GGUF y el modelo de embeddings si no están presentes.
- README con pasos de despliegue en Oracle Cloud (firewall, swap, systemd).
- Tests unitarios al menos para: parser de BOE, dedupe, retrieval, ensamblado de prompt del drafter.
```

## File map

| Archivo | Rol | User-editable |
|---|---|---|
| `AGENTS.md` | intent context: prompt original + mapa de archivos + pistas | — |
| `.env.example` | variables de entorno (copiar a .env antes de arrancar) | — |
| `agent.py` | entrypoint del agente (rellenar `run_task` con la lógica del prompt) | ✎ sí |
| `langgraph_runtime.py` | wrapper LangGraph del agente; expone `main()` y `run_task()` | ✎ sí |
| `Procfile` | declaración de procesos para Heroku/Render-style runners | — |
| `metrics.py` | stub de métricas Prometheus (observability=True) | — |
| `health.py` | stub de health check HTTP (observability=True) | — |
| `grant-radar.service` | unit systemd `&lt;project&gt;.service` para despliegue host (systemd=True) | — |
| `pyproject.toml` | manifest Python (dependencias y entrypoints) | — |
| `Dockerfile` | imagen del agente (multi-stage en compose) | — |
| `README.md` | instrucciones de build/run específicas del lenguaje | — |


> Los archivos marcados ✎ son donde el implementador rellena la lógica de
> negocio descrita en el prompt. Recompilar con `force=True` SOBRESCRIBE su
> contenido — usar con cuidado.

## Implementation pointers (python)

- Lógica del agente: rellenar `run_task()` en `agent.py`. Mantener `run_task` puro y deterministic-when-possible para que los tests sean estables.
- Inicialización pesada (clientes, conexiones, modelos cargados): hacerla en module scope o en `__init__` de un singleton, NO dentro de `run_task` — se ejecuta por cada tarea.
- Métricas y health: `metrics.py` y `health.py` cuando se compila con `observability=True`. Si no, ignorar.
- Variables de entorno: añadir a `.env.example` y consumirlas con `os.environ` o pydantic-settings.


## security_notes
- Do not add dynamic eval/exec in generated runtime.
- Keep imports minimal and deterministic.
- Enforce explicit timeouts for long-running tasks.
- Validate all external inputs at boundaries; trust internal callers.