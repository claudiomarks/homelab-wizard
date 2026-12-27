#!/usr/bin/env python3
"""Instalação completa contra o Docker local, em projeto, portas e pastas próprios.

Não encosta em outras stacks: nada de container_name, portas altas em sequência e
Watchtower desligado. Uso: run.py [--vpn arquivo.conf] [--gpu nvidia] [--quality 2160p] [--keep] [--minimal]
"""
import argparse
import http.cookiejar
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
from homelab_wizard.catalog import GLUETUN_IMAGE, SERVICES  # noqa: E402

USER, PASSWORD = "teste", "uma senha 'dificil' $9"


class Api:
    def __init__(self, port):
        self.base = f"http://127.0.0.1:{port}"
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))

    def __call__(self, method, path, body=None):
        data = None if method == "GET" else json.dumps(body or {}).encode()
        req = urllib.request.Request(self.base + path, data, {"Content-Type": "application/json"}, method=method)
        try:
            return json.load(self.opener.open(req, timeout=150))
        except urllib.error.HTTPError as e:
            return {"status": e.code, **json.load(e)}


def image_ids(names):
    """{imagem: id local} das que já existem nesta máquina."""
    out = {}
    for name in names:
        r = subprocess.run(["docker", "image", "inspect", name, "--format", "{{.Id}}"], capture_output=True, text=True)
        if r.returncode == 0:
            out[name] = r.stdout.strip()
    return out


def restore_tags(before):
    """O Compose sempre rebaixa tags `latest`. Devolve as que outra stack daqui já usava."""
    for name, old in before.items():
        new = image_ids([name]).get(name)
        if new != old:
            subprocess.run(["docker", "tag", old, name], check=True)
            if new:
                subprocess.run(["docker", "rmi", new], capture_output=True)  # a que o teste baixou


class Sandbox:
    """Assistente de teste com projeto Docker, portas e pastas próprios."""

    def __init__(self, project, base_port):
        self.project, self.port = project, base_port
        self.work = os.path.expanduser(f"~/.cache/homelab-wizard-e2e/{project}")
        self.snapshot = f"{self.work}/images.json"
        self.server = None

    def clean(self):
        if self.server:
            self.server.terminate()
        subprocess.run(["docker", "compose", "-p", self.project, "down", "-v", "--remove-orphans"], capture_output=True)
        if os.path.exists(self.snapshot):
            with open(self.snapshot) as f:
                restore_tags(json.load(f))
        # O gluetun grava como root; um container descartável apaga só esta pasta de teste.
        if os.path.isdir(self.work):
            subprocess.run(["docker", "run", "--rm", "-v", f"{self.work}:/w", "alpine:3.22", "sh", "-c",
                            "rm -rf /w/* /w/.[!.]*"], check=True)
            shutil.rmtree(self.work)

    def start(self):
        """Sobe o assistente do zero e devolve o código de instalação."""
        self.clean()
        os.makedirs(self.work)
        with open(self.snapshot, "w") as f:
            json.dump(image_ids([GLUETUN_IMAGE, *{s["image"] for s in SERVICES.values()}]), f)
        wizard = [sys.executable, "-m", "homelab_wizard"]
        state = ["--state-dir", f"{self.work}/state"]
        code = subprocess.run([*wizard, "code", *state], cwd=ROOT, check=True, capture_output=True, text=True).stdout.strip()
        self.server = subprocess.Popen(
            [*wizard, "serve", *state, "--stack-dir", f"{self.work}/stack", "--project", self.project, "--port",
             str(self.port), "--host", "127.0.0.1", "--uid", str(os.getuid()), "--gid", str(os.getgid())],
            cwd=ROOT, start_new_session=True, stdout=subprocess.DEVNULL, stderr=open(f"{self.work}/server.log", "w"))
        for _ in range(50):
            try:
                Api(self.port)("GET", "/api/session")
                break
            except OSError:
                time.sleep(0.1)
        return code


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--vpn")
    p.add_argument("--gpu", default="none")
    p.add_argument("--quality", default="1080p")
    p.add_argument("--project", default="hwtest")
    p.add_argument("--base-port", type=int, default=28000)
    p.add_argument("--minimal", action="store_true")
    p.add_argument("--keep", action="store_true", help="deixa tudo no ar para inspeção")
    p.add_argument("--clean", action="store_true", help="só remove o que um teste anterior deixou")
    a = p.parse_args()
    box = Sandbox(a.project, a.base_port)
    work = box.work
    if a.clean:
        box.clean()
        return 0
    code = box.start()
    api = Api(a.base_port)
    ok = False
    try:
        assert api("GET", "/api/system")["error"] == "login_required"
        assert api("POST", "/api/login", {"code": code})["ok"]
        system = api("GET", "/api/system")
        ports = {n: a.base_port + 1 + i for i, n in enumerate(system["config"]["ports"])}
        config = {
            "language": "pt-BR", "timezone": "America/Sao_Paulo", "gpu": a.gpu, "ports": ports,
            "quality": a.quality,
            "paths": {"data": f"{work}/data", "appdata": f"{work}/appdata"},
            "services": {n: not a.minimal for n in ("sonarr_anime", "lidarr", "bazarr")} | {"watchtower": False},
            "vpn": {"enabled": bool(a.vpn), "mode": "file"}, "username": USER, "password": PASSWORD,
        }
        if a.vpn:
            config["vpn"]["forwarded_port"] = a.base_port + 90
            config["vpn_credentials"] = {"conf": open(a.vpn).read()}
        saved = api("PUT", "/api/config", config)
        assert "compose" in saved, saved
        assert api("POST", "/api/install").get("ok")
        seen, printed = 0, set()
        while True:
            s = api("GET", f"/api/install?since={seen}")
            seen = s["log"][-1][0] if s["log"] else seen
            for step in s["steps"]:
                if step["status"] in ("done", "failed", "reboot") and step["id"] not in printed:
                    printed.add(step["id"])
                    print(f"{step['status']:7} {step['id']} {step.get('seconds', '')}s {step.get('note', '')}", flush=True)
            if not s["running"]:
                break
            time.sleep(0.5)
        print("fase:", s["phase"], s["error"] or "")
        ok = s["phase"] == "done"
    finally:
        if a.keep:
            print(f"no ar: painel http://127.0.0.1:{a.base_port} (pid {box.server.pid}), arquivos em {work}")
        else:
            box.clean()
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
