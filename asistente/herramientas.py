"""asistente/herramientas.py - Herramientas de lectura que el modelo puede pedir.

Cada una valida sus argumentos, llama a una ruta de la API con el token del asistente (nunca toca una base) y devuelve un
JSON reducido: lo justo para responder. Un rechazo de la API vuelve como `{"error": ..., "estado": ...}` para que el modelo
se lo explique a la persona. Las rutas que usan están en `permisos.RUTAS_PERMITIDAS`.
"""

import re
from datetime import date

from pydantic import ValidationError

from asistente.propuestas import LimiteDePropuestas

MONEDAS = ("MXN", "USD", "EUR")
MAX_ELEMENTOS = 40
MAX_TEXTO = 300
MAX_MOVIMIENTOS = 50

_MONEDA = {"type": "string", "enum": list(MONEDAS), "description": "Moneda en que se muestran las cifras. Por defecto MXN."}

DECLARACIONES = [
    {"nombre": "resumen",
     "descripcion": "Saldo, ingresos y gastos del periodo, libre hasta el cobro y patrimonio de la cuenta. Úsala para «¿cuánto me queda?».",
     "parametros": {"type": "object", "properties": {"moneda_base": _MONEDA}}},
    {"nombre": "buscar_movimientos",
     "descripcion": "Movimientos de la cuenta (gastos e ingresos), del más reciente al más antiguo. Devuelve hasta 50, el total encontrado y la suma. Cada uno trae su `origen` (movimiento normal, gasto fijo o cuota, ingreso fijo, aporte automático a una meta, depósito o retiro de una meta). Por defecto NO incluye los depósitos ni retiros de metas: no son gasto ni ingreso, igual que en la app.",
     "parametros": {"type": "object", "properties": {
         "desde": {"type": "string", "description": "Fecha inicial AAAA-MM-DD, inclusive."},
         "hasta": {"type": "string", "description": "Fecha final AAAA-MM-DD, inclusive."},
         "tipo": {"type": "string", "enum": ["gasto", "ingreso"]},
         "categoria": {"type": "string", "description": "Nombre EXACTO de una categoría (sin distinguir mayúsculas). Úsala solo si la persona nombra una categoría; si dudas, llama antes a `categorias`."},
         "texto": {"type": "string", "description": "Texto que debe aparecer en la descripción («súper», «gasolina»). Para buscar un gasto por su nombre usa solo `texto`: no lo combines con `categoria`, porque deben cumplirse las dos."},
         "limite": {"type": "integer", "description": "Cuántos devolver, de 1 a 50. Por defecto 20."},
         "incluir_metas": {"type": "boolean", "description": "true para incluir también los depósitos, retiros y aportes automáticos a metas. Por defecto false."}}}},
    {"nombre": "gastos_por_categoria",
     "descripcion": "Gastos del periodo de cobro actual agrupados por categoría.",
     "parametros": {"type": "object", "properties": {"moneda_base": _MONEDA}}},
    {"nombre": "metas",
     "descripcion": "Metas de ahorro y apartados: nombre, monto objetivo, monto guardado y porcentaje.",
     "parametros": {"type": "object", "properties": {}}},
    {"nombre": "fijos_proximos",
     "descripcion": "Gastos fijos, ingresos fijos y compras a meses agrupados por periodo, con sus próximas fechas.",
     "parametros": {"type": "object", "properties": {}}},
    {"nombre": "presupuesto",
     "descripcion": "Presupuesto: ingreso fijo base, frecuencia de cobro y tarjetas con su monto.",
     "parametros": {"type": "object", "properties": {}}},
    {"nombre": "inversiones",
     "descripcion": "Posiciones bursátiles (cada una con su `tipo_activo`, o null si no está clasificada; `asignacion` da la distribución del portafolio por tipo) y cuentas con rendimiento. Por omisión usa los precios guardados (pueden estar viejos: mira actualizado_en). Con en_vivo=true cotiza el mercado ahora para dar el valor actualizado del portafolio, sin guardar nada; las posiciones con precio_en_vivo=false (listadas en sin_cotizar) no se pudieron cotizar y llevan su último precio guardado: si hay alguna, dilo al dar el total.",
     "parametros": {"type": "object", "properties": {"moneda_base": _MONEDA, "en_vivo": {"type": "boolean", "description": "true para valuar con cotización de mercado actual."}}}},
    {"nombre": "simular_compra",
     "descripcion": ("Calcula cuánto costaría comprar N títulos de un valor al precio de mercado de ahora y cómo quedaría lo libre hasta el próximo cobro. "
                     "NO registra nada: es solo la cuenta. Úsala para «¿cuánto me costaría comprar 2 títulos de X?» y «¿cómo afecta mis pesos?». "
                     "Si la persona nombra un valor que ya tiene (VUAA, XUSE…), pasa su ticker EXACTO tal como sale en `inversiones` (por ejemplo VUAAN.MX)."),
     "parametros": {"type": "object", "required": ["ticker", "cantidad"], "properties": {
         "ticker": {"type": "string", "description": "Ticker de bolsa, por ejemplo VUAAN.MX o VOO."},
         "cantidad": {"type": "number", "description": "Cuántos títulos se compararían (mayor que cero)."},
         "tipo_activo": {"type": "string", "enum": ["acciones", "bonos", "inmobiliario", "materias_primas", "cripto", "otro"],
                         "description": "Solo si el valor NO está ya en el portafolio y la persona dice de qué tipo es («compro 2 de VOO, que son acciones»). Si ya lo tiene, se usa su tipo registrado. Nunca lo adivines por el nombre del ETF."}}}},
    {"nombre": "categorias",
     "descripcion": "Lista de categorías de movimientos que existen en la cuenta.",
     "parametros": {"type": "object", "properties": {}}},
    {"nombre": "tipo_de_cambio",
     "descripcion": "Tipos de cambio vigentes entre MXN, USD y EUR.",
     "parametros": {"type": "object", "properties": {}}},
]


DECLARACIONES_ESCRITURA = [
    {"nombre": "registrar_movimiento",
     "descripcion": ("Prepara el registro de un gasto o un ingreso. NO lo registra: queda como propuesta que la persona debe confirmar. "
                     "Antes llama a `categorias` si no sabes cómo se llama la categoría."),
     "parametros": {"type": "object", "required": ["tipo", "monto", "categoria"], "properties": {
         "tipo": {"type": "string", "enum": ["gasto", "ingreso"]},
         "monto": {"type": "number", "description": "Monto en pesos mexicanos, mayor que cero."},
         "categoria": {"type": "string", "description": "Nombre exacto de una categoría que existe."},
         "descripcion": {"type": "string", "description": "Concepto breve (hasta 120 caracteres)."},
         "fecha": {"type": "string", "description": "AAAA-MM-DD. Si no se dice, hoy."}}}},
    {"nombre": "mover_a_meta",
     "descripcion": "Prepara un depósito o un retiro en una meta o apartado. NO lo hace: queda como propuesta que la persona debe confirmar.",
     "parametros": {"type": "object", "required": ["meta", "accion", "monto"], "properties": {
         "meta": {"type": "string", "description": "Nombre de la meta o apartado."},
         "accion": {"type": "string", "enum": ["depositar", "retirar"]},
         "monto": {"type": "number", "description": "Monto en pesos mexicanos, mayor que cero."}}}},
    {"nombre": "registrar_compra",
     "descripcion": ("Prepara el registro de una compra de acciones o ETFs, o de cómo quedó una posición, a partir de lo que la persona dice o de una captura de su "
                     "casa de bolsa (por ejemplo GBM). NO lo registra: queda como propuesta que la persona debe confirmar. Elige `modo` con cuidado: "
                     "«compra» es lo que compró AHORA (los títulos y el precio de ESA orden): se suma a lo que ya tiene y el costo promedio se recalcula; "
                     "«posicion_total» es la posición completa tal como la muestra la casa de bolsa (títulos en total y su precio o costo promedio): reemplaza lo "
                     "guardado. Si no queda claro cuál es, pregúntalo. Si falta el ticker, los títulos o el precio, pregúntalos: nunca los inventes ni los estimes. "
                     "Si la persona ya tiene el valor, usa su ticker EXACTO de `inversiones` (por ejemplo VUAAN.MX); en GBM los valores mexicanos llevan .MX. "
                     "Registrar no mueve el efectivo: las inversiones son una calculadora."),
     "parametros": {"type": "object", "required": ["ticker", "cantidad", "precio_por_titulo", "modo"], "properties": {
         "ticker": {"type": "string", "description": "Ticker de bolsa, por ejemplo VUAAN.MX o VOO."},
         "cantidad": {"type": "number", "description": "Títulos comprados («compra») o títulos que tiene en total («posicion_total»). Mayor que cero."},
         "precio_por_titulo": {"type": "number", "description": "Precio de cada título en esa compra («compra») o precio/costo promedio de la posición («posicion_total»), en la moneda del valor."},
         "modo": {"type": "string", "enum": ["compra", "posicion_total"]},
         "moneda": {"type": "string", "enum": ["MXN", "USD", "EUR"], "description": "Solo si el valor es nuevo y la persona dice en qué moneda cotiza. Si ya lo tiene, se usa la de su posición."},
         "tipo_activo": {"type": "string", "enum": ["acciones", "bonos", "inmobiliario", "materias_primas", "cripto", "otro"],
                         "description": "Solo si el valor NO está en el portafolio y la persona dice de qué tipo es. Nunca lo adivines por el nombre del ETF."}}}},
    {"nombre": "saltar_fijo",
     "descripcion": "Prepara saltar el próximo cobro de un gasto o ingreso fijo. NO lo salta: queda como propuesta que la persona debe confirmar.",
     "parametros": {"type": "object", "required": ["fijo"], "properties": {
         "fijo": {"type": "string", "description": "Descripción del fijo, como aparece en `fijos_proximos`."}}}},
]

MESES = ("enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto", "septiembre", "octubre", "noviembre", "diciembre")


def fecha_legible(dia):
    """«9 de noviembre de 2026», como se lee en el resto de la app (la tarjeta de confirmación es donde más importa leer bien la fecha)."""
    return f"{dia.day} de {MESES[dia.month - 1]} de {dia.year}"


MAX_TEXTO_RESUMEN = 60
MAX_DESCRIPCION_PROPUESTA = 120   # lo que una propuesta puede llevar de descripción; el resumen la muestra completa (hasta ese largo)


def neutralizar(texto, maximo=MAX_TEXTO_RESUMEN):
    """Texto libre (descripciones, nombres) apto para el resumen que ve la persona: una sola línea, sin comillas angulares que
    imiten otro campo, sin caracteres de control ni formato, y corto. El cuerpo de la propuesta conserva el texto original."""
    limpio = "".join(" " if c.isspace() else c for c in str(texto) if c.isprintable() or c.isspace())
    limpio = re.sub(r"[«»<>&*_`\[\]]", "", limpio)
    limpio = re.sub(r" +", " ", limpio).strip()
    return limpio if len(limpio) <= maximo else limpio[:maximo].rstrip() + "…"


AVISO_PROPUESTA = "Quedó pendiente: la persona debe confirmarla. No digas que ya se hizo."


def acotar(valor, max_elementos=MAX_ELEMENTOS, max_texto=MAX_TEXTO):
    """Recorta listas y textos largos para no mandar la base entera al modelo; avisa cuánto omitió."""
    if isinstance(valor, list):
        recorte = [acotar(v, max_elementos, max_texto) for v in valor[:max_elementos]]
        if len(valor) > max_elementos:
            recorte.append({"_omitidos": len(valor) - max_elementos})
        return recorte
    if isinstance(valor, dict):
        return {k: acotar(v, max_elementos, max_texto) for k, v in valor.items()}
    if isinstance(valor, str) and len(valor) > max_texto:
        return valor[:max_texto] + "…"
    return valor


class Herramientas:
    """`obtener(ruta, params)` devuelve `(estado_http, json)`: en producción es la API real y en las pruebas un TestClient."""

    def __init__(self, obtener, propuestas=None, user_id=None, hoy=None):
        """Con `propuestas` (un `Propuestas`) y `user_id` el modelo también puede preparar escrituras; sin ellos, solo consulta."""
        self._obtener = obtener
        self.propuestas = propuestas
        self._user_id = user_id
        self._hoy = hoy or date.today

    @property
    def escritura(self):
        return self.propuestas is not None and self._user_id is not None

    def declaraciones(self):
        return DECLARACIONES + (DECLARACIONES_ESCRITURA if self.escritura else [])

    def ejecutar(self, nombre, argumentos):
        funcion = getattr(self, f"_{nombre}", None)
        if nombre not in {d["nombre"] for d in self.declaraciones()} or funcion is None:
            return {"error": f"No existe la herramienta «{nombre}»."}
        try:
            return acotar(funcion(**(argumentos or {})))
        except _ArgumentoInvalido as error:
            return {"error": str(error)}
        except TypeError:
            return {"error": "Argumentos no reconocidos para esa herramienta."}
        except Exception as error:   # un dato raro o la API caída no tumba el turno; solo se devuelve el tipo, nunca el texto
            return {"error": f"No se pudo completar la consulta ({type(error).__name__})."}

    # --- ayudas ---------------------------------------------------------------------------------------------------
    def _api(self, ruta, params=None):
        estado, cuerpo = self._obtener(ruta, params or {})
        if estado >= 400:
            detalle = cuerpo.get("detail") if isinstance(cuerpo, dict) else None
            raise _ArgumentoInvalido(f"La plataforma respondió {estado}: {detalle if isinstance(detalle, str) else 'no se pudo completar'}")
        return cuerpo

    @staticmethod
    def _moneda(moneda_base):
        moneda = moneda_base if moneda_base is not None else "MXN"
        moneda = moneda.upper() if isinstance(moneda, str) else None
        if moneda not in MONEDAS:
            raise _ArgumentoInvalido("moneda_base debe ser MXN, USD o EUR.")
        return moneda

    @staticmethod
    def _fecha(texto, nombre):
        if texto is None:
            return None
        if not isinstance(texto, str):
            raise _ArgumentoInvalido(f"{nombre} debe ser una fecha AAAA-MM-DD.")
        try:
            return date.fromisoformat(texto)
        except ValueError:
            raise _ArgumentoInvalido(f"{nombre} debe ser una fecha AAAA-MM-DD.")

    # --- herramientas ---------------------------------------------------------------------------------------------
    def _con_aviso_de_tasa(self, resultado):
        """Si el tipo de cambio es el de respaldo (el mercado no respondió), las cifras convertidas son aproximadas y la persona debe saberlo."""
        try:
            if isinstance(resultado, dict) and self._api("/api/tipo-cambio").get("en_respaldo"):
                resultado["aviso_tipo_de_cambio"] = "El tipo de cambio no se pudo consultar ahora: las cifras convertidas usan un valor aproximado de respaldo."
        except Exception:   # el aviso es un extra: si no se puede saber, la herramienta responde igual
            pass
        return resultado

    def _resumen(self, moneda_base=None):
        return self._con_aviso_de_tasa(self._api("/api/resumen", {"moneda_base": self._moneda(moneda_base)}))

    def _gastos_por_categoria(self, moneda_base=None):
        return self._api("/api/gastos-por-categoria", {"moneda_base": self._moneda(moneda_base)})

    def _metas(self):
        return self._api("/api/apartados")

    def _fijos_proximos(self):
        return self._api("/api/recurrentes/periodos")

    def _presupuesto(self):
        return self._api("/api/presupuesto")

    def _categorias(self):
        return self._api("/api/categorias")

    def _tipo_de_cambio(self):
        return self._api("/api/tipo-cambio")

    def _inversiones(self, moneda_base=None, en_vivo=False):
        moneda = self._moneda(moneda_base)
        params = {"moneda_base": moneda}
        if en_vivo:
            params["en_vivo"] = "true"
        return self._con_aviso_de_tasa({"posiciones": self._api("/api/inversiones", params),
                                        "cuentas_con_rendimiento": self._api("/api/rendimiento", {"moneda_base": moneda})})

    def _simular_compra(self, ticker, cantidad, tipo_activo=None):
        """La cuenta de una compra hipotética, hecha aquí y no por el modelo: precio de mercado de ahora convertido a pesos, costo, lo que
        hay libre hasta el próximo cobro y lo que quedaría. No escribe nada ni mueve el saldo (las inversiones son una calculadora)."""
        from finanzas_core import convertir, costo_de_compra_en_centavos, efectivo_tras_la_compra
        if not isinstance(ticker, str) or not re.fullmatch(r"[A-Za-z0-9.\-^=]{1,20}", ticker.strip()):
            raise _ArgumentoInvalido("ticker debe ser un símbolo de bolsa, por ejemplo VUAAN.MX.")
        if isinstance(cantidad, bool) or not isinstance(cantidad, (int, float)) or not 0 < cantidad <= 1e7:
            raise _ArgumentoInvalido("cantidad debe ser un número de títulos mayor que cero.")
        from finanzas_core import TIPOS_ACTIVO
        if tipo_activo is not None and tipo_activo not in TIPOS_ACTIVO:
            raise _ArgumentoInvalido("tipo_activo debe ser uno de: " + ", ".join(TIPOS_ACTIVO) + ".")
        simbolo = ticker.strip().upper()
        cotizacion = self._api(f"/api/inversiones/cotizar/{simbolo}")
        precio, moneda = float(cotizacion["precio"]), str(cotizacion["moneda"]).upper()
        cambio = self._api("/api/tipo-cambio")
        tasas = cambio.get("tasas") or {}
        precio_mxn = convertir(precio, moneda, "MXN", float(tasas["MXN"]), float(tasas["EUR"]) if tasas.get("EUR") else None)
        periodo = self._api("/api/resumen", {"moneda_base": "MXN"}).get("periodo") or {}
        costo_c = costo_de_compra_en_centavos(precio_mxn, cantidad)        # centavos: lo que se muestra es lo que se suma
        efectivo = efectivo_tras_la_compra(periodo.get("libre", 0), costo_c)
        libre_c, queda_c = efectivo["libre_centavos"], efectivo["queda_centavos"]
        resultado = {
            "ticker": simbolo, "cantidad": cantidad,
            "precio_por_titulo": {"monto": round(precio, 2), "moneda": moneda},
            "precio_por_titulo_mxn": round(precio_mxn, 2),
            "costo_mxn": costo_c / 100,
            "libre_hasta_el_cobro_mxn": libre_c / 100,
            "queda_despues_mxn": queda_c / 100,
            "alcanza": efectivo["alcanza"],
            "proximo_cobro": {"fecha": periodo.get("fin"), "descripcion": (periodo.get("cobro") or {}).get("descripcion"),
                              "monto_mxn": (periodo.get("cobro") or {}).get("monto")},
            "aviso": "Es una simulación: no se registra nada. Las inversiones son una calculadora y no mueven el saldo de la app; esto solo muestra cuánto efectivo se necesitaría.",
        }
        if not efectivo["alcanza"]:
            resultado["faltan_mxn"] = efectivo["faltan_centavos"] / 100
        resultado["portafolio"] = self._pesos_tras_la_compra(simbolo, costo_c, tipo_activo)
        if cambio.get("en_respaldo") and moneda != "MXN":
            resultado["aviso_tipo_de_cambio"] = "El tipo de cambio no se pudo consultar ahora: el costo en pesos usa un valor aproximado de respaldo."
        return resultado

    def _pesos_tras_la_compra(self, simbolo, costo_c, tipo_nuevo=None):
        """Peso de cada posición en el portafolio antes y después de comprar por `costo_c` centavos de `simbolo` (nueva o ya tenida).
        Valúa con el mercado de ahora; si no se puede (demasiadas posiciones), con los precios guardados y lo dice."""
        try:
            cartera, en_vivo = self._api("/api/inversiones", {"moneda_base": "MXN", "en_vivo": "true"}), True
        except _ArgumentoInvalido:
            cartera, en_vivo = self._api("/api/inversiones", {"moneda_base": "MXN"}), False
        from finanzas_core import TIPOS_ACTIVO, pesos_tras_la_compra
        antes, tipo_de = {}, {}
        for p in cartera.get("posiciones", []):
            t = str(p["ticker"]).upper()
            antes[t] = antes.get(t, 0) + round(float(p["valor_actual"]) * 100)
            tipo_de[t] = p.get("tipo_activo") if p.get("tipo_activo") in TIPOS_ACTIVO else None
        r = pesos_tras_la_compra(antes, tipo_de, simbolo, costo_c, tipo_nuevo)
        sin_clasificar = r["sin_clasificar"]
        return {
            "valor_antes_mxn": r["valor_antes_centavos"] / 100, "valor_despues_mxn": r["valor_despues_centavos"] / 100,
            "valuado_con": "precios de mercado de ahora" if en_vivo else "precios guardados (pueden estar viejos)",
            "sin_cotizar": cartera.get("sin_cotizar", []) if en_vivo else [],
            "posiciones": r["posiciones"],
            "por_tipo": r["por_tipo"],
            "sin_clasificar": sin_clasificar,
            "nota": ("Los pesos por tipo salen del tipo de activo que la persona eligió en cada posición. " + (
                f"Sin tipo registrado: {', '.join(sin_clasificar)}. No inventes su tipo; dile que puede elegirlo en la app (Inversiones, editar posición) "
                "o decirte de qué tipo es la compra." if sin_clasificar else "Todas las posiciones están clasificadas.")),
        }

    @staticmethod
    def _origen(m):
        """De dónde viene un movimiento, para que se explique solo («¿por qué bajó mi saldo si no gasté?»)."""
        if m.get("apartado_id") is not None:
            if m.get("recurrente_id") is not None:
                return "aporte automático a una meta (de un gasto fijo)"
            return "depósito a una meta" if m["tipo"] == "gasto" else "retiro de una meta"
        if m.get("recurrente_id") is not None:
            return "ingreso fijo" if m["tipo"] == "ingreso" else "gasto fijo o cuota de una compra a meses"
        return "movimiento normal"

    def _buscar_movimientos(self, desde=None, hasta=None, tipo=None, categoria=None, texto=None, limite=20, incluir_metas=False):
        d, h = self._fecha(desde, "desde"), self._fecha(hasta, "hasta")
        if not isinstance(incluir_metas, bool):
            raise _ArgumentoInvalido("incluir_metas debe ser true o false.")
        if tipo is not None and tipo not in ("gasto", "ingreso"):
            raise _ArgumentoInvalido("tipo debe ser «gasto» o «ingreso».")
        if not isinstance(limite, int) or isinstance(limite, bool) or not 1 <= limite <= MAX_MOVIMIENTOS:
            raise _ArgumentoInvalido(f"limite debe ser un entero de 1 a {MAX_MOVIMIENTOS}.")
        for nombre, valor in (("texto", texto), ("categoria", categoria)):
            if valor is not None and (not isinstance(valor, str) or len(valor) > 100):
                raise _ArgumentoInvalido(f"{nombre} debe ser una cadena de hasta 100 caracteres.")
        encontrados = []
        for m in self._api("/api/transacciones"):
            fecha = date.fromisoformat(m["fecha"])
            if d and fecha < d or h and fecha > h:
                continue
            if m.get("apartado_id") is not None and not incluir_metas:
                continue
            if tipo and m["tipo"] != tipo:
                continue
            if categoria and (m.get("categoria") or "").lower() != categoria.lower():
                continue
            if texto and texto.lower() not in (m.get("descripcion") or "").lower():
                continue
            encontrados.append(m)
        suma_c = sum(round(m["monto"] * 100) for m in encontrados)
        return {"total_encontrados": len(encontrados), "suma": suma_c / 100,
                "movimientos": [{"id": m["id"], "fecha": m["fecha"], "tipo": m["tipo"], "monto": m["monto"],
                                 "descripcion": m.get("descripcion"), "categoria": m.get("categoria"), "origen": self._origen(m)}
                                for m in encontrados[:limite]]}

    # --- escrituras: solo crean una propuesta -----------------------------------------------------------------------
    @staticmethod
    def _monto(monto):
        if isinstance(monto, bool) or not isinstance(monto, (int, float)) or not 0 < monto <= 1e9:
            raise _ArgumentoInvalido("monto debe ser un número mayor que cero.")
        return round(float(monto), 2)

    @staticmethod
    def _por_nombre(lista, clave, nombre, que):
        if not isinstance(nombre, str) or not nombre.strip() or len(nombre) > 100:
            raise _ArgumentoInvalido(f"Indica el nombre de {que}.")
        buscado = nombre.strip().lower()
        coinciden = [x for x in lista if str(x.get(clave) or "").lower() == buscado]
        if len(coinciden) != 1:
            existentes = ", ".join(f"«{x.get(clave)}»" for x in lista[:30]) or "ninguno"
            raise _ArgumentoInvalido(f"No encuentro {que} «{nombre.strip()}» de forma única. Existen: {existentes}.")
        return coinciden[0]

    def _proponer(self, accion, metodo, ruta, cuerpo, resumen):
        try:
            p = self.propuestas.crear(self._user_id, accion, metodo, ruta, cuerpo, resumen)
        except LimiteDePropuestas as error:
            raise _ArgumentoInvalido(str(error))
        return {"propuesta_id": p.id, "resumen": p.resumen, "estado": "pendiente de confirmación", "aviso": AVISO_PROPUESTA}

    def _registrar_movimiento(self, tipo, monto, categoria, descripcion=None, fecha=None):
        from routers.movimientos import Transaccion
        if tipo not in ("gasto", "ingreso"):
            raise _ArgumentoInvalido("tipo debe ser «gasto» o «ingreso».")
        if descripcion is not None and (not isinstance(descripcion, str) or len(descripcion) > MAX_DESCRIPCION_PROPUESTA):
            # Lo que se confirma es lo que se ve: una descripción más larga que el resumen podía esconder texto dirigido al modelo, que luego volvía a leer
            raise _ArgumentoInvalido(f"descripcion debe ser una cadena de hasta {MAX_DESCRIPCION_PROPUESTA} caracteres.")
        dia = self._fecha(fecha, "fecha") or self._hoy()
        categorias = [c for c in self._api("/api/categorias") if c["tipo"] == tipo]
        cat = self._por_nombre(categorias, "nombre", categoria, f"la categoría de {tipo}s")
        cuerpo = {"fecha": dia.isoformat(), "monto": self._monto(monto), "tipo": tipo, "categoria_id": cat["id"], "descripcion": descripcion or None}
        try:
            Transaccion(**cuerpo)
        except ValidationError as error:
            raise _ArgumentoInvalido("El movimiento no es válido: " + "; ".join(str(e["msg"]) for e in error.errors()))
        resumen = (f"{'Gasto' if tipo == 'gasto' else 'Ingreso'} de ${cuerpo['monto']:,.2f} MXN en «{neutralizar(cat['nombre'])}», "
                   f"el {fecha_legible(dia)}" + (f": «{neutralizar(descripcion, MAX_DESCRIPCION_PROPUESTA)}»" if descripcion and neutralizar(descripcion, MAX_DESCRIPCION_PROPUESTA) else ""))
        return self._proponer("registrar_movimiento", "POST", "/api/transacciones", cuerpo, resumen)

    def _mover_a_meta(self, meta, accion, monto):
        from routers.apartados import MovimientoApartado
        if accion not in ("depositar", "retirar"):
            raise _ArgumentoInvalido("accion debe ser «depositar» o «retirar».")
        apartado = self._por_nombre(self._api("/api/apartados"), "nombre", meta, "la meta")
        cuerpo = {"monto": self._monto(monto), "accion": accion}
        MovimientoApartado(**cuerpo)   # mismo modelo que valida la ruta
        resumen = f"{'Depositar' if accion == 'depositar' else 'Retirar'} ${cuerpo['monto']:,.2f} MXN {'en' if accion == 'depositar' else 'de'} la meta «{neutralizar(apartado['nombre'])}»"
        return self._proponer("mover_a_meta", "POST", f"/api/apartados/{int(apartado['id'])}/movimiento", cuerpo, resumen)

    def _registrar_compra(self, ticker, cantidad, precio_por_titulo, modo, moneda=None, tipo_activo=None):
        """Prepara sumar una compra (o fijar la posición total) de un valor. El costo promedio nuevo lo calcula el core; aquí solo se arma el resumen con el
        antes y el después, para que la persona vea lo que se va a guardar. Un valor nuevo se comprueba contra el mercado: así un ticker mal leído no se registra."""
        from finanzas_core import MODOS_COMPRA, TIPOS_ACTIVO, posicion_tras_compra
        from routers.inversiones import CompraRegistrar
        if not isinstance(ticker, str) or not re.fullmatch(r"[A-Za-z0-9.\-^=]{1,15}", ticker.strip()):
            raise _ArgumentoInvalido("ticker debe ser un símbolo de bolsa, por ejemplo VUAAN.MX.")
        if modo not in MODOS_COMPRA:
            raise _ArgumentoInvalido("modo debe ser «compra» (lo que compró ahora) o «posicion_total» (la posición completa que muestra la casa de bolsa).")
        for nombre, valor in (("cantidad", cantidad), ("precio_por_titulo", precio_por_titulo)):
            if isinstance(valor, bool) or not isinstance(valor, (int, float)) or not 0 < valor <= 1e9:
                raise _ArgumentoInvalido(f"{nombre} debe ser un número mayor que cero.")
        if moneda is not None and (not isinstance(moneda, str) or moneda.upper() not in MONEDAS):
            raise _ArgumentoInvalido("moneda debe ser MXN, USD o EUR.")
        if tipo_activo is not None and tipo_activo not in TIPOS_ACTIVO:
            raise _ArgumentoInvalido("tipo_activo debe ser uno de: " + ", ".join(TIPOS_ACTIVO) + ".")
        simbolo = ticker.strip().upper()
        posiciones = self._api("/api/inversiones", {"moneda_base": "MXN"}).get("posiciones", [])
        actual = next((p for p in posiciones if str(p["ticker"]).upper() == simbolo), None)
        if actual is None:
            parecidas = [str(p["ticker"]) for p in posiciones if str(p["ticker"]).upper().split(".")[0] == simbolo.split(".")[0]]
            if parecidas:
                raise _ArgumentoInvalido(f"No tienes {simbolo}, pero sí {', '.join(neutralizar(x) for x in parecidas)}. Si es el mismo valor, vuelve a llamar con ese ticker exacto; "
                                         "si es otro, pregúntale a la persona.")
            try:
                cotizacion = self._api(f"/api/inversiones/cotizar/{simbolo}")
            except _ArgumentoInvalido:
                raise _ArgumentoInvalido(f"No encontré «{simbolo}» en el mercado. Revisa el ticker con la persona (en GBM los valores mexicanos llevan .MX).")
            moneda_mercado = str(cotizacion["moneda"]).upper()
            if moneda is not None and moneda.upper() != moneda_mercado:
                raise _ArgumentoInvalido(f"El mercado cotiza {simbolo} en {moneda_mercado}, no en {moneda.upper()}. Pregúntale a la persona en qué moneda está su precio; "
                                         "si es otra, que registre la posición desde la app.")
            moneda_posicion = moneda_mercado
        else:
            moneda_posicion = str(actual.get("moneda") or "USD").upper()
            if moneda is not None and moneda.upper() != moneda_posicion:
                raise _ArgumentoInvalido(f"{simbolo} está registrada en {moneda_posicion}, no en {moneda.upper()}. Dile a la persona que la edite en la app si la moneda es otra.")
        antes_cantidad = float(actual["cantidad"]) if actual else 0.0
        antes_promedio = float(actual["precio_promedio"]) if actual else 0.0
        try:
            despues = posicion_tras_compra(antes_cantidad, antes_promedio, cantidad, precio_por_titulo, modo)
        except ValueError as error:
            raise _ArgumentoInvalido(str(error))
        cuerpo = {"ticker": simbolo, "cantidad": float(cantidad), "precio": float(precio_por_titulo), "modo": modo, "moneda": moneda_posicion,
                  "cantidad_esperada": antes_cantidad if actual else None, "promedio_esperado": antes_promedio if actual else None}
        if tipo_activo and not (actual and actual.get("tipo_activo")):
            cuerpo["tipo_activo"] = tipo_activo
        try:
            CompraRegistrar(**cuerpo)
        except ValidationError as error:
            raise _ArgumentoInvalido("El registro no es válido: " + "; ".join(str(e["msg"]) for e in error.errors()))
        nombre = neutralizar(simbolo)
        # Todo lo que se va a guardar se ve completo: títulos con hasta 6 decimales (sin notación científica), precios con los decimales que se guardan y la moneda siempre
        titulos = lambda x: (f"{float(x):,.6f}".rstrip("0").rstrip(".")) or "0"
        dinero = lambda x: (lambda s: s if len(s.split(".")[1]) >= 2 else s + "0" * (2 - len(s.split(".")[1])))(f"{float(x):,.4f}".rstrip("0") if "." in f"{float(x):,.4f}" else f"{float(x):,.2f}")
        precio = f"${dinero(precio_por_titulo)} {moneda_posicion}"
        cambio = f"{titulos(despues['cantidad'])} títulos con costo promedio de ${dinero(despues['precio_promedio'])} {moneda_posicion}"
        if actual is None:
            etiqueta = TIPOS_ACTIVO.get(cuerpo.get("tipo_activo"), "sin clasificar")
            resumen = f"Agregar {nombre} como posición nueva ({etiqueta}): {cambio}"
        elif modo == "compra":
            resumen = (f"Sumar la compra de {titulos(cantidad)} títulos de {nombre} a {precio}: pasarías de {titulos(antes_cantidad)} títulos y costo promedio "
                       f"${dinero(antes_promedio)} {moneda_posicion} a {cambio}")
        else:
            resumen = f"Dejar {nombre} en {cambio} (hoy: {titulos(antes_cantidad)} títulos, costo promedio ${dinero(antes_promedio)} {moneda_posicion})"
        if actual is not None and cuerpo.get("tipo_activo"):
            resumen += f", y la clasifica como {TIPOS_ACTIVO[cuerpo['tipo_activo']]}"   # la ruta guarda el tipo de una posición que estaba sin clasificar: se dice
        return self._proponer("registrar_compra", "POST", "/api/inversiones/registrar-compra", cuerpo, resumen + ". No mueve tu efectivo.")

    def _saltar_fijo(self, fijo):
        activos = [r for r in self._api("/api/recurrentes") if r.get("activo")]
        rec = self._por_nombre(activos, "descripcion", fijo, "el fijo")
        resumen = f"Saltar el próximo cobro de «{neutralizar(rec['descripcion'])}»"
        return self._proponer("saltar_fijo", "POST", f"/api/recurrentes/{int(rec['id'])}/saltar", {"contabilizar_cuota": False}, resumen)


class _ArgumentoInvalido(Exception):
    pass
