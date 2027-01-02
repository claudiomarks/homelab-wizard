"""Segura os serviços enquanto falta um disco de que eles precisam e os religa quando ele volta.

Um disco some por um cabo solto, por um defeito ou porque demorou a ligar depois de uma queda de energia. Quem já
estava ligado fica com uma pasta vazia ou com erros, e continua assim depois que ele volta, até ser reiniciado.

Com uma placa NVIDIA, diz também quando o Jellyfin não conseguiria ligar. Ele nunca é parado por causa dela: já
ligado, continua funcionando.
"""

import re
import sys
import threading
import time
import traceback

from . import system
from .catalog import SERVICES, enabled_services
from .errors import WizardError

EVERY = 10  # segundos entre as conferências
REMOTE_EVERY = 60  # uma pasta da rede não avisa quando volta: segundos entre as tentativas de abri-la
MOUNT_SECONDS = 3600  # antes de montar, o sistema confere um disco que foi arrancado, e isso pode demorar
# O que a pessoa pode rodar quando o disco não abre. O que é seguro reparar, o sistema já repara sozinho.
REPAIR = {"ntfs3": "ntfsfix -d", "ext4": "fsck -y", "ext3": "fsck -y"}


class Guard:
    def __init__(self, store, inst):
        self.store, self.inst = store, inst
        self.seen = {}  # {pasta onde o disco é montado: o número dele na última vez em que foi montado ou recusado}
        self.errors = {}  # {pasta onde o disco é montado: por que ele não abriu}
        self.tried = 0
        self.mounting = None
        self.trouble = None  # o erro da última conferência
        self.wake = threading.Event()

    def start(self):
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        while True:
            try:
                self.look()
                self.trouble = None
            except Exception:  # um erro não pode encerrar a vigilância, nem encher os registros
                if self.trouble != (trouble := traceback.format_exc()):
                    print(trouble, file=sys.stderr, flush=True)
                self.trouble = trouble
            self.wake.wait(EVERY)
            self.wake.clear()

    # ------------------------------------------------------------ o que falta

    def missing(self, config):
        """{"data" ou "appdata": o que falta} das pastas que sumiram com o disco delas."""
        found = {use: system.missing(path) for use, path in config["paths"].items()}
        return {use: gone for use, gone in found.items() if gone}

    def waiting(self, config, uses):
        """Os serviços que não funcionam sem estas pastas."""
        if "appdata" in uses:  # os ajustes de todos ficam lá
            return ["gluetun"] * config["vpn"]["enabled"] + enabled_services(config)
        return [n for n in enabled_services(config) if uses and SERVICES[n].get("data")]

    def require(self, config):
        """Recusa o que religaria os serviços sem os discos deles."""
        for gone in self.missing(config).values():
            raise WizardError("disk_missing", 409, path=gone["path"])

    def card(self, config, off=True):
        """Por que o Jellyfin não ligaria: "reboot", se o driver novo espera o servidor reiniciar, ou "failed", se a placa não responde.

        Com ele ligado (`off=False`), a segunda pergunta não faz sentido e poderia acordar a placa à toa.
        """
        if config["gpu"] != "nvidia":
            return None
        if system.nvidia_outdated():
            return "reboot"
        return "failed" if off and not system.nvidia_driver_ready() else None

    def require_card(self, config):
        """Recusa o que pararia o Jellyfin sem conseguir ligá-lo de novo."""
        card = self.card(config)
        if card == "reboot":
            raise WizardError("gpu_outdated", 409)
        if card:
            raise WizardError("gpu_silent", 409)

    def describe(self, missing):
        """O que falta, para o painel explicar. Um disco que guarda as mídias e os ajustes aparece uma vez só."""
        found = {}
        for use, gone in missing.items():
            where, state = gone["folder"], self._state(gone)
            repair = REPAIR.get(gone["fstype"]) if state == "refused" else None
            found.setdefault(where or gone["path"], {
                "use": use, "path": gone["path"], "disk": where, "state": state, "detail": self.errors.get(where),
                "repair": repair and f"sudo {repair} {gone['device']}"})
        return list(found.values())

    def _state(self, gone):
        where = gone["folder"]
        if not where:
            return "folder"  # não fica em um disco do fstab: foi apagada, ou o disco dela foi montado à mão
        number = system.device_id(gone["device"])
        if number is None:
            return "gone"
        if where == self.mounting:
            return "checking" if number else "remote"
        if where in self.errors:
            return "refused" if number else "remote"
        return "unmounted"

    # ------------------------------------------------------------ vigilância

    def look(self):
        config = self.store.applied
        if not config or self.inst.busy:
            return
        missing = self.missing(config)
        self.inst.hold(self.waiting(config, {*missing, *self._replugged(config)}))
        if not missing:
            self.inst.resume()
        elif self._connect(missing):
            self.wake.set()

    def _replugged(self, config):
        """As pastas de um disco que saiu e voltou entre duas conferências: quem as usa ainda vê o disco de antes."""
        disks = {use: system.mounts(path) for use, path in config["paths"].items()}
        now = {d["folder"]: system.device_id(d["device"]) for found in disks.values() for d in found if d["mounted"]}
        changed = {where for where, number in now.items() if self.seen.get(where, number) != number}
        self.seen.update(now)
        return [use for use, found in disks.items() if changed & {d["folder"] for d in found}]

    def _connect(self, missing):
        """Monta os discos que acabaram de ser conectados. Diz se algum abriu."""
        opened = False
        for gone in missing.values():
            where = gone["folder"]
            number = system.device_id(gone["device"]) if where else None
            if number is None:
                if gone["stuck"]:  # enquanto a montagem antiga existir, o disco não pode ser montado quando voltar
                    system.run(["umount", "--lazy", where], check=False)
                continue
            again = where in self.errors and not number and time.monotonic() - self.tried >= REMOTE_EVERY
            # Uma tentativa por vez que ele é conectado: se continua o mesmo, foi a pessoa que o desmontou.
            if again or number != self.seen.get(where):
                self.seen[where] = number
                opened = self.mount(where) or opened
        return opened

    def mount(self, where):
        """Monta um disco do fstab. Se não der, guarda o motivo e devolve False."""
        since, self.mounting = time.time(), where
        try:
            system.run(["systemctl", "start", where], timeout=MOUNT_SECONDS)
            self.errors.pop(where, None)
            return True
        except WizardError:
            self.errors[where] = mount_error(where, since)
            return False
        finally:
            self.mounting, self.tried = None, time.monotonic()

    def retry(self, config):
        """A pessoa pediu para montar agora, mesmo que ela própria tenha desmontado."""
        for where in {gone["folder"] for gone in self.missing(config).values()} - {None}:
            if not self.mount(where):
                raise WizardError("disk_refused", 502, detail=self.errors[where])
        self.wake.set()


def mount_error(where, since):
    """O motivo que o sistema deu para não montar o disco."""
    system.run(["journalctl", "--sync"], check=False)  # a última linha pode ainda não estar lá
    out = system.run(["journalctl", "-o", "cat", "--since", f"@{int(since)}", "-u", where, "-u", "systemd-fsck@*"], check=False).stdout
    reasons = re.findall(r"(?:^mount[^:\n]*: |(?=UNEXPECTED INCONSISTENCY))(.+)", out, re.M) or out.split("\n")
    return next((r[:300] for r in reversed(reasons) if r.strip()), "systemctl start")
