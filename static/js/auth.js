/**
 * static/js/auth.js - Autenticación, login, sesión y recuperación de contraseña.
 */

import { abrirModalEditarMiPerfil, cargarDatosAdmin } from './admin.js';
import { apiFetch, cargarTiposCambio, estado, recargar, toast, formatErrorDetail } from './core.js';
import { renderMenuUsuario } from './menu_usuario.js';
import { cambiarPestana } from './ui.js';
import { confirmar } from './confirmar.js';


// =============================================================================
// 3. AUTENTICACIÓN, LOGIN Y PURGA DE SESIÓN
// =============================================================================

/**
 * En la edición Comunitaria no hay landing page: redirige directamente al login.
 */
export function mostrarVistaLanding() {
    mostrarVistaLogin();
}


/**
 * Muestra la vista de login y oculta la app principal.
 */
export function mostrarVistaLogin(errorMsg = '') {
    const vistaLogin = document.getElementById('vista-login');
    const vistaApp = document.getElementById('vista-app');
    const loginError = document.getElementById('login-error');

    if (vistaLogin) vistaLogin.classList.remove('hidden');
    if (vistaApp) vistaApp.classList.add('hidden');

    if (loginError) {
        if (errorMsg) {
            loginError.textContent = errorMsg;
            loginError.classList.remove('hidden');
        } else {
            loginError.classList.add('hidden');
        }
    }
    const inputUser = document.getElementById('login-username');
    if (inputUser) setTimeout(() => {
        // Solo se enfoca el usuario si la persona aún no tocó nada. Antes se enfocaba siempre a los 80 ms: si ya estaba en la
        // contraseña (o un autocompletador escribía en ella), el foco saltaba al usuario y la contraseña se tecleaba allí.
        const activo = document.activeElement;
        if (!activo || activo === document.body) inputUser.focus();
    }, 80);
}


/**
 * Acción principal al pulsar "Ingresar a la Plataforma" en la Landing Page.
 * Si el usuario ya cuenta con una sesión activa y validada, ingresa directamente
 * al dashboard; si no, muestra el formulario de inicio de sesión.
 */
export function ingresarOAcceder() {
    const token = localStorage.getItem('jwt_token');
    const userJson = localStorage.getItem('user_info');
    if (token && (estado.usuarioActual || userJson)) {
        try {
            const user = estado.usuarioActual || JSON.parse(userJson);
            establecerSesionActiva(user, token);
            return;
        } catch (e) {}
    }
    mostrarVistaLogin();
}


/**
 * Verifica el estado inicial de navegación:
 * En la edición Comunitaria, si existe token válido entra al dashboard;
 * en caso contrario, muestra directamente la pantalla de inicio de sesión.
 */
export async function verificarSesionInicial() {
    const token = localStorage.getItem('jwt_token');

    if (!token) {
        mostrarVistaLogin();
        return;
    }

    // Si mientras espera a /auth/me se abre una sesión (o se cierra), la respuesta ya no le corresponde
    const generacion = estado.generacionSesion;
    const vigente = () => generacion === estado.generacionSesion;

    try {
        const res = await apiFetch('/auth/me');
        if (!vigente()) return;
        if (res.ok) {
            const data = await res.json();
            if (!vigente()) return;
            establecerSesionActiva(data.user, token);
            return;
        } else if (res.status === 401 || res.status === 403) {
            // Token vencido o cuenta suspendida: se dice por qué se pide entrar de nuevo. El mensaje va a cerrarSesionLimpia:
            // sin él, la edición con landing manda a la portada y la explicación se pierde
            cerrarSesionLimpia("Tu sesión ha expirado o tu cuenta ha sido suspendida.");
            return;
        } else {
            // Un fallo del servidor (5xx) no es una sesión inválida: el token se conserva, como con un fallo de red
            mostrarVistaLogin("Error al verificar la sesión con el servidor.");
            return;
        }
    } catch (e) {
        if (!vigente()) return;
        if (e && e.message === "No autorizado") {  // apiFetch no avisa en el arranque (aún no hay sesión): se explica aquí
            cerrarSesionLimpia("Tu sesión ha expirado o tu cuenta ha sido suspendida.");
            return;
        }
        mostrarVistaLogin("Error al verificar la sesión con el servidor.");
        return;
    }
}


/**
 * Configura la UI para el usuario autenticado y carga sus datos.
 */
export function establecerSesionActiva(user, token) {
    estado.generacionSesion++;
    estado.usuarioActual = user;
    localStorage.setItem('jwt_token', token);
    localStorage.setItem('user_info', JSON.stringify(user));

    const vistaLogin = document.getElementById('vista-login');
    const vistaApp = document.getElementById('vista-app');
    if (vistaLogin) vistaLogin.classList.add('hidden');
    if (vistaApp) vistaApp.classList.remove('hidden');

    // La dirección de la app es /app: si ya está ahí no se le agrega «#app» (quedaba /app#app); desde la raíz o el login se pasa a /app
    if (window.location.pathname.toLowerCase().replace(/\/+$/, '') !== '/app') {
        history.pushState(null, '', '/app');
    } else if (window.location.hash) {
        history.replaceState(null, '', '/app');
    }

    // Datos de la persona en el botón y el menú de usuario
    renderMenuUsuario(user);

    // Pestaña de administración: visible estrictamente para rol admin
    const btnTabAdmin = document.getElementById('btn-tab-admin');
    if (btnTabAdmin) {
        btnTabAdmin.classList.toggle('hidden', !((user.role === 'admin')));
    }

    // Si un usuario no admin tiene guardada la pestaña admin, redirigir al resumen
    if (user.role !== 'admin') {
        const pestanaGuardada = localStorage.getItem('active_tab');
        if (pestanaGuardada === 'tab-admin') {
            cambiarPestana('tab-dashboard');
        }
    }

    // Contraseña que ya no cumple la regla: el servidor solo deja cambiarla, así que no se piden datos hasta entonces
    if (user.debe_cambiar_clave) {
        abrirModalEditarMiPerfil();
        return;
    }

    // Cargar datos financieros del tenant
    cargarTiposCambio();
    recargar();

    // Si es administrador, precargar datos de gestión
    if (user.role === 'admin') {
        cargarDatosAdmin();
    }

    document.dispatchEvent(new CustomEvent('sesion-activa'));   // la burbuja del asistente se monta si el servidor dice que está disponible
}


/**
 * Maneja el envío del formulario de login.
 */
export async function iniciarSesion(e) {
    e.preventDefault();
    const usernameInput = document.getElementById('login-username');
    const passwordInput = document.getElementById('login-password');
    const loginError = document.getElementById('login-error');
    const btnSubmit = document.getElementById('btn-login-submit');

    const username = usernameInput.value.trim();
    const password = passwordInput.value;

    if (!username || !password) return;

    const textoBoton = btnSubmit.textContent;
    btnSubmit.disabled = true;
    btnSubmit.textContent = 'Verificando credenciales...';
    if (loginError) loginError.classList.add('hidden');

    try {
        const res = await fetch('/auth/login', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ username, password })
        });

        const data = await res.json();

        if (res.ok && data.access_token) {
            usernameInput.value = '';
            passwordInput.value = '';
            establecerSesionActiva(data.user, data.access_token);
        } else {
            loginError.textContent = data.detail || 'Usuario o contraseña incorrectos.';
            loginError.classList.remove('hidden');
        }
    } catch (err) {
        loginError.textContent = 'Error de conexión con el servidor.';
        loginError.classList.remove('hidden');
    } finally {
        btnSubmit.disabled = false;
        btnSubmit.textContent = textoBoton;
    }
}


/**
 * Cierre de sesión voluntario por parte del usuario.
 */
export async function logoutUsuario() {
    if (await confirmar({ titulo: 'Cerrar sesión', mensaje: '¿Deseas cerrar tu sesión actual?', aceptar: 'Cerrar sesión' })) {
        // Se avisa al servidor para que este token deje de valer (borrarlo del navegador no lo invalida); si no llega, la sesión igual se cierra aquí
        const token = localStorage.getItem('jwt_token');
        if (token) fetch('/auth/logout', { method: 'POST', headers: { Authorization: `Bearer ${token}` }, keepalive: true }).catch(() => {});
        cerrarSesionLimpia();
    }
}


/**
 * Purga completa de sesión y aislamiento total de memoria:
 * 1. Elimina tokens de localStorage.
 * 2. Destruye instancias activas de Chart.js.
 * 3. Vacía variables de memoria y tablas del DOM.
 * 4. Muestra la pantalla de login para evitar contaminación visual entre cuentas.
 */
export function cerrarSesionLimpia(errorMsg = '') {
    estado.generacionSesion++;
    // 1. Eliminar persistencia local
    localStorage.removeItem('jwt_token');
    localStorage.removeItem('user_info');
    estado.usuarioActual = null;

    // 2. Destruir instancias de Chart.js
    if (estado.graficas.barras) {
        estado.graficas.barras.destroy();
        estado.graficas.barras = null;
    }
    if (estado.graficas.dona) {
        estado.graficas.dona.destroy();
        estado.graficas.dona = null;
    }
    if (estado.graficas.categorias) {
        estado.graficas.categorias.destroy();
        estado.graficas.categorias = null;
    }

    // 3. Limpiar elementos del DOM
    const tMov = document.getElementById('tabla-movimientos');
    if (tMov) tMov.innerHTML = '';

    const tInv = document.getElementById('tabla-inversiones');
    if (tInv) tInv.innerHTML = '';

    const tApt = document.getElementById('contenedor-apartados');
    if (tApt) tApt.innerHTML = '';

    const lMes = document.getElementById('lista-historial-periodos');
    if (lMes) lMes.innerHTML = '';

    const tAdm = document.getElementById('tabla-usuarios-admin');
    if (tAdm) tAdm.innerHTML = '';

    // La memoria de la pantalla y los bloques que dependen de la cuenta: si la siguiente carga fallara o tardara, esos restos
    // se verían como suyos (movimientos, metas, fijos, el resumen y el encabezado de «libre hasta tu cobro» de la cuenta anterior)
    estado.cache = { transacciones: {}, listaTransacciones: [], listaCanceladas: [], categorias: [], inversiones: {}, usuarios: {}, ventana: null, apartados: [], recurrentes: [] };
    estado.resumen = null;
    ['cinta-periodos', 'fijos-periodos', 'fijos-pausados', 'pres-pagos-lista', 'periodo-eventos', 'pres-ingreso-equivalentes',
     'periodo-inicio', 'periodo-fin', 'periodo-cobro'].forEach(id => { const el = document.getElementById(id); if (el) el.innerHTML = ''; });
    ['periodo-libre', 'periodo-disponible'].forEach(id => { const el = document.getElementById(id); if (el) el.textContent = '$0.00'; });
    const diasFaltan = document.getElementById('periodo-dias');
    if (diasFaltan) diasFaltan.textContent = '0 días';
    const ingresoBase = document.getElementById('pres-ingreso-base');
    if (ingresoBase) ingresoBase.value = '';
    // Un modal abierto (con una contraseña escrita, un QR) se cierra con su propio botón, que limpia lo suyo
    document.querySelectorAll('.modal-overlay[role="dialog"]:not(.hidden):not(#modal-confirmar)').forEach(m => m.querySelector('.btn-modal-close')?.click());

    // Restablecer etiquetas numéricas a cero
    document.querySelectorAll('[id^="lbl-dash-"], [id^="lbl-inv-"], [id^="lbl-fijos-"], #lbl-apartados-total-acum').forEach(el => {
        el.textContent = '$0.00';
    });

    // Ocultar botón de admin y restablecer pestaña por defecto
    const btnTabAdmin = document.getElementById('btn-tab-admin');
    if (btnTabAdmin) btnTabAdmin.classList.add('hidden');
    cambiarPestana('tab-dashboard');

    document.dispatchEvent(new CustomEvent('sesion-cerrada'));   // la burbuja del asistente desaparece con la sesión

    // 4. Mostrar pantalla de login
    mostrarVistaLogin(errorMsg);
}


// =============================================================================
// 12.1 RECUPERACIÓN DE CONTRASEÑA POR EMAIL
// =============================================================================

export let identificadorRecuperacionEnProceso = '';


export function abrirModalRecuperarPassword() {
    const modal = document.getElementById('modal-recuperar-password');
    if (!modal) return;
    
    const formPaso1 = document.getElementById('form-solicitar-codigo');
    const formPaso2 = document.getElementById('form-restablecer-password');
    if (formPaso1) {
        formPaso1.reset();
        formPaso1.classList.remove('hidden');
    }
    if (formPaso2) {
        formPaso2.reset();
        formPaso2.classList.add('hidden');
    }
    
    const inputLoginUser = document.getElementById('login-username');
    const inputIdentifier = document.getElementById('recuperar-identifier');
    if (inputLoginUser && inputIdentifier && inputLoginUser.value.trim()) {
        inputIdentifier.value = inputLoginUser.value.trim();
    }
    
    identificadorRecuperacionEnProceso = '';
    modal.classList.remove('hidden');
    if (inputIdentifier) inputIdentifier.focus();
}


export function aceptarAvisoCorreoAdmin() {
    sessionStorage.setItem('admin_email_warning_dismissed', '1');
    const banner = document.getElementById('admin-banner-email-warning');
    if (banner) banner.classList.add('hidden');
}


export function cerrarModalRecuperarPassword() {
    const modal = document.getElementById('modal-recuperar-password');
    if (modal) modal.classList.add('hidden');
}


export function volverAPaso1Recuperacion() {
    const formPaso1 = document.getElementById('form-solicitar-codigo');
    const formPaso2 = document.getElementById('form-restablecer-password');
    if (formPaso1) formPaso1.classList.remove('hidden');
    if (formPaso2) formPaso2.classList.add('hidden');
    const inputIdentifier = document.getElementById('recuperar-identifier');
    if (inputIdentifier) inputIdentifier.focus();
}


export async function enviarSolicitudCodigo(e) {
    e.preventDefault();
    const inputIdentifier = document.getElementById('recuperar-identifier');
    const btnSubmit = document.getElementById('btn-enviar-codigo');
    const identifier = inputIdentifier ? inputIdentifier.value.trim() : '';

    if (!identifier) {
        toast('Por favor, ingresa tu usuario o correo electrónico.', 'error');
        return;
    }

    identificadorRecuperacionEnProceso = identifier;

    if (btnSubmit) {
        btnSubmit.disabled = true;
        btnSubmit.innerHTML = '<span>Enviando código...</span>';
    }

    try {
        const res = await fetch('/auth/forgot-password', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ identifier })
        });
        
        const data = await res.json();
        
        if (res.ok) {
            const formPaso1 = document.getElementById('form-solicitar-codigo');
            const formPaso2 = document.getElementById('form-restablecer-password');
            if (formPaso1) formPaso1.classList.add('hidden');
            if (formPaso2) {
                formPaso2.reset();
                formPaso2.classList.remove('hidden');
                const inputCodigo = document.getElementById('recuperar-codigo');
                if (inputCodigo) inputCodigo.focus();
            }
        } else if (res.status === 503) {
            const formPaso1 = document.getElementById('form-solicitar-codigo');
            const formPaso2 = document.getElementById('form-restablecer-password');
            const alertaNoConfigurado = document.getElementById('alerta-email-no-configurado');
            if (formPaso1) formPaso1.classList.add('hidden');
            if (formPaso2) formPaso2.classList.add('hidden');
            if (alertaNoConfigurado) alertaNoConfigurado.classList.remove('hidden');
        } else {
            toast(formatErrorDetail(data.detail, 'Hubo un error al procesar la solicitud.'), 'error');
        }
    } catch (err) {
        console.error('Error al solicitar código:', err);
        toast('Error de conexión con el servidor.', 'error');
    } finally {
        if (btnSubmit) {
            btnSubmit.disabled = false;
            btnSubmit.innerHTML = '<span>Enviar Código</span>';
        }
    }
}


export async function enviarRestablecerPassword(e) {
    e.preventDefault();
    const codigoInput = document.getElementById('recuperar-codigo');
    const passInput = document.getElementById('recuperar-nuevo-password');
    const passConfirmInput = document.getElementById('recuperar-confirmar-password');
    const btnSubmit = document.getElementById('btn-confirmar-reset');

    const code = codigoInput ? codigoInput.value.trim() : '';
    const new_password = passInput ? passInput.value : '';
    const confirm_password = passConfirmInput ? passConfirmInput.value : '';

    if (!code || code.length !== 6) {
        toast('Ingresa el código numérico de 6 dígitos que te enviamos.', 'error');
        return;
    }
    if (new_password.length < 8) {
        toast('La nueva contraseña debe tener al menos 8 caracteres.', 'error');
        return;
    }
    if (new_password !== confirm_password) {
        toast('Las contraseñas no coinciden. Por favor verifícalas.', 'error');
        return;
    }

    if (btnSubmit) {
        btnSubmit.disabled = true;
        btnSubmit.innerHTML = '<span>Restableciendo...</span>';
    }

    try {
        const res = await fetch('/auth/reset-password', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                identifier: identificadorRecuperacionEnProceso,
                code,
                new_password
            })
        });

        const data = await res.json();

        if (res.ok) {
            toast(data.mensaje || '¡Contraseña actualizada con éxito! Ya puedes iniciar sesión.', 'ok');
            cerrarModalRecuperarPassword();
            const inputLoginUser = document.getElementById('login-username');
            const inputLoginPass = document.getElementById('login-password');
            if (inputLoginUser) inputLoginUser.value = identificadorRecuperacionEnProceso;
            if (inputLoginPass) {
                inputLoginPass.value = '';
                inputLoginPass.focus();
            }
        } else {
            toast(formatErrorDetail(data.detail, 'No se pudo restablecer la contraseña. Verifica el código.'), 'error');
        }
    } catch (err) {
        console.error('Error al restablecer contraseña:', err);
        toast('Error de conexión con el servidor.', 'error');
    } finally {
        if (btnSubmit) {
            btnSubmit.disabled = false;
            btnSubmit.innerHTML = '<span>Restablecer Contraseña</span>';
        }
    }
}

/**
 * Muestra u oculta la contraseña del login. Solo cambia el tipo del campo y el estado del botón.
 */
export function alternarVerClave(btnEl) {
    const campo = btnEl.closest('.campo-clave')?.querySelector('input');
    if (!campo) return;
    const mostrar = campo.type === 'password';
    campo.type = mostrar ? 'text' : 'password';
    btnEl.setAttribute('aria-pressed', mostrar ? 'true' : 'false');
    btnEl.setAttribute('aria-label', mostrar ? 'Ocultar contraseña' : 'Mostrar contraseña');
}

Object.assign(window, {
    abrirModalRecuperarPassword,
    alternarVerClave,
    aceptarAvisoCorreoAdmin,
    cerrarModalRecuperarPassword,
    enviarRestablecerPassword,
    enviarSolicitudCodigo,
    ingresarOAcceder,
    iniciarSesion,
    logoutUsuario,
    mostrarVistaLanding,
    mostrarVistaLogin,
    volverAPaso1Recuperacion
});


// Cambió la contraseña débil: ahora sí se entra a la app
document.addEventListener('clave-cambiada', () => {
    if (estado.usuarioActual) establecerSesionActiva(estado.usuarioActual, localStorage.getItem('jwt_token'));
});
document.addEventListener('clave-pendiente-cancelada', () => cerrarSesionLimpia('Para entrar necesitas cambiar tu contraseña.'));
