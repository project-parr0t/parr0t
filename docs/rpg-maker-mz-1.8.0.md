# RPG Maker MZ 1.8.0 localization adapter

This branch provides a provenance-free data-plane adapter and cached diagnostic/operation layer for RPG Maker MZ 1.8.0. It inherits context analysis, native-pass orchestration, provider fallback, compact review, candidate generations, checkpoints, and release integrity verification from `main`.

The original game directory is strictly read-only. Every extracted manifest, translation result, patched payload, journal, and archive remains inside the external workspace.

## Package modules

- `game_l10n.rpg_maker_mz.adapter`: deterministic value-level `extract`, `apply_values`, `restore_values`, `unpack`, and `pack` for MZ JSON databases (`Actors.json`, `Classes.json`, `Skills.json`, `Items.json`, `Weapons.json`, `Armors.json`, `Enemies.json`, `States.json`, `System.json`, `CommonEvents.json`, `Troops.json`, `Map*.json`), `plugins.js`, and validated JS display sinks (`EXPECTED_ENGINE_VERSION = "1.8.0"`).
- `game_l10n.rpg_maker_mz.display_source`: bounded JS/script token reader and display-consumer dependency accounting.
- `game_l10n.rpg_maker_mz.text_inventory`, `cache_reconciliation`, `consumer_usage`, `edge_control`: locale-first text eligibility, cached receiver reconciliation, and edge-control restoration helpers.
- `tools/mz_cli.py`, `tools/mz_operation.py`, `tools/sdk-operations.json`: Core-bound operation runner and Windows font overlay / audited package helpers (see `docs/mz-operations.md` and `docs/rpg-maker-mz-cache-reconciliation.md`).

## Standalone entry point

```text
python -m game_l10n.rpg_maker_mz unpack <source-json-or-js> <manifest-json> [--workspace <dir>]
python -m game_l10n.rpg_maker_mz pack <manifest-json> <patched-file> [--workspace <dir>]
```

## Scope and control-code rules

1. Extract only eligible player-visible database fields, event speakers (`101/4`), message bodies (`401`), choices (`102`), plugin display values, and positively bound JS display call literals.
2. Exclude raw `note` fields, event `408` comments (unless a separate positive renderer projection proves display), editor names, and unverified dynamic script operands.
3. Preserve MZ escape/control sequences matching `CONTROL` (`\\V[...]`, `\\C[...]`, `\\RB[...]`, `%1`, etc.) byte-for-byte; `apply_values` rejects edits that alter control sequences, and `restore_values` verifies exact byte restoration.
