"""
master_db.py - Gestión de la Base de Datos Maestra (auth_master.db) y Usuarios Multi-Tenant

Este módulo centraliza:
1. El esquema de la base de datos central maestra ('data/auth_master.db').
2. La gestión de usuarios, credenciales hasheadas con bcrypt y estado de suscripción ('active', 'suspended', 'trial').
3. El registro de tokens OTP efímeros con tiempo de expiración y límites de reintentos.
4. El mapeo y almacenamiento de rutas físicas de archivos (/data/tenants/user_{id}.db).
5. Configuración obligatoria de PRAGMAs (WAL, NORMAL, foreign_keys=ON, busy_timeout=5000) en cada conexión.
6. Aprovisionamiento seguro del primer Administrador y migración transparente de bases de datos heredadas.
"""

import os
import shutil
import hmac
import sqlite3
import time
from datetime import datetime, timedelta
from typing import Optional, List, Dict, Any, Tuple
from database import (
    DATA_DIR, 
    TENANTS_DIR, 
    get_tenant_path, 
    get_tenant_path_by_id, 
    provision_tenant_db, 
    init_tenant_db,
    configure_sqlite_pragmas,
    olvidar_tenant
)

# =============================================================================
# 1. CONSTANTES Y RUTAS DE LA BASE MAESTRA
# =============================================================================

AUTH_MASTER_DB_NAME = "auth_master.db"
AUTH_MASTER_DB_PATH = os.path.join(DATA_DIR, AUTH_MASTER_DB_NAME)

# Alias de compatibilidad hacia atrás
MASTER_DB_PATH = AUTH_MASTER_DB_PATH
LEGACY_MASTER_DB_PATH = os.path.join(DATA_DIR, "master.db")


# =============================================================================
# 2. CONEXIÓN A LA BASE CENTRAL MAESTRA CON PRAGMAS OBLIGATORIOS
# =============================================================================

def get_master_conn() -> sqlite3.Connection:
    """
    Crea y retorna una conexión a la base de datos central maestra (auth_master.db)
    configurada obligatoriamente con los PRAGMAs del estándar institucional:
    - journal_mode = WAL
    - synchronous = NORMAL
    - foreign_keys = ON
    - busy_timeout = 15000
    """
    os.makedirs(DATA_DIR, exist_ok=True)
    conn = sqlite3.connect(AUTH_MASTER_DB_PATH, timeout=15.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    configure_sqlite_pragmas(conn)
    return conn


# =============================================================================
# 3. INICIALIZACIÓN Y MIGRACIONES DE LA BASE MAESTRA (auth_master.db)
# =============================================================================

def init_master_db() -> None:
    """
    Inicializa el esquema de la base de datos central maestra 'auth_master.db':
    - Migra datos transparentemente desde el archivo legacy 'master.db' si existe.
    - Crea la tabla 'users' con control de suscripción y rutas de archivos de tenant.
    - Crea la tabla 'password_resets' para tokens de seguridad OTP.
    - Crea índices de alto rendimiento sobre username, email y estado de suscripción.
    """
    os.makedirs(DATA_DIR, exist_ok=True)

    # Migración transparente: si existe master.db anterior pero no auth_master.db, copiarlo
    if os.path.exists(LEGACY_MASTER_DB_PATH) and not os.path.exists(AUTH_MASTER_DB_PATH):
        try:
            shutil.copy2(LEGACY_MASTER_DB_PATH, AUTH_MASTER_DB_PATH)
            # Copiar también archivos WAL y SHM si existen
            for ext in ("-wal", "-shm"):
                leg_ext = f"{LEGACY_MASTER_DB_PATH}{ext}"
                if os.path.exists(leg_ext):
                    shutil.copy2(leg_ext, f"{AUTH_MASTER_DB_PATH}{ext}")
        except Exception:
            pass

    conn = get_master_conn()
    try:
        cursor = conn.cursor()

        # -------------------------------------------------------------
        # Tabla: users (usuarios, credenciales, suscripción y rutas de BD)
        # -------------------------------------------------------------
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL UNIQUE COLLATE NOCASE,
                password_hash TEXT NOT NULL,
                role TEXT CHECK(role IN ('admin', 'user')) NOT NULL DEFAULT 'user',
                is_active INTEGER NOT NULL DEFAULT 1,
                subscription_status TEXT NOT NULL DEFAULT 'active',
                db_name TEXT NOT NULL UNIQUE,
                db_path TEXT NOT NULL DEFAULT '',
                email TEXT DEFAULT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                last_login TIMESTAMP DEFAULT NULL,
                login_count INTEGER NOT NULL DEFAULT 0
            )
        """)

        # Migraciones defensivas para bases de datos existentes
        try:
            cursor.execute("ALTER TABLE users ADD COLUMN subscription_status TEXT NOT NULL DEFAULT 'active';")
        except sqlite3.OperationalError:
            pass

        try:
            cursor.execute("ALTER TABLE users ADD COLUMN db_path TEXT NOT NULL DEFAULT '';")
        except sqlite3.OperationalError:
            pass

        # Interruptor del administrador: 1 = la cuenta puede usar el asistente (Telegram y web), 0 = no
        try:
            cursor.execute("ALTER TABLE users ADD COLUMN asistente_activo INTEGER NOT NULL DEFAULT 1;")
        except sqlite3.OperationalError as error:
            if "duplicate column" not in str(error).lower():
                raise

        try:
            cursor.execute("ALTER TABLE users ADD COLUMN email TEXT DEFAULT NULL;")
        except sqlite3.OperationalError:
            pass

        # 1 = la contraseña con la que entró por última vez no cumple la regla vigente: solo puede cambiarla
        try:
            cursor.execute("ALTER TABLE users ADD COLUMN clave_debil INTEGER NOT NULL DEFAULT 0;")
        except sqlite3.OperationalError as error:
            if "duplicate column" not in str(error).lower():
                raise

        # Poblar db_path para cualquier fila existente donde esté vacío
        rows_without_path = cursor.execute("SELECT id, db_name FROM users WHERE db_path IS NULL OR db_path = ''").fetchall()
        for r in rows_without_path:
            p = get_tenant_path(r["db_name"])
            cursor.execute("UPDATE users SET db_path = ? WHERE id = ?", (p, r["id"]))

        # -------------------------------------------------------------
        # Tabla: password_resets (tokens OTP de recuperación)
        # -------------------------------------------------------------
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS password_resets (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                code TEXT NOT NULL,
                expires_at TIMESTAMP NOT NULL,
                used INTEGER NOT NULL DEFAULT 0,
                attempts INTEGER NOT NULL DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users (id)
            )
        """)

        try:
            cursor.execute("ALTER TABLE password_resets ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0;")
        except sqlite3.OperationalError:
            pass

        # Comentarios que los usuarios envían desde su menú. user_id queda NULL si la cuenta se elimina.
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS comentarios (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                tipo TEXT NOT NULL,
                mensaje TEXT NOT NULL,
                contexto TEXT,
                creado_en TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                leido INTEGER NOT NULL DEFAULT 0,
                FOREIGN KEY (user_id) REFERENCES users (id)
            )
        """)

        # Asistente en Telegram: un chat privado por cuenta. El código de vinculación se guarda solo como hash y se usa una vez.
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS telegram_vinculos (
                user_id INTEGER PRIMARY KEY,
                chat_id INTEGER NOT NULL UNIQUE,
                username TEXT,
                huella_clave TEXT NOT NULL,
                creado_en TEXT NOT NULL,
                ultimo_uso TEXT,
                FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS telegram_codigos (
                codigo_hash TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                vence_en TEXT NOT NULL,
                usado INTEGER NOT NULL DEFAULT 0,
                creado_en TEXT NOT NULL,
                FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE
            )
        """)

        # Uso diario del asistente por cuenta (mensajes, tokens, fotos/audios): un solo cupo para todos los canales y servicios
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS asistente_uso (
                user_id INTEGER NOT NULL,
                dia TEXT NOT NULL,
                mensajes INTEGER NOT NULL DEFAULT 0,
                tokens INTEGER NOT NULL DEFAULT 0,
                medios INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (user_id, dia),
                FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE
            )
        """)

        # Tokens de escritura del asistente ya usados: cada uno sirve para UNA petición (aunque un servicio comprometido lo tenga 20 s)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS asistente_jti (
                jti TEXT PRIMARY KEY,
                vence INTEGER NOT NULL
            )
        """)

        # Sesiones cerradas a propósito: el token de una sesión cerrada deja de valer aunque no haya vencido (8 h). Se guarda su identificador hasta que venza.
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS sesiones_revocadas (
                jti TEXT PRIMARY KEY,
                vence INTEGER NOT NULL
            )
        """)

        # Tareas que la app hace sola: una fila por tarea con su candado (`hasta`) y cuándo corrió por última vez. Así, aunque haya varios procesos,
        # una ronda corre a la vez y no se repite antes de tiempo.
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS tareas_programadas (
                nombre TEXT PRIMARY KEY,
                hasta REAL NOT NULL DEFAULT 0,
                ultima REAL NOT NULL DEFAULT 0
            )
        """)

        # Desde qué direcciones (su huella, no la IP) ha entrado bien cada cuenta: si alguien le bloquea el acceso a propósito a base de
        # contraseñas incorrectas, quien entra desde un lugar conocido no se queda fuera
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS ips_conocidas (
                user_id INTEGER NOT NULL,
                huella TEXT NOT NULL,
                visto_en TEXT NOT NULL,
                PRIMARY KEY (user_id, huella)
            )
        """)

        # Índices optimizados
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_users_username ON users(username);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_users_email ON users(email);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_users_subscription ON users(subscription_status);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_resets_user_code ON password_resets(user_id, code);")
    
        conn.commit()
    finally:
        conn.close()


# =============================================================================
# 4. CONSULTAS DE USUARIOS Y AUTENTICACIÓN
# =============================================================================

def get_user_by_username(username: str) -> Optional[Dict[str, Any]]:
    """Busca un usuario por su nombre de usuario (insensible a mayúsculas)."""
    conn = get_master_conn()
    try:
        cursor = conn.cursor()
        row = cursor.execute("SELECT * FROM users WHERE username = ?", (username.strip(),)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()

def get_user_by_identifier(identifier: str) -> Optional[Dict[str, Any]]:
    """Busca un usuario por su nombre de usuario o por su dirección de correo electrónico."""
    ident = identifier.strip()
    conn = get_master_conn()
    try:
        cursor = conn.cursor()
        row = cursor.execute(
            """
            SELECT * FROM users 
            WHERE LOWER(username) = LOWER(?) OR (email IS NOT NULL AND LOWER(email) = LOWER(?))
            ORDER BY (LOWER(username) = LOWER(?)) DESC
            LIMIT 1
            """,
            (ident, ident, ident)
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()

def get_user_by_id(user_id: int) -> Optional[Dict[str, Any]]:
    """Busca un usuario por su ID único."""
    conn = get_master_conn()
    try:
        cursor = conn.cursor()
        row = cursor.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


# =============================================================================
# 5. GESTIÓN DE TOKENS OTP (ONE-TIME PASSWORDS)
# =============================================================================

def count_recent_reset_requests(user_id: int, hours: int = 24) -> int:
    """Cuenta cuántas solicitudes de código OTP de restablecimiento ha generado el usuario en las últimas N horas."""
    limite = (datetime.now() - timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S")
    conn = get_master_conn()
    try:
        cursor = conn.cursor()
        row = cursor.execute(
            "SELECT COUNT(*) as total FROM password_resets WHERE user_id = ? AND created_at >= ?",
            (user_id, limite)
        ).fetchone()
        return row["total"] if row else 0
    finally:
        conn.close()

def _huella_codigo(user_id: int, codigo: str) -> str:
    """El código se guarda con HMAC (clave del servidor + cuenta): una copia de la base no permite restablecer claves."""
    clave = (os.environ.get("JWT_SECRET_KEY") or "").encode("utf-8")
    return "h1:" + hmac.new(clave, f"recuperacion:{user_id}:{codigo.strip()}".encode("utf-8"), "sha256").hexdigest()

def marcar_clave_debil(user_id: int, debil: bool) -> None:
    conn = get_master_conn()
    try:
        conn.execute("UPDATE users SET clave_debil = ? WHERE id = ?", (1 if debil else 0, user_id))
        conn.commit()
    finally:
        conn.close()

def create_password_reset_code(user_id: int) -> str:
    """Genera y registra un código numérico aleatorio de 6 dígitos con vigencia de 15 minutos."""
    import secrets
    codigo = f"{secrets.randbelow(900000) + 100000}"
    ahora_dt = datetime.now()
    ahora_str = ahora_dt.strftime("%Y-%m-%d %H:%M:%S")
    expira = (ahora_dt + timedelta(minutes=15)).strftime("%Y-%m-%d %H:%M:%S")

    conn = get_master_conn()
    try:
        cursor = conn.cursor()
    
        # Limpieza automática: purgar códigos caducados o usados de más de 24 horas
        limite_limpieza = (ahora_dt - timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S")
        cursor.execute("DELETE FROM password_resets WHERE expires_at < ? OR (used = 1 AND created_at < ?)", (limite_limpieza, limite_limpieza))

        # Invalidar cualquier código anterior pendiente del usuario
        cursor.execute("UPDATE password_resets SET used = 1 WHERE user_id = ? AND used = 0", (user_id,))
        cursor.execute(
            "INSERT INTO password_resets (user_id, code, expires_at, used, attempts, created_at) VALUES (?, ?, ?, 0, 0, ?)",
            (user_id, _huella_codigo(user_id, codigo), expira, ahora_str)
        )
        conn.commit()
        return codigo
    finally:
        conn.close()

MENSAJE_CODIGO_INVALIDO = "El código es incorrecto, ya fue usado o expiró. Solicita uno nuevo."

def verify_reset_code(identifier: str, code: str) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """
    Valida el código de recuperación sin tocar la contraseña. Devuelve (usuario, None) si es válido
    o (None, mensaje_neutro) en cualquier otro caso: mismo mensaje para usuario inexistente y para
    código erróneo, para no revelar cuentas. El conteo de intentos ocurre en una transacción
    inmediata, así que ráfagas concurrentes no superan el límite.
    """
    user = get_user_by_identifier(identifier)
    ahora_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn = get_master_conn()
    try:
        cursor = conn.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        row = None
        if user:
            row = cursor.execute(
                "SELECT * FROM password_resets WHERE user_id = ? AND used = 0 AND expires_at >= ? ORDER BY id DESC LIMIT 1",
                (user["id"], ahora_str),
            ).fetchone()
        if not user or not row:
            conn.rollback()
            return None, MENSAJE_CODIGO_INVALIDO
        if hmac.compare_digest(_huella_codigo(user["id"], code).encode("utf-8"), str(row["code"]).encode("utf-8")):
            cursor.execute("UPDATE password_resets SET used = 1 WHERE id = ?", (row["id"],))
            conn.commit()
            return dict(user), None
        cursor.execute("UPDATE password_resets SET attempts = attempts + 1 WHERE id = ?", (row["id"],))
        cursor.execute("UPDATE password_resets SET used = 1 WHERE id = ? AND attempts >= 2", (row["id"],))
        conn.commit()
        return None, MENSAJE_CODIGO_INVALIDO
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

def update_user_password(user_id: int, password_hash: str) -> None:
    """Actualiza solo el hash de contraseña de un usuario."""
    conn = get_master_conn()
    try:
        conn.execute("UPDATE users SET password_hash = ?, clave_debil = 0 WHERE id = ?", (password_hash, user_id))
        conn.commit()
    finally:
        conn.close()

def create_user_entry(
    username: str, 
    password_hash: str, 
    role: str = 'user', 
    is_active: int = 1, 
    email: Optional[str] = None,
    subscription_status: str = 'active'
) -> Dict[str, Any]:
    """
    Crea un nuevo usuario en la base central maestra 'auth_master.db' y dispara el
    aprovisionamiento automático de su archivo físico independiente '/data/tenants/user_{id}.db'.
    """
    username_clean = username.strip()
    email_clean = email.strip() if (email and email.strip()) else None
    conn = get_master_conn()
    try:
        cursor = conn.cursor()

        if email_clean:
            existing_email = cursor.execute(
                "SELECT id FROM users WHERE LOWER(email) = LOWER(?)",
                (email_clean,)
            ).fetchone()
            if existing_email:
                raise ValueError(f"El correo electrónico '{email_clean}' ya está registrado en otra cuenta.")
    
        # 1. Insertar inicialmente para obtener el ID único
        cursor.execute(
            """
            INSERT INTO users (username, password_hash, role, is_active, subscription_status, db_name, db_path, email)
            VALUES (?, ?, ?, ?, ?, ?, '', ?)
            """,
            (username_clean, password_hash, role, is_active, subscription_status, f"temp_{os.urandom(4).hex()}", email_clean)
        )
        new_id = cursor.lastrowid
    
        # 2. Aprovisionar físicamente el tenant 'user_{id}.db' con PRAGMAs y migraciones
        db_name, db_path = provision_tenant_db(new_id)
    
        # 3. Guardar el nombre de archivo y la ruta física canónica en auth_master.db
        cursor.execute(
            "UPDATE users SET db_name = ?, db_path = ? WHERE id = ?",
            (db_name, db_path, new_id)
        )
        conn.commit()
    
        user_row = cursor.execute("SELECT * FROM users WHERE id = ?", (new_id,)).fetchone()
        return dict(user_row)
    finally:
        conn.close()

def update_login_activity(user_id: int, timestamp_str: str) -> None:
    """Registra la fecha/hora del último inicio de sesión e incrementa el contador de accesos."""
    conn = get_master_conn()
    try:
        cursor = conn.cursor()
        cursor.execute(
            """
            UPDATE users 
            SET last_login = ?, login_count = login_count + 1 
            WHERE id = ?
            """,
            (timestamp_str, user_id)
        )
        conn.commit()
    finally:
        conn.close()

def adquirir_tarea(nombre: str, lease_seg: float, intervalo_min_seg: float, ahora: Optional[float] = None) -> bool:
    """Toma el candado de una tarea programada: True si nadie la está corriendo (o su candado venció) y pasó el intervalo mínimo desde la última vez.
    La decisión y la escritura son una sola transacción inmediata: dos procesos a la vez no pueden ganar los dos."""
    ahora = time.time() if ahora is None else ahora
    conn = get_master_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        fila = conn.execute("SELECT hasta, ultima FROM tareas_programadas WHERE nombre = ?", (nombre,)).fetchone()
        if fila is not None and (fila["hasta"] > ahora or ahora - fila["ultima"] < intervalo_min_seg):
            conn.rollback()
            return False
        conn.execute(
            "INSERT INTO tareas_programadas (nombre, hasta, ultima) VALUES (?, ?, ?) "
            "ON CONFLICT(nombre) DO UPDATE SET hasta = excluded.hasta, ultima = excluded.ultima",
            (nombre, ahora + lease_seg, ahora),
        )
        conn.commit()
        return True
    finally:
        conn.close()


def liberar_tarea(nombre: str, ultima: Optional[float] = None) -> None:
    """Suelta el candado al terminar (la fecha de la última ronda se conserva: el intervalo mínimo sigue contando).
    Con `ultima` (el instante con el que se adquirió) solo suelta SU candado: si el suyo venció y otro proceso ya tomó la tarea, no se la quita."""
    conn = get_master_conn()
    try:
        if ultima is None:
            conn.execute("UPDATE tareas_programadas SET hasta = 0 WHERE nombre = ?", (nombre,))
        else:
            conn.execute("UPDATE tareas_programadas SET hasta = 0 WHERE nombre = ? AND ultima = ?", (nombre, ultima))
        conn.commit()
    finally:
        conn.close()


# Las mismas cuentas que la API deja entrar (security.verify_token): una activa que no esté suspendida ni cancelada
_CUENTA_ACTIVA = "is_active = 1 AND db_name IS NOT NULL AND COALESCE(subscription_status, '') NOT IN ('suspended', 'cancelled', 'sin_plan')"


def cuentas_activas() -> List[Dict[str, Any]]:
    """Cuentas que pueden tener trabajo pendiente. Solo lo que la tarea necesita (nunca claves ni correos)."""
    conn = get_master_conn()
    try:
        return [dict(r) for r in conn.execute(f"SELECT id, db_name FROM users WHERE {_CUENTA_ACTIVA} ORDER BY id").fetchall()]
    finally:
        conn.close()


def cuenta_activa(user_id: int) -> bool:
    """Si la cuenta sigue activa AHORA (la lista de una ronda se arma al empezar y una cuenta pudo suspenderse o borrarse mientras tanto)."""
    conn = get_master_conn()
    try:
        return conn.execute(f"SELECT 1 FROM users WHERE id = ? AND {_CUENTA_ACTIVA}", (user_id,)).fetchone() is not None
    finally:
        conn.close()


def consumir_jti(jti: Any, vence: Any) -> bool:
    """Marca como usado el token de escritura `jti`. True la primera vez; False si ya se usó (o no trae identificador válido)."""
    if not isinstance(jti, str) or not 8 <= len(jti) <= 64 or not isinstance(vence, int):
        return False
    conn = get_master_conn()
    try:
        ahora = int(time.time())
        conn.execute("DELETE FROM asistente_jti WHERE vence < ?", (ahora - 60,))
        cursor = conn.execute("INSERT OR IGNORE INTO asistente_jti (jti, vence) VALUES (?, ?)", (jti, vence))
        conn.commit()
        return cursor.rowcount == 1
    finally:
        conn.close()


def revocar_sesion(jti: Any, vence: Any) -> None:
    """Anota que la sesión con este identificador se cerró: su token ya no sirve. Las filas vencidas se limpian solas."""
    if not isinstance(jti, str) or not 8 <= len(jti) <= 64 or not isinstance(vence, int):
        return
    conn = get_master_conn()
    try:
        conn.execute("DELETE FROM sesiones_revocadas WHERE vence < ?", (int(time.time()) - 60,))
        conn.execute("INSERT OR IGNORE INTO sesiones_revocadas (jti, vence) VALUES (?, ?)", (jti, vence))
        conn.commit()
    finally:
        conn.close()


def sesion_revocada(jti: Any) -> bool:
    if not isinstance(jti, str):
        return False
    conn = get_master_conn()
    try:
        return conn.execute("SELECT 1 FROM sesiones_revocadas WHERE jti = ?", (jti,)).fetchone() is not None
    finally:
        conn.close()


def set_asistente_activo(user_id: int, activo: bool) -> None:
    """Enciende o apaga el asistente de una cuenta. Apagarlo corta los dos canales: sin esto la app no emite tokens del asistente."""
    conn = get_master_conn()
    try:
        conn.execute("UPDATE users SET asistente_activo = ? WHERE id = ?", (1 if activo else 0, user_id))
        conn.commit()
    finally:
        conn.close()


def set_user_status(user_id: int, is_active: int) -> None:
    """Activa o suspende el acceso de un usuario al sistema."""
    conn = get_master_conn()
    try:
        cursor = conn.cursor()
        cursor.execute("UPDATE users SET is_active = ? WHERE id = ?", (1 if is_active else 0, user_id))
        if not is_active:   # una cuenta desactivada pierde su asistente de Telegram: al reactivarla hay que volver a escanear
            cursor.execute("DELETE FROM telegram_vinculos WHERE user_id = ?", (user_id,))
            cursor.execute("DELETE FROM telegram_codigos WHERE user_id = ?", (user_id,))
        conn.commit()
    finally:
        conn.close()

def update_subscription_status(user_id: int, status: str) -> None:
    """Actualiza el estado de suscripción de un usuario ('active', 'suspended', 'trial', 'cancelled')."""
    conn = get_master_conn()
    try:
        cursor = conn.cursor()
        cursor.execute("UPDATE users SET subscription_status = ? WHERE id = ?", (status.strip().lower(), user_id))
        if status.strip().lower() in ("suspended", "cancelled"):   # igual que al desactivar la cuenta
            cursor.execute("DELETE FROM telegram_vinculos WHERE user_id = ?", (user_id,))
            cursor.execute("DELETE FROM telegram_codigos WHERE user_id = ?", (user_id,))
        conn.commit()
    finally:
        conn.close()

def update_user(
    user_id: int, 
    username: Optional[str] = None, 
    password_hash: Optional[str] = None, 
    role: Optional[str] = None,
    email: Optional[str] = None,
    subscription_status: Optional[str] = None
) -> Optional[Dict[str, Any]]:
    """
    Actualiza datos de un usuario (nombre de usuario, credencial, rol, email y/o suscripción).
    """
    user = get_user_by_id(user_id)
    if not user:
        return None

    conn = get_master_conn()
    try:
        cursor = conn.cursor()

        fields = []
        params = []

        if username is not None:
            clean_user = username.strip()
            if len(clean_user) < 3:
                raise ValueError("El nombre de usuario debe tener al menos 3 caracteres.")
            existing = cursor.execute("SELECT id FROM users WHERE LOWER(username) = LOWER(?) AND id != ?", (clean_user, user_id)).fetchone()
            if existing:
                raise ValueError(f"El nombre de usuario '{clean_user}' ya está en uso por otra cuenta.")
            fields.append("username = ?")
            params.append(clean_user)

        if email is not None:
            clean_email = email.strip()
            if clean_email:
                existing_email = cursor.execute("SELECT id FROM users WHERE LOWER(email) = LOWER(?) AND id != ?", (clean_email, user_id)).fetchone()
                if existing_email:
                    raise ValueError(f"El correo electrónico '{clean_email}' ya está registrado en otra cuenta.")
                fields.append("email = ?")
                params.append(clean_email)
            else:
                fields.append("email = NULL")

        if password_hash is not None and password_hash.strip():
            fields.append("password_hash = ?")
            params.append(password_hash.strip())
            fields.append("clave_debil = 0")   # la nueva ya pasó la regla vigente

        if role is not None and role.strip():
            fields.append("role = ?")
            params.append(role.strip())

        if subscription_status is not None and subscription_status.strip():
            fields.append("subscription_status = ?")
            params.append(subscription_status.strip().lower())

        if not fields:
            return user

        params.append(user_id)
        sql = f"UPDATE users SET {', '.join(fields)} WHERE id = ?"
        cursor.execute(sql, tuple(params))
        conn.commit()

        updated = cursor.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        return dict(updated) if updated else None
    finally:
        conn.close()

def guardar_comentario(user_id: int, tipo: str, mensaje: str, contexto: Optional[str]) -> int:
    """Guarda un comentario del usuario en la base maestra y devuelve su id."""
    conn = get_master_conn()
    try:
        cursor = conn.cursor()
        cursor.execute(
            "INSERT INTO comentarios (user_id, tipo, mensaje, contexto) VALUES (?, ?, ?, ?)",
            (user_id, tipo, mensaje, contexto),
        )
        conn.commit()
        return cursor.lastrowid
    finally:
        conn.close()


def contar_comentarios_recientes(user_id: int, horas: int = 1) -> int:
    """Cuántos comentarios envió el usuario en las últimas `horas` horas (para el límite de envíos)."""
    conn = get_master_conn()
    try:
        fila = conn.execute(
            "SELECT COUNT(*) FROM comentarios WHERE user_id = ? AND creado_en >= datetime('now', ?)",
            (user_id, f"-{int(horas)} hours"),
        ).fetchone()
        return int(fila[0])
    finally:
        conn.close()


IPS_CONOCIDAS_POR_CUENTA = 5


def ip_conocida(user_id: int, huella: str) -> bool:
    conn = get_master_conn()
    try:
        return conn.execute("SELECT 1 FROM ips_conocidas WHERE user_id = ? AND huella = ?", (user_id, huella)).fetchone() is not None
    finally:
        conn.close()


def recordar_ip(user_id: int, huella: str, ahora: str) -> None:
    """Anota que la cuenta entró bien desde esta dirección; se guardan las últimas IPS_CONOCIDAS_POR_CUENTA."""
    conn = get_master_conn()
    try:
        conn.execute("INSERT OR REPLACE INTO ips_conocidas (user_id, huella, visto_en) VALUES (?, ?, ?)", (user_id, huella, ahora))
        conn.execute("DELETE FROM ips_conocidas WHERE user_id = ? AND huella NOT IN "
                     "(SELECT huella FROM ips_conocidas WHERE user_id = ? ORDER BY visto_en DESC, rowid DESC LIMIT ?)",
                     (user_id, user_id, IPS_CONOCIDAS_POR_CUENTA))
        conn.commit()
    finally:
        conn.close()


def delete_user_and_tenant(user_id: int) -> bool:
    """
    Elimina permanentemente a un usuario de 'auth_master.db' y borra
    su archivo físico de base de datos tenant (.db, -wal, -shm).
    Olvida el estado de migraciones del tenant antes de borrar su archivo.
    Protege las cuentas con rol admin e ID 1 contra eliminación accidental.
    """
    user = get_user_by_id(user_id)
    if not user:
        return False
        
    if user["id"] == 1 or user["username"].lower() == "admin":
        return False
        
    db_name = user["db_name"]
    db_path = user.get("db_path") or get_tenant_path(db_name)

    # 1. Olvidar el estado de migraciones del tenant antes de borrarlo
    olvidar_tenant(db_name)

    # 2. Eliminar registros de la base maestra
    conn = get_master_conn()
    try:
        cursor = conn.cursor()
        cursor.execute("DELETE FROM password_resets WHERE user_id = ?", (user_id,))
        cursor.execute("DELETE FROM telegram_vinculos WHERE user_id = ?", (user_id,))
        cursor.execute("DELETE FROM telegram_codigos WHERE user_id = ?", (user_id,))
        cursor.execute("DELETE FROM asistente_uso WHERE user_id = ?", (user_id,))
        cursor.execute("DELETE FROM ips_conocidas WHERE user_id = ?", (user_id,))
        cursor.execute("UPDATE comentarios SET user_id = NULL WHERE user_id = ?", (user_id,))
        cursor.execute("DELETE FROM users WHERE id = ?", (user_id,))
        conn.commit()
    
        # 3. Eliminar archivos físicos del tenant
        for path in [db_path, f"{db_path}-wal", f"{db_path}-shm"]:
            if os.path.exists(path):
                try:
                    os.remove(path)
                except Exception:
                    pass
        return True
    finally:
        conn.close()


# =============================================================================
# 7. MÉTRICAS Y AUDITORÍA DE ALMACENAMIENTO FÍSICO
# =============================================================================

def get_tenant_file_size(db_name_or_path: str) -> int:
    """Calcula el tamaño total en bytes del tenant (archivo principal + WAL + SHM)."""
    db_path = get_tenant_path(db_name_or_path)
    total_bytes = 0
    for path in [db_path, f"{db_path}-wal", f"{db_path}-shm"]:
        if os.path.exists(path):
            try:
                total_bytes += os.path.getsize(path)
            except Exception:
                pass
    return total_bytes

def format_bytes(size_bytes: int) -> str:
    """Convierte bytes a formato legible (KB o MB)."""
    if size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f} KB"
    return f"{size_bytes / (1024 * 1024):.2f} MB"

def list_users_with_metrics() -> List[Dict[str, Any]]:
    """Retorna la lista de todos los usuarios con métricas de actividad, estado de suscripción y peso de su BD."""
    conn = get_master_conn()
    try:
        cursor = conn.cursor()
        rows = cursor.execute(
            """
            SELECT id, username, email, role, is_active, subscription_status, asistente_activo, db_name, db_path, created_at, last_login, login_count 
            FROM users 
            ORDER BY id ASC
            """
        ).fetchall()
    
        usuarios = []
        for r in rows:
            u = dict(r)
            bytes_ocupados = get_tenant_file_size(u["db_name"])
            u["db_size_bytes"] = bytes_ocupados
            u["db_size_formatted"] = format_bytes(bytes_ocupados)
            usuarios.append(u)
        return usuarios
    finally:
        conn.close()

def get_admin_stats(ahora: datetime) -> Dict[str, Any]:
    """Calcula las métricas globales para las tarjetas KPI del Panel de Administración."""
    conn = get_master_conn()
    try:
        cursor = conn.cursor()
    
        total_users = cursor.execute("SELECT COUNT(*) as total FROM users").fetchone()["total"]
        inactive_users = cursor.execute("SELECT COUNT(*) as total FROM users WHERE is_active = 0").fetchone()["total"]
        total_logins = cursor.execute("SELECT SUM(login_count) as total FROM users").fetchone()["total"] or 0
    
        hoy_str = ahora.strftime("%Y-%m-%d")
        activos_hoy = cursor.execute(
            "SELECT COUNT(*) as total FROM users WHERE last_login LIKE ? AND is_active = 1",
            (f"{hoy_str}%",)
        ).fetchone()["total"]
    
        siete_dias_atras = (ahora - timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S")
        activos_7d = cursor.execute(
            "SELECT COUNT(*) as total FROM users WHERE last_login >= ? AND is_active = 1",
            (siete_dias_atras,)
        ).fetchone()["total"]
    
        total_disk_bytes = 0
        if os.path.exists(TENANTS_DIR):
            for f in os.listdir(TENANTS_DIR):
                f_path = os.path.join(TENANTS_DIR, f)
                if os.path.isfile(f_path):
                    try:
                        total_disk_bytes += os.path.getsize(f_path)
                    except OSError:
                        # Los archivos -wal/-shm de SQLite pueden desaparecer entre listdir y getsize (checkpoint)
                        pass
                
    
        return {
            "total_users": total_users,
            "active_users_today": activos_hoy,
            "active_users_7d": activos_7d,
            "inactive_users": inactive_users,
            "total_logins": total_logins,
            "total_disk_bytes": total_disk_bytes,
            "total_disk_formatted": format_bytes(total_disk_bytes)
        }
    finally:
        conn.close()


# =============================================================================
# 8. SEED INICIAL Y MIGRACIÓN TRANSPARENTE
# =============================================================================

def seed_default_admin_and_migrate(default_password_hash: str) -> Optional[Dict[str, Any]]:
    """
    Rutina de inicio:
    - Inicializa 'auth_master.db'.
    - Si la tabla 'users' está vacía:
      1. Crea el usuario Administrador por defecto 'admin'.
      2. Migra el archivo 'finanzas.db' existente de la raíz a 'data/tenants/user_1.db'
         o inicializa uno nuevo para conservar al 100% los datos históricos.
    """
    init_master_db()
    conn = get_master_conn()
    try:
        cursor = conn.cursor()
        cant = cursor.execute("SELECT COUNT(*) as total FROM users").fetchone()["total"]
    
        if cant > 0:
            return None
        
        base_dir = os.path.dirname(DATA_DIR)
        root_finanzas_db = os.path.join(base_dir, "finanzas.db")
        target_tenant_1 = get_tenant_path_by_id(1)
    
        os.makedirs(TENANTS_DIR, exist_ok=True)
    
        # Migrar archivo existente o inicializar uno nuevo
        if os.path.exists(root_finanzas_db) and not os.path.exists(target_tenant_1):
            shutil.copy2(root_finanzas_db, target_tenant_1)
            init_tenant_db(target_tenant_1)
        else:
            init_tenant_db(target_tenant_1)
        
        cursor.execute(
            """
            INSERT INTO users (username, password_hash, role, is_active, subscription_status, db_name, db_path)
            VALUES (?, ?, 'admin', 1, 'active', 'user_1.db', ?)
            """,
            ("admin", default_password_hash, target_tenant_1)
        )
        conn.commit()
        user_row = cursor.execute("SELECT * FROM users WHERE id = 1").fetchone()
        return dict(user_row)
    finally:
        conn.close()
