# Image inspection and localization

Image work has two distinct scopes. Text localization does not imply image translation, but an explicit request to inspect specified or inventory-bound images permits bounded visual inspection without granting translation. An explicit request for player-visible image text may include UI, CG, scenery, backgrounds, or other non-UI assets; do not narrow it to UI-only targets. The request and policy must identify the actual scope.

## Request and inspection

Record image policy before image access:

```text
game-l10n image-localization-policy --workspace <workspace> --mode inspect --scope "<inspection purpose>" --user-requested
game-l10n image-localization-policy --workspace <workspace> --mode requested --scope "<player-visible image-text scope>" --user-requested
```

`inspect` permits only the requested bounded visual inspection. It does not authorize OCR-based translation, text edits, game mutation, installation, launch, or publication. Image translation requires the separate `requested` mode. Fonts, glyph atlases, texture atlases, dimensions, and rendering metadata may be inspected when needed to diagnose rendering or coverage; inspection alone is not translation approval.

Use the validated game inventory to bind exact local assets and unchanged SHA-256 digests. Provide only those paths as `--inspection-asset` or through the core-generated `bound_local_assets` task payload. The worker must not browse game roots or inspect unbound files. Offline image processing is permitted only through explicitly approved, exact local executable/argument bindings; it must remain offline and confined to bound assets and private output. A new third-party tool, service, executable, or data transfer still requires exact actual user consent under `skills/third-party-consent/SKILL.md`. Do not install or launch the game.

For automatic loose-asset inventory, Core discovers and hash-binds image/font candidates within the authorized scope and supplies a private candidate manifest; callers need not manually enumerate them. Unexamined packaged, linked, unreadable, or unsupported sources remain explicit deterministic SDK/extractor repair work, never proof of `no_targets`. Native sealing verifies the report against that exact discovery. Direct revalidation uses `verify-image-ui-inventory --candidate-discovery <core-generated-workspace-json>` and must not erase bound discovery evidence or turn incomplete scope into completion by omitting it.

On Windows, the first-party `windows_image_preview.py` helper may be bound through the relay's `--offline-processing` profile. Its exact `--workspace` and `--relay` arguments bind it to that inventory task. It uses installed Windows codecs to write private PNG contact sheets and an ordinal index without OCR or network access. Previews are for triage, not delivery evidence: inspect suspected or ambiguous regions at original resolution, and keep decode failures and unexamined animation frames unresolved. The optional font cmap entries are not layout or redistribution evidence.
The bound inventory task instructs the worker to run this command before examining candidates. The command's result identifies the private sheet directory; a successful command is not proof that a worker examined a sheet.

To focus a follow-up on already-rendered sheets, bind the exact preview index with `prepare-data-plane-task --worker-role image_ui_inventory --image-preview-index <index.json> --image-preview-sheet <N>`. Repeat the sheet flag for each requested page. Core verifies that the preview belongs to the unchanged ordered candidates and binds the selected PNGs by digest. This scoped evidence never closes the full requested image inventory.
An inventory relay with a separate `--output` directory owns a private result and receipt there; it cannot replace the canonical inventory or attest full scope. `verify-image-ui-inventory --recover-snapshot-from <image-relay>` revalidates the earlier full-scope report and candidate snapshot already bound by that relay.
If a closed extractor-preparation relay passed its image-candidate fixture but failed a later check, `recover-image-candidate-check --workspace <workspace> --relay <extractor-relay>` revalidates the exact fixture and source bindings. The recovered proof is only for the candidate list; it does not mark the extractor, font, visual coverage, or package ready.
`collect-image-cohorts --base-relay <full-candidate-relay> --relay <scoped-relay>` joins hash-bound results from the supplied scoped relays; repeat `--relay` for every accumulated cohort. Negative classifications require either an exact ordinal decision or a complete exact cohort without uncertainty. Conflicting classifications hold the join.
An ended scoped preview with a rejected issue-code envelope can join only through complete ordinal accounting and revalidated report contents. The join retains the original error receipt, binds the recovered artifact digests separately, and keeps uncertain or unexamined ordinals open.
An incremental join checks the joined assets against the prior candidate snapshot. Untouched candidates are not reopened for an incomplete join; the final scope attestation still checks every bound asset.
Scoped cached-sheet continuations reuse the verified candidate snapshot without rediscovering the game tree. A scoped report can record a decision for each selected ordinal; this lets a partial cohort preserve exact negative classifications without treating uncertain or unexamined ordinals as evidence.
Use the join's `unexamined_candidate_ordinals` to bind only pending images with repeated `--image-preview-ordinal <N>` and the required sheet flags. Resolved neighbors on a shared sheet are not part of the new report.
`image-preview-status --index <index.json>` lists the cached sheet ordinals and categorical coverage gaps without opening images.
For candidates without a usable preview, `--image-candidate-ordinal <N>` binds the exact unchanged original to a separate image inspection stage without exposing game paths or changing the requested scope.
For tightly scoped inert vector candidates, the first-party `static_svg_preview.py` groups up to 32 bound originals into six-up annotated contact sheets. It refuses scripts, external references, untrusted CSS and unsupported structures rather than rendering changed content. A failed or unreadable vector remains unexamined; the sheet itself is never visual clearance.
View-only sheets scope validated local shape, gradient, clip, and simple class definitions per asset. External references, stylesheet imports, and dynamic or unbound CSS are never rendered by this path.
`image-vector-preview-status --relay <relay>` reports counts for safe staged vectors, changed input and unsupported SVG without opening images. The join exposes confirmed source kinds by count (`loose_source` or `derived_source`) so packers can require archive lineage instead of treating workspace-derived copies as install paths.
An unsupported-vector diagnostic uses a fixed structural vocabulary and ordinal lists, never markup, file paths, or embedded text. A renderer's refusal to attach the source is not evidence that the asset contains no visible text.
An otherwise pending raster may reuse an explicit sealed `no_text` finding for the same format and exact SHA-256. Core rechecks its bytes and does not propagate a negative when any known target has that digest. Implicit complete-batch counts do not authorize reuse.
For a scoped ordinal follow-up, bind `windows_image_preview.py` with `--original-scale` through `--offline-processing`. It decodes only the selected inputs, validates their source digests, and stages unscaled PNGs for visual inspection. Changed, oversized, animated, or undecodable assets remain unresolved.
If transparent raster content is inconclusive, add `--contrast` to the original-scale renderer binding. It provides light and dark mattes at native dimensions for bounded attachments, while keeping the original PNG and its exact candidate unchanged.
`image-original-scale-status --relay <relay>` distinguishes a missing renderer output, individual decode failures, and staged original-size attachments without exposing source paths or crediting visual coverage.
The exact original-scale binding may use `--blank-proof` instead of rendering attachments. It seals `no_text` only for a single decoded frame whose visible pixels are uniform (including fully transparent frames); textured, animated, missing, or changed assets remain unresolved.
While the full scope is incomplete, `prepare-data-plane-task --worker-role image_localizer --purpose image_cohort_draft` can stage the currently verified nonempty cohort and check its structural fidelity. Drafts stay private and require independent visual review; they do not attest complete localization.
For static 8-bit RGBA PNG drafts, bind the first-party `windows_png_text_draft.py` through `--offline-processing`. It checks the exact transcription digest, protected text and measured fit, draws only verified rectangles, and compares pixels. A simple axis-aligned background can be reused only when opposing edges agree and original pixels are consistent with the observed background and ink. Complex backgrounds, animation, mismatched transcription, and non-fitting text remain unresolved.
The fit check uses rendered glyph bounds rather than font line height. It reports exact failing region ordinals without exposing the text.
`image-cohort-draft-status --relay <draft-relay>` returns only counts of bound and matching transcriptions and whether the expected private result and draft attestation exist.
With `--diagnose-background`, the same bound renderer reports only opacity and matching-edge categories for the prior exact failed region, without modifying the plan or creating replacement pixels.
An axis-aligned translucent background is recomposed in straight RGBA only when each source pixel is consistent with that background and the bound original ink. The check distinguishes transparency behind glyphs from unexplained art; out-of-region pixels are still verified separately.
The research draft may use the visually bound transparent-text mode for outlined or multicolor glyphs with fully transparent corners; this is not an automatic visual approval. Independent review must check all pixels inside that rectangle.
The `--verify-ink-outline` replay option is limited to the previously failed exact rectangle. It requires an observed black or white outline pixel and checks every sample against the original background, foreground ink and outline composite before creating a visual-review draft.
After an ended draft attempt, use `--image-draft-plan-from <prior-draft-relay>` with the current renderer binding to reuse the original plan without retranslating. Core checks the same target language and exact ordered assets, verifies every transcription digest, and preserves the prior plan hash. The renderer publishes only a categorical diagnostic if a replay cannot stage a draft.
For a known failed PNG background, `--background-reference` on the renderer binding requests inspection of just the reported region. A pristine same-size reference outside all confirmed rectangles is accepted only when it agrees with the target edges, at least half of the original pixels, and the original ink composite. Otherwise the draft remains unresolved.
If no strict ink proof is available, `--candidate-matte` can produce an unapproved comparison draft for the exact failing PNG rectangle. Opposite edges must agree and at least half the original samples must match that matte. Only independent review can establish whether the in-region detail was preserved.
If an asset is held, `--image-draft-asset-ordinal` and `--image-draft-plan-from` can replay the unchanged plan for other exact verified assets into a separate private draft. This never changes canonical coverage or reinstates the held asset.

An image localization relay can bind the first-party `bound_webp_encode.py` helper through `--offline-processing` when the exact local FFmpeg executable has separately approved use. Bind both argv forms: `--prepare-only` creates original-resolution PNGs for visual work; the second form accepts only bounded RGBA PNG staging files in the relay output directory. The helper compares the decoded source and lossless WebP output, including exact alpha and pixels outside confirmed text regions. This is not engine-application evidence or independent visual review.
A retry can bind `--retry-task-id <closed-draft-id>` instead of redoing the visual translation. For matching asset, region and model bindings, an edit must preserve all outside-region samples before the encoder reapplies the original alpha channel. `--reuse-checked-task-id <closed-draft-id>` revalidates and retains already encoded assets without another FFmpeg call. The draft's categorical status records per-asset failures without exposing images or text; visual review still needs to verify the repaired rendering.
Prepare `--worker-role image_localizer --image-review-from <closed-draft-relay>` with an exact `windows_webp_review.py` offline binding. For a sealed PNG draft it rechecks the original and edited PNG directly; for WebP it uses the existing decoded comparison path. A separate worker inspects both original-sized images. Revise and unresolved verdicts never count as approved, and reviewed draft cohorts cannot close the overall image scope on their own.
After the reviewer has ended, `seal-image-review-evidence --relay <review-relay>` binds and counts the exact report. If only its control envelope failed, the original error receipt remains unchanged; completed native execution and the hash-bound report are required to recover the evidence.
Prepare `--worker-role image_localizer --image-revision-from <visual-review-relay>` with the exact staging and encoding commands to revise only assets marked `revise`. The new draft binds the rejected comparison pairs and current source rectangles without replacing approved assets or treating unresolved verdicts as revisions.
For a deterministic revision, the exact renderer may use `--webp-staging` with the bound before-image snapshot. It checks the original text digest and fit, preserves original alpha, and produces only a staging PNG. The pinned WebP encoder must still verify the output; the resulting draft requires a fresh independent visual check.
For an ambiguous transcription in a rejected draft, bind `windows_webp_review.py --revision-crops` before the renderer. It stages nearest-neighbor enlargements of only the linked before/after text rectangles, with source digests checked. The original transcription must still match the inventory digest.
If the region's exact transcript also occurs in finalized display text, a revision relay may bind `--match-final-display` on the cropped review helper. Only byte-identical, independently approved and unambiguous text pairs are supplied for the failed regions; the render and its new independent visual review still have to pass.

When the approved scope forbids recursive image enumeration, start an `image_ui_inventory` relay with `--purpose engine_media_bindings` and exact, known metadata seeds passed as `--inspection-asset`. `engine-media-bindings-status --relay <relay>` exposes only sealed references and unresolved counts. Bind only the resulting in-scope assets in follow-up relays. The metadata probe does not establish visual completeness or `no_targets`.
Engine-specific registry discovery, font application, and their bounded format
checks belong to the selected SDK's command surface. Core can bind the activated
operation and read its sealed categorical/count metadata with
`sdk-operation-status`; it does not interpret engine font layouts or scripts.

Add `--verify-fonts` to that status command for deterministic Unicode cmap coverage of the sealed local font references. It reports counts only and does not install, copy, or replace fonts; a character map is not evidence of in-engine layout.
If a previously sealed engine metadata seed has changed, `--refresh-engine-media-assets-from <closed-media-relay>` rebinds only the prior seed paths on the same SDK target. It starts a fresh read-only inspection; it never revalidates the old report against different bytes or rediscovers unbound assets.
`--verify-fonts-against-final-text` additionally reports unique supported and
missing codepoint counts for the current hash-bound finalized text. It checks
only sealed font references and does not change the selected font.

An activated SDK may report embedded image and font object bindings against the exact supplied archive path and digest. The sealed status exposes object counts only; those counts do not verify glyph coverage, decode original pixels, or establish image-translation eligibility.

An unchanged opaque-source retry does not launch another image inventory worker. Core applies the hash-bound additive extractor requirements without dropping existing formats, capabilities, metadata, or unrelated policy, then uses the existing isolated extractor-preparation flow. Pending image repair does not stop independent text work. Only an exact readiness-attested candidate manifest with complete original-source accounting and unchanged hashes admits the narrow `inputs/image-assets` cache as a read-only image source; the workspace as a whole never becomes a game root.

## Scope discovery and translation

Inspection and image translation may run in parallel with ordinary text localization when their inputs and task scopes are independently bound; do not impose a text-before-image scheduling barrier. The isolated image inventory begins from engine UI/atlas metadata, identified assets, or the requested player-visible asset inventory. It must not recursively OCR every image or treat filenames, folders, texture format, or OCR guesses as proof of visible text.

For translation, include an asset only when its exact source path and digest, format, dimensions, and evidence are bound in `parr0t.image-ui-inventory.v1`; each translated region must be visually confirmed as text and player-visible within the user's requested scope. UI bindings and atlas regions can establish scope; non-UI CG/scenery may be included when the user requested that player-visible scope and visibility/text are confirmed. Ambiguous or unexamined candidates remain counted as uncertain/unexamined; they cannot silently disappear behind `no_targets`. `no_targets` is valid only for a complete examination of the requested scope with no confirmed targets.

OCR can assist only within authorized, bound candidates; visually confirm every OCR-derived region. Manual transcription and metadata inspection are also valid. Keep uncertain candidates out of the translated target set while reporting them honestly.

The isolated `image_localizer` receives only verified inventory entries and exact bound local assets. It translates confirmed regions into `project.target_language`, preserves source lineage, placeholders, layout intent, and style, and writes new assets under the private workspace. It never edits the game root.

## Verification and delivery

Each `parr0t.image-ui-results.v1` row binds the original asset and every confirmed region to one output file. Deterministic checks must establish:

- format and dimensions remain valid;
- alpha behavior is preserved or proved inapplicable;
- atlas layout, rotation, region placement, and animation references are preserved or proved inapplicable;
- pixels outside declared text regions are unchanged;
- each declared region has a result with source lineage and preserved placeholders/control data.

For noninterlaced 8-bit RGBA PNG, Core also compares the decoded samples against
the exact source digest and rejects changes outside the verified rectangles,
regardless of the worker's integrity flags. Other formats still require the
selected SDK's format-specific evidence.

Independent visual review is reported distinctly from user-accepted unreviewed work. A worker cannot claim user acceptance. If the user explicitly accepts exact unreviewed assets, record that bounded decision after scope verification:

```text
game-l10n accept-unreviewed-images --workspace <workspace> --asset-id <verified-id> --user-requested
```

Repeat `--asset-id` for each accepted asset. The core binds approval to the current request revision, inventory digest, and exact IDs; stale, invented, or out-of-scope evidence fails verification. Failed or uncertain images are excluded from the completed image set and are never relabeled reviewed. Parent-visible attestation stores counts, digests, and categorical status only. Report unreviewed and incomplete scope truthfully.

The SDK maps verified outputs to exact asset bindings. An image-result attestation is not runtime evidence: without separately authorized or user-executed game observation, report `REAL_RUNTIME_NOT_EXECUTED` and do not claim every screen rendered correctly. Image files join the package replacement set and update/restore contract like other payloads. If adding images changes the replacement set, restore the prior release before a fresh install.
