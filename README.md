# Homelab Wizard

[![Testes](https://github.com/claudiomarks/homelab-wizard/actions/workflows/testes.yml/badge.svg)](https://github.com/claudiomarks/homelab-wizard/actions/workflows/testes.yml)

Uma página web que monta um media server completo em um Ubuntu Server recém-instalado. Ela pergunta onde ficam as mídias, quais serviços você quer, em que qualidade baixar, se você prefere dublado ou legendado e como proteger os downloads. Depois instala tudo, conecta os serviços entre si e vira um painel.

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

Requisitos: Ubuntu Server 22.04, 24.04 ou 26.04, x86_64 e um usuário comum além do root.

## O que ele instala

| Serviço | Para quê | |
| --- | --- | --- |
| Deluge | Baixa os torrents | base |
| Prowlarr e FlareSolverr | Sites de busca | base |
| Sonarr e Radarr | Séries e filmes | base |
| Jellyfin | Onde você assiste | base |
| Seerr | Onde a família faz pedidos | base |
| Gluetun | VPN dos downloads | se você usar VPN |
| Lidarr e Bazarr | Músicas e legendas | opcional |
| Sonarr Animes | Um segundo Sonarr só para animes | opcional, desligado por padrão; [há outro jeito de separar](#como-funciona) |
| Watchtower | Atualização automática ([fork mantido](https://github.com/nicholas-fedor/watchtower)) | opcional |

A configuração inclui:

- login único em todos os serviços;
- Deluge como cliente de download, com uma label por serviço;
- pastas raiz, bibliotecas do Jellyfin e perfil de legendas;
- perfil de qualidade e de idioma no Sonarr, no Radarr e no Seerr, um para filmes e outro para séries;
- áudio e legenda preferidos no Jellyfin;
- Prowlarr ligado a cada serviço, com os indexers públicos que você escolher;
- aceleração de vídeo por NVIDIA, Intel ou AMD.

## Como funciona

- **VPN:** com ela ligada, Deluge, Prowlarr e FlareSolverr usam a rede do Gluetun. Se o túnel cair, eles ficam sem internet e o resto continua funcionando.
- **Qualidade:** HD (720p), Full HD (1080p) ou 4K (2160p), uma para filmes e outra para séries e animes. Dá para ter filmes em 4K sem que as séries, que somam muitos episódios, ocupem o disco todo.
  - Se um título não existir na qualidade escolhida, vem a mais próxima abaixo, que é trocada quando a melhor aparecer. Cópias integrais de Blu-ray (remux) ficam de fora pelo tamanho.
  - Mudar a escolha vale para os próximos títulos. Os que já estão na biblioteca não são baixados de novo e seguem no perfil de antes, inclusive nos episódios novos de cada série. Para mudar um deles, troque o perfil no Radarr ou no Sonarr.
- **Dublado ou legendado:** vale para os próximos títulos. O Jellyfin já abre cada um com o áudio e a legenda da sua escolha.
  - *Legendado*, o padrão: áudio original, com legenda em português. Versões que só têm a dublagem são recusadas.
  - *Dublado:* o áudio em português vale mais que a resolução. Se só houver o original, ele vem com legenda e é trocado quando a versão dublada aparecer.
  - Dublado depende de onde você procura. Os sites brasileiros que o Prowlarr conhece quase sempre pedem conta; sem uma, espere achar poucos títulos. O Radarr pesquisa também pelo nome do filme em português, mas o Sonarr só acha séries e animes cujo lançamento usa o nome original ou em inglês.
  - A preferência no Jellyfin vale para a conta criada na instalação e só é gravada quando a escolha muda: ajustes seus são respeitados. Em outras contas, escolha nas configurações do próprio Jellyfin.
  - Quem instalou antes da versão 0.5.0 continua como estava. Quando você aplicar qualquer mudança pelo painel, o Sonarr passa a recusar versões só dubladas; o Jellyfin só muda se você trocar a escolha.
- **Animes:** você escolhe entre três formas. Mudar depois vale para os próximos animes; os que já estão na biblioteca não são movidos.
  - *Junto das séries*, o padrão.
  - *Em pasta própria:* o Seerr reconhece os animes e os manda para a pasta certa, e o Jellyfin ganha a biblioteca Animes.
  - *Em um Sonarr separado:* para quem quer ajustes próprios. Em cada pedido no Seerr, é preciso escolher o servidor em "Avançado", e o Bazarr não busca legendas para ele.
- **Pastas:** downloads e bibliotecas ficam sob a mesma raiz, montada como `/data` em todos os containers. Por isso os arquivos entram na biblioteca por hardlink, sem ocupar espaço em dobro.
- **Discos:** a ferramenta monta discos já formatados e os registra em `/etc/fstab`, com cópia de segurança do arquivo. Ela nunca formata nem apaga. Se você for formatar um disco para o servidor, prefira ext4: um NTFS pode precisar de reparo depois de uma queda de energia.
- **Queda de energia:** quando o servidor liga, os serviços voltam sozinhos. Se o disco das mídias demorar, o Docker espera por ele até um minuto e meio, para que nenhum serviço encontre a biblioteca vazia. Se ele não aparecer, ver [Quando um disco some](#quando-um-disco-some).
- **Placa NVIDIA:** o Ubuntu atualiza o driver sozinho, e o novo só entra em uso quando o servidor reinicia. Até lá, o Jellyfin continua funcionando, mas não ligaria de novo se parasse. O painel avisa e mostra um botão para reiniciar o servidor. Enquanto isso não acontece, ele não atualiza os serviços nem volta a um backup, porque os dois param o Jellyfin.
- **Atualizar:** o botão "Atualizar serviços" baixa as versões novas, para os serviços, faz um backup e só então atualiza. Se algo quebrar, "Voltar para este ponto" devolve as versões, os ajustes e as opções daquele momento. Ver [Backups](#backups).
- **Stack:** os arquivos ficam em `/opt/stacks/media-server`. No Docker, ela se chama `homelab-wizard`, ou `media-server` para quem instalou antes da versão 0.9.0.
- **Outras stacks:** se uma delas já usar essa pasta ou esse nome, ou se outro container já guardar os ajustes dele na pasta de configuração que você escolheu, a ferramenta para antes de alterar qualquer coisa e diz o que fazer. Se a pasta de configuração tiver ajustes de uma instalação antiga, a página avisa, e você decide se quer aproveitá-los.
- **Repetição:** se uma etapa falhar, o botão "Tentar de novo" refaz as etapas sem perder o que já está pronto.

## Backups

Antes de cada atualização, a ferramenta guarda em `/var/lib/homelab-wizard/backups` os bancos de dados e ajustes de cada serviço e a configuração do painel. As versões antigas dos serviços ficam guardadas no próprio Docker. Ficam os 2 backups mais recentes.

- **O que não entra:** filmes, séries, músicas e downloads. Cache, capas e registros também ficam de fora, mas continuam no lugar quando você volta.
- **O que se perde ao voltar:** o que mudou nos serviços depois do backup, como títulos adicionados e episódios marcados como vistos. Se você trocou a senha nesse meio tempo, ela também volta a ser a de antes.
- **Quanto demora:** os serviços ficam parados durante a cópia, de alguns segundos a um ou dois minutos. O mais lento costuma ser o Jellyfin, que organiza o banco de dados antes de desligar. Sem versão nova, nada para.
- **Se faltar energia no meio:** ao ligar, a ferramenta termina ou desfaz a operação sozinha.
- **Watchtower:** ele atualiza por conta própria, sem backup. Ao voltar para um backup, ele é desligado, para não trazer a versão com problema de volta.

Os backups ficam no mesmo servidor: protegem de uma atualização ruim, não de um disco com defeito. Eles contêm senhas e chaves, e só o root consegue lê-los.

## Quando um disco some

Um cabo solto, uma queda de energia ou um defeito podem tirar do ar o disco das mídias. Os serviços que dependem dele param, para que nenhum trabalhe com a biblioteca vazia, e o painel diz o que houve. Quando o disco volta, a ferramenta o monta e religa tudo sozinha. A biblioteca e os downloads continuam como estavam.

- **O que para:** Deluge, Sonarr, Radarr, Lidarr, Bazarr e Jellyfin. O resto segue ligado. Se os ajustes dos serviços ficam em outro disco e é ele que some, param todos.
- **Se o disco está conectado e não abre:** o painel mostra o motivo e, em discos NTFS ou ext4, o comando de reparo. Acontece quando a energia cai ou o cabo sai durante uma gravação, principalmente em discos NTFS, o formato do Windows. O que estava sendo gravado naquela hora pode se perder.
  - *NTFS:* o comando faz só o básico. Para uma verificação completa, ligue o disco em um computador com Windows e use o `chkdsk`.
  - *ext4:* o que for recuperado sem o nome vai para a pasta `lost+found` do disco.
- **Se o disco quebrou:** monte outro e escolha a pasta nova em "Mudar configuração".
- **Se você desmontou o disco:** ele continua desmontado até você clicar em "Montar o disco", reconectar o cabo ou reiniciar o servidor.
- **Se você montou o disco à mão:** a ferramenta só monta de novo os que estão em `/etc/fstab`, como os que ela mesma montou. Um disco fora dali também some quando o servidor reinicia, e nesse caso ela só percebe a falta se a pasta deixar de existir.

## Avisos no celular

O botão "Ativar avisos", no painel, faz o servidor avisar você de três problemas:

- **A VPN caiu:** o aviso sai uns 5 minutos depois, porque o Gluetun costuma reconectar sozinho antes disso. Quando ela volta, vem outro.
- **Um disco sumiu:** o aviso sai em até dois minutos, e vem outro quando ele volta e os serviços ligam. Ver [Quando um disco some](#quando-um-disco-some).
- **Um disco está quase cheio:** restam menos de 50 GB, ou menos de 10% em discos com menos de 500 GB. Vale para o disco das mídias e para o do sistema. O aviso só se repete se o espaço livre cair à metade ou se o disco voltar a encher depois de uma limpeza.

Eles chegam pelo [ntfy](https://ntfy.sh), um aplicativo gratuito e de código aberto para Android e iPhone, sem cadastro. O painel mostra o que digitar no aplicativo.

- **Privacidade:** os avisos passam pelo ntfy.sh, um serviço de terceiros, que os guarda por 12 horas. Eles não citam títulos, endereços nem senhas. Quem souber o nome do tópico também os recebe; por isso ele é sorteado. Para trocar de tópico, desative e ative de novo.
- **O que não gera aviso:** se o servidor ficar sem energia ou sem internet, ele não consegue enviar nada.

## Senha

A mesma senha abre o painel e todos os serviços. O botão "Trocar senha", no painel, muda em todos de uma vez, em alguns segundos e sem desligar nada.

- **O que pede a senha nova:** no Jellyfin, a TV, o celular e os outros aparelhos que usam a sua conta. Outros navegadores abertos neste painel também saem. Nos outros serviços, uma página que já estava aberta continua aberta.
- **Outras contas:** quem você cadastrou no Jellyfin ou no Seerr continua com a própria senha.
- **Troque sempre pelo painel:** se você mudar a senha direto no Deluge ou no Jellyfin, a ferramenta deixa de entrar neles, e nem a troca nem "Mudar configuração" funcionam até a senha voltar a ser a mesma.
- **Se algo falhar:** antes de começar, a ferramenta confere se todos podem receber a senha nova; se um não puder, nada muda. Se um serviço cair no meio, o painel mostra o botão "Terminar a troca". Depois de uma queda de energia, ela termina sozinha.

Se você esqueceu a senha, `sudo homelab-wizard code` abre o painel, mas a troca ainda pede a senha atual: o Deluge e o Jellyfin só aceitam uma nova de quem conhece a antiga.

## Segurança

O serviço roda como root, porque precisa montar discos, instalar drivers e controlar o Docker. Trate o acesso ao painel como acesso ao servidor:

- ele só responde a endereços de rede local e do Tailscale. **Não abra a porta 7575 no roteador**;
- o tráfego é HTTP, sem criptografia, como nos próprios serviços. Use em uma rede em que você confia;
- a senha em texto só fica no servidor durante uma instalação ou uma troca de senha. Depois, a ferramenta guarda só o hash. As chaves de API e a credencial da VPN ficam em arquivos que só o root lê.

## Comandos

| Comando | O que faz |
| --- | --- |
| `sudo homelab-wizard code` | Gera um código novo para entrar, inclusive se você esquecer a senha |
| `sudo journalctl -u homelab-wizard` | Mostra os registros da ferramenta |
| `sudo bash install.sh --uninstall` | Remove a ferramenta; serviços e mídias ficam |

O código dá acesso ao painel, mas mudar a configuração ou a senha ainda exige a [senha atual](#senha), porque os serviços a usam.

Variáveis aceitas pelo `install.sh`: `HOMELAB_WIZARD_PORT` (padrão 7575), `HOMELAB_WIZARD_REPO` e `HOMELAB_WIZARD_REF`.

## Desenvolvimento

Python com a biblioteca padrão e PyYAML, e JavaScript sem etapa de build. Os textos ficam em `homelab_wizard/web/i18n/pt-BR.json`.

Cada mudança passa pelos testes em máquinas do GitHub. Eles se repetem toda segunda-feira, porque uma versão nova de um serviço pode quebrar a instalação sem nada mudar aqui. Para rodá-los no seu computador:

```bash
python3 -m unittest discover -s tests            # rápido, sem Docker
tests/e2e/install-in-container.sh 24.04          # install.sh em um Ubuntu com systemd
tests/e2e/fake-vpn.sh up /tmp/wg.conf            # servidor WireGuard descartável
python3 tests/e2e/vm.py 24.04 --vpn /tmp/wg.conf # do Ubuntu recém-instalado ao painel, em uma máquina virtual que perde a energia e o disco
python3 tests/e2e/run.py --vpn /tmp/wg.conf --keep   # instalação real, em projeto Docker separado
python3 tests/e2e/verify.py                      # confere cada serviço por dentro
python3 tests/e2e/browser.py /tmp/telas          # percorre a página em um navegador e guarda as telas
python3 tests/e2e/update.py                      # atualiza versões antigas reais, volta, quebra, derruba e troca o driver da placa
python3 tests/e2e/audio.py                       # o que "dublado" e "legendado" baixariam, com um site de busca falso
python3 tests/e2e/providers.py                   # o gluetun aceita o que geramos para cada provedor?
python3 tests/e2e/alerts.py --vpn /tmp/wg.conf   # derruba a VPN, enche um disco, some com as pastas e confere os avisos
python3 tests/e2e/password.py                    # muda a conta durante a instalação e troca a senha, com quedas no meio
python3 tests/e2e/run.py --clean && tests/e2e/fake-vpn.sh down
```

Os testes não cobrem o driver da NVIDIA em uma placa de verdade, discos físicos (só virtuais), pastas da rede, a conexão com provedores de VPN reais, o Watchtower em uso nem a chegada de um aviso a um celular de verdade.

A fonte Barlow é distribuída sob a [SIL Open Font License](homelab_wizard/web/fonts/OFL.txt).
