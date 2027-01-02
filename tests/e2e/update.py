#!/usr/bin/env python3
"""Atualizar, voltar atrás, versão nova quebrada, queda no meio do backup e driver da placa trocado, com versões reais.

Instala um Sonarr e um Jellyfin antigos e deixa o painel atualizá-los para os atuais, o que
converte os bancos de dados. Uso: update.py [--vpn arquivo.conf] [--part versions|failures|vpn|card]

As partes mexem nas mesmas marcas `latest`: não rode duas ao mesmo tempo, nem com browser.py.
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import time

from password import Stack
from run import PASSWORD, USER, Api, Sandbox, pull

from homelab_wizard.apps.arr import Arr
from homelab_wizard.apps.http import Client

SONARR = {"lscr.io/linuxserver/sonarr": "4.0.15"}
# Este Jellyfin leva até um minuto para desligar, então só entra onde a versão dele importa.
JELLYFIN = {"lscr.io/linuxserver/jellyfin": "10.11.0"}
NEW_PASSWORD = "outra 'senha' #3"
WITH_LOGIN = {"painel", "deluge", "sonarr", "radarr", "prowlarr", "jellyfin", "seerr"}
BROKEN = "hwtest-broken:latest"
VPN_SERVER = "hwtest-wgserver"  # criado por fake-vpn.sh
PORT = 28800
# Uma placa NVIDIA de mentira: sem o link `placa`, o container do Jellyfin não liga, como quando o driver muda com o servidor ligado.
FAKE_CARD = """
import os
from homelab_wizard import compose, system
from homelab_wizard.installer import Installer
build = compose.build
def with_fake_card(*args):
    stack, env = build(*args)
    jellyfin = stack["services"]["jellyfin"]
    assert jellyfin.pop("runtime") == "nvidia"
    jellyfin["environment"] = [e for e in jellyfin["environment"] if not e.startswith("NVIDIA")]
    jellyfin["devices"] = ["{work}/placa:/dev/placa"]
    return stack, env
compose.build = with_fake_card
Installer.step_gpu = lambda self, config: None
system.NVIDIA_LOADED, system.NVIDIA_LIBRARIES = "{work}/driver-em-uso", "{work}/lib/libnvidia-ml.so.1"
system.nvidia_driver_ready = lambda: os.path.exists("{work}/placa")
"""
failures = 0


def docker(*args, **kw):
    return subprocess.run(["docker", *args], check=True, capture_output=True, text=True, **kw).stdout.strip()


def check(name, ok, detail=""):
    global failures
    failures += not ok
    print(("ok     " if ok else "FALHOU ") + name, "" if ok else detail, flush=True)


class Scenario:
    def __init__(self, box, vpn, old, gpu="none"):
        self.box, self.vpn, self.old, self.gpu = box, vpn, old, gpu
        self.shims = f"{box.work}/shims"
        if gpu == "nvidia":
            box.setup = FAKE_CARD.format(work=box.work)

    def install(self):
        self.api = Api(PORT)
        assert self.api("POST", "/api/login", {"code": self.box.start()})["ok"]
        if self.gpu == "nvidia":
            self.driver_in_use("1.0")
        for repo, version in self.old.items():
            pull(f"{repo}:{version}")
            docker("tag", f"{repo}:{version}", f"{repo}:latest")
        system = self.api("GET", "/api/system")
        self.ports = {n: PORT + 1 + i for i, n in enumerate(system["config"]["ports"])}
        w = self.box.work
        body = {"ports": self.ports, "paths": {"data": f"{w}/data", "appdata": f"{w}/appdata"}, "username": USER,
                "password": PASSWORD, "gpu": self.gpu, "services": {n: False for n in ("sonarr_anime", "lidarr", "bazarr", "watchtower")},
                "vpn": {"enabled": bool(self.vpn), "mode": "file"}}
        if self.vpn:
            with open(self.vpn) as f:
                body["vpn_credentials"] = {"conf": f.read()}
        saved = self.api("PUT", "/api/config", body)
        assert "compose" in saved, saved
        self.api("POST", "/api/install")
        assert self.finish()["phase"] == "done"
        with open(f"{w}/state/secrets.json") as f:
            self.sonarr = Arr("sonarr", self.ports["sonarr"], json.load(f)["api_keys"]["sonarr"])

    def finish(self, seconds=900):  # a primeira instalação baixa tudo
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            s = self.api("GET", "/api/install")
            if s["steps"] and not s["running"]:  # sem etapas, o que ficou pela metade ainda vai continuar
                return s
            time.sleep(0.3)
        raise SystemExit("FALHOU: não terminou")

    def login(self):
        self.api = Api(PORT)
        assert self.api("POST", "/api/login", {"username": USER, "password": PASSWORD})["ok"]

    def versions(self):
        jellyfin = Client("jellyfin", self.ports["jellyfin"]).wait("/System/Info/Public", 30, lambda i: "Version" in i)
        return self.sonarr.wait("/system/status", 30)["version"][:6], jellyfin["Version"]

    def tags(self):
        return {t["label"] for t in self.sonarr.get("/tag")}

    def states(self):
        return {s["name"]: s["state"] for s in self.api("GET", "/api/panel")["services"]}

    def all_running(self, seconds=90):
        end = time.monotonic() + seconds
        while set(self.states().values()) != {"running"} and time.monotonic() < end:
            time.sleep(1)
        return set(self.states().values()) == {"running"}

    def started(self):
        ids = docker("ps", "-aq", "--filter", f"label=com.docker.compose.project={self.box.project}").split()
        return set(docker("inspect", "--format", "{{.Id}} {{.State.StartedAt}}", *ids).splitlines())

    def backups(self):
        return self.api("GET", "/api/panel")["backups"]

    def opened_by(self, *passwords):
        stack = Stack(self.box)
        return [stack.opened_by(p, WITH_LOGIN) for p in passwords]

    def job(self, path, body=None):
        started = time.monotonic()
        r = self.api("POST", path, body)
        assert r.get("ok"), r
        s = self.finish()
        steps = " ".join(f"{x['id']}={x.get('seconds', x['status'])}" for x in s["steps"])
        print(f"       {path}: {time.monotonic() - started:.0f}s ({steps})", flush=True)
        return s

    def shim(self, name, script):
        """Comando falso na frente do PATH do assistente, para provocar falhas."""
        os.makedirs(self.shims, exist_ok=True)
        with open(f"{self.shims}/{name}", "w") as f:
            f.write("#!/bin/sh\n" + script)
        os.chmod(f"{self.shims}/{name}", 0o755)

    def serve_with_shims(self):
        self.box.stop()
        self.box.serve({**os.environ, "PATH": f"{self.shims}:{os.environ['PATH']}"})
        self.login()

    def driver_in_use(self, version):
        """O servidor ligou com este driver, e os containers abrem a placa."""
        with open(f"{self.box.work}/driver-em-uso", "w") as f:
            f.write(version)
        os.symlink("/dev/null", f"{self.box.work}/placa")

    def new_driver(self, version):
        """Os comandos com que o Ubuntu o atualizaria: o que está em uso ainda é o de antes, e nenhum container novo abre a placa."""
        library = f"{self.box.work}/lib/libnvidia-ml.so"
        return f"mkdir -p {self.box.work}/lib; touch {library}.{version}; ln -sfn {library}.{version} {library}.1; rm -f {self.box.work}/placa"

    def reboot(self, version):
        """O servidor reinicia: o driver instalado entra em uso, e o painel liga de novo."""
        self.box.stop()
        self.driver_in_use(version)
        self.serve_with_shims()

    # ------------------------------------------------------------

    def update_and_back(self):
        old = self.versions()
        check(f"instalação usa a versão que já estava no servidor {old}", old == ("4.0.15", "10.11.0"), old)
        self.sonarr.post("/tag", {"label": "antes"})
        capa = f"{self.box.work}/appdata/sonarr/MediaCover/teste.txt"
        os.makedirs(os.path.dirname(capa), exist_ok=True)
        with open(capa, "w") as f:
            f.write("capa")

        unnamed = set(docker("images", "-q", "-f", "dangling=true").split())
        s = self.job("/api/panel/update")
        new = self.versions()
        check(f"atualizou {new}", not s["error"] and new[0] > old[0] and int(new[1].split(".")[0]) > 10, (s["error"], new))
        check("ajustes continuam depois de atualizar", "antes" in self.tags())
        saved = self.backups()
        check(f"um backup, {saved[0]['size'] / 1e6:.1f} MB", len(saved) == 1
              and {"sonarr", "jellyfin"} <= set(saved[0]["changed"]), saved)
        s = self.job("/api/panel/update")
        check("sem versão nova, não faz outro backup", s["steps"][1].get("note") == "up_to_date" and len(self.backups()) == 1, s)

        change = {"current_password": PASSWORD, "new_password": NEW_PASSWORD}
        s = self.job("/api/panel/password", change)
        got = self.opened_by(PASSWORD, NEW_PASSWORD)
        check("trocou a senha", not s["error"] and got == [set(), WITH_LOGIN], (s["error"], got))
        check("o painel sabe que o backup tem outra", self.backups()[0]["other_password"])

        self.sonarr.post("/tag", {"label": "depois"})
        s = self.job("/api/panel/restore", {"id": saved[0]["id"]})
        back = self.versions()
        check(f"voltou {back}", not s["error"] and back == old, (s["error"], back))
        check("ajustes são os de antes", self.tags() & {"antes", "depois"} == {"antes"}, self.tags())
        got = self.opened_by(PASSWORD, NEW_PASSWORD)
        check("a senha também, no painel e nos serviços", s["steps"][0].get("note") == "old_password" and got == [WITH_LOGIN, set()], got)
        s = self.job("/api/panel/password", change)
        got = self.opened_by(PASSWORD, NEW_PASSWORD)
        check("a troca funciona nas versões antigas", not s["error"] and got == [set(), WITH_LOGIN], (s["error"], got))
        left = set(docker("images", "-q", "-f", "dangling=true").split()) - unnamed
        check("a versão desfeita não fica ocupando disco", not left, left)
        check("capas não se perderam", os.path.exists(capa))
        check("todos os serviços no ar", set(self.states().values()) == {"running"}, self.states())

        config = self.api("GET", "/api/system")["config"]
        config["quality"] = "720p"
        assert "compose" in self.api("PUT", "/api/config", {**config, "current_password": NEW_PASSWORD})
        self.job("/api/install")
        check("mudar uma opção não atualiza os serviços", self.versions() == old, self.versions())

    def broken_release(self):
        docker("build", "-q", "-t", BROKEN, "-", input='FROM alpine:3.22\nCMD ["false"]\n')
        real = subprocess.run(["which", "docker"], capture_output=True, text=True).stdout.strip()
        self.shim("docker", f'case " $* " in *" compose "*" pull "*) '
                            f"exec {real} tag {BROKEN} lscr.io/linuxserver/sonarr:latest;; esac\nexec {real} \"$@\"\n")
        self.serve_with_shims()
        before = self.versions()
        s = self.job("/api/panel/update")
        check("versão quebrada é percebida", s["error"] and s["error"]["error"] == "update_unhealthy"
              and s["error"]["params"]["services"] == "sonarr", s["error"])
        states = self.states()
        check("os outros serviços seguem no ar", {v for k, v in states.items() if k != "sonarr"} == {"running"}, states)
        s = self.job("/api/panel/restore", {"id": self.backups()[0]["id"]})
        check("voltar conserta", not s["error"] and self.versions() == before, s["error"])

    def update_without_vpn(self):
        """O provedor sai do ar e a pessoa clica em atualizar."""
        before = self.versions()
        # O WireGuard roda no kernel: parar o processo do servidor não derrubaria o túnel.
        docker("exec", VPN_SERVER, "ip", "link", "set", "wg0", "down")
        try:
            s = self.job("/api/panel/update")
        finally:
            docker("exec", VPN_SERVER, "ip", "link", "set", "wg0", "up")
        check("sem VPN, o erro fala da VPN", s["error"] and s["error"]["error"] == "vpn_failed", s["error"])
        check("mesmo assim, tudo ligado", set(self.states().values()) == {"running"}, self.states())
        online = False
        for _ in range(60):
            online = subprocess.run(["docker", "compose", "-p", self.box.project, "exec", "-T", "deluge", "curl", "-s", "-m", "3",
                                     "https://1.1.1.1/cdn-cgi/trace"], capture_output=True).returncode == 0
            if online:
                break
            time.sleep(1)
        check("quando a VPN volta, o Deluge volta sozinho", online)
        s = self.job("/api/panel/restore", {"id": self.backups()[0]["id"]})
        check("dá para voltar depois disso", not s["error"] and self.versions() == before, s["error"])

    def power_loss(self):
        """Mata o assistente com os serviços parados, como numa queda de energia."""
        before = self.versions()
        count = len(self.backups())
        self.shim("tar", "exec sleep 299.7\n")
        self.serve_with_shims()
        assert self.api("POST", "/api/panel/update").get("ok")
        for _ in range(200):
            running = docker("ps", "-q", "--filter", f"label=com.docker.compose.project={self.box.project}")
            if not running:
                break
            time.sleep(0.3)
        check("serviços parados durante o backup", not running)
        self.box.stop(kill=True)
        subprocess.run(["pkill", "-f", r"^sleep 299\.7$"], check=False)
        os.unlink(f"{self.shims}/tar")
        os.unlink(f"{self.shims}/docker")
        self.box.serve()
        self.login()
        s = self.finish()
        check("religou sozinho ao voltar", not s["error"] and set(self.states().values()) == {"running"}, (s, self.states()))
        check("na versão de antes, porque o backup não terminou", self.versions() == before, self.versions())
        check("backup incompleto não aparece", len(self.backups()) == count)

    def driver_updated(self):
        """O Ubuntu atualiza o driver da placa com o servidor ligado."""
        work, real = self.box.work, {name: shutil.which(name) for name in ("systemctl", "tar")}
        self.shim("systemctl", f'[ "$1" = reboot ] && exec touch {work}/reiniciou\nexec {real["systemctl"]} "$@"\n')
        self.serve_with_shims()  # daqui em diante, o pedido de reinício não chega a este computador
        before = self.started()
        check("com a placa em ordem, nada a avisar", self.api("GET", "/api/panel")["card"] is None and self.all_running(), self.states())
        subprocess.run(self.new_driver("2.0"), shell=True, check=True)
        card = self.api("GET", "/api/panel")["card"]
        check("o driver muda: o painel avisa, e tudo segue no ar", card == "reboot" and self.all_running(), (card, self.states()))
        got = [self.api("POST", f"/api/panel/{path}", {"service": "jellyfin"}).get("error") for path in ("restart", "update")]
        check("nada para o Jellyfin, que não ligaria de novo", got == ["gpu_outdated"] * 2 and self.started() == before, got)
        # O Watchtower, por exemplo, troca o container por conta própria.
        subprocess.run(["docker", "compose", "-p", self.box.project, "up", "-d", "--no-deps", "--force-recreate", "jellyfin"],
                       cwd=f"{work}/stack", capture_output=True)
        check("parado, só ele espera a placa", {n: s for n, s in self.states().items() if s != "running"} == {"jellyfin": "no_card"}, self.states())
        check("o botão reinicia o servidor", self.api("POST", "/api/reboot").get("ok") and os.path.exists(f"{work}/reiniciou"))
        self.reboot("2.0")
        check("depois disso, ele volta sozinho", self.all_running(), self.states())

        before = self.versions()
        self.shim("tar", f'{self.new_driver("3.0")}\nexec {real["tar"]} "$@"\n')  # o driver muda com tudo parado para o backup
        s = self.job("/api/panel/update")
        os.unlink(f"{self.shims}/tar")
        check("no meio de uma atualização, o erro fala da placa", s["error"] and s["error"]["error"] == "gpu_outdated", s["error"])
        check("e os outros serviços voltam", {n: s for n, s in self.states().items() if s != "running"} == {"jellyfin": "no_card"}, self.states())
        saved = {"id": self.backups()[0]["id"]}
        got = self.api("POST", "/api/panel/restore", saved).get("error")
        check("voltar também espera o reinício", got == "gpu_outdated", got)
        self.reboot("3.0")
        check("depois dele, o Jellyfin volta", self.all_running(), self.states())
        s = self.job("/api/panel/restore", saved)
        check("e dá para voltar à versão de antes", not s["error"] and self.versions() == before, s["error"])


def versions(s):
    s.update_and_back()


def failures_part(s):
    s.broken_release()
    s.power_loss()


def vpn(s):
    s.update_without_vpn()


def card(s):
    s.driver_updated()


PARTS = {"versions": (versions, {**SONARR, **JELLYFIN}), "failures": (failures_part, SONARR), "vpn": (vpn, SONARR), "card": (card, SONARR)}


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--vpn")
    p.add_argument("--part", choices=PARTS)
    a = p.parse_args()
    for name in [a.part] if a.part else [n for n in PARTS if n != "vpn" or a.vpn]:
        print(f"== {name}", flush=True)
        run, old = PARTS[name]
        box = Sandbox("hwupdate", PORT)
        try:
            scenario = Scenario(box, a.vpn, old, "nvidia" if name == "card" else "none")
            scenario.install()
            run(scenario)
        finally:
            box.clean()
            subprocess.run(["docker", "rmi", BROKEN], capture_output=True)
    print("falhas:", failures)
    return failures > 0


if __name__ == "__main__":
    sys.exit(main())
