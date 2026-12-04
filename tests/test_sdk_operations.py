from contextlib import redirect_stdout
import io
from types import SimpleNamespace
from hashlib import sha256
import json
from pathlib import Path
import struct
import tempfile
import unittest

from game_l10n.cli import main, cmd_check_extractor_preparation, _sealed_sdk_operation
from game_l10n.control_plane import establish_control_plane_entry
from game_l10n.native_runtime import configure_native_runtime
from game_l10n.errors import ConfigurationError
from game_l10n.sdk_operations import (
    bind_operation, bind_task_operation, invoke_operation, operation_metadata, prepare_operation, seal_operation,
    validate_metadata,
)
from game_l10n.workspace import initialize_workspace, load_config, record_sdk_activation, record_sdk_selection


# The runner parses and applies a real length-prefixed format, independently
# recomputes its expected bytes, and exposes counts rather than translated text.
RUNNER = '''import argparse, json, struct
from hashlib import sha256
from pathlib import Path
p = argparse.ArgumentParser()
p.add_argument('--core-src', required=True)
p.add_argument('--request', required=True)
p.add_argument('--result', required=True)
a = p.parse_args()
r = json.loads(Path(a.request).read_bytes())
w = Path(r['workspace'])
data = r['payload']
phase = r['phase']
if phase == 'prepare':
    result = {'payload': data, 'standalone': True, 'artifact_name': 'synthetic-audit.json', 'requirements': []}
elif phase == 'bind-task':
    result = {'payload': data, 'requirements': [], 'inspection_assets': []}
else:
    original = (w / data['input']).read_bytes()
    assert sha256(original).hexdigest() == data['sha256']
    size = struct.unpack('<I', original[:4])[0]
    assert len(original) == size + 4
    text = original[4:].decode('utf-8')
    translated = text.upper().encode('utf-8')
    expected = struct.pack('<I', len(translated)) + translated
    artifact = w / r['task']['output_artifact']
    output = artifact.with_suffix('.applied.bin')
    report = {'task_id': r['task']['task_id'], 'source_sha256': data['sha256'],
              'output_sha256': sha256(expected).hexdigest(), 'source_codepoints': len(text)}
    if phase == 'run':
        output.write_bytes(expected)
        artifact.write_text(json.dumps(report), encoding='utf-8')
        result = {'checks': 1, 'cases': 1}
    else:
        assert phase == 'validate'
        assert output.read_bytes() == expected
        assert json.loads(artifact.read_bytes()) == report
        assert (w / data['input']).read_bytes() == original
        result = {'status': 'verified', 'counts': {'source_codepoints': len(text), 'output_bytes': len(expected)}}
Path(a.result).write_text(json.dumps({'schema': 'parr0t.sdk-operation-result.v1',
                                    'request_id': r['request_id'], 'data': result}), encoding='utf-8')
'''


class SdkOperationTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        root = Path(self.directory.name).resolve()
        self.work, self.sdk = root / 'work', root / 'sdk'
        self.sdk.mkdir()
        (self.sdk / 'implementation.py').write_text(RUNNER, encoding='utf-8')
        game = root / 'game'
        game.mkdir()
        initialize_workspace(self.work, self.sdk, game_roots=[game], git_choice='disabled')
        establish_control_plane_entry(self.work)
        record_sdk_selection(self.work, 'private-new', target_engine='synthetic', target_version='1')
        for name in ('pack.py', 'unpack.py', 'operation.py'):
            (self.work / 'tools' / name).write_text(RUNNER, encoding='utf-8')
        (self.work / 'tools/sdk-operations.json').write_text(json.dumps({
            'schema': 'parr0t.sdk-operations.v1', 'runner': 'tools/operation.py', 'operations': ['format-audit'],
            'metadata_categories': ['verified'],
        }), encoding='utf-8')
        self.activation = record_sdk_activation(self.work, runtime_root=self.sdk)
        text = 'Synthetic café \u4e00'
        self.source = struct.pack('<I', len(text.encode())) + text.encode()
        (self.work / 'input.bin').write_bytes(self.source)
        self.request = {'operation': 'format-audit', 'payload': {
            'input': 'input.bin', 'sha256': sha256(self.source).hexdigest(),
        }}

    def test_activated_runner_parses_applies_validates_and_seals_counts(self):
        options = prepare_operation(self.work, self.activation, self.request, {})
        artifact = '.game-l10n/' + options['artifact_name']
        task = {'task_id': 'synthetic-task', 'sdk_activation': self.activation,
                'sdk_operation': options['binding'], 'output_artifact': artifact}
        updates = bind_task_operation(self.work, self.activation, options['binding'], task, [])
        task['sdk_operation'] = updates['binding']
        self.assertEqual(invoke_operation(self.work, self.activation, task['sdk_operation'], 'run', task=task),
                         {'checks': 1, 'cases': 1})
        metadata = seal_operation(self.work, task, [artifact])
        expected = 'SYNTHETIC CAFÉ \u4e00'.encode()
        self.assertEqual((self.work / artifact).with_suffix('.applied.bin').read_bytes(),
                         struct.pack('<I', len(expected)) + expected)
        self.assertEqual((self.work / 'input.bin').read_bytes(), self.source)
        self.assertEqual(metadata, {'status': 'verified', 'counts': {
            'source_codepoints': len('Synthetic café \u4e00'), 'output_bytes': len(expected) + 4,
        }})
        self.assertEqual(operation_metadata(self.work, task), metadata)
        (self.work / artifact).write_text('{}')
        with self.assertRaisesRegex(ConfigurationError, 'CAPABILITY_REQUIRED'):
            operation_metadata(self.work, task)

    def test_changed_or_missing_bound_implementation_never_reexecutes(self):
        operation = bind_operation(self.work, self.activation, self.request)
        runner = self.work / 'tools/operation.py'
        runner.write_text(RUNNER + '\nraise RuntimeError("must not execute")\n', encoding='utf-8')
        with self.assertRaises(ConfigurationError):
            invoke_operation(self.work, self.activation, operation, 'run', task={})
        self.assertFalse((self.work / '.game-l10n/sdk-operations').exists())
        runner.write_text(RUNNER, encoding='utf-8')
        (self.work / 'tools/sdk-operations.json').unlink()
        with self.assertRaisesRegex(ConfigurationError, 'CAPABILITY_REQUIRED'):
            bind_operation(self.work, self.activation, self.request)

    def test_semantic_output_cannot_be_exposed_as_metadata(self):
        with self.assertRaises(ConfigurationError):
            validate_metadata({'status': 'Synthetic player text!'} )
        with self.assertRaises(ConfigurationError):
            validate_metadata({'count': -1})

    def test_current_core_seals_sdk_operation_on_its_deterministic_task_lifecycle(self):
        configure_native_runtime(self.work, 'omp', {}, omp_isolation='prompt')
        config = load_config(self.work)
        config['extractor_requirements'] = {
            'required_capabilities': ['format-audit'], 'required_formats': ['length-prefixed-utf8'],
            'source_metadata': {'engine': 'synthetic', 'version': '1'},
        }
        (self.work / 'game-l10n.json').write_text(json.dumps(config), encoding='utf-8')
        request_path = self.work / 'sdk-request.json'
        request_path.write_text(json.dumps(self.request), encoding='utf-8')
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(main([
                'prepare-data-plane-task', '--workspace', str(self.work), '--worker-role', 'source_probe',
                '--purpose', 'extractor_preparation', '--prepare-display-inventory',
                '--verify-prepared-display-drivers', '--sdk-request', str(request_path),
            ]), 0)
        prepared = json.loads(output.getvalue())
        relay = self.work / prepared['relay_path']
        before = (self.work / json.loads(relay.read_bytes())['task_path']).read_bytes()
        with redirect_stdout(io.StringIO()):
            self.assertEqual(cmd_check_extractor_preparation(SimpleNamespace(workspace=str(self.work), relay=str(relay))), 0)
        task, metadata, _ = _sealed_sdk_operation(self.work, relay)
        self.assertEqual(metadata['status'], 'verified')
        self.assertEqual(metadata['counts']['source_codepoints'], len('Synthetic café \u4e00'))
        self.assertEqual((self.work / json.loads(relay.read_bytes())['task_path']).read_bytes(), before)
