#!/usr/bin/env python3
"""Percorre a página em um navegador de verdade, da primeira pergunta ao painel.

Uso: browser.py <pasta das capturas> [--vpn arquivo.conf] [--gpu] [--axe axe.min.js]
O navegador roda em um container; as imagens das telas ficam na pasta indicada.
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
IMAGE = "hwtest-browser"
PLAYWRIGHT = "1.56.0"
PORT = 28200
OLD_SONARR = "lscr.io/linuxserver/sonarr:4.0.15"
PASSWORD, NEW_PASSWORD = "uma senha 'dificil' $9", "outra \"nova\" #2 é\\ñ"
# A primeira instalação para uma vez, com o Deluge já pronto. A placa é de mentira: a página a sugere em qualquer servidor.
STOPS_ONCE = """
from homelab_wizard import system
from homelab_wizard.errors import WizardError
from homelab_wizard.installer import Installer
do, stopped = Installer._do, []
def stop_once(self, config, name):
    if name == "sonarr" and not stopped:
        stopped.append(name)
        raise WizardError("app_timeout", 502, app=name)
    return do(self, config, name)
Installer._do = stop_once
system.gpus = lambda: [dict(vendor="nvidia", name="NVIDIA", driver=True, ready=True)]
"""


def host():
    from run import Ntfy, Sandbox, pull
    p = argparse.ArgumentParser()
    p.add_argument("out")
    p.add_argument("--vpn")
    p.add_argument("--gpu", action="store_true", help="escolhe a placa NVIDIA; sem isso usa o processador")
    p.add_argument("--axe", help="axe-core, para conferir a acessibilidade de cada tela")
    a = p.parse_args()
    out = os.path.abspath(a.out)
    os.makedirs(out, exist_ok=True)
    subprocess.run(["docker", "build", "-q", "-t", IMAGE, "-"], check=True, stdout=subprocess.DEVNULL, text=True,
                   input=f"FROM mcr.microsoft.com/playwright/python:v{PLAYWRIGHT}-noble\n"
                         f"RUN pip install -q --break-system-packages playwright=={PLAYWRIGHT}\n")
    box = Sandbox("hwui", PORT)
    box.setup = Ntfy.SETUP + STOPS_ONCE
    with Ntfy():
        try:
            pull(OLD_SONARR)
            code = box.start()
            subprocess.run(["docker", "tag", OLD_SONARR, OLD_SONARR.split(":")[0] + ":latest"], check=True)
            env = {"CODE": code, "WORK": box.work, "PHONE": Ntfy.URL, "GPU": "1" if a.gpu else ""}
            os.makedirs(f"{box.work}/ocupada/sonarr")
            os.makedirs(f"{box.work}/antiga/jellyfin/data")
            if a.vpn:
                shutil.copy(a.vpn, f"{box.work}/wg.conf")
            if a.axe:
                shutil.copy(a.axe, f"{box.work}/axe.min.js")
            return subprocess.run(["docker", "run", "--rm", "--network", "host", "--ipc", "host", "--user",
                                   f"{os.getuid()}:{os.getgid()}", "-e", "HOME=/tmp", *sum((["-e", f"{k}={v}"] for k, v in env.items()), []),
                                   "-v", f"{HERE}:/e2e:ro", "-v", f"{out}:/out", "-v", f"{box.work}:/work:ro", "-v", f"{box.work}/ocupada/sonarr:/config",
                                   IMAGE, "python3", "/e2e/browser.py"], timeout=1800).returncode
        finally:
            box.clean()


class Page:
    def __init__(self, playwright):
        self.errors, self.failures = [], 0
        browser = playwright.chromium.launch()
        self.g = browser.new_context(viewport={"width": 1280, "height": 860}, locale="pt-BR").new_page()
        self.g.set_default_timeout(15000)
        self.g.on("console", lambda m: self.errors.append(m.text) if m.type in ("error", "warning") else None)
        self.g.on("pageerror", lambda e: self.errors.append(str(e)))
        self.g.goto(f"http://127.0.0.1:{PORT}/")

    def check(self, name, ok, detail=""):
        self.failures += not ok
        print(("ok     " if ok else "FALHOU ") + name, "" if ok else detail, flush=True)

    def title(self, text, seconds=15):
        self.g.get_by_role("heading", level=1, name=text).wait_for(timeout=seconds * 1000)

    def shot(self, name):
        time.sleep(0.3)
        self.g.screenshot(path=f"/out/{name}.png", full_page=True)
        # O navegador escreve na tela qualquer valor que escape de uma condição.
        stray = self.g.evaluate("""() => { const w = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT), found = [];
            while (w.nextNode()) if (/^(0|false|null|undefined|NaN|\\[object.*)$/.test(w.currentNode.data.trim())) found.push(w.currentNode.data);
            return found; }""")
        if stray:
            self.check(f"nenhum valor solto em {name}", False, stray)
        if os.path.exists("/work/axe.min.js"):
            with open("/work/axe.min.js") as f:
                self.g.evaluate(f.read())  # a página não aceita scripts de fora, mas o depurador sim
            found = self.g.evaluate("axe.run().then((r) => r.violations.map((v) => `${v.id}: ${v.nodes[0].html}`))")
            self.check(f"acessibilidade: {name}", not found, found)

    def click(self, name):
        self.g.get_by_role("button", name=name, exact=True).first.click()

    def refused(self, name, text):
        self.click("Continuar")
        self.g.get_by_role("alert").first.wait_for()
        time.sleep(1)  # uma verificação em andamento não pode repetir a mensagem
        shown = self.g.get_by_role("alert").all_inner_texts()
        self.check(name, len(shown) == 1 and text in shown[0], shown)

    def pick(self, role, name, on=True, group=None):
        place = self.g.get_by_role("radiogroup", name=group) if group else self.g
        place.get_by_role(role, name=name).set_checked(on)

    def picked(self, group):
        """O começo da linha marcada em uma lista de opções."""
        return self.g.get_by_role("radiogroup", name=group).locator("label:has(:checked) strong").inner_text()

    def fits(self, name):
        self.check(f"{name}: sem rolagem lateral", not self.g.evaluate("document.documentElement.scrollWidth > innerWidth"))

    def summary(self):
        """As respostas, como a revisão as mostra."""
        self.title("Tudo certo")
        return " ".join(self.g.locator("dl.summary").inner_text().split())

    def installed(self, where):
        """Espera a instalação acabar em `where`; uma falha dela encerra o teste com a mensagem da tela."""
        started = time.time()
        while time.time() - started < 900:
            if self.g.get_by_role("heading", level=1, name=where).count():
                return self.check(f"instalado em {time.time() - started:.0f}s", True)
            if self.g.get_by_role("heading", level=1, name=re.compile("parou")).count():
                break
            time.sleep(0.5)
        self.shot("falha")
        raise SystemExit("FALHOU instalação: " + self.g.inner_text("main")[:900])


def flow(p):
    g, work, vpn = p.g, os.environ["WORK"], os.path.exists("/work/wg.conf")
    p.title("Digite o código")
    g.get_by_label("Código").fill("errado")
    g.keyboard.press("Enter")
    g.get_by_role("alert").wait_for()
    g.get_by_label("Código").fill(os.environ["CODE"].lower())
    g.keyboard.press("Enter")
    p.title("Vamos montar")
    p.shot("01-servidor")
    p.click("Continuar")

    p.title("Onde ficam")
    g.get_by_label("Pasta das mídias").fill("/etc/x")
    p.refused("pasta do sistema recusada", "pertence ao sistema")
    g.get_by_label("Pasta das mídias").fill(work + "/data")
    g.keyboard.press("Tab")
    g.get_by_text("será criada").wait_for()
    g.get_by_text("Pasta de configuração dos serviços").click()
    g.get_by_label("Pasta de configuração", exact=True).fill(work + "/ocupada")  # o container deste navegador grava em uma pasta dela
    p.refused("pasta de ajustes de outro programa recusada", "já guarda os ajustes dele em " + work)
    p.shot("02-ajustes-de-outro")
    g.get_by_label("Pasta de configuração", exact=True).fill(work + "/antiga")
    g.keyboard.press("Tab")
    g.get_by_text(work + "/antiga já tem ajustes de Jellyfin").wait_for()
    p.shot("02-ajustes-antigos")
    g.get_by_label("Pasta de configuração", exact=True).fill(work + "/appdata")
    g.keyboard.press("Tab")
    p.shot("02-midias")
    p.check("avisos da pasta sem repetição", g.get_by_text(work + "/data será criada").count() == 1)
    p.check("e sem o da outra pasta de ajustes", g.get_by_text("já tem ajustes").count() == 0)
    p.click("Continuar")

    p.title("Quais serviços")
    p.check("animes vêm junto das séries", g.get_by_role("radio", name="Junto das séries").is_checked())
    p.pick("radio", "Em pasta própria")
    p.pick("checkbox", "Lidarr", False)
    ports = ["deluge", "prowlarr", "sonarr", "radarr", "jellyfin", "seerr", "sonarr_anime", "lidarr", "bazarr"]
    for i, name in enumerate(ports):
        g.locator(f"#port-{name}").fill(str(PORT + 1 + (2 if name == "radarr" else i)))
    if not vpn:
        g.get_by_text("Porta dos torrents").click()
        g.locator("#port-torrent").fill(str(PORT + 50))
    p.refused("porta repetida recusada", "Radarr")
    p.click("Trocar por portas livres")
    p.shot("03-servicos")
    p.click("Continuar")

    p.title("Como proteger")
    p.pick("radio", "Escolher o provedor")
    fields = {}
    for name in ("mullvad", "nordvpn", "windscribe"):
        g.get_by_label("Provedor", exact=True).select_option(name)
        fields[name] = [g.get_by_label(x).count() for x in ("Endereço do WireGuard", "Chave pré-compartilhada")]
    p.check("campos de cada provedor", fields == {"mullvad": [1, 0], "nordvpn": [0, 0], "windscribe": [1, 1]}, fields)
    if vpn:
        p.pick("radio", "Arquivo do WireGuard")
        g.locator("input[type=file]").set_input_files("/work/wg.conf")
        p.click("Testar VPN")
        g.get_by_text("A VPN conectou").wait_for(timeout=60000)
    else:
        p.pick("radio", "Sem VPN")
    p.shot("04-vpn")
    p.click("Continuar")

    p.title("Qual qualidade")
    kinds = ("Filmes", "Séries e animes")
    p.check("Full HD vem marcado", [p.picked(k) for k in kinds] == ["Full HD (1080p)"] * 2)
    p.check("cada linha diz quanto cabe", g.get_by_text(re.compile("^Cabem (menos|cerca) de")).count() == 6)
    p.pick("radio", "Só o processador")
    for kind in kinds:
        p.pick("radio", "4K (2160p)", group=kind)
        p.check(f"{kind}: aviso de 4K sem placa", g.get_by_text("pode travar ao converter 4K").count() == 1)
        p.pick("radio", "Full HD (1080p)", group=kind)
        p.check(f"{kind}: sem 4K, sem aviso", g.get_by_text("pode travar ao converter 4K").count() == 0)
    p.pick("radio", "4K (2160p)", group="Filmes")
    p.check("legendado vem marcado", g.get_by_role("radio", name="Legendado").is_checked())
    p.check("com o Bazarr, nada a avisar", g.get_by_text("Sem o Bazarr").count() == 0)
    for on, warnings in ((False, 1), (True, 0)):
        p.click("Serviços")
        p.title("Quais serviços")
        p.pick("checkbox", "Bazarr", on)
        p.click("Vídeo e áudio")
        p.title("Qual qualidade")
        p.check(f"aviso de legendas com o Bazarr {'ligado' if on else 'desligado'}", g.get_by_text("Sem o Bazarr").count() == warnings)
    p.pick("radio", "Dublado")
    p.check("avisa que dublado depende de sites com conta", g.get_by_text("espere achar poucos títulos dublados").count() == 1)
    p.shot("05-qualidade")
    if os.environ["GPU"]:
        p.pick("radio", "Usar a placa NVIDIA")
    p.click("Continuar")

    p.title("Crie sua conta")
    g.get_by_label("Usuário").fill("engano")
    g.get_by_label("Senha").fill("curta")
    p.refused("senha curta recusada", "10 caracteres")
    g.get_by_label("Senha").fill("uma senha por engano")
    p.click("Continuar")
    first = p.summary()
    p.check("revisão mostra qualidade e áudio", "dos filmes 4K (2160p) Qualidade das séries Full HD (1080p) Áudio e legenda Dublado" in first, first)
    p.shot("06-revisao")
    p.click("Instalar")
    p.title("A instalação parou", 900)  # a primeira vez baixa tudo
    p.check("parou no Sonarr, com o Deluge pronto", g.locator("li.failed").inner_text().startswith("Configurar Sonarr"), g.inner_text("main")[:900])
    p.shot("07-parou")

    p.click("Mudar respostas")
    for title in ("Vamos montar", "Onde ficam", "Quais serviços", "Como proteger", "Qual qualidade"):
        p.title(title)
        p.click("Continuar")
    p.title("Crie sua conta")
    g.get_by_label("Usuário").fill("teste")
    g.get_by_label("Senha").fill(PASSWORD)
    p.click("Continuar")
    again = p.summary()
    p.check("só muda o que a pessoa trocou", again == first.replace("engano", "teste"), (first, again))
    p.click("Instalar")
    p.title("Montando")
    time.sleep(6)
    p.shot("07-instalando")
    p.installed("Onde procurar?")

    g.locator(".pick .choice").first.wait_for(timeout=60000)
    p.check("explica onde achar dublados", g.get_by_text("Você escolheu ver dublado").count() == 1)
    p.shot("08-indexers")
    p.click("Ir para o painel")
    panel(p)
    alerts(p)
    change(p)
    update(p)
    password(p)
    failed(p)


def panel(p):
    g = p.g
    p.title("Seu media server")
    g.locator(".apps li").first.wait_for()
    p.shot("09-painel")
    p.click("Registros")
    g.locator("dialog pre").wait_for()
    p.click("Fechar")
    g.set_viewport_size({"width": 390, "height": 800})
    p.fits("painel no celular")
    p.shot("10-painel-celular")


def alerts(p):
    """Ativa os avisos no celular, recebe um de teste e desativa. As quedas de verdade ficam em alerts.py."""
    g = p.g
    section = g.locator("section", has=g.get_by_role("heading", name="Avisos no celular"))
    p.check("avisos desligados de início", "pode avisar você" in section.inner_text(), section.inner_text())
    p.click("Ativar avisos")
    section.locator("code").wait_for()
    topic = section.locator("code").inner_text()
    p.check("mostra o tópico e como usar", re.fullmatch(r"homelab-\w{5}-\w{5}", topic)
            and section.get_by_role("link", name="Android").is_visible(), topic)
    p.check("o leitor de tela vai para a seção", g.evaluate("document.activeElement.innerText") == "Avisos no celular")
    p.click("Enviar aviso de teste")
    section.get_by_text("Enviado.").wait_for()
    received = g.request.get(f"{os.environ['PHONE']}/{topic}/json?poll=1").text().splitlines()
    titles = [json.loads(line).get("title") for line in received]  # se o disco deste computador estiver quase cheio, chega também esse aviso
    p.check("o aviso de teste chega", titles.count("Aviso de teste") == 1, received)
    p.fits("avisos no celular")
    p.shot("20-avisos-celular")
    g.reload()
    section.get_by_text("Ativados.").wait_for()
    p.check("ao voltar, o tópico é o mesmo e as instruções ficam recolhidas",
            section.locator("code").text_content() == topic and not section.locator("code").is_visible())
    p.click("Desativar")
    p.shot("21-avisos-desativar")
    dialog(p, "Desativar")
    section.get_by_role("button", name="Ativar avisos").wait_for()
    p.check("desativados", section.locator("code").count() == 0)


def change(p):
    """Muda a configuração pelo painel, no celular: separa o Sonarr de animes e baixa a qualidade das séries."""
    g = p.g
    p.click("Mudar configuração")
    p.title("Onde ficam")
    p.fits("mídias no celular")
    p.click("Continuar")
    p.title("Quais serviços")
    p.check("lembra a pasta própria", g.get_by_role("radio", name="Em pasta própria").is_checked())
    p.pick("radio", "Em um Sonarr separado")
    p.check("explica o que acontece com os animes de antes", g.get_by_text("vale para os próximos animes").count() == 1)
    p.check("explica o pedido de animes", g.get_by_text("abra “Avançado”").count() == 1)
    p.fits("serviços no celular")
    p.shot("11-servicos-celular")
    p.click("Continuar")
    p.title("Como proteger")
    p.click("Continuar")
    p.title("Qual qualidade")
    p.check("lembra as duas qualidades", [p.picked(k) for k in ("Filmes", "Séries e animes")] == ["4K (2160p)", "Full HD (1080p)"])
    p.pick("radio", "HD (720p)", group="Séries e animes")
    p.check("lembra o áudio escolhido", g.get_by_role("radio", name="Dublado").is_checked())
    p.check("avisa que o Jellyfin acompanha a mudança", g.get_by_text("Se você mudar a escolha").count() == 1)
    p.pick("radio", "Legendado")
    p.check("explica o que muda na biblioteca", g.get_by_text("continua como está").count() == 1)
    p.fits("qualidade no celular")
    p.shot("12-qualidade-celular")
    p.click("Continuar")
    p.title("Crie sua conta")
    g.get_by_label("Senha atual").fill("errada demais")
    p.refused("senha errada recusada", "Não confere")
    g.get_by_label("Senha atual").fill(PASSWORD)
    p.click("Continuar")
    p.title("Tudo certo")
    p.click("Aplicar mudanças")
    p.installed("Seu media server")
    g.locator(".apps li").first.wait_for()
    p.check("Sonarr Animes no painel", g.locator(".apps li", has_text="Sonarr Animes").count() == 1)
    g.set_viewport_size({"width": 1280, "height": 860})
    p.shot("13-painel-final")


def dialog(p, button):
    p.g.locator("dialog").get_by_role("button", name=button, exact=True).click()


def update(p):
    """O Sonarr instalado é de uma versão antiga (host() cuida disso): atualiza e depois volta."""
    g = p.g
    text = g.locator("section", has=g.get_by_role("heading", name="Backups")).inner_text()
    p.check("sem backups ainda", text.strip().endswith("quando você atualizar os serviços."), text)
    p.click("Atualizar serviços")
    p.shot("14-atualizar-pergunta")
    dialog(p, "Cancelar")
    p.click("Atualizar serviços")
    dialog(p, "Atualizar serviços")
    p.title("Atualizando os serviços")
    time.sleep(1)
    p.shot("15-atualizando")
    p.installed("Seu media server")
    p.check("avisa que atualizou", g.get_by_text("Serviços atualizados.").count() == 1)
    row = g.locator("section li", has_text="Antes de atualizar")
    row.wait_for()
    p.check("backup na lista", "Sonarr" in row.inner_text(), row.inner_text())
    g.set_viewport_size({"width": 390, "height": 800})
    p.fits("backups no celular")
    p.shot("16-backups-celular")
    g.set_viewport_size({"width": 1280, "height": 860})
    p.click("Voltar para este ponto")
    p.check("não fala de senha, que é a mesma", "A senha" not in g.locator("dialog").inner_text())
    p.shot("17-voltar-pergunta")
    dialog(p, "Voltar para este ponto")
    p.title("Voltando à versão anterior")
    p.installed("Seu media server")
    p.check("avisa que voltou", g.get_by_text("tudo voltou a ser como antes").count() == 1)
    p.shot("18-voltou")


def password(p):
    """Troca a senha pelo celular, entra com a nova e volta a um backup de antes da troca."""
    g, window = p.g, p.g.locator("dialog")
    old, new = (window.get_by_label(name) for name in ("Senha atual", "Senha nova"))
    g.set_viewport_size({"width": 390, "height": 800})
    p.click("Trocar senha")
    p.check("o cursor já está na senha atual", old.evaluate("(e) => e === document.activeElement"))
    p.shot("22-trocar-senha")
    p.check("a pergunta cabe no celular", window.evaluate("(d) => d.scrollWidth <= d.clientWidth"))
    for current, chosen, message in (("errada demais", NEW_PASSWORD, "Não confere"), (PASSWORD, "curta", "10 caracteres"),
                                     (PASSWORD, PASSWORD, "igual à atual")):
        old.fill(current)
        new.fill(chosen)
        g.keyboard.press("Enter")
        window.get_by_role("alert").filter(has_text=message).wait_for()
        p.check(f"recusada: {message}", window.get_by_role("alert").count() == 1)
    p.shot("23-senha-recusada")
    new.fill(NEW_PASSWORD)
    dialog(p, "Mostrar")
    p.check("mostra o que foi digitado", new.get_attribute("type") == "text" and new.input_value() == NEW_PASSWORD)
    dialog(p, "Ocultar")
    p.check("e esconde de novo", new.get_attribute("type") == "password")
    new.press("Enter")
    p.title("Trocando a senha")
    p.fits("troca no celular")
    p.shot("24-trocando")
    p.installed("Seu media server")
    p.check("avisa que trocou", g.get_by_text("Senha trocada neste painel e em todos os serviços.").count() == 1)
    p.shot("25-senha-trocada")
    p.click("Sair")
    p.title("Entrar no painel")
    g.get_by_label("Usuário").fill("teste")
    g.get_by_label("Senha").fill(PASSWORD)
    g.keyboard.press("Enter")
    g.get_by_role("alert").wait_for()
    g.get_by_label("Senha").fill(NEW_PASSWORD)
    g.keyboard.press("Enter")
    p.title("Seu media server")
    p.check("só a nova entra", True)
    g.set_viewport_size({"width": 1280, "height": 860})
    p.click("Voltar para este ponto")
    p.check("avisa que a senha volta junto", g.locator("dialog").get_by_text("A senha também volta a ser a daquele momento").count() == 1)
    p.shot("26-voltar-com-a-senha-antiga")
    dialog(p, "Voltar para este ponto")
    p.title("Voltando à versão anterior")
    p.installed("Seu media server")
    p.check("e que ela voltou", g.get_by_text("A senha voltou a ser a que você usava").count() == 1)
    unfinished(p)
    missing_disk(p)
    card(p)


def missing_disk(p):
    """O disco das mídias some e volta, com respostas inventadas; vm.py e alerts.py testam o caso real."""
    g = p.g
    real = g.request.get(f"http://127.0.0.1:{PORT}/api/panel").json()
    now = dict(real)
    g.route("**/api/panel", lambda r: r.fulfill(json=now))
    g.route("**/api/panel/disk", lambda r: r.fulfill(status=502, json={"error": "disk_refused", "params": {"detail": "unknown filesystem"}}))

    def show(heading, services="waiting", **disk):
        """A tela com o disco em uma situação; sem nenhuma, ele está no lugar."""
        media = [s | {"state": services} if s["name"] in ("deluge", "sonarr", "radarr", "jellyfin", "bazarr", "lidarr") else s for s in real["services"]]
        away = {"use": "data", "path": "/mnt/filmes/data", "disk": "/mnt/filmes", "detail": None, "repair": None, **disk}
        now.update(real | {"services": media, "missing": [away] if disk else [], "storage": None if disk else real["storage"]})
        g.reload()
        p.title("Seu media server")
        g.get_by_text(heading).first.wait_for()
    g.set_viewport_size({"width": 390, "height": 800})
    show("Veja se o cabo", state="gone")
    note = g.get_by_role("alert").filter(has_text="O disco das mídias não está disponível: /mnt/filmes.")
    p.check("o painel diz que o disco sumiu e quem está parado", "ficam parados: Deluge," in note.inner_text(), note.inner_text())
    p.check("e não diz que está tudo certo, nem que os serviços têm problema",
            g.get_by_text("a mesma senha deste painel").count() + g.get_by_text("Com problema").count() == 0)
    p.check("quem espera pelo disco não tem botão de reiniciar", g.get_by_role("button", name="Reiniciar").count() == len(
        [s for s in now["services"] if s["state"] != "waiting"]))
    p.check("sem disco, não há o que montar", g.get_by_role("button", name="Montar o disco").count() == 0)
    p.fits("disco sumido no celular")
    p.shot("29-disco-sumiu")
    repair = "sudo ntfsfix -d /dev/disk/by-uuid/066FEEA3783593F2"
    show("não abriu", state="refused", detail="wrong fs type, bad option, bad superblock on /dev/sda1", repair=repair)
    p.check("mostra como reparar o disco", g.locator("pre.code").first.inner_text() == repair)
    p.fits("disco com defeito no celular")
    p.shot("30-disco-nao-abre")
    p.click("Montar o disco")
    g.get_by_text("unknown filesystem").wait_for()
    p.check("se ainda não abrir, o botão continua ali", g.get_by_role("button", name="Montar o disco").is_enabled())
    p.errors = [e for e in p.errors if "status of 502" not in e]  # a recusa inventada acima
    g.set_viewport_size({"width": 1280, "height": 860})
    show("conferindo", state="checking")
    p.shot("31-conferindo-disco")
    show("a mesma senha deste painel", services="returning")
    p.check("de volta, os serviços aparecem ligando, e não com problema", (g.get_by_text("iniciando").count(), g.get_by_role("alert").count()) == (
        len([s for s in now["services"] if s["state"] == "returning"]), 0), g.inner_text("main")[:400])
    for route in ("**/api/panel", "**/api/panel/disk"):
        g.unroute(route)
    g.route("**/api/panel", lambda r: r.fulfill(content_type="application/json", body='{"services": ['))  # a conexão caiu no meio da resposta
    lost = g.get_by_text("O servidor não respondeu")
    lost.wait_for()
    g.unroute("**/api/panel")
    lost.wait_for(state="detached")
    p.check("uma resposta cortada vale como falta de conexão, e o painel se recupera", g.get_by_text("a mesma senha deste painel").count() == 1)


def card(p):
    """O driver da NVIDIA que espera o servidor reiniciar, com respostas inventadas; update.py testa o caso com serviços de verdade."""
    g = p.g
    ask = lambda path: g.request.get(f"http://127.0.0.1:{PORT}/api/{path}").json()  # noqa: E731
    real, session, system, asked = ask("panel"), ask("session"), ask("system"), []
    now = dict(real)
    g.route("**/api/panel", lambda r: r.fulfill(json=now))
    g.route("**/api/reboot", lambda r: (asked.append(1), r.fulfill(json={"ok": True})))  # o pedido nunca sai do navegador

    def show(problem, state, text):
        now.update(real | {"card": problem, "services": [s | {"state": state} if s["name"] == "jellyfin" else s for s in real["services"]]})
        g.reload()
        p.title("Seu media server")
        g.get_by_text(text).first.wait_for()
    row = g.locator(".apps li", has=g.get_by_role("link", name="Jellyfin", exact=True))
    all_good, broken, button = (g.get_by_text("a mesma senha deste painel"), g.get_by_text("Com problema"),
                                g.get_by_role("button", name="Reiniciar servidor", exact=True))
    g.set_viewport_size({"width": 390, "height": 800})
    show("reboot", "running", "Falta reiniciar o servidor.")
    note = g.get_by_role("status").filter(has_text="Falta reiniciar o servidor.")
    p.check("o painel pede o reinício e diz que o Jellyfin segue no ar", "continua funcionando" in note.inner_text() and button.count() == 1, note.inner_text())
    p.check("os serviços continuam bem", (all_good.count(), broken.count()) == (1, 0))
    p.check("só o Jellyfin fica sem o botão de reiniciar", (row.get_by_role("button").all_inner_texts(),
            g.locator(".apps").first.get_by_role("button", name="Reiniciar").count()) == (["Registros"], len(real["services"]) - 1))
    p.fits("aviso da placa no celular")
    p.shot("32-placa-espera-reinicio")
    show("failed", "no_card", "não está respondendo")
    p.check("se a placa não volta, não oferece outro reinício", (button.count(), all_good.count(), broken.count()) == (0, 0, 0))
    p.check("e o Jellyfin aparece esperando por ela", "esperando a placa" in row.inner_text(), row.inner_text())
    p.shot("33-placa-nao-responde")
    show("reboot", "no_card", "O Jellyfin parou")
    p.check("parado, o aviso é um problema", g.get_by_role("alert").filter(has_text="só volta a ligar quando o servidor reiniciar").count() == 1)
    for answer, title in (("Cancelar", "Seu media server"), ("Reiniciar servidor", "Reiniciando o servidor")):
        p.click("Reiniciar servidor")
        p.check("avisa de quem está assistindo", g.locator("dialog").get_by_text("vai ser interrompido").count() == 1)
        p.shot("34-reiniciar-pergunta")
        dialog(p, answer)
        p.title(title)
        p.check(f"{answer}: pedidos de reinício", len(asked) == (answer != "Cancelar"), asked)
    p.check("o leitor de tela acompanha", g.evaluate("document.activeElement.innerText") == "Reiniciando o servidor")
    p.fits("reiniciando no celular")
    p.shot("35-reiniciando")
    g.wait_for_timeout(4000)  # ainda desligando, ele responde
    g.route("**/api/session", lambda r: r.abort())
    g.wait_for_timeout(4000)
    p.check("enquanto o servidor não volta, a página espera", g.locator("h1").inner_text() == "Reiniciando o servidor")
    g.route("**/api/session", lambda r: r.fulfill(json=session | {"authenticated": False, "method": "password"}))
    p.title("Entrar no painel")
    g.unroute("**/api/session")
    g.unroute("**/api/panel")

    # O mesmo botão, quando é a instalação que pede: na primeira, a página volta a pedir o código.
    g.set_viewport_size({"width": 1280, "height": 860})
    steps = [{"id": "check", "status": "done"}, {"id": "gpu", "status": "reboot"}, {"id": "folders", "status": "pending"}]
    g.route("**/api/install?*", lambda r: r.fulfill(json={"phase": "reboot", "running": False, "kind": "install", "steps": steps, "log": [], "error": None}))
    for applied, text in ((True, "pede seu usuário e sua senha"), (False, "pede o código de instalação de novo")):
        g.route("**/api/session", lambda r: r.fulfill(json=session | {"phase": "reboot"}))
        g.route("**/api/system", lambda r: r.fulfill(json=system | {"applied": applied}))
        g.reload()
        p.title("Falta reiniciar o servidor")
        p.check(f"na volta, a página {text}", text in g.locator(".intro").inner_text(), g.locator(".intro").inner_text())
    p.shot("36-instalacao-pede-reinicio")
    p.click("Reiniciar servidor")
    p.title("Reiniciando o servidor")
    p.check("a instalação também pede o reinício", len(asked) == 2 and text in g.locator(".intro").inner_text())
    # Com a tela do celular apagada, a página não vê que o servidor saiu do ar.
    g.route("**/api/session", lambda r: r.fulfill(json=session | {"authenticated": False, "installed": False, "method": "code"}))
    p.title("Digite o código de instalação")
    for route in ("**/api/install?*", "**/api/system", "**/api/reboot", "**/api/session"):
        g.unroute(route)
    g.reload()
    p.title("Seu media server")
    p.errors = [e for e in p.errors if "ERR_FAILED" not in e]  # o servidor que não respondia, acima


def unfinished(p):
    """A troca que parou no meio, com respostas inventadas; password.py testa o caso real."""
    g = p.g
    g.set_viewport_size({"width": 390, "height": 800})
    steps = [{"id": n, "status": s} for n, s in (("deluge", "done"), ("sonarr", "done"), ("radarr", "failed"), ("prowlarr", "pending"),
                                                 ("bazarr", "pending"), ("jellyfin", "pending"))]
    state = {"phase": "done", "running": False, "kind": "password", "steps": steps, "log": [],
             "error": {"error": "app_timeout", "params": {"app": "radarr"}}}
    real = g.request.get(f"http://127.0.0.1:{PORT}/api/panel").json()
    g.route("**/api/panel", lambda r: r.fulfill(json=real | {"password_pending": True}))
    g.route("**/api/panel/password/finish", lambda r: r.fulfill(json={"ok": True}))
    g.route("**/api/install?*", lambda r: r.fulfill(json=state))
    g.reload()
    p.title("Seu media server")
    g.get_by_text("A troca de senha não terminou.").wait_for()
    p.check("com a troca pela metade, não diz que a senha é uma só", g.get_by_text("a mesma senha deste painel").count() == 0)
    p.fits("troca pela metade no celular")
    p.shot("27-troca-pela-metade")
    p.click("Terminar a troca")
    p.title("A troca de senha parou")
    p.check("mostra onde parou", g.locator(".progress .failed").inner_text().startswith("Radarr"), g.locator(".progress").inner_text())
    p.check("e só ele em vermelho", (g.locator(".unit .led.fail").count(), g.locator(".unit .led.off").count()) == (1, 0))
    p.shot("28-troca-parou")
    for route in ("**/api/panel", "**/api/panel/password/finish", "**/api/install?*"):
        g.unroute(route)
    p.click("Ir para o painel")
    p.title("Seu media server")
    g.set_viewport_size({"width": 1280, "height": 860})


def failed(p):
    """A tela de quando a versão nova não funciona, com respostas inventadas; update.py testa o caso real."""
    g = p.g
    steps = [{"id": n, "status": s, "note": None} for n, s in
             (("update_pull", "done"), ("backup", "done"), ("start", "done"), ("update_check", "failed"))]
    state = {"phase": "done", "running": False, "kind": "update", "steps": steps, "log": [],
             "error": {"error": "update_unhealthy", "params": {"services": "sonarr radarr"}}}
    g.route("**/api/panel/update", lambda r: r.fulfill(json={"ok": True}))
    g.route("**/api/install?*", lambda r: r.fulfill(json=state))
    p.click("Atualizar serviços")
    dialog(p, "Atualizar serviços")
    p.title("A atualização parou")
    p.check("diz quais serviços não voltaram", g.get_by_text("Não voltaram a responder: Sonarr, Radarr.").count() == 1)
    p.check("e os mostra em vermelho", g.locator(".unit .led.fail").count() == 2 and g.locator(".unit .led.off").count() == 0)
    p.shot("19-atualizacao-falhou")
    p.click("Voltar à versão anterior")
    p.check("oferece o backup", g.locator("dialog").get_by_text("Voltar para").count() > 0)
    dialog(p, "Cancelar")
    p.click("Ir para o painel")
    p.title("Seu media server")


def inside():
    from playwright.sync_api import sync_playwright
    with sync_playwright() as playwright:
        p = Page(playwright)
        try:
            flow(p)
        except Exception:
            p.shot("falha")
            raise
        # Senhas, portas e pastas recusadas de propósito aparecem no console como 4xx.
        unexpected = [e for e in p.errors if "status of 4" not in e]
        p.check("console sem erros", not unexpected, unexpected)
        print("falhas:", p.failures)
        return p.failures > 0


if __name__ == "__main__":
    sys.exit(inside() if os.environ.get("CODE") else host())
