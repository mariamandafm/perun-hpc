#!/usr/bin/env python3
"""Cria no banco do Perun o que o fluxo de registro do SATOSA precisa (README do config-hpc-satosa, seção 4):
atributos usados pelos plugins accounts e attribute_store e as VOs de config/vars.yml (perun_setup).

Pode rodar quantas vezes quiser: só cria o que falta. Usa a API em /ba/ com o usuário "perun".

    python3 tools/perun_setup.py                       # Apache publicado em 127.0.0.1:8443 (padrão)
    python3 tools/perun_setup.py --connect 10.0.0.5:8443

O formulário de inscrição das VOs de serviço não é criado aqui: monte-o na Admin GUI.
"""
import argparse
import base64
import http.client
import json
import socket
import ssl
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from render import build_vars, make_env  # noqa: E402

# (nome completo, tipo Java, único, descrição). Os "core" e "virt" já existem num Perun novo; os "def" não.
ATTRIBUTES = [
    ('urn:perun:user:attribute-def:def:login-namespace:geant-core-aai-persistent-shadow', 'java.lang.String', False,
     'CUID do usuário, gravado pelo plugin accounts do SATOSA'),
    ('urn:perun:ues:attribute-def:def:iuids', 'java.util.ArrayList', True,
     'CUID na identidade externa; o plugin accounts procura o usuário por ele'),
    ('urn:perun:ues:attribute-def:def:affiliation', 'java.lang.String', False,
     'Afiliação (eduPersonScopedAffiliation) vinda do IdP'),
    ('urn:perun:user:attribute-def:def:preferredMail', 'java.lang.String', False, 'E-mail preferido'),
]
# Lidos pelo attribute_store; só conferidos, porque vêm com o Perun.
EXPECTED = [
    'urn:perun:user:attribute-def:core:displayName',
    'urn:perun:user:attribute-def:core:firstName',
    'urn:perun:user:attribute-def:core:lastName',
    'urn:perun:user:attribute-def:virt:groupNames',
]


class PerunError(Exception):
    def __init__(self, name, message):
        super().__init__(f'{name}: {message}')
        self.name = name


class Api:
    """Cliente JSON da API RPC. Conecta em --connect, mas manda SNI e Host com o nome da API, para o Apache
    escolher o vhost certo. O certificado não é conferido: a conexão é local e o padrão é autoassinado."""

    def __init__(self, hostname, connect, user, password):
        self.hostname = hostname
        self.ip, _, port = connect.rpartition(':')
        self.port = int(port)
        self.auth = 'Basic ' + base64.b64encode(f'{user}:{password}'.encode()).decode()
        self.context = ssl.create_default_context()
        self.context.check_hostname = False
        self.context.verify_mode = ssl.CERT_NONE

    def __call__(self, method, **params):
        sock = socket.create_connection((self.ip, self.port), timeout=30)
        conn = http.client.HTTPSConnection(self.hostname, self.port, context=self.context)
        conn.sock = self.context.wrap_socket(sock, server_hostname=self.hostname)
        conn.request('POST', f'/ba/rpc/json/{method}', body=json.dumps(params),
                     headers={'Host': self.hostname, 'Authorization': self.auth, 'Content-Type': 'application/json'})
        resp = conn.getresponse()
        body = resp.read().decode()
        conn.close()
        if resp.status == 401:
            sys.exit('A API recusou o usuário "perun" (401). Confira a senha em config/secrets.yml e rode render.py.')
        data = json.loads(body) if body.strip() else None
        if isinstance(data, dict) and 'errorId' in data:
            raise PerunError(data.get('name', '?'), data.get('message', ''))
        if resp.status >= 400:
            raise PerunError(f'HTTP {resp.status}', body[:300])
        return data


def split_name(full):
    namespace, _, friendly = full.rpartition(':')
    # login-namespace:<ns> e similares: o friendlyName leva o parâmetro depois do primeiro ":".
    for prefix in ('login-namespace',):
        marker = f':{prefix}:'
        if marker in full:
            namespace = full[:full.index(marker)]
            friendly = full[full.index(marker) + 1:]
    return namespace, friendly


def get_attribute(api, name):
    try:
        return api('attributesManager/getAttributeDefinition', attributeName=name)
    except PerunError as err:
        if err.name == 'AttributeNotExistsException':
            return None
        raise


def ensure_attribute(api, name, java_type, unique, description):
    attr = get_attribute(api, name)
    if attr is None:
        namespace, friendly = split_name(name)
        attr = api('attributesManager/createAttribute', attribute={
            'namespace': namespace, 'friendlyName': friendly, 'type': java_type,
            'displayName': friendly, 'description': description})
        print(f'  criado     {name}')
    else:
        print(f'  já existe  {name}')
    if unique and not attr.get('unique'):
        api('attributesManager/convertAttributeToUnique', attrDefId=attr['id'])
        print(f'             convertido para único')


def ensure_vo(api, short_name, name):
    try:
        vo = api('vosManager/getVoByShortName', shortName=short_name)
        print(f'  já existe  VO {short_name} (id {vo["id"]})')
    except PerunError as err:
        if err.name != 'VoNotExistsException':
            raise
        vo = api('vosManager/createVo', vo={'name': name, 'shortName': short_name})
        print(f'  criada     VO {short_name} (id {vo["id"]})')
    return vo


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--connect', default='127.0.0.1:8443', help='endereço:porta do Apache do Perun')
    args = parser.parse_args()

    v = build_vars(make_env())
    setup = v.get('perun_setup') or {}
    api = Api(v['perun_api_hostname'], args.connect, 'perun', v['perun_apache_basicAuth_user_perun_password'])

    principal = api('authzResolver/getPerunPrincipal')
    print(f'Conectado como {principal.get("actor")} em {v["perun_api_hostname"]} ({args.connect})')

    print('Atributos:')
    for attr in ATTRIBUTES:
        ensure_attribute(api, *attr)
    missing = [name for name in EXPECTED if get_attribute(api, name) is None]
    for name in EXPECTED:
        print(f'  {"FALTA    " if name in missing else "já existe "} {name}')

    print('VOs:')
    registry = setup.get('registry_vo')
    registry_vo = ensure_vo(api, registry['short_name'], registry['name']) if registry else None
    for vo in setup.get('service_vos') or []:
        ensure_vo(api, vo['short_name'], vo['name'])

    if registry_vo:
        print(f'\nNo proxy-hpc: PERUN_VO_ID={registry_vo["id"]}')
    if missing:
        sys.exit('Atributos esperados não existem no Perun: ' + ', '.join(missing))


if __name__ == '__main__':
    main()
