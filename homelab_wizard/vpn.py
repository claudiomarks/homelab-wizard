"""Leitura e validação da configuração de VPN."""

import base64
import ipaddress
import re
import socket

from .catalog import VPN_PROVIDERS
from .errors import WizardError


def _is_key(value):
    try:
        return len(base64.b64decode(value, validate=True)) == 32
    except ValueError:
        return False


def _ipv4_only(value):
    """O gluetun recusa endereços IPv6 quando o host não tem IPv6; ficamos com IPv4."""
    out = []
    for item in value.split(","):
        try:
            net = ipaddress.ip_interface(item.strip())
        except ValueError:
            raise WizardError("vpn_address_invalid")
        if net.version == 4:
            out.append(str(net))
    if not out:
        raise WizardError("vpn_address_invalid")
    return ",".join(out)


def resolve(host):
    try:
        return socket.getaddrinfo(host, None, socket.AF_INET, socket.SOCK_DGRAM)[0][4][0]
    except OSError:
        raise WizardError("vpn_endpoint_unresolved", host=host)


def parse_conf(text, resolver=resolve):
    """Converte um .conf do WireGuard nas variáveis que o gluetun usa."""
    if len(text) > 20000:
        raise WizardError("vpn_conf_invalid")
    sections, current = [], None
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        head = re.fullmatch(r"\[(\w+)\]", line)
        if head:
            current = (head[1].lower(), {})
            sections.append(current)
        elif "=" in line and current:
            key, value = line.split("=", 1)
            key = key.strip().lower()
            old = current[1].get(key)
            current[1][key] = f"{old},{value.strip()}" if old else value.strip()
    interface = next((v for k, v in sections if k == "interface"), None)
    peers = [v for k, v in sections if k == "peer"]
    if not interface or not peers:
        raise WizardError("vpn_conf_invalid")
    peer = peers[0]
    private, public = interface.get("privatekey", ""), peer.get("publickey", "")
    preshared = peer.get("presharedkey", "")
    if not _is_key(private) or not _is_key(public) or (preshared and not _is_key(preshared)):
        raise WizardError("vpn_key_invalid")
    endpoint = re.fullmatch(r"([A-Za-z0-9.-]+):(\d{1,5})", peer.get("endpoint", ""))
    if not endpoint or not 0 < int(endpoint[2]) < 65536:
        raise WizardError("vpn_endpoint_invalid")
    try:
        ip = str(ipaddress.IPv4Address(endpoint[1]))
    except ValueError:
        ip = resolver(endpoint[1])
    env = {
        "VPN_SERVICE_PROVIDER": "custom",
        "VPN_TYPE": "wireguard",
        "WIREGUARD_PRIVATE_KEY": private,
        "WIREGUARD_ADDRESSES": _ipv4_only(interface.get("address", "")),
        "WIREGUARD_PUBLIC_KEY": public,
        "WIREGUARD_ENDPOINT_IP": ip,
        "WIREGUARD_ENDPOINT_PORT": endpoint[2],
    }
    if preshared:
        env["WIREGUARD_PRESHARED_KEY"] = preshared
    return env


def provider_env(vpn, credentials):
    """Variáveis para um provedor que o gluetun já conhece."""
    provider, kind = vpn["provider"], vpn["type"]
    if kind not in VPN_PROVIDERS.get(provider, []):
        raise WizardError("vpn_provider_invalid")
    env = {"VPN_SERVICE_PROVIDER": provider, "VPN_TYPE": kind}
    if kind == "wireguard":
        if not _is_key(credentials.get("private_key", "")):
            raise WizardError("vpn_key_invalid")
        env["WIREGUARD_PRIVATE_KEY"] = credentials["private_key"]
        if credentials.get("addresses"):
            env["WIREGUARD_ADDRESSES"] = _ipv4_only(credentials["addresses"])
        if credentials.get("preshared_key"):
            if not _is_key(credentials["preshared_key"]):
                raise WizardError("vpn_key_invalid")
            env["WIREGUARD_PRESHARED_KEY"] = credentials["preshared_key"]
    else:
        user, password = credentials.get("user", ""), credentials.get("password", "")
        if not user or not password or re.search(r"['\r\n\\]", user + password):
            raise WizardError("vpn_credentials_invalid")
        env.update(OPENVPN_USER=user, OPENVPN_PASSWORD=password)
    countries = vpn.get("countries", "").strip()
    if countries:
        if not re.fullmatch(r"[A-Za-z ,()-]{2,200}", countries):
            raise WizardError("vpn_countries_invalid")
        key = "SERVER_REGIONS" if provider in ("private internet access", "windscribe") else "SERVER_COUNTRIES"
        env[key] = ",".join(c.strip() for c in countries.split(",") if c.strip())
    return env
