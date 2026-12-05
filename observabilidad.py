"""
observabilidad.py - Registro de fallos en formato JSON, una línea por evento.

Un único archivo rotativo en data/logs/app.log (o en FINANZAS_LOG_DIR). Cada línea trae:
ts, nivel, evento, mensaje y, según el caso, id_peticion, metodo, ruta, estado, duracion_ms,
usuario_id, excepcion y traza. Nunca se registran contraseñas, tokens, cuerpos de petición,
importes ni la cadena de consulta de la URL.

Si el archivo no se puede abrir o escribir, el registro sigue por stderr y la petición no se rompe.
"""
import json
import logging
import os
import sys
import time
import traceback
import uuid
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler

from fastapi import Request
from fastapi.responses import JSONResponse

from database import DATA_DIR
from security import decode_access_token

NOMBRE_LOGGER = "finanzas"
ARCHIVO_LOG = "app.log"
TAMANO_MAXIMO_BYTES = 5 * 1024 * 1024
ARCHIVOS_CONSERVADOS = 5  # app.log.1 … app.log.5: el disco queda acotado a unos 30 MB

CAMPOS_EXTRA = ("id_peticion", "metodo", "ruta", "estado", "duracion_ms", "usuario_id", "tipo", "origen", "linea", "codigo")
MAXIMO_TEXTO = 300
MAXIMO_TRAZA = 4000

logger = logging.getLogger(NOMBRE_LOGGER)

UMBRAL_LENTA_MS = 1500
# Respuestas con las que la app dice que no a propósito: petición válida que una regla no deja pasar (400 y 409),
# o datos que no cumplen (422). Un 400 también puede ser una petición mal formada: entonces el código es «otro».
ESTADOS_RECHAZO = (400, 409, 422)

# Fragmento del mensaje (en minúsculas) -> código corto y estable. El orden importa: el primero que coincide gana.
# El registro guarda el código, nunca el mensaje: los mensajes llevan importes y fechas del usuario.
CODIGOS_RECHAZO = (
    ("fondos insuficientes", "fondos_insuficientes"),
    ("gasto fijo sin contar con al menos un ingreso fijo", "fijo_sin_ingreso"),
    ("ingresos fijos recurrentes no son suficientes", "fijo_supera_ingresos"),
    ("eliminar este ingreso fijo porque", "ingreso_fijo_sostiene_gastos"),
    ("eliminar este ingreso", "ingreso_respalda_gastos"),
    ("modificar este ingreso", "ingreso_respalda_gastos"),
    ("disponibles de su ingreso", "capacidad_pago"),
    ("suman más que su ingreso", "capacidad_pago"),
    ("no tiene el pago", "pago_inactivo"),
    ("no puedes guardar dinero que no tienes", "deposito_sin_fondos"),
    ("no puedes retirar más", "retiro_excede_meta"),
    ("no puedes eliminar un apartado con saldo", "meta_con_saldo"),
    ("ya existe un apartado", "nombre_repetido"),
    ("una meta requiere un monto", "meta_sin_monto"),
    ("demasiado pequeña para repartirla", "compra_msi_muy_pequena"),
)


def codigo_de_rechazo(detalle) -> str:
    """Código corto del motivo de un rechazo por reglas, a partir del mensaje. «otro» si no se reconoce."""
    if not isinstance(detalle, str):
        return "validacion"
    minusculas = detalle.lower()
    for fragmento, codigo in CODIGOS_RECHAZO:
        if fragmento in minusculas:
            return codigo
    return "otro"


class FormatoJson(logging.Formatter):
    """Una línea JSON por registro. Los campos opcionales solo aparecen si el evento los trae."""

    def format(self, record):
        datos = {
            "ts": datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec="seconds"),
            "nivel": record.levelname,
            "evento": getattr(record, "evento", "general"),
            "mensaje": record.getMessage()[:MAXIMO_TEXTO],
        }
        for campo in CAMPOS_EXTRA:
            valor = getattr(record, campo, None)
            if valor is not None:
                datos[campo] = valor
        if record.exc_info:
            datos["excepcion"] = f"{record.exc_info[0].__name__}: {str(record.exc_info[1])[:MAXIMO_TEXTO]}"
            datos["traza"] = "".join(traceback.format_exception(*record.exc_info))[-MAXIMO_TRAZA:]
        return json.dumps(datos, ensure_ascii=False, default=str)


def configurar(directorio: str) -> str:
    """Conecta el logger al archivo de ese directorio. Devuelve la ruta usada, o 'stderr' si no se pudo abrir."""
    for existente in list(logger.handlers):
        logger.removeHandler(existente)
        existente.close()
    logger.setLevel(logging.INFO)
    logger.propagate = False

    try:
        os.makedirs(directorio, exist_ok=True)
        ruta = os.path.join(directorio, ARCHIVO_LOG)
        manejador = RotatingFileHandler(
            ruta, maxBytes=TAMANO_MAXIMO_BYTES, backupCount=ARCHIVOS_CONSERVADOS, encoding="utf-8"
        )
        destino = ruta
    except OSError as error:
        manejador = logging.StreamHandler(sys.stderr)
        destino = "stderr"
        print(f"[LOG] No se pudo abrir el registro en {directorio}: {error}. Se escribe por stderr.", file=sys.stderr)

    manejador.setFormatter(FormatoJson())
    logger.addHandler(manejador)
    return destino


def directorio_por_defecto() -> str:
    """FINANZAS_LOG_DIR si está definida (pruebas y despliegues); si no, data/logs."""
    return os.environ.get("FINANZAS_LOG_DIR") or os.path.join(DATA_DIR, "logs")


def ubicacion_del_error(error: BaseException, marcos: int = 3) -> str:
    """Dónde falló una excepción (archivo:línea función, de adentro hacia afuera) SIN su texto: el texto de un error puede traer datos de la cuenta, el
    lugar no. Sirve para investigar un fallo que se registra solo por su tipo."""
    pila = traceback.extract_tb(error.__traceback__)[-marcos:]
    return " < ".join(f"{os.path.basename(m.filename)}:{m.lineno} {m.name}" for m in reversed(pila)) or "?"


def registrar_error_servidor(evento: str, mensaje: str, excepcion: BaseException = None, **campos):
    """Error del servidor con su traza. Sin excepción explícita, toma la que esté en curso dentro de un except."""
    exc_info = (type(excepcion), excepcion, excepcion.__traceback__) if excepcion else True
    logger.error(mensaje, exc_info=exc_info, extra={"evento": evento, **campos})


def _usuario_del_token(request: Request):
    """Id del usuario según la firma del token. Solo para el registro: la autorización la decide verify_token."""
    cabecera = request.headers.get("authorization", "")
    if not cabecera.lower().startswith("bearer "):
        return None
    payload = decode_access_token(cabecera[7:].strip())
    try:
        return int(payload["sub"]) if payload else None
    except (KeyError, TypeError, ValueError):
        return None


async def registrar_peticion(request: Request, call_next):
    """Asigna un id a cada petición, la registra si falla y responde 500 limpio si una excepción escapa."""
    id_peticion = uuid.uuid4().hex[:16]
    request.state.id_peticion = id_peticion
    inicio = time.perf_counter()
    base = {
        "id_peticion": id_peticion,
        "metodo": request.method,
        "ruta": request.url.path,
        "usuario_id": _usuario_del_token(request),
    }
    try:
        response = await call_next(request)
    except Exception:
        duracion = round((time.perf_counter() - inicio) * 1000, 1)
        registrar_error_servidor("error_servidor", "Excepción no controlada", estado=500, duracion_ms=duracion, **base)
        response = JSONResponse(status_code=500, content={"detail": "Error interno del servidor."})
    else:
        estado = response.status_code
        duracion = round((time.perf_counter() - inicio) * 1000, 1)
        if estado >= 500:
            logger.error("Respuesta de error del servidor", extra={"evento": "error_servidor", "estado": estado, "duracion_ms": duracion, **base})
        elif estado in (401, 403):
            logger.warning("Acceso rechazado", extra={"evento": "acceso_rechazado", "estado": estado, "duracion_ms": duracion, **base})
        elif estado in ESTADOS_RECHAZO:
            codigo = getattr(request.state, "codigo_rechazo", "otro")
            logger.info("Rechazo por reglas", extra={"evento": "rechazo_negocio", "estado": estado, "duracion_ms": duracion, "codigo": codigo, **base})
        if estado < 500 and duracion > UMBRAL_LENTA_MS:
            logger.info("Respuesta lenta", extra={"evento": "lenta", "estado": estado, "duracion_ms": duracion, **base})
    response.headers["X-Request-Id"] = id_peticion
    return response


def registrar_reporte_cliente(tipo: str, mensaje: str, **campos):
    """Fallo que detectó el navegador: JavaScript, promesa rechazada o respuesta 5xx de la API."""
    logger.error(mensaje, extra={"evento": "cliente", "tipo": tipo, **campos})
