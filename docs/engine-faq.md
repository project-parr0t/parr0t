<!-- parr0t-engine-faq:v1 -->
# Engine exception runbook

## Ruby plugin control codes in message text

- **Trigger:** Validation rejects a translation candidate with `protected-token-mismatch` or `E_REVIEWED_PACK_CONTROL_CHANGED`, or a localized message retains source-script characters strictly inside `\RB[base,reading]` furigana plugin markup while all prose outside control tokens is translated.
- **Automation boundary:** Both Core `DEFAULT_PROTECTED_PATTERNS` and the RPG Maker MZ `CONTROL` pattern treat `\RB[...]` as an immutable engine control token (`\\(?:[A-Za-z]+(?:\[[^\]\r\n]*\])?|...)`). Automatically stripping `\RB[...]` or rewriting its bracketed operands inside generic translation packaging can break ruby rendering plugins or invalidate pack-time control parity checks.
- **Stop condition:** Do not edit workspace adapters or bypass `protected-token-mismatch` verification to alter `\RB[base,reading]` automatically during standard reviewed-text packaging.
- **Required input or tool:** Explicit user instruction specifying whether ruby annotations should be preserved verbatim, removed in favor of plain localized prose, or mapped via an explicit plugin-compatible rule.
- **Procedure:** Keep `\RB[base,reading]` verbatim when packaging verified translations, translate all prose outside protected control tokens, and report any ruby-markup-only source tokens separately from prose leakage counts.
- **Resume verification:** Confirm `review_selection` prose inspection reports zero non-target script hits after stripping protected control tokens, and confirm pack-time control parity checks pass without errors.
- **Do not:** Never mutate hash-locked workspace adapters to drop control tokens automatically, and never treat ruby-tag-only residuals as general translation corruption.
