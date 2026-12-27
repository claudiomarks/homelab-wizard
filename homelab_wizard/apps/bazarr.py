import json
import os
import time

import yaml

from ..errors import WizardError
from .http import Client

LANGUAGES = {"pt-BR": ["pb", "en"], "en-US": ["en"], "es-ES": ["es", "en"]}


def read_key(appdata, timeout=120):
    """O Bazarr gera a própria chave na primeira partida."""
    path = os.path.join(appdata, "bazarr/config/config.yaml")
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with open(path) as f:
                key = (yaml.safe_load(f) or {}).get("auth", {}).get("apikey")
            if key:
                return key
        except (FileNotFoundError, yaml.YAMLError):
            pass
        time.sleep(1)
    raise WizardError("app_timeout", 502, app="bazarr")


def _connect(port, appdata):
    api = Client("bazarr", port, "/api", {"X-API-KEY": read_key(appdata)})
    api.wait("/system/status")
    return api


def password_change(port, appdata, username, new):
    """Confere que o Bazarr responde e devolve a função que troca a senha dele."""
    api = _connect(port, appdata)
    return lambda: api.post("/system/settings", form=[("settings-auth-username", username), ("settings-auth-password", new)])


def configure(port, appdata, username, password, language, sonarr_key, radarr_key):
    api = _connect(port, appdata)
    form = [("settings-general-use_sonarr", "true"), ("settings-sonarr-ip", "sonarr"),
            ("settings-sonarr-port", "8989"), ("settings-sonarr-apikey", sonarr_key),
            ("settings-general-use_radarr", "true"), ("settings-radarr-ip", "radarr"),
            ("settings-radarr-port", "7878"), ("settings-radarr-apikey", radarr_key),
            ("settings-auth-type", "form"), ("settings-auth-username", username),
            ("settings-auth-password", password)]
    if not api.get("/system/languages/profiles"):
        codes = LANGUAGES[language]
        items = [{"id": i, "language": c, "audio_exclude": "False", "audio_only_include": "False",
                  "hi": "False", "forced": "False"} for i, c in enumerate(codes, 1)]
        profile = {"profileId": 1, "name": "Padrão", "cutoff": None, "items": items, "mustContain": [],
                   "mustNotContain": [], "originalFormat": None, "tag": None}
        form += [("languages-enabled", c) for c in codes]
        form += [("languages-profiles", json.dumps([profile])),
                 ("settings-general-serie_default_enabled", "true"),
                 ("settings-general-serie_default_profile", "1"),
                 ("settings-general-movie_default_enabled", "true"),
                 ("settings-general-movie_default_profile", "1")]
    api.post("/system/settings", form=form)
