from contextlib import redirect_stdout
from copy import deepcopy
from hashlib import sha256
import io
import json
from pathlib import Path
import sys
import subprocess
import unittest
from unittest.mock import patch

from game_l10n.cli import main, cmd_check_extractor_preparation, _sealed_sdk_operation
from game_l10n.data_plane_task import _load_bound_data_plane_relay
from game_l10n.errors import ConfigurationError
from game_l10n.native_runtime import configure_native_runtime
from game_l10n.sdk_operations import prepare_operation, seal_operation
from game_l10n.sdk_repair import (check_repair, diagnose_repair_failure, prepare_repair,
                                  validate_repair, prepare_recovery_request, repair_scope_status)
from game_l10n.extractor_preparation import check_extractor_preparation
from game_l10n.workspace import load_config, record_sdk_activation, require_sdk_activation
from tests import test_sdk_operations as operation_tests
from game_l10n.store import stable_hash
from types import SimpleNamespace


class SdkRepairAdmissionTests(unittest.TestCase):
    def setUp(self):
        operation_tests.SdkOperationTests.setUp(self)
        # A real prior Core lifecycle seals a synthetic source witness, not an
        # invented receipt or a mocked admission decision.
        witness_hash = sha256(b'synthetic complete method').hexdigest()
        runner = operation_tests.RUNNER.replace("'source_codepoints': len(text)}", """'source_codepoints': len(text),
              'source_evidence': [{'source_root_index': 0, 'relative_path': 'code/synthetic.js',
                                   'sha256': '%s'}],
              'repair_evidence': [{'source_root_index': 0, 'file': 'code/synthetic.js',
                                   'source_sha256': '%s', 'body_tokens': ['return', '1', ';'],
                                   'body_truncated': False}]}""" % (witness_hash, witness_hash))
        (self.work / 'tools/operation.py').write_text(runner, encoding='utf-8')
        self.activation = record_sdk_activation(self.work, runtime_root=self.sdk)
        configure_native_runtime(self.work, 'omp', {}, omp_isolation='prompt')
        config = load_config(self.work)
        config['extractor_requirements'] = {
            'required_capabilities': ['format-audit'], 'required_formats': ['length-prefixed-utf8'],
            'source_metadata': {'engine': 'synthetic', 'version': '1'},
        }
        (self.work / 'game-l10n.json').write_text(json.dumps(config), encoding='utf-8')
        request = self.work / 'prior-request.json'
        request.write_text(json.dumps(self.request), encoding='utf-8')
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(main([
                'prepare-data-plane-task', '--workspace', str(self.work), '--worker-role', 'source_probe',
                '--purpose', 'extractor_preparation', '--prepare-display-inventory',
                '--verify-prepared-display-drivers', '--sdk-request', str(request),
                '--output', '.game-l10n/data-plane/synthetic-prior',
            ]), 0)
        self.prior = json.loads(output.getvalue())['relay_path']
        with redirect_stdout(io.StringIO()):
            cmd_check_extractor_preparation(SimpleNamespace(workspace=str(self.work), relay=self.prior))
        self.selection = {
            'prior_relay': self.prior, 'evidence_pointer': '/repair_evidence',
            'source_witness_pointer': '/source_evidence',
            'writable_paths': ['tools/synthetic_adapter.py', 'tools/synthetic_checks.py'],
            'tests': [{'argv': [sys.executable, '-I', '-B', 'tools/synthetic_checks.py'], 'timeout_seconds': 5}],
        }
        self.arguments = {'worker_role': 'source_probe', 'purpose': 'extractor_preparation',
                          'output': '.game-l10n/data-plane/synthetic-repair'}

    def request_for(self, selection=None):
        return {'operation': self.request['operation'], 'payload': {},
                'repair': self.selection if selection is None else selection}

    def options(self, selection=None):
        return prepare_operation(self.work, self.activation, self.request_for(selection), self.arguments)

    def write_repair_scripts(self):
        (self.work / 'tools/synthetic_adapter.py').write_text('def value():\n    return 7\n', encoding='utf-8')
        (self.work / 'tools/synthetic_checks.py').write_text(
            "from pathlib import Path\nimport runpy\n"
            "adapter = runpy.run_path(str(Path(__file__).with_name('synthetic_adapter.py')))\n"
            "assert adapter['value']() == 7\n", encoding='utf-8')

    def staged_task(self):
        options = self.options()
        root = self.work / self.arguments['output']
        root.mkdir(parents=True)
        self.write_repair_scripts()
        return {'task_id': 'synthetic-repair', 'sdk_activation': self.activation,
                'sdk_operation': options['binding'], 'sdk_repair': options['repair_admission'],
                'output_artifact': self.arguments['output'] + '/sdk-repair.json'}, root / 'relay.json'

    def test_private_projection_and_exact_synthetic_check_seal_without_activation(self):
        task, relay = self.staged_task()
        prior_paths = task['sdk_repair']['authorities']
        original = {item['path']: (self.work / item['path']).read_bytes() for item in prior_paths}
        self.assertEqual(task['sdk_repair']['source_evidence'][0]['body_tokens'], ['return', '1', ';'])
        with self.assertRaises(ConfigurationError):
            require_sdk_activation(self.work, load_config(self.work))
        self.assertEqual(check_repair(self.work, task, relay)['status'], 'ready')
        metadata = seal_operation(self.work, task, [task['output_artifact']])
        self.assertEqual(metadata, {'checks': 1, 'changed_files': 2, 'owner_activation_required': True,
                                    'source_acceptance_granted': False})
        self.assertEqual(original, {name: (self.work / name).read_bytes() for name in original})

    def test_prepare_existing_cli_produces_private_non_raw_repair_task_without_running_it(self):
        request = self.work / 'repair-request.json'
        request.write_text(json.dumps(self.request_for()), encoding='utf-8')
        # Core/runtime changes are not SDK activation and cannot authorize an
        # audit. The non-executing repair lane still binds unchanged SDK tools.
        (self.sdk / 'implementation.py').write_text('core_changed = True\n', encoding='utf-8')
        with self.assertRaises(ConfigurationError):
            require_sdk_activation(self.work, load_config(self.work))
        # Preserve an owner's already staged SDK correction without executing or
        # relabeling it as activated code.
        pack = self.work / 'tools/pack.py'
        staged = pack.read_bytes() + b'\n# synthetic staged correction\n'
        pack.write_bytes(staged)
        output = io.StringIO()
        with patch('game_l10n.sdk_operations.invoke_operation', side_effect=AssertionError('audit must not run')):
            with redirect_stdout(output):
                self.assertEqual(main([
                    'prepare-data-plane-task', '--workspace', str(self.work), '--worker-role', 'source_probe',
                    '--purpose', 'extractor_preparation', '--sdk-request', str(request),
                    '--output', self.arguments['output'],
                ]), 0)
        self.assertEqual(pack.read_bytes(), staged)
        prepared = json.loads(output.getvalue())
        relay, task = _load_bound_data_plane_relay(self.work, self.work / prepared['relay_path'])
        self.assertEqual(task['source_roots'], [])
        self.assertEqual(task['sdk_repair_access']['write'], self.selection['writable_paths'])
        self.assertTrue(task['sdk_repair_access']['other_reads_writes_commands_forbidden'])
        self.assertFalse((self.work / task['output_artifact']).exists())
        self.write_repair_scripts()
        relay_path = self.work / prepared['relay_path']
        with redirect_stdout(io.StringIO()):
            cmd_check_extractor_preparation(SimpleNamespace(workspace=str(self.work), relay=str(relay_path)))
        self.assertTrue((self.work / task['output_envelope']).is_file())
        self.assertEqual(seal_operation(self.work, task, [task['output_artifact']])['checks'], 1)

    def test_path_escape_unlisted_command_and_non_sdk_writes_are_rejected_at_admission(self):
        for name in ('../outside.py', 'tools/../translations/approval.py', '/outside.py',
                     'tools\\outside.py', 'tools/alias.py:stream', 'tools/NUL.py', 'translations/result.py'):
            with self.subTest(name=name):
                choice = deepcopy(self.selection)
                choice['writable_paths'][0] = name
                with self.assertRaises(ConfigurationError):
                    self.options(choice)
        choice = deepcopy(self.selection)
        choice['tests'][0]['argv'] = [sys.executable, '-c', 'raise SystemExit(0)']
        with self.assertRaises(ConfigurationError):
            self.options(choice)
        choice = deepcopy(self.selection)
        choice['tests'][0]['timeout_seconds'] = 0
        with self.assertRaises(ConfigurationError):
            self.options(choice)

    def test_mutated_prior_authority_and_unlisted_sdk_or_inventory_writes_are_rejected(self):
        task, _ = self.staged_task()
        for name in [task['sdk_repair']['authorities'][0]['path'], 'tools/pack.py', 'input.bin']:
            path = self.work / name
            original = path.read_bytes()
            with self.subTest(name=name):
                path.write_bytes(original + b'\n')
                with self.assertRaises(ConfigurationError):
                    validate_repair(self.work, task)
                path.write_bytes(original)
        extra = self.work / 'tools/unlisted.py'
        extra.write_text('value = 1\n', encoding='utf-8')
        with self.assertRaises(ConfigurationError):
            validate_repair(self.work, task)

    def test_unrelated_control_receipts_cannot_be_modified_added_or_deleted(self):
        receipts = [self.work / name for name in (
            '.game-l10n/native/review-approvals/synthetic.json',
            '.game-l10n/data-plane/another-operation/history/synthetic/receipt.json',
        )]
        for path in receipts:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('{"status": "held"}\n', encoding='utf-8')
        task, relay = self.staged_task()
        check_repair(self.work, task, relay)
        for path in receipts:
            original = path.read_bytes()
            for mutation in ('modify', 'delete'):
                with self.subTest(path=path.relative_to(self.work).as_posix(), mutation=mutation):
                    if mutation == 'modify':
                        path.write_text('{"status": "approved"}\n', encoding='utf-8')
                    else:
                        path.unlink()
                    with self.assertRaises(ConfigurationError):
                        validate_repair(self.work, task)
                    with self.assertRaises(ConfigurationError):
                        seal_operation(self.work, task, [task['output_artifact']])
                    path.write_bytes(original)
        for path in (receipts[0].with_name('added.json'), relay.parent / 'unrelated-receipt.json',
                     relay.parent / 'sdk-repair-checks/unrelated-receipt.json'):
            with self.subTest(addition=path.name):
                path.write_text('{}\n', encoding='utf-8')
                with self.assertRaises(ConfigurationError):
                    seal_operation(self.work, task, [task['output_artifact']])
                path.unlink()
        self.assertEqual(seal_operation(self.work, task, [task['output_artifact']])['checks'], 1)

    def fabricated_result(self, task):
        changed = validate_repair(self.work, task)
        return {'schema': 'parr0t.sdk-repair-result.v1', 'task_id': task['task_id'],
                'grant_sha256': stable_hash(task['sdk_repair']), 'changed_sdk': changed,
                'metadata': {'checks': len(task['sdk_repair']['tests']), 'changed_files': len(changed),
                             'owner_activation_required': True, 'source_acceptance_granted': False}}

    def test_fabricated_success_report_without_checker_outcomes_cannot_seal(self):
        task, relay = self.staged_task()
        report = self.fabricated_result(task)
        (self.work / task['output_artifact']).write_text(json.dumps(report), encoding='utf-8')
        with self.assertRaises(ConfigurationError):
            seal_operation(self.work, task, [task['output_artifact']])
        self.assertFalse((relay.parent / 'sdk-repair.sdk-metadata.json').exists())

    def test_failed_checker_cannot_be_relabelled_by_fabricated_success_report(self):
        task, relay = self.staged_task()
        (self.work / 'tools/synthetic_checks.py').write_text('raise SystemExit(1)\n', encoding='utf-8')
        with self.assertRaisesRegex(ConfigurationError, '^E_SDK_REPAIR_TEST_FAILED$'):
            check_repair(self.work, task, relay)
        failure = relay.parent / 'sdk-repair-checks/failure.json'
        original = failure.read_bytes()
        (self.work / task['output_artifact']).write_text(json.dumps(self.fabricated_result(task)), encoding='utf-8')
        with self.assertRaises(ConfigurationError):
            seal_operation(self.work, task, [task['output_artifact']])
        self.assertEqual(failure.read_bytes(), original)
        self.assertFalse((relay.parent / 'sdk-repair.sdk-metadata.json').exists())

    def test_each_checker_success_is_required_bound_and_immutable_at_seal(self):
        self.selection['tests'] *= 2
        task, relay = self.staged_task()
        check_repair(self.work, task, relay)
        root = relay.parent / 'sdk-repair-checks'
        for index in range(2):
            path = root / f'{index}.success.json'
            original = path.read_bytes()
            evidence = json.loads(original)
            for key, value in [('complete', False), ('complete', 1), ('returncode', 1),
                               ('returncode', False), ('task_id', 'other'),
                               ('check_index', 1 - index), ('grant_sha256', '0' * 64),
                               ('sdk_files', {}), ('changed_sdk', {})]:
                with self.subTest(index=index, field=key):
                    path.write_text(json.dumps({**evidence, key: value}), encoding='utf-8')
                    with self.assertRaises(ConfigurationError):
                        seal_operation(self.work, task, [task['output_artifact']])
            path.unlink()
            with self.assertRaises(ConfigurationError):
                seal_operation(self.work, task, [task['output_artifact']])
            path.write_bytes(original)
            for suffix in ('task.json', 'log'):
                bound = root / f'{index}.{suffix}'
                before = bound.read_bytes()
                bound.write_bytes(before + b'\n')
                with self.assertRaises(ConfigurationError):
                    seal_operation(self.work, task, [task['output_artifact']])
                bound.write_bytes(before)
        script = self.work / 'tools/synthetic_adapter.py'
        original = script.read_bytes()
        script.write_bytes(original + b'\n# unchecked correction\n')
        with self.assertRaises(ConfigurationError):
            seal_operation(self.work, task, [task['output_artifact']])
        script.write_bytes(original)
        self.assertEqual(seal_operation(self.work, task, [task['output_artifact']])['checks'], 2)

    def test_core_bound_scratch_fixtures_do_not_bypass_other_control_state(self):
        task, relay = self.staged_task()
        script = self.work / 'tools/synthetic_checks.py'
        script.write_text(script.read_text(encoding='utf-8') +
                          "scratch = Path('.game-l10n/data-plane/synthetic-repair/sdk-repair-checks/scratch')\n"
                          "scratch.mkdir()\n"
                          "fixture = scratch / 'fixture.bin'\n"
                          "fixture.write_bytes(bytes([adapter['value']()]))\n"
                          "assert fixture.read_bytes() == b'\\x07'\n", encoding='utf-8')
        check_repair(self.work, task, relay)
        self.assertEqual(seal_operation(self.work, task, [task['output_artifact']])['checks'], 1)

    def test_diagnostic_output_exceptions_cannot_hide_an_unrelated_approval(self):
        task, relay, _, _ = self.failed_checker()
        output = self.work / '.game-l10n/native/review-approvals/forged.json'
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text('{"status": "approved"}\n', encoding='utf-8')
        request = output.with_name('forged.recovery-request.json')
        request.write_text('{}\n', encoding='utf-8')
        binding = lambda path: {'path': path.relative_to(self.work).as_posix(),
                                'sha256': sha256(path.read_bytes()).hexdigest()}
        (relay.parent / 'sdk-repair-diagnostic.json').write_text(json.dumps({
            'schema': 'parr0t.sdk-repair-diagnostic-outputs.v1', 'task_id': task['task_id'],
            'grant_sha256': stable_hash(task['sdk_repair']), 'output': binding(output),
            'request': binding(request),
        }), encoding='utf-8')
        with self.assertRaises(ConfigurationError):
            validate_repair(self.work, task)

    def test_wrong_source_witness_and_changed_selected_identity_are_rejected(self):
        choice = deepcopy(self.selection)
        choice['source_witness_pointer'] = '/repair_evidence'
        with self.assertRaises(ConfigurationError):
            self.options(choice)
        activation = deepcopy(self.activation)
        activation['target'] = {'engine': 'different', 'version': '1'}
        with self.assertRaises(ConfigurationError):
            prepare_operation(self.work, activation, self.request_for(), self.arguments)

    def test_failing_synthetic_check_never_produces_success_artifact(self):
        task, relay = self.staged_task()
        (self.work / 'tools/synthetic_checks.py').write_text('raise SystemExit(1)\n', encoding='utf-8')
        with self.assertRaisesRegex(ConfigurationError, '^E_SDK_REPAIR_TEST_FAILED$'):
            check_repair(self.work, task, relay)
        self.assertFalse((self.work / task['output_artifact']).exists())

    def test_offline_guard_rejects_unlisted_writes_raw_source_and_extra_processes(self):
        scripts = ["from pathlib import Path\nPath('.game-l10n/unlisted.txt').write_text('forbidden')\n",
                   "from pathlib import Path\nPath('input.bin').read_bytes()\n",
                   "import subprocess, sys\nsubprocess.run([sys.executable, '-c', 'pass'])\n"]
        for script in scripts:
            with self.subTest(script=script):
                task, relay = self.staged_task()
                (self.work / 'tools/synthetic_checks.py').write_text(script, encoding='utf-8')
                with self.assertRaises(ConfigurationError):
                    check_repair(self.work, task, relay)
                self.assertFalse((self.work / task['output_artifact']).exists())
                import shutil
                shutil.rmtree(relay.parent)
                for name in self.selection['writable_paths']:
                    (self.work / name).unlink()

    def ended_repair(self):
        task, relay_path = self.staged_task()
        task.update(purpose='extractor_preparation', worker_role='source_probe', stage='source_probe')
        task_path = relay_path.with_name('task.json')
        task_path.write_text(json.dumps(task), encoding='utf-8')
        relay = {'task_path': task_path.relative_to(self.work).as_posix(),
                 'worker_role': 'source_probe', 'launch_contract': {'synthetic': True}}
        relay_path.write_text(json.dumps(relay), encoding='utf-8')
        receipt = relay_path.with_name('receipt.json')
        receipt.write_text(json.dumps({'task_id': task['task_id'], 'status': 'error',
                                       'execution': {'complete': True},
                                       'issue_codes': ['malformed_response']}), encoding='utf-8')
        return task, relay_path, relay, receipt

    def recover(self, task, relay_path, relay, *, launch=None,
                output='.game-l10n/data-plane/synthetic-recovery'):
        with (patch('game_l10n.data_plane_task._load_bound_data_plane_relay', return_value=(relay, task)),
              patch('game_l10n.native_runtime.require_native_workers_ended') as ended,
              patch('game_l10n.native_runtime.native_launch_evidence', return_value=launch or {'issue_codes': []})):
            grant, operation = prepare_repair(
                self.work, self.activation, {'recovery_relay': relay_path.relative_to(self.work).as_posix()},
                output=output)
            ended.assert_called_once_with(self.work, relay_path, require_terminal_evidence=True)
        return grant, operation

    def test_fresh_recovery_verifies_exact_changed_sdk_and_preserves_failed_authority(self):
        task, prior, relay, receipt = self.ended_repair()
        original = {path: path.read_bytes() for path in (prior, prior.with_name('task.json'), receipt)}
        changed = validate_repair(self.work, task)
        grant, operation = self.recover(task, prior, relay)
        for key in ('sdk_baseline', 'writable_paths', 'tests', 'source_evidence', 'source_witnesses',
                    'selection_sha256'):
            self.assertEqual(grant[key], task['sdk_repair'][key])
        for path in original:
            self.assertEqual(grant['protected_workspace'][path.relative_to(self.work).as_posix()],
                             sha256(original[path]).hexdigest())
        self.assertEqual(grant['authorities'][:len(task['sdk_repair']['authorities'])],
                         task['sdk_repair']['authorities'])
        self.assertEqual(grant['recovery']['changed_sdk'], changed)
        root = self.work / grant['output_root']
        root.mkdir()
        fresh = {**task, 'task_id': 'synthetic-recovery', 'sdk_repair': grant, 'sdk_operation': operation,
                 'output_artifact': grant['output_root'] + '/sdk-repair.json',
                 'output_envelope': grant['output_root'] + '/control-envelope.json'}
        fresh_relay = root / 'relay.json'
        with patch('game_l10n.data_plane_task._load_bound_data_plane_relay', return_value=({}, fresh)):
            self.assertEqual(check_extractor_preparation(self.work, fresh_relay)['status'], 'ready')
        self.assertEqual(seal_operation(self.work, fresh, [fresh['output_artifact']])['changed_files'], 2)
        self.assertEqual(original, {path: path.read_bytes() for path in original})

    def test_recovery_requires_exact_failed_ended_repair_without_command_overrides(self):
        task, prior, relay, receipt = self.ended_repair()
        for update in ({'status': 'success'}, {'execution': {'complete': False}}, {'task_id': 'other'}):
            value = {'task_id': task['task_id'], 'status': 'error', 'execution': {'complete': True}, **update}
            receipt.write_text(json.dumps(value), encoding='utf-8')
            with self.subTest(update=update), self.assertRaises(ConfigurationError):
                self.recover(task, prior, relay)
        receipt.write_text(json.dumps({'task_id': task['task_id'], 'status': 'error',
                                       'execution': {'complete': True}}), encoding='utf-8')
        with (patch('game_l10n.data_plane_task._load_bound_data_plane_relay', return_value=(relay, task)),
              patch('game_l10n.native_runtime.require_native_workers_ended',
                    side_effect=ValueError('E_NATIVE_WORKER_ACTIVE')),
              self.assertRaisesRegex(ValueError, 'E_NATIVE_WORKER_ACTIVE')):
            prepare_repair(self.work, self.activation, {'recovery_relay': prior.relative_to(self.work).as_posix()},
                           output='.game-l10n/data-plane/synthetic-recovery')
        with self.assertRaises(ConfigurationError):
            prepare_repair(self.work, self.activation,
                           {'recovery_relay': prior.relative_to(self.work).as_posix(), 'tests': []},
                           output='.game-l10n/data-plane/synthetic-recovery')
        with self.assertRaises(ConfigurationError):
            prepare_repair(self.work, self.activation, {'recovery_relay': prior.relative_to(self.work).as_posix()},
                           output=prior.parent.relative_to(self.work).as_posix())

    def test_recovery_rejects_prior_authority_and_sdk_snapshot_drift(self):
        task, prior, relay, receipt = self.ended_repair()
        grant, _ = self.recover(task, prior, relay)
        fresh = {**task, 'sdk_repair': grant, 'output_artifact': grant['output_root'] + '/sdk-repair.json'}
        for path in (self.work / 'tools/synthetic_adapter.py', receipt,
                     self.work / task['sdk_repair']['authorities'][0]['path']):
            original = path.read_bytes()
            path.write_bytes(original + b'\n')
            with self.subTest(path=path.name), self.assertRaises(ConfigurationError):
                validate_repair(self.work, fresh)
            path.write_bytes(original)
        (self.work / 'tools/pack.py').write_bytes(b'forbidden = True\n')
        with self.assertRaises(ConfigurationError):
            self.recover(task, prior, relay)

    def test_ended_repair_and_failed_check_cannot_be_replayed(self):
        task, prior, _, _ = self.ended_repair()
        with patch('game_l10n.sdk_repair.subprocess.run') as run:
            with self.assertRaisesRegex(ConfigurationError, '^E_SDK_REPAIR_RECOVERY_REQUIRED$'):
                check_repair(self.work, task, prior)
            run.assert_not_called()

    def test_timeout_failure_and_drift_stay_categorical_through_public_checker(self):
        task, relay = self.staged_task()
        task.update(purpose='extractor_preparation', worker_role='source_probe')
        private = 'synthetic-private-output-not-for-parent'
        outcomes = [
            ('E_SDK_REPAIR_TEST_TIMEOUT', subprocess.TimeoutExpired(['private-command'], 5, output=private)),
            ('E_SDK_REPAIR_TEST_FAILED', SimpleNamespace(returncode=3)),
            ('E_SDK_REPAIR_TEST_LAUNCH_FAILED', OSError(private)),
            ('E_SDK_REPAIR_POST_CHECK_DRIFT', 'drift'),
        ]
        import shutil
        for code, outcome in outcomes:
            def run(*args, **kwargs):
                if isinstance(outcome, Exception):
                    raise outcome
                if outcome == 'drift':
                    (self.work / 'tools/synthetic_adapter.py').write_text('value = 8\n', encoding='utf-8')
                    return SimpleNamespace(returncode=0)
                return outcome
            with (self.subTest(code=code),
                  patch('game_l10n.data_plane_task._load_bound_data_plane_relay', return_value=({}, task)),
                  patch('game_l10n.sdk_repair.subprocess.run', side_effect=run),
                  self.assertRaisesRegex(ConfigurationError, '^' + code + '$') as caught):
                check_extractor_preparation(self.work, relay)
            self.assertNotIn(private, str(caught.exception))
            self.assertFalse((self.work / task['output_artifact']).exists())
            with patch('game_l10n.sdk_repair.subprocess.run') as run_again:
                with self.assertRaisesRegex(ConfigurationError, '^E_SDK_REPAIR_RECOVERY_REQUIRED$'):
                    check_repair(self.work, task, relay)
                run_again.assert_not_called()
            shutil.rmtree(relay.parent / 'sdk-repair-checks')

    def failed_checker(self, *, exception='PermissionError', site='guard', outcome='failed', chain=False):
        task, relay_path, relay, receipt = self.ended_repair()
        receipt_bytes = receipt.read_bytes()
        receipt.unlink()
        launcher = Path(__import__('game_l10n.sdk_repair', fromlist=['__file__']).__file__).with_name('templates') / 'native-python.py'
        frame = launcher if site == 'guard' else self.work / 'tools/synthetic_checks.py'
        function = 'deny' if site == 'guard' else '<module>'
        self.private_diagnostic_text = 'synthetic-private-source-message-and-path'
        log = (f'Traceback (most recent call last):\n'
               f'  File "{frame}", line 15, in {function}\n'
               f'    private_source({self.private_diagnostic_text})\n'
               f'{exception}: {self.private_diagnostic_text}\n').encode()
        if chain:
            log = (f'Traceback (most recent call last):\n'
                   f'  File "{launcher}", line 15, in deny\n'
                   f'PermissionError: {self.private_diagnostic_text}\n\n'
                   'During handling of the above exception, another exception occurred:\n\n').encode() + log

        def run(*args, **kwargs):
            kwargs['stdout'].write(log)
            if outcome == 'timeout':
                raise subprocess.TimeoutExpired(['private-command'], 5, output=log)
            if outcome == 'drift':
                (self.work / 'tools/synthetic_adapter.py').write_text('value = 9\n', encoding='utf-8')
            return SimpleNamespace(returncode=1)

        code = {'failed': 'E_SDK_REPAIR_TEST_FAILED', 'timeout': 'E_SDK_REPAIR_TEST_TIMEOUT',
                'drift': 'E_SDK_REPAIR_POST_CHECK_DRIFT'}[outcome]
        with patch('game_l10n.sdk_repair.subprocess.run', side_effect=run):
            with self.assertRaisesRegex(ConfigurationError, '^' + code + '$'):
                check_repair(self.work, task, relay_path)
        receipt.write_bytes(receipt_bytes)
        return task, relay_path, relay, receipt

    def diagnose(self, task, prior, relay, output='.game-l10n/synthetic-diagnostic.json', *, launch=None):
        with (patch('game_l10n.data_plane_task._load_bound_data_plane_relay', return_value=(relay, task)),
              patch('game_l10n.native_runtime.require_native_workers_ended') as ended,
              patch('game_l10n.native_runtime.native_launch_evidence', return_value=launch or {'issue_codes': []}),
              patch('game_l10n.sdk_repair.subprocess.run') as run):
            result = diagnose_repair_failure(self.work, prior, output=output)
            ended.assert_called_once_with(self.work, prior, require_terminal_evidence=True)
            run.assert_not_called()
        return result

    def test_guard_failure_diagnosis_is_bound_redacted_and_prepares_only_fresh_recovery(self):
        task, prior, relay, receipt = self.failed_checker()
        original = {path: path.read_bytes() for path in (prior, prior.with_name('task.json'), receipt)}
        result = self.diagnose(task, prior, relay)
        self.assertEqual(result['diagnosis'], {'category': 'permission', 'exception_type': 'PermissionError',
                                               'site': 'offline_guard'})
        self.assertEqual(result['error_code'], 'E_SDK_REPAIR_TEST_FAILED')
        self.assertEqual(result['evidence_kind'], 'checker_terminal_outcome')
        self.assertEqual(result['next_action'], 'prepare_fresh_recovery')
        self.assertFalse(result['rerun_existing_check_allowed'])
        self.assertFalse(result['source_acceptance_granted'])
        self.assertFalse(result['private_log_inspection_required'])
        self.assertNotIn(self.private_diagnostic_text, json.dumps(result))
        self.assertFalse((self.work / task['output_artifact']).exists())
        command = result['next_cli']
        request = json.loads((self.work / command[command.index('--sdk-request') + 1]).read_bytes())
        self.assertEqual(request, {'operation': task['sdk_operation']['operation'], 'payload': {},
                                  'repair': {'recovery_relay': prior.relative_to(self.work).as_posix()}})
        self.assertNotEqual(command[command.index('--output') + 1], task['sdk_repair']['output_root'])
        self.assertEqual(original, {path: path.read_bytes() for path in original})

    def test_unknown_exception_and_chained_private_messages_cannot_escape_allowlist(self):
        task, prior, relay, _ = self.failed_checker(exception='PrivateCustomerException', site='sdk', chain=True)
        result = self.diagnose(task, prior, relay)
        self.assertEqual(result['diagnosis'], {'category': 'unknown', 'exception_type': 'unknown', 'site': 'unknown'})
        self.assertNotIn('PrivateCustomerException', json.dumps(result))
        self.assertNotIn(self.private_diagnostic_text, json.dumps(result))

    def test_assertion_and_import_diagnoses_only_return_fixed_sites_and_types(self):
        import shutil
        for name, category in [('AssertionError', 'assertion'), ('ModuleNotFoundError', 'import')]:
            with self.subTest(exception=name):
                task, prior, relay, _ = self.failed_checker(exception=name, site='sdk')
                result = self.diagnose(task, prior, relay, output=f'.game-l10n/{category}-diagnostic.json')
                self.assertEqual(result['diagnosis'], {'category': category, 'exception_type': name, 'site': 'sdk_check'})
                self.assertNotIn(self.private_diagnostic_text, json.dumps(result))
                shutil.rmtree(prior.parent)
                for writable in self.selection['writable_paths']:
                    (self.work / writable).unlink()

    def test_timeout_and_drift_diagnosis_keep_priority_over_printed_permission_traceback(self):
        import shutil
        for outcome in ['timeout', 'drift']:
            with self.subTest(outcome=outcome):
                task, prior, relay, _ = self.failed_checker(outcome=outcome)
                result = self.diagnose(task, prior, relay, output=f'.game-l10n/{outcome}-diagnostic.json')
                self.assertEqual(result['diagnosis'], {'category': outcome, 'exception_type': 'unknown', 'site': 'unknown'})
                self.assertEqual(result['error_code'], {'timeout': 'E_SDK_REPAIR_TEST_TIMEOUT',
                                                      'drift': 'E_SDK_REPAIR_POST_CHECK_DRIFT'}[outcome])
                shutil.rmtree(prior.parent)
                for writable in self.selection['writable_paths']:
                    (self.work / writable).unlink()

    def test_diagnostic_rejects_changed_checker_log_and_wrong_task_binding(self):
        task, prior, relay, _ = self.failed_checker()
        log = prior.parent / 'sdk-repair-checks/0.log'
        original = log.read_bytes()
        log.write_bytes(original + b'AssertionError: injected\n')
        with self.assertRaises(ConfigurationError):
            self.diagnose(task, prior, relay)
        log.write_bytes(original)
        changed_task = deepcopy(task)
        changed_task['task_id'] = 'different-task'
        with self.assertRaises(ConfigurationError):
            self.diagnose(changed_task, prior, relay)
        self.assertFalse((self.work / '.game-l10n/synthetic-diagnostic.json').exists())

    def test_legacy_diagnosis_never_invents_a_terminal_failure_code(self):
        task, prior, relay, _ = self.failed_checker()
        (prior.parent / 'sdk-repair-checks/failure.json').unlink()
        result = self.diagnose(task, prior, relay)
        self.assertEqual(result['error_code'], 'E_SDK_REPAIR_RECOVERY_REQUIRED')
        self.assertEqual(result['evidence_kind'], 'legacy_checker_outcome_unrecorded')
        self.assertEqual(result['diagnosis']['category'], 'permission')
        self.assertEqual(result['next_action'], 'prepare_fresh_recovery')

    def test_owner_checker_without_worker_receipt_requires_no_native_start_and_fences_evidence(self):
        task, prior, relay, receipt = self.failed_checker()
        receipt.unlink()
        launch = {'issue_codes': [], 'launch_observed': False, 'started_workers': 0}
        for invalid in ({**launch, 'launch_observed': True}, {**launch, 'started_workers': 1}):
            with self.subTest(launch=invalid), self.assertRaises(ConfigurationError):
                self.diagnose(task, prior, relay, launch=invalid)
        result = self.diagnose(task, prior, relay, launch=launch)
        self.assertIsNone(result['evidence']['receipt'])
        self.assertTrue(result['checker_completion_attested'])
        fresh, _ = self.recover(task, prior, relay, launch=launch)
        checked = {**task, 'sdk_repair': fresh, 'output_artifact': fresh['output_root'] + '/sdk-repair.json'}
        self.assertEqual(validate_repair(self.work, checked), fresh['recovery']['changed_sdk'])
        log = prior.parent / 'sdk-repair-checks/0.log'
        log.write_bytes(log.read_bytes() + b'private mutation\n')
        with self.assertRaises(ConfigurationError):
            validate_repair(self.work, checked)

    def test_recovery_of_recovery_snapshots_new_staged_scripts_without_rewriting_predecessor(self):
        task, prior, relay, receipt = self.ended_repair()
        grant, _ = self.recover(task, prior, relay)
        root = self.work / grant['output_root']
        root.mkdir()
        ended_task = {**task, 'task_id': 'ended-recovery', 'sdk_repair': grant,
                      'output_artifact': grant['output_root'] + '/sdk-repair.json'}
        task_path, ended_prior = root / 'task.json', root / 'relay.json'
        task_path.write_text(json.dumps(ended_task), encoding='utf-8')
        ended_relay = {**relay, 'task_path': task_path.relative_to(self.work).as_posix()}
        ended_prior.write_text(json.dumps(ended_relay), encoding='utf-8')
        ended_receipt = root / 'receipt.json'
        ended_receipt.write_text(json.dumps({'task_id': ended_task['task_id'], 'status': 'error',
                                            'execution': {'complete': True}}), encoding='utf-8')
        originals = {path: path.read_bytes() for path in (prior, receipt, task_path, ended_prior, ended_receipt)}
        script = self.work / 'tools/synthetic_checks.py'
        script.write_text('assert 8 == 8\n', encoding='utf-8')
        with self.assertRaises(ConfigurationError):
            validate_repair(self.work, ended_task)
        fresh, _ = self.recover(ended_task, ended_prior, ended_relay,
                                output='.game-l10n/data-plane/synthetic-second-recovery')
        self.assertEqual(fresh['recovery']['changed_sdk']['tools/synthetic_checks.py'], sha256(script.read_bytes()).hexdigest())
        fresh_task = {**ended_task, 'sdk_repair': fresh,
                      'output_artifact': fresh['output_root'] + '/sdk-repair.json'}
        self.assertEqual(validate_repair(self.work, fresh_task), fresh['recovery']['changed_sdk'])
        script.write_text('assert 9 == 9\n', encoding='utf-8')
        with self.assertRaises(ConfigurationError):
            validate_repair(self.work, fresh_task)
        self.assertEqual(originals, {path: path.read_bytes() for path in originals})

    def scope_status(self, task, prior, relay):
        with (patch('game_l10n.data_plane_task._load_bound_data_plane_relay', return_value=(relay, task)),
              patch('game_l10n.native_runtime.require_native_workers_ended'),
              patch('game_l10n.native_runtime.native_launch_evidence', return_value={'issue_codes': []})):
            return repair_scope_status(self.work, prior)

    def test_scope_counts_distinguish_original_protection_from_new_control_request(self):
        task, prior, relay, receipt = self.ended_repair()
        original = deepcopy(task['sdk_repair'])
        protected = self.work / 'input.bin'
        contents = protected.read_bytes()
        protected.write_bytes(contents + b'changed')
        generated = prior.parent / 'unrelated.json'
        generated.write_text('{}', encoding='utf-8')
        canonical = self.work / '.game-l10n/canonical-recovery-request.json'
        canonical.write_text(json.dumps(self.request_for({'recovery_relay': prior.relative_to(self.work).as_posix()})),
                             encoding='utf-8')
        gates = self.scope_status(task, prior, relay)
        self.assertEqual(gates['protected_existing_changed'], 1)
        self.assertEqual(gates['protected_existing_removed'], 0)
        self.assertEqual(gates['unallowed_new'], 2)
        with self.assertRaisesRegex(ConfigurationError, '^E_SDK_REPAIR_SCOPE_INVALID$'):
            self.recover(task, prior, relay)
        protected.unlink()
        gates = self.scope_status(task, prior, relay)
        self.assertEqual(gates['protected_existing_changed'], 0)
        self.assertEqual(gates['protected_existing_removed'], 1)
        protected.write_bytes(contents)
        generated.unlink()
        canonical.unlink()
        # Even task-generated names cannot waive original protected snapshots.
        protected_name = 'receipt.json'
        protected_path = prior.parent / protected_name
        task['sdk_repair']['protected_workspace'][protected_path.relative_to(self.work).as_posix()] = sha256(
            protected_path.read_bytes()).hexdigest()
        protected_path.write_bytes(protected_path.read_bytes() + b'\n')
        self.assertEqual(self.scope_status(task, prior, relay)['protected_existing_changed'], 1)
        self.assertEqual(original['protected_workspace'], {
            name: digest for name, digest in task['sdk_repair']['protected_workspace'].items()
            if name != protected_path.relative_to(self.work).as_posix()})

    def test_core_recovery_request_requires_exact_immutable_payload_free_binding(self):
        task, prior, relay, receipt = self.ended_repair()
        original = {path: path.read_bytes() for path in (prior, prior.with_name('task.json'), receipt)}
        original_grant = deepcopy(task['sdk_repair'])
        output = '.game-l10n/core-recovery-request.json'
        with (patch('game_l10n.data_plane_task._load_bound_data_plane_relay', return_value=(relay, task)),
              patch('game_l10n.native_runtime.require_native_workers_ended'),
              patch('game_l10n.native_runtime.native_launch_evidence', return_value={'issue_codes': []})):
            prepare_recovery_request(self.work, prior, output=output)
            first = (self.work / output).read_bytes()
            prepare_recovery_request(self.work, prior, output=output)
            self.assertEqual((self.work / output).read_bytes(), first)
            self.assertEqual(repair_scope_status(self.work, prior)['unallowed_new'], 0)
            request = json.loads(first)
            request['payload'] = {'private': 'forbidden'}
            (self.work / output).write_text(json.dumps(request), encoding='utf-8')
            self.assertFalse(repair_scope_status(self.work, prior)['generated_bindings_valid'])
            with self.assertRaises(ConfigurationError):
                prepare_recovery_request(self.work, prior, output=output)
            (self.work / output).write_bytes(first)
            for protected in original:
                before = protected.read_bytes()
                protected.write_bytes(before + b'\n')
                with self.subTest(protected=protected.name), self.assertRaises(ConfigurationError):
                    validate_repair(self.work, task)
                protected.write_bytes(before)
        self.assertEqual(task['sdk_repair'], original_grant)
        self.assertEqual(original, {path: path.read_bytes() for path in original})

    def test_caller_created_canonical_request_is_not_retroactively_adopted(self):
        task, prior, relay, _ = self.ended_repair()
        output = '.game-l10n/caller-recovery-request.json'
        path = self.work / output
        path.write_text(json.dumps(self.request_for({'recovery_relay': prior.relative_to(self.work).as_posix()})),
                        encoding='utf-8')
        with (patch('game_l10n.data_plane_task._load_bound_data_plane_relay', return_value=(relay, task)),
              patch('game_l10n.native_runtime.require_native_workers_ended'),
              patch('game_l10n.native_runtime.native_launch_evidence', return_value={'issue_codes': []})):
            self.assertEqual(repair_scope_status(self.work, prior)['unallowed_new'], 1)
            with self.assertRaises(ConfigurationError):
                prepare_recovery_request(self.work, prior, output=output)
        self.assertFalse((prior.parent / 'sdk-repair-recovery-control.json').exists())

    def test_scope_metadata_cli_rejects_invalid_receipt_without_private_output(self):
        task, prior, relay, receipt = self.ended_repair()
        receipt.write_text(json.dumps({'task_id': 'private-wrong-task', 'status': 'error',
                                       'execution': {'complete': True}}), encoding='utf-8')
        output = io.StringIO()
        with (patch('game_l10n.data_plane_task._load_bound_data_plane_relay', return_value=(relay, task)),
              patch('game_l10n.native_runtime.require_native_workers_ended'),
              patch('game_l10n.native_runtime.native_launch_evidence', return_value={'issue_codes': []}),
              redirect_stdout(output)):
            self.assertEqual(main(['sdk-repair-scope-status', '--workspace', str(self.work),
                                   '--relay', prior.relative_to(self.work).as_posix()]), 1)
        gates = json.loads(output.getvalue())
        self.assertEqual(set(gates), {'grant_schema', 'activation', 'selection', 'protected_existing_changed',
                                     'protected_existing_removed', 'unallowed_new', 'authority_digest',
                                     'ungranted_sdk', 'unsafe_writable', 'recovery_fence',
                                     'grant_inspected', 'task_sdk_repair_missing', 'grant_mapping',
                                     'grant_schema_supported', 'grant_protected_workspace_mapping',
                                     'grant_authorities_list', 'grant_sdk_baseline_list',
                                     'grant_writable_paths_list', 'grant_tests_list',
                                     'relay_path_valid', 'relay_task_binding', 'task_role_valid',
                                     'launch_contract_present', 'workers_ended', 'launch_evidence_valid',
                                     'repair_artifact_absent', 'receipt_valid', 'immutable_bindings',
                                     'scope_predicates_evaluated', 'generated_bindings_valid',
                                     'completed_checks_valid', 'completed_report_valid',
                                     'completed_metadata_present', 'completed_metadata_valid',
                                     'completed_envelope_missing', 'completed_envelope_matches',
                                     'completed_receipt_success', 'completed_error_receipt_valid',
                                     'completed_recovery_marker_valid', 'completed_recovery_eligible',
                                     'completed_recovery_sealed'} | {
            f'scope_{change}_{category}' for change in ('changed', 'removed', 'new')
            for category in ('core_task_output', 'core_other_control', 'sdk_authority', 'source_inventory',
                             'private_other', 'core_task_bound', 'core_task_unbound',
                             'control_host_policy_evidence', 'control_host_launch_evidence',
                             'control_host_timing_evidence', 'control_host_runtime_metadata',
                             'control_host_session_history', 'control_host_launch_bookkeeping', 'control_other')})
        self.assertTrue(gates['grant_schema'])
        self.assertTrue(gates['grant_inspected'])
        self.assertTrue(gates['relay_task_binding'])
        self.assertFalse(gates['receipt_valid'])
        self.assertFalse(gates['scope_predicates_evaluated'])
        self.assertTrue(all(type(value) in {bool, int} for value in gates.values()))

    def test_real_prepare_end_metadata_and_recovery_route_preserves_original_grant(self):
        from game_l10n.native_runtime import record_native_launch

        def cli(command, *args):
            stream = io.StringIO()
            with redirect_stdout(stream):
                self.assertEqual(main([command, '--workspace', str(self.work), *args]), 0)
            return json.loads(stream.getvalue())

        request = self.work / 'repair-request.json'
        request.write_text(json.dumps(self.request_for()), encoding='utf-8')
        prepared = cli('prepare-data-plane-task', '--worker-role', 'source_probe', '--purpose',
                       'extractor_preparation', '--sdk-request', str(request), '--output', self.arguments['output'])
        prior = self.work / prepared['relay_path']
        relay, task = _load_bound_data_plane_relay(self.work, prior)
        original_task, original_relay = (self.work / relay['task_path']).read_bytes(), prior.read_bytes()
        self.write_repair_scripts()
        record_native_launch(self.work, prior, event='capability-available')
        record_native_launch(self.work, prior, event='worker-started', task='worker-0',
                             worker_id='synthetic-worker', model=relay['launch_contract']['model'])
        (self.work / relay['expected_envelope']).write_text('{malformed', encoding='utf-8')
        sealed = cli('seal-data-plane-task', '--relay', prepared['relay_path'], '--worker-ended')
        self.assertEqual(sealed['status'], 'error')
        self.assertIn('malformed_response', sealed['issue_codes'])
        gates = cli('sdk-repair-scope-status', '--relay', prepared['relay_path'])
        self.assertTrue(gates['grant_schema'])
        self.assertTrue(gates['grant_inspected'])
        self.assertFalse(gates['task_sdk_repair_missing'])
        self.assertTrue(gates['grant_mapping'])
        for field in ('schema_supported', 'protected_workspace_mapping', 'authorities_list',
                      'sdk_baseline_list', 'writable_paths_list', 'tests_list'):
            self.assertTrue(gates['grant_' + field])
        self.assertTrue(gates['receipt_valid'])
        self.assertTrue(gates['immutable_bindings'])
        self.assertTrue(gates['scope_predicates_evaluated'])
        self.assertTrue(gates['generated_bindings_valid'])
        self.assertEqual(gates['protected_existing_changed'], 0)
        self.assertEqual(gates['unallowed_new'], 0)
        protected = self.work / 'input.bin'
        before = protected.read_bytes()
        protected.write_bytes(before + b'original-snapshot-drift')
        self.assertEqual(cli('sdk-repair-scope-status', '--relay', prepared['relay_path'])[
            'protected_existing_changed'], 1)
        with self.assertRaisesRegex(ConfigurationError, '^E_SDK_REPAIR_SCOPE_INVALID$'):
            prepare_repair(self.work, self.activation, {'recovery_relay': prepared['relay_path']},
                           output='.game-l10n/data-plane/blocked-recovery')
        protected.write_bytes(before)
        caller_request = self.work / '.game-l10n/caller-canonical.json'
        caller_request.write_text(json.dumps(self.request_for({'recovery_relay': prepared['relay_path']})),
                                  encoding='utf-8')
        self.assertEqual(cli('sdk-repair-scope-status', '--relay', prepared['relay_path'])['unallowed_new'], 1)
        self.assertEqual(main(['prepare-data-plane-task', '--workspace', str(self.work),
            '--worker-role', 'source_probe', '--purpose', 'extractor_preparation',
            '--sdk-request', caller_request.relative_to(self.work).as_posix(),
            '--output', '.game-l10n/data-plane/blocked-recovery']), 2)
        caller_request.unlink()
        recovery_request = '.game-l10n/core-recovery-request.json'
        cli('prepare-sdk-repair-recovery-request', '--relay', prepared['relay_path'], '--output', recovery_request)
        fresh = cli('prepare-data-plane-task', '--worker-role', 'source_probe', '--purpose',
                    'extractor_preparation', '--sdk-request', recovery_request,
                    '--output', '.game-l10n/data-plane/synthetic-recovery')
        _, fresh_task = _load_bound_data_plane_relay(self.work, self.work / fresh['relay_path'])
        self.assertEqual(fresh_task['sdk_repair']['writable_paths'], task['sdk_repair']['writable_paths'])
        self.assertEqual(fresh_task['sdk_repair']['tests'], task['sdk_repair']['tests'])
        self.assertEqual((self.work / relay['task_path']).read_bytes(), original_task)
        self.assertEqual(prior.read_bytes(), original_relay)

    def test_scope_type_gates_identify_each_missing_or_malformed_grant_field(self):
        task, prior, relay, _ = self.ended_repair()
        cases = [('missing', None, 'task_sdk_repair_missing'),
                 ('null', None, 'grant_mapping'), ('scalar', 'private-value', 'grant_mapping'),
                 ('schema', 'unsupported-private-schema', 'grant_schema_supported'),
                 ('protected_workspace', [], 'grant_protected_workspace_mapping'),
                 ('authorities', {}, 'grant_authorities_list'),
                 ('sdk_baseline', {}, 'grant_sdk_baseline_list'),
                 ('writable_paths', {}, 'grant_writable_paths_list'),
                 ('tests', {}, 'grant_tests_list')]
        for field, value, failed_gate in cases:
            candidate = deepcopy(task)
            if field == 'missing':
                candidate.pop('sdk_repair')
            elif field in {'null', 'scalar'}:
                candidate['sdk_repair'] = value
            else:
                candidate['sdk_repair'][field] = value
            with self.subTest(field=field):
                gates = self.scope_status(candidate, prior, relay)
                self.assertTrue(gates['relay_task_binding'])
                self.assertTrue(gates['grant_inspected'])
                self.assertEqual(gates['task_sdk_repair_missing'], field == 'missing')
                self.assertEqual(gates[failed_gate], field == 'missing')
                self.assertFalse(gates['grant_schema'])
                self.assertFalse(gates['scope_predicates_evaluated'])
                self.assertTrue(gates['receipt_valid'])
                self.assertTrue(gates['immutable_bindings'])
                self.assertTrue(all(type(child) in {bool, int} for child in gates.values()))

    def test_official_nonrepair_source_evidence_task_is_identified_without_private_output(self):
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(main(['sdk-repair-scope-status', '--workspace', str(self.work),
                                   '--relay', self.prior]), 1)
        gates = json.loads(output.getvalue())
        self.assertTrue(gates['relay_task_binding'])
        self.assertTrue(gates['grant_inspected'])
        self.assertTrue(gates['task_sdk_repair_missing'])
        self.assertFalse(gates['grant_mapping'])
        self.assertFalse(gates['grant_schema'])
        self.assertFalse(gates['scope_predicates_evaluated'])
        self.assertTrue(all(type(child) in {bool, int} for child in gates.values()))

    def repair_cli(self, command, *args, expected=0):
        stream = io.StringIO()
        with redirect_stdout(stream):
            code = main([command, '--workspace', str(self.work), *args])
        self.assertEqual(code, expected, stream.getvalue())
        return json.loads(stream.getvalue())

    def completed_missing_delivery(self):
        from game_l10n.native_runtime import record_native_launch

        request = self.work / 'repair-request.json'
        request.write_text(json.dumps(self.request_for()), encoding='utf-8')
        prepared = self.repair_cli('prepare-data-plane-task', '--worker-role', 'source_probe',
                                  '--purpose', 'extractor_preparation', '--sdk-request', str(request),
                                  '--output', self.arguments['output'])
        prior = self.work / prepared['relay_path']
        relay, task = _load_bound_data_plane_relay(self.work, prior)
        self.write_repair_scripts()
        record_native_launch(self.work, prior, event='capability-available')
        record_native_launch(self.work, prior, event='worker-started', task='worker-0',
                             worker_id='synthetic-completed-worker', model=relay['launch_contract']['model'])
        check_repair(self.work, task, prior)
        envelope = self.work / relay['expected_envelope']
        envelope.write_text('{malformed', encoding='utf-8')
        failed = self.repair_cli('seal-data-plane-task', '--relay', prepared['relay_path'], '--worker-ended')
        self.assertEqual(failed['status'], 'error')
        self.assertIn('malformed_response', failed['issue_codes'])
        # Model a worker whose artifact was completed but control delivery was
        # absent at hand-off. Only the synthetic fixture removes its bad envelope.
        envelope.unlink()
        return task, relay, prior, self.work / failed['receipt_path']

    def test_completed_repair_recovery_seals_without_rerunning_and_preserves_ended_evidence(self):
        from game_l10n.sdk_operations import operation_metadata

        task, relay, prior, receipt = self.completed_missing_delivery()
        original_receipt = receipt.read_bytes()
        immutable_paths = [prior, self.work / relay['task_path'], self.work / task['output_artifact'],
                           *(prior.parent / 'sdk-repair-checks' / ('0.' + suffix)
                             for suffix in ('success.json', 'task.json', 'log')),
                           self.work / '.game-l10n/sdk-activation.json']
        immutable = {path: path.read_bytes() for path in immutable_paths}
        gates = self.repair_cli('sdk-repair-scope-status', '--relay', str(prior))
        self.assertFalse(gates['repair_artifact_absent'])
        self.assertTrue(gates['receipt_valid'])
        self.assertTrue(gates['scope_predicates_evaluated'])
        self.assertTrue(gates['completed_checks_valid'])
        self.assertTrue(gates['completed_report_valid'])
        self.assertTrue(gates['completed_error_receipt_valid'])
        self.assertTrue(gates['completed_envelope_missing'])
        self.assertTrue(gates['completed_recovery_eligible'])
        with (patch('game_l10n.sdk_repair.subprocess.run', side_effect=AssertionError('must not rerun')),
              patch('game_l10n.sdk_operations.invoke_operation', side_effect=AssertionError('must not invoke SDK'))):
            recovered = self.repair_cli('recover-completed-sdk-repair-seal', '--relay', str(prior))
            self.assertTrue(recovered['completed_recovery_sealed'])
            self.assertTrue(recovered['completed_receipt_success'])
            self.assertTrue(recovered['completed_metadata_valid'])
            self.assertTrue(recovered['completed_envelope_matches'])
            first = receipt.read_bytes()
            self.assertTrue(self.repair_cli('recover-completed-sdk-repair-seal', '--relay', str(prior))[
                'completed_recovery_sealed'])
            self.assertEqual(receipt.read_bytes(), first)
        self.assertEqual((prior.parent / 'sdk-repair-ended-error-receipt.json').read_bytes(), original_receipt)
        self.assertEqual(immutable, {path: path.read_bytes() for path in immutable})
        self.assertEqual(operation_metadata(self.work, task), {
            'checks': 1, 'changed_files': 2, 'owner_activation_required': True, 'source_acceptance_granted': False})
        artifact = self.work / task['output_artifact']
        self.assertEqual(artifact.with_suffix('.sha256.txt').read_bytes(), sha256(artifact.read_bytes()).hexdigest().encode())
        self.assertTrue(all(type(value) in {bool, int} for value in recovered.values()))

    def test_completed_recovery_rejects_tampering_and_unrelated_writes_without_rechecking(self):
        task, relay, prior, receipt = self.completed_missing_delivery()
        root = prior.parent
        artifact = self.work / task['output_artifact']
        mutations = [artifact, root / 'sdk-repair-checks/0.success.json',
                     root / 'sdk-repair-checks/0.task.json', root / 'sdk-repair-checks/0.log',
                     self.work / 'tools/synthetic_adapter.py', receipt, self.work / 'input.bin']
        with (patch('game_l10n.sdk_repair.subprocess.run', side_effect=AssertionError('must not rerun')),
              patch('game_l10n.sdk_operations.invoke_operation', side_effect=AssertionError('must not invoke SDK'))):
            for path in mutations:
                original = path.read_bytes()
                path.write_bytes(original + b'\n# tampered synthetic evidence')
                with self.subTest(path=path.name):
                    failed = self.repair_cli('recover-completed-sdk-repair-seal', '--relay', str(prior), expected=1)
                    self.assertFalse(failed['completed_recovery_sealed'])
                    self.assertFalse((root / 'sdk-repair-ended-error-receipt.json').exists())
                path.write_bytes(original)
            additions = [(artifact.with_suffix('.sdk-metadata.json'), '{}'),
                         (artifact.with_suffix('.sha256.txt'), 'not-the-artifact-digest'),
                         (self.work / task['output_envelope'], '{}'),
                         (self.work / '.game-l10n/unrelated-control.json', '{}')]
            for path, body in additions:
                path.write_text(body, encoding='utf-8')
                with self.subTest(addition=path.name):
                    failed = self.repair_cli('recover-completed-sdk-repair-seal', '--relay', str(prior), expected=1)
                    self.assertFalse(failed['completed_recovery_sealed'])
                    self.assertFalse((root / 'sdk-repair-completed-seal-recovery.json').exists())
                path.unlink()
        final = self.repair_cli('sdk-repair-scope-status', '--relay', str(prior))
        self.assertTrue(final['completed_recovery_eligible'])
        self.assertFalse(final['completed_recovery_sealed'])

    def test_drift_classification_partitions_one_changed_four_new_without_admitting_reports(self):
        policy = self.work / '.game-l10n/native/omp-isolation-events.jsonl'
        policy.write_text('', encoding='utf-8')
        task, prior, relay, _ = self.ended_repair()
        policy.write_text('{"role":"worker","issue_code":"isolation_policy_denied"}\n', encoding='utf-8')
        additions = [prior.parent / 'worker-extra-report.json',
                     self.work / '.game-l10n/unbound-control.json',
                     self.work / 'segments.jsonl', self.work / 'unbound-private.txt']
        for path in additions:
            path.write_text('{}', encoding='utf-8')
        gates = self.scope_status(task, prior, relay)
        self.assertEqual(gates['protected_existing_changed'], 1)
        self.assertEqual(gates['unallowed_new'], 4)
        self.assertEqual(gates['scope_changed_core_other_control'], 1)
        self.assertEqual(gates['scope_changed_control_host_policy_evidence'], 1)
        self.assertEqual(gates['scope_new_core_task_output'], 1)
        self.assertEqual(gates['scope_new_core_task_unbound'], 1)
        self.assertEqual(gates['scope_new_core_task_bound'], 0)
        self.assertEqual(gates['scope_new_core_other_control'], 1)
        self.assertEqual(gates['scope_new_source_inventory'], 1)
        self.assertEqual(gates['scope_new_private_other'], 1)
        for change, total in [('changed', 'protected_existing_changed'), ('removed', 'protected_existing_removed'),
                              ('new', 'unallowed_new')]:
            self.assertEqual(sum(gates[f'scope_{change}_{category}'] for category in (
                'core_task_output', 'core_other_control', 'sdk_authority', 'source_inventory', 'private_other')), gates[total])
        with self.assertRaisesRegex(ConfigurationError, '^E_SDK_REPAIR_SCOPE_INVALID$'):
            validate_repair(self.work, task)
        policy.unlink()
        removed = self.scope_status(task, prior, relay)
        self.assertEqual(removed['scope_removed_core_other_control'], 1)
        self.assertEqual(removed['scope_removed_control_host_policy_evidence'], 1)
        self.assertTrue(all(type(value) in {bool, int} for value in removed.values()))

    def test_drift_authority_precedence_and_source_inventory_changes_remain_protected(self):
        task, prior, relay, _ = self.ended_repair()
        for name, category in [('.game-l10n/sdk-activation.json', 'sdk_authority'),
                               ('input.bin', 'source_inventory')]:
            path = self.work / name
            original = path.read_bytes()
            path.write_bytes(original + b'\n')
            with self.subTest(category=category):
                gates = self.scope_status(task, prior, relay)
                self.assertEqual(gates['protected_existing_changed'], 1)
                self.assertEqual(gates['scope_changed_' + category], 1)
                self.assertEqual(gates['scope_changed_core_other_control'], 0)
                with self.assertRaises(ConfigurationError):
                    validate_repair(self.work, task)
            path.write_bytes(original)

    def test_real_host_source_worker_hooks_checker_and_sealer_stay_in_exact_generated_scope(self):
        import os
        import shutil
        import game_l10n.sdk_repair as repair_module
        from game_l10n.native_runtime import native_runtime
        from game_l10n.omp_session import _control_runtime_root

        runtime = shutil.which('node') or shutil.which('bun')
        if runtime is None:
            self.skipTest('Node-compatible runtime is required for the production lifecycle hook')
        launch = _control_runtime_root(self.work) / ('a' * 32)
        launch.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, launch.parent)
        (launch / 'sessions').mkdir()
        operator = launch / 'operator.json'
        operator.write_text(json.dumps({'task': {'perCallModelAllow': []}}), encoding='utf-8')
        selectors = sorted(set(native_runtime(self.work, required=True)['models'].values()))
        models = [{'provider': value.partition('/')[0], 'id': value.partition('/')[2]} for value in selectors]
        options = {'workspace': str(self.work), 'python': sys.executable, 'directory': str(launch),
                   'operator': str(operator), 'models': models,
                   'source': str(Path(repair_module.__file__).resolve().parents[1]),
                   'template': Path(repair_module.__file__).with_name('templates').joinpath('omp-prompt-isolation.mjs').as_uri(),
                   'policy': Path(repair_module.__file__).with_name('templates').joinpath('omp-host-policy.mjs').as_uri()}
        script = 'const options = ' + json.dumps(options) + ';\n' + r'''
const {readFileSync, writeFileSync, appendFileSync, writeSync} = require('node:fs');
const {spawnSync} = require('node:child_process');
const path = require('node:path');
(async () => {
  const {default: bootstrap} = await import(options.template);
  const {captureOperatorConfigs} = await import(options.policy);
  let catalog = options.models;
  const executeCore = async argv => {
    const result = spawnSync(argv[0], argv.slice(1), {encoding: 'utf8',
      env: {...process.env, PYTHONPATH: options.source}});
    if (result.status !== 0) throw new Error(result.stderr || result.stdout || 'Core hook command failed');
    return {code: result.status, killed: Boolean(result.signal), stdout: result.stdout};
  };
  const create = () => {
    const handlers = new Map();
    const tools = new Map();
    const chain = new Proxy(function() {}, {get: () => chain, apply: () => chain});
    const pi = {zod: chain, registerFlag() {}, getFlag: () => options.workspace,
      registerTool: definition => tools.set(definition.name, definition),
      getAllTools: () => [...tools.values()], getActiveTools: () => [...tools.keys()],
      on(name, callback) { const callbacks = handlers.get(name) ?? []; callbacks.push(callback); handlers.set(name, callbacks); },
      exec: (executable, argv) => executeCore([executable, ...argv])};
    bootstrap(pi);
    return {tools, async emit(name, event, ctx) {
      let decision;
      for (const callback of handlers.get(name) ?? []) decision = await callback(event, ctx) ?? decision;
      return decision;
    }};
  };
  const context = (agent, model = catalog[0]) => ({agent, model, cwd: options.workspace,
    sessionManager: {getSessionId: () => agent.kind === 'main' ? 'FixtureRoot:1' : agent.id + ':session'},
    modelRegistry: {getAll: () => catalog}});
  const root = create();
  const rootContext = context({kind: 'main', depth: 0, id: 'FixtureRoot'});
  process.env.PARR0T_OMP_CONTROL_DIRECTORY = options.directory;
  captureOperatorConfigs(rootContext, ['bun', 'fixture', '--config', options.operator]);
  await root.emit('session_start', {}, rootContext);
  const policyRead = {toolName: 'read', input: {path: 'cfg://modelRoles'},
    content: [{type: 'text', text: JSON.stringify({selected: catalog[0].provider + '/' + catalog[0].id})}]};
  await root.emit('tool_result', policyRead, rootContext);
  for (let index = 0; index < 3; index++) writeFileSync(path.join(options.directory, 'sessions', `root-${index}.jsonl`), 'registered\n');
  writeSync(1, JSON.stringify({ready: true, policy: process.env.PARR0T_OMP_MODEL_POLICY_FINGERPRINT}) + '\n');
  const next = JSON.parse(readFileSync(0, 'utf8'));
  const relay = JSON.parse(readFileSync(next.relay, 'utf8'));
  const selected = catalog.find(model => model.provider + '/' + model.id === relay.launch_contract.model);
  if (!selected) throw new Error('worker model is not an exact host catalog identity');
  const policy = process.env.PARR0T_OMP_MODEL_POLICY_FINGERPRINT;
  catalog = [...catalog].reverse();
  await root.emit('session_start', {}, rootContext);
  await root.emit('tool_result', policyRead, rootContext);
  for (let depth = 1; depth <= 3; depth++) {
    const repeated = create();
    const ctx = context({kind: 'sub', depth, id: `FixtureNested${depth}`}, selected);
    await repeated.emit('session_start', {}, ctx);
    await repeated.emit('tool_result', {...policyRead, content: [{type: 'text', text: 'child must not replace root policy'}]}, ctx);
  }
  if (policy !== process.env.PARR0T_OMP_MODEL_POLICY_FINGERPRINT) throw new Error('child replaced root policy identity');
  const parent = create();
  const child = create();
  const parentContext = context({kind: 'sub', depth: 1, id: 'FixtureRelay'}, selected);
  const childContext = context({kind: 'sub', depth: 2, id: 'FixtureRelay.worker', parentId: 'FixtureRelay'}, selected);
  await parent.emit('session_start', {}, parentContext);
  await child.emit('session_start', {}, childContext);
  const marker = 'PARR0T_OMP_RELAY=' + path.relative(options.workspace, next.relay).split(path.sep).join('/');
  await parent.emit('before_agent_start', {prompt: marker, systemPrompt: []}, parentContext);
  const reservation = await parent.emit('tool_call', {toolName: 'task', toolCallId: 'fixture',
    input: {tasks: [{task: 'PARR0T_OMP_TASK=worker-0', model: relay.launch_contract.model}]}}, parentContext);
  if (reservation?.block) throw new Error(reservation.reason);
  await child.emit('before_agent_start', {prompt: marker + '\nPARR0T_OMP_TASK=worker-0', systemPrompt: []}, childContext);
  const check = [options.python, '-B', '-m', 'game_l10n.cli', 'check-extractor-preparation',
    '--workspace', options.workspace, '--relay', next.relay];
  const decision = await child.emit('tool_call', {toolName: 'parr0t_process', input: {argv: check}}, childContext);
  if (decision?.block) throw new Error(decision.reason);
  const checked = await child.tools.get('parr0t_process').execute('check', {argv: check}, undefined, undefined, childContext);
  if (checked.isError) throw new Error('registered checker process failed');
  await child.emit('agent_end', {}, childContext);
  await parent.emit('agent_end', {}, parentContext);
  for (let index = 0; index < 3; index++) appendFileSync(path.join(options.directory, 'sessions', `root-${index}.jsonl`), 'child registered\n');
  for (let index = 0; index < 6; index++) writeFileSync(path.join(options.directory, 'sessions', `child-${index}.jsonl`), 'child finished\n');
})().catch(error => { console.error(error.message); process.exitCode = 1; });
'''
        request = self.work / 'repair-request.json'
        request.write_text(json.dumps(self.request_for()), encoding='utf-8')
        environment = {**os.environ, 'PARR0T_OMP_OPERATOR_CONFIGS': json.dumps([str(operator)])}
        process = subprocess.Popen([runtime, '--eval', script], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, text=True, env=environment)
        try:
            line = process.stdout.readline()
            if not line:
                self.fail(process.stderr.read())
            ready = json.loads(line)
            self.assertTrue(ready['ready'])
            with patch.dict(os.environ, {'PARR0T_OMP_OPERATOR_CONFIGS': json.dumps([str(operator)]),
                                         'PARR0T_OMP_MODEL_POLICY_FINGERPRINT': ready['policy']}):
                configure_native_runtime(self.work, 'omp', {}, omp_isolation='prompt')
                prepared = self.repair_cli('prepare-data-plane-task', '--worker-role', 'source_probe',
                                          '--purpose', 'extractor_preparation', '--sdk-request', str(request),
                                          '--output', self.arguments['output'])
                prior = self.work / prepared['relay_path']
                relay, task = _load_bound_data_plane_relay(self.work, prior)
                original_task = (self.work / relay['task_path']).read_bytes()
                original_models = (self.work / '.game-l10n/native/host-models.json').read_bytes()
                original_models_mtime = (self.work / '.game-l10n/native/host-models.json').stat().st_mtime_ns
                self.write_repair_scripts()
                stdout, stderr = process.communicate(json.dumps({'relay': str(prior)}), timeout=20)
                self.assertEqual(process.returncode, 0, stdout + stderr)
                sealed = self.repair_cli('seal-data-plane-task', '--relay', str(prior), '--worker-ended')
                self.assertEqual(sealed['status'], 'success')
                self.assertEqual(sealed['issue_codes'], [])
                gates = self.repair_cli('sdk-repair-scope-status', '--relay', str(prior))
                self.assertTrue(gates['generated_bindings_valid'])
                self.assertTrue(gates['completed_checks_valid'])
                self.assertTrue(gates['completed_report_valid'])
                self.assertTrue(gates['completed_receipt_success'])
                self.assertEqual(gates['protected_existing_changed'], 0)
                self.assertEqual(gates['protected_existing_removed'], 0)
                self.assertEqual(gates['unallowed_new'], 0)
                self.assertEqual((self.work / relay['task_path']).read_bytes(), original_task)
                self.assertEqual((self.work / '.game-l10n/native/host-models.json').read_bytes(), original_models)
                self.assertEqual((self.work / '.game-l10n/native/host-models.json').stat().st_mtime_ns, original_models_mtime)
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate()

    def test_guard_registration_reuses_exact_bytes_and_rejects_conflicting_existing_proof(self):
        import shutil
        import game_l10n.sdk_repair as repair_module
        from game_l10n.omp_session import _control_runtime_root

        runtime = shutil.which('node') or shutil.which('bun')
        if runtime is None:
            self.skipTest('Node-compatible runtime is required for the production guard producer')
        directory = _control_runtime_root(self.work)
        first, second = directory / ('b' * 32), directory / ('c' * 32)
        first.mkdir(parents=True)
        second.mkdir()
        self.addCleanup(shutil.rmtree, directory)
        options = {'workspace': str(self.work), 'first': str(first), 'second': str(second),
                   'template': Path(repair_module.__file__).with_name('templates').joinpath('omp-isolation-guard.mjs').as_uri()}
        script = 'const options = ' + json.dumps(options) + ';\n' + r'''
const {readFileSync, writeFileSync} = require('node:fs');
const {createHash} = require('node:crypto');
const path = require('node:path');
(async () => {
  const {default: bootstrap} = await import(options.template);
  const callbacks = new Map();
  const tools = new Map();
  const chain = new Proxy(function() {}, {get: () => chain, apply: () => chain});
  const pi = {zod: chain, registerFlag() {}, getFlag: () => options.workspace,
    registerTool: definition => tools.set(definition.name, definition),
    getAllTools: () => [...tools.values()], getActiveTools: () => [...tools.keys()],
    on: (name, callback) => callbacks.set(name, callback), exec: async () => ({code: 0, stdout: '{}'})};
  bootstrap(pi);
  const context = session => ({cwd: options.workspace, agent: {kind: 'main', depth: 0, id: session},
    sessionManager: {getSessionId: () => session}, shutdown: async () => {},
    model: {provider: 'fixture', id: 'guard-model'},
    modelRegistry: {getAll: () => [{provider: 'fixture', id: 'guard-model'}]}});
  const proofPath = session => path.join(options.workspace, '.game-l10n/native/omp-isolation',
    createHash('sha256').update(session).digest('hex') + '.json');
  const firstContext = context('FixtureGuard:1');
  process.env.PARR0T_OMP_CONTROL_DIRECTORY = options.first;
  await callbacks.get('session_start')({}, firstContext);
  const proof = proofPath('FixtureGuard:1');
  const original = readFileSync(proof, 'utf8');
  await callbacks.get('session_start')({}, firstContext);
  const same = readFileSync(proof, 'utf8') === original;
  const conflict = JSON.parse(original);
  conflict.process_id += 1;
  const frozen = JSON.stringify(conflict) + '\n';
  writeFileSync(proof, frozen);
  let rejected = false;
  try { await callbacks.get('session_start')({}, firstContext); } catch { rejected = true; }
  const immutable = readFileSync(proof, 'utf8') === frozen;
  process.env.PARR0T_OMP_CONTROL_DIRECTORY = options.second;
  await callbacks.get('session_start')({}, context('FixtureGuard:2'));
  const fresh = JSON.parse(readFileSync(proofPath('FixtureGuard:2'), 'utf8'));
  console.log(JSON.stringify({same_bytes_reused: same, conflict_rejected: rejected,
    old_binding_preserved: immutable && readFileSync(proof, 'utf8') === frozen,
    independent_root_registered: fresh.session_id === 'FixtureGuard:2' && fresh.process_id === process.pid}));
})().catch(error => { console.error(error.message); process.exitCode = 1; });
'''
        process = subprocess.run([runtime, '--eval', script], capture_output=True, text=True, timeout=10)
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        self.assertEqual(json.loads(process.stdout), {'same_bytes_reused': True, 'conflict_rejected': True,
                                                     'old_binding_preserved': True, 'independent_root_registered': True})

    def test_legacy_host_session_history_and_registration_drift_are_not_retroactively_exempted(self):
        directory = self.work / '.game-l10n/omp-control' / ('d' * 32)
        sessions = directory / 'sessions'
        sessions.mkdir(parents=True)
        history = sessions / 'root.jsonl'
        ready, launch = directory / 'ready.json', directory / 'launch.json'
        for path in (history, ready, launch):
            path.write_text('{}\n', encoding='utf-8')
        task, prior, relay, _ = self.ended_repair()
        for path in (history, ready, launch):
            with path.open('a', encoding='utf-8') as stream:
                stream.write('{}\n')
        (sessions / 'new-child.jsonl').write_text('{}\n', encoding='utf-8')
        gates = self.scope_status(task, prior, relay)
        self.assertEqual(gates['protected_existing_changed'], 3)
        self.assertEqual(gates['unallowed_new'], 1)
        self.assertEqual(gates['scope_changed_control_host_session_history'], 1)
        self.assertEqual(gates['scope_changed_control_host_policy_evidence'], 1)
        self.assertEqual(gates['scope_changed_control_host_launch_bookkeeping'], 1)
        self.assertEqual(gates['scope_new_control_host_session_history'], 1)
        with self.assertRaisesRegex(ConfigurationError, '^E_SDK_REPAIR_SCOPE_INVALID$'):
            validate_repair(self.work, task)



if __name__ == '__main__':
    unittest.main()
