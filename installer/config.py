#!/usr/bin/env python3
"""Local configuration rendering and file transactions. No third-party modules."""

import ipaddress
import json
import os
from pathlib import Path
import pwd
import re
import stat
import subprocess
import sys
import tempfile
import time
from urllib.parse import quote
from urllib.request import ProxyHandler, build_opener


BASE = Path('/opt/server-confs')
BACKUPS = Path('/var/backups/server-confs')
PROJECTS = {'caddy': 'caddy', 'immich': 'immich', 'zitadel': 'zitadel',
            'zipline': 'zipline', 'vaultwarden': 'vw', 'gatus': 'gatus'}
SCHEMAS = {
    'edge': {'domain': 'domain', 'alpine_ip': 'private_ip', 'bind_ip': 'ip'},
    'caddy': {'domain': 'domain', 'edge_ip': 'private_ip', 'bind_ip': 'private_ip', 'routes': 'routes',
              'website_ip': 'private_ip', 'crowdsec_key': 'api_key'},
    'website': {'checkout': 'path', 'bun': 'path', 'bind_ip': 'private_ip', 'proxy_ip': 'private_ip', 'upload_token': 'token'},
    'immich': {'version': 'version', 'uploads': 'path', 'database': 'path', 'db_password': 'password'},
    'zitadel': {'domain': 'domain', 'admin_user': 'identifier', 'admin_email': 'email', 'admin_password': 'admin_password',
                'db_password': 'password', 'masterkey': 'masterkey'},
    'zipline': {'db_password': 'password', 'core_secret': 'token'},
    'vaultwarden': {'domain': 'domain', 'db_password': 'password', 'admin_token': 'token'},
    'gatus': {'domain': 'domain'},
}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def safe_path(path):
    path = Path(path)
    require(path.is_absolute() and '..' not in path.parts, 'Use an absolute path without .. components.')
    for part in (path, *path.parents):
        require(not part.is_symlink(), 'Symlinked configuration paths are not supported.')
    return path


def private_directory(path):
    path = safe_path(path)
    if path.exists():
        info = path.stat()
        require(path.is_dir() and info.st_uid == os.geteuid() and not info.st_mode & 0o066,
                'Deployment directory must be owned by the current user with mode 0700 or 0711.')
    else:
        path.mkdir(mode=0o700, parents=True)
    return path


def read_settings(path):
    path = safe_path(path)
    if not path.exists():
        return {}
    info = path.stat()
    require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid() and not info.st_mode & 0o077,
            'Settings must be a private, owned regular file (0600).')
    data = json.loads(path.read_text())
    require(isinstance(data, dict) and all(isinstance(k, str) and isinstance(v, str) for k, v in data.items()),
            'Invalid settings file.')
    return data


def write_private(path, content, mode=0o600, owner=None):
    path = safe_path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix='.install-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, mode)
        if owner is not None:
            os.chown(temporary, *owner)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def write_json(path, data):
    write_private(path, json.dumps(data, indent=2) + '\n')


def valid(value, kind):
    if not value or len(value) > 4096 or any(ord(c) < 32 or ord(c) > 126 for c in value):
        return False
    if kind in ('ip', 'private_ip'):
        try:
            address = ipaddress.IPv4Address(value)
            allowed = any(address in ipaddress.ip_network(n) for n in
                          ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16', '127.0.0.0/8'))
            return not address.is_multicast and not address.is_unspecified and (kind == 'ip' or allowed)
        except ValueError:
            return False
    if kind == 'domain':
        return len(value) <= 253 and '.' in value and all(
            re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', part) for part in value.split('.'))
    if kind == 'path':
        return bool(re.fullmatch(r'/[A-Za-z0-9_./ -]+', value)) and '..' not in Path(value).parts and value != '/'
    if kind == 'identifier':
        return bool(re.fullmatch(r'[A-Za-z][A-Za-z0-9_-]{0,62}', value))
    if kind == 'email':
        return bool(re.fullmatch(r'[A-Za-z0-9_.+%-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}', value))
    if kind == 'version':
        return bool(re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,100}', value))
    if kind == 'routes':
        routes = value.split(',')
        return len(set(routes)) == len(routes) and set(routes) <= {'website', 'immich', 'zitadel', 'zipline'}
    if kind in ('password', 'token', 'api_key', 'masterkey', 'admin_password'):
        if re.fullmatch(r'[xX*]+', value) or value in ('postgres', 'password', 'MasterkeyNeedsToHave32Characters'):
            return False
        if kind == 'masterkey':
            return len(value) == 32 and value == value.strip()
        if kind == 'api_key':
            return len(value) >= 32 and value.isalnum()
        if kind == 'admin_password':
            return len(value) >= 12 and value == value.strip() and all(re.search(pattern, value) for pattern in
                                          (r'[A-Z]', r'[a-z]', r'[0-9]', r'[^A-Za-z0-9]'))
        return len(value) >= (32 if kind == 'token' else 16) and value == value.strip()
    return False


def raw_env(stage, filename, values):
    require(all(re.fullmatch(r'[A-Za-z][A-Za-z0-9_]*', key) for key in values), 'Invalid environment key.')
    require(all('\n' not in str(v) and '\r' not in str(v) and '\0' not in str(v) for v in values.values()),
            'Environment values must be single-line.')
    write_private(stage / filename, ''.join(f'{key}={value}\n' for key, value in values.items()))
    return [{'path': f'./{filename}', 'format': 'raw', 'required': True}]


def bind(source, target, read_only=False):
    return {'type': 'bind', 'source': str(source), 'target': target, 'read_only': read_only,
            'bind': {'create_host_path': False}}


def replace_once(text, old, new):
    require(text.count(old) == 1, 'Source configuration changed; expected field was not found exactly once.')
    return text.replace(old, new, 1)


def change_domain(text, domain):
    return re.sub(r'(?<![a-z0-9.-])((?:moxiu|photos|zita|zip|status|vw)\.)?vacpro\.fyi(?![a-z0-9.-])',
                  lambda match: (match[1] or '') + domain, text)


def interpolate(data, variables):
    if isinstance(data, dict):
        return {key: interpolate(value, variables) for key, value in data.items()}
    if isinstance(data, list):
        return [interpolate(value, variables) for value in data]
    if not isinstance(data, str):
        return data

    def replacement(match):
        name = match[1]
        require(name in variables, f'Unhandled source setting: {name}. Refusing to guess.')
        return variables[name]

    return re.sub(r'\$\{([A-Z0-9_]+)(?::[-?][^}]*)?\}', replacement, data)


def external_networks(document, names):
    for key, name in names.items():
        if key in document.get('networks', {}):
            document['networks'][key] = {'name': name, 'external': True}


def render_caddy(repo, host, stage, settings, document=None):
    text = (repo / host / 'caddy/Caddyfile').read_text()
    text = change_domain(text, settings['domain'])
    if host == 'debian':
        require(text.count('10.0.0.2:80') == 5, 'Unexpected edge upstream configuration.')
        text = text.replace('10.0.0.2:80', settings['alpine_ip'] + ':80')
        text = '{\n    default_bind ' + settings['bind_ip'] + '\n}\n\n' + text
        write_private(stage / 'Caddyfile', text)
        return
    routes = settings['routes'].split(',')
    sections = re.split(r'(?m)^# (root|my website|immich|zitadel|zipline)\n', text)
    require(len(sections) == 11, 'Unexpected Alpine Caddyfile sections.')
    names = {'root': 'website', 'my website': 'website', 'immich': 'immich', 'zitadel': 'zitadel', 'zipline': 'zipline'}
    text = sections[0] + ''.join(sections[i + 1] for i in range(1, len(sections), 2) if names[sections[i]] in routes)
    text = re.sub(r'(?m)^\s*api_key x+\s*$', '        api_key {env.CROWDSEC_API_KEY}', text, count=1)
    require('api_key {env.CROWDSEC_API_KEY}' in text, 'Missing source CrowdSec API key field.')
    text = text.replace('10.0.0.1/32', settings['edge_ip'] + '/32')
    text = re.sub(r'(?<=remote_ip )10\.0\.0\.1\b', settings['edge_ip'], text)
    text = text.replace('172.17.0.1:', settings['website_ip'] + ':')
    write_private(stage / 'Caddyfile', text)
    dockerfile = (repo / 'alpine/caddy/Dockerfile').read_text()
    dockerfile = replace_once(dockerfile, 'COPY Caddyfile /etc/caddy/Caddyfile', '')
    write_private(stage / 'Dockerfile', dockerfile)
    write_private(stage / '.dockerignore', '*\n!Dockerfile\n')
    write_private(stage / 'crowdsec/acquis.yaml', (repo / 'alpine/caddy/crowdsec/acquis.yaml').read_text())
    services = document['services']
    services['caddy'].pop('environment', None)
    services['caddy']['env_file'] = raw_env(stage, 'caddy.env', {'CROWDSEC_API_KEY': settings['crowdsec_key']})
    services['crowdsec']['env_file'] = raw_env(stage, 'crowdsec.env', {'BOUNCER_KEY_moxiu': settings['crowdsec_key']})
    services['crowdsec']['healthcheck']['test'] = ['CMD', 'cscli', 'lapi', 'status']
    services['crowdsec']['volumes'].append({'type': 'volume', 'source': 'crowdsec_config', 'target': '/etc/crowdsec'})
    document['volumes']['crowdsec_config'] = {'name': 'caddy_crowdsec_config'}
    services['caddy']['ports'] = [f"{settings['bind_ip']}:80:80"]
    services['caddy']['image'] = 'server-confs-caddy:local'
    network_names = {'proxy': 'caddy_proxy'}
    for route, network in [('immich', 'immich_default'), ('zitadel', 'zitadel'), ('zipline', 'zipline_default')]:
        if route in routes:
            network_names[network] = network
    services['caddy']['networks'] = {name: None for name in network_names}
    document['networks'] = {key: {'external': True, 'name': value} for key, value in network_names.items()}


def render(repo, host, component, stage):
    settings = read_settings(stage / 'settings.json')
    schema = SCHEMAS['edge' if host == 'debian' and component == 'caddy' else component]
    require(all(key in settings and valid(settings[key], kind) for key, kind in schema.items()),
            'Required settings are missing or invalid.')
    dest = BASE / host / component
    if component == 'website':
        render_website(stage, settings, dest)
        return
    if component == 'caddy' and host == 'debian':
        render_caddy(repo, host, stage, settings)
        return
    document = json.loads((stage / 'source.json').read_text())
    document['name'] = PROJECTS[component]
    services = document['services']
    if component == 'caddy':
        render_caddy(repo, host, stage, settings, document)
    elif component == 'immich':
        for key in ('uploads', 'database'):
            directory = safe_path(settings[key])
            require(directory.is_dir(), 'Create the Immich media/database directories before deploying.')
        require(settings['uploads'] != settings['database'], 'Immich media and database directories must differ.')
        password = settings['db_password']
        for name in ('immich-server', 'immich-machine-learning'):
            services[name]['env_file'] = raw_env(stage, 'immich.env', {
                'DB_PASSWORD': password, 'DB_USERNAME': 'postgres', 'DB_DATABASE_NAME': 'immich',
                'DB_HOSTNAME': 'database', 'REDIS_HOSTNAME': 'redis'})
        services['database']['environment'].pop('POSTGRES_PASSWORD')
        services['database']['env_file'] = raw_env(stage, 'database.env', {'POSTGRES_PASSWORD': password})
        services['database']['volumes'] = [bind(settings['database'], '/var/lib/postgresql/data')]
        services['immich-server']['volumes'][0] = bind(settings['uploads'], '/data')
        external_networks(document, {'proxy': 'caddy_proxy', 'default': 'immich_default'})
        document = interpolate(document, {'DB_USERNAME': 'postgres', 'DB_DATABASE_NAME': 'immich', 'IMMICH_VERSION': settings['version']})
    elif component == 'zipline':
        services['postgresql']['env_file'] = raw_env(stage, 'database.env', {'POSTGRES_PASSWORD': settings['db_password']})
        services['postgresql']['environment'].pop('POSTGRES_PASSWORD')
        services['zipline'].pop('environment', None)
        services['zipline']['env_file'] = raw_env(stage, 'zipline.env', {
            'DATABASE_URL': 'postgres://zipline:' + quote(settings['db_password'], safe='') + '@postgresql:5432/zipline',
            'CORE_SECRET': settings['core_secret']})
        services['zipline']['ports'] = ['127.0.0.1:3005:3000']
        services['zipline']['networks']['caddy_proxy'] = {'aliases': ['zipline']}
        services['zipline']['restart'] = 'unless-stopped'
        for volume in services['zipline']['volumes']:
            volume['source'] = str(dest / Path(volume['source']).name)
        external_networks(document, {'caddy_proxy': 'caddy_proxy', 'default': 'zipline_default'})
        document = interpolate(document, {'POSTGRESQL_USER': 'zipline', 'POSTGRESQL_DB': 'zipline'})
    elif component == 'vaultwarden':
        services['vaultwarden']['environment'] = {'DOMAIN': 'https://vw.' + settings['domain'], 'SIGNUPS_ALLOWED': 'false'}
        services['vaultwarden']['env_file'] = raw_env(stage, 'vaultwarden.env', {
            'ADMIN_TOKEN': settings['admin_token'],
            'DATABASE_URL': 'postgresql://vaultwarden:' + quote(settings['db_password'], safe='') + '@db/vaultwarden'})
        services['db']['environment'].pop('POSTGRES_PASSWORD')
        services['db']['env_file'] = raw_env(stage, 'database.env', {'POSTGRES_PASSWORD': settings['db_password']})
        services['vaultwarden']['ports'] = ['127.0.0.1:6769:80']
        services['vaultwarden']['volumes'][0]['source'] = str(dest / 'vw-data')
        services['db']['volumes'][0]['source'] = str(dest / 'pg-data')
        external_networks(document, {'caddy_proxy': 'caddy_proxy', 'vw_default': 'vw_default'})
    elif component == 'zitadel':
        services.pop('otel-collector')
        services.pop('redis')
        defaults = {}
        for line in (repo / 'alpine/zitadel/.env.example').read_text().splitlines():
            if line and not line.startswith('#'):
                key, value = line.split('=', 1)
                defaults[key] = value
        defaults.update({'ZITADEL_DOMAIN': 'zita.' + settings['domain'], 'ZITADEL_EXTERNALPORT': '443',
                         'ZITADEL_EXTERNALSECURE': 'true', 'ZITADEL_PUBLIC_SCHEME': 'https'})
        api = services['zitadel-api']
        api['command'] = ['start-from-init', '--masterkeyFromEnv']
        api['environment'].pop('ZITADEL_DATABASE_POSTGRES_DSN')
        api['environment'].pop('ZITADEL_FIRSTINSTANCE_ORG_HUMAN_PASSWORD')
        api['environment']['ZITADEL_FIRSTINSTANCE_ORG_HUMAN_USERNAME'] = settings['admin_user']
        api['environment']['ZITADEL_FIRSTINSTANCE_ORG_HUMAN_EMAIL_ADDRESS'] = settings['admin_email']
        api['env_file'] = raw_env(stage, 'zitadel.env', {
            'ZITADEL_MASTERKEY': settings['masterkey'],
            'ZITADEL_FIRSTINSTANCE_ORG_HUMAN_PASSWORD': settings['admin_password'],
            'ZITADEL_DATABASE_POSTGRES_DSN': 'postgresql://postgres:' + quote(settings['db_password'], safe='') + '@postgres:5432/zitadel?sslmode=disable'})
        services['postgres']['environment'].pop('POSTGRES_PASSWORD')
        services['postgres']['env_file'] = raw_env(stage, 'database.env', {'POSTGRES_PASSWORD': settings['db_password']})
        services['proxy']['ports'] = ['127.0.0.1:8080:80']
        services['proxy']['networks']['zitadel'] = {'aliases': ['zitadel-proxy-1']}
        external_networks(document, {'zitadel': 'zitadel'})
        document = interpolate(document, defaults)
    elif component == 'gatus':
        services['gatus']['ports'] = ['127.0.0.1:3002:8080']
        services['gatus']['volumes'][0]['source'] = str(dest / 'data')
        write_private(stage / 'config.yaml', change_domain((repo / 'debian/gatus/config.yaml').read_text(), settings['domain']))
    else:
        raise ValueError('Unsupported component.')
    encoded = json.dumps(document)
    require('${' not in encoded and not re.search(r'x{16,}', encoded), 'Unresolved source value; refusing deployment.')
    write_json(stage / 'compose.json', document)


def website_account(settings):
    checkout = safe_path(settings['checkout'])
    bun = safe_path(settings['bun'])
    require(checkout.is_dir() and (checkout / 'server.js').is_file() and (checkout / 'package.json').is_file(),
            'Select a complete website checkout.')
    require(bun.is_file() and os.access(bun, os.X_OK), 'Bun must be an executable regular file.')
    require(not any((checkout / name).exists() for name in ('.env', '.env.local', '.env.production')),
            'Move existing website .env files to a safe backup first; installer uses private runtime JSON settings.')
    return pwd.getpwuid(checkout.stat().st_uid)


def render_website(stage, settings, dest):
    account = website_account(settings)
    values = {'NODE_ENV': 'production', 'HOST': settings['bind_ip'], 'PORT': '3001', 'FILES_DOWNLOAD_PORT': '3003',
              'TRUSTED_PROXY_IPS': settings['proxy_ip'], 'FILES_UPLOAD_TOKEN': settings['upload_token']}
    write_json(stage / 'website.json', {'bun': settings['bun'], 'checkout': settings['checkout'], 'environment': values})
    write_private(stage / 'website-run.py', (Path(__file__).parent / 'website-run.py').read_text())
    write_private(stage / 'moxiuweb', f'''#!/sbin/openrc-run
name="moxiuweb"
description="moxiu website and file stash"
command="/usr/bin/python3"
command_args="{dest}/website-run.py"
directory="{settings['checkout']}"
command_user="{account.pw_name}:{account.pw_gid}"
pidfile="/run/moxiuweb.pid"
command_background=true
depend() {{
    need net
    after docker
}}
''')


def website_check(settings):
    account = website_account(settings)

    def demote():
        if os.geteuid() == 0:
            os.initgroups(account.pw_name, account.pw_gid)
            os.setgid(account.pw_gid)
            os.setuid(account.pw_uid)

    environment = {'PATH': os.environ.get('PATH', '/usr/bin:/bin'), 'HOME': account.pw_dir, 'NODE_ENV': 'production'}
    common = {'cwd': settings['checkout'], 'env': environment, 'preexec_fn': demote,
              'stderr': subprocess.DEVNULL}
    version = subprocess.check_output([settings['bun'], '--version'], **common).decode().strip()
    match = re.fullmatch(r'(\d+)\.(\d+)\.(\d+)', version)
    require(match is not None and tuple(map(int, match.groups())) >= (1, 4, 3), 'Bun >= 1.4.3 (stable) is required.')
    for script in ('check', 'build', 'test'):
        subprocess.run([settings['bun'], 'run', script], stdout=subprocess.DEVNULL, check=True, **common)


def website_health(settings):
    opener = build_opener(ProxyHandler({}))
    for attempt in range(20):
        try:
            for port in (3001, 3003):
                url = f"http://{settings['bind_ip']}:{port}/" + ('files/' if port == 3003 else '')
                with opener.open(url, timeout=2) as response:
                    require(response.status == 200, 'Website response check failed.')
            return
        except (OSError, ValueError):
            if attempt == 19:
                raise ValueError('Website/download listener did not become ready.') from None
            time.sleep(1)


def generated_files(directory):
    manifest = directory / 'files.json'
    if manifest.exists():
        files = json.loads(manifest.read_text())
    else:
        files = [str(p.relative_to(directory)) for p in directory.rglob('*') if p.is_file()]
    require(isinstance(files, list) and all(isinstance(f, str) and not Path(f).is_absolute() and
            '..' not in Path(f).parts and f not in ('files.json', 'source.json') for f in files), 'Invalid file manifest.')
    for relative in files:
        path = safe_path(directory / relative)
        require(path.is_file(), 'Generated file missing.')
    return files


def reuse(source, target):
    write_json(target, read_settings(source))


def stage_existing(source, stage):
    private_directory(source)
    for relative in generated_files(source):
        original = safe_path(source / relative)
        info = original.stat()
        require(info.st_uid == os.geteuid() or relative == 'website.json', 'Unexpected file owner.')
        write_private(stage / relative, original.read_text())


def destinations(stage, dest, host, component):
    result = [(stage / name, dest / name) for name in generated_files(stage)]
    if component == 'caddy' and host == 'debian':
        result.append((stage / 'Caddyfile', Path('/etc/caddy/Caddyfile')))
    if component == 'website':
        result.append((stage / 'moxiuweb', Path('/etc/init.d/moxiuweb')))
    return result


def install(stage, dest, host, component, backups=BACKUPS):
    private_directory(dest)
    private_directory(backups)
    backup = Path(tempfile.mkdtemp(prefix=f'{host}-{component}-', dir=backups))
    files = generated_files(stage)
    write_json(stage / 'files.json', files)
    pairs = destinations(stage, dest, host, component) + [(stage / 'files.json', dest / 'files.json')]
    journal = []
    for index, (source, target) in enumerate(pairs):
        safe_path(target)
        entry = {'target': str(target), 'backup': None, 'mode': None, 'uid': None, 'gid': None}
        if target.exists():
            info = target.stat()
            require(stat.S_ISREG(info.st_mode), 'Refusing to replace a non-regular file.')
            saved = backup / str(index)
            write_private(saved, target.read_text())
            entry.update(backup=str(saved), mode=stat.S_IMODE(info.st_mode), uid=info.st_uid, gid=info.st_gid)
        journal.append(entry)
    write_json(backup / 'journal.json', journal)
    print(backup, flush=True)
    for source, target in pairs:
        mode, owner = 0o600, None
        if str(target) == '/etc/caddy/Caddyfile':
            account = pwd.getpwnam('caddy')
            mode, owner = 0o640, (0, account.pw_gid)
            if not target.parent.exists():
                target.parent.mkdir(mode=0o755)
        elif str(target) == '/etc/init.d/moxiuweb':
            mode = 0o755
        elif component == 'website' and target.name == 'website.json':
            account = website_account(read_settings(stage / 'settings.json'))
            owner = (account.pw_uid, account.pw_gid)
        elif component == 'website' and target.name == 'website-run.py':
            mode = 0o644
        write_private(target, source.read_text(), mode, owner)
    if component in ('zipline', 'vaultwarden', 'gatus'):
        directories = {'zipline': ('uploads', 'public', 'themes'), 'vaultwarden': ('vw-data', 'pg-data'), 'gatus': ('data',)}
        for name in directories[component]:
            path = safe_path(dest / name)
            require(not path.exists() or path.is_dir(), 'Service data path must be a directory.')
            path.mkdir(mode=0o755, exist_ok=True)
    if component == 'website':
        account = website_account(read_settings(stage / 'settings.json'))
        # The service account needs traversal to its runtime settings; secret files remain 0600.
        for path in (BASE, BASE / host, dest):
            os.chmod(path, 0o711)


def restore(backup):
    private_directory(backup)
    journal = json.loads((backup / 'journal.json').read_text())
    for entry in reversed(journal):
        target = safe_path(entry['target'])
        if entry['backup']:
            saved = safe_path(entry['backup'])
            require(saved.parent == backup, 'Invalid backup location.')
            write_private(target, saved.read_text(), entry['mode'], (entry['uid'], entry['gid']))
        elif target.exists():
            require(target.is_file(), 'Refusing to remove a non-regular target.')
            target.unlink()


def health(document, output):
    try:
        records = json.loads(output)
        if isinstance(records, dict):
            records = [records]
    except json.JSONDecodeError:
        records = [json.loads(line) for line in output.splitlines() if line.strip()]
    expected = {name for name, service in document['services'].items() if not service.get('profiles')}
    running = {item['Service'] for item in records if item.get('State') == 'running' and item.get('Health', '') in ('', 'healthy')}
    require(expected <= running, 'Some selected containers are missing, unhealthy or stopped.')


def main(args):
    action, *args = args
    if action == 'set':
        path, key, kind = args
        value = sys.stdin.read()
        require(re.fullmatch(r'[a-z_]+', key), 'Invalid setting key.')
        require(valid(value, kind), 'Value rejected; check the documented format/length.')
        settings = read_settings(path)
        require(key not in settings or settings[key] == value or kind not in
                ('password', 'token', 'api_key', 'masterkey', 'admin_password'),
                'Existing credentials are immutable here. Rotate them in the service first.')
        settings[key] = value
        write_json(Path(path), settings)
    elif action == 'has':
        sys.exit(0 if args[1] in read_settings(args[0]) else 1)
    elif action == 'get':
        key = args[1]
        require(key not in ('db_password', 'upload_token', 'crowdsec_key', 'core_secret', 'masterkey', 'admin_password', 'admin_token'),
                'Secret values cannot be displayed.')
        print(read_settings(args[0])[key])
    elif action == 'reuse':
        reuse(*map(Path, args))
    elif action == 'prepare':
        private_directory(args[0])
    elif action == 'check-lock':
        path = safe_path(args[0])
        if path.exists():
            require(path.is_file() and path.stat().st_uid == os.geteuid() and not path.stat().st_mode & 0o077,
                    'Unsafe installer lock file.')
    elif action == 'render':
        render(Path(args[0]), args[1], args[2], Path(args[3]))
    elif action == 'stage-existing':
        stage_existing(*map(Path, args))
    elif action == 'install':
        install(Path(args[0]), Path(args[1]), args[2], args[3])
    elif action == 'restore':
        restore(Path(args[0]))
    elif action == 'networks':
        document = json.loads(Path(args[0]).read_text())
        for network in document.get('networks', {}).values():
            if network.get('external'):
                require(re.fullmatch(r'[a-z][a-z0-9_]*', network['name']), 'Invalid Docker network name.')
                print(network['name'])
    elif action == 'health':
        health(json.loads(Path(args[0]).read_text()), sys.stdin.read())
    elif action == 'website-check':
        website_check(read_settings(args[0]))
    elif action == 'website-health':
        website_health(read_settings(args[0]))
    elif action == 'compose-version':
        match = re.fullmatch(r'v?(\d+)\.(\d+)\.(\d+)(?:[-+].*)?', args[0])
        require(match is not None and tuple(map(int, match.groups())) >= (2, 30, 0), 'Compose >= 2.30 required.')
    else:
        raise ValueError('Unknown helper action.')


if __name__ == '__main__':
    os.umask(0o077)
    try:
        main(sys.argv[1:])
    except (ValueError, OSError, KeyError, TypeError, subprocess.SubprocessError) as error:
        message = str(error) if type(error) is ValueError else 'Check file ownership, prerequisites and source compatibility.'
        print('[!] Configuration operation failed. ' + message, file=sys.stderr)
        sys.exit(1)
