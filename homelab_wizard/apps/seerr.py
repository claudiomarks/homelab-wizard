from ..catalog import QUALITIES
from ..errors import WizardError
from .arr import Arr
from .http import Client

JELLYFIN = 2  # MediaServerType.JELLYFIN


def _target(name, quality, key, folder, port, external):
    profiles = Arr(name, external, key).get("/qualityprofile")
    profile = next((p for p in profiles if p["name"] == QUALITIES[quality]["profile"]), profiles[0])
    return {"hostname": name, "port": port, "apiKey": key, "useSsl": False, "baseUrl": "",
            "activeProfileId": profile["id"], "activeProfileName": profile["name"], "activeDirectory": folder,
            "is4k": False, "tags": [], "syncEnabled": True, "preventSearch": False}


def configure(port, username, password, language, quality, arrs, anime_folder=None):
    """`arrs`: {nome: (chave, pasta, porta interna, porta publicada)}.

    `anime_folder`: pasta do Sonarr comum para onde vão os pedidos de anime; o Seerr reconhece um
    anime pela palavra-chave dele no TMDB.
    """
    api = Client("seerr", port, "/api/v1")
    public = api.wait("/settings/public")
    login = {"username": username, "password": password}
    if not public["initialized"] and public["mediaServerType"] != JELLYFIN:
        login.update(hostname="jellyfin", port=8096, useSsl=False, urlBase="", serverType=JELLYFIN,
                     email=f"{username}@localhost.local")
    api.post("/auth/jellyfin", login)
    api.post("/settings/jellyfin/library/sync")
    for library in api.get("/settings/jellyfin/library"):
        if not library["enabled"] and library.get("type") in ("movie", "show"):
            api.put(f"/settings/jellyfin/library/{library['id']}", {"enabled": True})

    for name in ("radarr", "sonarr", "sonarr_anime"):
        kind = "radarr" if name == "radarr" else "sonarr"
        label = {"radarr": "Radarr", "sonarr": "Sonarr", "sonarr_anime": "Sonarr Animes"}[name]
        current = next((i for i in api.get(f"/settings/{kind}") if i["name"] == label), None)
        if name not in arrs:
            if current:
                api.request("DELETE", f"/settings/{kind}/{current['id']}")
            continue
        body = {"name": label, "isDefault": name != "sonarr_anime", **_target(name, quality, *arrs[name])}
        if kind == "radarr":
            body["minimumAvailability"] = "released"
        else:
            body.update(enableSeasonFolders=True, activeAnimeProfileId=body["activeProfileId"],
                        activeAnimeProfileName=body["activeProfileName"],
                        activeAnimeDirectory=name == "sonarr" and anime_folder or body["activeDirectory"],
                        animeSeriesType="anime")
        if current:
            api.put(f"/settings/{kind}/{current['id']}", body)
        else:
            api.post(f"/settings/{kind}", body)
    if not public["initialized"]:
        api.post("/settings/main", {"locale": language if language == "pt-BR" else language[:2]})
        api.post("/settings/initialize")
    if not api.get("/settings/public")["initialized"]:
        raise WizardError("app_rejected", 502, app="seerr", http=200, detail="initialize")
