"""routers/movimientos.py - Movimientos de caja y resúmenes patrimoniales."""

from fastapi import APIRouter
from fastapi import HTTPException, Depends, Query
try:
    from fastapi import Query
except ImportError:
    def Query(default=None, *a, **kw): return default
from pydantic import BaseModel, Field, field_validator
from typing import Literal, Optional, List
import re
import sqlite3

from dinero import MONTO_MINIMO, a_centavos
from finanzas_core import (
    ahora_local,
    clase_movimiento,
    fecha_corta,
    pesos_en_mensaje,
    calcular_resumen,
    gastos_por_categoria_periodo,
    historial_por_periodos,
    ventana_periodo_actual,
    archivar_movimiento_cancelado,
    deficit_al_eliminar_lote,
    deshacer_efectos_de_movimiento,
    ordenar_para_revertir,
    convertir,
    materializar_recurrentes,
    validar_saldo_disponible_fecha,
    validar_eliminacion_transaccion,
    validar_edicion_transaccion,
    validar_limite_cargos_ventana,
    validar_fecha_operativa,
    obtener_total_apartados,
    cerrar_meta_si_cumplida,
    historial_de_meta_queda_sin_negativos,
    validar_comprometido_dentro_de_ingresos_fijos,
)
from mercado import obtener_tasas_cambio, TASA_MXN_RESPALDO, TASA_EUR_RESPALDO
from observabilidad import registrar_error_servidor
from security import (
    get_tenant_db,
    iniciar_escritura,
)

router = APIRouter()

class EliminarLoteRequest(BaseModel):
    ids: Optional[List[int]] = Field(None, max_length=1000)
    todos: bool = False
    forzar: bool = False
    # «eliminar»: se borra sin rastro. «cancelar»: el dinero vuelve igual, pero queda constancia como cancelado.
    modo: Literal['eliminar', 'cancelar'] = 'eliminar'

class Transaccion(BaseModel):
    fecha: str = Field(..., pattern=r"^\d{4}-\d{2}-\d{2}$", description="Fecha en formato ISO YYYY-MM-DD")
    monto: float = Field(..., ge=MONTO_MINIMO, le=1e12, description="Monto de al menos medio centavo (0.005)")
    tipo: Literal['gasto', 'ingreso'] = Field(..., description="Tipo de movimiento")
    categoria_id: Optional[int] = Field(1, description="ID de categoría")
    descripcion: Optional[str] = Field(None, max_length=255, description="Concepto o detalle")

    @field_validator("fecha")
    @classmethod
    def _fecha_real(cls, v: str) -> str:
        return validar_fecha_operativa(v)


class CategoriaCreate(BaseModel):
    nombre: str = Field(..., min_length=1, max_length=50)
    tipo: Literal['gasto', 'ingreso']


def validar_categoria(cursor, categoria_id) -> None:
    if categoria_id is None:
        return
    if not cursor.execute("SELECT 1 FROM categorias WHERE id = ?", (categoria_id,)).fetchone():
        raise HTTPException(status_code=400, detail="La categoría indicada no existe.")


def es_cuota_msi(cursor, recurrente_id) -> bool:
    if recurrente_id is None:
        return False
    fila = cursor.execute("SELECT total_cuotas FROM recurrentes WHERE id = ?", (recurrente_id,)).fetchone()
    return bool(fila) and fila["total_cuotas"] is not None


class TransaccionUpdate(BaseModel):
    fecha: Optional[str] = Field(None, pattern=r"^\d{4}-\d{2}-\d{2}$")
    monto: Optional[float] = Field(None, ge=MONTO_MINIMO, le=1e12)
    tipo: Optional[Literal['gasto', 'ingreso']] = None
    categoria_id: Optional[int] = None
    descripcion: Optional[str] = Field(None, max_length=255)
    # Versión con la que el formulario abrió el movimiento. Si ya no coincide, otra pestaña lo cambió antes.
    version_esperada: Optional[int] = None

    @field_validator("fecha")
    @classmethod
    def _fecha_real(cls, v: Optional[str]) -> Optional[str]:
        return validar_fecha_operativa(v) if v is not None else v


# =============================================================================
# ENDPOINTS MULTI-TENANT: MOVIMIENTOS (TRANSACCIONES DE CAJA)
# =============================================================================

@router.post("/api/transacciones", summary="Registrar nuevo movimiento")
def crear_transaccion(t: Transaccion, conn: sqlite3.Connection = Depends(get_tenant_db)):
    cursor = conn.cursor()
    validar_categoria(cursor, t.categoria_id)

    if t.tipo == 'gasto':
        try:
            validar_saldo_disponible_fecha(cursor, t.fecha, t.monto, t.tipo)
            validar_limite_cargos_ventana(cursor, t.fecha, t.monto)
            validar_comprometido_dentro_de_ingresos_fijos(conn, ahora_local().date(), t.fecha, t.monto)
        except ValueError as e:
            raise HTTPException(status_code=422, detail=str(e))

    cursor.execute(
        """
        INSERT INTO transacciones (fecha, monto, tipo, categoria_id, descripcion, rubro)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (t.fecha, a_centavos(t.monto), t.tipo, t.categoria_id, t.descripcion, clase_movimiento(t.tipo, None, None, False))
    )
    conn.commit()
    return {"mensaje": "Transacción guardada con éxito"}

@router.delete("/api/transacciones/{id_transaccion}", summary="Eliminar o cancelar un movimiento")
def eliminar_transaccion(
    id_transaccion: int,
    conn: sqlite3.Connection = Depends(get_tenant_db),
    forzar: bool = Query(False),
    modo: str = Query("eliminar", pattern="^(eliminar|cancelar)$")
):
    if isinstance(forzar, sqlite3.Connection):
        conn = forzar
        forzar = False
    elif not isinstance(forzar, bool):
        forzar = bool(getattr(forzar, 'default', False))
    if not isinstance(modo, str):   # llamada directa a la función: el valor por omisión llega como Query(...)
        modo = getattr(modo, 'default', 'eliminar')

    cursor = conn.cursor()
    trans = cursor.execute("SELECT * FROM transacciones WHERE id = ?", (id_transaccion,)).fetchone()
    if not trans:
        raise HTTPException(status_code=404, detail="Transacción no encontrada")

    if trans["tipo"] == 'ingreso' and not forzar:
        try:
            validar_eliminacion_transaccion(cursor, id_transaccion)
        except ValueError as e:
            raise HTTPException(status_code=422, detail=str(e))

    # Un depósito que ya tuvo un retiro posterior no se quita aunque el saldo de hoy alcance: la historia de la meta quedaría en negativo
    if trans["apartado_id"] is not None and trans["tipo"] == 'gasto' and not historial_de_meta_queda_sin_negativos(cursor, trans["apartado_id"], id_transaccion):
        raise HTTPException(status_code=422, detail="No es posible eliminar este depósito porque la meta ya retiró dinero después de recibirlo. "
                                                    "Primero elimina los retiros posteriores.")

    # Movimiento de meta o cuota de un fijo: se deshace su efecto (un retiro devuelve el dinero a la meta)
    try:
        deshacer_efectos_de_movimiento(cursor, trans)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))

    # «Cancelar operación» deja constancia; «Eliminar» no deja rastro. Las dos, en la misma transacción SQL.
    if modo == 'cancelar':
        archivar_movimiento_cancelado(cursor, trans)
    cursor.execute("DELETE FROM transacciones WHERE id = ?", (id_transaccion,))
    conn.commit()
    if modo == 'cancelar':
        return {"mensaje": "Operación cancelada: el dinero volvió a tu saldo."}
    return {"mensaje": "Transacción eliminada con éxito"}


@router.post("/api/transacciones/eliminar-lote", summary="Eliminar movimientos por lote o vaciado total")
def eliminar_transacciones_lote(
    req: EliminarLoteRequest,
    conn: sqlite3.Connection = Depends(get_tenant_db)
):
    cursor = conn.cursor()
    if req.todos and req.modo == 'cancelar':
        raise HTTPException(status_code=422, detail="Vaciar todos los movimientos solo se hace con «Eliminar».")
    if req.todos:
        transacciones = cursor.execute("SELECT * FROM transacciones").fetchall()
    elif req.ids:
        if not req.ids:
            return {"mensaje": "No se especificaron movimientos para eliminar", "eliminados": 0}
        placeholders = ",".join("?" for _ in req.ids)
        transacciones = cursor.execute(
            f"SELECT * FROM transacciones WHERE id IN ({placeholders})",
            tuple(req.ids)
        ).fetchall()
    else:
        return {"mensaje": "No se especificaron movimientos para eliminar", "eliminados": 0}

    if not transacciones:
        return {"mensaje": "No se encontraron movimientos para eliminar", "eliminados": 0}

    # Validación de déficit si no es forzado y no es vaciado total
    if not req.forzar and not req.todos:
        try:
            deficit = deficit_al_eliminar_lote(cursor, transacciones)
        except ValueError as e:
            raise HTTPException(status_code=422, detail=str(e))
        if deficit is not None:
            deficit_encontrado, fecha_deficit = deficit
            raise HTTPException(
                status_code=422,
                detail=(
                    f"No es posible eliminar los movimientos seleccionados: tu saldo quedaría en "
                    f"{pesos_en_mensaje(-deficit_encontrado)} el {fecha_corta(fecha_deficit)}. "
                    f"Puedes forzar la eliminación si deseas continuar."
                )
            )

    # Procesar ajustes en una transacción SQL atómica
    for t in ordenar_para_revertir(transacciones):
        try:
            deshacer_efectos_de_movimiento(cursor, t)
        except ValueError as e:
            raise HTTPException(status_code=422, detail=str(e))
        if req.modo == 'cancelar':
            archivar_movimiento_cancelado(cursor, t)

    if req.todos:
        cursor.execute("DELETE FROM transacciones")
    else:
        ids_del = tuple(t["id"] for t in transacciones)
        pl = ",".join("?" for _ in ids_del)
        cursor.execute(f"DELETE FROM transacciones WHERE id IN ({pl})", ids_del)

    conn.commit()
    accion = "cancelaron" if req.modo == 'cancelar' else "eliminaron"
    return {
        "mensaje": f"Se {accion} {len(transacciones)} movimientos con éxito",
        "eliminados": len(transacciones)
    }

@router.put("/api/transacciones/{id_transaccion}", summary="Editar movimiento")
def actualizar_transaccion(id_transaccion: int, t: TransaccionUpdate, conn: sqlite3.Connection = Depends(get_tenant_db)):
    cursor = conn.cursor()
    trans = cursor.execute("SELECT * FROM transacciones WHERE id = ?", (id_transaccion,)).fetchone()
    if not trans:
        raise HTTPException(status_code=404, detail="Transacción no encontrada")

    if trans["apartado_id"] is not None:
        if (t.monto is not None and round(float(t.monto), 2) != round(float(trans["monto"]), 2)) or \
           (t.tipo is not None and t.tipo != trans["tipo"]) or \
           (t.fecha is not None and t.fecha != trans["fecha"]):
            raise HTTPException(
                status_code=400,
                detail="No puedes alterar la fecha, el monto ni el tipo de un movimiento vinculado a un apartado de ahorro. Utiliza la sección Metas / Apartados."
            )
    if es_cuota_msi(cursor, trans["recurrente_id"]):
        raise HTTPException(status_code=400, detail="Esta cuota pertenece a una compra a meses; adminístrala en Fijos y MSI.")
    validar_categoria(cursor, t.categoria_id)

    nueva_fecha = t.fecha if t.fecha is not None else trans["fecha"]
    nuevo_monto = t.monto if t.monto is not None else trans["monto"]
    nuevo_tipo = t.tipo if t.tipo is not None else trans["tipo"]
    nueva_desc = t.descripcion if t.descripcion is not None else trans["descripcion"]
    nueva_cat = t.categoria_id if t.categoria_id is not None else trans["categoria_id"]

    try:
        if trans["apartado_id"] is None:
            validar_edicion_transaccion(cursor, id_transaccion, nueva_fecha, nuevo_monto, nuevo_tipo)
            # Un gasto que se edita hacia una fecha futura (o se agranda) también tiene que respetar el tope de lo comprometido del periodo
            if nuevo_tipo == 'gasto' and (nueva_fecha != trans["fecha"] or a_centavos(nuevo_monto) != a_centavos(float(trans["monto"])) or trans["tipo"] != 'gasto'):
                validar_comprometido_dentro_de_ingresos_fijos(conn, ahora_local().date(), nueva_fecha, nuevo_monto, excluir_movimiento_id=id_transaccion)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))

    # El rubro cambia solo si cambia el tipo; un fijo o una MSI conservan su rubro aunque se borre el enlace
    nuevo_rubro = trans["rubro"] if nuevo_tipo == trans["tipo"] else clase_movimiento(nuevo_tipo, trans["apartado_id"], trans["recurrente_id"], False)
    if t.version_esperada is not None and t.version_esperada != trans["version"]:
        raise HTTPException(
            status_code=409,
            detail="Este movimiento cambió desde que lo abriste, en otra pestaña o dispositivo. Revísalo con sus datos actuales y guarda de nuevo."
        )
    # El filtro por versión cubre la carrera entre la lectura de arriba y este UPDATE
    cursor.execute(
        """
        UPDATE transacciones 
        SET fecha = ?, monto = ?, tipo = ?, categoria_id = ?, descripcion = ?, rubro = ?, version = version + 1
        WHERE id = ? AND version = ?
        """,
        (nueva_fecha, a_centavos(nuevo_monto), nuevo_tipo, nueva_cat, nueva_desc, nuevo_rubro, id_transaccion, trans["version"])
    )
    if cursor.rowcount == 0:
        conn.rollback()
        raise HTTPException(
            status_code=409,
            detail="Este movimiento cambió mientras lo guardabas. Revísalo con sus datos actuales y guarda de nuevo."
        )
    conn.commit()
    return {"mensaje": "Transacción actualizada con éxito"}

class PasarAMeta(BaseModel):
    apartado_id: int
    version_esperada: Optional[int] = None
    confirmar: bool = False   # sin él, un gasto que cumpliría la meta (o la rebasaría) pide confirmación antes de quitar los fijos que le aportan


class SacarDeMeta(BaseModel):
    version_esperada: Optional[int] = None


MSG_MOVIMIENTO_CAMBIO = "Este movimiento cambió desde que lo abriste, en otra pestaña o dispositivo. Revísalo con sus datos actuales e inténtalo de nuevo."


def _rechazar(conn, codigo: int, detalle):
    conn.rollback()
    raise HTTPException(status_code=codigo, detail=detalle)


@router.post("/api/transacciones/{id_transaccion}/pasar-a-meta", summary="Pasar un gasto a una meta de ahorro")
def pasar_movimiento_a_meta(id_transaccion: int, req: PasarAMeta, conn: sqlite3.Connection = Depends(get_tenant_db)):
    """Un gasto que debió ser ahorro (p. ej. un fijo que cargó antes de ligarse a la meta) pasa a ser una aportación a ella: el efectivo no
    cambia (el dinero ya había salido), la meta sube ese importe y el movimiento deja de contar como gasto del periodo."""
    iniciar_escritura(conn)
    cursor = conn.cursor()
    try:
        trans = cursor.execute("SELECT * FROM transacciones WHERE id = ?", (id_transaccion,)).fetchone()
        if not trans:
            _rechazar(conn, 404, "Transacción no encontrada")
        if req.version_esperada is not None and req.version_esperada != trans["version"]:
            _rechazar(conn, 409, MSG_MOVIMIENTO_CAMBIO)
        if trans["tipo"] != 'gasto':
            _rechazar(conn, 400, "Solo un gasto se puede pasar a una meta.")
        if trans["apartado_id"] is not None:
            _rechazar(conn, 400, "Este movimiento ya forma parte de una meta.")
        if trans["rubro"] == 'metas':
            # El depósito de una meta que ya se borró: su dinero volvió a la caja como ingreso. Pasarlo a otra meta lo contaría dos veces.
            _rechazar(conn, 400, "Este movimiento fue un ahorro en una meta que ya no existe y su dinero volvió a tu efectivo; no puede pasar a otra meta.")
        if es_cuota_msi(cursor, trans["recurrente_id"]):
            _rechazar(conn, 400, "Esta cuota pertenece a una compra a meses; no puede pasar a una meta.")
        if trans["fecha"] > ahora_local().strftime('%Y-%m-%d'):
            _rechazar(conn, 400, "Este movimiento tiene fecha futura: ese dinero todavía no ha salido y no puede pasar a una meta hasta su fecha.")
        meta = cursor.execute("SELECT * FROM apartados WHERE id = ?", (req.apartado_id,)).fetchone()
        if not meta:
            _rechazar(conn, 404, "Meta no encontrada")
        monto_c = a_centavos(float(trans["monto"]))
        nuevo_saldo_c = a_centavos(float(meta["monto_actual"] or 0)) + monto_c
        fijos_que_se_quitarian = []
        if meta["meta_monto"] is not None and nuevo_saldo_c >= a_centavos(float(meta["meta_monto"])):
            # La meta quedaría cumplida (o rebasada): al cumplirse se quitan sus gastos fijos y deshacer no los devuelve. Se avisa y se pide confirmar.
            fijos_que_se_quitarian = [f["descripcion"] for f in cursor.execute("SELECT descripcion FROM recurrentes WHERE apartado_id = ?", (req.apartado_id,)).fetchall()]
            if not req.confirmar:
                objetivo_c = a_centavos(float(meta["meta_monto"]))
                partes = [f"Con este gasto la meta «{meta['nombre']}» quedaría en {pesos_en_mensaje(nuevo_saldo_c / 100.0)} de {pesos_en_mensaje(objetivo_c / 100.0)}"
                          + (f" (rebasa el objetivo por {pesos_en_mensaje((nuevo_saldo_c - objetivo_c) / 100.0)})." if nuevo_saldo_c > objetivo_c else " y quedaría cumplida.")]
                if fijos_que_se_quitarian:
                    partes.append("Al cumplirse se quita" + ("n los gastos fijos " if len(fijos_que_se_quitarian) > 1 else " el gasto fijo ")
                                  + ", ".join(f"«{n}»" for n in fijos_que_se_quitarian) + " que le aportaban, y si luego devuelves el movimiento a gasto no se recuperan.")
                _rechazar(conn, 409, {"codigo": "requiere_confirmacion", "mensaje": " ".join(partes)})
        cursor.execute(
            "UPDATE transacciones SET apartado_id = ?, rubro = ?, version = version + 1 WHERE id = ? AND version = ?",
            (req.apartado_id, clase_movimiento('gasto', req.apartado_id, trans["recurrente_id"], False), id_transaccion, trans["version"]))
        if cursor.rowcount == 0:
            _rechazar(conn, 409, MSG_MOVIMIENTO_CAMBIO)
        cursor.execute("UPDATE apartados SET monto_actual = ? WHERE id = ?", (nuevo_saldo_c, req.apartado_id))
        cerrar_meta_si_cumplida(cursor, req.apartado_id, ahora_local().strftime('%Y-%m-%d'))
        conn.commit()
        return {"status": "ok", "meta": meta["nombre"], "nuevo_saldo": nuevo_saldo_c / 100.0, "fijos_quitados": fijos_que_se_quitarian,
                "mensaje": f"El gasto pasó a la meta «{meta['nombre']}»."}
    except HTTPException:
        raise
    except Exception:
        conn.rollback()
        registrar_error_servidor("error_servidor", "Error al pasar un movimiento a una meta", estado=500)
        raise HTTPException(status_code=500, detail="Error inesperado al pasar el movimiento a la meta.")


@router.post("/api/transacciones/{id_transaccion}/sacar-de-meta", summary="Devolver a gasto una aportación a una meta")
def sacar_movimiento_de_meta(id_transaccion: int, req: SacarDeMeta, conn: sqlite3.Connection = Depends(get_tenant_db)):
    """Lo contrario: una aportación a una meta vuelve a ser un gasto normal y la meta baja ese importe. Solo si la meta conserva ese dinero."""
    iniciar_escritura(conn)
    cursor = conn.cursor()
    try:
        trans = cursor.execute("SELECT * FROM transacciones WHERE id = ?", (id_transaccion,)).fetchone()
        if not trans:
            _rechazar(conn, 404, "Transacción no encontrada")
        if req.version_esperada is not None and req.version_esperada != trans["version"]:
            _rechazar(conn, 409, MSG_MOVIMIENTO_CAMBIO)
        if trans["tipo"] != 'gasto' or trans["apartado_id"] is None:
            _rechazar(conn, 400, "Solo una aportación a una meta puede volver a ser un gasto.")
        meta = cursor.execute("SELECT * FROM apartados WHERE id = ?", (trans["apartado_id"],)).fetchone()
        if not meta:
            _rechazar(conn, 404, "Meta no encontrada")
        monto_c = a_centavos(float(trans["monto"]))
        saldo_c = a_centavos(float(meta["monto_actual"] or 0))
        if monto_c > saldo_c or not historial_de_meta_queda_sin_negativos(cursor, trans["apartado_id"], id_transaccion):
            _rechazar(conn, 400, "La meta ya no tiene ese dinero (retiraste parte de él), así que este movimiento no puede volver a ser un gasto.")
        cursor.execute(
            "UPDATE transacciones SET apartado_id = NULL, rubro = ?, version = version + 1 WHERE id = ? AND version = ?",
            (clase_movimiento('gasto', None, trans["recurrente_id"], False), id_transaccion, trans["version"]))
        if cursor.rowcount == 0:
            _rechazar(conn, 409, MSG_MOVIMIENTO_CAMBIO)
        cursor.execute("UPDATE apartados SET monto_actual = ? WHERE id = ?", (saldo_c - monto_c, trans["apartado_id"]))
        conn.commit()
        return {"status": "ok", "meta": meta["nombre"], "nuevo_saldo": (saldo_c - monto_c) / 100.0,
                "mensaje": f"El movimiento volvió a ser un gasto y la meta «{meta['nombre']}» bajó ese importe."}
    except HTTPException:
        raise
    except Exception:
        conn.rollback()
        registrar_error_servidor("error_servidor", "Error al sacar un movimiento de una meta", estado=500)
        raise HTTPException(status_code=500, detail="Error inesperado al sacar el movimiento de la meta.")


@router.get("/api/resumen", summary="Resumen patrimonial consolidado del tenant")
def obtener_resumen(moneda_base: str = Query("MXN", pattern=r"^(?i)(MXN|USD|EUR)$"), conn: sqlite3.Connection = Depends(get_tenant_db)):
    hoy = ahora_local().date()
    materializar_recurrentes(conn, hoy)
    tasas = obtener_tasas_cambio()
    return calcular_resumen(conn, moneda_base, tasas.get("MXN", TASA_MXN_RESPALDO), hoy, tasas.get("EUR", TASA_EUR_RESPALDO))

@router.get("/api/historial-periodos", summary="Historial agrupado por periodo de cobro (mes, quincena o semana)")
def historial_periodos(conn: sqlite3.Connection = Depends(get_tenant_db)):
    return historial_por_periodos(conn, ahora_local().date())

@router.get("/api/transacciones", summary="Listar todas las transacciones del tenant")
def listar_transacciones(conn: sqlite3.Connection = Depends(get_tenant_db)):
    cursor = conn.cursor()
    cursor.execute(
        """
        SELECT t.id, t.version, t.fecha, t.monto, t.tipo, t.descripcion, t.categoria_id, t.rubro,
               c.nombre AS categoria, t.recurrente_id, t.apartado_id,
               r.presupuesto_tarjeta_id, pt.nombre AS tarjeta_nombre, pt.monto / 100.0 AS tarjeta_monto_total
        FROM transacciones t
        LEFT JOIN categorias c ON c.id = t.categoria_id
        LEFT JOIN recurrentes r ON r.id = t.recurrente_id
        LEFT JOIN presupuesto_tarjetas pt ON pt.id = r.presupuesto_tarjeta_id
        ORDER BY t.fecha DESC, t.id DESC
        """
    )
    filas = cursor.fetchall()
    return [dict(fila) for fila in filas]


@router.get("/api/transacciones/canceladas", summary="Listar movimientos cancelados (no cuentan en ningún saldo)")
def listar_transacciones_canceladas(conn: sqlite3.Connection = Depends(get_tenant_db)):
    cursor = conn.cursor()
    cursor.execute(
        """
        SELECT t.id, t.id_original, t.fecha, t.monto, t.tipo, t.descripcion, t.categoria_id,
               c.nombre AS categoria, t.recurrente_id, t.apartado_id, t.cancelado_en
        FROM transacciones_canceladas t
        LEFT JOIN categorias c ON c.id = t.categoria_id
        ORDER BY t.fecha DESC, t.id DESC
        """
    )
    return [{**dict(fila), "estado": "cancelado"} for fila in cursor.fetchall()]


@router.delete("/api/transacciones/canceladas/{id_cancelada}", summary="Borrar del todo un movimiento cancelado")
def borrar_transaccion_cancelada(id_cancelada: int, conn: sqlite3.Connection = Depends(get_tenant_db)):
    """Un cancelado ya no contaba en el dinero: borrarlo solo quita la constancia, sin tocar saldos ni metas."""
    cursor = conn.cursor()
    if not cursor.execute("SELECT 1 FROM transacciones_canceladas WHERE id = ?", (id_cancelada,)).fetchone():
        raise HTTPException(status_code=404, detail="Movimiento cancelado no encontrado")
    cursor.execute("DELETE FROM transacciones_canceladas WHERE id = ?", (id_cancelada,))
    conn.commit()
    return {"mensaje": "Movimiento cancelado borrado."}


# =============================================================================
# CATEGORÍAS Y GASTO POR CATEGORÍA
# =============================================================================

@router.get("/api/categorias", summary="Listar categorías")
def listar_categorias(conn: sqlite3.Connection = Depends(get_tenant_db)):
    cursor = conn.cursor()
    filas = cursor.execute("SELECT id, nombre, tipo FROM categorias ORDER BY tipo, nombre").fetchall()
    return [dict(f) for f in filas]


@router.post("/api/categorias", status_code=201, summary="Crear categoría")
def crear_categoria(c: CategoriaCreate, conn: sqlite3.Connection = Depends(get_tenant_db)):
    cursor = conn.cursor()
    nombre = c.nombre.strip()
    if not nombre:
        raise HTTPException(status_code=400, detail="El nombre de la categoría no puede estar vacío.")
    if cursor.execute("SELECT 1 FROM categorias WHERE LOWER(nombre) = LOWER(?) AND tipo = ?", (nombre, c.tipo)).fetchone():
        raise HTTPException(status_code=400, detail="Ya existe una categoría con ese nombre para este tipo.")
    cursor.execute("INSERT INTO categorias (nombre, tipo) VALUES (?, ?)", (nombre, c.tipo))
    conn.commit()
    return {"id": cursor.lastrowid, "nombre": nombre, "tipo": c.tipo}


@router.get("/api/gastos-por-categoria", summary="Gastos del periodo de cobro agrupados por categoría")
def gastos_por_categoria(moneda_base: str = Query("MXN", pattern=r"^(?i)(MXN|USD|EUR)$"), conn: sqlite3.Connection = Depends(get_tenant_db)):
    hoy = ahora_local().date()
    materializar_recurrentes(conn, hoy)
    ventana = ventana_periodo_actual(conn, hoy)
    tasas = obtener_tasas_cambio()
    return gastos_por_categoria_periodo(
        conn, ventana["inicio"], ventana["fin"], moneda_base.upper(),
        tasas.get("MXN", TASA_MXN_RESPALDO), tasas.get("EUR", TASA_EUR_RESPALDO),
    )
