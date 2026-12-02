# Launcher-neutral filesystem package

`parr0t.filesystem.patch/v1` is the standard Windows distribution format for a game that should not use Steam discovery. It shares the fixed `parr0t.windows-installer/v2` lifecycle with Steam packages but never searches or changes a launcher, store account, launch option, shortcut, or client process.

## Build

Keep the completed payload, package spec, checkpoint, and ZIP in the private game workspace. Distribution requires a full release checkpoint; a local-only package may use a local integrity checkpoint when `required_for_distribution` is false. Either mode still validates package ownership, payload hashes, source lineage, and per-target integrity. A minimal spec is:

```json
{
  "patch_id": "synthetic-localization",
  "release_id": "r1",
  "display_name": "Synthetic localization patch",
  "checkpoint_file": "parr0t-release-checkpoint.json",
  "target": {
    "required_files": ["synthetic-game.exe"],
    "source_bindings": []
  },
  "replace_files": [],
  "custom_errors": []
}
```

For a local-only integrity package, set workspace configuration `release_checkpoint.required_for_distribution` to `false`. Instead of `checkpoint_file`, the package spec may supply this exact generation request:

```json
{
  "local_checkpoint": {
    "inventory": "inventory.json",
    "results": "translation-results.json",
    "ownership": {
      "owner": "Authorized owner",
      "license": "License identifier"
    }
  }
}
```

`inventory` and `results` name existing paths within the workspace; `ownership` requires both explicit nonempty `owner` and `license`. The packager validates the inventory and results, derives and validates the local integrity checkpoint, then binds it into the private generated package spec. Do not supply both `local_checkpoint` and `checkpoint_file`. This mode is not publication-ready; it does not waive payload and result integrity checks.

Build and verify with:

```text
game-l10n filesystem-package --workspace <workspace> --payload <payload> --spec <spec.json> --output <patch.zip>
game-l10n verify-filesystem-package --workspace <workspace> --package <patch.zip>
```

For an activated locale-catalog adapter, the `locale_local_package`
data-plane purpose binds the reviewed pack input and a workspace-owned
`pack_local_locale.py` runner to an isolated build. Its sealed local ZIP is
not a claim of image, font, or runtime completion.

For an activated private display-extraction SDK, `prepare-data-plane-task --worker-role source_probe --purpose extractor_preparation --prepare-display-application` binds the attested inventory and exact final text to adapter preparation. Apply only verified display values or render-use projections, and prove reversal on a synthetic fixture. This step does not produce a ZIP or waive other delivery gates.

`verified_partial_local_package` is a separate, explicitly authorized local build from sealed, verified-only text and image payloads. Its README and release ID identify the incomplete scope; the local checkpoint covers only included text. It does not change the canonical inventory or attest complete localization.
Prepare it with `--worker-role source_probe --purpose verified_partial_local_package --user-requested-partial-package`. Core seals it separately from full delivery and verifies that every checkpoint entry exactly matches the ordered accepted results. Use a `partial-` release ID and identify omissions in the package display name printed in its README.

For a user-approved reviewed-only text patch, first bind the current inventory's
unresolved-display omission and run `collect-reviewed-candidates --scan-collected-batches`.
The resulting binding retains only source-matching locked approvals, in inventory
order. Pass it as `--reviewed-text-input` to the display application preparation
and local partial package tasks. This text-only route does not reuse media,
unreviewed candidates, or the canonical full-delivery result.
The MZ packer checks the exact ordered engine control sequences in this input.
Candidates that fail its bound control rule are counted and left unchanged;
they do not enter the package.
On an ended build error, `--reviewed-pack-repair-from <ended-pack-relay>`
binds repair to that failure and the same reviewed-only input without replaying
the failed build or changing which targets were approved.
`reviewed-text-package-status --relay <pack-relay>` returns only the sealed
success artifact locator and count, or the categorical failure.

When the user explicitly requests a local work-in-progress ZIP containing
safe unreviewed text, add `--include-current-safe-drafts --user-requested`
to `collect-reviewed-candidates --scan-collected-batches`. It freezes exact
locked approvals and the current, unambiguous imported translation or
signed review-queue candidates. Only bound display operands that pass
target-language, placeholder, integrity, and ordered engine-control checks
may be included. Unreviewed entries remain `accepted_unreviewed`; missing,
conflicting, or unsafe entries are omitted without changing their workflow
status. Bind the resulting file to a distinct partial package task. The SDK
applies and reverses the selected operands from bound original bytes and the
Core verifies the finished ZIP against the snapshot. Semantic work on other
checkpoints does not wait for this local build.
If current source files differ, the offline snapshot may use only an exact,
inventory-bound original backup. Older snapshots could omit unavailable files
in their entirety. Repair snapshots that reuse context, retain previous package
entries, or emit a missing workset require every selected file in the ZIP.
They reuse only exact, unambiguous display bindings; new positions are not
marked reviewed. Existing candidates stay on their review or repair routes.
Certified plugin menu values and help render arguments may be patched without
editing control operands. The installer keeps its original source-hash checks.
Apply and restore the selected literal ranges in ordered passes; verification
must not copy the remaining source or rebuild a file once per operand.

When the user explicitly accepts an exact same-model review outcome, a bounded
disposition may append those rows as `accepted_unreviewed` to an existing local
text package. The base ZIP and user-acceptance receipt are hash-bound. Only the
owning payload bytes may change; existing replacements, original hashes and
backup paths stay unchanged. No same-model result is marked independently reviewed.

The generated ZIP layout is fixed:

```text
Install-Translation-Patch.bat
Install-Translation-Patch.ps1
parr0t-patch-manifest.json
parr0t-release-checkpoint.json
README.txt
payload/...
```

## Runtime behavior

The player selects Install/Update, Restore, or Verify installed state. At startup the installer captures its current working directory. `-GameRoot` accepts an absolute path or a path relative to that captured directory, including `./`, `../`, `.\\`, and `..\\`. It trims surrounding whitespace and one matching pair of outer single or double quotes, so a path pasted or dragged into the prompt is handled consistently. When `-GameRoot` is omitted, the installer first treats the captured current directory as the game folder; if its target markers do not match, the installer asks for an absolute or relative path or accepts a folder dragged into the window. A missing path and an existing folder that lacks the required game markers produce distinct player guidance under `PARR0T-E002`. `target.required_files` performs a presence check. Optional `target.source_bindings` use the same path/size/SHA-256/custom-error structure and original-backup rules as Steam source bindings.

The installer:

- manages only manifest and receipt-owned files;
- identifies ownership through `parr0t-patch-status.txt` and `.parr0t/<patch-id>.json`;
- refuses an unowned collision;
- preserves every declared original replacement once and restores it;
- requires the same one-shot runtime approval for noninteractive mutation;
- never launches the game or modifies a store/launcher.

Building or validating the ZIP is read-only with respect to the game. Installing, updating, or restoring it remains a separately authorized runtime action. An engine SDK may construct the payload, but it may not invent another public installer shape or per-game lifecycle.
