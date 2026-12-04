#!/usr/bin/env bash
# Crea la cuenta de servicio "shomer_agent" que usa el agente Telegram para
# hablar con el panel (SHOMER_USER/SHOMER_PASS en /storage/shomer-agent/.env),
# separada del usuario humano "admin". Ver auth_api.py (SHOMER_SERVICE_USERNAME)
# — commit "auth_api: cuenta de servicio del agente separada de admin", 4 dic 2026.
#
# Qué hace, en orden:
#   1. Si "shomer_agent" ya existe en la BD, no toca nada (idempotente).
#   2. Si no existe: genera una contraseña aleatoria, crea el usuario en
#      /storage/db/network_monitor.db con rol admin.
#   3. Agrega SHOMER_SERVICE_USERNAME=shomer_agent a
#      /etc/shomer/shomer-runtime.env (si no está ya).
#   4. Actualiza SHOMER_USER/SHOMER_PASS en /storage/shomer-agent/.env
#      (con backup .bak-fecha antes de tocarlo).
#   5. Reinicia shomer-guardian, shomer-tools y el contenedor shomer-agent.
#   6. Verifica: /health de ambos puertos + login con la cuenta nueva +
#      logs del agente sin errores de autenticación.
#
# Uso: sudo bash tools/crear_cuenta_servicio_agente.sh

set -euo pipefail

DB_PATH="/storage/db/network_monitor.db"
RUNTIME_ENV="/etc/shomer/shomer-runtime.env"
AGENT_ENV="/storage/shomer-agent/.env"
SERVICE_USER="shomer_agent"

if [ "$(id -u)" -ne 0 ]; then
    echo "Este script necesita sudo (edita ${RUNTIME_ENV}, reinicia servicios)." >&2
    echo "Uso: sudo bash tools/crear_cuenta_servicio_agente.sh" >&2
    exit 1
fi

echo "== 1/6 — verificando si '${SERVICE_USER}' ya existe en la BD =="
EXISTE=$(sqlite3 "$DB_PATH" "SELECT COUNT(*) FROM users WHERE username='${SERVICE_USER}';")

if [ "$EXISTE" -gt 0 ]; then
    echo "Ya existe '${SERVICE_USER}' en la BD — no se genera contraseña nueva."
    echo "Si necesitas rotarla, bórrala a mano de la tabla users y vuelve a correr este script."
    NUEVA_CUENTA=0
else
    echo "No existe — creando cuenta de servicio nueva."
    PASSWORD=$(python3 -c "import secrets; print(secrets.token_urlsafe(24))")
    HASH=$(python3 -c "import hashlib,sys; print(hashlib.sha256(sys.argv[1].encode()).hexdigest())" "$PASSWORD")
    sqlite3 "$DB_PATH" "INSERT INTO users (username, password_hash, role) VALUES ('${SERVICE_USER}', '${HASH}', 'admin');"
    NUEVA_CUENTA=1
    echo "Cuenta '${SERVICE_USER}' creada con rol admin."
fi

echo "== 2/6 — verificando SHOMER_SERVICE_USERNAME en ${RUNTIME_ENV} =="
if grep -q "^SHOMER_SERVICE_USERNAME=" "$RUNTIME_ENV" 2>/dev/null; then
    echo "Ya está configurada."
else
    echo "SHOMER_SERVICE_USERNAME=${SERVICE_USER}" >> "$RUNTIME_ENV"
    echo "Agregada SHOMER_SERVICE_USERNAME=${SERVICE_USER} a ${RUNTIME_ENV}."
fi

if [ "$NUEVA_CUENTA" -eq 1 ]; then
    echo "== 3/6 — actualizando ${AGENT_ENV} con las credenciales nuevas =="
    BACKUP="${AGENT_ENV}.bak-$(date +%Y%m%d%H%M%S)"
    cp "$AGENT_ENV" "$BACKUP"
    echo "Backup del .env guardado en ${BACKUP}"
    sed -i "s/^SHOMER_USER=.*/SHOMER_USER=${SERVICE_USER}/" "$AGENT_ENV"
    sed -i "s#^SHOMER_PASS=.*#SHOMER_PASS=${PASSWORD}#" "$AGENT_ENV"
    echo "SHOMER_USER/SHOMER_PASS actualizados en ${AGENT_ENV}."
else
    echo "== 3/6 — cuenta ya existía, no se toca ${AGENT_ENV} (debería tener ya las credenciales correctas) =="
fi

echo "== 4/6 — reiniciando shomer-guardian y shomer-tools =="
systemctl restart shomer-guardian shomer-tools
sleep 3

echo "== 5/6 — recreando shomer-agent (docker restart NO vuelve a leer .env -- hace falta recrear el contenedor) =="
(cd /storage/shomer-agent && docker compose up -d --force-recreate)
sleep 5

echo "== 6/6 — verificación =="
echo "--- /health panel ---"
curl -s http://127.0.0.1:8000/health; echo ""
curl -s http://127.0.0.1:8001/health; echo ""

if [ "$NUEVA_CUENTA" -eq 1 ]; then
    echo "--- login de prueba con la cuenta de servicio ---"
    curl -s -X POST http://127.0.0.1:8000/auth/login \
        -H "Content-Type: application/json" \
        -d "{\"username\":\"${SERVICE_USER}\",\"password\":\"${PASSWORD}\"}" \
        | python3 -c "import sys,json; d=json.load(sys.stdin); print('OK, rol:', d.get('role')) if d.get('token') else print('FALLÓ:', d)"
fi

echo "--- variables realmente cargadas dentro del contenedor ---"
docker exec shomer-agent env 2>/dev/null | grep -E "^SHOMER_USER=|^SHOMER_PASS="

echo "--- logs del agente (últimas 15 líneas) ---"
docker logs shomer-agent --tail 15

echo ""
CARGADO=$(docker exec shomer-agent printenv SHOMER_USER 2>/dev/null)
if [ "$CARGADO" = "$SERVICE_USER" ]; then
    echo "Listo. El contenedor ya corre con SHOMER_USER=${SERVICE_USER}."
else
    echo "¡OJO! El contenedor sigue reportando SHOMER_USER=${CARGADO:-?} (esperado: ${SERVICE_USER})."
    echo "Revisa 'docker compose up -d --force-recreate' en /storage/shomer-agent a mano."
fi
if [ "$NUEVA_CUENTA" -eq 1 ]; then
    echo "Contraseña generada para '${SERVICE_USER}' (guárdala, no se vuelve a mostrar): ${PASSWORD}"
fi
