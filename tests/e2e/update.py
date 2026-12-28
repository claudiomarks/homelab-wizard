#!/usr/bin/env python3
"""Atualizar, voltar atrás, versão nova quebrada e queda no meio do backup, com versões reais.

Instala um Sonarr e um Jellyfin antigos e deixa o painel atualizá-los para os atuais, o que
converte os bancos de dados. Uso: update.py [--vpn arquivo.conf] [--part versions|failures|vpn]

As partes mexem nas mesmas marcas `latest`: não rode duas ao mesmo tempo, nem com browser.py.
"""
import argparse
import json
import os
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
failures = 0


def docker(*args, **kw):
    return subprocess.run(["docker", *args], check=True, capture_output=True, text=True, **kw).stdout.strip()


def check(name, ok, detail=""):
    global failures
    failures += not ok
    print(("ok     " if ok else "FALHOU ") + name, "" if ok else detail, flush=True)


class Scenario:
    def __init__(self, box, vpn, old):
        self.box, self.vpn, self.old = box, vpn, old
        self.shims = f"{box.work}/shims"

    def install(self):
        self.api = Api(PORT)
        assert self.api("POST", "/api/login", {"code": self.box.start()})["ok"]
        for repo, version in self.old.items():
            pull(f"{repo}:{version}")
            docker("tag", f"{repo}:{version}", f"{repo}:latest")
        system = self.api("GET", "/api/system")
        self.ports = {n: PORT + 1 + i for i, n in enumerate(system["config"]["ports"])}
        w = self.box.work
        body = {"ports": self.ports, "paths": {"data": f"{w}/data", "appdata": f"{w}/appdata"}, "username": USER,
                "password": PASSWORD, "services": {n: False for n in ("sonarr_anime", "lidarr", "bazarr", "watchtower")},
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


def versions(s):
    s.update_and_back()


def failures_part(s):
    s.broken_release()
    s.power_loss()


def vpn(s):
    s.update_without_vpn()


PARTS = {"versions": (versions, {**SONARR, **JELLYFIN}), "failures": (failures_part, SONARR), "vpn": (vpn, SONARR)}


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
            scenario = Scenario(box, a.vpn, old)
            scenario.install()
            run(scenario)
        finally:
            box.clean()
            subprocess.run(["docker", "rmi", BROKEN], capture_output=True)
    print("falhas:", failures)
    return failures > 0


if __name__ == "__main__":
    sys.exit(main())
