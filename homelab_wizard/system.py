"""Leitura e alteração do servidor: discos, pastas, portas e placa de vídeo."""

import glob
import json
import os
import re
import shutil
import socket
import subprocess
import time

from .errors import WizardError

SYSTEM_DIRS = ("/bin", "/boot", "/dev", "/etc", "/lib", "/lib64", "/proc", "/root", "/run",
               "/sbin", "/snap", "/sys", "/tmp", "/usr", "/var")
# Sistemas de arquivos que a ferramenta monta, com as opções do fstab.
MOUNTABLE = {"ext4": "defaults,nofail", "ext3": "defaults,nofail", "xfs": "defaults,nofail",
             "btrfs": "defaults,nofail", "ntfs": "nofail,uid={uid},gid={gid},umask=002",
             "exfat": "nofail,uid={uid},gid={gid},umask=002"}
NO_HARDLINK = {"exfat", "vfat", "msdos"}
FSTAB = "/etc/fstab"
DOCKER_ORDER = "/etc/systemd/system/docker.service.d/homelab-wizard.conf"
MOUNT_ROOT = "/mnt"
GPU_VENDORS = {"10de": "nvidia", "8086": "intel", "1002": "amd"}
NVIDIA_LOADED = "/sys/module/nvidia/version"  # só existe com o driver em uso
NVIDIA_LIBRARIES = "/usr/lib/*/libnvidia-ml.so.1"  # links para o arquivo que tem a versão no nome
UPTIME = "/proc/uptime"


def run(cmd, timeout=30, check=True, **kwargs):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, **kwargs)
    except FileNotFoundError:
        raise WizardError("command_missing", 500, command=cmd[0])
    except subprocess.TimeoutExpired:
        raise WizardError("command_timeout", 500, command=cmd[0])
    if check and p.returncode:
        detail = (p.stderr or p.stdout).strip()[-400:]
        raise WizardError("command_failed", 500, command=cmd[0], detail=detail)
    return p


# ---------------------------------------------------------------- discos

def _walk(devices, parent=None):
    for d in devices:
        yield d, parent
        yield from _walk(d.get("children") or [], d)


def parse_disks(lsblk):
    """Separa o que já está montado (pronto para usar) do que pode ser montado."""
    mounted, available = [], []
    for d, parent in _walk(lsblk["blockdevices"]):
        if d["type"] in ("loop", "rom") or d["name"].startswith(("zram", "ram")):
            continue
        mounts = [m for m in d.get("mountpoints") or [] if m]
        info = {
            "path": d["path"],
            "size": d["size"],
            "fstype": d.get("fstype"),
            "label": d.get("label") or "",
            "uuid": d.get("uuid"),
            "model": (d.get("model") or (parent or {}).get("model") or "").strip(),
            "removable": bool(d.get("rm")),
        }
        usable = [m for m in mounts if m == "/" or not m.startswith(("/boot", "/snap", "[SWAP]", "/run"))]
        if usable:
            mounted.append({**info, "mountpoint": usable[0], "free": d.get("fsavail"),
                            "system": usable[0] == "/"})
        elif not mounts and not d.get("children") and not d.get("ro") and info["uuid"] \
                and info["fstype"] in MOUNTABLE:
            available.append(info)
        elif not mounts and not d.get("children") and d["type"] in ("disk", "part") \
                and not info["fstype"] and (d["size"] or 0) > 1024**3:
            # Sem sistema de arquivos: só informamos, porque a ferramenta nunca formata.
            available.append({**info, "needs_format": True})
    return {"mounted": mounted, "available": available}


def disks():
    out = run(["lsblk", "-J", "-b", "-o",
               "NAME,PATH,SIZE,TYPE,FSTYPE,LABEL,UUID,MOUNTPOINTS,MODEL,RO,RM,FSAVAIL"])
    return parse_disks(json.loads(out.stdout))


def mount_disk(uuid, name, uid, gid, runner=run):
    """Monta uma partição existente em /mnt/<name> e registra no fstab. Nunca formata."""
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,30}", name or ""):
        raise WizardError("mount_name_invalid")
    disk = next((d for d in disks()["available"] if d["uuid"] == uuid and uuid), None)
    if not disk or disk.get("needs_format"):
        raise WizardError("disk_unavailable")
    with open(FSTAB) as f:
        original = f.read()
    target = os.path.join(MOUNT_ROOT, name)
    active = [l.split() for l in original.splitlines() if l.strip() and not l.lstrip().startswith("#")]
    if any(f"UUID={uuid}" == l[0].replace('"', "") or (len(l) > 1 and l[1] == target) for l in active):
        raise WizardError("fstab_conflict", path=target)
    created = not os.path.isdir(target)
    if not created and (os.path.ismount(target) or os.listdir(target)):
        raise WizardError("mount_target_busy", path=target)
    os.makedirs(target, exist_ok=True)

    options = MOUNTABLE[disk["fstype"]].format(uid=uid, gid=gid)
    kernel_fs = "ntfs3" if disk["fstype"] == "ntfs" else disk["fstype"]
    mounted = False
    try:
        # Primeiro monta; o fstab só é tocado se der certo.
        runner(["mount", "-t", kernel_fs, "-o", options, f"UUID={uuid}", target], timeout=60)
        mounted = True
        backup = f"{FSTAB}.homelab-wizard-{time.strftime('%Y%m%d-%H%M%S')}"
        shutil.copy2(FSTAB, backup)
        line = f"UUID={uuid} {target} {kernel_fs} {options} 0 {2 if kernel_fs.startswith('ext') else 0}\n"
        with open(FSTAB, "a") as f:
            f.write(("" if original.endswith("\n") or not original else "\n") + line)
        runner(["findmnt", "--verify", "--tab-file", FSTAB])
        runner(["systemctl", "daemon-reload"], check=False)
    except BaseException:
        with open(FSTAB) as f:
            changed = f.read() != original
        if changed:
            with open(FSTAB, "w") as f:
                f.write(original)
        if mounted:
            runner(["umount", target], check=False)
        if created and not os.path.ismount(target):
            os.rmdir(target)
        raise
    return target


# ---------------------------------------------------------------- pastas

def clean_path(path):
    path = str(path or "").strip()
    if not path.startswith("/") or not re.fullmatch(r"[\w./@+-]+", path) or ".." in path.split("/"):
        raise WizardError("path_invalid", path=path)
    path = os.path.normpath(path).replace("//", "/")
    for p in {path, os.path.realpath(path)}:
        if p == "/" or any(p == s or p.startswith(s + "/") for s in SYSTEM_DIRS):
            raise WizardError("path_system", path=path)
        if len(p.strip("/").split("/")) < 2:
            raise WizardError("path_too_broad", path=path)
    return path


def nearest_existing(path):
    while not os.path.exists(path):
        path = os.path.dirname(path)
    return path


def location(path):
    """Onde um caminho (existente ou não) vai parar: disco, espaço livre e tipo."""
    base = nearest_existing(path)
    fields = run(["findmnt", "-J", "-T", base, "-o", "TARGET,FSTYPE"]).stdout
    fs = json.loads(fields)["filesystems"][0]
    usage = shutil.disk_usage(base)
    return {"path": path, "exists": os.path.isdir(path), "mountpoint": fs["target"], "fstype": fs["fstype"],
            "free": usage.free, "total": usage.total, "system_disk": fs["target"] == "/",
            "hardlinks": fs["fstype"] not in NO_HARDLINK}


_seen = set()  # os dispositivos que já estiveram em /dev


def mounts(path):
    """Os discos de que `path` depende, do mais próximo ao mais distante: os do fstab, montados ou não, e os montados à mão."""
    folders = [os.path.realpath(path)]
    while folders[-1] != "/":
        folders.append(os.path.dirname(folders[-1]))
    try:
        out = run(["systemctl", "show", "-p", "Id,Where,What,Type,LoadState,ActiveState,FragmentPath", *folders[:-1]], check=False).stdout
    except WizardError:  # em um container, por exemplo, não há systemd
        return []
    found = []
    for block in out.split("\n\n"):
        u = dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
        if u.get("LoadState") == "loaded" and "Where" in u:
            device, active = u["What"], u["ActiveState"] in ("active", "reloading", "refreshing")
            here = device_id(device) is not None
            if here:
                _seen.add(device)
            # Se um programa estiver com a pasta aberta, o sistema não consegue desmontar o disco que saiu. Só vale para
            # quem já esteve em /dev: dentro de um container LXC, os discos do servidor nunca aparecem lá.
            left = active and not here and device in _seen
            found.append({"unit": u["Id"], "folder": u["Where"], "device": device, "fstype": u.get("Type"), "mounted": active and not left,
                          "stuck": left and bool(u.get("FragmentPath"))})  # sem ele, foi montado à mão, e o sistema não saberia repetir
    return found


def missing(path):
    """O que falta quando a pasta sumiu junto com o disco dela; None se ela está no lugar.

    Sem o disco, a pasta onde ele é montado continua lá, vazia, no disco do sistema. Por isso não basta ela existir.
    """
    exists = os.path.isdir(path)  # antes de tudo: acorda um disco que só monta quando alguém o usa
    gone = next((m for m in mounts(path) if not m["mounted"]), None)
    if gone:
        return {"path": path, **{k: gone[k] for k in ("folder", "device", "fstype", "stuck")}}
    return None if exists else {"path": path, "folder": None, "device": None, "fstype": None, "stuck": False}


def device_id(device):
    """Um número que muda cada vez que o disco é conectado; None se ele não está conectado."""
    if not device.startswith("/dev/"):
        return 0  # uma pasta da rede, por exemplo: não há como saber daqui
    try:
        return os.stat(device).st_ino
    except OSError:
        return None


def docker_waits_for(paths):
    """Ao ligar o servidor, o Docker passa a esperar pelos discos onde ficam estas pastas.

    Um disco montado com `nofail` não segura ninguém: se demorar, os serviços sobem antes e ficam com uma
    pasta vazia até o próximo reinício. Se ele não aparecer, o systemd desiste em um minuto e meio.
    """
    if os.geteuid() != 0:
        return
    units = sorted({m["unit"] for p in paths for m in mounts(p)})
    text = f"# Gerado pelo homelab-wizard: o Docker espera o disco das mídias.\n[Unit]\nAfter={' '.join(units)}\n" if units else ""
    before = ""
    if os.path.exists(DOCKER_ORDER):
        with open(DOCKER_ORDER) as f:
            before = f.read()
    if text == before:
        return
    if text:
        os.makedirs(os.path.dirname(DOCKER_ORDER), exist_ok=True)
        with open(DOCKER_ORDER, "w") as f:
            f.write(text)
    else:  # as pastas foram para o disco do sistema: esperar por outro só atrasaria o servidor
        os.unlink(DOCKER_ORDER)
    run(["systemctl", "daemon-reload"], check=False)


def check_storage(data, appdata):
    data, appdata = clean_path(data), clean_path(appdata)
    if (data + "/").startswith(appdata + "/") or (appdata + "/").startswith(data + "/"):
        raise WizardError("paths_nested")
    for p in (data, appdata):
        if os.path.exists(p) and not os.path.isdir(p):
            raise WizardError("path_not_dir", path=p)
        if any(not m["mounted"] for m in mounts(p)):  # as pastas novas iriam parar no disco do sistema
            raise WizardError("disk_missing", 409, path=p)
    return {"data": location(data), "appdata": location(appdata)}


def browse(path):
    path = os.path.normpath(str(path or "/"))
    if not path.startswith("/"):
        raise WizardError("path_invalid", path=path)
    try:
        entries = [e.name for e in os.scandir(path) if e.is_dir() and not e.name.startswith(".")]
    except (FileNotFoundError, NotADirectoryError):
        raise WizardError("path_not_dir", path=path)
    except PermissionError:
        entries = []
    if path == "/":
        entries = [e for e in entries if "/" + e not in SYSTEM_DIRS and e != "lost+found"]
    return {"path": path, "parent": None if path == "/" else os.path.dirname(path),
            "dirs": sorted((e for e in entries if e != "lost+found"), key=str.lower)}


def make_dirs(paths, uid, gid):
    """Cria o que falta. Pastas que já existem não mudam de dono nem de permissão."""
    created = []
    for path in paths:
        missing = []
        p = path
        while not os.path.isdir(p):
            missing.append(p)
            p = os.path.dirname(p)
        for m in reversed(missing):
            os.mkdir(m)
            os.chmod(m, 0o775)
            if os.geteuid() == 0:
                os.chown(m, uid, gid)
            created.append(m)
    return created


def writable_by(path, uid, gid):
    if os.geteuid() != 0:
        return os.access(path, os.W_OK | os.X_OK)
    p = subprocess.run(["test", "-w", path, "-a", "-x", path], user=uid, group=gid, extra_groups=[])
    return p.returncode == 0


# ---------------------------------------------------------------- portas, usuário e fuso

def port_free(port, udp=False):
    kind = socket.SOCK_DGRAM if udp else socket.SOCK_STREAM
    with socket.socket(socket.AF_INET, kind) as s:
        if not udp:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("0.0.0.0", port))
            return True
        except OSError:
            return False


def lan_address():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            s.connect(("192.0.2.1", 9))  # UDP: só escolhe a rota, nada é enviado
            return s.getsockname()[0]
        except OSError:
            return "127.0.0.1"


def timezone():
    target = os.path.realpath("/etc/localtime")
    return target.split("/zoneinfo/", 1)[1] if "/zoneinfo/" in target else "Etc/UTC"


def os_info():
    info = {}
    with open("/etc/os-release") as f:
        for line in f:
            key, _, value = line.strip().partition("=")
            info[key] = value.strip('"')
    with open("/proc/meminfo") as f:
        memory = int(f.readline().split()[1]) * 1024
    return {"name": info.get("PRETTY_NAME", "Linux"), "id": info.get("ID"),
            "version": info.get("VERSION_ID"), "arch": os.uname().machine, "memory": memory,
            "cpus": os.cpu_count(), "hostname": socket.gethostname()}


# ---------------------------------------------------------------- placa de vídeo

def parse_lspci(text):
    """Lê `lspci -nn` e devolve as placas de vídeo de fabricantes conhecidos."""
    found = []
    for line in text.splitlines():
        m = re.match(r"\S+ [^\[]*\[03\d\d\]: (.*) \[([0-9a-f]{4}):[0-9a-f]{4}\]", line)
        if m and m[2] in GPU_VENDORS:
            found.append({"vendor": GPU_VENDORS[m[2]], "name": m[1]})
    return found


def render_node(vendor):
    for node in sorted(glob.glob("/sys/class/drm/renderD*")):
        try:
            with open(node + "/device/vendor") as f:
                if GPU_VENDORS.get(f.read().strip().removeprefix("0x")) == vendor:
                    return "/dev/dri/" + os.path.basename(node)
        except OSError:
            continue
    return None


def nvidia_driver_ready():
    if not shutil.which("nvidia-smi"):
        return False
    try:
        return run(["nvidia-smi", "-L"], check=False).returncode == 0
    except WizardError:  # uma placa com defeito pode deixar o comando sem resposta
        return False


def nvidia_outdated():
    """O driver foi atualizado depois que o servidor ligou? O antigo segue em uso, e nenhum container abre a placa até reiniciar."""
    try:
        with open(NVIDIA_LOADED) as f:
            loaded = f.read().strip()
        with open(UPTIME) as f:
            started = time.time() - float(f.read().split()[0])
        installed = [os.path.realpath(link) for link in glob.glob(NVIDIA_LIBRARIES)]
        # Se o servidor já reiniciou e as versões continuam diferentes, reiniciar de novo não resolve.
        return bool(installed) and all(not path.endswith(f".so.{loaded}") and os.stat(path).st_ctime > started for path in installed)
    except OSError:  # sem driver ou no meio da troca dele
        return False


def nvidia_runtime_ready():
    out = run(["docker", "info", "--format", "{{json .Runtimes}}"], check=False)
    return out.returncode == 0 and '"nvidia"' in out.stdout


def gpus():
    if not shutil.which("lspci"):
        return []
    found = parse_lspci(run(["lspci", "-nn"]).stdout)
    for g in found:
        if g["vendor"] == "nvidia":
            g["driver"] = nvidia_driver_ready()
            g["ready"] = g["driver"] and nvidia_runtime_ready()
        else:
            g["device"] = render_node(g["vendor"])
            g["ready"] = bool(g["device"])
    return found
