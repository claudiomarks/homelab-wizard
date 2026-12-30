"""Serviços que a ferramenta sabe instalar.

`vpn`: sai pela VPN quando ela está ligada (compartilha a rede do gluetun).
`port`: porta dentro do container. `host_port`: porta padrão no servidor;
None significa que o serviço só é usado pelos outros containers.
"""

LSIO = "lscr.io/linuxserver/"

SERVICES = {
    "deluge": dict(image=LSIO + "deluge:latest", port=8112, host_port=8112, vpn=True, data=True),
    "prowlarr": dict(image=LSIO + "prowlarr:latest", port=9696, host_port=9696, vpn=True),
    "flaresolverr": dict(image="ghcr.io/flaresolverr/flaresolverr:latest", port=8191, host_port=None, vpn=True),
    "sonarr": dict(image=LSIO + "sonarr:latest", port=8989, host_port=8989, data=True),
    "radarr": dict(image=LSIO + "radarr:latest", port=7878, host_port=7878, data=True),
    "jellyfin": dict(image=LSIO + "jellyfin:latest", port=8096, host_port=8096, data=True),
    "seerr": dict(image="ghcr.io/seerr-team/seerr:latest", port=5055, host_port=5055),
    "sonarr_anime": dict(image=LSIO + "sonarr:latest", port=8989, host_port=8988, data=True, optional=True),
    "lidarr": dict(image=LSIO + "lidarr:latest", port=8686, host_port=8686, data=True, optional=True),
    "bazarr": dict(image=LSIO + "bazarr:latest", port=6767, host_port=6767, data=True, optional=True),
    # O projeto original (containrrr/watchtower) foi arquivado em dezembro de 2025.
    "watchtower": dict(image="ghcr.io/nicholas-fedor/watchtower:latest", port=None, host_port=None, optional=True),
}

GLUETUN_IMAGE = "qmcgaw/gluetun:latest"
OPTIONAL = [name for name, s in SERVICES.items() if s.get("optional")]
# Os que guardam ajustes, cada um em uma pasta com o nome dele dentro da pasta de configuração.
WITH_SETTINGS = [name for name in SERVICES if name not in ("flaresolverr", "watchtower")]
# "torrent" é a porta por onde os outros participantes chegam ao Deluge quando não há VPN.
DEFAULT_PORTS = {**{name: s["host_port"] for name, s in SERVICES.items() if s["host_port"]}, "torrent": 6881}

# Pasta de mídia de cada serviço, relativa à pasta de dados. Downloads e biblioteca
# ficam sob a mesma raiz para que os apps usem hardlink em vez de copiar o arquivo.
LIBRARY = {"radarr": "movies", "sonarr": "shows", "sonarr_anime": "animes", "lidarr": "music"}
TORRENT_DIRS = ["torrents", "torrents/incomplete", "torrents/complete"]

# Qualidade do vídeo. `accept`: resoluções aceitas, da desejada para as alternativas;
# uma alternativa só é baixada se a desejada não existir, e é trocada quando ela aparecer.
QUALITIES = {
    "720p": dict(profile="HD (720p)", accept=[720, 576, 480]),
    "1080p": dict(profile="Full HD (1080p)", accept=[1080, 720]),
    "2160p": dict(profile="4K (2160p)", accept=[2160, 1080]),
}

# original: áudio original com legendas; dubbed: áudio no idioma da pessoa, quando existir.
AUDIO = ["original", "dubbed"]

# Provedores que o gluetun configura sozinho, e os protocolos que cada um aceita nele.
# O CyberGhost fica de fora: exige um certificado por conta, além de usuário e senha.
VPN_PROVIDERS = {
    "airvpn": ["wireguard"],
    "expressvpn": ["openvpn"],
    "ivpn": ["openvpn", "wireguard"],
    "mullvad": ["wireguard"],
    "nordvpn": ["openvpn", "wireguard"],
    "private internet access": ["openvpn"],
    "privatevpn": ["openvpn"],
    "protonvpn": ["openvpn", "wireguard"],
    "purevpn": ["openvpn"],
    "surfshark": ["openvpn", "wireguard"],
    "windscribe": ["openvpn", "wireguard"],
}
# O que o gluetun exige no WireGuard além da chave privada (conferido por tests/e2e/providers.py).
WIREGUARD_NEEDS = {
    "airvpn": ["addresses", "preshared_key"],
    "ivpn": ["addresses"],
    "mullvad": ["addresses"],
    "surfshark": ["addresses"],
    "windscribe": ["addresses", "preshared_key"],
}


def enabled_services(config):
    return [n for n, s in SERVICES.items() if not s.get("optional") or config["services"].get(n)]


def profile_name(quality, audio):
    """Cada combinação tem um perfil próprio: mudar a escolha não mexe no que já está na biblioteca."""
    return QUALITIES[quality]["profile"] + (", dublado" if audio == "dubbed" else "")


def quality_of(config, service):
    """Os filmes têm uma qualidade; as séries e os animes, outra."""
    return config["quality" if service == "radarr" else "series_quality"]


def libraries(config):
    """{chave: pasta dentro dos containers} das bibliotecas em uso.

    `sonarr_anime` é a dos animes, seja de um segundo Sonarr ou do comum com duas pastas.
    """
    used = enabled_services(config) + (["sonarr_anime"] if config["anime_folder"] else [])
    return {n: "/data/" + folder for n, folder in LIBRARY.items() if n in used}


def behind_vpn(config, name):
    return bool(config["vpn"]["enabled"] and SERVICES[name].get("vpn"))


def internal_host(config, name):
    """Nome pelo qual os outros containers acham o serviço."""
    return "gluetun" if behind_vpn(config, name) else name
