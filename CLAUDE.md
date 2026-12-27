# Homelab Wizard

Página web que monta um media server em um Ubuntu Server recém-instalado e depois vira o painel dele. O público é iniciante: qualquer pessoa, não só o autor. Nada específico de um servidor (pastas, IPs, provedor de VPN, placa de vídeo) pode ficar fixo no código.

## Comandos

```bash
python3 -m unittest discover -s tests        # rápido, sem Docker nem root; rode a cada mudança
python3 -m homelab_wizard serve --state-dir /caminho/estado --stack-dir /caminho/stack \
  --project teste --port 28000 --host 127.0.0.1   # roda local, sem root
python3 -m homelab_wizard code --state-dir /caminho/estado   # código para entrar
docker run --rm -v "$PWD:/w:ro" -w /w koalaman/shellcheck:stable install.sh tests/e2e/*.sh
```

Testes com Docker de verdade, quando a mudança afeta compose, apps, VPN ou `install.sh`:

```bash
tests/e2e/fake-vpn.sh up /caminho/wg.conf
python3 tests/e2e/run.py --vpn /caminho/wg.conf --keep && python3 tests/e2e/verify.py
python3 tests/e2e/run.py --clean && tests/e2e/fake-vpn.sh down
tests/e2e/install-in-container.sh 24.04      # e 22.04, 26.04
python3 tests/e2e/browser.py /caminho/telas --vpn /caminho/wg.conf   # página inteira em um navegador
python3 tests/e2e/providers.py               # ao mexer em provedores ou credenciais de VPN
```

## Mapa

- `install.sh`: instala Docker, copia o app para `/opt/homelab-wizard` e cria o serviço systemd (root).
- `homelab_wizard/catalog.py`: serviços, imagens, portas, qualidades e provedores de VPN. Comece por aqui para adicionar um serviço.
- `compose.py`: gera `compose.yaml` e `.env`. `installer.py`: etapas da instalação. `settings.py`: valida o que vem da página.
- `system.py`: discos, pastas, portas e GPU. `vpn.py`: lê o `.conf` do WireGuard.
- `server.py`: HTTP e rotas. `auth.py`: código, senha e sessões. `state.py`: estado em `/var/lib/homelab-wizard`.
- `apps/`: configura cada app pela API dele.
- `web/`: JavaScript sem build. `setup.js` são os passos, `run.js` a instalação e o painel, `rack.js` o desenho do servidor.

## Regras

- **Dependências:** só a biblioteca padrão do Python e PyYAML; nada de pip, npm ou etapa de build. O código precisa rodar no Python 3.10 (Ubuntu 22.04).
- **Discos:** nunca formatar, particionar ou apagar. O `fstab` só muda depois de um `mount` bem-sucedido e volta ao original se algo falhar.
- **Stack dos outros:** nunca sobrescrever um compose sem a marca `# Gerado pelo homelab-wizard`. Não usar `container_name`, para não colidir com containers existentes.
- **Etapas repetíveis:** cada `step_*` roda de novo após uma falha ou ao mudar a configuração. Procure antes de criar.
- **Segredos:** ficam em `secrets.json` e `.env` (0600), nunca no `compose.yaml`, nos registros ou na resposta da API. Valor sensível novo entra em `Installer._sensitive()`.
- **Senha em texto:** existe só durante a instalação e é apagada no fim.
- **Rotas:** toda rota nova exige sessão, salvo motivo forte; um teste confere isso.
- **Página:** use `el()`, que insere texto como texto. Nunca `innerHTML`. A CSP proíbe script e estilo inline.
- **Textos:** todos em `web/i18n/pt-BR.json`. Erro novo é `WizardError("codigo")` com a chave `error.codigo`; um teste confere. O texto diz o que houve e o que fazer.

## O que não é óbvio

- Com VPN, Deluge, Prowlarr e FlareSolverr usam `network_mode: service:gluetun`. Os outros containers os acham em `gluetun:<porta>`, e as portas são publicadas pelo gluetun.
- Ligar ou desligar a VPN, ou trocar portas entre serviços, muda o dono de uma porta. O Docker recusa a troca a quente; por isso existe `release_ports()`.
- Cada qualidade tem um perfil próprio no Sonarr e no Radarr. Não edite um perfil existente ao mudar a escolha: os títulos presos a ele seriam baixados de novo.
- A ordem e os nomes das qualidades diferem entre Sonarr e Radarr (o Radarr não informa a resolução do DVD). Monte o perfil a partir de `/qualityprofile/schema`.
- O Seerr nunca escolhe entre dois Sonarr: pedidos de anime vão para o servidor padrão.
- O gluetun termina quando recusa a configuração; `vpn_error()` mostra o motivo que ele deu.
- O Deluge só aceita labels com `a-z`, `0-9` e `-`: `sonarr_anime` vira `sonarr-anime`.
- A página do Deluge só reconecta ao daemon após reiniciar se `default_daemon` estiver definido.
- O Seerr recusa `POST /settings/main` com campos somente leitura: envie só o que muda.
- `docker compose pull --policy missing` baixa `latest` de novo mesmo assim. Em uma máquina com outras stacks, isso move as tags locais; `run.py --clean` as restaura.
- O Watchtower usa escopo próprio para nunca atualizar containers de outras stacks.
- Dois gluetun com a mesma chave WireGuard derrubam um ao outro. Não rode duas stacks de teste com o mesmo `wg.conf`.

## Sem cobertura de teste

Instalação do driver NVIDIA com reinício, montagem de disco físico, aceleração Intel e AMD, conexão com provedores de VPN reais, Watchtower em uso e ARM. Diga isso ao mudar essas partes.
