"""Origin operations. Invoke from switcher.py under the app's PM2 user."""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import unquote, urlsplit, urlunsplit


def settings(path):
    values = {}
    for line in path.read_text().splitlines():
        key, separator, value = line.strip().partition('=')
        if separator and key and not key.startswith('#'):
            values[key] = value.strip().strip('"\'')
    return values


def note(message):
    print(message, file=sys.stderr, flush=True)


def command(args, *, show=False, **kwargs):
    result = subprocess.run(args, stdout=None if show else subprocess.PIPE, check=True, **kwargs)
    return result.stdout.decode().strip() if not show else None


def atomic(path, contents):
    fd, temporary = tempfile.mkstemp(prefix='.switch-', dir=path.parent)
    with os.fdopen(fd, 'w') as output:
        output.write(contents)
    os.replace(temporary, path)


def replace_env(contents, updates):
    for key, value in updates.items():
        pattern = rf'^{key}\s*=.*$'
        matches = re.findall(pattern, contents, flags=re.M)
        if len(matches) > 1:
            raise RuntimeError(f'Duplicate application setting: {key}')
        line = f'{key}={json.dumps(value)}'
        if matches:
            contents = re.sub(pattern, lambda _: line, contents, flags=re.M)
        else:
            contents = contents.rstrip() + '\n' + line + '\n'
    return contents


class Origin:
    def __init__(self, config):
        self.app = Path(config['APP_DIR']).expanduser().resolve()
        self.envfile = self.app / '.env'
        self.app_env = settings(self.envfile)
        self.database = urlsplit(self.app_env['DATABASE_URL'])
        if self.database.scheme not in {'postgresql', 'postgres'} or not self.database.hostname:
            raise RuntimeError('The application must have a PostgreSQL DATABASE_URL')
        self.state = Path(config.get('ORIGIN_STATE_DIR') or self.app / '.switch-state').expanduser()
        self.state.mkdir(parents=True, mode=0o700, exist_ok=True)
        self.pm2 = config.get('PM2_BIN') or 'pm2'
        self.names = [config['WEB_NAME'], config['WORKER_NAME']]
        if any(not name for name in self.names) or len(set(self.names)) != 2:
            raise RuntimeError('Set distinct web and worker PM2 names')
        self.pg_container = config.get('PG_DOCKER')
        self.redis_image = config.get('REDIS_IMAGE') or 'redis:alpine'

    def statuses(self):
        apps = json.loads(command([self.pm2, 'jlist']))
        selected = [app for app in apps if app['name'] in self.names]
        if len(selected) != 2:
            raise RuntimeError('Expected exactly one PM2 web process and one worker process')
        connection_keys = {'DATABASE_URL', 'REDIS_HOST', 'REDIS_PORT', 'REDIS_PASSWORD'}
        for app in selected:
            env = app['pm2_env']
            if connection_keys.intersection(env) or connection_keys.intersection(env.get('env', {})):
                raise RuntimeError('Move database and Redis settings from PM2 into the application .env')
        active = {app['name']: app['pm2_env']['status'] for app in selected}
        if set(active) != set(self.names) or any(s not in {'online', 'stopped'} for s in active.values()):
            raise RuntimeError('Expected distinct PM2 web and worker entries in online or stopped state')
        return active

    def pm2_action(self, verb, names):
        if names:
            command([self.pm2, verb, *names], show=True)

    def pg_env(self, database=None):
        url = self.database
        return {**os.environ, 'PGHOST': url.hostname, 'PGPORT': str(url.port or 5432),
                'PGUSER': unquote(url.username or ''), 'PGPASSWORD': unquote(url.password or ''),
                'PGDATABASE': database or unquote(url.path.lstrip('/')), 'PGCONNECT_TIMEOUT': '8'}

    def admin(self):
        psql = ['psql', '-Xq', '-U', 'postgres', '-d', 'postgres', '-v', 'ON_ERROR_STOP=1']
        if self.pg_container:
            return ['docker', 'exec', '-i', self.pg_container, *psql]
        elevate = ['runuser', '-u', 'postgres', '--'] if os.geteuid() == 0 else ['sudo', '-n', '-u', 'postgres']
        return [*elevate, *psql, '-p', str(self.database.port or 5432)]

    def release(self):
        if not (self.app / '.next' / 'BUILD_ID').is_file():
            raise RuntimeError('The origin has no completed production build')
        release = json.loads((self.app / 'public' / 'version.json').read_text())
        print(json.dumps({key: release[key] for key in ('version', 'commit')}))

    def preflight(self, target=False):
        current = self.statuses()
        required = ['pg_dump', 'psql', 'pg_restore'] if target else ['pg_dump']
        if any(shutil.which(program) is None for program in required):
            raise RuntimeError('Install the PostgreSQL client tools for this origin')
        if target:
            command(self.admin(), input=b'SELECT 1;\n')
            command(['docker', 'info', '--format', '{{.ServerVersion}}'])
            command(['docker', 'image', 'inspect', self.redis_image, '--format', '{{.Id}}'])
        elif any(status != 'online' for status in current.values()):
            raise RuntimeError('Both source PM2 processes must be online before a live copy')

    def queue_check(self):
        host = self.app_env.get('REDIS_HOST') or '127.0.0.1'
        port = self.app_env.get('REDIS_PORT') or '6379'
        password = self.app_env.get('REDIS_PASSWORD')
        env = dict(os.environ)
        env.pop('REDISCLI_AUTH', None)
        if password:
            env['REDISCLI_AUTH'] = password
        if shutil.which('redis-cli'):
            cli = ['redis-cli']
        else:
            cli = ['docker', 'run', '--rm', '--network', 'host']
            if password:
                cli += ['--env', 'REDISCLI_AUTH']
            cli += [self.redis_image, 'redis-cli']
        cli += ['--raw', '-h', host, '-p', port]
        if command([*cli, 'PING'], env=env) != 'PONG':
            raise RuntimeError('Source Redis is unreachable')
        # A fresh target Redis cannot replay source jobs. Refuse to strand jobs
        # already queued. BullMQ repeat schedules are installed by the worker.
        scan = command([*cli, '--scan', '--pattern', 'bull:*'], env=env).splitlines()
        pending = {'wait': 'LLEN', 'active': 'LLEN', 'paused': 'LLEN',
                   'prioritized': 'ZCARD', 'waiting-children': 'ZCARD'}
        for key in scan:
            parts = key.split(':')
            if len(parts) != 3:
                continue
            suffix = parts[2]
            if suffix in pending and int(command([*cli, pending[suffix], key], env=env)):
                raise RuntimeError(f'Pending jobs on source queue {parts[1]}. Drain it first.')
            if suffix == 'delayed':
                jobs = command([*cli, 'ZRANGE', key, '0', '-1'], env=env).splitlines()
                if any(not job.startswith('repeat:') for job in jobs):
                    raise RuntimeError(f'Pending delayed jobs on source queue {parts[1]}. Drain it first.')

    def pause(self):
        self.preflight()
        self.pm2_action('stop', self.names)
        self.queue_check()
        command([self.pm2, 'save'], show=True)

    def resume(self):
        self.pm2_action('restart', self.names)
        command([self.pm2, 'save'], show=True)

    def backup(self):
        if any(status != 'stopped' for status in self.statuses().values()):
            raise RuntimeError('The source must be paused before exporting its database')
        command(['pg_dump', '--no-password', '--format=custom', '--no-owner', '--no-acl'],
                env=self.pg_env(), show=True)

    def stage(self, stamp):
        self.preflight(target=True)
        state = self.state / stamp
        state.mkdir(mode=0o700)
        owner = unquote(self.database.username or '')
        if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', owner):
            raise RuntimeError('Use a PostgreSQL role with a simple identifier')
        database = 'innovorix_' + stamp.removeprefix('old_').lower().replace('-', '_')
        command(self.admin(), input=f'CREATE DATABASE "{database}" OWNER "{owner}";\n'.encode())
        note(f'Restoring archive to {database}')
        command(['pg_restore', '--dbname', database, '--exit-on-error', '--single-transaction',
                 '--no-owner', '--no-privileges', '--no-password'], env=self.pg_env(database), show=True)
        counts = command(['psql', '-XAt', '-v', 'ON_ERROR_STOP=1', '-c',
                          'SELECT (SELECT count(*) FROM schools), (SELECT count(*) FROM users)'],
                         env=self.pg_env(database))
        note(f'Restored institute and user counts: {counts}')
        redis = 'innovorix-switch-' + database.removeprefix('innovorix_')
        command(['docker', 'run', '-d', '--name', redis, '--restart', 'unless-stopped',
                 '-p', '127.0.0.1::6379', '--mount', f'type=volume,source={redis},target=/data',
                 self.redis_image, 'redis-server', '--appendonly', 'yes'])
        port = command(['docker', 'port', redis, '6379/tcp']).rsplit(':', 1)[1]
        address = urlunsplit(self.database._replace(path=f'/{database}'))
        (state / 'candidate.json').write_text(json.dumps({
            'DATABASE_URL': address, 'REDIS_HOST': '127.0.0.1', 'REDIS_PORT': port, 'REDIS_PASSWORD': ''}))

    def activate(self, stamp):
        state = self.state / stamp
        update = json.loads((state / 'candidate.json').read_text())
        prior = self.envfile.read_text()
        replacement = replace_env(prior, update)
        (state / 'previous.env').write_text(prior)
        (state / 'previous-status.json').write_text(json.dumps(self.statuses()))
        self.pm2_action('stop', self.names)
        atomic(self.envfile, replacement)
        self.resume()

    def rollback(self, stamp):
        state = self.state / stamp
        previous = state / 'previous.env'
        if not previous.exists():
            return
        self.pm2_action('stop', self.names)
        atomic(self.envfile, previous.read_text())
        statuses = json.loads((state / 'previous-status.json').read_text())
        self.pm2_action('restart', [name for name in self.names if statuses[name] == 'online'])
        command([self.pm2, 'save'], show=True)
        note('Restored previous app settings. Both databases were retained.')


def main():
    os.umask(0o077)
    path, action, *args = sys.argv[1:]
    origin = Origin(settings(Path(path).expanduser()))
    if args and (len(args) != 1 or not re.fullmatch(r'old_\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}_\d{6}Z', args[0])):
        raise RuntimeError('Invalid switch identifier')
    actions = {'preflight': origin.preflight, 'preflight-target': lambda: origin.preflight(target=True),
               'release': origin.release, 'pause': origin.pause, 'resume': origin.resume,
               'backup': origin.backup, 'stage': origin.stage, 'activate': origin.activate,
               'rollback': origin.rollback}
    actions[action](*args)


if __name__ == '__main__':
    try:
        main()
    except subprocess.CalledProcessError as error:
        note(f'Origin command failed with exit {error.returncode}: {Path(error.cmd[0]).name}')
        sys.exit(1)
    except (OSError, RuntimeError, ValueError, KeyError, IndexError) as error:
        note(f'Origin operation stopped: {error}')
        sys.exit(1)
