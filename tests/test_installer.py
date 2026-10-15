import contextlib
import importlib.util
import io
import json
import os
import pty
from pathlib import Path
import shutil
import select
import stat
import subprocess
import tempfile
import unittest
from unittest.mock import patch


REPO = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('config', REPO / 'installer/config.py')
config = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(config)


class InstallerTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix='server-confs-test-')
        self.root = Path(self.temporary.name)
        self.stage = self.root / 'stage'
        self.stage.mkdir(mode=0o700)

    def tearDown(self):
        self.temporary.cleanup()

    def bash(self, body, input_text='', environment=None):
        return subprocess.run(['bash', '-c', 'source "$1"; ' + body, 'test', str(REPO / 'setup.sh')],
                              input=input_text, text=True, capture_output=True, env=environment)

    def test_detect_os_does_not_source_shell_code(self):
        for identifier in ('alpine', 'debian'):
            path = self.root / 'os-release'
            path.write_text(f'NAME="stuff"\nID="{identifier}"\nVERSION_ID="13"\n')
            result = self.bash('detect_os "$OS_FILE"', environment={**os.environ, 'OS_FILE': str(path)})
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), identifier)
        marker = self.root / 'executed'
        path.write_text(f'ID=$(touch {marker})\nID_LIKE=debian\n')
        self.assertNotEqual(self.bash('detect_os "$OS_FILE"', environment={**os.environ, 'OS_FILE': str(path)}).returncode, 0)
        self.assertFalse(marker.exists())

    def test_destinations_and_role_separation(self):
        for host, component, suffix in [('alpine', 'immich', 'alpine/immich-app'), ('alpine', 'vaultwarden', 'alpine/vw'),
                                        ('debian', 'gatus', 'debian/gatus')]:
            result = self.bash(f'TARGET_OS={host}; component_source {component}')
            self.assertEqual(result.stdout.strip(), str(REPO / suffix))
        self.assertNotEqual(self.bash('TARGET_OS=debian; component_source immich').returncode, 0)
        config.write_private(self.stage / 'Caddyfile', 'test')
        mapped = config.destinations(self.stage, self.root / 'deployment', 'debian', 'caddy')
        self.assertIn(Path('/etc/caddy/Caddyfile'), [target for source, target in mapped])

    def test_input_validation(self):
        for value, kind in [('10.0.0.2', 'private_ip'), ('192.168.2.4', 'private_ip'), ('vacpro.fyi', 'domain'),
                            ('/mnt/photos and stuff', 'path'), ("strong'\"$`password!", 'password')]:
            self.assertTrue(config.valid(value, kind), (value, kind))
        for value, kind in [('8.8.8.8', 'private_ip'), ('0.0.0.0', 'private_ip'), ('999.2.3.4', 'ip'),
                            ('foo; reboot', 'domain'), ('/tmp/../etc', 'path'), ('/tmp/$(touch x)', 'path'),
                            ('x' * 48, 'token'), ('postgres', 'password'), ('a\nb', 'password'),
                            ('immich,unknown', 'routes'), ('a' * 31, 'masterkey'), ('a' * 33, 'masterkey')]:
            self.assertFalse(config.valid(value, kind), (value, kind))

    def test_secret_round_trip_no_shell_execution_or_printing(self):
        value = "SafeLongPassword'$HOME`id`$(id)\\end#= :p"
        path = self.stage / 'settings.json'
        command = ['python3', str(REPO / 'installer/config.py'), 'set', str(path), 'db_password', 'password']
        result = subprocess.run(command, input=value, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn(value, result.stdout + result.stderr)
        self.assertEqual(config.read_settings(path)['db_password'], value)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        changed = subprocess.run(command, input='DifferentSecurePassword!', text=True, capture_output=True)
        self.assertNotEqual(changed.returncode, 0)
        self.assertEqual(config.read_settings(path)['db_password'], value)
        result = subprocess.run(['python3', str(REPO / 'installer/config.py'), 'get', str(path), 'db_password'], capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn(value.encode(), result.stdout + result.stderr)

    def test_backup_restore_and_no_data_changes(self):
        dest = self.root / 'dest'
        dest.mkdir(mode=0o700)
        target = dest / 'custom.conf'
        target.write_text('old config\n')
        target.chmod(0o640)
        (dest / 'data').mkdir()
        (dest / 'data/keep').write_text('service data')
        config.write_private(self.stage / 'custom.conf', 'new config\n')
        config.write_private(self.stage / 'new.conf', 'new file')
        with contextlib.redirect_stdout(io.StringIO()) as output:
            config.install(self.stage, dest, 'alpine', 'test', self.root / 'backups')
        backup = Path(output.getvalue().strip())
        self.assertEqual(target.read_text(), 'new config\n')
        self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o700)
        config.restore(backup)
        self.assertEqual(target.read_text(), 'old config\n')
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o640)
        self.assertFalse((dest / 'new.conf').exists())
        self.assertEqual((dest / 'data/keep').read_text(), 'service data')

    def test_backup_precedes_failed_write(self):
        dest = self.root / 'dest'
        dest.mkdir(mode=0o700)
        (dest / 'keep.conf').write_text('original')
        config.write_private(self.stage / 'keep.conf', 'replacement')
        original = config.write_private

        def fail_install(path, *args, **kwargs):
            if Path(path) == dest / 'keep.conf':
                raise OSError('simulated write failure')
            return original(path, *args, **kwargs)

        with patch.object(config, 'write_private', fail_install), contextlib.redirect_stdout(io.StringIO()) as output:
            with self.assertRaises(OSError):
                config.install(self.stage, dest, 'alpine', 'test', self.root / 'backups')
        backup = Path(output.getvalue().strip())
        self.assertEqual((backup / '0').read_text(), 'original')
        self.assertEqual((dest / 'keep.conf').read_text(), 'original')

    def test_reuse_rejects_public_settings_and_symlinks(self):
        settings = self.stage / 'settings.json'
        config.write_json(settings, {'db_password': 'keep this secret'})
        config.reuse(settings, self.stage / 'copy.json')
        self.assertEqual(config.read_settings(settings), config.read_settings(self.stage / 'copy.json'))
        settings.chmod(0o644)
        with self.assertRaises(ValueError):
            config.read_settings(settings)
        link = self.stage / 'link'
        link.symlink_to(settings)
        with self.assertRaises(ValueError):
            config.write_private(link, 'oops')
        with self.assertRaises(ValueError):
            config.private_directory(self.stage / 'link/inside')

    def test_manifest_cannot_escape_deployment(self):
        config.write_json(self.stage / 'files.json', ['../outside'])
        with self.assertRaises(ValueError):
            config.generated_files(self.stage)

    def test_dry_run_no_mutating_commands_or_files(self):
        mocks = self.root / 'bin'
        mocks.mkdir()
        for name in ('docker', 'python3', 'apk', 'apt-get', 'rc-service', 'systemctl', 'service', 'mkdir', 'mktemp', 'flock'):
            path = mocks / name
            path.write_text('#!/bin/sh\nprintf "unexpected command\\n" >&2\nexit 97\n')
            path.chmod(0o755)
        environment = {**os.environ, 'PATH': str(mocks) + ':' + os.environ['PATH']}
        before = set(self.root.rglob('*'))
        for host, selection in [('alpine', '1 2 3 4 5 6'), ('debian', '1 2')]:
            result = subprocess.run(['bash', str(REPO / 'setup.sh'), '--dry-run', '--os', host],
                                    cwd=self.root, input=selection + '\n', text=True, capture_output=True, env=environment)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('Dry run done', result.stdout)
            self.assertNotIn('unexpected command', result.stderr)
            self.assertNotIn('password', result.stderr.lower())
            self.assertNotIn('\x1b', result.stdout)
        self.assertEqual(before, set(self.root.rglob('*')))

    def test_help_invalid_flags_and_cancellation(self):
        for args, code in [(['--help'], 0), (['--os'], 1), (['--os', 'arch'], 1), (['--oops'], 1)]:
            result = subprocess.run(['bash', str(REPO / 'setup.sh'), *args], text=True, capture_output=True)
            self.assertEqual(result.returncode, code)
        result = subprocess.run(['bash', str(REPO / 'setup.sh'), '--dry-run', '--os', 'alpine'],
                                input='q\n', text=True, capture_output=True)
        self.assertEqual(result.returncode, 0)
        self.assertNotIn('Deploying', result.stdout)

    def test_failure_handler_stops_and_has_no_command_or_secret_dump(self):
        result = self.bash("CURRENT=immich; false; printf 'should never happen'")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Stopped during immich', result.stderr)
        self.assertNotIn('should never happen', result.stdout)

    def test_unhealthy_or_missing_containers_fail(self):
        document = {'services': {'app': {}, 'db': {}}}
        config.health(document, json.dumps([{'Service': 'app', 'State': 'running', 'Health': ''},
                                           {'Service': 'db', 'State': 'running', 'Health': 'healthy'}]))
        for records in [[], [{'Service': 'app', 'State': 'exited'}], [{'Service': 'db', 'State': 'running', 'Health': 'unhealthy'}]]:
            with self.assertRaises(ValueError):
                config.health(document, json.dumps(records))

    def test_existing_component_can_be_skipped_without_changes(self):
        base = self.root / 'base'
        (base / 'alpine/zipline').mkdir(parents=True)
        environment = {**os.environ, 'TEST_BASE': str(base)}
        result = self.bash('BASE=$TEST_BASE; TARGET_OS=alpine; deploy_component zipline; printf "%s" "${RESULTS[*]}"',
                           '1\n', environment)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('zipline: skipped', result.stdout)
        self.assertEqual(list((base / 'alpine/zipline').iterdir()), [])
        self.assertFalse(list(base.glob('.staging.*')))

    def test_validation_failure_never_installs_or_activates(self):
        environment = {**os.environ, 'TEST_BASE': str(self.root)}
        result = self.bash('''BASE=$TEST_BASE; TARGET_OS=alpine
configure() { :; }
render() { :; }
confirm() { return 0; }
validate() { return 42; }
activate() { printf 'unexpected activation'; }
deploy_component zipline
''', environment=environment)
        self.assertEqual(result.returncode, 42)
        self.assertNotIn('unexpected activation', result.stdout)
        self.assertFalse((self.root / 'alpine/zipline').exists())
        self.assertFalse(list(self.root.glob('.staging.*')))

    def test_network_discovery_failure_is_not_ignored(self):
        environment = {**os.environ, 'TEST_STAGE': str(self.stage)}
        result = self.bash('STAGE=$TEST_STAGE; docker() { printf "unexpected Docker call"; }; networks', environment=environment)
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn('unexpected Docker call', result.stdout)

    def test_service_commands_do_not_inherit_installer_lock(self):
        environment = {**os.environ, 'TEST_LOCK': str(self.root / 'lock')}
        result = self.bash('exec 9> "$TEST_LOCK"; quiet bash -c \'[[ ! -e /proc/self/fd/9 ]]\'; : >&9', environment=environment)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_alpine_service_dispatch(self):
        result = self.bash('TARGET_OS=alpine; quiet() { printf "%s\\n" "$*"; }; enable_service docker')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), ['rc-update add docker default', 'rc-service docker start', 'rc-service docker status'])

    def test_debian_package_startup_is_blocked_and_policy_cleaned_after_failure(self):
        policy = self.root / 'policy-rc.d'
        environment = {**os.environ, 'TEST_POLICY': str(policy)}
        body = '''POLICY_FILE=$TEST_POLICY
apt-get() {
    if [[ $1 == update ]]; then return; fi
    [[ -x $POLICY_FILE ]] || return 99
    local status=0
    "$POLICY_FILE" caddy start || status=$?
    [[ $status == 101 ]] || return 98
    printf 'startup blocked'
    return 42
}
install_debian_packages caddy
'''
        result = self.bash(body, environment=environment)
        self.assertEqual(result.returncode, 42, result.stderr)
        self.assertIn('startup blocked', result.stdout)
        self.assertFalse(policy.exists())
        policy.write_text('custom policy')
        result = self.bash('POLICY_FILE=$TEST_POLICY; install_debian_packages caddy', environment=environment)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(policy.read_text(), 'custom policy')

    def test_secret_prompt_is_hidden_and_existing_secret_is_kept(self):
        path = self.stage / 'settings.json'
        value = 'NotARealPassword123!$`literal`'
        master, slave = pty.openpty()
        process = subprocess.Popen(['bash', '-c', 'source "$1"; trap - EXIT; STAGE=$2; setting db_password "Database password" password "" true',
                                    'test', str(REPO / 'setup.sh'), str(self.stage)],
                                   stdin=slave, stdout=slave, stderr=slave, close_fds=True)
        os.close(slave)
        output = b''
        try:
            while b'(hidden):' not in output:
                self.assertTrue(select.select([master], [], [], 5)[0], 'No secret prompt')
                output += os.read(master, 4096)
            os.write(master, value.encode() + b'\n')
            process.wait(timeout=5)
            while select.select([master], [], [], 0.1)[0]:
                try:
                    output += os.read(master, 4096)
                except OSError:
                    break
            self.assertEqual(process.returncode, 0, output)
            self.assertNotIn(value.encode(), output)
            self.assertEqual(config.read_settings(path)['db_password'], value)
        finally:
            os.close(master)
            if process.poll() is None:
                process.kill()
                process.wait()
        environment = {**os.environ, 'TEST_STAGE': str(self.stage)}
        result = self.bash('trap - EXIT; STAGE=$TEST_STAGE; setting db_password "Database password" password "" true', environment=environment)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('keeping it', result.stdout)
        self.assertNotIn(value, result.stdout + result.stderr)

    @unittest.skipUnless(shutil.which('bun'), 'Bun unavailable')
    def test_website_runner_preserves_literal_secret_and_trust_settings(self):
        checkout = self.root / 'website checkout'
        checkout.mkdir()
        (checkout / 'package.json').write_text('{}')
        (checkout / 'server.js').write_text('console.log(JSON.stringify({token: process.env.FILES_UPLOAD_TOKEN, proxy: process.env.TRUSTED_PROXY_IPS, port: process.env.PORT}))')
        # The fixture executable must be a regular file, just like the installer's Bun prerequisite.
        bun = Path(shutil.which('bun')).resolve()
        settings = {'checkout': str(checkout), 'bun': str(bun), 'bind_ip': '172.17.0.1', 'proxy_ip': '172.18.0.4',
                    'upload_token': "AReallyLongToken'$HOME`literal`$(id)\\#="}
        config.render_website(self.stage, settings, Path('/opt/server-confs/alpine/website'))
        result = subprocess.run(['python3', str(self.stage / 'website-run.py')], capture_output=True, text=True, check=True)
        values = json.loads(result.stdout)
        self.assertEqual(values, {'token': settings['upload_token'], 'proxy': '172.18.0.4', 'port': '3001'})
        self.assertNotIn(settings['upload_token'], (self.stage / 'moxiuweb').read_text())
        (checkout / '.env').write_text('FILES_UPLOAD_TOKEN=conflict')
        result = subprocess.run(['python3', str(self.stage / 'website-run.py')], capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn(settings['upload_token'], result.stderr)


@unittest.skipUnless(shutil.which('docker') and subprocess.run(['docker', 'compose', 'version'], stdout=subprocess.DEVNULL,
                                                            stderr=subprocess.DEVNULL).returncode == 0, 'Compose CLI unavailable')
class ComposeTests(unittest.TestCase):
    setUp = InstallerTests.setUp
    tearDown = InstallerTests.tearDown

    def render_component(self, component):
        host = 'debian' if component in ('gatus', 'edge') else 'alpine'
        actual = 'caddy' if component == 'edge' else component
        self.stage = self.root / component
        self.stage.mkdir(mode=0o700)
        settings = {'domain': 'example.org', 'edge_ip': '10.6.0.1', 'alpine_ip': '10.6.0.2', 'bind_ip': '127.0.0.1',
                    'routes': 'website,immich,zitadel,zipline', 'website_ip': '172.17.0.1',
                    'crowdsec_key': 'AbCd0123' * 8, 'db_password': "Long'\"Dollar$`quote`\\#=Password!",
                    'core_secret': 'ZiplineSecureToken' * 3, 'masterkey': 'aB2!' * 8,
                    'admin_password': 'AdminSecure123!Password', 'admin_user': 'moxiu', 'admin_email': 'me@example.org',
                    'admin_token': 'VaultSecureToken' * 3, 'version': 'release',
                    'uploads': str(self.root / 'uploads'), 'database': str(self.root / 'database')}
        for directory in ('uploads', 'database'):
            (self.root / directory).mkdir(exist_ok=True)
        config.write_json(self.stage / 'settings.json', settings)
        if component != 'edge':
            source = REPO / host / {'immich': 'immich-app', 'vaultwarden': 'vw'}.get(actual, actual) / 'docker-compose.yml'
            result = subprocess.run(['docker', 'compose', '--env-file', '/dev/null', '-f', str(source), 'config',
                                     '--no-interpolate', '--no-env-resolution', '--no-path-resolution', '--format', 'json'],
                                    text=True, capture_output=True, check=True)
            config.write_private(self.stage / 'source.json', result.stdout)
        config.render(REPO, host, actual, self.stage)
        return settings

    def test_all_generated_compose_configs_and_raw_secret_values(self):
        for component in ('caddy', 'immich', 'zitadel', 'zipline', 'vaultwarden', 'gatus'):
            with self.subTest(component=component):
                settings = self.render_component(component)
                result = subprocess.run(['docker', 'compose', '--env-file', '/dev/null', '-f', str(self.stage / 'compose.json'),
                                         'config', '--format', 'json'], text=True, capture_output=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                document = json.loads(result.stdout)
                self.assertNotIn('xxxxxxxxxxxxxxxx', result.stdout)
                compose_text = (self.stage / 'compose.json').read_text()
                self.assertNotIn(settings['db_password'], compose_text)
                for service in document['services'].values():
                    for port in service.get('ports', []):
                        self.assertEqual(port['host_ip'], '127.0.0.1')
                if component == 'zitadel':
                    api = document['services']['zitadel-api']
                    self.assertEqual(api['command'], ['start-from-init', '--masterkeyFromEnv'])
                    self.assertNotIn(settings['masterkey'], ' '.join(api['command']))
                    self.assertEqual(api['environment']['ZITADEL_MASTERKEY'], settings['masterkey'])
                    self.assertEqual(document['services']['postgres']['environment']['POSTGRES_PASSWORD'], settings['db_password'].replace('$', '$$'))
                    self.assertNotIn('otel-collector', document['services'])
                if component == 'zipline':
                    self.assertIn(config.quote(settings['db_password'], safe=''), document['services']['zipline']['environment']['DATABASE_URL'])
                if component == 'caddy':
                    self.assertEqual(document['services']['crowdsec']['environment']['BOUNCER_KEY_moxiu'], settings['crowdsec_key'])
                    self.assertIn('crowdsec_config', document['volumes'])

    def test_legacy_http_and_exact_proxy_trust_preserved(self):
        self.render_component('edge')
        text = (self.stage / 'Caddyfile').read_text()
        self.assertIn('Windows NT 5[.][12]', text)
        self.assertIn('respond "Owner actions require HTTPS!" 403', text)
        self.assertIn('10.6.0.2:80', text)
        self.assertIn('default_bind 127.0.0.1', text)
        self.render_component('caddy')
        text = (self.stage / 'Caddyfile').read_text()
        self.assertIn('remote_ip 10.6.0.1', text)
        self.assertIn('trusted_proxies 10.6.0.1/32', text)
        self.assertIn('not query view=1', text)
        self.assertIn('not query sha256=1', text)
        self.assertIn('respond @insecureOwner "Owner actions require HTTPS" 403', text)
        self.assertNotIn('COPY Caddyfile', (self.stage / 'Dockerfile').read_text())

    def test_partial_caddy_requires_only_selected_networks(self):
        self.render_component('caddy')
        settings = config.read_settings(self.stage / 'settings.json')
        settings['routes'] = 'website'
        config.write_json(self.stage / 'settings.json', settings)
        config.render(REPO, 'alpine', 'caddy', self.stage)
        document = json.loads((self.stage / 'compose.json').read_text())
        self.assertEqual(set(document['networks']), {'proxy'})
        self.assertNotIn('photos.example.org', (self.stage / 'Caddyfile').read_text())


if __name__ == '__main__':
    unittest.main()
