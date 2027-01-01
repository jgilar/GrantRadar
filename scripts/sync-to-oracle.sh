#!/usr/bin/env bash
# sync-to-oracle.sh — Despliegue incremental a Oracle Cloud.
#
# Pre-requisitos en tu PC dev:
#   - alias SSH `grant-radar` configurado en ~/.ssh/config apuntando al server
#   - rsync instalado
#
# Pre-requisitos en el server (one-time, ya hechos en este despliegue):
#   - bash scripts/deploy.sh ejecutado
#   - systemd unit grant-radar.service instalada
#   - .env y data/ poblados en /home/opc/grant-radar/
#
# Uso:
#   ./scripts/sync-to-oracle.sh                # rsync sin rebuild (cambios en yml/config)
#   ./scripts/sync-to-oracle.sh --build        # rsync + rebuild de la imagen app
#   ./scripts/sync-to-oracle.sh --build --no-restart  # solo rebuild, no reinicia el stack
#
# Lo que hace:
#   1. rsync de los ficheros relevantes al server (excluye caches, .venv, data/, .env)
#   2. Si --build: rebuild de la imagen grant-radar:latest
#   3. systemctl restart grant-radar.service
#   4. Verifica /health antes de salir

set -euo pipefail

# Destino propio, si no es el de por defecto: `.deploy.env`, que no se versiona.
LOCAL_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck disable=SC1091
[ -f "$LOCAL_DIR/.deploy.env" ] && . "$LOCAL_DIR/.deploy.env"

REMOTE="${REMOTE:-grant-radar}"
SERVICE="${SERVICE:-grant-radar.service}"
# Canónico: /opt/grant-radar (lo asumen deploy.sh, docs/despliegue.md y el
# WorkingDirectory de la systemd unit). El directorio pertenece a opc para que
# el rsync no necesite sudo.
REMOTE_DIR="${REMOTE_DIR:-/opt/grant-radar}"

DO_BUILD=false
DO_RESTART=true

for arg in "$@"; do
    case "$arg" in
        --build) DO_BUILD=true ;;
        --no-restart) DO_RESTART=false ;;
        -h|--help)
            grep '^# ' "$0" | sed 's/^# \?//'
            exit 0
            ;;
        *)
            echo "Argumento desconocido: $arg" >&2
            exit 1
            ;;
    esac
done

log() { echo -e "\033[1;32m[sync]\033[0m $*"; }
warn() { echo -e "\033[1;33m[sync]\033[0m $*"; }
err() { echo -e "\033[1;31m[sync]\033[0m $*" >&2; }

log "Local: $LOCAL_DIR"
log "Remote: $REMOTE:$REMOTE_DIR"

# Sin variables GRANT_ la app arrancaría sin claves ni correo, y /health daría ok.
# En el primer despliegue aún no hay .env, y entonces no hay nada que mirar.
if ! ssh "$REMOTE" "[ ! -f $REMOTE_DIR/.env ] || grep -q '^GRANT_' $REMOTE_DIR/.env"; then
    err "El .env del servidor no tiene variables GRANT_. No subo nada."
    exit 1
fi

# rsync — incluye source, config y plantillas; excluye datos personales y caches.
# IMPORTANTE: NO sincroniza .env (cada entorno tiene el suyo) ni data/ (datos del server).
rsync -avz --delete \
    --exclude='.venv/' \
    --exclude='data/' \
    --exclude='.env' \
    --exclude='.deploy.env' \
    --exclude='__pycache__/' \
    --exclude='.pytest_cache/' \
    --exclude='.ruff_cache/' \
    --exclude='.git/' \
    --exclude='*.pyc' \
    --include='Dockerfile' \
    --include='docker-compose.yml' \
    --include='webdav.yaml' \
    --include='pyproject.toml' \
    --include='uv.lock' \
    --include='.python-version' \
    --include='.dockerignore' \
    --include='src/***' \
    --include='*' \
    "$LOCAL_DIR/" \
    "$REMOTE:$REMOTE_DIR/"

log "rsync OK"

# Comandos remotos
if $DO_BUILD; then
    log "Rebuild de la imagen app..."
    ssh "$REMOTE" "cd $REMOTE_DIR && sudo docker compose build app --progress=plain"
fi

if $DO_RESTART; then
    log "Reiniciando $SERVICE..."
    ssh "$REMOTE" "sudo systemctl restart $SERVICE"
    sleep 5

    log "Verificando /health..."
    HEALTH=$(ssh "$REMOTE" "curl -fsS http://127.0.0.1:8000/health")
    echo "$HEALTH" | python3 -m json.tool 2>/dev/null || echo "$HEALTH"

    STATUS=$(echo "$HEALTH" | python3 -c "import sys,json; print(json.load(sys.stdin).get('status','?'))")
    if [ "$STATUS" = "ok" ]; then
        log "✓ Stack saludable"
    else
        warn "Stack en estado: $STATUS — revisa logs con: ssh $REMOTE 'cd $REMOTE_DIR && sudo docker compose logs --tail=50'"
        exit 1
    fi
else
    log "(Skip restart — usa --no-restart no estaba activo)"
fi

log "Deploy completado"
