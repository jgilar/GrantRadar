#!/usr/bin/env bash
# deploy.sh — Despliegue idempotente de GrantRadar en un servidor ARM64 de Oracle Cloud.
#
# Asunciones:
#   - Imagen base ARM64 de familia Debian/Ubuntu (apt) u Oracle Linux/RHEL (dnf).
#     El server de producción es Oracle Linux.
#   - Usuario actual con sudo.
#   - Repo ya clonado en /opt/grant-radar (ver paso 1 de docs/despliegue.md).
#   - .env ya rellenado en /opt/grant-radar/.env.
#
# Uso:
#   sudo bash scripts/deploy.sh

set -euo pipefail

INSTALL_DIR="${INSTALL_DIR:-/opt/grant-radar}"
SERVICE_NAME="grant-radar"
SWAP_FILE="/swapfile"
SWAP_SIZE_GB=2

# Rellenados por detect_os(): "apt" | "dnf".
PKG=""
OS_ID=""
OS_MAJOR=""

log() { echo -e "\033[1;32m[deploy]\033[0m $*"; }
warn() { echo -e "\033[1;33m[deploy]\033[0m $*"; }
err() { echo -e "\033[1;31m[deploy]\033[0m $*" >&2; }

detect_os() {
    # shellcheck disable=SC1091
    . /etc/os-release
    OS_ID="${ID:-desconocido}"
    OS_MAJOR="${VERSION_ID%%.*}"
    if command -v apt-get >/dev/null 2>&1; then
        PKG="apt"
    elif command -v dnf >/dev/null 2>&1; then
        PKG="dnf"
    else
        err "Ni apt-get ni dnf disponibles. SO no soportado: $OS_ID $VERSION_ID"
        exit 1
    fi
    log "SO detectado: $OS_ID $VERSION_ID ($(uname -m)) — gestor de paquetes: $PKG"
}

require_root() {
    if [[ $EUID -ne 0 ]]; then
        err "Este script requiere sudo/root. Reejecuta con: sudo bash $0"
        exit 1
    fi
}

ensure_install_dir() {
    if [[ ! -d "$INSTALL_DIR" ]]; then
        err "No existe $INSTALL_DIR. Clona primero el repo allí."
        exit 1
    fi
    cd "$INSTALL_DIR"
}

ensure_env_file() {
    if [[ ! -f "$INSTALL_DIR/.env" ]]; then
        err "Falta $INSTALL_DIR/.env. Copia .env.example y rellena los valores."
        exit 1
    fi
}

install_docker() {
    if command -v docker >/dev/null 2>&1 && docker compose version >/dev/null 2>&1; then
        log "Docker + compose ya instalados."
        return
    fi
    log "Instalando Docker engine + compose plugin (repo oficial de Docker)..."
    if [[ "$PKG" == "apt" ]]; then
        apt-get update -y
        apt-get install -y ca-certificates curl gnupg
        install -m 0755 -d /etc/apt/keyrings
        curl -fsSL https://download.docker.com/linux/ubuntu/gpg | gpg --dearmor -o /etc/apt/keyrings/docker.gpg
        chmod a+r /etc/apt/keyrings/docker.gpg
        echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.gpg] https://download.docker.com/linux/ubuntu $(lsb_release -cs) stable" \
            > /etc/apt/sources.list.d/docker.list
        apt-get update -y
        apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
    else
        # RHEL family (Oracle Linux, Rocky, Alma). Docker publica bajo
        # linux/centos/<major>; Oracle Linux es binario-compatible.
        # Oracle Linux trae `podman-docker` en appstream, que colisiona con
        # docker-ce: lo quitamos si está presente.
        dnf -y remove podman-docker runc >/dev/null 2>&1 || true
        dnf -y install dnf-plugins-core curl
        local repo_url="https://download.docker.com/linux/centos/docker-ce.repo"
        curl -fsSL "$repo_url" -o /etc/yum.repos.d/docker-ce.repo
        # El .repo usa $releasever; en Oracle Linux resuelve a "10.2" y Docker
        # publica por major ("10") → lo fijamos explícitamente.
        sed -i "s|\$releasever|${OS_MAJOR}|g" /etc/yum.repos.d/docker-ce.repo
        dnf -y install docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
    fi
    systemctl enable --now docker
    log "Docker instalado: $(docker --version)"
}

ensure_swap() {
    # Cualquier swap activo vale (las imágenes de OCI ya traen /.swapfile).
    # Comprobamos que haya swap, no que sea EXACTAMENTE el nuestro: si no,
    # creamos un segundo swapfile redundante en cada SO que ya traiga uno.
    if [[ -n "$(swapon --show --noheadings 2>/dev/null)" ]]; then
        log "Swap ya activo: $(swapon --show --noheadings | awk '{print $1" ("$3")"}' | tr '\n' ' ')"
        return
    fi
    log "Creando swap de ${SWAP_SIZE_GB}GB en $SWAP_FILE (red de seguridad)..."
    fallocate -l "${SWAP_SIZE_GB}G" "$SWAP_FILE"
    chmod 600 "$SWAP_FILE"
    mkswap "$SWAP_FILE"
    swapon "$SWAP_FILE"
    if ! grep -q "$SWAP_FILE" /etc/fstab; then
        echo "$SWAP_FILE none swap sw 0 0" >> /etc/fstab
    fi
}

configure_firewall() {
    if [[ "$PKG" == "apt" ]]; then
        if ! command -v ufw >/dev/null 2>&1; then
            apt-get install -y ufw
        fi
        log "Configurando ufw (SSH + Syncthing TCP/UDP; API/WebDAV/Syncthing-UI quedan en localhost)..."
        ufw --force reset >/dev/null
        ufw default deny incoming
        ufw default allow outgoing
        ufw allow OpenSSH
        # Syncthing necesita 22000 expuesto al exterior para sync directo P2P.
        ufw allow 22000/tcp comment "syncthing-sync"
        ufw allow 22000/udp comment "syncthing-quic"
        ufw allow 21027/udp comment "syncthing-discovery"
        ufw --force enable
        log "Firewall: $(ufw status | head -1)"
        return
    fi

    # RHEL family: firewalld (viene activo en las imágenes de OCI).
    if ! systemctl is-active --quiet firewalld; then
        dnf -y install firewalld
        systemctl enable --now firewalld
    fi
    log "Configurando firewalld (SSH + Syncthing TCP/UDP)..."
    firewall-cmd --permanent --add-service=ssh >/dev/null
    firewall-cmd --permanent --add-port=22000/tcp >/dev/null
    firewall-cmd --permanent --add-port=22000/udp >/dev/null
    firewall-cmd --permanent --add-port=21027/udp >/dev/null
    firewall-cmd --reload >/dev/null
    log "Firewall: zona $(firewall-cmd --get-default-zone) — $(firewall-cmd --list-ports)"
    # AVISO: Docker inserta sus reglas iptables por delante de firewalld, así
    # que un puerto publicado en 0.0.0.0 (webdav 8080, syncthing UI 8384) queda
    # accesible aunque firewalld no lo abra. La contención real es la security
    # list de OCI: mantén ahí solo 22 y 22000 abiertos.
}

ensure_directories() {
    log "Asegurando directorios persistentes..."
    mkdir -p "$INSTALL_DIR/data/"{corpus,corpus_processed,convocatorias,starter_docs,templates,backup,syncthing}
    chown -R 1000:1000 "$INSTALL_DIR/data"
}

ensure_webdav_password() {
    if grep -q '^GRANT_WEBDAV_PASSWORD=$' "$INSTALL_DIR/.env" 2>/dev/null; then
        warn "GRANT_WEBDAV_PASSWORD vacío en .env. Generando uno aleatorio..."
        local pwd
        pwd=$(LC_ALL=C tr -dc 'A-Za-z0-9' </dev/urandom | head -c 24)
        sed -i "s|^GRANT_WEBDAV_PASSWORD=$|GRANT_WEBDAV_PASSWORD=${pwd}|" "$INSTALL_DIR/.env"
        log "Password WebDAV generada: $pwd  (guárdala — la usuaria la necesita en su PC)"
    fi
}

install_systemd_unit() {
    log "Instalando systemd unit (wrapper de docker compose)..."
    cp "$INSTALL_DIR/$SERVICE_NAME.service" "/etc/systemd/system/$SERVICE_NAME.service"
    systemctl daemon-reload
    systemctl enable "$SERVICE_NAME.service"
}

build_and_start() {
    log "Construyendo imagen Docker (puede tardar 2-4 min la primera vez)..."
    cd "$INSTALL_DIR"
    docker compose build --progress=plain
    log "Aplicando migraciones SQLite (init-db)..."
    docker compose run --rm app python -m grant_radar.cli init-db
    log "Levantando stack..."
    systemctl restart "$SERVICE_NAME.service"
}

healthcheck() {
    log "Esperando healthcheck (hasta 60s)..."
    for i in {1..30}; do
        if curl -fsS http://127.0.0.1:8000/health >/dev/null 2>&1; then
            log "Healthcheck OK ✓"
            curl -s http://127.0.0.1:8000/health | sed 's/^/    /'
            return 0
        fi
        sleep 2
    done
    err "Healthcheck no respondió tras 60s. Revisa: docker compose logs --tail=50"
    return 1
}

print_next_steps() {
    cat <<EOF

═══════════════════════════════════════════════════════════════════
  DESPLIEGUE COMPLETADO
═══════════════════════════════════════════════════════════════════
  Estado:  systemctl status $SERVICE_NAME.service
  Logs:    cd $INSTALL_DIR && docker compose logs -f
  Health:  curl http://127.0.0.1:8000/health
  Stop:    systemctl stop $SERVICE_NAME.service
  Restart: systemctl restart $SERVICE_NAME.service

  Próximos pasos manuales:
    1. Rellenar en .env el canal de aviso (sin esto NADIE recibe las
       convocatorias: el run diario las guarda en silencio):
         GRANT_SMTP_USER / GRANT_SMTP_PASSWORD / GRANT_SMTP_FROM / GRANT_NOTIFY_TO
       y luego probar:
         cd $INSTALL_DIR && docker compose run --rm app \\
           python -m grant_radar.cli notify-test
    2. Publicar el panel con Tailscale Funnel (sudo tailscale funnel --bg 8000)
       y poner su URL en GRANT_DASHBOARD_BASE_URL, con GRANT_API_TOKEN.

  NO programes cron: el scheduler interno (APScheduler, M5) ya lanza el
  discovery diario a las 02:30. Un cron encima duplicaría el gasto de Tavily.
═══════════════════════════════════════════════════════════════════
EOF
}

main() {
    require_root
    detect_os
    ensure_install_dir
    ensure_env_file
    ensure_webdav_password
    install_docker
    ensure_swap
    configure_firewall
    ensure_directories
    install_systemd_unit
    build_and_start
    healthcheck
    print_next_steps
}

main "$@"
