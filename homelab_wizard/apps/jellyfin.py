import urllib.parse

from .. import __version__
from ..errors import WizardError
from .http import Client

CLIENT = f'MediaBrowser Client="homelab-wizard", Device="server", DeviceId="homelab-wizard", Version="{__version__}"'
LIBRARIES = {  # serviço: (tipo, nome por idioma)
    "radarr": ("movies", {"pt-BR": "Filmes", "en-US": "Movies", "es-ES": "Películas"}),
    "sonarr": ("tvshows", {"pt-BR": "Séries", "en-US": "Shows", "es-ES": "Series"}),
    "sonarr_anime": ("tvshows", {"pt-BR": "Animes", "en-US": "Anime", "es-ES": "Anime"}),
    "lidarr": ("music", {"pt-BR": "Músicas", "en-US": "Music", "es-ES": "Música"}),
}
LANGUAGES = {"pt-BR": "por", "en-US": "eng", "es-ES": "spa"}
CODECS = ["h264", "hevc", "mpeg2video", "vc1"]


def encoding_options(gpu, device):
    if gpu == "nvidia":
        return {"HardwareAccelerationType": "nvenc", "HardwareDecodingCodecs": CODECS + ["vp9"],
                "EnableHardwareEncoding": True, "EnableTonemapping": True}
    if gpu == "intel":
        return {"HardwareAccelerationType": "qsv", "QsvDevice": device or "", "EnableHardwareEncoding": True,
                "VaapiDevice": device or "", "HardwareDecodingCodecs": CODECS}
    if gpu == "amd":
        return {"HardwareAccelerationType": "vaapi", "VaapiDevice": device or "", "EnableHardwareEncoding": True,
                "HardwareDecodingCodecs": CODECS}
    return {"HardwareAccelerationType": "none"}


def wait_ready(api):
    """Espera o Jellyfin terminar de ligar e diz se a configuração inicial dele já foi feita.

    Enquanto liga ou converte o banco de dados, um servidor provisório responde no lugar dele: os nomes vêm em
    minúscula, a configuração inicial aparece sempre como pendente e até o /health devolve 200.
    """
    info = api.wait("/System/Info/Public", ready=lambda i: isinstance(i, dict) and "StartupWizardCompleted" in i)
    api.wait("/health" if info["StartupWizardCompleted"] else "/Startup/Configuration")
    return info["StartupWizardCompleted"]


def configure(port, username, password, language, folders, gpu, device, audio=None):
    """`folders`: {serviço: caminho no container} das bibliotecas a criar.

    `audio`: None mantém as preferências de áudio e legenda que a pessoa já tem no Jellyfin.
    """
    api = Client("jellyfin", port, headers={"Authorization": CLIENT})
    if not wait_ready(api):
        lang, country = language.split("-")
        api.post("/Startup/Configuration", {"ServerName": "Media server", "UICulture": language,
                                            "MetadataCountryCode": country, "PreferredMetadataLanguage": lang})
        api.get("/Startup/User")  # cria o usuário inicial, que o passo seguinte renomeia
        api.post("/Startup/User", {"Name": username, "Password": password})
        api.post("/Startup/RemoteAccess", {"EnableRemoteAccess": True})
        api.post("/Startup/Complete")
    try:
        session = api.post("/Users/AuthenticateByName", {"Username": username, "Pw": password})
    except WizardError as e:
        if e.params.get("http") == "401":
            raise WizardError("app_password", 502, app="jellyfin")
        raise
    api.headers["Authorization"] = f'{CLIENT}, Token="{session["AccessToken"]}"'

    if audio:
        spoken = LANGUAGES[language]
        # Smart: legenda só quando o áudio está em outro idioma.
        api.post(f"/Users/Configuration?userId={session['User']['Id']}", session["User"]["Configuration"] | {
            "AudioLanguagePreference": spoken if audio == "dubbed" else "OriginalLanguage",
            "PlayDefaultAudioTrack": False, "SubtitleLanguagePreference": spoken, "SubtitleMode": "Smart"})

    existing = {p for lib in api.get("/Library/VirtualFolders") for p in lib.get("Locations") or []}
    for service, path in folders.items():
        if path in existing:
            continue
        kind, names = LIBRARIES[service]
        query = urllib.parse.urlencode({"name": names[language], "collectionType": kind, "refreshLibrary": "false"})
        api.post(f"/Library/VirtualFolders?{query}",
                 {"LibraryOptions": {"EnableRealtimeMonitor": True, "PathInfos": [{"Path": path}]}})
    options = api.get("/System/Configuration/encoding")
    options.update(encoding_options(gpu, device))
    api.post("/System/Configuration/encoding", options)
    api.post("/Library/Refresh")
