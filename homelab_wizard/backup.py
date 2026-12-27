"""Cópia dos ajustes dos serviços, feita antes de cada atualização para poder voltar atrás.

Guarda o que não se recupera sozinho (bancos de dados e ajustes) e as imagens em uso. Cache,
registros e capas ficam de fora: continuam no lugar tanto na cópia quanto na volta.
"""

import json
import os
import re
import shutil
import time

from . import system
from .errors import WizardError
from .state import write_private

KEEP = 2
MARGIN = 200 * 10**6
STAGE = ".homelab-wizard-restore"
_ARR = ["logs", "MediaCover", "Backups", "Sentry"]
SKIP = {
    "sonarr": _ARR, "sonarr_anime": _ARR, "radarr": _ARR, "lidarr": _ARR, "prowlarr": _ARR,
    "jellyfin": ["cache", "log", ".nv", "data/metadata", "data/transcodes", "data/data/subtitles",
                 "data/data/attachments", "data/data/trickplay", "data/data/SQLiteBackups"],
    "bazarr": ["cache", "log", "backup"],
    "seerr": ["cache", "logs"],
}


def measure(appdata, names):
    """Bytes que entram na cópia, antes de comprimir."""
    total = 0
    for name in names:
        root = os.path.join(appdata, name)
        skip = {os.path.join(root, s) for s in SKIP.get(name, [])}
        for folder, dirs, files in os.walk(root):
            dirs[:] = [d for d in dirs if os.path.join(folder, d) not in skip]
            for f in files:
                try:
                    total += os.lstat(os.path.join(folder, f)).st_size
                except FileNotFoundError:
                    pass  # os serviços ainda estão rodando e apagam temporários
    return total


def require_space(path, need):
    free = shutil.disk_usage(path).free
    if free < need + MARGIN:
        raise WizardError("backup_no_space", 507, path=path, need_bytes=need + MARGIN, free_bytes=free)


def _dir(root, backup_id):
    if not re.fullmatch(r"\d{8}-\d{6}", str(backup_id)):
        raise WizardError("backup_unknown", 404)
    return os.path.join(root, backup_id)


def _write_manifest(folder, manifest):
    write_private(os.path.join(folder, "manifest.json"), json.dumps(manifest, indent=2, ensure_ascii=False))


def save(root, appdata, names, details):
    """Grava a cópia e devolve o id. Só ganha o nome final depois de completa."""
    os.makedirs(root, mode=0o700, exist_ok=True)
    for left in os.listdir(root):
        if left.endswith(".partial"):
            shutil.rmtree(os.path.join(root, left))
    raw = measure(appdata, names)
    backup_id = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    partial = _dir(root, backup_id) + ".partial"
    os.mkdir(partial, 0o700)
    archive = os.path.join(partial, "appdata.tar.gz")
    skip = [f"--exclude={n}/{s}" for n in names for s in SKIP.get(n, [])]
    system.run(["tar", "--create", "--file", archive, "--use-compress-program", "gzip -1", "--numeric-owner",
                "--anchored", "--no-wildcards", *skip, "--directory", appdata, *names], timeout=3600, umask=0o077)
    manifest = {"id": backup_id, "created": int(time.time()), "size": os.path.getsize(archive), "raw": raw,
                "names": names, **details}
    _write_manifest(partial, manifest)
    os.rename(partial, _dir(root, backup_id))
    return backup_id


def load(root, backup_id):
    try:
        with open(os.path.join(_dir(root, backup_id), "manifest.json")) as f:
            return json.load(f)
    except FileNotFoundError:
        raise WizardError("backup_unknown", 404)


def listing(root):
    """Cópias completas, da mais nova para a mais antiga."""
    names = os.listdir(root) if os.path.isdir(root) else []
    return [load(root, n) for n in sorted(names, reverse=True) if re.fullmatch(r"\d{8}-\d{6}", n)]


def note_password(root, password_hash):
    """Diz qual era a senha nas cópias que não a registram: as de antes da 0.8.0, quando ela não mudava."""
    for saved in listing(root):
        if "password_hash" not in saved:
            _write_manifest(_dir(root, saved["id"]), {**saved, "password_hash": password_hash})


def prune(root):
    """Apaga as cópias além das KEEP mais novas e devolve os ids apagados."""
    old = [b["id"] for b in listing(root)[KEEP:]]
    for backup_id in old:
        shutil.rmtree(_dir(root, backup_id))
    return old


def restore(root, appdata, backup_id):
    """Troca os ajustes atuais pelos da cópia.

    Tudo é extraído ao lado antes da primeira troca: um erro de disco não deixa nada pela metade.
    Pode ser repetida desde o início se for interrompida.
    """
    names = load(root, backup_id)["names"]
    stage = os.path.join(appdata, STAGE)
    shutil.rmtree(stage, ignore_errors=True)
    os.mkdir(stage, 0o700)
    try:
        system.run(["tar", "--extract", "--file", os.path.join(_dir(root, backup_id), "appdata.tar.gz"),
                    "--gzip", "--numeric-owner", "--preserve-permissions", "--directory", stage], timeout=3600)
    except WizardError:
        shutil.rmtree(stage, ignore_errors=True)
        raise
    for name in names:
        new, current = os.path.join(stage, name), os.path.join(appdata, name)
        if os.path.isdir(current):
            for s in SKIP.get(name, []):
                if os.path.lexists(os.path.join(current, s)) and os.path.isdir(os.path.dirname(os.path.join(new, s))):
                    os.rename(os.path.join(current, s), os.path.join(new, s))
            os.rename(current, new + ".old")
        if os.path.isdir(new):
            os.rename(new, current)
    shutil.rmtree(stage)
