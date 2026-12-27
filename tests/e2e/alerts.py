#!/usr/bin/env python3
"""Os avisos no celular, recebidos por um servidor ntfy local: a VPN cai e volta, e um disco enche.

Uso: alerts.py [--vpn arquivo.conf de fake-vpn.sh]; sem a VPN, só a parte do disco.
O disco é de verdade, mas pequeno e em memória, dentro de um container.

Não rode junto com browser.py: os dois usam o mesmo servidor ntfy de teste.
"""
import argparse
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
VPN_SERVER = "hwtest-wgserver"  # criado por fake-vpn.sh
PORT = 28700
SECONDS = 2  # entre as conferências; na vida real, um minuto
failures = 0


def check(name, ok, detail=""):
    global failures
    failures += not ok
    print(("ok     " if ok else "FALHOU ") + name, "" if ok else detail, flush=True)


def until(call, ready, seconds):
    end = time.monotonic() + seconds
    while not ready(value := call()) and time.monotonic() < end:
        time.sleep(0.5)
    return value


def vpn(conf):
    from run import PASSWORD, USER, Api, Ntfy, Sandbox
    box = Sandbox("hwalert", PORT)
    with Ntfy() as phone:
        try:
            subprocess.run([sys.executable, f"{HERE}/run.py", "--minimal", "--keep", "--vpn", conf, "--project", box.project,
                            "--base-port", str(PORT)], check=True, stdout=subprocess.DEVNULL)
            box.stop_kept()
            box.setup = f"{Ntfy.SETUP}; alerts.EVERY = {SECONDS}"
            box.serve()
            api = Api(PORT)
            assert api("POST", "/api/login", {"username": USER, "password": PASSWORD})["ok"]
            check("desligados até a pessoa ativar", api("GET", "/api/panel")["alerts"] is None)
            assert api("POST", "/api/panel/alerts", {"on": True})["ok"]
            topic = api("GET", "/api/panel")["alerts"]
            got = lambda: [m["title"] for m in phone.received(topic)]  # noqa: E731
            assert api("POST", "/api/panel/alerts/test")["ok"]
            check("o aviso de teste chega", got() == ["Aviso de teste"], got())
            health = lambda: next(s["health"] for s in api("GET", "/api/panel")["services"] if s["name"] == "gluetun")  # noqa: E731
            if until(health, "healthy".__eq__, 90) != "healthy":
                raise SystemExit("FALHOU: a VPN não conectou")

            def server(state):
                # O WireGuard roda no kernel: parar o processo do servidor não derrubaria o túnel.
                subprocess.run(["docker", "exec", VPN_SERVER, "ip", "link", "set", "wg0", state], check=True)
            server("down")
            try:
                # Sozinho, o gluetun insiste por uns 3 minutos antes de admitir a queda; ao ligar, ele percebe na hora.
                subprocess.run(["docker", "restart", f"{box.project}-gluetun-1"], check=True, stdout=subprocess.DEVNULL)
                until(health, "unhealthy".__eq__, 60)
                until(got, lambda titles: len(titles) > 1, 30)
                check("a VPN caiu", got() == ["Aviso de teste", "A VPN caiu"], got())
                box.stop()
                box.serve()
                time.sleep(SECONDS * 8)
                check("o mesmo problema não avisa de novo, nem ao reiniciar", len(got()) == 2, got())
            finally:
                server("up")
            started = time.monotonic()
            until(got, lambda titles: len(titles) > 2, 150)
            check(f"a VPN voltou ({time.monotonic() - started:.0f}s)", got()[2:] == ["A VPN voltou"], got())
            sent = phone.received(topic)
            check("a queda toca na hora; a volta, sem pressa", [m.get("priority") for m in sent[1:]] == [4, 3], sent)
            print("       " + sent[1]["message"])
        finally:
            box.clean()


def disk():
    from run import Ntfy
    with Ntfy():
        return subprocess.run(["docker", "run", "--rm", "--network", f"container:{Ntfy.NAME}", "--tmpfs", "/midias:size=100m",
                               "-e", "INSIDE=1", "-v", f"{os.path.dirname(os.path.dirname(HERE))}:/w:ro", "-w", "/tmp", "python:3.10-alpine",
                               "sh", "-c", "pip install -q --root-user-action ignore --disable-pip-version-check pyyaml && python3 /w/tests/e2e/alerts.py"]).returncode


def inside():
    """Dentro do container: enche e esvazia /midias, que tem 100 MB, e lê o que o celular receberia."""
    import types
    sys.path[:0] = ["/w", HERE]
    from run import Ntfy

    from homelab_wizard import alerts
    from homelab_wizard.state import DEFAULT_CONFIG, Store, merge
    phone = Ntfy()
    phone.URL = alerts.SERVER = "http://127.0.0.1"
    alerts.EVERY = 0.2
    store = Store("/tmp/state")
    store.set_phase("done", applied=merge(DEFAULT_CONFIG, {"paths": {"data": "/midias/data", "appdata": "/opt"}}))
    os.mkdir("/midias/data")
    alerts.turn_on(store)
    alerts.Watcher(store, types.SimpleNamespace(running=False)).start()
    topic = store.get("alerts")["topic"]

    def fill(mb):
        """Ocupa o disco até sobrar o tanto pedido e devolve os textos dos avisos sobre ele."""
        size = (100 - mb) * 2**20
        with open("/midias/filme", "ab") as f:  # sem esvaziar no meio: a vigilância veria o disco vazio
            if size > f.tell():
                os.posix_fallocate(f.fileno(), 0, size)
            else:
                f.truncate(size)
        time.sleep(1.5)
        return [m["message"].split(" no ")[0] for m in phone.received(topic) if m["title"].startswith("Disco das")]
    seen = [len(fill(mb)) for mb in (50, 11, 9, 8, 7)]
    check("avisa uma vez quando sobra menos de 10%", seen == [0, 0, 1, 1, 1], seen)
    seen = fill(4)
    check("avisa de novo quando o espaço cai à metade", len(seen) == 2 and seen[1] == "Restam só 4 MB", seen)
    seen = [len(fill(mb)) for mb in (11, 9, 30, 9)]
    check("depois de abrir espaço, volta a avisar", seen == [2, 2, 2, 3], seen)


def main():
    global failures
    if os.environ.get("INSIDE"):
        inside()
        return failures > 0
    p = argparse.ArgumentParser()
    p.add_argument("--vpn")
    a = p.parse_args()
    failures += disk()
    if a.vpn:
        vpn(a.vpn)
    print("falhas:", failures)
    return failures > 0


if __name__ == "__main__":
    sys.exit(main())
