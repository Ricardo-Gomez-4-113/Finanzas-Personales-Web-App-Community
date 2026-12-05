/**
 * static/js/cinta_periodos.js - Cinta de periodos de cobro: lo libre de cada periodo, lado a lado.
 *
 * Recibe los periodos de /api/recurrentes/periodos (totales ya calculados en finanzas_core.py).
 * Solo pinta: el libre, el saldo y los fijos vienen del backend.
 */

import { montoMxnHTML } from './core.js';

const el = (tag, clase, texto) => {
    const nodo = document.createElement(tag);
    if (clase) nodo.className = clase;
    if (texto !== undefined) nodo.textContent = texto;
    return nodo;
};

const fechaCorta = iso => new Intl.DateTimeFormat('es-MX', { day: 'numeric', month: 'short', timeZone: 'UTC' })
    .format(new Date(`${iso}T00:00:00Z`)).replace('.', '');

const dias = p => Math.round((new Date(`${p.fin}T00:00:00Z`) - new Date(`${p.inicio}T00:00:00Z`)) / 86400000) + 1;

// Ancho de cada segmento como parte del ingreso del periodo. Lo que no cubren fijos, MSI ni libre son metas.
const porcentaje = (monto, ingreso) => `${Math.min(100, Math.max(0, (monto / ingreso) * 100)).toFixed(2)}%`;

// Ingreso del periodo: el total que calcula el servidor (fijos y registrados a mano); sin él, los ingresos fijos de la lista de Fijos
const ingresoDe = t => (t.desglose && t.desglose.ingresos !== undefined) ? t.desglose.ingresos : t.ingresos;

function barra(t) {
    const caja = el('span', 'cinta-barra');
    // El desglose del servidor cuadra con el libre (ingresos - fijos - compras a meses - otros gastos - metas); sin él, la barra de antes
    const d = t.desglose || { fijos: t.fijos, msi: t.msi, normales: 0, metas: 0, libre: t.libre };
    const segmentos = [
        ['cinta-seg-fijos', Math.max(0, d.fijos)],
        ['cinta-seg-msi', Math.max(0, d.msi)],
        ['cinta-seg-normales', Math.max(0, d.normales)],
        ['cinta-seg-metas', Math.max(0, d.metas)],
        ['cinta-seg-libre', Math.max(0, d.libre)],
    ];
    // Si el periodo gasta más de lo que ingresa, las barras ya llenan el 100 %: el exceso se marca en el borde (y en el texto de la tarjeta)
    if (d.libre < 0) {
        caja.classList.add('cinta-barra-exceso');
        caja.title = `Gastas ${montoMxnHTML(Math.abs(d.libre)).replace(/<[^>]*>/g, '')} más de lo que ingresa este periodo`;
    }
    segmentos.forEach(([clase, monto], i) => {
        const seg = el('span', `cinta-seg ${clase}`);
        seg.style.width = porcentaje(monto, ingresoDe(t));
        seg.style.animationDelay = `${i * 90}ms`;
        caja.appendChild(seg);
    });
    return caja;
}

function celda(p, indice, seleccionado, onSeleccionar) {
    const t = p.totales;
    const boton = el('button', 'cinta-periodo');
    boton.type = 'button';
    boton.style.setProperty('--dias', String(dias(p)));
    boton.dataset.indice = String(indice);
    boton.setAttribute('aria-pressed', String(seleccionado));
    if (p.en_curso) boton.classList.add('cinta-periodo-actual');
    if (!p.en_curso) boton.classList.add('cinta-periodo-futuro');
    // Riesgo de verdad: el periodo termina sin dinero. Si gastó más de lo que ingresó pero lo traído lo cubre, no es una alarma (se explica abajo).
    const cierre = t.saldo_al_cierre;
    const cubiertoPorLoQueTraia = t.libre < 0 && cierre !== undefined && cierre >= 0;
    if (cierre !== undefined ? cierre < 0 : t.libre < 0) boton.classList.add('cinta-periodo-riesgo');
    else if (cubiertoPorLoQueTraia) boton.classList.add('cinta-periodo-cubierto');

    boton.append(
        el('span', 'cinta-periodo-rango', `${fechaCorta(p.inicio)} – ${fechaCorta(p.fin)}`),
        el('span', 'cinta-periodo-estado', p.en_curso ? 'En curso' : 'Proyectado'),
        ...(cubiertoPorLoQueTraia ? [el('span', 'cinta-periodo-pastilla', 'Cubierto con lo que traías')] : []),
        Object.assign(el('strong', 'cinta-periodo-libre'), { innerHTML: montoMxnHTML(t.libre) }),
        el('span', 'cinta-periodo-etiqueta', 'Libre del periodo'),
    );
    if (ingresoDe(t) > 0) {
        boton.append(barra(t));
    } else {
        boton.append(el('span', 'cinta-periodo-sin-ingreso', 'Sin ingresos en este periodo'));
    }
    boton.append(Object.assign(el('span', 'cinta-periodo-ingreso'), { innerHTML: ingresoDe(t) > 0 ? `Ingreso ${montoMxnHTML(ingresoDe(t))}` : '' }));
    // El libre del periodo no cuenta lo que ya se traía; el tablero sí. En el periodo en curso se muestra la suma para que las dos cifras cuadren a la vista.
    const traia = Number(t.saldo_inicial || 0);
    if (cubiertoPorLoQueTraia && traia > 0) {
        boton.append(Object.assign(el('span', 'cinta-periodo-arrastre'), {
            innerHTML: `Gastas más de lo que entra: lo cubren los ${montoMxnHTML(traia)} que traías y cierras en ${montoMxnHTML(cierre)}`,
        }));
    } else if (p.en_curso && Math.abs(traia) >= 0.005 && t.saldo_al_cierre !== undefined) {
        boton.append(Object.assign(el('span', 'cinta-periodo-arrastre'), {
            innerHTML: `${traia < 0 ? '−' : '+'} ${montoMxnHTML(Math.abs(traia))} que traías = ${montoMxnHTML(t.saldo_al_cierre)}`,
        }));
    }

    boton.addEventListener('click', () => onSeleccionar(indice));
    return boton;
}

/**
 * Pinta la cinta dentro de `raiz`.
 * opciones: { seleccionado: índice activo, onSeleccionar(indice) }
 */
export function renderCintaPeriodos(raiz, periodos, opciones = {}) {
    if (!raiz) return;
    const { seleccionado = periodos.findIndex(p => p.en_curso), onSeleccionar = () => {} } = opciones;
    raiz.replaceChildren();
    if (!periodos.length) return;

    const pista = el('div', 'cinta-periodos');
    pista.setAttribute('role', 'group');
    pista.setAttribute('aria-label', 'Periodos de cobro');
    periodos.forEach((p, i) => pista.appendChild(celda(p, i, i === seleccionado, onSeleccionar)));
    // La entrada de las barras corre una sola vez; los cambios de periodo no la repiten
    if (!raiz.dataset.animada) {
        pista.classList.add('cinta-animar');
        raiz.dataset.animada = '1';
    }

    // Las flechas recorren los periodos, como pide el patrón de botones en grupo
    pista.addEventListener('keydown', e => {
        if (e.key !== 'ArrowRight' && e.key !== 'ArrowLeft') return;
        const botones = [...pista.querySelectorAll('.cinta-periodo')];
        const actual = botones.indexOf(document.activeElement);
        if (actual < 0) return;
        const siguiente = botones[(actual + (e.key === 'ArrowRight' ? 1 : -1) + botones.length) % botones.length];
        siguiente.focus();
        e.preventDefault();
    });

    raiz.appendChild(pista);
}
