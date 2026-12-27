"""Cliente HTTP mínimo para falar com os apps em 127.0.0.1."""

import gzip
import http.cookiejar
import json
import time
import urllib.error
import urllib.parse
import urllib.request

from ..errors import WizardError


class Client:
    def __init__(self, app, port, prefix="", headers=None):
        self.app = app
        self.base = f"http://127.0.0.1:{port}{prefix}"
        self.headers = headers or {}
        # ProxyHandler vazio: http_proxy no ambiente não pode desviar chamadas locais.
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))

    def request(self, method, path, body=None, form=None, timeout=60):
        headers = {"Accept": "application/json", **self.headers}
        data = None
        if form is not None:
            data = urllib.parse.urlencode(form).encode()
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        elif body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        elif method != "GET":
            data = b""
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with self.opener.open(req, timeout=timeout) as r:
                raw = r.read()
        except urllib.error.HTTPError as e:
            raise WizardError("app_rejected", 502, app=self.app, http=e.code, detail=_reason(e.read()))
        except OSError as e:
            raise WizardError("app_unreachable", 502, app=self.app, detail=e)
        if raw[:2] == b"\x1f\x8b":
            raw = gzip.decompress(raw)
        try:
            return json.loads(raw) if raw.strip() else None
        except ValueError:
            return raw.decode(errors="replace")

    def get(self, path, **kw):
        return self.request("GET", path, **kw)

    def post(self, path, body=None, **kw):
        return self.request("POST", path, body, **kw)

    def put(self, path, body=None, **kw):
        return self.request("PUT", path, body, **kw)

    def wait(self, path, timeout=150, ready=lambda answer: True):
        """Espera o app responder; a primeira partida pode criar banco de dados."""
        deadline = time.monotonic() + timeout
        while True:
            try:
                answer = self.get(path, timeout=5)
                if ready(answer):
                    return answer
            except WizardError:
                pass
            if time.monotonic() > deadline:
                raise WizardError("app_timeout", 502, app=self.app)
            time.sleep(1)


def retry(call, timeout=90):
    """Repete uma chamada que depende de outro app, porque ele pode ainda estar ligando."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            return call()
        except WizardError:
            if time.monotonic() > deadline:
                raise
            time.sleep(2)


def _reason(raw):
    """Extrai a mensagem útil das respostas de erro, que variam entre os apps."""
    text = raw.decode(errors="replace").strip()
    try:
        data = json.loads(text)
    except ValueError:
        return text[:300]
    items = data if isinstance(data, list) else [data]
    found = [str(i.get("errorMessage") or i.get("message") or i.get("error"))
             for i in items if isinstance(i, dict)
             and (i.get("errorMessage") or i.get("message") or i.get("error"))]
    return "; ".join(found)[:300] or text[:300]
