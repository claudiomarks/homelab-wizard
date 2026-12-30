import argparse
import contextlib
import os
import sys

from . import __version__, system
from .alerts import Watcher
from .auth import Auth, hash_secret, new_setup_code, normalize_code
from .errors import WizardError
from .installer import Installer
from .server import App, serve
from .state import Store


def main():
    p = argparse.ArgumentParser(prog="homelab-wizard", description="Assistente web para montar um media server.")
    p.add_argument("command", choices=["serve", "code", "version"], nargs="?", default="serve")
    p.add_argument("--host", default="0.0.0.0")
    p.add_argument("--port", type=int, default=7575)
    p.add_argument("--state-dir", default="/var/lib/homelab-wizard")
    p.add_argument("--stack-dir", default="/opt/stacks/media-server")
    p.add_argument("--project", default="homelab-wizard", help="nome da stack no Docker; uma já instalada mantém o dela")
    p.add_argument("--uid", type=int, help="usuário dono das mídias")
    p.add_argument("--gid", type=int)
    opt = p.parse_args()
    if opt.command == "version":
        return print(__version__)
    os.umask(0o022)
    store = Store(opt.state_dir)
    if opt.command == "code":
        # Também recupera o acesso ao painel de quem esqueceu a senha.
        code = new_setup_code()
        store.set_setup_code(hash_secret(normalize_code(code)))
        return print(code)
    if opt.uid is not None:
        config = store.config
        config["puid"], config["pgid"] = opt.uid, opt.gid if opt.gid is not None else opt.uid
        if config["timezone"] == "Etc/UTC":
            config["timezone"] = system.timezone()
        if config != store.config:
            store.set_config(config)
    if store.applied:
        with contextlib.suppress(OSError, WizardError):  # vale também para quem instalou antes da 0.8.1
            system.docker_waits_for(store.applied["paths"].values())
    inst = Installer(store, opt)
    server = serve(App(store, Auth(store), inst, opt), opt.host, opt.port)
    inst.guard.start()
    Watcher(store, inst).start()
    print(f"homelab-wizard {__version__}: http://{system.lan_address()}:{opt.port}", file=sys.stderr, flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
