/**
 * static/js/dashboard.js - Gráfica mensual del dashboard.
 */

import { colorVar, conTituloPrivado, escapeHTML, estado, etiquetaPeriodo, fmt, monedaDeMonto, montoHTML } from './core.js';


// Colores y tipografía de las gráficas salen de tokens.css para seguir el tema activo.
function estiloGraficas() {
    return {
        texto: colorVar('--chart-text'),
        rejilla: colorVar('--chart-grid'),
        ingreso: colorVar('--chart-ingreso'),
        gasto: colorVar('--chart-gasto'),
        fondo: colorVar('--panel-bg'),
        categorias: [1, 2, 3, 4, 5, 6, 7, 8].map(i => colorVar(`--cat-${i}`)),
        fuente: { family: getComputedStyle(document.body).fontFamily, size: 12 },
    };
}

// Últimos datos dibujados: permiten repintar al cambiar de tema sin volver a pedirlos.
let ultimoMensual = null;
let ultimasCategorias = null;
document.addEventListener('sesion-cerrada', () => { ultimoMensual = null; ultimasCategorias = null; });   // sin restos de la cuenta anterior

export function repintarGraficas() {
    ['barras', 'categorias'].forEach(k => {
        if (estado.graficas[k]) { estado.graficas[k].destroy(); estado.graficas[k] = null; }
    });
    if (ultimoMensual) actualizarGrafica(ultimoMensual);
    if (ultimasCategorias) actualizarGraficaCategorias(ultimasCategorias);
}

/** Barras de ingresos y gastos por periodo, del más antiguo al más reciente. */
// Un periodo de quincena o semana va en dos líneas («15 ago» / «30 ago») para que no se inclinen los rótulos
const diaMes = (iso, conAnio) => new Intl.DateTimeFormat('es-MX', { day: 'numeric', month: 'short', ...(conAnio ? { year: 'numeric' } : {}), timeZone: 'UTC' })
    .format(new Date(`${iso}T00:00:00Z`)).replace(/\./g, '');
const etiquetaEnDosLineas = p => {
    if (!etiquetaPeriodo(p).includes(' – ')) return etiquetaPeriodo(p);
    const cruzaAnio = p.inicio.slice(0, 4) !== p.fin.slice(0, 4);
    return [diaMes(p.inicio, cruzaAnio), diaMes(p.fin, cruzaAnio)];
};

export function actualizarGrafica(dataMensual) {
    ultimoMensual = dataMensual;
    const canvas = document.getElementById('graficaFinanzas');
    if (!canvas) return;
    const e = estiloGraficas();
    const meses = dataMensual.map(etiquetaEnDosLineas);
    const ingresos = dataMensual.map(m => m.ingresos);
    const gastos = dataMensual.map(m => m.gastos);

    // Sin movimientos no hay nada que graficar: unos ejes en $0 con barras invisibles se leen como un error, mejor decirlo
    const vacio = document.getElementById('finanzas-sin-datos');
    const sinDatos = ![...ingresos, ...gastos].some(v => Math.abs(v) > 0);
    if (vacio) vacio.classList.toggle('hidden', !sinDatos);
    canvas.classList.toggle('hidden', sinDatos);
    if (sinDatos) {
        if (estado.graficas.barras) {
            estado.graficas.barras.destroy();
            estado.graficas.barras = null;
        }
        return;
    }

    if (estado.graficas.barras) {
        estado.graficas.barras.data.labels = meses;
        estado.graficas.barras.data.datasets[0].data = ingresos;
        estado.graficas.barras.data.datasets[1].data = gastos;
        estado.graficas.barras.update();
        return;
    }
    const serie = (label, data, color) => ({
        label, data,
        backgroundColor: color + 'D9',
        hoverBackgroundColor: color,
        borderWidth: 0,
        borderRadius: 4,
        borderSkipped: 'bottom',
        maxBarThickness: 22,
        categoryPercentage: 0.62,
        barPercentage: 0.82,
    });
    estado.graficas.barras = new Chart(canvas.getContext('2d'), {
        type: 'bar',
        data: { labels: meses, datasets: [serie('Ingresos', ingresos, e.ingreso), serie('Gastos', gastos, e.gasto)] },
        options: {
            responsive: true,
            maintainAspectRatio: false,
            scales: {
                x: { ticks: { color: e.texto, font: e.fuente, maxRotation: 0, autoSkip: false }, grid: { display: false }, border: { color: e.rejilla } },
                y: {
                    beginAtZero: true,
                    ticks: { color: e.texto, font: e.fuente, maxTicksLimit: 5, callback: v => fmt(v, monedaDeMonto()).replace(/\.00$/, '') },
                    grid: { color: e.rejilla }, border: { display: false },
                },
            },
            plugins: {
                legend: { position: 'top', align: 'start', labels: { color: e.texto, font: e.fuente, boxWidth: 10, boxHeight: 10, useBorderRadius: true, borderRadius: 2 } },
                tooltip: { callbacks: { label: ctx => `${ctx.dataset.label}: ${fmt(ctx.parsed.y, monedaDeMonto())}` } },
            },
        },
    });
}


// =============================================================================
// 5.3 GASTO POR CATEGORÍA (dona) Y PRÓXIMOS MOVIMIENTOS
// =============================================================================

export function actualizarGraficaCategorias(data) {
    ultimasCategorias = data;
    const canvas = document.getElementById('graficaCategorias');
    const vacio = document.getElementById('categorias-sin-datos');
    if (!canvas) return;
    const cats = (data && data.categorias) || [];
    if (cats.length === 0) {
        if (vacio) vacio.classList.remove('hidden');
        canvas.classList.add('hidden');
        if (estado.graficas.categorias) {
            estado.graficas.categorias.destroy();
            estado.graficas.categorias = null;
        }
        return;
    }
    if (vacio) vacio.classList.add('hidden');
    canvas.classList.remove('hidden');

    const e = estiloGraficas();
    const labels = cats.map(c => c.categoria);
    const valores = cats.map(c => c.total);
    const colores = labels.map((_, i) => e.categorias[i % e.categorias.length]);

    if (estado.graficas.categorias) {
        estado.graficas.categorias.data.labels = labels;
        estado.graficas.categorias.data.datasets[0].data = valores;
        estado.graficas.categorias.data.datasets[0].backgroundColor = colores;
        estado.graficas.categorias.update();
        return;
    }
    estado.graficas.categorias = new Chart(canvas.getContext('2d'), {
        type: 'doughnut',
        data: { labels, datasets: [{ data: valores, backgroundColor: colores, borderWidth: 2, borderColor: e.fondo, hoverOffset: 4 }] },
        options: {
            responsive: true,
            maintainAspectRatio: false,
            cutout: '68%',
            plugins: {
                legend: { position: 'right', labels: { color: e.texto, font: e.fuente, boxWidth: 10, boxHeight: 10, padding: 12 } },
                tooltip: { callbacks: { label: ctx => `${ctx.label}: ${fmt(ctx.parsed)}` } },
            },
        },
    });
}


// =============================================================================
// 5.4 PERIODO DE COBRO EN CURSO (línea de tiempo del Resumen)
// =============================================================================

export const fechaCorta = iso => new Intl.DateTimeFormat('es-MX', { day: 'numeric', month: 'short', timeZone: 'UTC' })
    .format(new Date(`${iso}T00:00:00Z`)).replace('.', '');
const fechaLarga = iso => new Intl.DateTimeFormat('es-MX', { day: 'numeric', month: 'long', timeZone: 'UTC' })
    .format(new Date(`${iso}T00:00:00Z`));
const diasEntre = (a, b) => Math.round((new Date(`${b}T00:00:00Z`) - new Date(`${a}T00:00:00Z`)) / 86400000);

export function renderPeriodo(p) {
    const raiz = document.getElementById('periodo-hero');
    if (!raiz || !p) return;
    const set = (id, txt) => { const el = document.getElementById(id); if (el) el.textContent = txt; };
    const setHTML = (id, html) => { const el = document.getElementById(id); if (el) el.innerHTML = html; };

    set('periodo-titulo', p.cobro ? `Libre hasta tu cobro del ${fechaLarga(p.fin)}` : `Libre hasta el ${fechaLarga(p.fin)}`);
    setHTML('periodo-libre', montoHTML(p.libre));
    setHTML('periodo-disponible', montoHTML(p.disponible));
    setHTML('periodo-comprometido', montoHTML(p.comprometido));
    // Lo que aún llega dentro del periodo (un ingreso programado o registrado con fecha futura) no está en «Disponible hoy», pero sí en «Libre»
    setHTML('periodo-por-recibir', montoHTML(p.por_recibir || 0));
    document.getElementById('periodo-recibir-fila')?.classList.toggle('hidden', !(p.por_recibir > 0));
    set('periodo-inicio-etiqueta', p.cobro ? 'Último cobro' : 'Inicio del mes');
    set('periodo-dias', p.dias_restantes === 0 ? 'Hoy' : p.dias_restantes === 1 ? '1 día' : `${p.dias_restantes} días`);
    set('periodo-inicio', fechaCorta(p.inicio));
    set('periodo-fin', fechaCorta(p.fin));
    set('periodo-cobro', p.cobro ? p.cobro.descripcion : 'Fin de mes');
    raiz.classList.toggle('periodo-en-riesgo', p.libre < 0);

    const pos = iso => Math.min(100, Math.max(0, (diasEntre(p.inicio, iso) / p.dias_totales) * 100));
    const pista = document.getElementById('periodo-pista');
    if (pista) {
        pista.style.setProperty('--avance', `${pos(p.hoy)}%`);
        pista.querySelectorAll('.periodo-marca').forEach(n => n.remove());
        // Agrupa cargos del mismo día en una sola marca.
        const porDia = {};
        p.eventos.forEach(ev => { (porDia[ev.fecha] = porDia[ev.fecha] || []).push(ev); });
        Object.entries(porDia).forEach(([fecha, evs]) => {
            const m = document.createElement('span');
            m.className = 'periodo-marca';
            m.style.left = `${pos(fecha)}%`;
            conTituloPrivado(m, `${fechaCorta(fecha)}: ` + evs.map(ev => ev.descripcion).join(', '),
                `${fechaCorta(fecha)}: ` + evs.map(ev => `${ev.descripcion} ${fmt(ev.monto)}`).join(', '));
            pista.appendChild(m);
        });
    }

    const lista = document.getElementById('periodo-eventos');
    if (lista) {
        if (p.eventos.length === 0) {
            lista.innerHTML = `<li class="periodo-vacio">No hay cargos fijos antes de ${p.cobro ? 'tu próximo cobro' : 'fin de mes'}.</li>`;
        } else {
            lista.innerHTML = p.eventos.map(ev => `<li>
                <span class="periodo-ev-fecha">${escapeHTML(fechaCorta(ev.fecha))}</span>
                <span class="periodo-ev-desc">${escapeHTML(ev.descripcion)}${ev.es_msi ? ' <span class="badge-tag badge-msi">MSI</span>' : ''}</span>
                <span class="periodo-ev-monto">−${montoHTML(ev.monto)}</span>
            </li>`).join('');
        }
    }
}


