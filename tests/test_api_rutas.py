"""tests/test_api_rutas.py - Cobertura de rutas de inversiones, presupuesto, recurrentes, admin, auth y salud.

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
from finanzas_core import ahora_local  # noqa: E402


def _hoy_de_la_app():
    """La fecha de hoy según la app (hora de México), no la del contenedor (UTC): de noche en México la del contenedor ya es mañana y «hoy» sería futuro."""
    return ahora_local().date()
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



@contextmanager
def _parchar(modulo, **reemplazos):
    originales = {nombre: getattr(modulo, nombre) for nombre in reemplazos}
    for nombre, valor in reemplazos.items():
        setattr(modulo, nombre, valor)
    try:
        yield
    finally:
        for nombre, valor in originales.items():
            setattr(modulo, nombre, valor)


def test_inversiones_crud_y_validaciones(client):
    _crear_usuario("ruta_inv")
    h = _login(client, "ruta_inv")
    r = client.post("/api/inversiones", json={"ticker": "VOO", "cantidad": 2, "precio_promedio": 100, "precio_actual": 110, "moneda": "USD"}, headers=h)
    assert r.status_code == 201, r.text
    inv = r.json()["id"]
    assert client.post("/api/inversiones", json={"ticker": "VOO", "cantidad": 1, "precio_promedio": 1, "precio_actual": 1}, headers=h).status_code == 400
    assert client.post("/api/inversiones", json={"ticker": "bad ticker!", "cantidad": 1, "precio_promedio": 1}, headers=h).status_code == 422
    assert client.put(f"/api/inversiones/{inv}", json={"cantidad": 5, "precio_actual": 120, "moneda": "EUR"}, headers=h).status_code == 200
    assert client.put("/api/inversiones/999999", json={"cantidad": 5}, headers=h).status_code == 404
    assert client.put(f"/api/inversiones/{inv}", json={"moneda": "GBP"}, headers=h).status_code == 422
    assert client.delete(f"/api/inversiones/{inv}", headers=h).status_code == 200
    assert client.delete(f"/api/inversiones/{inv}", headers=h).status_code == 404


def test_inversiones_con_mercado_simulado_sincronizar_cotizar_y_buscar(client):
    _crear_usuario("ruta_mercado")
    h = _login(client, "ruta_mercado")
    client.post("/api/inversiones", json={"ticker": "MSFT", "cantidad": 3, "precio_promedio": 300, "precio_actual": 300, "moneda": "USD"}, headers=h)
    simulado = {
        "consultar_precio_y_moneda_mercado": lambda t: (412.5, "USD"),
        "cotizar_varios": lambda ts: {t: (412.5, "USD") for t in ts},
        "buscar_tickers_mercado": lambda q: [{"symbol": "MSFT", "name": "Microsoft"}],
    }
    with _parchar(rinversiones, **simulado):
        r = client.post("/api/inversiones/sincronizar", headers=h)
        assert r.status_code == 200 and r.json()["actualizados"], r.text
        r = client.get("/api/inversiones/cotizar/msft", headers=h)
        assert r.status_code == 200 and r.json()["precio"] == 412.5, r.text
        assert client.get("/api/inversiones/buscar?q=micro", headers=h).json() == [{"symbol": "MSFT", "name": "Microsoft"}]
        assert client.get("/api/inversiones/buscar?q=", headers=h).json() == []
    with _parchar(rinversiones, MAX_POSICIONES_SYNC=0):
        assert client.post("/api/inversiones/sincronizar", headers=h).status_code == 422


def test_inversiones_en_vivo_valua_con_el_mercado_sin_guardar_nada(client):
    _crear_usuario("ruta_en_vivo")
    h = _login(client, "ruta_en_vivo")
    for t in ("MSFT", "CAIDO"):
        client.post("/api/inversiones", json={"ticker": t, "cantidad": 2, "precio_promedio": 100, "precio_actual": 100, "moneda": "USD"}, headers=h)
    mercado = {"cotizar_varios": lambda ts: {t: ((150.0, "USD") if t == "MSFT" else (None, "USD")) for t in ts}}
    with _parchar(rinversiones, **mercado):
        vivo = client.get("/api/inversiones?moneda_base=USD&en_vivo=true", headers=h).json()
    por_ticker = {p["ticker"]: p for p in vivo["posiciones"]}
    assert por_ticker["MSFT"]["valor_actual"] == 300.0 and por_ticker["MSFT"]["precio_en_vivo"] is True
    assert por_ticker["CAIDO"]["valor_actual"] == 200.0 and por_ticker["CAIDO"]["precio_en_vivo"] is False, "sin cotización conserva el precio guardado"
    guardado = client.get("/api/inversiones?moneda_base=USD", headers=h).json()
    assert {p["ticker"]: p["valor_actual"] for p in guardado["posiciones"]} == {"MSFT": 200.0, "CAIDO": 200.0}, "no persiste"
    assert vivo["sin_cotizar"] == ["CAIDO"], "el total avisa qué posición quedó con precio guardado"
    assert "sin_cotizar" not in guardado

    llamadas = []
    def mercado_contado(ts):
        llamadas.append(list(ts))
        return {t: (150.0, "USD") for t in ts}
    url = "/api/inversiones?moneda_base=USD&en_vivo=true"
    rinversiones._cache_en_vivo.clear()
    try:
        with _parchar(rinversiones, cotizar_varios=mercado_contado):
            for _ in range(3):
                assert client.get(url, headers=h).status_code == 200
            assert len(llamadas) == 1, "las consultas repetidas dentro del TTL salen a la red una sola vez"

            client.post("/api/inversiones", json={"ticker": "NUEVA", "cantidad": 1, "precio_promedio": 10, "precio_actual": 10, "moneda": "USD"}, headers=h)
            r = client.get(url, headers=h).json()
            assert llamadas[-1] == ["NUEVA"] and len(llamadas) == 2, "solo se cotiza el ticker que no estaba en el caché"
            assert {p["ticker"]: p["precio_en_vivo"] for p in r["posiciones"]}["NUEVA"] is True

            _crear_usuario("ruta_en_vivo_otro")
            h2 = _login(client, "ruta_en_vivo_otro")
            client.post("/api/inversiones", json={"ticker": "MSFT", "cantidad": 1, "precio_promedio": 10, "precio_actual": 10, "moneda": "USD"}, headers=h2)
            client.get(url, headers=h2)
            assert llamadas[-1] == ["MSFT"] and len(llamadas) == 3, "el caché no se comparte entre cuentas"

        with _parchar(rinversiones, cotizar_varios=mercado_contado, TTL_EN_VIVO_SEG=0):
            antes = len(llamadas)
            client.get(url, headers=h); client.get(url, headers=h)
            assert len(llamadas) == antes + 2, "pasado el TTL vuelve a consultar el mercado"

        rinversiones._cache_en_vivo.clear()
        reintentos = []
        def mercado_intermitente(ts):
            reintentos.append(list(ts))
            return {t: ((None, "USD") if len(reintentos) == 1 else (150.0, "USD")) for t in ts}
        with _parchar(rinversiones, cotizar_varios=mercado_intermitente):
            assert client.get(url, headers=h).json()["sin_cotizar"], "primera consulta: el mercado falla"
            r = client.get(url, headers=h).json()
            assert r["sin_cotizar"] == [] and len(reintentos) == 2, "un fallo no se cachea: la siguiente consulta reintenta"

        with _parchar(rinversiones, MAX_POSICIONES_SYNC=1):
            assert client.get("/api/inversiones?en_vivo=true", headers=h).status_code == 422, "tope de posiciones"
            assert client.get("/api/inversiones", headers=h).status_code == 200, "sin en_vivo no aplica el tope"
        rinversiones._cache_en_vivo.clear()
        with _parchar(rinversiones, cotizar_varios=lambda ts: {t: (55.0, "GBP") for t in ts}):
            r = client.get(url, headers=h).json()
        assert all(p["precio_en_vivo"] is False and p["valor_actual"] in (200.0, 10.0) for p in r["posiciones"]), "moneda no soportada: se queda con lo guardado"
    finally:
        rinversiones._cache_en_vivo.clear()


def test_el_precio_de_mercado_se_guarda_en_la_moneda_de_la_posicion(client):
    """El costo promedio y el precio actual viven en la moneda de la posición: si el mercado cotiza en otra se convierte,
    en vez de cambiar la moneda y dejar el costo en la anterior (AAPL en pesos con 190 USD daba una pérdida falsa de ~95 %)."""
    import export_service
    _crear_usuario("ruta_precio_moneda")
    h = _login(client, "ruta_precio_moneda")
    tasas = {"obtener_tasas_cambio": lambda: {"MXN": 20.0, "EUR": 0.9}}
    mercado = {**tasas, "consultar_precio_y_moneda_mercado": lambda t: (190.0, "USD"), "cotizar_varios": lambda ts: {t: (200.0, "USD") for t in ts}}
    with _parchar(rinversiones, **mercado):
        r = client.post("/api/inversiones", json={"ticker": "AAPL", "cantidad": 1, "precio_promedio": 3500, "moneda": "MXN"}, headers=h)
        assert r.status_code == 201, r.text
        pos = lambda: next(p for p in client.get("/api/inversiones?moneda_base=MXN", headers=h).json()["posiciones"] if p["ticker"] == "AAPL")
        assert (pos()["moneda"], pos()["precio_actual"], pos()["precio_promedio"]) == ("MXN", 3800.0, 3500.0), pos()
        # Sincronizar: el precio llega convertido y la moneda y el costo no se tocan
        sync = client.post("/api/inversiones/sincronizar", headers=h).json()
        assert sync["actualizados"] == [{"ticker": "AAPL", "precio": 4000.0, "moneda": "MXN"}], sync
        assert (pos()["moneda"], pos()["precio_actual"], pos()["precio_promedio"]) == ("MXN", 4000.0, 3500.0)
        # En vivo: lo mismo, sin guardar
        vivo = client.get("/api/inversiones?moneda_base=MXN&en_vivo=true", headers=h).json()["posiciones"][0]
        assert (vivo["moneda"], vivo["precio_actual"], vivo["precio_en_vivo"]) == ("MXN", 4000.0, True)
        assert abs(vivo["pnl_porcentaje"] - 14.29) < 0.01, vivo   # (4000-3500)/3500, no -95 %
    # Sincronizar avisa que el mercado cotiza en otra moneda que la registrada (por si la registrada se adivinó mal)
    assert sync["moneda_distinta"] == [{"ticker": "AAPL", "moneda_posicion": "MXN", "moneda_mercado": "USD"}], sync
    # Con un tipo de cambio de respaldo no se convierte ni se graba: la cotización no se usa y se dice por qué
    with _parchar(rinversiones, **mercado, tasas_en_respaldo=lambda: True):
        rinversiones._ultima_sync.clear()
        sync_respaldo = client.post("/api/inversiones/sincronizar", headers=h).json()
        assert sync_respaldo["no_actualizados"] == ["AAPL"] and sync_respaldo["sin_tipo_de_cambio"] == ["AAPL"], sync_respaldo
        rinversiones._cache_en_vivo.clear()
        sin_tasa = client.get("/api/inversiones?moneda_base=MXN&en_vivo=true", headers=h).json()["posiciones"][0]
        assert sin_tasa["precio_en_vivo"] is False and sin_tasa["precio_actual"] == 4000.0, sin_tasa
        creada = client.post("/api/inversiones", json={"ticker": "NVDA", "cantidad": 1, "precio_promedio": 2000, "moneda": "MXN"}, headers=h)
        assert creada.status_code == 201, creada.text
        nvda = next(p for p in client.get("/api/inversiones?moneda_base=MXN", headers=h).json()["posiciones"] if p["ticker"] == "NVDA")
        assert nvda["precio_actual"] == 2000.0, "al crear con tasa de respaldo se parte del precio promedio"
    # En vivo marca la moneda del mercado cuando difiere
    rinversiones._cache_en_vivo.clear()
    with _parchar(rinversiones, **mercado):
        vivo2 = next(p for p in client.get("/api/inversiones?moneda_base=MXN&en_vivo=true", headers=h).json()["posiciones"] if p["ticker"] == "AAPL")
        assert vivo2.get("moneda_mercado") == "USD", vivo2
    # Una cotización en moneda no soportada no se usa: ni cambia la moneda ni rompe la exportación a Excel
    gbp = {**tasas, "cotizar_varios": lambda ts: {t: (55.0, "GBP") for t in ts}}
    with _parchar(rinversiones, **gbp), _parchar(export_service, **gbp):
        assert client.get("/api/exportar-excel?moneda_base=MXN", headers=h).status_code == 200
        assert pos()["moneda"] == "MXN" and pos()["precio_actual"] == 4000.0
        assert client.get("/api/inversiones?moneda_base=MXN", headers=h).status_code == 200
        assert client.get("/api/resumen?moneda_base=MXN", headers=h).status_code == 200


def test_el_tipo_de_activo_se_elige_se_cambia_se_quita_y_alimenta_la_distribucion(client):
    _crear_usuario("ruta_tipo_activo")
    h = _login(client, "ruta_tipo_activo")
    mercado = {"obtener_tasas_cambio": lambda: {"MXN": 20.0, "EUR": 0.9}, "consultar_precio_y_moneda_mercado": lambda t: (100.0, "MXN")}
    lista = lambda: client.get("/api/inversiones?moneda_base=MXN", headers=h).json()
    with _parchar(rinversiones, **mercado):
        a = client.post("/api/inversiones", json={"ticker": "AAA", "cantidad": 10, "precio_promedio": 90, "moneda": "MXN", "tipo_activo": "acciones"}, headers=h)
        b = client.post("/api/inversiones", json={"ticker": "BBB", "cantidad": 10, "precio_promedio": 90, "moneda": "MXN"}, headers=h)
        assert a.status_code == 201 and b.status_code == 201, (a.text, b.text)
        # Un tipo que no está en la lista se rechaza al crear y al editar
        assert client.post("/api/inversiones", json={"ticker": "CCC", "cantidad": 1, "precio_promedio": 1, "moneda": "MXN", "tipo_activo": "bitcoins"}, headers=h).status_code == 422
        assert client.put(f"/api/inversiones/{b.json()['id']}", json={"tipo_activo": "casas"}, headers=h).status_code == 422
        pos = {p["ticker"]: p for p in lista()["posiciones"]}
        assert pos["AAA"]["tipo_activo"] == "acciones" and pos["BBB"]["tipo_activo"] is None, pos
        asig = {f["tipo"]: f for f in lista()["asignacion"]}
        assert asig["acciones"]["peso_porcentaje"] == 50.0 and asig["sin_clasificar"]["peso_porcentaje"] == 50.0 and asig["sin_clasificar"]["tickers"] == ["BBB"], asig
        # Clasificar una posición existente; editar otra cosa sin mandar el tipo no lo borra; null explícito lo quita
        assert client.put(f"/api/inversiones/{b.json()['id']}", json={"tipo_activo": "bonos"}, headers=h).status_code == 200
        assert client.put(f"/api/inversiones/{b.json()['id']}", json={"cantidad": 10}, headers=h).status_code == 200
        assert {p["ticker"]: p["tipo_activo"] for p in lista()["posiciones"]}["BBB"] == "bonos"
        assert {f["tipo"] for f in lista()["asignacion"]} == {"acciones", "bonos"}
        assert client.put(f"/api/inversiones/{b.json()['id']}", json={"tipo_activo": None}, headers=h).status_code == 200
        assert {p["ticker"]: p["tipo_activo"] for p in lista()["posiciones"]}["BBB"] is None
        # Cada cuenta ve solo lo suyo
        _crear_usuario("ruta_tipo_activo_b")
        otro = _login(client, "ruta_tipo_activo_b")
        assert client.get("/api/inversiones?moneda_base=MXN", headers=otro).json()["asignacion"] == []


def test_la_meta_se_mantiene_igual_en_la_tarjeta_y_en_sus_fijos_y_un_gasto_pasa_a_la_meta_por_la_api(client):
    """Por HTTP real (cada llamada confirma): ligar el fijo o la tarjeta a una meta deja a los dos con la misma, y pasar un gasto a una meta lo guarda."""
    from datetime import date
    _crear_usuario("ruta_meta_sync")
    h = _login(client, "ruta_meta_sync")
    hoy = _hoy_de_la_app().isoformat()
    assert client.put("/api/presupuesto/config", json={"ingreso_base": 10000, "frecuencia": "mensual", "subdivision_tipo": "ninguna"}, headers=h).status_code == 200
    tarjeta = client.post("/api/presupuesto/tarjetas", json={"nombre": "NU", "monto": 500, "unidad_orden": 1}, headers=h)
    assert tarjeta.status_code in (200, 201), tarjeta.text
    tid = tarjeta.json().get("id") or next(x["id"] for x in client.get("/api/presupuesto", headers=h).json()["tarjetas"] if x["nombre"] == "NU")
    meta = client.post("/api/apartados", json={"nombre": "Fondo", "tipo": "meta", "meta_monto": 100000}, headers=h).json()["id"]
    assert client.post("/api/recurrentes", json={"descripcion": "Nómina", "tipo": "ingreso", "frecuencia": "mensual", "monto": 20000, "fecha_inicio": hoy}, headers=h).status_code == 201
    fijo = client.post("/api/recurrentes", json={"descripcion": "NU", "tipo": "gasto", "frecuencia": "mensual", "monto": 500, "fecha_inicio": hoy,
                                                 "presupuesto_tarjeta_id": tid}, headers=h)
    assert fijo.status_code == 201, fijo.text
    fid = fijo.json()["id"]
    metas = lambda: (next(f for f in client.get("/api/recurrentes", headers=h).json() if f["id"] == fid)["apartado_id"],
                     next(x for x in client.get("/api/presupuesto", headers=h).json()["tarjetas"] if x["id"] == tid)["apartado_id"])
    assert metas() == (None, None)
    assert client.patch(f"/api/recurrentes/{fid}", json={"apartado_id": meta}, headers=h).status_code == 200
    assert metas() == (meta, meta), "ligar el fijo liga también su tarjeta (y queda guardado)"
    assert client.patch(f"/api/presupuesto/tarjetas/{tid}", json={"apartado_id": None}, headers=h).status_code == 200
    assert metas() == (None, None), "desligar la tarjeta desliga sus fijos (y queda guardado)"
    assert client.patch(f"/api/presupuesto/tarjetas/{tid}", json={"apartado_id": meta}, headers=h).status_code == 200
    assert metas() == (meta, meta)

    # Pasar un gasto suelto a la meta: la meta sube, el movimiento queda como ahorro y volver atrás lo restituye
    cat = client.get("/api/categorias", headers=h).json()[0]["id"]
    assert client.post("/api/transacciones", json={"fecha": hoy, "monto": 30000, "tipo": "ingreso", "categoria_id": next(c["id"] for c in client.get("/api/categorias", headers=h).json() if c["tipo"] == "ingreso"), "descripcion": "Fondeo"}, headers=h).status_code in (200, 201)
    gasto = client.post("/api/transacciones", json={"fecha": hoy, "monto": 700, "tipo": "gasto", "categoria_id": next(c["id"] for c in client.get("/api/categorias", headers=h).json() if c["tipo"] == "gasto"), "descripcion": "Cargo olvidado"}, headers=h)
    assert gasto.status_code in (200, 201), gasto.text
    gid = next(x["id"] for x in client.get("/api/transacciones", headers=h).json() if x["descripcion"] == "Cargo olvidado")
    saldo = lambda: next(a for a in client.get("/api/apartados", headers=h).json() if a["id"] == meta)["monto_actual"]
    antes = saldo()
    r = client.post(f"/api/transacciones/{gid}/pasar-a-meta", json={"apartado_id": meta}, headers=h)
    assert r.status_code == 200 and r.json()["nuevo_saldo"] == antes + 700, r.text
    assert saldo() == antes + 700 and next(x for x in client.get("/api/transacciones", headers=h).json() if x["id"] == gid)["apartado_id"] == meta
    assert client.post(f"/api/transacciones/{gid}/pasar-a-meta", json={"apartado_id": meta}, headers=h).status_code == 400
    assert client.post(f"/api/transacciones/{gid}/sacar-de-meta", json={}, headers=h).status_code == 200 and saldo() == antes
    assert next(x for x in client.get("/api/transacciones", headers=h).json() if x["id"] == gid)["apartado_id"] is None
    # Cada cuenta ve solo lo suyo
    _crear_usuario("ruta_meta_sync_b")
    otro = _login(client, "ruta_meta_sync_b")
    assert client.post(f"/api/transacciones/{gid}/pasar-a-meta", json={"apartado_id": meta}, headers=otro).status_code == 404


def test_peticiones_simultaneas_no_dejan_el_saldo_negativo_ni_dinero_sin_movimiento(client):
    """Doble clic o dos pestañas, contra un servidor uvicorn real (el TestClient atiende de una en una y no reproduce la carrera): ocho gastos de $600 a la
    vez sobre $1,000, con una pausa entre validar y escribir para ensanchar la ventana, y un depósito a una meta contra un gasto por el mismo dinero."""
    import socket
    import threading
    import time as _t
    from datetime import date
    import httpx
    import uvicorn
    import routers.apartados as rapart
    import routers.movimientos as rmov
    from main import app

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        puerto = s.getsockname()[1]
    servidor = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=puerto, log_level="error"))
    hilo_servidor = threading.Thread(target=servidor.run, daemon=True)
    hilo_servidor.start()
    while not servidor.started:
        _t.sleep(0.05)
    base = f"http://127.0.0.1:{puerto}"
    originales = (rmov.validar_limite_cargos_ventana, rapart.validar_deposito_no_sobregira_despues)

    def con_pausa(original):
        def lenta(*a, **k):
            resultado = original(*a, **k)
            _t.sleep(0.15)   # tras la ÚLTIMA validación y antes de escribir: ahí se colaban las otras peticiones
            return resultado
        return lenta

    def rafaga(hacer, n):
        resultados, barrera = [], threading.Barrier(n)
        def trabajo(i):
            barrera.wait()
            resultados.append(hacer(i))
        hilos = [threading.Thread(target=trabajo, args=(i,)) for i in range(n)]
        [x.start() for x in hilos]
        [x.join() for x in hilos]
        return resultados

    try:
        hoy = _hoy_de_la_app().isoformat()
        _crear_usuario("ruta_simultaneo")
        h = _login(client, "ruta_simultaneo")
        cat_in = next(c["id"] for c in client.get("/api/categorias", headers=h).json() if c["tipo"] == "ingreso")
        cat_ga = next(c["id"] for c in client.get("/api/categorias", headers=h).json() if c["tipo"] == "gasto")
        assert client.post("/api/transacciones", json={"fecha": hoy, "monto": 1000, "tipo": "ingreso", "categoria_id": cat_in, "descripcion": "Fondeo"}, headers=h).status_code in (200, 201)
        rmov.validar_limite_cargos_ventana = con_pausa(originales[0])
        rapart.validar_deposito_no_sobregira_despues = con_pausa(originales[1])
        codigos = rafaga(lambda i: httpx.post(base + "/api/transacciones", json={"fecha": hoy, "monto": 600, "tipo": "gasto", "categoria_id": cat_ga, "descripcion": f"g{i}"}, headers=h, timeout=60).status_code, 8)
        gastado = sum(x["monto"] for x in client.get("/api/transacciones", headers=h).json() if x["tipo"] == "gasto")
        assert gastado <= 1000 and sorted(codigos).count(200) == 1, f"se gastó {gastado} con 1000: {sorted(codigos)}"

        _crear_usuario("ruta_simultaneo_b")
        hb = _login(client, "ruta_simultaneo_b")
        assert client.post("/api/transacciones", json={"fecha": hoy, "monto": 1000, "tipo": "ingreso", "categoria_id": cat_in, "descripcion": "Fondeo"}, headers=hb).status_code in (200, 201)
        meta = client.post("/api/apartados", json={"nombre": "m", "tipo": "libre"}, headers=hb).json()["id"]
        pares = rafaga(lambda i: (httpx.post(base + f"/api/apartados/{meta}/movimiento", json={"monto": 700, "accion": "depositar"}, headers=hb, timeout=60).status_code if i == 0 else
                                 httpx.post(base + "/api/transacciones", json={"fecha": hoy, "monto": 700, "tipo": "gasto", "categoria_id": cat_ga, "descripcion": "g"}, headers=hb, timeout=60).status_code), 2)
        movs = client.get("/api/transacciones", headers=hb).json()
        assert sum(x["monto"] for x in movs if x["tipo"] == "gasto") <= sum(x["monto"] for x in movs if x["tipo"] == "ingreso"), pares
        saldo_meta = next(a for a in client.get("/api/apartados", headers=hb).json() if a["id"] == meta)["monto_actual"]
        assert saldo_meta == sum(x["monto"] for x in movs if x["apartado_id"] == meta and x["tipo"] == "gasto"), "la meta guarda lo que sus movimientos respaldan"
    finally:
        rmov.validar_limite_cargos_ventana, rapart.validar_deposito_no_sobregira_despues = originales
        servidor.should_exit = True
        hilo_servidor.join(timeout=10)


def test_cotizar_y_buscar_validan_el_ticker_usan_cache_y_tienen_tope_por_cuenta(client):
    """El ticker se valida antes de salir al mercado, repetir la misma cotización no vuelve a salir, y una cuenta no puede agotar la cuota de todas."""
    _crear_usuario("ruta_cotiza_tope")
    _crear_usuario("ruta_cotiza_otra")
    h, otra = _login(client, "ruta_cotiza_tope"), _login(client, "ruta_cotiza_otra")
    salidas = []

    def mercado(t):
        salidas.append(t)
        return (100.0, "USD")
    rinversiones._cache_en_vivo.clear()
    rinversiones._consultas_de_mercado.clear()
    original_tope = rinversiones.MAX_CONSULTAS_MERCADO_POR_MINUTO
    rinversiones.MAX_CONSULTAS_MERCADO_POR_MINUTO = 3
    try:
        with _parchar(rinversiones, consultar_precio_y_moneda_mercado=mercado, buscar_tickers_mercado=lambda q: [{"symbol": "X"}]):
            # Un ticker enorme o con caracteres raros se rechaza sin tocar el mercado
            for malo in ("A" * 5000, "AB CD", "VOO;DROP", "A" * 16):
                assert client.get(f"/api/inversiones/cotizar/{malo}", headers=h).status_code in (404, 422), malo
            assert salidas == [], "un ticker inválido no llega al mercado"
            assert client.get("/api/inversiones/buscar?q=" + "x" * 41, headers=h).status_code == 422
            # Repetir el mismo ticker usa el caché y no gasta el tope
            for _ in range(5):
                assert client.get("/api/inversiones/cotizar/VOO", headers=h).json()["precio"] == 100.0
            assert salidas == ["VOO"]
            # Tres salidas por minuto: la cotización distinta y la búsqueda cuentan; la siguiente se rechaza con 429
            assert client.get("/api/inversiones/cotizar/QQQ", headers=h).status_code == 200
            assert client.get("/api/inversiones/buscar?q=micro", headers=h).status_code == 200
            r = client.get("/api/inversiones/cotizar/AAPL", headers=h)
            assert r.status_code == 429 and "Demasiadas consultas" in r.json()["detail"], r.text
            assert client.get("/api/inversiones/buscar?q=otra", headers=h).status_code == 429
            assert client.get("/api/inversiones/cotizar/VOO", headers=h).status_code == 200, "lo que ya está en caché sigue respondiendo"
            # Otra cuenta no se ve afectada
            assert client.get("/api/inversiones/cotizar/AAPL", headers=otra).status_code == 200
    finally:
        rinversiones.MAX_CONSULTAS_MERCADO_POR_MINUTO = original_tope
        rinversiones._cache_en_vivo.clear()
        rinversiones._consultas_de_mercado.clear()


def test_el_tipo_de_cambio_dice_cuando_se_obtuvo_de_verdad(client):
    import mercado
    _crear_usuario("ruta_hora_tasas")
    h = _login(client, "ruta_hora_tasas")
    previo = mercado._CACHE_TASAS["obtenida_en"]
    try:
        mercado._CACHE_TASAS["obtenida_en"] = None
        assert client.get("/api/tipo-cambio", headers=h).json()["actualizado_en"] is None, "solo respaldo: sin hora inventada"
        mercado._CACHE_TASAS["obtenida_en"] = 1798761599.0   # 2026-12-31 23:59:59 UTC
        r = client.get("/api/tipo-cambio", headers=h).json()
        assert r["actualizado_en"] == "2026-12-31 17:59:59", r["actualizado_en"]   # hora de México
        assert client.get("/api/public/tipo-cambio").json()["actualizado_en"] == "2026-12-31 17:59:59"
    finally:
        mercado._CACHE_TASAS["obtenida_en"] = previo


def test_inversion_sin_moneda_toma_la_que_cotiza_el_mercado(client):
    _crear_usuario("ruta_moneda_def")
    h = _login(client, "ruta_moneda_def")
    en_pesos = {"consultar_precio_y_moneda_mercado": lambda t: (65.0, "MXN")}
    with _parchar(rinversiones, **en_pesos):
        assert client.post("/api/inversiones", json={"ticker": "WALMEX.MX", "cantidad": 10, "precio_promedio": 60}, headers=h).status_code == 201
        # Con moneda explícita manda la persona, no el mercado
        assert client.post("/api/inversiones", json={"ticker": "AAA", "cantidad": 1, "precio_promedio": 5, "moneda": "USD"}, headers=h).status_code == 201
    sin_cotizacion = {"consultar_precio_y_moneda_mercado": lambda t: (None, None)}
    with _parchar(rinversiones, **sin_cotizacion):
        for ticker in ("FEMSAUBD.MX", "VOO"):
            assert client.post("/api/inversiones", json={"ticker": ticker, "cantidad": 1, "precio_promedio": 5}, headers=h).status_code == 201
        # Con precio propio y sin moneda tampoco se consulta el mercado
        assert client.post("/api/inversiones", json={"ticker": "GAP.MX", "cantidad": 1, "precio_promedio": 5, "precio_actual": 6}, headers=h).status_code == 201
    monedas = {p["ticker"]: p["moneda"] for p in client.get("/api/inversiones", headers=h).json()["posiciones"]}
    assert monedas == {"WALMEX.MX": "MXN", "AAA": "USD", "FEMSAUBD.MX": "MXN", "VOO": "USD", "GAP.MX": "MXN"}, monedas


def test_monedas_no_soportadas_del_mercado_se_rechazan(client):
    _crear_usuario("ruta_gbp")
    h = _login(client, "ruta_gbp")
    client.post("/api/inversiones", json={"ticker": "MSFT", "cantidad": 3, "precio_promedio": 300, "precio_actual": 300, "moneda": "USD"}, headers=h)
    en_libras = {
        "consultar_precio_y_moneda_mercado": lambda t: (55.0, "GBP"),
        "cotizar_varios": lambda ts: {t: (55.0, "GBP") for t in ts},
    }
    with _parchar(rinversiones, **en_libras):
        # Registrar sin precio propio, o con moneda explícita pero cotización en libras, se rechaza
        r = client.post("/api/inversiones", json={"ticker": "SHEL.L", "cantidad": 1, "precio_promedio": 50}, headers=h)
        assert r.status_code == 422 and "GBP" in r.json()["detail"], r.text
        r = client.post("/api/inversiones", json={"ticker": "SHEL.L", "cantidad": 1, "precio_promedio": 50, "moneda": "USD"}, headers=h)
        assert r.status_code == 422, r.text
        assert client.get("/api/inversiones/cotizar/shel.l", headers=h).status_code == 422
        # La sincronización no pisa la posición con una cotización en otra moneda
        r = client.post("/api/inversiones/sincronizar", headers=h)
        assert r.json()["actualizados"] == [] and r.json()["no_actualizados"] == ["MSFT"], r.text
    posiciones = client.get("/api/inversiones", headers=h).json()["posiciones"]
    assert [(p["ticker"], p["moneda"], p["precio_actual"]) for p in posiciones] == [("MSFT", "USD", 300.0)]


def test_tipo_de_cambio_privado_y_publico(client):
    _crear_usuario("ruta_fx")
    h = _login(client, "ruta_fx")
    tasas = {"MXN": 19.5, "EUR": 0.92}
    with _parchar(rinversiones, obtener_tasas_cambio=lambda: tasas):
        r = client.get("/api/tipo-cambio", headers=h)
        assert r.status_code == 200, r.text
        # Un peso en cada moneda, calculado en el servidor: 19.5 MXN y 0.92 EUR por USD
        f = r.json()["factores_desde_mxn"]
        assert f["MXN"] == 1.0 and abs(f["USD"] - 1 / 19.5) < 1e-9 and abs(f["EUR"] - 0.92 / 19.5) < 1e-9, f
        assert isinstance(r.json()["en_respaldo"], list), r.json()   # qué tasas son de respaldo y no cotizadas
        r = client.get("/api/public/tipo-cambio")
        assert r.status_code == 200, r.text


def test_rendimiento_ciclo_completo(client):
    _crear_usuario("ruta_rend")
    h = _login(client, "ruta_rend")
    tasas = {"MXN": 20.0, "EUR": 0.5}
    with _parchar(rinversiones, obtener_tasas_cambio=lambda: tasas):
        r = client.post("/api/rendimiento", json={"nombre": "CETES", "capital": 1000, "tasa_anual": 10, "fecha_inicio": "2026-01-01"}, headers=h)
        assert r.status_code == 201, r.text
        cuenta = r.json()["id"]
        for base in ("MXN", "USD", "EUR"):
            r = client.get(f"/api/rendimiento?moneda_base={base}", headers=h)
            assert r.status_code == 200, r.text
        assert client.post(f"/api/rendimiento/{cuenta}/movimiento", json={"monto": 500, "accion": "aportar"}, headers=h).status_code == 200
        assert client.post(f"/api/rendimiento/{cuenta}/movimiento", json={"monto": 200, "accion": "retirar"}, headers=h).status_code == 200
        assert client.post(f"/api/rendimiento/{cuenta}/movimiento", json={"monto": 1e11, "accion": "retirar"}, headers=h).status_code in (400, 422)
        assert client.post("/api/rendimiento/999999/movimiento", json={"monto": 1, "accion": "aportar"}, headers=h).status_code == 404
        assert client.put(f"/api/rendimiento/{cuenta}", json={"nombre": "CETES 28", "tasa_anual": 9.5}, headers=h).status_code == 200
        assert client.put("/api/rendimiento/999999", json={"nombre": "X"}, headers=h).status_code == 404
        assert client.delete(f"/api/rendimiento/{cuenta}", headers=h).status_code == 200
        assert client.delete(f"/api/rendimiento/{cuenta}", headers=h).status_code == 404


def test_presupuesto_config_unidades_y_tarjetas(client):
    _crear_usuario("ruta_pres")
    h = _login(client, "ruta_pres")
    assert client.get("/api/presupuesto", headers=h).status_code == 200
    cfg = {"ingreso_base": 20000, "frecuencia": "quincenal", "dia_pago": 15, "subdivision_tipo": "ninguna"}
    assert client.put("/api/presupuesto/config", json=cfg, headers=h).status_code == 200
    assert client.put("/api/presupuesto/config", json={"ingreso_base": 1, "frecuencia": "anual"}, headers=h).status_code == 422
    assert client.put("/api/presupuesto/unidades/1", json={"dia_pago": 10}, headers=h).status_code == 200
    assert client.put("/api/presupuesto/unidades/1", json={"dia_pago": 40}, headers=h).status_code == 422

    r = client.post("/api/presupuesto/tarjetas", json={"nombre": "Comida", "porcentaje": 30, "notas": "super", "unidad_orden": 1}, headers=h)
    assert r.status_code in (200, 201), r.text
    tarjeta = r.json()["id"]
    assert client.post("/api/presupuesto/tarjetas", json={"nombre": "Mal", "porcentaje": 150}, headers=h).status_code == 422
    assert client.patch(f"/api/presupuesto/tarjetas/{tarjeta}", json={"nombre": "Super", "porcentaje": 25}, headers=h).status_code == 200
    assert client.patch("/api/presupuesto/tarjetas/999999", json={"nombre": "X"}, headers=h).status_code == 404
    assert client.delete(f"/api/presupuesto/tarjetas/{tarjeta}", headers=h).status_code == 200
    assert client.delete(f"/api/presupuesto/tarjetas/{tarjeta}", headers=h).status_code == 404


def test_presupuesto_exporta_fijos(client):
    _crear_usuario("ruta_pres_fijos")
    h = _login(client, "ruta_pres_fijos")
    assert client.put("/api/presupuesto/config", json={"ingreso_base": 20000, "frecuencia": "quincenal", "dia_pago": 15, "subdivision_tipo": "ninguna"}, headers=h).status_code == 200
    r = client.post("/api/presupuesto/tarjetas", json={"nombre": "Hogar", "porcentaje": 30, "notas": "", "unidad_orden": 2}, headers=h)
    assert r.status_code in (200, 201), r.text
    tarjeta = r.json()["id"]
    for orden in (2,):
        assert client.put(f"/api/presupuesto/unidades/{orden}", json={"dia_pago": 10}, headers=h).status_code == 200
    r = client.post("/api/presupuesto/exportar-a-fijos", json={"tarjetas_ids": [tarjeta]}, headers=h)
    assert r.status_code == 200, r.text


def test_vista_previa_de_la_exportacion_no_cambia_nada_y_coincide_con_la_real(client):
    _crear_usuario("ruta_vista_previa")
    h = _login(client, "ruta_vista_previa")
    assert client.put("/api/presupuesto/config", json={"ingreso_base": 20000, "frecuencia": "mensual", "dia_pago": 5, "subdivision_tipo": "ninguna"}, headers=h).status_code == 200
    r = client.post("/api/presupuesto/tarjetas", json={"nombre": "Hogar", "porcentaje": 30, "notas": "", "unidad_orden": 1}, headers=h)
    assert r.status_code in (200, 201), r.text
    assert client.put("/api/presupuesto/unidades/1", json={"dia_pago": 5}, headers=h).status_code == 200
    # Fijos que el reemplazo borraría: un sueldo y un gasto a mano, una compra a meses y un aporte a una meta
    sueldo = dict(descripcion="Sueldo", tipo="ingreso", frecuencia="mensual", monto=20000, fecha_inicio="2026-12-01", categoria_id=12)
    assert client.post("/api/recurrentes", json=sueldo, headers=h).status_code == 201
    client.post("/api/apartados", json={"nombre": "Viaje", "tipo": "meta", "meta_monto": 9000}, headers=h)
    meta = next(a["id"] for a in client.get("/api/apartados", headers=h).json() if a["nombre"] == "Viaje")
    manual = dict(descripcion="Gimnasio", tipo="gasto", frecuencia="mensual", monto=500, fecha_inicio="2026-12-01", categoria_id=7)
    meses = dict(descripcion="Tablet", tipo="gasto", frecuencia="mensual", monto_total=1200, meses=12, fecha_inicio="2026-12-01")
    aporte = dict(descripcion="Ahorro viaje", tipo="gasto", frecuencia="mensual", monto=300, fecha_inicio="2026-12-01", apartado_id=meta)
    for cuerpo in (manual, meses, aporte):
        r = client.post("/api/recurrentes", json=cuerpo, headers=h)
        assert r.status_code == 201, (cuerpo["descripcion"], r.text)

    antes = client.get("/api/recurrentes", headers=h).json()
    vista = client.post("/api/presupuesto/exportar-a-fijos/vista-previa", json={}, headers=h)
    assert vista.status_code == 200, vista.text
    previa = vista.json()
    origen = {d["descripcion"]: d["origen"] for d in previa["detalles"] if d["accion"] == "eliminado"}
    assert origen == {"Sueldo": "manual", "Gimnasio": "manual", "Tablet": "msi", "Ahorro viaje": "meta"}, previa["detalles"]
    assert next(d for d in previa["detalles"] if d["descripcion"] == "Tablet")["nota"], previa["detalles"]
    assert previa["vista_previa"] is True and previa["eliminados"] == 4 and previa["creados"] >= 1
    # Verla no toca nada: ni los fijos ni lo que genera la exportación
    assert client.get("/api/recurrentes", headers=h).json() == antes

    real = client.post("/api/presupuesto/exportar-a-fijos", json={}, headers=h)
    assert real.status_code == 200, real.text
    assert [(d["descripcion"], d["accion"]) for d in real.json()["detalles"]] == [(d["descripcion"], d["accion"]) for d in previa["detalles"]]


def test_tarjeta_del_presupuesto_se_vincula_a_su_meta_por_id(client):
    _crear_usuario("ruta_tarjeta_meta")
    h = _login(client, "ruta_tarjeta_meta")
    assert client.put("/api/presupuesto/config", json={"ingreso_base": 20000, "frecuencia": "mensual", "dia_pago": 5, "subdivision_tipo": "ninguna"}, headers=h).status_code == 200
    assert client.put("/api/presupuesto/unidades/1", json={"dia_pago": 5}, headers=h).status_code == 200
    client.post("/api/apartados", json={"nombre": "Viaje", "tipo": "meta", "meta_monto": 9000}, headers=h)
    meta = next(a["id"] for a in client.get("/api/apartados", headers=h).json() if a["nombre"] == "Viaje")
    # Una meta que no existe se rechaza
    r = client.post("/api/presupuesto/tarjetas", json={"nombre": "Ahorro", "monto": 1000, "unidad_orden": 1, "apartado_id": 999999}, headers=h)
    assert r.status_code == 422, r.text
    # El nombre ya no decide: «Viaje» sin vínculo es un gasto, «Ahorro» vinculada abona a la meta
    assert client.post("/api/presupuesto/tarjetas", json={"nombre": "Viaje", "monto": 500, "unidad_orden": 1}, headers=h).status_code == 201
    r = client.post("/api/presupuesto/tarjetas", json={"nombre": "Ahorro", "monto": 1000, "unidad_orden": 1, "apartado_id": meta}, headers=h)
    assert r.status_code == 201 and r.json()["apartado_id"] == meta, r.text
    ahorro = r.json()["id"]
    assert client.post("/api/presupuesto/exportar-a-fijos", json={}, headers=h).status_code == 200
    destino = {f["descripcion"]: f["apartado_id"] for f in client.get("/api/recurrentes", headers=h).json()}
    assert destino["Viaje"] is None and destino["Ahorro"] == meta, destino
    # Desvincularla (null explícito) y volver a exportar
    r = client.patch(f"/api/presupuesto/tarjetas/{ahorro}", json={"apartado_id": None}, headers=h)
    assert r.status_code == 200 and r.json()["apartado_id"] is None, r.text
    assert client.post("/api/presupuesto/exportar-a-fijos", json={}, headers=h).status_code == 200
    assert {f["descripcion"]: f["apartado_id"] for f in client.get("/api/recurrentes", headers=h).json()}["Ahorro"] is None
    # Editar otra cosa no toca el vínculo
    client.patch(f"/api/presupuesto/tarjetas/{ahorro}", json={"apartado_id": meta}, headers=h)
    r = client.patch(f"/api/presupuesto/tarjetas/{ahorro}", json={"notas": "mensual"}, headers=h)
    assert r.json()["apartado_id"] == meta, r.text


def test_recurrentes_listar_editar_saltar_y_borrar(client):
    from datetime import date
    hoy = _hoy_de_la_app().isoformat()   # relativo a hoy: una compra a 3 meses fechada en el pasado ya habría terminado
    _crear_usuario("ruta_rec")
    h = _login(client, "ruta_rec")
    ingreso = client.post("/api/recurrentes", json={"descripcion": "Sueldo", "tipo": "ingreso", "monto": 10000, "frecuencia": "quincenal", "fecha_inicio": hoy, "categoria_id": 12}, headers=h).json()["id"]
    gasto = client.post("/api/recurrentes", json={"descripcion": "Gym", "tipo": "gasto", "monto": 500, "frecuencia": "mensual", "fecha_inicio": hoy, "categoria_id": 7}, headers=h).json()["id"]
    msi = client.post("/api/recurrentes", json={"descripcion": "Tele", "tipo": "gasto", "monto_total": 1200, "meses": 3, "frecuencia": "mensual", "fecha_inicio": hoy}, headers=h)
    assert msi.status_code in (200, 201), msi.text
    msi = msi.json()["id"]
    assert client.get("/api/recurrentes", headers=h).status_code == 200
    assert client.get("/api/recurrentes/periodos", headers=h).status_code == 200
    assert client.patch(f"/api/recurrentes/{gasto}", json={"descripcion": "Gimnasio", "monto": 550}, headers=h).status_code == 200
    assert client.patch("/api/recurrentes/999999", json={"monto": 1}, headers=h).status_code == 404
    assert client.post(f"/api/recurrentes/{gasto}/saltar", json={"contabilizar_cuota": False}, headers=h).status_code == 200
    assert client.post(f"/api/recurrentes/{msi}/saltar", json={"contabilizar_cuota": True}, headers=h).status_code == 200
    assert client.post("/api/recurrentes/999999/saltar", json={}, headers=h).status_code == 404
    assert client.delete(f"/api/recurrentes/{msi}", headers=h).status_code == 200
    assert client.delete(f"/api/recurrentes/{msi}", headers=h).status_code == 404
    assert client.delete(f"/api/recurrentes/{gasto}", headers=h).status_code == 200
    assert client.delete(f"/api/recurrentes/{ingreso}", headers=h).status_code == 200


def test_admin_lista_edita_suspende_y_elimina(client, hadmin):
    assert client.get("/admin/stats", headers=hadmin).status_code == 200
    assert client.get("/admin/users", headers=hadmin).status_code == 200
    r = client.post("/admin/users", json={"username": "ruta_adm", "password": PASS, "role": "user"}, headers=hadmin)
    assert r.status_code == 201, r.text
    uid = r.json()["user"]["id"]
    assert client.patch(f"/admin/users/{uid}/status", json={"is_active": False}, headers=hadmin).status_code == 200
    assert client.post("/auth/login", json={"username": "ruta_adm", "password": PASS}).status_code in (401, 403)
    assert client.patch(f"/admin/users/{uid}/status", json={"is_active": True}, headers=hadmin).status_code == 200
    clave_admin = {"current_password": os.environ["DEFAULT_ADMIN_PASSWORD"]}
    # Cambiar el rol pide la contraseña del administrador; el correo solo, no
    assert client.patch(f"/admin/users/{uid}", json={"email": "adm@test.local", "role": "admin"}, headers=hadmin).status_code == 400
    # El correo de otra cuenta tampoco se cambia sin la contraseña: con él se recuperaría la cuenta
    assert client.patch(f"/admin/users/{uid}", json={"email": "adm@test.local"}, headers=hadmin).status_code == 400
    assert client.patch(f"/admin/users/{uid}", json={"username": "ruta_adm_otro"}, headers=hadmin).status_code == 400
    assert client.patch(f"/admin/users/{uid}", json={"email": "adm@test.local", **clave_admin}, headers=hadmin).status_code == 200
    # El nombre «admin» es solo de la cuenta principal
    assert client.patch(f"/admin/users/{uid}", json={"username": "Admin", **clave_admin}, headers=hadmin).status_code == 400
    assert client.post("/admin/users", json={"username": "ADMIN", "password": PASS, "role": "user"}, headers=hadmin).status_code == 400
    assert client.patch(f"/admin/users/{uid}", json={"role": "admin", **clave_admin}, headers=hadmin).status_code == 200
    # Un administrador no se suspende ni se elimina: primero se le quita el rol
    assert client.patch(f"/admin/users/{uid}/status", json={"is_active": False}, headers=hadmin).status_code == 400
    assert client.request("DELETE", f"/admin/users/{uid}", json=clave_admin, headers=hadmin).status_code == 400
    assert client.patch(f"/admin/users/{uid}", json={"role": "user", **clave_admin}, headers=hadmin).status_code == 200
    assert client.patch(f"/admin/users/{uid}", json={"password": "corta"}, headers=hadmin).status_code == 422
    assert client.patch("/admin/users/999999", json={"email": "x@test.local"}, headers=hadmin).status_code == 404
    assert client.patch("/admin/users/999999/status", json={"is_active": False}, headers=hadmin).status_code == 404
    borrar = lambda cuerpo: client.request("DELETE", f"/admin/users/{uid}", json=cuerpo, headers=hadmin)
    # Un token de administrador no basta: sin contraseña o con una incorrecta no se borra nada
    assert client.delete(f"/admin/users/{uid}", headers=hadmin).status_code == 400
    assert borrar({"current_password": ""}).status_code == 400
    assert borrar({"current_password": "Otra#clave99"}).status_code == 400
    assert client.post("/auth/login", json={"username": "ruta_adm", "password": PASS}).status_code == 200
    assert borrar({"current_password": os.environ["DEFAULT_ADMIN_PASSWORD"]}).status_code == 200
    assert borrar({"current_password": os.environ["DEFAULT_ADMIN_PASSWORD"]}).status_code == 404


def test_credenciales_de_otros_y_nuevos_administradores_piden_la_contrasena_del_admin(client, hadmin):
    """Con un token de administrador robado no se cambia la contraseña de nadie ni se fabrica otro administrador."""
    clave_admin = {"current_password": os.environ["DEFAULT_ADMIN_PASSWORD"]}
    mala = {"current_password": "Otra#clave99"}
    # Crear un administrador: sin contraseña o con una incorrecta, 400 y no se crea; con la correcta, sí
    cuerpo = {"username": "ruta_adm2", "password": PASS, "role": "admin"}
    assert client.post("/admin/users", json=cuerpo, headers=hadmin).status_code == 400
    assert client.post("/admin/users", json={**cuerpo, **mala}, headers=hadmin).status_code == 400
    assert client.post("/auth/login", json={"username": "ruta_adm2", "password": PASS}).status_code == 401
    assert client.post("/admin/users", json={**cuerpo, **clave_admin}, headers=hadmin).status_code == 201
    # Cambiar la contraseña de otra persona
    r = client.post("/admin/users", json={"username": "ruta_otra", "password": PASS, "role": "user"}, headers=hadmin)
    assert r.status_code == 201, r.text
    otra = r.json()["user"]["id"]
    assert client.patch(f"/admin/users/{otra}", json={"password": "Nueva#Clave2026"}, headers=hadmin).status_code == 400
    assert client.patch(f"/admin/users/{otra}", json={"password": "Nueva#Clave2026", **mala}, headers=hadmin).status_code == 400
    assert client.post("/auth/login", json={"username": "ruta_otra", "password": PASS}).status_code == 200
    assert client.patch(f"/admin/users/{otra}", json={"password": "Nueva#Clave2026", **clave_admin}, headers=hadmin).status_code == 200
    assert client.post("/auth/login", json={"username": "ruta_otra", "password": "Nueva#Clave2026"}).status_code == 200
    # El segundo administrador no edita la cuenta principal (ni su contraseña ni su correo)
    h2 = _login(client, "ruta_adm2")
    assert client.patch("/admin/users/1", json={"email": "x@test.local"}, headers=h2).status_code == 400
    assert client.patch("/admin/users/1", json={"password": "Robada#2026", "current_password": PASS}, headers=h2).status_code == 400
    assert client.post("/auth/login", json={"username": "admin", "password": os.environ["DEFAULT_ADMIN_PASSWORD"]}).status_code == 200
    # Ni la suspende ni la elimina, y tampoco al otro administrador
    assert client.patch("/admin/users/1/status", json={"is_active": False}, headers=h2).status_code == 400
    id_adm2 = next(u["id"] for u in client.get("/admin/users", headers=hadmin).json() if u["username"] == "ruta_adm2")
    assert client.request("DELETE", f"/admin/users/{id_adm2}", json=clave_admin, headers=hadmin).status_code == 400


def test_correo_sin_forma_de_correo_se_rechaza_y_la_recuperacion_busca_primero_el_nombre(client, hadmin):
    """Si B pudiera tener como correo el nombre de A, «olvidé mi contraseña» con ese nombre encontraría a B."""
    # El que se crea primero (id menor) es B, con un correo igual al nombre de A: sin preferencia, SQLite lo devolvería
    master_db.create_user_entry("ruta_b_correo", security.hash_password(PASS), email="ruta_a_nombre")
    master_db.create_user_entry("ruta_a_nombre", security.hash_password(PASS), email="a@test.local")
    assert master_db.get_user_by_identifier("ruta_a_nombre")["username"] == "ruta_a_nombre"
    assert master_db.get_user_by_identifier("RUTA_A_NOMBRE")["username"] == "ruta_a_nombre"
    # Por la API ya no se puede guardar un correo sin forma de correo; vacío sí, para quitarlo
    clave_admin = {"current_password": os.environ["DEFAULT_ADMIN_PASSWORD"]}
    assert client.post("/admin/users", json={"username": "ruta_c_correo", "password": PASS, "email": "otro_nombre"}, headers=hadmin).status_code == 422
    h = _login(client, "ruta_a_nombre")
    assert client.patch("/auth/profile", json={"email": "admin", "current_password": PASS}, headers=h).status_code == 422
    assert client.patch("/auth/profile", json={"email": "", "current_password": PASS}, headers=h).status_code == 200
    assert client.patch("/auth/profile", json={"email": "nuevo@test.local", "current_password": PASS}, headers=h).status_code == 200


def test_perfil_propio_se_lee_y_se_edita(client):
    _crear_usuario("ruta_perfil")
    h = _login(client, "ruta_perfil")
    r = client.get("/auth/me", headers=h)
    assert r.status_code == 200 and r.json()["user"]["username"] == "ruta_perfil", r.text
    assert client.patch("/auth/profile", json={"email": "perfil@test.local"}, headers=h).status_code == 400
    assert client.patch("/auth/profile", json={"email": "perfil@test.local", "current_password": PASS}, headers=h).status_code == 200
    # Mandar el mismo nombre y correo que ya tiene (como hace la pantalla) no pide contraseña
    assert client.patch("/auth/profile", json={"username": "ruta_perfil", "email": "PERFIL@test.local"}, headers=h).status_code == 200
    assert client.patch("/auth/profile", json={"username": "usuario_a", "current_password": PASS}, headers=h).status_code == 400
    assert client.patch("/auth/profile", json={"username": "ADMIN", "current_password": PASS}, headers=h).status_code == 400
    assert client.patch("/auth/profile", json={"username": "no válido!"}, headers=h).status_code == 422


def test_recuperacion_no_revela_cuentas_y_valida_el_codigo(client):
    _crear_usuario("ruta_olvido")
    # Sin correo configurado la respuesta no depende de que la cuenta exista (no se revelan usuarios).
    existente = client.post("/auth/forgot-password", json={"identifier": "ruta_olvido"})
    inexistente = client.post("/auth/forgot-password", json={"identifier": "nadie_asi_existe"})
    assert (existente.status_code, existente.text) == (inexistente.status_code, inexistente.text), (existente.text, inexistente.text)
    assert client.post("/auth/reset-password", json={"identifier": "nadie_asi", "code": "123456", "new_password": PASS}).status_code == 400
    assert client.post("/auth/reset-password", json={"identifier": "nadie_asi", "code": "12ab", "new_password": PASS}).status_code == 422
    assert client.post("/auth/reset-password", json={"identifier": "nadie_asi", "code": "123456", "new_password": "corta"}).status_code == 422


def test_cuenta_propia_se_elimina_y_deja_de_entrar(client):
    _crear_usuario("ruta_borrar")
    h = _login(client, "ruta_borrar")
    assert client.request("DELETE", "/auth/delete-account", json={"current_password": PASS}, headers=h).status_code == 200
    assert client.post("/auth/login", json={"username": "ruta_borrar", "password": PASS}).status_code == 401


def test_eliminar_la_cuenta_exige_la_contrasena_actual(client):
    _crear_usuario("ruta_borrar_clave")
    h = _login(client, "ruta_borrar_clave")
    borrar = lambda cuerpo: client.request("DELETE", "/auth/delete-account", json=cuerpo, headers=h) if cuerpo is not None else client.delete("/auth/delete-account", headers=h)
    # Con solo el token no se borra nada: ni sin cuerpo, ni sin contraseña, ni con una incorrecta
    for cuerpo in (None, {}, {"current_password": ""}, {"current_password": "Otra#clave99"}):
        assert borrar(cuerpo).status_code == 400, cuerpo
    assert client.post("/auth/login", json={"username": "ruta_borrar_clave", "password": PASS}).status_code == 200
    assert borrar({"current_password": PASS}).status_code == 200
    assert client.post("/auth/login", json={"username": "ruta_borrar_clave", "password": PASS}).status_code == 401


def test_contrasena_con_acentos_de_mas_de_72_bytes_da_422_y_no_500(client):
    """El tope de 72 es de bcrypt y se cuenta en bytes: 40 eñes son 40 caracteres pero 80 bytes."""
    larga, cabe = "ñ" * 40, "ñ" * 30 + "Ab#1"
    ha = _login(client, "admin", os.environ["DEFAULT_ADMIN_PASSWORD"])
    assert client.post("/admin/users", json={"username": "ruta_enie", "password": larga, "role": "user"}, headers=ha).status_code == 422
    assert client.post("/admin/users", json={"username": "ruta_enie", "password": cabe, "role": "user"}, headers=ha).status_code == 201
    h = _login(client, "ruta_enie", cabe)
    assert client.patch("/auth/profile", json={"password": larga, "current_password": cabe}, headers=h).status_code == 422
    # El tope en bytes no quita los de longitud del campo opcional: corta sigue en 422, en el perfil y en admin
    assert client.patch("/auth/profile", json={"password": "Ab#1ñ56", "current_password": cabe}, headers=h).status_code == 422
    id_enie = next(u["id"] for u in client.get("/admin/users", headers=ha).json() if u["username"] == "ruta_enie")
    assert client.patch(f"/admin/users/{id_enie}", json={"password": larga}, headers=ha).status_code == 422
    assert client.patch(f"/admin/users/{id_enie}", json={"password": "Ab#1ñ56"}, headers=ha).status_code == 422
    assert client.post("/auth/reset-password", json={"identifier": "ruta_enie", "code": "123456", "new_password": larga}).status_code == 422
    assert client.post("/auth/login", json={"username": "ruta_enie", "password": cabe}).status_code == 200


def test_salud_detalle_es_solo_de_administradores(client):
    _crear_usuario("ruta_salud_usuario")
    h = _login(client, "ruta_salud_usuario")
    assert client.get("/api/salud/detalle", headers=h).status_code in (401, 403)
    admin = _login(client, "admin", os.environ["DEFAULT_ADMIN_PASSWORD"])
    r = client.get("/api/salud/detalle", headers=admin)
    assert r.status_code == 200 and r.json() == {"status": "ok", "base_maestra": "ok"}, r.text


def test_una_meta_se_borra_y_su_dinero_pasa_a_movimientos(client):
    _crear_usuario("ruta_apartado")
    h = _login(client, "ruta_apartado")
    assert client.post("/api/transacciones", json={"fecha": "2026-10-01", "monto": 1000, "tipo": "ingreso", "categoria_id": 12, "descripcion": "base"}, headers=h).status_code in (200, 201)
    assert client.post("/api/apartados", json={"nombre": "Coche", "tipo": "meta", "meta_monto": 5000}, headers=h).status_code in (200, 201)
    apartado = next(a["id"] for a in client.get("/api/apartados", headers=h).json() if a["nombre"] == "Coche")
    assert client.post(f"/api/apartados/{apartado}/movimiento", json={"monto": 300, "accion": "depositar"}, headers=h).status_code in (200, 201)
    # Con dinero: se borra y ese dinero pasa a los movimientos como un ingreso normal (vuelve a la caja)
    r = client.delete(f"/api/apartados/{apartado}", headers=h)
    assert r.status_code == 200 and r.json()["pasado_a_movimientos"] == 300, r.text
    movs = client.get("/api/transacciones", headers=h).json()
    ingreso = next(m for m in movs if "Dinero de la meta" in m["descripcion"])
    assert (ingreso["tipo"], ingreso["monto"], ingreso["apartado_id"]) == ("ingreso", 300, None), ingreso
    caja = sum(m["monto"] if m["tipo"] == "ingreso" else -m["monto"] for m in movs)
    assert caja == 1000, "el depósito (−300) y el dinero devuelto (+300) dejan la caja como estaba"
    assert client.delete(f"/api/apartados/{apartado}", headers=h).status_code == 404
    # En cero: se borra sin más, sin crear ningún movimiento
    assert client.post("/api/apartados", json={"nombre": "Vacía", "tipo": "meta", "meta_monto": 100}, headers=h).status_code in (200, 201)
    vacia = next(a["id"] for a in client.get("/api/apartados", headers=h).json() if a["nombre"] == "Vacía")
    antes = len(client.get("/api/transacciones", headers=h).json())
    r = client.delete(f"/api/apartados/{vacia}", headers=h)
    assert r.status_code == 200 and r.json()["pasado_a_movimientos"] == 0, r.text
    assert len(client.get("/api/transacciones", headers=h).json()) == antes


def test_ingreso_fijo_que_sostiene_gastos_no_se_borra(client):
    _crear_usuario("ruta_ingreso")
    h = _login(client, "ruta_ingreso")
    sueldo = client.post("/api/recurrentes", json={"descripcion": "Sueldo", "tipo": "ingreso", "monto": 10000, "frecuencia": "quincenal", "fecha_inicio": "2026-10-01", "categoria_id": 12}, headers=h).json()["id"]
    client.post("/api/recurrentes", json={"descripcion": "Renta", "tipo": "gasto", "monto": 9000, "frecuencia": "mensual", "fecha_inicio": "2026-10-01", "categoria_id": 4}, headers=h)
    assert client.delete(f"/api/recurrentes/{sueldo}", headers=h).status_code == 422
    otro = client.post("/api/recurrentes", json={"descripcion": "Extra chico", "tipo": "ingreso", "monto": 1000, "frecuencia": "mensual", "fecha_inicio": "2026-10-01", "categoria_id": 12}, headers=h).json()["id"]
    assert client.delete(f"/api/recurrentes/{sueldo}", headers=h).status_code == 422
    assert client.delete(f"/api/recurrentes/{otro}", headers=h).status_code == 200
    grande = client.post("/api/recurrentes", json={"descripcion": "Otro sueldo", "tipo": "ingreso", "monto": 20000, "frecuencia": "mensual", "fecha_inicio": "2026-10-01", "categoria_id": 12}, headers=h).json()["id"]
    assert client.delete(f"/api/recurrentes/{sueldo}", headers=h).status_code == 200
    assert client.delete(f"/api/recurrentes/{grande}", headers=h).status_code in (200, 422)



def test_compra_a_meses_no_se_liga_a_una_meta(client):
    """Una cuota de compra a meses no es ahorro: ligarla a una meta inflaba el patrimonio y podía «cumplir» la meta."""
    _crear_usuario("ruta_msi_meta")
    h = _login(client, "ruta_msi_meta")
    meta = client.post("/api/apartados", json={"nombre": "Viaje", "tipo": "meta", "meta_monto": 5000}, headers=h).json()["id"]
    client.post("/api/recurrentes", json={"descripcion": "Sueldo", "tipo": "ingreso", "monto": 30000, "frecuencia": "mensual", "fecha_inicio": "2026-10-01", "categoria_id": 12}, headers=h)
    msi = {"descripcion": "Laptop", "meses": 3, "monto_total": 3000, "fecha_inicio": "2026-10-05"}
    assert client.post("/api/recurrentes", json={**msi, "apartado_id": meta}, headers=h).status_code == 400
    sin_meta = client.post("/api/recurrentes", json=msi, headers=h)
    assert sin_meta.status_code == 201, sin_meta.text
    assert client.patch(f"/api/recurrentes/{sin_meta.json()['id']}", json={"apartado_id": meta}, headers=h).status_code == 400
    # Un gasto fijo normal sí puede aportar a la meta
    assert client.post("/api/recurrentes", json={"descripcion": "Ahorro", "tipo": "gasto", "monto": 500, "frecuencia": "mensual", "fecha_inicio": "2026-10-06", "categoria_id": 1, "apartado_id": meta}, headers=h).status_code == 201
    # Lo mismo en las tarjetas del presupuesto (con ingreso base: sin él ninguna tarjeta cabe y el rechazo sería por otra causa)
    assert client.put("/api/presupuesto/config", json={"ingreso_base": 20000, "frecuencia": "mensual", "dia_pago": 5, "subdivision_tipo": "ninguna"}, headers=h).status_code == 200
    tarjeta = {"nombre": "Teléfono", "monto": 300, "unidad_orden": 1, "tipo": "msi", "msi_cuotas": 6}
    assert client.post("/api/presupuesto/tarjetas", json={**tarjeta, "apartado_id": meta}, headers=h).status_code == 422
    creada = client.post("/api/presupuesto/tarjetas", json=tarjeta, headers=h)
    assert creada.status_code in (200, 201), creada.text
    assert client.patch(f"/api/presupuesto/tarjetas/{creada.json()['id']}", json={"apartado_id": meta}, headers=h).status_code == 422


def test_el_ingreso_del_presupuesto_no_deja_gastos_fijos_sin_sustento(client):
    """Guardar la configuración del presupuesto reescribe la nómina fija: no puede saltarse la regla de Fijos."""
    _crear_usuario("ruta_config_sustento")
    h = _login(client, "ruta_config_sustento")
    cfg = {"ingreso_base": 20000, "frecuencia": "mensual", "dia_pago": 5, "subdivision_tipo": "ninguna"}
    assert client.put("/api/presupuesto/config", json=cfg, headers=h).status_code == 200
    nomina = client.post("/api/recurrentes", json={"descripcion": "Nómina Fija (Presupuesto)", "tipo": "ingreso", "monto": 20000, "frecuencia": "mensual", "fecha_inicio": "2026-10-05", "categoria_id": 12}, headers=h)
    assert nomina.status_code == 201, nomina.text
    assert client.post("/api/recurrentes", json={"descripcion": "Renta", "tipo": "gasto", "monto": 9000, "frecuencia": "mensual", "fecha_inicio": "2026-10-06", "categoria_id": 4}, headers=h).status_code == 201
    for bajo in ({**cfg, "ingreso_base": 0}, {**cfg, "ingreso_base": 5000}, {**cfg, "frecuencia": "semanal", "ingreso_base": 1000}):
        assert client.put("/api/presupuesto/config", json=bajo, headers=h).status_code == 422, bajo
    fijo = next(r for r in client.get("/api/recurrentes", headers=h).json() if r["descripcion"] == "Nómina Fija (Presupuesto)")
    assert fijo["monto"] == 20000 and fijo["frecuencia"] == "mensual", "el rechazo no toca la nómina"
    # Guardar sin empeorar la capacidad (otro día de pago, mismo ingreso; o subirlo) nunca se bloquea
    assert client.put("/api/presupuesto/config", json={**cfg, "dia_pago": 10}, headers=h).status_code == 200
    assert client.put("/api/presupuesto/config", json={**cfg, "ingreso_base": 25000}, headers=h).status_code == 200
    assert client.put("/api/presupuesto/config", json={**cfg, "ingreso_base": 15000}, headers=h).status_code == 200


def test_editar_un_ingreso_fijo_que_sostiene_gastos_se_rechaza_si_los_deja_sin_capacidad(client):
    """Pausarlo o bajarlo con gastos fijos activos es 422; subirlo, 200. Protege la regla «gastos fijos exigen ingreso fijo»."""
    _crear_usuario("ruta_editar_ingreso")
    h = _login(client, "ruta_editar_ingreso")
    sueldo = client.post("/api/recurrentes", json={"descripcion": "Sueldo", "tipo": "ingreso", "monto": 10000, "frecuencia": "quincenal", "fecha_inicio": "2026-10-01", "categoria_id": 12}, headers=h).json()["id"]
    client.post("/api/recurrentes", json={"descripcion": "Renta", "tipo": "gasto", "monto": 9000, "frecuencia": "mensual", "fecha_inicio": "2026-10-01", "categoria_id": 4}, headers=h)
    assert client.patch(f"/api/recurrentes/{sueldo}", json={"activo": False}, headers=h).status_code == 422
    assert client.patch(f"/api/recurrentes/{sueldo}", json={"monto": 100}, headers=h).status_code == 422
    assert client.patch(f"/api/recurrentes/{sueldo}", json={"frecuencia": "mensual", "monto": 8000}, headers=h).status_code == 422
    estado = next(r for r in client.get("/api/recurrentes", headers=h).json() if r["id"] == sueldo)
    assert estado["activo"] and estado["monto"] == 10000, "los rechazos no cambian nada"
    assert client.patch(f"/api/recurrentes/{sueldo}", json={"monto": 12000}, headers=h).status_code == 200
    # Renombrarlo, sin tocar monto ni frecuencia, sigue permitido
    assert client.patch(f"/api/recurrentes/{sueldo}", json={"descripcion": "Sueldo base"}, headers=h).status_code == 200


def test_exportar_el_presupuesto_sin_ingreso_no_deja_gastos_fijos_sin_sustento(client):
    """El reemplazo total borra los ingresos fijos hechos a mano: sin ingreso en la exportación quedarían gastos fijos sin ingreso fijo."""
    _crear_usuario("ruta_exportar_sin_ingreso")
    h = _login(client, "ruta_exportar_sin_ingreso")
    cfg = {"ingreso_base": 20000, "frecuencia": "mensual", "dia_pago": 5, "subdivision_tipo": "ninguna"}
    assert client.put("/api/presupuesto/config", json=cfg, headers=h).status_code == 200
    assert client.post("/api/presupuesto/tarjetas", json={"nombre": "Renta", "monto": 5000, "unidad_orden": 1, "dia_pago": 10}, headers=h).status_code == 201
    assert client.put("/api/presupuesto/unidades/1", json={"dia_pago": 10}, headers=h).status_code == 200   # sin fecha de pago la exportación se rechaza por otra causa
    manual = client.post("/api/recurrentes", json={"descripcion": "Sueldo", "tipo": "ingreso", "monto": 10000, "frecuencia": "mensual", "fecha_inicio": "2026-10-01", "categoria_id": 12}, headers=h)
    assert manual.status_code == 201, manual.text
    r = client.post("/api/presupuesto/exportar-a-fijos", json={"incluir_ingreso": False}, headers=h)
    assert r.status_code == 422 and "sin un ingreso fijo" in r.json()["detail"], r.text
    assert client.post("/api/presupuesto/exportar-a-fijos/vista-previa", json={"incluir_ingreso": False}, headers=h).status_code == 422, "la vista previa avisa igual"
    fijos = client.get("/api/recurrentes", headers=h).json()
    assert [f["descripcion"] for f in fijos] == ["Sueldo"], "el rechazo no cambia nada"
    ok = client.post("/api/presupuesto/exportar-a-fijos", json={"incluir_ingreso": True}, headers=h)
    assert ok.status_code == 200, ok.text
    assert any(f["tipo"] == "ingreso" for f in client.get("/api/recurrentes", headers=h).json())


def test_el_saldo_de_una_meta_sigue_a_sus_movimientos_con_mas_de_dos_decimales(client):
    """El saldo de la meta (pesos en coma flotante) y el movimiento (centavos) se desfasaban con 0.015: ahora todo va en centavos."""
    _crear_usuario("ruta_meta_centavos")
    h = _login(client, "ruta_meta_centavos")
    client.post("/api/transacciones", json={"fecha": "2026-10-01", "monto": 1000, "tipo": "ingreso", "categoria_id": 12, "descripcion": "base"}, headers=h)
    meta = client.post("/api/apartados", json={"nombre": "Centavos", "tipo": "meta", "meta_monto": 500}, headers=h).json()["id"]
    for monto in (0.015, 0.005, 1.1, 0.007):
        assert client.post(f"/api/apartados/{meta}/movimiento", json={"monto": monto, "accion": "depositar"}, headers=h).status_code == 200, monto
    guardado = next(a for a in client.get("/api/apartados", headers=h).json() if a["id"] == meta)["monto_actual"]
    movs = [m for m in client.get("/api/transacciones", headers=h).json() if m["apartado_id"] == meta]
    # Cada monto se redondea una vez a centavos (0.015 -> 2, 0.005 -> 1, 0.007 -> 1) y el saldo es exactamente la suma de sus movimientos
    assert sorted(m["monto"] for m in movs) == [0.01, 0.01, 0.02, 1.1], [m["monto"] for m in movs]
    assert round(sum(m["monto"] for m in movs), 2) == guardado == 1.14, guardado
    r = client.post(f"/api/apartados/{meta}/movimiento", json={"monto": 1.14, "accion": "retirar"}, headers=h)
    assert r.status_code == 200 and r.json()["nuevo_saldo"] == 0, r.text
    assert client.post(f"/api/apartados/{meta}/movimiento", json={"monto": 0.01, "accion": "retirar"}, headers=h).status_code == 400, "no se retira de una meta en cero"


def test_un_fijo_ligado_a_una_tarjeta_inexistente_es_422_no_500(client):
    _crear_usuario("ruta_tarjeta_inexistente")
    h = _login(client, "ruta_tarjeta_inexistente")
    client.post("/api/recurrentes", json={"descripcion": "Sueldo", "tipo": "ingreso", "monto": 10000, "frecuencia": "mensual", "fecha_inicio": "2026-10-01", "categoria_id": 12}, headers=h)
    gasto = {"descripcion": "Renta", "tipo": "gasto", "monto": 3000, "frecuencia": "mensual", "fecha_inicio": "2026-10-01", "categoria_id": 4}
    assert client.post("/api/recurrentes", json={**gasto, "presupuesto_tarjeta_id": 99999}, headers=h).status_code == 422
    creado = client.post("/api/recurrentes", json=gasto, headers=h)
    assert creado.status_code == 201, creado.text
    assert client.patch(f"/api/recurrentes/{creado.json()['id']}", json={"presupuesto_tarjeta_id": 99999}, headers=h).status_code == 422


def test_vaciar_todo_con_un_deposito_y_un_retiro_de_la_misma_meta(client):
    """Se revierten primero los retiros y después los depósitos: antes el depósito se rechazaba porque el retiro seguía aplicado."""
    _crear_usuario("ruta_vaciar_meta")
    h = _login(client, "ruta_vaciar_meta")
    client.post("/api/transacciones", json={"fecha": "2026-10-01", "monto": 1000, "tipo": "ingreso", "categoria_id": 12, "descripcion": "base"}, headers=h)
    meta = client.post("/api/apartados", json={"nombre": "Fondo", "tipo": "meta", "meta_monto": 500}, headers=h).json()["id"]
    assert client.post(f"/api/apartados/{meta}/movimiento", json={"monto": 100, "accion": "depositar"}, headers=h).status_code == 200
    assert client.post(f"/api/apartados/{meta}/movimiento", json={"monto": 50, "accion": "retirar"}, headers=h).status_code == 200
    r = client.post("/api/transacciones/eliminar-lote", json={"todos": True}, headers=h)
    assert r.status_code == 200, r.text
    assert client.get("/api/transacciones", headers=h).json() == []
    guardado = next(a for a in client.get("/api/apartados", headers=h).json() if a["id"] == meta)
    assert guardado["monto_actual"] == 0, guardado


def test_dos_pestanas_editan_el_mismo_movimiento_y_la_segunda_recibe_409(client):
    """Con versión, una edición vieja no pisa el cambio de otra pestaña; al recargar y repetir, guarda."""
    _crear_usuario("ruta_dos_pestanas")
    h = _login(client, "ruta_dos_pestanas")
    client.post("/api/transacciones", json={"fecha": "2026-10-01", "monto": 1000, "tipo": "ingreso", "categoria_id": 12, "descripcion": "base"}, headers=h)
    assert client.post("/api/transacciones", json={"fecha": "2026-10-02", "monto": 100, "tipo": "gasto", "categoria_id": 2, "descripcion": "original"}, headers=h).status_code in (200, 201)
    mov = next(t for t in client.get("/api/transacciones", headers=h).json() if t["descripcion"] == "original")
    version_inicial = mov["version"]

    # Ambas pestañas abrieron el movimiento con la misma versión
    r = client.put(f"/api/transacciones/{mov['id']}", json={"monto": 150, "version_esperada": version_inicial}, headers=h)
    assert r.status_code == 200, r.text
    r = client.put(f"/api/transacciones/{mov['id']}", json={"monto": 175, "descripcion": "de-la-otra-pestana", "version_esperada": version_inicial}, headers=h)
    assert r.status_code == 409, r.text
    assert "cambió" in r.json()["detail"]
    tras_conflicto = next(t for t in client.get("/api/transacciones", headers=h).json() if t["id"] == mov["id"])
    assert tras_conflicto["monto"] == 150 and tras_conflicto["descripcion"] == "original", tras_conflicto
    assert tras_conflicto["version"] == version_inicial + 1

    # Al recargar, la pestaña ve la versión actual y guarda sin conflicto
    r = client.put(f"/api/transacciones/{mov['id']}", json={"monto": 175, "descripcion": "de-la-otra-pestana", "version_esperada": tras_conflicto["version"]}, headers=h)
    assert r.status_code == 200, r.text
    final = next(t for t in client.get("/api/transacciones", headers=h).json() if t["id"] == mov["id"])
    assert final["monto"] == 175 and final["descripcion"] == "de-la-otra-pestana", final


def test_edicion_sin_version_conserva_la_ultima_escritura(client):
    """Clientes que no envían version_esperada siguen con el comportamiento anterior: gana la última escritura."""
    _crear_usuario("ruta_sin_version")
    h = _login(client, "ruta_sin_version")
    client.post("/api/transacciones", json={"fecha": "2026-10-01", "monto": 1000, "tipo": "ingreso", "categoria_id": 12, "descripcion": "base"}, headers=h)
    client.post("/api/transacciones", json={"fecha": "2026-10-02", "monto": 100, "tipo": "gasto", "categoria_id": 2, "descripcion": "original"}, headers=h)
    mov = next(t["id"] for t in client.get("/api/transacciones", headers=h).json() if t["descripcion"] == "original")
    assert client.put(f"/api/transacciones/{mov}", json={"monto": 150}, headers=h).status_code == 200
    assert client.put(f"/api/transacciones/{mov}", json={"monto": 175}, headers=h).status_code == 200
    final = next(t for t in client.get("/api/transacciones", headers=h).json() if t["id"] == mov)
    assert final["monto"] == 175, final


def test_otra_conexion_espera_el_bloqueo_de_la_peticion_y_una_version_vieja_da_409(client):
    """Una petición que escribe dinero toma el bloqueo de escritura desde el principio: otra conexión no puede colarse entre su lectura y su guardado
    (antes lo hacía y el UPDATE ... AND version = ? respondía 409). Y una pestaña con la versión vieja del movimiento sigue recibiendo 409."""
    import database
    import routers.movimientos as rmovimientos

    usuario = _crear_usuario("ruta_bloqueo")
    h = _login(client, "ruta_bloqueo")
    assert client.post("/api/transacciones", json={"fecha": "2026-10-03", "monto": 500, "tipo": "ingreso", "categoria_id": 12, "descripcion": "ingreso-bloqueo"}, headers=h).status_code in (200, 201)
    mov = next(t for t in client.get("/api/transacciones", headers=h).json() if t["descripcion"] == "ingreso-bloqueo")

    # Durante la petición, otra conexión intenta escribir: espera el bloqueo (con un tiempo corto se rinde) y la edición se guarda sin 409
    intentos = []
    original = rmovimientos.validar_edicion_transaccion

    def otra_conexion_intenta_colarse(*args, **kwargs):
        resultado = original(*args, **kwargs)
        conexion = sqlite3.connect(database.get_tenant_path_by_id(usuario["id"]), timeout=0.2)
        try:
            conexion.execute("UPDATE transacciones SET version = version + 1 WHERE id = ?", (mov["id"],))
            conexion.commit()
            intentos.append("se coló")
        except sqlite3.OperationalError:
            intentos.append("esperó")
        finally:
            conexion.close()
        return resultado

    rmovimientos.validar_edicion_transaccion = otra_conexion_intenta_colarse
    try:
        r = client.put(f"/api/transacciones/{mov['id']}", json={"descripcion": "guardado-con-bloqueo", "version_esperada": mov["version"]}, headers=h)
    finally:
        rmovimientos.validar_edicion_transaccion = original
    assert intentos == ["esperó"], intentos
    assert r.status_code == 200, r.text
    tras = next(t for t in client.get("/api/transacciones", headers=h).json() if t["id"] == mov["id"])
    assert tras["descripcion"] == "guardado-con-bloqueo" and tras["version"] == mov["version"] + 1, tras

    # Una pestaña con la versión vieja (otra guardó antes): 409 y no pisa
    r = client.put(f"/api/transacciones/{mov['id']}", json={"descripcion": "pestaña-vieja", "version_esperada": mov["version"]}, headers=h)
    assert r.status_code == 409, r.text
    assert next(t for t in client.get("/api/transacciones", headers=h).json() if t["id"] == mov["id"])["descripcion"] == "guardado-con-bloqueo"


def test_moneda_base_eur_convierte_gastos_y_excel(client):
    """Con base EUR, los gastos por categoría y el Excel convierten con la tasa del euro (antes respondían 500 o cambiaban a MXN)."""
    import io
    from datetime import date
    import openpyxl
    import export_service
    import routers.movimientos as rmovimientos

    _crear_usuario("ruta_eur")
    h = _login(client, "ruta_eur")
    hoy = _hoy_de_la_app().isoformat()
    assert client.post("/api/transacciones", json={"fecha": hoy, "monto": 1000, "tipo": "ingreso", "categoria_id": 12, "descripcion": "base-eur"}, headers=h).status_code in (200, 201)
    assert client.post("/api/transacciones", json={"fecha": hoy, "monto": 100, "tipo": "gasto", "categoria_id": 2, "descripcion": "gasto-eur"}, headers=h).status_code in (200, 201)
    tasas = {"MXN": 20.0, "EUR": 0.5}
    with _parchar(rmovimientos, obtener_tasas_cambio=lambda: tasas):
        mxn = client.get("/api/gastos-por-categoria?moneda_base=MXN", headers=h).json()
        eur = client.get("/api/gastos-por-categoria?moneda_base=EUR", headers=h)
    assert eur.status_code == 200, eur.text
    assert eur.json()["moneda_base"] == "EUR", eur.text
    assert abs(eur.json()["total"] - mxn["total"] * 0.5 / 20.0) < 0.01, (mxn, eur.json())

    with _parchar(export_service, obtener_tasas_cambio=lambda: tasas):
        r = client.get("/api/exportar-excel?moneda_base=EUR", headers=h)
    assert r.status_code == 200, r.text[:200]
    libro = openpyxl.load_workbook(io.BytesIO(r.content))
    assert "Moneda Base: EUR" in libro[libro.sheetnames[0]]["A2"].value, libro.sheetnames


def test_excel_en_euros_con_fijos_y_cuentas_no_falla_y_el_archivo_se_llama_eur(client):
    """Hallazgo de la auditoría: con base EUR, las hojas de fijos y de cuentas con rendimiento no recibían la tasa del euro
    y el reporte respondía 500; además el archivo se llamaba «MXN» aunque su contenido estuviera en euros."""
    import io
    from datetime import date
    import openpyxl
    import export_service

    _crear_usuario("ruta_excel_eur")
    h = _login(client, "ruta_excel_eur")
    hoy = _hoy_de_la_app().isoformat()
    assert client.post("/api/recurrentes", json={"descripcion": "Sueldo", "tipo": "ingreso", "frecuencia": "mensual", "monto": 1000, "fecha_inicio": hoy, "categoria_id": 12}, headers=h).status_code == 201
    assert client.post("/api/rendimiento", json={"nombre": "Ahorro", "capital": 2000, "tasa_anual": 0, "fecha_inicio": hoy}, headers=h).status_code == 201
    with _parchar(export_service, obtener_tasas_cambio=lambda: {"MXN": 20.0, "EUR": 0.5}):
        r = client.get("/api/exportar-excel?moneda_base=EUR", headers=h)
    assert r.status_code == 200, r.text[:200]
    assert "_EUR_" in r.headers["content-disposition"], r.headers["content-disposition"]
    libro = openpyxl.load_workbook(io.BytesIO(r.content))
    assert libro["Cuentas con rendimiento"].cell(row=5, column=3).value == 50.0  # 2,000 pesos a 0.5 EUR por cada 20
    assert libro["Fijos y MSI"].cell(row=5, column=4).value == 25.0  # 1,000 pesos


def test_excel_trae_el_tipo_de_activo_y_dice_la_verdad_de_las_cotizaciones_y_del_tipo_de_cambio(client):
    import io
    import openpyxl
    import export_service
    _crear_usuario("ruta_excel_honesto")
    h = _login(client, "ruta_excel_honesto")
    for ticker, tipo in (("AAA", "bonos"), ("BBB", None)):
        cuerpo = {"ticker": ticker, "cantidad": 2, "precio_promedio": 10, "precio_actual": 12, "moneda": "MXN"}
        if tipo:
            cuerpo["tipo_activo"] = tipo
        assert client.post("/api/inversiones", json=cuerpo, headers=h).status_code == 201
    cotiza_una = lambda tickers: {t: ((15.0, "MXN") if t == "AAA" else (None, "MXN")) for t in tickers}
    with _parchar(export_service, cotizar_varios=cotiza_una, tasas_en_respaldo=lambda: ["MXN", "EUR"]):
        r = client.get("/api/exportar-excel?moneda_base=MXN", headers=h)
    assert r.status_code == 200, r.text[:200]
    libro = openpyxl.load_workbook(io.BytesIO(r.content))
    hoja = libro["Inversiones & Allocation"]
    assert "1 de 2 posiciones no se pudieron cotizar" in hoja["A2"].value and "en vivo" not in hoja["A2"].value, hoja["A2"].value
    encabezados = [hoja.cell(row=4, column=c).value for c in range(1, 12)]
    assert encabezados[-1] == "Tipo de activo", encabezados
    tipos = {hoja.cell(row=r_, column=1).value: hoja.cell(row=r_, column=11).value for r_ in (5, 6)}
    assert tipos == {"AAA": "Bonos", "BBB": "Sin clasificar"}, tipos
    assert "valor aproximado de respaldo" in libro.worksheets[0]["A2"].value, libro.worksheets[0]["A2"].value
    # Con todo cotizado y la tasa real no hay ningún aviso
    with _parchar(export_service, cotizar_varios=lambda ts: {t: (15.0, "MXN") for t in ts}, tasas_en_respaldo=lambda: []):
        limpio = openpyxl.load_workbook(io.BytesIO(client.get("/api/exportar-excel?moneda_base=MXN", headers=h).content))
    assert "no se pudieron cotizar" not in limpio["Inversiones & Allocation"]["A2"].value and "aproximado" not in limpio.worksheets[0]["A2"].value


def test_el_balance_del_excel_y_del_resumen_no_cuenta_lo_fechado_en_el_futuro(client):
    """B-3: con un bono de $5,000 fechado dentro de 3 meses, el tablero decía $1,000 disponibles y el Excel y el resumen (que lee el asistente) $6,000."""
    import io
    import openpyxl
    from datetime import timedelta
    _crear_usuario("ruta_balance_hoy")
    h = _login(client, "ruta_balance_hoy")
    hoy = _hoy_de_la_app()
    cat = client.get("/api/categorias", headers=h).json()
    ing = next(c["id"] for c in cat if c["tipo"] == "ingreso")
    assert client.post("/api/transacciones", json={"fecha": (hoy - timedelta(days=3)).isoformat(), "monto": 1000, "tipo": "ingreso", "categoria_id": ing, "descripcion": "Sueldo"}, headers=h).status_code in (200, 201)
    assert client.post("/api/transacciones", json={"fecha": (hoy + timedelta(days=90)).isoformat(), "monto": 5000, "tipo": "ingreso", "categoria_id": ing, "descripcion": "Bono futuro"}, headers=h).status_code in (200, 201)
    resumen = client.get("/api/resumen?moneda_base=MXN", headers=h).json()
    assert resumen["periodo"]["disponible"] == 1000.0 and resumen["balance"] == 1000.0 and resumen["ingresos"] == 1000.0, (resumen["periodo"]["disponible"], resumen["balance"], resumen["ingresos"])
    libro = openpyxl.load_workbook(io.BytesIO(client.get("/api/exportar-excel?moneda_base=MXN", headers=h).content))
    celdas = {f[0]: f[1] for f in libro["Resumen General"].iter_rows(min_row=6, max_row=20, max_col=2, values_only=True) if f[0]}
    assert celdas["Balance en Efectivo Disponible"] == 1000.0, celdas["Balance en Efectivo Disponible"]


def test_el_valor_del_portafolio_del_excel_coincide_al_centavo_con_inversiones_y_el_resumen(client):
    """B-5: el Excel redondeaba al final y las pantallas al principio: con tasas y decimales «feos» diferían por centavos."""
    import io
    import openpyxl
    import export_service
    _crear_usuario("ruta_excel_centavos")
    h = _login(client, "ruta_excel_centavos")
    for ticker, cant, precio, moneda in (("AAA", 3.3333, 17.17, "USD"), ("BBB", 7.7777, 123.457, "MXN"), ("CCC", 11.1111, 9.99, "EUR"), ("DDD", 0.5555, 4321.987, "USD")):
        assert client.post("/api/inversiones", json={"ticker": ticker, "cantidad": cant, "precio_promedio": precio, "precio_actual": precio, "moneda": moneda}, headers=h).status_code == 201
    with _parchar(export_service, cotizar_varios=lambda ts: {t: (None, "MXN") for t in ts}):   # sin mercado: se usan los precios guardados y las mismas tasas que ve la API
        libro = openpyxl.load_workbook(io.BytesIO(client.get("/api/exportar-excel?moneda_base=MXN", headers=h).content))
    celdas = {f[0]: f[1] for f in libro["Resumen General"].iter_rows(min_row=6, max_row=20, max_col=2, values_only=True) if f[0]}
    posiciones = client.get("/api/inversiones?moneda_base=MXN", headers=h).json()
    assert abs(celdas["Valor de Mercado del Portafolio"] - posiciones["resumen"]["total_valor_actual"]) < 0.005, (celdas["Valor de Mercado del Portafolio"], posiciones["resumen"]["total_valor_actual"])


def test_excel_guarda_como_texto_lo_que_escribe_el_usuario(client):
    """Hallazgo de la auditoría: una descripción, un nombre de meta o un ticker que empieza con = + - @ no puede abrirse
    como fórmula en Excel."""
    import io
    from datetime import date
    import openpyxl

    _crear_usuario("ruta_excel_texto")
    h = _login(client, "ruta_excel_texto")
    hoy = _hoy_de_la_app().isoformat()
    assert client.post("/api/transacciones", json={"fecha": hoy, "monto": 100, "tipo": "ingreso", "categoria_id": 12, "descripcion": "=1+1"}, headers=h).status_code in (200, 201)
    assert client.post("/api/apartados", json={"nombre": "=2+2", "tipo": "libre"}, headers=h).status_code == 201
    assert client.post("/api/inversiones", json={"ticker": "=SUM", "cantidad": 1, "precio_promedio": 1, "precio_actual": 1, "moneda": "USD"}, headers=h).status_code == 201
    r = client.get("/api/exportar-excel?moneda_base=MXN", headers=h)
    assert r.status_code == 200, r.text[:200]
    libro = openpyxl.load_workbook(io.BytesIO(r.content))
    marcas = {"=1+1", "=2+2", "=SUM"}
    encontradas = [(hoja.title, c.coordinate, c.data_type) for hoja in libro.worksheets for fila in hoja.iter_rows() for c in fila if c.value in marcas]
    assert len(encontradas) >= 3, encontradas
    assert all(tipo == "s" for _, _, tipo in encontradas), f"texto del usuario guardado como fórmula: {encontradas}"


def test_la_regla_de_contrasena_es_la_misma_en_todas_las_puertas(client):
    """8 o más caracteres, no solo espacios y fuera de las más usadas: alta, perfil, administrador y recuperación."""
    ha = _login(client, "admin", os.environ["DEFAULT_ADMIN_PASSWORD"])
    malas = ("corta7!", "12345678", "Password", "aaaaaaaa", "        ")
    for i, clave in enumerate(malas):
        assert client.post("/admin/users", json={"username": f"ruta_regla{i}", "password": clave, "role": "user"}, headers=ha).status_code == 422, clave
    assert client.post("/admin/users", json={"username": "ruta_regla_ok", "password": "Segura#1234", "role": "user"}, headers=ha).status_code == 201
    h = _login(client, "ruta_regla_ok", "Segura#1234")
    for clave in malas:
        assert client.patch("/auth/profile", json={"password": clave, "current_password": "Segura#1234"}, headers=h).status_code == 422, clave
        assert client.post("/auth/reset-password", json={"identifier": "ruta_regla_ok", "code": "123456", "new_password": clave}).status_code == 422, clave
    assert security.motivo_clave_debil("Segura#1234") is None


def test_una_contrasena_debil_que_ya_existia_solo_puede_cambiarse(client):
    """Las cuentas creadas con la regla anterior entran, pero solo pueden ver su sesión y cambiar la contraseña."""
    master_db.create_user_entry("ruta_debil", security.hash_password("corta"), email="ruta_debil@test.local")
    r = client.post("/auth/login", json={"username": "ruta_debil", "password": "corta"})
    assert r.status_code == 200 and r.json()["user"]["debe_cambiar_clave"] is True, r.text
    h = {"Authorization": f"Bearer {r.json()['access_token']}"}
    assert client.get("/auth/me", headers=h).json()["user"]["debe_cambiar_clave"] is True
    assert client.get("/api/resumen", headers=h).status_code == 403
    assert client.get("/api/transacciones", headers=h).status_code == 403
    # Cambiarla por otra débil no sirve
    assert client.patch("/auth/profile", json={"password": "12345678", "current_password": "corta"}, headers=h).status_code == 422
    assert client.get("/api/resumen", headers=h).status_code == 403
    cambio = client.patch("/auth/profile", json={"password": "Nueva#Clave88", "current_password": "corta"}, headers=h)
    assert cambio.status_code == 200, cambio.text
    h2 = {"Authorization": f"Bearer {cambio.json()['new_token']}"}
    assert client.get("/api/resumen", headers=h2).status_code == 200
    r = client.post("/auth/login", json={"username": "ruta_debil", "password": "Nueva#Clave88"})
    assert r.status_code == 200 and r.json()["user"]["debe_cambiar_clave"] is False
    # Una administradora con clave débil edita la suya, nunca la de otra persona
    master_db.create_user_entry("ruta_debil_admin", security.hash_password("admin"), role="admin", email="ruta_debil_admin@test.local")
    ra = client.post("/auth/login", json={"username": "ruta_debil_admin", "password": "admin"})
    ha = {"Authorization": f"Bearer {ra.json()['access_token']}"}
    propio = ra.json()["user"]["id"]
    otro = master_db.get_user_by_username("ruta_debil")["id"]
    assert client.patch(f"/admin/users/{otro}", json={"email": "x@test.local", "current_password": "admin"}, headers=ha).status_code == 403
    assert client.get("/admin/users", headers=ha).status_code == 403
    assert client.patch(f"/admin/users/{propio}", json={"password": "Admin#Nueva77", "current_password": "admin"}, headers=ha).status_code == 200


def test_el_codigo_de_recuperacion_no_se_guarda_en_claro(client):
    usuario = _crear_usuario("ruta_codigo_hash")
    codigo = master_db.create_password_reset_code(usuario["id"])
    with master_db.get_master_conn() as conn:
        guardado = conn.execute("SELECT code FROM password_resets WHERE user_id = ? ORDER BY id DESC", (usuario["id"],)).fetchone()[0]
    assert guardado != codigo and codigo not in guardado and guardado.startswith("h1:")
    assert master_db.verify_reset_code("ruta_codigo_hash", "000000" if codigo != "000000" else "111111")[0] is None
    assert master_db.verify_reset_code("ruta_codigo_hash", codigo)[0]["id"] == usuario["id"]


if __name__ == "__main__":
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from ejecutor import ejecutar, verificar_cobertura

    with TestClient(app) as client:
        _crear_usuario("usuario_a")
        hadmin = _login(client, "admin", os.environ["DEFAULT_ADMIN_PASSWORD"])
        registradas = [
            (test_inversiones_crud_y_validaciones, lambda: test_inversiones_crud_y_validaciones(client)),
            (test_inversiones_con_mercado_simulado_sincronizar_cotizar_y_buscar, lambda: test_inversiones_con_mercado_simulado_sincronizar_cotizar_y_buscar(client)),
            (test_la_meta_se_mantiene_igual_en_la_tarjeta_y_en_sus_fijos_y_un_gasto_pasa_a_la_meta_por_la_api, lambda: test_la_meta_se_mantiene_igual_en_la_tarjeta_y_en_sus_fijos_y_un_gasto_pasa_a_la_meta_por_la_api(client)),
            (test_peticiones_simultaneas_no_dejan_el_saldo_negativo_ni_dinero_sin_movimiento, lambda: test_peticiones_simultaneas_no_dejan_el_saldo_negativo_ni_dinero_sin_movimiento(client)),
            (test_cotizar_y_buscar_validan_el_ticker_usan_cache_y_tienen_tope_por_cuenta, lambda: test_cotizar_y_buscar_validan_el_ticker_usan_cache_y_tienen_tope_por_cuenta(client)),
            (test_el_tipo_de_cambio_dice_cuando_se_obtuvo_de_verdad, lambda: test_el_tipo_de_cambio_dice_cuando_se_obtuvo_de_verdad(client)),
            (test_excel_trae_el_tipo_de_activo_y_dice_la_verdad_de_las_cotizaciones_y_del_tipo_de_cambio, lambda: test_excel_trae_el_tipo_de_activo_y_dice_la_verdad_de_las_cotizaciones_y_del_tipo_de_cambio(client)),
            (test_el_tipo_de_activo_se_elige_se_cambia_se_quita_y_alimenta_la_distribucion, lambda: test_el_tipo_de_activo_se_elige_se_cambia_se_quita_y_alimenta_la_distribucion(client)),
            (test_inversiones_en_vivo_valua_con_el_mercado_sin_guardar_nada, lambda: test_inversiones_en_vivo_valua_con_el_mercado_sin_guardar_nada(client)),
            (test_el_precio_de_mercado_se_guarda_en_la_moneda_de_la_posicion, lambda: test_el_precio_de_mercado_se_guarda_en_la_moneda_de_la_posicion(client)),
            (test_monedas_no_soportadas_del_mercado_se_rechazan, lambda: test_monedas_no_soportadas_del_mercado_se_rechazan(client)),
            (test_tipo_de_cambio_privado_y_publico, lambda: test_tipo_de_cambio_privado_y_publico(client)),
            (test_rendimiento_ciclo_completo, lambda: test_rendimiento_ciclo_completo(client)),
            (test_presupuesto_config_unidades_y_tarjetas, lambda: test_presupuesto_config_unidades_y_tarjetas(client)),
            (test_presupuesto_exporta_fijos, lambda: test_presupuesto_exporta_fijos(client)),
            (test_tarjeta_del_presupuesto_se_vincula_a_su_meta_por_id, lambda: test_tarjeta_del_presupuesto_se_vincula_a_su_meta_por_id(client)),
            (test_vista_previa_de_la_exportacion_no_cambia_nada_y_coincide_con_la_real, lambda: test_vista_previa_de_la_exportacion_no_cambia_nada_y_coincide_con_la_real(client)),
            (test_recurrentes_listar_editar_saltar_y_borrar, lambda: test_recurrentes_listar_editar_saltar_y_borrar(client)),
            (test_admin_lista_edita_suspende_y_elimina, lambda: test_admin_lista_edita_suspende_y_elimina(client, hadmin)),
            (test_credenciales_de_otros_y_nuevos_administradores_piden_la_contrasena_del_admin, lambda: test_credenciales_de_otros_y_nuevos_administradores_piden_la_contrasena_del_admin(client, hadmin)),
            (test_correo_sin_forma_de_correo_se_rechaza_y_la_recuperacion_busca_primero_el_nombre, lambda: test_correo_sin_forma_de_correo_se_rechaza_y_la_recuperacion_busca_primero_el_nombre(client, hadmin)),
            (test_perfil_propio_se_lee_y_se_edita, lambda: test_perfil_propio_se_lee_y_se_edita(client)),
            (test_recuperacion_no_revela_cuentas_y_valida_el_codigo, lambda: test_recuperacion_no_revela_cuentas_y_valida_el_codigo(client)),
            (test_inversion_sin_moneda_toma_la_que_cotiza_el_mercado, lambda: test_inversion_sin_moneda_toma_la_que_cotiza_el_mercado(client)),
            (test_cuenta_propia_se_elimina_y_deja_de_entrar, lambda: test_cuenta_propia_se_elimina_y_deja_de_entrar(client)),
            (test_contrasena_con_acentos_de_mas_de_72_bytes_da_422_y_no_500, lambda: test_contrasena_con_acentos_de_mas_de_72_bytes_da_422_y_no_500(client)),
            (test_eliminar_la_cuenta_exige_la_contrasena_actual, lambda: test_eliminar_la_cuenta_exige_la_contrasena_actual(client)),
            (test_salud_detalle_es_solo_de_administradores, lambda: test_salud_detalle_es_solo_de_administradores(client)),
            (test_una_meta_se_borra_y_su_dinero_pasa_a_movimientos, lambda: test_una_meta_se_borra_y_su_dinero_pasa_a_movimientos(client)),
            (test_compra_a_meses_no_se_liga_a_una_meta, lambda: test_compra_a_meses_no_se_liga_a_una_meta(client)),
            (test_el_ingreso_del_presupuesto_no_deja_gastos_fijos_sin_sustento, lambda: test_el_ingreso_del_presupuesto_no_deja_gastos_fijos_sin_sustento(client)),
            (test_editar_un_ingreso_fijo_que_sostiene_gastos_se_rechaza_si_los_deja_sin_capacidad, lambda: test_editar_un_ingreso_fijo_que_sostiene_gastos_se_rechaza_si_los_deja_sin_capacidad(client)),
            (test_exportar_el_presupuesto_sin_ingreso_no_deja_gastos_fijos_sin_sustento, lambda: test_exportar_el_presupuesto_sin_ingreso_no_deja_gastos_fijos_sin_sustento(client)),
            (test_el_saldo_de_una_meta_sigue_a_sus_movimientos_con_mas_de_dos_decimales, lambda: test_el_saldo_de_una_meta_sigue_a_sus_movimientos_con_mas_de_dos_decimales(client)),
            (test_un_fijo_ligado_a_una_tarjeta_inexistente_es_422_no_500, lambda: test_un_fijo_ligado_a_una_tarjeta_inexistente_es_422_no_500(client)),
            (test_vaciar_todo_con_un_deposito_y_un_retiro_de_la_misma_meta, lambda: test_vaciar_todo_con_un_deposito_y_un_retiro_de_la_misma_meta(client)),
            (test_dos_pestanas_editan_el_mismo_movimiento_y_la_segunda_recibe_409, lambda: test_dos_pestanas_editan_el_mismo_movimiento_y_la_segunda_recibe_409(client)),
            (test_edicion_sin_version_conserva_la_ultima_escritura, lambda: test_edicion_sin_version_conserva_la_ultima_escritura(client)),
            (test_otra_conexion_espera_el_bloqueo_de_la_peticion_y_una_version_vieja_da_409, lambda: test_otra_conexion_espera_el_bloqueo_de_la_peticion_y_una_version_vieja_da_409(client)),
            (test_moneda_base_eur_convierte_gastos_y_excel, lambda: test_moneda_base_eur_convierte_gastos_y_excel(client)),
            (test_excel_en_euros_con_fijos_y_cuentas_no_falla_y_el_archivo_se_llama_eur, lambda: test_excel_en_euros_con_fijos_y_cuentas_no_falla_y_el_archivo_se_llama_eur(client)),
            (test_el_balance_del_excel_y_del_resumen_no_cuenta_lo_fechado_en_el_futuro, lambda: test_el_balance_del_excel_y_del_resumen_no_cuenta_lo_fechado_en_el_futuro(client)),
            (test_el_valor_del_portafolio_del_excel_coincide_al_centavo_con_inversiones_y_el_resumen, lambda: test_el_valor_del_portafolio_del_excel_coincide_al_centavo_con_inversiones_y_el_resumen(client)),
            (test_excel_guarda_como_texto_lo_que_escribe_el_usuario, lambda: test_excel_guarda_como_texto_lo_que_escribe_el_usuario(client)),
            (test_ingreso_fijo_que_sostiene_gastos_no_se_borra, lambda: test_ingreso_fijo_que_sostiene_gastos_no_se_borra(client)),
            (test_la_regla_de_contrasena_es_la_misma_en_todas_las_puertas, lambda: test_la_regla_de_contrasena_es_la_misma_en_todas_las_puertas(client)),
            (test_una_contrasena_debil_que_ya_existia_solo_puede_cambiarse, lambda: test_una_contrasena_debil_que_ya_existia_solo_puede_cambiarse(client)),
            (test_el_codigo_de_recuperacion_no_se_guarda_en_claro, lambda: test_el_codigo_de_recuperacion_no_se_guarda_en_claro(client)),
        ]
        pruebas = verificar_cobertura(sys.modules[__name__], registradas)
        codigo = ejecutar(pruebas, "test_api_rutas")
    shutil.rmtree(TMP, ignore_errors=True)
    sys.exit(codigo)
