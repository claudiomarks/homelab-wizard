"""Servidor HTTP: página, API e painel. Só a biblioteca padrão do Python."""

import http.cookies
import ipaddress
import json
import mimetypes
import os
import re
import sys
import traceback
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import __version__, alerts, backup, compose, installer, settings, system
from .apps import arr
from .catalog import AUDIO, DEFAULT_PORTS, QUALITIES, SERVICES, VPN_PROVIDERS, WIREGUARD_NEEDS, enabled_services
from .errors import WizardError
from .state import merge

WEB = os.path.join(os.path.dirname(__file__), "web")
COOKIE = "homelab_wizard"
MAX_BODY = 256 * 1024
CSP = ("default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
       "frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
# 100.64/10 cobre quem acessa pelo Tailscale.
TAILNET = ipaddress.ip_network("100.64.0.0/10")


def local_client(address):
    ip = ipaddress.ip_address(address.split("%")[0])
    ip = getattr(ip, "ipv4_mapped", None) or ip
    return ip.is_private or ip.is_loopback or (ip.version == 4 and ip in TAILNET)


class App:
    def __init__(self, store, auth, inst, options):
        self.store, self.auth, self.inst, self.opt = store, auth, inst, options

    # ------------------------------------------------------------ rotas

    def session(self, req):
        ok = self.auth.valid(req.token)
        done = self.store.applied is not None
        out = {"authenticated": ok, "installed": done, "version": __version__,
               "method": "password" if self.store.secret("password_hash") and not self.auth.code_active() else "code"}
        if ok:
            out.update(phase=self.store.phase, running=self.inst.running)
        return out

    def login(self, req):
        if "code" in req.body:
            token = self.auth.login_code(str(req.body["code"]))
        else:
            token = self.auth.login_password(str(req.body.get("username", "")), str(req.body.get("password", "")))
        req.set_cookie = token
        return {"ok": True}

    def logout(self, req):
        self.auth.logout(req.token)
        req.set_cookie = ""
        return {"ok": True}

    def system(self, req):
        config = self.store.config
        return {"os": system.os_info(), "disks": system.disks(), "gpus": system.gpus(),
                "timezone": system.timezone(), "root": os.geteuid() == 0, "address": system.lan_address(),
                "stack_dir": self.opt.stack_dir, "foreign": not compose.is_ours(self.opt.stack_dir),
                "config": config, "has_vpn": bool(self.store.secret("vpn_env")),
                "has_password": bool(self.store.secret("app_password")),
                "applied": self.store.applied is not None, "providers": VPN_PROVIDERS,
                "wireguard_needs": WIREGUARD_NEEDS, "qualities": list(QUALITIES), "audio": AUDIO,
                "services": {n: {"optional": bool(s.get("optional")), "port": s["host_port"],
                                 "vpn": bool(s.get("vpn"))} for n, s in SERVICES.items()}}

    def disks(self, req):
        return system.disks()

    def mount(self, req):
        c = self.store.config
        return {"path": system.mount_disk(req.body.get("uuid"), req.body.get("name"), c["puid"], c["pgid"])}

    def browse(self, req):
        return system.browse(req.query.get("path", "/"))

    def storage(self, req):
        found = system.check_storage(req.body.get("data"), req.body.get("appdata"))
        self.inst.refuse_if_settings_taken(found["appdata"]["path"])
        found["appdata"]["services"] = self.inst.settings_found(found["appdata"]["path"])
        return found

    def ports(self, req):
        draft = merge(self.store.config, {k: v for k, v in req.body.items() if k in ("ports", "services")})
        draft["ports"] = {n: settings._port(draft["ports"].get(n)) for n in DEFAULT_PORTS}
        owned = self.inst.held_ports()
        problems = settings.check_ports(draft, self.opt.port, owned)
        return {"problems": problems,
                "suggestions": settings.suggest_ports(draft, problems, self.opt.port, owned)}

    def vpn_test(self, req):
        draft = merge(self.store.config["vpn"], {**(req.body.get("vpn") or {}), "enabled": True})
        env = settings.read_vpn(req.body, draft) or self.store.secret("vpn_env")
        if not env:
            raise WizardError("vpn_missing")
        return installer.test_vpn(env, self.inst.project)

    def save(self, req):
        self.inst.refuse_if_busy()
        if self.store.applied:
            # Os apps já têm uma senha: só quem a conhece reaplica a configuração.
            current = self._current_password(req)
            if req.body.get("username") not in (None, "", self.store.config["username"]):
                raise WizardError("username_locked")
            req.body["password"] = current
        config = settings.apply(self.store, req.body)
        return {"compose": compose.render(*self.inst.build(config))[0]}

    def _current_password(self, req):
        current = str(req.body.get("current_password") or "")
        self.auth.logout(self.auth.login_password(self.store.config["username"], current))
        return current

    def install(self, req):
        self.inst.start()
        return {"ok": True}

    def progress(self, req):
        since = req.query.get("since", "0")
        return self.inst.snapshot(int(since) if since.isdigit() else 0)

    def reboot(self, req):
        self.inst.refuse_if_busy()
        config = self.store.applied
        if self.store.phase != "reboot" and not (config and self.inst.guard.card(config, off=False) == "reboot"):
            raise WizardError("reboot_not_needed", 409)
        system.run(["systemctl", "reboot"])
        return {"ok": True}

    def _applied(self):
        config = self.store.applied
        if not config:
            raise WizardError("not_installed", 409)
        return config

    def indexers(self, req):
        c = self._applied()
        return {"indexers": arr.public_indexers(c["ports"]["prowlarr"], self.store.secret("api_keys")["prowlarr"])}

    def add_indexers(self, req):
        c = self._applied()
        ids = [str(i) for i in req.body.get("ids", [])][:10]
        return {"results": arr.add_indexers(c["ports"]["prowlarr"], self.store.secret("api_keys")["prowlarr"], ids)}

    def panel(self, req):
        c = self._applied()
        password = self.store.secret("password_hash")
        missing = self.inst.guard.missing(c)
        waiting, held = self.inst.guard.waiting(c, missing), self.store.get("held") or []
        by_name = {x["Service"]: x for x in self.inst.containers()}
        card = self.inst.guard.card(c, off=by_name.get("jellyfin", {}).get("State") != "running")
        names = (["gluetun"] if c["vpn"]["enabled"] else []) + enabled_services(c)
        services = []
        for n in names:
            x = by_name.get(n, {})
            state = x.get("State", "missing")
            if n in waiting:
                state = "waiting"
            elif n == "jellyfin" and card and state != "running":
                state = "no_card"
            elif n in held and state != "running" and not self.inst.guard.trouble:
                state = "returning"  # o disco voltou, e ele já vai ligar
            services.append({"name": n, "state": state, "health": x.get("Health", ""),
                             "status": x.get("Status", ""), "port": c["ports"].get(n)})
        return {"services": services, "vpn": {"enabled": c["vpn"]["enabled"],
                                              "ip": self.inst.vpn_ip() if c["vpn"]["enabled"] else None},
                "missing": self.inst.guard.describe(missing), "card": card,
                "storage": None if "data" in missing else system.location(c["paths"]["data"]), "stack_dir": self.opt.stack_dir,
                "low_disks": alerts.low_disks(c, missing), "alerts": (self.store.get("alerts") or {}).get("topic"),
                "username": c["username"], "running": self.inst.running, "password_pending": bool(self.inst.old_passwords),
                "backups": [{**{k: b[k] for k in ("id", "created", "size", "changed")},
                             "other_password": b.get("password_hash", password) != password}
                            for b in backup.listing(self.inst.backups)]}

    def _service(self, req):
        name = req.body.get("service") or req.query.get("service")
        c = self._applied()
        if name not in enabled_services(c) + (["gluetun"] if c["vpn"]["enabled"] else []):
            raise WizardError("service_unknown", 404)
        return name

    def restart(self, req):
        self.inst.refuse_if_busy()
        name, config, guard = self._service(req), self._applied(), self.inst.guard
        if name in guard.waiting(config, guard.missing(config)):
            guard.require(config)
        if name == "jellyfin":
            guard.require_card(config)
        self.inst.compose("restart", name, timeout=120)
        return {"ok": True}

    def retry_disk(self, req):
        self.inst.guard.retry(self._applied())
        return {"ok": True}

    def logs(self, req):
        out = self.inst.compose("logs", "--no-color", "--no-log-prefix", "--tail", "200", self._service(req)).stdout
        for secret in self.inst._sensitive():
            out = out.replace(secret, "********")
        return {"log": out}

    def update(self, req):
        self.inst.start_update(self._applied())
        return {"ok": True}

    def restore(self, req):
        self._applied()
        self.inst.start_restore(req.body.get("id"))
        return {"ok": True}

    def password(self, req):
        c = self._applied()
        current, new = self._current_password(req), str(req.body.get("new_password") or "")
        settings.check_account(c["username"], new)
        if new == current:
            raise WizardError("password_same")
        self.inst.start_password(c, current, new)
        self.auth.logout_others(req.token)
        return {"ok": True}

    def finish_password(self, req):
        self._applied()
        self.inst.finish_password()
        return {"ok": True}

    def set_alerts(self, req):
        self._applied()
        if req.body.get("on"):
            alerts.turn_on(self.store)
        else:
            self.store.set("alerts", None)
        return {"ok": True}

    def test_alert(self, req):
        alerts.send_test(self.store)
        return {"ok": True}

    ROUTES = {
        ("GET", "/api/session"): (session, False), ("POST", "/api/login"): (login, False),
        ("POST", "/api/logout"): (logout, True), ("GET", "/api/system"): (system, True),
        ("GET", "/api/disks"): (disks, True), ("POST", "/api/disks/mount"): (mount, True),
        ("GET", "/api/browse"): (browse, True), ("POST", "/api/storage"): (storage, True),
        ("POST", "/api/ports"): (ports, True), ("POST", "/api/vpn/test"): (vpn_test, True),
        ("PUT", "/api/config"): (save, True), ("POST", "/api/install"): (install, True),
        ("GET", "/api/install"): (progress, True), ("POST", "/api/reboot"): (reboot, True),
        ("GET", "/api/indexers"): (indexers, True), ("POST", "/api/indexers"): (add_indexers, True),
        ("GET", "/api/panel"): (panel, True), ("POST", "/api/panel/restart"): (restart, True),
        ("POST", "/api/panel/disk"): (retry_disk, True),
        ("GET", "/api/panel/logs"): (logs, True), ("POST", "/api/panel/update"): (update, True),
        ("POST", "/api/panel/restore"): (restore, True), ("POST", "/api/panel/alerts"): (set_alerts, True),
        ("POST", "/api/panel/alerts/test"): (test_alert, True), ("POST", "/api/panel/password"): (password, True),
        ("POST", "/api/panel/password/finish"): (finish_password, True),
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "homelab-wizard"
    sys_version = ""
    protocol_version = "HTTP/1.1"
    timeout = 60
    app = None  # definido em serve()

    def log_message(self, fmt, *args):
        pass

    def _send(self, status, body, ctype, extra=()):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store" if ctype.startswith("application/json") else "no-cache")
        for k, v in extra:
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status, data, extra=()):
        self._send(status, json.dumps(data, ensure_ascii=False).encode(), "application/json; charset=utf-8", extra)

    def _handle(self):
        try:
            self._route()
        except (ConnectionError, TimeoutError):
            self.close_connection = True  # o navegador desistiu antes da resposta

    def _route(self):
        if not local_client(self.client_address[0]):
            self.close_connection = True
            return self._json(403, {"error": "not_local", "params": {}})
        url = urllib.parse.urlsplit(self.path)
        if url.path.startswith("/api/"):
            return self._api(url)
        if self.command not in ("GET", "HEAD"):
            self.close_connection = True
            return self._json(405, {"error": "not_found", "params": {}})
        return self._static(url.path)

    def _api(self, url):
        self.set_cookie = None
        self.query = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
        try:
            self.body = self._read_body()
            jar = http.cookies.SimpleCookie(self.headers.get("Cookie", ""))
            self.token = jar[COOKIE].value if COOKIE in jar else None
            route = App.ROUTES.get((self.command, url.path))
            if not route:
                raise WizardError("not_found", 404)
            handler, private = route
            if private and not self.app.auth.valid(self.token):
                raise WizardError("login_required", 401)
            result = handler(self.app, self)
        except WizardError as e:
            return self._json(e.status, e.as_dict())
        except Exception as e:
            traceback.print_exc(file=sys.stderr)
            return self._json(500, {"error": "unexpected", "params": {"detail": type(e).__name__}})
        extra = []
        if self.set_cookie is not None:
            age = "" if self.set_cookie else "; Max-Age=0"
            extra.append(("Set-Cookie", f"{COOKIE}={self.set_cookie}; Path=/; HttpOnly; SameSite=Strict{age}"))
        self._json(200, result, extra)

    def _read_body(self):
        if self.command == "GET":
            return {}
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if not 0 <= length <= MAX_BODY:
            self.close_connection = True
            raise WizardError("body_invalid", 413)
        raw = self.rfile.read(length)
        # Exigir JSON força o preflight do navegador, que outra origem não passa (CSRF).
        if not (self.headers.get("Content-Type") or "").startswith("application/json"):
            raise WizardError("body_invalid", 415)
        origin = self.headers.get("Origin")
        if origin and urllib.parse.urlsplit(origin).netloc != self.headers.get("Host"):
            raise WizardError("body_invalid", 403)
        try:
            body = json.loads(raw or b"{}")
        except ValueError:
            raise WizardError("body_invalid")
        if not isinstance(body, dict):
            raise WizardError("body_invalid")
        return body

    def _static(self, path):
        path = "/index.html" if path == "/" else path
        if not re.fullmatch(r"/(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_-]+\.[a-z0-9]+", path):
            return self._json(404, {"error": "not_found", "params": {}})
        try:
            with open(WEB + path, "rb") as f:
                body = f.read()
        except OSError:
            return self._json(404, {"error": "not_found", "params": {}})
        ctype = mimetypes.guess_type(path)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype.endswith("javascript"):
            ctype += "; charset=utf-8"
        self._send(200, body, ctype)

    do_GET = do_HEAD = do_POST = do_PUT = _handle


def serve(app, host, port):
    Handler.app = app
    server = ThreadingHTTPServer((host, port), Handler)
    server.daemon_threads = True
    return server
