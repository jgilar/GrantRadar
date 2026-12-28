"""Guardas del catálogo y elección entre candidatos.

Cada clase de aquí protege un falso positivo que llegó a producirse contra el
árbol real, o un falso negativo que se destapó al abrir la ventana de barrido.
Las frases son literales de convocatorias del BOE y del DOCM que están cacheadas
en producción, no ejemplos inventados: lo que se recorta es la longitud.

El criterio que ordena todo esto: perder una convocatoria buena es más caro que
colar una mala, PERO una fecha inventada es peor que ninguna fecha, porque la
usuaria se fía de lo que se le pinta. Por eso los casos que deben salir en
`None` valen tanto como los que deben resolverse.
"""

from __future__ import annotations

from datetime import date

import pytest

from grant_radar.deadline import rules
from grant_radar.deadline.model import ResolvedDeadline, better, urgency_of

TODAY = date(2026, 8, 11)
BASE = date(2026, 8, 12)


def _fecha(texto: str, **kwargs: object) -> date | None:
    return rules.extract_deadline_from_text(texto, today=TODAY, **kwargs).fecha  # type: ignore[arg-type]


class TestA1PresenteNoEsPresentacion:
    """`present` como prefijo matcheaba «la presente orden».

    Hacía dos daños: sumaba el bonus de contexto a texto que no habla de plazos,
    y anulaba la guarda de publicación —que solo dispara cuando NO hay contexto
    de plazo—, así que no saltaba nunca. El resultado era una fecha `texto` con
    0.92, rango suficiente para que el resolver ni se bajara el PDF, presentada
    en el correo como «Leída en el texto de las bases».
    """

    @pytest.mark.parametrize(
        "texto",
        [
            "El presente convenio extenderá su vigencia hasta el 31 de diciembre de 2028.",
            (
                "Publicada en el Diario Oficial de Castilla-La Mancha, la presente orden "
                "producirá efectos hasta el 20 de agosto de 2026."
            ),
            (
                "BOE núm. 190, de fecha 8 de agosto de 2026: la presente disposición "
                "estará vigente hasta el 1 de septiembre de 2026."
            ),
        ],
    )
    def test_boilerplate_de_disposicion_no_produce_plazo(self, texto: str) -> None:
        assert _fecha(texto) is None

    @pytest.mark.parametrize(
        "texto",
        [
            "Las solicitudes podrán presentarse hasta el 30 de septiembre de 2026.",
            "Las solicitudes se presentarán hasta el 30 de septiembre de 2026.",
            "Las solicitudes serán presentadas hasta el 30 de septiembre de 2026.",
            "El plazo de presentación termina hasta el 30 de septiembre de 2026.",
        ],
    )
    def test_las_formas_de_presentar_siguen_contando(self, texto: str) -> None:
        """La cobertura que sí valía no se puede perder al acotar el patrón."""
        assert _fecha(texto) == date(2026, 9, 30)

    def test_el_bonus_de_contexto_sigue_aplicandose(self) -> None:
        con = rules.extract_deadline_from_text(
            "Las solicitudes podrán presentarse hasta el 30 de septiembre de 2026.",
            today=TODAY,
        )
        sin = rules.extract_deadline_from_text(
            "La ayuda se mantendrá hasta el 30 de septiembre de 2026.", today=TODAY
        )
        assert con.confianza > sin.confianza


class TestA2FechaDePublicacion:
    """Solo la CABECERA del boletín es la publicación. La firma no lo es.

    Un documento no puede contener su propia fecha de publicación: se firma
    antes de publicarse. Aceptar la firma contaba el plazo desde varios días
    antes de lo que tocaba —11 en la mediana de las 240 disposiciones del
    archivo del DOCM, 171 en el peor caso—, y encima lo hacía en silencio: la
    fecha salía en el correo con la misma pinta que una buena.
    """

    def test_la_firma_de_la_convocatoria_no_es_su_publicacion(self) -> None:
        """El caso que fabricaba fechas: ni la cita de las bases —que va en
        mitad de una frase— ni la fecha de la propia resolución son cabecera."""
        texto = (
            "Orden 45/2025, de 12 de marzo de 2025 (DOCM núm. 52, de 18 de marzo de "
            "2025), por la que se establecen las bases reguladoras. Extracto de la "
            "Resolución de 05/08/2026 por la que se convoca."
        )
        assert rules.find_publication_date(texto, today=TODAY) is None

    def test_la_cabecera_del_boletin_gana_a_la_firma_de_la_disposicion(self) -> None:
        """«DOCM Núm. 152 - 10 de agosto» es la publicación; «Resolución de
        05/08/2026» es la fecha de firma, que va días antes."""
        texto = (
            "DOCM Núm. 152 - 10 de agosto de 2026\n\n"
            "Resolución de 05/08/2026, de la Fundación Asistencial, por la que se "
            "convocan ayudas."
        )
        assert rules.find_publication_date(texto, today=TODAY) == date(2026, 8, 10)

    def test_la_cabecera_real_del_docm(self) -> None:
        """La forma que trae el extractor de producción, y que se llevaba la

        firma por delante: la cabecera va al FINAL del texto de cada página,
        justo detrás de quien firma. Es el caso real de la opp 169.
        """
        texto = (
            "…en el plazo de quince días hábiles.\n"
            "Escalona, 1 de agosto de 2026\n"
            "El Alcalde\nJOSÉ LUIS SÁNCHEZ\n"
            "AÑO XLV  Núm. 152 10 de agosto de 2026 30112"
        )
        assert rules.find_publication_date(texto, today=TODAY) == date(2026, 8, 10)

    def test_la_firma_con_plaza_no_es_ancla(self) -> None:
        """«Toledo, a 22 de julio de 2026» es la firma de la opp 54, y contar
        desde ella cerraba el plazo seis días antes de tiempo."""
        texto = (
            "El plazo será de 15 días hábiles desde su publicación en el DOCM.\n"
            "Toledo, a 22 de julio de 2026\n"
            "La Directora Gerente"
        )
        assert rules.find_publication_date(texto, today=TODAY) is None

    def test_una_publicacion_de_hace_dos_anos_no_vale_de_base(self) -> None:
        """La cota estaba en 730 días y aceptaba cualquier cosa."""
        texto = "DOCM núm. 52, de 18 de marzo de 2025, bases del programa."
        assert rules.find_publication_date(texto, today=TODAY) is None

    def test_sin_ninguna_fecha_devuelve_none(self) -> None:
        assert rules.find_publication_date("Texto sin fechas.", today=TODAY) is None


class TestA3PlazosDelProcedimiento:
    """El tiempo que tiene la Administración para contestar no es el plazo."""

    @pytest.mark.parametrize(
        "texto",
        [
            (
                "El plazo máximo de resolución del procedimiento será de tres meses "
                "desde la publicación de la presente Orden."
            ),
            (
                "Las resoluciones se dictarán y notificarán a los solicitantes en el "
                "plazo máximo de seis meses, contados desde la fecha de publicación "
                "del extracto de convocatoria en el «Boletín Oficial del Estado»."
            ),
            (
                "El órgano concedente dictará y notificará la resolución aprobando o "
                "denegando la modificación en el plazo máximo de cuarenta y cinco "
                "días hábiles desde la fecha de presentación de la solicitud."
            ),
            (
                "concediendo a tal efecto un plazo de diez días hábiles a partir del "
                "día siguiente al de la notificación, con expreso apercibimiento."
            ),
        ],
    )
    def test_no_producen_plazo(self, texto: str) -> None:
        assert _fecha(texto, base_date=BASE) is None

    def test_el_plazo_bueno_del_mismo_vocabulario_sobrevive(self) -> None:
        """«resolución» y «notificación» son palabras corrientes: la guarda va
        cualificada para no llevarse por delante el plazo de verdad."""
        texto = (
            "El plazo de presentación de solicitudes será de quince días hábiles a "
            "contar desde el día siguiente al de la publicación de esta resolución "
            "en el Diario Oficial de Castilla-La Mancha."
        )
        assert _fecha(texto, base_date=BASE) == date(2026, 9, 2)


class TestA5PeriodoDeEjecucion:
    """Las fechas del proyecto se cuelan porque van junto a los requisitos."""

    @pytest.mark.parametrize(
        "texto",
        [
            (
                "El proyecto deberá desarrollarse íntegramente dentro de la anualidad "
                "correspondiente, entendiendo por tal el intervalo comprendido desde "
                "el 1 de enero hasta el 31 de diciembre de 2027."
            ),
            (
                "No será necesario aportar nueva certificación si la aportada en la "
                "solicitud de concesión no ha rebasado el plazo de seis meses de "
                "validez."
            ),
            (
                "El convenio tendrá una vigencia inicial que se extenderá hasta el "
                "31 de diciembre de 2027, prorrogable por acuerdo de las partes."
            ),
        ],
    )
    def test_no_producen_plazo(self, texto: str) -> None:
        assert _fecha(texto, base_date=BASE) is None

    def test_el_epigrafe_siguiente_no_tumba_el_plazo_anterior(self) -> None:
        """La ventana se ensanchó a 130 caracteres y también mira hacia delante.

        Sin cortar en el epígrafe siguiente, un «Sexto. Gastos subvencionables»
        que abre el apartado de después se llevaría por delante el plazo bueno
        del apartado de antes — el falso negativo que no nos podemos permitir.
        """
        texto = (
            "Quinto. Plazo de presentación. Las solicitudes se presentarán hasta el "
            "30 de septiembre de 2026. Sexto. Gastos subvencionables. Serán "
            "subvencionables los gastos devengados durante el periodo."
        )
        assert _fecha(texto) == date(2026, 9, 30)


class TestA6EpigrafeSinPuntuacion:
    """El epígrafe sin puntuación tras el ordinal no se reconocía.

    La guarda que separa un plazo de solicitud de un periodo de justificación
    mira el TÍTULO DEL APARTADO del que cuelga la fecha, no lo que tiene pegado
    delante. Pero el patrón exigía puntuación detrás del ordinal («Quinto.») y
    el estilo BOE/BOCM no la pone: sin epígrafe reconocido `_heading_before`
    devuelve cadena vacía y —por diseño— no se rechaza nada.

    Explicaba tres de las diez fechas falsas de la auditoría del 2026-08-12
    (opps 56, 57 y 159), las tres por periodo de justificación. Los textos son
    literales de esos tres documentos.
    """

    def test_bocm_ordinal_solo_en_su_linea(self) -> None:
        """Opp 159, BOCM-20260512-23, literal. El ordinal se queda SOLO en su
        línea y el título baja a la siguiente. Sin reconocerlo salía el
        28/02/2027, que es el cierre de la JUSTIFICACIÓN."""
        texto = (
            "MADRID.\nSexto\nPeríodo subvencionable y plazo de justificación\n"
            "Las actividades subvencionables deberán desarrollarse en el "
            "período comprendido en-\ntre el 1 de enero y el 31 de diciembre de "
            "2026, siendo el período para presentar la documen-\ntación "
            "justificativa el comprendido entre el 1 de enero y el 28 de "
            "febrero de 2027.\nMadrid, a 20 de abril de 2026.\n"
            "La Consejera de Sanidad,"
        )
        assert _fecha(texto, base_date=BASE) is None

    def test_ordinal_numerico_con_indicador(self) -> None:
        """Opp 56, Ayuntamiento de Madridejos, literal: «7º.- RESOLUCIÓN,
        JUSTIFICACIÓN Y PAGO» abre el apartado del que cuelga el 15/12/2026."""
        texto = (
            "tividades para mejorar el funcionamiento y desarrollo de estas "
            "bases de \nsubvenciones. \n \n7º.- RESOLUCIÓN, JUSTIFICACIÓN Y "
            "PAGO. \n \nUna vez resuelta y comunicada la concesión de la ayuda, "
            "los beneficiarios \ndeberán presentar en las oficinas del "
            "Ayuntamiento, la siguiente documentación \nhasta el día 15 de "
            "diciembre de 2026: \n \na)  Certificado del responsable de la "
            "entidad que comprenda relación de ingresos."
        )
        assert _fecha(texto, base_date=BASE) is None

    def test_subapartado_decimal(self) -> None:
        """Opp 57, literal. El epígrafe del que cuelga la fecha es «7.2.
        Justificación.»: el «7º.- RESOLUCIÓN Y JUSTIFICACIÓN» de arriba queda a
        1.883 caracteres, fuera del `_SECTION_LOOKBACK`, así que si el
        subapartado no cuenta como epígrafe no hay ninguno que mire."""
        texto = (
            "de vida de los \nciudadanos. \n \n7.2. Justificación. \nUna vez "
            "resuelta y comunicada la concesión de la ayuda, los beneficiarios "
            "deberán \nacreditar la total realización de la actividad y/o "
            "proyecto a la finalidad que fundamenta \nla concesión de la "
            "subvención, estableciéndose como plazo máximo hasta el 15 de "
            "\ndiciembre de 2026 y justificando desde un punto de vista "
            "económico, al menos, el \n100% de la subvención concedida."
        )
        assert _fecha(texto, base_date=BASE) is None

    def test_el_epigrafe_verbal_tambien_cuenta(self) -> None:
        """Opp 82, Ayuntamiento de Caudete, literal. El epígrafe dice el
        concepto en VERBO («para justificar la subvención»), no en sustantivo.

        Este caso NO lo destapó la auditoría: lo destapó reconocer los epígrafes
        numerados. Antes el rechazo salía de rebote —«actividades
        subvencionadas», dos líneas más arriba, caía dentro de la ventana—, y en
        cuanto el apartado se acota bien en «10.3.» esa casualidad desaparece.
        Es la prueba de que acotar mejor puede DESTAPAR un falso positivo que
        estaba tapado por una guarda que acertaba por accidente.
        """
        texto = (
            "ditarse  en  la \njustificación  el  importe,  procedencia  y  "
            "aplicación  de  tales  fondos  a  las  actividades \n"
            "subvencionadas.\n10.3. El plazo estipulado para justificar la "
            "subvención será hasta el 31 de Octubre de 2026.\n"
            "11. Obligaciones de los beneficiarios.\n"
            "Los beneficiarios de las subvenciones concedidas adquieren."
        )
        assert _fecha(texto, base_date=BASE) is None

    def test_la_remision_no_es_un_epigrafe(self) -> None:
        """La trampa de permitir «ordinal + espacio»: «lo previsto en el
        resuelvo tercero» va en mitad de una frase y NO es el apartado del que
        cuelga la fecha. Lo que lo distingue es que un epígrafe ABRE LÍNEA.

        Es literal de la opp 54 (FSCLM, BDNS 900123), que además es caso de
        control: su plazo bueno tiene que seguir saliendo.
        """
        texto = (
            "2. Se podrá presentar una solicitud y proyecto por cada uno de los "
            "recursos descritos en el apartado 1 del\nresuelvo tercero.\n"
            "3. El plazo para la presentación de las solicitudes será de 15 días "
            "hábiles, contados a partir del día siguiente al de la publicación "
            "de esta convocatoria y de su extracto en el DOCM."
        )
        assert _fecha(texto, base_date=date(2026, 7, 28)) == date(2026, 8, 18)

    def test_la_remision_partida_por_un_salto_de_linea_tampoco(self) -> None:
        """El caso que hace descartar «ordinal + espacio + título».

        En texto extraído de PDF los saltos de línea son artefactos de
        maquetación, no de estructura: una remisión puede partirse justo antes
        del ordinal y quedar abriendo línea. Si se acepta esa forma, «tercero
        Las solicitudes…» pasa por epígrafe y el apartado del que cuelga la
        fecha se calcula mal. Aceptarla no arreglaba ningún documento del
        barrido, así que sale gratis no aceptarla.
        """
        texto = (
            "Las entidades deberán acreditar lo previsto en el resuelvo\n"
            "tercero Las solicitudes se presentarán hasta el 30 de septiembre "
            "de 2026."
        )
        assert rules._SECTION_HEADING_RE.search(texto) is None
        assert _fecha(texto, base_date=BASE) == date(2026, 9, 30)

    @pytest.mark.parametrize(
        ("texto", "esperado"),
        [
            # Opp 56: el plazo bueno del mismo documento que colaba el 15/12.
            (
                "El plazo de presentación de solicitudes será de quince días "
                "hábiles desde la publicación de las Presentes Bases en el "
                "Tablón de Anuncios del Ayuntamiento de Madridejos.",
                date(2026, 9, 2),
            ),
            # Opp 51: bajo un epígrafe que YA se reconocía. No puede cambiar.
            (
                "Séptima.- Plazo y lugar de presentación.\n"
                "1. Las solicitudes se presentarán dentro de los veinte días "
                "hábiles contados desde el siguiente a la publicación del "
                "extracto de la convocatoria en el Boletín Oficial.",
                date(2026, 9, 9),
            ),
            # Opp 72: sin epígrafe ninguno alrededor.
            (
                "El plazo de presentación de las solicitudes será de QUINCE "
                "DIAS NATURALES, contados a partir del día siguiente a la fecha "
                "de publicación de la convocatoria en el BOP.",
                date(2026, 8, 27),
            ),
        ],
    )
    def test_los_plazos_buenos_siguen_saliendo(
        self, texto: str, esperado: date
    ) -> None:
        """Los epígrafes nuevos no pueden barrerse verdaderos positivos."""
        assert _fecha(texto, base_date=BASE) == esperado


class TestPlazoDelegadoOEnHorquilla:
    """Las BASES no fijan el plazo: lo delegan en la convocatoria.

    Son justo los documentos que se estaban bajando por error, y tomarles una
    cifra por plazo inventa una fecha que no ha escrito nadie.
    """

    @pytest.mark.parametrize(
        "texto",
        [
            (
                "Las solicitudes se presentarán en el plazo que se determine en la "
                "correspondiente convocatoria, que será como mínimo de cinco días, a "
                "contar desde el siguiente al de la publicación de la correspondiente "
                "convocatoria y de su extracto en el Diario Oficial de Castilla-La Mancha."
            ),
            (
                "El plazo de presentación será el que fije la convocatoria, no "
                "pudiendo ser inferior a diez ni superior a treinta días hábiles, "
                "contados a partir del día siguiente al de la publicación del extracto."
            ),
        ],
    )
    def test_no_producen_plazo(self, texto: str) -> None:
        assert _fecha(texto, base_date=BASE) is None


class TestDosConjeturasNoSonUnPlazo:
    def test_sin_ancla_y_con_base_estimada_no_se_inventa_fecha(self) -> None:
        """Si no sabemos desde cuándo cuenta NI desde cuándo contamos, lo único
        cierto es la cantidad de días."""
        texto = (
            "Deberá presentar las solicitudes de becas en el plazo máximo de un mes "
            "desde su incorporación a la fase previa formativa."
        )
        assert _fecha(texto, base_date=BASE, base_is_estimated=True) is None

    def test_con_base_firme_sin_ancla_si_se_acepta(self) -> None:
        """Ahí solo falta una de las dos, y la confianza ya lo penaliza."""
        texto = "El plazo de presentación de solicitudes será de 20 días naturales."
        assert _fecha(texto, base_date=BASE, base_is_estimated=False) is not None

    def test_con_ancla_la_base_estimada_sigue_valiendo(self) -> None:
        """Es la vía que desbloquea el respaldo LLM para plazos relativos."""
        texto = (
            "El plazo de presentación de solicitudes será de quince días hábiles a "
            "contar desde el día siguiente al de la publicación en el DOCM."
        )
        resuelto = rules.extract_deadline_from_text(
            texto, today=TODAY, base_date=BASE, base_is_estimated=True
        )
        assert resuelto.fecha == date(2026, 9, 2)
        assert "estimado" in resuelto.evidencia


class TestNumeralesCompuestos:
    def test_cuarenta_y_cinco_no_se_lee_como_cinco(self) -> None:
        """Sin el compuesto, el barrido no casaba «cuarenta» con la unidad y
        acababa quedándose con el «cinco» de al lado."""
        terms = rules.find_relative_terms(
            "El plazo de presentación será de cuarenta y cinco días hábiles "
            "a contar desde la publicación."
        )
        assert terms and terms[0].cantidad == 45

    @pytest.mark.parametrize(
        ("literal", "esperado"),
        [("treinta y uno", 31), ("cincuenta", 50), ("setenta y dos", 72), ("ochenta", 80)],
    )
    def test_mas_numerales(self, literal: str, esperado: int) -> None:
        terms = rules.find_relative_terms(
            f"El plazo de presentación será de {literal} días naturales desde la publicación."
        )
        assert terms and terms[0].cantidad == esperado


class TestB1VentanaDeBarrido:
    """20.000 caracteres no llegaban al artículo del plazo.

    Medido sobre los documentos reales: la Orden ISM/810/2023 tiene 95.029
    caracteres y su «Plazo de presentación» está en el 20.792 — se perdía por
    792. El índice y el preámbulo de un BOE se comen los primeros 20K solos.
    """

    def _documento_largo(self) -> str:
        relleno = (
            "De conformidad con lo previsto en el artículo 30 de la Ley 39/2015, de "
            "1 de octubre, del Procedimiento Administrativo Común. "
        )
        cabecera = relleno * 400
        assert len(cabecera) > 20_000
        return (
            cabecera
            + "Artículo 12. Plazo de presentación de solicitudes. Las solicitudes se "
            "presentarán hasta el 30 de septiembre de 2026."
        )

    def test_el_plazo_mas_alla_de_20k_ahora_se_ve(self) -> None:
        assert _fecha(self._documento_largo()) == date(2026, 9, 30)

    def test_con_la_ventana_vieja_era_invisible(self) -> None:
        assert _fecha(self._documento_largo(), window=20_000) is None

    def test_la_ventana_por_defecto_cubre_el_documento_mas_largo_medido(self) -> None:
        """El RD 188/2025 cacheado son 140.332 caracteres."""
        assert rules.DEFAULT_WINDOW >= 140_332


class TestA4DesempateEntreFalsosPositivos:
    """A igual confianza ganaba la más temprana, aunque estuviera pasada.

    El razonamiento —adelantar un aviso se recupera, retrasarlo no— vale entre
    dos plazos posibles. Aplicado a una fecha ya vencida hace lo contrario de lo
    que pretende: manda la convocatoria al bloque de vencidas.
    """

    def test_una_fecha_viva_gana_a_una_pasada(self) -> None:
        texto = (
            "Las entidades deberán mantener la actividad hasta el 31 de marzo de "
            "2026, y los fondos estarán disponibles hasta el 30 de noviembre de "
            "2026 para las solicitudes."
        )
        resuelto = rules.extract_deadline_from_text(texto, today=TODAY)
        assert resuelto.fecha == date(2026, 11, 30)
        assert urgency_of(resuelto.fecha, today=TODAY) != "vencido"

    def test_entre_futuras_sigue_ganando_la_mas_temprana(self) -> None:
        candidatos = [
            rules.DeadlineCandidate(date(2026, 11, 30), "texto", 0.85, "tarde"),
            rules.DeadlineCandidate(date(2026, 9, 30), "texto", 0.85, "pronto"),
        ]
        elegido = rules.best_candidate(candidatos, today=TODAY)
        assert elegido is not None and elegido.fecha == date(2026, 9, 30)

    def test_sin_today_no_se_penaliza_el_pasado(self) -> None:
        """Es lo que necesita el `diff_engine`, que compara con la edición del
        año anterior: allí una fecha vencida es el dato correcto."""
        candidatos = [
            rules.DeadlineCandidate(date(2026, 11, 30), "texto", 0.85, "tarde"),
            rules.DeadlineCandidate(date(2026, 3, 31), "texto", 0.85, "pasada"),
        ]
        elegido = rules.best_candidate(candidatos)
        assert elegido is not None and elegido.fecha == date(2026, 3, 31)


class TestA4Better:
    """El mismo criterio en `model.better`, que es el otro sitio donde se elige."""

    def test_una_futura_gana_a_una_pasada_con_igual_rango_y_confianza(self) -> None:
        pasada = ResolvedDeadline(date(2026, 3, 31), "texto", 0.85)
        futura = ResolvedDeadline(date(2026, 11, 30), "texto", 0.85)
        assert better(pasada, futura, today=TODAY) is futura
        assert better(futura, pasada, today=TODAY) is futura

    def test_entre_dos_futuras_gana_la_mas_temprana(self) -> None:
        pronto = ResolvedDeadline(date(2026, 9, 30), "texto", 0.85)
        tarde = ResolvedDeadline(date(2026, 11, 30), "texto", 0.85)
        assert better(tarde, pronto, today=TODAY) is pronto

    def test_el_rango_sigue_mandando_sobre_la_vigencia(self) -> None:
        """Una fecha del registro, aunque esté pasada, sigue siendo mejor dato
        que una deducida de un PDF."""
        registro_pasado = ResolvedDeadline(date(2026, 3, 31), "registro", 1.0)
        texto_futuro = ResolvedDeadline(date(2026, 11, 30), "texto", 0.9)
        assert better(registro_pasado, texto_futuro, today=TODAY) is registro_pasado

    def test_sin_today_se_mantiene_el_comportamiento_de_antes(self) -> None:
        pasada = ResolvedDeadline(date(2026, 3, 31), "texto", 0.85)
        futura = ResolvedDeadline(date(2026, 11, 30), "texto", 0.85)
        assert better(futura, pasada) is pasada


class TestA7SeleccionPositiva:
    """Se acepta por el apartado del que cuelga, no se rechaza por el olor.

    La lista negra sobre lenguaje natural no puede separar la cláusula buena de
    su vecindario: la de la opp 20 —«El plazo para la presentación de
    solicitudes será de veinte días hábiles»— caía por la palabra «subsanación»,
    que está en SU PROPIO TÍTULO, «IV.-Solicitud, plazo de presentación,
    documentación y subsanación de errores». Ninguna ventana arregla eso; el
    epígrafe sí, porque dice de qué va el apartado.

    Los textos son literales de los documentos de esas convocatorias.
    """

    def test_opp20_el_epigrafe_romano_rescata_la_clausula(self) -> None:
        """El caso del encargo: la fecha correcta es el 11/08/2026 y salía
        2027-07-14, de una cláusula sobre publicar evaluaciones."""
        texto = (
            "IV.-Solicitud, plazo de presentación, documentación y subsanación de "
            "\nerrores \n1.-Modelo y modo de presentación de solicitudes, "
            "documentación y subsanación de \nerrores \n1. El plazo para la "
            "presentación de solicitudes será de veinte días hábiles contados a "
            "partir \ndel día siguiente al de la publicación del extracto de esta "
            "convocatoria en el BOE."
        )
        assert _fecha(texto, base_date=date(2026, 7, 14)) == date(2026, 8, 11)

    def test_articulo_con_ordinal_escrito(self) -> None:
        """«Artículo tercero» (opp 34, estilo BOE). La forma `artículo 3` ya se
        reconocía; la del ordinal escrito era la que faltaba."""
        texto = (
            "Artículo tercero. Presentación de solicitudes.\n"
            "Una vez resuelta la concesión y notificada la resolución, el plazo "
            "de presentación de solicitudes será de quince días hábiles."
        )
        assert _fecha(texto, base_date=BASE) == date(2026, 9, 2)

    def test_sin_epigrafe_manda_la_lista_negra(self) -> None:
        """LA RESTRICCIÓN. La numeración simple no abre apartado reconocible, y
        ahí sigue decidiendo el catálogo de siempre — que es lo que conserva las
        opps 85 y 91, correctas hoy por ese camino.

        Si la selección positiva las dejara mudas, el cambio perdería
        verdaderos positivos y no valdría nada.
        """
        texto = (
            "2. El plazo de presentación será de 30 días naturales a partir del "
            "día siguiente a la publicación de la convocatoria en el BOP."
        )
        assert _fecha(texto, base_date=BASE) == date(2026, 9, 11)

    def test_el_periodo_de_justificacion_sigue_fuera(self) -> None:
        """Colgar de «Décimo. Justificación de los gastos y pagos» no es colgar
        del apartado de solicitudes, así que la guarda de ejecución sigue
        entera: es la fecha que se colaba en la opp 54 al ensanchar la regex
        compartida."""
        texto = (
            "Décimo. Justificación de los gastos y pagos.\n"
            "El periodo de ejecución de los proyectos finalizará el 31 de "
            "diciembre de 2026."
        )
        assert _fecha(texto, base_date=BASE) is None

    def test_la_delegacion_no_la_levanta_el_epigrafe(self) -> None:
        """Un plazo delegado sigue sin ser un plazo aunque cuelgue del apartado
        de solicitudes: no dice cuánto, dice quién lo dirá."""
        texto = (
            "Artículo tercero. Presentación de solicitudes.\n"
            "Las solicitudes se presentarán en el plazo que se determine en la "
            "correspondiente convocatoria, que será como mínimo de cinco días."
        )
        assert _fecha(texto, base_date=BASE) is None
