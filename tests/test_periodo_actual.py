"""tests/test_periodo_actual.py - El tablero del periodo en curso: qué cuenta «Disponible hoy», «Libre hasta tu cobro» y lo comprometido.

Regla (decisión del dueño, 1-dic-2026): el disponible es lo que hay HOY. Lo registrado a mano con fecha futura DENTRO del periodo entra como «por recibir»
(ingresos) o «comprometido» (gastos); lo fechado después del cobro es de otro periodo y no cuenta. Y lo comprometido no puede superar los ingresos fijos del
periodo. Sin red ni navegador: bases SQLite en memoria con las migraciones reales.
"""

import os
import sqlite3
import sys
from datetime import date, timedelta

RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, RAIZ)
os.environ.setdefault("JWT_SECRET_KEY", "k" * 48)

os.environ["FINANZAS_MODO_PRUEBA"] = "1"   # el reloj fijo de las rutas (ahora_local) coincide con HOY
os.environ["FINANZAS_HOY"] = "2026-12-05T10:00:00"

from database import apply_lazy_migrations, configure_sqlite_pragmas  # noqa: E402
from dinero import a_centavos, fabrica_filas  # noqa: E402
from finanzas_core import (  # noqa: E402
    calcular_periodos,
    calcular_resumen,
    fijos_por_periodo,
    validar_comprometido_dentro_de_ingresos_fijos,
)

HOY = date(2026, 12, 5)


def _bd(con_ingreso_fijo=True):
    conn = sqlite3.connect(":memory:")
    conn.row_factory = fabrica_filas
    configure_sqlite_pragmas(conn)
    apply_lazy_migrations(conn)
    conn.execute("INSERT INTO transacciones (fecha, monto, tipo, categoria_id, rubro) VALUES ('2026-11-01', ?, 'ingreso', 1, 'ingreso')", (a_centavos(20000),))
    if con_ingreso_fijo:
        conn.execute("INSERT INTO recurrentes (descripcion, tipo, monto, frecuencia, dia, proxima_fecha, categoria_id, activo) "
                     "VALUES ('Nómina', 'ingreso', ?, 'quincenal', 15, '2026-12-15', 1, 1)", (a_centavos(10000),))
        # La nómina que abrió el periodo actual (30-nov) ya se recibió: es el movimiento de ese fijo, como lo deja la materialización
        conn.execute("INSERT INTO transacciones (fecha, monto, tipo, categoria_id, recurrente_id, rubro) VALUES ('2026-11-30', ?, 'ingreso', 1, 1, 'ingreso')", (a_centavos(10000),))
    conn.commit()
    return conn


def _agregar(conn, fecha, monto, tipo, descripcion="x"):
    conn.execute("INSERT INTO transacciones (fecha, monto, tipo, categoria_id, descripcion, rubro) VALUES (?, ?, ?, 1, ?, ?)",
                 (fecha, a_centavos(monto), tipo, descripcion, 'ingreso' if tipo == 'ingreso' else 'normales'))
    conn.commit()


def _tablero(conn):
    return calcular_resumen(conn, "MXN", 20, HOY)["periodo"]


def _fin_del_periodo(conn):
    return calcular_periodos(conn, HOY, 1)["periodos"][0]["fin"]


def test_un_ingreso_con_fecha_futura_no_infla_el_disponible_y_entra_como_por_recibir_solo_dentro_del_periodo():
    conn = _bd()
    base = _tablero(conn)
    fin = date.fromisoformat(_fin_del_periodo(conn))
    _agregar(conn, (fin).isoformat(), 5000, "ingreso", "Bono dentro")
    dentro = _tablero(conn)
    assert dentro["disponible"] == base["disponible"], "no se ha recibido: el disponible de hoy no sube"
    assert dentro["por_recibir"] == base["por_recibir"] + 5000 and dentro["libre"] == base["libre"] + 5000, (base, dentro)
    _agregar(conn, (fin + timedelta(days=3)).isoformat(), 70000, "ingreso", "Bono después del cobro")
    despues = _tablero(conn)
    assert despues == dentro, "lo fechado después del cobro es de otro periodo: no cambia nada de este"


def test_un_gasto_con_fecha_futura_se_compromete_sin_bajar_el_disponible_de_hoy_y_aparece_en_la_lista():
    conn = _bd()
    base = _tablero(conn)
    fin = date.fromisoformat(_fin_del_periodo(conn))
    _agregar(conn, fin.isoformat(), 300, "gasto", "Cena futura")
    t = _tablero(conn)
    assert t["disponible"] == base["disponible"], "el dinero todavía no sale"
    assert t["comprometido"] == base["comprometido"] + 300 and t["libre"] == base["libre"] - 300, (base, t)
    assert any(e["descripcion"] == "Cena futura" and e["monto"] == 300 for e in t["eventos"]), t["eventos"]
    _agregar(conn, (fin + timedelta(days=2)).isoformat(), 900, "gasto", "Otro periodo")
    assert _tablero(conn) == t


def test_lo_que_traias_mas_el_libre_del_periodo_cuadra_con_el_libre_del_tablero_aun_con_movimientos_futuros():
    conn = _bd()
    fin = date.fromisoformat(_fin_del_periodo(conn))
    _agregar(conn, fin.isoformat(), 5000, "ingreso", "Bono dentro")
    _agregar(conn, fin.isoformat(), 300, "gasto", "Cena futura")
    _agregar(conn, (fin + timedelta(days=4)).isoformat(), 4000, "gasto", "Viaje después del periodo")   # este rompía la suma con el cálculo anterior
    totales = fijos_por_periodo(conn, HOY, 1)["periodos"][0]["totales"]
    assert round(totales["saldo_inicial"] + totales["libre"], 2) == totales["saldo_al_cierre"], totales
    assert totales["saldo_al_cierre"] == _tablero(conn)["libre"], (totales, _tablero(conn))


def test_lo_comprometido_no_puede_superar_los_ingresos_fijos_del_periodo():
    conn = _bd()
    fin = _fin_del_periodo(conn)
    # Los ingresos fijos del periodo son $10,000 (la nómina programada): 6,000 caben; otros 6,000 ya no
    validar_comprometido_dentro_de_ingresos_fijos(conn, HOY, fin, 6000)
    _agregar(conn, fin, 6000, "gasto", "Comprometido")
    try:
        validar_comprometido_dentro_de_ingresos_fijos(conn, HOY, fin, 6000)
    except ValueError as error:
        assert "ingresos fijos del periodo" in str(error) and "$12,000.00" in str(error) and "$10,000.00" in str(error), str(error)
    else:
        raise AssertionError("dejó comprometer más de lo que ingresan los fijos")
    validar_comprometido_dentro_de_ingresos_fijos(conn, HOY, fin, 4000)   # exactamente hasta el tope sí cabe
    # No aplica a hoy ni al pasado (esos se validan contra el saldo), ni a otro periodo, ni sin ingreso fijo
    validar_comprometido_dentro_de_ingresos_fijos(conn, HOY, HOY.isoformat(), 999999)
    validar_comprometido_dentro_de_ingresos_fijos(conn, HOY, "2026-11-20", 999999)
    validar_comprometido_dentro_de_ingresos_fijos(conn, HOY, (date.fromisoformat(fin) + timedelta(days=5)).isoformat(), 999999)
    validar_comprometido_dentro_de_ingresos_fijos(_bd(con_ingreso_fijo=False), HOY, "2026-12-20", 999999)


def test_un_segundo_ingreso_fijo_programado_dentro_del_periodo_sube_el_tope():
    conn = _bd()
    fin = _fin_del_periodo(conn)
    conn.execute("INSERT INTO recurrentes (descripcion, tipo, monto, frecuencia, dia, proxima_fecha, categoria_id, activo) "
                 "VALUES ('Renta que recibo', 'ingreso', ?, 'mensual', 10, '2026-12-10', 1, 1)", (a_centavos(3000),))
    conn.commit()
    # Ingresos fijos del periodo: 10,000 de la nómina ya recibida + 3,000 que faltan = 13,000
    validar_comprometido_dentro_de_ingresos_fijos(conn, HOY, fin, 13000)
    try:
        validar_comprometido_dentro_de_ingresos_fijos(conn, HOY, fin, 13001)
    except ValueError as error:
        assert "$13,000.00" in str(error), str(error)
    else:
        raise AssertionError("el tope no sumó el ingreso fijo que falta por recibir")


def test_el_desglose_del_periodo_suma_con_el_libre_aunque_haya_gastos_normales_y_depositos_a_metas():
    conn = _bd()
    conn.execute("INSERT INTO apartados (nombre, tipo, monto_actual, meta_monto) VALUES ('Fondo', 'meta', ?, ?)", (a_centavos(1000), a_centavos(100000)))
    conn.execute("INSERT INTO transacciones (fecha, monto, tipo, categoria_id, apartado_id, rubro) VALUES ('2026-12-02', ?, 'gasto', 1, 1, 'metas')", (a_centavos(1000),))
    _agregar(conn, "2026-12-03", 300, "gasto", "Super")
    conn.commit()
    p = calcular_periodos(conn, HOY, 1)["periodos"][0]
    d = fijos_por_periodo(conn, HOY, 1)["periodos"][0]["totales"]["desglose"]
    assert d["normales"] == 300.0 and d["metas"] == 1000.0, d
    assert round(p["ingresos"]["total"] - d["fijos"] - d["msi"] - d["normales"] - d["metas"], 2) == d["libre"] == p["remanente"], (p["ingresos"], d)


def test_editar_un_gasto_hacia_el_futuro_tambien_respeta_el_tope_y_no_se_cuenta_dos_veces():
    from fastapi import HTTPException
    from routers.movimientos import TransaccionUpdate, actualizar_transaccion
    conn = _bd()
    fin = _fin_del_periodo(conn)
    _agregar(conn, fin, 6000, "gasto", "Comprometido")
    futuro = conn.execute("SELECT id FROM transacciones WHERE descripcion = 'Comprometido'").fetchone()["id"]
    hoy_gasto = conn.execute("INSERT INTO transacciones (fecha, monto, tipo, categoria_id, descripcion, rubro) VALUES ('2026-12-05', ?, 'gasto', 1, 'De hoy', 'normales') RETURNING id", (a_centavos(500),)).fetchone()["id"]
    conn.commit()
    # Subir el gasto futuro a 9,000 cabe (10,000 de ingresos fijos): el mismo gasto no se cuenta dos veces
    actualizar_transaccion(futuro, TransaccionUpdate(monto=9000), conn)
    # A 10,500 ya no cabe
    try:
        actualizar_transaccion(futuro, TransaccionUpdate(monto=10500), conn)
    except HTTPException as error:
        assert error.status_code == 422 and "ingresos fijos del periodo" in error.detail, error.detail
    else:
        raise AssertionError("dejó comprometer más de lo que ingresan los fijos al editar")
    # Mover un gasto de hoy al futuro suma a lo comprometido: 9,000 + 2,000 > 10,000
    conn.execute("UPDATE transacciones SET monto = ? WHERE id = ?", (a_centavos(2000), hoy_gasto))
    conn.commit()
    try:
        actualizar_transaccion(hoy_gasto, TransaccionUpdate(fecha=fin), conn)
    except HTTPException as error:
        assert error.status_code == 422, error.detail
    else:
        raise AssertionError("un gasto de hoy movido al futuro se saltó el tope")
    # Cambiar solo la descripción nunca se bloquea por el tope
    actualizar_transaccion(futuro, TransaccionUpdate(descripcion="Renombrado"), conn)


if __name__ == "__main__":
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from ejecutor import descubrir, ejecutar

    sys.exit(ejecutar(descubrir(sys.modules[__name__]), "test_periodo_actual"))
