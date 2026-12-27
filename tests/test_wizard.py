"""Testes sem Docker nem root: python3 -m unittest discover -s tests"""
import base64
import http.client
import json
import os
import pathlib
import re
import subprocess
import tarfile
import tempfile
import threading
import types
import unittest
from unittest import mock

import yaml

from homelab_wizard import backup, compose, installer, server, settings, system, vpn
from homelab_wizard.apps import arr, seerr
from homelab_wizard.auth import Auth, hash_secret, new_setup_code, normalize_code
from homelab_wizard.catalog import QUALITIES, WIREGUARD_NEEDS, libraries
from homelab_wizard.errors import WizardError
from homelab_wizard.state import DEFAULT_CONFIG, Store, merge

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
        self.assertEqual(DEFAULT_CONFIG["quality"], "1080p")
        self.assertFalse(DEFAULT_CONFIG["services"]["sonarr_anime"])
        with tempfile.TemporaryDirectory() as d:
            store = Store(d)
            store.set_config({"services": {"sonarr_anime": True}})  # instalado antes de existir a escolha
            again = Store(d).config
            self.assertEqual((again["quality"], again["services"]["sonarr_anime"]), ("1080p", True))
            self.assertFalse(again["anime_folder"])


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

    def test_seerr_sends_anime_to_its_folder(self):
        sent = {}

        class Fake:
            def __init__(self, *a, **kw): pass
            def wait(self, path): return {"initialized": True, "mediaServerType": 2}
            def get(self, path): return {"initialized": True} if path.endswith("public") else []
            def post(self, path, body=None): sent.setdefault(path, []).append(body)
        profiles = types.SimpleNamespace(get=lambda path: [{"id": 7, "name": "Full HD (1080p)"}])
        both = {n: ("k", "/data/" + f, 1, 2) for n, f in (("sonarr", "shows"), ("sonarr_anime", "animes"))}
        with mock.patch.object(seerr, "Client", Fake), mock.patch.object(seerr, "Arr", lambda *a: profiles):
            for arrs, folder, expected in (
                    ({"sonarr": both["sonarr"]}, None, [("/data/shows", "/data/shows")]),
                    ({"sonarr": both["sonarr"]}, "/data/animes", [("/data/shows", "/data/animes")]),
                    (both, None, [("/data/shows", "/data/shows"), ("/data/animes", "/data/animes")])):
                sent.clear()
                seerr.configure(1, "ana", "x", "pt-BR", "1080p", arrs, folder)
                self.assertEqual([(b["activeDirectory"], b["activeAnimeDirectory"]) for b in sent["/settings/sonarr"]], expected)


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
            store.set_secret("app_password", "segredo-da-ana")
            store.set_secret("vpn_env", {"WIREGUARD_PRIVATE_KEY": KEY})
            inst.log(f"erro segredo-da-ana {KEY} {store.secret('api_keys')['sonarr']}")
            self.assertEqual(inst.snapshot()["log"][0][1], "erro ******** ******** ********")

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

    def test_update_failure_keeps_panel(self):
        with tempfile.TemporaryDirectory() as d:
            store, inst = self.make(d)
            store.set_phase("done", applied=config())
            with mock.patch.object(inst, "stream", side_effect=WizardError("command_failed", command="docker")):
                inst.start_update(config())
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
        self.store.set_phase("done", applied=config(paths={"appdata": str(appdata)}))
        self.local = {"sonarr:latest": "velha"}
        self.running, self.commands = {"sonarr": "velha"}, []
        for p in (mock.patch.object(installer, "image_id", lambda ref: self.local.get(ref, ref if ref in ("velha", "nova") else None)),
                  mock.patch.object(backup, "MARGIN", 0)):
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
        del older["config"]["anime_folder"]  # backup feito antes de a opção existir
        manifest.write_text(json.dumps(older))
        self.store.set_phase("done", applied=merge(self.store.applied, {"services": {"watchtower": True}}))
        inst.start_restore(saved["id"])
        self.assertIsNone(self.wait(inst))
        self.assertEqual((self.db.read_text(), self.running["sonarr"]), ("antes", "velha"))
        self.assertFalse(self.store.applied["services"]["watchtower"])
        self.assertIs(self.store.config["anime_folder"], False)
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

    def test_power_loss(self):
        images = {"sonarr": {"ref": "sonarr:latest", "id": "velha", "digest": None}}
        for saved, expected in ((False, "velha"), (True, "nova")):
            self.local["sonarr:latest"] = "nova"
            self.store.set_phase("done", job={"kind": "update", "saved": saved, "images": images})
            inst = self.make()
            self.assertIsNone(self.wait(inst))
            self.assertEqual(self.running["sonarr"], expected)
            self.assertIsNone(self.store.get("job"))

    def test_registry_refusal_is_retried(self):
        busy = WizardError("command_failed", 500, detail="error from registry: retry-after: 1ms")
        inst = self.make()
        with mock.patch.object(installer, "PULL_WAITS", (0, 0)):
            with mock.patch.object(inst, "stream", side_effect=[busy, busy, None]) as stream:
                inst.step_pull(self.store.applied)
                self.assertEqual(stream.call_count, 3)
            with mock.patch.object(inst, "stream", side_effect=busy) as stream:  # sem internet, por exemplo
                self.fails("command_failed", inst.step_pull, self.store.applied)
                self.assertEqual(stream.call_count, 3)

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
        code = subprocess.run(["python3", "-m", "homelab_wizard", "code", "--state-dir", self.store.dir],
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
        self.assertEqual([k for k in set(re.findall(r'\bt\("([^"$]+)"', script)) | {"quality." + q + s for q in QUALITIES for s in ("", "_hint")} | {
            f"anime.{m}{s}" for m in ("shows", "folder", "server") for s in ("", "_hint")} | {
            f"{kind}.{k}" for kind in ("update", "restore") for k in ("title", "intro", "done", "failed")} if k not in texts], [])


if __name__ == "__main__":
    unittest.main()
