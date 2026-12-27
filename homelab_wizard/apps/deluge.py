from ..errors import WizardError
from .http import Client

DEFAULT_PASSWORD = "deluge"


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


def configure(port, password, torrent_port):
    d = Deluge(port)
    d.http.wait("/")
    if not d.rpc("auth.login", password):
        if not d.rpc("auth.login", DEFAULT_PASSWORD):
            raise WizardError("app_password", 502, app="deluge")
        d.rpc("auth.change_password", DEFAULT_PASSWORD, password)
        if not d.rpc("auth.login", password):
            raise WizardError("app_password", 502, app="deluge")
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
