"""
finanzas_core.py - Lógica financiera compartida (sin FastAPI).

Reúne los cálculos que antes estaban duplicados en main.py y export_service.py:
- Conversión de moneda (convertir).
- Valuación de posiciones bursátiles (valorar_posiciones).
- Resumen patrimonial (calcular_resumen).
"""

import calendar
import math
import os
from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
import json
import re
import sqlite3
import unicodedata
from typing import Any, Dict, Iterable, Optional, Union

from dinero import a_centavos, fabrica_filas


def ahora_local() -> datetime:
    """Retorna la fecha y hora actual en la zona horaria de México (CST / UTC-6).

    Solo en modo de pruebas (FINANZAS_MODO_PRUEBA=1) puede fijarse "hoy" con FINANZAS_HOY
    (por ejemplo "2026-10-20T10:00:00"), para que materialización y periodos sean reproducibles.
    En producción esa variable no tiene efecto."""
    try:
        from zoneinfo import ZoneInfo
        zona = ZoneInfo("America/Mexico_City")
    except Exception:
        zona = None
    if os.environ.get("FINANZAS_MODO_PRUEBA") == "1" and os.environ.get("FINANZAS_HOY"):
        fijo = datetime.fromisoformat(os.environ["FINANZAS_HOY"])
        return fijo.replace(tzinfo=zona) if zona else fijo
    return datetime.now(zona) if zona else datetime.now()


MONEDAS_SOPORTADAS = ("USD", "MXN", "EUR")

# Tipo de activo de una posición bursátil: lo elige la persona (la app no lo adivina por el nombre del ETF). Sin elegir = «sin clasificar».
TIPOS_ACTIVO = {
    "acciones": "Acciones",
    "bonos": "Bonos",
    "inmobiliario": "Inmobiliario",
    "materias_primas": "Materias primas",
    "cripto": "Cripto",
    "otro": "Otro",
}
SIN_CLASIFICAR = "sin_clasificar"
ETIQUETA_SIN_CLASIFICAR = "Sin clasificar"


def asignacion_por_tipo(posiciones: Iterable[Any]) -> list:
    """Distribución del portafolio por tipo de activo: [{tipo, etiqueta, valor, peso_porcentaje, tickers}], de mayor a menor peso.
    Cada posición trae `valor_actual` (en la moneda base) y, si se clasificó, `tipo_activo`. Lo sin clasificar va en su propio renglón."""
    por_tipo: Dict[str, Dict[str, Any]] = {}
    for p in posiciones:
        tipo = p.get("tipo_activo") if p.get("tipo_activo") in TIPOS_ACTIVO else SIN_CLASIFICAR
        fila = por_tipo.setdefault(tipo, {"centavos": 0, "tickers": []})
        fila["centavos"] += round(float(p["valor_actual"]) * 100)
        if p.get("ticker"):
            fila["tickers"].append(p["ticker"])
    total = sum(f["centavos"] for f in por_tipo.values())
    tipos = list(por_tipo)
    # Los pesos se reparten por centavos (resto mayor): suman exactamente 100.00 y la gráfica no queda en 99.99
    pesos = repartir_en_centavos(100.0, [por_tipo[t]["centavos"] / total * 100 for t in tipos]) if total > 0 else [0.0] * len(tipos)
    filas = [{
        "tipo": tipo,
        "etiqueta": TIPOS_ACTIVO.get(tipo, ETIQUETA_SIN_CLASIFICAR),
        "valor": por_tipo[tipo]["centavos"] / 100,
        "peso_porcentaje": peso,
        "tickers": por_tipo[tipo]["tickers"],
    } for tipo, peso in zip(tipos, pesos)]
    filas.sort(key=lambda f: (-f["peso_porcentaje"], f["etiqueta"]))
    return filas


def costo_de_compra_en_centavos(precio_mxn: float, cantidad: float) -> int:
    """Costo en centavos de comprar `cantidad` títulos a `precio_mxn` cada uno: el precio unitario se redondea al centavo primero, para que
    lo que se muestra por título multiplicado por la cantidad sea lo que se suma."""
    return round(round(precio_mxn * 100) * cantidad)


def efectivo_tras_la_compra(libre_mxn: float, costo_centavos: int) -> Dict[str, Any]:
    """Cuánto queda del efectivo libre hasta el cobro después de gastar `costo_centavos`. Todo en centavos enteros."""
    libre_c = round(float(libre_mxn) * 100)
    queda_c = libre_c - int(costo_centavos)
    return {"libre_centavos": libre_c, "queda_centavos": queda_c, "alcanza": queda_c >= 0, "faltan_centavos": max(0, -queda_c)}


def pesos_tras_la_compra(valores_antes: Dict[str, int], tipos: Dict[str, Optional[str]], simbolo: str, costo_centavos: int,
                         tipo_nuevo: Optional[str] = None) -> Dict[str, Any]:
    """Peso de cada posición y de cada tipo de activo antes y después de comprar por `costo_centavos` de `simbolo` (nueva o ya tenida).
    `valores_antes` va en centavos por ticker; `tipos`, el tipo de activo por ticker (None = sin clasificar). Solo se clasifica el valor
    nuevo si la persona dijo su tipo. Los pesos van redondeados a 2 decimales (suman 100 con una tolerancia de un centésimo por renglón)."""
    tipo_de = {t: (v if v in TIPOS_ACTIVO else None) for t, v in tipos.items()}
    if not tipo_de.get(simbolo):
        tipo_de[simbolo] = tipo_nuevo if tipo_nuevo in TIPOS_ACTIVO else None
    antes = dict(valores_antes)
    despues = dict(antes)
    despues[simbolo] = despues.get(simbolo, 0) + costo_centavos
    total_antes, total_despues = sum(antes.values()), sum(despues.values())

    def peso(valor, total):
        return round(valor / total * 100, 2) if total > 0 else 0.0
    filas = [{"ticker": t, "peso_antes_pct": peso(antes.get(t, 0), total_antes), "peso_despues_pct": peso(v, total_despues),
              "cambio_en_puntos": round(peso(v, total_despues) - peso(antes.get(t, 0), total_antes), 2),
              "valor_despues_mxn": v / 100, "es_la_compra": t == simbolo, "ya_la_tenia": t in antes}
             for t, v in despues.items()]
    filas.sort(key=lambda f: (-f["peso_despues_pct"], f["ticker"]))

    def por(valores):
        acumulado: Dict[str, int] = {}
        for t, v in valores.items():
            clase = tipo_de.get(t) or SIN_CLASIFICAR
            acumulado[clase] = acumulado.get(clase, 0) + v
        return acumulado
    clases_antes, clases_despues = por(antes), por(despues)
    por_tipo = [{"tipo": c, "etiqueta": TIPOS_ACTIVO.get(c, ETIQUETA_SIN_CLASIFICAR),
                 "peso_antes_pct": peso(clases_antes.get(c, 0), total_antes), "peso_despues_pct": peso(clases_despues.get(c, 0), total_despues),
                 "cambio_en_puntos": round(peso(clases_despues.get(c, 0), total_despues) - peso(clases_antes.get(c, 0), total_antes), 2),
                 "posiciones": sorted(t for t in despues if (tipo_de.get(t) or SIN_CLASIFICAR) == c)}
                for c in set(clases_antes) | set(clases_despues)]
    por_tipo.sort(key=lambda f: (-f["peso_despues_pct"], f["etiqueta"]))
    return {"valor_antes_centavos": total_antes, "valor_despues_centavos": total_despues, "posiciones": filas, "por_tipo": por_tipo,
            "sin_clasificar": sorted(t for t in despues if not tipo_de.get(t))}


MODOS_COMPRA = ("compra", "posicion_total")


def posicion_tras_compra(cantidad_actual: float, promedio_actual: float, cantidad: float, precio: float, modo: str) -> Dict[str, float]:
    """Cómo queda una posición bursátil al registrar lo que la persona dijo o mostró de su casa de bolsa. Todo en la moneda de la posición.
    - «compra»: se SUMAN `cantidad` títulos comprados a `precio`; el costo promedio es el ponderado (lo que ya tenía y lo nuevo).
    - «posicion_total»: la persona dio cómo quedó su posición completa (títulos y costo promedio): SE REEMPLAZA lo guardado.
    Los títulos van con hasta 6 decimales y el promedio con 4 (los precios de bolsa no se guardan en centavos). Una posición nueva parte de cero títulos."""
    if modo not in MODOS_COMPRA:
        raise ValueError("El modo debe ser «compra» o «posicion_total».")
    n, p = Decimal(str(cantidad)), Decimal(str(precio))
    if n <= 0 or p <= 0:
        raise ValueError("La cantidad y el precio deben ser mayores que cero.")
    if modo == "posicion_total":
        nueva, promedio = n, p
    else:
        c0, p0 = Decimal(str(cantidad_actual or 0)), Decimal(str(promedio_actual or 0))
        nueva = c0 + n
        promedio = (c0 * p0 + n * p) / nueva
    resultado = {"cantidad": float(nueva.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)),
                 "precio_promedio": float(promedio.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP))}
    if resultado["cantidad"] <= 0 or resultado["precio_promedio"] <= 0:
        raise ValueError("La cantidad o el precio son demasiado pequeños para guardarse.")   # 1e-9 títulos quedaría en cero
    return resultado


def _tasa_valida(tasa) -> bool:
    """Una tasa de cambio sirve solo si es un número finito y mayor que cero."""
    try:
        return math.isfinite(tasa) and tasa > 0
    except TypeError:
        return False


def convertir(monto: float, moneda_origen: str, moneda_base: str, tasa_usd_mxn: float, tasa_usd_eur: Optional[float] = None) -> float:
    """Convierte un monto entre USD, MXN y EUR pasando por USD. Las tasas son unidades de moneda por USD.
    Un monto en EUR sin tasa_usd_eur es un error: sin ella el valor sería nominal y el total saldría mal."""
    origen = moneda_origen.upper()
    base = moneda_base.upper()
    for moneda in (origen, base):
        if moneda not in MONEDAS_SOPORTADAS:
            raise ValueError(f"Moneda no soportada: {moneda}. Solo se admiten {', '.join(MONEDAS_SOPORTADAS)}.")
    if origen == base:
        return monto
    if "EUR" in (origen, base) and not _tasa_valida(tasa_usd_eur):
        raise ValueError("Falta el tipo de cambio USD/EUR para convertir montos en EUR.")
    if "MXN" in (origen, base) and not _tasa_valida(tasa_usd_mxn):
        raise ValueError("Falta el tipo de cambio USD/MXN para convertir montos en MXN.")
    if origen == "USD":
        usd = monto
    elif origen == "MXN":
        usd = monto / tasa_usd_mxn
    else:
        usd = monto / tasa_usd_eur
    if base == "USD":
        return usd
    if base == "MXN":
        return usd * tasa_usd_mxn
    return usd * tasa_usd_eur


def factores_desde_mxn(tasa_usd_mxn: float, tasa_usd_eur: Optional[float] = None) -> Dict[str, float]:
    """Lo que vale 1 MXN en cada moneda base. Los montos se guardan en MXN; para mostrarlos en otra moneda
    el frontend solo multiplica por este factor, sin calcular tipos de cambio por su cuenta."""
    return {moneda: convertir(1.0, "MXN", moneda, tasa_usd_mxn, tasa_usd_eur) for moneda in ("MXN", "USD", "EUR")}


def valorar_posiciones(filas: Iterable[Any], moneda_base: str, tasa_usd_mxn: float, tasa_usd_eur: Optional[float] = None) -> Dict[str, Any]:
    """Valúa las posiciones bursátiles en la moneda base y calcula el PnL del portafolio."""
    moneda_base_upper = moneda_base.upper()

    posiciones = []
    total_invertido = 0.0
    total_valor_actual = 0.0

    for fila in filas:
        item = dict(fila)
        cant = float(item["cantidad"])
        costo_prom = float(item["precio_promedio"])
        precio_act = float(item["precio_actual"])
        moneda_activo = (item.get("moneda") or "USD").upper()

        cap_invertido_orig = round(cant * costo_prom, 2)
        val_act_orig = round(cant * precio_act, 2)

        if moneda_activo not in MONEDAS_SOPORTADAS:
            raise ValueError(f"{item['ticker']} está en {moneda_activo}, una moneda no soportada. Elimina la posición o regístrala en USD, MXN o EUR.")
        cap_invertido_base = round(convertir(cap_invertido_orig, moneda_activo, moneda_base_upper, tasa_usd_mxn, tasa_usd_eur), 2)
        val_act_base = round(convertir(val_act_orig, moneda_activo, moneda_base_upper, tasa_usd_mxn, tasa_usd_eur), 2)
        pnl_base = round(val_act_base - cap_invertido_base, 2)
        pnl_pct = round(((val_act_orig - cap_invertido_orig) / cap_invertido_orig) * 100, 2) if cap_invertido_orig > 0 else 0.0

        total_invertido += cap_invertido_base
        total_valor_actual += val_act_base

        item["moneda"] = moneda_activo
        item["factor_conversion"] = convertir(1.0, moneda_activo, moneda_base_upper, tasa_usd_mxn, tasa_usd_eur)
        item["capital_invertido_orig"] = cap_invertido_orig
        item["valor_actual_orig"] = val_act_orig
        item["capital_invertido"] = cap_invertido_base
        item["valor_actual"] = val_act_base
        item["pnl"] = pnl_base
        item["pnl_porcentaje"] = pnl_pct
        posiciones.append(item)

    total_pnl = round(total_valor_actual - total_invertido, 2)
    total_pnl_pct = round((total_pnl / total_invertido) * 100, 2) if total_invertido > 0 else 0.0

    for pos in posiciones:
        pos["peso_porcentaje"] = round((pos["valor_actual"] / total_valor_actual) * 100, 2) if total_valor_actual > 0 else 0.0

    return {
        "moneda_base": moneda_base_upper,
        "tasa_usd_mxn": tasa_usd_mxn,
        "resumen": {
            "total_invertido": round(total_invertido, 2),
            "total_valor_actual": round(total_valor_actual, 2),
            "total_pnl": total_pnl,
            "total_pnl_porcentaje": total_pnl_pct
        },
        "posiciones": posiciones,
        "asignacion": asignacion_por_tipo(posiciones),
    }


# =============================================================================
# FIJOS, MSI Y CUENTAS CON RENDIMIENTO
# =============================================================================

FECHA_MIN_OPERATIVA = date(2000, 1, 1)
FECHA_MAX_OPERATIVA = date(2100, 12, 31)

def validar_fecha_operativa(texto: str) -> str:
    """Acepta solo fechas ISO entre 2000 y 2100. Evita iteraciones enormes y desbordes en rendimientos."""
    fecha = date.fromisoformat(texto)
    if fecha.isoformat() != texto:   # Python 3.11 acepta «20261003» o «2026-W40-1»: se guardarían tal cual y romperían el orden de las fechas
        raise ValueError("La fecha debe tener el formato AAAA-MM-DD.")
    if not (FECHA_MIN_OPERATIVA <= fecha <= FECHA_MAX_OPERATIVA):
        raise ValueError("La fecha debe estar entre 2000-01-01 y 2100-12-31.")
    return texto

def ultimo_dia_mes(anio: int, mes: int) -> int:
    return calendar.monthrange(anio, mes)[1]


def siguiente_fecha(fecha: date, frecuencia: str, dia: Optional[int]) -> date:
    """Siguiente ocurrencia de un recurrente según su frecuencia."""
    if frecuencia == 'semanal':
        return fecha + timedelta(days=7)
    if frecuencia == 'quincenal':
        ultimo = ultimo_dia_mes(fecha.year, fecha.month)
        if fecha.day < 15:
            return date(fecha.year, fecha.month, 15)
        if fecha.day < ultimo:
            return date(fecha.year, fecha.month, ultimo)
        # Fin de mes -> 15 del mes siguiente
        anio, mes = (fecha.year + 1, 1) if fecha.month == 12 else (fecha.year, fecha.month + 1)
        return date(anio, mes, 15)
    # mensual: mes siguiente, día ancla limitado al último día del mes
    anio, mes = (fecha.year + 1, 1) if fecha.month == 12 else (fecha.year, fecha.month + 1)
    ancla = dia if dia else fecha.day
    return date(anio, mes, min(ancla, ultimo_dia_mes(anio, mes)))


def primera_fecha_quincenal(desde: date) -> date:
    """Primera fecha >= desde que sea día 15 o fin de mes."""
    if desde.day <= 15:
        return date(desde.year, desde.month, 15)
    return date(desde.year, desde.month, ultimo_dia_mes(desde.year, desde.month))


def proxima_fecha_vigente(fecha_anterior: date, frecuencia: str, dia: Optional[int], hoy: date) -> date:
    """Calcula la siguiente fecha válida >= hoy, evitando cobros retroactivos tras pausar."""
    prox = fecha_anterior
    while prox < hoy:
        prox = siguiente_fecha(prox, frecuencia, dia)
    return prox


def ancla_al_editar_proximo_cargo(dia_guardado: Optional[int], nueva_fecha: date, frecuencia: str) -> int:
    """Día ancla de un recurrente tras fijar a mano su próximo cargo.
    Un mensual del 31 movido al último día de un mes corto (28 feb) conserva el 31: el ancla no es esa fecha,
    solo está limitada por el mes. Cualquier otra fecha elegida pasa a ser el nuevo ancla."""
    if frecuencia == 'mensual' and dia_guardado and nueva_fecha.day == ultimo_dia_mes(nueva_fecha.year, nueva_fecha.month) \
            and dia_guardado > nueva_fecha.day:
        return dia_guardado
    return nueva_fecha.day


MAX_AVISOS_GUARDADOS = 500


def nombre_en_aviso(texto) -> str:
    """El nombre de una meta o de un fijo dentro de un aviso: lo escribe la persona, así que sin saltos ni caracteres de control y acotado."""
    limpio = "".join(c if c.isprintable() else " " for c in str(texto or ""))
    return " ".join(limpio.split())[:60]


def avisar(cursor: sqlite3.Cursor, tipo: str, clave: str, titulo: str, texto: str) -> bool:
    """Guarda un aviso para la persona. Un mismo hecho (misma `clave`) se avisa una sola vez, aunque el proceso se repita."""
    cursor.execute(
        "INSERT OR IGNORE INTO notificaciones (tipo, clave, titulo, texto, creada_en) VALUES (?, ?, ?, ?, ?)",
        (tipo, clave, titulo, texto, ahora_local().strftime("%Y-%m-%d %H:%M:%S")),
    )
    nuevo = cursor.rowcount == 1
    if nuevo:   # la bandeja no crece sin fin: se queda con los últimos
        cursor.execute("DELETE FROM notificaciones WHERE id NOT IN (SELECT id FROM notificaciones ORDER BY id DESC LIMIT ?)", (MAX_AVISOS_GUARDADOS,))
    return nuevo


def cerrar_meta_si_cumplida(cursor: sqlite3.Cursor, apartado_id: int, fecha: str) -> bool:
    """Si la meta (con objetivo) ya llegó a él, sin importar cómo: avisa y quita los fijos que le aportaban (los movimientos ya hechos se conservan).
    Una meta libre, sin objetivo, no se cumple nunca."""
    meta = cursor.execute("SELECT nombre, meta_monto, monto_actual FROM apartados WHERE id = ?", (apartado_id,)).fetchone()
    if meta is None or meta["meta_monto"] is None or a_centavos(meta["monto_actual"]) < a_centavos(meta["meta_monto"]):
        return False
    fijos = cursor.execute("SELECT id, descripcion FROM recurrentes WHERE apartado_id = ?", (apartado_id,)).fetchall()
    for fijo in fijos:
        cursor.execute("DELETE FROM recurrentes WHERE id = ?", (fijo["id"],))
    # Las tarjetas del presupuesto ligadas a esa meta ya no tienen fijo que aporte: se sueltan (si no, la siguiente exportación recrearía un fijo ligado a una meta cumplida)
    cursor.execute("UPDATE presupuesto_tarjetas SET apartado_id = NULL WHERE apartado_id = ?", (apartado_id,))
    nombre = nombre_en_aviso(meta["nombre"])
    texto = f"Completaste tu meta «{nombre}»: llegaste a {pesos_en_mensaje(float(meta['meta_monto']))}. ¡Felicidades!"
    if fijos:
        quitados = ", ".join(f"«{nombre_en_aviso(f['descripcion'])}»" for f in fijos)
        texto += f" Quité {'el gasto fijo' if len(fijos) == 1 else 'los gastos fijos'} {quitados} que le aportaba{'' if len(fijos) == 1 else 'n'}; lo ya aportado se queda."
    avisar(cursor, "meta_cumplida", f"meta_cumplida:{apartado_id}:{fecha}", "¡Meta cumplida!", texto)
    return True


def meta_cumplida(cursor: sqlite3.Cursor, apartado_id: int) -> bool:
    """True si la meta tiene objetivo y su saldo ya lo alcanzó. Una meta libre, sin objetivo, no se cumple nunca."""
    meta = cursor.execute("SELECT meta_monto, monto_actual FROM apartados WHERE id = ?", (apartado_id,)).fetchone()
    return bool(meta) and meta["meta_monto"] is not None and a_centavos(meta["monto_actual"]) >= a_centavos(meta["meta_monto"])


def historial_de_meta_queda_sin_negativos(cursor: sqlite3.Cursor, apartado_id: int, excluir_movimiento_id: int) -> bool:
    """Si, al quitar un movimiento de la meta, su saldo sigue sin bajar de cero en NINGUNA fecha (un depósito que ya tuvo un retiro después dejaba la
    historia en negativo aunque el saldo de hoy alcanzara). El saldo de apertura es lo que la meta guarda sin movimiento que lo respalde."""
    meta = cursor.execute("SELECT monto_actual FROM apartados WHERE id = ?", (apartado_id,)).fetchone()
    if meta is None:
        return False
    movs = cursor.execute("SELECT id, tipo, monto FROM transacciones WHERE apartado_id = ? ORDER BY fecha, id", (apartado_id,)).fetchall()
    efecto = lambda m: a_centavos(m["monto"]) * (1 if m["tipo"] == 'gasto' else -1)
    acumulado = a_centavos(meta["monto_actual"]) - sum(efecto(m) for m in movs)   # apertura
    for m in movs:
        if m["id"] == excluir_movimiento_id:
            continue
        acumulado += efecto(m)
        if acumulado < 0:
            return False
    return True


def sincronizar_meta_de_tarjeta(cursor: sqlite3.Cursor, tarjeta_id: int, apartado_id: Optional[int], incluir_tarjeta: bool = True) -> int:
    """Mantiene ligados a la MISMA meta la tarjeta del presupuesto y los gastos fijos que salen de ella. «Exportar presupuesto a Fijos» toma la meta
    de la tarjeta: si el fijo la tenía y la tarjeta no, el siguiente cargo entraba como gasto y el fondo se quedaba corto. Una compra a meses no aporta
    a una meta (regla de Fijos): esa tarjeta no se toca. Devuelve cuántos fijos se actualizaron."""
    tarjeta = cursor.execute("SELECT tipo FROM presupuesto_tarjetas WHERE id = ?", (tarjeta_id,)).fetchone()
    if tarjeta is None or (apartado_id is not None and tarjeta["tipo"] == 'msi'):
        return 0
    if apartado_id is not None and meta_cumplida(cursor, apartado_id):
        # Los fijos ligados a una meta cumplida se borran en su siguiente cargo: nunca se liga uno nuevo a una (misma regla que en Fijos)
        raise ValueError("Esa meta ya está cumplida: una tarjeta o un gasto fijo no pueden seguir aportándole.")
    if incluir_tarjeta:
        cursor.execute("UPDATE presupuesto_tarjetas SET apartado_id = ? WHERE id = ?", (apartado_id, tarjeta_id))
    return cursor.execute(
        "UPDATE recurrentes SET apartado_id = ? WHERE presupuesto_tarjeta_id = ? AND tipo = 'gasto' AND total_cuotas IS NULL",
        (apartado_id, tarjeta_id)).rowcount


def materializar_recurrentes(conn: sqlite3.Connection, hoy: date) -> int:
    """
    Inserta en `transacciones` las ocurrencias de recurrentes cuya fecha ya llegó.
    Nunca inserta fechas futuras. Devuelve cuántas transacciones creó.

    Un fijo que aporta a una meta cuida a la persona: sin saldo ese día el aporte se omite (con aviso, y el ciclo avanza), la última
    aportación se recorta a lo que falta para el objetivo y, al cumplirse la meta, el fijo se quita. Se procesan primero los ingresos,
    luego los gastos normales y al final los aportes a metas: el ahorro usa lo que sobra después de lo que ya se debía pagar.
    """
    cursor = conn.cursor()
    filas = cursor.execute(
        "SELECT * FROM recurrentes WHERE activo = 1 AND proxima_fecha <= ? "
        "ORDER BY CASE WHEN tipo = 'ingreso' THEN 0 WHEN apartado_id IS NULL THEN 1 ELSE 2 END, id", (hoy.isoformat(),)
    ).fetchall()
    insertadas = 0
    for fila in filas:
        if cursor.execute("SELECT 1 FROM recurrentes WHERE id = ?", (fila["id"],)).fetchone() is None:
            continue   # se quitó en esta misma pasada (su meta se cumplió con otro fijo)
        total = fila["total_cuotas"]
        monto = float(fila["monto"])
        generadas = int(fila["cuotas_generadas"])
        prox = date.fromisoformat(fila["proxima_fecha"])
        dia = fila["dia"]
        apartado_id = fila["apartado_id"] if "apartado_id" in fila.keys() else None
        activo = 1
        quitado = False

        while prox <= hoy and (total is None or generadas < total):
            # Prevenir transacciones duplicadas para el mismo recurrente en la misma fecha
            ya_existe = cursor.execute(
                "SELECT 1 FROM transacciones WHERE recurrente_id = ? AND fecha = ?",
                (fila["id"], prox.isoformat())
            ).fetchone()
            if ya_existe:
                generadas += 1
                prox = siguiente_fecha(prox, fila["frecuencia"], dia)
                continue

            if total is not None:
                n = generadas + 1
                if n == total and fila["monto_total"] is not None:
                    monto_cuota = round(float(fila["monto_total"]) - monto * (total - 1), 2)
                else:
                    monto_cuota = monto
                descripcion = f"{fila['descripcion']} ({n}/{total})"
            else:
                monto_cuota = monto
                descripcion = fila["descripcion"]
            aporte_a_meta = bool(apartado_id) and fila["tipo"] == 'gasto' and total is None
            if aporte_a_meta:
                meta = cursor.execute("SELECT nombre, meta_monto, monto_actual FROM apartados WHERE id = ?", (apartado_id,)).fetchone()
                if meta is not None and meta["meta_monto"] is not None:
                    faltante = a_centavos(meta["meta_monto"]) - a_centavos(meta["monto_actual"])
                    if faltante <= 0:   # la meta ya estaba cumplida (p. ej. por un depósito a mano): este fijo ya no tiene a qué aportar
                        quitado = cerrar_meta_si_cumplida(cursor, apartado_id, prox.isoformat())
                        break
                    monto_cuota = min(monto_cuota, faltante / 100)   # la última aportación solo completa lo que falta
                try:
                    validar_saldo_disponible_fecha(cursor, prox.isoformat(), monto_cuota, 'gasto')
                except ValueError:
                    nombre_meta = nombre_en_aviso(meta["nombre"] if meta is not None else "")
                    avisar(cursor, "aporte_omitido", f"aporte_omitido:{fila['id']}:{prox.isoformat()}", "No pude aportar a tu meta",
                           f"El {fecha_corta(prox.isoformat())} no había saldo para aportar {pesos_en_mensaje(monto_cuota)} a «{nombre_meta}» "
                           f"desde «{nombre_en_aviso(fila['descripcion'])}». Omití ese aporte; puedes depositarlo a mano cuando tengas saldo.")
                    generadas += 1
                    prox = siguiente_fecha(prox, fila["frecuencia"], dia)
                    continue
            # Inserción blindada con manejo de concurrencia e índice único
            try:
                cursor.execute(
                    """
                    INSERT INTO transacciones (fecha, monto, tipo, categoria_id, descripcion, recurrente_id, apartado_id, rubro)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (prox.isoformat(), a_centavos(monto_cuota), fila["tipo"], fila["categoria_id"], descripcion, fila["id"], apartado_id,
                     clase_movimiento(fila["tipo"], apartado_id, fila["id"], total is not None))
                )
                if apartado_id and fila["tipo"] == 'gasto':
                    cursor.execute(
                        "UPDATE apartados SET monto_actual = monto_actual + ? WHERE id = ?",
                        (a_centavos(monto_cuota), apartado_id)
                    )
                generadas += 1
                insertadas += 1
            except sqlite3.IntegrityError:
                # Ya fue insertado por otra conexión concurrente
                generadas += 1
                prox = siguiente_fecha(prox, fila["frecuencia"], dia)
                continue

            if aporte_a_meta and cerrar_meta_si_cumplida(cursor, apartado_id, prox.isoformat()):
                quitado = True
                break
            prox = siguiente_fecha(prox, fila["frecuencia"], dia)

        if quitado:
            continue   # el fijo ya no existe
        if total is not None and generadas >= total:
            activo = 0
        cursor.execute(
            "UPDATE recurrentes SET proxima_fecha = ?, cuotas_generadas = ?, activo = ? WHERE id = ?",
            (prox.isoformat(), generadas, activo, fila["id"])
        )
    conn.commit()
    return insertadas


def saltar_recurrente_core(
    cursor: sqlite3.Cursor,
    recurrente_id: int,
    contabilizar_cuota: bool = False,
    hoy: Optional[date] = None
) -> dict:
    """
    Avanza la próxima fecha de un recurrente al siguiente ciclo sin generar movimiento en transacciones.
    Para compras a meses (MSI):
      - contabilizar_cuota=True: incrementa cuotas_generadas (computa como pagada por fuera) y desactiva si se alcanza el total.
      - contabilizar_cuota=False: solo aplaza la fecha manteniendo las cuotas generadas intactas.
    """
    hoy_ref = hoy or ahora_local().date()
    fila = cursor.execute("SELECT * FROM recurrentes WHERE id = ?", (recurrente_id,)).fetchone()
    if not fila:
        raise ValueError("El gasto o ingreso recurrente no existe.")
    if not fila["activo"]:
        raise ValueError("No se puede saltar el pago de un recurrente inactivo o pausado.")

    prox_actual = date.fromisoformat(fila["proxima_fecha"])
    frecuencia = fila["frecuencia"]
    dia = fila["dia"]
    total_cuotas = fila["total_cuotas"]
    cuotas_generadas = int(fila["cuotas_generadas"] or 0)

    nueva_fecha = siguiente_fecha(prox_actual, frecuencia, dia)
    while nueva_fecha <= hoy_ref:
        nueva_fecha = siguiente_fecha(nueva_fecha, frecuencia, dia)

    activo = 1
    if total_cuotas is not None:
        if contabilizar_cuota:
            cuotas_generadas += 1
            if cuotas_generadas >= total_cuotas:
                activo = 0
        else:
            activo = 1
    else:
        activo = 1

    cursor.execute(
        "UPDATE recurrentes SET proxima_fecha = ?, cuotas_generadas = ?, activo = ? WHERE id = ?",
        (nueva_fecha.isoformat(), cuotas_generadas, activo, recurrente_id)
    )

    return {
        "id": recurrente_id,
        "descripcion": fila["descripcion"],
        "fecha_anterior": prox_actual.isoformat(),
        "nueva_proxima_fecha": nueva_fecha.isoformat(),
        "cuotas_generadas": cuotas_generadas,
        "total_cuotas": total_cuotas,
        "activo": bool(activo),
        "es_msi": total_cuotas is not None,
        "cuota_contabilizada": bool(contabilizar_cuota if total_cuotas is not None else False)
    }


def deuda_pendiente(fila) -> float:
    """Saldo MSI pendiente de un recurrente. 0 si no es MSI o ya terminó."""
    total = fila["total_cuotas"]
    if total is None or fila["monto_total"] is None:
        return 0.0
    generadas = int(fila["cuotas_generadas"])
    if generadas >= total:
        return 0.0
    return max(0.0, round(float(fila["monto_total"]) - float(fila["monto"]) * generadas, 2))


def cuota_msi(monto_total: float, meses: int) -> float:
    """Cuota mensual de una compra a meses, a centavos. La última cuota absorbe el redondeo (ver materializar_recurrentes)."""
    return round(monto_total / meses, 2)


def validar_compra_msi(monto_total: float, meses: int) -> None:
    """La compra debe poder repartirse en cuotas de al menos un centavo, y la última (que absorbe el redondeo) también.
    Con importes mínimos la cuota redondeada se pasa del total: la última sale en cero o negativa y se guardaría
    como un gasto negativo. Se calcula en centavos enteros, igual que materializar_recurrentes."""
    total_c = a_centavos(monto_total)
    cuota_c = a_centavos(cuota_msi(monto_total, meses))
    if cuota_c < 1 or total_c - cuota_c * (meses - 1) < 1:
        raise ValueError(f"La compra es demasiado pequeña para repartirla en {meses} meses: cada cuota debe ser de al menos $0.01.")


def mensualizar(monto: float, frecuencia: str) -> float:
    """Equivalente mensual de un monto periódico."""
    if frecuencia == 'quincenal':
        return float(monto) * 2
    if frecuencia == 'semanal':
        return round(float(monto) * 52 / 12, 2)
    if frecuencia == 'mensual':
        return float(monto)
    # La base solo admite semanal, quincenal y mensual (CHECK); cualquier otro valor es un error de código
    raise ValueError(f"Frecuencia desconocida: {frecuencia}")


def precio_en_moneda_de_la_posicion(precio: Optional[float], moneda_mercado: Optional[str], moneda_posicion: Optional[str],
                                   tasa_usd_mxn: float, tasa_usd_eur: Optional[float] = None) -> Optional[float]:
    """El precio de mercado expresado en la moneda de la posición. El precio promedio y el actual de una posición viven en SU moneda:
    si el mercado cotiza en otra (VOO en USD guardado en pesos) se convierte, en vez de cambiar la moneda y dejar el costo en la anterior.
    None si no hay precio o alguna de las dos monedas no está soportada: ese precio no se usa."""
    if precio is None or precio <= 0:
        return None
    origen, destino = (moneda_mercado or "").upper(), (moneda_posicion or "").upper()
    if origen not in MONEDAS_SOPORTADAS or destino not in MONEDAS_SOPORTADAS:
        return None
    if origen == destino:
        return precio
    try:
        convertido = round(convertir(precio, origen, destino, tasa_usd_mxn, tasa_usd_eur), 4)
    except ValueError:
        return None
    return convertido if convertido > 0 else None


def convertir_frecuencias(monto: float, frecuencia_origen: str) -> Dict[str, float]:
    """Calcula el equivalente mensual, quincenal y semanal de un monto dado."""
    mensual = mensualizar(monto, frecuencia_origen)
    return {
        "mensual": round(mensual, 2),
        "quincenal": round(mensual / 2, 2),
        "semanal": round(mensual * 12 / 52, 2)
    }


def convertir_de_mensual(monto_mensual: float, frecuencia_destino: str) -> float:
    """Convierte un monto mensualizado a la frecuencia solicitada."""
    m = float(monto_mensual)
    if frecuencia_destino == 'mensual':
        return round(m, 2)
    if frecuencia_destino == 'quincenal':
        return round(m / 2, 2)
    if frecuencia_destino == 'semanal':
        return round(m * 12 / 52, 2)
    raise ValueError(f"Frecuencia desconocida: {frecuencia_destino}")


def generar_subperiodos_default(frecuencia: str, subdivision_tipo: str) -> list:
    """Genera la lista por defecto de sub-periodos según el tipo y frecuencia base."""
    if subdivision_tipo == 'quincenas':
        return [
            {"id": "q1", "nombre": "Quincena 1", "porcentaje": 50.0},
            {"id": "q2", "nombre": "Quincena 2", "porcentaje": 50.0}
        ]
    if subdivision_tipo == 'semanas':
        if frecuencia == 'quincenal':
            return [
                {"id": "s1", "nombre": "Semana 1", "porcentaje": 50.0},
                {"id": "s2", "nombre": "Semana 2", "porcentaje": 50.0}
            ]
        return [
            {"id": "s1", "nombre": "Semana 1", "porcentaje": 25.0},
            {"id": "s2", "nombre": "Semana 2", "porcentaje": 25.0},
            {"id": "s3", "nombre": "Semana 3", "porcentaje": 25.0},
            {"id": "s4", "nombre": "Semana 4", "porcentaje": 25.0}
        ]
    return []


def repartir_en_centavos(monto_total: float, porcentajes: list) -> list:
    """Reparte un monto según porcentajes. Si suman 100, los montos suman exactamente el total:
    se trabaja en centavos enteros y los sobrantes van a los residuos mayores (ningún centavo se pierde)."""
    centavos = int((Decimal(str(monto_total)) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    pesos = [Decimal(str(p)) for p in porcentajes]
    if not pesos:
        return []
    if abs(sum(pesos) - 100) > Decimal("0.01"):
        return [float((Decimal(centavos) * p / 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP) / 100) for p in pesos]
    exactos = [Decimal(centavos) * p / sum(pesos) for p in pesos]
    base = [int(e) for e in exactos]
    sobrante = centavos - sum(base)
    for i in sorted(range(len(pesos)), key=lambda i: exactos[i] - base[i], reverse=True)[:sobrante]:
        base[i] += 1
    return [c / 100 for c in base]


def calcular_distribucion_subperiodos(monto_total: float, subperiodos: list) -> list:
    """Calcula el monto asignado a cada sub-periodo en base a su porcentaje."""
    res = []
    pcts = [float(sp.get("porcentaje", 0.0)) for sp in subperiodos]
    montos = repartir_en_centavos(monto_total, pcts)
    for sp, pct, monto_sp in zip(subperiodos, pcts, montos):
        res.append({
            "id": sp.get("id"),
            "nombre": sp.get("nombre"),
            "porcentaje": pct,
            "monto": monto_sp
        })
    return res


def calcular_distribucion_tarjeta_asimetrica(
    monto_total: float,
    subperiodos_config: list,
    distribucion_custom_json: Optional[Union[str, list]] = None
) -> list:
    """Calcula la distribución de una tarjeta respetando asignaciones asimétricas si existen."""
    import json
    if distribucion_custom_json:
        try:
            custom = json.loads(distribucion_custom_json) if isinstance(distribucion_custom_json, str) else [dict(x) for x in distribucion_custom_json]
            if isinstance(custom, list) and len(custom) > 0:
                if subperiodos_config and len(custom) == len(subperiodos_config):
                    for idx, sp_cfg in enumerate(subperiodos_config):
                        custom[idx]["id"] = sp_cfg.get("id", custom[idx].get("id"))
                        custom[idx]["nombre"] = sp_cfg.get("nombre", custom[idx].get("nombre"))
                total = float(monto_total)
                suma_montos = sum(float(sp.get("monto", 0.0)) for sp in custom)
                if round(suma_montos, 2) != round(total, 2):
                    if all(sp.get("porcentaje") is not None for sp in custom):
                        montos = repartir_en_centavos(total, [float(sp["porcentaje"]) for sp in custom])
                        for sp, m in zip(custom, montos):
                            sp["monto"] = m
                    elif suma_montos > 0:
                        ratios = [float(sp.get("monto", 0.0)) / suma_montos for sp in custom]
                        montos = repartir_en_centavos(total, [r * 100.0 for r in ratios])
                        for sp, r, m in zip(custom, ratios, montos):
                            sp["monto"] = m
                            sp["porcentaje"] = round(r * 100.0, 1)
                    else:
                        for sp in custom:
                            if sp.get("porcentaje") is not None:
                                sp["monto"] = repartir_en_centavos(total, [float(sp["porcentaje"])])[0]
                for sp in custom:
                    if float(sp.get("monto", 0.0) or 0.0) <= 0:
                        sp["dia"] = None
                return custom
        except (ValueError, TypeError, KeyError, AttributeError):
            pass   # distribución guardada ilegible: se usa el reparto por defecto
    return calcular_distribucion_subperiodos(monto_total, subperiodos_config)


def validar_sustentabilidad_gasto_fijo(
    cursor: sqlite3.Cursor,
    tipo: str,
    monto: float,
    frecuencia: str,
    total_cuotas: Optional[int] = None,
    recurrente_id: Optional[int] = None
) -> None:
    """
    Regla 3.2: Sustentabilidad Exclusiva de Gastos Fijos vs. Remanente Temporal.
    1. Precondición: Prohibido registrar o activar gastos fijos sin al menos un ingreso fijo activo.
    2. Independencia de remanente: Un gasto fijo debe ser autosustentable con los ingresos fijos recurrentes.
    """
    if tipo == 'ingreso':
        return

    # 1. Precondición de Ingreso Fijo
    ingreso_fijo_count = cursor.execute(
        "SELECT COUNT(*) FROM recurrentes WHERE tipo = 'ingreso' AND activo = 1 AND total_cuotas IS NULL"
    ).fetchone()[0]
    if ingreso_fijo_count < 1:
        raise ValueError(
            "No es posible registrar un gasto fijo sin contar con al menos un ingreso fijo recurrente activo (ej. sueldo, pensión o nómina)."
        )

    # 2. Capacidad Fija = SUM(Ingresos Fijos) - [SUM(Gastos Fijos Previos) + SUM(Cuotas MSI)]
    recurrentes_activos = cursor.execute(
        "SELECT id, tipo, monto, frecuencia, total_cuotas, cuotas_generadas FROM recurrentes WHERE activo = 1"
    ).fetchall()

    ingresos_fijos_total = 0.0
    compromisos_previos_total = 0.0

    for r in recurrentes_activos:
        if recurrente_id is not None and r["id"] == recurrente_id:
            continue
        m = mensualizar(float(r["monto"]), r["frecuencia"])
        if r["tipo"] == 'ingreso' and r["total_cuotas"] is None:
            ingresos_fijos_total += m
        elif r["tipo"] == 'gasto':
            if r["total_cuotas"] is not None:
                if int(r["cuotas_generadas"]) < int(r["total_cuotas"]):
                    compromisos_previos_total += m
            else:
                compromisos_previos_total += m

    capacidad_fija = ingresos_fijos_total - compromisos_previos_total
    nuevo_compromiso_mensual = mensualizar(float(monto), frecuencia)

    # Tolerancia de un centavo por redondeo, comparada en centavos enteros (con flotantes, 5000.01 - 5000 da 0.0100000000002)
    if a_centavos(nuevo_compromiso_mensual) - a_centavos(capacidad_fija) > 1:
        raise ValueError(
            "No es posible registrar este compromiso como Gasto Fijo. Aunque cuentas con saldo disponible gracias al remanente de periodos pasados, tus ingresos fijos recurrentes no son suficientes para cubrirlo a largo plazo. Regístralo como un gasto normal puntual o incrementa tus ingresos fijos."
        )


def validar_capacidad_al_cambiar_ingreso(cursor: sqlite3.Cursor, ingreso_id: int, nuevo_monto: float, nueva_frecuencia: str) -> None:
    """Un ingreso fijo que cambia de monto o de frecuencia no puede dejar a los gastos fijos activos sin sustento.
    Mismo criterio que la edición de un ingreso en /api/recurrentes: la capacidad es lo que aportan los demás ingresos fijos
    más el nuevo monto; los compromisos son los gastos fijos activos y las cuotas de compras a meses que faltan."""
    gastos = cursor.execute(
        "SELECT monto, frecuencia, total_cuotas, cuotas_generadas FROM recurrentes WHERE tipo = 'gasto' AND activo = 1"
    ).fetchall()
    if not gastos:
        return
    otros = cursor.execute(
        "SELECT monto, frecuencia FROM recurrentes WHERE tipo = 'ingreso' AND activo = 1 AND total_cuotas IS NULL AND id != ?",
        (ingreso_id,)
    ).fetchall()
    capacidad = sum(mensualizar(float(o["monto"]), o["frecuencia"]) for o in otros) + mensualizar(float(nuevo_monto), nueva_frecuencia)
    compromisos = 0.0
    for g in gastos:
        if g["total_cuotas"] is not None and int(g["cuotas_generadas"] or 0) >= int(g["total_cuotas"]):
            continue
        compromisos += mensualizar(float(g["monto"]), g["frecuencia"])
    if a_centavos(compromisos) - a_centavos(capacidad) > 1:   # un centavo de tolerancia, en centavos enteros
        raise ValueError(
            "No es posible modificar este ingreso fijo porque los gastos fijos activos superarían la capacidad recurrente."
        )


def obtener_total_apartados(cursor: sqlite3.Cursor, hasta: Optional[str] = None) -> float:
    """Dinero que de verdad salió de la cuenta hacia las metas: depósitos menos retiros, tal como están
    registrados en los movimientos. No usa el saldo guardado de la meta (`monto_actual`): una meta con ahorro
    que nunca pasó por la cuenta (dinero propio, fuera de la app) no se resta al saldo que se puede gastar.
    Un retiro mayor que los depósitos da un total negativo: ese dinero sí llegó a la cuenta.
    Con `hasta` solo cuenta lo movido en esa fecha o antes: un depósito del 1 oct no resta de lo que había el 22 sep."""
    consulta = """
        SELECT COALESCE(SUM(CASE WHEN t.tipo = 'gasto' THEN t.monto ELSE -t.monto END) / 100.0, 0)
        FROM transacciones t JOIN apartados a ON a.id = t.apartado_id
    """
    parametros = ()
    if hasta is not None:
        consulta += " WHERE t.fecha <= ?"
        parametros = (hasta,)
    row = cursor.execute(consulta, parametros).fetchone()
    return float(row[0]) if row and row[0] is not None else 0.0


def balance_disponible_a_fecha(cursor: sqlite3.Cursor, fecha: str) -> float:
    """Dinero disponible a una fecha: ingresos menos gastos con fecha igual o anterior. Lo programado hacia
    adelante no cuenta, porque todavía no se ha recibido ni gastado."""
    fila = cursor.execute("""
        SELECT COALESCE(SUM(CASE WHEN tipo = 'ingreso' THEN monto ELSE -monto END) / 100.0, 0.0)
        FROM transacciones WHERE fecha <= ?
    """, (fecha,)).fetchone()
    return round(float(fila[0]), 2)


def validar_deposito_no_sobregira_despues(cursor: sqlite3.Cursor, fecha: str, monto: float) -> None:
    """Un depósito a una meta saca dinero de la cuenta desde hoy: no puede dejar el saldo en negativo en ninguna fecha posterior
    (un gasto ya registrado para la semana próxima se validó contra el saldo de esa fecha, que este depósito se llevaría).
    Lanza ValueError con la primera fecha en que no alcanzaría."""
    saldo = balance_disponible_a_fecha(cursor, fecha) - monto
    filas = cursor.execute("""
        SELECT fecha, SUM(CASE WHEN tipo = 'ingreso' THEN monto ELSE -monto END) / 100.0 AS delta
        FROM transacciones WHERE fecha > ? GROUP BY fecha ORDER BY fecha
    """, (fecha,)).fetchall()
    for f in filas:
        saldo += float(f["delta"])
        if saldo < -0.001:
            raise ValueError(
                f"No puedes guardar ese dinero: tu saldo quedaría en {pesos_en_mensaje(saldo)} el {fecha_corta(f['fecha'])} "
                f"por un gasto que ya tienes registrado para entonces."
            )


_MESES_ABREVIADOS = ("ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic")


def fecha_corta(iso: str) -> str:
    """'2026-11-03' -> '3 nov 2026'. Si no es una fecha ISO válida, se devuelve tal cual."""
    try:
        anio, mes, dia = iso.split("-")
        return f"{int(dia)} {_MESES_ABREVIADOS[int(mes) - 1]} {anio}"
    except (ValueError, IndexError):
        return iso


def pesos_en_mensaje(valor: float) -> str:
    """Importe para un mensaje, con el signo menos tipográfico pegado a la cifra: -49.0 -> '−$49.00 MXN'."""
    return f"−${abs(valor):,.2f} MXN" if valor < -0.004 else f"${abs(valor):,.2f} MXN"


def validar_saldo_disponible_fecha(
    cursor: sqlite3.Cursor,
    fecha: str,
    monto: float,
    tipo: str = 'gasto',
    transaccion_id: Optional[int] = None
) -> None:
    """
    Regla 3.3: Restricción Temporal de Fondos (No Gastar Antes de Cobrar / Sin Sobregiro).
    Invariante: Saldo Disponible Operativo(T) >= 0 para toda fecha T.
    Saldo Disponible Operativo(T) = Saldo en Cuenta (externo, hasta T) - dinero depositado en metas hasta T
    (`obtener_total_apartados` con fecha). Los depósitos y retiros de metas cuentan desde su fecha, no antes.
    """
    # Editar un movimiento existente se valida simulando la cronología completa sin él y con su versión nueva
    if transaccion_id is not None:
        validar_edicion_transaccion(cursor, transaccion_id, fecha, monto, tipo)
        return
    if tipo == 'ingreso':
        return

    # Saldo acumulado en cuenta a la fecha solicitada (solo transacciones externas: apartado_id IS NULL)
    query_base = """
        SELECT COALESCE(SUM(CASE WHEN tipo = 'ingreso' THEN monto ELSE -monto END) / 100.0, 0.0) AS saldo
        FROM transacciones
        WHERE fecha <= ? AND apartado_id IS NULL
    """
    params = [fecha]
    if transaccion_id is not None:
        query_base += " AND id != ?"
        params.append(transaccion_id)

    saldo_en_cuenta = float(cursor.execute(query_base, tuple(params)).fetchone()[0])
    total_apartados = obtener_total_apartados(cursor, hasta=fecha)
    saldo_operativo = saldo_en_cuenta - total_apartados

    if saldo_operativo - monto < -0.001:
        deficit = abs(saldo_operativo - monto)
        if total_apartados > 0 and (saldo_en_cuenta - monto >= -0.001):
            raise ValueError(
                f"Fondos insuficientes: este gasto de {pesos_en_mensaje(monto)} usaría dinero que tienes en tus metas. "
                f"El {fecha_corta(fecha)} tienes {pesos_en_mensaje(saldo_en_cuenta)} en la cuenta y {pesos_en_mensaje(total_apartados)} en metas, "
                f"así que solo puedes gastar {pesos_en_mensaje(max(saldo_operativo, 0.0))}. Baja el monto o retira de una meta."
            )
        else:
            raise ValueError(
                f"Fondos insuficientes: no alcanza para un gasto de {pesos_en_mensaje(monto)} el {fecha_corta(fecha)}: "
                f"tienes {pesos_en_mensaje(max(saldo_operativo, 0.0))} disponibles y te faltan {pesos_en_mensaje(deficit)}. "
                f"No puedes gastar antes de recibir tus ingresos, salvo que tengas saldo de periodos anteriores."
            )

    # Verificar fechas posteriores para asegurar que no se produzca sobregiro acumulativo
    query_post = """
        SELECT fecha, SUM(CASE WHEN tipo = 'ingreso' THEN monto ELSE -monto END) / 100.0 as delta
        FROM transacciones
        WHERE fecha > ?
    """
    params_post = [fecha]
    if transaccion_id is not None:
        query_post += " AND id != ?"
        params_post.append(transaccion_id)
    query_post += " GROUP BY fecha ORDER BY fecha ASC"

    filas_post = cursor.execute(query_post, tuple(params_post)).fetchall()
    saldo_corriente = saldo_operativo - monto
    for fp in filas_post:
        saldo_corriente += float(fp["delta"])
        if saldo_corriente < -0.001:
            deficit_post = abs(saldo_corriente)
            if total_apartados > 0:
                raise ValueError(
                    f"Fondos insuficientes: este gasto dejaría tu saldo en {pesos_en_mensaje(-deficit_post)} el {fecha_corta(fp['fecha'])} "
                    f"y comprometería dinero de tus metas."
                )
            else:
                raise ValueError(
                    f"Fondos insuficientes: este gasto dejaría tu saldo en {pesos_en_mensaje(-deficit_post)} el {fecha_corta(fp['fecha'])}."
                )


def validar_eliminacion_transaccion(cursor: sqlite3.Cursor, transaccion_id: int) -> None:
    """
    Protección Retroactiva de Ingresos:
    Invariante: un ingreso histórico no puede eliminarse si respalda gastos ejecutados posteriormente.
    Simula la deducción del ingreso para toda fecha t >= T_ingreso.
    Si provoca saldo operativo negativo en cualquier fecha t >= T_ingreso, lanza ValueError.
    """
    trans = cursor.execute("SELECT * FROM transacciones WHERE id = ?", (transaccion_id,)).fetchone()
    if not trans:
        return
    if trans["tipo"] != 'ingreso':
        return

    # Un retiro de meta también es dinero que entró a la cuenta: quitarlo se valida igual que un ingreso externo.
    # El saldo de cada fecha cuenta todos los movimientos hasta esa fecha, los de metas incluidos.
    t_ingreso = trans["fecha"]
    monto_ingreso = float(trans["monto"])

    row_prev = cursor.execute("""
        SELECT COALESCE(SUM(CASE WHEN tipo = 'ingreso' THEN monto ELSE -monto END) / 100.0, 0.0)
        FROM transacciones
        WHERE fecha < ? AND id != ?
    """, (t_ingreso, transaccion_id)).fetchone()
    saldo_corriente = float(row_prev[0])

    filas = cursor.execute("""
        SELECT fecha, SUM(CASE WHEN tipo = 'ingreso' THEN monto ELSE -monto END) / 100.0 as delta
        FROM transacciones
        WHERE fecha >= ? AND id != ?
        GROUP BY fecha
        ORDER BY fecha ASC
    """, (t_ingreso, transaccion_id)).fetchall()

    deltas_por_fecha = {row["fecha"]: float(row["delta"]) for row in filas}
    if t_ingreso not in deltas_por_fecha:
        deltas_por_fecha[t_ingreso] = 0.0

    for f in sorted(deltas_por_fecha.keys()):
        saldo_corriente += deltas_por_fecha[f]
        if saldo_corriente < -0.001:
            deficit = abs(saldo_corriente)
            raise ValueError(
                f"No es posible eliminar este ingreso de {pesos_en_mensaje(monto_ingreso)} del {fecha_corta(t_ingreso)}: "
                f"respalda gastos que ya hiciste. Si lo eliminas, tu saldo quedaría en {pesos_en_mensaje(-deficit)} "
                f"el {fecha_corta(f)}."
            )


def validar_edicion_transaccion(
    cursor: sqlite3.Cursor,
    transaccion_id: int,
    nueva_fecha: str,
    nuevo_monto: float,
    nuevo_tipo: str
) -> None:
    """
    Protección Retroactiva de Ingresos y de Saldo:
    Invariante: si se reduce el monto de un ingreso, se posterga su fecha o se cambia a gasto,
    simula la cronología resultante. Si genera déficit en cualquier fecha t, lanza ValueError.
    Una edición solo se bloquea si deja el saldo más bajo que antes en una fecha donde queda negativo: bajar un
    gasto, posponerlo, subir un ingreso o corregir su descripción nunca se bloquea, aunque el saldo ya viniera
    negativo de datos anteriores (por ejemplo, un fijo que se cargó antes del cobro).
    """
    trans = cursor.execute("SELECT * FROM transacciones WHERE id = ?", (transaccion_id,)).fetchone()
    if not trans:
        return

    if "apartado_id" in trans.keys() and trans["apartado_id"] is not None:
        raise ValueError("No puedes modificar un movimiento vinculado a un apartado de ahorro. Utiliza la sección Metas / Apartados.")

    tipo_orig = trans["tipo"]
    fecha_orig = trans["fecha"]

    solo_gasto = tipo_orig != 'ingreso' and nuevo_tipo != 'ingreso'
    s_ant = float(trans["monto"]) if tipo_orig == 'ingreso' else -float(trans["monto"])
    s_nue = float(nuevo_monto) if nuevo_tipo == 'ingreso' else -float(nuevo_monto)

    def cambio_en(f: str) -> float:
        """Cuánto cambia el saldo acumulado a la fecha f por esta edición (negativo = lo empeora)."""
        return (s_nue if f >= nueva_fecha else 0.0) - (s_ant if f >= fecha_orig else 0.0)

    # El cambio es constante entre las dos fechas y después de ellas: basta mirarlo en ambas
    if cambio_en(fecha_orig) >= -0.001 and cambio_en(nueva_fecha) >= -0.001:
        return

    t_min = min(fecha_orig, nueva_fecha)

    row_prev = cursor.execute("""
        SELECT COALESCE(SUM(CASE WHEN tipo = 'ingreso' THEN monto ELSE -monto END) / 100.0, 0.0)
        FROM transacciones
        WHERE fecha < ? AND id != ?
    """, (t_min, transaccion_id)).fetchone()
    saldo_corriente = float(row_prev[0])

    filas = cursor.execute("""
        SELECT fecha, SUM(CASE WHEN tipo = 'ingreso' THEN monto ELSE -monto END) / 100.0 as delta
        FROM transacciones
        WHERE fecha >= ? AND id != ?
        GROUP BY fecha
        ORDER BY fecha ASC
    """, (t_min, transaccion_id)).fetchall()

    deltas_por_fecha = {row["fecha"]: float(row["delta"]) for row in filas}

    delta_nuevo = nuevo_monto if nuevo_tipo == 'ingreso' else -nuevo_monto
    deltas_por_fecha[nueva_fecha] = deltas_por_fecha.get(nueva_fecha, 0.0) + delta_nuevo
    if fecha_orig not in deltas_por_fecha:
        deltas_por_fecha[fecha_orig] = 0.0

    for f in sorted(deltas_por_fecha.keys()):
        saldo_corriente += deltas_por_fecha[f]
        if saldo_corriente < -0.001 and cambio_en(f) < -0.001:   # negativo por esta edición, no por datos anteriores
            deficit = abs(saldo_corriente)
            if solo_gasto:
                raise ValueError(
                    f"Fondos insuficientes: este cambio dejaría tu saldo en {pesos_en_mensaje(-deficit)} el {fecha_corta(f)}. "
                    f"No puedes gastar antes de recibir tus ingresos, salvo que tengas saldo de periodos anteriores."
                )
            raise ValueError(
                f"No es posible modificar este ingreso: respalda gastos que ya hiciste. "
                f"Con el cambio, tu saldo quedaría en {pesos_en_mensaje(-deficit)} el {fecha_corta(f)}."
            )


def _safe_date(year: int, month: int, day: int) -> date:
    max_day = calendar.monthrange(year, month)[1]
    return date(year, month, min(day, max_day))


def obtener_ventana_corte_fecha(
    cursor: sqlite3.Cursor,
    fecha_str: str,
    transaccion_id: Optional[int] = None
) -> dict:
    """
    Regla 3.1: Esquema de Períodos de Pago Personalizados & Delimitación de Ventana Activa.
    Calcula los cortes de pago [D1, D2 - 1] para la fecha dada y determina la capacidad de la ventana.
    """
    f_target = date.fromisoformat(fecha_str)

    # Esta función solo lee: la nómina del presupuesto se sincroniza al guardar su configuración
    # (PUT /api/presupuesto/config). Reescribirla aquí pisaba, sin avisar, lo editado desde Fijos.
    cfg = cursor.execute("SELECT * FROM presupuesto_config WHERE id = 1").fetchone()
    cfg_ingreso = float(cfg["ingreso_base"]) if cfg and "ingreso_base" in cfg.keys() and cfg["ingreso_base"] else 0.0
    cfg_frecuencia = (cfg["frecuencia"] if cfg and "frecuencia" in cfg.keys() and cfg["frecuencia"] else "mensual")
    cfg_dia = int(cfg["dia_pago"]) if cfg and "dia_pago" in cfg.keys() and cfg["dia_pago"] is not None else None

    # Obtener ingresos fijos activos para deducir fechas de corte
    ingresos = cursor.execute("""
        SELECT dia, monto, frecuencia, proxima_fecha FROM recurrentes
        WHERE tipo = 'ingreso' AND activo = 1 AND total_cuotas IS NULL
        ORDER BY dia ASC
    """).fetchall()

    if not ingresos:
        if cfg_ingreso > 0:
            d_base = cfg_dia if cfg_dia is not None else (15 if cfg_frecuencia == 'quincenal' else 1)
            if cfg_frecuencia == 'quincenal':
                if d_base == 15 or d_base >= 28:
                    dias_corte = {15, 30}
                elif d_base == 1 or d_base == 16:
                    dias_corte = {1, 16}
                else:
                    dias_corte = {d_base, d_base + 15 if d_base <= 15 else d_base - 15}
            else:
                dias_corte = {d_base}
            dias_ordenados = sorted(list(dias_corte))

            cortes_previos = [d for d in dias_ordenados if _safe_date(f_target.year, f_target.month, d) <= f_target]
            if cortes_previos:
                d1_dia = cortes_previos[-1]
                idx = dias_ordenados.index(d1_dia)
                d_inicio = _safe_date(f_target.year, f_target.month, d1_dia)
                if idx + 1 < len(dias_ordenados):
                    d2_dia = dias_ordenados[idx + 1]
                    d_next = _safe_date(f_target.year, f_target.month, d2_dia)
                else:
                    d2_dia = dias_ordenados[0]
                    m_next = 1 if f_target.month == 12 else f_target.month + 1
                    y_next = f_target.year + 1 if f_target.month == 12 else f_target.year
                    d_next = _safe_date(y_next, m_next, d2_dia)
                d_fin = d_next - timedelta(days=1)
            else:
                d1_dia = dias_ordenados[-1]
                d2_dia = dias_ordenados[0]
                m_prev = 12 if f_target.month == 1 else f_target.month - 1
                y_prev = f_target.year - 1 if f_target.month == 1 else f_target.year
                d_inicio = _safe_date(y_prev, m_prev, d1_dia)
                d_next = _safe_date(f_target.year, f_target.month, d2_dia)
                d_fin = d_next - timedelta(days=1)

            ingreso_ventana = cfg_ingreso if cfg_frecuencia == 'quincenal' else cfg_ingreso / max(1, len(dias_ordenados))
        else:
            d_inicio = date(f_target.year, f_target.month, 1)
            max_d = calendar.monthrange(f_target.year, f_target.month)[1]
            d_fin = date(f_target.year, f_target.month, max_d)
            ingreso_ventana = 0.0
    else:
        # Mismo corte que el tablero (calcular_periodos): el periodo de cobro del ingreso principal que contiene
        # la fecha. El ingreso de la ventana son los cobros que caen dentro de ella.
        principal = _ingreso_principal(_recurrentes_vigentes(cursor.connection))
        if principal is not None:
            d_inicio, d_fin = periodo_de_cobro_que_contiene(principal, f_target)
            ingreso_ventana = sum(float(ing["monto"]) * _cobros_en_ventana(ing, d_inicio, d_fin) for ing in ingresos)
        else:
            # Hay ingresos activos pero ninguno puede marcar el corte (la API ya no deja ligar un ingreso fijo a una meta, así que solo
            # una base restaurada a mano llega aquí): se usa el mes natural y solo cuentan los cobros reales de la ventana
            d_inicio = date(f_target.year, f_target.month, 1)
            d_fin = date(f_target.year, f_target.month, calendar.monthrange(f_target.year, f_target.month)[1])
            ingreso_ventana = 0.0

    # Reconocer ingresos reales registrados en transacciones durante la ventana
    query_ingresos_reales = """
        SELECT COALESCE(SUM(monto), 0) / 100.0 FROM transacciones
        WHERE tipo = 'ingreso' AND fecha BETWEEN ? AND ?
    """
    params_ing = [d_inicio.isoformat(), d_fin.isoformat()]
    if transaccion_id is not None:
        query_ingresos_reales += " AND id != ?"
        params_ing.append(transaccion_id)
    ingresos_reales = float(cursor.execute(query_ingresos_reales, tuple(params_ing)).fetchone()[0])
    ingreso_ventana = max(ingreso_ventana, ingresos_reales)

    query_rem = """
        SELECT COALESCE(SUM(CASE WHEN tipo = 'ingreso' THEN monto ELSE -monto END) / 100.0, 0.0)
        FROM transacciones WHERE fecha < ?
    """
    params_rem = [d_inicio.isoformat()]
    if transaccion_id is not None:
        query_rem += " AND id != ?"
        params_rem.append(transaccion_id)
    remanente = cursor.execute(query_rem, tuple(params_rem)).fetchone()[0]

    remanente_disponible = max(0.0, float(remanente))
    capacidad_total = round(ingreso_ventana + remanente_disponible, 2)

    query_cargos = """
        SELECT COALESCE(SUM(monto), 0) / 100.0 FROM transacciones
        WHERE tipo = 'gasto' AND fecha BETWEEN ? AND ?
    """
    params_cargos = [d_inicio.isoformat(), d_fin.isoformat()]
    if transaccion_id is not None:
        query_cargos += " AND id != ?"
        params_cargos.append(transaccion_id)
    cargos = cursor.execute(query_cargos, tuple(params_cargos)).fetchone()[0]

    return {
        "inicio": d_inicio.isoformat(),
        "fin": d_fin.isoformat(),
        "ingreso_ventana": round(ingreso_ventana, 2),
        "remanente_disponible": round(remanente_disponible, 2),
        "capacidad_total": capacidad_total,
        "cargos_actuales": round(float(cargos), 2)
    }


def validar_limite_cargos_ventana(
    cursor: sqlite3.Cursor,
    fecha_str: str,
    monto: float,
    transaccion_id: Optional[int] = None
) -> None:
    """Valida que la suma de cargos en la ventana activa no exceda la capacidad asignada."""
    if transaccion_id is not None:
        # Permitir edición de transacciones existentes para homologar con la edición individual de presupuesto
        return

    v = obtener_ventana_corte_fecha(cursor, fecha_str, transaccion_id=transaccion_id)
    if v["capacidad_total"] > 0:
        # En centavos enteros: con flotantes, «4000 + 6000.01 - 10000» da 0.0100000000002 y el centavo de tolerancia a veces no se concedía
        if a_centavos(v["cargos_actuales"]) + a_centavos(monto) - a_centavos(v["capacidad_total"]) > 1:
            total_proyectado = v["cargos_actuales"] + monto
            raise ValueError(
                f"El presupuesto del período ({v['inicio']} al {v['fin']}) ha sido superado. "
                f"La capacidad total asignada es de ${v['capacidad_total']:,.2f} MXN y los compromisos acumulados alcanzarían ${total_proyectado:,.2f} MXN."
            )


def validar_comprometido_dentro_de_ingresos_fijos(conn: sqlite3.Connection, hoy: date, fecha_str: str, monto: float, excluir_movimiento_id: Optional[int] = None) -> None:
    """Un gasto registrado con fecha FUTURA dentro del periodo en curso se suma a lo ya comprometido (cargos programados y gastos con fecha futura): el total
    no puede superar los ingresos fijos de ese periodo (los ya recibidos más los que faltan). Solo aplica con un ingreso fijo y a fechas dentro del periodo
    en curso; las de otros periodos se validan cuando les toque. Al EDITAR un gasto se pasa su id en `excluir_movimiento_id` para no contarlo dos veces. Lanza ValueError."""
    fecha = date.fromisoformat(fecha_str[:10])
    if fecha <= hoy:
        return
    datos = calcular_periodos(conn, hoy, 1)
    if datos["ingreso_principal"] is None:
        return
    p = datos["periodos"][0]
    if fecha > date.fromisoformat(p["fin"]):
        return
    fijos_recibidos = conn.execute(
        "SELECT COALESCE(SUM(monto), 0) / 100.0 FROM transacciones WHERE tipo = 'ingreso' AND recurrente_id IS NOT NULL AND substr(fecha, 1, 10) BETWEEN ? AND ?",
        (p["inicio"], p["fin"])).fetchone()[0]
    ingresos_fijos_c = a_centavos(float(fijos_recibidos)) + a_centavos(p["ingresos"]["por_recibir"])
    programados_c = sum(a_centavos(e["monto"]) for e in p["eventos"] if e["fecha"] > hoy.isoformat())
    registrados_c = a_centavos(float(conn.execute(
        "SELECT COALESCE(SUM(monto), 0) / 100.0 FROM transacciones WHERE tipo = 'gasto' AND substr(fecha, 1, 10) > ? AND substr(fecha, 1, 10) <= ? AND id != ?",
        (hoy.isoformat(), p["fin"], excluir_movimiento_id if excluir_movimiento_id is not None else -1)).fetchone()[0]))
    comprometido_c = programados_c + registrados_c + a_centavos(monto)
    if comprometido_c - ingresos_fijos_c > 1:
        raise ValueError(
            f"Lo comprometido en este periodo ({p['inicio']} al {p['fin']}) llegaría a {pesos_en_mensaje(comprometido_c / 100.0)} con este gasto, "
            f"más que tus ingresos fijos del periodo ({pesos_en_mensaje(ingresos_fijos_c / 100.0)}). Es la regla que la app aplica a lo que se registra con fecha futura "
            "(no se compromete más de lo que entra en el periodo), aunque tengas efectivo guardado. Si ya lo vas a pagar, regístralo con la fecha de hoy; si no, "
            "registra el gasto cuando llegue su fecha.")


def _menciona(texto: str, claves: list) -> bool:
    """Si el texto nombra alguna clave como palabra: «nu» no está en «menú» ni «gas» en «gastos».
    Las claves de 5 letras o más también valen como inicio de palabra («invers» en «inversión»).
    Ignora mayúsculas, acentos y la «s» final del plural."""
    sin_acentos = unicodedata.normalize("NFD", texto.lower())
    palabras = re.findall(r"[a-z0-9ñ]+", "".join(c for c in sin_acentos if unicodedata.category(c) != "Mn"))
    for palabra in palabras:
        variantes = {palabra, palabra.rstrip("s")}
        for clave in claves:
            if clave in variantes or (len(clave) >= 5 and palabra.startswith(clave)):
                return True
    return False


def sugerir_icono_color(descripcion: str, categoria: str = "") -> tuple:
    """Sugiere icono SVG y token de color según nombre del concepto y categoría."""
    txt = f"{descripcion or ''} {categoria or ''}"
    if _menciona(txt, ["etf", "cet", "cetes", "bolsa", "invers", "rendimiento", "gbm", "fondo"]):
        return "trending-up", "emerald"
    if _menciona(txt, ["nu", "ahorro", "apartado", "meta", "reserva", "emergencia"]):
        return "shield", "purple"
    if _menciona(txt, ["dentista", "doctor", "salud", "medico", "farmacia", "seguro", "mama", "madre"]):
        return "heart", "rose"
    if _menciona(txt, ["comida", "despensa", "super", "restaurante", "alimento"]):
        return "shopping-bag", "amber"
    if _menciona(txt, ["gasolina", "transporte", "auto", "uber", "coche", "camion"]):
        return "wallet", "cyan"
    if _menciona(txt, ["renta", "vivienda", "casa", "depa", "hipoteca"]):
        return "home", "blue"
    if _menciona(txt, ["streaming", "netflix", "spotify", "ocio", "juego", "cine"]):
        return "smile", "purple"
    if _menciona(txt, ["msi", "meses", "tarjeta", "credito"]):
        return "credit-card", "amber"
    if _menciona(txt, ["luz", "agua", "internet", "cfe", "gas", "servicio", "telefono"]):
        return "home", "blue"
    if _menciona(txt, ["curso", "escuela", "educacion", "libro", "colegiatura"]):
        return "book", "cyan"
    return "wallet", "blue"


def detectar_fijos_recurrentes_core(cursor: sqlite3.Cursor, frecuencia_destino: str) -> dict:
    """Detecta nómina y gastos periódicos activos con desglose granular."""
    filas = cursor.execute("""
        SELECT r.*, c.nombre as categoria_nombre 
        FROM recurrentes r
        LEFT JOIN categorias c ON r.categoria_id = c.id
        WHERE r.activo = 1
    """).fetchall()
    ingreso_mensual = 0.0
    gasto_mensual = 0.0
    msi_mensual = 0.0
    items_ingreso = []
    items_gasto = []

    for r in filas:
        m = mensualizar(float(r["monto"]), r["frecuencia"])
        m_periodo = convertir_de_mensual(m, frecuencia_destino)
        es_msi = (r["total_cuotas"] is not None)
        icono, color = sugerir_icono_color(r["descripcion"], r["categoria_nombre"])

        item_data = {
            "id": r["id"],
            "descripcion": r["descripcion"],
            "tipo": r["tipo"],
            "es_msi": es_msi,
            "monto_original": float(r["monto"]),
            "frecuencia_original": r["frecuencia"],
            "monto_mensual": round(m, 2),
            "monto_periodo": round(m_periodo, 2),
            "cuotas_info": f"Mes {int(r['cuotas_generadas']) + 1}/{r['total_cuotas']}" if es_msi else None,
            "categoria_id": r["categoria_id"],
            "categoria_nombre": r["categoria_nombre"] or "General",
            "icono": "credit-card" if es_msi else icono,
            "color": "amber" if es_msi else color
        }

        if r["tipo"] == 'ingreso' and r["total_cuotas"] is None:
            ingreso_mensual += m
            items_ingreso.append(item_data)
        elif r["tipo"] == 'gasto':
            if es_msi:
                if int(r["cuotas_generadas"]) < int(r["total_cuotas"]):
                    msi_mensual += m
                    items_gasto.append(item_data)
            else:
                gasto_mensual += m
                items_gasto.append(item_data)

    return {
        "ingreso_fijo_periodo": convertir_de_mensual(ingreso_mensual, frecuencia_destino),
        "gasto_fijo_periodo": convertir_de_mensual(gasto_mensual, frecuencia_destino),
        "cuota_msi_periodo": convertir_de_mensual(msi_mensual, frecuencia_destino),
        "ingreso_fijo_mensual": round(ingreso_mensual, 2),
        "gasto_fijo_mensual": round(gasto_mensual, 2),
        "cuota_msi_mensual": round(msi_mensual, 2),
        "items_ingreso": items_ingreso,
        "items_gasto": items_gasto,
        "conteo_gastos": len(items_gasto)
    }


def sincronizar_fijos_presupuesto_core(
    cursor: sqlite3.Cursor,
    modo: str = "individual",
    recurrentes_ids: list = None,
    actualizar_ingreso: bool = True,
    reemplazar: bool = False
) -> None:
    """Aplica la sincronización de nómina y gastos periódicos a las tarjetas del presupuesto."""
    cfg = cursor.execute("SELECT ingreso_base, frecuencia FROM presupuesto_config WHERE id = 1").fetchone()
    frecuencia = cfg["frecuencia"] if cfg else "mensual"
    fijos = detectar_fijos_recurrentes_core(cursor, frecuencia)

    ingreso_importado = fijos["ingreso_fijo_periodo"]
    if actualizar_ingreso and ingreso_importado > 0:
        cursor.execute("""
            UPDATE presupuesto_config
            SET ingreso_base = ?, actualizado_en = CURRENT_TIMESTAMP
            WHERE id = 1
        """, (a_centavos(ingreso_importado),))
        ingreso_actual = ingreso_importado
    else:
        ingreso_actual = float(cfg["ingreso_base"]) if cfg else 0.0

    if reemplazar:
        cursor.execute("DELETE FROM presupuesto_tarjetas")
    else:
        if modo in ("individual", "categoria"):
            cursor.execute("""
                DELETE FROM presupuesto_tarjetas 
                WHERE notas = 'Importado de Fijos y MSI' 
                   OR notas = 'Cuotas mensuales activas'
                   OR (nombre LIKE '%Gastos Fijos%' AND (notas LIKE '%Fijos%' OR notas LIKE '%Renta, servicios%'))
                   OR (nombre LIKE '%Compras a Meses%' AND (notas LIKE '%MSI activas%' OR notas LIKE '%Cuotas%'))
            """)

    items_a_procesar = []
    for it in fijos.get("items_gasto", []):
        if recurrentes_ids is None or it["id"] in recurrentes_ids:
            items_a_procesar.append(it)

    if modo == "unificado":
        gasto_total = sum(it["monto_periodo"] for it in items_a_procesar if not it["es_msi"])
        msi_total = sum(it["monto_periodo"] for it in items_a_procesar if it["es_msi"])

        if gasto_total > 0:
            pct_gasto = round((gasto_total / ingreso_actual) * 100.0, 2) if ingreso_actual > 0 else 0.0
            existente = cursor.execute("SELECT id FROM presupuesto_tarjetas WHERE LOWER(nombre) = 'gastos fijos' LIMIT 1").fetchone()
            if existente:
                cursor.execute("""
                    UPDATE presupuesto_tarjetas
                    SET monto = ?, porcentaje = ?, notas = 'Importado de Fijos y MSI'
                    WHERE id = ?
                """, (a_centavos(gasto_total), pct_gasto, existente["id"]))
            else:
                cursor.execute("""
                    INSERT INTO presupuesto_tarjetas (nombre, icono, color, porcentaje, monto, notas, orden)
                    VALUES ('Gastos Fijos', 'home', 'blue', ?, ?, 'Renta, servicios y suscripciones fijas', 10)
                """, (pct_gasto, a_centavos(gasto_total)))

        if msi_total > 0:
            pct_msi = round((msi_total / ingreso_actual) * 100.0, 2) if ingreso_actual > 0 else 0.0
            existente_msi = cursor.execute("SELECT id FROM presupuesto_tarjetas WHERE LOWER(nombre) IN ('compras a meses (msi)', 'compras a meses') LIMIT 1").fetchone()
            if existente_msi:
                cursor.execute("""
                    UPDATE presupuesto_tarjetas
                    SET monto = ?, porcentaje = ?, notas = 'Cuotas mensuales activas'
                    WHERE id = ?
                """, (a_centavos(msi_total), pct_msi, existente_msi["id"]))
            else:
                cursor.execute("""
                    INSERT INTO presupuesto_tarjetas (nombre, icono, color, porcentaje, monto, notas, orden)
                    VALUES ('Compras a Meses (MSI)', 'credit-card', 'amber', ?, ?, 'Cuotas mensuales de MSI activas', 20)
                """, (pct_msi, a_centavos(msi_total)))

    elif modo == "categoria":
        grupos = {}
        for it in items_a_procesar:
            cat = it["categoria_nombre"] or "General"
            if cat not in grupos:
                grupos[cat] = {
                    "monto": 0.0,
                    "icono": it["icono"],
                    "color": it["color"],
                    "items": []
                }
            grupos[cat]["monto"] += it["monto_periodo"]
            grupos[cat]["items"].append(it["descripcion"])

        orden = 10
        for cat_nombre, info in grupos.items():
            monto_cat = round(info["monto"], 2)
            pct_cat = round((monto_cat / ingreso_actual) * 100.0, 2) if ingreso_actual > 0 else 0.0
            notas = ", ".join(info["items"][:3])
            existente = cursor.execute("SELECT id FROM presupuesto_tarjetas WHERE LOWER(nombre) = LOWER(?) LIMIT 1", (cat_nombre,)).fetchone()
            if existente:
                cursor.execute("""
                    UPDATE presupuesto_tarjetas
                    SET monto = ?, porcentaje = ?, notas = ?
                    WHERE id = ?
                """, (a_centavos(monto_cat), pct_cat, notas, existente["id"]))
            else:
                cursor.execute("""
                    INSERT INTO presupuesto_tarjetas (nombre, icono, color, porcentaje, monto, notas, orden)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                """, (cat_nombre, info["icono"], info["color"], pct_cat, a_centavos(monto_cat), notas, orden))
                orden += 10

    else:
        # Modo individual
        orden = 10
        for it in items_a_procesar:
            monto_item = round(it["monto_periodo"], 2)
            pct_item = round((monto_item / ingreso_actual) * 100.0, 2) if ingreso_actual > 0 else 0.0
            nombre_item = it["descripcion"]
            if it["es_msi"] and "msi" not in nombre_item.lower():
                nombre_item = f"{nombre_item} (MSI)"

            notas = it["cuotas_info"] if it["es_msi"] else it["categoria_nombre"]

            # Solo el mismo nombre: por subcadena, "Luz" se fundía con "Gasolina y luz" y "Netflix" con "Net"
            existente = cursor.execute("""
                SELECT id FROM presupuesto_tarjetas 
                WHERE LOWER(nombre) = LOWER(?) OR LOWER(nombre) = LOWER(?)
                LIMIT 1
            """, (nombre_item, it["descripcion"])).fetchone()

            if existente:
                cursor.execute("""
                    UPDATE presupuesto_tarjetas
                    SET monto = ?, porcentaje = ?, notas = COALESCE(NULLIF(notas, ''), ?)
                    WHERE id = ?
                """, (a_centavos(monto_item), pct_item, notas, existente["id"]))
            else:
                cursor.execute("""
                    INSERT INTO presupuesto_tarjetas (nombre, icono, color, porcentaje, monto, notas, orden)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                """, (nombre_item, it["icono"], it["color"], pct_item, a_centavos(monto_item), notas, orden))
                orden += 10

    if actualizar_ingreso and ingreso_importado > 0:
        cursor.execute("SELECT id, monto FROM presupuesto_tarjetas")
        for t in cursor.fetchall():
            m = float(t["monto"])
            pct = round((m / ingreso_actual) * 100.0, 2) if ingreso_actual > 0 else 0.0
            cursor.execute("UPDATE presupuesto_tarjetas SET porcentaje = ? WHERE id = ?", (pct, t["id"]))


def resolver_categoria_por_nombre(cursor: sqlite3.Cursor, texto: str, tipo: str = 'gasto') -> int:
    """Asigna la categoría idónea de acuerdo al nombre o descripción del gasto o ingreso."""
    filas = cursor.execute("SELECT id, nombre FROM categorias WHERE tipo = ?", (tipo,)).fetchall()
    if not filas:
        return 1
    t_lower = (texto or "").lower()
    for f in filas:
        if f["nombre"].lower() == t_lower:
            return f["id"]
    for f in filas:
        nom_cat = f["nombre"].lower()
        if nom_cat in t_lower or t_lower in nom_cat:
            return f["id"]
    if any(k in t_lower for k in ("etf", "etfs", "gbm", "bolsa", "cetes", "nu", "fondo", "inversion", "inversión")):
        for f in filas:
            if "inversion" in f["nombre"].lower() or "inversión" in f["nombre"].lower():
                return f["id"]
    if any(k in t_lower for k in ("nomina", "nómina", "sueldo", "salario")):
        for f in filas:
            if "nomina" in f["nombre"].lower() or "nómina" in f["nombre"].lower():
                return f["id"]
    if any(k in t_lower for k in ("salud", "dentista", "doctor", "farmacia", "medico", "médico")):
        for f in filas:
            if "salud" in f["nombre"].lower():
                return f["id"]
    if any(k in t_lower for k in ("transporte", "gasolina", "uber", "coche", "auto")):
        for f in filas:
            if "transporte" in f["nombre"].lower():
                return f["id"]
    if any(k in t_lower for k in ("comida", "despensa", "super", "súper", "restaurante")):
        for f in filas:
            if "comida" in f["nombre"].lower():
                return f["id"]
    if any(k in t_lower for k in ("servicio", "servicios", "renta", "madre", "luz", "agua", "internet")):
        for f in filas:
            if "servicio" in f["nombre"].lower() or "vivienda" in f["nombre"].lower():
                return f["id"]
    return filas[0]["id"]


def calcular_fecha_inicio_exportacion(
    inicio_cargos: str = 'natural',
    fecha_base_custom: Optional[date] = None,
    hoy: Optional[date] = None
) -> date:
    """
    Calcula la fecha de corte/inicio para la exportación de presupuesto a gastos fijos.
    Permite evitar cobros retroactivos de fechas ya pasadas en el mes:
      - 'natural': parte desde hoy.
      - 'siguiente_quincena': si hoy <= 15, arranca el día 16; si hoy > 15, arranca el día 1 del próximo mes.
      - 'proximo_mes': arranca el día 1 del próximo mes.
      - 'personalizada': utiliza fecha_base_custom.
    """
    hoy_d = hoy or ahora_local().date()
    if inicio_cargos == 'personalizada' and fecha_base_custom:
        return fecha_base_custom
    if fecha_base_custom and inicio_cargos not in ('siguiente_quincena', 'proximo_mes', 'natural'):
        return fecha_base_custom

    if inicio_cargos == 'proximo_mes':
        anio, mes = (hoy_d.year + 1, 1) if hoy_d.month == 12 else (hoy_d.year, hoy_d.month + 1)
        return date(anio, mes, 1)

    if inicio_cargos == 'siguiente_quincena':
        if hoy_d.day <= 15:
            return date(hoy_d.year, hoy_d.month, 16)
        anio, mes = (hoy_d.year + 1, 1) if hoy_d.month == 12 else (hoy_d.year, hoy_d.month + 1)
        return date(anio, mes, 1)

    return hoy_d


NOMINA_PRESUPUESTO = "Nómina Fija (Presupuesto)"

# Pagos por frecuencia del ingreso fijo: semanal 4 (semanas), quincenal 2 (quincenas), mensual 1.
UNIDADES_POR_FRECUENCIA = {'semanal': 4, 'quincenal': 2, 'mensual': 1}


def unidades_activas(frecuencia: str) -> int:
    return UNIDADES_POR_FRECUENCIA.get(frecuencia, 1)


def validar_dias_unidades(dias: dict) -> None:
    """dias: día de cobro por pago que se va a exportar ({orden: día}). Lanza ValueError si a alguno le falta
    la fecha o no van en orden creciente (cada pago después del anterior)."""
    ordenados = sorted(dias.items())
    if any(d is None for _, d in ordenados):
        raise ValueError("Define la fecha de cada pago que tiene tarjetas antes de exportar.")
    valores = [d for _, d in ordenados]
    if any(a >= b for a, b in zip(valores, valores[1:])):
        raise ValueError("Las fechas de pago deben ir en orden creciente: cada pago después del anterior.")


def _es_del_presupuesto(fila) -> bool:
    """Fijo que administra el presupuesto: ligado a una tarjeta o la nómina que él crea.
    Un fijo hecho a mano nunca se empareja con el presupuesto, aunque comparta nombre."""
    return fila["presupuesto_tarjeta_id"] is not None or fila["descripcion"] == NOMINA_PRESUPUESTO


def _origen_de_fijo(fila) -> str:
    """Qué es un fijo para quien lo ve borrarse: de una tarjeta del presupuesto, aporte a una meta,
    compra a meses o un fijo hecho a mano."""
    if _es_del_presupuesto(fila):
        return "presupuesto"
    if fila["apartado_id"] is not None:
        return "meta"
    if fila["total_cuotas"] is not None:
        return "msi"
    return "manual"


def _nota_de_fijo(fila) -> Optional[str]:
    """Dato que decide si borrarlo importa: una compra a meses con cuotas por pagar sigue siendo deuda."""
    if fila["total_cuotas"] is None:
        return None
    pagadas = int(fila["cuotas_generadas"] or 0)
    total = int(fila["total_cuotas"])
    return f"{pagadas} de {total} cuotas ya generadas" if pagadas < total else "ya liquidada"


def _sin_cargo_previo(cursor: sqlite3.Cursor, item: dict, recurrente_id: Optional[int] = None) -> date:
    """Primera fecha >= la propuesta sin un movimiento ya registrado de este cargo: el que generó el propio
    fijo (aunque se haya renombrado) o uno con el mismo nombre."""
    prox = item["proxima"]
    while cursor.execute(
        "SELECT 1 FROM transacciones WHERE fecha = ? AND tipo = ? AND (descripcion = ? OR recurrente_id = ?) LIMIT 1",
        (prox.isoformat(), item["tipo"], item["descripcion"], recurrente_id),
    ).fetchone():
        prox = siguiente_fecha(prox, item["frecuencia"], item["dia"])
    return prox


def exportar_presupuesto_a_fijos_core(
    cursor: sqlite3.Cursor,
    tarjetas_ids: list = None,
    incluir_ingreso: bool = True,
    fecha_base: date = None
) -> dict:
    """
    Reemplazo total. Se borran todos los fijos, incluidos los aportes a metas y las compras a meses
    (MSI) que no estén en el presupuesto, y se crean desde los pagos activos:
    - La nómina del ingreso fijo, con la frecuencia del presupuesto.
    - Cada tarjeta de pago: un fijo mensual en la fecha de su pago. Una tarjeta MSI es una compra a
      cuotas con el plazo indicado.
    Los fijos del presupuesto que siguen vigentes se actualizan en su lugar para no duplicar el cargo
    del mes. Los movimientos ya generados se conservan, sin enlace a un fijo.
    Lanza ValueError si las unidades activas no tienen fechas válidas.
    """
    hoy = fecha_base or ahora_local().date()
    if cursor.connection and not cursor.connection.row_factory:
        cursor.connection.row_factory = fabrica_filas
    cfg = cursor.execute("SELECT * FROM presupuesto_config WHERE id = 1").fetchone()
    frecuencia = (cfg["frecuencia"] if cfg else "mensual")
    ingreso_base = float(cfg["ingreso_base"] if cfg else 0.0)
    dia_pago_ingreso = None
    try:
        if cfg and "dia_pago" in cfg.keys() and cfg["dia_pago"] is not None:
            dia_pago_ingreso = int(cfg["dia_pago"])
    except (TypeError, ValueError):
        pass

    unidades = cursor.execute("SELECT orden, dia_pago FROM presupuesto_unidades ORDER BY orden").fetchall()
    dias_unidades = {u["orden"]: u["dia_pago"] for u in unidades}
    activas = unidades_activas(frecuencia)
    con_tarjetas = {r["unidad_orden"] for r in cursor.execute(
        "SELECT DISTINCT unidad_orden FROM presupuesto_tarjetas WHERE unidad_orden IS NOT NULL AND monto > 0 AND unidad_orden <= ?",
        (activas,),
    ).fetchall()}
    validar_dias_unidades({o: dias_unidades.get(o) for o in sorted(con_tarjetas)})
    excedidas = cursor.execute("""
        SELECT unidad_orden, SUM(monto) / 100.0 AS total FROM presupuesto_tarjetas
        WHERE unidad_orden IS NOT NULL AND unidad_orden <= ?
        GROUP BY unidad_orden HAVING SUM(monto) > ?
        ORDER BY unidad_orden
    """, (activas, a_centavos(ingreso_base))).fetchall()
    if excedidas:
        orden = excedidas[0]["unidad_orden"]
        raise ValueError(f"Las tarjetas del pago {orden} suman más que su ingreso. Ajústalas antes de exportar.")

    def _calc_proxima_fecha(dia_n: Optional[int], freq: str, hoy_d: date) -> tuple[int, date]:
        if dia_n is not None:
            dia_f = dia_n
            if freq == 'mensual':
                max_d = ultimo_dia_mes(hoy_d.year, hoy_d.month)
                if hoy_d.day <= dia_f:
                    prox = date(hoy_d.year, hoy_d.month, min(dia_f, max_d))
                else:
                    a, m = (hoy_d.year + 1, 1) if hoy_d.month == 12 else (hoy_d.year, hoy_d.month + 1)
                    prox = date(a, m, min(dia_f, ultimo_dia_mes(a, m)))
            elif freq == 'quincenal':
                # Un fijo quincenal solo cobra el 15 y el fin de mes (siguiente_fecha). Un dia_pago cualquiera daba
                # una primera fecha fuera de ese ciclo: el 20, luego el 31 (once días después), luego el 15.
                prox = primera_fecha_quincenal(hoy_d)
                dia_f = prox.day
            else:
                prox = hoy_d
        else:
            prox = primera_fecha_quincenal(hoy_d) if freq == 'quincenal' else hoy_d
            dia_f = prox.day
        return dia_f, prox

    # 1. Estado deseado: lo que el presupuesto debe tener como fijos
    deseados = []
    detalles = []
    if incluir_ingreso and ingreso_base > 0:
        cat_ingreso = resolver_categoria_por_nombre(cursor, "Nómina", tipo="ingreso")
        dia_fijo, proxima = _calc_proxima_fecha(dia_pago_ingreso, frecuencia, hoy)
        deseados.append({
            "tarjeta_id": None, "tipo": "ingreso", "descripcion": NOMINA_PRESUPUESTO,
            "monto": round(ingreso_base, 2), "frecuencia": frecuencia, "dia": dia_fijo,
            "proxima": proxima, "categoria_id": cat_ingreso, "apartado_id": None,
        })

    tarjetas_query = "SELECT * FROM presupuesto_tarjetas"
    if tarjetas_ids:
        placeholders = ",".join("?" for _ in tarjetas_ids)
        tarjetas_query += f" WHERE id IN ({placeholders})"
        filas_tarjetas = cursor.execute(tarjetas_query, tuple(tarjetas_ids)).fetchall()
    else:
        filas_tarjetas = cursor.execute(tarjetas_query).fetchall()

    for t in filas_tarjetas:
        monto_tarjeta = float(t["monto"])
        if monto_tarjeta <= 0:
            continue
        nombre = t["nombre"].strip()
        tarjeta_id = t["id"]

        cat_id = resolver_categoria_por_nombre(cursor, f"{nombre} {t['notas'] or ''}", tipo="gasto")
        apartado_id = None
        # Una compra a meses no aporta a una meta (regla de Fijos): una tarjeta msi con meta heredada se exporta sin ella
        if "apartado_id" in t.keys() and t["apartado_id"] is not None and t["tipo"] != 'msi':
            ap = cursor.execute("SELECT id FROM apartados WHERE id = ?", (t["apartado_id"],)).fetchone()
            apartado_id = ap["id"] if ap else None

        # Tarjeta de una unidad de pago: un fijo mensual en la fecha de su pago, sin subdivisiones
        if t["unidad_orden"] is not None:
            if t["unidad_orden"] > activas:
                continue
            dia_f, prox_f = _calc_proxima_fecha(dias_unidades[t["unidad_orden"]], 'mensual', hoy)
            # Compra a meses: su monto es la cuota y el fijo cobra hasta completar el plazo
            msi_total = int(t["msi_cuotas"]) if t["tipo"] == 'msi' and t["msi_cuotas"] else None
            deseados.append({
                "tarjeta_id": tarjeta_id, "tipo": "gasto", "descripcion": nombre,
                "monto": round(monto_tarjeta, 2), "frecuencia": 'mensual', "dia": dia_f,
                "proxima": prox_f, "categoria_id": cat_id, "apartado_id": apartado_id,
                "total_cuotas": msi_total,
                # Sin el total la deuda MSI de la compra salía en cero: deuda_pendiente lo necesita
                "monto_total": round(monto_tarjeta * msi_total, 2) if msi_total else None,
            })
            continue

        sub_list = None
        if "distribucion_subperiodos" in t.keys() and t["distribucion_subperiodos"]:
            try:
                raw = json.loads(t["distribucion_subperiodos"]) if isinstance(t["distribucion_subperiodos"], str) else t["distribucion_subperiodos"]
                if isinstance(raw, list):
                    sub_list = raw
            except (ValueError, TypeError):
                sub_list = None
        sub_positivos = [sp for sp in (sub_list or []) if float(sp.get("monto", 0.0) or 0.0) > 0]

        items = []
        if len(sub_positivos) > 1:
            # Tarjeta dividida en subperiodos: un fijo mensual por subperiodo
            for idx_sp, sp in enumerate(sub_positivos):
                s_monto = round(float(sp["monto"]), 2)
                s_dia = int(sp["dia"]) if sp.get("dia") is not None else (int(t["dia_pago"]) if "dia_pago" in t.keys() and t["dia_pago"] is not None else None)
                if s_dia is None:
                    if frecuencia == 'quincenal' or (cfg and "subdivision_tipo" in cfg.keys() and cfg["subdivision_tipo"] == 'quincenas'):
                        s_dia = 1 if idx_sp == 0 else 16
                    else:
                        s_dia = idx_sp + 1
                s_nombre = sp.get("nombre") or f"Sub-{idx_sp + 1}"
                dia_f, prox_f = _calc_proxima_fecha(s_dia, 'mensual', hoy)
                items.append({"descripcion": f"{nombre} ({s_nombre})", "monto": s_monto,
                              "frecuencia": 'mensual', "dia": dia_f, "proxima": prox_f})
        else:
            if len(sub_positivos) == 1:
                sp = sub_positivos[0]
                s_monto = round(float(sp["monto"]), 2)
                s_dia = int(sp["dia"]) if sp.get("dia") is not None else (int(t["dia_pago"]) if "dia_pago" in t.keys() and t["dia_pago"] is not None else None)
            else:
                s_monto = round(monto_tarjeta, 2)
                s_dia = int(t["dia_pago"]) if "dia_pago" in t.keys() and t["dia_pago"] is not None else None
            s_frec = frecuencia
            if s_dia is not None and frecuencia in ('mensual', 'quincenal'):
                s_frec = 'mensual'
            dia_f, prox_f = _calc_proxima_fecha(s_dia, s_frec, hoy)
            items.append({"descripcion": nombre, "monto": s_monto, "frecuencia": s_frec, "dia": dia_f, "proxima": prox_f})

        # Presupuesto quincenal del tablero general: el monto es por quincena y un día fijo se repite
        # en la otra quincena. El motor de fijos mensuales lo representa con un fijo en el día y otro en su par (d±15).
        if frecuencia == 'quincenal':
            expandidos = []
            for itm in items:
                expandidos.append(itm)
                if itm["frecuencia"] == 'mensual' and itm["dia"] is not None:
                    pareja = itm["dia"] + 15 if itm["dia"] <= 15 else itm["dia"] - 15
                    dia_2, prox_2 = _calc_proxima_fecha(pareja, 'mensual', hoy)
                    expandidos.append({**itm, "descripcion": f"{itm['descripcion']} · 2.ª quincena",
                                       "dia": dia_2, "proxima": prox_2})
            items = expandidos

        for itm in items:
            deseados.append({
                "tarjeta_id": tarjeta_id, "tipo": "gasto", "descripcion": itm["descripcion"],
                "monto": itm["monto"], "frecuencia": itm["frecuencia"], "dia": itm["dia"],
                "proxima": itm["proxima"], "categoria_id": cat_id, "apartado_id": apartado_id,
            })

    # 2. Reemplazo. Los fijos del presupuesto que siguen vigentes se actualizan en su lugar (no se
    #    recrean, así no se duplica el cargo del mes); el resto de fijos, incluidos los hechos a mano
    #    y las compras a meses, se borra.
    libres = cursor.execute("SELECT * FROM recurrentes ORDER BY id ASC").fetchall()
    emparejados = []
    pendientes = []
    for item in deseados:
        fila = next((r for r in libres if _es_del_presupuesto(r)
                     and r["presupuesto_tarjeta_id"] == item["tarjeta_id"] and r["tipo"] == item["tipo"]
                     and r["descripcion"] == item["descripcion"]), None)
        if fila is not None:
            libres.remove(fila)
            emparejados.append((item, fila))
        else:
            pendientes.append(item)
    for item in pendientes:
        # Tarjeta renombrada o con otro subperiodo: se reutiliza su fijo
        fila = next((r for r in libres if _es_del_presupuesto(r)
                     and r["presupuesto_tarjeta_id"] == item["tarjeta_id"] and r["tipo"] == item["tipo"]), None)
        if fila is not None:
            libres.remove(fila)
        emparejados.append((item, fila))

    creados = actualizados = eliminados = 0
    for item, fila in emparejados:
        item["proxima"] = _sin_cargo_previo(cursor, item, fila["id"] if fila is not None else None)
        valores = (item["descripcion"], item["tipo"], a_centavos(item["monto"]), item["frecuencia"], item["dia"],
                   item["proxima"].isoformat(), item["categoria_id"], item["apartado_id"], item["tarjeta_id"],
                   item.get("total_cuotas"), a_centavos(item.get("monto_total")))
        if fila is not None:
            cursor.execute("""
                UPDATE recurrentes
                SET descripcion = ?, tipo = ?, monto = ?, frecuencia = ?, dia = ?, proxima_fecha = ?,
                    categoria_id = ?, apartado_id = ?, presupuesto_tarjeta_id = ?, total_cuotas = ?, monto_total = ?, activo = 1
                WHERE id = ?
            """, valores + (fila["id"],))
            actualizados += 1
            accion = "actualizado"
        else:
            cursor.execute("""
                INSERT INTO recurrentes (descripcion, tipo, monto, frecuencia, dia, proxima_fecha,
                                         categoria_id, apartado_id, presupuesto_tarjeta_id, total_cuotas, monto_total, activo)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
            """, valores)
            creados += 1
            accion = "creado"
        detalle = {"descripcion": item["descripcion"], "tipo": item["tipo"], "monto": item["monto"],
                   "frecuencia": item["frecuencia"], "accion": accion, "origen": "presupuesto"}
        if fila is not None and fila["apartado_id"] != item["apartado_id"]:
            # La exportación copia la meta de la tarjeta al fijo: que no se pierda un vínculo sin avisar
            def _nombre_meta(apartado):
                f = cursor.execute("SELECT nombre FROM apartados WHERE id = ?", (apartado,)).fetchone() if apartado is not None else None
                return f["nombre"] if f else None
            antes, despues = _nombre_meta(fila["apartado_id"]), _nombre_meta(item["apartado_id"])
            if antes and not despues:
                detalle["nota"] = f"Quitaría su meta «{antes}»: liga la tarjeta a esa meta en Presupuesto para conservarla."
            elif despues and not antes:
                detalle["nota"] = f"Quedaría ligado a la meta «{despues}»."
            elif antes and despues:
                detalle["nota"] = f"Cambiaría su meta de «{antes}» a «{despues}»."
        detalles.append(detalle)

    for sobrante in libres:
        cursor.execute("DELETE FROM recurrentes WHERE id = ?", (sobrante["id"],))
        eliminados += 1
        nota = _nota_de_fijo(sobrante)
        if sobrante["apartado_id"] is not None:
            meta = cursor.execute("SELECT nombre FROM apartados WHERE id = ?", (sobrante["apartado_id"],)).fetchone()
            if meta:
                aviso_meta = f"le aportaba a la meta «{meta['nombre']}»: se pierde ese aporte automático"
                nota = f"{nota} · {aviso_meta}" if nota else aviso_meta
        detalles.append({"descripcion": sobrante["descripcion"], "tipo": sobrante["tipo"], "monto": float(sobrante["monto"]),
                         "frecuencia": sobrante["frecuencia"], "accion": "eliminado",
                         "origen": _origen_de_fijo(sobrante), "nota": nota})

    return {
        "frecuencia": frecuencia,
        "creados": creados,
        "actualizados": actualizados,
        "eliminados": eliminados,
        "total_procesados": creados + actualizados,
        "detalles": detalles
    }


def validar_fijos_con_ingreso_tras_exportar(cursor: sqlite3.Cursor) -> None:
    """El reemplazo total de la exportación borra también los ingresos fijos hechos a mano: sin ingreso en la exportación
    (incluir_ingreso=false o ingreso base en cero) quedaría un estado que /api/recurrentes impide crear, gastos fijos sin un
    ingreso fijo que los sostenga. La API lo llama tras exportar y, si lanza, revierte."""
    hay_gastos = cursor.execute("SELECT 1 FROM recurrentes WHERE tipo = 'gasto' AND activo = 1 LIMIT 1").fetchone()
    hay_ingreso = cursor.execute("SELECT 1 FROM recurrentes WHERE tipo = 'ingreso' AND activo = 1 AND total_cuotas IS NULL LIMIT 1").fetchone()
    if hay_gastos and not hay_ingreso:
        raise ValueError(
            "Esta exportación dejaría gastos fijos sin un ingreso fijo que los sostenga. "
            "Define tu ingreso fijo base en el presupuesto e incluye el ingreso en la exportación."
        )


GRANULARIDAD_POR_FRECUENCIA = {'mensual': 'mes', 'quincenal': 'quincena', 'semanal': 'semana'}


def historial_por_periodos(conn: sqlite3.Connection, hoy: date, maximo: int = 104) -> Dict[str, Any]:
    """Ingresos y gastos por periodo de cobro, del más reciente al más antiguo, sin movimientos de apartados
    (depósitos y retiros de metas no son ingreso ni gasto real).

    Los periodos siguen la frecuencia del ingreso fijo principal, con el mismo corte que el tablero: uno por mes
    de cobro, por quincena o por semana (`granularidad`). Sin ingreso fijo son meses calendario.
    Van seguidos, sin saltos: un periodo sin movimientos aparece en cero. Se devuelven a lo más `maximo`."""
    filas = conn.execute(
        "SELECT fecha, tipo, monto FROM transacciones WHERE apartado_id IS NULL AND COALESCE(rubro, '') != 'metas' ORDER BY fecha"
    ).fetchall()
    principal = _ingreso_principal(_recurrentes_vigentes(conn))
    granularidad = GRANULARIDAD_POR_FRECUENCIA[principal["frecuencia"]] if principal else 'mes'
    if not filas:
        return {"granularidad": granularidad, "periodos": []}

    primero = date.fromisoformat(filas[0]["fecha"])
    ultimo = max(hoy, date.fromisoformat(filas[-1]["fecha"]))
    limites = []
    if principal is None:
        anio, mes = primero.year, primero.month
        while (anio, mes) <= (ultimo.year, ultimo.month):
            limites.append((date(anio, mes, 1), date(anio, mes, ultimo_dia_mes(anio, mes))))
            anio, mes = (anio + 1, 1) if mes == 12 else (anio, mes + 1)
    else:
        frecuencia, dia = principal["frecuencia"], principal["dia"]
        inicio, fin = periodo_de_cobro_que_contiene(principal, primero)
        while inicio <= ultimo:
            limites.append((inicio, fin))
            inicio = fin + timedelta(days=1)
            fin = siguiente_fecha(inicio, frecuencia, dia) - timedelta(days=1)

    periodos = [{"inicio": i.isoformat(), "fin": f.isoformat(), "ingresos": 0.0, "gastos": 0.0,
                 "en_curso": i <= hoy <= f} for i, f in limites]
    # Los movimientos y los periodos van ordenados por fecha: se recorren juntos
    pos = 0
    for fila in filas:
        while fila["fecha"] > periodos[pos]["fin"]:
            pos += 1
        clave = "ingresos" if fila["tipo"] == 'ingreso' else "gastos"
        periodos[pos][clave] += float(fila["monto"])
    for p in periodos:
        p["ingresos"], p["gastos"] = round(p["ingresos"], 2), round(p["gastos"], 2)
    return {"granularidad": granularidad, "periodos": list(reversed(periodos))[:maximo]}


def revertir_movimiento_apartado(cursor: sqlite3.Cursor, apartado_id: int, tipo: str, monto: float) -> None:
    """Deshace en el saldo de una meta un movimiento que se borra. Un depósito (gasto) se resta de la
    meta; un retiro (ingreso) vuelve a sumarse. Así el saldo guardado sigue igual a sus movimientos.
    Un depósito no se puede borrar si parte de su dinero ya se retiró: la meta no lo tendría."""
    delta = -float(monto) if tipo == 'gasto' else float(monto)
    if delta < 0:
        actual = cursor.execute("SELECT monto_actual FROM apartados WHERE id = ?", (apartado_id,)).fetchone()
        if actual is not None and float(actual[0]) + delta < -0.001:
            raise ValueError(
                "No es posible eliminar este depósito porque parte de ese dinero ya se retiró de la meta. "
                "Primero elimina los retiros posteriores."
            )
    cursor.execute(
        "UPDATE apartados SET monto_actual = MAX(0, monto_actual + ?) WHERE id = ?",
        (a_centavos(delta), apartado_id),
    )


def ordenar_para_revertir(transacciones):
    """Orden en que se deshace un lote: primero los retiros de metas (devuelven dinero a la meta) y después los depósitos.
    Al revés, un depósito que ya tiene un retiro posterior en el mismo lote se rechazaba siempre: la meta aún no recuperaba lo retirado."""
    return sorted(transacciones, key=lambda t: 0 if (t["apartado_id"] is not None and t["tipo"] == 'ingreso') else 1)


def deshacer_efectos_de_movimiento(cursor: sqlite3.Cursor, trans, hoy: Optional[date] = None) -> None:
    """Lo que hay que ajustar cuando un movimiento sale del saldo, sea al eliminarlo o al cancelarlo:
    un depósito o retiro de meta se revierte en la meta, y una cuota de fijo o compra a meses baja `cuotas_generadas`.
    Si la compra ya estaba LIQUIDADA, queda una cuota pendiente: se reactiva y su próximo cobro pasa a la primera fecha de hoy en adelante (si no, cobraría
    de golpe fechas ya pasadas, sin validar saldo). Una compra PAUSADA por la persona sigue pausada: solo baja el contador.
    Lanza ValueError si la meta no puede revertirse."""
    if trans["apartado_id"] is not None:
        revertir_movimiento_apartado(cursor, trans["apartado_id"], trans["tipo"], trans["monto"])

    if trans["recurrente_id"] is not None:
        rec = cursor.execute("SELECT * FROM recurrentes WHERE id = ?", (trans["recurrente_id"],)).fetchone()
        if rec:
            generadas = int(rec["cuotas_generadas"] or 0)
            nuevas_cuotas = max(0, generadas - 1)
            liquidada = rec["total_cuotas"] is not None and generadas >= int(rec["total_cuotas"])
            if liquidada and rec["activo"] == 0:
                vigente = proxima_fecha_vigente(date.fromisoformat(rec["proxima_fecha"]), rec["frecuencia"], rec["dia"], hoy or ahora_local().date())
                cursor.execute(
                    "UPDATE recurrentes SET cuotas_generadas = ?, activo = 1, proxima_fecha = ? WHERE id = ?",
                    (nuevas_cuotas, vigente.isoformat(), trans["recurrente_id"])
                )
            else:
                cursor.execute(
                    "UPDATE recurrentes SET cuotas_generadas = ? WHERE id = ?",
                    (nuevas_cuotas, trans["recurrente_id"])
                )


def archivar_movimiento_cancelado(cursor: sqlite3.Cursor, trans) -> None:
    """Copia un movimiento a `transacciones_canceladas` antes de borrarlo de `transacciones`. Es lo único que
    distingue «Cancelar operación» de «Eliminar»: en el dinero las dos hacen lo mismo."""
    cursor.execute(
        """
        INSERT INTO transacciones_canceladas
            (id_original, fecha, monto, tipo, categoria_id, descripcion, recurrente_id, apartado_id, rubro, cancelado_en)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (trans["id"], trans["fecha"], a_centavos(trans["monto"]), trans["tipo"], trans["categoria_id"],
         trans["descripcion"], trans["recurrente_id"], trans["apartado_id"], trans["rubro"],
         ahora_local().strftime("%Y-%m-%d %H:%M:%S")),
    )


def deficit_al_eliminar_lote(cursor: sqlite3.Cursor, transacciones: list):
    """Simula borrar `transacciones` y devuelve (déficit, fecha) del primer día con saldo negativo que el lote
    provoca, o None si no deja ninguno. No deja cambios: todo corre dentro de un savepoint.
    Es la misma regla que validar_eliminacion_transaccion: el saldo de cada fecha cuenta todos los movimientos
    hasta ella, los de metas incluidos, y un retiro de meta es dinero que entró a la cuenta."""
    ingresos = [t for t in transacciones if t["tipo"] == 'ingreso']
    if not ingresos:
        return None
    ids_set = tuple(t["id"] for t in transacciones)
    placeholders_sim = ",".join("?" for _ in ids_set)
    t_min = min(t["fecha"] for t in ingresos)

    def cambio_en(f: str) -> float:
        """Cuánto cambia el saldo acumulado a la fecha f al quitar el lote (negativo = lo empeora)."""
        return -sum((float(t["monto"]) if t["tipo"] == 'ingreso' else -float(t["monto"])) for t in transacciones if t["fecha"] <= f)
    cursor.execute("SAVEPOINT sim_lote")
    try:
        for t in ordenar_para_revertir(transacciones):
            if t["apartado_id"] is not None:
                revertir_movimiento_apartado(cursor, t["apartado_id"], t["tipo"], t["monto"])
        cursor.execute(f"DELETE FROM transacciones WHERE id IN ({placeholders_sim})", ids_set)

        row_prev = cursor.execute("""
            SELECT COALESCE(SUM(CASE WHEN tipo = 'ingreso' THEN monto ELSE -monto END) / 100.0, 0.0)
            FROM transacciones
            WHERE fecha < ?
        """, (t_min,)).fetchone()
        saldo_corriente = float(row_prev[0])

        filas_saldo = cursor.execute("""
            SELECT fecha, SUM(CASE WHEN tipo = 'ingreso' THEN monto ELSE -monto END) / 100.0 as delta
            FROM transacciones
            WHERE fecha >= ?
            GROUP BY fecha
            ORDER BY fecha ASC
        """, (t_min,)).fetchall()
        deltas_por_fecha = {row["fecha"]: float(row["delta"]) for row in filas_saldo}
        deltas_por_fecha.setdefault(t_min, 0.0)

        for f in sorted(deltas_por_fecha.keys()):
            saldo_corriente += deltas_por_fecha[f]
            if saldo_corriente < -0.001 and cambio_en(f) < -0.001:   # negativo por este lote, no por datos anteriores
                return abs(saldo_corriente), f
        return None
    finally:
        cursor.execute("ROLLBACK TO sim_lote")
        cursor.execute("RELEASE sim_lote")


def valor_rendimiento(capital: float, tasa_anual: float, fecha_base: date, hoy: date) -> float:
    """Valor de una cuenta con interés diario compuesto desde fecha_base."""
    dias = max(0, (hoy - fecha_base).days)
    return round(capital * (1 + tasa_anual / 100 / 365) ** dias, 2)


def _inicio_periodo(fin: date, frecuencia: str, dia: Optional[int] = None) -> date:
    """Fecha de cobro anterior a `fin` para un ingreso de la frecuencia dada.
    En mensual el día de cobro es el ancla (como en siguiente_fecha), no el día de `fin`."""
    if frecuencia == 'semanal':
        return fin - timedelta(days=7)
    if frecuencia == 'quincenal':
        if fin.day <= 15:
            anio, mes = (fin.year - 1, 12) if fin.month == 1 else (fin.year, fin.month - 1)
            return date(anio, mes, ultimo_dia_mes(anio, mes))
        return date(fin.year, fin.month, 15)
    anio, mes = (fin.year - 1, 12) if fin.month == 1 else (fin.year, fin.month - 1)
    ancla = dia if dia else fin.day
    return date(anio, mes, min(ancla, ultimo_dia_mes(anio, mes)))


def _recurrentes_vigentes(conn: sqlite3.Connection) -> list:
    """Recurrentes activos que aún generan cargos (los MSI con todas sus cuotas quedan fuera)."""
    filas = conn.execute("SELECT * FROM recurrentes WHERE activo = 1").fetchall()
    return [r for r in filas if not (r["total_cuotas"] is not None and int(r["cuotas_generadas"]) >= int(r["total_cuotas"]))]


def _ingreso_principal(vigentes: list):
    """Ingreso fijo que marca la periodicidad: el de mayor equivalente mensual; si empatan, el de cobro más próximo."""
    ingresos = [r for r in vigentes if r["tipo"] == 'ingreso' and r["proxima_fecha"] and r["apartado_id"] is None]
    if not ingresos:
        return None
    return min(ingresos, key=lambda r: (-mensualizar(float(r["monto"]), r["frecuencia"]), r["proxima_fecha"]))


def _limites_periodos(principal, hoy: date, n: int) -> list:
    """(inicio, fin inclusivo, fecha del siguiente cobro) de n periodos consecutivos, empezando por el que contiene hoy."""
    limites = []
    if principal is None:
        anio, mes = hoy.year, hoy.month
        for _ in range(n):
            limites.append((date(anio, mes, 1), date(anio, mes, ultimo_dia_mes(anio, mes)), None))
            anio, mes = (anio + 1, 1) if mes == 12 else (anio, mes + 1)
        return limites
    frecuencia, dia = principal["frecuencia"], principal["dia"]
    cobro = date.fromisoformat(principal["proxima_fecha"])
    while cobro <= hoy:
        cobro = siguiente_fecha(cobro, frecuencia, dia)
    inicio = min(_inicio_periodo(cobro, frecuencia, dia), hoy)
    for _ in range(n):
        limites.append((inicio, cobro - timedelta(days=1), cobro))
        inicio, cobro = cobro, siguiente_fecha(cobro, frecuencia, dia)
    return limites


def periodo_de_cobro_que_contiene(principal, fecha: date) -> tuple:
    """(inicio, fin inclusive) del periodo de cobro del ingreso principal que contiene `fecha`, con el mismo
    corte que el tablero (_limites_periodos), para cualquier fecha: pasada, actual o futura.
    Antes del primer cobro conocido el periodo se calcula hacia atrás con la misma periodicidad."""
    frecuencia, dia = principal["frecuencia"], principal["dia"]
    cobro = date.fromisoformat(principal["proxima_fecha"])
    while cobro <= fecha:
        cobro = siguiente_fecha(cobro, frecuencia, dia)
    inicio = _inicio_periodo(cobro, frecuencia, dia)
    while inicio > fecha:
        cobro, inicio = inicio, _inicio_periodo(inicio, frecuencia, dia)
    return inicio, cobro - timedelta(days=1)


def _cobros_en_ventana(ingreso, inicio: date, fin: date) -> int:
    """Cuántas veces cae el cobro de un ingreso fijo dentro de [inicio, fin], registradas o aún por materializar."""
    if not ingreso["proxima_fecha"]:
        return 0
    frecuencia, dia = ingreso["frecuencia"], ingreso["dia"]
    fecha = date.fromisoformat(ingreso["proxima_fecha"])
    while fecha > inicio and _inicio_periodo(fecha, frecuencia, dia) >= inicio:  # primer cobro dentro o después de inicio
        fecha = _inicio_periodo(fecha, frecuencia, dia)
    while fecha < inicio:
        fecha = siguiente_fecha(fecha, frecuencia, dia)
    cobros = 0
    while fecha <= fin:
        cobros += 1
        fecha = siguiente_fecha(fecha, frecuencia, dia)
    return cobros


def _ocurrencias_programadas(vigentes: list, hasta: date):
    """Ocurrencias aún no materializadas de cada recurrente hasta `hasta`, con el importe real de cada cuota MSI."""
    for r in vigentes:
        if not r["proxima_fecha"]:
            continue
        fecha = date.fromisoformat(r["proxima_fecha"])
        total = int(r["total_cuotas"]) if r["total_cuotas"] is not None else None
        n = int(r["cuotas_generadas"])
        monto = float(r["monto"])
        while fecha <= hasta and (total is None or n < total):
            n += 1
            if total is not None and n == total and r["monto_total"] is not None:
                importe = round(float(r["monto_total"]) - monto * (total - 1), 2)  # misma regla que materializar_recurrentes
            else:
                importe = monto
            yield r, fecha, importe
            fecha = siguiente_fecha(fecha, r["frecuencia"], r["dia"])


def clase_movimiento(tipo: str, apartado_id, recurrente_id, es_msi: bool) -> str:
    """Rubro de un movimiento dentro de un periodo: ingreso, normales, fijos, msi o metas."""
    if apartado_id is not None:
        return "metas"
    if tipo == 'ingreso':
        return "ingreso"
    if recurrente_id is None:
        return "normales"
    return "msi" if es_msi else "fijos"


def calcular_periodos(conn: sqlite3.Connection, hoy: date, n: int = 6) -> Dict[str, Any]:
    """
    Periodos sucesivos con la periodicidad del ingreso fijo principal (sin ingreso fijo: meses calendario).
    Cada periodo va del cobro al día anterior al siguiente cobro y compara el ingreso del periodo con los
    gastos fechados dentro: lo ya registrado más lo programado (fijos, cuotas MSI, aportaciones a metas)
    que aún no se cargó, con sus fechas reales. Las aportaciones a metas se reportan aparte de los gastos.
    remanente = ingreso - gastos - metas; el saldo al cierre de un periodo es el saldo inicial del siguiente.
    Montos en MXN: la conversión de moneda la aplica quien presenta.
    """
    vigentes = _recurrentes_vigentes(conn)
    principal = _ingreso_principal(vigentes)
    limites = _limites_periodos(principal, hoy, max(1, n))
    desde, hasta = limites[0][0], limites[-1][1]
    rubros = ("ingreso", "normales", "fijos", "msi", "metas")
    registrado = [dict.fromkeys(rubros, 0.0) for _ in limites]
    programado = [dict.fromkeys(rubros, 0.0) for _ in limites]
    eventos = [[] for _ in limites]

    def indice(fecha: date):
        for i, (ini, fin, _) in enumerate(limites):
            if ini <= fecha <= fin:
                return i
        return None

    def importe_con_signo(clase: str, tipo: str, monto: float) -> float:
        # En metas un depósito (gasto) suma y un retiro (ingreso) devuelve dinero al periodo
        return -monto if clase == "metas" and tipo == 'ingreso' else monto

    filas = conn.execute(
        """
        SELECT t.fecha, t.monto, t.tipo, t.apartado_id, t.recurrente_id, t.rubro, r.total_cuotas
        FROM transacciones t LEFT JOIN recurrentes r ON r.id = t.recurrente_id
        WHERE substr(t.fecha, 1, 10) BETWEEN ? AND ?
        """,
        (desde.isoformat(), hasta.isoformat()),
    ).fetchall()
    for f in filas:
        i = indice(date.fromisoformat(f["fecha"][:10]))
        if i is None:
            continue
        clase = f["rubro"] or clase_movimiento(f["tipo"], f["apartado_id"], f["recurrente_id"], f["total_cuotas"] is not None)
        registrado[i][clase] += importe_con_signo(clase, f["tipo"], float(f["monto"]))

    for r, fecha, importe in _ocurrencias_programadas(vigentes, hasta):
        i = indice(fecha) if fecha >= desde else None
        if i is None:
            continue
        clase = clase_movimiento(r["tipo"], r["apartado_id"], r["id"], r["total_cuotas"] is not None)
        programado[i][clase] += importe_con_signo(clase, r["tipo"], importe)
        if r["tipo"] == 'gasto':
            eventos[i].append({
                "fecha": fecha.isoformat(),
                "descripcion": r["descripcion"],
                "monto": round(importe, 2),
                "es_msi": r["total_cuotas"] is not None,
                "es_meta": r["apartado_id"] is not None,
            })

    saldo = float(conn.execute(
        "SELECT COALESCE(SUM(CASE WHEN tipo = 'ingreso' THEN monto ELSE -monto END) / 100.0, 0) FROM transacciones WHERE substr(fecha, 1, 10) < ?",
        (desde.isoformat(),),
    ).fetchone()[0])
    periodos = []
    for i, (inicio, fin, fecha_cobro) in enumerate(limites):
        reg, prog = registrado[i], programado[i]
        total = {k: reg[k] + prog[k] for k in rubros}
        gastos = total["normales"] + total["fijos"] + total["msi"]
        remanente = total["ingreso"] - gastos - total["metas"]
        saldo_inicial = saldo
        saldo += remanente
        periodos.append({
            "inicio": inicio.isoformat(),
            "fin": fin.isoformat(),
            "fecha_cobro": fecha_cobro.isoformat() if fecha_cobro else None,
            "en_curso": inicio <= hoy <= fin,
            "ingresos": {
                "recibido": round(reg["ingreso"], 2),
                "por_recibir": round(prog["ingreso"], 2),
                "total": round(total["ingreso"], 2),
            },
            "gastos": {
                "normales": round(total["normales"], 2),
                "fijos": round(total["fijos"], 2),
                "msi": round(total["msi"], 2),
                "fijos_y_msi": round(total["fijos"] + total["msi"], 2),
                "pagado": round(reg["normales"] + reg["fijos"] + reg["msi"], 2),
                "por_pagar": round(prog["normales"] + prog["fijos"] + prog["msi"], 2),
                "total": round(gastos, 2),
            },
            "metas": round(total["metas"], 2),
            "remanente": round(remanente, 2),
            "saldo_inicial": round(saldo_inicial, 2),
            "saldo_final": round(saldo, 2),
            "eventos": sorted(eventos[i], key=lambda e: (e["fecha"], e["descripcion"])),
        })
    cobro_info = None
    if principal is not None:
        cobro_info = {"descripcion": principal["descripcion"], "monto": round(float(principal["monto"]), 2), "frecuencia": principal["frecuencia"]}
    return {"ingreso_principal": cobro_info, "periodos": periodos}


def _fijo_en_periodo(r, fecha: date, monto: float, estado: str, cuota=None) -> Dict[str, Any]:
    """Una fila de Fijos y MSI dentro de un periodo: un cargo registrado o programado de un recurrente."""
    return {
        "id": r["id"],
        "descripcion": r["descripcion"],
        "tipo": r["tipo"],
        "fecha": fecha.isoformat(),
        "monto": round(monto, 2),
        "estado": estado,
        "es_msi": r["total_cuotas"] is not None,
        "cuota": cuota,
        "total_cuotas": r["total_cuotas"],
        "meta": r["apartado_id"] is not None,
    }


def fijos_por_periodo(conn: sqlite3.Connection, hoy: date, n: int = 3) -> Dict[str, Any]:
    """
    Fijos y compras a meses agrupados por periodo de cobro, desde el periodo en curso.
    Cada cargo cae en el periodo que contiene su fecha: 'aplicado' si ya se registró en Movimientos y
    'programado' si aún no se cargó. Los pausados van aparte, porque no generan cargos.
    Los saltos no dejan registro, así que no se reconstruyen en periodos pasados.
    """
    vigentes = _recurrentes_vigentes(conn)
    principal = _ingreso_principal(vigentes)
    limites = _limites_periodos(principal, hoy, max(1, n))
    desde, hasta = limites[0][0], limites[-1][1]
    grupos = [{
        "inicio": ini.isoformat(),
        "fin": fin.isoformat(),
        "fecha_cobro": cobro.isoformat() if cobro else None,
        "en_curso": ini <= hoy <= fin,
        "items": [],
    } for ini, fin, cobro in limites]

    def grupo_de(fecha: date):
        for (ini, fin, _), grupo in zip(limites, grupos):
            if ini <= fecha <= fin:
                return grupo
        return None

    nombres = {f["id"]: (f["apartado_nombre"], f["tarjeta_nombre"]) for f in conn.execute(
        """
        SELECT r.id, a.nombre AS apartado_nombre, pt.nombre AS tarjeta_nombre
        FROM recurrentes r
        LEFT JOIN apartados a ON a.id = r.apartado_id
        LEFT JOIN presupuesto_tarjetas pt ON pt.id = r.presupuesto_tarjeta_id
        """
    ).fetchall()}

    for f in conn.execute(
        """
        SELECT t.fecha, t.monto, t.tipo, t.descripcion, t.recurrente_id, t.apartado_id, r.total_cuotas
        FROM transacciones t JOIN recurrentes r ON r.id = t.recurrente_id
        WHERE substr(t.fecha, 1, 10) BETWEEN ? AND ?
        ORDER BY t.fecha, t.id
        """,
        (desde.isoformat(), hasta.isoformat()),
    ).fetchall():
        fecha = date.fromisoformat(f["fecha"][:10])
        grupo = grupo_de(fecha)
        if grupo is None:
            continue
        grupo["items"].append(_fijo_en_periodo(
            {"id": f["recurrente_id"], "descripcion": f["descripcion"], "tipo": f["tipo"],
             "total_cuotas": f["total_cuotas"], "apartado_id": f["apartado_id"]},
            fecha, float(f["monto"]), "aplicado"))

    cuotas_vistas = {}
    for r, fecha, importe in _ocurrencias_programadas(vigentes, hasta):
        grupo = grupo_de(fecha) if fecha >= desde else None
        if grupo is None:
            continue
        k = cuotas_vistas.get(r["id"], 0) + 1
        cuotas_vistas[r["id"]] = k
        cuota = int(r["cuotas_generadas"]) + k if r["total_cuotas"] is not None else None
        fila = _fijo_en_periodo(r, fecha, importe, "programado", cuota)
        fila["primera_de_su_fijo"] = k == 1
        grupo["items"].append(fila)

    for grupo in grupos:
        grupo["items"].sort(key=lambda i: (i["fecha"], i["descripcion"]))
        for i in grupo["items"]:
            i["apartado_nombre"], i["tarjeta_nombre"] = nombres.get(i["id"], (None, None))
        ingresos = [i for i in grupo["items"] if i["tipo"] == 'ingreso']
        gastos = [i for i in grupo["items"] if i["tipo"] != 'ingreso']
        grupo["totales"] = {
            "ingresos": round(sum(i["monto"] for i in ingresos), 2),
            "fijos": round(sum(i["monto"] for i in gastos if not i["es_msi"]), 2),
            "msi": round(sum(i["monto"] for i in gastos if i["es_msi"]), 2),
            "por_pagar": round(sum(i["monto"] for i in grupo["items"] if i["estado"] == 'programado' and i["tipo"] != 'ingreso'), 2),
        }

    # Libre y saldo al cierre salen de calcular_periodos: mismos límites, una sola fórmula
    for grupo, resumen in zip(grupos, calcular_periodos(conn, hoy, max(1, n))["periodos"]):
        grupo["totales"]["libre"] = resumen["remanente"]
        grupo["totales"]["saldo_al_cierre"] = resumen["saldo_final"]
        grupo["totales"]["saldo_inicial"] = resumen["saldo_inicial"]   # lo que se traía al abrir el periodo (el libre no lo cuenta)
        # Desglose completo del periodo, con la misma fórmula que el libre: ingresos - fijos - compras a meses - otros gastos - metas = libre.
        # (Los totales de arriba salen de la lista de Fijos y mezclan los aportes fijos a metas con los fijos y no traen los gastos normales ni los depósitos a metas.)
        grupo["totales"]["desglose"] = {
            "ingresos": resumen["ingresos"]["total"],
            "fijos": resumen["gastos"]["fijos"], "msi": resumen["gastos"]["msi"], "normales": resumen["gastos"]["normales"],
            "metas": resumen["metas"], "libre": resumen["remanente"],
        }

    pausados = []
    for r in conn.execute("SELECT * FROM recurrentes WHERE activo = 0").fetchall():
        if r["total_cuotas"] is not None and int(r["cuotas_generadas"]) >= int(r["total_cuotas"]):
            continue
        cuota = int(r["cuotas_generadas"]) + 1 if r["total_cuotas"] is not None else None
        fila = _fijo_en_periodo(r, date.fromisoformat(r["proxima_fecha"]), float(r["monto"]), "pausado", cuota)
        fila["frecuencia"] = r["frecuencia"]
        fila["apartado_nombre"], fila["tarjeta_nombre"] = nombres.get(r["id"], (None, None))
        pausados.append(fila)
    pausados.sort(key=lambda i: i["descripcion"])
    return {"periodos": grupos, "pausados": pausados}


def calcular_periodo_actual(conn: sqlite3.Connection, hoy: date, balance: float) -> Dict[str, Any]:
    """
    Vista del periodo en curso de calcular_periodos para el tablero: del último cobro al siguiente.
    `balance` es el dinero que ya hay HOY (movimientos con fecha hasta hoy). Lo que todavía no ocurre y cae dentro del periodo se suma aparte:
    los ingresos que aún llegan (fijos programados y los registrados a mano con fecha futura) y los gastos comprometidos (cargos programados y
    gastos registrados con fecha futura). Lo fechado después del cobro es de otro periodo y no cuenta aquí.
    """
    datos = calcular_periodos(conn, hoy, 1)
    p = datos["periodos"][0]
    inicio = date.fromisoformat(p["inicio"])
    fin = date.fromisoformat(p["fecha_cobro"] or p["fin"])  # el tablero cuenta hasta el día del cobro
    eventos = [{k: e[k] for k in ("fecha", "descripcion", "monto", "es_msi")} for e in p["eventos"] if e["fecha"] > hoy.isoformat()]
    comprometido = round(sum(e["monto"] for e in eventos), 2)
    por_recibir = p["ingresos"]["por_recibir"]
    for f in conn.execute(
        "SELECT fecha, monto, tipo, descripcion FROM transacciones WHERE substr(fecha, 1, 10) > ? AND substr(fecha, 1, 10) <= ? ORDER BY fecha, id",
        (hoy.isoformat(), p["fin"]),
    ).fetchall():
        if f["tipo"] == 'ingreso':
            por_recibir = round(por_recibir + float(f["monto"]), 2)
        else:
            comprometido = round(comprometido + float(f["monto"]), 2)
            eventos.append({"fecha": f["fecha"][:10], "descripcion": f["descripcion"] or "Gasto registrado", "monto": round(float(f["monto"]), 2), "es_msi": False})
    eventos.sort(key=lambda e: (e["fecha"], e["descripcion"]))
    return {
        "inicio": inicio.isoformat(),
        "fin": fin.isoformat(),
        "hoy": hoy.isoformat(),
        "dias_totales": max(1, (fin - inicio).days),
        "dias_restantes": max(0, (fin - hoy).days),
        "cobro": datos["ingreso_principal"],
        "eventos": eventos,
        "disponible": round(balance, 2),
        "comprometido": comprometido,
        "por_recibir": por_recibir,
        "libre": round(balance + por_recibir - comprometido, 2),
    }


def ventana_periodo_actual(conn: sqlite3.Connection, hoy: date) -> Dict[str, str]:
    """Inicio y fin (inclusive) del periodo de cobro en curso, con el mismo corte que el Resumen."""
    p = calcular_periodos(conn, hoy, 1)["periodos"][0]
    return {"inicio": p["inicio"], "fin": p["fin"]}


def gastos_por_categoria_periodo(conn: sqlite3.Connection, desde: str, hasta: str, moneda_base: str, tasa_usd_mxn: float, tasa_usd_eur: Optional[float] = None) -> Dict[str, Any]:
    """Gastos normales y fijos del rango agrupados por categoría (sin metas), en la moneda base."""
    filas = conn.execute(
        """
        SELECT COALESCE(c.nombre, 'Sin categoría') AS categoria, SUM(t.monto) / 100.0 AS total
        FROM transacciones t
        LEFT JOIN categorias c ON c.id = t.categoria_id
        WHERE t.tipo = 'gasto' AND t.apartado_id IS NULL AND COALESCE(t.rubro, '') != 'metas' AND substr(t.fecha, 1, 10) BETWEEN ? AND ?
        GROUP BY t.categoria_id
        ORDER BY total DESC
        """,
        (desde, hasta),
    ).fetchall()
    categorias = [
        {"categoria": f["categoria"], "total": round(convertir(float(f["total"] or 0), "MXN", moneda_base, tasa_usd_mxn, tasa_usd_eur), 2)}
        for f in filas
    ]
    return {
        "desde": desde,
        "hasta": hasta,
        "moneda_base": moneda_base,
        "total": round(sum(c["total"] for c in categorias), 2),
        "categorias": categorias,
    }


def calcular_resumen(conn: sqlite3.Connection, moneda_base: str, tasa_usd_mxn: float, hoy: date, tasa_usd_eur: Optional[float] = None) -> Dict[str, Any]:
    """
    Resumen patrimonial en la moneda base.
    - balance: transacciones materializadas (las cuotas MSI bajan el balance solo al vencer).
    - patrimonio_neto: suma apartados (metas) + inversiones (el efectivo operativo se gestiona por separado).
    - deuda_msi: incluye las compras pausadas; la deuda sigue pendiente aunque no se cobre.
    - periodos: flujo por periodo del ingreso fijo (ver calcular_periodos).
    """
    moneda_base_upper = moneda_base.upper()
    cursor = conn.cursor()

    def conv(monto: float, origen: str = "MXN") -> float:
        return convertir(monto, origen, moneda_base_upper, tasa_usd_mxn, tasa_usd_eur)

    # Hasta hoy, como el disponible del tablero: un ingreso o un gasto con fecha futura todavía no ocurre (el asistente lee este balance como el efectivo)
    cursor.execute("SELECT SUM(monto) / 100.0 as total FROM transacciones WHERE tipo='ingreso' AND substr(fecha, 1, 10) <= ?", (hoy.isoformat(),))
    ingresos = cursor.fetchone()["total"] or 0.0

    cursor.execute("SELECT SUM(monto) / 100.0 as total FROM transacciones WHERE tipo='gasto' AND substr(fecha, 1, 10) <= ?", (hoy.isoformat(),))
    gastos = cursor.fetchone()["total"] or 0.0

    cursor.execute("SELECT SUM(monto_actual) / 100.0 as total FROM apartados")
    apartados = cursor.fetchone()["total"] or 0.0

    # Una sola fórmula para valuar el portafolio (la misma de la pestaña Inversiones): si el resumen sumara de otra forma, diferiría unos centavos
    filas_inv = cursor.execute("SELECT ticker, cantidad, precio_promedio, precio_actual, moneda FROM inversiones").fetchall()
    inversiones_total = valorar_posiciones(filas_inv, moneda_base_upper, tasa_usd_mxn, tasa_usd_eur)["resumen"]["total_valor_actual"]

    # Pausadas incluidas: una compra a meses pausada sigue debiéndose
    deuda_msi = sum(deuda_pendiente(r) for r in cursor.execute("SELECT * FROM recurrentes").fetchall())

    balance = ingresos - gastos
    patrimonio = conv(apartados) + inversiones_total

    return {
        "moneda_base": moneda_base_upper,
        "tasa_usd_mxn": tasa_usd_mxn,
        "ingresos": round(conv(ingresos), 2),
        "gastos": round(conv(gastos), 2),
        "balance": round(conv(balance), 2),
        "apartados": round(conv(apartados), 2),
        "inversiones": round(inversiones_total, 2),
        "deuda_msi": round(conv(deuda_msi), 2),
        "patrimonio_neto": round(patrimonio, 2),
        # El disponible es lo que hay HOY: un ingreso o un gasto con fecha futura no se ha recibido ni salido todavía (entra como «por recibir» o «comprometido»)
        "periodo": _periodo_en_moneda(calcular_periodo_actual(conn, hoy, balance_disponible_a_fecha(cursor, hoy.isoformat())), conv),
        "periodos": _periodos_en_moneda(calcular_periodos(conn, hoy)["periodos"], conv),
    }


def _periodos_en_moneda(periodos: list, conv) -> list:
    for p in periodos:
        for grupo in ("ingresos", "gastos"):
            for clave, valor in p[grupo].items():
                p[grupo][clave] = round(conv(valor), 2)
        for clave in ("metas", "remanente", "saldo_inicial", "saldo_final"):
            p[clave] = round(conv(p[clave]), 2)
        for e in p["eventos"]:
            e["monto"] = round(conv(e["monto"]), 2)
    return periodos


def _periodo_en_moneda(periodo: Dict[str, Any], conv) -> Dict[str, Any]:
    for clave in ("disponible", "comprometido", "por_recibir", "libre"):
        periodo[clave] = round(conv(periodo[clave]), 2)
    for e in periodo["eventos"]:
        e["monto"] = round(conv(e["monto"]), 2)
    if periodo["cobro"]:
        periodo["cobro"]["monto"] = round(conv(periodo["cobro"]["monto"]), 2)
    return periodo
