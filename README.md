# Homelab Wizard

Uma página web que monta um media server completo em um Ubuntu Server recém-instalado. Ela pergunta onde ficam as mídias, quais serviços você quer e como proteger os downloads. Depois instala tudo, conecta os serviços entre si e vira um painel.

## Instalar

No servidor:

```bash
curl -fsSL https://raw.githubusercontent.com/claudiomarks/homelab-wizard/main/install.sh | sudo bash
```

Ou, com o repositório clonado:

```bash
sudo bash install.sh
```

O script instala o Docker, se faltar, e mostra um endereço e um código. Abra o endereço em outro computador da mesma rede e digite o código. Rodar o script de novo atualiza a ferramenta sem mexer nos serviços.

Requisitos: Ubuntu Server 22.04 ou mais novo, x86_64 e um usuário comum além do root.

## O que ele instala

| Serviço | Para quê | |
| --- | --- | --- |
| Deluge | Baixa os torrents | base |
| Prowlarr e FlareSolverr | Sites de busca | base |
| Sonarr e Radarr | Séries e filmes | base |
| Jellyfin | Onde você assiste | base |
| Seerr | Onde a família faz pedidos | base |
| Gluetun | VPN dos downloads | se você usar VPN |
| Sonarr Animes, Lidarr e Bazarr | Animes, músicas e legendas | opcional |
| Watchtower | Atualização automática ([fork mantido](https://github.com/nicholas-fedor/watchtower)) | opcional |

A configuração inclui:

- login único em todos os serviços;
- Deluge como cliente de download, com uma label por serviço;
- pastas raiz, bibliotecas do Jellyfin e perfil de legendas;
- Prowlarr ligado a cada serviço, com os indexers públicos que você escolher;
- aceleração de vídeo por NVIDIA, Intel ou AMD.

## Como funciona

- **VPN:** com ela ligada, Deluge, Prowlarr e FlareSolverr usam a rede do Gluetun. Se o túnel cair, eles ficam sem internet e o resto continua funcionando.
- **Pastas:** downloads e bibliotecas ficam sob a mesma raiz, montada como `/data` em todos os containers. Por isso os arquivos entram na biblioteca por hardlink, sem ocupar espaço em dobro.
- **Discos:** a ferramenta monta discos já formatados e os registra em `/etc/fstab`, com cópia de segurança do arquivo. Ela nunca formata nem apaga.
- **Stack:** os arquivos ficam em `/opt/stacks/media-server`. Se já existir uma stack ali que não foi criada por ela, a instalação para sem alterar nada.
- **Repetição:** se uma etapa falhar, o botão "Tentar de novo" refaz as etapas sem perder o que já está pronto.

## Segurança

O serviço roda como root, porque precisa montar discos, instalar drivers e controlar o Docker. Trate o acesso ao painel como acesso ao servidor:

- ele só responde a endereços de rede local e do Tailscale. **Não abra a porta 7575 no roteador**;
- o tráfego é HTTP, sem criptografia, como nos próprios serviços. Use em uma rede em que você confia;
- a senha em texto é apagada quando a instalação termina; fica só o hash. As chaves de API e a credencial da VPN ficam em arquivos que só o root lê.

## Comandos

| Comando | O que faz |
| --- | --- |
| `sudo homelab-wizard code` | Gera um código novo para entrar, inclusive se você esquecer a senha |
| `sudo journalctl -u homelab-wizard` | Mostra os registros da ferramenta |
| `sudo bash install.sh --uninstall` | Remove a ferramenta; serviços e mídias ficam |

O código dá acesso ao painel, mas mudar a configuração ainda exige a senha original, porque os serviços a usam.

Variáveis aceitas pelo `install.sh`: `HOMELAB_WIZARD_PORT` (padrão 7575), `HOMELAB_WIZARD_REPO` e `HOMELAB_WIZARD_REF`.

## Desenvolvimento

Python com a biblioteca padrão e PyYAML, e JavaScript sem etapa de build. Os textos ficam em `homelab_wizard/web/i18n/pt-BR.json`.

```bash
python3 -m unittest discover -s tests            # rápido, sem Docker
tests/e2e/install-in-container.sh 24.04          # install.sh em um Ubuntu com systemd
tests/e2e/fake-vpn.sh up /tmp/wg.conf            # servidor WireGuard descartável
python3 tests/e2e/run.py --vpn /tmp/wg.conf --keep   # instalação real, em projeto Docker separado
python3 tests/e2e/verify.py                      # confere cada serviço por dentro
python3 tests/e2e/run.py --clean && tests/e2e/fake-vpn.sh down
```

Os testes não cobrem a instalação do driver NVIDIA nem a montagem de um disco físico.

A fonte Barlow é distribuída sob a [SIL Open Font License](homelab_wizard/web/fonts/OFL.txt).
