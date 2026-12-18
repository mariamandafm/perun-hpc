# perun-hpc

Perun IdM para o Portal HPC, em Docker Compose, **sem Ansible**.

O único instalador oficial do Perun é o papel Ansible
[`cesnet.perun_docker_server`](https://github.com/CESNET/ansible-role-perun-docker-server). Ele faz duas
coisas: prepara o servidor (firewall, usuários, sudo com YubiKey, servidor de e-mail, `/etc/hosts`) e sobe
os contêineres oficiais do Perun com arquivos de configuração gerados a partir de templates.

Este diretório faz só a segunda parte. O `tools/render.py` lê os **templates do próprio papel**, aplica os
valores de `config/vars.yml` e `config/secrets.yml` e gera a configuração em `build/`. O
`docker-compose.yaml` sobe as mesmas imagens oficiais (`hub.cerit.io/perunidm`) com essa configuração.
Nada é instalado no host além do Docker.

## O que sobe

| Serviço | Imagem | Para quê | Fase do plano |
|---|---|---|---|
| `perun-db` | `postgres:18-alpine` | Banco do Perun (usuário, banco e esquema `perun`) | 1 |
| `perun-rpc` | `perun_rpc` | Núcleo (Tomcat): API, registrar e dispatcher | 1 |
| `perun-apache` | `perun_apache` | Entrada web: Shibboleth SP, GUIs, API | 1 |
| `perun-engine` | `perun_engine` | Provisiona contas no cluster por SSH | 3 (desligado) |

Interfaces ligadas em `config/vars.yml`: Admin GUI nova, User profile novo, Consolidator (mais de um IdP
por pessoa), API e o registrar (GUI antiga, só para formulários). Desligadas: pwdreset, publications,
linker, GUIs admin e profile antigas, auditlogger.

Não há LDAP: o SATOSA consulta a API do Perun no login (`attribute_store` com `look_up_strategy: api`),
então o LDAPc (`perun_ldapc_enabled: no`) e o contêiner de LDAP ficam de fora.

## Requisitos

- Docker com o plugin Compose, na máquina que vai rodar o Perun.
- Python 3.10 ou mais novo, com `pip install jinja2 pyyaml`.
- `git` e `openssl` (no Windows, `openssl.exe` precisa estar no `PATH`).
- Acesso a `github.com`, `gitlab.ics.muni.cz` (arquivos da versão do Perun) e `hub.cerit.io` (imagens).
- Memória: o README oficial pede 2 CPUs e 4 GB **dedicados**. Os limites padrão aqui somam cerca de 1,8 GB
  (RPC 1280m, Apache 256m, banco 256m). Ajuste em `compose:` no `config/vars.yml`.

## Passo a passo

Rode tudo na VM onde o Perun vai ficar, dentro desta pasta.

1. **Baixe o papel Ansible oficial** (só os templates são usados, o Ansible não roda):

   ```sh
   git clone https://github.com/CESNET/ansible-role-perun-docker-server.git vendor/ansible-role-perun-docker-server
   git -C vendor/ansible-role-perun-docker-server checkout 9eb4e35330f3c6246ad3fe4f3532687dc396c03f
   ```

   Esse commit (11/12/2026) é o que foi testado com as versões de imagem em `config/vars.yml`.

2. **Senhas:** copie `config/secrets.example.yml` para `config/secrets.yml` e troque todas
   (`openssl rand -hex 24`).

3. **Nomes:** em `config/vars.yml`, os nomes usam `cafeexpresso.rnp.br`; troque se o domínio mudar. Cada nome
   (`signup.`, `perun-api.`, `perun.`) precisa resolver para a VM. Profile (`profile.`) e Consolidator
   (`consolidator.`) estão desligados até esses nomes existirem; para ligar, veja os comentários no `vars.yml`.

4. **Metadado do SATOSA:** salve o metadado do frontend SAML do proxy-hpc
   (`https://<proxy>/Saml2IDP/proxy.xml`) em `config/files/shibboleth/satosa-idp-metadata.xml` e confira
   `perun_apache_shibboleth_sp_idp_entity_id` em `config/vars.yml`.

5. **Gere a configuração:**

   ```sh
   python3 tools/render.py
   ```

   Ele escreve `build/`, o `.env` do compose e, se `certs/` estiver vazio, um certificado TLS autoassinado
   para todos os nomes e o par de chaves do SP Shibboleth. Para usar certificados reais, coloque em `certs/`
   os arquivos `hostcert.pem`, `hostkey.pem`, `hostchain.pem` e `hostfullchain.pem` antes de rodar.
   Rode de novo sempre que mudar `config/`.

6. **Suba:**

   ```sh
   docker network create hpc-edge     # só na primeira vez; rede compartilhada com o proxy-hpc
   docker compose up -d
   docker compose logs -f perun-rpc
   ```

   Na primeira subida, o `perun-db` cria as tabelas a partir de `build/db/postgres.sql`. Isso só
   acontece com o volume vazio.

   **Depois de mudar a configuração** (`config/`) e rodar o `render.py` de novo, reinicie todos os
   serviços, porque eles só leem os arquivos de `build/` ao iniciar:

   ```sh
   python3 tools/render.py
   docker compose up -d --force-recreate
   ```

7. **Dados iniciais:** com os contêineres de pé, crie os atributos e as VOs que o fluxo de registro do
   SATOSA usa (`perun_setup` em `config/vars.yml`). Também monta o formulário do registrar de cada VO de
   serviço que ainda não tem itens (nome e e-mail vindos do login, botão de envio) e liga a aprovação
   automática onde `auto_approve: yes`. Só cria o que falta, então pode rodar de novo:

   ```sh
   python3 tools/perun_setup.py        # mostra o PERUN_VO_ID da VO "registry" para o proxy-hpc
   ```

8. **Primeiro acesso:** abra `https://perun.<domínio>` e entre com o usuário `perun` e a senha
   `perun_apache_basicAuth_user_perun_password` (login por basic auth). Para mudar um formulário criado
   pelo `perun_setup.py`, edite-o aqui: o script não mexe em formulário que já tem itens.

9. **Ligue o Perun ao SATOSA.** O fluxo de registro (plugins `accounts`, `attribute_store`, `access_per_vo`
   e companhia) vem do `config-hpc-satosa` e é levado para o proxy-hpc, que não é alterado daqui:
   - copie `https://signup.<domínio>/Shibboleth.sso/Metadata` (pela 443 pública) para
     `proxy-hpc/deploy/satosa/metadata/perun-sp-metadata.xml`;
   - no proxy-hpc: `PERUN_API_URL=https://perun-api.<domínio>/ba/rpc/json/` (com o `json/`),
     `PERUN_API_USER=satosa`, `PERUN_API_PASSWORD` = `perun_apache_basicAuth_user_satosa_password` e
     `PERUN_VO_ID` do passo 7;
   - o `ext_source_name` do `attribute_store` e o `sourceIdPEntityID` são o entityID do **IdP da
     instituição**, não o do proxy: o Perun troca um pelo outro porque o SATOSA está em
     `perun_rpc_proxy_idps`.

## Atrás do nginx do proxy-hpc

O Perun roda na mesma VM do SATOSA, e a 443 é do nginx do proxy-hpc. O nginx separa os serviços pelo
nome (`server_name`): `dev2.cafeexpresso.rnp.br` vai para o SATOSA, e os nomes do Perun vão para o
`perun-apache`, que escolhe a aplicação pelo mesmo nome (SNI e `Host`). Os dois composes se encontram na
rede externa `hpc-edge`; o SATOSA também a usa para chamar a API do Perun sem sair da VM.

1. Na VM, uma vez: `docker network create hpc-edge`.
2. Neste compose, o `perun-apache` já está em `hpc-edge`. As portas `127.0.0.1:8443/8081` ficam só para
   teste e túnel SSH.
3. No `docker-compose.yaml` do proxy-hpc, ligue `nginx` e `satosa` à rede:

   ```yaml
   services:
     nginx:
       networks: [default, hpc-edge]
     satosa:
       networks: [default, hpc-edge]
   networks:
     hpc-edge:
       external: true
   ```

4. Em `deploy/nginx/default.conf` do proxy-hpc, dê nome ao `server` do SATOSA e acrescente o do Perun:

   ```nginx
   # Nome desconhecido (ou acesso pelo IP): recusa, em vez de cair no primeiro server.
   server {
       listen 443 ssl default_server;
       ssl_certificate     /etc/nginx/ssl/server.crt;
       ssl_certificate_key /etc/nginx/ssl/server.key;
       return 444;
   }

   # SATOSA
   server {
       listen 443 ssl;
       server_name dev2.cafeexpresso.rnp.br;
       ssl_certificate     /etc/nginx/ssl/server.crt;
       ssl_certificate_key /etc/nginx/ssl/server.key;
       ssl_protocols TLSv1.2 TLSv1.3;

       location / {
           proxy_pass http://satosa:8000;
           proxy_set_header Host              $host;
           proxy_set_header X-Forwarded-For   $proxy_add_x_forwarded_for;
           proxy_set_header X-Forwarded-Proto https;
           proxy_buffer_size 64k;
           proxy_buffers 8 64k;
       }
   }

   # Perun: o Apache escolhe a aplicação pelo nome
   server {
       listen 443 ssl;
       server_name perun.cafeexpresso.rnp.br signup.cafeexpresso.rnp.br
                   perun-api.cafeexpresso.rnp.br;
       ssl_certificate     /etc/nginx/ssl/server.crt;
       ssl_certificate_key /etc/nginx/ssl/server.key;
       ssl_protocols TLSv1.2 TLSv1.3;

       # Resolve perun-apache pelo DNS do Docker na hora do pedido: o nginx sobe mesmo com o Perun parado.
       resolver 127.0.0.11 valid=30s;
       set $perun https://perun-apache:443;

       location / {
           proxy_pass $perun;
           proxy_ssl_server_name on;            # SNI com o nome pedido: escolhe o vhost certo no Apache
           proxy_ssl_name $host;
           proxy_set_header Host              $host;
           proxy_set_header X-Forwarded-For   $proxy_add_x_forwarded_for;
           proxy_set_header X-Forwarded-Proto https;
           proxy_buffer_size 64k;               # cabeçalhos grandes do Shibboleth
           proxy_buffers 8 64k;
           client_max_body_size 20m;
       }
   }
   ```

5. O certificado do nginx (`SSL_CERT_PATH`) precisa cobrir os seis nomes: um curinga
   `*.cafeexpresso.rnp.br` ou um certificado com todos no SAN. O nginx não confere o certificado do
   Apache (`proxy_ssl_verify` é desligado por padrão), mas o SATOSA confere; veja abaixo.

O SATOSA chama a API com a URL pública, `api_url: https://perun-api.cafeexpresso.rnp.br/ba/rpc/`. Na rede
`hpc-edge`, o `perun-apache` tem esse nome como alias, então o Docker resolve direto para ele, sem passar
pelo nginx nem pelo IP público. Como o `attribute_store` confere o certificado (e não tem opção para
desligar), o Apache precisa do mesmo certificado real do nginx: copie-o para `certs/hostcert.pem`,
`certs/hostkey.pem`, `certs/hostchain.pem` (cadeia) e `certs/hostfullchain.pem` (certificado + cadeia)
antes do `render.py`, que só gera um autoassinado quando esses arquivos não existem.

Para testar sem o nginx, use um túnel SSH (`ssh -L 8443:127.0.0.1:8443 <vm>`), aponte os nomes para
`127.0.0.1` no `hosts` e acesse `https://perun.cafeexpresso.rnp.br:8443`.

## Fase 3: engine

O `perun-engine` só sobe com `docker compose --profile engine up -d`. Antes, ligue `perun_engine_enabled` e
`perun_dispatcher_enabled` em `config/vars.yml`, coloque o par de chaves SSH do engine em `config/files/`
(`id_ed25519` e `id_ed25519.pub`; os do papel são de exemplo) e instale os scripts escravos do Perun nos
nós do cluster (ver o README do perun-ansible).

## Diferenças em relação ao Ansible

- Arquivos em `build/` saem com permissão de leitura para todos no host; no Ansible, só o grupo de cada
  contêiner lê. Proteja a pasta (`chmod -R go-rwx build certs config/secrets.yml`).
- As senhas de basic auth do Apache vão em formato `{SHA}` (o Ansible usa `htpasswd` com bcrypt).
- Não há backup automático do banco nem rotação de logs fora do Docker.
- Logs do Apache e do RPC vão para a saída padrão (`docker compose logs`), não para o journald do host
  (`perun_log_to_stdout` em `config/vars.yml`, e `docker/apache/log.conf`).
- O GitLab do Perun (`gitlab.ics.muni.cz`) pede login até para arquivos brutos, e a tag da versão não existe no
  espelho do GitHub. Por isso o `postgres.sql` vem do ramo `main` do GitHub (o script avisa).
  Com a v59.0.0 isso funcionou; se um dia o RPC reclamar da versão do banco, troque pelo arquivo da tag.

## Estado

Testado em 16/12/2026, do zero (volumes vazios), com as imagens oficiais v59.0.0:

- todos os contêineres sobem e ficam de pé (`perun-engine` desligado);
- a API responde em `https://perun-api.<domínio>/ba/rpc/json/...` com basic auth: criei uma VO e um grupo;
- `perun.`, `profile.` e `consolidator.` abrem (HTTP 200);
- memória em uso: RPC ~320 MB, Apache ~120 MB, banco ~60 MB.

Em 17/12/2026 o LDAP e o LDAPc foram retirados (o SATOSA passa a usar a API); RPC, Apache e banco seguem de pé.

**Não testado:** login pelo SATOSA (Shibboleth e OIDC), porque o proxy não é alcançável do ambiente de teste.

Teste rápido da API (`signup.` exige o token CSRF das GUIs; para scripts use `perun-api.`):

```sh
curl -sk -u "perun:<senha>" -H 'Content-Type: application/json' -d '{}' \
  --resolve perun-api.<domínio>:8443:127.0.0.1 https://perun-api.<domínio>:8443/ba/rpc/json/vosManager/getVos
```
