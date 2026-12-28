"""Plantillas Jinja2 para emails y push notifications.

El cuerpo se reparte en tres bloques (con plazo / sin confirmar / vencidas) que
calcula `notifier.ordering`. La tarjeta se extrae a un macro porque si no habría
que mantener el mismo HTML tres veces, y la primera vez que uno de los tres se
quedara atrás el correo empezaría a enseñar cosas distintas según el bloque.
"""

from __future__ import annotations

from datetime import UTC, date, datetime

from jinja2 import Environment, select_autoescape

from grant_radar.notifier.ordering import (
    ABIERTAS_NOTE,
    ABIERTAS_SIN_FECHA_NOTE,
    ABIERTAS_SIN_FECHA_TITLE,
    ABIERTAS_SUELO_NOTE,
    ABIERTAS_SUELO_TITLE,
    SIN_PLAZO_NOTE,
    SUBJECT_NEW,
    VENCIDAS_NOTE,
    group_open,
    group_opportunities,
)

# Dos entornos, y lo ÚNICO que los separa es el autoescape. Va aquí porque el
# fallo estaba justo en no separarlos: `select_autoescape(["html", "xml"])`
# decide por extensión de fichero, pero aquí todas las plantillas se renderizan
# con `from_string` y entonces manda su `default_for_string`, que es True. Así
# que la plantilla de texto se escapaba igual que la de HTML y el correo salía
# con «Fundación &#39;la Caixa&#39;» en la parte text/plain — la accesible, y la
# que leen los clientes que no renderizan HTML.
#
# El HTML lo necesita y no se toca: un título del boletín con `<` o con comillas
# se inyecta en el marcado si no se escapa, y esos títulos vienen de fuera.
# El texto plano no tiene marcado en el que inyectar nada, así que escaparlo no
# protege de nada y solo puede estropear lo que se lee.
_html_env = Environment(
    autoescape=select_autoescape(["html", "xml"]),
    trim_blocks=True,
    lstrip_blocks=True,
    enable_async=False,
)
_text_env = Environment(
    autoescape=False,
    trim_blocks=True,
    lstrip_blocks=True,
    enable_async=False,
)


SUBJECT_TEST = "[GrantRadar] Test de notificación"

# Colores del badge de urgencia, por franja de `deadline.model.urgency_of`.
_URGENCY_STYLES = {
    "hoy": "background:#fde8e8; color:#a61b1b;",
    "urgente": "background:#fde8e8; color:#a61b1b;",
    "proximo": "background:#fdf3e3; color:#9a6700;",
    "holgado": "background:#e8f5ec; color:#0a6b34;",
    "desconocido": "background:#eee; color:#666;",
    "vencido": "background:#e6e6e6; color:#444;",
}


HTML_NEW_OPPORTUNITIES = """\
{% macro tarjeta(opp, borde) -%}
  <div style="border-left:3px solid {{ borde }}; padding:8px 12px; margin:12px 0; background:#f7faf7;">
    <p style="margin:0 0 6px 0;">
      <span style="{{ urgency_styles.get(opp.urgency, '') }} font-size:12px; font-weight:bold; padding:3px 9px; border-radius:10px;">{{ opp.urgency_label }}</span>
    </p>
    <h3 style="margin:0 0 4px 0;">{{ opp.title }}</h3>
    {% if opp.classification_kind == 'recurrent' %}
    <p style="margin:2px 0;"><span style="background:#e6f0fb; color:#0b5cad; font-size:12px; padding:2px 8px; border-radius:10px;">🔁 Convocatoria recurrente{% if opp.tracker_name %} — {{ opp.tracker_name }}{% endif %}</span></p>
    {% elif opp.classification_kind == 'reactivated' %}
    <p style="margin:2px 0;"><span style="background:#fdf3e3; color:#9a6700; font-size:12px; padding:2px 8px; border-radius:10px;">⏰ Convocatoria antigua reactivada{% if opp.tracker_name %} — {{ opp.tracker_name }}{% endif %}</span></p>
    {% endif %}
    {% if opp.resumen %}
    <p style="margin:4px 0;">{{ opp.resumen }}</p>
    {% endif %}
    <p style="margin:2px 0; color:#555;">
      <strong>Fuente:</strong> {{ opp.source }}
      {% if opp.organism %} &middot; <strong>Organismo:</strong> {{ opp.organism }}{% endif %}
      {% if opp.amount_eur %} &middot; <strong>Importe:</strong> {{ opp.amount_eur }}€{% endif %}
      {% if opp.encaje is not none %} &middot; <strong>Encaje:</strong> {{ opp.encaje }}{% endif %}
    </p>
    <p style="margin:2px 0; font-size:12px; color:#888;">{{ opp.deadline_label }}</p>
    {% if opp.deadline_is_deduced and opp.deadline_evidence %}
    <blockquote style="margin:6px 0; padding:4px 10px; border-left:2px solid #ddd; font-size:12px; color:#777;">
      «{{ opp.deadline_evidence }}»
      {% if opp.deadline_source_url %}<br><a href="{{ opp.deadline_source_url }}" style="color:#0b5cad;">documento de origen</a>{% endif %}
    </blockquote>
    {% endif %}
    <p style="margin:4px 0;"><a href="{{ opp.url }}" style="color:#0a4;">{{ opp.url }}</a></p>
    {% if opp.dashboard_url %}
    <p style="margin:8px 0 2px 0;"><a href="{{ opp.dashboard_url }}" style="display:inline-block; background:#0a4; color:#fff; text-decoration:none; padding:6px 14px; border-radius:4px; font-size:13px;">Gestionar en el panel</a></p>
    {% endif %}
    {% if opp.sin_evaluar %}
    <p style="margin:2px 0; font-size:12px; color:#9a6700;">Verificada contra el registro BDNS (región, beneficiario y plazo), sin evaluación LLM.</p>
    {% endif %}
  </div>
{%- endmacro %}
{# Renglón compacto de la sección de abiertas. Existe para que el escalado sea
   posible: si todo lo abierto se pintara con `tarjeta`, una sección de treinta
   convocatorias serían treinta tarjetas iguales y volvería a no leerse nada.
   Lo que aprieta lleva tarjeta; lo demás, una línea. #}
{% macro fila(opp, mostrar_urgencia=True) -%}
  <li style="margin:0 0 9px 0;">
    <a href="{{ opp.dashboard_url or opp.url }}" style="color:#0b5cad; font-weight:600; text-decoration:none;">{{ opp.title }}</a>
    <br>
    <span style="font-size:12px; color:#777;">
      {% if mostrar_urgencia %}{{ opp.urgency_label }} &middot; {% endif %}
      {{ opp.organism or opp.source }}
      {% if opp.encaje is not none %} &middot; encaje {{ opp.encaje }}{% endif %}
    </span>
  </li>
{%- endmacro %}
<html>
<head><meta charset="utf-8"></head>
<body style="font-family: -apple-system, Segoe UI, Roboto, sans-serif; color: #222;">
  <h2 style="color:#0a4; margin-bottom:8px;">GrantRadar</h2>
  {% if gate_warning %}
  <div style="border:1px solid #e0b400; background:#fff9e6; padding:10px 12px; margin:12px 0;">
    <strong>⚠️ Evaluación automática no disponible</strong>
    <p style="margin:4px 0; font-size:13px;">{{ gate_warning }}</p>
  </div>
  {% endif %}
  {% if retry_note %}
  <p style="margin:12px 0; font-size:14px;">{{ retry_note }}</p>
  {% endif %}
  {# La sección de abiertas va ARRIBA, antes de las novedades. Lo que aprieta
     casi nunca es lo que se ha descubierto hoy —una convocatoria recién
     publicada suele cerrar dentro de meses—, sino algo que lleva días en la
     lista y vence pasado mañana. Debajo de veintiocho novedades volvería a
     estar enterrada, que es el fallo que arregló `ordering` para el bloque de
     nuevas y que aquí se repetiría igual. #}
  {% if open_groups and open_groups.total %}
  <h2 style="margin:20px 0 4px 0; color:#0a4;">Abiertas y sin decidir ({{ open_groups.total }})</h2>
  <p style="font-size:12px; color:#888; margin:0 0 8px 0;">{{ abiertas_note }}</p>

  {% if open_groups.inminentes %}
  <h3 style="margin:18px 0 4px 0; color:#a61b1b;">Cierran esta semana ({{ open_groups.inminentes|length }})</h3>
  {% for opp in open_groups.inminentes %}
  {{ tarjeta(opp, '#a61b1b') }}
  {% endfor %}
  {% endif %}

  {% if open_groups.proximas %}
  <h3 style="margin:18px 0 4px 0; color:#9a6700;">Cierran dentro de tres semanas ({{ open_groups.proximas|length }})</h3>
  <ul style="padding-left:18px; margin:6px 0;">
    {% for opp in open_groups.proximas %}
    {{ fila(opp) }}
    {% endfor %}
  </ul>
  {% endif %}

  {% if open_groups.holgadas %}
  <h3 style="margin:18px 0 4px 0; color:#0a6b34;">Con plazo holgado ({{ open_groups.holgadas|length }})</h3>
  <ul style="padding-left:18px; margin:6px 0;">
    {% for opp in open_groups.holgadas %}
    {{ fila(opp) }}
    {% endfor %}
  </ul>
  {% endif %}

  {% if open_groups.suelo_rebasado %}
  <h3 style="margin:18px 0 4px 0; color:#555;">{{ abiertas_suelo_title }} ({{ open_groups.suelo_rebasado|length }})</h3>
  <p style="font-size:12px; color:#888; margin:0 0 8px 0;">{{ abiertas_suelo_note }}</p>
  {# Tarjeta y no renglón: son las que más fácil se pierden y las únicas de la
     sección en las que hay que ABRIR algo para saber a qué atenerse. La cita
     de la evidencia va en la tarjeta y es justo lo que hace falta leer — dice
     desde qué alta se contó y qué plazo se aplicó. #}
  {% for opp in open_groups.suelo_rebasado %}
  {{ tarjeta(opp, '#999') }}
  {% endfor %}
  {% endif %}

  {% if open_groups.sin_fecha %}
  <h3 style="margin:18px 0 4px 0; color:#555;">{{ abiertas_sin_fecha_title }} ({{ open_groups.sin_fecha|length }})</h3>
  <p style="font-size:12px; color:#888; margin:0 0 8px 0;">{{ abiertas_sin_fecha_note }}</p>
  <ul style="padding-left:18px; margin:6px 0;">
    {% for opp in open_groups.sin_fecha %}
    {{ fila(opp, False) }}
    {% endfor %}
  </ul>
  {% endif %}
  <hr style="border:none; border-top:1px solid #eee; margin:20px 0;">
  {% endif %}

  {% if groups.total %}
  <p>Se han detectado <strong>{{ groups.total }}</strong> convocatoria(s) abierta(s) que encajan con el perfil de la ONG.</p>
  {% endif %}

  {% if groups.con_plazo %}
  {# «Con plazo», no «Con plazo confirmado»: a este bloque caen también las
     fechas `derivado` y `llm`, y su propia tarjeta dice «Estimada a partir del
     plazo publicado — verifica en las bases». Una cabecera que promete
     confirmación desmiente a la etiqueta que hay tres líneas más abajo. #}
  <h3 style="margin:24px 0 4px 0;">Con fecha de cierre ({{ groups.con_plazo|length }})</h3>
  <p style="font-size:12px; color:#888; margin:0 0 8px 0;">Ordenadas por urgencia: la que antes cierra va primero.</p>
  {% for opp in groups.con_plazo %}
  {{ tarjeta(opp, '#0a4') }}
  {% endfor %}
  {% endif %}

  {% if groups.sin_plazo %}
  <h3 style="margin:24px 0 4px 0;">Plazo sin confirmar ({{ groups.sin_plazo|length }})</h3>
  <p style="font-size:12px; color:#888; margin:0 0 8px 0;">{{ sin_plazo_note }}</p>
  {% for opp in groups.sin_plazo %}
  {{ tarjeta(opp, '#bbb') }}
  {% endfor %}
  {% endif %}

  {% if groups.vencidas %}
  <h3 style="margin:24px 0 4px 0; color:#777;">Plazo aparentemente vencido ({{ groups.vencidas|length }})</h3>
  <p style="font-size:12px; color:#888; margin:0 0 8px 0;">{{ vencidas_note }}</p>
  {% for opp in groups.vencidas %}
  {{ tarjeta(opp, '#ccc') }}
  {% endfor %}
  {% endif %}

  {% if hints %}
  <h3 style="margin:24px 0 4px 0; color:#555;">Pistas</h3>
  <p style="font-size:12px; color:#888; margin:0 0 8px 0;">Noticias que mencionan ayudas: no son convocatorias, pero pueden anticipar una.</p>
  <ul style="font-size:13px; color:#555;">
    {% for hint in hints %}
    <li style="margin-bottom:6px;">
      <a href="{{ hint.url }}" style="color:#0b5cad;">{{ hint.title }}</a>
      {% if hint.resumen %}<br><span style="color:#888;">{{ hint.resumen }}</span>{% endif %}
    </li>
    {% endfor %}
  </ul>
  {% endif %}

  <hr style="border:none; border-top:1px solid #eee; margin:20px 0;">
  <p style="font-size:12px; color:#888;">
    Detección automatizada — revisa cada convocatoria antes de invertir tiempo en preparar la solicitud.
    Los plazos marcados como estimados o deducidos no constan en el registro oficial: confírmalos en las bases.
  </p>
</body>
</html>
"""


TEXT_NEW_OPPORTUNITIES = """\
GrantRadar

{% if gate_warning %}
[!] Evaluación automática no disponible: {{ gate_warning }}

{% endif %}
{% if retry_note %}
{{ retry_note }}

{% endif %}
{% if groups.total %}
Se han detectado {{ groups.total }} convocatoria(s) abierta(s) relevantes:
{% endif %}
{% macro tarjeta(opp) %}
- {{ opp.urgency_label }}
  {{ opp.title }}
{% if opp.classification_label %}
  {{ opp.classification_label }}
{% endif %}
{% if opp.resumen %}
  {{ opp.resumen }}
{% endif %}
  {{ opp.meta_line }}
  ({{ opp.deadline_label }})
{% if opp.deadline_is_deduced and opp.deadline_evidence %}
  «{{ opp.deadline_evidence }}»
{% endif %}
  {{ opp.url }}
{% if opp.dashboard_url %}
  Gestionar: {{ opp.dashboard_url }}
{% endif %}
{% if opp.sin_evaluar %}
  (verificada contra el registro BDNS, sin evaluación LLM)
{% endif %}
{% endmacro %}
{% macro fila(opp, mostrar_urgencia=True) %}
{% if mostrar_urgencia %}
- {{ opp.urgency_label }}
  {{ opp.title }}
{% else %}
- {{ opp.title }}
{% endif %}
  {{ opp.organism or opp.source }}{% if opp.encaje is not none %} · encaje {{ opp.encaje }}{% endif %}

  {{ opp.dashboard_url or opp.url }}
{% endmacro %}
{% if open_groups and open_groups.total %}

======================================================================
ABIERTAS Y SIN DECIDIR ({{ open_groups.total }})
======================================================================
{{ abiertas_note }}
{% if open_groups.inminentes %}

-- CIERRAN ESTA SEMANA ({{ open_groups.inminentes|length }}) --
{% for opp in open_groups.inminentes %}
{{ tarjeta(opp) }}
{% endfor %}
{% endif %}
{% if open_groups.proximas %}

-- CIERRAN DENTRO DE TRES SEMANAS ({{ open_groups.proximas|length }}) --
{% for opp in open_groups.proximas %}
{{ fila(opp) }}
{% endfor %}
{% endif %}
{% if open_groups.holgadas %}

-- CON PLAZO HOLGADO ({{ open_groups.holgadas|length }}) --
{% for opp in open_groups.holgadas %}
{{ fila(opp) }}
{% endfor %}
{% endif %}
{% if open_groups.suelo_rebasado %}

-- {{ abiertas_suelo_title|upper }} ({{ open_groups.suelo_rebasado|length }}) --
{{ abiertas_suelo_note }}
{% for opp in open_groups.suelo_rebasado %}
{{ tarjeta(opp) }}
{% endfor %}
{% endif %}
{% if open_groups.sin_fecha %}

-- {{ abiertas_sin_fecha_title|upper }} ({{ open_groups.sin_fecha|length }}) --
{{ abiertas_sin_fecha_note }}
{% for opp in open_groups.sin_fecha %}
{{ fila(opp, False) }}
{% endfor %}
{% endif %}

======================================================================
{% endif %}
{% if groups.con_plazo %}

== CON FECHA DE CIERRE ({{ groups.con_plazo|length }}) ==
Ordenadas por urgencia: la que antes cierra va primero.
{% for opp in groups.con_plazo %}
{{ tarjeta(opp) }}
{% endfor %}
{% endif %}
{% if groups.sin_plazo %}

== PLAZO SIN CONFIRMAR ({{ groups.sin_plazo|length }}) ==
{{ sin_plazo_note }}
{% for opp in groups.sin_plazo %}
{{ tarjeta(opp) }}
{% endfor %}
{% endif %}
{% if groups.vencidas %}

== PLAZO APARENTEMENTE VENCIDO ({{ groups.vencidas|length }}) ==
{{ vencidas_note }}
{% for opp in groups.vencidas %}
{{ tarjeta(opp) }}
{% endfor %}
{% endif %}
{% if hints %}

Pistas (noticias que mencionan ayudas, no son convocatorias):
{% for hint in hints %}
- {{ hint.title }}
{% if hint.resumen %}
  {{ hint.resumen }}
{% endif %}
  {{ hint.url }}
{% endfor %}
{% endif %}
"""


HTML_TEST = """\
<html><body>
<h2 style="color:#0a4;">GrantRadar</h2>
<p>Test de notificación recibido correctamente.</p>
<p style="color:#888;">Si lees esto, el SMTP está bien configurado.</p>
</body></html>
"""


TEXT_TEST = "GrantRadar — Test de notificación recibido correctamente."


def render_new_opportunities_html(
    opportunities: list[dict],
    *,
    hints: list[dict] | None = None,
    open_items: list[dict] | None = None,
    gate_warning: str | None = None,
    retry_note: str | None = None,
    today: date | None = None,
) -> str:
    """Agrupa internamente desde la lista plana.

    La firma sigue aceptando una lista sin agrupar para que `cli.reevaluate`,
    que renderiza el correo sin enviarlo, no tenga que conocer los grupos.

    `open_items` son las abiertas y sin decidir que trae `notifier.open_set` de
    la base. Es opcional para que quien solo quiera ver las novedades —la CLI
    de `reevaluate`— siga renderizando igual que antes.
    """
    reference = today or datetime.now(UTC).date()
    return _html_env.from_string(HTML_NEW_OPPORTUNITIES).render(
        groups=group_opportunities(opportunities, today=reference),
        open_groups=group_open(open_items or [], today=reference),
        hints=hints or [],
        gate_warning=gate_warning,
        retry_note=retry_note,
        sin_plazo_note=SIN_PLAZO_NOTE,
        vencidas_note=VENCIDAS_NOTE,
        abiertas_note=ABIERTAS_NOTE,
        abiertas_sin_fecha_title=ABIERTAS_SIN_FECHA_TITLE,
        abiertas_sin_fecha_note=ABIERTAS_SIN_FECHA_NOTE,
        abiertas_suelo_title=ABIERTAS_SUELO_TITLE,
        abiertas_suelo_note=ABIERTAS_SUELO_NOTE,
        urgency_styles=_URGENCY_STYLES,
    )


def render_new_opportunities_text(
    opportunities: list[dict],
    *,
    hints: list[dict] | None = None,
    open_items: list[dict] | None = None,
    gate_warning: str | None = None,
    retry_note: str | None = None,
    today: date | None = None,
) -> str:
    reference = today or datetime.now(UTC).date()
    return _text_env.from_string(TEXT_NEW_OPPORTUNITIES).render(
        groups=group_opportunities(opportunities, today=reference),
        open_groups=group_open(open_items or [], today=reference),
        hints=hints or [],
        gate_warning=gate_warning,
        retry_note=retry_note,
        sin_plazo_note=SIN_PLAZO_NOTE,
        vencidas_note=VENCIDAS_NOTE,
        abiertas_note=ABIERTAS_NOTE,
        abiertas_sin_fecha_title=ABIERTAS_SIN_FECHA_TITLE,
        abiertas_sin_fecha_note=ABIERTAS_SIN_FECHA_NOTE,
        abiertas_suelo_title=ABIERTAS_SUELO_TITLE,
        abiertas_suelo_note=ABIERTAS_SUELO_NOTE,
    )


def render_test_html() -> str:
    return _html_env.from_string(HTML_TEST).render()


def render_test_text() -> str:
    return TEXT_TEST


__all__ = [
    "HTML_NEW_OPPORTUNITIES",
    "SUBJECT_NEW",
    "SUBJECT_TEST",
    "TEXT_NEW_OPPORTUNITIES",
    "render_new_opportunities_html",
    "render_new_opportunities_text",
    "render_test_html",
    "render_test_text",
]
