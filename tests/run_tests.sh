#!/usr/bin/env bash
# Ejecuta toda la batería de pruebas en un contenedor efímero (no toca el contenedor en producción ni data/).
# Corre todas las suites aunque una falle, muestra un resumen y sale con 1 si alguna falló.
# Uso: ./tests/run_tests.sh
# El registro de fallos de todas las suites queda en .logs_pruebas/app.log (resumen: python3 scripts/resumen_logs.py .logs_pruebas).
set -euo pipefail
cd "$(dirname "$0")/.."

IMAGEN="${TEST_IMAGE:-python:3.11-slim}"
rm -rf "$PWD/.logs_pruebas" && mkdir -p "$PWD/.logs_pruebas"
estado_docker=0
docker run --rm -v "$PWD":/src:ro -v "$PWD/.logs_pruebas":/logs_pruebas -e FINANZAS_LOG_DIR=/logs_pruebas -e JWT_SECRET_KEY="$(printf 'k%.0s' {1..48})" "$IMAGEN" bash -c '
  if ! pip install -q --no-cache-dir -r /src/requirements.txt httpx hypothesis >/tmp/pip.log 2>&1; then
    echo "ERROR: no se pudieron instalar las dependencias (pip)"; tail -5 /tmp/pip.log; exit 1
  fi
  cp -r /src /tmp/app && cd /tmp/app
  estado=0
  paso() {
    echo "== $1 =="
    shift
    "$@" || estado=1
  }
  paso reglas               ./scripts/verificar_reglas.sh
  paso test_finanzas        python3 test_finanzas.py
  paso test_migraciones     python3 tests/test_migraciones.py
  paso test_mercado         python3 tests/test_mercado.py
  paso test_acciones        python3 tests/test_acciones.py
  paso test_api_aislamiento python3 tests/test_api_aislamiento.py
  paso test_escenario_api   python3 tests/test_escenario_api.py
  paso test_durabilidad     python3 tests/test_durabilidad.py
  paso test_api_rutas       python3 tests/test_api_rutas.py
  paso test_observabilidad  python3 tests/test_observabilidad.py
  paso test_seguridad_login python3 tests/test_seguridad_login.py
  paso test_limite_cuerpo   python3 tests/test_limite_cuerpo.py
  paso test_comentarios     python3 tests/test_comentarios.py
  paso test_asistente       python3 tests/test_asistente.py
  paso test_telegram        python3 tests/test_telegram.py
  paso test_asistente_web   python3 tests/test_asistente_web.py
  paso test_modelos         python3 tests/test_modelos.py
  paso test_fijos_metas     python3 tests/test_fijos_metas.py
  paso test_periodo_actual  python3 tests/test_periodo_actual.py
  paso test_periodos_bordes python3 tests/test_periodos_bordes.py
  paso test_propiedades     python3 tests/test_propiedades.py
  paso test_core_casos      python3 tests/test_core_casos.py
  paso test_notificaciones  python3 tests/test_notificaciones.py
  paso test_tarea_programada python3 tests/test_tarea_programada.py
  echo
  if [ "$estado" -eq 0 ]; then echo "RESULTADO: todas las suites OK"; else echo "RESULTADO: hay suites con fallos"; fi
  exit "$estado"
' || estado_docker=$?
echo "Registro de fallos de esta ejecución: .logs_pruebas/app.log (resumen: python3 scripts/resumen_logs.py .logs_pruebas)"
exit "$estado_docker"
