"""Executa a instalação em etapas que podem ser repetidas sem estragar o que já está pronto."""

import collections
import contextlib
import http.client
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.request

from . import backup, compose, settings, system
from .apps import arr, bazarr, deluge, jellyfin, seerr
from .auth import check_secret, hash_secret
from .catalog import (GLUETUN_IMAGE, SERVICES, TORRENT_DIRS, WITH_SETTINGS, enabled_services,
                      internal_host, libraries, profile_name, quality_of)
from .errors import WizardError
from .guard import Guard
from .state import complete, write_private

NVIDIA_KEYRING = "/usr/share/keyrings/nvidia-container-toolkit-keyring.gpg"
NVIDIA_LIST = "/etc/apt/sources.list.d/nvidia-container-toolkit.list"
NVIDIA_REPO = "https://nvidia.github.io/libnvidia-container"
BACKUP_IMAGES = "homelab-wizard-backup"
CHECK_SECONDS = 180
PULL_WAITS = (3, 10, 30)
# O Jellyfin otimiza o banco de dados ao desligar; matá-lo no meio estragaria a cópia limpa.
STOP = ["--timeout", "120"]
PROJECT = "com.docker.compose.project"  # onde o Compose anota, em cada container, o nome da stack dele
# Serviços com senha própria. O Deluge vem antes dos que entram nele; o Seerr usa a do Jellyfin.
WITH_PASSWORD = ("deluge", "sonarr", "sonarr_anime", "radarr", "lidarr", "prowlarr", "bazarr", "jellyfin")
APT_ENV = {**os.environ, "DEBIAN_FRONTEND": "noninteractive", "NEEDRESTART_MODE": "a"}


class RebootRequired(Exception):
    pass


class Installer:
    def __init__(self, store, options):
        self.store = store
        self.opt = options  # stack_dir, project, port
        self.lock = threading.Lock()
        self.thread = None
        self.minding = False
        self.leftover = False  # falta ver se algo ficou pela metade quando o servidor desligou
        self.guard = Guard(store, self)
        self.kind = "install"
        self.steps = []
        self.log_lines = collections.deque(maxlen=2000)
        self.log_seq = 0
        self.error = None
        self.restoring = None
        if store.phase == "installing":
            # O serviço caiu no meio (reinício, por exemplo): o usuário continua de onde parou.
            store.set_phase("failed")
            self.error = {"error": "interrupted", "params": {}}
        elif store.phase == "reboot" and store.get("boot_id") != boot_id():
            store.set_phase("resume")
        else:
            self.leftover = bool(store.applied)

    # ------------------------------------------------------------ utilidades

    @property
    def running(self):
        return bool(self.thread and self.thread.is_alive())

    @property
    def busy(self):
        return self.running or self.minding

    def refuse_if_busy(self):
        if self.busy:
            raise WizardError("install_running", 409)

    def log(self, text):
        for secret in self._sensitive():
            text = text.replace(secret, "********")
        with self.lock:
            for line in text.rstrip().splitlines():
                self.log_seq += 1
                self.log_lines.append((self.log_seq, re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", line)[:500]))

    def _sensitive(self):
        vpn_env = self.store.secret("vpn_env") or {}
        values = [v for k, v in vpn_env.items() if re.search("KEY|PASSWORD|USER", k)]
        values += list(self.store.secret("api_keys").values())
        values += [self.store.secret("app_password"), *self.old_passwords]
        return [v for v in values if v]

    def stream(self, cmd, timeout=1800, env=None, cwd=None):
        """Roda um comando mostrando a saída ao vivo na página."""
        self.log("$ " + " ".join(cmd))
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=env,
                             cwd=cwd, errors="replace")
        killer = threading.Timer(timeout, p.kill)
        killer.start()
        tail = collections.deque(maxlen=5)
        try:
            for line in p.stdout:
                if line.strip():
                    tail.append(line.strip())
                    self.log(line)
            code = p.wait()
        finally:
            killer.cancel()
        if code:
            detail = " ".join(tail)[-400:]
            for secret in self._sensitive():
                detail = detail.replace(secret, "********")
            raise WizardError("command_failed", 500, command=" ".join(cmd[:3]), detail=detail)

    @property
    def project(self):
        """O nome da stack no Docker. Até a 0.8.1 o padrão era outro, e trocá-lo largaria os containers que já existem."""
        ours = self.store.applied or compose.is_ours(self.opt.stack_dir)  # a pasta pode ter a stack de outra pessoa
        return ours and compose.project_name(self.opt.stack_dir) or self.opt.project

    def compose_cmd(self, *args):
        d = self.opt.stack_dir
        return ["docker", "compose", "--progress", "plain", "-p", self.project, "--project-directory", d,
                "-f", os.path.join(d, "compose.yaml"), *args]

    def compose(self, *args, timeout=60):
        return system.run(self.compose_cmd(*args), timeout=timeout)

    def held_ports(self):
        """{porta: serviço} que os containers desta stack ocupam agora."""
        if not os.path.exists(os.path.join(self.opt.stack_dir, "compose.yaml")):
            return {}
        return {p["PublishedPort"]: c["Service"] for c in self.containers()
                for p in c.get("Publishers") or [] if p.get("PublishedPort")}

    def release_ports(self, config):
        """Derruba a stack se uma porta vai mudar de serviço; o Docker recusaria a troca a quente."""
        wanted = compose.published_ports(self.build(config)[0])
        if any(wanted.get(port, name) != name for port, name in self.held_ports().items()):
            self.stream(self.compose_cmd("down", "--remove-orphans"), timeout=180)

    def build(self, config):
        return compose.build(config, self.project, self.store.secret("vpn_env") or {},
                             self.store.secret("api_keys"))

    @property
    def backups(self):
        return os.path.join(self.store.dir, "backups")

    def running_images(self):
        """{serviço: {ref, id, digest}} das imagens que os containers usam agora."""
        ids = self.compose("ps", "-aq").stdout.split()
        if not ids:
            return {}
        fmt = '{{index .Config.Labels "com.docker.compose.service"}} {{.Config.Image}} {{.Image}}'
        out = {}
        for line in system.run(["docker", "inspect", "--format", fmt, *ids]).stdout.splitlines():
            service, ref, image = line.split()
            digests = system.run(["docker", "image", "inspect", image, "--format", "{{join .RepoDigests \" \"}}"],
                                 check=False).stdout.split()
            repo = ref.rsplit(":", 1)[0]
            out[service] = {"ref": ref, "id": image, "digest": next((d for d in digests if d.startswith(repo + "@")), None)}
        return out

    def crashing(self):
        """Serviços cujo container cai logo depois de ligar."""
        ids = self.compose("ps", "-aq").stdout.split()
        fmt = '{{index .Config.Labels "com.docker.compose.service"}} {{.RestartCount}}'
        lines = system.run(["docker", "inspect", "--format", fmt, *ids]).stdout.splitlines() if ids else []
        return {line.split()[0] for line in lines if int(line.split()[1]) >= 3}

    def use_images(self, images):
        """Faz cada nome (`...:latest`) apontar de novo para a imagem indicada."""
        for i in images.values():
            if image_id(i["ref"]) != i["id"]:
                system.run(["docker", "tag", i["id"], i["ref"]])

    def backup_tag(self, service, backup_id):
        return f"{BACKUP_IMAGES}/{self.project}-{service}:{backup_id}"

    def containers(self):
        out = self.compose("ps", "-a", "--format", "json").stdout.strip()
        if out.startswith("["):
            return json.loads(out)
        return [json.loads(line) for line in out.splitlines() if line.strip()]

    # O que é de outros programas deste servidor.

    def strangers(self):
        """Os containers que não são desta stack: (nome, stack dele, pasta da stack dele, pastas em que ele grava)."""
        name, here = self.project, os.path.realpath(self.opt.stack_dir)
        ids = system.run(["docker", "ps", "-aq"]).stdout.split()
        # Sem `check`: se um deles acabou de ser removido, a resposta ainda traz os outros.
        found = system.run(["docker", "container", "inspect", *ids], check=False).stdout if ids else ""
        for c in json.loads(found or "[]"):
            labels = c["Config"]["Labels"] or {}
            stack, folder = labels.get(PROJECT), labels.get(PROJECT + ".working_dir")
            if stack != name or not folder or os.path.realpath(folder) != here:
                yield c["Name"].lstrip("/"), stack, folder, [m["Source"] for m in c["Mounts"] if m["Type"] == "bind" and m["RW"]]

    def refuse_if_name_taken(self):
        """Para o Compose, duas stacks com o mesmo nome são uma só: `up` e `down` removeriam os containers da outra."""
        name = self.project
        for container, stack, folder, _ in self.strangers():
            if stack == name:
                raise WizardError("project_taken", 409, name=name, place=folder or container)

    def refuse_if_settings_taken(self, appdata):
        """Dois programas no mesmo banco de dados estragariam os ajustes um do outro."""
        if self.store.applied:  # a pasta não muda mais, e a pessoa pode ter programas que mexem nela de propósito
            return
        ours = tuple(os.path.join(os.path.realpath(appdata), name, "") for name in [*WITH_SETTINGS, "gluetun"])
        for container, _, _, folders in self.strangers():
            for path in folders:
                if os.path.join(os.path.realpath(path), "").startswith(ours):
                    raise WizardError("appdata_taken", 409, container=container, path=path)

    def settings_found(self, appdata):
        """Os serviços que já têm ajustes ali, de outra stack ou de uma instalação anterior. Instalar passaria a usá-los."""
        if self.store.phase != "setup" and compose.settings_folder(self.opt.stack_dir) == appdata:  # são dos nossos
            return []
        found = []
        for name in WITH_SETTINGS:
            with contextlib.suppress(OSError):
                if os.listdir(os.path.join(appdata, name)):
                    found.append(name)
        return found

    # ------------------------------------------------------------ execução

    def plan(self, config):
        steps = ["check"]
        if config["gpu"] == "nvidia":
            steps.append("gpu")
        steps += ["folders", "files", "pull"]
        if config["vpn"]["enabled"]:
            steps.append("vpn")
        return steps + ["start", *self.with_password(config), "seerr"]

    def with_password(self, config):
        return [n for n in WITH_PASSWORD if n in enabled_services(config)]

    def start(self):
        with self.lock:
            self.refuse_if_busy()
            config = self.store.config
            if not config["paths"]["data"] or not config["username"] or not self.store.secret("app_password"):
                raise WizardError("config_incomplete")
            self.store.set_phase("installing")
            self._launch("install", self.plan(config), config)

    def start_update(self, config):
        self.guard.require(config)
        self.guard.require_card(config)
        self.refuse_if_name_taken()
        with self.lock:
            self.refuse_if_busy()
            if self.old_passwords:  # o backup guardaria serviços com senhas diferentes
                raise WizardError("password_pending", 409)
            self._launch("update", ["update_pull", "backup", "start", "update_check"], config)

    def start_restore(self, backup_id):
        found = backup.load(self.backups, backup_id)
        config = complete(found["config"])
        # Ligado, o Watchtower traria de volta a versão que a pessoa acabou de desfazer.
        config["services"]["watchtower"] = False
        for use in self.guard.missing(config):  # a pessoa pode ter trocado de disco depois porque aquele quebrou
            config["paths"][use] = self.store.applied["paths"][use]
        self.guard.require(config)
        if not self.store.get("job"):  # se ela já tinha começado, está tudo parado, e os outros ainda podem ligar
            self.guard.require_card(config)
        self.refuse_if_name_taken()
        with self.lock:
            self.refuse_if_busy()
            self.restoring = found
            self._launch("restore", ["restore", "start", "update_check"], config)

    @property
    def old_passwords(self):
        """Senhas que algum serviço ainda pode ter: só existem enquanto uma troca ou a primeira instalação não termina."""
        return self.store.secret("old_passwords") or []

    @property
    def old_usernames(self):
        """O mesmo para o usuário, que só muda antes de a primeira instalação terminar."""
        return self.store.secret("old_usernames") or []

    def start_password(self, config, current, new):
        """Troca a senha deste painel e a de todos os serviços. Só começa se cada um puder receber a nova."""
        self.refuse_if_busy()
        self.guard.require(config)
        names = self.with_password(config)
        silent = [n for n in names if not answers(config["ports"][n])]
        if silent:
            raise WizardError("password_not_ready", 409, services=" ".join(silent))
        old = [current, *self.old_passwords]
        for name in names:
            try:
                self.password_change(config, name, old, new)
            except WizardError as e:
                if e.code != "app_password":
                    raise
                raise WizardError("password_unknown", 409, app=name)
        with self.lock:
            self.refuse_if_busy()
            backup.note_password(self.backups, self.store.secret("password_hash"))
            self.store.set_secrets(password_hash=hash_secret(new), app_password=new, old_passwords=old)
            self.store.set_setup_code(None)
            self._launch("password", names, config)

    def finish_password(self):
        """Continua uma troca que parou no meio."""
        config = self.store.applied
        if self.old_passwords:
            self.guard.require(config)
        with self.lock:
            self.refuse_if_busy()
            if self.old_passwords:
                self._launch("password", self.with_password(config), config)

    def password_change(self, config, name, old, new):
        """Confere que o serviço pode receber a senha nova e devolve a função que faz a troca nele."""
        port, username = config["ports"][name], config["username"]
        if name == "deluge":
            return deluge.password_change(port, [*old, new], new)
        if name == "jellyfin":
            return jellyfin.password_change(port, username, [*old, new], new)
        if name == "bazarr":
            return bazarr.password_change(port, config["paths"]["appdata"], username, new)
        return arr.password_change(name, port, self.store.secret("api_keys")[name], username, new,
                                   internal_host(config, "deluge"))

    def _unfinished(self):
        """Continua o que estava em andamento quando o servidor desligou."""
        job = self.store.get("job")
        if job:
            self._recover(job)
        else:
            self._card_is_back(self.store.applied)
            self.finish_password()

    def _card_is_back(self, config):
        """Liga o Jellyfin que parou enquanto a placa esperava este reinício: o Docker não tenta de novo em todos os casos."""
        if config["gpu"] != "nvidia":
            return
        off = [c["ID"] for c in self.containers() if c["Service"] == "jellyfin" and c["State"] in ("created", "exited")]
        # Sem erro nenhum, foi a pessoa que o parou.
        if off and system.run(["docker", "inspect", "--format", "{{.State.Error}}", *off]).stdout.strip() and not self.guard.card(config):
            print("a placa voltou; ligando: jellyfin", file=sys.stderr, flush=True)
            with self._minding():
                system.run(["docker", "start", *off], timeout=60, check=False)

    def _recover(self, job):
        """O servidor desligou com os serviços parados: termina ou desfaz o que estava em andamento."""
        if job["kind"] == "restore":
            return self.start_restore(job["id"])
        with self.lock:
            self.refuse_if_busy()
            self._launch("update", ["recover", "start", "update_check"], self.store.applied)

    # Falta de um disco: quem decide quando parar e religar é guard.py.

    @contextlib.contextmanager
    def _minding(self):
        """Nada pode começar no meio de uma parada por falta de disco."""
        with self.lock:
            self.refuse_if_busy()
            self.minding = True
        try:
            yield
        finally:
            self.minding = False

    def hold(self, names):
        """Para estes serviços até o disco deles voltar."""
        held = self.store.get("held") or []
        if not set(names) <= set(held):
            # Antes de parar: o Docker não religa sozinho o que foi parado, nem depois de um reinício.
            with contextlib.suppress(OSError):  # com o disco do sistema cheio, parar é ainda mais urgente
                self.store.set("held", sorted({*held, *names}))
        on = names and [c["Service"] for c in self.containers()
                        if c["Service"] in names and c["State"] in ("running", "restarting", "paused")]
        if on:
            print("um disco sumiu; parando:", *on, file=sys.stderr, flush=True)
            with self._minding():
                self.compose("stop", *STOP, *on, timeout=300)

    def resume(self):
        """Os discos estão no lugar: religa o que `hold` parou e continua o que ficou pela metade ao desligar o servidor."""
        held = set(self.store.get("held") or [])
        stay = {"jellyfin"} if "jellyfin" in held and self.guard.card(self.store.applied) else set()  # ele ainda não ligaria
        if held - stay and not (self.leftover and self.store.get("job")):  # uma atualização pela metade já termina ligando todos
            off = {c["Service"]: c["ID"] for c in self.containers()
                   if c["Service"] in held - stay and c["State"] in ("created", "exited", "dead")}
            if off:
                print("o disco voltou; ligando:", *off, file=sys.stderr, flush=True)
                with self._minding():
                    if "gluetun" in off:  # recém-ligado, ele ainda não bloqueia a internet de quem usa a rede dele
                        system.run(["docker", "start", off["gluetun"]], timeout=60, check=False)
                        wait_healthy(lambda: off["gluetun"], 60)
                    # `up` poderia trocar a versão de um serviço sem backup.
                    system.run(["docker", "start", *off.values()], timeout=300)
        if held != stay:
            self.store.set("held", sorted(stay) or None)
        if self.leftover:
            self._unfinished()
            self.leftover = False

    def _job(self, job):
        """Registra em disco que os serviços estão parados por nossa causa; None encerra."""
        self.store.set_phase(self.store.phase, job=job)

    def _launch(self, kind, steps, config):
        self.kind = kind
        self.steps = [{"id": s, "status": "pending"} for s in steps]
        self.error = None
        self.log_lines.clear()
        self.thread = threading.Thread(target=self._run, args=(config,), daemon=True)
        self.thread.start()

    def _run(self, config):
        step = None
        try:
            for step in self.steps:
                step["status"] = "running"
                started = time.monotonic()
                note = self._do(config, step["id"])
                if note:
                    step["note"] = note
                step["status"] = "done"
                step["seconds"] = round(time.monotonic() - started)
            if self.old_passwords or self.old_usernames:
                # Sem a conta nova gravada no disco, uma queda de energia traria a antiga de volta.
                system.run(["sync", "-f", config["paths"]["appdata"]], timeout=300, check=False)
            if self.kind == "install":
                # Com tudo configurado, só o hash da senha e as chaves de API precisam ficar.
                password, hashed = self.store.secret("app_password"), self.store.secret("password_hash")
                if not check_secret(password, hashed):  # com a mesma senha, o hash continua igual ao dos backups
                    hashed = hash_secret(password)
                self.store.set_secrets(password_hash=hashed, app_password=None, old_passwords=None, old_usernames=None)
                self.store.set_setup_code(None)
                self.store.set_phase("done", applied=config, gpu_rebooted=False)
            elif self.kind == "password":
                # Uma mudança de configuração que parou antes disto ainda vai precisar da senha.
                keep = self.store.secret("app_password") if self.store.phase != "done" else None
                self.store.set_secrets(old_passwords=None, app_password=keep)
        except RebootRequired:
            step["status"] = "reboot"
            self.store.set_phase("reboot", boot_id=boot_id())
        except WizardError as e:
            self._failed(step, e)
        except Exception as e:  # erro inesperado também precisa chegar à página
            self.log(traceback.format_exc())
            self._failed(step, WizardError("unexpected", 500, detail=f"{type(e).__name__}: {e}"))

    def _do(self, config, name):
        if self.kind == "password":
            return self.password_change(config, name, self.old_passwords, self.store.secret("app_password"))()
        handler = getattr(self, "step_" + name, None)
        return handler(config) if handler else self.step_arr(config, name)

    def _failed(self, step, error):
        step["status"] = "failed"
        self.error = error.as_dict()
        self.log(f"{error.code} {error.params}")
        if self.kind == "install":
            self.store.set_phase("failed")

    def snapshot(self, since=0):
        with self.lock:
            lines = [l for l in self.log_lines if l[0] > since]
        return {"phase": self.store.phase, "kind": self.kind, "running": self.running, "steps": self.steps, "error": self.error, "log": lines}

    # ------------------------------------------------------------ etapas

    def step_check(self, config):
        system.run(["docker", "info"], timeout=20)
        if not compose.is_ours(self.opt.stack_dir):
            raise WizardError("stack_foreign", path=self.opt.stack_dir)
        self.refuse_if_name_taken()
        problems = settings.check_ports(config, self.opt.port, self.held_ports(),
                                        torrent=not config["vpn"]["enabled"])
        if problems:
            name = next(iter(problems))
            raise WizardError(problems[name], service=name, port=config["ports"][name])
        system.check_storage(**config["paths"])
        self.refuse_if_settings_taken(config["paths"]["appdata"])
        if config["vpn"]["enabled"] and not os.path.exists("/dev/net/tun"):
            system.run(["modprobe", "tun"])

    def step_gpu(self, config):
        outdated = system.nvidia_outdated()  # o Ubuntu já instalou o driver novo: só falta reiniciar
        if not outdated and not system.nvidia_driver_ready():
            self.stream(["apt-get", "update"], env=APT_ENV)
            self.stream(["apt-get", "install", "-y", "ubuntu-drivers-common"], env=APT_ENV)
            self.stream(["ubuntu-drivers", "install"], env=APT_ENV)
        if not shutil.which("nvidia-ctk"):
            self.stream(["apt-get", "install", "-y", "gpg", "ca-certificates"], env=APT_ENV)
            with urllib.request.urlopen(NVIDIA_REPO + "/gpgkey", timeout=30) as r:
                key = r.read()
            subprocess.run(["gpg", "--batch", "--yes", "--dearmor", "-o", NVIDIA_KEYRING], input=key, check=True)
            os.chmod(NVIDIA_KEYRING, 0o644)
            write_private(NVIDIA_LIST, f"deb [signed-by={NVIDIA_KEYRING}] {NVIDIA_REPO}/stable/deb/$(ARCH) /\n", 0o644)
            self.stream(["apt-get", "update"], env=APT_ENV)
            self.stream(["apt-get", "install", "-y", "nvidia-container-toolkit"], env=APT_ENV)
        if not system.nvidia_runtime_ready():
            self.stream(["nvidia-ctk", "runtime", "configure", "--runtime=docker"])
            self.stream(["systemctl", "restart", "docker"])
        if not system.nvidia_driver_ready():
            # Driver recém-instalado: o módulo do kernel só carrega depois de reiniciar.
            if self.store.get("gpu_rebooted") and not outdated:
                raise WizardError("gpu_driver_failed", 500)
            self.store.set_phase("installing", gpu_rebooted=True)
            raise RebootRequired

    def data_dirs(self, config):
        data = config["paths"]["data"]
        return [data] + [os.path.join(data, d) for d in TORRENT_DIRS] + \
               [data + path.removeprefix("/data") for path in libraries(config).values()]

    def step_folders(self, config):
        for path in self._make_folders(config):
            if not system.writable_by(path, config["puid"], config["pgid"]):
                raise WizardError("path_not_writable", path=path, uid=config["puid"])

    def _make_folders(self, config):
        """Cria as pastas que faltam. Devolve as que os serviços precisam poder gravar."""
        appdata = config["paths"]["appdata"]
        used = self.data_dirs(config) + [os.path.join(appdata, n) for n in enabled_services(config) if n in WITH_SETTINGS]
        tunnel = [os.path.join(appdata, "gluetun")] if config["vpn"]["enabled"] else []  # roda como root: não importa de quem é
        for path in system.make_dirs([appdata, *used, *tunnel], config["puid"], config["pgid"]):
            self.log("+ " + path)
        system.docker_waits_for(config["paths"].values())
        return used

    def step_files(self, config):
        compose.write(self.opt.stack_dir, *self.build(config))
        self.compose("config", "--quiet")
        self.log(self.opt.stack_dir + "/compose.yaml")

    def step_pull(self, config):
        # Mudar uma opção no painel não pode atualizar um serviço, porque aqui não há backup. Por isso
        # o que já roda fica na mesma imagem, mesmo que uma atualização interrompida (ou outra stack)
        # tenha baixado uma mais nova, e só é baixado o que falta; `pull --policy missing` baixaria
        # `latest` de novo.
        self.use_images(self.running_images())
        missing = [n for n, s in self.build(config)[0]["services"].items() if not image_id(s["image"])]
        if missing:
            self._download(missing)

    def _download(self, names):
        """Baixa as imagens destes serviços. Se o registro recusar alguma, pede uma por vez, para não repetir as que já vieram."""
        try:
            self.stream(self.compose_cmd("pull", *names), timeout=3600)
        except WizardError:
            for name in names:
                insist(lambda: self.stream(self.compose_cmd("pull", name), timeout=3600))

    def step_update_pull(self, config):
        images = self.running_images()
        try:
            self._download(list(self.build(config)[0]["services"]))
        except WizardError:
            self.use_images(images)
            raise

    def step_backup(self, config):
        images = self.running_images()
        changed = [n for n, i in images.items() if image_id(i["ref"]) != i["id"]]
        if not changed:
            return "up_to_date"
        appdata = config["paths"]["appdata"]
        names = [n for n in enabled_services(config) if os.path.isdir(os.path.join(appdata, n))]
        try:
            backup.require_space(self.store.dir, backup.measure(appdata, names))
            self._job({"kind": "update", "saved": False, "images": images})
            # Parados, os bancos de dados ficam completos no disco.
            self.stream(self.compose_cmd("stop", *STOP), timeout=300)
            saved = backup.save(self.backups, appdata, names, {
                "config": config, "images": images, "changed": changed,
                **{k: self.store.secret(k) for k in ("vpn_env", "password_hash")}})
            for service, i in images.items():
                system.run(["docker", "tag", i["id"], self.backup_tag(service, saved)])
        except Exception:
            self.use_images(images)
            self._undo()
            raise
        self._job({"kind": "update", "saved": True, "images": images})
        self.log(f"backup {saved}")
        for old in backup.prune(self.backups):
            self.forget_images(old)

    def forget_images(self, backup_id):
        listed = system.run(["docker", "image", "ls", "--format", "{{.Repository}}:{{.Tag}}",
                             "--filter", f"reference={BACKUP_IMAGES}/{self.project}-*:{backup_id}"], check=False)
        for tag in listed.stdout.split():
            system.run(["docker", "rmi", tag], check=False, timeout=120)

    def step_recover(self, config):
        job = self.store.get("job")
        if not job["saved"]:
            self.use_images(job["images"])

    def step_restore(self, config):
        found = self.restoring
        self._make_folders(config)  # se os ajustes mudaram de disco, falta o que não vai no backup
        backup.require_space(config["paths"]["appdata"], found["raw"])
        for service, i in found["images"].items():
            if not image_id(i["id"]):  # alguém limpou as imagens antigas; o registro costuma ter
                if not i["digest"]:
                    raise WizardError("backup_image_missing", 502, service=service)
                insist(lambda: self.stream(["docker", "pull", "-q", i["digest"]], timeout=1800))
        undone = {i["id"] for i in self.running_images().values()}
        self._job({"kind": "restore", "id": found["id"]})
        self.stream(self.compose_cmd("down", "--remove-orphans", *STOP), timeout=300)
        try:
            backup.restore(self.backups, config["paths"]["appdata"], found["id"])
        except WizardError:
            self._undo()
            raise
        self.use_images(found["images"])
        drop_unnamed(undone)
        now = self.store.secret("password_hash")
        then = found.get("password_hash", now)
        # Os serviços voltam com a senha daquele momento, e o painel volta junto.
        self.store.set_secrets(vpn_env=found["vpn_env"], password_hash=then, app_password=None, old_passwords=None)
        self.store.set_config(config)
        self.store.set_phase("done", applied=config)
        compose.write(self.opt.stack_dir, *self.build(config))
        return "old_password" if then != now else None

    def step_vpn(self, config):
        self.release_ports(config)
        self.stream(self.compose_cmd("up", "-d", "gluetun"), timeout=120)
        status = wait_healthy(lambda: self.compose("ps", "-aq", "gluetun").stdout.strip(), 90)
        if status != "healthy":
            error = self.vpn_problem(status)
            self.compose("stop", "gluetun")  # não fica tentando em segundo plano
            raise error
        inside = self.vpn_ip()
        self.log(f"VPN: {inside}")
        return "vpn_same_ip" if inside and inside == public_ip() else None

    def vpn_problem(self, status):
        log = self.compose("logs", "--no-color", "--no-log-prefix", "--tail", "30", "gluetun").stdout
        self.log(log)
        return vpn_error(status, log)

    def vpn_ip(self):
        try:
            return self.compose("exec", "-T", "gluetun", "cat", "/tmp/gluetun/ip", timeout=10).stdout.strip() or None
        except WizardError:
            return None

    def step_start(self, config):
        self.release_ports(config)
        self._up(config)

    def _up(self, config):
        applied = self.store.applied
        if applied and applied["paths"] != config["paths"]:
            # Se uma etapa seguinte falhar, os serviços já estarão nas pastas novas.
            self.store.set("applied", {**applied, "paths": config["paths"]})
        try:
            self.stream(self.compose_cmd("up", "-d", "--remove-orphans"), timeout=600)
        except WizardError:
            vpn = ["gluetun"] if config["vpn"]["enabled"] else []
            if not vpn and not self.guard.card(config):
                raise
            # Quando um serviço não liga, o Compose desiste dos outros. Um por vez, só fica parado quem não consegue.
            # Os que usam a VPN podem ligar mesmo sem ela: o gluetun bloqueia a internet deles até o túnel voltar.
            for name in vpn + enabled_services(config):
                system.run(self.compose_cmd("up", "-d", "--no-deps", name), check=False, timeout=300)
            self.guard.require_card(config)  # antes da VPN, que ainda pode estar conectando
            if vpn:
                status = wait_healthy(lambda: self.compose("ps", "-aq", "gluetun").stdout.strip(), 1)
                if status != "healthy":
                    raise self.vpn_problem(status)
            raise
        finally:
            if self.store.get("job"):
                self._job(None)

    def _undo(self):
        """Religa a stack como estava; quem chama mostra o erro que causou a parada."""
        try:
            self._up(self.store.applied)
        except WizardError:
            pass  # já está nos registros

    def step_update_check(self, config):
        """Cada serviço precisa voltar a responder; converter o banco de dados pode levar minutos."""
        waiting = {n: config["ports"][n] for n in enabled_services(config) if n in config["ports"]}
        deadline = time.monotonic() + CHECK_SECONDS
        while waiting and time.monotonic() < deadline:
            waiting = {n: p for n, p in waiting.items() if not answers(p)}
            if waiting and set(waiting) <= self.crashing():
                break  # esperar mais não adianta
            time.sleep(1 if waiting else 0)
        stopped = {c["Service"] for c in self.containers() if c["State"] != "running"}
        silent = [n for n in enabled_services(config) + ["gluetun"] if n in waiting or n in stopped]
        if silent:
            raise WizardError("update_unhealthy", 502, services=" ".join(silent))

    def step_deluge(self, config):
        deluge.configure(config["ports"]["deluge"], self.store.secret("app_password"),
                         compose.torrent_port(config), old=self.old_passwords)

    def step_arr(self, config, name):
        folders = [libraries(config)[name]]
        if name == "sonarr" and config["anime_folder"]:
            folders.append(libraries(config)["sonarr_anime"])
        arr.configure(name, config["ports"][name], self.store.secret("api_keys")[name],
                      folders, quality_of(config, name), config["audio"], config["language"],
                      internal_host(config, "deluge"), config["username"], self.store.secret("app_password"))

    def step_prowlarr(self, config):
        keys = self.store.secret("api_keys")
        # Com VPN, Prowlarr e FlareSolverr dividem a mesma rede e se veem em localhost.
        flare = "localhost" if config["vpn"]["enabled"] else "flaresolverr"
        targets = {n: (f"http://{n}:{SERVICES[n]['port']}", keys[n])
                   for n in ("sonarr", "sonarr_anime", "radarr", "lidarr") if n in enabled_services(config)}
        arr.configure_prowlarr(config["ports"]["prowlarr"], keys["prowlarr"],
                               f"http://{internal_host(config, 'prowlarr')}:9696", f"http://{flare}:8191/",
                               targets, config["username"], self.store.secret("app_password"))

    def step_bazarr(self, config):
        keys = self.store.secret("api_keys")
        bazarr.configure(config["ports"]["bazarr"], config["paths"]["appdata"], config["username"],
                         self.store.secret("app_password"), config["language"], keys["sonarr"], keys["radarr"])

    def step_jellyfin(self, config):
        device = system.render_node(config["gpu"]) if config["gpu"] in ("intel", "amd") else None
        # Depois da instalação, a pessoa pode ter ajustado isto no próprio Jellyfin: só mexe se a escolha mudou.
        before = self.store.applied and complete(self.store.applied)["audio"]
        jellyfin.configure(config["ports"]["jellyfin"], config["username"], self.store.secret("app_password"),
                           config["language"], libraries(config), config["gpu"], device,
                           config["audio"] if config["audio"] != before else None,
                           old=self.old_passwords, old_usernames=self.old_usernames)

    def step_seerr(self, config):
        keys = self.store.secret("api_keys")
        folders = libraries(config)
        arrs = {n: (profile_name(quality_of(config, n), config["audio"]), keys[n], folders[n], SERVICES[n]["port"],
                    config["ports"][n])
                for n in ("radarr", "sonarr", "sonarr_anime") if n in enabled_services(config)}
        seerr.configure(config["ports"]["seerr"], config["username"], self.store.secret("app_password"),
                        config["language"], arrs, folders["sonarr_anime"] if config["anime_folder"] else None)


# ---------------------------------------------------------------- funções soltas

def insist(download):
    """O registro às vezes recusa por excesso de pedidos. Repetir aproveita o que já foi baixado."""
    for wait in PULL_WAITS:
        try:
            return download()
        except WizardError:
            time.sleep(wait)
    return download()


def image_id(ref):
    """Id local da imagem, ou None se ela não está neste servidor."""
    return system.run(["docker", "image", "inspect", ref, "--format", "{{.Id}}"], check=False).stdout.strip() or None


def drop_unnamed(images):
    """Apaga as que ficaram sem nome nenhum. Sem --force, o Docker mantém as que algum container usa."""
    for image in images:
        names = system.run(["docker", "image", "inspect", image, "--format", "{{len .RepoTags}}"], check=False)
        if names.stdout.strip() == "0":
            system.run(["docker", "rmi", image], check=False, timeout=120)


def answers(port):
    """O serviço atende? Um 5xx é ele dizendo que ainda está iniciando."""
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        c.request("GET", "/")
        return c.getresponse().status < 500
    except (OSError, http.client.HTTPException):
        return False
    finally:
        c.close()


def boot_id():
    with open("/proc/sys/kernel/random/boot_id") as f:
        return f.read().strip()


def wait_healthy(container, timeout):
    """Espera o healthcheck; `container` é uma função porque o id surge depois do `up`.

    Um container que já terminou recusou a própria configuração: não adianta esperar.
    """
    deadline = time.monotonic() + timeout
    status = "missing"
    while time.monotonic() < deadline:
        cid = container()
        if cid:
            status = system.run(["docker", "inspect", "--format", "{{if or .State.Restarting (eq .State.Status "
                                 "\"exited\")}}exited{{else}}{{.State.Health.Status}}{{end}}", cid],
                                check=False).stdout.strip()
            if status in ("healthy", "exited"):
                break
        time.sleep(1)
    return status


def vpn_error(status, log):
    """O gluetun termina quando recusa a configuração, e diz o motivo na linha ERROR."""
    reason = re.search(r"ERROR (.+)", re.sub(r"\x1b\[[0-9;]*m", "", log))
    if status == "exited" and reason:
        return WizardError("vpn_rejected", 502, detail=reason[1].strip()[:400])
    return WizardError("vpn_failed", 502)


def public_ip():
    """IP público sem VPN, para comparar com o de dentro do túnel."""
    try:
        with urllib.request.urlopen("https://1.1.1.1/cdn-cgi/trace", timeout=8) as r:
            m = re.search(r"^ip=(.+)$", r.read().decode(), re.M)
            return m[1] if m else None
    except OSError:
        return None


def test_vpn(env, project):
    """Sobe um gluetun temporário com as credenciais informadas e o remove em seguida."""
    name = f"{project}-vpntest-{os.getpid()}"
    if system.run(["docker", "image", "inspect", GLUETUN_IMAGE], check=False).returncode:
        insist(lambda: system.run(["docker", "pull", "-q", GLUETUN_IMAGE], timeout=300))
    with tempfile.TemporaryDirectory() as tmp:
        envfile = os.path.join(tmp, "env")
        write_private(envfile, "".join(f"{k}={v}\n" for k, v in env.items()))
        try:
            system.run(["docker", "run", "-d", "--name", name, "--cap-add", "NET_ADMIN",
                        "--device", "/dev/net/tun", "--env-file", envfile, GLUETUN_IMAGE], timeout=60)
            status = wait_healthy(lambda: name, 45)
            if status != "healthy":
                r = system.run(["docker", "logs", name], check=False)
                raise vpn_error(status, r.stdout + r.stderr)
            inside = ""
            for _ in range(10):
                inside = system.run(["docker", "exec", name, "cat", "/tmp/gluetun/ip"], check=False).stdout.strip()
                if inside:
                    break
                time.sleep(1)
        finally:
            system.run(["docker", "rm", "-f", name], check=False, timeout=60)
    outside = public_ip()
    return {"ip": inside, "outside": outside, "same": bool(inside and inside == outside)}
