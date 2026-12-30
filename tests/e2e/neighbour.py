#!/usr/bin/env python3
"""Outra stack no mesmo servidor, com o nome da nossa e a mesma pasta de ajustes: nada dela pode mudar.

Confere também que uma stack já instalada mantém o nome quando o padrão da ferramenta é outro, como desde a 0.9.0,
e que o conselho dado no erro funciona.
"""
import os
import subprocess
import sys

from run import PASSWORD, USER, Api, Sandbox, follow

PORT = 28300
OTHER = "hwneighbour-outra"
DEFAULT = "hwneighbour-padrao"
failures = 0


def check(name, ok, detail=""):
    global failures
    failures += not ok
    print(("ok     " if ok else "FALHOU ") + name, "" if ok else detail, flush=True)


def docker(*args, **kw):
    return subprocess.run(["docker", *args], check=True, capture_output=True, text=True, **kw).stdout.strip()


def containers(label, value):
    """{serviço: [id, estado, quando ligou]}: se alguém mexer em um container, muda."""
    ids = docker("ps", "-aq", "--filter", f"label=com.docker.compose.{label}={value}").split()
    fmt = '{{index .Config.Labels "com.docker.compose.service"}} {{.Id}} {{.State.Status}} {{.State.StartedAt}}'
    return {line.split()[0]: line.split()[1:] for line in docker("inspect", "--format", fmt, *ids).splitlines()} if ids else {}


class Neighbour:
    """Uma stack feita à mão. Sem `name:` no arquivo, o nome dela é o da pasta. Tem um serviço que também temos e um que não."""

    def __init__(self, box):
        self.folder, self.settings = f"{box.work}/outra/{box.project}", f"{box.work}/appdata/sonarr"
        service = "{image: 'alpine:3.22', init: true, command: sleep infinity"
        self.text = f"services:\n  caseiro: {service}}}\n  sonarr: {service}, volumes: ['{self.settings}:/config']}}\n"
        os.makedirs(self.folder)
        os.makedirs(self.settings)
        open(f"{self.settings}/dela", "w").close()

    def up(self, name=None, services=()):
        with open(f"{self.folder}/compose.yaml", "w") as f:
            f.write((f"name: {name}\n" if name else "") + self.text)
        docker("compose", "up", "-d", *services, cwd=self.folder)

    def down(self):
        docker("compose", "down", cwd=self.folder)

    def state(self):
        return containers("project.working_dir", self.folder)


def scenario(box):
    code = box.start()
    other = Neighbour(box)
    other.up()
    api = Api(PORT)
    assert api("POST", "/api/login", {"code": code})["ok"]
    paths = {"data": f"{box.work}/data", "appdata": f"{box.work}/appdata"}
    ports = {n: PORT + 1 + i for i, n in enumerate(api("GET", "/api/system")["config"]["ports"])}
    config = {"ports": ports, "paths": paths, "username": USER, "password": PASSWORD, "vpn": {"enabled": False},
              "services": {n: False for n in ("sonarr_anime", "lidarr", "bazarr", "watchtower")}}

    def install():
        saved = api("PUT", "/api/config", config)
        assert "compose" in saved, saved
        return follow(api)["error"] or {}

    def ours():
        return containers("project.working_dir", f"{box.work}/stack")

    def everyone_up():
        return {s["state"] for s in api("GET", "/api/panel")["services"]} == {"running"}

    before = other.state()
    taken = {"error": "project_taken", "params": {"name": box.project, "place": other.folder}}
    error = install()
    check("outra stack já tem este nome: a instalação para", error == taken, error)
    check("ela continua como estava", other.state() == before and before.keys() == {"caseiro", "sonarr"}, (before, other.state()))
    check("e nada foi criado", not os.path.exists(f"{box.work}/stack") and not os.path.exists(paths["data"]), os.listdir(box.work))

    other.down()  # o que o texto do erro manda fazer
    other.up(OTHER)
    before = other.state()
    answers = [api("POST", "/api/storage", paths).get("error"), install().get("error")]
    check("a pasta de ajustes é de outro programa: a página avisa, e a instalação para", answers == ["appdata_taken"] * 2, answers)
    other.down()
    found = api("POST", "/api/storage", paths)["appdata"]["services"]
    check("desligada, os ajustes dela continuam ali, e a página avisa", found == ["sonarr"], found)
    other.up(OTHER)
    before = other.state()
    paths["appdata"] = f"{box.work}/ajustes"
    error = install()
    check("com outra pasta, a instalação termina", not error and everyone_up(), error)
    check("e a outra stack nem percebeu", other.state() == before and os.listdir(other.settings) == ["dela"], (before, other.state()))

    started = ours()
    box.stop()
    box.serve(project=DEFAULT)
    api = Api(PORT)
    assert api("POST", "/api/login", {"username": USER, "password": PASSWORD})["ok"]
    check("a ferramenta muda de nome padrão, e o painel ainda vê os serviços", everyone_up(), api("GET", "/api/panel"))
    config["current_password"] = PASSWORD
    error = install()
    check("mudar a configuração mantém o nome e os containers", not error and ours() == started and not containers("project", DEFAULT),
          (error, started, ours()))

    other.down()
    other.up(services=["caseiro"])  # o outro serviço, o próprio Compose trocaria pelo nosso
    before = other.state()
    answers = [api("POST", "/api/panel/update"), install()]
    check("outra stack ganha o nosso nome: atualizar e mudar a configuração são recusados",
          [{k: a.get(k) for k in taken} for a in answers] == [taken] * 2, answers)
    check("e as duas continuam como estavam", other.state() == before and ours() == started, (before, other.state(), started, ours()))
    other.down()
    other.up(OTHER)
    error = install()
    check("com o conselho do erro, as duas funcionam", not error and everyone_up() and [s[1] for s in other.state().values()] == ["running"] * 2,
          (error, other.state(), api("GET", "/api/panel")["services"]))


def main():
    box = Sandbox("hwneighbour", PORT)
    try:
        scenario(box)
    finally:
        for name in (OTHER, DEFAULT):
            subprocess.run(["docker", "compose", "-p", name, "down", "-v", "--remove-orphans"], capture_output=True)
        box.clean()
    print("falhas:", failures)
    return failures > 0


if __name__ == "__main__":
    sys.exit(main())
