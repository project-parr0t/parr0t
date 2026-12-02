# Provider-neutral review pipeline

A successful review retry counts toward semantic completion only when its approved verdict binds the current candidate generation. The current candidate digest must also match its text. Retry stage names and attempt ordinals remain in the audit history; a stale approval or an errored retry cannot approve a changed candidate.

The framework reviews by **role**, not by vendor or model name. Translation, compact judging, selective rewriting, and fallback judging may each use a different API, native App agent, command adapter, local model, or compatible endpoint.

Review follows the configured route pipeline; retries remain failed-only and successes are locked. Preset examples describe safe defaults, not fixed provider topology. Explicit route/model selections and configured retry counts remain authoritative; only missing settings receive documented defaults. Review remains isolated from the top-level control plane.

## Cost-aware quality flow

```text
validated translation candidate
  -> deterministic integrity checks
  -> complete low-cost triage: ok | rewrite | refused | error
       ok + ordinary, unsampled -> accept under the triage policy
       otherwise                -> selective strong judge
                                    ok -> keep candidate
                                    rewrite -> selective rewriter
                                               -> integrity check
                                               -> strong confirmation
                                    refused/error -> next strong judge
```

Triage and strong judges return only a verdict and categorical issue codes; neither echoes a correct translation. Every candidate receives fresh low-cost triage. Strong review is mandatory when triage flags or cannot decide, extraction/context metadata marks a supported high-risk category, an explicit evidence-backed risk flag is set, or the stable ID/category hash falls in `strong_review_sample_percent`. Two provenance reasons also escalate a triage `ok`: `context_reference_cue` when an analyzed reference cue names the target in its `evidence_line_ids`, and `fallback_translation` when the candidate came from a translation route other than the configured primary translator. Selection uses metadata only and is deterministic; the text-free control plane cannot read wording, infer risk, exempt an item, or add a new sampling rule.

Structured dialogue evidence adds three metadata-only escalation reasons: `dialogue_register_shift` for an evidenced shift, `dialogue_consistency_risk` for voice-state conflict, and `dialogue_context_uncertain` for unresolved context. See `docs/dialogue-localization.md`. These reasons route strong review; they do not authorize a guessed register.

For target languages with a stable script signal, the deterministic collector routes a candidate with alphabetic text but no target-script character to strong review as `target_script_absent`; a token target-script fragment also cannot mask a long, overwhelmingly Latin-script answer (`target_script_contamination`). A strong reviewer cannot waive the locked language: if its output still fails either check, the row remains rewrite/fallback work and cannot enter final delivery. Short all-caps technical tokens remain exempt. Proper names, identifiers, control tokens, and intentionally retained foreign text require both an allowed `target_language_exception` and its SHA-256 evidence in immutable segment metadata. A `reviewed` label alone never proves target-language compliance.

A rewriter runs only when a judge reports a material `meaning`, `omission`, `addition`, `voice`, `register`, `terminology`, `consistency`, `formatting`, `fluency`, `literalism`, `reference_loss`, `tone_rhythm`, `function`, `condition`, `unit`, `knowledge_order`, `length_risk`, or `slot_composition` problem. A denotationally accurate candidate still requires rewriting when its phrasing changes the intended effect, UI behavior, condition, measurement, information order, usable display length, or an evidenced label/value boundary. The corrected candidate must pass deterministic validation and strong confirmation before acceptance. Rewrite input carries every deterministic validator finding mapped into this vocabulary (for example `glossary-missing` -> `terminology`, `ui-length-limit` -> `length_risk`), then `fluency` for a target-language risk, plus at most four judge codes. The judge response remains capped at four; the deterministic core never drops a known hard gate to satisfy that semantic-response cap. For `meaning`, `omission`, or `addition`, the rewriter retranslates the source from scratch and uses the candidate only as a reference; other codes are minimal edits. When the segment binds `ui_max_chars`, the result must fit that non-negative Python character count, including whitespace, markup, and control tokens, without dropping protected tokens or meaning. A retry after a failed deterministic check receives that check's findings; the refusal-retry note is used only after an actual refusal.

A glossary entry may list `targets`: additional accepted renderings such as honorific or inflected forms. `target` stays canonical, and validation passes when any accepted rendering appears. `authority`, `source_language`, `concept_id`, and `target_ids` implement the precedence and entity binding in `docs/localization-authority.md`. For the same source identity, the highest authority wins; equal-authority conflicts remain visible. When source terms overlap, a longer phrase owns its covered occurrence; a shorter term is still required when it also appears independently. Numeric designations, homographs, model names, and identifier substrings must never be corrected by global replacement.

Speaker voice is an identity contract, not a global formality setting. Review compares baseline personality, cadence, address forms, and register against authoritative original-language evidence. It accepts a register shift only when relationship, hierarchy, scene-state, or progression evidence supports it. Source-absent explanatory parentheses are rejected when the segment opts into the authority policy, except when an applicable glossary target requires them.

`collect-native-review` also writes a private `review-metrics.json` with verdict and issue-code counts for the pass. Those counts are observational only and are never a stop, scope-reduction, or pass criterion.
`collect-native-rewrite` exposes fixed `rejection_counts` for deterministic integrity failures, unchanged packaged candidates, interrupted/unstarted workers, and other fallback-required results. These text-free counts diagnose repeated no-progress work without exposing candidate text or provider issue prose; they do not grant approval, consume another model call, or change route limits.
`integrity_issue_counts` further aggregates only Core-defined validator codes, never provider prose or rejected candidate text, to distinguish persistent hard failures without repeating the same semantic request.
An unchanged packaged rewrite that passes deterministic integrity checks returns through the existing `confirmation-input.jsonl` for a fresh configured judgment, not another identical rewrite. The candidate generation, earlier findings, and cumulative calls remain intact; the unchanged result itself never grants approval. Failed integrity checks remain correction work.
Rejected correction findings are merged into the next compact rewrite instructions using the existing deterministic issue vocabulary, retaining earlier semantic findings. Private attempt history alone is not sufficient feedback because compact dialogue tasks omit it.
Compact dialogue tasks retain target-language risk and the latest failed correction's issue codes, without replaying full attempt history. Those correction failures are distinguished from findings about the current candidate and are dropped once a newer judgment supersedes them.
`reviewed-text-package-status --required-reviewed-results <locked-results.json>` compares those exact approvals with source and target hashes and review status in the sealed current-snapshot ZIP. Missing, different, or unreviewed shipped candidates produce categorical counts and an error status; aggregate review totals alone do not prove that the requested corrections shipped.

Locked approvals retain the same delivery eligibility when safe current drafts are included. Drafts still require source-bound positive display evidence, exact controls, target-language and integrity checks. SDKs declare exact-context reuse through `delivery_context` (`role` and `mode: adjacent|role_only`), with `null` for inapplicable targets, and declare tone-review applicability through an explicit `dialogue_review` boolean. Core treats SDK roles and storage locations as opaque; equal source wording alone never authorizes reuse. Missing legacy context policy reports an SDK-policy repair count without removing locked approvals; missing tone applicability requires SDK evidence repair before preparing new tone work.

An authorized tone-review model replan versions only pending scope. Successor queue receipts retain the original packaged-group ancestry, archive and generation; accepted successor approvals bind that exact lineage. Original inputs, prior model attempts, successful candidates and approval receipts remain immutable.

Historical successor approvals are recovered only from exact admitted queues, immutable task manifests and terminal imported verdict evidence. Available manifest locators are followed automatically and checked against their recorded hashes. If an older checkpoint omitted those locators, repeat `--lineage-manifest <manifest.json>` on `prepare-packaged-draft-review --dialogue-tone --tone-cohort ... --accepted ...` to supply the missing exact references. Incomplete or ambiguous evidence requests targeted checkpoint repair without changing locked originals or replaying semantic work.

Only an independently `reviewed` result may enter `approved_same_speaker_style_anchors`. A merely translated candidate or `accepted_unreviewed` result remains usable as its own candidate but is never relabeled as an approved voice example for later targets.

For native App review, compact output alone is not enough: each bounded review task runs in a fresh no-history worker and that worker ends after the task. Reusing a judge session for later tasks replays prior candidates and tool output, increases input superlinearly, and risks cross-target contamination without improving the current target's evidence.

Native review uses `prepare-native-pass --pass-kind review --review-tier triage|strong` with core-bound routes and task manifests. Packing values are configurable safe defaults, not universal hard ceilings; honor positive explicit bounds and host/model capacity. Each worker returns ordered categorical verdicts for its bound task in one semantic call.

For OMP collaboration, `execution.native_review_worker_view_token_caps` optionally maps exact native model IDs to positive input-material ceilings. Use the model's measured context limit minus space for instructions and verdicts. Core measures the compact worker view and automatically reduces new review batches in source order while honoring the record and raw-material caps. It reports `E_NATIVE_INPUT_CAPACITY_EXCEEDED` only when a single target cannot fit the bound capacity. Already prepared manifests, review routes, and attempt counts are not changed.

For a completed native judgment, worker JSONL uses a `success` row with only the compact verdict (`OK` or `REWRITE` with issue codes) in its `text` field. The semantic judge does not emit a translation; rewrite passes put the corrected candidate in `text` instead.

Native judges assess the current candidate, not the historical finding alone.
Grounded equivalent wording is not a terminology defect. The rewriter uses the
latest issue codes to focus on the affected text: rederive a meaning correction
from the original, and resolve a terminology correction against the exact
referent and applicable bound authority. Prior drafts and unused alternatives
do not replace source evidence. Deterministic checks and independent
confirmation still gate every correction.

Core imports valid results independently, locks successes, and retains missing or failed targets for continuation. Failed-subset manifests preserve provider/attempt bindings and cumulative usage. Review splitting follows the manifest's serialized depth and configurable optimization policy; do not impose hidden depth or amplification clamps. Repair-needed or not-yet-attempted targets are not semantic exhaustion.

Workers consume only their bound payload and focused context, not the complete source or prior result set.

Every current candidate requires current-generation review evidence: triage for unselected candidates and strong approval for selected ones. With no `review_triagers` route, all candidates go through `reviewers`.

With a configured triager, Core requires collector-issued queue evidence for strong review, targeted rewrites, and confirmation. That evidence binds the exact candidate generation and digest and traces it back to the triage decision; a queue name or hand-supplied escalation label is not evidence. The preparation response exposes aggregate queue routes and selection reasons, not candidate content. Fallback selection remains ordered and failed-only, and a previously approved candidate does not get a new review dispatch.

`routing.review_max_rounds` and route/tier call limits are configured policy with safe defaults. User-selected limits replace model-name caps; preserve explicit existing values, including a configured Sol limit, and do not add a Sol-specific ceiling. Operational/native admission errors do not prove a provider attempt; dispatch counts are not measured usage.
`review-policy --native-model-call-limit EXACT_MODEL=COUNT --user-requested`
sets a shared per-target ceiling for weak/strong judging and rewrite attempts
across native routes bound to that exact model. It preserves attempt histories,
operational exclusions and unrelated model limits.

Use `review-policy --review-max-rounds <N> --user-requested` to record an explicit round limit without changing any per-model call ceiling. The limit includes the original candidate, so `N` allows up to `N - 1` successful rewrites of unresolved candidates. Each corrected candidate still requires current-generation review within the remaining call limits.
When a native rewrite addresses a target-language finding, Core checks visible prose again before queuing confirmation. Protected placeholders, markup and control codes do not count as prose and still undergo exact integrity checks. If an earlier rewrite was recorded as successful but left the same candidate generation, a later judgment with a language finding allows one targeted correction on that route. A correction that still fails the language check stays pending without spending a judge call.

Legacy manifests retain their original serialized contract and successes; continue pending targets under the current contract without resetting history or overwriting results.

If the approved join is incomplete after native passes end, use `resume-native-review-queues` with the verified primary inventory, the joined approvals and the exact earlier collector `--queue` artifacts. Core excludes approved targets and emits only unambiguous latest snapshots with their recorded candidate generations and attempt histories. Missing and conflicting histories remain held; the command does not start a review or change eligibility on any route.
For Korean, rendered Japanese kana mixed with Hangul is a language finding
even after a historical approval. `collect-reviewed-candidates
--scan-collected-batches --reopen-japanese-mixed --user-requested` emits an
independent exact strong-review queue and a clean approved snapshot. The old
approval stays on disk as evidence; its candidate is excluded from new
delivery and the signed re-review keeps its original calls and generation.

When a route chain is configured, ready snapshots share a continuation queue only if they have the same operation, next provider and exact model. Core keeps inventory order and uses a bound-adjacency JSON queue when joining rows with a real blank neighbor, so the reader cannot infer new context at the seam. Awaiting snapshots stay separate; exhausted routes and routes needing binding or permission repair are not ready to dispatch. Keep using the original collector artifacts as recovery evidence.

For terminal translation passes whose weak review has not started, `pool-native-triage-candidates` pools distinct sealed successes in primary inventory order. It excludes locked approvals, preserves the exact candidate and context, and rejects competing candidates for the same target instead of silently choosing one.
For a sealed residual ZIP audit, `pool-residual-native-candidates` can also
reuse already imported successes from unfinished manifests. It binds exact
source values and excludes earlier review batches without dispatching other
occurrences or copying approvals to them.

An API route blocked by authentication before a request starts remains pending. It does not consume a call, enter the follow-up cache, or replace a prior recorded result.

After explicit user consent for one further fallback check on an exhausted cohort, prepare its Core-selected pending input with `prepare-native-pass --pass-kind strong_review --user-requested-additional-fallback-review` instead of `--output`. This binds one call per target to the ordered candidate snapshot and existing exact fallback route. The canonical manifest cannot be reissued with changed candidates, model, or output; automatic review splitting and global limit changes are not permitted.
The one-shot confirmation also applies when a Core-issued confirmation queue
has reached the exact fallback model's explicit aggregate limit across judging
and rewriting, even if the judge-only route would have calls remaining.
Capped confirmations cannot be sent as an ordinary pass.
For an explicitly approved extra correction, the equivalent
`--pass-kind rewrite --user-requested-additional-fallback-rewrite` binds one
call to the configured exact rewrite model and the exhausted candidate
snapshot. A flagged, changed candidate at the rewrite-round limit is also
eligible when the same bound rewrite route produced it and the exact model
still has capacity under its explicit call limits. This does not change global
limits or approve the candidate. The new candidate still requires confirmation.
`collect-native-rewrite --awaiting-input <previous-output>/awaiting-input.jsonl` advances only the missing targets from an earlier collection. Supply the same full `--input` and manifest to validate provenance, and write to a new output directory so prior confirmation inputs and decisions remain unchanged.

After an explicit targeted retranslation decision, `collect-native-rewrite --user-requested-language-integrity-recovery` accepts the completed translation manifest only for its exact sealed language-integrity retry queue. It preserves prior review attempts, checks both language and structural integrity, and sends only valid replacements to strong confirmation. It neither grants a model role nor accepts candidates for delivery.

For mixed retry queues, `resume-native-review-queues
--user-requested-language-retranslation` isolates the exhausted, unlocked
language-risk rows with a failed rewrite at the current generation and
available capacity on the exact configured native translation fallback.
Other failures remain in their own queues. Use only the returned queue and
route for preparation; the existing retranslation collector still checks
the replacement and requires independent confirmation.

An explicit request to try an additional, already-bound native repair model can
use `resume-native-review-queues --user-requested-repair-provider <route>`.
Core seals a single corrective attempt only for unlocked, exhausted language-risk
rewrite retries, preserving all prior calls and model ceilings. The grant cannot
be reset by coalescing again. It does not change global roles, dialogue-tone
policy, or the original confirmation reviewer; valid corrections still require
that review before delivery.

`collect-native-translation-candidates` freezes verified successes from imported shards of an active translation pass without advancing the retry ledger. Pass the bound ordered input and manifest. Repeat `--previous` for the immutable review inputs already emitted by the same pass to exclude them from the new input and keep pending sibling waves independent.
For already collected retries, `--retry-cohort <lineage.json>` can replace `--manifest` when `--input` is the corresponding immutable successful cohort source. Earlier exact candidate inputs from its constituent passes can be excluded with `--previous`.
Use `--retain-completed-review` to omit source-matched targets from an
earlier verified completion and exact candidates already locked by an
independent approval. When rebuilding a context workset,
`--previous-native-pass <manifest>` excludes only imported translation
successes from that manifest; failed and unstarted targets stay eligible.

Fallback routes default to three total judge attempts per target when no route-specific count is configured. `routing.review_attempt_limits` records explicit totals. Preserve explicit initial user/template model and count selections; a missing host binding or incompatible authorized transport leaves the exact request pending, not semantic failure or route exhaustion. Translation retries and triage coverage are separate policies.

Inspect or record an explicitly selected fallback model and its per-target total call count without changing provider mode or permissions:

```sh
game-l10n review-policy --workspace <workspace>
game-l10n review-policy --workspace <workspace> --fallback-model <exact-requested-model> --max-calls <user-total> --user-requested
```

`review-policy` binds an explicitly selected model and count to a configured fallback route (or to the selected native review-fallback role) without changing provider mode or permissions. Presets supply defaults, not immutable topology. Missing host binding or incompatible transport preserves the exact request pending; advertised availability is not permission. A selection never implicitly changes API/native execution.

`routing.review_candidate_model_routes` maps the current candidate's exact author model (the latest bound rewrite, if any) to an already-bound strong-review route. It leaves triage and unrelated candidates unchanged. An explicit same-model mapping is allowed; its verdict is advisory rather than independent. Existing per-model call accounting still applies.

For an explicitly requested same-model check after a failed native triage wave, `prepare-native-failed-triage-same-model` admits only the latest sealed, imported wave's failed candidates that the exact configured fallback model authored. The command does not change reviewer policy or retry the original wave. It prepares one check per target without failure splitting. Collection records verdicts separately in `same-model-review.json`; none can lock a candidate, satisfy independent review, or enter the approved package.
An explicit request to confirm a correction with that same model uses
`prepare-native-same-model-confirmation` on the signed confirmation input.
Earlier checks and rewrites by the exact model still consume its call allowance.
When a strong confirmation is denied before any worker starts, pass its
exact sealed `--denied-dispatch` to that command. Only that denied wave's
signed candidates can move to the configured fallback. No earlier
same-model judgment is required, and the denial is not a semantic attempt.
An explicit conditional disposition may append only the passing rows to the
latest verified local package under user authority, not reviewer authority.
The base must have a successful package receipt or the same verified
archive and exact terminal worker evidence required by
`reviewed-text-package-status` for `artifact_verified`.

`prepare-packaged-draft-review --user-requested` binds only user-accepted
entries actually shipped in the exact validated local ZIP. It retains
earlier calls, excludes exact locked approvals, and uses the configured
native fallback reviewer within the explicit per-target ceiling. One
current-candidate `OK` with clean language, integrity, and engine controls
is enough. The approval records whether the author used the same model.
The scoped ceiling counts both judgments and rewrites by that exact model.
A fresh finding can route a previously attempted candidate back to the
same model for correction. An unchanged correction is not sent back for
another judgment on the same finding.

An explicit dialogue-tone re-review starts a new generation only for
previously reviewed dialogue in the bound ZIP. Equal source, candidate,
voice and context share one review; all physical positions remain bound.
The scoped Sol route judges and corrects within the explicitly selected worker limits;
it does not impose a hidden dialogue-specific concurrency ceiling.
Only two actual failed semantic attempts permit the exact Qwen fallback;
unstarted workers and an initial rewrite finding are not failures.
Confirm changed dialogue before applying it to its exact-context group.
The worker view omits historical attempts and receipt hashes but retains the
current wording, contextual evidence, and exact findings to correct.

After an explicitly authorized model-route change, collect the old dialogue
manifest with `collect-native-review --tier strong --user-requested-model-replan`.
All admitted workers must have terminal evidence. Collection retains exact
historical approvals and attempts; only pending queues receive a new model
scope for fresh manifests. Candidate generations and prior primary failure
counts remain unchanged, so a transport migration cannot reset fallback routing.

With explicit user authorization, `prepare-native-host-denied-triage-fallback`
can review pooled, never-reviewed translation successes on the configured
fallback after a sealed zero-start triage host denial. It records an advisory
verdict, not an invented primary attempt or independent approval. Conditional
delivery omits both flagged candidates and engine-control mismatches.
After a conditional package, `stage-native-same-model-disposition --rewrite-only`
can route the exact previously flagged subset for an expressly requested
correction without reapplying or re-reviewing the already packaged rows.

Record only tier values supplied by the user or starting template. Omitted values retain safe defaults. Positive worker counts and task sizes are bounded by actual host/model capacity and resource-safe scheduling, not arbitrary universal caps. User call limits replace model-name caps; existing selected limits remain unchanged.

The command validates supplied model/count/tier settings before writing configuration; it does not require a whole-job usage ceiling or grant provider/model permissions.



After the complete review pass, continue any remaining eligible review work through the core-selected route. Residual task sizing follows configured safe defaults and explicit bounds; it never reopens approved candidates. Packaging and deterministic finalization do not spawn another reviewer unless candidate text changes.

Once the final verdict is imported, review is over. Package construction, README/release metadata, and deterministic integrity checks must not spawn another reviewer or request semantic reassurance. A finalization defect reopens only the exact failed deterministic gate unless it changes candidate text.

## Focused evidence, not context removal

The judge receives global style and terminology rules plus only the typed evidence attached to the target: current scene/speaker and same-speaker anchors for narrative text, relevant screen/feature entries for functional text, or relevant nodes/prerequisites for knowledge text. It also receives adjacent lines, segment metadata, glossary entries present in the source/candidate, relevant relationship entries, and up to four evidence-backed reference cues. The rewriter receives the same focused evidence plus categorical issue codes.

For dialogue, focused evidence includes the current target's addressees, relationship state, scene phase, speech act, delivery, situational register, address form, shift evidence, and consistency group. Same-speaker style memory prioritizes anchors with a compatible group, addressee, or relationship over merely recent lines.

Translation remains context-first. Focused review is not isolated sentence review: it removes unrelated entries while preserving the evidence needed to assess meaning, character voice, idiomatic expression, recognizability, pragmatic effect, UI behavior and constraints, knowledge structure, and function-specific tone or rhythm.

For composed UI, focused evidence includes the standard fields in `docs/segment-metadata.md`. The candidate must contain only the current slot payload, express any declared state semantics, and avoid repeating fixed labels or affixes rendered outside the slot. Explicit duplicate affixes and hard character limits are checked deterministically so model tokens are reserved for semantic judgment.

Reference cues are advisory evidence, not a license to invent. Context analysis records only high- or medium-confidence cues grounded in source wording or metadata. If no supported cue exists, the judge and rewriter must not force a familiar phrase, external work, joke, or canonical wording into the target.

## Configuration

```json
{
  "routing": {
    "translators": ["translator-primary", "translator-fallback"],
    "review_triagers": ["low-cost-triager"],
    "reviewers": ["strong-judge", "judge-fallback"],
    "rewriters": ["rewriter-efficient", "rewriter-quality-fallback"],
    "strong_review_sample_percent": 5.0,
    "strong_review_high_risk_categories": [
      "allusion", "critical_logic", "parody", "quest_title",
      "script_sensitive", "wordplay"
    ],
    "review_max_rounds": 2,
    "review_attempt_limits": {"judge-fallback": 3},
    "review_refusal_policy": "fallback"
  }
}
```

- `review_triagers` provide complete low-cost verdict coverage. A non-`ok` outcome routes the target to strong review; it never drops the target.
- `reviewers` are selective strong judges. Refusal or operational failure advances to the next strong judge.
- Explicit `review_attempt_limits` values take precedence; an unspecified fallback route uses the documented default of three total attempts per target. The configuration example is illustrative, not a request to overwrite explicit settings. A successful verdict stops early; counters include prior attempts and confirmations.
- `rewriters` are correction editors. They are called only for `rewrite` verdicts and tried in order.
- An empty `rewriters` list reuses the active judge as the rewriter for compatibility.
- Translation and review chains remain independent. Do not use the top-level orchestrator as the semantic judge.

Providers may define per-task output caps without changing their general context or translation limits:

```json
{
  "task_max_output_tokens": {
    "game_translation_review_judge": 128,
    "game_translation_review_rewrite": 2048
  }
}
```

For providers that reliably obey an exact response contract, `"review_verdict_format":"plain"` reduces the judge response to `OK`, `REFUSED`, `ERROR`, or a compact result such as `REWRITE literalism,reference_loss`. Keep `json` for providers whose plain-output compliance has not passed representative evaluation; malformed plain output is retried and then routed like any other protocol failure.

Choose limits with representative evaluations. Reasoning models may need a larger judge allowance than non-reasoning models even though the visible verdict is short. Provider-reported input, output, total, and reasoning token counts are normalized into text-free attempt metadata when available.

## Recommended and alternative deployments

The recommended hybrid deployment uses native Codex App Luna translation and triage defaults, selective native Sol strong-review defaults, and a compatible API for eligible translation fallback, selective rewrites, and judge fallback. These names and routes are defaults; roles remain provider-neutral and explicit workspace selections take precedence.

Supported alternatives include:

- API translator + API judge + API rewriter, from one or several vendors;
- native App translator + native App judge without an external route;
- command adapters for Codex, OpenCode, internal runners, or local models;
- a low-cost triager paired with a stronger selective judge and rewriter;
- one full-review judge chain by leaving `review_triagers` empty;
- a local triager paired with API strong judgment and rewrite fallback.

Every combination must preserve target-level outcome isolation, control-plane isolation, staged fallback, candidate generation/digest checks, deterministic validation, and exact-source preservation after route exhaustion. API adapters may use the configured one-target protocol; native App tasks use the manifest's bounded multi-target semantic batch and must not emulate that API isolation with a serial per-target call loop.

The completion attestation counts the review denominator, current-generation approved triage or strong verdicts, candidate digests, reused candidates, and freshly reviewed reused candidates. A sample alone cannot approve unsampled text: those candidates still require triage. Static inventory and runtime coverage are separate gates described in `docs/coverage-gates.md`.

The optimization defaults follow the official guidance to choose models by workload, use low reasoning effort for classification or routine rewrites, measure task success and token cost on representative evaluations, provide only relevant context, and use provider-supported thinking controls. References: [OpenAI API deployment checklist](https://developers.openai.com/api/docs/guides/deployment-checklist), [OpenAI model optimization](https://developers.openai.com/api/docs/guides/model-optimization), [DeepSeek thinking mode](https://api-docs.deepseek.com/guides/thinking_mode/).
