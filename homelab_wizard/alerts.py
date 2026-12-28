"""Avisos no celular: confere a VPN e os discos de tempos em tempos e conta, pelo ntfy, o que mudou."""

import contextlib
import http.client
import json
import os
import secrets
import shutil
import socket
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request

from . import __version__
from .auth import ALPHABET
from .errors import WizardError

SERVER = "https://ntfy.sh"
TEXTS = os.path.join(os.path.dirname(__file__), "web", "i18n", "pt-BR.json")
EVERY = 60  # segundos entre as conferências
# Conferências seguidas com a VPN fora do ar, porque ela costuma se reconectar sozinha. O gluetun só
# admite a queda depois de 2 a 3 minutos: o aviso sai uns 5 minutos depois dela.
PATIENCE = 3
# Um disco que some por menos de um minuto volta sozinho, e ninguém precisa saber.
DISK_PATIENCE = 2


def turn_on(store):
    """No ntfy não há conta nem senha: quem sabe o nome do tópico recebe os avisos. Por isso ele é sorteado."""
    if not store.get("alerts"):
        code = "".join(secrets.choice(ALPHABET) for _ in range(10)).lower()
        store.set("alerts", {"topic": f"homelab-{code[:5]}-{code[5:]}", "sent": {}})


def send(topic, name, priority=4, **params):
    """`name` é a chave do texto. Com prioridade 4, o celular toca mesmo parado há horas."""
    with open(TEXTS) as f:
        texts = json.load(f)
    body = {"topic": topic, "priority": priority, "title": texts[f"alert.{name}_title"],
            "message": texts[f"alert.{name}"].format(**params)}
    request = urllib.request.Request(SERVER, json.dumps(body).encode(), {
        "Content-Type": "application/json", "User-Agent": f"homelab-wizard/{__version__}"})
    try:
        with urllib.request.urlopen(request, timeout=15):
            pass
    except (OSError, http.client.HTTPException) as e:
        if isinstance(e, urllib.error.HTTPError):
            e.close()
        raise WizardError("alert_failed", 502, detail=getattr(e, "reason", e))


def online():
    """Dá para chegar ao servidor do ntfy?"""
    server = urllib.parse.urlsplit(SERVER)
    try:
        socket.create_connection((server.hostname, server.port or 443), timeout=5).close()
        return True
    except OSError:
        return False


def send_test(store):
    alerts = store.get("alerts")
    if not alerts:
        raise WizardError("alerts_off", 409)
    send(alerts["topic"], "test")


# ---------------------------------------------------------------- discos

def disks(config, missing=()):
    """{nome do aviso: uso}, sem os discos que faltam. Um disco que guarda as mídias e o sistema conta uma vez só."""
    places = [("system", "/")] + [("data" if name == "data" else "system", path)
                                  for name, path in config["paths"].items() if name not in missing]
    found = {}
    for use, path in places:
        with contextlib.suppress(OSError):  # ele pode sumir neste instante
            found.setdefault(os.stat(path).st_dev, {})[use] = path
    out = {}
    for uses in found.values():
        name = "disk_both" if len(uses) == 2 else "disk_" + next(iter(uses))
        usage = shutil.disk_usage(next(iter(uses.values())))
        if name not in out or usage.free < out[name].free:
            out[name] = usage
    return out


def low_limit(disk):
    """Com menos que isto livre, o disco está quase cheio: 50 GB, ou 10% nos que têm menos de 500 GB."""
    return min(50e9, disk.total * 0.1)


def low_disks(config, missing=()):
    return [{"name": name, "free": disk.free} for name, disk in disks(config, missing).items() if disk.free < low_limit(disk)]


def size(free):
    return f"{free / 1e9:.0f} GB" if free >= 1e9 else f"{free / 1e6:.0f} MB"


# ---------------------------------------------------------------- vigilância

class Watcher:
    """Um problema gera um aviso só, e não um a cada conferência.

    O que já foi avisado fica no estado, em `sent`, e sobrevive a um reinício do servidor.
    """

    def __init__(self, store, inst):
        self.store, self.inst = store, inst
        self.vpn_out = 0  # conferências seguidas com a VPN fora do ar
        self.disk_out = 0  # e com um disco sumido

    def start(self):
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        while True:
            time.sleep(EVERY)
            try:
                self.check()
            except Exception:  # um erro não pode encerrar a vigilância
                traceback.print_exc(file=sys.stderr)

    def check(self):
        alerts, config = self.store.get("alerts"), self.store.applied
        # Durante uma instalação ou atualização, é normal os serviços estarem parados.
        if not alerts or not config or self.inst.running:
            self.vpn_out = self.disk_out = 0
            return
        topic, sent = alerts["topic"], dict(alerts["sent"])
        missing = self.inst.guard.missing(config)
        for look in (self._missing, self._disks, self._vpn):
            try:
                look(config, topic, sent, missing)
            except WizardError as e:
                print(f"aviso não enviado: {e}", file=sys.stderr, flush=True)  # tenta de novo na próxima
        if sent != alerts["sent"]:
            with self.store.lock:
                if (self.store.get("alerts") or {}).get("topic") == topic:  # a pessoa pode ter desligado no meio
                    self.store.set("alerts", {"topic": topic, "sent": sent})

    def _missing(self, config, topic, sent, missing):
        if missing:
            self.disk_out += 1
            if self.disk_out >= DISK_PATIENCE and "gone" not in sent:
                send(topic, "disk_gone")
                sent["gone"] = True
            return
        self.disk_out = 0
        if "gone" in sent and not self.store.get("held"):  # espera os serviços ligarem
            send(topic, "disk_back", priority=3)
            del sent["gone"]

    def _disks(self, config, topic, sent, missing):
        for name, disk in disks(config, missing).items():
            limit = low_limit(disk)
            if disk.free > limit * 1.2:  # com folga: um download em andamento faz o espaço oscilar
                sent.pop(name, None)
            elif disk.free < limit and (name not in sent or disk.free < sent[name] / 2):
                send(topic, name, size=size(disk.free))
                sent[name] = disk.free

    def _vpn(self, config, topic, sent, missing):
        if not config["vpn"]["enabled"]:
            sent.pop("vpn", None)
            return
        if "gluetun" in self.inst.guard.waiting(config, missing):
            return  # parado de propósito
        up = self.vpn_up()
        if up:
            self.vpn_out = 0
            if "vpn" in sent:
                send(topic, "vpn_back", priority=3)
                del sent["vpn"]
        elif up is False and "vpn" not in sent:
            # Quando a internet da casa cai, a VPN cai e volta com ela: esse tempo não conta.
            self.vpn_out = self.vpn_out + 1 if online() else 0
            if self.vpn_out >= PATIENCE:
                send(topic, "vpn_down")
                sent["vpn"] = True

    def vpn_up(self):
        """None quando não dá para saber: o Docker não respondeu ou a pessoa removeu os containers."""
        try:
            gluetun = [c for c in self.inst.containers() if c["Service"] == "gluetun"]
        except WizardError:
            return None
        if not gluetun:
            return None
        return gluetun[0]["State"] == "running" and gluetun[0]["Health"] == "healthy"
