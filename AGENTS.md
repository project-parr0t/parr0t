# AGENTS.md — Parr0t repository

Parr0t is engine-neutral. Keep game/credential/title/job data in external workspaces.

## Read order

1. Read this file before accessing game-root contents; path existence may be checked only for workspace initialization.
2. Read `docs/agent-usage.md`, initialize or resume the workspace without content inspection, then read its `AGENTS.md`.
3. Run `game-l10n status --workspace <workspace>`. Establish text-free entry before semantic work; metadata-only configuration/repair is admitted independently. Follow the primary action and any ready `parallel_work`.
4. Resolve `required_contracts` against `contract_base`; reuse unchanged contract digests and checkpoints instead of repeatedly rereading whole documents.

`local_patch_ready` ends localization at the declared assurance level. Root may pause/analyze/shut down or resume on explicit user request without a second UI dialog. Semantic/history exposure blocks ordinary work until explicitly authorized fresh recovery or incident-scoped same-session acceptance under the control-plane contract.

## Non-negotiable rules

1. **Stay authorized.** Apply `skills/request-scope-guard/SKILL.md` after scope changes/external effects and `skills/third-party-consent/SKILL.md` before third-party use. Preserve exact user consent, risk disclosure and scoped records; reuse only explicitly authorized unchanged workflows. Fully validated immutable dependencies retain their scoped exception.
2. **Isolate translation sources.** Apply `skills/translation-source-isolation/SKILL.md`; preserve task/model/source provenance, reuse already-approved exact sources within scope, and version explicit grant additions without rewriting prior task authority.
3. **Separate locations.** This repository holds reusable code; the game root is read-only; generated work belongs in a `game-l10n init-workspace` workspace.
4. **Keep image scope explicit.** Image translation is optional; requested font/atlas or bounded visual inspection does not imply translation permission. Record inspection or translation policy, honor requested player-visible UI/non-UI scope, and account for unexamined assets honestly. Do not run an unbounded whole-tree OCR.
5. **During localization, keep root metadata-only.** Under `docs/control-plane-contract.md`, observe only core status, validated envelopes/receipts, relay lifecycle, and core-owned usage; never private data, semantic text, transcripts, logs, trees, or nested-worker output/status. Record exposure and stop ordinary work at the recovery gate. Contract-authorized acceptance grants no semantic or worker permission.
6. **Continue until delivery or a real stop.** Advance every authorized ready action and build or repair missing capability within scope before treating it as a blocker. Stop only at verified `local_patch_ready`, an explicit user pause/stop, or a concrete error or authorization gate with no remaining authorized recovery or independent work. An inconclusive check, a completed intermediate step, or a failed sibling is not a stop. Preserve checkpoints and report the exact unmet prerequisite when blocked.
7. **Treat refusal as routing.** Parent-facing refusal state is only `fallback_required` / “폴백 처리 필요”. It is never a content judgment, exclusion, batch cancellation, or authority to shrink scope. Preserve source only after metadata proves every configured route was attempted and exhausted.
8. **Use the locked target language; translate, do not invent.** Korean is the default; another language requires an explicit user policy change. Preserve target-scoped context, meaning, voice, formality, UI function, conditions, units, order, terminology, placeholders, markup, control codes, supported allusions, and natural effect.
9. **Keep source and runtime immutable by default.** Build in the workspace. Inspection or testing never authorizes install, update, restore/remove, launch, cleanup, or execution. Each runtime action needs explicit `docs/runtime-approval.md` approval.
10. **Select and activate before implementing.** Follow `docs/sdk-selection.md`. Bind exact matches only to an inventoried Git checkout/worktree or authenticated snapshot with matching full-content fingerprint. Game-workspace Git choice is unrelated. Other identities are `derive-new`; pass-through tools are not adapters and `main` stays engine-neutral.
11. **Publication is dormant.** Do not propose, prepare, mention, commit, push, tag, publish, deploy, or create a release unless the user first requests that exact external action. SDK promotion requires confirmed patch success. Its engine-only commit must not touch `main` paths; check paths with `game-l10n verify-sdk-promotion --working-tree`, pin its base, and verify the final commit before packaging. Per-game publication requires `docs/instance-release.md` and its release gate.
12. **Keep review control deterministic.** Use exact host model bindings and `native-pass-step` lifecycle artifacts. OMP's loaded helper enforces child message/history denial. Honor bound task/split policies and actual host capacity; preserve validated task shards while siblings remain pending. Never fabricate worker starts, completion or route exhaustion.
13. **Honor explicit models.** Presets are defaults, not a model/topology allowlist. Exact user role selections always win. For unspecified Codex/OpenCodex roles, use Astra for logic/code repair and verification, Sol for orchestration/strong review/correction, and Luna for translation/triage. Resolve the newest numerically evidenced compatible version in the approved actual catalog, not a lexical sort, inferred capability or guessed provider; ambiguous selectors require confirmation. Do not change an unspecified context role. Fallback must be explicitly selected, never inferred as Qwen/DeepSeek or another default. Preserve existing exact models and call limits. Host operator approval remains independent. Preserve started launches and successes; host denials are operational repair/fallback evidence, not semantic refusals. Coding/verification ownership does not authorize localization execution.
14. **Bind every write to the current work lane.** Before writing, bind the turn to game, supervision, core, or SDK work and resolve its checkout and branch anew. Supervision and inspection stay read-only unless the current request names the mutation. Never inherit another lane's checkout or push plan; reject outgoing commits unrelated to the current request.
15. **Start large jobs linearly.** At 10,000+ records: scan once/method, cache evidence, repair gaps. Display scope needs render/dependency evidence. Reconcile comparison keys before canonical expansion; no per-record startup artifacts.
16. **Use the branch updater.** Run `scripts/update_branches.py`; never manually merge a hold. Fix its cause and replan.
17. **Never solicit limits.** No whole-job usage ceiling applies unless the user selected it and the manifest records it. Time/token/cost dimensions are independently optional. Capacity and provider errors must not be mislabeled as a user budget.
18. **Limit framework-version compatibility to checkpoints.** Resume from validated checkpoint/repository data using the current Core and the current selected SDK implementation. Never retain, restore, alias, execute, or add a compatibility branch for an obsolete Parr0t runtime, path, launcher, or tool transport. Historical execution bindings are immutable evidence, not executable plans: verify actual worker termination, close the old attempt honestly, preserve completed artifacts/identities, and regenerate fresh manifests and argv with the current code. Engine/version support and real-game runtime approval remain separate contracts.
19. **Keep repairs and verification minimal; do not add speculative gates.** Change only behavior explicitly requested or needed for a demonstrated defect. Before adding any validation, test, preflight, audit, readiness check or blocking condition, identify the concrete consumer-visible failure or explicit acceptance requirement it detects and why existing evidence cannot cover it; without that justification, do not add it. Never validate telemetry merely to manufacture execution proof, repeat a passed unchanged layer, or make an unrelated check a prerequisite. Reuse valid cached evidence. After the last edit, run only the smallest affected-code/direct-caller checks and explicitly requested edge cases once; stop verifying when they pass and return immediately to the authorized work. Do not run a full suite, branch-wide audit, repeated startup checks or broad integration checks when a narrower check answers the question. New tests are not the default: use existing coverage, add only indispensable concrete regression coverage, and remove obsolete or duplicate gates rather than preserving them under another name. Do not introduce features, settings, compatibility paths or abstractions merely to support more checking.
20. **Repair in the current session; never offer speculative restarts.** Do not recommend, propose, or include starting a new top-level session as an option unless concrete evidence proves the authorized work cannot be repaired or continued in the current session. An execution failure, stale registration, helper update, or recovery gate alone is not that proof: investigate and exhaust authorized current-session repair first. Never treat a new session as a default fix or claim it will resolve an unverified cause. Outside the initial bootstrap authorized by a request to start the job, launching a new top-level session additionally requires a current explicit user request for that launch. A request to continue or repair, a recovery or rotation gate, a failure, an existing registration, and a previously approved launch are not authorization. Apply this rule to helper tools and direct Core CLI calls alike. If fresh-session recovery is demonstrably mandatory but not authorized, preserve checkpoints and report the exact prerequisite, not a restart menu. Incident-specific consent to resume the current session never authorizes a launch.
21. **Do not restore retired native progress blockers.** `E_NATIVE_WORKER_NOT_STARTED`, `E_NATIVE_WORKER_TERMINATION_UNVERIFIED`, absence-only `E_NATIVE_RELAY_PREFLIGHT_REQUIRED`, and `E_NATIVE_MODEL_REPLAN_REQUIRED` are prohibited as collection/import progress errors. Missing telemetry is unknown, never proof of failure or authority to reject a valid bound result. A changed current model must not block historical result collection or relabel its provenance: preserve valid old-model results and continue only unfinished targets under fresh current-model bindings. Historical codes may be read only for migration; do not emit them, rename the same progress gate, fabricate evidence, or reintroduce their blocking behavior elsewhere. Keep this prohibition in existing behavioral coverage, not another prerequisite audit. Actual tool failures and deterministic new-task/source/result identity checks remain separate.

## Standard job sequence

1. Initialize against the unopened, read-only game root and establish entry. Git defaults off; an undecided Git preference must not delay local patch work.
2. Follow status and independent ready work through bound relays. Record actual admitted-child lifecycles; denied/unstarted slots have honest terminal states. Terminate actual children before replacement; failure sealing does not require a successful finalizer.
3. Core advances unfinished targets through approved configured routes, locks successes, and partitions mixed next-review routes. Operational failure must not repeat the unchanged failing route indefinitely or be counted as semantic exhaustion. Respect explicit user pause/stop.
4. Validate and package the recoverable artifact at its declared independent/primary-only/incomplete assurance level. Source/result/language/integrity checks remain mandatory; real game mutation or launch still requires exact authorization.

## Load-on-demand contracts

| Trigger | Read |
| --- | --- |
| Start/resume or SDK choice | `docs/agent-usage.md`, `docs/sdk-selection.md`, `docs/sdk-branch-contract.md` |
| Construct a user-facing task prompt | `docs/prompt-examples.md` |
| Inventory, context, translation, or review | `docs/coverage-gates.md`, `docs/engine-static-scope.md`, `docs/localization-authority.md`, `docs/dialogue-localization.md`, `docs/review-pipeline.md`, `docs/fallback-routing.md`, `docs/provider-protocol.md` |
| Control-plane worker or native pass | `docs/control-plane-contract.md`, `docs/execution-budget.md`, `docs/detail-contract.md` |
| Codex App + DeepSeek preset | `docs/codex-app-deepseek.md` |
| Manual or external fallback exchange | `docs/translation-exchange.md` |
| Existing release, game update, or selective continuation | `docs/release-checkpoint.md` |
| Exact wording, dialogue/reference flag, small tone/style correction, or bounded data correction | `docs/minimal-corrections.md` |
| Composed UI text | `docs/segment-metadata.md` |
| User-requested UI-image translation | `docs/image-localization.md` |
| Real install/update/remove/launch | `docs/runtime-approval.md` |
| Windows package | `docs/installer-contract.md` plus `docs/filesystem-packaging.md` or `docs/steam-packaging.md` |
| Steam discovery or Play-button integration | `docs/steam-faq.md`, `docs/wrapper-executable.md` |
| Draft, revise, or review patch notes | `skills/patch-notes/SKILL.md` (not commit messages or `README.md`) |
| Publication/Workshop metadata | `docs/instance-release.md`, `docs/workshop-metadata.md` |
| SDK branch maintenance/update | `docs/branch-update-contract.md` |
| Confirmed SDK promotion/publication | `docs/sdk-branch-contract.md`, `docs/engine-faq-contract.md` |
| Framework troubleshooting | `docs/faq.md` |
| Framework analysis, Core improvement, or Core design | `docs/control-plane-contract.md`, `skills/framework-analysis/SKILL.md` |
| Triggered engine exception | selected SDK branch `docs/engine-faq.md` under `docs/engine-faq-contract.md` |

## Repository acceptance

- `main` contains only engine-neutral framework behavior. Engine-specific discovery, unpack/apply/pack logic, fixtures, and `docs/engine-faq.md` belong to `sdk-<engine>-<version>`.
- SDK content must be provenance-free. Use public format names and unmistakably synthetic fixtures only. Title-specific incidents and unresolved private evidence stay outside this repository.
- Put deterministic engine problems in code and regression tests. Use a runbook only when continuation needs external tooling, user material, runtime evidence, authorization, or a user decision.
- Before committing repository changes, run `python scripts/check_repo_privacy.py` and the smallest existing check that exercises the change. Run the mandatory full validation once for public branch updates or SDK promotion using the content-bound branch checker.
- API keys belong only in environment variables and must never be printed or persisted.
