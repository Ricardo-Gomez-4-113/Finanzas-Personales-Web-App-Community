import json
import sqlite3
from datetime import date
from typing import List, Literal, Optional
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from finanzas_core import (
    validar_capacidad_al_cambiar_ingreso,
    mensualizar,
    convertir_frecuencias,
    convertir_de_mensual,
    generar_subperiodos_default,
    calcular_distribucion_subperiodos,
    calcular_distribucion_tarjeta_asimetrica,
    sugerir_icono_color,
    detectar_fijos_recurrentes_core as detectar_fijos_recurrentes,
    sincronizar_fijos_presupuesto_core,
    calcular_fecha_inicio_exportacion,
    exportar_presupuesto_a_fijos_core,
    validar_fijos_con_ingreso_tras_exportar,
    sincronizar_meta_de_tarjeta,
    meta_cumplida,
    materializar_recurrentes,
    NOMINA_PRESUPUESTO,
    ahora_local,
    unidades_activas,
    validar_dias_unidades,
    primera_fecha_quincenal,
)
from dinero import a_centavos
from security import get_tenant_db

router = APIRouter()


# -----------------------------------------------------------------------------
# Modelos Pydantic
# -----------------------------------------------------------------------------

class SubperiodoItem(BaseModel):
    id: str = Field(..., max_length=50)
    nombre: str = Field(..., min_length=1, max_length=60)
    porcentaje: float = Field(..., ge=0, le=100)


class DistribucionSubperiodo(BaseModel):
    id: Optional[str] = Field(None, max_length=50)
    nombre: Optional[str] = Field(None, max_length=60)
    monto: float = Field(0.0, ge=0, le=1e12)
    porcentaje: Optional[float] = Field(None, ge=0, le=100)
    dia: Optional[int] = Field(None, ge=1, le=31)


class ConfigPresupuestoUpdate(BaseModel):
    ingreso_base: float = Field(..., ge=0, le=1e12, description="Monto del ingreso fijo por periodo")
    frecuencia: Literal['semanal', 'quincenal', 'mensual'] = Field(..., description="Frecuencia del ingreso")
    dia_pago: Optional[int] = Field(None, ge=1, le=31, description="Día del mes de cobro del ingreso fijo")
    subdivision_tipo: Optional[Literal['ninguna', 'quincenas', 'semanas', 'personalizada']] = 'ninguna'
    subdivision_config: Optional[List[SubperiodoItem]] = Field(None, max_length=31)



class TarjetaPresupuestoCreate(BaseModel):
    nombre: str = Field(..., min_length=1, max_length=100)
    icono: str = Field("wallet", max_length=50)
    color: str = Field("gold", max_length=30, pattern=r"^[a-z][a-z-]{0,29}$")
    porcentaje: Optional[float] = Field(None, ge=0, le=100)
    monto: Optional[float] = Field(None, ge=0, le=1e12)
    notas: Optional[str] = Field("", max_length=255)
    dia_pago: Optional[int] = Field(None, ge=1, le=31, description="Día del mes programado para el cargo general (1 a 31)")
    distribucion_subperiodos: Optional[List[DistribucionSubperiodo]] = None
    unidad_orden: int = Field(..., ge=1, le=4, description="Pago al que pertenece la tarjeta (1 a 4)")
    tipo: Literal['normal', 'msi'] = 'normal'
    msi_cuotas: Optional[int] = Field(None, ge=2, le=60, description="Plazo de la compra a meses (solo tipo msi)")
    apartado_id: Optional[int] = Field(None, description="Meta a la que aporta al exportar a Fijos")


class UnidadPagoUpdate(BaseModel):
    dia_pago: Optional[int] = Field(None, ge=1, le=31, description="Día del mes en que se cobra este pago")


class TarjetaPresupuestoUpdate(BaseModel):
    nombre: Optional[str] = Field(None, min_length=1, max_length=100)
    icono: Optional[str] = Field(None, max_length=50)
    color: Optional[str] = Field(None, max_length=30, pattern=r"^[a-z][a-z-]{0,29}$")
    porcentaje: Optional[float] = Field(None, ge=0, le=100)
    monto: Optional[float] = Field(None, ge=0, le=1e12)
    notas: Optional[str] = Field(None, max_length=255)
    orden: Optional[int] = None
    dia_pago: Optional[int] = Field(None, ge=1, le=31, description="Día del mes programado para el cargo general (1 a 31)")
    distribucion_subperiodos: Optional[List[DistribucionSubperiodo]] = None
    tipo: Optional[Literal['normal', 'msi']] = None
    msi_cuotas: Optional[int] = Field(None, ge=2, le=60)
    apartado_id: Optional[int] = Field(None, description="Meta a la que aporta al exportar a Fijos; null la desvincula")


class ExportarFijosRequest(BaseModel):
    tarjetas_ids: Optional[List[int]] = Field(None, max_length=1000)
    incluir_ingreso: bool = True
    inicio_cargos: Optional[Literal['natural', 'siguiente_quincena', 'proximo_mes', 'personalizada']] = 'natural'
    fecha_base: Optional[str] = Field(None, pattern=r"^\d{4}-\d{2}-\d{2}$")


# -----------------------------------------------------------------------------
# Funciones Auxiliares
# -----------------------------------------------------------------------------



def obtener_config_presupuesto(cursor: sqlite3.Cursor) -> dict:
    """Obtiene o inicializa la fila de configuración única id=1."""
    row = cursor.execute("SELECT * FROM presupuesto_config WHERE id = 1").fetchone()
    if not row:
        cursor.execute("""
            INSERT OR IGNORE INTO presupuesto_config (id, ingreso_base, frecuencia, dia_pago, subdivision_tipo, subdivision_config)
            VALUES (1, 0, 'mensual', NULL, 'ninguna', '[]')
        """)
        return {
            "ingreso_base": 0.0,
            "frecuencia": "mensual",
            "dia_pago": None,
            "subdivision_tipo": "ninguna",
            "subdivision_config": [],
            "actualizado_en": None
        }

    d = dict(row)
    sub_tipo = d.get("subdivision_tipo") or "ninguna"
    raw_config = d.get("subdivision_config") or "[]"
    try:
        parsed_config = json.loads(raw_config) if isinstance(raw_config, str) else (raw_config or [])
    except Exception:
        parsed_config = []

    frecuencia = d.get("frecuencia") or "mensual"
    ingreso_base = float(d.get("ingreso_base", 0.0))
    dia_pago = d.get("dia_pago")

    if sub_tipo in ('quincenas', 'semanas') and not parsed_config:
        parsed_config = generar_subperiodos_default(frecuencia, sub_tipo)

    subperiodos_con_monto = calcular_distribucion_subperiodos(ingreso_base, parsed_config) if sub_tipo != 'ninguna' else []

    return {
        "ingreso_base": ingreso_base,
        "frecuencia": frecuencia,
        "dia_pago": dia_pago,
        "subdivision_tipo": sub_tipo,
        "subdivision_config": subperiodos_con_monto,
        "actualizado_en": d.get("actualizado_en")
    }





def serializar_tarjeta(t: sqlite3.Row, ingreso_base: float, frecuencia: str, subperiodos_config: list = None) -> dict:
    d = dict(t)
    monto = float(d["monto"])
    pct = float(d["porcentaje"])
    eq = convertir_frecuencias(monto, frecuencia)
    d["monto"] = round(monto, 2)
    d["porcentaje"] = round(pct, 2)
    d["equivalentes"] = eq
    custom_dist = d.get("distribucion_subperiodos")
    if isinstance(custom_dist, str):
        try:
            d["distribucion_subperiodos"] = json.loads(custom_dist)
        except Exception:
            d["distribucion_subperiodos"] = None
    if subperiodos_config:
        d["subdivision"] = calcular_distribucion_tarjeta_asimetrica(monto, subperiodos_config, d.get("distribucion_subperiodos"))
    else:
        d["subdivision"] = []
    return d


def _estado_unidades(cursor: sqlite3.Cursor, cfg: dict) -> list:
    """Los cuatro pagos del presupuesto. Solo los activos según la frecuencia tienen ingreso y libre;
    los inactivos no se muestran, pero sus tarjetas se conservan (y se impide cambiar a una frecuencia que las dejaría fuera)."""
    activas = unidades_activas(cfg["frecuencia"])
    ingreso = float(cfg["ingreso_base"])
    filas_unidades = cursor.execute("SELECT orden, dia_pago FROM presupuesto_unidades ORDER BY orden").fetchall()
    filas_tarjetas = cursor.execute(
        "SELECT * FROM presupuesto_tarjetas WHERE unidad_orden IS NOT NULL ORDER BY orden ASC, id ASC"
    ).fetchall()
    unidades = []
    for u in filas_unidades:
        orden = u["orden"]
        activa = orden <= activas
        tarjetas = [serializar_tarjeta(t, ingreso, cfg["frecuencia"]) for t in filas_tarjetas if t["unidad_orden"] == orden]
        total = round(sum(t["monto"] for t in tarjetas), 2)
        unidades.append({
            "orden": orden,
            "activa": activa,
            "dia_pago": u["dia_pago"],
            "ingreso": round(ingreso, 2) if activa else 0.0,
            "total_asignado": total,
            "libre": max(0.0, round(ingreso - total, 2)) if activa else 0.0,
            "excedido": activa and total > ingreso + 0.005,
            "tarjetas": tarjetas,
        })
    return unidades


def _validar_capacidad_unidad(cursor: sqlite3.Cursor, cfg: dict, orden: int, monto_nuevo: float, excluir_id: Optional[int] = None):
    """Las tarjetas de un pago no pueden sumar más que el ingreso de ese pago."""
    ingreso = float(cfg["ingreso_base"])
    total = cursor.execute(
        "SELECT COALESCE(SUM(monto), 0) / 100.0 FROM presupuesto_tarjetas WHERE unidad_orden = ? AND id IS NOT ?",
        (orden, excluir_id),
    ).fetchone()[0]
    if float(total) + monto_nuevo > ingreso + 0.005:
        restante = max(0.0, round(ingreso - float(total), 2))
        raise HTTPException(
            status_code=422,
            detail=f"El pago {orden} solo tiene {restante:,.2f} disponibles de su ingreso; esta tarjeta suma {monto_nuevo:,.2f}.",
        )


# -----------------------------------------------------------------------------
# Endpoints de la API
# -----------------------------------------------------------------------------

@router.get("/api/presupuesto", summary="Obtener estado completo del presupuesto")
def get_presupuesto(conn: sqlite3.Connection = Depends(get_tenant_db)):
    cursor = conn.cursor()
    cfg = obtener_config_presupuesto(cursor)
    frecuencia = cfg["frecuencia"]
    ingreso_base = float(cfg["ingreso_base"])
    cfg["equivalentes"] = convertir_frecuencias(ingreso_base, frecuencia)

    fijos = detectar_fijos_recurrentes(cursor, frecuencia)

    subperiodos = cfg["subdivision_config"] if cfg["subdivision_tipo"] != 'ninguna' else []
    unidades = _estado_unidades(cursor, cfg)
    # Los totales suman todos los pagos activos: cada uno tiene su propio ingreso
    activas = [u for u in unidades if u["activa"]]
    tarjetas = [t for u in activas for t in u["tarjetas"]]
    ingreso_total = round(ingreso_base * len(activas), 2)
    total_monto = round(sum(t["monto"] for t in tarjetas), 2)
    total_pct = round(sum(t["porcentaje"] for t in tarjetas), 2)
    disponible_monto = max(0.0, round(ingreso_total - total_monto, 2))
    disponible_pct = max(0.0, round(100.0 - total_pct, 2)) if ingreso_total > 0 else 0.0

    return {
        "config": cfg,
        "fijos_detectados": fijos,
        "tarjetas": tarjetas,
        "unidades": unidades,
        "resumen": {
            "ingreso_total": ingreso_total,
            "total_asignado_monto": total_monto,
            "total_asignado_pct": total_pct,
            "disponible_monto": disponible_monto,
            "disponible_pct": disponible_pct,
            "excedido": any(u["excedido"] for u in activas),
        }
    }


@router.put("/api/presupuesto/config", summary="Actualizar ingreso fijo base, frecuencia y sub-división")
def update_config_presupuesto(req: ConfigPresupuestoUpdate, conn: sqlite3.Connection = Depends(get_tenant_db)):
    cursor = conn.cursor()
    ingreso_nuevo = round(float(req.ingreso_base), 2)
    frecuencia_nueva = req.frecuencia
    sub_tipo = req.subdivision_tipo or 'ninguna'

    if frecuencia_nueva == 'semanal':
        sub_tipo = 'ninguna'
    elif frecuencia_nueva == 'quincenal' and sub_tipo == 'quincenas':
        sub_tipo = 'semanas'

    # Una frecuencia más corta no puede dejar tarjetas huérfanas en pagos que ya no existen
    tarjetas_fuera = cursor.execute(
        "SELECT COUNT(*) FROM presupuesto_tarjetas WHERE unidad_orden > ?", (unidades_activas(frecuencia_nueva),)
    ).fetchone()[0]
    if tarjetas_fuera:
        raise HTTPException(
            status_code=422,
            detail=f"Hay tarjetas en pagos que la frecuencia {frecuencia_nueva} no usa. Muévelas o bórralas antes de cambiarla.",
        )

    if sub_tipo == 'ninguna':
        config_list = []
    elif req.subdivision_config:
        suma_pct = sum(float(item.porcentaje) for item in req.subdivision_config)
        if abs(suma_pct - 100.0) > 0.2:
            raise HTTPException(status_code=400, detail=f"La suma de porcentajes de los sub-periodos debe ser exactamente 100% (suma actual: {round(suma_pct, 1)}%)")
        config_list = [item.dict() for item in req.subdivision_config]
    else:
        config_list = generar_subperiodos_default(frecuencia_nueva, sub_tipo)

    dia_pago = req.dia_pago
    if "dia_pago" not in req.model_fields_set:
        # El día de cobro lo fija el pago 1 en la pantalla: guardar el ingreso no lo borra
        dia_pago = cursor.execute("SELECT dia_pago FROM presupuesto_config WHERE id = 1").fetchone()["dia_pago"]
    elif req.dia_pago is not None:
        try:
            dia_pago = int(req.dia_pago)
            if dia_pago < 1 or dia_pago > 31:
                dia_pago = None
        except (ValueError, TypeError):
            dia_pago = None

    # El ingreso del presupuesto es también la nómina fija. Una sola fila: la misma se valida y se sincroniza (con una nómina
    # pausada de id menor se validaba una y se actualizaba otra). Un ingreso hecho a mano no se toca aunque diga «nómina».
    rec_nomina = cursor.execute("""
        SELECT id, dia, frecuencia, proxima_fecha, monto, activo FROM recurrentes
        WHERE tipo = 'ingreso' AND (presupuesto_tarjeta_id IS NOT NULL OR descripcion = ?)
        ORDER BY activo DESC, id
        LIMIT 1
    """, (NOMINA_PRESUPUESTO,)).fetchone()
    # Solo se valida si el cambio le quita capacidad a los gastos fijos: guardar otros datos de la pantalla (días, subdivisión)
    # o subir el ingreso nunca se bloquea, aunque los fijos ya estuvieran por encima de lo que rinde la nómina.
    if rec_nomina and rec_nomina["activo"]:
        baja = mensualizar(float(ingreso_nuevo), frecuencia_nueva) < mensualizar(float(rec_nomina["monto"]), rec_nomina["frecuencia"]) - 0.005
        if baja:
            try:
                validar_capacidad_al_cambiar_ingreso(cursor, rec_nomina["id"], ingreso_nuevo, frecuencia_nueva)
            except ValueError as e:
                raise HTTPException(status_code=422, detail=f"{e} Baja o elimina primero esos gastos fijos.")

    cursor.execute("""
        UPDATE presupuesto_config
        SET ingreso_base = ?, frecuencia = ?, dia_pago = ?, subdivision_tipo = ?, subdivision_config = ?, actualizado_en = CURRENT_TIMESTAMP
        WHERE id = 1
    """, (a_centavos(ingreso_nuevo), frecuencia_nueva, dia_pago, sub_tipo, json.dumps(config_list)))

    # Preservar el monto exacto de cada tarjeta y actualizar su porcentaje respecto al nuevo ingreso_base
    filas = cursor.execute("SELECT id, porcentaje, monto FROM presupuesto_tarjetas").fetchall()
    for fila in filas:
        t_id = fila["id"]
        monto_actual = float(fila["monto"] or 0.0)
        pct = float(fila["porcentaje"] or 0.0)
        if monto_actual > 0:
            pct_recalc = round((monto_actual / ingreso_nuevo) * 100.0, 2) if ingreso_nuevo > 0 else 0.0
            cursor.execute("UPDATE presupuesto_tarjetas SET porcentaje = ? WHERE id = ?", (pct_recalc, t_id))
        else:
            monto_recalc = round(ingreso_nuevo * (pct / 100.0), 2) if ingreso_nuevo > 0 else 0.0
            cursor.execute("UPDATE presupuesto_tarjetas SET monto = ? WHERE id = ?", (a_centavos(monto_recalc), t_id))

    # Sincronizar la nómina del presupuesto (la misma fila ya elegida arriba), si existe
    if rec_nomina:
        # Al cambiar de frecuencia la fecha del próximo cobro se re-ancla, igual que al editar un fijo: una nómina
        # mensual del 10 pasada a quincenal cobraba el 10, el 15 y el 31 (dos pagos en la primera quincena).
        proxima = date.fromisoformat(rec_nomina["proxima_fecha"])
        if frecuencia_nueva == 'quincenal':
            proxima = primera_fecha_quincenal(proxima)
        dia_fijo = dia_pago if dia_pago is not None else rec_nomina["dia"]
        if frecuencia_nueva == 'mensual' and rec_nomina["frecuencia"] != 'mensual' and dia_pago is None:
            dia_fijo = proxima.day   # el día del alta de un fijo quincenal o semanal no es un ancla mensual
        cursor.execute("""
            UPDATE recurrentes
            SET monto = ?, frecuencia = ?, dia = COALESCE(?, dia), proxima_fecha = ?
            WHERE id = ?
        """, (a_centavos(ingreso_nuevo), frecuencia_nueva, dia_fijo, proxima.isoformat(), rec_nomina["id"]))

    conn.commit()
    return get_presupuesto(conn)



@router.put("/api/presupuesto/unidades/{orden}", summary="Fijar el día de cobro de un pago del presupuesto")
def actualizar_unidad_pago(orden: int, req: UnidadPagoUpdate, conn: sqlite3.Connection = Depends(get_tenant_db)):
    if orden < 1 or orden > 4:
        raise HTTPException(status_code=404, detail="Pago de presupuesto no encontrado.")
    cursor = conn.cursor()
    cfg = obtener_config_presupuesto(cursor)
    if orden > unidades_activas(cfg["frecuencia"]):
        raise HTTPException(status_code=422, detail=f"La frecuencia {cfg['frecuencia']} no tiene el pago {orden}.")
    cursor.execute("UPDATE presupuesto_unidades SET dia_pago = ? WHERE orden = ?", (req.dia_pago, orden))
    if orden == 1:
        # El día del pago 1 es también el día de cobro del ingreso fijo (lo leen la exportación y la nómina)
        cursor.execute("UPDATE presupuesto_config SET dia_pago = ? WHERE id = 1", (req.dia_pago,))
    # Los días de los pagos activos con fecha deben ir en orden creciente
    cursor.execute("SELECT orden, dia_pago FROM presupuesto_unidades WHERE orden <= ? ORDER BY orden", (unidades_activas(cfg["frecuencia"]),))
    dias = [u["dia_pago"] for u in cursor.fetchall() if u["dia_pago"] is not None]
    if any(a >= b for a, b in zip(dias, dias[1:])):
        conn.rollback()
        raise HTTPException(status_code=422, detail="Las fechas de pago deben ir en orden creciente: cada pago después del anterior.")
    conn.commit()
    return get_presupuesto(conn)


def _simular_o_exportar(req: ExportarFijosRequest, conn: sqlite3.Connection, hoy_local: date) -> tuple:
    """Ejecuta el reemplazo del presupuesto sobre los fijos. No confirma: quien llama decide entre
    commit (exportar) y rollback (vista previa). Devuelve el resultado y la fecha de inicio de cargos."""
    fecha_base_custom = None
    if req.fecha_base:
        try:
            fecha_base_custom = date.fromisoformat(req.fecha_base)
        except ValueError:
            raise HTTPException(status_code=400, detail="La fecha base especificada no es válida.")

    fecha_inicio_efectiva = calcular_fecha_inicio_exportacion(
        inicio_cargos=req.inicio_cargos or 'natural',
        fecha_base_custom=fecha_base_custom,
        hoy=hoy_local
    )

    try:
        res = exportar_presupuesto_a_fijos_core(
            cursor=conn.cursor(),
            tarjetas_ids=req.tarjetas_ids,
            incluir_ingreso=req.incluir_ingreso,
            fecha_base=fecha_inicio_efectiva
        )
        validar_fijos_con_ingreso_tras_exportar(conn.cursor())
    except ValueError as e:
        conn.rollback()
        raise HTTPException(status_code=422, detail=str(e))
    res["fecha_inicio_cargos"] = fecha_inicio_efectiva.isoformat()
    res["inicio_cargos_modo"] = req.inicio_cargos or 'natural'
    return res


@router.post("/api/presupuesto/exportar-a-fijos/vista-previa", summary="Mostrar qué crearía, actualizaría y eliminaría la exportación, sin aplicarla")
def vista_previa_exportar_presupuesto(
    req: Optional[ExportarFijosRequest] = None,
    conn: sqlite3.Connection = Depends(get_tenant_db)
):
    """Corre la exportación completa y la revierte: lo que se muestra es lo que haría la real, con las mismas validaciones."""
    try:
        res = _simular_o_exportar(req or ExportarFijosRequest(), conn, ahora_local().date())
    finally:
        conn.rollback()
    res["vista_previa"] = True
    return res


@router.post("/api/presupuesto/exportar-a-fijos", summary="Exportar tarjetas de presupuesto a Movimientos y Fijos con la misma periodicidad")
def exportar_presupuesto_a_fijos(
    req: Optional[ExportarFijosRequest] = None,
    conn: sqlite3.Connection = Depends(get_tenant_db)
):
    if isinstance(req, sqlite3.Connection):
        conn = req
        req = None
    hoy_local = ahora_local().date()
    res = _simular_o_exportar(req or ExportarFijosRequest(), conn, hoy_local)
    res["transacciones_materializadas"] = materializar_recurrentes(conn, hoy_local)
    conn.commit()
    return res


def _validar_apartado(cursor: sqlite3.Cursor, apartado_id: Optional[int], actual: Optional[int] = None) -> Optional[int]:
    """La meta debe existir y, si es una meta NUEVA para la tarjeta, no estar cumplida: el fijo de una tarjeta ligada a una meta cumplida se borraría
    en su siguiente cargo (misma regla que en Fijos). Conservar la meta que la tarjeta ya tenía no se rechaza: así se puede seguir editando."""
    if apartado_id is not None and not cursor.execute("SELECT 1 FROM apartados WHERE id = ?", (apartado_id,)).fetchone():
        raise HTTPException(status_code=422, detail="La meta seleccionada no existe.")
    if apartado_id is not None and apartado_id != actual and meta_cumplida(cursor, apartado_id):
        raise HTTPException(status_code=422, detail="Esa meta ya está cumplida: una tarjeta no puede seguir aportándole.")
    return apartado_id


def _validar_tipo_msi(tipo: str, msi_cuotas: Optional[int]) -> Optional[int]:
    """Una compra a meses necesita su plazo; una tarjeta normal no lo guarda."""
    if tipo == 'msi':
        if msi_cuotas is None:
            raise HTTPException(status_code=422, detail="Indica el número de meses de la compra a meses sin intereses.")
        return msi_cuotas
    return None


def _resolver_montos(monto, porcentaje, ingreso):
    """Monto y porcentaje coherentes. Un monto vacío o en cero con porcentaje manda el porcentaje
    (la interfaz envía los dos campos). Sin ingreso base no se puede convertir un porcentaje."""
    if porcentaje and not monto:
        if ingreso <= 0:
            raise HTTPException(status_code=422, detail="Define primero tu ingreso fijo base para asignar tarjetas por porcentaje.")
        monto = round(ingreso * (porcentaje / 100.0), 2)
    if monto is None:
        return 0.0, 0.0
    return round(monto, 2), (round((monto / ingreso) * 100.0, 2) if ingreso > 0 else 0.0)


@router.post("/api/presupuesto/tarjetas", status_code=201, summary="Crear tarjeta de presupuesto")
def crear_tarjeta(req: TarjetaPresupuestoCreate, conn: sqlite3.Connection = Depends(get_tenant_db)):
    cursor = conn.cursor()
    cfg = obtener_config_presupuesto(cursor)
    ingreso = float(cfg["ingreso_base"])

    monto, porcentaje = _resolver_montos(req.monto, req.porcentaje, ingreso)
    msi_cuotas = _validar_tipo_msi(req.tipo, req.msi_cuotas)
    apartado_id = _validar_apartado(cursor, req.apartado_id)
    if req.tipo == 'msi' and apartado_id is not None:
        raise HTTPException(status_code=422, detail="Una compra a meses no puede ligarse a una meta: solo los gastos fijos aportan a una meta.")

    if req.unidad_orden is not None:
        if req.unidad_orden > unidades_activas(cfg["frecuencia"]):
            raise HTTPException(status_code=422, detail=f"La frecuencia {cfg['frecuencia']} no tiene el pago {req.unidad_orden}.")
        _validar_capacidad_unidad(cursor, cfg, req.unidad_orden, round(monto, 2))
        # El día lo marca el pago; una tarjeta de pago no se subdivide
        req.dia_pago = None
        req.distribucion_subperiodos = None

    # Normalizar distribucion_subperiodos y sincronizar dia_pago si es de un solo sub-período activo
    dist_list = None
    if req.distribucion_subperiodos:
        dist_list = [x.model_dump(exclude_unset=True) for x in req.distribucion_subperiodos]
        positivos = [sp for sp in dist_list if float(sp.get("monto", 0.0) or 0.0) > 0]
        for sp in dist_list:
            if float(sp.get("monto", 0.0) or 0.0) <= 0:
                sp["dia"] = None
        if len(positivos) == 1 and req.dia_pago is not None:
            positivos[0]["dia"] = req.dia_pago
        elif len(positivos) == 1 and positivos[0].get("dia") is not None and req.dia_pago is None:
            req.dia_pago = int(positivos[0]["dia"])

    # Determinar orden consecutivo
    dist_json = json.dumps(dist_list) if dist_list else None
    max_orden = cursor.execute(
        "SELECT COALESCE(MAX(orden), 0) FROM presupuesto_tarjetas WHERE unidad_orden IS ?", (req.unidad_orden,)
    ).fetchone()[0]
    cursor.execute("""
        INSERT INTO presupuesto_tarjetas (nombre, icono, color, porcentaje, monto, notas, orden, dia_pago, distribucion_subperiodos, unidad_orden, tipo, msi_cuotas, apartado_id)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (req.nombre.strip(), req.icono, req.color, round(porcentaje, 2), a_centavos(monto), req.notas or "", max_orden + 1, req.dia_pago, dist_json, req.unidad_orden, req.tipo, msi_cuotas, apartado_id))

    tarjeta_id = cursor.lastrowid
    conn.commit()

    subperiodos = cfg["subdivision_config"] if cfg.get("subdivision_tipo") != 'ninguna' else []
    fila = cursor.execute("SELECT * FROM presupuesto_tarjetas WHERE id = ?", (tarjeta_id,)).fetchone()
    return serializar_tarjeta(fila, ingreso, cfg["frecuencia"], subperiodos)


@router.patch("/api/presupuesto/tarjetas/{tarjeta_id}", summary="Actualizar tarjeta de presupuesto")
def actualizar_tarjeta(tarjeta_id: int, req: TarjetaPresupuestoUpdate, conn: sqlite3.Connection = Depends(get_tenant_db)):
    cursor = conn.cursor()
    fila = cursor.execute("SELECT * FROM presupuesto_tarjetas WHERE id = ?", (tarjeta_id,)).fetchone()
    if not fila:
        raise HTTPException(status_code=404, detail="Tarjeta de presupuesto no encontrada.")

    cfg = obtener_config_presupuesto(cursor)
    ingreso = float(cfg["ingreso_base"])

    # Una tarjeta de pago toma su día del pago: ignora día y subdivisiones que llegue a enviar
    es_pago = fila["unidad_orden"] is not None
    campos, valores = [], []
    if req.nombre is not None:
        campos.append("nombre = ?"); valores.append(req.nombre.strip())
    if req.icono is not None:
        campos.append("icono = ?"); valores.append(req.icono)
    if req.color is not None:
        campos.append("color = ?"); valores.append(req.color)
    if req.notas is not None:
        campos.append("notas = ?"); valores.append(req.notas)
    if req.orden is not None:
        campos.append("orden = ?"); valores.append(req.orden)
    if "apartado_id" in req.model_fields_set:
        campos.append("apartado_id = ?"); valores.append(_validar_apartado(cursor, req.apartado_id, fila["apartado_id"]))
    if req.tipo is not None or req.msi_cuotas is not None:
        tipo_nuevo = req.tipo if req.tipo is not None else fila["tipo"]
        cuotas_nuevas = req.msi_cuotas if req.msi_cuotas is not None else fila["msi_cuotas"]
        campos.extend(["tipo = ?", "msi_cuotas = ?"])
        valores.extend([tipo_nuevo, _validar_tipo_msi(tipo_nuevo, cuotas_nuevas)])
    tipo_final = req.tipo if req.tipo is not None else fila["tipo"]
    apartado_final = req.apartado_id if "apartado_id" in req.model_fields_set else fila["apartado_id"]
    if tipo_final == 'msi' and apartado_final is not None:
        raise HTTPException(status_code=422, detail="Una compra a meses no puede ligarse a una meta: solo los gastos fijos aportan a una meta.")
    dia_efectivo = req.dia_pago if "dia_pago" in req.model_fields_set else fila["dia_pago"]

    if "distribucion_subperiodos" in req.model_fields_set and not es_pago:
        dist_list = [x.model_dump(exclude_unset=True) for x in req.distribucion_subperiodos] if req.distribucion_subperiodos else None
        if dist_list:
            positivos = [sp for sp in dist_list if float(sp.get("monto", 0.0) or 0.0) > 0]
            for sp in dist_list:
                if float(sp.get("monto", 0.0) or 0.0) <= 0:
                    sp["dia"] = None
            if len(positivos) == 1 and "dia_pago" in req.model_fields_set and req.dia_pago is not None:
                positivos[0]["dia"] = req.dia_pago
            elif len(positivos) == 1 and positivos[0].get("dia") is not None:
                dia_efectivo = int(positivos[0]["dia"])
        dist_json = json.dumps(dist_list) if dist_list else None
        campos.append("distribucion_subperiodos = ?"); valores.append(dist_json)
    elif "dia_pago" in req.model_fields_set and fila["distribucion_subperiodos"] and not es_pago:
        try:
            dist_list = json.loads(fila["distribucion_subperiodos"])
            if isinstance(dist_list, list):
                positivos = [sp for sp in dist_list if float(sp.get("monto", 0.0) or 0.0) > 0]
                for sp in dist_list:
                    if float(sp.get("monto", 0.0) or 0.0) <= 0:
                        sp["dia"] = None
                if len(positivos) == 1 and req.dia_pago is not None:
                    positivos[0]["dia"] = req.dia_pago
                    campos.append("distribucion_subperiodos = ?"); valores.append(json.dumps(dist_list))
        except Exception:
            pass

    if not es_pago and ("dia_pago" in req.model_fields_set or dia_efectivo != fila["dia_pago"]):
        campos.append("dia_pago = ?"); valores.append(dia_efectivo)

    # Si se actualiza monto o porcentaje, priorizar monto explícito y sincronizar el otro campo
    if req.monto is not None or req.porcentaje is not None:
        monto, pct = _resolver_montos(req.monto, req.porcentaje, ingreso)
        if es_pago:
            _validar_capacidad_unidad(cursor, cfg, fila["unidad_orden"], monto, excluir_id=tarjeta_id)
        campos.extend(["monto = ?", "porcentaje = ?"])
        valores.extend([a_centavos(monto), pct])

    if campos:
        valores.append(tarjeta_id)
        cursor.execute(f"UPDATE presupuesto_tarjetas SET {', '.join(campos)} WHERE id = ?", valores)
        # La meta de la tarjeta es también la de los fijos que salen de ella (la exportación copia la de la tarjeta)
        if "apartado_id" in req.model_fields_set and req.apartado_id != fila["apartado_id"]:
            sincronizar_meta_de_tarjeta(cursor, tarjeta_id, req.apartado_id, incluir_tarjeta=False)
        conn.commit()

    subperiodos = cfg["subdivision_config"] if cfg.get("subdivision_tipo") != 'ninguna' else []
    fila_actualizada = cursor.execute("SELECT * FROM presupuesto_tarjetas WHERE id = ?", (tarjeta_id,)).fetchone()
    return serializar_tarjeta(fila_actualizada, ingreso, cfg["frecuencia"], subperiodos)



@router.delete("/api/presupuesto/tarjetas/{tarjeta_id}", summary="Eliminar tarjeta de presupuesto")
def eliminar_tarjeta(tarjeta_id: int, conn: sqlite3.Connection = Depends(get_tenant_db)):
    cursor = conn.cursor()
    if not cursor.execute("SELECT 1 FROM presupuesto_tarjetas WHERE id = ?", (tarjeta_id,)).fetchone():
        raise HTTPException(status_code=404, detail="Tarjeta no encontrada.")

    # Sus fijos se borran junto con la tarjeta (los movimientos ya generados se conservan)
    cursor.execute(
        "DELETE FROM recurrentes WHERE presupuesto_tarjeta_id = ? AND total_cuotas IS NULL",
        (tarjeta_id,),
    )
    cursor.execute("DELETE FROM presupuesto_tarjetas WHERE id = ?", (tarjeta_id,))
    conn.commit()
    return {"mensaje": "Tarjeta eliminada con éxito."}
