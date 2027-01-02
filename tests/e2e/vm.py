#!/usr/bin/env python3
"""Do Ubuntu Server recém-instalado ao painel, em uma máquina virtual com um disco USB que some e volta e queda de energia.

É o único teste em que o install.sh instala o Docker, o assistente roda como root e as portas e pastas são as
padrão. A máquina vive em um container e some com ele. Com /dev/kvm leva poucos minutos; sem ele, a emulação é
umas dez vezes mais lenta. Uso: vm.py [22.04|24.04|26.04] [--vpn arquivo.conf] [--keep]
"""
import argparse
import hashlib
import os
import re
import subprocess
import sys
import time
import urllib.request

from run import PASSWORD, ROOT, USER, Api, follow

NAME = "hwtest-vm"
STACK = "homelab-wizard"  # o nome padrão
IMAGES = os.path.expanduser("~/.cache/homelab-wizard-e2e/ubuntu")
PAGE, SSH = 28400, 28401
KVM = os.path.exists("/dev/kvm")
SLOW = 1 if KVM else 10  # a emulação estoura qualquer prazo pensado para um computador
# O QEMU das versões anteriores do Ubuntu derruba o Sonarr e o Lidarr quando emula o processador.
DOCKERFILE = """FROM ubuntu:26.04
RUN apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends \
 qemu-system-x86 qemu-utils cloud-image-utils openssh-client >/dev/null
"""
# Três discos: o do sistema, um USB para as mídias e um sem formatação, que a ferramenta não pode tocar.
START = r"""set -e; mkdir /vm; cd /vm
ssh-keygen -q -t ed25519 -N '' -f key
printf '#cloud-config\nssh_authorized_keys: ["%s"]\n' "$(cat key.pub)" > user-data
cloud-localds seed.img user-data
qemu-img create -q -f qcow2 -b /ubuntu.img -F qcow2 system.qcow2 60G
qemu-img create -q -f qcow2 media.qcow2 60G
qemu-img create -q -f qcow2 blank.qcow2 60G
exec qemu-system-x86_64 -accel kvm -accel tcg,thread=multi -cpu max -smp "$CPUS" -m 6G -device qemu-xhci -display none \
  -serial file:serial.log -monitor unix:monitor,server,nowait \
  -nic "user,model=virtio-net-pci,hostfwd=tcp:127.0.0.1:$SSH-:22,hostfwd=tcp:127.0.0.1:$PAGE-:7575" \
  -drive file=system.qcow2,if=none,id=system,cache=unsafe -device virtio-blk-pci,drive=system,bootindex=0 \
  -drive file=seed.img,if=virtio,format=raw -drive file=blank.qcow2,if=virtio,cache=unsafe \
  -blockdev qcow2,node-name=media,file.driver=file,file.filename=media.qcow2 -device $MEDIA"""
MEDIA = "usb-storage,drive=media,id=media,serial=media,removable=off"
DISK = "/dev/disk/by-id/usb-QEMU_QEMU_HARDDISK_media-0:0"
NEED_MEDIA = {"deluge", "sonarr", "radarr", "jellyfin", "lidarr", "bazarr"}
MONITOR = """import socket, sys
s = socket.socket(socket.AF_UNIX); s.connect("/vm/monitor"); s.settimeout(30)
for text in ("", sys.argv[1] + "\\n"):
    s.sendall(text.encode()); answer = b""
    while not answer.endswith(b"(qemu) "): answer += s.recv(999)
if b"Error" in answer: sys.exit(answer.decode())
"""
failures = 0


def check(name, ok, detail=""):
    global failures
    failures += not ok
    print(("ok     " if ok else "FALHOU ") + name, "" if ok else detail, flush=True)
    return ok


def until(call, seconds):
    """Repete até `call` devolver algo verdadeiro; quem responde pode estar desligado no começo."""
    end = time.monotonic() + seconds * SLOW
    while True:
        try:
            if value := call():
                return value
        except (OSError, KeyError, subprocess.TimeoutExpired):
            pass
        if time.monotonic() > end:
            return None
        time.sleep(1)


def ubuntu(version):
    """Imagem oficial do Ubuntu Server, baixada uma vez e conferida."""
    name, path = f"ubuntu-{version}-server-cloudimg-amd64.img", f"{IMAGES}/{version}.img"
    if not os.path.exists(path):
        os.makedirs(IMAGES, exist_ok=True)
        site = f"https://cloud-images.ubuntu.com/releases/{version}/release/"
        with urllib.request.urlopen(site + "SHA256SUMS", timeout=60) as r:
            wanted = next(x.split()[0] for x in r.read().decode().splitlines() if x.endswith(name))
        digest = hashlib.sha256()
        with urllib.request.urlopen(site + name, timeout=60) as r, open(path + ".new", "wb") as f:
            while block := r.read(1 << 20):
                digest.update(block)
                f.write(block)
        if digest.hexdigest() != wanted:
            raise SystemExit(f"FALHOU: a imagem do Ubuntu {version} veio corrompida")
        os.replace(path + ".new", path)
    return path


class Machine:
    def start(self, version):
        self.stop()
        subprocess.run(["docker", "build", "-q", "-t", NAME, "-"], input=DOCKERFILE, text=True, check=True, stdout=subprocess.DEVNULL)
        subprocess.run(["docker", "run", "-d", "--name", NAME, *(["--device", "/dev/kvm"] if KVM else []), "--cpu-shares", "128",
                        "--network", "host", "-e", f"PAGE={PAGE}", "-e", f"SSH={SSH}", "-e", f"MEDIA={MEDIA}", "-e", f"CPUS={min(os.cpu_count(), 6)}",
                        "-v", f"{ubuntu(version)}:/ubuntu.img:ro", NAME, "bash", "-c", START], check=True, stdout=subprocess.DEVNULL)

    def stop(self):
        subprocess.run(["docker", "rm", "-f", NAME], capture_output=True)

    def sh(self, command, stdin=None, timeout=60):
        """Roda como o usuário comum da máquina. Devolve (código, saída)."""
        p = subprocess.run(["docker", "exec", "-i", NAME, "ssh", "-q", "-i", "/vm/key", "-o", "StrictHostKeyChecking=no",
                            "-o", "UserKnownHostsFile=/dev/null", "-o", "ConnectTimeout=20", "-p", str(SSH), "ubuntu@127.0.0.1", command],
                           stdin=stdin or subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout * SLOW)
        return p.returncode, p.stdout.decode(errors="replace").strip()

    def boot_id(self):
        code, out = self.sh("cat /proc/sys/kernel/random/boot_id")
        return out if code == 0 else None

    def monitor(self, *commands):
        """Mexe no computador, e não no sistema que roda nele."""
        for command in commands:
            subprocess.run(["docker", "exec", NAME, "python3", "-c", MONITOR, command], check=True, timeout=60)
            time.sleep(5)  # o sistema leva um instante para soltar um disco

    def power_cut(self):
        """Corta a energia. Na volta, falta o disco das mídias. Devolve o que espera o servidor ligar."""
        before = self.boot_id()
        self.sh("sync")
        self.monitor("stop", "system_reset", "device_del media", "cont")  # congelado, para o sistema não ver o disco sair
        return lambda: until(lambda: (now := self.boot_id()) and now != before, 90)

    def plug(self):
        """Conecta o disco. Às vezes o sistema da máquina não o vê chegar; como faria uma pessoa, conecta de novo."""
        for _ in range(3):
            self.monitor(f"device_add {MEDIA}")
            if until(lambda: self.sh(f"test -e {DISK}")[0] == 0, 60):
                return
            print("       o sistema não viu o disco:", " | ".join(self.sh("sudo dmesg | tail -n 8")[1].splitlines()), flush=True)
            self.monitor("device_del media")
        raise SystemExit("FALHOU: a máquina virtual não conecta o disco")


def install_sh(vm):
    """O que a pessoa faz no terminal. Devolve o código que abre a página."""
    sent = subprocess.Popen(["tar", "-C", ROOT, "--exclude=__pycache__", "-cz", "install.sh", "homelab_wizard", "tests"], stdout=subprocess.PIPE)
    assert vm.sh("mkdir wizard && tar -xz -C wizard", stdin=sent.stdout)[0] == 0
    code, out = vm.sh("sudo bash wizard/install.sh", timeout=600)
    print("       " + out.replace("\n", "\n       "))
    found = re.search(r"http://([0-9.]+):7575\s+Código de instalação: (\S+)", out)
    if not check("install.sh mostra o endereço e o código", code == 0 and found):
        raise SystemExit(1)
    check("o endereço é o da rede", found[1] == vm.sh("hostname -I")[1].split()[0], found[1])
    check("o painel e o Docker ligam com o servidor", vm.sh("systemctl is-enabled homelab-wizard docker")[1].split() == ["enabled"] * 2)
    return found[2]


def set_up(vm, code, conf):
    """O que a pessoa faz na página: monta um disco que veio de outro computador e instala os serviços nele."""
    assert vm.sh(f"echo ',,L' | sudo sfdisk -q {DISK} && sudo udevadm settle && sudo mkfs.ext4 -q -L filmes {DISK}-part1 && sudo udevadm settle")[0] == 0
    api = Api(PAGE)
    assert api("POST", "/api/login", {"code": code}).get("ok")
    system = api("GET", "/api/system")
    disks = {d["label"]: d for d in system["disks"]["available"]}
    check("vê o disco formatado e o vazio", disks.keys() == {"filmes", ""} and disks[""].get("needs_format"), disks)
    check("o dono das mídias é quem usou o sudo", (system["config"]["puid"], system["config"]["pgid"]) == (1000, 1000))
    mounted = api("POST", "/api/disks/mount", {"uuid": disks["filmes"]["uuid"], "name": "filmes"})
    check("monta o disco", mounted.get("path") == "/mnt/filmes", mounted)
    config = {"timezone": "America/Sao_Paulo", "paths": {"data": "/mnt/filmes/data"}, "username": USER, "password": PASSWORD,
              "vpn": {"enabled": bool(conf), "mode": "file"}}
    if conf:
        with open(conf) as f:
            config["vpn_credentials"] = {"conf": f.read()}
    saved = api("PUT", "/api/config", config)
    assert "compose" in saved, saved
    for _ in range(1 if KVM else 6):  # sem aceleração, uma etapa pode estourar o prazo dela
        end = follow(api)
        if end["phase"] == "done":
            break
    if not check("a instalação termina", end["phase"] == "done", end["error"]):
        raise SystemExit(1)
    return api


def everything_up(vm, api):
    """O painel aceita a senha e todos os serviços atendem; ligado, um container ainda pode estar iniciando."""
    services = panel(api)["services"]
    ports = " ".join(str(s["port"]) for s in services if s["port"])
    answer = "curl -s -o /dev/null -m 20 -w '%{http_code}' http://127.0.0.1:$p | grep -q '^[1-4]'"
    return (all(s["state"] == "running" and s["health"] in ("", "healthy") for s in services)
            and vm.sh(f"for p in {ports}; do {answer} || exit 1; done")[0] == 0)


def panel(api):
    if not api("GET", "/api/session")["authenticated"]:
        api("POST", "/api/login", {"username": USER, "password": PASSWORD})
    return api("GET", "/api/panel")


def waiting(vm, api):
    """Sem o disco, param os serviços das mídias, e só eles."""
    states = {s["name"]: s["state"] for s in panel(api)["services"]}
    out = vm.sh("sudo docker ps -a --format '{{.State}} {{.Label \"com.docker.compose.service\"}}'")[1].split()
    stopped = {name for state, name in zip(out[::2], out[1::2]) if state != "running"}
    return stopped == NEED_MEDIA == {n for n, s in states.items() if s == "waiting"}


def sees_media(vm):
    code, out = vm.sh("set -- $(sudo docker ps -q --filter volume=/mnt/filmes/data); [ $# -gt 3 ] && "
                      "for c; do sudo docker exec $c ls -d /data/torrents || exit 1; done")
    return check("e todos enxergam o disco", code == 0, out)


def verify(vm):
    """O verify.py de sempre, dentro da máquina e com as pastas padrão no lugar das de teste."""
    work = f"/root/.cache/homelab-wizard-e2e/{STACK}"
    code, out = vm.sh(f"sudo mkdir -p {work} && sudo ln -sfn /var/lib/homelab-wizard {work}/state && "
                      f"sudo ln -sfn /opt/stacks/media-server {work}/stack && sudo python3 wizard/tests/e2e/verify.py {STACK}", timeout=300)
    print("       " + out.replace("\n", "\n       "))
    return code == 0


def main():
    p = argparse.ArgumentParser()
    p.add_argument("version", nargs="?", choices=["22.04", "24.04", "26.04"], default="24.04")
    p.add_argument("--vpn")
    p.add_argument("--keep", action="store_true", help=f"deixa a máquina ligada; remova com docker rm -f {NAME}")
    a = p.parse_args()
    vm = Machine()
    print("aceleração:", "sim" if KVM else "não; vai demorar", flush=True)
    try:
        vm.start(a.version)
        if not until(vm.boot_id, 90):
            screen = subprocess.run(["docker", "exec", NAME, "tail", "-n", "5", "/vm/serial.log"], capture_output=True, text=True).stdout
            raise SystemExit("FALHOU: a máquina virtual não ligou: " + " ".join(screen.split())[-300:])
        vm.sh("cloud-init status --wait", timeout=120)
        api = set_up(vm, install_sh(vm), a.vpn)
        check("cada serviço está configurado", verify(vm))
        # O disco demora mais do que o Docker levaria para subir, e menos do que o minuto e meio em que o systemd desiste dele.
        back = vm.power_cut()
        time.sleep(45 if KVM else 75)
        vm.plug()
        check("a energia cai, e o disco demora", back())
        check("tudo volta sozinho", until(lambda: everything_up(vm, api), 180), panel(api))
        sees_media(vm)

        check("a energia cai, e o disco não volta", vm.power_cut()())
        check("os serviços das mídias esperam por ele, e os outros ligam", until(lambda: waiting(vm, api), 240), panel(api))
        lost = panel(api)["missing"]
        check("o painel diz que ele sumiu", [(m["state"], m["disk"]) for m in lost] == [("gone", "/mnt/filmes")], lost)
        check("nada foi criado no lugar dele", vm.sh("ls -A /mnt/filmes") == (0, ""), vm.sh("ls -RA /mnt/filmes")[1])
        vm.plug()
        check("o disco aparece, e tudo volta sozinho", until(lambda: everything_up(vm, api), 180), panel(api))
        sees_media(vm)

        # Um compartilhamento, por exemplo, mantém a pasta aberta, e o sistema não consegue desmontar o disco que saiu.
        assert vm.sh("sudo systemd-run -q sh -c 'cd /mnt/filmes/data && exec sleep infinity'")[0] == 0
        vm.monitor("device_del media")
        check("o cabo sai com o disco em uso, e os serviços das mídias param", until(lambda: waiting(vm, api), 180), panel(api))
        vm.plug()
        check("o cabo volta, e tudo também", until(lambda: everything_up(vm, api), 180), panel(api))
        sees_media(vm)

        # Uma pasta estragada, como a que uma queda durante uma gravação pode deixar.
        code, out = vm.sh("sudo mkdir /mnt/filmes/estragada && sync && sudo umount /mnt/filmes")
        check("a pessoa desmonta o disco, e os serviços das mídias param", code == 0 and until(lambda: waiting(vm, api), 180), out or panel(api))
        code, out = vm.sh(f"D={DISK}-part1; B=$(sudo debugfs -R 'blocks /estragada' $D 2>/dev/null) && sudo udevadm settle && "
                          "sudo dd if=/dev/urandom of=$D bs=4096 seek=$B count=1 conv=fsync && sudo debugfs -w -R 'ssv state 2' $D && sudo udevadm settle")
        assert code == 0, out
        vm.monitor("device_del media")
        vm.plug()  # o sistema só confere o disco de novo quando ele é reconectado
        until(lambda: panel(api)["missing"][0]["state"] == "refused", 60)
        lost, answer = panel(api)["missing"][0], api("POST", "/api/panel/disk")
        check("ele não abre, e o painel diz como reparar", (answer.get("error"), lost["state"]) == ("disk_refused", "refused")
              and "INCONSISTENCY" in lost["detail"] and lost["repair"].startswith("sudo fsck -y /dev/"), (answer, lost))
        vm.sh(lost["repair"], timeout=300)
        check("reparado, o botão monta, e tudo volta", api("POST", "/api/panel/disk").get("ok") and until(lambda: everything_up(vm, api), 180), panel(api))
        sees_media(vm)
        check("cada serviço continua configurado", verify(vm))
    finally:
        if not a.keep:
            vm.stop()
    print("falhas:", failures)
    return bool(failures)


if __name__ == "__main__":
    sys.exit(main())
