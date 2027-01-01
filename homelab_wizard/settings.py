"""Valida o que chega da página antes de virar configuração."""

import os
import re

from . import system, vpn
from .catalog import AUDIO, DEFAULT_PORTS, OPTIONAL, QUALITIES, enabled_services
from .errors import WizardError
from .state import merge

LANGUAGES = {"pt-BR", "en-US", "es-ES"}


def _port(value, code="port_invalid"):
    try:
        port = int(value)
    except (TypeError, ValueError):
        raise WizardError(code, port=value)
    if not 1024 <= port <= 65535:
        raise WizardError(code, port=value)
    return port


def check_ports(config, wizard_port, owned=(), torrent=True):
    """Portas repetidas ou ocupadas. `owned` são as que a nossa própria stack já usa."""
    seen, problems = {}, {}
    enabled = enabled_services(config)
    for name in DEFAULT_PORTS:
        if name not in enabled and not (name == "torrent" and torrent):
            continue
        port = config["ports"][name]
        if port == wizard_port or port in seen:
            problems[name] = "port_repeated"
        elif port not in owned and not system.port_free(port):
            problems[name] = "port_busy"
        seen[port] = name
    return problems


def suggest_ports(config, problems, wizard_port, owned=()):
    """Próxima porta livre para cada serviço em conflito."""
    taken = {p for n, p in config["ports"].items() if n not in problems} | {wizard_port}
    out = {}
    for name in problems:
        port = config["ports"][name]
        while port in taken or (port not in owned and not system.port_free(port)):
            port = port + 1 if port < 65535 else 1024
        taken.add(port)
        out[name] = port
    return out


def check_account(username, password):
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]{2,30}", username or ""):
        raise WizardError("username_invalid")
    if not 10 <= len(password or "") <= 128 or not password.isprintable() or password != password.strip():
        raise WizardError("password_invalid")


def earlier_accounts(store, username, password):
    """As contas que uma tentativa anterior já pode ter dado ao Deluge e ao Jellyfin: sem elas, eles não aceitam a nova."""
    if store.phase == "setup":  # nenhum serviço existe ainda
        return {}

    def others(key, last, now):
        return [x for x in [last, *(store.secret(key) or [])] if x and x != now] or None
    return {"old_passwords": others("old_passwords", store.secret("app_password"), password),
            "old_usernames": others("old_usernames", store.config["username"], username)}


def apply(store, body):
    """Recebe a configuração completa da página, valida e grava. Segredos vão à parte."""
    old = store.config
    new = merge(old, {k: v for k, v in body.items() if k in ("paths", "services", "ports", "vpn")})
    new["services"] = {n: bool(new["services"].get(n)) for n in OPTIONAL}
    new["anime_folder"] = bool(body.get("anime_folder", old["anime_folder"])) and not new["services"]["sonarr_anime"]
    new["ports"] = {n: _port(new["ports"].get(n)) for n in DEFAULT_PORTS}
    if body.get("language") in LANGUAGES:
        new["language"] = body["language"]
    zone = str(body.get("timezone") or new["timezone"])
    if not re.fullmatch(r"[A-Za-z0-9_+/-]+", zone) or not os.path.isfile("/usr/share/zoneinfo/" + zone):
        raise WizardError("timezone_invalid")
    new["timezone"] = zone
    if body.get("gpu") in ("none", "nvidia", "intel", "amd"):
        new["gpu"] = body["gpu"]
    for option, allowed in (("quality", QUALITIES), ("series_quality", QUALITIES), ("audio", AUDIO)):
        if body.get(option) in allowed:
            new[option] = body[option]
    new["paths"] = {k: system.clean_path(new["paths"].get(k)) for k in ("data", "appdata")}
    system.check_storage(**new["paths"])
    if store.applied and new["paths"]["appdata"] != store.applied["paths"]["appdata"]:
        # Mudar a pasta de configuração faria todos os apps nascerem do zero.
        raise WizardError("appdata_locked")

    v = new["vpn"]
    new["vpn"] = {"enabled": bool(v["enabled"]), "mode": "provider" if v["mode"] == "provider" else "file",
                  "provider": str(v["provider"]), "type": str(v["type"]), "countries": str(v["countries"]),
                  "forwarded_port": _port(v["forwarded_port"]) if v.get("forwarded_port") else None}
    env = read_vpn(body, new["vpn"])
    if new["vpn"]["enabled"] and not env and not store.secret("vpn_env"):
        raise WizardError("vpn_missing")

    username, password = body.get("username") or old["username"], body.get("password")
    if password or username != old["username"] or not (password or store.secret("app_password")):
        check_account(username, password)
    new["username"] = username

    if env:
        store.set_secret("vpn_env", env)
    if password:  # mudar o usuário também exige a senha
        store.set_secrets(app_password=password, **earlier_accounts(store, username, password))
    store.set_config(new)
    return new


def read_vpn(body, v):
    """Variáveis do gluetun com as credenciais enviadas agora, ou None se nada foi enviado."""
    given = body.get("vpn_credentials") or {}
    if not v["enabled"] or not any(given.values()):
        return None
    if v["mode"] == "file":
        return vpn.parse_conf(str(given.get("conf", "")))
    return vpn.provider_env(v, {k: str(x) for k, x in given.items()})
