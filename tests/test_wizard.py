"""Testes sem Docker nem root: python3 -m unittest discover -s tests"""
import base64
import contextlib
import copy
import http.client
import http.server
import io
import json
import os
import pathlib
import re
import subprocess
import sys
import tarfile
import tempfile
import threading
import types
import unittest
from unittest import mock

import yaml

from homelab_wizard import __main__, alerts, backup, compose, guard, installer, server, settings, state, system, vpn
from homelab_wizard.apps import arr, audio_rules, bazarr, deluge, jellyfin, seerr
from homelab_wizard.apps.http import Client
from homelab_wizard.auth import Auth, check_secret, hash_secret, new_setup_code, normalize_code
from homelab_wizard.catalog import AUDIO, QUALITIES, SERVICES, WIREGUARD_NEEDS, libraries, profile_name
from homelab_wizard.errors import WizardError
from homelab_wizard.state import DEFAULT_CONFIG, Store, merge


class Barrier(subprocess.Popen):
    """Quem roda estes testes pode ter um media server ligado: só passa o comando que não muda nada no computador."""
    HARMLESS = (["findmnt"], ["systemctl", "show"], ["tar"], [sys.executable])
    refused = []

    def __init__(self, cmd, *args, **kw):
        if not any(cmd[:len(c)] == c for c in self.HARMLESS):
            self.refused.append(cmd)
            raise AssertionError(f"um teste tentou rodar {cmd}")
        super().__init__(cmd, *args, **kw)


# Nunca são desfeitos: uma thread pode durar mais do que o teste que a criou.
subprocess.Popen = Barrier
system.FSTAB = system.DOCKER_ORDER = "/dev/null/fora-dos-testes"


def tearDownModule():
    assert not Barrier.refused, Barrier.refused


KEY = base64.b64encode(b"k" * 32).decode()
CONF = f"""[Interface]
PrivateKey = {KEY}
Address = 10.2.0.2/32, fd00::2/128
DNS = 10.2.0.1

[Peer]
# servidor
PublicKey = {KEY}
AllowedIPs = 0.0.0.0/0, ::/0
Endpoint = vpn.example.com:51820
"""


def config(**extra):
    base = merge(DEFAULT_CONFIG, {"paths": {"data": "/mnt/d/data", "appdata": "/opt/appdata"}, "username": "ana"})
    return merge(base, extra)


class Case(unittest.TestCase):
    def fails(self, code, call, *args, **kw):
        with self.assertRaises(WizardError) as e:
            call(*args, **kw)
        self.assertEqual(e.exception.code, code)


class BarrierTest(Case):
    def test_no_command_changes_this_computer(self):
        for cmd in (["docker", "info"], ["systemctl", "restart", "docker"], "docker info"):
            with self.assertRaises(AssertionError):
                system.run(cmd)
            Barrier.refused.remove(cmd)


class VpnTest(Case):
    def test_conf(self):
        env = vpn.parse_conf(CONF, resolver=lambda h: "203.0.113.9")
        self.assertEqual(env["WIREGUARD_ENDPOINT_IP"], "203.0.113.9")
        self.assertEqual(env["WIREGUARD_ADDRESSES"], "10.2.0.2/32")  # só IPv4

    def test_conf_errors(self):
        for text, code in [("oi", "vpn_conf_invalid"), (CONF.replace(KEY, "curta"), "vpn_key_invalid"),
                           (CONF.replace("vpn.example.com:51820", ""), "vpn_endpoint_invalid"),
                           (CONF.replace("10.2.0.2/32, ", ""), "vpn_address_invalid")]:
            self.fails(code, vpn.parse_conf, text, resolver=lambda h: "203.0.113.9")

    def test_provider(self):
        env = vpn.provider_env({"provider": "protonvpn", "type": "openvpn", "countries": "Brazil, Chile"},
                               {"user": "u", "password": "p$1"})
        self.assertEqual(env["SERVER_COUNTRIES"], "Brazil,Chile")
        self.fails("vpn_credentials_invalid", vpn.provider_env,
                   {"provider": "protonvpn", "type": "openvpn"}, {"user": "u", "password": "a'\nX=1"})
        self.fails("vpn_provider_invalid", vpn.provider_env, {"provider": "mullvad", "type": "openvpn"}, {})

    def test_provider_wireguard_needs(self):
        def env(provider, **given):
            return vpn.provider_env({"provider": provider, "type": "wireguard"}, {"private_key": KEY, **given})
        self.assertNotIn("WIREGUARD_ADDRESSES", env("nordvpn"))
        self.fails("vpn_address_invalid", env, "mullvad")
        for provider in WIREGUARD_NEEDS:
            env(provider, addresses="10.64.0.2/32", preshared_key=KEY)
        self.fails("vpn_key_invalid", env, "airvpn", addresses="10.64.0.2/32")

    def test_refused_settings_are_explained(self):
        log = "2026-12-27T10:00:00Z INFO ok\n2026-12-27T10:00:01Z \x1b[31mERROR\x1b[0m VPN settings: country is not valid\n"
        e = installer.vpn_error("exited", log)
        self.assertEqual((e.code, e.params["detail"]), ("vpn_rejected", "VPN settings: country is not valid"))
        self.assertEqual(installer.vpn_error("unhealthy", log).code, "vpn_failed")


class QualityTest(Case):
    @staticmethod
    def schema():
        """Recorte do que Sonarr e Radarr devolvem, com as particularidades de cada um."""
        def one(id, name, source, resolution, modifier=None):
            return {"quality": {"id": id, "name": name, "source": source, "resolution": resolution,
                                "modifier": modifier}, "items": [], "allowed": False}

        def group(id, resolution):
            return {"id": id, "name": f"WEB {resolution}p", "allowed": False,
                    "items": [one(id + 100, f"WEBDL-{resolution}p", "web", resolution)]}
        return [one(25, "CAM", "cam", 0, "none"), one(28, "DVDSCR", "dvd", 480, "screener"),
                one(2, "DVD", "dvd", 0, "none"), group(1000, 480), one(4, "HDTV-720p", "tv", 720),
                one(9, "HDTV-1080p", "tv", 1080), one(10, "Raw-HD", "televisionRaw", 1080), group(1001, 720),
                group(1002, 1080), one(7, "Bluray-1080p", "bluray", 1080, "none"),
                one(30, "Remux-1080p", "bluray", 1080, "remux"), group(1003, 2160)]

    def test_profiles(self):
        expected = {"720p": (["DVD", "WEB 480p", "HDTV-720p", "WEB 720p"], 1001),
                    "1080p": (["HDTV-720p", "WEB 720p", "HDTV-1080p", "WEB 1080p", "Bluray-1080p"], 1002),
                    "2160p": (["HDTV-1080p", "WEB 1080p", "Bluray-1080p", "WEB 2160p"], 1003)}
        for quality, (names, cutoff) in expected.items():
            items, end = arr.profile_items(self.schema(), QUALITIES[quality]["accept"])
            self.assertEqual([(i.get("quality") or i)["name"] for i in items if i["allowed"]], names)
            self.assertEqual((end, len(items)), (cutoff, len(self.schema())))

    def test_defaults_and_old_installs(self):
        self.assertEqual((DEFAULT_CONFIG["quality"], DEFAULT_CONFIG["series_quality"]), ("1080p", "1080p"))
        self.assertFalse(DEFAULT_CONFIG["services"]["sonarr_anime"])
        with tempfile.TemporaryDirectory() as d:
            store = Store(d)
            store.set_config({"services": {"sonarr_anime": True}})  # instalado antes de existir a escolha
            again = Store(d).config
            self.assertEqual((again["quality"], again["services"]["sonarr_anime"]), ("1080p", True))
            self.assertEqual((again["anime_folder"], again["audio"]), (False, "original"))
            # Quem escolheu 4K para tudo, quando a escolha era uma só, não pode perder o 4K das séries.
            for saved, expected in (({"quality": "2160p"}, "2160p"), ({"quality": "2160p", "series_quality": "720p"}, "720p")):
                store.set_config(saved)
                again = Store(d).config
                self.assertEqual((again["quality"], again["series_quality"]), ("2160p", expected))

    def test_choices_are_validated(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(system, "SYSTEM_DIRS", []):
            store = Store(d + "/state")
            body = {"paths": {"data": d + "/data", "appdata": d + "/appdata"}, "username": "ana", "password": "x" * 12}
            for given, expected in (({}, ("1080p", "1080p")), ({"quality": "2160p"}, ("2160p", "1080p")),
                                    ({"series_quality": "720p"}, ("2160p", "720p")),
                                    ({"quality": "8K", "series_quality": None}, ("2160p", "720p"))):
                new = settings.apply(store, {**body, **given})
                self.assertEqual((new["quality"], new["series_quality"]), expected)

    def test_movies_and_series_apart(self):
        inst = installer.Installer.__new__(installer.Installer)
        inst.store = types.SimpleNamespace(secret=lambda name: dict.fromkeys(SERVICES, "k"))
        chosen = config(quality="2160p", series_quality="720p", audio="dubbed", services={"sonarr_anime": True})
        with mock.patch.object(installer.arr, "configure") as apps, mock.patch.object(installer.seerr, "configure") as requests:
            for name in ("radarr", "sonarr", "sonarr_anime"):
                inst.step_arr(chosen, name)
            inst.step_seerr(chosen)
        self.assertEqual({c.args[0]: c.args[4] for c in apps.call_args_list},
                         {"radarr": "2160p", "sonarr": "720p", "sonarr_anime": "720p"})
        self.assertEqual({name: a[0] for name, a in requests.call_args.args[4].items()}, {
            "radarr": "4K (2160p), dublado", "sonarr": "HD (720p), dublado", "sonarr_anime": "HD (720p), dublado"})


class AudioTest(Case):
    IDS = {"radarr": {"English": 1, "French": 2, "Spanish": 3, "Hindi": 26, "Japanese": 8, "Portuguese": 18,
                      "Portuguese (Brazil)": 30, "Spanish (Latino)": 37},
           "sonarr": {"English": 1, "French": 2, "Spanish": 3, "Hindi": 26, "Japanese": 8, "Portuguese": 18,
                      "Portuguese (Brazil)": 33, "Spanish (Latino)": 34}}

    def app(self, name):
        """Um Sonarr ou Radarr de mentira, que guarda as regras e os perfis criados."""
        formats, profiles = [], []

        def get(path):
            if path == "/qualityprofile/schema":
                extra = {"language": {"id": -2, "name": "Original"}} if name == "radarr" else {}
                return {"items": QualityTest.schema(), "cutoffFormatScore": 0, "minFormatScore": 0, **extra,
                        "formatItems": [{"format": f["id"], "name": f["name"], "score": 0} for f in formats]}
            if path.startswith("/qualityprofile/"):
                return copy.deepcopy(profiles[int(path.rsplit("/", 1)[1]) - 1])
            return copy.deepcopy({"/customformat": formats, "/qualityprofile": profiles,
                                  "/language": [{"id": i, "name": n} for n, i in self.IDS[name].items()]}[path])

        def post(path, body):
            rows = {"/customformat": formats, "/qualityprofile": profiles}[path]
            rows.append({"id": len(rows) + 1, **body})
            for profile in profiles if rows is formats else []:
                profile["formatItems"].append({"format": len(rows), "name": body["name"], "score": 0})
            return rows[-1]

        def put(path, body):
            profiles[int(path.rsplit("/", 1)[1]) - 1] = body
        return types.SimpleNamespace(app=name, get=get, post=post, put=put, formats=formats, profiles=profiles)

    def points(self, app, title, heard, original="English", resolution=1080):
        """A nota de um nome com os idiomas lidos, pelas contas do Sonarr e do Radarr (SpecificationMatchesGroup)."""
        names = {i: n for n, i in self.IDS[app.app].items()} | {-2: original}
        total = 0
        for rule in app.formats:
            groups = {}
            for c in rule["specifications"]:
                value = c["fields"][0]["value"]
                hit = {"LanguageSpecification": lambda: names[value] in heard,
                       "ResolutionSpecification": lambda: value == resolution,
                       "ReleaseTitleSpecification": lambda: re.search(value, title, re.I)}[c["implementation"]]()
                groups.setdefault(c["implementation"], []).append((bool(hit) != c["negate"], c["required"]))
            if all(any(ok for ok, _ in g) and all(ok for ok, must in g if must) for g in groups.values()):
                total += next(f["score"] for f in app.profiles[-1]["formatItems"] if f["format"] == rule["id"])
        return total

    def ready(self, name, audio, language="pt-BR"):
        app = self.app(name)
        arr.ensure_profile(app, "1080p", audio, language)
        return app

    def test_one_profile_per_choice(self):
        names = [profile_name(q, a) for q in QUALITIES for a in AUDIO]
        self.assertEqual(len(set(names)), len(QUALITIES) * len(AUDIO))
        self.assertEqual(profile_name("1080p", "original"), "Full HD (1080p)")  # o perfil de quem instalou antes

    def test_original(self):
        radarr, sonarr = self.ready("radarr", "original"), self.ready("sonarr", "original")
        for app in (radarr, sonarr):
            arr.ensure_profile(app, "1080p", "original", "pt-BR")
            self.assertEqual(len(app.profiles), 1)
        self.assertEqual((radarr.formats, radarr.profiles[0]["language"]["name"]), ([], "Original"))
        self.assertEqual(radarr.profiles[0]["cutoffFormatScore"], 0)
        self.assertEqual([f["name"] for f in sonarr.formats], ["Sem o áudio original"])
        # Nota nenhuma leva a trocar um arquivo: um dublado que a pessoa já tinha fica onde está.
        self.assertLessEqual(sonarr.profiles[0]["cutoffFormatScore"], audio_rules.REJECT)

    def test_profile_from_before_this_choice(self):
        """Quem instalou antes tem um perfil sem nota nenhuma: ganha a regra, e só ela."""
        def old(app, **changes):
            app.profiles.append({"id": 1, "name": "Full HD (1080p)", "items": ["as qualidades de antes"], "cutoff": 7,
                                 "formatItems": [], "cutoffFormatScore": 0, "minFormatScore": 0} | changes)
            arr.ensure_profile(app, "1080p", "original", "pt-BR")
            return app.profiles
        sonarr = self.app("sonarr")
        profile, = old(sonarr)
        self.assertEqual((profile["items"], profile["cutoff"]), (["as qualidades de antes"], 7))
        self.assertEqual([(f["name"], f["score"]) for f in profile["formatItems"]], [("Sem o áudio original", -10000)])
        self.assertEqual(profile["cutoffFormatScore"], -10000)  # nada que já está na biblioteca é trocado
        self.assertEqual(old(self.app("radarr"))[0]["formatItems"], [])
        # Uma pontuação feita pela pessoa fica como está.
        mine = [{"format": 1, "name": "Minha regra", "score": 50}]
        for changes in ({"formatItems": mine}, {"cutoffFormatScore": 500}):
            app = self.app("sonarr")
            self.assertEqual(old(app, **changes)[0] | changes, app.profiles[0])
            self.assertEqual(app.formats, [])

    def test_dubbed_comes_before_resolution(self):
        for name, brazil in (("radarr", 30), ("sonarr", 33)):
            app = self.ready(name, "dubbed")
            arr.ensure_profile(app, "2160p", "dubbed", "pt-BR")
            self.assertEqual(len(app.formats), 6)  # as regras de idioma são as mesmas; muda a da resolução
            spoken = [s["fields"][0]["value"] for s in app.formats[0]["specifications"]]
            self.assertEqual(spoken[:2], [brazil, 18])
            for profile, sharpest, accepted in zip(app.profiles, (1080, 2160), (5, 4)):
                self.assertEqual({f["name"]: f["score"] for f in profile["formatItems"] if f["score"]}, {
                    "Áudio em português": 100, "Áudio em português, pelo nome": 100, "Áudio em português, provável": 90,
                    "Outro idioma": -10000, f"Resolução {sharpest}p": 20})
                chosen = [i for i in profile["items"] if i["allowed"]]
                self.assertEqual([(i["id"], len(i["items"])) for i in chosen], [(profile["cutoff"], accepted)])
                self.assertNotIn(chosen[0]["id"], [i.get("id") for i in profile["items"][:-1]])
                self.assertEqual(profile["cutoffFormatScore"], 120)
            self.assertEqual(app.profiles[0].get("language", {}).get("name"), "Any" if name == "radarr" else None)

    def test_dubbed_scores(self):
        brazil, english = ["Portuguese (Brazil)"], ["English"]
        for name in ("radarr", "sonarr"):
            app = self.ready(name, "dubbed")
            for title, heard, expected in (
                    ("Filme 2023 1080p Dublado", brazil, 120), ("Filme 2023 1080p Dublado e Legendado", brazil, 120),
                    ("Filme.2023.PT-BR.1080p", english, 120), ("Filme.2023.PT-BR.1080p", brazil, 120),
                    ("Filme 2023 1080p DUAL 5.1", english, 110), ("Filme 2023 Dual Áudio 1080p", english, 110),
                    ("Filme 2002 Nacional 1080p", ["Portuguese"], 120), ("Serie.S01E01.DUAL.1080p", english, 110),
                    ("Filme 2023 1080p Legendado PT-BR", english, 20), ("Filme 2023 1080p PT-BR Subs", brazil, 20),
                    ("Filme 2023 1080p Portuguese ENG Subs", brazil, 20), ("Movie.2023.1080p.WEB-DL", english, 20),
                    ("Dual.2022.1080p.WEB-DL", english, 20), ("Individual.2020.1080p", english, 20),
                    ("International.2020.1080p", english, 20), ("The.Italian.Job.2003.1080p", english, 20),
                    ("Movie 2023 1080p Dual Audio Hindi English", ["Hindi", "English"], 20),
                    ("Movie.2023.FRENCH.1080p", ["French"], -9980), ("Movie.2023.1080p.Hindi.ESubs", ["Hindi"], -9980)):
                self.assertEqual(self.points(app, title, heard), expected, (name, title))
            for title, heard, expected in (
                    ("[Grupo] Anime - 01 [1080p][ENG][POR-BR][SPA-LA]", ["English", "Spanish"], 20),
                    ("[Grupo] Anime - 01 [1080p][PT-BR]", brazil, 20), ("[Grupo] Anime - 01 [Dual]", ["Japanese"], 20),
                    ("[Grupo] Anime - 01 [Dublado]", brazil, 120), ("Anime S01E01 Dual-Audio 1080p", ["Japanese"], 20),
                    ("[Grupo] Anime - 01 [English Dub]", english, -9980), ("Anime S01E01 English Dub", english, -9980),
                    ("[Grupo] Anime - 01 [Dual Audio][Eng Dub]", english, 20),
                    ("Anime S01E01 1080p English Subbed", english, 20)):
                self.assertEqual(self.points(app, title, heard, "Japanese"), expected, (name, title))

    def test_original_refuses_only_what_the_name_says(self):
        app = self.ready("sonarr", "original")
        for title, heard, accepted in (
                ("Serie S01E01 1080p Dublado", ["Portuguese (Brazil)"], False),
                ("Serie S01E01 1080p Dual Áudio Dublado", ["Portuguese (Brazil)"], True),
                ("Serie S01E01 1080p Legendado PT-BR", ["Portuguese (Brazil)"], True),
                ("Serie.S01E01.FRENCH.1080p", ["French"], False), ("Serie.S01E01.1080p.ENG.FRE.Subs", ["French"], True),
                ("Serie.S01E01.FRENCH.ENGLISH.1080p", ["French", "English"], True),
                ("Serie.S01E01.1080p.WEB-DL", ["French"], True)):  # um arquivo com a etiqueta errada
            self.assertEqual(self.points(app, title, heard) >= 0, accepted, title)

    def test_wrong_tags_do_not_download_the_same_release_again(self):
        """Depois de baixado, o arquivo não pode valer menos que o lançamento, ou o app o buscaria de novo."""
        names = [("Filme.2023.1080p.WEB-DL", ["English"]), ("Filme 2023 1080p Dublado", ["Portuguese (Brazil)"]),
                 ("Filme 2023 720p Dublado", ["Portuguese (Brazil)"]), ("Filme 2023 1080p DUAL", ["English"]),
                 ("Filme.2023.PORTUGUESE.1080p", ["Portuguese"]), ("Filme.2023.PT-BR.1080p", ["Portuguese (Brazil)"]),
                 ("Filme 2023 1080p Legendado PT-BR", ["Portuguese (Brazil)"]), ("Filme 2002 Nacional", ["English"]),
                 ("Filme.2023.1080p.Portuguese.Subs", ["Portuguese"]), ("Serie.S01E01.MULTi.1080p", ["English"])]
        for name in ("radarr", "sonarr"):
            app = self.ready(name, "dubbed")
            for title, read in names:
                size = 720 if "720p" in title else 1080
                release = self.points(app, title, read, resolution=size)
                for tags in (["English"], ["French"], ["Portuguese"], ["Portuguese (Brazil)", "English"], read):
                    self.assertGreaterEqual(self.points(app, title, tags, resolution=size), release, (name, title, tags))

    def test_other_languages(self):
        for name in ("radarr", "sonarr"):
            spanish, english = self.ready(name, "dubbed", "es-ES"), self.ready(name, "dubbed", "en-US")
            for app, title, heard, original, expected in (
                    (spanish, "Pelicula 2023 Castellano 1080p", ["Spanish"], "English", 120),
                    (spanish, "Pelicula.2023.Latino.1080p", ["Spanish (Latino)"], "English", 120),
                    (spanish, "Pelicula 2023 DUAL 1080p", ["English"], "English", 110),
                    (spanish, "Movie.2023.1080p.Spanish.Subs", ["Spanish"], "English", 20),
                    (spanish, "Filme 2023 1080p Dublado", ["Portuguese (Brazil)"], "English", 20),
                    (english, "Anime S01E01 1080p Dual-Audio", ["Japanese"], "Japanese", 110),
                    (english, "[Group] Anime - 01 [Dual Audio]", ["Japanese"], "Japanese", 110),
                    (english, "Anime S01E01 1080p English Dub", ["English"], "Japanese", 120),
                    (english, "Anime S01E01 1080p", ["Japanese"], "Japanese", 20)):
                self.assertEqual(self.points(app, title, heard, original), expected, (name, title))

    def test_choice_is_validated(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(system, "SYSTEM_DIRS", []):
            store = Store(d + "/state")
            body = {"paths": {"data": d + "/data", "appdata": d + "/appdata"}, "username": "ana", "password": "x" * 12}
            for given, expected in (({}, "original"), ({"audio": "dubbed"}, "dubbed"), ({}, "dubbed"),
                                    ({"audio": "outro"}, "dubbed"), ({"audio": "original"}, "original")):
                self.assertEqual(settings.apply(store, {**body, **given})["audio"], expected)

    def test_jellyfin_preferences_are_only_touched_when_the_choice_changes(self):
        for applied, audio, expected in ((None, "original", "original"),
                                         ({"quality": "1080p"}, "original", None),  # instalado antes da escolha
                                         ({"quality": "1080p"}, "dubbed", "dubbed"), ({"audio": "dubbed"}, "dubbed", None),
                                         ({"audio": "dubbed"}, "original", "original")):
            inst = installer.Installer.__new__(installer.Installer)
            inst.store = types.SimpleNamespace(applied=applied, secret=lambda name: "x")
            with mock.patch.object(installer.jellyfin, "configure") as configure:
                inst.step_jellyfin(config(audio=audio))
            self.assertEqual(configure.call_args.args[-1], expected, (applied, audio))


class ProwlarrTest(Case):
    def test_waits_for_flaresolverr(self):
        """O Prowlarr testa o FlareSolverr ao salvar; recém-criado, ele ainda recusa a conexão."""
        refused = WizardError("app_rejected", detail="Connection refused (flaresolverr:8191)")
        for answers, clock, fine in (([refused, refused, None], [0, 1, 2], True), ([refused, refused], [0, 1, 91], False)):
            app = mock.Mock(**{"get.return_value": [], "post.return_value": {"id": 1}, "upsert.side_effect": answers})
            with mock.patch.object(arr, "wait_ready", return_value=app), mock.patch("time.sleep"), \
                    mock.patch("time.monotonic", side_effect=clock):
                run = lambda: arr.configure_prowlarr(1, "k", "http://prowlarr", "http://flaresolverr", {}, "u", "p")  # noqa: E731
                run() if fine else self.fails("app_rejected", run)
            self.assertEqual((app.upsert.call_count, app.set_login.called), (len(answers), fine))


class JellyfinTest(Case):
    def test_waits_for_the_real_server(self):
        """Enquanto liga, um servidor provisório diz que a configuração inicial falta, mesmo que já tenha sido feita."""
        down, temporary = WizardError("app_unreachable"), {"version": "12", "startupWizardCompleted": False}
        for done, checked in ((True, "/health"), (False, "/Startup/Configuration")):
            answers = {"/System/Info/Public": [down, temporary, temporary, {"StartupWizardCompleted": done}],
                       checked: [down, {}], "/Startup/User": [{}], "/Library/VirtualFolders": [[]],
                       "/System/Configuration/encoding": [{}]}
            posted = []

            def get(client, path, **kw):
                answer = answers[path].pop(0)
                if isinstance(answer, Exception):
                    raise answer
                return answer

            def post(client, path, body=None, **kw):
                posted.append(path)
                return {"AccessToken": "x", "User": {"Name": "dono"}}
            with mock.patch.multiple(jellyfin.Client, get=get, post=post), mock.patch("time.sleep"):
                jellyfin.configure(1, "dono", "senha", "pt-BR", {}, "none", None)
            self.assertEqual(any(p.startswith("/Startup/") for p in posted), not done)
            self.assertEqual((answers["/System/Info/Public"], answers[checked]), ([], []))


class AnimeTest(Case):
    def test_libraries(self):
        base = {"radarr": "/data/movies", "sonarr": "/data/shows", "lidarr": "/data/music"}
        self.assertEqual(libraries(config()), base)
        apart = base | {"sonarr_anime": "/data/animes"}
        self.assertEqual(libraries(config(anime_folder=True)), apart)
        self.assertEqual(libraries(config(services={"sonarr_anime": True})), apart)
        inst = installer.Installer.__new__(installer.Installer)
        self.assertIn("/mnt/d/data/animes", inst.data_dirs(config(anime_folder=True)))
        self.assertNotIn("/mnt/d/data/animes", inst.data_dirs(config()))
        self.assertNotIn("sonarr_anime", compose.build(config(anime_folder=True), "p", {}, {})[0]["services"])

    def test_one_choice_at_a_time(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(system, "SYSTEM_DIRS", []):
            store = Store(d + "/state")
            body = {"paths": {"data": d + "/data", "appdata": d + "/appdata"}, "username": "ana", "password": "x" * 12}
            for given, expected in (({"anime_folder": True}, (True, False)),
                                    ({}, (True, False)),  # uma página antiga não conhece a opção
                                    ({"anime_folder": True, "services": {"sonarr_anime": True}}, (False, True)),
                                    ({"anime_folder": False, "services": {"sonarr_anime": False}}, (False, False))):
                new = settings.apply(store, {**body, **given})
                self.assertEqual((new["anime_folder"], new["services"]["sonarr_anime"]), expected)

    def test_seerr_sends_each_request_to_its_place(self):
        sent = {}

        class Fake:
            def __init__(self, *a, **kw): pass
            def wait(self, path): return {"initialized": True, "mediaServerType": 2}
            def get(self, path): return {"initialized": True} if path.endswith("public") else []
            def post(self, path, body=None): sent.setdefault(path, []).append(body)
        profiles = types.SimpleNamespace(get=lambda path: [{"id": 7, "name": "Full HD (1080p)"}, {"id": 8, "name": "4K (2160p)"}])
        both = {n: ("Full HD (1080p)", "k", "/data/" + f, 1, 2) for n, f in (("sonarr", "shows"), ("sonarr_anime", "animes"))}
        radarr = {"radarr": ("4K (2160p)", "k", "/data/movies", 1, 2)}
        with mock.patch.object(seerr, "Client", Fake), mock.patch.object(seerr, "Arr", lambda *a: profiles):
            for arrs, folder, expected in (
                    ({"sonarr": both["sonarr"]}, None, [("/data/shows", "/data/shows")]),
                    ({"sonarr": both["sonarr"]}, "/data/animes", [("/data/shows", "/data/animes")]),
                    (both, None, [("/data/shows", "/data/shows"), ("/data/animes", "/data/animes")])):
                sent.clear()
                seerr.configure(1, "ana", "x", "pt-BR", radarr | arrs, folder)
                self.assertEqual([(b["activeDirectory"], b["activeAnimeDirectory"]) for b in sent["/settings/sonarr"]], expected)
                self.assertEqual({b["activeProfileId"] for b in sent["/settings/radarr"]}, {8})
                self.assertEqual({b[k] for b in sent["/settings/sonarr"] for k in ("activeProfileId", "activeAnimeProfileId")}, {7})


class ComposeTest(Case):
    def test_vpn_only_wraps_download_side(self):
        data, env = compose.build(config(vpn={"enabled": True, "forwarded_port": 40000}), "p",
                                  {"WIREGUARD_PRIVATE_KEY": KEY}, {"sonarr": "a" * 32})
        s = data["services"]
        inside = {n for n, x in s.items() if x.get("network_mode") == "service:gluetun"}
        self.assertEqual(inside, {"deluge", "prowlarr", "flaresolverr"})
        self.assertFalse(any("ports" in s[n] for n in inside))
        self.assertIn("FIREWALL_VPN_INPUT_PORTS=40000", s["gluetun"]["environment"])
        self.assertNotIn(KEY, compose.render(data, env)[0])  # segredo só no .env

    def test_without_vpn(self):
        s = compose.build(config(), "p", {}, {})[0]["services"]
        self.assertNotIn("gluetun", s)
        self.assertIn("6881:6881/udp", s["deluge"]["ports"])

    def test_watchtower_is_scoped(self):
        s = compose.build(config(services={"watchtower": True}), "p", {}, {})[0]["services"]
        self.assertIn("WATCHTOWER_SCOPE=homelab-wizard", s["watchtower"]["environment"])
        self.assertTrue(all("com.centurylinklabs.watchtower.scope" in x["labels"] for x in s.values()))

    def test_env_quotes(self):
        text = compose.render({}, {"A": "p$x #y"})[1]
        self.assertIn("A='p$x #y'\n", text)
        self.fails("value_invalid", compose.render, {}, {"A": "x'\nB=1"})

    def test_never_touches_foreign_stack(self):
        with tempfile.TemporaryDirectory() as d:
            data = compose.build(config(), "p", {}, {})
            compose.write(d, *data)
            self.assertEqual(os.stat(d + "/.env").st_mode & 0o777, 0o600)
            stack = pathlib.Path(d, "compose.yaml")
            self.assertEqual(yaml.safe_load(stack.read_text())["name"], "p")
            compose.write(d, *data)  # a nossa pode ser regravada
            stack.write_text("services: {}\n")
            self.fails("stack_foreign", compose.write, d, *data)
            os.rename(d + "/compose.yaml", d + "/docker-compose.yml")
            self.assertFalse(compose.is_ours(d))
            os.unlink(d + "/docker-compose.yml")
            self.assertFalse(compose.is_ours(d))  # sobrou um .env de alguém


class StorageTest(Case):
    def test_paths(self):
        for path, code in [("mnt/x", "path_invalid"), ("/mnt/a b", "path_invalid"), ("/mnt/../etc", "path_invalid"),
                           ("/mnt/$HOME", "path_invalid"), ("/mnt/a:b", "path_invalid"), ("/", "path_system"),
                           ("/etc/x", "path_system"), ("/var/lib/docker", "path_system"), ("/mnt", "path_too_broad")]:
            self.fails(code, system.clean_path, path)
        self.assertEqual(system.clean_path("/mnt/mídias/data/"), "/mnt/mídias/data")
        self.fails("paths_nested", system.check_storage, "/mnt/d/data", "/mnt/d/data/config")

    def test_symlink_to_system_is_refused(self):
        base = os.path.expanduser("~")
        with tempfile.TemporaryDirectory(dir=base) as d:
            os.symlink("/etc", d + "/link")
            self.fails("path_system", system.clean_path, d + "/link/x")

    def test_disks(self):
        def dev(name, kind="part", fs="ext4", mounts=(None,), **kw):
            return {"name": name, "path": "/dev/" + name, "size": 2 * 10**12, "type": kind, "fstype": fs, "label": None,
                    "uuid": "u-" + name, "mountpoints": list(mounts), "model": None, "ro": False, "rm": False,
                    "fsavail": 1, **kw}
        d = system.parse_disks({"blockdevices": [
            dev("sda", "disk", None, children=[dev("sda1", mounts=["/boot/efi"]), dev("sda2", mounts=["/"]),
                                               dev("sda3", fs="swap", mounts=["[SWAP]"])]),
            dev("sdb", "disk", None, children=[dev("sdb1", fs="ntfs"), dev("sdb2", fs="LVM2_member")]),
            dev("sdc", "disk", None), dev("loop0", "loop", mounts=["/mnt/img"])]})
        self.assertEqual([x["mountpoint"] for x in d["mounted"]], ["/"])
        self.assertEqual([(x["path"], x.get("needs_format", False)) for x in d["available"]],
                         [("/dev/sdb1", False), ("/dev/sdc", True)])


class MountTest(Case):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.fstab = self.tmp.name + "/fstab"
        self.original = "UUID=root / ext4 defaults 0 1"  # sem quebra de linha no fim
        with open(self.fstab, "w") as f:
            f.write(self.original)
        disk = {"available": [{"uuid": "abc", "fstype": "ext4"}, {"uuid": "raw", "fstype": None, "needs_format": True}]}
        for p in (mock.patch.object(system, "FSTAB", self.fstab), mock.patch.object(system, "MOUNT_ROOT", self.tmp.name),
                  mock.patch.object(system, "disks", lambda: disk)):
            p.start()
            self.addCleanup(p.stop)
        self.calls = []

    def runner(self, fail=None):
        def run(cmd, **kw):
            self.calls.append(cmd[0])
            if cmd[0] == fail:
                raise WizardError("command_failed", command=cmd[0])
        return run

    def read(self):
        with open(self.fstab) as f:
            return f.read()

    def test_mount_then_fstab(self):
        self.assertEqual(system.mount_disk("abc", "midias", 1000, 1000, self.runner()), self.tmp.name + "/midias")
        self.assertEqual(self.calls, ["mount", "findmnt", "systemctl"])
        self.assertEqual(self.read(), f"{self.original}\nUUID=abc {self.tmp.name}/midias ext4 defaults,nofail 0 2\n")
        self.fails("fstab_conflict", system.mount_disk, "abc", "outro", 1000, 1000, self.runner())

    def test_failure_restores_everything(self):
        for step in ("mount", "findmnt"):
            self.calls = []
            self.fails("command_failed", system.mount_disk, "abc", "midias", 1000, 1000, self.runner(step))
            self.assertEqual(self.read(), self.original)
            self.assertFalse(os.path.exists(self.tmp.name + "/midias"))
            self.assertEqual("umount" in self.calls, step == "findmnt")

    def test_docker_waits_for_the_disk(self):
        order, paths = self.tmp.name + "/docker.service.d/ordem.conf", ["/mnt/hd/data", "/opt/appdata"]
        found = [{"unit": "mnt-hd.mount", "folder": "/mnt/hd", "device": "/dev/x", "mounted": True}]
        with mock.patch.object(system, "DOCKER_ORDER", order), mock.patch.object(system, "run", self.runner()), \
                mock.patch.object(system, "mounts", lambda p: found if p.startswith("/mnt/hd") else []), \
                mock.patch.object(system.os, "geteuid", lambda: 0):
            for mounted in (True, True, False):  # repetir não muda nada, e sem o disco ainda é preciso esperar por ele
                found[0]["mounted"] = mounted
                system.docker_waits_for(paths)
                with open(order) as f:
                    self.assertIn("[Unit]\nAfter=mnt-hd.mount\n", f.read())
            self.assertEqual(self.calls, ["systemctl"])
            for _ in range(2):  # as mídias foram para o disco do sistema
                system.docker_waits_for(paths[1:])
                self.assertFalse(os.path.exists(order))
            self.assertEqual(self.calls, ["systemctl"] * 2)

    def test_refusals(self):
        self.fails("disk_unavailable", system.mount_disk, "raw", "x", 1, 1, self.runner())
        self.fails("mount_name_invalid", system.mount_disk, "abc", "../etc", 1, 1, self.runner())
        os.makedirs(self.tmp.name + "/cheia/x")
        self.fails("mount_target_busy", system.mount_disk, "abc", "cheia", 1, 1, self.runner())
        self.assertEqual(self.calls, [])


class GpuTest(Case):
    def test_lspci(self):
        found = system.parse_lspci(
            "00:02.0 VGA compatible controller [0300]: Intel Corporation UHD Graphics 630 [8086:3e92]\n"
            "01:00.0 3D controller [0302]: NVIDIA Corporation GP107M [GeForce GTX 1050 Mobile] [10de:1c8d] (rev a1)\n"
            "02:00.0 Ethernet controller [0200]: Intel Corporation I211 [8086:1539]\n"
            "03:00.0 VGA compatible controller [0300]: ASPEED Technology, Inc. AST2500 [1a03:2000]\n")
        self.assertEqual([g["vendor"] for g in found], ["intel", "nvidia"])
        self.assertIn("GTX 1050", found[1]["name"])

    def test_a_broken_card_may_never_answer(self):
        with mock.patch.object(system.shutil, "which", return_value="/usr/bin/nvidia-smi"):
            for answer, ready in ((types.SimpleNamespace(returncode=0), True), (types.SimpleNamespace(returncode=18), False),
                                  (WizardError("command_timeout", 500, command="nvidia-smi"), False)):
                with mock.patch.object(system, "run", side_effect=[answer]):
                    self.assertEqual(system.nvidia_driver_ready(), ready)

    def test_driver_updated_while_the_server_is_on(self):
        with tempfile.TemporaryDirectory() as d:
            loaded, uptime, link = pathlib.Path(d, "version"), pathlib.Path(d, "uptime"), pathlib.Path(d, "x86_64-linux-gnu/libnvidia-ml.so.1")
            link.parent.mkdir()

            def install(version):
                link.unlink(missing_ok=True)
                link.symlink_to(f"libnvidia-ml.so.{version}")
                link.with_name(f"libnvidia-ml.so.{version}").touch()
            with mock.patch.multiple(system, NVIDIA_LOADED=str(loaded), NVIDIA_LIBRARIES=d + "/*/libnvidia-ml.so.1", UPTIME=str(uptime)):
                uptime.write_text("86400.52 1000.10\n")
                self.assertFalse(system.nvidia_outdated())  # nenhum driver em uso
                loaded.write_text("580.196.07\n")
                self.assertFalse(system.nvidia_outdated())  # nem instalado
                install("580.196.07")
                self.assertFalse(system.nvidia_outdated())
                install("580.196.11")
                self.assertTrue(system.nvidia_outdated())
                uptime.write_text("0.00 0.00\n")  # acabou de reiniciar, e nada mudou: insistir não adianta
                with mock.patch.object(system.time, "time", return_value=system.time.time() + 5):
                    self.assertFalse(system.nvidia_outdated())
                uptime.write_text("86400.52 1000.10\n")
                link.with_name("libnvidia-ml.so.580.196.11").unlink()  # no meio da troca
                self.assertFalse(system.nvidia_outdated())


class PortsTest(Case):
    def test_conflicts_and_suggestions(self):
        with mock.patch.object(system, "port_free", lambda p: p != 8989):
            c = config(ports={"radarr": 8096, "jellyfin": 8096, "deluge": 7575})
            problems = settings.check_ports(c, 7575)
            self.assertEqual(problems["sonarr"], "port_busy")
            self.assertEqual(problems["deluge"], "port_repeated")
            fixed = merge(c, {"ports": settings.suggest_ports(c, problems, 7575)})
            self.assertEqual(settings.check_ports(fixed, 7575), {})
            self.assertNotIn("sonarr", settings.check_ports(c, 7575, owned={8989}))


class InstallerTest(Case):
    def make(self, d):
        store = Store(d + "/state")
        opt = types.SimpleNamespace(stack_dir=d + "/stack", project="p", port=7575)
        return store, installer.Installer(store, opt)

    def test_secrets_never_reach_the_log(self):
        with tempfile.TemporaryDirectory() as d:
            store, inst = self.make(d)
            store.set_secrets(app_password="segredo-da-ana", old_passwords=["segredo-antigo"], vpn_env={"WIREGUARD_PRIVATE_KEY": KEY})
            inst.log(f"erro segredo-da-ana segredo-antigo {KEY} {store.secret('api_keys')['sonarr']}")
            self.assertEqual(inst.snapshot()["log"][0][1], "erro ******** ******** ******** ********")

    def test_every_mounted_folder_is_created(self):
        """O Docker não cria nenhuma: com um disco fora do lugar, ela nasceria no do sistema."""
        for vpn in (True, False):
            with tempfile.TemporaryDirectory() as d, mock.patch.object(system, "docker_waits_for"):
                _, inst = self.make(d)
                places = {"data": d + "/data", "appdata": d + "/appdata"}
                c = config(paths=places, vpn={"enabled": vpn}, services={"sonarr_anime": True, "watchtower": True})
                with mock.patch.object(system, "writable_by", return_value=True):
                    inst.step_folders(c)
                services = inst.build(c)[0]["services"]
                folders = [v for s in services.values() for v in s.get("volumes", []) if "_DIR}" in str(v)]
                self.assertEqual({v["bind"]["create_host_path"] for v in folders}, {False})
                sources = {v["source"].replace("${DATA_DIR}", places["data"]).replace("${APPDATA_DIR}", places["appdata"]) for v in folders}
                self.assertEqual((places["appdata"] + "/gluetun" in sources, [s for s in sources if not os.path.isdir(s)]), (vpn, []))

    def test_failure_is_reported_and_retry_starts_over(self):
        with tempfile.TemporaryDirectory() as d:
            store, inst = self.make(d)
            store.set_config(config())
            store.set_secret("app_password", "uma senha longa")
            with mock.patch.object(inst, "step_check", side_effect=WizardError("port_busy", port=1)):
                inst.start()
                inst.thread.join(5)
            self.assertEqual((store.phase, inst.error["error"]), ("failed", "port_busy"))
            names = [n for n in dir(inst) if n.startswith("step_")]
            with mock.patch.multiple(inst, **{n: mock.Mock(return_value=None) for n in names}):
                inst.start()
                inst.thread.join(5)
                self.assertEqual(store.phase, "done")
                self.assertIsNone(store.secret("app_password"))
                self.assertIsNotNone(store.applied)
                # Só a senha diferente muda o hash: é por ele que um backup diz se a senha era outra.
                hashes = [store.secret("password_hash")]
                for password in ("uma senha longa", "outra senha longa"):
                    store.set_secret("app_password", password)
                    inst.start()
                    inst.thread.join(5)
                    hashes.append(store.secret("password_hash"))
                self.assertEqual((hashes[0] == hashes[1], hashes[1] == hashes[2]), (True, False))

    def test_update_failure_keeps_panel(self):
        with tempfile.TemporaryDirectory() as d:
            store, inst = self.make(d)
            c = config(paths={"data": d, "appdata": d})
            store.set_phase("done", applied=c)
            with mock.patch.object(inst, "stream", side_effect=WizardError("command_failed", command="docker")), \
                    mock.patch.object(inst, "running_images", return_value={}), mock.patch.object(installer, "PULL_WAITS", ()), \
                    mock.patch.object(inst, "strangers", list):
                inst.start_update(c)
                inst.thread.join(5)
            self.assertEqual((store.phase, inst.error["error"]), ("done", "command_failed"))

    def test_reboot_is_detected(self):
        with tempfile.TemporaryDirectory() as d:
            store, inst = self.make(d)
            store.set_phase("reboot", boot_id=installer.boot_id())
            self.assertEqual(self.make(d)[0].phase, "reboot")
            store.set_phase("reboot", boot_id="outro")
            self.assertEqual(self.make(d)[0].phase, "resume")
            store.set_phase("installing")
            self.assertEqual(self.make(d)[0].phase, "failed")


class BackupTest(Case):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root, self.appdata = tmp.name + "/backups", pathlib.Path(tmp.name, "appdata")
        self.put("sonarr/sonarr.db", "antes")
        self.put("sonarr/logs/sonarr.txt", "x" * 5000)
        self.put("sonarr/logs.db", "fica")
        self.put("jellyfin/data/data/jellyfin.db", "antes")
        self.put("jellyfin/data/metadata/capa.jpg", "x" * 5000)
        p = mock.patch.object(backup, "MARGIN", 0)
        p.start()
        self.addCleanup(p.stop)

    def put(self, path, text):
        f = self.appdata / path
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text)

    def files(self):
        return {str(f.relative_to(self.appdata)): f.read_text()[:9] for f in self.appdata.rglob("*") if f.is_file()}

    def save(self, stamp="20260101-000000"):
        with mock.patch.object(backup.time, "strftime", return_value=stamp):
            return backup.save(self.root, str(self.appdata), ["sonarr", "jellyfin"], {"changed": ["sonarr"]})

    def test_what_goes_in(self):
        with tarfile.open(f"{self.root}/{self.save()}/appdata.tar.gz") as tar:
            names = {m.name for m in tar if m.isfile()}
        self.assertEqual(names, {"sonarr/sonarr.db", "sonarr/logs.db", "jellyfin/data/data/jellyfin.db"})
        self.assertEqual(backup.measure(str(self.appdata), ["sonarr", "jellyfin"]), 14)
        self.assertEqual([oct(p.stat().st_mode & 0o777) for p in sorted(pathlib.Path(self.root).rglob("*"))],
                         ["0o700", "0o600", "0o600"])

    def test_restore(self):
        saved = self.save()
        self.put("sonarr/sonarr.db", "depois")
        self.put("sonarr/sonarr.db-wal", "da versão nova")  # sobra que corromperia o banco antigo
        self.put("sonarr/logs/novo.txt", "registro")
        self.put("radarr/radarr.db", "outro serviço")
        for _ in range(2):  # repetir depois de uma interrupção dá no mesmo
            backup.restore(self.root, str(self.appdata), saved)
            files = self.files()
            self.assertEqual(files["sonarr/sonarr.db"], "antes")
            self.assertNotIn("sonarr/sonarr.db-wal", files)
            self.assertTrue({"sonarr/logs/novo.txt", "jellyfin/data/metadata/capa.jpg", "radarr/radarr.db"} <= set(files))
            self.assertFalse((self.appdata / backup.STAGE).exists())

    def test_damaged_archive_changes_nothing(self):
        saved = self.save()
        archive = pathlib.Path(self.root, saved, "appdata.tar.gz")
        archive.write_bytes(archive.read_bytes()[:60])
        self.put("sonarr/sonarr.db", "depois")
        before = self.files()
        self.fails("command_failed", backup.restore, self.root, str(self.appdata), saved)
        self.assertEqual(self.files(), before)

    def test_only_complete_and_recent_ones_stay(self):
        ids = [self.save(f"2026010{n}-000000") for n in (1, 2, 3)]
        os.mkdir(self.root + "/20260109-000000.partial")
        self.assertEqual([b["id"] for b in backup.listing(self.root)], ids[::-1])
        self.assertEqual(backup.prune(self.root), ids[:1])
        self.save("20260104-000000")
        self.assertEqual(sorted(os.listdir(self.root)), [*ids[1:], "20260104-000000"])

    def test_refusals(self):
        for bad in ("../../etc", "20260101-000000/..", None, "20250101-000000"):
            self.fails("backup_unknown", backup.load, self.root, bad)
        self.fails("backup_no_space", backup.require_space, str(self.appdata), 10**18)


class UpdateTest(Case):
    """Etapas da atualização com um Docker de mentira: {nome da imagem: id}."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.opt = types.SimpleNamespace(stack_dir=tmp.name + "/stack", project="p", port=7575)
        self.store = Store(tmp.name + "/state")
        appdata = pathlib.Path(tmp.name, "appdata")
        (appdata / "sonarr").mkdir(parents=True)
        (appdata / "sonarr/sonarr.db").write_text("antes")
        self.db = appdata / "sonarr/sonarr.db"
        self.store.set_phase("done", applied=config(paths={"data": tmp.name, "appdata": str(appdata)}))
        self.local = {"sonarr:latest": "velha"}
        self.running, self.commands = {"sonarr": "velha"}, []
        for p in (mock.patch.object(installer, "image_id", lambda ref: self.local.get(ref, ref if ref in ("velha", "nova") else None)),
                  mock.patch.object(backup, "MARGIN", 0), mock.patch.object(system, "docker_waits_for")):
            p.start()
            self.addCleanup(p.stop)

    def make(self):
        inst = installer.Installer.__new__(installer.Installer)
        real_run = system.run

        def stream(cmd, **kw):
            verb = next((c for c in cmd if c in ("pull", "stop", "up", "down")), cmd[1])
            self.commands.append(verb)
            if verb == "pull":
                self.local["sonarr:latest"] = "nova"
            if verb == "up":
                self.running["sonarr"] = self.local["sonarr:latest"]

        def run(cmd, **kw):
            if cmd[0] != "docker":
                return real_run(cmd, **kw)
            out = ""
            if cmd[1] == "tag":
                self.local[cmd[3]] = cmd[2]
            if cmd[1] == "rmi":
                self.commands.append("rmi " + cmd[2])
            if cmd[-1] == "{{len .RepoTags}}":
                out = str(list(self.local.values()).count(cmd[3]))
            return types.SimpleNamespace(stdout=out, stderr="", returncode=0)
        for p in (mock.patch.object(system, "run", run), mock.patch.object(installer, "answers", lambda port: True)):
            p.start()
            self.addCleanup(p.stop)
        inst.stream, inst.held_ports, inst.containers = stream, dict, list
        inst.running_images = lambda: {"sonarr": {"ref": "sonarr:latest", "id": self.running["sonarr"], "digest": None}}
        inst.__init__(self.store, self.opt)
        return inst

    def wait(self, inst):
        inst.thread.join(10)
        return inst.error and inst.error["error"]

    def test_backup_comes_before_the_new_version(self):
        inst = self.make()
        inst.start_update(self.store.applied)
        self.assertIsNone(self.wait(inst))
        self.assertEqual((self.commands, self.running["sonarr"]), (["pull", "stop", "up"], "nova"))
        saved, = backup.listing(inst.backups)
        self.assertEqual((saved["changed"], saved["images"]["sonarr"]["id"]), (["sonarr"], "velha"))
        self.assertIsNone(self.store.get("job"))

        self.db.write_text("depois")
        manifest = pathlib.Path(inst.backups, saved["id"], "manifest.json")
        older = json.loads(manifest.read_text())
        del older["config"]["anime_folder"], older["config"]["series_quality"]  # backup de antes de as opções existirem
        older["config"]["quality"] = "2160p"
        manifest.write_text(json.dumps(older))
        self.store.set_phase("done", applied=merge(self.store.applied, {"services": {"watchtower": True}}))
        alerts.turn_on(self.store)
        inst.start_restore(saved["id"])
        self.assertIsNone(self.wait(inst))
        self.assertTrue(self.store.get("alerts"))  # o celular continua recebendo os avisos
        self.assertEqual((self.db.read_text(), self.running["sonarr"]), ("antes", "velha"))
        self.assertFalse(self.store.applied["services"]["watchtower"])
        self.assertEqual((self.store.config["anime_folder"], self.store.config["series_quality"]), (False, "2160p"))
        self.assertIn("rmi nova", self.commands)  # a versão desfeita não fica ocupando disco

        self.commands.clear()
        self.local["outra-stack:latest"] = "nova"
        with mock.patch.object(backup.time, "strftime", return_value="20990101-000000"):
            inst.start_update(self.store.applied)
            self.assertIsNone(self.wait(inst))
        inst.start_restore("20990101-000000")
        self.assertIsNone(self.wait(inst))
        self.assertNotIn("rmi nova", self.commands)  # tem outro nome: pode ser de outra pessoa

    def test_nothing_new_stops_nothing(self):
        inst = self.make()
        inst.stream, real = lambda cmd, **kw: None if "pull" in cmd else real(cmd, **kw), inst.stream
        inst.start_update(self.store.applied)
        self.assertIsNone(self.wait(inst))
        self.assertEqual((self.commands, backup.listing(inst.backups)), (["up"], []))

    def test_failed_backup_cancels_the_update(self):
        inst = self.make()
        with mock.patch.object(backup, "save", side_effect=OSError("disco com defeito")):
            inst.start_update(self.store.applied)
            self.assertEqual(self.wait(inst), "unexpected")
        self.assertEqual((self.commands, self.running["sonarr"]), (["pull", "stop", "up"], "velha"))
        self.assertIsNone(self.store.get("job"))

        with mock.patch.object(backup, "require_space", side_effect=WizardError("backup_no_space")):
            inst.start_update(self.store.applied)
            self.assertEqual(self.wait(inst), "backup_no_space")
        self.assertEqual(self.local["sonarr:latest"], "velha")

    def test_another_stack_with_the_same_name(self):
        inst = self.make()
        inst.start_update(self.store.applied)
        self.assertIsNone(self.wait(inst))
        saved, = backup.listing(inst.backups)
        self.commands.clear()
        thread, inst.strangers = inst.thread, lambda: [("vizinho", "p", "/outra", [])]
        self.fails("project_taken", inst.start_update, self.store.applied)
        self.fails("project_taken", inst.start_restore, saved["id"])
        self.assertEqual((self.commands, inst.thread), ([], thread))

    def test_power_loss(self):
        images = {"sonarr": {"ref": "sonarr:latest", "id": "velha", "digest": None}}
        for saved, expected in ((False, "velha"), (True, "nova")):
            self.local["sonarr:latest"] = "nova"
            self.store.set_phase("done", job={"kind": "update", "saved": saved, "images": images})
            inst = self.make()
            inst.guard.look()
            self.assertIsNone(self.wait(inst))
            self.assertEqual(self.running["sonarr"], expected)
            self.assertIsNone(self.store.get("job"))

    def test_going_back_brings_the_password_of_that_time(self):
        self.store.set_secret("password_hash", "o de antes")
        inst = self.make()
        inst.start_update(self.store.applied)
        self.assertIsNone(self.wait(inst))
        saved, = backup.listing(inst.backups)
        self.assertEqual(saved["password_hash"], "o de antes")
        inst.start_restore(saved["id"])
        self.assertIsNone(self.wait(inst))
        self.assertNotIn("note", inst.steps[0])  # a senha não mudou: nada a dizer
        # O Docker recusa uma pasta que não existe, e esta não vai no backup.
        self.assertTrue(os.path.isdir(self.store.applied["paths"]["data"] + "/torrents"))

        # Trocada depois do backup; e a troca ainda parou no meio.
        self.store.set_secrets(password_hash="o de agora", app_password="agora", old_passwords=["antes"])
        inst.start_restore(saved["id"])
        self.assertIsNone(self.wait(inst))
        self.assertEqual((self.store.secret("password_hash"), self.store.secret("app_password"), inst.old_passwords,
                          inst.steps[0]["note"]), ("o de antes", None, [], "old_password"))

    def test_registry_refusal_is_retried(self):
        inst, asked, refuse = self.make(), [], []

        def stream(cmd, **kw):
            names = cmd[cmd.index("pull") + 1:]
            asked.append(names)
            if refuse and set(refuse[0]) & set(names):
                refuse.pop(0)
                raise WizardError("command_failed", 500, detail="error from registry: retry-after: 1ms")
        inst.stream = stream
        for step in (inst.step_pull, inst.step_update_pull):
            asked.clear()
            refuse[:] = [["radarr"]] * 3
            with mock.patch.object(installer, "PULL_WAITS", (0, 0)):
                step(self.store.applied)
                everyone, *again = asked
                self.assertGreater(len(everyone), 5)
                self.assertEqual(sorted(again), sorted([[n] for n in everyone] + [["radarr"]] * 2))  # as outras, uma vez só
                asked.clear()
                refuse[:] = [everyone] * 9  # sem internet, por exemplo
                self.fails("command_failed", step, self.store.applied)
                self.assertEqual(asked, [everyone] + [everyone[:1]] * 3)

    def test_changing_an_option_does_not_update(self):
        inst = self.make()
        self.local["sonarr:latest"] = "nova"  # uma atualização caiu depois de baixar
        with mock.patch.object(inst, "stream"):
            inst.step_pull(self.store.applied)
        self.assertEqual(self.local["sonarr:latest"], "velha")
        with mock.patch.object(installer, "image_id", lambda ref: None if "radarr" in ref else "x"), \
                mock.patch.object(inst, "stream") as stream:
            inst.step_pull(self.store.applied)
            self.assertEqual(stream.call_args[0][0][-2:], ["pull", "radarr"])
        with mock.patch.object(installer, "image_id", lambda ref: "x"), mock.patch.object(inst, "stream") as stream:
            inst.step_pull(self.store.applied)
            stream.assert_not_called()


class NeighboursTest(Case):
    """O que mais roda no servidor, e que a ferramenta não pode tocar."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = os.path.realpath(tmp.name)
        self.stack, self.appdata = self.tmp + "/stack", self.tmp + "/appdata"
        os.symlink(self.tmp, self.tmp + "/atalho")
        self.store = Store(self.tmp + "/state")
        self.config = config(paths={"data": self.tmp + "/data", "appdata": self.appdata})
        self.inst = installer.Installer(self.store, types.SimpleNamespace(stack_dir=self.stack, project="nova", port=7575))
        self.containers, self.commands = [], []
        for p in (mock.patch.object(system, "run", self.docker), mock.patch.object(settings, "check_ports", return_value={}),
                  mock.patch.object(system, "check_storage")):
            p.start()
            self.addCleanup(p.stop)

    def docker(self, cmd, check=True, **kw):
        self.commands.append(cmd)
        out = ""
        if cmd[:2] == ["docker", "ps"]:
            out = "".join(c["Id"] + "\n" for c in self.containers if c["on"] or "a" in cmd[2])
        elif cmd[:3] == ["docker", "container", "inspect"]:
            found = [c for c in self.containers if c["Id"] in cmd[3:] and c["Id"] != "saiu"]
            if check and len(found) < len(cmd[3:]):
                raise WizardError("command_failed")
            out = json.dumps(found)
        return types.SimpleNamespace(stdout=out)

    def container(self, name="vizinho", stack=None, folder=None, path=None, kind="bind", write=True, on=True):
        labels = {k: v for k, v in ((installer.PROJECT, stack), (installer.PROJECT + ".working_dir", folder)) if v}
        return {"Id": name, "Name": "/" + name, "on": on, "Config": {"Labels": labels or None},
                "Mounts": [{"Type": kind, "Source": path, "RW": write}] if path else []}

    def refusal(self, call, *args):
        """O erro, se houver. O texto dele precisa usar exatamente o que ele informa."""
        try:
            call(*args)
        except WizardError as e:
            text = json.loads((pathlib.Path(server.WEB) / "i18n/pt-BR.json").read_text())["error." + e.code]
            self.assertEqual(set(re.findall(r"{(\w+)}", text)), set(e.params))
            return e.as_dict()

    def test_an_installed_stack_keeps_its_name(self):
        """Com outro nome, o Compose não reconheceria os containers que já existem."""
        self.assertEqual(self.inst.build(self.config)[0]["name"], "nova")
        for name in ("media-server", "2026", "no"):  # o YAML põe os dois últimos entre aspas
            compose.write(self.stack, *compose.build(self.config, name, {}, self.store.secret("api_keys")))
            cmd = self.inst.compose_cmd("up")
            self.assertEqual((cmd[cmd.index("-p") + 1], self.inst.build(self.config)[0]["name"]), (name, name))
            self.assertIn(f"/{name}-sonarr:", self.inst.backup_tag("sonarr", "1"))
            self.inst.forget_images("1")
            self.assertIn(f"/{name}-*:1", self.commands[-1][-1])
        file = pathlib.Path(self.stack, "compose.yaml")
        for text, name in (("name: antiga  # comentário\n", "antiga"), ("name: antiga\nservices: {", "antiga"), ("services: {}\n", "nova"),
                           ("name:\nservices: {}\n", "nova"), ("x:\n  name: outra\n", "nova"), ("", "nova")):
            file.write_text(compose.MARK + "\n" + text)
            self.assertEqual(self.inst.project, name, text)
        file.write_bytes(b"# configura\xe7\xe3o\nname: antiga\n")  # de outra pessoa, em uma codificação antiga
        self.assertEqual(self.inst.project, "nova")
        self.containers = [self.container(stack="antiga", folder=self.stack, path=self.appdata + "/sonarr")]
        self.assertEqual(self.refusal(self.inst.refuse_if_settings_taken, self.appdata)["error"], "appdata_taken")
        self.store.set_phase("done", applied=self.config)  # nossa, com o começo do arquivo apagado à mão
        self.assertEqual(self.inst.project, "antiga")

    def test_another_stack_with_the_same_name(self):
        ours = self.container("nosso", "nova", self.stack)
        for other, place in ((self.container(), None), (self.container(stack="outra", folder=self.stack), None),
                             (self.container(stack="nova", folder=self.tmp + "/atalho/stack"), None),
                             (self.container(stack="nova", folder="/outra"), "/outra"),
                             (self.container(stack="nova", folder="/outra", on=False), "/outra"), (self.container(stack="nova"), "vizinho")):
            for self.containers in ([other], [ours, other], [ours, self.container("saiu"), other]):
                self.commands.clear()
                refused = {"error": "project_taken", "params": {"name": "nova", "place": place}} if place else None
                self.assertEqual(self.refusal(self.inst.step_check, self.config), refused, other)
                self.assertEqual({c[1] for c in self.commands}, {"info", "ps", "container"})  # só perguntas

    def test_settings_of_another_program(self):
        for path, taken in (("/sonarr", True), ("/jellyfin/config", True), ("/gluetun/", True), ("/../atalho/appdata/radarr", True),
                            ("", False), ("/..", False), ("/sonarr-antigo", False), ("/homepage", False), ("/watchtower", False)):
            path = self.appdata + path
            self.containers = [self.container(path=path)]
            refused = {"error": "appdata_taken", "params": {"container": "vizinho", "path": path}} if taken else None
            for appdata in (self.appdata, self.tmp + "/atalho/appdata"):
                self.config["paths"]["appdata"] = appdata
                self.assertEqual(self.refusal(self.inst.step_check, self.config), refused, path)
        used = self.appdata + "/sonarr"
        for harmless in (self.container(path=used, write=False), self.container(path=used, kind="volume"),
                         self.container(stack="nova", folder=self.stack, path=used)):
            self.containers = [harmless]
            self.assertIsNone(self.refusal(self.inst.step_check, self.config), harmless)
        self.containers = [self.container(stack="media-server", folder=self.stack, path=used)]  # sobrou de quando a pasta era de outra stack
        self.assertEqual(self.refusal(self.inst.step_check, self.config)["error"], "appdata_taken")
        self.store.set_phase("done", applied=self.config)  # a pasta não pode mais mudar
        self.assertIsNone(self.refusal(self.inst.step_check, self.config))

    def test_settings_left_behind(self):
        """Outra stack, já desligada, deixou os ajustes dela na pasta que a pessoa escolheu."""
        self.assertEqual(self.inst.settings_found(self.appdata), [])
        for name in ("sonarr", "seerr", "homepage", "watchtower"):
            os.makedirs(f"{self.appdata}/{name}/dentro")
        os.mkdir(f"{self.appdata}/radarr")  # vazia, como as que uma tentativa anterior cria
        pathlib.Path(self.appdata, "bazarr").touch()
        self.assertEqual(self.inst.settings_found(self.appdata), ["sonarr", "seerr"])
        self.store.set_phase("failed")  # parou antes de criar os nossos
        self.assertEqual(self.inst.settings_found(self.appdata), ["sonarr", "seerr"])
        compose.write(self.stack, *self.inst.build(self.config))
        self.assertEqual(self.inst.settings_found(self.appdata), [])  # agora são os nossos
        self.assertEqual(self.inst.settings_found(self.tmp + "/atalho/appdata"), ["sonarr", "seerr"])
        self.store.set_phase("setup")  # a pessoa apagou o estado da ferramenta: a conta nova precisa ser igual à de antes
        self.assertEqual(self.inst.settings_found(self.appdata), ["sonarr", "seerr"])
        self.store.set_phase("done", applied=self.config)
        self.assertEqual(self.inst.settings_found(self.appdata), [])


class FakeServices:
    """Serviços que guardam a senha como os de verdade; `Client.request` cai aqui."""

    NAMES = [n for n in installer.WITH_PASSWORD if n != "sonarr_anime"]  # os que vêm ligados

    def __init__(self, password):
        self.password = {n: password for n in self.NAMES}
        client = lambda id, kind, name, host: {"id": id, "implementation": kind, "name": name, "fields": [  # noqa: E731
            {"name": "host", "value": host}, {"name": "password", "value": password}]}
        self.clients = {n: [client(1, "Deluge", "Deluge", "gluetun"), client(2, "Deluge", "Outro nome", "deluge"),
                            client(3, "Deluge", "Da casa da praia", "10.0.0.9"), client(4, "QBittorrent", "qBittorrent", "deluge")]
                        for n in ("sonarr", "radarr", "lidarr")} | {"prowlarr": []}
        self.host = {n: {"id": 1, "authenticationMethod": "external", "username": "ana"} for n in self.clients}
        self.tv = True  # a TV está conectada ao Jellyfin
        self.user = "ana"  # None: a configuração inicial do Jellyfin ainda não foi feita
        self.refusal = 401  # como o Jellyfin recusa um login
        self.broken = None

    def request(self, client, method, path, body=None, form=None, timeout=60):
        app = client.app
        if app == self.broken and method in ("POST", "PUT") and "login" not in str(body) and "Authenticate" not in path:
            raise WizardError("app_unreachable", 502, app=app, detail="caiu")
        assert method == "GET" or "/downloadclient/" not in path or path.endswith("?forceSave=true"), path
        return getattr(self, app if app in ("deluge", "jellyfin", "bazarr") else "arr")(app, method, path.split("?")[0], body, form)

    def deluge(self, app, method, path, body, form):
        if path == "/":
            return None
        rpc, given = body["method"], body["params"]
        result = {"web.get_hosts": [["id"]], "web.connected": True, "core.get_enabled_plugins": ["Label"]}.get(rpc)
        if rpc.startswith("auth."):
            result = given[0] == self.password[app]
        if rpc == "auth.change_password" and result:
            self.password[app] = given[1]
        return {"result": result}

    def jellyfin(self, app, method, path, body, form):
        if path == "/Startup/User" and body:
            self.user, self.password[app] = body["Name"], body["Password"]
        if path in ("/Users/AuthenticateByName", "/Users/Password"):
            if (body.get("Pw") or body.get("CurrentPw")) != self.password[app] or body.get("Username", self.user).lower() != self.user.lower():
                raise WizardError("app_rejected", 502, app=app, http=self.refusal)
            if "NewPw" in body:
                self.password[app], self.tv = body["NewPw"], False
        if path == "/Users":
            assert body["Name"].lower() != self.user.lower() and body["Policy"], body  # o de verdade recusa o mesmo nome
            self.user = body["Name"]
        return {"/System/Info/Public": {"StartupWizardCompleted": bool(self.user)}, "/Library/VirtualFolders": [],
                "/System/Configuration/encoding": {}}.get(path, {"AccessToken": "x", "User": {
                    "Id": "7", "Name": self.user, "Configuration": {}, "Policy": {"IsAdministrator": True}}})

    def bazarr(self, app, method, path, body, form):
        if form:
            assert dict(form).keys() == {"settings-auth-username", "settings-auth-password"}, form
            self.password[app] = dict(form)["settings-auth-password"]
        return {}

    def arr(self, app, method, path, body, form):
        if method == "GET":
            return copy.deepcopy({"/downloadclient": self.clients[app], "/config/host": self.host[app]}.get(path))
        if path.startswith("/config/host"):
            assert body["password"] == body["passwordConfirmation"]
            self.host[app], self.password[app] = body, body["password"]
        else:
            self.clients[app] = [body if c["id"] == body["id"] else c for c in self.clients[app]]

    def deluge_password(self, app):
        """A senha que este app usa para entrar em cada cliente de download."""
        return [c["fields"][1]["value"] for c in self.clients[app]]


class ServerCase(Case):
    """O que systemd e Docker fariam: um disco do fstab que some e volta, com os serviços em volta dele."""

    MEDIA = {"deluge", "sonarr", "radarr", "jellyfin", "lidarr", "bazarr"}

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.hd, self.other = tmp.name + "/hd", tmp.name + "/outro"
        os.makedirs(self.hd + "/data")  # sem o disco, a pasta continua lá, vazia
        os.mkdir(self.other)
        self.opt = types.SimpleNamespace(stack_dir=tmp.name + "/stack", project="p", port=7575)
        self.store = Store(tmp.name + "/state")
        self.config = config(paths={"data": self.hd + "/data", "appdata": self.other}, vpn={"enabled": True})
        self.store.set_phase("done", applied=self.config, config=self.config)
        self.plugged, self.mounted, self.opens, self.fstype = 1, True, True, "ext4"
        self.done, self.stuck, self.in_use, self.errors = [], set(), False, {}
        self.up = {n: "running" for n in ["gluetun", *installer.enabled_services(self.config)]}
        for p in (mock.patch.object(system, "run", self.run_command), mock.patch.object(system, "mounts", self.mounts),
                  mock.patch.object(installer, "wait_healthy", lambda container, seconds: self.done.append(f"espera {container()}")),
                  mock.patch.object(system, "device_id", lambda device: self.plugged), mock.patch.object(system, "SYSTEM_DIRS", []),
                  mock.patch.object(installer.Installer, "containers", lambda inst: [
                      {"ID": n, "Service": n, "State": s, "Health": ""} for n, s in self.up.items()]),
                  mock.patch.object(installer.Installer, "compose", self.compose), mock.patch.object(installer.Installer, "strangers", list)):
            p.start()
            self.addCleanup(p.stop)
        launch = mock.patch.object(installer.Installer, "_launch")  # nenhuma operação começa de verdade
        self.launch = launch.start()
        self.addCleanup(launch.stop)
        quiet = contextlib.redirect_stderr(io.StringIO())
        quiet.__enter__()
        self.addCleanup(quiet.__exit__, None, None, None)
        self.turn_on()

    def turn_on(self):
        self.inst = installer.Installer(self.store, self.opt)
        self.look = self.inst.guard.look

    def mounts(self, path):
        disk = {"unit": "hd.mount", "folder": self.hd, "device": "/dev/x", "fstype": self.fstype, "mounted": self.mounted, "stuck": self.in_use}
        return [disk] if path.startswith(self.hd) else []

    def run_command(self, cmd, **kw):
        if cmd[0] == "systemctl":
            self.done.append("mount")
            self.mounted = self.opens
            if not self.opens:
                raise WizardError("command_failed", detail="Job failed. See journalctl -xe")
        elif cmd[0] == "umount":
            self.assertEqual(cmd, ["umount", "--lazy", self.hd])
            self.done.append("umount")
            self.in_use = False
        elif cmd[:2] == ["docker", "start"]:
            self.done.append(["start", *cmd[2:]])
            self.up.update({n: "running" for n in cmd[2:] if n not in self.stuck})
            if self.stuck & set(cmd[2:]):
                raise WizardError("command_failed", detail="port is already allocated")
        elif cmd[:2] == ["docker", "inspect"]:
            return types.SimpleNamespace(stdout=self.errors.get(cmd[-1], "") + "\n", returncode=0)
        return types.SimpleNamespace(stdout="Mounting /mnt/hd...\nmount: /mnt/hd: wrong fs type.\nFailed.\n", returncode=0)

    def compose(self, verb, *args, **kw):
        names = [a for a in args if a in self.up]
        self.done.append([verb, *names])
        self.up.update({n: "exited" for n in names})

    def after(self, looks=1, **changes):
        """O que foi feito em tantas conferências depois que o servidor mudou assim."""
        vars(self).update(changes)
        self.done.clear()
        for _ in range(looks):
            self.look()
        return [d if isinstance(d, str) else (d[0], set(d[1:])) for d in self.done]

    def off(self):
        return {n for n, s in self.up.items() if s != "running"}


class MissingDiskTest(ServerCase):
    def test_comes_and_goes(self):
        self.assertEqual(self.after(3), [])
        self.assertEqual(self.after(3, plugged=None, mounted=False), [("stop", self.MEDIA)])
        self.assertFalse(self.inst.guard.wake.is_set())
        self.assertEqual(self.after(plugged=2), ["mount"])
        self.assertTrue(self.inst.guard.wake.is_set())  # religa sem esperar a próxima conferência
        self.assertEqual(self.after(), [("start", self.MEDIA)])
        self.assertEqual((self.off(), self.store.get("held")), (set(), None))
        # Alguém monta antes de a ferramenta notar.
        self.after(plugged=None, mounted=False)
        self.assertEqual(self.after(2, plugged=3, mounted=True), [("start", self.MEDIA)])

    def test_gone_for_an_instant(self):
        self.after()
        for mounted, expected in ((False, ["mount"]), (True, [])):  # quem estava ligado ainda vê o disco de antes
            self.assertEqual(self.after(2, plugged=self.plugged + 1, mounted=mounted),
                             [("stop", self.MEDIA), *expected, ("start", self.MEDIA)])

    def test_gone_while_in_use(self):
        """Alguém com a pasta aberta, como em um compartilhamento, não deixa o sistema desmontar o disco que saiu."""
        self.after()
        self.assertEqual(self.after(3, plugged=None, mounted=False, in_use=True), [("stop", self.MEDIA), "umount"])
        self.assertEqual(self.states(), ["gone"])
        self.assertEqual(self.after(2, plugged=2), ["mount", ("start", self.MEDIA)])

    def test_unmounted_on_purpose(self):
        self.after()
        self.assertEqual(self.after(3, mounted=False), [("stop", self.MEDIA)])
        self.assertEqual(self.states(), ["unmounted"])
        self.inst.guard.retry(self.config)
        self.assertTrue(self.mounted and self.inst.guard.wake.is_set())
        self.assertEqual(self.after(2), [("start", self.MEDIA)])

    def states(self):
        return [m["state"] for m in self.inst.guard.describe(self.inst.guard.missing(self.config))]

    def test_does_not_open(self):
        self.assertEqual(self.after(3, mounted=False, opens=False), [("stop", self.MEDIA), "mount"])
        for fstype, repair in (("ext4", "sudo fsck -y /dev/x"), ("ntfs3", "sudo ntfsfix -d /dev/x"), ("btrfs", None)):
            self.fstype = fstype
            found, = self.inst.guard.describe(self.inst.guard.missing(self.config))
            self.assertEqual((found["state"], found["detail"], found["disk"], found["repair"]),
                             ("refused", "/mnt/hd: wrong fs type.", self.hd, repair))
        self.fails("disk_refused", self.inst.guard.retry, self.config)
        self.after(plugged=None)
        self.assertEqual(self.states(), ["gone"])
        self.assertEqual(self.after(3, plugged=2, opens=True), ["mount", ("start", self.MEDIA)])

    def test_late_disk(self):
        """O sistema desistiu de esperar, os serviços ligaram sem o disco, e ele apareceu antes da ferramenta."""
        self.assertEqual(self.after(2, mounted=False), [("stop", self.MEDIA), "mount", ("start", self.MEDIA)])

    def test_folder_from_the_network(self):
        """Ela não avisa quando volta: depois de uma queda de energia, o outro aparelho pode ligar por último."""
        self.assertEqual(self.after(3, plugged=0, mounted=False, opens=False), [("stop", self.MEDIA), "mount"])
        self.assertEqual(self.states(), ["remote"])
        self.inst.guard.tried -= guard.REMOTE_EVERY
        self.assertEqual(self.after(3), ["mount"])
        self.inst.guard.tried -= guard.REMOTE_EVERY
        self.assertEqual(self.after(3, opens=True), ["mount", ("start", self.MEDIA)])
        self.inst.guard.tried -= guard.REMOTE_EVERY
        self.assertEqual(self.after(3, mounted=False), [("stop", self.MEDIA)])  # agora foi a pessoa que a desmontou
        self.assertEqual(self.states(), ["unmounted"])

    def test_folder_removed(self):
        self.after()
        os.rename(self.hd, self.hd + "-antes")
        self.mounts = lambda path: []
        with mock.patch.object(system, "mounts", self.mounts):
            self.assertEqual(self.after(2), [("stop", self.MEDIA)])
            self.assertEqual(self.states(), ["folder"])
            os.rename(self.hd + "-antes", self.hd)
            self.assertEqual(self.after(2), [("start", self.MEDIA)])

    def test_disk_of_the_settings(self):
        self.config["paths"]["appdata"] = self.hd + "/appdata"
        os.mkdir(self.hd + "/appdata")
        self.store.set_phase("done", applied=self.config)
        self.after()
        self.after(mounted=False, plugged=None)
        self.assertEqual(self.off(), set(self.up))
        self.assertEqual(self.states(), ["gone"])  # é um disco só
        # Os outros usam a rede do gluetun, e só ele a bloqueia enquanto a VPN não conecta.
        self.assertEqual(self.after(2, plugged=2), ["mount", ("start", {"gluetun"}), "espera gluetun", ("start", set(self.up))])
        self.assertEqual(self.off(), set())

    def test_one_service_does_not_come_back(self):
        self.after(mounted=False, plugged=None)
        self.stuck = {"sonarr"}
        self.assertRaises(WizardError, self.after, 2, plugged=2)
        self.assertEqual(self.off(), {"sonarr"})
        self.assertRaises(WizardError, self.after)
        self.assertEqual(self.done, [["start", "sonarr"]])
        self.assertEqual(self.after(2, stuck=set()), [("start", {"sonarr"})])

    def test_server_restarts_while_waiting(self):
        self.after(mounted=False, plugged=None)
        self.turn_on()
        self.up["radarr"] = "running"  # o Docker ou a pessoa o religou
        self.assertEqual(self.after(2), [("stop", {"radarr"})])
        self.turn_on()
        self.assertEqual(self.after(2, mounted=True, plugged=2), [("start", self.MEDIA)])

    def test_full_system_disk(self):
        with mock.patch.object(state, "write_private", side_effect=OSError(28, "No space left on device")):
            self.assertEqual(self.after(mounted=False, plugged=None), [("stop", self.MEDIA)])
        self.assertEqual(self.after(2, plugged=2), ["mount", ("start", self.MEDIA)])

    def test_nothing_else_can_start(self):
        self.after(mounted=False, plugged=None)
        saved = {"config": config(paths=self.config["paths"]), "id": "1"}
        self.store.set_secret("old_passwords", ["x"])
        with mock.patch.object(backup, "load", return_value=saved):
            for call in (lambda: self.inst.start_update(self.config), lambda: self.inst.start_restore("1"), self.inst.finish_password,
                         lambda: self.inst.start_password(self.config, "a", "b"),
                         lambda: self.inst.step_check(self.config) if not self.store.set_config(self.config) else None):
                with mock.patch.object(settings, "check_ports", return_value={}):
                    self.fails("disk_missing", call)
        self.launch.assert_not_called()

    def test_going_back_keeps_the_new_media_folder(self):
        """O disco da época do backup quebrou, e as mídias já estão em outro."""
        old, new = self.hd + "/data", self.other + "/data"
        os.mkdir(new)
        self.store.set_phase("done", applied=config(paths={"data": new, "appdata": self.other}))
        with mock.patch.object(backup, "load", return_value={"config": self.config, "id": "1"}):
            for mounted, expected in ((False, new), (True, old)):
                self.mounted = mounted
                self.inst.start_restore("1")
                self.assertEqual(self.launch.call_args.args[2]["paths"]["data"], expected)

    def test_folders_changed_halfway(self):
        """O disco quebrou, a pessoa escolheu outra pasta, e a mudança parou depois de ligar os serviços nela."""
        self.after(mounted=False, plugged=None)
        new = config(paths={"data": self.other + "/data", "appdata": self.other}, vpn={"enabled": True}, username="bia")
        os.mkdir(new["paths"]["data"])
        self.store.set_phase("failed", config=new)
        self.assertEqual(self.after(2), [])  # os serviços ainda são os do disco que falta
        with mock.patch.object(self.inst, "stream"):
            self.inst.step_start(new)
        self.assertEqual((self.store.applied["paths"], self.store.applied["username"]), (new["paths"], self.config["username"]))
        self.assertEqual(self.after(2), [("start", self.MEDIA)])
        self.assertIsNone(self.store.get("held"))

    def test_what_was_left_halfway_cannot_go_on(self):
        """Sem o backup, por exemplo, não dá para terminar de voltar a ele; o painel precisa abrir assim mesmo."""
        self.store.set("job", {"kind": "restore", "id": "1"})
        self.turn_on()
        for _ in range(2):
            self.fails("backup_unknown", self.look)

    def test_busy(self):
        self.inst.minding = True
        self.assertEqual(self.after(mounted=False, plugged=None), [])
        self.fails("install_running", self.inst.start)
        self.inst.minding = False
        during = []
        with mock.patch.object(self.inst, "compose", lambda *a, **kw: (during.append(self.inst.busy), self.compose(*a))):
            self.after()
        self.assertEqual((during, self.inst.busy), ([True], False))

    def test_what_was_left_halfway_waits_for_the_disk(self):
        for job, launched in (({"kind": "update", "saved": True, "images": {}}, ["recover", "start", "update_check"]),
                              (None, self.inst.with_password(self.config))):
            self.store.set("job", job)
            self.store.set_secret("old_passwords", None if job else ["x"])
            self.up.update({n: "exited" for n in self.up})
            self.mounted, self.plugged = False, None
            self.launch.reset_mock()
            self.turn_on()
            self.after(2)
            self.launch.assert_not_called()
            self.after(3, mounted=True, plugged=2)
            self.launch.assert_called_once_with(mock.ANY, launched, self.config)
            # Uma atualização pela metade já termina ligando todos.
            self.assertEqual([d[0] for d in self.done], [] if job else ["start"])


class CardTest(ServerCase):
    """O driver da NVIDIA é atualizado com o servidor ligado: o Jellyfin continua no ar, mas não liga até reiniciar."""

    def setUp(self):
        self.outdated, self.answers, self.asked = False, True, 0
        for name, answer in (("nvidia_outdated", lambda: self.outdated), ("nvidia_driver_ready", self.ask)):
            p = mock.patch.object(system, name, answer)
            p.start()
            self.addCleanup(p.stop)
        super().setUp()
        self.config["gpu"] = "nvidia"
        self.store.set_phase("done", applied=self.config)
        self.after()

    def ask(self):
        self.asked += 1
        return self.answers and not self.outdated

    def test_what_keeps_it_from_starting(self):
        card = self.inst.guard.card
        self.assertEqual((card(self.config), self.asked), (None, 1))
        self.assertEqual((card(self.config, off=False), self.asked), (None, 1))  # ligado, não há por que acordar a placa
        self.answers = False
        self.assertEqual((card(self.config), card(self.config, off=False)), ("failed", None))
        self.outdated = True
        self.assertEqual((card(self.config), card(self.config, off=False)), ("reboot", "reboot"))
        self.assertEqual([card({**self.config, "gpu": gpu}) for gpu in ("none", "intel", "amd")], [None] * 3)

    def test_keeps_running(self):
        self.assertEqual(self.after(3, outdated=True), [])
        self.assertEqual((self.off(), self.store.get("held")), (set(), None))

    def test_disk_comes_back_first(self):
        self.after(plugged=None, mounted=False, outdated=True)
        self.assertEqual(self.after(2, plugged=2), ["mount", ("start", self.MEDIA - {"jellyfin"})])
        self.assertEqual((self.off(), self.store.get("held")), ({"jellyfin"}, ["jellyfin"]))
        with mock.patch.object(installer.Installer, "containers", side_effect=AssertionError("pergunta ao Docker sem precisar")), \
                mock.patch.object(self.store, "set", side_effect=AssertionError("grava sem nada mudar")):
            self.assertEqual(self.after(3), [])
        self.turn_on()  # o servidor reiniciou
        self.assertEqual(self.after(2, outdated=False), [("start", {"jellyfin"})])
        self.assertEqual((self.off(), self.store.get("held")), (set(), None))

    def test_comes_back_after_the_restart(self):
        for state, error, expected in (("running", "", []), ("created", "nvidia-container-cli: mismatch", [("start", {"jellyfin"})]),
                                       ("exited", "OCI runtime create failed", [("start", {"jellyfin"})]),
                                       ("exited", "", [])):  # foi a pessoa que o parou
            self.up["jellyfin"], self.errors = state, {"jellyfin": error}
            self.turn_on()
            self.assertEqual(self.after(3), expected, state)

        self.up["jellyfin"], self.errors = "exited", {"jellyfin": "OCI runtime create failed"}
        self.turn_on()
        self.assertEqual(self.after(3, answers=False), [])  # a placa não voltou: o painel explica
        self.turn_on()
        self.stuck = {"jellyfin"}  # não liga por outro motivo: uma tentativa basta, e o resto continua
        self.store.set_secret("old_passwords", ["x"])
        run = lambda cmd, check=True, **kw: self.run_command(cmd) if check or cmd[1] != "start" else self.done.append(["start", *cmd[2:]])  # noqa: E731
        with mock.patch.object(system, "run", run):
            self.assertEqual(self.after(3, answers=True), [("start", {"jellyfin"})])
        self.launch.assert_called_once()

        self.config["gpu"] = "none"
        self.store.set_phase("done", applied=self.config)
        self.store.set_secret("old_passwords", None)
        self.turn_on()
        with mock.patch.object(installer.Installer, "containers", side_effect=AssertionError("só interessa a quem usa a placa")):
            self.assertEqual(self.after(2), [])

    def test_nothing_stops_what_would_not_come_back(self):
        saved = {"config": self.config, "id": "1"}
        with mock.patch.object(backup, "load", return_value=saved):
            for self.outdated, self.answers, code in ((True, True, "gpu_outdated"), (False, False, "gpu_silent")):
                self.fails(code, self.inst.start_update, self.config)
                self.fails(code, self.inst.start_restore, "1")
                self.launch.assert_not_called()
            # A volta que já tinha começado deixou tudo parado: os outros serviços podem ligar.
            self.store.set("job", {"kind": "restore", "id": "1"})
            self.turn_on()
            self.look()
            self.assertEqual(self.launch.call_args.args[1][0], "restore")
            # Quem foi para o processador não depende mais da placa.
            self.store.set("job", None)
            self.inst.start_update({**self.config, "gpu": "none"})

    def test_changing_the_configuration(self):
        """A etapa da placa: instala o driver, se faltar, e pede um reinício. Se ele não bastar, desiste."""
        def step(**changes):
            vars(self).update(changes)
            with mock.patch.object(installer.shutil, "which", return_value="/usr/bin/nvidia-ctk"), \
                    mock.patch.object(system, "nvidia_runtime_ready", return_value=True), mock.patch.object(self.inst, "stream") as stream:
                try:
                    self.inst.step_gpu(self.config)
                    got = "pronta"
                except (installer.RebootRequired, WizardError) as e:
                    got = getattr(e, "code", "reiniciar")
            return got, [c.args[0][:2] for c in stream.call_args_list]
        driver = [["apt-get", "update"], ["apt-get", "install"], ["ubuntu-drivers", "install"]]
        self.assertEqual(step(), ("pronta", []))
        self.assertEqual(step(answers=False), ("reiniciar", driver))
        self.assertEqual(step(), ("gpu_driver_failed", driver))
        self.assertEqual(step(outdated=True), ("reiniciar", []))  # o Ubuntu trocou o driver de novo depois do reinício

    def test_the_others_start_without_it(self):
        """O Compose desiste de todos quando um não liga, como quando o driver muda no meio de uma atualização."""
        def up(vpn, **changes):
            vars(self).update(changes)
            started = []
            run = lambda cmd, **kw: started.append(cmd[cmd.index("--no-deps") + 1:])  # noqa: E731
            with mock.patch.object(self.inst, "stream", side_effect=WizardError("command_failed")), mock.patch.object(system, "run", run), \
                    mock.patch.object(installer, "wait_healthy", return_value=self.tunnel), \
                    mock.patch.object(self.inst, "vpn_problem", return_value=WizardError("vpn_failed")):
                with self.assertRaises(WizardError) as e:
                    self.inst.step_start({**self.config, "vpn": {**self.config["vpn"], "enabled": vpn}})
            return e.exception.code, started
        each = [[name] for name in installer.enabled_services(self.config)]
        vpn_first = [["gluetun"], *each]  # interrompido também, e sem ele os que usam a rede dele não ligam
        self.tunnel = "starting"
        self.assertEqual(up(False), ("command_failed", []))
        self.assertEqual(up(False, outdated=True), ("gpu_outdated", each))
        self.assertEqual(up(True), ("gpu_outdated", vpn_first))
        self.assertEqual(up(True, outdated=False, answers=False), ("gpu_silent", vpn_first))
        self.assertEqual(up(True, answers=True), ("vpn_failed", vpn_first))
        self.assertEqual(up(True, tunnel="healthy"), ("command_failed", vpn_first))


class MountsTest(Case):
    """Respostas reais do systemctl e do journalctl."""

    def test_why_it_does_not_open(self):
        for lines, reason in (
                (("Mounting mnt-filmes.mount - /mnt/filmes...", "mount: /mnt/filmes: unknown filesystem type 'ntfs3'.",
                  "       dmesg(1) may have more information after failed mount system call."), "/mnt/filmes: unknown filesystem type 'ntfs3'."),
                (("filmes contains a file system with errors, check forced.", "filmes: UNEXPECTED INCONSISTENCY; RUN fsck MANUALLY.",
                  "mnt-filmes.mount: Job mnt-filmes.mount/start failed with result 'dependency'."), "UNEXPECTED INCONSISTENCY; RUN fsck MANUALLY."),
                (("mount.nfs: Connection refused", "mnt-nas.mount: Failed with result 'exit-code'."), "Connection refused"),
                (("Mounting mnt-filmes.mount...", "Timed out waiting for device."), "Timed out waiting for device."), ((), "systemctl start")):
            with mock.patch.object(system, "run", return_value=types.SimpleNamespace(stdout="\n".join(lines))):
                self.assertEqual(guard.mount_error("/mnt/filmes", 0), reason)

    def ask(self, answer, path="/mnt/filmes/data"):
        with mock.patch.object(system, "run", return_value=types.SimpleNamespace(stdout=answer)) as run:
            found = system.mounts(path)
        self.assertEqual(run.call_args.args[0][4:], ["/mnt/filmes/data", "/mnt/filmes", "/mnt"])
        return [(m["unit"], m["folder"], m["device"], m["mounted"], m["stuck"]) for m in found]

    def test_states(self):
        none = "Where=\nWhat=\nId=mnt.mount\nLoadState=not-found\nActiveState=inactive\n"
        hd = "Where=/mnt/filmes\nWhat={}\nId=mnt-filmes.mount\nLoadState=loaded\nActiveState={}\nFragmentPath={}\n"
        by_uuid, fstab = "/dev/disk/by-uuid/57bbfc7e", "/run/systemd/generator/mnt-filmes.mount"
        ask = lambda *values: self.ask("\n".join([none, hd.format(*values), none]))  # noqa: E731
        for device, state_now, mounted in (("/dev/null", "active", True), ("nas:/filmes", "active", True),
                                           (by_uuid, "inactive", False), (by_uuid, "failed", False)):
            self.assertEqual(ask(device, state_now, fstab), [("mnt-filmes.mount", "/mnt/filmes", device, mounted, False)])
        # Em uso, um disco que saiu continua montado para o systemd. Se nunca esteve em /dev, é um container LXC.
        for unit_file, stuck in ((fstab, True), ("", False)):  # montado à mão, o sistema não saberia montar de novo
            with mock.patch.object(system, "_seen", set()):
                for plugged, expected in ((None, (True, False)), (7, (True, False)), (None, (False, stuck))):
                    with mock.patch.object(system, "device_id", return_value=plugged):
                        self.assertEqual(ask("/dev/sda1", "active", unit_file)[0][3:], expected)
        self.assertEqual(self.ask(""), [])  # um container, sem systemd ligado
        with mock.patch.object(system, "run", side_effect=WizardError("command_missing")):
            self.assertEqual(system.mounts("/mnt/filmes/data"), [])

    def test_a_folder_is_missing(self):
        with tempfile.TemporaryDirectory() as d:
            disk = {"folder": "/a", "device": "/dev/x", "fstype": "ntfs3", "stuck": False}
            for found, path, expected in (([], d, None), ([], d + "/x", {"path": d + "/x", **dict.fromkeys(disk), "stuck": False}),
                                          ([{**disk, "mounted": True}], d, None), ([{**disk, "mounted": False}], d, {"path": d, **disk})):
                with mock.patch.object(system, "mounts", return_value=found):
                    self.assertEqual(system.missing(path), expected)
            with mock.patch.object(system, "mounts", return_value=[{"mounted": False}]), \
                    mock.patch.object(system, "SYSTEM_DIRS", []):  # uma pasta nova não nasce no disco errado
                self.fails("disk_missing", system.check_storage, d + "/data", d + "/appdata")

    def test_number_of_a_disk(self):
        self.assertEqual(system.device_id("/dev/null"), os.stat("/dev/null").st_ino)
        self.assertIsNone(system.device_id("/dev/disk/by-uuid/não-existe"))
        self.assertEqual(system.device_id("nas:/filmes"), 0)


class PasswordCase(Case):
    OLD, NEW = "senha de antes", "senha 'nova' $ç"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.opt = types.SimpleNamespace(stack_dir=tmp.name + "/stack", project="p", port=7575)
        self.store = Store(tmp.name + "/state")
        self.config = config(paths={"data": tmp.name + "/data", "appdata": tmp.name + "/appdata"})
        for folder in self.config["paths"].values():
            os.mkdir(folder)
        self.store.set_phase("done", applied=self.config, config=self.config)
        self.store.set_secret("password_hash", hash_secret(self.OLD))
        self.silent, self.world = set(), FakeServices(self.OLD)
        ports = {p: n for n, p in self.config["ports"].items()}
        self.sleep, self.sync = mock.Mock(), mock.Mock()
        for p in (mock.patch.object(Client, "request", lambda *a, **kw: self.world.request(*a, **kw)),
                  mock.patch.object(bazarr, "read_key", return_value="k"),
                  mock.patch.object(deluge.time, "sleep", self.sleep), mock.patch.object(system, "run", self.sync),
                  mock.patch.object(system, "mounts", lambda path: []), mock.patch.object(installer.Installer, "strangers", list),
                  mock.patch.object(installer, "answers", lambda port: ports[port] not in self.silent)):
            p.start()
            self.addCleanup(p.stop)
        self.inst = installer.Installer(self.store, self.opt)

    def wait(self):
        self.inst.thread.join(10)
        return self.inst.error and self.inst.error["error"]

    def opens(self, password):
        return check_secret(password, self.store.secret("password_hash"))


class PasswordTest(PasswordCase):
    def change(self, current, new):
        self.inst.start_password(self.config, current, new)
        return self.wait()

    def everywhere(self, password):
        self.assertEqual(set(self.world.password.values()), {password})
        for app in ("sonarr", "radarr", "lidarr"):
            self.assertEqual(self.world.deluge_password(app)[:2], [password] * 2, app)
        self.assertTrue(self.opens(password))
        kept = pathlib.Path(self.store.dir, "secrets.json").read_text()
        self.assertEqual(json.loads(kept).keys(), {"api_keys", "password_hash"})

    def test_every_service_gets_it(self):
        self.store.set_setup_code("código do terminal")
        copies = {"20260101-000000": {"id": "20260101-000000"},  # de antes da 0.8.0
                  "20260202-000000": {"id": "20260202-000000", "password_hash": "outro"}}
        for name, manifest in copies.items():
            pathlib.Path(self.inst.backups, name).mkdir(parents=True)
            pathlib.Path(self.inst.backups, name, "manifest.json").write_text(json.dumps(manifest))
        # Só esquece a antiga com a nova gravada em todos: antes disso, uma queda de energia a traria de volta.
        self.sync.side_effect = lambda *a, **kw: self.assertEqual(
            (set(self.world.password.values()), self.inst.old_passwords), ({self.NEW}, [self.OLD]))
        self.assertIsNone(self.change(self.OLD, self.NEW))
        self.sync.assert_called_once_with(["sync", "-f", self.config["paths"]["appdata"]], timeout=300, check=False)
        self.sleep.assert_called_once_with(deluge.SAVE_SECONDS)
        self.everywhere(self.NEW)
        newest, oldest = backup.listing(self.inst.backups)
        self.assertEqual(newest, copies["20260202-000000"])
        self.assertTrue(check_secret(self.OLD, oldest["password_hash"]))
        self.assertFalse(self.opens(self.OLD))
        self.assertIsNone(self.store.setup_code)
        self.assertEqual([s["id"] for s in self.inst.steps], FakeServices.NAMES)
        self.assertEqual(self.world.deluge_password("sonarr")[2:], [self.OLD] * 2)  # clientes que não são o nosso Deluge
        self.assertEqual(self.world.host["sonarr"]["authenticationMethod"], "external")  # escolha da pessoa no próprio app
        self.world.tv = True
        for name in ("deluge", "jellyfin"):  # repetir não desconecta ninguém de novo
            self.inst.password_change(self.config, name, [self.OLD], self.NEW)()
        self.assertTrue(self.world.tv)

    def test_nothing_changes_unless_all_can(self):
        def untouched(code, **params):
            before = pathlib.Path(self.store.dir, "secrets.json").read_text(), dict(self.world.password)
            with self.assertRaises(WizardError) as e:
                self.change(self.OLD, self.NEW)
            self.assertEqual((e.exception.code, e.exception.params), (code, params))
            self.assertEqual((pathlib.Path(self.store.dir, "secrets.json").read_text(), self.world.password), before)
            self.assertIsNone(self.inst.thread)
        self.silent = {"lidarr", "jellyfin"}
        untouched("password_not_ready", services="lidarr jellyfin")
        self.silent = set()
        for name in ("deluge", "jellyfin"):
            self.world.password[name] = "trocada direto nele"
            untouched("password_unknown", app=name)
            if name == "jellyfin":  # um erro dele não é uma senha errada
                self.world.refusal = 500
                untouched("app_rejected", app=name, http="500")
                self.world.refusal = 401
            self.world.password[name] = self.OLD
        with mock.patch.object(state, "write_private", side_effect=OSError(28, "No space left on device")):
            self.assertRaises(OSError, self.change, self.OLD, self.NEW)
        self.assertTrue(self.opens(self.OLD))
        self.assertFalse(self.inst.old_passwords)
        for name in ("deluge", "jellyfin"):  # trocada antes, para a mesma que ela escolheu agora
            self.world.password[name] = self.NEW
        self.assertIsNone(self.change(self.OLD, self.NEW))
        self.everywhere(self.NEW)

    def test_stops_in_the_middle(self):
        for finish in ("de novo", "reinício", "outra senha", "mudar configuração"):
            with self.subTest(finish):
                self.setUp()
                self.world.broken = "radarr"
                self.assertEqual(self.change(self.OLD, self.NEW), "app_unreachable")
                self.assertEqual({self.world.password[n] for n in ("deluge", "sonarr")}, {self.NEW})
                self.assertEqual({self.world.password[n] for n in ("radarr", "lidarr", "bazarr", "jellyfin")}, {self.OLD})
                self.assertTrue(self.opens(self.NEW))
                self.fails("password_pending", self.inst.start_update, self.config)
                self.world.broken = None
                if finish == "de novo":
                    self.inst.finish_password()
                elif finish == "reinício":
                    self.inst = installer.Installer(self.store, self.opt)
                    self.inst.guard.look()
                elif finish == "outra senha":
                    self.assertIsNone(self.change(self.NEW, "uma terceira"))
                    self.everywhere("uma terceira")
                    continue
                else:
                    # O Deluge e o Jellyfin só se deixam reconfigurar por quem sabe a senha que eles têm.
                    self.world.password["deluge"] = self.OLD
                    self.store.set_secret("app_password", self.NEW)
                    self.inst.step_deluge(self.config)
                    self.inst.step_jellyfin(self.config)
                    self.assertEqual({self.world.password[n] for n in ("deluge", "jellyfin")}, {self.NEW})
                    names = [n for n in dir(self.inst) if n.startswith("step_")]
                    with mock.patch.multiple(self.inst, **{n: mock.Mock(return_value=None) for n in names}):
                        self.inst.start()
                        self.assertIsNone(self.wait())
                    self.assertFalse(self.inst.old_passwords)
                    continue
                self.assertIsNone(self.wait())
                self.everywhere(self.NEW)
                thread = self.inst.thread
                self.inst.finish_password()  # em outra aba, por exemplo: não há mais o que terminar
                self.assertIs(self.inst.thread, thread)

    def test_order(self):
        """O Sonarr só aceita um Deluge em que consegue entrar, e o Prowlarr, um Sonarr que responde."""
        steps = self.inst.plan(self.config)
        for first, then in (("deluge", "sonarr"), ("lidarr", "prowlarr"), ("jellyfin", "seerr")):
            self.assertLess(steps.index(first), steps.index(then))

    def test_failed_settings_change_goes_on_with_the_new_one(self):
        self.store.set_secret("app_password", self.OLD)
        self.store.set_phase("failed")
        self.assertIsNone(self.change(self.OLD, self.NEW))
        self.assertEqual((self.store.phase, self.store.secret("app_password")), ("failed", self.NEW))
        self.assertFalse(self.inst.old_passwords)


class FirstAccountTest(PasswordCase):
    """Até a primeira instalação terminar, a conta pode mudar, e alguns serviços já podem ter a de antes."""

    def setUp(self):
        super().setUp()
        self.store.set_phase("setup", applied=None, config=merge(DEFAULT_CONFIG, {}))
        self.store.set_secret("password_hash", None)
        self.world.password.update(deluge=deluge.DEFAULT_PASSWORD, jellyfin="")
        self.world.user = None
        p = mock.patch.multiple(system, check_storage=mock.Mock(), SYSTEM_DIRS=[])
        p.start()
        self.addCleanup(p.stop)

    def answer(self, username=None, password=None):
        settings.apply(self.store, {"paths": self.config["paths"], "username": username, "password": password})

    def install(self, stop=None):
        """Só o Deluge e o Jellyfin são configurados de fato. `stop`: a etapa que falha."""
        names = [n for n in dir(self.inst) if n.startswith("step_") and n not in ("step_deluge", "step_jellyfin")]
        others = {n: mock.Mock(return_value=None) for n in names}
        if stop:
            others["step_" + stop] = mock.Mock(side_effect=WizardError("app_timeout", app=stop))
        with mock.patch.multiple(self.inst, **others):
            self.inst.start()
            return self.wait()

    def remembered(self):
        return self.store.secret("old_usernames"), self.store.secret("old_passwords")

    def test_the_last_one_counts(self):
        self.answer("ana", "digitada errado")
        self.answer("ana", "a primeira senha")
        self.assertEqual(self.remembered(), (None, None))  # nenhum serviço existe ainda
        self.assertEqual(self.install(stop="arr"), "app_timeout")
        self.assertEqual((self.world.password["deluge"], self.world.user), ("a primeira senha", None))
        self.answer("ana", "a segunda senha")
        self.assertEqual(self.install(stop="seerr"), "app_timeout")
        self.assertEqual((self.world.password["deluge"], self.world.password["jellyfin"], self.world.user), ("a segunda senha",) * 2 + ("ana",))
        self.sync.assert_not_called()
        self.answer("bia", "a terceira senha")
        self.assertEqual(self.remembered(), (["ana"], ["a segunda senha", "a primeira senha"]))
        self.inst = installer.Installer(self.store, self.opt)  # o servidor pode ter reiniciado
        self.inst.log("a primeira senha, a segunda senha")
        self.assertEqual(self.inst.snapshot()["log"][0][1], "********, ********")
        self.assertIsNone(self.install())
        self.sync.assert_called_once_with(["sync", "-f", self.config["paths"]["appdata"]], timeout=300, check=False)
        self.assertEqual((self.world.password["deluge"], self.world.password["jellyfin"], self.world.user), ("a terceira senha",) * 2 + ("bia",))
        self.assertTrue(self.opens("a terceira senha"))
        self.assertEqual(json.loads(pathlib.Path(self.store.dir, "secrets.json").read_text()).keys(), {"api_keys", "password_hash"})
        self.answer("bia", "a terceira senha")  # mudar a configuração depois não traz nenhuma de volta
        self.assertEqual(self.remembered(), (None, None))

    def test_only_the_name_changes(self):
        self.answer("ana", "a primeira senha")
        self.install(stop="seerr")
        self.answer("Ana", "a primeira senha")  # o Jellyfin não diferencia, e recusaria a troca
        self.assertEqual((self.install(stop="seerr"), self.world.user), ("app_timeout", "ana"))
        self.answer("bia", "a primeira senha")
        self.assertIsNone(self.install())
        self.assertEqual((self.world.user, self.world.password["jellyfin"]), ("bia", "a primeira senha"))
        self.sync.assert_called_once()

    def test_going_back_to_an_earlier_one(self):
        self.answer("ana", "a primeira senha")
        self.install(stop="arr")
        self.answer("bia", "a segunda senha")
        self.answer("ana", "a primeira senha")
        self.assertEqual(self.remembered(), (["bia"], ["a segunda senha"]))
        self.answer()  # a senha em branco mantém a que já foi dada
        self.assertEqual((self.remembered(), self.store.secret("app_password")), ((["bia"], ["a segunda senha"]), "a primeira senha"))
        self.assertIsNone(self.install())
        self.assertEqual((self.world.password["deluge"], self.world.user), ("a primeira senha", "ana"))


class AlertsTest(Case):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name + "/state"
        self.store = Store(self.dir)
        self.store.set_phase("done", applied=config(vpn={"enabled": True}))
        alerts.turn_on(self.store)
        self.gluetun = [{"Service": "gluetun", "State": "running", "Health": "healthy"}]
        self.inst = types.SimpleNamespace(running=False, containers=lambda: self.gluetun, guard=guard.Guard(self.store, None))
        self.disk, self.missing = {}, {}
        self.sent, self.online = [], True
        for p in (mock.patch.object(alerts, "disks", lambda *a: self.disk), mock.patch.object(self.inst.guard, "missing", lambda c: self.missing), mock.patch.object(alerts, "send", self.send),
                  mock.patch.object(alerts, "online", lambda: self.online)):
            p.start()
            self.addCleanup(p.stop)
        self.watcher = alerts.Watcher(self.store, self.inst)

    def send(self, topic, name, priority=4, **params):
        if not self.online:
            raise WizardError("alert_failed", 502, detail="sem internet")
        self.assertEqual(topic, self.store.get("alerts")["topic"])
        self.sent.append(" ".join([name, *params.values()]))

    def after(self, checks, health=None):
        """O que foi avisado em tantas conferências."""
        if health:
            self.gluetun[0]["Health"] = health
        self.sent.clear()
        for _ in range(checks):
            self.watcher.check()
        return self.sent

    def test_vpn(self):
        self.assertEqual(self.after(2, "unhealthy"), [])
        self.assertEqual(self.after(1, "healthy"), [])  # voltou a tempo: ninguém precisa saber
        self.assertEqual(self.after(2, "unhealthy"), [])
        self.assertEqual(self.after(9, "starting"), ["vpn_down"])
        self.store = Store(self.dir)  # o servidor reiniciou
        self.watcher = alerts.Watcher(self.store, self.inst)
        self.assertEqual(self.after(9), [])
        self.assertEqual(self.after(3, "healthy"), ["vpn_back"])
        self.gluetun[0]["State"] = "exited"
        self.assertEqual(self.after(3), ["vpn_down"])
        self.store.set_phase("done", applied=config())  # a pessoa desligou a VPN
        self.after(1)
        self.store.set_phase("done", applied=config(vpn={"enabled": True}))
        self.gluetun[0]["State"] = "running"
        self.assertEqual(self.after(3), [])  # ligar de novo não é a VPN voltar

    def test_nothing_to_say(self):
        self.gluetun[0]["Health"] = "unhealthy"
        self.after(2)
        self.inst.running = True  # uma atualização para os serviços de propósito
        self.assertEqual(self.after(9), [])
        self.inst.running = False
        self.assertEqual(self.after(2), [])  # a contagem recomeçou
        for containers in ([], [{"Service": "sonarr", "State": "exited", "Health": ""}]):
            self.inst.containers = lambda: containers
            self.assertEqual(self.after(9), [])
        self.inst.containers = mock.Mock(side_effect=WizardError("command_failed"))
        self.assertEqual(self.after(9), [])
        self.inst.containers = lambda: self.gluetun
        self.store.set_phase("done", applied=config())
        self.assertEqual(self.after(9), [])  # sem VPN
        self.store.set_phase("done", applied=config(vpn={"enabled": True}))
        self.store.set("alerts", None)
        self.assertEqual(self.after(9), [])

    def test_no_internet(self):
        for checks in range(3):  # a internet pode cair em qualquer ponto da contagem
            self.after(checks, "unhealthy")
            self.online = False
            self.after(3)
            self.online = True
            self.assertEqual(self.after(2), [])  # a VPN volta logo depois da internet
            self.assertEqual(self.after(2, "healthy"), [])
        self.assertEqual(self.after(3, "unhealthy"), ["vpn_down"])

    def test_no_internet_and_a_full_disk(self):
        self.after(2, "unhealthy")
        self.online = False
        self.disk = {"disk_data": types.SimpleNamespace(free=10**9, total=10**12)}
        with contextlib.redirect_stderr(io.StringIO()):
            self.after(3)
        self.online = True
        self.assertEqual(self.after(2), ["disk_data 1 GB"])  # o envio que falhou não atrapalha a contagem da VPN

    def test_what_was_not_sent_is_tried_again(self):
        self.disk = {"disk_data": types.SimpleNamespace(free=10**9, total=10**12)}
        self.online = False
        with contextlib.redirect_stderr(io.StringIO()) as log:
            self.after(3)
        self.assertEqual(log.getvalue().count("aviso não enviado"), 3)
        self.online = True
        self.assertEqual(self.after(3), ["disk_data 1 GB"])

    def test_turning_off_during_a_check(self):
        self.gluetun[0]["Health"] = "unhealthy"
        with mock.patch.object(alerts, "send", lambda *a, **kw: self.store.set("alerts", None)):
            self.after(3)
        self.assertIsNone(self.store.get("alerts"))

    def test_disk(self):
        def free(gb, total):
            self.disk = {"disk_data": types.SimpleNamespace(free=gb * 10**9, total=total * 10**9)}
            return list(self.after(3))
        self.assertEqual([free(gb, 2000) for gb in (900, 51, 49, 30, 24, 13, 11, 0.4)],
                         [[], [], ["disk_data 49 GB"], [], ["disk_data 24 GB"], [], ["disk_data 11 GB"], ["disk_data 400 MB"]])
        self.assertEqual([free(gb, 2000) for gb in (55, 49, 61, 49)], [[], [], [], ["disk_data 49 GB"]])
        self.assertEqual([free(gb, 100) for gb in (45, 13, 9)], [[], [], ["disk_data 9 GB"]])

    def test_disk_disappears(self):
        gone = {"path": "/mnt/hd/data", "folder": "/mnt/hd", "device": "/dev/x"}
        self.missing = {"data": gone}
        self.assertEqual(self.after(1), [])
        self.missing = {}
        self.assertEqual(self.after(1), [])  # voltou logo: ninguém precisa saber
        self.missing = {"data": gone}
        self.assertEqual(self.after(9), ["disk_gone"])
        self.store.set("held", ["deluge"])
        self.missing = {}
        self.assertEqual(self.after(2), [])  # os serviços ainda estão ligando
        self.store.set("held", None)
        self.assertEqual(self.after(2), ["disk_back"])
        self.missing = {"appdata": gone}
        self.gluetun[0]["State"] = "exited"
        self.assertEqual(self.after(9), ["disk_gone"])  # a VPN foi parada de propósito, e não caiu

    def test_turned_on_with_the_disk_already_full(self):
        self.disk = {"disk_both": types.SimpleNamespace(free=10**9, total=10**12)}
        self.assertEqual(self.after(2), ["disk_both 1 GB"])


class FullDiskTest(Case):
    def test_panel_still_starts(self):
        """O disco cheio impede gravar, e é aí que a pessoa vai olhar o painel."""
        with tempfile.TemporaryDirectory() as d:
            Store(d).set_phase("done", applied=config(paths={"data": d, "appdata": d}),
                               config=config(puid=1000, pgid=1000, timezone="America/Sao_Paulo"))
            argv = ["homelab_wizard", "serve", "--state-dir", d, "--stack-dir", d + "/stack", "--project", "p",
                    "--uid", "1000", "--gid", "1000"]
            with mock.patch.object(state, "write_private", side_effect=OSError(28, "No space left on device")), \
                    mock.patch.object(sys, "argv", argv), mock.patch.object(__main__, "serve") as serve, \
                    mock.patch.object(system, "docker_waits_for", side_effect=OSError(28, "No space left on device")) as order, \
                    mock.patch.object(__main__, "Watcher"), mock.patch.object(guard.Guard, "start") as watch, \
                    contextlib.redirect_stderr(io.StringIO()):
                __main__.main()
                serve.call_args.args[0].inst.guard.look()  # com os discos no lugar, também não grava nada
            order.assert_called_once()
            watch.assert_called_once()
            serve.return_value.serve_forever.assert_called_once()


class AlertsDiskTest(Case):
    def find(self, devices, free, missing=()):
        """`devices`: {pasta: disco}; `free`: {disco: GB livres, de 1000}."""
        stat = lambda path: types.SimpleNamespace(st_dev=devices[path]) if path in devices else os.stat("/não/existe")  # noqa: E731
        usage = lambda path: types.SimpleNamespace(total=10**12, free=free[devices[path]] * 10**9)  # noqa: E731
        with mock.patch.object(alerts, "os", types.SimpleNamespace(stat=stat)), \
                mock.patch.object(alerts, "shutil", types.SimpleNamespace(disk_usage=usage)):
            return {d["name"]: d["free"] // 10**9 for d in alerts.low_disks(config(), missing)}

    def test_which_disk(self):
        data, appdata = "/mnt/d/data", "/opt/appdata"
        self.assertEqual(self.find({"/": 1, appdata: 1, data: 1}, {1: 40}), {"disk_both": 40})
        self.assertEqual(self.find({"/": 1, appdata: 1, data: 2}, {1: 40, 2: 30}), {"disk_system": 40, "disk_data": 30})
        self.assertEqual(self.find({"/": 1, appdata: 1, data: 2}, {1: 400, 2: 30}), {"disk_data": 30})
        self.assertEqual(self.find({"/": 1, appdata: 3, data: 2}, {1: 400, 2: 300, 3: 20}), {"disk_system": 20})
        self.assertEqual(self.find({"/": 1, appdata: 1}, {1: 400}), {})
        # Sem o disco das mídias, a pasta dele fica no do sistema.
        self.assertEqual(self.find({"/": 1, appdata: 1, data: 1}, {1: 40}, missing={"data"}), {"disk_system": 40})


class AlertsMessageTest(Case):
    """Um servidor ntfy de mentira guarda o que recebeu."""

    def setUp(self):
        self.got, self.status = [], 200
        test = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                test.got.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                self.send_response(test.status)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *a):
                pass
        self.srv = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        p = mock.patch.object(alerts, "SERVER", f"http://127.0.0.1:{self.srv.server_address[1]}")
        p.start()
        self.addCleanup(p.stop)

    def test_message(self):
        alerts.send("homelab-x", "disk_data", size="45 GB")
        self.assertEqual({k: self.got[0][k] for k in ("topic", "title", "priority")},
                         {"topic": "homelab-x", "title": "Disco das mídias quase cheio", "priority": 4})
        self.assertTrue(self.got[0]["message"].startswith("Restam só 45 GB no disco das mídias."))

    def test_refused_or_offline(self):
        self.status = 429
        with self.assertRaises(WizardError) as e:
            alerts.send("homelab-x", "test")
        self.assertEqual((e.exception.code, e.exception.params), ("alert_failed", {"detail": "Too Many Requests"}))
        self.assertTrue(alerts.online())
        with mock.patch.object(alerts, "SERVER", "http://127.0.0.1:9"):
            self.fails("alert_failed", alerts.send, "homelab-x", "test")
            self.assertFalse(alerts.online())

    def test_texts(self):
        names = [f"disk_{x}" for x in ("data", "system", "both", "gone", "back")] + ["vpn_down", "vpn_back", "test"]
        for name in names:
            alerts.send("homelab-x", name, size="999 MB")
        for name, body in zip(names, self.got):
            self.assertNotIn("{", body["title"] + body["message"], name)
            self.assertLess(len(body["message"].encode()), 100, name)  # o ntfy corta o resto no iPhone


class HttpTest(Case):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(self.tmp.name + "/state")
        self.code = new_setup_code()
        self.store.set_setup_code(hash_secret(normalize_code(self.code)))
        opt = types.SimpleNamespace(stack_dir=self.tmp.name + "/stack", project="p", port=0)
        self.auth = Auth(self.store)
        self.app = server.App(self.store, self.auth, installer.Installer(self.store, opt), opt)
        self.srv = server.serve(self.app, "127.0.0.1", 0)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)

    def call(self, method, path, body=None, **headers):
        c = http.client.HTTPConnection("127.0.0.1", self.srv.server_address[1], timeout=5)
        self.addCleanup(c.close)
        if method != "GET":
            headers = {"Content-Type": "application/json", **headers}
        c.request(method, path, json.dumps(body) if body is not None else None, headers)
        r = c.getresponse()
        raw = r.read()
        return r, (json.loads(raw) if r.getheader("Content-Type", "").startswith("application/json") else raw)

    def test_every_private_route_needs_login(self):
        self.assertEqual({path for (_, path), (_, private) in server.App.ROUTES.items() if not private}, {"/api/session", "/api/login"})
        for (method, path), (_, private) in server.App.ROUTES.items():
            if private:
                r, data = self.call(method, path, {} if method != "GET" else None)
                self.assertEqual((r.status, data["error"]), (401, "login_required"), path)

    def test_login_cookie(self):
        r, _ = self.call("POST", "/api/login", {"code": self.code.lower()})
        cookie = r.getheader("Set-Cookie")
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Strict", cookie)
        self.assertEqual(self.call("GET", "/api/browse?path=/", Cookie=cookie.split(";")[0])[0].status, 200)

    def test_alerts_are_turned_on_and_off(self):
        cookie = self.call("POST", "/api/login", {"code": self.code})[0].getheader("Set-Cookie").split(";")[0]
        call = lambda path, body: self.call("POST", path, body, Cookie=cookie)[1]  # noqa: E731
        self.assertEqual(call("/api/panel/alerts", {"on": True})["error"], "not_installed")
        self.store.set_phase("done", applied=config())
        self.assertEqual(call("/api/panel/alerts/test", {})["error"], "alerts_off")
        topics = []
        for on in (True, True, False, True):
            self.assertEqual(call("/api/panel/alerts", {"on": on}), {"ok": True})
            topics.append((self.store.get("alerts") or {}).get("topic"))
        self.assertRegex(topics[0], r"^homelab-[a-z2-9]{5}-[a-z2-9]{5}$")
        self.assertEqual((topics[1], topics[2]), (topics[0], None))
        self.assertNotIn(topics[3], (None, topics[0]))  # desligar e ligar troca o tópico
        with mock.patch.object(alerts, "send") as send:
            self.assertEqual(call("/api/panel/alerts/test", {}), {"ok": True})
        send.assert_called_once_with(topics[3], "test")

    def test_settings_of_another_program(self):
        cookie = self.call("POST", "/api/login", {"code": self.code})[0].getheader("Set-Cookie").split(";")[0]
        appdata = self.tmp.name + "/a/appdata"
        body = {"data": self.tmp.name + "/a/data", "appdata": appdata}
        with mock.patch.object(system, "SYSTEM_DIRS", []), mock.patch.object(self.app.inst, "strangers") as strangers:
            strangers.return_value = [("vizinho", None, None, [appdata + "/homepage"])]
            os.makedirs(appdata + "/radarr/dentro")
            found = self.call("POST", "/api/storage", body, Cookie=cookie)[1]["appdata"]
            self.assertEqual((found["path"], found["services"]), (appdata, ["radarr"]))
            strangers.return_value = [("vizinho", None, None, [appdata + "/sonarr"])]
            r, answer = self.call("POST", "/api/storage", body, Cookie=cookie)
            self.assertEqual((r.status, answer["error"], answer["params"]["container"]), (409, "appdata_taken", "vizinho"))

    def test_missing_disk_on_the_panel(self):
        cookie = self.call("POST", "/api/login", {"code": self.code})[0].getheader("Set-Cookie").split(";")[0]
        call = lambda path, **body: self.call("POST" if body else "GET", path, body or None, Cookie=cookie)[1]  # noqa: E731
        self.assertEqual(call("/api/panel/disk", x=1)["error"], "not_installed")
        data = self.tmp.name + "/hd/data"
        self.store.set_phase("done", applied=config(paths={"data": data, "appdata": self.tmp.name}))
        disk = {"unit": "hd.mount", "folder": self.tmp.name + "/hd", "device": "/não/existe", "fstype": "ntfs3", "mounted": False, "stuck": False}
        ps = [{"Service": n, "State": s} for n, s in (("deluge", "exited"), ("sonarr", "running"), ("prowlarr", "exited"), ("seerr", "running"))]
        inst, look = self.app.inst, lambda: {x["name"]: x["state"] for x in call("/api/panel")["services"]}
        with mock.patch.object(system, "mounts", lambda path: [disk] if path == data else []), \
                mock.patch.object(inst, "containers", return_value=ps), mock.patch.object(inst, "compose") as compose:
            panel = call("/api/panel")
            self.assertEqual((panel["storage"], [m["path"] for m in panel["missing"]]), (None, [data]))
            states = look()
            self.assertEqual([states[n] for n in ("deluge", "sonarr", "prowlarr", "seerr", "radarr")],
                             ["waiting", "waiting", "exited", "running", "waiting"])
            self.assertEqual(call("/api/panel/restart", service="sonarr")["error"], "disk_missing")
            self.assertEqual(call("/api/panel/update", x=1)["error"], "disk_missing")
            compose.assert_not_called()
            self.assertEqual(call("/api/panel/restart", service="prowlarr"), {"ok": True})
            os.makedirs(data)
            disk["mounted"] = True
            self.assertEqual(look()["deluge"], "exited")
            self.store.set("held", ["deluge", "sonarr"])
            self.assertEqual((look()["deluge"], look()["sonarr"]), ("returning", "running"))
            inst.guard.trouble = "não ligou"
            self.assertEqual(look()["deluge"], "exited")
            inst.minding = True  # parando ou religando serviços: nada pode começar no meio
            self.assertEqual([self.call("PUT", "/api/config", {}, Cookie=cookie)[1]["error"],
                              call("/api/panel/restart", service="seerr")["error"]], ["install_running"] * 2)
            self.assertEqual(call("/api/panel")["missing"], [])

    def test_card_waiting_for_a_restart(self):
        cookie = self.call("POST", "/api/login", {"code": self.code})[0].getheader("Set-Cookie").split(";")[0]
        call = lambda path, **body: self.call("POST" if body else "GET", path, body or None, Cookie=cookie)[1]  # noqa: E731
        inst, outdated, answers, done = self.app.inst, [False], [True], []
        ps = [{"Service": n, "State": "running"} for n in installer.enabled_services(config())]
        jellyfin = next(c for c in ps if c["Service"] == "jellyfin")
        real = system.run

        def run(cmd, **kw):
            return done.append(cmd) if cmd[:2] == ["systemctl", "reboot"] else real(cmd, **kw)

        def panel():
            p = call("/api/panel")
            return p["card"], next(s["state"] for s in p["services"] if s["name"] == "jellyfin")
        with mock.patch.object(system, "nvidia_outdated", lambda: outdated[0]), mock.patch.object(system, "nvidia_driver_ready", lambda: answers[0]), \
                mock.patch.object(system, "run", run), mock.patch.object(inst, "containers", return_value=ps), \
                mock.patch.object(inst, "compose", lambda *args, **kw: done.append(list(args))):
            self.assertEqual(call("/api/reboot", x=1)["error"], "reboot_not_needed")  # nada instalado ainda
            self.store.set_phase("done", applied=config(gpu="nvidia", paths={"data": self.tmp.name, "appdata": self.tmp.name}))
            self.assertEqual((panel(), call("/api/reboot", x=1)["error"]), ((None, "running"), "reboot_not_needed"))
            outdated[0] = True
            self.assertEqual(panel(), ("reboot", "running"))
            for path, body in (("restart", {"service": "jellyfin"}), ("update", {"x": 1})):
                self.assertEqual(call("/api/panel/" + path, **body)["error"], "gpu_outdated")
            self.assertEqual(done, [])
            self.assertEqual(call("/api/panel/restart", service="sonarr"), {"ok": True})
            jellyfin["State"] = "exited"
            self.assertEqual(panel(), ("reboot", "no_card"))
            inst.minding = True  # uma atualização, por exemplo
            self.assertEqual(call("/api/reboot", x=1)["error"], "install_running")
            inst.minding = False
            self.assertEqual(call("/api/reboot", x=1), {"ok": True})
            self.assertEqual(done, [["restart", "sonarr"], ["systemctl", "reboot"]])
            outdated[0], answers[0] = False, False  # reiniciou, e a placa não responde
            self.assertEqual((panel(), call("/api/reboot", x=1)["error"]), (("failed", "no_card"), "reboot_not_needed"))
            self.assertEqual(call("/api/panel/restart", service="jellyfin")["error"], "gpu_silent")
            answers[0] = True
            self.assertEqual(panel(), (None, "exited"))  # parou por outro motivo
            self.assertEqual(call("/api/panel/restart", service="jellyfin"), {"ok": True})

    def test_password_change(self):
        self.store.set_phase("done", applied=config(), config=config())
        self.store.set_secret("password_hash", hash_secret("senha de agora"))
        by_code = self.call("POST", "/api/login", {"code": self.code})[0].getheader("Set-Cookie").split(";")[0]
        self.store.set_setup_code(None)
        mine, tablet = (self.call("POST", "/api/login", {"username": "ana", "password": "senha de agora"})[0]
                        .getheader("Set-Cookie").split(";")[0] for _ in range(2))
        change = lambda current, new: self.call("POST", "/api/panel/password", {  # noqa: E731
            "current_password": current, "new_password": new}, Cookie=mine)[1]
        inside = lambda cookie: self.call("GET", "/api/session", Cookie=cookie)[1]["authenticated"]  # noqa: E731
        with mock.patch.object(self.app.inst, "start_password", side_effect=WizardError("password_not_ready")) as start:
            for current, new, code in (("errada", "uma senha nova", "login_wrong"), ("senha de agora", "curta", "password_invalid"),
                                       ("senha de agora", "senha de agora", "password_same"), ("", "", "login_wrong")):
                self.assertEqual(change(current, new)["error"], code)
            start.assert_not_called()
            self.assertEqual(change("senha de agora", "uma senha nova")["error"], "password_not_ready")
            self.assertTrue(inside(tablet))
            start.side_effect = None
            self.assertEqual(change("senha de agora", "uma senha nova"), {"ok": True})
            self.assertEqual(start.call_args.args[1:], ("senha de agora", "uma senha nova"))
        self.assertEqual([inside(c) for c in (mine, tablet, by_code)], [True, False, False])
        with mock.patch.object(self.app.inst, "finish_password") as finish:
            self.assertEqual(self.call("POST", "/api/panel/password/finish", {}, Cookie=mine)[1], {"ok": True})
            self.store.set("applied", None)  # a primeira instalação é que termina a dela
            self.assertEqual(self.call("POST", "/api/panel/password/finish", {}, Cookie=mine)[1]["error"], "not_installed")
            self.store.set("applied", config())
        finish.assert_called_once_with()

        now = self.store.secret("password_hash")
        copies = [{"id": n, "created": 1, "size": 1, "changed": [], **h} for n, h in
                  enumerate(({"password_hash": "outro"}, {"password_hash": now}, {}))]  # a última é de antes da 0.8.0
        with mock.patch.object(self.app.inst, "containers", list), mock.patch.object(backup, "listing", return_value=copies):
            for olds in ([], ["antes"]):
                self.store.set_secret("old_passwords", olds or None)
                panel = self.call("GET", "/api/panel", Cookie=mine)[1]
                self.assertEqual(panel["password_pending"], bool(olds))
                self.assertEqual([b["other_password"] for b in panel["backups"]], [True, False, False])
                self.assertNotIn(now, json.dumps(panel))

    def test_lockout(self):
        for _ in range(5):
            self.assertEqual(self.call("POST", "/api/login", {"code": "ERRADO"})[0].status, 401)
        self.assertEqual(self.call("POST", "/api/login", {"code": self.code})[0].status, 429)

    def test_cross_site_requests(self):
        good = {"code": self.code}
        self.assertEqual(self.call("POST", "/api/login", good, **{"Content-Type": "text/plain"})[0].status, 415)
        self.assertEqual(self.call("POST", "/api/login", good, Origin="http://evil.example")[0].status, 403)

    def test_static_stays_inside_web(self):
        self.assertEqual(self.call("GET", "/")[0].status, 200)
        for path in ("/../server.py", "/%2e%2e/server.py", "/..%2fserver.py", "/fonts/../../state.py", "/fonts"):
            self.assertEqual(self.call("GET", path)[0].status, 404, path)

    def test_only_local_clients(self):
        for ip, ok in [("192.168.0.9", True), ("::ffff:10.0.0.2", True), ("100.100.1.1", True), ("8.8.8.8", False),
                       ("2001:4860:4860::8888", False), ("fe80::1%eth0", True)]:
            self.assertEqual(server.local_client(ip), ok, ip)

    def test_new_code_works_without_restart(self):
        code = subprocess.run([sys.executable, "-m", "homelab_wizard", "code", "--state-dir", self.store.dir],
                              capture_output=True, text=True, check=True).stdout.strip()
        self.assertEqual(self.call("POST", "/api/login", {"code": code})[0].status, 200)


class TextsTest(Case):
    def test_every_error_has_text(self):
        root = pathlib.Path(server.__file__).parent
        texts = json.loads((root / "web/i18n/pt-BR.json").read_text())
        source = "".join(f.read_text() for f in root.rglob("*.py"))
        codes = set(re.findall(r'WizardError\(\s*"([a-z_]+)"', source)) | {"interrupted", "offline", "not_local",
                                                                           "port_busy", "port_repeated"}
        self.assertEqual([c for c in codes if "error." + c not in texts], [])
        script = "".join(f.read_text() for f in (root / "web").glob("*.js"))
        self.assertEqual([k for k in set(re.findall(r'\bt\("([^"$]+)"', script)) | {f"quality.{q}" for q in QUALITIES} | {
            f"quality.{kind}{s}" for kind in ("movies", "series") for s in ("", "_fit", "_few", *("_" + q for q in QUALITIES))} | {
            f"audio.{a}{s}" for a in AUDIO for s in ("", "_hint")} | {
            f"anime.{m}{s}" for m in ("shows", "folder", "server") for s in ("", "_hint")} | {
            f"alert.disk_{disk}" for disk in ("data", "system", "both")} | {
            f"missing.{m}" for m in ("data", "appdata", "folder", "gone", "checking", "refused", "remote", "unmounted")} | {
            f"state.{led}" for led in ("on", "busy", "fail", "waiting", "no_card")} | {
            f"card.{c}{s}" for c in ("reboot", "failed") for s in ("", "_title")} | {
            f"alerts.{state}{vpn}" for state in ("on", "off") for vpn in ("", "_vpn")} | {
            f"{kind}.{k}" for kind in ("update", "restore", "password") for k in ("title", "intro", "done", "failed")} if k not in texts], [])


if __name__ == "__main__":
    unittest.main()
