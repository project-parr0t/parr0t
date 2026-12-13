# Antigravity (Neon) SDK Integration

Parr0t provides an engine-neutral first-party integration for Antigravity (`neon`)
sessions so OMP and Codex execution paths remain untouched while supporting:

1. **Neon Root Lifecycle & Localhost OpenCodex Host (`neon_host.py`)**:
   - `framework-mode --mode <mode> --user-requested --neon-root-session <id>`
     issues short-lived canonical approval proofs outside OMP.
   - `configure-native-host --workspace <ws> --host neon --endpoint http://127.0.0.1:10100/v1 --protocol neon-opencodex-proxy`
     registers an in-process OpenAI-compatible OpenCodex proxy implementing
     `parr0t.native-host-api.v1`.
   - `run-neon-pass` advances `native-host-api` passes deterministically across waves.

2. **Progress Dashboard & Cached Unique-String Reporting (`antigravity_sdk.py`)**:
   - `compute_inventory_unique_summary` computes aggregate unique source counts via
     in-memory SHA-256 over decoded active segment text (excluding retired
     `scope_correction` records) and caches only aggregate integer totals in
     `.game-l10n/native/unique-inventory-summary.json`.
   - `load_cached_unique_summary` performs an O(1) fingerprint-checked read during
     `status` and attaches `inventory_gate.unique_summary` only on a cache hit.
   - `record_activity_event` appends strictly categorical, text-free milestones
     to `.game-l10n/native/antigravity-activity.jsonl`.
   - `render-progress-dashboard` renders a static HTML dashboard shell (which
     can poll external state JSON and JSONL log files client-side without
     artifact rewrites) and Markdown summary displaying occurrence counts
     alongside deduplicated unique counts in parentheses (`N (unique M)` /
     `N / T (unique M / U)`), surfacing live active `context_analyzer` claim
     counts and running agent IDs/capacities from `neon-active-workers.json` or
     live slot claims. All visible panel timestamps (HTML header, recent/full
     logs, Markdown summary) are formatted in the host computer's local timezone
     while JSON/JSONL fields remain UTC ISO-8601.
   - `watch-progress-dashboard` runs a silent background loop (default 15s
     interval, optional loopback `/api/state`, `/api/logs`,
     user-control `/api/model-limits`, and panel-only `/api/worker-streams` HTTP
     server) that updates ONLY dedicated state JSON and JSONL activity log
     files without overwriting HTML/Markdown artifacts or posting chat UI
     notifications.
   - `user_model_limits.py` stores per-model concurrency limits strictly outside
     the workspace (`~/.parr0t/user-controls/<hash>.json`), editable only via
     authenticated interactive dashboard requests carrying
     `X-Parr0t-User-Control: dashboard-panel` and a single-use server nonce,
     with live worker scaling in `OpenCodexNativeHost`.
   - `panel_stream.py` provides host-agnostic automatic runtime activity
     recording (`.game-l10n/native/panel-activity.jsonl` and
     `.game-l10n/native/active-workers.json`) plus a strictly RAM-only,
     panel-only live sub-session prompt/response stream (`PanelStreamStore`,
     `PanelStreamEmitter`) whose read endpoints require browser CORS headers,
     browser `User-Agent`, and rolling single-use stream nonces so neither disk
     logs nor automated agents can access live prompts.

All outputs adhere strictly to the text-free privacy boundary: zero source
text, translations, target IDs, per-string digests, or game file paths are
written or emitted. See `skills/antigravity-progress-dashboard/SKILL.md` for
the required Tailwind and semantic-token HTML layout contract.

3. **Neon Quota & Context Hygiene (`render-native-task-view`, `validate-native-task-result`)**:
   - **3-turn `antigravity/...` subagent execution**: When a wave binds `antigravity/neon-subagent` (or another `antigravity/...` model), `_write_wave_relay_dispatch` instructs the isolated worker to complete the batch in 3-4 turns instead of chunk-reading raw task JSONL files or writing ad-hoc Python validators:
     1. Run `game-l10n render-native-task-view --workspace <ws> --manifest <manifest> --task <task>` once inside the isolated subagent (ONLY isolated semantic workers may invoke it to stdout; the Neon root orchestrator MUST NEVER invoke it or inspect its output without `--output` text-free receipts) to read the compacted, deduplicated batch payload (`shared_focused_contexts`, `shared_terminology_rules`, `shared_conflict_warnings`, `matched_global_guidance`, stripped binary storage metadata, and stripped stale `rewrite_issues`/`rewrite_findings` on independent `review` passes).
     2. Judge or translate every bound row in one pass and write the JSONL result atomically.
     3. Run `game-l10n validate-native-task-result --workspace <ws> --manifest <manifest> --task <task> --result <result>` once for deterministic schema, provenance, and `candidate-bound-v1` finding validation (strictly text-free status counts and `{line, code}` diagnostics).
   - **Workload separation & session hygiene**: Offload heavy `derive-new` SDK/adapter engineering to OpenCodex `native-logic` (`Astra`), avoid spawning Planning-turn `Model: "inherit"` subagents for non-semantic scripts, keep Parr0t Core maintenance separate from long localization sessions, and compact (`/compact`) long root conversations early to prevent O(N^2) history replay growth.
