#!/usr/bin/env python3
"""O gluetun aceita o que geramos para cada provedor de VPN?

Usa credenciais falsas e containers sem rede: só a validação de configuração roda,
nada é enviado aos provedores.
"""
import base64
import concurrent.futures
import os
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from homelab_wizard import vpn  # noqa: E402
from homelab_wizard.catalog import GLUETUN_IMAGE, VPN_PROVIDERS  # noqa: E402
from run import pull  # noqa: E402

# O gluetun só valida a configuração se houver rota padrão. Esta não leva a lugar nenhum.
FAKE_ROUTE = ("ip link add dummy0 type dummy && ip addr add 10.9.9.2/24 dev dummy0 && ip link set dummy0 up && "
              "ip route add default via 10.9.9.1 && exec /gluetun-entrypoint")
KEY = base64.b64encode(b"k" * 32).decode()


def try_provider(provider, kind, countries):
    """Mensagem de recusa do gluetun, ou None se ele aceitou a configuração."""
    given = {"private_key": KEY, "preshared_key": KEY, "addresses": "10.64.0.2/32",
             "user": "p1234567", "password": "senha-falsa"}
    env = vpn.provider_env({"provider": provider, "type": kind, "countries": countries}, given)
    name = f"hwtest-provider-{provider.replace(' ', '-')}-{kind}-{len(countries)}"
    with tempfile.NamedTemporaryFile("w") as f:
        f.write("".join(f"{k}={v}\n" for k, v in env.items()))
        f.flush()
        subprocess.run(["docker", "run", "-d", "--name", name, "--network", "none", "--cap-add", "NET_ADMIN",
                        "--device", "/dev/net/tun", "--env-file", f.name, "--entrypoint", "sh", GLUETUN_IMAGE, "-c",
                        FAKE_ROUTE], check=True, capture_output=True)
    try:
        for _ in range(40):
            time.sleep(0.5)
            r = subprocess.run(["docker", "logs", name], capture_output=True, text=True)
            log = r.stdout + r.stderr
            if "Settings summary" in log:
                return None
            if "ERROR" in log:
                return log.split("ERROR", 1)[1].splitlines()[0].strip()
        return "sem resposta"
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)


def main():
    pull(GLUETUN_IMAGE)
    cases = [(p, k, c) for p, kinds in VPN_PROVIDERS.items() for k in kinds for c in ("", "Netherlands")]
    with concurrent.futures.ThreadPoolExecutor(6) as pool:
        results = list(pool.map(lambda c: try_provider(*c), cases))
    for (provider, kind, countries), problem in zip(cases, results):
        print("FALHOU" if problem else "ok    ", provider, kind, countries, (problem or "")[:220])
    return any(results)


if __name__ == "__main__":
    sys.exit(main())
