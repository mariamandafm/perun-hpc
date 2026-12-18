"""Gera os arquivos de configuração do Perun a partir dos templates do papel Ansible oficial
(cesnet.perun_docker_server), sem rodar o Ansible.

Uso (na raiz do perun-hpc):
    python tools/render.py

Lê, nesta ordem (o seguinte sobrescreve o anterior):
    vendor/ansible-role-perun-docker-server/defaults/main.yml   valores padrão do papel
    config/vars.yml                                             valores deste ambiente
    config/secrets.yml                                          senhas (fora do git)

Escreve em build/ (fora do git):
    build/etc/rpc, build/etc/engine (e etc/ldapc, se ligado) montados em /etc/perun de cada contêiner
    build/apache                                         montado em /etc/perun/apache
    build/db/postgres.sql                                tabelas do banco
    .env                                                 versões, senhas e limites lidos pelo docker compose
"""
import base64
import hashlib
import json
import re
import shutil
import subprocess
import sys
import urllib.request
from pathlib import Path

try:
    import jinja2
    import yaml
except ImportError:
    sys.exit('Instale as dependências: pip install jinja2 pyyaml')

ROOT = Path(__file__).resolve().parent.parent
ROLE = ROOT / 'vendor' / 'ansible-role-perun-docker-server'
CACHE = ROOT / 'vendor' / 'perun-files'
BUILD = ROOT / 'build'
MANAGED = 'Gerado por tools/render.py a partir dos templates do papel cesnet.perun_docker_server. Não edite: mude config/vars.yml e gere de novo.'


# ------------------------------------------------------------------ filtros do Ansible usados nos templates
def comment(text, decoration='# '):
    return '\n'.join(decoration + line if line else decoration.rstrip() for line in str(text).splitlines())


def to_bool(value):
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ('yes', 'true', '1', 'on', 'y')


def to_nice_yaml(value, indent=2, **_):
    return yaml.safe_dump(value, indent=indent, default_flow_style=False, allow_unicode=True, sort_keys=False)


def make_env():
    env = jinja2.Environment(undefined=jinja2.StrictUndefined, keep_trailing_newline=True,
                             extensions=['jinja2.ext.do', 'jinja2.ext.loopcontrols'])
    import datetime
    env.globals['now'] = lambda utc=False, fmt=None: (datetime.datetime.now(datetime.timezone.utc) if utc else datetime.datetime.now()).strftime(fmt) if fmt else (datetime.datetime.now(datetime.timezone.utc) if utc else datetime.datetime.now())
    @jinja2.pass_context
    def lookup(ctx, kind, name, *_, **__):
        if kind != 'vars':
            raise ValueError(f'lookup({kind!r}) não suportado')
        return ctx.resolve(name)
    env.globals['lookup'] = lookup
    env.filters.update({
        'comment': comment,
        'bool': to_bool,
        'to_json': lambda v, **kw: json.dumps(v, **kw),
        'to_nice_json': lambda v, indent=4, **kw: json.dumps(v, indent=indent, sort_keys=True, ensure_ascii=False),
        'to_nice_yaml': to_nice_yaml,
        'to_yaml': lambda v, **kw: yaml.safe_dump(v, default_flow_style=False),
        'regex_escape': re.escape,
        'regex_replace': lambda v, pat, rep='': re.sub(pat, rep, str(v)),
        'b64encode': lambda v: base64.b64encode(str(v).encode()).decode(),
        'quote': lambda v: "'" + str(v).replace("'", "'\"'\"'") + "'",
        'mandatory': lambda v: v,
        # O unique do Jinja devolve um gerador (sempre verdadeiro num if); o do Ansible devolve lista.
        'unique': lambda v, *a, **kw: list(dict.fromkeys(v)),
    })
    return env


JOURNAL_APPENDER = re.compile(
    r'<appender class="org\.gnieh\.logback\.SystemdJournalAppender" name="([^"]+)">.*?</appender>', re.S)


def logs_to_stdout(path, v):
    """O papel oficial manda os logs ao journald do host (monta /dev/log e o socket do journal).
    Em Docker Compose é mais simples mandar para a saída padrão e ler com "docker compose logs"."""
    if not to_bool(v.get('perun_log_to_stdout', True)):
        return
    text = path.read_text(encoding='utf-8')
    text = JOURNAL_APPENDER.sub(
        lambda m: (f'<appender class="ch.qos.logback.core.ConsoleAppender" name="{m.group(1)}">'
                   f'<encoder><pattern>%date %-5level [{m.group(1)}] %logger{{35}} - %msg%n</pattern></encoder>'
                   '</appender>'), text)
    path.write_text(text, encoding='utf-8', newline='\n')


# ------------------------------------------------------------------ variáveis
def load_yaml(path):
    if not path.exists():
        return {}
    return yaml.safe_load(path.read_text(encoding='utf-8')) or {}


def resolve(variables, env):
    """Resolve "{{ ... }}" dentro dos próprios valores, repetindo até estabilizar."""
    def render_value(value, ctx):
        if isinstance(value, str) and ('{{' in value or '{%' in value):
            out = env.from_string(value).render(ctx)
            # valores que são só uma expressão podem virar lista ou dicionário
            if value.strip().startswith('{{') and value.strip().endswith('}}'):
                try:
                    parsed = yaml.safe_load(out)
                    if isinstance(parsed, (list, dict, bool, int)):
                        return parsed
                except yaml.YAMLError:
                    pass
            return out
        if isinstance(value, list):
            return [render_value(v, ctx) for v in value]
        if isinstance(value, dict):
            return {k: render_value(v, ctx) for k, v in value.items()}
        return value

    lenient = jinja2.Environment(undefined=jinja2.ChainableUndefined)
    lenient.filters.update(env.filters)
    for _ in range(10):
        before = json.dumps(variables, sort_keys=True, default=str)
        for key, value in list(variables.items()):
            try:
                variables[key] = render_value(value, variables)
            except Exception:
                pass  # depende de algo ainda não resolvido (ou de fatos do Ansible); tenta na próxima volta
        if json.dumps(variables, sort_keys=True, default=str) == before:
            break
    return variables


def build_vars(env):
    v = {}
    v.update(load_yaml(ROLE / 'defaults' / 'main.yml'))
    v.update(load_yaml(ROOT / 'config' / 'vars.yml'))
    secrets = ROOT / 'config' / 'secrets.yml'
    if not secrets.exists():
        sys.exit('Falta config/secrets.yml. Copie config/secrets.example.yml e troque as senhas.')
    v.update(load_yaml(secrets))
    v['ansible_managed'] = MANAGED
    v.setdefault('inventory_hostname', v.get('perun_rpc_hostname', 'perun.local'))
    v = resolve(v, env)
    # o que o tasks/perun_config.yml faz: domínios das GUIs novas entram no CORS do RPC
    cors = list(v.get('perun_rpc_cors_domains') or [])
    for gui in ('admin', 'profile', 'pwdreset', 'publications', 'consolidator', 'linker'):
        if to_bool(v.get(f'perun_ngui_{gui}_enabled', False)):
            origin = 'https://' + v[f'perun_ngui_{gui}_hostname']
            if origin not in cors:
                cors.append(origin)
    v['perun_rpc_cors_domains'] = cors
    # fatos que o Ansible lê dos contêineres em execução; no compose, os nomes dos serviços
    v['perun_rpc_container'] = {'container': {'Config': {'Hostname': 'perun-rpc'}}}
    v['perun_rpc_container_hostname'] = 'perun-rpc'
    return v


# ------------------------------------------------------------------ escrita
def render(env, variables, template, dest, **extra):
    src = ROLE / 'templates' / template
    text = env.from_string(src.read_text(encoding='utf-8')).render({**variables, **extra})
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(text, encoding='utf-8', newline='\n')


def role_file(name, dest):
    """Arquivo de config/files/ se existir, senão o padrão do papel (como o first_found do Ansible)."""
    local = ROOT / 'config' / 'files' / name
    src = local if local.exists() else ROLE / 'files' / name
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, dest)


def htpasswd_line(user, password):
    """Formato {SHA} aceito pelo Apache (mod_authn_file). Serve para o protótipo; ver README."""
    digest = base64.b64encode(hashlib.sha1(password.encode()).digest()).decode()
    return f'{user}:{{SHA}}{digest}'


def main():
    if not (ROLE / 'templates').exists():
        sys.exit(f'Falta o papel Ansible em {ROLE}. Veja o passo 1 do README.')
    env = make_env()
    v = build_vars(env)
    enabled = lambda name: to_bool(v.get(name, False))

    # Apaga só os arquivos de build/ e mantém as pastas: os contêineres montam essas pastas (bind mount), e
    # uma pasta apagada e recriada deixaria o contêiner em execução vendo a antiga, vazia.
    if BUILD.exists():
        for p in BUILD.rglob('*'):
            if p.is_file() or p.is_symlink():
                p.unlink()

    # --- perun_rpc  (tasks/perun_rpc.yml)
    rpc = BUILD / 'etc' / 'rpc'
    for t in ['server.xml', 'jdbc.properties', 'perun-apps-config.yml', 'perun-roles.yml', 'perun-web-gui.properties',
              'perun.properties', 'logback.xml', 'perun-registrar-lib.properties', 'perun-dispatcher.properties',
              'perun-namespaces.properties']:
        render(env, v, t + '.j2', rpc / t)
    role_file('perun-extSources.xml', rpc / 'perun-extSources.xml')
    role_file('login-namespaces-rules-config.yml', rpc / 'login-namespaces-rules-config.yml')
    if (ROOT / 'config' / 'files' / 'perun-oidc-config.yml').exists():
        role_file('perun-oidc-config.yml', rpc / 'perun-oidc-config.yml')

    # --- perun_ldapc  (tasks/perun_ldapc.yml)
    if enabled('perun_ldapc_enabled'):
        ldapc = BUILD / 'etc' / 'ldapc'
        render(env, v, 'perun-ldapc.properties.j2', ldapc / 'perun-ldapc.properties')
        render(env, v, 'jdbc.properties.j2', ldapc / 'jdbc.properties')
        render(env, v, 'perun.properties.j2', ldapc / 'perun.properties', perun_rpc_external_programs_dependencies=[])
        render(env, v, 'perun-apps-config.yml.j2', ldapc / 'perun-apps-config.yml')
        render(env, v, 'perun-roles.yml.j2', ldapc / 'perun-roles.yml')
        render(env, v, 'logback-ldapc.xml.j2', ldapc / 'logback-ldapc.xml')
        render(env, v, 'perun-ldapc.j2', ldapc / 'perun-ldapc')
        role_file('login-namespaces-rules-config.yml', ldapc / 'login-namespaces-rules-config.yml')
        role_file('perun-ldapc-attributes.xml', ldapc / 'perun-ldapc-attributes.xml')

    # --- perun_engine  (tasks/perun_engine.yml)
    engine = BUILD / 'etc' / 'engine'
    render(env, v, 'perun-engine.properties.j2', engine / 'perun-engine.properties')
    render(env, v, 'logback-engine.xml.j2', engine / 'logback-engine.xml')
    render(env, v, 'perun-engine.j2', engine / 'perun-engine')

    # --- perun_apache  (tasks/perun_apache.yml)
    apache = BUILD / 'apache'
    users = {**v['perun_apache_basicAuth_common'], **(v.get('perun_apache_basicAuth_additional') or {})}
    (apache).mkdir(parents=True, exist_ok=True)
    (apache / 'perun.passwd').write_text('\n'.join(htpasswd_line(u, p) for u, p in users.items()) + '\n', encoding='utf-8')
    for page in sorted((ROLE / 'templates' / 'maintenance').iterdir()):
        render(env, v, f'maintenance/{page.name}', apache / 'maintenance' / page.name)
    render(env, v, 'security.txt.j2', apache / 'well-known' / 'security.txt')
    (apache / 'robots').mkdir(parents=True, exist_ok=True)
    for name in ('robots.txt', 'ai.txt'):
        role_file(name, apache / 'robots' / name)
    guis = {'admin': 'instanceConfig.json', 'profile': 'profileInstanceConfig.json', 'pwdreset': 'pwdresetInstanceConfig.json',
            'publications': 'publicationsInstanceConfig.json', 'consolidator': 'consolidatorInstanceConfig.json',
            'linker': 'linkerInstanceConfig.json'}
    sites = apache / 'sites-enabled'
    render(env, v, 'sites-enabled/perun.conf.j2', sites / '000-perun.conf',
           perun_apache_basicAuth_host_ip_ranges=v.get('perun_apache_basicAuth_host_ip_ranges') or [])
    for gui, config in guis.items():
        if enabled(f'perun_ngui_{gui}_enabled'):
            render(env, v, f'instance_configs/{config}.j2', apache / config)
            render(env, v, f'sites-enabled/perun-{gui}.conf.j2', sites / f'perun-{gui}.conf')
    if enabled('perun_api_enabled'):
        render(env, v, 'sites-enabled/perun-api.conf.j2', sites / 'perun-api.conf',
               perun_apache_basicAuth_host_ip_ranges=v.get('perun_apache_basicAuth_host_ip_ranges') or [])
    shib = apache / 'shibboleth'
    for t in ('attribute-map.xml', 'attribute-policy.xml', 'shibboleth2.xml'):
        render(env, v, f'shibboleth/{t}.j2', shib / t)
    for extra in (ROOT / 'config' / 'files' / 'shibboleth').glob('[!.]*'):
        shutil.copyfile(extra, shib / extra.name)
    if v.get('perun_apache_custom_vars'):
        (apache / 'apache_custom_vars.conf').write_text(v['perun_apache_custom_vars'], encoding='utf-8')

    # --- arquivo do código do Perun, da mesma versão do RPC: tabelas do banco
    version = v['perun_rpc_git_version']
    sql = BUILD / 'db' / 'postgres.sql'
    sql.parent.mkdir(parents=True, exist_ok=True)
    sql.write_text(perun_file(version, 'perun-db/postgres.sql'), encoding='utf-8', newline='\n')

    # --- certificados: TLS do Apache e chave do SP Shibboleth (autoassinados, se não houver os seus)
    generate_certs(v)

    # --- .env lido pelo docker compose (versões das imagens e senhas usadas fora dos arquivos acima)
    env_lines = {
        'PERUN_REGISTRY': v['perun_container_registry'],
        'PERUN_RPC_VERSION': v['perun_rpc_container_version'],
        'PERUN_ENGINE_VERSION': v['perun_engine_container_version'],
        'PERUN_APACHE_VERSION': v['perun_apache_container_version'],
        'PERUN_DB_PASSWORD': v['perun_postgresql_db_user_password'],
        'PERUN_API_HOSTNAME': v['perun_api_hostname'],
        'POSTGRES_SUPERUSER_PASSWORD': v['postgres_superuser_password'],
    }
    env_lines.update({k.upper(): val for k, val in (v.get('compose') or {}).items()})
    (ROOT / '.env').write_text('# Gerado por tools/render.py. Não edite: mude config/vars.yml ou config/secrets.yml.\n'
                               + ''.join(f'{k}={val}\n' for k, val in env_lines.items()), encoding='utf-8', newline='\n')

    for log_cfg in BUILD.glob('etc/*/logback*.xml'):
        logs_to_stdout(log_cfg, v)
    print(f'Configuração gerada em {BUILD}')


def perun_file(version, path):
    """Arquivo do repositório do Perun na versão pedida (GitLab oficial), guardado em vendor/perun-files.
    Sem acesso ao GitLab, usa o espelho do GitHub (ramo main), avisando que a versão pode diferir."""
    cached = CACHE / version / path
    if cached.exists():
        return cached.read_text(encoding='utf-8')
    sources = [(f'https://gitlab.ics.muni.cz/perun/perun-idm/perun/-/raw/{version}/{path}', None),
               (f'https://raw.githubusercontent.com/CESNET/perun/{version}/{path}', None),
               (f'https://raw.githubusercontent.com/CESNET/perun/main/{path}', 'main do GitHub')]
    for url, note in sources:
        try:
            with urllib.request.urlopen(url, timeout=60) as r:
                text = r.read().decode('utf-8')
        except Exception as e:
            print(f'Aviso: não baixei {url} ({e})')
            continue
        # O GitLab devolve a página de login (HTML, código 200) quando não serve o arquivo.
        if text.lstrip()[:15].lower().startswith(('<!doctype html', '<html')):
            print(f'Aviso: {url} devolveu uma página HTML, não o arquivo')
            continue
        if note:
            print(f'Aviso: {path} veio do {note}, não da versão {version}. Confira antes de usar em produção.')
        else:
            cached.parent.mkdir(parents=True, exist_ok=True)
            cached.write_text(text, encoding='utf-8', newline='\n')
        return text
    sys.exit(f'Não consegui baixar {path}.')


def hostnames(v):
    names = [v['perun_rpc_hostname']]
    if to_bool(v.get('perun_api_enabled')):
        names.append(v['perun_api_hostname'])
    for gui in ('admin', 'profile', 'pwdreset', 'publications', 'consolidator', 'linker'):
        if to_bool(v.get(f'perun_ngui_{gui}_enabled')):
            names.append(v[f'perun_ngui_{gui}_hostname'])
    return list(dict.fromkeys(names))


def generate_certs(v):
    certs = ROOT / 'certs'
    certs.mkdir(exist_ok=True)
    names = hostnames(v)
    if (not (certs / 'hostkey.pem').exists() or not (certs / 'sp-key.pem').exists()) and not shutil.which('openssl'):
        sys.exit('OpenSSL não encontrado. Instale o OpenSSL e adicione o executável ao PATH antes de gerar os certificados.')
    if not (certs / 'hostkey.pem').exists():
        print('Gerando certificado TLS autoassinado para: ' + ', '.join(names))
        san = ','.join(f'DNS:{n}' for n in names)
        subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:3072', '-nodes', '-days', '825', '-sha256',
                        '-subj', f'/CN={names[0]}', '-addext', f'subjectAltName={san}', '-addext', 'basicConstraints=critical,CA:FALSE',
                        '-keyout', str(certs / 'hostkey.pem'), '-out', str(certs / 'hostcert.pem')], check=True)
        shutil.copyfile(certs / 'hostcert.pem', certs / 'hostchain.pem')
        shutil.copyfile(certs / 'hostcert.pem', certs / 'hostfullchain.pem')
    if not (certs / 'sp-key.pem').exists():
        print('Gerando par de chaves do SP Shibboleth do Perun')
        subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:3072', '-nodes', '-days', '3650', '-sha256',
                        '-subj', f'/CN={v["perun_rpc_hostname"]}',
                        '-keyout', str(certs / 'sp-key.pem'), '-out', str(certs / 'sp-cert.pem')], check=True)
    shib = BUILD / 'apache' / 'shibboleth'
    for name in ('sp-key.pem', 'sp-cert.pem'):
        shutil.copyfile(certs / name, shib / name)


if __name__ == '__main__':
    main()
