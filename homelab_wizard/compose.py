"""Gera compose.yaml e .env a partir da configuração."""

import contextlib
import os
import re

import yaml

from .catalog import GLUETUN_IMAGE, SERVICES, behind_vpn, enabled_services
from .errors import WizardError
from .state import write_private

MARK = "# Gerado pelo homelab-wizard"
HEADER = MARK + """. Mude as opções pelo painel: edições manuais
# neste arquivo são substituídas na próxima vez que você aplicar uma mudança.
"""
WATCHTOWER_SCOPE = "homelab-wizard"


class _Dumper(yaml.SafeDumper):
    def ignore_aliases(self, data):
        return True

    def increase_indent(self, flow=False, indentless=False):
        return super().increase_indent(flow, False)


def _quoted(value):
    value = str(value)
    if "'" in value or "\n" in value or "\r" in value:
        raise WizardError("value_invalid")
    return f"'{value}'"


def torrent_port(config):
    return (config["vpn"]["enabled"] and config["vpn"].get("forwarded_port")) or config["ports"]["torrent"]


def _folder(source, target):
    """Sem isto, o Docker criaria a pasta que falta: com um disco fora do lugar, o serviço começaria do zero no do sistema."""
    return {"type": "bind", "source": source, "target": target, "bind": {"create_host_path": False}}


def _published(config, name):
    port = config["ports"].get(name)
    return [f"{port}:{SERVICES[name]['port']}"] if port else []


def build(config, project, vpn_env, api_keys):
    """Devolve (compose como dict, .env como dict)."""
    enabled = enabled_services(config)
    vpn_on = config["vpn"]["enabled"]
    watch = "watchtower" in enabled
    env = {"PUID": config["puid"], "PGID": config["pgid"], "TZ": config["timezone"],
           "DATA_DIR": config["paths"]["data"], "APPDATA_DIR": config["paths"]["appdata"]}
    services = {}

    def common(name):
        s = {"image": SERVICES[name]["image"], "restart": "unless-stopped"}
        if watch:
            s["labels"] = {"com.centurylinklabs.watchtower.scope": WATCHTOWER_SCOPE}
        return s

    def attach(service, name, extra_ports=()):
        """Rede do serviço: a do gluetun (com VPN) ou a rede normal da stack."""
        if behind_vpn(config, name):
            service["network_mode"] = "service:gluetun"
            # Sem VPN saudável o serviço não sobe; se o gluetun for recriado, ele reinicia junto.
            service["depends_on"] = {"gluetun": {"condition": "service_healthy", "restart": True}}
        else:
            ports = _published(config, name) + list(extra_ports)
            if ports:
                service["ports"] = ports

    if vpn_on:
        env.update(vpn_env)
        gluetun_env = [f"{k}=${{{k}}}" for k in vpn_env] + ["TZ=${TZ}"]
        if config["vpn"].get("forwarded_port"):
            gluetun_env.append(f"FIREWALL_VPN_INPUT_PORTS={config['vpn']['forwarded_port']}")
        services["gluetun"] = {
            "image": GLUETUN_IMAGE,
            "restart": "unless-stopped",
            "cap_add": ["NET_ADMIN"],
            "devices": ["/dev/net/tun:/dev/net/tun"],
            "environment": gluetun_env,
            "volumes": [_folder("${APPDATA_DIR}/gluetun", "/gluetun")],
            "ports": [p for n in enabled if behind_vpn(config, n) for p in _published(config, n)],
        }

    for name in enabled:
        spec = SERVICES[name]
        s = common(name)
        if spec["image"].startswith("lscr.io/"):
            s["environment"] = ["PUID=${PUID}", "PGID=${PGID}", "TZ=${TZ}", "UMASK=002"]
            s["volumes"] = [_folder(f"${{APPDATA_DIR}}/{name}", "/config")]
            if spec.get("data"):
                s["volumes"].append(_folder("${DATA_DIR}", "/data"))
        if name in api_keys:
            var = name.upper() + "_API_KEY"
            env[var] = api_keys[name]
            app = "SONARR" if name == "sonarr_anime" else name.upper()
            s["environment"].append(f"{app}__AUTH__APIKEY=${{{var}}}")
        if name in ("sonarr", "sonarr_anime", "radarr", "lidarr"):
            s["ulimits"] = {"nofile": {"soft": 65535, "hard": 65535}}

        if name == "deluge":
            port = torrent_port(config)
            attach(s, name, [f"{port}:{port}", f"{port}:{port}/udp"])
        else:
            attach(s, name)

        if name == "flaresolverr":
            # A imagem declara um /config que não usa. Sem isto, cada `down` deixaria um volume vazio para trás.
            s.update(environment=["LOG_LEVEL=info", "TZ=${TZ}"], volumes=[{"type": "tmpfs", "target": "/config"}])
        elif name == "seerr":
            s.update(init=True, user="${PUID}:${PGID}", environment=["TZ=${TZ}", "PORT=5055"],
                     volumes=[_folder("${APPDATA_DIR}/seerr", "/app/config")])
        elif name == "jellyfin":
            if config["gpu"] == "nvidia":
                s["runtime"] = "nvidia"
                s["environment"] += ["NVIDIA_VISIBLE_DEVICES=all", "NVIDIA_DRIVER_CAPABILITIES=all"]
            elif config["gpu"] in ("intel", "amd"):
                s["devices"] = ["/dev/dri:/dev/dri"]
        elif name == "watchtower":
            s.update(volumes=["/var/run/docker.sock:/var/run/docker.sock"],
                     environment=["TZ=${TZ}", "WATCHTOWER_CLEANUP=true",
                                  f"WATCHTOWER_SCOPE={WATCHTOWER_SCOPE}", "WATCHTOWER_POLL_INTERVAL=86400"])
        services[name] = s
    return {"name": project, "services": services}, env


def published_ports(compose):
    """{porta no servidor: serviço} de um compose gerado por build()."""
    return {int(p.split(":")[0]): name for name, s in compose["services"].items() for p in s.get("ports", [])}


def render(compose, env):
    text = HEADER + "\n" + yaml.dump(compose, Dumper=_Dumper, sort_keys=False, allow_unicode=True, width=120)
    dotenv = MARK + ". Contém segredos: não publique este arquivo.\n"
    dotenv += "".join(f"{k}={_quoted(v)}\n" for k, v in env.items())
    return text, dotenv


def is_ours(directory):
    """True se a pasta está livre ou se o compose nela foi criado por esta ferramenta."""
    names = ("compose.yaml", "compose.yml", "docker-compose.yml", "docker-compose.yaml")
    existing = [os.path.join(directory, n) for n in names if os.path.exists(os.path.join(directory, n))]
    if not existing:
        return not os.path.exists(os.path.join(directory, ".env"))
    if existing != [os.path.join(directory, "compose.yaml")]:
        return False
    with open(existing[0], errors="replace") as f:
        return f.readline().startswith(MARK)


def project_name(directory):
    """O nome da stack que está nesta pasta, ou None. É só por ele que o Compose sabe quais containers são dela."""
    with contextlib.suppress(OSError), open(os.path.join(directory, "compose.yaml"), errors="replace") as f:
        found = re.search(r"""^name: *['"]?([a-z0-9][a-z0-9_-]*)['"]?(?: .*)?$""", f.read(), re.M)
        return found and found[1]


def settings_folder(directory):
    """A pasta de configuração da stack que esta ferramenta pôs nesta pasta, ou None."""
    with contextlib.suppress(OSError), open(os.path.join(directory, ".env"), errors="replace") as f:
        found = re.search("^APPDATA_DIR='(.*)'$", f.read(), re.M)
        return found and found[1]


def write(directory, compose, env):
    if not is_ours(directory):
        raise WizardError("stack_foreign", path=directory)
    os.makedirs(directory, exist_ok=True)
    text, dotenv = render(compose, env)
    write_private(os.path.join(directory, ".env"), dotenv)
    write_private(os.path.join(directory, "compose.yaml"), text, 0o644)
