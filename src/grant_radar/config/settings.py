"""Configuración centralizada vía variables de entorno + YAML.

Las claves GRANT_* vienen de .env (pydantic-settings). Los YAML estáticos
(ong_profile, sources) se cargan bajo demanda.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

import structlog
import yaml
from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[3]
CONFIG_DIR = Path(__file__).resolve().parent


SearchBackend = Literal["tavily", "perplexity", "mock"]

# Valor de `search_days` que significa «todos los días».
SEARCH_EVERY_DAY = "*"


def parse_search_days(spec: str) -> frozenset[int] | None:
    """Traduce `GRANT_SEARCH_DAYS` a los días de la semana en que corre el search.

    Devuelve `None` cuando corre todos los días (`"*"`), y si no el conjunto de
    `date.weekday()` (0 = lunes … 6 = domingo).

    Levanta `ValueError` si no se entiende el valor. Quién decide qué hacer con
    eso NO es esta función: ver `orchestrator._should_run_search`, donde está
    escrito por qué un valor roto no puede tumbar el proceso.
    """
    limpio = (spec or "").strip()
    if limpio == SEARCH_EVERY_DAY:
        return None
    if not limpio:
        raise ValueError("GRANT_SEARCH_DAYS vacío: usa '*' o una lista de días (0-6)")

    dias: set[int] = set()
    for trozo in limpio.split(","):
        trozo = trozo.strip()
        if not trozo.isdigit() or not 0 <= int(trozo) <= 6:
            raise ValueError(
                f"GRANT_SEARCH_DAYS={spec!r}: '{trozo}' no es un día de la semana "
                f"(0 = lunes … 6 = domingo, o '*' para todos)"
            )
        dias.add(int(trozo))
    return frozenset(dias)


class Settings(BaseSettings):
    """Configuración runtime leída desde .env."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        env_prefix="GRANT_",
        case_sensitive=False,
        extra="ignore",
    )

    # SMTP
    smtp_host: str = "smtp.gmail.com"
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_from: str = ""
    notify_to: str = ""

    # Push (M5)
    ntfy_url: str = "https://ntfy.sh"
    ntfy_topic: str = ""

    # Búsqueda web.
    search_backend: SearchBackend = "tavily"
    tavily_api_key: str = ""
    perplexity_api_key: str = ""
    search_max_per_day: int = 20
    # Cadencia del search. DIARIA por defecto desde el 13/08/2026 (antes era
    # semanal, con un `search_weekday: int` que no admitía ningún valor que
    # significara «todos los días»).
    #
    # PARA VOLVER A SEMANAL NO HAY QUE TOCAR CÓDIGO: basta esta variable en el
    # .env o en el entorno del servicio.
    #
    #   GRANT_SEARCH_DAYS="*"    → todos los días (lo de ahora)
    #   GRANT_SEARCH_DAYS="0"    → solo los lunes (la cadencia de antes)
    #   GRANT_SEARCH_DAYS="0,3"  → lunes y jueves
    #
    # Los días son los de `date.weekday()`: 0 = lunes … 6 = domingo. La razón de
    # que sea una LISTA y no un solo día es que la decisión depende de una cuota
    # que puede cambiar, y el escalón intermedio (dos veces por semana, ~8 % del
    # plan Tavily) tenía que caber sin volver a tocar esto.
    search_days: str = "*"

    # Encaje mínimo (0..1) con el perfil para que una convocatoria entre en el
    # cuerpo del correo. El porqué del valor, en `gate.schema.MIN_ENCAJE_DEFAULT`
    # (se repite aquí en vez de importarlo para no acoplar settings al gate).
    min_encaje: float = 0.3

    # Storage
    db_path: Path = Field(default=PROJECT_ROOT / "data" / "store.db")
    corpus_dir: Path = Field(default=PROJECT_ROOT / "data" / "corpus")
    starter_dir: Path = Field(default=PROJECT_ROOT / "data" / "starter_docs")
    # PDFs de convocatoria descargados, indexados por sha256. La ruta estaba
    # repetida a mano en `cli.py`; ahora que también la usa la resolución de
    # plazos, dos copias divergentes significarían escribir en un sitio y leer
    # de otro.
    convocatorias_dir: Path = Field(default=PROJECT_ROOT / "data" / "convocatorias")

    # API
    api_token: str = ""
    api_host: str = "127.0.0.1"
    api_port: int = 8000
    # URL pública del panel, tal y como la abre quien recibe el aviso. Vacío =
    # sin enlace en las notificaciones (el panel solo escucha en localhost, así
    # que un enlace sin esto no llevaría a ninguna parte).
    dashboard_base_url: str = ""

    # Logging
    log_level: str = "INFO"
    log_file: Path = Field(default=PROJECT_ROOT / "data" / "grant-radar.log")

    # Generación de documentos (starter docs). Feature flag independiente del
    # drafter: el starter no necesita LLM, pero sí un corpus indexado. Con el
    # corpus vacío produciría un esqueleto sin ninguna referencia, así que el
    # panel lo anuncia como "todavía no disponible" en vez de ofrecer un botón
    # que genera un DOCX inútil.
    starter_enabled: bool = False

    # LLM drafter (M8) — self-hosted Ollama
    ollama_url: str = "http://ollama:11434"
    ollama_model: str = "qwen2.5:14b-instruct-q4_K_M"
    drafter_enabled: bool = False           # feature flag — off por defecto
    user_syncthing_path: str = ""           # ej. C:/Users/usuaria/GrantRadar/Sync
    llm_log_prompts: bool = False           # NUNCA True en producción
    # Persiste textos completos (input/output/finalized) en draft_telemetry para
    # entrenar/optimizar prompts (DSPy etc.). Off por defecto: privacidad.
    drafter_telemetry: bool = False

    # Gate LLM y enrichment (solo info pública: título, URL, snippet, campos
    # del registro BDNS). NUNCA contenido del corpus de la ONG.
    # La cascada del gate se declara en config/gate.yaml; aquí solo las claves.
    gate_enabled: bool = True
    tavily_enrichment: bool = False
    gemini_api_key: str = ""
    # `gemini-2.0-flash` fue retirado del API (404): alias -latest, que no caduca.
    gemini_model: str = "gemini-flash-lite-latest"
    groq_api_key: str = ""
    groq_model: str = "openai/gpt-oss-120b"
    openrouter_api_key: str = ""
    openrouter_model: str = "meta-llama/llama-3.3-70b-instruct:free"
    enrichment_ollama_model: str = ""   # vacío → usa GRANT_OLLAMA_MODEL del drafter

    # Localización de la fecha de publicación en el diario oficial (fase 4.5).
    # Apagado por defecto: sale a internet y gasta cuota. Con `false` la
    # resolución de plazos se comporta exactamente como antes de existir esto.
    # Corre sobre las dos patas gratuitas que el proyecto ya tiene —la cascada
    # del gate y `tavily_api_key`—; el razonamiento, en `deadline/publication.py`.
    publication_search_enabled: bool = False

    @field_validator(
        "db_path", "corpus_dir", "starter_dir", "convocatorias_dir", "log_file",
        mode="before",
    )
    @classmethod
    def _expand_path(cls, v: Any) -> Path:
        if isinstance(v, str):
            return Path(v).expanduser().resolve()
        return v


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


log = structlog.get_logger(__name__)


def _private_config(name: str) -> Path:
    """Un YAML que no se versiona o, si no está, su ejemplo.

    Avisa en el log: con el ejemplo se buscan ayudas para una entidad inventada, y
    en producción eso no puede pasar desapercibido.
    """
    private = CONFIG_DIR / f"{name}.yaml"
    if private.exists():
        return private
    example = CONFIG_DIR / f"{name}.example.yaml"
    log.warning("config.usando_ejemplo", falta=private.name, usado=example.name)
    return example


def load_ong_profile(path: Path | None = None) -> dict[str, Any]:
    """Carga el perfil de la ONG (temas, importes, ámbito, etc.)."""
    target = path or _private_config("ong_profile")
    with target.open("r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def load_sources(path: Path | None = None) -> dict[str, Any]:
    """Carga las fuentes y las búsquedas web, o su ejemplo si no hay fichero propio."""
    target = path or _private_config("sources")
    with target.open("r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def load_gate_config(path: Path | None = None) -> dict[str, Any]:
    """Carga la declaración de la cascada del gate (patas, modelos, lotes)."""
    target = path or CONFIG_DIR / "gate.yaml"
    with target.open("r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def load_watchers(path: Path | None = None) -> dict[str, Any]:
    """Carga los watchers de financiadores privados."""
    target = path or CONFIG_DIR / "watchers.yaml"
    with target.open("r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def tracker_yaml_path() -> Path:
    """Ruta canónica al tracker.yaml dentro del package, o a su ejemplo."""
    return _private_config("tracker")
