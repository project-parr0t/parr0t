"""Synthetic consumer tests for prompt-based and guarded, no-history OMP launches."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from game_l10n import omp_session
from game_l10n.cli import main as core_main
from game_l10n.errors import ConfigurationError
from game_l10n.control_plane import (
    CONTROL_STATE_PATH, initial_control_plane_state, suspend_control_plane, control_plane_state,
)
from game_l10n.framework_session import change_framework_mode, framework_session_state
from game_l10n.user_request import record_user_request, user_request_binding, USER_REQUEST_PATH
from tests.framework_approval_fixture import issue_approval
from game_l10n.native_runtime import RUNTIME_PATH, RUNTIME_SCHEMA
from game_l10n.store import stable_hash


class OmpSessionTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.workspace = Path(self.temporary.name) / "synthetic \ud55c\uae00 & $ workspace"
        self.workspace.mkdir()
        self.runtime_temp = patch.object(omp_session.tempfile, "gettempdir", return_value=self.temporary.name)
        self.runtime_temp.start()
        self.addCleanup(self.runtime_temp.stop)
        (self.workspace / "game-l10n.json").write_text("{}", encoding="utf-8")
        self.model = "provider/exact-model@upstream/route:high"
        self.original_request = (
            "SYNTHETIC REQUEST \uac00\u2603: keep usable existing locale; supplement fonts.\r\n"
            "SYNTHETIC UI images, context, independent inventories, reviews, recoverable patch.\n"
            "SYNTHETIC fallback fixture/reviewer@route:high; 2 total calls; no install or launch.\n"
        ).encode("utf-8")
        source = self.workspace / "initial-request.txt"
        source.write_bytes(self.original_request)
        self.request = record_user_request(
            self.workspace, source, user_requested=True, text_free_confirmed=True,
        )
        source.unlink()
        self.which = patch.object(omp_session.shutil, "which", return_value="C:/synthetic tools/omp.exe")
        self.which.start()
        self.addCleanup(self.which.stop)
        self.windows_os = Mock(wraps=os)
        self.windows_os.name = "nt"
        self.windows_os.environ = os.environ

    def plan(self, mode="workspace", *, guarded=False):
        return omp_session._plan_command(self.workspace, self.model, mode, guarded=guarded)

    def write_registration(self, command, environment, *, guarded, overrides=None):
        directory = Path(environment["PARR0T_OMP_CONTROL_DIRECTORY"])
        extension = Path(command[command.index("--trusted-extension") + 1])
        proof = {
            "schema": "parr0t.omp-control-ready.v1", "launch_id": directory.name,
            "process_id": 456, "session_id": "fresh-session:1",
            "guard_sha256" if guarded else "helper_sha256":
                omp_session.sha256(extension.read_bytes()).hexdigest(),
            "framework_tool": "parr0t_framework_mode",
            "process_tool": "parr0t_exec" if guarded else "parr0t_process",
        }
        proof.update(overrides or {})
        (directory / "ready.json").write_text(json.dumps(proof), encoding="utf-8")

    def rotation(self):
        state = suspend_control_plane(self.workspace, source_exposed=True)
        return patch.object(omp_session, "control_plane_state", return_value=state)

    def test_workspace_pending_and_ready_entry(self):
        self.plan()
        with patch.object(omp_session, "control_plane_entry_state", return_value={"status": "ready"}):
            self.plan()
        with self.assertRaisesRegex(ValueError, "ROTATION_REQUIRED"):
            self.plan("rotation")
        with self.rotation():
            with self.assertRaisesRegex(ValueError, "use --mode rotation"):
                self.plan()
            self.plan("rotation")

    def test_rotation_requires_canonical_handoff(self):
        state = suspend_control_plane(self.workspace, source_exposed=True)
        (self.workspace / omp_session.CONTROL_HANDOFF_PATH).unlink()
        with patch.object(omp_session, "control_plane_state", return_value=state):
            with self.assertRaisesRegex(ConfigurationError, "HANDOFF_REQUIRED"):
                self.plan("rotation")

    def test_preview_preserves_bound_launch_arguments_without_side_effects(self):
        before = set(self.workspace.rglob("*"))
        output = io.StringIO()
        with patch.object(omp_session.subprocess, "Popen") as spawn, redirect_stdout(output):
            code = omp_session.main(["--workspace", str(self.workspace), "--model", self.model,
                                     "--mode", "workspace", "--print-command"])
        self.assertEqual(code, 0)
        spawn.assert_not_called()
        self.assertEqual(before, set(self.workspace.rglob("*")))
        command = json.loads(output.getvalue())
        self.assertEqual(command[0], "C:/synthetic tools/omp.exe")
        self.assertEqual(command[command.index("--cwd") + 1], str(self.workspace.resolve()))
        self.assertEqual(command[command.index("--model") + 1], self.model)
        self.assertIn("--no-prewalk", command)
        self.assertIn("--no-title", command)
        extension = Path(command[command.index("--trusted-extension") + 1])
        self.assertEqual(extension.name, "omp-prompt-isolation.mjs")
        self.assertTrue(extension.is_file())
        self.assertEqual(command[command.index("--parr0t-workspace") + 1], str(self.workspace.resolve()))
        self.assertNotIn("--continue", command)
        self.assertNotIn("--resume", command)
        self.assertEqual(Path(command[-1][1:]).read_bytes(), self.original_request)
        self.assertFalse(Path(command[command.index("--session-dir") + 1]).is_relative_to(self.workspace.resolve()))

    def test_guarded_preview_preserves_strict_arguments(self):
        before = set(self.workspace.rglob("*"))
        output = io.StringIO()
        with patch.object(omp_session.subprocess, "Popen") as spawn, redirect_stdout(output):
            code = omp_session.main(["--workspace", str(self.workspace), "--model", self.model,
                                     "--mode", "workspace", "--guarded", "--print-command"])
        self.assertEqual(code, 0)
        spawn.assert_not_called()
        self.assertEqual(before, set(self.workspace.rglob("*")))
        command = json.loads(output.getvalue())
        extension = Path(command[command.index("--trusted-extension") + 1])
        self.assertTrue(extension.is_file())
        self.assertEqual(extension.name, "omp-isolation-guard.mjs")
        self.assertEqual(command.count("--trusted-extension"), 1)
        self.assertEqual(command[command.index("--parr0t-workspace") + 1], str(self.workspace.resolve()))

    def test_core_entry_cli_is_available_before_entry_and_preserves_exact_thinking(self):
        before = set(self.workspace.rglob("*"))
        for guarded in (False, True):
            output = io.StringIO()
            with patch.object(omp_session.subprocess, "Popen") as spawn, redirect_stdout(output):
                code = core_main([
                    "omp-session", "--workspace", str(self.workspace), "--model", self.model,
                    "--thinking", "high", "--print-command",
                ] + (["--guarded"] if guarded else []))
            self.assertEqual(code, 0)
            command = json.loads(output.getvalue())
            self.assertEqual(command[command.index("--model") + 1], self.model)
            self.assertEqual(command[command.index("--thinking") + 1], "high")
            self.assertEqual(Path(command[-1][1:]).read_bytes(), self.original_request)
            spawn.assert_not_called()
        self.assertEqual(before, set(self.workspace.rglob("*")))

    def test_core_entry_does_not_spawn_without_original_request(self):
        (self.workspace / USER_REQUEST_PATH).unlink()
        with patch.object(omp_session.subprocess, "Popen") as spawn, redirect_stderr(io.StringIO()):
            self.assertEqual(core_main([
                "omp-session", "--workspace", str(self.workspace),
                "--model", self.model, "--foreground",
            ]), 2)
        spawn.assert_not_called()

    def test_operator_cli_config_survives_official_controller_entry_without_global_mutation(self):
        selected = self.workspace / "operator-models.json"
        selected.write_text(json.dumps({"modelRoles": {"synthetic-selected": self.model}}), encoding="utf-8")
        original = selected.read_bytes()
        with patch.dict(os.environ, {"PARR0T_OMP_OPERATOR_CONFIGS": json.dumps([str(selected)])}):
            command, _, _ = self.plan()
        self.assertEqual(command[command.index("--config") + 1], str(selected.resolve()))
        self.assertEqual(selected.read_bytes(), original)
        selected.unlink()
        with patch.dict(os.environ, {"PARR0T_OMP_OPERATOR_CONFIGS": json.dumps([str(selected)])}), \
                patch.object(omp_session.subprocess, "Popen") as spawn:
            with self.assertRaisesRegex(ValueError, "E_OMP_OPERATOR_CONFIG_INVALID"):
                omp_session._launch(self.workspace, self.model, foreground=True)
            spawn.assert_not_called()

    def test_default_entry_preserves_checkpoint_isolation_without_old_host_registration(self):
        target = self.workspace / RUNTIME_PATH
        target.parent.mkdir(parents=True, exist_ok=True)
        for isolation in ("guarded", "prompt", None):
            with self.subTest(isolation=isolation):
                checkpoint = {
                    "schema": RUNTIME_SCHEMA, "host": "omp", "models": {},
                    "control_generation": 0,
                }
                if isolation is not None:
                    checkpoint["omp_isolation"] = isolation
                checkpoint["fingerprint"] = stable_hash(checkpoint)
                target.write_text(json.dumps(checkpoint), encoding="utf-8")
                before = target.read_bytes()
                output = io.StringIO()
                with patch.object(omp_session.subprocess, "Popen") as spawn, redirect_stdout(output):
                    code = core_main([
                        "omp-session", "--workspace", str(self.workspace),
                        "--model", self.model, "--print-command",
                    ])
                self.assertEqual(code, 0)
                command = json.loads(output.getvalue())
                expected = "omp-prompt-isolation.mjs" if isolation == "prompt" else "omp-isolation-guard.mjs"
                self.assertEqual(Path(command[command.index("--trusted-extension") + 1]).name, expected)
                self.assertEqual(target.read_bytes(), before)
                spawn.assert_not_called()

    def test_model_and_guard_prerequisites(self):
        for model in ("", "../model", "provider/model\nextra", "provider/*", "C:\\models\\fixture"):
            with self.subTest(model=model), self.assertRaisesRegex(ValueError, "EXACT_MODEL_REQUIRED"):
                omp_session._plan_command(self.workspace, model, "workspace")
        with patch.object(omp_session.shutil, "which", return_value=None):
            with self.assertRaisesRegex(ValueError, "EXECUTABLE_REQUIRED"):
                self.plan()
        with patch.object(omp_session, "__file__", str(self.workspace / "missing.py")):
            with self.assertRaisesRegex(ValueError, "GUARD_REQUIRED"):
                self.plan(guarded=True)
            with self.assertRaisesRegex(ValueError, "PROMPT_HELPER_REQUIRED"):
                self.plan()

    def test_guarded_cli_rejects_missing_guard_before_spawning(self):
        errors = io.StringIO()
        with patch.object(omp_session, "__file__", str(self.workspace / "missing.py")), \
                patch.object(omp_session.subprocess, "Popen") as spawn, redirect_stderr(errors):
            code = omp_session.main(["--workspace", str(self.workspace), "--model", self.model,
                                     "--mode", "workspace", "--guarded", "--foreground"])
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(errors.getvalue())["issue_code"], "E_OMP_CONTROL_GUARD_REQUIRED")
        spawn.assert_not_called()

    def test_prompt_cli_rejects_missing_helper_before_spawning(self):
        errors = io.StringIO()
        with patch.object(omp_session, "__file__", str(self.workspace / "missing.py")), \
                patch.object(omp_session.subprocess, "Popen") as spawn, redirect_stderr(errors):
            code = omp_session.main(["--workspace", str(self.workspace), "--model", self.model,
                                     "--mode", "workspace", "--foreground"])
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(errors.getvalue())["issue_code"], "E_OMP_CONTROL_PROMPT_HELPER_REQUIRED")
        spawn.assert_not_called()

    def test_foreground_exit_and_environment(self):
        child = Mock(pid=123)
        child.wait.return_value = 23
        for guarded in (False, True):
            with self.subTest(guarded=guarded), \
                    patch.dict(os.environ, {"PARR0T_OMP_GUARD_SESSION": "old",
                                            "PARR0T_OMP_GUARD_WORKSPACE": "old",
                                            "PARR0T_OMP_CONTROL_DIRECTORY": "old",
                                            "PARR0T_OMP_PROMPT_WORKSPACE": "old"}), \
                    patch.object(omp_session.subprocess, "Popen", return_value=child) as spawn, \
                    redirect_stdout(io.StringIO()):
                child.wait.reset_mock()
                code = omp_session.main(["--workspace", str(self.workspace), "--model", self.model,
                                         "--mode", "workspace", "--foreground"]
                                        + (["--guarded"] if guarded else []))
                self.assertEqual(code, 23)
                kwargs = spawn.call_args.kwargs
                self.assertEqual(kwargs["creationflags"], 0)
                self.assertNotIn("PARR0T_OMP_GUARD_SESSION", kwargs["env"])
                self.assertNotIn("PARR0T_OMP_GUARD_WORKSPACE", kwargs["env"])
                self.assertNotIn("PARR0T_OMP_PROMPT_WORKSPACE", kwargs["env"])
                directory = Path(kwargs["env"]["PARR0T_OMP_CONTROL_DIRECTORY"])
                self.assertEqual(directory.parent, omp_session._control_runtime_root(self.workspace))
                self.assertRegex(directory.name, r"^[a-f0-9]{32}$")
                self.assertEqual(directory / "sessions", Path(spawn.call_args.args[0][6]))
                self.assertFalse(directory.is_relative_to(self.workspace.resolve()))
                child.wait.assert_called_once_with()
                child.poll.assert_not_called()

    def test_fresh_launches_retain_original_request_across_rotation(self):
        first, first_directory, _ = self.plan()
        second, second_directory, _ = self.plan()
        self.assertNotEqual(first_directory, second_directory)
        with self.rotation():
            rotated, _, _ = self.plan("rotation")
        self.assertEqual(first[-1], second[-1])
        self.assertEqual(rotated[-1], first[-1])
        self.assertEqual(Path(rotated[-1][1:]).read_bytes(), self.original_request)

    def test_detached_launch_requires_actual_helper_registration(self):
        for guarded in (False, True):
            with self.subTest(guarded=guarded):
                child = Mock(pid=123)
                child.poll.return_value = None

                def registered(command, **kwargs):
                    self.write_registration(command, kwargs["env"], guarded=guarded)
                    return child

                output = io.StringIO()
                with patch.object(omp_session, "os", self.windows_os), \
                        patch.object(omp_session.subprocess, "CREATE_NEW_CONSOLE", 16, create=True), \
                        patch.object(omp_session.subprocess, "Popen", side_effect=registered) as spawn, \
                        redirect_stdout(output):
                    code = omp_session.main(["--workspace", str(self.workspace), "--model", self.model,
                                             "--mode", "workspace"] + (["--guarded"] if guarded else []))
                self.assertEqual(code, 0)
                result = json.loads(output.getvalue())
                self.assertEqual(result["status"], "guard_registered" if guarded else "helper_registered")
                self.assertEqual(result["omp_isolation"], "guarded" if guarded else "prompt")
                self.assertEqual(result["process_id"], 456)
                self.assertEqual(result["launcher_process_id"], 123)
                self.assertEqual(result["session_id"], "fresh-session:1")
                self.assertEqual(result["model"], self.model)
                self.assertEqual(result["mode"], "workspace")
                self.assertEqual(result["user_request"], self.request)
                saved = json.loads(Path(result["launch_record"]).read_text(encoding="utf-8"))
                self.assertEqual(saved, {key: value for key, value in result.items() if key != "launch_record"})
                self.assertEqual(spawn.call_args.kwargs["creationflags"], 16)
                spawn.assert_called_once()
                child.wait.assert_not_called()

    def test_missing_or_invalid_proof_stays_pending_without_restart(self):
        for guarded in (False, True):
            digest_field = "guard_sha256" if guarded else "helper_sha256"
            invalid_proofs = [
                None, {"schema": "other"}, {"launch_id": "0" * 32}, {digest_field: "wrong"},
                {"process_id": True}, {"process_id": 0}, {"process_id": -1}, {"process_id": "456"},
                {"session_id": None}, {"session_id": ""}, {"session_id": "invalid/session"},
                {"framework_tool": None}, {"framework_tool": "other"},
                {"session_id": "s" * 129},
                {"process_tool": None}, {"process_tool": "other"},
            ]
            for invalid in invalid_proofs:
                with self.subTest(guarded=guarded, invalid=invalid):
                    child = Mock(pid=123)
                    child.poll.return_value = None

                    def unregistered(command, **kwargs):
                        if invalid is not None:
                            self.write_registration(command, kwargs["env"], guarded=guarded, overrides=invalid)
                        return child

                    with patch.object(omp_session, "os", self.windows_os), \
                            patch.object(omp_session.subprocess, "CREATE_NEW_CONSOLE", 16, create=True), \
                            patch.object(omp_session.subprocess, "Popen", side_effect=unregistered) as spawn, \
                            patch.object(omp_session.time, "monotonic", side_effect=[0, 0, 2]), \
                            patch.object(omp_session.time, "sleep"):
                        result = omp_session._launch(
                            self.workspace, self.model, 1, mode="workspace", guarded=guarded,
                        )
                    self.assertEqual(result["status"], "startup_pending")
                    self.assertEqual(result["launcher_process_id"], 123)
                    self.assertIsNone(result["process_id"])
                    self.assertNotIn("session_id", result)
                    self.assertEqual(result["model"], self.model)
                    self.assertEqual(result["mode"], "workspace")
                    self.assertEqual(result["user_request"], self.request)
                    spawn.assert_called_once()
                    child.wait.assert_not_called()
                    child.terminate.assert_not_called()
                    child.kill.assert_not_called()

    def test_registration_can_arrive_after_process_creation(self):
        for guarded in (False, True):
            with self.subTest(guarded=guarded):
                child = Mock(pid=123)
                child.poll.return_value = None
                with patch.object(omp_session, "os", self.windows_os), \
                        patch.object(omp_session.subprocess, "CREATE_NEW_CONSOLE", 16, create=True), \
                        patch.object(omp_session.subprocess, "Popen", return_value=child) as spawn, \
                        patch.object(omp_session.time, "monotonic", side_effect=[0, 0]), \
                        patch.object(omp_session.time, "sleep") as sleep:
                    sleep.side_effect = lambda _: self.write_registration(
                        spawn.call_args.args[0], spawn.call_args.kwargs["env"], guarded=guarded,
                    )
                    result = omp_session._launch(
                        self.workspace, self.model, 1, mode="workspace", guarded=guarded,
                    )
                self.assertEqual(result["status"], "guard_registered" if guarded else "helper_registered")
                self.assertEqual(result["process_id"], 456)
                spawn.assert_called_once()
                child.poll.assert_called_once_with()
                sleep.assert_called_once_with(0.1)

    def test_process_exit_before_registration_fails_without_restart(self):
        for guarded in (False, True):
            for exit_code in (0, 7):
                with self.subTest(guarded=guarded, exit_code=exit_code):
                    child = Mock(pid=123)
                    child.poll.return_value = exit_code
                    output = io.StringIO()
                    with patch.object(omp_session, "os", self.windows_os), \
                            patch.object(omp_session.subprocess, "CREATE_NEW_CONSOLE", 16, create=True), \
                            patch.object(omp_session.subprocess, "Popen", return_value=child) as spawn, \
                            redirect_stdout(output):
                        code = omp_session.main([
                            "--workspace", str(self.workspace), "--model", self.model, "--mode", "workspace",
                        ] + (["--guarded"] if guarded else []))
                    result = json.loads(output.getvalue())
                    self.assertEqual(code, 1)
                    self.assertEqual(result["status"], "startup_failed")
                    self.assertEqual(result["launcher_process_id"], 123)
                    self.assertEqual(result["exit_code"], exit_code)
                    self.assertIsNone(result["process_id"])
                    spawn.assert_called_once()
                    child.wait.assert_not_called()

    def test_foreground_exit_records_registration_and_preserves_failure_code(self):
        for guarded in (False, True):
            for registration in ("valid", "invalid", "absent"):
                for exit_code in (0, 23):
                    with self.subTest(guarded=guarded, registration=registration, exit_code=exit_code):
                        child = Mock(pid=123)
                        child.wait.return_value = exit_code

                        def registered(command, **kwargs):
                            if registration != "absent":
                                self.write_registration(
                                    command, kwargs["env"], guarded=guarded,
                                    overrides={"session_id": "invalid/session"} if registration == "invalid" else {},
                                )
                            return child

                        output = io.StringIO()
                        with patch.object(omp_session.subprocess, "Popen", side_effect=registered) as spawn, \
                                redirect_stdout(output):
                            code = omp_session.main([
                                "--workspace", str(self.workspace), "--model", self.model,
                                "--mode", "workspace", "--foreground",
                            ] + (["--guarded"] if guarded else []))
                        result = json.loads(output.getvalue())
                        self.assertEqual(result["exit_code"], exit_code)
                        self.assertEqual(code, exit_code or (0 if registration == "valid" else 1))
                        if registration == "valid":
                            self.assertEqual(result["status"], "exited")
                            self.assertEqual(
                                result["registration_status"], "guard_registered" if guarded else "helper_registered",
                            )
                            self.assertEqual(result["process_id"], 456)
                            self.assertEqual(result["session_id"], "fresh-session:1")
                        else:
                            self.assertEqual(result["status"], "startup_failed")
                            self.assertIsNone(result["process_id"])
                            self.assertNotIn("registration_status", result)
                        spawn.assert_called_once()
                        child.wait.assert_called_once_with()
                        child.poll.assert_not_called()

    def test_detached_cli_rejects_nonregistered_status(self):
        for guarded in (False, True):
            for status in ("startup_pending", "startup_failed", "started"):
                with self.subTest(guarded=guarded, status=status), \
                        patch.object(omp_session, "_launch", return_value={"status": status}), \
                        redirect_stdout(io.StringIO()):
                    code = omp_session.main([
                        "--workspace", str(self.workspace), "--model", self.model, "--mode", "workspace",
                    ] + (["--guarded"] if guarded else []))
                    self.assertEqual(code, 1)


    def test_missing_request_blocks_spawn_instead_of_starting_generic_task(self):
        (self.workspace / USER_REQUEST_PATH).unlink()
        before = set(self.workspace.rglob("*"))
        errors = io.StringIO()
        with patch.object(omp_session.subprocess, "Popen") as spawn, redirect_stderr(errors):
            code = omp_session.main([
                "--workspace", str(self.workspace), "--model", self.model,
                "--mode", "workspace", "--foreground",
            ])
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(errors.getvalue())["issue_code"], "E_USER_REQUEST_REQUIRED")
        spawn.assert_not_called()
        self.assertEqual(set(self.workspace.rglob("*")), before)

    def test_tampered_request_cannot_reach_host(self):
        (self.workspace / self.request["path"]).write_text("lost requirements", encoding="utf-8")
        errors = io.StringIO()
        with patch.object(omp_session.subprocess, "Popen") as spawn, redirect_stderr(errors):
            code = omp_session.main([
                "--workspace", str(self.workspace), "--model", self.model,
                "--mode", "workspace", "--foreground",
            ])
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(errors.getvalue())["issue_code"], "E_USER_REQUEST_INVALID")
        spawn.assert_not_called()

    def test_clean_pause_requires_explicit_resume_without_rotation_or_spawn(self):
        for mode in ("analysis", "shutdown", "pause"):
            with self.subTest(mode=mode):
                change_framework_mode(
                    self.workspace, mode, user_requested=True,
                    approval=issue_approval(self.workspace, mode),
                )
                control = control_plane_state(self.workspace)
                lifecycle = framework_session_state(self.workspace)
                with patch.object(omp_session.subprocess, "Popen") as spawn:
                    for launch_mode in ("auto", "workspace"):
                        with self.assertRaisesRegex(ValueError, "CLEAN_RESUME_REQUIRED"):
                            omp_session._launch(self.workspace, self.model, mode=launch_mode, foreground=True)
                    spawn.assert_not_called()
                self.assertEqual(framework_session_state(self.workspace), lifecycle)
                change_framework_mode(
                    self.workspace, "localization", user_requested=True,
                    approval=issue_approval(self.workspace, "localization"),
                )
                self.assertEqual(control_plane_state(self.workspace)["generation"], control["generation"])
                self.assertEqual(user_request_binding(self.workspace), self.request)
                self.plan()

    def test_legacy_clean_suspension_resumes_in_place_even_with_active_lifecycle(self):
        state = initial_control_plane_state()
        state.update(
            status="rotation_required", incident_id="1" * 32,
            issue_code="framework_suspended", incident_code="framework_suspended",
        )
        (self.workspace / CONTROL_STATE_PATH).write_text(json.dumps(state), encoding="utf-8")
        with patch.object(omp_session.subprocess, "Popen") as spawn:
            with self.assertRaisesRegex(ValueError, "CLEAN_RESUME_REQUIRED"):
                omp_session._launch(self.workspace, self.model, foreground=True)
            spawn.assert_not_called()
        change_framework_mode(
            self.workspace, "localization", user_requested=True,
            approval=issue_approval(self.workspace, "localization"),
        )
        self.plan()
        self.assertEqual(control_plane_state(self.workspace)["generation"], state["generation"])
        self.assertEqual(user_request_binding(self.workspace), self.request)

    def test_auto_restart_rejects_stale_handoff_before_spawn(self):
        suspend_control_plane(self.workspace, source_exposed=True)
        path = self.workspace / omp_session.CONTROL_HANDOFF_PATH
        receipt = json.loads(path.read_text(encoding="utf-8"))
        receipt["from_generation"] += 1
        path.write_text(json.dumps(receipt), encoding="utf-8")
        errors = io.StringIO()
        with patch.object(omp_session.subprocess, "Popen") as spawn, redirect_stderr(errors):
            code = omp_session.main([
                "--workspace", str(self.workspace), "--model", self.model, "--foreground",
            ])
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(errors.getvalue())["issue_code"], "E_CONTROL_PLANE_HANDOFF_INVALID")
        spawn.assert_not_called()

    def test_live_host_session_and_child_writes_do_not_mutate_workspace_snapshots(self):
        from game_l10n.sdk_repair import _workspace_files

        command, launch, _ = self.plan()
        sessions = Path(command[command.index('--session-dir') + 1])
        sessions.mkdir(parents=True)
        logs = [sessions / f'root-{index}.jsonl' for index in range(3)]
        for log in logs:
            log.write_text('{"event":"registered"}\n', encoding='utf-8')
        before = _workspace_files(self.workspace.resolve())
        for log in logs:
            with log.open('a', encoding='utf-8') as stream:
                stream.write('{"event":"child_spawned"}\n')
        for index in range(6):
            (sessions / f'child-{index}.jsonl').write_text('{"event":"nested_child"}\n', encoding='utf-8')
        (launch / 'ready.json').write_text('{"registered":true}\n', encoding='utf-8')
        self.assertEqual(_workspace_files(self.workspace.resolve()), before)
        self.assertFalse(launch.is_relative_to(self.workspace.resolve()))

    def test_controller_runtime_inside_workspace_is_rejected_without_launch_or_writes(self):
        before = {path: path.read_bytes() for path in self.workspace.rglob('*') if path.is_file()}
        with patch.object(omp_session.tempfile, 'gettempdir', return_value=str(self.workspace)), \
                patch.object(omp_session.subprocess, 'Popen') as spawn:
            with self.assertRaisesRegex(ValueError, 'E_OMP_CONTROL_RUNTIME_OUTSIDE_WORKSPACE_REQUIRED'):
                self.plan()
            spawn.assert_not_called()
        self.assertEqual(before, {path: path.read_bytes() for path in self.workspace.rglob('*') if path.is_file()})


if __name__ == "__main__":
    unittest.main()
