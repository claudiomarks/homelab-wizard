#!/usr/bin/env bash
# Roda o install.sh em um Ubuntu com systemd dentro de um container sem privilégios.
# O daemon do Docker não sobe ali dentro; o alvo do teste é o instalador e o serviço.
# Uso: install-in-container.sh 24.04
set -euo pipefail
version=${1:-24.04}
name=hwtest-install-${version/./}
root=$(cd "$(dirname "$0")/../.." && pwd)
trap 'docker rm -f "$name" >/dev/null 2>&1 || true' EXIT
docker build -q -t "hwtest-systemd:$version" - >/dev/null <<DOCKER
FROM ubuntu:$version
RUN apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq systemd systemd-sysv sudo iproute2 >/dev/null
RUN useradd -m -u 1001 pessoa
CMD ["/sbin/init"]
DOCKER
docker rm -f "$name" >/dev/null 2>&1 || true
docker run -d --name "$name" --cgroupns private --security-opt writable-cgroups=true \
  --tmpfs /run --tmpfs /run/lock --tmpfs /tmp -v "$root:/src:ro" "hwtest-systemd:$version" >/dev/null
inside() { docker exec "$name" "$@"; }
for _ in $(seq 40); do
  [[ "$(inside systemctl is-system-running 2>/dev/null)" =~ running|degraded ]] && break
  sleep 0.5
done
inside env SUDO_UID=1001 bash /src/install.sh
echo "--- verificações"
inside systemctl is-active homelab-wizard.service
inside systemctl is-enabled homelab-wizard.service
inside docker compose version
inside stat -c '%a %U %n' /var/lib/homelab-wizard /var/lib/homelab-wizard/secrets.json /opt/homelab-wizard/homelab_wizard/server.py
code=$(inside homelab-wizard code)
inside curl -fsS -c /tmp/jar -H 'Content-Type: application/json' -d "{\"code\":\"$code\"}" http://127.0.0.1:7575/api/login; echo
inside curl -fsS -b /tmp/jar http://127.0.0.1:7575/api/system | python3 -c '
import json, sys
s = json.load(sys.stdin)
print(s["os"]["name"], "root:", s["root"], "dono:", s["config"]["puid"], s["config"]["pgid"])'
echo "--- segunda execução (atualização)"
inside env SUDO_UID=1001 bash /src/install.sh | tail -4
echo "--- remoção"
inside bash /src/install.sh --uninstall
inside sh -c '! test -e /opt/homelab-wizard && ! test -e /usr/local/bin/homelab-wizard && test -e /var/lib/homelab-wizard && echo "limpo, estado mantido"'
