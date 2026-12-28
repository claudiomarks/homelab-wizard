#!/usr/bin/env bash
# Instala o Homelab Wizard em um Ubuntu Server e mostra o endereço da página.
#
#   sudo bash install.sh               instala ou atualiza
#   sudo bash install.sh --uninstall   remove a ferramenta (a stack e as mídias ficam)
#
# Tudo fica dentro de main() para que um download interrompido não execute nada pela metade.
set -euo pipefail

REPO="${HOMELAB_WIZARD_REPO:-claudiomarks/homelab-wizard}"
REF="${HOMELAB_WIZARD_REF:-main}"
PORT="${HOMELAB_WIZARD_PORT:-7575}"
APP_DIR=/opt/homelab-wizard
STATE_DIR=/var/lib/homelab-wizard
UNIT=/etc/systemd/system/homelab-wizard.service
BIN=/usr/local/bin/homelab-wizard

say() { printf '\033[1m%s\033[0m\n' "$*"; }
die() { printf '\033[31mErro:\033[0m %s\n' "$*" >&2; exit 1; }

uninstall() {
  systemctl disable --now homelab-wizard.service 2>/dev/null || true
  rm -f "$UNIT" "$BIN"
  rm -rf "$APP_DIR"
  systemctl daemon-reload
  say "Homelab Wizard removido."
  echo "Seus serviços continuam rodando. As configurações da ferramenta ficaram em $STATE_DIR."
}

apt_install() {
  # O Ubuntu Server enche a tela de avisos em inglês sobre o que reiniciar; só interessam se algo falhar.
  local output
  output=$(DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a \
    apt-get -o DPkg::Lock::Timeout=300 install -y -qq "$@" 2>&1) || { printf '%s\n' "$output" >&2; return 1; }
}

install_docker() {
  if docker compose version >/dev/null 2>&1; then
    if [[ "$(readlink -f "$(command -v docker)")" == */snap/* ]]; then
      die "o Docker instalado pelo snap não enxerga pastas em /mnt. Remova com 'sudo snap remove docker' e rode de novo."
    fi
    return
  fi
  if command -v docker >/dev/null; then
    die "há um Docker instalado sem o plugin Compose. Instale o pacote docker-compose-plugin (ou docker-compose-v2) e rode de novo."
  fi
  say "Instalando o Docker"
  install -m 0755 -d /etc/apt/keyrings
  curl -fsSL "https://download.docker.com/linux/ubuntu/gpg" -o /etc/apt/keyrings/docker.asc
  chmod a+r /etc/apt/keyrings/docker.asc
  local codename
  # shellcheck disable=SC1091
  codename=$(. /etc/os-release && echo "${UBUNTU_CODENAME:-$VERSION_CODENAME}")
  echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu $codename stable" \
    > /etc/apt/sources.list.d/docker.list
  apt-get -o DPkg::Lock::Timeout=300 update -qq
  apt_install docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
}

fetch_app() {
  local source=""
  TMP=$(mktemp -d)
  trap 'rm -rf "$TMP"' EXIT
  # Rodando de dentro do repositório clonado, usa os arquivos locais.
  if [[ -n "${BASH_SOURCE[0]:-}" && -f "$(dirname "${BASH_SOURCE[0]}")/homelab_wizard/__main__.py" ]]; then
    source=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
  else
    say "Baixando o Homelab Wizard"
    curl -fsSL "https://codeload.github.com/$REPO/tar.gz/$REF" | tar -xz -C "$TMP" --strip-components=1 \
      || die "não foi possível baixar github.com/$REPO."
    source=$TMP
  fi
  [[ -f "$source/homelab_wizard/__main__.py" ]] || die "o pacote baixado está incompleto."
  rm -rf "$APP_DIR.new"
  install -d -m 0755 "$APP_DIR.new"
  cp -R "$source/homelab_wizard" "$APP_DIR.new/"
  find "$APP_DIR.new" -name __pycache__ -type d -prune -exec rm -rf {} +
  chown -R root:root "$APP_DIR.new"
  chmod -R u=rwX,go=rX "$APP_DIR.new"
  rm -rf "$APP_DIR"
  mv "$APP_DIR.new" "$APP_DIR"
}

write_service() {
  local uid=$1 gid=$2
  cat > "$BIN" <<WRAPPER
#!/bin/sh
cd $APP_DIR && exec python3 -m homelab_wizard "\$@"
WRAPPER
  chmod 0755 "$BIN"
  cat > "$UNIT" <<SERVICE
[Unit]
Description=Homelab Wizard: montagem e painel do media server
After=network-online.target docker.service
Wants=network-online.target

[Service]
ExecStart=$BIN serve --port $PORT --uid $uid --gid $gid
Restart=on-failure
RestartSec=3
UMask=0022

[Install]
WantedBy=multi-user.target
SERVICE
  systemctl daemon-reload
  systemctl enable -q homelab-wizard.service
  systemctl restart homelab-wizard.service
}

main() {
  [[ $EUID -eq 0 ]] || die "rode com sudo: sudo bash install.sh"
  [[ -d /run/systemd/system ]] || die "este sistema não usa systemd."
  if [[ "${1:-}" == "--uninstall" ]]; then uninstall; return; fi
  [[ $# -eq 0 ]] || die "opção desconhecida: $1"
  [[ "$PORT" =~ ^[0-9]+$ ]] || die "porta inválida: $PORT"
  # shellcheck disable=SC1091
  [[ "$(. /etc/os-release && echo "$ID")" == ubuntu ]] || die "esta ferramenta foi feita para o Ubuntu Server."

  # Dono das mídias: quem chamou o sudo; se foi o próprio root, o primeiro usuário comum.
  local uid gid
  uid=${SUDO_UID:-$(awk -F: '$3 >= 1000 && $3 < 60000 { print $3; exit }' /etc/passwd)}
  [[ -n "$uid" && "$uid" != 0 ]] || die "crie um usuário comum antes: adduser nome"
  gid=$(getent passwd "$uid" | cut -d: -f4)

  say "Preparando o sistema"
  apt-get -o DPkg::Lock::Timeout=300 update -qq
  apt_install ca-certificates curl pciutils python3 python3-yaml tzdata
  install_docker
  fetch_app
  write_service "$uid" "$gid"

  local ready=
  for _ in $(seq 40); do
    if curl -fs -o /dev/null "http://127.0.0.1:$PORT/api/session"; then ready=1; break; fi
    sleep 0.5
  done
  [[ -n "$ready" ]] || die "a página não iniciou. Veja o motivo com: sudo journalctl -u homelab-wizard"

  local address
  address=$(ip -4 route get 192.0.2.1 2>/dev/null | sed -n 's/.* src \([0-9.]*\).*/\1/p')
  echo
  if [[ "$(curl -fs "http://127.0.0.1:$PORT/api/session")" == *'"installed": true'* ]]; then
    say "Homelab Wizard atualizado. Abra http://${address:-IP-DO-SERVIDOR}:$PORT"
  else
    say "Pronto. Em outro computador da mesma rede, abra:"
    echo
    echo "    http://${address:-IP-DO-SERVIDOR}:$PORT"
    echo "    Código de instalação: $("$BIN" code)"
    echo
  fi
  if command -v ufw >/dev/null && [[ "$(ufw status 2>/dev/null)" == "Status: active"* ]]; then
    echo "O firewall está ligado. Se a página não abrir, libere a porta: sudo ufw allow $PORT/tcp"
  fi
}

main "$@"
