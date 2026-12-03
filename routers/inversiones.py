"""routers/inversiones.py - Inversiones bursátiles, cotizaciones y tipos de cambio."""

from fastapi import APIRouter
from fastapi import HTTPException, status, Depends, Query
from pydantic import BaseModel, Field, field_validator
import re
import time
from typing import Literal, Optional, Dict, Any
import sqlite3

from datetime import date, datetime

from dinero import MONTO_MINIMO, a_centavos
from finanzas_core import MODOS_COMPRA, MONEDAS_SOPORTADAS, posicion_tras_compra, ahora_local, convertir, factores_desde_mxn, precio_en_moneda_de_la_posicion, valor_rendimiento, valorar_posiciones, validar_fecha_operativa
from mercado import consultar_precio_y_moneda_mercado, buscar_tickers_mercado, obtener_tasas_cambio, tasas_en_respaldo, tasas_obtenidas_en, cotizar_varios, TASA_MXN_RESPALDO, TASA_EUR_RESPALDO
from security import (
    verify_token,
    get_tenant_db,
    iniciar_escritura,
)

router = APIRouter()

class InversionCreate(BaseModel):
    ticker: str = Field(..., min_length=1, max_length=15, pattern=r"^[A-Z0-9.\-=^]{1,15}$")
    cantidad: float = Field(..., gt=0, le=1e9)
    precio_promedio: float = Field(..., gt=0, le=1e12)
    precio_actual: Optional[float] = Field(None, gt=0, le=1e12)
    moneda: Optional[Literal['USD', 'MXN', 'EUR']] = None  # sin moneda: la que cotiza el mercado
    tipo_activo: Optional[Literal['acciones', 'bonos', 'inmobiliario', 'materias_primas', 'cripto', 'otro']] = None   # sin tipo: sin clasificar


class InversionUpdate(BaseModel):
    cantidad: Optional[float] = Field(None, gt=0, le=1e9)
    precio_promedio: Optional[float] = Field(None, gt=0, le=1e12)
    precio_actual: Optional[float] = Field(None, gt=0, le=1e12)
    moneda: Optional[Literal['USD', 'MXN', 'EUR']] = None
    tipo_activo: Optional[Literal['acciones', 'bonos', 'inmobiliario', 'materias_primas', 'cripto', 'otro']] = None   # null explícito = quitar la clasificación


# =============================================================================
# ENDPOINTS MULTI-TENANT: INVERSIONES & ASSET ALLOCATION
# =============================================================================

TTL_EN_VIVO_SEG = 60
_cache_en_vivo: Dict[str, Dict[str, tuple]] = {}  # db_name -> {ticker: (momento, (precio, moneda))}; solo cotizaciones logradas


PATRON_TICKER = re.compile(r"^[A-Za-z0-9.\-=^]{1,15}$")   # el mismo que acepta InversionCreate
MAX_CONSULTAS_MERCADO_POR_MINUTO = 30                      # por cuenta, entre cotizar y buscar: una cuenta no puede agotar la cuota con la que Yahoo atiende a todas
MAX_LARGO_BUSQUEDA = 40
_consultas_de_mercado: Dict[str, list] = {}


def _contar_consulta_de_mercado(clave: str) -> None:
    """Anota una salida real al mercado de esta cuenta y rechaza (429) pasado el tope por minuto. Lo que sale del caché no cuenta."""
    ahora = time.monotonic()
    ventana = [t for t in _consultas_de_mercado.get(clave, []) if ahora - t < 60]
    if len(ventana) >= MAX_CONSULTAS_MERCADO_POR_MINUTO:
        _consultas_de_mercado[clave] = ventana
        raise HTTPException(status_code=429, detail="Demasiadas consultas de mercado seguidas. Espera un minuto e inténtalo de nuevo.")
    ventana.append(ahora)
    if len(_consultas_de_mercado) > 2000:
        _consultas_de_mercado.clear()
    _consultas_de_mercado[clave] = ventana


def _cotizar_en_vivo_acotado(tickers, clave):
    """Cotiza con un caché corto por cuenta y por ticker: repetir la consulta (el asistente, un bucle) no vuelve a salir a la red.
    Los fallos no se guardan, así que un ticker que no cotizó se reintenta en la siguiente consulta."""
    ahora = time.monotonic()
    guardadas = _cache_en_vivo.setdefault(clave, {})
    resultado, faltan = {}, []
    for t in dict.fromkeys(tickers):
        previa = guardadas.get(t)
        if previa and ahora - previa[0] < TTL_EN_VIVO_SEG:
            resultado[t] = previa[1]
        else:
            faltan.append(t)
    if faltan:
        if len(_cache_en_vivo) > 1000:
            _cache_en_vivo.clear()
            guardadas = _cache_en_vivo.setdefault(clave, {})
        for t, cot in cotizar_varios(faltan).items():
            resultado[t] = cot
            if cot[0] is not None:
                guardadas[t] = (ahora, cot)
    return resultado


def _con_cotizacion_en_vivo(filas, clave):
    """Copia las filas con el precio de mercado de ahora, sin tocar la base. `precio_en_vivo` dice si cada una se pudo cotizar."""
    cotizaciones = _cotizar_en_vivo_acotado([f["ticker"] for f in filas], clave)
    tasas = obtener_tasas_cambio()
    tasa_mxn, tasa_eur = tasas.get("MXN", TASA_MXN_RESPALDO), tasas.get("EUR", TASA_EUR_RESPALDO)
    en_respaldo = tasas_en_respaldo()
    resultado = []
    for f in filas:
        item = dict(f)
        precio, moneda_mercado = cotizaciones.get(f["ticker"], (None, None))
        moneda_posicion = (item.get("moneda") or "USD").upper()
        moneda_mercado = (moneda_mercado or moneda_posicion).upper()
        distinta = moneda_mercado != moneda_posicion
        # Convertir con un tipo de cambio de respaldo daría un precio con una tasa inventada: ese precio no se usa
        convertido = None if (distinta and en_respaldo) else precio_en_moneda_de_la_posicion(precio, moneda_mercado, moneda_posicion, tasa_mxn, tasa_eur)
        if convertido is not None:
            item["precio_actual"], item["precio_en_vivo"] = convertido, True   # en la moneda de la posición; su moneda no cambia
            if distinta:
                item["moneda_mercado"] = moneda_mercado   # el mercado cotiza en otra moneda que la registrada: revisar la posición
        else:
            item["precio_en_vivo"] = False
        resultado.append(item)
    return resultado


@router.get("/api/inversiones", summary="Listar portafolio con rendimientos del tenant")
def listar_inversiones(
    moneda_base: str = Query("MXN", pattern=r"^(?i)(MXN|USD|EUR)$"),
    en_vivo: bool = Query(False, description="Valúa con cotización de mercado sin guardarla; si un ticker no cotiza se queda con el precio guardado."),
    conn: sqlite3.Connection = Depends(get_tenant_db),
    current_user: Dict[str, Any] = Depends(verify_token),
):
    cursor = conn.cursor()
    filas = cursor.execute("SELECT * FROM inversiones ORDER BY id DESC").fetchall()
    if en_vivo:
        if len(filas) > MAX_POSICIONES_SYNC:
            raise HTTPException(status_code=422, detail=f"Demasiadas posiciones para cotizar en vivo (máximo {MAX_POSICIONES_SYNC}).")
        filas = _con_cotizacion_en_vivo(filas, current_user["db_name"])
    tasas = obtener_tasas_cambio()
    try:
        valoradas = valorar_posiciones(filas, moneda_base, tasas.get("MXN", TASA_MXN_RESPALDO), tasas.get("EUR", TASA_EUR_RESPALDO))
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    if en_vivo:
        # Los totales mezclan precios de ahora con guardados: que quede dicho cuáles no se pudieron cotizar.
        valoradas["sin_cotizar"] = [p["ticker"] for p in valoradas["posiciones"] if not p.get("precio_en_vivo")]
    return valoradas

def _exigir_moneda_soportada(ticker: str, moneda: str) -> str:
    if moneda not in MONEDAS_SOPORTADAS:
        raise HTTPException(status_code=422, detail=f"{ticker} cotiza en {moneda}, una moneda no soportada. Solo se admiten {', '.join(MONEDAS_SOPORTADAS)}.")
    return moneda

@router.post("/api/inversiones", status_code=status.HTTP_201_CREATED, summary="Registrar posición bursátil")
def crear_inversion(item: InversionCreate, conn: sqlite3.Connection = Depends(get_tenant_db)):
    ticker = item.ticker.strip().upper()
    precio_actual = item.precio_actual
    moneda = item.moneda.strip().upper() if item.moneda else None
    
    if precio_actual is None or precio_actual <= 0:
        precio_mercado, moneda_mercado = consultar_precio_y_moneda_mercado(ticker)
        precio_actual = precio_mercado if precio_mercado else item.precio_promedio
        if precio_mercado:
            _exigir_moneda_soportada(ticker, moneda_mercado)
            if moneda is None:
                moneda = moneda_mercado
            elif moneda != moneda_mercado:
                # La persona eligió otra moneda que la del mercado: su precio promedio va en esa, así que el de mercado también
                tasas = obtener_tasas_cambio()
                # (con un tipo de cambio de respaldo no se convierte: se parte del precio promedio y sincronizar lo actualiza)
                convertido = None if tasas_en_respaldo() else precio_en_moneda_de_la_posicion(
                    precio_mercado, moneda_mercado, moneda, tasas.get("MXN", TASA_MXN_RESPALDO), tasas.get("EUR", TASA_EUR_RESPALDO))
                precio_actual = convertido if convertido else item.precio_promedio
    if moneda is None:
        moneda = "MXN" if ticker.endswith(".MX") else "USD"  # sin cotización ni moneda, como al sincronizar

    cursor = conn.cursor()
    try:
        cursor.execute(
            "INSERT INTO inversiones (ticker, cantidad, precio_promedio, precio_actual, moneda, tipo_activo) VALUES (?, ?, ?, ?, ?, ?)",
            (ticker, item.cantidad, item.precio_promedio, precio_actual, moneda, item.tipo_activo)
        )
        conn.commit()
        nuevo_id = cursor.lastrowid
        return {"id": nuevo_id, "mensaje": f"Inversión {ticker} ({moneda}) agregada con éxito."}
    except sqlite3.IntegrityError:
        raise HTTPException(status_code=400, detail=f"Ya tienes una posición con el ticker {ticker}. Puedes editarla.")

@router.put("/api/inversiones/{inversion_id}", summary="Actualizar posición bursátil")
def actualizar_inversion(inversion_id: int, item: InversionUpdate, conn: sqlite3.Connection = Depends(get_tenant_db)):
    cursor = conn.cursor()
    inv = cursor.execute("SELECT * FROM inversiones WHERE id = ?", (inversion_id,)).fetchone()
    if not inv:
        raise HTTPException(status_code=404, detail="Inversión no encontrada")

    nueva_cant = item.cantidad if item.cantidad is not None else inv["cantidad"]
    nuevo_prom = item.precio_promedio if item.precio_promedio is not None else inv["precio_promedio"]
    nuevo_act = item.precio_actual if item.precio_actual is not None else inv["precio_actual"]
    nueva_moneda = item.moneda.upper() if item.moneda else (inv["moneda"] or "USD")
    # Un tipo omitido no cambia nada; un null explícito quita la clasificación
    nuevo_tipo = item.tipo_activo if "tipo_activo" in item.model_fields_set else inv["tipo_activo"]

    cursor.execute(
        """
        UPDATE inversiones 
        SET cantidad = ?, precio_promedio = ?, precio_actual = ?, moneda = ?, tipo_activo = ?, actualizado_en = CURRENT_TIMESTAMP 
        WHERE id = ?
        """,
        (nueva_cant, nuevo_prom, nuevo_act, nueva_moneda, nuevo_tipo, inversion_id)
    )
    conn.commit()
    return {"mensaje": "Inversión actualizada con éxito."}

class CompraRegistrar(BaseModel):
    """Lo que la persona dijo o mostró de su casa de bolsa (una compra, o cómo quedó su posición) y el asistente propone registrar."""
    ticker: str = Field(..., min_length=1, max_length=15, pattern=r"^[A-Z0-9.\-=^]{1,15}$")
    cantidad: float = Field(..., gt=0, le=1e9)       # títulos comprados («compra») o títulos que tiene en total («posicion_total»)
    precio: float = Field(..., gt=0, le=1e12)        # precio de esa compra, o costo promedio total, en la moneda de la posición
    modo: Literal['compra', 'posicion_total']
    moneda: Optional[Literal['USD', 'MXN', 'EUR']] = None
    tipo_activo: Optional[Literal['acciones', 'bonos', 'inmobiliario', 'materias_primas', 'cripto', 'otro']] = None
    cantidad_esperada: Optional[float] = Field(None, ge=0, le=1e12)   # los títulos que había al preparar la propuesta (None: no existía la posición)
    promedio_esperado: Optional[float] = Field(None, ge=0, le=1e12)   # y su costo promedio: si la persona lo editó mientras tanto, el resultado ya no sería el que se le mostró


@router.post("/api/inversiones/registrar-compra", summary="Registrar una compra o la posición total de un valor (suma o crea la posición)")
def registrar_compra(item: CompraRegistrar, conn: sqlite3.Connection = Depends(get_tenant_db)):
    """Una sola operación: si el valor no está en el portafolio lo crea; si está, suma la compra (costo promedio ponderado) o reemplaza lo guardado
    por la posición total que la persona dio. Si la posición cambió desde que se preparó la propuesta (`cantidad_esperada`), no escribe nada."""
    iniciar_escritura(conn)
    ticker = item.ticker.strip().upper()
    cursor = conn.cursor()
    inv = cursor.execute("SELECT * FROM inversiones WHERE ticker = ?", (ticker,)).fetchone()
    cambio = HTTPException(status_code=409, detail="Tu posición cambió desde que se preparó este registro. Pídelo de nuevo para ver las cifras al día.")
    if inv is None:
        if item.cantidad_esperada is not None:
            raise cambio
        try:
            posicion_tras_compra(0, 0, item.cantidad, item.precio, item.modo)   # mismas reglas que al sumar: nada que se guarde en cero
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error))
        conn.rollback()   # crear_inversion consulta el mercado: no se espera a Yahoo con la base bloqueada
        resultado = crear_inversion(InversionCreate(ticker=ticker, cantidad=item.cantidad, precio_promedio=item.precio, moneda=item.moneda,
                                                    tipo_activo=item.tipo_activo), conn)
        return {"mensaje": f"Posición nueva: {ticker}, {item.cantidad:g} títulos a un costo promedio de {item.precio:,.2f}.", "id": resultado["id"], "creada": True}
    if (item.cantidad_esperada is None or abs(float(inv["cantidad"]) - item.cantidad_esperada) > 1e-6
            or (item.promedio_esperado is not None and abs(float(inv["precio_promedio"]) - item.promedio_esperado) > 1e-4)):
        raise cambio
    if item.moneda is not None and item.moneda != (inv["moneda"] or "USD").upper():
        raise HTTPException(status_code=400, detail=f"{ticker} está registrada en {inv['moneda']}; esta compra viene en {item.moneda}. Edita la posición si la moneda es otra.")
    try:
        nueva = posicion_tras_compra(inv["cantidad"], inv["precio_promedio"], item.cantidad, item.precio, item.modo)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error))
    tipo = inv["tipo_activo"] if inv["tipo_activo"] else item.tipo_activo   # solo clasifica lo que estaba sin clasificar
    cursor.execute("UPDATE inversiones SET cantidad = ?, precio_promedio = ?, tipo_activo = ?, actualizado_en = CURRENT_TIMESTAMP WHERE id = ?",
                   (nueva["cantidad"], nueva["precio_promedio"], tipo, inv["id"]))
    conn.commit()
    return {"mensaje": f"{ticker}: {nueva['cantidad']:g} títulos a un costo promedio de {nueva['precio_promedio']:,.2f}.", "id": inv["id"], "creada": False, **nueva}


@router.delete("/api/inversiones/{inversion_id}", summary="Eliminar posición bursátil")
def eliminar_inversion(inversion_id: int, conn: sqlite3.Connection = Depends(get_tenant_db)):
    cursor = conn.cursor()
    inv = cursor.execute("SELECT * FROM inversiones WHERE id = ?", (inversion_id,)).fetchone()
    if not inv:
        raise HTTPException(status_code=404, detail="Inversión no encontrada")

    cursor.execute("DELETE FROM inversiones WHERE id = ?", (inversion_id,))
    conn.commit()
    return {"mensaje": "Inversión eliminada."}

MAX_POSICIONES_SYNC = 100
COOLDOWN_SYNC_SEG = 30
_ultima_sync: Dict[str, float] = {}

@router.post("/api/inversiones/sincronizar", summary="Sincronizar cotizaciones en vivo")
def sincronizar_precios(
    conn: sqlite3.Connection = Depends(get_tenant_db),
    current_user: Dict[str, Any] = Depends(verify_token),
):
    cursor = conn.cursor()
    filas = cursor.execute("SELECT id, ticker, moneda FROM inversiones").fetchall()
    if len(filas) > MAX_POSICIONES_SYNC:
        raise HTTPException(status_code=422, detail=f"Demasiadas posiciones para sincronizar a la vez (máximo {MAX_POSICIONES_SYNC}).")
    ahora_sync = time.time()
    clave_sync = current_user["db_name"]
    if ahora_sync - _ultima_sync.get(clave_sync, 0.0) < COOLDOWN_SYNC_SEG:
        raise HTTPException(status_code=429, detail="Espera unos segundos antes de volver a sincronizar.")
    _ultima_sync[clave_sync] = ahora_sync
    actualizados = []
    no_actualizados = []

    pendientes = []
    cotizaciones = cotizar_varios([fila["ticker"] for fila in filas])
    tasas = obtener_tasas_cambio()
    tasa_mxn, tasa_eur = tasas.get("MXN", TASA_MXN_RESPALDO), tasas.get("EUR", TASA_EUR_RESPALDO)
    en_respaldo = tasas_en_respaldo()
    moneda_distinta, sin_tipo_de_cambio = [], []
    for fila in filas:
        t = fila["ticker"]
        precio, moneda_mercado = cotizaciones[t]
        moneda_posicion = (fila["moneda"] or ("MXN" if t.endswith(".MX") else "USD")).upper()
        moneda_mercado = (moneda_mercado or moneda_posicion).upper()
        distinta = moneda_mercado != moneda_posicion
        if distinta and precio is not None and en_respaldo:
            # Convertir con un tipo de cambio de respaldo grabaría un precio calculado con una tasa inventada
            no_actualizados.append(t)
            sin_tipo_de_cambio.append(t)
            continue
        # El precio se guarda en la moneda de la posición (como su costo promedio); la moneda de la posición no cambia
        convertido = precio_en_moneda_de_la_posicion(precio, moneda_mercado, moneda_posicion, tasa_mxn, tasa_eur)
        if convertido is not None:
            pendientes.append((convertido, fila["id"]))
            actualizados.append({"ticker": t, "precio": convertido, "moneda": moneda_posicion})
            if distinta:
                # El mercado cotiza en otra moneda que la registrada: si esa se adivinó mal (sin cotización al crear), la persona la corrige
                moneda_distinta.append({"ticker": t, "moneda_posicion": moneda_posicion, "moneda_mercado": moneda_mercado})
        else:
            no_actualizados.append(t)

    if pendientes:
        cursor.executemany(
            """
            UPDATE inversiones 
            SET precio_actual = ?, actualizado_en = CURRENT_TIMESTAMP 
            WHERE id = ?
            """,
            pendientes
        )
        conn.commit()
    return {
        "actualizados": actualizados,
        "no_actualizados": no_actualizados,
        "moneda_distinta": moneda_distinta,
        "sin_tipo_de_cambio": sin_tipo_de_cambio,
        "mensaje": f"Se sincronizaron {len(actualizados)} de {len(filas)} posiciones."
    }

@router.get("/api/inversiones/cotizar/{ticker}", summary="Cotización individual en tiempo real")
def cotizar_ticker(ticker: str, user: Dict[str, Any] = Depends(verify_token)):
    if not PATRON_TICKER.match(ticker):
        raise HTTPException(status_code=422, detail="El ticker no es válido: usa de 1 a 15 letras, números o . - = ^ (por ejemplo VOO o WALMEX.MX).")
    clave, simbolo = user["db_name"], ticker.upper()
    guardadas = _cache_en_vivo.setdefault(clave, {})
    previa = guardadas.get(simbolo)
    if previa and time.monotonic() - previa[0] < TTL_EN_VIVO_SEG:
        precio, moneda = previa[1]
    else:
        _contar_consulta_de_mercado(clave)
        precio, moneda = consultar_precio_y_moneda_mercado(ticker)
        if precio is not None:
            guardadas[simbolo] = (time.monotonic(), (precio, moneda))
    if precio is None:
        raise HTTPException(status_code=404, detail=f"No se pudo consultar la cotización para {ticker.upper()}")
    moneda = _exigir_moneda_soportada(ticker.upper(), moneda)
    return {"ticker": ticker.upper(), "precio": precio, "moneda": moneda}

@router.get("/api/inversiones/buscar", summary="Buscador predictivo de tickers")
def api_buscar_ticker(q: str = "", user: Dict[str, Any] = Depends(verify_token)):
    if not q or len(q.strip()) < 1:
        return []
    if len(q.strip()) > MAX_LARGO_BUSQUEDA:
        raise HTTPException(status_code=422, detail=f"La búsqueda es demasiado larga (máximo {MAX_LARGO_BUSQUEDA} caracteres).")
    _contar_consulta_de_mercado(user["db_name"])
    return buscar_tickers_mercado(q)

# =============================================================================
# TIPOS DE CAMBIO (ver mercado.py)
# =============================================================================

def _tasas_obtenidas_el() -> Optional[str]:
    """Cuándo llegó la última cotización REAL de los tipos de cambio (hora de México), o None si solo hay valores de respaldo."""
    epoch = tasas_obtenidas_en()
    if epoch is None:
        return None
    return datetime.fromtimestamp(epoch, tz=ahora_local().tzinfo).strftime("%Y-%m-%d %H:%M:%S")


@router.get("/api/tipo-cambio", summary="Consultar tipos de cambio vigentes")
def get_tipo_cambio(_user: Dict[str, Any] = Depends(verify_token)):
    tasas = obtener_tasas_cambio()
    return {
        "base": "USD",
        "tasas": tasas,
        "factores_desde_mxn": factores_desde_mxn(tasas.get("MXN", TASA_MXN_RESPALDO), tasas.get("EUR", TASA_EUR_RESPALDO)),
        "en_respaldo": tasas_en_respaldo(),
        "actualizado_en": _tasas_obtenidas_el(),
    }

@router.get("/api/public/tipo-cambio", summary="Consultar tipos de cambio públicos")
def get_tipo_cambio_publico():
    """Retorna las tasas de cambio de moneda (MXN/USD) sin requerir autenticación para la página de presentación."""
    tasas = obtener_tasas_cambio()
    return {
        "base": "USD",
        "tasas": tasas,
        "actualizado_en": _tasas_obtenidas_el(),
    }


# =============================================================================
# CUENTAS CON RENDIMIENTO (tasa fija, interés diario compuesto)
# =============================================================================

FECHA_PATTERN = r"^\d{4}-\d{2}-\d{2}$"


class RendimientoCreate(BaseModel):
    nombre: str = Field(..., min_length=1, max_length=60)
    capital: float = Field(..., ge=MONTO_MINIMO, le=1e12)
    tasa_anual: float = Field(..., ge=0, le=100)
    fecha_inicio: str = Field(..., pattern=FECHA_PATTERN)

    @field_validator("fecha_inicio")
    @classmethod
    def _fecha_acotada(cls, v: str) -> str:
        return validar_fecha_operativa(v)


class RendimientoMovimiento(BaseModel):
    monto: float = Field(..., ge=MONTO_MINIMO, le=1e12)
    accion: Literal['aportar', 'retirar']


class RendimientoUpdate(BaseModel):
    nombre: Optional[str] = Field(None, min_length=1, max_length=60)
    tasa_anual: Optional[float] = Field(None, ge=0, le=100)


def _cuenta_valorada(fila, hoy: date, base: str, tasa_fx: float, tasa_eur: float) -> Dict[str, Any]:
    capital = float(fila["capital"])
    tasa = float(fila["tasa_anual"])
    valor = valor_rendimiento(capital, tasa, date.fromisoformat(fila["fecha_base"]), hoy)
    interes = round(valor - capital, 2)
    ganancia_mes = round(valor * tasa / 100 / 12, 2)
    return {
        "id": fila["id"],
        "nombre": fila["nombre"],
        "tasa_anual": tasa,
        "fecha_base": fila["fecha_base"],
        "capital": round(convertir(capital, "MXN", base, tasa_fx, tasa_eur), 2),
        "valor_actual": round(convertir(valor, "MXN", base, tasa_fx, tasa_eur), 2),
        "interes_generado": round(convertir(interes, "MXN", base, tasa_fx, tasa_eur), 2),
        "ganancia_mensual_estimada": round(convertir(ganancia_mes, "MXN", base, tasa_fx, tasa_eur), 2),
    }


def _capitalizar(cursor, fila, hoy: date) -> float:
    """Fija el valor de hoy como nuevo capital y reinicia la fecha base."""
    valor = valor_rendimiento(float(fila["capital"]), float(fila["tasa_anual"]),
                              date.fromisoformat(fila["fecha_base"]), hoy)
    cursor.execute("UPDATE cuentas_rendimiento SET capital = ?, fecha_base = ? WHERE id = ?",
                   (a_centavos(valor), hoy.isoformat(), fila["id"]))
    return valor


def _obtener_cuenta(cursor, cuenta_id: int):
    fila = cursor.execute("SELECT * FROM cuentas_rendimiento WHERE id = ?", (cuenta_id,)).fetchone()
    if not fila:
        raise HTTPException(status_code=404, detail="Cuenta no encontrada.")
    return fila


@router.get("/api/rendimiento", summary="Cuentas con rendimiento y su valor actual")
def listar_rendimiento(moneda_base: str = Query("MXN", pattern=r"^(?i)(MXN|USD|EUR)$"), conn: sqlite3.Connection = Depends(get_tenant_db)):
    hoy = ahora_local().date()
    base = moneda_base.upper()
    tasas = obtener_tasas_cambio()
    filas = conn.execute("SELECT * FROM cuentas_rendimiento ORDER BY id").fetchall()
    cuentas = [_cuenta_valorada(f, hoy, base, tasas.get("MXN", TASA_MXN_RESPALDO), tasas.get("EUR", TASA_EUR_RESPALDO)) for f in filas]
    total = {
        "valor_actual": round(sum(c["valor_actual"] for c in cuentas), 2),
        "interes_generado": round(sum(c["interes_generado"] for c in cuentas), 2),
        "ganancia_mensual_estimada": round(sum(c["ganancia_mensual_estimada"] for c in cuentas), 2),
    }
    return {"moneda_base": base, "cuentas": cuentas, "total": total}


@router.post("/api/rendimiento", status_code=201, summary="Crear cuenta con rendimiento")
def crear_rendimiento(req: RendimientoCreate, conn: sqlite3.Connection = Depends(get_tenant_db)):
    cursor = conn.cursor()
    nombre = req.nombre.strip()
    if not nombre:
        raise HTTPException(status_code=400, detail="El nombre no puede estar vacío.")
    try:
        date.fromisoformat(req.fecha_inicio)
    except ValueError:
        raise HTTPException(status_code=400, detail="La fecha de inicio no es válida.")
    if cursor.execute("SELECT 1 FROM cuentas_rendimiento WHERE nombre = ?", (nombre,)).fetchone():
        raise HTTPException(status_code=400, detail="Ya existe una cuenta con ese nombre.")
    cursor.execute(
        "INSERT INTO cuentas_rendimiento (nombre, capital, tasa_anual, fecha_base) VALUES (?, ?, ?, ?)",
        (nombre, a_centavos(req.capital), req.tasa_anual, req.fecha_inicio)
    )
    conn.commit()
    return {"id": cursor.lastrowid, "mensaje": "Cuenta creada."}


@router.post("/api/rendimiento/{cuenta_id}/movimiento", summary="Aportar o retirar de una cuenta con rendimiento")
def movimiento_rendimiento(cuenta_id: int, mov: RendimientoMovimiento, conn: sqlite3.Connection = Depends(get_tenant_db)):
    cursor = conn.cursor()
    fila = _obtener_cuenta(cursor, cuenta_id)
    hoy = ahora_local().date()
    valor = valor_rendimiento(float(fila["capital"]), float(fila["tasa_anual"]),
                              date.fromisoformat(fila["fecha_base"]), hoy)
    if mov.accion == 'retirar':
        if mov.monto > valor:
            raise HTTPException(status_code=400, detail="No puedes retirar más de lo que tiene la cuenta.")
        nuevo_capital = valor - mov.monto
    else:
        nuevo_capital = valor + mov.monto
    cursor.execute("UPDATE cuentas_rendimiento SET capital = ?, fecha_base = ? WHERE id = ?",
                   (a_centavos(nuevo_capital), hoy.isoformat(), cuenta_id))
    conn.commit()
    return {"mensaje": "Movimiento registrado.", "valor_actual": round(nuevo_capital, 2)}


@router.put("/api/rendimiento/{cuenta_id}", summary="Editar nombre o tasa de una cuenta con rendimiento")
def editar_rendimiento(cuenta_id: int, req: RendimientoUpdate, conn: sqlite3.Connection = Depends(get_tenant_db)):
    cursor = conn.cursor()
    fila = _obtener_cuenta(cursor, cuenta_id)
    hoy = ahora_local().date()
    if req.nombre is not None:
        nombre = req.nombre.strip()
        if not nombre:
            raise HTTPException(status_code=400, detail="El nombre no puede estar vacío.")
        if cursor.execute("SELECT 1 FROM cuentas_rendimiento WHERE nombre = ? AND id != ?", (nombre, cuenta_id)).fetchone():
            raise HTTPException(status_code=400, detail="Ya existe una cuenta con ese nombre.")
        cursor.execute("UPDATE cuentas_rendimiento SET nombre = ? WHERE id = ?", (nombre, cuenta_id))
    if req.tasa_anual is not None and float(req.tasa_anual) != float(fila["tasa_anual"]):
        # Capitalizar con la tasa anterior antes de cambiarla
        _capitalizar(cursor, fila, hoy)
        cursor.execute("UPDATE cuentas_rendimiento SET tasa_anual = ? WHERE id = ?", (req.tasa_anual, cuenta_id))
    conn.commit()
    return {"mensaje": "Cuenta actualizada."}


@router.delete("/api/rendimiento/{cuenta_id}", summary="Eliminar cuenta con rendimiento")
def eliminar_rendimiento(cuenta_id: int, conn: sqlite3.Connection = Depends(get_tenant_db)):
    cursor = conn.cursor()
    _obtener_cuenta(cursor, cuenta_id)
    cursor.execute("DELETE FROM cuentas_rendimiento WHERE id = ?", (cuenta_id,))
    conn.commit()
    return {"mensaje": "Cuenta eliminada."}
