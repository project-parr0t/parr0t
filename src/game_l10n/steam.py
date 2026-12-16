from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import zipfile
from importlib import resources
from pathlib import Path, PurePosixPath
from typing import Any

from .errors import GameL10nError
from .release_checkpoint import (
    CHECKPOINT_NAME,
    CHECKPOINT_SCHEMA,
    ReleaseCheckpointError,
    canonical_checkpoint_bytes,
    validate_release_checkpoint,
)

MANIFEST_NAME = "parr0t-patch-manifest.json"
INSTALLER_PS1 = "Install-Translation-Patch.ps1"
INSTALLER_BAT = "Install-Translation-Patch.bat"
README_NAME = "README.txt"
STATUS_FILE_NAME = "parr0t-patch-status.txt"
INSTALLED_STATE_SCHEMA = "parr0t.installed-state-inspection/v1"
SCHEMA = "parr0t.steam.patch/v4"
INSTALLER_CONTRACT = "parr0t.windows-installer/v2"
INSTALLER_UI_LOCALE = "ko-KR"
INSTALLER_PUBLIC_ERROR_CODES = frozenset(
    {
        "PARR0T-E001",
        "PARR0T-E002",
        "PARR0T-E005",
        "PARR0T-E006",
        "PARR0T-E007",
        "PARR0T-E008",
        "PARR0T-E009",
        "PARR0T-E010",
        "PARR0T-E011",
        "PARR0T-E012",
        "PARR0T-E099",
    }
)
INSTALLER_SUCCESS_CODES = frozenset(
    {"PARR0T-S001", "PARR0T-S002", "PARR0T-S003", "PARR0T-S004"}
)
INSTALLER_MENU_LABELS = (
    "1. 설치 또는 업데이트",
    "2. 복원",
    "3. 설치 상태 확인",
)
_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")
_CUSTOM_INTERNAL_CODE = re.compile(r"^E_CUSTOM_[A-Z0-9_]{1,72}$")
_CUSTOM_PUBLIC_CODE = re.compile(r"^PARR0T-[A-Z0-9][A-Z0-9-]{1,30}-E\d{3}$")
_RESERVED_ROOTS = {
    MANIFEST_NAME.casefold(),
    INSTALLER_PS1.casefold(),
    INSTALLER_BAT.casefold(),
    README_NAME.casefold(),
    CHECKPOINT_NAME.casefold(),
    STATUS_FILE_NAME.casefold(),
    ".parr0t",
}
_ZIP_TIME = (1980, 1, 1, 0, 0, 0)


class SteamPackageError(GameL10nError):
    pass


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _manifest_fingerprint(manifest: dict[str, Any]) -> str:
    lines = [
        f"schema:{manifest['schema']}",
        f"patch_id:{manifest['patch_id']}",
        f"release_id:{manifest['release_id']}",
        f"display_name:{manifest['display_name']}",
        f"installer.contract:{manifest['installer']['contract']}",
        f"installer.ui_locale:{manifest['installer']['ui_locale']}",
        f"installer.status_file:{manifest['installer']['status_file']}",
        "installer.operations:" + ",".join(manifest["installer"]["operations"]),
        f"steam.app_id:{manifest['steam']['app_id']}",
        f"steam.install_dir:{manifest['steam']['install_dir']}",
        f"checkpoint.path:{manifest['checkpoint']['path']}",
        f"checkpoint.schema:{manifest['checkpoint']['schema']}",
        f"checkpoint.bytes:{manifest['checkpoint']['bytes']}",
        f"checkpoint.sha256:{manifest['checkpoint']['sha256']}",
    ]
    lines.extend(
        "installer.custom:{internal_code}\t{public_code}\t{message}\t{resolution}".format(**item)
        for item in manifest["installer"]["custom_errors"]
    )
    lines.extend(
        f"installer.replace:{item['path']}\t{item['backup_path']}"
        for item in manifest["installer"]["replace_files"]
    )
    lines.extend(f"steam.required:{item}" for item in manifest["steam"]["required_files"])
    lines.extend(
        "steam.source_binding:{path}\t{bytes}\t{sha256}\t{error_code}".format(**item)
        for item in manifest["steam"].get("source_bindings", [])
    )
    lines.extend(
        f"file:{item['path']}\t{item['bytes']}\t{item['sha256']}" for item in manifest["files"]
    )
    return _sha256(("\n".join(lines) + "\n").encode("utf-8"))


def _safe_relative(value: str, *, field: str) -> str:
    normalized = value.replace("\\", "/")
    parts = normalized.split("/")
    if not normalized or any(part in {"", ".", ".."} for part in parts):
        raise SteamPackageError(f"{field} must be a safe relative path: {value!r}")
    if any(character in '<>:"|?*' or ord(character) < 32 for character in normalized):
        raise SteamPackageError(f"{field} contains unsupported Windows path characters: {value!r}")
    for part in parts:
        device = part.split(".", 1)[0].rstrip(" ")
        if part.endswith((".", " ")) or re.fullmatch(
            r"CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|COM[1-9¹²³]|LPT[1-9¹²³]", device, re.IGNORECASE
        ):
            raise SteamPackageError(f"{field} contains a Windows path alias or device: {value!r}")
    return "/".join(parts)


def _string(payload: dict[str, Any], key: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or not value.strip():
        raise SteamPackageError(f"spec field {key!r} must be a non-empty string")
    return value.strip()


def _plain_message(value: Any, *, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise SteamPackageError(f"{field} must be a non-empty string")
    value = value.strip()
    if len(value) > 240 or any(ord(character) < 32 for character in value):
        raise SteamPackageError(f"{field} must be one plain-text line of at most 240 characters")
    return value


def _custom_errors(payload: dict[str, Any]) -> list[dict[str, str]]:
    configured = payload.get("custom_errors", [])
    if not isinstance(configured, list):
        raise SteamPackageError("spec field 'custom_errors' must be a list")
    result: list[dict[str, str]] = []
    internal_seen: set[str] = set()
    public_seen: set[str] = set()
    for index, item in enumerate(configured):
        if not isinstance(item, dict):
            raise SteamPackageError(f"custom_errors[{index}] must be an object")
        internal = _plain_message(item.get("internal_code"), field=f"custom_errors[{index}].internal_code")
        public = _plain_message(item.get("public_code"), field=f"custom_errors[{index}].public_code")
        if not _CUSTOM_INTERNAL_CODE.fullmatch(internal):
            raise SteamPackageError("custom internal codes must use E_CUSTOM_<NAME>")
        if not _CUSTOM_PUBLIC_CODE.fullmatch(public):
            raise SteamPackageError("custom public codes must use PARR0T-<SCOPE>-E###")
        if internal in internal_seen or public in public_seen:
            raise SteamPackageError("custom error codes must be unique")
        internal_seen.add(internal)
        public_seen.add(public)
        result.append(
            {
                "internal_code": internal,
                "public_code": public,
                "message": _plain_message(item.get("message"), field=f"custom_errors[{index}].message"),
                "resolution": _plain_message(
                    item.get("resolution"), field=f"custom_errors[{index}].resolution"
                ),
            }
        )
    return sorted(result, key=lambda item: (item["public_code"], item["internal_code"]))


def _replace_files(payload: dict[str, Any], patch_id: str) -> list[dict[str, str]]:
    configured = payload.get("replace_files", [])
    if not isinstance(configured, list):
        raise SteamPackageError("spec field 'replace_files' must be a list")
    result: list[dict[str, str]] = []
    targets: set[str] = set()
    backups: set[str] = set()
    for index, item in enumerate(configured):
        if not isinstance(item, dict):
            raise SteamPackageError(f"replace_files[{index}] must be an object")
        path = _safe_relative(str(item.get("path", "")), field=f"replace_files[{index}].path")
        default_backup = f".parr0t/backups/{patch_id}/{path}"
        backup = _safe_relative(
            str(item.get("backup_path", default_backup)),
            field=f"replace_files[{index}].backup_path",
        )
        path_folded = path.casefold()
        backup_folded = backup.casefold()
        if path_folded == backup_folded:
            raise SteamPackageError("replacement path and backup path must differ")
        if path_folded in targets or backup_folded in backups:
            raise SteamPackageError("replacement and backup paths must be unique")
        if path_folded == STATUS_FILE_NAME.casefold() or backup_folded == STATUS_FILE_NAME.casefold():
            raise SteamPackageError("replacement entries cannot use the patch status filename")
        if backup_folded in {".parr0t", f".parr0t/{patch_id}.json".casefold()}:
            raise SteamPackageError("replacement backup path collides with installer state")
        targets.add(path_folded)
        backups.add(backup_folded)
        result.append({"path": path, "backup_path": backup})
    if targets & backups:
        raise SteamPackageError("a replacement backup path cannot also be a replacement target")
    return sorted(result, key=lambda item: item["path"].casefold())


def _source_bindings(
    steam: dict[str, Any], custom_errors: list[dict[str, str]], *, field: str = "steam"
) -> list[dict[str, Any]]:
    configured = steam.get("source_bindings", [])
    if not isinstance(configured, list):
        raise SteamPackageError(f"spec field '{field}.source_bindings' must be a list")
    registered_errors = {item["internal_code"] for item in custom_errors}
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, item in enumerate(configured):
        if not isinstance(item, dict):
            raise SteamPackageError(f"{field}.source_bindings[{index}] must be an object")
        path = _safe_relative(
            str(item.get("path", "")), field=f"{field}.source_bindings[{index}].path"
        )
        folded = path.casefold()
        if folded in seen:
            raise SteamPackageError(f"{field}.source_bindings paths must be case-insensitively unique")
        byte_count = item.get("bytes")
        if not isinstance(byte_count, int) or isinstance(byte_count, bool) or byte_count < 0:
            raise SteamPackageError(
                f"{field}.source_bindings[{index}].bytes must be a non-negative integer"
            )
        sha256 = item.get("sha256")
        if not isinstance(sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", sha256):
            raise SteamPackageError(
                f"{field}.source_bindings[{index}].sha256 must be a lowercase SHA-256 digest"
            )
        error_code = item.get("error_code")
        if not isinstance(error_code, str) or error_code not in registered_errors:
            raise SteamPackageError(
                f"{field}.source_bindings[{index}].error_code must reference a registered custom error"
            )
        seen.add(folded)
        result.append(
            {
                "path": path,
                "bytes": byte_count,
                "sha256": sha256,
                "error_code": error_code,
            }
        )
    return sorted(result, key=lambda item: item["path"].casefold())


def _load_spec(path: Path) -> dict[str, Any]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise SteamPackageError("Steam package spec must be a JSON object")
    patch_id = _string(payload, "patch_id")
    release_id = _string(payload, "release_id")
    display_name = _string(payload, "display_name")
    if any(ord(character) < 32 for character in display_name):
        raise SteamPackageError("display_name must not contain control characters")
    if not _SAFE_ID.fullmatch(patch_id):
        raise SteamPackageError("patch_id must contain only letters, digits, dot, underscore, and hyphen")
    if not _SAFE_ID.fullmatch(release_id):
        raise SteamPackageError("release_id must contain only letters, digits, dot, underscore, and hyphen")
    steam = payload.get("steam")
    if not isinstance(steam, dict):
        raise SteamPackageError("spec field 'steam' must be an object")
    app_id = _string(steam, "app_id")
    install_dir = _string(steam, "install_dir")
    if not app_id.isdecimal():
        raise SteamPackageError("steam.app_id must contain decimal digits only")
    if (
        any(item in install_dir for item in ("/", "\\", ":"))
        or install_dir in {".", ".."}
        or any(ord(character) < 32 for character in install_dir)
    ):
        raise SteamPackageError("steam.install_dir must be one directory name")
    required_files = steam.get("required_files", [])
    if not isinstance(required_files, list) or not all(isinstance(item, str) for item in required_files):
        raise SteamPackageError("steam.required_files must be a list of relative paths")
    custom_errors = _custom_errors(payload)
    replace_files = _replace_files(payload, patch_id)
    source_bindings = _source_bindings(steam, custom_errors)
    return {
        "schema": SCHEMA,
        "patch_id": patch_id,
        "release_id": release_id,
        "display_name": display_name,
        "checkpoint_file": _safe_relative(
            _string(payload, "checkpoint_file"), field="checkpoint_file"
        ),
        "installer": {
            "contract": INSTALLER_CONTRACT,
            "ui_locale": INSTALLER_UI_LOCALE,
            "status_file": STATUS_FILE_NAME,
            "operations": ["install", "restore", "verify"],
            "interactive_authorization": "menu_confirmation",
            "automation_authorization": "runtime_approval_v1",
            "custom_errors": custom_errors,
            "replace_files": replace_files,
        },
        "steam": {
            "app_id": app_id,
            "install_dir": install_dir,
            "required_files": [_safe_relative(item, field="steam.required_files") for item in required_files],
            "source_bindings": source_bindings,
        },
    }


def _payload_files(root: Path) -> list[tuple[str, bytes]]:
    if not root.is_dir():
        raise SteamPackageError(f"Payload directory does not exist: {root}")
    result: list[tuple[str, bytes]] = []
    seen: set[str] = set()
    pending = [root]
    while pending:
        for path in pending.pop().iterdir():
            if path.is_symlink() or getattr(path.lstat(), "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise SteamPackageError(f"Payload symlinks and reparse points are not supported: {path}")
            if path.is_dir():
                pending.append(path)
                continue
            if not path.is_file():
                continue
            relative = _safe_relative(path.relative_to(root).as_posix(), field="payload path")
            folded = relative.casefold()
            if folded in seen:
                raise SteamPackageError(f"Payload contains case-insensitive duplicate paths: {relative}")
            if relative.split("/", 1)[0].casefold() in _RESERVED_ROOTS:
                raise SteamPackageError(f"Payload path uses a reserved package name: {relative}")
            seen.add(folded)
            result.append((relative, path.read_bytes()))
    if not result:
        raise SteamPackageError("Payload directory contains no files")
    return sorted(result, key=lambda item: item[0].casefold())


def _template(name: str) -> bytes:
    data = resources.files("game_l10n").joinpath("templates", name).read_bytes()
    if name.casefold().endswith(".ps1") and not data.startswith(b"\xef\xbb\xbf"):
        return b"\xef\xbb\xbf" + data
    return data


def _readme(manifest: dict[str, Any]) -> bytes:
    text = (
        f"{manifest['display_name']}\n\n"
        f"패치 ID: {manifest['patch_id']}\n"
        f"배포 버전: {manifest['release_id']}\n\n"
        "1. 이 ZIP을 게임 폴더 밖의 원하는 위치에 모두 압축 해제합니다.\n"
        f"2. {INSTALLER_BAT}을 더블클릭합니다.\n"
        "3. 화면에서 설치, 복원 또는 설치 상태 확인을 선택합니다.\n\n"
        "설치기는 Steam 게임 위치를 자동으로 찾고, 찾지 못하면 게임 폴더를 물어봅니다.\n"
        "사용자가 메뉴에서 선택하고 최종 확인한 작업은 별도의 Parr0t 승인 파일이 필요하지 않습니다.\n"
        "에이전트나 스크립트의 비대화형 설치/복원은 정확한 작업 범위 승인이 필요하며, 명시적으로 허용된 경우에만 만료 전 재사용할 수 있습니다.\n"
        f"설치 상태와 패치 ID는 게임 폴더의 {STATUS_FILE_NAME}에서 확인합니다.\n"
        "설치기는 이 패치의 영수증에 기록된 파일만 관리하며 다른 게임 파일은 변경하지 않습니다.\n"
        f"{CHECKPOINT_NAME}은 배포 무결성을 기록하며, 전체 체크포인트 모드는 향후 업데이트 정보도 포함합니다.\n"
    )
    return text.encode("utf-8")


def _zip_entry(archive: zipfile.ZipFile, name: str, data: bytes) -> None:
    info = zipfile.ZipInfo(name, _ZIP_TIME)
    info.compress_type = zipfile.ZIP_DEFLATED
    info.external_attr = 0o100644 << 16
    archive.writestr(info, data)


def build_steam_package(
    payload_root: Path, spec_path: Path, output_path: Path, *,
    required_for_distribution: bool = True,
) -> dict[str, Any]:
    payload_root = payload_root.resolve()
    spec_path = spec_path.resolve()
    output_path = output_path.resolve()
    if not spec_path.is_file():
        raise SteamPackageError(f"Steam package spec does not exist: {spec_path}")
    try:
        output_path.relative_to(payload_root)
    except ValueError:
        pass
    else:
        raise SteamPackageError("Package output must not be inside the payload directory")

    manifest = _load_spec(spec_path)
    checkpoint_relative = manifest.pop("checkpoint_file")
    checkpoint_path = (spec_path.parent / checkpoint_relative).resolve()
    try:
        checkpoint_path.relative_to(spec_path.parent.resolve())
    except ValueError as error:
        raise SteamPackageError("checkpoint_file must stay beside or below the package spec") from error
    if not checkpoint_path.is_file():
        raise SteamPackageError(f"Release checkpoint does not exist: {checkpoint_path}")
    try:
        checkpoint, checkpoint_bytes = canonical_checkpoint_bytes(
            checkpoint_path,
            expected_patch_id=manifest["patch_id"],
            expected_release_id=manifest["release_id"],
        )
    except ReleaseCheckpointError as error:
        raise SteamPackageError(str(error)) from error
    if not isinstance(required_for_distribution, bool):
        raise SteamPackageError("required_for_distribution must be boolean")
    if required_for_distribution and checkpoint["schema"] != CHECKPOINT_SCHEMA:
        raise SteamPackageError("Distribution requires a full future-update release checkpoint")
    manifest["checkpoint"] = {
        "path": CHECKPOINT_NAME,
        "schema": checkpoint["schema"],
        "bytes": len(checkpoint_bytes),
        "sha256": _sha256(checkpoint_bytes),
    }
    payload = _payload_files(payload_root)
    payload_paths = {relative.casefold() for relative, _ in payload}
    replacement_paths = {
        replacement["path"].casefold() for replacement in manifest["installer"]["replace_files"]
    }
    for replacement in manifest["installer"]["replace_files"]:
        if replacement["path"].casefold() not in payload_paths:
            raise SteamPackageError("every replacement path must have a corresponding payload file")
        if replacement["backup_path"].casefold() in payload_paths:
            raise SteamPackageError("a replacement backup path cannot be part of the payload")
    for binding in manifest["steam"]["source_bindings"]:
        if binding["path"].casefold() in payload_paths - replacement_paths:
            raise SteamPackageError(
                "a source-bound payload path must be declared as an original-file replacement"
            )
    manifest["files"] = [
        {"path": relative, "bytes": len(data), "sha256": _sha256(data)}
        for relative, data in payload
    ]
    manifest["artifact_fingerprint"] = _manifest_fingerprint(manifest)
    manifest_bytes = (json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")
    entries = [
        (INSTALLER_BAT, _template(INSTALLER_BAT)),
        (INSTALLER_PS1, _template(INSTALLER_PS1)),
        (MANIFEST_NAME, manifest_bytes),
        (CHECKPOINT_NAME, checkpoint_bytes),
        (README_NAME, _readme(manifest)),
        *((f"payload/{relative}", data) for relative, data in payload),
    ]
    output_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = output_path.with_name(f".{output_path.name}.tmp")
    try:
        with zipfile.ZipFile(temporary, "w") as archive:
            for name, data in entries:
                _zip_entry(archive, name, data)
        os.replace(temporary, output_path)
    finally:
        temporary.unlink(missing_ok=True)
    result = validate_steam_package(output_path)
    result["output"] = str(output_path)
    return result


def validate_steam_package(package_path: Path) -> dict[str, Any]:
    package_path = package_path.resolve()
    if not package_path.is_file():
        raise SteamPackageError(f"Steam package does not exist: {package_path}")
    with zipfile.ZipFile(package_path, "r") as archive:
        names = archive.namelist()
        if len(names) != len(set(name.casefold() for name in names)):
            raise SteamPackageError("Package contains duplicate or case-colliding paths")
        required = {
            INSTALLER_BAT,
            INSTALLER_PS1,
            MANIFEST_NAME,
            CHECKPOINT_NAME,
            README_NAME,
        }
        if not required.issubset(names):
            raise SteamPackageError(
                "Package is missing an installer, manifest, release checkpoint, or README"
            )
        manifest = json.loads(archive.read(MANIFEST_NAME).decode("utf-8"))
        installer_bytes = archive.read(INSTALLER_PS1)
        installer_sha256 = _sha256(installer_bytes)
        if manifest.get("schema") != SCHEMA:
            raise SteamPackageError("Package manifest schema is not supported")
        checkpoint_contract = manifest.get("checkpoint")
        checkpoint_bytes = archive.read(CHECKPOINT_NAME)
        checkpoint = json.loads(checkpoint_bytes.decode("utf-8"))
        if not isinstance(checkpoint_contract, dict) or checkpoint_contract != {
            "path": CHECKPOINT_NAME,
            "schema": checkpoint.get("schema") if isinstance(checkpoint, dict) else None,
            "bytes": len(checkpoint_bytes),
            "sha256": _sha256(checkpoint_bytes),
        }:
            raise SteamPackageError("Package release checkpoint binding is invalid")
        try:
            validate_release_checkpoint(
                checkpoint,
                expected_patch_id=str(manifest.get("patch_id", "")),
                expected_release_id=str(manifest.get("release_id", "")),
            )
        except ReleaseCheckpointError as error:
            raise SteamPackageError(str(error)) from error
        canonical_checkpoint = (
            json.dumps(checkpoint, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
        ).encode("utf-8")
        if checkpoint_bytes != canonical_checkpoint:
            raise SteamPackageError("Package release checkpoint is not canonical")
        installer_contract = manifest.get("installer")
        if not isinstance(installer_contract, dict):
            raise SteamPackageError("Package installer contract is not supported")
        custom_errors = installer_contract.get("custom_errors")
        expected_contract = {
            "contract": INSTALLER_CONTRACT,
            "ui_locale": INSTALLER_UI_LOCALE,
            "status_file": STATUS_FILE_NAME,
            "operations": ["install", "restore", "verify"],
            "interactive_authorization": "menu_confirmation",
            "automation_authorization": "runtime_approval_v1",
            "custom_errors": custom_errors,
            "replace_files": installer_contract.get("replace_files"),
        }
        if installer_contract != expected_contract:
            raise SteamPackageError("Package installer contract is not supported")
        # Reuse the spec validator so archive authors cannot smuggle malformed or
        # core-overriding custom error definitions into the data-driven registry.
        validated_custom = _custom_errors({"custom_errors": custom_errors})
        if custom_errors != validated_custom:
            raise SteamPackageError("Package custom error registry is not canonical")
        display_name = manifest.get("display_name")
        if not isinstance(display_name, str) or not display_name.strip() or any(ord(character) < 32 for character in display_name):
            raise SteamPackageError("Package display_name is invalid")
        steam_contract = manifest.get("steam")
        if not isinstance(steam_contract, dict):
            raise SteamPackageError("Package Steam contract is not supported")
        app_id = steam_contract.get("app_id")
        install_dir = steam_contract.get("install_dir")
        if not isinstance(app_id, str) or not app_id.isdecimal():
            raise SteamPackageError("steam.app_id must contain decimal digits only")
        if (
            not isinstance(install_dir, str)
            or not install_dir.strip()
            or any(item in install_dir for item in ("/", "\\", ":"))
            or install_dir in {".", ".."}
            or any(ord(character) < 32 for character in install_dir)
        ):
            raise SteamPackageError("steam.install_dir must be one directory name")
        required_files = steam_contract.get("required_files")
        if not isinstance(required_files, list) or not all(isinstance(item, str) for item in required_files):
            raise SteamPackageError("steam.required_files must be a list of relative paths")
        for req_file in required_files:
            _safe_relative(req_file, field="steam.required_files")
        source_bindings = steam_contract.get("source_bindings", [])
        validated_bindings = _source_bindings(
            {"source_bindings": source_bindings}, validated_custom
        )
        if "source_bindings" in steam_contract and source_bindings != validated_bindings:
            raise SteamPackageError("Package source binding registry is not canonical")
        validated_replacements = _replace_files(
            {"replace_files": installer_contract.get("replace_files")}, str(manifest.get("patch_id", ""))
        )
        if installer_contract.get("replace_files") != validated_replacements:
            raise SteamPackageError("Package replacement registry is not canonical")
        installer_text = installer_bytes.decode("utf-8-sig")
        lowered_installer = installer_text.casefold()
        if "localconfig.vdf" in lowered_installer or "steam.exe -shutdown" in lowered_installer:
            raise SteamPackageError("Installer must not edit Steam client configuration or shut down Steam")
        if re.search(r"\b(?:stop-process|taskkill)\b[^\r\n]{0,100}\bsteam(?:\.exe)?\b", lowered_installer):
            raise SteamPackageError("Installer must not terminate Steam")
        public_errors = set(re.findall(r"PARR0T-E\d{3}", installer_text))
        success_codes = set(re.findall(r"PARR0T-S\d{3}", installer_text))
        if public_errors != set(INSTALLER_PUBLIC_ERROR_CODES):
            raise SteamPackageError("Installer public error registry does not match the contract")
        if success_codes != set(INSTALLER_SUCCESS_CODES):
            raise SteamPackageError("Installer success-message registry does not match the contract")
        files = manifest.get("files")
        if not isinstance(files, list) or not files:
            raise SteamPackageError("Package manifest contains no payload files")
        payload_paths = {str(item.get("path", "")).casefold() for item in files}
        for replacement in validated_replacements:
            if replacement["path"].casefold() not in payload_paths:
                raise SteamPackageError("Replacement path is absent from the payload")
            if replacement["backup_path"].casefold() in payload_paths:
                raise SteamPackageError("Replacement backup path overlaps the payload")
        replacement_paths = {item["path"].casefold() for item in validated_replacements}
        for binding in validated_bindings:
            if binding["path"].casefold() in payload_paths - replacement_paths:
                raise SteamPackageError(
                    "A source-bound payload path is not an original-file replacement"
                )
        fingerprint = manifest.get("artifact_fingerprint")
        if not isinstance(fingerprint, str) or fingerprint != _manifest_fingerprint(manifest):
            raise SteamPackageError("Package artifact fingerprint is invalid")
        expected = required | {f"payload/{item['path']}" for item in files}
        if set(names) != expected:
            raise SteamPackageError("Package entries do not match the manifest")
        for item in files:
            relative = _safe_relative(str(item.get("path", "")), field="manifest file path")
            if relative != item["path"] or relative.split("/", 1)[0].casefold() in _RESERVED_ROOTS:
                raise SteamPackageError("Payload path is noncanonical or uses a reserved package name")
            data = archive.read(f"payload/{relative}")
            if len(data) != int(item.get("bytes", -1)) or _sha256(data) != item.get("sha256"):
                raise SteamPackageError(f"Payload digest mismatch: {relative}")
    return {
        "status": "valid",
        "schema": manifest["schema"],
        "patch_id": manifest["patch_id"],
        "release_id": manifest["release_id"],
        "installer_contract": manifest["installer"]["contract"],
        "checkpoint_schema": manifest["checkpoint"]["schema"],
        "artifact_fingerprint": manifest["artifact_fingerprint"],
        "installer_sha256": installer_sha256,
        "files": len(files),
        "bytes": package_path.stat().st_size,
        "sha256": _sha256(package_path.read_bytes()),
    }


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _installed_path(root: Path, value: str, *, field: str) -> tuple[str, Path]:
    relative = _safe_relative(value, field=field)
    candidate = root.joinpath(*PurePosixPath(relative).parts)
    try:
        candidate.resolve(strict=False).relative_to(root)
    except ValueError as error:
        raise SteamPackageError(f"{field} resolves outside the game root") from error
    return relative, candidate


def _damaged_state(
    root: Path,
    *signals: str,
    patch_id: str | None = None,
    release_id: str | None = None,
) -> dict[str, Any]:
    return {
        "schema": INSTALLED_STATE_SCHEMA,
        "target": str(root),
        "state": "damaged_state",
        "patch_installed": patch_id is not None,
        "possible_game_update": False,
        "patch_id": patch_id,
        "release_id": release_id,
        "signals": list(signals),
        "recommended_action": "stop_before_mutation_and_recover_state",
    }


def inspect_installed_state(game_root: Path) -> dict[str, Any]:
    """Classify a Parr0t installation from receipt hashes without changing it.

    A receipt-owned file mismatch is only an advisory game-update signal: another
    tool or user edit can produce the same result. A missing or changed preserved
    original is damaged state because safe Restore can no longer be assumed.
    """

    root = game_root.resolve()
    if not root.is_dir():
        raise SteamPackageError(f"Game root does not exist: {root}")
    status_path = root / STATUS_FILE_NAME
    state_root = root / ".parr0t"
    if not status_path.is_file():
        orphaned = 0
        if state_root.is_dir():
            orphaned = sum(1 for item in state_root.glob("*.json") if item.is_file())
        if orphaned:
            result = _damaged_state(root, "receipt_without_status")
            result["orphaned_receipts"] = orphaned
            return result
        return {
            "schema": INSTALLED_STATE_SCHEMA,
            "target": str(root),
            "state": "not_installed",
            "patch_installed": False,
            "possible_game_update": False,
            "patch_id": None,
            "release_id": None,
            "signals": ["status_absent"],
            "recommended_action": "treat_as_unpatched",
        }

    try:
        values: dict[str, str] = {}
        for line in status_path.read_text(encoding="utf-8-sig").splitlines():
            key, separator, value = line.partition("=")
            if not separator or not key or key in values:
                raise ValueError("invalid status line")
            values[key] = value
        patch_id = values.get("patch_id")
        release_id = values.get("release_id")
        if (
            values.get("contract") != "parr0t.patch-status/v1"
            or not isinstance(patch_id, str)
            or not _SAFE_ID.fullmatch(patch_id)
            or not isinstance(release_id, str)
            or not _SAFE_ID.fullmatch(release_id)
        ):
            raise ValueError("invalid status values")
    except (OSError, UnicodeError, ValueError):
        return _damaged_state(root, "status_invalid")

    receipt_path = state_root / f"{patch_id}.json"
    if not receipt_path.is_file():
        return _damaged_state(
            root, "receipt_missing", patch_id=patch_id, release_id=release_id
        )
    try:
        receipt = json.loads(receipt_path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return _damaged_state(
            root, "receipt_invalid", patch_id=patch_id, release_id=release_id
        )
    if (
        not isinstance(receipt, dict)
        or receipt.get("patch_id") != patch_id
        or receipt.get("release_id") != release_id
        or not isinstance(receipt.get("files"), list)
        or not receipt["files"]
        or not isinstance(receipt.get("originals", []), list)
    ):
        return _damaged_state(
            root, "receipt_invalid", patch_id=patch_id, release_id=release_id
        )

    matched = 0
    changed: list[dict[str, Any]] = []
    missing: list[dict[str, Any]] = []
    seen: set[str] = set()
    try:
        for index, item in enumerate(receipt["files"]):
            if not isinstance(item, dict):
                raise SteamPackageError("receipt file entry must be an object")
            relative, target = _installed_path(
                root, str(item.get("path", "")), field=f"receipt.files[{index}].path"
            )
            folded = relative.casefold()
            expected_sha = item.get("sha256")
            expected_bytes = item.get("bytes")
            if (
                folded in seen
                or not isinstance(expected_sha, str)
                or not re.fullmatch(r"[0-9a-f]{64}", expected_sha)
                or not isinstance(expected_bytes, int)
                or isinstance(expected_bytes, bool)
                or expected_bytes < 0
            ):
                raise SteamPackageError("receipt file entry is invalid")
            seen.add(folded)
            if not target.is_file():
                missing.append({"path": relative, "recorded_sha256": expected_sha})
                continue
            current_bytes = target.stat().st_size
            current_sha = _file_sha256(target)
            if current_bytes == expected_bytes and current_sha == expected_sha:
                matched += 1
            else:
                changed.append(
                    {
                        "path": relative,
                        "recorded_bytes": expected_bytes,
                        "current_bytes": current_bytes,
                        "recorded_sha256": expected_sha,
                        "current_sha256": current_sha,
                    }
                )
    except (OSError, SteamPackageError):
        return _damaged_state(
            root, "receipt_invalid", patch_id=patch_id, release_id=release_id
        )

    backup_matched = 0
    backup_changed: list[dict[str, Any]] = []
    backup_missing: list[dict[str, Any]] = []
    original_seen: set[str] = set()
    backup_seen: set[str] = set()
    try:
        for index, item in enumerate(receipt.get("originals", [])):
            if not isinstance(item, dict):
                raise SteamPackageError("receipt original entry must be an object")
            original, _ = _installed_path(
                root, str(item.get("path", "")), field=f"receipt.originals[{index}].path"
            )
            backup, backup_path = _installed_path(
                root,
                str(item.get("backup_path", "")),
                field=f"receipt.originals[{index}].backup_path",
            )
            expected_sha = item.get("sha256")
            expected_bytes = item.get("bytes")
            original_key = original.casefold()
            backup_key = backup.casefold()
            if (
                original_key in original_seen
                or backup_key in backup_seen
                or not isinstance(expected_sha, str)
                or not re.fullmatch(r"[0-9a-f]{64}", expected_sha)
                or not isinstance(expected_bytes, int)
                or isinstance(expected_bytes, bool)
                or expected_bytes < 0
            ):
                raise SteamPackageError("receipt original entry is invalid")
            original_seen.add(original_key)
            backup_seen.add(backup_key)
            if not backup_path.is_file():
                backup_missing.append(
                    {"path": original, "backup_path": backup, "recorded_sha256": expected_sha}
                )
                continue
            current_bytes = backup_path.stat().st_size
            current_sha = _file_sha256(backup_path)
            if current_bytes == expected_bytes and current_sha == expected_sha:
                backup_matched += 1
            else:
                backup_changed.append(
                    {
                        "path": original,
                        "backup_path": backup,
                        "recorded_bytes": expected_bytes,
                        "current_bytes": current_bytes,
                        "recorded_sha256": expected_sha,
                        "current_sha256": current_sha,
                    }
                )
    except (OSError, SteamPackageError):
        return _damaged_state(
            root, "receipt_invalid", patch_id=patch_id, release_id=release_id
        )

    payload_changed = bool(changed or missing)
    backup_damaged = bool(backup_changed or backup_missing)
    if backup_damaged:
        state = "damaged_state"
        recommendation = "stop_before_mutation_and_recover_state"
    elif payload_changed:
        state = "possible_game_update"
        recommendation = "revalidate_patch_against_current_game"
    else:
        state = "installed_intact"
        recommendation = "reuse_recorded_patch_state"
    signals: list[str] = []
    if changed:
        signals.append("patched_file_hash_changed")
    if missing:
        signals.append("patched_file_missing")
    if backup_changed:
        signals.append("original_backup_hash_changed")
    if backup_missing:
        signals.append("original_backup_missing")
    if not signals:
        signals.append("recorded_hashes_match")
    return {
        "schema": INSTALLED_STATE_SCHEMA,
        "target": str(root),
        "state": state,
        "patch_installed": True,
        "possible_game_update": payload_changed,
        "patch_id": patch_id,
        "release_id": release_id,
        "signals": signals,
        "tracked_files": {
            "recorded": len(receipt["files"]),
            "matched": matched,
            "changed": changed,
            "missing": missing,
        },
        "original_backups": {
            "recorded": len(receipt.get("originals", [])),
            "matched": backup_matched,
            "changed": backup_changed,
            "missing": backup_missing,
        },
        "recommended_action": recommendation,
    }
