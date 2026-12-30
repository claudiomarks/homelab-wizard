#!/usr/bin/env python3
"""Instalação completa contra o Docker local, em projeto, portas e pastas próprios.

Não encosta em outras stacks: nada de container_name, portas altas em sequência e
Watchtower desligado. Uso: run.py [--vpn arquivo.conf] [--gpu nvidia] [--quality 2160p] [--keep] [--minimal]
Para as outras opções, run.py --help.
"""
import argparse
import http.cookiejar
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
from homelab_wizard.catalog import GLUETUN_IMAGE, SERVICES  # noqa: E402
from homelab_wizard.installer import BACKUP_IMAGES  # noqa: E402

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
        if not old:
            # Não existia. Fica para o próximo teste, a não ser que seja uma versão antiga fazendo o papel de `latest`.
            tags = subprocess.run(["docker", "image", "inspect", name, "--format", "{{len .RepoTags}}"],
                                  capture_output=True, text=True).stdout
            if new and int(tags) > 1:
                subprocess.run(["docker", "rmi", name], capture_output=True)
        elif not image_ids([old]):  # voltar a um backup apaga a versão desfeita; o próximo teste baixa de novo
            subprocess.run(["docker", "rmi", name], capture_output=True)
        elif new != old:
            subprocess.run(["docker", "tag", old, name], check=True)
            if new:
                subprocess.run(["docker", "rmi", new], capture_output=True)  # a que o teste baixou


def pull(ref):
    """Baixa só o que falta; o registro às vezes recusa por excesso de pedidos."""
    for wait in (0, 3, 10, 30):
        time.sleep(wait)
        if not subprocess.run(["docker", "image", "inspect", ref], capture_output=True).returncode:
            return
        subprocess.run(["docker", "pull", "-q", ref], stdout=subprocess.DEVNULL)
    raise SystemExit(f"FALHOU: não consegui baixar {ref}")


class Ntfy:
    """Servidor ntfy local, no lugar do ntfy.sh."""
    NAME, PORT = "hwtest-ntfy", 28099
    URL = f"http://127.0.0.1:{PORT}"
    SETUP = f"alerts.SERVER = '{URL}'"

    def __enter__(self):
        pull("binwiederhier/ntfy:latest")
        self.__exit__()
        subprocess.run(["docker", "run", "-d", "--rm", "--name", self.NAME, "-p", f"127.0.0.1:{self.PORT}:80",
                        "binwiederhier/ntfy:latest", "serve", "--visitor-request-limit-burst", "9999"],  # os testes consultam muito
                       check=True, stdout=subprocess.DEVNULL)
        for _ in range(100):
            try:
                urllib.request.urlopen(self.URL + "/v1/health", timeout=1).close()
                return self
            except OSError:
                time.sleep(0.1)
        raise SystemExit("FALHOU: o servidor ntfy de teste não subiu")

    def __exit__(self, *exc):
        subprocess.run(["docker", "rm", "-f", self.NAME], capture_output=True)

    def received(self, topic):
        """Os avisos que um celular inscrito no tópico teria recebido."""
        with urllib.request.urlopen(f"{self.URL}/{topic}/json?poll=1", timeout=5) as r:
            return [m for m in map(json.loads, r.read().splitlines()) if m["event"] == "message"]


class Sandbox:
    """Assistente de teste com projeto Docker, portas e pastas próprios."""

    setup = ""  # código que roda antes do assistente, para trocar uma constante ou provocar uma falha

    def __init__(self, project, base_port):
        self.project, self.port = project, base_port
        self.work = os.path.expanduser(f"~/.cache/homelab-wizard-e2e/{project}")
        self.snapshot, self.pidfile = f"{self.work}/images.json", f"{self.work}/server.pid"
        self.server = None

    def clean(self):
        self.stop()
        self.stop_kept()
        subprocess.run(["docker", "compose", "-p", self.project, "down", "-v", "--remove-orphans"], capture_output=True)
        before = {}
        if os.path.exists(self.snapshot):
            with open(self.snapshot) as f:
                before = json.load(f)
        # Primeiro, as imagens de outras stacks: a marca de um backup pode ser o único nome que restou em uma delas.
        restore_tags({name: old for name, old in before.items() if old})
        tags = subprocess.run(["docker", "image", "ls", "--format", "{{.Repository}}:{{.Tag}}", "--filter",
                               f"reference={BACKUP_IMAGES}/{self.project}-*"], capture_output=True, text=True).stdout
        for tag in tags.split():
            subprocess.run(["docker", "rmi", tag], capture_output=True)  # só apaga a imagem se ninguém mais a usa
        restore_tags({name: old for name, old in before.items() if not old})
        # O gluetun grava como root; um container descartável apaga só esta pasta de teste.
        if os.path.isdir(self.work):
            subprocess.run(["docker", "run", "--rm", "-v", f"{self.work}:/w", "alpine:3.22", "sh", "-c",
                            "rm -rf /w/* /w/.[!.]*"], check=True)
            shutil.rmtree(self.work)

    def stop(self, kill=False):
        if self.server:
            self.server.kill() if kill else self.server.terminate()
            self.server.wait()
            self.server = None

    def stop_kept(self):
        """Encerra o painel que um `--keep` deixou no ar, se o processo com aquele número ainda for ele."""
        try:
            with open(self.pidfile) as f:
                pid = int(f.read())
            with open(f"/proc/{pid}/cmdline") as f:
                if f"{self.work}/state" not in f.read().split("\0"):
                    return
        except (OSError, ValueError):
            return
        os.kill(pid, signal.SIGTERM)
        for _ in range(100):
            if not os.path.exists(f"/proc/{pid}"):
                return
            time.sleep(0.1)

    def start(self):
        """Sobe o assistente do zero e devolve o código de instalação."""
        self.clean()
        os.makedirs(self.work)
        with open(self.snapshot, "w") as f:
            names = [GLUETUN_IMAGE, *{s["image"] for s in SERVICES.values()}]
            json.dump({name: None for name in names} | image_ids(names), f)
        wizard = [sys.executable, "-m", "homelab_wizard"]
        state = ["--state-dir", f"{self.work}/state"]
        code = subprocess.run([*wizard, "code", *state], cwd=ROOT, check=True, capture_output=True, text=True).stdout.strip()
        self.serve()
        return code

    def serve(self, env=None, project=None):
        """`project` é o nome que uma instalação nova teria; a que já existe mantém o dela."""
        with socket.socket() as probe:
            if probe.connect_ex(("127.0.0.1", self.port)) == 0:
                raise SystemExit(f"FALHOU: a porta {self.port} já está em uso; o teste falaria com outro programa")
        start = ["-c", f"from homelab_wizard import __main__, alerts\n{self.setup}\n__main__.main()"] if self.setup else ["-m", "homelab_wizard"]
        self.server = subprocess.Popen(
            [sys.executable, *start, "serve", "--state-dir", f"{self.work}/state", "--stack-dir", f"{self.work}/stack", "--project", project or self.project,
             "--port", str(self.port), "--host", "127.0.0.1", "--uid", str(os.getuid()), "--gid", str(os.getgid())],
            cwd=ROOT, env=env, start_new_session=True, stdout=subprocess.DEVNULL,
            stderr=open(f"{self.work}/server.log", "a"))
        with open(self.pidfile, "w") as f:
            f.write(str(self.server.pid))
        for _ in range(50):
            try:
                Api(self.port)("GET", "/api/session")
                break
            except OSError:
                time.sleep(0.1)


def follow(api):
    """Instala e mostra cada etapa até a última."""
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
            print("fase:", s["phase"], s["error"] or "")
            return s
        time.sleep(0.5)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--vpn")
    p.add_argument("--gpu", default="none")
    p.add_argument("--quality", default="1080p", help="dos filmes")
    p.add_argument("--series-quality", help="das séries e dos animes; padrão: a mesma dos filmes")
    p.add_argument("--audio", choices=["original", "dubbed"], default="original")
    p.add_argument("--anime", choices=["shows", "folder", "server"], help="padrão: server, ou shows com --minimal")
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
        anime = a.anime or ("shows" if a.minimal else "server")
        config = {
            "language": "pt-BR", "timezone": "America/Sao_Paulo", "gpu": a.gpu, "ports": ports,
            "quality": a.quality, "series_quality": a.series_quality or a.quality, "audio": a.audio,
            "anime_folder": anime == "folder",
            "paths": {"data": f"{work}/data", "appdata": f"{work}/appdata"},
            "services": {n: not a.minimal for n in ("lidarr", "bazarr")} | {"watchtower": False,
                                                                            "sonarr_anime": anime == "server"},
            "vpn": {"enabled": bool(a.vpn), "mode": "file"}, "username": USER, "password": PASSWORD,
        }
        if a.vpn:
            config["vpn"]["forwarded_port"] = a.base_port + 90
            config["vpn_credentials"] = {"conf": open(a.vpn).read()}
        saved = api("PUT", "/api/config", config)
        assert "compose" in saved, saved
        end = follow(api)
        ok = end["phase"] == "done"
        if not ok:
            print("FALHOU: a instalação não terminou:", end["error"], file=sys.stderr)  # quem nos chama esconde o resto
    finally:
        if a.keep:
            print(f"no ar: painel http://127.0.0.1:{a.base_port} (pid {box.server.pid}), arquivos em {work}")
        else:
            box.clean()
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
