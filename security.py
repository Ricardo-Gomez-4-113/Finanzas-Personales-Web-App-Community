"""
security.py - Capa de Seguridad, Criptografía y Middleware JWT para FastAPI

Este módulo implementa:
1. Hashing seguro de contraseñas con bcrypt (salt automático).
2. Generación y verificación de tokens JWT (algoritmo HS256).
3. Dependencias de seguridad para FastAPI:
   - verify_token: Valida el JWT y verifica que el usuario permanezca activo en master_db.
   - verify_admin: Valida que el rol del usuario sea estrictamente 'admin'.
   - get_tenant_db: Inyecta la conexión a la base de datos específica del tenant autenticado.
"""

import os
import threading
import secrets
import time
import hashlib
import hmac
import ipaddress
from datetime import datetime, timedelta, timezone
from typing import Optional, Dict, Any, Generator, List
import sqlite3
import bcrypt
import jwt
from fastapi import Depends, HTTPException, status, Request
from fastapi.security import OAuth2PasswordBearer
from database import get_tenant_conn
import master_db
from asistente.permisos import USO_ESCRITURA, permitido
from asistente.acceso import asistente_habilitado

# Cargar variables de entorno desde .env si existe en el directorio base
_env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
if os.path.exists(_env_path):
    try:
        with open(_env_path, "r", encoding="utf-8") as _f:
            for _line in _f:
                _line = _line.strip()
                if _line and not _line.startswith("#") and "=" in _line:
                    _k, _v = _line.split("=", 1)
                    os.environ.setdefault(_k.strip(), _v.strip().strip('"').strip("'"))
    except Exception:
        pass

# Clave secreta para firma de tokens JWT (ESTRICTAMENTE OBLIGATORIA)
JWT_PLACEHOLDERS = {
    "tu_clave_secreta_jwt_de_al_menos_32_caracteres_aleatorios",
    "tu_clave_hexadecimal_generada_aqui",
    "tu_clave_generada_aqui",
    "secret",
    "changeme",
    "admin",
    "",
}

SECRET_KEY = (os.environ.get("JWT_SECRET_KEY") or "").strip()
# La clave de ejemplo de .env.test está en el repositorio (es pública): solo se acepta en un entorno de pruebas declarado, nunca en un servidor accesible
_CLAVE_DE_EJEMPLO_PUBLICA = ("no-usar-en-produccion" in SECRET_KEY.lower() or "solo-para-pruebas" in SECRET_KEY.lower()) and os.environ.get("FINANZAS_MODO_PRUEBA") != "1"
if not SECRET_KEY or SECRET_KEY.lower() in JWT_PLACEHOLDERS or len(SECRET_KEY) < 32 or _CLAVE_DE_EJEMPLO_PUBLICA:
    raise RuntimeError(
        "\n"
        "===============================================================================\n"
        " [ERROR CRÍTICO DE SEGURIDAD] JWT_SECRET_KEY ES ESTRICTAMENTE OBLIGATORIA\n"
        "===============================================================================\n"
        " La variable de entorno 'JWT_SECRET_KEY' es obligatoria y debe tener al menos\n"
        " 32 caracteres seguros en el archivo .env.\n\n"
        " No se permite iniciar la aplicación sin esta clave porque firma los tokens de\n"
        " sesión de todos los usuarios.\n\n"
        " Para generar una clave criptográfica segura, ejecuta en tu terminal:\n"
        "   docker run --rm python:3.11-slim python3 -c \"import secrets; print(secrets.token_hex(32))\"\n"
        "   # o en tu terminal local: openssl rand -hex 32\n\n"
        " Luego asígnala en tu archivo .env:\n"
        "   JWT_SECRET_KEY=<tu_clave_generada>\n"
        "===============================================================================\n"
    )

ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_HOURS = 8

# Esquema OAuth2 con auto_error=False para personalizar la respuesta 401
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/auth/login", auto_error=False)

LIMITE_BYTES_CLAVE = 72  # bcrypt no acepta más: los acentos y la ñ ocupan dos bytes
MINIMO_CLAVE = 8         # caracteres

# Claves que cualquiera prueba primero; se comparan en minúsculas
CLAVES_COMUNES = frozenset({
    "12345678", "123456789", "1234567890", "11111111", "00000000", "12341234", "87654321", "123123123",
    "password", "password1", "password123", "passw0rd", "qwertyui", "qwerty123", "qwertyuiop", "abcd1234", "abc12345",
    "iloveyou", "admin123", "admin1234", "administrador", "contraseña", "contrasena", "contraseña1", "contrasena1",
    "contraseña123", "contrasena123", "finanzas", "finanzas1", "finanzas123", "finanzascloud", "letmein1", "welcome1",
})


def motivo_clave_debil(clave: Optional[str]) -> Optional[str]:
    """Por qué una contraseña no se acepta para guardar, o None si sirve. Una sola regla para el alta, el perfil, la
    recuperación, el administrador y la clave inicial; el login la usa para exigir el cambio de las que ya existían."""
    if clave is None or len(clave) < MINIMO_CLAVE:
        return f"La contraseña debe tener al menos {MINIMO_CLAVE} caracteres."
    if len(clave.encode("utf-8")) > LIMITE_BYTES_CLAVE:
        return "La contraseña es demasiado larga: los acentos y la ñ cuentan doble; usa una más corta."
    if not clave.strip():
        return "La contraseña no puede ser solo espacios."
    if clave.strip().lower() in CLAVES_COMUNES or len(set(clave)) == 1:
        return "Esa contraseña es de las más usadas; elige otra."
    return None


def clave_aceptable(clave: Optional[str]) -> Optional[str]:
    """Validador de Pydantic para contraseñas nuevas (ver `motivo_clave_debil`)."""
    motivo = motivo_clave_debil(clave) if clave is not None else None
    if motivo:
        raise ValueError(motivo)
    return clave


def clave_cabe_en_bcrypt(clave: Optional[str]) -> Optional[str]:
    """Validador de Pydantic para contraseñas nuevas: el tope de 72 se cuenta en bytes, no en caracteres.
    Sin esto, una clave de 40 eñes pasa `max_length=72` y bcrypt la rechaza con un 500."""
    if clave is not None and len(clave.encode("utf-8")) > LIMITE_BYTES_CLAVE:
        raise ValueError("La contraseña es demasiado larga: los acentos y la ñ cuentan doble; usa una más corta.")
    return clave


def hash_password(plain_password: str) -> str:
    """Genera un hash seguro utilizando bcrypt con salt automático."""
    pwd_bytes = plain_password.encode("utf-8")
    salt = bcrypt.gensalt(rounds=12)
    return bcrypt.hashpw(pwd_bytes, salt).decode("utf-8")

def verify_password(plain_password: str, hashed_password: str) -> bool:
    """Verifica si una contraseña en texto plano coincide con el hash almacenado."""
    try:
        return bcrypt.checkpw(
            plain_password.encode("utf-8"),
            hashed_password.encode("utf-8")
        )
    except Exception:
        return False

def create_access_token(data: Dict[str, Any], expires_delta: Optional[timedelta] = None) -> str:
    """
    Genera un token JWT firmado.
    Incluye en los claims: sub (user_id en string), username, role, db_name y timestamp exp.
    """
    to_encode = data.copy()
    if "sub" in to_encode:
        to_encode["sub"] = str(to_encode["sub"])
    now_utc = datetime.now(timezone.utc)
    if expires_delta:
        expire = now_utc + expires_delta
    else:
        expire = now_utc + timedelta(hours=ACCESS_TOKEN_EXPIRE_HOURS)
        
    to_encode.update({
        "exp": expire,
        "iat": now_utc
    })
    return jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)

def decode_access_token(token: str) -> Optional[Dict[str, Any]]:
    """Decodifica y valida la firma y vigencia de un token JWT."""
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        return payload
    except (jwt.PyJWTError, Exception):
        return None

def huella_clave(password_hash: str) -> str:
    """Huella corta del hash de contraseña. El token la lleva y deja de valer al cambiar la contraseña."""
    return hashlib.sha256(password_hash.encode("utf-8")).hexdigest()[:16]

def claims_sesion(user: Dict[str, Any]) -> Dict[str, Any]:
    """Claims del JWT de sesión. Incluye la huella de la contraseña para invalidar sesiones previas."""
    return {
        "sub": str(user["id"]),
        "username": user["username"],
        "role": user["role"],
        "db_name": user["db_name"],
        "email": user.get("email"),
        "pwd": huella_clave(user["password_hash"]),
        "jti": secrets.token_hex(16),   # identifica ESTA sesión: cerrarla (POST /auth/logout) la revoca sin tocar las demás
    }

HASH_SENUELO: Optional[str] = None

def hash_senuelo() -> str:
    """Hash de referencia para igualar el tiempo de login cuando el usuario no existe."""
    global HASH_SENUELO
    if HASH_SENUELO is None:
        HASH_SENUELO = hash_password("senuelo-sin-uso-real")
    return HASH_SENUELO

def _sirve_con_clave_debil(request: Request, user_id: int) -> bool:
    """Con una contraseña débil solo se puede ver la propia sesión y cambiar la propia contraseña (falla cerrado)."""
    ruta = getattr(request.scope.get("route"), "path", None)
    metodo = request.method.upper()
    if (metodo, ruta) in {("GET", "/auth/me"), ("PATCH", "/auth/profile")}:
        return True
    # El administrador edita su propio perfil por la ruta de administración; nunca la de otra persona
    return metodo == "PATCH" and ruta == "/admin/users/{user_id}" and str(request.path_params.get("user_id")) == str(user_id)


def verify_token(request: Request, token: Optional[str] = Depends(oauth2_scheme)) -> Dict[str, Any]:
    """
    Dependencia de seguridad que autentica al usuario:
    1. Verifica la presencia y firma del token Bearer.
    2. Comprueba la existencia y estado activo (is_active == 1) en master_db.
    3. Retorna la información actualizada del usuario.
    """
    cred_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Credenciales de autenticación inválidas o expiradas.",
        headers={"WWW-Authenticate": "Bearer"},
    )
    
    if not token:
        raise cred_exception
        
    payload = decode_access_token(token)
    if not payload:
        raise cred_exception
        
    # Un token del asistente solo sirve en las rutas de su lista blanca (falla cerrado: sin plantilla de ruta o con un uso desconocido, no pasa)
    uso = payload.get("uso")
    if uso is not None and not permitido(uso, request.method, getattr(request.scope.get("route"), "path", None)):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Este token solo sirve para las consultas del asistente.")

    # Un token de escritura pedido para una operación concreta (Telegram) solo sirve para esa: ni otra ruta ni otro id
    if uso == USO_ESCRITURA and payload.get("req") is not None and payload["req"] != f"{request.method.upper()} {request.url.path}":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Este token de escritura es de otra operación.")

    if uso == USO_ESCRITURA and not master_db.consumir_jti(payload.get("jti"), payload.get("exp")):   # ya pasó la lista blanca: una petición por token
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Este token de escritura ya se usó.")

    if uso is None and payload.get("jti") and master_db.sesion_revocada(payload["jti"]):
        raise cred_exception   # la persona cerró esta sesión: el token no vale aunque no haya vencido

    user_id = payload.get("sub")
    if not user_id:
        raise cred_exception
        
    try:
        user_id_int = int(user_id)
    except ValueError:
        raise cred_exception
        
    # Verificar en master_db para revocar acceso inmediato si fue desactivado
    user = master_db.get_user_by_id(user_id_int)
    if not user:
        raise cred_exception
    # Un cambio de contraseña invalida los tokens emitidos antes
    if payload.get("pwd") != huella_clave(user["password_hash"]):
        raise cred_exception
        
    if not user.get("is_active"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Tu cuenta ha sido desactivada por el administrador."
        )
    if uso is not None and not asistente_habilitado(user):   # apagar el asistente mata también los tokens que ya se emitieron
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="El asistente está desactivado para esta cuenta.")

    if user.get("clave_debil") and not _sirve_con_clave_debil(request, user_id_int):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Tu contraseña es demasiado corta o muy común. Cámbiala para continuar.")

    sub_status = user.get("subscription_status", "active")
    if sub_status in ("suspended", "cancelled"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Tu suscripción se encuentra suspendida o cancelada. Contacta al soporte."
        )
        
    return {
        "id": user["id"],
        "sub": str(user["id"]),
        "username": user["username"],
        "role": user["role"],
        "db_name": user["db_name"],
        "db_path": user.get("db_path", ""),
        "email": user.get("email"),
        "is_active": user["is_active"],
        "subscription_status": sub_status,
        "debe_cambiar_clave": bool(user.get("clave_debil")),
    }

def verify_admin(current_user: Dict[str, Any] = Depends(verify_token)) -> Dict[str, Any]:
    """Dependencia que valida que el usuario autenticado posea estrictamente el rol 'admin'."""
    if current_user.get("role") != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Acceso restringido exclusivamente a administradores."
        )
    return current_user

# Rutas que mueven dinero. Una petición que ESCRIBE en ellas abre la transacción con BEGIN IMMEDIATE desde el principio: lo que valida (saldo,
# versión, meta cumplida) y lo que escribe quedan en el mismo bloqueo. Sin él, dos peticiones simultáneas (doble clic, dos pestañas) validaban las dos
# contra el mismo saldo y entraban las dos: el saldo quedaba negativo o una meta guardaba dinero sin movimiento.
PREFIJOS_QUE_ESCRIBEN_DINERO = ("/api/transacciones", "/api/apartados", "/api/recurrentes", "/api/presupuesto")
METODOS_QUE_ESCRIBEN = ("POST", "PUT", "PATCH", "DELETE")


def iniciar_escritura(conn: sqlite3.Connection) -> None:
    """Abre una transacción de escritura si no hay una abierta (la dependencia `get_tenant_db` ya la abre en las rutas de dinero)."""
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")


def get_tenant_db(request: Request, current_user: Dict[str, Any] = Depends(verify_token)) -> Generator[sqlite3.Connection, None, None]:
    """
    Dependencia FastAPI que resuelve dinámicamente la conexión a la base de datos
    específica del tenant autenticado ('data/tenants/{db_name}') gestionada por el caché LRU.
    Garantiza rollback automático en caso de error y liberación adecuada.
    En las rutas de dinero que escriben abre la transacción con BEGIN IMMEDIATE (ver PREFIJOS_QUE_ESCRIBEN_DINERO).
    """
    db_name = current_user["db_name"]
    conn = get_tenant_conn(db_name)
    try:
        if request.method in METODOS_QUE_ESCRIBEN and request.url.path.startswith(PREFIJOS_QUE_ESCRIBEN_DINERO):
            try:
                iniciar_escritura(conn)
            except sqlite3.OperationalError:
                raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="La base de datos está ocupada. Intenta de nuevo en un momento.")
        yield conn
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        try:
            conn.close()
        except Exception:
            pass


# Control en memoria de intentos fallidos de autenticación (freno anti fuerza bruta)
_intentos_fallidos_login: Dict[str, List[float]] = {}
# Comprobar y anotar un intento es un solo paso: peticiones concurrentes no lo pueden entrelazar
_candado_login = threading.Lock()

_MAX_CLAVES_LOGIN = 10000
_VENTANA_LOGIN_SEG = 300
_MAX_INTENTOS_LOGIN = 5
# Tope por IP entre todas las cuentas: frena el password spraying (una contraseña común en muchas cuentas)
_MAX_INTENTOS_IP_LOGIN = 20

def _purgar_intentos(ahora: float) -> None:
    """Quita claves vencidas y, si siguen siendo demasiadas, descarta primero las que no están bloqueadas.
    Una clave con el límite agotado no se expulsa: si pudiera expulsarse, un flujo de claves nuevas
    reiniciaría el contador de un ataque en curso."""
    for k in list(_intentos_fallidos_login):
        vivos = [t for t in _intentos_fallidos_login[k] if ahora - t < _VENTANA_LOGIN_SEG]
        if vivos:
            _intentos_fallidos_login[k] = vivos
        else:
            del _intentos_fallidos_login[k]
    if len(_intentos_fallidos_login) >= _MAX_CLAVES_LOGIN:
        sin_bloqueo = sorted(
            (k for k, v in _intentos_fallidos_login.items() if len(v) < _MAX_INTENTOS_LOGIN),
            key=lambda c: _intentos_fallidos_login[c][-1],
        )
        for k in sin_bloqueo[: _MAX_CLAVES_LOGIN // 2]:
            del _intentos_fallidos_login[k]

def _expulsar_de_la_categoria_mas_llena() -> None:
    """Con el contador lleno de claves que ya agotaron su tope, quien llega de último recibía un 429 aunque no hubiera hecho nada (el administrador con
    su clave correcta, una persona que se registra). Las claves se agrupan por su categoría (lo que va antes de los primeros «:»: `diagnostico`,
    `ip-login`, `registro-ip`...) y se expulsa el cuarto más viejo de la que más tiene: quien inunda una ruta barata llena SU categoría y es lo que pierde,
    no los topes de las demás. Debe llamarse con `_candado_login` tomado."""
    categorias: Dict[str, List[str]] = {}
    for clave in _intentos_fallidos_login:
        categorias.setdefault(clave.split(":", 1)[0], []).append(clave)
    # Los topes por cuenta y el de tokens de escritura no se expulsan primero: borrarlos reiniciaría el contador de una cuenta que se está atacando
    protegidas = {c for c in categorias if c.endswith("-cuenta") or c.startswith("token-escritura")}
    candidatas = {c: v for c, v in categorias.items() if c not in protegidas} or categorias
    llena = max(candidatas.values(), key=len)
    llena.sort(key=lambda c: _intentos_fallidos_login[c][-1] if _intentos_fallidos_login[c] else 0.0)
    # Al menos el 5 % del total, para no recorrer 10,000 claves bajo el candado en cada petición durante un ataque
    for clave in llena[: min(len(llena), max(1, len(llena) // 4, _MAX_CLAVES_LOGIN // 20))]:
        del _intentos_fallidos_login[clave]


def reservar_intento_login(clave: str, limite: int = _MAX_INTENTOS_LOGIN) -> float:
    """Comprueba el límite y anota el intento en un solo paso, antes de verificar la contraseña.
    Así una ráfaga concurrente no evalúa más de _MAX_INTENTOS_LOGIN contraseñas por ventana."""
    ahora = time.time()
    with _candado_login:
        intentos = [t for t in _intentos_fallidos_login.get(clave, []) if ahora - t < _VENTANA_LOGIN_SEG]
        if len(intentos) >= limite:
            _intentos_fallidos_login[clave] = intentos
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Demasiados intentos fallidos. Por seguridad, espera 5 minutos antes de volver a intentar."
            )
        if clave not in _intentos_fallidos_login and len(_intentos_fallidos_login) >= _MAX_CLAVES_LOGIN:
            _purgar_intentos(ahora)
            if len(_intentos_fallidos_login) >= _MAX_CLAVES_LOGIN:
                _expulsar_de_la_categoria_mas_llena()   # lleno de claves con el tope agotado: se hace lugar en vez de bloquear a todo el mundo
        intentos.append(ahora)
        _intentos_fallidos_login[clave] = intentos
        return ahora

def reservar_cupo_cuenta(accion: str, user_id: int) -> bool:
    """Tope por cuenta para una acción de recuperación, sin importar la IP ni el identificador usado
    (nombre de usuario o correo). Devuelve False si la cuenta agotó su cupo en la ventana."""
    try:
        reservar_intento_login(f"{accion}-cuenta:{user_id}")
        return True
    except HTTPException:
        return False

def devolver_intento_login(clave: str, marca: float) -> None:
    """Quita un intento reservado que terminó bien. Así solo cuentan los fallos para el tope."""
    with _candado_login:
        intentos = _intentos_fallidos_login.get(clave)
        if intentos and marca in intentos:
            intentos.remove(marca)
            if not intentos:
                _intentos_fallidos_login.pop(clave, None)

def clave_bloqueada(clave: str, limite: int = _MAX_INTENTOS_LOGIN) -> bool:
    """¿Esta clave ya agotó su cupo en la ventana? Consulta sin anotar ningún intento."""
    ahora = time.time()
    with _candado_login:
        return len([t for t in _intentos_fallidos_login.get(clave, []) if ahora - t < _VENTANA_LOGIN_SEG]) >= limite

def reservar_intento_login_ip(ip: str) -> float:
    """Tope de intentos desde una IP, sin importar la cuenta probada."""
    return reservar_intento_login(f"ip-login:{ip}", limite=_MAX_INTENTOS_IP_LOGIN)

def devolver_intento_login_ip(ip: str, marca: float) -> None:
    devolver_intento_login(f"ip-login:{ip}", marca)

# Tope por cuenta: sin importar desde cuántas IPs se pruebe. El tope por IP y usuario frena a quien insiste desde un lugar; este frena a
# quien reparte las pruebas entre muchas IPs. Solo cuentan los fallos; una contraseña correcta los limpia.
_VENTANA_CUENTA_SEG = 3600
_MAX_FALLOS_CUENTA = 40
_fallos_por_cuenta: Dict[str, List[float]] = {}


def _clave_cuenta(nombre: str) -> str:
    return (nombre or "").strip().lower()


def cuenta_con_demasiados_fallos(nombre: str) -> bool:
    ahora = time.time()
    with _candado_login:
        vivos = [t for t in _fallos_por_cuenta.get(_clave_cuenta(nombre), []) if ahora - t < _VENTANA_CUENTA_SEG]
        return len(vivos) >= _MAX_FALLOS_CUENTA


def anotar_fallo_de_cuenta(nombre: str) -> None:
    """Se anota también para nombres que no existen, así el comportamiento no revela cuáles hay."""
    ahora = time.time()
    clave = _clave_cuenta(nombre)
    with _candado_login:
        if clave not in _fallos_por_cuenta and len(_fallos_por_cuenta) >= _MAX_CLAVES_LOGIN:
            for k in [k for k, v in _fallos_por_cuenta.items() if not any(ahora - t < _VENTANA_CUENTA_SEG for t in v)]:
                del _fallos_por_cuenta[k]
            if len(_fallos_por_cuenta) >= _MAX_CLAVES_LOGIN:   # lleno de nombres vivos: se descartan los más viejos
                for k in sorted(_fallos_por_cuenta, key=lambda k: max(_fallos_por_cuenta[k]))[: _MAX_CLAVES_LOGIN // 2]:
                    del _fallos_por_cuenta[k]
        _fallos_por_cuenta[clave] = [t for t in _fallos_por_cuenta.get(clave, []) if ahora - t < _VENTANA_CUENTA_SEG] + [ahora]


def limpiar_fallos_de_cuenta(nombre: str) -> None:
    with _candado_login:
        _fallos_por_cuenta.pop(_clave_cuenta(nombre), None)


def limpiar_fallos_login(clave: str):
    with _candado_login:
        _intentos_fallidos_login.pop(clave, None)


def es_ip_privada_o_loopback(ip_str: str) -> bool:
    """Verifica de forma segura si una dirección IP pertenece a rangos de loopback o red privada interna."""
    try:
        ip = ipaddress.ip_address(ip_str)
        return ip.is_loopback or ip.is_private
    except ValueError:
        return False


# Proxies cuya cabecera CF-Connecting-IP se acepta: solo el loopback del host y el gateway
# del bridge de Docker (por donde llega el tráfico de cloudflared hacia el contenedor).
def parsear_proxies(texto: str) -> list:
    """«127.0.0.1,172.16.0.0/12»: direcciones o rangos (CIDR). Lo que no se entiende se ignora: nunca se confía por error."""
    redes = []
    for trozo in (texto or "").split(","):
        trozo = trozo.strip()
        if not trozo:
            continue
        try:
            redes.append(ipaddress.ip_network(trozo, strict=False))
        except ValueError:
            continue
    return redes


# Por defecto, el loopback y los rangos de los bridges de Docker (172.16.0.0/12). El tráfico de cloudflared llega al contenedor por
# la puerta de enlace de la red de Docker, que cambia según la red (172.17.0.1, 172.21.0.1...): con una lista fija, el proxy no se
# reconocía y todos los visitantes compartían una sola IP en los límites de intentos. El puerto solo se publica en loopback.
_PROXIES_CONFIABLES = parsear_proxies(os.environ.get("TRUSTED_PROXY_IPS", "127.0.0.1,::1,172.16.0.0/12"))


def es_proxy_confiable(direct_ip: str, redes=None) -> bool:
    try:
        direccion = ipaddress.ip_address(direct_ip)
    except ValueError:
        return False
    return any(direccion in red for red in (_PROXIES_CONFIABLES if redes is None else redes))

_AVISADO_SIN_CABECERA = False


def _ip_normalizada(texto: str) -> Optional[str]:
    """La IP en su forma única (mayúsculas, ceros y `::ffff:1.2.3.4` dan lo mismo), o None si no es una IP."""
    try:
        ip = ipaddress.ip_address((texto or "").strip())
    except ValueError:
        return None
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return str(ip)


def obtener_ip_cliente(request: Request) -> str:
    """
    Resuelve la dirección IP real del cliente detrás de un proxy reverso de confianza.

    1. Si la conexión TCP directa (request.client.host) viene de un proxy confiable (loopback o redes privadas/Docker) Y se definió
       IP_CABECERA_CLIENTE, se lee esa cabecera: `CF-Connecting-IP` si hay Cloudflare delante, `X-Real-IP` o `X-Forwarded-For` con un
       nginx o Caddy propio. Sin esa variable no se lee ninguna cabecera: un proxy que no borra la del visitante dejaría que escogiera su IP.
    2. En `X-Forwarded-For` (y si la cabecera viene repetida) vale la ÚLTIMA dirección: la que añadió nuestro proxy.
    3. Si no hay proxy confiable, o la cabecera falta o no es una IP, se usa la conexión directa.
    """
    global _AVISADO_SIN_CABECERA
    direct_ip = request.client.host if request.client else "unknown"
    if es_proxy_confiable(direct_ip):
        nombre = (os.environ.get("IP_CABECERA_CLIENTE") or "").strip()
        if nombre:
            lineas = request.headers.getlist(nombre) if hasattr(request.headers, "getlist") else [request.headers.get(nombre) or ""]
            valor = ",".join(x for x in lineas if x)
            ip = _ip_normalizada(valor.split(",")[-1]) if valor else None
            if ip:
                return ip
            if not _AVISADO_SIN_CABECERA:   # una vez por proceso: con un proxy mal configurado todos los visitantes comparten una sola IP
                _AVISADO_SIN_CABECERA = True
                print(f"[SEGURIDAD AVISO] La conexión viene de un proxy de confianza pero la cabecera {nombre} falta o no trae una IP válida: "
                      "se usa la IP del proxy y los topes por IP se vuelven globales. Revisa la configuración del proxy.", flush=True)
    return direct_ip


def ip_para_topes(ip: str) -> str:
    """La IP tal como se cuenta en los topes de intentos: una IPv6 se agrupa por su red /64 (un hogar o un móvil recibe 2^64 direcciones y cambiarlas es
    gratis: con la dirección completa el tope por IP no frenaba nada); una IPv4 se queda igual. Tiene la misma forma que `huella_ip` usa para IPv6,
    así que pasarla por `huella_ip` da la misma huella que la dirección original."""
    normal = _ip_normalizada(ip)
    if normal and ":" in normal:
        return str(ipaddress.ip_network(f"{normal}/64", strict=False))
    return normal or ip


def huella_ip(ip: str) -> str:
    """Una IP no se guarda tal cual: se guarda su huella (HMAC con una clave derivada de la del servidor). Las IPv6 de una misma red /64
    (un hogar, un móvil) comparten huella: sus direcciones temporales cambian solas."""
    normal = _ip_normalizada(ip)
    if normal and ":" in normal:
        normal = str(ipaddress.ip_network(f"{normal}/64", strict=False))
    clave = hashlib.sha256(b"huella-ip:" + SECRET_KEY.encode("utf-8")).digest()
    return hmac.new(clave, (normal or ip or "").encode("utf-8"), hashlib.sha256).hexdigest()[:32]
