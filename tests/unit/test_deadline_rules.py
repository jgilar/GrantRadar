"""Catálogo de plazos y aritmética administrativa.

Las frases son del lenguaje real de convocatorias del BOE y del DOCM. Los casos
que deben RECHAZARSE valen tanto como los que deben resolverse: el catálogo sin
guardas negativas produce más ruido que señal, porque un PDF de bases está lleno
de fechas que no son el plazo.

`today` va siempre fijo por parámetro — con `date.today()` la suite se volvería
estacional y fallaría sola al cambiar de año.
"""

from __future__ import annotations

from datetime import date

import pytest

from grant_radar.deadline import rules

TODAY = date(2026, 8, 11)


class TestFechasExplicitas:
    @pytest.mark.parametrize(
        ("texto", "esperado"),
        [
            ("Fecha límite de presentación: 15/06/2026", date(2026, 6, 15)),
            (
                "Fecha límite de presentación de solicitudes: 30 de septiembre de 2026",
                date(2026, 9, 30),
            ),
            (
                "El plazo de presentación de solicitudes finalizará el 30 de "
                "septiembre de 2026.",
                date(2026, 9, 30),
            ),
            (
                "El plazo concluirá el 5 de octubre de 2026, a las 14:00 horas.",
                date(2026, 10, 5),
            ),
            (
                "Las solicitudes podrán presentarse hasta el 15 de junio de 2026, "
                "inclusive.",
                date(2026, 6, 15),
            ),
            (
                "Las solicitudes se presentarán hasta el 30/09/2026",
                date(2026, 9, 30),
            ),
            (
                "Último día para presentar solicitudes: 30 de junio de 2027",
                date(2027, 6, 30),
            ),
            (
                "El plazo de solicitud vence el 3-11-2026.",
                date(2026, 11, 3),
            ),
        ],
    )
    def test_patrones(self, texto: str, esperado: date) -> None:
        resolved = rules.extract_deadline_from_text(texto, today=TODAY)
        assert resolved.fecha == esperado
        assert resolved.origen == "texto"

    def test_rango_devuelve_la_segunda_fecha(self) -> None:
        texto = (
            "Las solicitudes se presentarán desde el 1 de septiembre y hasta el "
            "30 de septiembre de 2026."
        )
        assert rules.extract_deadline_from_text(texto, today=TODAY).fecha == date(
            2026, 9, 30
        )

    def test_sin_anio_asume_el_curso(self) -> None:
        texto = "El plazo de solicitud finaliza el 30 de septiembre."
        assert rules.extract_deadline_from_text(texto, today=TODAY).fecha == date(
            2026, 9, 30
        )

    def test_sin_anio_ya_pasado_rueda_al_siguiente(self) -> None:
        """Febrero ya quedó atrás en agosto: se refiere al año que viene."""
        texto = "El plazo de solicitud finaliza el 3 de febrero."
        assert rules.extract_deadline_from_text(texto, today=TODAY).fecha == date(
            2027, 2, 3
        )

    def test_el_contexto_de_plazo_sube_la_confianza(self) -> None:
        con = rules.extract_deadline_from_text(
            "Las solicitudes se presentarán hasta el 30 de septiembre de 2026.",
            today=TODAY,
        )
        sin = rules.extract_deadline_from_text(
            "La sede permanecerá abierta hasta el 30 de septiembre de 2026.",
            today=TODAY,
        )
        assert con.confianza > sin.confianza


class TestGuardasNegativas:
    """Lo que NO es un plazo, por muy fecha que sea."""

    @pytest.mark.parametrize(
        "texto",
        [
            # Fecha de la propia disposición: el falso positivo número uno.
            "Resolución de 05/08/2026, de la Consejería de Bienestar Social.",
            "Publicada en el DOCM núm. 152, de 8 de agosto de 2026.",
            "Orden de 3 de agosto de 2026 por la que se aprueban las bases.",
            # Fechas del proyecto, no de la solicitud.
            "El periodo subvencionable comprende los gastos realizados hasta el "
            "31 de diciembre de 2026.",
            "El plazo de justificación se extiende hasta el 31 de marzo de 2027.",
            "La ejecución deberá completarse hasta el 30 de junio de 2027.",
        ],
    )
    def test_no_producen_plazo(self, texto: str) -> None:
        assert not rules.extract_deadline_from_text(texto, today=TODAY).is_known

    def test_anio_demasiado_viejo_se_descarta(self) -> None:
        texto = "Las solicitudes se presentarán hasta el 15 de junio de 2019."
        assert not rules.extract_deadline_from_text(texto, today=TODAY).is_known

    def test_allow_past_levanta_el_suelo_de_anio(self) -> None:
        """Lo necesita el diff_engine: compara contra la edición del año pasado,
        donde una fecha vencida es el dato correcto y no un error de lectura."""
        texto = "El plazo de presentación finaliza hasta el 15 de mayo de 2024."
        assert not rules.extract_deadline_from_text(texto, today=TODAY).is_known
        assert rules.extract_deadline_from_text(
            texto, today=TODAY, allow_past=True
        ).fecha == date(2024, 5, 15)


class TestPlazosRelativos:
    BASE = date(2026, 8, 10)

    def test_dias_habiles_con_ancla_de_publicacion(self) -> None:
        texto = (
            "El plazo de presentación de solicitudes será de quince días hábiles "
            "a contar desde el día siguiente al de la publicación del extracto de "
            "esta resolución en el Diario Oficial de Castilla-La Mancha."
        )
        resolved = rules.extract_deadline_from_text(
            texto, today=TODAY, base_date=self.BASE
        )
        assert resolved.origen == "derivado"
        # 15 hábiles desde el lunes 10-ago (sin festivos fijos por medio).
        assert resolved.fecha == date(2026, 8, 31)

    def test_un_mes_desde_la_publicacion(self) -> None:
        texto = (
            "Las solicitudes se presentarán en el plazo de un mes a partir de la "
            "publicación de esta convocatoria en el BOE."
        )
        resolved = rules.extract_deadline_from_text(
            texto, today=TODAY, base_date=self.BASE
        )
        assert resolved.fecha == date(2026, 9, 10)

    def test_sin_ancla_baja_la_confianza(self) -> None:
        con = rules.extract_deadline_from_text(
            "El plazo será de 20 días naturales a contar desde su publicación.",
            today=TODAY,
            base_date=self.BASE,
        )
        sin = rules.extract_deadline_from_text(
            "El plazo de presentación será de 20 días naturales.",
            today=TODAY,
            base_date=self.BASE,
        )
        assert con.confianza > sin.confianza

    def test_numerales_escritos(self) -> None:
        texto = "El plazo de presentación será de veinte días naturales desde la publicación."
        resolved = rules.extract_deadline_from_text(
            texto, today=TODAY, base_date=self.BASE
        )
        assert resolved.fecha == date(2026, 8, 31)   # 30-ago cae domingo → lunes

    def test_dias_a_secas_se_cuentan_como_habiles(self) -> None:
        """Art. 30.2 de la Ley 39/2015: un «días» sin cualificar es hábil.

        Antes se computaban naturales a propósito, para adelantar la fecha. La
        auditoría de agosto de 2026 enseñó el precio: 31 de las 55 fechas
        deducidas salieron ya vencidas, y una fecha adelantada no mete prisa —
        manda la convocatoria al bloque de vencidas del final del correo, que es
        donde no mira nadie. La lectura la sigue penalizando la confianza.
        """
        terms = rules.find_relative_terms(
            "El plazo de presentación de solicitudes será de 10 días."
        )
        assert terms and terms[0].unidad == "dias_habiles"

    def test_la_unidad_no_escrita_vale_menos_que_la_impresa(self) -> None:
        """«10 días» y «10 días hábiles» ahora computan igual, pero no valen lo
        mismo: en el primero la unidad la pone la ley, no el documento."""
        a_secas = rules.find_relative_terms(
            "El plazo de presentación de solicitudes será de 10 días desde la publicación."
        )
        explicito = rules.find_relative_terms(
            "El plazo de presentación de solicitudes será de 10 días hábiles "
            "desde la publicación."
        )
        assert a_secas and explicito
        assert a_secas[0].unidad == explicito[0].unidad == "dias_habiles"
        assert a_secas[0].confianza < explicito[0].confianza

    def test_el_caso_opp_85_del_bop_de_toledo(self) -> None:
        """«QUINCE DÍAS» a secas desde la publicación, con ancla 24/06/2026.

        Del barrido de agosto de 2026. Con la lectura vieja (naturales) daba el
        09/07, ya vencido el día del correo; hábiles dan el 15/07, vivo.
        """
        resolved = rules.extract_deadline_from_text(
            "QUINCE DÍAS DESDE LA PUBLICACIÓN DEL EXTRACTO DE LA CONVOCATORIA "
            "EN EL BOP DE TOLEDO",
            today=date(2026, 6, 25),
            base_date=date(2026, 6, 24),
        )
        assert resolved.fecha == date(2026, 7, 15)

    def test_sin_fecha_base_no_se_inventa_nada(self) -> None:
        texto = "El plazo será de quince días hábiles desde la publicación."
        assert not rules.extract_deadline_from_text(texto, today=TODAY).is_known

    def test_la_base_estimada_penaliza_la_confianza(self) -> None:
        texto = "El plazo será de quince días hábiles desde la publicación."
        firme = rules.extract_deadline_from_text(
            texto, today=TODAY, base_date=self.BASE
        )
        estimada = rules.extract_deadline_from_text(
            texto, today=TODAY, base_date=self.BASE, base_is_estimated=True
        )
        assert estimada.confianza < firme.confianza
        assert "estimado" in estimada.evidencia


class TestExplicitoGanaADerivado:
    def test_una_fecha_escrita_no_la_mejora_ningun_calculo(self) -> None:
        texto = (
            "El plazo de presentación será de quince días hábiles desde la "
            "publicación. En todo caso, las solicitudes se admitirán hasta el "
            "20 de septiembre de 2026."
        )
        resolved = rules.extract_deadline_from_text(
            texto, today=TODAY, base_date=date(2026, 8, 10)
        )
        assert resolved.origen == "texto"
        assert resolved.fecha == date(2026, 9, 20)


class TestAritmetica:
    def test_dias_habiles_cruzan_el_fin_de_semana(self) -> None:
        # Viernes 14-ago + 15 hábiles.
        assert rules.add_business_days(date(2026, 8, 14), 15) == date(2026, 9, 4)

    def test_salta_festivo_de_fecha_fija(self) -> None:
        assert not rules.is_business_day(date(2026, 10, 12))   # Fiesta Nacional
        assert not rules.is_business_day(date(2026, 5, 31))    # Día de CLM
        # Del viernes 9-oct, 1 hábil son el lunes 12 (festivo) → martes 13.
        assert rules.add_business_days(date(2026, 10, 9), 1) == date(2026, 10, 13)

    def test_meses_de_fecha_a_fecha_clampean(self) -> None:
        assert rules.add_months_fecha_a_fecha(date(2026, 1, 31), 1) == date(2026, 2, 28)
        assert rules.add_months_fecha_a_fecha(date(2028, 1, 31), 1) == date(2028, 2, 29)

    def test_prorroga_al_siguiente_habil(self) -> None:
        assert rules.roll_to_next_business_day(date(2026, 8, 15)) == date(2026, 8, 17)
        assert rules.roll_to_next_business_day(date(2026, 8, 17)) == date(2026, 8, 17)

    def test_el_sesgo_es_un_suelo_nunca_un_techo(self) -> None:
        """Los festivos MUNICIPALES (dos al año, los fija cada ayuntamiento) no
        están en ningún catálogo, así que se siguen contando de menos días
        inhábiles y la fecha sale ANTES o igual que la real. Es la dirección
        segura: el aviso se adelanta, jamás se retrasa.

        Los móviles de Semana Santa sí se modelan ya — ver `TestCalendarioLaboral`.
        """
        base = date(2026, 3, 25)
        nuestra = rules.add_business_days(base, 15)
        # Con los dos festivos locales que no conocemos, el plazo real caería
        # dos días hábiles más tarde.
        real_con_festivos_locales = rules.add_business_days(base, 17)
        assert nuestra <= real_con_festivos_locales


class TestElDiaSiguienteSeCuentaUnaSolaVez:
    """El invariante que fija la convención de la fecha base.

    Con publicación P, «N días [hábiles|naturales] contados a partir del día
    siguiente al de la publicación» vence el día N contando P+1 como DÍA 1. Se
    calcula pasando P tal cual: la suma ya arranca en P+1. Sumarle un día a P
    antes de entrar aquí lo contaba dos veces y vencía un día tarde — es el bug
    que la auditoría de agosto de 2026 encontró en `resolver.base_date_for`.

    Los cuatro casos están verificados a mano contra el calendario de CLM.
    """

    @pytest.mark.parametrize(
        ("ancla", "cantidad", "unidad", "esperada"),
        [
            # BDNS 900123, DOCM del 28/07/2026: «15 días hábiles desde el día
            # siguiente a su publicación en el DOCM». El correo enseñó el 13/08.
            (date(2026, 7, 28), 15, "dias_habiles", date(2026, 8, 18)),
            # Art. 30.4: de fecha a fecha desde la publicación, sin +1.
            (date(2026, 6, 23), 1, "meses", date(2026, 7, 23)),
            # El +1 empujaba el vencimiento al sábado 25 y el art. 30.5 lo
            # prorrogaba al lunes: tres días de más sobre el viernes correcto.
            (date(2026, 7, 9), 15, "dias_naturales", date(2026, 7, 24)),
            (date(2026, 6, 24), 15, "dias_habiles", date(2026, 7, 15)),
        ],
    )
    def test_el_dia_1_es_el_siguiente_al_ancla(
        self, ancla: date, cantidad: int, unidad: rules.Unidad, esperada: date
    ) -> None:
        assert rules.compute_relative_deadline(
            cantidad=cantidad, unidad=unidad, base=ancla
        ) == esperada

    def test_quince_habiles_desde_el_docm_de_la_900123(self) -> None:
        """El caso real de punta a punta: del texto del plazo a la fecha.

        Es el que notificó la usuaria. Con la publicación del DOCM como ancla la
        fecha correcta es el 18/08/2026.
        """
        resolved = rules.extract_deadline_from_text(
            "15 días hábiles desde el día siguiente a su publicación en el DOCM",
            today=date(2026, 7, 29),
            base_date=date(2026, 7, 28),
            window=80,
        )
        assert resolved.origen == "derivado"
        assert resolved.fecha == date(2026, 8, 18)


class TestFechaDePublicacion:
    @pytest.mark.parametrize(
        ("texto", "esperado"),
        [
            ("DOCM Núm. 152 - 8 de agosto de 2026", date(2026, 8, 8)),
            ("BOE núm. 189, de 6 de agosto de 2026", date(2026, 8, 6)),
            ("AÑO XLV  Núm. 132 14 de julio de 2026 27058", date(2026, 7, 14)),
        ],
    )
    def test_lee_la_cabecera(self, texto: str, esperado: date) -> None:
        assert rules.find_publication_date(texto, today=TODAY) == esperado

    @pytest.mark.parametrize(
        "texto",
        [
            # La fecha de la disposición: se firma antes de publicarse.
            "Resolución de 05/08/2026, de la Consejería",
            # La firma del final, con su plaza delante.
            "Toledo, a 22 de julio de 2026\nLa Directora Gerente",
            # Una cita de otro boletín en mitad de una frase. La cabecera abre
            # línea; esto no la abre, y no es la publicación de este documento.
            "conforme a lo dispuesto en el DOCM núm. 140, de 24 de julio de 2026",
        ],
    )
    def test_lo_que_no_es_cabecera_no_es_ancla(self, texto: str) -> None:
        assert rules.find_publication_date(texto, today=TODAY) is None

    def test_ignora_lo_que_no_es_reciente(self) -> None:
        assert rules.find_publication_date(
            "BOE núm. 1, de 2 de enero de 2019", today=TODAY
        ) is None


class TestParseApiDate:
    @pytest.mark.parametrize(
        ("value", "esperado"),
        [
            ("2026-08-10", date(2026, 8, 10)),
            ("10/08/2026", date(2026, 8, 10)),
            ("2026-08-10T00:00:00", date(2026, 8, 10)),
            (None, None),
            ("", None),
            ("no es una fecha", None),
        ],
    )
    def test_formatos_del_registro(self, value: str | None, esperado: date | None) -> None:
        assert rules.parse_api_date(value) == esperado


class TestCalendarioLaboral:
    """El calendario sale de `holidays` (ES, subdivisión CM), no de una lista de
    fechas fijas copiada a mano. Lo que aporta son los festivos MÓVILES, que la
    versión anterior no modelaba."""

    def test_incluye_los_festivos_moviles_de_semana_santa(self) -> None:
        assert not rules.is_business_day(date(2026, 4, 2))   # Jueves Santo (CLM)
        assert not rules.is_business_day(date(2026, 4, 3))   # Viernes Santo

    def test_incluye_el_corpus_que_clm_conserva(self) -> None:
        assert not rules.is_business_day(date(2026, 6, 4))

    def test_sigue_saltando_los_de_fecha_fija(self) -> None:
        assert not rules.is_business_day(date(2026, 10, 12))
        assert not rules.is_business_day(date(2026, 1, 6))

    def test_el_calendario_es_por_año_no_una_lista_congelada(self) -> None:
        """Semana Santa se mueve: si estuviera hardcodeada, 2027 saldría mal."""
        assert rules.festivos(2026) != rules.festivos(2027)
        assert not rules.is_business_day(date(2027, 3, 26))  # Viernes Santo 2027

    def test_semana_santa_ya_no_se_cuenta_como_habil(self) -> None:
        """Antes se contaban de menos los inhábiles de Semana Santa y la fecha
        salía adelantada. En 2026 son TRES —Jueves y Viernes Santo, más el Lunes
        de Pascua que CLM añade ese año—, así que el tramo que la cruza termina
        tres días hábiles más tarde que con la lista de fechas fijas."""
        base = date(2026, 3, 25)
        assert rules.add_business_days(base, 10) == date(2026, 4, 13)


class TestGuardasDelDocumentoCorrecto:
    """Los falsos positivos que solo aparecen al leer la CONVOCATORIA.

    Las bases reguladoras que se bajaban antes no traían ninguno de estos, así
    que el problema no se veía: el documento bueno enumera media docena de
    plazos y solo uno es el de presentar la solicitud.
    """

    def test_rechaza_el_plazo_de_subsanacion(self) -> None:
        texto = (
            "se requerirá a la entidad interesada por correo electrónico para "
            "que proceda, en el plazo de 10 días hábiles, a subsanar la falta "
            "o acompañar los documentos preceptivos."
        )
        assert rules.find_relative_terms(texto) == []

    def test_rechaza_el_plazo_del_recurso_de_alzada(self) -> None:
        texto = (
            "Contra dicha resolución podrá interponerse recurso de alzada ante "
            "la persona titular de la Consejería de Sanidad, en el plazo de un "
            "mes a contar desde el día siguiente a su notificación."
        )
        assert rules.find_relative_terms(texto) == []

    def test_rechaza_el_plazo_para_resolver_de_la_administracion(self) -> None:
        texto = (
            "El plazo máximo para emitir y notificar la resolución de concesión "
            "de las subvenciones será de seis meses, contado desde la fecha de "
            "publicación de la convocatoria en el Diario Oficial."
        )
        assert rules.find_relative_terms(texto) == []

    def test_rechaza_el_rango_de_ejecucion_por_su_epigrafe(self) -> None:
        """El dato que lo delata es el epígrafe, no lo que tiene pegado delante:
        entre «PLAZO DE EJECUCIÓN» y la fecha cabe una frase entera."""
        texto = (
            "CUARTA.- PLAZO DE EJECUCIÓN\n"
            "El plazo de ejecución de las actuaciones subvencionadas "
            "comprenderá desde el 1 de enero de 2025 hasta el 31 de diciembre "
            "de 2026, con carácter improrrogable."
        )
        assert rules.find_explicit_deadlines(texto, today=TODAY) == []

    def test_no_confunde_los_recursos_subvencionados_con_un_recurso_administrativo(self) -> None:
        """«los recursos destinados a la atención de personas con…» es el OBJETO
        de la subvención. Una guarda por la palabra «recurso» suelta se cargaba
        el plazo bueno de la BDNS 900123."""
        texto = (
            "una solicitud por cada uno de los recursos descritos en el "
            "apartado 1 del resuelvo tercero. 3. El plazo para la presentación "
            "de las solicitudes será de 15 días hábiles, contados a partir del "
            "día siguiente al de la publicación de esta convocatoria en el "
            "Diario Oficial de Castilla-La Mancha."
        )
        encontrados = rules.find_relative_terms(texto)
        assert [(c.cantidad, c.unidad) for c in encontrados] == [
            (15, "dias_habiles"), (15, "dias_habiles"),
        ]


class TestNumeracionSimple:
    """La forma de epígrafe que se dejó fuera al montar la selección positiva.

    Entró después de medirla sobre los 84 PDFs cacheados en producción: duplica
    las marcas de epígrafe y mueve dos plazos de 84, los dos a mejor. Los dos
    tests de aquí son las dos mitades de esa medición — lo que gana y lo que no
    puede volver a colar.
    """

    def test_selecciona_el_apartado_de_pedir(self) -> None:
        """La cláusula de la opp 86, con la redacción del DOCM.

        La fecha cuelga de «6. El plazo para la presentación de solicitudes…»,
        que sin esta forma no era ningún epígrafe: no lleva `º` ni decimal. Sin
        seleccionarlo ganaba «seis meses desde la notificación de la
        resolución», que es el plazo de otra cosa.
        """
        texto = (
            "se le tendrá por desistido de su solicitud, previa resolución "
            "expresa.\n"
            "6. El plazo para la presentación de solicitudes será de veinte "
            "días hábiles a contar desde el día siguiente al de la publicación "
            "de esta convocatoria y su extracto en el Diario Oficial de "
            "Castilla-La Mancha."
        )
        posicion = texto.index("veinte")
        assert rules._cuelga_de_apartado_de_solicitudes(texto, posicion)

    def test_no_selecciona_el_apartado_de_justificar(self) -> None:
        """La cláusula de la opp 75, que es el precio de la forma anterior.

        Con la numeración simple el «título» del apartado pasa a ser la frase
        entera, y «El plazo de presentación de la justificación» empieza igual
        que el de presentar la solicitud. Sin la mirada adelante, esta fecha
        —que es la de justificar— se elegía como plazo de pedir.
        """
        texto = (
            "a todos los efectos legales de conformidad con lo dispuesto en el "
            "artículo 28.7) de la LPAC.\n"
            "2.- El plazo de presentación de la justificación de la subvención "
            "finalizará el día 31 de agosto de 2027."
        )
        posicion = texto.index("31 de agosto")
        assert not rules._cuelga_de_apartado_de_solicitudes(texto, posicion)


class TestRedaccionesReales:
    """Formas verificadas en vivo sobre el catálogo de BDNS (2026-08-11)."""

    @pytest.mark.parametrize(
        ("texto", "cantidad", "unidad"),
        [
            # La de la 900123, tal cual la escribe la convocatoria.
            (
                "El plazo para la presentación de las solicitudes será de 15 "
                "días hábiles, contados a partir del día siguiente al de la "
                "publicación de esta convocatoria",
                15, "dias_habiles",
            ),
            # El registro repite la cifra entre paréntesis.
            (
                "El plazo de presentación de las solicitudes será de VEINTE "
                "(20) DÍAS HÁBILES, contados a partir del día siguiente a la "
                "fecha de publicación de la convocatoria",
                20, "dias_habiles",
            ),
            # `textFin` del registro, sin espacio tras la coma.
            (
                "15 días hábiles,contado desde el día siguiente a la "
                "publicacion de la convocatoria en el BOP",
                15, "dias_habiles",
            ),
            (
                "QUINCE DÍAS HÁBILES A PARTIR DEL DÍA SIGUIENTE A LA "
                "PUBLICACIÓN DEL EXTRACTO DE LA CONVOCATORIA",
                15, "dias_habiles",
            ),
            ("Transcurridos veinte días hábiles desde su publicación", 20, "dias_habiles"),
            (
                "20 días naturales a partir del día siguiente a la publicación "
                "en el B.O.P. de Ciudad Real",
                20, "dias_naturales",
            ),
        ],
    )
    def test_las_lee(self, texto: str, cantidad: int, unidad: str) -> None:
        mejor = rules.best_candidate(rules.find_relative_terms(texto))
        assert mejor is not None
        assert (mejor.cantidad, mejor.unidad) == (cantidad, unidad)

    def test_a_partir_del_dia_siguiente_ancla_igual_que_a_partir_de(self) -> None:
        """El límite de palabra caía entre «de» y «l», así que la redacción más
        frecuente de todas se quedaba sin ancla y con la confianza rebajada."""
        con_del = rules.best_candidate(rules.find_relative_terms(
            "20 días hábiles a partir del día siguiente al de la publicación"
        ))
        con_de = rules.best_candidate(rules.find_relative_terms(
            "20 días hábiles a partir de la publicación"
        ))
        assert con_del is not None and con_de is not None
        assert con_del.confianza == con_de.confianza

    @pytest.mark.parametrize(
        "texto", ["Sin plazo de solicitud", "No existe", "El previsto en las Normas Reguladoras"],
    )
    def test_las_coletillas_del_registro_no_inventan_plazo(self, texto: str) -> None:
        assert rules.find_relative_terms(texto) == []
        assert rules.find_explicit_deadlines(texto, today=TODAY) == []


class TestSiguientesALaPublicacion:
    """«N días siguientes a la publicación»: la otra forma del `textFin` del
    registro.

    El catálogo anclaba con «desde», «a partir de» y «a contar desde», pero no
    con «siguientes a», así que BDNS 905291 —«Hasta 15 días siguientes a la
    publicación del extracto de la convocatoria»— daba el plazo escrito y se
    quedaba en desconocido. Es la fuente más barata que hay: viaja en `raw_text`
    y no cuesta ni una descarga ni una llamada al modelo.
    """

    BASE = date(2026, 8, 10)

    @pytest.mark.parametrize(
        ("texto", "cantidad", "unidad"),
        [
            (
                # «días» a secas: hábiles por el art. 30.2. Lo que fija este caso
                # es el ancla («siguientes a»), no la unidad.
                "Hasta 15 días siguientes a la publicación del extracto de la convocatoria",
                15, "dias_habiles",
            ),
            (
                "20 días naturales siguientes a la publicación del extracto",
                20, "dias_naturales",
            ),
            (
                "10 días hábiles posteriores a la publicación del extracto en el BOP",
                10, "dias_habiles",
            ),
        ],
    )
    def test_las_lee(self, texto: str, cantidad: int, unidad: str) -> None:
        mejor = rules.best_candidate(rules.find_relative_terms(texto))
        assert mejor is not None
        assert (mejor.cantidad, mejor.unidad) == (cantidad, unidad)

    def test_produce_fecha(self) -> None:
        resolved = rules.extract_deadline_from_text(
            "Plazo de presentación: Hasta 20 días naturales siguientes a la "
            "publicación del extracto de la convocatoria",
            today=TODAY,
            base_date=self.BASE,
        )
        assert resolved.origen == "derivado"
        assert resolved.fecha == date(2026, 8, 31)

    def test_siguientes_al_dia_siguiente_ancla_igual(self) -> None:
        """Mismo `\\b` entre «a» y «l» que ya se arregló para «a partir del»: sin
        `al?` el ancla no dispara y la confianza baja sin motivo."""
        con_al = rules.best_candidate(rules.find_relative_terms(
            "15 días siguientes al día siguiente de la publicación en el DOCM"
        ))
        con_a = rules.best_candidate(rules.find_relative_terms(
            "15 días siguientes a la publicación en el DOCM"
        ))
        assert con_al is not None and con_a is not None
        assert con_al.confianza == con_a.confianza

    @pytest.mark.parametrize(
        "texto",
        [
            "Se requerirá al interesado para que en el plazo de diez días "
            "siguientes a la notificación subsane la solicitud.",
            "Podrá interponerse recurso de reposición en el plazo de un mes "
            "siguiente a la notificación de la resolución.",
            "La justificación se presentará en los tres meses siguientes a la "
            "finalización de la actividad subvencionada.",
            "Los gastos deberán realizarse en los seis meses siguientes a la "
            "concesión de la subvención.",
            "El plazo máximo para resolver será de seis meses siguientes a la "
            "publicación de la convocatoria.",
        ],
    )
    def test_no_abre_la_puerta_a_los_plazos_del_procedimiento(self, texto: str) -> None:
        """Ampliar el conector no puede colar subsanación, recurso, ejecución ni
        el plazo de la Administración para resolver."""
        resolved = rules.extract_deadline_from_text(
            texto, today=TODAY, base_date=self.BASE
        )
        assert resolved.fecha is None


class TestRangosQueNoSonPlazos:
    """Dos falsos positivos que aparecieron al empezar a leer el documento
    entero, los dos por confundir un rango con un cierre.

    Las guardas son ESTRUCTURALES —miden la forma del rango, no su vocabulario—
    justamente para no repetir el riesgo de las guardas por palabras: ampliar el
    vocabulario tumba plazos buenos, y perder una convocatoria es el error caro.
    """

    BASE = date(2026, 8, 10)

    def test_el_principio_de_un_rango_no_es_un_cierre(self) -> None:
        """«el último día del periodo 01/01/2026 al 31/12/2026» es un requisito
        de los beneficiarios; E6 se quedaba con el 01/01 y mandaba la
        convocatoria al bloque de vencidas."""
        resolved = rules.extract_deadline_from_text(
            "Personas inscritas como demandantes de empleo que el último día del "
            "periodo 01/01/2026 al 31/12/2026 sea menor de 30 años.",
            today=TODAY,
            base_date=self.BASE,
        )
        assert resolved.fecha is None

    def test_un_rango_de_casi_un_ano_no_es_una_ventana_de_solicitud(self) -> None:
        """«los mejores resultados desde el 1 de julio de 2025 al 1 de junio de
        2026» es la temporada que se valora, no el plazo para pedir."""
        resolved = rules.extract_deadline_from_text(
            "Se valorará el expediente deportivo dependiente de los mejores "
            "resultados obtenidos desde el 1 de julio de 2025 al 1 de junio de 2026.",
            today=TODAY,
            base_date=self.BASE,
        )
        assert resolved.fecha is None

    def test_tambien_cuando_el_rango_lo_muerde_hasta_el(self) -> None:
        """El mismo rango visto desde el extremo derecho: lo captura E3, que no
        lleva grupo de inicio, así que hay que buscarlo hacia atrás."""
        resolved = rules.extract_deadline_from_text(
            "Serán subvencionables las actuaciones desarrolladas desde el 1 de "
            "enero de 2026 hasta el 31 de diciembre de 2026.",
            today=TODAY,
            base_date=self.BASE,
        )
        assert resolved.fecha is None

    @pytest.mark.parametrize(
        ("texto", "esperada"),
        [
            (
                "Las solicitudes podrán presentarse desde el 1 de septiembre "
                "hasta el 15 de octubre de 2026.",
                date(2026, 10, 15),
            ),
            (
                "El plazo de presentación abarca desde el 20 de agosto de 2026 "
                "al 10 de septiembre de 2026.",
                date(2026, 9, 10),
            ),
            (
                "Último día para presentar solicitudes: 30 de septiembre de 2026.",
                date(2026, 9, 30),
            ),
            (
                "Podrán presentarse solicitudes hasta el 18 de agosto de 2026 "
                "a las 14:00 horas.",
                date(2026, 8, 18),
            ),
        ],
    )
    def test_las_ventanas_de_solicitud_de_verdad_siguen_pasando(
        self, texto: str, esperada: date
    ) -> None:
        resolved = rules.extract_deadline_from_text(
            texto, today=TODAY, base_date=self.BASE
        )
        assert resolved.fecha == esperada
