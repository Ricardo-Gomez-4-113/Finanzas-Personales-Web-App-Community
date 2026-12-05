/**
 * core.js - Estado compartido, cliente HTTP y helpers base del frontend.
 * Solo depende de diagnostico.js, que no importa nada (evita imports circulares).
 */

import { reportarFallo } from './diagnostico.js';

// =============================================================================
// 1. ESTADO COMPARTIDO DE LA APLICACIÓN
// =============================================================================

export const estado = {
    usuarioActual: null,
    generacionSesion: 0,  // sube al cerrar o abrir una sesión: una respuesta tardía de otra sesión no cuenta para esta
    monedaGlobal: localStorage.getItem('moneda_global') || 'MXN',
    tasasCambio: { USD: 1.0 },   // las cotiza el servidor (/api/tipo-cambio); sin ellas no se inventa un valor
    tasasEnRespaldo: [],         // monedas cuya tasa no es una cotización real
    factoresMXN: null,   // lo que vale 1 MXN en cada moneda; lo calcula el servidor (/api/tipo-cambio)
    graficas: { barras: null, dona: null },
    debounceTimerBuscar: null,
    cache: { transacciones: {}, listaTransacciones: [], listaCanceladas: [], categorias: [], inversiones: {}, usuarios: {}, ventana: null }
};
if (!['MXN', 'USD', 'EUR'].includes(estado.monedaGlobal)) estado.monedaGlobal = 'MXN';



export function escapeHTML(str) {
    if (str === null || str === undefined) return '';
    return String(str)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#39;');
}

export function formatErrorDetail(detail, fallback = "Ocurrió un error inesperado.") {
    if (!detail) return fallback;
    if (typeof detail === 'string') return detail;
    if (Array.isArray(detail)) {
        return detail.map(d => (d && d.msg) ? `${d.msg}` : JSON.stringify(d)).join('\n');
    }
    if (typeof detail === 'object') {
        return detail.msg || detail.message || JSON.stringify(detail);
    }
    return String(detail);
}

// =============================================================================
// 2. CLIENTE HTTP INTERCEPTOR (apiFetch)
// =============================================================================

/**
 * Cliente HTTP centralizado que intercepta todas las peticiones hacia la API:
 * 1. Inyecta la cabecera 'Authorization: Bearer <token>' automáticamente.
 * 2. Si el servidor responde 401, o 403 por cuenta desactivada o suspendida, purga la sesión
 *    y redirige de inmediato a la pantalla de login.
 * 3. Si no hay conexión, avisa con un toast y propaga el error.
 */
export async function apiFetch(url, options = {}) {
    const token = localStorage.getItem('jwt_token');
    const headers = options.headers ? { ...options.headers } : {};

    if (token) {
        headers['Authorization'] = `Bearer ${token}`;
    }

    const generacion = estado.generacionSesion;
    let response;
    try {
        response = await fetch(url, { ...options, headers });
    } catch (error) {
        toast('Sin conexión con el servidor. Revisa tu red e inténtalo de nuevo.', 'error');
        throw error;
    }

    // Un 5xx es un fallo del servidor: se reporta con el id de la petición para cruzarlo con el registro
    if (response.status >= 500) {
        const ruta = url.split('?')[0];
        reportarFallo('api', `${response.status} ${(options.method || 'GET').toUpperCase()} ${ruta}`, { id_peticion: response.headers.get('X-Request-Id') || undefined });
    }

    // Un 401 es sesión vencida. Un 403 solo cierra sesión si la cuenta está desactivada o suspendida;
    // en otros casos (p. ej. una ruta solo de administradores) el llamador muestra el motivo.
    // El aviso de sesión vencida solo se emite si esta pestaña sigue con la sesión que lanzó la petición. Si ya cerró la
    // sesión (usuarioActual nulo) o abrió otra distinta, el 401 es de una carga que quedó en vuelo y no hay nada que
    // vencer; si el token lo borró otra pestaña, aquí usuarioActual sigue puesto y la generación es la misma: sí avisa.
    // En todos los casos la petición falla con «No autorizado», como siempre, para que ningún llamador lea un cuerpo vacío.
    if (response.status === 401 || (response.status === 403 && await cuentaInactiva(response))) {
        if (!url.includes('/auth/login')) {
            if (estado.usuarioActual && generacion === estado.generacionSesion) {
                document.dispatchEvent(new CustomEvent('sesion-expirada', { detail: "Tu sesión ha expirado o tu cuenta ha sido suspendida." }));
            }
            throw new Error("No autorizado");
        }
    }

    return response;
}

/**
 * Devuelve el JSON de una respuesta correcta. Si la respuesta es de error, lanza un Error con el
 * motivo que dio el servidor (o `mensaje`) y marca `esHttp` para que el llamador pueda avisar.
 */
export async function leerJson(res, mensaje) {
    if (!res.ok) {
        const cuerpo = await res.json().catch(() => ({}));
        const error = new Error(formatErrorDetail(cuerpo.detail, mensaje));
        error.esHttp = true;
        throw error;
    }
    return res.json();
}

async function cuentaInactiva(response) {
    const cuerpo = await response.clone().json().catch(() => ({}));
    return /desactivada|suspendida|cancelada/i.test(cuerpo.detail || '');
}

// =============================================================================
// 4. HELPERS BASE
// =============================================================================

export function fmt(valor, moneda = estado.monedaGlobal) {
    const texto = new Intl.NumberFormat('es-MX', { style: 'currency', currency: moneda, currencyDisplay: 'narrowSymbol' }).format(Number(valor) || 0);
    // El peso y el dólar comparten «$»: los dólares se rotulan US$ para no confundirlos con pesos
    return moneda === 'USD' ? texto.replace('$', 'US$') : texto;
}

/** «2026-10» como «oct 2026». Si no es un mes válido, devuelve el texto tal cual. */
export function etiquetaMes(mes) {
    const [anio, numMes] = String(mes).split('-').map(Number);
    if (!anio || !numMes) return String(mes);
    return new Intl.DateTimeFormat('es-MX', { month: 'short', year: 'numeric', timeZone: 'UTC' })
        .format(new Date(Date.UTC(anio, numMes - 1, 1))).replace('.', '');
}

/** Etiqueta de un periodo: «oct 2026» si es un mes calendario completo; si no, «15 oct – 30 oct» (con año si cruza uno). */
export function etiquetaPeriodo({ inicio, fin }) {
    const [anioIni, mesIni, diaIni] = inicio.split('-').map(Number);
    const [anioFin, mesFin, diaFin] = fin.split('-').map(Number);
    if (diaIni === 1 && anioIni === anioFin && mesIni === mesFin && diaFin === new Date(Date.UTC(anioFin, mesFin, 0)).getUTCDate()) {
        return etiquetaMes(inicio.slice(0, 7));
    }
    const corta = (iso, conAnio) => new Intl.DateTimeFormat('es-MX', { day: 'numeric', month: 'short', ...(conAnio ? { year: 'numeric' } : {}), timeZone: 'UTC' })
        .format(new Date(`${iso}T00:00:00Z`)).replace(/\./g, '');
    const cruzaAnio = anioIni !== anioFin;
    return `${corta(inicio, cruzaAnio)} – ${corta(fin, cruzaAnio)}`;
}

// Un `title` con importes revela lo que el modo privacidad oculta. Cada elemento guarda su texto sin importes
// (data-titulo) y con ellos (data-titulo-monto), y el `title` sigue al modo vigente.
function aplicarTituloPrivado(el) {
    el.title = document.body.classList.contains('privacy-mode') ? el.dataset.titulo : el.dataset.tituloMonto;
}

export function conTituloPrivado(el, sinMonto, conMonto) {
    el.dataset.titulo = sinMonto;
    el.dataset.tituloMonto = conMonto;
    aplicarTituloPrivado(el);
}

export function sincronizarTitulosPrivados() {
    document.querySelectorAll('[data-titulo-monto]').forEach(aplicarTituloPrivado);
}

// Los elementos que se pintan con innerHTML traen sus data-*: aquí se les pone el `title` al aparecer
new MutationObserver(cambios => {
    for (const { addedNodes } of cambios) {
        for (const nodo of addedNodes) {
            if (nodo.nodeType !== 1) continue;
            if (nodo.dataset?.tituloMonto !== undefined) aplicarTituloPrivado(nodo);
            nodo.querySelectorAll?.('[data-titulo-monto]').forEach(aplicarTituloPrivado);
        }
    }
}).observe(document.body, { childList: true, subtree: true });

// Cifra sensible: el modo privacidad la desenfoca (regla .dato-sensible). Solo para innerHTML con datos numéricos.
export function montoHTML(valor, moneda = estado.monedaGlobal) {
    return `<span class="dato-sensible">${fmt(valor, moneda)}</span>`;
}

// Los movimientos, apartados, fijos y presupuesto se guardan en MXN. Para mostrarlos en la moneda base se
// multiplican por el factor que calcula el servidor. Sin factor (aún no llegó o falló), se muestran como MXN
// con su símbolo, nunca con el de otra moneda.
function factorMXN() {
    if (estado.monedaGlobal === 'MXN') return 1;
    return (estado.factoresMXN && estado.factoresMXN[estado.monedaGlobal]) || null;
}

export const monedaDeMonto = () => (factorMXN() ? estado.monedaGlobal : 'MXN');

export function desdeMXN(valor) {
    return (Number(valor) || 0) * (factorMXN() || 1);
}

export const fmtMXN = (valor) => fmt(desdeMXN(valor), monedaDeMonto());

export const montoMxnHTML = (valor) => montoHTML(desdeMXN(valor), monedaDeMonto());

export function toast(msg, tipo = 'ok') {
    const raiz = document.getElementById('toast-root') || document.body;
    const el = document.createElement('div');
    el.className = `toast toast-${tipo}`;
    el.textContent = msg;
    raiz.appendChild(el);
    setTimeout(() => el.remove(), 3500);
}

// Formularios en modal: abrir con el foco en un campo, cerrar, y un aviso dentro del propio modal
// (un toast quedaría detrás del velo; el aviso se anuncia con role="alert").
export function abrirModalFormulario(id, idCampo) {
    const modal = document.getElementById(id);
    if (!modal) return;
    modal.classList.remove('hidden');
    setTimeout(() => {
        const campo = idCampo && document.getElementById(idCampo);
        if (campo) campo.focus();
    }, 50);
}

export function cerrarModalFormulario(id) {
    const modal = document.getElementById(id);
    if (modal) modal.classList.add('hidden');
}

export function avisoFormulario(id, texto = '', tipo = 'error') {
    const el = document.getElementById(id);
    if (!el) return;
    el.classList.remove('msg-ok', 'msg-error');
    if (texto) el.classList.add(tipo === 'ok' ? 'msg-ok' : 'msg-error');
    el.textContent = texto;
}

export const colorVar = (nombre) => getComputedStyle(document.documentElement).getPropertyValue(nombre).trim();

export const recargar = () => document.dispatchEvent(new Event('recargar'));

// =============================================================================
// 5. MONEDA Y TIPOS DE CAMBIO
// =============================================================================


// =============================================================================
// 7. INVERSIONES & ASSET ALLOCATION
// =============================================================================

/** Manejo común de un fallo al cargar una pantalla. Un error HTTP ya trae su mensaje para la persona; cualquier otro (un dato que no se pudo pintar) se
 *  reportaba solo a la consola y la pantalla se quedaba en «$0.00» sin aviso: se informa al servidor y se vuelve a lanzar para que `cargarDatos` avise. */
export function falloDeCarga(error, que) {
    console.error(`Error al ${que}:`, error);
    if (error && error.esHttp) {
        toast(error.message, 'error');
        return;
    }
    reportarFallo('js', `${que}: ${(error && error.name) || 'Error'}`);
    throw error;
}


export async function cargarTiposCambio() {
    try {
        const res = await apiFetch('/api/tipo-cambio');
        if (res.ok) {
            const data = await res.json();
            estado.tasasCambio = data.tasas || estado.tasasCambio;
            estado.tasasEnRespaldo = data.en_respaldo || [];
            estado.tasasActualizadoEn = data.actualizado_en || null;   // cuándo llegó una cotización real (null: solo respaldo)
            estado.tasasConsultadasEn = Date.now();
            const primeraVez = !estado.factoresMXN;
            estado.factoresMXN = data.factores_desde_mxn || estado.factoresMXN;
            actualizarIndicadorTasa();
            // Lo que se pintó antes de tener el factor salió en MXN: una vez, y solo si la base es otra moneda
            if (primeraVez && estado.factoresMXN && estado.monedaGlobal !== 'MXN') recargar();
        }
    } catch (e) {
        console.warn("No se pudo obtener tipo de cambio:", e);
    }
}


export function actualizarIndicadorTasa() {
    const selectGlobal = document.getElementById('select-moneda-global');
    if (selectGlobal) selectGlobal.value = estado.monedaGlobal;

    // Se avisa si la tasa mostrada o la de la moneda base no es una cotización real
    const aprox = estado.tasasEnRespaldo.includes('MXN') || estado.tasasEnRespaldo.includes(estado.monedaGlobal);
    const texto = estado.tasasCambio.MXN
        ? `1 USD ≈ ${fmt(estado.tasasCambio.MXN, 'MXN')} MXN${aprox ? ' (aprox.)' : ''}`
        : '1 USD ≈ — MXN';
    const cuando = estado.tasasActualizadoEn ? ` Cotizado el ${estado.tasasActualizadoEn.slice(0, 16).replace(' ', ' a las ')}.` : '';
    const aviso = aprox ? 'No se pudo cotizar el tipo de cambio: se usa un valor aproximado de respaldo' : (cuando.trim());
    for (const id of ['badge-tasa-global', 'badge-tasa-inversiones']) {
        const badge = document.getElementById(id);
        if (!badge) continue;
        badge.textContent = texto;
        badge.title = aviso;
    }

    document.querySelectorAll('.lbl-moneda-base').forEach(el => {
        el.textContent = estado.monedaGlobal;
    });
}


export function cambiarMonedaGlobal(nuevaMoneda) {
    estado.monedaGlobal = nuevaMoneda;
    localStorage.setItem('moneda_global', nuevaMoneda);
    actualizarIndicadorTasa();
    recargar();
}

Object.assign(window, {
    cambiarMonedaGlobal,
    cambiarMonedaInversiones: cambiarMonedaGlobal
});
