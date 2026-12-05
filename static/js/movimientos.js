/**
 * static/js/movimientos.js - Formulario, categorías, tabla con filtros y edición de movimientos de caja.
 */

import { abrirModalFormulario, apiFetch, avisoFormulario, cerrarModalFormulario, escapeHTML, estado, fmt, fmtMXN, montoHTML, montoMxnHTML, formatErrorDetail, recargar, toast, falloDeCarga } from './core.js';
import { bloqueTarjetaPartes } from './tarjeta_partes.js';
import { confirmar } from './confirmar.js';
import { elegirQuitar } from './quitar_movimiento.js';


// Valor especial del select de categoría para crear una nueva
const NUEVA_CATEGORIA = '__nueva__';


// =============================================================================
// 5. CARGA DE DATOS FINANCIEROS DEL TENANT ACTIVO
// =============================================================================

// "28 oct" para el año en curso, "28 oct 2025" para años anteriores.
function fechaTabla(iso) {
    if (!iso) return '-';
    const d = new Date(`${iso}T00:00:00Z`);
    if (Number.isNaN(d.getTime())) return iso;
    const opciones = { day: 'numeric', month: 'short', timeZone: 'UTC' };
    if (d.getUTCFullYear() !== new Date().getFullYear()) opciones.year = 'numeric';
    return new Intl.DateTimeFormat('es-MX', opciones).format(d).replace('.', '');
}

export function obtenerFechaLocalISO() {
    const d = new Date();
    const year = d.getFullYear();
    const month = String(d.getMonth() + 1).padStart(2, '0');
    const day = String(d.getDate()).padStart(2, '0');
    return `${year}-${month}-${day}`;
}


export const inputFecha = document.getElementById('fecha');

if (inputFecha) inputFecha.value = obtenerFechaLocalISO();


// =============================================================================
// 5.1 CATEGORÍAS
// =============================================================================

/** Llena un select de categorías filtrando por tipo. `conNueva` agrega la opción de crear. */
function llenarSelect(id, tipo, conNueva) {
    const sel = document.getElementById(id);
    if (!sel) return;
    const actual = sel.value;
    const opciones = (estado.cache.categorias || []).filter(c => !tipo || c.tipo === tipo);
    sel.innerHTML = opciones.map(c => `<option value="${c.id}">${escapeHTML(c.nombre)}</option>`).join('');
    if (conNueva) sel.insertAdjacentHTML('beforeend', `<option value="${NUEVA_CATEGORIA}">+ Nueva categoría…</option>`);
    if (actual && [...sel.options].some(o => o.value === actual)) sel.value = actual;
}

function llenarFiltroCategorias() {
    const sel = document.getElementById('filtro-categoria');
    if (!sel) return;
    const actual = sel.value;
    const opciones = (estado.cache.categorias || []).map(c => `<option value="${c.id}">${escapeHTML(c.nombre)}</option>`);
    sel.innerHTML = '<option value="">Todas las categorías</option>' + opciones.join('');
    if (actual) sel.value = actual;
}

function llenarSelectsCategoria() {
    llenarSelect('categoria', document.getElementById('tipo')?.value || 'gasto', true);
    llenarSelect('modal-edit-trans-categoria', document.getElementById('modal-edit-trans-tipo')?.value || 'gasto', true);
    llenarFiltroCategorias();
}

export async function cargarCategorias() {
    try {
        const res = await apiFetch('/api/categorias');
        if (!res.ok) return;
        estado.cache.categorias = await res.json();
        llenarSelectsCategoria();
    } catch (error) {
        falloDeCarga(error, 'cargar las categorías');
    }
}

/** Maneja la opción "+ Nueva categoría…" de un select. */
async function manejarNuevaCategoria(select) {
    if (select.value !== NUEVA_CATEGORIA) return;
    const tipo = select.id === 'categoria'
        ? (document.getElementById('tipo')?.value || 'gasto')
        : (document.getElementById('modal-edit-trans-tipo')?.value || 'gasto');
    const nombre = (prompt('Nombre de la nueva categoría:') || '').trim();
    if (!nombre) {
        select.selectedIndex = 0;
        return;
    }
    try {
        const res = await apiFetch('/api/categorias', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ nombre, tipo })
        });
        if (!res.ok) {
            const err = await res.json().catch(() => ({}));
            toast(formatErrorDetail(err.detail, 'No se pudo crear la categoría.'), 'error');
            select.selectedIndex = 0;
            return;
        }
        const creada = await res.json();
        await cargarCategorias();
        select.value = String(creada.id);
    } catch (error) {
        toast('Error de conexión al crear la categoría.', 'error');
        select.selectedIndex = 0;
    }
}


// =============================================================================
// 5.2 TABLA DE MOVIMIENTOS CON FILTROS EN CLIENTE
// =============================================================================

/** Badges de origen: fijo, cuota MSI (n/N) y ahorro de apartado. */
function badgesMovimiento(t) {
    const badges = [];
    if (t.apartado_id) badges.push('<span class="badge-tag badge-ahorro">Ahorro</span>');
    if (t.recurrente_id) {
        const m = (t.descripcion || '').match(/\((\d+)\/(\d+)\)$/);
        badges.push(m
            ? `<span class="badge-tag badge-msi">MSI ${m[1]}/${m[2]}</span>`
            : '<span class="badge-tag badge-fijo">Fijo</span>');
    }
    if (t.tarjeta_nombre) {
        badges.push(`<span class="badge-tag badge-presupuesto" title="Vinculado al presupuesto: ${escapeHTML(t.tarjeta_nombre)}">Presupuesto: ${escapeHTML(t.tarjeta_nombre)}</span>`);
    }
    return badges.join(' ');
}

/** Un gasto suelto se puede pasar a una meta; una aportación a una meta se puede devolver a gasto. Lo demás (ingresos, cuotas a meses) no. */
function botonMeta(t) {
    const hueco = '<span class="btn-accion-hueco" aria-hidden="true"></span>';   // reserva el lugar: los demás botones quedan alineados en todas las filas
    if (t.tipo !== 'gasto') return hueco;
    const icono = '<svg class="action-svg-icon" viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"/><circle cx="12" cy="12" r="6"/><circle cx="12" cy="12" r="2"/></svg>';
    if (t.apartado_id) {
        // Una flecha de regreso: dos acciones opuestas no pueden llevar el mismo icono (en el celular no hay `title` para distinguirlas)
        const regreso = '<svg class="action-svg-icon" viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"/><path d="M13 8l-4 4 4 4"/><path d="M9 12h7"/></svg>';
        return `<button type="button" class="btn-accion btn-a-meta" data-on-click="${escapeHTML(JSON.stringify([["devolverAGasto", t.id]]))}" title="Devolver a gasto (sacarlo de la meta)" aria-label="Devolver a gasto">${regreso}</button>`;
    }
    if (/\(\d+\/\d+\)$/.test(t.descripcion || '')) return hueco;   // una cuota de compra a meses no aporta a una meta
    if (t.rubro === 'metas') return hueco;   // el ahorro de una meta que ya se borró: su dinero volvió al efectivo, no puede pasar a otra
    return `<button type="button" class="btn-accion btn-a-meta" data-on-click="${escapeHTML(JSON.stringify([["abrirModalPasarAMeta", t.id]]))}" title="Pasar a una meta" aria-label="Pasar a una meta">${icono}</button>`;
}

export function renderTablaMovimientos() {
    const tbody = document.getElementById('tabla-movimientos');
    if (!tbody) return;

    const mes = document.getElementById('filtro-mes')?.value || '';
    const tipo = document.getElementById('filtro-tipo')?.value || '';
    const categoria = document.getElementById('filtro-categoria')?.value || '';
    const texto = (document.getElementById('filtro-buscar')?.value || '').trim().toLowerCase();
    // Por defecto la lista sigue el periodo de cobro en curso, el mismo que muestran las tarjetas del resumen
    const ventana = estado.cache.ventana;
    const usarVentana = !mes && (document.getElementById('filtro-ventana')?.value || 'periodo') === 'periodo' && !!ventana;
    const lblVentana = document.getElementById('lbl-ventana-movimientos');
    if (lblVentana) {
        lblVentana.textContent = mes ? '' : usarVentana
            ? `Periodo del ${fechaTabla(ventana.inicio)} al ${fechaTabla(ventana.fin)}`
            : 'Todo el historial';
    }

    const coincide = t => {
        if (mes && !String(t.fecha).startsWith(mes)) return false;
        if (usarVentana) {
            const dia = String(t.fecha).slice(0, 10);
            if (dia < ventana.inicio || dia > ventana.fin) return false;
        }
        if (categoria && String(t.categoria_id) !== categoria) return false;
        if (texto && !(t.descripcion || '').toLowerCase().includes(texto)) return false;
        return true;
    };
    // Los cancelados no cuentan en ningún saldo: se ven sin filtro de tipo o con «Cancelados»
    const vigentes = tipo === 'cancelado' ? [] : (estado.cache.listaTransacciones || []).filter(t => coincide(t) && (!tipo || t.tipo === tipo));
    const canceladas = (tipo === '' || tipo === 'cancelado')
        ? (estado.cache.listaCanceladas || []).filter(coincide).map(c => ({ ...c, cancelada: true }))
        : [];
    const lista = [...vigentes, ...canceladas].sort((a, b) => String(b.fecha).localeCompare(String(a.fecha)));

    tbody.innerHTML = '';
    if (lista.length === 0) {
        const mensaje = (estado.cache.listaTransacciones || []).length === 0 && (estado.cache.listaCanceladas || []).length === 0
            ? 'No hay movimientos. Registra tu primer movimiento o agrega tu nómina en Fijos y MSI.'
            : usarVentana && ventana.futuro
                ? 'Aún no hay movimientos en este periodo. Sus cargos programados están en Fijos y MSI.'
                : usarVentana
                    ? 'No hay movimientos en este periodo. Elige «Todo el historial» para verlos.'
                    : 'Ningún movimiento coincide con los filtros.';
        tbody.innerHTML = `<tr><td colspan="7" class="empty-state">${mensaje}</td></tr>`;
        actualizarSeleccionMovimientos();
        return;
    }

    lista.forEach(t => {
        const tr = document.createElement('tr');
        if (t.cancelada) {
            tr.className = 'fila-cancelada';
            tr.innerHTML = `
                <td class="celda-centro"></td>
                <td class="td-fecha" title="${escapeHTML(t.fecha)}">${escapeHTML(fechaTabla(t.fecha))}</td>
                <td>${escapeHTML(t.descripcion || '-')} <span class="badge-tag badge-cancelado" title="Cancelado el ${escapeHTML(String(t.cancelado_en || '').slice(0, 16))}">Cancelado</span></td>
                <td>${escapeHTML(t.categoria || 'Sin categoría')}</td>
                <td class="td-tipo">${t.apartado_id ? (t.tipo === 'gasto' ? 'Ahorro' : 'Retiro') : (t.tipo === 'gasto' ? 'Gasto' : 'Ingreso')}</td>
                <td class="td-monto monto-cancelado">${t.tipo === 'gasto' ? '−' : '+'}${montoMxnHTML(t.monto)}</td>
                <td class="col-acciones">
                    <button type="button" class="btn-accion btn-eliminar" data-on-click="${escapeHTML(JSON.stringify([["borrarCancelado", t.id]]))}" title="Borrar el movimiento cancelado" aria-label="Borrar el movimiento cancelado"><svg class="action-svg-icon" viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><polyline points="3 6 5 6 21 6"/><path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"/><path d="M10 11v6M14 11v6"/><path d="M9 6V4a1 1 0 0 1 1-1h4a1 1 0 0 1 1 1v2"/></svg></button>
                </td>
            `;
            tbody.appendChild(tr);
            return;
        }
        tr.innerHTML = `
            <td class="celda-centro">
                <input type="checkbox" class="chk-mov-item" value="${t.id}" data-id="${t.id}" aria-label="Seleccionar movimiento">
            </td>
            <td class="td-fecha" title="${escapeHTML(t.fecha)}">${escapeHTML(fechaTabla(t.fecha))}</td>
            <td>${escapeHTML(t.descripcion || '-')} ${badgesMovimiento(t)}</td>
            <td>${escapeHTML(t.categoria || 'Sin categoría')}</td>
            <td class="td-tipo">${t.apartado_id ? (t.tipo === 'gasto' ? 'Ahorro' : 'Retiro') : (t.tipo === 'gasto' ? 'Gasto' : 'Ingreso')}</td>
            <td class="td-monto ${t.tipo === 'gasto' ? 'text-gasto' : 'text-ingreso'}">${t.tipo === 'gasto' ? '−' : '+'}${montoMxnHTML(t.monto)}</td>
            <td class="col-acciones">
                ${botonMeta(t)}
                <button type="button" class="btn-accion btn-editar" data-on-click="${escapeHTML(JSON.stringify([["abrirModalEditarTransaccionPorId", t.id]]))}" title="Editar movimiento"><svg class="action-svg-icon" viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M12 20h9"/><path d="M16.5 3.5a2.121 2.121 0 0 1 3 3L7 19l-4 1 1-4L16.5 3.5z"/></svg></button>
                <button type="button" class="btn-accion btn-eliminar" data-on-click="${escapeHTML(JSON.stringify([["eliminarTransaccion", t.id]]))}" title="Quitar movimiento" aria-label="Quitar movimiento"><svg class="action-svg-icon" viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><polyline points="3 6 5 6 21 6"/><path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"/><path d="M10 11v6M14 11v6"/><path d="M9 6V4a1 1 0 0 1 1-1h4a1 1 0 0 1 1 1v2"/></svg></button>
            </td>
        `;
        tbody.appendChild(tr);
    });
    actualizarSeleccionMovimientos();
}


// =============================================================================
// Formulario de registro
// =============================================================================

export let guardandoTransaccion = false;

export function abrirModalNuevoMovimiento() {
    avisoFormulario('mensaje');
    abrirModalFormulario('modal-nuevo-movimiento', 'monto');
}

export function cerrarModalNuevoMovimiento() {
    cerrarModalFormulario('modal-nuevo-movimiento');
    avisoFormulario('mensaje');
}

export const formTrans = document.getElementById('transaccion-form');

if (formTrans) {
    formTrans.addEventListener('submit', async (e) => {
        e.preventDefault();
        if (guardandoTransaccion) return;

        const mensajeDiv = document.getElementById('mensaje');
        const btnSubmit = formTrans.querySelector('button[type="submit"]');
        const origHTML = btnSubmit ? btnSubmit.innerHTML : '';

        const montoVal = parseFloat(document.getElementById('monto').value);
        if (isNaN(montoVal) || montoVal <= 0) {
            if (mensajeDiv) {
                mensajeDiv.className = 'msg-error';
                mensajeDiv.textContent = 'Ingresa un monto válido mayor a 0.';
            }
            return;
        }

        const categoriaElegida = Number(document.getElementById('categoria').value);
        if (!categoriaElegida) {
            if (mensajeDiv) {
                mensajeDiv.className = 'msg-error';
                mensajeDiv.textContent = 'Elige una categoría.';
            }
            return;
        }

        const datos = {
            fecha: document.getElementById('fecha').value,
            monto: montoVal,
            tipo: document.getElementById('tipo').value,
            descripcion: document.getElementById('descripcion').value.trim(),
            categoria_id: categoriaElegida
        };

        guardandoTransaccion = true;
        if (btnSubmit) {
            btnSubmit.disabled = true;
            btnSubmit.innerHTML = '<span>Guardando...</span>';
        }

        try {
            const response = await apiFetch('/api/transacciones', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(datos)
            });

            if (response.ok) {
                formTrans.reset();
                document.getElementById('fecha').value = obtenerFechaLocalISO();
                llenarSelectsCategoria();
                cerrarModalNuevoMovimiento();
                toast('Movimiento guardado.', 'ok');
                recargar();
            } else {
                let errText = 'Error al guardar.';
                try {
                    const err = await response.json();
                    errText = formatErrorDetail(err.detail, errText);
                } catch (_) {}
                if (mensajeDiv) {
                    mensajeDiv.className = 'msg-error';
                    mensajeDiv.textContent = errText;
                }
            }
        } catch (error) {
            if (mensajeDiv) {
                mensajeDiv.className = 'msg-error';
                mensajeDiv.textContent = 'Error de conexión.';
            }
        } finally {
            guardandoTransaccion = false;
            if (btnSubmit) {
                btnSubmit.disabled = false;
                btnSubmit.innerHTML = origHTML || '<span>Guardar Transacción</span>';
            }
        }
    });
}


export function actualizarSeleccionMovimientos() {
    const checkboxes = Array.from(document.querySelectorAll('#tabla-movimientos .chk-mov-item'));
    const seleccionados = checkboxes.filter(cb => cb.checked);
    const barra = document.getElementById('barra-lote-movimientos');
    const lbl = document.getElementById('lbl-mov-seleccionados');
    const chkTodos = document.getElementById('chk-mov-todos');

    if (lbl) {
        lbl.textContent = `${seleccionados.length} seleccionado${seleccionados.length === 1 ? '' : 's'}`;
    }

    if (barra) {
        barra.classList.toggle('hidden', seleccionados.length === 0);
    }

    if (chkTodos) {
        chkTodos.disabled = checkboxes.length === 0;
        if (checkboxes.length === 0) {
            chkTodos.checked = false;
            chkTodos.indeterminate = false;
        } else if (seleccionados.length === checkboxes.length) {
            chkTodos.checked = true;
            chkTodos.indeterminate = false;
        } else if (seleccionados.length > 0) {
            chkTodos.checked = false;
            chkTodos.indeterminate = true;
        } else {
            chkTodos.checked = false;
            chkTodos.indeterminate = false;
        }
    }
}

export function toggleSeleccionarTodosMovimientos(checked) {
    const checkboxes = document.querySelectorAll('#tabla-movimientos .chk-mov-item');
    checkboxes.forEach(cb => { cb.checked = checked; });
    actualizarSeleccionMovimientos();
}

export async function eliminarTransaccion(id, forzar = false, modo = null) {
    const t = (estado.cache.listaTransacciones || []).find(item => item.id === id);

    if (!forzar) {
        // El dinero vuelve a tu saldo en las dos opciones; solo cambia si queda constancia
        const advertencias = [];
        if (t) {
            if (t.tipo === 'ingreso') {
                advertencias.push('• Es un ingreso: ese dinero saldrá de tu saldo.');
            }
            if (t.apartado_id) {
                advertencias.push(t.tipo === 'gasto'
                    ? '• Es un depósito a una meta: la meta perderá ese dinero.'
                    : '• Es un retiro de una meta: ese dinero vuelve a la meta.');
            }
            if (t.recurrente_id) {
                advertencias.push('• Es una cuota de un fijo o compra a meses: se suma una cuota al final.');
            }
        }
        modo = await elegirQuitar({
            titulo: 'Quitar movimiento',
            mensaje: advertencias.join('\n'),
            ayudaCancelar: 'El dinero vuelve a tu saldo. El movimiento se queda en la lista como cancelado.',
            ayudaEliminar: 'El dinero vuelve a tu saldo y el movimiento se borra por completo. No se puede deshacer.',
        });
        if (!modo) return;
    }

    try {
        const url = `/api/transacciones/${id}?modo=${modo}${forzar ? '&forzar=true' : ''}`;
        const response = await apiFetch(url, { method: 'DELETE' });
        if (response.ok) {
            toast(modo === 'cancelar' ? 'Operación cancelada: el dinero volvió a tu saldo.' : 'Movimiento eliminado.', 'success');
            recargar();
        } else if (response.status === 422) {
            const err = await response.json().catch(() => ({}));
            const msg = (formatErrorDetail(err.detail, "Este ingreso respalda gastos posteriores y provocaría saldo negativo.")) +
                        "\n\n¿Deseas FORZAR la operación sobre este movimiento?";
            if (await confirmar({ titulo: 'Forzar operación', mensaje: msg, aceptar: 'Forzar', peligro: true })) {
                await eliminarTransaccion(id, true, modo);
            }
        } else {
            const err = await response.json().catch(() => ({}));
            toast(formatErrorDetail(err.detail, "No se pudo quitar el movimiento."), 'error');
        }
    } catch (error) {
        console.error("Error al quitar el movimiento:", error);
        toast("Error de red al intentar quitar el movimiento.", 'error');
    }
}

/** Borra del todo un movimiento cancelado: ya no contaba en el dinero, así que no cambia ningún saldo. */
export async function borrarCancelado(id) {
    if (!await confirmar({
        titulo: 'Borrar movimiento cancelado',
        mensaje: 'Se quita de la lista sin dejar rastro. Tu saldo no cambia, porque este movimiento ya no contaba.',
        aceptar: 'Borrar', peligro: true,
    })) return;
    try {
        const response = await apiFetch(`/api/transacciones/canceladas/${id}`, { method: 'DELETE' });
        if (response.ok) {
            toast('Movimiento cancelado borrado.', 'success');
            recargar();
        } else {
            const err = await response.json().catch(() => ({}));
            toast(formatErrorDetail(err.detail, 'No se pudo borrar el movimiento cancelado.'), 'error');
        }
    } catch (error) {
        toast('Error de red al intentar borrar el movimiento cancelado.', 'error');
    }
}

export async function eliminarMovimientosLote(forzar = false, modo = null) {
    const checkboxes = Array.from(document.querySelectorAll('#tabla-movimientos .chk-mov-item:checked'));
    const ids = checkboxes.map(cb => Number(cb.value)).filter(Boolean);
    if (ids.length === 0) {
        toast("No hay movimientos seleccionados.", "info");
        return;
    }

    const items = (estado.cache.listaTransacciones || []).filter(t => ids.includes(t.id));
    const ligadosMeta = items.filter(t => t.apartado_id).length;
    const ligadosFijo = items.filter(t => t.recurrente_id).length;

    if (!forzar) {
        const advertencias = [];
        if (ligadosMeta > 0) {
            advertencias.push(`• ${ligadosMeta} movimiento(s) ligado(s) a metas (los saldos se reajustarán).`);
        }
        if (ligadosFijo > 0) {
            advertencias.push(`• ${ligadosFijo} movimiento(s) ligado(s) a fijos o compras a meses (se restarán sus cuotas).`);
        }
        modo = await elegirQuitar({
            titulo: `Quitar ${ids.length} movimiento${ids.length === 1 ? '' : 's'}`,
            mensaje: advertencias.join('\n'),
            ayudaCancelar: 'El dinero vuelve a tu saldo. Los movimientos se quedan en la lista como cancelados.',
            ayudaEliminar: 'El dinero vuelve a tu saldo y los movimientos se borran por completo. No se puede deshacer.',
        });
        if (!modo) return;
    }

    try {
        const response = await apiFetch('/api/transacciones/eliminar-lote', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ ids: ids, todos: false, forzar: forzar, modo: modo })
        });

        if (response.ok) {
            const res = await response.json().catch(() => ({}));
            toast(res.mensaje || `Listo: ${ids.length} movimientos.`, 'success');
            recargar();
        } else if (response.status === 422) {
            const err = await response.json().catch(() => ({}));
            const msg = (formatErrorDetail(err.detail, "La operación provocaría un saldo operativo negativo.")) +
                        "\n\n¿Deseas FORZAR la operación sobre estos movimientos seleccionados?";
            if (await confirmar({ titulo: 'Forzar operación', mensaje: msg, aceptar: 'Forzar', peligro: true })) {
                await eliminarMovimientosLote(true, modo);
            }
        } else {
            const err = await response.json().catch(() => ({}));
            toast(formatErrorDetail(err.detail, "No se pudieron eliminar los movimientos."), 'error');
        }
    } catch (error) {
        console.error("Error al eliminar por lote:", error);
        toast("Error de red al intentar eliminar movimientos.", 'error');
    }
}

export async function vaciarTodosLosMovimientos(forzar = false) {
    const items = estado.cache.listaTransacciones || [];
    if (items.length === 0) {
        toast("No hay movimientos para vaciar.", "info");
        return;
    }

    const ligadosMeta = items.filter(t => t.apartado_id).length;
    const ligadosFijo = items.filter(t => t.recurrente_id).length;

    let advertencias = [];
    if (ligadosMeta > 0) {
        advertencias.push(`• ${ligadosMeta} movimiento(s) ligado(s) a metas de ahorro (se revertirá su saldo acumulado).`);
    }
    if (ligadosFijo > 0) {
        advertencias.push(`• ${ligadosFijo} movimiento(s) correspondientes a fijos o MSI (se ajustarán sus cuotas generadas).`);
    }

    let pregunta = `ACCIÓN IRREVERSIBLE: Se eliminarán TODOS los ${items.length} movimientos registrados.`;
    if (advertencias.length > 0) {
        pregunta += `\n\n${advertencias.join('\n')}`;
    }
    pregunta += "\n\n¿Estás completamente seguro de vaciar todos los movimientos?";

    if (!forzar && !await confirmar({ titulo: 'Vaciar movimientos', mensaje: pregunta, aceptar: 'Vaciar todo', peligro: true })) return;

    try {
        const response = await apiFetch('/api/transacciones/eliminar-lote', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ ids: null, todos: true, forzar: forzar })
        });

        if (response.ok) {
            const res = await response.json().catch(() => ({}));
            toast(res.mensaje || "Todos los movimientos han sido eliminados.", 'success');
            recargar();
        } else if (response.status === 422) {
            const err = await response.json().catch(() => ({}));
            const msg = (formatErrorDetail(err.detail, "La eliminación provocaría un saldo operativo negativo.")) +
                        "\n\n¿Deseas FORZAR el vaciado de todas formas?";
            if (await confirmar({ titulo: 'Forzar vaciado', mensaje: msg, aceptar: 'Forzar vaciado', peligro: true })) {
                await vaciarTodosLosMovimientos(true);
            }
        } else {
            const err = await response.json().catch(() => ({}));
            toast(formatErrorDetail(err.detail, "No se pudieron vaciar los movimientos."), 'error');
        }
    } catch (error) {
        console.error("Error al vaciar movimientos:", error);
        toast("Error de red al intentar vaciar movimientos.", 'error');
    }
}


// =============================================================================
// Modal de edición
// =============================================================================

export function abrirModalEditarTransaccion(id, fecha, monto, tipo, descripcion, categoriaId, itemCompleto = null) {
    const modal = document.getElementById('modal-editar-transaccion');
    if (!modal) return;

    if (!itemCompleto && typeof estado !== 'undefined' && estado.cache) {
        itemCompleto = (estado.cache.transacciones && estado.cache.transacciones[id]) || (estado.cache.listaTransacciones || []).find(item => item.id === id);
    }

    document.getElementById('modal-edit-trans-id').value = id;
    document.getElementById('modal-edit-trans-version').value = itemCompleto?.version ?? '';
    document.getElementById('modal-edit-trans-fecha').value = fecha || '';
    document.getElementById('modal-edit-trans-tipo').value = tipo || 'gasto';
    document.getElementById('modal-edit-trans-monto').value = (monto !== undefined && monto !== null) ? monto : '';
    document.getElementById('modal-edit-trans-desc').value = descripcion || '';
    llenarSelect('modal-edit-trans-categoria', tipo || 'gasto', true);
    if (categoriaId) document.getElementById('modal-edit-trans-categoria').value = String(categoriaId);

    const subInfoEl = document.getElementById('modal-edit-trans-subperiodos-info');
    if (subInfoEl) {
        if (itemCompleto && itemCompleto.presupuesto_tarjeta_id) {
            const hermanos = (estado.cache?.listaTransacciones || []).filter(h => h.presupuesto_tarjeta_id === itemCompleto.presupuesto_tarjeta_id);
            const totalMostrar = itemCompleto.tarjeta_monto_total || hermanos.reduce((acc, h) => acc + (parseFloat(h.monto) || 0), 0);

            subInfoEl.innerHTML = bloqueTarjetaPartes({
                nombre: itemCompleto.tarjeta_nombre || 'Dividida',
                total: totalMostrar,
                etiquetaTotal: 'Total mensual',
                aviso: 'Esta tarjeta se compone de cargos independientes por sub-período. Puedes ver las partes juntas, aunque cada una se procesa por separado:',
                partes: hermanos.map(h => ({ id: h.id, descripcion: h.descripcion || 'Movimiento', monto: h.monto, detalle: h.fecha })),
                actualId: itemCompleto.id,
            });
            subInfoEl.classList.remove('hidden');
        } else {
            subInfoEl.innerHTML = '';
            subInfoEl.classList.add('hidden');
        }
    }

    modal.classList.remove('hidden');
    setTimeout(() => {
        const inputMonto = document.getElementById('modal-edit-trans-monto');
        if (inputMonto) {
            inputMonto.focus();
            inputMonto.select();
        }
    }, 50);
}


export function cerrarModalEditarTransaccion() {
    const subInfoEl = document.getElementById('modal-edit-trans-subperiodos-info');
    if (subInfoEl) {
        subInfoEl.innerHTML = '';
        subInfoEl.classList.add('hidden');
    }
    const modal = document.getElementById('modal-editar-transaccion');
    if (modal) modal.classList.add('hidden');
}


let guardandoEdicion = false;

export async function guardarEdicionTransaccion(e) {
    if (e) {
        e.preventDefault();
        e.stopPropagation();
    }
    if (guardandoEdicion) return;   // un doble clic mandaba dos PUT: el segundo daba 409 y la alarma falsa «cambió en otra pestaña»

    const id = document.getElementById('modal-edit-trans-id').value;
    const fecha = document.getElementById('modal-edit-trans-fecha').value;
    const tipo = document.getElementById('modal-edit-trans-tipo').value;
    const monto = parseFloat(document.getElementById('modal-edit-trans-monto').value);
    const descripcion = document.getElementById('modal-edit-trans-desc').value.trim();
    const categoriaId = Number(document.getElementById('modal-edit-trans-categoria').value) || undefined;

    if (!fecha || isNaN(monto) || monto <= 0 || !tipo) {
        toast("Por favor ingresa una fecha, tipo y monto numérico válido mayor a cero.", 'error');
        return;
    }

    const versionEsperada = Number(document.getElementById('modal-edit-trans-version').value);

    guardandoEdicion = true;
    const btnGuardar = document.querySelector('#modal-editar-transaccion [type="submit"]');
    if (btnGuardar) btnGuardar.disabled = true;
    try {
        const res = await apiFetch(`/api/transacciones/${id}`, {
            method: 'PUT',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ fecha, tipo, monto, descripcion, categoria_id: categoriaId, version_esperada: versionEsperada || undefined })
        });

        if (res.ok) {
            cerrarModalEditarTransaccion();
            await recargar();
        } else if (res.status === 409) {
            // Otra pestaña cambió el movimiento: se cierra el formulario para no pisar ese cambio y se muestra el actual
            cerrarModalEditarTransaccion();
            await recargar();
            const err = await res.json().catch(() => ({}));
            toast(formatErrorDetail(err.detail, "Este movimiento cambió en otra pestaña."), 'error');
        } else {
            const err = await res.json();
            toast(formatErrorDetail(err.detail, "Error al actualizar el movimiento."), 'error');
        }
    } catch (err) {
        toast("Error de red al intentar guardar los cambios.", 'error');
    } finally {
        guardandoEdicion = false;
        if (btnGuardar) btnGuardar.disabled = false;
    }
}


// =============================================================================
// Inicialización de controles
// =============================================================================

function inicializarMovimientos() {
    const tipoForm = document.getElementById('tipo');
    if (tipoForm) tipoForm.addEventListener('change', llenarSelectsCategoria);

    const tipoModal = document.getElementById('modal-edit-trans-tipo');
    if (tipoModal) tipoModal.addEventListener('change', () => llenarSelect('modal-edit-trans-categoria', tipoModal.value, true));

    const catForm = document.getElementById('categoria');
    if (catForm) catForm.addEventListener('change', () => manejarNuevaCategoria(catForm));

    const catModal = document.getElementById('modal-edit-trans-categoria');
    if (catModal) catModal.addEventListener('change', () => manejarNuevaCategoria(catModal));

    ['filtro-ventana', 'filtro-mes', 'filtro-tipo', 'filtro-categoria', 'filtro-buscar'].forEach(id => {
        const el = document.getElementById(id);
        if (!el) return;
        el.addEventListener(el.type === 'search' ? 'input' : 'change', renderTablaMovimientos);
        if (el.type === 'search') el.addEventListener('change', renderTablaMovimientos);
    });
    // El campo de mes vacío muestra «Mes» en vez de su formato nativo
    const filtroMes = document.getElementById('filtro-mes');
    const marcarMes = () => filtroMes?.parentElement?.setAttribute('data-vacio', String(!filtroMes.value));
    filtroMes?.addEventListener('change', marcarMes);
    marcarMes();

    const chkTodos = document.getElementById('chk-mov-todos');
    if (chkTodos) {
        chkTodos.addEventListener('change', (e) => {
            toggleSeleccionarTodosMovimientos(e.target.checked);
        });
    }

    const tbody = document.getElementById('tabla-movimientos');
    if (tbody) {
        tbody.addEventListener('change', (e) => {
            if (e.target && e.target.classList.contains('chk-mov-item')) {
                actualizarSeleccionMovimientos();
            }
        });
    }

    const btnEliminarLote = document.getElementById('btn-eliminar-lote-mov');
    if (btnEliminarLote) {
        btnEliminarLote.addEventListener('click', () => eliminarMovimientosLote(false));
    }

    const btnVaciarTodos = document.getElementById('btn-vaciar-todos-mov');
    if (btnVaciarTodos) {
        btnVaciarTodos.addEventListener('click', () => vaciarTodosLosMovimientos(false));
    }
}

inicializarMovimientos();


// =============================================================================
// 13. EXPOSICIÓN GLOBAL DE FUNCIONES EN WINDOW
// =============================================================================

// =============================================================================
// PASAR UN GASTO A UNA META (y devolverlo a gasto)
// =============================================================================

function movimientoPorId(id) {
    return (estado.cache?.transacciones && estado.cache.transacciones[id]) || (estado.cache?.listaTransacciones || []).find(item => item.id === id);
}

export async function abrirModalPasarAMeta(id) {
    const t = movimientoPorId(id);
    if (!t) return;
    avisoFormulario('pasar-meta-mensaje');
    const confirmarBoton = document.getElementById('pasar-meta-confirmar');
    confirmarBoton.dataset.confirmar = '';
    confirmarBoton.querySelector('span').textContent = 'Pasar a la meta';
    document.getElementById('pasar-meta-id').value = t.id;
    document.getElementById('pasar-meta-version').value = t.version ?? '';
    document.getElementById('pasar-meta-resumen').textContent = `${t.descripcion || 'Gasto'} · ${fechaTabla(t.fecha)} · ${fmtMXN(t.monto)}`;
    const select = document.getElementById('pasar-meta-select');
    select.replaceChildren();
    try {
        const res = await apiFetch('/api/apartados');
        const metas = res.ok ? await res.json() : [];
        for (const m of metas) {
            const op = document.createElement('option');
            op.value = String(m.id);
            op.textContent = `${m.nombre} (${fmtMXN(m.monto_actual)})`;
            select.appendChild(op);
        }
        const efecto = document.getElementById('pasar-meta-efecto');
        const actualizar = () => {
            const m = metas.find(x => String(x.id) === select.value);
            efecto.textContent = m
                ? `La meta «${m.nombre}» pasará de ${fmtMXN(m.monto_actual)} a ${fmtMXN(Number(m.monto_actual) + Number(t.monto))}. Tu efectivo no cambia: ese dinero ya había salido. El movimiento deja de contar como gasto del periodo.`
                : 'Aún no tienes metas. Crea una en Metas para poder pasarle este gasto.';
        };
        select.onchange = () => {
            const b = document.getElementById('pasar-meta-confirmar');
            b.dataset.confirmar = '';
            b.querySelector('span').textContent = 'Pasar a la meta';
            avisoFormulario('pasar-meta-mensaje');
            actualizar();
        };
        actualizar();
        document.getElementById('pasar-meta-confirmar').disabled = metas.length === 0;
    } catch (_) {
        avisoFormulario('pasar-meta-mensaje', 'No se pudieron cargar tus metas. Intenta de nuevo.');
        document.getElementById('pasar-meta-confirmar').disabled = true;
    }
    abrirModalFormulario('modal-pasar-a-meta', 'pasar-meta-select');
}

export function cerrarModalPasarAMeta() {
    cerrarModalFormulario('modal-pasar-a-meta');
    avisoFormulario('pasar-meta-mensaje');
}

export async function confirmarPasarAMeta(e) {
    if (e) { e.preventDefault(); e.stopPropagation(); }
    const id = document.getElementById('pasar-meta-id').value;
    const version = document.getElementById('pasar-meta-version').value;
    const apartado_id = Number(document.getElementById('pasar-meta-select').value);
    if (!id || !apartado_id) return;
    const boton = document.getElementById('pasar-meta-confirmar');
    boton.disabled = true;
    avisoFormulario('pasar-meta-mensaje');
    try {
        const res = await apiFetch(`/api/transacciones/${encodeURIComponent(id)}/pasar-a-meta`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ apartado_id, version_esperada: version === '' ? null : Number(version), confirmar: boton.dataset.confirmar === '1' }),
        });
        if (res.ok) {
            const datos = await res.json();
            cerrarModalPasarAMeta();
            const quitados = (datos.fijos_quitados || []).length ? ` Se quitó: ${datos.fijos_quitados.join(', ')}.` : '';
            toast(`${datos.mensaje} Ahora tiene ${fmtMXN(datos.nuevo_saldo)}.${quitados}`, 'ok');
            await recargar();
        } else {
            const err = await res.json().catch(() => ({}));
            if (res.status === 409 && err.detail && err.detail.codigo === 'requiere_confirmacion') {
                // El gasto cumpliría o rebasaría la meta: se avisa qué pasaría y se pide confirmar con el mismo botón
                avisoFormulario('pasar-meta-mensaje', err.detail.mensaje);
                boton.dataset.confirmar = '1';
                boton.querySelector('span').textContent = 'Pasar de todos modos';
            } else {
                avisoFormulario('pasar-meta-mensaje', formatErrorDetail(err.detail, 'No se pudo pasar el gasto a la meta.'));
            }
        }
    } catch (_) {
        avisoFormulario('pasar-meta-mensaje', 'Error de red al pasar el gasto a la meta.');
    } finally {
        boton.disabled = false;
    }
}

export async function devolverAGasto(id) {
    const t = movimientoPorId(id);
    if (!t) return;
    const ok = await confirmar({
        titulo: 'Devolver a gasto',
        mensaje: `«${t.descripcion || 'Movimiento'}» (${fmtMXN(t.monto)}) dejará de ser un ahorro: la meta bajará ese importe y volverá a contar como gasto del periodo. Tu efectivo no cambia.`,
        aceptar: 'Devolver a gasto',
    });
    if (!ok) return;
    try {
        const res = await apiFetch(`/api/transacciones/${encodeURIComponent(id)}/sacar-de-meta`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ version_esperada: t.version ?? null }),
        });
        if (res.ok) {
            const datos = await res.json();
            toast(datos.mensaje, 'ok');
            await recargar();
        } else {
            const err = await res.json().catch(() => ({}));
            toast(formatErrorDetail(err.detail, 'No se pudo devolver el movimiento a gasto.'), 'error');
        }
    } catch (_) {
        toast('Error de red al devolver el movimiento a gasto.', 'error');
    }
}

export function abrirModalEditarTransaccionPorId(id) {
    const t = (estado.cache?.transacciones && estado.cache.transacciones[id]) || (estado.cache?.listaTransacciones || []).find(item => item.id === id);
    if (!t) return;
    abrirModalEditarTransaccion(t.id, t.fecha, t.monto, t.tipo, t.descripcion, t.categoria_id, t);
}

Object.assign(window, {
    borrarCancelado,
    abrirModalNuevoMovimiento,
    cerrarModalNuevoMovimiento,
    abrirModalEditarTransaccion,
    abrirModalEditarTransaccionPorId,
    abrirModalPasarAMeta,
    cerrarModalPasarAMeta,
    confirmarPasarAMeta,
    devolverAGasto,
    cerrarModalEditarTransaccion,
    eliminarTransaccion,
    guardarEdicionTransaccion,
    actualizarSeleccionMovimientos,
    toggleSeleccionarTodosMovimientos,
    eliminarMovimientosLote,
    vaciarTodosLosMovimientos
});
