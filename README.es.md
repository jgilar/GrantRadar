# GrantRadar

[English](./README.md) · **Español**

[![tests](https://github.com/jgilar/GrantRadar/actions/workflows/tests.yml/badge.svg)](https://github.com/jgilar/GrantRadar/actions/workflows/tests.yml)

Sistema que encuentra las subvenciones públicas y privadas a las que una ONG española puede presentarse de verdad, calcula sus plazos reales y las manda por correo cada mañana, con las más urgentes primero.

Funciona solo cada noche en un servidor ARM64 de Oracle Cloud, usando únicamente las capas gratuitas de las API de modelos.

Está hecho para una entidad de Castilla-La Mancha.

> El código, los comentarios y la documentación están en español: el dominio es el derecho administrativo español, igual que sus fuentes y quien lo usa.

## El problema

Cada año se publican en España miles de convocatorias de subvenciones, repartidas entre un registro nacional, los diarios oficiales del Estado y de las comunidades autónomas y las webs de fundaciones privadas. La mayoría no son para entidades sin ánimo de lucro, o no son para esta región, o ya están cerradas. Los plazos suelen venir escritos como *«15 días hábiles desde el día siguiente al de la publicación»*, sin fecha. Una persona no puede leerlo todo cada día, y perder un plazo es perder la financiación.

## Cómo funciona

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

1. **Descubrir.** Cada fuente se lee según lo que es: una API para el registro, los sumarios diarios para los diarios oficiales, detección de cambios para las webs de fundaciones, y búsqueda web solo para convocantes que nadie ha apuntado todavía.
2. **Filtrar barato.** Reglas sencillas descartan lo que está objetivamente fuera: otras comunidades, años pasados, dominios bloqueados, temas ajenos.
3. **Evaluar.** Un modelo devuelve un veredicto estructurado por convocatoria: si es una convocatoria abierta, si puede presentarse una entidad sin ánimo de lucro, si el territorio encaja y cuánto se ajusta al perfil. Los casos dudosos pasan una segunda revisión, más profunda.
4. **Fechar.** Los plazos salen del registro, del diario oficial o de las bases, con las reglas españolas de días hábiles. Las fechas que solo son un mínimo se marcan como tales y se revisan cada noche.
5. **Entregar.** Un correo ordenado por urgencia y un panel web pequeño donde una persona tiene la última palabra.

## Decisiones de ingeniería

- **Cascada de modelos resistente, sobre capas gratuitas.** Gemini, Groq y Gemma, más un modelo autoalojado opcional, detrás de una sola interfaz y [declarados en YAML](src/grant_radar/config/gate.yaml). Cada proveedor tiene su tamaño de lote, su tiempo de espera y su presupuesto de tokens. Los reintentos, el `retry-after`, las peticiones demasiado grandes y las cuotas diarias agotadas se tratan por separado, bajo un límite de tiempo fijo. Lo que queda sin evaluar se reintenta por la mañana.
- **Las fechas las calcula el código, no el modelo.** Cuando las reglas no consiguen leer un plazo, un modelo puede señalar la frase o interpretar una casilla del registro, pero su respuesta solo se acepta si la cita o la cantidad están literalmente en la fuente, y la fecha la recalcula después código determinista. Una fecha que el modelo da por su cuenta solo se usa cuando ninguna otra fuente tiene una, y se enseña como sin confirmar.
- **Primero lo determinista.** Lo que puede contestar una casilla del registro o una regla no llega nunca a un modelo. Eso mantiene el sistema barato, comprobable y explicable.
- **Los fallos se ven.** Si los modelos se caen, el correo sale igualmente y dice cuántas convocatorias quedaron sin evaluar y cuándo se reintentan.
- **Los documentos privados no salen.** Los documentos de la entidad no salen de la máquina, y [un test](tests/unit/test_rgpd_invariant.py) comprueba que su identidad no aparece ni en las búsquedas web ni en lo que se manda a los proveedores de modelos, que solo reciben un perfil sin nombre: ámbito, temas y rango de importes.
- **Probado.** Más de 1.200 tests que se pasan sin conexión: la propia suite corta las conexiones salientes e ignora los proxies del entorno. La CI los ejecuta en cada push. Aparte hay un conjunto de casos que se evalúa contra los modelos reales, para cuando cambia el prompt.

## Mantenimiento

El historial empieza el día en que se publicó el repositorio: el primer commit es el sistema entero tal como estaba funcionando, con los arreglos de abajo ya dentro. Los commits posteriores son cambios de mantenimiento más pequeños.

Una revisión de los resultados nocturnos en diciembre de 2026 encontró tres problemas, cada uno arreglado con tests que lo reproducen:

- **La cascada de modelos fallaba casi todas las noches.** El proveedor había retirado el modelo de reserva, y los lotes pensados para el modelo principal no cabían en los demás. Ahora se elige quién contesta antes de cortar el lote, y cada tipo de error tiene su respuesta: reintentar, partir el lote, aparcar el proveedor o descartarlo.
- **Las convocatorias sin evaluar no se volvían a mirar.** Ahora se reintentan esa misma mañana y la noche siguiente, y el correo dice cuántas quedan pendientes.
- **Había plazos equivocados.** El registro a veces reparte el plazo en dos casillas y solo se leía una, y las fechas aproximadas no se revisaban nunca. Ahora se leen las dos y las aproximadas se revisan cada noche.

Hecho con asistentes de IA para programar. Yo pongo los requisitos, decido qué se cambia y compruebo el resultado con los tests y en el sistema en marcha.

## Tecnologías

Python 3.12 · asyncio · FastAPI · htmx · Pydantic · SQLite (WAL, FTS5) · APScheduler · httpx · structlog · Docker Compose · pytest · respx · Ruff · uv · GitHub Actions

## Puesta en marcha

Necesita Python 3.12 o superior y [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/jgilar/GrantRadar.git && cd GrantRadar
cp .env.example .env    # pon tus claves de API y los datos de SMTP
cp src/grant_radar/config/ong_profile.example.yaml src/grant_radar/config/ong_profile.yaml
cp src/grant_radar/config/tracker.example.yaml src/grant_radar/config/tracker.yaml
cp src/grant_radar/config/sources.example.yaml src/grant_radar/config/sources.yaml
uv sync --extra dev
uv run grant-radar init-db

uv run grant-radar crawl --source bdns     # solo lee: imprime lo que encuentra
uv run grant-radar run-once --dry-run      # pipeline completo: no guarda ni envía nada (necesita una clave de modelo)
uv run grant-radar serve --port 8000       # panel web
```

Los tres YAML copiados describen a la entidad (su perfil, las convocatorias que pide cada año y sus búsquedas web) y no se versionan. Los ejemplos son de una entidad inventada.

```bash
uv run pytest tests/ -q
uv run ruff check src/ tests/
```

## Estructura

| Ruta | Qué hace |
|---|---|
| `crawler/` | Registro, diarios oficiales, watchers de fundaciones y búsqueda web |
| `gate/` | Pre-filtro, lotes y veredictos estructurados |
| `enrichment/` | Cascada de modelos, independiente del proveedor |
| `deadline/` | Lectura de plazos y cuenta de días hábiles |
| `notifier/`, `api/` | Correo y panel web |
| `scheduler/` | Tareas nocturnas |
| `corpus/`, `drafter/` | Índice local de documentos y redacción de borradores (experimental: probada solo con un modelo simulado, nunca usada en producción, apagada) |

Todo bajo `src/grant_radar/`. El porqué de cada pieza está en [docs/arquitectura.md](docs/arquitectura.md), y el despliegue y la operación en [docs/despliegue.md](docs/despliegue.md).

## Alcance

Se escribió para una sola comunidad autónoma y solo se ha usado en ella. Las fuentes nacionales (BDNS y BOE), la cascada de modelos, el correo y el panel no dependen de ella, y el perfil de la entidad, las búsquedas y las fundaciones que se vigilan se cambian en los YAML. El rastreador del diario autonómico y los festivos autonómicos con los que se cuentan los días hábiles están en el código, así que otra comunidad obliga a tocarlo.

## Licencia

[MIT](./LICENSE) © Juan Gil Aragonés
