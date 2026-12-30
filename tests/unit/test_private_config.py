"""Los YAML propios de la entidad no se versionan: si faltan, se usa su ejemplo.

Cubre el perfil, el tracker y las búsquedas web. Los tres dicen a qué se dedica
la entidad, así que en el repositorio solo hay ejemplos.
"""

from pathlib import Path

import pytest
import yaml

from grant_radar.config import settings

PRIVADOS = ("ong_profile", "tracker", "sources")


@pytest.fixture
def config_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(settings, "CONFIG_DIR", tmp_path)
    return tmp_path


def test_sin_fichero_propio_se_usa_el_ejemplo(config_dir: Path) -> None:
    (config_dir / "sources.example.yaml").write_text(
        "tavily:\n  queries: [del ejemplo]\n", encoding="utf-8"
    )
    assert settings.load_sources()["tavily"]["queries"] == ["del ejemplo"]


def test_el_fichero_propio_manda_sobre_el_ejemplo(config_dir: Path) -> None:
    (config_dir / "sources.example.yaml").write_text(
        "tavily:\n  queries: [del ejemplo]\n", encoding="utf-8"
    )
    (config_dir / "sources.yaml").write_text(
        "tavily:\n  queries: [la propia]\n", encoding="utf-8"
    )
    assert settings.load_sources()["tavily"]["queries"] == ["la propia"]


@pytest.mark.parametrize("nombre", PRIVADOS)
def test_el_ejemplo_publicado_existe_y_carga(nombre: str) -> None:
    ejemplo = settings.CONFIG_DIR / f"{nombre}.example.yaml"
    assert yaml.safe_load(ejemplo.read_text(encoding="utf-8"))


def test_el_ejemplo_de_fuentes_trae_lo_que_lee_el_programa() -> None:
    ejemplo = yaml.safe_load(
        (settings.CONFIG_DIR / "sources.example.yaml").read_text(encoding="utf-8")
    )
    assert {"boe", "tavily", "bdns", "docm"} <= set(ejemplo)
    assert ejemplo["tavily"]["queries"]


def test_el_fichero_propio_de_fuentes_no_se_aleja_del_ejemplo() -> None:
    """Si se añade una fuente al ejemplo, tiene que estar también en el propio."""
    propio = settings.CONFIG_DIR / "sources.yaml"
    if not propio.exists():
        pytest.skip("sin sources.yaml propio: se está usando el ejemplo")
    ejemplo = yaml.safe_load(
        (settings.CONFIG_DIR / "sources.example.yaml").read_text(encoding="utf-8")
    )
    assert set(ejemplo) == set(yaml.safe_load(propio.read_text(encoding="utf-8")))
