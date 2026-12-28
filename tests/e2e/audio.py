#!/usr/bin/env python3
"""O que "dublado" e "legendado" escolhem, com Radarr, Sonarr e Jellyfin reais.

Um indexer falso oferece os mesmos lançamentos e os apps dizem quais aceitariam, sem baixar nada.
Usa containers próprios (hwaudio-*), removidos no fim. Leva cerca de um minuto.

Uso: audio.py [--tag develop]. Com `--tag`, Sonarr e Radarr vêm dessa versão: mostra antes da hora se a
próxima muda a leitura dos nomes.
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
from homelab_wizard.apps import arr, jellyfin  # noqa: E402
from homelab_wizard.apps.http import Client  # noqa: E402
from homelab_wizard.catalog import profile_name  # noqa: E402
from run import pull  # noqa: E402

KEY = "0123456789abcdef0123456789abcdef"
PASSWORD = "Senha-de-teste-1"
PORTS = {"radarr": 28901, "sonarr": 28902, "jellyfin": 28903}
INNER = {"radarr": 7878, "sonarr": 8989, "jellyfin": 8096}
FFMPEG = "/usr/lib/jellyfin-ffmpeg/ffmpeg"
NO = None  # recusado
# título: {lançamento: (aceito no legendado, pontos no dublado)}; a ordem não importa.
MOVIES = {
    872585: {  # Oppenheimer, em inglês
        "Oppenheimer.2023.1080p.WEB-DL.DDP5.1.H.264-FLUX": (True, 20),
        "Oppenheimer.2023.720p.WEB-DL.DDP5.1.H.264-FLUX": (True, 0),
        "Oppenheimer 2023 1080p WEB-DL Dublado": (False, 120),
        "Oppenheimer 2023 720p WEB-DL Dublado": (False, 100),
        "Oppenheimer 2023 1080p WEB-DL Dublado e Legendado": (False, 120),
        "Oppenheimer 2023 1080p WEB-DL DUAL 5.1": (True, 110),
        "Oppenheimer 2023 1080p WEB-DL Dual Áudio": (True, 110),
        "Oppenheimer 2023 1080p WEB-DL Dual Audio Hindi English": (True, 20),
        "Oppenheimer 2023 1080p WEB-DL PT-BR": (True, 120),  # o Radarr toma "BR" pelo nome do grupo
        "Oppenheimer.2023.PT-BR.1080p.WEB-DL.H264-XX": (False, 120),
        "Oppenheimer 2023 1080p WEB-DL Legendado PT-BR": (True, 20),
        "Oppenheimer.2023.Legendado.PT-BR.1080p.WEB-DL.H264-XX": (False, 20),  # o Radarr lê a legenda como áudio
        "Oppenheimer.2023.PORTUGUESE.1080p.WEB-DL.H264-XX": (False, 120),
        "Oppenheimer.2023.1080p.WEB-DL.Portuguese.Subs.H264-XX": (False, 20),
        "Oppenheimer.2023.FRENCH.1080p.WEB-DL.H264-XX": (False, NO),
        "Oppenheimer.2023.1080p.WEB-DL.Hindi.ESubs.x264-XX": (False, NO),
        "Oppenheimer.2023.Tamil.1080p.WEB-DL.x264-XX": (False, NO),
    },
    634649: {  # Homem-Aranha: Sem Volta para Casa
        "Homem-Aranha Sem Volta para Casa 2021 1080p WEB-DL Dublado": (False, 120),
        "Homem-Aranha Sem Volta para Casa 2021 1080p WEB-DL DUAL 5.1": (True, 110),
        "Spider-Man.No.Way.Home.2021.1080p.WEB-DL.H264-EVO": (True, 20),
    },
    598: {  # Cidade de Deus: o original já é em português
        "Cidade.de.Deus.2002.Nacional.1080p.WEB-DL": (True, 120),
        "City.of.God.2002.1080p.WEB-DL.H264-X": (True, 120),
        "City.of.God.2002.PORTUGUESE.1080p.WEB-DL.H264-XX": (True, 120),
    },
}
SHOWS = {
    392256: {  # The Last of Us, em inglês
        "The.Last.of.Us.S01E01.1080p.WEB-DL.DDP5.1.H.264-NTb": (True, 20),
        "The.Last.of.Us.S01E01.720p.WEB-DL.DDP5.1.H.264-NTb": (True, 0),
        "The Last of Us S01E01 1080p WEB-DL Dublado": (False, 120),
        "The Last of Us S01E01 720p WEB-DL Dublado": (False, 100),
        "The Last of Us S01E01 1080p WEB-DL DUAL 5.1": (True, 110),
        "The Last of Us S01E01 1080p WEB-DL Dual Áudio Dublado": (True, 120),
        "The Last of Us S01E01 1080p WEB-DL Legendado PT-BR": (True, 20),
        "The.Last.of.Us.S01E01.1080p.WEB-DL.Portuguese.Subs.H264-XX": (True, 20),
        "The.Last.of.Us.S01E01.MULTi.1080p.WEB-DL.H264-XX": (True, 20),
        "The.Last.of.Us.S01E01.iTA.ENG.1080p.WEB-DL.H264-XX": (True, 20),
        "The.Last.of.Us.S01E01.FRENCH.1080p.WEB-DL.H264-XX": (False, NO),
        "The.Last.of.Us.S01E01.PL.1080p.WEB-DL.H264-XX": (False, NO),
        "The.Last.of.Us.S01E01.1080p.WEB-DL.Hindi.ESubs.x264-XX": (False, NO),
    },
    424536: {  # Frieren, anime em japonês
        "[SubsPlease] Sousou no Frieren - 01 (1080p) [AAAA1111]": (True, 20),
        "[Erai-raws] Sousou no Frieren - 01 [1080p][Multiple Subtitle][ENG][POR-BR][SPA-LA]": (True, 20),
        "[Judas] Sousou no Frieren - S01E01 [1080p][Dual-Audio]": (True, 20),
        "[Yameii] Sousou no Frieren - S01E01 [English Dub] [CR WEB-DL 1080p]": (False, NO),
        "Frieren Beyond Journeys End S01E01 1080p CR WEB-DL Dual-Audio AAC2.0 H.264-VARYG": (True, 20),
        "Frieren Beyond Journeys End S01E01 1080p WEB-DL DUAL": (True, 110),
        "Frieren Beyond Journeys End S01E01 1080p WEB-DL Dublado": (False, 120),
        "Frieren Beyond Journeys End S01E01 1080p WEB-DL English Dub": (False, NO),
        "Frieren Beyond Journeys End S01E01 1080p WEB-DL English Subbed": (True, 20),
        "Frieren Beyond Journeys End S01E01 1080p WEB-DL Dual Audio Hindi English": (False, NO),
    },
}
failures = 0


def check(name, ok, detail=""):
    global failures
    failures += not ok
    print(("ok     " if ok else "FALHOU ") + name, "" if ok else detail, flush=True)


def docker(*args, **kw):
    return subprocess.run(["docker", *args], check=True, capture_output=True, text=True, **kw).stdout.strip()


def clean():
    subprocess.run(["docker", "rm", "-f", "-v", *("hwaudio-" + n for n in ["indexer", *PORTS])], capture_output=True)
    subprocess.run(["docker", "network", "rm", "hwaudio"], capture_output=True)


def start(work):
    clean()
    docker("network", "create", "hwaudio")
    user = ["-e", f"PUID={os.getuid()}", "-e", f"PGID={os.getgid()}"]
    docker("run", "-d", "--name", "hwaudio-indexer", "--network", "hwaudio", "--user", f"{os.getuid()}:{os.getgid()}",
           "-v", f"{ROOT}/tests/e2e/fake-indexer.py:/indexer.py:ro", "-v", f"{work}/indexer:/data",
           "python:3.10-alpine", "python", "-u", "/indexer.py")
    for name, port in PORTS.items():
        image = f"lscr.io/linuxserver/{name}:{'latest' if name == 'jellyfin' else TAG}"
        pull(image)
        docker("run", "-d", "--name", f"hwaudio-{name}", "--network", "hwaudio", "-p", f"127.0.0.1:{port}:{INNER[name]}",
               *user, "-e", f"{name.upper()}__AUTH__APIKEY={KEY}", "-v", f"{work}/media:/m", image)


def video(path, audio, subtitles=()):
    """Vídeo de 5 s dentro da pasta de mídias; o primeiro áudio é o padrão do arquivo."""
    command = [FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i",
               f"testsrc=d=5:r=5:s={'1280x720' if '720p' in path else '1920x1080'}"]
    command += [x for _ in audio for x in ("-f", "lavfi", "-i", "sine=d=5")]
    command += [x for _ in subtitles for x in ("-i", "/m/line.srt")]
    command += [x for i in range(1 + len(audio) + len(subtitles)) for x in ("-map", str(i))]
    command += ["-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", "-c:s", "srt"]
    command += [x for i, l in enumerate(audio) for x in (f"-metadata:s:a:{i}", f"language={l}",
                                                         f"-disposition:a:{i}", "0" if i else "default")]
    command += [x for i, l in enumerate(subtitles) for x in (f"-metadata:s:s:{i}", f"language={l}")]
    folder = os.path.dirname(path)
    docker("exec", "-u", f"{os.getuid()}:{os.getgid()}", "hwaudio-jellyfin", "mkdir", "-p", folder)
    docker("exec", "-u", f"{os.getuid()}:{os.getgid()}", "hwaudio-jellyfin", *command, path)


def until(get, ready, seconds=40):
    for _ in range(seconds):
        value = get()
        if ready(value):
            return value
        time.sleep(1)
    return value


class Library:
    """Os títulos de um app, com o que há de comum entre filmes e séries."""

    def __init__(self, name):
        self.app, self.movies = arr.wait_ready(name, PORTS[name], KEY), name == "radarr"
        fields = {"baseUrl": "http://hwaudio-indexer:9117", "categories": [2000] if self.movies else [5000]}
        if not self.movies:
            fields["animeCategories"] = [5070]
        self.app.upsert("indexer", "Torznab", "Falso", fields, enableRss=False, enableAutomaticSearch=True,
                        enableInteractiveSearch=True)
        for audio in ("original", "dubbed"):
            arr.ensure_profile(self.app, "1080p", audio, "pt-BR")
        self.profiles = {p["name"]: p["id"] for p in self.app.get("/qualityprofile")}
        self.root = "/m/movies" if self.movies else "/m/shows"
        self.app.post("/rootfolder", {"path": self.root})
        self.items = {id: self.add(id) for id in (MOVIES if self.movies else SHOWS)}

    def add(self, id):
        body = {"qualityProfileId": self.profiles[profile_name("1080p", "original")], "rootFolderPath": self.root,
                "monitored": True}
        if self.movies:
            return self.app.post("/movie", {**self.app.get(f"/movie/lookup/tmdb?tmdbId={id}"), **body,
                                            "addOptions": {"searchForMovie": False}})
        return self.app.post("/series", {
            **self.app.get(f"/series/lookup?term=tvdb:{id}")[0], **body, "seasonFolder": True,
            "seriesType": "anime" if id == 424536 else "standard", "addOptions": {"searchForMissingEpisodes": False}})

    def choose(self, id, audio):
        path = f"/{'movie' if self.movies else 'series'}/{self.items[id]['id']}"
        self.app.put(path, self.app.get(path) | {"qualityProfileId": self.profiles[profile_name("1080p", audio)]})

    def releases(self, id, wanted):
        """{lançamento: (aceito, pontos, motivos)} na busca de um título."""
        query = f"movieId={self.items[id]['id']}"
        if not self.movies:
            episodes = until(lambda: self.app.get(f"/episode?seriesId={self.items[id]['id']}"), bool)
            query = "episodeId={}".format(next(e["id"] for e in episodes if (e["seasonNumber"], e["episodeNumber"]) == (1, 1)))
        found = {r["title"]: (not r["rejections"], r["customFormatScore"], r["rejections"])
                 for r in self.app.get(f"/release?{query}", timeout=60)}
        return {title: found.get(title, (False, None, ["não veio na busca"])) for title in wanted}

    def on_disk(self, id, name, audio):
        """Põe um arquivo no lugar do título e espera o app reconhecê-lo. O nome não pode ser o do arquivo de antes."""
        item = self.items[id]
        folder = item["path"] + ("" if self.movies else "/Season 01")
        shutil.rmtree(f"{WORK}/media{item['path'][2:]}", ignore_errors=True)
        video(f"{folder}/{name}.mkv", audio)
        self.app.post("/command", {"name": "RescanMovie", "movieId": item["id"]} if self.movies
                      else {"name": "RescanSeries", "seriesId": item["id"]})
        files = "moviefile?movieId" if self.movies else "episodefile?seriesId"
        found = until(lambda: self.app.get(f"/{files}={item['id']}"),
                      lambda f: f and name in f[0]["relativePath"])
        return found and name in found[0]["relativePath"]


def test_arr(name):
    lib = Library(name)
    for id, releases in (MOVIES if lib.movies else SHOWS).items():
        title = lib.items[id]["title"]
        for column, audio in enumerate(("original", "dubbed")):
            lib.choose(id, audio)
            seen = lib.releases(id, releases)
            wrong = {r: seen[r] for r, expected in releases.items()
                     if (seen[r][0] != expected[0] if not column else
                         (seen[r][1] if seen[r][0] else NO) != expected[1])}
            check(f"{name}, {'dublado' if column else 'legendado'}: {title}", not wrong, wrong)
    # Com um arquivo no lugar: só entra o que é melhor que ele, e nunca o mesmo lançamento outra vez.
    id = 872585 if lib.movies else 392256
    releases = (MOVIES if lib.movies else SHOWS)[id]
    base = "Oppenheimer 2023" if lib.movies else "The Last of Us S01E01"
    plain = next(iter(releases))  # sem idioma no nome
    for audio, file, tags, score in (
            ("dubbed", plain, ["eng"], 20),
            ("dubbed", f"{base} 1080p WEB-DL DUAL 5.1", ["eng", "tur"], 110),  # o outro áudio não era português
            ("dubbed", f"{base} 720p WEB-DL Dublado", ["eng"], 100),
            ("dubbed", f"{base} 1080p WEB-DL DUAL 5.1", ["eng", "por"], 120),
            ("dubbed", f"{base} 1080p WEB-DL Dublado", ["eng"], 120),
            ("dubbed", plain, ["fre"], 20),  # etiqueta errada
            ("original", f"{base} 1080p WEB-DL Dublado", ["por"], 120),  # quem já tinha dublado não perde
            ("original", plain, ["fre"], 120)):
        found = lib.on_disk(id, file, tags)
        lib.choose(id, audio)
        seen = lib.releases(id, releases)
        better = {r for r, (_, points) in releases.items() if score < 120 and points is not NO and points > score}
        taken = {r for r in releases if seen[r][0]}
        check(f"{name}, {audio}, tendo {file} {tags}", found and file not in taken and taken == better,
              (found, sorted(taken ^ better), [seen[r] for r in taken ^ better]))


def test_jellyfin():
    port = PORTS["jellyfin"]
    until(lambda: subprocess.run(["docker", "exec", "hwaudio-jellyfin", "test", "-x", FFMPEG]).returncode, lambda c: not c)
    video("/m/films/Dois Audios (2020)/Dois Audios (2020).mkv", ["por", "eng"], ["por", "eng"])
    video("/m/films/So Original (2021)/So Original (2021).mkv", ["eng"], ["por", "eng"])

    def configure(audio):
        jellyfin.configure(port, "dono", PASSWORD, "pt-BR", {"radarr": "/m/films"}, "none", None, audio)
    configure("original")
    login = 'MediaBrowser Client="t", Device="t", DeviceId="t", Version="1"'
    api = Client("jellyfin", port, headers={"Authorization": login})
    session = api.post("/Users/AuthenticateByName", {"Username": "dono", "Pw": PASSWORD})
    api.headers["Authorization"] = f'{login}, Token="{session["AccessToken"]}"'
    user = session["User"]["Id"]
    films = until(lambda: api.get(f"/Items?userId={user}&recursive=true&includeItemTypes=Movie&fields=MediaStreams")["Items"],
                  lambda items: len(items) == 2 and all(i.get("MediaStreams") for i in items))
    for film in films:  # no uso normal, o idioma original vem do TMDB
        api.post(f"/Items/{film['Id']}", api.get(f"/Items/{film['Id']}?userId={user}") | {"OriginalLanguage": "en"})

    def opens():
        result = {}
        for film in films:
            source = api.post(f"/Items/{film['Id']}/PlaybackInfo?userId={user}", {})["MediaSources"][0]
            streams = {s["Index"]: s.get("Language") for s in source["MediaStreams"]}
            result[film["Name"][:4]] = (streams.get(source.get("DefaultAudioStreamIndex")),
                                        streams.get(source.get("DefaultSubtitleStreamIndex")))
        return result
    original = {"Dois": ("eng", "por"), "So O": ("eng", "por")}
    check("jellyfin, legendado: áudio original com legenda", opens() == original, opens())
    configure("dubbed")
    dubbed = {"Dois": ("por", None), "So O": ("eng", "por")}
    check("jellyfin, dublado: em português sem legenda, ou original com legenda", opens() == dubbed, opens())
    mine = api.get("/Users/Me")["Configuration"] | {"SubtitleMode": "None"}
    api.post(f"/Users/Configuration?userId={user}", mine)
    configure(None)
    check("jellyfin: respeita o que a pessoa mudou depois", api.get("/Users/Me")["Configuration"]["SubtitleMode"] == "None")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--tag", default="latest")
    TAG = parser.parse_args().tag
    WORK = tempfile.mkdtemp(prefix="hwaudio-")
    try:
        for folder in ("indexer", "media/movies", "media/shows", "media/films"):
            os.makedirs(f"{WORK}/{folder}")
        with open(f"{WORK}/media/line.srt", "w") as f:
            f.write("1\n00:00:00,000 --> 00:00:04,000\noi\n")
        with open(f"{WORK}/indexer/releases.json", "w") as f:
            json.dump({"movie": [r for m in MOVIES.values() for r in m], "tv": [r for s in SHOWS.values() for r in s]}, f)
        start(WORK)
        with ThreadPoolExecutor() as pool:
            for job in [pool.submit(test_arr, "radarr"), pool.submit(test_arr, "sonarr"), pool.submit(test_jellyfin)]:
                job.result()
        with open(f"{WORK}/indexer/searches.log") as f:
            searches = {json.loads(line).get("q", "").lower() for line in f}
        check("radarr, dublado: procura pelo título em português", "homem aranha sem volta para casa 2021" in searches, searches)
    finally:
        clean()
        shutil.rmtree(WORK, ignore_errors=True)
    print("falhas:", failures)
    sys.exit(bool(failures))
