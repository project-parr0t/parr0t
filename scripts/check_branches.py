"""Audit pinned branch snapshots without updating branches or repeating valid checks."""
from __future__ import annotations

import argparse
import ast
from concurrent.futures import ThreadPoolExecutor
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
import tempfile
import time
import zipfile

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = "parr0t.branch-audit.v1"
IMPACT_SCHEMA = "parr0t.branch-adapter-impact.v2"
MAX_VALIDATION_WORKERS = 8
DEFAULT_VALIDATION_JOBS = max(1, min(MAX_VALIDATION_WORKERS, os.cpu_count() or 1))
VALIDATION_RUNNER_FUNCTIONS = {
    "_blob", "complete_cached_result", "core_test_workers", "dependency_tree_digest",
    "external_environment_digest", "extract_snapshot", "git", "hash_file",
    "initialize_snapshot", "run_checks", "unittest_summary", "validation_environment_files",
}



def core_test_workers() -> int:
    """Bound process-level full-suite parallelism independently of SDK jobs."""

    return max(1, min(MAX_VALIDATION_WORKERS, os.cpu_count() or 1))

def digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def hash_file(path: Path) -> str:
    value = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            value.update(chunk)
    return value.hexdigest()


def dependency_tree_digest(target: Path) -> str:
    """Bind validation evidence to every installed dependency byte."""
    ignored = {".parr0t-dependencies.json", ".parr0t-dependencies.failure.json"}
    records = []
    for parent, directories, files in os.walk(target, followlinks=False):
        parent_path = Path(parent)
        for name in [*directories, *files]:
            path = parent_path / name
            if path.is_symlink():
                raise ValueError("E_BRANCH_DEPENDENCY_SYMLINK")
        for name in files:
            path = parent_path / name
            relative = path.relative_to(target).as_posix()
            if relative in ignored:
                continue
            records.append([relative, path.stat().st_size, hash_file(path)])
    return digest(sorted(records))


def external_environment_digest(names: list[str]) -> tuple[str, list[str]]:
    records, missing = [], []
    for name in names:
        raw = os.environ.get(name, "")
        path = Path(raw)
        if not raw or not path.is_absolute() or not path.is_file():
            missing.append(name)
            continue
        records.append([name, path.stat().st_size, hash_file(path)])
    return (digest(records) if records else "none"), missing


def git(repo: Path, *args: str) -> bytes:
    result = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, shell=False)
    if result.returncode:
        raise ValueError(f"Git audit failed: {args[0]}")
    return result.stdout


def default_cache_dir(repo: Path) -> Path:
    """Return one stable external cache shared by this repository's worktrees."""
    repo = repo.resolve()
    raw = git(repo, "rev-parse", "--git-common-dir").decode("utf-8").strip()
    common = Path(raw)
    if not common.is_absolute():
        common = (repo / common).resolve()
    base = common.parent.parent if common.name == ".git" else common.parent
    identity = digest(["parr0t.branch-cache.v1", str(common)])[:16]
    return base / ".parr0t-branch-cache" / identity


def tree(repo: Path, commit: str) -> dict[str, str]:
    result = {}
    for entry in git(repo, "ls-tree", "-r", "-z", commit).decode("utf-8").split("\0"):
        if entry:
            identity, path = entry.split("\t", 1)
            result[path] = identity
    return result


def is_validation_requirement(path: str) -> bool:
    name = PurePosixPath(path).name.lower()
    return name == "requirements.txt" or (
        name.endswith(".txt")
        and (name.startswith("requirements-") or name.endswith("-requirements.txt"))
    )


def validation_environment_files(repo: Path, files: dict[str, str]) -> tuple[list[str], str | None]:
    manifests = [
        path for path in sorted(files)
        if path.startswith("profiles/") and PurePosixPath(path).name == "sdk-validation.json"
    ]
    if not manifests:
        return [], None
    if len(manifests) != 1:
        return [], "E_BRANCH_VALIDATION_MANIFEST_DUPLICATE"
    try:
        manifest = json.loads(git(repo, "cat-file", "blob", files[manifests[0]].rsplit(" ", 1)[-1]))
    except (UnicodeDecodeError, ValueError, json.JSONDecodeError):
        return [], "E_BRANCH_VALIDATION_MANIFEST_INVALID"
    if not isinstance(manifest, dict) or set(manifest) != {"schema", "required_environment_files"}:
        return [], "E_BRANCH_VALIDATION_MANIFEST_INVALID"
    required = manifest.get("required_environment_files")
    if manifest.get("schema") != "parr0t.sdk-validation.v1" or not isinstance(required, list):
        return [], "E_BRANCH_VALIDATION_MANIFEST_INVALID"
    if not all(isinstance(name, str) and re.fullmatch(r"[A-Z][A-Z0-9_]*", name) for name in required):
        return [], "E_BRANCH_VALIDATION_MANIFEST_INVALID"
    if len(required) != len(set(required)):
        return [], "E_BRANCH_VALIDATION_MANIFEST_INVALID"
    return sorted(required), None


def _blob(repo: Path, entry: str) -> bytes:
    return git(repo, "cat-file", "blob", entry.rsplit(" ", 1)[-1])


def _module_name(path: str) -> str | None:
    pure = PurePosixPath(path)
    parts = list(pure.parts)
    if parts and parts[0] == "src":
        parts.pop(0)
    if not parts or parts[-1].split(".")[-1] != "py":
        return None
    if parts[-1] == "__init__.py":
        parts.pop()
    else:
        parts[-1] = PurePosixPath(parts[-1]).stem
    return ".".join(parts) if parts else None


def _module_paths(files: dict[str, str], module: str) -> list[str]:
    if not module:
        return []
    base = module.replace(".", "/")
    candidates = {
        f"src/{base}.py", f"src/{base}/__init__.py",
        f"{base}.py", f"{base}/__init__.py",
    }
    # Importing a submodule executes its parent package initializers, but those
    # main-owned initializers are already covered by the complete core proof.
    # Binding every adapter to every transitive import of the root initializer
    # made unrelated provider/control-plane edits invalidate all engine proofs.
    # An explicitly imported parent package is still included as the exact
    # module candidate above.
    if "." not in module:
        candidates.update(
            path for path in files
            if path.endswith(".py") and PurePosixPath(path).stem == module
        )
    return sorted(path for path in candidates if path in files)


def _imported_modules(path: str, source: bytes) -> tuple[set[str], bool]:
    """Return statically resolvable imports and whether a dynamic import is unknown."""
    try:
        root = ast.parse(source.decode("utf-8"), filename=path)
    except (SyntaxError, UnicodeDecodeError):
        return set(), True
    current = _module_name(path)
    package = current.split(".") if current else []
    if PurePosixPath(path).name != "__init__.py" and package:
        package.pop()
    modules: set[str] = set()
    unsafe = False
    for node in ast.walk(root):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            prefix = package[:]
            if node.level:
                remove = max(0, node.level - 1)
                prefix = prefix[:-remove] if remove else prefix
            else:
                prefix = []
            if node.module:
                prefix.extend(node.module.split("."))
            base = ".".join(prefix)
            if base:
                modules.add(base)
            for alias in node.names:
                if alias.name != "*":
                    modules.add(".".join([part for part in (base, alias.name) if part]))
        elif isinstance(node, ast.Call):
            name = ""
            if isinstance(node.func, ast.Name):
                name = node.func.id
            elif isinstance(node.func, ast.Attribute):
                name = node.func.attr
            if name in {"__import__", "import_module"}:
                if node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
                    modules.add(node.args[0].value)
                else:
                    unsafe = True
    return modules, unsafe


def adapter_impact(repo: Path, effective: dict[str, str], main_files: dict[str, str],
                   additions: list[str], adapter_tests: list[str]) -> tuple[str, list[str], bool]:
    """Bind adapter evidence only to branch bytes and reachable shared Python bytes.

    Unknown dynamic imports fail closed by binding the proof to the complete main
    tree. That keeps the optimization conservative while allowing ordinary SDK
    tests to survive unrelated control-plane and documentation changes.
    """
    pending = list(adapter_tests)
    visited: set[str] = set()
    unsafe = False
    while pending:
        path = pending.pop()
        if path in visited or path not in effective or not path.endswith(".py"):
            continue
        visited.add(path)
        modules, dynamic = _imported_modules(path, _blob(repo, effective[path]))
        unsafe = unsafe or dynamic
        for module in modules:
            for candidate in _module_paths(effective, module):
                if candidate not in visited:
                    pending.append(candidate)
    shared = sorted(main_files if unsafe else (visited & main_files.keys()))
    branch_bytes = [[path, effective[path]] for path in sorted(additions)]
    shared_bytes = [[path, effective[path]] for path in shared]
    return digest([IMPACT_SCHEMA, branch_bytes, shared_bytes]), shared, unsafe


def validation_runner_digest(repo: Path, commit: str) -> str | None:
    """Fingerprint only code that executes and judges adapter tests."""
    files = tree(repo, commit)
    checker = "scripts/check_branches.py"
    supporting = ["scripts/check_repo_privacy.py", "scripts/check_engine_faq.py"]
    if checker not in files or any(path not in files for path in supporting):
        return None
    try:
        root = ast.parse(_blob(repo, files[checker]).decode("utf-8"), filename=checker)
    except (SyntaxError, UnicodeDecodeError):
        return None
    functions = {
        node.name: ast.dump(node, annotate_fields=True, include_attributes=False)
        for node in root.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name in VALIDATION_RUNNER_FUNCTIONS
    }
    if set(functions) != VALIDATION_RUNNER_FUNCTIONS:
        return None
    return digest([
        "parr0t.branch-adapter-runner.v1", functions,
        [[path, files[path]] for path in supporting],
    ])


def historical_adapter_impact(repo: Path, main_commit: str, branch_commit: str) -> str | None:
    """Reconstruct a prior clean overlay's impact digest from immutable commits."""
    main_files, files = tree(repo, main_commit), tree(repo, branch_commit)
    base = git(repo, "merge-base", main_commit, branch_commit).decode().strip()
    base_files = tree(repo, base)
    changed = {path for path in files.keys() | base_files.keys() if files.get(path) != base_files.get(path)}
    owned = main_files.keys() | base_files.keys()
    if any(files.get(path) != main_files.get(path) for path in changed & owned):
        return None
    additions = sorted(changed - owned)
    effective = dict(main_files)
    effective.update({path: files[path] for path in additions})
    tests = sorted(
        path for path in files if path.startswith("tests/")
        and PurePosixPath(path).name.startswith("test")
        and path.endswith(".py") and path not in main_files
    )
    return adapter_impact(repo, effective, main_files, additions, tests)[0]


def historical_impact_results(repo: Path, state: Path, plans: list[dict]) -> dict[str, dict]:
    """Promote the immediately preceding report only when its runner and impact match."""
    try:
        report = json.loads((state / "last-report.json").read_text(encoding="utf-8"))
    except (OSError, ValueError, json.JSONDecodeError):
        return {}
    if not isinstance(report, dict) or not isinstance(report.get("branches"), list):
        return {}
    prior_main = report.get("main_commit")
    if not isinstance(prior_main, str):
        return {}
    try:
        current_runner = validation_runner_digest(repo, plans[0]["main_commit"])
        prior_runner = validation_runner_digest(repo, prior_main)
    except (OSError, ValueError, subprocess.SubprocessError):
        return {}
    if current_runner is None or prior_runner != current_runner:
        return {}
    prior = {row.get("ref"): row for row in report["branches"] if isinstance(row, dict)}
    promoted: dict[str, dict] = {}
    for plan in plans:
        row = prior.get(plan["ref"])
        if (
            not plan.get("sdk") or plan.get("core_overrides")
            or not complete_cached_result(row, sdk=True)
            or not isinstance(row.get("commit"), str)
        ):
            continue
        try:
            old_impact = historical_adapter_impact(repo, prior_main, row["commit"])
        except (OSError, ValueError, subprocess.SubprocessError):
            continue
        if old_impact != plan.get("adapter_impact_digest"):
            continue
        promoted[plan["ref"]] = {
            "passed": True,
            "checks": row["checks"],
            **({"log": row["log"]} if isinstance(row.get("log"), str) else {}),
            "external_tool_key": row.get("external_tool_key", "none"),
            "dependency_key": row.get("dependency_key", "historical"),
            "dependency_state_digest": row.get("dependency_state_digest", "historical"),
            "historical_main_commit": prior_main,
        }
    return promoted


def plan_branches(
    repo: Path, main_ref: str, refs: list[str] | None = None, *, orphan_base: str | None = None,
) -> list[dict]:
    # Resolve all refs once. Every later operation uses immutable commit IDs.
    inventory = {}
    output = git(repo, "for-each-ref", "--format=%(refname)%09%(objectname)%09%(symref)",
                 "refs/heads", "refs/remotes").decode()
    for line in output.splitlines():
        name, commit, symbolic = line.split("\t")
        if not symbolic:
            inventory[name] = commit
    main_commit = git(repo, "rev-parse", "--verify", f"{main_ref}^{{commit}}").decode().strip()
    orphan_base_commit = (
        git(repo, "rev-parse", "--verify", f"{orphan_base}^{{commit}}").decode().strip()
        if orphan_base else None
    )
    selected = refs if refs is not None else [name for name in inventory if name.startswith("refs/remotes/origin/")]
    pinned = [(main_ref, main_commit)]
    for ref in selected:
        commit = inventory.get(ref) or git(repo, "rev-parse", "--verify", f"{ref}^{{commit}}").decode().strip()
        if commit != main_commit or ref not in {main_ref, "refs/remotes/origin/main"}:
            pinned.append((ref, commit))
    trees = {}
    def read_tree(commit: str) -> dict[str, str]:
        if commit not in trees:
            trees[commit] = tree(repo, commit)
        return trees[commit]
    main_files = read_tree(main_commit)
    plans = []
    for ref, commit in pinned:
        sdk = ref.rsplit("/", 1)[-1].startswith("sdk-")
        files = read_tree(commit)
        orphan_merge_base = False
        if commit == main_commit:
            base, overrides, additions = main_commit, [], []
            owned = main_files.keys()
        else:
            try:
                base = git(repo, "merge-base", main_commit, commit).decode().strip()
            except ValueError:
                if orphan_base_commit is None:
                    raise
                base = orphan_base_commit
                orphan_merge_base = True
            base_files = read_tree(base)
            changed = {path for path in files.keys() | base_files.keys() if files.get(path) != base_files.get(path)}
            owned = main_files.keys() | base_files.keys()
            overrides = sorted(path for path in changed & owned if files.get(path) != main_files.get(path))
            additions = sorted(changed - owned)
        overlay = not overrides
        effective = dict(main_files if overlay else files)
        if overlay:
            effective.update({path: files[path] for path in additions})
        validation_requirements = [
            {"path": path, "blob": effective[path].rsplit(" ", 1)[-1]}
            for path in sorted(effective)
            if is_validation_requirement(path)
        ]
        required_environment_files, validation_configuration_error = validation_environment_files(repo, effective)
        adapter_tests = sorted(path for path in files if path.startswith("tests/")
                               and PurePosixPath(path).name.startswith("test")
                               and path.endswith(".py") and path not in main_files)
        impact_digest, impact_paths, impact_conservative = (
            adapter_impact(repo, effective, main_files, additions, adapter_tests)
            if overlay and sdk else ("none", [], False)
        )
        plans.append({
            "ref": ref, "commit": commit, "main_commit": main_commit, "merge_base": base,
            "orphan_merge_base": orphan_merge_base,
            "sdk": sdk, "core_overrides": overrides,
            "core_current": all(files.get(path) == main_files.get(path) for path in owned),
            "snapshot_kind": ("latest_core_with_sdk" if sdk else "latest_core_with_branch") if overlay else "branch_tree",
            "source_commit": main_commit if overlay else commit,
            "additions": additions if overlay else [],
            "adapter_tests": adapter_tests,
            "adapter_impact_digest": impact_digest,
            "adapter_impact_paths": impact_paths,
            "adapter_impact_conservative": impact_conservative,
            "validation_requirements": validation_requirements,
            "required_environment_files": required_environment_files,
            "validation_configuration_error": validation_configuration_error,
            "content_digest": digest(effective),
            "main_content_digest": digest(main_files),
        })
    return plans


def environment_digest(python: str, environment_key: str) -> str:
    probe = "import json,platform,sys;print(json.dumps([sys.version,sys.executable,platform.platform()]))"
    result = subprocess.run([python, "-s", "-c", probe], capture_output=True, check=True, text=True)
    # Native SDK tools are bound per branch by external_environment_digest().
    # Declared Python dependencies are content-bound separately. Ambient package
    # visibility, PATH, PYTHONPATH, and branch-only tool variables must not make
    # an otherwise identical proof depend on whether the caller is the normal
    # planner or the elevated GPG apply process. Operators can bind another
    # meaningful external dependency explicitly with --environment-key.
    return digest([result.stdout, environment_key])


def runtime_digest(python: str) -> str:
    """Stable host identity for historical adapter evidence, excluding optional tools."""
    probe = "import json,platform,sys;print(json.dumps([sys.version,sys.executable,platform.platform()]))"
    result = subprocess.run([python, "-c", probe], capture_output=True, check=True, text=True)
    return digest(result.stdout)


def complete_cached_result(value: object, *, sdk: bool) -> bool:
    required = {"privacy", "tests"} | ({"engine_faq"} if sdk else set())
    if not isinstance(value, dict) or value.get("passed") is not True or "error" in value:
        return False
    checks = value.get("checks", {})
    tests = checks.get("tests", {}) if isinstance(checks, dict) else {}
    return (
        isinstance(checks, dict) and set(checks) == required
        and all(isinstance(check, dict) and check.get("passed") is True for check in checks.values())
        and type(tests.get("count")) is int and tests["count"] > 0
        and type(tests.get("skipped")) is int and tests["skipped"] == 0
        and tests.get("complete") is True
    )


def validator_digest() -> str:
    checker = ROOT / "scripts/check_branches.py"
    root = ast.parse(checker.read_text(encoding="utf-8"), filename=str(checker))
    functions = {
        node.name: ast.dump(node, annotate_fields=True, include_attributes=False)
        for node in root.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name in VALIDATION_RUNNER_FUNCTIONS
    }
    if set(functions) != VALIDATION_RUNNER_FUNCTIONS:
        raise ValueError("E_BRANCH_VALIDATION_RUNNER_INCOMPLETE")
    supporting = {
        path: hashlib.sha256((ROOT / path).read_bytes()).hexdigest()
        for path in (
            "scripts/check_repo_privacy.py",
            "scripts/check_engine_faq.py",
            "scripts/run_unittest_shards.py",
        )
    }
    return digest(["parr0t.branch-validator.v2", functions, supporting])


def provision_requirements(repo: Path, state: Path, plan: dict, python: str, *, retry_failed: bool = False,
                           reuse_states: list[Path] | None = None, allow_install: bool = True) -> tuple[list[Path], str]:
    """Reuse an exact dependency tree, installing only when permitted."""
    requirements = plan.get("validation_requirements", [])
    if not requirements:
        return [], "none"
    state = state.resolve()
    python_identity = subprocess.run(
        [python, "-c", "import json,sys;print(json.dumps([sys.executable,sys.version]))"],
        capture_output=True, check=True, text=True, shell=False,
    ).stdout
    key = digest(["parr0t.branch-dependencies.v1", requirements, python_identity])
    target = state / "dependencies" / key
    locator = state / "dependency-origins" / f"{key}.path"
    expected = {
        "schema": "parr0t.branch-dependencies.v1",
        "key": key,
        "requirements": requirements,
        "python": python_identity.strip(),
    }
    origins = [target, *(root.resolve() / "dependencies" / key for root in reuse_states or [])]
    registered = None
    try:
        candidate = Path(locator.read_text(encoding="utf-8"))
        if (candidate.is_absolute() and candidate.name == key and candidate.parent.name == "dependencies"
                and candidate.resolve() == candidate):
            registered = candidate
            origins.append(candidate)
    except FileNotFoundError:
        pass
    for origin in dict.fromkeys(origins):
        marker = origin / ".parr0t-dependencies.json"
        try:
            evidence = json.loads(marker.read_text(encoding="utf-8"))
        except FileNotFoundError:
            continue
        except ValueError:
            raise ValueError("E_BRANCH_DEPENDENCY_STATE_UNTRUSTED") from None
        if (origin.resolve() != origin or marker.is_symlink() or not isinstance(evidence, dict)
                or any(evidence.get(field) != value for field, value in expected.items())):
            raise ValueError("E_BRANCH_DEPENDENCY_STATE_UNTRUSTED")
        current_content = dependency_tree_digest(origin)
        if evidence.get("content_digest") != current_content:
            raise ValueError("E_BRANCH_DEPENDENCY_STATE_CHANGED")
        if origin != target and origin != registered:
            locator.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=locator.parent, delete=False, mode="w", encoding="utf-8") as handle:
                temporary_locator = Path(handle.name)
                handle.write(str(origin))
            try:
                temporary_locator.replace(locator)
            finally:
                temporary_locator.unlink(missing_ok=True)
        return [origin], digest([key, current_content])
    if not allow_install:
        raise ValueError("E_BRANCH_DEPENDENCIES_NOT_PROVISIONED")
    failure_marker = state / "dependency-failures" / f"{key}.json"
    if not retry_failed:
        try:
            failure = json.loads(failure_marker.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            failure = None
        if (isinstance(failure, dict) and failure.get("key") == key
                and failure.get("error") != "E_BRANCH_DEPENDENCY_INSTALL_TIMEOUT"):
            raise ValueError(failure.get("error", "E_BRANCH_DEPENDENCY_INSTALL_FAILED"))
    if target.exists():
        raise ValueError("E_BRANCH_DEPENDENCY_STATE_UNTRUSTED")

    materialized = state / "requirements" / key
    materialized.mkdir(parents=True, exist_ok=True)
    requirement_paths = []
    for row in requirements:
        destination = materialized.joinpath(*PurePosixPath(row["path"]).parts)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(git(repo, "cat-file", "blob", row["blob"]))
        requirement_paths.append(destination)
    staging_root = state / "dependency-staging"
    staging_root.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=key[:12] + "-", dir=staging_root))
    command = [python, "-m", "pip", "install", "--disable-pip-version-check", "--upgrade", "--target", str(staging)]
    for requirement in requirement_paths:
        command.extend(["--requirement", str(requirement)])
    environment = os.environ.copy()
    environment["PIP_CACHE_DIR"] = str(state / "pip-cache")
    environment["PYTHONIOENCODING"] = "utf-8"
    temporary = state / "dependency-tmp" / key
    temporary.mkdir(parents=True, exist_ok=True)
    for variable in ("TMP", "TEMP", "TMPDIR"):
        environment[variable] = str(temporary)
    install_log = state / f"dependency-install-{key}.log"
    try:
        # Write as pip runs so interruption cannot discard its diagnostics.
        # Package builds have no implicit wall-clock deadline.
        with install_log.open("w", encoding="utf-8") as output:
            result = subprocess.run(
                command, env=environment, stdout=output, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace", shell=False, timeout=None,
            )
    except subprocess.TimeoutExpired:
        # A host interruption is not evidence that these dependencies fail.
        # Keep the log/staging tree, but never persist a retry-blocking timeout.
        raise ValueError("E_BRANCH_DEPENDENCY_INSTALL_TIMEOUT") from None
    if result.returncode:
        failure_marker.parent.mkdir(parents=True, exist_ok=True)
        failure_marker.write_text(json.dumps({
            "schema": "parr0t.branch-dependencies.failure.v1",
            "key": key,
            "error": "E_BRANCH_DEPENDENCY_INSTALL_FAILED",
        }, indent=2) + "\n", encoding="utf-8")
        raise ValueError("E_BRANCH_DEPENDENCY_INSTALL_FAILED")
    content_digest = dependency_tree_digest(staging)
    staging_marker = staging / ".parr0t-dependencies.json"
    staging_marker.write_text(json.dumps({
        **expected, "content_digest": content_digest,
    }, indent=2) + "\n", encoding="utf-8")
    target.parent.mkdir(parents=True, exist_ok=True)
    staging.replace(target)
    failure_marker.unlink(missing_ok=True)
    return [target], digest([key, content_digest])


def extract_snapshot(repo: Path, commit: str, destination: Path, paths: list[str] | None = None) -> None:
    archive = git(repo, "archive", "--format=zip", commit)
    selected = set(paths) if paths is not None else None
    with zipfile.ZipFile(io.BytesIO(archive)) as source:
        for item in source.infolist():
            if item.is_dir() or (selected is not None and item.filename not in selected):
                continue
            path = PurePosixPath(item.filename)
            if path.is_absolute() or any(part in {"..", ".git"} or ":" in part or "\\" in part for part in path.parts):
                raise ValueError("Unsafe archive path")
            mode = item.external_attr >> 16
            if mode & 0o170000 == 0o120000:
                raise ValueError("Symlinks require manual branch validation")
            target = destination.joinpath(*path.parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(source.read(item))


def initialize_snapshot(snapshot: Path) -> None:
    # Activation tests require a clean Git runtime. This metadata belongs only
    # to the disposable snapshot, never to an audited branch or user checkout.
    git(snapshot, "init", "-b", "main")
    git(snapshot, "-c", "core.autocrlf=false", "add", "--force", "--all")
    git(snapshot, "-c", "core.hooksPath=", "-c", "commit.gpgsign=false",
        "-c", "user.name=Branch Audit Fixture", "-c", "user.email=fixture@example.invalid",
        "commit", "-m", "Synthetic branch audit snapshot")


def unittest_summary(stderr: str) -> tuple[int, bool, int | None]:
    """Read unittest's own trailer: it is on stderr and last, so test stdout cannot spoof it."""
    counts = re.findall(r"^Ran (\d+) tests? in", stderr, re.MULTILINE)
    summaries = re.findall(r"^(?:OK|FAILED)(?: \(([^)]*)\))?$", stderr, re.MULTILINE)
    if not summaries:
        return (int(counts[-1]) if counts else 0), False, None
    skipped = re.search(r"(?:^|, )skipped=(\d+)(?:, |$)", summaries[-1])
    return (int(counts[-1]) if counts else 0), True, int(skipped[1]) if skipped else 0


def run_checks(snapshot: Path, python: str, sdk: bool, log: Path,
               test_paths: list[str] | None = None,
               dependency_paths: list[Path] | None = None) -> dict:
    environment = os.environ.copy()
    python_paths = [str(snapshot / "src"), *(str(path) for path in dependency_paths or [])]
    if environment.get("PYTHONPATH"):
        python_paths.append(environment["PYTHONPATH"])
    environment["PYTHONPATH"] = os.pathsep.join(python_paths)
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    environment["PYTHONIOENCODING"] = "utf-8"
    # A Codex/Windows process can inherit an AppContainer TEMP directory that
    # subprocesses are allowed to name but cannot create files in.  Branch
    # tests use TemporaryDirectory extensively, so bind their temporary files
    # to the external audit state instead of the repository or inherited host
    # location.  The per-validation directory also prevents parallel branches
    # from sharing mutable test state.
    # Keep this component short.  Legacy .NET/Win32 tools used by SDK tests can
    # still inherit MAX_PATH limits, and the full 64-character validation key
    # left too little room for their nested temporary outputs.  Twelve hex
    # characters retain per-validation separation while preserving path budget.
    temporary = log.parent / "tmp" / log.stem[:12]
    temporary.mkdir(parents=True, exist_ok=True)
    for variable in ("TMP", "TEMP", "TMPDIR"):
        environment[variable] = str(temporary)
    # Use the trusted current validators, including on branches that edited them.
    privacy = ("import runpy,sys; from pathlib import Path; "
               "scope=runpy.run_path(sys.argv[1]); fn=scope['main']; "
               "fn.__globals__['ROOT']=Path(sys.argv[2]); sys.exit(fn())")
    commands = [
        ("privacy", [python, "-c", privacy, str(ROOT / "scripts/check_repo_privacy.py"), str(snapshot)]),
    ]
    if sdk:
        commands.append(("engine_faq", [python, str(ROOT / "scripts/check_engine_faq.py"), str(snapshot / "docs/engine-faq.md")]))
    full_test_workers = core_test_workers()
    test_command = (
        [python, "-m", "unittest", "-v", *test_paths]
        if test_paths is not None
        else [
            python,
            str(ROOT / "scripts/run_unittest_shards.py"),
            "--root",
            str(snapshot),
            "--workers",
            str(full_test_workers),
        ]
    )
    commands.append(("tests", test_command if test_paths != [] else None))
    checks = {}
    progress = log.with_suffix(log.suffix + ".json")

    def save(*, complete: bool = False) -> dict:
        result = {"passed": complete and all(check["passed"] for check in checks.values()),
                  "checks": checks, "log": str(log), "complete": complete}
        pending = progress.with_suffix(progress.suffix + ".tmp")
        pending.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
        pending.replace(progress)
        return result

    with log.open("w", encoding="utf-8") as transcript:
        for name, command in commands:
            started = time.monotonic()
            transcript.write(f"[{name}]\n")
            transcript.flush()
            checks[name] = {"passed": False, "seconds": 0.0, "complete": False,
                            "state": "running"}
            save()
            if command is None:
                checks[name].update(count=0, skipped=0, scope="adapter", state="incomplete",
                                    issue_code="E_BRANCH_VALIDATION_TESTS_INCOMPLETE")
                transcript.write("No branch-owned adapter tests were declared.\n")
                transcript.flush()
                save()
                continue
            # Separate streams preserve unittest's trusted stderr trailer.
            # Files also retain live diagnostics if this process is killed.
            stdout_path = log.with_name(log.name + f".{name}.stdout")
            stderr_path = log.with_name(log.name + f".{name}.stderr")
            try:
                with stdout_path.open("w", encoding="utf-8") as stdout, stderr_path.open("w", encoding="utf-8") as stderr:
                    result = subprocess.run(
                        command, cwd=snapshot, env=environment, stdout=stdout, stderr=stderr,
                        text=True, encoding="utf-8", errors="replace", shell=False, timeout=None,
                    )
                checks[name] = {"passed": result.returncode == 0,
                                "seconds": round(time.monotonic() - started, 3)}
                if name == "tests":
                    count, summary, skipped_count = unittest_summary(stderr_path.read_text(encoding="utf-8", errors="replace"))
                    checks[name].update({
                        "count": count,
                        "skipped": skipped_count,
                        "complete": bool(count > 0 and summary and skipped_count == 0),
                        "scope": "adapter" if test_paths is not None else "full",
                    })
                    if test_paths is None:
                        checks[name]["workers"] = full_test_workers
                    if not checks[name]["complete"]:
                        checks[name]["passed"] = False
                        checks[name]["issue_code"] = (
                            "E_BRANCH_VALIDATION_TESTS_SKIPPED"
                            if isinstance(skipped_count, int) and skipped_count > 0
                            else "E_BRANCH_VALIDATION_TESTS_INCOMPLETE"
                        )
            except (OSError, subprocess.SubprocessError, KeyboardInterrupt) as error:
                checks[name].update(
                    seconds=round(time.monotonic() - started, 3),
                    state="interrupted" if not isinstance(error, OSError) else "failed",
                    issue_code=("E_BRANCH_VALIDATION_LAUNCH_FAILED" if isinstance(error, OSError)
                                else "E_BRANCH_VALIDATION_INTERRUPTED"),
                )
                if isinstance(error, KeyboardInterrupt):
                    raise
            finally:
                for output_path in (stdout_path, stderr_path):
                    if output_path.exists():
                        transcript.write(output_path.read_text(encoding="utf-8", errors="replace"))
                if "issue_code" in checks[name]:
                    transcript.write(f"\n{checks[name]['issue_code']}\n")
                transcript.write("\n")
                transcript.flush()
                save()
        return save(complete=True)


def audit_branches(repo: Path, state: Path, *, main_ref: str = "origin/main", refs: list[str] | None = None,
                   python: str = sys.executable, environment_key: str = "", jobs: int = DEFAULT_VALIDATION_JOBS, force: bool = False,
                   pinned_plans: list[dict] | None = None,
                   provision_dependencies: bool = False, cache_dir: Path | None = None,
                   orphan_base: str | None = None) -> dict:
    repo, state = repo.resolve(), state.resolve()
    if state.is_relative_to(repo):
        raise ValueError("Audit state must be outside the repository")
    state.mkdir(parents=True, exist_ok=True)
    cache_state = (cache_dir or state).resolve()
    if cache_state.is_relative_to(repo):
        raise ValueError("Audit cache must be outside the repository")
    cache_state.mkdir(parents=True, exist_ok=True)
    cache_path = cache_state / "cache.json"

    def load_cache(path: Path) -> dict:
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, json.JSONDecodeError):
            return {}
        if not isinstance(value, dict) or value.get("schema") != SCHEMA or not isinstance(value.get("results"), dict):
            return {}
        return value

    legacy_cache = load_cache(state / "cache.json") if cache_state != state else {}
    stable_cache = load_cache(cache_path)
    cache = {
        "results": {**legacy_cache.get("results", {}), **stable_cache.get("results", {})},
        "impact_results": {
            **legacy_cache.get("impact_results", {}), **stable_cache.get("impact_results", {}),
        },
    }
    cached = cache.get("results", {})
    impact_cached = cache.get("impact_results", {})
    if not isinstance(impact_cached, dict):
        impact_cached = {}
    validators = validator_digest()
    environment = environment_digest(python, environment_key)
    runtime = runtime_digest(python)
    plans = plan_branches(repo, main_ref, refs, orphan_base=orphan_base) if pinned_plans is None else pinned_plans
    history_state = state if (state / "last-report.json").is_file() else cache_state
    historical_cached = historical_impact_results(repo, history_state, plans) if not force else {}
    dependency_bindings: dict[str, tuple[list[Path], str]] = {}
    dependency_errors: dict[str, str] = {}
    impact_hits: dict[str, tuple[str, dict, str]] = {}
    for plan in plans:
        external_key, missing_environment_files = external_environment_digest(
            plan.get("required_environment_files", [])
        )
        impact_key = digest([
            IMPACT_SCHEMA, plan.get("adapter_impact_digest", "none"), validators,
            runtime, environment_key,
        ])
        plan["impact_validation_key"] = impact_key
        impact_hit = impact_cached.get(impact_key)
        impact_scope = "adapter_impact"
        if not isinstance(impact_hit, dict):
            impact_hit = historical_cached.get(plan["ref"])
            impact_scope = "historical_adapter_impact"
        external_matches = (
            bool(missing_environment_files)
            or impact_hit.get("external_tool_key", "none") == external_key
        ) if isinstance(impact_hit, dict) else False
        if (
            not force and plan.get("sdk") and not plan.get("core_overrides")
            and complete_cached_result(impact_hit, sdk=True) and external_matches
        ):
            impact_hits[plan["ref"]] = (impact_key, impact_hit, impact_scope)
            plan["external_tool_key"] = impact_hit.get("external_tool_key", "none")
            plan["dependency_state_digest"] = impact_hit.get("dependency_state_digest", "historical")
            dependency_bindings[plan["content_digest"]] = ([], "cached-impact")
            continue
        plan["external_tool_key"] = external_key
        if plan.get("validation_configuration_error"):
            dependency_errors[plan["content_digest"]] = plan["validation_configuration_error"]
            paths, package_key = [], "invalid"
        elif missing_environment_files:
            dependency_errors[plan["content_digest"]] = (
                "E_BRANCH_EXTERNAL_TOOL_MISSING:" + ",".join(missing_environment_files)
            )
            paths, package_key = [], "missing-external-tool"
        elif plan.get("validation_requirements"):
            try:
                paths, package_key = provision_requirements(
                    repo, cache_state, plan, python, retry_failed=force,
                    reuse_states=([state] if state != cache_state else []),
                    allow_install=provision_dependencies,
                )
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                dependency_errors[plan["content_digest"]] = str(error)
                paths, package_key = [], "failed"
        else:
            paths, package_key = [], "ambient"
        plan["dependency_state_digest"] = dependency_tree_digest(paths[0]) if paths else "none"
        dependency_bindings[plan["content_digest"]] = (
            paths,
            digest(["parr0t.branch-validation-environment.v1", package_key, external_key]),
        )
    pending, results = {}, {}
    for plan in plans:
        if plan["ref"] in impact_hits:
            key, hit, impact_scope = impact_hits[plan["ref"]]
            plan["dependency_mode"] = "cached_evidence"
            plan["dependency_key"] = hit.get("dependency_key", "historical")
            plan["validation_key"] = key
            results[key] = {**hit, "cached": True, "cache_scope": impact_scope}
            continue
        dependency_paths, dependency_key = dependency_bindings.get(plan["content_digest"], ([], "failed"))
        plan["dependency_mode"] = "isolated" if dependency_paths else "ambient"
        plan["dependency_key"] = dependency_key
        key = digest([SCHEMA, plan["content_digest"], plan["sdk"], validators, environment, dependency_key])
        plan["validation_key"] = key
        if plan["content_digest"] in dependency_errors:
            results[key] = {
                "passed": False,
                "checks": {},
                "error": dependency_errors[plan["content_digest"]],
                "cached": False,
            }
            continue
        hit = cached.get(key)
        if not force and complete_cached_result(hit, sdk=plan["sdk"]):
            results[key] = {**hit, "cached": True}
        else:
            pending.setdefault(key, plan)
    def execute(item: tuple[str, dict]) -> tuple[str, dict]:
        key, plan = item
        snapshot = Path(tempfile.mkdtemp(prefix=key[:12] + "-", dir=state))
        result = {"passed": False, "checks": {}}
        try:
            extract_snapshot(repo, plan["source_commit"], snapshot)
            if plan["additions"]:
                extract_snapshot(repo, plan["commit"], snapshot, plan["additions"])
            initialize_snapshot(snapshot)
            # The pinned main snapshot proves the shared core once. A clean SDK
            # overlay then runs only its branch-owned tests against that exact
            # validated core. Core-diverged branches remain manual-review
            # targets and retain a full-suite audit.
            test_paths = plan["adapter_tests"] if plan["sdk"] and not plan["core_overrides"] else None
            dependency_paths = dependency_bindings[plan["content_digest"]][0]
            result = run_checks(
                snapshot, python, plan["sdk"], state / f"{key}.log",
                test_paths, dependency_paths,
            )
            if dependency_paths and dependency_tree_digest(dependency_paths[0]) != plan.get("dependency_state_digest"):
                result.update({"passed": False, "error": "E_BRANCH_DEPENDENCY_STATE_CHANGED"})
            current_external_key, missing = external_environment_digest(
                plan.get("required_environment_files", [])
            )
            if missing or current_external_key != plan.get("external_tool_key"):
                result.update({"passed": False, "error": "E_BRANCH_EXTERNAL_TOOL_CHANGED"})
            if plan["sdk"] and not plan["adapter_tests"]:
                result.update({"passed": False, "error": "E_SDK_TESTS_MISSING"})
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            result.update(passed=False, error=type(error).__name__)
        return key, {**result, "cached": False}
    with ThreadPoolExecutor(max_workers=max(1, jobs)) as executor:
        for key, result in executor.map(execute, pending.items()):
            results[key] = result
    rows = []
    for plan in plans:
        result = {**results[plan["validation_key"]]}
        result["checks"] = {
            name: {**check} for name, check in result.get("checks", {}).items()
        }
        skipped = result.get("checks", {}).get("tests", {}).get("skipped", 0)
        if skipped:
            result["passed"] = False
            result["error"] = "E_BRANCH_VALIDATION_TESTS_SKIPPED"
            result["checks"]["tests"].update(
                passed=False,
                complete=False,
                issue_code="E_BRANCH_VALIDATION_TESTS_SKIPPED",
            )
        if plan["core_overrides"]:
            compatibility = "core_diverged"
        elif not result["passed"] or skipped:
            compatibility = "unverified"
        elif plan["merge_base"] == plan["main_commit"]:
            compatibility = "up_to_date"
        elif plan["core_current"]:
            compatibility = "up_to_date_compatible"
        else:
            compatibility = "update_ready"
        action = ("skip_update" if compatibility in {"up_to_date", "up_to_date_compatible"}
                  else "update_required" if compatibility == "update_ready" else "manual_review")
        rows.append({**plan, **result, "compatibility": compatibility, "update_action": action})
    impact_results = dict(impact_cached)
    for plan in plans:
        if not plan.get("sdk") or plan.get("core_overrides"):
            continue
        if force:
            impact_results.pop(plan["impact_validation_key"], None)
        result = results.get(plan.get("validation_key", ""))
        if not complete_cached_result(result, sdk=True):
            continue
        impact_results[plan["impact_validation_key"]] = {
            **{key: value for key, value in result.items() if key not in {"cached", "cache_scope"}},
            "external_tool_key": plan.get("external_tool_key", "none"),
            "dependency_key": plan.get("dependency_key", "historical"),
            "dependency_state_digest": plan.get("dependency_state_digest", "historical"),
            "evidence_content_digest": plan["content_digest"],
            "impact_paths": plan.get("adapter_impact_paths", []),
        }
    cache_payload = json.dumps({
        "schema": SCHEMA,
        "results": {**cached, **{
            key: {name: value for name, value in result.items() if name not in {"cached", "cache_scope"}}
            for key, result in results.items()
        }},
        "impact_results": impact_results,
    }, indent=2) + "\n"
    cache_path.write_text(cache_payload, encoding="utf-8")
    if cache_state != state:
        (state / "cache.json").write_text(cache_payload, encoding="utf-8")
    report = {"schema": SCHEMA, "main_commit": plans[0]["main_commit"], "branches": rows,
              "executed": len(pending), "reused": sum(row["cached"] for row in rows),
              "checks_passed": all(
                  row["passed"] and row.get("checks", {}).get("tests", {}).get("skipped") == 0
                  for row in rows
              ),
              "all_compatible": all(row["update_action"] == "skip_update" for row in rows)}
    report_payload = json.dumps(report, indent=2) + "\n"
    (state / "last-report.json").write_text(report_payload, encoding="utf-8")
    if cache_state != state:
        (cache_state / "last-report.json").write_text(report_payload, encoding="utf-8")
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=ROOT)
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--cache-dir", type=Path,
                        help="Stable external evidence/dependency cache; default: one repository-wide sibling cache")
    parser.add_argument("--main-ref", default="origin/main")
    parser.add_argument("--ref", action="append", help="Repeat for a subset; default: all origin tracking branches")
    parser.add_argument("--python", default=sys.executable)
    parser.add_argument("--environment-key", default="", help="Invalidate when external tools or editable dependencies change")
    parser.add_argument("--jobs", type=int, choices=range(1, 9), default=DEFAULT_VALIDATION_JOBS)
    parser.add_argument("--force", action="store_true", help="Ignore previous passing validation")
    parser.add_argument("--provision-dependencies", action="store_true",
                        help="Allow installing missing declared environments; exact cached environments are reused without this flag")
    parser.add_argument("--orphan-base", help="Explicit 3-way merge base commit for orphan snapshot branches")
    args = parser.parse_args(argv)
    cache_dir = args.cache_dir or default_cache_dir(args.repo)
    report = audit_branches(args.repo, args.state_dir, main_ref=args.main_ref, refs=args.ref,
                            python=args.python, environment_key=args.environment_key, jobs=args.jobs, force=args.force,
                            provision_dependencies=args.provision_dependencies, cache_dir=cache_dir,
                            orphan_base=args.orphan_base)
    print(json.dumps(report, indent=2))
    return 0 if report["checks_passed"] and report["all_compatible"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
