#!/usr/bin/env python3
"""Confere, app por app, o que uma instalação de teste realmente deixou configurado. Uso: verify.py [projeto] [senha]"""
import json
import os
import subprocess
import sys
import time
import urllib.parse
import uuid

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
from homelab_wizard.apps.arr import LABEL, Arr  # noqa: E402
from homelab_wizard.apps.bazarr import read_key  # noqa: E402
from homelab_wizard.apps.deluge import Deluge  # noqa: E402
from homelab_wizard.apps.http import Client  # noqa: E402
from homelab_wizard.apps.jellyfin import CLIENT  # noqa: E402
from homelab_wizard.catalog import libraries, profile_name, quality_of  # noqa: E402
from homelab_wizard.errors import WizardError  # noqa: E402
from run import PASSWORD, USER  # noqa: E402

project = sys.argv[1] if len(sys.argv) > 1 else "hwtest"
PASSWORD = sys.argv[2] if len(sys.argv) > 2 else PASSWORD
work = os.path.expanduser(f"~/.cache/homelab-wizard-e2e/{project}")
state = json.load(open(f"{work}/state/state.json"))
stored = json.load(open(f"{work}/state/secrets.json"))
config, keys = state["applied"], stored["api_keys"]
ports, vpn = config["ports"], config["vpn"]["enabled"]
failures = 0


def check(name, ok, detail=""):
    global failures
    failures += not ok
    print(("ok     " if ok else "FALHOU ") + name, detail if not ok else "", flush=True)


def sh(service, *cmd, timeout=15):
    try:
        return subprocess.run(["docker", "compose", "-p", project, "exec", "-T", service, *cmd],
                              capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(cmd, 124, "", "timeout")


def rejects(call):
    try:
        call()
        return False
    except WizardError as e:
        return e.params.get("http") in ("401", "403")


check("fase concluída, senha em texto apagada", state["phase"] == "done" and stored.keys() <= {"api_keys", "password_hash", "vpn_env"})
check(".env e segredos só para o dono", all(os.stat(p).st_mode & 0o077 == 0 for p in (
    f"{work}/stack/.env", f"{work}/state/secrets.json", f"{work}/state/state.json")))

ids = subprocess.run(["docker", "ps", "-aq", "--filter", f"label=com.docker.compose.project={project}"],
                     capture_output=True, text=True).stdout.split()
loose = subprocess.run(["docker", "inspect", "--format", "{{range .Mounts}}{{if eq .Type \"volume\"}}{{$.Name}}:"
                        "{{.Destination}} {{end}}{{end}}", *ids], capture_output=True, text=True).stdout.split()
check("nenhum volume fora das pastas escolhidas", ids and not loose, loose)

d = Deluge(ports["deluge"])
check("Deluge: senha de fábrica recusada", d.rpc("auth.login", "deluge") is False)
check("Deluge: senha escolhida aceita", d.rpc("auth.login", PASSWORD) is True)
c = d.rpc("core.get_config")
check("Deluge: pastas e porta", c["move_completed_path"] == "/data/torrents/complete" and not c["random_port"]
      and c["listen_ports"][0] == ((vpn and config["vpn"]["forwarded_port"]) or ports["torrent"]), c["listen_ports"])

arrs = [n for n in ("sonarr", "sonarr_anime", "radarr", "lidarr") if n in ("sonarr", "radarr") or config["services"][n]]
wanted = {}  # {app: nome do perfil escolhido}
for name in arrs + ["prowlarr"]:
    app = Arr(name, ports[name], keys[name])
    check(f"{name}: exige login", rejects(lambda: Arr(name, ports[name], "x" * 32).get("/system/status")))
    page = Client(name, ports[name])
    page.post("/login", form={"username": USER, "password": PASSWORD, "rememberMe": "true"})
    check(f"{name}: login pela página", any("Auth" in k.name for h in page.opener.handlers
                                            if hasattr(h, "cookiejar") for k in h.cookiejar))
    if name != "prowlarr":
        client = app.get("/downloadclient")[0]
        app.post("/downloadclient/test", client | {"fields": [
            f | {"value": PASSWORD} if f["name"] == "password" else f for f in client["fields"]]})
        check(f"{name}: fala com o Deluge", True)
        if name != "lidarr":
            wanted[name] = profile_name(quality_of(config, name), config["audio"])
            found = {p["name"]: p for p in app.get("/qualityprofile")}
            check(f"{name}: perfil {wanted[name]}", wanted[name] in found and found[wanted[name]]["upgradeAllowed"], list(found))
        check(f"{name}: pasta raiz acessível", all(r["accessible"] for r in app.get("/rootfolder")))
labels = d.rpc("label.get_labels")
print("       labels no Deluge:", labels)

p = Arr("prowlarr", ports["prowlarr"], keys["prowlarr"])
apps = p.get("/applications")
check("Prowlarr: um aplicativo por *arr", len(apps) == len(arrs), [a["name"] for a in apps])
check("Prowlarr: FlareSolverr com tag", bool(p.get("/indexerProxy")[0]["tags"]))

j = Client("jellyfin", ports["jellyfin"], headers={"Authorization": CLIENT})
s = j.post("/Users/AuthenticateByName", {"Username": USER, "Pw": PASSWORD})
j.headers["Authorization"] = f'{CLIENT}, Token="{s["AccessToken"]}"'
libs = {l["Name"]: l["Locations"] for l in j.get("/Library/VirtualFolders")}
# Desligar um serviço não apaga a biblioteca dele: os arquivos continuam no disco.
check("Jellyfin: bibliotecas", set(libraries(config).values()) <= {p for l in libs.values() for p in l}, libs)
prefers = s["User"]["Configuration"]
check("Jellyfin: áudio e legenda", (prefers["AudioLanguagePreference"], prefers["SubtitleLanguagePreference"], prefers["SubtitleMode"])
      == ("por" if config["audio"] == "dubbed" else "OriginalLanguage", "por", "Smart"), prefers)
hw = j.get("/System/Configuration/encoding")["HardwareAccelerationType"]
check("Jellyfin: aceleração", hw == {"nvidia": "nvenc", "none": "none", "intel": "qsv", "amd": "vaapi"}[config["gpu"]], hw)
if config["gpu"] == "nvidia":
    r = sh("jellyfin", "/usr/lib/jellyfin-ffmpeg/ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
           "testsrc=duration=1:size=1280x720:rate=30", "-c:v", "h264_nvenc", "-f", "null", "-", timeout=40)
    check("Jellyfin: conversão real na placa NVIDIA", r.returncode == 0, r.stderr[-300:])

e = Client("seerr", ports["seerr"], "/api/v1")
e.post("/auth/jellyfin", {"username": USER, "password": PASSWORD})
check("Seerr: inicializado e em português", e.get("/settings/public")["initialized"]
      and e.get("/settings/main")["locale"] == "pt-BR")
check("Seerr: Radarr e Sonarr", len(e.get("/settings/radarr")) == 1
      and len(e.get("/settings/sonarr")) == 1 + ("sonarr_anime" in arrs))
used = {x["name"]: (x["activeProfileName"], x.get("activeAnimeProfileName", x["activeProfileName"]))
        for k in ("radarr", "sonarr") for x in e.get(f"/settings/{k}")}
check("Seerr: pede na qualidade e no áudio escolhidos", used == {LABEL[n]: (p, p) for n, p in wanted.items()}, used)
sonarr, radarr = (Arr(n, ports[n], keys[n]) for n in ("sonarr", "radarr"))
anime_folder = "/data/animes" if config["anime_folder"] else "/data/shows"
check("Sonarr: pastas raiz", {"/data/shows", anime_folder} <= {r["path"].rstrip("/") for r in sonarr.get("/rootfolder")})
# Pedidos de verdade, com os dados do TMDB; sem indexers, nada é baixado.
for title, app, id, tmdb, folder, kind in (("Frieren", sonarr, {"tvdbId": 424536}, 209867, anime_folder, "anime"),
                                           ("Breaking Bad", sonarr, {"tvdbId": 81189}, 1396, "/data/shows", "standard"),
                                           ("Oppenheimer", radarr, {"tmdbId": 872585}, 872585, "/data/movies", None)):
    added = lambda: next((x for x in app.get("/movie" if app is radarr else "/series") if id.items() <= x.items()), None)  # noqa: E731
    if not (item := added()):
        asked = next((r for r in e.get("/request?take=50")["results"] if r["media"]["tmdbId"] == tmdb), None)  # de uma conferência anterior
        asked = asked or e.post("/request", {"mediaType": "movie", "mediaId": tmdb} if app is radarr else
                                {"mediaType": "tv", "mediaId": tmdb, "seasons": [1]})
        for _ in range(30):
            if item := added():
                break
            if e.get(f"/request/{asked['id']}")["status"] == 4:  # o Seerr só espera 10 segundos pelo outro; em uma máquina emulada, é pouco
                e.post(f"/request/{asked['id']}/retry")
            time.sleep(1)
        profiles = {p["id"]: p["name"] for p in app.get("/qualityprofile")}
        check(f"pedido de {title} chega em {wanted[app.app]}", item and profiles[item["qualityProfileId"]] == wanted[app.app],
              item and profiles[item["qualityProfileId"]])
    item = item or {}
    check(f"pedido de {title} no Seerr vai para {folder}", item.get("path", "").startswith(folder + "/")
          and item.get("seriesType") == kind, (item.get("path"), item.get("seriesType")))
check("Seerr: bibliotecas ligadas", all(l["enabled"] for l in e.get("/settings/jellyfin/library")))

if config["services"]["bazarr"]:
    b = Client("bazarr", ports["bazarr"], "/api", {"X-API-KEY": read_key(config["paths"]["appdata"], 5)})
    status = b.get("/system/status")["data"]
    check("Bazarr: vê Sonarr e Radarr", bool(status["sonarr_version"]) and bool(status["radarr_version"]), status)
    check("Bazarr: perfil de idiomas", len(b.get("/system/languages/profiles")) == 1)
    page = Client("bazarr", ports["bazarr"], "/api")
    enter = lambda password: page.post("/system/account?action=login", form={"username": USER, "password": password})  # noqa: E731
    check("Bazarr: exige login", rejects(lambda: page.get("/system/status")))
    check("Bazarr: login pela página", not rejects(lambda: enter(PASSWORD)) and rejects(lambda: enter("errada")))

token = uuid.uuid4().hex
r = sh("radarr", "sh", "-c", f"echo x > /data/torrents/complete/{token} && ln /data/torrents/complete/{token} "
                             f"/data/movies/{token} && stat -c %h /data/movies/{token}; "
                             f"rm -f /data/movies/{token} /data/torrents/complete/{token}")
check("hardlink entre downloads e biblioteca", r.stdout.strip() == "2", r.stdout + r.stderr)

if vpn:
    print("       derrubando o túnel para testar o bloqueio…")
    url = "https://1.1.1.1/cdn-cgi/trace"
    before = sh("deluge", "curl", "-s", "-m", "6", url).returncode
    sh("gluetun", "ip", "link", "set", "tun0", "down")
    during = sh("deluge", "curl", "-s", "-m", "3", url).returncode
    outside = sh("sonarr", "curl", "-s", "-m", "6", url).returncode
    check("VPN ligada: Deluge navega", before == 0, before)
    check("VPN caída: Deluge sem internet", during != 0)
    check("VPN caída: Sonarr continua com internet", outside == 0, outside)
print("falhas:", failures)
sys.exit(bool(failures))
