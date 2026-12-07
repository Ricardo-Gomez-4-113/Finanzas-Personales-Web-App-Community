"""tests/test_api_aislamiento.py - Aislamiento multi-tenant, JWT y RBAC contra la API real.

Requiere fastapi + httpx (se ejecuta en Docker, ver tests/run_tests.sh).
Copia el código a un directorio temporal: nunca toca 'data/' del proyecto.
"""

import base64
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import time
from datetime import date, timedelta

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

import jwt  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import master_db  # noqa: E402
import security  # noqa: E402
from main import app  # noqa: E402
import routers.inversiones as rinversiones  # noqa: E402
import routers.salud as rsalud  # noqa: E402
from contextlib import contextmanager  # noqa: E402

PASS = "Passw0rd#Test1"


def _crear_usuario(nombre):
    return master_db.create_user_entry(nombre, security.hash_password(PASS), email=f"{nombre}@test.local")


def _login(client, usuario, clave=PASS):
    r = client.post("/auth/login", json={"username": usuario, "password": clave})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def _token_forjado(user, **extra):
    # Parte de los claims reales (incluida la huella de contraseña) y sobrescribe lo que se quiera falsificar
    payload = security.claims_sesion(master_db.get_user_by_id(user["id"]))
    payload.update(extra)
    return {"Authorization": f"Bearer {security.create_access_token(payload)}"}


# Rutas públicas aprobadas a conciencia (sin datos de usuario). Una ruta nueva debe agregarse aquí a propósito.
# El reporte del navegador es público: también hay que ver fallos en el inicio de sesión (routers/diagnostico.py)
RUTAS_PUBLICAS = {"/api/public/tipo-cambio", "/api/diagnostico/cliente"}

MOV = {"fecha": "2026-01-15", "monto": 100.0, "tipo": "gasto", "categoria_id": 1, "descripcion": "secreto-de-A"}


def test_usuario_no_ve_ni_modifica_datos_de_otro(client, ua, ub, ha, hb):
    ingreso = dict(MOV, tipo="ingreso", monto=1000.0, descripcion="ingreso-de-A")
    assert client.post("/api/transacciones", json=ingreso, headers=ha).status_code in (200, 201)
    r = client.post("/api/transacciones", json=MOV, headers=ha)
    assert r.status_code in (200, 201), r.text
    ids_a = [t["id"] for t in client.get("/api/transacciones", headers=ha).json()]
    assert ids_a, "A debe ver su propio movimiento"

    assert "secreto-de-A" not in client.get("/api/transacciones", headers=hb).text
    for tid in ids_a:
        assert client.delete(f"/api/transacciones/{tid}", headers=hb).status_code == 404
        assert client.put(f"/api/transacciones/{tid}", json={"monto": 1}, headers=hb).status_code == 404
    assert len(client.get("/api/transacciones", headers=ha).json()) == len(ids_a), "A no debe perder datos"


def test_claims_forjados_en_jwt_no_cruzan_tenants(client, ua, ub, ha):
    # Token firmado válidamente para A pero con db_name/role/sub-claims de B/admin: el servidor debe
    # resolver tenant y rol desde master_db, no desde el payload.
    h = _token_forjado(ua, db_name=ub["db_name"], role="admin")
    assert "secreto-de-A" in client.get("/api/transacciones", headers=h).text
    assert client.get("/admin/users", headers=h).status_code == 403


def test_tokens_invalidos_rechazados(client, ua):
    assert client.get("/api/resumen").status_code == 401
    assert client.get("/api/resumen", headers={"Authorization": "Bearer basura"}).status_code == 401
    expirado = security.create_access_token({"sub": str(ua["id"])}, expires_delta=timedelta(seconds=-5))
    assert client.get("/api/resumen", headers={"Authorization": f"Bearer {expirado}"}).status_code == 401
    inexistente = security.create_access_token({"sub": "999999"})
    assert client.get("/api/resumen", headers={"Authorization": f"Bearer {inexistente}"}).status_code == 401


def test_rbac_admin(client, ha, hadmin):
    for ruta in ("/admin/users", "/admin/stats"):
        assert client.get(ruta, headers=ha).status_code == 403, ruta
        assert client.get(ruta, headers=hadmin).status_code == 200, ruta
    assert client.post("/admin/users", json={"username": "x", "password": PASS}, headers=ha).status_code == 403


def test_usuario_desactivado_pierde_acceso_inmediato(client):
    u = _crear_usuario("desactivable")
    h = _login(client, "desactivable")
    assert client.get("/api/resumen", headers=h).status_code == 200
    master_db.set_user_status(u["id"], 0)
    assert client.get("/api/resumen", headers=h).status_code == 403
    master_db.set_user_status(u["id"], 1)
    master_db.update_subscription_status(u["id"], "suspended")
    assert client.get("/api/resumen", headers=h).status_code == 403


def test_todas_las_rutas_api_y_admin_exigen_token(client):
    probadas = 0
    for path, metodos in app.openapi()["paths"].items():
        if not (path.startswith("/api/") or path.startswith("/admin/")) or path in RUTAS_PUBLICAS:
            continue
        for metodo in metodos:
            url = re.sub(r"\{[^}]+\}", "1", path)
            r = client.request(metodo.upper(), url)
            assert r.status_code == 401, f"{metodo.upper()} {path} responde {r.status_code} sin token"
            probadas += 1
    assert probadas > 20, f"solo se probaron {probadas} rutas"


def test_exportar_presupuesto_con_fecha_base_no_da_500(client, ha):
    # Regresión: 'date' no estaba importado en routers/presupuesto.py (NameError -> 500)
    r = client.post("/api/presupuesto/exportar-a-fijos", json={"fecha_base": "2026-02-10"}, headers=ha)
    assert r.status_code < 500, r.text
    r = client.post("/api/presupuesto/exportar-a-fijos", json={"fecha_base": "2026-13-45"}, headers=ha)
    assert r.status_code == 400, r.text


def _b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def test_jwt_alg_none_y_algoritmos_ajenos_rechazados(client, ua):
    claims = {"sub": str(ua["id"]), "username": ua["username"], "role": "admin", "db_name": ua["db_name"],
              "exp": int(time.time()) + 600}
    cuerpo = _b64(json.dumps(claims).encode())
    for alg in ("none", "None", "NONE"):
        token = f"{_b64(json.dumps({'alg': alg, 'typ': 'JWT'}).encode())}.{cuerpo}."
        assert client.get("/api/resumen", headers={"Authorization": f"Bearer {token}"}).status_code == 401, alg
    # Misma clave pero otro algoritmo HMAC, y HS256 con otra clave: ambos deben fallar.
    otro_alg = jwt.encode(claims, security.SECRET_KEY, algorithm="HS512")
    otra_clave = jwt.encode(claims, "x" * 48, algorithm="HS256")
    for token in (otro_alg, otra_clave):
        assert client.get("/api/resumen", headers={"Authorization": f"Bearer {token}"}).status_code == 401


def test_restore_rechaza_archivos_malos_sin_tocar_datos(client, ub, hb):
    for mov in (dict(MOV, tipo="ingreso", monto=1000.0, descripcion="ingreso-de-B"), dict(MOV, descripcion="dato-de-B")):
        r = client.post("/api/transacciones", json=mov, headers=hb)
        assert r.status_code in (200, 201), r.text
    antes = client.get("/api/transacciones", headers=hb).json()
    respaldo = client.get("/api/backup", headers=hb).content
    assert respaldo[:16] == b"SQLite format 3\x00"

    sin_esquema = os.path.join(TMP, "ajena.db")
    con = sqlite3.connect(sin_esquema)
    con.execute("CREATE TABLE cosas (x)")
    con.commit()
    con.close()
    with open(sin_esquema, "rb") as f:
        sin_esquema = f.read()

    # Un SQLite válido pero SIN tablas (las migraciones lo rellenarían con el esquema vacío y borrarían los datos) y un respaldo con una tabla ajena al esquema
    sin_tablas = os.path.join(TMP, "sin_tablas.db")
    con = sqlite3.connect(sin_tablas)
    con.execute("CREATE TABLE x (a)")
    con.execute("DROP TABLE x")   # queda un archivo SQLite con cabecera válida y cero tablas, a versión de esquema 0
    con.commit()
    con.close()
    with open(sin_tablas, "rb") as f:
        sin_tablas = f.read()
    con_ajena = os.path.join(TMP, "con_ajena.db")
    with open(con_ajena, "wb") as f:
        f.write(respaldo)
    con = sqlite3.connect(con_ajena)
    con.execute("CREATE TABLE tabla_ajena (a)")
    con.commit()
    con.close()
    with open(con_ajena, "rb") as f:
        con_ajena = f.read()

    malos = {
        "SQLite válido sin ninguna tabla": ("respaldo.db", sin_tablas),
        "respaldo con una tabla ajena al esquema": ("respaldo.db", con_ajena),
        "extension .txt": ("respaldo.txt", respaldo),
        "extension doble": ("respaldo.db.php", respaldo),
        "vacio": ("respaldo.db", b""),
        "bytes al azar": ("respaldo.db", os.urandom(8192)),
        "cabecera SQLite + basura": ("respaldo.db", b"SQLite format 3\x00" + os.urandom(8192)),
        "truncado": ("respaldo.db", respaldo[: len(respaldo) // 2]),
        "SQLite sin esquema de la app": ("respaldo.db", sin_esquema),
        "demasiado grande": ("respaldo.db", b"SQLite format 3\x00" + b"\0" * (50 * 1024 * 1024)),
    }
    for caso, (nombre, contenido) in malos.items():
        r = client.post("/api/restore", files={"file": (nombre, contenido, "application/octet-stream")}, headers=hb)
        assert r.status_code == 400, f"{caso}: {r.status_code} {r.text[:200]}"
        assert client.get("/api/transacciones", headers=hb).json() == antes, f"{caso}: alteró los datos"

    # Un respaldo legítimo sí se restaura y conserva los datos.
    r = client.post("/api/restore", files={"file": ("respaldo.db", respaldo, "application/octet-stream")}, headers=hb)
    assert r.status_code == 200, r.text
    assert client.get("/api/transacciones", headers=hb).json() == antes


def test_restore_guarda_una_copia_previa_con_lo_ultimo_escrito(client, hb):
    """La copia de seguridad previa a restaurar es un respaldo en caliente: antes copiaba solo el archivo principal y, con la base en WAL,
    no traía lo último escrito."""
    client.post("/api/transacciones", json=dict(MOV, tipo="ingreso", monto=500.0, descripcion="base-del-respaldo"), headers=hb)
    respaldo = client.get("/api/backup", headers=hb).content
    client.post("/api/transacciones", json=dict(MOV, descripcion="ultimo-antes-de-restaurar"), headers=hb)
    r = client.post("/api/restore", files={"file": ("respaldo.db", respaldo, "application/octet-stream")}, headers=hb)
    assert r.status_code == 200, r.text
    assert "ultimo-antes-de-restaurar" not in json.dumps(client.get("/api/transacciones", headers=hb).json()), "se restauró el respaldo"
    copias = [os.path.join(d, f) for d, _, fs in os.walk(TMP) for f in fs if f.endswith(".db.bak")]
    assert any("ultimo-antes-de-restaurar" in "".join(str(f) for f in sqlite3.connect(c).execute("SELECT descripcion FROM transacciones").fetchall()) for c in copias), copias


def test_restore_rechaza_esquema_futuro_columnas_extra_y_tipos_incompatibles(client, hb):
    """Un respaldo que la app no puede usar sin romper cosas se rechaza y no toca los datos del usuario."""
    antes = client.get("/api/transacciones", headers=hb).json()
    respaldo = client.get("/api/backup", headers=hb).content

    def _variante(nombre, sql):
        ruta = os.path.join(TMP, nombre)
        with open(ruta, "wb") as f:
            f.write(respaldo)
        con = sqlite3.connect(ruta)
        con.execute(sql)
        con.commit()
        con.close()
        with open(ruta, "rb") as f:
            return f.read()

    casos = {
        "esquema de una versión futura": _variante("esquema_futuro.db", "PRAGMA user_version = 99"),
        "columna que no es del esquema": _variante("columna_extra.db", "ALTER TABLE transacciones ADD COLUMN extra TEXT NOT NULL DEFAULT ''"),
        "texto donde va un monto": _variante("monto_texto.db", "UPDATE transacciones SET monto = 'abc'"),
    }
    for nombre, contenido in casos.items():
        r = client.post("/api/restore", files={"file": ("respaldo.db", contenido, "application/octet-stream")}, headers=hb)
        assert r.status_code == 400, (nombre, r.status_code, r.text)
    assert client.get("/api/transacciones", headers=hb).json() == antes


def test_restore_solo_afecta_al_propio_tenant(client, ha, hb):
    datos_a = client.get("/api/transacciones", headers=ha).json()
    respaldo_b = client.get("/api/backup", headers=hb).content
    # B sube su respaldo con un token de B: A no debe cambiar.
    r = client.post("/api/restore", files={"file": ("x.db", respaldo_b, "application/octet-stream")}, headers=hb)
    assert r.status_code == 200, r.text
    assert client.get("/api/transacciones", headers=ha).json() == datos_a
    assert client.post("/api/restore", files={"file": ("x.db", respaldo_b, "application/octet-stream")}).status_code == 401


def test_health_publico_solo_dice_si_responde(client):
    """/health es público: solo informa si el servicio responde. El estado interno requiere administrador."""
    r = client.get("/health")
    assert r.status_code == 200, r.text
    assert r.json() == {"status": "ok"}, r.json()
    assert client.get("/api/salud/detalle").status_code == 401
    assert client.get("/api/salud/detalle", headers=_login(client, "usuario_a")).status_code == 403
    detalle = client.get("/api/salud/detalle", headers=_login(client, "admin", os.environ["DEFAULT_ADMIN_PASSWORD"])).json()
    assert set(detalle) == {"status", "base_maestra"}, detalle


def test_login_bloquea_tras_5_fallos(client):
    _crear_usuario("bruteforce")
    codigos = [client.post("/auth/login", json={"username": "bruteforce", "password": "mal"}).status_code for _ in range(6)]
    assert codigos[:5] == [401] * 5 and codigos[5] == 429, codigos
    assert client.post("/auth/login", json={"username": "bruteforce", "password": PASS}).status_code == 429


def test_borrar_retiro_de_meta_devuelve_el_dinero(client, ua, ha):
    assert client.post("/api/transacciones", json=dict(MOV, tipo="ingreso", monto=5000.0, descripcion="ingreso-meta"), headers=ha).status_code in (200, 201)
    client.post("/api/apartados", json={"nombre": "Viaje", "tipo": "meta", "meta_monto": 18000}, headers=ha)
    aid = next(a["id"] for a in client.get("/api/apartados", headers=ha).json() if a["nombre"] == "Viaje")
    assert client.post(f"/api/apartados/{aid}/movimiento", json={"monto": 1000, "accion": "depositar"}, headers=ha).status_code == 200
    assert client.post(f"/api/apartados/{aid}/movimiento", json={"monto": 300, "accion": "retirar"}, headers=ha).status_code == 200
    retiro = next(t for t in client.get("/api/transacciones", headers=ha).json() if t["apartado_id"] == aid and t["tipo"] == "ingreso")
    assert client.delete(f"/api/transacciones/{retiro['id']}", headers=ha).status_code == 200
    saldo = next(a["monto_actual"] for a in client.get("/api/apartados", headers=ha).json() if a["id"] == aid)
    # El retiro se deshace: el dinero vuelve a la meta
    assert saldo == 1000.0, saldo


def test_deposito_a_meta_no_cuenta_ingresos_programados_a_futuro(client):
    _crear_usuario("meta_futura")
    h = _login(client, "meta_futura")
    futuro = (date.today() + timedelta(days=30)).isoformat()
    assert client.post("/api/transacciones", json=dict(MOV, tipo="ingreso", monto=5000.0, fecha=futuro, descripcion="cobro-futuro"), headers=h).status_code in (200, 201)
    client.post("/api/apartados", json={"nombre": "Viaje", "tipo": "meta", "meta_monto": 18000}, headers=h)
    aid = next(a["id"] for a in client.get("/api/apartados", headers=h).json() if a["nombre"] == "Viaje")
    # El cobro del mes que viene todavía no es dinero que se pueda guardar hoy
    r = client.post(f"/api/apartados/{aid}/movimiento", json={"monto": 1000, "accion": "depositar"}, headers=h)
    assert r.status_code == 400 and "MXN" in r.json()["detail"], r.text


def test_token_deja_de_valer_tras_cambiar_contrasena(client, ua):
    h = _login(client, "usuario_a")
    assert client.get("/api/resumen", headers=h).status_code == 200
    r = client.patch("/auth/profile", json={"password": "NuevaClave#2026", "current_password": PASS}, headers=h)
    assert r.status_code == 200, r.text
    assert client.get("/api/resumen", headers=h).status_code == 401
    # El token que devuelve el propio cambio sí sirve
    nuevo = {"Authorization": f"Bearer {r.json()['new_token']}"}
    assert client.get("/api/resumen", headers=nuevo).status_code == 200


def test_cambiar_contrasena_exige_la_actual_y_8_caracteres(client, hadmin):
    _crear_usuario("usuario_pwd")
    h = _login(client, "usuario_pwd")
    nueva = "OtraClave#2026"
    # Sin la actual, o con una equivocada, la contraseña no cambia
    assert client.patch("/auth/profile", json={"password": nueva}, headers=h).status_code == 400
    r = client.patch("/auth/profile", json={"password": nueva, "current_password": "equivocada"}, headers=h)
    assert r.status_code == 400 and "actual" in r.json()["detail"], r.text
    # Una nueva de menos de 8 caracteres se rechaza aunque la actual sea correcta
    assert client.patch("/auth/profile", json={"password": "Corta#7", "current_password": PASS}, headers=h).status_code == 422
    # Con la actual correcta sí cambia, y la nueva sirve para entrar
    r = client.patch("/auth/profile", json={"password": nueva, "current_password": PASS}, headers=h)
    assert r.status_code == 200, r.text
    assert client.post("/auth/login", json={"username": "usuario_pwd", "password": nueva}).status_code == 200
    # Cambiar el correo también pide la contraseña: con él se recupera la cuenta
    h2 = {"Authorization": f"Bearer {r.json()['new_token']}"}
    assert client.patch("/auth/profile", json={"email": "robado@test.local"}, headers=h2).status_code == 400
    assert client.patch("/auth/profile", json={"email": "pwd@test.local", "current_password": nueva}, headers=h2).status_code == 200
    # Un admin que cambia su propia contraseña por el panel también debe confirmar la actual
    admin_id = client.get("/auth/me", headers=hadmin).json()["user"]["id"]
    assert client.patch(f"/admin/users/{admin_id}", json={"password": "AdminNueva#2026"}, headers=hadmin).status_code == 400
    # Crear usuarios con menos de 8 caracteres también se rechaza
    assert client.post("/admin/users", json={"username": "corta_pwd", "password": "1234567"}, headers=hadmin).status_code == 422


def test_reset_no_revela_existencia_de_cuenta(client):
    _crear_usuario("usuario_reset")
    inexistente = client.post("/auth/reset-password", json={"identifier": "nadie_asi", "code": "123456", "new_password": "Otra#Clave2026"})
    erroneo = client.post("/auth/reset-password", json={"identifier": "usuario_reset", "code": "123456", "new_password": "Otra#Clave2026"})
    assert inexistente.status_code == erroneo.status_code == 400
    assert inexistente.json()["detail"] == erroneo.json()["detail"], (inexistente.text, erroneo.text)


def test_sincronizar_tiene_enfriamiento(client, ha):
    primera = client.post("/api/inversiones/sincronizar", headers=ha)
    segunda = client.post("/api/inversiones/sincronizar", headers=ha)
    assert primera.status_code == 200, primera.text
    assert segunda.status_code == 429, segunda.text


def test_rendimiento_con_fecha_fuera_de_rango_se_rechaza(client, ha):
    r = client.post("/api/rendimiento", json={"nombre": "Viejo", "capital": 1000, "tasa_anual": 10, "fecha_inicio": "0001-01-01"}, headers=ha)
    assert r.status_code == 422, r.text


def test_excel_no_convierte_texto_en_formula(client, ha):
    import io
    import openpyxl
    client.post("/api/apartados", json={"nombre": "=1+1", "tipo": "libre"}, headers=ha)
    r = client.get("/api/exportar-excel?moneda_base=MXN", headers=ha)
    assert r.status_code == 200, r.text
    libro = openpyxl.load_workbook(io.BytesIO(r.content))
    tipos = [c.data_type for fila in libro["Resumen General"].iter_rows() for c in fila if c.value == "=1+1"]
    assert tipos and all(t == "s" for t in tipos), tipos


def test_cancelar_un_movimiento_deja_constancia_aislada_y_sale_en_el_excel(client, ha, hb):
    import io
    import openpyxl
    assert client.post("/api/transacciones", json=dict(MOV, tipo="ingreso", monto=1000.0, descripcion="base-A"), headers=ha).status_code in (200, 201)
    assert client.post("/api/transacciones", json=dict(MOV, monto=200.0, descripcion="cancelame-A"), headers=ha).status_code in (200, 201)
    id_gasto = next(t["id"] for t in client.get("/api/transacciones", headers=ha).json() if t["descripcion"] == "cancelame-A")
    antes = client.get("/api/resumen?moneda_base=MXN", headers=ha).json()["balance"]

    assert client.delete(f"/api/transacciones/{id_gasto}?modo=otro", headers=ha).status_code == 422
    r = client.delete(f"/api/transacciones/{id_gasto}?modo=cancelar", headers=ha)
    assert r.status_code == 200 and "cancelada" in r.json()["mensaje"].lower(), r.text

    # El dinero vuelve y el movimiento ya no cuenta, pero queda constancia
    assert client.get("/api/resumen?moneda_base=MXN", headers=ha).json()["balance"] == antes + 200.0
    assert all(t["descripcion"] != "cancelame-A" for t in client.get("/api/transacciones", headers=ha).json())
    canceladas = client.get("/api/transacciones/canceladas", headers=ha).json()
    assert [(c["descripcion"], c["monto"], c["estado"]) for c in canceladas] == [("cancelame-A", 200.0, "cancelado")], canceladas

    # Otro usuario no ve ni borra los cancelados ajenos
    assert client.get("/api/transacciones/canceladas", headers=hb).json() == []
    assert client.delete(f"/api/transacciones/canceladas/{canceladas[0]['id']}", headers=hb).status_code == 404
    assert len(client.get("/api/transacciones/canceladas", headers=ha).json()) == 1

    # El Excel lo lista en su hoja aparte, y no en Movimientos
    libro = openpyxl.load_workbook(io.BytesIO(client.get("/api/exportar-excel?moneda_base=MXN", headers=ha).content))
    assert "Cancelados" in libro.sheetnames, libro.sheetnames
    textos = lambda hoja: [c.value for fila in libro[hoja].iter_rows() for c in fila]
    assert "cancelame-A" in textos("Cancelados") and "cancelame-A" not in textos("Movimientos")

    # Borrarlo del todo no toca el saldo
    assert client.delete(f"/api/transacciones/canceladas/{canceladas[0]['id']}", headers=ha).status_code == 200
    assert client.get("/api/transacciones/canceladas", headers=ha).json() == []
    assert client.get("/api/resumen?moneda_base=MXN", headers=ha).json()["balance"] == antes + 200.0


def test_restore_rechaza_triggers_y_textos_enormes(client, hb):
    antes = client.get("/api/transacciones", headers=hb).json()
    respaldo = client.get("/api/backup", headers=hb).content

    def _variante(nombre, sql):
        ruta = os.path.join(TMP, nombre)
        with open(ruta, "wb") as f:
            f.write(respaldo)
        con = sqlite3.connect(ruta)
        con.execute(sql)
        con.commit()
        con.close()
        with open(ruta, "rb") as f:
            return f.read()

    casos = {
        "trigger": _variante("con_trigger.db", "CREATE TRIGGER t AFTER INSERT ON transacciones BEGIN SELECT 1; END"),
        "texto enorme": _variante("texto_enorme.db", "UPDATE transacciones SET descripcion = substr(hex(randomblob(4000)), 1, 3000)"),
    }
    for nombre, contenido in casos.items():
        r = client.post("/api/restore", files={"file": ("respaldo.db", contenido, "application/octet-stream")}, headers=hb)
        assert r.status_code == 400, (nombre, r.status_code, r.text)
    assert client.get("/api/transacciones", headers=hb).json() == antes
    # El trigger se rechaza antes de migrar: las migraciones nunca corren con un trigger ajeno dentro
    import routers.respaldo as rrespaldo
    migrar = rrespaldo.init_tenant_db
    rrespaldo.init_tenant_db = lambda *a, **k: (_ for _ in ()).throw(AssertionError("se migró un respaldo con trigger"))
    try:
        r = client.post("/api/restore", files={"file": ("respaldo.db", casos["trigger"], "application/octet-stream")}, headers=hb)
        assert r.status_code == 400, r.text
    finally:
        rrespaldo.init_tenant_db = migrar


def test_el_excel_no_trata_como_formula_un_texto_que_empieza_con_tabulador_o_retorno(client):
    import export_service
    from openpyxl import Workbook
    hoja = Workbook().active
    for texto in ("\t=1+1", "\r=2+2", "=3+3", "+4", "-5", "@SUM(A1)", "normal"):
        hoja["A1"] = texto
        assert export_service._como_texto(hoja["A1"]).data_type == ("s" if texto != "normal" else hoja["A1"].data_type), texto
    hoja["A1"] = "\t=1+1"
    assert export_service._como_texto(hoja["A1"]).data_type == "s", "el tabulador al inicio ya no abre una fórmula en Excel"


def test_tarjetas_por_porcentaje_no_se_guardan_en_cero(client, ha):
    cfg_original = client.get("/api/presupuesto", headers=ha).json()["config"]
    try:
        r = client.put("/api/presupuesto/config", json={"ingreso_base": 10000, "frecuencia": "mensual", "subdivision_tipo": "ninguna"}, headers=ha)
        assert r.status_code == 200, r.text
        # La interfaz envía monto 0 y porcentaje 25: manda el porcentaje
        r = client.post("/api/presupuesto/tarjetas", json={"nombre": "Pct prueba", "unidad_orden": 1, "monto": 0, "porcentaje": 25}, headers=ha)
        assert r.status_code == 201 and r.json()["monto"] == 2500.0 and r.json()["porcentaje"] == 25.0, r.text
        tid = r.json()["id"]
        r = client.patch(f"/api/presupuesto/tarjetas/{tid}", json={"nombre": "Pct prueba 2", "monto": 0, "porcentaje": 10}, headers=ha)
        assert r.status_code == 200 and r.json()["monto"] == 1000.0, r.text
        # Más de 100% se rechaza con 422
        r = client.post("/api/presupuesto/tarjetas", json={"nombre": "Alto", "unidad_orden": 1, "porcentaje": 120}, headers=ha)
        assert r.status_code == 422, r.text
        # Sin ingreso base no se puede convertir un porcentaje: error claro, no una tarjeta en 0%
        client.put("/api/presupuesto/config", json={"ingreso_base": 0, "frecuencia": "mensual", "subdivision_tipo": "ninguna"}, headers=ha)
        r = client.post("/api/presupuesto/tarjetas", json={"nombre": "Sin ingreso", "unidad_orden": 1, "monto": 0, "porcentaje": 25}, headers=ha)
        assert r.status_code == 422 and "ingreso fijo base" in r.text, r.text
        client.delete(f"/api/presupuesto/tarjetas/{tid}", headers=ha)
    finally:
        client.put("/api/presupuesto/config", json={"ingreso_base": cfg_original["ingreso_base"], "frecuencia": cfg_original["frecuencia"],
                                                    "subdivision_tipo": cfg_original.get("subdivision_tipo") or "ninguna"}, headers=ha)


def test_msi_en_el_presupuesto_por_api(client, ha):
    cfg_original = client.get("/api/presupuesto", headers=ha).json()["config"]
    try:
        r = client.put("/api/presupuesto/config", json={"ingreso_base": 10000, "frecuencia": "semanal", "subdivision_tipo": "ninguna"}, headers=ha)
        assert r.status_code == 200, r.text
        # Una compra a meses necesita su plazo
        r = client.post("/api/presupuesto/tarjetas", json={"nombre": "Celular MSI", "monto": 800, "unidad_orden": 1, "tipo": "msi"}, headers=ha)
        assert r.status_code == 422 and "meses" in r.text, r.text
        r = client.post("/api/presupuesto/tarjetas", json={"nombre": "Celular MSI", "monto": 800, "unidad_orden": 1, "tipo": "msi", "msi_cuotas": 12}, headers=ha)
        assert r.status_code == 201, r.text
        tarjeta = r.json()
        assert tarjeta["tipo"] == "msi" and tarjeta["msi_cuotas"] == 12, tarjeta
        # Pasarla a normal limpia el plazo
        r = client.patch(f"/api/presupuesto/tarjetas/{tarjeta['id']}", json={"tipo": "normal"}, headers=ha)
        assert r.status_code == 200 and r.json()["tipo"] == "normal" and r.json()["msi_cuotas"] is None, r.text
        client.delete(f"/api/presupuesto/tarjetas/{tarjeta['id']}", headers=ha)
    finally:
        client.put("/api/presupuesto/config", json={
            "ingreso_base": cfg_original["ingreso_base"], "frecuencia": cfg_original["frecuencia"],
            "subdivision_tipo": "ninguna"}, headers=ha)


def test_fijo_quincenal_editado_cae_en_dia_15_o_fin_de_mes(client, ha):
    hoy = date.today()
    r = client.post("/api/recurrentes", json={"descripcion": "Nómina prueba", "tipo": "ingreso", "frecuencia": "quincenal",
                                              "monto": 9000, "fecha_inicio": hoy.isoformat()}, headers=ha)
    assert r.status_code == 201, r.text
    rid = r.json()["id"]
    # El día 20 del mes siguiente no es 15 ni fin de mes: se lleva al primer cobro de su quincena (fin de mes)
    dia_20 = (hoy.replace(day=1) + timedelta(days=32)).replace(day=20)
    fin_de_mes = (dia_20.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
    r = client.patch(f"/api/recurrentes/{rid}", json={"proxima_fecha": dia_20.isoformat()}, headers=ha)
    assert r.status_code == 200 and r.json()["proxima_fecha"] == fin_de_mes.isoformat(), r.text
    client.delete(f"/api/recurrentes/{rid}", headers=ha)


def test_cambiar_a_quincenal_sin_fecha_reancla_el_proximo_cargo(client, ha):
    hoy = date.today()
    r = client.post("/api/recurrentes", json={"descripcion": "Ingreso mensual prueba", "tipo": "ingreso", "frecuencia": "mensual",
                                              "monto": 300, "fecha_inicio": hoy.isoformat()}, headers=ha)
    assert r.status_code == 201, r.text
    rid = r.json()["id"]
    # Sin nueva fecha, el cambio a quincenal lleva el próximo cargo al día 15 o fin de mes, nunca antes de hoy
    r = client.patch(f"/api/recurrentes/{rid}", json={"frecuencia": "quincenal"}, headers=ha)
    assert r.status_code == 200, r.text
    prox = date.fromisoformat(r.json()["proxima_fecha"])
    es_fin_de_mes = (prox + timedelta(days=1)).day == 1
    assert prox >= hoy and (prox.day == 15 or es_fin_de_mes), r.text
    client.delete(f"/api/recurrentes/{rid}", headers=ha)


def test_editar_al_fin_de_febrero_no_corre_el_mensual_del_31(client, ha):
    r = client.post("/api/recurrentes", json={"descripcion": "Ingreso del 31 prueba", "tipo": "ingreso", "frecuencia": "mensual",
                                              "monto": 300, "fecha_inicio": "2027-01-31"}, headers=ha)
    assert r.status_code == 201, r.text
    rid = r.json()["id"]
    try:
        # Se mueve el próximo cargo al último día de febrero: el ancla del 31 no debe cambiar
        r = client.patch(f"/api/recurrentes/{rid}", json={"proxima_fecha": "2027-02-28"}, headers=ha)
        assert r.status_code == 200 and r.json()["proxima_fecha"] == "2027-02-28", r.text
        fila = next(f for f in client.get("/api/recurrentes", headers=ha).json() if f["id"] == rid)
        assert fila["dia"] == 31 and fila["proxima_fecha"] == "2027-02-28", fila
    finally:
        client.delete(f"/api/recurrentes/{rid}", headers=ha)


def test_dia_de_cobro_lo_fija_el_pago_1_y_guardar_el_ingreso_no_lo_borra(client, ha):
    estado = client.get("/api/presupuesto", headers=ha).json()
    cfg_original, dia_original = estado["config"], estado["unidades"][0]["dia_pago"]
    try:
        r = client.put("/api/presupuesto/unidades/1", json={"dia_pago": 12}, headers=ha)
        assert r.status_code == 200, r.text
        # Guardar el ingreso sin enviar día no lo borra: el día sale del pago 1
        r = client.put("/api/presupuesto/config", json={"ingreso_base": 10000, "frecuencia": "mensual", "subdivision_tipo": "ninguna"}, headers=ha)
        assert r.status_code == 200 and r.json()["config"]["dia_pago"] == 12, r.text
    finally:
        client.put(f"/api/presupuesto/unidades/1", json={"dia_pago": dia_original}, headers=ha)
        client.put("/api/presupuesto/config", json={
            "ingreso_base": cfg_original["ingreso_base"], "frecuencia": cfg_original["frecuencia"],
            "subdivision_tipo": "ninguna"}, headers=ha)


def test_pagos_del_presupuesto_por_api(client, ha):
    cfg_original = client.get("/api/presupuesto", headers=ha).json()["config"]
    try:
        r = client.put("/api/presupuesto/config", json={"ingreso_base": 10000, "frecuencia": "semanal", "subdivision_tipo": "ninguna"}, headers=ha)
        assert r.status_code == 200, r.text
        unidades = r.json()["unidades"]
        assert [u["activa"] for u in unidades] == [True, True, True, True], unidades
        # Las fechas de pago van en orden creciente
        for orden, dia in [(1, 5), (2, 12), (3, 19), (4, 26)]:
            assert client.put(f"/api/presupuesto/unidades/{orden}", json={"dia_pago": dia}, headers=ha).status_code == 200
        r = client.put("/api/presupuesto/unidades/2", json={"dia_pago": 3}, headers=ha)
        assert r.status_code == 422 and "orden creciente" in r.text, r.text
        client.put("/api/presupuesto/unidades/2", json={"dia_pago": 12}, headers=ha)
        # Una tarjeta de pago toma el día del pago y no admite más que el ingreso de ese pago
        r = client.post("/api/presupuesto/tarjetas", json={"nombre": "Renta semana", "monto": 4000, "unidad_orden": 1, "dia_pago": 28}, headers=ha)
        assert r.status_code == 201 and r.json()["unidad_orden"] == 1 and r.json()["dia_pago"] is None, r.text
        tid = r.json()["id"]
        r = client.post("/api/presupuesto/tarjetas", json={"nombre": "Exceso", "monto": 7000, "unidad_orden": 1}, headers=ha)
        assert r.status_code == 422 and "pago 1" in r.text, r.text
        # Con frecuencia mensual solo hay un pago: no se puede dejar una tarjeta en el pago 3
        r = client.post("/api/presupuesto/tarjetas", json={"nombre": "Pago tres", "monto": 500, "unidad_orden": 3}, headers=ha)
        assert r.status_code == 201, r.text
        tid3 = r.json()["id"]
        r = client.put("/api/presupuesto/config", json={"ingreso_base": 10000, "frecuencia": "mensual", "subdivision_tipo": "ninguna"}, headers=ha)
        assert r.status_code == 422 and "frecuencia mensual" in r.text, r.text
        client.delete(f"/api/presupuesto/tarjetas/{tid3}", headers=ha)
        # Exportar: la tarjeta de pago sale como fijo en la fecha de su pago, el tablero general no se mezcla
        r = client.post("/api/presupuesto/exportar-a-fijos", json={}, headers=ha)
        assert r.status_code == 200, r.text
        estado = client.get("/api/presupuesto", headers=ha).json()
        pago1 = next(u for u in estado["unidades"] if u["orden"] == 1)
        assert [t["nombre"] for t in pago1["tarjetas"]] == ["Renta semana"], pago1
        assert [t["nombre"] for t in estado["tarjetas"]].count("Renta semana") == 1, estado["tarjetas"]
        client.delete(f"/api/presupuesto/tarjetas/{tid}", headers=ha)
    finally:
        for orden in range(1, 5):
            client.put(f"/api/presupuesto/unidades/{orden}", json={"dia_pago": None}, headers=ha)
        client.put("/api/presupuesto/config", json={"ingreso_base": cfg_original["ingreso_base"], "frecuencia": cfg_original["frecuencia"],
                                                    "subdivision_tipo": cfg_original.get("subdivision_tipo") or "ninguna"}, headers=ha)


def test_hsts_solo_sobre_https(client):
    assert "strict-transport-security" not in client.get("/login").headers
    assert "strict-transport-security" in client.get("/login", headers={"X-Forwarded-Proto": "https"}).headers
    assert "strict-transport-security" in client.get("/login", headers={"CF-Visitor": '{"scheme":"https"}'}).headers


def test_csp_no_permite_scripts_inline(client):
    csp = client.get("/login").headers["content-security-policy"]
    script_src = next(d for d in csp.split(";") if d.strip().startswith("script-src"))
    assert "'unsafe-inline'" not in script_src and "'unsafe-eval'" not in script_src, script_src
    assert "default-src 'self'" in csp


def test_las_tipografias_se_sirven_desde_este_servidor_y_la_csp_no_abre_dominios_de_terceros(client):
    """Las fuentes viven en static/fonts: antes venían de fonts.googleapis.com, una hoja de estilo externa que bloquea el pintado
    (una petición colgada dejaba la página en blanco) y que mandaba la IP de cada visitante a Google."""
    csp = client.get("/login").headers["content-security-policy"]
    assert "fonts.googleapis.com" not in csp and "fonts.gstatic.com" not in csp, csp
    font_src = next(d for d in csp.split(";") if d.strip().startswith("font-src"))
    assert "'self'" in font_src, font_src
    for archivo in ("hanken-grotesk-latin", "hanken-grotesk-latin-ext", "fraunces-latin", "fraunces-latin-ext"):
        r = client.get(f"/static/fonts/{archivo}.woff2")
        assert r.status_code == 200 and r.content[:4] == b"wOF2", (archivo, r.status_code, r.content[:4])
    css = client.get("/static/css/fuentes.css").text
    assert "Hanken Grotesk" in css and "Fraunces" in css and "fonts.g" not in css
    for licencia in ("OFL-Fraunces.txt", "OFL-HankenGrotesk.txt"):
        assert client.get(f"/static/fonts/{licencia}").status_code == 200, licencia
    # Chart.js también: un script de un CDN corre con acceso a la sesión, así que va alojado y la CSP no nombra a nadie más
    assert "jsdelivr" not in csp, csp
    script_src = next(d for d in csp.split(";") if d.strip().startswith("script-src"))
    assert script_src.split()[1:] == ["'self'"], script_src
    html = client.get("/login").text   # la página de la app (en el SaaS, «/» es la landing)
    assert "/static/vendor/chart-4.4.1.umd.js" in html and "jsdelivr" not in html
    r = client.get("/static/vendor/chart-4.4.1.umd.js")
    assert r.status_code == 200 and "Chart.js v4.4.1" in r.text[:200], (r.status_code, r.text[:80])
    assert client.get("/static/vendor/LICENSE-ChartJS.txt").status_code == 200


def test_arranque_define_la_ruta_de_clave_inicial(client):
    """La rutina de arranque escribe admin_inicial.txt en DATA_DIR; main debe importar ese símbolo."""
    import database
    import main
    assert main.DATA_DIR == database.DATA_DIR


def test_distribucion_subperiodos_se_valida_al_guardar(client, ha):
    """Un monto no numérico o un porcentaje fuera de rango no se guarda: rompería la lectura del presupuesto."""
    base = {"nombre": "Distribucion prueba", "unidad_orden": 1, "monto": 0}
    r = client.post("/api/presupuesto/tarjetas", json={**base, "distribucion_subperiodos": [{"monto": "abc"}]}, headers=ha)
    assert r.status_code == 422, r.text
    r = client.post("/api/presupuesto/tarjetas", json={**base, "distribucion_subperiodos": [{"porcentaje": 120}]}, headers=ha)
    assert r.status_code == 422, r.text
    r = client.post("/api/presupuesto/tarjetas", json={**base, "distribucion_subperiodos": [{"id": "q1", "nombre": "Q1", "monto": 0, "dia": 5}]}, headers=ha)
    assert r.status_code == 201, r.text
    client.delete(f"/api/presupuesto/tarjetas/{r.json()['id']}", headers=ha)


def test_listas_de_ids_tienen_tope_y_nombre_de_excel_es_seguro(client, ha):
    """Listas de IDs acotadas (422 si exceden el tope) y la moneda del nombre de archivo nunca llega sin normalizar."""
    r = client.post("/api/transacciones/eliminar-lote", json={"ids": list(range(1001))}, headers=ha)
    assert r.status_code == 422, r.text
    r = client.post("/api/presupuesto/exportar-a-fijos", json={"tarjetas_ids": list(range(1001))}, headers=ha)
    assert r.status_code == 422, r.text
    r = client.get('/api/exportar-excel?moneda_base=XX%22%3Bx', headers=ha)
    assert r.status_code == 200, r.text
    cabecera = r.headers["content-disposition"]
    assert "_MXN_" in cabecera and "XX" not in cabecera, cabecera


def test_moneda_base_solo_acepta_monedas_soportadas(client, ha):
    """Una moneda desconocida daría cifras sin convertir etiquetadas como tal: se rechaza con 422."""
    for ruta in ("/api/resumen", "/api/gastos-por-categoria", "/api/inversiones", "/api/rendimiento"):
        r = client.get(f"{ruta}?moneda_base=GBP", headers=ha)
        assert r.status_code == 422, (ruta, r.text)
    r = client.get("/api/resumen?moneda_base=usd", headers=ha)
    assert r.status_code == 200, r.text


@contextmanager
def _parchar(modulo, **reemplazos):
    """Sustituye funciones de un módulo (p. ej. el mercado) y las restaura al salir, incluso si la prueba falla."""
    originales = {nombre: getattr(modulo, nombre) for nombre in reemplazos}
    for nombre, valor in reemplazos.items():
        setattr(modulo, nombre, valor)
    try:
        yield
    finally:
        for nombre, valor in originales.items():
            setattr(modulo, nombre, valor)


def test_inversion_se_valora_en_cada_moneda_base(client, ha):
    """Con tasas fijas, cada posición se convierte a la moneda base pedida (USD->MXN, USD->EUR, MXN->USD)."""
    creadas = []
    with _parchar(rinversiones, obtener_tasas_cambio=lambda: {"MXN": 20.0, "EUR": 0.5}):
        try:
            for datos in (
                {"ticker": "VALUSD", "cantidad": 2, "precio_promedio": 100, "precio_actual": 110, "moneda": "USD"},
                {"ticker": "VALMX.MX", "cantidad": 10, "precio_promedio": 40, "precio_actual": 50, "moneda": "MXN"},
            ):
                r = client.post("/api/inversiones", json=datos, headers=ha)
                assert r.status_code == 201, r.text
                creadas.append(r.json()["id"])
            # USD: 2 x 110 = 220 ; MXN: 10 x 50 = 500 MXN = 25 USD = 12.5 EUR
            esperado = {"MXN": 4900.0, "USD": 245.0, "EUR": 122.5}
            for base, total in esperado.items():
                r = client.get(f"/api/inversiones?moneda_base={base}", headers=ha)
                assert r.status_code == 200, r.text
                obtenido = r.json()["resumen"]["total_valor_actual"]
                assert abs(obtenido - total) < 0.01, (base, obtenido, total)
        finally:
            for inv_id in creadas:
                client.delete(f"/api/inversiones/{inv_id}", headers=ha)


def test_fallo_del_mercado_no_rompe_alta_ni_sincronizacion(client, hb):
    """Sin respuesta del proveedor: el alta usa el precio de compra y la sincronización lo reporta sin error 500."""
    sin_mercado = {
        "consultar_precio_y_moneda_mercado": lambda ticker: (None, None),
        "cotizar_varios": lambda tickers: {t: (None, None) for t in tickers},
    }
    with _parchar(rinversiones, **sin_mercado):
        r = client.post("/api/inversiones", json={"ticker": "SINPRECIO", "cantidad": 3, "precio_promedio": 25, "moneda": "USD"}, headers=hb)
        assert r.status_code == 201, r.text
        inv_id = r.json()["id"]
        try:
            posicion = next(p for p in client.get("/api/inversiones", headers=hb).json()["posiciones"] if p["id"] == inv_id)
            assert posicion["precio_actual"] == 25, posicion
            r = client.post("/api/inversiones/sincronizar", headers=hb)
            assert r.status_code == 200, r.text
            assert "SINPRECIO" in r.json()["no_actualizados"] and r.json()["actualizados"] == [], r.text
        finally:
            client.delete(f"/api/inversiones/{inv_id}", headers=hb)


def test_cotizacion_sin_respuesta_del_mercado_da_404(client, ha):
    with _parchar(rinversiones, consultar_precio_y_moneda_mercado=lambda ticker: (None, None)):
        r = client.get("/api/inversiones/cotizar/NOEXISTE", headers=ha)
    assert r.status_code == 404, r.text


def test_posicion_de_otro_usuario_no_se_edita_ni_borra(client, ha, hb):
    inv_id = client.post("/api/inversiones", json={"ticker": "AJENA", "cantidad": 1, "precio_promedio": 10, "precio_actual": 10, "moneda": "USD"}, headers=ha).json()["id"]
    try:
        assert client.put(f"/api/inversiones/{inv_id}", json={"cantidad": 999}, headers=hb).status_code == 404
        assert client.delete(f"/api/inversiones/{inv_id}", headers=hb).status_code == 404
        posicion = next(p for p in client.get("/api/inversiones", headers=ha).json()["posiciones"] if p["id"] == inv_id)
        assert posicion["cantidad"] == 1, posicion
    finally:
        client.delete(f"/api/inversiones/{inv_id}", headers=ha)


def test_health_responde_503_si_la_base_maestra_cae(client):
    def caida():
        raise sqlite3.OperationalError("disk I/O error")

    with _parchar(rsalud, get_master_conn=caida):
        r = client.get("/health")
    assert r.status_code == 503, r.text
    assert r.json() == {"status": "error"}, r.json()


def test_admin_crea_usuario_con_contrasena_valida_y_sin_duplicar(client, hadmin):
    corta = client.post("/admin/users", json={"username": "corta_test", "password": "1234567", "role": "user"}, headers=hadmin)
    assert corta.status_code == 422, corta.text

    nombre = f"nuevo_{time.time_ns() % 10**9}"
    cuerpo = {"username": nombre, "password": PASS, "role": "user"}
    r = client.post("/admin/users", json=cuerpo, headers=hadmin)
    assert r.status_code == 201, r.text
    try:
        dup = client.post("/admin/users", json=cuerpo, headers=hadmin)
        assert dup.status_code == 400, dup.text
    finally:
        client.request("DELETE", f"/admin/users/{r.json()['user']['id']}", json={"current_password": os.environ["DEFAULT_ADMIN_PASSWORD"]}, headers=hadmin)


def test_lote_que_falla_a_mitad_no_deja_cambios_a_medias(client):
    """Si un movimiento del lote no se puede deshacer, el lote entero se revierte: ninguna meta cambia de saldo."""
    _crear_usuario("usuario_lote")
    h = _login(client, "usuario_lote")
    assert client.post("/api/transacciones", json={"fecha": "2026-10-01", "monto": 10000, "tipo": "ingreso", "categoria_id": 12, "descripcion": "base"}, headers=h).status_code in (200, 201)
    fondo = client.post("/api/apartados", json={"nombre": "Fondo atomico", "tipo": "meta", "meta_monto": 5000}, headers=h).json()["id"]
    viaje = client.post("/api/apartados", json={"nombre": "Viaje atomico", "tipo": "meta", "meta_monto": 5000}, headers=h).json()["id"]
    assert client.post(f"/api/apartados/{fondo}/movimiento", json={"monto": 200, "accion": "depositar"}, headers=h).status_code in (200, 201)
    assert client.post(f"/api/apartados/{viaje}/movimiento", json={"monto": 1000, "accion": "depositar"}, headers=h).status_code in (200, 201)
    assert client.post(f"/api/apartados/{viaje}/movimiento", json={"monto": 600, "accion": "retirar"}, headers=h).status_code in (200, 201)

    movs = client.get("/api/transacciones", headers=h).json()
    deposito_fondo = [t["id"] for t in movs if t.get("apartado_id") == fondo and t["tipo"] == "gasto"][0]
    deposito_viaje = [t["id"] for t in movs if t.get("apartado_id") == viaje and t["tipo"] == "gasto"][0]

    def saldo(apartado_id):
        return next(a["monto_actual"] for a in client.get("/api/apartados", headers=h).json() if a["id"] == apartado_id)

    antes = (saldo(fondo), saldo(viaje))
    # El depósito del fondo sí se puede borrar; el del viaje no (ya se retiró parte). Va después: el primero se aplicó antes de fallar.
    r = client.post("/api/transacciones/eliminar-lote", json={"ids": [deposito_fondo, deposito_viaje], "forzar": True}, headers=h)
    assert r.status_code == 422 and "ya se retiró" in r.text, r.text
    assert (saldo(fondo), saldo(viaje)) == antes, "un lote fallido no debe cambiar ninguna meta"
    ids_despues = {t["id"] for t in client.get("/api/transacciones", headers=h).json()}
    assert deposito_fondo in ids_despues and deposito_viaje in ids_despues, "los movimientos siguen ahí"


def test_tenant_sin_db_name_falla_cerrado():
    """Sin db_name en la sesión la dependencia debe fallar, nunca abrir la base del admin (user_1.db)."""
    from types import SimpleNamespace
    peticion = SimpleNamespace(method="GET", url=SimpleNamespace(path="/api/resumen"))   # la dependencia ahora mira el método y la ruta para decidir el bloqueo de escritura
    gen = security.get_tenant_db(peticion, {"id": 2, "sub": "2"})
    try:
        next(gen)
    except KeyError:
        return
    raise AssertionError("get_tenant_db abrió una base sin db_name")


if __name__ == "__main__":
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from ejecutor import ejecutar, verificar_cobertura

    # Orden importante: una prueba desactiva un usuario y otra agota los intentos de login.
    with TestClient(app) as client:
        ua, ub = _crear_usuario("usuario_a"), _crear_usuario("usuario_b")
        ha, hb = _login(client, "usuario_a"), _login(client, "usuario_b")
        hadmin = _login(client, "admin", os.environ["DEFAULT_ADMIN_PASSWORD"])
        registradas = [
            (test_usuario_no_ve_ni_modifica_datos_de_otro, lambda: test_usuario_no_ve_ni_modifica_datos_de_otro(client, ua, ub, ha, hb)),
            (test_claims_forjados_en_jwt_no_cruzan_tenants, lambda: test_claims_forjados_en_jwt_no_cruzan_tenants(client, ua, ub, ha)),
            (test_tokens_invalidos_rechazados, lambda: test_tokens_invalidos_rechazados(client, ua)),
            (test_rbac_admin, lambda: test_rbac_admin(client, ha, hadmin)),
            (test_usuario_desactivado_pierde_acceso_inmediato, lambda: test_usuario_desactivado_pierde_acceso_inmediato(client)),
            (test_todas_las_rutas_api_y_admin_exigen_token, lambda: test_todas_las_rutas_api_y_admin_exigen_token(client)),
            (test_exportar_presupuesto_con_fecha_base_no_da_500, lambda: test_exportar_presupuesto_con_fecha_base_no_da_500(client, ha)),
            (test_jwt_alg_none_y_algoritmos_ajenos_rechazados, lambda: test_jwt_alg_none_y_algoritmos_ajenos_rechazados(client, ua)),
            (test_restore_rechaza_archivos_malos_sin_tocar_datos, lambda: test_restore_rechaza_archivos_malos_sin_tocar_datos(client, ub, hb)),
            (test_restore_guarda_una_copia_previa_con_lo_ultimo_escrito, lambda: test_restore_guarda_una_copia_previa_con_lo_ultimo_escrito(client, hb)),
            (test_restore_rechaza_esquema_futuro_columnas_extra_y_tipos_incompatibles, lambda: test_restore_rechaza_esquema_futuro_columnas_extra_y_tipos_incompatibles(client, hb)),
            (test_restore_solo_afecta_al_propio_tenant, lambda: test_restore_solo_afecta_al_propio_tenant(client, ha, hb)),
            (test_health_publico_solo_dice_si_responde, lambda: test_health_publico_solo_dice_si_responde(client)),
            (test_borrar_retiro_de_meta_devuelve_el_dinero, lambda: test_borrar_retiro_de_meta_devuelve_el_dinero(client, ua, ha)),
            (test_deposito_a_meta_no_cuenta_ingresos_programados_a_futuro, lambda: test_deposito_a_meta_no_cuenta_ingresos_programados_a_futuro(client)),
            (test_reset_no_revela_existencia_de_cuenta, lambda: test_reset_no_revela_existencia_de_cuenta(client)),
            (test_sincronizar_tiene_enfriamiento, lambda: test_sincronizar_tiene_enfriamiento(client, ha)),
            (test_rendimiento_con_fecha_fuera_de_rango_se_rechaza, lambda: test_rendimiento_con_fecha_fuera_de_rango_se_rechaza(client, ha)),
            (test_excel_no_convierte_texto_en_formula, lambda: test_excel_no_convierte_texto_en_formula(client, ha)),
            (test_cancelar_un_movimiento_deja_constancia_aislada_y_sale_en_el_excel, lambda: test_cancelar_un_movimiento_deja_constancia_aislada_y_sale_en_el_excel(client, ha, hb)),
            (test_arranque_define_la_ruta_de_clave_inicial, lambda: test_arranque_define_la_ruta_de_clave_inicial(client)),
            (test_distribucion_subperiodos_se_valida_al_guardar, lambda: test_distribucion_subperiodos_se_valida_al_guardar(client, ha)),
            (test_listas_de_ids_tienen_tope_y_nombre_de_excel_es_seguro, lambda: test_listas_de_ids_tienen_tope_y_nombre_de_excel_es_seguro(client, ha)),
            (test_moneda_base_solo_acepta_monedas_soportadas, lambda: test_moneda_base_solo_acepta_monedas_soportadas(client, ha)),
            (test_inversion_se_valora_en_cada_moneda_base, lambda: test_inversion_se_valora_en_cada_moneda_base(client, ha)),
            (test_fallo_del_mercado_no_rompe_alta_ni_sincronizacion, lambda: test_fallo_del_mercado_no_rompe_alta_ni_sincronizacion(client, hb)),
            (test_cotizacion_sin_respuesta_del_mercado_da_404, lambda: test_cotizacion_sin_respuesta_del_mercado_da_404(client, ha)),
            (test_posicion_de_otro_usuario_no_se_edita_ni_borra, lambda: test_posicion_de_otro_usuario_no_se_edita_ni_borra(client, ha, hb)),
            (test_health_responde_503_si_la_base_maestra_cae, lambda: test_health_responde_503_si_la_base_maestra_cae(client)),
            (test_admin_crea_usuario_con_contrasena_valida_y_sin_duplicar, lambda: test_admin_crea_usuario_con_contrasena_valida_y_sin_duplicar(client, hadmin)),
            (test_lote_que_falla_a_mitad_no_deja_cambios_a_medias, lambda: test_lote_que_falla_a_mitad_no_deja_cambios_a_medias(client)),
            (test_tenant_sin_db_name_falla_cerrado, test_tenant_sin_db_name_falla_cerrado),
            (test_csp_no_permite_scripts_inline, lambda: test_csp_no_permite_scripts_inline(client)),
            (test_las_tipografias_se_sirven_desde_este_servidor_y_la_csp_no_abre_dominios_de_terceros, lambda: test_las_tipografias_se_sirven_desde_este_servidor_y_la_csp_no_abre_dominios_de_terceros(client)),
            (test_tarjetas_por_porcentaje_no_se_guardan_en_cero, lambda: test_tarjetas_por_porcentaje_no_se_guardan_en_cero(client, ha)),
            (test_pagos_del_presupuesto_por_api, lambda: test_pagos_del_presupuesto_por_api(client, ha)),
            (test_dia_de_cobro_lo_fija_el_pago_1_y_guardar_el_ingreso_no_lo_borra, lambda: test_dia_de_cobro_lo_fija_el_pago_1_y_guardar_el_ingreso_no_lo_borra(client, ha)),
            (test_msi_en_el_presupuesto_por_api, lambda: test_msi_en_el_presupuesto_por_api(client, ha)),
            (test_fijo_quincenal_editado_cae_en_dia_15_o_fin_de_mes, lambda: test_fijo_quincenal_editado_cae_en_dia_15_o_fin_de_mes(client, ha)),
            (test_cambiar_a_quincenal_sin_fecha_reancla_el_proximo_cargo, lambda: test_cambiar_a_quincenal_sin_fecha_reancla_el_proximo_cargo(client, ha)),
            (test_editar_al_fin_de_febrero_no_corre_el_mensual_del_31, lambda: test_editar_al_fin_de_febrero_no_corre_el_mensual_del_31(client, ha)),
            (test_hsts_solo_sobre_https, lambda: test_hsts_solo_sobre_https(client)),
            (test_restore_rechaza_triggers_y_textos_enormes, lambda: test_restore_rechaza_triggers_y_textos_enormes(client, hb)),
            (test_el_excel_no_trata_como_formula_un_texto_que_empieza_con_tabulador_o_retorno, lambda: test_el_excel_no_trata_como_formula_un_texto_que_empieza_con_tabulador_o_retorno(client)),
            (test_login_bloquea_tras_5_fallos, lambda: test_login_bloquea_tras_5_fallos(client)),
            (test_token_deja_de_valer_tras_cambiar_contrasena, lambda: test_token_deja_de_valer_tras_cambiar_contrasena(client, ua)),
            (test_cambiar_contrasena_exige_la_actual_y_8_caracteres, lambda: test_cambiar_contrasena_exige_la_actual_y_8_caracteres(client, hadmin)),
        ]
        pruebas = verificar_cobertura(sys.modules[__name__], registradas)
        codigo = ejecutar(pruebas, "test_api_aislamiento")
    shutil.rmtree(TMP, ignore_errors=True)
    sys.exit(codigo)
