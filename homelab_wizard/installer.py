"""Executa a instalação em etapas que podem ser repetidas sem estragar o que já está pronto."""

import collections
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import traceback
import urllib.request

from . import compose, settings, system
from .apps import arr, bazarr, deluge, jellyfin, seerr
from .auth import hash_secret
from .catalog import (GLUETUN_IMAGE, LIBRARY, SERVICES, TORRENT_DIRS, enabled_services, internal_host)
from .errors import WizardError
from .state import write_private

NVIDIA_KEYRING = "/usr/share/keyrings/nvidia-container-toolkit-keyring.gpg"
NVIDIA_LIST = "/etc/apt/sources.list.d/nvidia-container-toolkit.list"
NVIDIA_REPO = "https://nvidia.github.io/libnvidia-container"
APT_ENV = {**os.environ, "DEBIAN_FRONTEND": "noninteractive", "NEEDRESTART_MODE": "a"}


class RebootRequired(Exception):
    pass


class Installer:
    def __init__(self, store, options):
        self.store = store
        self.opt = options  # stack_dir, project, port
        self.lock = threading.Lock()
        self.thread = None
        self.kind = "install"
        self.steps = []
        self.log_lines = collections.deque(maxlen=2000)
        self.log_seq = 0
        self.error = None
        if store.phase == "installing":
            # O serviço caiu no meio (reinício, por exemplo): o usuário continua de onde parou.
            store.set_phase("failed")
            self.error = {"error": "interrupted", "params": {}}
        elif store.phase == "reboot" and store.get("boot_id") != boot_id():
            store.set_phase("resume")

    # ------------------------------------------------------------ utilidades

    @property
    def running(self):
        return bool(self.thread and self.thread.is_alive())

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
        values.append(self.store.secret("app_password"))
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

    def compose_cmd(self, *args):
        d = self.opt.stack_dir
        return ["docker", "compose", "--progress", "plain", "-p", self.opt.project, "--project-directory", d,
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
        return compose.build(config, self.opt.project, self.store.secret("vpn_env") or {},
                             self.store.secret("api_keys"))

    def containers(self):
        out = self.compose("ps", "-a", "--format", "json").stdout.strip()
        if out.startswith("["):
            return json.loads(out)
        return [json.loads(line) for line in out.splitlines() if line.strip()]

    # ------------------------------------------------------------ execução

    def plan(self, config):
        steps = ["check"]
        if config["gpu"] == "nvidia":
            steps.append("gpu")
        steps += ["folders", "files", "pull"]
        if config["vpn"]["enabled"]:
            steps.append("vpn")
        steps += ["start", "deluge"]
        enabled = enabled_services(config)
        steps += [n for n in ("sonarr", "sonarr_anime", "radarr", "lidarr") if n in enabled]
        steps.append("prowlarr")
        if "bazarr" in enabled:
            steps.append("bazarr")
        return steps + ["jellyfin", "seerr"]

    def start(self):
        with self.lock:
            if self.running:
                raise WizardError("install_running", 409)
            config = self.store.config
            if not config["paths"]["data"] or not config["username"] or not self.store.secret("app_password"):
                raise WizardError("config_incomplete")
            self.store.set_phase("installing")
            self._launch("install", self.plan(config), config)

    def start_update(self, config):
        with self.lock:
            if self.running:
                raise WizardError("install_running", 409)
            self._launch("update", ["update_pull", "start"], config)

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
                name = step["id"]
                handler = getattr(self, "step_" + name, None)
                note = handler(config) if handler else self.step_arr(config, name)
                if note:
                    step["note"] = note
                step["status"] = "done"
                step["seconds"] = round(time.monotonic() - started)
            if self.kind == "install":
                # Com tudo configurado, só o hash da senha e as chaves de API precisam ficar.
                self.store.set_secret("password_hash", hash_secret(self.store.secret("app_password")))
                self.store.set_secret("app_password", None)
                self.store.set_setup_code(None)
                self.store.set_phase("done", applied=config, gpu_rebooted=False)
        except RebootRequired:
            step["status"] = "reboot"
            self.store.set_phase("reboot", boot_id=boot_id())
        except WizardError as e:
            self._failed(step, e)
        except Exception as e:  # erro inesperado também precisa chegar à página
            self.log(traceback.format_exc())
            self._failed(step, WizardError("unexpected", 500, detail=f"{type(e).__name__}: {e}"))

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
        problems = settings.check_ports(config, self.opt.port, self.held_ports(),
                                        torrent=not config["vpn"]["enabled"])
        if problems:
            name = next(iter(problems))
            raise WizardError(problems[name], service=name, port=config["ports"][name])
        system.check_storage(**config["paths"])
        if config["vpn"]["enabled"] and not os.path.exists("/dev/net/tun"):
            system.run(["modprobe", "tun"])

    def step_gpu(self, config):
        if not system.nvidia_driver_ready():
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
            if self.store.get("gpu_rebooted"):
                raise WizardError("gpu_driver_failed", 500)
            self.store.set_phase("installing", gpu_rebooted=True)
            raise RebootRequired

    def data_dirs(self, config):
        data = config["paths"]["data"]
        enabled = enabled_services(config)
        return [data] + [os.path.join(data, d) for d in TORRENT_DIRS] + \
               [os.path.join(data, d) for n, d in LIBRARY.items() if n in enabled]

    def step_folders(self, config):
        uid, gid = config["puid"], config["pgid"]
        appdata = config["paths"]["appdata"]
        dirs = self.data_dirs(config)
        app_dirs = [appdata] + [os.path.join(appdata, n) for n in enabled_services(config)
                                if n not in ("flaresolverr", "watchtower")]
        for path in system.make_dirs(dirs + app_dirs, uid, gid):
            self.log("+ " + path)
        for path in dirs + app_dirs[1:]:
            if not system.writable_by(path, uid, gid):
                raise WizardError("path_not_writable", path=path, uid=uid)

    def step_files(self, config):
        compose.write(self.opt.stack_dir, *self.build(config))
        self.compose("config", "--quiet")
        self.log(self.opt.stack_dir + "/compose.yaml")

    def step_pull(self, config):
        self.stream(self.compose_cmd("pull", "--policy", "missing"), timeout=3600)

    def step_update_pull(self, config):
        self.stream(self.compose_cmd("pull"), timeout=3600)

    def step_vpn(self, config):
        self.release_ports(config)
        self.stream(self.compose_cmd("up", "-d", "gluetun"), timeout=120)
        status = wait_healthy(lambda: self.compose("ps", "-aq", "gluetun").stdout.strip(), 90)
        if status != "healthy":
            log = self.compose("logs", "--no-color", "--no-log-prefix", "--tail", "30", "gluetun").stdout
            self.log(log)
            self.compose("stop", "gluetun")  # não fica tentando em segundo plano
            raise vpn_error(status, log)
        inside = self.vpn_ip()
        self.log(f"VPN: {inside}")
        return "vpn_same_ip" if inside and inside == public_ip() else None

    def vpn_ip(self):
        try:
            return self.compose("exec", "-T", "gluetun", "cat", "/tmp/gluetun/ip", timeout=10).stdout.strip() or None
        except WizardError:
            return None

    def step_start(self, config):
        self.release_ports(config)
        self.stream(self.compose_cmd("up", "-d", "--remove-orphans"), timeout=600)

    def step_deluge(self, config):
        deluge.configure(config["ports"]["deluge"], self.store.secret("app_password"),
                         compose.torrent_port(config))

    def step_arr(self, config, name):
        arr.configure(name, config["ports"][name], self.store.secret("api_keys")[name],
                      "/data/" + LIBRARY[name], config["quality"], internal_host(config, "deluge"), config["username"],
                      self.store.secret("app_password"))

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
        folders = {n: "/data/" + d for n, d in LIBRARY.items() if n in enabled_services(config)}
        device = system.render_node(config["gpu"]) if config["gpu"] in ("intel", "amd") else None
        jellyfin.configure(config["ports"]["jellyfin"], config["username"], self.store.secret("app_password"),
                           config["language"], folders, config["gpu"], device)

    def step_seerr(self, config):
        keys = self.store.secret("api_keys")
        arrs = {n: (keys[n], "/data/" + LIBRARY[n], SERVICES[n]["port"], config["ports"][n])
                for n in ("radarr", "sonarr", "sonarr_anime") if n in enabled_services(config)}
        seerr.configure(config["ports"]["seerr"], config["username"], self.store.secret("app_password"),
                        config["language"], config["quality"], arrs)


# ---------------------------------------------------------------- funções soltas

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
        system.run(["docker", "pull", "-q", GLUETUN_IMAGE], timeout=300)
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
