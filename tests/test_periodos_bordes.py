"""tests/test_periodos_bordes.py - Bordes de los periodos y del resumen que ninguna prueba afirmaba (auditoría de diciembre, Fase 5).

Cada caso tiene valores hechos a mano y nombra el mutante que mata. Sin red ni navegador: bases SQLite en memoria con las migraciones reales.
"""

import os
import sqlite3
import sys
from datetime import date

RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, RAIZ)
os.environ.setdefault("JWT_SECRET_KEY", "k" * 48)

from database import apply_lazy_migrations, configure_sqlite_pragmas  # noqa: E402
from dinero import a_centavos, fabrica_filas  # noqa: E402
from finanzas_core import (  # noqa: E402
    _ocurrencias_programadas,
    calcular_periodos,
    calcular_resumen,
    fijos_por_periodo,
    historial_por_periodos,
)


def _bd():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = fabrica_filas
    configure_sqlite_pragmas(conn)
    apply_lazy_migrations(conn)
    return conn


def _mov(conn, fecha, monto, tipo, **extra):
    campos = dict(fecha=fecha, monto=a_centavos(monto), tipo=tipo, categoria_id=1, rubro="ingreso" if tipo == "ingreso" else "normales")
    campos.update(extra)
    columnas = ", ".join(campos)
    conn.execute(f"INSERT INTO transacciones ({columnas}) VALUES ({', '.join('?' for _ in campos)})", tuple(campos.values()))
    conn.commit()


def _nomina(conn, proxima, frecuencia="quincenal", dia=15):
    conn.execute("INSERT INTO recurrentes (descripcion, tipo, monto, frecuencia, dia, proxima_fecha, categoria_id, activo) "
                 "VALUES ('Nómina', 'ingreso', ?, ?, ?, ?, 1, 1)", (a_centavos(10000), frecuencia, dia, proxima))
    conn.commit()


def test_hoy_es_dia_de_cobro_abre_el_periodo_nuevo_y_solo_ese_esta_en_curso():
    """`inicio <= hoy` y `cobro <= hoy` no se vuelven `<`: el día de pago el tablero ya está en el periodo nuevo."""
    conn = _bd()
    _nomina(conn, "2026-12-15")
    hoy = date(2026, 12, 15)
    periodos = calcular_periodos(conn, hoy, 3)["periodos"]
    assert periodos[0]["inicio"] == "2026-12-15" and periodos[0]["fin"] == "2026-12-30", periodos[0]
    assert [p["en_curso"] for p in periodos] == [True, False, False]
    fijos = fijos_por_periodo(conn, hoy, 2)
    assert fijos["periodos"][0]["inicio"] == "2026-12-15" and fijos["periodos"][0]["en_curso"] is True, fijos["periodos"][0]
    assert fijos["periodos"][1]["en_curso"] is False
    # El último día del periodo sigue siendo de ese periodo; al día siguiente, del otro
    ultimo = calcular_periodos(conn, date(2026, 12, 30), 2)["periodos"]
    assert [p["en_curso"] for p in ultimo] == [True, False], ultimo
    siguiente = calcular_periodos(conn, date(2026, 12, 31), 2)["periodos"]
    assert siguiente[0]["inicio"] == "2026-12-31" and siguiente[0]["en_curso"] is True, siguiente[0]


def test_sin_ingreso_fijo_los_periodos_y_el_historial_cruzan_de_diciembre_a_enero():
    conn = _bd()
    hoy = date(2026, 12, 15)
    periodos = calcular_periodos(conn, hoy, 3)["periodos"]
    assert [(p["inicio"], p["fin"]) for p in periodos] == [
        ("2026-12-01", "2026-12-31"), ("2027-01-01", "2027-01-31"), ("2027-02-01", "2027-02-28")]
    assert [p["en_curso"] for p in periodos] == [True, False, False]
    _mov(conn, "2026-12-20", 300, "gasto")
    _mov(conn, "2027-01-10", 500, "gasto")
    hist = historial_por_periodos(conn, date(2027, 1, 12))
    # El historial va del más reciente al más antiguo
    assert [p["inicio"] for p in hist["periodos"][:2]] == ["2027-01-01", "2026-12-01"], hist["periodos"]
    assert [p["gastos"] for p in hist["periodos"][:2]] == [500, 300]
    assert [p["en_curso"] for p in hist["periodos"][:2]] == [True, False], hist["periodos"][:2]


def test_los_periodos_encadenan_y_cada_uno_suma_su_remanente_al_saldo_inicial():
    conn = _bd()
    _nomina(conn, "2026-12-15")
    _mov(conn, "2026-12-01", 2000, "ingreso")
    _mov(conn, "2026-12-10", 150, "gasto")
    periodos = calcular_periodos(conn, date(2026, 12, 15), 5)["periodos"]
    assert periodos[0]["saldo_inicial"] == 1850, periodos[0]   # lo que había antes de abrir el periodo
    for i, p in enumerate(periodos):
        assert round(p["saldo_inicial"] + p["remanente"], 2) == p["saldo_final"], p
        if i:
            assert p["saldo_inicial"] == periodos[i - 1]["saldo_final"], (periodos[i - 1], p)
            assert date.fromisoformat(p["inicio"]).toordinal() == date.fromisoformat(periodos[i - 1]["fin"]).toordinal() + 1
    # La vista de fijos por periodo parte del mismo saldo y cada cierre es la apertura del siguiente
    por_periodo = fijos_por_periodo(conn, date(2026, 12, 15), 3)["periodos"]
    primeros = calcular_periodos(conn, date(2026, 12, 15), 3)["periodos"]
    assert por_periodo[0]["totales"]["saldo_inicial"] == primeros[0]["saldo_inicial"], (por_periodo[0]["totales"], primeros[0])
    for anterior, siguiente in zip(por_periodo, por_periodo[1:]):
        assert anterior["totales"]["saldo_al_cierre"] == siguiente["totales"]["saldo_inicial"]
        assert round(anterior["totales"]["saldo_inicial"] + anterior["totales"]["libre"], 2) == anterior["totales"]["saldo_al_cierre"]


def test_una_msi_programada_no_proyecta_una_cuota_de_mas():
    """`n < total` no se vuelve `<=`: una compra a 3 meses programa exactamente sus cuotas restantes."""
    base = dict(frecuencia="mensual", dia=10, monto=100.0, monto_total=300.0, total_cuotas=3, proxima_fecha="2026-12-10")
    fila = dict(base, cuotas_generadas=0)
    ocurrencias = list(_ocurrencias_programadas([fila], date(2027, 12, 31)))
    assert [(f.isoformat(), importe) for _, f, importe in ocurrencias] == [("2026-12-10", 100.0), ("2027-01-10", 100.0), ("2027-02-10", 100.0)]
    una_cargada = list(_ocurrencias_programadas([dict(base, cuotas_generadas=1, proxima_fecha="2027-01-10")], date(2027, 12, 31)))
    assert len(una_cargada) == 2, una_cargada
    terminada = list(_ocurrencias_programadas([dict(base, cuotas_generadas=3, proxima_fecha="2027-03-10")], date(2027, 12, 31)))
    assert terminada == []
    # La última cuota absorbe el residuo del centavo
    redondeo = dict(base, monto=33.33, monto_total=100.0, cuotas_generadas=0)
    importes = [importe for _, _, importe in _ocurrencias_programadas([redondeo], date(2027, 12, 31))]
    assert importes == [33.33, 33.33, 33.34], importes


def test_un_periodo_separa_fijos_ya_cargados_de_la_msi_por_pagar():
    """Un fijo de $100 ya cargado y una cuota MSI de $50 programada en el mismo periodo: fijos 100, MSI 50, por pagar 50 (no se restan ni se mezclan)."""
    conn = _bd()
    _nomina(conn, "2026-12-01", "mensual", 1)
    conn.execute("INSERT INTO recurrentes (descripcion, tipo, monto, frecuencia, dia, proxima_fecha, categoria_id, activo) "
                 "VALUES ('Gimnasio', 'gasto', ?, 'mensual', 10, '2027-01-10', 1, 1)", (a_centavos(100),))
    conn.execute("INSERT INTO recurrentes (descripcion, tipo, monto, monto_total, total_cuotas, cuotas_generadas, frecuencia, dia, proxima_fecha, categoria_id, activo) "
                 "VALUES ('Tablet', 'gasto', ?, ?, 3, 0, 'mensual', 20, '2026-12-20', 1, 1)", (a_centavos(50), a_centavos(150)))
    conn.execute("INSERT INTO transacciones (fecha, monto, tipo, categoria_id, recurrente_id, rubro) VALUES ('2026-12-10', ?, 'gasto', 1, 2, 'fijos')", (a_centavos(100),))
    conn.commit()
    periodo = fijos_por_periodo(conn, date(2026, 12, 15), 1)["periodos"][0]
    totales = periodo["totales"]
    assert (totales["fijos"], totales["msi"], totales["por_pagar"], totales["libre"]) == (100, 50, 50, 9850), totales
    estados = {(i["descripcion"] if i.get("descripcion") else "aplicado"): i["estado"] for i in periodo["items"]}
    assert estados == {"Nómina": "programado", "aplicado": "aplicado", "Tablet": "programado"}, estados
    primeras = {i["descripcion"]: i["primera_de_su_fijo"] for i in periodo["items"] if i.get("primera_de_su_fijo") is not None}
    assert primeras == {"Nómina": True, "Tablet": True}, primeras


def test_el_resumen_suma_metas_e_inversiones_en_el_patrimonio():
    """Una meta de $1,000 y 3 títulos USD a $10 con tasa 20: las inversiones valen $600 y el patrimonio $1,600; ni se dividen ni se restan."""
    conn = _bd()
    conn.execute("INSERT INTO apartados (nombre, tipo, monto_actual) VALUES ('Fondo', 'meta', ?)", (a_centavos(1000),))
    conn.execute("INSERT INTO inversiones (ticker, cantidad, precio_promedio, precio_actual, moneda) VALUES ('AAA', 3, 8, 10, 'USD')")
    conn.commit()
    r = calcular_resumen(conn, "MXN", 20, date(2026, 12, 5))
    assert r["inversiones"] == 600 and r["patrimonio_neto"] == 1600, (r["inversiones"], r["patrimonio_neto"])
    en_usd = calcular_resumen(conn, "USD", 20, date(2026, 12, 5))
    assert en_usd["inversiones"] == 30 and en_usd["patrimonio_neto"] == 80, (en_usd["inversiones"], en_usd["patrimonio_neto"])


if __name__ == "__main__":
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from ejecutor import descubrir, ejecutar

    sys.exit(ejecutar(descubrir(sys.modules[__name__]), "test_periodos_bordes"))
