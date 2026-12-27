import time

from ..errors import WizardError
from .http import Client

DEFAULT_PASSWORD = "deluge"
# A senha nova só vai para o disco 5 segundos depois da troca.
SAVE_SECONDS = 6


class Deluge:
    def __init__(self, port):
        self.http = Client("deluge", port)

    def rpc(self, method, *params):
        r = self.http.post("/json", {"id": 1, "method": method, "params": list(params)})
        if not isinstance(r, dict) or r.get("error"):
            error = r.get("error") if isinstance(r, dict) else r
            detail = error.get("message") if isinstance(error, dict) else error
            raise WizardError("app_rejected", 502, app="deluge", http=200, detail=detail)
        return r["result"]


def _sign_in(port, passwords):
    """Entra com a primeira senha que o Deluge aceitar e a devolve também."""
    d = Deluge(port)
    d.http.wait("/")
    for password in passwords:
        if d.rpc("auth.login", password):
            return d, password
    raise WizardError("app_password", 502, app="deluge")


def _replace(d, current, new):
    if current != new and not d.rpc("auth.change_password", current, new):
        raise WizardError("app_password", 502, app="deluge")


def password_change(port, known, new):
    """Confere que uma das senhas abre o Deluge e devolve a função que a troca."""
    d, current = _sign_in(port, known)

    def change():
        _replace(d, current, new)
        time.sleep(SAVE_SECONDS)
    return change


def configure(port, password, torrent_port, old=()):
    d, current = _sign_in(port, [password, *old, DEFAULT_PASSWORD])
    _replace(d, current, password)
    hosts = d.rpc("web.get_hosts")
    if not hosts:
        raise WizardError("app_rejected", 502, app="deluge", http=200, detail="no daemon")
    if not d.rpc("web.connected"):
        d.rpc("web.connect", hosts[0][0])
    # Sem isto, a página do Deluge volta desconectada do daemon a cada reinício.
    d.rpc("web.set_config", {"default_daemon": hosts[0][0], "first_login": False})
    d.rpc("core.set_config", {
        "download_location": "/data/torrents/incomplete",
        "move_completed": True,
        "move_completed_path": "/data/torrents/complete",
        "random_port": False,
        "listen_ports": [torrent_port, torrent_port],
        # Abrir portas no roteador sozinho não faz sentido dentro do Docker nem da VPN.
        "upnp": False,
        "natpmp": False,
    })
    if "Label" not in d.rpc("core.get_enabled_plugins"):
        d.rpc("core.enable_plugin", "Label")  # os *arr separam os downloads por label
