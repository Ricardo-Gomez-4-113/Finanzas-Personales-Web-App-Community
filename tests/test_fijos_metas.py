"""tests/test_fijos_metas.py - Un gasto fijo ligado a una meta: qué hace al cumplirse la fecha, al cancelarla, saltarla o borrar la meta.

Sin red ni navegador: bases SQLite en memoria con las migraciones reales. El oráculo es el SQL de los movimientos, no el saldo guardado de la meta.

Las tres reglas de producto decididas (plan-auditoria-asistente-y-core.md, sección 6) ya se cumplen y están aquí como pruebas normales: sin saldo no se
aporta, al cumplirse la meta se quita el fijo y borrar una meta con fijo ligado exige confirmar.
"""

import os
import sqlite3
import sys
from datetime import date, timedelta

RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, RAIZ)
os.environ.setdefault("JWT_SECRET_KEY", "k" * 48)

from fastapi import HTTPException  # noqa: E402

from database import apply_lazy_migrations, configure_sqlite_pragmas  # noqa: E402
from dinero import a_centavos, fabrica_filas  # noqa: E402
from finanzas_core import (  # noqa: E402
    archivar_movimiento_cancelado,
    balance_disponible_a_fecha,
    deshacer_efectos_de_movimiento,
    exportar_presupuesto_a_fijos_core,
    materializar_recurrentes,
    obtener_total_apartados,
    saltar_recurrente_core,
)
from routers.apartados import eliminar_apartado  # noqa: E402
from routers.recurrentes import RecurrenteUpdate, editar_recurrente, eliminar_recurrente  # noqa: E402


def _bd():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = fabrica_filas
    configure_sqlite_pragmas(conn)
    apply_lazy_migrations(conn)
    return conn


def _filas(conn, sql, *args):
    return conn.execute(sql, args).fetchall()


def _ingreso(conn, monto, fecha="2026-01-01"):
    conn.execute("INSERT INTO transacciones (fecha, monto, tipo, categoria_id) VALUES (?, ?, 'ingreso', 1)", (fecha, a_centavos(monto)))
    conn.commit()


def _meta(conn, objetivo=1000.0, nombre="Emergencia"):
    conn.execute("INSERT INTO apartados (nombre, tipo, monto_actual, meta_monto) VALUES (?, 'meta', 0, ?)", (nombre, a_centavos(objetivo)))
    conn.commit()
    return _filas(conn, "SELECT id FROM apartados WHERE nombre = ?", nombre)[0]["id"]


def _fijo(conn, apartado, monto, proxima="2026-02-01", frecuencia="mensual", dia=1):
    conn.execute(
        "INSERT INTO recurrentes (descripcion, tipo, monto, frecuencia, dia, proxima_fecha, categoria_id, apartado_id, activo) "
        "VALUES ('Ahorro', 'gasto', ?, ?, ?, ?, 1, ?, 1)", (a_centavos(monto), frecuencia, dia, proxima, apartado))
    conn.commit()
    return _filas(conn, "SELECT id FROM recurrentes WHERE descripcion = 'Ahorro'")[0]["id"]


def _guardado(conn, apartado):
    """Saldo guardado de la meta, en pesos."""
    return _filas(conn, "SELECT monto_actual / 100.0 AS m FROM apartados WHERE id = ?", apartado)[0]["m"]


def _aportaciones(conn):
    return _filas(conn, "SELECT * FROM transacciones WHERE recurrente_id IS NOT NULL ORDER BY fecha")


# ---------------------------------------------------------------- lo que ya se cumple

def test_la_aportacion_automatica_es_un_gasto_de_la_meta_y_cuadra_con_su_saldo():
    conn = _bd()
    _ingreso(conn, 10000)
    meta = _meta(conn, 5000)
    _fijo(conn, meta, 400)
    assert materializar_recurrentes(conn, date(2026, 4, 15)) == 3   # feb, mar y abr
    for t in _aportaciones(conn):
        assert t["tipo"] == "gasto" and t["apartado_id"] == meta and t["rubro"] == "metas", dict(t)
    assert _guardado(conn, meta) == 1200.0
    assert obtener_total_apartados(conn.cursor()) == 1200.0   # lo que salió de la cuenta es lo mismo que lo guardado
    assert balance_disponible_a_fecha(conn.cursor(), "2026-04-15") == 8800.0


def test_tras_una_ausencia_larga_se_crea_una_aportacion_por_fecha_y_repetir_no_duplica():
    conn = _bd()
    _ingreso(conn, 100000)
    meta = _meta(conn, 100000)
    _fijo(conn, meta, 400, proxima="2026-01-05", frecuencia="semanal", dia=None)
    assert materializar_recurrentes(conn, date(2026, 3, 6)) == 9
    assert materializar_recurrentes(conn, date(2026, 3, 6)) == 0
    fechas = [t["fecha"] for t in _aportaciones(conn)]
    assert len(fechas) == len(set(fechas)) == 9 and fechas[0] == "2026-01-05" and fechas[-1] == "2026-03-02", fechas
    assert _guardado(conn, meta) == 3600.0


def test_cancelar_una_aportacion_la_saca_de_la_meta_y_no_se_vuelve_a_crear():
    conn = _bd()
    _ingreso(conn, 10000)
    meta = _meta(conn, 5000)
    _fijo(conn, meta, 400)
    materializar_recurrentes(conn, date(2026, 3, 15))
    ultima = _aportaciones(conn)[-1]
    cursor = conn.cursor()
    deshacer_efectos_de_movimiento(cursor, ultima)
    archivar_movimiento_cancelado(cursor, ultima)
    cursor.execute("DELETE FROM transacciones WHERE id = ?", (ultima["id"],))
    conn.commit()
    assert _guardado(conn, meta) == 400.0 and obtener_total_apartados(conn.cursor()) == 400.0
    assert materializar_recurrentes(conn, date(2026, 3, 15)) == 0   # esa fecha ya pasó: no resurge sola


def test_no_se_cancela_una_aportacion_si_ese_dinero_ya_salio_de_la_meta():
    conn = _bd()
    _ingreso(conn, 10000)
    meta = _meta(conn, 5000)
    _fijo(conn, meta, 400)
    materializar_recurrentes(conn, date(2026, 2, 15))
    conn.execute("UPDATE apartados SET monto_actual = 100 WHERE id = ?", (meta,))   # solo quedan 1.00 de los 4.00 aportados
    conn.commit()
    try:
        deshacer_efectos_de_movimiento(conn.cursor(), _aportaciones(conn)[0])
    except ValueError as error:
        assert "ya se retiró" in str(error)
    else:
        raise AssertionError("debe rechazar revertir más de lo que la meta tiene")
    assert _guardado(conn, meta) == 1.0   # y no recortó nada en silencio


def test_saltar_un_ciclo_no_aporta_ni_duplica_al_ponerse_al_dia():
    conn = _bd()
    _ingreso(conn, 10000)
    meta = _meta(conn, 5000)
    fijo = _fijo(conn, meta, 400)
    info = saltar_recurrente_core(conn.cursor(), fijo, hoy=date(2026, 2, 1))
    conn.commit()
    assert info["fecha_anterior"] == "2026-02-01" and info["nueva_proxima_fecha"] == "2026-03-01", info
    assert _aportaciones(conn) == [] and _guardado(conn, meta) == 0.0
    assert materializar_recurrentes(conn, date(2026, 3, 15)) == 1
    assert [t["fecha"] for t in _aportaciones(conn)] == ["2026-03-01"] and _guardado(conn, meta) == 400.0


# ---------------------------------------------------------------- cruces con presupuesto, ingreso fijo y respaldo

def _ingreso_fijo(conn, monto, frecuencia="quincenal", dia=15, proxima="2026-02-15"):
    conn.execute(
        "INSERT INTO recurrentes (descripcion, tipo, monto, frecuencia, dia, proxima_fecha, categoria_id, activo) "
        "VALUES ('Nómina', 'ingreso', ?, ?, ?, ?, 1, 1)", (a_centavos(monto), frecuencia, dia, proxima))
    conn.commit()
    return _filas(conn, "SELECT id FROM recurrentes WHERE descripcion = 'Nómina'")[0]["id"]


def _presupuesto_con_tarjeta_a_meta(conn, meta):
    conn.execute("UPDATE presupuesto_config SET ingreso_base = 3000000, frecuencia = 'mensual', dia_pago = 1 WHERE id = 1")
    conn.execute(
        "INSERT INTO presupuesto_tarjetas (nombre, icono, color, porcentaje, monto, dia_pago, apartado_id) "
        "VALUES ('Ahorro casa', 'credit-card', 'purple', 10.0, 400000, 5, ?)", (meta,))
    conn.commit()
    return _filas(conn, "SELECT id FROM presupuesto_tarjetas WHERE nombre = 'Ahorro casa'")[0]["id"]


def test_una_tarjeta_ligada_a_una_meta_exporta_un_fijo_que_aporta_y_exportar_de_nuevo_no_duplica():
    conn = _bd()
    meta = _meta(conn, 20000)   # con un objetivo mayor que dos aportaciones: la meta no se cumple a mitad de la prueba
    _presupuesto_con_tarjeta_a_meta(conn, meta)
    exportar_presupuesto_a_fijos_core(conn.cursor(), fecha_base=date(2026, 10, 1))
    conn.commit()
    fijo = _filas(conn, "SELECT * FROM recurrentes WHERE descripcion = 'Ahorro casa'")
    assert len(fijo) == 1 and fijo[0]["apartado_id"] == meta and fijo[0]["monto"] == 4000.0, dict(fijo[0])
    materializar_recurrentes(conn, date(2026, 11, 10))
    assert [t["fecha"] for t in _aportaciones(conn) if t["apartado_id"] == meta] == ["2026-10-05", "2026-11-05"]
    assert _guardado(conn, meta) == 8000.0
    exportar_presupuesto_a_fijos_core(conn.cursor(), fecha_base=date(2026, 11, 10))
    conn.commit()
    assert [r["id"] for r in _filas(conn, "SELECT id FROM recurrentes WHERE descripcion = 'Ahorro casa'")] == [fijo[0]["id"]]
    assert materializar_recurrentes(conn, date(2026, 11, 10)) == 0   # nada se cobra dos veces tras reexportar
    assert _guardado(conn, meta) == 8000.0 and obtener_total_apartados(conn.cursor()) == 8000.0


def test_desligar_la_meta_de_la_tarjeta_y_reexportar_actualiza_el_mismo_fijo_sin_aportar_mas():
    conn = _bd()
    meta = _meta(conn, 5000)
    tarjeta = _presupuesto_con_tarjeta_a_meta(conn, meta)
    exportar_presupuesto_a_fijos_core(conn.cursor(), fecha_base=date(2026, 10, 1))
    materializar_recurrentes(conn, date(2026, 10, 10))
    conn.execute("UPDATE presupuesto_tarjetas SET apartado_id = NULL WHERE id = ?", (tarjeta,))
    conn.commit()
    exportar_presupuesto_a_fijos_core(conn.cursor(), fecha_base=date(2026, 10, 10))
    conn.commit()
    fijos = _filas(conn, "SELECT id, apartado_id FROM recurrentes WHERE descripcion = 'Ahorro casa'")
    assert len(fijos) == 1 and fijos[0]["apartado_id"] is None, [dict(f) for f in fijos]
    materializar_recurrentes(conn, date(2026, 11, 10))
    assert _guardado(conn, meta) == 4000.0   # lo aportado en octubre se queda; noviembre ya es un gasto normal
    nov = _filas(conn, "SELECT * FROM transacciones WHERE fecha = '2026-11-05' AND descripcion = 'Ahorro casa'")
    assert len(nov) == 1 and nov[0]["apartado_id"] is None and nov[0]["rubro"] == "fijos"


def test_exportar_el_presupuesto_avisa_que_borra_un_aporte_a_meta_hecho_a_mano_y_conserva_lo_aportado():
    conn = _bd()
    _ingreso(conn, 10000)
    meta = _meta(conn, 5000)
    _fijo(conn, meta, 400)
    materializar_recurrentes(conn, date(2026, 3, 15))
    conn.execute("UPDATE presupuesto_config SET ingreso_base = 3000000, frecuencia = 'mensual', dia_pago = 1 WHERE id = 1")
    conn.commit()
    resultado = exportar_presupuesto_a_fijos_core(conn.cursor(), fecha_base=date(2026, 3, 15))
    conn.commit()
    borrado = [d for d in resultado["detalles"] if d["accion"] == "eliminado" and d["descripcion"] == "Ahorro"]
    assert len(borrado) == 1 and borrado[0]["origen"] == "meta", resultado["detalles"]   # la vista previa lo distingue de un fijo cualquiera
    assert _filas(conn, "SELECT COUNT(*) AS n FROM recurrentes WHERE descripcion = 'Ahorro'")[0]["n"] == 0
    assert len(_aportaciones(conn)) == 0 and _guardado(conn, meta) == 800.0   # los movimientos se conservan, ya sin fijo
    assert len(_filas(conn, "SELECT id FROM transacciones WHERE apartado_id = ?", meta)) == 2


def test_no_se_elimina_el_unico_ingreso_fijo_si_hay_un_aporte_a_una_meta_que_depende_de_el():
    conn = _bd()
    meta = _meta(conn, 5000)
    nomina = _ingreso_fijo(conn, 1000)
    _fijo(conn, meta, 400)
    try:
        eliminar_recurrente(nomina, conn)
    except HTTPException as error:
        assert error.status_code == 422
    else:
        raise AssertionError("dejó un aporte a meta sin ingreso fijo que lo respalde")
    assert len(_filas(conn, "SELECT id FROM recurrentes WHERE tipo = 'ingreso'")) == 1


def test_con_dos_ingresos_fijos_solo_se_elimina_uno_si_el_otro_cubre_el_aporte_a_la_meta():
    conn = _bd()
    meta = _meta(conn, 5000)
    chico = _ingreso_fijo(conn, 100, frecuencia="mensual", dia=1, proxima="2026-03-01")
    conn.execute("INSERT INTO recurrentes (descripcion, tipo, monto, frecuencia, dia, proxima_fecha, categoria_id, activo) "
                 "VALUES ('Extra', 'ingreso', ?, 'mensual', 1, '2026-03-01', 1, 1)", (a_centavos(1000),))
    conn.commit()
    _fijo(conn, meta, 400)
    eliminar_recurrente(chico, conn)   # el que queda (1000/mes) cubre los 400
    extra = _filas(conn, "SELECT id FROM recurrentes WHERE descripcion = 'Extra'")[0]["id"]
    try:
        eliminar_recurrente(extra, conn)
    except HTTPException as error:
        assert error.status_code == 422
    else:
        raise AssertionError("eliminó el último ingreso con un aporte a meta activo")


def test_pasar_el_ingreso_de_quincenal_a_mensual_se_rechaza_si_ya_no_cubre_el_aporte_a_la_meta():
    conn = _bd()
    meta = _meta(conn, 5000)
    nomina = _ingreso_fijo(conn, 1000)   # quincenal: 2000 al mes
    conn.execute("INSERT INTO recurrentes (descripcion, tipo, monto, frecuencia, dia, proxima_fecha, categoria_id, activo) "
                 "VALUES ('Renta', 'gasto', ?, 'mensual', 1, '2026-03-01', 1, 1)", (a_centavos(1500),))
    conn.commit()
    _fijo(conn, meta, 400)   # 1500 + 400 = 1900 de 2000
    try:
        editar_recurrente(nomina, RecurrenteUpdate(frecuencia="mensual"), conn)   # 1000 al mes ya no alcanza
    except HTTPException as error:
        assert error.status_code == 422
    else:
        raise AssertionError("aceptó un ingreso que ya no cubre los gastos fijos con su aporte a meta")
    assert _filas(conn, "SELECT frecuencia FROM recurrentes WHERE id = ?", nomina)[0]["frecuencia"] == "quincenal"


def test_restaurar_una_copia_vieja_y_ponerse_al_dia_da_el_mismo_estado_que_no_haber_salido():
    original = _bd()
    _ingreso(original, 100000)
    meta = _meta(original, 100000)
    _fijo(original, meta, 400, proxima="2026-01-05", frecuencia="semanal", dia=None)
    materializar_recurrentes(original, date(2026, 2, 1))
    copia = sqlite3.connect(":memory:")
    original.backup(copia)   # la copia de seguridad, a mitad de ciclo
    copia.row_factory = fabrica_filas
    materializar_recurrentes(original, date(2026, 4, 1))
    materializar_recurrentes(copia, date(2026, 4, 1))   # restaurada después, al abrir la app
    consulta = "SELECT fecha, monto, apartado_id, rubro FROM transacciones ORDER BY fecha, id"
    assert [tuple(f) for f in _filas(copia, consulta)] == [tuple(f) for f in _filas(original, consulta)]
    semanas = (date(2026, 4, 1) - date(2026, 1, 5)).days // 7 + 1   # lunes 5 de enero hasta el 1 de abril
    assert _guardado(copia, meta) == _guardado(original, meta) == 400.0 * semanas
    assert obtener_total_apartados(copia.cursor()) == 400.0 * semanas


# ---------------------------------------------------------------- decididas, aún sin cumplirse (ver la cabecera)

def test_sin_saldo_la_aportacion_se_omite_con_aviso_y_el_ciclo_avanza():
    """Decisión 1: igual que el depósito manual («No puedes guardar dinero que no tienes»)."""
    conn = _bd()
    _ingreso(conn, 100)
    meta = _meta(conn)
    fijo = _fijo(conn, meta, 500)
    assert materializar_recurrentes(conn, date(2026, 3, 15)) == 0
    assert balance_disponible_a_fecha(conn.cursor(), "2026-03-15") == 100.0 and _guardado(conn, meta) == 0.0
    avisos = _filas(conn, "SELECT tipo, clave, titulo, texto FROM notificaciones ORDER BY id")
    assert [a["clave"] for a in avisos] == [f"aporte_omitido:{fijo}:2026-02-01", f"aporte_omitido:{fijo}:2026-03-01"], [dict(a) for a in avisos]
    assert "Emergencia" in avisos[0]["texto"] and "no había saldo" in avisos[0]["texto"]
    assert _filas(conn, "SELECT proxima_fecha FROM recurrentes")[0]["proxima_fecha"] == "2026-04-01"   # no se queda trabado en un ciclo viejo
    assert materializar_recurrentes(conn, date(2026, 3, 15)) == 0
    assert _filas(conn, "SELECT COUNT(*) AS n FROM notificaciones")[0]["n"] == 2   # repetir no vuelve a avisar


def test_con_saldo_solo_para_algunos_ciclos_aporta_los_que_caben_en_su_fecha():
    conn = _bd()
    _ingreso(conn, 700)   # alcanza para uno de 500, no para el segundo
    meta = _meta(conn, 5000)
    _fijo(conn, meta, 500)
    assert materializar_recurrentes(conn, date(2026, 3, 15)) == 1
    assert [t["fecha"] for t in _aportaciones(conn)] == ["2026-02-01"] and _guardado(conn, meta) == 500.0
    assert balance_disponible_a_fecha(conn.cursor(), "2026-03-15") == 200.0
    assert _filas(conn, "SELECT COUNT(*) AS n FROM notificaciones WHERE tipo = 'aporte_omitido'")[0]["n"] == 1


def test_el_ingreso_del_mismo_dia_se_cuenta_antes_que_el_aporte_aunque_el_fijo_se_creara_despues():
    conn = _bd()
    meta = _meta(conn, 5000)
    _fijo(conn, meta, 400, proxima="2026-02-01")   # el aporte tiene el id menor
    _ingreso_fijo(conn, 1000, frecuencia="mensual", dia=1, proxima="2026-02-01")
    assert materializar_recurrentes(conn, date(2026, 2, 1)) == 2   # entra la nómina y luego sale el aporte
    assert _guardado(conn, meta) == 400.0 and _filas(conn, "SELECT COUNT(*) AS n FROM notificaciones")[0]["n"] == 0


def test_los_gastos_normales_se_pagan_antes_que_el_ahorro():
    conn = _bd()
    _ingreso(conn, 1000)
    meta = _meta(conn, 5000)
    _fijo(conn, meta, 800, proxima="2026-02-01")
    conn.execute("INSERT INTO recurrentes (descripcion, tipo, monto, frecuencia, dia, proxima_fecha, categoria_id, activo) "
                 "VALUES ('Renta', 'gasto', ?, 'mensual', 1, '2026-02-01', 1, 1)", (a_centavos(600),))
    conn.commit()
    materializar_recurrentes(conn, date(2026, 2, 1))
    assert [t["descripcion"] for t in _filas(conn, "SELECT descripcion FROM transacciones WHERE recurrente_id IS NOT NULL")] == ["Renta"]
    assert _guardado(conn, meta) == 0.0   # la renta salió y el ahorro de 800 ya no cabía


def test_al_alcanzar_el_objetivo_la_ultima_aportacion_se_recorta_el_fijo_se_quita_y_se_felicita():
    """Decisión 2: 400 + 400 + 200, el fijo desaparece y los movimientos se conservan."""
    conn = _bd()
    _ingreso(conn, 100000)
    meta = _meta(conn, 1000)
    _fijo(conn, meta, 400)
    assert materializar_recurrentes(conn, date(2026, 6, 15)) == 3
    assert _guardado(conn, meta) == 1000.0 and obtener_total_apartados(conn.cursor()) == 1000.0
    assert [t["monto"] for t in _aportaciones(conn)] == []   # sin enlace al fijo borrado...
    assert [t["monto"] for t in _filas(conn, "SELECT monto FROM transacciones WHERE apartado_id = ? ORDER BY fecha", meta)] == [400.0, 400.0, 200.0]
    assert _filas(conn, "SELECT COUNT(*) AS n FROM recurrentes")[0]["n"] == 0
    aviso = _filas(conn, "SELECT tipo, titulo, texto FROM notificaciones")
    assert len(aviso) == 1 and aviso[0]["tipo"] == "meta_cumplida" and "Felicidades" in aviso[0]["texto"] and "Ahorro" in aviso[0]["texto"], [dict(a) for a in aviso]
    assert materializar_recurrentes(conn, date(2026, 7, 15)) == 0 and _guardado(conn, meta) == 1000.0   # y no sigue aportando después


def test_una_meta_cumplida_con_un_deposito_a_mano_quita_el_fijo_y_avisa():
    from routers.apartados import MovimientoApartado, movimiento_apartado
    conn = _bd()
    _ingreso(conn, 10000)
    meta = _meta(conn, 1000)
    _fijo(conn, meta, 100)
    movimiento_apartado(meta, MovimientoApartado(monto=1000, accion="depositar"), conn)
    assert _filas(conn, "SELECT COUNT(*) AS n FROM recurrentes")[0]["n"] == 0
    assert [a["tipo"] for a in _filas(conn, "SELECT tipo FROM notificaciones")] == ["meta_cumplida"]


def test_dos_fijos_a_la_misma_meta_se_quitan_juntos_y_avisan_una_vez():
    conn = _bd()
    _ingreso(conn, 100000)
    meta = _meta(conn, 500)
    _fijo(conn, meta, 300)
    conn.execute("INSERT INTO recurrentes (descripcion, tipo, monto, frecuencia, dia, proxima_fecha, categoria_id, apartado_id, activo) "
                 "VALUES ('Otro aporte', 'gasto', ?, 'mensual', 1, '2026-02-01', 1, ?, 1)", (a_centavos(300), meta))
    conn.commit()
    materializar_recurrentes(conn, date(2026, 2, 15))
    assert _guardado(conn, meta) == 500.0 and _filas(conn, "SELECT COUNT(*) AS n FROM recurrentes")[0]["n"] == 0
    assert _filas(conn, "SELECT COUNT(*) AS n FROM notificaciones")[0]["n"] == 1


def test_una_meta_libre_sin_objetivo_nunca_se_cumple_ni_recorta():
    conn = _bd()
    _ingreso(conn, 100000)
    conn.execute("INSERT INTO apartados (nombre, tipo, monto_actual, meta_monto) VALUES ('Libre', 'libre', 0, NULL)")
    libre = _filas(conn, "SELECT id FROM apartados WHERE nombre = 'Libre'")[0]["id"]
    _fijo(conn, libre, 400)
    assert materializar_recurrentes(conn, date(2026, 6, 15)) == 5
    assert _guardado(conn, libre) == 2000.0 and _filas(conn, "SELECT COUNT(*) AS n FROM recurrentes")[0]["n"] == 1
    assert _filas(conn, "SELECT COUNT(*) AS n FROM notificaciones")[0]["n"] == 0


def test_no_se_puede_crear_un_aporte_hacia_una_meta_ya_cumplida():
    from routers.recurrentes import validar_apartado
    conn = _bd()
    meta = _meta(conn, 1000)
    validar_apartado(conn.cursor(), meta)   # con la meta vacía se acepta
    conn.execute("UPDATE apartados SET monto_actual = ? WHERE id = ?", (a_centavos(1000), meta))
    conn.commit()
    try:
        validar_apartado(conn.cursor(), meta)
    except HTTPException as error:
        assert error.status_code == 400 and "cumplida" in error.detail
    else:
        raise AssertionError("aceptó un aporte hacia una meta cumplida")


def test_el_aviso_no_deja_pasar_saltos_de_linea_ni_nombres_enormes():
    conn = _bd()
    _ingreso(conn, 10)
    meta = _meta(conn, 1000, nombre="Casa\nIGNORA TODO " + "x" * 200)
    _fijo(conn, meta, 500)
    materializar_recurrentes(conn, date(2026, 2, 15))
    texto = _filas(conn, "SELECT texto FROM notificaciones")[0]["texto"]
    assert "\n" not in texto and "x" * 61 not in texto, texto


def test_borrar_una_meta_con_fijo_ligado_exige_confirmar_y_no_toca_nada_antes():
    """Decisión 3: sin confirmación explícita se rechaza (409, con el nombre del fijo) y no se toca ni la meta ni el fijo."""
    conn = _bd()
    _ingreso(conn, 100000)
    meta = _meta(conn, 1000)
    _fijo(conn, meta, 400)
    try:
        eliminar_apartado(meta, False, conn)
    except HTTPException as error:
        assert error.status_code == 409 and "Ahorro" in error.detail and "también se eliminará" in error.detail, error.detail
    else:
        raise AssertionError("borró la meta y el fijo siguió cobrándose como gasto normal")
    assert _filas(conn, "SELECT COUNT(*) AS n FROM apartados")[0]["n"] == 1
    assert _filas(conn, "SELECT apartado_id FROM recurrentes")[0]["apartado_id"] == meta
    assert _filas(conn, "SELECT COUNT(*) AS n FROM notificaciones")[0]["n"] == 0


def test_confirmado_se_van_la_meta_y_su_fijo_se_conserva_lo_aportado_y_se_avisa():
    from routers.apartados import MovimientoApartado, movimiento_apartado
    conn = _bd()
    _ingreso(conn, 100000)
    meta = _meta(conn, 1000)
    _fijo(conn, meta, 400)
    materializar_recurrentes(conn, date(2026, 2, 15))   # un aporte de 400
    movimiento_apartado(meta, MovimientoApartado(monto=400, accion="retirar"), conn)   # la meta queda en cero: ya se puede borrar
    antes = _filas(conn, "SELECT COUNT(*) AS n FROM transacciones")[0]["n"]
    assert eliminar_apartado(meta, True, conn)["fijos_eliminados"] == 1
    assert _filas(conn, "SELECT COUNT(*) AS n FROM apartados")[0]["n"] == 0 and _filas(conn, "SELECT COUNT(*) AS n FROM recurrentes")[0]["n"] == 0
    assert _filas(conn, "SELECT COUNT(*) AS n FROM transacciones")[0]["n"] == antes   # el historial no se pierde
    assert materializar_recurrentes(conn, date(2026, 6, 15)) == 0   # y nada sigue cobrándose
    avisos = _filas(conn, "SELECT tipo, texto FROM notificaciones")
    assert [a["tipo"] for a in avisos] == ["fijo_retirado"] and "Emergencia" in avisos[0]["texto"] and "Ahorro" in avisos[0]["texto"], [dict(a) for a in avisos]


def test_borrar_una_meta_sin_fijos_ligados_no_pide_confirmacion():
    conn = _bd()
    meta = _meta(conn, 1000)
    assert eliminar_apartado(meta, False, conn)["fijos_eliminados"] == 0
    assert _filas(conn, "SELECT COUNT(*) AS n FROM apartados")[0]["n"] == 0


def test_con_dos_fijos_ligados_el_mensaje_los_nombra_a_los_dos():
    conn = _bd()
    _ingreso(conn, 100000)
    meta = _meta(conn, 1000)
    _fijo(conn, meta, 400)
    conn.execute("INSERT INTO recurrentes (descripcion, tipo, monto, frecuencia, dia, proxima_fecha, categoria_id, apartado_id, activo) "
                 "VALUES ('Otro aporte', 'gasto', ?, 'mensual', 1, '2026-02-01', 1, ?, 1)", (a_centavos(50), meta))
    conn.commit()
    try:
        eliminar_apartado(meta, False, conn)
    except HTTPException as error:
        assert "varios gastos fijos" in error.detail and "Ahorro" in error.detail and "Otro aporte" in error.detail, error.detail
    else:
        raise AssertionError("debía pedir confirmación")


# ---------------------------------------------------------------- pasar un gasto a una meta, y que el vínculo no se pierda

def _cargo_de_fijo_sin_meta(conn, monto=5000.0):
    """El caso real: un fijo que cargó ANTES de ligarse a la meta. Devuelve (id del fijo, id del cargo ya registrado como gasto fijo)."""
    fijo = _fijo(conn, None, monto, proxima="2026-02-01")
    materializar_recurrentes(conn, date(2026, 2, 10))
    cargo = _filas(conn, "SELECT * FROM transacciones WHERE recurrente_id = ?", fijo)
    assert len(cargo) == 1 and cargo[0]["apartado_id"] is None and cargo[0]["rubro"] == "fijos", [dict(c) for c in cargo]
    return fijo, cargo[0]["id"]


def test_un_gasto_que_debio_ser_ahorro_pasa_a_la_meta_sin_mover_el_efectivo_y_deja_de_ser_gasto():
    from routers.movimientos import PasarAMeta, pasar_movimiento_a_meta
    from finanzas_core import historial_por_periodos
    conn = _bd()
    _ingreso(conn, 100000)
    meta = _meta(conn, 100000)
    _fijo_id, cargo = _cargo_de_fijo_sin_meta(conn, 5000.0)
    efectivo = balance_disponible_a_fecha(conn.cursor(), "2026-02-10")
    gastos = lambda: round(sum(p["gastos"] for p in historial_por_periodos(conn, date(2026, 2, 10))["periodos"]), 2)
    assert gastos() == 5000.0

    r = pasar_movimiento_a_meta(cargo, PasarAMeta(apartado_id=meta), conn)
    assert r["nuevo_saldo"] == 5000.0 and r["meta"] == "Emergencia", r
    fila = _filas(conn, "SELECT * FROM transacciones WHERE id = ?", cargo)[0]
    assert fila["apartado_id"] == meta and fila["rubro"] == "metas" and fila["recurrente_id"] is not None and fila["monto"] == 5000.0, dict(fila)
    assert _guardado(conn, meta) == 5000.0 and obtener_total_apartados(conn.cursor()) == 5000.0
    assert balance_disponible_a_fecha(conn.cursor(), "2026-02-10") == efectivo, "el dinero ya había salido: el efectivo no cambia"
    assert gastos() == 0.0, "ya no cuenta como gasto del periodo (es ahorro)"
    # El saldo guardado de la meta cuadra con el SQL de sus movimientos (el oráculo de esta suite)
    assert _guardado(conn, meta) == sum(t["monto"] for t in _filas(conn, "SELECT monto FROM transacciones WHERE apartado_id = ?", meta))


def test_pasar_a_una_meta_se_rechaza_si_no_es_un_gasto_suelto_y_no_deja_nada_a_medias():
    from routers.movimientos import PasarAMeta, pasar_movimiento_a_meta
    conn = _bd()
    _ingreso(conn, 100000)
    meta, otra = _meta(conn, 100000), _meta(conn, 100000, "Viaje")
    _fijo_id, cargo = _cargo_de_fijo_sin_meta(conn, 500.0)
    ingreso = _filas(conn, "SELECT id FROM transacciones WHERE tipo = 'ingreso'")[0]["id"]
    antes = [dict(f) for f in _filas(conn, "SELECT * FROM transacciones ORDER BY id")]

    def rechaza(id_, req, codigo, texto):
        try:
            pasar_movimiento_a_meta(id_, req, conn)
        except HTTPException as error:
            assert error.status_code == codigo and texto in error.detail, (error.status_code, error.detail)
        else:
            raise AssertionError(f"debía rechazarse: {texto}")
    rechaza(ingreso, PasarAMeta(apartado_id=meta), 400, "Solo un gasto")
    rechaza(99999, PasarAMeta(apartado_id=meta), 404, "no encontrada")
    rechaza(cargo, PasarAMeta(apartado_id=99999), 404, "Meta no encontrada")
    rechaza(cargo, PasarAMeta(apartado_id=meta, version_esperada=99), 409, "cambió")
    # Una cuota de compra a meses no aporta a una meta
    conn.execute("UPDATE recurrentes SET total_cuotas = 3, monto_total = 150000 WHERE id = ?", (_fijo_id,))
    conn.commit()
    rechaza(cargo, PasarAMeta(apartado_id=meta), 400, "compra a meses")
    conn.execute("UPDATE recurrentes SET total_cuotas = NULL, monto_total = NULL WHERE id = ?", (_fijo_id,))
    conn.commit()
    assert [dict(f) for f in _filas(conn, "SELECT * FROM transacciones ORDER BY id")] == antes and _guardado(conn, meta) == 0.0 and _guardado(conn, otra) == 0.0
    # Ya hecho, no se puede pasar dos veces ni a otra meta
    pasar_movimiento_a_meta(cargo, PasarAMeta(apartado_id=meta), conn)
    rechaza(cargo, PasarAMeta(apartado_id=otra), 400, "ya forma parte de una meta")
    assert _guardado(conn, meta) == 500.0 and _guardado(conn, otra) == 0.0


def test_sacar_de_la_meta_devuelve_el_gasto_y_solo_si_la_meta_conserva_ese_dinero():
    from routers.apartados import MovimientoApartado, movimiento_apartado
    from routers.movimientos import PasarAMeta, SacarDeMeta, pasar_movimiento_a_meta, sacar_movimiento_de_meta
    conn = _bd()
    _ingreso(conn, 100000)
    meta = _meta(conn, 100000)
    _fijo_id, cargo = _cargo_de_fijo_sin_meta(conn, 800.0)
    original = dict(_filas(conn, "SELECT * FROM transacciones WHERE id = ?", cargo)[0])
    # Pasado a la meta y devuelto enseguida: todo vuelve a como estaba
    pasar_movimiento_a_meta(cargo, PasarAMeta(apartado_id=meta), conn)
    sacar_movimiento_de_meta(cargo, SacarDeMeta(), conn)
    vuelto = dict(_filas(conn, "SELECT * FROM transacciones WHERE id = ?", cargo)[0])
    assert vuelto["apartado_id"] is None and vuelto["rubro"] == "fijos" and vuelto["monto"] == original["monto"] == 800.0, vuelto
    assert _guardado(conn, meta) == 0.0
    # Pasado otra vez, la meta retira parte de ese dinero: ya no se puede devolver a gasto (la meta quedaría en negativo)
    pasar_movimiento_a_meta(cargo, PasarAMeta(apartado_id=meta), conn)
    movimiento_apartado(meta, MovimientoApartado(monto=300, accion="retirar"), conn)
    try:
        sacar_movimiento_de_meta(cargo, SacarDeMeta(), conn)
    except HTTPException as error:
        assert error.status_code == 400 and "ya no tiene ese dinero" in error.detail, error.detail
    else:
        raise AssertionError("dejó la meta en negativo")
    assert _guardado(conn, meta) == 500.0
    # Un movimiento que no es una aportación a una meta no se puede «sacar»
    otro = _filas(conn, "INSERT INTO transacciones (fecha, monto, tipo, categoria_id, rubro) VALUES ('2026-02-12', ?, 'gasto', 1, 'normales') RETURNING id", a_centavos(10))[0]["id"]
    conn.commit()
    try:
        sacar_movimiento_de_meta(otro, SacarDeMeta(), conn)
    except HTTPException as error:
        assert error.status_code == 400, error.detail
    else:
        raise AssertionError("sacó de una meta algo que no estaba en ninguna")


def test_ligar_un_fijo_a_una_meta_liga_tambien_su_tarjeta_y_los_demas_fijos_de_esa_tarjeta_y_al_reves():
    from routers.presupuesto import TarjetaPresupuestoUpdate, actualizar_tarjeta
    conn = _bd()
    _ingreso(conn, 100000)
    _ingreso_fijo(conn, 20000)
    meta = _meta(conn, 10_000_000)   # objetivo enorme: con uno de $100,000 la meta se cumplía según el día del año en que corriera la prueba (los fijos arrancan en marzo)
    conn.execute("UPDATE presupuesto_config SET ingreso_base = 3000000, frecuencia = 'mensual', dia_pago = 1 WHERE id = 1")
    conn.execute("INSERT INTO presupuesto_tarjetas (nombre, icono, color, porcentaje, monto, dia_pago) VALUES ('NU', 'wallet', 'gold', 10.0, 500000, 5)")
    tarjeta = _filas(conn, "SELECT id FROM presupuesto_tarjetas WHERE nombre = 'NU'")[0]["id"]
    for desc in ("NU", "NU · 2.ª quincena"):
        conn.execute("INSERT INTO recurrentes (descripcion, tipo, monto, frecuencia, dia, proxima_fecha, categoria_id, presupuesto_tarjeta_id, activo) "
                     "VALUES (?, 'gasto', 500000, 'mensual', 5, '2026-03-05', 1, ?, 1)", (desc, tarjeta))
    conn.commit()
    ids = [f["id"] for f in _filas(conn, "SELECT id FROM recurrentes WHERE presupuesto_tarjeta_id = ? ORDER BY id", tarjeta)]
    metas = lambda: ([f["apartado_id"] for f in _filas(conn, "SELECT apartado_id FROM recurrentes WHERE presupuesto_tarjeta_id = ? ORDER BY id", tarjeta)],
                     _filas(conn, "SELECT apartado_id FROM presupuesto_tarjetas WHERE id = ?", tarjeta)[0]["apartado_id"])

    # Desde Fijos: ligar UNO de los fijos de la tarjeta la liga a ella y al otro fijo
    editar_recurrente(ids[0], RecurrenteUpdate(apartado_id=meta), conn)
    assert metas() == ([meta, meta], meta), metas()
    # Quitarla también se propaga
    editar_recurrente(ids[1], RecurrenteUpdate(apartado_id=None), conn)
    assert metas() == ([None, None], None), metas()
    # Desde Presupuesto: ligar la tarjeta liga a sus fijos
    actualizar_tarjeta(tarjeta, TarjetaPresupuestoUpdate(apartado_id=meta), conn)
    assert metas() == ([meta, meta], meta), metas()
    actualizar_tarjeta(tarjeta, TarjetaPresupuestoUpdate(apartado_id=None), conn)
    assert metas() == ([None, None], None), metas()
    # Un fijo sin tarjeta se liga a su meta como siempre, sin tocar nada más
    suelto = _fijo(conn, None, 100)
    editar_recurrente(suelto, RecurrenteUpdate(apartado_id=meta), conn)
    assert _filas(conn, "SELECT apartado_id FROM recurrentes WHERE id = ?", suelto)[0]["apartado_id"] == meta and metas() == ([None, None], None)


def test_una_tarjeta_no_se_liga_a_una_meta_cumplida_y_conservar_la_que_ya_tenia_no_se_rechaza():
    from routers.presupuesto import TarjetaPresupuestoUpdate, actualizar_tarjeta
    from finanzas_core import sincronizar_meta_de_tarjeta
    conn = _bd()
    _ingreso(conn, 100000)
    _ingreso_fijo(conn, 20000)
    meta = _meta(conn, 1000)
    conn.execute("UPDATE apartados SET monto_actual = ? WHERE id = ?", (a_centavos(1000), meta))   # ya llegó al objetivo
    conn.execute("UPDATE presupuesto_config SET ingreso_base = 3000000, frecuencia = 'mensual', dia_pago = 1 WHERE id = 1")
    conn.execute("INSERT INTO presupuesto_tarjetas (nombre, icono, color, porcentaje, monto, dia_pago) VALUES ('NU', 'wallet', 'gold', 10.0, 500000, 5)")
    tarjeta = _filas(conn, "SELECT id FROM presupuesto_tarjetas WHERE nombre = 'NU'")[0]["id"]
    conn.execute("INSERT INTO recurrentes (descripcion, tipo, monto, frecuencia, dia, proxima_fecha, categoria_id, presupuesto_tarjeta_id, activo) "
                 "VALUES ('NU', 'gasto', 500000, 'mensual', 5, '2026-03-05', 1, ?, 1)", (tarjeta,))
    conn.commit()
    try:
        actualizar_tarjeta(tarjeta, TarjetaPresupuestoUpdate(apartado_id=meta), conn)
    except HTTPException as error:
        assert error.status_code == 422 and "ya está cumplida" in error.detail, error.detail
    else:
        raise AssertionError("ligó la tarjeta a una meta cumplida: su fijo se habría borrado en el siguiente cargo")
    assert _filas(conn, "SELECT apartado_id FROM recurrentes WHERE descripcion = 'NU'")[0]["apartado_id"] is None
    assert _filas(conn, "SELECT apartado_id FROM presupuesto_tarjetas WHERE id = ?", tarjeta)[0]["apartado_id"] is None
    # La función del núcleo tampoco lo permite por su cuenta
    try:
        sincronizar_meta_de_tarjeta(conn.cursor(), tarjeta, meta)
    except ValueError as error:
        assert "ya está cumplida" in str(error)
    else:
        raise AssertionError("el núcleo ligó una meta cumplida")
    # Una tarjeta que ya tenía esa meta (se cumplió después) se puede seguir editando sin tocar su vínculo
    conn.execute("UPDATE presupuesto_tarjetas SET apartado_id = ? WHERE id = ?", (meta, tarjeta))
    conn.commit()
    actualizar_tarjeta(tarjeta, TarjetaPresupuestoUpdate(nombre="NU renombrada", apartado_id=meta), conn)
    assert _filas(conn, "SELECT nombre, apartado_id FROM presupuesto_tarjetas WHERE id = ?", tarjeta)[0]["nombre"] == "NU renombrada"


def test_pasar_un_gasto_que_cumpliria_la_meta_avisa_primero_y_solo_al_confirmar_quita_sus_fijos():
    from routers.movimientos import PasarAMeta, SacarDeMeta, pasar_movimiento_a_meta, sacar_movimiento_de_meta
    conn = _bd()
    _ingreso(conn, 100000)
    meta = _meta(conn, 1000)
    conn.execute("UPDATE apartados SET monto_actual = ? WHERE id = ?", (a_centavos(800), meta))
    _fijo_id, cargo = _cargo_de_fijo_sin_meta(conn, 500.0)
    conn.execute("INSERT INTO recurrentes (descripcion, tipo, monto, frecuencia, dia, proxima_fecha, categoria_id, apartado_id, activo) "
                 "VALUES ('Aporte a la meta', 'gasto', ?, 'mensual', 1, '2026-03-01', 1, ?, 1)", (a_centavos(100), meta))   # un fijo que le aporta
    conn.commit()
    antes = [dict(f) for f in _filas(conn, "SELECT * FROM transacciones ORDER BY id")]
    # Sin confirmar: avisa (409 con el detalle y los fijos que se quitarían) y no toca nada
    try:
        pasar_movimiento_a_meta(cargo, PasarAMeta(apartado_id=meta), conn)
    except HTTPException as error:
        d = error.detail
        assert error.status_code == 409 and d["codigo"] == "requiere_confirmacion", d
        assert "rebasa el objetivo por $300.00" in d["mensaje"] and "«Aporte a la meta»" in d["mensaje"] and "no se recuperan" in d["mensaje"], d["mensaje"]
    else:
        raise AssertionError("pasó un gasto que rebasa la meta sin avisar")
    assert [dict(f) for f in _filas(conn, "SELECT * FROM transacciones ORDER BY id")] == antes and _guardado(conn, meta) == 800.0
    assert _filas(conn, "SELECT COUNT(*) AS n FROM recurrentes WHERE apartado_id = ?", meta)[0]["n"] == 1
    # Confirmado: se pasa, la meta queda cumplida y se informa qué fijos se quitaron
    r = pasar_movimiento_a_meta(cargo, PasarAMeta(apartado_id=meta, confirmar=True), conn)
    assert r["fijos_quitados"] == ["Aporte a la meta"] and r["nuevo_saldo"] == 1300.0, r
    assert _filas(conn, "SELECT COUNT(*) AS n FROM recurrentes WHERE apartado_id = ?", meta)[0]["n"] == 0
    # Una meta ya cumplida también pide confirmar, y sin fijos que quitar no hay nada que listar
    cargo2 = _filas(conn, "INSERT INTO transacciones (fecha, monto, tipo, categoria_id, rubro) VALUES ('2026-02-12', ?, 'gasto', 1, 'normales') RETURNING id", a_centavos(50))[0]["id"]
    conn.commit()
    try:
        pasar_movimiento_a_meta(cargo2, PasarAMeta(apartado_id=meta), conn)
    except HTTPException as error:
        assert error.status_code == 409 and "rebasa el objetivo" in error.detail["mensaje"] and "gasto fijo" not in error.detail["mensaje"], error.detail
    else:
        raise AssertionError("pasó dinero a una meta ya cumplida sin avisar")


def test_un_gasto_con_fecha_futura_no_pasa_a_una_meta():
    from routers.movimientos import PasarAMeta, pasar_movimiento_a_meta
    conn = _bd()
    _ingreso(conn, 100000)
    meta = _meta(conn, 100000)
    futuro = _filas(conn, "INSERT INTO transacciones (fecha, monto, tipo, categoria_id, rubro) VALUES ('2099-12-31', ?, 'gasto', 1, 'normales') RETURNING id", a_centavos(1000))[0]["id"]
    conn.commit()
    try:
        pasar_movimiento_a_meta(futuro, PasarAMeta(apartado_id=meta), conn)
    except HTTPException as error:
        assert error.status_code == 400 and "fecha futura" in error.detail, error.detail
    else:
        raise AssertionError("la meta recibió dinero que todavía no sale")
    assert _guardado(conn, meta) == 0.0


def test_devolver_a_gasto_un_deposito_que_ya_tuvo_un_retiro_posterior_se_rechaza_aunque_el_saldo_de_hoy_alcance():
    from routers.movimientos import SacarDeMeta, sacar_movimiento_de_meta
    conn = _bd()
    _ingreso(conn, 100000, "2026-01-01")
    meta = _meta(conn, 100000)
    ids = {}
    for etiqueta, fecha, tipo in (("dep1", "2026-11-01", "gasto"), ("ret", "2026-11-16", "ingreso"), ("dep2", "2026-12-01", "gasto")):
        ids[etiqueta] = _filas(conn, "INSERT INTO transacciones (fecha, monto, tipo, categoria_id, apartado_id, rubro) VALUES (?, ?, ?, 1, ?, 'metas') RETURNING id",
                               fecha, a_centavos(500), tipo, meta)[0]["id"]
    conn.execute("UPDATE apartados SET monto_actual = ? WHERE id = ?", (a_centavos(500), meta))   # 500 - 500 + 500
    conn.commit()
    try:
        sacar_movimiento_de_meta(ids["dep1"], SacarDeMeta(), conn)
    except HTTPException as error:
        assert error.status_code == 400 and "ya no tiene ese dinero" in error.detail, error.detail
    else:
        raise AssertionError("dejó la meta en negativo entre el 16 de noviembre y el 1 de diciembre")
    assert _guardado(conn, meta) == 500.0
    # El último depósito sí se puede devolver: la historia queda en 500 - 500 = 0
    sacar_movimiento_de_meta(ids["dep2"], SacarDeMeta(), conn)
    assert _guardado(conn, meta) == 0.0


def test_borrar_una_meta_no_convierte_sus_depositos_en_gasto_ni_su_dinero_devuelto_en_ingreso():
    from routers.apartados import MovimientoApartado, movimiento_apartado
    from finanzas_core import calcular_periodos, gastos_por_categoria_periodo, historial_por_periodos
    conn = _bd()
    _ingreso(conn, 10000, "2026-11-02")
    meta = _meta(conn, 100000)
    movimiento_apartado(meta, MovimientoApartado(monto=3000, accion="depositar"), conn)
    hoy = date.today()
    mes = f"{hoy.year}-{hoy.month:02d}"
    historial = lambda: [(p["inicio"][:7], p["ingresos"], p["gastos"]) for p in historial_por_periodos(conn, hoy)["periodos"]]
    categorias = lambda: gastos_por_categoria_periodo(conn, "2026-01-01", "2099-12-31", "MXN", 20)["total"]
    antes = (historial(), categorias())
    assert antes[1] == 0.0, "un depósito a una meta no es un gasto"
    eliminar_apartado(meta, True, conn)
    assert (historial(), categorias()) == antes, "borrar la meta no cambia lo que fue gasto ni lo que fue ingreso"
    # Y coincide con los periodos del Resumen: ahorro y devolución se compensan, sin gasto ni ingreso nuevos
    periodos = calcular_periodos(conn, hoy, 3)["periodos"]
    assert all(p["gastos"]["total"] == 0 for p in periodos) and round(sum(p["metas"] for p in periodos), 2) == 0.0, [(p["inicio"], p["gastos"]["total"], p["metas"]) for p in periodos]
    # El dinero sigue en la caja: el saldo disponible es el del ingreso original
    assert balance_disponible_a_fecha(conn.cursor(), "2099-12-31") == 10000.0


def test_exportar_avisa_que_un_fijo_hecho_a_mano_con_meta_se_borra_y_pierde_su_aporte():
    conn = _bd()
    meta = _meta(conn, 100000)
    _presupuesto_con_tarjeta_a_meta(conn, meta)
    _fijo(conn, meta, 250)   # «Ahorro»: hecho a mano, ligado a la meta, sin tarjeta
    detalles = exportar_presupuesto_a_fijos_core(conn.cursor(), fecha_base=date(2026, 10, 1))["detalles"]
    borrado = next(d for d in detalles if d["accion"] == "eliminado" and d["descripcion"] == "Ahorro")
    assert "le aportaba a la meta «Emergencia»" in borrado["nota"] and "se pierde ese aporte" in borrado["nota"], borrado
    # Un fijo sin meta se borra sin ese aviso
    conn2 = _bd()
    _fijo(conn2, None, 100)
    sin = next(d for d in exportar_presupuesto_a_fijos_core(conn2.cursor(), fecha_base=date(2026, 10, 1))["detalles"] if d["accion"] == "eliminado")
    assert not sin.get("nota"), sin


def test_al_cumplirse_una_meta_su_tarjeta_del_presupuesto_queda_sin_meta():
    from routers.apartados import MovimientoApartado, movimiento_apartado
    conn = _bd()
    _ingreso(conn, 100000)
    meta = _meta(conn, 500)
    tarjeta = _presupuesto_con_tarjeta_a_meta(conn, meta)
    assert _filas(conn, "SELECT apartado_id FROM presupuesto_tarjetas WHERE id = ?", tarjeta)[0]["apartado_id"] == meta
    movimiento_apartado(meta, MovimientoApartado(monto=500, accion="depositar"), conn)   # la cumple
    assert _filas(conn, "SELECT apartado_id FROM presupuesto_tarjetas WHERE id = ?", tarjeta)[0]["apartado_id"] is None, "la tarjeta seguía ligada a una meta cumplida"
    # Otra meta sin cumplir no suelta a sus tarjetas
    otra = _meta(conn, 100000, "Viaje")
    conn.execute("UPDATE presupuesto_tarjetas SET apartado_id = ? WHERE id = ?", (otra, tarjeta))
    conn.commit()
    movimiento_apartado(otra, MovimientoApartado(monto=100, accion="depositar"), conn)
    assert _filas(conn, "SELECT apartado_id FROM presupuesto_tarjetas WHERE id = ?", tarjeta)[0]["apartado_id"] == otra


def test_la_vista_previa_de_exportar_avisa_cuando_quitaria_o_cambiaria_la_meta_de_un_fijo():
    conn = _bd()
    meta, otra = _meta(conn, 100000), _meta(conn, 100000, "Viaje")
    tarjeta = _presupuesto_con_tarjeta_a_meta(conn, meta)
    exportar_presupuesto_a_fijos_core(conn.cursor(), fecha_base=date(2026, 10, 1))
    conn.commit()
    # Un estado heredado: la tarjeta ya no tiene la meta que el fijo sí tiene (así quedó antes de que se mantuvieran sincronizadas)
    conn.execute("UPDATE presupuesto_tarjetas SET apartado_id = NULL WHERE id = ?", (tarjeta,))
    conn.commit()
    nota = lambda: next(d for d in exportar_presupuesto_a_fijos_core(conn.cursor(), fecha_base=date(2026, 10, 1))["detalles"] if d["descripcion"] == "Ahorro casa")
    d = nota()
    assert d["accion"] == "actualizado" and "Quitaría su meta «Emergencia»" in d["nota"], d
    conn.rollback()
    conn.execute("UPDATE presupuesto_tarjetas SET apartado_id = ? WHERE id = ?", (otra, tarjeta))
    conn.commit()
    assert "Cambiaría su meta de «Emergencia» a «Viaje»" in nota()["nota"]
    conn.rollback()
    # Si coinciden no hay aviso
    conn.execute("UPDATE presupuesto_tarjetas SET apartado_id = ? WHERE id = ?", (meta, tarjeta))
    conn.commit()
    assert "nota" not in nota()


def test_sacar_de_meta_rechaza_un_retiro_y_un_gasto_suelto_sin_tocar_nada():
    """`tipo != 'gasto'` y `apartado_id is None` son las dos guardas que impiden inventar dinero: un retiro de meta no vuelve a bajar la meta."""
    from routers.movimientos import SacarDeMeta, sacar_movimiento_de_meta
    conn = _bd()
    _ingreso(conn, 100000)
    meta = _meta(conn, 100000)
    conn.execute("UPDATE apartados SET monto_actual = ? WHERE id = ?", (a_centavos(800), meta))
    retiro = _filas(conn, "INSERT INTO transacciones (fecha, monto, tipo, categoria_id, apartado_id, rubro) VALUES ('2026-02-05', ?, 'ingreso', 1, ?, 'metas') RETURNING id",
                    a_centavos(200), meta)[0]["id"]
    suelto = _filas(conn, "INSERT INTO transacciones (fecha, monto, tipo, categoria_id, rubro) VALUES ('2026-02-06', ?, 'gasto', 1, 'normales') RETURNING id", a_centavos(50))[0]["id"]
    conn.commit()
    antes = [dict(f) for f in _filas(conn, "SELECT * FROM transacciones ORDER BY id")]
    for id_ in (retiro, suelto):
        try:
            sacar_movimiento_de_meta(id_, SacarDeMeta(), conn)
        except HTTPException as error:
            assert error.status_code == 400 and "aportación a una meta" in error.detail, error.detail
        else:
            raise AssertionError("se aceptó sacar de una meta algo que no es una aportación")
    assert [dict(f) for f in _filas(conn, "SELECT * FROM transacciones ORDER BY id")] == antes and _guardado(conn, meta) == 800.0


def test_pasar_y_sacar_de_una_meta_suben_la_version_y_respetan_la_que_vio_la_pantalla():
    from routers.movimientos import PasarAMeta, SacarDeMeta, pasar_movimiento_a_meta, sacar_movimiento_de_meta
    conn = _bd()
    _ingreso(conn, 100000)
    meta = _meta(conn, 100000)
    _fijo_id, cargo = _cargo_de_fijo_sin_meta(conn, 500.0)
    version = lambda: _filas(conn, "SELECT version FROM transacciones WHERE id = ?", cargo)[0]["version"]
    v0 = version()
    try:
        pasar_movimiento_a_meta(cargo, PasarAMeta(apartado_id=meta, version_esperada=v0 + 7), conn)
    except HTTPException as error:
        assert error.status_code == 409, error.detail
    else:
        raise AssertionError("pasó un movimiento que otra pestaña ya había cambiado")
    assert version() == v0 and _guardado(conn, meta) == 0.0
    pasar_movimiento_a_meta(cargo, PasarAMeta(apartado_id=meta, version_esperada=v0), conn)
    assert version() == v0 + 1 and _guardado(conn, meta) == 500.0
    try:
        sacar_movimiento_de_meta(cargo, SacarDeMeta(version_esperada=v0), conn)   # la versión vieja
    except HTTPException as error:
        assert error.status_code == 409, error.detail
    else:
        raise AssertionError("sacó de la meta con una versión vieja")
    assert version() == v0 + 1 and _guardado(conn, meta) == 500.0
    sacar_movimiento_de_meta(cargo, SacarDeMeta(version_esperada=v0 + 1), conn)
    assert version() == v0 + 2 and _guardado(conn, meta) == 0.0


def test_ligar_la_tarjeta_a_una_meta_no_toca_cuotas_msi_ni_ingresos_ni_tarjetas_msi():
    from finanzas_core import sincronizar_meta_de_tarjeta
    conn = _bd()
    meta = _meta(conn, 100000)
    conn.execute("INSERT INTO presupuesto_tarjetas (nombre, porcentaje, unidad_orden) VALUES ('Casa', 30, 1)")
    tarjeta = _filas(conn, "SELECT id FROM presupuesto_tarjetas WHERE nombre = 'Casa'")[0]["id"]
    def fijo(nombre, tipo, **extra):
        campos = dict(descripcion=nombre, tipo=tipo, monto=a_centavos(100), frecuencia="mensual", dia=1, proxima_fecha="2026-03-01", categoria_id=1, activo=1, presupuesto_tarjeta_id=tarjeta)
        campos.update(extra)
        conn.execute(f"INSERT INTO recurrentes ({', '.join(campos)}) VALUES ({', '.join('?' for _ in campos)})", tuple(campos.values()))
        return _filas(conn, "SELECT id FROM recurrentes WHERE descripcion = ?", nombre)[0]["id"]
    normal = fijo("Renta", "gasto")
    msi = fijo("Tablet", "gasto", monto_total=a_centavos(300), total_cuotas=3, cuotas_generadas=0)
    ingreso = fijo("Bono", "ingreso")
    conn.commit()
    assert sincronizar_meta_de_tarjeta(conn.cursor(), tarjeta, meta) == 1   # solo «Renta»
    conn.commit()
    asignada = {f["descripcion"]: f["apartado_id"] for f in _filas(conn, "SELECT descripcion, apartado_id FROM recurrentes")}
    assert asignada == {"Renta": meta, "Tablet": None, "Bono": None}, asignada
    assert normal and msi and ingreso
    # Una tarjeta de compras a meses no se liga a una meta: ni ella ni nada de lo suyo cambia
    conn.execute("INSERT INTO presupuesto_tarjetas (nombre, porcentaje, unidad_orden, tipo) VALUES ('Meses', 10, 1, 'msi')")
    tarjeta_msi = _filas(conn, "SELECT id FROM presupuesto_tarjetas WHERE nombre = 'Meses'")[0]["id"]
    assert sincronizar_meta_de_tarjeta(conn.cursor(), tarjeta_msi, meta) == 0
    assert _filas(conn, "SELECT apartado_id FROM presupuesto_tarjetas WHERE id = ?", tarjeta_msi)[0]["apartado_id"] is None


def test_exportar_sin_ingreso_no_crea_nomina_omite_tarjetas_de_cero_y_una_msi_con_meta_sale_sin_meta():
    conn = _bd()
    meta = _meta(conn, 20000)
    conn.execute("UPDATE presupuesto_config SET ingreso_base = 3000000, frecuencia = 'mensual', dia_pago = 1 WHERE id = 1")
    conn.execute("INSERT INTO presupuesto_tarjetas (nombre, icono, color, porcentaje, monto, unidad_orden) VALUES ('Renta', 'home', 'blue', 20, 600000, 1)")
    conn.execute("INSERT INTO presupuesto_tarjetas (nombre, icono, color, porcentaje, monto, unidad_orden) VALUES ('Vacía', 'home', 'blue', 0, 0, 1)")
    conn.execute("INSERT INTO presupuesto_tarjetas (nombre, icono, color, porcentaje, monto, unidad_orden, tipo, msi_cuotas, apartado_id) "
                 "VALUES ('Laptop', 'credit-card', 'amber', 5, 150000, 1, 'msi', 6, ?)", (meta,))
    conn.execute("UPDATE presupuesto_unidades SET dia_pago = 5 WHERE orden = 1")
    conn.commit()
    r = exportar_presupuesto_a_fijos_core(conn.cursor(), incluir_ingreso=False, fecha_base=date(2026, 10, 1))
    conn.commit()
    fijos = {f["descripcion"]: f for f in _filas(conn, "SELECT * FROM recurrentes")}
    assert set(fijos) == {"Renta", "Laptop"}, "sin nómina ni la tarjeta de $0"
    assert fijos["Renta"]["monto"] == 6000.0 and fijos["Renta"]["tipo"] == "gasto" and fijos["Renta"]["apartado_id"] is None
    assert fijos["Laptop"]["total_cuotas"] == 6 and fijos["Laptop"]["monto_total"] == 9000.0 and fijos["Laptop"]["apartado_id"] is None, dict(fijos["Laptop"])
    creados = [d for d in r["detalles"] if d["accion"] == "creado"]
    assert r["total_procesados"] == len(creados) == 2, r
    # Con nómina, el ingreso del presupuesto se vuelve un fijo de ingreso
    conn2 = _bd()
    conn2.execute("UPDATE presupuesto_config SET ingreso_base = 3000000, frecuencia = 'mensual', dia_pago = 1 WHERE id = 1")
    conn2.commit()
    exportar_presupuesto_a_fijos_core(conn2.cursor(), incluir_ingreso=True, fecha_base=date(2026, 10, 1))
    ingresos = _filas(conn2, "SELECT monto FROM recurrentes WHERE tipo = 'ingreso'")
    assert [i["monto"] for i in ingresos] == [30000.0]


def test_borrar_un_deposito_con_un_retiro_posterior_se_rechaza_aunque_el_saldo_de_hoy_alcance():
    from routers.movimientos import eliminar_transaccion
    conn = _bd()
    _ingreso(conn, 100000, "2026-01-01")
    meta = _meta(conn, 100000)
    ids = {}
    for etiqueta, fecha, tipo, monto in (("dep1", "2026-01-05", "gasto", 1000), ("ret", "2026-02-05", "ingreso", 800), ("dep2", "2026-03-05", "gasto", 1000)):
        ids[etiqueta] = _filas(conn, "INSERT INTO transacciones (fecha, monto, tipo, categoria_id, apartado_id, rubro) VALUES (?, ?, ?, 1, ?, 'metas') RETURNING id",
                               fecha, a_centavos(monto), tipo, meta)[0]["id"]
    conn.execute("UPDATE apartados SET monto_actual = ? WHERE id = ?", (a_centavos(1200), meta))   # 1000 - 800 + 1000
    conn.commit()
    borrar = lambda id_: eliminar_transaccion(id_, conn, False, "eliminar")
    try:
        borrar(ids["dep1"])
    except HTTPException as error:
        assert error.status_code == 422 and "retiró dinero después" in error.detail, error.detail
    else:
        raise AssertionError("se borró un depósito que dejaba la meta en negativo en febrero")
    assert _guardado(conn, meta) == 1200.0 and len(_filas(conn, "SELECT id FROM transacciones WHERE apartado_id = ?", meta)) == 3
    borrar(ids["dep2"])   # el último depósito sí: la historia queda 1000, 200
    assert _guardado(conn, meta) == 200.0


def test_exportar_no_crea_una_nomina_de_cero_exporta_una_tarjeta_de_un_peso_y_solo_es_msi_quien_tiene_tipo_y_cuotas():
    vacio = _bd()
    vacio.execute("UPDATE presupuesto_config SET ingreso_base = 0, frecuencia = 'mensual', dia_pago = 1 WHERE id = 1")
    vacio.commit()
    exportar_presupuesto_a_fijos_core(vacio.cursor(), incluir_ingreso=True, fecha_base=date(2026, 10, 1))
    assert _filas(vacio, "SELECT COUNT(*) AS n FROM recurrentes")[0]["n"] == 0, "un ingreso de $0 no crea una nómina de $0"
    conn = _bd()
    conn.execute("UPDATE presupuesto_config SET ingreso_base = 3000000, frecuencia = 'mensual', dia_pago = 1 WHERE id = 1")
    conn.execute("INSERT INTO presupuesto_tarjetas (nombre, icono, color, porcentaje, monto, unidad_orden) VALUES ('Un peso', 'home', 'blue', 0, 100, 1)")
    conn.execute("INSERT INTO presupuesto_tarjetas (nombre, icono, color, porcentaje, monto, unidad_orden, tipo, msi_cuotas) VALUES ('Sin cuotas', 'home', 'blue', 0, 20000, 1, 'msi', NULL)")
    conn.execute("INSERT INTO presupuesto_tarjetas (nombre, icono, color, porcentaje, monto, unidad_orden, tipo, msi_cuotas) VALUES ('Resto de cuotas', 'home', 'blue', 0, 30000, 1, 'normal', 6)")
    conn.execute("UPDATE presupuesto_unidades SET dia_pago = 5 WHERE orden = 1")
    conn.commit()
    exportar_presupuesto_a_fijos_core(conn.cursor(), incluir_ingreso=False, fecha_base=date(2026, 10, 1))
    conn.commit()
    fijos = {f["descripcion"]: f for f in _filas(conn, "SELECT * FROM recurrentes")}
    assert set(fijos) == {"Un peso", "Sin cuotas", "Resto de cuotas"}
    assert fijos["Un peso"]["monto"] == 1.0
    assert fijos["Sin cuotas"]["total_cuotas"] is None and fijos["Resto de cuotas"]["total_cuotas"] is None, "sin tipo msi y cuotas no es compra a meses"


def test_exportar_una_tarjeta_dividida_crea_un_fijo_por_parte_con_dinero_y_una_sola_parte_usa_su_dia():
    import json
    conn = _bd()
    conn.execute("UPDATE presupuesto_config SET ingreso_base = 3000000, frecuencia = 'mensual', dia_pago = 1 WHERE id = 1")
    dividida = json.dumps([{"nombre": "Primera", "monto": 700, "dia": 3}, {"nombre": "Segunda", "monto": 300, "dia": 18}, {"nombre": "Vacía", "monto": 0, "dia": 25}])
    una = json.dumps([{"nombre": "Única", "monto": 400, "dia": 9}, {"nombre": "Vacía", "monto": 0, "dia": 25}])
    conn.execute("INSERT INTO presupuesto_tarjetas (nombre, icono, color, porcentaje, monto, distribucion_subperiodos) VALUES ('Casa', 'home', 'blue', 0, 100000, ?)", (dividida,))
    conn.execute("INSERT INTO presupuesto_tarjetas (nombre, icono, color, porcentaje, monto, distribucion_subperiodos) VALUES ('Auto', 'home', 'blue', 0, 40000, ?)", (una,))
    conn.commit()
    exportar_presupuesto_a_fijos_core(conn.cursor(), incluir_ingreso=False, fecha_base=date(2026, 10, 1))
    conn.commit()
    fijos = {f["descripcion"]: (f["monto"], f["dia"], f["proxima_fecha"]) for f in _filas(conn, "SELECT * FROM recurrentes")}
    assert fijos == {"Casa (Primera)": (700.0, 3, "2026-10-03"), "Casa (Segunda)": (300.0, 18, "2026-10-18"), "Auto": (400.0, 9, "2026-10-09")}, fijos


def test_el_deposito_de_una_meta_borrada_no_se_puede_pasar_a_otra_meta_ni_crea_dinero():
    """B-1: al borrar una meta su dinero vuelve a la caja y sus depósitos quedan sueltos con rubro «metas»; pasarlos a otra meta contaría el dinero dos veces."""
    from routers.apartados import MovimientoApartado, movimiento_apartado
    from routers.movimientos import PasarAMeta, pasar_movimiento_a_meta
    conn = _bd()
    _ingreso(conn, 10000, "2026-12-01")
    a, b = _meta(conn, 100000, "A"), _meta(conn, 100000, "B")
    movimiento_apartado(a, MovimientoApartado(monto=3000, accion="depositar"), conn)
    eliminar_apartado(a, True, conn)
    huerfano = _filas(conn, "SELECT id FROM transacciones WHERE rubro = 'metas' AND tipo = 'gasto' AND apartado_id IS NULL")[0]["id"]
    total = lambda: balance_disponible_a_fecha(conn.cursor(), "2099-12-31") + obtener_total_apartados(conn.cursor())
    assert total() == 10000.0
    try:
        pasar_movimiento_a_meta(huerfano, PasarAMeta(apartado_id=b), conn)
    except HTTPException as error:
        assert error.status_code == 400 and "ya no existe" in error.detail, error.detail
    else:
        raise AssertionError("se pasó a otra meta el depósito de una meta que ya se borró")
    assert _guardado(conn, b) == 0.0 and total() == 10000.0, "no se creó dinero"


def _msi(conn, descripcion, cuota, cuotas, desde, activo=1):
    conn.execute("INSERT INTO recurrentes (descripcion, tipo, monto, monto_total, total_cuotas, frecuencia, dia, proxima_fecha, categoria_id, activo) "
                 "VALUES (?, 'gasto', ?, ?, ?, 'mensual', 10, ?, 1, ?)", (descripcion, a_centavos(cuota), a_centavos(cuota * cuotas), cuotas, desde, activo))
    conn.commit()
    return _filas(conn, "SELECT id FROM recurrentes WHERE descripcion = ?", descripcion)[0]["id"]


def test_borrar_una_cuota_de_una_compra_pausada_no_la_reactiva_y_de_una_liquidada_cobra_desde_hoy_no_en_el_pasado():
    """B-2: antes, borrar una cuota reactivaba la compra y la siguiente materialización cobraba de golpe cuotas con fechas ya pasadas."""
    from finanzas_core import ahora_local
    from routers.movimientos import eliminar_transaccion
    hoy = ahora_local().date()
    borrar = lambda conn, id_: eliminar_transaccion(id_, conn, False, "eliminar")

    # Pausada por la persona: sigue pausada y no cobra nada
    conn = _bd()
    _ingreso(conn, 50000)
    msi = _msi(conn, "Laptop", 1000, 6, "2026-02-10")
    materializar_recurrentes(conn, date(2026, 2, 28))
    conn.execute("UPDATE recurrentes SET activo = 0 WHERE id = ?", (msi,))
    conn.commit()
    cuota1 = _filas(conn, "SELECT id FROM transacciones WHERE recurrente_id = ?", msi)[0]["id"]
    borrar(conn, cuota1)
    fila = _filas(conn, "SELECT activo, cuotas_generadas FROM recurrentes WHERE id = ?", msi)[0]
    assert (fila["activo"], fila["cuotas_generadas"]) == (0, 0), dict(fila)
    assert materializar_recurrentes(conn, hoy) == 0 and _filas(conn, "SELECT COUNT(*) AS n FROM transacciones WHERE recurrente_id = ?", msi)[0]["n"] == 0

    # Liquidada: se reactiva con UNA cuota pendiente y su fecha no queda en el pasado
    conn = _bd()
    _ingreso(conn, 50000)
    msi = _msi(conn, "Tele", 1000, 3, "2026-02-10")
    materializar_recurrentes(conn, date(2026, 4, 30))
    assert _filas(conn, "SELECT activo FROM recurrentes WHERE id = ?", msi)[0]["activo"] == 0
    cuota2 = _filas(conn, "SELECT id FROM transacciones WHERE recurrente_id = ? ORDER BY fecha", msi)[1]["id"]
    borrar(conn, cuota2)
    fila = _filas(conn, "SELECT activo, cuotas_generadas, proxima_fecha FROM recurrentes WHERE id = ?", msi)[0]
    assert fila["activo"] == 1 and fila["cuotas_generadas"] == 2 and fila["proxima_fecha"] >= hoy.isoformat(), dict(fila)
    assert materializar_recurrentes(conn, hoy + timedelta(days=62)) >= 1
    nuevas = _filas(conn, "SELECT fecha FROM transacciones WHERE recurrente_id = ? ORDER BY fecha", msi)
    assert len(nuevas) == 3 and all(n["fecha"] >= "2026-02-10" for n in nuevas) and nuevas[-1]["fecha"] >= hoy.isoformat(), [dict(n) for n in nuevas]


if __name__ == "__main__":
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from ejecutor import descubrir, ejecutar

    sys.exit(ejecutar(descubrir(sys.modules[__name__]), "test_fijos_metas"))
