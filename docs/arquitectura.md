# Arquitectura

[← Volver al README](../README.es.md)

El README resume el sistema en cinco pasos. Aquí está el porqué de cada uno.

## Cada fuente se lee según lo que es

Hay tres flujos, según la naturaleza de cada fuente, y un evaluador único que decide.

BDNS es un registro, no una web: por ley toda subvención estatal, autonómica y
local pasa por él con campos estructurados, así que el territorio, el tipo de beneficiario y el
plazo se resuelven consultando el API, no adivinando. Los financiadores privados no publican en
ningún boletín, pero su página de convocatorias cambia poco: vigilarla por hash cuesta una
petición HTTP y cero LLM. Y la búsqueda web solo aporta algo donde las otras dos no llegan —
encontrar convocantes que aún no conocemos—. La cadencia se elige con `GRANT_SEARCH_DAYS`.

## Los watchers se verifican solos

La URL de `watchers.yaml` es una semilla: las convocatorias
cambian de dirección entre ediciones. Cuando un watcher falla dos runs seguidos, o lleva más de
200 días sin que cambie una coma, deja de fiarse de su URL y se re-localiza con una búsqueda
acotada a su propio dominio; los candidatos pasan por el gate como cualquier otra oportunidad y
la URL efectiva queda en `watcher_state.resolved_url`. Un watcher roto se nota, no enmudece.

## El gate

El pre-filtro descarta sin coste lo que es objetivamente descartable (redes
sociales, material de años pasados, dominios oficiales de otras comunidades, temas fuera de
perfil). Lo que sobrevive se evalúa **siempre en lotes** de 6-18 items por llamada, nunca uno
por request: la cuota free limita las requests al día, y el tamaño del lote lo marca el tope de
tokens por minuto de cada proveedor. Cada item recibe un veredicto
estructurado (`gate/schema.py::GateVerdict`) y solo se notifica lo que es convocatoria abierta
**y** elegible para entidades sin ánimo de lucro **y** del territorio **y** con plazo vigente.
Las noticias que mencionan ayudas van a una sección aparte de "pistas". Los casos frontera se
vuelven a preguntar de uno en uno con un prompt distinto, más profundo.

## La cascada de modelos

La cascada de modelos se declara en `config/gate.yaml` (Gemini Flash-Lite → Groq → Gemma →
modelo autoalojado). Apuntar a un modelo propio es cambiar ese YAML, no el código. Si fallan
todas las patas se registra como error y el correo sale igualmente con lo verificado contra
BDNS, bajo un aviso visible: un fallo de cuota no puede traducirse en silencio.

## Privacidad

Diseño *local-first* desde el primer milestone:
- El corpus de memorias previas no sale de la máquina.
- Las queries a Tavily son **plantillas YAML genéricas** — nunca construidas desde el contenido del corpus. Test en `tests/unit/test_rgpd_invariant.py` lo verifica.
- Lo que sí sale: cada petición a los proveedores de modelos lleva un perfil de la entidad sin su nombre (ámbito, temas y rango de importes) junto a los datos públicos de cada convocatoria. El mismo test comprueba que ni el nombre ni el CIF van en ese perfil.

## Estructura del código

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
