"""
tests/test_propiedades.py - Pruebas de propiedades del core financiero (Hypothesis).

En vez de ejemplos escritos a mano, Hypothesis genera miles de entradas al azar y busca una que rompa la regla.
Si encuentra una, la reduce al caso más pequeño y lo imprime. Sin red ni navegador.

Ejecutar (necesita `pip install hypothesis`): python3 tests/test_propiedades.py
"""

import calendar
import os
import sys
import time
from datetime import date, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("JWT_SECRET_KEY", "k" * 48)

from hypothesis import HealthCheck, given, settings, strategies as st  # noqa: E402

import finanzas_core as core  # noqa: E402
from dinero import a_centavos  # noqa: E402

AJUSTES = settings(max_examples=int(os.environ.get("PROPIEDADES_EJEMPLOS", "1500")), deadline=None,
                   suppress_health_check=[HealthCheck.too_slow])

centavos = st.integers(min_value=0, max_value=10**12)          # hasta 10 mil millones de pesos
fechas = st.dates(min_value=date(2000, 1, 1), max_value=date(2100, 12, 31))


@st.composite
def porcentajes_que_suman_100(draw):
    """De 1 a 12 porcentajes con dos decimales que suman exactamente 100."""
    n = draw(st.integers(min_value=1, max_value=12))
    cortes = sorted(draw(st.lists(st.integers(0, 10000), min_size=n - 1, max_size=n - 1)))
    puntos = [0] + cortes + [10000]
    return [(puntos[i + 1] - puntos[i]) / 100 for i in range(n)]


# ---------- dinero ----------

@AJUSTES
@given(centavos)
def propiedad_ida_y_vuelta_de_centavos(c):
    """Pesos con dos decimales -> centavos -> pesos no pierde nada."""
    assert a_centavos(c / 100) == c


@AJUSTES
@given(st.integers(min_value=1, max_value=10**11), porcentajes_que_suman_100())
def propiedad_el_reparto_suma_exactamente_el_total(c, pcts):
    partes = core.repartir_en_centavos(c / 100, pcts)
    assert len(partes) == len(pcts)
    assert sum(a_centavos(p) for p in partes) == c, (c, pcts, partes)
    assert all(a_centavos(p) >= 0 for p in partes)


@AJUSTES
@given(st.integers(min_value=1, max_value=10**11), porcentajes_que_suman_100())
def propiedad_el_reparto_no_se_desvia_mas_de_un_centavo_de_lo_exacto(c, pcts):
    partes = core.repartir_en_centavos(c / 100, pcts)
    for p, parte in zip(pcts, partes):
        assert abs(a_centavos(parte) - c * p / 100) <= 1 + 1e-6, (c, p, parte)


@AJUSTES
@given(st.integers(min_value=1, max_value=10**10), st.integers(min_value=1, max_value=60))
def propiedad_las_cuotas_a_meses_suman_el_total_o_se_rechazan(c, meses):
    total = c / 100
    try:
        core.validar_compra_msi(total, meses)
    except ValueError:
        return          # demasiado pequeña: rechazada, nunca guardada con una cuota en cero o negativa
    cuota = a_centavos(core.cuota_msi(total, meses))
    ultima = c - cuota * (meses - 1)
    assert cuota >= 1 and ultima >= 1, (c, meses, cuota, ultima)
    assert cuota * (meses - 1) + ultima == c
    assert abs(ultima - cuota) <= meses, (c, meses, cuota, ultima)   # el ajuste del redondeo es pequeño


# ---------- monedas ----------

tasas = st.floats(min_value=0.5, max_value=500, allow_nan=False, allow_infinity=False)


@AJUSTES
@given(st.integers(min_value=0, max_value=10**11), tasas, tasas,
       st.sampled_from(["MXN", "USD", "EUR"]), st.sampled_from(["MXN", "USD", "EUR"]))
def propiedad_convertir_ida_y_vuelta_conserva_el_monto(c, t_mxn, t_eur, a, b):
    monto = c / 100
    ida = core.convertir(monto, a, b, t_mxn, t_eur)
    vuelta = core.convertir(ida, b, a, t_mxn, t_eur)
    assert abs(vuelta - monto) <= max(1e-6, abs(monto) * 1e-9), (monto, a, b, ida, vuelta)


@AJUSTES
@given(st.integers(min_value=1, max_value=10**9), tasas, st.sampled_from(["MXN", "USD"]))
def propiedad_un_monto_en_euros_sin_tasa_no_se_valua_a_valor_nominal(c, t_mxn, otra):
    for tasa in (None, 0, -1, float("nan")):
        for par in ((("EUR", otra)), ((otra, "EUR"))):
            try:
                core.convertir(c / 100, par[0], par[1], t_mxn, tasa)
            except ValueError:
                continue
            raise AssertionError(f"convirtió {par} con tasa EUR {tasa!r} sin avisar")


# ---------- fechas ----------

def _es_quincena(f):
    return f.day == 15 or f.day == calendar.monthrange(f.year, f.month)[1]


@AJUSTES
@given(fechas)
def propiedad_primera_fecha_quincenal(desde):
    f = core.primera_fecha_quincenal(desde)
    assert f >= desde and _es_quincena(f)
    assert (f - desde).days <= 16
    # es la primera: ninguna quincena en [desde, f)
    d = desde
    while d < f:
        assert not _es_quincena(d), (desde, f, d)
        d += timedelta(days=1)


@AJUSTES
@given(fechas, st.sampled_from(["semanal", "quincenal", "mensual"]), st.integers(min_value=1, max_value=31))
def propiedad_siguiente_fecha_avanza_sin_saltarse_ocurrencias(f, frecuencia, dia):
    if frecuencia == "mensual":
        f = f.replace(day=min(dia, calendar.monthrange(f.year, f.month)[1]))
    sig = core.siguiente_fecha(f, frecuencia, dia)
    assert sig > f
    dias = (sig - f).days
    if frecuencia == "semanal":
        assert dias == 7
    elif frecuencia == "quincenal":
        assert 1 <= dias <= 16 and _es_quincena(sig)
        assert not any(_es_quincena(f + timedelta(days=k)) for k in range(1, dias)), (f, sig)
    else:
        assert 28 <= dias <= 62, (f, sig, dia)
        meses = (sig.year - f.year) * 12 + sig.month - f.month
        assert meses == 1, (f, sig, dia)
        assert sig.day == min(dia, calendar.monthrange(sig.year, sig.month)[1]), (f, sig, dia)


@AJUSTES
@given(fechas, st.sampled_from(["semanal", "quincenal", "mensual"]), st.integers(min_value=1, max_value=31),
       st.integers(min_value=0, max_value=800))
def propiedad_proxima_fecha_vigente_no_cobra_en_el_pasado_ni_se_salta_una_fecha(f, frecuencia, dia, atraso):
    if frecuencia == "mensual":
        f = f.replace(day=min(dia, calendar.monthrange(f.year, f.month)[1]))
    hoy = f + timedelta(days=atraso)
    prox = core.proxima_fecha_vigente(f, frecuencia, dia, hoy)
    assert prox >= hoy
    if f >= hoy:
        assert prox == f                         # ya vigente: no se mueve
        return
    previa = f                                   # la ocurrencia anterior a prox sigue la cadena y es < hoy
    while True:
        sig = core.siguiente_fecha(previa, frecuencia, dia)
        if sig >= hoy:
            assert sig == prox
            break
        previa = sig


# ---------- con base de datos (migraciones reales, en memoria) ----------

import sqlite3  # noqa: E402

from database import apply_lazy_migrations, configure_sqlite_pragmas  # noqa: E402
from dinero import fabrica_filas  # noqa: E402

FRECUENCIAS = ["semanal", "quincenal", "mensual"]


def _bd():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = fabrica_filas
    configure_sqlite_pragmas(conn)
    apply_lazy_migrations(conn)
    return conn


def _alta_fijo(conn, tipo, c, frecuencia, dia, proxima, total=None, monto_total=None):
    conn.execute(
        "INSERT INTO recurrentes (descripcion, tipo, monto, frecuencia, dia, proxima_fecha, total_cuotas, monto_total, categoria_id, activo) "
        "VALUES ('f', ?, ?, ?, ?, ?, ?, ?, 1, 1)",
        (tipo, c, frecuencia, dia, proxima.isoformat(), total, None if monto_total is None else monto_total))


fijo = st.fixed_dictionaries({
    "tipo": st.sampled_from(["ingreso", "gasto"]),
    "c": st.integers(min_value=1, max_value=10**8),
    "frecuencia": st.sampled_from(FRECUENCIAS),
    "dia": st.integers(min_value=1, max_value=31),
    "inicio": st.dates(min_value=date(2025, 1, 1), max_value=date(2026, 12, 31)),
})


@settings(parent=AJUSTES, max_examples=300)
@given(st.lists(fijo, min_size=1, max_size=5), st.dates(min_value=date(2026, 1, 1), max_value=date(2026, 12, 31)))
def propiedad_materializar_es_idempotente_exacto_y_nunca_toca_el_futuro(fijos, hoy):
    conn = _bd()
    for f in fijos:
        inicio = f["inicio"]
        if f["frecuencia"] == "mensual":
            inicio = inicio.replace(day=min(f["dia"], calendar.monthrange(inicio.year, inicio.month)[1]))
        _alta_fijo(conn, f["tipo"], f["c"], f["frecuencia"], f["dia"], inicio)
    conn.commit()
    creadas = core.materializar_recurrentes(conn, hoy)
    conn.commit()
    filas = conn.execute("SELECT fecha, recurrente_id FROM transacciones").fetchall()
    assert creadas == len(filas)
    assert all(fila["fecha"] <= hoy.isoformat() for fila in filas)
    for rec in conn.execute("SELECT * FROM recurrentes").fetchall():
        assert rec["proxima_fecha"] > hoy.isoformat(), dict(rec)
    # segunda pasada: nada nuevo
    assert core.materializar_recurrentes(conn, hoy) == 0
    assert conn.execute("SELECT COUNT(*) FROM transacciones").fetchone()[0] == len(filas)
    # nunca dos cargos del mismo fijo en la misma fecha
    repetidos = conn.execute("SELECT recurrente_id, fecha, COUNT(*) n FROM transacciones GROUP BY recurrente_id, fecha HAVING n > 1").fetchall()
    assert not repetidos, [dict(r) for r in repetidos]


@settings(parent=AJUSTES, max_examples=300)
@given(st.integers(min_value=2, max_value=24), st.integers(min_value=200, max_value=10**8), st.sampled_from(FRECUENCIAS),
       st.dates(min_value=date(2025, 1, 1), max_value=date(2026, 1, 1)))
def propiedad_una_compra_a_meses_cobra_exactamente_el_total(meses, total_c, frecuencia, inicio):
    try:
        core.validar_compra_msi(total_c / 100, meses)
    except ValueError:
        return
    conn = _bd()
    cuota_c = a_centavos(core.cuota_msi(total_c / 100, meses))
    _alta_fijo(conn, "gasto", cuota_c, frecuencia, inicio.day, inicio, total=meses, monto_total=total_c)
    conn.commit()
    hoy = date(2100, 1, 1)
    core.materializar_recurrentes(conn, hoy)
    cobrado = conn.execute("SELECT COALESCE(SUM(monto), 0), COUNT(*) FROM transacciones").fetchone()
    assert cobrado[1] == meses, cobrado[1]
    assert cobrado[0] == total_c, (cobrado[0], total_c)


@st.composite
def movimientos_historia(draw):
    n = draw(st.integers(min_value=0, max_value=40))
    return [(draw(st.dates(min_value=date(2026, 1, 1), max_value=date(2026, 12, 31))),
             draw(st.sampled_from(["ingreso", "gasto"])), draw(st.integers(min_value=1, max_value=10**7))) for _ in range(n)]


@settings(parent=AJUSTES, max_examples=400)
@given(movimientos_historia(), st.dates(min_value=date(2026, 1, 1), max_value=date(2026, 12, 31)),
       st.one_of(st.none(), st.tuples(st.sampled_from(FRECUENCIAS), st.integers(min_value=1, max_value=31), st.dates(min_value=date(2026, 1, 1), max_value=date(2027, 3, 1)))))
def propiedad_el_historial_cubre_el_tiempo_sin_huecos_y_suma_lo_mismo_que_los_movimientos(movs, hoy, ingreso_fijo):
    conn = _bd()
    for f, tipo, c in movs:
        conn.execute("INSERT INTO transacciones (fecha, monto, tipo, categoria_id) VALUES (?, ?, ?, 1)", (f.isoformat(), c, tipo))
    if ingreso_fijo:
        frecuencia, dia, prox = ingreso_fijo
        if frecuencia == "mensual":
            prox = prox.replace(day=min(dia, calendar.monthrange(prox.year, prox.month)[1]))
        _alta_fijo(conn, "ingreso", 100000, frecuencia, dia, prox)
    conn.commit()
    h = core.historial_por_periodos(conn, hoy, maximo=10**6)
    periodos = list(reversed(h["periodos"]))                      # cronológico
    if not movs:
        assert periodos == []
        return
    for a, b in zip(periodos, periodos[1:]):                      # sin huecos ni traslapes
        assert date.fromisoformat(b["inicio"]) == date.fromisoformat(a["fin"]) + timedelta(days=1), (a, b)
    assert all(p["inicio"] <= p["fin"] for p in periodos)
    assert sum(1 for p in periodos if p["en_curso"]) <= 1
    for tipo, clave in (("ingreso", "ingresos"), ("gasto", "gastos")):
        esperado = sum(c for _, t, c in movs if t == tipo) / 100
        assert abs(sum(p[clave] for p in periodos) - esperado) < 0.005, (tipo, esperado, h)
    for f, tipo, c in movs:                                       # cada movimiento cae en un periodo
        assert any(p["inicio"] <= f.isoformat() <= p["fin"] for p in periodos), f


@st.composite
def operaciones(draw):
    return draw(st.lists(st.tuples(
        st.sampled_from(["ingreso", "gasto", "borrar", "editar"]),
        st.integers(min_value=0, max_value=60),                    # dia (desplazamiento desde el 1 de octubre)
        st.integers(min_value=1, max_value=500000),                 # centavos
        st.integers(min_value=0, max_value=1000),                   # elige un movimiento existente
        st.integers(min_value=0, max_value=60)), min_size=1, max_size=40))


@settings(parent=AJUSTES, max_examples=400)
@given(operaciones())
def propiedad_ninguna_operacion_validada_deja_el_saldo_negativo_en_ninguna_fecha(ops):
    conn = _bd()
    cur = conn.cursor()
    base = date(2026, 10, 1)

    def revisar():
        fechas = [r[0] for r in cur.execute("SELECT DISTINCT fecha FROM transacciones").fetchall()]
        for f in fechas:
            saldo = core.balance_disponible_a_fecha(cur, f) - core.obtener_total_apartados(cur, f)
            assert saldo >= -0.005, f"saldo negativo el {f}: {saldo}"

    for tipo, d, c, quien, d2 in ops:
        fecha = (base + timedelta(days=d)).isoformat()
        ids = [r[0] for r in cur.execute("SELECT id FROM transacciones ORDER BY id").fetchall()]
        try:
            if tipo == "ingreso":
                cur.execute("INSERT INTO transacciones (fecha, monto, tipo, categoria_id) VALUES (?, ?, 'ingreso', 1)", (fecha, c))
            elif tipo == "gasto":
                core.validar_saldo_disponible_fecha(cur, fecha, c / 100, "gasto")
                cur.execute("INSERT INTO transacciones (fecha, monto, tipo, categoria_id) VALUES (?, ?, 'gasto', 1)", (fecha, c))
            elif tipo == "borrar" and ids:
                i = ids[quien % len(ids)]
                core.validar_eliminacion_transaccion(cur, i)
                cur.execute("DELETE FROM transacciones WHERE id = ?", (i,))
            elif tipo == "editar" and ids:
                i = ids[quien % len(ids)]
                fila = cur.execute("SELECT tipo FROM transacciones WHERE id = ?", (i,)).fetchone()
                nueva = (base + timedelta(days=d2)).isoformat()
                core.validar_edicion_transaccion(cur, i, nueva, c / 100, fila["tipo"])
                cur.execute("UPDATE transacciones SET fecha = ?, monto = ? WHERE id = ?", (nueva, c, i))
        except ValueError:
            pass                                                   # rechazada: el estado no cambia
        revisar()


# ---------- auditoría de diciembre (Fase 5): periodos, MSI, portafolio, reparto, ventanas, metas ----------

@st.composite
def escenario_de_periodos(draw):
    movs = draw(st.lists(st.tuples(st.dates(min_value=date(2026, 6, 1), max_value=date(2027, 6, 30)), st.sampled_from(["ingreso", "gasto"]),
                                   st.integers(min_value=1, max_value=10**7)), max_size=15))
    ingreso = draw(st.one_of(st.none(), st.tuples(st.sampled_from(FRECUENCIAS), st.integers(min_value=1, max_value=31),
                                                  st.dates(min_value=date(2026, 6, 1), max_value=date(2027, 3, 1)))))
    hoy = draw(st.dates(min_value=date(2026, 8, 1), max_value=date(2027, 5, 31)))
    n = draw(st.integers(min_value=1, max_value=8))
    return movs, ingreso, hoy, n


@settings(parent=AJUSTES, max_examples=300)
@given(escenario_de_periodos())
def propiedad_los_periodos_encadenan_cruzan_el_ano_y_el_actual_contiene_hoy(esc):
    movs, ingreso, hoy, n = esc
    conn = _bd()
    for f, tipo, c in movs:
        conn.execute("INSERT INTO transacciones (fecha, monto, tipo, categoria_id) VALUES (?, ?, ?, 1)", (f.isoformat(), c, tipo))
    if ingreso:
        frecuencia, dia, prox = ingreso
        if frecuencia == "mensual":
            prox = prox.replace(day=min(dia, calendar.monthrange(prox.year, prox.month)[1]))
        _alta_fijo(conn, "ingreso", 100000, frecuencia, dia, prox)
    conn.commit()
    periodos = core.calcular_periodos(conn, hoy, n)["periodos"]
    assert len(periodos) == n
    assert periodos[0]["inicio"] <= hoy.isoformat() <= periodos[0]["fin"], (hoy, periodos[0])
    assert [p["en_curso"] for p in periodos] == [True] + [False] * (n - 1)
    for i, p in enumerate(periodos):
        assert round(p["saldo_inicial"] + p["remanente"], 2) == p["saldo_final"], p
        assert p["inicio"] <= p["fin"]
        if i:
            assert p["saldo_inicial"] == periodos[i - 1]["saldo_final"]
            assert date.fromisoformat(p["inicio"]) == date.fromisoformat(periodos[i - 1]["fin"]) + timedelta(days=1), (periodos[i - 1], p)
    fijos = core.fijos_por_periodo(conn, hoy, min(n, 3))["periodos"]
    for anterior, siguiente in zip(fijos, fijos[1:]):
        assert anterior["totales"]["saldo_al_cierre"] == siguiente["totales"]["saldo_inicial"]
    for p in fijos:
        assert round(p["totales"]["saldo_inicial"] + p["totales"]["libre"], 2) == p["totales"]["saldo_al_cierre"], p["totales"]


@settings(parent=AJUSTES, max_examples=300)
@given(st.integers(min_value=2, max_value=24), st.integers(min_value=200, max_value=10**8), st.sampled_from(FRECUENCIAS),
       st.dates(min_value=date(2026, 1, 1), max_value=date(2027, 12, 31)), st.data())
def propiedad_una_msi_programa_exactamente_sus_cuotas_restantes(meses, total_c, frecuencia, inicio, data):
    generadas = data.draw(st.integers(min_value=0, max_value=meses - 1))
    cuota_c = total_c // meses
    if cuota_c < 1:
        return
    fila = {"frecuencia": frecuencia, "dia": inicio.day, "monto": cuota_c / 100, "monto_total": total_c / 100,
            "total_cuotas": meses, "cuotas_generadas": generadas, "proxima_fecha": inicio.isoformat()}
    ocurrencias = list(core._ocurrencias_programadas([fila], date(2100, 12, 31)))
    assert len(ocurrencias) == meses - generadas
    assert sum(a_centavos(importe) for _, _, importe in ocurrencias) == total_c - generadas * cuota_c
    fechas_ocurrencias = [f for _, f, _ in ocurrencias]
    assert fechas_ocurrencias == sorted(set(fechas_ocurrencias))
    assert all(importe > 0 for _, _, importe in ocurrencias)


@settings(parent=AJUSTES, max_examples=400)
@given(st.lists(st.tuples(st.floats(min_value=0.01, max_value=500, allow_nan=False).map(lambda x: round(x, 4)),
                          st.floats(min_value=0.01, max_value=9000, allow_nan=False).map(lambda x: round(x, 2)),
                          st.sampled_from(["USD", "MXN", "EUR"])), max_size=8),
       st.sampled_from(["USD", "MXN", "EUR"]), st.floats(min_value=10, max_value=30, allow_nan=False), st.floats(min_value=0.5, max_value=1.5, allow_nan=False))
def propiedad_el_resumen_valua_las_inversiones_igual_que_el_portafolio(posiciones, base, t_mxn, t_eur):
    conn = _bd()
    for i, (cant, precio, moneda) in enumerate(posiciones):
        conn.execute("INSERT INTO inversiones (ticker, cantidad, precio_promedio, precio_actual, moneda) VALUES (?, ?, ?, ?, ?)",
                     (f"T{i}", cant, a_centavos(precio), a_centavos(precio), moneda))
    conn.commit()
    resumen = core.calcular_resumen(conn, base, t_mxn, date(2026, 12, 5), t_eur)
    filas = conn.execute("SELECT * FROM inversiones").fetchall()
    portafolio = core.valorar_posiciones(filas, base, t_mxn, t_eur)
    assert abs(resumen["inversiones"] - portafolio["resumen"]["total_valor_actual"]) < 0.005, (resumen["inversiones"], portafolio["resumen"]["total_valor_actual"])
    assert resumen["patrimonio_neto"] == round(resumen["apartados"] + resumen["inversiones"], 2) or abs(resumen["patrimonio_neto"] - resumen["apartados"] - resumen["inversiones"]) < 0.011


@settings(parent=AJUSTES, max_examples=400)
@given(st.lists(st.tuples(st.integers(min_value=0, max_value=10**9), st.sampled_from([None, "acciones", "bonos", "inmobiliario", "materias_primas", "cripto", "otro", "inventado"])), max_size=12))
def propiedad_los_pesos_por_tipo_suman_cien_y_los_valores_suman_el_total(items):
    posiciones = [{"ticker": f"T{i}", "valor_actual": c / 100, "tipo_activo": tipo} for i, (c, tipo) in enumerate(items)]
    filas = core.asignacion_por_tipo(posiciones)
    total_c = sum(c for c, _ in items)
    assert sum(a_centavos(f["valor"]) for f in filas) == total_c
    pesos = [f["peso_porcentaje"] for f in filas]
    if total_c > 0:
        assert a_centavos(sum(pesos)) == 10000, (pesos, items)
    else:
        assert all(p == 0 for p in pesos)
    assert pesos == sorted(pesos, reverse=True)
    assert sorted(t for f in filas for t in f["tickers"]) == sorted(p["ticker"] for p in posiciones)


@st.composite
def distribucion_guardada(draw):
    partes = draw(st.integers(min_value=1, max_value=5))
    config = [{"id": i + 1, "nombre": f"Q{i + 1}", "dia": draw(st.integers(min_value=1, max_value=28))} for i in range(partes)]
    modo = draw(st.sampled_from(["porcentajes", "montos", "ceros", "rara"]))
    if modo == "porcentajes":
        pcts = draw(porcentajes_que_suman_100().filter(lambda p: len(p) == partes))
        custom = [{"id": i + 1, "dia": config[i]["dia"], "porcentaje": pcts[i], "monto": 0} for i in range(partes)]
    elif modo == "montos":
        custom = [{"id": i + 1, "dia": config[i]["dia"], "monto": draw(st.integers(min_value=1, max_value=10**6)) / 100} for i in range(partes)]
    elif modo == "ceros":
        custom = [{"id": i + 1, "dia": config[i]["dia"], "monto": 0} for i in range(partes)]
    else:
        custom = draw(st.one_of(st.just([]), st.just("no json"), st.just("{}"), st.just("[1, 2]")))
    return config, custom, modo


@settings(parent=AJUSTES, max_examples=400)
@given(st.integers(min_value=1, max_value=10**8), distribucion_guardada())
def propiedad_la_distribucion_asimetrica_nunca_lanza_y_suma_el_total_cuando_puede(total_c, caso):
    config, custom, modo = caso
    total = total_c / 100
    guardada = custom if isinstance(custom, str) else __import__("json").dumps(custom)
    partes = core.calcular_distribucion_tarjeta_asimetrica(total, config, guardada)
    if modo in ("porcentajes", "montos"):
        assert sum(a_centavos(p["monto"]) for p in partes) == total_c, (total, custom, partes)
    for p in partes:
        if float(p.get("monto") or 0) <= 0:
            assert p.get("dia") is None, p


@settings(parent=AJUSTES, max_examples=500)
@given(st.sampled_from(FRECUENCIAS), st.integers(min_value=1, max_value=31), st.dates(min_value=date(2026, 1, 1), max_value=date(2027, 6, 30)),
       st.integers(min_value=0, max_value=200), st.integers(min_value=0, max_value=200))
def propiedad_los_cobros_en_ventana_cuentan_lo_mismo_que_enumerar(frecuencia, dia, proxima, desplazamiento, largo):
    if frecuencia == "mensual":
        proxima = proxima.replace(day=min(dia, calendar.monthrange(proxima.year, proxima.month)[1]))
    inicio = proxima + timedelta(days=desplazamiento)          # ventana desde la próxima fecha en adelante: se puede enumerar sin mirar atrás
    fin = inicio + timedelta(days=largo)
    esperado, f = 0, proxima
    while f <= fin:
        if f >= inicio:
            esperado += 1
        f = core.siguiente_fecha(f, frecuencia, dia)
    ingreso = {"proxima_fecha": proxima.isoformat(), "frecuencia": frecuencia, "dia": dia}
    assert core._cobros_en_ventana(ingreso, inicio, fin) == esperado, (ingreso, inicio, fin)
    assert core._cobros_en_ventana({"proxima_fecha": None, "frecuencia": frecuencia, "dia": dia}, inicio, fin) == 0


@settings(parent=AJUSTES, max_examples=400)
@given(st.sampled_from(FRECUENCIAS), st.integers(min_value=1, max_value=31), st.dates(min_value=date(2026, 3, 1), max_value=date(2027, 6, 30)),
       st.integers(min_value=-120, max_value=120), st.integers(min_value=0, max_value=120))
def propiedad_los_cobros_en_ventana_tambien_cuentan_los_que_ya_pasaron(frecuencia, dia, proxima, desplazamiento, largo):
    """Aunque la ventana empiece antes de la próxima fecha, cuenta los cobros del calendario (día a día), no solo los que siguen."""
    if frecuencia == "mensual":
        proxima = proxima.replace(day=min(dia, calendar.monthrange(proxima.year, proxima.month)[1]))
    elif frecuencia == "quincenal":
        ultimo = calendar.monthrange(proxima.year, proxima.month)[1]
        proxima = proxima.replace(day=15 if proxima.day <= 15 else ultimo)
    inicio = proxima + timedelta(days=desplazamiento)
    fin = inicio + timedelta(days=largo)

    def es_cobro(d):
        ultimo = calendar.monthrange(d.year, d.month)[1]
        if frecuencia == "semanal":
            return (d - proxima).days % 7 == 0
        if frecuencia == "quincenal":
            return d.day in (15, ultimo)
        return d.day == min(dia, ultimo)
    esperado = sum(1 for k in range((fin - inicio).days + 1) if es_cobro(inicio + timedelta(days=k)))
    ingreso = {"proxima_fecha": proxima.isoformat(), "frecuencia": frecuencia, "dia": dia}
    assert core._cobros_en_ventana(ingreso, inicio, fin) == esperado, (ingreso, inicio, fin)


@settings(parent=AJUSTES, max_examples=200)
@given(st.integers(min_value=1, max_value=500000), st.integers(min_value=0, max_value=500000), st.booleans())
def propiedad_pasar_un_gasto_a_una_meta_no_cambia_el_efectivo_y_devolverlo_deja_todo_igual(monto_c, ya_ahorrado_c, con_fijo):
    from routers.movimientos import PasarAMeta, SacarDeMeta, pasar_movimiento_a_meta, sacar_movimiento_de_meta
    conn = _bd()
    objetivo_c = (monto_c + ya_ahorrado_c) * 3 + 100     # la meta no se cumple: así no se cierra ni se quitan fijos
    conn.execute("INSERT INTO transacciones (fecha, monto, tipo, categoria_id) VALUES ('2026-01-01', ?, 'ingreso', 1)", (10**9,))
    conn.execute("INSERT INTO apartados (nombre, tipo, monto_actual, meta_monto) VALUES ('M', 'meta', ?, ?)", (ya_ahorrado_c, objetivo_c))
    if ya_ahorrado_c:
        conn.execute("INSERT INTO transacciones (fecha, monto, tipo, categoria_id, apartado_id, rubro) VALUES ('2026-01-02', ?, 'gasto', 1, 1, 'metas')", (ya_ahorrado_c,))
    conn.execute("INSERT INTO transacciones (fecha, monto, tipo, categoria_id, rubro) VALUES ('2026-02-01', ?, 'gasto', 1, 'normales')", (monto_c,))
    gasto = conn.execute("SELECT MAX(id) AS i FROM transacciones").fetchone()["i"]
    if con_fijo:
        conn.execute("INSERT INTO recurrentes (descripcion, tipo, monto, frecuencia, dia, proxima_fecha, categoria_id, apartado_id, activo) VALUES ('Aporte', 'gasto', 100, 'mensual', 1, '2027-03-01', 1, 1, 1)")
    conn.commit()
    cur = conn.cursor()
    efectivo = lambda: [core.balance_disponible_a_fecha(cur, f) for f in ("2026-01-01", "2026-01-15", "2026-02-01", "2026-12-31")]
    fila = lambda: {k: v for k, v in dict(conn.execute("SELECT * FROM transacciones WHERE id = ?", (gasto,)).fetchone()).items() if k != "version"}
    antes_efectivo, antes_fila, antes_total = efectivo(), fila(), core.obtener_total_apartados(cur)
    r = pasar_movimiento_a_meta(gasto, PasarAMeta(apartado_id=1), conn)
    assert efectivo() == antes_efectivo, "pasar a una meta no mueve el efectivo"
    assert a_centavos(core.obtener_total_apartados(cur)) == a_centavos(antes_total) + monto_c
    assert a_centavos(conn.execute("SELECT monto_actual / 100.0 AS m FROM apartados WHERE id = 1").fetchone()["m"]) == ya_ahorrado_c + monto_c
    assert r["nuevo_saldo"] == (ya_ahorrado_c + monto_c) / 100
    sacar_movimiento_de_meta(gasto, SacarDeMeta(), conn)
    assert efectivo() == antes_efectivo and fila() == antes_fila, "devolverlo deja todo como estaba"
    assert a_centavos(core.obtener_total_apartados(cur)) == a_centavos(antes_total)


@settings(parent=AJUSTES, max_examples=400)
@given(st.dictionaries(st.sampled_from(["VOO", "VUAAN", "VAGUN", "XUSEN", "BTC"]), st.integers(min_value=1, max_value=10**9), max_size=5),
       st.sampled_from(["VOO", "VUAAN", "VAGUN", "XUSEN", "BTC", "NUEVO"]), st.integers(min_value=1, max_value=10**9),
       st.sampled_from([None, "acciones", "bonos", "cripto"]))
def propiedad_comprar_no_baja_el_peso_de_lo_comprado_y_conserva_los_valores(antes, simbolo, costo, tipo_nuevo):
    r = core.pesos_tras_la_compra(antes, {}, simbolo, costo, tipo_nuevo)
    assert r["valor_despues_centavos"] == sum(antes.values()) + costo == r["valor_antes_centavos"] + costo
    comprada = next(f for f in r["posiciones"] if f["es_la_compra"])
    assert comprada["peso_despues_pct"] >= comprada["peso_antes_pct"] - 0.01
    n = len(r["posiciones"])
    assert abs(sum(f["peso_despues_pct"] for f in r["posiciones"]) - 100) <= 0.01 * n
    assert abs(sum(f["peso_despues_pct"] for f in r["por_tipo"]) - 100) <= 0.01 * len(r["por_tipo"])
    assert sum(round(f["valor_despues_mxn"] * 100) for f in r["posiciones"]) == r["valor_despues_centavos"]


@settings(parent=AJUSTES, max_examples=500)
@given(st.integers(min_value=0, max_value=10**6), st.integers(min_value=1, max_value=10**6), st.integers(min_value=1, max_value=10**6), st.integers(min_value=1, max_value=10**6))
def propiedad_una_compra_conserva_el_costo_total_y_el_promedio_queda_entre_los_dos_precios(c0, p0_c, n, p_c):
    p0, p = p0_c / 100, p_c / 100
    r = core.posicion_tras_compra(c0, p0, n, p, "compra")
    assert r["cantidad"] == c0 + n
    bajo, alto = (min(p0, p) if c0 else p), (max(p0, p) if c0 else p)
    assert bajo - 0.0001 <= r["precio_promedio"] <= alto + 0.0001, (r, p0, p)
    costo_antes, costo_compra = c0 * p0 + n * p, r["cantidad"] * r["precio_promedio"]
    assert abs(costo_compra - costo_antes) <= r["cantidad"] * 0.00005 + 1e-6, (costo_antes, costo_compra)
    assert core.posicion_tras_compra(c0, p0, n, p, "posicion_total") == {"cantidad": float(n), "precio_promedio": p}


def _todas():
    return [(n, f) for n, f in sorted(globals().items()) if n.startswith("propiedad_") and callable(f)]


if __name__ == "__main__":
    fallos = 0
    t0 = time.time()
    for nombre, prueba in _todas():
        t = time.time()
        try:
            prueba()
            print(f"  ok     {nombre} ({time.time() - t:.2f}s)")
        except Exception as error:      # noqa: BLE001
            fallos += 1
            print(f"  FALLA  {nombre}: {type(error).__name__}: {str(error)[:600]}")
    if fallos:
        print(f"[test_propiedades] {fallos} FALLA(S)")
        sys.exit(1)
    print(f"[test_propiedades] OK: {len(_todas())} propiedades ({time.time() - t0:.1f}s)")
