#!/usr/bin/env bash
# Servidor WireGuard descartável para testar o caminho da VPN sem contratar um provedor.
# Uso: fake-vpn.sh up <arquivo.conf de saída> | down
set -euo pipefail
NAME=hwtest-wgserver
NET=hwtest-wan
PORT=51999
# O Docker isola uma bridge da outra; por isso o cliente chega pela porta publicada no endereço do host
# nesta rede, que não fica visível na rede local. Ele fica fora das faixas que o Docker escolhe sozinho:
# na máquina virtual de vm.py, que tem o próprio Docker, uma delas apontaria para outro lugar.
HOST_IP=10.77.0.1
case "${1:-}" in
  up)
    out=${2:?informe o arquivo de saída}
    docker network create --subnet "${HOST_IP%.*}.0/24" --gateway "$HOST_IP" "$NET" >/dev/null
    docker run -d --name "$NAME" --network "$NET" --cap-add NET_ADMIN \
      -p "$HOST_IP:$PORT:51820/udp" \
      --sysctl net.ipv4.ip_forward=1 alpine:3.22 sh -c '
        apk add -q --no-progress wireguard-tools-wg iptables iproute2 &&
        cd /tmp && umask 077 &&
        wg genkey > s.key && wg pubkey < s.key > s.pub &&
        wg genkey > c.key && wg pubkey < c.key > c.pub &&
        ip link add wg0 type wireguard && ip addr add 10.99.0.1/24 dev wg0 &&
        wg set wg0 listen-port 51820 private-key s.key peer "$(cat c.pub)" allowed-ips 10.99.0.2/32 &&
        ip link set wg0 up &&
        iptables -t mangle -A FORWARD -p tcp --tcp-flags SYN,RST SYN -j TCPMSS --clamp-mss-to-pmtu &&
        iptables -t nat -A POSTROUTING -s 10.99.0.0/24 -o eth0 -j MASQUERADE &&
        touch ready && exec sleep infinity' >/dev/null
    for _ in $(seq 40); do docker exec "$NAME" test -f /tmp/ready 2>/dev/null && break; sleep 0.5; done
    umask 077
    cat > "$out" <<CONF
[Interface]
PrivateKey = $(docker exec "$NAME" cat /tmp/c.key)
Address = 10.99.0.2/32
DNS = 1.1.1.1

[Peer]
PublicKey = $(docker exec "$NAME" cat /tmp/s.pub)
AllowedIPs = 0.0.0.0/0
Endpoint = $HOST_IP:$PORT
CONF
    echo "$HOST_IP:$PORT" ;;
  down) docker rm -f "$NAME" >/dev/null 2>&1 || true; docker network rm "$NET" >/dev/null 2>&1 || true ;;
  *) echo "uso: $0 up <saida.conf> | down" >&2; exit 2 ;;
esac
