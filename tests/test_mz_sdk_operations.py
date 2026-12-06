from copy import deepcopy
from hashlib import sha256
import subprocess
import sys
import json
from pathlib import Path
import tempfile
import unittest
from zipfile import ZipFile

import game_l10n
from game_l10n.release_checkpoint import CHECKPOINT_NAME
from game_l10n.sdk_operations import bind_operation, invoke_operation, operation_metadata, seal_operation
from game_l10n.steam import MANIFEST_NAME
from game_l10n.workspace import initialize_workspace, record_sdk_activation, record_sdk_selection
from tests.test_sdk_operations import RUNNER


class MzSdkOperationTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        root = Path(self.directory.name).resolve()
        self.work, self.sdk, self.game = root / 'work', root / 'sdk', root / 'game'
        self.sdk.mkdir()
        (self.sdk / 'implementation.py').write_text(RUNNER, encoding='utf-8')
        self.game.mkdir()
        initialize_workspace(self.work, self.sdk, game_roots=[self.game], git_choice='disabled')
        record_sdk_selection(self.work, 'private-new', target_engine='rpg-maker-mz', target_version='1.8')
        # Only the isolated audits execute; these separate synthetic format tools
        # replace generated pass-throughs without claiming real-game SDK readiness.
        for name in ('pack.py', 'unpack.py'):
            (self.work / 'tools' / name).write_text(RUNNER, encoding='utf-8')
        subprocess.run([
            sys.executable, '-I', '-B',
            str(Path(__file__).resolve().parents[1] / 'tools/mz_cli.py'),
            '--core-src', str(Path(game_l10n.__file__).resolve().parent.parent),
            'stage-mz-operations', '--workspace', str(self.work),
        ], capture_output=True, check=True)
        self.activation = record_sdk_activation(self.work, runtime_root=self.sdk)
        data = self.game / 'data'
        data.mkdir()
        self.system = data / 'System.json'
        self.system.write_text('{}', encoding='utf-8')
        self.original = [None, {'id': 1, 'trigger': 0, 'list': [
            {'code': 101, 'indent': 0, 'parameters': ['', 0, 0, 2, '']},
            {'code': 401, 'indent': 0, 'parameters': ['Synthetic greeting']},
            {'code': 401, 'indent': 0, 'parameters': ['Synthetic farewell']},
            {'code': 108, 'indent': 0, 'parameters': ['Synthetic control']},
        ]}]
        self.common = data / 'CommonEvents.json'
        self.common.write_text(json.dumps(self.original), encoding='utf-8')

    def task(self, payload):
        return {'task_id': 'synthetic-mz-audit', 'sdk_activation': self.activation,
                'sdk_operation': bind_operation(self.work, self.activation, {'operation': 'mz-task', 'payload': payload}),
                'source_roots': [str(self.game)], 'output_artifact': '.game-l10n/audit.json'}

    def run_and_seal(self, task):
        result = invoke_operation(self.work, self.activation, task['sdk_operation'], 'run', task=task)
        metadata = seal_operation(self.work, task, [task['output_artifact']])
        self.assertEqual(operation_metadata(self.work, task), metadata)
        return result, metadata

    def test_common_event_census_runs_through_current_core_and_sdk_runner(self):
        before = self.common.read_bytes()
        task = self.task({'mz_common_event_audit': {
            'path': str(self.system), 'sha256': sha256(self.system.read_bytes()).hexdigest(),
        }})
        result, metadata = self.run_and_seal(task)
        self.assertEqual(result, {'checks': 2, 'cases': 2})
        self.assertEqual(metadata['counts']['bound_nonempty_message_lines'], 2)
        self.assertEqual(metadata['counts']['raw_message_lines'], 2)
        self.assertEqual(self.common.read_bytes(), before)
        self.assertNotIn('Synthetic greeting', json.dumps(metadata))

    def test_reviewed_zip_census_preserves_original_and_stages_only_missing_occurrence(self):
        before = self.common.read_bytes()
        source_bindings = [{'source_root_index': 0, 'relative_path': 'data/' + path.name,
                            'sha256': sha256(path.read_bytes()).hexdigest()} for path in (self.common, self.system)]
        inventory = self.work / 'inventory.json'
        inventory.write_text(json.dumps({'coverage': {'source_bindings': source_bindings}}), encoding='utf-8')
        patched = deepcopy(self.original)
        # Synthetic Korean greeting preserves the reviewed target's script coverage.
        patched[1]['list'][1]['parameters'][0] = '\ud569\uc131 \uc778\uc0ac'
        archive = self.work / 'reviewed.zip'
        with ZipFile(archive, 'w') as package:
            package.writestr(MANIFEST_NAME, json.dumps({'installer': {'replace_files': []}}))
            package.writestr(CHECKPOINT_NAME, json.dumps({'entries': [{
                'id': 'root:0/data/CommonEvents.json#/1/list/1/parameters/0',
                'source_sha256': sha256(b'Synthetic greeting').hexdigest(), 'target': '\ud569\uc131 \uc778\uc0ac',
            }]}))
            package.writestr('payload/data/CommonEvents.json', json.dumps(patched))
        task = self.task({'mz_reviewed_package_audit': {
            'scope': 'common_events', 'package': archive.name, 'package_sha256': sha256(archive.read_bytes()).hexdigest(),
            'inventory': inventory.name, 'inventory_sha256': sha256(inventory.read_bytes()).hexdigest(),
            'stage_missing_dialogue': True, 'source_roots': [str(self.game)],
        }})
        _, metadata = self.run_and_seal(task)
        self.assertEqual(metadata['groups']['dialogue'], {
            'original': 2, 'reviewed_changed': 1, 'unchanged': 1, 'other_change': 0,
        })
        self.assertEqual(metadata['work_cohort']['targets'], 1)
        cohort = json.loads((self.work / task['output_artifact']).with_suffix('.missing-dialogue.json').read_bytes())
        self.assertEqual(cohort['targets'], {
            'root:0/data/CommonEvents.json#/1/list/2/parameters/0': sha256(b'Synthetic farewell').hexdigest(),
        })
        self.assertEqual(self.common.read_bytes(), before)
