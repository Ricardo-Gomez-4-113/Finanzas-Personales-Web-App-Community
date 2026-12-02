"""tests/test_migraciones.py - Cadena de migraciones, conservación de datos y respaldo previo.

No requiere fastapi. Usa directorios temporales: nunca toca 'data/' del proyecto.
"""

import os
import re
import sqlite3
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import database  # noqa: E402

ACTUAL = database.CURRENT_TENANT_SCHEMA_VERSION


def _migrar_hasta(conn, version):
    anterior = database.CURRENT_TENANT_SCHEMA_VERSION
    database.CURRENT_TENANT_SCHEMA_VERSION = version
    try:
        database.apply_lazy_migrations(conn)
    finally:
        database.CURRENT_TENANT_SCHEMA_VERSION = anterior


def _conteos(conn):
    tablas = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
    return {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in tablas}


def _version(conn):
    return conn.execute("PRAGMA user_version;").fetchone()[0]


def _db_en_version(ruta, version):
    conn = sqlite3.connect(ruta)
    conn.row_factory = sqlite3.Row
    database.configure_sqlite_pragmas(conn)
    _migrar_hasta(conn, version)
    assert _version(conn) == version
    return conn


def test_bd_vacia_llega_a_la_version_actual_e_idempotente():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    database.configure_sqlite_pragmas(conn)
    database.apply_lazy_migrations(conn)
    assert _version(conn) == ACTUAL
    antes = _conteos(conn)
    database.apply_lazy_migrations(conn)
    assert _version(conn) == ACTUAL and _conteos(conn) == antes


def test_actualizar_desde_cada_version_conserva_datos():
    with tempfile.TemporaryDirectory() as tmp:
        for inicio in range(3, ACTUAL):  # v1-v3 se aplican siempre juntas (sin guarda CURRENT >= N)
            ruta = os.path.join(tmp, f"v{inicio}.db")
            conn = _db_en_version(ruta, inicio)
            try:
                conn.execute(
                    "INSERT INTO transacciones (fecha, monto, tipo, descripcion) VALUES ('2026-01-01', 10, 'ingreso', 'dato-previo')"
                )
                conn.commit()
            except sqlite3.Error:
                conn.rollback()  # el esquema de esa versión no admite esta forma; igual se verifican los conteos
            antes = _conteos(conn)
            database.apply_lazy_migrations(conn)
            despues = _conteos(conn)
            assert _version(conn) == ACTUAL, f"desde v{inicio}"
            for tabla, n in antes.items():
                assert despues.get(tabla, 0) >= n, f"v{inicio}->v{ACTUAL}: la tabla {tabla} perdió filas ({n} -> {despues.get(tabla)})"
            assert conn.execute("PRAGMA integrity_check;").fetchone()[0] == "ok"
            assert conn.execute("PRAGMA foreign_key_check;").fetchall() == [], f"desde v{inicio}: FK rotas"
            conn.close()


def test_respaldo_previo_a_migrar_y_rotacion():
    with tempfile.TemporaryDirectory() as tmp:
        tenants = os.path.join(tmp, "tenants")
        backups = os.path.join(tmp, "backups_premigracion")
        os.makedirs(tenants)
        orig = (database.DATA_DIR, database.TENANTS_DIR, database.PREMIGRACION_DIR, set(database._tenants_migrados))
        database.DATA_DIR, database.TENANTS_DIR, database.PREMIGRACION_DIR = tmp, tenants, backups
        try:
            ruta = os.path.join(tenants, "user_9.db")
            conn = _db_en_version(ruta, 8)
            conn.execute("INSERT INTO categorias (nombre, tipo) VALUES ('marca-v8', 'gasto')")
            conn.commit()
            conn.close()

            database.olvidar_tenant("user_9.db")
            database.get_tenant_conn("user_9.db").close()
            copias = os.listdir(backups)
            assert len(copias) == 1 and ".v8." in copias[0], copias
            bak = sqlite3.connect(os.path.join(backups, copias[0]))
            assert bak.execute("PRAGMA user_version;").fetchone()[0] == 8
            assert bak.execute("SELECT COUNT(*) FROM categorias WHERE nombre='marca-v8'").fetchone()[0] == 1
            bak.close()
            actual = sqlite3.connect(ruta)
            assert actual.execute("PRAGMA user_version;").fetchone()[0] == ACTUAL
            actual.close()

            # Ya al día: otra conexión no genera respaldos nuevos
            database.olvidar_tenant("user_9.db")
            database.get_tenant_conn("user_9.db").close()
            assert len(os.listdir(backups)) == 1

            # Rotación: solo se conservan los últimos PREMIGRACION_CONSERVAR
            for i in range(database.PREMIGRACION_CONSERVAR + 2):
                conn = sqlite3.connect(ruta)
                conn.execute("PRAGMA user_version = 11;")
                conn.commit()
                conn.close()
                time.sleep(0.01)
                database.olvidar_tenant("user_9.db")
                database.get_tenant_conn("user_9.db").close()
                time.sleep(1.1)  # el sello del nombre tiene resolución de segundos
            assert len(os.listdir(backups)) == database.PREMIGRACION_CONSERVAR
        finally:
            database.DATA_DIR, database.TENANTS_DIR, database.PREMIGRACION_DIR = orig[:3]
            database._tenants_migrados.clear()
            database._tenants_migrados.update(orig[3])


def test_bd_nueva_no_genera_respaldo():
    with tempfile.TemporaryDirectory() as tmp:
        tenants, backups = os.path.join(tmp, "tenants"), os.path.join(tmp, "bk")
        os.makedirs(tenants)
        orig = (database.DATA_DIR, database.TENANTS_DIR, database.PREMIGRACION_DIR)
        database.DATA_DIR, database.TENANTS_DIR, database.PREMIGRACION_DIR = tmp, tenants, backups
        try:
            database.get_tenant_conn("user_5.db").close()
            assert not os.path.exists(backups) or os.listdir(backups) == []
        finally:
            database.DATA_DIR, database.TENANTS_DIR, database.PREMIGRACION_DIR = orig
            database.olvidar_tenant("user_5.db")


def test_v13_rellena_el_rubro_de_los_movimientos_existentes():
    with tempfile.TemporaryDirectory() as tmp:
        conn = _db_en_version(os.path.join(tmp, "t.db"), 12)
        conn.execute("INSERT INTO recurrentes (descripcion, tipo, monto, frecuencia, dia, proxima_fecha, total_cuotas, cuotas_generadas, activo) VALUES ('Netflix', 'gasto', 300, 'mensual', 5, '2026-11-05', NULL, 0, 1)")
        conn.execute("INSERT INTO recurrentes (descripcion, tipo, monto, frecuencia, dia, proxima_fecha, total_cuotas, cuotas_generadas, monto_total, activo) VALUES ('Celular', 'gasto', 500, 'mensual', 6, '2026-11-06', 6, 1, 3000, 1)")
        conn.execute("INSERT INTO apartados (nombre, tipo, monto_actual) VALUES ('Viaje', 'meta', 0)")
        conn.executemany("INSERT INTO transacciones (fecha, monto, tipo, descripcion, recurrente_id, apartado_id) VALUES (?, ?, ?, ?, ?, ?)", [
            ("2026-10-05", 300, "gasto", "Netflix", 1, None),
            ("2026-10-06", 500, "gasto", "Celular (2/6)", 2, None),
            ("2026-10-07", 1000, "gasto", "Súper", None, None),
            ("2026-10-08", 14000, "ingreso", "Nómina", None, None),
            ("2026-10-09", 800, "gasto", "Ahorro Viaje", None, 1),
        ])
        conn.commit()
        _migrar_hasta(conn, 13)
        assert _version(conn) == 13
        rubros = dict(conn.execute("SELECT descripcion, rubro FROM transacciones").fetchall())
        assert rubros == {"Netflix": "fijos", "Celular (2/6)": "msi", "Súper": "normales",
                          "Nómina": "ingreso", "Ahorro Viaje": "metas"}, rubros
        _migrar_hasta(conn, 13)  # idempotente
        assert _version(conn) == 13


def test_v15_pasa_las_tarjetas_del_tablero_general_al_pago_1():
    with tempfile.TemporaryDirectory() as tmp:
        conn = _db_en_version(os.path.join(tmp, "t.db"), 14)
        conn.execute("UPDATE presupuesto_config SET ingreso_base = 9000, frecuencia = 'quincenal', dia_pago = 15, subdivision_tipo = 'quincenas', subdivision_config = '[{\"id\": \"q1\"}]' WHERE id = 1")
        conn.execute("INSERT INTO presupuesto_tarjetas (nombre, icono, color, porcentaje, monto, notas, orden, dia_pago, distribucion_subperiodos) VALUES ('Renta', 'home', 'blue', 50, 4500, '', 1, 10, '[{\"id\": \"q1\"}]')")
        conn.execute("INSERT INTO presupuesto_tarjetas (nombre, icono, color, porcentaje, monto, notas, orden, unidad_orden) VALUES ('Luz', 'x', 'amber', 10, 900, '', 1, 2)")
        conn.commit()
        _migrar_hasta(conn, 15)
        assert _version(conn) == 15
        tarjetas = dict(conn.execute("SELECT nombre, unidad_orden FROM presupuesto_tarjetas").fetchall())
        assert tarjetas == {"Renta": 1, "Luz": 2}, tarjetas
        # El pago 1 toma el día del ingreso fijo; la subdivisión deja de existir
        assert conn.execute("SELECT dia_pago FROM presupuesto_unidades WHERE orden = 1").fetchone()[0] == 15
        assert conn.execute("SELECT subdivision_tipo FROM presupuesto_config WHERE id = 1").fetchone()[0] == "ninguna"
        assert conn.execute("SELECT distribucion_subperiodos FROM presupuesto_tarjetas WHERE nombre = 'Renta'").fetchone()[0] is None
        _migrar_hasta(conn, 15)  # idempotente
        assert _version(conn) == 15


def test_v16_tarjetas_msi_y_tarjetas_normales_quedan_intactas():
    with tempfile.TemporaryDirectory() as tmp:
        conn = _db_en_version(os.path.join(tmp, "t.db"), 15)
        conn.execute("INSERT INTO presupuesto_tarjetas (nombre, icono, color, porcentaje, monto, notas, orden, unidad_orden) VALUES ('Luz', 'x', 'amber', 10, 900, '', 1, 1)")
        conn.commit()
        _migrar_hasta(conn, 16)
        assert _version(conn) == 16
        fila = conn.execute("SELECT tipo, msi_cuotas, monto FROM presupuesto_tarjetas WHERE nombre = 'Luz'").fetchone()
        assert tuple(fila) == ("normal", None, 900.0), tuple(fila)
        _migrar_hasta(conn, 16)  # idempotente
        assert _version(conn) == 16

def test_v17_normaliza_quincenales_y_no_toca_mensuales():
    with tempfile.TemporaryDirectory() as tmp:
        conn = _db_en_version(os.path.join(tmp, "t.db"), 16)
        filas = [
            ("Nómina octubre", "quincenal", "2026-10-30"),   # día 30 no es 15 ni fin de mes: pasa a 31
            ("Nómina 7", "quincenal", "2026-10-07"),         # antes del 15: pasa al 15
            ("Nómina 15", "quincenal", "2026-10-15"),        # ya es válida: no cambia
            ("Renta", "mensual", "2026-10-30"),              # mensual: no cambia
        ]
        for desc, frec, prox in filas:
            conn.execute(
                "INSERT INTO recurrentes (descripcion, tipo, monto, frecuencia, dia, proxima_fecha, cuotas_generadas, activo) "
                "VALUES (?, 'ingreso', 1000, ?, 30, ?, 0, 1)", (desc, frec, prox))
        conn.commit()
        _migrar_hasta(conn, 17)
        assert _version(conn) == 17
        obtenido = {r["descripcion"]: (r["proxima_fecha"], r["dia"]) for r in conn.execute("SELECT * FROM recurrentes")}
        assert obtenido == {
            "Nómina octubre": ("2026-10-31", 31),
            "Nómina 7": ("2026-10-15", 15),
            "Nómina 15": ("2026-10-15", 30),
            "Renta": ("2026-10-30", 30),
        }, obtenido
        _migrar_hasta(conn, 17)  # idempotente
        assert _version(conn) == 17

def test_v18_agrega_version_a_los_movimientos_existentes():
    with tempfile.TemporaryDirectory() as tmp:
        conn = _db_en_version(os.path.join(tmp, "t.db"), 17)
        conn.execute(
            "INSERT INTO transacciones (fecha, monto, tipo, descripcion, categoria_id) "
            "VALUES ('2026-10-02', 100, 'gasto', 'previo', 2)")
        conn.commit()
        _migrar_hasta(conn, 18)
        assert _version(conn) == 18
        assert conn.execute("SELECT version FROM transacciones WHERE descripcion = 'previo'").fetchone()[0] == 1
        _migrar_hasta(conn, 18)  # idempotente
        assert _version(conn) == 18


def test_v19_repara_fechas_imposibles_de_los_movimientos():
    # Antes de validar la fecha real, un 2026-11-31 se guardaba y dejaba /api/resumen en 500
    from datetime import date
    from finanzas_core import calcular_periodos
    with tempfile.TemporaryDirectory() as tmp:
        conn = _db_en_version(os.path.join(tmp, "t.db"), 18)
        filas = [
            ("2026-11-31", "Cena"),        # noviembre tiene 30 días
            ("2026-02-30", None),          # sin descripción
            ("2028-02-30", "Bisiesto"),    # febrero bisiesto
            ("2026-13-05", "Mes 13"),
            ("2026-10-00", "Día cero"),
            ("2026-10-05", "Normal"),      # válida: no se toca
            ("9999-01-01", "Año lejano"),  # fecha real aunque rara: no se toca
        ]
        for fecha, desc in filas:
            conn.execute("INSERT INTO transacciones (fecha, monto, tipo, descripcion, categoria_id) VALUES (?, 100, 'gasto', ?, 1)", (fecha, desc))
        conn.commit()
        try:
            calcular_periodos(conn, date(2026, 11, 10))
        except ValueError:
            pass
        else:
            raise AssertionError("el escenario debe reproducir el fallo antes de migrar")

        _migrar_hasta(conn, 19)
        assert _version(conn) == 19
        sin_nota = lambda d: re.sub(r"\s*\(fecha original [^)]*\)", "", d or "")
        obtenido = {sin_nota(r["descripcion"]): r["fecha"] for r in conn.execute("SELECT fecha, descripcion FROM transacciones")}
        assert obtenido == {
            "Cena": "2026-11-30", "": "2026-02-28", "Bisiesto": "2028-02-29", "Mes 13": "2026-12-05",
            "Día cero": "2026-10-01", "Normal": "2026-10-05", "Año lejano": "9999-01-01",
        }, obtenido
        notas = {r["fecha"]: r["descripcion"] for r in conn.execute("SELECT fecha, descripcion FROM transacciones")}
        assert notas["2026-11-30"] == "Cena (fecha original 2026-11-31)", notas
        assert notas["2026-02-28"] == "(fecha original 2026-02-30)", notas
        assert notas["2026-10-05"] == "Normal" and notas["9999-01-01"] == "Año lejano"
        calcular_periodos(conn, date(2026, 11, 10))  # ya no falla

        antes = [tuple(r) for r in conn.execute("SELECT id, fecha, descripcion FROM transacciones ORDER BY id")]
        _migrar_hasta(conn, 19)  # idempotente: no repite la nota ni cambia nada
        assert [tuple(r) for r in conn.execute("SELECT id, fecha, descripcion FROM transacciones ORDER BY id")] == antes


def test_v20_vincula_por_id_las_tarjetas_que_coinciden_con_una_meta_por_nombre():
    with tempfile.TemporaryDirectory() as tmp:
        conn = _db_en_version(os.path.join(tmp, "t.db"), 19)
        conn.execute("INSERT INTO apartados (id, nombre, tipo, monto_actual) VALUES (1, 'Viaje', 'meta', 0), (2, 'Fondo', 'libre', 0)")
        for nombre in ("  viaje ", "Despensa", "FONDO"):   # coincide sin distinguir mayúsculas ni espacios, o no coincide
            conn.execute("INSERT INTO presupuesto_tarjetas (nombre, icono, color, porcentaje, monto, notas, orden) VALUES (?, 'wallet', 'gold', 10, 1000, '', 1)", (nombre,))
        conn.commit()
        _migrar_hasta(conn, 20)
        assert _version(conn) == 20
        vinculos = {r["nombre"].strip().lower(): r["apartado_id"] for r in conn.execute("SELECT nombre, apartado_id FROM presupuesto_tarjetas")}
        assert vinculos == {"viaje": 1, "despensa": None, "fondo": 2}, vinculos
        # Desvincular y re-migrar no vuelve a unirlas por nombre
        conn.execute("UPDATE presupuesto_tarjetas SET apartado_id = NULL")
        conn.commit()
        _migrar_hasta(conn, 20)
        assert conn.execute("SELECT COUNT(*) FROM presupuesto_tarjetas WHERE apartado_id IS NOT NULL").fetchone()[0] == 0


def test_v21_pasa_el_dinero_a_centavos_sin_perder_nada():
    with tempfile.TemporaryDirectory() as tmp:
        conn = _db_en_version(os.path.join(tmp, "t.db"), 20)
        for i in range(10):
            conn.execute("INSERT INTO transacciones (fecha, monto, tipo, descripcion) VALUES ('2026-10-01', 0.1, 'gasto', ?)", (f"diez centavos {i}",))
        conn.execute("INSERT INTO transacciones (fecha, monto, tipo, descripcion) VALUES ('2026-10-02', 1234.56, 'ingreso', 'sueldo')")
        conn.execute("INSERT INTO transacciones (fecha, monto, tipo, descripcion) VALUES ('2026-10-03', 19.99, 'gasto', 'cuenta')")
        conn.execute("INSERT INTO apartados (id, nombre, tipo, monto_actual, meta_monto) VALUES (1, 'Viaje', 'meta', 333.33, 5000.5), (2, 'Libre', 'libre', 0, NULL)")
        conn.execute("INSERT INTO recurrentes (descripcion, tipo, monto, frecuencia, dia, proxima_fecha, total_cuotas, monto_total) VALUES ('Curso', 'gasto', 333.34, 'mensual', 5, '2026-11-05', 3, 1000.01)")
        conn.execute("INSERT INTO recurrentes (descripcion, tipo, monto, frecuencia, dia, proxima_fecha) VALUES ('Nómina', 'ingreso', 14000, 'quincenal', 15, '2026-11-15')")
        conn.execute("UPDATE presupuesto_config SET ingreso_base = 28000.5")
        conn.execute("INSERT INTO presupuesto_tarjetas (nombre, icono, color, porcentaje, monto, notas, orden) VALUES ('Ocio', 'x', 'gold', 5, 1500.75, '', 1)")
        conn.execute("INSERT INTO cuentas_rendimiento (nombre, capital, tasa_anual, fecha_base) VALUES ('Cetes', 12345.67, 7.5, '2026-09-01')")
        conn.commit()
        conteos = _conteos(conn)
        otros = [tuple(r) for r in conn.execute("SELECT descripcion, fecha, categoria_id FROM transacciones ORDER BY id")]

        _migrar_hasta(conn, 21)
        assert _version(conn) == 21
        assert _conteos(conn) == conteos
        assert [tuple(r) for r in conn.execute("SELECT descripcion, fecha, categoria_id FROM transacciones ORDER BY id")] == otros

        def valores(tabla, columna, orden="id"):
            return [r[0] for r in conn.execute(f"SELECT {columna} FROM {tabla} ORDER BY {orden}")]

        # Cada columna de dinero queda declarada INTEGER y guarda centavos enteros
        for tabla, columna in (("transacciones", "monto"), ("apartados", "monto_actual"), ("apartados", "meta_monto"), ("recurrentes", "monto"),
                               ("recurrentes", "monto_total"), ("presupuesto_config", "ingreso_base"), ("presupuesto_tarjetas", "monto"),
                               ("cuentas_rendimiento", "capital"), ("cuentas", "saldo_inicial")):
            tipo = next(r[2] for r in conn.execute(f"PRAGMA table_info({tabla})") if r[1] == columna)
            assert tipo == "INTEGER", (tabla, columna, tipo)
            assert conn.execute(f"SELECT COUNT(*) FROM {tabla} WHERE typeof({columna}) NOT IN ('integer', 'null')").fetchone()[0] == 0, (tabla, columna)
        assert valores("transacciones", "monto") == [10] * 10 + [123456, 1999]
        assert conn.execute("SELECT SUM(monto) FROM transacciones WHERE descripcion LIKE 'diez%'").fetchone()[0] == 100   # diez veces 0.10 suman exactamente 1.00
        assert valores("apartados", "monto_actual") == [33333, 0] and valores("apartados", "meta_monto") == [500050, None]
        assert valores("recurrentes", "monto") == [33334, 1400000] and valores("recurrentes", "monto_total") == [100001, None]
        assert valores("presupuesto_config", "ingreso_base") == [2800050]
        assert valores("presupuesto_tarjetas", "monto") == [150075]
        assert valores("cuentas_rendimiento", "capital") == [1234567]

        # Repetir la conversión no toca nada, y la base conserva su integridad
        database._pasar_dinero_a_centavos(conn.cursor())
        assert valores("transacciones", "monto") == [10] * 10 + [123456, 1999]
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        # Los índices de las tablas reconstruidas siguen en pie
        indices = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
        assert {"idx_transacciones_fecha", "uq_transacciones_rec_fecha", "idx_recurrentes_tarjeta"} <= indices, indices


def test_v22_crea_la_tabla_de_cancelados_sin_tocar_nada_y_es_idempotente():
    with tempfile.TemporaryDirectory() as tmp:
        conn = _db_en_version(os.path.join(tmp, "t.db"), 21)
        conn.execute("INSERT INTO transacciones (fecha, monto, tipo, descripcion) VALUES ('2026-10-01', 1999, 'gasto', 'cuenta')")
        conn.commit()
        conteos = _conteos(conn)

        _migrar_hasta(conn, 22)
        assert _version(conn) == 22
        assert _conteos(conn) == {**conteos, "transacciones_canceladas": 0}
        columnas = {r[1]: r[2] for r in conn.execute("PRAGMA table_info(transacciones_canceladas)")}
        assert columnas["monto"] == "INTEGER" and {"id_original", "fecha", "tipo", "descripcion", "cancelado_en"} <= set(columnas), columnas
        assert conn.execute("PRAGMA foreign_key_list(transacciones_canceladas)").fetchall() == []   # la copia sobrevive a lo que borre el usuario

        _migrar_hasta(conn, 22)   # volver a correrla no falla ni cambia nada
        assert _version(conn) == 22 and _conteos(conn) == {**conteos, "transacciones_canceladas": 0}


def test_v23_crea_la_tabla_de_avisos_sin_tocar_nada_y_es_idempotente():
    with tempfile.TemporaryDirectory() as tmp:
        conn = _db_en_version(os.path.join(tmp, "t.db"), 22)
        conn.execute("INSERT INTO transacciones (fecha, monto, tipo, descripcion) VALUES ('2026-10-01', 1999, 'gasto', 'cuenta')")
        conn.commit()
        conteos = _conteos(conn)

        _migrar_hasta(conn, 23)
        assert _version(conn) == 23
        assert _conteos(conn) == {**conteos, "notificaciones": 0}
        columnas = {r[1] for r in conn.execute("PRAGMA table_info(notificaciones)")}
        assert {"tipo", "clave", "titulo", "texto", "creada_en", "leida"} <= columnas, columnas
        conn.execute("INSERT INTO notificaciones (tipo, clave, titulo, texto, creada_en) VALUES ('t', 'k', 'x', 'y', '2026-10-01 10:00:00')")
        try:
            conn.execute("INSERT INTO notificaciones (tipo, clave, titulo, texto, creada_en) VALUES ('t', 'k', 'x', 'y', '2026-10-01 10:00:00')")
        except sqlite3.IntegrityError:
            pass
        else:
            raise AssertionError("la misma clave no debe poder avisarse dos veces")
        conn.rollback()

        _migrar_hasta(conn, 23)   # volver a correrla no falla ni cambia nada
        assert _version(conn) == 23 and _conteos(conn) == {**conteos, "notificaciones": 0}


def test_v24_agrega_las_columnas_de_entrega_por_telegram_sin_tocar_los_avisos_y_es_idempotente():
    with tempfile.TemporaryDirectory() as tmp:
        conn = _db_en_version(os.path.join(tmp, "t.db"), 23)
        conn.execute("INSERT INTO notificaciones (tipo, clave, titulo, texto, creada_en) VALUES ('meta_cumplida', 'k1', 'T', 'x', '2026-10-01 10:00:00')")
        conn.commit()
        conteos = _conteos(conn)

        _migrar_hasta(conn, 24)
        assert _version(conn) == 24 and _conteos(conn) == conteos
        columnas = {r[1]: (r[2], r[4]) for r in conn.execute("PRAGMA table_info(notificaciones)")}
        assert columnas["entrega_telegram"] == ("INTEGER", "0") and columnas["intentos_telegram"] == ("INTEGER", "0") and "reclamado_en" in columnas, columnas
        fila = conn.execute("SELECT entrega_telegram, intentos_telegram, reclamado_en, titulo FROM notificaciones").fetchone()
        assert tuple(fila) == (0, 0, None, "T"), "los avisos que ya había quedan pendientes de entregar y lo demás intacto"

        _migrar_hasta(conn, 24)   # volver a correrla no falla ni cambia nada
        assert _version(conn) == 24 and _conteos(conn) == conteos
        conn.execute("PRAGMA user_version = 23")   # una base a medio migrar (las columnas ya están) tampoco falla
        conn.commit()
        _migrar_hasta(conn, 24)
        assert _version(conn) == 24


def test_v25_agrega_el_tipo_de_activo_sin_tocar_las_posiciones_y_es_idempotente():
    with tempfile.TemporaryDirectory() as tmp:
        conn = _db_en_version(os.path.join(tmp, "t.db"), 24)
        conn.execute("INSERT INTO inversiones (ticker, cantidad, precio_promedio, precio_actual, moneda) VALUES ('VUAAN.MX', 34, 2000, 2805, 'MXN')")
        conn.commit()
        conteos = _conteos(conn)

        _migrar_hasta(conn, 25)
        assert _version(conn) == 25 and _conteos(conn) == conteos
        columnas = {r[1]: r[2] for r in conn.execute("PRAGMA table_info(inversiones)")}
        assert columnas.get("tipo_activo") == "TEXT", columnas
        fila = conn.execute("SELECT ticker, cantidad, precio_promedio, precio_actual, moneda, tipo_activo FROM inversiones").fetchone()
        assert tuple(fila) == ("VUAAN.MX", 34, 2000, 2805, "MXN", None), "la posición sigue igual y queda sin clasificar: nada se adivina"

        _migrar_hasta(conn, 25)   # volver a correrla no falla ni cambia nada
        assert _version(conn) == 25 and _conteos(conn) == conteos
        conn.execute("PRAGMA user_version = 24")   # una base a medio migrar (la columna ya está) tampoco falla
        conn.commit()
        _migrar_hasta(conn, 25)
        assert _version(conn) == 25


def test_un_alter_que_falla_por_otra_causa_no_marca_la_migracion_como_hecha():
    """El ALTER TABLE ADD COLUMN solo se tolera si la columna ya existe; cualquier otro error del SQL debe salir."""
    with tempfile.TemporaryDirectory() as tmp:
        conn = _db_en_version(os.path.join(tmp, "t.db"), 15)
        conn.execute("DROP TABLE presupuesto_tarjetas")   # el ALTER de v16 ya no tiene tabla donde agregar la columna
        conn.commit()
        try:
            _migrar_hasta(conn, 16)
        except sqlite3.OperationalError as error:
            assert "no such table" in str(error), error
        else:
            raise AssertionError("la migración v16 terminó sin error aunque su ALTER TABLE falló")
        assert _version(conn) == 15, "la versión no debe subir si la migración falló"

        # Con la columna ya agregada (base a medio migrar) sigue siendo idempotente
        conn2 = _db_en_version(os.path.join(tmp, "u.db"), 16)
        conn2.execute("PRAGMA user_version = 15")
        conn2.commit()
        _migrar_hasta(conn2, 16)
        assert _version(conn2) == 16


def test_v25_no_traga_un_error_que_no_sea_columna_duplicada():
    """Si el ALTER del tipo de activo falla por otra causa (aquí, no hay tabla), el error sale y la versión no sube a 25."""
    with tempfile.TemporaryDirectory() as tmp:
        conn = _db_en_version(os.path.join(tmp, "t.db"), 24)
        conn.execute("DROP TABLE inversiones")
        conn.commit()
        try:
            _migrar_hasta(conn, 25)
        except sqlite3.OperationalError as error:
            assert "no such table" in str(error), error
        else:
            raise AssertionError("la migración v25 terminó sin error aunque su ALTER TABLE falló")
        assert _version(conn) == 24


if __name__ == "__main__":
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from ejecutor import ejecutar_modulo
    sys.exit(ejecutar_modulo(sys.modules[__name__], "test_migraciones"))
