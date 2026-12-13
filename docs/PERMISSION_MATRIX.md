# Telegram Controller V2 — RBAC Permission Matrix

All Telegram commands and inline callback queries enforce **server-side RBAC authorization at execution time**. UI menus adapt per role, and hidden buttons remain inaccessible even if forged callback payloads are submitted.

## Role Definitions

| Role | Source | Lifetime |
|---|---|---|
| `UNAUTHORIZED` | Outside configured chat (unless private DM `/login` eligibility) or invalid/corrupt config (fail-closed) | N/A |
| `VIEWER` | Unauthenticated member of configured operational group or static `viewers` list | Static / default group read-only |
| `OPERATOR` | Dynamic session via private DM `/login` (or static `operators` list) | Temporary (`60m` idle / `12h` max) |
| `OWNER` | Numeric IDs in `telegram.authorized_users.owners` (always takes precedence over `OPERATOR`) | Permanent until explicitly removed |

## Command & Callback Matrix

| Feature / Command | Callback(s) | Minimum Role | Notes |
|---|---|---|---|
| `/whoami` | — | **ALL** (`UNAUTHORIZED`+) | Shows caller ID, chat ID, and resolved role; never refreshes sessions |
| `/login` | — | DM Eligible Users | Private 1-on-1 DM only; group submissions rejected |
| `/session`, `/logout` | — | `VIEWER` | Non-refreshing session inspection and revocation |
| `/start`, `/menu`, `/help` | `menu:*`, `page:*` | `VIEWER` | Menu buttons filtered to caller's role |
| `/status`, `/health`, `/history`, `/last`, `/recipients`, `/videos`, `/failed`, `/next`, `/version` | `menu:status`, `menu:health`, etc. | `VIEWER` | Read-only operational views |
| `/streaks` | `menu:streaks` | `VIEWER` | Cached streak view |
| Streak Refresh | `streaks_refresh` | `OPERATOR` | Triggers live TikTok streak fetch (`RunLock` / `StreakLock` safe) |
| `/run`, `/cancel-run` | `menu:run_preview`, `run_confirm:*`, `run_cancel:*`, `run_cancel_active` | `OPERATOR` | 60s single-use token bound to actor, chat, action |
| `/retry` | `menu:failed`, `retry_select:*`, `retry_confirm:*`, `retry_cancel:*` | `OPERATOR` | Strict `confirmed_not_sent` + UID binding + post-lock revalidation |
| `/pause`, `/resume`, `/scheduler-start` | `scheduler_pause`, `scheduler_resume`, `scheduler_start` | `OPERATOR` | Systemd allowlisted unit controls + durable `PauseStore` |
| `/logs` | `menu:logs` | `OPERATOR` | Secret-redacted tail of controller/sender logs |
| `/stop`, `/scheduler-stop` | `menu:stop_preview`, `stop_confirm:*`, `stop_cancel:*` | `OWNER` | Two-step confirmation to stop systemd timer |
| `/backup` | `menu:backup_preview`, `backup_confirm:*` | `OWNER` | Config & state archive creation |
| `/owners`, `/add-owner`, `/remove-owner` | `owner_add_confirm:*`, `owner_add_cancel:*`, `owner_remove_confirm:*`, `owner_remove_cancel:*` | `OWNER` | Two-step confirmation, last-Owner protection, audit logged |
