---
name: antigravity-progress-dashboard
description: Visual style and structure specification for Antigravity SDK progress dashboards in Parr0t.
---

# Antigravity Progress Dashboard Style

Follow this visual and privacy contract whenever generating or updating a
Parr0t localization progress dashboard for Antigravity:

## Styling & Theming

- Include the allowlisted Antigravity Tailwind dependency in `<head>`:
  `<script src="https://www.gstatic.com/antigravity/web/dev/tailwindcss.min.js"></script>`
- Use flush container styling on `<body>`:
  `class="bg-transparent text-[var(--foreground)] antialiased p-0 m-0"`
- Use Antigravity semantic CSS variables only (`var(--card)`,
  `var(--card-border)`, `var(--foreground)`, `var(--muted-foreground)`,
  `var(--primary)`, `var(--primary-foreground)`, `var(--success)`,
  `var(--warning)`, `var(--error)`, `var(--link)`, `var(--chart-1)` through
  `var(--chart-6)`). Never add `:root` color overrides or hardcoded dark/light
  background classes such as `bg-slate-900` or `text-white`.

## 3-Tab Layout (`text-xs`)

1. **Header**: status indicator dot (`w-2 h-2 rounded-full`), dashboard title,
   categorical status pill badge, UTC timestamp, and pill tab switcher
   (`data-tab="overview"`, `data-tab="details"`, `data-tab="logs"`).
2. **Overview Tab (`id="panel-overview"`)**:
   - 6-stage pipeline strip (`grid grid-cols-6 gap-1`) showing each milestone
     with semantic status border colors.
   - 7 workstream progress bars (`h-1.5 rounded-full`) using `--success` and
     `--chart-1`..`--chart-6`, always formatting active targets and coverage with
     deduplicated unique counts in parentheses (`N (unique M)` /
     `N / T (unique M / U)`, using the localized label in top-level Python UI
     generators).
   - Recent activity log strip (latest 3 categorical lines) with a
     `button#jump-logs` shortcut to the full log tab.
3. **Details & Models Tab (`id="panel-details"`)**:
   - Per-kind progress bars (`translation`, `review`, `rewrite`) and a 6-role
     model routing card grid (`grid grid-cols-2 gap-1.5`).
4. **Activity Log Tab (`id="panel-logs"`)**:
   - Scrollable (`max-h-64 overflow-y-auto`) categorical log entries showing
     timestamp, severity badge, stage, event, and optional integer counts.

## Privacy & Artifact Workflow

- Keep all rendered outputs strictly text-free: zero raw source strings,
  translations, target IDs, per-string hashes, or game file paths.
- Render via `game-l10n render-progress-dashboard`, save the `.html` artifact with
  `UserFacing: true` and `RequestFeedback: false`, and embed it with
  `<agent-embed src="file:///.../progress_dashboard.html"></agent-embed>`.

## Silent Refresh & Reporting Policy

- Register the `.html` dashboard artifact once via `write_file` (`UserFacing: true`,
  `RequestFeedback: false`) and emit `<agent-embed>` ONLY on initial presentation,
  explicit user request, or major milestone/error transitions.
- **NEVER post chat UI messages or repeat `<agent-embed>` on every periodic
  refresh tick.** Update ONLY the dashboard artifact files in-place during
  routine polling.
- For periodic live updates (e.g., every 15 seconds while background brokers run),
  launch `game-l10n watch-progress-dashboard --workspace <ws> --html-out <artifact_html> --md-out <artifact_md> --interval-seconds 15`
  as a silent background daemon (`IsDaemon: true`) so it refreshes the workspace
  and artifact dashboard files in-place without waking or spamming chat UI.
- Append categorical activity log entries only when aggregate counts or stage
  status actually change, and surface live active `context_analyzer` claim
  counts whenever an active relay supersedes `receipt.json`.
