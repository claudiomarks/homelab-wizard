"""Estado em disco: configuração escolhida, segredos e fase da instalação."""

import copy
import json
import os
import secrets
import threading

from .catalog import DEFAULT_PORTS, OPTIONAL

DEFAULT_CONFIG = {
    "language": "pt-BR",
    "timezone": "Etc/UTC",
    "puid": 1000,
    "pgid": 1000,
    "paths": {"data": "", "appdata": "/opt/appdata"},
    "services": {name: name not in ("sonarr_anime", "watchtower") for name in OPTIONAL},
    "anime_folder": False,  # animes em pasta própria, no Sonarr comum; não vale com o Sonarr Animes
    "quality": "1080p",  # dos filmes
    "series_quality": "1080p",  # das séries e dos animes
    "audio": "original",
    "ports": dict(DEFAULT_PORTS),
    "vpn": {
        "enabled": False,
        "mode": "file",  # file: .conf do WireGuard; provider: provedor do gluetun
        "provider": "",
        "type": "wireguard",
        "countries": "",
        "forwarded_port": None,
    },
    "gpu": "none",
    "username": "",
}

API_KEY_SERVICES = ["sonarr", "sonarr_anime", "radarr", "lidarr", "prowlarr"]


def write_private(path, text, mode=0o600):
    """Grava de forma atômica, já com a permissão final."""
    tmp = f"{path}.tmp-{os.getpid()}-{threading.get_ident()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def merge(base, extra):
    out = copy.deepcopy(base)
    for key, value in extra.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = merge(out[key], value)
        else:
            out[key] = value
    return out


def complete(config):
    """Uma configuração gravada por qualquer versão, com as opções que surgiram depois dela."""
    if "quality" in config:  # até a 0.5.0, uma qualidade só valia para tudo
        config = {"series_quality": config["quality"], **config}
    return merge(DEFAULT_CONFIG, config)


class Store:
    def __init__(self, directory):
        self.dir = os.path.abspath(directory)
        os.makedirs(self.dir, mode=0o700, exist_ok=True)
        self.lock = threading.RLock()
        self._state = self._read("state.json", {"phase": "setup", "config": {}, "applied": None})
        self._state["config"] = complete(self._state.get("config", {}))
        self._secrets = self._read("secrets.json", {})
        keys = self._secrets.setdefault("api_keys", {})
        missing = [name for name in API_KEY_SERVICES if name not in keys]
        if missing:  # gravar sem precisar impediria o painel de abrir com o disco cheio
            keys.update((name, secrets.token_hex(16)) for name in missing)
            self._write_secrets()

    def _path(self, name):
        return os.path.join(self.dir, name)

    def _read(self, name, default):
        try:
            with open(self._path(name)) as f:
                return json.load(f)
        except FileNotFoundError:
            return default

    def _write_state(self):
        write_private(self._path("state.json"), json.dumps(self._state, indent=2, ensure_ascii=False))

    def _write_secrets(self):
        write_private(self._path("secrets.json"), json.dumps(self._secrets, indent=2))

    @property
    def phase(self):
        return self._state["phase"]

    @property
    def config(self):
        with self.lock:
            return copy.deepcopy(self._state["config"])

    @property
    def applied(self):
        """Configuração da última instalação concluída, ou None."""
        with self.lock:
            return copy.deepcopy(self._state.get("applied"))

    def set_phase(self, phase, **extra):
        with self.lock:
            self._state["phase"] = phase
            self._state.update(extra)
            self._write_state()

    def get(self, key, default=None):
        with self.lock:
            return copy.deepcopy(self._state.get(key, default))

    def set(self, key, value):
        with self.lock:
            self._state[key] = copy.deepcopy(value)
            self._write_state()

    def set_config(self, config):
        with self.lock:
            self._state["config"] = copy.deepcopy(config)
            self._write_state()

    # O código fica em arquivo próprio e é lido a cada uso: `homelab-wizard code` grava
    # um novo enquanto o serviço está rodando.
    @property
    def setup_code(self):
        return self._read("setup-code.json", {}).get("hash")

    def set_setup_code(self, hashed):
        write_private(self._path("setup-code.json"), json.dumps({"hash": hashed}))

    def secret(self, key, default=None):
        with self.lock:
            return copy.deepcopy(self._secrets.get(key, default))

    def set_secret(self, key, value):
        self.set_secrets(**{key: value})

    def set_secrets(self, **values):
        """Grava todos de uma vez ou, se o disco falhar, nenhum. None apaga."""
        with self.lock:
            before = self._secrets
            self._secrets = {k: v for k, v in {**before, **values}.items() if v is not None}
            try:
                self._write_secrets()
            except BaseException:
                self._secrets = before
                raise
