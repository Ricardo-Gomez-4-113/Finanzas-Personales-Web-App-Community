"""tests/test_seguridad_login.py - Control de fuerza bruta del login: ráfagas concurrentes y evicción de contadores.

Requiere fastapi + httpx (se ejecuta en Docker, ver tests/run_tests.sh).
Copia el código a un directorio temporal: nunca toca 'data/' del proyecto.
"""

import os
import shutil
import sys
import tempfile
import threading
import time
from contextlib import contextmanager

try:
    import httpx  # noqa: F401
    import fastapi  # noqa: F401
except ImportError:
    print("SKIP: requiere fastapi y httpx (ejecutar con tests/run_tests.sh)")
    sys.exit(0)

RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = tempfile.mkdtemp(prefix="finanzas_test_")
shutil.copytree(
    RAIZ, TMP, dirs_exist_ok=True,
    ignore=shutil.ignore_patterns("data", ".git", "tests", "__pycache__", "*.db", "backups", "venv", ".venv", "node_modules"),
)
os.chdir(TMP)
sys.path.insert(0, TMP)
os.environ.setdefault("JWT_SECRET_KEY", "k" * 48)
os.environ["DEFAULT_ADMIN_PASSWORD"] = "AdminTest#12345"
os.environ["IP_CABECERA_CLIENTE"] = "CF-Connecting-IP"   # estas pruebas simulan un despliegue detrás de Cloudflare

from fastapi.testclient import TestClient  # noqa: E402

import master_db  # noqa: E402
import routers.auth as rauth  # noqa: E402
import security  # noqa: E402
from main import app  # noqa: E402

PASS = "Passw0rd#Test1"
CLAVE_MAL = "Equivocada#Clave9"
LIMITE = 5
LIMITE_IP = 20  # intentos por IP entre todas las cuentas en la ventana


def _crear_usuario(nombre):
    return master_db.create_user_entry(nombre, security.hash_password(PASS), email=f"{nombre}@test.local")


def _intento(clave):
    """Comprueba el límite y anota un intento, como lo hace el login antes de verificar la contraseña."""
    security.reservar_intento_login(clave)


def _vaciar_contadores():
    security._intentos_fallidos_login.clear()
    security._fallos_por_cuenta.clear()


@contextmanager
def _parchar(modulo, **reemplazos):
    """Sustituye funciones de un módulo y las restaura al salir, incluso si la prueba falla."""
    originales = {nombre: getattr(modulo, nombre) for nombre in reemplazos}
    for nombre, valor in reemplazos.items():
        setattr(modulo, nombre, valor)
    try:
        yield
    finally:
        for nombre, valor in originales.items():
            setattr(modulo, nombre, valor)


def test_rafaga_concurrente_no_evalua_mas_que_el_limite():
    """Con latencia de bcrypt, 30 peticiones simultáneas no pueden evaluar más de LIMITE contraseñas."""
    _crear_usuario("seg_rafaga")
    _vaciar_contadores()
    evaluadas = []
    lock = threading.Lock()
    original = rauth.verify_password

    def verificar_lento(clave, hash_guardado):
        with lock:
            evaluadas.append(clave)
        time.sleep(0.05)  # ventana en la que, sin reserva previa, otras peticiones ya pasaron la comprobación
        return original(clave, hash_guardado)

    barrera = threading.Barrier(30)
    codigos = []

    def intento():
        cliente = TestClient(app)
        barrera.wait()
        r = cliente.post("/auth/login", json={"username": "seg_rafaga", "password": CLAVE_MAL})
        with lock:
            codigos.append(r.status_code)

    with _parchar(rauth, verify_password=verificar_lento):
        hilos = [threading.Thread(target=intento) for _ in range(30)]
        for h in hilos:
            h.start()
        for h in hilos:
            h.join()

    assert len(evaluadas) == LIMITE, f"se evaluaron {len(evaluadas)} contraseñas con un límite de {LIMITE}"
    assert codigos.count(401) == LIMITE and codigos.count(429) == 30 - LIMITE, codigos


def test_flujo_de_claves_nuevas_no_libera_una_cuenta_bloqueada():
    """Un atacante que llena el registro de contadores no debe reiniciar el contador de la cuenta ya bloqueada."""
    _vaciar_contadores()
    victima = "127.0.0.1:seg_victima"
    for _ in range(LIMITE):
        _intento(victima)
    try:
        _intento(victima)
        assert False, "la víctima debió quedar bloqueada tras el límite"
    except Exception as exc:
        assert getattr(exc, "status_code", None) == 429, exc

    for i in range(security._MAX_CLAVES_LOGIN + 500):
        try:
            _intento(f"10.9.{i // 250}.{i % 250}:usuario{i}")
        except Exception as exc:  # tabla saturada por claves bloqueadas: se rechaza la clave nueva, no la víctima
            assert getattr(exc, "status_code", None) == 429, exc

    assert len(security._intentos_fallidos_login) <= security._MAX_CLAVES_LOGIN, "la memoria del control debe seguir acotada"
    try:
        _intento(victima)
        assert False, "el flujo de claves nuevas liberó la cuenta bloqueada"
    except Exception as exc:
        assert getattr(exc, "status_code", None) == 429, exc
    _vaciar_contadores()


def test_bloqueo_se_mantiene_y_un_acierto_limpia_el_contador():
    """Tras LIMITE fallos, incluso la contraseña correcta espera; un acierto antes del límite borra los fallos."""
    _crear_usuario("seg_secuencia")
    _vaciar_contadores()
    cliente = TestClient(app)
    codigos = [cliente.post("/auth/login", json={"username": "seg_secuencia", "password": CLAVE_MAL}).status_code for _ in range(LIMITE + 1)]
    assert codigos == [401] * LIMITE + [429], codigos
    assert cliente.post("/auth/login", json={"username": "seg_secuencia", "password": PASS}).status_code == 429

    _vaciar_contadores()
    for _ in range(LIMITE - 1):
        assert cliente.post("/auth/login", json={"username": "seg_secuencia", "password": CLAVE_MAL}).status_code == 401
    assert cliente.post("/auth/login", json={"username": "seg_secuencia", "password": PASS}).status_code == 200
    for _ in range(LIMITE - 1):
        assert cliente.post("/auth/login", json={"username": "seg_secuencia", "password": CLAVE_MAL}).status_code == 401
    _vaciar_contadores()


def test_spraying_desde_una_ip_se_frena_entre_cuentas():
    """Una IP que prueba una contraseña común contra muchas cuentas recibe 429 antes de agotar la lista."""
    _vaciar_contadores()
    hash_comun = security.hash_password(PASS)
    for i in range(40):
        master_db.create_user_entry(f"seg_spray{i:02d}", hash_comun, email=f"spray{i}@test.local")
    evaluadas = []
    original = rauth.verify_password

    def verificar_rapido(clave, hash_guardado):
        evaluadas.append(clave)
        return original(clave, hash_guardado)

    cliente = TestClient(app)
    with _parchar(rauth, verify_password=verificar_rapido):
        codigos = [cliente.post("/auth/login", json={"username": f"seg_spray{i:02d}", "password": CLAVE_MAL}).status_code for i in range(40)]
    assert 429 in codigos, f"40 cuentas probadas desde una IP sin ningún 429: {codigos}"
    assert len(evaluadas) <= LIMITE_IP, f"{len(evaluadas)} contraseñas evaluadas desde una IP"
    _vaciar_contadores()


def test_aciertos_no_cuentan_para_el_tope_de_la_ip():
    """Una IP compartida con muchas cuentas válidas no se bloquea por sus inicios de sesión correctos."""
    _vaciar_contadores()
    hash_comun = security.hash_password(PASS)
    for i in range(LIMITE_IP + 5):
        master_db.create_user_entry(f"seg_ok{i:02d}", hash_comun, email=f"ok{i}@test.local")
    original = rauth.verify_password
    cliente = TestClient(app, client=("127.0.0.1", 50003), headers={"CF-Connecting-IP": "198.51.100.30"})
    with _parchar(rauth, verify_password=lambda clave, h: clave == PASS or original(clave, h)):
        codigos = [cliente.post("/auth/login", json={"username": f"seg_ok{i:02d}", "password": PASS}).status_code for i in range(LIMITE_IP + 5)]
    assert codigos == [200] * (LIMITE_IP + 5), codigos
    _vaciar_contadores()


def test_tope_de_una_ip_no_afecta_a_otra():
    """El tope por IP es por origen: una IP bloqueada no impide entrar desde otra."""
    _crear_usuario("seg_otra_ip")
    _vaciar_contadores()
    atacante = TestClient(app, client=("127.0.0.1", 50001), headers={"CF-Connecting-IP": "198.51.100.10"})
    for i in range(LIMITE_IP + 2):
        atacante.post("/auth/login", json={"username": f"seg_nadie{i}", "password": CLAVE_MAL})
    assert atacante.post("/auth/login", json={"username": "seg_otra_ip", "password": PASS}).status_code == 429
    legitimo = TestClient(app, client=("127.0.0.1", 50002), headers={"CF-Connecting-IP": "198.51.100.20"})
    assert legitimo.post("/auth/login", json={"username": "seg_otra_ip", "password": PASS}).status_code == 200
    _vaciar_contadores()


def _id_de(usuario):
    return master_db.get_user_by_username(usuario)["id"]


def _codigos_activos(usuario):
    conn = master_db.get_master_conn()
    try:
        return conn.execute("SELECT COUNT(*) FROM password_resets WHERE user_id = ?", (_id_de(usuario),)).fetchone()[0]
    finally:
        conn.close()


def test_codigo_de_recuperacion_no_se_adivina_desde_varias_ips():
    """Varias IPs no multiplican los intentos contra una misma cuenta: el tope es por cuenta."""
    _crear_usuario("seg_reset_ips")
    _vaciar_contadores()
    master_db.create_password_reset_code(_id_de("seg_reset_ips"))
    verificaciones = []
    original = master_db.verify_reset_code

    def contar(identifier, code):
        verificaciones.append(identifier)
        return original(identifier, code)

    cuerpo = {"identifier": "seg_reset_ips", "code": "000000", "new_password": "Nueva#Clave123"}
    cliente = TestClient(app, client=("127.0.0.1", 50020))  # origen de proxy confiable: la IP viene de CF-Connecting-IP
    with _parchar(master_db, verify_reset_code=contar):
        respuestas = [cliente.post("/auth/reset-password", json=cuerpo, headers={"CF-Connecting-IP": f"198.51.100.{i}"}) for i in range(1, 13)]
    assert len(verificaciones) <= LIMITE, f"{len(verificaciones)} verificaciones contra una cuenta desde 12 IPs"
    assert all(r.status_code == 400 for r in respuestas), [r.status_code for r in respuestas]
    assert {r.json()["detail"] for r in respuestas} == {master_db.MENSAJE_CODIGO_INVALIDO}, "la respuesta no debe revelar el tope"
    _vaciar_contadores()


def test_alias_de_la_cuenta_comparte_el_mismo_tope_de_recuperacion():
    """El correo y el nombre de usuario de una misma cuenta comparten el tope: no suman dos límites."""
    _crear_usuario("seg_reset_alias")
    _vaciar_contadores()
    master_db.create_password_reset_code(_id_de("seg_reset_alias"))
    verificaciones = []
    original = master_db.verify_reset_code

    def contar(identifier, code):
        verificaciones.append(identifier)
        return original(identifier, code)

    cliente = TestClient(app, client=("127.0.0.1", 50010), headers={"CF-Connecting-IP": "198.51.100.90"})
    with _parchar(master_db, verify_reset_code=contar):
        for _ in range(LIMITE):
            cliente.post("/auth/reset-password", json={"identifier": "seg_reset_alias", "code": "000000", "new_password": "Nueva#Clave123"})
        cliente.post("/auth/reset-password", json={"identifier": "seg_reset_alias@test.local", "code": "000000", "new_password": "Nueva#Clave123"})
    assert len(verificaciones) <= LIMITE, f"{len(verificaciones)} verificaciones con el alias"
    _vaciar_contadores()


def test_solicitudes_de_codigo_no_inundan_el_correo_de_la_cuenta():
    """Desde muchas IPs no se emiten más códigos que el tope por cuenta; la respuesta no cambia."""
    import email_service
    _crear_usuario("seg_forgot_ips")
    _vaciar_contadores()
    cuerpo = {"identifier": "seg_forgot_ips"}
    cliente = TestClient(app, client=("127.0.0.1", 50021))  # origen de proxy confiable
    with _parchar(email_service, esta_configurado_servicio_correo=lambda: True, enviar_correo_codigo_recuperacion=lambda *a, **k: None):
        respuestas = [cliente.post("/auth/forgot-password", json=cuerpo, headers={"CF-Connecting-IP": f"198.51.100.{100 + i}"}) for i in range(8)]
    assert _codigos_activos("seg_forgot_ips") <= LIMITE, f"{_codigos_activos('seg_forgot_ips')} códigos emitidos desde 8 IPs"
    assert all(r.status_code == 200 for r in respuestas), [r.status_code for r in respuestas]
    assert len({r.json()["mensaje"] for r in respuestas}) == 1, "la respuesta no debe cambiar al alcanzar el tope"
    _vaciar_contadores()


def test_login_rechaza_campos_fuera_de_limite_sin_guardar_nada():
    """Un usuario o una contraseña mayores que los límites del alta se rechazan antes de tocar el contador."""
    _vaciar_contadores()
    cliente = TestClient(app, client=("127.0.0.1", 50030))
    antes = len(security._intentos_fallidos_login)
    # 5 MB: lo corta el tope del cuerpo antes de validar; 100 KB: entra en el tope y lo rechaza la validación
    r = cliente.post("/auth/login", json={"username": "u" * 5_000_000, "password": "x"})
    assert r.status_code == 413, r.status_code
    r = cliente.post("/auth/login", json={"username": "u" * 100_000, "password": "x"})
    assert r.status_code == 422, r.status_code
    assert len(r.content) < 10_000, f"el 422 repite el valor enviado: {len(r.content)} bytes"
    r = cliente.post("/auth/login", json={"username": "seg_largo", "password": "x" * 73})
    assert r.status_code == 422, r.status_code
    assert len(security._intentos_fallidos_login) == antes, "un campo fuera de límite no debe crear entradas en el contador"
    assert max((len(k) for k in security._intentos_fallidos_login), default=0) < 1000
    _vaciar_contadores()


def _servidor_real():
    """uvicorn en un hilo, en loopback: los tiempos de respuesta reales incluyen las tareas de fondo."""
    import socket
    import urllib.request
    import uvicorn
    with socket.socket() as s_:
        s_.bind(("127.0.0.1", 0))
        puerto = s_.getsockname()[1]
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=puerto, log_level="error"))
    threading.Thread(target=srv.run, daemon=True).start()
    for _ in range(100):
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{puerto}/health", timeout=1)
            return srv, puerto
        except Exception:
            time.sleep(0.1)
    raise RuntimeError("el servidor de la prueba no arrancó")


def test_tiempo_de_la_solicitud_de_codigo_no_revela_la_cuenta():
    """Con una cuenta que tiene correo, la respuesta no tarda más que con una cuenta inexistente."""
    import email_service
    import json
    import statistics
    import urllib.request
    _crear_usuario("seg_tiempo")
    _vaciar_contadores()
    original_crear = master_db.create_password_reset_code

    def crear_lento(user_id):
        time.sleep(0.3)  # coste de escritura: en la ruta síncrona se vería como diferencia de tiempo
        return original_crear(user_id)

    def pedir(identificador, ip, puerto):
        body = json.dumps({"identifier": identificador}).encode()
        req = urllib.request.Request(f"http://127.0.0.1:{puerto}/auth/forgot-password", data=body,
                                     headers={"Content-Type": "application/json", "CF-Connecting-IP": ip})
        inicio = time.perf_counter()
        with urllib.request.urlopen(req, timeout=30) as r:
            r.read()
        return time.perf_counter() - inicio

    srv, puerto = _servidor_real()
    try:
        with _parchar(email_service, esta_configurado_servicio_correo=lambda: True, enviar_correo_codigo_recuperacion=lambda *a, **k: None), \
                _parchar(master_db, create_password_reset_code=crear_lento):
            con, sin = [], []
            for i in range(5):
                _vaciar_contadores()
                con.append(pedir("seg_tiempo", f"198.51.100.{i + 1}", puerto))
                _vaciar_contadores()
                sin.append(pedir(f"seg_nadie{i}", f"198.51.101.{i + 1}", puerto))
    finally:
        srv.should_exit = True
    mediana_con, mediana_sin = statistics.median(con), statistics.median(sin)
    assert abs(mediana_con - mediana_sin) < 0.1, f"con cuenta {mediana_con:.3f}s, sin cuenta {mediana_sin:.3f}s"
    _vaciar_contadores()


def test_la_ip_real_se_toma_de_cloudflare_solo_si_la_conexion_viene_de_un_proxy_de_confianza():
    """Detrás de cloudflared el origen que ve la app es la puerta de enlace de la red de Docker (172.17.0.1, 172.21.0.1...): si no se
    reconoce como proxy, todos los visitantes comparten una sola IP en los límites de intentos y uno solo bloquea a todos."""
    from types import SimpleNamespace as NS
    pedir = lambda directa, cf=None: NS(client=NS(host=directa), headers={"CF-Connecting-IP": cf} if cf else {})
    # Cualquier red de Docker (bridges 172.16.0.0/12) y el loopback valen por defecto
    for puerta in ("172.17.0.1", "172.21.0.1", "172.30.5.1", "127.0.0.1", "::1"):
        assert security.obtener_ip_cliente(pedir(puerta, "203.0.113.7")) == "203.0.113.7", puerta
    # Una conexión directa de internet no puede fingir una IP con la cabecera
    for ajena in ("203.0.113.9", "8.8.8.8", "100.64.0.5", "192.168.1.10", "172.15.0.1", "172.32.0.1"):
        assert security.obtener_ip_cliente(pedir(ajena, "1.2.3.4")) == ajena, ajena
    # Cabecera inválida o ausente: se usa la conexión directa
    assert security.obtener_ip_cliente(pedir("172.21.0.1", "no-es-ip")) == "172.21.0.1"
    assert security.obtener_ip_cliente(pedir("172.21.0.1")) == "172.21.0.1"
    # Dos visitantes distintos detrás del mismo proxy no comparten cubo
    assert security.obtener_ip_cliente(pedir("172.21.0.1", "198.51.100.1")) != security.obtener_ip_cliente(pedir("172.21.0.1", "198.51.100.2"))
    # La lista de TRUSTED_PROXY_IPS acepta direcciones y rangos, e ignora lo que no entiende
    redes = security.parsear_proxies("127.0.0.1, 10.0.0.0/8, basura, , 2001:db8::/32")
    assert security.es_proxy_confiable("10.9.8.7", redes) and security.es_proxy_confiable("2001:db8::1", redes)
    assert not security.es_proxy_confiable("172.21.0.1", redes) and not security.es_proxy_confiable("no-ip", redes)
    assert security.parsear_proxies("basura") == [] and not security.es_proxy_confiable("127.0.0.1", [])


def test_un_tope_por_cuenta_frena_las_pruebas_repartidas_entre_muchas_ips():
    """40 fallos en una hora a una cuenta, desde las IPs que sean, la cierran un rato; la contraseña correcta limpia el contador."""
    _crear_usuario("seg_por_cuenta")
    _vaciar_contadores()
    proxy = TestClient(app, client=("127.0.0.1", 50040))   # origen de proxy confiable: cada petición trae su propia IP
    intento = lambda i, clave: proxy.post("/auth/login", json={"username": "seg_por_cuenta", "password": clave}, headers={"CF-Connecting-IP": f"198.51.100.{i % 250 + 1}", "X-Prueba": str(i)})
    for i in range(security._MAX_FALLOS_CUENTA):
        assert intento(i, "incorrecta1").status_code == 401, i
    assert intento(99, PASS).status_code == 429, "con el tope alcanzado ni la clave correcta entra: seguiría la fuerza bruta"
    assert "esta cuenta" in intento(100, "otra").json()["detail"]
    # Otra cuenta no se ve afectada, y los nombres que no existen también cuentan (no se revela cuáles hay)
    _crear_usuario("seg_por_cuenta_b")
    assert proxy.post("/auth/login", json={"username": "seg_por_cuenta_b", "password": PASS}, headers={"CF-Connecting-IP": "203.0.113.50"}).status_code == 200
    for i in range(security._MAX_FALLOS_CUENTA):
        proxy.post("/auth/login", json={"username": "no_existe_nadie", "password": "x" * 9}, headers={"CF-Connecting-IP": f"198.51.101.{i % 250 + 1}"})
    assert proxy.post("/auth/login", json={"username": "no_existe_nadie", "password": "x" * 9}, headers={"CF-Connecting-IP": "203.0.113.51"}).status_code == 429
    _vaciar_contadores()
    # Una clave correcta limpia los fallos acumulados
    for i in range(10):
        intento(i, "incorrecta1")
    assert intento(300, PASS).status_code == 200
    assert security._fallos_por_cuenta.get("seg_por_cuenta") is None
    _vaciar_contadores()


def test_quien_ya_entro_desde_su_lugar_no_se_queda_fuera_cuando_otro_bloquea_su_cuenta_a_proposito():
    """El tope por cuenta cierra la puerta a quien llegue de un lugar nuevo, pero no a quien ya entró bien desde esa misma IP."""
    _crear_usuario("seg_conocida")
    _vaciar_contadores()
    casa = TestClient(app, client=("127.0.0.1", 50060), headers={"CF-Connecting-IP": "198.51.100.200"})
    assert casa.post("/auth/login", json={"username": "seg_conocida", "password": PASS}).status_code == 200   # la cuenta recuerda esta IP
    atacante = TestClient(app, client=("127.0.0.1", 50061))
    for i in range(security._MAX_FALLOS_CUENTA):
        assert atacante.post("/auth/login", json={"username": "seg_conocida", "password": "incorrecta1"}, headers={"CF-Connecting-IP": f"203.0.113.{i % 250 + 1}"}).status_code == 401
    assert security.cuenta_con_demasiados_fallos("seg_conocida")
    otro_lugar = {"CF-Connecting-IP": "198.51.100.201"}
    assert atacante.post("/auth/login", json={"username": "seg_conocida", "password": PASS}, headers=otro_lugar).status_code == 429   # lugar nuevo: cerrada
    assert casa.post("/auth/login", json={"username": "seg_conocida", "password": PASS}).status_code == 200                             # su lugar de siempre: entra
    assert not security.cuenta_con_demasiados_fallos("seg_conocida"), "entrar bien limpia el contador"
    # Desde su IP conocida una clave equivocada sigue siendo un fallo normal y no abre nada
    assert casa.post("/auth/login", json={"username": "seg_conocida", "password": "incorrecta1"}).status_code == 401
    # Solo se guardan las últimas 5 direcciones, y guardan su huella, no la IP
    for i in range(7):
        TestClient(app, client=("127.0.0.1", 50070 + i), headers={"CF-Connecting-IP": f"192.0.2.{i + 1}"}).post("/auth/login", json={"username": "seg_conocida", "password": PASS})
    conn = master_db.get_master_conn()
    try:
        filas = conn.execute("SELECT huella FROM ips_conocidas WHERE user_id = (SELECT id FROM users WHERE username = 'seg_conocida')").fetchall()
    finally:
        conn.close()
    assert len(filas) == master_db.IPS_CONOCIDAS_POR_CUENTA and all("192.0.2" not in f["huella"] and "198.51" not in f["huella"] for f in filas)
    _vaciar_contadores()


def test_la_ip_real_solo_se_lee_de_la_cabecera_elegida_y_sin_ella_no_se_cree_a_nadie():
    from starlette.datastructures import Headers
    from types import SimpleNamespace as NS
    pedir = lambda directa, *lineas: NS(client=NS(host=directa), headers=Headers(raw=[(k.lower().encode(), v.encode()) for k, v in lineas]))
    anterior = os.environ.get("IP_CABECERA_CLIENTE")
    try:
        # Sin IP_CABECERA_CLIENTE no se lee ninguna cabecera: un proxy que no borra la del visitante no le deja escoger su IP
        os.environ.pop("IP_CABECERA_CLIENTE", None)
        for cab in ("CF-Connecting-IP", "X-Real-IP", "X-Forwarded-For"):
            assert security.obtener_ip_cliente(pedir("172.21.0.1", (cab, "203.0.113.7"))) == "172.21.0.1", cab
        os.environ["IP_CABECERA_CLIENTE"] = "X-Real-IP"
        assert security.obtener_ip_cliente(pedir("172.21.0.1", ("X-Real-IP", "203.0.113.7"))) == "203.0.113.7"
        assert security.obtener_ip_cliente(pedir("172.21.0.1", ("CF-Connecting-IP", "203.0.113.8"))) == "172.21.0.1", "una cabecera que no es la elegida se ignora"
        assert security.obtener_ip_cliente(pedir("8.8.8.8", ("X-Real-IP", "203.0.113.7"))) == "8.8.8.8", "de internet directo no se confía en ninguna"
        os.environ["IP_CABECERA_CLIENTE"] = "X-Forwarded-For"
        # Lo que el visitante escribió va a la izquierda; vale lo último, que añadió nuestro proxy
        assert security.obtener_ip_cliente(pedir("172.21.0.1", ("X-Forwarded-For", "1.2.3.4, 5.6.7.8, 203.0.113.7"))) == "203.0.113.7"
        # Si el proxy añade su línea aparte en vez de concatenar, la línea del visitante tampoco gana
        assert security.obtener_ip_cliente(pedir("172.21.0.1", ("X-Forwarded-For", "9.9.9.9"), ("X-Forwarded-For", "203.0.113.7"))) == "203.0.113.7"
        assert security.obtener_ip_cliente(pedir("172.21.0.1", ("X-Forwarded-For", "1.2.3.4, basura"))) == "172.21.0.1"
        assert security.obtener_ip_cliente(pedir("172.21.0.1", ("X-Forwarded-For", "1.2.3.4,"))) == "172.21.0.1"
        # La IP queda en una forma única
        assert security.obtener_ip_cliente(pedir("172.21.0.1", ("X-Forwarded-For", "2001:DB8:0:0:0:0:0:5"))) == "2001:db8::5"
        assert security.obtener_ip_cliente(pedir("172.21.0.1", ("X-Forwarded-For", "::ffff:203.0.113.7"))) == "203.0.113.7"
    finally:
        if anterior is None:
            os.environ.pop("IP_CABECERA_CLIENTE", None)
        else:
            os.environ["IP_CABECERA_CLIENTE"] = anterior


def test_la_huella_de_una_ip_no_la_revela_y_las_ipv6_de_una_misma_red_comparten_huella():
    assert security.huella_ip("203.0.113.7") == security.huella_ip("203.0.113.7") != security.huella_ip("203.0.113.8")
    assert "203" not in security.huella_ip("203.0.113.7") and len(security.huella_ip("203.0.113.7")) == 32
    assert security.huella_ip("2001:db8:1:2::1") == security.huella_ip("2001:DB8:1:2:aaaa:bbbb:cccc:dddd")   # misma /64: sus direcciones temporales cambian solas
    assert security.huella_ip("2001:db8:1:2::1") != security.huella_ip("2001:db8:1:3::1")
    assert security.huella_ip("::ffff:203.0.113.7") == security.huella_ip("203.0.113.7")


def test_la_recuperacion_no_manda_mas_de_10_codigos_al_dia_a_una_cuenta_ni_deja_a_una_ip_pedirlos_para_muchas():
    import email_service
    _crear_usuario("seg_forgot_dia")
    _vaciar_contadores()
    enviados = []
    proxy = TestClient(app, client=("127.0.0.1", 50041))
    with _parchar(email_service, esta_configurado_servicio_correo=lambda: True, enviar_correo_codigo_recuperacion=lambda *a, **k: enviados.append(a[0])):
        respuestas = []
        for i in range(14):
            _vaciar_contadores()   # los topes de 5 minutos no tapan el tope diario: aquí se prueba solo el de 24 horas
            respuestas.append(proxy.post("/auth/forgot-password", json={"identifier": "seg_forgot_dia"}, headers={"CF-Connecting-IP": f"198.51.102.{i + 1}"}))
    assert len(enviados) <= 10, f"{len(enviados)} códigos en un día a una sola cuenta"
    assert all(r.status_code == 200 for r in respuestas) and len({r.json()["mensaje"] for r in respuestas}) == 1, "la respuesta no cambia al alcanzar el tope"
    # Una sola IP no puede pedir códigos para muchas cuentas sin freno
    _vaciar_contadores()
    for i in range(12):
        _crear_usuario(f"seg_forgot_ip_{i}")
    with _parchar(email_service, esta_configurado_servicio_correo=lambda: True, enviar_correo_codigo_recuperacion=lambda *a, **k: None):
        codigos = [proxy.post("/auth/forgot-password", json={"identifier": f"seg_forgot_ip_{i}"}, headers={"CF-Connecting-IP": "198.51.103.9"}).status_code for i in range(12)]
    assert codigos[:10] == [200] * 10 and 429 in codigos[10:], codigos
    _vaciar_contadores()


def test_las_ipv6_de_una_misma_red_comparten_el_tope_y_las_de_otra_red_no():
    """W-3: con la dirección completa, cambiar de IPv6 dentro de su /64 (gratis) evadía el tope por IP."""
    assert security.ip_para_topes("2001:db8:1:2:aaaa::1") == security.ip_para_topes("2001:DB8:1:2:bbbb:cccc::9") == "2001:db8:1:2::/64"
    assert security.ip_para_topes("2001:db8:1:3::1") != security.ip_para_topes("2001:db8:1:2::1")
    assert security.ip_para_topes("203.0.113.7") == "203.0.113.7" and security.ip_para_topes("::ffff:203.0.113.7") == "203.0.113.7"
    assert security.huella_ip(security.ip_para_topes("2001:db8:1:2::5")) == security.huella_ip("2001:db8:1:2::5"), "las IP conocidas no cambian de huella"
    _vaciar_contadores()
    codigos = []
    for i in range(LIMITE_IP + 5):   # 25 intentos, cada uno desde otra IPv6 de la MISMA red /64
        cliente = TestClient(app, client=("127.0.0.1", 50100 + i), headers={"CF-Connecting-IP": f"2001:db8:aaaa:bbbb::{i + 1:x}"})
        codigos.append(cliente.post("/auth/login", json={"username": f"seg_v6_{i}", "password": CLAVE_MAL}).status_code)
    assert 429 in codigos and codigos.index(429) >= LIMITE_IP, codigos
    otra_red = TestClient(app, client=("127.0.0.1", 50300), headers={"CF-Connecting-IP": "2001:db8:aaaa:cccc::1"})
    assert otra_red.post("/auth/login", json={"username": "seg_v6_x", "password": CLAVE_MAL}).status_code == 401, "otra red /64 no queda bloqueada"
    _vaciar_contadores()


def test_un_contador_lleno_de_una_ruta_barata_no_deja_fuera_a_los_demas():
    """W-4: 10,000 claves con el tope agotado en `diagnostico` hacían que TODA clave nueva (login del admin, registro) recibiera 429."""
    _vaciar_contadores()
    ahora = time.time()
    for i in range(security._MAX_CLAVES_LOGIN):
        security._intentos_fallidos_login[f"diagnostico:2001:db8:{i:x}::/64"] = [ahora - 10 + j * 0.001 for j in range(6)]   # 6 marcas: ya «bloqueadas»
    assert len(security._intentos_fallidos_login) == security._MAX_CLAVES_LOGIN
    marca = security.reservar_intento_login("ip-login:198.51.100.77", limite=LIMITE_IP)   # antes: HTTPException 429
    assert marca > 0 and "ip-login:198.51.100.77" in security._intentos_fallidos_login
    assert len(security._intentos_fallidos_login) < security._MAX_CLAVES_LOGIN, "se hizo lugar"
    # Y por la API: el administrador con su contraseña correcta entra aunque el contador estuviera lleno
    _vaciar_contadores()
    for i in range(security._MAX_CLAVES_LOGIN):
        security._intentos_fallidos_login[f"diagnostico:2001:db8:{i:x}::/64"] = [ahora - 10 + j * 0.001 for j in range(6)]
    _crear_usuario("seg_lleno")
    nuevo = TestClient(app, client=("127.0.0.1", 50400), headers={"CF-Connecting-IP": "198.51.100.88"})
    assert nuevo.post("/auth/login", json={"username": "seg_lleno", "password": PASS}).status_code == 200
    _vaciar_contadores()


def test_un_delete_sin_sesion_con_un_cuerpo_grande_se_rechaza_sin_leerlo():
    """W-5: los DELETE con cuerpo JSON (borrar la cuenta) se leían completos antes de autenticar."""
    grande = b'{"current_password": "' + b"x" * (300 * 1024) + b'"}'
    cliente = TestClient(app)
    for ruta in ("/auth/delete-account", "/admin/users/2"):
        r = cliente.request("DELETE", ruta, content=grande, headers={"content-type": "application/json"})
        assert r.status_code == 413, (ruta, r.status_code)
    r = cliente.request("DELETE", "/auth/delete-account", json={"current_password": "x"})
    assert r.status_code in (401, 403), "un DELETE pequeño sigue llegando a la autenticación"


def test_la_clave_jwt_de_ejemplo_del_repositorio_no_arranca_un_servidor_normal():
    """W-9: la clave de .env.test es pública (está en el repositorio): solo vale con FINANZAS_MODO_PRUEBA=1."""
    import subprocess
    publica = "dev-solo-para-pruebas-locales-no-usar-en-produccion-0123456789"
    base = {**os.environ, "JWT_SECRET_KEY": publica}
    base.pop("FINANZAS_MODO_PRUEBA", None)
    sin_modo = subprocess.run([sys.executable, "-c", "import security"], cwd=RAIZ, env=base, capture_output=True, text=True)
    assert sin_modo.returncode != 0 and "JWT_SECRET_KEY" in sin_modo.stderr, sin_modo.stderr[-300:]
    con_modo = subprocess.run([sys.executable, "-c", "import security"], cwd=RAIZ, env={**base, "FINANZAS_MODO_PRUEBA": "1"}, capture_output=True, text=True)
    assert con_modo.returncode == 0, con_modo.stderr[-300:]


def test_cerrar_sesion_revoca_ese_token_y_no_las_otras_sesiones():
    """W-7: cerrar sesión solo borraba el token del navegador; uno copiado seguía valiendo hasta 8 horas."""
    _vaciar_contadores()
    _crear_usuario("seg_logout")
    cliente = TestClient(app)
    token_a = cliente.post("/auth/login", json={"username": "seg_logout", "password": PASS}).json()["access_token"]
    token_b = cliente.post("/auth/login", json={"username": "seg_logout", "password": PASS}).json()["access_token"]
    a, b = {"Authorization": f"Bearer {token_a}"}, {"Authorization": f"Bearer {token_b}"}
    assert cliente.get("/auth/me", headers=a).status_code == 200 and cliente.get("/auth/me", headers=b).status_code == 200
    assert cliente.post("/auth/logout", headers=a).status_code == 200
    assert cliente.get("/auth/me", headers=a).status_code == 401, "el token de la sesión cerrada ya no sirve"
    assert cliente.get("/auth/me", headers=b).status_code == 200, "las otras sesiones de la cuenta siguen abiertas"
    assert cliente.post("/auth/logout").status_code == 401, "sin sesión no hay nada que cerrar"
    _vaciar_contadores()


def test_recuperar_la_clave_por_correo_levanta_el_bloqueo_que_otros_le_pusieron_a_la_cuenta():
    """W-6: 40 fallos ajenos dejaban a la dueña fuera desde un lugar nuevo; recuperar su clave con el código del correo debe devolverle la entrada."""
    _crear_usuario("seg_dueña_bloqueada")
    _vaciar_contadores()
    atacante = TestClient(app, client=("127.0.0.1", 50070))
    for i in range(security._MAX_FALLOS_CUENTA):
        atacante.post("/auth/login", json={"username": "seg_dueña_bloqueada", "password": "incorrecta1"}, headers={"CF-Connecting-IP": f"203.0.113.{i % 250 + 1}"})
    assert security.cuenta_con_demasiados_fallos("seg_dueña_bloqueada")
    codigo = master_db.create_password_reset_code(_id_de("seg_dueña_bloqueada"))
    nuevo = "Recuperada#Clave991"
    r = atacante.post("/auth/reset-password", json={"identifier": "seg_dueña_bloqueada", "code": codigo, "new_password": nuevo}, headers={"CF-Connecting-IP": "198.51.100.230"})
    assert r.status_code == 200, r.text
    assert not security.cuenta_con_demasiados_fallos("seg_dueña_bloqueada")
    entra = atacante.post("/auth/login", json={"username": "seg_dueña_bloqueada", "password": nuevo}, headers={"CF-Connecting-IP": "198.51.100.231"})
    assert entra.status_code == 200, entra.text
    _vaciar_contadores()


# ---------------------------------------------------------------------------------------------------------------------------------------------------
# Guardas de seguridad que ninguna prueba vigilaba (auditoría de diciembre, informe de huecos de pruebas): cada una nombra el cambio que ahora detectan
# ---------------------------------------------------------------------------------------------------------------------------------------------------

def _cab(usuario, clave=PASS):
    token = TestClient(app).post("/auth/login", json={"username": usuario, "password": clave}).json()["access_token"]
    return {"Authorization": f"Bearer {token}"}


def test_un_usuario_normal_recibe_403_en_cada_ruta_de_administracion():
    """Si una ruta /admin cambiara `verify_admin` por `verify_token`, cualquier usuario podría suspender, editar o borrar cuentas."""
    _vaciar_contadores()
    _crear_usuario("seg_normal_admin")
    h = _cab("seg_normal_admin")
    cliente = TestClient(app)
    revisadas = 0

    def todas(rutas, prefijo=""):
        """Las rutas reales, también las de routers incluidos (esta versión de FastAPI los envuelve y no los expone en `app.routes`)."""
        for r in rutas:
            interno = getattr(r, "original_router", None)
            if interno is not None:
                yield from todas(interno.routes, prefijo + (getattr(getattr(r, "include_context", None), "prefix", "") or ""))
            elif getattr(r, "methods", None):
                yield prefijo + r.path, r
    for path, ruta in todas(app.routes):
        if not path.startswith("/admin"):
            continue
        for metodo in sorted(ruta.methods - {"HEAD", "OPTIONS"}):
            url = path.replace("{user_id}", "999999").replace("{id}", "999999")   # un id que no existe: un 403 solo puede venir de la guarda de administrador
            r = cliente.request(metodo, url, json={"current_password": PASS, "role": "admin", "estado": "suspended", "username": "x", "password": PASS}, headers=h)
            assert r.status_code == 403, f"{metodo} {path} respondió {r.status_code} a un usuario normal"
            revisadas += 1
    assert revisadas >= 5, f"solo se revisaron {revisadas} rutas de administración"
    _vaciar_contadores()


def test_el_perfil_ignora_el_rol_y_nadie_se_asciende_a_administrador():
    _vaciar_contadores()
    _crear_usuario("seg_autoascenso")
    h = _cab("seg_autoascenso")
    cliente = TestClient(app)
    r = cliente.patch("/auth/profile", json={"role": "admin", "current_password": PASS, "email": "seg_autoascenso2@test.local"}, headers=h)
    assert r.status_code in (200, 422), r.text
    assert cliente.get("/auth/me", headers=h).json()["user"]["role"] == "user", "el rol no cambia por el perfil"
    assert cliente.get("/admin/users", headers=h).status_code == 403
    _vaciar_contadores()


def test_un_codigo_de_recuperacion_sirve_una_sola_vez_y_uno_vencido_no_sirve():
    _vaciar_contadores()
    _crear_usuario("seg_codigo_unico")
    cliente = TestClient(app)
    codigo = master_db.create_password_reset_code(_id_de("seg_codigo_unico"))
    r = cliente.post("/auth/reset-password", json={"identifier": "seg_codigo_unico", "code": codigo, "new_password": "Primera#Clave771"}, headers={"CF-Connecting-IP": "198.51.100.61"})
    assert r.status_code == 200, r.text
    r = cliente.post("/auth/reset-password", json={"identifier": "seg_codigo_unico", "code": codigo, "new_password": "Segunda#Clave772"}, headers={"CF-Connecting-IP": "198.51.100.62"})
    assert r.status_code == 400, "el mismo código no se canjea dos veces"
    assert cliente.post("/auth/login", json={"username": "seg_codigo_unico", "password": "Primera#Clave771"}, headers={"CF-Connecting-IP": "198.51.100.63"}).status_code == 200
    # Vencido
    _crear_usuario("seg_codigo_vencido")
    codigo2 = master_db.create_password_reset_code(_id_de("seg_codigo_vencido"))
    conn = master_db.get_master_conn()
    conn.execute("UPDATE password_resets SET expires_at = '2000-01-01 00:00:00' WHERE user_id = ?", (_id_de("seg_codigo_vencido"),))
    conn.commit()
    conn.close()
    r = cliente.post("/auth/reset-password", json={"identifier": "seg_codigo_vencido", "code": codigo2, "new_password": "Tercera#Clave773"}, headers={"CF-Connecting-IP": "198.51.100.64"})
    assert r.status_code == 400, "un código vencido no sirve"
    assert cliente.post("/auth/login", json={"username": "seg_codigo_vencido", "password": PASS}, headers={"CF-Connecting-IP": "198.51.100.65"}).status_code == 200, "la clave no cambió"
    _vaciar_contadores()


def test_cerrar_otra_sesion_no_revive_las_que_ya_se_cerraron():
    """Si cada logout borrara TODAS las revocaciones (y no solo las vencidas), los tokens cerrados antes volverían a valer."""
    _vaciar_contadores()
    _crear_usuario("seg_no_revive")
    cliente = TestClient(app)
    tokens = [cliente.post("/auth/login", json={"username": "seg_no_revive", "password": PASS}).json()["access_token"] for _ in range(3)]
    a, b, c = ({"Authorization": f"Bearer {t}"} for t in tokens)
    assert cliente.post("/auth/logout", headers=a).status_code == 200
    assert cliente.post("/auth/logout", headers=b).status_code == 200
    assert cliente.get("/auth/me", headers=a).status_code == 401, "la primera sesión sigue cerrada"
    assert cliente.get("/auth/me", headers=b).status_code == 401
    assert cliente.get("/auth/me", headers=c).status_code == 200, "la tercera sigue abierta"
    _vaciar_contadores()


def test_la_sesion_vence_a_las_8_horas_y_un_token_vencido_no_entra():
    import jwt as _jwt
    from datetime import datetime, timedelta, timezone
    _vaciar_contadores()
    _crear_usuario("seg_vigencia")
    token = TestClient(app).post("/auth/login", json={"username": "seg_vigencia", "password": PASS}).json()["access_token"]
    claims = _jwt.decode(token, security.SECRET_KEY, algorithms=[security.ALGORITHM])
    assert abs((claims["exp"] - claims["iat"]) - 8 * 3600) <= 5, claims["exp"] - claims["iat"]
    vencido = security.create_access_token(security.claims_sesion(master_db.get_user_by_username("seg_vigencia")), expires_delta=timedelta(seconds=-5))
    assert TestClient(app).get("/auth/me", headers={"Authorization": f"Bearer {vencido}"}).status_code == 401
    _vaciar_contadores()


def test_la_app_manda_cabeceras_de_seguridad_y_no_deja_guardar_la_api_en_cache():
    _vaciar_contadores()
    _crear_usuario("seg_cabeceras")
    h = _cab("seg_cabeceras")
    cliente = TestClient(app)
    for ruta in ("/api/resumen", "/auth/me"):
        r = cliente.get(ruta, headers=h)
        assert "no-store" in r.headers.get("cache-control", ""), (ruta, r.headers.get("cache-control"))
        assert r.headers.get("x-frame-options") == "SAMEORIGIN" and r.headers.get("x-content-type-options") == "nosniff", (ruta, dict(r.headers))
        assert "frame-ancestors 'self'" in r.headers.get("content-security-policy", ""), ruta
        assert r.headers.get("referrer-policy") and r.headers.get("permissions-policy"), ruta
    pagina = cliente.get("/app")
    assert "no-store" in pagina.headers.get("cache-control", "") and pagina.headers.get("x-frame-options") == "SAMEORIGIN"
    _vaciar_contadores()


def test_el_tope_de_cuerpo_tambien_vale_para_patch_sin_sesion():
    grande = b'{"current_password": "' + b"x" * (300 * 1024) + b'"}'
    cliente = TestClient(app)
    for ruta in ("/auth/profile", "/admin/users/2"):
        r = cliente.request("PATCH", ruta, content=grande, headers={"content-type": "application/json"})
        assert r.status_code == 413, (ruta, r.status_code)


def test_dos_cuentas_no_comparten_correo_ni_al_crear_ni_al_editar():
    _vaciar_contadores()
    master_db.create_user_entry("seg_correo_a", security.hash_password(PASS), email="seg_correo_compartido@test.local")
    try:
        master_db.create_user_entry("seg_correo_b", security.hash_password(PASS), email="SEG_Correo_Compartido@TEST.local")
    except ValueError as error:
        assert "ya está registrado" in str(error)
    else:
        raise AssertionError("se creó una segunda cuenta con el mismo correo")
    _crear_usuario("seg_correo_c")
    try:
        master_db.update_user(_id_de("seg_correo_c"), email="seg_correo_compartido@test.local")
    except ValueError as error:
        assert "ya está registrado" in str(error)
    else:
        raise AssertionError("se editó una cuenta al correo de otra")
    _vaciar_contadores()


def test_la_api_interna_del_bot_no_existe_con_cabeceras_de_proxy_ni_con_un_secreto_corto():
    """El secreto es la última barrera de /internal: no puede responder si la petición llegó por el túnel público ni con un secreto de 1 carácter."""
    largo = "s" * 40
    try:
        os.environ["ASISTENTE_SECRETO_INTERNO"] = largo
        cliente = TestClient(app, client=("172.21.0.2", 40100))
        ok = cliente.post("/internal/asistente/desvincular", json={"chat_id": 991}, headers={"X-Asistente-Secreto": largo})
        assert ok.status_code == 200, ok.text
        for cabecera in ("CF-Connecting-IP", "X-Forwarded-For", "X-Real-IP", "Forwarded", "CF-Ray", "True-Client-IP"):
            r = cliente.post("/internal/asistente/desvincular", json={"chat_id": 991}, headers={"X-Asistente-Secreto": largo, cabecera: "203.0.113.9"})
            assert r.status_code == 404, f"{cabecera}: la API interna respondió {r.status_code}"
        for corto in ("x", "s" * 31):
            os.environ["ASISTENTE_SECRETO_INTERNO"] = corto
            r = cliente.post("/internal/asistente/desvincular", json={"chat_id": 991}, headers={"X-Asistente-Secreto": corto})
            assert r.status_code == 404, f"un secreto de {len(corto)} caracteres abrió la API interna"
        os.environ["ASISTENTE_SECRETO_INTERNO"] = "s" * 32
        assert cliente.post("/internal/asistente/desvincular", json={"chat_id": 991}, headers={"X-Asistente-Secreto": "s" * 32}).status_code == 200
    finally:
        os.environ.pop("ASISTENTE_SECRETO_INTERNO", None)
        _vaciar_contadores()


def test_al_llenarse_el_contador_se_expulsa_de_la_categoria_mas_llena_sin_tocar_las_protegidas():
    _vaciar_contadores()
    ahora = time.time()
    d = security._intentos_fallidos_login
    for i in range(security._MAX_CLAVES_LOGIN - 90):
        d[f"diagnostico:{i}"] = [ahora - 100 + i * 0.001] * 6
    for i in range(50):
        d[f"ip-login:{i}"] = [ahora] * 6
    for i in range(20):
        d[f"recuperacion-cuenta:{i}"] = [ahora] * 6
    for i in range(20):
        d[f"token-escritura:{i}"] = [ahora] * 6
    with security._candado_login:
        security._expulsar_de_la_categoria_mas_llena()
    quedan = lambda prefijo: sum(1 for k in d if k.startswith(prefijo))
    assert quedan("diagnostico:") <= security._MAX_CLAVES_LOGIN - 90 - security._MAX_CLAVES_LOGIN // 20, "se expulsa al menos el 5 % del total"
    assert quedan("ip-login:") == 50 and quedan("recuperacion-cuenta:") == 20 and quedan("token-escritura:") == 20, "las demás categorías (y las protegidas) quedan"
    assert "diagnostico:0" not in d and f"diagnostico:{security._MAX_CLAVES_LOGIN - 91}" in d, "se van primero las más viejas"
    _vaciar_contadores()


def test_registrar_compra_no_escribe_si_la_posicion_cambio_o_la_moneda_no_coincide():
    _vaciar_contadores()
    _crear_usuario("seg_compra")
    h = _cab("seg_compra")
    cliente = TestClient(app)
    cliente.post("/api/inversiones", json={"ticker": "ZZQ", "cantidad": 10, "precio_promedio": 100, "precio_actual": 100, "moneda": "USD"}, headers=h)
    base = {"ticker": "ZZQ", "cantidad": 1, "precio": 100, "modo": "compra", "moneda": "USD"}
    posicion = lambda: next(p for p in cliente.get("/api/inversiones", headers=h).json()["posiciones"] if p["ticker"] == "ZZQ")
    assert cliente.post("/api/inversiones/registrar-compra", json={**base, "moneda": "MXN", "cantidad_esperada": 10}, headers=h).status_code == 400, "moneda distinta a la de la posición"
    assert cliente.post("/api/inversiones/registrar-compra", json=base, headers=h).status_code == 409, "sin «cantidad_esperada» sobre una posición existente"
    assert cliente.post("/api/inversiones/registrar-compra", json={**base, "ticker": "NOEXISTE", "cantidad_esperada": 5}, headers=h).status_code == 409, "una posición nueva no trae «cantidad esperada»"
    assert posicion()["cantidad"] == 10, "ninguna de las tres escribió"
    assert cliente.post("/api/inversiones/registrar-compra", json={**base, "cantidad_esperada": 10}, headers=h).status_code == 200 and posicion()["cantidad"] == 11
    _vaciar_contadores()


if __name__ == "__main__":
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from ejecutor import ejecutar, verificar_cobertura

    registradas = [
        (test_rafaga_concurrente_no_evalua_mas_que_el_limite, test_rafaga_concurrente_no_evalua_mas_que_el_limite),
        (test_flujo_de_claves_nuevas_no_libera_una_cuenta_bloqueada, test_flujo_de_claves_nuevas_no_libera_una_cuenta_bloqueada),
        (test_bloqueo_se_mantiene_y_un_acierto_limpia_el_contador, test_bloqueo_se_mantiene_y_un_acierto_limpia_el_contador),
        (test_spraying_desde_una_ip_se_frena_entre_cuentas, test_spraying_desde_una_ip_se_frena_entre_cuentas),
        (test_tope_de_una_ip_no_afecta_a_otra, test_tope_de_una_ip_no_afecta_a_otra),
        (test_aciertos_no_cuentan_para_el_tope_de_la_ip, test_aciertos_no_cuentan_para_el_tope_de_la_ip),
        (test_codigo_de_recuperacion_no_se_adivina_desde_varias_ips, test_codigo_de_recuperacion_no_se_adivina_desde_varias_ips),
        (test_alias_de_la_cuenta_comparte_el_mismo_tope_de_recuperacion, test_alias_de_la_cuenta_comparte_el_mismo_tope_de_recuperacion),
        (test_solicitudes_de_codigo_no_inundan_el_correo_de_la_cuenta, test_solicitudes_de_codigo_no_inundan_el_correo_de_la_cuenta),
        (test_login_rechaza_campos_fuera_de_limite_sin_guardar_nada, test_login_rechaza_campos_fuera_de_limite_sin_guardar_nada),
        (test_tiempo_de_la_solicitud_de_codigo_no_revela_la_cuenta, test_tiempo_de_la_solicitud_de_codigo_no_revela_la_cuenta),
        (test_la_ip_real_se_toma_de_cloudflare_solo_si_la_conexion_viene_de_un_proxy_de_confianza, test_la_ip_real_se_toma_de_cloudflare_solo_si_la_conexion_viene_de_un_proxy_de_confianza),
        (test_un_tope_por_cuenta_frena_las_pruebas_repartidas_entre_muchas_ips, test_un_tope_por_cuenta_frena_las_pruebas_repartidas_entre_muchas_ips),
        (test_quien_ya_entro_desde_su_lugar_no_se_queda_fuera_cuando_otro_bloquea_su_cuenta_a_proposito, test_quien_ya_entro_desde_su_lugar_no_se_queda_fuera_cuando_otro_bloquea_su_cuenta_a_proposito),
        (test_la_ip_real_solo_se_lee_de_la_cabecera_elegida_y_sin_ella_no_se_cree_a_nadie, test_la_ip_real_solo_se_lee_de_la_cabecera_elegida_y_sin_ella_no_se_cree_a_nadie),
        (test_la_huella_de_una_ip_no_la_revela_y_las_ipv6_de_una_misma_red_comparten_huella, test_la_huella_de_una_ip_no_la_revela_y_las_ipv6_de_una_misma_red_comparten_huella),
        (test_la_recuperacion_no_manda_mas_de_10_codigos_al_dia_a_una_cuenta_ni_deja_a_una_ip_pedirlos_para_muchas, test_la_recuperacion_no_manda_mas_de_10_codigos_al_dia_a_una_cuenta_ni_deja_a_una_ip_pedirlos_para_muchas),
        (test_las_ipv6_de_una_misma_red_comparten_el_tope_y_las_de_otra_red_no, test_las_ipv6_de_una_misma_red_comparten_el_tope_y_las_de_otra_red_no),
        (test_la_clave_jwt_de_ejemplo_del_repositorio_no_arranca_un_servidor_normal, test_la_clave_jwt_de_ejemplo_del_repositorio_no_arranca_un_servidor_normal),
        (test_cerrar_sesion_revoca_ese_token_y_no_las_otras_sesiones, test_cerrar_sesion_revoca_ese_token_y_no_las_otras_sesiones),
        (test_recuperar_la_clave_por_correo_levanta_el_bloqueo_que_otros_le_pusieron_a_la_cuenta, test_recuperar_la_clave_por_correo_levanta_el_bloqueo_que_otros_le_pusieron_a_la_cuenta),
        (test_un_usuario_normal_recibe_403_en_cada_ruta_de_administracion, test_un_usuario_normal_recibe_403_en_cada_ruta_de_administracion),
        (test_el_perfil_ignora_el_rol_y_nadie_se_asciende_a_administrador, test_el_perfil_ignora_el_rol_y_nadie_se_asciende_a_administrador),
        (test_un_codigo_de_recuperacion_sirve_una_sola_vez_y_uno_vencido_no_sirve, test_un_codigo_de_recuperacion_sirve_una_sola_vez_y_uno_vencido_no_sirve),
        (test_cerrar_otra_sesion_no_revive_las_que_ya_se_cerraron, test_cerrar_otra_sesion_no_revive_las_que_ya_se_cerraron),
        (test_la_sesion_vence_a_las_8_horas_y_un_token_vencido_no_entra, test_la_sesion_vence_a_las_8_horas_y_un_token_vencido_no_entra),
        (test_la_app_manda_cabeceras_de_seguridad_y_no_deja_guardar_la_api_en_cache, test_la_app_manda_cabeceras_de_seguridad_y_no_deja_guardar_la_api_en_cache),
        (test_el_tope_de_cuerpo_tambien_vale_para_patch_sin_sesion, test_el_tope_de_cuerpo_tambien_vale_para_patch_sin_sesion),
        (test_dos_cuentas_no_comparten_correo_ni_al_crear_ni_al_editar, test_dos_cuentas_no_comparten_correo_ni_al_crear_ni_al_editar),
        (test_la_api_interna_del_bot_no_existe_con_cabeceras_de_proxy_ni_con_un_secreto_corto, test_la_api_interna_del_bot_no_existe_con_cabeceras_de_proxy_ni_con_un_secreto_corto),
        (test_al_llenarse_el_contador_se_expulsa_de_la_categoria_mas_llena_sin_tocar_las_protegidas, test_al_llenarse_el_contador_se_expulsa_de_la_categoria_mas_llena_sin_tocar_las_protegidas),
        (test_registrar_compra_no_escribe_si_la_posicion_cambio_o_la_moneda_no_coincide, test_registrar_compra_no_escribe_si_la_posicion_cambio_o_la_moneda_no_coincide),
        (test_un_contador_lleno_de_una_ruta_barata_no_deja_fuera_a_los_demas, test_un_contador_lleno_de_una_ruta_barata_no_deja_fuera_a_los_demas),
        (test_un_delete_sin_sesion_con_un_cuerpo_grande_se_rechaza_sin_leerlo, test_un_delete_sin_sesion_con_un_cuerpo_grande_se_rechaza_sin_leerlo),
    ]
    with TestClient(app):  # arranque de la app: crea la base maestra antes de las pruebas
        _crear_usuario("seg_ini")
        pruebas = verificar_cobertura(sys.modules[__name__], registradas)
        codigo = ejecutar(pruebas, "test_seguridad_login")
    shutil.rmtree(TMP, ignore_errors=True)
    sys.exit(codigo)
