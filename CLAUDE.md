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
python3 tests/e2e/vm.py 24.04 --vpn /caminho/wg.conf   # do Ubuntu recém-instalado ao painel, com queda de energia e disco arrancado; sem /dev/kvm, leva cerca de uma hora
python3 tests/e2e/browser.py /caminho/telas --vpn /caminho/wg.conf   # página inteira em um navegador
python3 tests/e2e/update.py                  # ao mexer em atualização, backup, volta ou no aviso da placa NVIDIA; --part roda só um pedaço
python3 tests/e2e/audio.py                   # ao mexer em perfis, regras de idioma ou preferências do Jellyfin; --tag develop testa a próxima versão dos apps
python3 tests/e2e/providers.py               # ao mexer em provedores ou credenciais de VPN
python3 tests/e2e/alerts.py --vpn /caminho/wg.conf   # ao mexer nos avisos ou em guard.py; sem --vpn, só a parte do disco cheio
python3 tests/e2e/password.py                # ao mexer na conta, na senha ou no login de um serviço; com e sem --vpn podem rodar juntos
python3 tests/e2e/neighbour.py               # ao mexer no nome da stack ou nos comandos que valem para ela inteira
```

O GitHub roda esses testes a cada envio para `main` e toda segunda-feira. O resultado aparece na aba Actions do repositório.

## Mapa

- `install.sh`: instala Docker, copia o app para `/opt/homelab-wizard` e cria o serviço systemd (root).
- `homelab_wizard/catalog.py`: serviços, imagens, portas, qualidades e provedores de VPN. Comece por aqui para adicionar um serviço.
- `compose.py`: gera `compose.yaml` e `.env`. `installer.py`: etapas da instalação. `settings.py`: valida o que vem da página.
- `backup.py`: cópia e volta dos ajustes. As etapas que param e religam os serviços ficam em `installer.py`.
- `guard.py`: a falta de um disco. Uma thread confere as pastas a cada 10 segundos, para os serviços que precisam da que sumiu, monta o disco quando ele volta e os religa. É ela também que, ao ligar, continua o que ficou pela metade. O mesmo arquivo diz quando o Jellyfin não ligaria por causa da placa NVIDIA.
- `alerts.py`: avisos no celular. Uma thread confere a VPN e os discos a cada minuto.
- `system.py`: discos, pastas, portas e GPU. `vpn.py`: lê o `.conf` do WireGuard.
- `server.py`: HTTP e rotas. `auth.py`: código, senha e sessões. `state.py`: estado em `/var/lib/homelab-wizard`.
- `apps/`: configura cada app pela API dele.
- `web/`: JavaScript sem build. `setup.js` são os passos, `run.js` a instalação e o painel, `rack.js` o desenho do servidor.
- `.github/workflows/testes.yml`: os testes no GitHub. Script novo em `tests/e2e/` entra na lista de lá.

## Regras

- **Dependências:** só a biblioteca padrão do Python e PyYAML; nada de pip, npm ou etapa de build. O código precisa rodar no Python 3.10 (Ubuntu 22.04).
- **Discos:** nunca formatar, particionar ou apagar. O `fstab` só muda depois de um `mount` bem-sucedido e volta ao original se algo falhar.
- **Stack dos outros:** nunca sobrescrever um compose sem a marca `# Gerado pelo homelab-wizard`. Não usar `container_name`, para não colidir com containers existentes. Toda operação nova que rode `up`, `down` ou `stop` na stack inteira chama antes `refuse_if_name_taken()`.
- **Etapas repetíveis:** cada `step_*` roda de novo após uma falha ou ao mudar a configuração. Procure antes de criar.
- **Atualizar só com backup:** o único caminho que troca a versão de um serviço é `update_pull` → `backup` → `start`. Nenhuma outra etapa pode baixar uma imagem que já existe.
- **Parar os serviços:** antes, grave no estado o motivo: `job` em uma operação, `held` na falta de um disco. O Docker não religa sozinho o que foi parado; ao ligar, `resume()` termina, desfaz ou espera o disco.
- **Ligar os serviços:** todo caminho novo que os liga chama antes `guard.require()`. Com um disco faltando, eles veriam uma pasta vazia.
- **Parar o Jellyfin:** todo caminho novo que o para ou recria chama antes `guard.require_card()`. Com o driver da NVIDIA esperando um reinício, ele não ligaria de novo.
- **Segredos:** ficam em `secrets.json` e `.env` (0600), nunca no `compose.yaml`, nos registros ou na resposta da API. Valor sensível novo entra em `Installer._sensitive()`.
- **Avisos no celular:** passam por um serviço de terceiros, e quem souber o tópico os lê. Nunca inclua títulos, endereços, IPs ou nomes.
- **Disco cheio:** o painel precisa ligar e aceitar o login sem conseguir gravar nada, porque é ali que a pessoa vai olhar. Um teste confere.
- **Senha em texto:** existe só durante uma instalação ou troca de senha e é apagada no fim.
- **Serviço com login próprio:** entra em `WITH_PASSWORD` e ganha um `password_change()`. Sem isso, a troca de senha o deixaria com a antiga.
- **Testes rápidos:** nunca mudam o computador de quem os roda, que pode ter um media server ligado. `Barrier` recusa todo comando fora da lista dela. Um teste que liga o programa inteiro passa `--project` e `--stack-dir`: os valores padrão são os da stack de verdade.
- **Rotas:** toda rota nova exige sessão, salvo motivo forte; um teste confere isso.
- **Página:** use `el()`, que insere texto como texto. Nunca `innerHTML`. A CSP proíbe script e estilo inline.
- **Textos:** todos em `web/i18n/pt-BR.json`. Erro novo é `WizardError("codigo")` com a chave `error.codigo`; um teste confere. O texto diz o que houve e o que fazer.

## O que não é óbvio

- Com VPN, Deluge, Prowlarr e FlareSolverr usam `network_mode: service:gluetun`. Os outros containers os acham em `gluetun:<porta>`, e as portas são publicadas pelo gluetun.
- Para o Compose, uma stack é só um nome: `up --remove-orphans` em uma pasta apaga os containers de outra pasta com o mesmo nome. Quem diz de que pasta é um container é a etiqueta `working_dir`; ver `strangers()`.
- O nome da nossa stack sai do `name:` do arquivo instalado, se ele for nosso, e `--project` só vale para uma instalação nova. Use sempre `Installer.project`: até a 0.8.1 o padrão era `media-server`, e com outro nome os containers de quem já instalou ficariam para trás.
- `refuse_if_settings_taken()` só confere a pasta de configuração antes da primeira instalação. Depois ela não muda mais, e a pessoa pode ter outros programas que mexem nela de propósito.
- `applied` só existe depois que a primeira instalação termina. Até lá, a pessoa pode mudar qualquer resposta, inclusive a conta e a pasta de configuração, e a pasta já pode ter ajustes nossos; ver `settings_found()`.
- O Deluge e o Jellyfin só aceitam uma conta nova de quem sabe a que eles têm. Se a conta muda depois que a primeira instalação parou no meio, `earlier_accounts()` guarda as de antes em `old_passwords` e `old_usernames`, até uma instalação terminar. Os outros serviços recebem a conta pela chave de API.
- Ligar ou desligar a VPN, ou trocar portas entre serviços, muda o dono de uma porta. O Docker recusa a troca a quente; por isso existe `release_ports()`.
- `quality` é a qualidade dos filmes e `series_quality`, a das séries e dos animes; `quality_of()` diz qual vale em cada app. Até a 0.5.0 só existia `quality`, para tudo.
- Cada par de qualidade e áudio tem um perfil próprio no Sonarr e no Radarr (`profile_name()`). Não edite um perfil existente ao mudar a escolha: os títulos presos a ele seriam baixados de novo. A única exceção é o perfil sem nota nenhuma, criado antes da 0.5.0: ele ganha a regra de recusa, e só ela.
- A ordem e os nomes das qualidades diferem entre Sonarr e Radarr (o Radarr não informa a resolução do DVD). Monte o perfil a partir de `/qualityprofile/schema`.
- No perfil dublado, as qualidades aceitas ficam em um grupo só e a pontuação decide: dublagem vale mais que resolução. No legendado, a qualidade decide sozinha.
- Sonarr e Radarr reconhecem "Dublado" e "Portuguese" no nome de um lançamento, mas não "Dual" nem "Nacional". As expressões que completam isso ficam em `apps/audio_rules.py`. Os números dos idiomas mudam de um app para o outro: procure pelo nome em `/language`.
- Os dois apps pontuam também o arquivo já baixado, pelas etiquetas de áudio dele, que podem estar erradas. Se um lançamento valer mais pelo nome do que o arquivo que ele traz, o app o baixa de novo, sem fim. Ao mexer nas regras de áudio, mantenha essa garantia; há testes para ela.
- O perfil do Radarr tem campo de idioma, e o de fábrica recusa o que não for o original; o Sonarr não tem, e por isso ganha a regra "Sem o áudio original". A nota de corte dela é a mais baixa possível, para nunca trocar um arquivo que já está na biblioteca.
- Uma regra do Sonarr ou do Radarr combina tipos diferentes com E e o mesmo tipo com OU. Condição negada precisa de `required`.
- O Jellyfin aceita `OriginalLanguage` como idioma de áudio preferido. As preferências só são escritas quando a escolha muda: a pessoa pode ter ajustado as dela.
- A lista pública do Prowlarr não tem sites em português (dezembro de 2026).
- O Seerr nunca escolhe entre dois Sonarr: pedidos de anime vão para o servidor padrão. Dentro dele, separa pela palavra-chave de anime do TMDB e usa `activeAnimeDirectory`.
- Animes têm três modos: `anime_folder` (pasta própria no Sonarr comum), `services.sonarr_anime` (segundo Sonarr) ou nenhum. `libraries()` traduz isso em pastas, com a chave `sonarr_anime` nos dois primeiros.
- Opção nova na configuração entra em `DEFAULT_CONFIG`: instalações e backups antigos não a têm e são completados por `state.complete()`. Se o padrão mudaria o que a pessoa já usa, copie ali o valor antigo.
- O registro do GitHub recusa downloads de vez em quando ("retry-after"), às vezes vários seguidos. Baixe imagens sempre por `_download()` ou `insist()`: pedir todas de novo a cada recusa quase nunca dá certo.
- Uma pasta que a imagem declara como volume e o compose não monta vira um volume anônimo, que sobra a cada `down`. Monte todas; o `verify.py` confere.
- O gluetun termina quando recusa a configuração; `vpn_error()` mostra o motivo que ele deu.
- O Deluge só aceita labels com `a-z`, `0-9` e `-`: `sonarr_anime` vira `sonarr-anime`.
- A página do Deluge só reconecta ao daemon após reiniciar se `default_daemon` estiver definido.
- O Seerr recusa `POST /settings/main` com campos somente leitura: envie só o que muda.
- `docker compose pull --policy missing` baixa `latest` de novo mesmo assim; por isso `step_pull` procura o que falta por conta própria.
- Atualizar move as tags `latest` locais, que outras stacks da máquina podem usar. Nos testes, `run.py --clean` as restaura.
- Voltar é apontar `latest` para a imagem antiga. Ela fica guardada com a marca `homelab-wizard-backup/<projeto>-<serviço>:<id>`.
- Enquanto liga ou converte o banco de dados, o Jellyfin responde por um servidor provisório: `/System/Info/Public` vem com os nomes em minúscula e diz sempre que falta a configuração inicial, e o `/health` devolve 200. Use `jellyfin.wait_ready()`.
- O Jellyfin pode levar 40 s ou mais para desligar, porque otimiza o banco de dados. Não diminua o limite do `stop`.
- Ao voltar, a pasta do serviço é trocada inteira: um `-wal` da versão nova ao lado do banco antigo o corromperia.
- Os avisos estão ligados quando existe um tópico em `alerts`, no estado. Isso fica fora de `config` para que voltar a um backup não os mude.
- O gluetun leva de 2 a 3 minutos para se declarar `unhealthy` depois que o túnel cai. A espera de `alerts.py` soma-se a isso.
- Só conta como queda da VPN o tempo em que o ntfy.sh responde: quando a internet da casa cai, a VPN cai e volta com ela.
- O ntfy corta o texto em 100 bytes no iPhone, e acento conta como dois. Um teste confere.
- O painel e os avisos usam o mesmo limite de disco (`low_disks()`) e os mesmos textos (`alert.disk_*`).
- Os downloads prontos continuam no Deluge. Por causa do hardlink, apagar um título só no Radarr ou no Sonarr não libera espaço; por isso o aviso cita também o Deluge.
- A troca de senha confere todos os serviços antes de mudar o primeiro. Se parar no meio, `old_passwords` fica em `secrets.json` até `finish_password()` ou uma instalação terminar; enquanto existir, algum serviço pode estar com uma delas.
- O teste de conexão do Sonarr com o Deluge passa mesmo com a senha errada, porque reaproveita a sessão aberta. O mesmo vale para o Radarr e o Lidarr. Para saber que senha eles usam, leia o banco de dados deles.
- O Deluge só grava a senha no disco 5 segundos depois da troca; daí a espera em `apps/deluge.py`. O `sync` antes de esquecer as senhas antigas cobre o que os outros ainda não gravaram.
- Ao trocar a senha, o Jellyfin desconecta os outros aparelhos da conta; os outros serviços mantêm as sessões abertas. O Seerr entra pelo Jellyfin e não tem senha própria.
- O hash da senha vai no manifesto do backup, porque voltar traz a senha daquele momento. Backups anteriores à 0.8.0 o recebem na primeira troca (`note_password()`).
- O Watchtower usa escopo próprio para nunca atualizar containers de outras stacks.
- O WireGuard roda no kernel: parar ou pausar o container de `fake-vpn.sh` não derruba o túnel. Use `ip link set wg0 down` dentro dele.
- Dois gluetun com a mesma chave WireGuard derrubam um ao outro. Não rode duas stacks de teste com o mesmo `wg.conf`.
- Um disco montado com `nofail` não segura ninguém. Se ele demorar, os serviços sobem antes e ficam com uma pasta vazia até reiniciar, mesmo que o disco apareça depois. Por isso `docker_waits_for()` faz o Docker esperar por ele. É `After`, e não `RequiresMountsFor`: sem o disco, o Docker precisa ligar assim mesmo, por causa dos outros serviços.
- Quando o cabo sai, o systemd desmonta o disco; quando volta, ninguém o monta. `guard.py` tenta uma vez por conexão, que ele reconhece pelo inode em `/dev`: muda a cada vez que o disco é conectado e continua igual quando a pessoa só o desmontou.
- Se um programa do servidor estiver com a pasta aberta, como um compartilhamento, o systemd não consegue desmontar o disco que saiu e continua a listá-lo como montado. Na volta, ele ganha outro nome em `/dev`, e a montagem antiga impede a nova. Por isso `mounts()` confere se o dispositivo ainda existe, e `guard.py` solta a montagem morta. Só vale para um dispositivo que já esteve em `/dev`: dentro de um container LXC, os discos do servidor nunca aparecem lá.
- Um container que estava ligado quando o disco saiu só enxerga o disco de volta depois de reiniciar.
- Para religar, `resume()` usa `docker start`. O `up` poderia trocar uma versão sem backup, e o `compose start` desiste de todos se o gluetun não estiver saudável.
- O Ubuntu atualiza o driver da NVIDIA sozinho, com o servidor ligado. O módulo antigo segue em uso até reiniciar: os containers já ligados continuam, mas nenhum outro consegue abrir a placa. `nvidia_outdated()` compara as duas versões. Se o servidor já reiniciou e elas ainda diferem, a causa é outra, e pedir mais um reinício não resolveria.
- Quando um serviço não liga, o `up` do Compose interrompe os outros, e quais ficam desligados muda a cada vez. Por isso `_up()` tenta de novo um por vez, a começar pelo gluetun, de quem outros dependem.
- O Docker não tenta ligar de novo um container que falhou ao ligar, mesmo com `restart: unless-stopped`. O motivo fica em `State.Error`, que continua vazio quando foi a pessoa que o parou; é assim que `_card_is_back()` sabe se deve ligar o Jellyfin.
- Sem `create_host_path: False`, o Docker cria no disco do sistema, como root, a pasta que falta. Por isso toda pasta entra no compose por `_folder()` e é criada antes por `_make_folders()`; um teste confere. Instalações anteriores à 0.9.0 só ganham essa opção quando a configuração é reaplicada; até lá, quem as protege é só `guard.py`.
- `_up()` já grava as pastas novas em `applied`, antes de a instalação terminar: se uma etapa seguinte falhar, são elas que os containers usam.
- Depois de uma queda durante uma gravação, o `ntfs3` recusa o disco até alguém rodar `ntfsfix -d`. Em ext4, o systemd confere o disco uma vez por conexão e repara sozinho o que é seguro; quando não basta, o motivo fica no registro de `systemd-fsck@…`, e não no da montagem.
- Sem login no GitHub, só se veem as etapas e as anotações de uma execução. `.github/falhou.json` transforma em anotação cada linha que começa com `FALHOU`; os testes devem escrever as falhas assim.
- `vm.py` usa portas e pastas padrão dentro da máquina virtual. O Docker de lá escolhe as mesmas redes que o de fora, e por isso `fake-vpn.sh` usa uma faixa própria.

## Sem cobertura de teste

Driver da NVIDIA em uma placa de verdade, da instalação ao reinício (em `update.py`, a placa é de mentira), discos físicos (só virtuais, em `vm.py`), pastas da rede, aceleração Intel e AMD, conexão com provedores de VPN reais, Watchtower em uso, chegada de um aviso a um celular de verdade e ARM. Diga isso ao mudar essas partes.
