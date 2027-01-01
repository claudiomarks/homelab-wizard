#!/usr/bin/env python3
"""A conta que muda durante a instalação e a troca da senha pelo painel, com os serviços de verdade.

A cada passo, confere em que serviços cada senha entra: a troca vale para todos ou para nenhum, e a que
para no meio (queda de energia, serviço que cai) termina depois. Com e sem VPN podem rodar ao mesmo tempo.
Uso: password.py [--vpn arquivo.conf de fake-vpn.sh]
"""
import argparse
import http.client
import json
import os
import sqlite3
import subprocess
import sys
import time

from run import PASSWORD, USER, Api, Sandbox, follow

from homelab_wizard.apps import jellyfin
from homelab_wizard.apps.deluge import Deluge
from homelab_wizard.apps.http import Client
from homelab_wizard.catalog import DEFAULT_PORTS
from homelab_wizard.errors import WizardError

HERE = os.path.dirname(os.path.abspath(__file__))
ARRS = ("sonarr", "sonarr_anime", "radarr", "lidarr")
ALL = {"painel", "deluge", *ARRS, "prowlarr", "bazarr", "jellyfin", "seerr"}
# A energia cai logo depois desta etapa da instalação.
AFTER_STEP = """
import os
from homelab_wizard.installer import Installer
do = Installer._do
def interrupted(self, config, name):
    note = do(self, config, name)
    if name == "{step}":
        os._exit(9)
    return note
Installer._do = interrupted
"""
# Na vez do Radarr, faz `{action}` se o teste tiver criado o arquivo. O Deluge e os dois Sonarr já terão a senha nova.
AT_RADARR = """
import os, subprocess, threading
from homelab_wizard.apps.http import Client
from homelab_wizard.installer import Installer
change = Installer.password_change
def interrupted(self, config, name, *rest):
    if name == "radarr" and threading.current_thread() is self.thread and os.path.exists("{flag}"):
        os.unlink("{flag}")
        {action}
    return change(self, config, name, *rest)
Installer.password_change = interrupted
Client.wait.__defaults__ = (5, *Client.wait.__defaults__[1:])
"""
failures = 0


def check(name, ok, detail=""):
    global failures
    failures += not ok
    print(("ok     " if ok else "FALHOU ") + name, "" if ok else detail, flush=True)


def docker(*args):
    return subprocess.run(["docker", *args], check=True, capture_output=True, text=True).stdout.strip()


class Stack:
    def __init__(self, box):
        self.box, self.flag = box, f"{box.work}/interromper"
        with open(f"{box.work}/state/state.json") as f:
            self.ports = json.load(f)["applied"]["ports"]
        self.api = None

    def container(self, name):
        return f"{self.box.project}-{name}-1"

    def serve(self, password, setup=""):
        self.box.stop()
        self.box.setup = setup
        self.box.serve()
        self.login(password)

    def login(self, password):
        self.api = Api(self.box.port)
        assert self.api("POST", "/api/login", {"username": USER, "password": password}).get("ok")

    def page(self, name, prefix=""):
        return Client(name, self.ports[name], prefix)

    def opens(self, name, password, user=USER):
        both = {"username": user, "password": password}
        if name == "painel":
            return bool(Api(self.box.port)("POST", "/api/login", both).get("ok"))
        if name == "deluge":
            return Deluge(self.ports[name]).rpc("auth.login", password)
        try:
            if name == "bazarr":
                self.page(name, "/api").post("/system/account?action=login", form=both)
            elif name == "seerr":
                self.page(name, "/api/v1").post("/auth/jellyfin", both)
            elif name == "jellyfin":
                self.jellyfin("celular", password, user)
            else:
                page = self.page(name)
                page.post("/login", form=both)
                return any("Auth" in c.name for h in page.opener.handlers if hasattr(h, "cookiejar") for c in h.cookiejar)
        except WizardError as e:
            if e.params.get("http") in ("401", "403"):
                return False
            raise
        return True

    def opened_by(self, password, among=ALL, user=USER):
        return {n for n in among if self.opens(n, password, user)}

    def deluge_password(self, name):
        """A que o app usa no Deluge. O teste de conexão não serve: ele reaproveita a sessão aberta com a antiga."""
        db = sqlite3.connect(f"file:{self.box.work}/appdata/{name}/{name.split('_')[0]}.db?mode=ro", uri=True)
        try:
            (saved,), = db.execute("select Settings from DownloadClients")
        finally:
            db.close()
        return json.loads(saved)["password"]

    def jellyfin(self, device, password, user=USER):
        client = Client("jellyfin", self.ports["jellyfin"], headers={"Authorization": jellyfin.CLIENT.replace("homelab-wizard", device)})
        session = client.post("/Users/AuthenticateByName", {"Username": user, "Pw": password})
        client.headers["Authorization"] += f', Token="{session["AccessToken"]}"'
        client.user = session["User"]["Id"]
        return client

    def change(self, current, new):
        """Pede a troca e espera acabar. Devolve o erro, ou None."""
        r = self.api("POST", "/api/panel/password", {"current_password": current, "new_password": new})
        return self.finish() if r.get("ok") else (r["error"], r["params"])

    def finish(self):
        for _ in range(1500):
            s = self.api("GET", "/api/install")
            if s["steps"] and not s["running"]:  # sem etapas, o que ficou pela metade ainda vai continuar
                return s["error"] and (s["error"]["error"], s["error"]["params"])
            time.sleep(0.2)
        raise SystemExit("FALHOU: não terminou")

    def pending(self):
        return self.api("GET", "/api/panel")["password_pending"]

    def started(self):
        return docker("ps", "-a", "--filter", f"label=com.docker.compose.project={self.box.project}", "--format", "{{.Names}} {{.CreatedAt}}"), \
            docker("inspect", "--format", "{{.State.StartedAt}}", *(self.container(n) for n in sorted(ALL - {"painel"})))

    def ready(self, name):
        jellyfin.wait_ready(self.page(name)) if name == "jellyfin" else self.page(name).wait("/", 60)


def changed_everywhere(s, old, new):
    now, before = s.opened_by(new), s.opened_by(old)
    check("a nova entra em todos", now == ALL, ALL - now)
    check("a antiga não entra em nenhum", not before, before)
    links = {n: s.deluge_password(n) == new for n in ARRS}
    check("os quatro apps usam a nova no Deluge", all(links.values()), links)
    check("nada pendente", not s.pending())


def first_install(box, vpn):
    """A energia cai duas vezes, e a conta muda a cada volta: quem já estava pronto tem a de antes, e vale a última."""
    print("== a conta muda durante a primeira instalação", flush=True)
    code, work = box.start(), box.work
    answers = {"ports": {n: box.port + 1 + i for i, n in enumerate(DEFAULT_PORTS)}, "services": {"sonarr_anime": True},
               "paths": {"data": f"{work}/data", "appdata": f"{work}/appdata"}, "vpn": {"enabled": bool(vpn), "mode": "file"}}
    if vpn:
        with open(vpn) as f:
            answers["vpn_credentials"] = {"conf": f.read()}
    earlier = {"deluge": ("primeira", "a primeira senha"), "seerr": ("segunda", "a segunda 'senha' $2")}
    for step, (user, password) in {**earlier, "nenhuma": (USER, PASSWORD)}.items():
        box.stop()
        box.setup = AFTER_STEP.format(step=step)
        box.serve()
        api = Api(box.port)
        assert api("POST", "/api/login", {"code": code})["ok"]
        saved = api("PUT", "/api/config", {**answers, "username": user, "password": password})
        assert "compose" in saved, saved
        try:
            end = follow(api)
        except (OSError, http.client.HTTPException):
            continue  # a energia caiu
        if step in earlier or end["error"]:
            raise SystemExit(f"FALHOU: com a conta {user}, a instalação terminou em {end['phase']}: {end['error']}")
    s = Stack(box)
    s.serve(PASSWORD)
    changed_everywhere(s, earlier["seerr"][1], PASSWORD)
    services = ALL - {"painel"}  # ele só guarda a conta no fim
    found = [(user, s.opened_by(p, services, user)) for user, _ in earlier.values() for _, p in earlier.values()]
    found += [(user, s.opened_by(PASSWORD, services - {"deluge"}, user)) for user, _ in earlier.values()]  # o Deluge não pede o usuário
    check("nem as contas de antes", not any(opened for _, opened in found), found)
    names = [u["Name"] for u in s.jellyfin("navegador", PASSWORD).get("/Users")]
    check("o Jellyfin tem uma conta só", names == [USER], names)
    return s


def nothing_changes(s):
    print("== quando não dá para trocar, nada muda", flush=True)
    for current, new, code in (("errada", "uma senha nova", "login_wrong"), (PASSWORD, "curta", "password_invalid"),
                               (PASSWORD, PASSWORD, "password_same")):
        got = s.change(current, new)
        check(f"recusada: {code}", got[0] == code, got)
    docker("stop", s.container("bazarr"))
    got = s.change(PASSWORD, "uma senha nova")
    check("um serviço parado impede a troca", got == ("password_not_ready", {"services": "bazarr"}), got)
    docker("start", s.container("bazarr"))
    s.ready("bazarr")
    me = s.jellyfin("navegador", PASSWORD)
    by_hand = lambda a, b: me.post(f"/Users/Password?userId={me.user}", {"CurrentPw": a, "NewPw": b})  # noqa: E731
    by_hand(PASSWORD, "trocada no Jellyfin")
    got = s.change(PASSWORD, "uma senha nova")
    check("o Jellyfin com outra senha também", got == ("password_unknown", {"app": "jellyfin"}), got)
    by_hand("trocada no Jellyfin", PASSWORD)
    changed_everywhere(s, "uma senha nova", PASSWORD)


def everything_changes(s, old, new):
    print("== a senha muda em todos", flush=True)
    tv, tablet = s.jellyfin("tv", old), Api(s.box.port)
    seerr = s.page("seerr", "/api/v1")
    seerr.post("/auth/jellyfin", {"username": USER, "password": old})
    subprocess.run([sys.executable, "-m", "homelab_wizard", "code", "--state-dir", f"{s.box.work}/state"], check=True,
                   cwd=os.path.dirname(os.path.dirname(HERE)), stdout=subprocess.DEVNULL)
    assert tablet("POST", "/api/login", {"username": USER, "password": old})["ok"]
    inside = lambda api: api("GET", "/api/session")  # noqa: E731
    check("com um código do terminal, o painel pede o código", inside(tablet)["method"] == "code")
    before, clock = s.started(), time.monotonic()
    error = s.change(old, new)
    check(f"trocada em {time.monotonic() - clock:.0f}s", error is None, error)
    changed_everywhere(s, old, new)
    check("nenhum serviço foi reiniciado", s.started() == before)
    try:
        signed = tv.get("/Users/Me")
    except WizardError as e:
        signed = e.params.get("http") != "401"
    check("a TV precisa entrar de novo no Jellyfin", not signed, signed)
    check("o Seerr continua ligado ao Jellyfin", len(seerr.post("/settings/jellyfin/library/sync")) > 0)
    check("quem trocou continua no painel; o outro aparelho sai", (inside(s.api)["authenticated"], inside(tablet)["authenticated"]) == (True, False))
    check("o código do terminal deixa de valer", inside(tablet)["method"] == "password")
    leaked = subprocess.run(["grep", "-rlF", "-e", old, "-e", new, "-e", json.dumps(old)[1:-1], "-e", json.dumps(new)[1:-1],
                             f"{s.box.work}/state", f"{s.box.work}/stack", f"{s.box.work}/server.log"], capture_output=True, text=True).stdout
    check("nenhuma das senhas ficou em texto no painel", not leaked, leaked)


def power_loss_after(s, old, new):
    print("== queda de energia logo depois", flush=True)
    error = s.change(old, new)
    for action in ("kill", "start"):
        subprocess.run(["docker", "compose", "-p", s.box.project, action], check=True, capture_output=True, cwd=f"{s.box.work}/stack")
    check("a troca terminou", error is None, error)
    for name in sorted(ALL - {"painel"}):
        s.ready(name)
    changed_everywhere(s, old, new)


def power_loss(s, old, new):
    print("== queda de energia no meio", flush=True)
    s.serve(old, AT_RADARR.format(flag=s.flag, action="os._exit(9)"))
    open(s.flag, "w").close()
    s.api("POST", "/api/panel/password", {"current_password": old, "new_password": new})
    s.box.server.wait(60)
    done, services = {"deluge", "sonarr", "sonarr_anime"}, ALL - {"painel"}
    now, before = s.opened_by(new, services), s.opened_by(old, services)
    check("ficou pela metade", (now, before) == (done, services - done), (now, before))
    s.serve(new)
    error = s.finish()
    check("ao ligar, termina sozinha", error is None, error)
    changed_everywhere(s, old, new)


def service_falls(s, first, second, third):
    print("== um serviço cai no meio", flush=True)
    s.serve(first, AT_RADARR.format(flag=s.flag, action=f"subprocess.run(['docker', 'stop', '{s.container('bazarr')}'])"))

    def fall(old, new):
        open(s.flag, "w").close()
        got = s.change(old, new)
        check("a troca para e diz onde", got == ("app_timeout", {"app": "bazarr"}), got)
        check("o painel avisa que falta terminar", s.pending())
        docker("start", s.container("bazarr"))
        s.ready("bazarr")
    fall(first, second)
    got = s.api("POST", "/api/panel/update")
    check("não atualiza com senhas misturadas", got.get("error") == "password_pending", got)
    assert s.api("POST", "/api/panel/password/finish")["ok"]
    error = s.finish()
    check("o botão termina a troca", error is None, error)
    changed_everywhere(s, first, second)
    fall(second, third)
    config = s.api("GET", "/api/system")["config"]
    assert "compose" in s.api("PUT", "/api/config", {**config, "current_password": third})
    assert s.api("POST", "/api/install")["ok"]
    error = s.finish()
    check("mudar a configuração também termina", error is None, error)
    changed_everywhere(s, second, third)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--vpn")
    a = p.parse_args()
    box = Sandbox("hwpassvpn", 28500) if a.vpn else Sandbox("hwpass", 28600)
    words = [PASSWORD, "outra \"nova\" #2 é\\ñ", "100% <b>&amp; +=;", "a quarta senha", "a quinta senha", "a sexta senha"]
    try:
        s = first_install(box, a.vpn)
        nothing_changes(s)
        everything_changes(s, *words[:2])
        power_loss_after(s, *words[1:3])
        power_loss(s, *words[2:4])
        service_falls(s, *words[3:])
        print("== a stack inteira, com a última senha", flush=True)
        r = subprocess.run([sys.executable, f"{HERE}/verify.py", box.project, words[-1]], capture_output=True, text=True)
        check("verify.py", r.returncode == 0, "\n" + "\n".join(line for line in r.stdout.splitlines() if "FALHOU" in line) + r.stderr[-1500:])
    finally:
        box.clean()
    print("falhas:", failures)
    return failures > 0


if __name__ == "__main__":
    sys.exit(main())
