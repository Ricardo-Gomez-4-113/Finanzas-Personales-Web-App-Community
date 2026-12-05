/**
 * static/js/main.js - Punto de entrada: compone los módulos, escucha eventos globales y arranca la app.
 */

import { cerrarModalCrearUsuario, cerrarModalEditarUsuario } from './admin.js';
import { cargarApartados, cerrarModalCrearApartado } from './apartados.js';
import { cerrarModalRecuperarPassword, cerrarSesionLimpia, establecerSesionActiva, mostrarVistaLanding, mostrarVistaLogin, verificarSesionInicial } from './auth.js';
import { apiFetch, conTituloPrivado, desdeMXN, escapeHTML, estado, etiquetaPeriodo, fmt, leerJson, montoHTML, montoMxnHTML, toast, falloDeCarga, cargarTiposCambio } from './core.js';
import { actualizarGrafica, actualizarGraficaCategorias, renderPeriodo } from './dashboard.js';
import { renderCintaPeriodos } from './cinta_periodos.js';
import { cargarInversiones, cerrarModalEditarInversion, cerrarModalNuevaPosicion, inicializarBuscadorTickers } from './inversiones.js';
import { cargarRecurrentes, cerrarModalNuevoFijo } from './recurrentes.js?v=f80cbe45ae';
import { cargarCategorias, cerrarModalEditarTransaccion, cerrarModalNuevoMovimiento, renderTablaMovimientos } from './movimientos.js';
import { cerrarModalLegal, cerrarSidebarMobile, cerrarUserDropdown, inicializarAccesibilidadModales, inicializarEstadoSidebar, inicializarMenuUsuario, inicializarTabs } from './ui.js';
import { inicializarCalculadoraRF } from './calculadora_rf.js';
import { cargarPresupuesto, cerrarModalTarjetaPresupuesto, inicializarPresupuesto } from './presupuesto.js?v=f80cbe45ae';
import './respaldo.js'; // registra handlers de Excel y respaldo en window
import './comentarios.js'; // registra el envío de comentarios en window
import './asistente_web.js'; // la burbuja del asistente (se monta sola con la sesión)
import './notificaciones.js'; // la campana de avisos (se monta sola con la sesión)
import './asistente_telegram.js'; // registra la vinculación del asistente de Telegram en window
import { activarAccionesDelegadas } from './acciones.js';
import { inicializarDiagnostico } from './diagnostico.js';

activarAccionesDelegadas();
document.getElementById('btn-inicio-vacio')?.addEventListener('click', () => document.querySelector('[data-tab="tab-movimientos"]')?.click());


async function cargarMovimientos() {
    try {
        const resTrans = await apiFetch('/api/transacciones');
        const dataTrans = await leerJson(resTrans, 'No se pudieron cargar los movimientos.');
        estado.cache.transacciones = {};
        dataTrans.forEach(t => { estado.cache.transacciones[t.id] = t; });
        estado.cache.listaTransacciones = dataTrans;
        // Los cancelados no cuentan en ningún saldo: se piden aparte y solo se muestran en la tabla
        try {
            const resCanceladas = await apiFetch('/api/transacciones/canceladas');
            estado.cache.listaCanceladas = resCanceladas.ok ? await resCanceladas.json() : [];
        } catch (_) {
            estado.cache.listaCanceladas = [];
        }
        document.getElementById('inicio-vacio')?.classList.toggle('hidden', dataTrans.length > 0);
        renderTablaMovimientos();
    } catch (error) {
        falloDeCarga(error, 'cargar los movimientos');
    }
}

async function cargarGraficaCategorias() {
    const res = await apiFetch(`/api/gastos-por-categoria?moneda_base=${encodeURIComponent(estado.monedaGlobal)}`);
    actualizarGraficaCategorias(await leerJson(res, 'No se pudieron cargar los gastos por categoría.'));
}

// Cada recarga lleva su número: la respuesta lenta de una carga anterior (otra moneda, otra cuenta) no pinta encima de la actual.
let generacionCarga = 0;

async function cargarResumen(gen) {
        const resResumen = await apiFetch(`/api/resumen?moneda_base=${encodeURIComponent(estado.monedaGlobal)}`);
        const dataResumen = await leerJson(resResumen, 'No se pudo cargar el resumen.');
        if (gen !== generacionCarga) return;
        const setHTML = (id, html) => { const el = document.getElementById(id); if (el) el.innerHTML = html; };

        if (document.getElementById('lbl-dash-patrimonio')) {
            setHTML('lbl-dash-patrimonio', montoHTML(dataResumen.patrimonio_neto));
            setHTML('lbl-dash-apartados', montoHTML(dataResumen.apartados));
            setHTML('lbl-dash-inversiones', montoHTML(dataResumen.inversiones));
            // La moneda va una vez, en la etiqueta del bloque
            const etiquetaPatrimonio = document.querySelector('.networth-header small');
            if (etiquetaPatrimonio) etiquetaPatrimonio.textContent = `Patrimonio en ${estado.monedaGlobal} (metas e inversiones)`;

            // Tira de Distribución de Patrimonio (Metas vs Inversiones)
            const vAp = Math.max(0, Number(dataResumen.apartados) || 0);
            const vInv = Math.max(0, Number(dataResumen.inversiones) || 0);
            const totalPat = vAp + vInv;
            const segmentos = [
                ['alloc-bar-apartados', vAp, 'Metas/Apartados'],
                ['alloc-bar-inversiones', vInv, 'Inversiones'],
            ];
            segmentos.forEach(([id, valor, nombre]) => {
                const bar = document.getElementById(id);
                if (!bar) return;
                const pct = totalPat > 0 ? ((valor / totalPat) * 100).toFixed(1) : '0.0';
                bar.style.width = `${pct}%`;
                conTituloPrivado(bar, `${nombre}: ${pct}%`, `${nombre}: ${pct}% (${fmt(valor)})`);
            });
        }

        renderPeriodo(dataResumen.periodo);

        // La lista de movimientos se acota al periodo en curso, el mismo corte que las tarjetas del resumen
        const periodosResumen = dataResumen.periodos || [];
        const periodoActual = periodosResumen.find(p => p.en_curso) || periodosResumen[0];
        estado.cache.ventana = periodoActual ? { inicio: periodoActual.inicio, fin: periodoActual.fin } : null;
        renderTablaMovimientos();

        if (document.getElementById('lbl-apartados-total-acum')) {
            document.getElementById('lbl-apartados-total-acum').innerHTML = `${montoHTML(dataResumen.apartados)}`;
        }

}

async function cargarCinta(gen) {
        const resCinta = await apiFetch('/api/recurrentes/periodos?n=4');
        const dataCinta = await leerJson(resCinta, 'No se pudo cargar la cinta de periodos.');
        if (gen !== generacionCarga) return;
        renderCintaPeriodos(document.getElementById('cinta-periodos'), dataCinta.periodos);

}

async function cargarHistorial(gen) {
        const resHistorial = await apiFetch('/api/historial-periodos');
        const historial = await leerJson(resHistorial, 'No se pudo cargar el historial.');
        if (gen !== generacionCarga) return;
        const por = historial.granularidad;   // «mes», «quincena» o «semana»
        document.getElementById('titulo-grafica-periodos').textContent = `Ingresos y gastos por ${por}`;
        document.getElementById('titulo-historial-periodos').textContent = `Historial por ${por}`;

        const contenedorHistorial = document.getElementById('lista-historial-periodos');
        if (contenedorHistorial) {
            contenedorHistorial.innerHTML = '';
            if (historial.periodos.length === 0) {
                contenedorHistorial.innerHTML = '<p class="monthly-vacio">Sin registros aún.</p>';
            } else {
                historial.periodos.forEach(p => {
                    const div = document.createElement('div');
                    div.className = 'monthly-card';
                    div.innerHTML = `
                        <div><strong>${escapeHTML(etiquetaPeriodo(p))}</strong>${p.en_curso ? ' <span class="texto-tenue texto-xs">en curso</span>' : ''}</div>
                        <div class="monthly-info">
                            <span class="monthly-ingreso${Number(p.ingresos) ? '' : ' es-cero'}">+${montoMxnHTML(p.ingresos)}</span>
                            <span class="monthly-gasto${Number(p.gastos) ? '' : ' es-cero'}">−${montoMxnHTML(p.gastos)}</span>
                        </div>
                    `;
                    contenedorHistorial.appendChild(div);
                });
            }
        }

        actualizarGrafica(historial.periodos.slice(0, 12).reverse().map(p => ({ ...p, ingresos: desdeMXN(p.ingresos), gastos: desdeMXN(p.gastos) })));

}

// Cada bloque se carga por separado: si uno falla se avisa de cuál y los demás se pintan igual. Antes un solo fallo dejaba
// el resto de la pantalla con cifras viejas, y un resumen con error se veía como «$0.00».
export async function cargarDatos() {
    const gen = ++generacionCarga;
    const fallos = [];
    const registrar = (resultado) => {
        if (resultado.status === 'rejected' && gen === generacionCarga) {
            fallos.push(resultado.reason);
            console.error("Error al actualizar datos:", resultado.reason);
        }
    };
    // El tipo de cambio se refresca cada 5 minutos: antes se pedía una sola vez al abrir la sesión y, si Yahoo estaba caído entonces, las listas se convertían
    // con el valor de respaldo toda la sesión mientras las tarjetas del Resumen ya traían la tasa real
    if (!estado.tasasConsultadasEn || Date.now() - estado.tasasConsultadasEn > 5 * 60 * 1000) await cargarTiposCambio();
    // El resumen va primero: fija la ventana del periodo que usa la lista de movimientos
    registrar((await Promise.allSettled([cargarResumen(gen)]))[0]);
    (await Promise.allSettled([
        cargarCinta(gen),
        cargarHistorial(gen),
        cargarMovimientos(),
        cargarCategorias(),
        cargarRecurrentes(),
        cargarGraficaCategorias(),
        cargarApartados(),
        cargarInversiones(),
        cargarPresupuesto(),
    ])).forEach(registrar);
    const http = fallos.filter(e => e && e.esHttp);
    if (http.length) {
        toast(http.length === 1 ? http[0].message : `${http[0].message} (y ${http.length - 1} más)`, 'error');
    } else if (fallos.length) {
        toast('No se pudieron cargar algunos datos. Recarga la página.', 'error');
    }
}


window.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') {
        cerrarModalNuevaPosicion();
        cerrarModalNuevoFijo();
        cerrarModalNuevoMovimiento();
        cerrarModalEditarInversion();
        cerrarModalEditarTransaccion();
        cerrarModalCrearUsuario();
        cerrarModalEditarUsuario();
        cerrarModalCrearApartado();
        cerrarModalRecuperarPassword();
        cerrarModalLegal();
        cerrarModalTarjetaPresupuesto();
        // Los demás modales (eliminar usuario, editar fijo, exportar presupuesto, saltar compra a meses, comentarios, Telegram...) no
        // estaban en la lista: se cierran con su propio botón ×, así cada uno limpia lo suyo (el QR de vinculación, la contraseña escrita)
        const abierto = [...document.querySelectorAll('.modal-overlay[role="dialog"]:not(.hidden):not(#modal-confirmar)')].pop();
        abierto?.querySelector('.btn-modal-close')?.click();
    }
});


// Cierre al hacer clic afuera de los menús emergentes
document.addEventListener('click', (e) => {
    const menu = document.getElementById('user-dropdown-menu');
    const trigger = document.getElementById('btn-user-menu-trigger');
    if (menu && !menu.classList.contains('hidden')) {
        if (!menu.contains(e.target) && (!trigger || !trigger.contains(e.target))) {
            cerrarUserDropdown();
        }
    }
});


// Cierre al presionar la tecla Escape
document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') {
        cerrarUserDropdown();
        cerrarSidebarMobile();
    }
});


// Navegación en el historial del navegador (Atrás / Adelante)
window.addEventListener('popstate', () => {
    const token = localStorage.getItem('jwt_token');
    const hash = window.location.hash.toLowerCase();
    const pathname = window.location.pathname.toLowerCase();

    if (hash === '#app' || pathname === '/app') {
        if (token && estado.usuarioActual) {
            establecerSesionActiva(estado.usuarioActual, token);
        } else {
            mostrarVistaLogin("Por favor inicia sesión para acceder al panel.");
        }
    } else if (hash === '#login' || pathname === '/login') {
        mostrarVistaLogin();
    } else {
        // Secciones de presentación / Landing Page (#capacidades, #plataforma, #como-funciona, etc.)
        mostrarVistaLanding();
        if (hash && hash !== '#' && hash !== '#inicio') {
            const target = document.querySelector(hash);
            if (target) {
                target.scrollIntoView({ behavior: 'smooth' });
            }
        }
    }
});


// =============================================================================
// 14. ARRANQUE DE LA APLICACIÓN
// =============================================================================
document.addEventListener('sesion-expirada', (e) => cerrarSesionLimpia(e.detail));

inicializarDiagnostico();
inicializarTabs();
inicializarMenuUsuario();
inicializarAccesibilidadModales();

inicializarEstadoSidebar();

inicializarBuscadorTickers();
inicializarCalculadoraRF();
inicializarPresupuesto();

verificarSesionInicial();

document.addEventListener('recargar', cargarDatos);
document.addEventListener('activar-presupuesto', cargarPresupuesto);
document.addEventListener('activar-recurrentes', () => cargarRecurrentes());
