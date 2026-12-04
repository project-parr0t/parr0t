# Command provider protocol v1

## JSON Object API adapters

An API's `json_object` response format guarantees JSON syntax, not adherence to an application schema. The compatible adapter therefore includes the requested JSON Schema in its system message while preserving the original user payload. Deterministic result and evidence validators still decide whether the response is acceptable.

Protected-token checks compare the complete regex match, including when a project pattern uses capturing groups. Quoted markup attributes may contain angle brackets; their full tags remain immutable tokens and attribute text is not treated as nested markup. Hard character-limit preflight counts the union of protected spans, without double-counting overlapping project patterns. Glossary phrase overlap is measured in original source coordinates even when case folding expands a character, so mixed case-sensitive/insensitive entries retain the same occurrence boundaries.

Quoted-attribute alternatives are atomic: a tag missing its closing delimiter must not trigger exponential backtracking when many attributes are present. This preserves the existing unquoted-apostrophe and quoted-angle-bracket behavior without making malformed markup a model-dependent decision.

HTTP transport bodies, model JSON, and command stdout must decode to standard JSON objects. Invalid UTF-8, scalar/list results, nonstandard numeric constants, and malformed API envelopes become categorical `malformed_response` failures rather than uncaught parser/type errors. Explicit refusals and content-filter results retain refusal routing; truncated output, authentication, quota/payment exhaustion, rate limits, and transport failures retain their distinct operational categories. Plain Responses and JSON Responses use the same classification and usage extraction.

Only transport/runner telemetry may populate `_usage`; API model output cannot invent it. Token counts exclude booleans and negative values. Usage remains attached when a syntactically valid response fails downstream translation/review envelope checks. Retry delays must be finite; malformed/nonfinite delays are ignored without suppressing the underlying failure. Command errors never include runner stderr in their exception message. A command's working directory is part of its fingerprint, so changing it invalidates prior cache bindings.

Compatibility consequences: malformed provider limits and command configuration fail before dispatch rather than midway through a job. A command must be a nonempty argument array, not a shell string; its working directory, when set, must be a nonempty path. Existing command cache bindings without the working-directory fingerprint are not reused. These checks do not add a generation timeout or change the selected provider routes.

Malformed persisted result rows are cache misses, not authority to abort a resumable batch. Healthy rows and valid staged peers remain reusable. Stored segment identity and any success-candidate digest must match before a cached review can be reused; legacy rows without a candidate digest remain readable.

Output sizing uses an explicit translation target or candidate when present. Context requests without either retain the size of their complete input material instead of falling back to an empty target. Per-task output caps remain authoritative for context and compact review workloads.

Text-bearing compatible requests also have a per-task input preflight bound. The bound measures the actual system message (including the JSON Schema instruction) plus user payload before network transmission. `budget_exhausted` is non-retryable for that provider attempt and preserves the target in the failure queue. It signals duplicated or unjustifiably broad context, not permission to omit the target. Preset adapters apply the current bound to older workspaces at runtime.

## Waiting and timeouts

API and command providers have no implicit generation timeout. Omitted `timeout`, JSON `null`, and zero disable the local timeout; a finite positive value in provider configuration preserves the operator's explicit setting. HTTP uses a socket timeout, while a command provider uses a process deadline. Negative, nonfinite, and boolean values are invalid. Server-returned timeouts and network errors remain categorical operational failures and use the existing resumable queues.

The current JSON transports receive usage only after completion. They cannot observe live output tok/s, so neither core nor an agent may invent a throughput estimate, infer a stalled model from a quiet response, or create a deadline from historical elapsed time. Throughput-based timing requires live host-reported progress; completion-only usage is insufficient. Native host wait intervals likewise never authorize terminating a live relay; only its recorded terminal lifecycle or an explicit user deadline ends the wait.

## Command transport

`type: command` is an integration point for explicitly selected `custom` provider workflows, including OpenCode-compatible, local-model, and internal runners. The SDK starts the configured argument array directly with `shell=False`.

It is not a substitute for a native Codex App collaboration worker. A workspace locked to `codex-app-deepseek` rejects every command provider before input or prompt construction. Never wrap `codex.exe`, `codex exec`, a signed-in App session, or a second Codex session to evade that topology. Select `custom` at workspace creation only when the user actually requested a command-provider workflow.

The process receives one UTF-8 JSON object on stdin:

```json
{
  "protocol": "game-l10n-provider/v1",
  "system": "role and task instructions",
  "input": "JSON-encoded game context",
  "schema": {"type": "object"},
  "schema_name": "game_translation"
}
```

It must print exactly one JSON object matching `schema` to stdout and return exit code 0. Diagnostics belong on stderr. The schema names are:

- `game_narrative_context`
- `game_functional_context`
- `game_knowledge_context`
- `game_hybrid_context`
- `game_translation`
- `game_translation_review_judge`
- `game_translation_review_rewrite`

`game_translation_review` is accepted as a legacy combined reviewer response. New integrations should use the split protocol: the judge returns only `{"verdict":"ok|rewrite|refused|error","issues":[...]}`, and the rewriter returns `{"status":"success|refused|error","text":"..."}` only for a `rewrite` verdict. A corrected candidate is judged again before acceptance.

API adapters may use the optional plain judge contract after provider-specific evaluation: `OK`, `REFUSED`, `ERROR`, or `REWRITE` followed by up to four comma-separated issue codes. Valid codes are `meaning`, `omission`, `addition`, `voice`, `register`, `terminology`, `consistency`, `formatting`, `fluency`, `literalism`, `reference_loss`, `tone_rhythm`, `function`, `condition`, `unit`, `knowledge_order`, `length_risk`, and `slot_composition`. Extra prose, markdown, unknown codes, multiline output, or issue codes attached to a non-rewrite verdict are malformed responses and follow the normal retry/fallback path.

Native compact-review text uses the same parser and issue vocabulary as the API plain judge contract. Keywords and issue codes are case-insensitive; repeated issue codes are deduplicated. Empty comma-separated entries, unknown categories, and multiline plain verdicts remain malformed and keep the target pending rather than becoming approvals or rewrites.

Large native OMP batches can bind a compact worker view alongside the original
task. It shares repeated context values by reference without merging distinct
target IDs or their source text. Worker admission checks the view digest;
result validation continues to use the original bound task.

Do not interpolate `input` into a shell command. Pass it to the model as inert data. Explicit provider refusals should use the schema's `refused` status/decision instead of a nonzero exit code; operational failures should return nonzero.

Each translation, judgment, or rewrite invocation has exactly one `translation_target`. Typed narrative, functional, or knowledge analysis; adjacent lines; glossary data; applicable style anchors; segment metadata; and evidence-backed reference cues remain available as context-only evidence. Focused review includes only entries attached to the target ID, scene, speaker, or metadata. A provider must not convert a concern about context or one target into a refusal of unrelated targets, and an adapter must never combine a refused queue into a new multi-target request.

Translation retry policy is route metadata, not prompt prose. `routing.translator_retries.<route>` counts additional attempts after the route's first call. Every retry uses an unchanged target binding and focused context in a fresh provider call or fresh no-history native worker. A valid success atomically closes that target for the route chain. Refusal, malformed output, target-level error, or integrity rejection may consume the configured retry budget; authentication and exhausted quota advance without repeated calls. Output truncation is reported separately as `output_truncated`: a compatible adapter may raise its derived output allowance only within the existing configured maximum, otherwise the route advances instead of repeating an identical capped request. A rate-limited route preserves `Retry-After` when supplied and shares the resulting cooldown across concurrent workers. The control plane receives only route, ordinal, counts, paths, and `fallback_required`, never the refusal explanation or text.

`Segment.metadata` carries segment facts and render constraints, not a second copy of the context pack. Keys representing a context pack, bundle, or attachment are excluded from provider prompts because typed context is projected separately. External/manual adapters must use the same focused projection and configured provider path rather than a job-local API loop.

Translation means faithful transformation of already-existing user-provided text. Fidelity includes communicative function, idiomatic target-language expression, supported allusions or wordplay, deliberate alterations, and text-function tone/rhythm—not mechanical source syntax alone. Providers must not continue the scene, roleplay, answer the dialogue, invent content or references, censor, euphemize, soften, or intensify it. If policy truly prevents the specific transformation, return a refusal for that target ID only.

The provider JSON above is a data-plane envelope and stays inside the private worker/SDK boundary. This applies to inventory and context workers as well as translation and review workers. The root must not be a native semantic worker's direct parent; it supplies one core-generated wave artifact to an isolated relay. Workers must not paste provider data, source-bearing command output, or a semantic summary into their relay-facing response. They write detailed results to the assigned private artifact, write a separate `parr0t.control-envelope.v2` file, and return only that file's workspace-relative path. The relay never forwards raw child responses. The full envelope is defined in [control-plane-contract.md](control-plane-contract.md) and is validated with `game-l10n validate-control-envelope`.

```json
{
  "schema": "parr0t.control-envelope.v2",
  "worker_role": "translator",
  "stage": "translation",
  "status": "success",
  "target_ids": ["fixture-1"],
  "counts": {"total": 1, "success": 1},
  "issue_codes": [],
  "artifact_paths": [".game-l10n/data-plane/fixture-1.json"],
  "queue_transitions": [],
  "route_evidence_path": ""
}
```

The control envelope must not contain source, candidate, translated text, context-pack content, reviewer prose, content classification, anticipated policy judgment, detailed semantic review categories, or a provider's prose refusal explanation. Meaning, omission, voice, tone, terminology, and similar findings stay inside the private review artifact; the parent receives only the affected target IDs and queue transition. Normalize provider-specific refusal details to the parent-safe `fallback_required` status before they cross that boundary. Inventory and context workers cannot turn subject matter into an exclusion, and no worker may pre-screen whether an authorized fallback is allowed to receive a target. A fresh isolated worker sends the exact target to the configured provider, which independently returns its own result. `source_preserved` additionally requires the complete text-free route evidence defined by [control-plane-contract.md](control-plane-contract.md).
