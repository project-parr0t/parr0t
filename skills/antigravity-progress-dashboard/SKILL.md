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

## 4-Tab Layout (`text-xs`)

1. **Header**: status indicator dot (`w-2 h-2 rounded-full`), dashboard title,
   categorical status pill badge, computer local timestamp (never raw UTC in
   panel UI), and pill tab switcher
   (`data-tab="overview"`, `data-tab="details"`, `data-tab="logs"`,
   `data-tab="streams"`).
   Format all visible panel timestamps (header, recent logs, full logs,
   Markdown) in the computer's local timezone while keeping JSON/JSONL schemas
   as UTC ISO-8601.
2. **Overview Tab (`id="panel-overview"`)**:
   - 6-stage pipeline strip (`grid grid-cols-6 gap-1`) showing each milestone
     with semantic status border colors.
   - 7 workstream progress bars (`h-1.5 rounded-full`) using `--success` and
     `--chart-1`..`--chart-6`, always formatting active targets and coverage with
     deduplicated unique counts in parentheses (`N (unique M)` /
     `N / T (unique M / U)`, using the localized label in top-level Python UI
     generators).
   - Recent activity log strip (latest 3 categorical lines) with a
     `button#jump-logs` shortcut to the full log tab, and a compact running
     agents strip (`active_workers`) showing active worker count vs configured
     and host caps plus individual running agent IDs.
3. **Details & Models Tab (`id="panel-details"`)**:
   - Per-kind progress bars (`translation`, `review`, `rewrite`), a 6-role
     model routing card grid (`grid grid-cols-2 gap-1.5`), an interactive
     per-model concurrency control panel (`id="model-limits-panel"`, backed
     by workspace-external storage and `POST /api/model-limits` requiring
     user-panel headers and a single-use nonce so models/agents cannot alter
     limits), and detailed active agent status rows.
4. **Activity Log Tab (`id="panel-logs"`)**:
   - Scrollable (`max-h-64 overflow-y-auto`) categorical log entries showing
     timestamp, severity badge, stage, event, and optional integer counts.
   - Automatically merges host-agnostic runtime events recorded by hosts and
     brokers into `.game-l10n/native/panel-activity.jsonl`.
5. **Live Stream Tab (`id="panel-streams"`, Strictly Panel-Only / RAM-Only)**:
   - Displays live sub-session prompt inputs and streaming model responses in
     RAM inside the dashboard webview only (`GET /api/worker-streams` +
     `POST /api/worker-streams/session`).
   - Strictly isolated from agents, subagents, CLI scripts, and workspace disk:
     requires Chromium CORS fetch headers (`Sec-Fetch-Mode: cors`,
     `X-Parr0t-User-Control: dashboard-panel`), non-script browser `User-Agent`,
     and rolling single-use `X-Parr0t-Stream-Nonce`. Agents and subagents MUST
     NOT attempt to read stream endpoints or external sink descriptors.

## Privacy & Artifact Workflow

- Keep all rendered outputs strictly text-free: zero raw source strings,
  translations, target IDs, per-string hashes, or game file paths.
- User-only dynamic concurrency limits are stored strictly outside the workspace
  (under `~/.parr0t/user-controls/`) and have NO write CLI subcommand so models
  and automated workers can neither inspect nor modify them.
- Render via `game-l10n render-progress-dashboard`, save the `.html` artifact with
  `UserFacing: true` and `RequestFeedback: false`, and embed it with
  `<agent-embed src="file:///.../progress_dashboard.html"></agent-embed>`.

## Silent Refresh & Reporting Policy

- **Static HTML artifact shell**: Write `progress_dashboard.html` ONCE via
  `write_file` (`UserFacing: true`, `RequestFeedback: false`) and **NEVER
  overwrite the HTML or Markdown artifact files on periodic refresh ticks.**
- **Dedicated external log & state files**: Update ONLY non-artifact data/log
  files (`.game-l10n/native/antigravity-dashboard-state.json`,
  `.game-l10n/native/antigravity-activity.jsonl`, plus optional
  `scratch/dashboard_state.json` and `scratch/activity.jsonl`) via
  `game-l10n watch-progress-dashboard --workspace <ws> --state-out <scratch_state> --log-out <scratch_log> --interval-seconds 15 --serve-http`
  as a silent background daemon (`IsDaemon: true`).
- **Client-side fetch without reload**: Configure the static HTML shell with
  `--state-url`, `--log-url`, `--api-url`, and `--api-logs-url` so JavaScript
  polls the dedicated state/log files (falling back to loopback `/api/state` and
  `/api/logs`) and updates DOM regions in-place while preserving the active tab
  and scroll position.
- **No per-tick chat UI reports**: Emit `<agent-embed>` ONLY on initial
  presentation, explicit user request, or major milestone/error transitions.
  Never post chat messages or overwrite artifacts on routine polling intervals.
- Append categorical activity log entries only when aggregate counts or stage
  status actually change, and surface live active `context_analyzer` claim
  counts whenever an active relay supersedes `receipt.json`.
