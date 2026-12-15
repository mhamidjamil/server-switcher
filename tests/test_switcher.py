import copy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import origin
import switcher


class DNS:
    def __init__(self, record):
        self.entry = record
        self.changes = []

    def record(self, name):
        return copy.deepcopy(self.entry)

    def write(self, original, body):
        if self.entry != original:
            raise AssertionError('DNS was written against stale data')
        self.changes.append(body['content'])
        self.entry = {**body, 'id': original['id'], 'modified_on': len(self.changes)}
        return self.record(body['name'])


class SwitchTests(unittest.TestCase):
    def setUp(self):
        self.contabo = switcher.Origin('CONTABO', 'Contabo', {'CONTABO_TUNNEL_ID': 'contabo'})
        self.lahore = switcher.Origin('LAHORE', 'Lahore', {'LAHORE_TUNNEL_ID': 'lahore'})
        self.origins = [self.contabo, self.lahore]
        self.initial = {'name': 'innovorix.com', 'id': 'record', 'type': 'CNAME', 'proxied': True,
                        'ttl': 1, 'content': 'contabo.cfargotunnel.com', 'modified_on': 0}

    def test_same_origin_skips(self):
        cf = DNS(self.initial)
        switcher.switch(cf, self.origins, self.contabo, ['innovorix.com'], prepared=True)
        self.assertEqual(cf.changes, [])

    def simulate(self, health):
        cf = DNS(self.initial)
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(switcher, 'ROOT', Path(directory)), \
                 patch.object(switcher, 'validate_destination'), \
                 patch.object(switcher, 'await_health', side_effect=health), \
                 patch('builtins.input', return_value='SWITCH'):
                if isinstance(health[-1], Exception):
                    with self.assertRaisesRegex(RuntimeError, 'failed public check'):
                        switcher.switch(cf, self.origins, self.lahore, ['innovorix.com'], prepared=True)
                else:
                    switcher.switch(cf, self.origins, self.lahore, ['innovorix.com'], prepared=True)
            self.assertEqual(len(list(Path(directory).glob('backups/old_*/dns-before.json'))), 1)
        return cf.changes

    def test_prepared_cutover_updates_root(self):
        self.assertEqual(self.simulate(['0.5.44', '0.5.44']), ['lahore.cfargotunnel.com'])

    def test_public_failure_restores_previous_record(self):
        self.assertEqual(self.simulate(['0.5.44', RuntimeError('failed public check')]),
                         ['lahore.cfargotunnel.com', 'contabo.cfargotunnel.com'])

    def test_origin_updates_only_selected_settings(self):
        current = 'DATABASE_URL=old\nEXISTING="a setting"\nREDIS_PORT=6379\n'
        updated = origin.replace_env(current, {'DATABASE_URL': 'new', 'REDIS_PORT': '56380'})
        self.assertEqual(updated, 'DATABASE_URL="new"\nEXISTING="a setting"\nREDIS_PORT="56380"\n')


if __name__ == '__main__':
    unittest.main()
