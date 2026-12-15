#!/usr/bin/env python3
"""Move an Innovorix hostname between prepared Cloudflare Tunnel origins."""

import argparse
import base64
import fcntl
import getpass
import hashlib
import json
import os
import shlex
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
TOKEN_LINK = 'https://dash.cloudflare.com/profile/api-tokens'
WEB_RECORDS = {'A', 'AAAA', 'CNAME'}
PUBLIC_HEALTH_ATTEMPTS = 60


def settings(file):
    values = {}
    for line in Path(file).read_text().splitlines():
        key, separator, value = line.strip().partition('=')
        if separator and key and not key.startswith('#'):
            values[key] = value.strip().strip('"\'')
    return values


def log(message):
    print(f'[{datetime.now():%H:%M:%S}] {message}', flush=True)


def private_json(file, data):
    with file.open('x') as handle:
        json.dump(data, handle, indent=2)
        handle.write('\n')


class Cloudflare:
    def __init__(self, token, domain):
        self.token = token
        zones = self.request('GET', '/zones', query={'name': domain})
        if len(zones) != 1:
            raise RuntimeError(f'The Cloudflare credential cannot see the {domain} zone')
        self.zone = zones[0]['id']
        self.account = zones[0]['account']['id']

    def request(self, method, endpoint, payload=None, query=None):
        url = 'https://api.cloudflare.com/client/v4' + endpoint
        if query:
            url += '?' + urllib.parse.urlencode(query)
        request = urllib.request.Request(
            url, method=method, headers={'Authorization': f'Bearer {self.token}',
                                         'Content-Type': 'application/json'},
            data=json.dumps(payload).encode() if payload is not None else None)
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                body = json.load(response)
        except urllib.error.HTTPError as error:
            body = json.load(error)
        if not body.get('success'):
            reason = ', '.join(f'{error.get("code")}: {error.get("message")}'
                               for error in body.get('errors', []))
            raise RuntimeError(f'Cloudflare {method} failed ({reason or "unknown error"})')
        return body['result']

    def record(self, hostname):
        rows = self.request('GET', f'/zones/{self.zone}/dns_records', query={'name': hostname})
        web = [row for row in rows if row['type'] in WEB_RECORDS]
        if len(web) != 1:
            raise RuntimeError(f'Expected one web DNS record for {hostname}, found {len(web)}')
        return web[0]

    def routes(self, tunnel):
        path = f'/accounts/{self.account}/cfd_tunnel/{tunnel}/configurations'
        return self.request('GET', path)['config']['ingress']

    def write(self, original, desired):
        latest = self.record(original['name'])
        keys = ('id', 'type', 'content', 'proxied', 'modified_on')
        if any(latest.get(key) != original.get(key) for key in keys):
            raise RuntimeError(f'{original["name"]} changed during the operation')
        endpoint = f'/zones/{self.zone}/dns_records/{original["id"]}'
        return self.request('PUT', endpoint, desired)


def tunnel_address(tunnel):
    return f'{tunnel}.cfargotunnel.com'


def dns_target(record):
    return record['content'].lower().rstrip('.')


def record_body(record):
    keys = ('type', 'name', 'content', 'ttl', 'proxied', 'comment', 'tags', 'settings')
    return {key: record[key] for key in keys if key in record and record[key] is not None}


def health(base):
    request = urllib.request.Request(
        base.rstrip('/') + f'/api/health?switch-check={time.time_ns()}',
        headers={'Cache-Control': 'no-cache', 'User-Agent': 'Innovorix-Server-Switcher/1'})
    with urllib.request.urlopen(request, timeout=18) as response:
        if urllib.parse.urlsplit(response.geturl()).hostname != urllib.parse.urlsplit(base).hostname:
            raise RuntimeError('Health request redirected to a different host')
        value = json.load(response)
    if value.get('status') != 'healthy' or not value.get('version'):
        raise RuntimeError(f'{base} returned health status {value.get("status")}')
    return value['version']


def await_health(base, expected=None, attempts=8):
    for attempt in range(1, attempts + 1):
        try:
            version = health(base)
            if expected and version != expected:
                raise RuntimeError(f'Expected {expected}, got {version}')
            log(f'{base} is healthy on release {version}')
            return version
        except (OSError, ValueError, RuntimeError) as error:
            log(f'Health check {attempt}/{attempts} for {base} failed: {error}')
            if attempt < attempts:
                time.sleep(3)
    raise RuntimeError(f'{base} did not become healthy')


class Origin:
    def __init__(self, prefix, name, config):
        self.name = name
        self.tunnel = config.get(f'{prefix}_TUNNEL_ID', '').strip()
        self.preview = config.get(f'{prefix}_PREVIEW_URL', '').rstrip('/')
        self.ssh = config.get(f'{prefix}_SSH', '')
        self.origin_config = config.get(f'{prefix}_ORIGIN_CONFIG', '')

    def run(self, action, *arguments, stdin=None, stdout=None):
        if not self.ssh or not self.origin_config:
            raise RuntimeError(f'{self.name} needs an origin configuration and SSH access')
        # Keep standard input available for the restore archive.
        program = (ROOT / 'origin.py').read_text()
        command = ['python3', '-c', program, self.origin_config, action, *arguments]
        if self.ssh != 'local':
            command = ['ssh', '-oBatchMode=yes', '-oConnectTimeout=8', '--', self.ssh,
                       shlex.join(command)]
        result = subprocess.run(command, stdin=stdin, stdout=stdout, check=False)
        if result.returncode:
            raise RuntimeError(f'{self.name}: {action} failed (exit {result.returncode})')
        return result.stdout


def validate_destination(cf, destination, names):
    if not destination.tunnel or not destination.preview:
        raise RuntimeError(f'Configure the {destination.name} tunnel ID and preview URL first')
    preview = urllib.parse.urlsplit(destination.preview)
    if preview.scheme != 'https' or not preview.hostname or preview.path or preview.query:
        raise RuntimeError('The preview must be an HTTPS hostname without a path')
    expected_target = tunnel_address(destination.tunnel)
    preview_dns = cf.record(preview.hostname)
    if dns_target(preview_dns) != expected_target or not preview_dns.get('proxied'):
        raise RuntimeError(f'{destination.preview} is not proxied through the selected tunnel')
    routes = {route.get('hostname'): route.get('service') for route in cf.routes(destination.tunnel)}
    origin = routes.get(preview.hostname)
    if not origin or any(routes.get(name) != origin for name in names):
        raise RuntimeError('The destination tunnel needs exact published routes for the preview '
                           'and production hostnames, all pointing to the same origin service')


def switch(cf, origins, destination, names, prepared):
    records = [cf.record(name) for name in names]
    expected = tunnel_address(destination.tunnel)
    if destination.tunnel and all(dns_target(row) == expected and row.get('proxied') for row in records):
        log(f'{names[0]} already routes to {destination.name}. No changes made.')
        return
    validate_destination(cf, destination, names)
    source = next((host for host in origins if host.tunnel and
                   dns_target(records[0]) == tunnel_address(host.tunnel)), None)
    if prepared:
        version = await_health(destination.preview, attempts=3)
    else:
        if not source or source is destination:
            raise RuntimeError('Cannot identify a distinct source. Use prepared cutover only '
                               'after verifying the destination contains the approved backup.')
        source_release = json.loads(source.run('release', stdout=subprocess.PIPE))
        target_release = json.loads(destination.run('release', stdout=subprocess.PIPE))
        version = await_health(f'https://{names[0]}', attempts=2)
        if version != source_release['version'] or source_release != target_release:
            raise RuntimeError('Both origins must run the same build before copying data')
        source.run('preflight')
        destination.run('preflight-target')
    mode = 'use the approved backup already running there' if prepared else 'pause writes and copy the live database'
    print(f'Switch {", ".join(names)} to {destination.name} and {mode}.')
    if input('Type SWITCH to continue: ').strip() != 'SWITCH':
        log('Switch cancelled')
        return
    stamp = datetime.now(timezone.utc).strftime('old_%Y-%m-%d_%H-%M-%S_%fZ')
    backup = ROOT / 'backups' / stamp
    backup.mkdir(parents=True, mode=0o700)
    private_json(backup / 'dns-before.json', records)
    paused = activated = False
    changed = []
    try:
        if not prepared:
            paused = True
            log(f'Pausing web and worker on {source.name}')
            source.run('pause')
            log(f'Backing up PostgreSQL on {source.name}')
            with (backup / 'database.dump').open('xb') as dump:
                source.run('backup', stdout=dump)
            digest = hashlib.sha256()
            with (backup / 'database.dump').open('rb') as archive:
                for block in iter(lambda: archive.read(1024 * 1024), b''):
                    digest.update(block)
            (backup / 'database.sha256').write_text(f'{digest.hexdigest()}  database.dump\n')
            log(f'Restoring into a new database on {destination.name}')
            with (backup / 'database.dump').open('rb') as dump:
                destination.run('stage', stamp, stdin=dump)
            activated = True
            destination.run('activate', stamp)
            await_health(destination.preview, version)
        for row in records:
            body = record_body(row)
            body.pop('settings', None)
            body.update(type='CNAME', content=expected, proxied=True, ttl=1)
            log(f'Routing {row["name"]} to {destination.name}')
            changed.append(row)
            cf.write(row, body)
        for name in names:
            await_health(f'https://{name}', version, attempts=PUBLIC_HEALTH_ATTEMPTS)
            if dns_target(cf.record(name)) != expected:
                raise RuntimeError(f'{name} DNS no longer points to the selected tunnel')
        log(f'Cutover complete. Rollback files: {backup}')
        if paused:
            log(f'{source.name} stays paused after a live copy to prevent two writable databases')
    except (Exception, KeyboardInterrupt):
        log('Cutover interrupted. Restoring the previous configuration.')
        rollback_errors = []
        for original in reversed(changed):
            try:
                current = cf.record(original['name'])
                if record_body(current) == record_body(original):
                    continue
                if current['id'] != original['id'] or dns_target(current) != expected:
                    raise RuntimeError(f'{original["name"]} changed independently')
                cf.write(current, record_body(original))
                log(f'Restored DNS for {original["name"]}')
            except (RuntimeError, OSError) as error:
                rollback_errors.append(str(error))
        if activated and not rollback_errors:
            try:
                destination.run('rollback', stamp)
            except RuntimeError as error:
                rollback_errors.append(str(error))
        if paused and not rollback_errors:
            try:
                source.run('resume')
            except RuntimeError as error:
                rollback_errors.append(str(error))
        if rollback_errors:
            log('Manual recovery required: ' + '; '.join(rollback_errors))
        log(f'Recovery files: {backup}')
        raise


def credential(config):
    token = os.getenv('CF_API_TOKEN') or config.get('CF_API_TOKEN')
    if not token and config.get('CF_CERT_PATH'):
        path = Path(config['CF_CERT_PATH']).expanduser()
        if path.is_file():
            certificate = path.read_text()
            body = ''.join(line for line in certificate.splitlines() if not line.startswith('---'))
            token = json.loads(base64.b64decode(body))['apiToken']
    return token


def authorize(config, path, domain, force=False):
    token = None if force else credential(config)
    if token:
        return Cloudflare(token, domain)
    print(f'Create a scoped Cloudflare token at {TOKEN_LINK}')
    if not sys.stdin.isatty():
        raise RuntimeError('Cloudflare authorization required. Set CF_API_TOKEN or CF_CERT_PATH in .env')
    token = getpass.getpass('Cloudflare token (press Enter to quit): ').strip()
    if not token:
        raise RuntimeError('Cloudflare authorization pending')
    cf = Cloudflare(token, domain)
    with path.open('a') as handle:
        handle.write(f'\nCF_API_TOKEN={token}\n')
    path.chmod(0o600)
    return cf


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, default=ROOT / '.env')
    parser.add_argument('--authorize', action='store_true', help='Replace the saved Cloudflare token')
    parser.add_argument('--prepared', action='store_true',
                        help='Route to an already restored and approved target without copying the source')
    args = parser.parse_args()
    os.umask(0o077)
    config = settings(args.config)
    domain = config.get('DOMAIN', 'innovorix.com')
    names = [domain, f'www.{domain}'] if config.get('SWITCH_WWW') == 'true' else [domain]
    origins = [Origin('CONTABO', 'Contabo', config), Origin('LAHORE', 'Lahore', config)]
    try:
        cf = authorize(config, args.config, domain, args.authorize)
    except (RuntimeError, OSError, ValueError) as error:
        raise RuntimeError(f'{error}. Check account and zone access at {TOKEN_LINK} or run --authorize') from None
    (ROOT / 'backups').mkdir(mode=0o700, exist_ok=True)
    with (ROOT / 'backups' / '.switch.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        while True:
            current = cf.record(domain)
            name = next((host.name for host in origins if host.tunnel and
                         dns_target(current) == tunnel_address(host.tunnel)), 'unmapped record')
            print(f'\n{domain} currently routes to {name}.')
            print('1. Switch to Contabo\n2. Switch to Lahore\n3. Health status\n0. Exit')
            choice = input('Choose an operation: ').strip()
            if choice == '0':
                return
            try:
                if choice == '3':
                    await_health(f'https://{domain}', attempts=1)
                elif choice in {'1', '2'}:
                    switch(cf, origins, origins[int(choice) - 1], names, args.prepared)
                else:
                    print('Choose 0, 1, 2 or 3.')
            except (RuntimeError, OSError, ValueError) as error:
                log(f'Operation stopped: {error}')


if __name__ == '__main__':
    try:
        main()
    except (RuntimeError, OSError, ValueError, EOFError, KeyboardInterrupt) as error:
        log(f'Stopped: {error or "cancelled"}')
        sys.exit(1)
